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

Integrity is verified before any byte reaches the database: pass one streams
the download once to recompute the uncompressed SHA-256 and compare it against
the export-time object metadata, and only a matching hash unlocks pass two,
which streams the decompressed payload into ``/import``. Cloud Run ``/tmp`` is
memory-backed, so nothing spools through disk; the cost is a second download
of an object that restore operations already accept as expensive.
"""

from __future__ import annotations

import gzip
import hashlib
import logging
import os
from collections.abc import Iterator

import httpx
from django.core.management.base import BaseCommand, CommandError
from google.cloud import storage

logger = logging.getLogger(__name__)

CHUNK_SIZE = 65536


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

    def handle(self, *args, **options):
        backup_bucket = os.getenv("BACKUP_BUCKET_NAME", "").strip()
        surreal_url = os.getenv("SURREAL_URL", "").strip()
        surreal_user = os.getenv("SURREAL_USER", "").strip()
        surreal_pass = os.getenv("SURREAL_PASS", "").strip()
        surreal_ns = os.getenv("SURREAL_NS", "korda").strip()
        surreal_db = os.getenv("SURREAL_DB", "extractor").strip()
        if not backup_bucket or not surreal_url:
            raise CommandError("BACKUP_BUCKET_NAME and SURREAL_URL are required.")

        blob_name = str(options["backup"]).strip()
        if not blob_name.startswith("backups/") or not blob_name.endswith(".surql.gz") or ".." in blob_name:
            raise CommandError("--backup must name a backups/…/*.surql.gz object.")
        dry_run = bool(options["dry_run"])
        if not dry_run and not options["confirm_restore"]:
            raise CommandError(
                "Restoring overwrites live data; pass --confirm-restore or use --dry-run to inspect first."
            )

        normalized_url = surreal_url.rstrip("/").removesuffix("/rpc")
        if normalized_url.startswith("wss://"):
            http_url = "https://" + normalized_url.removeprefix("wss://")
        elif normalized_url.startswith("https://"):
            http_url = normalized_url
        else:
            raise CommandError("SURREAL_URL must use wss:// or https:// for off-host backup restores.")

        client = storage.Client()
        blob = client.bucket(backup_bucket).blob(blob_name)
        blob.reload()
        metadata = blob.metadata or {}
        expected_sha256 = str(metadata.get("uncompressed_sha256") or "").strip()
        if not expected_sha256:
            raise CommandError(
                f"Backup {blob_name} carries no uncompressed_sha256 integrity metadata; refusing to import unverified state."
            )

        # Pass one: recompute the uncompressed digest. Nothing is written and
        # nothing is imported, so a corrupt or truncated object dies here.
        total_bytes, actual_sha256 = self._digest_download(blob)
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
        self._stream_import(http_url, surreal_user, surreal_pass, surreal_ns, surreal_db, blob)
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

    def _stream_import(self, http_url: str, user: str, password: str, ns: str, db: str, blob) -> None:
        # Pre-define namespace and database so imports into a fresh or
        # recovered instance behave like the bootstrap schema application.
        auth = (user, password) if user else None
        headers = {"surreal-ns": ns, "surreal-db": db, "Accept": "application/json"}
        with httpx.Client(base_url=http_url, auth=auth, timeout=300.0) as client:
            client.post("/sql", content=f"DEFINE NAMESPACE `{ns}`;".encode(), headers={"Accept": "application/json"})
            client.post(
                "/sql",
                content=f"DEFINE DATABASE `{db}`;".encode(),
                headers={"surreal-ns": ns, "Accept": "application/json"},
            )
            resp = client.post(
                "/import",
                content=self._decompressed_chunks(blob),
                headers={**headers, "Content-Type": "text/plain"},
            )
        if resp.status_code != 200:
            raise CommandError(f"Import failed with status {resp.status_code}: {resp.text[:500]}")
