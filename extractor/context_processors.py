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

from __future__ import annotations

import logging
import os
from typing import Any

from django.conf import settings
from django.http import HttpRequest

from extractor.models import SystemSettings

logger = logging.getLogger(__name__)


def _read_file_version(file_path: str) -> str | None:
    try:
        with open(file_path, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return None


def resolve_release_version() -> str:
    if env_ver := os.environ.get("RELEASE_VERSION"):
        return env_ver.lstrip("v")

    file_val = _read_file_version(os.path.join(settings.BASE_DIR, "VERSION"))
    if file_val:
        return file_val if file_val.count(".") == 2 else f"{file_val}.0"

    return "0.0.0"


def _resolve_ref_from_packed_refs(git_dir: str, target_ref: str) -> str | None:
    packed_refs_file = os.path.join(git_dir, "packed-refs")
    if not os.path.isfile(packed_refs_file):
        return None
    try:
        with open(packed_refs_file, encoding="utf-8") as pf:
            for line in pf:
                line = line.strip()
                if line and not line.startswith(("#", "^")) and " " in line:
                    sha_part, ref_part = line.split(" ", 1)
                    if ref_part.strip() == target_ref:
                        return sha_part[:7]
    except OSError:
        return None
    return None


def _resolve_ref_from_loose_file(git_dir: str, rel_path: str) -> str | None:
    clean_rel_path = rel_path.replace("\\", "/").strip()
    if ".." in clean_rel_path.split("/"):
        return None
    ref_path = os.path.normpath(os.path.join(git_dir, clean_rel_path))
    real_git_dir = os.path.abspath(git_dir)
    real_ref_path = os.path.abspath(ref_path)
    if not real_ref_path.startswith(real_git_dir) or not os.path.isfile(real_ref_path):
        return None
    try:
        with open(real_ref_path, encoding="utf-8") as f:
            return f.read().strip()[:7]
    except OSError:
        return None


def _read_git_head_sha(git_dir: str) -> str | None:
    head_file = os.path.join(git_dir, "HEAD")
    if not os.path.isfile(head_file):
        return None
    try:
        with open(head_file, encoding="utf-8") as f:
            ref = f.read().strip()
    except OSError:
        return None

    if not ref.startswith("ref: refs/"):
        return ref[:7] if len(ref) >= 7 and "/" not in ref else None

    clean_target = ref[5:].strip()
    return _resolve_ref_from_loose_file(git_dir, clean_target) or _resolve_ref_from_packed_refs(git_dir, clean_target)


def resolve_commit_sha() -> str:
    if env_sha := os.environ.get("COMMIT_SHA") or os.environ.get("SHORT_SHA") or os.environ.get("BUILD_SHA"):
        return env_sha[:7]

    git_dir = os.path.join(settings.BASE_DIR, ".git")
    return _read_git_head_sha(git_dir) or "unknown"


def system_settings(request: HttpRequest) -> dict[str, Any]:
    """
    Inject the shared template context: the SystemSettings row (display-only —
    it degrades to None during a backend outage so error pages still render,
    while enforcement callers read SystemSettings directly and fail closed),
    the public Supabase client config, release identity, the Turnstile site
    key, and the opaque realtime owner topic derived from the session.
    """
    try:
        settings_obj = SystemSettings.get_or_create_settings()
    except Exception as exc:
        # This value is display-only. Enforcement callers use SystemSettings
        # directly and still fail closed; the outage page must remain renderable.
        logger.warning("[Context] System settings unavailable for template context: %s", exc)
        settings_obj = None
    from extractor.utils import realtime_owner_topic

    return {
        "system_settings": settings_obj,
        "SUPABASE_URL": getattr(settings, "SUPABASE_URL", ""),
        "SUPABASE_PUBLIC_KEY": getattr(settings, "SUPABASE_PUBLIC_KEY", ""),
        # The realtime owner token is an opaque keyed digest, never the raw
        # subject-UUID: topics on the public channel must not be derivable
        # from a known identity (round-11 F1).
        "REALTIME_OWNER_TOPIC": realtime_owner_topic((getattr(request, "session", None) or {}).get("supabase_user_id")),
        "RELEASE_VERSION": resolve_release_version(),
        "COMMIT_SHA": resolve_commit_sha(),
        "CF_TURNSTILE_SITE_KEY": getattr(settings, "CF_TURNSTILE_SITE_KEY", ""),
    }
