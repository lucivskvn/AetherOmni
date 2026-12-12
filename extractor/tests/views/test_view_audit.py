from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from extractor.models import AuditAction, AuditLog, SourceDocument


class AuditLogTestCase(TestCase):
    """Verifies that system audit logs are cleanly queried, filtered, and rendered safely."""

    def setUp(self):
        # Create users
        self.normal_user = User.objects.create_user(username="normaluser", password="password123")
        self.staff_user = User.objects.create_user(username="staffuser", password="password123", is_staff=True)

        # Create documents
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

        # Create audit logs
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
