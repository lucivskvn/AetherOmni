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


class AuditScanWindowDisclosureTests(TestCase):
    """Regression pins: filtered Surreal audit scans bounded by the raw-row
    window must disclose that boundedness — sparse matches otherwise read as
    a complete trail, and the truncation note's refine-the-filters advice is
    architecturally impossible once the raw scan window is saturated.
    """

    def setUp(self):
        self.staff_user = User.objects.create_user(username="scanstaff", password="password123", is_staff=True)

    @staticmethod
    def _raw_rows(count, action="upload"):
        return [
            {
                "id": f"audit_logs:{i}",
                "user_id": "",
                "action": action,
                "details": f"row {i}",
                "ip_address": "127.0.0.1",
                "timestamp": "2026-12-20T00:00:00Z",
            }
            for i in range(count)
        ]

    def _get_filtered(self, rows):
        self.client.force_login(self.staff_user)
        with (
            patch("extractor.views.view_audit.is_offline", return_value=False),
            patch("extractor.views.view_audit.surreal_db.list_audit_logs", return_value=rows),
            patch("extractor.views.view_audit.surreal_db.get_documents", return_value=[]),
        ):
            return self.client.get(reverse("audit_logs") + "?action=delete")

    def test_saturated_window_with_zero_matches_discloses_boundedness(self):
        """The core gap: 5001 raw rows scanned, none match — without disclosure
        the empty result reads as 'no deletions ever' on a security surface."""
        response = self._get_filtered(self._raw_rows(5001))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context.get("scan_window_bounded"))
        self.assertContains(response, "scanned only the newest")
        self.assertContains(response, "cannot be reached")

    def test_unsaturated_window_carries_no_boundedness_flag(self):
        """A filtered scan that did not hit the raw-row cap is complete — no disclosure."""
        response = self._get_filtered(self._raw_rows(5000))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context.get("scan_window_bounded", False))
        self.assertNotContains(response, "scanned only the newest")

    def test_unfiltered_scan_never_claims_window_boundedness(self):
        """Unfiltered saturation is accurate disclosure territory for the
        truncation note — the newest rows genuinely are the newest overall."""
        self.client.force_login(self.staff_user)
        with (
            patch("extractor.views.view_audit.is_offline", return_value=False),
            patch("extractor.views.view_audit.surreal_db.list_audit_logs", return_value=self._raw_rows(501)),
            patch("extractor.views.view_audit.surreal_db.get_documents", return_value=[]),
        ):
            response = self.client.get(reverse("audit_logs"))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context.get("scan_window_bounded", False))

    def test_bounded_window_suppresses_impossible_refine_advice(self):
        """Once the raw window saturates, 'refine the filters to reach older
        entries' is impossible advice and must not render."""
        rows = self._raw_rows(5001, action="delete")
        response = self._get_filtered(rows)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context.get("scan_window_bounded"))
        self.assertNotContains(response, "refine the filters above to reach older entries")
