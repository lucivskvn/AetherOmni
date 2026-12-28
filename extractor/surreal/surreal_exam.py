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

"""Exam session store: SurrealDB-backed quiz/exam record persistence."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final, TypedDict, cast

from extractor.document_record import AnchorRecord, AttemptRecord, ExamItemRecord
from extractor.provenance_state import GCS_STATUS_ACTIVE
from extractor.surreal import surreal_offline_store
from extractor.surreal.surreal_offline_store import is_offline

# ── KORDA Lane 2: Quiz Studio & FSRS Attempt Persistence ─────────────────────

FIELD_FSRS_DIFFICULTY = "fsrs_difficulty"

# Canonical quiz difficulty vocabulary — shared by generation (quiz_studio)
# and persistence/query filtering in this module.
SUPPORTED_DIFFICULTIES = ("Easy", "Medium", "Hard")
FIELD_DISTRACTOR_RATIONALES: Final = "distractor_rationales"


class GeneratedExamItemRaw(TypedDict, total=False):
    """Untrusted LLM-generated exam item wire shape (quiz prompt contract)."""

    topic: str
    difficulty: str
    item_format: str
    stem: str
    choices: list[str]
    correct_answer: str | list[str]
    hint: str
    distractor_rationales: dict[str, str]
    anchor_ids: list[str]


@dataclass(frozen=True)
class ExamAttempt:
    """Payload for record_attempt: one graded exam-item response in a session."""

    attempt_id: str
    session_id: str
    item_id: str
    owner_id: str
    is_correct: bool
    rating: int = 3
    response_ms: int = 0


def _normalize_exam_item_payload(item: ExamItemRecord) -> ExamItemRecord:
    normalized: ExamItemRecord = {
        "item_id": str(item["item_id"]),
        "topic": str(item.get("topic") or ""),
        "difficulty": str(item.get("difficulty") or "Medium"),
        "item_format": str(item.get("item_format") or "MCQ"),
        "stem": str(item.get("stem") or ""),
        "choices": list(item.get("choices") or []),
        "correct_answer": item.get("correct_answer"),
        "hint": str(item.get("hint") or ""),
        "distractor_rationales": cast("dict[str, str]", item.get(FIELD_DISTRACTOR_RATIONALES) or {}),
        "anchor_ids": list(item.get("anchor_ids") or []),
    }
    return normalized


def _offline_attributed_crystal_ids(owner_id: str, unique_crystal_ids: list[str], item_anchors: set[str]) -> list[str]:
    """Evidence-derived attribution for the offline mirror: an item links only
    to owned crystals whose anchor set intersects the item's own anchor_ids —
    parity with the Surreal leg's intersection semantics."""
    attributed: list[str] = []
    for cid in unique_crystal_ids:
        crow = surreal_offline_store.offline_korda_crystals.get(cid) or {}
        if str(crow.get("owner_id") or "") != str(owner_id):
            continue
        crystal_anchors = {str(a) for a in (crow.get("anchor_ids") or []) if a}
        if crystal_anchors & item_anchors:
            attributed.append(cid)
    return attributed


def save_exam_items(owner_id: str, items: list[ExamItemRecord], *, crystal_ids: list[str] | None = None) -> int:
    """Persist generated exam_item records and RELATE tests->crystal edges in a single transaction."""
    from extractor import surreal_db

    if not items:
        return 0

    normalized = [_normalize_exam_item_payload(item) for item in items]
    # RELATION tables do not dedupe (in, out) pairs, so crystal_ids must be
    # unique up front and existing tests edges are cleared before re-relating.
    unique_crystal_ids = [str(c) for c in dict.fromkeys(crystal_ids or [])]

    if is_offline():
        for entry in normalized:
            existing = surreal_offline_store.offline_korda_exam_items.get(str(entry["item_id"])) or {}
            item_anchors = {str(a) for a in (entry.get("anchor_ids") or []) if a}
            attributed = _offline_attributed_crystal_ids(str(owner_id), unique_crystal_ids, item_anchors)
            surreal_offline_store.offline_korda_exam_items[str(entry["item_id"])] = cast(
                ExamItemRecord,
                {
                    **existing,
                    **entry,
                    "owner_id": str(owner_id),
                    "crystal_ids": attributed,
                    "fsrs_stability": float(cast(float, existing.get("fsrs_stability")) or 1.0),
                    "fsrs_difficulty": float(cast(float, existing.get(FIELD_FSRS_DIFFICULTY)) or 5.0),
                },
            )
        return len(normalized)

    # Attribution semantics: an item tests exactly the crystals whose evidence
    # base intersects the item's own anchor_ids. The prior cartesian RELATE
    # linked every item to every input crystal — corrupted attribution for any
    # consumer of the tests edge — and the per-crystal DELETE could never
    # clear edges to crystals absent from the current generation, so stale
    # edges accumulated permanently.
    sql = """
    BEGIN TRANSACTION;
    LET $owned_crystals = (SELECT crystal_id, ->grounded_in->anchor.anchor_id AS anchor_ids FROM crystal WHERE owner_id = $owner_id AND crystal_id INSIDE $crystal_ids);
    FOR $it IN $items {
        LET $e = type::record("exam_item", $it.item_id);
        UPSERT $e MERGE {
            item_id: $it.item_id,
            owner_id: $owner_id,
            topic: $it.topic,
            difficulty: $it.difficulty,
            item_format: $it.item_format,
            stem: $it.stem,
            choices: $it.choices,
            correct_answer: $it.correct_answer,
            hint: $it.hint,
            distractor_rationales: $it.distractor_rationales,
            anchor_ids: $it.anchor_ids
        };
        DELETE tests WHERE in = $e;
        FOR $crow IN $owned_crystals {
            IF array::len(array::intersect($it.anchor_ids, $crow.anchor_ids)) > 0 {
                LET $c = type::record("crystal", $crow.crystal_id);
                RELATE $e->tests->$c;
            };
        };
    };
    COMMIT TRANSACTION;
    """
    # Concurrent quiz generations for overlapping item ids collide on the
    # exam_item UPSERTs; the write is convergent (same content, same ids), so
    # snapshot-conflict retry turns a spurious 503 into silent convergence.
    surreal_db.execute_write_transaction(
        sql,
        {
            "owner_id": str(owner_id),
            "items": normalized,
            "crystal_ids": unique_crystal_ids,
        },
    )
    return len(normalized)


def _list_exam_items_offline(owner_id: str, difficulty: str | None, due_only: bool, k_limit: int) -> list[Any]:
    """Offline mirror of the live exam-item query, including the ordering.

    Round-16 HARNES-H5a: the live query orders fsrs_due_at ASC — the offline
    leg returned insertion order, so over-limit slices served the wrong
    subset and due-first prioritization was untestable offline. NONE-due
    rows sort first in both legs (never-scheduled items are the most due).
    """
    now_dt = datetime.now(UTC)
    all_rows = [
        it
        for it in surreal_offline_store.offline_korda_exam_items.values()
        if it.get("owner_id") == str(owner_id)
        and (not difficulty or difficulty not in SUPPORTED_DIFFICULTIES or it.get("difficulty") == difficulty)
    ]

    def _due_key(item: Any) -> tuple[int, Any]:
        due_at = item.get("fsrs_due_at")
        if isinstance(due_at, datetime):
            return (1, due_at)
        return (0, datetime.min.replace(tzinfo=UTC))

    all_rows.sort(key=_due_key)
    if not due_only:
        return all_rows[:k_limit]
    due_rows = [
        it
        for it in all_rows
        if (due_at := it.get("fsrs_due_at")) is None or (isinstance(due_at, datetime) and due_at <= now_dt)
    ]
    if due_rows:
        return due_rows[:k_limit]
    return all_rows[:k_limit]


def list_exam_items(
    owner_id: str,
    *,
    difficulty: str | None = None,
    due_only: bool = True,
    limit: int = 50,
) -> list[ExamItemRecord]:
    """Fetch persistent exam items for an owner (zero LLM cost on retakes), prioritizing FSRS due items."""
    from extractor import surreal_db

    k_limit = max(1, min(int(limit), 200))
    if is_offline():
        return _list_exam_items_offline(owner_id, difficulty, due_only, k_limit)
    params: dict[str, Any] = {"owner_id": str(owner_id), "limit": k_limit}
    diff_clause = ""
    if difficulty and difficulty in SUPPORTED_DIFFICULTIES:
        diff_clause = " AND difficulty = $difficulty"
        params["difficulty"] = difficulty
    due_clause = " AND (fsrs_due_at == NONE OR fsrs_due_at <= time::now())" if due_only else ""
    sql = (
        f"SELECT * FROM exam_item WHERE owner_id = $owner_id{diff_clause}{due_clause} "  # nosec B608 # noqa: S608 -- static clauses
        "ORDER BY fsrs_due_at ASC LIMIT $limit;"
    )
    rows = surreal_db.first_result(surreal_db.run(sql, params))
    if not rows and due_only:
        fallback_sql = (
            f"SELECT * FROM exam_item WHERE owner_id = $owner_id{diff_clause} "  # nosec B608 # noqa: S608 -- static clause
            "ORDER BY fsrs_due_at ASC LIMIT $limit;"
        )
        rows = surreal_db.first_result(surreal_db.run(fallback_sql, params))
    return cast(list[ExamItemRecord], rows)


def get_exam_items_by_ids(owner_id: str, item_ids: list[str]) -> list[ExamItemRecord]:
    """Fetch specific owner-scoped exam items by ID for session-accurate grading."""
    from extractor import surreal_db

    if not item_ids:
        return []
    wanted = {str(i) for i in item_ids}
    if is_offline():
        return [
            it
            for it in surreal_offline_store.offline_korda_exam_items.values()
            if it.get("owner_id") == str(owner_id) and str(it.get("item_id")) in wanted
        ]
    sql = "SELECT * FROM exam_item WHERE owner_id = $owner_id AND item_id INSIDE $item_ids;"
    return cast(
        list[ExamItemRecord],
        surreal_db.first_result(surreal_db.run(sql, {"owner_id": str(owner_id), "item_ids": list(wanted)})),
    )


def get_exam_items_with_anchor_map(
    owner_id: str, item_ids: list[str]
) -> tuple[list[ExamItemRecord], dict[str, AnchorRecord]]:
    """Fetch owner-scoped exam items plus the enriched anchor map they ground on.

    Keeps the anchor-id collection and batch fetch inside the store boundary so
    callers receive ready-to-grade records instead of orchestrating raw
    ``anchor_ids`` joins themselves.
    """
    items = get_exam_items_by_ids(owner_id, item_ids)
    anchor_ids = list({aid for item in items for aid in (item.get("anchor_ids") or []) if aid})
    return items, get_anchors_by_ids(owner_id, anchor_ids)


def _apply_offline_fsrs(
    item: ExamItemRecord,
    *,
    is_correct: bool,
    rating: int,
    base_stability: float | None = None,
    base_difficulty: float | None = None,
    increment_reps: bool = True,
) -> None:

    stability = float(
        base_stability if base_stability is not None else (cast(float, item.get("fsrs_stability")) or 1.0)
    )
    difficulty = float(
        base_difficulty if base_difficulty is not None else (cast(float, item.get(FIELD_FSRS_DIFFICULTY)) or 5.0)
    )
    passed = bool(is_correct) and rating >= 2
    next_stability = min(stability * (1.2 + (rating * 0.35)), 365.0) if passed else max(stability * 0.5, 0.5)
    next_difficulty = max(difficulty - 0.3, 1.0) if passed else min(difficulty + 0.8, 10.0)
    interval_days = max(_round_half_up(next_stability), 1)
    item["fsrs_stability"] = next_stability
    item["fsrs_difficulty"] = next_difficulty
    if increment_reps:
        item["fsrs_reps"] = int(item.get("fsrs_reps") or 0) + 1
    item["fsrs_due_at"] = datetime.now(UTC) + timedelta(days=interval_days)


def _round_half_up(value: float) -> int:
    """Mirror SurrealDB math::round exactly: half away from zero.

    Engine-probed on surreal 3.3.5 (math::round(2.5) = 3). Python's round()
    is banker's rounding (round(2.5) = 2), which would diverge the offline
    mirror from production scheduling at exact .5 stability boundaries.
    Stability is always positive, so half-up equals half-away-from-zero here.
    """
    return math.floor(value + 0.5)


def _record_attempt_offline(
    *,
    attempt_id: str,
    session_id: str,
    item_id: str,
    owner_id: str,
    is_correct: bool,
    safe_rating: int,
    safe_ms: int,
) -> bool:
    """Offline parity leg of record_attempt.

    Mirrors the Surreal transaction: the attempt is only recorded when the
    item exists and belongs to the owner ($owned_item != NONE), and the
    (session_id, item_id, owner_id) dedup check runs unconditionally — an
    empty session_id still participates in idempotency there. The attempt
    record id is globally unique, so a duplicate attempt_id rejects the write
    even across sessions/items/owners — the online CREATE fails the
    transaction and the collision catch returns the same not-created False
    rather than persisting a second row.
    """
    item = surreal_offline_store.offline_korda_exam_items.get(str(item_id))
    if not item or item.get("owner_id") != str(owner_id):
        return False
    if any(
        a.get("session_id") == session_id and a.get("item_id") == item_id and a.get("owner_id") == str(owner_id)
        for a in surreal_offline_store.offline_korda_attempts
    ):
        return False
    if any(a.get("attempt_id") == attempt_id for a in surreal_offline_store.offline_korda_attempts):
        return False
    pre_stab = float(cast(float, item.get("fsrs_stability")) or 1.0)
    pre_diff = float(cast(float, item.get(FIELD_FSRS_DIFFICULTY)) or 5.0)
    surreal_offline_store.offline_korda_attempts.append(
        {
            "attempt_id": attempt_id,
            "session_id": session_id,
            "item_id": item_id,
            "owner_id": str(owner_id),
            "is_correct": bool(is_correct),
            "rating": safe_rating,
            "response_ms": safe_ms,
            "pre_stability": pre_stab,
            "pre_difficulty": pre_diff,
        }
    )
    _apply_offline_fsrs(item, is_correct=bool(is_correct), rating=safe_rating)
    return True


def record_attempt(attempt: ExamAttempt) -> bool:
    """Record an exam attempt idempotently; SurrealDB evt_attempt_fsrs_update updates FSRS automatically."""
    from extractor import surreal_db

    attempt_id = attempt.attempt_id
    session_id = attempt.session_id
    item_id = attempt.item_id
    owner_id = attempt.owner_id
    is_correct = attempt.is_correct
    rating = attempt.rating
    response_ms = attempt.response_ms
    safe_rating = max(1, min(int(rating), 4))
    safe_ms = max(0, int(response_ms))
    if is_offline():
        return _record_attempt_offline(
            attempt_id=attempt_id,
            session_id=session_id,
            item_id=item_id,
            owner_id=owner_id,
            is_correct=is_correct,
            safe_rating=safe_rating,
            safe_ms=safe_ms,
        )
    sql = """
    BEGIN TRANSACTION;
    LET $owned_item = (SELECT fsrs_stability, fsrs_difficulty FROM exam_item WHERE item_id = $item_id AND owner_id = $owner_id LIMIT 1)[0];
    LET $existing = (SELECT VALUE attempt_id FROM attempt WHERE session_id = $session_id AND item_id = $item_id AND owner_id = $owner_id LIMIT 1)[0];
    IF $owned_item != NONE AND $existing == NONE {
        CREATE type::record("attempt", $attempt_id) CONTENT {
            attempt_id: $attempt_id,
            session_id: $session_id,
            item_id: $item_id,
            owner_id: $owner_id,
            is_correct: $is_correct,
            rating: $rating,
            response_ms: $response_ms,
            pre_stability: $owned_item.fsrs_stability,
            pre_difficulty: $owned_item.fsrs_difficulty
        };
        LET $a = type::record("attempt", $attempt_id);
        LET $e = type::record("exam_item", $item_id);
        RELATE $a->attempted_on->$e;
    };
    RETURN $owned_item != NONE AND $existing == NONE;
    COMMIT TRANSACTION;
    """
    try:
        res = surreal_db.execute_write_transaction(
            sql,
            {
                "attempt_id": attempt_id,
                "session_id": session_id,
                "item_id": item_id,
                "owner_id": str(owner_id),
                "is_correct": bool(is_correct),
                "rating": safe_rating,
                "response_ms": safe_ms,
            },
        )
    except RuntimeError as exc:
        detail = str(exc).lower()
        is_race_signature = "record" in detail and "already exists" in detail
        if "idx_attempt_session_item" in detail or is_race_signature:
            # A concurrent duplicate submission lost the create race. Because
            # attempt_id is deterministic per (owner, session, item) and the
            # unique index covers the same key, the conflicting row is this
            # exact logical attempt — the correct outcome is idempotent
            # dedupe (not created here), not a 503 for a benign double-click
            # or bfcache resubmission race.
            return False
        raise
    return bool(surreal_db.last_non_null_result(res))


def _offline_update_attempt_rating(
    *, session_id: str, item_id: str, owner_id: str, rating: int
) -> AttemptRecord | None:
    target_idx = None
    latest_idx = None
    for idx, att in enumerate(surreal_offline_store.offline_korda_attempts):
        if att.get("owner_id") != owner_id or att.get("item_id") != item_id:
            continue
        latest_idx = idx
        if att.get("session_id") == session_id:
            target_idx = idx
    if target_idx is None or latest_idx != target_idx:
        return None
    att = surreal_offline_store.offline_korda_attempts[target_idx]
    att["rating"] = rating
    item = surreal_offline_store.offline_korda_exam_items.get(str(item_id))
    if item and item.get("owner_id") == owner_id:
        _apply_offline_fsrs(
            item,
            is_correct=bool(att.get("is_correct")),
            rating=rating,
            base_stability=att.get("pre_stability"),
            base_difficulty=att.get("pre_difficulty"),
            increment_reps=False,
        )
    return att


def update_attempt_rating(*, session_id: str, item_id: str, owner_id: str, rating: int) -> AttemptRecord | None:
    """Update an existing session attempt's FSRS self-rating (1=Again..4=Easy).

    Returns the updated attempt row, or None when no attempt matches
    (missing record or owner mismatch).
    """
    from extractor import surreal_db

    safe_rating = max(1, min(int(rating), 4))
    if is_offline():
        return _offline_update_attempt_rating(
            session_id=session_id,
            item_id=item_id,
            owner_id=str(owner_id),
            rating=safe_rating,
        )
    sql = """
    UPDATE attempt SET rating = $rating
    WHERE attempt_id = (
        SELECT VALUE attempt_id FROM attempt
        WHERE owner_id = $owner_id AND item_id = $item_id
        ORDER BY submitted_at DESC, attempt_id DESC LIMIT 1
    )[0]
    AND session_id = $session_id AND item_id = $item_id AND owner_id = $owner_id
    RETURN AFTER;
    """
    res = surreal_db.execute_write_transaction(
        sql,
        {
            "session_id": session_id,
            "item_id": item_id,
            "owner_id": str(owner_id),
            "rating": safe_rating,
        },
    )
    rows = surreal_db.first_result(res)
    return cast(AttemptRecord, rows[0]) if rows else None


def _offline_attempt_session_exists(*, session_id: str, item_id: str, owner_id: str) -> bool:
    return any(
        att.get("session_id") == session_id and att.get("item_id") == item_id and att.get("owner_id") == str(owner_id)
        for att in surreal_offline_store.offline_korda_attempts
    )


def _offline_get_session_attempt(*, session_id: str, item_id: str, owner_id: str) -> AttemptRecord | None:
    for att in surreal_offline_store.offline_korda_attempts:
        if (
            att.get("session_id") == session_id
            and att.get("item_id") == item_id
            and att.get("owner_id") == str(owner_id)
        ):
            return cast(AttemptRecord, att)
    return None


def get_session_attempt(*, session_id: str, item_id: str, owner_id: str) -> AttemptRecord | None:
    """Fetch the single attempt row for a (session, item, owner) triple.

    The write path dedupes on exactly this triple, so at most one row can
    ever match; the reader exists so grading can report the durably persisted
    outcome rather than a recomputation the store refused to record.
    """
    from extractor import surreal_db

    if is_offline():
        return _offline_get_session_attempt(session_id=session_id, item_id=item_id, owner_id=str(owner_id))
    sql = """
    SELECT * FROM attempt
    WHERE session_id = $session_id AND item_id = $item_id AND owner_id = $owner_id
    LIMIT 1;
    """
    res = surreal_db.run(
        sql,
        {
            "session_id": session_id,
            "item_id": item_id,
            "owner_id": str(owner_id),
        },
    )
    surreal_db.check_surreal_error(res)
    rows = surreal_db.first_result(res)
    return cast(AttemptRecord, rows[0]) if rows else None


def attempt_session_exists(*, session_id: str, item_id: str, owner_id: str) -> bool:
    """Return True when an attempt row exists for this session/item/owner.

    Unlike update_attempt_rating, this also matches superseded attempts that
    are no longer the latest for the item, letting callers distinguish
    "missing" (404) from "superseded" (409) outcomes.
    """
    from extractor import surreal_db

    if is_offline():
        return _offline_attempt_session_exists(session_id=session_id, item_id=item_id, owner_id=str(owner_id))
    sql = """
    RETURN (SELECT VALUE attempt_id FROM attempt
            WHERE session_id = $session_id AND item_id = $item_id AND owner_id = $owner_id
            LIMIT 1)[0] != NONE;
    """
    res = surreal_db.run(
        sql,
        {
            "session_id": session_id,
            "item_id": item_id,
            "owner_id": str(owner_id),
        },
    )
    surreal_db.check_surreal_error(res)
    return bool(surreal_db.last_non_null_result(res))


def _offline_get_anchors_by_ids(owner_id: str, anchor_ids: list[str]) -> dict[str, AnchorRecord]:

    anchors_map: dict[str, AnchorRecord] = {}
    for aid in anchor_ids:
        anc = surreal_offline_store.offline_korda_anchors.get(str(aid))
        if not anc or anc.get("owner_id") != str(owner_id):
            continue
        enriched = cast(AnchorRecord, dict(anc))
        src = surreal_offline_store.offline_korda_sources.get(str(anc.get("source_id") or ""))
        if src:
            enriched.setdefault("gcs_uri", src.get("gcs_uri", ""))
            enriched.setdefault("gcs_status", src.get("gcs_status", GCS_STATUS_ACTIVE))
            enriched.setdefault("sha256", src.get("sha256", ""))
            enriched.setdefault("gcs_generation", src.get("gcs_generation"))
            enriched.setdefault("source_title", src.get("title", ""))
        anchors_map[str(aid)] = enriched
    return anchors_map


def get_anchors_by_ids(owner_id: str, anchor_ids: list[str]) -> dict[str, AnchorRecord]:
    """Fetch anchor evidence records enriched with parent source GCS/Tombstone metadata."""
    from extractor import surreal_db

    if not anchor_ids:
        return {}
    if is_offline():
        return _offline_get_anchors_by_ids(owner_id, anchor_ids)
    sql = "SELECT * FROM anchor WHERE owner_id = $owner_id AND anchor_id INSIDE $anchor_ids;"
    rows = surreal_db.first_result(surreal_db.run(sql, {"owner_id": str(owner_id), "anchor_ids": list(anchor_ids)}))
    anchors_map: dict[str, AnchorRecord] = {
        str(r["anchor_id"]): cast(AnchorRecord, r) for r in rows if isinstance(r, dict) and r.get("anchor_id")
    }
    source_ids = list({str(r.get("source_id")) for r in anchors_map.values() if r.get("source_id")})
    if not source_ids:
        return anchors_map
    src_sql = (
        "SELECT source_id, gcs_uri, gcs_status, sha256, gcs_generation, title AS source_title "
        "FROM source WHERE owner_id = $owner_id AND source_id INSIDE $source_ids;"
    )
    src_rows = surreal_db.first_result(surreal_db.run(src_sql, {"owner_id": str(owner_id), "source_ids": source_ids}))
    src_map = {str(s["source_id"]): s for s in src_rows if isinstance(s, dict) and s.get("source_id")}
    for anc in anchors_map.values():
        src = src_map.get(str(anc.get("source_id") or ""))
        if src:
            anc.setdefault("gcs_uri", src.get("gcs_uri", ""))
            anc.setdefault("gcs_status", src.get("gcs_status", GCS_STATUS_ACTIVE))
            anc.setdefault("sha256", src.get("sha256", ""))
            anc.setdefault("gcs_generation", src.get("gcs_generation"))
            anc.setdefault("source_title", src.get("source_title", ""))
    return anchors_map
