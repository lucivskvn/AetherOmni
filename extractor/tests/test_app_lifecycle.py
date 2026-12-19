import os
from unittest.mock import patch

from django.apps import apps
from django.test import TestCase, override_settings


class AsgiWsgiAppConfigTest(TestCase):
    def test_asgi_application_import(self):
        from core.asgi import application as asgi_app

        self.assertIsNotNone(asgi_app)

    def test_wsgi_application_import(self):
        from core.wsgi import application as wsgi_app

        self.assertIsNotNone(wsgi_app)

    @patch.dict(os.environ, {"RUN_MAIN": "", "GUNICORN_WORKER": ""}, clear=False)
    @override_settings(ENABLE_PERIODIC_MAINTENANCE=True)
    @patch("threading.Thread")
    def test_extractor_config_ready_scheduling(self, mock_thread):
        import tempfile

        app_config = apps.get_app_config("extractor")

        # Simulate ready call when not in test or main bypass. The maintenance
        # lock is a real flock held for the process lifetime, so its fixed
        # shared tempdir path makes concurrently running local gate suites
        # fail each other; isolate it per test process instead.
        unique_tmp = tempfile.mkdtemp(prefix="korda-test-lock-")
        with patch("sys.argv", ["manage.py", "runserver"]), patch("tempfile.gettempdir", return_value=unique_tmp):
            app_config.ready()

        self.assertTrue(mock_thread.called)
        # Four periodic threads: the maintenance sweep, the task-identity
        # reaper, the hourly anchor-embedding backfill (B1), and the hourly
        # chunk-embedding sentinel repair sweep (P2-5). Count alone would
        # silently pass if one were swapped for an unrelated thread, so pin
        # the names as well.
        self.assertEqual(mock_thread.call_count, 4)
        thread_names = {call.kwargs.get("name") for call in mock_thread.call_args_list}
        self.assertIn("anchor-embed-backfill", thread_names)
        self.assertIn("chunk-embed-backfill", thread_names)
