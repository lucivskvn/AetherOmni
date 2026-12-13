"""Direct tests for extractor.views.view_document_retry retry/cancel gates."""

from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from extractor.models import DocumentStatus
from extractor.task_state import CANCEL_REQUESTED
from extractor.views import view_common, view_document_retry as retry_views

_DOC_UUID = "123e4567-e89b-12d3-a456-426614174000"


def _doc(status, retry_count=0):
    return SimpleNamespace(status=status, retry_count=retry_count)


class RetryStatusLimitsTests(SimpleTestCase):
    """_handle_retry_status_limits: in-flight 409, retry cap 400, restart bypass."""

    def _limits(self, status, retry_count=0):
        return retry_views.DocumentRetryView()._handle_retry_status_limits(_doc(status, retry_count))

    def test_completed_and_pending_are_restartable(self):
        for status in (DocumentStatus.COMPLETED, DocumentStatus.PENDING):
            err, code, is_restart, retry_cnt = self._limits(status, retry_count=9)
            self.assertIsNone(err)
            self.assertIsNone(code)
            self.assertTrue(is_restart)
            self.assertEqual(retry_cnt, 9)

    def test_failed_under_retry_cap_allowed(self):
        err, _code, is_restart, _ = self._limits(DocumentStatus.FAILED, retry_count=2)
        self.assertIsNone(err)
        self.assertFalse(is_restart)

    def test_failed_at_retry_cap_rejected(self):
        err, code, _, _ = self._limits(DocumentStatus.FAILED, retry_count=3)
        self.assertIn("Maximum retry limit", err)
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
