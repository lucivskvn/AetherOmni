import re
from pathlib import Path
from unittest.mock import MagicMock, patch

import yaml
from django.test import TestCase

from extractor import deployment
from extractor.deployment import (
    check_service_dependencies_health,
    get_gcp_access_token,
    get_gcp_project_details,
    get_service_config,
    get_service_logs,
    run_qa_checks,
    update_service_scale,
)


class DeploymentFunctionsTestCase(TestCase):
    """Verifies internal functions in extractor/deployment.py."""

    def setUp(self):
        # _detect_production_gcp_project caches metadata lookups per process;
        # each test mocks different metadata responses, so start cache-cold.
        deployment._PRODUCTION_GCP_CACHE = None
        super().setUp()

    @patch.dict("os.environ", {"SUPABASE_URL": "file:///tmp", "SUPABASE_PUBLIC_KEY": "test-key"})
    @patch("urllib.request.urlopen")
    def test_dependency_health_rejects_non_http_supabase_url(self, mock_urlopen):
        with patch("extractor.surreal_db.check_health", return_value=True):
            status = check_service_dependencies_health()

        self.assertEqual(status, {"surrealdb": True, "supabase": False})
        mock_urlopen.assert_not_called()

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

    @patch("extractor.deployment.get_gcp_project_details")
    @patch("extractor.deployment.get_gcp_access_token")
    @patch("urllib.request.urlopen")
    def test_get_service_config_api(self, mock_urlopen, mock_get_token, mock_get_details):
        mock_get_details.return_value = {"project_id": "test-project", "region": "asia-southeast1"}
        mock_get_token.return_value = "mock-token"
        mock_resp = MagicMock()
        mock_resp.read.return_value = b'{"kind": "Service", "metadata": {"name": "test-service"}}'
        mock_resp.__enter__.return_value = mock_resp
        mock_urlopen.return_value = mock_resp

        config = get_service_config("test-service")
        self.assertEqual(config["metadata"]["name"], "test-service")

    @patch("extractor.deployment.get_gcp_project_details")
    @patch("extractor.deployment.get_gcp_access_token")
    @patch("subprocess.check_output")
    def test_get_service_config_gcloud(self, mock_check_output, mock_get_token, mock_get_details):
        mock_get_details.return_value = {"project_id": "test-project", "region": "asia-southeast1"}
        mock_get_token.return_value = None
        mock_check_output.return_value = b'{"kind": "Service", "metadata": {"name": "test-service-local"}}'

        config = get_service_config("test-service")
        self.assertEqual(config["metadata"]["name"], "test-service-local")
        mock_check_output.assert_called_once()
        cmd = mock_check_output.call_args[0][0]
        self.assertIn("gcloud", cmd)
        self.assertIn("describe", cmd)

    @patch("extractor.deployment.get_gcp_project_details")
    @patch("extractor.deployment.get_gcp_access_token")
    @patch("extractor.deployment.get_service_config")
    @patch("urllib.request.urlopen")
    def test_update_service_scale_api(self, mock_urlopen, mock_get_config, mock_get_token, mock_get_details):
        mock_get_details.return_value = {"project_id": "test-project", "region": "asia-southeast1"}
        mock_get_token.return_value = "mock-token"
        mock_get_config.return_value = {
            "metadata": {"name": "worker", "uid": "123", "resourceVersion": "abc"},
            "spec": {"template": {"metadata": {"annotations": {}}}},
            "status": {"ready": True},
        }
        mock_resp = MagicMock()
        mock_resp.read.return_value = b'{"status": "success"}'
        mock_resp.__enter__.return_value = mock_resp
        mock_urlopen.return_value = mock_resp

        res = update_service_scale("worker", 1, 5)
        self.assertEqual(res, {"status": "success"})

        # Verify PUT body removed restricted fields
        req = mock_urlopen.call_args[0][0]
        data_sent = req.data.decode("utf-8")
        import json

        config_sent = json.loads(data_sent)
        self.assertNotIn("status", config_sent)
        self.assertNotIn("uid", config_sent["metadata"])
        self.assertEqual(
            config_sent["spec"]["template"]["metadata"]["annotations"]["autoscaling.knative.dev/minScale"], "1"
        )
        self.assertEqual(
            config_sent["spec"]["template"]["metadata"]["annotations"]["autoscaling.knative.dev/maxScale"], "5"
        )

    @patch("extractor.deployment.get_gcp_project_details")
    @patch("extractor.deployment.get_gcp_access_token")
    @patch("extractor.deployment.get_service_config")
    @patch("subprocess.check_output")
    def test_update_service_scale_gcloud(self, mock_check_output, mock_get_config, mock_get_token, mock_get_details):
        mock_get_details.return_value = {"project_id": "test-project", "region": "asia-southeast1"}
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

    @patch("extractor.deployment.get_gcp_project_details")
    @patch("extractor.deployment.get_gcp_access_token")
    @patch("urllib.request.urlopen")
    def test_get_service_logs_api(self, mock_urlopen, mock_get_token, mock_get_details):
        mock_get_details.return_value = {"project_id": "test-project", "region": "asia-southeast1"}
        mock_get_token.return_value = "mock-token"
        mock_resp = MagicMock()
        mock_resp.read.return_value = (
            b'{"entries": [{"timestamp": "2026", "textPayload": "Hello Log", "severity": "INFO"}]}'
        )
        mock_resp.__enter__.return_value = mock_resp
        mock_urlopen.return_value = mock_resp

        logs = get_service_logs("worker")
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0]["message"], "Hello Log")

    @patch("extractor.deployment.get_gcp_project_details")
    @patch("extractor.deployment.get_gcp_access_token")
    @patch("urllib.request.urlopen")
    def test_get_service_logs_orders_the_latest_entry_at_the_bottom(
        self, mock_urlopen, mock_get_token, mock_get_details
    ):
        mock_get_details.return_value = {"project_id": "test-project", "region": "asia-southeast1"}
        mock_get_token.return_value = "mock-token"
        mock_resp = MagicMock()
        mock_resp.read.return_value = (
            b'{"entries": [{"timestamp": "2026-08-12T02:00:01Z", "textPayload": "latest"}, '
            b'{"timestamp": "2026-08-12T02:00:00Z", "textPayload": "earlier"}]}'
        )
        mock_resp.__enter__.return_value = mock_resp
        mock_urlopen.return_value = mock_resp

        logs = get_service_logs("worker")

        self.assertEqual([entry["message"] for entry in logs], ["earlier", "latest"])

    @patch("extractor.deployment._get_service_logs_local")
    @patch("extractor.deployment.get_gcp_project_details")
    @patch("extractor.deployment.get_gcp_access_token")
    @patch("urllib.request.urlopen")
    def test_get_service_logs_gcp_failure_uses_configured_region(
        self, mock_urlopen, mock_get_token, mock_get_details, mock_local_logs
    ):
        mock_get_details.return_value = {"project_id": "test-project", "region": "europe-west1"}
        mock_get_token.return_value = "mock-token"
        mock_urlopen.side_effect = Exception("logging api down")
        mock_local_logs.return_value = []

        get_service_logs("worker")

        mock_local_logs.assert_called_once_with("worker", "test-project", "europe-west1", 50)

    @patch("extractor.deployment.get_gcp_project_details")
    @patch("extractor.deployment.get_gcp_access_token")
    @patch("extractor.deployment._get_service_logs_local")
    @patch("urllib.request.urlopen", side_effect=OSError("logging api down"))
    def test_get_service_logs_gcp_fallback_uses_configured_region(
        self, _urlopen, mock_local, mock_get_token, mock_get_details
    ):
        mock_get_details.return_value = {"project_id": "test-project", "region": "europe-west1"}
        mock_get_token.return_value = "mock-token"
        mock_local.return_value = []

        get_service_logs("worker")

        mock_local.assert_called_once_with("worker", "test-project", "europe-west1", 50)

    @patch("extractor.deployment.get_gcp_project_details")
    @patch("extractor.deployment.get_gcp_access_token")
    @patch("subprocess.check_output")
    def test_get_service_logs_gcloud(self, mock_check_output, mock_get_token, mock_get_details):
        mock_get_details.return_value = {"project_id": "test-project", "region": "asia-southeast1"}
        mock_get_token.return_value = None
        mock_check_output.side_effect = [b'[{"timestamp": "2026", "textPayload": "Local Log", "severity": "INFO"}]']

        logs = get_service_logs("worker")
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0]["message"], "Local Log")

    @patch("subprocess.check_output")
    def test_run_qa_checks(self, mock_check_output):
        mock_check_output.side_effect = [b"ruff check output", b"ruff format output", b"django check output"]
        report = run_qa_checks()
        self.assertIn("✓ [Ruff Linter]", report)
        self.assertIn("✓ [Ruff Formatter]", report)
        self.assertIn("✓ [Django System Check]", report)


class ProductionDeploymentContractTestCase(TestCase):
    """Prevent Cloud Build and Pulumi storage/runtime contract drift."""

    @staticmethod
    def _repo_file(*parts: str) -> str:
        repo_root = Path(__file__).resolve().parents[2]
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

    def test_cloud_build_uses_the_pulumi_managed_bucket_and_runtime_account(self):
        pulumi_program = self._repo_file("infra", "pulumi", "__main__.py")

        self.assertIn('name=f"{project}-media-korda"', pulumi_program)
        self.assertIn('name="GS_BUCKET_NAME", value=media_bucket.name', pulumi_program)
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
        cloudbuild = self._repo_file("infra", "gcp", "cloudbuild.yaml")

        self.assertIn("python3 scripts/verify_gcp_prerequisites.py", cloudbuild)
        self.assertIn('--project="${PROJECT_ID}" --project-number="${PROJECT_NUMBER}"', cloudbuild)
        self.assertIn('--region="${_REGION}" --queue-region="${_QUEUE_REGION}"', cloudbuild)
        preflight = self._repo_file("scripts", "verify_gcp_prerequisites.py")
        self.assertIn('_metadata(project, "storage", "buckets", "describe", bucket)', preflight)
        self.assertIn('_metadata(project, "iam", "service-accounts", "describe", account)', preflight)
        self.assertIn("roles/storage.objectAdmin", preflight)

    def test_web_service_matches_worker_gunicorn_timeout(self):
        """Web keeps the 900s ceiling; the worker must cover the 1740s Cloud
        Tasks dispatch deadline set in cloud_tasks.py, so it runs at 1800s."""
        pulumi_program = self._repo_file("infra", "pulumi", "__main__.py")
        cloudbuild_doc = self._repo_yaml("infra", "gcp", "cloudbuild.yaml")
        service_manifest = self._repo_yaml("infra", "gcp", "service.yaml")
        worker_manifest = self._repo_yaml("infra", "gcp", "service-worker.yaml")

        self.assertEqual(pulumi_program.count('name="GUNICORN_TIMEOUT", value="900"'), 1)
        self.assertEqual(pulumi_program.count('name="GUNICORN_TIMEOUT", value="1800"'), 1)
        self.assertIn('timeout="1800s"', pulumi_program)
        self.assertEqual(self._count_in_yaml(cloudbuild_doc, "GUNICORN_TIMEOUT=900"), 1)
        self.assertEqual(self._count_in_yaml(cloudbuild_doc, "GUNICORN_TIMEOUT=1800"), 1)

        _web_timeout, web_env = self._knative_spec(service_manifest)
        worker_timeout, worker_env = self._knative_spec(worker_manifest)
        self.assertEqual(web_env.get("GUNICORN_TIMEOUT"), "900")
        self.assertEqual(worker_env.get("GUNICORN_TIMEOUT"), "1800")
        self.assertEqual(worker_timeout, 1800)

    def test_pulumi_grants_deployer_preflight_reader_role(self):
        """The Cloud Build trigger identity must be able to run verify_gcp_prerequisites.py.

        Regression: every trigger build failed at validate-prerequisites because
        the default compute service account lacked get/getIamPolicy reads.
        """
        pulumi_program = self._repo_file("infra", "pulumi", "__main__.py")

        self.assertIn('role_id="kordaDeployPreflight"', pulumi_program)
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
            self.assertIn(f'"{permission}"', pulumi_program)
        self.assertIn("-compute@developer.gserviceaccount.com", pulumi_program)
        self.assertIn("korda-deploy-preflight-binding", pulumi_program)

    def test_pulumi_schedules_worker_maintenance_dispatches(self):
        """Scale-to-zero workers cannot run in-process periodic threads, so
        Cloud Scheduler must wake the private worker for reaper/cleanup tasks.

        Regression: reap_stale_tasks and cleanup_expired_documents were
        registered in the task registry but never invoked in production —
        expired documents were never purged and stuck tasks never recovered.
        """
        pulumi_program = self._repo_file("infra", "pulumi", "__main__.py")

        # Bind the schedule names to their task endpoints structurally so a
        # renamed job or swapped handler cannot pass on string presence alone.
        jobs_block = re.search(r"worker_maintenance_jobs\s*=\s*\{(.*?)\n\}", pulumi_program, re.DOTALL)
        self.assertIsNotNone(jobs_block, "worker_maintenance_jobs mapping not found")
        jobs_src = jobs_block.group(1)
        for sched_name, task_name in (
            ("korda-reaper-schedule", "reap_stale_tasks"),
            ("korda-cleanup-schedule", "cleanup_expired_documents"),
        ):
            entry = re.search(rf'"{sched_name}"\s*:\s*\([^)]*?"{task_name}"', jobs_src, re.DOTALL)
            self.assertIsNotNone(entry, f"{sched_name} must dispatch {task_name}")

        # The OIDC audience and dispatch URI must derive from the shared
        # project-number worker URL, not the hash-form service.uri.
        self.assertIn("audience=worker_task_base_url", pulumi_program)
        self.assertIn('uri=f"{worker_task_base_url}/internal/tasks/{task_name}/"', pulumi_program)
        self.assertIn("oidc_token", pulumi_program)
        self.assertIn("task_invoker_account.email", pulumi_program)

        # Transient worker/SurrealDB failures need bounded Scheduler retries;
        # the Cloud Tasks queue retry policy does not apply to direct dispatch.
        self.assertIn("retry_config", pulumi_program)
        self.assertIn("retry_count=3", pulumi_program)
