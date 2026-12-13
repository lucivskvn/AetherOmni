import uuid
from unittest.mock import ANY, MagicMock, patch

from django.contrib.auth.models import User
from django.contrib.messages import get_messages
from django.test import TestCase, override_settings
from django.urls import reverse

from extractor.models import AuditAction, AuditLog, SourceDocument, SystemSettings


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
        "extractor.views.view_document_bulk._delete_single_document",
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

        # +3 vs the no-file baseline: one grouped path COUNT before the batch,
        # one post-batch recount after all rows are gone, and one
        # SystemSettings read for the per-instance CSRF origin cache (the old
        # class-level cache leaked across tests and hid this query).
        with self.assertNumQueries(39):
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
        from extractor.views.view_document_bulk import _get_docs_for_delete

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

    @patch("extractor.views.view_document_retry.broadcast_status_change")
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


class AuthorizedWrappedDocTest(TestCase):
    """allow_public must key off the recorded is_public flag, not user resolution."""

    def _check(self, uploaded_by_id, is_public=False, allow_public=True):
        from types import SimpleNamespace
        from unittest.mock import patch

        from extractor.views import view_common

        request = SimpleNamespace(user=SimpleNamespace(is_authenticated=True, is_staff=False, is_superuser=False, id=1))
        raw = {"doc_uuid": "doc-1", "uploaded_by_id": uploaded_by_id, "is_public": is_public, "title": "Secret"}
        with patch("extractor.surreal_db.get_document", return_value=raw):
            return view_common.get_authorized_wrapped_doc(request, "doc-1", allow_public=allow_public)

    def test_other_tenants_doc_is_not_treated_as_public(self):
        """Regression: an owner id that cannot resolve to a Django user must NOT
        count as 'public' — otherwise allow_public exposes it to everyone."""
        _raw, _doc, is_authorized, _ = self._check("other-tenant-uuid")
        self.assertFalse(is_authorized)

    def test_genuinely_public_doc_still_viewable(self):
        _raw, _doc, is_authorized, _ = self._check(None, is_public=True)
        self.assertTrue(is_authorized)

    def test_unowned_private_doc_denied(self):
        _raw, _doc, is_authorized, _ = self._check(None, is_public=False)
        self.assertFalse(is_authorized)

    def test_owner_doc_viewable(self):
        # Offline actor id is str(user.id) == "1"
        _raw, _doc, is_authorized, _ = self._check("1")
        self.assertTrue(is_authorized)
