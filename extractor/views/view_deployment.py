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
from typing import Any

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
from extractor.utils import KNATIVE_MIN_SCALE

logger = logging.getLogger(view_common.VIEWS_LOGGER_NAME)


_GCP_CONSOLE_CACHE: dict[str, tuple[float, Any]] = {}
_GCP_CONSOLE_CACHE_TTL = 60.0


def _cached_gcp_console_call(name: str, fn, *args, **kwargs):
    """Cache GCP console reads for ~60s so page loads don't burn API quota (AUD-312)."""
    import time

    now = time.time()
    hit = _GCP_CONSOLE_CACHE.get(name)
    if hit and now - hit[0] < _GCP_CONSOLE_CACHE_TTL:
        return hit[1]
    result = fn(*args, **kwargs)
    _GCP_CONSOLE_CACHE[name] = (now, result)
    return result


def _fetch_service_logs_or_error(service_name: str):
    """Fetch the last 50 log rows for a Cloud Run service, or an error entry."""
    from extractor.gcp.deployment import get_service_logs

    try:
        return _cached_gcp_console_call(f"svc_logs:{service_name}", get_service_logs, service_name, limit=50)
    except Exception as e:
        return [{"timestamp": "", "message": f"Log retrieval error: {e}", "severity": "ERROR"}]


def _resolve_worker_config(worker_config_default):
    """Try to load live GCP service configs; fall back to local defaults."""

    from extractor.gcp.deployment import get_service_config

    worker_config = worker_config_default
    gcp_active = False
    worker_service_name = settings.WORKER_SERVICE_NAME

    try:
        worker_real = _cached_gcp_console_call(
            f"svc_cfg:{worker_service_name}", get_service_config, worker_service_name
        )
        if worker_real:
            worker_config = worker_real
            gcp_active = True
    except Exception as e:
        logger.warning(f"Could not load worker config from GCP (local fallback): {e}")

    return worker_config, gcp_active, worker_service_name


@method_decorator(never_cache, name="dispatch")
class DeploymentControllerView(LoginRequiredMixin, UserPassesTestMixin, View):
    """
    Centralized Deployment and Cost Console allowing admins/staff to:
    - View active Cloud Run configurations and scaling limits.
    - Superusers may change worker service mode ("Hibernating" min_instances=0, max_instances=1,
      "On-Demand" min_instances=0, max_instances=5, "Always-On" min_instances=1, max_instances=5).
    - View live aggregated container logs (superuser-only; staff see the console without logs).
    """

    def test_func(self):
        return is_staff_or_admin(self.request.user)

    def handle_no_permission(self):
        if self.request.user.is_authenticated:
            messages.error(self.request, "Access restricted to system administrators.")
            return redirect("dashboard")
        return super().handle_no_permission()

    def get(self, request: HttpRequest) -> HttpResponse:

        from extractor.gcp.deployment import (
            extract_knative_scaling,
            get_gcp_project_details,
            get_service_config,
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
                            "autoscaling.knative.dev/maxScale": "5",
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
                            "autoscaling.knative.dev/maxScale": "5",
                        }
                    }
                }
            }
        }
        worker_logs = []
        web_logs = []
        worker_service_name = settings.WORKER_SERVICE_NAME
        gcp_active = False

        worker_config, gcp_active, worker_service_name = _resolve_worker_config(worker_config)

        try:
            web_real = _cached_gcp_console_call(
                f"svc_cfg:{settings.WEB_SERVICE_NAME}", get_service_config, settings.WEB_SERVICE_NAME
            )
            if web_real:
                web_config = web_real
        except Exception as e:
            logger.warning(f"Could not load web config from GCP (local fallback): {e}")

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
            worker_logs = _fetch_service_logs_or_error(worker_service_name)
            web_logs = _fetch_service_logs_or_error(settings.WEB_SERVICE_NAME)

        # Check SurrealDB & downstream dependencies health status
        from extractor.gcp.deployment import check_service_dependencies_health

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

        from extractor.gcp.deployment import (
            check_service_dependencies_health,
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

        # Preflight health check
        health_status = check_service_dependencies_health()
        if not health_status.get("surrealdb") and not is_offline():
            messages.warning(request, "Preflight alert: SurrealDB is currently offline or unreachable.")

        # Resolve which service to scale on GCP. Reject names that sanitize
        # to empty: sanitize_gcp_token would otherwise fall back to the web
        # service default and scale the wrong Cloud Run service.
        target_service = settings.WORKER_SERVICE_NAME
        from extractor.gcp.deployment import GCP_TOKEN_RE, sanitize_gcp_token

        if not target_service or not GCP_TOKEN_RE.match(sanitize_gcp_token(target_service, "")):
            messages.error(
                request, "WORKER_SERVICE_NAME is not a valid Cloud Run service name; scaling was not changed."
            )
            return redirect(view_common.ROUTE_DEPLOYMENT_CONTROLLER)

        try:
            if not get_service_config(target_service):
                raise RuntimeError("Worker configuration is unavailable; scaling was not changed.")
            update_service_scale(target_service, min_scale, max_scale)
            _GCP_CONSOLE_CACHE.pop(f"svc_cfg:{target_service}", None)
            _GCP_CONSOLE_CACHE.pop(f"svc_logs:{target_service}", None)
            messages.success(request, f"Successfully toggled scaling mode of {target_service} to {mode_display}!")
            view_common.record_view_audit(
                request,
                AuditAction.SYSTEM_CONTROL,
                f"Admins changed {target_service} to '{mode}' (minScale: {min_scale}, maxScale: {max_scale}).",
                ip=get_client_ip(request),
            )

        except Exception:
            logger.exception("[Deployment] Cloud Run scaling update failed")
            messages.error(request, "Cloud Run scaling update failed. Please try again later.")

        return redirect(view_common.ROUTE_DEPLOYMENT_CONTROLLER)
