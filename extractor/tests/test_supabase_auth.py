from unittest.mock import MagicMock, patch

from django.contrib.auth.models import User
from django.test import TestCase, override_settings

from extractor.auth import SupabaseAuthBackend
from extractor.tests.http_fixtures import json_response, transport_error


class SupabaseAuthBackendSecurityTests(TestCase):
    def setUp(self):
        self.email = "member@example.com"
        self.password = "Strong-password-123"
        self.user = User.objects.create_user(username="member", email=self.email, password=self.password)

    def _successful_payload(self, is_admin):
        # A successful grant in the ordinary case is a confirmed identity;
        # the enforcement parity gate rejects unverified ones.
        return {
            "user": {
                "id": "supabase-user-id",
                "email": self.email,
                "email_confirmed_at": "2026-01-01T00:00:00Z",
                "app_metadata": {"is_admin": is_admin},
            }
        }

    @override_settings(SUPABASE_URL="https://project.supabase.co", SUPABASE_PUBLIC_KEY="public-key")
    @patch("extractor.http_utils.request")
    def test_supabase_role_demotion_clears_django_admin_flags(self, mock_request):
        self.user.is_superuser = True
        self.user.is_staff = True
        self.user.save()
        mock_request.return_value = json_response(self._successful_payload(is_admin=False))

        authenticated = SupabaseAuthBackend().authenticate(
            MagicMock(POST={}), username=self.email, password=self.password
        )

        self.assertEqual(authenticated.pk, self.user.pk)
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_superuser)
        self.assertFalse(self.user.is_staff)

    @override_settings(SUPABASE_URL="https://project.supabase.co", SUPABASE_PUBLIC_KEY="public-key")
    @patch("extractor.http_utils.request")
    def test_staff_only_demotion_is_logged(self, mock_request):
        # A staff-but-not-superuser account losing privileges must still emit
        # the demotion warning — privilege removal is never silent.
        self.user.is_staff = True
        self.user.is_superuser = False
        self.user.save()
        mock_request.return_value = json_response(self._successful_payload(is_admin=False))

        with self.assertLogs("extractor.auth", level="WARNING") as logs:
            authenticated = SupabaseAuthBackend().authenticate(
                MagicMock(POST={}), username=self.email, password=self.password
            )

        self.assertEqual(authenticated.pk, self.user.pk)
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_staff)
        self.assertTrue(any("Demoting privileged user" in line for line in logs.output))

    @override_settings(
        SUPABASE_URL="https://project.supabase.co",
        SUPABASE_PUBLIC_KEY="public-key",
        CF_TURNSTILE_SITE_KEY="site-key",
        CF_TURNSTILE_SECRET_KEY="secret",
    )
    @patch("extractor.http_utils.request")
    def test_turnstile_token_is_not_redeemed_before_supabase_dispatch(self, mock_request):
        mock_request.return_value = json_response(self._successful_payload(is_admin=False))
        request = MagicMock(POST={"cf-turnstile-response": "single-use-token"})

        authenticated = SupabaseAuthBackend().authenticate(request, username=self.email, password=self.password)

        self.assertEqual(authenticated.pk, self.user.pk)
        requested_urls = [call.args[1] for call in mock_request.call_args_list]
        self.assertFalse(any("challenges.cloudflare.com" in url for url in requested_urls))
        self.assertTrue(any("supabase" in url for url in requested_urls))

    @override_settings(SUPABASE_URL="https://project.supabase.co", SUPABASE_PUBLIC_KEY="public-key")
    @patch("extractor.http_utils.request")
    def test_unconfirmed_email_password_grant_rejected(self, mock_request):
        # Enforcement parity with the session-exchange boundary: the password
        # grant must not admit unverified identities either.
        payload = self._successful_payload(is_admin=False)
        del payload["user"]["email_confirmed_at"]
        mock_request.return_value = json_response(payload)

        authenticated = SupabaseAuthBackend().authenticate(
            MagicMock(POST={}), username=self.email, password=self.password
        )

        self.assertIsNone(authenticated)

    @override_settings(SUPABASE_URL="https://project.supabase.co", SUPABASE_PUBLIC_KEY="public-key")
    @patch("extractor.http_utils.request")
    def test_supabase_subject_attached_after_login_flush(self, mock_request):
        # login() flushes the session when switching accounts; the subject must
        # be written by the post-login receiver, not before the flush.
        mock_request.return_value = json_response(self._successful_payload(is_admin=False))
        self.client.force_login(self.user)
        self.client.logout()  # reset to anonymous with a real session

        other = User.objects.create_user(username="other", email="other@example.com")
        other.set_unusable_password()
        # Simulate an existing session belonging to another account, then log in.
        session = self.client.session
        session["_auth_user_id"] = str(other.pk)
        session.save()

        response = self.client.post(
            "/login/",
            {"username": self.email, "password": self.password},
            follow=False,
        )
        self.assertIn(response.status_code, (200, 302))
        self.assertEqual(self.client.session.get("supabase_user_id"), "supabase-user-id")

    @override_settings(SUPABASE_URL="https://project.supabase.co", SUPABASE_PUBLIC_KEY="public-key")
    @patch("extractor.http_utils.request")
    def test_configured_supabase_failure_never_falls_back_to_local_password(self, mock_request):
        mock_request.side_effect = transport_error("Supabase unavailable")

        authenticated = SupabaseAuthBackend().authenticate(
            MagicMock(POST={}), username=self.email, password=self.password
        )

        self.assertIsNone(authenticated)

    @override_settings(SUPABASE_URL="https://project.supabase.co", SUPABASE_PUBLIC_KEY="public-key")
    @patch("extractor.http_utils.request")
    def test_password_login_stamps_validation_epoch_and_captures_refresh_token(self, mock_request):
        # CodeRabbit on #611: password logins reach the session through the
        # post-login receiver rather than the exchange view — without the
        # stamp the subject middleware flushed them on the first protected
        # page, and without the renewal credential no heartbeat could ever
        # restamp them.
        import time as time_mod

        payload = self._successful_payload(is_admin=False)
        payload["refresh_token"] = "grant-refresh-1"
        mock_request.return_value = json_response(payload)

        response = self.client.post("/login/", {"username": self.email, "password": self.password}, follow=False)
        self.assertIn(response.status_code, (200, 302))
        stamped = self.client.session.get("supabase_validated_at")
        self.assertIsNotNone(stamped)
        self.assertLess(abs(time_mod.time() - stamped), 30)
        self.assertEqual(self.client.session.get("supabase_refresh_token"), "grant-refresh-1")

    @override_settings(SUPABASE_URL="https://project.supabase.co", SUPABASE_PUBLIC_KEY="public-key")
    def test_configured_supabase_rejects_local_username_login(self):
        authenticated = SupabaseAuthBackend().authenticate(None, username=self.user.username, password=self.password)

        self.assertIsNone(authenticated)

    @override_settings(SUPABASE_URL="", SUPABASE_PUBLIC_KEY="")
    def test_unconfigured_offline_development_preserves_local_login(self):
        authenticated = SupabaseAuthBackend().authenticate(None, username=self.user.username, password=self.password)

        self.assertEqual(authenticated.pk, self.user.pk)

    @override_settings(
        SUPABASE_URL="https://project.supabase.co",
        SUPABASE_PUBLIC_KEY="",
        DEBUG=False,
        SURREALDB_OFFLINE=False,
    )
    def test_partial_supabase_config_fails_closed_in_production(self):
        """A half-configured Supabase deployment must not silently enable local password auth."""
        authenticated = SupabaseAuthBackend().authenticate(None, username=self.user.username, password=self.password)

        self.assertIsNone(authenticated)

    @override_settings(SUPABASE_URL="", SUPABASE_PUBLIC_KEY="", DEBUG=False, SURREALDB_OFFLINE=False)
    def test_unconfigured_supabase_fails_closed_in_production(self):
        authenticated = SupabaseAuthBackend().authenticate(None, username=self.user.username, password=self.password)

        self.assertIsNone(authenticated)

    def test_emailless_supabase_identity_fails_closed(self):
        """Account sync must reject identities with no usable email instead of crashing on None."""
        from extractor.auth import sync_supabase_user

        with self.assertRaises(ValueError):
            sync_supabase_user({"user": {"id": "phone-user", "email": None}}, None)


class AdminLoginTurnstileTests(TestCase):
    """The admin login form must render the Turnstile widget: the shared
    SupabaseAuthBackend rejects token-less POSTs whenever
    CF_TURNSTILE_SITE_KEY is configured, so a widget-less form is a dead end."""

    @override_settings(CF_TURNSTILE_SITE_KEY="site-key")
    def test_admin_login_renders_turnstile_widget_when_configured(self):
        response = self.client.get("/admin/login/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "cf-turnstile")
        self.assertContains(response, "challenges.cloudflare.com/turnstile")

    @override_settings(CF_TURNSTILE_SITE_KEY="")
    def test_admin_login_omits_turnstile_when_unconfigured(self):
        response = self.client.get("/admin/login/")
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "cf-turnstile")


class EmailUniquenessTests(TestCase):
    """Coverage for migration 0024's duplicate-email merge, the LOWER(email)
    unique index, and the IntegrityError savepoint race fallback (AUD-390/AUD-418)."""

    def _drop_email_unique_index(self):
        from django.db import connection

        with connection.cursor() as cursor:
            cursor.execute("DROP INDEX IF EXISTS auth_user_email_lower_uniq")

    def test_get_or_create_binds_duplicate_emails_to_lowest_pk(self):
        from extractor.auth import _get_or_create_django_user

        self._drop_email_unique_index()
        canonical = User.objects.create_user(username="canonical", email="Person@Example.com", password="x")
        User.objects.create_user(username="dup", email="person@example.com", password="x")

        with self.assertLogs("extractor.auth", level="WARNING") as logs:
            user, created = _get_or_create_django_user("person@example.com", "newuser")

        self.assertFalse(created)
        self.assertEqual(user.pk, canonical.pk)
        self.assertTrue(any("Multiple Django users share email" in line for line in logs.output))

    def test_get_or_create_recovers_from_concurrent_insert_race(self):
        from contextlib import nullcontext

        from django.db import IntegrityError

        from extractor.auth import _get_or_create_django_user

        def racing_create(**kwargs):
            # Simulate a concurrent first-login winning the LOWER(email)
            # unique-index insert between our lookup and our create. The rival
            # row must survive the savepoint rollback a real IntegrityError
            # triggers, so the inner atomic is neutralized for this test —
            # in production the rival commits on a different transaction.
            User.objects.bulk_create(
                [User(username=f"rival_{kwargs['username'][:40]}", email=kwargs["email"], is_active=True)]
            )
            raise IntegrityError('duplicate key value violates unique constraint "auth_user_email_lower_uniq"')

        with (
            patch("extractor.auth.transaction.atomic", side_effect=lambda *a, **k: nullcontext()),
            patch.object(User.objects, "create", side_effect=racing_create),
        ):
            user, created = _get_or_create_django_user("race@example.com", "raceuser")

        self.assertFalse(created)
        self.assertEqual(user.email, "race@example.com")
        self.assertEqual(User.objects.filter(email__iexact="race@example.com").count(), 1)

    def test_dedupe_user_emails_merges_duplicates_onto_lowest_pk(self):
        import importlib

        from django.apps import apps
        from django.contrib.auth.models import Group

        from extractor.models import SourceDocument

        migration = importlib.import_module("extractor.migrations.0024_user_email_unique")
        self._drop_email_unique_index()

        canonical = User.objects.create_user(username="canonical", email="Merge@Example.com", password="x")
        dup = User.objects.create_user(username="dup", email="merge@example.com", password="x")
        group = Group.objects.create(name="editors")
        dup.groups.add(group)
        doc = SourceDocument.objects.create(uploaded_by=dup, original_filename="owned.txt", file_hash="dedupe-hash-1")

        migration.dedupe_user_emails(apps, None)

        self.assertFalse(User.objects.filter(pk=dup.pk).exists())
        doc.refresh_from_db()
        self.assertEqual(doc.uploaded_by_id, canonical.pk)
        self.assertIn(group, canonical.groups.all())

    def test_dedupe_user_emails_survives_shared_group_collision(self):
        """Regression: dup and canonical sharing a group/permission must not
        abort the migration — the through-table unique_together collision on
        the bulk reassignment is pre-cleared, and the canonical row already
        represents the membership."""
        import importlib

        from django.apps import apps
        from django.contrib.auth.models import Group

        migration = importlib.import_module("extractor.migrations.0024_user_email_unique")
        self._drop_email_unique_index()

        canonical = User.objects.create_user(username="canonical2", email="Shared@Example.com", password="x")
        dup = User.objects.create_user(username="dup2", email="shared@example.com", password="x")
        shared = Group.objects.create(name="shared-editors")
        canonical.groups.add(shared)
        dup.groups.add(shared)
        dup_only = Group.objects.create(name="dup-only")
        dup.groups.add(dup_only)

        migration.dedupe_user_emails(apps, None)

        self.assertFalse(User.objects.filter(pk=dup.pk).exists())
        # Shared membership survives as exactly one row; dup-only membership transfers.
        self.assertEqual(canonical.groups.filter(pk=shared.pk).count(), 1)
        self.assertIn(dup_only, canonical.groups.all())
