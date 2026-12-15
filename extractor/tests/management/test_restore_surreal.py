# Copyright (c) 2026 KORDA Contributors.
#
# This file is part of KORDA.
#
# KORDA is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as
# published by the Free Software Foundation, either version 3 of the
# License, or (at your option) any later version.
#
# KORDA is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with KORDA.  If not, see <https://www.gnu.org/licenses/>.

"""Tests for the restore_surreal management command."""

import gzip
import hashlib
import io
import os
from unittest.mock import MagicMock, patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

PAYLOAD = b"CREATE documents SET title = 'x';\n" * 40


def _gzip_bytes(data: bytes) -> bytes:
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb") as gz:
        gz.write(data)
    return buf.getvalue()


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _make_blob(data: bytes, sha256: str | None) -> MagicMock:
    compressed = _gzip_bytes(data)

    def _open(mode="rb", **kwargs):
        raw = io.BytesIO(compressed)
        ctx = MagicMock()
        ctx.__enter__ = MagicMock(return_value=raw)
        ctx.__exit__ = MagicMock(return_value=False)
        return ctx

    blob = MagicMock()
    blob.open.side_effect = lambda *a, **k: _open(*a, **k)
    blob.name = "backups/korda/extractor/20261215T000000Z.surql.gz"
    blob.metadata = {"uncompressed_sha256": sha256} if sha256 else {}
    return blob


class RestoreSurrealCommandTestCase(TestCase):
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

    def _run(self, blob, *args, env=None):
        mock_storage = MagicMock()
        mock_storage.Client.return_value.bucket.return_value.blob.return_value = blob
        with env or self._env(), patch("extractor.management.commands.restore_surreal.storage", mock_storage):
            call_command("restore_surreal", "--backup", blob.name, *args)

    def test_missing_env_raises(self):
        with patch.dict(os.environ, {}, clear=True), self.assertRaises(CommandError):
            call_command("restore_surreal", "--backup", "backups/korda/extractor/x.surql.gz", "--dry-run")

    def test_rejects_non_backup_object_name(self):
        blob = _make_blob(PAYLOAD, _sha256(PAYLOAD))
        with self._env(), self.assertRaises(CommandError):
            call_command("restore_surreal", "--backup", "../etc/passwd.surql.gz", "--dry-run")

    def test_requires_confirmation_without_dry_run(self):
        blob = _make_blob(PAYLOAD, _sha256(PAYLOAD))
        with self._env(), self.assertRaises(CommandError) as ctx:
            self._run(blob)
        self.assertIn("--confirm-restore", str(ctx.exception))

    def test_refuses_backup_without_integrity_metadata(self):
        blob = _make_blob(PAYLOAD, None)
        with self._env(), self.assertRaises(CommandError) as ctx:
            self._run(blob, "--dry-run")
        self.assertIn("uncompressed_sha256", str(ctx.exception))

    def test_hash_mismatch_aborts_before_import(self):
        blob = _make_blob(PAYLOAD, "0" * 64)
        with self._env(), self.assertRaises(CommandError) as ctx:
            self._run(blob, "--dry-run")
        self.assertIn("integrity mismatch", str(ctx.exception))

    def test_empty_payload_rejected(self):
        blob = _make_blob(b"", _sha256(b""))
        with self._env(), self.assertRaises(CommandError) as ctx:
            self._run(blob, "--dry-run")
        self.assertIn("zero bytes", str(ctx.exception))

    def test_dry_run_verifies_without_importing(self):
        blob = _make_blob(PAYLOAD, _sha256(PAYLOAD))
        with patch("extractor.management.commands.restore_surreal.httpx") as mock_httpx:
            self._run(blob, "--dry-run")
        mock_httpx.Client.assert_not_called()

    def test_confirmed_restore_imports_verified_payload(self):
        blob = _make_blob(PAYLOAD, _sha256(PAYLOAD))
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_client = MagicMock()
        mock_client.post.return_value = mock_response
        mock_client_ctx = MagicMock()
        mock_client_ctx.__enter__ = MagicMock(return_value=mock_client)
        mock_client_ctx.__exit__ = MagicMock(return_value=False)
        with patch("extractor.management.commands.restore_surreal.httpx") as mock_httpx:
            mock_httpx.Client.return_value = mock_client_ctx
            self._run(blob, "--confirm-restore")
        import_calls = [c for c in mock_client.post.call_args_list if c.args[0] == "/import"]
        self.assertEqual(len(import_calls), 1)
        # the streamed body must decompress back to the exact original payload
        body_iter = import_calls[0].kwargs["content"]
        self.assertEqual(b"".join(body_iter), PAYLOAD)

    def test_confirmed_restore_strips_redundant_array_wildcards(self):
        # Engine exports serialize auto-materialized array-element wildcards;
        # for scalar-union parents the importer rejects them (OPS-BACKUP-03).
        # The restore must adapt the stream so real backups import cleanly.
        defect_payload = (
            b"DEFINE FIELD OVERWRITE correct_answer ON exam_item TYPE string | array<string> PERMISSIONS FULL;\n"
            b"DEFINE FIELD OVERWRITE correct_answer.* ON exam_item TYPE string PERMISSIONS FULL;\n"
            b"INSERT INTO documents { id: documents:a, title: 'x' };\n"
        )
        blob = _make_blob(defect_payload, _sha256(defect_payload))
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_client = MagicMock()
        mock_client.post.return_value = mock_response
        mock_client_ctx = MagicMock()
        mock_client_ctx.__enter__ = MagicMock(return_value=mock_client)
        mock_client_ctx.__exit__ = MagicMock(return_value=False)
        with patch("extractor.management.commands.restore_surreal.httpx") as mock_httpx:
            mock_httpx.Client.return_value = mock_client_ctx
            self._run(blob, "--confirm-restore")
        import_calls = [c for c in mock_client.post.call_args_list if c.args[0] == "/import"]
        self.assertEqual(len(import_calls), 1)
        body = b"".join(import_calls[0].kwargs["content"])
        self.assertNotIn(b"correct_answer.*", body)
        self.assertIn(b"correct_answer ON exam_item", body)
        self.assertIn(b"INSERT INTO documents", body)

    def test_loopback_http_url_accepted_for_drills(self):
        blob = _make_blob(PAYLOAD, _sha256(PAYLOAD))
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_client = MagicMock()
        mock_client.post.return_value = mock_response
        mock_client_ctx = MagicMock()
        mock_client_ctx.__enter__ = MagicMock(return_value=mock_client)
        mock_client_ctx.__exit__ = MagicMock(return_value=False)
        with patch("extractor.management.commands.restore_surreal.httpx") as mock_httpx:
            mock_httpx.Client.return_value = mock_client_ctx
            self._run(blob, "--confirm-restore", env=self._env(SURREAL_URL="http://127.0.0.1:8100"))
        self.assertTrue(mock_client.post.called)

    def test_insecure_url_rejected(self):
        blob = _make_blob(PAYLOAD, _sha256(PAYLOAD))
        with self.assertRaises(CommandError):
            self._run(blob, "--dry-run", env=self._env(SURREAL_URL="http://surreal.example.com"))
