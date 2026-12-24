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
KORDA SurrealDB Audit & Spend-Ledger Adapter

Audit log listing/writing and the monthly spend ledger split out of
``surreal_db.py``. Infrastructure resolves through
``extractor.surreal_db`` at call time to preserve mock.patch semantics.
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, NamedTuple, cast

from extractor.document_record import AuditLogRecord, DocumentRecord
from extractor.surreal.surreal_offline_store import is_offline
from extractor.task_state import AuditActionValue

logger = logging.getLogger(__name__)


def _record_document_spend(
    doc_uuid: str, spend_month: datetime, cost: float, input_tokens: int, output_tokens: int
) -> bool:
    """Atomically record one deleted document's spend, tolerating retry attempts.

    DELETE+CREATE rather than create-if-absent: a retry after additional
    pipeline spend must refresh the row, not silently keep the first flush's
    stale total while the document row survives a rolled-back delete.
    """
    from extractor import surreal_db

    sql = (
        "BEGIN TRANSACTION; "
        "DELETE FROM document_spend_reconciliations WHERE doc_uuid = $doc_uuid; "
        "CREATE document_spend_reconciliations CONTENT { "
        "doc_uuid: $doc_uuid, year: $year, month: $month, cost_usd: $cost_usd, "
        "input_tokens: $input_tokens, output_tokens: $output_tokens "
        "}; COMMIT TRANSACTION;"
    )
    try:
        res = surreal_db.run(
            sql,
            {
                "doc_uuid": doc_uuid,
                "year": spend_month.year,
                "month": spend_month.month,
                "cost_usd": cost,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
            },
        )
        # Statement-level {"status": "ERR"} results do not raise from run();
        # without this check a rejected CREATE reports success and the
        # document's spend is silently dropped before deletion.
        surreal_db.check_surreal_error(res)
    except Exception as exc:
        logger.exception("[Delete] Failed to reconcile document spend: %s", exc)
        return False
    return True


# ── Monthly spend ledger ──────────────────────────────────────────────────────
# IMPORTANT: this ledger tracks NON-DOCUMENT spend only (raw-lane anchor
# extraction, quiz generation, memory distillation, stream/unified responses).
# Document-pipeline spend (OCR/refinement) accumulates on documents.cost_usd and
# is flushed to document_spend_reconciliations on delete — routing document
# work through these helpers would double-count budget spend.


def monthly_spend_ledger_add(year: int, month: int, *, cost_usd: float, input_tokens: int, output_tokens: int) -> bool:
    """Append one NON-DOCUMENT spend event to the monthly ledger (atomic INSERT, no read-modify-write)."""
    from extractor import surreal_db

    # A fresh random event id per logical spend event makes the write
    # idempotent under ambiguous-commit transport retries: the retry re-sends
    # identical params, so the UPSERT collides with itself rather than
    # duplicating the row and double-counting budget spend.
    event_id = uuid.uuid4().hex
    # CONTENT replaces the whole row, so server DEFAULT clauses do not fill
    # omitted fields on UPSERT — recorded_at must be written explicitly.
    sql = (
        "UPSERT type::record('monthly_spend_ledger', $event_id) CONTENT {"
        "year: $year, month: $month, cost_usd: $cost_usd, "
        "input_tokens: $input_tokens, output_tokens: $output_tokens, "
        "recorded_at: time::now()};"
    )
    try:
        res = surreal_db.run(
            sql,
            {
                "event_id": event_id,
                "year": int(year),
                "month": int(month),
                "cost_usd": float(cost_usd),
                "input_tokens": int(input_tokens or 0),
                "output_tokens": int(output_tokens or 0),
            },
        )
        # Same ERR-entry contract as _record_document_spend: a rejected ledger
        # INSERT must report False so the budget total stays honest.
        surreal_db.check_surreal_error(res)
    except Exception as exc:
        logger.exception("[SurrealDB] Failed to append monthly spend ledger entry: %s", exc)
        return False
    return True


def monthly_spend_ledger_total(year: int, month: int) -> dict[str, float] | None:
    """Return summed NON-DOCUMENT ledger totals for a calendar month, or None on failure."""
    from extractor import surreal_db

    sql = (
        "SELECT math::sum(cost_usd) AS cost_usd, math::sum(input_tokens) AS input_tokens, "
        "math::sum(output_tokens) AS output_tokens FROM monthly_spend_ledger "
        "WHERE year = $year AND month = $month GROUP ALL;"
    )
    try:
        rows = surreal_db.first_result(surreal_db.run(sql, {"year": int(year), "month": int(month)}))
    except Exception as exc:
        logger.exception("[SurrealDB] Failed to read monthly spend ledger: %s", exc)
        return None
    if not rows:
        return {"cost_usd": 0.0, "input_tokens": 0.0, "output_tokens": 0.0}
    row = rows[0] if isinstance(rows[0], dict) else {}
    return {
        "cost_usd": float(row.get("cost_usd") or 0.0),
        "input_tokens": float(row.get("input_tokens") or 0.0),
        "output_tokens": float(row.get("output_tokens") or 0.0),
    }


def deleted_document_spend_total(year: int, month: int) -> float | None:
    """Return summed spend of deleted documents for a calendar month.

    Deleted-document spend lives in document_spend_reconciliations so removal
    cannot erase budget consumption. Reconciliation rows whose document is
    still live (flush committed but the delete transaction rolled back) are
    excluded: that spend is already counted by the live-documents leg, and
    counting both would double-charge the monthly budget until the retried
    delete lands. Returns None on failure so callers can fail closed rather
    than under-count the monthly total.
    """
    from extractor import surreal_db

    sql = (
        "SELECT math::sum(cost_usd) AS cost_usd FROM document_spend_reconciliations "
        "WHERE year = $year AND month = $month "
        "AND doc_uuid NOTINSIDE (SELECT VALUE doc_uuid FROM documents) GROUP ALL;"
    )
    try:
        rows = surreal_db.first_result(surreal_db.run(sql, {"year": int(year), "month": int(month)}))
    except Exception as exc:
        logger.exception("[SurrealDB] Failed to read deleted-document spend: %s", exc)
        return None
    if not rows:
        return 0.0
    row = rows[0] if isinstance(rows[0], dict) else {}
    return float(row.get("cost_usd") or 0.0)


def flush_document_cost(doc: DocumentRecord) -> bool:
    """Persist a document's spend before deletion, returning whether deletion is safe."""
    cost = doc.get("cost_usd") or 0.0
    # Attribute spend to the month of last pipeline activity (updated_at),
    # matching the live-spend budget convention (AUD-303): a document created
    # last month but processed this month consumed THIS month's budget, and
    # attributing the flush to created_at would let cross-month deletions
    # escape the current month's total entirely (AUD-394).
    spend_ts = doc.get("updated_at") or doc.get("created_at")
    if cost <= 0:
        return True

    if not spend_ts:
        logger.warning("[SurrealDB] event=surrealdb_missing_created_at")
        return False

    from extractor.utils import parse_datetime as shared_parse_datetime

    if isinstance(spend_ts, datetime | str):
        # The shared parser is the contract point: it normalizes naive stamps
        # to UTC instead of passing them through, keeping offline/live month
        # attribution consistent with every other spend path (round-11 D2).
        spend_at = shared_parse_datetime(spend_ts)
    else:
        logger.warning("[SurrealDB] event=surrealdb_invalid_created_at type=%s", type(spend_ts).__name__)
        return False

    if not spend_at:
        logger.warning("[SurrealDB] event=surrealdb_invalid_created_at type=string")
        return False

    input_tokens = doc.get("input_tokens") or 0
    output_tokens = doc.get("output_tokens") or 0
    if not is_offline():
        doc_uuid = str(doc.get("doc_uuid") or "")
        if not doc_uuid:
            logger.warning("[SurrealDB] event=surrealdb_missing_document_uuid")
            return False
        return _record_document_spend(doc_uuid, spend_at, float(cost), input_tokens, output_tokens)

    from extractor.models import MonthlySpendLog

    try:
        return MonthlySpendLog.add_cost(
            date=spend_at,
            cost=Decimal(str(cost)),
            input_tokens=input_tokens,
            output_tokens=output_tokens,
        )
    except Exception as exc:
        logger.exception("[Delete] Failed to flush cost to MonthlySpendLog in delete_document: %s", exc)
        return False


def list_audit_logs(
    *,
    user_id: str | None = None,
    limit: int = 500,
    cursor_nano: int | None = None,
    cursor_id=None,
) -> list[AuditLogRecord]:
    """Newest-first ``audit_logs`` rows, optionally scoped to a single actor.

    SurrealDB leg only — offline audit reads go through the Django ORM view
    path, matching ``insert_audit_log_row``'s offline early-return.

    ``cursor_nano``/``cursor_id`` paginate backwards in time as a strict
    compound keyset cursor: rows strictly after the cursor position in the
    (timestamp, id) total order, newest-first. Strictness means pages never
    overlap and never lose rows, however large a same-timestamp collision
    group grows. The cursor keys on engine-computed nanosecond epoch integers
    rather than the decoded timestamp object: the client CBOR decoder
    truncates nanoseconds to microseconds, so round-tripping the decoded
    datetime would shrink the cursor below the true boundary row and silently
    drop every unseen row sharing that timestamp (T12-CR1).
    """
    from extractor import surreal_db

    sql = "SELECT *, time::nano(timestamp) AS ts_nano FROM audit_logs"
    params: dict[str, str | int] = {}
    clauses = []
    if user_id is not None:
        clauses.append("user_id = $user_id")
        params["user_id"] = str(user_id)
    if cursor_nano is not None and cursor_id is not None:
        # Strict compound keyset cursor: (timestamp, id) is a total order, so
        # strict inequality paginates without overlap AND without loss — rows
        # sharing one nanosecond timestamp (same-batch writes) cannot stall
        # or repeat pages regardless of collision-group size. Both cursor
        # halves must be type-exact: the id passes through as its typed
        # record-id object, and the timestamp compares as engine-computed
        # nanosecond integers because the client datetime decode truncates
        # to microseconds.
        clauses.append("[time::nano(timestamp), id] < [$cursor_nano, $cursor_id]")
        params["cursor_nano"] = int(cursor_nano)
        params["cursor_id"] = cursor_id
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY timestamp DESC, id DESC LIMIT $limit;"
    params["limit"] = max(1, int(limit))
    return cast(list[AuditLogRecord], surreal_db.first_result(surreal_db.run(sql, params)))


def insert_audit_log_row(
    action: AuditActionValue,
    *,
    user_id: str,
    doc_uuid: str | None = None,
    metadata: dict[str, Any] | None = None,
    ip_address: str = "",
) -> None:
    """Write an audit log entry to SurrealDB."""
    from extractor import surreal_db

    if is_offline():
        # Offline audit persistence is handled by log_audit_event's Django ORM
        # leg; writing here would only produce swallowed failures (AUD-371).
        return
    params = {
        "action": action,
        "user_id": str(user_id),
        "doc_uuid": str(doc_uuid) if doc_uuid is not None else None,
        "metadata": json.dumps(metadata or {}),
        "ip_address": ip_address,
    }
    sql = (
        "UPSERT type::record('audit_logs', $event_id) CONTENT {"
        "  action: $action,"
        "  user_id: $user_id,"
        "  doc_uuid: $doc_uuid,"
        "  metadata: $metadata,"
        "  ip_address: $ip_address,"
        "  timestamp: time::now()"
        "};"
    )
    # Per-event random id: an ambiguous-commit transport retry re-sends
    # identical params and UPSERT-collides rather than duplicating the entry.
    params["event_id"] = uuid.uuid4().hex
    try:
        res = surreal_db.run(sql, params)
        surreal_db.check_surreal_error(res)
    except Exception as exc:
        logger.exception("[SurrealDB] Failed to write audit log for action=%s user=%s: %s", action, user_id, exc)


class MonthlyBudgetEvaluation(NamedTuple):
    """Resolved monthly-budget legs for the spend-cap check."""

    live_spent: Decimal
    deleted_spent: Decimal
    cap: Decimal


class MonthlySpendSnapshot(NamedTuple):
    """Resolved monthly spend legs shared by enforcement and display callers.

    ``complete`` is False when any leg could not be read; enforcement callers
    must fail closed on it rather than treating partial totals as authoritative.
    """

    live_spent: Decimal
    logged_spent: Decimal
    deleted_spent: Decimal
    cap: Decimal
    complete: bool

    @property
    def total_spent(self) -> Decimal:
        """Sum of the live, ledger, and deleted-reconciliation spend legs."""
        return self.live_spent + self.logged_spent + self.deleted_spent

    @property
    def budget_exceeded(self) -> bool:
        """Cap verdict shared by enforcement callers.

        A configured cap of 0 (or less) halts all spend, matching the worker
        gate's halt semantics; otherwise the total must reach the cap.
        """
        return self.cap <= 0 or self.total_spent >= self.cap


def monthly_spend_snapshot(*, now: datetime, offline: bool) -> MonthlySpendSnapshot:
    """Assemble the monthly spend legs once for every budget consumer.

    The worker gate (``llm_gateway.enforce_monthly_budget``), the view
    pre-check (``view_guards.is_budget_exceeded``), and the dashboard budget
    card previously each re-composed live + ledger + deleted-reconciliation
    spend and the cap through different read paths (AUD-394/AUD-402). This is
    the single assembly: the ledger leg always comes from
    ``MonthlySpendLog.total_for_month_detail``; the live/deleted/cap legs come
    from the atomic ``monthly_budget_evaluation`` transaction in production
    and the equivalent ORM reads offline (deleted spend is already flushed
    into the ledger offline, so that leg is zero). ``offline`` is passed by
    the caller so each consumer's ``is_offline`` patch seam keeps working.
    Leg-read failures zero that leg and mark ``complete`` False instead of
    raising — each consumer applies its own fail-open/closed posture.
    """
    from extractor.models import MonthlySpendLog

    first_of_month = datetime(now.year, now.month, 1, tzinfo=UTC)
    logged_spent, logged_complete = MonthlySpendLog.total_for_month_detail(now.year, now.month)
    complete = logged_complete

    if offline:
        live_spent, deleted_spent, cap, offline_complete = _offline_spend_legs(first_of_month, complete)
        return MonthlySpendSnapshot(
            live_spent=live_spent,
            logged_spent=logged_spent,
            deleted_spent=deleted_spent,
            cap=cap,
            complete=offline_complete,
        )

    try:
        from extractor import surreal_db

        evaluation = surreal_db.monthly_budget_evaluation(first_of_month=first_of_month, year=now.year, month=now.month)
        return MonthlySpendSnapshot(
            live_spent=evaluation.live_spent,
            logged_spent=logged_spent,
            deleted_spent=evaluation.deleted_spent,
            cap=evaluation.cap,
            complete=complete,
        )
    except Exception as exc:
        logger.warning("[Budget] Monthly spend evaluation failed; marking snapshot incomplete: %s", exc)
        return MonthlySpendSnapshot(
            live_spent=Decimal(0),
            logged_spent=logged_spent,
            deleted_spent=Decimal(0),
            cap=Decimal("10.0"),
            complete=False,
        )


def _offline_spend_legs(first_of_month: datetime, logged_complete: bool) -> tuple[Decimal, Decimal, Decimal, bool]:
    """ORM spend legs for offline mode; returns (live, deleted, cap, complete)."""
    from django.db.models import Sum

    from extractor.models import SourceDocument, SystemSettings

    complete = logged_complete
    try:
        live_total = SourceDocument.objects.filter(updated_at__gte=first_of_month).aggregate(total=Sum("cost_usd"))[
            "total"
        ]
        live_spent = Decimal(str(live_total or 0))
    except Exception as exc:
        logger.warning("[Budget] Offline live-spend read failed; marking snapshot incomplete: %s", exc)
        live_spent = Decimal(0)
        complete = False
    try:
        settings_obj = SystemSettings.get_or_create_settings()
        raw_cap = settings_obj.monthly_budget_usd
        cap = Decimal(str(10.0 if raw_cap is None else raw_cap))
    except Exception as exc:
        logger.warning("[Budget] Offline cap read failed; marking snapshot incomplete: %s", exc)
        cap = Decimal("10.0")
        complete = False
    # Offline deletes flush spend into MonthlySpendLog at delete time, so the
    # reconciled-deleted leg is always zero in this mode (matches the worker).
    return live_spent, Decimal(0), cap, complete


def monthly_budget_evaluation(*, first_of_month: datetime, year: int, month: int) -> MonthlyBudgetEvaluation:
    """Atomic monthly spend legs plus the configured cap, in one transaction.

    EDGE-03 / Q2: a single SurrealQL transaction keeps the live, deleted,
    and settings reads consistent. Reconciliation rows for still-live
    documents are excluded so their spend is not double-counted alongside
    the live leg — mirrors ``deleted_document_spend_total``. A configured
    cap of 0 is preserved (halts spend); only a missing value defaults to
    10.0. Raises ``RuntimeError`` on a malformed result shape — callers
    must fail closed rather than undercount spend.
    """
    from extractor import surreal_db
    from extractor.utils import format_datetime

    # Reconciliation rows for still-live documents (flush committed but the
    # delete rolled back) are excluded so their spend is not double-counted
    # alongside the live leg — mirrors deleted_document_spend_total.
    transaction_sql = """
    BEGIN TRANSACTION;
    LET $live = (SELECT math::sum(cost_usd) AS total FROM documents WHERE updated_at >= <datetime> $first_of_month GROUP ALL);
    LET $spent = IF array::len($live) > 0 AND $live[0].total != NONE THEN $live[0].total ELSE 0.0 END;
    LET $live_doc_uuids = (SELECT VALUE doc_uuid FROM documents);
    LET $deleted = (SELECT math::sum(cost_usd) AS total FROM document_spend_reconciliations WHERE year = $year AND month = $month AND doc_uuid NOTINSIDE $live_doc_uuids GROUP ALL);
    LET $deleted_spent = IF array::len($deleted) > 0 AND $deleted[0].total != NONE THEN $deleted[0].total ELSE 0.0 END;
    LET $settings = (SELECT monthly_budget_usd FROM system_settings:1);
    LET $cap = IF array::len($settings) > 0 AND $settings[0].monthly_budget_usd != NONE THEN $settings[0].monthly_budget_usd ELSE 10.0 END;
    RETURN { live_spent: $spent, deleted_spent: $deleted_spent, cap: $cap };
    COMMIT TRANSACTION;
    """
    res = surreal_db.last_non_null_result(
        surreal_db.run(
            transaction_sql,
            {"first_of_month": format_datetime(first_of_month), "year": year, "month": month},
        )
    )
    # Fail closed: a malformed result must not silently zero out spend.
    if not isinstance(res, dict) or not {"live_spent", "deleted_spent", "cap"}.issubset(res):
        raise RuntimeError("SurrealDB budget evaluation returned an unexpected result; failing closed.")
    cap_value = res.get("cap")
    return MonthlyBudgetEvaluation(
        live_spent=Decimal(str(res.get("live_spent") or 0.0)),
        deleted_spent=Decimal(str(res.get("deleted_spent") or 0.0)),
        cap=Decimal(str(10.0 if cap_value is None else cap_value)),
    )
