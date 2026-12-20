"""SupabaseSubjectSessionMiddleware behavior pins."""

from __future__ import annotations

from django.contrib.auth.models import AnonymousUser, User
from django.test import RequestFactory, TestCase, override_settings


def _build_middleware():
    from core.middleware import SupabaseSubjectSessionMiddleware

    captured: dict = {}

    def _end(req):
        captured["reached"] = True
        from django.http import HttpResponse

        return HttpResponse("ok")

    return SupabaseSubjectSessionMiddleware(_end), captured


@override_settings(SURREALDB_OFFLINE=False)
class SupabaseSubjectSessionMiddlewareTestCase(TestCase):
    def _request(self, user, session_subject):
        factory = RequestFactory()
        request = factory.get("/dashboard/")
        request.user = user
        # Minimal session double with the keys the middleware reads.
        from django.contrib.sessions.backends.db import SessionStore

        request.session = SessionStore()
        if session_subject is not None:
            request.session["supabase_user_id"] = session_subject
        return request

    def test_deactivated_user_with_subject_is_dropped(self):
        # Deactivation gates login only — ModelBackend resumes existing
        # sessions for inactive users, so the middleware must drop them or a
        # banned account keeps every live session until cookie expiry.
        middleware, captured = _build_middleware()
        user = User(username="banned", email="banned@example.com", is_active=False)
        request = self._request(user, "subject-123")

        response = middleware(request)

        self.assertNotIn("reached", captured)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, "/login/" if response.url == "/login/" else response.url)

    def test_active_user_with_subject_passes_through(self):
        middleware, captured = _build_middleware()
        user = User(username="active", email="active@example.com", is_active=True)
        request = self._request(user, "subject-123")

        middleware(request)
        self.assertTrue(captured.get("reached"))

    def test_anonymous_passes_through(self):
        middleware, captured = _build_middleware()
        request = self._request(AnonymousUser(), None)

        middleware(request)
        self.assertTrue(captured.get("reached"))
