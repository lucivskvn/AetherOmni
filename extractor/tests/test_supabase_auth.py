import json
import urllib.error
from unittest.mock import MagicMock, patch

from django.contrib.auth.models import User
from django.test import TestCase, override_settings

from extractor.auth import SupabaseAuthBackend


class SupabaseAuthBackendSecurityTests(TestCase):
    def setUp(self):
        self.email = "member@example.com"
        self.password = "Strong-password-123"
        self.user = User.objects.create_user(username="member", email=self.email, password=self.password)

    def _successful_response(self, is_admin):
        response = MagicMock()
        response.read.return_value = json.dumps(
            {
                "user": {
                    "id": "supabase-user-id",
                    "email": self.email,
                    "app_metadata": {"is_admin": is_admin},
                }
            }
        ).encode("utf-8")
        response.__enter__.return_value = response
        return response

    @override_settings(SUPABASE_URL="https://project.supabase.co", SUPABASE_PUBLIC_KEY="public-key")
    @patch("urllib.request.urlopen")
    def test_supabase_role_demotion_clears_django_admin_flags(self, mock_urlopen):
        self.user.is_superuser = True
        self.user.is_staff = True
        self.user.save()
        mock_urlopen.return_value = self._successful_response(is_admin=False)

        authenticated = SupabaseAuthBackend().authenticate(
            MagicMock(POST={}), username=self.email, password=self.password
        )

        self.assertEqual(authenticated.pk, self.user.pk)
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_superuser)
        self.assertFalse(self.user.is_staff)

    @override_settings(SUPABASE_URL="https://project.supabase.co", SUPABASE_PUBLIC_KEY="public-key")
    @patch("urllib.request.urlopen")
    def test_staff_only_demotion_is_logged(self, mock_urlopen):
        # A staff-but-not-superuser account losing privileges must still emit
        # the demotion warning — privilege removal is never silent.
        self.user.is_staff = True
        self.user.is_superuser = False
        self.user.save()
        mock_urlopen.return_value = self._successful_response(is_admin=False)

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
    @patch("urllib.request.urlopen")
    def test_turnstile_token_is_not_redeemed_before_supabase_dispatch(self, mock_urlopen):
        mock_urlopen.return_value = self._successful_response(is_admin=False)
        request = MagicMock(POST={"cf-turnstile-response": "single-use-token"})

        authenticated = SupabaseAuthBackend().authenticate(request, username=self.email, password=self.password)

        self.assertEqual(authenticated.pk, self.user.pk)
        requested_urls = [call.args[0].full_url for call in mock_urlopen.call_args_list]
        self.assertFalse(any("challenges.cloudflare.com" in url for url in requested_urls))
        self.assertTrue(any("supabase" in url for url in requested_urls))

    @override_settings(SUPABASE_URL="https://project.supabase.co", SUPABASE_PUBLIC_KEY="public-key")
    @patch("urllib.request.urlopen")
    def test_configured_supabase_failure_never_falls_back_to_local_password(self, mock_urlopen):
        mock_urlopen.side_effect = urllib.error.URLError("Supabase unavailable")

        authenticated = SupabaseAuthBackend().authenticate(
            MagicMock(POST={}), username=self.email, password=self.password
        )

        self.assertIsNone(authenticated)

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
            sync_supabase_user(None, {"user": {"id": "phone-user", "email": None}}, None)
