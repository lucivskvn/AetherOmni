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

Split out of ``file_utils.py``. ``GS_BUCKET_NAME`` must be configured
explicitly via environment variable or GCP Secret Manager — there is no
hardcoded fallback bucket.
"""

from __future__ import annotations

from django.conf import settings


def get_gcs_bucket():
    from django.core.exceptions import ImproperlyConfigured
    from google.cloud import storage  # type: ignore[attr-defined]

    # DEBT-03 fix: never silently fall back to a hardcoded bucket name.
    # GS_BUCKET_NAME MUST be explicitly set via env var / Secret Manager.
    bucket_name = getattr(settings, "GS_BUCKET_NAME", None)
    if not bucket_name:
        raise ImproperlyConfigured(
            "GS_BUCKET_NAME is not configured. Set it via environment variable or GCP Secret Manager."
        )
    client = storage.Client()
    return client.bucket(bucket_name)
