"""Direct tests for extractor.views.view_upload validation and processing paths."""

from unittest.mock import MagicMock, patch

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import RequestFactory, TestCase
from django.urls import reverse

from extractor.models import SourceDocument
from extractor.views.view_guards import BudgetGateVerdict


class UploadViewTestCase(TestCase):
    """Verifies upload validation, budget gating, dedup, and error hygiene."""

    def setUp(self):
        self.user = User.objects.create_superuser(
            username="uploadadmin", email="uploadadmin@example.com", password="password123"
        )
        self.client.force_login(self.user)

    def test_provenance_raw_write_uses_content_addressed_path(self):
        from extractor.views import view_upload

        blob = MagicMock()
        client = MagicMock()
        client.bucket.return_value.blob.return_value = blob
        written = {}

        def _capture(src, **kwargs):
            written["body"] = src.read()

        # Pin the client-library contract: upload_from_file has no metadata
        # kwarg in google-cloud-storage — passing one is a TypeError the
        # best-effort guard would silently swallow. The mock enforces the real
        # signature so this regression cannot pass silently again.
        import inspect as _inspect

        from google.cloud.storage.blob import Blob as _RealBlob

        real_sig = _inspect.signature(_RealBlob.upload_from_file)
        self.assertNotIn(
            "metadata",
            real_sig.parameters,
            "client library gained a metadata kwarg — this pin and the producer should be re-evaluated",
        )

        def _guarded_upload(src, **kwargs):
            real_sig.bind(MagicMock(), src, **kwargs)  # raises TypeError on unknown kwargs, like the real method
            return _capture(src, **kwargs)

        blob.upload_from_file.side_effect = _guarded_upload
        storage_file = MagicMock()
        storage_file.__enter__ = MagicMock(return_value=type("F", (), {"read": lambda self: b"file-bytes"})())
        storage_file.__exit__ = MagicMock(return_value=False)
        with (
            patch("django.conf.settings.GS_BUCKET_NAME", "korda-media", create=True),
            patch("extractor.gcp.gcs.get_storage_client", return_value=client),
            patch("django.core.files.storage.default_storage.open", return_value=storage_file),
        ):
            view_upload._write_provenance_raw_object(
                "uploads/2026/12/16/x.pdf", "My Paper.pdf", "My Paper", "abcdef1234567890", "user-1"
            )
        object_name = client.bucket.return_value.blob.call_args[0][0]
        self.assertTrue(object_name.startswith("raw/ephemeral/user-1/"), object_name)
        self.assertIn("my-paper-abcdef12", object_name)
        self.assertTrue(object_name.endswith("/My Paper.pdf"), object_name)
        self.assertEqual(blob.metadata, {"title": "My Paper", "sha256": "abcdef1234567890"})

    def test_provenance_raw_write_failure_is_swallowed(self):
        from extractor.views import view_upload

        with (
            patch("django.conf.settings.GS_BUCKET_NAME", "korda-media", create=True),
            patch("extractor.gcp.gcs.get_storage_client", side_effect=RuntimeError("gcs unavailable")),
        ):
            # Must not raise — the upload outcome is independent of the provenance leg.
            view_upload._write_provenance_raw_object("uploads/x/y.pdf", "y.pdf", "Y", "deadbeef", "user-1")

    def test_provenance_raw_write_skipped_without_bucket(self):
        from extractor.views import view_upload

        with (
            patch("django.conf.settings.GS_BUCKET_NAME", "", create=True),
            patch("extractor.gcp.gcs.get_storage_client") as mock_client,
        ):
            view_upload._write_provenance_raw_object("uploads/x/y.pdf", "y.pdf", "Y", "deadbeef", "user-1")
        mock_client.assert_not_called()

    def test_upload_validation_rejects_filename_without_a_title(self):
        from extractor.views.view_upload import _validate_upload_file

        result = _validate_upload_file("---.pdf", 1)

        self.assertEqual(result["status"], "error")
        self.assertIn("meaningful title", result["error"])

    def test_upload_allowlist_accepts_video_extensions(self):
        from extractor.views import ALLOWED_UPLOAD_EXTENSIONS

        for ext in ("mp4", "mov", "m4v", "webm"):
            self.assertIn(ext, ALLOWED_UPLOAD_EXTENSIONS)

    def test_upload_view_post_empty(self):
        response = self.client.post(reverse("upload_document"))
        self.assertEqual(response.status_code, 302)

    def test_upload_batch_aggregate_bytes_cap_rejects_oversized_batches(self):
        """Regression pin: per-file caps alone cannot keep a multi-file POST under
        the Cloud Run ~32MB platform ceiling — the batch dies at the edge with an
        opaque platform 413 before Django can respond. Files passing every
        per-file check yet exceeding the aggregate must be rejected with honest
        messaging before any processing spend.

        The threshold is patched down rather than stubbing sender-side `.size`:
        the test client re-serializes multipart content, so stubbed sizes never
        reach the view — only real measured bytes do. The patched constant moves
        the comparison boundary, not the arithmetic: the sum of measured sizes
        and the rejection path are exercised end-to-end."""
        big1 = SimpleUploadedFile("big1.pdf", b"x" * 8)
        big2 = SimpleUploadedFile("big2.pdf", b"y" * 8)

        with (
            patch("extractor.views.view_upload.MAX_UPLOAD_BATCH_BYTES", 10),
            patch("extractor.views.view_upload._process_single_upload_file") as mock_process,
        ):
            response = self.client.post(reverse("upload_document"), {"file": [big1, big2]})

        self.assertEqual(response.status_code, 302)  # redirect back with the error message
        # Nothing may have been persisted or processed — the rejection precedes all spend.
        self.assertEqual(SourceDocument.objects.count(), 0)
        mock_process.assert_not_called()

    def test_upload_batch_within_aggregate_cap_is_not_rejected_for_size(self):
        """Complement leg: both files of an ordinary batch must REACH processing —
        a 302 alone cannot distinguish normal processing from an over-firing
        aggregate guard, since the rejection redirects identically."""
        small1 = SimpleUploadedFile("small1.txt", b"alpha")
        small2 = SimpleUploadedFile("small2.txt", b"beta")
        with patch(
            "extractor.views.view_upload._process_single_upload_file",
            return_value={"status": "error", "error": "halted"},
        ) as mock_process:
            response = self.client.post(reverse("upload_document"), {"file": [small1, small2]})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(mock_process.call_count, 2)
        processed_names = sorted(c.args[1].name for c in mock_process.call_args_list)
        self.assertEqual(processed_names, ["small1.txt", "small2.txt"])

    def test_upload_processing_error_does_not_leak_internal_exception(self):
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

    def _race_loss_violation(self) -> RuntimeError:
        # Exact engine shape probed on v3.3.x; the view catch path keys on the
        # index name token — renaming the index without the view must fail pins.
        return RuntimeError(
            "SurrealDB query failed: Database index `idx_documents_dedupe` already contains "
            "'race-hash\u001fowner', with record `documents:xyz`"
        )

    def _race_request(self):
        request = RequestFactory().post(reverse("upload_document"))
        request.user = self.user
        return request

    def test_race_loser_resolves_completed_winner_as_cached(self):
        """P2-6: a same-bytes upload losing the insert race to a completed
        winner must resolve to the cached outcome, not a spurious failure."""
        from extractor.views.view_upload import _create_fresh_uploaded_doc

        SourceDocument.objects.create(
            original_filename="winner.txt",
            file_hash="race-hash-completed",
            title="Winner",
            status="COMPLETED",
            uploaded_by=self.user,
        )
        uploaded_file = SimpleUploadedFile("loser.txt", b"same bytes")
        with (
            patch("extractor.surreal_db.create_document", side_effect=self._race_loss_violation()),
            patch("django.core.files.storage.default_storage.delete") as mock_delete,
        ):
            result = _create_fresh_uploaded_doc(self._race_request(), uploaded_file, "race-hash-completed")

        self.assertEqual(result["status"], "cached")
        mock_delete.assert_called_once()

    def test_race_loser_resolves_inflight_winner_as_conflict(self):
        """P2-6: losing the race to a still-processing winner must report the
        in-flight conflict the pre-check would have produced."""
        from extractor.views.view_upload import _create_fresh_uploaded_doc

        SourceDocument.objects.create(
            original_filename="winner.txt",
            file_hash="race-hash-inflight",
            title="Winner",
            status="PENDING",
            uploaded_by=self.user,
        )
        uploaded_file = SimpleUploadedFile("loser.txt", b"same bytes")
        with (
            patch("extractor.surreal_db.create_document", side_effect=self._race_loss_violation()),
            patch("django.core.files.storage.default_storage.delete"),
        ):
            result = _create_fresh_uploaded_doc(self._race_request(), uploaded_file, "race-hash-inflight")

        self.assertEqual(result["status"], "error")
        self.assertIn("already being processed", result["error"])

    def test_race_loser_with_vanished_winner_reports_retryable_conflict(self):
        """P2-6: if the winner row disappears inside the race window the user
        must get an honest retryable error — the index no longer blocks."""
        from extractor.views.view_upload import _create_fresh_uploaded_doc

        uploaded_file = SimpleUploadedFile("loser.txt", b"same bytes")
        with (
            patch("extractor.surreal_db.create_document", side_effect=self._race_loss_violation()),
            patch("django.core.files.storage.default_storage.delete"),
        ):
            result = _create_fresh_uploaded_doc(self._race_request(), uploaded_file, "race-hash-vanished")

        self.assertEqual(result["status"], "error")
        self.assertIn("changed state during upload", result["error"])

    def test_own_row_collision_dispatches_without_blob_delete(self):
        """Round-8: a dedupe collision whose winner is this request's OWN row
        (ambiguous-commit replay) must not delete the backing blob — it backs
        the committed row — and must dispatch the never-enqueued task instead
        of lying that a background worker is already processing it."""
        import uuid as uuid_mod

        from extractor.views.view_upload import _create_fresh_uploaded_doc

        own_uuid = "11111111-2222-3333-4444-555555555555"
        SourceDocument.objects.create(
            uuid=own_uuid,
            original_filename="winner.txt",
            file_hash="race-hash-own",
            title="Winner",
            status="PENDING",
            uploaded_by=self.user,
        )
        uploaded_file = SimpleUploadedFile("loser.txt", b"same bytes")
        with (
            patch("extractor.surreal_db.create_document", side_effect=self._race_loss_violation()),
            patch("django.core.files.storage.default_storage.delete") as mock_delete,
            patch("extractor.tasks.cloud_tasks.enqueue_document_task") as mock_dispatch,
            patch("uuid.uuid4", return_value=uuid_mod.UUID(own_uuid)),
        ):
            result = _create_fresh_uploaded_doc(self._race_request(), uploaded_file, "race-hash-own")

        self.assertEqual(result["status"], "success")
        mock_delete.assert_not_called()
        mock_dispatch.assert_called_once()
        self.assertEqual(mock_dispatch.call_args.kwargs.get("surreal_uuid"), own_uuid)

    def test_foreign_winner_still_deletes_loser_blob(self):
        """The own-row protection must not widen: a collision against a
        DIFFERENT row (genuine concurrent upload) keeps the loser cleanup."""
        from extractor.views.view_upload import _create_fresh_uploaded_doc

        SourceDocument.objects.create(
            uuid="99999999-8888-7777-6666-555555555555",
            original_filename="winner.txt",
            file_hash="race-hash-foreign",
            title="Winner",
            status="PENDING",
            uploaded_by=self.user,
        )
        uploaded_file = SimpleUploadedFile("loser.txt", b"same bytes")
        with (
            patch("extractor.surreal_db.create_document", side_effect=self._race_loss_violation()),
            patch("django.core.files.storage.default_storage.delete") as mock_delete,
        ):
            result = _create_fresh_uploaded_doc(self._race_request(), uploaded_file, "race-hash-foreign")

        self.assertEqual(result["status"], "error")
        self.assertIn("already being processed", result["error"])
        mock_delete.assert_called_once()

    def test_non_dedupe_insert_failure_still_propagates(self):
        """The race catch must only swallow dedupe-index violations — every
        other insert failure keeps the original propagate-and-cleanup path."""
        from extractor.views.view_upload import _create_fresh_uploaded_doc

        uploaded_file = SimpleUploadedFile("loser.txt", b"same bytes")
        with (
            patch("extractor.surreal_db.create_document", side_effect=RuntimeError("connection reset")),
            patch("django.core.files.storage.default_storage.delete"),
            self.assertRaises(RuntimeError),
        ):
            _create_fresh_uploaded_doc(self._race_request(), uploaded_file, "race-hash-other")

    @patch("extractor.views.view_upload.calculate_file_sha256")
    @patch("extractor.tasks.cloud_tasks.enqueue")
    def test_upload_view_post_success(self, mock_enqueue, mock_sha256):
        mock_sha256.return_value = "mock-hash-fresh-upload"
        uploaded_file = SimpleUploadedFile("new_file.txt", b"plain text content")
        with patch("django.db.transaction.on_commit", lambda f: f()):
            response = self.client.post(reverse("upload_document"), {"file": uploaded_file})
            self.assertEqual(response.status_code, 302)
            new_doc = SourceDocument.objects.filter(file_hash="mock-hash-fresh-upload").first()
            self.assertIsNotNone(new_doc)
            self.assertEqual(new_doc.status, "PENDING")
            mock_enqueue.assert_called_once_with(
                "process_document", {"document_id": new_doc.id}, countdown=0, preassigned_task_name=None
            )

    @patch("extractor.views.view_common.consume_distributed_rate_limit_slot")
    @patch(
        "extractor.views.view_common.budget_gate_verdict",
        new=lambda user: BudgetGateVerdict(exceeded=True, unreadable=False),
    )
    def test_upload_view_budget_exceeded_skips_rate_limit(self, mock_rate_limit):
        # Rebound to the atomic verdict seam (BILLING-F3) — the behavioral
        # property is the 302 redirect with the rate limiter untouched.
        uploaded_file = SimpleUploadedFile("budgeted.txt", b"plain text content")
        response = self.client.post(reverse("upload_document"), {"file": uploaded_file})
        self.assertEqual(response.status_code, 302)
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
        mock_enqueue.assert_called_once_with(
            "process_document", {"document_id": copy_doc.id}, countdown=0, preassigned_task_name=None
        )


class ProvenanceSlugBudgetTests(TestCase):
    def test_doc_slug_fits_eventarc_source_id_ceiling_for_worst_case_owner(self):
        """The Eventarc receiver validates the untruncated source id
        "{owner}:{slug}" against a 128-char ceiling and ack-drops overflows,
        so the slug core must shrink to the owner-relative budget: a 36-char
        owner UUID leaves 74 chars of title slug plus the dash and 16-hex hash."""
        import io
        import re

        from extractor.views.view_upload import _write_provenance_raw_object

        owner = "u" * 36
        long_title = "T" * 200
        captured = {}

        class _FakeBlob:
            def __init__(self, name):
                captured["object_name"] = name
                self.metadata = None

            def upload_from_file(self, *_a, **_k):
                return None

        class _FakeBucket:
            def blob(self, name):
                return _FakeBlob(name)

        class _FakeClient:
            def bucket(self, _name):
                return _FakeBucket()

        with (
            self.settings(GS_BUCKET_NAME="bucket"),
            patch("extractor.gcp.gcs.get_storage_client", return_value=_FakeClient()),
            patch("django.core.files.storage.default_storage.open", return_value=io.BytesIO(b"x")),
        ):
            _write_provenance_raw_object("/tmp/x.bin", "orig.bin", long_title, "ab" * 32, owner)

        object_name = captured.get("object_name", "")
        self.assertTrue(object_name, "provenance write never attempted")
        slug = object_name.split("/")[3]
        source_id = f"{owner}:{slug}"
        self.assertLessEqual(len(source_id), 128)
        self.assertRegex(slug, re.compile(r"^t+-[0-9a-f]{16}$"))
        # 74-char core + dash + 16-hex = 91; 36-owner + colon + 91 = 128 exactly.
        self.assertEqual(len(source_id), 128)

    def test_magic_sniff_rejects_misnamed_binary(self):
        # UPLOAD-F3: a renamed executable must never reach storage or the
        # provenance dual-write — extension was the only pre-fix gate.
        from extractor.views.view_upload import _sniff_magic_bytes

        self.assertFalse(_sniff_magic_bytes("pdf", b"MZ\x90\x00 PE-binary-in-disguise\x00\x00"))
        self.assertFalse(_sniff_magic_bytes("xlsx", b"%PDF-1.7 not-a-zip-at-all\x00\x00\x00"))

    def test_magic_sniff_accepts_genuine_signatures(self):
        from extractor.views.view_upload import _sniff_magic_bytes

        self.assertTrue(_sniff_magic_bytes("pdf", b"%PDF-1.7 genuine"))
        self.assertTrue(_sniff_magic_bytes("png", b"\x89PNG\r\n\x1a\n" + b"\x00" * 20))
        self.assertTrue(_sniff_magic_bytes("webp", b"RIFF\x00\x00\x00\x00WEBP" + b"\x00" * 8))
        # Text formats stay extension-gated by design — any bytes are valid text.
        self.assertTrue(_sniff_magic_bytes("txt", b"\x00\x01\x02 binary-ish"))
        self.assertTrue(_sniff_magic_bytes("md", b""))

    def test_magic_sniff_accepts_legacy_quicktime_atoms(self):
        # CodeRabbit #633 thread 2: legacy QuickTime predates the ftyp brand
        # requirement — valid .mov files can open with the media atom itself.
        from extractor.views.view_upload import _sniff_magic_bytes

        for atom in (b"ftyp", b"moov", b"mdat", b"wide", b"free", b"skip"):
            self.assertTrue(_sniff_magic_bytes("mov", b"\x00\x00\x00\x14" + atom + b"\x00" * 8), atom)
        self.assertFalse(_sniff_magic_bytes("mov", b"\x00\x00\x00\x14zzzz" + b"\x00" * 8))
        # mp4 keeps the strict ftyp-only rule — the legacy allowance is mov-only.
        self.assertFalse(_sniff_magic_bytes("mp4", b"\x00\x00\x00\x14moov" + b"\x00" * 8))

    def test_upload_rejected_when_actor_identity_unresolved(self):
        # UPLOAD-F1: a production session that lost supabase_user_id resolves
        # actor "" — writes would land ownerless and cross-tenant visible.
        # The upload must fail closed with honest copy. (Pin shape per
        # CodeRabbit #633 thread 1: the pre-fix version neither authenticated
        # nor used the correct `file` key, so the 302 assertion passed on the
        # login redirect without ever reaching the guard.)
        user = User.objects.create_user(username="guard_reach_user", password="Password123!")
        self.client.force_login(user)
        upload = SimpleUploadedFile("real-doc.pdf", b"%PDF-1.7 genuine-bytes", content_type="application/pdf")
        with patch("extractor.views.view_common.get_request_actor_id", return_value=""):
            response = self.client.post(reverse("upload_document"), {"file": upload})
        self.assertEqual(response.status_code, 302)
        # The guard's specific copy must surface — distinguishing it from the
        # login redirect and the missing-file branch.
        msgs = [str(m) for m in list(response.wsgi_request._messages)] if hasattr(response, "wsgi_request") else []
        self.assertTrue(
            any("sign out and sign in again" in m for m in msgs),
            f"guard copy missing from messages: {msgs}",
        )
        # The document store must carry nothing ownerless from this request.
        from extractor.surreal import surreal_documents

        rows = surreal_documents.list_document_statuses(user_id=None, limit=10)
        self.assertFalse(any(r.get("uploaded_by_id") == "" for r in rows))

    def test_empty_actor_visibility_scope_matches_public_only(self):
        # UPLOAD-F1 read leg: the offline visibility Q for an empty actor must
        # never match ownerless rows — the pre-fix "" = "" binding leaked
        # every ownerless document to any broken session.
        from extractor.surreal.surreal_tenant_scope import document_visibility_q

        ownerless = SourceDocument.objects.create(
            original_filename="ownerless.txt", file_hash="ownerless-hash-pin", status="COMPLETED", uploaded_by=None
        )
        q = document_visibility_q("")
        self.assertFalse(SourceDocument.objects.filter(q).filter(pk=ownerless.pk).exists())
