import os
from unittest.mock import MagicMock, patch

import httpx
from django.test import TestCase

from scripts.ops import init_surreal

_TEST_CONFIG = init_surreal.SurrealInitConfig(
    url="",
    user="root",
    password="test-only",
    namespace="korda",
    database="extractor",
)


class InitSurrealTestCase(TestCase):
    """Direct unit tests for scripts/ops/init_surreal.py functions."""

    @patch("scripts.ops.init_surreal.time.sleep")
    def test_wait_for_surreal_success(self, mock_sleep):
        mock_client = MagicMock(spec=httpx.Client)
        mock_resp = MagicMock(spec=httpx.Response)
        mock_resp.status_code = 200
        mock_client.get.return_value = mock_resp

        ready = init_surreal.wait_for_surreal(mock_client, max_retries=3)
        self.assertTrue(ready)
        self.assertEqual(mock_client.get.call_count, 1)

    @patch("scripts.ops.init_surreal.time.sleep")
    def test_wait_for_surreal_retry_then_success(self, mock_sleep):
        mock_client = MagicMock(spec=httpx.Client)
        mock_resp_fail = MagicMock(spec=httpx.Response)
        mock_resp_fail.status_code = 500
        mock_resp_ok = MagicMock(spec=httpx.Response)
        mock_resp_ok.status_code = 200

        mock_client.get.side_effect = [Exception("Refused"), mock_resp_fail, mock_resp_ok]

        ready = init_surreal.wait_for_surreal(mock_client, max_retries=5)
        self.assertTrue(ready)
        self.assertEqual(mock_client.get.call_count, 3)

    @patch("scripts.ops.init_surreal.time.sleep")
    def test_wait_for_surreal_timeout(self, mock_sleep):
        mock_client = MagicMock(spec=httpx.Client)
        mock_client.get.side_effect = Exception("Refused")

        ready = init_surreal.wait_for_surreal(mock_client, max_retries=3)
        self.assertFalse(ready)
        self.assertEqual(mock_client.get.call_count, 3)

    @patch("pathlib.Path.read_text")
    @patch("pathlib.Path.exists", return_value=True)
    def test_apply_schema_success(self, mock_exists, mock_read_text):
        mock_read_text.return_value = "DEFINE TABLE test;"

        mock_client = MagicMock(spec=httpx.Client)
        mock_resp = MagicMock(spec=httpx.Response)
        mock_resp.status_code = 200
        mock_resp.json.return_value = [{"status": "OK"}]
        mock_client.post.return_value = mock_resp

        init_surreal.apply_schema(mock_client, _TEST_CONFIG)
        # Should be called 3 times now: 1 for Namespace, 1 for DB, 1 for schema SQL
        self.assertEqual(mock_client.post.call_count, 3)

    @patch("pathlib.Path.read_text")
    @patch("pathlib.Path.exists", return_value=True)
    def test_apply_schema_with_errors(self, mock_exists, mock_read_text):
        mock_read_text.return_value = "DEFINE TABLE test; DEFINR TABLE error;"

        mock_client = MagicMock(spec=httpx.Client)
        mock_resp = MagicMock(spec=httpx.Response)
        mock_resp.status_code = 200
        mock_resp.json.return_value = [{"status": "OK"}, {"status": "ERR", "detail": "Syntax error"}]
        mock_client.post.return_value = mock_resp

        with self.assertRaisesRegex(RuntimeError, "schema application failed"):
            init_surreal.apply_schema(mock_client, _TEST_CONFIG)
        self.assertEqual(mock_client.post.call_count, 3)

    @patch.dict(os.environ, {"SURREALDB_OFFLINE": "True"})
    @patch("scripts.ops.init_surreal.httpx.Client")
    def test_main_offline(self, mock_httpx_client):
        # Should return immediately and not initialize httpx client
        init_surreal.main()
        mock_httpx_client.assert_not_called()

    def test_rest_endpoint_requires_tls(self):
        self.assertEqual(
            init_surreal._rest_endpoint("wss://surreal.example.test/rpc", debug=False),
            "https://surreal.example.test",
        )
        self.assertEqual(
            init_surreal._rest_endpoint("wss://surreal.example.test/rpc/", debug=False),
            "https://surreal.example.test",
        )
        with self.assertRaises(ValueError):
            init_surreal._rest_endpoint("ws://localhost:8001/rpc", debug=False)

    def test_rest_endpoint_allows_plaintext_only_in_debug(self):
        # docker-compose serves SurrealDB over http://surrealdb:8000; the
        # bootstrap must still reach it when DJANGO_DEBUG is enabled.
        self.assertEqual(init_surreal._rest_endpoint("http://surrealdb:8000", debug=True), "http://surrealdb:8000")
        self.assertEqual(
            init_surreal._rest_endpoint(
                "ws://surrealdb:8000/rpc",  # nosemgrep: javascript.lang.security.detect-insecure-websocket.detect-insecure-websocket -- Test fixture for the DEBUG-gated ws->http REST conversion; no socket is opened.
                debug=True,
            ),
            "http://surrealdb:8000",
        )
        for url in (
            "http://surrealdb:8000",
            "ws://surrealdb:8000/rpc",  # nosemgrep: javascript.lang.security.detect-insecure-websocket.detect-insecure-websocket -- Fixture asserts plaintext ws:// is rejected outside DEBUG.
        ):
            with self.assertRaises(ValueError):
                init_surreal._rest_endpoint(url, debug=False)

    def test_local_superuser_bootstrap_does_not_log_email(self):
        admin_email = "bootstrap-admin@example.com"

        with self.assertLogs("init_surreal", level="INFO") as logs:
            init_surreal._create_local_superuser_stub(admin_email)

        self.assertNotIn(admin_email, "\n".join(logs.output))

    def test_init_django_admin_has_no_settings_mutation_shim(self):
        # Settings drift is owned by scripts/ops/normalize_system_settings.py as a
        # reviewed preflight; llm_routing.resolve_model_name remaps stale model
        # names at request time, so the boot path must not carry a second,
        # unversioned migration.
        self.assertFalse(hasattr(init_surreal, "_migrate_system_settings"))

    def test_django_project_root_survives_flat_container_layout(self):
        # The Dockerfile copies init_surreal.py flat to /app/, where parents[2]
        # does not exist; the unguarded index raised IndexError on every
        # container boot and killed the admin bootstrap (production logs).
        with patch.object(init_surreal, "__file__", "/app/init_surreal.py"):
            self.assertEqual(init_surreal._django_project_root(), "/app")

    def test_django_project_root_repo_layout(self):
        with patch.object(init_surreal, "__file__", "/home/dev/repo/scripts/ops/init_surreal.py"):
            self.assertEqual(init_surreal._django_project_root(), "/home/dev/repo")
