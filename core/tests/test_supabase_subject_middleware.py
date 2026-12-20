"""SupabaseSubjectSessionMiddleware behavior pins.

The resolution-path regression uses the real Django test client so the
session passes through AuthenticationMiddleware + ModelBackend resolution
exactly as production does — directly assigning request.user would bypass
the backend inactive-user gate this suite exists to pin.
"""

from __future__ import annotations

from django.contrib.auth import SESSION_KEY
from django.contrib.auth.models import User
from django.test import TestCase, override_settings


@override_settings(SURREALDB_OFFLINE=False)
class InertSessionFlushTestCase(TestCase):
    def _login_then_deactivate(self, deactivate: bool) -> None:
        self.user = User.objects.create_user(username="member", email="member@example.com")
        self.client.force_login(self.user)
        session = self.client.session
        session["supabase_user_id"] = "subject-123"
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
