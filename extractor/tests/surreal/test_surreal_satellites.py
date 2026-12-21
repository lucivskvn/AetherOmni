"""Unit tests for pure helpers in the surreal_* satellite modules."""

from datetime import UTC, datetime
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from extractor.surreal import (
    surreal_audit,
    surreal_cache,
    surreal_documents,
    surreal_exam,
    surreal_memory,
    surreal_offline_store,
    surreal_provenance_anchors,
    surreal_rate_limit,
)


class RateLimitResultParsingTests(SimpleTestCase):
    def test_extract_stmt_decision_bool_passthrough(self):
        self.assertIs(surreal_rate_limit._extract_stmt_decision(True, 10), True)
        self.assertIs(surreal_rate_limit._extract_stmt_decision(False, 10), False)

    def test_extract_stmt_decision_list_of_bool(self):
        self.assertIs(surreal_rate_limit._extract_stmt_decision([True], 10), True)
        self.assertIs(surreal_rate_limit._extract_stmt_decision([False, True], 10), False)

    def test_extract_stmt_decision_request_count_threshold(self):
        within = [{"request_count": 3}]
        over = [{"request_count": 11}]
        self.assertIs(surreal_rate_limit._extract_stmt_decision(within, 10), True)
        self.assertIs(surreal_rate_limit._extract_stmt_decision(over, 10), False)

    def test_extract_stmt_decision_unrecognized_shapes(self):
        self.assertIsNone(surreal_rate_limit._extract_stmt_decision(None, 10))
        self.assertIsNone(surreal_rate_limit._extract_stmt_decision("yes", 10))
        self.assertIsNone(surreal_rate_limit._extract_stmt_decision([{"other": 1}], 10))
        self.assertIsNone(surreal_rate_limit._extract_stmt_decision([], 10))

    def test_parse_rate_limit_transaction_result_bool(self):
        self.assertIs(surreal_rate_limit._parse_rate_limit_transaction_result(True, 10), True)

    def test_parse_rate_limit_transaction_result_dict_result(self):
        res = [{"result": [{"request_count": 2}]}]
        self.assertIs(surreal_rate_limit._parse_rate_limit_transaction_result(res, 10), True)

    def test_parse_rate_limit_transaction_result_scans_candidates(self):
        res = [{"status": "OK"}, {"result": False}]
        self.assertIs(surreal_rate_limit._parse_rate_limit_transaction_result(res, 10), False)

    def test_parse_rate_limit_transaction_result_no_decision(self):
        self.assertIsNone(surreal_rate_limit._parse_rate_limit_transaction_result([{"x": 1}], 10))


class MonthlySpendLedgerTests(SimpleTestCase):
    def test_monthly_spend_ledger_total_empty_result(self):
        with (
            patch("extractor.surreal_db.run", return_value=[]),
            patch("extractor.surreal_db.first_result", return_value=[]),
        ):
            self.assertEqual(
                surreal_audit.monthly_spend_ledger_total(2026, 1),
                {"cost_usd": 0.0, "input_tokens": 0.0, "output_tokens": 0.0},
            )

    def test_monthly_spend_ledger_total_sums_row(self):
        row = {"cost_usd": 1.5, "input_tokens": 100, "output_tokens": 50}
        with (
            patch("extractor.surreal_db.run", return_value=[{"result": [row]}]),
            patch("extractor.surreal_db.first_result", return_value=[row]),
        ):
            self.assertEqual(
                surreal_audit.monthly_spend_ledger_total(2026, 1),
                {"cost_usd": 1.5, "input_tokens": 100.0, "output_tokens": 50.0},
            )

    def test_monthly_spend_ledger_total_run_failure_returns_none(self):
        with patch("extractor.surreal_db.run", side_effect=RuntimeError("db down")):
            self.assertIsNone(surreal_audit.monthly_spend_ledger_total(2026, 1))

    def test_monthly_spend_ledger_add_coerces_params(self):
        with patch("extractor.surreal_db.run", return_value=[{"result": []}]) as mock_run:
            self.assertTrue(
                surreal_audit.monthly_spend_ledger_add(
                    "2026", month="1", cost_usd="2.5", input_tokens="10", output_tokens="20"
                )
            )
        params = mock_run.call_args[0][1]
        self.assertEqual(params["year"], 2026)
        self.assertEqual(params["month"], 1)
        self.assertEqual(params["cost_usd"], 2.5)
        self.assertEqual(params["input_tokens"], 10)
        self.assertEqual(params["output_tokens"], 20)

    def test_monthly_spend_ledger_add_idempotent_under_transport_retry(self):
        # Ambiguous-commit transport retries re-send identical params: the write
        # must UPSERT a deterministic per-event record id so the retry collides
        # with itself instead of duplicating budget spend.
        with patch("extractor.surreal_db.run", return_value=[{"result": []}]) as mock_run:
            surreal_audit.monthly_spend_ledger_add(2026, month=1, cost_usd=1.0, input_tokens=1, output_tokens=1)
        sql, params = mock_run.call_args[0]
        self.assertIn("UPSERT type::record('monthly_spend_ledger', $event_id)", sql)
        self.assertNotIn("CREATE monthly_spend_ledger", sql)
        self.assertRegex(params["event_id"], r"^[0-9a-f]{32}$")

    def test_monthly_spend_ledger_event_ids_unique_per_call(self):
        with patch("extractor.surreal_db.run", return_value=[{"result": []}]) as mock_run:
            surreal_audit.monthly_spend_ledger_add(2026, month=1, cost_usd=1.0, input_tokens=1, output_tokens=1)
            surreal_audit.monthly_spend_ledger_add(2026, month=1, cost_usd=1.0, input_tokens=1, output_tokens=1)
        ids = [c[0][1]["event_id"] for c in mock_run.call_args_list]
        self.assertNotEqual(ids[0], ids[1])

    def test_monthly_spend_ledger_add_failure_returns_false(self):
        with patch("extractor.surreal_db.run", side_effect=RuntimeError("db down")):
            self.assertFalse(
                surreal_audit.monthly_spend_ledger_add(2026, month=1, cost_usd=1.0, input_tokens=1, output_tokens=1)
            )


class MonthlySpendSnapshotTests(SimpleTestCase):
    def _logged(self, total, complete=True):
        return patch(
            "extractor.models.MonthlySpendLog.total_for_month_detail",
            return_value=(total, complete),
        )

    def test_offline_snapshot_uses_orm_legs(self):
        from decimal import Decimal

        with (
            self._logged(Decimal("5")),
            patch("extractor.models.SourceDocument.objects.filter") as mock_filter,
            patch("extractor.models.SystemSettings.get_or_create_settings") as mock_settings,
        ):
            mock_filter.return_value.aggregate.return_value = {"total": Decimal("3")}
            mock_settings.return_value.monthly_budget_usd = Decimal("10")
            snap = surreal_audit.monthly_spend_snapshot(now=datetime(2026, 1, 15, tzinfo=UTC), offline=True)
        self.assertEqual(snap.live_spent, Decimal("3"))
        self.assertEqual(snap.logged_spent, Decimal("5"))
        self.assertEqual(snap.deleted_spent, Decimal("0"))
        self.assertEqual(snap.cap, Decimal("10"))
        self.assertTrue(snap.complete)

    def test_production_snapshot_uses_atomic_evaluation(self):
        from decimal import Decimal

        evaluation = surreal_audit.MonthlyBudgetEvaluation(
            live_spent=Decimal("4"), deleted_spent=Decimal("1"), cap=Decimal("10")
        )
        with (
            self._logged(Decimal("2")),
            patch("extractor.surreal_db.monthly_budget_evaluation", return_value=evaluation),
        ):
            snap = surreal_audit.monthly_spend_snapshot(now=datetime(2026, 1, 15, tzinfo=UTC), offline=False)
        self.assertEqual(snap.live_spent, Decimal("4"))
        self.assertEqual(snap.logged_spent, Decimal("2"))
        self.assertEqual(snap.deleted_spent, Decimal("1"))
        self.assertEqual(snap.cap, Decimal("10"))
        self.assertTrue(snap.complete)

    def test_incomplete_ledger_leg_marks_snapshot_incomplete(self):
        from decimal import Decimal

        evaluation = surreal_audit.MonthlyBudgetEvaluation(
            live_spent=Decimal("4"), deleted_spent=Decimal("1"), cap=Decimal("10")
        )
        with (
            self._logged(Decimal("0"), complete=False),
            patch("extractor.surreal_db.monthly_budget_evaluation", return_value=evaluation),
        ):
            snap = surreal_audit.monthly_spend_snapshot(now=datetime(2026, 1, 15, tzinfo=UTC), offline=False)
        self.assertFalse(snap.complete)
        self.assertEqual(snap.live_spent, Decimal("4"))

    def test_evaluation_failure_zeroes_backend_legs_and_flags_incomplete(self):
        from decimal import Decimal

        with (
            self._logged(Decimal("2")),
            patch("extractor.surreal_db.monthly_budget_evaluation", side_effect=RuntimeError("surreal down")),
        ):
            snap = surreal_audit.monthly_spend_snapshot(now=datetime(2026, 1, 15, tzinfo=UTC), offline=False)
        self.assertFalse(snap.complete)
        self.assertEqual(snap.live_spent, Decimal("0"))
        self.assertEqual(snap.deleted_spent, Decimal("0"))
        self.assertEqual(snap.logged_spent, Decimal("2"))
        self.assertEqual(snap.cap, Decimal("10.0"))

    def test_offline_leg_failure_marks_incomplete_but_keeps_ledger(self):
        from decimal import Decimal

        with (
            self._logged(Decimal("7")),
            patch("extractor.models.SourceDocument.objects.filter", side_effect=RuntimeError("db down")),
            patch("extractor.models.SystemSettings.get_or_create_settings") as mock_settings,
        ):
            mock_settings.return_value.monthly_budget_usd = Decimal("10")
            snap = surreal_audit.monthly_spend_snapshot(now=datetime(2026, 1, 15, tzinfo=UTC), offline=True)
        self.assertFalse(snap.complete)
        self.assertEqual(snap.live_spent, Decimal("0"))
        self.assertEqual(snap.logged_spent, Decimal("7"))
        self.assertEqual(snap.cap, Decimal("10"))


class ExamItemPayloadTests(SimpleTestCase):
    def test_normalize_exam_item_payload_defaults(self):
        out = surreal_exam._normalize_exam_item_payload({"item_id": 42})
        self.assertEqual(out["item_id"], "42")
        self.assertEqual(out["difficulty"], "Medium")
        self.assertEqual(out["item_format"], "MCQ")
        self.assertEqual(out["choices"], [])
        self.assertEqual(out["anchor_ids"], [])

    def test_normalize_exam_item_payload_preserves_values(self):
        raw = {
            "item_id": "i-1",
            "topic": "Calculus",
            "difficulty": "Hard",
            "item_format": "FRQ",
            "stem": "Find the limit",
            "choices": ["a", "b"],
            "correct_answer": ["a"],
            "hint": "L'Hopital",
            "distractor_rationales": {"b": "wrong rule"},
            "anchor_ids": ["anc-1"],
        }
        out = surreal_exam._normalize_exam_item_payload(raw)
        self.assertEqual(out["stem"], "Find the limit")
        self.assertEqual(out["correct_answer"], ["a"])
        self.assertEqual(out["distractor_rationales"], {"b": "wrong rule"})
        self.assertEqual(out["anchor_ids"], ["anc-1"])


class OfflineExamStoreTests(SimpleTestCase):
    def setUp(self):
        surreal_offline_store.clear_all()

    def tearDown(self):
        surreal_offline_store.clear_all()

    @override_settings(SURREALDB_OFFLINE=True)
    def test_save_exam_items_offline_merges_existing(self):
        items = [
            {"item_id": "i-1", "stem": "first", "difficulty": "Easy", "anchor_ids": ["anc-1"]},
            {"item_id": "i-2", "stem": "second", "difficulty": "Hard", "anchor_ids": ["anc-9"]},
        ]
        surreal_offline_store.offline_korda_exam_items["i-1"] = {"owner_id": "u1", "fsrs_stability": 2.5}
        surreal_offline_store.offline_korda_crystals["c-1"] = {
            "crystal_id": "c-1",
            "owner_id": "u1",
            "anchor_ids": ["anc-1", "anc-2"],
        }
        saved = surreal_exam.save_exam_items("u1", items, crystal_ids=["c-1"])
        self.assertEqual(saved, 2)
        row = surreal_offline_store.offline_korda_exam_items["i-1"]
        self.assertEqual(row["stem"], "first")
        self.assertEqual(row["fsrs_stability"], 2.5)
        self.assertEqual(row["owner_id"], "u1")
        # Attribution semantics: i-1 shares anc-1 with the crystal — linked.
        self.assertEqual(row["crystal_ids"], ["c-1"])
        # i-2's evidence (anc-9) never overlaps the crystal's — no edge.
        row2 = surreal_offline_store.offline_korda_exam_items["i-2"]
        self.assertEqual(row2["crystal_ids"], [])

    @override_settings(SURREALDB_OFFLINE=True)
    def test_save_exam_items_no_shared_evidence_attributes_nothing(self):
        items = [{"item_id": "i-1", "stem": "first", "difficulty": "Easy", "anchor_ids": ["anc-1"]}]
        surreal_offline_store.offline_korda_crystals["c-1"] = {
            "crystal_id": "c-1",
            "owner_id": "u1",
            "anchor_ids": ["anc-5"],
        }
        surreal_exam.save_exam_items("u1", items, crystal_ids=["c-1"])
        row = surreal_offline_store.offline_korda_exam_items["i-1"]
        self.assertEqual(row["crystal_ids"], [])

    @override_settings(SURREALDB_OFFLINE=True)
    def test_save_exam_items_empty_returns_zero(self):
        self.assertEqual(surreal_exam.save_exam_items("u1", []), 0)

    @override_settings(SURREALDB_OFFLINE=True)
    def test_list_exam_items_offline_filters_by_owner_and_difficulty(self):
        surreal_exam.save_exam_items(
            "u1",
            [
                {"item_id": "i-1", "difficulty": "Easy", "stem": "easy"},
                {"item_id": "i-2", "difficulty": "Hard", "stem": "hard"},
            ],
        )
        surreal_exam.save_exam_items("u2", [{"item_id": "i-3", "difficulty": "Easy", "stem": "other"}])
        rows = surreal_exam.list_exam_items("u1", difficulty="Hard", due_only=False)
        self.assertEqual([r["item_id"] for r in rows], ["i-2"])

    @override_settings(SURREALDB_OFFLINE=True)
    def test_list_exam_items_offline_due_only_falls_back_to_all_when_none_due(self):
        from datetime import UTC, datetime, timedelta

        items = [{"item_id": "i-future", "difficulty": "Easy", "stem": "future"}]
        surreal_exam.save_exam_items("u1", items)
        surreal_offline_store.offline_korda_exam_items["i-future"]["fsrs_due_at"] = datetime.now(UTC) + timedelta(
            days=1
        )
        rows = surreal_exam.list_exam_items("u1", due_only=True)
        # due_only prioritizes due rows but falls back to all rows when none are due
        self.assertEqual([r["item_id"] for r in rows], ["i-future"])

    @override_settings(SURREALDB_OFFLINE=True)
    def test_list_exam_items_offline_due_only_returns_due_subset(self):
        from datetime import UTC, datetime, timedelta

        items = [
            {"item_id": "i-due", "difficulty": "Easy", "stem": "due"},
            {"item_id": "i-future", "difficulty": "Easy", "stem": "future"},
        ]
        surreal_exam.save_exam_items("u1", items)
        surreal_offline_store.offline_korda_exam_items["i-due"]["fsrs_due_at"] = datetime.now(UTC) - timedelta(days=1)
        surreal_offline_store.offline_korda_exam_items["i-future"]["fsrs_due_at"] = datetime.now(UTC) + timedelta(
            days=1
        )
        rows = surreal_exam.list_exam_items("u1", due_only=True)
        self.assertEqual([r["item_id"] for r in rows], ["i-due"])


class AnchorPayloadTests(SimpleTestCase):
    def test_build_anchor_payloads_generates_ids_and_filters_none(self):
        anchors = [
            {"quote": "q1", "page_num": 3, "embedding": None},
            {"anchor_id": "custom", "quote": "q2", "start_sec": 12.5},
        ]
        out = surreal_provenance_anchors._build_anchor_payloads("src-1", 2, anchors)
        self.assertEqual(out[0]["anchor_id"], "src-1:v2:0")
        self.assertEqual(out[0]["page_num"], 3)
        self.assertNotIn("embedding", out[0])
        self.assertEqual(out[1]["anchor_id"], "src-1:custom")
        self.assertEqual(out[1]["start_sec"], 12.5)

    def test_build_anchor_payloads_empty(self):
        self.assertEqual(surreal_provenance_anchors._build_anchor_payloads("s", 1, []), [])


class UncheckedWriteResultTests(SimpleTestCase):
    """Statement-level {"status": "ERR"} results must not report success.

    surreal_db.run() returns ERR entries without raising; writers that skip
    check_surreal_error silently drop spend, deletes, memories, and cache
    invalidations while reporting success.
    """

    _ERR = [{"status": "ERR", "detail": "schema violation"}]

    @override_settings(SURREALDB_OFFLINE=False)
    def test_monthly_spend_ledger_add_err_entry_returns_false(self):
        with patch("extractor.surreal_db.run", return_value=self._ERR):
            self.assertFalse(
                surreal_audit.monthly_spend_ledger_add(2026, 1, cost_usd=1.0, input_tokens=1, output_tokens=1)
            )

    @override_settings(SURREALDB_OFFLINE=False)
    def test_record_document_spend_err_entry_returns_false(self):
        with patch("extractor.surreal_db.run", return_value=self._ERR):
            self.assertFalse(
                surreal_audit._record_document_spend("doc-1", datetime(2026, 1, 15, tzinfo=UTC), 1.0, 1, 1)
            )

    @override_settings(SURREALDB_OFFLINE=False)
    def test_record_document_spend_replaces_prior_row_on_retry(self):
        """A retried flush must refresh the reconciliation row, not keep the
        first flush's stale total when the document survived a rolled-back
        delete and accrued more spend."""
        with patch("extractor.surreal_db.run", return_value=[{"status": "OK", "result": []}]) as mock_run:
            self.assertTrue(surreal_audit._record_document_spend("doc-1", datetime(2026, 1, 15, tzinfo=UTC), 2.0, 3, 4))
        sql = mock_run.call_args[0][0]
        self.assertIn("DELETE FROM document_spend_reconciliations WHERE doc_uuid = $doc_uuid", sql)
        self.assertIn("CREATE document_spend_reconciliations CONTENT", sql)
        self.assertNotIn("LET $existing", sql)

    @override_settings(SURREALDB_OFFLINE=False)
    def test_deleted_document_spend_total_excludes_live_documents(self):
        """Reconciliation rows for still-live documents (committed flush +
        rolled-back delete) must not double-count alongside the live leg."""
        with patch(
            "extractor.surreal_db.run",
            return_value=[{"status": "OK", "result": [{"cost_usd": 1.5}]}],
        ) as mock_run:
            self.assertEqual(surreal_audit.deleted_document_spend_total(2026, 1), 1.5)
        sql = mock_run.call_args[0][0]
        self.assertIn("doc_uuid NOTINSIDE (SELECT VALUE doc_uuid FROM documents)", sql)

    @override_settings(SURREALDB_OFFLINE=False)
    def test_anchor_batch_write_locks_source_row(self):
        """The provenance batch must write-lock the source row so a concurrent
        purge's DELETE FROM source conflicts at commit instead of letting an
        in-flight batch recreate anchors for a deleted source."""
        captured: dict[str, str] = {}

        def fake_txn(sql: str, _params: dict) -> list:
            captured["sql"] = sql
            return [{"result": True}]

        with patch("extractor.surreal_db.execute_write_transaction", side_effect=fake_txn):
            count = surreal_provenance_anchors.create_anchors_with_provenance(
                surreal_provenance_anchors.AnchorBatchWrite(
                    source_id="src-1",
                    doc_slug="slug",
                    owner_id="owner",
                    version=1,
                    anchors=[{"quote": "q"}],
                )
            )
        self.assertEqual(count, 1)
        self.assertIn("IF $source_current", captured["sql"])
        self.assertIn("UPDATE $s SET version = $version", captured["sql"])
        # The payload builder stamps embedding_model on embedded anchors; the
        # MERGE must persist it — dropping it leaves the row stamped "" so the
        # strict HNSW filter never serves the fresh vector and the hourly
        # adoption sweep clears it for re-embed, wasting the inline spend.
        self.assertIn("embedding_model:", captured["sql"])

    @override_settings(SURREALDB_OFFLINE=False)
    def test_crystal_write_routes_through_conflict_retrying_transaction(self):
        """The crystal write deliberately touch-writes source rows to force
        write-write conflicts against the deletion cascade — the conflict is
        the detection mechanism, so the write MUST go through the retrying
        helper: a bare run() would convert every detected race into a 503."""
        import extractor.surreal.surreal_provenance_crystals as crystals

        captured: dict[str, bool] = {}

        def fake_txn(sql: str, _params: dict) -> list:
            captured["retried_lane"] = True
            return [{"result": {"crystal_id": "c1", "anchor_ids": []}}]

        with (
            patch("extractor.surreal_db.execute_write_transaction", side_effect=fake_txn),
            patch("extractor.surreal_db.run") as bare_run,
        ):
            crystals.create_crystal_with_provenance(
                crystals.CrystalGrounding(
                    crystal_id="c1",
                    owner_id="owner",
                    doc_slug="slug",
                    title="t",
                    summary="s",
                    anchor_ids=[],
                    status="draft",
                    tags=[],
                )
            )
        self.assertTrue(captured.get("retried_lane"), "crystal write bypassed execute_write_transaction")
        bare_run.assert_not_called()

    @override_settings(SURREALDB_OFFLINE=False)
    def test_save_exam_items_routes_through_conflict_retrying_transaction(self):
        """Concurrent quiz generations collide on exam_item UPSERTs; the write
        is convergent, so it must retry rather than 503 the loser."""
        import extractor.surreal.surreal_exam as surreal_exam

        captured: dict[str, bool] = {}

        def fake_txn(sql: str, _params: dict) -> list:
            captured["retried_lane"] = True
            return [{"result": True}]

        with (
            patch("extractor.surreal_db.execute_write_transaction", side_effect=fake_txn),
            patch("extractor.surreal_db.run") as bare_run,
        ):
            surreal_exam.save_exam_items(
                owner_id="owner",
                items=[{"item_id": "i1", "stem": "s", "correct_answer": "a"}],
                crystal_ids=[],
            )
        self.assertTrue(captured.get("retried_lane"), "save_exam_items bypassed execute_write_transaction")
        bare_run.assert_not_called()

    @override_settings(SURREALDB_OFFLINE=False)
    def test_add_user_memory_err_entry_raises(self):
        with patch("extractor.surreal_db.run", return_value=self._ERR), self.assertRaises(RuntimeError):
            surreal_memory.add_user_memory("u1", "prefers concise answers", [0.1] * 768)

    @override_settings(SURREALDB_OFFLINE=False)
    def test_clear_user_memories_err_entry_raises(self):
        with patch("extractor.surreal_db.run", return_value=self._ERR), self.assertRaises(RuntimeError):
            surreal_memory.clear_user_memories("u1")

    @override_settings(SURREALDB_OFFLINE=False)
    def test_delete_rag_cache_for_document_err_entry_raises(self):
        with patch("extractor.surreal_db.run", return_value=self._ERR), self.assertRaises(RuntimeError):
            surreal_cache.delete_rag_cache_for_document("doc-1")

    @override_settings(SURREALDB_OFFLINE=False)
    def test_purge_all_rag_cache_err_entry_raises(self):
        with patch("extractor.surreal_db.run", return_value=self._ERR), self.assertRaises(RuntimeError):
            surreal_cache.purge_all_rag_cache()

    @override_settings(SURREALDB_OFFLINE=False)
    def test_delete_document_err_entry_raises(self):
        with (
            patch("extractor.surreal_db.get_document", return_value=None),
            patch("extractor.surreal_db.run", return_value=self._ERR),
            self.assertRaises(RuntimeError),
        ):
            surreal_documents.delete_document("doc-1")


class DocumentUuidListingTests(SimpleTestCase):
    """``list_document_uuids``/``list_completed_document_uuids`` scope composition."""

    @override_settings(SURREALDB_OFFLINE=False)
    def test_staff_scope_adds_no_visibility_clause(self):
        with (
            patch("extractor.surreal_db.run", return_value=[]) as mock_run,
            patch("extractor.surreal_db.first_result", return_value=[{"doc_uuid": "u1"}]),
        ):
            result = surreal_documents.list_document_uuids()
        self.assertEqual(result, ["u1"])
        sql = mock_run.call_args[0][0]
        self.assertIn("SELECT doc_uuid FROM documents", sql)
        self.assertNotIn("uploaded_by_id", sql)
        self.assertNotIn("is_public", sql)

    @override_settings(SURREALDB_OFFLINE=False)
    def test_every_scope_carries_completed_predicate(self):
        """Retrieval-quality boundary: in-flight chunks are a partial extraction
        and FAILED chunks are grounded in adjudicated-broken content — neither
        may ground answers in any scope, including an explicit staff selection."""
        for kwargs in ({}, {"anonymous": True}, {"user_id": "42"}, {"document_uuids": ["u9"]}):
            with (
                patch("extractor.surreal_db.run", return_value=[]) as mock_run,
                patch("extractor.surreal_db.first_result", return_value=[]),
            ):
                surreal_documents.list_document_uuids(**kwargs)
            self.assertIn("status = 'COMPLETED'", mock_run.call_args[0][0], f"kwargs={kwargs}")

    @override_settings(SURREALDB_OFFLINE=False)
    def test_anonymous_scope_restricts_to_public_corpus(self):
        with (
            patch("extractor.surreal_db.run", return_value=[]) as mock_run,
            patch("extractor.surreal_db.first_result", return_value=[]),
        ):
            surreal_documents.list_document_uuids(anonymous=True)
        sql = mock_run.call_args[0][0]
        self.assertIn("is_public = true", sql)

    @override_settings(SURREALDB_OFFLINE=False)
    def test_user_scope_binds_visibility_clause(self):
        with (
            patch("extractor.surreal_db.run", return_value=[]) as mock_run,
            patch("extractor.surreal_db.first_result", return_value=[]),
        ):
            surreal_documents.list_document_uuids(user_id="42")
        sql, params = mock_run.call_args[0]
        self.assertIn("uploaded_by_id = $user_id", sql)
        self.assertEqual(params["user_id"], "42")

    @override_settings(SURREALDB_OFFLINE=False)
    def test_document_uuids_filter_uses_bound_list(self):
        with (
            patch("extractor.surreal_db.run", return_value=[]) as mock_run,
            patch("extractor.surreal_db.first_result", return_value=[{"doc_uuid": "u9"}]),
        ):
            result = surreal_documents.list_document_uuids(document_uuids=["u9", "u8"])
        self.assertEqual(result, ["u9"])
        sql, params = mock_run.call_args[0]
        self.assertIn("doc_uuid INSIDE $document_ids", sql)
        self.assertEqual(params["document_ids"], ["u9", "u8"])

    @override_settings(SURREALDB_OFFLINE=False)
    def test_completed_uuids_filter_on_status(self):
        with (
            patch("extractor.surreal_db.run", return_value=[]) as mock_run,
            patch("extractor.surreal_db.first_result", return_value=[{"doc_uuid": "done-1"}]),
        ):
            result = surreal_documents.list_completed_document_uuids()
        self.assertEqual(result, ["done-1"])
        self.assertIn("status = 'COMPLETED'", mock_run.call_args[0][0])


class RecordAttemptConflictTests(SimpleTestCase):
    """A concurrent duplicate submission losing the create race is idempotent
    dedupe, not a 503 — attempt_id is deterministic per (owner, session,
    item) and the unique index covers the same key."""

    def _run_record_attempt(self, error_text):
        from unittest.mock import patch

        from extractor import surreal_db
        from extractor.surreal import surreal_exam

        def fake_run(sql, params):
            return [{"status": "ERR", "detail": error_text}]

        with (
            patch.object(surreal_exam, "is_offline", return_value=False),
            patch.object(surreal_db, "run", side_effect=fake_run),
        ):
            return surreal_exam.record_attempt(
                surreal_exam.ExamAttempt(
                    attempt_id="owner:sess:item",
                    session_id="sess",
                    item_id="item",
                    owner_id="owner",
                    is_correct=True,
                    rating=3,
                )
            )

    def test_unique_index_conflict_is_dedupe_not_error(self):
        result = self._run_record_attempt(
            "Database index idx_attempt_session_item already contains ['sess', 'item', 'owner']"
        )
        self.assertFalse(result)

    def test_record_exists_conflict_is_dedupe_not_error(self):
        result = self._run_record_attempt("Database record attempt:owner:sess:item already exists")
        self.assertFalse(result)

    def test_unrelated_errors_still_raise(self):
        with self.assertRaises(RuntimeError):
            self._run_record_attempt("connection reset by peer")
