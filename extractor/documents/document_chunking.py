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

"""Shared document chunking and chunk-payload construction.

Leaf module owning the semantic chunker (moved from rag.py) and the SurrealDB
chunk payload builder (moved from tasks.py) so ingestion, RAG export, and SFT
generation all share one boundary instead of reaching into each other.
"""

from __future__ import annotations

import re

from django.utils.text import slugify

from extractor.documents.document_record import ChunkRecord


def _ingest_paragraph_into_chunks(
    p: str, max_chunk_size: int, current_chunk: list[str], current_size: int, chunks: list[str]
) -> tuple[list[str], int]:
    """Helper to append a paragraph to the active chunk or split long paragraphs."""
    p_len = len(p)
    if current_size + p_len <= max_chunk_size:
        current_chunk.append(p)
        return current_chunk, current_size + p_len + 2

    if current_chunk:
        chunks.append("\n\n".join(current_chunk))

    if p_len > max_chunk_size:
        return _chunk_long_paragraph(p, max_chunk_size, chunks)

    return [p], p_len


def chunk_document_semantically(text: str, max_chunk_size: int = 1200) -> list[str]:
    """
    Chunks large documents on natural structural boundaries (chapters, Surahs, Hadiths,
    page breaks, and complete sentences) to maintain context coherence. Boundaries are
    preferred, not guaranteed: a single sentence/verse longer than max_chunk_size is
    hard-sliced, so Ayahs or paragraphs without trailing boundary punctuation can
    still be split mid-unit.
    """
    if not text or not text.strip():
        return []

    normalized_text = text.replace("\r\n", "\n").replace("\r", "\n")
    raw_blocks = re.split(r"\n[ \t]*---[ \t]*\n|\n(?=#{2,3}\s)", normalized_text)
    blocks = [b.strip() for b in raw_blocks if b.strip()]

    chunks: list[str] = []
    current_chunk: list[str] = []
    current_size = 0

    for block in blocks:
        paragraphs = [p.strip() for p in block.split("\n\n") if p.strip()]
        for p in paragraphs:
            current_chunk, current_size = _ingest_paragraph_into_chunks(
                p, max_chunk_size, current_chunk, current_size, chunks
            )

    if current_chunk:
        chunks.append("\n\n".join(current_chunk))

    return chunks


def _handle_oversized_sentence(
    s: str, max_chunk_size: int, sub_chunk: list[str], chunks: list[str]
) -> tuple[list[str], int]:
    if sub_chunk:
        chunks.append(" ".join(sub_chunk))
    for i in range(0, len(s), max_chunk_size):
        chunks.append(s[i : i + max_chunk_size])
    return [], 0


def _chunk_long_paragraph(paragraph: str, max_chunk_size: int, chunks: list[str]) -> tuple[list[str], int]:
    """
    Split a long paragraph into sentence- and verse-level sub-chunks without
    cutting in the middle of Arabic Ayahs (verse numbers, Harakat) or translations.
    """
    # Split on Latin and Arabic sentence/verse boundaries (including ۝, (1), ., ?, !, ؟)
    sentences = re.split(r"(?<=[.!?؟؛;۝\)])\s+", paragraph)
    sub_chunk: list[str] = []
    sub_size = 0
    for s in sentences:
        s_len = len(s)
        if s_len > max_chunk_size:
            sub_chunk, sub_size = _handle_oversized_sentence(s, max_chunk_size, sub_chunk, chunks)
            continue

        if sub_size + s_len <= max_chunk_size:
            sub_chunk.append(s)
            sub_size += s_len + 1
        else:
            if sub_chunk:
                chunks.append(" ".join(sub_chunk))
            sub_chunk = [s]
            sub_size = s_len
    if sub_chunk:
        chunks.append(" ".join(sub_chunk))
    return [], 0


def build_chunk_payload(chunk_index: int, chunk_text: str, emb: list[float] | None, doc_language: str) -> ChunkRecord:
    """Parse chunk markers and construct the SurrealDB chunk payload."""
    page_match = re.search(r"## Page (\d+)", chunk_text, re.IGNORECASE)
    current_page = int(page_match.group(1)) if page_match else 1
    chap_match = re.search(r"(?:###?|Chapter|Surah|Hadith)\s+([^\n]+)", chunk_text, re.IGNORECASE)
    current_chapter = chap_match.group(1).strip() if chap_match else ""
    anchor_slug = f"page-{current_page}" if not current_chapter else f"p{current_page}-{slugify(current_chapter[:30])}"

    payload: ChunkRecord = {
        "chunk_index": chunk_index,
        "content": chunk_text,
        "token_count": len(chunk_text.split()),
        "language": doc_language,
        "page_number": current_page,
        "chapter_title": current_chapter,
        "anchor_id": anchor_slug,
        "embedding": emb,
    }
    return payload
