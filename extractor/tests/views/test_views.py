import uuid
from decimal import Decimal
from unittest.mock import ANY, MagicMock, patch

from django.conf import settings
from django.contrib.auth.models import User
from django.contrib.messages import get_messages
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse

from extractor.models import AuditAction, AuditLog, SourceDocument, SystemSettings
from extractor.utils import AuditEvent, log_audit_event
from extractor.views import get_request_actor_id
from extractor.views.view_audit import _parse_surreal_audit_details, _parse_surreal_audit_log


class ViewsTestCase(TestCase):
    """Verifies all Dashboard, Settings, Upload, Detail, Save, Delete, Purge, and Search Views."""

    def setUp(self):
        from core.middleware import DynamicCsrfTrustedOriginsMiddleware

        DynamicCsrfTrustedOriginsMiddleware._db_origins_loaded = False

        self.user = User.objects.create_superuser(
            username="testviewuser", email="testviewuser@example.com", password="password123"
        )
        self.client.force_login(self.user)

        self.settings_obj = SystemSettings.get_or_create_settings()
        self.doc = SourceDocument.objects.create(
            original_filename="sample_test.txt",
            file_hash="mock-hash-abc-views",
            title="Sample Test Doc",
            status="COMPLETED",
            cost_usd=Decimal("0.05"),
            page_count=2,
            raw_markdown="Raw Content",
            refined_markdown="Refined Content",
        )

    def tearDown(self):
        from core.middleware import DynamicCsrfTrustedOriginsMiddleware

        DynamicCsrfTrustedOriginsMiddleware._db_origins_loaded = False

    def test_dashboard_view_get(self):
        response = self.client.get(reverse("dashboard"))
        self.assertEqual(response.status_code, 200)
        self.assertIn("documents", response.context)
        self.assertIn("stats", response.context)
        self.assertContains(response, "Quiz Studio", count=1)

    def test_dashboard_view_multiple_status_filtering(self):
        # Create a pending document in addition to completed self.doc
        pending_doc = SourceDocument.objects.create(
            original_filename="pending_doc.pdf",
            status="PENDING",
            uploaded_by=self.user,
        )
        response = self.client.get(reverse("dashboard") + "?status=COMPLETED&status=PENDING")
        self.assertEqual(response.status_code, 200)
        docs = [d["obj"] for d in response.context["documents"]]
        self.assertIn(self.doc, docs)
        self.assertIn(pending_doc, docs)

    def test_upload_validation_rejects_filename_without_a_title(self):
        from extractor.views.view_upload import _validate_upload_file

        result = _validate_upload_file("---.pdf", 1)

        self.assertEqual(result["status"], "error")
        self.assertIn("meaningful title", result["error"])

    def test_healthz_is_public_and_dependency_free(self):
        self.client.logout()

        response = self.client.get(reverse("healthz"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "ok"})
        self.assertEqual(response["Cache-Control"], "no-store")

    @patch.dict("os.environ", {"RELEASE_VERSION": "1.2.3", "BUILD_SHA": "1234567890abcdef"})
    def test_release_metadata_view_reports_runtime_environment(self):
        response = self.client.get(reverse("release_metadata"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"release_version": "1.2.3", "commit_sha": "1234567"})
        self.assertEqual(response["Cache-Control"], "no-store")

    def test_document_status_api_view_get(self):
        response = self.client.get(reverse("document_status_api"))
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIn("documents", data)
        self.assertIn("stats", data)
        self.assertEqual(len(data["documents"]), 1)
        self.assertEqual(data["documents"][0]["id"], self.doc.id)
        self.assertEqual(data["documents"][0]["status"], "COMPLETED")
        self.assertEqual(data["stats"]["COMPLETED"], 1)
        self.assertEqual(data["stats"]["total_docs_count"], 1)

    def test_save_settings_view_post_success(self):
        response = self.client.post(
            reverse("save_settings"),
            {
                "monthly_budget_usd": "25.50",
                "selected_model": "auto",
                "csrf_trusted_origins": "https://my-good-domain.com, https://my-second-domain.com",
            },
        )
        self.assertEqual(response.status_code, 302)
        settings_refreshed = SystemSettings.get_or_create_settings()
        self.assertEqual(settings_refreshed.monthly_budget_usd, Decimal("25.50"))
        self.assertEqual(
            settings_refreshed.csrf_trusted_origins, "https://my-good-domain.com, https://my-second-domain.com"
        )

    def test_save_settings_view_post_invalid_budget(self):
        response = self.client.post(reverse("save_settings"), {"monthly_budget_usd": "-10.00"})
        self.assertEqual(response.status_code, 302)
        # Verify it didn't change to negative
        settings_refreshed = SystemSettings.get_or_create_settings()
        self.assertGreaterEqual(settings_refreshed.monthly_budget_usd, 0)

    def test_document_detail_view_get_success(self):
        response = self.client.get(reverse("document_detail", args=[self.doc.uuid]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["document"], self.doc)

    def test_document_detail_view_get_not_found(self):
        response = self.client.get(reverse("document_detail", args=["00000000-0000-0000-0000-000000000000"]))
        self.assertEqual(response.status_code, 404)

    def test_document_save_view_post_success(self):
        with (
            patch("django.db.transaction.on_commit", lambda f: f()),
            patch("extractor.tasks.cloud_tasks.enqueue") as mock_enqueue,
        ):
            response = self.client.post(
                reverse("save_document", args=[self.doc.uuid]),
                {
                    "refined_markdown": "### Highly Refined Markdown",
                    "publisher": "Cambridge University Press",
                    "publication_year": "2025",
                    "license_type": "MIT",
                    "doi": "10.1017/cup.2025",
                },
            )
            self.assertEqual(response.status_code, 302)
            self.doc.refresh_from_db()
            self.assertEqual(self.doc.refined_markdown, "### Highly Refined Markdown")
            self.assertEqual(self.doc.publisher, "Cambridge University Press")
            self.assertEqual(self.doc.publication_year, "2025")
            self.assertEqual(self.doc.license_type, "MIT")
            self.assertEqual(self.doc.doi, "10.1017/cup.2025")
            mock_enqueue.assert_called_once_with("reembed_document", {"document_id": self.doc.id})

    def test_document_delete_view_post_success(self):
        doc_to_delete = SourceDocument.objects.create(
            original_filename="delete_me.txt", file_hash="mock-hash-delete", title="Delete Me", status="COMPLETED"
        )
        response = self.client.post(reverse("delete_document", args=[doc_to_delete.uuid]))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(SourceDocument.objects.filter(id=doc_to_delete.pk).count(), 0)

    @patch("extractor.views.view_documents.DocumentDeleteView._purge_physical_file")
    @patch("extractor.surreal_db.count_documents_by_file_path")
    def test_delete_orphan_sweep_removes_blob_when_last_ref_gone(self, mock_count, mock_purge):
        """A concurrent same-path delete can leave the blob with zero referrers
        after our record is gone; the post-delete recount must purge it."""
        from extractor.views.view_documents import DocumentDeleteView

        mock_count.return_value = {"uploads/x.pdf": 0}
        DocumentDeleteView._purge_orphaned_file_if_unreferenced("uploads/x.pdf", "hash-orphan")
        mock_purge.assert_called_once_with("uploads/x.pdf", "hash-orphan", 0)

    @patch("extractor.views.view_documents.DocumentDeleteView._purge_physical_file")
    @patch("extractor.surreal_db.count_documents_by_file_path")
    def test_delete_orphan_sweep_keeps_blob_while_referenced(self, mock_count, mock_purge):
        from extractor.views.view_documents import DocumentDeleteView

        mock_count.return_value = {"uploads/x.pdf": 2}
        DocumentDeleteView._purge_orphaned_file_if_unreferenced("uploads/x.pdf", "hash-kept")
        mock_purge.assert_not_called()

    @patch("extractor.views.view_documents.DocumentDeleteView._purge_physical_file")
    @patch("extractor.surreal_db.count_documents_by_file_path")
    def test_delete_orphan_sweep_swallows_errors(self, mock_count, mock_purge):
        """The record delete already succeeded; sweep failures must not surface."""
        from extractor.views.view_documents import DocumentDeleteView

        mock_count.side_effect = RuntimeError("surreal down")
        DocumentDeleteView._purge_orphaned_file_if_unreferenced("uploads/x.pdf", "hash-x")
        mock_purge.assert_not_called()

    @override_settings(SURREALDB_OFFLINE=True)
    def test_document_purge_all_view_post(self):
        from extractor.models import MonthlySpendLog, UserMemory

        UserMemory.objects.create(user=self.user, memory_text="test memory", embedding=[0.1] * 768)
        MonthlySpendLog.objects.create(year=2026, month=9, accumulated_cost_usd=Decimal("5.00"))
        response = self.client.post(reverse("purge_all_documents"), {"confirm": "RESET"})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(SourceDocument.objects.count(), 0)
        self.assertEqual(UserMemory.objects.count(), 0)
        self.assertEqual(MonthlySpendLog.objects.count(), 0)

    @patch("extractor.views.view_rag.query_semantic_knowledge_rag")
    def test_document_rag_search_view_success(self, mock_rag):
        mock_rag.return_value = {"answer": "This is a mock search answer.", "sources": []}
        response = self.client.get(reverse("rag_search") + "?q=test-query")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIn("answer_html", data)
        self.assertEqual(data["answer"], "This is a mock search answer.")

    def test_document_rag_search_view_empty_query(self):
        response = self.client.get(reverse("rag_search"))
        self.assertEqual(response.status_code, 400)

    def test_export_zip_view_empty(self):
        response = self.client.post(reverse("export_zip"))
        self.assertEqual(response.status_code, 302)

    @patch("extractor.views.view_exports.generate_curated_zip_bundle")
    def test_export_zip_view_success(self, mock_zip):
        from django.core.cache import cache

        cache.clear()
        mock_zip.return_value = b"fake-zip-data"
        response = self.client.post(reverse("export_zip"), {"selected_documents": [self.doc.pk]})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/zip")
        self.assertEqual(response.content, b"fake-zip-data")

    def test_export_sft_jsonl_empty(self):
        response = self.client.post(reverse("export_sft_jsonl"))
        self.assertEqual(response.status_code, 302)

    @patch("extractor.views.view_exports.generate_sft_jsonl_bundle")
    def test_export_sft_jsonl_success(self, mock_jsonl):
        from django.core.cache import cache

        cache.clear()
        mock_jsonl.return_value = b'{"prompt": "Q", "completion": "A"}\n'
        response = self.client.post(reverse("export_sft_jsonl"), {"selected_documents": [str(self.doc.uuid)]})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/x-jsonlines")
        self.assertIn(b'{"prompt": "Q"', response.content)

    @patch("extractor.views.view_exports.generate_sft_dataset_pairs")
    def test_sft_dataset_preview_success(self, mock_pairs):
        mock_pairs.return_value = [
            {"prompt": "Test Question", "completion": "Test Answer", "metadata": {"page_number": 1}}
        ]
        response = self.client.get(reverse("sft_dataset_preview", args=[self.doc.uuid]))
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["status"], "success")
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["pairs"][0]["prompt"], "Test Question")

    @patch("extractor.views.view_exports.generate_sft_dataset_pairs")
    def test_sft_dataset_preview_error(self, mock_pairs):
        mock_pairs.side_effect = ValueError("Document chunk not found")
        response = self.client.get(reverse("sft_dataset_preview", args=[self.doc.uuid]))
        self.assertEqual(response.status_code, 400)
        data = response.json()
        self.assertEqual(data["status"], "error")

    def test_sft_dataset_preview_permission_denied(self):
        other_user = User.objects.create_user(username="other_sft_user", password="Password123!")
        self.client.force_login(other_user)
        response = self.client.get(reverse("sft_dataset_preview", args=[self.doc.uuid]))
        self.assertEqual(response.status_code, 403)
        data = response.json()
        self.assertEqual(data["status"], "error")
        self.assertEqual(data["message"], "Permission denied.")

    def test_sft_dataset_preview_not_found(self):
        import uuid

        random_uuid = uuid.uuid4()
        response = self.client.get(reverse("sft_dataset_preview", args=[random_uuid]))
        self.assertEqual(response.status_code, 404)
        data = response.json()
        self.assertEqual(data["status"], "error")

    def test_upload_view_post_empty(self):
        response = self.client.post(reverse("upload_document"))
        self.assertEqual(response.status_code, 302)

    def test_upload_processing_error_does_not_leak_internal_exception(self):
        from django.core.files.uploadedfile import SimpleUploadedFile

        from extractor.views.view_upload import _process_single_upload_file

        request = RequestFactory().post(reverse("upload_document"))
        request.user = self.user
        uploaded_file = SimpleUploadedFile("sensitive.txt", b"plain text content")
        secret_detail = "surrealdb internal host secret-detail"
        with (
            patch("extractor.views.view_upload.calculate_file_sha256", return_value="upload-error-hash"),
            patch("extractor.views.view_upload._find_existing_doc_by_hash", return_value=None),
            patch("extractor.views.view_upload._create_fresh_uploaded_doc", side_effect=RuntimeError(secret_detail)),
        ):
            result = _process_single_upload_file(request, uploaded_file, set())

        self.assertEqual(result["status"], "error")
        self.assertNotIn(secret_detail, result["error"])
        self.assertIn("could not be processed", result["error"])

    @patch("extractor.views.view_upload.calculate_file_sha256")
    @patch("extractor.tasks.cloud_tasks.enqueue")
    def test_upload_view_post_success(self, mock_enqueue, mock_sha256):
        mock_sha256.return_value = "mock-hash-fresh-upload"
        from django.core.files.uploadedfile import SimpleUploadedFile

        uploaded_file = SimpleUploadedFile("new_file.txt", b"plain text content")
        with patch("django.db.transaction.on_commit", lambda f: f()):
            response = self.client.post(reverse("upload_document"), {"file": uploaded_file})
            self.assertEqual(response.status_code, 302)
            new_doc = SourceDocument.objects.filter(file_hash="mock-hash-fresh-upload").first()
            self.assertIsNotNone(new_doc)
            self.assertEqual(new_doc.status, "PENDING")
            mock_enqueue.assert_called_once_with("process_document", {"document_id": new_doc.id})

    @patch("extractor.views.view_common.enforce_distributed_rate_limit")
    @patch("extractor.views.view_common.is_budget_exceeded", return_value=True)
    def test_upload_view_budget_exceeded_skips_rate_limit(self, mock_budget, mock_rate_limit):
        from django.core.files.uploadedfile import SimpleUploadedFile

        uploaded_file = SimpleUploadedFile("budgeted.txt", b"plain text content")
        response = self.client.post(reverse("upload_document"), {"file": uploaded_file})
        self.assertEqual(response.status_code, 302)
        mock_budget.assert_called_once()
        mock_rate_limit.assert_not_called()

    @patch("extractor.views.view_upload.calculate_file_sha256")
    @patch("extractor.surreal_db.clone_chunks")
    @patch("extractor.tasks.cloud_tasks.enqueue")
    def test_upload_view_post_does_not_clone_an_unowned_duplicate(self, mock_enqueue, mock_clone_chunks, mock_sha256):
        existing_doc = SourceDocument.objects.create(
            original_filename="existing.txt",
            file_hash="mock-hash-duplicate-cache",
            title="Existing Doc",
            status="COMPLETED",
            language="English",
            author="Author X",
            page_count=5,
        )

        mock_sha256.return_value = "mock-hash-duplicate-cache"
        from django.core.files.uploadedfile import SimpleUploadedFile

        uploaded_file = SimpleUploadedFile("duplicate.txt", b"plain text content")

        response = self.client.post(reverse("upload_document"), {"file": uploaded_file})
        self.assertEqual(response.status_code, 302)

        # Verify copy was created
        copies = SourceDocument.objects.filter(file_hash="mock-hash-duplicate-cache").exclude(id=existing_doc.id)
        self.assertEqual(copies.count(), 1)
        copy_doc = copies.first()
        self.assertEqual(copy_doc.status, "PENDING")
        self.assertNotEqual(copy_doc.title, "Existing Doc")

        # A private completed corpus must never be reused by a different tenant.
        mock_clone_chunks.assert_not_called()
        mock_enqueue.assert_called_once_with("process_document", {"document_id": copy_doc.id})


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


class DynamicCsrfMiddlewareTestCase(TestCase):
    """Verifies that DynamicCsrfTrustedOriginsMiddleware correctly whitelists origins in DEBUG mode."""

    def setUp(self):
        from core.middleware import DynamicCsrfTrustedOriginsMiddleware

        DynamicCsrfTrustedOriginsMiddleware._db_origins_loaded = False

    def tearDown(self):
        from core.middleware import DynamicCsrfTrustedOriginsMiddleware

        DynamicCsrfTrustedOriginsMiddleware._db_origins_loaded = False

    def test_dynamic_csrf_middleware_adds_origin(self):
        # Backup the current CSRF_TRUSTED_ORIGINS
        original_origins = list(settings.CSRF_TRUSTED_ORIGINS)
        original_hosts = list(settings.ALLOWED_HOSTS)

        try:
            factory = RequestFactory()
            # Simulate a request from a custom domain
            request = factory.post(
                "/",
                HTTP_HOST="custom-tunnel-domain.example.com",
                HTTP_ORIGIN="https://custom-tunnel-domain.example.com",
            )

            # Ensure DEBUG is True and ALLOWED_HOSTS permits test domain
            with self.settings(
                DEBUG=True, ALLOWED_HOSTS=["custom-tunnel-domain.example.com", "localhost", "127.0.0.1"]
            ):
                # Call middleware
                from core.middleware import DynamicCsrfTrustedOriginsMiddleware

                middleware = DynamicCsrfTrustedOriginsMiddleware(lambda req: None)
                middleware(request)

                # Check if the origin and host have been added to CSRF_TRUSTED_ORIGINS
                self.assertIn("https://custom-tunnel-domain.example.com", settings.CSRF_TRUSTED_ORIGINS)
                self.assertIn("http://custom-tunnel-domain.example.com", settings.CSRF_TRUSTED_ORIGINS)

        finally:
            # Restore original settings
            settings.CSRF_TRUSTED_ORIGINS = original_origins
            settings.ALLOWED_HOSTS = original_hosts

    def test_dynamic_csrf_middleware_database_origins(self):
        # Backup the current CSRF_TRUSTED_ORIGINS
        original_origins = list(settings.CSRF_TRUSTED_ORIGINS)

        try:
            # Configure database trusted origins
            settings_obj = SystemSettings.get_or_create_settings()
            settings_obj.csrf_trusted_origins = "https://db-configured-domain.com, http://another-db-domain.com"
            settings_obj.save()

            factory = RequestFactory()
            request = factory.post("/")

            # Call middleware in production mode (DEBUG=False)
            with self.settings(DEBUG=False):
                from core.middleware import DynamicCsrfTrustedOriginsMiddleware

                middleware = DynamicCsrfTrustedOriginsMiddleware(lambda req: None)
                middleware(request)

                # HTTPS database origins are trusted in production; legacy insecure
                # HTTP entries must not remain trusted merely because they predate
                # the admin-side HTTPS validation.
                self.assertIn("https://db-configured-domain.com", settings.CSRF_TRUSTED_ORIGINS)
                self.assertNotIn("http://another-db-domain.com", settings.CSRF_TRUSTED_ORIGINS)

        finally:
            # Restore original settings and clear database setting
            settings.CSRF_TRUSTED_ORIGINS = original_origins
            settings_obj = SystemSettings.get_or_create_settings()
            settings_obj.csrf_trusted_origins = ""
            settings_obj.save()

    def test_dynamic_csrf_middleware_database_origins_parse_multiline_and_reject_malformed(self):
        original_origins = list(settings.CSRF_TRUSTED_ORIGINS)
        try:
            settings_obj = SystemSettings.get_or_create_settings()
            settings_obj.csrf_trusted_origins = (
                "https://first.example.com, https://second.example.com\n"
                "https://third.example.com\n"
                "https://user@bad.example.com\n"
                "https://path.example.com/bad"
            )
            settings_obj.save()

            from core.middleware import DynamicCsrfTrustedOriginsMiddleware

            DynamicCsrfTrustedOriginsMiddleware._db_origins_loaded = False
            DynamicCsrfTrustedOriginsMiddleware._last_query_time = 0.0
            middleware = DynamicCsrfTrustedOriginsMiddleware(lambda req: None)
            middleware(RequestFactory().post("/"))

            for origin in (
                "https://first.example.com",
                "https://second.example.com",
                "https://third.example.com",
            ):
                self.assertIn(origin, settings.CSRF_TRUSTED_ORIGINS)
            self.assertNotIn("https://user@bad.example.com", settings.CSRF_TRUSTED_ORIGINS)
            self.assertNotIn("https://path.example.com/bad", settings.CSRF_TRUSTED_ORIGINS)
        finally:
            settings.CSRF_TRUSTED_ORIGINS = original_origins
            settings_obj = SystemSettings.get_or_create_settings()
            settings_obj.csrf_trusted_origins = ""
            settings_obj.save()
            DynamicCsrfTrustedOriginsMiddleware._db_origins_loaded = False
            DynamicCsrfTrustedOriginsMiddleware._last_query_time = 0.0

    def test_dynamic_csrf_middleware_rejects_shared_service_wildcard_db_origins(self):
        """Registerable shared-suffix wildcards must be ignored even when persisted."""
        original_origins = list(settings.CSRF_TRUSTED_ORIGINS)
        original_hosts = list(settings.ALLOWED_HOSTS)
        try:
            settings_obj = SystemSettings.get_or_create_settings()
            settings_obj.csrf_trusted_origins = (
                "https://*.cloudflareaccess.com\n"
                "https://*.run.app\n"
                "https://team.cloudflareaccess.com\n"
                "https://service-abc.a.run.app"
            )
            settings_obj.save()

            from core.middleware import DynamicCsrfTrustedOriginsMiddleware

            DynamicCsrfTrustedOriginsMiddleware._db_origins_loaded = False
            DynamicCsrfTrustedOriginsMiddleware._last_query_time = 0.0
            middleware = DynamicCsrfTrustedOriginsMiddleware(lambda req: None)
            middleware(RequestFactory().post("/"))

            # Wildcards over claimable shared suffixes are dropped entirely.
            self.assertNotIn("https://*.cloudflareaccess.com", settings.CSRF_TRUSTED_ORIGINS)
            self.assertNotIn("https://*.run.app", settings.CSRF_TRUSTED_ORIGINS)
            self.assertNotIn(".cloudflareaccess.com", settings.ALLOWED_HOSTS)
            # Exact deployment-owned hosts on the same suffixes stay trusted.
            self.assertIn("https://team.cloudflareaccess.com", settings.CSRF_TRUSTED_ORIGINS)
            self.assertIn("https://service-abc.a.run.app", settings.CSRF_TRUSTED_ORIGINS)
        finally:
            settings.CSRF_TRUSTED_ORIGINS = original_origins
            settings.ALLOWED_HOSTS = original_hosts
            settings_obj = SystemSettings.get_or_create_settings()
            settings_obj.csrf_trusted_origins = ""
            settings_obj.save()
            DynamicCsrfTrustedOriginsMiddleware._db_origins_loaded = False
            DynamicCsrfTrustedOriginsMiddleware._last_query_time = 0.0

    def test_dynamic_csrf_middleware_allowed_hosts_reconciles_db_origins(self):
        """DB-configured origin hosts must leave ALLOWED_HOSTS once removed from settings."""
        original_hosts = list(settings.ALLOWED_HOSTS)
        from core.middleware import DynamicCsrfTrustedOriginsMiddleware

        try:
            DynamicCsrfTrustedOriginsMiddleware._db_origins_loaded = False
            DynamicCsrfTrustedOriginsMiddleware._last_query_time = 0.0
            DynamicCsrfTrustedOriginsMiddleware._db_allowed_hosts = set()

            settings_obj = SystemSettings.get_or_create_settings()
            settings_obj.csrf_trusted_origins = "https://temporary-domain.com"
            settings_obj.save()

            factory = RequestFactory()
            middleware = DynamicCsrfTrustedOriginsMiddleware(lambda req: None)
            middleware(factory.post("/"))
            self.assertIn("temporary-domain.com", settings.ALLOWED_HOSTS)

            # Removing the origin from settings must evict the host on the next reload.
            settings_obj.csrf_trusted_origins = ""
            settings_obj.save()
            DynamicCsrfTrustedOriginsMiddleware._last_query_time = 0.0
            import time

            DynamicCsrfTrustedOriginsMiddleware._last_query_time = time.time() - 61.0
            middleware(factory.post("/"))
            self.assertNotIn("temporary-domain.com", settings.ALLOWED_HOSTS)
        finally:
            settings.ALLOWED_HOSTS = original_hosts
            settings_obj = SystemSettings.get_or_create_settings()
            settings_obj.csrf_trusted_origins = ""
            settings_obj.save()
            DynamicCsrfTrustedOriginsMiddleware._db_allowed_hosts = set()

    def test_dynamic_csrf_middleware_adds_loopback_in_production(self):
        # Backup the current CSRF_TRUSTED_ORIGINS
        original_origins = list(settings.CSRF_TRUSTED_ORIGINS)

        try:
            factory = RequestFactory()
            # Simulate a request from localhost but with DEBUG=False
            request = factory.post(
                "/",
                HTTP_HOST="localhost:8080",
                HTTP_ORIGIN="http://localhost:8080",
                HTTP_REFERER="http://localhost:8080/login/",
            )

            with self.settings(DEBUG=False):
                from core.middleware import DynamicCsrfTrustedOriginsMiddleware

                middleware = DynamicCsrfTrustedOriginsMiddleware(lambda req: None)
                middleware(request)

                # Check if the origin has been added to CSRF_TRUSTED_ORIGINS even in production
                self.assertIn("http://localhost:8080", settings.CSRF_TRUSTED_ORIGINS)

        finally:
            settings.CSRF_TRUSTED_ORIGINS = original_origins

    def test_dynamic_csrf_middleware_ignores_loopback_origin_for_remote_host(self):
        # Remote clients must not be able to grow CSRF_TRUSTED_ORIGINS by
        # presenting loopback Origin/Referer headers in production.
        original_origins = list(settings.CSRF_TRUSTED_ORIGINS)

        try:
            factory = RequestFactory()
            request = factory.post(
                "/",
                HTTP_HOST="app.example.com",
                HTTP_ORIGIN="http://127.0.0.1:9999",
                HTTP_REFERER="http://localhost:1234/login/",
            )

            with self.settings(DEBUG=False, ALLOWED_HOSTS=["app.example.com"]):
                from core.middleware import DynamicCsrfTrustedOriginsMiddleware

                middleware = DynamicCsrfTrustedOriginsMiddleware(lambda req: None)
                middleware(request)

                self.assertNotIn("http://127.0.0.1:9999", settings.CSRF_TRUSTED_ORIGINS)
                self.assertNotIn("http://localhost:1234", settings.CSRF_TRUSTED_ORIGINS)

        finally:
            settings.CSRF_TRUSTED_ORIGINS = original_origins

    def test_dynamic_csrf_middleware_db_cooldown(self):
        original_origins = list(settings.CSRF_TRUSTED_ORIGINS)
        try:
            from core.middleware import DynamicCsrfTrustedOriginsMiddleware

            # Force cache reset
            DynamicCsrfTrustedOriginsMiddleware._db_origins_loaded = False
            DynamicCsrfTrustedOriginsMiddleware._last_query_time = 0.0

            settings_obj = SystemSettings.get_or_create_settings()
            settings_obj.csrf_trusted_origins = "https://initial-origin.com"
            settings_obj.save()

            factory = RequestFactory()
            request = factory.post("/")

            middleware = DynamicCsrfTrustedOriginsMiddleware(lambda req: None)

            # First execution loads initial settings
            middleware(request)
            self.assertIn("https://initial-origin.com", settings.CSRF_TRUSTED_ORIGINS)

            # Update settings in DB
            settings_obj.csrf_trusted_origins = "https://initial-origin.com, https://updated-origin.com"
            settings_obj.save()

            # Second execution immediately after should NOT load because of 60s cooldown
            middleware(request)
            self.assertNotIn("https://updated-origin.com", settings.CSRF_TRUSTED_ORIGINS)

            # Manually simulate time passing beyond cooldown
            import time

            DynamicCsrfTrustedOriginsMiddleware._last_query_time = time.time() - 61.0

            # Third execution should now reload and pick up the new origin
            middleware(request)
            self.assertIn("https://updated-origin.com", settings.CSRF_TRUSTED_ORIGINS)

        finally:
            settings.CSRF_TRUSTED_ORIGINS = original_origins
            settings_obj = SystemSettings.get_or_create_settings()
            settings_obj.csrf_trusted_origins = ""
            settings_obj.save()

    def test_dynamic_csrf_middleware_db_error_path(self):
        """Verify middleware gracefully handles database query errors without throwing exceptions."""
        from unittest.mock import patch

        from core.middleware import DynamicCsrfTrustedOriginsMiddleware

        DynamicCsrfTrustedOriginsMiddleware._db_origins_loaded = False
        DynamicCsrfTrustedOriginsMiddleware._last_query_time = 0.0

        factory = RequestFactory()
        request = factory.get("/")
        middleware = DynamicCsrfTrustedOriginsMiddleware(lambda req: "ok")

        with patch(
            "extractor.models.SystemSettings.get_or_create_settings",
            side_effect=__import__("django.db", fromlist=["OperationalError"]).OperationalError("DB unreachable"),
        ):
            response = middleware(request)
            self.assertEqual(response, "ok")

    def test_csrf_middleware_malformed_referer(self):
        """Verify _patched_process_view handles malformed referer URLs without crashing."""
        from django.middleware.csrf import CsrfViewMiddleware

        factory = RequestFactory()
        request = factory.post("/", HTTP_REFERER="http://[invalid-ipv6-host")
        csrf_mw = CsrfViewMiddleware(lambda req: None)

        def dummy_view(req):
            return None

        # Should not raise exception
        csrf_mw.process_view(request, dummy_view, (), {})

    @patch("core.middleware.urllib.parse.urlparse", side_effect=ValueError("malformed origin"))
    @patch("core.middleware.logger")
    def test_origin_parse_failure_does_not_log_origin_or_error(self, logger, _parse):
        from core.middleware import _extract_host_from_origin

        self.assertIsNone(_extract_host_from_origin("https://secret.example.test"))
        logger.debug.assert_called_once_with("[Middleware] Could not parse host from origin")

    def test_is_safe_db_host_accepts_dns_wildcards_and_ip_literals(self):
        from core.middleware import _is_safe_db_host

        for host in (
            "example.com",
            "sub.example.com",
            ".example.com",
            "localhost",
            "127.0.0.1",
            "::1",
            "[::1]",
        ):
            with self.subTest(host=host):
                self.assertTrue(_is_safe_db_host(host))

    def test_is_safe_db_host_rejects_malformed_or_unsafe_hosts(self):
        from core.middleware import _is_safe_db_host

        for host in (
            "",
            "*",
            ".",
            "bad..example.com",
            "evil.example.com/path",
            "evil.example.com\\path",
            "-example.com",
            "example-.com",
            "exa_mple.com",
            "exämple.com",
            "[::1",
            "not:an:ip",
            "white space.example.com",
            "a" * 64 + ".example.com",
        ):
            with self.subTest(host=host):
                self.assertFalse(_is_safe_db_host(host))

    def test_csrf_middleware_is_loopback_variations(self):
        """Verify _is_loopback_origin handles empty, IPv6, and non-loopback inputs."""
        from core.middleware import _is_loopback_origin

        self.assertFalse(_is_loopback_origin(""))
        self.assertFalse(_is_loopback_origin("https://attacker.example.com"))
        self.assertTrue(_is_loopback_origin("localhost:8000"))
        self.assertTrue(_is_loopback_origin("127.0.0.1:8000"))
        self.assertTrue(_is_loopback_origin("http://[::1]:8000"))


class AuditLogTestCase(TestCase):
    """Verifies that system audit logs are cleanly queried, filtered, and rendered safely."""

    def setUp(self):
        # Create users
        self.normal_user = User.objects.create_user(username="normaluser", password="password123")
        self.staff_user = User.objects.create_user(username="staffuser", password="password123", is_staff=True)

        # Create documents
        self.doc1 = SourceDocument.objects.create(
            original_filename="doc1.pdf",
            file_hash="hash1",
            title="Document 1",
            status="COMPLETED",
        )
        self.doc2 = SourceDocument.objects.create(
            original_filename="doc2.pdf",
            file_hash="hash2",
            title="Document 2",
            status="COMPLETED",
        )

        # Create audit logs
        self.log_normal = AuditLog.objects.create(
            user=self.normal_user,
            action=AuditAction.UPLOAD,
            document=self.doc1,
            details="Normal user uploaded doc1",
            ip_address="127.0.0.1",
        )
        self.log_staff = AuditLog.objects.create(
            user=self.staff_user,
            action=AuditAction.DELETE,
            document=self.doc2,
            details="Staff user deleted doc2",
            ip_address="10.0.0.1",
        )

    def test_audit_logs_list_normal_user_isolation(self):
        self.client.force_login(self.normal_user)
        response = self.client.get(reverse("audit_logs"))
        self.assertEqual(response.status_code, 200)
        logs = response.context["logs"]
        # Normal users should only see their own logs (the UPLOAD log + the LOGIN log)
        self.assertEqual(len(logs), 2)
        for log in logs:
            self.assertEqual(log.user, self.normal_user)

    def test_audit_logs_list_staff_user_all(self):
        self.client.force_login(self.staff_user)
        response = self.client.get(reverse("audit_logs"))
        self.assertEqual(response.status_code, 200)
        logs = response.context["logs"]
        # Staff/Superusers should see all logs (the normal user upload, staff delete, plus the login logs)
        self.assertEqual(len(logs), 3)

    def test_audit_logs_filtering(self):
        self.client.force_login(self.staff_user)

        # Filter by action
        response = self.client.get(reverse("audit_logs") + "?action=" + AuditAction.DELETE)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context["logs"]), 1)
        self.assertEqual(response.context["logs"][0].action, AuditAction.DELETE)

        # Filter by user
        response = self.client.get(reverse("audit_logs") + "?user=normaluser")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context["logs"]), 1)
        self.assertEqual(response.context["logs"][0].user.username, "normaluser")

        # Filter by search query
        response = self.client.get(reverse("audit_logs") + "?q=doc1")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context["logs"]), 1)
        self.assertIn("doc1", response.context["logs"][0].details)

    def test_audit_action_filter_normalizes_legacy_case_and_renders_local_time_markup(self):
        legacy_log = AuditLog.objects.create(
            user=self.staff_user,
            action="delete",
            details="Legacy delete record",
            ip_address="10.0.0.2",
        )
        self.client.force_login(self.staff_user)

        response = self.client.get(reverse("audit_logs") + "?action=delete")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["selected_action"], AuditAction.DELETE)
        self.assertEqual(len(response.context["logs"]), 2)
        self.assertIn(legacy_log, response.context["logs"])
        self.assertTrue(all(log.action.lower() == "delete" for log in response.context["logs"]))
        self.assertContains(response, 'class="doc-meta-sub local-datetime"')
        self.assertContains(response, 'datetime="')

    def test_audit_username_filter_is_not_rendered_for_standard_users(self):
        self.client.force_login(self.normal_user)

        response = self.client.get(reverse("audit_logs"))

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'id="user-filter"')

    def test_audit_logs_dangling_document(self):
        log_dangling = AuditLog.objects.create(
            user=self.normal_user,
            action=AuditAction.EXTRACTION_COMPLETED,
            document=self.doc1,
            details="Completed extraction for doc1",
            ip_address="127.0.0.1",
        )
        self.doc1.delete()
        log_dangling.refresh_from_db()
        self.assertIsNone(log_dangling.document)

        self.client.force_login(self.normal_user)
        response = self.client.get(reverse("audit_logs"))
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"--", response.content)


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


class DeploymentControllerViewTestCase(TestCase):
    """Verifies DeploymentControllerView behaviour under various roles and scaling options."""

    def setUp(self):
        # The deployment console caches GCP reads for ~60s; reset between tests.
        from extractor.views import view_deployment

        view_deployment._GCP_CONSOLE_CACHE.clear()
        self.admin = User.objects.create_superuser(username="depadmin", password="password123")
        self.staff = User.objects.create_user(username="depstaff", password="password123", is_staff=True)
        self.user = User.objects.create_user(username="depuser", password="password123")
        self.client.force_login(self.admin)

        # Class-wide mocks for deployment helpers
        self.patchers = [
            patch("extractor.views.DeploymentControllerView.test_func", return_value=True),
            patch("extractor.deployment.get_gcp_project_details"),
            patch("extractor.deployment.get_service_config"),
            patch("extractor.deployment.get_service_logs"),
            patch("extractor.deployment.run_qa_checks"),
            patch("extractor.deployment.update_service_scale"),
        ]
        self.mocks = [p.start() for p in self.patchers]

        # Set default values for mocks
        self.mocks[1].return_value = {"project_id": "test-project-123", "region": "us-central1"}
        self.mocks[2].return_value = {
            "spec": {
                "template": {
                    "metadata": {
                        "annotations": {
                            "autoscaling.knative.dev/minScale": "0",
                            "autoscaling.knative.dev/maxScale": "0",
                        }
                    }
                }
            }
        }
        self.mocks[3].return_value = []
        self.mocks[4].return_value = "QA OK"
        self.mocks[5].return_value = {"status": "success"}

    def tearDown(self):
        for p in self.patchers:
            p.stop()

    def test_anonymous_redirect(self):
        self.client.logout()
        # Temporarily stop the test_func override to test redirection
        self.patchers[0].stop()
        try:
            response = self.client.get(reverse("deployment_controller"))
            self.assertEqual(response.status_code, 302)
        finally:
            self.patchers[0].start()

    def test_non_staff_forbidden(self):
        self.client.force_login(self.user)
        # Temporarily stop the test_func override to test forbidden status
        self.patchers[0].stop()
        try:
            response = self.client.get(reverse("deployment_controller"), follow=True)
            self.assertRedirects(response, reverse("dashboard"))
            self.assertContains(response, "Access restricted to system administrators.")
        finally:
            self.patchers[0].start()

    def test_get_dashboard_gcp_active(self):
        # Configure mocks specifically for this test
        self.mocks[2].side_effect = lambda service: {
            "spec": {
                "template": {
                    "metadata": {
                        "annotations": {
                            "autoscaling.knative.dev/minScale": "1" if service == "korda-web" else "0",
                            "autoscaling.knative.dev/maxScale": "5" if service == "korda-web" else "3",
                        }
                    }
                }
            }
        }
        self.mocks[3].return_value = [{"timestamp": "2026-06-20", "message": "Log msg", "severity": "INFO"}]

        response = self.client.get(reverse("deployment_controller"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "test-project-123")
        self.assertContains(response, "us-central1")
        self.assertEqual(response.context["worker_min"], 0)
        self.assertEqual(response.context["worker_max"], 3)
        self.assertEqual(response.context["web_min"], 1)
        self.assertEqual(response.context["web_max"], 5)
        self.assertEqual(response.context["current_mode"], "on-demand")

    def test_get_dashboard_gcp_inactive_fallback(self):
        self.mocks[1].return_value = {"project_id": "fallback-project", "region": "asia-southeast1"}
        self.mocks[2].side_effect = Exception("GCP connection error")

        with self.assertLogs("extractor.views", level="WARNING") as log_capture:
            response = self.client.get(reverse("deployment_controller"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["worker_min"], 0)
        self.assertEqual(response.context["worker_max"], 5)
        self.assertEqual(response.context["web_min"], 1)
        self.assertEqual(response.context["web_max"], 5)
        self.assertEqual(response.context["current_mode"], "on-demand")
        self.assertTrue(any("Could not load worker config from GCP" in message for message in log_capture.output))
        self.assertTrue(any("Could not load web config from GCP" in message for message in log_capture.output))

    def test_post_hibernate(self):
        response = self.client.post(reverse("deployment_controller"), {"mode": "hibernate"})
        self.assertRedirects(response, reverse("deployment_controller"))
        self.mocks[5].assert_called_once_with("korda-worker", 0, 1)

    def test_post_on_demand(self):
        response = self.client.post(reverse("deployment_controller"), {"mode": "on-demand"})
        self.assertRedirects(response, reverse("deployment_controller"))
        self.mocks[5].assert_called_once_with("korda-worker", 0, 5)

    def test_post_always_on(self):
        response = self.client.post(reverse("deployment_controller"), {"mode": "always-on"})
        self.assertRedirects(response, reverse("deployment_controller"))
        self.mocks[5].assert_called_once_with("korda-worker", 1, 5)

    def test_post_invalid(self):
        response = self.client.post(reverse("deployment_controller"), {"mode": "invalid-mode"})
        self.assertRedirects(response, reverse("deployment_controller"))
        self.mocks[5].assert_not_called()


class UserIsolationDashboardAndRAGTestCase(TestCase):
    """Verifies that dashboard stats, document lists, and RAG searches enforce user isolation."""

    def setUp(self):
        from django.contrib.auth.models import User

        self.user_a = User.objects.create_user(username="user_a", password="password123")
        self.user_b = User.objects.create_user(username="user_b", password="password123")

        # User A's document
        self.doc_a = SourceDocument.objects.create(
            original_filename="doc_a.txt",
            file_hash="hash-a",
            title="User A's Sacred Document",
            status="COMPLETED",
            uploaded_by=self.user_a,
            cost_usd=Decimal("0.02"),
            input_tokens=100,
            output_tokens=50,
            page_count=1,
        )

        # User B's document
        self.doc_b = SourceDocument.objects.create(
            original_filename="doc_b.txt",
            file_hash="hash-b",
            title="User B's Private Document",
            status="COMPLETED",
            uploaded_by=self.user_b,
            cost_usd=Decimal("0.05"),
            input_tokens=200,
            output_tokens=100,
            page_count=2,
        )

        # System/Shared document (uploaded_by=None)
        self.doc_system = SourceDocument.objects.create(
            original_filename="doc_system.txt",
            file_hash="hash-system",
            title="System Wide Shared Document",
            status="COMPLETED",
            uploaded_by=None,
            cost_usd=Decimal("0.01"),
            input_tokens=50,
            output_tokens=20,
            page_count=1,
        )

        # No pgvector chunks to create (now stored in SurrealDB)

    def test_dashboard_stats_and_document_list_are_user_isolated(self):
        self.client.force_login(self.user_a)

        # 1. Check Dashboard View
        response = self.client.get(reverse("dashboard"))
        self.assertEqual(response.status_code, 200)

        # Dashboard docs should contain doc_a and doc_system, but NOT doc_b
        docs_in_context = [item["obj"] for item in response.context["documents"]]
        self.assertIn(self.doc_a, docs_in_context)
        self.assertIn(self.doc_system, docs_in_context)
        self.assertNotIn(self.doc_b, docs_in_context)

        # Total spent statistics for user_a should be doc_a + doc_system = 0.02 + 0.01 = 0.03
        self.assertEqual(response.context["total_spent_usd"], Decimal("0.03"))

        # 2. Check DocumentStatusAPIView
        response = self.client.get(reverse("document_status_api"))
        self.assertEqual(response.status_code, 200)
        data = response.json()
        doc_ids = [d["id"] for d in data["documents"]]
        self.assertIn(self.doc_a.id, doc_ids)
        self.assertIn(self.doc_system.id, doc_ids)
        self.assertNotIn(self.doc_b.id, doc_ids)
        # monthly_spent feeds the global budget cap: it sums live spend across
        # ALL documents (0.02 + 0.05 + 0.01 = 0.08), matching the worker gate
        # and is_budget_exceeded — not the actor-scoped display aggregates.
        self.assertEqual(data["stats"]["monthly_spent"], 0.08)

    @patch("extractor.rag.core.generate_llm_content_unified")
    @patch("extractor.llm.llm_gateway.execute_embed_content_with_fallback")
    @patch("extractor.surreal_db.search_chunks_hnsw")
    def test_rag_search_user_isolated(self, mock_search_chunks, mock_execute, mock_generate):
        self.client.force_login(self.user_a)

        # Mock the embedding call response for search query
        mock_emb_val = MagicMock()
        mock_emb_val.values = [1.0, 0.0] * 384
        mock_query_resp = MagicMock()
        mock_query_resp.embeddings = [mock_emb_val]
        mock_execute.return_value = mock_query_resp

        # Mock SurrealDB chunk search
        mock_search_chunks.return_value = [
            {"doc_uuid": str(self.doc_a.uuid), "content": "sacred-content-a: User A text", "chunk_index": 0}
        ]

        # Mock RAG answer generator
        mock_unified_resp = MagicMock()
        mock_unified_resp.text = "Answer generated using user A context only."
        mock_generate.return_value = mock_unified_resp

        with self.settings(GEMINI_API_KEY="mock-api-key"):
            response = self.client.get(reverse("rag_search"), {"q": "sacred-content-a"})
            self.assertEqual(response.status_code, 200)
            data = response.json()

            # Ensure answer is correct and sources only contain User A's doc / system doc, but NOT User B's doc
            self.assertEqual(data["answer"], "Answer generated using user A context only.")
            source_ids = [s["id"] for s in data["sources"]]
            self.assertIn(str(self.doc_a.id), source_ids)
            self.assertNotIn(str(self.doc_b.id), source_ids)

    @patch("extractor.rag.core.generate_llm_content_unified")
    @patch("extractor.llm.llm_gateway.execute_embed_content_with_fallback")
    @patch("extractor.surreal_db.search_rag_cache_hnsw")
    def test_rag_search_semantic_cache_hit_returns_hydrated_sources(
        self, mock_search_cache, mock_execute, mock_generate
    ):
        self.client.force_login(self.user_a)

        mock_emb_val = MagicMock()
        mock_emb_val.values = [1.0, 0.0] * 384
        mock_query_resp = MagicMock()
        mock_query_resp.embeddings = [mock_emb_val]
        mock_execute.return_value = mock_query_resp

        # Return a semantic cache hit containing raw UUID strings in 'sources'
        mock_search_cache.return_value = [
            {
                "answer_text": "Cached answer from semantic cache.",
                "sources": [str(self.doc_a.uuid)],
                "score": 0.05,
            }
        ]

        with self.settings(GEMINI_API_KEY="mock-api-key"):
            response = self.client.get(reverse("rag_search"), {"q": "cached-query"})
            self.assertEqual(response.status_code, 200)
            data = response.json()

            self.assertEqual(data["answer"], "Cached answer from semantic cache.")
            self.assertTrue(len(data["sources"]) > 0)
            src = data["sources"][0]
            # Ensure the raw UUID string was hydrated into full dictionary schema
            self.assertIsInstance(src, dict)
            self.assertEqual(src["uuid"], str(self.doc_a.uuid))
            self.assertIn("title", src)
            self.assertIn("language", src)
            self.assertIn("chunk_index", src)
            self.assertIn("deep_link", src)
            self.assertIn(f"/document/{self.doc_a.uuid}/", src["deep_link"])

    def test_export_sqlite_view(self):
        from django.core.cache import cache

        cache.clear()
        self.client.force_login(self.user_a)
        response = self.client.post(reverse("export_sqlite"), {"selected_documents": [self.doc_a.id]})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/x-sqlite3")
        self.assertIn("attachment; filename=", response["Content-Disposition"])
        self.assertTrue(len(response.content) > 0)

    def test_export_csv_view(self):
        from django.core.cache import cache

        cache.clear()
        self.client.force_login(self.user_a)
        response = self.client.post(reverse("export_csv"), {"selected_documents": [self.doc_a.id]})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "text/csv; charset=utf-8")
        self.assertIn("attachment; filename=", response["Content-Disposition"])
        self.assertIn(self.doc_a.title, response.content.decode("utf-8"))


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


class BulkDocumentActionTestCase(TestCase):
    """Verifies bulk reprocess/restart and bulk deletion actions."""

    def setUp(self):
        self.password = uuid.uuid4().hex
        self.user_email = "scholar.test@example.com"
        self.username = "scholar.test"
        self.user = User.objects.create_user(username=self.username, email=self.user_email, password=self.password)

        self.doc1 = SourceDocument.objects.create(
            original_filename="doc1.pdf",
            file_hash="hash1",
            title="Doc 1",
            status="COMPLETED",
            uploaded_by=self.user,
        )
        self.doc2 = SourceDocument.objects.create(
            original_filename="doc2.pdf",
            file_hash="hash2",
            title="Doc 2",
            status="FAILED",
            uploaded_by=self.user,
        )

    def test_bulk_action_invalid_action(self):
        self.client.force_login(self.user)
        response = self.client.post(
            reverse("bulk_action"),
            {
                "action": "unknown_action",
                "selected_documents": [str(self.doc1.uuid)],
            },
        )
        self.assertEqual(response.status_code, 302)
        messages_list = list(get_messages(response.wsgi_request))
        self.assertTrue(any("Invalid bulk action requested." in str(m) for m in messages_list))

    @patch("extractor.tasks.cloud_tasks.enqueue")
    def test_bulk_restart(self, mock_enqueue):
        self.client.force_login(self.user)

        response = self.client.post(
            reverse("bulk_action"),
            {
                "action": "restart",
                "selected_documents": [str(self.doc1.uuid), str(self.doc2.uuid)],
            },
        )
        self.assertEqual(response.status_code, 302)

        self.doc1.refresh_from_db()
        self.doc2.refresh_from_db()

        # Verify status reset to PENDING and metrics reset to zero
        self.assertEqual(self.doc1.status, "PENDING")
        self.assertEqual(self.doc2.status, "PENDING")
        self.assertEqual(self.doc1.retry_count, 0)
        self.assertEqual(self.doc2.retry_count, 1)
        self.assertEqual(float(self.doc1.cost_usd), 0.0)
        self.assertEqual(self.doc1.input_tokens, 0)
        self.assertEqual(self.doc1.output_tokens, 0)

        # Verify audit logs created
        self.assertTrue(AuditLog.objects.filter(action=AuditAction.DOCUMENT_REQUEUED, user=self.user).exists())

    @patch("django.core.files.storage.default_storage.exists", return_value=False)
    @patch("django.core.files.storage.default_storage.delete")
    @patch("extractor.surreal_db.delete_chunks")
    def test_bulk_delete(self, mock_delete_chunks, mock_storage_delete, mock_storage_exists):
        self.client.force_login(self.user)

        response = self.client.post(
            reverse("bulk_action"),
            {
                "action": "delete",
                "selected_documents": [self.doc1.id, self.doc2.id],
            },
        )
        self.assertEqual(response.status_code, 302)

        # Verify they are deleted from DB
        self.assertEqual(SourceDocument.objects.filter(id__in=[self.doc1.id, self.doc2.id]).count(), 0)

    @patch(
        "extractor.views.view_documents._delete_single_document",
        side_effect=[RuntimeError("storage unavailable"), None],
    )
    def test_bulk_delete_continues_after_individual_failure(self, mock_delete):
        self.client.force_login(self.user)

        response = self.client.post(
            reverse("bulk_action"),
            {
                "action": "delete",
                "selected_documents": [self.doc1.id, self.doc2.id],
            },
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(mock_delete.call_count, 2)
        self.assertIn(
            "1 could not be removed", " ".join(str(message) for message in get_messages(response.wsgi_request))
        )

    @patch("django.core.files.storage.default_storage.exists", return_value=False)
    @patch("django.core.files.storage.default_storage.delete")
    @patch("extractor.surreal_db.delete_chunks")
    def test_bulk_delete_query_efficiency_and_deduplication(
        self, mock_delete_chunks, mock_storage_delete, mock_storage_exists
    ):
        self.client.force_login(self.user)

        # Create 10 documents sharing one storage path (dedup clones)
        docs = []
        for i in range(10):
            docs.append(
                SourceDocument.objects.create(
                    original_filename=f"doc_same_{i}.pdf",
                    file_hash="shared_hash_123",
                    file="uploads/shared_dedup.pdf",
                    title=f"Doc Same {i}",
                    status="COMPLETED",
                    uploaded_by=self.user,
                )
            )

        doc_ids = [d.id for d in docs]

        # +2 vs the no-file baseline: one grouped path COUNT before the batch
        # and one post-batch recount after all rows are gone.
        with self.assertNumQueries(38):
            response = self.client.post(
                reverse("bulk_action"),
                {
                    "action": "delete",
                    "selected_documents": doc_ids,
                },
            )
            self.assertEqual(response.status_code, 302)

        # Verify they are all deleted from DB
        self.assertEqual(SourceDocument.objects.filter(id__in=doc_ids).count(), 0)

    @patch("django.core.files.storage.default_storage.exists", return_value=True)
    @patch("django.core.files.storage.default_storage.delete")
    @patch("extractor.surreal_db.delete_chunks")
    def test_bulk_delete_sweeps_orphaned_shared_hash(
        self, mock_delete_chunks, mock_storage_delete, mock_storage_exists
    ):
        """Deleting every document sharing a hash must still remove the blob:
        per-row counts skip the physical delete, so the post-batch recount
        sweeps it once the last referrer is gone."""
        self.client.force_login(self.user)
        docs = [
            SourceDocument.objects.create(
                original_filename=f"shared_{i}.pdf",
                file_hash="shared_orphan_hash",
                file="uploads/shared_orphan.pdf",
                title=f"Shared {i}",
                status="COMPLETED",
                uploaded_by=self.user,
            )
            for i in range(3)
        ]

        response = self.client.post(
            reverse("bulk_action"),
            {"action": "delete", "selected_documents": [d.id for d in docs]},
        )

        self.assertEqual(response.status_code, 302)
        mock_storage_delete.assert_called_with("uploads/shared_orphan.pdf")

    @patch("django.core.files.storage.default_storage.exists", return_value=True)
    @patch("django.core.files.storage.default_storage.delete")
    @patch("extractor.surreal_db.delete_chunks")
    def test_bulk_delete_keeps_blob_while_hash_referenced(
        self, mock_delete_chunks, mock_storage_delete, mock_storage_exists
    ):
        """A same-hash document outside the selection keeps the blob alive, so
        the post-batch recount must not delete it."""
        self.client.force_login(self.user)
        selected = SourceDocument.objects.create(
            original_filename="selected.pdf",
            file_hash="kept_hash",
            file="uploads/kept.pdf",
            title="Selected",
            status="COMPLETED",
            uploaded_by=self.user,
        )
        SourceDocument.objects.create(
            original_filename="keeper.pdf",
            file_hash="kept_hash",
            file="uploads/kept.pdf",
            title="Keeper",
            status="COMPLETED",
            uploaded_by=self.user,
        )

        response = self.client.post(
            reverse("bulk_action"),
            {"action": "delete", "selected_documents": [selected.id]},
        )

        self.assertEqual(response.status_code, 302)
        mock_storage_delete.assert_not_called()


class CoreDesignHardeningTests(TestCase):
    def setUp(self):
        self.username = "test_user_hardening"
        self.email = "test_hardening@example.com"
        self.password = uuid.uuid4().hex
        self.user = User.objects.create_user(username=self.username, email=self.email, password=self.password)
        self.client.force_login(self.user)

    def test_system_settings_has_no_persisted_provider_credential(self):
        field_names = {field.name for field in SystemSettings._meta.get_fields()}
        self.assertNotIn("openrouter_api_key", field_names)
        settings_obj = SystemSettings.get_or_create_settings()
        self.assertFalse(hasattr(settings_obj, "openrouter_api_key"))
        self.assertFalse(hasattr(settings_obj, "openrouter_api_key_masked"))

    def test_save_settings_view_ignores_retired_provider_credential_field(self):
        """The settings endpoint accepts no persisted provider credentials."""
        # Global settings are restricted to superusers, not merely Django staff.
        self.user.is_staff = True
        self.user.is_superuser = True
        self.user.save()

        response = self.client.post(
            reverse("save_settings"),
            {
                "monthly_budget_usd": "100.00",
                "selected_model": "auto",
                "openrouter_api_key": "a-retired-value",
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertFalse(hasattr(SystemSettings.get_or_create_settings(), "openrouter_api_key"))

    @patch("extractor.views.view_rag.query_semantic_knowledge_rag")
    def test_document_rag_search_view_with_document_ids(self, mock_rag):
        mock_rag.return_value = {"answer": "this is filtered answer", "sources": []}
        response = self.client.get(reverse("rag_search") + "?q=filtered-query&document_ids=5,12")
        self.assertEqual(response.status_code, 200)
        mock_rag.assert_called_once_with(
            "filtered-query", document_ids=[5, 12], top_k=5, user=self.user, actor_id=str(self.user.id)
        )

    @patch("extractor.views.view_rag.query_semantic_knowledge_rag")
    def test_document_rag_search_view_bounds_query_and_document_ids(self, mock_rag):
        mock_rag.return_value = {"answer": "bounded", "sources": []}
        many_ids = ",".join(str(i) for i in range(200))
        response = self.client.get(reverse("rag_search") + "?q=" + "x" * 2000 + f"&document_ids={many_ids}")
        self.assertEqual(response.status_code, 200)
        call_args = mock_rag.call_args
        self.assertEqual(len(call_args.kwargs["document_ids"]), 50)
        self.assertEqual(call_args.args[0], "x" * 1000)

    @patch("extractor.views.view_rag.query_semantic_knowledge_rag")
    def test_document_rag_search_view_ignores_empty_id_slots_before_cap(self, mock_rag):
        mock_rag.return_value = {"answer": "filtered", "sources": []}
        empty_slots = ",".join([""] * 60)
        response = self.client.get(reverse("rag_search") + f"?q=filtered&document_ids={empty_slots},7")
        self.assertEqual(response.status_code, 200)
        mock_rag.assert_called_once_with(
            "filtered", document_ids=[7], top_k=5, user=self.user, actor_id=str(self.user.id)
        )

    @patch("extractor.views.view_common.enforce_distributed_rate_limit")
    @patch("extractor.views.view_common.is_budget_exceeded", return_value=True)
    def test_document_rag_search_view_budget_exceeded_skips_rate_limit(self, mock_budget, mock_rate_limit):
        response = self.client.get(reverse("rag_search") + "?q=budgeted")
        self.assertEqual(response.status_code, 402)
        mock_budget.assert_called_once()
        mock_rate_limit.assert_not_called()

    @patch("extractor.views.view_common.enforce_distributed_rate_limit")
    @patch("extractor.views.view_common.is_budget_exceeded", return_value=True)
    def test_stream_query_rag_budget_exceeded_skips_rate_limit(self, mock_budget, mock_rate_limit):
        response = self.client.get(reverse("stream_query_rag") + "?q=budgeted")
        self.assertEqual(response.status_code, 402)
        mock_budget.assert_called_once()
        mock_rate_limit.assert_not_called()


class DatetimeUtilityTestCase(TestCase):
    """Verifies robustness of parse_datetime utility function to prevent regressions."""

    def test_parse_datetime_iso_string(self):
        from datetime import datetime

        from django.utils import timezone

        from extractor.views import parse_datetime

        val = "2026-07-13T10:00:00Z"
        parsed = parse_datetime(val)
        self.assertIsInstance(parsed, datetime)
        self.assertEqual(parsed.year, 2026)
        self.assertEqual(parsed.month, 7)
        self.assertEqual(parsed.day, 13)
        self.assertEqual(parsed.hour, 10)
        self.assertEqual(parsed.tzinfo, timezone.UTC)

    def test_parse_datetime_fallback_on_invalid(self):
        from extractor.views import parse_datetime

        # Malformed or missing input must surface as None, not "now" —
        # callers choose their own fallback so corrupt timestamps cannot be
        # silently attributed to the current time.
        self.assertIsNone(parse_datetime("invalid-date-format-string"))
        self.assertIsNone(parse_datetime(None))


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


class ViewsExceptionPathsTestCase(TestCase):
    """Direct unit tests for helper functions and exception paths in views.py."""

    def test_parse_json_dict_body_chunked_over_limit(self):
        """Missing Content-Length (chunked) bodies are still bounded by the 1 MiB cap."""
        from extractor.views import MAX_JSON_BODY_BYTES
        from extractor.views.view_common import parse_json_dict_body

        request = MagicMock()
        request.META = {"CONTENT_LENGTH": ""}
        request.read.return_value = b"x" * (MAX_JSON_BODY_BYTES + 1)
        body, err = parse_json_dict_body(request)
        self.assertIsNone(body)
        self.assertEqual(err.status_code, 413)

    def test_parse_json_dict_body_chunked_valid(self):
        """Chunked bodies within the limit parse normally."""
        from extractor.views.view_common import parse_json_dict_body

        request = MagicMock()
        request.META = {"CONTENT_LENGTH": ""}
        request.read.return_value = b'{"key": "value"}'
        body, err = parse_json_dict_body(request)
        self.assertIsNone(err)
        self.assertEqual(body, {"key": "value"})

    def test_parse_datetime_variations(self):
        from django.utils import timezone

        from extractor.views import parse_datetime

        now = timezone.now()
        # datetime object returned directly
        self.assertEqual(parse_datetime(now), now)

        # None/empty returns None so callers pick an explicit fallback
        self.assertIsNone(parse_datetime(None))
        self.assertIsNone(parse_datetime(""))

        # ISO format
        dt_str = "2026-08-15T12:00:00Z"
        parsed = parse_datetime(dt_str)
        self.assertEqual(parsed.year, 2026)
        self.assertEqual(parsed.month, 8)
        self.assertEqual(parsed.day, 15)

        # Django parse alternative format
        alt_str = "2026-08-15 14:30:00"
        parsed_alt = parse_datetime(alt_str)
        self.assertEqual(parsed_alt.hour, 14)

        # Completely invalid string returns None
        self.assertIsNone(parse_datetime("invalid-date-string-xyz"))

    def test_supabase_register_error_handling(self):
        import io
        import json
        import urllib.error
        from unittest.mock import patch

        from extractor.views.view_auth import _register_supabase_user

        # Test HTTPError with JSON error body
        err_json = json.dumps({"msg": "User already registered"}).encode("utf-8")
        http_err = urllib.error.HTTPError("http://supabase", 400, "Bad Request", {}, io.BytesIO(err_json))
        with patch("urllib.request.urlopen", side_effect=http_err):
            success, msg = _register_supabase_user(
                "https://sub.supabase.co", "key", "test@example.com", "pass", "http://app", ""
            )
            self.assertFalse(success)
            self.assertIn("User already registered", msg)

        # Test HTTPError 5xx: IdP outage must not masquerade as a credential error
        # or leak the raw upstream body (matches session-exchange 503 contract).
        outage_err = urllib.error.HTTPError(
            "http://supabase", 503, "Service Unavailable", {}, io.BytesIO(b'{"message":"upstream down"}')
        )
        with patch("urllib.request.urlopen", side_effect=outage_err):
            success, msg = _register_supabase_user(
                "https://sub.supabase.co", "key", "test@example.com", "pass", "http://app", ""
            )
            self.assertFalse(success)
            self.assertIn("temporarily unavailable", msg)
            self.assertNotIn("upstream down", msg)

        # Test generic Exception (Finding 11: network error sanitized to prevent leaking internals)
        with patch("urllib.request.urlopen", side_effect=ConnectionResetError("Connection lost")):
            success, msg = _register_supabase_user(
                "https://sub.supabase.co", "key", "test@example.com", "pass", "http://app", ""
            )
            self.assertFalse(success)
            self.assertIn("A network error occurred", msg)

    def test_supabase_recovery_error_handling(self):
        import io
        import json
        import urllib.error
        from unittest.mock import patch

        from extractor.views.view_auth import _send_supabase_recovery

        # Test HTTPError with JSON error body
        err_json = json.dumps({"error_description": "Rate limit exceeded"}).encode("utf-8")
        http_err = urllib.error.HTTPError("http://supabase", 429, "Too Many Requests", {}, io.BytesIO(err_json))
        with patch("urllib.request.urlopen", side_effect=http_err):
            success, msg = _send_supabase_recovery(
                "test@example.com", "https://sub.supabase.co", "key", "http://app", ""
            )
            self.assertFalse(success)
            self.assertIn("temporarily unavailable", msg)
            self.assertNotIn("Rate limit exceeded", msg)

        # Test generic Exception (Finding 11: network error sanitized to prevent leaking internals)
        with patch("urllib.request.urlopen", side_effect=TimeoutError("Request timed out")):
            success, msg = _send_supabase_recovery(
                "test@example.com", "https://sub.supabase.co", "key", "http://app", ""
            )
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

    def test_save_settings_csrf_origin_format_validation(self):
        """Verify SaveSettingsView rejects origins without http:// or https:// scheme."""
        user = User.objects.create_superuser(
            username="settings_admin", password="Password123!", email="admin@example.com"
        )
        self.client.force_login(user)
        # Invalid origin without scheme
        response = self.client.post(
            reverse("save_settings"),
            {
                "csrf_trusted_origins": "example.com, https://valid.com",
                "monthly_budget_usd": "20.00",
                "currency": "USD",
                "selected_model": "auto",
            },
        )
        self.assertEqual(response.status_code, 302)
        # Verify invalid origin was rejected and settings remain default
        settings_obj = SystemSettings.get_or_create_settings()
        self.assertNotEqual(settings_obj.csrf_trusted_origins, "example.com, https://valid.com")

        # Valid HTTPS origins (multiline and comma-separated)
        response = self.client.post(
            reverse("save_settings"),
            {
                "csrf_trusted_origins": "https://example.com, https://localhost:3000\nhttps://sub.domain.org",
                "monthly_budget_usd": "25.00",
                "currency": "USD",
                "selected_model": "auto",
            },
        )
        self.assertEqual(response.status_code, 302)
        settings_obj = SystemSettings.get_or_create_settings()
        self.assertEqual(
            settings_obj.csrf_trusted_origins,
            "https://example.com, https://localhost:3000\nhttps://sub.domain.org",
        )

    def test_save_settings_rejects_malformed_https_origins(self):
        user = User.objects.create_superuser(username="strict-settings-admin", password="Password123!")
        self.client.force_login(user)
        for origin in ("https:///missing-host", "https://example.com/path", "https://user@example.com"):
            response = self.client.post(
                reverse("save_settings"),
                {
                    "csrf_trusted_origins": origin,
                    "monthly_budget_usd": "20.00",
                    "currency": "USD",
                    "selected_model": "auto",
                },
            )
            self.assertEqual(response.status_code, 302)
            self.assertNotEqual(SystemSettings.get_or_create_settings().csrf_trusted_origins, origin)

    def test_save_settings_rejects_shared_service_wildcard_origins(self):
        """Shared-service wildcards are dropped by the middleware at read time;
        the settings form must reject them instead of persisting dead config."""
        user = User.objects.create_superuser(username="wildcard-settings-admin", password="Password123!")
        self.client.force_login(user)
        for origin in ("https://*.run.app", "https://*.cloudflareaccess.com", "https://*.a.run.app"):
            response = self.client.post(
                reverse("save_settings"),
                {
                    "csrf_trusted_origins": origin,
                    "monthly_budget_usd": "20.00",
                    "currency": "USD",
                    "selected_model": "auto",
                },
            )
            self.assertEqual(response.status_code, 302)
            self.assertNotEqual(SystemSettings.get_or_create_settings().csrf_trusted_origins, origin)

        # Custom-domain wildcards and exact team origins remain valid
        # (AUD-426 contract; only registerable shared-service wildcards drop).
        response = self.client.post(
            reverse("save_settings"),
            {
                "csrf_trusted_origins": "https://*.customer-example.com, https://team.cloudflareaccess.com",
                "monthly_budget_usd": "20.00",
                "currency": "USD",
                "selected_model": "auto",
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            SystemSettings.get_or_create_settings().csrf_trusted_origins,
            "https://*.customer-example.com, https://team.cloudflareaccess.com",
        )

    def test_staff_user_cannot_change_global_settings(self):
        user = User.objects.create_user(username="settings-staff", password="Password123!", is_staff=True)
        self.client.force_login(user)
        response = self.client.post(reverse("save_settings"), {"monthly_budget_usd": "99.00"})
        self.assertEqual(response.status_code, 403)

    def test_document_retry_conflict_on_in_flight_document(self):
        """Verify DocumentRetryView rejects in-flight documents with 409 Conflict."""
        user = User.objects.create_user(username="retry_tester", password="Password123!")
        self.client.force_login(user)
        in_flight_doc = SourceDocument.objects.create(
            original_filename="inflight.pdf",
            file_hash="inflight-hash-409",
            title="In Flight Doc",
            status="EXTRACTING",
            uploaded_by=user,
        )
        response = self.client.post(
            reverse("retry_document", kwargs={"doc_uuid": in_flight_doc.uuid}),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 409)
        data = response.json()
        self.assertIn("being processed", data.get("error", "").lower())

    def test_bulk_delete_with_uuid_strings_offline(self):
        """Verify bulk delete and _get_docs_for_delete handle string UUIDs in offline mode."""
        from extractor.views.view_documents import _get_docs_for_delete

        user = User.objects.create_user(username="bulk_del_tester", password="Password123!")
        doc = SourceDocument.objects.create(
            original_filename="bulk_uuid.pdf",
            file_hash="bulk-uuid-hash-999",
            title="Bulk UUID Doc",
            status="COMPLETED",
            uploaded_by=user,
        )
        request = MagicMock()
        request.user = user

        with self.settings(SURREALDB_OFFLINE=True):
            resolved = _get_docs_for_delete(request, [str(doc.uuid)])
            self.assertEqual(len(resolved), 1)
            self.assertEqual(resolved[0].id, doc.id)

    def test_filter_audit_logs_metadata_search_fields(self):
        """Verify _filter_audit_logs correctly filters by document metadata (doi, publisher, year)."""
        from types import SimpleNamespace

        from extractor.views.view_audit import _filter_audit_logs

        doc = SimpleNamespace(
            original_filename="sample_paper.pdf",
            title="Deep Learning in Biology",
            publisher="Nature Publishing",
            publication_year="2026",
            doi="10.1038/s41586-026-0001",
        )
        log1 = SimpleNamespace(
            action="UPLOAD",
            details="Uploaded file sample_paper.pdf",
            ip_address="127.0.0.1",
            document=doc,
            user=None,
        )
        logs = [log1]

        # Search by DOI
        filtered_doi = _filter_audit_logs(logs, False, "", "", "10.1038")
        self.assertEqual(len(filtered_doi), 1)

        # Search by Publisher
        filtered_pub = _filter_audit_logs(logs, False, "", "", "nature")
        self.assertEqual(len(filtered_pub), 1)

        # Search by Year
        filtered_year = _filter_audit_logs(logs, False, "", "", "2026")
        self.assertEqual(len(filtered_year), 1)

        # Non-matching search
        filtered_none = _filter_audit_logs(logs, False, "", "", "nonexistent-query")
        self.assertEqual(len(filtered_none), 0)

    def test_filter_audit_logs_tolerates_non_string_document_fields(self):
        """Schema-less Surreal rows can carry int metadata; search must coerce, not crash."""
        from types import SimpleNamespace

        from extractor.views.view_audit import _filter_audit_logs

        doc = SimpleNamespace(
            original_filename="paper.pdf",
            title="Numeric Title",
            publisher="",
            publication_year=2026,
            doi=None,
        )
        log1 = SimpleNamespace(
            action="UPLOAD",
            details="Uploaded file",
            ip_address="127.0.0.1",
            document=doc,
            user=None,
        )

        filtered = _filter_audit_logs([log1], False, "", "", "2026")
        self.assertEqual(len(filtered), 1)
        # A non-string ip/details value must not raise either.
        log1.ip_address = 12345
        log1.details = None
        self.assertEqual(_filter_audit_logs([log1], False, "", "", "nothing"), [])

    @patch("extractor.rag.core.stream_query_rag")
    def test_stream_query_rag_view(self, mock_stream):
        user = User.objects.create_user(username="stream_tester", password="Password123!")
        self.client.force_login(user)

        def fake_generator(*args, **kwargs):
            yield 'data: {"sources": []}\n\n'
            yield 'data: {"token": "Hello"}\n\n'
            yield 'data: {"done": true}\n\n'

        mock_stream.side_effect = fake_generator

        response = self.client.get(reverse("stream_query_rag") + "?q=TestQuery")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "text/event-stream")
        content = b"".join(response.streaming_content).decode("utf-8")
        self.assertIn("Hello", content)
        self.assertIn('"done": true', content)

    @patch("extractor.tasks.cloud_tasks.enqueue")
    def test_document_retry_pending_document_succeeds(self, mock_enqueue):
        """Verify DocumentRetryView allows restarting documents stuck in PENDING status and resets retry_count."""
        user = User.objects.create_user(username="pending_retry_tester", password="Password123!")
        self.client.force_login(user)
        pending_doc = SourceDocument.objects.create(
            original_filename="pending_stuck.pdf",
            file_hash="pending-hash-123",
            title="Pending Stuck Doc",
            status="PENDING",
            uploaded_by=user,
        )
        response = self.client.post(
            reverse("retry_document", kwargs={"doc_uuid": pending_doc.uuid}),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data.get("status"), "success")
        pending_doc.refresh_from_db()
        self.assertEqual(pending_doc.retry_count, 0)
        mock_enqueue.assert_called_once()

    def test_document_delete_ajax_json_response(self):
        """Verify DocumentDeleteView returns JSON response for AJAX requests."""
        user = User.objects.create_user(username="delete_ajax_tester", password="Password123!")
        self.client.force_login(user)
        doc = SourceDocument.objects.create(
            original_filename="delete_me.pdf",
            file_hash="delete-hash-456",
            title="Delete Me",
            status="FAILED",
            uploaded_by=user,
        )
        response = self.client.post(
            reverse("delete_document", kwargs={"doc_uuid": doc.uuid}),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data.get("status"), "success")
        self.assertIn("deleted successfully", data.get("message", ""))
        self.assertFalse(SourceDocument.objects.filter(uuid=doc.uuid).exists())

    def test_document_cancel_terminal_state_rejected(self):
        """Verify DocumentCancelView rejects cancelling a completed document."""
        user = User.objects.create_user(username="cancel_term_tester", password="Password123!")
        self.client.force_login(user)
        doc = SourceDocument.objects.create(
            original_filename="completed.pdf",
            file_hash="term-hash-123",
            title="Completed Doc",
            status="COMPLETED",
            uploaded_by=user,
        )
        response = self.client.post(
            reverse("cancel_document", kwargs={"doc_uuid": doc.uuid}),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 400)
        data = response.json()
        self.assertIn("Cannot cancel document in terminal state", data.get("error", ""))

    @patch("extractor.views.view_documents.broadcast_status_change")
    def test_document_cancel_inflight_success(self, mock_broadcast):
        """Verify DocumentCancelView cancels an in-flight extracting document."""
        user = User.objects.create_user(username="cancel_inflight_tester", password="Password123!")
        self.client.force_login(user)
        doc = SourceDocument.objects.create(
            original_filename="inflight.pdf",
            file_hash="inflight-hash-123",
            title="Inflight Doc",
            status="EXTRACTING",
            uploaded_by=user,
        )
        response = self.client.post(
            reverse("cancel_document", kwargs={"doc_uuid": doc.uuid}),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data.get("status"), "success")
        mock_broadcast.assert_called_once_with(str(doc.uuid), "FAILED", owner_id=ANY)

    def test_reset_password_confirm_cache_headers(self):
        """Verify reset_password_confirm view has no-cache headers."""
        response = self.client.get(reverse("reset_password_confirm"))
        self.assertEqual(response.status_code, 200)
        cache_control = response.get("Cache-Control", "")
        self.assertIn("no-cache", cache_control)

    def test_document_purge_all_rejects_staff_non_superuser(self):
        """Verify DocumentPurgeAllView rejects staff users who are not superusers with 403."""
        staff_user = User.objects.create_user(
            username="staff_non_super",
            password="Password123!",
            is_staff=True,
            is_superuser=False,
        )
        self.client.force_login(staff_user)
        response = self.client.post(reverse("purge_all_documents"))
        self.assertEqual(response.status_code, 403)

    @patch("extractor.surreal_db.purge_all")
    @patch("extractor.surreal_db.list_documents", return_value=[])
    def test_document_purge_all_allows_superuser(self, mock_list, mock_purge):
        """Verify DocumentPurgeAllView allows superusers to purge."""
        superuser = User.objects.create_superuser(
            username="real_super",
            password="Password123!",
            email="admin@example.com",
        )
        self.client.force_login(superuser)
        response = self.client.post(reverse("purge_all_documents"), {"confirm": "RESET"})
        self.assertEqual(response.status_code, 302)
        mock_purge.assert_called_once()

    @patch("extractor.surreal_db.purge_all")
    @patch("extractor.surreal_db.list_documents", return_value=[])
    def test_document_purge_all_requires_server_side_reset_confirmation(self, mock_list, mock_purge):
        """A bare POST without the RESET confirmation must not wipe any data."""
        superuser = User.objects.create_superuser(
            username="confirm_super",
            password="Password123!",
            email="confirm@example.com",
        )
        self.client.force_login(superuser)
        response = self.client.post(reverse("purge_all_documents"))
        self.assertEqual(response.status_code, 302)
        mock_list.assert_not_called()
        mock_purge.assert_not_called()

    def test_wrap_surreal_doc_provides_get_status_display(self):
        """Verify wrap_surreal_doc attaches get_status_display matching Django choices."""
        from django.test import override_settings

        from extractor.views import wrap_surreal_doc

        doc_dict = {
            "doc_uuid": "mock-uuid-status-123",
            "status": "PENDING",
            "title": "Test Title",
        }
        with override_settings(SURREALDB_OFFLINE=False):
            wrapped = wrap_surreal_doc(doc_dict)
            self.assertIsNotNone(wrapped)
            self.assertTrue(callable(getattr(wrapped, "get_status_display", None)))
            self.assertEqual(wrapped.get_status_display(), "Queued")

            # Test fallback for arbitrary status
            doc_dict["status"] = "CUSTOM_STAGE"
            wrapped_custom = wrap_surreal_doc(doc_dict)
            self.assertEqual(wrapped_custom.get_status_display(), "Custom_Stage")

    def test_document_status_api_status_display(self):
        """Verify DocumentStatusAPIView returns mapped status_display for queued and extracting states."""
        user = User.objects.create_user(username="status_api_tester", password="Password123!")
        self.client.force_login(user)
        SourceDocument.objects.create(
            original_filename="status_test.pdf",
            file_hash="status-hash-123",
            title="Status Test Doc",
            status="EXTRACTING",
            uploaded_by=user,
        )
        response = self.client.get(reverse("document_status_api"))
        self.assertEqual(response.status_code, 200)
        data = response.json()
        doc_entry = next((d for d in data.get("documents", []) if d.get("title") == "Status Test Doc"), None)
        self.assertIsNotNone(doc_entry)
        self.assertEqual(doc_entry.get("status_display"), "OCR & Layout Analysis")

    @patch("django.core.files.storage.default_storage.exists", return_value=True)
    @patch("django.core.files.storage.default_storage.delete", side_effect=OSError("Storage connection dropped"))
    def test_bulk_document_action_delete_retains_on_storage_failure(self, _mock_del, _mock_exists):
        """Verify bulk delete retains document record in database when storage cleanup fails."""
        user = User.objects.create_user(username="bulk_del_fail_tester", password="Password123!")
        self.client.force_login(user)
        doc = SourceDocument.objects.create(
            file="documents/test_fail.pdf",
            original_filename="fail_bulk_delete.pdf",
            file_hash="fail-bulk-hash-789",
            title="Fail Bulk Delete Doc",
            status="COMPLETED",
            uploaded_by=user,
        )
        response = self.client.post(
            reverse("bulk_action"),
            {"action": "delete", "selected_documents": [doc.id]},
        )
        self.assertEqual(response.status_code, 302)
        # Document record must be retained because physical storage deletion failed
        self.assertTrue(SourceDocument.objects.filter(id=doc.id).exists())

    def test_surreal_audit_fallback_document_status_display(self):
        """Verify _get_surreal_audit_document returns fallback SimpleNamespace with get_status_display."""
        from extractor.views.view_audit import _get_surreal_audit_document

        raw_log = {"doc_uuid": "deleted-uuid-12345678"}
        with patch("extractor.surreal_db.get_document", return_value=None):
            fallback_doc = _get_surreal_audit_document(raw_log, {})
            self.assertIsNotNone(fallback_doc)
            self.assertEqual(fallback_doc.status, "DELETED")
            self.assertTrue(callable(getattr(fallback_doc, "get_status_display", None)))
            self.assertEqual(fallback_doc.get_status_display(), "Deleted")


class DashboardFilterRobustnessTest(TestCase):
    """Schema-less SurrealDB fields must not crash dashboard search."""

    def test_filter_dashboard_docs_tolerates_non_string_fields(self):
        from types import SimpleNamespace

        from extractor.views.view_dashboard import _filter_dashboard_docs

        doc = SimpleNamespace(
            title="Report",
            author="Ada",
            language="en",
            document_type="PDF",
            publisher="Pub",
            publication_year=2024,
            doi="10.1/x",
        )
        self.assertEqual(_filter_dashboard_docs([doc], "2024"), [doc])
        self.assertEqual(_filter_dashboard_docs([doc], "ada"), [doc])
        self.assertEqual(_filter_dashboard_docs([doc], "nomatch"), [])


class AuthorizedWrappedDocTest(TestCase):
    """allow_unowned must key off the recorded owner id, not user resolution."""

    def _check(self, uploaded_by_id, allow_unowned=True):
        from types import SimpleNamespace
        from unittest.mock import patch

        from extractor.views import view_common

        request = SimpleNamespace(user=SimpleNamespace(is_authenticated=True, is_staff=False, is_superuser=False, id=1))
        raw = {"doc_uuid": "doc-1", "uploaded_by_id": uploaded_by_id, "title": "Secret"}
        with patch("extractor.views.view_common.surreal_db.get_document", return_value=raw):
            return view_common.get_authorized_wrapped_doc(request, "doc-1", allow_unowned=allow_unowned)

    def test_other_tenants_doc_is_not_treated_as_unowned(self):
        """Regression: an owner id that cannot resolve to a Django user must NOT
        count as 'unowned' — otherwise allow_unowned exposes it to everyone."""
        _raw, _doc, is_authorized, _ = self._check("other-tenant-uuid")
        self.assertFalse(is_authorized)

    def test_genuinely_unowned_doc_still_viewable(self):
        _raw, _doc, is_authorized, _ = self._check(None)
        self.assertTrue(is_authorized)

    def test_owner_doc_viewable(self):
        # Offline actor id is str(user.id) == "1"
        _raw, _doc, is_authorized, _ = self._check("1")
        self.assertTrue(is_authorized)
