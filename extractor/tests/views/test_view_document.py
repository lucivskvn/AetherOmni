"""Direct tests for extractor.views.view_document detail, save, and delete flows."""

from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from extractor.models import SourceDocument


class DocumentViewTestCase(TestCase):
    """Verifies document detail rendering, edit-save re-embed enqueue, and delete."""

    def setUp(self):
        self.user = User.objects.create_superuser(
            username="docviewadmin", email="docviewadmin@example.com", password="password123"
        )
        self.client.force_login(self.user)
        self.doc = SourceDocument.objects.create(
            original_filename="sample_test.txt",
            file_hash="mock-hash-abc-docs",
            title="Sample Test Doc",
            status="COMPLETED",
            raw_markdown="Raw Content",
            refined_markdown="Refined Content",
        )

    def test_document_detail_view_get_success(self):
        response = self.client.get(reverse("document_detail", args=[self.doc.uuid]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["document"], self.doc)

    def test_document_detail_owner_gets_can_modify_controls(self):
        """can_modify=True for owner-or-staff: inputs, save, restart, and delete render."""
        response = self.client.get(reverse("document_detail", args=[self.doc.uuid]))
        self.assertEqual(response.status_code, 200)
        self.assertIs(response.context["can_modify"], True)
        html = response.content.decode()
        self.assertIn('id="doc-title-input"', html)
        self.assertIn('id="doc-language-input"', html)
        self.assertIn('id="doc-author-input"', html)
        self.assertIn("btn-save-curation", html)
        self.assertIn('id="delete-document-form"', html)
        self.assertIn("btn-retry-doc", html)
        textarea_open = html.split("<textarea", 1)[1].split(">", 1)[0]
        self.assertNotIn("readonly", textarea_open)

    def test_document_detail_shared_corpus_viewer_gets_read_only_surface(self):
        """AUD-H3 regression pin: a non-owner viewing a shared public document
        must not be offered mutation controls whose submissions the backend
        correctly rejects — metadata renders as text, the textarea is
        read-only, and save/restart/delete are absent."""
        viewer = User.objects.create_user(username="shared_viewer", password="Password123!")
        owner = User.objects.create_user(username="shared_owner", password="Password123!")
        shared_doc = SourceDocument.objects.create(
            original_filename="shared_corpus.txt",
            file_hash="mock-hash-shared-corpus",
            title="Shared Corpus Doc",
            status="COMPLETED",
            raw_markdown="Raw Shared",
            refined_markdown="Refined Shared",
            uploaded_by=owner,
            is_public=True,
        )
        self.client.force_login(viewer)
        response = self.client.get(reverse("document_detail", args=[shared_doc.uuid]))
        self.assertEqual(response.status_code, 200)
        self.assertIs(response.context["can_modify"], False)

        html = response.content.decode()
        # Metadata renders as read-only text, never as editor-form inputs.
        self.assertNotIn('id="doc-title-input"', html)
        self.assertNotIn('id="doc-language-input"', html)
        self.assertNotIn('id="doc-author-input"', html)
        # Save/restart/cancel/delete controls are hidden; view affordances stay.
        self.assertNotIn("btn-save-curation", html)
        self.assertNotIn('id="delete-document-form"', html)
        self.assertNotIn("btn-retry-doc", html)
        self.assertNotIn("btn-cancel-doc", html)
        self.assertIn("btn-copy-markdown", html)
        self.assertIn("btn-fullscreen-toggle", html)
        # The markdown buffer survives as a read-only reading surface.
        textarea_open = html.split("<textarea", 1)[1].split(">", 1)[0]
        self.assertIn("readonly", textarea_open)
        # The editing keyboard hint is accurate by absence for read-only viewers.
        self.assertNotIn('id="editor-keyboard-hint"', html)

    def test_document_detail_shared_corpus_viewer_in_flight_doc_hides_cancel(self):
        """The in-flight cancel control is the one mutation button gated on
        status rather than can_modify alone — pin it explicitly: present for
        the owner, absent for the shared-corpus viewer."""
        viewer = User.objects.create_user(username="inflight_viewer", password="Password123!")
        owner = User.objects.create_user(username="inflight_owner", password="Password123!")
        inflight_shared = SourceDocument.objects.create(
            original_filename="inflight_shared.txt",
            file_hash="mock-hash-inflight-shared",
            title="In-flight Shared Doc",
            status="EXTRACTING",
            uploaded_by=owner,
            is_public=True,
        )
        self.client.force_login(viewer)
        response = self.client.get(reverse("document_detail", args=[inflight_shared.uuid]))
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("btn-cancel-doc", response.content.decode())

        self.client.force_login(owner)
        owner_response = self.client.get(reverse("document_detail", args=[inflight_shared.uuid]))
        self.assertEqual(owner_response.status_code, 200)
        self.assertIn("btn-cancel-doc", owner_response.content.decode())

    def test_document_detail_shared_corpus_viewer_failed_doc_hides_retry(self):
        """The FAILED-card retry control is owner-only as well."""
        viewer = User.objects.create_user(username="failed_viewer", password="Password123!")
        failed_shared = SourceDocument.objects.create(
            original_filename="failed_shared.txt",
            file_hash="mock-hash-failed-shared",
            title="Failed Shared Doc",
            status="FAILED",
            uploaded_by=None,
            is_public=True,
        )
        self.client.force_login(viewer)
        response = self.client.get(reverse("document_detail", args=[failed_shared.uuid]))
        self.assertEqual(response.status_code, 200)
        self.assertIs(response.context["can_modify"], False)
        self.assertNotIn("btn-retry-doc", response.content.decode())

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
            mock_enqueue.assert_called_once()
            enq_args, enq_kwargs = mock_enqueue.call_args
            assert enq_args[0] == "reembed_document"
            assert enq_args[1] == {"document_id": self.doc.id}
            assert enq_kwargs["countdown"] == 0
            # Atomic rotation contract (P2-3): the editor save rotates the task
            # identity inside the requeue CAS; the dispatched delivery must
            # carry exactly the identity the document row now wears.
            preassigned = enq_kwargs["preassigned_task_name"]
            assert preassigned
            assert self.doc.cloud_task_name == preassigned

    def test_document_save_with_stale_base_rejected_as_conflict(self):
        # R9-12: two editors holding the same render-time revision must not
        # silently clobber each other — the first save rotates the task
        # identity, so the second editor's stale base fails the CAS
        # precondition atomically. The rejection copy must disclose both the
        # conflict and the draft preservation honestly.
        with (
            patch("django.db.transaction.on_commit", lambda f: f()),
            patch("extractor.tasks.cloud_tasks.enqueue"),
        ):
            first = self.client.post(
                reverse("save_document", args=[self.doc.uuid]),
                {"refined_markdown": "first editor content", "base_task_name": ""},
            )
            self.assertEqual(first.status_code, 302)
            self.doc.refresh_from_db()
            self.assertEqual(self.doc.refined_markdown, "first editor content")
            rotated = self.doc.cloud_task_name
            self.assertTrue(rotated)
            # Simulate the re-embed completing: the identity persists but the
            # document returns to an editable terminal status. Without this
            # the rejection below would be attributable to the status
            # predicate alone and the pin could not discriminate.
            SourceDocument.objects.filter(pk=self.doc.pk).update(status="COMPLETED", pending_operation="")
            self.doc.refresh_from_db()

            # The concurrent editor still holds the pre-save (empty) base.
            second = self.client.post(
                reverse("save_document", args=[self.doc.uuid]),
                {"refined_markdown": "second editor clobber attempt", "base_task_name": ""},
            )
            self.assertEqual(second.status_code, 302)
            self.doc.refresh_from_db()
            # The stale write must not land: first editor's content survives.
            self.assertEqual(self.doc.refined_markdown, "first editor content")
            msgs = [str(m) for m in second.wsgi_request._messages]
            self.assertTrue(
                any("changed while you were editing" in m and "draft" in m for m in msgs),
                f"no honest conflict message in {msgs}",
            )

    def test_document_save_with_current_base_succeeds(self):
        # The inverse: an editor whose base matches the live identity saves
        # normally — the precondition must not over-reject sequential work.
        with (
            patch("django.db.transaction.on_commit", lambda f: f()),
            patch("extractor.tasks.cloud_tasks.enqueue"),
        ):
            first = self.client.post(
                reverse("save_document", args=[self.doc.uuid]),
                {"refined_markdown": "v1", "base_task_name": ""},
            )
            self.assertEqual(first.status_code, 302)
            self.doc.refresh_from_db()
            rotated = self.doc.cloud_task_name
            SourceDocument.objects.filter(pk=self.doc.pk).update(status="COMPLETED", pending_operation="")

            self.client.post(
                reverse("save_document", args=[self.doc.uuid]),
                {"refined_markdown": "v2", "base_task_name": rotated},
            )
            self.doc.refresh_from_db()
            self.assertEqual(self.doc.refined_markdown, "v2")

    def test_document_save_rejected_when_cancel_requested(self):
        # DOCLIFE-F2: an explicit Stop is terminal-editorial intent. The save
        # payload itself writes cancel_requested=False — without a CAS fence
        # the write would silently clobber the stop marker, flip the document
        # back to PENDING, and burn a paid re-embed the user tried to prevent.
        SourceDocument.objects.filter(pk=self.doc.pk).update(status="FAILED", cancel_requested=True)
        self.doc.refresh_from_db()
        base = self.doc.cloud_task_name or ""
        with (
            patch("django.db.transaction.on_commit", lambda f: f()),
            patch("extractor.tasks.cloud_tasks.enqueue") as mock_enqueue,
        ):
            response = self.client.post(
                reverse("save_document", args=[self.doc.uuid]),
                {"refined_markdown": "resurrection attempt", "base_task_name": base},
            )
            self.assertEqual(response.status_code, 302)
            self.doc.refresh_from_db()
            self.assertEqual(self.doc.refined_markdown, "Refined Content")
            self.assertTrue(self.doc.cancel_requested)
            mock_enqueue.assert_not_called()
            msgs = [str(m) for m in response.wsgi_request._messages]
            self.assertTrue(
                any("stopped and cannot be edited" in m for m in msgs),
                f"no stopped-document message in {msgs}",
            )

    def test_document_save_not_over_rejected_after_retry_clears_cancel(self):
        # Inverse pin: once a retry clears the stop marker, editing resumes —
        # the fence must reject only genuinely-cancelled documents.
        with (
            patch("django.db.transaction.on_commit", lambda f: f()),
            patch("extractor.tasks.cloud_tasks.enqueue"),
        ):
            SourceDocument.objects.filter(pk=self.doc.pk).update(cancel_requested=False)
            response = self.client.post(
                reverse("save_document", args=[self.doc.uuid]),
                {"refined_markdown": "post-retry edit", "base_task_name": ""},
            )
            self.assertEqual(response.status_code, 302)
            self.doc.refresh_from_db()
            self.assertEqual(self.doc.refined_markdown, "post-retry edit")

    def test_document_delete_view_post_success(self):
        doc_to_delete = SourceDocument.objects.create(
            original_filename="delete_me.txt", file_hash="mock-hash-delete", title="Delete Me", status="COMPLETED"
        )
        response = self.client.post(reverse("delete_document", args=[doc_to_delete.uuid]))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(SourceDocument.objects.filter(id=doc_to_delete.pk).count(), 0)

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


class DocumentMutationStoreOutageTests(TestCase):
    """Round-16 APICON-F2: mutation endpoints must translate a knowledge-store
    outage into their own error contract — never a bare 500 HTML page. The
    read paths already rendered 503; the mutation siblings let RuntimeError
    escape, breaking the {error} JSON contract AJAX callers parse."""

    def setUp(self):
        self.user = User.objects.create_superuser(
            username="outageadmin", email="outageadmin@example.com", password="password123"
        )
        self.client.force_login(self.user)
        self.doc = SourceDocument.objects.create(
            original_filename="outage.txt",
            file_hash="outage-hash",
            status="COMPLETED",
        )

    def test_save_post_store_outage_never_bare_500(self):
        # The browser form contract is message+redirect (consistent with the
        # endpoint's other failure surfaces); the critical property is that
        # the outage never escapes as a bare 500.
        with patch(
            "extractor.views.view_document.view_common.get_authorized_wrapped_doc",
            side_effect=RuntimeError("transport down"),
        ):
            response = self.client.post(reverse("save_document", args=[self.doc.uuid]), {"raw_markdown": "x"})
        self.assertEqual(response.status_code, 302)
        self.assertNotEqual(response.status_code, 500)

    def test_save_post_store_outage_ajax_returns_json_error(self):
        with patch(
            "extractor.views.view_document.view_common.get_authorized_wrapped_doc",
            side_effect=RuntimeError("transport down"),
        ):
            response = self.client.post(
                reverse("save_document", args=[self.doc.uuid]),
                {"raw_markdown": "x"},
                HTTP_X_REQUESTED_WITH="XMLHttpRequest",
                HTTP_ACCEPT="application/json",
            )
        self.assertEqual(response.status_code, 503)
        self.assertIn("error", response.json())

    def test_delete_post_store_outage_ajax_returns_json_error(self):
        with patch(
            "extractor.views.view_document.view_common.get_authorized_wrapped_doc",
            side_effect=RuntimeError("transport down"),
        ):
            response = self.client.post(
                reverse("delete_document", args=[self.doc.uuid]),
                HTTP_X_REQUESTED_WITH="XMLHttpRequest",
                HTTP_ACCEPT="application/json",
            )
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response["Content-Type"], "application/json")
        self.assertIn("error", response.json())

    def test_retry_post_store_outage_ajax_returns_json_error(self):
        with patch(
            "extractor.views.view_document_retry.view_common.get_authorized_wrapped_doc",
            side_effect=RuntimeError("transport down"),
        ):
            response = self.client.post(
                reverse("retry_document", args=[self.doc.uuid]),
                HTTP_X_REQUESTED_WITH="XMLHttpRequest",
                HTTP_ACCEPT="application/json",
            )
        self.assertEqual(response.status_code, 503)
        self.assertIn("error", response.json())

    def test_cancel_post_store_outage_ajax_returns_json_error(self):
        with patch(
            "extractor.views.view_document_retry.view_common.get_authorized_wrapped_doc",
            side_effect=RuntimeError("transport down"),
        ):
            response = self.client.post(
                reverse("cancel_document", args=[self.doc.uuid]),
                HTTP_X_REQUESTED_WITH="XMLHttpRequest",
                HTTP_ACCEPT="application/json",
            )
        self.assertEqual(response.status_code, 503)
        self.assertIn("error", response.json())
