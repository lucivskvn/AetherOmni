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

"""Strict Librarian Mode: zero-LLM anchor retrieval for provenance evidence.

Returns verbatim evidence rows with deterministic coordinates; unrelated to
the RAG Q&A pipeline in ``core.py``.
"""

from __future__ import annotations

import logging
from typing import Literal, TypedDict

logger = logging.getLogger(__name__)


class StrictLibrarianEvidence(TypedDict):
    """One verbatim evidence row returned by strict_librarian_search."""

    anchor_id: str | None
    source_id: str | None
    doc_slug: str | None
    quote: str
    coord: str
    rrf_score: float


class StrictLibrarianResult(TypedDict):
    """Zero-LLM librarian payload: mode tag, original query, evidence rows."""

    mode: Literal["strict_librarian"]
    query: str
    evidence: list[StrictLibrarianEvidence]


def strict_librarian_search(
    query_text: str,
    *,
    owner_id: str,
    query_embedding: list[float] | None = None,
    limit: int = 10,
    doc_slug: str | None = None,
) -> StrictLibrarianResult:
    """Zero-LLM Strict Librarian Mode: returns verbatim evidence + deterministic coordinates."""
    from extractor import surreal_db
    from extractor.documents import markdown_compiler
    from extractor.llm import llm_stages

    if query_embedding is None:
        try:
            query_embedding = llm_stages.generate_query_embedding(query_text)
        except Exception as exc:
            logger.warning(
                "[Strict Librarian] Query embedding failed; falling back to keyword-only anchor search: %s", exc
            )
            query_embedding = None

    anchors = surreal_db.search_anchors_hybrid(
        query_text,
        owner_id=owner_id,
        query_embedding=query_embedding,
        limit=limit,
        doc_slug=doc_slug,
    )
    evidence: list[StrictLibrarianEvidence] = [
        {
            "anchor_id": anc.get("anchor_id"),
            "source_id": anc.get("source_id"),
            "doc_slug": anc.get("doc_slug"),
            "quote": anc.get("quote", ""),
            "coord": markdown_compiler.format_anchor_coord(anc),
            "rrf_score": anc.get("rrf_score", 0.0),
        }
        for anc in anchors
    ]
    return {"mode": "strict_librarian", "query": query_text, "evidence": evidence}
