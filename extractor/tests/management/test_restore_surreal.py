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
        with self._env(), self.assertRaises(CommandError):
            call_command("restore_surreal", "--backup", "../etc/passwd.surql.gz", "--dry-run")

    def test_accepts_staging_object_for_promotion_failure_recovery(self):
        """Promotion-failure recovery: the preserved staging object is the sole
        complete copy of a finished export and must be restorable — failed
        exports delete their staging, so a survivor is definitionally complete
        and carries the same export-time integrity metadata."""
        blob = _make_blob(PAYLOAD, _sha256(PAYLOAD))
        blob.name = "staging/korda/extractor/20261215T000000Z-ab12cd34.surql.gz"
        with patch("extractor.management.commands.restore_surreal.httpx") as mock_httpx:
            self._run(blob, "--dry-run")
        mock_httpx.Client.assert_not_called()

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

    def test_undecodable_payload_surfaces_as_integrity_command_error(self):
        # R11-B5: a corrupt artifact failing decompression during pass one must
        # surface as a backup-integrity CommandError, not a raw gzip traceback
        # the operator could misread as tooling failure.
        import io as _io

        blob = _make_blob(PAYLOAD, _sha256(PAYLOAD))

        def _garbage_open(mode="rb", **kwargs):
            ctx = MagicMock()
            ctx.__enter__ = MagicMock(return_value=_io.BytesIO(b"\x1f\x8btruncated-gzip"))
            ctx.__exit__ = MagicMock(return_value=False)
            return ctx

        blob.open.side_effect = lambda *a, **k: _garbage_open(*a, **k)
        with self._env(), self.assertRaises(CommandError) as ctx:
            self._run(blob, "--dry-run")
        self.assertIn("corrupt or inaccessible", str(ctx.exception))

    def test_dry_run_verifies_without_importing(self):
        blob = _make_blob(PAYLOAD, _sha256(PAYLOAD))
        with patch("extractor.management.commands.restore_surreal.httpx") as mock_httpx:
            self._run(blob, "--dry-run")
        mock_httpx.Client.assert_not_called()

    def test_confirmed_restore_imports_verified_payload(self):
        blob = _make_blob(PAYLOAD, _sha256(PAYLOAD))
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = [{"status": "OK", "result": None}]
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
        mock_response.json.return_value = [{"status": "OK", "result": None}]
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

    def _mock_import_client(self, info_tables=None, import_status=200, wipe_status=200, wipe_statements=None):
        """Build a mock httpx client modeling the preflight/wipe/import exchange."""
        mock_client = MagicMock()

        def _post(url, **kwargs):
            resp = MagicMock()
            if url == "/sql" and kwargs.get("content") == b"INFO FOR DB;":
                resp.status_code = 200
                resp.json.return_value = [{"result": {"tables": info_tables or {}}}]
            elif url == "/sql" and kwargs.get("content", b"").startswith(b"REMOVE DATABASE"):
                resp.status_code = wipe_status
                resp.text = "wipe failure detail"
                resp.json.return_value = (
                    wipe_statements
                    if wipe_statements is not None
                    else [
                        {"status": "OK", "result": None},
                        {"status": "OK", "result": None},
                    ]
                )
            else:
                resp.status_code = 200 if url == "/sql" else import_status
                resp.text = "import failure detail"
                resp.json.return_value = [{"status": "OK", "result": None}]
            return resp

        mock_client.post.side_effect = _post
        ctx = MagicMock()
        ctx.__enter__ = MagicMock(return_value=mock_client)
        ctx.__exit__ = MagicMock(return_value=False)
        return ctx, mock_client

    def test_loopback_http_url_accepted_for_drills(self):
        blob = _make_blob(PAYLOAD, _sha256(PAYLOAD))
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = [{"status": "OK", "result": None}]
        mock_client = MagicMock()
        mock_client.post.return_value = mock_response
        mock_client_ctx = MagicMock()
        mock_client_ctx.__enter__ = MagicMock(return_value=mock_client)
        mock_client_ctx.__exit__ = MagicMock(return_value=False)
        with patch("extractor.management.commands.restore_surreal.httpx") as mock_httpx:
            mock_httpx.Client.return_value = mock_client_ctx
            self._run(blob, "--confirm-restore", env=self._env(SURREAL_URL="http://127.0.0.1:8100"))
        self.assertTrue(mock_client.post.called)

    def test_wipe_requires_typed_db_name(self):
        blob = _make_blob(PAYLOAD, _sha256(PAYLOAD))
        with self.assertRaises(CommandError) as ctx:
            self._run(blob, "--confirm-restore", "--wipe", "--wipe-confirm", "wrong-name")
        self.assertIn("--wipe-confirm", str(ctx.exception))

    def test_wipe_aborts_when_engine_reports_statement_errors(self):
        # /sql returns HTTP 200 even when individual statements fail — the
        # per-statement envelope carries status ERR. Proceeding to /import after
        # a failed REMOVE would recreate the exact non-empty-target collision
        # the wipe exists to prevent.
        blob = _make_blob(PAYLOAD, _sha256(PAYLOAD))
        ctx, mock_client = self._mock_import_client(
            info_tables={},
            wipe_statements=[{"status": "ERR", "result": "permission denied"}],
        )
        with patch("extractor.management.commands.restore_surreal.httpx") as mock_httpx:
            mock_httpx.Client.return_value = ctx
            with self.assertRaises(CommandError) as err_ctx:
                self._run(blob, "--confirm-restore", "--wipe", "--wipe-confirm", "extractor")
        self.assertIn("Wipe", str(err_ctx.exception))
        import_calls = [c for c in mock_client.post.call_args_list if c.args[0] == "/import"]
        self.assertEqual(import_calls, [])

    def test_wipe_aborts_on_unparseable_envelope(self):
        # An HTTP-200 wipe response whose envelope cannot be parsed or lacks
        # per-statement statuses is inconclusive — and an inconclusive wipe
        # must fail closed, because importing into a possibly non-wiped
        # database guarantees the record-id collision the wipe exists to prevent.
        blob = _make_blob(PAYLOAD, _sha256(PAYLOAD))
        for label, statements in (
            ("unparseable json", ValueError("no json")),
            ("shapeless entries", [{"result": None}]),
        ):
            with self.subTest(case=label):
                ctx, mock_client = self._mock_import_client(info_tables={}, wipe_statements=[])
                # Patch the wipe response json behavior directly
                original_post = mock_client.post.side_effect

                def _post(url, _orig=original_post, _stmts=statements, **kwargs):
                    resp = _orig(url, **kwargs)
                    if url == "/sql" and kwargs.get("content", b"").startswith(b"REMOVE DATABASE"):
                        if isinstance(_stmts, Exception):
                            resp.json.side_effect = _stmts
                        else:
                            resp.json.return_value = _stmts
                    return resp

                mock_client.post.side_effect = _post
                with patch("extractor.management.commands.restore_surreal.httpx") as mock_httpx:
                    mock_httpx.Client.return_value = ctx
                    with self.assertRaises(CommandError) as err_ctx:
                        self._run(blob, "--confirm-restore", "--wipe", "--wipe-confirm", "extractor")
                self.assertIn("unparseable", str(err_ctx.exception))
                import_calls = [c for c in mock_client.post.call_args_list if c.args[0] == "/import"]
                self.assertEqual(import_calls, [])

    def test_preflight_probe_transport_failure_is_inconclusive(self):
        # A ReadTimeout on the INFO FOR DB probe must not abort as a phantom
        # mid-import failure — no import has started, so the correct behavior
        # is to fall through and let the import itself be the authority.
        import httpx as real_httpx

        blob = _make_blob(PAYLOAD, _sha256(PAYLOAD))
        ctx, mock_client = self._mock_import_client(info_tables={})

        original_post = mock_client.post.side_effect

        def post_with_probe_timeout(url, **kwargs):
            if url == "/sql" and kwargs.get("content") == b"INFO FOR DB;":
                raise real_httpx.ReadTimeout("probe timeout")
            return original_post(url, **kwargs)

        mock_client.post.side_effect = post_with_probe_timeout
        with patch("extractor.management.commands.restore_surreal.httpx") as mock_httpx:
            mock_httpx.Client.return_value = ctx
            mock_httpx.HTTPError = real_httpx.HTTPError
            self._run(blob, "--confirm-restore")
        import_calls = [c for c in mock_client.post.call_args_list if c.args[0] == "/import"]
        self.assertEqual(len(import_calls), 1)

    def test_wipe_rejected_with_dry_run(self):
        blob = _make_blob(PAYLOAD, _sha256(PAYLOAD))
        with self.assertRaises(CommandError) as ctx:
            self._run(blob, "--dry-run", "--wipe", "--wipe-confirm", "extractor")
        self.assertIn("dry-run", str(ctx.exception))

    def test_wipe_remove_precedes_import(self):
        blob = _make_blob(PAYLOAD, _sha256(PAYLOAD))
        ctx, mock_client = self._mock_import_client(info_tables={"documents": "x"})
        with patch("extractor.management.commands.restore_surreal.httpx") as mock_httpx:
            mock_httpx.Client.return_value = ctx
            self._run(blob, "--confirm-restore", "--wipe", "--wipe-confirm", "extractor")
        urls_and_bodies = [(c.args[0], c.kwargs.get("content", b"")) for c in mock_client.post.call_args_list]
        wipe_idx = next(i for i, (u, b) in enumerate(urls_and_bodies) if b.startswith(b"REMOVE DATABASE"))
        import_idx = next(i for i, (u, b) in enumerate(urls_and_bodies) if u == "/import")
        self.assertLess(wipe_idx, import_idx)

    def test_non_empty_target_without_wipe_fails_before_import(self):
        blob = _make_blob(PAYLOAD, _sha256(PAYLOAD))
        ctx, mock_client = self._mock_import_client(info_tables={"documents": "def", "chunks": "def"})
        with patch("extractor.management.commands.restore_surreal.httpx") as mock_httpx:
            mock_httpx.Client.return_value = ctx
            with self.assertRaises(CommandError) as exc_ctx:
                self._run(blob, "--confirm-restore")
        self.assertIn("already defines 2 table(s)", str(exc_ctx.exception))
        import_calls = [c for c in mock_client.post.call_args_list if c.args[0] == "/import"]
        self.assertEqual(import_calls, [])

    def test_empty_target_proceeds_to_import(self):
        blob = _make_blob(PAYLOAD, _sha256(PAYLOAD))
        ctx, mock_client = self._mock_import_client(info_tables={})
        with patch("extractor.management.commands.restore_surreal.httpx") as mock_httpx:
            mock_httpx.Client.return_value = ctx
            self._run(blob, "--confirm-restore")
        import_calls = [c for c in mock_client.post.call_args_list if c.args[0] == "/import"]
        self.assertEqual(len(import_calls), 1)

    def test_transport_error_reports_partial_state_guidance(self):
        import httpx as real_httpx

        blob = _make_blob(PAYLOAD, _sha256(PAYLOAD))
        ctx, mock_client = self._mock_import_client()

        def _explode(url, **kwargs):
            if url == "/import":
                raise real_httpx.ReadTimeout("import read timed out")
            return mock_client.post.side_effect and mock_client.post.side_effect(url, **kwargs)

        # Wrap the side effect so only the import raises
        base = mock_client.post.side_effect
        mock_client.post.side_effect = lambda url, **kw: (
            (_ for _ in ()).throw(real_httpx.ReadTimeout("x")) if url == "/import" else base(url, **kw)
        )
        with patch("extractor.management.commands.restore_surreal.httpx") as mock_httpx:
            mock_httpx.Client.return_value = ctx
            mock_httpx.HTTPError = real_httpx.HTTPError
            with self.assertRaises(CommandError) as exc_ctx:
                self._run(blob, "--confirm-restore")
        self.assertIn("partial state", str(exc_ctx.exception))
        self.assertIn("--wipe", str(exc_ctx.exception))

    def test_mid_import_blob_read_failure_reports_partial_state_guidance(self):
        """The import body streams lazily: a GCS/gzip failure inside the generator
        is not an httpx error. Unmapped, it escapes as a raw traceback with no
        partial-state guidance — and a naive plain retry collides on already-
        committed rows. The phase-aware contract must cover it identically."""
        blob = _make_blob(PAYLOAD, _sha256(PAYLOAD))
        ctx, mock_client = self._mock_import_client()
        base = mock_client.post.side_effect

        def consume_or_forward(url, **kw):
            if url == "/import":
                # httpx would iterate the lazy body; simulate the stream dying
                # halfway with a non-httpx (GCS/gzip-shaped) failure.
                for _piece in kw["content"]:
                    pass
                return base(url, **kw)
            return base(url, **kw)

        import gzip as _gzip_mod

        def dying_stream():
            yield b"first-chunk"
            raise _gzip_mod.BadGzipFile("compressed stream truncated")

        mock_client.post.side_effect = consume_or_forward

        with (
            patch(
                "extractor.management.commands.restore_surreal.sanitize_export_stream",
                return_value=dying_stream(),
            ),
            patch("extractor.management.commands.restore_surreal.httpx") as mock_httpx,
        ):
            import httpx as real_httpx

            mock_httpx.Client.return_value = ctx
            mock_httpx.HTTPError = real_httpx.HTTPError
            with self.assertRaises(CommandError) as exc_ctx:
                self._run(blob, "--confirm-restore")
        self.assertIn("partial state", str(exc_ctx.exception))
        self.assertIn("--wipe", str(exc_ctx.exception))

    def test_setup_transport_error_is_not_reported_as_partial_import(self):
        import httpx as real_httpx

        blob = _make_blob(PAYLOAD, _sha256(PAYLOAD))
        ctx, mock_client = self._mock_import_client()
        base = mock_client.post.side_effect
        mock_client.post.side_effect = lambda url, **kw: (
            (_ for _ in ()).throw(real_httpx.ReadTimeout("setup read timed out")) if url == "/sql" else base(url, **kw)
        )
        with patch("extractor.management.commands.restore_surreal.httpx") as mock_httpx:
            mock_httpx.Client.return_value = ctx
            mock_httpx.HTTPError = real_httpx.HTTPError
            with self.assertRaises(CommandError) as exc_ctx:
                self._run(blob, "--confirm-restore")
        # A timeout during namespace/database preparation means the import was
        # never sent — reporting partial-import state would misdirect the
        # operator towards --wipe remediation for corruption that cannot exist.
        self.assertIn("no import began", str(exc_ctx.exception).lower())
        self.assertNotIn("partial state", str(exc_ctx.exception))

    def test_import_failure_status_carries_retry_guidance(self):
        blob = _make_blob(PAYLOAD, _sha256(PAYLOAD))
        ctx, _mock_client = self._mock_import_client(import_status=422)
        with patch("extractor.management.commands.restore_surreal.httpx") as mock_httpx:
            mock_httpx.Client.return_value = ctx
            with self.assertRaises(CommandError) as exc_ctx:
                self._run(blob, "--confirm-restore")
        self.assertIn("--wipe", str(exc_ctx.exception))
        self.assertIn("422", str(exc_ctx.exception))

    def test_insecure_url_rejected(self):
        blob = _make_blob(PAYLOAD, _sha256(PAYLOAD))
        with self.assertRaises(CommandError):
            self._run(blob, "--dry-run", env=self._env(SURREAL_URL="http://surreal.example.com"))
