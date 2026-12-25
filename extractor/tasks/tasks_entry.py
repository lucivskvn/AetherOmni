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

"""
KORDA Async Worker — Stage-1 Ingestion & Pipeline Entry

Owns Stage 1 (OCR / local parsing acquisition) and the top-level task
entry points (``process_document_task``, ``reembed_edited_document_task``)
that sequence the stages. Stage-2 refinement and Stage-3 chunking live in
``tasks_pipeline.py``; webhook receivers live in ``task_handlers.py``;
dispatch lives in ``cloud_tasks.py``.

Pipeline: Stage 1 (Gemini Multimodal OCR) → Stage 2 (Editorial Refinement)
          → Stage 3 (SurrealDB Semantic Chunking + Vector Embeddings)

All task functions receive a `payload` dict (as dispatched by cloud_tasks.enqueue).
The task_handlers.TASK_REGISTRY maps task_name → function.

This module holds the orchestration bodies; ``extractor.tasks`` re-exports the
surface so existing ``extractor.tasks.*`` imports and ``mock.patch`` targets
keep resolving.

Error contract: raises contract/backend failures that route to the task
failure handler; per-document degrade paths (missing rows, cancelled work)
return sentinel outcomes instead of raising.
"""

from __future__ import annotations

import logging
import os
import tempfile
import traceback
import urllib.parse
import uuid
from collections.abc import Callable
from dataclasses import asdict
from decimal import Decimal
from typing import Any, cast

from django.conf import settings
from django.utils import timezone

from extractor import surreal_db
from extractor.document_record import DocumentRecord, DocumentWritePayload
from extractor.documents.document_chunking import build_chunk_payload, chunk_document_semantically
from extractor.documents.document_projection import (
    DocumentLike,
    DocumentView,
    doc_field,
    extract_clean_doc_uuid,
    resolve_user_by_id,
)
from extractor.documents.file_ingest import (
    convert_csv_local_to_markdown,
    convert_excel_local_to_markdown,
    convert_json_local_to_markdown,
    convert_txt_local_to_markdown,
    extract_pdf_local,
)
from extractor.llm.llm_gateway import (
    MODEL_GEMINI_FLASH_LITE,
    AbnormalFinishError,
    BudgetExceededException,
    enforce_monthly_budget,
)
from extractor.llm.llm_pricing import calculate_billed_cost
from extractor.llm.llm_stages import run_stage1_multimodal_ocr
from extractor.log_security import logsafe
from extractor.models import AuditAction, DocumentStatus, SourceDocument
from extractor.rag.rag_embeddings import EmbeddingPassHalted, generate_surreal_embeddings
from extractor.surreal.surreal_offline_store import is_offline
from extractor.task_state import (
    IN_FLIGHT_STATUSES,
    PENDING_OPERATION,
    TaskPayload,
    document_task_name,
    payload_document_ref,
)
from extractor.tasks.stage_results import Stage1Result
from extractor.tasks.tasks_parsing import (
    chunk_size_for_language,
    determine_actual_page_count,
    extract_cached_ocr,
    fallback_doc_type,
    ocr_cache_key,
)
from extractor.tasks.tasks_pipeline import (
    _flush_incremental_cost,
    check_pipeline_active,
    run_chunking_stage,
    run_refinement_stage,
    start_pipeline_heartbeat,
)
from extractor.utils import AuditEvent, broadcast_status_change, log_audit_event

logger = logging.getLogger(__name__)

# Minimum prior-output length for the Stage-1 reuse gate: shorter values are
# treated as absent so a stub/whitespace raw_markdown cannot suppress re-runs.
_MIN_REUSABLE_RAW_CHARS = 20

# Explicit star-export surface for ``extractor.tasks``: only the names with
# demonstrated package-level consumers — the two task entry points used by
# the task_handlers registry and tests, and ``fallback_doc_type`` (test
# import). Everything else is imported from ``tasks_entry`` or its
# satellites directly.
__all__ = [
    "fallback_doc_type",
    "process_document_task",
    "reembed_edited_document_task",
]


def _fail_document(doc_uuid: str, error_message: str, details: str, log_audit: bool = True) -> None:
    """
    Handles pipeline failures atomically: sets status=FAILED, saves error log,
    optionally writes AuditLog, and broadcasts the status change over Supabase Realtime.
    """
    doc = surreal_db.get_document(doc_uuid)
    if not doc:
        logger.error("[Worker] Cannot fail document %s — does not exist.", doc_uuid)
        return

    # Status-guarded write: a stage may have already reached a terminal state
    # (e.g. COMPLETED) before a post-completion audit/broadcast error surfaced
    # here. Never flap a terminal document back to FAILED.
    failed = surreal_db.update_document_lifecycle_if_status(
        doc_uuid,
        {"status": DocumentStatus.FAILED, "error_message": error_message},
        allowed_statuses=IN_FLIGHT_STATUSES,
    )
    if failed is None:
        logger.info(
            "[Worker] Document %s already in a terminal state; skipping FAILED write for: %s",
            doc_uuid,
            details,
        )
        return

    if log_audit:
        uploaded_by_id = doc.get("uploaded_by_id")
        user = resolve_user_by_id(uploaded_by_id)
        log_audit_event(
            AuditEvent(
                action=AuditAction.EXTRACTION_FAILED,
                user=user,
                actor_id=uploaded_by_id,
                document=doc,
                details=details,
            )
        )

    try:
        broadcast_status_change(doc_uuid, DocumentStatus.FAILED, owner_id=doc.get("uploaded_by_id"))
    except Exception as exc:
        logger.debug("[Worker] Failed to broadcast status failure: %s", exc)


def _user_facing_stage_error(stage_name: str, exc: Exception) -> str:
    """Bounded, user-safe failure summary — full tracebacks stay in logs only."""
    return f"{stage_name} failed: {exc!s}"[:500]


def _handle_stage_failure(doc_uuid: str, stage_name: str, exception: Exception) -> None:
    """Centralised failure handler — logs traceback and delegates to _fail_document."""
    err_msg = traceback.format_exc()
    logger.error(
        "[Worker] %s failed for document %s:\n%s",
        stage_name,
        doc_uuid,
        err_msg,
    )
    pending_spend = getattr(exception, "unflushed_spend", None)
    if pending_spend:
        rejection_cost, nonce = pending_spend
        # Same watermark identity as the original attempt: replay is idempotent
        # whether or not the first commit landed (round-3 thread on #577).
        if not _flush_incremental_cost(doc_uuid, rejection_cost, nonce, 1):
            logger.error(
                "[Worker] SPEND-UNRECORDED doc=%s cost=%s — rejection spend flush failed at both the extraction boundary and the failure boundary; the billed partial generation exists nowhere in accounting",
                doc_uuid,
                rejection_cost,
            )
    _fail_document(
        doc_uuid,
        error_message=_user_facing_stage_error(stage_name, exception),
        details=f"{stage_name} process failed: {exception!s}",
    )


def _budget_gate(doc_uuid: str, stage: str) -> bool:
    """Fail the document if the monthly budget is breached before a pipeline stage."""
    try:
        enforce_monthly_budget()
    except Exception as budget_err:
        logger.warning("[Worker] Mid-pipeline budget limit breached before %s: %s", stage, budget_err)
        _fail_document(
            doc_uuid,
            error_message=f"Mid-Pipeline Budget Capped Halt: {budget_err!s}",
            details=f"{stage} budget breach: {budget_err!s}",
        )
        return False
    return True


def _prepare_document_for_processing(doc_uuid: str) -> DocumentRecord | None:
    """
    Lock document row and transition status to EXTRACTING.
    Returns None if document is already finalised, doesn't exist, or budget is exceeded.
    """
    doc = surreal_db.claim_document_for_processing(doc_uuid)
    if not doc:
        logger.info("[Worker] Document %s is not pending or is already claimed. Skipping.", doc_uuid)
        return None

    try:
        enforce_monthly_budget()
    except Exception as budget_err:
        _fail_document(
            doc_uuid,
            error_message=f"Budget Capped Halt: {budget_err!s}",
            details=f"Pipeline halted before start due to budget breach: {budget_err!s}",
        )
        return None

    uploaded_by_id = doc.get("uploaded_by_id")
    user = resolve_user_by_id(uploaded_by_id)

    log_audit_event(
        AuditEvent(
            action=AuditAction.EXTRACTION_START,
            user=user,
            actor_id=uploaded_by_id,
            document=doc,
            details=f"Background curation pipeline started for '{doc.get('original_filename')}' (UUID: {doc_uuid}).",
        )
    )

    try:
        broadcast_status_change(doc_uuid, DocumentStatus.EXTRACTING, owner_id=doc.get("uploaded_by_id"))
    except Exception as exc:
        logger.debug("[Task/Prepare] Failed to broadcast EXTRACTING status: %s", exc)
    return doc


def _get_working_path(doc_or_id: Any, download: bool = True) -> str:

    if is_offline():
        return _get_working_path_offline(doc_or_id, download)
    return _get_working_path_surreal(doc_or_id, download)


def _as_doc_dict(doc: DocumentLike) -> DocumentRecord:
    """Normalize a pipeline stage return value (model instance or dict) to a dict."""
    if isinstance(doc, dict):
        return cast(DocumentRecord, doc)
    if isinstance(doc, DocumentView):
        return cast(DocumentRecord, asdict(doc))
    return surreal_db.model_to_dict(doc)


def _resolve_offline_source_doc(doc_or_id: Any) -> SourceDocument:
    if isinstance(doc_or_id, SourceDocument):
        return doc_or_id
    doc_id = extract_clean_doc_uuid(doc_or_id) or getattr(doc_or_id, "id", doc_or_id)
    try:
        lookup = surreal_db.offline_document_lookup_kwargs(doc_id)
        return cast(SourceDocument, SourceDocument.objects.get(**lookup))
    except SourceDocument.DoesNotExist, TypeError, ValueError:
        raise ValueError(f"Document {doc_id} not found in SQLite")


def _read_offline_file_bytes(doc_file) -> bytes:
    try:
        raw_open = getattr(doc_file, "open", None)
        if callable(raw_open):
            try:
                with doc_file.open("rb") as f:
                    res = f.read()
                    if isinstance(res, (bytes, bytearray)):
                        return bytes(res)
            except Exception as open_err:
                logger.debug("[Worker] Could not read via doc.file.open(): %s", open_err)
        res = doc_file.read()
        if isinstance(res, (bytes, bytearray)):
            return bytes(res)
        logger.warning(
            "[Worker] doc_file.read() returned %s instead of bytes; treating as empty content.",
            type(res).__name__,
        )
        return b""
    except Exception:
        logger.exception("[Worker] Failed to read file from SQLite storage")
        raise


def _get_working_path_offline(doc_or_id: Any, download: bool) -> str:
    doc = _resolve_offline_source_doc(doc_or_id)
    if not download:
        return ""
    if not doc.file or not doc.file.name:
        doc_ref_id = getattr(doc, "id", doc_or_id)
        raise ValueError(f"Document {doc_ref_id} has no file attached")

    content = _read_offline_file_bytes(doc.file)

    ext = os.path.splitext(doc.file.name)[1]
    fd, temp_path = tempfile.mkstemp(suffix=ext, prefix="offline_worker_")
    with os.fdopen(fd, "wb") as f_out:
        f_out.write(content)
    return temp_path


def _resolve_surreal_document(doc_or_id: Any) -> tuple[str, DocumentRecord | dict[Any, Any] | None]:
    """Resolve a document reference (record dict, record object, or bare id) to ``(doc_id, record)``."""
    if isinstance(doc_or_id, dict):
        return extract_clean_doc_uuid(doc_or_id), doc_or_id
    doc_id = extract_clean_doc_uuid(doc_or_id)
    return doc_id, surreal_db.get_document(doc_id)


def _get_working_path_surreal(doc_or_id: Any, download: bool) -> str:

    from extractor.gcp.gcs import get_gcs_bucket

    doc_id, doc = _resolve_surreal_document(doc_or_id)

    if not doc:
        raise ValueError(f"Document {doc_id} not found in SurrealDB")
    if not download:
        return ""
    file_reference = str(doc.get("file") or "").strip()
    if not file_reference:
        raise ValueError(f"Document {doc_id} has no GCS file URI")
    bucket = get_gcs_bucket()
    if file_reference.startswith("gs://"):
        parsed = urllib.parse.urlparse(file_reference)
        bucket_name = parsed.netloc
        blob_name = parsed.path.lstrip("/")
        if bucket.name != bucket_name:
            raise ValueError(
                f"Document {doc_id} is in bucket {bucket_name}, but worker is configured for {bucket.name}"
            )
    else:
        # django-storages returns an object key from default_storage.save(), not
        # a gs:// URI. Accept that canonical Django representation as well.
        blob_name = file_reference.lstrip("/")
    if not blob_name or blob_name.startswith("../"):
        raise ValueError(f"Document {doc_id} has an invalid GCS object path")
    blob = bucket.blob(blob_name)
    if not blob.exists():
        raise ValueError(f"Document {doc_id} GCS blob {blob_name} does not exist")
    ext = os.path.splitext(blob_name)[1]
    fd, temp_path = tempfile.mkstemp(suffix=ext, prefix="worker_")
    os.close(fd)
    blob.download_to_filename(temp_path)
    return temp_path


def _get_doc_info_stage1(doc_key):
    """Fetch the document and display identity for Stage 1.

    Accepts either a SurrealDB uuid string or (offline only) a Django
    integer primary key — the task-payload ``document_uuid`` /
    ``document_id`` wire keys map onto these two lookup shapes.

    Returns ``(doc, lower_name, doc_id_display)``: the raw document record,
    the lowercased original filename, and the uuid (SurrealDB) or pk
    (offline) used in log lines.
    """

    if is_offline():
        try:
            doc = SourceDocument.objects.get(**surreal_db.offline_document_lookup_kwargs(doc_key))
        except SourceDocument.DoesNotExist, TypeError, ValueError:
            logger.exception("[Worker] Document ID/UUID %s not found in SQLite", doc_key)
            raise
        return doc, doc.original_filename.lower(), doc.id
    else:
        doc = surreal_db.get_document(str(doc_key))
        if not doc:
            raise ValueError(f"Document {doc_key} not found in SurrealDB")
        return doc, doc.get("original_filename", "").lower(), doc.get("doc_uuid")


def _extract_existing_raw(
    doc: DocumentRecord, doc_id_display: str, working_path: str, lower_name: str
) -> Stage1Result | None:
    existing_raw = doc.get("raw_markdown") or ""
    if len(existing_raw.strip()) > _MIN_REUSABLE_RAW_CHARS:
        logger.info("[Worker/Stage 1] Reusing existing raw_markdown for Document ID: %s", doc_id_display)
        doc_type = doc.get("document_type") or fallback_doc_type(lower_name)
        page_cnt = doc.get("page_count") or determine_actual_page_count(working_path, doc_type)
        return Stage1Result(
            raw_markdown=existing_raw,
            doc_type=doc_type,
            page_count=page_cnt,
            cost_usd=Decimal("0.0"),
            input_tokens=0,
            output_tokens=0,
        )
    return None


def _get_existing_or_cached_markdown(
    doc: DocumentRecord, file_hash: str, doc_id_display: str, working_path: str, lower_name: str
) -> Stage1Result | None:
    existing_res = _extract_existing_raw(doc, doc_id_display, working_path, lower_name)
    if existing_res:
        return existing_res

    cached_res = extract_cached_ocr(file_hash, working_path, lower_name, doc)
    if cached_res:
        return cached_res
    return None


# Local (zero-cost) converters keyed by filename extension suffixes; PDF and
# the multimodal OCR fallback stay explicit because they have extra branches.
_LOCAL_CONVERTERS: tuple[tuple[tuple[str, ...], Callable[[str], str], str], ...] = (
    ((".txt", ".md", ".markdown"), convert_txt_local_to_markdown, "TXT"),
    ((".csv",), convert_csv_local_to_markdown, "CSV"),
    ((".xlsx", ".xls"), convert_excel_local_to_markdown, "EXCEL"),
    ((".json",), convert_json_local_to_markdown, "JSON"),
)


def _local_stage1_result(working_path: str, doc_type: str, raw_md: str) -> Stage1Result:
    return Stage1Result(
        raw_markdown=raw_md,
        doc_type=doc_type,
        page_count=determine_actual_page_count(working_path, doc_type),
        cost_usd=Decimal("0.0"),
        input_tokens=0,
        output_tokens=0,
    )


def _flush_rejection_spend(doc_uuid: str, ocr_model: str, rejection: AbnormalFinishError) -> None:
    """Persist a rejected generation's billed tokens before it propagates.

    Best-effort accounting: the provider charged for the partial output
    whether or not it is usable, so rejection-shaped inputs would otherwise
    burn unrecorded spend (CodeRabbit round-1 on #577)."""
    rejection_cost = calculate_billed_cost(
        rejection.billed_model or ocr_model,
        rejection.input_tokens,
        rejection.output_tokens,
        served_flex=rejection.served_flex,
    )
    if rejection_cost <= 0 or not doc_uuid:
        return
    nonce = uuid.uuid4().hex
    if not _flush_incremental_cost(doc_uuid, rejection_cost, nonce, 1):
        # The rejection aborts the stage, so unlike flushed chunks there is no
        # stage-boundary fallback behind this spend. Carry the retry context
        # on the exception: the failure-boundary handler re-flushes with the
        # SAME (nonce, seq) watermark identity, which makes the retry safe by
        # construction — a first attempt that committed but misreported is
        # deduped by the watermark, while a genuinely uncommitted attempt
        # lands here (CodeRabbit round-3 on #577).
        rejection.unflushed_spend = (rejection_cost, nonce)


def _commit_ocr_production_cost(doc_uuid: str, production_cost: Decimal) -> Decimal:
    """Flush the OCR production cost, returning the committed amount.

    Production-time cost commitment (audit round 9 review on #577, replacing
    the reattachment design): the spend commits BEFORE the cache write that
    makes the result reusable. Once committed, every downstream path is freed
    of attribution responsibility — hits correctly attach zero cost, restarts
    never double-count, and the original R9-1 evasion (producer dying before
    its boundary commit) is impossible for anything cacheable: a cache entry
    can only exist when its production spend already landed. The live
    boundary write (preread + stage total, absolute) commutes with the
    interim flush, so it needs no adjustment; the offline incrementing
    boundary subtracts the flushed amount instead."""
    if production_cost > 0 and doc_uuid and _flush_incremental_cost(doc_uuid, production_cost, uuid.uuid4().hex, 1):
        return production_cost
    return Decimal("0.0")


def _write_ocr_cache_when_committed(
    file_hash: str,
    raw_md: str,
    doc_type: str,
    page_cnt: int,
    doc: DocumentRecord,
    production_cost: Decimal,
    flushed: Decimal,
    doc_id_display: str,
) -> None:
    """Write the OCR cache only when the production spend has fully committed.

    Bounded TTL: OCR output is the document's full text — permanent retention
    defeated deletion/GDPR erasure (audit round 9 R9-2). 24h covers every
    redelivery/dedupe convergence window. The ordering invariant: an
    uncommitted-spend entry would re-open the evasion window for every future
    hit, so flush failure skips the cache — the document still completes and
    the boundary commits the cost; only the redelivery optimization is lost."""
    if not (file_hash and raw_md):
        return
    if production_cost <= 0 or flushed >= production_cost:
        # Existence-fenced write: a pipeline completing after the document's
        # deletion commits must not resurrect the erased full text under the
        # content key for the TTL window (CodeRabbit round-2 on #577). A
        # suppressed write costs only the redelivery optimization — boundary
        # accounting already committed.
        doc_uuid = str(doc_field(doc, "doc_uuid") or doc_field(doc, "uuid") or doc_field(doc, "id") or "")
        surreal_db.kv_cache_set_if_document_exists(
            ocr_cache_key(file_hash, doc),
            {
                "raw_markdown": raw_md,
                "document_type": doc_type,
                "page_count": page_cnt,
            },
            doc_uuid,
            ttl_seconds=86400,
        )
    else:
        logger.warning(
            "[Worker/Stage 1] OCR cache write skipped for %s — production cost flush did not commit; "
            "boundary accounting proceeds normally",
            doc_id_display,
        )


def _run_multimodal_ocr_stage1(
    working_path: str, doc_type: str, doc: DocumentRecord, file_hash: str, doc_id_display: str
) -> Stage1Result:
    """Multimodal OCR lane with production-time cost commitment."""
    ocr_model = getattr(settings, "GEMINI_MODEL_BATCH", MODEL_GEMINI_FLASH_LITE)
    doc_uuid = str(doc.get("doc_uuid") or doc.get("id") or "")
    try:
        ocr_res = run_stage1_multimodal_ocr(working_path, model_name=ocr_model)
    except AbnormalFinishError as rejection:
        _flush_rejection_spend(doc_uuid, ocr_model, rejection)
        raise
    raw_md = ocr_res["raw_markdown"]
    page_cnt = determine_actual_page_count(working_path, doc_type)
    production_cost = Decimal(str(ocr_res["cost_usd"]))
    flushed = _commit_ocr_production_cost(doc_uuid, production_cost)
    _write_ocr_cache_when_committed(
        file_hash, raw_md, doc_type, page_cnt, doc, production_cost, flushed, doc_id_display
    )

    return Stage1Result(
        raw_markdown=raw_md,
        doc_type=doc_type,
        page_count=page_cnt,
        cost_usd=production_cost,
        input_tokens=ocr_res["input_tokens"],
        output_tokens=ocr_res["output_tokens"],
        flushed_cost_usd=flushed,
    )


def _acquire_stage1_raw_markdown(
    working_path: str, lower_name: str, doc: DocumentRecord, file_hash: str, doc_id_display: str
) -> Stage1Result:
    """Route the document through cached, local, or multimodal OCR extraction."""

    cached_result = _get_existing_or_cached_markdown(doc, file_hash, doc_id_display, working_path, lower_name)
    if cached_result:
        return cached_result

    for extensions, converter, doc_type in _LOCAL_CONVERTERS:
        if lower_name.endswith(extensions):
            return _local_stage1_result(working_path, doc_type, converter(working_path))

    if lower_name.endswith(".pdf"):
        # 1. Try zero-cost native digital text extraction first
        local_pdf_text, pdf_pages = extract_pdf_local(working_path)
        if local_pdf_text:
            logger.info(
                "[Worker/Stage 1] Extracted native digital text from PDF at $0.00 cost (Doc: %s, Pages: %d)",
                doc_id_display,
                pdf_pages,
            )
            return Stage1Result(
                raw_markdown=local_pdf_text,
                doc_type="PDF",
                page_count=pdf_pages,
                cost_usd=Decimal("0.0"),
                input_tokens=0,
                output_tokens=0,
            )

    # Multimodal OCR fallback for scanned PDFs, images, and videos
    doc_type = fallback_doc_type(lower_name)
    if doc_type == "VIDEO":
        logger.info(
            "[Worker/Stage 1] Video ingestion for %s — token cost scales with duration; budget gate applies.",
            doc_id_display,
        )
    return _run_multimodal_ocr_stage1(working_path, doc_type, doc, file_hash, doc_id_display)


def _save_stage1_offline(doc_key, fallback_doc, stage1_result):
    """Persist Stage 1 output only while the locked offline row still belongs to this worker."""
    from django.db.models import F

    raw_markdown = stage1_result.raw_markdown
    doc_type_detected = stage1_result.doc_type
    page_count_detected = stage1_result.page_count
    # The offline boundary INCREMENTS cost (unlike the live absolute write),
    # so it must add only the unflushed remainder — the production-time flush
    # already committed its portion mid-stage (audit round 9 review on #577).
    stage1_cost = stage1_result.cost_usd - stage1_result.flushed_cost_usd
    input_tokens = stage1_result.input_tokens
    output_tokens = stage1_result.output_tokens
    try:
        lookup = surreal_db.offline_document_lookup_kwargs(doc_key)
    except ValueError:
        return fallback_doc, False

    def conditional_update() -> tuple[Any, bool]:
        query = SourceDocument.objects.filter(**lookup, cancel_requested=False)
        expected_task = document_task_name.get()
        if expected_task:
            query = query.filter(cloud_task_name=expected_task)
        updated = query.update(
            document_type=doc_type_detected,
            page_count=page_count_detected,
            raw_markdown=raw_markdown,
            input_tokens=F("input_tokens") + input_tokens,
            output_tokens=F("output_tokens") + output_tokens,
            cost_usd=F("cost_usd") + stage1_cost,
            status=DocumentStatus.REFINING,
            updated_at=timezone.now(),
        )
        if updated != 1:
            return fallback_doc, False
        return SourceDocument.objects.get(**lookup), True

    return surreal_db.retry_sqlite_lock(conditional_update)


def _run_extraction_stage(working_path: str, doc_key: str | int) -> Any:
    """Stage 1: OCR / local parsing."""
    doc_raw, lower_name, doc_id_display = _get_doc_info_stage1(doc_key)
    doc = _as_doc_dict(doc_raw)
    file_hash = doc.get("file_hash") or ""

    stage1_result = _acquire_stage1_raw_markdown(working_path, lower_name, doc, file_hash, doc_id_display)

    if is_offline():
        saved_doc, saved = _save_stage1_offline(doc_key, doc, stage1_result)
        if saved:
            broadcast_status_change(str(saved_doc.uuid), DocumentStatus.REFINING, owner_id=doc.get("uploaded_by_id"))
        return saved_doc

    raw_markdown = stage1_result.raw_markdown
    doc_type_detected = stage1_result.doc_type
    page_count_detected = stage1_result.page_count
    stage1_cost = stage1_result.cost_usd
    stage1_input_tokens = stage1_result.input_tokens
    stage1_output_tokens = stage1_result.output_tokens
    current_input = doc.get("input_tokens") or 0
    current_output = doc.get("output_tokens") or 0
    current_cost = doc.get("cost_usd") or 0.0

    updated_data: DocumentWritePayload = {
        "document_type": doc_type_detected,
        "page_count": page_count_detected,
        "raw_markdown": raw_markdown,
        "input_tokens": current_input + stage1_input_tokens,
        "output_tokens": current_output + stage1_output_tokens,
        "cost_usd": float(Decimal(str(current_cost)) + stage1_cost),
        "status": DocumentStatus.REFINING,
    }
    updated = surreal_db.update_document(str(doc.get("doc_uuid")), updated_data)
    # A fenced-out write (updated is None) means this worker was superseded or
    # the document was cancelled — broadcasting REFINING would tell clients a
    # transition that never happened and contradict the owning lane's status.
    if updated:
        broadcast_status_change(str(doc.get("doc_uuid")), DocumentStatus.REFINING, owner_id=doc.get("uploaded_by_id"))
    # Return the post-write view: ``doc`` was fetched before Stage 1 and still
    # carries the upload-time (empty) raw_markdown, but Stage 2 consumes
    # ``doc["raw_markdown"]`` — handing it the stale dict would refine "".
    # A fenced-out write yields None and falls back to the merged view; the
    # pipeline's next check_pipeline_active fence still aborts cancelled work.
    merged: dict[str, Any] = dict(doc)
    merged.update(updated_data)
    return cast(DocumentRecord, updated or merged)


def _run_pipeline_stage(
    doc_uuid: str,
    stage_label: str,
    run_fn: Callable[[], Any],
    *,
    budget_gated: bool = False,
) -> tuple[bool, Any]:
    """Fence, run, and fault-handle one pipeline stage.

    ``budget_gated`` enables the mid-pipeline budget check named by
    ``stage_label``; Stage 1 passes ``False`` as it has no mid-pipeline
    budget check. Returns ``(proceed, result)`` — ``proceed=False`` means
    abort the pipeline.
    """
    if not check_pipeline_active(doc_uuid):
        return False, None
    if budget_gated:
        if not _budget_gate(doc_uuid, stage_label):
            return False, None
        if not check_pipeline_active(doc_uuid):
            return False, None
    try:
        return True, run_fn()
    except Exception as exc:
        _handle_stage_failure(doc_uuid, stage_label, exc)
        return False, None


def _finalize_stage3(doc: DocumentRecord, doc_uuid: str) -> bool:
    """Stage 3 body: chunking, user resolution, and completion audit."""
    text_for_chunks = doc.get("refined_markdown") or doc.get("raw_markdown", "")
    chunking_doc = run_chunking_stage(text_for_chunks, doc_uuid)
    if chunking_doc is None:
        return False
    doc = _as_doc_dict(chunking_doc)

    logger.info("[Worker] Pipeline completed successfully for UUID %s!", doc_uuid)

    uploaded_by_id = doc.get("uploaded_by_id")
    user = resolve_user_by_id(uploaded_by_id)

    log_audit_event(
        AuditEvent(
            action=AuditAction.EXTRACTION_COMPLETED,
            user=user,
            actor_id=uploaded_by_id,
            document=doc,
            details=(
                f"Curation pipeline completed. Pages: {doc.get('page_count')}. "
                # ``or 0.0`` — rows predating the schemafull DEFAULT 0 (and
                # restore survivors) can carry cost_usd as present-but-NONE,
                # and ``:.6f`` on None TypeErrors AFTER the COMPLETED write,
                # losing the completion audit and emitting a spurious
                # stage-failed error for a healthy document.
                f"Cost: ${(doc.get('cost_usd') or 0.0):.6f} USD. "
                f"Tokens in: {doc.get('input_tokens') or 0}, out: {doc.get('output_tokens') or 0}."
            ),
        ),
    )
    return True


def _run_pipeline_stages(initial_doc: DocumentRecord, working_path: str, doc_uuid: str) -> bool:
    initial_doc = _as_doc_dict(initial_doc)

    logger.info("[Worker] Running pipeline stages for document: %s", logsafe(initial_doc.get("original_filename")))

    proceed, doc = _run_pipeline_stage(
        doc_uuid,
        "Stage 1",
        lambda: _as_doc_dict(_run_extraction_stage(working_path, doc_uuid)),
    )
    if not proceed:
        return False

    proceed, doc = _run_pipeline_stage(
        doc_uuid,
        "Stage 2",
        lambda: _as_doc_dict(run_refinement_stage(doc.get("raw_markdown", ""), doc_uuid)),
        budget_gated=True,
    )
    if not proceed:
        return False

    proceed, stage3_ok = _run_pipeline_stage(
        doc_uuid,
        "Stage 3",
        lambda: _finalize_stage3(doc, doc_uuid),
        budget_gated=True,
    )
    return proceed and bool(stage3_ok)


def process_document_task(payload: TaskPayload) -> None:
    """
    Main pipeline handler: OCR → Refinement → Embedding.
    Receives a Cloud Tasks payload dict with document_uuid or document_id.
    """
    doc_uuid = payload_document_ref(payload)
    if not doc_uuid:
        logger.error("[Worker] process_document_task called with missing document_uuid")
        return
    doc_uuid = str(doc_uuid)

    logger.info("[Worker] Starting processing pipeline for Document UUID: %s", doc_uuid)
    try:
        doc = _prepare_document_for_processing(doc_uuid)
        if not doc:
            return

        # Worker-side blast-radius observability (T8-OBS1): extraction errors
        # surface in Sentry tagged with the data owner's opaque UUID, so a
        # tenant-specific corpus failure is distinguishable from a fleet-wide
        # provider outage without reading document contents.
        from core.sentry_scope import enrich_sentry_user_scope

        enrich_sentry_user_scope(_as_doc_dict(doc).get("uploaded_by_id"))

        heartbeat_stop = start_pipeline_heartbeat(doc_uuid)
        temp_local_path = None
        try:
            temp_local_path = _get_working_path(doc)
            _run_pipeline_stages(doc, temp_local_path, doc_uuid)
        finally:
            heartbeat_stop.set()
            if temp_local_path and os.path.exists(temp_local_path):
                try:
                    os.unlink(temp_local_path)
                except Exception as clean_err:
                    logger.warning("[Worker] Error removing temp file %s: %s", temp_local_path, clean_err)

    except Exception as exc:
        err_msg = traceback.format_exc()
        logger.exception("[Worker] Uncaught outer exception: %s", err_msg)
        try:
            _fail_document(
                doc_uuid,
                error_message=_user_facing_stage_error("Pipeline", exc),
                details=f"Uncaught outer pipeline crash: {exc!s}",
            )
        except Exception as db_err:
            logger.exception("[Worker] Double-fault! Could not save crash to DB: %s", db_err)
            raise


def _claim_for_reembedding(doc_uuid: str) -> DocumentRecord | None:
    claimed = surreal_db.claim_document_for_reembedding(doc_uuid)
    if not claimed:
        logger.warning("[Worker] reembed_edited_document_task: failed to claim doc %s. Aborting.", doc_uuid)
        return None

    broadcast_status_change(doc_uuid, DocumentStatus.EMBEDDING, owner_id=claimed.get("uploaded_by_id"))
    return claimed


class _ChunkWriteFailedError(Exception):
    """recreate_chunks raised; the previous chunk set may be partially replaced."""


def _recreate_and_embed_chunks(
    doc_uuid: str, doc: DocumentRecord, chunks: list[str], existing_pages: int
) -> int | None:
    """Replace chunks and embeddings; returns the final page count, or None when aborted."""
    if not chunks:
        # Same cancellation fence as the non-empty path: legacy deliveries may
        # carry no cloud_task_name, so the delete must not run unfenced.
        if not check_pipeline_active(doc_uuid):
            logger.info("[Worker] Document %s cancelled during re-embedding, aborting.", doc_uuid)
            return None
        # Edited content may chunk to nothing (e.g. emptied document). Purge the
        # previous vectors anyway — otherwise stale chunks stay searchable.
        try:
            surreal_db.recreate_chunks(doc_uuid, [])
        except Exception as exc:
            raise _ChunkWriteFailedError(str(exc)) from exc
        return max(0, existing_pages)

    enforce_monthly_budget()
    if not check_pipeline_active(doc_uuid):
        logger.info("[Worker] Document %s deleted during re-embedding, aborting.", doc_uuid)
        return None

    try:
        embeddings = generate_surreal_embeddings(
            chunks,
            model_name=settings.GEMINI_EMBEDDING_MODEL,
            halt_check=lambda: not check_pipeline_active(doc_uuid),
            # Round-15 TENANT-T1: tenant-scoped reuse (see tasks_pipeline).
            reuse_scope_owner_id=str(doc.get("uploaded_by_id") or ""),
        )
    except EmbeddingPassHalted:
        logger.info("[Worker] Document %s halted mid re-embedding pass, aborting.", doc_uuid)
        return None
    # Re-check after the embedding call: the document may have been deleted or
    # cancelled while provider latency elapsed. Without this guard,
    # recreate_chunks would write orphaned vector chunks for a dead document.
    if not check_pipeline_active(doc_uuid):
        logger.info("[Worker] Document %s deleted during re-embedding, aborting.", doc_uuid)
        return None
    doc_language = doc.get("language") or ""
    chunk_payloads = [
        build_chunk_payload(i, ct, emb, doc_language) for i, (ct, emb) in enumerate(zip(chunks, embeddings))
    ]
    try:
        surreal_db.recreate_chunks(doc_uuid, chunk_payloads)
    except Exception as exc:
        raise _ChunkWriteFailedError(str(exc)) from exc
    return existing_pages if existing_pages > 0 else len(chunks)


def _record_reembed_completion(doc_uuid: str, doc: DocumentRecord, final_page_count: int) -> bool:
    """CAS the re-embed completion write, then emit audit and status broadcast."""
    completed = surreal_db.update_document_cas(
        doc_uuid,
        {"page_count": final_page_count, "status": DocumentStatus.COMPLETED, PENDING_OPERATION: ""},
        allowed_statuses=[DocumentStatus.EMBEDDING],
    )
    if completed is None:
        logger.info(
            "[Worker] Re-embed completion write rejected for %s; document left EMBEDDING concurrently.", doc_uuid
        )
        return False
    logger.info("[Worker] Re-embedding successful for Document UUID: %s!", doc_uuid)
    uploaded_by_id = doc.get("uploaded_by_id")
    user = resolve_user_by_id(uploaded_by_id)
    log_audit_event(
        AuditEvent(
            action=AuditAction.DOCUMENT_EDITED,
            user=user,
            actor_id=uploaded_by_id,
            document=doc,
            details=f"Re-embedding completed successfully for '{doc.get('original_filename')}' (Pages: {final_page_count}).",
        )
    )
    broadcast_status_change(doc_uuid, DocumentStatus.COMPLETED, owner_id=doc.get("uploaded_by_id"))
    # Answers generated during the re-embed window were grounded in pre-edit
    # chunks (or in the purge/rebuild gap, no chunks at all), yet their cache
    # entries cite this document and would otherwise serve for the 7-day TTL —
    # the save-time purge cannot reach entries written after it. Purging again
    # now that fresh chunks are authoritative closes the staleness window; the
    # residual straddle is bounded by one generation latency rather than the
    # full queue-plus-task duration. Failure-isolated inside the helper.
    surreal_db.invalidate_document_rag_caches(doc_uuid)
    return True


def _rebuild_reembed_chunks(doc_uuid: str, doc: DocumentRecord) -> int | None:
    """Re-chunk edited content and replace stored chunks, returning the final page count."""
    text_for_chunks = doc.get("refined_markdown") or doc.get("raw_markdown") or ""
    chunk_size = chunk_size_for_language(doc.get("language") or "")
    chunks = chunk_document_semantically(text_for_chunks, max_chunk_size=chunk_size)
    existing_pages = doc.get("page_count") or 0
    return _recreate_and_embed_chunks(doc_uuid, doc, chunks, existing_pages)


def reembed_edited_document_task(payload: TaskPayload) -> None:
    """
    Lightweight task to re-chunk and re-embed a document after manual user edits.
    Explicitly purges old SurrealDB chunks before inserting new ones.
    """
    doc_uuid = payload_document_ref(payload)
    if not doc_uuid:
        logger.error("[Worker] reembed_edited_document_task called with missing document_uuid")
        return
    doc_uuid = str(doc_uuid)

    logger.info("[Worker] Re-embedding Document UUID: %s", doc_uuid)
    try:
        prior_doc = surreal_db.get_document(doc_uuid) or {}
        prior_status = prior_doc.get("status")
    except Exception:
        logger.warning(
            "[Worker] Failed to read prior status for re-embed of %s; continuing without it", doc_uuid, exc_info=True
        )
        prior_status = None
    doc = _claim_for_reembedding(doc_uuid)
    if not doc:
        return

    # T10-A1: re-embedding failures (provider outages, malformed edited
    # markdown) are tenant-scoped error sources — tag the scope with the
    # document owner's opaque id, mirroring the extraction-pipeline contract.
    from core.sentry_scope import enrich_sentry_user_scope

    enrich_sentry_user_scope(_as_doc_dict(doc).get("uploaded_by_id"))

    heartbeat_stop = start_pipeline_heartbeat(doc_uuid)
    chunks_replaced = False
    try:
        try:
            final_page_count = _rebuild_reembed_chunks(doc_uuid, doc)
        except _ChunkWriteFailedError:
            # recreate_chunks may have partially written; treat as replaced.
            chunks_replaced = True
            raise
        chunks_replaced = final_page_count is not None
        if final_page_count is None:
            return

        # CAS on the claimed EMBEDDING state: a cancel/delete landing between
        # chunk replacement and this write must not be flapped to COMPLETED —
        # the same guard the failure-restore path below already uses. Legacy
        # deliveries without a task identity get no fence from update_document.
        if not _record_reembed_completion(doc_uuid, doc, final_page_count):
            return

    except BudgetExceededException as exc:
        logger.warning("[Worker] Budget exceeded during re-embedding for doc %s: %s", doc_uuid, exc)
        if prior_status in (DocumentStatus.COMPLETED, DocumentStatus.PENDING) and not chunks_replaced:
            # Budget exhaustion is transient-by-month and the corpus is intact
            # (the budget fence fires before any paid batch, so chunk
            # replacement never ran). Failing the document would strand it
            # FAILED+reembed — the reaper's terminal scan leg re-drives that
            # debt, but only behind a false failure verdict on healthy content
            # and after a full staleness window of user-visible FAILED.
            # prior_status=PENDING is not exotic: the editor save path writes
            # PENDING+reembed directly, so EVERY capped re-embed of a manually
            # edited document lands here — the COMPLETED-only guard covered
            # just the chunk-regeneration producer. Take the transient-failure
            # restore path instead: the marker survives, the reaper re-drives
            # the re-embed after the budget window resets, and the audit
            # record still notes the capped halt.
            _handle_reembed_failure(doc_uuid, doc, exc, prior_status, chunks_replaced)
        else:
            _fail_document(
                doc_uuid,
                error_message=str(exc),
                details=f"Budget Capped Halt: {exc!s}",
                log_audit=True,
            )
    except Exception as exc:
        _handle_reembed_failure(doc_uuid, doc, exc, prior_status, chunks_replaced)
    finally:
        heartbeat_stop.set()


def _handle_reembed_failure(
    doc_uuid: str, doc: DocumentRecord, exc: Exception, prior_status: str | None, chunks_replaced: bool
) -> None:
    logger.error("[Worker] Exception in re-embedding for %s", doc_uuid, exc_info=exc)
    restorable_prior = prior_status if prior_status in (DocumentStatus.COMPLETED, DocumentStatus.PENDING) else None
    if restorable_prior is not None and not chunks_replaced:
        # The previous chunk set is still intact (replacement never ran or
        # was aborted before writing), so the document remains usable —
        # restore its pre-claim status instead of stranding a healthy doc as
        # FAILED. The restore target is the observed prior status: COMPLETED
        # for the chunk-regeneration producer, PENDING for the editor-save
        # producer (which writes PENDING+reembed directly) — either way the
        # row returns to exactly the shape it held before the claim.
        # CAS-guard on the claimed EMBEDDING state: a concurrent cancel, delete,
        # or superseding task must not be flapped back, and a missing row must
        # not emit a ghost broadcast.
        try:
            # The re-embed debt must survive the restore: clearing
            # pending_operation here strands the edit permanently — the
            # reaper's reembed scan leg is the designed recovery mechanism and
            # it can never match a row whose marker was erased. Exactly this
            # transient-failure case (spend-snapshot hiccup, provider flake,
            # monthly budget cap) is the one where a re-driven retry most
            # likely succeeds. The failure branch below keeps the marker for
            # the same reason; the restore branch was the inconsistent one.
            restored = surreal_db.update_document_cas(
                doc_uuid,
                {"status": restorable_prior, "error_message": ""},
                allowed_statuses=[DocumentStatus.EMBEDDING],
            )
            if restored is not None:
                broadcast_status_change(doc_uuid, restorable_prior, owner_id=doc.get("uploaded_by_id"))
                # The deferral is auditable without a false failure verdict:
                # the document was never unhealthy, but the capped/transient
                # halt must be visible in the audit history or the reason the
                # re-embed stopped is lost.
                uploaded_by_id = doc.get("uploaded_by_id")
                log_audit_event(
                    AuditEvent(
                        action=AuditAction.REEMBED_DEFERRED,
                        user=resolve_user_by_id(uploaded_by_id),
                        actor_id=uploaded_by_id,
                        document=doc,
                        details=f"Re-embedding deferred ({type(exc).__name__}): {_user_facing_stage_error('Re-embedding', exc)}",
                    )
                )
            else:
                logger.info(
                    "[Worker] Re-embed restore skipped for %s: document left EMBEDDING under another owner.",
                    doc_uuid,
                )
        except Exception as restore_err:
            logger.warning("[Worker] Failed to restore COMPLETED status for %s: %s", doc_uuid, restore_err)
            _fail_document(
                doc_uuid,
                error_message=_user_facing_stage_error("Re-embedding", exc),
                details=f"Re-embedding failed and status restore failed: {exc!s}",
                log_audit=False,
            )
    else:
        _fail_document(
            doc_uuid,
            error_message=_user_facing_stage_error("Re-embedding", exc),
            details=f"Re-embedding failed: {exc!s}",
            log_audit=True,
        )
