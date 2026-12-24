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
    def test_apply_schema_uses_generous_timeout(self, mock_exists, mock_read_text):
        """Bulk schema application must not inherit the probe-sized client timeout."""
        mock_read_text.return_value = "DEFINE TABLE test;"
        mock_client = MagicMock(spec=httpx.Client)
        mock_resp = MagicMock(spec=httpx.Response)
        mock_resp.status_code = 200
        mock_resp.json.return_value = [{"status": "OK"}]
        mock_client.post.return_value = mock_resp

        init_surreal.apply_schema(mock_client, _TEST_CONFIG)

        schema_calls = [c for c in mock_client.post.call_args_list if c.kwargs.get("content") == b"DEFINE TABLE test;"]
        self.assertEqual(len(schema_calls), 1)
        self.assertGreaterEqual(schema_calls[0].kwargs.get("timeout", 0), 30.0)

    @patch("scripts.ops.init_surreal.time.sleep")
    @patch("scripts.ops.init_surreal.apply_schema")
    @patch("scripts.ops.init_surreal.wait_for_surreal", return_value=True)
    @patch("scripts.ops.init_surreal.httpx.Client")
    @patch("scripts.ops.init_surreal._load_config")
    @patch("scripts.ops.init_surreal.init_django_admin")
    def test_transient_round_failure_logs_warning_not_exception(
        self, mock_admin, mock_config, mock_client_cls, mock_wait, mock_apply, mock_sleep
    ):
        """A round-1 failure absorbed by round-2 retry must not emit ERROR+traceback noise."""
        mock_config.return_value = init_surreal.SurrealInitConfig(
            url="ws://localhost:18000",
            user="root",
            password="test-only",
            namespace="korda",
            database="extractor",
            debug=True,
        )
        mock_apply.side_effect = [httpx.ReadTimeout("cold engine"), None]
        # The suite runs with SURREALDB_OFFLINE=True for Django isolation, but
        # main() honors it as a skip signal — the round loop only runs online.
        env = {"SURREAL_INIT_MAX_ROUNDS": "3", "SURREALDB_OFFLINE": "false"}
        with patch.dict(os.environ, env):
            with patch("scripts.ops.init_surreal.logger") as mock_logger:
                init_surreal.main()
            mock_logger.exception.assert_not_called()
            warning_texts = " ".join(str(c.args[0]) for c in mock_logger.warning.call_args_list if c.args)
            self.assertIn("transiently", warning_texts)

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

        def _post_side_effect(url, content=None, headers=None, timeout=None):
            # The DEFINE pre-legs answer healthy envelopes; only the schema
            # leg carries the ERR statement this test exercises (round-14
            # OPS-F5 made the pre-legs envelope-strict, so an undifferentiated
            # mock would now die in the wrong leg).
            resp = MagicMock(spec=httpx.Response)
            resp.status_code = 200
            if content == b"DEFINE TABLE test; DEFINR TABLE error;":
                resp.json.return_value = [{"status": "OK"}, {"status": "ERR", "detail": "Syntax error"}]
            else:
                resp.json.return_value = [{"status": "OK"}]
            return resp

        mock_client.post.side_effect = _post_side_effect

        with self.assertRaisesRegex(RuntimeError, "schema application failed"):
            init_surreal.apply_schema(mock_client, _TEST_CONFIG)
        self.assertEqual(mock_client.post.call_count, 3)

    @patch("pathlib.Path.read_text")
    @patch("pathlib.Path.exists", return_value=True)
    def test_define_prelegs_are_idempotent(self, mock_exists, mock_read_text):
        """Production regression pin: in steady state the namespace/database
        already exist, and plain DEFINE answers ERR 'already exists' — the
        success end-state. Envelope strictness without IF NOT EXISTS aborted
        every production pod's bootstrap in the round-14 incident."""
        mock_read_text.return_value = "DEFINE TABLE test;"

        mock_client = MagicMock(spec=httpx.Client)
        mock_resp = MagicMock(spec=httpx.Response)
        mock_resp.status_code = 200
        mock_resp.json.return_value = [{"status": "OK", "result": None}]
        mock_client.post.return_value = mock_resp

        init_surreal.apply_schema(mock_client, _TEST_CONFIG)

        bodies = [(call.kwargs.get("content") or b"").decode() for call in mock_client.post.call_args_list[:2]]
        self.assertIn("IF NOT EXISTS", bodies[0])
        self.assertIn("IF NOT EXISTS", bodies[1])

    @patch("pathlib.Path.read_text")
    @patch("pathlib.Path.exists", return_value=True)
    def test_define_preleg_err_envelope_rejected(self, mock_exists, mock_read_text):
        """OPS-F5 pin: an ERR inside a DEFINE pre-leg's HTTP-200 envelope must
        abort the bootstrap — HTTP status alone is never evidence of success."""
        mock_read_text.return_value = "DEFINE TABLE test;"

        mock_client = MagicMock(spec=httpx.Client)
        mock_resp = MagicMock(spec=httpx.Response)
        mock_resp.status_code = 200
        mock_resp.json.return_value = [{"status": "ERR", "detail": "permission denied", "result": None}]
        mock_client.post.return_value = mock_resp

        with self.assertRaisesRegex(RuntimeError, "DEFINE NAMESPACE rejected"):
            init_surreal.apply_schema(mock_client, _TEST_CONFIG)

    @patch("pathlib.Path.read_text")
    @patch("pathlib.Path.exists", return_value=True)
    def test_define_preleg_http_error_rejected(self, mock_exists, mock_read_text):
        """A non-2xx on the DEFINE pre-leg must raise through raise_for_status."""
        mock_read_text.return_value = "DEFINE TABLE test;"

        mock_client = MagicMock(spec=httpx.Client)
        mock_resp = MagicMock(spec=httpx.Response)
        mock_resp.status_code = 403
        mock_resp.raise_for_status.side_effect = httpx.HTTPStatusError(
            "forbidden", request=MagicMock(), response=mock_resp
        )
        mock_client.post.return_value = mock_resp

        with self.assertRaises(httpx.HTTPStatusError):
            init_surreal.apply_schema(mock_client, _TEST_CONFIG)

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

    def test_init_logging_config_keeps_bootstrap_evidence_visible(self):
        """OPS-1: the init_surreal logger must route through a dedicated handler
        whose level admits INFO outside testing — root/console sit at WARNING in
        production, and sharing them re-silences schema-bootstrap evidence."""
        from django.conf import settings

        loggers = settings.LOGGING["loggers"]
        handlers = settings.LOGGING["handlers"]
        entry = loggers.get("init_surreal")
        self.assertIsNotNone(entry)
        self.assertEqual(entry["handlers"], ["init_console"])
        self.assertFalse(entry["propagate"])
        self.assertIn("init_console", handlers)
        # The pinned levels must admit INFO whenever tests are not running;
        # TESTING-only elevation to ERROR matches the suite noise discipline.
        self.assertNotEqual(entry["level"], "WARNING")
        self.assertNotEqual(handlers["init_console"]["level"], "WARNING")

    def test_schema_bootstrap_runs_before_admin_provisioning(self):
        """OPS-2: deployment-critical schema adoption must not serialize behind
        the Django-dependent provisioning path (cold provisioning took 41s in
        production; a hang there previously gated schema adoption silently)."""
        calls = []
        with (
            patch("scripts.ops.init_surreal._run_schema_bootstrap", side_effect=lambda: calls.append("schema")),
            patch("scripts.ops.init_surreal.init_django_admin", side_effect=lambda: calls.append("admin")),
            patch.dict(os.environ, {"SURREALDB_OFFLINE": "false"}),
        ):
            init_surreal.main()
        self.assertEqual(calls, ["schema", "admin"])

    def test_schema_failure_cannot_gate_admin_provisioning(self):
        with (
            patch("scripts.ops.init_surreal._run_schema_bootstrap", side_effect=RuntimeError("engine down")),
            patch("scripts.ops.init_surreal.init_django_admin") as mock_admin,
            patch.dict(os.environ, {"SURREALDB_OFFLINE": "false"}),
        ):
            init_surreal.main()
        mock_admin.assert_called_once()

    def test_offline_mode_skips_schema_but_still_provisions_admin(self):
        with (
            patch("scripts.ops.init_surreal._run_schema_bootstrap") as mock_schema,
            patch("scripts.ops.init_surreal.init_django_admin") as mock_admin,
            patch.dict(os.environ, {"SURREALDB_OFFLINE": "true"}),
        ):
            init_surreal.main()
        mock_schema.assert_not_called()
        mock_admin.assert_called_once()
