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

"""Off-host gzip-compressed SurrealDB backup Cloud Run Job command (stored in encrypted GCS)."""

from __future__ import annotations

import gzip
import hashlib
import logging
import os
import uuid
from datetime import UTC, datetime

import httpx
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from google.cloud import storage

from extractor.management.commands._surreal_backup_common import normalize_offhost_http_url

logger = logging.getLogger(__name__)


def _cleanup_staging_object(staging_blob) -> None:
    """Best-effort staging deletion — failure preserves the artifact for recovery."""
    try:
        staging_blob.delete()
    except Exception:
        logger.warning("[Backup] Failed to delete staging object %s", staging_blob.name)


class Command(BaseCommand):
    help = "Export SurrealDB namespace/database snapshot and upload to BACKUP_BUCKET_NAME."

    def handle(self, *args, **options):
        backup_bucket = (settings.BACKUP_BUCKET_NAME or os.getenv("BACKUP_BUCKET_NAME", "")).strip()
        surreal_url = os.getenv("SURREAL_URL", "").strip()
        surreal_user = os.getenv("SURREAL_USER", "").strip()
        surreal_pass = os.getenv("SURREAL_PASS", "").strip()
        surreal_ns = os.getenv("SURREAL_NS", "korda").strip()
        surreal_db = os.getenv("SURREAL_DB", "extractor").strip()

        if not backup_bucket or not surreal_url:
            raise CommandError("BACKUP_BUCKET_NAME and SURREAL_URL are required.")

        try:
            http_url = normalize_offhost_http_url(surreal_url)
        except ValueError as exc:
            raise CommandError(str(exc)) from exc
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        blob_name = f"backups/{surreal_ns}/{surreal_db}/{stamp}.surql.gz"
        # staging/ is the only prefix where the runtime identity holds
        # get/delete/update (IAM-conditioned); backups/ stays write-only.
        # The stamp is second-resolution, so two overlapping runs (scheduler
        # retry + manual invocation) would otherwise stream into the same
        # staging object and interleave their gzip bytes; the uuid suffix
        # keeps every run's staging object private to that run.
        staging_name = f"staging/{surreal_ns}/{surreal_db}/{stamp}-{uuid.uuid4().hex[:8]}.surql.gz"

        client = storage.Client()
        bucket = client.bucket(backup_bucket)
        # Stream to a staging object first: if the export fails mid-stream the
        # final backup name never holds a truncated snapshot (AUD-359). On
        # success the staging object is server-side copied to the final name.
        staging_blob = bucket.blob(staging_name)
        try:
            total_bytes, sha256_hex = self._stream_export(
                http_url, surreal_user, surreal_pass, surreal_ns, surreal_db, staging_blob
            )
        except CommandError:
            _cleanup_staging_object(staging_blob)
            raise
        except Exception as exc:
            _cleanup_staging_object(staging_blob)
            raise CommandError(f"SurrealDB backup failed: {exc}") from exc

        # Record integrity metadata on the staging object BEFORE promotion:
        # objects.copy carries metadata to the destination, and the runtime
        # identity has no storage.objects.update on backups/ (write-only).
        staging_blob.metadata = {
            "surreal_ns": surreal_ns,
            "surreal_db": surreal_db,
            "exported_at": stamp,
            "uncompressed_bytes": str(total_bytes),
            "uncompressed_sha256": sha256_hex,
            # The producing release pins the restore floor: backups written by a
            # newer image can carry schema-evolved export shapes (scalar-union
            # wildcard definitions) that a stale restore checkout cannot
            # sanitize — the operator path requires same-or-newer restore code,
            # and this metadata is the only durable evidence of what produced
            # the artifact.
            "release_version": settings.APP_VERSION,
        }
        staging_blob.patch()

        try:
            # if_generation_match=0 is a destination precondition: the copy
            # fails rather than overwriting an existing final backup, so two
            # same-second runs cannot race the promotion either — the loser
            # fails loudly instead of silently clobbering or entangling the
            # immutable artifact.
            bucket.copy_blob(staging_blob, bucket, blob_name, if_generation_match=0)
        except Exception:
            # Preserve the staging object on copy failure: it is the only
            # complete copy of a successfully finished export, and deleting
            # it would destroy the forensic/retry artifact. Operator cleanup
            # is possible because the staging/ IAM condition covers delete.
            logger.exception(
                "[Backup] Promotion to %s failed; preserving staging object %s for operator recovery",
                blob_name,
                staging_blob.name,
            )
            raise
        else:
            _cleanup_staging_object(staging_blob)
        self.stdout.write(
            f"Uploaded SurrealDB backup to gs://{backup_bucket}/{blob_name} "
            f"({total_bytes} uncompressed bytes, sha256:{sha256_hex[:12]}…)"
        )

    def _stream_export(
        self, http_url: str, surreal_user: str, surreal_pass: str, surreal_ns: str, surreal_db: str, staging_blob
    ) -> tuple[int, str]:
        """Stream the gzip-compressed /export response into the staging blob."""
        # Stream gzip -> GCS directly: Cloud Run /tmp is memory-backed, so
        # spooling a large export through a temp file can OOM the 1Gi job.
        total_bytes = 0
        digest = hashlib.sha256()
        with (
            httpx.stream(
                "GET",
                f"{http_url}/export",
                auth=(surreal_user, surreal_pass) if surreal_user else None,
                headers={"surreal-ns": surreal_ns, "surreal-db": surreal_db},
                timeout=300.0,
            ) as resp,
            staging_blob.open("wb", content_type="application/gzip", timeout=300) as raw_out,
            gzip.GzipFile(fileobj=raw_out, mode="wb") as gz_out,
        ):
            resp.raise_for_status()
            for chunk in resp.iter_bytes(chunk_size=65536):
                total_bytes += len(chunk)
                digest.update(chunk)
                gz_out.write(chunk)
        if total_bytes == 0:
            raise CommandError("SurrealDB /export returned an empty snapshot; aborting backup upload.")
        return total_bytes, digest.hexdigest()
