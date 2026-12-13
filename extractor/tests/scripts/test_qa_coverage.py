from django.test import RequestFactory, TestCase

from extractor.context_processors import system_settings
from extractor.models import SystemSettings


class ContextProcessorsTestCase(TestCase):
    """Verifies that the System Settings context processor operates correctly."""

    def test_system_settings_context_processor(self):
        factory = RequestFactory()
        request = factory.get("/")

        # Ensure SystemSettings object is created
        settings_obj = SystemSettings.get_or_create_settings()

        context = system_settings(request)
        self.assertIn("system_settings", context)
        self.assertEqual(context["system_settings"], settings_obj)
        self.assertIn("SUPABASE_URL", context)
        self.assertIn("SUPABASE_PUBLIC_KEY", context)
