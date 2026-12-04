"""
KORDA Async Worker Tasks

Pipeline: Stage 1 (Gemini Multimodal OCR) → Stage 2 (Editorial Refinement)
          → Stage 3 (SurrealDB Semantic Chunking + Vector Embeddings)

All task functions receive a `payload` dict (as dispatched by cloud_tasks.enqueue).
The task_handlers.TASK_REGISTRY maps task_name → function.

Orchestration bodies live in ``extractor.tasks.tasks_core``; this package
re-exports the full surface (including private helpers and injected dependency
seams) so existing ``extractor.tasks.*`` imports and ``mock.patch`` targets
keep resolving. New code should patch ``extractor.tasks.tasks_core.*`` for
names defined there.
"""

from __future__ import annotations

from extractor.tasks import tasks_core  # noqa: F401
from extractor.tasks.tasks_core import *  # noqa: F403
from extractor.tasks.tasks_core import (  # noqa: F401
    _acquire_stage1_raw_markdown,
    _as_doc_dict,
    _budget_gate,
    _ChunkWriteFailedError,
    _claim_for_reembedding,
    _extract_existing_raw,
    _fail_document,
    _get_doc_info_stage1,
    _get_existing_or_cached_markdown,
    _get_working_path,
    _get_working_path_offline,
    _get_working_path_surreal,
    _handle_reembed_failure,
    _handle_stage_failure,
    _prepare_document_for_processing,
    _read_offline_file_bytes,
    _recreate_and_embed_chunks,
    _resolve_offline_source_doc,
    _run_extraction_stage,
    _run_pipeline_stages,
    _save_stage1_offline,
    _user_facing_stage_error,
)
