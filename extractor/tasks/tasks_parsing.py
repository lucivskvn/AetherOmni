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

Stage-1 support module for ``tasks_core.py``; the package ``__init__``
facade re-exports these helpers so existing ``extractor.tasks.X``
references (including ``sanitize_yaml_block`` used by view_documents and
tests) keep working.
"""

from __future__ import annotations

import logging
import re
from decimal import Decimal
from typing import Any

from extractor.documents.document_projection import doc_field, doc_owner_id
from extractor.documents.file_ingest import VIDEO_FILE_EXTENSIONS
from extractor.tasks.stage_results import Stage1Result

logger = logging.getLogger(__name__)


def _count_pages_pass1(working_path, chunk_size, overlap, pages_pattern, parent_pattern) -> tuple[int, int]:
    pages_count = 0
    parent_count = 0
    with open(working_path, "rb") as f:
        buffer = b""
        while True:
            chunk = f.read(chunk_size)
            if not chunk:
                break
            content = buffer + chunk
            pages_count += len(pages_pattern.findall(content))
            parent_count += len(parent_pattern.findall(content))
            if len(content) > overlap:
                buffer = content[-overlap:]
            else:
                buffer = content
    return pages_count, parent_count


def _extract_count_from_pages_node(content: bytes, pages_idx: int) -> int | None:
    """Helper to extract /Count digits following a /Type/Pages token."""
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


def _count_pages_pass2(working_path, chunk_size, overlap) -> int:
    with open(working_path, "rb") as f:
        buffer = b""
        while True:
            chunk = f.read(chunk_size)
            if not chunk:
                break
            content = buffer + chunk
            count = _find_pages_count_in_chunk(content)
            if count is not None:
                return count
            buffer = content[-overlap:] if len(content) > overlap else content
    return 1


def determine_actual_page_count(working_path: str, doc_type: str) -> int:
    """Helper to parse the PDF file structures and extract page count using regex without loading the entire file into memory."""
    if doc_type == "VIDEO":
        return 0
    if doc_type != "PDF":
        return 1
    try:
        chunk_size = 128 * 1024
        overlap = 1024

        pages_pattern = re.compile(rb"/Type\s*/Page\b")
        parent_pattern = re.compile(rb"/Parent\s+\d+\s+\d+\s+R")

        with open(working_path, "rb") as f:
            header = f.read(1024)
            if b"Dummy PDF Content" in header:
                return 1

        pages_count, _parent_count = _count_pages_pass1(
            working_path, chunk_size, overlap, pages_pattern, parent_pattern
        )

        if pages_count > 0:
            return pages_count

        return _count_pages_pass2(working_path, chunk_size, overlap)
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


def _ocr_cache_owner(doc: Any) -> str:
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


def ocr_cache_key(file_hash: str, doc: Any) -> str:
    return f"ocr:{_ocr_cache_owner(doc)}:{file_hash}"


def extract_cached_ocr(file_hash: str, working_path: str, lower_name: str, doc: Any = None) -> Stage1Result | None:

    from extractor import surreal_db

    if doc is None:
        return None
    cached_ocr = surreal_db.kv_cache_get(ocr_cache_key(file_hash, doc)) if file_hash else None
    if isinstance(cached_ocr, dict) and cached_ocr.get("raw_markdown"):
        logger.info("[Worker/Stage 1] Found cached OCR result in KV Cache for file_hash %s", file_hash)
        doc_type = cached_ocr.get("document_type") or fallback_doc_type(lower_name)
        page_cnt = cached_ocr.get("page_count") or determine_actual_page_count(working_path, doc_type)
        return Stage1Result(
            raw_markdown=cached_ocr["raw_markdown"],
            doc_type=doc_type,
            page_count=page_cnt,
            cost_usd=Decimal("0.0"),
            input_tokens=0,
            output_tokens=0,
        )
    return None


def sanitize_yaml_block(raw: str) -> str:
    """
    Pre-process LLM-generated YAML before parsing.

    Common failure modes from Arabic / Islamic text authors:
      author: 'Abdul-'Azīz ibn 'Abdullah ibn Bāz
      title:  The Manner of Performing: A Guide

    Strategy — for each scalar line (key: value) that is NOT already quoted
    with double-quotes, wrap the value in double-quotes and escape any
    embedded double-quotes.  This is safe because we only touch lines that
    look like plain YAML scalars and always preserve the key.
    """
    fixed_lines = []
    # Matches: optional leading whitespace, key, colon+space, then the value
    line_re = re.compile(r"^(\s*\w+\s*:\s)(.+)$")
    for line in raw.splitlines():
        m = line_re.match(line)
        fixed_lines.append(_sanitize_yaml_line(m, line) if m else line)
    return "\n".join(fixed_lines)


def _sanitize_yaml_line(m, line: str) -> str:
    """Quote one ``key: value`` line's scalar, or return it untouched."""
    prefix, value = m.group(1), m.group(2).strip()
    # Leave values already properly double-quoted as-is
    if value.startswith('"') and value.endswith('"'):
        return line
    # Strip single-quote wrapping that the LLM sometimes adds. Inside
    # quotes '#' is literal, so comment-stripping must be skipped for
    # these values (e.g. title 'Book #1' must keep the '#1').
    if value.startswith("'") and value.endswith("'") and len(value) > 1:
        value = value[1:-1]
    else:
        # Drop trailing " # comment" before quoting: in YAML plain
        # scalars a space+hash starts a comment, so keeping it would
        # bake the comment text into the stored value. Linear scan —
        # the previous \s+#.*$ regex backtracked super-linearly.
        match = re.search(r"\s#", value)
        if match:
            value = value[: match.start()]
        value = value.rstrip()
    # In double-quoted YAML scalars, backslashes are escape characters.
    # Escape existing backslashes first, then escape double-quotes.
    value = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'{prefix}"{value}"'


def _clean_val(val):
    if val is None:
        return None
    s = str(val).strip()
    if s.lower() in ("unknown", "n/a", "none", "null", "undefined", ""):
        return None
    return s


def _extract_meta_dict(meta, default_title, default_author, default_lang, default_doc_type) -> dict[str, Any]:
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


def parse_yaml_mapping(raw: str) -> dict[str, Any] | None:
    """Parse a YAML block into a lowercase-keyed mapping.

    Tries ``yaml.safe_load`` on the raw block first, then once through
    ``sanitize_yaml_block``. Returns the normalized dict, or None when
    neither attempt produces a mapping.
    """
    import yaml

    for attempt, block in enumerate((raw, sanitize_yaml_block(raw))):
        try:
            meta_raw = yaml.safe_load(block)
        except Exception as exc:
            if attempt == 0:
                logger.debug("[YAML] raw block failed to parse, retrying sanitized: %s", exc)
            continue
        if isinstance(meta_raw, dict):
            return {str(k).strip().lower(): v for k, v in meta_raw.items()}
        return None
    return None


def parse_yaml_metadata(
    yaml_metadata_block: str,
    default_title: str | None,
    default_author: str | None,
    default_lang: str | None,
    default_doc_type: str | None,
) -> dict[str, Any]:
    """Parse YAML metadata block, fallback to defaults on error."""
    parsed = {
        "title": default_title,
        "author": default_author,
        "language": default_lang,
        "document_type": default_doc_type,
        "semantic_signature": None,
        "isbn": None,
        "source_link": None,
        "translator": None,
        "publisher": None,
        "publication_year": None,
        "license_type": None,
        "doi": None,
    }

    if not yaml_metadata_block:
        return parsed

    meta = parse_yaml_mapping(yaml_metadata_block)
    if meta is None:
        logger.warning("[Worker] Metadata YAML parsing failed (using defaults)")
        return parsed
    return _extract_meta_dict(meta, default_title, default_author, default_lang, default_doc_type)


# Maximum characters to send to Stage 2 in a single LLM call.
# Gemini 2.5 Flash has a large context window; keep the conservative character cap below.
# We use a conservative 600K chars per chunk to stay well within limits and
# leave room for the system prompt + output.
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
        # Try to break on a heading line within the last 20% of the chunk window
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
