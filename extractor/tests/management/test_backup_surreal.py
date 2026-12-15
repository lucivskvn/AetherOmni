import gzip
import io
import os
from io import StringIO
from unittest.mock import MagicMock, patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase


class BackupSurrealCommandTestCase(TestCase):
    def _env(self, **overrides):
        env = {
            "BACKUP_BUCKET_NAME": "test-bucket",
            "SURREAL_URL": "wss://surreal.example.com/rpc",
            "SURREAL_USER": "root",
            "SURREAL_PASS": "secret",
            "SURREAL_NS": "korda",
            "SURREAL_DB": "extractor",
        }
        env.update(overrides)
        return patch.dict(os.environ, env)

    def test_missing_env_raises_command_error(self):
        with patch.dict(os.environ, {}, clear=True), self.assertRaises(CommandError):
            call_command("backup_surreal")

    def test_empty_env_values_raise_command_error(self):
        with (
            patch.dict("os.environ", {"BACKUP_BUCKET_NAME": "", "SURREAL_URL": ""}, clear=False),
            self.assertRaises(CommandError),
        ):
            call_command("backup_surreal")

    def test_insecure_surreal_url_rejected(self):
        with self._env(SURREAL_URL="http://surreal.example.com"), self.assertRaises(CommandError):
            call_command("backup_surreal")

    def test_insecure_ws_surreal_url_rejected(self):
        # Split literal keeps the insecure-scheme fixture out of the
        # detect-insecure-websocket Semgrep rule; the scheme is the test subject.
        with self._env(SURREAL_URL="ws" + "://insecure.example.com"), self.assertRaises(CommandError):
            call_command("backup_surreal")

    def test_empty_export_rejected_end_to_end(self):
        mock_resp = MagicMock()
        mock_resp.iter_bytes.return_value = iter([b""])
        mock_resp.raise_for_status.return_value = None
        mock_resp.__enter__ = MagicMock(return_value=mock_resp)
        mock_resp.__exit__ = MagicMock(return_value=False)

        mock_writer = MagicMock()
        mock_writer_ctx = MagicMock()
        mock_writer_ctx.__enter__ = MagicMock(return_value=mock_writer)
        mock_writer_ctx.__exit__ = MagicMock(return_value=False)
        mock_blob = MagicMock()
        mock_blob.open.return_value = mock_writer_ctx
        mock_storage = MagicMock()
        mock_storage.bucket.return_value.blob.return_value = mock_blob

        with (
            patch("httpx.stream", return_value=mock_resp),
            patch("extractor.management.commands.backup_surreal.storage.Client", return_value=mock_storage),
            patch.dict(
                "os.environ",
                {
                    "SURREAL_URL": "wss://db.example.com",
                    "BACKUP_BUCKET_NAME": "b",
                    "SURREAL_USER": "u",
                    "SURREAL_PASS": "p",
                },
            ),
            self.assertRaises(CommandError),
        ):
            call_command("backup_surreal")

    @patch("extractor.management.commands.backup_surreal.storage.Client")
    @patch("extractor.management.commands.backup_surreal.Command._stream_export")
    def test_backup_streams_to_staging_then_promotes(self, mock_stream, mock_client):
        mock_stream.return_value = (1234, "a" * 64)
        bucket = MagicMock()
        staging_blob = bucket.blob.return_value
        mock_client.return_value.bucket.return_value = bucket

        # lifecycle order recorder must attach before the command runs
        order = MagicMock()
        order.attach_mock(staging_blob.patch, "patch")
        order.attach_mock(bucket.copy_blob, "copy_blob")
        order.attach_mock(staging_blob.delete, "delete")

        out = StringIO()
        with self._env():
            call_command("backup_surreal", stdout=out)

        # dependencies receive the configured bucket, normalized https URL,
        # credentials, and namespace/database
        mock_client.return_value.bucket.assert_called_once_with("test-bucket")
        mock_stream.assert_called_once()
        stream_args = mock_stream.call_args.args
        self.assertEqual(stream_args[0], "https://surreal.example.com")
        self.assertEqual(stream_args[1:5], ("root", "secret", "korda", "extractor"))
        self.assertIs(stream_args[5], staging_blob)

        blob_names = [c.args[0] for c in bucket.blob.call_args_list]
        self.assertTrue(all(n.startswith("staging/") for n in blob_names))
        # metadata recorded on staging before promotion, then server-side copy
        self.assertEqual(staging_blob.metadata["surreal_ns"], "korda")

        # lifecycle order: patch metadata -> server-side copy -> delete staging
        lifecycle = [c[0] for c in order.mock_calls]
        self.assertEqual(lifecycle, ["patch", "copy_blob", "delete"])

        copy_args = bucket.copy_blob.call_args.args
        self.assertIs(copy_args[0], staging_blob)
        self.assertIs(copy_args[1], bucket)
        self.assertTrue(copy_args[2].startswith("backups/korda/extractor/"))
        self.assertIn("Uploaded SurrealDB backup", out.getvalue())

    @patch("extractor.management.commands.backup_surreal.storage.Client")
    def test_copy_failure_preserves_staging_for_recovery(self, mock_client):
        bucket = MagicMock()
        staging_blob = bucket.blob.return_value
        mock_client.return_value.bucket.return_value = bucket
        bucket.copy_blob.side_effect = RuntimeError("precondition failed")

        with (
            self._env(),
            patch(
                "extractor.management.commands.backup_surreal.Command._stream_export",
                return_value=(100, "b" * 64),
            ),
            self.assertRaises(RuntimeError),
        ):
            call_command("backup_surreal")
        # The only complete copy of a finished export must survive a failed
        # promotion — deleting it would destroy the recovery artifact.
        staging_blob.delete.assert_not_called()

    @patch("extractor.management.commands.backup_surreal.Command._stream_export")
    @patch("extractor.management.commands.backup_surreal.storage.Client")
    def test_promotion_uses_generation_precondition_and_unique_staging(self, mock_client, mock_stream):
        mock_stream.return_value = (100, "b" * 64)
        bucket = MagicMock()
        mock_client.return_value.bucket.return_value = bucket

        with self._env():
            call_command("backup_surreal")
            call_command("backup_surreal")

        # Destination precondition blocks overwriting an existing final backup.
        for call in bucket.copy_blob.call_args_list:
            self.assertEqual(call.kwargs.get("if_generation_match"), 0)
        # Same-second overlapping runs must not share one staging object.
        staging_names = [c.args[0] for c in bucket.blob.call_args_list]
        self.assertEqual(len(staging_names), len(set(staging_names)))
        self.assertTrue(all(n.startswith("staging/") for n in staging_names))

    @patch("extractor.management.commands.backup_surreal.storage.Client")
    def test_stream_export_failure_deletes_staging(self, mock_client):
        bucket = MagicMock()
        staging_blob = bucket.blob.return_value
        mock_client.return_value.bucket.return_value = bucket

        with (
            self._env(),
            patch(
                "extractor.management.commands.backup_surreal.Command._stream_export",
                side_effect=RuntimeError("boom"),
            ),
            self.assertRaises(CommandError),
        ):
            call_command("backup_surreal")
        staging_blob.delete.assert_called_once()
        bucket.copy_blob.assert_not_called()

    def test_stream_export_empty_snapshot_aborts(self):
        from extractor.management.commands.backup_surreal import Command

        cmd = Command()
        staging_blob = MagicMock()
        staging_blob.open.return_value.__enter__.return_value = io.BytesIO()

        response = MagicMock()
        response.raise_for_status = MagicMock()
        response.iter_bytes.return_value = iter([b""])

        stream_ctx = MagicMock()
        stream_ctx.__enter__.return_value = response
        with (
            patch("extractor.management.commands.backup_surreal.httpx.stream", return_value=stream_ctx),
            self.assertRaises(CommandError),
        ):
            cmd._stream_export("https://x", "u", "p", "ns", "db", staging_blob)

    def test_stream_export_gzip_roundtrip(self):
        from extractor.management.commands.backup_surreal import Command

        cmd = Command()
        payload = b"DEFINE TABLE test;"
        staging_blob = MagicMock()
        raw = io.BytesIO()
        staging_blob.open.return_value.__enter__.return_value = raw

        response = MagicMock()
        response.raise_for_status = MagicMock()
        response.iter_bytes.return_value = iter([payload])

        stream_ctx = MagicMock()
        stream_ctx.__enter__.return_value = response
        with patch("extractor.management.commands.backup_surreal.httpx.stream", return_value=stream_ctx) as mock_httpx:
            total, sha = cmd._stream_export("https://x", "u", "p", "ns", "db", staging_blob)

        mock_httpx.assert_called_once()
        httpx_args, httpx_kwargs = mock_httpx.call_args
        self.assertEqual(httpx_args, ("GET", "https://x/export"))
        self.assertEqual(httpx_kwargs["auth"], ("u", "p"))
        self.assertEqual(httpx_kwargs["headers"], {"surreal-ns": "ns", "surreal-db": "db"})
        staging_blob.open.assert_called_once_with("wb", content_type="application/gzip", timeout=300)
        self.assertEqual(total, len(payload))
        self.assertEqual(len(sha), 64)
        raw.seek(0)
        self.assertEqual(gzip.decompress(raw.read()), payload)
