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

"""Document upload view with hash deduplication and retry-clone paths.

Error contract: view-layer convention — validation and backend failures
surface as ``JsonResponse``/redirect-with-messages, not raised exceptions.
"""

from __future__ import annotations

import logging
import os
import uuid

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect
from django.utils import timezone
from django.views import View

import extractor.views.view_common as view_common
from extractor import surreal_db
from extractor.document_record import DocumentRecord, DocumentWritePayload
from extractor.documents import document_lifecycle
from extractor.documents.file_ingest import (
    ALLOWED_UPLOAD_EXTENSIONS,
    VIDEO_FILE_EXTENSIONS,
    calculate_file_sha256,
)
from extractor.log_security import logsafe
from extractor.models import AuditAction, DocumentStatus
from extractor.request_utils import get_client_ip
from extractor.task_state import (
    IN_FLIGHT_STATUSES,
    PENDING_OP_REEMBED,
    PENDING_OPERATION,
    PROCESS_DOCUMENT_TASK,
)
from extractor.utils import broadcast_status_change

logger = logging.getLogger(view_common.VIEWS_LOGGER_NAME)

# Aggregate batch cap: Cloud Run rejects requests over ~32MB before Django
# runs, so an unbounded multi-file POST surfaces as an opaque platform 413.
MAX_UPLOAD_BATCH_SIZE = 20
MAX_UPLOAD_FILE_BYTES = 30 * 2**20
# Aggregate batch bytes cap: per-file limits alone cannot keep a multi-file
# POST under the Cloud Run ~32MB platform ceiling (20 files x 30MB dwarfs it),
# and the platform 413 kills the request before Django can render an honest
# error. Enforced both client-side (so the batch never leaves the browser)
# and here — multipart framing overhead rides on top, so the cap deliberately
# matches the single-file limit rather than the exact platform number.
MAX_UPLOAD_BATCH_BYTES = 30 * 2**20


def _upload_title_from_filename(orig_name: str) -> str:
    """Return a displayable title derived from a validated uploaded filename."""

    return os.path.splitext(os.path.basename(orig_name))[0].replace("_", " ").replace("-", " ").strip()


# Round-18 UPLOAD-F3: extension was the only content gate on both sides — a
# renamed executable or polyglot wrote hostile bytes into the bucket AND
# dual-wrote them into the raw/ provenance path, spending extraction on
# guaranteed garbage. Binary formats carry reliable signatures; text formats
# stay extension-gated because any bytes are valid text.
_BINARY_MAGIC: dict[str, tuple[bytes, ...] | str] = {
    "pdf": (b"%PDF-",),
    "png": (b"\x89PNG\r\n\x1a\n",),
    "jpg": (b"\xff\xd8\xff",),
    "jpeg": (b"\xff\xd8\xff",),
    "gif": (b"GIF87a", b"GIF89a"),
    "tiff": (b"II*\x00", b"MM\x00*"),
    "xlsx": (b"PK\x03\x04",),
    "webm": (b"\x1a\x45\xdf\xa3",),
    # RIFF-prefixed containers need the format tag at offset 8.
    "webp": "riff:WEBP",
    # ISO-BMFF video carries the brand box at offset 4. Legacy QuickTime
    # (.mov) predates the brand requirement and may open with the media atom
    # directly (CodeRabbit #633 thread 2 — valid regression-vs-extension-
    # gating catch): accept the classic top-level atom names alongside ftyp.
    "mp4": "ftyp",
    "mov": "ftyp-or-qt-atom",
    "m4v": "ftyp",
    "heic": "ftyp",
    "heif": "ftyp",
}


def _sniff_magic_bytes(ext: str, header: bytes) -> bool:
    """True when the file's leading bytes match the extension's binary format."""
    rule = _BINARY_MAGIC.get(ext)
    if rule is None or not header:
        return True  # text formats and empty reads stay extension-gated
    if isinstance(rule, str):
        if rule == "ftyp":
            return header[4:8] == b"ftyp"
        if rule == "ftyp-or-qt-atom":
            return header[4:8] in (b"ftyp", b"moov", b"mdat", b"wide", b"free", b"skip")
        # riff:WEBP — RIFF-prefixed container carries the format tag at offset 8.
        return header[:4] == b"RIFF" and header[8:12] == b"WEBP"
    return any(header.startswith(sig) for sig in rule)


def _validate_upload_file(orig_name: str, size: int) -> dict[str, str] | None:

    ext = os.path.splitext(orig_name)[1].lower().replace(".", "")
    if not ext or ext not in ALLOWED_UPLOAD_EXTENSIONS:
        return {
            "status": "error",
            "name": orig_name,
            "error": f"Unsupported file type. Supported types: {', '.join(sorted(ALLOWED_UPLOAD_EXTENSIONS))}",
        }
    if not _upload_title_from_filename(orig_name):
        return {
            "status": "error",
            "name": orig_name,
            "error": "Filename must include a meaningful title before its extension.",
        }
    if size > MAX_UPLOAD_FILE_BYTES:
        return {"status": "error", "name": orig_name, "error": f"'{orig_name}' exceeds maximum 30MB constraint."}
    return None


def _find_existing_doc_by_hash(file_hash: str, user_id: str | None = None) -> DocumentRecord | None:
    """Return only a same-tenant duplicate; private documents are never globally shared."""
    if not user_id:
        return None
    return surreal_db.get_document_by_hash(file_hash, user_id=str(user_id))


def _probe_raw_object_exists(file_reference: str) -> bool | None:
    """Tri-state existence probe for the backing object of a full reprocess.

    Returns True/False when conclusive, None when the probe itself is
    inconclusive (offline mode, storage backend unreachable) — in that case
    the retry must proceed and let the worker adjudicate, matching the
    deferred-task probe contract. Parsing mirrors the worker-side resolution
    in tasks_entry._get_working_path_surreal: both gs:// URIs and canonical
    django-storages object keys are valid file references.
    """
    from extractor.surreal.surreal_offline_store import is_offline

    if is_offline():
        return None
    file_reference = (file_reference or "").strip()
    if not file_reference:
        return False
    try:
        import urllib.parse

        from extractor.gcp.gcs import get_gcs_bucket

        bucket = get_gcs_bucket()
        if file_reference.startswith("gs://"):
            parsed = urllib.parse.urlparse(file_reference)
            if parsed.netloc != bucket.name:
                return False
            blob_name = parsed.path.lstrip("/")
        else:
            blob_name = file_reference.lstrip("/")
        if not blob_name or blob_name.startswith("../"):
            return False
        return bool(bucket.blob(blob_name).exists())
    except Exception:
        logger.warning("[Upload] Raw-object existence probe inconclusive; proceeding with retry", exc_info=True)
        return None


def _repoint_failed_doc_bytes(existing_doc, orig_name: str, uploaded_file) -> dict:
    """Save the re-uploaded bytes and repoint the expired-object row at them.

    Round-18 UPLOAD-F2: the pre-fix error instructed the user to "upload it
    again" — but the dedupe route sends every same-bytes re-upload straight
    back into the probe failure, a permanent dead-end. The user is holding
    the bytes right now: save them and repoint the existing row (hash-
    identical by construction, so content identity is preserved exactly) —
    edits, quiz state, and provenance survive. Returns {"doc", "error"} —
    exactly one is populated.
    """
    import logging
    import os
    import uuid as _uuid

    from django.core.files.storage import default_storage

    from extractor import surreal_db
    from extractor.views import view_common

    logger = logging.getLogger(view_common.VIEWS_LOGGER_NAME)

    if uploaded_file is None:
        return {
            "doc": None,
            "error": (
                f"The original file for '{orig_name}' is no longer in storage "
                "(retention expired); delete the document and upload it again."
            ),
        }
    # The dedupe-race path reaches here after the file was already consumed
    # once by a storage save — rewind defensively or the repoint writes a
    # zero-byte object (calculate_file_sha256 leaves the pointer at 0, but an
    # earlier save reads it to EOF).
    uploaded_file.seek(0)
    ext = os.path.splitext(orig_name)[1].lower()
    # Content-addressed repoint key (CodeRabbit #633 thread 3): concurrent
    # same-bytes retries can both probe the object missing and race the
    # repoint — random-uuid keys would let the loser's unconditional write
    # displace the winner's reference and orphan the winner's object. The
    # bytes are hash-identical across racers by construction (the dedupe path
    # matched them), so keying on the row's content hash makes the race
    # benign by construction: both racers write the same object to the same
    # key, and either write order converges on the identical reference. The
    # object is content-defined, so cross-document convergence on one object
    # is correct dedupe at the storage layer, not aliasing.
    content_hash = view_common.doc_field(existing_doc, "file_hash") or _uuid.uuid4().hex
    repoint_name = f"uploads/repoint-{content_hash}{ext}"
    # django-storages unique-ifies colliding keys, which would re-open the
    # divergence the content key exists to close: reference the canonical
    # key unconditionally and delete any suffixed duplicate a simultaneous
    # create produced. Content is hash-identical across racers, so whoever
    # physically wrote the canonical object is irrelevant.
    if default_storage.exists(repoint_name):
        saved_repoint = repoint_name
    else:
        saved_repoint = default_storage.save(repoint_name, uploaded_file)
        if saved_repoint != repoint_name:
            try:
                default_storage.delete(saved_repoint)
            except Exception:
                logger.warning("[Upload] Repoint duplicate cleanup failed for %s", saved_repoint)
            saved_repoint = repoint_name
    # Transport failure raises here, landing in the caller's honest "could
    # not be processed" error — strictly better than pointing the pipeline
    # at the expired object. The requeue CAS then carries the normal retry
    # semantics unchanged.
    # update_document dual-paths offline (ORM) vs production (Surreal): raw
    # surreal_db.run is a no-op envelope offline, which would strand the
    # repoint exactly where the dead-end was — the row still pointing at the
    # expired object while the freshly saved bytes orphan.
    repointed = surreal_db.update_document(
        view_common.extract_clean_doc_uuid(existing_doc),
        {"file": saved_repoint},
    )
    if repointed is None:
        # The row write failed or was fenced — continuing would requeue
        # extraction against the EXPIRED object (the very dead-end being
        # fixed) while the freshly saved bytes orphan in the bucket. Clean
        # up and answer transiently honest.
        try:
            default_storage.delete(saved_repoint)
        except Exception:
            logger.warning("[Upload] Repoint orphan cleanup failed for %s", saved_repoint)
        return {
            "doc": None,
            "error": "The store is temporarily unavailable — the upload was not saved. Please try again shortly.",
        }
    updated = dict(existing_doc)
    updated["file"] = saved_repoint
    return {"doc": updated, "error": None}


def _retry_failed_doc(request, existing_doc, orig_name: str, uploaded_file=None) -> dict[str, str]:
    import extractor.tasks.cloud_tasks as cloud_tasks
    from extractor.task_state import REEMBED_DOCUMENT_TASK

    ip = get_client_ip(request)
    # Dict-shaped docs can carry retry_count=NONE from rows predating the
    # schema field; the default only covers a missing key/attribute.
    retry_cnt = view_common.doc_field(existing_doc, "retry_count") or 0
    if retry_cnt >= 3:
        # UPLOAD-F2 tail: the pre-fix copy was a no-remediation dead-end. The
        # honest guidance: identical bytes re-uploaded after deletion start a
        # FRESH document (the dedupe row is gone), while a same-bytes retry
        # against this row would fail deterministically a fourth time.
        return {
            "status": "error",
            "name": orig_name,
            "error": (
                f"'{orig_name}' has failed processing 3 times — the file is very likely malformed or unsupported "
                "in practice. Delete the document and re-upload only if the file itself has changed."
            ),
        }

    doc_uuid = view_common.extract_clean_doc_uuid(existing_doc)
    actor_id = view_common.get_request_actor_id(request)
    # Preflight the backing object before any state flip: raw/ephemeral
    # objects are TTL-bound, so a late retry of a fully-reprocessed document
    # would otherwise flip PENDING, dispatch, burn a worker cycle, and land
    # back at FAILED. Reembed-only retries are exempt — they read the edited
    # markdown from the database, never the raw object. An inconclusive probe
    # proceeds: the worker fails honestly and dropping legitimate work is worse.
    pending_reembed_pre = (view_common.doc_field(existing_doc, PENDING_OPERATION) or "") == PENDING_OP_REEMBED
    if not pending_reembed_pre:
        object_exists = _probe_raw_object_exists(view_common.doc_field(existing_doc, "file") or "")
        if object_exists is False:
            repoint = _repoint_failed_doc_bytes(existing_doc, orig_name, uploaded_file)
            if repoint["error"] is not None:
                return {"status": "error", "name": orig_name, "error": repoint["error"]}
            existing_doc = repoint["doc"]
    # A doc marked pending_operation="reembed" carries user edits in
    # refined_markdown; routing it through full re-extraction would destroy
    # them (AUD-355). Keep the marker and re-enqueue only the re-embed,
    # mirroring the documents-view retry path. The marker is also pinned in
    # the CAS so a concurrent state change cannot be clobbered (AUD-433).
    # CAS on FAILED only: a concurrent retry/reaper/cancel between the dedup
    # read and this write must not be clobbered back to PENDING, and a doc
    # that reached COMPLETED concurrently must not be bounced backwards.
    # Mint before the CAS: the identity rotates atomically with the status
    # flip, closing the window a superseded delivery could claim in (P2-3).
    task_identity = cloud_tasks.mint_document_task_identity()
    outcome = document_lifecycle.requeue_document_for_reprocessing(
        doc_uuid,
        existing_doc,
        retry_count=retry_cnt,
        is_restart=False,
        allowed_statuses=[DocumentStatus.FAILED],
        new_cloud_task_name=task_identity,
    )
    if outcome is None:
        return {
            "status": "error",
            "name": orig_name,
            "error": f"File '{orig_name}' changed state while retrying; refresh and try again.",
        }
    doc_ref = outcome.doc_ref
    pending_reembed = outcome.reembed_only

    view_common.record_view_audit(
        request,
        AuditAction.UPLOAD,
        f"File '{orig_name}' re-uploaded; resetting failed pipeline status and re-enqueuing.",
        document=doc_ref,
        ip=ip,
    )

    task_name = REEMBED_DOCUMENT_TASK if pending_reembed else PROCESS_DOCUMENT_TASK
    cloud_tasks.enqueue_document_task(
        task_name, offline_doc=doc_ref, surreal_uuid=doc_uuid, preassigned_task_name=task_identity
    )

    # Reprocessing may change derived content; drop cached answers built on it.
    view_common.invalidate_doc_rag_caches(doc_uuid)
    broadcast_status_change(str(doc_uuid), DocumentStatus.PENDING, owner_id=actor_id)
    return {"status": "success", "name": f"{orig_name} (re-enqueued)"}


def _write_provenance_raw_object(saved_path: str, orig_name: str, title: str, file_hash: str, actor_id: str) -> None:
    """Best-effort dual-write of an upload into the raw/ provenance ingestion path.

    The Eventarc pipeline only produces anchors for objects under raw/; UI
    uploads historically never reached it, leaving Strict Librarian, crystal
    grounding, and quiz generation without provenance input (ARCH-PROV-01).
    The object path carries the server-controlled owner/slug contract the
    receiver validates. The slug is content-addressed (title + hash prefix):
    re-uploading identical bytes re-keys the same lineage with correct version
    semantics, while differing content can never collide across documents.

    Failure must never break the upload itself — the provenance leg is an
    enhancement, not a hard dependency — so every exception is logged and
    swallowed. Extractions are budget-gated downstream: monthly-budget
    exhaustion defers digitalization rather than dropping it.
    """
    try:
        from django.conf import settings
        from django.utils.text import slugify

        bucket_name = (getattr(settings, "GS_BUCKET_NAME", "") or "").strip()
        if not bucket_name:
            return
        from django.core.files.storage import default_storage

        from extractor.gcp import gcs as gcs_helpers

        base = os.path.basename(orig_name) or "upload.bin"
        # The Eventarc receiver validates the untruncated source id
        # "{owner}:{doc_slug}" against a 128-char ceiling and ack-drops the
        # provenance event on overflow, so the slug budget is owner-relative:
        # 128 - owner - colon - dash - hash. A flat 150-char cap overflowed
        # the receiver for long titles even before the hash widening.
        # 16 hex chars (64 bits): blob upload overwrites on collision, so the
        # retired 8-char (32-bit) prefix made same-owner same-title collisions
        # birthday-reachable (~2^16 documents) and would have silently
        # replaced the first document's provenance lineage.
        slug_budget = max(8, 128 - len(actor_id) - 2 - 16)
        slug_core = slugify(title)[:slug_budget] or "document"
        doc_slug = f"{slug_core}-{file_hash[:16]}"
        object_name = f"raw/ephemeral/{actor_id}/{doc_slug}/{base}"
        client = gcs_helpers.get_storage_client()
        blob = client.bucket(bucket_name).blob(object_name)
        # google-cloud-storage upload_from_file has no metadata kwarg — object
        # metadata must be set on the blob before the upload or the call raises
        # TypeError, which the best-effort guard would swallow into a silently
        # dead provenance leg.
        blob.metadata = {"title": title, "sha256": file_hash}
        with default_storage.open(saved_path, "rb") as src:
            blob.upload_from_file(src, rewind=True)
        logger.info("[Upload] Provenance raw object written to gs://%s/%s", bucket_name, object_name)
    except Exception as prov_exc:
        logger.warning(
            "[Upload] Provenance raw write failed for %s (upload itself unaffected): %s", orig_name, prov_exc
        )


def _resolve_dedupe_race_loss(
    request, saved_path: str, orig_name: str, file_hash: str, actor_id: str, own_uuid: str = "", uploaded_file=None
) -> dict[str, str]:
    """Resolve a lost same-bytes upload race (P2-6) through dedupe semantics.

    A concurrent same-owner upload committed between our hash pre-check and
    the insert, and the unique dedupe index rejected our row. The winner's
    row is committed and visible, so resolve exactly as the pre-check would
    have instead of reporting a spurious failure. Collision implies a
    non-empty owner key — ownerless rows key on doc_uuid and can never
    collide — so the tenant-scoped re-fetch is always in-scope here.
    """
    from django.core.files.storage import default_storage

    winner = _find_existing_doc_by_hash(file_hash, actor_id)
    if winner is not None and own_uuid and str(view_common.doc_field(winner, "doc_uuid") or "") == own_uuid:
        # The collision winner is this request's own row — an ambiguous-commit
        # replay rather than a concurrent upload. The blob backs that committed
        # row, so it must NOT be deleted, and no task was ever enqueued for it,
        # so the upload contract is fulfilled by dispatching here.
        logger.warning(
            "[Upload] Dedupe collision resolved to own committed row %s; dispatching without re-insert", own_uuid
        )
        import extractor.tasks.cloud_tasks as cloud_tasks

        cloud_tasks.enqueue_document_task(PROCESS_DOCUMENT_TASK, offline_doc=winner, surreal_uuid=own_uuid)
        return {"status": "success", "name": orig_name}
    try:
        default_storage.delete(saved_path)
    except Exception as cleanup_exc:
        logger.warning("[Upload] Failed to clean up race-loser file %s: %s", saved_path, cleanup_exc)
    if winner is not None:
        resolution = _resolve_existing_doc_match(
            request, winner, orig_name, file_hash, actor_id, uploaded_file=uploaded_file
        )
        if resolution is not None:
            return resolution
    # Winner vanished or changed shape inside the microsecond window (e.g.
    # concurrently deleted) — the index no longer blocks, so a fresh attempt
    # succeeds; report an honest retryable conflict.
    logger.info("[Upload] Race-loser resolution incomplete for hash %s; reporting retryable conflict", file_hash)
    return {
        "status": "error",
        "name": orig_name,
        "error": f"File '{orig_name}' changed state during upload; please try again.",
    }


def _create_fresh_uploaded_doc(request, uploaded_file, file_hash: str) -> dict[str, str]:

    from django.core.files.storage import default_storage

    import extractor.tasks.cloud_tasks as cloud_tasks

    orig_name = uploaded_file.name
    ip = get_client_ip(request)
    title_guess = _upload_title_from_filename(orig_name)
    ext_guess = os.path.splitext(orig_name)[1].replace(".", "").upper() or "PDF"
    if ext_guess in {ext.lstrip(".").upper() for ext in VIDEO_FILE_EXTENSIONS}:
        ext_guess = "VIDEO"

    file_id = str(uuid.uuid4())
    ext = os.path.splitext(orig_name)[1].lower()
    filename = f"uploads/{timezone.now().strftime('%Y/%m/%d')}/{file_id}{ext}"
    saved_path = default_storage.save(filename, uploaded_file)

    new_uuid = str(uuid.uuid4())
    data: DocumentWritePayload = {
        "doc_uuid": new_uuid,
        "file": saved_path,
        "original_filename": orig_name,
        "file_hash": file_hash,
        "status": DocumentStatus.PENDING,
        "uploaded_by_id": view_common.get_request_actor_id(request),
        "title": title_guess,
        "document_type": ext_guess,
        "retry_count": 0,
        "created_at": view_common.format_datetime(timezone.now()),
        "updated_at": view_common.format_datetime(timezone.now()),
    }
    doc_created = False
    try:
        doc = surreal_db.create_document(data)
        doc_created = True

        view_common.record_view_audit(
            request,
            AuditAction.UPLOAD,
            f"File '{orig_name}' uploaded successfully (size: {uploaded_file.size} bytes).",
            document=doc,
            ip=ip,
        )

        cloud_tasks.enqueue_document_task(PROCESS_DOCUMENT_TASK, offline_doc=doc, surreal_uuid=new_uuid)

        # Best-effort provenance dual-write: failure is logged inside the
        # helper and never affects the upload outcome.
        _write_provenance_raw_object(saved_path, orig_name, title_guess, file_hash, str(data["uploaded_by_id"]))
    except Exception as exc:
        if not doc_created and "idx_documents_dedupe" in str(exc):
            return _resolve_dedupe_race_loss(
                request,
                saved_path,
                orig_name,
                file_hash,
                str(data["uploaded_by_id"]),
                own_uuid=new_uuid,
                uploaded_file=uploaded_file,
            )
        if doc_created:
            # Remove the Surreal record too — otherwise the reaper picks up a
            # PENDING doc whose backing file was just deleted and burns a
            # retry cycle failing on a missing blob.
            try:
                surreal_db.delete_document(new_uuid)
            except Exception as del_exc:
                logger.warning("[Upload] Failed to delete orphaned document %s: %s", new_uuid, del_exc)
        try:
            default_storage.delete(saved_path)
        except Exception as cleanup_exc:
            logger.warning("[Upload] Failed to clean up orphaned file %s: %s", saved_path, cleanup_exc)
        raise
    return {"status": "success", "name": orig_name}


def _resolve_existing_doc_match(
    request, existing_doc, orig_name: str, file_hash: str, actor_id: str, uploaded_file=None
) -> dict[str, str] | None:
    status = view_common.doc_field(existing_doc, "status")
    uploaded_by_id = view_common.doc_owner_id(existing_doc)
    if status == DocumentStatus.COMPLETED:
        if uploaded_by_id == actor_id:
            logger.info(
                "[Deduplication] User already has completed document with hash %s. Reusing without copy.",
                file_hash,
            )
            return {"status": "cached", "name": orig_name}

        # Unreachable via the tenant-scoped hash lookup; never clone or
        # reuse another owner's document — fall through to a fresh upload.
    elif status in IN_FLIGHT_STATUSES:
        return {
            "status": "error",
            "name": orig_name,
            "error": f"File '{orig_name}' is already being processed by the background worker.",
        }
    elif status == DocumentStatus.FAILED:
        return _retry_failed_doc(request, existing_doc, orig_name, uploaded_file=uploaded_file)
    return None


def _process_single_upload_file(request, uploaded_file, processed_hashes: set[str]) -> dict[str, str]:
    orig_name = uploaded_file.name
    validation_error = _validate_upload_file(orig_name, uploaded_file.size)
    if validation_error:
        return validation_error

    uploaded_file.seek(0)
    header = uploaded_file.read(32)
    uploaded_file.seek(0)
    ext_sniff = os.path.splitext(orig_name)[1].lower().replace(".", "")
    if not _sniff_magic_bytes(ext_sniff, header):
        return {
            "status": "error",
            "name": orig_name,
            "error": f"File '{orig_name}' does not match its declared format — the file may be corrupted or misnamed.",
        }

    file_hash = calculate_file_sha256(uploaded_file)
    if file_hash in processed_hashes:
        return {
            "status": "error",
            "name": orig_name,
            "error": f"File '{orig_name}' is a duplicate of another file in this batch.",
        }

    processed_hashes.add(file_hash)
    actor_id = view_common.get_request_actor_id(request)
    existing_doc = _find_existing_doc_by_hash(file_hash, actor_id)

    try:
        if existing_doc:
            res = _resolve_existing_doc_match(
                request, existing_doc, orig_name, file_hash, actor_id, uploaded_file=uploaded_file
            )
            if res is not None:
                return res

        return _create_fresh_uploaded_doc(request, uploaded_file, file_hash)
    except Exception as exc:
        # Storage/Surreal/Cloud Tasks exceptions can contain internal hostnames,
        # object paths, or deployment details. Log them server-side but do not
        # reflect them to the uploader.
        logger.exception("[Upload] Failed to process '%s': %s", logsafe(orig_name), exc)
        return {
            "status": "error",
            "name": orig_name,
            "error": f"File '{orig_name}' could not be processed. Please try again later.",
        }


def _upload_budget_denial_redirect(request):
    """Redirect to dashboard when the budget gate denies the upload — honest
    outage vs cap copy through the atomic verdict (BILLING-F3). Extracted:
    the post() handler sits at the complexity ceiling."""
    _budget = view_common.budget_gate_verdict(request.user)
    if not _budget:
        return None
    messages.error(
        request,
        view_common.ERR_BUDGET_UNREADABLE
        if _budget.unreadable
        else "Monthly AI budget has been reached. New document processing is paused until the budget resets "
        "or an administrator increases the budget cap.",
    )
    return redirect("dashboard")


class UploadView(LoginRequiredMixin, View):
    """
    Handles secure drag-and-drop document uploads with automatic SHA-256
    content de-duplication to guarantee zero wasted storage on identical uploads.
    Supports multi-file batch uploads.
    """

    def post(self, request: HttpRequest) -> HttpResponse:
        uploaded_files = request.FILES.getlist("file")
        if not uploaded_files:
            messages.error(request, "No file uploaded.")
            return redirect("dashboard")
        if len(uploaded_files) > MAX_UPLOAD_BATCH_SIZE:
            messages.error(request, f"Too many files in one batch (max {MAX_UPLOAD_BATCH_SIZE}).")
            return redirect("dashboard")
        aggregate_bytes = sum(int(getattr(f, "size", 0) or 0) for f in uploaded_files)
        if aggregate_bytes > MAX_UPLOAD_BATCH_BYTES:
            messages.error(
                request,
                f"Total upload size ({aggregate_bytes // 2**20}MB) exceeds the "
                f"{MAX_UPLOAD_BATCH_BYTES // 2**20}MB batch limit. Upload in smaller batches.",
            )
            return redirect("dashboard")

        # Budget pre-check: block new LLM processing when monthly budget is exhausted
        budget_redirect = _upload_budget_denial_redirect(request)
        if budget_redirect is not None:
            return budget_redirect

        # Round-18 UPLOAD-F1: an authenticated production session missing
        # supabase_user_id resolves actor "" — writes then land ownerless
        # (dedupe_key falls back to doc_uuid, so the unique index can never
        # collide: re-uploads silently duplicate spend), the broken session
        # reads every ownerless row regardless of origin tenant, and the
        # upload rate-limit key is shared across all such sessions. Fail
        # closed with honest copy rather than writing unowned rows.
        actor_id = view_common.get_request_actor_id(request)
        if not actor_id:
            logger.warning("[Upload] Rejecting upload: unresolved actor identity for user pk=%s.", request.user.pk)
            messages.error(
                request,
                "Your session is missing its account identity. Please sign out and sign in again before uploading.",
            )
            return redirect("dashboard")
        rl_key = f"upload:{actor_id}"
        if not view_common.consume_distributed_rate_limit_slot(
            surreal_key=rl_key, cache_key=rl_key, max_requests=10, window_seconds=60
        ):
            messages.error(request, view_common.ERR_RATE_LIMIT)
            return redirect("dashboard")

        successful_uploads = []
        cached_uploads = []
        errors = []
        processed_hashes: set[str] = set()

        for uploaded_file in uploaded_files:
            res = _process_single_upload_file(request, uploaded_file, processed_hashes)
            if res["status"] == "success":
                successful_uploads.append(res["name"])
            elif res["status"] == "cached":
                cached_uploads.append(res["name"])
            else:
                errors.append(res["error"])

        if successful_uploads:
            messages.success(request, f"Successfully uploaded and queued: {', '.join(successful_uploads)}.")
        if cached_uploads:
            messages.success(
                request, f"Instantly cached from deduplication ($0 USD cost saved): {', '.join(cached_uploads)}."
            )
        if errors:
            messages.error(request, f"Some uploads failed: {'; '.join(errors)}")

        return redirect("dashboard")
