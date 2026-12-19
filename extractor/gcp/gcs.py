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


# Impersonated signing credentials memoized per service account. Without the
# cache every signed URL mints a fresh generateAccessToken round-trip — quiz
# grading signs per evidence card, so one submission could fan out dozens of
# blocking IAM calls and burn the generateAccessToken/signBlob quota.
_IMPERSONATED_CACHE: dict[str, Any] = {}
# Safety margin so a token handed to signBlob never sits at the edge of expiry.
_IMPERSONATED_REFRESH_MARGIN_SECONDS = 300


def _impersonated_signing_token(creds: Any, email: str, request: Any) -> str | None:
    """Return a cloud-platform-scoped impersonated token, memoized per account.

    The signed URL's own validity is independent of the signing token's
    lifetime, so the cache always mints the maximum one-hour lifetime and
    refreshes only when the cached credential is expired or inside the safety
    margin. google-auth credentials serialize refresh internally, so worst-case
    concurrent refreshes are duplicate mints, never corruption.
    """
    from google.auth import impersonated_credentials

    impersonated = _IMPERSONATED_CACHE.get(email)
    if impersonated is None:
        impersonated = impersonated_credentials.Credentials(
            source_credentials=creds,
            target_principal=email,
            target_scopes=["https://www.googleapis.com/auth/cloud-platform"],
            lifetime=3600,
        )
        _IMPERSONATED_CACHE[email] = impersonated
    from datetime import UTC, datetime

    now = datetime.now(UTC)
    expiry = getattr(impersonated, "expiry", None)
    if expiry is not None and expiry.tzinfo is None:
        # google-auth migrated expiry from naive-UTC to tz-aware across 2.x;
        # normalizing keeps the comparison correct on either shape.
        expiry = expiry.replace(tzinfo=UTC)
    needs_refresh = not getattr(impersonated, "valid", False) or (
        expiry is not None and (expiry - now).total_seconds() < _IMPERSONATED_REFRESH_MARGIN_SECONDS
    )
    if needs_refresh or not getattr(impersonated, "token", None):
        impersonated.refresh(request)
    return cast(str | None, getattr(impersonated, "token", None))


def _iam_signing_kwargs(client: Any) -> dict[str, str]:
    """Resolve service_account_email/access_token for IAM-based URL signing.

    Metadata-server access tokens do not always carry a scope the IAM signBlob
    API accepts (ACCESS_TOKEN_SCOPE_INSUFFICIENT in production), which silently
    killed every extraction signing attempt. The canonical Cloud Run pattern is
    self-impersonation: generateAccessToken mints a cloud-platform-scoped token
    for the runtime account — authorized because Pulumi grants the account
    token-creator on itself — and signBlob then authenticates with that token
    instead of the ambient one. Falls back to the ambient token when
    impersonation itself is unavailable (e.g. local user credentials without
    token-creator on the runtime account).
    """
    creds = getattr(client, "_credentials", None)
    if creds is None or hasattr(creds, "signer"):
        return {}
    import google.auth.transport.requests

    request = google.auth.transport.requests.Request()
    if not getattr(creds, "valid", False) or not getattr(creds, "token", None):
        creds.refresh(request)
    email = getattr(creds, "service_account_email", None)
    if not email:
        return {}
    try:
        token = _impersonated_signing_token(creds, email, request)
        if token:
            return {"service_account_email": email, "access_token": token}
        return {}
    except Exception as impersonation_exc:
        # Only the exception type is safe to log — transport error messages can
        # echo request metadata that includes credential material.
        logger.info(
            "[GCS] Impersonated signing unavailable for %s (%s), falling back to ambient token",
            email,
            type(impersonation_exc).__name__,
        )
        if getattr(creds, "token", None):
            return {"service_account_email": email, "access_token": creds.token}
        return {}


class SigningConfigurationError(RuntimeError):
    """The signing identity lacks the authority to sign — a platform-level
    misconfiguration (missing signBlob/iam signing permission, wrong service
    account), not a per-object condition. Distinct from transient failures so
    consumers can classify: retrying is correct (redelivery converges once
    ops repairs IAM) but the loop must be observable rather than generic."""


class SigningUnavailableError(RuntimeError):
    """Transient signing failure — network blip, IAM API unavailability."""


def generate_v4_signed_url(
    gcs_uri: str, *, generation: int | str | None = None, expiration_minutes: int = 15, strict: bool = False
) -> str | None:
    """Generate a short-lived GCS V4 signed URL, optionally pinned to an object generation.

    Default mode preserves the historical contract: malformed URIs and every
    signing failure collapse to ``None``. ``strict=True`` instead raises —
    ``ValueError`` for malformed URIs (permanent, per-input), and
    ``SigningConfigurationError``/``SigningUnavailableError`` for signing
    failures — so callers whose retry semantics differ by failure class can
    classify deliberately instead of looping a generic RuntimeError.
    """
    if not gcs_uri or not gcs_uri.startswith("gs://"):
        if strict:
            raise ValueError(f"Not a gs:// URI: {gcs_uri!r}")
        return None
    bucket_name, _, blob_name = gcs_uri[5:].partition("/")
    if not bucket_name or not blob_name:
        if strict:
            raise ValueError(f"Malformed gs:// URI: {gcs_uri!r}")
        return None
    try:
        client = get_storage_client()
        blob = client.bucket(bucket_name).blob(blob_name)
        kwargs: dict[str, Any] = {
            "version": "v4",
            "expiration": timedelta(minutes=expiration_minutes),
            "method": "GET",
        }
        if generation is not None:
            kwargs["generation"] = str(generation)
        signing = _iam_signing_kwargs(client)
        kwargs.update(signing)
        return cast(str | None, blob.generate_signed_url(**kwargs))
    except Exception as exc:
        if strict:
            if _is_signing_authority_failure(exc):
                raise SigningConfigurationError(f"Signing identity cannot sign {gcs_uri}: {exc}") from exc
            raise SigningUnavailableError(f"Transient signing failure for {gcs_uri}: {exc}") from exc
        logger.warning("[GCS] Failed to sign V4 URL for %s: %s", gcs_uri, exc)
        return None


def _is_signing_authority_failure(exc: Exception) -> bool:
    """Distinguish permanent IAM-authority failures from transient ones.

    google-cloud signing failures surface as Forbidden/Unauthorized when the
    signBlob call or credential lacks permission; transport-level and 5xx
    outcomes are transient. Falls back to message inspection for credentials
    library errors that do not carry API status codes.
    """
    try:
        from google.api_core.exceptions import Forbidden, Unauthorized

        if isinstance(exc, (Forbidden, Unauthorized)):
            return True
    except ImportError:  # pragma: no cover - google api core is a hard dependency
        pass
    message = str(exc).lower()
    return ("permission" in message and "signblob" in message) or ("iamcredentials" in message and "denied" in message)
