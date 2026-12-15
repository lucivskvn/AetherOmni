import os
from unittest.mock import patch

from django.apps import apps
from django.test import TestCase, override_settings


class ExtractorConfigReadyTest(TestCase):
    def setUp(self) -> None:
        self.app_config = apps.get_app_config("extractor")

    @patch.dict(os.environ, {"RUN_MAIN": "true", "GUNICORN_WORKER": ""}, clear=False)
    @override_settings(ENABLE_PERIODIC_MAINTENANCE=True)
    @patch.object(type(apps.get_app_config("extractor")), "_start_periodic_cleanup")
    @patch.object(type(apps.get_app_config("extractor")), "_start_periodic_reaper")
    def test_ready_skips_django_autoreload_parent(self, start_reaper, start_cleanup):
        # sys.argv must not carry the "test" marker or ready() returns at the
        # test-runner bypass before evaluating the RUN_MAIN branch under test.
        with patch("sys.argv", ["manage.py", "runserver"]):
            self.app_config.ready()

        start_reaper.assert_not_called()
        start_cleanup.assert_not_called()

    @patch.dict(os.environ, {"RUN_MAIN": "", "GUNICORN_WORKER": "1"}, clear=False)
    @override_settings(ENABLE_PERIODIC_MAINTENANCE=True)
    @patch.object(type(apps.get_app_config("extractor")), "_start_periodic_cleanup")
    @patch.object(type(apps.get_app_config("extractor")), "_start_periodic_reaper")
    def test_ready_skips_gunicorn_child_worker(self, start_reaper, start_cleanup):
        with patch("sys.argv", ["gunicorn"]):
            self.app_config.ready()

        start_reaper.assert_not_called()
        start_cleanup.assert_not_called()

    @patch.object(type(apps.get_app_config("extractor")), "_start_periodic_cleanup")
    @patch.object(type(apps.get_app_config("extractor")), "_start_periodic_reaper")
    @override_settings(ENABLE_PERIODIC_MAINTENANCE=False)
    def test_ready_skips_web_service(self, start_reaper, start_cleanup):
        self.app_config.ready()

        start_reaper.assert_not_called()
        start_cleanup.assert_not_called()

    def test_extractor_config_shutdown_event(self):
        from extractor.apps import ExtractorConfig

        # Verify ExtractorConfig has a valid shutdown Event
        self.assertFalse(ExtractorConfig._shutdown_event.is_set())
