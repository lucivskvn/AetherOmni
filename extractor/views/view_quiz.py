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

"""Quiz studio views: crystal-grounded generation and markdown export."""

from __future__ import annotations

import hashlib
import json
import logging
import zipfile
from io import BytesIO
from typing import Any

from django.contrib.auth.mixins import LoginRequiredMixin
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.cache import never_cache
from django.views.generic import TemplateView as _TemplateView

import extractor.views.view_common as view_common
import extractor.views.view_guards as view_guards
from extractor import surreal_db
from extractor.document_record import CrystalRecord
from extractor.llm import llm_gateway
from extractor.provenance_state import CRYSTAL_STATUS_VERIFIED

logger = logging.getLogger(view_common.VIEWS_LOGGER_NAME)

CONTENT_DISPOSITION_ATTACHMENT = "attachment"


def _apply_markdown_download_headers(resp: HttpResponse, filename: str) -> HttpResponse:
    resp["Content-Disposition"] = f'{CONTENT_DISPOSITION_ATTACHMENT}; filename="{filename}"'
    resp["X-Content-Type-Options"] = "nosniff"
    resp["Cache-Control"] = "private, no-store, no-transform"
    return resp


def _load_quiz_crystals(actor_id: str, body: dict[str, Any]) -> list[CrystalRecord]:
    """Return verified, anchor-grounded crystals for quiz generation.

    Client-supplied ad-hoc crystals are intentionally not accepted: quiz items
    must be grounded in notebook evidence, and ``create_crystal_with_provenance``
    only grants ``verified`` status to crystals with owned active anchors
    (AUD-434). Ungrounded items would persist into the FSRS queue with empty
    ``anchor_ids`` and no ``tests`` edges.
    """

    doc_slug = str(body.get("doc_slug") or "").strip()[:120] or None
    raw_cids = body.get("crystal_ids")
    selected_ids = raw_cids if isinstance(raw_cids, list) and raw_cids else None
    if selected_ids:
        # Fetch the explicit id set directly: a top-N recency scan + intersect
        # drops valid selected crystals that aged past the window, producing a
        # false "No matching verified crystals selected" rejection. The view
        # still intersects in Python — the selection contract must hold even
        # if the accessor's filter behavior ever drifts.
        wanted = [str(c) for c in selected_ids[:50] if c]
        crystals = surreal_db.list_crystals_for_user(actor_id, doc_slug=doc_slug, crystal_ids=wanted)
        wanted_set = set(wanted)
        return [c for c in crystals if str(c.get("crystal_id") or "") in wanted_set][:20]
    crystals = surreal_db.list_crystals_for_user(actor_id, doc_slug=doc_slug, limit=50)
    return crystals[:20]


def _no_verified_crystals_response(body: dict[str, Any]) -> JsonResponse:
    raw_cids = body.get("crystal_ids")
    if isinstance(raw_cids, list) and raw_cids:
        return JsonResponse({"error": "No matching verified crystals selected."}, status=400)
    return JsonResponse({"error": "No verified crystals available for quiz generation."}, status=400)


def _rate_limit_key(prefix: str, request: HttpRequest) -> str:
    """Per-actor quiz rate-limit key. Data namespacing legitimately resolves ""
    for actor-less sessions (AUD-377), but rate-limit identity must not: every
    actor-less session sharing one bucket couples their availability — one noisy
    session consumes the ceiling for all of them (mirrors the RAG gate)."""
    actor_id = view_common.get_request_actor_id(request)
    return f"{prefix}:{actor_id or f'pk-{request.user.pk}'}"


class StrictLibrarianAPIView(LoginRequiredMixin, View):
    """Zero-LLM Strict Librarian Mode returning verbatim anchors + deterministic coordinates."""

    def post(self, request: HttpRequest) -> JsonResponse:
        from extractor.rag import strict_librarian

        body, err = view_common.parse_json_dict_body(request)
        if err is not None:
            return err
        if body is None:
            return JsonResponse({"error": view_common.ERR_INVALID_JSON_PAYLOAD}, status=400)

        query = str(body.get("query") or "").strip()[:1000]
        if not query:
            return JsonResponse({"error": "Query is required."}, status=400)

        limit = view_common.parse_positive_int(body.get("limit"), default=10, min_val=1, max_val=30)
        if limit is None:
            return JsonResponse({"error": "Invalid limit."}, status=400)
        doc_slug = str(body.get("doc_slug") or "").strip()[:120] or None

        _budget = view_common.budget_gate_verdict(request.user)
        if _budget:
            return JsonResponse(
                {
                    "error": (
                        "Usage accounting is temporarily unreachable, so paid generation is paused as a precaution — this is a store outage, not your budget. Please retry shortly."
                        if _budget.unreadable
                        else "Monthly AI budget has been reached. Intelligent search is paused until the budget resets."
                    )
                },
                status=402,
            )

        actor_id = view_common.get_request_actor_id(request)
        # The "Zero-LLM" label describes generation, not spend: the search
        # embeds the query through the paid provider path, so the budget gate
        # above is mandatory, and actor-less sessions must not share one
        # rate-limit bucket (mirrors the RAG gate's pk- fallback, AUD-377).
        rl_key = _rate_limit_key("librarian", request)
        if not view_common.consume_distributed_rate_limit_slot(
            surreal_key=rl_key, cache_key=rl_key, max_requests=30, window_seconds=60
        ):
            return JsonResponse({"error": view_common.ERR_RATE_LIMIT}, status=429)

        try:
            return JsonResponse(
                strict_librarian.strict_librarian_search(query, owner_id=actor_id, limit=limit, doc_slug=doc_slug)
            )
        except Exception as exc:
            logger.exception("[StrictLibrarian] Search failed for actor=%s: %s", actor_id, exc)
            return JsonResponse({"error": view_common.ERR_SERVICE_UNAVAILABLE}, status=503)


class QuizStudioView(LoginRequiredMixin, _TemplateView):
    """Distraction-free Quiz Studio & Timed Mock Exam Runner."""

    template_name = "extractor/quiz_runner.html"

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        from extractor.documents import quiz_studio

        ctx: dict[str, Any] = super().get_context_data(**kwargs)
        actor_id = view_common.get_request_actor_id(self.request)
        # Degradation honesty (Q-F4): a store outage must never masquerade as
        # an empty bank — the empty-state copy invites the user to pay LLM cost
        # regenerating items they already own. Any load failure flips the page
        # into its degraded state instead.
        store_unavailable = False
        try:
            items = surreal_db.list_exam_items(actor_id, due_only=True, limit=30)
            crystals = surreal_db.list_crystals_for_user(actor_id, limit=50)
        except Exception as exc:
            logger.warning("[QuizStudio] Failed to load items/crystals for actor=%s: %s", actor_id, exc)
            items = []
            crystals = []
            store_unavailable = True
        try:
            bank_probe = surreal_db.list_exam_items(actor_id, due_only=False, limit=1)
        except Exception:
            bank_probe = []
            store_unavailable = True
        ctx["exam_session"] = quiz_studio.build_mock_exam_session(items)
        ctx["item_count"] = len(items)
        ctx["has_bank_items"] = bool(bank_probe)
        ctx["crystals"] = crystals
        ctx["store_unavailable"] = store_unavailable
        return ctx


def _quiz_budget_denial(request) -> JsonResponse | None:
    """402 with honest outage-vs-cap copy when the budget gate denies —
    extracted because the generation post() sits at the complexity ceiling."""
    _budget = view_common.budget_gate_verdict(request.user)
    if not _budget:
        return None
    return JsonResponse(
        {"error": (view_common.ERR_BUDGET_UNREADABLE if _budget.unreadable else view_common.ERR_BUDGET_EXCEEDED)},
        status=402,
    )


class QuizGenerateAPIView(LoginRequiredMixin, View):
    """Generate and persist Quiz Studio items grounded in verified crystals."""

    def post(self, request: HttpRequest) -> JsonResponse:
        from google.genai.errors import APIError

        from extractor.documents import quiz_studio

        body, err = view_common.parse_json_dict_body(request)
        if err is not None:
            return err
        if body is None:
            return JsonResponse({"error": view_common.ERR_INVALID_JSON_PAYLOAD}, status=400)

        actor_id = view_common.get_request_actor_id(request)
        budget_denial = _quiz_budget_denial(request)
        if budget_denial is not None:
            return budget_denial
        rl_key = _rate_limit_key("quiz_gen", request)
        if not view_common.consume_distributed_rate_limit_slot(
            surreal_key=rl_key, cache_key=rl_key, max_requests=10, window_seconds=60
        ):
            return JsonResponse({"error": view_common.ERR_RATE_LIMIT}, status=429)

        count = view_common.parse_positive_int(body.get("count"), default=5, min_val=1, max_val=30)
        if count is None:
            return JsonResponse({"error": "Invalid count."}, status=400)

        raw_formats = body.get("formats") or ["MCQ"]
        if not isinstance(raw_formats, list):
            return JsonResponse({"error": "formats must be a list."}, status=400)

        weights = body.get("blueprint_weights")
        # Single-flight guard (audit round 9 R9-9): generation is paid work
        # with no natural idempotency — a second tab, a client-timeout retry,
        # or a scripted loop each fires a full-price duplicate while the
        # per-minute rate limit happily admits them all. One generation per
        # actor at a time; the release in the finally path ends the guard
        # with the work itself so failures stay immediately retryable, and
        # the TTL is only the crash backstop. Ownership is token-compared on
        # release (audit round 10): an expired-and-reclaimed slot must never
        # be deletable by the stale holder — the pre-token window primitive
        # let a stale release delete the replacement owner's live slot,
        # converting a one-window overlap into perpetual concurrency. 900s
        # matches the export inflight lock's worst-case sizing: realistic
        # generations finish in tens of seconds, and even a pathological
        # backoff cascade stays far inside this; if the backstop ever did
        # misfire the token compare-delete contains the damage to a bounded
        # overlap instead of the self-perpetuating duplication machine.
        # QUIZ-F1 (round-19): the flight key must carry the same pk-fallback
        # identity as the rate limiter — actor "" is the SHARED degraded-
        # session state, so every actor-less user otherwise contends for the
        # single global slot "quiz_gen_flight:" and one user's in-flight
        # generation 409s every other degraded session for up to 900s. Data
        # namespacing legitimately resolves "" (AUD-377); concurrency identity
        # must not.
        flight_key = _rate_limit_key("quiz_gen_flight", request)
        flight_token = view_guards.acquire_single_flight_slot(key=flight_key, ttl_seconds=900)
        if flight_token is None:
            return JsonResponse(
                {
                    "error": "A quiz generation is already in progress for your account. Wait for it to finish before starting another."
                },
                status=409,
            )
        try:
            crystals = _load_quiz_crystals(actor_id, body)
            if not crystals:
                return _no_verified_crystals_response(body)
            items = quiz_studio.generate_and_persist_quiz(
                quiz_studio.QuizGenerationRequest(
                    owner_id=actor_id,
                    crystals=crystals,
                    difficulty=str(body.get("difficulty") or "Medium"),
                    count=count,
                    formats=[str(f) for f in raw_formats[:4]],
                    focus_prompt=str(body.get("focus_prompt") or "")[:500],
                    blueprint_weights=weights if isinstance(weights, dict) else None,
                )
            )
        except (llm_gateway.AbnormalFinishError, quiz_studio.InsufficientUsableItemsError) as exc:
            # Input-deterministic rejection — the same document content and
            # config reproduce it on every retry, whether the cause is an
            # abnormal finish (audit round 13) or a degenerate quality-floor
            # yield (CodeRabbit on #609). The honest answer is a terminal 4xx;
            # a retryable 503 would re-bill generation spend per attempt.
            # Spend for this attempt is already recorded inside generation.
            logger.info("[QuizGenerate] Generation rejected (%s) for actor=%s: %s", type(exc).__name__, actor_id, exc)
            return JsonResponse(
                {"error": "This document's content could not be processed into a quiz. Try different source material."},
                status=422,
            )
        except (ValueError, RuntimeError, APIError) as exc:
            logger.warning("[QuizGenerate] Generation unavailable for actor=%s: %s", actor_id, exc)
            return JsonResponse({"error": "Quiz generation service temporarily unavailable."}, status=503)
        except Exception as exc:
            logger.exception("[QuizGenerate] Unexpected error for actor=%s: %s", actor_id, exc)
            return JsonResponse({"error": view_common.ERR_SERVICE_UNAVAILABLE}, status=503)
        finally:
            view_guards.release_single_flight_slot(key=flight_key, token=flight_token)

        return JsonResponse(
            {"status": "ok", "count": len(items), "session": quiz_studio.build_mock_exam_session(items)}
        )


class QuizSubmitAPIView(LoginRequiredMixin, View):
    """Grade Mock Exam submission at zero LLM cost and return Cited Review + Tombstone cards."""

    def post(self, request: HttpRequest) -> JsonResponse:
        from extractor.documents import quiz_studio

        body, err = view_common.parse_json_dict_body(request)
        if err is not None:
            return err
        if body is None:
            return JsonResponse({"error": view_common.ERR_INVALID_JSON_PAYLOAD}, status=400)
        if not isinstance(body.get("answers"), dict):
            return JsonResponse({"error": "Invalid answers payload."}, status=400)

        actor_id = view_common.get_request_actor_id(request)
        rl_key = _rate_limit_key("quiz_submit", request)
        if not view_common.consume_distributed_rate_limit_slot(
            surreal_key=rl_key, cache_key=rl_key, max_requests=30, window_seconds=60
        ):
            return JsonResponse({"error": view_common.ERR_RATE_LIMIT}, status=429)

        # A missing session_id must be rejected, not replaced with a random
        # one: attempt dedup keys on (session_id, item_id, owner), so a
        # per-request random fallback makes every session-less submission a
        # brand-new attempt — network retries double-count FSRS reps, and a
        # scripted caller can inflate scheduling stability unboundedly.
        session_id = str(body.get("session_id") or "").strip()[:64]
        if not session_id:
            return JsonResponse({"error": "session_id is required."}, status=400)
        answers = body["answers"]
        raw_item_ids = body.get("item_ids")
        target_ids = (
            [str(i) for i in raw_item_ids if i][:50]
            if isinstance(raw_item_ids, list)
            else [str(k) for k in answers if k][:50]
        )
        if not target_ids:
            return JsonResponse({"error": "No quiz items submitted."}, status=400)
        raw_ratings = body.get("ratings")
        ratings = (
            {str(k): int(v) for k, v in raw_ratings.items() if isinstance(v, int) and not isinstance(v, bool)}
            if isinstance(raw_ratings, dict)
            else None
        )
        try:
            items, anchors = surreal_db.get_exam_items_with_anchor_map(actor_id, target_ids)
            if not items:
                return JsonResponse({"error": "No matching exam items found."}, status=404)
            graded = quiz_studio.grade_mock_exam_submission(
                owner_id=actor_id,
                session_id=session_id,
                items=items,
                answers=answers,
                anchors_by_id=anchors,
                ratings=ratings,
            )
        except Exception as exc:
            logger.exception("[QuizSubmit] Grading failed for actor=%s: %s", actor_id, exc)
            return JsonResponse({"error": view_common.ERR_SERVICE_UNAVAILABLE}, status=503)
        return JsonResponse(graded)


class QuizRateAPIView(LoginRequiredMixin, View):
    """Update FSRS self-rating (1=Again..4=Easy) for a graded exam item."""

    def post(self, request: HttpRequest) -> JsonResponse:

        body, err = view_common.parse_json_dict_body(request)
        if err is not None:
            return err
        if body is None:
            return JsonResponse({"error": view_common.ERR_INVALID_JSON_PAYLOAD}, status=400)

        actor_id = view_common.get_request_actor_id(request)
        rl_key = _rate_limit_key("quiz_rate", request)
        if not view_common.consume_distributed_rate_limit_slot(
            surreal_key=rl_key, cache_key=rl_key, max_requests=60, window_seconds=60
        ):
            return JsonResponse({"error": view_common.ERR_RATE_LIMIT}, status=429)

        session_id = str(body.get("session_id") or "").strip()[:64]
        item_id = str(body.get("item_id") or "").strip()[:64]
        raw_rating = body.get("rating")
        rating = raw_rating if isinstance(raw_rating, int) and not isinstance(raw_rating, bool) else None
        if not session_id or not item_id or rating is None or not 1 <= rating <= 4:
            return JsonResponse({"error": "session_id, item_id, and rating (1-4) are required."}, status=400)

        try:
            updated = surreal_db.update_attempt_rating(
                session_id=session_id,
                item_id=item_id,
                owner_id=actor_id,
                rating=rating,
            )
        except Exception as exc:
            logger.exception("[QuizRate] Rating update failed for actor=%s: %s", actor_id, exc)
            return JsonResponse({"error": view_common.ERR_SERVICE_UNAVAILABLE}, status=503)
        if not updated:
            try:
                superseded = surreal_db.attempt_session_exists(
                    session_id=session_id,
                    item_id=item_id,
                    owner_id=actor_id,
                )
            except Exception as exc:
                logger.exception("[QuizRate] Attempt lookup failed for actor=%s: %s", actor_id, exc)
                return JsonResponse({"error": view_common.ERR_SERVICE_UNAVAILABLE}, status=503)
            if superseded:
                return JsonResponse(
                    {"error": "A newer attempt exists for this item; rate the latest attempt."},
                    status=409,
                )
            return JsonResponse({"error": "Attempt not found."}, status=404)
        return JsonResponse({"status": "ok", "item_id": item_id, "rating": rating})


@method_decorator(never_cache, name="dispatch")
class QuizExportMarkdownView(LoginRequiredMixin, View):
    """Export persistent exam items as a Markdown Exam Pack with toggleable Answer Key."""

    def get(self, request: HttpRequest) -> HttpResponse:
        from extractor.documents import quiz_studio

        actor_id = view_common.get_request_actor_id(request)
        rl_key = _rate_limit_key("quiz_export", request)
        if not view_common.consume_distributed_rate_limit_slot(
            surreal_key=rl_key, cache_key=rl_key, max_requests=20, window_seconds=60
        ):
            return JsonResponse({"error": view_common.ERR_RATE_LIMIT}, status=429)

        include_answers = request.GET.get("answers", "1") != "0"
        try:
            items = surreal_db.list_exam_items(actor_id, due_only=False, limit=100)
        except Exception as exc:
            logger.exception("[QuizExport] Failed to list exam items for actor=%s: %s", actor_id, exc)
            return JsonResponse({"error": view_common.ERR_SERVICE_UNAVAILABLE}, status=503)
        md = quiz_studio.export_exam_markdown(items, include_answers=include_answers)
        resp = HttpResponse(md, content_type="text/markdown; charset=utf-8")
        return _apply_markdown_download_headers(resp, "korda_exam_pack.md")


def _parse_crystal_synth_payload(body: dict[str, Any]) -> tuple[dict[str, Any] | None, JsonResponse | None]:
    title = str(body.get("title") or "").strip()[:200]
    summary = str(body.get("summary") or "").strip()[:5000]
    doc_slug = str(body.get("doc_slug") or "general").strip()[:120] or "general"
    raw_aids = body.get("anchor_ids")
    if raw_aids is not None and not isinstance(raw_aids, list):
        return None, JsonResponse({"error": "anchor_ids must be a list."}, status=400)
    raw_tags = body.get("tags")
    if raw_tags is not None and not isinstance(raw_tags, list):
        return None, JsonResponse({"error": "tags must be a list."}, status=400)
    if not title or not summary:
        return None, JsonResponse({"error": "title and summary are required."}, status=400)
    return {
        "title": title,
        "summary": summary,
        "doc_slug": doc_slug,
        "anchor_ids": list(dict.fromkeys(str(a) for a in (raw_aids or []) if a))[:50],
        "tags": [str(t)[:60] for t in (raw_tags or []) if t][:20],
    }, None


class CrystalSynthesizeAPIView(LoginRequiredMixin, View):
    """Synthesize and persist a verified Crystal grounded in existing Anchors."""

    def post(self, request: HttpRequest) -> JsonResponse:
        body, err = view_common.parse_json_dict_body(request)
        if err is not None:
            return err
        if body is None:
            return JsonResponse({"error": view_common.ERR_INVALID_JSON_PAYLOAD}, status=400)

        actor_id = view_common.get_request_actor_id(request)
        rl_key = _rate_limit_key("crystal_synth", request)
        if not view_common.consume_distributed_rate_limit_slot(
            surreal_key=rl_key, cache_key=rl_key, max_requests=20, window_seconds=60
        ):
            return JsonResponse({"error": view_common.ERR_RATE_LIMIT}, status=429)

        parsed, parse_err = _parse_crystal_synth_payload(body)
        if parse_err is not None:
            return parse_err
        if parsed is None:
            return JsonResponse({"error": view_common.ERR_INVALID_JSON_PAYLOAD}, status=400)

        try:
            # Content-derived idempotency key: transport/client retries after a
            # 503 or timeout re-issue the identical synthesis, converging on one
            # row instead of duplicating verified crystals (UPSERT is already
            # convergent on the id). Summary is part of the key so a genuine
            # edit still yields a distinct crystal.
            # Structured serialization, not delimiter-joined concatenation:
            # "A|B"+"C" and "A"+"B|C" must never collapse to one key — the
            # second request would overwrite the first crystal through the
            # convergent UPSERT instead of yielding a distinct row.
            idem_src = json.dumps(
                [
                    actor_id,
                    parsed["doc_slug"],
                    parsed["title"],
                    parsed["summary"],
                    sorted(str(a) for a in parsed["anchor_ids"]),
                ],
                separators=(",", ":"),
                ensure_ascii=True,
            )
            crystal_id = hashlib.sha256(idem_src.encode()).hexdigest()[:16]
            crystal = surreal_db.create_crystal_with_provenance(
                surreal_db.CrystalGrounding(
                    crystal_id=crystal_id,
                    owner_id=actor_id,
                    doc_slug=parsed["doc_slug"],
                    title=parsed["title"],
                    summary=parsed["summary"],
                    anchor_ids=parsed["anchor_ids"],
                    status=CRYSTAL_STATUS_VERIFIED,
                    tags=parsed["tags"],
                )
            )
        except ValueError as exc:
            # Permanent failure vocabulary: a cross-owner crystal_id reuse can
            # never succeed on retry, so the transient 503 invitation is wrong.
            logger.warning("[CrystalSynthesize] Permanent failure for actor=%s: %s", actor_id, exc)
            return JsonResponse({"error": "Synthesis request conflicts with an existing record."}, status=409)
        except Exception as exc:
            logger.exception("[CrystalSynthesize] Failed for actor=%s: %s", actor_id, exc)
            return JsonResponse({"error": view_common.ERR_SERVICE_UNAVAILABLE}, status=503)
        return JsonResponse({"status": "ok", "crystal": crystal})


def _serve_markdown_download(request, bundles: list[str]) -> HttpResponse:
    if not bundles:
        return JsonResponse({"error": "No verified crystals available to compile."}, status=404)
    raw_part = request.GET.get("part")
    if raw_part == "all":
        # Multi-part bundles must ship as one archive: N synchronous
        # programmatic downloads trip the browser's automatic-multiple-
        # download protection, silently dropping parts ≥2 for exactly the
        # heaviest users multi-part exists for.
        zip_buffer = BytesIO()
        with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zf:
            for idx, bundle in enumerate(bundles, start=1):
                zf.writestr(f"korda_kb_part_{idx}.md", bundle)
        resp = HttpResponse(zip_buffer.getvalue(), content_type="application/zip")
        return _apply_markdown_download_headers(resp, "korda_kb_bundle.zip")
    if raw_part is None:
        part_num = 1
    else:
        try:
            part_num = int(raw_part)
        except ValueError:
            return JsonResponse({"error": "Invalid bundle part."}, status=400)
        if part_num < 1 or part_num > len(bundles):
            return JsonResponse({"error": "Bundle part not found."}, status=404)
    resp = HttpResponse(bundles[part_num - 1], content_type="text/markdown; charset=utf-8")
    return _apply_markdown_download_headers(resp, f"korda_kb_part_{part_num}.md")


@method_decorator(never_cache, name="dispatch")
class MarkdownCompileAPIView(LoginRequiredMixin, View):
    """Compile verified crystals & verbatim anchors into NotebookLM-optimized Markdown bundles."""

    def get(self, request: HttpRequest) -> HttpResponse:
        from extractor.documents import markdown_compiler

        actor_id = view_common.get_request_actor_id(request)
        rl_key = _rate_limit_key("compile_md", request)
        if not view_common.consume_distributed_rate_limit_slot(
            surreal_key=rl_key, cache_key=rl_key, max_requests=20, window_seconds=60
        ):
            return JsonResponse({"error": view_common.ERR_RATE_LIMIT}, status=429)

        doc_slug = (request.GET.get("doc_slug") or "").strip()[:120] or None
        try:
            crystals = surreal_db.list_crystals_with_anchors(actor_id, doc_slug=doc_slug, limit=200)
        except Exception as exc:
            logger.exception("[MarkdownCompile] Failed for actor=%s: %s", actor_id, exc)
            return JsonResponse({"error": view_common.ERR_SERVICE_UNAVAILABLE}, status=503)
        bundles = markdown_compiler.compile_markdown_bundles(crystals)
        if request.GET.get("download") == "1":
            return _serve_markdown_download(request, bundles)
        # Return bundle metadata only — each bundle can be ~3MB and the client
        # fetches content per-part via ?download=1&part=N (AUD-290).
        return JsonResponse(
            {
                "status": "ok",
                "bundle_count": len(bundles),
                "bundles": [
                    {"part": i + 1, "words": len(b.split()), "bytes": len(b.encode("utf-8"))}
                    for i, b in enumerate(bundles)
                ],
            }
        )
