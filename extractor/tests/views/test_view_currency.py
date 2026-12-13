from unittest.mock import patch

from django.core.cache import cache
from django.test import RequestFactory, TestCase

from extractor.views.view_currency import (
    _fetch_live_rates_with_fallback,
    format_localized_cost,
    get_locale_currency_details,
)


class CurrencyExchangeTestCase(TestCase):
    """Verifies that USD cost results are dynamically localized based on client context."""

    def setUp(self):
        self.factory = RequestFactory()
        cache.clear()

    def test_browser_locale_detection_idr(self):
        request = self.factory.get("/", HTTP_ACCEPT_LANGUAGE="id-ID,id;q=0.9,en-US;q=0.8")
        # Inject mock rate cache
        cache.set("usd_exchange_rates", {"IDR": 16300.0})

        details = get_locale_currency_details(request)
        self.assertEqual(details["currency_code"], "IDR")
        self.assertEqual(details["symbol"], "Rp ")
        self.assertEqual(details["rate"], 16300.0)

        # Test localized cost format
        formatted = format_localized_cost(0.027, details)
        self.assertIn("Rp 440", formatted)
        self.assertIn("~$0.0270", formatted)

    def test_browser_locale_detection_sar(self):
        request = self.factory.get("/", HTTP_ACCEPT_LANGUAGE="ar-SA,ar;q=0.9,en;q=0.8")
        cache.set("usd_exchange_rates", {"SAR": 3.75})

        details = get_locale_currency_details(request)
        self.assertEqual(details["currency_code"], "SAR")
        self.assertEqual(details["symbol"], "SR ")
        self.assertEqual(details["rate"], 3.75)

    def test_browser_locale_detection_es_ar_not_sar(self):
        # Regression: "es-AR" contains the substring "ar" — naive matching
        # resolved Argentine Spanish users to SAR. Region-aware resolution now
        # maps es-AR to ARS (Argentina), never SAR.
        request = self.factory.get("/", HTTP_ACCEPT_LANGUAGE="es-AR,es;q=0.9,en;q=0.8")
        cache.set("usd_exchange_rates", {"ARS": 1000.0})

        details = get_locale_currency_details(request)
        self.assertEqual(details["currency_code"], "ARS")
        self.assertEqual(details["symbol"], "$")

    def test_browser_locale_detection_gb_region(self):
        request = self.factory.get("/", HTTP_ACCEPT_LANGUAGE="en-GB,en;q=0.9")
        cache.set("usd_exchange_rates", {"GBP": 0.79})

        details = get_locale_currency_details(request)
        self.assertEqual(details["currency_code"], "GBP")
        self.assertEqual(details["symbol"], "£")

    @patch("extractor.http_utils.request_json")
    def test_non_object_json_payload_uses_fallback_rates(self, mock_request_json):
        # Regression: a 200 response carrying valid non-object JSON (null,
        # list, string) escaped as AttributeError on data.get — outside the
        # fallback except tuple — and would 500 currency-rendered views
        # instead of using the cached fallback rates.
        mock_request_json.return_value = ["not", "a", "dict"]
        rates = _fetch_live_rates_with_fallback()
        self.assertIsInstance(rates, dict)
        self.assertIn("USD", rates)
