"""
KORDA Async Worker Tasks

Pipeline: Stage 1 (Gemini Multimodal OCR) → Stage 2 (Editorial Refinement)
          → Stage 3 (SurrealDB Semantic Chunking + Vector Embeddings)

All task functions receive a `payload` dict (as dispatched by cloud_tasks.enqueue).
The task_handlers.TASK_REGISTRY maps task_name → function.

Orchestration bodies live in ``extractor.tasks.tasks_core``; this package
re-exports its public ``__all__`` surface so ``extractor.tasks.*`` imports
keep resolving. Resolution is lazy (PEP 562 ``__getattr__``): importing the
package stays cheap and safe before Django apps are ready, and each symbol
or submodule is imported on first access. ``_``-private helpers are
intentionally NOT re-exported — tests and callers must import them from
``extractor.tasks.tasks_core`` (or the owning satellite) directly.
"""

from __future__ import annotations

import importlib
from typing import Any

_SUBMODULES = frozenset(
    {
        "cloud_tasks",
        "stage_results",
        "task_handlers",
        "tasks_core",
        "tasks_maintenance",
        "tasks_parsing",
        "tasks_pipeline",
    }
)


def __getattr__(name: str) -> Any:
    if name in _SUBMODULES:
        # nosemgrep: python.lang.security.audit.non-literal-import.non-literal-import -- name can only be a literal submodule listed in the _SUBMODULES whitelist.
        value = importlib.import_module(f"{__name__}.{name}")
    else:
        tasks_core = importlib.import_module("extractor.tasks.tasks_core")
        if name not in tasks_core.__all__:
            raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
        value = getattr(tasks_core, name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    names = set(globals()) | _SUBMODULES
    try:
        tasks_core = importlib.import_module("extractor.tasks.tasks_core")
        names.update(tasks_core.__all__)
    except ImportError:
        pass
    return sorted(names)
