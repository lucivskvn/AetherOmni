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

"""Dashboard stats assembly, document list filtering, and the status JSON API."""

from __future__ import annotations

import datetime
import logging
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Final, TypedDict, cast

from django.contrib.auth.mixins import LoginRequiredMixin
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import render
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.cache import never_cache

import extractor.views.view_common as view_common
from extractor import surreal_db
from extractor.currency import CurrencyDetails, format_localized_cost, get_locale_currency_details
from extractor.document_record import DocumentAggregatesRecord, DocumentRecord
from extractor.documents.document_projection import is_document_owner_or_staff
from extractor.request_utils import is_staff_or_admin
from extractor.surreal.surreal_offline_store import is_offline

if TYPE_CHECKING:
    from extractor.documents.document_projection import DocumentView
    from extractor.models import SourceDocument

logger = logging.getLogger(view_common.VIEWS_LOGGER_NAME)

SNAPSHOT_CAPPED: Final = "snapshot_capped"
# Render and status-poll probe window (displayed rows + 1 detection row). Both
# consumers must read the identical window: the poll-side visible-id set and
# the completeness semantics are exact only while the windows cannot drift.
SNAPSHOT_PROBE_WINDOW: Final = 502
SPEND_READ_INCOMPLETE: Final = "spend_read_incomplete"


class DashboardStats(TypedDict):
    """Complete key set emitted by ``_get_dashboard_stats``.

    ``total=True``: every key is always present; consumers index by the
    literal keys below (or the ``SNAPSHOT_CAPPED``/``SPEND_READ_INCOMPLETE``
    ``Final`` constants) instead of raw strings that fail only at runtime.
    ``docs`` stays ``list[Any]`` because elements are polymorphic wrapped
    records (``SourceDocument`` | ``DocumentView``) consumers duck-type.
    """

    monthly_spent: Decimal
    spend_read_incomplete: bool
    total_spent_usd: Decimal
    prompt_tokens: int
    candidates_tokens: int
    total_tokens_spent: int
    stats_dict: dict[str, int]
    total_pages: int
    budget_cap: Decimal
    budget_exceeded: bool
    percent_spent: int
    formatted_monthly_spent: str
    formatted_total_spent: str
    formatted_budget_cap: str
    currency_details: CurrencyDetails
    docs: list[Any]
    library_docs_count: int
    snapshot_capped: bool


def get_unbounded_doc_aggregates(request: HttpRequest) -> DocumentAggregatesRecord:
    """Spend/token/status aggregates over ALL scoped documents.

    The display snapshot is capped for page weight; stats derived from it
    undercount for heavy users and diverge from the worker budget gate
    (AUD-342). These aggregates query SurrealDB/Django directly instead.
    """

    user = request.user
    staff = is_staff_or_admin(user)
    actor_id = None if staff else view_common.get_request_actor_id(request)

    return surreal_db.get_document_aggregates(user_id=actor_id)


def _get_dashboard_stats(request: HttpRequest, document_limit: int | None = None) -> DashboardStats:
    """
    Calculate and format dashboard statistics shared by DashboardView and
    DocumentStatusAPIView.
    """
    from extractor.models import DocumentStatus

    currency_details = get_locale_currency_details(request)
    now = timezone.now()

    user = request.user
    if is_staff_or_admin(user):
        raw_docs = surreal_db.list_document_statuses(limit=document_limit)
    else:
        raw_docs = surreal_db.list_document_statuses(
            user_id=view_common.get_request_actor_id(request), limit=document_limit
        )
    snapshot_capped = bool(document_limit and len(raw_docs) == document_limit)
    if snapshot_capped:
        raw_docs = raw_docs[:-1]

    user_ids = {d.get("uploaded_by_id") for d in raw_docs if d and d.get("uploaded_by_id")}
    users_map = view_common.build_users_map(user_ids, fallback_user=user)
    docs = [view_common.wrap_surreal_doc(cast(DocumentRecord, d), users_map) for d in raw_docs]

    # Unbounded aggregates: the display snapshot may be capped, but spend,
    # tokens, status counts, and pages must reflect every scoped document so
    # the page agrees with the worker budget gate and the status API (AUD-342).
    agg = get_unbounded_doc_aggregates(request)

    # The budget card consumes the same shared snapshot the worker gate and
    # the is_budget_exceeded pre-check use: live + ledger + deleted spend and
    # the cap resolve in one assembly, so an actor-scoped or divergent-read
    # figure cannot disagree with enforcement (AUD-394/AUD-402). A leg that
    # could not be read flags the total incomplete instead of silently
    # under-reporting.
    snapshot = surreal_db.monthly_spend_snapshot(now=now, offline=is_offline())
    monthly_spent = snapshot.total_spent
    spend_read_incomplete = not snapshot.complete
    budget_cap = snapshot.cap
    budget_exceeded = snapshot.budget_exceeded

    total_spent_usd = agg["total_cost"]
    prompt_tokens = agg["total_in"]
    cand_tokens = agg["total_out"]
    total_tokens_spent = prompt_tokens + cand_tokens

    # Status stats — keys come from the canonical enum, not literal duplicates.
    stats_dict = {status: agg["status_counts"].get(status, 0) for status in DocumentStatus.values}
    # Library-wide document count from the same unbounded aggregate read as the
    # per-status counts: the success-rate numerator (stats.COMPLETED) is
    # unbounded, so a denominator derived from the capped display snapshot
    # could render success rates above 100% for heavy users — and filtered
    # row counts would skew it further (audit round 9 R9-4).
    library_docs_count = sum(int(n) for n in agg["status_counts"].values())

    total_pages = agg["total_pages"]

    # Round-18 BILLING-F4: cap <= 0 is the halt-all-spend state in every
    # enforcement leg, but the division guard rendered the bar at 0% — the
    # exact visual inverse of a triggered cap. Render the halted state it is.
    percent_spent = int((monthly_spent / budget_cap) * 100) if budget_cap > 0 else 100
    if percent_spent > 100:
        percent_spent = 100
    stats_dict["percent_spent"] = percent_spent

    formatted_monthly = format_localized_cost(monthly_spent, currency_details)
    formatted_total_spent = format_localized_cost(total_spent_usd, currency_details)
    formatted_cap = f"${budget_cap:.2f} USD"

    return {
        "monthly_spent": monthly_spent,
        SPEND_READ_INCOMPLETE: spend_read_incomplete,
        "total_spent_usd": total_spent_usd,
        "prompt_tokens": prompt_tokens,
        "candidates_tokens": cand_tokens,
        "total_tokens_spent": total_tokens_spent,
        "stats_dict": stats_dict,
        "total_pages": total_pages,
        "budget_cap": budget_cap,
        "budget_exceeded": budget_exceeded,
        "percent_spent": percent_spent,
        "formatted_monthly_spent": formatted_monthly,
        "formatted_total_spent": formatted_total_spent,
        "formatted_budget_cap": formatted_cap,
        "currency_details": currency_details,
        "docs": docs,
        "library_docs_count": library_docs_count,
        SNAPSHOT_CAPPED: snapshot_capped,
    }


def _document_status_display(document: SourceDocument | DocumentView) -> str:
    """Return the display label for either an ORM document or wrapped SurrealDB record."""
    status_display = getattr(document, "get_status_display", None)
    if callable(status_display):
        return cast(str, status_display())
    return document.status.title() if document.status else "Unknown"


def _filter_dashboard_docs(docs: list[Any], query: str) -> list[Any]:
    if not query:
        return docs
    q = query[:200].lower()

    def _text(value: Any) -> str:
        # SurrealDB fields are schema-less: publication_year et al. can arrive
        # as ints, which would make `q in <int>` raise TypeError and 500 the page.
        return str(value).lower() if value is not None else ""

    return [
        d
        for d in docs
        if q in _text(d.title)
        or q in _text(d.author)
        or q in _text(d.language)
        or q in _text(d.document_type)
        or q in _text(getattr(d, "publisher", ""))
        or q in _text(getattr(d, "publication_year", ""))
        or q in _text(getattr(d, "doi", ""))
    ]


def _sort_dashboard_docs(docs: list[Any], sort_by: str) -> list[Any]:

    allowed_sorts = {
        "name": "title",
        "-name": "-title",
        "cost": "cost_usd",
        "-cost": "-cost_usd",
        "status": "status",
        "-status": "-status",
        "date": "created_at",
        "-date": "-created_at",
    }
    db_sort = allowed_sorts.get(sort_by, "-created_at")
    reverse = db_sort.startswith("-")
    key_name = db_sort.lstrip("-")

    key_map = {
        "title": lambda x: (x.title or x.original_filename or "").lower(),
        "cost_usd": lambda x: float(x.cost_usd),
        "status": lambda x: (x.status or "").lower(),
        "created_at": lambda x: x.created_at or datetime.datetime.min.replace(tzinfo=datetime.UTC),
    }
    sort_key = key_map.get(key_name, lambda x: x.created_at or datetime.datetime.min.replace(tzinfo=datetime.UTC))
    return sorted(docs, key=sort_key, reverse=reverse)


@method_decorator(never_cache, name="dispatch")
class DashboardView(LoginRequiredMixin, View):
    """
    Renders the unified glassmorphic administrative control dashboard.
    Visualizes token spends, success ratios, and displays a complete search bar
    to interact with the SurrealDB HNSW semantic memory.
    """

    def get(self, request: HttpRequest) -> HttpResponse:
        # Probe with limit+1 rows so "exactly at the cap" is not misreported
        # as truncated (AUD-343).
        snapshot_limit = SNAPSHOT_PROBE_WINDOW
        try:
            stats = _get_dashboard_stats(request, document_limit=snapshot_limit)
        except RuntimeError:
            logger.warning("[Dashboard] Knowledge store unreachable; rendering 503 page.")
            return render(request, "extractor/service_unavailable.html", status=503)
        sort_by = request.GET.get("sort_by", "-date")
        docs = _filter_dashboard_docs(stats["docs"], request.GET.get("q", "").strip())
        sorted_docs = _sort_dashboard_docs(docs, sort_by)

        actor_id = view_common.get_request_actor_id(request)
        list_docs = [
            {
                "obj": d,
                # Exportability is the canonical owner-or-staff rule: shared
                # (is_public) rows are visible in the library but not exportable
                # by non-owners, and the UI must make that distinction visible
                # rather than letting users discover it through silent drops.
                "exportable": is_document_owner_or_staff(request.user, actor_id, d, offline=is_offline()),
                **view_common.document_row_display_fields(d, stats["currency_details"]),
            }
            for d in sorted_docs
        ]

        context = {
            "documents": list_docs,
            "stats": stats["stats_dict"],
            "total_docs_count": stats["library_docs_count"],
            "total_pages": stats["total_pages"],
            "total_tokens": stats["total_tokens_spent"],
            "prompt_tokens": stats["prompt_tokens"],
            "candidates_tokens": stats["candidates_tokens"],
            "total_spent_usd": stats["total_spent_usd"],
            "formatted_monthly_spent": stats["formatted_monthly_spent"],
            "formatted_budget_cap": stats["formatted_budget_cap"],
            "budget_exceeded": stats["budget_exceeded"],
            SPEND_READ_INCOMPLETE: stats[SPEND_READ_INCOMPLETE],
            "snapshot_capped": stats[SNAPSHOT_CAPPED],
            "currency_details": stats["currency_details"],
            "sort_by": sort_by,
        }
        return render(request, "extractor/dashboard.html", context)


@method_decorator(never_cache, name="dispatch")
class DocumentStatusAPIView(LoginRequiredMixin, View):
    """
    Fast, lightweight JSON API view returning the status of all active/recent documents,
    along with real-time dashboard statistics (monthly budget spent, token counts, success ratio)
    to enable live dynamic updates without full-page reloads.
    """

    def get(self, request: HttpRequest) -> JsonResponse:
        from extractor.models import DocumentStatus

        # Round-17 DASHPOLL-F1/F7: the poll read carries the same 502-row
        # probe window as the page render. The pre-fix read was UNBOUNDED —
        # every open tab re-serialized the entire scoped corpus every five
        # seconds while the client can only ever render the probe window.
        # Windowed semantics stay exact by construction: the render and the
        # poll share one total ordering (created_at, id), so the window is a
        # prefix — every rendered row is always inside the polled window.
        # documents_complete degrades honestly when capped: absence can then
        # mean slid-out-of-window (a newer upload prepends) rather than
        # deletion, so pruning is correctly suppressed exactly when it is
        # ambiguous — and the probe-window comment below documents why the
        # visible-id slice stays exact regardless.
        try:
            stats = _get_dashboard_stats(request, document_limit=SNAPSHOT_PROBE_WINDOW)
        except RuntimeError:
            logger.warning("[StatusAPI] Knowledge store unreachable; returning 503.")
            return JsonResponse(
                {"error": "The knowledge base is temporarily unavailable. Please try again shortly."}, status=503
            )
        docs = stats["docs"]

        # Round-17 review thread: the windowed read must not exclude the
        # document open on a DETAIL page — that page polls this same endpoint
        # and its document can sit arbitrarily deep in the corpus ordering.
        # The client passes it as detail_doc; union it in through the same
        # authorization primitive the detail view itself uses, so cross-
        # tenant probing resolves exactly as unauthorized as the page would.
        detail_doc_id = (request.GET.get("detail_doc") or "").strip()[:128]
        if detail_doc_id and not any(str(d.uuid) == detail_doc_id or str(d.id) == detail_doc_id for d in docs):
            try:
                authorized = view_common.get_authorized_wrapped_doc(request, detail_doc_id, allow_public=True)
                if authorized.is_authorized and authorized.doc is not None:
                    docs = [*docs, authorized.doc]
            except RuntimeError:
                # The union is best-effort on top of a snapshot that already
                # answered — a flaky point read must not 503 the whole poll.
                logger.warning("[StatusAPI] Detail-doc union read failed for %s; continuing without it.", detail_doc_id)

        # This is a complete, user-scoped snapshot. Clients use absence as deletion.
        docs_list = []
        for d in docs:
            docs_list.append(
                {
                    "id": d.id,
                    "uuid": d.uuid,
                    "status": d.status,
                    "status_display": _document_status_display(d),
                    "title": d.title,
                    "cost_usd": float(round(d.cost_usd, 6)),
                    **view_common.document_row_display_fields(d, stats["currency_details"]),
                    "input_tokens": d.input_tokens,
                    "output_tokens": d.output_tokens,
                    "language": d.language or "Unknown",
                    "author": d.author or "Unknown",
                    "page_count": d.page_count or 0,
                }
            )

        # 501 = the DashboardView probe's displayed rows when capped (probe of
        # 502 with the limit+1 detection row dropped). Both reads share one
        # query construction whose ordering is total (created_at then id), so
        # prefix membership is exact by construction — boundary ties cannot
        # diverge between the limited and unbounded shapes.
        _probe_window_id_set = {str(d.id) for d in docs[:501]}
        data = {
            "documents": docs_list,
            "documents_complete": not stats[SNAPSHOT_CAPPED],
            SNAPSHOT_CAPPED: stats[SNAPSHOT_CAPPED],
            # Ids of every row the render would show — never a narrower slice:
            # the poll uses them to decide whether a newly appeared document
            # belongs in the visible table, and a cap here silently excluded
            # rows 51+ from ever triggering their render reload (R9-4).
            # Renderability is exact, not approximate: the server render can
            # only show rows inside its 502-row probe window (501 displayed
            # when capped), so ids beyond the probe window must not claim
            # renderability — a beyond-window arrival otherwise triggers a
            # reload that renders nothing new, once per session per heavy
            # user (round-10 audit). The shared query orders totally
            # (created_at then id), so the unbounded snapshot's first 501
            # rows ARE the render window; user sort/filter rearranges inside
            # it but cannot pull outside rows into renderability.
            "dashboard_document_ids": [
                str(d.id)
                for d in _sort_dashboard_docs(
                    _filter_dashboard_docs(docs, request.GET.get("q", "").strip()),
                    request.GET.get("sort_by", "-date"),
                )
                if str(d.id) in _probe_window_id_set
            ],
            "stats": {
                **{status: stats["stats_dict"].get(status, 0) for status in DocumentStatus.values},
                "percent_spent": stats["percent_spent"],
                "total_docs_count": stats["library_docs_count"],
                "total_pages": stats["total_pages"],
                "total_tokens": stats["total_tokens_spent"],
                "prompt_tokens": stats["prompt_tokens"],
                "candidates_tokens": stats["candidates_tokens"],
                "monthly_spent": float(round(stats["monthly_spent"], 6)),
                "formatted_monthly_spent": stats["formatted_monthly_spent"],
                "formatted_total_spent": stats["formatted_total_spent"],
                "formatted_budget_cap": stats["formatted_budget_cap"],
                "budget_exceeded": stats["budget_exceeded"],
                SPEND_READ_INCOMPLETE: stats[SPEND_READ_INCOMPLETE],
            },
        }
        return JsonResponse(data)
