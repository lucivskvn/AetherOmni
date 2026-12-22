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

"""TypedDict models for SurrealDB rows and document-facing read models.

``schema.surql`` is the authoritative field list; the row TypedDicts mirror
their tables so consumers stop re-deriving field names through
``dict[str, Any]``. ``total=False`` on row types because SurrealDB rows are
sparse and offline ORM conversions omit unset fields.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any, TypedDict

from extractor.provenance_state import AnchorStatus, CrystalStatus, GcsStatus, SourceStatus
from extractor.task_state import AuditActionValue, DocumentStatusValue, PendingOperationValue

# Wire union for temporal columns: the SurrealDB leg yields ``datetime`` while
# offline/JSON projections carry ISO-8601 strings, and absent keys read as
# ``None``. Consumers must still normalize via ``parse_datetime``/
# ``coerce_datetime_field`` before arithmetic.
TemporalValue = datetime | str | None


class DocumentRecord(TypedDict, total=False):
    """A ``documents`` table row as returned by the document-store facade."""

    # Record identity: ``doc_uuid`` is the application key; ``id`` is the
    # SurrealDB record id some consumers fall back to.
    doc_uuid: str
    id: Any
    uploaded_by_id: str | None
    is_public: bool
    file: str
    original_filename: str
    file_hash: str
    status: DocumentStatusValue
    error_message: str
    cloud_task_name: str
    cancel_requested: bool
    language: str
    author: str
    title: str
    document_type: str
    page_count: int
    publisher: str | None
    publication_year: str | None
    license_type: str | None
    doi: str | None
    raw_markdown: str
    refined_markdown: str
    yaml_metadata: str
    qa_dataset: list[Any]
    input_tokens: int
    output_tokens: int
    cost_usd: float
    semantic_signature: str
    retry_count: int
    pending_operation: PendingOperationValue
    expires_at: TemporalValue
    created_at: TemporalValue
    updated_at: TemporalValue


class DocumentWritePayload(TypedDict, total=False):
    """Writable ``documents`` field set for create/update calls.

    Mirrors ``surreal_documents.VALID_DOCUMENT_FIELDS`` — the runtime
    allowlist stays the enforcement; this type gives callers compile-time
    key checking. Values are ``Any`` because the payload legitimately
    carries str/int/float/bool/datetime/list values plus the
    ``surreal_documents.CLEAR_FIELD`` null sentinel.
    """

    doc_uuid: Any
    file: Any
    original_filename: Any
    file_hash: Any
    status: Any
    error_message: Any
    cloud_task_name: Any
    cancel_requested: Any
    uploaded_by_id: Any
    is_public: Any
    language: Any
    author: Any
    title: Any
    document_type: Any
    page_count: Any
    raw_markdown: Any
    refined_markdown: Any
    yaml_metadata: Any
    qa_dataset: Any
    refinement_complete: Any
    cost_usd: Any
    semantic_signature: Any
    retry_count: Any
    created_at: TemporalValue
    updated_at: TemporalValue
    expires_at: TemporalValue
    input_tokens: Any
    output_tokens: Any
    publisher: Any
    publication_year: Any
    license_type: Any
    doi: Any
    pending_operation: PendingOperationValue


class UserMemorySearchRecord(TypedDict, total=False):
    """KNN hit from ``user_memories``: memory text plus vector distance score."""

    memory_text: str
    score: float


class DocumentStatusRecord(TypedDict, total=False):
    """Dashboard/status snapshot projection of a ``documents`` row.

    Mirrors ``surreal_documents._STATUS_DOC_FIELDS`` — the heavy content
    blobs are intentionally excluded. ``total=False`` because SurrealDB rows
    are sparse and the offline ORM leg emits explicit nulls.
    """

    id: Any
    doc_uuid: str
    uploaded_by_id: str | None
    status: DocumentStatusValue
    error_message: str
    title: str
    original_filename: str
    author: str
    language: str
    document_type: str
    publisher: str | None
    publication_year: str | None
    license_type: str | None
    doi: str | None
    page_count: int
    cost_usd: float
    input_tokens: int
    output_tokens: int
    created_at: TemporalValue
    updated_at: TemporalValue


class ChunkRecord(TypedDict, total=False):
    """A ``chunks`` table row as stored by the document-store facade."""

    doc_uuid: str
    chunk_index: int
    content: str
    token_count: int
    language: str
    page_number: int | None
    chapter_title: str | None
    anchor_id: str | None
    embedding: list[float] | None
    embedding_model: str
    created_at: TemporalValue


class ChunkSearchRecord(ChunkRecord, total=False):
    """A chunk row returned by hybrid search, including retrieval score fields.

    ``id`` is the SurrealDB record id present on live rows; ``score`` is the
    HNSW vector distance emitted only by dense search. Offline BM25 rows are
    plain ``ChunkRecord`` dicts and simply omit both.
    """

    id: Any
    score: float


class DocumentMetadataRecord(TypedDict):
    """Normalized document metadata projection returned by ``_get_doc_metadata``.

    Both the SurrealDB and fallback paths emit every key with ``str`` values
    (defaults already applied), so this record is total.
    """

    id: str
    title: str
    author: str
    language: str
    publisher: str
    publication_year: str
    license_type: str
    doi: str


class RagCacheRecord(TypedDict, total=False):
    """A ``rag_cache`` row as returned by semantic-cache search.

    ``sources`` holds bare ``doc_uuid`` strings per ``schema.surql``;
    ``score`` is the computed KNN distance emitted only by search queries.
    """

    id: Any
    user_id: str
    query_text: str
    query_embedding: list[float]
    answer_text: str
    sources: list[str]
    created_at: TemporalValue
    expires_at: TemporalValue
    score: float


class DocumentAggregatesRecord(TypedDict):
    """Dashboard spend/token/page/status aggregates over a scoped document set.

    Produced by ``surreal_documents.get_document_aggregates``; every key is
    always emitted (zero/empty defaults applied).
    """

    total_cost: Decimal
    total_in: int
    total_out: int
    total_pages: int
    status_counts: dict[str, int]


class AuditLogRecord(TypedDict, total=False):
    """An ``audit_logs`` row (actor, action, target doc, metadata JSON, ip, timestamp).

    ``details`` is a legacy free-text field present on historical rows only;
    current writes carry the JSON ``metadata`` blob instead. Readers must
    check ``details`` before falling back to ``metadata``.
    """

    id: Any
    action: AuditActionValue
    user_id: str
    doc_uuid: str | None
    metadata: str
    details: str
    ip_address: str
    timestamp: TemporalValue
    # Engine-computed nanosecond epoch projection (time::nano(timestamp)),
    # present only on list_audit_logs rows — the keyset cursor requires
    # precision the decoded datetime cannot carry.
    ts_nano: int


class SystemSettingsRecord(TypedDict, total=False):
    """The ``system_settings`` singleton row (monthly_budget_usd, selected_model, currency, csrf_trusted_origins)."""

    monthly_budget_usd: float
    selected_model: str
    currency: str
    csrf_trusted_origins: str


class SourceRecord(TypedDict, total=False):
    """A ``source`` provenance row (ingested document source metadata)."""

    id: Any
    source_id: str
    doc_slug: str
    owner_id: str
    title: str
    mime_type: str
    gcs_uri: str
    gcs_status: GcsStatus
    sha256: str
    gcs_generation: int | None
    version: int
    status: SourceStatus
    custom_time: str | None
    created_at: TemporalValue
    updated_at: TemporalValue
    reconciled_at: TemporalValue


class AnchorRecord(TypedDict, total=False):
    """An ``anchor`` provenance row, including source-enrichment fields."""

    id: Any
    anchor_id: str
    source_id: str
    doc_slug: str
    owner_id: str
    version: int
    status: AnchorStatus
    quote: str
    embedding_pending: bool
    embedding_model: str
    page_num: int | None
    section_heading: str | None
    start_sec: float | None
    end_sec: float | None
    figure_id: str | None
    embedding: list[float] | None
    created_at: TemporalValue
    # Enrichment fields merged in by get_anchors_by_ids from the parent source.
    gcs_uri: str
    gcs_status: GcsStatus
    sha256: str
    gcs_generation: int | None
    source_title: str
    # Computed search fields merged in by hybrid RRF / highlighted queries.
    rrf_score: float
    bm25_score: float
    highlighted_quote: str
    dist: float
    # Short-lived GCS signed URL minted per request for quiz evidence cards.
    signed_url: str | None


class CrystalRecord(TypedDict, total=False):
    """A ``crystal`` knowledge-synthesis row."""

    id: Any
    crystal_id: str
    owner_id: str
    doc_slug: str
    title: str
    summary: str
    status: CrystalStatus
    tags: list[str]
    embedding: list[float] | None
    created_at: TemporalValue
    updated_at: TemporalValue
    # Grounded anchor ids, populated by list queries via RELATE traversal.
    anchor_ids: list[str]
    # Enriched anchor records attached by list_crystals_with_anchors.
    anchors: list[AnchorRecord]
    # Count of grounded anchors excluded from the evidence join because they
    # are superseded; lets consumers surface staleness instead of silence.
    superseded_anchor_count: int


class AttemptRecord(TypedDict, total=False):
    """An ``attempt`` exam-session row (graded response + FSRS rating)."""

    id: Any
    attempt_id: str
    session_id: str
    item_id: str
    owner_id: str
    is_correct: bool
    rating: int
    response_ms: int
    pre_stability: float | None
    pre_difficulty: float | None
    submitted_at: TemporalValue


class ExamItemRecord(TypedDict, total=False):
    """Persisted ``exam_item`` record: generated fields plus owner/FSRS state."""

    id: Any
    item_id: str
    owner_id: str
    topic: str
    difficulty: str
    item_format: str
    stem: str
    choices: list[str]
    correct_answer: str | list[str] | None
    hint: str
    distractor_rationales: dict[str, str]
    anchor_ids: list[str]
    crystal_ids: list[str]
    fsrs_stability: float
    fsrs_difficulty: float
    fsrs_reps: int
    fsrs_due_at: TemporalValue
    created_at: TemporalValue
