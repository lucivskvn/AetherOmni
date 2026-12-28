"""Direct tests for extractor.views.view_exports download and preview endpoints."""

import uuid
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse

from extractor.models import SourceDocument


class ExportViewsTestCase(TestCase):
    """Verifies curated ZIP, SFT JSONL, and dataset-preview export surfaces."""

    def setUp(self):
        self.user = User.objects.create_superuser(
            username="exportadmin", email="exportadmin@example.com", password="password123"
        )
        self.client.force_login(self.user)
        self.doc = SourceDocument.objects.create(
            original_filename="sample_test.txt",
            file_hash="mock-hash-abc-exports",
            title="Sample Test Doc",
            status="COMPLETED",
            cost_usd=Decimal("0.05"),
            page_count=2,
            raw_markdown="Raw Content",
            refined_markdown="Refined Content",
        )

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

    @patch("extractor.views.view_exports.generate_curated_zip_bundle")
    def test_partial_export_reports_skipped_rows(self, mock_zip):
        # R9-12: generation silently drops non-completed/unresolvable ids, so
        # selecting N and receiving M<N must be disclosed — the download
        # itself looks successful either way. The warning surfaces on the
        # next render since a file response cannot render page feedback.
        from django.core.cache import cache

        cache.clear()
        mock_zip.return_value = b"fake-zip-data"
        incomplete = SourceDocument.objects.create(
            original_filename="still_processing.pdf",
            file_hash="mock-hash-incomplete",
            title="Still Processing",
            status="EXTRACTING",
        )
        response = self.client.post(reverse("export_zip"), {"selected_documents": [self.doc.pk, incomplete.pk]})
        self.assertEqual(response.status_code, 200)
        msgs = [str(m) for m in response.wsgi_request._messages]
        self.assertTrue(
            any("1 of 2" in m and "skipped" in m for m in msgs),
            f"no skip-disclosure message in {msgs}",
        )

    def _cache(self):
        from django.core.cache import cache

        cache.clear()
        return cache

    @patch("extractor.views.view_exports.generate_curated_zip_bundle")
    def test_global_capacity_rejects_without_burning_quota(self, mock_zip):
        # R11-B1: with both cross-account slots held, the export must be
        # rejected with the capacity message before any rate-limit consumption
        # or generation spend.
        cache = self._cache()
        cache_key = "export_global_slot_{}"
        cache.set(cache_key.format(1), "held-1", 900)
        cache.set(cache_key.format(2), "held-2", 900)
        response = self.client.post(reverse("export_zip"), {"selected_documents": [self.doc.pk]})
        self.assertEqual(response.status_code, 302)
        mock_zip.assert_not_called()
        msgs = [str(m) for m in response.wsgi_request._messages]
        self.assertTrue(any("at capacity" in m for m in msgs), f"no capacity message in {msgs}")

    @patch("extractor.views.view_exports.generate_curated_zip_bundle")
    def test_single_held_slot_still_admits_export(self, mock_zip):
        # R11-B1 inverse discrimination: one occupied slot must not block —
        # the bound is two concurrent exports, not one.
        cache = self._cache()
        cache.set("export_global_slot_1", "held-1", 900)
        mock_zip.return_value = b"fake-zip-data"
        response = self.client.post(reverse("export_zip"), {"selected_documents": [self.doc.pk]})
        self.assertEqual(response.status_code, 200)

    @patch("extractor.views.view_exports.generate_curated_zip_bundle")
    def test_actor_busy_releases_global_slot(self, mock_zip):
        # R11-B1 leak check: when the per-actor lock rejects, the acquired
        # global slot must be released — a leak would degrade the bound to
        # permanent capacity exhaustion after two actor-busy rejections.
        cache = self._cache()
        actor_key = f"export_inflight_{self.user.pk}"
        cache.set(actor_key, "actor-held", 900)
        response = self.client.post(reverse("export_zip"), {"selected_documents": [self.doc.pk]})
        self.assertEqual(response.status_code, 302)
        mock_zip.assert_not_called()
        self.assertIsNone(cache.get("export_global_slot_1"), "global slot leaked past actor-busy rejection")

    @patch("extractor.views.view_exports.generate_curated_zip_bundle")
    def test_actor_lock_throw_releases_global_slot(self, mock_zip):
        # R12-A3: an exception inside the per-actor acquisition (session
        # access fault) must not orphan the global slot until its 900s TTL —
        # capacity would halve per incident otherwise.
        cache = self._cache()
        with (
            patch("extractor.views.view_exports._acquire_export_lock", side_effect=RuntimeError("session fault")),
            self.assertRaises(RuntimeError),
        ):
            self.client.post(reverse("export_zip"), {"selected_documents": [self.doc.pk]})
        mock_zip.assert_not_called()
        self.assertIsNone(cache.get("export_global_slot_1"), "global slot leaked past acquisition throw")
        self.assertIsNone(cache.get("export_global_slot_2"), "global slot leaked past acquisition throw")

    @patch("extractor.views.view_exports.generate_curated_zip_bundle")
    def test_full_export_has_no_skip_warning(self, mock_zip):
        # The inverse: a complete export must not cry partial.
        from django.core.cache import cache

        cache.clear()
        mock_zip.return_value = b"fake-zip-data"
        response = self.client.post(reverse("export_zip"), {"selected_documents": [self.doc.pk]})
        self.assertEqual(response.status_code, 200)
        msgs = [str(m) for m in response.wsgi_request._messages]
        self.assertFalse(any("skipped" in m for m in msgs), f"unexpected skip message in {msgs}")

    @override_settings(DATA_UPLOAD_MAX_NUMBER_FIELDS=2000)
    @patch("extractor.views.view_exports.generate_curated_zip_bundle")
    def test_export_selection_over_1000_rejected_not_truncated(self, mock_zip):
        """G5: selections beyond 1000 must be rejected with the explicit limit
        message — silent truncation would ship partial exports as successful."""
        from django.core.cache import cache

        cache.clear()
        response = self.client.post(reverse("export_zip"), {"selected_documents": [str(i) for i in range(1001)]})
        self.assertEqual(response.status_code, 302)
        mock_zip.assert_not_called()
        msgs = [str(m) for m in response.wsgi_request._messages]
        self.assertTrue(any("1000" in m or "limit" in m.lower() for m in msgs), f"no limit message in {msgs}")

    def test_export_sft_jsonl_empty(self):
        response = self.client.post(reverse("export_sft_jsonl"))
        self.assertEqual(response.status_code, 302)

    @patch("extractor.views.view_exports.generate_curated_zip_bundle")
    def test_curated_value_error_is_shown_verbatim(self, mock_zip):
        from django.contrib.messages import get_messages
        from django.core.cache import cache

        from extractor.documents.export_generators import NO_COMPLETED_DOCS_MSG

        cache.clear()
        mock_zip.side_effect = ValueError(NO_COMPLETED_DOCS_MSG)
        response = self.client.post(reverse("export_zip"), {"selected_documents": [self.doc.pk]})
        self.assertEqual(response.status_code, 302)
        msgs = [str(m) for m in get_messages(response.wsgi_request)]
        self.assertIn(NO_COMPLETED_DOCS_MSG, msgs)

    @patch("extractor.views.view_exports.generate_curated_zip_bundle")
    def test_internal_value_error_is_mapped_to_generic_copy(self, mock_zip):
        # ValueErrors raised deep in the generation path carry internal
        # detail (schema fields, row identifiers) that must not reach the page.
        from django.contrib.messages import get_messages
        from django.core.cache import cache

        from extractor.views import view_exports

        cache.clear()
        mock_zip.side_effect = ValueError("table exam_item row 42 corrupt at field fsrs_stability")
        response = self.client.post(reverse("export_zip"), {"selected_documents": [self.doc.pk]})
        self.assertEqual(response.status_code, 302)
        msgs = [str(m) for m in get_messages(response.wsgi_request)]
        self.assertIn(view_exports.EXPORT_FAILURE_MSG, msgs)
        self.assertNotIn("fsrs_stability", " ".join(msgs))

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
        # Shape consistent with every sibling response in this view; internal
        # ValueError detail never reaches the client.
        self.assertEqual(data["status"], "error")
        self.assertEqual(data["message"], "Service temporarily unavailable.")

    @patch("extractor.views.view_exports.generate_sft_dataset_pairs")
    def test_sft_dataset_preview_curated_value_error_is_client_error(self, mock_pairs):
        """A deterministic contract ValueError (document not COMPLETED) is a
        client-side condition — a 4xx with the consistent error shape, never a
        retryable 503 outage signal."""
        from extractor.documents.export_generators import NO_COMPLETED_DOCS_MSG

        mock_pairs.side_effect = ValueError(NO_COMPLETED_DOCS_MSG)
        response = self.client.get(reverse("sft_dataset_preview", args=[self.doc.uuid]))
        self.assertEqual(response.status_code, 400)
        data = response.json()
        self.assertEqual(data["status"], "error")
        self.assertEqual(data["message"], NO_COMPLETED_DOCS_MSG)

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


class Round18ExportRefundTests(TestCase):
    def test_generation_failure_refunds_rate_limit_windows(self):
        # EXPORT-F4: a generation-stage failure must not burn the user's
        # 1/min quota — no artifact was produced.
        user = User.objects.create_user(username="export_refund_user", password="Password123!")
        self.client.force_login(user)
        with (
            patch(
                "extractor.views.view_exports._acquire_export_locks_or_reject",
                return_value=("slot", "gtok", "ltok", None),
            ),
            patch("extractor.views.view_exports._consume_export_rate_limit", return_value=True),
            patch("extractor.views.view_exports._refund_export_rate_limit") as refund,
            patch("extractor.views.view_exports._release_export_lock"),
            patch("extractor.views.view_exports._kv_lock_release"),
            patch(
                "extractor.documents.export_generators._get_export_docs",
                return_value=[],
            ),
            patch(
                "extractor.views.view_exports.generate_curated_zip_bundle",
                side_effect=RuntimeError("store exploded"),
            ),
        ):
            response = self.client.post(reverse("export_zip"), {"selected_documents": ["doc-1"]})
        self.assertEqual(response.status_code, 302)
        refund.assert_called_once()

    def test_successful_export_does_not_refund(self):
        # The quota correctly stays consumed when an artifact IS produced.
        user = User.objects.create_user(username="export_success_user", password="Password123!")
        self.client.force_login(user)
        with (
            patch(
                "extractor.views.view_exports._acquire_export_locks_or_reject",
                return_value=("slot", "gtok", "ltok", None),
            ),
            patch("extractor.views.view_exports._consume_export_rate_limit", return_value=True),
            patch("extractor.views.view_exports._refund_export_rate_limit") as refund,
            patch("extractor.views.view_exports._release_export_lock"),
            patch("extractor.views.view_exports._kv_lock_release"),
            patch("extractor.documents.export_generators._verify_export_coherence"),
            patch(
                "extractor.documents.export_generators._get_export_docs",
                return_value=[object()],
            ),
            patch(
                "extractor.views.view_exports.generate_curated_zip_bundle",
                return_value=b"zip-bytes",
            ),
        ):
            response = self.client.post(reverse("export_zip"), {"selected_documents": ["doc-1"]})
        self.assertEqual(response.status_code, 200)
        refund.assert_not_called()
