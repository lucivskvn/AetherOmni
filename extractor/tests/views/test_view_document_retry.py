"""Direct tests for extractor.views.view_document_retry retry/cancel gates."""

from types import SimpleNamespace
from unittest.mock import ANY, patch

from django.contrib.auth.models import User
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from extractor.models import DocumentStatus, SourceDocument
from extractor.task_state import CANCEL_REQUESTED
from extractor.views import view_common, view_document_retry as retry_views

_DOC_UUID = "123e4567-e89b-12d3-a456-426614174000"


def _doc(status, retry_count=0):
    return SimpleNamespace(status=status, retry_count=retry_count)


class RetryStatusLimitsTests(SimpleTestCase):
    """_retry_status_gate: in-flight 409, retry cap 400, restart bypass."""

    def _limits(self, status, retry_count=0, raw_doc=None):
        return retry_views.DocumentRetryView()._retry_status_gate(_doc(status, retry_count), raw_doc)

    def test_completed_is_restartable(self):
        err, code, is_restart, retry_cnt = self._limits(DocumentStatus.COMPLETED, retry_count=9)
        self.assertIsNone(err)
        self.assertIsNone(code)
        self.assertTrue(is_restart)
        self.assertEqual(retry_cnt, 9)

    def test_pending_is_already_queued_conflict(self):
        """A still-queued PENDING document is live work: re-queueing would
        dispatch a second concurrent task on the same document, and the
        requeue's retry-count reset would erase a count no attempt consumed.
        The reaper recovers genuinely lost deliveries instead."""
        err, code, is_restart, _retry_cnt = self._limits(DocumentStatus.PENDING, retry_count=0)
        self.assertIn("already queued", err)
        self.assertEqual(code, 409)
        self.assertFalse(is_restart)

    def test_failed_under_retry_cap_allowed(self):
        err, _code, is_restart, _ = self._limits(DocumentStatus.FAILED, retry_count=2)
        self.assertIsNone(err)
        self.assertFalse(is_restart)

    def test_failed_at_retry_cap_rejected(self):
        err, code, _, _ = self._limits(DocumentStatus.FAILED, retry_count=3)
        self.assertIn("very likely malformed", err)
        self.assertEqual(code, 400)

    def test_failed_at_retry_cap_with_reembed_marker_allowed(self):
        """Re-embed debt is exempt from the extraction retry ceiling: a
        marker-carrying row only ever dispatches the re-embed lane, so the
        ceiling extraction consumed must not strand user edits permanently."""
        raw_doc = {"status": "FAILED", "pending_operation": "reembed", "retry_count": 3}
        err, code, _, _ = self._limits(DocumentStatus.FAILED, retry_count=3, raw_doc=raw_doc)
        self.assertIsNone(err)
        self.assertIsNone(code)

    def test_failed_at_retry_cap_with_cleared_marker_still_rejected(self):
        """Extraction retries remain capped: without the marker the retry
        dispatches full re-extraction, which the ceiling exists to bound."""
        raw_doc = {"status": "FAILED", "pending_operation": "", "retry_count": 3}
        err, code, _, _ = self._limits(DocumentStatus.FAILED, retry_count=3, raw_doc=raw_doc)
        self.assertIn("very likely malformed", err)
        self.assertEqual(code, 400)

    def test_in_flight_statuses_conflict(self):
        for status in (
            DocumentStatus.EXTRACTING,
            DocumentStatus.REFINING,
            DocumentStatus.EMBEDDING,
        ):
            err, code, _, _ = self._limits(status, retry_count=0)
            self.assertIn("currently being processed", err)
            self.assertEqual(code, 409)


class CancelGuardTests(SimpleTestCase):
    """_cancel_guard_response early-exit contract."""

    def _guard(self, raw_doc, doc, *, is_authorized=True, is_ajax=False):
        with (
            patch.object(view_common, "document_not_found_response", return_value="NOT_FOUND") as m_404,
            patch.object(view_common, "error_redirect_response", return_value="ERROR") as m_err,
        ):
            result = retry_views._cancel_guard_response(
                SimpleNamespace(), raw_doc, doc, is_ajax, is_authorized=is_authorized
            )
        return result, m_404, m_err

    def test_missing_raw_doc_returns_not_found(self):
        result, m_404, m_err = self._guard(None, _doc(DocumentStatus.PENDING))
        self.assertEqual(result, "NOT_FOUND")
        m_404.assert_called_once()
        m_err.assert_not_called()

    def test_unauthorized_returns_403(self):
        result, _, m_err = self._guard({"status": "PENDING"}, _doc(DocumentStatus.PENDING), is_authorized=False)
        self.assertEqual(result, "ERROR")
        self.assertEqual(m_err.call_args.kwargs["status"], 403)
        self.assertEqual(m_err.call_args.args[1], retry_views.CANCEL_PERM_DENIED_MSG)

    def test_completed_document_cannot_cancel(self):
        result, _, m_err = self._guard({"status": "COMPLETED"}, _doc(DocumentStatus.COMPLETED))
        self.assertEqual(result, "ERROR")
        self.assertEqual(m_err.call_args.kwargs["status"], 400)
        self.assertIn("terminal state", m_err.call_args.args[1])

    def test_failed_without_cancel_marker_cannot_cancel(self):
        result, _, m_err = self._guard({"status": "FAILED"}, _doc(DocumentStatus.FAILED))
        self.assertEqual(result, "ERROR")
        self.assertEqual(m_err.call_args.kwargs["status"], 400)

    def test_failed_with_cancel_marker_passes_guard(self):
        result, m_404, m_err = self._guard({"status": "FAILED", CANCEL_REQUESTED: True}, _doc(DocumentStatus.FAILED))
        self.assertIsNone(result)
        m_404.assert_not_called()
        m_err.assert_not_called()

    def test_pending_document_passes_guard(self):
        result, _, _ = self._guard({"status": "PENDING"}, _doc(DocumentStatus.PENDING))
        self.assertIsNone(result)


class DocumentCancelViewOutcomeTests(TestCase):
    """Cancel POST race outcome: noop vs success branches."""

    def setUp(self):
        self.user = User.objects.create_user(username="cancel_tester", password="Password123!")
        self.client.force_login(self.user)

    def _authorized(self, final_raw_status="FAILED"):
        return SimpleNamespace(
            raw_doc={
                "status": final_raw_status,
                CANCEL_REQUESTED: True,
                "uploaded_by_id": 1,
            },
            doc=SimpleNamespace(
                status=DocumentStatus.FAILED,
                original_filename="doc.pdf",
                title=None,
            ),
            is_authorized=True,
        )

    def _post_cancel(self, cancelled_doc):
        with (
            patch.object(view_common, "is_ajax_request", return_value=True),
            patch.object(view_common, "get_authorized_wrapped_doc", return_value=self._authorized()),
            patch(
                "extractor.tasks.cloud_tasks.cancel_document_task",
                return_value=cancelled_doc,
            ),
            patch.object(retry_views, "broadcast_status_change"),
            patch.object(view_common, "record_view_audit"),
        ):
            return self.client.post(reverse("cancel_document", args=[_DOC_UUID]))

    def test_lost_race_reports_noop_with_real_status(self):
        response = self._post_cancel({"status": "COMPLETED"})
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["status"], "noop")
        self.assertEqual(body["document_status"], "COMPLETED")

    def test_successful_cancel_returns_success_payload(self):
        response = self._post_cancel({"status": "FAILED"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "success")

    def test_cancel_runtime_error_maps_to_503(self):
        with (
            patch.object(view_common, "is_ajax_request", return_value=True),
            patch.object(view_common, "get_authorized_wrapped_doc", return_value=self._authorized()),
            patch(
                "extractor.tasks.cloud_tasks.cancel_document_task",
                side_effect=RuntimeError("queue down"),
            ),
        ):
            response = self.client.post(reverse("cancel_document", args=[_DOC_UUID]))
        self.assertEqual(response.status_code, 503)


class DocumentRetryViewPostTests(TestCase):
    """End-to-end retry_document POST: state reset, spend preservation, enqueue."""

    @patch("extractor.tasks.cloud_tasks.enqueue")
    def test_document_retry_view(self, mock_enqueue):
        from decimal import Decimal

        from extractor.models import SourceDocument

        user = User.objects.create_user(username="retrytestuser", password="password123")
        self.client.force_login(user)

        doc = SourceDocument.objects.create(
            original_filename="failed_booklet.pdf",
            file_hash="failed-hash",
            status="FAILED",
            cost_usd=Decimal("0.18"),
            input_tokens=1500,
            output_tokens=750,
            error_message="Stage 2 Failure: rate limit reached",
            uploaded_by=user,
            retry_count=0,
        )

        retry_url = reverse("retry_document", kwargs={"doc_uuid": doc.uuid})

        # Simulate standard post request
        response = self.client.post(retry_url)

        # Verify redirection to dashboard, state reset, retry_count increment, and queue re-dispatch
        self.assertEqual(response.status_code, 302)
        doc_refreshed = SourceDocument.objects.get(id=doc.id)
        self.assertEqual(doc_refreshed.status, "PENDING")
        # Spend fields are preserved on retry: the worker accumulates the new
        # run's cost on top, and zeroing would undercount monthly spend (AUD-311).
        self.assertEqual(doc_refreshed.cost_usd, Decimal("0.18"))
        self.assertEqual(doc_refreshed.input_tokens, 1500)
        self.assertEqual(doc_refreshed.output_tokens, 750)
        self.assertEqual(doc_refreshed.error_message, "")
        self.assertEqual(doc_refreshed.retry_count, 1)

        mock_enqueue.assert_called_once()
        args, kwargs = mock_enqueue.call_args
        assert args[0] == "process_document"
        assert args[1] == {"document_id": doc.id}
        assert kwargs["countdown"] == 0
        # Atomic rotation contract (P2-3): the identity dispatched to the queue
        # is the same one the requeue CAS wrote onto the document row — a
        # mismatch reopens the window where a superseded delivery can claim.
        preassigned = kwargs["preassigned_task_name"]
        assert preassigned
        assert doc_refreshed.cloud_task_name == preassigned

    @patch("extractor.tasks.cloud_tasks.enqueue")
    def test_document_retry_limit_exceeded(self, mock_enqueue):
        from decimal import Decimal

        from extractor.models import SourceDocument

        user = User.objects.create_user(username="retrytestuser2", password="password123")
        self.client.force_login(user)

        doc = SourceDocument.objects.create(
            original_filename="failed_booklet.pdf",
            file_hash="failed-hash",
            status="FAILED",
            cost_usd=Decimal("0.18"),
            input_tokens=1500,
            output_tokens=750,
            error_message="Stage 2 Failure: rate limit reached",
            uploaded_by=user,
            retry_count=3,
        )

        retry_url = reverse("retry_document", kwargs={"doc_uuid": doc.uuid})

        response = self.client.post(retry_url)
        self.assertEqual(response.status_code, 302)  # redirects to dashboard with error message

        doc_refreshed = SourceDocument.objects.get(id=doc.id)
        # Should NOT reset or enqueue
        self.assertEqual(doc_refreshed.status, "FAILED")
        self.assertEqual(doc_refreshed.retry_count, 3)
        mock_enqueue.assert_not_called()


class DocumentRetryCancelViewRegressionTests(TestCase):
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

    @patch("extractor.tasks.cloud_tasks.enqueue")
    def test_document_retry_pending_document_conflicts_without_mutation(self, mock_enqueue):
        """A still-queued PENDING document is live work: the retry must 409
        without dispatching a second task and without resetting retry_count —
        the reaper recovers genuinely lost deliveries once the recorded task
        leaves the queue."""
        user = User.objects.create_user(username="pending_retry_tester", password="Password123!")
        self.client.force_login(user)
        pending_doc = SourceDocument.objects.create(
            original_filename="pending_stuck.pdf",
            file_hash="pending-hash-123",
            title="Pending Stuck Doc",
            status="PENDING",
            retry_count=2,
            uploaded_by=user,
        )
        response = self.client.post(
            reverse("retry_document", kwargs={"doc_uuid": pending_doc.uuid}),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 409)
        data = response.json()
        self.assertIn("already queued", data.get("error", ""))
        pending_doc.refresh_from_db()
        self.assertEqual(pending_doc.status, "PENDING")
        self.assertEqual(pending_doc.retry_count, 2)
        mock_enqueue.assert_not_called()

    @patch("extractor.tasks.cloud_tasks.enqueue")
    def test_document_retry_failed_reembed_at_cap_dispatches_reembed_lane(self, mock_enqueue):
        """FAILED+reembed with retry_count at the extraction ceiling must still
        retry: the requeue preserves the marker and dispatches only the
        re-embed task — the ceiling caps extraction retries, and this row never
        re-enters extraction."""
        user = User.objects.create_user(username="reembed_retry_tester", password="Password123!")
        self.client.force_login(user)
        zombie = SourceDocument.objects.create(
            original_filename="edited_zombie.pdf",
            file_hash="zombie-retry-hash",
            title="Edited Zombie Doc",
            status="FAILED",
            pending_operation="reembed",
            retry_count=3,
            uploaded_by=user,
        )
        response = self.client.post(
            reverse("retry_document", kwargs={"doc_uuid": zombie.uuid}),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json().get("status"), "success")
        zombie.refresh_from_db()
        self.assertEqual(zombie.status, "PENDING")
        self.assertEqual(zombie.pending_operation, "reembed")
        mock_enqueue.assert_called_once()
        self.assertEqual(mock_enqueue.call_args.args[0], "reembed_document")

    @patch("extractor.tasks.cloud_tasks.enqueue")
    def test_document_retry_failed_without_marker_at_cap_still_rejected(self, mock_enqueue):
        """Extraction retries remain capped: a FAILED row carrying no re-embed
        marker would dispatch full re-extraction, so the ceiling still bites."""
        user = User.objects.create_user(username="capped_retry_tester", password="Password123!")
        self.client.force_login(user)
        doc = SourceDocument.objects.create(
            original_filename="capped.pdf",
            file_hash="capped-retry-hash",
            status="FAILED",
            retry_count=3,
            uploaded_by=user,
        )
        response = self.client.post(
            reverse("retry_document", kwargs={"doc_uuid": doc.uuid}),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 400)
        doc.refresh_from_db()
        self.assertEqual(doc.status, "FAILED")
        mock_enqueue.assert_not_called()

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
