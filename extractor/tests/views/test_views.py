import uuid
from decimal import Decimal
from unittest.mock import MagicMock, patch

from django.conf import settings
from django.contrib.auth.models import User
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse

from extractor.models import SourceDocument, SystemSettings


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
