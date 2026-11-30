"""TypedDict models for SurrealDB document rows.

``schema.surql`` is the authoritative field list; this TypedDict mirrors the
``documents`` table so consumers stop re-deriving field names through
``dict[str, Any]``. ``total=False`` because SurrealDB rows are sparse and
offline ORM conversions omit unset fields.
"""

from __future__ import annotations

from typing import Any, TypedDict


class DocumentRecord(TypedDict, total=False):
    """A ``documents`` table row as returned by the document-store facade."""

    # Record identity: ``doc_uuid`` is the application key; ``id`` is the
    # SurrealDB record id some consumers fall back to.
    doc_uuid: str
    id: Any
    uploaded_by_id: str | None
    file: str
    original_filename: str
    file_hash: str
    status: str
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
    pending_operation: str
    expires_at: Any
    created_at: Any
    updated_at: Any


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
    created_at: Any


class SystemSettingsRecord(TypedDict, total=False):
    """The ``system_settings`` singleton row (monthly_budget_usd, selected_model, currency)."""

    monthly_budget_usd: float
    selected_model: str
    currency: str
