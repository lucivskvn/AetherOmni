"""Offline-mode SurrealDB backing stores.

Dependency-free leaf owning the in-memory dicts/lists that back
``SURREALDB_OFFLINE`` behavior. Satellites import this module directly so
offline state has an explicit boundary instead of living as private mutable
globals on the surreal_db connection facade. The ``_test_`` prefix was a
misnomer: these stores back the offline backend, not only test seams.
"""

from __future__ import annotations

from typing import Any


def is_offline() -> bool:
    """Single predicate for offline backend mode.

    Reads Django settings lazily so ``override_settings`` in tests and
    runtime flag flips are honored at call time.
    """
    from django.conf import settings

    return bool(getattr(settings, "SURREALDB_OFFLINE", False))


offline_chunks: dict[str, list[dict]] = {}
offline_korda_sources: dict[str, dict[str, Any]] = {}
offline_korda_anchors: dict[str, dict[str, Any]] = {}
offline_korda_crystals: dict[str, dict[str, Any]] = {}
offline_korda_exam_items: dict[str, dict[str, Any]] = {}
offline_korda_attempts: list[dict[str, Any]] = []


def clear_all() -> None:
    """Empty every offline store (used by full-memory purge paths)."""
    offline_chunks.clear()
    offline_korda_sources.clear()
    offline_korda_anchors.clear()
    offline_korda_crystals.clear()
    offline_korda_exam_items.clear()
    offline_korda_attempts.clear()
