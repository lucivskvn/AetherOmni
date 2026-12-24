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

"""Deployment controller view and GCP console read cache."""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, cast

import httpx
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin, UserPassesTestMixin
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.cache import never_cache

import extractor.views.view_common as view_common
from extractor.models import AuditAction
from extractor.request_utils import get_client_ip, is_staff_or_admin, is_superuser_only
from extractor.surreal.surreal_offline_store import is_offline
from extractor.utils import KNATIVE_MAX_SCALE, KNATIVE_MIN_SCALE

logger = logging.getLogger(view_common.VIEWS_LOGGER_NAME)


_GCP_CONSOLE_CACHE: dict[str, tuple[float, Any]] = {}
_GCP_CONSOLE_CACHE_TTL = 60.0
_GCP_CONSOLE_CACHE_LOCK = threading.Lock()


def _cached_gcp_console_call(name: str, fn, *args, **kwargs):
    """Cache GCP console reads for ~60s so page loads don't burn API quota (AUD-312)."""

    now = time.time()
    with _GCP_CONSOLE_CACHE_LOCK:
        hit = _GCP_CONSOLE_CACHE.get(name)
        if hit and now - hit[0] < _GCP_CONSOLE_CACHE_TTL:
            return hit[1]
    result = fn(*args, **kwargs)
    with _GCP_CONSOLE_CACHE_LOCK:
        _GCP_CONSOLE_CACHE[name] = (now, result)
    return result


def _fetch_service_logs_or_error(service_name: str) -> list[dict[str, Any]]:
    """Fetch the last 50 log rows for a Cloud Run service, or an error entry."""
    from extractor.gcp.deployment import get_service_logs

    try:
        return cast(
            list[dict[str, Any]],
            _cached_gcp_console_call(f"svc_logs:{service_name}", get_service_logs, service_name, limit=50),
        )
    except Exception as e:
        return [{"timestamp": "", "message": f"Log retrieval error: {e}", "severity": "ERROR"}]


def _resolve_service_config(service_name: str, default_config: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """Return ``(config, found)``: the live GCP service config, or the local default."""

    from extractor.gcp.deployment import get_service_config

    try:
        real = _cached_gcp_console_call(f"svc_cfg:{service_name}", get_service_config, service_name)
    except Exception as e:
        logger.warning("Could not load %s config from GCP (local fallback): %s", service_name, e)
        return default_config, False
    return (real, True) if real else (default_config, False)


def _scaling_failure_message(exc: Exception) -> str:
    # The runtime identity is intentionally read-only (run.viewer); a GCP 403
    # means scaling must be changed by a deployment operator via gcloud/Pulumi.
    if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 403:
        return "The runtime identity cannot modify Cloud Run scaling; use gcloud or Pulumi instead."
    return "Cloud Run scaling update failed. Please try again later."


@method_decorator(never_cache, name="dispatch")
class DeploymentControllerView(LoginRequiredMixin, UserPassesTestMixin, View):
    """
    Centralized Deployment and Cost Console allowing admins/staff to:
    - View active Cloud Run configurations and scaling limits.
    - Superusers may change worker service mode ("Hibernating" min_instances=0, max_instances=1,
      "On-Demand" min_instances=0, max_instances=5, "Always-On" min_instances=1, max_instances=5).
    - View live aggregated container logs (superuser-only; staff see the console without logs).
    """

    def test_func(self) -> bool:
        return is_staff_or_admin(self.request.user)

    def handle_no_permission(self) -> HttpResponse:
        if self.request.user.is_authenticated:
            messages.error(self.request, "Access restricted to system administrators.")
            return redirect("dashboard")
        return super().handle_no_permission()

    def get(self, request: HttpRequest) -> HttpResponse:

        from extractor.gcp.deployment import (
            GCP_TOKEN_RE,
            extract_knative_scaling,
            get_gcp_project_details,
            sanitize_gcp_token,
        )

        details = get_gcp_project_details()
        project_id = details["project_id"]
        region = details["region"]

        # Default fallback values for local development
        worker_config = {
            "spec": {
                "template": {
                    "metadata": {
                        "annotations": {
                            KNATIVE_MIN_SCALE: "0",
                            KNATIVE_MAX_SCALE: "5",
                        }
                    }
                }
            }
        }
        web_config = {
            "spec": {
                "template": {
                    "metadata": {
                        "annotations": {
                            KNATIVE_MIN_SCALE: "1",
                            KNATIVE_MAX_SCALE: "5",
                        }
                    }
                }
            }
        }
        worker_logs = []
        web_logs = []
        worker_service_name = settings.WORKER_SERVICE_NAME
        # Mirror the POST guard: an invalid WORKER_SERVICE_NAME must not let
        # sanitize_gcp_token's "korda-web" default substitute the web service
        # into the worker scaling panel or its log feed.
        worker_name_valid = bool(
            worker_service_name
            and sanitize_gcp_token(worker_service_name, "") == worker_service_name
            and GCP_TOKEN_RE.match(worker_service_name)
        )

        if worker_name_valid:
            worker_config, gcp_active = _resolve_service_config(worker_service_name, worker_config)
        else:
            gcp_active = False
            messages.warning(
                request,
                "WORKER_SERVICE_NAME is not a valid Cloud Run service name; worker scaling shows local defaults.",
                # Persistent: the misconfiguration outlives a 5s dismissal.
                extra_tags="persistent",
            )
        web_config, _ = _resolve_service_config(settings.WEB_SERVICE_NAME, web_config)

        # Extract scaling values (default worker fallback: min=0, max=5 for on-demand)
        worker_min, worker_max = extract_knative_scaling(worker_config, 0, 5)
        web_min, web_max = extract_knative_scaling(web_config, 1, 5)

        # Determine current mode
        if worker_min == 0 and worker_max <= 1:
            current_mode = "hibernate"
        elif worker_min == 0 and worker_max > 1:
            current_mode = "on-demand"
        else:
            current_mode = "always-on"

        # Fetch logs (last 50 rows). Container logs can contain document
        # content and request metadata — restrict them to superusers; staff
        # see the console without the log panels (AUD-312).
        can_view_logs = is_superuser_only(request.user)
        if can_view_logs:
            if worker_name_valid:
                worker_logs = _fetch_service_logs_or_error(worker_service_name)
            web_logs = _fetch_service_logs_or_error(settings.WEB_SERVICE_NAME)

        from extractor.gcp.controller_checks import check_service_dependencies_health

        health_probes = _cached_gcp_console_call("dep_health", check_service_dependencies_health)

        context = {
            "project_id": project_id,
            "region": region,
            "gcp_active": gcp_active,
            "worker_min": worker_min,
            "worker_max": worker_max,
            "web_min": web_min,
            "web_max": web_max,
            "current_mode": current_mode,
            "worker_logs": worker_logs,
            "web_logs": web_logs,
            "can_view_logs": can_view_logs,
            "surreal_health": "ONLINE" if health_probes.get("surrealdb") else "OFFLINE",
            "supabase_health": "ONLINE" if health_probes.get("supabase") else "OFFLINE",
        }
        return render(request, "extractor/deployment_controller.html", context)

    def post(self, request: HttpRequest) -> HttpResponse:

        from extractor.gcp.controller_checks import check_service_dependencies_health
        from extractor.gcp.deployment import (
            get_service_config,
            update_service_scale,
        )

        if not is_superuser_only(request.user):
            return JsonResponse({"error": "Only administrators may change deployment scaling."}, status=403)

        mode = request.POST.get("mode", "").strip().lower()

        if mode == "hibernate":
            min_scale, max_scale = 0, 1
            mode_display = "Scale to zero when idle (requests can still start an instance)"
        elif mode == "on-demand":
            min_scale, max_scale = 0, 5
            mode_display = "On-Demand Serverless Scaling"
        elif mode == "always-on":
            min_scale, max_scale = 1, 5
            mode_display = "Always-On Performance Mode"
        else:
            messages.error(request, "Invalid deployment scaling mode selected.")
            return redirect(view_common.ROUTE_DEPLOYMENT_CONTROLLER)

        health_status = check_service_dependencies_health()
        if not health_status.get("surrealdb") and not is_offline():
            # Persistent: the outage explains everything the page renders
            # and outlives a 5s dismissal.
            messages.warning(
                request,
                "Preflight alert: SurrealDB is currently offline or unreachable.",
                extra_tags="persistent",
            )

        # Resolve which service to scale on GCP. Reject names that sanitize
        # to empty: sanitize_gcp_token would otherwise fall back to the web
        # service default and scale the wrong Cloud Run service.
        target_service = settings.WORKER_SERVICE_NAME
        from extractor.gcp.deployment import GCP_TOKEN_RE, sanitize_gcp_token

        # Strict equality, not merely regex-validity of the sanitized form:
        # sanitize_gcp_token rewrites invalid characters rather than rejecting,
        # so a typo'd name can silently target a different real service — and
        # nothing previously prevented pointing the controller at the web
        # service itself, whose scaling the deploy contract reserves to the train.
        if (
            not target_service
            or sanitize_gcp_token(target_service, "") != target_service
            or not GCP_TOKEN_RE.match(target_service)
            or target_service == getattr(settings, "WEB_SERVICE_NAME", None)
        ):
            messages.error(
                request, "WORKER_SERVICE_NAME is not a valid Cloud Run service name; scaling was not changed."
            )
            return redirect(view_common.ROUTE_DEPLOYMENT_CONTROLLER)

        # Throttle the mutation itself, not just the reads: each valid POST
        # issues Cloud Run control-plane writes, and a hijacked superuser
        # session is not immune to abuse automation. Manual operation never
        # legitimately exceeds a handful of scaling changes per minute;
        # failing closed is correct here because a control-plane mutation is
        # the exact surface where availability must not depend on a backend
        # outage. Validation-ordering note: invalid modes are rejected above
        # without consuming slots, so a fat-fingered operator can't burn their
        # own allowance — the slot is the price of an actual mutation attempt.
        actor_id = view_common.get_request_actor_id(request) or f"pk-{request.user.pk}"
        rl_key = f"deployment_scale_ratelimit_{actor_id}"
        if not view_common.consume_distributed_rate_limit_slot(
            surreal_key=rl_key, cache_key=rl_key, max_requests=5, window_seconds=60
        ):
            logger.warning("[Deployment] Scaling mutation rate limit hit for %s", actor_id)
            messages.error(request, "Scaling changes are rate-limited; wait a minute and retry.")
            return redirect(view_common.ROUTE_DEPLOYMENT_CONTROLLER)

        try:
            if not get_service_config(target_service):
                raise RuntimeError("Worker configuration is unavailable; scaling was not changed.")
            update_service_scale(target_service, min_scale, max_scale)
            with _GCP_CONSOLE_CACHE_LOCK:
                _GCP_CONSOLE_CACHE.pop(f"svc_cfg:{target_service}", None)
                _GCP_CONSOLE_CACHE.pop(f"svc_logs:{target_service}", None)
            messages.success(request, f"Successfully toggled scaling mode of {target_service} to {mode_display}!")
            view_common.record_view_audit(
                request,
                AuditAction.SYSTEM_CONTROL,
                f"Admins changed {target_service} to '{mode}' (minScale: {min_scale}, maxScale: {max_scale}).",
                ip=get_client_ip(request),
            )

        except Exception as exc:
            logger.exception("[Deployment] Cloud Run scaling update failed")
            messages.error(request, _scaling_failure_message(exc))
            # Failed mutations are operator-significant events on a
            # SYSTEM_CONTROL surface: an identity misconfiguration or probing
            # must leave the same audit trail as a success.
            view_common.record_view_audit(
                request,
                AuditAction.SYSTEM_CONTROL,
                f"Scaling change to '{mode}' on {target_service} FAILED ({type(exc).__name__}).",
                ip=get_client_ip(request),
            )

        return redirect(view_common.ROUTE_DEPLOYMENT_CONTROLLER)
