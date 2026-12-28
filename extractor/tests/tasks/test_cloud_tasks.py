import json
from unittest.mock import MagicMock, patch

from django.test import TestCase

import extractor.tasks.cloud_tasks as cloud_tasks


class CloudTasksTestCase(TestCase):
    """
    Verifies that the Cloud Tasks client wrapper enqueues tasks correctly,
    falls back to local execution/emulator when necessary, and handles routing.
    """

    @patch("extractor.tasks.cloud_tasks.logger")
    def test_enqueue_local_thread_fallback(self, mock_logger):
        from extractor.models import SourceDocument

        # Local environment (get_gcp_project_details returns None) triggers
        # execution inside a local Thread pool fallback
        with self.settings(DEBUG=True), patch("extractor.tasks.cloud_tasks.get_gcp_project_details") as mock_details:
            mock_details.return_value = {"project_id": None, "region": "us-central1"}

            # Mock the actual target task runner in extractor.tasks
            # to verify it gets invoked inside the fallback thread
            mock_target = MagicMock()
            document = SourceDocument.objects.create(original_filename="local-queued.txt")
            with patch(
                "extractor.tasks.task_handlers.ensure_task_registry", return_value={"process_document": mock_target}
            ):
                cloud_tasks.enqueue("process_document", {"document_id": document.id})

                # Wait for local thread pool execution to complete (bounded poll,
                # not a fixed sleep, so slow CI runners cannot flake the assert)
                import time

                deadline = time.monotonic() + 5
                while not mock_target.called and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(mock_target.called, "local fallback thread did not dispatch the task")

                payload = mock_target.call_args.args[0]
                self.assertEqual(payload["document_id"], document.id)
                self.assertTrue(payload["cloud_task_name"].startswith("local-"))
                document.refresh_from_db()
                self.assertEqual(document.cloud_task_name, payload["cloud_task_name"])

    @patch("extractor.tasks.cloud_tasks.get_gcp_project_details")
    @patch("extractor.tasks.cloud_tasks.tasks_v2.CloudTasksClient")
    @patch("extractor.tasks.cloud_tasks.is_offline", return_value=False)
    def test_enqueue_gcp_cloud_tasks_api(self, mock_offline, mock_client_class, mock_details):
        from extractor.models import SourceDocument

        document = SourceDocument.objects.create(original_filename="queued.txt")
        cloud_tasks._tasks_client = None
        self.addCleanup(setattr, cloud_tasks, "_tasks_client", None)
        mock_details.return_value = {
            "project_id": "my-gcp-project",
            "region": "asia-southeast1",
            "web_service": "korda-web",
            "worker_service": "korda-worker",
        }

        mock_client = MagicMock()
        mock_client_class.return_value = mock_client

        with self.settings(
            DEBUG=False,
            APP_URL="https://my-app.run.app",
            WORKER_URL="https://my-app.run.app/",
            CLOUD_TASKS_SERVICE_ACCOUNT="tasks-invoker@my-gcp-project.iam.gserviceaccount.com",
            GCP_QUEUE_LOCATION="asia-southeast2",
        ):
            cloud_tasks.enqueue("process_document", {"document_id": document.id})

            mock_client.create_task.assert_called_once()
            args, kwargs = mock_client.create_task.call_args
            parent = kwargs.get("parent") or args[0]
            self.assertIn("projects/my-gcp-project/locations/asia-southeast2/queues/", parent)

            task = kwargs.get("task") or args[1]
            self.assertEqual(task.http_request.url, "https://my-app.run.app/internal/tasks/process_document/")
            self.assertEqual(task.http_request.headers["Content-Type"], "application/json")
            self.assertEqual(
                task.http_request.oidc_token.service_account_email,
                "tasks-invoker@my-gcp-project.iam.gserviceaccount.com",
            )
            self.assertEqual(task.http_request.oidc_token.audience, "https://my-app.run.app")
            document.refresh_from_db()
            self.assertEqual(document.cloud_task_name, task.name)

    @patch("extractor.tasks.cloud_tasks.get_gcp_project_details")
    @patch("extractor.tasks.cloud_tasks.tasks_v2.CloudTasksClient")
    @patch("extractor.tasks.cloud_tasks.is_offline", return_value=False)
    def test_maintenance_tasks_do_not_receive_document_task_identity(
        self, mock_offline, mock_client_class, mock_details
    ):
        cloud_tasks._tasks_client = None
        self.addCleanup(setattr, cloud_tasks, "_tasks_client", None)
        mock_details.return_value = {"project_id": "my-gcp-project", "region": "asia-southeast1"}
        mock_client_class.return_value = MagicMock()

        with self.settings(
            DEBUG=False,
            WORKER_URL="https://worker.example.test",
            CLOUD_TASKS_SERVICE_ACCOUNT="tasks@my-gcp-project.iam.gserviceaccount.com",
        ):
            cloud_tasks.enqueue("reap_stale_tasks", {})

        task = mock_client_class.return_value.create_task.call_args.kwargs["task"]
        payload = json.loads(task.http_request.body)
        self.assertNotIn("cloud_task_name", payload)

    @patch("extractor.tasks.cloud_tasks.get_gcp_project_details")
    @patch("extractor.tasks.cloud_tasks.is_offline", return_value=False)
    def test_enqueue_production_rejects_missing_worker_configuration(self, mock_offline, mock_details):
        mock_details.return_value = {"project_id": "my-gcp-project", "region": "asia-southeast1"}

        with (
            self.settings(DEBUG=False, APP_URL="", WORKER_URL=""),
            self.assertRaisesRegex(RuntimeError, "worker URL is not configured"),
        ):
            cloud_tasks.enqueue("process_document", {"document_id": 99})

    @patch("extractor.tasks.cloud_tasks._persist_document_task")
    @patch("extractor.tasks.cloud_tasks.get_tasks_client")
    @patch("extractor.tasks.cloud_tasks.get_gcp_project_details")
    @patch("extractor.tasks.cloud_tasks.is_offline", return_value=False)
    def test_missing_task_identity_fails_before_persistence_or_api_calls(
        self, mock_offline, mock_details, mock_client, mock_persist
    ):
        mock_details.return_value = {"project_id": "my-gcp-project", "region": "asia-southeast1"}
        with (
            self.settings(DEBUG=False, WORKER_URL="https://worker.example.test", CLOUD_TASKS_SERVICE_ACCOUNT=""),
            self.assertRaisesRegex(RuntimeError, "OIDC service account is not configured"),
        ):
            cloud_tasks.enqueue("process_document", {"document_id": 99})
        mock_client.assert_not_called()
        mock_persist.assert_not_called()
