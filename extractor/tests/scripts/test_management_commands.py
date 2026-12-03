import datetime
import gzip
import io
import os
from io import StringIO
from unittest.mock import MagicMock, patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

from extractor.models import SourceDocument


class BackfillMetadataTestCase(TestCase):
    def setUp(self):
        cutoff_date = datetime.datetime(2026, 7, 15, tzinfo=datetime.UTC)
        self.doc_needing_backfill = SourceDocument.objects.create(
            original_filename="test1.pdf",
            status="COMPLETED",
            publisher="Unknown",
            doi="",
        )
        SourceDocument.objects.filter(id=self.doc_needing_backfill.id).update(created_at=cutoff_date)

        self.doc_complete = SourceDocument.objects.create(
            original_filename="test2.pdf",
            status="COMPLETED",
            publisher="Academic Press",
            doi="10.1000/182",
        )
        SourceDocument.objects.filter(id=self.doc_complete.id).update(created_at=cutoff_date)

    @patch("extractor.management.commands.backfill_metadata.enqueue")
    def test_backfill_metadata_command(self, mock_enqueue):
        out = StringIO()
        call_command("backfill_metadata", stdout=out)
        output = out.getvalue()
        self.assertIn("Successfully re-queued 1 documents", output)
        mock_enqueue.assert_called_once()

    @patch("extractor.management.commands.backfill_metadata.enqueue")
    def test_backfill_metadata_no_documents(self, mock_enqueue):
        SourceDocument.objects.all().delete()
        out = StringIO()
        call_command("backfill_metadata", stdout=out)
        output = out.getvalue()
        self.assertIn("No documents require backfilling!", output)
        mock_enqueue.assert_not_called()


class InitSurrealAndMigratorTestCase(TestCase):
    def test_create_local_superuser_stub_unusable_password(self):
        import scripts.init_surreal as init_surreal

        admin_email = "bootstrap-admin@example.com"
        user = init_surreal._create_local_superuser_stub(admin_email)
        self.assertTrue(user.is_staff)
        self.assertTrue(user.is_superuser)
        self.assertFalse(user.has_usable_password())

    def test_namespace_migrator_url_scheme_conversion(self):
        from scripts.migrate_surreal_namespace import SurrealNamespaceMigrator

        migrator_ws = SurrealNamespaceMigrator(
            surreal_url="ws://127.0.0.1:8000/rpc",
            user="root",
            password="rootpassword",
        )
        self.assertEqual(migrator_ws.surreal_url, "http://127.0.0.1:8000")

        migrator_wss = SurrealNamespaceMigrator(
            surreal_url="wss://surreal.example.com/rpc/",
            user="root",
            password="rootpassword",
        )
        self.assertEqual(migrator_wss.surreal_url, "https://surreal.example.com")

    def test_extractor_config_shutdown_event(self):
        from extractor.apps import ExtractorConfig

        # Verify ExtractorConfig has a valid shutdown Event
        self.assertFalse(ExtractorConfig._shutdown_event.is_set())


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

    def test_insecure_surreal_url_rejected(self):
        with self._env(SURREAL_URL="http://surreal.example.com"), self.assertRaises(CommandError):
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
