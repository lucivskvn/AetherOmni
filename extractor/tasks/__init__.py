"""
KORDA Async Worker Tasks

Pipeline: Stage 1 (Gemini Multimodal OCR) → Stage 2 (Editorial Refinement)
          → Stage 3 (SurrealDB Semantic Chunking + Vector Embeddings)

All task functions receive a `payload` dict (as dispatched by cloud_tasks.enqueue).
The task_handlers.TASK_REGISTRY maps task_name → function.

Orchestration bodies live in ``extractor.tasks.tasks_core``; this package
re-exports its public ``__all__`` surface so ``extractor.tasks.*`` imports
keep resolving. ``_``-private helpers are intentionally NOT re-exported —
tests and callers must import them from ``extractor.tasks.tasks_core``
directly.
"""

from __future__ import annotations

from extractor.tasks import tasks_core  # noqa: F401
from extractor.tasks.tasks_core import *  # noqa: F403
