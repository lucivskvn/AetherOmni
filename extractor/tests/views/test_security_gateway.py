"""Security gateway and Supabase auth tests split from test_views.py."""

from __future__ import annotations

import uuid
from unittest.mock import MagicMock, patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from extractor.models import SourceDocument


class SecurityGatewayAndAuthTestCase(TestCase):
    """Verifies standard login redirection gating, session validation, and IDP integration."""

    def setUp(self):
        self.password = uuid.uuid4().hex
        self.user_email = "scholar.test@example.com"
        self.username = "scholar.test"

        # Create standard test user
        self.user = User.objects.create_user(username=self.username, email=self.user_email, password=self.password)

        # Create a document for view endpoints testing
        self.doc = SourceDocument.objects.create(
            original_filename="security_gate.pdf",
            file_hash="security-hash-123",
            title="Secure Booklet",
            status="COMPLETED",
            is_public=True,
        )

    def test_anonymous_user_gated_and_redirected(self):
        """Verify anonymous requests to all operative views redirect to /login/."""
        gated_urls = [
            reverse("dashboard"),
            reverse("upload_document"),
            reverse("document_detail", args=[self.doc.uuid]),
            reverse("save_document", args=[self.doc.uuid]),
            reverse("delete_document", args=[self.doc.uuid]),
            reverse("purge_all_documents"),
            reverse("rag_search"),
            reverse("export_zip"),
            reverse("save_settings"),
            reverse("document_status_api"),
            reverse("retry_document", args=[self.doc.uuid]),
        ]

        for url in gated_urls:
            response = self.client.get(url)
            self.assertEqual(response.status_code, 302, f"URL {url} did not redirect!")
            self.assertTrue(response.url.startswith("/login"), f"URL {url} did not redirect to login gate!")

    def test_authenticated_user_access_allowed(self):
        """Verify that authenticated users can access the dashboard and views without redirect."""
        self.client.force_login(self.user)

        response = self.client.get(reverse("dashboard"))
        self.assertEqual(response.status_code, 200)

    def test_force_password_change_for_admin_password(self):
        """Verify that a user logged in with the default password 'admin' is forced to change it."""
        # Create a user with password 'admin'
        _default_user = User.objects.create_user(username="defaultadmin", password="admin")
        self.client.force_login(_default_user)

        # Try to access the dashboard
        response = self.client.get(reverse("dashboard"))
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.url.startswith(reverse("password_change")))

        # Accessing password change view is allowed (returns 200)
        response = self.client.get(reverse("password_change"))
        self.assertEqual(response.status_code, 200)

    @patch("urllib.request.urlopen")
    def test_supabase_idp_auth_success(self, mock_urlopen):
        """Verify successful Supabase Auth response establishment and sync session backend."""
        import json

        from extractor.auth import SupabaseAuthBackend

        # Mock GoTrue login response JSON
        mock_response_data = {
            "user": {"id": "supabase-uuid-456", "email": "supabase.test@example.com"},
            "access_token": "mock-jwt-token-123",
        }

        mock_resp = MagicMock()
        mock_resp.read.return_value = json.dumps(mock_response_data).encode("utf-8")
        mock_resp.__enter__.return_value = mock_resp
        mock_urlopen.return_value = mock_resp

        # Execute Supabase auth flow with mock credentials
        backend = SupabaseAuthBackend()
        request = MagicMock()
        request.POST = {"cf-turnstile-response": "valid-captcha-token"}
        with self.settings(SUPABASE_URL="https://project.supabase.co", SUPABASE_PUBLIC_KEY="mock-public-key"):
            user = backend.authenticate(request, username="supabase.test@example.com", password="somepassword")

        self.assertIsNotNone(user)
        self.assertEqual(user.email, "supabase.test@example.com")
        self.assertEqual(user.username, "supabase.test")
        request_body = json.loads(mock_urlopen.call_args.args[0].data.decode("utf-8"))
        self.assertNotIn("captcha_token", request_body)
        self.assertEqual(request_body["gotrue_meta_security"], {"captcha_token": "valid-captcha-token"})

    @patch("urllib.request.urlopen")
    def test_supabase_idp_auth_rejected_credential(self, mock_urlopen):
        """Verify rejected GoTrue credentials never fall back to local Django authentication."""
        import urllib.error

        from extractor.auth import SupabaseAuthBackend

        # Mock HTTPError 400 Bad Request
        mock_err = urllib.error.HTTPError(
            url="https://project.supabase.co/auth/v1/token", code=400, msg="Bad Request", hdrs={}, fp=MagicMock()
        )
        mock_err.read = MagicMock(return_value=b'{"error": "invalid_credentials"}')
        mock_urlopen.side_effect = mock_err

        backend = SupabaseAuthBackend()
        with self.settings(SUPABASE_URL="https://project.supabase.co", SUPABASE_PUBLIC_KEY="mock-public-key"):
            authenticated = backend.authenticate(None, username=self.user_email, password=self.password)

        self.assertIsNone(authenticated)

    @patch("urllib.request.urlopen")
    def test_turnstile_protected_supabase_rejection_does_not_fallback_locally(self, mock_urlopen):
        """A rejected protected GoTrue request must not bypass CAPTCHA via local auth."""
        import urllib.error

        from extractor.auth import SupabaseAuthBackend

        mock_err = urllib.error.HTTPError(
            url="https://project.supabase.co/auth/v1/token", code=400, msg="Bad Request", hdrs={}, fp=MagicMock()
        )
        mock_err.read = MagicMock(return_value=b'{"error": "captcha_failed"}')
        mock_urlopen.side_effect = mock_err
        request = MagicMock()
        request.POST = {"cf-turnstile-response": "invalid-captcha-token"}

        with self.settings(
            SUPABASE_URL="https://project.supabase.co",
            SUPABASE_PUBLIC_KEY="mock-public-key",
            CF_TURNSTILE_SITE_KEY="test-site-key",
        ):
            user = SupabaseAuthBackend().authenticate(request, username=self.user_email, password=self.password)

        self.assertIsNone(user)

    @patch("urllib.request.urlopen")
    def test_supabase_email_prefix_collision(self, mock_urlopen):
        """Verify that when registering two users with the same email prefix but different domains, no IntegrityError occurs."""
        import json

        from extractor.auth import SupabaseAuthBackend

        # User 1 is already in DB (username='scholar.test', email='scholar.test@example.com')
        # Let's try to authenticate 'scholar.test@different-domain.com'
        mock_response_data = {
            "user": {"id": "supabase-uuid-999", "email": "scholar.test@different-domain.com"},
            "access_token": "mock-jwt-token-999",
        }
        mock_resp = MagicMock()
        mock_resp.read.return_value = json.dumps(mock_response_data).encode("utf-8")
        mock_resp.__enter__.return_value = mock_resp
        mock_urlopen.return_value = mock_resp

        backend = SupabaseAuthBackend()
        with self.settings(
            SUPABASE_URL="https://project.supabase.co",
            SUPABASE_PUBLIC_KEY="mock-public-key",
            CF_TURNSTILE_SITE_KEY="",
        ):
            user2 = backend.authenticate(None, username="scholar.test@different-domain.com", password="somepassword")

        self.assertIsNotNone(user2)
        self.assertEqual(user2.email, "scholar.test@different-domain.com")
        # Username should have the unique hash appended
        self.assertNotEqual(user2.username, "scholar.test")
        self.assertTrue(user2.username.startswith("scholar.test_"))

    @patch("urllib.request.urlopen")
    def test_supabase_email_prefix_collision_multiple(self, mock_urlopen):
        """Verify that multiple colliding email prefixes/usernames are handled sequentially via the loop."""
        import hashlib
        import json

        from django.contrib.auth.models import User

        from extractor.auth import SupabaseAuthBackend

        # pre-create user with conflicting hash suffix
        email_hash = hashlib.sha256(b"scholar.test@different-domain.com").hexdigest()[:8]
        User.objects.create_user(username=f"scholar.test_{email_hash}", email="st_hash@other.com")

        mock_response_data = {
            "user": {"id": "supabase-uuid-collision-multi", "email": "scholar.test@different-domain.com"},
            "access_token": "mock-jwt-token-collision-multi",
        }
        mock_resp = MagicMock()
        mock_resp.read.return_value = json.dumps(mock_response_data).encode("utf-8")
        mock_resp.__enter__.return_value = mock_resp
        mock_urlopen.return_value = mock_resp

        backend = SupabaseAuthBackend()
        with self.settings(
            SUPABASE_URL="https://project.supabase.co",
            SUPABASE_PUBLIC_KEY="mock-public-key",
            CF_TURNSTILE_SITE_KEY="",
        ):
            user = backend.authenticate(None, username="scholar.test@different-domain.com", password="somepassword")

        self.assertIsNotNone(user)
        self.assertEqual(user.email, "scholar.test@different-domain.com")
        # Since scholar.test_{hash} was taken by st_hash@other.com, it should loop to attempt=1 suffix: scholar.test_1
        self.assertEqual(user.username, "scholar.test_1")

    def test_standard_user_isolation_on_document_views(self):
        """Verify that standard (non-staff) users are denied access to other users' documents or system documents they didn't upload."""
        # Create another user and their document
        other_user = User.objects.create_user(username="otheruser", password="password123")
        other_doc = SourceDocument.objects.create(
            original_filename="other.pdf",
            file_hash="other-hash",
            title="Other User's Doc",
            status="COMPLETED",
            uploaded_by=other_user,
        )

        # Document uploaded by self
        my_doc = SourceDocument.objects.create(
            original_filename="mine.pdf",
            file_hash="my-hash",
            title="My Doc",
            status="COMPLETED",
            uploaded_by=self.user,
        )

        # Log in as self.user (standard user)
        self.client.force_login(self.user)

        # 1. Detail View Checks
        # - Accessing system-wide doc (uploaded_by=None) -> Allowed (200)
        response = self.client.get(reverse("document_detail", args=[self.doc.uuid]))
        self.assertEqual(response.status_code, 200)

        # - Accessing own doc -> Allowed (200)
        response = self.client.get(reverse("document_detail", args=[my_doc.uuid]))
        self.assertEqual(response.status_code, 200)

        # - Accessing other user's doc -> Redirected / Forbidden (302 redirect to dashboard)
        response = self.client.get(reverse("document_detail", args=[other_doc.uuid]))
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.url.endswith(reverse("dashboard")))

        # 2. Save View Checks
        # - Modifying system-wide doc -> Redirected / Forbidden (302)
        response = self.client.post(reverse("save_document", args=[self.doc.uuid]), {"refined_markdown": "edited"})
        self.assertEqual(response.status_code, 302)

        # - Modifying own doc -> Allowed (302 to detail page)
        with (
            patch("django.db.transaction.on_commit", lambda f: f()),
            patch("extractor.tasks.cloud_tasks.enqueue"),
        ):
            response = self.client.post(reverse("save_document", args=[my_doc.uuid]), {"refined_markdown": "edited"})
            self.assertEqual(response.status_code, 302)
            my_doc.refresh_from_db()
            self.assertEqual(my_doc.refined_markdown, "edited")

        # - Modifying other user's doc -> Redirected / Forbidden (302 to dashboard)
        response = self.client.post(reverse("save_document", args=[other_doc.uuid]), {"refined_markdown": "edited"})
        self.assertEqual(response.status_code, 302)

        # 3. Retry View Checks
        # - Retrying system-wide doc -> Redirected / Forbidden (302)
        response = self.client.post(reverse("retry_document", args=[self.doc.uuid]))
        self.assertEqual(response.status_code, 302)

        # - Retrying own doc -> Allowed (302 redirect to dashboard or JSON)
        with patch("extractor.tasks.cloud_tasks.enqueue"):
            response = self.client.post(reverse("retry_document", args=[my_doc.uuid]))
            self.assertEqual(response.status_code, 302)

        # - Retrying other user's doc -> Redirected / Forbidden (302)
        response = self.client.post(reverse("retry_document", args=[other_doc.uuid]))
        self.assertEqual(response.status_code, 302)

        # 4. Delete View Checks
        # - Deleting system-wide doc -> Redirected / Forbidden (302)
        response = self.client.post(reverse("delete_document", args=[self.doc.uuid]))
        self.assertEqual(response.status_code, 302)

        # - Deleting other user's doc -> Redirected / Forbidden (302)
        response = self.client.post(reverse("delete_document", args=[other_doc.uuid]))
        self.assertEqual(response.status_code, 302)

        # - Deleting own doc -> Allowed (302 redirect)
        response = self.client.post(reverse("delete_document", args=[my_doc.uuid]))
        self.assertEqual(response.status_code, 302)

    def test_document_cancel_view(self):
        self.client.force_login(self.user)
        doc_in_flight = SourceDocument.objects.create(
            original_filename="in_flight.pdf",
            file_hash="mock-hash-inflight",
            title="In Flight Doc",
            status="EXTRACTING",
            uploaded_by=self.user,
        )

        # Test AJAX cancellation
        response = self.client.post(
            reverse("cancel_document", args=[doc_in_flight.uuid]),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "success")

        doc_in_flight.refresh_from_db()
        self.assertEqual(doc_in_flight.status, "FAILED")
        self.assertIn("stopped by user", doc_in_flight.error_message)

    @patch("extractor.tasks.cloud_tasks.cancel_document_task")
    def test_document_cancel_view_reports_terminal_race(self, mock_cancel):
        """A cancel losing the race to COMPLETED must not claim 'stopped'."""
        self.client.force_login(self.user)
        doc_in_flight = SourceDocument.objects.create(
            original_filename="raced.pdf",
            file_hash="mock-hash-raced",
            title="Raced Doc",
            status="EXTRACTING",
            uploaded_by=self.user,
        )
        mock_cancel.return_value = {"status": "COMPLETED", "doc_uuid": str(doc_in_flight.uuid)}

        response = self.client.post(
            reverse("cancel_document", args=[doc_in_flight.uuid]),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["status"], "noop")
        self.assertEqual(data["document_status"], "COMPLETED")

    def test_document_cancel_view_permission_denied(self):
        other_user = User.objects.create_user(
            username="another_user", email="another_user@example.com", password="password123"
        )
        other_doc = SourceDocument.objects.create(
            original_filename="other_inflight.pdf",
            file_hash="mock-hash-other-inflight",
            title="Other In Flight Doc",
            status="PENDING",
            uploaded_by=other_user,
        )

        std_user = User.objects.create_user(
            username="regular_user", email="regular_user@example.com", password="password123"
        )
        self.client.force_login(std_user)

        response = self.client.post(
            reverse("cancel_document", args=[other_doc.uuid]),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(response.status_code, 403)

    def test_clone_deduplicated_doc_legal_metadata_preservation(self):
        """Verify _clone_deduplicated_doc preserves publisher, publication_year, license_type, doi."""
        from extractor.views.view_upload import _clone_deduplicated_doc

        user = User.objects.create_user(username="dedup_tester", password="Password123!")
        existing_doc = SourceDocument.objects.create(
            original_filename="legal_paper.pdf",
            file_hash="unique-legal-hash-12345",
            title="Scholarly Legal Corpus",
            author="Dr. Legal Scholar",
            publisher="Oxford Academic Press",
            publication_year="2026",
            license_type="CC-BY-4.0",
            doi="10.1093/oxford/2026.01",
            status="COMPLETED",
            uploaded_by=user,
        )

        request = MagicMock()
        request.user = user
        request.META = {"REMOTE_ADDR": "127.0.0.1"}

        with (
            patch("extractor.surreal_db.create_document") as mock_create,
            patch("extractor.surreal_db.clone_chunks"),
        ):
            mock_create.return_value = {"id": "doc:new-clone-uuid"}
            _clone_deduplicated_doc(request, existing_doc, "new_upload.pdf", "unique-legal-hash-12345")

            self.assertTrue(mock_create.called)
            created_data = mock_create.call_args[0][0]
            self.assertEqual(created_data["publisher"], "Oxford Academic Press")
            self.assertEqual(created_data["publication_year"], "2026")
            self.assertEqual(created_data["license_type"], "CC-BY-4.0")
            self.assertEqual(created_data["doi"], "10.1093/oxford/2026.01")
