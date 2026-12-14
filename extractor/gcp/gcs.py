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

"""Google Cloud Storage bucket access helpers.

``GS_BUCKET_NAME`` must be configured
explicitly via environment variable or GCP Secret Manager — there is no
hardcoded fallback bucket.

Error contract: raises ``ImproperlyConfigured`` when ``GS_BUCKET_NAME`` is
unset (fail-closed); signed-URL helpers return ``None`` for malformed
``gs://`` input rather than raising.
"""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any, cast

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured

logger = logging.getLogger(__name__)


def get_gcs_bucket() -> Any:
    """Return the configured GCS bucket; raises ``ImproperlyConfigured`` when unset (fail-closed)."""
    # DEBT-03 fix: never silently fall back to a hardcoded bucket name.
    # GS_BUCKET_NAME MUST be explicitly set via env var / Secret Manager.
    bucket_name = getattr(settings, "GS_BUCKET_NAME", None)
    if not bucket_name:
        raise ImproperlyConfigured(
            "GS_BUCKET_NAME is not configured. Set it via environment variable or GCP Secret Manager."
        )
    return get_storage_client().bucket(bucket_name)


_STORAGE_CLIENT_CACHE: dict[str, Any] = {}


def get_storage_client() -> Any:
    """Return the process-memoized ``google.cloud.storage.Client`` (lazy import keeps GCS optional)."""
    if "client" not in _STORAGE_CLIENT_CACHE:
        import google.cloud.storage as storage

        _STORAGE_CLIENT_CACHE["client"] = storage.Client()
    return _STORAGE_CLIENT_CACHE["client"]


def generate_v4_signed_url(
    gcs_uri: str, *, generation: int | str | None = None, expiration_minutes: int = 15
) -> str | None:
    """Generate a short-lived GCS V4 signed URL, optionally pinned to an object generation."""
    if not gcs_uri or not gcs_uri.startswith("gs://"):
        return None
    try:
        bucket_name, _, blob_name = gcs_uri[5:].partition("/")
        if not bucket_name or not blob_name:
            return None
        client = get_storage_client()
        blob = client.bucket(bucket_name).blob(blob_name)
        kwargs: dict[str, Any] = {
            "version": "v4",
            "expiration": timedelta(minutes=expiration_minutes),
            "method": "GET",
        }
        if generation is not None:
            kwargs["generation"] = str(generation)
        creds = getattr(client, "_credentials", None)
        if creds is not None and not hasattr(creds, "signer"):
            if not getattr(creds, "valid", False) or not getattr(creds, "token", None):
                import google.auth.transport.requests

                creds.refresh(google.auth.transport.requests.Request())
            if getattr(creds, "service_account_email", None) and getattr(creds, "token", None):
                kwargs["service_account_email"] = creds.service_account_email
                kwargs["access_token"] = creds.token
        return cast(str | None, blob.generate_signed_url(**kwargs))
    except Exception as exc:
        logger.warning("[GCS] Failed to sign V4 URL for %s: %s", gcs_uri, exc)
        return None
