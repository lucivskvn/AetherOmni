import os
from datetime import date
from decimal import Decimal
from unittest.mock import MagicMock, patch

from django.contrib.auth.models import User
from django.core.files.base import ContentFile
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse

from extractor.models import AuditLog, MonthlySpendLog, SafeVectorField, SourceDocument, SystemSettings


class SafeVectorFieldTestCase(TestCase):
    """Verifies legacy SafeVectorField stub behaviour for migrations compatibility."""

    def test_vendor_returns_text(self):
        field = SafeVectorField()
        mock_connection = MagicMock()
        self.assertEqual(field.db_type(mock_connection), "TEXT")


class SystemSettingsBackendFailureTestCase(TestCase):
    """Production settings reads must not silently fall back to local defaults."""

    @override_settings(SURREALDB_OFFLINE=False)
    @patch("extractor.surreal_db.get_or_create_system_settings_record", side_effect=ConnectionError("backend down"))
    def test_backend_failure_fails_closed(self, _mock_get):
        with self.assertRaisesRegex(RuntimeError, "refusing to fall back"):
            SystemSettings.get_or_create_settings()

    @override_settings(SURREALDB_OFFLINE=False)
    @patch(
        "extractor.surreal_db.get_or_create_system_settings_record",
        return_value={"monthly_budget_usd": "not-a-decimal"},
    )
    def test_malformed_payload_fails_closed(self, _mock_get):
        with (
            patch("extractor.models.logger.exception") as mock_exception,
            self.assertRaisesRegex(RuntimeError, "payload is malformed"),
        ):
            SystemSettings.get_or_create_settings()
        mock_exception.assert_called_once()


class MonthlySpendLogTestCase(TestCase):
    @patch("extractor.surreal_db.monthly_spend_ledger_total", return_value=None)
    @patch("extractor.surreal_db.kv_cache_get")
    def test_surreal_monthly_spend_reads_decoded_cache_values(self, mock_get, _mock_ledger):
        mock_get.return_value = {"accumulated_cost_usd": 12.345678}

        with self.settings(SURREALDB_OFFLINE=False):
            total, _complete = MonthlySpendLog.total_for_month_detail(2026, 7)
            self.assertEqual(str(total), "12.345678")

    @patch("extractor.surreal_db.monthly_spend_ledger_total", return_value={"cost_usd": 3.5})
    @patch("extractor.surreal_db.kv_cache_get")
    def test_surreal_monthly_spend_sums_legacy_kv_and_ledger(self, mock_get, _mock_ledger):
        mock_get.return_value = {"accumulated_cost_usd": 10.0}

        with self.settings(SURREALDB_OFFLINE=False):
            total, _complete = MonthlySpendLog.total_for_month_detail(2026, 7)
            self.assertEqual(str(total), "13.5")

    @patch("extractor.surreal_db.monthly_spend_ledger_total", return_value={"cost_usd": "corrupt"})
    @patch("extractor.surreal_db.kv_cache_get", return_value=None)
    def test_surreal_monthly_spend_malformed_ledger_fails_closed(self, _mock_get, _mock_ledger):
        """A malformed ledger payload must mark the total incomplete so budget
        enforcement fails closed, not raise Decimal() outside the try."""
        with self.settings(SURREALDB_OFFLINE=False):
            total, complete = MonthlySpendLog.total_for_month_detail(2026, 7)
        self.assertFalse(complete)
        self.assertEqual(total, Decimal("0.0"))

    @patch("extractor.surreal_db.monthly_spend_ledger_add", return_value=True)
    def test_surreal_add_cost_appends_to_ledger(self, mock_add):
        with self.settings(SURREALDB_OFFLINE=False):
            self.assertTrue(MonthlySpendLog.add_cost(date(2026, 7, 15), Decimal("1.25"), 10, 20))
        mock_add.assert_called_once_with(2026, 7, cost_usd=1.25, input_tokens=10, output_tokens=20)

    @override_settings(SURREALDB_OFFLINE=False)
    @patch.object(MonthlySpendLog, "add_cost")
    def test_online_mirror_deletion_does_not_double_count_spend(self, add_cost):
        document = SourceDocument.objects.create(
            original_filename="online-ledger.pdf",
            file_hash="a" * 64,
            cost_usd=Decimal("1.250000"),
        )

        with (
            patch("extractor.surreal_db.delete_document"),
            patch("extractor.surreal_db.delete_rag_cache_for_document"),
            patch("extractor.surreal_db.kv_cache_delete_pattern"),
            patch("extractor.models.delete_orphaned_document_blob"),
        ):
            document.delete()

        add_cost.assert_not_called()

    @override_settings(SURREALDB_OFFLINE=True)
    @patch.object(MonthlySpendLog, "add_cost")
    def test_offline_deletion_flushes_spend_to_django_ledger(self, add_cost):
        document = SourceDocument.objects.create(
            original_filename="offline-ledger.pdf",
            file_hash="b" * 64,
            cost_usd=Decimal("1.250000"),
        )

        with patch("extractor.models.delete_orphaned_document_blob"):
            document.delete()

        add_cost.assert_called_once()


class AuditLogSignalsTestCase(TestCase):
    """Verifies that user login and logout signals trigger AuditLog creation."""

    def test_user_login_signal(self):
        user = User.objects.create_user(username="signaltestuser", password="password123")
        with self.settings(SUPABASE_URL="", SUPABASE_PUBLIC_KEY=""):
            self.client.login(username="signaltestuser", password="password123")

        logs = AuditLog.objects.filter(user=user, action="LOGIN")
        self.assertTrue(logs.exists())
        log = logs.first()
        self.assertEqual(log.details, "User 'signaltestuser' authenticated successfully.")

    def test_user_logout_signal(self):
        user = User.objects.create_user(username="signaltestuser", password="password123")
        with self.settings(SUPABASE_URL="", SUPABASE_PUBLIC_KEY=""):
            self.client.login(username="signaltestuser", password="password123")
            self.client.logout()

        logs = AuditLog.objects.filter(user=user, action="LOGOUT")
        self.assertTrue(logs.exists())
        log = logs.first()
        self.assertEqual(log.details, "User 'signaltestuser' logged out.")

    def test_user_login_failed_signal_audits_attempt(self):
        # Round-10: the login page claims unauthorized access is recorded —
        # a failed authentication must leave an audit row or brute-force and
        # credential-stuffing campaigns are invisible to operators.
        User.objects.create_user(username="victimuser", password="correct-password")
        with self.settings(SUPABASE_URL="", SUPABASE_PUBLIC_KEY=""):
            self.client.login(username="victimuser", password="wrong-password")

        logs = AuditLog.objects.filter(action="LOGIN_FAILED")
        self.assertTrue(logs.exists())
        log = logs.first()
        self.assertIn("victimuser", log.details)
        # The row is userless by design: the attempt never authenticated.
        self.assertIsNone(log.user)

    def test_user_login_failed_never_records_password_material(self):
        # Credentials carry the plaintext password — the audit details must
        # contain the attempted username only, never password material, or
        # the audit trail itself becomes a credential store.
        factory = RequestFactory()
        request = factory.post("/login/")

        from extractor.models import log_user_login_failed

        log_user_login_failed(
            sender=User,
            request=request,
            credentials={"username": "someuser", "password": "supersecret-plaintext"},
        )

        log = AuditLog.objects.filter(action="LOGIN_FAILED").first()
        self.assertIsNotNone(log)
        self.assertIn("someuser", log.details)
        self.assertNotIn("supersecret-plaintext", log.details)

    def test_failed_login_row_is_actorless_even_with_authenticated_session(self):
        # A failed authentication proves no identity — the row must stay
        # actorless even when the request rides an existing authenticated
        # session. Attribution would both misread who is knocking and expose
        # the attempted username + IP to the non-operator session owner,
        # because the audit console lets users read rows keyed to their own
        # actor id (CodeRabbit round-2 on #584).
        factory = RequestFactory()
        request = factory.post("/login/")
        request.session = {"supabase_user_id": "session-owner-uuid"}

        from extractor.models import log_user_login_failed

        log_user_login_failed(sender=User, request=request, credentials={"username": "victim"})

        log = AuditLog.objects.filter(action="LOGIN_FAILED").first()
        self.assertIsNotNone(log)
        self.assertIsNone(log.user)
        # The offline leg records actor attribution inline when present —
        # its absence is the observable evidence of the actorless contract.
        self.assertNotIn("actor_id", log.details)

    def test_failed_login_audit_writes_are_throttled_per_ip(self):
        # The stock admin login route carries no per-IP credential throttle,
        # so the receiver itself must bound write volume — otherwise anonymous
        # traffic drives unrestricted audit inserts (CodeRabbit round-1 #584).
        factory = RequestFactory()
        request = factory.post("/admin/login/", REMOTE_ADDR="203.0.113.99")

        from extractor.models import log_user_login_failed

        for _ in range(10):
            log_user_login_failed(sender=User, request=request, credentials={"username": "victim"})
        # The eleventh attempt inside the window must not write.
        log_user_login_failed(sender=User, request=request, credentials={"username": "victim"})

        count = AuditLog.objects.filter(action="LOGIN_FAILED").count()
        self.assertLessEqual(count, 10)
        self.assertGreaterEqual(count, 1)

    def test_user_login_failed_truncates_long_usernames(self):
        factory = RequestFactory()
        request = factory.post("/login/")

        from extractor.models import log_user_login_failed

        log_user_login_failed(sender=User, request=request, credentials={"username": "x" * 500})

        log = AuditLog.objects.filter(action="LOGIN_FAILED").first()
        self.assertIsNotNone(log)
        self.assertLessEqual(len(log.details), 200)

    def test_user_login_signal_with_ip(self):
        user = User.objects.create_user(username="ipuser", password="password123")
        factory = RequestFactory()
        request = factory.get("/", HTTP_X_FORWARDED_FOR="198.51.100.1")

        from extractor.models import log_user_login

        log_user_login(sender=User, request=request, user=user)

        log = AuditLog.objects.filter(user=user, action="LOGIN").first()
        self.assertEqual(log.ip_address, "198.51.100.1")

    def test_audit_log_timestamp_alias(self):
        user = User.objects.create_user(username="timestampuser", password="password123")
        log = AuditLog.objects.create(user=user, action="TEST_ACTION", details="Testing timestamp property alias")
        self.assertIsNotNone(log.created_at)
        self.assertEqual(log.timestamp, log.created_at)


class GdrpReferenceCountingTestCase(TestCase):
    """Verifies that physical file deletions follow GDPR rules and reference-counting constraints."""

    @patch("extractor.surreal_db.delete_chunks")
    def test_gdpr_file_deletion_reference_counting(self, mock_delete_chunks):
        self.password = "T00rP@ssw0rd!"
        self.username = "gdpr.test"
        self.user = User.objects.create_user(username=self.username, password=self.password)
        self.client.force_login(self.user)

        file_hash = "gdpr-sample-hash-abc"

        # First, upload Doc 1
        doc1 = SourceDocument.objects.create(
            original_filename="doc1.pdf",
            file_hash=file_hash,
            title="Booklet Alpha",
            status="COMPLETED",
            uploaded_by=self.user,
        )
        doc1.file.save("doc1.pdf", ContentFile(b"shared pdf contents"))

        # Save physical file path to verify preservation
        physical_path = doc1.file.path
        self.assertTrue(os.path.exists(physical_path))

        # Upload Doc 2 with matching file_hash (duplicate upload)
        doc2 = SourceDocument.objects.create(
            original_filename="doc2.pdf",
            file_hash=file_hash,
            title="Booklet Alpha (Copy)",
            status="COMPLETED",
            uploaded_by=self.user,
        )
        # Point to the same file path for storage replication
        doc2.file = doc1.file
        doc2.save()

        # Step 1: Delete Doc 1. The physical file MUST be preserved on disk!
        response = self.client.post(reverse("delete_document", args=[doc1.uuid]))
        self.assertEqual(response.status_code, 302)

        # Record should be gone
        self.assertFalse(SourceDocument.objects.filter(id=doc1.id).exists())
        # Other record must be preserved
        self.assertTrue(SourceDocument.objects.filter(id=doc2.id).exists())
        # PHYSICAL file must still be present!
        self.assertTrue(
            os.path.exists(physical_path), "Physical file was prematurely deleted while reference count is > 0!"
        )

        # Step 2: Delete Doc 2. The reference count drops to 0, physical file MUST be deleted!
        response = self.client.post(reverse("delete_document", args=[doc2.uuid]))
        self.assertEqual(response.status_code, 302)

        # Record should be gone
        self.assertFalse(SourceDocument.objects.filter(id=doc2.id).exists())
        # PHYSICAL file must be removed!
        self.assertFalse(
            os.path.exists(physical_path), "Physical file was not cleaned up after reference count dropped to 0!"
        )


class MonthlySpendLogAdminTestCase(TestCase):
    def test_monthly_spend_log_admin_registered(self):
        from django.contrib import admin

        from extractor.admin import MonthlySpendLogAdmin
        from extractor.models import MonthlySpendLog

        self.assertIn(MonthlySpendLog, admin.site._registry)
        admin_instance = admin.site._registry[MonthlySpendLog]
        self.assertIsInstance(admin_instance, MonthlySpendLogAdmin)
        self.assertEqual(
            admin_instance.list_display,
            ("year", "month", "accumulated_cost_usd", "accumulated_input_tokens", "accumulated_output_tokens"),
        )
