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

"""Restore a gzip-compressed SurrealDB backup produced by ``backup_surreal``.

Corruption is detected before any byte reaches the database: pass one streams
the download once to recompute the uncompressed SHA-256 and compare it against
the export-time object metadata, and only a matching hash unlocks pass two,
which streams the decompressed payload into ``/import``. This is a corruption
check, not authenticity — the reference hash lives on the same object, so any
principal able to write the bucket could forge both. Authenticity comes from
the bucket's write-only promotion path and immutable final objects, not from
the hash. Cloud Run ``/tmp`` is memory-backed, so nothing spools through disk;
the cost is a second download of an object that restore operations already
accept as expensive.
"""

from __future__ import annotations

import gzip
import hashlib
import logging
import os
from collections.abc import Iterator
from urllib.parse import urlparse

import httpx
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError


def _stat_backup_blob(blob, blob_name: str, backup_bucket: str) -> None:
    """Stat the backup object, surfacing lookup failures as operator guidance.

    Round-21 OPS-F5: a typo'd backup name or missing storage.objects.get must
    not escape as a raw NotFound/Forbidden traceback when the rest of the
    command is careful to produce CommandError-shaped direction.
    """
    try:
        blob.reload()
    except CommandError:
        raise
    except Exception as exc:
        raise CommandError(
            f"Backup {blob_name} could not be stat'ed in bucket {backup_bucket} ({exc!r}). "
            "Check the backup name and that the service account can read the object."
        ) from exc


from google.cloud import storage
from httpx import HTTPError as _HTTPError

from extractor.management.commands._surreal_backup_common import (
    is_loopback_host,
    normalize_offhost_http_url,
    sanitize_export_stream,
)

logger = logging.getLogger(__name__)

_JSON_MIME = "application/json"

CHUNK_SIZE = 65536


def _validate_wipe_interlock(wipe: bool, dry_run: bool, wipe_confirm: str, surreal_db: str) -> None:
    """Enforce the type-the-name interlock for destructive wipe restores."""
    if not wipe:
        return
    if dry_run:
        raise CommandError("--wipe is meaningless with --dry-run; dry runs never touch the database.")
    if wipe_confirm != surreal_db:
        raise CommandError(
            f"--wipe requires --wipe-confirm exactly equal to the target database name ({surreal_db!r}); "
            "type-the-name interlock so a destructive wipe cannot fire in the wrong environment."
        )


class Command(BaseCommand):
    help = "Restore a SurrealDB backup object from BACKUP_BUCKET_NAME after verifying its export-time SHA-256."

    def add_arguments(self, parser):
        parser.add_argument(
            "--backup", required=True, help="Full backup object name, e.g. backups/korda/extractor/<stamp>.surql.gz"
        )
        parser.add_argument(
            "--confirm-restore",
            action="store_true",
            help="Required acknowledgement: importing overwrites and merges live database state.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Download and verify integrity only; report what would be imported without touching the database.",
        )
        parser.add_argument(
            "--wipe",
            action="store_true",
            help="Remove and recreate the target database before importing. Required for retries after a "
            "partial or failed restore, because export INSERT statements collide with already-imported rows.",
        )
        parser.add_argument(
            "--wipe-confirm",
            default="",
            help="Must exactly equal the target database name when --wipe is given; type-the-name interlock "
            "so a wipe cannot be triggered by accident or in the wrong environment.",
        )
        parser.add_argument(
            "--timeout",
            type=float,
            default=300.0,
            help="Import read timeout in seconds (default 300). Raise for large backups whose import "
            "exceeds the default; a transport abort mid-import leaves partial state that requires --wipe.",
        )

    def handle(self, *args, **options):
        backup_bucket = (settings.BACKUP_BUCKET_NAME or os.getenv("BACKUP_BUCKET_NAME", "")).strip()
        surreal_url = os.getenv("SURREAL_URL", "").strip()
        surreal_user = os.getenv("SURREAL_USER", "").strip()
        surreal_pass = os.getenv("SURREAL_PASS", "").strip()
        surreal_ns = os.getenv("SURREAL_NS", "korda").strip()
        surreal_db = os.getenv("SURREAL_DB", "extractor").strip()
        if not backup_bucket or not surreal_url:
            raise CommandError("BACKUP_BUCKET_NAME and SURREAL_URL are required.")

        blob_name = str(options["backup"]).strip()
        # staging/ objects are legitimate restore sources exactly once: when a
        # backup's promotion copy failed, the preserved staging object is the
        # sole complete copy of a finished export (failed exports delete their
        # staging, so a surviving staging/ object is definitionally complete).
        # It carries the same export-time sha256 metadata, so the two-pass
        # integrity gate below applies unchanged — and without this acceptance
        # the documented promotion-failure recovery path is impossible without
        # privileged manual surgery.
        if (
            not blob_name.startswith(("backups/", "staging/"))
            or not blob_name.endswith(".surql.gz")
            or ".." in blob_name
        ):
            raise CommandError("--backup must name a backups/…/*.surql.gz or staging/…/*.surql.gz object.")
        dry_run = bool(options["dry_run"])
        if not dry_run and not options["confirm_restore"]:
            raise CommandError(
                "Restoring overwrites live data; pass --confirm-restore or use --dry-run to inspect first."
            )
        wipe = bool(options["wipe"])
        _validate_wipe_interlock(wipe, dry_run, str(options["wipe_confirm"]).strip(), surreal_db)

        try:
            http_url = normalize_offhost_http_url(surreal_url)
        except ValueError as exc:
            raise CommandError(str(exc)) from exc

        client = storage.Client()
        blob = client.bucket(backup_bucket).blob(blob_name)
        _stat_backup_blob(blob, blob_name, backup_bucket)
        metadata = blob.metadata or {}
        expected_sha256 = str(metadata.get("uncompressed_sha256") or "").strip()
        if not expected_sha256:
            raise CommandError(
                f"Backup {blob_name} carries no uncompressed_sha256 integrity metadata; refusing to import unverified state."
            )

        # Pass one: recompute the uncompressed digest. Nothing is written and
        # nothing is imported, so a corrupt or truncated object dies here.
        # Digest-phase failures are artifact/compiler problems, not transport
        # problems: an unreadable or corrupt object must surface as a
        # backup-integrity CommandError rather than a raw traceback, or the
        # operator can misread artifact corruption as tooling failure.
        try:
            total_bytes, actual_sha256 = self._digest_download(blob)
        except CommandError:
            raise
        except Exception as exc:
            raise CommandError(
                f"Backup {blob_name} could not be read or decompressed for verification ({exc!r}). "
                "The artifact is corrupt or inaccessible; refusing to import unverified state."
            ) from exc
        if actual_sha256 != expected_sha256:
            raise CommandError(
                f"Backup integrity mismatch for {blob_name}: metadata sha256 {expected_sha256[:12]}… "
                f"but recompressed stream digests to {actual_sha256[:12]}…. Refusing to import."
            )
        self.stdout.write(f"Verified {blob_name}: {total_bytes} uncompressed bytes, sha256 matches export metadata.")

        if dry_run:
            self.stdout.write("Dry run complete; no import performed.")
            return

        # Pass two: stream the verified payload into /import. The second
        # download is deliberate — hashing must finish before any byte reaches
        # the database, and memory-backed /tmp cannot spool large exports.
        self._stream_import(
            http_url,
            surreal_user,
            surreal_pass,
            surreal_ns,
            surreal_db,
            blob,
            wipe=wipe,
            timeout=float(options["timeout"]),
        )
        self.stdout.write(f"Imported {blob_name} into {surreal_ns}/{surreal_db} ({total_bytes} uncompressed bytes).")

    def _decompressed_chunks(self, blob) -> Iterator[bytes]:
        """Yield gzip-decompressed backup content without touching disk."""
        with blob.open("rb") as raw_in, gzip.GzipFile(fileobj=raw_in, mode="rb") as gz_in:
            while chunk := gz_in.read(CHUNK_SIZE):
                yield chunk

    def _digest_download(self, blob) -> tuple[int, str]:
        total_bytes = 0
        digest = hashlib.sha256()
        for chunk in self._decompressed_chunks(blob):
            total_bytes += len(chunk)
            digest.update(chunk)
        if total_bytes == 0:
            raise CommandError(f"Backup {blob.name} decompressed to zero bytes; refusing to import an empty snapshot.")
        return total_bytes, digest.hexdigest()

    def _stream_import(
        self,
        http_url: str,
        user: str,
        password: str,
        ns: str,
        db: str,
        blob,
        *,
        wipe: bool = False,
        timeout: float = 300.0,
    ) -> None:
        # Pre-define namespace and database so imports into a fresh or
        # recovered instance behave like the bootstrap schema application.
        # IF NOT EXISTS keeps the pre-definitions idempotent across retries.
        auth = (user, password) if user else None
        headers = {"surreal-ns": ns, "surreal-db": db, "Accept": _JSON_MIME}
        # Phase tracking: a transport failure before the import request means
        # no import ever began, so reporting partial-import state would send the
        # operator towards --wipe remediation for corruption that cannot exist.
        phase = "setup"
        try:
            with httpx.Client(base_url=http_url, auth=auth, timeout=timeout) as client:
                # Round-15 RESTORE-F2: the runbook now carries the quiesce
                # procedure, but the command itself must say it too — a
                # live request or scheduler-fired task writing into the
                # wiped/fresh database mid-import collides with the export's
                # explicit-id INSERTs and strands the recovery in partial
                # state. The command cannot enforce the quiesce (it runs
                # outside the production workload identity by design), so it
                # warns loudly at the point of no return instead.
                if not is_loopback_host(urlparse(http_url).hostname or ""):
                    self.stderr.write(
                        "WARNING: ensure the application is quiesced (web/worker scaled to zero or a "
                        "maintenance window) before this import — live writes into the target mid-import "
                        "abort the stream and strand recovery in partial state. See the restore runbook."
                    )
                self._prepare_target(client, ns, db, wipe=wipe)
                phase = "import"
                resp = client.post(
                    "/import",
                    content=sanitize_export_stream(self._decompressed_chunks(blob)),
                    headers={**headers, "Content-Type": "text/plain"},
                )
        except CommandError:
            raise
        except _HTTPError as exc:
            raise self._transport_error_command_error(phase, exc) from exc
        except Exception as exc:
            # The import body streams lazily: the second GCS download and gzip
            # decompression run while httpx iterates the request content, so a
            # mid-import blob read failure or gzip corruption surfaces here as a
            # raw google.api_core/gzip exception — not an httpx error. Without
            # this mapping the operator gets an unmanaged traceback with no
            # partial-state guidance, and a naive plain retry collides on the
            # explicit record ids of the rows already committed.
            raise self._transport_error_command_error(phase, exc) from exc
        if resp.status_code != 200:
            raise CommandError(
                f"Import failed with status {resp.status_code}: {resp.text[:500]}. Statements before the failure "
                "point are committed; a plain retry will collide on already-imported rows — use --wipe or a "
                "fresh target."
            )

    def _prepare_target(self, client, ns: str, db: str, *, wipe: bool) -> None:
        """Define the target scope, then wipe or preflight it before import."""
        ns_resp = client.post(
            "/sql", content=f"DEFINE NAMESPACE IF NOT EXISTS `{ns}`;".encode(), headers={"Accept": _JSON_MIME}
        )
        db_resp = client.post(
            "/sql",
            content=f"DEFINE DATABASE IF NOT EXISTS `{db}`;".encode(),
            headers={"surreal-ns": ns, "Accept": _JSON_MIME},
        )
        for label, scope_resp in (("namespace", ns_resp), ("database", db_resp)):
            if scope_resp.status_code != 200:
                raise CommandError(
                    f"Could not prepare the target {label} (status {scope_resp.status_code}): "
                    f"{scope_resp.text[:300]}. Check credentials and target scope before retrying."
                )
            # HTTP 200 is not sufficient: the per-statement envelope can still
            # carry ERR (auth scope, engine drift), and proceeding means the
            # import dies later against an undefined scope with misleading
            # remediation guidance.
            self._raise_on_err_envelope(scope_resp, f"DEFINE {label.upper()} preparation")
        if not wipe:
            self._preflight_empty_target(client, ns, db)
            return
        # REMOVE + recreate makes retry-after-partial-failure correct:
        # export INSERT statements carry explicit record ids and abort
        # on collision, so a partially-imported database can never be
        # re-imported into as-is. Integrity has already been verified
        # at this point, so the wipe never destroys state for a backup
        # that cannot be imported.
        wipe_resp = client.post(
            "/sql",
            # IF EXISTS keeps the wipe idempotent for fresh targets:
            # a bare REMOVE errors NotFound when the database was
            # never created, which the statement-envelope check would
            # correctly-but-unhelpfully fatal on. Any remaining ERR
            # after IF EXISTS is genuinely fatal (e.g. the DEFINE hit
            # AlreadyExists because the REMOVE failed for real).
            content=f"REMOVE DATABASE IF EXISTS `{db}`; DEFINE DATABASE `{db}`;".encode(),
            headers={"surreal-ns": ns, "Accept": _JSON_MIME},
        )
        if wipe_resp.status_code != 200:
            raise CommandError(
                f"Wipe of database {db!r} failed (status {wipe_resp.status_code}): {wipe_resp.text[:300]}. "
                "The target is untouched by the import; investigate before retrying."
            )
        self._raise_if_wipe_failed(wipe_resp, db)

    @staticmethod
    def _transport_error_command_error(phase: str, exc: Exception) -> CommandError:
        """Classify a transport failure by the phase in which it occurred.

        A timeout during namespace/database preparation or the wipe leg means
        the import request was never sent — reporting partial-import state
        would misdirect the operator towards --wipe remediation for corruption
        that cannot exist.
        """
        if phase != "import":
            return CommandError(
                f"{phase.capitalize()} transport failed ({exc!r}) before the import request was ever sent; "
                "no import began, so the target holds no partial import state. Investigate connectivity "
                "and credentials, then retry."
            )
        return CommandError(
            f"Import transport failed partway ({exc!r}). The engine applies statements sequentially and "
            "commits everything before the failure point, so the target may hold partial state; export "
            "INSERT statements collide with already-imported rows, making a plain retry impossible. "
            "Retry with --wipe (and --wipe-confirm) or restore into a fresh database."
        )

    @staticmethod
    def _raise_on_err_envelope(resp, operation: str) -> None:
        """Abort when any statement in a /sql response failed at the engine.

        /sql returns HTTP 200 even when individual statements fail — the
        per-statement envelope carries status: "ERR" — so HTTP status alone is
        never sufficient evidence of success for any statement leg.
        """
        try:
            entries = resp.json()
        except ValueError:
            entries = None
        if entries is not None and not isinstance(entries, list):
            entries = [entries]
        if entries is None or not all(isinstance(entry, dict) and "status" in entry for entry in entries):
            # An unparseable or shapeless envelope is inconclusive and must
            # fail closed: proceeding on a possibly-failed statement recreates
            # the exact failure this check exists to prevent. HTTP-200-with-
            # garbage is unexpected from the engine itself but possible
            # through a proxy or tunnel.
            raise CommandError(
                f"{operation} returned an unparseable envelope. "
                "The statement outcome is unknown; investigate before retrying."
            )
        errors = [entry.get("result") for entry in entries if entry.get("status") == "ERR"]
        if errors:
            raise CommandError(f"{operation} failed at the engine ({errors[0]!r}). Investigate before retrying.")

    @classmethod
    def _raise_if_wipe_failed(cls, wipe_resp, db: str) -> None:
        """Abort when any wipe statement failed at the engine.

        Proceeding to import after a failed REMOVE recreates the exact
        non-empty-target collision this flow exists to prevent.
        """
        try:
            cls._raise_on_err_envelope(wipe_resp, f"Wipe of database {db!r}")
        except CommandError as exc:
            raise CommandError(f"{exc} The target is untouched by the import.") from exc

    @staticmethod
    def _preflight_empty_target(client: httpx.Client, ns: str, db: str) -> None:
        """Fail fast when the target already holds tables and no wipe was requested.

        Export INSERT statements carry explicit record ids and abort on the first
        collision, so importing into a non-empty database is guaranteed to fail
        after burning both download passes. Surfacing that before the expensive
        transfer is cheaper and clearer than the inevitable mid-import error.
        """
        try:
            probe = client.post(
                "/sql",
                content=b"INFO FOR DB;",
                headers={"surreal-ns": ns, "surreal-db": db, "Accept": _JSON_MIME},
            )
        except _HTTPError:
            # A transport failure here is inconclusive — no import has started,
            # so falling through lets the import itself be the authority rather
            # than misreporting a phantom mid-import partial state.
            return
        if probe.status_code != 200:
            # An unscopable probe is inconclusive: fall through and let the
            # import itself be the authority rather than blocking recovery.
            return
        try:
            result = probe.json()
            entries = result if isinstance(result, list) else [result]
            first = entries[0] if entries and isinstance(entries[0], dict) else {}
            inner = first.get("result")
            tables = inner.get("tables") if isinstance(inner, dict) else None
        except ValueError, AttributeError:
            return
        if not isinstance(tables, dict):
            # Malformed payloads are inconclusive rather than blocking.
            return
        if tables:
            raise CommandError(
                f"Target database {ns}/{db} already defines {len(tables)} table(s). Export INSERT statements "
                "abort on the first record-id collision, so importing here cannot succeed. Pass --wipe with "
                "--wipe-confirm to replace the database contents, or restore into a fresh database."
            )
