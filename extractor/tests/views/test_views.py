import uuid
from decimal import Decimal
from unittest.mock import patch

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
        self.assertEqual(response.status_code, 503)
        data = response.json()
        self.assertEqual(data["error"], "Service temporarily unavailable.")

    def test_sft_dataset_preview_permission_denied(self):
        other_user = User.objects.create_user(username="other_sft_user", password="Password123!")
        self.client.force_login(other_user)
        response = self.client.get(reverse("sft_dataset_preview", args=[self.doc.uuid]))
        self.assertEqual(response.status_code, 403)
        data = response.json()
        self.assertEqual(data["status"], "error")
        self.assertEqual(data["message"], "Permission denied.")

    def test_sft_dataset_preview_not_found(self):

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
