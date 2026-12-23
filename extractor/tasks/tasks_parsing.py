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

"""Parsing helpers for the document pipeline: page counting, OCR KV-cache
reads, YAML metadata extraction, and stage-2 markdown chunk sizing.

Stage-1 support module for ``tasks_entry.py``; consumers import these
helpers from this module directly — the package ``__init__`` barrel only
re-exports the ``tasks_entry.__all__`` entry points.
"""

from __future__ import annotations

import logging
import re
from decimal import Decimal, InvalidOperation

from extractor import surreal_db
from extractor.documents.document_projection import DocumentLike, doc_field, doc_owner_id
from extractor.documents.file_ingest import VIDEO_FILE_EXTENSIONS
from extractor.documents.file_markup import parse_yaml_mapping
from extractor.tasks.stage_results import Stage1Result

logger = logging.getLogger(__name__)


def _iter_overlapping_chunks(working_path, chunk_size, overlap):
    """Yield overlapping binary read windows without loading the file whole."""
    with open(working_path, "rb") as f:
        buffer = b""
        while True:
            chunk = f.read(chunk_size)
            if not chunk:
                break
            content = buffer + chunk
            yield content
            buffer = content[-overlap:] if len(content) > overlap else content


def _count_page_markers(working_path, chunk_size, overlap, pages_pattern) -> int:
    pages_count = 0
    for content in _iter_overlapping_chunks(working_path, chunk_size, overlap):
        pages_count += len(pages_pattern.findall(content))
    return pages_count


def _extract_count_from_pages_node(content: bytes, pages_idx: int) -> int | None:
    """Extract /Count digits following a /Type/Pages token."""
    # Strip all standard PDF whitespace characters (ASCII 0, 9, 10, 12, 13, 32)
    type_slice = (
        content[pages_idx : pages_idx + 30]
        .replace(b" ", b"")
        .replace(b"\t", b"")
        .replace(b"\n", b"")
        .replace(b"\r", b"")
        .replace(b"\x0c", b"")
        .replace(b"\x00", b"")
    )
    if not type_slice.startswith(b"/Type/Pages"):
        return None
    count_idx = content.find(b"/Count", pages_idx)
    if count_idx == -1 or count_idx - pages_idx >= 200:
        return None
    after_count = content[count_idx + 6 : count_idx + 30].lstrip()
    digits = []
    for b in after_count:
        if 48 <= b <= 57:
            digits.append(b)
        else:
            break
    return int(bytes(digits)) if digits else None


def _find_pages_count_in_chunk(content: bytes) -> int | None:
    """Scan chunk for /Type/Pages and parse its /Count."""
    idx = 0
    while True:
        pages_idx = content.find(b"/Type", idx)
        if pages_idx == -1:
            return None
        count = _extract_count_from_pages_node(content, pages_idx)
        if count is not None:
            return count
        idx = pages_idx + 5


def _read_pages_root_count(working_path, chunk_size, overlap) -> int:
    for content in _iter_overlapping_chunks(working_path, chunk_size, overlap):
        count = _find_pages_count_in_chunk(content)
        if count is not None:
            return count
    return 1


def determine_actual_page_count(working_path: str, doc_type: str) -> int:
    """Parse PDF file structures and extract the page count via regex without loading the file into memory."""
    if doc_type == "VIDEO":
        return 0
    if doc_type != "PDF":
        return 1
    try:
        chunk_size = 128 * 1024
        overlap = 1024

        pages_pattern = re.compile(rb"/Type\s*/Page\b")

        with open(working_path, "rb") as f:
            header = f.read(1024)
            if b"Dummy PDF Content" in header:
                return 1

        pages_count = _count_page_markers(working_path, chunk_size, overlap, pages_pattern)

        if pages_count > 0:
            return pages_count

        return _read_pages_root_count(working_path, chunk_size, overlap)
    except Exception as e:
        logger.debug("[Worker] Failed to determine real page count for %s: %s", working_path, e)
        return 1


def fallback_doc_type(lower_name: str) -> str:
    """Best-effort document type label when none was persisted."""
    if lower_name.endswith(".pdf"):
        return "PDF"
    if lower_name.endswith(VIDEO_FILE_EXTENSIONS):
        return "VIDEO"
    return "IMAGE"


def ocr_cache_owner(doc: DocumentLike) -> str:
    """Tenant scope for the content-addressed OCR/refine caches.

    Dedup is tenant-only per policy: identical file bytes uploaded by
    different owners must not share derived output. Only documents in the
    explicit public corpus (``is_public``) share a single ``public``
    bucket; ownerless non-public records fall back to a per-document
    bucket so they can never collide with shared or other tenants' output.
    """
    owner = doc_owner_id(doc)
    if owner:
        return str(owner)
    if doc_field(doc, "is_public", False):
        return "public"
    doc_id = doc_field(doc, "doc_uuid") or doc_field(doc, "uuid") or doc_field(doc, "id") or "unknown"
    return f"unowned:{doc_id}"


def ocr_cache_key(file_hash: str, doc: DocumentLike) -> str:
    return f"ocr:{ocr_cache_owner(doc)}:{file_hash}"


def extract_cached_ocr(
    file_hash: str, working_path: str, lower_name: str, doc: DocumentLike = None
) -> Stage1Result | None:

    if doc is None:
        return None
    cached_ocr = surreal_db.kv_cache_get(ocr_cache_key(file_hash, doc)) if file_hash else None
    if isinstance(cached_ocr, dict) and cached_ocr.get("raw_markdown"):
        logger.info("[Worker/Stage 1] Found cached OCR result in KV Cache for file_hash %s", file_hash)
        doc_type = cached_ocr.get("document_type") or fallback_doc_type(lower_name)
        page_cnt = cached_ocr.get("page_count") or determine_actual_page_count(working_path, doc_type)
        # Spend re-attachment (audit round 9 R9-1 / lens B1): a cache hit is
        # only reachable when the originating execution died before its stage
        # boundary committed — cancellation, redelivery, worker death — so the
        # provider spend exists nowhere durable. Zero-cost hits were structural
        # budget evasion. The charge lands in the consuming execution's stage
        # accumulator and commits exactly once at ITS boundary, so redelivery
        # can never double-count: entries predating cost carriage read as zero
        # (honest degradation, not evasion).
        try:
            cached_cost = Decimal(str(cached_ocr.get("cost_usd") or "0"))
        except InvalidOperation, ValueError:
            cached_cost = Decimal("0.0")
        return Stage1Result(
            raw_markdown=cached_ocr["raw_markdown"],
            doc_type=doc_type,
            page_count=page_cnt,
            cost_usd=cached_cost,
            input_tokens=int(cached_ocr.get("input_tokens") or 0),
            output_tokens=int(cached_ocr.get("output_tokens") or 0),
        )
    return None


UNKNOWN_PLACEHOLDER_VALUES = frozenset({"unknown", "n/a", "none", "null", "undefined", ""})


def _clean_val(val):
    if val is None:
        return None
    s = str(val).strip()
    if s.lower() in UNKNOWN_PLACEHOLDER_VALUES:
        return None
    return s


def _extract_meta_dict(meta, default_title, default_author, default_lang, default_doc_type) -> dict[str, str | None]:
    return {
        "title": _clean_val(meta.get("title")) or default_title,
        "author": _clean_val(meta.get("author")) or default_author,
        "language": _clean_val(meta.get("language")) or default_lang,
        "document_type": _clean_val(meta.get("document_type")) or default_doc_type,
        "semantic_signature": _clean_val(meta.get("semantic_signature")),
        "isbn": _clean_val(meta.get("isbn")),
        "source_link": _clean_val(meta.get("source_link")),
        "translator": _clean_val(meta.get("translator")),
        "publisher": _clean_val(meta.get("publisher")),
        "publication_year": _clean_val(meta.get("publication_year")),
        "license_type": _clean_val(meta.get("license_type")),
        "doi": _clean_val(meta.get("doi")),
    }


def parse_yaml_metadata(
    yaml_metadata_block: str,
    *,
    default_title: str | None,
    default_author: str | None,
    default_lang: str | None,
    default_doc_type: str | None,
) -> dict[str, str | None]:
    """Parse YAML metadata block, fallback to defaults on error."""
    # _extract_meta_dict owns the 12-key shape; an empty meta yields the defaults.
    parsed = _extract_meta_dict({}, default_title, default_author, default_lang, default_doc_type)

    if not yaml_metadata_block:
        return parsed

    meta = parse_yaml_mapping(yaml_metadata_block)
    if meta is None:
        logger.warning("[Worker] Metadata YAML parsing failed (using defaults)")
        return parsed
    return _extract_meta_dict(meta, default_title, default_author, default_lang, default_doc_type)


# Maximum characters to send to Stage 2 in a single LLM call. Gemini 2.5
# Flash has a large context window, but stay conservative to leave room for
# the system prompt + output.
_STAGE2_CHUNK_CHARS = 600_000


def chunk_size_for_language(lang: str) -> int:
    """Return the semantic-chunk size for a document language.

    Arabic script packs more tokens per character, so it uses smaller chunks.
    Match explicit language codes/names only — a bare `"ar" in lang` substring
    check also hits Marathi, Hungarian, Aromanian, etc., silently tripling the
    chunk count (and embedding spend) for unrelated languages.
    """
    normalized = (lang or "").strip().lower()
    base = normalized.split("-")[0].split("_")[0]
    if base in {"ar", "ara", "arb"} or normalized in {"arabic"}:
        return 500
    return 1200


def split_markdown_into_chunks(text: str, max_chars: int = _STAGE2_CHUNK_CHARS) -> list[str]:
    """
    Splits large markdown text into chunks of at most *max_chars* characters,
    trying to break on heading boundaries (## or #) or blank lines rather than
    mid-sentence. This preserves document structure across chunks.
    """
    if len(text) <= max_chars:
        return [text]

    chunks = []
    remaining = text
    while len(remaining) > max_chars:
        window = remaining[:max_chars]
        search_start = int(max_chars * 0.80)

        # Search backwards for a heading boundary
        best_break = -1
        for marker in ("\n## ", "\n# ", "\n### ", "\n\n"):
            idx = window.rfind(marker, search_start)
            if idx > best_break:
                best_break = idx

        # Fall back to last blank line or just the char limit
        if best_break <= 0:
            best_break = window.rfind("\n\n", search_start)
        if best_break <= 0:
            best_break = max_chars

        chunks.append(remaining[:best_break].strip())
        remaining = remaining[best_break:].strip()

    if remaining:
        chunks.append(remaining)

    return chunks
