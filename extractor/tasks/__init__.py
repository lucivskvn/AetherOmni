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

"""
KORDA Async Worker Tasks

Pipeline: Stage 1 (Gemini Multimodal OCR) → Stage 2 (Editorial Refinement)
          → Stage 3 (SurrealDB Semantic Chunking + Vector Embeddings)

All task functions receive a `payload` dict (as dispatched by cloud_tasks.enqueue).
The task_handlers.TASK_REGISTRY maps task_name → function.

``tasks_entry`` is the package's orchestration hub and public surface: it
hosts the stage-1 OCR pipeline plus the top-level task entry points, and this
package re-exports its ``__all__`` so ``extractor.tasks.*`` imports keep
resolving. Resolution is lazy (PEP 562 ``__getattr__``): importing the
package stays cheap and safe before Django apps are ready, and each symbol
or submodule is imported on first access. ``_``-private helpers are
intentionally NOT re-exported — tests and callers must import them from
``extractor.tasks.tasks_entry`` (or the owning satellite) directly.
"""

from __future__ import annotations

import importlib
from typing import Any

_SUBMODULES = frozenset(
    {
        "cloud_tasks",
        "stage_results",
        "task_handlers",
        "tasks_entry",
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
        tasks_entry = importlib.import_module("extractor.tasks.tasks_entry")
        if name not in tasks_entry.__all__:
            raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
        value = getattr(tasks_entry, name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    names = set(globals()) | _SUBMODULES
    try:
        tasks_entry = importlib.import_module("extractor.tasks.tasks_entry")
        names.update(tasks_entry.__all__)
    except ImportError:
        pass
    return sorted(names)
