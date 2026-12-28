from unittest.mock import MagicMock, patch

from django.contrib.auth.models import User
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse

from core.session_keys import SUPABASE_REFRESH_TOKEN_SESSION_KEY
from extractor.models import AuditAction
from extractor.tests.http_fixtures import json_response, ok_response, status_error, transport_error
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

    @patch("extractor.surreal_db.insert_audit_log_row")
    def test_audit_event_writes_the_stable_actor_id(self, mock_insert_audit):
        user = User.objects.create_user(username="audit-owner", password="password123")

        log_audit_event(AuditEvent(action=AuditAction.LOGIN, user=user, actor_id="stable-supabase-subject"))

        self.assertEqual(mock_insert_audit.call_args.kwargs["user_id"], "stable-supabase-subject")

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
    @patch("extractor.http_utils.request")
    def test_view_precheck_does_not_redeem_single_use_token(self, mock_request):
        from extractor.views.view_auth import _turnstile_token_error

        request = MagicMock(POST={"cf-turnstile-response": "single-use-token"})

        self.assertIsNone(_turnstile_token_error(request))
        mock_request.assert_not_called()


class SecurityAuthTestCase(TestCase):
    """Verifies that various authentication, registration, recovery, and settings input checks are secure."""

    def setUp(self):
        # The offline rate limiter shares the Django cache across tests in a
        # run, so cumulative POSTs in one test can exhaust the per-scope budget
        # of a later test — an ordering-dependent false failure. Reset it per
        # test so each exercises the view logic, not the suite's history.
        from django.core.cache import cache

        cache.clear()

    def assert_supabase_captcha_payload(self, mock_request):
        request_body = mock_request.call_args.kwargs["json_body"]
        self.assertNotIn("captcha_token", request_body)
        self.assertEqual(request_body["gotrue_meta_security"], {"captcha_token": "valid-captcha-token"})

    @patch("extractor.http_utils.request")
    def test_registration_sends_captcha_in_gotrue_security_metadata(self, mock_request):
        from extractor.views.view_auth import _register_supabase_user, _SupabaseAuthContext

        mock_request.return_value = ok_response()
        ctx = _SupabaseAuthContext(
            url="https://project.supabase.co",
            key="mock-public-key",
            app_url="https://app.example.com",
            captcha_token="valid-captcha-token",
        )

        success, error_message = _register_supabase_user("test@example.com", "password123", ctx)

        self.assertTrue(success)
        self.assertIsNone(error_message)
        self.assert_supabase_captcha_payload(mock_request)

    @patch("extractor.http_utils.request")
    def test_recovery_sends_captcha_in_gotrue_security_metadata(self, mock_request):
        from extractor.views.view_auth import _send_supabase_recovery, _SupabaseAuthContext

        mock_request.return_value = ok_response()
        ctx = _SupabaseAuthContext(
            url="https://project.supabase.co",
            key="mock-public-key",
            app_url="https://app.example.com",
            captcha_token="valid-captcha-token",
        )

        success, error_message = _send_supabase_recovery("test@example.com", ctx)

        self.assertTrue(success)
        self.assertIsNone(error_message)
        self.assert_supabase_captcha_payload(mock_request)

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

        # The guard wiring ships in the extracted static module; the response
        # pins the reference, and the behavior contract pins the module source.
        self.assertContains(response, "js/base.js")
        from pathlib import Path

        from django.conf import settings as dj_settings

        base_js = (Path(dj_settings.BASE_DIR) / "static" / "js" / "base.js").read_text(encoding="utf-8")
        self.assertIn("showTurnstileValidationError", base_js)
        self.assertIn("e.defaultPrevented", base_js)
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

    def test_register_view_preserves_typed_email_on_error(self):
        # Error re-renders must repopulate the email input — wiping it forces
        # users to retype after every validation/Turnstile/rate-limit failure.
        with self.settings(SUPABASE_URL="https://project.supabase.co", SUPABASE_PUBLIC_KEY="mock-public-key"):
            response = self.client.post(
                reverse("register"),
                {"email": "typed@example.com", "password": "password123", "confirm_password": "different456"},
            )
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, 'value="typed@example.com"')

    def test_forgot_password_preserves_typed_email_on_error(self):
        with self.settings(SUPABASE_URL="https://project.supabase.co", SUPABASE_PUBLIC_KEY="mock-public-key"):
            response = self.client.post(
                reverse("forgot_password"),
                {"email": "not-an-email"},
            )
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, 'value="not-an-email"')

    @patch("extractor.http_utils.request")
    def test_register_view_scheme_validation(self, mock_request):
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

    @patch("extractor.http_utils.request")
    def test_forgot_password_success_uses_enumeration_safe_wording(self, mock_request):
        mock_request.return_value = ok_response()

        with self.settings(SUPABASE_URL="https://project.supabase.co", SUPABASE_PUBLIC_KEY="mock-public-key"):
            response = self.client.post(reverse("forgot_password"), {"email": "test@example.com"}, follow=True)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "If an account exists for that address")
        self.assertNotContains(response, "Password recovery link has been sent!")

    @patch("extractor.http_utils.request")
    def test_forgot_password_provider_outage_does_not_claim_recovery_link(self, mock_request):
        mock_request.side_effect = status_error(503, body='{"message":"upstream down"}')
        with self.settings(SUPABASE_URL="https://project.supabase.co", SUPABASE_PUBLIC_KEY="mock-public-key"):
            response = self.client.post(reverse("forgot_password"), {"email": "test@example.com"})

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "authentication service is temporarily unavailable")
        self.assertNotContains(response, "If an account exists for that address")
        self.assertNotContains(response, "upstream down")

    @patch("extractor.http_utils.request")
    def test_forgot_password_credential_error_remains_enumeration_safe(self, mock_request):
        mock_request.side_effect = status_error(400, body='{"message":"user not found"}')
        with self.settings(SUPABASE_URL="https://project.supabase.co", SUPABASE_PUBLIC_KEY="mock-public-key"):
            response = self.client.post(reverse("forgot_password"), {"email": "test@example.com"}, follow=True)

        # Enumeration safety covers the response SHAPE, not just the copy: a
        # non-transient failure must mirror the success chrome exactly —
        # redirect to login carrying the same neutral message at the same
        # alert level. The level is load-bearing chrome: the template renders
        # success vs error cards with distinct classes and icons, so an
        # error-level neutral message would still enumerate accounts.
        self.assertRedirects(response, reverse("login"))
        self.assertContains(response, "If an account exists for that address")
        self.assertContains(response, "alert-success")
        self.assertNotContains(response, "alert-error")
        self.assertNotContains(response, "user not found")

    @patch("extractor.http_utils.request")
    def test_forgot_password_scheme_validation(self, mock_request):
        # Attempt recovery with insecure HTTP URL when DEBUG=False
        with self.settings(
            SUPABASE_URL="http://insecure-supabase.co", SUPABASE_PUBLIC_KEY="mock-public-key", DEBUG=False
        ):
            response = self.client.post(reverse("forgot_password"), {"email": "test@example.com"}, follow=True)
            # Provider errors are collapsed to a generic message to prevent
            # account enumeration (AUD-276), and non-transient failures mirror
            # the success chrome exactly (redirect included).
            self.assertRedirects(response, reverse("login"))
            self.assertContains(response, "If an account exists for that address")

    def test_login_page_renders_turnstile_widget_when_configured(self):
        with self.settings(CF_TURNSTILE_SITE_KEY="test-site-key"):
            response = self.client.get(reverse("login"))
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, 'data-sitekey="test-site-key"')
            # The loader script is deliberately absent server-side: base.js
            # injects it in explicit-render mode only when a renderable widget
            # exists, so the widget theme can bind to the effective site theme
            # and re-render on toggle. A static tag would double-render.
            self.assertNotContains(response, "turnstile/v0/api.js")

    def test_register_page_renders_turnstile_widget_when_configured(self):
        with self.settings(CF_TURNSTILE_SITE_KEY="test-site-key"):
            response = self.client.get(reverse("register"))
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, 'data-sitekey="test-site-key"')
            # The loader script is deliberately absent server-side: base.js
            # injects it in explicit-render mode only when a renderable widget
            # exists, so the widget theme can bind to the effective site theme
            # and re-render on toggle. A static tag would double-render.
            self.assertNotContains(response, "turnstile/v0/api.js")

    @patch("extractor.http_utils.request")
    def test_supabase_app_metadata_admin_promotion(self, mock_request):
        """SEC-04: app_metadata.is_admin must NOT grant Django superuser.
        Only ADMIN_EMAIL environment variable grants admin privileges.
        Verifies the privilege escalation vector is closed."""
        from extractor.auth import SupabaseAuthBackend

        # User has app_metadata.is_admin = True — this must be IGNORED
        mock_request.return_value = json_response(
            {
                "user": {
                    "id": "mock-uuid-2",
                    "email": "promoted_user@example.com",
                    "email_confirmed_at": "2026-01-01T00:00:00Z",
                    "app_metadata": {"is_admin": True},
                }
            }
        )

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

    @patch("extractor.http_utils.request")
    def test_first_user_is_not_automatically_promoted(self, mock_request):
        from django.contrib.auth.models import User

        from extractor.auth import SupabaseAuthBackend

        # An empty local database must not turn the first public signup into an administrator.
        User.objects.all().delete()

        mock_request.return_value = json_response(
            {
                "user": {
                    "email_confirmed_at": "2026-01-01T00:00:00Z",
                    "id": "mock-uuid-3",
                    "email": "first_user@example.com",
                }
            }
        )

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
            user = sync_supabase_user({"user": {"email": "admin@example.com", "id": "sub-admin"}}, "admin@example.com")

        self.assertFalse(user.is_superuser)
        self.assertFalse(user.is_staff)

    def test_forgot_password_page_renders_turnstile_widget_when_configured(self):
        with self.settings(CF_TURNSTILE_SITE_KEY="test-site-key"):
            response = self.client.get(reverse("forgot_password"))
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, 'data-sitekey="test-site-key"')
            # The loader script is deliberately absent server-side: base.js
            # injects it in explicit-render mode only when a renderable widget
            # exists, so the widget theme can bind to the effective site theme
            # and re-render on toggle. A static tag would double-render.
            self.assertNotContains(response, "turnstile/v0/api.js")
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

    @patch("extractor.http_utils.request")
    def test_supabase_admin_promotion_security(self, mock_request):
        # Mock successful login response from Supabase for a normal user email but trying to log in as "admin"
        from django.contrib.auth.models import User

        from extractor.auth import SupabaseAuthBackend

        # Create an initial superuser so that the auto-admin bootstrapping does not trigger for the normal user
        User.objects.create_superuser(username="existing_admin", email="existing_admin@example.com", password="pwd")

        # User email is not admin@<domain>
        mock_request.return_value = json_response(
            {
                "user": {
                    "email_confirmed_at": "2026-01-01T00:00:00Z",
                    "id": "mock-uuid-1",
                    "email": "normal_user@example.com",
                }
            }
        )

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
            user1 = sync_supabase_user(
                {"user": {"email": "admin1@example.com", "id": "sub-admin1"}}, "admin1@example.com"
            )
            user2 = sync_supabase_user(
                {"user": {"email": "ADMIN2@EXAMPLE.COM", "id": "sub-admin2"}}, "ADMIN2@EXAMPLE.COM"
            )
            user3 = sync_supabase_user({"user": {"email": "other@example.com", "id": "sub-other"}}, "other@example.com")

        self.assertTrue(user1.is_superuser)
        self.assertTrue(user1.is_staff)
        self.assertTrue(user2.is_superuser)
        self.assertTrue(user2.is_staff)
        self.assertFalse(user3.is_superuser)
        self.assertFalse(user3.is_staff)


class SupabaseSessionExchangeTestCase(TestCase):
    """Verifies Supabase client-side OAuth session exchange view."""

    def setUp(self):
        # The offline rate limiter shares the Django cache across tests in a
        # run, so cumulative POSTs in one test can exhaust the per-scope budget
        # of a later test — an ordering-dependent false failure. Reset it per
        # test so each exercises the view logic, not the suite's history.
        from django.core.cache import cache

        cache.clear()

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

    @patch("extractor.http_utils.request")
    def test_successful_session_exchange(self, mock_request):
        import json

        mock_request.return_value = json_response(
            {"id": "oauth-uuid-123", "email": "oauth.user@example.com", "email_confirmed_at": "2026-01-01T00:00:00Z"}
        )

        with self.settings(
            SUPABASE_URL="https://project.supabase.co",
            SUPABASE_PUBLIC_KEY="mock-public-key",
            ADMIN_EMAIL="",
        ):
            response = self.client.post(
                reverse("supabase_session_exchange"),
                data=json.dumps({"access_token": "valid-mock-jwt", "refresh_token": "exchange-refresh-1"}),
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 200)
            data = response.json()
            self.assertEqual(data["status"], "ok")
            self.assertEqual(data["user"], "oauth.user")
            self.assertEqual(self.client.session.get("supabase_user_id"), "oauth-uuid-123")
            # Auth-1: the exchange stamps the revalidation epoch — the token was
            # validated moments ago, and the middleware measures staleness from
            # this stamp rather than flushing the fresh session immediately.
            self.assertIsNotNone(self.client.session.get("supabase_validated_at"))
            # The renewal credential rides this one-shot exchange into the
            # DB-backed session — the browser wipes its copy immediately after
            # (Auth-1 redesign, CodeRabbit on #611).
            self.assertEqual(self.client.session.get(SUPABASE_REFRESH_TOKEN_SESSION_KEY), "exchange-refresh-1")

    @patch("extractor.http_utils.request")
    def test_supabase_session_exchange_unconfirmed_email(self, mock_request):
        """Verify SupabaseSessionExchangeView rejects unconfirmed email when SUPABASE_CONFIRM_EMAIL_REQUIRED is set."""
        import json

        mock_request.return_value = json_response(
            {"id": "unconfirmed-uuid-123", "email": "unconfirmed@example.com", "email_confirmed_at": None}
        )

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

    @patch("extractor.http_utils.request")
    def test_confirmed_email_passes_enforcement(self, mock_request):
        import json

        mock_request.return_value = json_response(
            {"id": "confirmed-uuid", "email": "confirmed@example.com", "email_confirmed_at": "2026-01-01T00:00:00Z"}
        )

        with self.settings(
            SUPABASE_URL="https://project.supabase.co",
            SUPABASE_PUBLIC_KEY="mock-public-key",
            SUPABASE_CONFIRM_EMAIL_REQUIRED=True,
            ADMIN_EMAIL="",
        ):
            response = self.client.post(
                reverse("supabase_session_exchange"),
                data=json.dumps({"access_token": "confirmed-jwt"}),
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 200)

    @patch("extractor.http_utils.request")
    def test_enforcement_active_by_default(self, mock_request):
        # The setting must exist and default fail-closed: before it was
        # defined, the enforcement branch was unreachable dead code and
        # unconfirmed users signed in silently.
        import json

        mock_request.return_value = json_response(
            {"id": "unconfirmed-uuid", "email": "unconfirmed@example.com", "email_confirmed_at": None}
        )

        with self.settings(
            SUPABASE_URL="https://project.supabase.co",
            SUPABASE_PUBLIC_KEY="mock-public-key",
            ADMIN_EMAIL="",
        ):
            # Deliberately no SUPABASE_CONFIRM_EMAIL_REQUIRED override —
            # the production default must enforce.
            response = self.client.post(
                reverse("supabase_session_exchange"),
                data=json.dumps({"access_token": "unconfirmed-jwt"}),
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 403)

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

    @patch("extractor.http_utils.request")
    def test_session_exchange_network_error_returns_503(self, mock_request):
        import json

        mock_request.side_effect = transport_error("network unreachable")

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

    @patch("extractor.http_utils.request")
    def test_session_exchange_provider_outage_returns_503(self, mock_request):
        """Supabase 429/5xx during token validation must not masquerade as a 401 bad token."""
        import json

        mock_request.side_effect = status_error(503, body='{"message":"upstream unavailable"}')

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

    @patch("extractor.http_utils.request")
    def test_session_exchange_bad_token_still_returns_401(self, mock_request):
        """Genuine 4xx rejections still surface as authentication failures."""
        import json

        mock_request.side_effect = status_error(401, body='{"message":"invalid JWT"}')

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


class AuthViewRegressionTests(TestCase):
    def test_supabase_register_error_handling(self):
        from unittest.mock import patch

        from extractor.tests.http_fixtures import status_error
        from extractor.views.view_auth import _register_supabase_user, _SupabaseAuthContext

        ctx = _SupabaseAuthContext(url="https://sub.supabase.co", key="key", app_url="http://app", captcha_token="")
        # Test HTTPError with JSON error body
        with patch(
            "extractor.http_utils.request",
            side_effect=status_error(400, body='{"msg": "User already registered"}'),
        ):
            success, msg = _register_supabase_user("test@example.com", "pass", ctx)
            self.assertFalse(success)
            # GoTrue detail ("User already registered") must NOT surface:
            # it enables account enumeration. Neutral copy is shown instead.
            self.assertNotIn("User already registered", msg)
            self.assertIn("check your details", msg)

        # Test HTTPError 5xx: IdP outage must not masquerade as a credential error
        # or leak the raw upstream body (matches session-exchange 503 contract).
        with patch(
            "extractor.http_utils.request",
            side_effect=status_error(503, body='{"message":"upstream down"}'),
        ):
            success, msg = _register_supabase_user("test@example.com", "pass", ctx)
            self.assertFalse(success)
            self.assertIn("temporarily unavailable", msg)
            self.assertNotIn("upstream down", msg)

        # Test generic Exception (Finding 11: network error sanitized to prevent leaking internals)
        with patch("extractor.http_utils.request", side_effect=ConnectionResetError("Connection lost")):
            success, msg = _register_supabase_user("test@example.com", "pass", ctx)
            self.assertFalse(success)
            self.assertIn("A network error occurred", msg)

    def test_supabase_recovery_error_handling(self):
        from unittest.mock import patch

        from extractor.tests.http_fixtures import status_error
        from extractor.views.view_auth import _send_supabase_recovery, _SupabaseAuthContext

        ctx = _SupabaseAuthContext(url="https://sub.supabase.co", key="key", app_url="http://app", captcha_token="")
        # Test HTTPError with JSON error body
        with patch(
            "extractor.http_utils.request",
            side_effect=status_error(429, body='{"error_description": "Rate limit exceeded"}'),
        ):
            success, msg = _send_supabase_recovery("test@example.com", ctx)
            self.assertFalse(success)
            self.assertIn("temporarily unavailable", msg)
            self.assertNotIn("Rate limit exceeded", msg)

        # Test generic Exception (Finding 11: network error sanitized to prevent leaking internals)
        with patch("extractor.http_utils.request", side_effect=TimeoutError("Request timed out")):
            success, msg = _send_supabase_recovery("test@example.com", ctx)
            self.assertFalse(success)
            self.assertIn("A network error occurred", msg)

    def test_multilabel_and_idna_email_validation(self):
        from extractor.views.view_auth import _validate_registration_inputs

        valid_emails = [
            "user@mail.example.com",
            "user@example.xn--p1ai",
            "first.last+tag@sub.domain.org",
        ]
        for email in valid_emails:
            err = _validate_registration_inputs(
                email=email,
                password="SecurePassword123!",
                confirm_password="SecurePassword123!",
                supabase_url="https://test.supabase.co",
                supabase_key="secret-key",
            )
            self.assertIsNone(err, f"Expected {email} to pass registration validation")

        invalid_emails = [
            "user@",
            "@example.com",
            "user@.com",
            "invalid email@example.com",
        ]
        for email in invalid_emails:
            err = _validate_registration_inputs(
                email=email,
                password="SecurePassword123!",
                confirm_password="SecurePassword123!",
                supabase_url="https://test.supabase.co",
                supabase_key="secret-key",
            )
            self.assertEqual(err, "Invalid email format.")

    def test_reset_password_confirm_cache_headers(self):
        """Verify reset_password_confirm view has no-cache headers."""
        response = self.client.get(reverse("reset_password_confirm"))
        self.assertEqual(response.status_code, 200)
        cache_control = response.get("Cache-Control", "")
        self.assertIn("no-cache", cache_control)


class SupabaseSessionRefreshTestCase(TestCase):
    """Auth-1 heartbeat revalidation endpoint pins."""

    def setUp(self):
        from django.core.cache import cache

        cache.clear()
        self.user = User.objects.create_user(username="hbuser", email="hb@example.com")
        self.client.force_login(self.user)
        session = self.client.session
        session["supabase_user_id"] = "subject-abc"
        session.save()

    def _post(self, payload):
        import json

        return self.client.post(
            reverse("supabase_session_refresh"),
            data=json.dumps(payload),
            content_type="application/json",
        )

    def test_unauthenticated_rejected(self):
        self.client.logout()
        response = self._post({"access_token": "x"})
        self.assertEqual(response.status_code, 401)

    def test_session_without_subject_rejected(self):
        session = self.client.session
        session.pop("supabase_user_id", None)
        session.save()
        response = self._post({"access_token": "x"})
        self.assertEqual(response.status_code, 403)

    def test_fresh_stamp_shortcircuits_without_provider_call(self):
        import time as time_mod

        session = self.client.session
        session["supabase_validated_at"] = time_mod.time()
        session.save()
        with patch("extractor.http_utils.request") as mock_request:
            response = self._post({"access_token": "anything"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json().get("revalidated"), False)
        mock_request.assert_not_called()

    def _arm_renewal_session(self, stale_seconds=2000, refresh_token="refresh-1"):  # noqa: S107 -- fake harness credential
        import time as time_mod

        session = self.client.session
        session["supabase_validated_at"] = time_mod.time() - stale_seconds
        if refresh_token is not None:
            session[SUPABASE_REFRESH_TOKEN_SESSION_KEY] = refresh_token
        session.save()

    def test_valid_renewal_restamps_and_rotates_the_refresh_token(self):
        import time as time_mod

        self._arm_renewal_session()
        with patch("extractor.http_utils.request") as mock_request:
            mock_request.return_value = json_response(
                {"user": {"id": "subject-abc", "email": "hb@example.com"}, "refresh_token": "refresh-2"}
            )
            with self.settings(SUPABASE_URL="https://project.supabase.co", SUPABASE_PUBLIC_KEY="k"):
                response = self._post({})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json().get("revalidated"), True)
        stamped = self.client.session.get("supabase_validated_at")
        self.assertIsNotNone(stamped)
        self.assertLess(abs(time_mod.time() - stamped), 30)
        # Rotation is the chain's integrity mechanism — the successor must
        # replace the presented credential or the next beat replays a dead token.
        self.assertEqual(self.client.session.get(SUPABASE_REFRESH_TOKEN_SESSION_KEY), "refresh-2")
        # Renewal is server-driven: the grant, not any browser artifact, is
        # what reaches the provider.
        posted = mock_request.call_args.kwargs.get("json_body") or {}
        self.assertEqual(posted.get("refresh_token"), "refresh-1")

    def test_mismatched_subject_rejected_and_not_restamped(self):
        import time as time_mod

        self._arm_renewal_session()
        stale = time_mod.time() - 2000
        session = self.client.session
        session["supabase_validated_at"] = stale
        session.save()
        with patch("extractor.http_utils.request") as mock_request:
            # The grant succeeds — but belongs to a DIFFERENT subject. Accepting
            # it would let any captured session be kept alive by any user.
            mock_request.return_value = json_response(
                {"user": {"id": "subject-OTHER", "email": "other@example.com"}, "refresh_token": "refresh-2"}
            )
            with self.settings(SUPABASE_URL="https://project.supabase.co", SUPABASE_PUBLIC_KEY="k"):
                response = self._post({})
        self.assertEqual(response.status_code, 401)
        self.assertEqual(self.client.session.get("supabase_validated_at"), stale)

    def test_session_without_renewal_credential_rejected(self):
        # Legacy sessions predate the capture — they cannot renew and die at
        # the TTL exactly as pre-feature sessions did. The 403 is terminal,
        # never a retryable outage shape.
        self._arm_renewal_session(refresh_token=None)
        with patch("extractor.http_utils.request") as mock_request:
            response = self._post({})
        self.assertEqual(response.status_code, 403)
        mock_request.assert_not_called()

    def test_provider_rejection_does_not_restamp(self):

        import httpx

        self._arm_renewal_session()
        stale = self.client.session.get("supabase_validated_at")
        with patch("extractor.http_utils.request") as mock_request:
            req = httpx.Request("POST", "https://project.supabase.co/auth/v1/token?grant_type=refresh_token")
            resp = httpx.Response(401, request=req)
            mock_request.side_effect = httpx.HTTPStatusError("rejected", request=req, response=resp)
            with self.settings(SUPABASE_URL="https://project.supabase.co", SUPABASE_PUBLIC_KEY="k"):
                response = self._post({})
        self.assertEqual(response.status_code, 401)
        self.assertEqual(self.client.session.get("supabase_validated_at"), stale)


class PostLoginRedirectSanitizationTests(TestCase):
    """Round-17 F-AUT-4: a POST-only mutation endpoint must never be the
    post-login landing — the browser GETs it and Django answers 405 with the
    user's work lost behind a meaningless error."""

    def test_document_mutation_next_remaps_to_detail_page(self):
        from extractor.views.view_auth import sanitize_post_login_redirect

        for suffix in ("save", "delete", "retry", "cancel"):
            uuid = "12345678-1234-1234-1234-123456789012"
            result = sanitize_post_login_redirect(f"/document/{uuid}/{suffix}/")
            self.assertEqual(result, f"/document/{uuid}/", f"{suffix} should remap to detail")

    def test_endpoint_only_mutation_next_drops_to_default(self):
        from extractor.views.view_auth import sanitize_post_login_redirect

        for path in ("/save-settings/", "/bulk-action/", "/purge-all/"):
            self.assertEqual(sanitize_post_login_redirect(path), "", f"{path} should drop")

    def test_deployment_console_is_a_legitimate_get_destination(self):
        # DeploymentControllerView renders its console on GET — stripping the
        # destination would lose where the staff user was headed (review
        # thread correction on PR #627).
        from extractor.views.view_auth import sanitize_post_login_redirect

        self.assertEqual(sanitize_post_login_redirect("/deployment-controller/"), "/deployment-controller/")

    def test_legitimate_get_next_passes_through(self):
        from extractor.views.view_auth import sanitize_post_login_redirect

        self.assertEqual(sanitize_post_login_redirect("/dashboard/"), "/dashboard/")
        uuid = "12345678-1234-1234-1234-123456789012"
        self.assertEqual(sanitize_post_login_redirect(f"/document/{uuid}/"), f"/document/{uuid}/")

    def test_empty_next_untouched(self):
        from extractor.views.view_auth import sanitize_post_login_redirect

        self.assertEqual(sanitize_post_login_redirect(""), "")
