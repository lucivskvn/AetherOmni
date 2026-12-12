from unittest.mock import MagicMock, patch

from django.contrib.auth.models import User
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse

from extractor.models import AuditAction
from extractor.utils import AuditEvent, log_audit_event
from extractor.views import get_request_actor_id
from extractor.views.view_audit import _parse_surreal_audit_details, _parse_surreal_audit_log


class StableSupabaseIdentityTestCase(TestCase):
    """Production ownership must not depend on a Cloud Run instance's local PK."""

    def test_request_actor_id_prefers_the_supabase_subject_in_production(self):
        user = User.objects.create_user(username="stable-owner", password="password123")
        request = RequestFactory().get("/")
        request.user = user
        request.session = {"supabase_user_id": "c955747c-322f-4e92-b933-5bca794710b3"}

        with self.settings(SURREALDB_OFFLINE=False):
            self.assertEqual(get_request_actor_id(request), "c955747c-322f-4e92-b933-5bca794710b3")

    def test_production_session_missing_supabase_subject_is_logged_out(self):
        user = User.objects.create_user(username="stale-owner", password="password123")
        self.client.force_login(user)

        with self.settings(SURREALDB_OFFLINE=False), patch("extractor.utils.log_audit_event"):
            response = self.client.get(reverse("dashboard"))

        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("login"), response["Location"])
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_request_actor_id_keeps_local_id_for_explicit_offline_mode(self):
        user = User.objects.create_user(username="offline-owner", password="password123")
        request = RequestFactory().get("/")
        request.user = user
        request.session = {"supabase_user_id": "c955747c-322f-4e92-b933-5bca794710b3"}

        with self.settings(SURREALDB_OFFLINE=True):
            self.assertEqual(get_request_actor_id(request), str(user.id))

    @patch("extractor.surreal_db.log_audit")
    def test_audit_event_writes_the_stable_actor_id(self, mock_log_audit):
        user = User.objects.create_user(username="audit-owner", password="password123")

        log_audit_event(AuditEvent(action=AuditAction.LOGIN, user=user, actor_id="stable-supabase-subject"))

        self.assertEqual(mock_log_audit.call_args.kwargs["user_id"], "stable-supabase-subject")

    def test_surreal_audit_metadata_is_rendered_as_details(self):
        audit_log = _parse_surreal_audit_log(
            {
                "id": "audit:one",
                "timestamp": "2026-08-12T02:00:00Z",
                "action": AuditAction.LOGIN,
                "metadata": "Login succeeded",
            },
            {},
        )

        self.assertEqual(audit_log.details, "Login succeeded")

    def test_surreal_audit_details_support_structured_and_serialized_metadata(self):
        self.assertEqual(
            _parse_surreal_audit_details({"metadata": {"details": "Structured event"}}), "Structured event"
        )
        self.assertEqual(
            _parse_surreal_audit_details({"metadata": '{"details": "Serialized event"}'}), "Serialized event"
        )

    @patch("extractor.views.view_common.build_users_map")
    @patch("extractor.surreal_db.run")
    @patch("extractor.surreal_db.first_result")
    @patch("extractor.surreal_db.get_document")
    @patch("extractor.surreal_db.get_documents")
    def test_surreal_audit_logs_batch_fetches_documents(
        self, mock_get_docs, mock_get_doc, mock_first_result, mock_run, mock_users_map
    ):
        from extractor.views.view_audit import _get_surreal_audit_logs

        user = User.objects.create_user(username="batch-audit-user", password="password123")
        request = RequestFactory().get("/")
        request.user = user
        request.session = {}

        raw_logs = [
            {
                "id": f"audit:{i}",
                "timestamp": "2026-08-12T02:00:00Z",
                "action": "UPLOAD",
                "user_id": str(user.id),
                "doc_uuid": f"00000000-0000-0000-0000-00000000000{i % 5}",
                "details": f"Details {i}",
                "ip_address": "127.0.0.1",
            }
            for i in range(20)
        ]
        mock_run.return_value = [raw_logs]
        mock_first_result.return_value = raw_logs
        mock_users_map.return_value = {str(user.id): user}
        mock_get_docs.return_value = [
            {
                "doc_uuid": f"00000000-0000-0000-0000-00000000000{i}",
                "title": f"Doc {i}",
                "original_filename": f"file_{i}.pdf",
                "status": "COMPLETED",
            }
            for i in range(5)
        ]

        result = _get_surreal_audit_logs(request, True, "", "", "")

        self.assertEqual(len(result["logs"]), 20)
        mock_get_docs.assert_called_once()
        mock_get_doc.assert_not_called()


class TurnstileDispatchContractTests(TestCase):
    @override_settings(CF_TURNSTILE_SITE_KEY="site-key", CF_TURNSTILE_SECRET_KEY="secret")
    @patch("urllib.request.urlopen")
    def test_view_precheck_does_not_redeem_single_use_token(self, mock_urlopen):
        from extractor.views.view_auth import _turnstile_token_error

        request = MagicMock(POST={"cf-turnstile-response": "single-use-token"})

        self.assertIsNone(_turnstile_token_error(request))
        mock_urlopen.assert_not_called()


class SecurityAuthTestCase(TestCase):
    """Verifies that various authentication, registration, recovery, and settings input checks are secure."""

    def assert_supabase_captcha_payload(self, mock_urlopen):
        import json

        request_body = json.loads(mock_urlopen.call_args.args[0].data.decode("utf-8"))
        self.assertNotIn("captcha_token", request_body)
        self.assertEqual(request_body["gotrue_meta_security"], {"captcha_token": "valid-captcha-token"})

    @patch("urllib.request.urlopen")
    def test_registration_sends_captcha_in_gotrue_security_metadata(self, mock_urlopen):
        from extractor.views.view_auth import _register_supabase_user

        mock_response = MagicMock()
        mock_response.__enter__.return_value = mock_response
        mock_urlopen.return_value = mock_response

        success, error_message = _register_supabase_user(
            "https://project.supabase.co",
            "mock-public-key",
            "test@example.com",
            "password123",
            "https://app.example.com",
            "valid-captcha-token",
        )

        self.assertTrue(success)
        self.assertIsNone(error_message)
        self.assert_supabase_captcha_payload(mock_urlopen)

    @patch("urllib.request.urlopen")
    def test_recovery_sends_captcha_in_gotrue_security_metadata(self, mock_urlopen):
        from extractor.views.view_auth import _send_supabase_recovery

        mock_response = MagicMock()
        mock_response.__enter__.return_value = mock_response
        mock_urlopen.return_value = mock_response

        success, error_message = _send_supabase_recovery(
            "test@example.com",
            "https://project.supabase.co",
            "mock-public-key",
            "https://app.example.com",
            "valid-captcha-token",
        )

        self.assertTrue(success)
        self.assertIsNone(error_message)
        self.assert_supabase_captcha_payload(mock_urlopen)

    def test_login_requires_turnstile_token_when_configured(self):
        with self.settings(CF_TURNSTILE_SITE_KEY="test-site-key"):
            response = self.client.post(
                reverse("login"),
                {"username": "test@example.com", "password": "password123"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "CAPTCHA verification is required")

    def test_login_turnstile_guard_is_non_blocking_for_the_submit_button(self):
        with self.settings(CF_TURNSTILE_SITE_KEY="test-site-key"):
            response = self.client.get(reverse("login"))

        self.assertContains(response, "showTurnstileValidationError")
        self.assertContains(response, "e.defaultPrevented")
        self.assertNotContains(response, "Please complete the CAPTCHA verification before submitting.")

    def test_register_view_rejects_reserved_emails(self):
        with self.settings(SUPABASE_URL="https://project.supabase.co", SUPABASE_PUBLIC_KEY="mock-public-key"):
            # Register user with admin@
            response = self.client.post(
                reverse("register"),
                {"email": "admin@something.com", "password": "password123", "confirm_password": "password123"},
            )
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, "Registration of administrative or system email addresses is not permitted.")

            # The configured ADMIN_EMAIL identity is also reserved (AUD-275).
            with self.settings(ADMIN_EMAIL="root@corp.example.com"):
                response = self.client.post(
                    reverse("register"),
                    {
                        "email": "root@corp.example.com",
                        "password": "password123",
                        "confirm_password": "password123",
                    },
                )
                self.assertEqual(response.status_code, 200)
                self.assertContains(
                    response, "Registration of administrative or system email addresses is not permitted."
                )

    def test_register_view_validates_email_format(self):
        with self.settings(SUPABASE_URL="https://project.supabase.co", SUPABASE_PUBLIC_KEY="mock-public-key"):
            response = self.client.post(
                reverse("register"),
                {"email": "invalid-email-format", "password": "password123", "confirm_password": "password123"},
            )
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, "Invalid email format.")

    @patch("urllib.request.urlopen")
    def test_register_view_scheme_validation(self, mock_urlopen):
        # Attempt to register when SUPABASE_URL has an insecure HTTP scheme in production (DEBUG=False)
        with self.settings(
            SUPABASE_URL="http://insecure-supabase.co", SUPABASE_PUBLIC_KEY="mock-public-key", DEBUG=False
        ):
            response = self.client.post(
                reverse("register"),
                {"email": "test@example.com", "password": "password123", "confirm_password": "password123"},
            )
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, "the authentication service rejected the request")

    @patch("urllib.request.urlopen")
    def test_forgot_password_success_uses_enumeration_safe_wording(self, mock_urlopen):
        mock_response = MagicMock()
        mock_response.__enter__.return_value = mock_response
        mock_urlopen.return_value = mock_response

        with self.settings(SUPABASE_URL="https://project.supabase.co", SUPABASE_PUBLIC_KEY="mock-public-key"):
            response = self.client.post(reverse("forgot_password"), {"email": "test@example.com"}, follow=True)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "If an account exists for that address")
        self.assertNotContains(response, "Password recovery link has been sent!")

    @patch("urllib.request.urlopen")
    def test_forgot_password_provider_outage_does_not_claim_recovery_link(self, mock_urlopen):
        import io
        import urllib.error

        mock_urlopen.side_effect = urllib.error.HTTPError(
            "https://project.supabase.co/auth/v1/recover",
            503,
            "Service Unavailable",
            {},
            io.BytesIO(b'{"message":"upstream down"}'),
        )
        with self.settings(SUPABASE_URL="https://project.supabase.co", SUPABASE_PUBLIC_KEY="mock-public-key"):
            response = self.client.post(reverse("forgot_password"), {"email": "test@example.com"})

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "authentication service is temporarily unavailable")
        self.assertNotContains(response, "If an account exists for that address")
        self.assertNotContains(response, "upstream down")

    @patch("urllib.request.urlopen")
    def test_forgot_password_credential_error_remains_enumeration_safe(self, mock_urlopen):
        import io
        import urllib.error

        mock_urlopen.side_effect = urllib.error.HTTPError(
            "https://project.supabase.co/auth/v1/recover",
            400,
            "Bad Request",
            {},
            io.BytesIO(b'{"message":"user not found"}'),
        )
        with self.settings(SUPABASE_URL="https://project.supabase.co", SUPABASE_PUBLIC_KEY="mock-public-key"):
            response = self.client.post(reverse("forgot_password"), {"email": "test@example.com"})

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "If an account exists for that address")
        self.assertNotContains(response, "user not found")

    @patch("urllib.request.urlopen")
    def test_forgot_password_scheme_validation(self, mock_urlopen):
        # Attempt recovery with insecure HTTP URL when DEBUG=False
        with self.settings(
            SUPABASE_URL="http://insecure-supabase.co", SUPABASE_PUBLIC_KEY="mock-public-key", DEBUG=False
        ):
            response = self.client.post(reverse("forgot_password"), {"email": "test@example.com"})
            self.assertEqual(response.status_code, 200)
            # Provider errors are collapsed to a generic message to prevent
            # account enumeration (AUD-276).
            self.assertContains(response, "If an account exists for that address")

    def test_login_page_renders_turnstile_widget_when_configured(self):
        with self.settings(CF_TURNSTILE_SITE_KEY="test-site-key"):
            response = self.client.get(reverse("login"))
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, "https://challenges.cloudflare.com/turnstile/v0/api.js")
            self.assertContains(response, 'data-sitekey="test-site-key"')

    def test_register_page_renders_turnstile_widget_when_configured(self):
        with self.settings(CF_TURNSTILE_SITE_KEY="test-site-key"):
            response = self.client.get(reverse("register"))
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, "https://challenges.cloudflare.com/turnstile/v0/api.js")
            self.assertContains(response, 'data-sitekey="test-site-key"')

    @patch("urllib.request.urlopen")
    def test_supabase_app_metadata_admin_promotion(self, mock_urlopen):
        """SEC-04: app_metadata.is_admin must NOT grant Django superuser.
        Only ADMIN_EMAIL environment variable grants admin privileges.
        Verifies the privilege escalation vector is closed."""
        import json

        from extractor.auth import SupabaseAuthBackend

        # User has app_metadata.is_admin = True — this must be IGNORED
        mock_resp = MagicMock()
        mock_resp.__enter__.return_value = mock_resp
        mock_resp.read.return_value = json.dumps(
            {"user": {"id": "mock-uuid-2", "email": "promoted_user@example.com", "app_metadata": {"is_admin": True}}}
        ).encode("utf-8")
        mock_urlopen.return_value = mock_resp

        backend = SupabaseAuthBackend()
        with self.settings(
            SUPABASE_URL="https://project.supabase.co",
            SUPABASE_PUBLIC_KEY="mock-public-key",
            CF_TURNSTILE_SITE_KEY="",
            ADMIN_EMAIL="",  # No ADMIN_EMAIL configured — nobody should be promoted
            DEBUG=False,
        ):
            user = backend.authenticate(None, username="promoted_user@example.com", password="password123")

            self.assertIsNotNone(user)
            # SEC-04: app_metadata.is_admin must NOT grant superuser
            self.assertFalse(user.is_superuser, "app_metadata.is_admin must not grant Django superuser (SEC-04)")
            self.assertFalse(user.is_staff, "app_metadata.is_admin must not grant Django staff (SEC-04)")

    @patch("urllib.request.urlopen")
    def test_first_user_is_not_automatically_promoted(self, mock_urlopen):
        import json

        from django.contrib.auth.models import User

        from extractor.auth import SupabaseAuthBackend

        # An empty local database must not turn the first public signup into an administrator.
        User.objects.all().delete()

        mock_resp = MagicMock()
        mock_resp.__enter__.return_value = mock_resp
        mock_resp.read.return_value = json.dumps(
            {"user": {"id": "mock-uuid-3", "email": "first_user@example.com"}}
        ).encode("utf-8")
        mock_urlopen.return_value = mock_resp

        backend = SupabaseAuthBackend()
        with self.settings(
            SUPABASE_URL="https://project.supabase.co",
            SUPABASE_PUBLIC_KEY="mock-public-key",
            CF_TURNSTILE_SITE_KEY="",
            DEBUG=False,
        ):
            user = backend.authenticate(None, username="first_user@example.com", password="password123")

            self.assertIsNotNone(user)
            self.assertFalse(user.is_superuser)
            self.assertFalse(user.is_staff)

    def test_static_example_email_is_not_an_admin_grant(self):
        from extractor.auth import sync_supabase_user

        with self.settings(ADMIN_EMAIL=""):
            user = sync_supabase_user(None, {"user": {"email": "admin@example.com"}}, "admin@example.com")

        self.assertFalse(user.is_superuser)
        self.assertFalse(user.is_staff)

    def test_forgot_password_page_renders_turnstile_widget_when_configured(self):
        with self.settings(CF_TURNSTILE_SITE_KEY="test-site-key"):
            response = self.client.get(reverse("forgot_password"))
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, "https://challenges.cloudflare.com/turnstile/v0/api.js")
            self.assertContains(response, 'data-sitekey="test-site-key"')
            self.assertContains(response, 'id="forgot-form"')

    def test_forgot_password_requires_turnstile_token_when_configured(self):
        with self.settings(
            SUPABASE_URL="https://project.supabase.co",
            SUPABASE_PUBLIC_KEY="mock-public-key",
            CF_TURNSTILE_SITE_KEY="test-site-key",
        ):
            response = self.client.post(reverse("forgot_password"), {"email": "test@example.com"})
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, "CAPTCHA verification is required")

    def test_register_requires_turnstile_token_when_configured(self):
        with self.settings(
            SUPABASE_URL="https://project.supabase.co",
            SUPABASE_PUBLIC_KEY="mock-public-key",
            CF_TURNSTILE_SITE_KEY="test-site-key",
        ):
            response = self.client.post(
                reverse("register"),
                {"email": "test@example.com", "password": "password123", "confirm_password": "password123"},
            )
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, "CAPTCHA verification is required")

    @patch("urllib.request.urlopen")
    def test_supabase_admin_promotion_security(self, mock_urlopen):
        # Mock successful login response from Supabase for a normal user email but trying to log in as "admin"
        import json

        from django.contrib.auth.models import User

        from extractor.auth import SupabaseAuthBackend

        # Create an initial superuser so that the auto-admin bootstrapping does not trigger for the normal user
        User.objects.create_superuser(username="existing_admin", email="existing_admin@example.com", password="pwd")

        # User email is not admin@<domain>
        mock_resp = MagicMock()
        mock_resp.__enter__.return_value = mock_resp
        mock_resp.read.return_value = json.dumps(
            {"user": {"id": "mock-uuid-1", "email": "normal_user@example.com"}}
        ).encode("utf-8")
        mock_urlopen.return_value = mock_resp

        backend = SupabaseAuthBackend()
        with self.settings(
            SUPABASE_URL="https://project.supabase.co",
            SUPABASE_PUBLIC_KEY="mock-public-key",
            CF_TURNSTILE_SITE_KEY="",
            DEBUG=False,
        ):
            # Pass email as username
            user = backend.authenticate(None, username="normal_user@example.com", password="password123")

            self.assertIsNotNone(user)
            # Normal user should NOT be promoted to superuser/staff
            self.assertFalse(user.is_superuser)
            self.assertFalse(user.is_staff)

    def test_comma_separated_admin_emails(self):
        from extractor.auth import sync_supabase_user

        with self.settings(ADMIN_EMAIL="admin1@example.com, admin2@example.com"):
            user1 = sync_supabase_user(None, {"user": {"email": "admin1@example.com"}}, "admin1@example.com")
            user2 = sync_supabase_user(None, {"user": {"email": "ADMIN2@EXAMPLE.COM"}}, "ADMIN2@EXAMPLE.COM")
            user3 = sync_supabase_user(None, {"user": {"email": "other@example.com"}}, "other@example.com")

        self.assertTrue(user1.is_superuser)
        self.assertTrue(user1.is_staff)
        self.assertTrue(user2.is_superuser)
        self.assertTrue(user2.is_staff)
        self.assertFalse(user3.is_superuser)
        self.assertFalse(user3.is_staff)


class SupabaseSessionExchangeTestCase(TestCase):
    """Verifies Supabase client-side OAuth session exchange view."""

    def test_missing_access_token(self):
        import json

        response = self.client.post(
            reverse("supabase_session_exchange"),
            data=json.dumps({}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        data = response.json()
        self.assertIn("error", data)

    def test_unconfigured_supabase(self):
        import json

        with self.settings(SUPABASE_URL="", SUPABASE_PUBLIC_KEY=""):
            response = self.client.post(
                reverse("supabase_session_exchange"),
                data=json.dumps({"access_token": "mock-token"}),
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 503)

    @patch("urllib.request.urlopen")
    def test_successful_session_exchange(self, mock_urlopen):
        import json

        mock_resp = MagicMock()
        mock_resp.__enter__.return_value = mock_resp
        mock_resp.read.return_value = json.dumps({"id": "oauth-uuid-123", "email": "oauth.user@example.com"}).encode(
            "utf-8"
        )
        mock_urlopen.return_value = mock_resp

        with self.settings(
            SUPABASE_URL="https://project.supabase.co",
            SUPABASE_PUBLIC_KEY="mock-public-key",
            ADMIN_EMAIL="",
        ):
            response = self.client.post(
                reverse("supabase_session_exchange"),
                data=json.dumps({"access_token": "valid-mock-jwt"}),
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 200)
            data = response.json()
            self.assertEqual(data["status"], "ok")
            self.assertEqual(data["user"], "oauth.user")
            self.assertEqual(self.client.session.get("supabase_user_id"), "oauth-uuid-123")

    @patch("urllib.request.urlopen")
    def test_supabase_session_exchange_unconfirmed_email(self, mock_urlopen):
        """Verify SupabaseSessionExchangeView rejects unconfirmed email when SUPABASE_CONFIRM_EMAIL_REQUIRED is set."""
        import json

        mock_resp = MagicMock()
        mock_resp.__enter__.return_value = mock_resp
        mock_resp.read.return_value = json.dumps(
            {"id": "unconfirmed-uuid-123", "email": "unconfirmed@example.com", "email_confirmed_at": None}
        ).encode("utf-8")
        mock_urlopen.return_value = mock_resp

        with self.settings(
            SUPABASE_URL="https://project.supabase.co",
            SUPABASE_PUBLIC_KEY="mock-public-key",
            SUPABASE_CONFIRM_EMAIL_REQUIRED=True,
            ADMIN_EMAIL="",
        ):
            response = self.client.post(
                reverse("supabase_session_exchange"),
                data=json.dumps({"access_token": "unconfirmed-jwt"}),
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 403)
            data = response.json()
            self.assertEqual(data.get("error"), "Email address not verified.")

    def test_supabase_session_exchange_malformed_json_guard(self):
        """Verify SupabaseSessionExchangeView returns 400 on malformed JSON payload."""
        response = self.client.post(
            reverse("supabase_session_exchange"),
            data="not a valid json string {",
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        data = response.json()
        self.assertEqual(data.get("error"), "Invalid JSON payload.")

    def test_supabase_session_exchange_body_at_size_limit_allowed(self):
        """A body of exactly MAX_JSON_BODY_BYTES passes the size gate and reaches JSON parsing."""
        from extractor.views import MAX_JSON_BODY_BYTES

        pad_len = MAX_JSON_BODY_BYTES - len(b'{"pad":""}')
        payload = b'{"pad":"' + b"x" * pad_len + b'"}'
        self.assertEqual(len(payload), MAX_JSON_BODY_BYTES)
        response = self.client.post(
            reverse("supabase_session_exchange"),
            data=payload,
            content_type="application/json",
        )
        self.assertNotEqual(response.status_code, 413)

    def test_supabase_session_exchange_body_over_size_limit_rejected(self):
        """A body one byte over MAX_JSON_BODY_BYTES returns 413 before parsing."""
        from extractor.views import MAX_JSON_BODY_BYTES

        payload = b'{"pad":"' + b"x" * (MAX_JSON_BODY_BYTES - len(b'{"pad":""}') + 1) + b'"}'
        self.assertEqual(len(payload), MAX_JSON_BODY_BYTES + 1)
        response = self.client.post(
            reverse("supabase_session_exchange"),
            data=payload,
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 413)
        self.assertEqual(response.json().get("error"), "Request body too large.")

    def test_session_exchange_non_string_access_token_returns_400(self):
        import json

        response = self.client.post(
            reverse("supabase_session_exchange"),
            data=json.dumps({"access_token": {"token": "not-a-string"}}),
            content_type="application/json",
            REMOTE_ADDR="198.51.100.41",
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json().get("error"), "Missing access token.")

    @patch("urllib.request.urlopen")
    def test_session_exchange_network_error_returns_503(self, mock_urlopen):
        import json
        import urllib.error

        mock_urlopen.side_effect = urllib.error.URLError("network unreachable")

        with self.settings(
            SUPABASE_URL="https://project.supabase.co",
            SUPABASE_PUBLIC_KEY="mock-public-key",
            ADMIN_EMAIL="",
        ):
            response = self.client.post(
                reverse("supabase_session_exchange"),
                data=json.dumps({"access_token": "any-token"}),
                content_type="application/json",
                REMOTE_ADDR="198.51.100.42",
            )
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response.json().get("error"), "Authentication service unavailable.")

    @patch("urllib.request.urlopen")
    def test_session_exchange_provider_outage_returns_503(self, mock_urlopen):
        """Supabase 429/5xx during token validation must not masquerade as a 401 bad token."""
        import io
        import json
        import urllib.error

        mock_urlopen.side_effect = urllib.error.HTTPError(
            url="https://project.supabase.co/auth/v1/user",
            code=503,
            msg="Service Unavailable",
            hdrs=None,
            fp=io.BytesIO(b'{"message":"upstream unavailable"}'),
        )

        with self.settings(
            SUPABASE_URL="https://project.supabase.co",
            SUPABASE_PUBLIC_KEY="mock-public-key",
            ADMIN_EMAIL="",
        ):
            response = self.client.post(
                reverse("supabase_session_exchange"),
                data=json.dumps({"access_token": "any-token"}),
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response.json().get("error"), "Authentication service unavailable.")

    @patch("urllib.request.urlopen")
    def test_session_exchange_bad_token_still_returns_401(self, mock_urlopen):
        """Genuine 4xx rejections still surface as authentication failures."""
        import io
        import json
        import urllib.error

        mock_urlopen.side_effect = urllib.error.HTTPError(
            url="https://project.supabase.co/auth/v1/user",
            code=401,
            msg="Unauthorized",
            hdrs=None,
            fp=io.BytesIO(b'{"message":"invalid JWT"}'),
        )

        with self.settings(
            SUPABASE_URL="https://project.supabase.co",
            SUPABASE_PUBLIC_KEY="mock-public-key",
            ADMIN_EMAIL="",
        ):
            response = self.client.post(
                reverse("supabase_session_exchange"),
                data=json.dumps({"access_token": "bad-token"}),
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 401)
            self.assertEqual(response.json().get("error"), "Authentication failed.")
