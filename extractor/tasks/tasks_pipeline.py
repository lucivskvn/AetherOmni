# Copyright (c) 2026 KORDA Contributors.
#
# This file is part of KORDA.
#
# KORDA is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as
# published by the Free Software Foundation, either version 3 of the
# License, or (at your option) any later version.
#
# KORDA is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with KORDA.  If not, see <https://www.gnu.org/licenses/>.

"""Stage 2-3 pipeline execution and shared document-stage helpers.

Owns editorial refinement (Stage 2), semantic chunking and embedding
(Stage 3), document metadata normalization, and pipeline liveness checks
(cancellation fence + heartbeat) — everything after Stage-1 acquisition,
which lives in ``tasks_entry.py``. ``tasks_entry`` imports the stage entry
points from this module directly; the package ``__init__`` barrel exports
only the ``tasks_entry.__all__`` names, so patch targets are
``extractor.tasks.tasks_pipeline.<name>`` or the defining module.

Error contract: raises contract/backend failures routed to the task failure
handler; per-chunk and optional-enrichment failures degrade to raw text or
skip rather than aborting the document.
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
import uuid
from datetime import timedelta
from decimal import Decimal
from typing import Any, cast

from django.conf import settings
from django.utils import timezone

from extractor import surreal_db
from extractor.document_record import ChunkRecord, DocumentRecord, DocumentWritePayload
from extractor.documents.document_chunking import build_chunk_payload, chunk_document_semantically
from extractor.llm.llm_gateway import AbnormalFinishError, BudgetExceededException, enforce_monthly_budget
from extractor.llm.llm_pricing import calculate_billed_cost
from extractor.llm.llm_results import RefinementResult
from extractor.llm.llm_stages import run_stage2_editorial_refinement
from extractor.models import DocumentStatus
from extractor.rag.rag_embeddings import EmbeddingPassHalted, generate_surreal_embeddings
from extractor.surreal.surreal_offline_store import is_offline
from extractor.task_state import CANCEL_REQUESTED, CLOUD_TASK_NAME, REFINEMENT_COMPLETE, document_task_name
from extractor.tasks.stage_results import Stage2Result
from extractor.tasks.tasks_parsing import (
    UNKNOWN_PLACEHOLDER_VALUES,
    chunk_size_for_language,
    ocr_cache_owner,
    parse_yaml_metadata,
    split_markdown_into_chunks,
)
from extractor.utils import broadcast_status_change, format_datetime

logger = logging.getLogger(__name__)

_MAX_TITLE_LEN = 255
_MAX_AUTHOR_LEN = 255
# Sahih International corpus uploads carry "sahih" in the filename; when
# extraction yields only a placeholder author, attribute the work to the
# publisher rather than "Anonymous".
_SAHIH_FILENAME_MARKER = "sahih"
_SAHIH_PUBLISHER = "Sahih International"
_MAX_LANGUAGE_LEN = 100
_MAX_DOCTYPE_LEN = 100
_MAX_SIG_LEN = 255
# Minimum prior-output length for the Stage-2 reuse gate: shorter values are
# treated as absent so a stub/whitespace refinement cannot suppress re-runs.
_MIN_REUSABLE_REFINED_CHARS = 20
_MIN_REUSABLE_YAML_CHARS = 5


def _truncate(value: str | None, max_len: int) -> str:
    """Safely truncate a string to the maximum database column length."""
    if not value:
        return ""
    return value[:max_len]


def _is_unknown_value(val) -> bool:
    """Return True if the value is blank or an 'unknown' placeholder."""
    return not val or str(val).strip().lower() in UNKNOWN_PLACEHOLDER_VALUES


def _resolve_doc_title(parsed_title: Any, orig_filename: str) -> str:

    title = _truncate(parsed_title, _MAX_TITLE_LEN)
    if _is_unknown_value(title):
        title = os.path.splitext(orig_filename)[0].replace("_", " ").replace("-", " ").strip()
    return title or orig_filename or "Untitled"


def _resolve_doc_author(parsed_author: Any, orig_filename: str) -> str:
    author = _truncate(parsed_author, _MAX_AUTHOR_LEN)
    if _is_unknown_value(author):
        author = "Anonymous"
    author_lower = author.lower()
    if _SAHIH_FILENAME_MARKER in orig_filename.lower() and ("divinely" in author_lower or "anonymous" in author_lower):
        author = _SAHIH_PUBLISHER
    return author


def _update_doc_metadata(doc_ref: DocumentRecord, parsed_meta: dict[str, str | None]) -> None:
    """Apply parsed YAML metadata values to the document record dict (inside atomic block)."""
    orig_filename = doc_ref.get("original_filename", "")

    parsed_doc_type = parsed_meta.get("document_type")
    parsed_sig = parsed_meta.get("semantic_signature")
    parsed_pub = parsed_meta.get("publisher")
    parsed_year = parsed_meta.get("publication_year")
    parsed_lic = parsed_meta.get("license_type")
    parsed_doi = parsed_meta.get("doi")

    doc_ref["title"] = _resolve_doc_title(parsed_meta.get("title"), orig_filename)
    doc_ref["author"] = _resolve_doc_author(parsed_meta.get("author"), orig_filename)

    language = _truncate(parsed_meta.get("language"), _MAX_LANGUAGE_LEN)
    if _is_unknown_value(language):
        language = "English"
    doc_ref["language"] = language

    if parsed_doc_type:
        doc_ref["document_type"] = _truncate(parsed_doc_type, _MAX_DOCTYPE_LEN)
    if parsed_sig:
        doc_ref["semantic_signature"] = _truncate(parsed_sig, _MAX_SIG_LEN)

    if parsed_pub and not _is_unknown_value(parsed_pub):
        doc_ref["publisher"] = _truncate(parsed_pub, 255)

    if parsed_year and not _is_unknown_value(parsed_year):
        year_match = re.search(r"\d{4}", str(parsed_year))
        if year_match:
            doc_ref["publication_year"] = year_match.group(0)

    if parsed_lic and not _is_unknown_value(parsed_lic):
        doc_ref["license_type"] = _truncate(parsed_lic, 100)

    if parsed_doi and not _is_unknown_value(parsed_doi):
        clean_doi = (
            str(parsed_doi).replace("https://doi.org/", "").replace("http://doi.org/", "").strip()
        )  # NOSONAR python:S5332 -- Strip URL scheme from DOI identifier
        doc_ref["doi"] = _truncate(clean_doi, 255)


# Wall-clock budget signal for one refinement chunk before the loop stops
# probing the minutes-scale flex tier: comfortably above standard-tier serving
# latency, comfortably below the compounding-deadline hazard.
_STAGE2_FLEX_BUDGET_SECONDS = 240


def _flush_incremental_cost(doc_uuid: str, delta: Decimal, flush_run: str = "", flush_seq: int = 0) -> bool:
    """Best-effort atomic increment of the document's committed cost mid-stage.

    The monthly budget snapshot reads only committed spend (ledger plus
    document boundary writes), so spend that exists solely as an in-memory
    accumulator is invisible to the per-chunk gate — both this loop's own
    chunks and every concurrently running document's (audit round 8). Flushing
    per chunk closes the blind spot within one chunk of latency while keeping
    the disjoint-legs architecture intact (extraction spend stays in the
    document leg; the ledger remains the interactive/embedding leg). Failure
    is non-fatal: the unflushed remainder is committed at the stage boundary,
    so a transient write failure never loses or double-counts spend.
    """
    if delta <= 0:
        return True
    try:
        if is_offline():
            from django.db.models import F

            from extractor.models import SourceDocument
            from extractor.surreal.surreal_documents import offline_document_lookup_kwargs

            # Offline task payloads key documents by Django pk, not the UUID
            # column — filtering uuid= with a digit string raises and the
            # flush silently never landed offline. The shared lookup helper
            # resolves either shape exactly like get_document does.
            lookup = offline_document_lookup_kwargs(doc_uuid)
            offline_identity = document_task_name.get()
            if offline_identity:
                # Fence parity with the live path: a superseded delivery must
                # not commit into the row a replacement owns.
                lookup[CLOUD_TASK_NAME] = offline_identity
            updated = SourceDocument.objects.filter(**lookup).update(cost_usd=F("cost_usd") + float(delta))
            return bool(updated == 1)
        # Watermark-guarded increment: surreal_db.run retries transport
        # failures, and a retry of a committed increment would double-apply —
        # the response loss is indistinguishable from a pre-commit failure.
        # The (flush_run, flush_seq) watermark makes the increment idempotent:
        # a transport retry replays the SAME pair and the guard row-matches
        # zero rows, while a genuinely new flush (higher seq, or a fresh
        # per-execution nonce) always advances past it (CodeRabbit
        # PRRT_kwDOTRHqtc7H1Gcr). The task-identity fence keeps the single-
        # writer invariant true: a cancelled execution's late flush must not
        # commit into a document a replacement delivery now owns, because the
        # replacement's baseline-diff recovery would misattribute the foreign
        # increment to itself (CodeRabbit PRRT_kwDOTRHqtc7H7OjZ). The identity
        # claim strictly precedes the replacement's baseline read, so fenced
        # executions can only commit before the flip — hence before the
        # baseline — and attribution is exact.
        task_identity = document_task_name.get()
        params: dict[str, Any] = {
            "delta": float(delta),
            "doc_uuid": doc_uuid,
            "flush_run": flush_run,
            "flush_seq": flush_seq,
        }
        flush_sql = (
            "UPDATE documents SET cost_usd = (cost_usd ?? 0) + $delta, cost_flush_run = $flush_run, "
            "cost_flush_seq = $flush_seq WHERE doc_uuid = $doc_uuid "
            "AND NOT (cost_flush_run = $flush_run AND cost_flush_seq >= $flush_seq);"
        )
        if task_identity:
            # Static fenced variant — never interpolated, so the SQL shape
            # stays scanner-verifiable in both branches.
            flush_sql = (
                "UPDATE documents SET cost_usd = (cost_usd ?? 0) + $delta, cost_flush_run = $flush_run, "
                "cost_flush_seq = $flush_seq WHERE doc_uuid = $doc_uuid AND cloud_task_name = $task_identity "
                "AND NOT (cost_flush_run = $flush_run AND cost_flush_seq >= $flush_seq);"
            )
            params["task_identity"] = task_identity
        res = surreal_db.run(flush_sql, params)
        surreal_db.check_surreal_error(res)
        if surreal_db.first_result(res):
            return True
        # Zero rows updated is ambiguous across three cases the guard
        # deliberately conflates: a transport retry replaying an ALREADY-
        # COMMITTED increment (success — the watermark pair is present),
        # a fenced-out superseded execution or a deleted document (failure —
        # nothing committed anywhere, and treating it as success evaporates
        # the spend; audit round 9 C-F2). The probe therefore checks the
        # watermark pair itself, not mere row existence: only a row carrying
        # this (run, seq) proves the increment committed.
        probe = surreal_db.first_result(
            surreal_db.run(
                "SELECT cost_flush_run, cost_flush_seq FROM documents WHERE doc_uuid = $doc_uuid LIMIT 1;",
                {"doc_uuid": doc_uuid},
            )
        )
        if (
            probe
            and probe[0].get("cost_flush_run") == flush_run
            and int(probe[0].get("cost_flush_seq") or 0) >= flush_seq
        ):
            return True  # watermark replay — the first attempt committed it
        if probe:
            logger.warning(
                "[Worker] Incremental cost flush for %s (+%s) did not commit — superseded by a newer delivery or lost to conflict",
                doc_uuid,
                delta,
            )
        else:
            logger.error(
                "[Worker] Incremental cost flush matched no document for %s (+%s) — document deleted mid-pipeline, spend uncommitted",
                doc_uuid,
                delta,
            )
        return False
    except Exception as exc:
        logger.warning("[Worker] Incremental cost flush failed for %s (+%s): %s", doc_uuid, delta, exc)
        return False


def _flushed_chunk_cost(doc_uuid: str, chunk_cost: Decimal, flush_run: str, flush_seq: int) -> Decimal:
    """Flush one chunk's cost to the document row, returning the committed amount.

    Zero-cost chunks skip the write entirely; flush failures contribute nothing
    so the uncommitted remainder is carried into the boundary write.
    """
    if chunk_cost <= 0 or not flush_run:
        return Decimal("0.0")
    return chunk_cost if _flush_incremental_cost(doc_uuid, chunk_cost, flush_run, flush_seq) else Decimal("0.0")


def _read_committed_cost(doc_uuid: str) -> Decimal | None:
    """Read the document's committed cost_usd, or None when unreadable.

    Shared by the flush baseline snapshot and the end-of-stage recovery diff."""
    try:
        if is_offline():
            from extractor.models import SourceDocument
            from extractor.surreal.surreal_documents import offline_document_lookup_kwargs

            row = (
                SourceDocument.objects.filter(**offline_document_lookup_kwargs(doc_uuid))
                .values_list("cost_usd", flat=True)
                .first()
            )
            if row is None:
                return None
            return Decimal(str(row))
        rows = surreal_db.first_result(
            surreal_db.run(
                "SELECT cost_usd FROM documents WHERE doc_uuid = $doc_uuid;",
                {"doc_uuid": doc_uuid},
            )
        )
        if not rows:
            return None
        return Decimal(str(rows[0].get("cost_usd") or 0))
    except Exception as exc:
        logger.warning("[Worker] Committed-cost read failed for %s: %s", doc_uuid, exc)
        return None


def _stage2_chunk_halt_reason(doc_uuid: str) -> str | None:
    """Return the halt reason when the next chunk must not be refined, else None.

    Two independent gates guard every paid chunk call: document liveness
    (cancellation, deletion, or supersession makes the outcome pure spend
    waste because the persistence fence discards it) and the monthly budget
    (a large document can contain dozens of chunks while the stage-level gate
    runs only once before the loop).
    """
    if not check_pipeline_active(doc_uuid):
        return "pipeline no longer active"
    try:
        enforce_monthly_budget()
    except (BudgetExceededException, RuntimeError) as budget_err:
        return f"budget gate: {budget_err}"
    return None


def _refine_chunk_adaptive(
    chunk: str, selected_model: str, flex_first: bool, idx: int, total_chunks: int
) -> tuple[RefinementResult, bool]:
    """Run one refinement chunk, adapting the flex probe to serving latency.

    Returns the chunk results plus the flex-first flag for subsequent chunks:
    once any call exceeds the wall-clock budget, the minutes-scale tier stops
    being worth the compounding deadline risk and the loop serves standard.
    """
    chunk_started = time.monotonic()
    chunk_results = run_stage2_editorial_refinement(chunk, model_name=selected_model, flex_first=flex_first)
    if flex_first and time.monotonic() - chunk_started > _STAGE2_FLEX_BUDGET_SECONDS:
        logger.warning(
            "[Worker] Stage 2 chunk %d/%d exceeded the flex latency budget; remaining chunks serve standard tier.",
            idx,
            total_chunks,
        )
        flex_first = False
    return chunk_results, flex_first


def _refine_one_chunk(
    chunk: str,
    selected_model: str,
    flex_first: bool,
    idx: int,
    total_chunks: int,
    doc_uuid: str,
    flush_run: str,
) -> tuple[RefinementResult | None, bool, Decimal, Decimal, int, int]:
    """Refine one chunk and flush its cost, returning (results, flex_first, flushed, attempted).

    A failed chunk returns no results and zero flush — the caller fills the
    raw text back so a partial pass never masquerades as complete. An
    abnormal-finish rejection still billed its tokens: the rejection spend is
    flushed at the chunk's own sequence (one attempt per chunk per execution,
    so success and rejection never share the pair) and reported as attempted
    so the recovery clamp accounts it (CodeRabbit round-1 on #577)."""
    flex_first_out = flex_first
    try:
        chunk_results, flex_first_out = _refine_chunk_adaptive(chunk, selected_model, flex_first, idx, total_chunks)
    except AbnormalFinishError as rejection:
        rejection_cost = calculate_billed_cost(
            rejection.billed_model or selected_model,
            rejection.input_tokens,
            rejection.output_tokens,
            served_flex=rejection.served_flex,
        )
        # Rejection flushes are additive-only (no boundary leg ever re-adds
        # them) and a redelivery re-bills genuinely — so each uses a fresh
        # nonce rather than the execution's sequence: the watermark still
        # dedupes transport retries of THIS flush, while a redelivered
        # execution's new spend is never swallowed by it.
        # When incremental flushing is disabled (baseline unreadable), the
        # rejection must NOT flush either: an ambiguous commit could not be
        # detected by the baseline-less recovery diff, and the boundary write
        # would re-add it (CodeRabbit round-2 on #577). Returning the cost as
        # unflushed lets the boundary record it exactly once — the same
        # bounded degradation as the success lane.
        flushed = Decimal("0.0")
        if flush_run and _flush_incremental_cost(doc_uuid, rejection_cost, uuid.uuid4().hex, 1):
            flushed = rejection_cost
        logger.warning(
            "[Worker] Stage 2 chunk %d/%d rejected abnormally (%s) — flushed billed spend %s",
            idx,
            total_chunks,
            rejection.finish_reason or "unknown",
            rejection_cost,
        )
        return None, flex_first_out, flushed, rejection_cost, rejection.input_tokens, rejection.output_tokens
    except Exception as chunk_err:
        logger.exception("[Worker] Stage 2 chunk %d/%d failed: %s", idx, total_chunks, chunk_err)
        return None, flex_first_out, Decimal("0.0"), Decimal("0.0"), 0, 0
    chunk_cost = Decimal(str(chunk_results["cost_usd"]))
    flushed = _flushed_chunk_cost(doc_uuid, chunk_cost, flush_run, idx)
    return chunk_results, flex_first_out, flushed, chunk_cost, 0, 0


def _apply_flush_recovery(
    doc_uuid: str, baseline_cost: Decimal | None, flush_attempts: dict[int, Decimal], flushed_cost: Decimal
) -> Decimal:
    """Correct the committed tally by diffing the document's committed cost.

    A flush whose transport retries all exhausted reported False, yet its
    final attempt may have committed — counting only helper-confirmed flushes
    would re-add that delta in the boundary remainder. Watermark-order
    reasoning cannot represent holes (seq 1 lost pre-commit, seq 2 committed:
    the watermark covers both ordinals but only one delta exists), while the
    flush lane is the ONLY writer of cost_usd mid-stage under the single-
    writer pipeline invariant — so ``current - baseline`` is exactly the
    committed total, holes included (CodeRabbit PRRT_kwDOTRHqtc7H57EA). The
    result is clamped to the attempted total: a larger diff means a second
    writer violated the invariant, and over-subtracting would erase spend."""
    attempted_total = sum(flush_attempts.values(), Decimal("0.0"))
    if flushed_cost >= attempted_total or baseline_cost is None:
        return flushed_cost
    current = _read_committed_cost(doc_uuid)
    if current is None:
        return flushed_cost
    diff_committed = max(Decimal("0.0"), min(current - baseline_cost, attempted_total))
    if diff_committed > flushed_cost:
        logger.info(
            "[Worker] Flush recovery diff for %s: committed %s of %s attempted (helper confirmed %s)",
            doc_uuid,
            diff_committed,
            attempted_total,
            flushed_cost,
        )
        return diff_committed
    return flushed_cost


def _collect_chunk_metadata(chunk_results: RefinementResult, yaml_metadata_block: str, qa_dataset: list[Any]) -> str:
    """Fold one chunk's yaml/qa metadata into the pass-level accumulators.

    Returns the yaml block to keep: the first non-empty one wins because
    chunk 1 carries the title page but a failed refinement there must not
    discard metadata produced by later chunks."""
    if not yaml_metadata_block:
        yaml_metadata_block = chunk_results["yaml_metadata"]
    for qa in chunk_results.get("qa_dataset", []):
        if len(qa_dataset) < 20:
            qa_dataset.append(qa)
    return yaml_metadata_block


def _flush_stage2_remainder(
    doc_uuid: str,
    flush_run: str,
    flush_baseline: Decimal | None,
    flush_attempts: dict[int, Decimal],
    flushed_cost: Decimal,
    stage2_cost: Decimal,
    total_chunks: int,
) -> tuple[Decimal, Decimal, bool]:
    """Reconcile the committed tally, flush the unflushed remainder, and report cache eligibility.

    Verdict-independent accounting: the remainder flush is the last spend
    write before the boundary, so no later read would reconcile a
    committed-but-misreported increment — the boundary would re-add it and
    double-count. Recording the attempt and re-running the recovery diff
    afterwards makes the final tally read-derived truth regardless of what
    the flush verdict reported."""
    flushed_cost = _apply_flush_recovery(doc_uuid, flush_baseline, flush_attempts, flushed_cost)
    remainder = max(Decimal("0.0"), stage2_cost - flushed_cost)
    cache_spend_committed = remainder <= 0
    if remainder > 0 and flush_run:
        flush_attempts[total_chunks + 1] = remainder
        if _flush_incremental_cost(doc_uuid, remainder, flush_run, total_chunks + 1):
            # A helper-confirmed commit is credited BEFORE the recovery re-run:
            # when the confirmation read afterwards fails, the diff cannot
            # correct anything and an uncredited confirmed commit would be
            # re-added at the boundary (CodeRabbit round-2 on #577). The
            # recovery diff is replacement-max semantics, never additive, so
            # pre-crediting cannot double-count against a successful read —
            # the read-derived tally already includes this commit.
            flushed_cost += remainder
        flushed_cost = _apply_flush_recovery(doc_uuid, flush_baseline, flush_attempts, flushed_cost)
        cache_spend_committed = flushed_cost >= stage2_cost
    return flushed_cost, remainder, cache_spend_committed


def _cache_completed_refinement(
    refine_cache_key: str,
    refined_markdown: str,
    all_refined: bool,
    cache_spend_committed: bool,
    yaml_metadata_block: str,
    qa_dataset: list[Any],
    doc_uuid: str,
    remainder: Decimal,
) -> None:
    """Write the refinement cache only for complete results with committed spend.

    A partial result (failed or budget/liveness-truncated chunks filled with
    raw text) cached without a TTL would permanently suppress re-refinement
    of this file and propagate the degraded output to same-owner re-uploads
    of the same bytes. Bounded TTL: refinement content is user document
    text — permanent retention defeated deletion/GDPR erasure (audit round 9
    R9-2). 24h covers every redelivery/dedupe convergence window while leaked
    keys expire instead of accumulating forever."""
    if not (refine_cache_key and refined_markdown and all_refined):
        return
    if cache_spend_committed:
        # Existence-fenced write (same resurrection closure as the OCR
        # cache — CodeRabbit round-2 on #577).
        surreal_db.kv_cache_set_if_document_exists(
            refine_cache_key,
            {
                "refined_markdown": refined_markdown,
                "yaml_metadata": yaml_metadata_block,
                "qa_dataset": qa_dataset,
            },
            doc_uuid,
            ttl_seconds=86400,
        )
    else:
        logger.warning(
            "[Worker] Refinement cache write skipped for %s — %s uncommitted spend remains; "
            "boundary accounting proceeds normally",
            doc_uuid,
            remainder,
        )


def _execute_stage2_chunks_refinement(
    raw_markdown: str, selected_model: str, refine_cache_key: str, doc_uuid: str
) -> Stage2Result:
    """Process markdown chunks through LLM editorial refinement."""

    chunks = split_markdown_into_chunks(raw_markdown)
    total_chunks = len(chunks)

    refined_parts: list[str] = []
    yaml_metadata_block = ""
    qa_dataset: list[Any] = []
    stage2_cost = Decimal("0.0")
    flushed_cost = Decimal("0.0")
    stage2_input_tokens = 0
    stage2_output_tokens = 0

    all_refined = True
    # Adaptive flex: refinement chunks share one delivery deadline, and
    # incomplete refinements are not cached — a redelivery reruns every
    # completed chunk at full price. Flex latency compounds per chunk, so once
    # any chunk call degrades past the budget signal, remaining chunks skip the
    # minutes-scale probe and serve standard: the savings of the tier are not
    # worth systematic deadline blowout with duplicated provider spend.
    flex_first = True
    # Per-execution flush nonce: transport retries of one logical flush replay
    # the same (run, seq) pair and dedupe at the watermark, while a redelivered
    # pipeline execution generates a fresh nonce so its genuinely-new spend is
    # never swallowed by the previous attempt's watermark.
    flush_run = uuid.uuid4().hex
    flush_attempts: dict[int, Decimal] = {}
    # Baseline for the recovery diff: the flush lane is the only writer of
    # cost_usd mid-stage, so end-of-stage minus this snapshot is exactly the
    # committed flush total regardless of which individual flushes reported
    # success. When the baseline is unreadable the execution must NOT flush
    # incrementally at all: an ambiguous-commit flush without a baseline has
    # no recovery path, and the boundary write would double-count it
    # (CodeRabbit PRRT_kwDOTRHqtc7H7OjU). Boundary-only accounting for one
    # execution is the bounded degradation — correctness preserved, cost
    # visibility deferred to stage end, exactly the pre-flush behavior.
    flush_baseline = _read_committed_cost(doc_uuid)
    if flush_baseline is None:
        logger.warning(
            "[Worker] Committed-cost baseline unreadable for %s — incremental flushing disabled for this execution",
            doc_uuid,
        )
        flush_run = ""
    for idx, chunk in enumerate(chunks, 1):
        halt_reason = _stage2_chunk_halt_reason(doc_uuid)
        if halt_reason is not None:
            logger.warning(
                "[Worker] Stage 2 halted refinement at chunk %d/%d: %s",
                idx,
                total_chunks,
                halt_reason,
            )
            all_refined = False
            refined_parts.extend(chunks[idx - 1 :])
            break
        chunk_results, flex_first, flushed, attempted, rejection_in, rejection_out = _refine_one_chunk(
            chunk, selected_model, flex_first, idx, total_chunks, doc_uuid, flush_run
        )
        if attempted > 0:
            flush_attempts[idx] = attempted
        flushed_cost += flushed
        if chunk_results is None:
            # A rejection's cost/tokens join the stage totals: they are spend
            # this stage genuinely incurred, and both legs must stay
            # apples-to-apples or the remainder arithmetic subtracts rejection
            # flushes from success costs (CodeRabbit round-1 on #577).
            stage2_cost += attempted
            stage2_input_tokens += rejection_in
            stage2_output_tokens += rejection_out
            all_refined = False
            refined_parts.append(chunk)
            continue

        refined_parts.append(chunk_results["refined_markdown"])
        yaml_metadata_block = _collect_chunk_metadata(chunk_results, yaml_metadata_block, qa_dataset)

        chunk_cost = Decimal(str(chunk_results["cost_usd"]))
        stage2_cost += chunk_cost
        stage2_input_tokens += chunk_results["input_tokens"]
        stage2_output_tokens += chunk_results["output_tokens"]

    refined_markdown = "\n\n---\n\n".join(p for p in refined_parts if p.strip())

    # Production-time cost commitment (audit round 9 review on #577, replacing
    # the reattachment design): reconcile the true committed tally FIRST (the
    # read is exact under the single-writer invariant — ambiguous per-chunk
    # verdicts cannot mislead it), then flush the unflushed remainder, and
    # only then make the result reusable through the cache. A cache entry can
    # therefore only exist when its production spend already landed, so hits
    # correctly attach zero cost — the R9-1 evasion (producer dying before
    # its boundary commit) is impossible for anything cacheable. Since the
    # round-3 redesign the boundary write is absolute (baseline + full stage
    # cost), so this remainder flush no longer carries correctness weight at
    # all: it exists for budget-gate observability (mid-stage spend visible
    # within one chunk of latency) and for exactness of the committed tally
    # should the stage abort before its boundary — the read-derived
    # computation keeps that observability honest even under ambiguous
    # per-chunk verdicts.
    flushed_cost, remainder, cache_spend_committed = _flush_stage2_remainder(
        doc_uuid, flush_run, flush_baseline, flush_attempts, flushed_cost, stage2_cost, total_chunks
    )
    _cache_completed_refinement(
        refine_cache_key,
        refined_markdown,
        all_refined,
        cache_spend_committed,
        yaml_metadata_block,
        qa_dataset,
        doc_uuid,
        remainder,
    )

    return Stage2Result(
        refined_markdown=refined_markdown,
        yaml_metadata=yaml_metadata_block,
        qa_dataset=qa_dataset,
        cost_usd=stage2_cost,
        input_tokens=stage2_input_tokens,
        output_tokens=stage2_output_tokens,
        all_refined=all_refined,
        flushed_cost_usd=flushed_cost,
        baseline_cost_usd=flush_baseline,
    )


def _refine_cache_hit_result(cached_refine: dict[str, Any]) -> Stage2Result:
    """Build the Stage2Result for a refinement cache hit.

    Zero-cost — correct, not evasion: production spend commits strictly
    before the cache write that makes any hit reachable (audit round 9
    review on #577; the reattachment design double-counted whenever the
    producer's commit partially landed). Informational cost fields written
    during the brief reattachment window are never consumed."""
    return Stage2Result(
        refined_markdown=cached_refine["refined_markdown"],
        yaml_metadata=cached_refine.get("yaml_metadata", ""),
        qa_dataset=cached_refine.get("qa_dataset", []),
        cost_usd=Decimal("0.0"),
        input_tokens=0,
        output_tokens=0,
    )


def run_refinement_stage(raw_markdown: str, doc_uuid: str) -> DocumentRecord:
    """Stage 2: Editorial reasoning refinement."""
    doc = surreal_db.get_document(doc_uuid)
    if not doc:
        raise ValueError(f"Document {doc_uuid} not found")
    logger.info("[Worker] Launching Stage 2 Refinement for Document UUID: %s", doc_uuid)

    existing_refined = doc.get("refined_markdown") or ""
    existing_yaml = doc.get("yaml_metadata") or ""
    file_hash = doc.get("file_hash") or ""
    # Tenant-scope the content-addressed cache like the OCR cache: identical
    # bytes uploaded by different owners must not share derived refinement
    # output (yaml metadata, QA dataset) across tenants.
    refine_key = f"refine:{ocr_cache_owner(doc)}:{file_hash}" if file_hash else ""
    cached_refine = surreal_db.kv_cache_get(refine_key) if refine_key else None

    # refinement_complete False marks a budget/liveness-halted pass whose
    # tail was filled with raw text: length alone cannot distinguish it from
    # a healthy refinement, so the gate must consult the flag — otherwise the
    # degraded content is baked in permanently and no retry can repair it.
    # NONE (pre-field rows) reads as the era default: complete.
    refinement_incomplete = doc.get(REFINEMENT_COMPLETE) is False
    if (
        not refinement_incomplete
        and len(existing_refined.strip()) > _MIN_REUSABLE_REFINED_CHARS
        and len(existing_yaml.strip()) > _MIN_REUSABLE_YAML_CHARS
    ):
        logger.info("[Worker/Stage 2] Reusing existing refined_markdown for Document UUID: %s", doc_uuid)
        return doc

    try:
        settings_obj = surreal_db.get_or_create_system_settings_record()
        selected_model = settings_obj.get("selected_model", "auto")
    except Exception as settings_err:
        # Round-20 MIDW-F2: fail closed in production — the refinement model
        # pin is the same governance enforcement input as the gateway's.
        from extractor.surreal.surreal_offline_store import is_offline

        if not is_offline():
            raise
        logger.warning("[Stage2] Could not fetch system settings: %s", settings_err)
        selected_model = "auto"

    if isinstance(cached_refine, dict) and cached_refine.get("refined_markdown"):
        logger.info("[Worker/Stage 2] Found cached Refinement result for file_hash %s", file_hash)
        stage2_result = _refine_cache_hit_result(cached_refine)
    else:
        stage2_result = _execute_stage2_chunks_refinement(raw_markdown, selected_model, refine_key, doc_uuid)

    parsed_meta = parse_yaml_metadata(
        stage2_result.yaml_metadata,
        default_title=doc.get("title", ""),
        default_author=doc.get("author", ""),
        default_lang=doc.get("language", ""),
        default_doc_type=doc.get("document_type", ""),
    )

    return _persist_stage2_results(doc, doc_uuid, parsed_meta, stage2_result)


def _persist_stage2_results(
    doc: DocumentRecord,
    doc_uuid: str,
    parsed_meta: dict[str, str | None],
    stage2_result: Stage2Result,
) -> DocumentRecord:
    """Save stage 2 refined content, token usage, and metadata to SurrealDB."""
    doc_ref = surreal_db.get_document(doc_uuid)
    if not doc_ref or not check_pipeline_active(doc_uuid):
        # Orphaned-spend visibility (audit round 9 R9-7): the uncommitted
        # remainder evaporates from accounting here — the committed flush leg
        # is captured by the deletion-time cost flush, but this in-flight
        # remainder exists nowhere durable. Proper attribution needs an
        # additive reconciliation path: document_spend_reconciliations is
        # delete+create whole-document keyed, so two writers would clobber
        # each other. Until that schema lands, log the evaporating amount
        # loudly rather than losing it silently.
        orphaned = stage2_result.cost_usd - stage2_result.flushed_cost_usd
        if orphaned > 0:
            logger.error(
                "[Stage 2] SPEND-ORPHAN doc=%s uncommitted_cost=%s (total stage cost %s, flushed %s) — incurred but never recorded",
                doc_uuid,
                orphaned,
                stage2_result.cost_usd,
                stage2_result.flushed_cost_usd,
            )
        logger.warning("[Stage 2] Pipeline no longer active for %s; aborting stage 2 update.", doc_uuid)
        return doc

    _update_doc_metadata(doc_ref, parsed_meta)

    # ``or 0`` instead of a .get default: rows predating the schemafull
    # DEFAULT 0 (and restore/import survivors) can carry present-but-NONE
    # token fields — ``None + int`` would TypeError every retry, stranding the
    # document in REFINING until the reaper burns its retry budget to FAILED
    # with the stage-1 spend already sunk. The stage-1 accumulation in
    # tasks_entry.py uses the same hardened idiom.
    input_tokens = (doc_ref.get("input_tokens") or 0) + stage2_result.input_tokens
    output_tokens = (doc_ref.get("output_tokens") or 0) + stage2_result.output_tokens
    if stage2_result.baseline_cost_usd is not None:
        # Absolute boundary write (round-3 redesign, the pattern stage 1
        # already uses): baseline read before any flush could commit, plus
        # the FULL stage cost. Under the single-writer invariant the only
        # interim writers of cost_usd are this execution's own flushes — all
        # of which are part of the stage total — so writing the total over
        # the baseline makes every flush verdict irrelevant to correctness:
        # an ambiguous chunk commit can no longer double-count through the
        # remainder or the boundary however the recovery reads turn out
        # (CodeRabbit round-3 on #577). The flush lane's role degrades to
        # what it was always meant to be — budget-gate observability.
        cost_usd = float(stage2_result.baseline_cost_usd + stage2_result.cost_usd)
    else:
        # Baseline unreadable → incremental flushing was disabled for the
        # whole execution (flush_run blanked), so nothing committed mid-stage
        # and the unflushed remainder IS the full stage cost. The fresh-read
        # increment is exactly correct in that case.
        cost_usd = float(
            Decimal(str(doc_ref.get("cost_usd") or 0.0)) + (stage2_result.cost_usd - stage2_result.flushed_cost_usd)
        )

    updated_data: DocumentWritePayload = {
        "refined_markdown": stage2_result.refined_markdown,
        "yaml_metadata": stage2_result.yaml_metadata,
        "qa_dataset": stage2_result.qa_dataset,
        # A halted/failed refinement persists raw-filled tails marked
        # incomplete — the reuse gate honors the flag so a retry re-runs the
        # pass instead of baking degraded content in permanently. Mirrors the
        # cache-side guard, which already refuses partial results.
        REFINEMENT_COMPLETE: stage2_result.all_refined,
        "title": doc_ref.get("title"),
        "author": doc_ref.get("author"),
        "language": doc_ref.get("language"),
        "document_type": doc_ref.get("document_type"),
        "semantic_signature": doc_ref.get("semantic_signature"),
        "publisher": doc_ref.get("publisher"),
        "publication_year": doc_ref.get("publication_year"),
        "license_type": doc_ref.get("license_type"),
        "doi": doc_ref.get("doi"),
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cost_usd": cost_usd,
        "status": DocumentStatus.EMBEDDING,
    }
    updated = surreal_db.update_document(doc_uuid, updated_data)

    # A fenced-out write yields None — do not broadcast a status the write
    # never applied; fall back to the merged view like tasks_entry does. The
    # pipeline's next check_pipeline_active fence still aborts cancelled work.
    if updated:
        broadcast_status_change(doc_uuid, DocumentStatus.EMBEDDING, owner_id=doc.get("uploaded_by_id"))
        return updated
    merged: dict[str, Any] = dict(doc_ref)
    merged.update(updated_data)
    return cast(DocumentRecord, merged)


def _finalize_stage3_completion(doc_uuid: str, page_count: int, retention_days: int) -> DocumentRecord | None:
    """Write the shared COMPLETED payload (expiry + page count) for stage 3."""
    expires_at = timezone.now() + timedelta(days=retention_days)
    updated = surreal_db.update_document(
        doc_uuid,
        {
            "page_count": page_count,
            "status": DocumentStatus.COMPLETED,
            "expires_at": format_datetime(expires_at),
        },
    )
    if updated:
        # Answers generated during the processing window were grounded in the
        # pre-restart chunks — old chunks stay queryable until recreate_chunks
        # lands here, and the requeue-time purge cannot reach cache entries
        # written after it. The owner scope key hashes the document uuid SET,
        # which never changes for an in-place re-completion, so without this
        # closing purge those stale entries would serve for the rest of their
        # 7-day TTL. (The unrestricted staff scope is incidentally repartitioned
        # by the corpus fingerprint's newest-completion leg; scoped users are
        # not.) Mirrors the re-embed path's completion purge. Failure-isolated
        # inside the helper. On a first completion there is nothing to delete —
        # the no-op keeps the re-processing contract uniform.
        surreal_db.invalidate_document_rag_caches(doc_uuid)
    return updated


def _complete_stage3_empty_chunks(doc: DocumentRecord, doc_uuid: str, retention_days: int) -> DocumentRecord | None:
    """Handle stage 3 completion when no semantic chunks are generated."""
    if not check_pipeline_active(doc_uuid):
        logger.warning("[Stage 3] Pipeline no longer active for %s; aborting empty-chunks completion.", doc_uuid)
        return None

    surreal_db.delete_chunks(doc_uuid)
    existing_page_count = doc.get("page_count") or 0
    return _finalize_stage3_completion(doc_uuid, max(0, existing_page_count), retention_days)


def _complete_stage3_chunks(
    doc: DocumentRecord, doc_uuid: str, chunks: list[str], chunk_payloads: list[ChunkRecord], retention_days: int
) -> DocumentRecord | None:
    """Handle stage 3 completion when semantic chunks are successfully generated."""
    surreal_db.recreate_chunks(doc_uuid, chunk_payloads)

    existing_page_count = doc.get("page_count") or 0
    final_page_count = existing_page_count if existing_page_count > 0 else len(chunks)
    return _finalize_stage3_completion(doc_uuid, final_page_count, retention_days)


def run_chunking_stage(text_for_chunks: str, doc_uuid: str) -> DocumentRecord | None:
    """
    Stage 3: Semantic chunking and SurrealDB HNSW vector embedding.
    """
    doc = surreal_db.get_document(doc_uuid)
    if not doc:
        raise ValueError(f"Document {doc_uuid} not found")
    logger.info("[Worker] Segmenting markdown for Document UUID: %s", doc_uuid)

    lang = (doc.get("language") or "").lower()
    chunk_size = chunk_size_for_language(lang)
    chunks = chunk_document_semantically(text_for_chunks, max_chunk_size=chunk_size)

    retention_days = int(getattr(settings, "DATA_RETENTION_DAYS", 30))

    if chunks:
        # Liveness fence BEFORE the paid embedding pass: if the document was
        # cancelled, deleted, or superseded, the recreate fence below would
        # discard the outcome either way — embeddings purchased first are pure
        # spend waste.
        pre_doc = surreal_db.get_document(doc_uuid)
        if not pre_doc or not check_pipeline_active(doc_uuid):
            logger.warning(
                "[Worker] Document %s inactive before Stage 3 embeddings. Aborting before paid calls.",
                doc_uuid,
            )
            return None

        try:
            embeddings = generate_surreal_embeddings(
                chunks,
                model_name=settings.GEMINI_EMBEDDING_MODEL,
                halt_check=lambda: not check_pipeline_active(doc_uuid),
                # Round-15 TENANT-T1: reuse draws only from this tenant's own
                # documents plus the public corpus — never cross-tenant.
                reuse_scope_owner_id=str(pre_doc.get("uploaded_by_id") or ""),
            )
        except EmbeddingPassHalted:
            logger.warning(
                "[Worker] Document %s halted mid embedding pass; aborting before further paid calls.",
                doc_uuid,
            )
            return None
        doc_lang = doc.get("language") or ""
        chunk_payloads = [
            build_chunk_payload(i, chunk_text, emb, doc_lang)
            for i, (chunk_text, emb) in enumerate(zip(chunks, embeddings))
        ]

        # Delete old SurrealDB chunks first, then insert new ones atomically.
        # BUG-13: If the document was deleted mid-flight, recreate_chunks would
        # insert orphaned vector chunks for a non-existent document, polluting
        # RAG search results. Abort the pipeline if the doc no longer exists.
        fresh_doc = surreal_db.get_document(doc_uuid)
        if not fresh_doc or not check_pipeline_active(doc_uuid):
            logger.warning(
                "[Worker] Document %s was deleted mid-pipeline (Stage 3). "
                "Aborting recreate_chunks to avoid orphaned vector entries.",
                doc_uuid,
            )
            return None
        updated = _complete_stage3_chunks(doc, doc_uuid, chunks, chunk_payloads, retention_days)
    else:
        updated = _complete_stage3_empty_chunks(doc, doc_uuid, retention_days)

    if not updated:
        return None
    broadcast_status_change(doc_uuid, DocumentStatus.COMPLETED, owner_id=doc.get("uploaded_by_id"))
    return updated


def check_pipeline_active(doc_uuid: str) -> bool:
    """
    Check if a document pipeline is still active and valid to continue.
    Returns False if the document was deleted, marked FAILED/canceled by the
    user, or superseded — when this delivery's task name no longer matches the
    document's cloud_task_name a newer delivery owns the pipeline and this
    worker must stop fencing writes.
    """
    doc = surreal_db.get_document(doc_uuid)
    if not doc:
        logger.info("[Worker] Document %s was deleted. Aborting pipeline.", doc_uuid)
        return False
    expected_task = document_task_name.get()
    if (
        doc.get("status") == DocumentStatus.FAILED
        or doc.get(CANCEL_REQUESTED)
        or (expected_task and doc.get(CLOUD_TASK_NAME) != expected_task)
    ):
        logger.info("[Worker] Document %s was cancelled or failed. Aborting pipeline.", doc_uuid)
        return False
    return True


_HEARTBEAT_INTERVAL_SECONDS = 60.0
# Heartbeat coverage must reach near the end of the dispatch lifetime: the
# reaper fires at last-beat + staleness, so the invariant is
# staleness > dispatch_deadline(1740) - heartbeat_max + interval + safety.
# A max of 1500 with 300s staleness left zero safety margin — one GIL-starved
# beat and the reaper duplicated a legitimately running execution (audit
# round 9 R9-6 / lens B3 PROBE-HEARTBEAT-SCHEDULE). 1650 covers work until
# near-death while still bounding a genuinely hung pipeline's zombie beats.
_HEARTBEAT_MAX_SECONDS = 1650.0


def start_pipeline_heartbeat(doc_uuid: str) -> threading.Event:
    """Refresh document.updated_at while pipeline stages run.

    The stale-task reaper keys off updated_at; without a heartbeat a single
    long-but-healthy stage (>5 min) looks identical to a dead worker and gets
    re-enqueued, duplicating LLM spend and churning the task-identity fence.
    The beat is fenced to this delivery's cloud_task_name so a superseded
    worker cannot keep a dead document looking alive.
    """
    stop = threading.Event()
    expected_task = document_task_name.get()
    deadline = time.monotonic() + _HEARTBEAT_MAX_SECONDS

    def _beat() -> None:
        while not stop.wait(_HEARTBEAT_INTERVAL_SECONDS) and time.monotonic() < deadline:
            try:
                surreal_db.touch_document(doc_uuid, expected_task=expected_task)
            except Exception as exc:
                logger.debug("[Worker] Heartbeat touch failed for %s: %s", doc_uuid, exc)

    threading.Thread(target=_beat, daemon=True, name=f"doc-hb-{doc_uuid}").start()
    return stop
