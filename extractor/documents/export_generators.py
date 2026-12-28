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

"""Document export bundle generators (JSONL, SQLite, ZIP, CSV).

Error contract: raises ``ValueError`` for export contract violations
(oversized payloads, empty selections, limit breaches); returns ``None``
only for absent optional per-document fields.
"""

from __future__ import annotations

import codecs
import csv
import io
import json
import logging
import os
import sqlite3
import tempfile
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from html import escape
from io import BytesIO
from typing import TYPE_CHECKING, Any, NamedTuple, TypedDict, cast

from django.utils.dateparse import parse_datetime
from django.utils.text import slugify

from extractor.document_record import ChunkRecord
from extractor.documents.document_projection import doc_field_str, extract_clean_doc_uuid
from extractor.documents.file_markup import build_yaml_frontmatter
from extractor.request_utils import is_staff_or_admin
from extractor.surreal.surreal_offline_store import is_offline

if TYPE_CHECKING:
    from extractor.documents.document_projection import DocumentView
    from extractor.models import SourceDocument

logger = logging.getLogger(__name__)

NO_COMPLETED_DOCS_MSG = "No completed documents selected for export bundle."
NO_TRAINING_PAIRS_MSG = (
    "The selected documents produced no training pairs — their extracted content is empty or unusable."
)
EXPORT_SHARED_ONLY_MSG = (
    "Only your own uploads can be exported — the completed documents in "
    "this selection are shared documents owned by other users."
)
EXPORT_MAX_DOCUMENTS_LIMIT = 1000
EXPORT_MAX_LIMIT_MSG = f"Export batch exceeds maximum document limit of {EXPORT_MAX_DOCUMENTS_LIMIT} items."
# Cumulative uncompressed source-content budget. The document-count cap alone
# does not bound memory: the ZIP path stores each document ~4x (documents/,
# Language/, Author/, master_content) and the SQLite path holds every chunk plus
# its FTS index in RAM. 64 MiB of source text keeps worst-case amplification
# well under the 1Gi web-service memory floor.
EXPORT_MAX_TOTAL_CONTENT_BYTES = 64 * 1024 * 1024
EXPORT_TOO_LARGE_MSG = "Export exceeds the maximum total content size; select fewer documents."
# Fetch batch size for export document resolution. The byte budget is enforced
# incrementally across batches so an over-budget selection is rejected after
# materializing at most one batch past the limit rather than the entire corpus
# — the unbounded SELECT * was the memory hazard, not the zip assembly.
_EXPORT_FETCH_BATCH_SIZE = 10


class ExportByteBudget(TypedDict):
    """Mutable accumulator tracking uncompressed source bytes across an export."""

    used: int


def _safe_int(val: Any, default: int = 0) -> int:
    """Coerce a schema-less SurrealDB numeric field without failing the export."""
    try:
        return int(val)
    except TypeError, ValueError:
        return default


def _safe_float(val: Any, default: float = 0.0) -> float:
    try:
        return float(val)
    except TypeError, ValueError:
        return default


def _doc_page_count(doc: SourceDocument | DocumentView) -> int:
    """Return the stored page count; 0 is legitimate for non-paginated sources."""
    return _safe_int(getattr(doc, "page_count", None), 0)


@dataclass
class ZipExportContext:
    seen_lang_paths: set[str]
    seen_author_paths: set[str]
    manifest: dict[str, Any]
    master_content: list[str]
    zip_file: zipfile.ZipFile
    seen_doc_paths: set[str] = field(default_factory=set)
    include_taxonomic_views: bool = True


def _unique_member_path(directory: str, base_slug: str, seen: set[str]) -> str:
    """Return a collision-free ``{directory}/{base_slug}.md`` member path.

    The chosen path is recorded in ``seen`` so subsequent calls deduplicate.
    """
    path = f"{directory}/{base_slug}.md"
    counter = 1
    while path in seen:
        counter += 1
        path = f"{directory}/{base_slug}_{counter}.md"
    seen.add(path)
    return path


def _write_taxonomic_views(
    base_slug: str, clean_lang: str, clean_author: str, full_content: str, ctx: ZipExportContext
) -> None:
    """Write duplicate organized views by language and author."""
    lang_path = _unique_member_path(f"Language/{clean_lang}", base_slug, ctx.seen_lang_paths)
    author_path = _unique_member_path(f"Author/{clean_author}", base_slug, ctx.seen_author_paths)

    ctx.zip_file.writestr(lang_path, full_content)
    ctx.zip_file.writestr(author_path, full_content)


def _append_master_source_block(
    idx: int, doc: SourceDocument | DocumentView, doc_type: str, doc_markdown: str, ctx: ZipExportContext
) -> None:
    """Append a structured markdown source section to the master document."""

    # Stored doc fields are user-controlled; collapse whitespace so a title or
    # author containing newlines cannot inject extra Markdown structure into
    # the master archival document (AUD-424).
    flat_title = " ".join(str(doc.title or "").split())
    flat_author = " ".join(str(doc.author or "").split())
    flat_lang = " ".join(str(doc.language or "").split())
    flat_type = " ".join(str(doc_type or "").split())
    flat_hash = " ".join(str(doc.file_hash or "").split())

    def _flat_doc_field(attr: str) -> str:
        return " ".join(doc_field_str(doc, attr).split())

    flat_publisher = _flat_doc_field("publisher")
    flat_year = _flat_doc_field("publication_year")
    flat_doi = _flat_doc_field("doi")
    flat_license = _flat_doc_field("license_type")

    ctx.master_content.append(
        f"<!-- SOURCE_START_{idx + 1}: {escape(flat_title).replace('--', '__')} by "
        f"{escape(flat_author).replace('--', '__')} ({escape(flat_lang).replace('--', '__')}) "
        f"[Type: {escape(flat_type).replace('--', '__')}, Hash: {escape(flat_hash).replace('--', '__')}] -->"
    )
    ctx.master_content.append(f"\n# SOURCE: {flat_title}\n")
    ctx.master_content.append(f"**Author:** {flat_author}  ")
    ctx.master_content.append(f"**Language:** {flat_lang}  ")
    ctx.master_content.append(f"**Document Type:** {flat_type}  ")
    if flat_publisher:
        ctx.master_content.append(f"**Publisher:** {flat_publisher}  ")
    if flat_year:
        ctx.master_content.append(f"**Publication Year:** {flat_year}  ")
    if flat_doi:
        ctx.master_content.append(f"**DOI:** {flat_doi}  ")
    if flat_license:
        ctx.master_content.append(f"**License:** {flat_license}  ")
    ctx.master_content.append("\n")
    ctx.master_content.append(doc_markdown)
    ctx.master_content.append(f"\n<!-- SOURCE_END_{idx + 1} -->\n\n---\n")


def _process_zip_doc(idx: int, doc: SourceDocument | DocumentView, ctx: ZipExportContext) -> None:
    clean_lang = slugify(doc.language or "unknown", allow_unicode=True) or "unknown"
    clean_author = slugify(doc.author or "unknown", allow_unicode=True) or "unknown"
    doc_type = doc.document_type or "PDF"

    # Formal standardized batch filename: [3-DIGIT_INDEX]_[TITLE_SLUG].md
    index_prefix = f"{idx + 1:03d}"
    raw_title = doc.title or doc.original_filename or f"document_{doc.id}"
    doc_title_slug = slugify(raw_title, allow_unicode=True) or f"document_{doc.id}"
    base_slug = f"{index_prefix}_{doc_title_slug}"

    doc_markdown = doc.refined_markdown or doc.raw_markdown or "*Empty Document Content*"
    frontmatter = build_yaml_frontmatter(doc)
    full_content = frontmatter + doc_markdown

    # Primary single-copy standardized document output with collision deduplication
    doc_path = _unique_member_path("documents", base_slug, ctx.seen_doc_paths)
    ctx.zip_file.writestr(doc_path, full_content)

    if ctx.include_taxonomic_views:
        _write_taxonomic_views(base_slug, clean_lang, clean_author, full_content, ctx)

    ctx.manifest["documents"].append(
        {
            "id": doc.id,
            "filename": doc.original_filename,
            "title": doc.title,
            "author": doc.author,
            "language": doc.language,
            "type": doc_type,
            "publisher": doc_field_str(doc, "publisher"),
            "publication_year": doc_field_str(doc, "publication_year"),
            "doi": doc_field_str(doc, "doi"),
            "license_type": doc_field_str(doc, "license_type"),
            "page_count": _doc_page_count(doc),
            "cost_usd": _doc_export_cost_usd(doc),
            "hash": doc.file_hash,
            "export_path": doc_path,
        }
    )

    _append_master_source_block(idx, doc, doc_type, doc_markdown, ctx)


def _get_offline_docs(document_ids, user):

    from django.db.models import Q

    from extractor.documents.document_projection import split_document_ids
    from extractor.models import DocumentStatus, SourceDocument

    # Invalid UUID strings are dropped by the splitter — one bad id must not
    # raise ValidationError for the whole uuid__in IN clause.
    uuid_strs, int_ids, _unparsed = split_document_ids(document_ids)

    docs = SourceDocument.objects.filter(Q(id__in=int_ids) | Q(uuid__in=uuid_strs), status=DocumentStatus.COMPLETED)
    if user and not is_staff_or_admin(user):
        owned = docs.filter(uploaded_by=user)
        if not owned.exists() and docs.exists():
            # The selection resolves to completed rows, just none the user
            # owns: reporting "no completed documents" here misattributes an
            # ownership exclusion to a status absence.
            raise ValueError(EXPORT_SHARED_ONLY_MSG)
        docs = owned
    return list(docs)


# Sentinel distinguishing ownership exclusions from status exclusions in the
# surreal export fetch: a shared (public) document the user does not own is a
# visible library row, so silently dropping it and reporting "no completed
# documents" misattributes the exclusion cause.
_EXPORT_EXCLUDED_UNOWNED = object()


def _surreal_doc_to_export(raw_doc, user, actor_id: str | None, users_map):
    from extractor.documents.document_projection import is_document_owner_or_staff, wrap_surreal_doc
    from extractor.models import DocumentStatus

    if not raw_doc or raw_doc.get("status") != DocumentStatus.COMPLETED:
        return None

    # Non-staff users can only export documents they own. Production matches
    # only the durable Supabase actor id; the local Django pk is an explicit
    # offline compatibility fallback. Unowned docs are excluded.
    if user and not is_document_owner_or_staff(user, actor_id, raw_doc, offline=is_offline()):
        return _EXPORT_EXCLUDED_UNOWNED

    return wrap_surreal_doc(raw_doc, users_map)


def _accumulate_export_doc(doc, docs_list: list, seen_uuids: set[str], total_bytes: int) -> int:
    """Dedup and budget-charge one exportable row; returns the byte total.

    Selection ids are not unique — the POST handler preserves repeats. The
    pre-batching single IN query returned each row once; across batches the
    same document can surface once per batch, so dedup canonically before
    charging bytes or appending (CSV would repeat rows and the SQLite export
    violates its doc_uuid uniqueness).
    """
    if doc is None:
        return total_bytes
    doc_uuid = _doc_export_uuid(doc)
    if doc_uuid in seen_uuids:
        return total_bytes
    seen_uuids.add(doc_uuid)
    total_bytes += _doc_export_content_bytes(doc)
    if total_bytes > EXPORT_MAX_TOTAL_CONTENT_BYTES:
        # Reject before fetching the remaining batches: an over-budget
        # selection peaks at roughly one batch past the budget instead of
        # materializing the entire corpus into web-service memory.
        raise ValueError(EXPORT_TOO_LARGE_MSG)
    docs_list.append(doc)
    return total_bytes


def _get_surreal_docs(document_ids, user, actor_id: str | None = None):
    from extractor import surreal_db
    from extractor.documents.document_projection import build_users_map

    docs_list: list = []
    total_bytes = 0
    excluded_unowned = 0
    seen_uuids: set[str] = set()
    for batch_start in range(0, len(document_ids), _EXPORT_FETCH_BATCH_SIZE):
        batch = document_ids[batch_start : batch_start + _EXPORT_FETCH_BATCH_SIZE]
        raw_docs = surreal_db.get_documents(batch)
        user_ids = {d.get("uploaded_by_id") for d in raw_docs if d and d.get("uploaded_by_id")}
        users_map = build_users_map(user_ids, fallback_user=user)

        for raw_doc in raw_docs:
            doc = _surreal_doc_to_export(raw_doc, user, actor_id, users_map)
            if doc is _EXPORT_EXCLUDED_UNOWNED:
                excluded_unowned += 1
                continue
            total_bytes = _accumulate_export_doc(doc, docs_list, seen_uuids, total_bytes)
    if not docs_list and excluded_unowned:
        # Every completed row in the selection was dropped by the ownership
        # boundary: surface that cause honestly instead of the status-shaped
        # "no completed documents" error.
        raise ValueError(EXPORT_SHARED_ONLY_MSG)
    return docs_list


def _get_export_docs(document_ids, user, actor_id: str | None = None):
    """Backend-neutral document fetch for export pipelines (offline ORM vs SurrealDB)."""
    if is_offline():
        return _get_offline_docs(document_ids, user)
    return _get_surreal_docs(document_ids, user, actor_id=actor_id)


EXPORT_TORN_MSG = "A document changed while the export was being built. Please retry the export."


def _normalized_export_stamp(value) -> str:
    """Canonicalize a mutation-stamp value for equality comparison.

    Both sides of the coherence probe derive from the same stored instant
    over the same wire path, but one arrives as the DocumentView's parsed
    datetime and the other as the raw probe value (ISO string or client
    datetime depending on deserialization). Normalizing through one
    deterministic path makes equality a pure same-instant test.
    """
    if value in (None, ""):
        return ""
    if isinstance(value, datetime):
        return value.isoformat()
    parsed = parse_datetime(str(value))
    return parsed.isoformat() if parsed is not None else str(value)


def _verify_export_coherence(export_docs: list) -> None:
    """Fail loudly if any exported document mutated or vanished mid-export.

    Round-15 EXPORT-F1: the row fetch and the per-document chunk fetch are
    separate reads with no version pinning — a re-embed (recreate_chunks
    delete+insert), refined-markdown edit, or deletion landing between them
    paired revision-N metadata with revision-N+1 chunks, or emitted a
    deleted document as a zero-chunk archive row, all silently. Generation
    materializes the artifact fully before this probe runs, so a bulk
    re-read of the mutation stamp compared against the prefetched rows
    detects every tear with no residual window: any mutation anywhere in
    the generation interval lands before the probe. Loud failure beats a
    torn artifact — the race is rare, the retry is cheap, and shipping
    mixed-revision training data is forever.
    """
    if is_offline() or not export_docs:
        return
    from extractor import surreal_db

    probe_rows = surreal_db.get_documents([_doc_export_uuid(d) for d in export_docs])
    probe_stamps = {}
    for row in probe_rows:
        if not row:
            continue
        row_uuid = str(row.get("doc_uuid") or row.get("id") or "")
        if row_uuid:
            probe_stamps[row_uuid] = _normalized_export_stamp(row.get("updated_at"))
    for doc in export_docs:
        doc_uuid = _doc_export_uuid(doc)
        prefetched_stamp = _normalized_export_stamp(getattr(doc, "updated_at", None))
        # Mismatch direction is always conservative: same stored instant
        # parses identically through one normalization path on both sides,
        # so any inequality is a real mutation (or a deletion, caught by
        # absence) — never a false tear from format drift.
        if doc_uuid not in probe_stamps or probe_stamps[doc_uuid] != prefetched_stamp:
            raise ValueError(EXPORT_TORN_MSG)


def _doc_export_markdown(doc: SourceDocument | DocumentView) -> str:
    """Markdown used for export content: refined output preferred over raw."""
    return getattr(doc, "refined_markdown", None) or getattr(doc, "raw_markdown", None) or ""


def _doc_export_content_bytes(doc: SourceDocument | DocumentView) -> int:
    content = _doc_export_markdown(doc)
    return len(str(content).encode("utf-8"))


def _doc_export_uuid(doc: SourceDocument | DocumentView) -> str:
    """Document uuid across ORM/record/view shapes via the canonical extractor."""
    return extract_clean_doc_uuid(doc)


def _doc_export_cost_usd(doc: SourceDocument | DocumentView) -> float:
    return _safe_float(getattr(doc, "cost_usd", 0.0) or 0.0)


def _enforce_export_doc_budget(docs_list: list[SourceDocument | DocumentView]) -> None:
    total = sum(_doc_export_content_bytes(d) for d in docs_list)
    if total > EXPORT_MAX_TOTAL_CONTENT_BYTES:
        raise ValueError(EXPORT_TOO_LARGE_MSG)


def generate_curated_zip_bundle(
    document_ids: list[int] | list[str],
    *,
    user: Any = None,
    actor_id: str | None = None,
    prefetched_docs: list | None = None,
    include_taxonomic_views: bool = True,
) -> bytes:
    """
    Aggregates selected documents into an organized directory structure.
    Saves unique copies under documents/ and optionally by Language/ and Author/.
    Prepends YAML frontmatter to each exported markdown file.
    Enforces user boundaries if `user` is provided and is not a staff/superuser.
    """

    # The export view fetches the authorized set exactly once and threads it
    # here: auditing the count from the same rows that produced the bytes
    # closes the count/content TOCTOU and halves the fetch volume.
    docs_list = (
        prefetched_docs if prefetched_docs is not None else _get_export_docs(document_ids, user, actor_id=actor_id)
    )

    if not docs_list:
        raise ValueError(NO_COMPLETED_DOCS_MSG)

    if len(docs_list) > EXPORT_MAX_DOCUMENTS_LIMIT:
        raise ValueError(EXPORT_MAX_LIMIT_MSG)

    _enforce_export_doc_budget(docs_list)

    zip_buffer = BytesIO()

    manifest: dict[str, Any] = {
        "exported_at": datetime.now(UTC).isoformat(),
        "document_count": len(docs_list),
        "total_cost_usd": float(sum(_doc_export_cost_usd(d) for d in docs_list)),
        "total_pages": sum(_doc_page_count(d) for d in docs_list),
        "documents": [],
    }

    master_content = [
        "# Master Digital Archival Source Book\n",
        "This master document contains all aggregated document knowledge in a single high-density layout. "
        "It uses strict structural indicators to help archival systems easily parse each separate source content boundaries.\n\n",
    ]

    seen_lang_paths: set[str] = set()
    seen_author_paths: set[str] = set()
    seen_doc_paths: set[str] = set()

    with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zip_file:
        ctx = ZipExportContext(
            seen_lang_paths=seen_lang_paths,
            seen_author_paths=seen_author_paths,
            seen_doc_paths=seen_doc_paths,
            manifest=manifest,
            master_content=master_content,
            zip_file=zip_file,
            include_taxonomic_views=include_taxonomic_views,
        )
        for idx, doc in enumerate(docs_list):
            _process_zip_doc(idx, doc, ctx)

        zip_file.writestr("master_archival_source.md", "\n".join(master_content))
        zip_file.writestr("manifest.json", json.dumps(manifest, indent=2))

    zip_buffer.seek(0)
    return zip_buffer.getvalue()


class _SftDocInfo(NamedTuple):
    """Document metadata carried into each SFT training pair."""

    doc_uuid: str
    title: str
    author: str
    language: str
    publisher: str
    publication_year: str
    doi: str
    license_type: str


class SftMessage(TypedDict):
    """One chat message inside an SFT training pair."""

    role: str
    content: str


class SftPairMetadata(TypedDict):
    """Provenance metadata attached to each SFT training pair."""

    doc_uuid: str
    title: str
    author: str
    language: str
    publisher: str
    publication_year: str
    doi: str
    license_type: str
    page_number: int
    chapter_title: str
    anchor_id: str


class SftTrainingPair(TypedDict):
    """Instruction fine-tuning pair consumed by the JSONL exporter and preview API."""

    prompt: str
    completion: str
    messages: list[SftMessage]
    metadata: SftPairMetadata


_SFT_MIN_ECHO_CHUNK_CHARS = 40


def _is_degenerate_sft_echo(chunk_content: str, doc_info: _SftDocInfo) -> bool:
    """Return True when a pair's completion is a bare echo with no signal.

    The templated completion restates the chunk verbatim, so chunks that are
    boilerplate-sized or identical to the document title produce completions
    that only teach the model to parrot the prompt (SFT-COMPLETION-ECHO-01).
    """
    normalized = " ".join(chunk_content.split()).lower()
    if len(normalized) < _SFT_MIN_ECHO_CHUNK_CHARS:
        return True
    return normalized == " ".join(doc_info.title.split()).lower()


def _build_sft_pair(doc_info: _SftDocInfo, chunk_item: ChunkRecord) -> SftTrainingPair | None:
    doc_uuid, title, author, language, publisher, publication_year, doi, license_type = doc_info
    chunk_content = str(chunk_item.get("content") or "")
    if not chunk_content.strip() or _is_degenerate_sft_echo(chunk_content, doc_info):
        return None
    page = chunk_item.get("page_number") or 1
    chapter = chunk_item.get("chapter_title") or ""
    anchor = chunk_item.get("anchor_id") or f"page-{page}"

    # Stored doc fields are user-controlled: collapse whitespace so a title or
    # author containing newlines cannot break the prompt template's line
    # structure or inject extra instructions into the training pair (same
    # class as AUD-424 in the master archival document).
    flat_title = " ".join(str(title).split())
    flat_author = " ".join(str(author).split())
    # chapter_title is likewise document-derived: the same whitespace collapse
    # must apply or a heading containing newlines re-opens the exact template
    # injection the title/author flattening closes.
    flat_chapter = " ".join(str(chapter).split())

    user_prompt = (
        f"Context from '{flat_title}' by {flat_author} (Page {page}"
        + (f", {flat_chapter}" if flat_chapter else "")
        + f"):\n\n{chunk_content}\n\n"
        "Question: Explain the key context, teachings, and significance of this excerpt."
    )
    assistant_response = f"Based on '{flat_title}', the text conveys:\n\n{chunk_content}"

    return {
        "prompt": user_prompt,
        "completion": assistant_response,
        "messages": [
            {
                "role": "system",
                "content": "You are a knowledgeable archival research assistant specializing in historical, literary, and classical religious documents.",
            },
            {"role": "user", "content": user_prompt},
            {"role": "assistant", "content": assistant_response},
        ],
        "metadata": {
            "doc_uuid": doc_uuid,
            "title": title,
            "author": author,
            "language": language,
            "publisher": publisher,
            "publication_year": publication_year,
            "doi": doi,
            "license_type": license_type,
            "page_number": page,
            "chapter_title": chapter,
            "anchor_id": anchor,
        },
    }


def _offline_doc_chunks(doc: SourceDocument | DocumentView) -> list[ChunkRecord]:
    """Re-chunk an offline document's markdown into export payloads (unbounded)."""
    from extractor.documents.document_chunking import build_chunk_payload, chunk_document_semantically

    content = _doc_export_markdown(doc)
    raw_chunks = chunk_document_semantically(content)
    lang = str(getattr(doc, "language", None) or "en")
    return [build_chunk_payload(idx, raw_text, None, lang) for idx, raw_text in enumerate(raw_chunks)]


def _get_doc_chunks(
    doc: SourceDocument | DocumentView, doc_uuid: str, limit: int, read_cap: int | None = None
) -> list[ChunkRecord]:
    """Return SFT chunks; retrieval errors propagate so exports fail loudly.

    Uses the atomic full-document read rather than the 500-row-clamped
    paginated getter: routing through get_document_chunks silently dropped
    every chunk past 500, shipping incomplete training data as a successful
    export. The pair budget remains an explicit caller-side cap.

    ``read_cap`` is the explicit sampling exception (round-18 EXPORT-F5): the
    dataset preview builds a handful of pairs yet the full-document read made
    its cost scale with document size — a 2,000-chunk book read every chunk to
    render 25 preview pairs. Sampling callers pass a cap and get the bounded
    paginated read, which is correct there because a preview is a sample by
    contract; export callers must never pass one.
    """
    from extractor import surreal_db

    if is_offline():
        return _offline_doc_chunks(doc)[:limit]

    if read_cap is not None:
        return list(surreal_db.get_document_chunks(doc_uuid, limit=read_cap))

    return list(surreal_db.get_document_all_chunks(doc_uuid))


def _iter_all_doc_chunks(doc: SourceDocument | DocumentView, doc_uuid: str) -> Iterator[ChunkRecord]:
    """Yield every stored chunk for a document from a single consistent read.

    Unlike _get_doc_chunks this propagates retrieval errors and applies no
    500-row cap: a truncated export bundle must fail loudly rather than ship
    incomplete chunk data, and one atomic SELECT cannot straddle a concurrent
    recreate_chunks delete+insert cycle the way paginated reads can.
    """
    from extractor import surreal_db

    if is_offline():
        yield from _offline_doc_chunks(doc)
        return

    yield from surreal_db.get_document_all_chunks(doc_uuid)


def _collect_pairs_for_document(
    doc, limit: int, current_count: int, read_cap: int | None = None
) -> list[SftTrainingPair]:
    """Retrieve chunks and build SFT pairs for a single document."""
    doc_uuid = _doc_export_uuid(doc)
    doc_info = _SftDocInfo(
        doc_uuid=doc_uuid,
        title=getattr(doc, "title", None) or "Document",
        author=getattr(doc, "author", None) or "Author",
        language=getattr(doc, "language", None) or "en",
        publisher=doc_field_str(doc, "publisher"),
        publication_year=doc_field_str(doc, "publication_year"),
        doi=doc_field_str(doc, "doi"),
        license_type=doc_field_str(doc, "license_type"),
    )
    doc_pairs: list[SftTrainingPair] = []
    chunks = _get_doc_chunks(doc, doc_uuid, limit, read_cap=read_cap)
    # Iterate every fetched chunk, not just the first `limit`: the preview
    # reads a 4x headroom exactly so front-matter chunks too thin to pair
    # (title pages, tables of contents) do not falsely produce the
    # no-training-pairs failure when substantive chunks sit just beyond the
    # first `limit` rows. The fetch itself is bounded by read_cap, so this
    # scan cannot grow unboundedly; the pair count still caps at limit.
    for chunk_item in chunks:
        pair = _build_sft_pair(doc_info, chunk_item)
        if pair:
            doc_pairs.append(pair)
        if current_count + len(doc_pairs) >= limit:
            break
    return doc_pairs


def generate_sft_dataset_pairs(
    document_ids: list[int] | list[str],
    *,
    user: Any = None,
    actor_id: str | None = None,
    prefetched_docs: list | None = None,
    limit: int = 100,
    chunk_read_cap: int | None = None,
) -> list[SftTrainingPair]:
    """
    Generates structured instruction fine-tuning (SFT) prompt-completion and chat message pairs
    from document chunks, respecting tenant isolation boundaries.
    """

    # The export view fetches the authorized set exactly once and threads it
    # here: auditing the count from the same rows that produced the bytes
    # closes the count/content TOCTOU and halves the fetch volume.
    docs_list = (
        prefetched_docs if prefetched_docs is not None else _get_export_docs(document_ids, user, actor_id=actor_id)
    )

    if not docs_list:
        raise ValueError(NO_COMPLETED_DOCS_MSG)

    if len(docs_list) > EXPORT_MAX_DOCUMENTS_LIMIT:
        raise ValueError(EXPORT_MAX_LIMIT_MSG)

    pairs: list[SftTrainingPair] = []
    total_pair_bytes = 0
    for doc in docs_list:
        doc_pairs = _collect_pairs_for_document(doc, limit, len(pairs), read_cap=chunk_read_cap)
        for pair in doc_pairs:
            total_pair_bytes += len(json.dumps(pair, ensure_ascii=False).encode("utf-8"))
            if total_pair_bytes > EXPORT_MAX_TOTAL_CONTENT_BYTES:
                raise ValueError(EXPORT_TOO_LARGE_MSG)
        pairs.extend(doc_pairs)
        if len(pairs) >= limit:
            break

    if not pairs:
        # EXPORT-F1 (round-18): the docs-level guard above passes any COMPLETED
        # row, but a document whose chunks are absent or all unpairable yields
        # zero pairs — and the JSONL bundle then materializes as a one-byte
        # newline artifact downloaded behind a successful-looking export.
        # An empty dataset is never a valid training artifact: fail loudly.
        raise ValueError(NO_TRAINING_PAIRS_MSG)

    return pairs


def generate_sft_jsonl_bundle(
    document_ids: list[int] | list[str],
    *,
    user: Any = None,
    actor_id: str | None = None,
    prefetched_docs: list | None = None,
) -> bytes:
    """Generates standard Hugging Face JSONL formatted SFT dataset as UTF-8 bytes."""
    pairs = generate_sft_dataset_pairs(
        document_ids, user=user, actor_id=actor_id, limit=5000, prefetched_docs=prefetched_docs
    )
    lines: list[str] = []
    total_bytes = 0
    for pair in pairs:
        line = json.dumps(pair, ensure_ascii=False)
        # Enforce the bundle byte budget on the serialized output itself —
        # the pair-level check in generate_sft_dataset_pairs does not account
        # for JSONL newline framing (AUD-366).
        line_bytes = len(line.encode("utf-8")) + 1
        if total_bytes + line_bytes > EXPORT_MAX_TOTAL_CONTENT_BYTES:
            raise ValueError(EXPORT_TOO_LARGE_MSG)
        lines.append(line)
        total_bytes += line_bytes
    return ("\n".join(lines) + "\n").encode("utf-8")


def _init_sqlite_export_schema(cursor: Any) -> None:
    cursor.execute("""
        CREATE TABLE documents (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            doc_uuid TEXT UNIQUE,
            title TEXT,
            original_filename TEXT,
            author TEXT,
            language TEXT,
            publisher TEXT,
            publication_year TEXT,
            doi TEXT,
            license_type TEXT,
            file_hash TEXT,
            page_count INTEGER,
            cost_usd REAL,
            created_at TEXT
        );
    """)
    cursor.execute("""
        CREATE TABLE chunks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            doc_uuid TEXT,
            chunk_index INTEGER,
            page_number INTEGER,
            chapter_title TEXT,
            anchor_id TEXT,
            content TEXT,
            FOREIGN KEY (doc_uuid) REFERENCES documents(doc_uuid)
        );
    """)
    cursor.execute("""
        CREATE VIRTUAL TABLE chunks_fts USING fts5(
            content,
            title,
            author,
            doc_uuid UNINDEXED,
            page_number UNINDEXED,
            anchor_id UNINDEXED,
            tokenize='porter unicode61'
        );
    """)


def _insert_sqlite_document(cursor: Any, doc: SourceDocument | DocumentView) -> str:
    doc_uuid = _doc_export_uuid(doc)
    title = doc_field_str(doc, "title", "Untitled")
    author = doc_field_str(doc, "author", "Unknown")
    created_at_val = doc_field_str(doc, "created_at", datetime.now(UTC).isoformat())

    cursor.execute(
        """
        INSERT INTO documents (
            doc_uuid, title, original_filename, author, language,
            publisher, publication_year, doi, license_type, file_hash,
            page_count, cost_usd, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
        """,
        (
            doc_uuid,
            title,
            doc_field_str(doc, "original_filename"),
            author,
            doc_field_str(doc, "language", "en"),
            doc_field_str(doc, "publisher"),
            doc_field_str(doc, "publication_year"),
            doc_field_str(doc, "doi"),
            doc_field_str(doc, "license_type"),
            doc_field_str(doc, "file_hash"),
            _doc_page_count(doc),
            _doc_export_cost_usd(doc),
            created_at_val,
        ),
    )
    return doc_uuid


def _sqlite_chunk_rows(chunk: Any, doc_uuid: str, title: str, author: str) -> tuple[tuple, tuple] | None:
    content_str = str(chunk.get("content") or "").strip()
    if not content_str:
        return None
    p_num = _safe_int(chunk.get("page_number") or 1, 1)
    anch = str(chunk.get("anchor_id") or f"page-{p_num}")
    c_idx = _safe_int(chunk.get("chunk_index") or 0)
    chunk_row = (doc_uuid, c_idx, p_num, str(chunk.get("chapter_title") or ""), anch, content_str)
    fts_row = (content_str, title, author, doc_uuid, str(p_num), anch)
    return chunk_row, fts_row


def _charge_export_byte_budget(byte_budget: ExportByteBudget, content_str: str) -> None:
    byte_budget["used"] += len(content_str.encode("utf-8"))
    if byte_budget["used"] > EXPORT_MAX_TOTAL_CONTENT_BYTES:
        raise ValueError(EXPORT_TOO_LARGE_MSG)


def _insert_sqlite_chunks(
    cursor: Any, doc: SourceDocument | DocumentView, doc_uuid: str, byte_budget: ExportByteBudget | None = None
) -> None:
    byte_budget = byte_budget if byte_budget is not None else {"used": 0}
    title = str(getattr(doc, "title", None) or "Untitled")
    author = str(getattr(doc, "author", None) or "Unknown")
    # Iterate lazily: materializing every chunk up front would hold the whole
    # document in memory before the byte budget below can fire (AUD-422).
    chunks = _iter_all_doc_chunks(doc, doc_uuid)
    chunk_rows: list[tuple] = []
    fts_rows: list[tuple] = []
    batch_size = 500
    insert_chunks_sql = """
        INSERT INTO chunks (
            doc_uuid, chunk_index, page_number, chapter_title, anchor_id, content
        ) VALUES (?, ?, ?, ?, ?, ?);
    """
    insert_fts_sql = """
        INSERT INTO chunks_fts (
            content, title, author, doc_uuid, page_number, anchor_id
        ) VALUES (?, ?, ?, ?, ?, ?);
    """

    def flush_batch() -> None:
        if not chunk_rows:
            return
        cursor.executemany(insert_chunks_sql, chunk_rows)
        cursor.executemany(insert_fts_sql, fts_rows)
        chunk_rows.clear()
        fts_rows.clear()

    for chunk in chunks:
        rows = _sqlite_chunk_rows(chunk, doc_uuid, title, author)
        if rows is None:
            continue
        # Content is stored twice (chunks.content + chunks_fts.content) plus
        # per-row title/author in the FTS table, so charge ~2x plus metadata
        # to keep the serialized bundle within the configured byte budget.
        _charge_export_byte_budget(byte_budget, rows[0][5] + rows[1][0] + rows[1][1] + rows[1][2])
        chunk_rows.append(rows[0])
        fts_rows.append(rows[1])
        if len(chunk_rows) == batch_size:
            flush_batch()
    flush_batch()


def _serialize_sqlite_conn(conn: Any) -> bytes:

    if hasattr(conn, "serialize"):
        raw_sqlite_bytes = conn.serialize()
        conn.close()
        return cast(bytes, raw_sqlite_bytes)

    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tmp_f:
            tmp_path = tmp_f.name

        file_conn = sqlite3.connect(tmp_path)
        try:
            conn.backup(file_conn)
        finally:
            file_conn.close()
            conn.close()

        with open(tmp_path, "rb") as f:
            raw_sqlite_bytes = f.read()
        return raw_sqlite_bytes
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError as e:
                logger.debug("[FileUtils] Failed to remove temporary SQLite file %s: %s", tmp_path, e)


def generate_curated_sqlite_bundle(
    document_ids: list[int] | list[str],
    *,
    user: Any = None,
    actor_id: str | None = None,
    prefetched_docs: list | None = None,
) -> bytes:
    """
    Generates a standalone, self-contained SQLite database bundle with full-text search (FTS5).
    Includes 'documents', 'chunks', and virtual full-text search table 'chunks_fts'.
    Enforces user boundaries respecting tenant isolation.
    """

    # The export view fetches the authorized set exactly once and threads it
    # here: auditing the count from the same rows that produced the bytes
    # closes the count/content TOCTOU and halves the fetch volume.
    docs_list = (
        prefetched_docs if prefetched_docs is not None else _get_export_docs(document_ids, user, actor_id=actor_id)
    )

    if not docs_list:
        raise ValueError(NO_COMPLETED_DOCS_MSG)

    if len(docs_list) > EXPORT_MAX_DOCUMENTS_LIMIT:
        raise ValueError(EXPORT_MAX_LIMIT_MSG)

    conn = sqlite3.connect(":memory:")
    cursor = conn.cursor()
    _init_sqlite_export_schema(cursor)

    byte_budget: ExportByteBudget = {"used": 0}
    for doc in docs_list:
        doc_uuid = _insert_sqlite_document(cursor, doc)
        _insert_sqlite_chunks(cursor, doc, doc_uuid, byte_budget)

    conn.commit()
    return _serialize_sqlite_conn(conn)


def _sanitize_csv_cell(val: Any) -> Any:
    if isinstance(val, str) and val.lstrip().startswith(("=", "+", "-", "@", "\t", "\r", "%", "|")):
        return f"'{val}"
    return val


def _extract_doc_excerpt(doc: SourceDocument | DocumentView) -> str:
    raw_content = _doc_export_markdown(doc)
    excerpt = (raw_content[:500] + "...") if len(raw_content) > 500 else raw_content
    return " ".join(excerpt.split())


def _build_csv_row_for_doc(doc: SourceDocument | DocumentView) -> list[Any]:
    doc_uuid = _doc_export_uuid(doc)
    raw_row = [
        doc_uuid,
        doc_field_str(doc, "title", "Untitled"),
        doc_field_str(doc, "author", "Unknown"),
        doc_field_str(doc, "language", "en"),
        doc_field_str(doc, "document_type", "PDF"),
        doc_field_str(doc, "publisher"),
        doc_field_str(doc, "publication_year"),
        doc_field_str(doc, "doi"),
        doc_field_str(doc, "license_type"),
        doc_field_str(doc, "file_hash"),
        _doc_page_count(doc),
        _doc_export_cost_usd(doc),
        _safe_int(getattr(doc, "input_tokens", 0) or 0),
        _safe_int(getattr(doc, "output_tokens", 0) or 0),
        doc_field_str(doc, "created_at"),
        _extract_doc_excerpt(doc),
    ]
    return [_sanitize_csv_cell(c) for c in raw_row]


def generate_curated_csv_bundle(
    document_ids: list[int] | list[str],
    *,
    user: Any = None,
    actor_id: str | None = None,
    prefetched_docs: list | None = None,
) -> bytes:
    """
    Generates a structured CSV export containing legal metadata, copyright info, token metrics,
    and excerpt content for all selected documents.
    """
    # The export view fetches the authorized set exactly once and threads it
    # here: auditing the count from the same rows that produced the bytes
    # closes the count/content TOCTOU and halves the fetch volume.
    docs_list = (
        prefetched_docs if prefetched_docs is not None else _get_export_docs(document_ids, user, actor_id=actor_id)
    )

    if not docs_list:
        raise ValueError(NO_COMPLETED_DOCS_MSG)

    if len(docs_list) > EXPORT_MAX_DOCUMENTS_LIMIT:
        raise ValueError(EXPORT_MAX_LIMIT_MSG)

    output = io.StringIO()
    writer = csv.writer(output, quoting=csv.QUOTE_MINIMAL)

    writer.writerow(
        [
            "Document UUID",
            "Title",
            "Author",
            "Language",
            "Document Type",
            "Publisher",
            "Publication Year",
            "DOI",
            "License Type",
            "SHA-256 Hash",
            "Page Count",
            "AI Spend (USD)",
            "Input Tokens",
            "Output Tokens",
            "Created At",
            "Content Excerpt",
        ]
    )

    for doc in docs_list:
        writer.writerow(_build_csv_row_for_doc(doc))

    return codecs.BOM_UTF8 + output.getvalue().encode("utf-8")
