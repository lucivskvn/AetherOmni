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

"""Cloud Run / GCP deployment control-plane helpers.

Error contract: functions return ``None`` when a target service or optional
configuration is absent; ``ValueError`` signals invalid required
configuration; upstream HTTP/subprocess failures propagate so callers can
surface them.
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess  # nosec B404
import sys
import urllib.request
from typing import Any, NamedTuple, cast

from extractor.request_utils import APPLICATION_JSON
from extractor.utils import KNATIVE_MIN_SCALE, validate_url_scheme

logger = logging.getLogger(__name__)

GCP_TOKEN_RE = re.compile(r"^[a-z0-9][-a-z0-9_]{0,62}$")


def sanitize_gcp_token(val: str | None, default: str = "") -> str:
    """Sanitize GCP project, region, or service identifier to safe alphanumeric tokens."""
    if not val:
        return default
    token = str(val).strip().lower()
    if GCP_TOKEN_RE.match(token):
        return token
    # Strip any non-allowed characters, then any leading -/_ so the token is a
    # valid GCP identifier start (AUD-386).
    cleaned = re.sub(r"[^a-z0-9_-]", "", token).lstrip("-_")[:63]
    return cleaned if cleaned else default


def _get_subprocess_env():
    env = os.environ.copy()
    try:
        import pwd

        # Restore true user home directory to allow gcloud fallback to find user credentials
        env["HOME"] = pwd.getpwuid(os.getuid()).pw_dir
    except ImportError, KeyError, AttributeError:
        env["HOME"] = os.path.expanduser("~")
    return env


def _get_ann_value(annotations_dicts, keys):
    for ann in annotations_dicts:
        for key in keys:
            if key in ann:
                try:
                    return int(ann[key])
                except (ValueError, TypeError) as num_err:
                    logger.debug(
                        "[Deployment] Could not parse scaling annotation '%s' value '%s': %s", key, ann[key], num_err
                    )
    return None


def _collect_annotations(config: dict) -> list[dict]:
    """Helper to cleanly extract annotation dicts from spec and metadata without deep nesting."""
    ann_dicts = []
    spec_ann = config.get("spec", {}).get("template", {}).get("metadata", {}).get("annotations", {})
    if isinstance(spec_ann, dict) and spec_ann:
        ann_dicts.append(spec_ann)
    meta_ann = config.get("metadata", {}).get("annotations", {})
    if isinstance(meta_ann, dict) and meta_ann:
        ann_dicts.append(meta_ann)
    return ann_dicts


def extract_knative_scaling(config: dict | None, default_min: int, default_max: int) -> tuple[int, int]:
    """Safely extracts min and max scaling values from Knative configuration.

    Supports both Knative standards and GCP-native (run.googleapis.com) annotations
    at both the service metadata level and the revision template metadata level.
    """
    if not config or not isinstance(config, dict):
        return default_min, default_max

    annotations_dicts = _collect_annotations(config)

    min_keys = [KNATIVE_MIN_SCALE, "run.googleapis.com/minScale"]
    max_keys = ["autoscaling.knative.dev/maxScale", "run.googleapis.com/maxScale"]

    min_val = _get_ann_value(annotations_dicts, min_keys)
    max_val = _get_ann_value(annotations_dicts, max_keys)

    return (
        default_min if min_val is None else min_val,
        default_max if max_val is None else max_val,
    )


def _query_metadata_server(path):
    import urllib.request

    try:
        req = urllib.request.Request(
            f"http://metadata.google.internal/computeMetadata/v1/{path}",
            headers={"Metadata-Flavor": "Google"},
        )
        with urllib.request.urlopen(req, timeout=1) as response:  # nosec B310 # nosemgrep: python.lang.security.audit.dynamic-urllib-use-detected.dynamic-urllib-use-detected -- Fixed Google metadata host; path selected by internal callers.
            return response.read().decode("utf-8").strip()
    except OSError as meta_err:
        logger.debug("[Deployment] Metadata server lookup for %s failed: %s", path, meta_err)
        return None


def _detect_gcloud_project_id() -> str | None:
    try:
        res = subprocess.run(
            ["gcloud", "config", "get-value", "project"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )  # nosec B603 B607
        if res.returncode == 0 and res.stdout.strip():
            logger.info("[Deployment] Auto-detected local gcloud project ID: %s", res.stdout.strip())
            return res.stdout.strip()
    except (subprocess.SubprocessError, OSError) as proc_err:
        logger.debug("[Deployment] gcloud CLI project lookup skipped: %s", proc_err)
    return None


def _fetch_gcp_region():
    region_full = _query_metadata_server("instance/region")
    if region_full:
        return region_full.split("/")[-1]
    return None


# GCP project identity is immutable for the lifetime of a Cloud Run instance;
# cache the metadata-server lookups so per-task callers (e.g. every Cloud Tasks
# enqueue) do not pay an extra HTTP round-trip each time.
_PRODUCTION_GCP_CACHE: dict | None = None


def _resolve_production_gcp_ids(project_id, region):
    """Fill project/region from the GCP metadata server when env config is absent."""
    if not project_id:
        project_id = _query_metadata_server("project/project-id") or ""
        if not project_id:
            logger.debug("[Deployment] Metadata server unreachable (not on GCP)")

    if not os.getenv("GCP_REGION"):
        region = _fetch_gcp_region() or region
    return project_id, region


def _detect_production_gcp_project(project_id, region):
    global _PRODUCTION_GCP_CACHE
    if _PRODUCTION_GCP_CACHE is not None:
        return (
            _PRODUCTION_GCP_CACHE["project_id"],
            _PRODUCTION_GCP_CACHE["region"],
            _PRODUCTION_GCP_CACHE["project_number"],
        )

    project_id, region = _resolve_production_gcp_ids(project_id, region)
    project_number = _query_metadata_server("project/numeric-project-id")
    if not project_number:
        # Do not cache a failed numeric-project-id lookup: one transient
        # metadata-server hiccup would otherwise disable the deploy controller
        # until the instance restarts (AUD-286). Retry on the next call.
        logger.warning("[Deployment] numeric-project-id lookup failed; will retry on next call.")
        return project_id, region, project_number
    _PRODUCTION_GCP_CACHE = {"project_id": project_id, "region": region, "project_number": project_number}
    return project_id, region, project_number


def get_gcp_project_details() -> dict[str, str | None]:
    """Retrieves the GCP project ID and region from environment variables

    or the local GCP Metadata Server.
    Returns None for project_id if not configured (no hardcoded fallback).
    Skips metadata server in DEBUG mode to avoid blocking local developers.
    Also falls back to local gcloud CLI config for ease of local development.

    In non-DEBUG mode the metadata-server result is memoized into
    ``_PRODUCTION_GCP_CACHE`` on first call; subsequent calls reuse it.
    """
    from django.conf import settings as django_settings

    project_id = os.getenv("GCP_PROJECT_ID") or os.getenv("GCP_PROJECT", "")
    region = os.getenv("GCP_REGION", "asia-southeast1")
    project_number = None

    # Fallback to local gcloud config if not set in environment
    if not project_id:
        project_id = _detect_gcloud_project_id() or ""

    if not django_settings.DEBUG:
        project_id, region, project_number = _detect_production_gcp_project(project_id, region)

    return {
        "project_id": project_id or None,
        "project_number": project_number or project_id or None,
        "region": region,
        # Service names are configurable via environment variables so renaming
        # Cloud Run services (e.g. data-extractor-web -> korda-web) requires
        # only a YAML env var change, not a code change.
        "web_service": os.getenv("GCP_WEB_SERVICE") or getattr(django_settings, "GCP_WEB_SERVICE", "korda-web"),
        "worker_service": os.getenv("GCP_WORKER_SERVICE")
        or getattr(django_settings, "GCP_WORKER_SERVICE", "korda-worker"),
    }


def get_gcp_access_token() -> str | None:
    """
    Fetches an OAuth2 access token from the local GCP Metadata Server.
    Returns None immediately in DEBUG mode to avoid blocking local devs.
    """
    from django.conf import settings as django_settings

    if django_settings.DEBUG:
        logger.debug("[Deployment] Skipping metadata credential fetch in DEBUG mode.")
        return None

    try:
        req = urllib.request.Request(  # nosemgrep: python.lang.security.audit.insecure-transport.urllib.insecure-request-object.insecure-request-object -- Google metadata token endpoint requires HTTP and the Metadata-Flavor header.
            "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token",
            headers={"Metadata-Flavor": "Google"},
        )
        with urllib.request.urlopen(req, timeout=1) as response:  # nosec B310 # nosemgrep: python.lang.security.audit.dynamic-urllib-use-detected.dynamic-urllib-use-detected -- Fixed Google metadata token endpoint with a bounded timeout.
            data = json.loads(response.read().decode("utf-8"))
            return cast(str | None, data["access_token"])
    except Exception as exc:
        logger.debug("[Deployment] Metadata server unreachable: %s", exc)
        return None


class _GcpServiceContext(NamedTuple):
    """Sanitized Cloud Run target identifiers plus the access token."""

    service: str
    project_id: str
    project_namespace: str
    region: str
    token: str | None


def _resolved_gcp_context(service_name: str) -> _GcpServiceContext:
    """Resolve sanitized service/project/region identifiers and the access token.

    Raises ValueError when no GCP project is configured.
    """
    safe_service = sanitize_gcp_token(service_name, "korda-web")
    details = get_gcp_project_details()
    project_id = sanitize_gcp_token(details.get("project_id"))
    if not project_id:
        raise ValueError("GCP Project ID is not configured.")
    return _GcpServiceContext(
        service=safe_service,
        project_id=project_id,
        project_namespace=sanitize_gcp_token(details.get("project_number") or details.get("project_id")),
        region=sanitize_gcp_token(details.get("region"), "asia-southeast1"),
        token=get_gcp_access_token(),
    )


class _GcpLogIds(NamedTuple):
    """Sanitized identifiers shared by the Cloud Logging retrieval helpers."""

    service: str
    project: str
    region: str


def _sanitize_gcp_ids(service_name: str, project_id: str | None, region: str | None) -> _GcpLogIds:
    return _GcpLogIds(
        service=sanitize_gcp_token(service_name, "korda-web"),
        project=sanitize_gcp_token(project_id),
        region=sanitize_gcp_token(region, "asia-southeast1"),
    )


def get_service_config(service_name: str) -> dict[str, Any] | None:
    """
    Fetches the active Knative service JSON configuration.
    Uses Google REST API in production or falls back to 'gcloud' CLI locally.
    """
    ctx = _resolved_gcp_context(service_name)

    if ctx.token:
        # GCP REST API (Knative v1)
        url = f"https://{ctx.region}-run.googleapis.com/apis/serving.knative.dev/v1/namespaces/{ctx.project_namespace}/services/{ctx.service}"
        try:
            req = urllib.request.Request(
                url, headers={"Authorization": f"Bearer {ctx.token}", "Accept": APPLICATION_JSON}
            )
            with urllib.request.urlopen(req, timeout=5) as response:  # nosec B310 # nosemgrep: python.lang.security.audit.dynamic-urllib-use-detected.dynamic-urllib-use-detected -- Cloud Run HTTPS API URL built from validated service and region identifiers.
                return cast(dict[str, Any] | None, json.loads(response.read().decode("utf-8")))
        except urllib.error.HTTPError as he:
            body = he.read().decode("utf-8") if he.fp else ""
            logger.exception("GCP REST API describe HTTPError %d: %s for %s", he.code, body, ctx.service)
            raise he
        except Exception:
            logger.exception("GCP REST API describe failed for %s.", ctx.service)
            raise
    else:
        # Local development fallback using gcloud CLI
        try:
            cmd = [
                "gcloud",
                "run",
                "services",
                "describe",
                ctx.service,
                "--region",
                ctx.region,
                "--project",
                ctx.project_id,
                "--format",
                "json",
            ]
            output = subprocess.check_output(cmd, stderr=subprocess.STDOUT, env=_get_subprocess_env(), timeout=30)  # nosec B603
            return cast(dict[str, Any] | None, json.loads(output.decode("utf-8")))
        except Exception as e:
            logger.warning("Local gcloud describe failed for %s: %s", ctx.service, e)
            raise


def _clean_read_only_metadata(service_json):
    if "metadata" in service_json:
        metadata = service_json["metadata"]
        metadata.pop("generation", None)
        metadata.pop("resourceVersion", None)
        metadata.pop("selfLink", None)
        metadata.pop("uid", None)
        metadata.pop("creationTimestamp", None)
        if "annotations" in metadata:
            annotations = metadata["annotations"]
            annotations.pop("run.googleapis.com/urls", None)
            annotations.pop("run.googleapis.com/operation-id", None)
            annotations.pop("run.googleapis.com/ingress-status", None)
            annotations.pop("serving.knative.dev/creator", None)
            annotations.pop("serving.knative.dev/lastModifier", None)

    if "status" in service_json:
        service_json.pop("status")


def _ensure_annotations_spec(service_json):
    try:
        return service_json["spec"]["template"]["metadata"]["annotations"]
    except KeyError:
        if "template" not in service_json["spec"]:
            service_json["spec"]["template"] = {}
        if "metadata" not in service_json["spec"]["template"]:
            service_json["spec"]["template"]["metadata"] = {}
        service_json["spec"]["template"]["metadata"]["annotations"] = {}
        return service_json["spec"]["template"]["metadata"]["annotations"]


def update_service_scale(service_name: str, min_scale: int, max_scale: int) -> dict[str, Any] | None:
    """
    Updates the scaling settings of a Cloud Run service (min and max scale).
    Uses GCP REST PUT API in production or falls back to local gcloud updates.
    """
    ctx = _resolved_gcp_context(service_name)

    # 1. Fetch current service config first (required for Knative PUT updates)
    service_json = get_service_config(ctx.service)

    # Clean read-only status and metadata fields GCP rejects on PUT
    _clean_read_only_metadata(service_json)

    # Inject annotations in spec template
    annotations = _ensure_annotations_spec(service_json)

    annotations[KNATIVE_MIN_SCALE] = str(min_scale)
    annotations["autoscaling.knative.dev/maxScale"] = str(max_scale)
    annotations["run.googleapis.com/minScale"] = str(min_scale)
    annotations["run.googleapis.com/maxScale"] = str(max_scale)

    if ctx.token:
        # GCP REST API (Knative PUT update)
        url = f"https://{ctx.region}-run.googleapis.com/apis/serving.knative.dev/v1/namespaces/{ctx.project_namespace}/services/{ctx.service}"
        try:
            data = json.dumps(service_json).encode("utf-8")
            req = urllib.request.Request(
                url,
                data=data,
                headers={
                    "Authorization": f"Bearer {ctx.token}",
                    "Content-Type": APPLICATION_JSON,
                    "Accept": APPLICATION_JSON,
                },
                method="PUT",
            )
            with urllib.request.urlopen(req, timeout=10) as response:  # nosec B310 nosemgrep
                return cast(dict[str, Any] | None, json.loads(response.read().decode("utf-8")))
        except urllib.error.HTTPError as he:
            body = he.read().decode("utf-8") if he.fp else ""
            logger.exception("GCP REST API update HTTPError %d: %s for %s", he.code, body, ctx.service)
            raise he
        except Exception:
            logger.exception("GCP REST API update failed for %s.", ctx.service)
            raise
    else:
        # Local development fallback using gcloud CLI
        try:
            cmd = [
                "gcloud",
                "run",
                "services",
                "update",
                ctx.service,
                "--min-instances",
                str(min_scale),
                "--max-instances",
                str(max_scale),
                "--region",
                ctx.region,
                "--project",
                ctx.project_id,
                "--async",
            ]
            output = subprocess.check_output(cmd, stderr=subprocess.STDOUT, env=_get_subprocess_env(), timeout=30)  # nosec B603
            return {"status": "success", "output": output.decode("utf-8")}
        except Exception:
            logger.exception("Local gcloud update failed for %s.", ctx.service)
            raise


def _parse_http_request_payload(entry):
    http_req = entry.get("httpRequest")
    if http_req and isinstance(http_req, dict):
        method = http_req.get("requestMethod", "GET")
        url = http_req.get("requestUrl", "")
        status = http_req.get("status", "")
        latency = http_req.get("latency", "")
        from urllib.parse import urlparse

        try:
            parsed = urlparse(url)
            # Drop the query string: access-log lines are shown to staff and
            # query params can carry tokens or PII (AUD-288).
            path = parsed.path
        except Exception:
            path = url.split("?", 1)[0]
        return f"HTTP {method} {path} - Status: {status} - Latency: {latency}"
    return None


def _parse_text_payload(entry):
    # jsonPayload/protoPayload may be arbitrary JSON (string, list) — guard
    # before .get() so one malformed entry can't fail the whole fetch (AUD-384).
    json_payload = entry.get("jsonPayload")
    proto_payload = entry.get("protoPayload")
    return (
        entry.get("textPayload")
        or (json_payload.get("message") if isinstance(json_payload, dict) else None)
        or (proto_payload.get("resourceName", "") if isinstance(proto_payload, dict) else None)
        or ""
    )


def _fallback_local_run_logs(service_name, region, project_id, limit) -> list[dict[Any, Any]]:
    ids = _sanitize_gcp_ids(service_name, project_id, region)
    try:
        cmd = [
            "gcloud",
            "run",
            "services",
            "logs",
            "read",
            ids.service,
            "--region",
            ids.region,
            "--project",
            ids.project,
            "--limit",
            str(int(limit)),
        ]
        output = subprocess.check_output(cmd, stderr=subprocess.STDOUT, env=_get_subprocess_env(), timeout=30)  # nosec B603
        lines = output.decode("utf-8").split("\n")
        logs_parsed = []
        for line in lines:
            if line.strip():
                logs_parsed.append({"timestamp": "", "message": line, "severity": "INFO"})
        return logs_parsed
    except Exception as ex:
        return [{"timestamp": "", "message": f"Local log retrieval failed: {ex!s}", "severity": "ERROR"}]


def _get_service_logs_gcp(service_name, project_id, region, limit, token) -> list[dict[Any, Any]]:
    ids = _sanitize_gcp_ids(service_name, project_id, region)
    url = "https://logging.googleapis.com/v2/entries:list"
    body = {
        "resourceNames": [f"projects/{ids.project}"],
        "filter": f'resource.type="cloud_run_revision" AND resource.labels.service_name="{ids.service}"',
        "orderBy": "timestamp desc",
        "pageSize": int(limit),
    }
    try:
        data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            headers={"Authorization": f"Bearer {token}", "Content-Type": APPLICATION_JSON},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as response:  # nosec B310 # nosemgrep: python.lang.security.audit.dynamic-urllib-use-detected.dynamic-urllib-use-detected -- Fixed Google Logging HTTPS endpoint; filters are JSON request data.
            response_data = json.loads(response.read().decode("utf-8"))
            entries = response_data.get("entries", [])
            logs_parsed = []
            for entry in entries:
                timestamp = entry.get("timestamp", "")
                severity = entry.get("severity", "INFO")
                payload = _parse_http_request_payload(entry) or _parse_text_payload(entry)
                if payload:
                    logs_parsed.append({"timestamp": timestamp, "message": payload, "severity": severity})
            # Cloud Logging returns newest-first. Render chronological order so
            # the bottom of the terminal panel is the most recent entry.
            return list(reversed(logs_parsed))
    except Exception as e:
        logger.warning(
            "[Deployment] Failed to fetch logs via Logging REST API: %s. Falling back to local gcloud log retrieval.", e
        )
        return _get_service_logs_local(service_name, project_id, region, limit)


def _get_service_logs_local(service_name, project_id, region, limit) -> list[dict[Any, Any]]:
    ids = _sanitize_gcp_ids(service_name, project_id, region)
    try:
        cmd = [
            "gcloud",
            "logging",
            "read",
            f'resource.type="cloud_run_revision" AND resource.labels.service_name="{ids.service}"',
            "--limit",
            str(int(limit)),
            "--project",
            ids.project,
            "--format",
            "json",
        ]
        output = subprocess.check_output(cmd, stderr=subprocess.STDOUT, env=_get_subprocess_env(), timeout=30)  # nosec B603
        entries = json.loads(output.decode("utf-8"))
        logs_parsed = []
        for entry in entries:
            timestamp = entry.get("timestamp", "")
            severity = entry.get("severity", "INFO")
            payload = _parse_http_request_payload(entry) or _parse_text_payload(entry)
            if payload:
                logs_parsed.append({"timestamp": timestamp, "message": payload, "severity": severity})
        # Keep the local gcloud fallback consistent with the Cloud Logging API.
        return list(reversed(logs_parsed))

    except Exception:
        return _fallback_local_run_logs(ids.service, ids.region, ids.project, limit)


def get_service_logs(service_name: str, limit: int = 50) -> list[dict]:
    """
    Fetches the latest live logs from Google Cloud Logging API (production)
    or falls back to 'gcloud run services logs' (local).
    """
    details = get_gcp_project_details()
    project_id = details["project_id"]
    region = details["region"]

    if not project_id:
        return [{"timestamp": "", "message": "GCP Project ID not configured.", "severity": "WARNING"}]

    # Clamp caller-supplied limits before they reach the Logging API / gcloud
    # CLI (AUD-387).
    try:
        limit = max(1, min(int(limit), 1000))
    except TypeError, ValueError:
        limit = 50

    token = get_gcp_access_token()
    if token:
        return _get_service_logs_gcp(service_name, project_id, region, limit, token)
    else:
        return _get_service_logs_local(service_name, project_id, region, limit)


def run_qa_checks() -> str:
    """
    Executes Ruff linting, formatting checks, and Django systems check
    within the workspace environment.
    """
    # Find base directory
    base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    results = []

    # 1. Ruff check
    try:
        # Legitimate QA subprocess invocation (untrusted input is not accepted)
        subprocess.check_output(["ruff", "check", "."], cwd=base_dir, stderr=subprocess.STDOUT, timeout=30)  # nosec B603 B607
        results.append("✓ [Ruff Linter] Passed. No issues found.\n")
    except subprocess.CalledProcessError as e:
        results.append(f"✗ [Ruff Linter] Found Issues:\n{e.output.decode('utf-8')}\n")
    except subprocess.TimeoutExpired:
        results.append("⚠️ [Ruff Linter] Timed out after 30s; result inconclusive.\n")
    except FileNotFoundError:
        results.append("⚠️ [Ruff Linter] Ruff not installed in host/container.\n")

    # 2. Ruff format check
    try:
        # Legitimate QA subprocess invocation (untrusted input is not accepted)
        subprocess.check_output(["ruff", "format", "--check", "."], cwd=base_dir, stderr=subprocess.STDOUT, timeout=30)  # nosec B603 B607
        results.append("✓ [Ruff Formatter] Passed. Code formatting is consistent.\n")
    except subprocess.CalledProcessError as e:
        results.append(f"✗ [Ruff Formatter] Code has formatting inconsistencies:\n{e.output.decode('utf-8')}\n")
    except subprocess.TimeoutExpired:
        results.append("⚠️ [Ruff Formatter] Timed out after 30s; result inconclusive.\n")
    except FileNotFoundError:
        results.append("⚠️ [Ruff Formatter] Ruff not installed in host/container.\n")

    # 3. Django system check
    try:
        # Legitimate Django CLI invocation (untrusted input is not accepted)
        subprocess.check_output(
            [sys.executable, "manage.py", "check"], cwd=base_dir, stderr=subprocess.STDOUT, timeout=30
        )  # nosec B603
        results.append("✓ [Django System Check] Passed successfully.\n")
    except subprocess.CalledProcessError as e:
        results.append(f"✗ [Django System Check] Failed:\n{e.output.decode('utf-8')}\n")
    except subprocess.TimeoutExpired:
        results.append("⚠️ [Django System Check] Timed out after 30s; result inconclusive.\n")

    return "".join(results)


def check_service_dependencies_health() -> dict[str, bool]:
    """Fast pre-flight connectivity probe checking SurrealDB and Supabase reachability."""
    from extractor.surreal_db import check_health

    surreal_ok = check_health()

    supabase_url = os.getenv("SUPABASE_URL", "")
    supabase_key = os.getenv("SUPABASE_PUBLIC_KEY", "")
    supabase_ok = bool(supabase_url and supabase_key)
    if not supabase_ok:
        logger.warning("[Deployment] Supabase health probe skipped: SUPABASE_URL/SUPABASE_PUBLIC_KEY not configured.")

    if supabase_ok:
        try:
            health_url = f"{supabase_url.rstrip('/')}/auth/v1/health"
            validate_url_scheme(health_url)
            req = urllib.request.Request(
                health_url,
                headers={"apikey": supabase_key},
            )
            with urllib.request.urlopen(req, timeout=3) as resp:  # nosec B310 nosemgrep
                supabase_ok = bool(resp.status in (200, 204))
        except Exception as exc:
            logger.warning("[Deployment] Supabase health probe failed: %s", exc)
            supabase_ok = False

    return {
        "surrealdb": surreal_ok,
        "supabase": supabase_ok,
    }
