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

"""Client-level smoke tests for quiz/provenance JSON APIs through real URLconf."""

import json
from contextlib import ExitStack
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse


def _json_post(client, url_name, payload, *, rate_limited=False, budget_exceeded=False, patches=()):
    """POST JSON through the real URLconf/middleware stack with guards patched open."""
    with ExitStack() as stack:
        stack.enter_context(
            patch(
                "extractor.views.view_common.consume_distributed_rate_limit_slot",
                return_value=not rate_limited,
            )
        )
        # The paid lanes gate on the atomic verdict (BILLING-F3); patching the
        # legacy bool wrapper alone no longer reaches them.
        stack.enter_context(patch("extractor.views.view_common.is_budget_exceeded", return_value=budget_exceeded))
        from extractor.views.view_guards import BudgetGateVerdict

        stack.enter_context(
            patch(
                "extractor.views.view_common.budget_gate_verdict",
                return_value=BudgetGateVerdict(exceeded=budget_exceeded, unreadable=False),
            )
        )
        for extra in patches:
            stack.enter_context(extra)
        return client.post(reverse(url_name), data=json.dumps(payload), content_type="application/json")


def _get(client, url_name, params=None, *, rate_limited=False, patches=()):
    """GET through the real URLconf/middleware stack with rate limiting patched open."""
    with ExitStack() as stack:
        stack.enter_context(
            patch(
                "extractor.views.view_common.consume_distributed_rate_limit_slot",
                return_value=not rate_limited,
            )
        )
        for extra in patches:
            stack.enter_context(extra)
        return client.get(reverse(url_name), params or {})


class QuizApiClientTests(TestCase):
    """Happy-path/4xx/rate-limit coverage via self.client + reverse()."""

    def setUp(self):
        self.user = User.objects.create_user(username="quiz_api_user", password="Password123!")
        self.client.force_login(self.user)

    # quiz_generate

    def test_quiz_generate_happy_path(self):
        response = _json_post(
            self.client,
            "quiz_generate",
            {"count": 1},
            patches=[
                patch(
                    "extractor.views.view_quiz._load_quiz_crystals",
                    return_value=[{"crystal_id": "c1"}],
                ),
                patch(
                    "extractor.documents.quiz_studio.generate_and_persist_quiz",
                    return_value=[{"item_id": "i1"}],
                ),
                patch(
                    "extractor.documents.quiz_studio.build_mock_exam_session",
                    return_value={"session_id": "s1", "questions": []},
                ),
            ],
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "ok")
        self.assertEqual(response.json()["count"], 1)

    def test_quiz_generate_quality_floor_rejection_returns_terminal_422(self):
        # CodeRabbit on #609: the floor rejection is input-deterministic — the
        # same source material reproduces the degenerate yield — so the view
        # must answer terminally rather than inviting spend-burning retries.
        from extractor.documents import quiz_studio

        response = _json_post(
            self.client,
            "quiz_generate",
            {"count": 5},
            patches=[
                patch(
                    "extractor.views.view_quiz._load_quiz_crystals",
                    return_value=[{"crystal_id": "c1"}],
                ),
                patch(
                    "extractor.documents.quiz_studio.generate_and_persist_quiz",
                    side_effect=quiz_studio.InsufficientUsableItemsError("too few usable"),
                ),
            ],
        )
        self.assertEqual(response.status_code, 422)
        self.assertIn("could not be processed", response.json()["error"])

    def test_quiz_generate_transient_failure_remains_retryable_503(self):
        # Inverse pin: genuine provider-unavailability must keep the retryable
        # 503 mapping — the terminal/transparent split is the load-bearing
        # semantics of the dedicated exception.
        response = _json_post(
            self.client,
            "quiz_generate",
            {"count": 5},
            patches=[
                patch(
                    "extractor.views.view_quiz._load_quiz_crystals",
                    return_value=[{"crystal_id": "c1"}],
                ),
                patch(
                    "extractor.documents.quiz_studio.generate_and_persist_quiz",
                    side_effect=RuntimeError("provider unavailable"),
                ),
            ],
        )
        self.assertEqual(response.status_code, 503)

    def test_quiz_generate_concurrent_flight_conflict_returns_409(self):
        # R9-9: generation is paid work with no natural idempotency — a second
        # tab or client-timeout retry must never fire a full-price duplicate.
        with (
            patch("extractor.views.view_guards.acquire_single_flight_slot", return_value=None) as mock_acquire,
            patch("extractor.documents.quiz_studio.generate_and_persist_quiz") as mock_generate,
        ):
            response = _json_post(
                self.client,
                "quiz_generate",
                {"count": 1},
                patches=[
                    patch(
                        "extractor.views.view_quiz._load_quiz_crystals",
                        return_value=[{"crystal_id": "c1"}],
                    ),
                ],
            )
        self.assertEqual(response.status_code, 409)
        mock_acquire.assert_called_once()
        # The conflict answer must be cheap: no paid generation may start.
        mock_generate.assert_not_called()

    def test_quiz_generate_releases_flight_on_success(self):
        # The guard ends with the work, not the window: a completed generation
        # must free the actor for immediate legitimate regeneration.
        with (
            patch("extractor.views.view_guards.acquire_single_flight_slot", return_value="tok-owned"),
            patch("extractor.views.view_guards.release_single_flight_slot") as mock_release,
            patch(
                "extractor.views.view_quiz._load_quiz_crystals",
                return_value=[{"crystal_id": "c1"}],
            ),
            patch(
                "extractor.documents.quiz_studio.generate_and_persist_quiz",
                return_value=[{"item_id": "i1"}],
            ),
            patch(
                "extractor.documents.quiz_studio.build_mock_exam_session",
                return_value={"session_id": "s1", "questions": []},
            ),
        ):
            response = _json_post(self.client, "quiz_generate", {"count": 1})
        self.assertEqual(response.status_code, 200)
        mock_release.assert_called_once()

    def test_quiz_generate_releases_flight_on_failure(self):
        # A transiently failed generation must stay immediately retryable —
        # the release is exactly what separates the single-flight guard from
        # a fixed-window dedupe that would punish users for provider hiccups.
        with (
            patch("extractor.views.view_guards.acquire_single_flight_slot", return_value="tok-owned"),
            patch("extractor.views.view_guards.release_single_flight_slot") as mock_release,
            patch(
                "extractor.views.view_quiz._load_quiz_crystals",
                return_value=[{"crystal_id": "c1"}],
            ),
            patch(
                "extractor.documents.quiz_studio.generate_and_persist_quiz",
                side_effect=RuntimeError("provider hiccup"),
            ),
        ):
            response = _json_post(self.client, "quiz_generate", {"count": 1})
        self.assertEqual(response.status_code, 503)
        mock_release.assert_called_once()

    def test_quiz_generate_invalid_count_returns_400(self):
        response = _json_post(self.client, "quiz_generate", {"count": "abc"})
        self.assertEqual(response.status_code, 400)

    def test_quiz_generate_rate_limited_returns_429(self):
        response = _json_post(self.client, "quiz_generate", {"count": 1}, rate_limited=True)
        self.assertEqual(response.status_code, 429)

    def test_quiz_generate_budget_exceeded_returns_402(self):
        response = _json_post(self.client, "quiz_generate", {"count": 1}, budget_exceeded=True)
        self.assertEqual(response.status_code, 402)

    # quiz_submit

    def test_quiz_submit_happy_path(self):
        response = _json_post(
            self.client,
            "quiz_submit",
            {"session_id": "s1", "answers": {"i1": "A"}},
            patches=[
                patch(
                    "extractor.surreal_db.get_exam_items_with_anchor_map",
                    return_value=([{"item_id": "i1"}], {"i1": {}}),
                ),
                patch(
                    "extractor.documents.quiz_studio.grade_mock_exam_submission",
                    return_value={"status": "ok", "graded": 1},
                ),
            ],
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "ok")

    def test_quiz_submit_non_dict_answers_returns_400(self):
        response = _json_post(self.client, "quiz_submit", {"answers": "not-a-dict"})
        self.assertEqual(response.status_code, 400)

    def test_quiz_submit_missing_session_id_returns_400(self):
        # The shipped client always sends session_id; a missing one must be
        # rejected rather than silently randomized — a random fallback makes
        # every session-less submission a brand-new attempt key, defeating
        # dedupe and letting retries double-count FSRS scheduling.
        response = _json_post(self.client, "quiz_submit", {"answers": {"i1": "A"}})
        self.assertEqual(response.status_code, 400)

    def test_quiz_submit_blank_session_id_returns_400(self):
        response = _json_post(self.client, "quiz_submit", {"session_id": "   ", "answers": {"i1": "A"}})
        self.assertEqual(response.status_code, 400)

    def test_quiz_submit_no_matching_items_returns_404(self):
        response = _json_post(
            self.client,
            "quiz_submit",
            {"session_id": "s1", "answers": {"i1": "A"}},
            patches=[
                patch(
                    "extractor.surreal_db.get_exam_items_with_anchor_map",
                    return_value=([], {}),
                )
            ],
        )
        self.assertEqual(response.status_code, 404)

    def test_quiz_submit_rate_limited_returns_429(self):
        response = _json_post(
            self.client,
            "quiz_submit",
            {"answers": {"i1": "A"}},
            rate_limited=True,
        )
        self.assertEqual(response.status_code, 429)

    # quiz_rate

    def test_quiz_rate_happy_path(self):
        response = _json_post(
            self.client,
            "quiz_rate",
            {"session_id": "s1", "item_id": "i1", "rating": 3},
            patches=[
                patch(
                    "extractor.surreal_db.update_attempt_rating",
                    return_value={"item_id": "i1"},
                )
            ],
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["rating"], 3)

    def test_quiz_rate_invalid_rating_returns_400(self):
        response = _json_post(
            self.client,
            "quiz_rate",
            {"session_id": "s1", "item_id": "i1", "rating": 9},
        )
        self.assertEqual(response.status_code, 400)

    def test_quiz_rate_missing_attempt_returns_404(self):
        response = _json_post(
            self.client,
            "quiz_rate",
            {"session_id": "s1", "item_id": "i1", "rating": 3},
            patches=[
                patch("extractor.surreal_db.update_attempt_rating", return_value=None),
                patch("extractor.surreal_db.attempt_session_exists", return_value=False),
            ],
        )
        self.assertEqual(response.status_code, 404)

    def test_quiz_rate_rate_limited_returns_429(self):
        response = _json_post(
            self.client,
            "quiz_rate",
            {"session_id": "s1", "item_id": "i1", "rating": 3},
            rate_limited=True,
        )
        self.assertEqual(response.status_code, 429)

    # quiz_export_markdown (GET)

    def test_quiz_export_markdown_happy_path(self):
        response = _get(
            self.client,
            "quiz_export_markdown",
            patches=[patch("extractor.surreal_db.list_exam_items", return_value=[])],
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("text/markdown", response["Content-Type"])
        self.assertIn("attachment", response["Content-Disposition"])

    def test_quiz_export_markdown_rate_limited_returns_429(self):
        response = _get(self.client, "quiz_export_markdown", rate_limited=True)
        self.assertEqual(response.status_code, 429)

    # quiz_studio (GET page)

    def test_quiz_studio_page_renders(self):
        response = _get(
            self.client,
            "quiz_studio",
            patches=[
                patch("extractor.surreal_db.list_exam_items", return_value=[]),
                patch("extractor.surreal_db.list_crystals_for_user", return_value=[]),
            ],
        )
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "extractor/quiz_runner.html")

    def test_quiz_studio_hides_export_links_when_bank_empty(self):
        response = _get(
            self.client,
            "quiz_studio",
            patches=[
                patch("extractor.surreal_db.list_exam_items", return_value=[]),
                patch("extractor.surreal_db.list_crystals_for_user", return_value=[]),
            ],
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Export w/ Key (.md)")

    def test_quiz_studio_shows_export_links_when_bank_nonempty_even_if_none_due(self):
        # The export draws from the full bank (due_only=False); a user whose
        # items are all future-due must still see the working export.
        def fake_list_items(actor_id, *, due_only=True, limit=50, difficulty=None):
            return [{"item_id": "i1"}] if not due_only else []

        response = _get(
            self.client,
            "quiz_studio",
            patches=[
                patch("extractor.surreal_db.list_exam_items", side_effect=fake_list_items),
                patch("extractor.surreal_db.list_crystals_for_user", return_value=[]),
            ],
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Export w/ Key (.md)")

    # strict_librarian_search

    def test_strict_librarian_happy_path(self):
        response = _json_post(
            self.client,
            "strict_librarian_search",
            {"query": "where is X defined?"},
            patches=[
                patch(
                    "extractor.rag.strict_librarian.strict_librarian_search",
                    return_value={"results": [{"anchor_id": "a1"}]},
                )
            ],
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["results"][0]["anchor_id"], "a1")

    def test_strict_librarian_empty_query_returns_400(self):
        response = _json_post(self.client, "strict_librarian_search", {"query": "  "})
        self.assertEqual(response.status_code, 400)

    def test_strict_librarian_rate_limited_returns_429(self):
        response = _json_post(
            self.client,
            "strict_librarian_search",
            {"query": "where is X defined?"},
            rate_limited=True,
        )
        self.assertEqual(response.status_code, 429)

    def test_strict_librarian_budget_exceeded_returns_402(self):
        # The "Zero-LLM" label is generation-only: the search embeds the query
        # through the paid provider path, so the budget gate is mandatory —
        # without it a capped user keeps burning recorded embedding spend.
        response = _json_post(
            self.client,
            "strict_librarian_search",
            {"query": "where is X defined?"},
            budget_exceeded=True,
        )
        self.assertEqual(response.status_code, 402)

    # crystal_synthesize

    def test_crystal_synthesize_happy_path(self):
        response = _json_post(
            self.client,
            "crystal_synthesize",
            {"title": "Concept", "summary": "A verified summary."},
            patches=[
                patch(
                    "extractor.surreal_db.create_crystal_with_provenance",
                    return_value={"crystal_id": "cx1", "status": "verified"},
                )
            ],
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "ok")

    def test_crystal_synthesize_derives_deterministic_idempotency_key(self):
        """Identical synthesis payloads must converge on one crystal row:
        transport retries after a 503/timeout otherwise duplicate verified
        crystals under fresh random ids."""
        captured = []

        def capture(grounding):
            captured.append(grounding.crystal_id)
            return {"crystal_id": grounding.crystal_id, "status": "verified"}

        payload = {"title": "Concept", "summary": "A verified summary.", "anchor_ids": ["a1", "a2"]}
        for _ in range(2):
            response = _json_post(
                self.client,
                "crystal_synthesize",
                payload,
                patches=[patch("extractor.surreal_db.create_crystal_with_provenance", side_effect=capture)],
            )
            self.assertEqual(response.status_code, 200)
        self.assertEqual(len(captured), 2)
        self.assertEqual(captured[0], captured[1])

    def test_crystal_idempotency_key_has_no_delimiter_collisions(self):
        """Pipe-bearing titles must not collide: ('A|B','C') and ('A','B|C')
        produce distinct keys under structured serialization — a delimiter-joined
        key would overwrite the first crystal via the convergent UPSERT."""
        captured = []

        def capture(grounding):
            captured.append(grounding.crystal_id)
            return {"crystal_id": grounding.crystal_id, "status": "verified"}

        variants = [
            {"title": "A|B", "summary": "C", "anchor_ids": ["a1"]},
            {"title": "A", "summary": "B|C", "anchor_ids": ["a1"]},
        ]
        for payload in variants:
            response = _json_post(
                self.client,
                "crystal_synthesize",
                payload,
                patches=[patch("extractor.surreal_db.create_crystal_with_provenance", side_effect=capture)],
            )
            self.assertEqual(response.status_code, 200)
        self.assertEqual(len(captured), 2)
        self.assertNotEqual(captured[0], captured[1])

        # A genuinely edited summary yields a distinct crystal.
        edited = dict(payload, summary="A revised summary.")
        response = _json_post(
            self.client,
            "crystal_synthesize",
            edited,
            patches=[patch("extractor.surreal_db.create_crystal_with_provenance", side_effect=capture)],
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotEqual(captured[2], captured[0])

    def test_crystal_synthesize_missing_fields_returns_400(self):
        response = _json_post(self.client, "crystal_synthesize", {"title": ""})
        self.assertEqual(response.status_code, 400)

    def test_crystal_synthesize_rate_limited_returns_429(self):
        response = _json_post(
            self.client,
            "crystal_synthesize",
            {"title": "Concept", "summary": "A verified summary."},
            rate_limited=True,
        )
        self.assertEqual(response.status_code, 429)

    # compile_markdown (GET)

    def _compile_patches(self):
        return [
            patch("extractor.surreal_db.list_crystals_with_anchors", return_value=[]),
            patch(
                "extractor.documents.markdown_compiler.compile_markdown_bundles",
                return_value=["# KORDA Knowledge Bundle\ncontent"],
            ),
        ]

    def test_compile_markdown_metadata_happy_path(self):
        response = _get(self.client, "compile_markdown", patches=self._compile_patches())
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["bundle_count"], 1)
        self.assertEqual(body["bundles"][0]["part"], 1)

    def test_compile_markdown_download_returns_markdown(self):
        response = _get(
            self.client,
            "compile_markdown",
            {"download": "1"},
            patches=self._compile_patches(),
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("text/markdown", response["Content-Type"])
        self.assertIn("attachment", response["Content-Disposition"])

    def test_compile_markdown_download_all_returns_zip_with_every_part(self):
        # Multi-part bundles must arrive as a single archive: sequential
        # programmatic downloads are silently dropped by browser multi-
        # download protection for parts >=2.
        patches = [
            patch("extractor.surreal_db.list_crystals_with_anchors", return_value=[]),
            patch(
                "extractor.documents.markdown_compiler.compile_markdown_bundles",
                return_value=["# Part one", "# Part two", "# Part three"],
            ),
        ]
        response = _get(
            self.client,
            "compile_markdown",
            {"download": "1", "part": "all"},
            patches=patches,
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("application/zip", response["Content-Type"])
        self.assertIn("korda_kb_bundle.zip", response["Content-Disposition"])

        import io
        import zipfile

        with zipfile.ZipFile(
            io.BytesIO(b"".join(response.streaming_content) if response.streaming else response.content)
        ) as zf:
            names = zf.namelist()
            self.assertEqual(names, ["korda_kb_part_1.md", "korda_kb_part_2.md", "korda_kb_part_3.md"])
            self.assertEqual(zf.read("korda_kb_part_2.md").decode(), "# Part two")

    def test_compile_markdown_part_out_of_range_returns_404(self):
        response = _get(
            self.client,
            "compile_markdown",
            {"download": "1", "part": "2"},
            patches=self._compile_patches(),
        )
        self.assertEqual(response.status_code, 404)

    def test_compile_markdown_rate_limited_returns_429(self):
        response = _get(self.client, "compile_markdown", rate_limited=True)
        self.assertEqual(response.status_code, 429)


class QuizStudioDegradedStateTests(TestCase):
    """Q-F4 pins: a store outage must surface as degradation, never as an empty bank."""

    def setUp(self):
        self.user = User.objects.create_user(username="quiz_degraded_user", password="Password123!")
        self.client.force_login(self.user)

    def test_store_outage_sets_degraded_context_and_copy(self):
        with (
            patch("extractor.views.view_quiz.surreal_db.list_exam_items", side_effect=RuntimeError("store down")),
            patch(
                "extractor.views.view_quiz.surreal_db.list_crystals_for_user", side_effect=RuntimeError("store down")
            ),
        ):
            resp = self.client.get(reverse("quiz_studio"))
        self.assertEqual(resp.status_code, 200)
        # The degraded copy must replace the empty-bank invitation — the
        # empty-state copy is what invites paid duplicate regeneration.
        self.assertTrue(resp.context["store_unavailable"])
        self.assertContains(resp, "temporarily unavailable")
        self.assertNotContains(resp, "No due exam items found yet")

    def test_healthy_store_renders_normal_empty_state(self):
        with (
            patch("extractor.views.view_quiz.surreal_db.list_exam_items", return_value=[]),
            patch("extractor.views.view_quiz.surreal_db.list_crystals_for_user", return_value=[]),
        ):
            resp = self.client.get(reverse("quiz_studio"))
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.context["store_unavailable"])
        self.assertContains(resp, "No due exam items found yet")
        self.assertNotContains(resp, "temporarily unavailable")

    def test_generate_button_disabled_only_when_degraded(self):
        with (
            patch("extractor.views.view_quiz.surreal_db.list_exam_items", side_effect=RuntimeError("store down")),
            patch(
                "extractor.views.view_quiz.surreal_db.list_crystals_for_user", side_effect=RuntimeError("store down")
            ),
        ):
            degraded = self.client.get(reverse("quiz_studio"))
        self.assertContains(degraded, 'id="btn-generate-quiz" class="btn btn-primary" disabled')
        with (
            patch("extractor.views.view_quiz.surreal_db.list_exam_items", return_value=[]),
            patch("extractor.views.view_quiz.surreal_db.list_crystals_for_user", return_value=[]),
        ):
            healthy = self.client.get(reverse("quiz_studio"))
        self.assertNotContains(healthy, 'id="btn-generate-quiz" class="btn btn-primary" disabled')


class Round19QuizGuardTests(TestCase):
    def test_flight_key_uses_pk_fallback_for_actorless_sessions(self):
        # QUIZ-F1: actor "" is the shared degraded-session state — keying the
        # single-flight slot on it couples every actor-less user's
        # availability into one global slot.
        user = User.objects.create_user(username="quiz_flight_user", password="Password123!")
        self.client.force_login(user)
        captured = {}

        def capture_acquire(*, key, ttl_seconds):
            captured["key"] = key
            return None  # treat as busy — the request must 409 either way

        with (
            patch("extractor.views.view_common.get_request_actor_id", return_value=""),
            patch("extractor.views.view_guards.acquire_single_flight_slot", side_effect=capture_acquire),
            patch("extractor.views.view_common.consume_distributed_rate_limit_slot", return_value=True),
        ):
            response = self.client.post(
                reverse("quiz_generate"),
                data=json.dumps({"difficulty": "Medium", "count": 3}),
                content_type="application/json",
            )
        self.assertEqual(response.status_code, 409)
        self.assertIn(f"pk-{user.pk}", captured.get("key", ""))
        # The invariant: never the bare shared slot every degraded session
        # would contend for.
        self.assertNotEqual(captured.get("key", ""), "quiz_gen_flight:")

    def test_unrecorded_empty_item_id_routes_through_adjudication(self):
        # QUIZ-F3: a falsy item id with recorded=False must fall through
        # adjudication (which yields unrecorded), never the success-shaped
        # else branch that misreports attempt_recorded=True.
        import inspect

        from extractor.documents import quiz_studio

        src = inspect.getsource(quiz_studio)
        self.assertIn("if not recorded:", src)
        self.assertNotIn("if not recorded and item_id:", src)
