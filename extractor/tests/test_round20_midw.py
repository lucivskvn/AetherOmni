"""Round-20 MIDW/DIVERGE regression pins.

MIDW-F1: XHR detection is presence-based — spend-gated lanes mark with the
lane-specific value 'fetch', and value-equality against XMLHttpRequest
misrouted them into redirects fetch() silently follows into login HTML.
MIDW-F2: model resolution fails closed in production (governance pin).
MIDW-F4: CSRF origin hydration fails closed to () for ANY exception class.
DIVERGE-F2: offline update legs preserve caller-supplied updated_at.
"""

from unittest import mock

from django.test import RequestFactory, SimpleTestCase, TestCase


class Round20XhrPresencePin(SimpleTestCase):
    def test_is_ajax_request_presence_based(self):
        from extractor.views.view_common import is_ajax_request

        rf = RequestFactory()
        # The spend-gated lanes deliberately mark with 'fetch' — equality
        # against XMLHttpRequest misclassified exactly these requests.
        req = rf.get("/rag-search/", HTTP_X_REQUESTED_WITH="fetch")
        self.assertTrue(is_ajax_request(req))
        req2 = rf.get("/x/", HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertTrue(is_ajax_request(req2))
        # Bare navigation carries no marker.
        req3 = rf.get("/x/")
        self.assertFalse(is_ajax_request(req3))


class Round20ModelFailClosedPin(TestCase):
    def test_gateway_model_resolution_reraises_in_production_shape(self):
        """A settings-read failure must propagate, not silently re-route to 'auto'."""
        from extractor.llm import llm_routing

        with (
            mock.patch(
                "extractor.models.SystemSettings.get_or_create_settings", side_effect=RuntimeError("store outage")
            ),
            mock.patch("extractor.surreal.surreal_offline_store.is_offline", return_value=False),
            self.assertRaises(RuntimeError),
        ):
            llm_routing.resolve_model_name(None)

    def test_rag_model_resolution_reraises_in_production_shape(self):
        from extractor.rag.core import get_selected_rag_model

        with (
            mock.patch(
                "extractor.models.SystemSettings.get_or_create_settings", side_effect=RuntimeError("malformed payload")
            ),
            mock.patch("extractor.surreal.surreal_offline_store.is_offline", return_value=False),
            self.assertRaises(RuntimeError),
        ):
            get_selected_rag_model()


class Round20CsrfHydrationPin(SimpleTestCase):
    def test_arbitrary_exception_fails_closed_to_empty(self):
        import concurrent.futures

        from core.middleware import _load_db_origins_tuple

        with mock.patch(
            "extractor.models.SystemSettings.get_or_create_settings",
            side_effect=concurrent.futures.CancelledError("loop shutdown"),
        ):
            self.assertEqual(_load_db_origins_tuple(), ())


class Round20OfflineDirectionPin(TestCase):
    def test_rag_model_resolution_falls_back_offline_only(self):
        """Offline keeps the permissive fallback — the fail-closed is production-scoped."""
        from extractor.rag.core import get_selected_rag_model

        with (
            mock.patch(
                "extractor.models.SystemSettings.get_or_create_settings",
                side_effect=RuntimeError("offline db weirdness"),
            ),
            mock.patch("extractor.surreal.surreal_offline_store.is_offline", return_value=True),
        ):
            self.assertEqual(get_selected_rag_model(), "auto")


class Round20UpdatedAtPin(TestCase):
    def test_offline_update_preserves_caller_updated_at(self):
        """DIVERGE-F2: restore/replay stamping must survive the offline update leg."""
        import datetime

        from django.contrib.auth import get_user_model
        from django.utils import timezone

        from extractor.models import SourceDocument
        from extractor.surreal import surreal_documents

        user = get_user_model().objects.create_user(username="round20-u1")
        doc = SourceDocument.objects.create(title="t", file_hash="h-round20", status="COMPLETED", uploaded_by=user)
        stamped = timezone.now() - datetime.timedelta(days=30)
        surreal_documents.update_document(str(doc.uuid), {"updated_at": stamped})
        doc.refresh_from_db()
        # The preserved stamp survives within seconds of the caller's value;
        # a clobbering implementation rewrites to ~now, 30 days away.
        self.assertLess(abs((doc.updated_at - stamped).total_seconds()), 5)
