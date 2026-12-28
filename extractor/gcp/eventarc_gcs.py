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

"""Eventarc GCS raw-upload receiver and deferred digitalization pipeline.

Handles the ``google.cloud.storage.object.v1.finalized`` Eventarc delivery
for ``raw/`` objects: OIDC-verified webhook intake, payload unwrapping,
source/anchor persistence via the SurrealDB facade, and budget-deferred
re-enqueue through Cloud Tasks. Cloud Tasks *dispatch* (registry, OIDC/IP
verification helpers) stays in ``task_handlers``; OIDC token verification
lives in the dependency-free ``extractor.gcp.oidc`` leaf so neither module
imports the other.

Error contract: permanent ``ValueError`` outcomes are acknowledged and
dropped at the webhook boundary; deterministic store-statement failures
(``SurrealStatementError``) are terminal on the same basis — the transport
refuses to retry them internally, so redelivery could only re-bill the
extraction to fail the identical write; budget exhaustion is durably
re-enqueued through Cloud Tasks; transient failures propagate so Eventarc
retries.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
from typing import Any, TypedDict

from django.conf import settings
from django.http import HttpRequest, JsonResponse
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.csrf import csrf_exempt

from extractor import json_security
from extractor.gcp.oidc import verify_oidc_token
from extractor.json_security import json_nesting_within_budget
from extractor.provenance_state import ANCHOR_EMBEDDING_PENDING_KEY, GCS_STATUS_PURGED
from extractor.task_state import DIGITALIZE_GCS_OBJECT_TASK, ENV_CLOUD_TASKS_SA, TaskPayload

logger = logging.getLogger(__name__)

_EVENTARC_MAX_MESSAGE_BYTES = 1024 * 1024


def _decode_pubsub_message_data(raw_data: str) -> dict[str, Any]:
    """Decode a base64 Pub/Sub ``message.data`` payload under size/depth budgets."""

    raw_bytes = base64.b64decode(raw_data, validate=True)
    if len(raw_bytes) > _EVENTARC_MAX_MESSAGE_BYTES:
        raise ValueError("Decoded Pub/Sub Eventarc payload exceeds 1MB limit")
    if not json_nesting_within_budget(raw_bytes):
        raise ValueError("Decoded Pub/Sub Eventarc payload exceeds JSON nesting depth limit")
    unwrapped = json.loads(raw_bytes.decode("utf-8"))
    if not isinstance(unwrapped, dict):
        raise ValueError("Decoded Pub/Sub Eventarc payload must be a JSON object")
    return unwrapped


def _unwrap_eventarc_envelope(request: HttpRequest, payload: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
    """Unwrap direct GCS object, Structured CloudEvent (`data`), or Pub/Sub (`message.data`) envelopes."""
    event_type = str(request.headers.get("ce-type") or payload.get("type") or "")
    if isinstance(payload.get("data"), dict):
        return payload["data"], event_type
    message = payload.get("message")
    if isinstance(message, dict) and isinstance(message.get("data"), str):
        return _decode_pubsub_message_data(message["data"]), event_type
    return payload, event_type


def _parse_eventarc_payload(request: HttpRequest) -> tuple[dict[str, Any] | None, str, JsonResponse | None]:
    """Validate Eventarc request size, parse JSON, and unwrap CloudEvent/PubSub envelopes."""
    payload, reject = json_security.read_json_dict_body(request)
    # Every rejection here is terminal: Pub/Sub redelivers the identical
    # immutable bytes, so no retry can parse differently — ack-drop (200) or
    # the message loops against the webhook until the 24h retention window
    # expires. Transient failures belong to the extraction path, not parsing.
    if reject == "too_large":
        return None, "", JsonResponse({"status": "dropped", "reason": "payload-too-large"})
    if reject == "invalid":
        return None, "", JsonResponse({"status": "dropped", "reason": "invalid-json-payload"})
    if reject == "not_object" or payload is None:
        return None, "", JsonResponse({"status": "dropped", "reason": "payload-not-object"})
    try:
        unwrapped, event_type = _unwrap_eventarc_envelope(request, payload)
    except ValueError, RecursionError:
        return None, "", JsonResponse({"status": "dropped", "reason": "invalid-envelope"})
    return unwrapped, event_type, None


def _embeddable(anc: Any) -> bool:
    return isinstance(anc, dict) and not anc.get("embedding") and bool(anc.get("quote"))


def _embed_one_anchor(anc: dict[str, Any], llm_stages, embedded_so_far: int) -> bool:
    """Embed one anchor with per-call budget fencing; False means stop the pass.

    Per-call fencing (the stage-2 contract): one upfront gate cannot stop a
    200-call loop from overshooting the cap mid-flight. Breaking — not
    raising — because embeddings are an enhancement leg: anchors persist
    BM25-searchable, and a deferred-retry would waste every completed call.
    """
    from extractor.llm.llm_gateway import BudgetExceededException, enforce_monthly_budget

    try:
        enforce_monthly_budget()
    except BudgetExceededException:
        logger.warning(
            "[Eventarc] Monthly budget exhausted mid-embedding pass after %d anchors; "
            "remaining anchors persist keyword-only.",
            embedded_so_far,
        )
        return False
    except Exception as budget_read_exc:
        # enforce_monthly_budget also fails closed with RuntimeError when the
        # spend snapshot is unreadable — and at this point the paid anchor
        # extraction has ALREADY completed. Letting that propagate to the
        # webhook's 503 redelivers the immutable event, re-running the billed
        # extraction on every retry for the whole retention window while the
        # ledger is the broken component. The enhancement leg degrades instead:
        # stopping the pass marks the remaining anchors embedding_pending, the
        # provenance write completes exactly once, and the hourly sweep heals
        # the vectors when the ledger recovers. No spend is skipped — the
        # embedding calls simply never happen.
        logger.warning(
            "[Eventarc] Budget check unavailable mid-embedding pass after %d anchors (%s); "
            "remaining anchors persist keyword-only pending sweep healing.",
            embedded_so_far,
            budget_read_exc,
        )
        return False
    emb = llm_stages.generate_query_embedding(str(anc["quote"]))
    if emb:
        anc["embedding"] = emb
    else:
        # generate_query_embedding swallows provider/transport failures and
        # returns [] — without the pending marker an outage silently strands
        # every anchor BM25-only forever, because the hourly backfill sweep
        # only heals rows carrying the marker. The cap/budget marking path
        # never fires on the failure leg because the pass does not stop early.
        anc[ANCHOR_EMBEDDING_PENDING_KEY] = True
    return True


def _embedding_pass_outcome(anc, consecutive_failures):
    """Classify one processed anchor for the circuit-breaker.

    A sustained outage would otherwise burn a failing API call on every
    remaining anchor in the batch (up to ~500). Three consecutive failures is
    outage evidence, not per-quote noise — stop the pass and let the backfill
    sweep heal in bounded batches.
    """
    if anc.get("embedding") or not anc.get(ANCHOR_EMBEDDING_PENDING_KEY):
        return 0, False
    failures = consecutive_failures + 1
    if failures >= 3:
        logger.warning(
            "[Eventarc] Embedding pass circuit-broken after %d consecutive failures; remaining anchors marked for backfill.",
            failures,
        )
        return failures, True
    return failures, False


def _run_embedding_pass(anchors: list[dict[str, Any]], llm_stages) -> bool:
    """Embed embeddable anchors in order; True means the pass stopped early.

    Early stops: the success cap, a budget-exhausted stop signal, or the
    consecutive-failure circuit-breaker. Pre-filtering to embeddable anchors
    keeps the loop flat — quoteless or pre-embedded entries never enter it.
    """
    embedded = 0
    consecutive_failures = 0
    for anc in (a for a in anchors if _embeddable(a)):
        if embedded >= MAX_ANCHOR_EMBEDDINGS:
            return True
        if not _embed_one_anchor(anc, llm_stages, embedded):
            return True
        if anc.get("embedding"):
            embedded += 1
        consecutive_failures, circuit_broken = _embedding_pass_outcome(anc, consecutive_failures)
        if circuit_broken:
            return True
    return False


def _attach_anchor_embeddings(anchors: list[dict[str, Any]], llm_stages) -> None:
    stopped_early = _run_embedding_pass(anchors, llm_stages)
    if stopped_early:
        # The cap/budget ceiling is a deferral, not permanent vector-invisibility:
        # mark every skipped embeddable anchor so the hourly backfill sweep
        # re-embeds it in budget-respecting batches. Quoteless anchors are
        # unembeddable by construction and never carry the marker.
        for anc in anchors:
            if _embeddable(anc):
                anc[ANCHOR_EMBEDDING_PENDING_KEY] = True


def _record_eventarc_spend(model_used: str, input_tokens: int, output_tokens: int, served_flex: bool = False) -> None:
    from extractor.llm.llm_gateway import record_llm_spend

    record_llm_spend(model_used, input_tokens, output_tokens, log_tag="[KORDA Spend]", served_flex=served_flex)


_ID_SAFE_RE = re.compile(r"^[A-Za-z0-9_.:@-]{1,128}$")
_SLUG_SAFE_RE = re.compile(r"^[A-Za-z0-9_.:@-]{1,200}$")
MAX_ANCHORS_PER_OBJECT = 500
MAX_ANCHOR_EMBEDDINGS = 200


def _namespaced_source_id(raw_source_id: Any, owner_id: str, doc_slug: str) -> str:
    """Force caller-supplied source ids into the owner's namespace.

    source_id keys the provenance source record globally; an id outside the
    owner's "{owner}:" namespace could claim another owner's default
    "{owner}:{slug}" identity before they ingest (AUD-281 follow-up).
    """
    source_id = str(raw_source_id or f"{owner_id}:{doc_slug}")
    # A bare doc_slug is namespaced too: leaving it unprefixed would key the
    # provenance record globally and collide across owners sharing a slug.
    if not source_id.startswith(f"{owner_id}:"):
        return f"{owner_id}:{source_id}"
    return source_id


def _first_nonblank(*values: Any, default: str = "") -> str:
    for value in values:
        if value:
            text = str(value).strip()
            if text:
                return text
    return default


def _parse_object_generation(payload: dict[str, Any]) -> int:
    try:
        generation = int(str(payload.get("generation") or ""))
    except (TypeError, ValueError) as exc:
        raise ValueError("Eventarc finalized object is missing a valid generation") from exc
    if generation <= 0 or generation > 9_223_372_036_854_775_807:
        raise ValueError("Eventarc finalized object generation is out of range")
    return generation


class GcsEventMeta(TypedDict):
    """Validated fields extracted from a finalized GCS object event."""

    owner_id: str
    doc_slug: str
    gcs_uri: str
    mime_type: str
    sha256: str
    gcs_generation: int
    source_id: str
    title: str


class DigitalizeResult(TypedDict, total=False):
    """Eventarc digitalization outcome serialized as the receiver's ack body.

    ``reason`` appears only on ignored outcomes; every other key is always
    present. ``status`` is ``"accepted"`` or ``"ignored"``.
    """

    status: str
    reason: str
    bucket: str
    name: str
    source_id: str
    version: int
    anchors_created: int


def _ignored_result(
    meta: GcsEventMeta, reason: str, bucket_name: str, object_name: str, version: int
) -> DigitalizeResult:
    """Terminal-ack shape for a delivery that correctly persists nothing.

    Shared factory so the ack-body contract stays single-sourced across every
    terminal leg — stale generation, equal-generation replay, purge tombstone —
    and the typed keys cannot drift between sites.
    """
    return {
        "status": "ignored",
        "reason": reason,
        "bucket": bucket_name,
        "name": object_name,
        "source_id": meta["source_id"],
        "version": version,
        "anchors_created": 0,
    }


def _parse_gcs_event_fields(payload: dict[str, Any], bucket_name: str, object_name: str) -> GcsEventMeta:
    parts = [p for p in object_name.split("/") if p]
    raw_metadata = payload.get("metadata")
    metadata: dict[str, Any] = raw_metadata if isinstance(raw_metadata, dict) else {}
    # The raw/{scope}/{owner}/{slug}/ path is server-controlled; object custom
    # metadata is caller-influenced and must not override it (AUD-281).
    path_owner = parts[2] if len(parts) >= 5 else ""
    owner_id = _first_nonblank(path_owner, metadata.get("owner_id"), default="system")
    # doc_slug follows the same rule as owner_id: the server-controlled path
    # segment wins over caller-influenced object metadata.
    path_slug = parts[3] if len(parts) >= 5 else ""
    doc_slug = _first_nonblank(path_slug, metadata.get("doc_slug"), object_name)
    source_id = _namespaced_source_id(metadata.get("source_id"), owner_id, doc_slug)
    title = str(metadata.get("title") or (parts[-1] if parts else "") or doc_slug)
    # Validate cheap fields before any LLM spend: malformed values would fail
    # the schemafull provenance writes later and loop Eventarc retries (AUD-340).
    if not _ID_SAFE_RE.match(owner_id) or not _ID_SAFE_RE.match(source_id):
        raise ValueError("Eventarc object metadata produced an invalid owner_id/source_id")
    if not _SLUG_SAFE_RE.match(doc_slug):
        raise ValueError("Eventarc object metadata produced an invalid doc_slug")
    generation = _parse_object_generation(payload)
    return {
        "owner_id": owner_id,
        "doc_slug": doc_slug[:200],
        "gcs_uri": f"gs://{bucket_name}/{object_name}",
        "mime_type": str(payload.get("contentType") or "application/pdf"),
        "sha256": str(metadata.get("sha256") or ""),
        "gcs_generation": generation,
        "source_id": source_id[:128],
        "title": title[:300],
    }


def _equal_generation_replay_result(
    meta, bucket_name: str, object_name: str, existing_state
) -> DigitalizeResult | None:
    """Short-circuit an equal-generation replay whose batch already committed.

    Pub/Sub duplicates and post-commit ack loss redeliver the immutable event,
    and is_stale_for (strictly-greater) correctly waves it through — the write
    side converges idempotently. But convergence happens AFTER the paid
    extraction, so every such replay re-billed the full Gemini spend for zero
    new information. The anchor batch write is a single transaction, so even
    one row at the persisted version witnesses the whole batch committed;
    skipping extraction then loses nothing. When the original delivery died
    BEFORE the write, no witness exists and the re-extraction is genuinely
    needed — that waste is inherent without extraction caching. A legitimately
    zero-anchor extraction leaves no witness either, but ack-loss redelivery
    is rare enough that the bounded re-spend beats a completion-marker schema
    evolution here.
    """
    from extractor import surreal_db

    # Identity is generation AND object URI together, mirroring the writer's
    # same-content rule: two distinct objects under one owner:slug can resolve
    # to the same source_id, and GCS does not exclude equal generations across
    # unrelated objects — a generation-only match would ack the second object
    # without ever extracting it.
    if (
        existing_state is None
        or existing_state.gcs_generation != int(meta["gcs_generation"])
        or existing_state.gcs_uri != meta["gcs_uri"]
        or not surreal_db.anchors_exist_for_version(meta["source_id"], existing_state.version)
    ):
        return None
    logger.info(
        "[EventarcGCSRaw] Ignored already-digitalized generation %d for %s (v%d); anchors committed.",
        int(meta["gcs_generation"]),
        meta["gcs_uri"],
        existing_state.version,
    )
    return _ignored_result(meta, "already-digitalized", bucket_name, object_name, existing_state.version)


def _stale_generation_result(
    meta: GcsEventMeta, bucket_name: str, object_name: str, persisted_version: int, persisted_generation: int
) -> DigitalizeResult:
    logger.info(
        "[EventarcGCSRaw] Ignored stale generation %d for %s; persisted generation is %d",
        int(meta["gcs_generation"]),
        meta["gcs_uri"],
        persisted_generation,
    )
    return _ignored_result(meta, "stale-generation", bucket_name, object_name, persisted_version)


class ObjectGonePermanentlyError(ValueError):
    """The generation-pinned object no longer exists; no redelivery can succeed.

    Subclasses ValueError so every boundary that already classifies permanent
    validation outcomes (webhook ack-drop, deferred-task swallow) treats the
    deletion as terminal without further wiring.
    """


def _pinned_generation_missing(gcs_helpers, meta: GcsEventMeta, bucket_name: str, object_name: str) -> bool:
    """True only when the pinned generation is definitively absent.

    Probe errors are inconclusive and return False so the original failure
    keeps its retryable classification rather than dropping legitimate work.
    """
    try:
        client = gcs_helpers.get_storage_client()
        blob_kwargs: dict[str, Any] = {}
        generation = meta.get("gcs_generation")
        if generation is not None:
            blob_kwargs["generation"] = int(generation)
        return not bool(client.bucket(bucket_name).blob(object_name, **blob_kwargs).exists())
    except Exception as probe_exc:
        logger.warning(
            "[EventarcGCSRaw] Deletion probe inconclusive for gs://%s/%s: %s", bucket_name, object_name, probe_exc
        )
        return False


def _adjudicate_anchor_rejection(meta: GcsEventMeta, persisted_version: int, extracted_count: int) -> None:
    """Decide whether a zero-acceptance anchor batch is permanent or transient.

    Rejection causes split into permanent (the source was superseded or
    tombstoned — this delivery's content is genuinely stale and acking is
    correct) and transient (the version counter moved under a concurrent
    same-slug ingestion, or lock contention — redelivery converges onto the
    idempotent write). Acking a transient rejection means Eventarc never
    redelivers and the document's provenance silently never materializes
    despite the extraction spend already being burned — so the transient leg
    must answer retryable and let Pub/Sub redeliver.
    """
    from extractor import surreal_db

    # Round-18 EVENTARC-F3: the adjudication inputs themselves were unguarded.
    # A statement failure or corrupt shape on the post-write read propagated
    # into the boundary's terminal classification — converting a possibly
    # transient contention rejection into permanent provenance loss. The
    # correct degradation mirrors the counter-read semantics already below:
    # indeterminate adjudication is transient, because redelivery converges
    # idempotently in expectation (a concurrent writer completing, or the
    # store recovering). Logged at error level so a permanently corrupt row
    # stays visible through the retry-cost signal rather than silently looping.
    adjudication_read_failed = False
    try:
        post_source = surreal_db.get_source(meta["source_id"])
    except Exception as exc:
        logger.error(
            "[EventarcGCSRaw] Adjudication read failed for %s (%s); treating rejection as transient — redelivery converges idempotently.",
            meta["source_id"],
            type(exc).__name__,
        )
        post_source = None
        adjudication_read_failed = True
    # The writer rejects whenever the owner/slug version counter has moved past
    # persisted_version — so the transient predicate must mirror that condition
    # exactly, reading the SAME source_version counter row the writer compares
    # against. Reconstructing from max(source.version) is wrong: the counter is
    # monotonic and survives a sibling source moving to another slug, while the
    # row-max regresses — a replayed old version would then look same-counter
    # and retry paid extraction forever (CodeRabbit review thread on #481).
    # When the counter has moved, the rejection is permanent by design either
    # way — superseded by newer content, or the concurrent twin already
    # persisted the anchors (idempotent convergence). An indeterminate counter
    # read treats the rejection as transient: retry converges idempotently,
    # while acking a possibly-transient rejection loses provenance forever.
    counter_version = surreal_db.get_source_version_counter(meta["owner_id"], meta["doc_slug"])
    counter_moved = counter_version is not None and counter_version > persisted_version
    # gcs_status must join the predicate alongside status: a purge tombstone
    # keeps status='active' and holds its version, and the counter has not
    # moved — so a purged rejection satisfies every other transient clause.
    # With the anchor gate's gcs_status predicate, treating it as transient
    # converts a permanent drop into an unbounded retryable loop that re-burns
    # paid extraction every hop for the full subscription retention window.
    # A genuinely ABSENT row keeps the original permanent-drop adjudication
    # (the deletion is a durable fact redelivery cannot undo); only a failed
    # read or corrupt shape is indeterminate.
    adjudication_indeterminate = adjudication_read_failed
    post_version = None
    if post_source is not None:
        try:
            post_version = int(post_source.get("version") or 0)
        except (TypeError, ValueError) as exc:
            logger.error(
                "[EventarcGCSRaw] Corrupt version shape adjudicating %s (%s); treating rejection as transient.",
                meta["source_id"],
                type(exc).__name__,
            )
            adjudication_indeterminate = True
    if adjudication_indeterminate:
        # Indeterminate input must never produce a STRONGER terminality than
        # the rejection itself warrants (round-18 EVENTARC-F3): redelivery
        # converges idempotently in expectation — the concurrent writer
        # completes, or the store recovers — while acking a possibly-transient
        # rejection loses provenance forever despite committed spend.
        rejection_is_transient = True
    else:
        rejection_is_transient = bool(
            post_source is not None
            and post_version == persisted_version
            and post_source.get("status") == "active"
            and post_source.get("gcs_status") != GCS_STATUS_PURGED
            and not counter_moved
        )
    if rejection_is_transient:
        logger.warning(
            "[EventarcGCSRaw] Anchor batch rejected transiently for %s v%d (contention); "
            "answering retryable so redelivery converges.",
            meta["gcs_uri"],
            persisted_version,
        )
        raise RuntimeError(
            f"Anchor batch rejected under write contention for {meta['source_id']} v{persisted_version}; "
            "redelivery is required to converge provenance."
        )
    logger.warning(
        "[EventarcGCSRaw] Anchor batch rejected permanently for %s v%d: %d extracted anchors persisted none for owner=%s",
        meta["gcs_uri"],
        persisted_version,
        extracted_count,
        meta["owner_id"],
    )


def _mid_flight_purge_terminal_result(
    meta: GcsEventMeta, bucket_name: str, object_name: str, saved_state, extracted_count: int
) -> DigitalizeResult | None:
    """W1 tail of the purge race: extraction succeeded but the purge committed before the upsert.

    The extraction evidence is genuine, but writing it now would re-fire the
    supersession cascade and crystal downgrade over a row the tombstone
    deliberately only preserves pre-purge evidence for — the anchor gate would
    reject it anyway, and the adjudication would then (correctly) classify
    permanent. Terminate here instead: the outcome is the same permanent drop
    without the wasted batch attempt.
    """
    if saved_state.gcs_status != GCS_STATUS_PURGED:
        return None
    logger.info(
        "[EventarcGCSRaw] Source %s purge-tombstoned mid-flight; %d extracted anchors dropped for owner=%s",
        meta["source_id"],
        extracted_count,
        meta["owner_id"],
    )
    return _ignored_result(meta, "purged-tombstoned", bucket_name, object_name, saved_state.version)


def _extract_pinned_generation(meta, gcs_helpers, llm_stages, bucket_name: str, object_name: str):
    """Sign and extract the pinned-generation object, classifying gone-forever outcomes.

    Strict mode classifies signing failures deliberately. A malformed URI
    raises ValueError — already terminal under the webhook's permanent-
    outcome contract. IAM-authority failures raise the distinct
    SigningConfigurationError: retrying remains correct (redelivery
    converges once ops repairs permissions) but the loop is now a
    classified, operator-alertable signal rather than a generic
    RuntimeError indistinguishable from transient flakes — which raise
    SigningUnavailableError and keep ordinary retry semantics.
    """
    from extractor.llm import llm_transport

    # The URL must outlive the complete single-attempt extraction cascade, not
    # just the first provider call: the flex lane's documented latency envelope
    # reaches ~15 minutes, and a cascadable flex failure hands the SAME signed
    # reference to the standard fallback — a 15-minute default can expire
    # mid-cascade precisely when the fallback is most needed. Redeliveries
    # re-sign per attempt, so the extension stays scoped to one delivery.
    access_uri = gcs_helpers.generate_v4_signed_url(
        meta["gcs_uri"], generation=meta["gcs_generation"], expiration_minutes=45, strict=True
    )
    if not access_uri:
        raise RuntimeError("Could not sign generation-pinned GCS object URI")
    try:
        return llm_stages.extract_anchors_from_gcs_uri(
            gcs_uri=meta["gcs_uri"], mime_type=meta["mime_type"], doc_slug=meta["doc_slug"], access_uri=access_uri
        )
    except llm_transport.AbnormalFinishError:
        # The rejection is the delivery's terminal truth regardless of object
        # existence: the provider billed the partial generation, and the
        # spend-recording handler upstream must see the rejection vocabulary —
        # laundering it into the object-gone conversion would strand the
        # billed usage in the wrong terminal classification (CodeRabbit
        # round-3 on #577).
        raise
    except Exception as extract_exc:
        # A generation-pinned object deleted between event emission and
        # extraction (lifecycle expiry, overwrite, manual delete) can never be
        # digitalized from this delivery — the event is immutable, so retrying
        # loops the same permanent failure for the full subscription retention
        # window. Classify definitively-absent objects as terminal; anything
        # inconclusive keeps the retryable path.
        if _pinned_generation_missing(gcs_helpers, meta, bucket_name, object_name):
            raise ObjectGonePermanentlyError(
                f"Pinned generation of gs://{bucket_name}/{object_name} no longer exists; "
                "the object cannot be digitalized from this delivery."
            ) from extract_exc
        raise


def _purge_tombstone_terminal_result(
    meta: GcsEventMeta, bucket_name: str, object_name: str, existing_state
) -> DigitalizeResult | None:
    """Return the terminal ignored result when the delivery targets a purge-tombstoned source.

    A purged row means the pinned object generation is gone, and GCS
    generations never recur — so a delivery at an equal-or-older generation is
    guaranteed to fail extraction after burning the signing + provider
    round-trip. Terminate before the spend. Only a strictly newer generation
    (a genuine re-upload) may proceed; the upsert enforces the same contract
    for the mid-flight race where the purge lands after this check.
    """
    if (
        existing_state is None
        or existing_state.gcs_status != GCS_STATUS_PURGED
        or (int(meta["gcs_generation"]) > 0 and int(meta["gcs_generation"]) > existing_state.gcs_generation)
    ):
        return None
    logger.info(
        "[EventarcGCSRaw] Ignored generation %d for %s; source is purge-tombstoned at generation %d.",
        int(meta["gcs_generation"]),
        meta["gcs_uri"],
        existing_state.gcs_generation,
    )
    return _ignored_result(meta, "purged-tombstoned", bucket_name, object_name, existing_state.version)


def _digitalize_gcs_object(payload: dict[str, Any], bucket_name: str, object_name: str) -> DigitalizeResult:
    """Upsert source metadata and extract verbatim anchors from a raw/ GCS object."""
    from extractor import surreal_db
    from extractor.llm import llm_gateway, llm_stages

    meta = _parse_gcs_event_fields(payload, bucket_name, object_name)
    # T10-A1: the inline Eventarc extraction path is the proven highest-frequency
    # error source in production (AETHEROMNI-M, culprit /internal/events/gcs-raw/)
    # and runs outside both process_document_task and any user session — without
    # this enrichment its Sentry events carry no tenant identity. Both the webhook
    # leg and the deferred Cloud Tasks leg funnel through this function, so the
    # single point covers both. Enrichment is scope-local decoration and no-ops
    # when Sentry is unconfigured or the id is empty.
    from core.sentry_scope import enrich_sentry_user_scope

    enrich_sentry_user_scope(meta["owner_id"])
    existing_state = surreal_db.get_source_version_state(meta["source_id"])
    if existing_state is not None and existing_state.is_stale_for(int(meta["gcs_generation"])):
        return _stale_generation_result(
            meta, bucket_name, object_name, existing_state.version, existing_state.gcs_generation
        )
    purge_terminal = _purge_tombstone_terminal_result(meta, bucket_name, object_name, existing_state)
    if purge_terminal is not None:
        return purge_terminal
    replay_result = _equal_generation_replay_result(meta, bucket_name, object_name, existing_state)
    if replay_result is not None:
        return replay_result
    # BudgetExceededException propagates to the view, which acknowledges the
    # event as deferred (2xx) instead of retrying a permanently-failing delivery.
    llm_gateway.enforce_monthly_budget()

    from extractor.gcp import gcs as gcs_helpers

    try:
        extracted = _extract_pinned_generation(meta, gcs_helpers, llm_stages, bucket_name, object_name)
    except llm_gateway.AbnormalFinishError as rejection:
        # The rejection is input-deterministic — the same object bytes, model,
        # and generation config reproduce it on every redelivery, so this
        # delivery must classify terminally at the boundary rather than loop
        # the billed regeneration for the whole subscription retention window
        # (CodeRabbit round-2 on #577). The provider billed the partial output
        # either way; record the spend here so both boundary legs (webhook and
        # deferred task) share the single accounting point.
        _record_eventarc_spend(
            rejection.billed_model or settings.GEMINI_MODEL_LITE,
            rejection.input_tokens,
            rejection.output_tokens,
            served_flex=rejection.served_flex,
        )
        raise
    _record_eventarc_spend(
        str(extracted.get("model_used") or settings.GEMINI_MODEL_LITE),
        int(extracted.get("input_tokens") or 0),
        int(extracted.get("output_tokens") or 0),
        served_flex=bool(extracted.get("served_flex")),
    )
    anchors = (extracted.get("anchors") or [])[:MAX_ANCHORS_PER_OBJECT]
    _attach_anchor_embeddings(anchors, llm_stages)
    version = surreal_db.get_next_source_version(meta["owner_id"], meta["doc_slug"])

    saved_state = surreal_db.upsert_source_version_state(
        surreal_db.SourceUpsert(
            source_id=meta["source_id"],
            doc_slug=meta["doc_slug"],
            owner_id=meta["owner_id"],
            title=meta["title"],
            mime_type=meta["mime_type"],
            gcs_uri=meta["gcs_uri"],
            sha256=meta["sha256"],
            gcs_generation=meta["gcs_generation"],
            version=version,
        )
    )
    # upsert_source may converge a retry onto the existing version; anchors
    # must be written under the version actually persisted (AUD-264/285).
    if saved_state.is_stale_for(int(meta["gcs_generation"])):
        return _stale_generation_result(meta, bucket_name, object_name, saved_state.version, saved_state.gcs_generation)
    mid_flight_terminal = _mid_flight_purge_terminal_result(meta, bucket_name, object_name, saved_state, len(anchors))
    if mid_flight_terminal is not None:
        return mid_flight_terminal
    persisted_version = saved_state.version
    anchors_created = 0
    if anchors:
        anchors_created = surreal_db.create_anchors_with_provenance(
            surreal_db.AnchorBatchWrite(
                source_id=meta["source_id"],
                doc_slug=meta["doc_slug"],
                owner_id=meta["owner_id"],
                version=persisted_version,
                anchors=anchors,
            )
        )

    if anchors and anchors_created == 0:
        _adjudicate_anchor_rejection(meta, persisted_version, len(anchors))
    logger.info(
        "[EventarcGCSRaw] Digitalized %s v%d (%d anchors) for owner=%s",
        meta["gcs_uri"],
        persisted_version,
        anchors_created,
        meta["owner_id"],
    )
    return {
        "status": "accepted",
        "bucket": bucket_name,
        "name": object_name,
        "source_id": meta["source_id"],
        "version": persisted_version,
        "anchors_created": anchors_created,
    }


def _build_eventarc_audiences(request) -> list[str]:
    worker_url = (getattr(settings, "WORKER_URL", "") or "").strip()
    candidates = [
        worker_url,
        f"{worker_url.rstrip('/')}{request.path}" if worker_url else "",
        request.build_absolute_uri(request.path),
    ]
    return [url for url in candidates if url]


def _eventarc_service_accounts() -> tuple[str, ...]:
    candidates = (
        settings.EVENTARC_SERVICE_ACCOUNT or os.getenv("EVENTARC_SERVICE_ACCOUNT", ""),
        getattr(settings, ENV_CLOUD_TASKS_SA, "") or os.getenv(ENV_CLOUD_TASKS_SA, ""),
    )
    return tuple(sa.strip() for sa in candidates if sa and sa.strip())


DEFERRED_DIGITALIZATION_COUNTDOWN = 6 * 60 * 60
# Explicit chain ceiling (round-12): the lifecycle TTL on raw/ephemeral/
# objects already bounds legitimate chains to a handful of hops, but that
# bound is infrastructural — a drifted lifecycle rule or a non-ephemeral
# prefix would make a deterministic-failure chain perpetual. 40 hops is
# ~10 days at the 6h cadence: unreachable by any legitimate chain, so the
# ceiling converts the implicit infrastructure bound into an explicit one.
MAX_DEFER_HOPS = 40


def _enqueue_digitalization_retry(bucket_name: str, object_name: str, event: dict[str, Any]) -> None:
    """Dispatch a budget-deferred digitalization on the long countdown.

    The defer is the only durable retry path for a budget-deferred raw/
    object; swallowing the enqueue failure would ack the delivery and
    strand the object. Propagate so the delivery retries.
    """
    import hashlib

    import extractor.tasks.cloud_tasks as cloud_tasks
    from extractor.tasks.cloud_tasks import _resolve_queue_path

    # Deterministic hop-scoped identity: the hop counter derives from the
    # immutable delivery payload, so a redriven duplicate of the same delivery
    # recomputes the SAME name and Cloud Tasks' AlreadyExists dedupes it,
    # while each genuine chain hop mints a fresh name that cannot collide
    # with the previous task's still-reserved one. Without this, an ambiguous
    # create_task response (committed but timed out) re-enqueued under a fresh
    # random uuid and both deliveries eventually ran the paid extraction.
    hop = int(event.get("_defer_hop") or 0) + 1
    event = {**event, "_defer_hop": hop}
    generation = str(event.get("generation") or "")
    digest = hashlib.sha256(f"{bucket_name}\x00{object_name}\x00{generation}\x00{hop}".encode()).hexdigest()[:40]
    preassigned = f"{_resolve_queue_path()}/tasks/digitalize-{digest}"
    try:
        cloud_tasks.enqueue(
            DIGITALIZE_GCS_OBJECT_TASK,
            {"bucket": bucket_name, "name": object_name, "event": event},
            countdown=DEFERRED_DIGITALIZATION_COUNTDOWN,
            preassigned_task_name=preassigned,
        )
    except Exception:
        logger.exception("[EventarcGCSRaw] Failed to defer digitalization of gs://%s/%s", bucket_name, object_name)
        raise


def _defer_digitalization(payload: dict[str, Any], bucket_name: str, object_name: str) -> None:
    """Re-drive a budget-deferred Eventarc object on a long countdown.

    A 202 acknowledgement tells Eventarc not to retry, so without this the
    object would never be digitalized and the raw/ lifecycle rule could
    delete it before the monthly budget resets.
    """
    if settings.DEBUG:
        # Offline development has no Cloud Tasks transport, so the deferral
        # cannot execute — but dropping it silently leaves the developer
        # watching a budget-deferred object never digitalize with no signal
        # as to why (round-11 T6).
        logger.warning(
            "[EventarcGCSRaw] Budget-deferred digitalization of gs://%s/%s cannot re-arm offline "
            "(no Cloud Tasks transport); the object will not be digitalized in this environment.",
            bucket_name,
            object_name,
        )
        return
    _enqueue_digitalization_retry(bucket_name, object_name, payload)


def _deferred_object_still_exists(bucket_name: str, object_name: str, event: dict[str, Any]) -> bool:
    """Best-effort existence check for the generation pinned by a deferred task.

    A budget-deferred object is retried on a long countdown chain, but raw/
    lifecycle rules can delete it before the monthly budget resets. Once the
    pinned generation is gone no retry can ever succeed — the chain must end
    instead of re-enqueueing forever. When the existence probe itself errors
    the probe is inconclusive and the normal retry semantics decide, so this
    returns True (proceed) rather than silently dropping legitimate work.
    """
    try:
        generation = _parse_object_generation(event)
    except ValueError:
        generation = None
    try:
        from extractor.gcp import gcs as gcs_helpers

        client = gcs_helpers.get_storage_client()
        blob_kwargs: dict[str, Any] = {}
        if generation is not None:
            blob_kwargs["generation"] = int(generation)
        return bool(client.bucket(bucket_name).blob(object_name, **blob_kwargs).exists())
    except Exception as exc:
        logger.warning(
            "[EventarcGCSRaw] Existence probe inconclusive for gs://%s/%s: %s", bucket_name, object_name, exc
        )
        return True


def digitalize_gcs_object_task(task_payload: TaskPayload) -> None:
    """Cloud Tasks handler that retries a budget-deferred GCS digitalization."""

    event = task_payload.get("event")
    bucket_name = str(task_payload.get("bucket") or "")
    object_name = str(task_payload.get("name") or "")
    if not isinstance(event, dict) or not bucket_name or not object_name:
        logger.warning("[EventarcGCSRaw] Deferred digitalization task has an invalid payload; dropping.")
        return
    raw_hop: Any = event.get("_defer_hop") or 0
    try:
        hop = raw_hop if isinstance(raw_hop, int) else int(str(raw_hop))
    except TypeError, ValueError:
        # Round-18 EVENTARC-F4: a corrupt _defer_hop crashed the parse OUTSIDE
        # every classification ladder — the immutable poison task burned the
        # queue's entire attempt budget before deletion. Same terminal-drop
        # shape as the invalid-payload branch above: the payload can never
        # become valid.
        logger.error(
            "[EventarcGCSRaw] Defer task carried unparseable _defer_hop %r for gs://%s/%s; dropping terminally.",
            raw_hop,
            bucket_name,
            object_name,
        )
        return
    if hop > MAX_DEFER_HOPS:
        # Terminal by design: a chain that outlived every legitimate window
        # is definitionally failing deterministically (the object it pins
        # would otherwise have been lifecycle-deleted long ago). Acking ends
        # it — re-raising would burn another full attempt budget per hop.
        logger.error(
            "[EventarcGCSRaw] Defer hop ceiling (%d) reached for gs://%s/%s at hop %d; ending chain. "
            "The underlying failure is deterministic — investigate the extraction path rather than retrying.",
            MAX_DEFER_HOPS,
            bucket_name,
            object_name,
            hop,
        )
        return
    if not _deferred_object_still_exists(bucket_name, object_name, event):
        logger.warning(
            "[EventarcGCSRaw] Deferred object gs://%s/%s no longer exists (lifecycle expiry or overwrite); "
            "ending the defer chain. The document cannot be digitalized from this object.",
            bucket_name,
            object_name,
        )
        return
    _run_deferred_digitalization(event, bucket_name, object_name)


def _run_deferred_digitalization(event: dict, bucket_name: str, object_name: str) -> None:
    """Run the deferred digitalization, mapping every failure class onto the
    chain contract: terminal outcomes end quietly here, transient failures
    re-arm the insurance chain and propagate so the queue retry budget
    covers short outages."""
    from extractor import surreal_db
    from extractor.llm import llm_gateway

    try:
        _digitalize_gcs_object(event, bucket_name, object_name)
    except llm_gateway.BudgetExceededException:
        if settings.DEBUG:
            return
        # Same contract as _defer_digitalization: a swallowed enqueue
        # failure would ack this delivery and strand the object.
        _enqueue_digitalization_retry(bucket_name, object_name, event)
    except llm_gateway.AbnormalFinishError as exc:
        # Terminal for the same reason the webhook leg ack-drops it: the
        # rejection is input-deterministic, and its spend was recorded at the
        # extraction site. Retrying would only rebill the same doomed
        # generation (CodeRabbit round-2 on #577).
        logger.warning(
            "[EventarcGCSRaw] Deferred digitalization hit terminal abnormal finish for gs://%s/%s (%s); ending chain",
            bucket_name,
            object_name,
            exc.finish_reason or exc,
        )
    except ValueError as exc:
        # The Eventarc receiver treats ValueError as a permanent 400. A deferred
        # task must use the same terminal classification; otherwise Cloud Tasks
        # retries an object that cannot become valid until its maximum retry
        # budget is exhausted.
        logger.warning(
            "[EventarcGCSRaw] Deferred digitalization permanently failed for gs://%s/%s: %s",
            bucket_name,
            object_name,
            exc,
        )
    except surreal_db.SurrealStatementError as exc:
        # Same terminality as the webhook leg: deterministic for the immutable
        # object. Without this classification the insurance re-arm looped the
        # chain to its hop ceiling, re-billing the extraction at every hop
        # (round-17 WEBHOOK-F3). The stranded spend is logged at error level
        # in both legs so the loss stays operator-visible.
        logger.exception(
            "[EventarcGCSRaw] Deferred digitalization hit deterministic store failure for gs://%s/%s; ending chain.",
            bucket_name,
            object_name,
        )
    except Exception:
        # Non-terminal (transient or unexpected) failure: the queue's bounded
        # attempts cover short outages, but an outage outlasting them deletes
        # the delivery — no dead-letter queue exists — and the object strands
        # until the raw/ lifecycle rule destroys it (round-11 T1).
        _mint_insurance_rearm(bucket_name, object_name, event)
        raise


def _mint_insurance_rearm(bucket_name: str, object_name: str, event: dict) -> None:
    """Schedule the successor defer hop as insurance before the delivery retries.

    The deterministic hop-scoped name dedupes across redelivered attempts of
    the same delivery, the AlreadyExists-as-success semantics keep repeat
    mints harmless, and the equal-generation replay short-circuit makes the
    eventual fire cheap when a queue retry already recovered first.
    """
    if settings.DEBUG:
        return
    try:
        _enqueue_digitalization_retry(bucket_name, object_name, event)
    except Exception:
        # The original failure remains the authoritative signal: the queue
        # retry driven by the caller's re-raise is the fast-path recovery,
        # and a failed insurance mint must not mask it.
        logger.exception(
            "[EventarcGCSRaw] Insurance re-arm enqueue failed for gs://%s/%s; relying on queue retry",
            bucket_name,
            object_name,
        )


def _digitalize_or_error_response(payload, bucket_name, object_name):
    """Run Eventarc digitalization, mapping outcomes to the receiver contract."""
    from extractor import surreal_db
    from extractor.llm import llm_gateway

    try:
        return _digitalize_gcs_object(payload, bucket_name, object_name), None
    except llm_gateway.BudgetExceededException as exc:
        # Acknowledge (202) so Eventarc does not retry a permanently-failing
        # delivery; the deferred Cloud Task re-drives it after the budget
        # window instead of losing the object to the raw/ lifecycle rule.
        logger.warning("[EventarcGCSRaw] Monthly budget exceeded for gs://%s/%s: %s", bucket_name, object_name, exc)
        _defer_digitalization(payload, bucket_name, object_name)
        return None, JsonResponse({"status": "deferred", "reason": "monthly-budget-exceeded"}, status=202)
    except llm_gateway.AbnormalFinishError as exc:
        # Same terminality as the validation leg: an abnormal finish is
        # input-deterministic, so redelivery can only rebill the same doomed
        # generation. Spend was already recorded at the extraction site;
        # ack-drop here or Pub/Sub loops the poison delivery for the full
        # retention window with nothing but repeated spend to show for it
        # (CodeRabbit round-2 on #577).
        logger.warning(
            "[EventarcGCSRaw] Terminal abnormal finish for gs://%s/%s (%s); dropping delivery",
            bucket_name,
            object_name,
            exc.finish_reason or exc,
        )
        return None, JsonResponse({"status": "dropped", "reason": "abnormal-generation-finish"})
    except ValueError as exc:
        # ValueError outcomes are terminal: they derive from immutable object
        # properties (path, slug, metadata, generation), so no redelivery can
        # succeed. Ack-drop (200) per the module error contract — a 400/4xx is
        # a NACK to Pub/Sub and loops the poison message for the full 24h
        # subscription retention window with no dead-letter parking.
        logger.warning("[EventarcGCSRaw] Permanent failure for gs://%s/%s: %s", bucket_name, object_name, exc)
        return None, JsonResponse({"status": "dropped", "reason": "permanent-validation-failure"})
    except surreal_db.SurrealStatementError as exc:
        # Round-17 WEBHOOK-F1/F3: an RPC-level statement failure is
        # deterministic for the immutable event — the transport itself
        # refuses to retry it internally — yet it used to fall into the
        # retryable catch-all below, so Pub/Sub redelivery re-ran the full
        # PAID extraction to fail the identical write again, compounding the
        # sunk spend once per redelivery (and once per insurance hop in the
        # deferred chain). Write contention never lands here: the anchor-batch
        # design adjudicates contention by post-write state inspection, not
        # exceptions. Error-level logging because the extraction spend is
        # genuinely stranded — the object will not ingest — and that loss
        # must stay operator-visible rather than warning-quiet.
        logger.exception(
            "[EventarcGCSRaw] Terminal deterministic store failure for gs://%s/%s; extraction spend stranded, "
            "dropping delivery.",
            bucket_name,
            object_name,
        )
        return None, JsonResponse({"status": "dropped", "reason": "deterministic-store-failure"})
    except Exception as exc:
        logger.exception("[EventarcGCSRaw] Digitalization failed for gs://%s/%s: %s", bucket_name, object_name, exc)
        return None, JsonResponse({"error": "Eventarc digitalization failed; retryable."}, status=503)


def _accepts_eventarc_event_type(event_type: str) -> bool:
    """Accept finalized storage events; empty type is allowed because Pub/Sub push deliveries carry the CloudEvent type in message attributes, not the body (AUD-284)."""
    return not event_type or event_type == "google.cloud.storage.object.v1.finalized"


def _raw_upload_ignore_reason(object_name: str, bucket_name: str, configured_bucket: str) -> str | None:
    """Return the ignore reason for non-raw-path or foreign-bucket deliveries, else None."""
    if not object_name.startswith("raw/") or ".." in object_name.split("/") or not bucket_name:
        return "non-raw-prefix"
    # Fail closed when GS_BUCKET_NAME is unconfigured: an empty configured
    # bucket must never accept every delivery — without it the receiver cannot
    # distinguish the provisioned media bucket from a foreign one, and the
    # immutable event can never become valid on redelivery either way.
    if not configured_bucket or bucket_name != configured_bucket:
        return "unrecognized-bucket"
    return None


@method_decorator(csrf_exempt, name="dispatch")
class EventarcGCSRawView(View):
    """OIDC-verified Eventarc receiver scoped strictly to raw/ GCS uploads."""

    http_method_names = ["post"]

    def post(self, request: HttpRequest) -> JsonResponse:
        if not verify_oidc_token(
            request,
            _build_eventarc_audiences(request),
            expected_service_accounts=_eventarc_service_accounts(),
        ):
            return JsonResponse({"error": "Unauthorized Eventarc invocation."}, status=401)

        payload, event_type, error_response = _parse_eventarc_payload(request)
        if error_response is not None or payload is None:
            return error_response

        if not _accepts_eventarc_event_type(event_type):
            return JsonResponse({"status": "ignored", "reason": "non-finalized-event"})

        object_name = str(payload.get("name") or "")
        bucket_name = str(payload.get("bucket") or "")
        configured_bucket = (getattr(settings, "GS_BUCKET_NAME", "") or "").strip()
        ignore_reason = _raw_upload_ignore_reason(object_name, bucket_name, configured_bucket)
        if ignore_reason:
            return JsonResponse({"status": "ignored", "reason": ignore_reason})

        result, error_response = _digitalize_or_error_response(payload, bucket_name, object_name)
        if error_response is not None:
            return error_response
        return JsonResponse(result)
