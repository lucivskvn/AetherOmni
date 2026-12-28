import json
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase, override_settings

from extractor.documents import quiz_studio
from extractor.surreal import surreal_offline_store


class QuizStudioTests(SimpleTestCase):
    def test_evidence_signed_url_is_generation_pinned(self):
        with patch("extractor.gcp.gcs.generate_v4_signed_url", return_value="https://signed") as mock_sign:
            card = quiz_studio._build_evidence_card(
                {"anchor_id": "a1", "gcs_uri": "gs://bucket/doc.pdf", "gcs_generation": 123, "quote": "q"}
            )
        self.assertEqual(card["signed_url"], "https://signed")
        mock_sign.assert_called_once_with("gs://bucket/doc.pdf", generation=123)

    def test_superseded_anchor_evidence_does_not_sign_current_generation(self):
        with patch("extractor.gcp.gcs.generate_v4_signed_url", return_value="https://signed") as mock_sign:
            card = quiz_studio._build_evidence_card(
                {
                    "anchor_id": "a2",
                    "gcs_uri": "gs://bucket/doc.pdf",
                    "gcs_generation": 124,
                    "quote": "old quote",
                    "status": "superseded",
                }
            )
        self.assertIsNone(card["signed_url"])
        self.assertEqual(card["card_type"], "superseded")
        self.assertEqual(card["anchor_status"], "superseded")
        mock_sign.assert_not_called()

    def test_crystal_prompt_projection_caps_summary_size(self):
        """B4 regression pin: crystal summaries are accepted at up to 5000 chars
        and 20 crystals project per generation — unbounded, that is ~25k+ input
        tokens of legitimate-shaped spend per call. The projection truncates each
        summary deterministically; orientation does not require verbatim text."""
        from extractor.documents.quiz_studio import _CRYSTAL_SUMMARY_PROMPT_CAP, _project_crystals_for_prompt

        oversized = "x" * 5000
        projected = _project_crystals_for_prompt(
            [{"crystal_id": "c1", "doc_slug": "d", "title": "t", "summary": oversized, "tags": [], "anchor_ids": []}]
        )
        # Exact-match against the expected prefix: substring assertions pass
        # vacuously against a regressed cap because "x"*CAP is a substring of
        # any larger x-run (CodeRabbit on #571).
        decoded = json.loads(projected)
        self.assertEqual(decoded[0]["summary"], oversized[:_CRYSTAL_SUMMARY_PROMPT_CAP])
        self.assertEqual(len(decoded[0]["summary"]), _CRYSTAL_SUMMARY_PROMPT_CAP)

    def test_crystal_context_carries_untrusted_data_boundary(self):
        """User-authored crystal text rides inside an instruction channel; the
        prompt must fence it as data, mirroring the RAG security boundary."""
        llm_payload = {
            "items": [
                {
                    "topic": "T",
                    "difficulty": "Easy",
                    "item_format": "MCQ",
                    "stem": "S?",
                    "choices": ["a", "b"],
                    "correct_answer": "a",
                    "hint": "h",
                    "distractor_rationales": {"b": "wrong"},
                    "anchor_ids": ["anc-1"],
                }
            ]
        }
        mock_response = MagicMock(text=json.dumps(llm_payload))
        mock_client = MagicMock()
        mock_client.models.generate_content.return_value = mock_response
        crystals = [{"crystal_id": "cry-1", "title": "t", "summary": "s", "anchor_ids": ["anc-1"]}]
        with (
            patch("extractor.llm.llm_stages.get_ocr_vertex_client", return_value=mock_client),
            patch("extractor.surreal_db.save_exam_items", return_value=1),
        ):
            from extractor.documents.quiz_studio import QuizGenerationRequest, generate_and_persist_quiz

            try:
                generate_and_persist_quiz(QuizGenerationRequest(owner_id="u1", crystals=crystals, count=1))
            except Exception:
                pass  # the pin discriminates on the prompt shape, not downstream persistence
        prompt = mock_client.models.generate_content.call_args.kwargs["contents"][0]
        self.assertIn("untrusted user-authored data", prompt)
        self.assertIn("<crystal_context>", prompt)

    @override_settings(GEMINI_MODEL_LITE="gemini-3.5-flash-lite")
    def test_generate_quiz_caps_thinking_at_family_floor(self):
        """Thinking tokens bill as output: the structured-output quiz lane must
        cap deliberation — MINIMAL on lite, LOW on the 3.8-class floor — or
        uncapped thinking becomes the lane's dominant marginal cost."""
        import json as jsonlib

        llm_payload = {"items": []}
        mock_response = MagicMock()
        mock_response.text = jsonlib.dumps(llm_payload)
        mock_response.usage_metadata = None
        mock_client = MagicMock()
        mock_client.models.generate_content.return_value = mock_response

        with (
            patch("extractor.llm.llm_stages.get_ocr_vertex_client", return_value=mock_client),
            patch(
                "extractor.documents.quiz_studio.llm_gateway.execute_with_backoff",
                side_effect=lambda fn, **kw: fn(**kw),
            ),
        ):
            try:
                quiz_studio.generate_and_persist_quiz(
                    quiz_studio.QuizGenerationRequest(
                        owner_id="u1",
                        crystals=[{"crystal_id": "c", "title": "t", "summary": "s", "anchor_ids": []}],
                        difficulty="Easy",
                        count=1,
                    )
                )
            except Exception:
                pass  # persistence is irrelevant to the config assertion
        _, call_kwargs = mock_client.models.generate_content.call_args
        config = call_kwargs.get("config")
        self.assertIsNotNone(config, "quiz generation must pass a GenerateContentConfig")
        thinking = getattr(config, "thinking_config", None)
        self.assertIsNotNone(thinking, "quiz config must cap thinking — uncapped deliberation bills as output")
        level = getattr(thinking, "thinking_level", None)
        # Easy difficulty routes lite → MINIMAL; the family-floor contract is
        # probed separately in the anchors pins.
        self.assertEqual(str(getattr(level, "value", level)).upper(), "MINIMAL")

    def test_generate_quiz_items_persists_hints_rationales_and_mandatory_anchors(self):
        fake_crystals = [
            {
                "crystal_id": "cry-1",
                "title": "Cloud Run Scaling",
                "summary": "Cloud Run scales to zero when minInstanceCount is 0.",
                "anchor_ids": ["anc-1"],
            }
        ]
        llm_payload = {
            "items": [
                {
                    "topic": "Cloud Run Scaling",
                    "difficulty": "Hard",
                    "item_format": "MCQ",
                    "stem": "Which setting guarantees $0 idle compute on Cloud Run?",
                    "choices": ["minInstanceCount: 0", "minInstanceCount: 1", "maxInstanceCount: 0", "cpu: 4"],
                    "correct_answer": "minInstanceCount: 0",
                    "hint": "Look at the lower scaling bound.",
                    "distractor_rationales": {
                        "minInstanceCount: 1": "Keeps 1 warm container billed 24/7.",
                        "maxInstanceCount: 0": "Invalid upper bound.",
                        "cpu: 4": "Controls vCPU allocation, not idle scaling.",
                    },
                    "anchor_ids": ["anc-1"],
                }
            ]
        }
        mock_response = MagicMock(text=json.dumps(llm_payload))
        mock_client = MagicMock()
        mock_client.models.generate_content.return_value = mock_response

        with (
            patch("extractor.llm.llm_stages.get_ocr_vertex_client", return_value=mock_client),
            patch("extractor.surreal_db.save_exam_items", return_value=1) as mock_save,
        ):
            items = quiz_studio.generate_and_persist_quiz(
                quiz_studio.QuizGenerationRequest(
                    owner_id="u1",
                    crystals=fake_crystals,
                    difficulty="Hard",
                    count=1,
                    formats=["MCQ"],
                    focus_prompt="Focus on serverless cost",
                )
            )

        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["hint"], "Look at the lower scaling bound.")
        self.assertEqual(items[0]["anchor_ids"], ["anc-1"])
        mock_save.assert_called_once()

    def test_generate_quiz_canonicalizes_llm_answer_keys_to_choice_text(self):
        llm_payload = {
            "items": [
                {
                    "topic": "Scaling",
                    "item_format": "MCQ",
                    "stem": "Which setting scales to zero?",
                    "choices": ["Scale to zero", "Keep one warm", "Use four CPUs"],
                    "correct_answer": "a",
                    "anchor_ids": ["anc-1"],
                },
                {
                    "topic": "Scaling",
                    "item_format": "Multi-Select",
                    "stem": "Which settings are valid?",
                    "choices": ["Alpha mode", "Beta mode", "Gamma mode"],
                    "correct_answer": ["A) Alpha mode", "gamma mode"],
                    "anchor_ids": ["anc-1"],
                },
            ]
        }
        mock_response = MagicMock(text=json.dumps(llm_payload))
        mock_client = MagicMock()
        mock_client.models.generate_content.return_value = mock_response
        crystals = [{"crystal_id": "cry-1", "anchor_ids": ["anc-1"]}]

        with (
            patch("extractor.llm.llm_stages.get_ocr_vertex_client", return_value=mock_client),
            patch("extractor.surreal_db.save_exam_items", return_value=2),
        ):
            items = quiz_studio.generate_and_persist_quiz(
                quiz_studio.QuizGenerationRequest(owner_id="u1", crystals=crystals, count=2, formats=["MCQ"])
            )

        self.assertEqual(items[0]["correct_answer"], "Scale to zero")
        self.assertEqual(items[1]["correct_answer"], ["Alpha mode", "Gamma mode"])
        prompt = mock_client.models.generate_content.call_args.kwargs["contents"][0]
        self.assertIn("correct_answer must exactly match one or more choice strings", prompt)

    def test_generate_quiz_drops_unwinnable_choice_items(self):
        # The canonicalizer passes unmatched LLM keys through verbatim; grading
        # is normalized equality against the submitted choice, so such items
        # can never score correct and must be dropped rather than persisted.
        llm_payload = {
            "items": [
                {
                    "topic": "Scaling",
                    "item_format": "MCQ",
                    "stem": "Unwinnable: ordinal beyond range.",
                    "choices": ["Alpha mode", "Beta mode"],
                    "correct_answer": "E",
                    "anchor_ids": ["anc-1"],
                },
                {
                    "topic": "Scaling",
                    "item_format": "Multi-Select",
                    "stem": "Unwinnable: one key matches no choice.",
                    "choices": ["Alpha mode", "Beta mode"],
                    "correct_answer": ["Alpha mode", "nonexistent mode"],
                    "anchor_ids": ["anc-1"],
                },
                {
                    "topic": "Scaling",
                    "item_format": "MCQ",
                    "stem": "Winnable: exact member.",
                    "choices": ["Alpha mode", "Beta mode"],
                    "correct_answer": "beta mode",
                    "anchor_ids": ["anc-1"],
                },
            ]
        }
        mock_response = MagicMock(text=json.dumps(llm_payload))
        mock_client = MagicMock()
        mock_client.models.generate_content.return_value = mock_response
        crystals = [{"crystal_id": "cry-1", "anchor_ids": ["anc-1"]}]

        with (
            patch("extractor.llm.llm_stages.get_ocr_vertex_client", return_value=mock_client),
            patch("extractor.surreal_db.save_exam_items", return_value=3),
        ):
            items = quiz_studio.generate_and_persist_quiz(
                quiz_studio.QuizGenerationRequest(owner_id="u1", crystals=crystals, count=2, formats=["MCQ"])
            )

        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["stem"], "Winnable: exact member.")

    def test_generate_quiz_sanitizes_malformed_llm_field_types(self):
        llm_payload = {
            "items": [
                {
                    "topic": "Scaling",
                    "item_format": "MCQ",
                    "stem": "Which setting scales to zero?",
                    # Mixed-type choice list: coercion must stringify every
                    # member. (A single-choice MCQ would now trip the round-14
                    # degeneracy floor, so this pin uses two choices.)
                    "choices": [1, "2"],
                    "correct_answer": 1,
                    "hint": "Hint",
                    "distractor_rationales": ["not", "a", "dict"],
                    "anchor_ids": "anc-1",
                }
            ]
        }
        mock_response = MagicMock(text=json.dumps(llm_payload))
        mock_client = MagicMock()
        mock_client.models.generate_content.return_value = mock_response
        crystals = [{"crystal_id": "cry-1", "anchor_ids": ["anc-1"]}]

        with (
            patch("extractor.llm.llm_stages.get_ocr_vertex_client", return_value=mock_client),
            patch("extractor.surreal_db.save_exam_items", return_value=1),
        ):
            items = quiz_studio.generate_and_persist_quiz(
                quiz_studio.QuizGenerationRequest(owner_id="u1", crystals=crystals, count=1, formats=["MCQ"])
            )

        self.assertEqual(items[0]["choices"], ["1", "2"])
        self.assertEqual(items[0]["correct_answer"], "1")
        self.assertEqual(items[0]["distractor_rationales"], {})
        self.assertEqual(items[0]["anchor_ids"], ["anc-1"])

    def test_generate_quiz_rejects_malformed_or_empty_llm_payloads(self):
        fake_crystals = [{"crystal_id": "cry-1", "anchor_ids": ["anc-1"]}]
        request = quiz_studio.QuizGenerationRequest(
            owner_id="u1",
            crystals=fake_crystals,
            difficulty="Medium",
            count=1,
            formats=["MCQ"],
        )
        for response_text in (
            "not-json",
            json.dumps({"items": []}),
            json.dumps({"unexpected": True}),
            # Every item normalizes to an empty answer key — the browser's
            # unanswered sentinel would otherwise mark skips correct.
            json.dumps({"items": [{"item_format": "MCQ", "stem": "x", "choices": ["a"], "correct_answer": None}]}),
        ):
            with self.subTest(response_text=response_text):
                mock_response = MagicMock(text=response_text)
                mock_client = MagicMock()
                mock_client.models.generate_content.return_value = mock_response
                with (
                    patch("extractor.llm.llm_stages.get_ocr_vertex_client", return_value=mock_client),
                    patch("extractor.surreal_db.save_exam_items", return_value=1) as mock_save,
                    self.assertRaisesRegex(RuntimeError, "Quiz generation returned"),
                ):
                    quiz_studio.generate_and_persist_quiz(request)
                mock_save.assert_not_called()

    def test_generate_quiz_drops_items_with_empty_answer_keys(self):
        llm_payload = {
            "items": [
                {
                    "topic": "Scaling",
                    "item_format": "MCQ",
                    "stem": "Which setting scales to zero?",
                    "choices": ["Scale to zero", "Keep one warm"],
                    "correct_answer": "Scale to zero",
                    "anchor_ids": ["anc-1"],
                },
                {
                    "topic": "Scaling",
                    "item_format": "Multi-Select",
                    "stem": "Which settings are valid?",
                    "choices": ["Alpha mode", "Beta mode"],
                    "correct_answer": None,
                    "anchor_ids": ["anc-1"],
                },
            ]
        }
        mock_response = MagicMock(text=json.dumps(llm_payload))
        mock_client = MagicMock()
        mock_client.models.generate_content.return_value = mock_response
        crystals = [{"crystal_id": "cry-1", "anchor_ids": ["anc-1"]}]

        with (
            patch("extractor.llm.llm_stages.get_ocr_vertex_client", return_value=mock_client),
            patch("extractor.surreal_db.save_exam_items", return_value=1) as mock_save,
        ):
            items = quiz_studio.generate_and_persist_quiz(
                quiz_studio.QuizGenerationRequest(owner_id="u1", crystals=crystals, count=2, formats=["MCQ"])
            )

        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["correct_answer"], "Scale to zero")
        self.assertEqual(len(mock_save.call_args[0][1]), 1)

    def test_mock_exam_session_shuffles_and_hides_answers_until_submit(self):
        stored_items = [
            {
                "item_id": "item-1",
                "stem": "Q1",
                "item_format": "MCQ",
                "choices": ["A", "B", "C", "D"],
                "correct_answer": "A",
                "hint": "Hint 1",
                "distractor_rationales": {"B": "Why not B"},
                "anchor_ids": ["anc-1"],
            },
            {
                "item_id": "item-2",
                "stem": "Q2",
                "item_format": "Short Answer",
                "choices": [],
                "correct_answer": "SurrealDB",
                "hint": "Hint 2",
                "distractor_rationales": {},
                "anchor_ids": ["anc-2"],
            },
        ]
        session_payload = quiz_studio.build_mock_exam_session(stored_items, seed=42)
        self.assertEqual(len(session_payload["questions"]), 2)
        for q in session_payload["questions"]:
            self.assertNotIn("correct_answer", q)
            self.assertNotIn("distractor_rationales", q)
            self.assertIn("hint", q)

    def test_grade_mock_exam_returns_cited_review_with_tombstone_fallback(self):
        stored_items = [
            {
                "item_id": "item-1",
                "stem": "Q1",
                "item_format": "MCQ",
                "choices": ["A", "B"],
                "correct_answer": "A",
                "hint": "Hint 1",
                "distractor_rationales": {"B": "Wrong"},
                "anchor_ids": ["anc-1"],
            }
        ]
        anchors_by_id = {
            "anc-1": {
                "anchor_id": "anc-1",
                "source_id": "src-1",
                "quote": "Verbatim proof quote.",
                "page_num": 2,
                "gcs_status": "purged",
                "sha256": "deadbeef",
            }
        }
        with patch("extractor.surreal_db.record_attempt") as mock_attempt:
            graded = quiz_studio.grade_mock_exam_submission(
                owner_id="u1",
                session_id="sess-1",
                items=stored_items,
                answers={"item-1": "B"},
                anchors_by_id=anchors_by_id,
            )

        self.assertEqual(graded["score"], 0)
        self.assertEqual(graded["total"], 1)
        self.assertFalse(graded["results"][0]["is_correct"])
        self.assertEqual(graded["results"][0]["evidence"][0]["card_type"], "tombstone")
        mock_attempt.assert_called_once()

    def test_answers_match_rejects_empty_normalized_keys(self):
        """Legacy/corrupt items with blank answer keys must not score skips correct."""
        self.assertFalse(quiz_studio._answers_match("", "", "MCQ"))
        self.assertFalse(quiz_studio._answers_match("...", "...", "MCQ"))
        self.assertFalse(quiz_studio._answers_match([], [], "Multi-Select"))
        self.assertFalse(quiz_studio._answers_match(["..."], ["..."], "Multi-Select"))
        self.assertTrue(quiz_studio._answers_match("Paris", "paris.", "MCQ"))
        self.assertTrue(quiz_studio._answers_match(["A", "B"], ["b", "a"], "Multi-Select"))

    def test_grade_submission_rejects_bool_ratings(self):
        """Boolean ratings must not pass the int check into FSRS storage."""
        stored_items = [
            {
                "item_id": "item-1",
                "stem": "Q1",
                "item_format": "MCQ",
                "choices": ["A", "B"],
                "correct_answer": "A",
                "anchor_ids": [],
            }
        ]
        with patch("extractor.surreal_db.record_attempt") as mock_attempt:
            quiz_studio.grade_mock_exam_submission(
                owner_id="u1",
                session_id="sess-1",
                items=stored_items,
                answers={"item-1": "A"},
                ratings={"item-1": True},
            )
        attempt = mock_attempt.call_args.args[0]
        # Correct answer defaults rating to 3, not bool True coerced through int checks.
        self.assertEqual(attempt.rating, 3)
        self.assertIsInstance(attempt.rating, int)

    def test_export_exam_markdown_toggleable_answer_key(self):
        items = [
            {
                "item_id": "item-1",
                "stem": "What is KORDA?",
                "item_format": "MCQ",
                "choices": ["Refinery", "Podcast"],
                "correct_answer": "Refinery",
                "hint": "Think knowledge.",
                "anchor_ids": ["anc-1"],
            }
        ]
        no_key = quiz_studio.export_exam_markdown(items, include_answers=False)
        with_key = quiz_studio.export_exam_markdown(items, include_answers=True)
        self.assertNotIn("## Answer Key", no_key)
        self.assertIn("## Answer Key", with_key)
        self.assertIn("Refinery", with_key)

    def test_export_answer_key_multi_select_renders_joined_not_repr(self):
        """A list-valued correct_answer must render as readable text in the
        exported answer key — interpolating the raw list leaks the Python
        repr (['a', 'b']) into user-facing Markdown."""
        items = [
            {
                "item_id": "item-ms",
                "stem": "Select all storage classes.",
                "item_format": "Multi-Select",
                "choices": ["Standard", "Nearline", "Archive"],
                "correct_answer": ["Standard", "Nearline"],
                "anchor_ids": [],
            }
        ]
        exported = quiz_studio.export_exam_markdown(items, include_answers=True)
        self.assertIn("Standard, Nearline", exported)
        self.assertNotIn("['Standard'", exported)
        self.assertNotIn("repr", exported.lower().split("## Answer Key")[-1][:200])

    def test_quiz_generate_api_enforces_budget_and_rate_limit(self):
        import json
        from types import SimpleNamespace

        from django.test import RequestFactory

        from extractor import views
        from extractor.views import view_common

        rf = RequestFactory()
        req = rf.post(
            "/api/v1/quiz/generate/",
            data=json.dumps({"difficulty": "Medium", "count": 3}),
            content_type="application/json",
        )
        req.user = SimpleNamespace(is_authenticated=True, id=1, username="u1")
        # The paid lanes gate on the atomic verdict primitive post-round-18 —
        # patching only the legacy bool wrapper leaves the verdict open.
        from extractor.views.view_guards import BudgetGateVerdict

        denied = lambda user: BudgetGateVerdict(exceeded=True, unreadable=False)  # noqa: E731
        open_gate = lambda user: BudgetGateVerdict(exceeded=False, unreadable=False)  # noqa: E731
        with patch.object(view_common, "budget_gate_verdict", new=denied):
            resp = views.QuizGenerateAPIView.as_view()(req)
        self.assertEqual(resp.status_code, 402)

        with (
            patch.object(view_common, "budget_gate_verdict", new=open_gate),
            patch.object(view_common, "consume_distributed_rate_limit_slot", return_value=False),
        ):
            resp2 = views.QuizGenerateAPIView.as_view()(req)
        self.assertEqual(resp2.status_code, 429)

    def test_quiz_generate_api_returns_503_when_vertex_unavailable_and_400_on_bad_count(self):
        import json
        from types import SimpleNamespace

        from django.test import RequestFactory

        from extractor import views
        from extractor.views import view_common

        rf = RequestFactory()
        user = SimpleNamespace(is_authenticated=True, id=1, username="u1")

        bad_req = rf.post(
            "/api/v1/quiz/generate/",
            data=json.dumps({"difficulty": "Medium", "count": True}),
            content_type="application/json",
        )
        bad_req.user = user
        with (
            patch.object(view_common, "is_budget_exceeded", return_value=False),
            patch.object(view_common, "consume_distributed_rate_limit_slot", return_value=True),
        ):
            bad_resp = views.QuizGenerateAPIView.as_view()(bad_req)
        self.assertEqual(bad_resp.status_code, 400)

        # Ad-hoc client crystals are rejected (AUD-434); seed a verified,
        # anchor-grounded crystal so generation reaches the mocked LLM call.

        surreal_offline_store.offline_korda_crystals["c-verified-1"] = {
            "crystal_id": "c-verified-1",
            "owner_id": "1",
            "doc_slug": "",
            "title": "T",
            "summary": "S",
            "status": "verified",
            "tags": [],
            "anchor_ids": ["a1"],
        }
        unavail_req = rf.post(
            "/api/v1/quiz/generate/",
            data=json.dumps({"difficulty": "Medium", "count": 2}),
            content_type="application/json",
        )
        unavail_req.user = user
        with (
            patch.object(view_common, "is_budget_exceeded", return_value=False),
            patch.object(view_common, "consume_distributed_rate_limit_slot", return_value=True),
            patch(
                "extractor.documents.quiz_studio.generate_and_persist_quiz",
                side_effect=ValueError("Vertex unavailable"),
            ),
        ):
            unavail_resp = views.QuizGenerateAPIView.as_view()(unavail_req)
        self.assertEqual(unavail_resp.status_code, 503)

    def test_load_quiz_crystals_honors_explicit_selection(self):
        from extractor.views import view_quiz

        crystals = [{"crystal_id": "cry-a"}, {"crystal_id": "cry-b"}]
        with patch("extractor.surreal_db.list_crystals_for_user", return_value=crystals) as mock_list:
            selected = view_quiz._load_quiz_crystals("u1", {"crystal_ids": ["cry-b", "missing"]})
        self.assertEqual([c["crystal_id"] for c in selected], ["cry-b"])
        # The explicit id set must reach the accessor directly: a recency
        # scan + intersect drops valid selections that aged past the window.
        self.assertEqual(mock_list.call_args.kwargs["crystal_ids"], ["cry-b", "missing"])
        self.assertNotIn("limit", mock_list.call_args.kwargs)

        with patch("extractor.surreal_db.list_crystals_for_user", return_value=crystals):
            self.assertEqual(view_quiz._load_quiz_crystals("u1", {"crystal_ids": ["missing"]}), [])

    def test_quiz_generate_api_rejects_unmatched_crystal_ids(self):
        import json
        from types import SimpleNamespace

        from django.test import RequestFactory

        from extractor import views
        from extractor.views import view_common

        rf = RequestFactory()
        req = rf.post(
            "/api/v1/quiz/generate/",
            data=json.dumps({"count": 1, "crystal_ids": ["missing"]}),
            content_type="application/json",
        )
        req.user = SimpleNamespace(is_authenticated=True, id=11, username="u11")
        with (
            patch.object(view_common, "get_request_actor_id", return_value="u11"),
            patch.object(view_common, "is_budget_exceeded", return_value=False),
            patch.object(view_common, "consume_distributed_rate_limit_slot", return_value=True),
            patch("extractor.surreal_db.list_crystals_for_user", return_value=[{"crystal_id": "cry-1"}]),
            patch("extractor.documents.quiz_studio.generate_and_persist_quiz") as mock_gen,
        ):
            resp = views.QuizGenerateAPIView.as_view()(req)
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(json.loads(resp.content)["error"], "No matching verified crystals selected.")
        mock_gen.assert_not_called()

    def test_quiz_rate_rejects_invalid_rating_values(self):
        import json
        from types import SimpleNamespace

        from django.test import RequestFactory

        from extractor import views
        from extractor.views import view_common

        rf = RequestFactory()
        user = SimpleNamespace(is_authenticated=True, id=12, username="u12")
        with (
            patch.object(view_common, "get_request_actor_id", return_value="u12"),
            patch.object(view_common, "consume_distributed_rate_limit_slot", return_value=True),
            patch("extractor.surreal_db.update_attempt_rating") as mock_update,
        ):
            for rating in (0, 5, "4", 2.5, True, None):
                req = rf.post(
                    "/api/v1/quiz/rate/",
                    data=json.dumps({"session_id": "s", "item_id": "i", "rating": rating}),
                    content_type="application/json",
                )
                req.user = user
                resp = views.QuizRateAPIView.as_view()(req)
                self.assertEqual(resp.status_code, 400)
        mock_update.assert_not_called()

    def test_quiz_rate_returns_409_for_superseded_attempt(self):
        import json
        from types import SimpleNamespace

        from django.test import RequestFactory, override_settings

        from extractor import surreal_db, views
        from extractor.views import view_common

        surreal_offline_store.clear_all()
        rf = RequestFactory()
        user = SimpleNamespace(is_authenticated=True, id=9, username="u9")
        with override_settings(SURREALDB_OFFLINE=True):
            surreal_db.save_exam_items(
                "9",
                [
                    {
                        "item_id": "item-9",
                        "topic": "FSRS",
                        "difficulty": "Easy",
                        "item_format": "MCQ",
                        "stem": "Q?",
                        "choices": ["A", "B"],
                        "correct_answer": "A",
                        "hint": "",
                        "distractor_rationales": {},
                        "anchor_ids": [],
                    }
                ],
            )
            for attempt_id, session_id in (("att-old", "sess-old"), ("att-new", "sess-new")):
                surreal_db.record_attempt(
                    surreal_db.ExamAttempt(
                        attempt_id=attempt_id,
                        session_id=session_id,
                        item_id="item-9",
                        owner_id="9",
                        is_correct=True,
                        rating=3,
                    )
                )
            rate_req = rf.post(
                "/api/v1/quiz/rate/",
                data=json.dumps({"session_id": "sess-old", "item_id": "item-9", "rating": 4}),
                content_type="application/json",
            )
            rate_req.user = user
            with patch.object(view_common, "consume_distributed_rate_limit_slot", return_value=True):
                resp = views.QuizRateAPIView.as_view()(rate_req)
            self.assertEqual(resp.status_code, 409)
            self.assertIn("newer attempt", json.loads(resp.content)["error"].lower())

            latest_req = rf.post(
                "/api/v1/quiz/rate/",
                data=json.dumps({"session_id": "sess-new", "item_id": "item-9", "rating": 4}),
                content_type="application/json",
            )
            latest_req.user = user
            with patch.object(view_common, "consume_distributed_rate_limit_slot", return_value=True):
                latest_resp = views.QuizRateAPIView.as_view()(latest_req)
            self.assertEqual(latest_resp.status_code, 200)

    def test_quiz_rate_returns_404_for_missing_attempt(self):
        import json
        from types import SimpleNamespace

        from django.test import RequestFactory, override_settings

        from extractor import surreal_db, views
        from extractor.views import view_common

        surreal_offline_store.clear_all()
        rf = RequestFactory()
        user = SimpleNamespace(is_authenticated=True, id=10, username="u10")
        with override_settings(SURREALDB_OFFLINE=True):
            rate_req = rf.post(
                "/api/v1/quiz/rate/",
                data=json.dumps({"session_id": "sess-x", "item_id": "item-x", "rating": 4}),
                content_type="application/json",
            )
            rate_req.user = user
            with patch.object(view_common, "consume_distributed_rate_limit_slot", return_value=True):
                resp = views.QuizRateAPIView.as_view()(rate_req)
            self.assertEqual(resp.status_code, 404)
            self.assertFalse(surreal_db.attempt_session_exists(session_id="sess-x", item_id="item-x", owner_id="10"))

    def test_quiz_submit_api_offline_roundtrip(self):
        import json
        from types import SimpleNamespace

        from django.test import RequestFactory, override_settings

        from extractor import surreal_db, views
        from extractor.views import view_common

        surreal_offline_store.clear_all()
        rf = RequestFactory()
        user = SimpleNamespace(is_authenticated=True, id=7, username="u7")
        with override_settings(SURREALDB_OFFLINE=True):
            surreal_db.save_exam_items(
                "7",
                [
                    {
                        "item_id": "item-1",
                        "topic": "Security",
                        "difficulty": "Medium",
                        "item_format": "MCQ",
                        "stem": "Which role?",
                        "choices": ["A", "B"],
                        "correct_answer": "A",
                        "hint": "Least privilege",
                        "distractor_rationales": {"B": "Too broad"},
                        "anchor_ids": [],
                    }
                ],
            )
            req = rf.post(
                "/api/v1/quiz/submit/",
                data=json.dumps({"session_id": "s1", "item_ids": ["item-1"], "answers": {"item-1": "A"}}),
                content_type="application/json",
            )
            req.user = user
            with patch.object(view_common, "consume_distributed_rate_limit_slot", return_value=True):
                resp = views.QuizSubmitAPIView.as_view()(req)
        self.assertEqual(resp.status_code, 200)
        data = json.loads(resp.content)
        self.assertEqual(data["score"], 1)
        self.assertEqual(data["total"], 1)

    def test_quiz_submit_idempotency_and_rate_endpoint_offline(self):
        import json
        from types import SimpleNamespace

        from django.test import RequestFactory, override_settings

        from extractor import surreal_db, views
        from extractor.views import view_common

        surreal_offline_store.clear_all()
        rf = RequestFactory()
        user = SimpleNamespace(is_authenticated=True, id=8, username="u8")
        with override_settings(SURREALDB_OFFLINE=True):
            surreal_db.save_exam_items(
                "8",
                [
                    {
                        "item_id": "item-8",
                        "topic": "FSRS",
                        "difficulty": "Easy",
                        "item_format": "Short Answer",
                        "stem": "What does FSRS stand for?",
                        "choices": [],
                        "correct_answer": "Free Spaced Repetition Scheduler",
                        "hint": "Spaced repetition",
                        "distractor_rationales": {},
                        "anchor_ids": [],
                    }
                ],
            )
            with patch.object(view_common, "consume_distributed_rate_limit_slot", return_value=True):
                req1 = rf.post(
                    "/api/v1/quiz/submit/",
                    data=json.dumps(
                        {
                            "session_id": "s-idem",
                            "item_ids": ["item-8"],
                            "answers": {"item-8": "  free spaced   repetition scheduler "},
                        }
                    ),
                    content_type="application/json",
                )
                req1.user = user
                r1 = views.QuizSubmitAPIView.as_view()(req1)
                self.assertEqual(r1.status_code, 200)
                self.assertEqual(json.loads(r1.content)["score"], 1)

                # Resubmitting the same session_id + item_id updates idempotently instead of duplicating.
                r2 = views.QuizSubmitAPIView.as_view()(req1)
                self.assertEqual(r2.status_code, 200)
                self.assertEqual(len(surreal_offline_store.offline_korda_attempts), 1)

                # Rate endpoint updates FSRS rating cleanly.
                rate_req = rf.post(
                    "/api/v1/quiz/rate/",
                    data=json.dumps({"session_id": "s-idem", "item_id": "item-8", "rating": 4}),
                    content_type="application/json",
                )
                rate_req.user = user
                rate_resp = views.QuizRateAPIView.as_view()(rate_req)
                self.assertEqual(rate_resp.status_code, 200)
                self.assertEqual(json.loads(rate_resp.content)["rating"], 4)
                self.assertEqual(surreal_offline_store.offline_korda_exam_items["item-8"]["fsrs_reps"], 1)
                self.assertAlmostEqual(
                    surreal_offline_store.offline_korda_exam_items["item-8"]["fsrs_stability"], 2.6, places=2
                )


class GradeAttemptPersistenceTests(SimpleTestCase):
    """The grade row must honestly signal whether the attempt was persisted —
    a delete race must not present a grade whose later review references 404."""

    def _grade(self, recorded, surviving, persisted=None):
        item = {"item_id": "i1", "stem": "Q", "correct_answer": "A", "item_format": "MCQ"}
        with (
            patch("extractor.surreal_db.record_attempt", return_value=recorded),
            patch("extractor.surreal_db.get_exam_items_by_ids", return_value=surviving),
            patch("extractor.surreal_db.get_session_attempt", return_value=persisted),
        ):
            return quiz_studio._grade_single_item(
                owner_id="o1",
                session_id="s1",
                item=item,
                answers={"i1": "A"},
                rating_map={},
                anchor_map={},
            )

    def test_created_attempt_marks_recorded(self):
        _correct, row = self._grade(recorded=True, surviving=None)
        self.assertTrue(row["attempt_recorded"])

    def test_deduped_attempt_still_counts_as_recorded(self):
        # Dedupe means the attempt exists — the grade remains fully valid.
        _correct, row = self._grade(recorded=False, surviving=[{"item_id": "i1"}], persisted={"is_correct": True})
        self.assertTrue(row["attempt_recorded"])

    def test_unpersisted_non_dedupe_refusal_does_not_claim_recorded(self):
        # The store refused, the item survives, yet no attempt row exists: a
        # transient inconsistency where the attempt genuinely never landed.
        # Affirming recorded=True would let later review references 404 —
        # ambiguity must not resolve affirmative (round-12 B4).
        _correct, row = self._grade(recorded=False, surviving=[{"item_id": "i1"}], persisted=None)
        self.assertFalse(row["attempt_recorded"])

    def test_deduped_resubmission_reports_persisted_grade_not_recomputed(self):
        # Editing an answer and resubmitting recomputes is_correct, but the
        # store refuses the write: FSRS already consumed the FIRST outcome.
        # Reporting the recomputed grade would diverge the UI from the durable
        # record, so the row must carry the persisted outcome — here the fresh
        # answer is correct while the persisted attempt is incorrect.
        correct, row = self._grade(recorded=False, surviving=[{"item_id": "i1"}], persisted={"is_correct": False})
        self.assertFalse(correct)
        self.assertFalse(row["is_correct"])
        # The attempt row does not retain the submitted answer, so the card
        # shows the resubmission's answer beside the first submission's grade —
        # it must carry the dedupe marker explaining the divergence.
        self.assertTrue(row["attempt_deduped"])

    def test_first_submission_and_deleted_item_do_not_mark_deduped(self):
        _correct, row = self._grade(recorded=True, surviving=[{"item_id": "i1"}])
        self.assertFalse(row["attempt_deduped"])
        _correct, row = self._grade(recorded=False, surviving=[])
        self.assertFalse(row["attempt_deduped"])

    def test_deleted_item_marks_unpersisted(self):
        _correct, row = self._grade(recorded=False, surviving=[])
        self.assertFalse(row["attempt_recorded"])


class QuizQualityFloorTests(SimpleTestCase):
    """Round-14 QUIZ-F4 floor pins: degenerate items die at admission,
    and a crippled yield fails the generation rather than silently billing."""

    def _run_generation(self, llm_payload, count):
        mock_response = MagicMock(text=json.dumps(llm_payload))
        mock_client = MagicMock()
        mock_client.models.generate_content.return_value = mock_response
        crystals = [{"crystal_id": "cry-1", "anchor_ids": ["anc-1"]}]
        with (
            patch("extractor.llm.llm_stages.get_ocr_vertex_client", return_value=mock_client),
            patch("extractor.surreal_db.save_exam_items", return_value=3),
        ):
            return quiz_studio.generate_and_persist_quiz(
                quiz_studio.QuizGenerationRequest(owner_id="u1", crystals=crystals, count=count, formats=["MCQ"])
            )

    def _item(self, **overrides):
        base = {
            "topic": "T",
            "item_format": "MCQ",
            "stem": "Which mode scales?",
            "choices": ["Alpha mode", "Beta mode"],
            "correct_answer": "beta mode",
            "anchor_ids": ["anc-1"],
        }
        base.update(overrides)
        return base

    def test_empty_stem_items_dropped(self):
        payload = {
            "items": [
                self._item(stem=""),
                self._item(stem="   "),
                self._item(),
            ]
        }
        items = self._run_generation(payload, count=2)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["stem"], "Which mode scales?")

    def test_choice_format_below_choice_floor_dropped(self):
        payload = {
            "items": [
                # Zero choices: would silently degrade into a free-text input.
                self._item(choices=[], correct_answer="anything"),
                # Single choice: answerable without reading anything.
                self._item(choices=["Alpha mode"], correct_answer="Alpha mode"),
                self._item(),
            ]
        }
        items = self._run_generation(payload, count=2)
        self.assertEqual(len(items), 1)

    def test_duplicate_choices_count_as_one(self):
        # CodeRabbit on #609: ["Paris", "Paris"] is one real choice wearing
        # two labels — a degenerate single-choice item the raw count would
        # wave through the floor.
        payload = {
            "items": [
                self._item(choices=["Alpha mode", "Alpha mode"], correct_answer="Alpha mode"),
                self._item(choices=["alpha mode", "Alpha Mode "], correct_answer="alpha mode"),
                self._item(),
            ]
        }
        items = self._run_generation(payload, count=2)
        self.assertEqual(len(items), 1)

    def test_substantively_distinct_choices_pass_the_floor(self):
        # Inverse pin: normalization is whitespace+case only — choices that
        # differ in substance must still pass, or the floor over-drops.
        payload = {
            "items": [
                self._item(choices=["Alpha mode", "Beta mode"], correct_answer="Alpha mode"),
                self._item(),
            ]
        }
        items = self._run_generation(payload, count=2)
        self.assertEqual(len(items), 2)

    def test_free_text_format_carries_no_choice_floor(self):
        payload = {
            "items": [
                self._item(item_format="Short Answer", choices=[], correct_answer="because scaling"),
                self._item(item_format="Short Answer", choices=[], correct_answer="second valid answer"),
                self._item(),
            ]
        }
        items = self._run_generation(payload, count=3)
        self.assertEqual(len(items), 3)

    def test_crippled_yield_rejects_generation(self):
        # Asking for 8 and getting 2 usable is a failed generation, not a
        # silently degraded exam — the user paid full spend for a 25% yield.
        payload = {"items": [self._item(), self._item(stem="Second valid question?")]}
        with self.assertRaises(quiz_studio.InsufficientUsableItemsError):
            self._run_generation(payload, count=8)

    def test_odd_count_below_half_rejected(self):
        # 1-of-3 is 33% — below half of an odd request. Floor division would
        # admit it (3 // 2 == 1); the exact comparison must not (CodeRabbit on #609).
        payload = {"items": [self._item(), self._item(stem=""), self._item(stem="  ")]}
        with self.assertRaises(quiz_studio.InsufficientUsableItemsError):
            self._run_generation(payload, count=3)

    def test_half_yield_survives(self):
        payload = {
            "items": [
                self._item(),
                self._item(stem="Second valid question?"),
                self._item(stem=""),
                self._item(stem=""),
            ]
        }
        # 4 requested, floor at 2, exactly 2 usable — the boundary survives.
        items = self._run_generation(payload, count=4)
        self.assertEqual(len(items), 2)


class QuizSpendHonestyTests(SimpleTestCase):
    """Round-14 QUIZ-F3 pins: absent usage metadata still floors input spend
    from the known prompt length, and the served tier reaches the ledger."""

    def test_missing_usage_metadata_floors_input_tokens(self):
        response = MagicMock()
        response.usage_metadata = None
        response.text = ""
        with patch("extractor.llm.llm_gateway.record_llm_spend") as mock_record:
            quiz_studio._record_quiz_generation_spend("gemini-3.8-flash", response, prompt_chars=4000)
        mock_record.assert_called_once()
        _, kwargs = mock_record.call_args
        args = mock_record.call_args[0]
        # chars/4 input floor: 4000 chars -> 1000 input tokens.
        self.assertEqual(args[1], 1000)
        # Empty body: nothing to estimate — zero is the honest output count.
        self.assertEqual(args[2], 0)
        self.assertFalse(kwargs.get("served_flex", False))

    def test_missing_usage_metadata_estimates_output_from_returned_text(self):
        # CodeRabbit on #609: a metadata-less response carrying a full quiz
        # body bills real output — the streaming-equivalent contract says
        # usage preferred, chars/4 estimate when absent.
        response = MagicMock()
        response.usage_metadata = None
        response.text = "x" * 800
        with patch("extractor.llm.llm_gateway.record_llm_spend") as mock_record:
            quiz_studio._record_quiz_generation_spend("gemini-3.8-flash", response, prompt_chars=4000)
        args = mock_record.call_args[0]
        self.assertEqual(args[1], 1000)
        self.assertEqual(args[2], 200)  # 800 chars -> 200 estimated output tokens

    def test_zero_prompt_chars_no_floor(self):
        response = MagicMock()
        response.usage_metadata = None
        response.text = ""
        with patch("extractor.llm.llm_gateway.record_llm_spend") as mock_record:
            quiz_studio._record_quiz_generation_spend("gemini-3.8-flash", response, prompt_chars=0)
        args = mock_record.call_args[0]
        self.assertEqual(args[1], 0)

    def test_flex_traffic_reaches_ledger(self):
        usage = MagicMock()
        usage.prompt_token_count = 100
        usage.candidates_token_count = 50
        usage.traffic_type = "ON_DEMAND_FLEX"
        response = MagicMock()
        response.usage_metadata = usage
        response.text = ""
        with patch("extractor.llm.llm_gateway.record_llm_spend") as mock_record:
            quiz_studio._record_quiz_generation_spend("gemini-3.8-flash", response, prompt_chars=400)
        kwargs = mock_record.call_args[1]
        self.assertTrue(kwargs.get("served_flex"))
        # Provider-observed usage wins over the estimate floor.
        args = mock_record.call_args[0]
        self.assertEqual(args[1], 100)
