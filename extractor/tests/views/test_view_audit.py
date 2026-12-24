from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from extractor.models import AuditAction, AuditLog, SourceDocument


class AuditLogTestCase(TestCase):
    """Verifies that system audit logs are cleanly queried, filtered, and rendered safely."""

    def setUp(self):
        self.normal_user = User.objects.create_user(username="normaluser", password="password123")
        self.staff_user = User.objects.create_user(username="staffuser", password="password123", is_staff=True)

        self.doc1 = SourceDocument.objects.create(
            original_filename="doc1.pdf",
            file_hash="hash1",
            title="Document 1",
            status="COMPLETED",
        )
        self.doc2 = SourceDocument.objects.create(
            original_filename="doc2.pdf",
            file_hash="hash2",
            title="Document 2",
            status="COMPLETED",
        )

        self.log_normal = AuditLog.objects.create(
            user=self.normal_user,
            action=AuditAction.UPLOAD,
            document=self.doc1,
            details="Normal user uploaded doc1",
            ip_address="127.0.0.1",
        )
        self.log_staff = AuditLog.objects.create(
            user=self.staff_user,
            action=AuditAction.DELETE,
            document=self.doc2,
            details="Staff user deleted doc2",
            ip_address="10.0.0.1",
        )

    def test_audit_log_truncation_discloses_cap(self):
        """Regression pin: truncation past the display limit must surface in the UI.

        The hard slice at the display limit previously rendered invisibly —
        an auditor had no signal that older entries existed, and missing rows
        on a security-audit surface look like a clean trail.
        """
        AuditLog.objects.bulk_create(
            [
                AuditLog(
                    user=self.staff_user,
                    action=AuditAction.UPLOAD,
                    document=self.doc1,
                    details=f"bulk entry {i}",
                    ip_address="127.0.0.1",
                )
                for i in range(502)
            ]
        )
        self.client.force_login(self.staff_user)
        response = self.client.get(reverse("audit_logs"))
        self.assertEqual(response.status_code, 200)
        self.assertLessEqual(len(response.context["logs"]), 500)
        self.assertTrue(response.context.get("logs_truncated"))
        self.assertContains(response, "most recent entries only")

    def test_audit_log_below_cap_carries_no_truncation_flag(self):
        self.client.force_login(self.staff_user)
        response = self.client.get(reverse("audit_logs"))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context.get("logs_truncated", False))

    def test_audit_logs_list_normal_user_isolation(self):
        self.client.force_login(self.normal_user)
        response = self.client.get(reverse("audit_logs"))
        self.assertEqual(response.status_code, 200)
        logs = response.context["logs"]
        # Normal users should only see their own logs (the UPLOAD log + the LOGIN log)
        self.assertEqual(len(logs), 2)
        for log in logs:
            self.assertEqual(log.user, self.normal_user)

    def test_audit_logs_list_staff_user_all(self):
        self.client.force_login(self.staff_user)
        response = self.client.get(reverse("audit_logs"))
        self.assertEqual(response.status_code, 200)
        logs = response.context["logs"]
        # Staff/Superusers should see all logs (the normal user upload, staff delete, plus the login logs)
        self.assertEqual(len(logs), 3)

    def test_audit_logs_filtering(self):
        self.client.force_login(self.staff_user)

        # Filter by action
        response = self.client.get(reverse("audit_logs") + "?action=" + AuditAction.DELETE)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context["logs"]), 1)
        self.assertEqual(response.context["logs"][0].action, AuditAction.DELETE)

        # Filter by user
        response = self.client.get(reverse("audit_logs") + "?user=normaluser")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context["logs"]), 1)
        self.assertEqual(response.context["logs"][0].user.username, "normaluser")

        # Filter by search query
        response = self.client.get(reverse("audit_logs") + "?q=doc1")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context["logs"]), 1)
        self.assertIn("doc1", response.context["logs"][0].details)

    def test_audit_action_filter_normalizes_legacy_case_and_renders_local_time_markup(self):
        legacy_log = AuditLog.objects.create(
            user=self.staff_user,
            action="delete",
            details="Legacy delete record",
            ip_address="10.0.0.2",
        )
        self.client.force_login(self.staff_user)

        response = self.client.get(reverse("audit_logs") + "?action=delete")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["selected_action"], AuditAction.DELETE)
        self.assertEqual(len(response.context["logs"]), 2)
        self.assertIn(legacy_log, response.context["logs"])
        self.assertTrue(all(log.action.lower() == "delete" for log in response.context["logs"]))
        self.assertContains(response, 'class="doc-meta-sub local-datetime"')
        self.assertContains(response, 'datetime="')

    def test_audit_username_filter_is_not_rendered_for_standard_users(self):
        self.client.force_login(self.normal_user)

        response = self.client.get(reverse("audit_logs"))

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'id="user-filter"')

    def test_audit_logs_dangling_document(self):
        log_dangling = AuditLog.objects.create(
            user=self.normal_user,
            action=AuditAction.EXTRACTION_COMPLETED,
            document=self.doc1,
            details="Completed extraction for doc1",
            ip_address="127.0.0.1",
        )
        self.doc1.delete()
        log_dangling.refresh_from_db()
        self.assertIsNone(log_dangling.document)

        self.client.force_login(self.normal_user)
        response = self.client.get(reverse("audit_logs"))
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"--", response.content)


class AuditLogFilterRegressionTests(TestCase):
    def test_filter_audit_logs_metadata_search_fields(self):
        """Verify _filter_audit_logs correctly filters by document metadata (doi, publisher, year)."""
        from types import SimpleNamespace

        from extractor.views.view_audit import _filter_audit_logs

        doc = SimpleNamespace(
            original_filename="sample_paper.pdf",
            title="Deep Learning in Biology",
            publisher="Nature Publishing",
            publication_year="2026",
            doi="10.1038/s41586-026-0001",
        )
        log1 = SimpleNamespace(
            action="UPLOAD",
            details="Uploaded file sample_paper.pdf",
            ip_address="127.0.0.1",
            document=doc,
            user=None,
        )
        logs = [log1]

        # Search by DOI
        filtered_doi = _filter_audit_logs(logs, False, "", "", "10.1038")
        self.assertEqual(len(filtered_doi), 1)

        # Search by Publisher
        filtered_pub = _filter_audit_logs(logs, False, "", "", "nature")
        self.assertEqual(len(filtered_pub), 1)

        # Search by Year
        filtered_year = _filter_audit_logs(logs, False, "", "", "2026")
        self.assertEqual(len(filtered_year), 1)

        # Non-matching search
        filtered_none = _filter_audit_logs(logs, False, "", "", "nonexistent-query")
        self.assertEqual(len(filtered_none), 0)

    def test_filter_audit_logs_tolerates_non_string_document_fields(self):
        """Schema-less Surreal rows can carry int metadata; search must coerce, not crash."""
        from types import SimpleNamespace

        from extractor.views.view_audit import _filter_audit_logs

        doc = SimpleNamespace(
            original_filename="paper.pdf",
            title="Numeric Title",
            publisher="",
            publication_year=2026,
            doi=None,
        )
        log1 = SimpleNamespace(
            action="UPLOAD",
            details="Uploaded file",
            ip_address="127.0.0.1",
            document=doc,
            user=None,
        )

        filtered = _filter_audit_logs([log1], False, "", "", "2026")
        self.assertEqual(len(filtered), 1)
        # A non-string ip/details value must not raise either.
        log1.ip_address = 12345
        log1.details = None
        self.assertEqual(_filter_audit_logs([log1], False, "", "", "nothing"), [])

    def test_surreal_audit_fallback_document(self):
        """Verify _get_surreal_audit_document returns the deleted-doc stand-in record."""
        from extractor.views.view_audit import _get_surreal_audit_document

        raw_log = {"doc_uuid": "deleted-uuid-12345678"}
        with patch("extractor.surreal_db.get_document", return_value=None):
            fallback_doc = _get_surreal_audit_document(raw_log, {})
            self.assertIsNotNone(fallback_doc)
            self.assertEqual(fallback_doc.uuid, "deleted-uuid-12345678")
            self.assertEqual(fallback_doc.original_filename, "Deleted Document (deleted-)")


class OfflineActionAliasParityTests(TestCase):
    """T12-C1: the offline ORM path must surface legacy-alias rows under the
    canonical filter — the Surreal path normalizes row-side and the paths
    must not diverge on immutable legacy data."""

    def setUp(self):
        self.staff_user = User.objects.create_user(username="aliasstaff", password="password123", is_staff=True)
        self.client.force_login(self.staff_user)

    def test_legacy_alias_rows_match_canonical_filter(self):
        AuditLog.objects.create(user=self.staff_user, action="DELETE_DOCUMENT", details="legacy delete")
        AuditLog.objects.create(user=self.staff_user, action="DELETE", details="modern delete")
        AuditLog.objects.create(user=self.staff_user, action="UPLOAD", details="unrelated upload")
        response = self.client.get(reverse("audit_logs") + "?action=DELETE")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "legacy delete")
        self.assertContains(response, "modern delete")
        self.assertNotContains(response, "unrelated upload")

    def test_case_variant_rows_match_canonical_filter(self):
        AuditLog.objects.create(user=self.staff_user, action="delete_document", details="lowercase legacy")
        response = self.client.get(reverse("audit_logs") + "?action=DELETE")
        self.assertContains(response, "lowercase legacy")


class AuditScanWindowDisclosureTests(TestCase):
    """Regression pins for the deepening filtered scan (AUD-313 root cause):
    matches anywhere in the table must be reachable, an exhaustive scan must
    not claim boundedness, and the scan-volume safety valve must disclose
    when it trips. Filter semantics stay byte-identical to the Python
    predicates — the scan must not drift from template rendering."""

    def setUp(self):
        self.staff_user = User.objects.create_user(username="scanstaff", password="password123", is_staff=True)

    @staticmethod
    def _raw_rows(count, action="upload"):
        # Strictly decreasing distinct timestamps so cursor pagination is
        # unambiguous: row 0 newest, row count-1 oldest. ts_nano mirrors the
        # engine-computed nanosecond epoch the SELECT now projects.
        return [
            {
                "id": f"audit_logs:{i}",
                "user_id": "",
                "action": action,
                "details": f"row {i}",
                "ip_address": "127.0.0.1",
                "timestamp": f"2026-12-{20 - (i // 8640):02d}T{(23 - (i // 360) % 24):02d}:{(59 - (i // 60) % 60):02d}:{(59 - i % 60):02d}.{999999 - i:06d}Z",
                "ts_nano": 1_800_000_000_000_000_000 - i * 1000,
            }
            for i in range(count)
        ]

    @staticmethod
    def _cursor_backend(rows):
        """Cursor-faithful fake: honors limit/cursor like the real SurrealQL
        ordering (timestamp DESC, id DESC) so tests exercise true pagination."""

        def fake_list(*, user_id=None, limit=500, cursor_nano=None, cursor_id=None):
            eligible = sorted(rows, key=lambda r: (r["ts_nano"], str(r["id"])), reverse=True)
            if cursor_nano is not None and cursor_id is not None:
                cursor_key = (cursor_nano, str(cursor_id))
                eligible = [r for r in eligible if (r["ts_nano"], str(r["id"])) < cursor_key]
            return eligible[:limit]

        return fake_list

    def _get_filtered(self, rows, query="?action=delete"):
        self.client.force_login(self.staff_user)
        with (
            patch("extractor.views.view_audit.is_offline", return_value=False),
            patch(
                "extractor.views.view_audit.surreal_db.list_audit_logs",
                side_effect=self._cursor_backend(rows),
            ),
            patch("extractor.views.view_audit.surreal_db.get_documents", return_value=[]),
        ):
            return self.client.get(reverse("audit_logs") + query)

    def test_matches_beyond_first_window_are_reachable(self):
        """The AUD-313 root-cause pin: a match sitting beyond the former
        5001-row raw fetch window must surface — the fixed-window scan
        rendered it invisible no matter how the staff refined filters. The
        fixture deliberately exceeds 5001 rows: a revert to the old window
        turns this red (a smaller fixture would still pass under it)."""
        rows = self._raw_rows(5101, action="upload")
        # One delete buried at position 5100 — past the entire former window.
        rows[5100]["action"] = "delete"
        rows[5100]["details"] = "deep deletion event"
        response = self._get_filtered(rows)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "deep deletion event")
        # The scan exhausts the table — no boundedness disclosure may render.
        self.assertFalse(response.context.get("scan_window_bounded", False))
        self.assertNotContains(response, "cannot be reached")

    def test_exhaustive_zero_match_scan_is_not_bounded(self):
        """A filtered scan that walks the whole table without matches IS a
        complete negative answer — it must not cry boundedness."""
        response = self._get_filtered(self._raw_rows(1200, action="upload"))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context.get("scan_window_bounded", False))
        self.assertNotContains(response, "scanned only the newest")

    def test_hard_scan_valve_discloses_boundedness(self):
        """When the scan-volume valve trips, the disclosure must render —
        a sparse result past the valve is genuinely incomplete."""
        rows = self._raw_rows(1200, action="upload")
        self.client.force_login(self.staff_user)
        with (
            patch("extractor.views.view_audit.is_offline", return_value=False),
            patch(
                "extractor.views.view_audit.surreal_db.list_audit_logs",
                side_effect=self._cursor_backend(rows),
            ),
            patch("extractor.views.view_audit.surreal_db.get_documents", return_value=[]),
            patch("extractor.views.view_audit._AUDIT_SCAN_HARD_LIMIT", 600),
        ):
            response = self.client.get(reverse("audit_logs") + "?action=delete")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context.get("scan_window_bounded"))
        self.assertContains(response, "scanned only the newest")
        self.assertContains(response, "cannot be reached")

    def test_shared_timestamp_rows_paginate_without_loss(self):
        """Boundary dedupe pin: a collision group straddling the page edge —
        rows sharing one nanosecond timestamp, as same-batch writes produce —
        must neither duplicate nor drop. The match sits inside the group."""
        rows = self._raw_rows(520, action="upload")
        # Collapse rows 498..503 into one timestamp so the collision group
        # straddles the 500-row page boundary — shared ts_nano included,
        # mirroring same-transaction writes sharing one time::now() evaluation.
        shared_ts = str(rows[499]["timestamp"])
        shared_nano = rows[499]["ts_nano"]
        for i in range(498, 504):
            rows[i]["timestamp"] = shared_ts
            rows[i]["ts_nano"] = shared_nano
        rows[502]["action"] = "delete"
        rows[502]["details"] = "boundary deletion event"
        response = self._get_filtered(rows)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "boundary deletion event")
        self.assertFalse(response.context.get("scan_window_bounded", False))

    def test_unfiltered_scan_never_claims_window_boundedness(self):
        """Unfiltered saturation is accurate disclosure territory for the
        truncation note — the newest rows genuinely are the newest overall."""
        self.client.force_login(self.staff_user)
        with (
            patch("extractor.views.view_audit.is_offline", return_value=False),
            patch(
                "extractor.views.view_audit.surreal_db.list_audit_logs",
                side_effect=self._cursor_backend(self._raw_rows(501)),
            ),
            patch("extractor.views.view_audit.surreal_db.get_documents", return_value=[]),
        ):
            response = self.client.get(reverse("audit_logs"))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context.get("scan_window_bounded", False))


class AuditDegradedStorePersistencePinTests(TestCase):
    """Round-13 CodeRabbit pin: the primary-store degradation warning must
    render persistent — the incomplete mirror outlives a 5s auto-dismissal,
    so the user must retain the reason the trail looks short."""

    def setUp(self):
        self.staff_user = User.objects.create_user(username="auditpin", password="password123", is_staff=True)
        self.client.force_login(self.staff_user)

    def test_fallback_warning_is_persistent(self):
        # is_offline() must be patched False or the view never enters the
        # surreal leg whose failure triggers the degradation warning.
        with (
            patch("extractor.views.view_audit.is_offline", return_value=False),
            patch("extractor.views.view_audit._get_surreal_audit_logs", side_effect=RuntimeError("store down")),
        ):
            response = self.client.get(reverse("audit_logs"))
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertIn("showing the local mirror", content)
        # The warning's alert card must carry the persistent class — without
        # it the 5s auto-dismissal hides the degradation while the incomplete
        # mirror stays visible.
        self.assertIn("persistent", content)
        import re

        warning_cards = re.findall(r'class="alert-card[^"]*"[^>]*>.*?local mirror', content, re.DOTALL)
        self.assertTrue(warning_cards, "expected the mirror warning inside an alert card")
        self.assertIn("persistent", warning_cards[0])
