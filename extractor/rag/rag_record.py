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

"""TypedDict models for RAG answer payloads.

These are response/cache-facing shapes, not SurrealDB rows: ``RagSourceRecord``
is the source-card DTO rendered by the dashboard, and ``RagAnswerRecord`` is
the ``{"answer", "sources"}`` payload stored in the KV/semantic caches.
``total=False`` because cache entries round-trip through SurrealDB as
untyped JSON and legacy rows may predate individual fields.
"""

from __future__ import annotations

from typing import TypedDict


class RagSourceRecord(TypedDict, total=False):
    """A citation/source card attached to a grounded RAG answer."""

    id: str
    uuid: str
    title: str
    author: str
    language: str
    publisher: str
    publication_year: str
    license_type: str
    doi: str
    chunk_index: int | None
    page_number: int | None
    chapter_title: str
    anchor_id: str
    deep_link: str


class RagAnswerRecord(TypedDict, total=False):
    """The ``{"answer", "sources"}`` payload cached and returned to callers.

    ``answer_html`` is added by the JSON view after markdown rendering and is
    never persisted to the caches.
    """

    answer: str
    sources: list[RagSourceRecord]
    answer_html: str
