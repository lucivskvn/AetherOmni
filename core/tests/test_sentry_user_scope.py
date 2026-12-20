"""Pins for T8-OBS1 Sentry user-scope enrichment."""

from __future__ import annotations

from unittest.mock import patch

from django.test import RequestFactory, TestCase

from core.middleware import SentryUserScopeMiddleware
from core.sentry_scope import enrich_sentry_user_scope


class EnrichSentryUserScopeTests(TestCase):
    def test_attaches_opaque_uuid_only(self):
        with (
            self.settings(SENTRY_DSN="https://examplePublicKey@o0.ingest.sentry.io/0"),
            patch("sentry_sdk.get_current_scope") as mock_scope,
        ):
            enrich_sentry_user_scope("subject-uuid-1234")
        mock_scope.return_value.set_user.assert_called_once_with({"id": "subject-uuid-1234"})
        payload = mock_scope.return_value.set_user.call_args[0][0]
        self.assertNotIn("email", payload)
        self.assertNotIn("username", payload)
        self.assertNotIn("ip_address", payload)

    def test_noop_without_dsn(self):
        with self.settings(SENTRY_DSN=None), patch("sentry_sdk.get_current_scope") as mock_scope:
            enrich_sentry_user_scope("subject-uuid-1234")
        mock_scope.assert_not_called()

    def test_noop_on_empty_actor(self):
        with (
            self.settings(SENTRY_DSN="https://examplePublicKey@o0.ingest.sentry.io/0"),
            patch("sentry_sdk.get_current_scope") as mock_scope,
        ):
            enrich_sentry_user_scope("")
            enrich_sentry_user_scope(None)
        mock_scope.assert_not_called()


class SentryUserScopeMiddlewareTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def _run_middleware(self, request):
        mw = SentryUserScopeMiddleware(lambda req: req)
        return mw(request)

    def test_authenticated_request_enriches_scope(self):
        # The middleware's function-level import resolves on the source module
        # at call time, so patching core.sentry_scope intercepts it reliably.
        from django.contrib.auth.models import User

        request = self.factory.get("/")
        request.session = {"supabase_user_id": "tenant-uuid-9"}
        request.user = User(pk=7)
        # Production mode: the durable Supabase subject is the actor identity.
        with (
            patch("extractor.views.view_authz.is_offline", return_value=False),
            patch("core.sentry_scope.enrich_sentry_user_scope") as mock_enrich,
        ):
            self._run_middleware(request)
        mock_enrich.assert_called_once_with("tenant-uuid-9")

    def test_anonymous_request_skips_enrichment(self):
        from django.contrib.auth.models import AnonymousUser

        request = self.factory.get("/")
        request.session = {}
        request.user = AnonymousUser()
        with patch("core.sentry_scope.enrich_sentry_user_scope") as mock_enrich:
            self._run_middleware(request)
        mock_enrich.assert_not_called()
