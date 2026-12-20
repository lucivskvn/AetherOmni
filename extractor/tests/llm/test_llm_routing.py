from unittest.mock import patch

from django.test import SimpleTestCase

from extractor.llm import llm_routing
from extractor.llm.llm_transport import MODEL_GEMINI_FLASH_LITE, MODEL_OPENROUTER_FREE


class DetermineApiRoutingTests(SimpleTestCase):
    """Direct coverage of the auto/OpenRouter/Gemini routing decision."""

    @patch("extractor.llm.llm_routing.get_cheapest_regional_gemini_model", return_value="gemini-cheap")
    def test_auto_vision_selects_cheapest_vision_model(self, mock_cheapest):
        model, use_openrouter = llm_routing.determine_api_routing("auto", True, "key")

        self.assertEqual(model, "gemini-cheap")
        self.assertFalse(use_openrouter)
        mock_cheapest.assert_called_once_with(is_vision=True)

    def test_auto_text_with_openrouter_key_routes_to_free_model(self):
        model, use_openrouter = llm_routing.determine_api_routing("auto", False, "or-key")

        self.assertEqual(model, MODEL_OPENROUTER_FREE)
        self.assertTrue(use_openrouter)

    @patch("extractor.llm.llm_routing.get_cheapest_regional_gemini_model", return_value="gemini-cheap")
    def test_auto_text_without_key_selects_cheapest_gemini(self, mock_cheapest):
        model, use_openrouter = llm_routing.determine_api_routing("auto", False, "")

        self.assertEqual(model, "gemini-cheap")
        self.assertFalse(use_openrouter)
        mock_cheapest.assert_called_once_with(is_vision=False)

    def test_explicit_openrouter_path_uses_openrouter(self):
        model, use_openrouter = llm_routing.determine_api_routing("anthropic/claude-x", False, "")

        self.assertEqual(model, "anthropic/claude-x")
        self.assertTrue(use_openrouter)

    def test_explicit_google_prefixed_and_bare_gemini_stay_on_vertex(self):
        for name in ("google/gemini-3.5-flash", "gemini-3.5-flash-lite"):
            model, use_openrouter = llm_routing.determine_api_routing(name, False, "")
            self.assertEqual(model, name)
            self.assertFalse(use_openrouter)


class ResolveModelNameTests(SimpleTestCase):
    """Settings fallback, prefix strip, and stale-model guard coverage."""

    @patch("extractor.models.SystemSettings.get_or_create_settings")
    def test_empty_model_falls_back_to_configured_setting(self, mock_get_settings):
        mock_get_settings.return_value.selected_model = "gemini-3.5-flash"

        self.assertEqual(llm_routing.resolve_model_name(""), "gemini-3.5-flash")
        self.assertEqual(llm_routing.resolve_model_name(None), "gemini-3.5-flash")

    @patch("extractor.models.SystemSettings.get_or_create_settings", side_effect=RuntimeError("db down"))
    def test_settings_failure_falls_back_to_auto(self, _mock_get_settings):
        self.assertEqual(llm_routing.resolve_model_name(""), "auto")

    def test_google_prefix_is_stripped(self):
        self.assertEqual(llm_routing.resolve_model_name("google/gemini-3.5-flash"), "gemini-3.5-flash")

    def test_known_and_openrouter_models_pass_through(self):
        self.assertEqual(llm_routing.resolve_model_name(MODEL_GEMINI_FLASH_LITE), MODEL_GEMINI_FLASH_LITE)
        self.assertEqual(llm_routing.resolve_model_name("vendor/model-x"), "vendor/model-x")

    @patch("extractor.llm.llm_routing.get_cheapest_regional_gemini_model", return_value="gemini-cheap")
    def test_stale_gemini_model_remaps_to_cheapest(self, mock_cheapest):
        self.assertEqual(llm_routing.resolve_model_name("gemini-9.9-retired"), "gemini-cheap")
        mock_cheapest.assert_called_once_with()
