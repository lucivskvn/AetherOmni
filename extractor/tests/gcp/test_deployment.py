import ast
from pathlib import Path
from unittest.mock import MagicMock, patch

import yaml
from django.test import TestCase

from extractor.gcp import deployment
from extractor.gcp.controller_checks import (
    check_service_dependencies_health,
)
from extractor.gcp.deployment import (
    get_gcp_access_token,
    get_gcp_project_details,
    get_service_config,
    get_service_logs,
    update_service_scale,
)
from extractor.tests.http_fixtures import json_response, transport_error


class DeploymentFunctionsTestCase(TestCase):
    """Verifies internal functions in extractor/gcp/deployment.py."""

    def setUp(self):
        # _detect_production_gcp_project caches metadata lookups per process;
        # each test mocks different metadata responses, so start cache-cold.
        deployment._PRODUCTION_GCP_CACHE = None
        super().setUp()

    @patch.dict("os.environ", {"SUPABASE_URL": "file:///tmp", "SUPABASE_PUBLIC_KEY": "test-key"})
    @patch("extractor.http_utils.request")
    def test_dependency_health_rejects_non_http_supabase_url(self, mock_request):
        with patch("extractor.gcp.controller_checks.check_health", return_value=True):
            status = check_service_dependencies_health()

        self.assertEqual(status, {"surrealdb": True, "supabase": False})
        mock_request.assert_not_called()

    @patch("os.getenv")
    def test_get_gcp_project_details_env(self, mock_getenv):
        # Env vars exist
        mock_getenv.side_effect = lambda key, default=None: {
            "GCP_PROJECT_ID": "env-project",
            "GCP_REGION": "us-east1",
        }.get(key, default)

        details = get_gcp_project_details()
        self.assertEqual(details["project_id"], "env-project")
        self.assertEqual(details["region"], "us-east1")

    @patch("subprocess.run")
    @patch("os.getenv")
    @patch("urllib.request.urlopen")
    def test_get_gcp_project_details_metadata(self, mock_urlopen, mock_getenv, mock_subproc):
        # Env vars don't exist, metadata server returns project and region
        mock_getenv.side_effect = lambda key, default=None: default
        mock_subproc.return_value = MagicMock(stdout="", returncode=1)

        mock_resp_project = MagicMock()
        mock_resp_project.read.return_value = b"metadata-project"
        mock_resp_project.__enter__.return_value = mock_resp_project

        mock_resp_region = MagicMock()
        mock_resp_region.read.return_value = b"projects/123/regions/us-west2"
        mock_resp_region.__enter__.return_value = mock_resp_region

        mock_resp_number = MagicMock()
        mock_resp_number.read.return_value = b"12345"
        mock_resp_number.__enter__.return_value = mock_resp_number

        mock_urlopen.side_effect = [mock_resp_project, mock_resp_region, mock_resp_number]

        details = get_gcp_project_details()
        self.assertEqual(details["project_id"], "metadata-project")
        self.assertEqual(details["region"], "us-west2")

    @patch("subprocess.run")
    @patch("os.getenv")
    @patch("urllib.request.urlopen")
    def test_get_gcp_project_details_fallback(self, mock_urlopen, mock_getenv, mock_subproc):
        # Env vars don't exist, metadata server fails, gcloud fails
        mock_getenv.side_effect = lambda key, default=None: default
        mock_subproc.return_value = MagicMock(stdout="", returncode=1)
        mock_urlopen.side_effect = OSError("Metadata server offline")

        details = get_gcp_project_details()
        self.assertIsNone(details["project_id"])
        self.assertEqual(details["region"], "asia-southeast1")

    @patch("urllib.request.urlopen")
    def test_get_gcp_access_token_success(self, mock_urlopen):
        mock_resp = MagicMock()
        mock_resp.read.return_value = b'{"access_token": "mock-gcp-oauth-test-token"}'
        mock_resp.__enter__.return_value = mock_resp
        mock_urlopen.return_value = mock_resp

        token = get_gcp_access_token()
        self.assertEqual(token, "mock-gcp-oauth-test-token")

    @patch("urllib.request.urlopen")
    def test_get_gcp_access_token_failure(self, mock_urlopen):
        mock_urlopen.side_effect = Exception("Metadata server offline")
        token = get_gcp_access_token()
        self.assertIsNone(token)

    @patch("extractor.gcp.deployment.get_gcp_project_details")
    @patch("extractor.gcp.deployment.get_gcp_access_token")
    @patch("extractor.http_utils.request")
    def test_get_service_config_api(self, mock_request, mock_get_token, mock_get_details):
        mock_get_details.return_value = {
            "project_id": "test-project",
            "project_number": None,
            "region": "asia-southeast1",
            "web_service": "korda-web",
            "worker_service": "korda-worker",
        }
        mock_get_token.return_value = "mock-token"
        mock_request.return_value = json_response({"kind": "Service", "metadata": {"name": "test-service"}})

        config = get_service_config("test-service")
        self.assertEqual(config["metadata"]["name"], "test-service")

    @patch("extractor.gcp.deployment.get_gcp_project_details")
    @patch("extractor.gcp.deployment.get_gcp_access_token")
    @patch("subprocess.check_output")
    def test_get_service_config_gcloud(self, mock_check_output, mock_get_token, mock_get_details):
        mock_get_details.return_value = {
            "project_id": "test-project",
            "project_number": None,
            "region": "asia-southeast1",
            "web_service": "korda-web",
            "worker_service": "korda-worker",
        }
        mock_get_token.return_value = None
        mock_check_output.return_value = b'{"kind": "Service", "metadata": {"name": "test-service-local"}}'

        config = get_service_config("test-service")
        self.assertEqual(config["metadata"]["name"], "test-service-local")
        mock_check_output.assert_called_once()
        cmd = mock_check_output.call_args[0][0]
        self.assertIn("gcloud", cmd)
        self.assertIn("describe", cmd)

    @patch("extractor.gcp.deployment.get_gcp_project_details")
    @patch("extractor.gcp.deployment.get_gcp_access_token")
    @patch("extractor.gcp.deployment.get_service_config")
    @patch("extractor.http_utils.request")
    def test_update_service_scale_api(self, mock_request, mock_get_config, mock_get_token, mock_get_details):
        mock_get_details.return_value = {
            "project_id": "test-project",
            "project_number": None,
            "region": "asia-southeast1",
            "web_service": "korda-web",
            "worker_service": "korda-worker",
        }
        mock_get_token.return_value = "mock-token"
        mock_request.return_value = json_response({"status": "success"})

        res = update_service_scale("worker", 1, 5)
        self.assertEqual(res, {"status": "success"})

        # The v2 field-masked PATCH contract: the request must carry ONLY the
        # scaling fields — never the full service spec. The v1 PUT this
        # replaces was an unfenced last-writer-wins replace: a deploy train
        # landing in the read→write window was silently reverted (verified
        # live: v1 accepts but ignores resourceVersion; v1 PATCH is 404).
        call = mock_request.call_args
        self.assertEqual(call.args[0] if call.args else call.kwargs.get("method"), "PATCH")
        url = call.kwargs.get("url") or (call.args[1] if len(call.args) > 1 else "")
        self.assertIn("/v2/projects/test-project/locations/asia-southeast1/services/worker", url)
        self.assertIn("updateMask=template.scaling.minInstanceCount,template.scaling.maxInstanceCount", url)
        body = call.kwargs["json_body"]
        self.assertEqual(body, {"template": {"scaling": {"minInstanceCount": 1, "maxInstanceCount": 5}}})
        # Nothing outside the scaling object may ride the mutation.
        self.assertNotIn("metadata", body)
        import json as _json

        self.assertNotIn("image", _json.dumps(body))

    @patch("extractor.gcp.deployment.get_gcp_project_details")
    @patch("extractor.gcp.deployment.get_gcp_access_token")
    @patch("extractor.gcp.deployment.get_service_config")
    @patch("subprocess.check_output")
    def test_update_service_scale_gcloud(self, mock_check_output, mock_get_config, mock_get_token, mock_get_details):
        mock_get_details.return_value = {
            "project_id": "test-project",
            "project_number": None,
            "region": "asia-southeast1",
            "web_service": "korda-web",
            "worker_service": "korda-worker",
        }
        mock_get_token.return_value = None
        mock_get_config.return_value = {
            "metadata": {"name": "worker"},
            "spec": {"template": {"metadata": {"annotations": {}}}},
        }
        mock_check_output.return_value = b"Service updated"

        res = update_service_scale("worker", 0, 3)
        self.assertEqual(res["status"], "success")
        mock_check_output.assert_called_once()
        cmd = mock_check_output.call_args[0][0]
        self.assertIn("--min-instances", cmd)
        self.assertIn("0", cmd)
        self.assertIn("--max-instances", cmd)
        self.assertIn("3", cmd)

    @patch("extractor.gcp.deployment.get_gcp_project_details")
    @patch("extractor.gcp.deployment.get_gcp_access_token")
    @patch("extractor.http_utils.request")
    def test_get_service_logs_api(self, mock_request, mock_get_token, mock_get_details):
        mock_get_details.return_value = {
            "project_id": "test-project",
            "project_number": None,
            "region": "asia-southeast1",
            "web_service": "korda-web",
            "worker_service": "korda-worker",
        }
        mock_get_token.return_value = "mock-token"
        mock_request.return_value = json_response(
            {"entries": [{"timestamp": "2026", "textPayload": "Hello Log", "severity": "INFO"}]}
        )

        logs = get_service_logs("worker")
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0]["message"], "Hello Log")

    @patch("extractor.gcp.deployment.get_gcp_project_details")
    @patch("extractor.gcp.deployment.get_gcp_access_token")
    @patch("extractor.http_utils.request")
    def test_get_service_logs_orders_the_latest_entry_at_the_bottom(
        self, mock_request, mock_get_token, mock_get_details
    ):
        mock_get_details.return_value = {
            "project_id": "test-project",
            "project_number": None,
            "region": "asia-southeast1",
            "web_service": "korda-web",
            "worker_service": "korda-worker",
        }
        mock_get_token.return_value = "mock-token"
        mock_request.return_value = json_response(
            {
                "entries": [
                    {"timestamp": "2026-08-12T02:00:01Z", "textPayload": "latest"},
                    {"timestamp": "2026-08-12T02:00:00Z", "textPayload": "earlier"},
                ]
            }
        )

        logs = get_service_logs("worker")

        self.assertEqual([entry["message"] for entry in logs], ["earlier", "latest"])

    @patch("extractor.gcp.deployment._get_service_logs_local")
    @patch("extractor.gcp.deployment.get_gcp_project_details")
    @patch("extractor.gcp.deployment.get_gcp_access_token")
    @patch("extractor.http_utils.request")
    def test_get_service_logs_gcp_failure_uses_configured_region(
        self, mock_request, mock_get_token, mock_get_details, mock_local_logs
    ):
        mock_get_details.return_value = {
            "project_id": "test-project",
            "project_number": None,
            "region": "europe-west1",
            "web_service": "korda-web",
            "worker_service": "korda-worker",
        }
        mock_get_token.return_value = "mock-token"
        mock_request.side_effect = Exception("logging api down")
        mock_local_logs.return_value = []

        get_service_logs("worker")

        mock_local_logs.assert_called_once_with("worker", "test-project", "europe-west1", 50)

    @patch("extractor.gcp.deployment.get_gcp_project_details")
    @patch("extractor.gcp.deployment.get_gcp_access_token")
    @patch("extractor.gcp.deployment._get_service_logs_local")
    @patch("extractor.http_utils.request", side_effect=transport_error("logging api down"))
    def test_get_service_logs_gcp_fallback_uses_configured_region(
        self, _request, mock_local, mock_get_token, mock_get_details
    ):
        mock_get_details.return_value = {
            "project_id": "test-project",
            "project_number": None,
            "region": "europe-west1",
            "web_service": "korda-web",
            "worker_service": "korda-worker",
        }
        mock_get_token.return_value = "mock-token"
        mock_local.return_value = []

        get_service_logs("worker")

        mock_local.assert_called_once_with("worker", "test-project", "europe-west1", 50)

    @patch("extractor.gcp.deployment.get_gcp_project_details")
    @patch("extractor.gcp.deployment.get_gcp_access_token")
    @patch("subprocess.check_output")
    def test_get_service_logs_gcloud(self, mock_check_output, mock_get_token, mock_get_details):
        mock_get_details.return_value = {
            "project_id": "test-project",
            "project_number": None,
            "region": "asia-southeast1",
            "web_service": "korda-web",
            "worker_service": "korda-worker",
        }
        mock_get_token.return_value = None
        mock_check_output.side_effect = [b'[{"timestamp": "2026", "textPayload": "Local Log", "severity": "INFO"}]']

        logs = get_service_logs("worker")
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0]["message"], "Local Log")


class ProductionDeploymentContractTestCase(TestCase):
    """Prevent Cloud Build and Pulumi storage/runtime contract drift."""

    @staticmethod
    def _repo_file(*parts: str) -> str:
        repo_root = Path(__file__).resolve().parents[3]
        return (repo_root.joinpath(*parts)).read_text(encoding="utf-8")

    @classmethod
    def _repo_yaml(cls, *parts: str):
        return yaml.safe_load(cls._repo_file(*parts))

    @staticmethod
    def _count_in_yaml(node, needle: str) -> int:
        """Count substring occurrences across every scalar in a parsed YAML tree."""
        if isinstance(node, str):
            return node.count(needle)
        if isinstance(node, dict):
            return sum(ProductionDeploymentContractTestCase._count_in_yaml(v, needle) for v in node.values())
        if isinstance(node, list):
            return sum(ProductionDeploymentContractTestCase._count_in_yaml(v, needle) for v in node)
        return 0

    @staticmethod
    def _knative_spec(manifest) -> tuple[object, dict]:
        """Return (timeoutSeconds, {env name: value}) from a Knative Service manifest."""
        spec = manifest["spec"]["template"]["spec"]
        container = spec["containers"][0]
        env = {entry["name"]: entry.get("value") for entry in container.get("env", [])}
        return spec.get("timeoutSeconds"), env

    @classmethod
    def _repo_ast(cls, *parts: str) -> ast.Module:
        return ast.parse(cls._repo_file(*parts), filename="/".join(parts))

    @staticmethod
    def _string_constants(tree: ast.AST) -> set[str]:
        """Every string literal in the tree, including f-string literal segments."""
        return {node.value for node in ast.walk(tree) if isinstance(node, ast.Constant) and isinstance(node.value, str)}

    @staticmethod
    def _name_value_pairs(tree: ast.AST) -> list[tuple[object, object]]:
        """(name, value) pairs from calls carrying both as constant kwargs."""
        pairs: list[tuple[object, object]] = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            kws = {kw.arg: kw.value for kw in node.keywords}
            name_node, value_node = kws.get("name"), kws.get("value")
            if isinstance(name_node, ast.Constant) and isinstance(value_node, ast.Constant):
                pairs.append((name_node.value, value_node.value))
        return pairs

    @staticmethod
    def _assigned_dict(tree: ast.AST, target_name: str) -> ast.Dict | None:
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == target_name for t in node.targets)
                and isinstance(node.value, ast.Dict)
            ):
                return node.value
        return None

    def test_cloud_build_uses_the_pulumi_managed_bucket_and_runtime_account(self):
        pulumi_tree = self._repo_ast("infra", "pulumi", "__main__.py")

        # Bucket name is an f-string; assert on its literal suffix segment.
        self.assertIn("-media-korda", self._string_constants(pulumi_tree))
        # GS_BUCKET_NAME must bind to the Pulumi-managed bucket output.
        env_calls = [
            node
            for node in ast.walk(pulumi_tree)
            if isinstance(node, ast.Call)
            and any(
                kw.arg == "name" and isinstance(kw.value, ast.Constant) and kw.value.value == "GS_BUCKET_NAME"
                for kw in node.keywords
            )
            and any(kw.arg == "value" for kw in node.keywords)
        ]
        self.assertTrue(env_calls, "GS_BUCKET_NAME env binding missing from Pulumi program")

        cloudbuild_doc = self._repo_yaml("infra", "gcp", "cloudbuild.yaml")
        self.assertEqual(self._count_in_yaml(cloudbuild_doc, "GS_BUCKET_NAME=${PROJECT_ID}-media-korda"), 2)
        self.assertEqual(
            self._count_in_yaml(
                cloudbuild_doc, 'RUNTIME_SERVICE_ACCOUNT="korda-runtime@${PROJECT_ID}.iam.gserviceaccount.com"'
            ),
            2,
        )
        self.assertEqual(self._count_in_yaml(cloudbuild_doc, '--service-account="$${RUNTIME_SERVICE_ACCOUNT}"'), 2)

    def test_cloud_build_blocks_deployment_without_bucket_runtime_iam_contract(self):
        cloudbuild_doc = self._repo_yaml("infra", "gcp", "cloudbuild.yaml")
        steps = cloudbuild_doc.get("steps", [])
        validate_step = next((s for s in steps if s.get("id") == "validate-prerequisites"), None)
        self.assertIsNotNone(validate_step, "validate-prerequisites step missing from cloudbuild.yaml")
        script = " ".join(str(validate_step.get("args", [""])[-1]).split())
        for token in (
            "python3",
            "scripts/ops/verify_gcp_prerequisites.py",
            '--project="${PROJECT_ID}"',
            '--project-number="${PROJECT_NUMBER}"',
            '--region="${_REGION}"',
            '--queue-region="${_QUEUE_REGION}"',
        ):
            self.assertIn(token, script)

        preflight_tree = self._repo_ast("scripts", "ops", "verify_gcp_prerequisites.py")
        metadata_calls = [
            tuple(arg.value for arg in node.args[1:] if isinstance(arg, ast.Constant))
            for node in ast.walk(preflight_tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "_metadata"
            and node.args
        ]
        self.assertTrue(
            any(call[:3] == ("storage", "buckets", "describe") for call in metadata_calls),
            "preflight must describe the media bucket",
        )
        self.assertTrue(
            any(call[:3] == ("iam", "service-accounts", "describe") for call in metadata_calls),
            "preflight must describe deployment service accounts",
        )
        self.assertIn("roles/storage.objectAdmin", self._string_constants(preflight_tree))

    def test_cloud_build_sonar_gate_requires_quality_result_not_scan_completion(self):
        """The completion-only `SonarCloud` check must not release deployment early."""
        cloudbuild_doc = self._repo_yaml("infra", "gcp", "cloudbuild.yaml")
        steps = cloudbuild_doc.get("steps", [])
        wait_step = next((s for s in steps if s.get("id") == "wait-for-quality-gate"), None)
        self.assertIsNotNone(wait_step, "wait-for-quality-gate step missing from cloudbuild.yaml")
        script = str(wait_step.get("args", [""])[-1])

        scan_block = script.split("sonar_scan_names = {", 1)[1].split("}", 1)[0]
        quality_block = script.split("sonar_quality_names = {", 1)[1].split("}", 1)[0]
        self.assertIn('"SonarCloud"', scan_block)
        self.assertNotIn('\n            "SonarCloud",', quality_block)
        self.assertIn('"SonarCloud Code Analysis"', quality_block)
        self.assertIn("for item in sonar_quality_runs", script)
        self.assertIn('item.get("conclusion") == "success"', script)
        self.assertNotIn("for item in sonar_runs", script)

    def test_web_service_matches_worker_gunicorn_timeout(self):
        """Web keeps the 900s ceiling; the worker must cover the 1740s Cloud
        Tasks dispatch deadline set in cloud_tasks.py, so it runs at 1800s."""
        pulumi_tree = self._repo_ast("infra", "pulumi", "__main__.py")
        cloudbuild_doc = self._repo_yaml("infra", "gcp", "cloudbuild.yaml")
        service_manifest = self._repo_yaml("infra", "gcp", "service.yaml")
        worker_manifest = self._repo_yaml("infra", "gcp", "service-worker.yaml")

        env_pairs = self._name_value_pairs(pulumi_tree)
        self.assertEqual(env_pairs.count(("GUNICORN_TIMEOUT", "900")), 1)
        self.assertEqual(env_pairs.count(("GUNICORN_TIMEOUT", "1800")), 1)
        self.assertTrue(
            any(
                kw.arg == "timeout" and isinstance(kw.value, ast.Constant) and kw.value.value == "1800s"
                for node in ast.walk(pulumi_tree)
                if isinstance(node, ast.Call)
                for kw in node.keywords
            ),
            'worker sizing must set timeout="1800s"',
        )
        self.assertEqual(self._count_in_yaml(cloudbuild_doc, "GUNICORN_TIMEOUT=900"), 1)
        self.assertEqual(self._count_in_yaml(cloudbuild_doc, "GUNICORN_TIMEOUT=1800"), 1)

        _web_timeout, web_env = self._knative_spec(service_manifest)
        worker_timeout, worker_env = self._knative_spec(worker_manifest)
        self.assertEqual(web_env.get("GUNICORN_TIMEOUT"), "900")
        self.assertEqual(worker_env.get("GUNICORN_TIMEOUT"), "1800")
        self.assertEqual(worker_timeout, 1800)

    def test_worker_concurrency_matches_gunicorn_thread_capacity(self):
        """The worker runs 1 gunicorn worker x 4 threads = 4 request slots.
        Default containerConcurrency (80) admits 20x that into one instance:
        requests beyond capacity pile in behind long-running extractions where
        they cannot migrate to freshly scaled instances, burning their Cloud
        Tasks dispatch deadlines. All three deployment surfaces must pin
        concurrency to the thread capacity so overflow queues at the platform
        layer (which does redistribute) — the same three-way contract shape as
        the memory floor and gunicorn timeout."""
        pulumi_tree = self._repo_ast("infra", "pulumi", "__main__.py")
        cloudbuild_doc = self._repo_yaml("infra", "gcp", "cloudbuild.yaml")
        worker_manifest = self._repo_yaml("infra", "gcp", "service-worker.yaml")

        # Scope to the worker surfaces specifically: an accidental placement on
        # the web sizing or the deploy-web step must not satisfy these assertions.
        def _is_worker_sizing_call(node):
            if not isinstance(node, ast.Call):
                return False
            args = {kw.arg: kw.value for kw in node.keywords}
            timeout = args.get("timeout")
            return isinstance(timeout, ast.Constant) and timeout.value == "1800s"

        worker_sizing_calls = [node for node in ast.walk(pulumi_tree) if _is_worker_sizing_call(node)]
        self.assertTrue(worker_sizing_calls, "worker sizing call not found in pulumi")
        self.assertTrue(
            any(
                kw.arg == "concurrency" and isinstance(kw.value, ast.Constant) and kw.value.value == 4
                for node in worker_sizing_calls
                for kw in node.keywords
            ),
            "worker sizing must set concurrency=4 in pulumi",
        )
        steps = cloudbuild_doc.get("steps", [])
        worker_step = next((s for s in steps if s.get("id") == "deploy-worker"), None)
        self.assertIsNotNone(worker_step, "deploy-worker step missing from cloudbuild.yaml")
        self.assertIn("--concurrency=4", str(worker_step.get("args", "")))

        spec = worker_manifest.get("spec", {}).get("template", {}).get("spec", {})
        self.assertEqual(spec.get("containerConcurrency"), 4)

    def test_web_concurrency_matches_gunicorn_thread_capacity(self):
        """The web service runs 2 gunicorn workers x 4 threads = 8 request slots.
        SSE generation streams pin a thread for their full duration, so the
        platform default (80) would pile up to nine times real capacity into
        one instance behind those streams — the same head-of-line hazard the
        worker contract exists for. All three web deployment surfaces must pin
        concurrency=8."""
        pulumi_tree = self._repo_ast("infra", "pulumi", "__main__.py")
        cloudbuild_doc = self._repo_yaml("infra", "gcp", "cloudbuild.yaml")
        web_manifest = self._repo_yaml("infra", "gcp", "service.yaml")

        # Duck-typed scoping mirroring the worker pin: the web sizing call is
        # the one with memory='1Gi' (worker uses 2Gi).
        def _is_web_sizing_call(node):
            if not isinstance(node, ast.Call):
                return False
            args = {kw.arg: kw.value for kw in node.keywords}
            memory = args.get("memory")
            return isinstance(memory, ast.Constant) and memory.value == "1Gi"

        web_sizing_calls = [node for node in ast.walk(pulumi_tree) if _is_web_sizing_call(node)]
        self.assertTrue(web_sizing_calls, "web sizing call not found in pulumi")
        self.assertTrue(
            any(
                kw.arg == "concurrency" and isinstance(kw.value, ast.Constant) and kw.value.value == 8
                for node in web_sizing_calls
                for kw in node.keywords
            ),
            "web sizing must set concurrency=8 in pulumi",
        )
        steps = cloudbuild_doc.get("steps", [])
        web_step = next((s for s in steps if "deploy korda-web" in str(s.get("args", ""))), None)
        self.assertIsNotNone(web_step, "deploy-web step missing from cloudbuild.yaml")
        self.assertIn("--concurrency=8", str(web_step.get("args", "")))

        spec = web_manifest.get("spec", {}).get("template", {}).get("spec", {})
        self.assertEqual(spec.get("containerConcurrency"), 8)

    def test_pulumi_grants_deployer_preflight_reader_role(self):
        """The Cloud Build trigger identity must be able to run verify_gcp_prerequisites.py.

        Regression: every trigger build failed at validate-prerequisites because
        the default compute service account lacked get/getIamPolicy reads.
        """
        constants = self._string_constants(self._repo_ast("infra", "pulumi", "__main__.py"))

        self.assertIn("kordaDeployPreflight", constants)
        for permission in (
            "storage.buckets.get",
            "storage.buckets.getIamPolicy",
            "iam.serviceAccounts.get",
            "iam.serviceAccounts.getIamPolicy",
            "run.services.get",
            "run.services.getIamPolicy",
            "cloudtasks.queues.get",
            "cloudtasks.queues.getIamPolicy",
        ):
            self.assertIn(permission, constants)
        # f"serviceAccount:{project_info.number}-compute@developer.gserviceaccount.com"
        self.assertIn("-compute@developer.gserviceaccount.com", constants)
        self.assertIn("korda-deploy-preflight-binding", constants)

    def test_pulumi_schedules_worker_maintenance_dispatches(self):
        """Scale-to-zero workers cannot run in-process periodic threads, so
        Cloud Scheduler must wake the private worker for reaper/cleanup tasks.

        Regression: reap_stale_tasks and cleanup_expired_documents were
        registered in the task registry but never invoked in production —
        expired documents were never purged and stuck tasks never recovered.
        """
        pulumi_tree = self._repo_ast("infra", "pulumi", "__main__.py")

        # Resolve the worker_maintenance_jobs dict literal structurally so a
        # renamed job or swapped handler cannot pass on string presence alone.
        jobs_dict = self._assigned_dict(pulumi_tree, "worker_maintenance_jobs")
        self.assertIsNotNone(jobs_dict, "worker_maintenance_jobs mapping not found")
        jobs = {}
        for key, value in zip(jobs_dict.keys, jobs_dict.values, strict=True):
            if isinstance(key, ast.Constant) and isinstance(key.value, str) and isinstance(value, ast.Tuple):
                task_el = value.elts[1] if len(value.elts) > 1 else None
                if isinstance(task_el, ast.Constant):
                    jobs[key.value] = task_el.value
        self.assertEqual(
            jobs,
            {
                "korda-reaper-schedule": "reap_stale_tasks",
                "korda-cleanup-schedule": "cleanup_expired_documents",
            },
        )

        # The OIDC audience must derive from the shared project-number worker
        # URL, and the dispatch URI must embed the task name — assert on the
        # keyword arguments of the scheduler JobHttpTargetArgs call, not
        # source text.
        target_calls = [
            node
            for node in ast.walk(pulumi_tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "JobHttpTargetArgs"
        ]
        self.assertTrue(target_calls, "JobHttpTargetArgs call not found")
        merged = {}
        for call in target_calls:
            merged.update({kw.arg: kw.value for kw in call.keywords})

        oidc_token = merged.get("oidc_token")
        self.assertIsInstance(oidc_token, ast.Call, "oidc_token block missing from scheduler dispatch")
        oidc_kws = {kw.arg: kw.value for kw in oidc_token.keywords}
        audience = oidc_kws.get("audience")
        self.assertIsInstance(audience, ast.Name)
        self.assertEqual(audience.id, "worker_task_base_url")
        account_email = oidc_kws.get("service_account_email")
        self.assertIsInstance(account_email, ast.Attribute)
        self.assertEqual(account_email.attr, "email")
        self.assertIsInstance(account_email.value, ast.Name)
        self.assertEqual(account_email.value.id, "task_invoker_account")

        uri_node = merged.get("uri")
        self.assertIsNotNone(uri_node, "dispatch uri missing")
        uri_segments = [v.value for v in ast.walk(uri_node) if isinstance(v, ast.Constant) and isinstance(v.value, str)]
        self.assertIn("/internal/tasks/", uri_segments)

        # Transient worker/SurrealDB failures need bounded Scheduler retries;
        # the Cloud Tasks queue retry policy does not apply to direct dispatch.
        self.assertTrue(
            any(
                kw.arg == "retry_count" and isinstance(kw.value, ast.Constant) and kw.value.value == 3
                for node in ast.walk(pulumi_tree)
                if isinstance(node, ast.Call)
                for kw in node.keywords
            ),
            "scheduler retry_config must bound retries (retry_count=3)",
        )
