"""Round-8 audit remediation pins: deploy-injected settings contracts (M7),
service-name knob unification (M8), phantom config knobs (L11), and the
Eventarc bucket fail-closed posture (L7)."""

import json
import os
from unittest.mock import MagicMock, patch

from django.conf import settings
from django.core.management import call_command
from django.test import RequestFactory, TestCase, override_settings

from extractor.gcp import deployment, eventarc_gcs


class InjectedSettingsDefinitionTests(TestCase):
    """Env vars injected by cloudbuild.yaml/service manifests/Pulumi must be
    defined in core/settings.py — a getattr-fallback-only read makes injected
    configuration silently dead (AGENTS.md infrastructure contract)."""

    def test_eventarc_service_account_is_defined(self):
        self.assertTrue(hasattr(settings, "EVENTARC_SERVICE_ACCOUNT"))

    def test_backup_bucket_name_is_defined(self):
        self.assertTrue(hasattr(settings, "BACKUP_BUCKET_NAME"))

    def test_backup_bucket_definition_mirrors_env_injection(self):
        # The definition contract is that the settings surface reflects the
        # injected environment — asserting a literal "" would break whenever
        # the ambient shell exports the var (CodeRabbit PRRT_kwDOTRHqtc7H1Gc7).
        self.assertEqual(settings.BACKUP_BUCKET_NAME, os.getenv("BACKUP_BUCKET_NAME", ""))

    def test_surreal_rpc_timeout_seconds_is_defined(self):
        self.assertEqual(settings.SURREAL_RPC_TIMEOUT_SECONDS, int(os.getenv("SURREAL_RPC_TIMEOUT_SECONDS", "60")))

    def test_user_memory_ttl_days_is_defined(self):
        self.assertTrue(hasattr(settings, "USER_MEMORY_TTL_DAYS"))

    def test_gemini_embedding_cost_per_1m_is_defined(self):
        self.assertTrue(hasattr(settings, "GEMINI_EMBEDDING_COST_PER_1M"))

    def test_tolerant_int_env_falls_back_on_garbage(self):
        # Import-time strict int() would convert a config typo into a startup
        # crash — the tolerant helper must degrade to the default instead.
        from core.settings import _tolerant_int_env

        with patch.dict(os.environ, {"USER_MEMORY_TTL_DAYS": "not-a-number"}):
            self.assertEqual(_tolerant_int_env("USER_MEMORY_TTL_DAYS", 180), 180)
        with patch.dict(os.environ, {"USER_MEMORY_TTL_DAYS": "45"}):
            self.assertEqual(_tolerant_int_env("USER_MEMORY_TTL_DAYS", 180), 45)

    def test_tolerant_float_env_falls_back_on_garbage(self):
        from core.settings import _tolerant_float_env

        with patch.dict(os.environ, {"GEMINI_EMBEDDING_COST_PER_1M": "bogus"}):
            self.assertEqual(_tolerant_float_env("GEMINI_EMBEDDING_COST_PER_1M", 0.15), 0.15)
        with patch.dict(os.environ, {"GEMINI_EMBEDDING_COST_PER_1M": "0.30"}):
            self.assertEqual(_tolerant_float_env("GEMINI_EMBEDDING_COST_PER_1M", 0.15), 0.30)


class DeploymentServiceNameUnificationTests(TestCase):
    """deployment.py must resolve service names from the same
    WEB_SERVICE_NAME/WORKER_SERVICE_NAME settings the view layer reads —
    the dead GCP_WEB_SERVICE/GCP_WORKER_SERVICE pair was injected nowhere."""

    def setUp(self):
        deployment._PRODUCTION_GCP_CACHE = None
        super().setUp()

    def _details(self):
        with patch.object(deployment, "_detect_gcloud_project_id", return_value=None):
            return deployment.get_gcp_project_details()

    @override_settings(DEBUG=True)
    def test_details_mirror_settings_service_names(self):
        details = self._details()
        self.assertEqual(details["web_service"], settings.WEB_SERVICE_NAME)
        self.assertEqual(details["worker_service"], settings.WORKER_SERVICE_NAME)

    @override_settings(DEBUG=True, WEB_SERVICE_NAME="custom-web", WORKER_SERVICE_NAME="custom-worker")
    def test_details_follow_overridden_service_names(self):
        details = self._details()
        self.assertEqual(details["web_service"], "custom-web")
        self.assertEqual(details["worker_service"], "custom-worker")

    @override_settings(DEBUG=True, WEB_SERVICE_NAME="", WORKER_SERVICE_NAME="")
    def test_empty_service_names_fall_back_to_defaults(self):
        details = self._details()
        self.assertEqual(details["web_service"], "korda-web")
        self.assertEqual(details["worker_service"], "korda-worker")

    @override_settings(DEBUG=True)
    def test_legacy_gcp_service_env_vars_have_no_effect(self):
        with patch.dict(os.environ, {"GCP_WEB_SERVICE": "legacy-web", "GCP_WORKER_SERVICE": "legacy-worker"}):
            details = self._details()
        self.assertEqual(details["web_service"], "korda-web")
        self.assertEqual(details["worker_service"], "korda-worker")


class EventarcServiceAccountSettingsTests(TestCase):
    @override_settings(EVENTARC_SERVICE_ACCOUNT="eventarc@proj.iam.gserviceaccount.com")
    def test_settings_defined_eventarc_service_account_is_read(self):
        accounts = eventarc_gcs._eventarc_service_accounts()
        self.assertIn("eventarc@proj.iam.gserviceaccount.com", accounts)

    @override_settings(EVENTARC_SERVICE_ACCOUNT="  ")
    def test_blank_eventarc_service_account_is_filtered(self):
        accounts = eventarc_gcs._eventarc_service_accounts()
        self.assertNotIn("", accounts)
        self.assertNotIn("  ", accounts)


class BackupRestoreBucketSettingsTests(TestCase):
    """backup_surreal/restore_surreal must prefer the settings-defined bucket
    while keeping the env fallback for post-startup injection."""

    _ENV = {
        "SURREAL_URL": "wss://surreal.example.com/rpc",
        "SURREAL_USER": "root",
        "SURREAL_PASS": "secret",
        "SURREAL_NS": "korda",
        "SURREAL_DB": "extractor",
    }

    @override_settings(BACKUP_BUCKET_NAME="settings-bucket")
    @patch("extractor.management.commands.backup_surreal.Command._stream_export", return_value=(100, "a" * 64))
    @patch("extractor.management.commands.backup_surreal.storage.Client")
    def test_backup_prefers_settings_bucket_over_env(self, mock_client, _stream):
        with patch.dict(os.environ, {**self._ENV, "BACKUP_BUCKET_NAME": "env-bucket"}):
            call_command("backup_surreal")
        mock_client.return_value.bucket.assert_called_once_with("settings-bucket")

    @override_settings(BACKUP_BUCKET_NAME="")
    @patch("extractor.management.commands.backup_surreal.Command._stream_export", return_value=(100, "a" * 64))
    @patch("extractor.management.commands.backup_surreal.storage.Client")
    def test_backup_env_fallback_preserved_when_setting_empty(self, mock_client, _stream):
        # override_settings forces the empty posture hermetically — the ambient
        # shell exporting BACKUP_BUCKET_NAME must not flip which branch is under test.
        with patch.dict(os.environ, {**self._ENV, "BACKUP_BUCKET_NAME": "env-bucket"}):
            call_command("backup_surreal")
        mock_client.return_value.bucket.assert_called_once_with("env-bucket")

    def _run_restore_to_bucket_resolution(self, mock_storage):
        # A blob without integrity metadata fails fast AFTER client.bucket() —
        # far enough to observe which bucket the command resolved.
        from django.core.management.base import CommandError

        blob = mock_storage.Client.return_value.bucket.return_value.blob.return_value
        blob.metadata = {}
        with self.assertRaises(CommandError):
            call_command("restore_surreal", "--backup", "backups/korda/extractor/x.surql.gz", "--dry-run")

    @override_settings(BACKUP_BUCKET_NAME="settings-bucket")
    def test_restore_prefers_settings_bucket_over_env(self):
        mock_storage = MagicMock()
        with (
            patch.dict(os.environ, {**self._ENV, "BACKUP_BUCKET_NAME": "env-bucket"}),
            patch("extractor.management.commands.restore_surreal.storage", mock_storage),
        ):
            self._run_restore_to_bucket_resolution(mock_storage)
        mock_storage.Client.return_value.bucket.assert_called_once_with("settings-bucket")

    @override_settings(BACKUP_BUCKET_NAME="")
    def test_restore_env_fallback_preserved_when_setting_empty(self):
        mock_storage = MagicMock()
        with (
            patch.dict(os.environ, {**self._ENV, "BACKUP_BUCKET_NAME": "env-bucket"}),
            patch("extractor.management.commands.restore_surreal.storage", mock_storage),
        ):
            self._run_restore_to_bucket_resolution(mock_storage)
        mock_storage.Client.return_value.bucket.assert_called_once_with("env-bucket")


class EventarcBucketFailClosedTests(TestCase):
    """An empty configured bucket must reject every raw/ delivery — the
    accept-all posture let foreign-bucket events drive paid extraction."""

    def test_empty_configured_bucket_rejects_raw_deliveries(self):
        reason = eventarc_gcs._raw_upload_ignore_reason("raw/ephemeral/u1/slug/doc.pdf", "any-bucket", "")
        self.assertEqual(reason, "unrecognized-bucket")

    def test_foreign_bucket_rejected_when_configured(self):
        reason = eventarc_gcs._raw_upload_ignore_reason("raw/ephemeral/u1/slug/doc.pdf", "foreign", "media-bucket")
        self.assertEqual(reason, "unrecognized-bucket")

    def test_matching_bucket_accepted(self):
        reason = eventarc_gcs._raw_upload_ignore_reason("raw/ephemeral/u1/slug/doc.pdf", "media-bucket", "media-bucket")
        self.assertIsNone(reason)

    def test_non_raw_prefix_still_ignored_first(self):
        reason = eventarc_gcs._raw_upload_ignore_reason("exports/out.md", "media-bucket", "media-bucket")
        self.assertEqual(reason, "non-raw-prefix")

    def test_view_ignores_delivery_when_bucket_unconfigured(self):
        payload = json.dumps(
            {
                "bucket": "korda-media",
                "name": "raw/ephemeral/user-1/arch-spec/doc.pdf",
                "contentType": "application/pdf",
                "generation": "101",
            }
        ).encode("utf-8")
        request = RequestFactory().post("/internal/events/gcs-raw/", data=payload, content_type="application/json")
        # Test settings force GS_BUCKET_NAME to None, so no override here is
        # exactly the unconfigured-production posture the pin protects.
        self.assertIsNone(settings.GS_BUCKET_NAME)
        with (
            patch.object(eventarc_gcs, "verify_oidc_token", return_value=True),
            patch.object(eventarc_gcs, "_digitalize_gcs_object") as mock_digitalize,
        ):
            resp = eventarc_gcs.EventarcGCSRawView().post(request)
        self.assertEqual(resp.status_code, 200)
        data = json.loads(resp.content)
        self.assertEqual(data["status"], "ignored")
        self.assertEqual(data["reason"], "unrecognized-bucket")
        mock_digitalize.assert_not_called()

    @override_settings(GS_BUCKET_NAME="korda-media")
    def test_view_ignores_foreign_bucket_delivery(self):
        payload = json.dumps(
            {
                "bucket": "foreign-bucket",
                "name": "raw/ephemeral/user-1/arch-spec/doc.pdf",
                "contentType": "application/pdf",
                "generation": "101",
            }
        ).encode("utf-8")
        request = RequestFactory().post("/internal/events/gcs-raw/", data=payload, content_type="application/json")
        with (
            patch.object(eventarc_gcs, "verify_oidc_token", return_value=True),
            patch.object(eventarc_gcs, "_digitalize_gcs_object") as mock_digitalize,
        ):
            resp = eventarc_gcs.EventarcGCSRawView().post(request)
        self.assertEqual(resp.status_code, 200)
        data = json.loads(resp.content)
        self.assertEqual(data["status"], "ignored")
        self.assertEqual(data["reason"], "unrecognized-bucket")
        mock_digitalize.assert_not_called()
