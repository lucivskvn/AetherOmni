"""SupabaseSubjectSessionMiddleware behavior pins.

The resolution-path regression uses the real Django test client so the
session passes through AuthenticationMiddleware + ModelBackend resolution
exactly as production does — directly assigning request.user would bypass
the backend inactive-user gate this suite exists to pin.
"""

from __future__ import annotations

from unittest.mock import patch

from django.contrib.auth import SESSION_KEY
from django.contrib.auth.models import User
from django.test import TestCase, override_settings

from core.session_keys import SUPABASE_REFRESH_TOKEN_SESSION_KEY
from extractor.tests.http_fixtures import json_response


@override_settings(SURREALDB_OFFLINE=False)
class InertSessionFlushTestCase(TestCase):
    def _login_then_deactivate(self, deactivate: bool) -> None:
        import time as time_mod

        self.user = User.objects.create_user(username="member", email="member@example.com")
        self.client.force_login(self.user)
        session = self.client.session
        session["supabase_user_id"] = "subject-123"
        # Post-Auth-1 sessions carry the revalidation stamp; without one the
        # middleware correctly treats the session as stale (see the staleness
        # suite below), which is orthogonal to what these pins cover.
        session["supabase_validated_at"] = time_mod.time()
        session.save()
        if deactivate:
            self.user.is_active = False
            self.user.save()

    def test_deactivated_user_session_is_flushed(self):
        # Deactivation gates both login and per-request resolution, but the
        # inert session row (with its Supabase subject) survives and would
        # silently resurrect on reactivation. The middleware must flush it so
        # pre-ban session copies — including exfiltrated ones — stay dead.
        self._login_then_deactivate(deactivate=True)

        response = self.client.get("/login/")

        self.assertEqual(response.status_code, 200)
        session = self.client.session
        self.assertNotIn(SESSION_KEY, session)
        self.assertNotIn("supabase_user_id", session)

    def test_active_user_session_survives(self):
        self._login_then_deactivate(deactivate=False)

        response = self.client.get("/login/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.client.session.get("supabase_user_id"), "subject-123")

    def test_deleted_user_session_is_flushed(self):
        # User deletion lands in the same no-longer-resolves shape; the flush
        # is hygiene for both.
        self._login_then_deactivate(deactivate=False)
        self.user.delete()

        response = self.client.get("/login/")

        self.assertEqual(response.status_code, 200)
        self.assertNotIn(SESSION_KEY, self.client.session)


@override_settings(SURREALDB_OFFLINE=False)
class RevalidationStalenessTestCase(TestCase):
    """Auth-1: sessions whose GoTrue revalidation outlives the TTL are flushed."""

    def _establish(self, validated_at) -> None:
        self.user = User.objects.create_user(username="member2", email="member2@example.com")
        self.client.force_login(self.user)
        session = self.client.session
        session["supabase_user_id"] = "subject-xyz"
        if validated_at is not None:
            session["supabase_validated_at"] = validated_at
        session.save()

    def test_fresh_revalidation_survives(self):
        import time as time_mod

        self._establish(time_mod.time())
        response = self.client.get("/login/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.client.session.get("supabase_user_id"), "subject-xyz")

    def test_stale_revalidation_is_flushed(self):
        import time as time_mod

        # Default TTL 5400s — a stamp three hours old must die.
        self._establish(time_mod.time() - 10800)
        response = self.client.get("/login/")
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(SESSION_KEY, self.client.session)
        self.assertNotIn("supabase_user_id", self.client.session)

    def test_missing_stamp_is_flushed(self):
        # Pre-feature sessions carry no stamp: treat as stale — revocation
        # enforcement must not have a grandfathered hole.
        self._establish(None)
        response = self.client.get("/login/")
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("supabase_user_id", self.client.session)

    def test_refresh_endpoint_exempt_from_flush(self):
        # The revival path must stay reachable for stale sessions: a valid
        # fresh token presented there is itself proof of non-revocation.
        import json
        import time as time_mod

        self._establish(time_mod.time() - 10800)
        # Rate limiting is orthogonal to this pin — with SURREALDB_OFFLINE
        # overridden off, the distributed backend is indeterminate inside the
        # test harness and the endpoint correctly fails closed (429).
        session = self.client.session
        session[SUPABASE_REFRESH_TOKEN_SESSION_KEY] = "refresh-xyz"
        session.save()
        with (
            patch("extractor.http_utils.request") as mock_request,
            patch("extractor.views.view_common.consume_distributed_rate_limit_slot", return_value=True),
        ):
            mock_request.return_value = json_response(
                {"user": {"id": "subject-xyz", "email": "m2@example.com"}, "refresh_token": "refresh-rotated"}
            )
            with self.settings(SUPABASE_URL="https://project.supabase.co", SUPABASE_PUBLIC_KEY="k"):
                response = self.client.post(
                    "/api/auth/supabase-session-refresh/",
                    data=json.dumps({"access_token": "live"}),
                    content_type="application/json",
                )
        # The middleware did not flush: the endpoint revalidated and restamped.
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.client.session.get("supabase_user_id"), "subject-xyz")

    def test_api_path_returns_401_when_stale(self):
        import time as time_mod

        self._establish(time_mod.time() - 10800)
        # A non-public /api/ path: middleware must answer 401 JSON rather than
        # redirecting an API caller through the login navigation flow.
        response = self.client.get("/api/rag/query/")
        self.assertEqual(response.status_code, 401)


@override_settings(SURREALDB_OFFLINE=False)
class FlushResponseContractTests(TestCase):
    """Round-17 F-AUT-5: the flush lane must answer XHR-flagged fetches with
    machine-readable 401 regardless of path prefix, and navigation GETs must
    preserve the return destination in next exactly as LoginRequiredMixin
    would."""

    def _prime_flushable_session(self, username: str) -> None:
        import time as time_mod

        user = User.objects.create_user(username=username, email=f"{username}@example.com")
        self.client.force_login(user)
        session = self.client.session
        session["supabase_user_id"] = "subject-xyz"
        # An expired revalidation stamp is the deterministic flush trigger:
        # inside the TTL the session is legitimately fresh.
        session["supabase_validated_at"] = time_mod.time() - 10 * 60 * 60
        session.save()

    def test_xhr_flagged_mutation_path_receives_json_401(self):
        self._prime_flushable_session("flush-xhr2")

        response = self.client.post(
            "/document/12345678-1234-1234-1234-123456789012/retry/",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            HTTP_ACCEPT="application/json",
        )

        self.assertEqual(response.status_code, 401)
        self.assertIn("application/json", response["Content-Type"])
        self.assertIn("session expired", response.json().get("error", "").lower())

    def test_accept_json_alone_flags_xhr_contract(self):
        # The document-action lanes send both markers, but either is
        # independently conclusive — a client that asked for JSON must never
        # receive a redirect into HTML.
        self._prime_flushable_session("flush-accept")

        response = self.client.get(
            "/document/12345678-1234-1234-1234-123456789012/",
            HTTP_ACCEPT="application/json",
        )

        self.assertEqual(response.status_code, 401)

    def test_navigation_flush_preserves_next_destination(self):
        self._prime_flushable_session("flush-nav")

        response = self.client.get("/dashboard/")

        self.assertEqual(response.status_code, 302)
        location = response["Location"]
        self.assertIn("next=", location)
        self.assertIn("dashboard", location)
