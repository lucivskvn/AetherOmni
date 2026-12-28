#!/usr/bin/env python3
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

"""Fail-closed checks for reliability controls derived from review incidents."""

from __future__ import annotations

import ast
import math
import re
import sys
from pathlib import Path
from typing import TypeGuard

ROOT = Path(__file__).resolve().parents[2]
_SURREAL_DB_FACADE = "extractor.surreal_db"
_EVENTARC_RECEIVER_PATH = "extractor/gcp/eventarc_gcs.py"


def _read(relative_path: str) -> str:
    path = ROOT / relative_path
    if not path.is_file():
        raise FileNotFoundError(f"Required reliability-control file is missing: {relative_path}")
    return path.read_text(encoding="utf-8")


def _require(errors: list[str], source: str, required: tuple[str, ...], message: str) -> None:
    if not all(value in source for value in required):
        errors.append(message)


def _check_proxy_trust_contracts(errors: list[str], deployment_text: str, turnstile_surfaces: tuple[str, ...]) -> None:
    """Proxy/CSRF trust boundaries and Turnstile secret placement."""
    if "https://*.run.app" in deployment_text:
        errors.append("Deployment configuration must not trust the shared run.app wildcard for CSRF.")
    broad_proxy_tokens = (
        "10.0.0.0/8",  # NOSONAR python:S1313 -- private CIDR denylist needle, not a trusted endpoint
        "172.16.0.0/12",  # NOSONAR python:S1313 -- private CIDR denylist needle, not a trusted endpoint
        "192.168.0.0/16",  # NOSONAR python:S1313 -- private CIDR denylist needle, not a trusted endpoint
        "fc00::/7",
    )
    if any(token in deployment_text for token in broad_proxy_tokens):
        errors.append("Cloud Run trusted proxy configuration must not re-encode broad private-network trust.")
    if "*.cloudflareaccess.com" in deployment_text or ",.cloudflareaccess.com" in deployment_text:
        errors.append("Production trust configuration must not include registerable Cloudflare Access wildcards.")
    if any("CF_TURNSTILE_SECRET_KEY" in surface for surface in turnstile_surfaces):
        errors.append(
            "The Turnstile secret must remain in Supabase GoTrue configuration, not Django deployment surfaces, because tokens are single-use."
        )


def _check_sonar_autoscan_contract(errors: list[str], sonar_autoscan: str) -> None:
    """SonarCloud Automatic Analysis scope stays in project settings, not property wildcards."""
    _require(
        errors,
        sonar_autoscan,
        (
            "sonar.sources=.",
            "sonar.tests=extractor/tests,core/tests,tests/js",
            "sonar.python.version=3.14",
        ),
        "SonarCloud Automatic Analysis must use the supported Python version and complete Python/JavaScript test scope.",
    )
    active_sonar_lines = [
        line.strip() for line in sonar_autoscan.splitlines() if line.strip() and not line.strip().startswith("#")
    ]
    if any(
        line.startswith(("sonar.exclusions=", "sonar.test.inclusions=", "sonar.cpd.exclusions="))
        for line in active_sonar_lines
    ):
        errors.append(
            "Automatic Analysis wildcard scope must be synchronized to SonarCloud project settings, "
            "not encoded in .sonarcloud.properties."
        )


def _check_infra_contracts(
    errors: list[str],
    service_manifest: str,
    worker_manifest: str,
    cloudbuild: str,
    pulumi: str,
    sonar_autoscan: str,
) -> None:
    _require(
        errors,
        service_manifest,
        ("memory: 1024Mi",),
        "Web Cloud Run manifest must retain the post-incident memory floor.",
    )
    if not any(mem in worker_manifest for mem in ("memory: 1024Mi", "memory: 2048Mi", "memory: 2Gi")):
        errors.append("Worker Cloud Run manifest must retain the post-incident memory floor.")
    pulumi_components = _read("infra/pulumi/components.py") if (ROOT / "infra/pulumi/components.py").exists() else ""
    _require(
        errors,
        pulumi + "\n" + pulumi_components,
        (
            'memory="1Gi"',
            'memory="2Gi"',
            'RUN_INVOKER_ROLE = "roles/run.invoker"',
            "korda-worker-cloud-tasks-invoker",
            "role=RUN_INVOKER_ROLE",
            "roles/run.viewer",
            'attribute="bucket"',
            "korda-backup-schedule",
            "gcp.cloudscheduler.Job",
        ),
        "Pulumi must retain memory floors, private worker invoker role, Eventarc bucket scoping, and backup schedule.",
    )
    # Direct GCS finalization events support only type+bucket filters, so the
    # raw/ object-prefix contract is enforced server-side by the receiver.
    eventarc_receiver = _read(_EVENTARC_RECEIVER_PATH)
    _require(
        errors,
        eventarc_receiver,
        ('object_name.startswith("raw/")', "_raw_upload_ignore_reason"),
        "The Eventarc receiver must enforce the raw/ object-prefix contract server-side.",
    )
    restore_command = _read("extractor/management/commands/restore_surreal.py")
    backup_command = _read("extractor/management/commands/backup_surreal.py")
    _require(
        errors,
        restore_command,
        ("sanitize_export_stream", "normalize_offhost_http_url"),
        "Restore must sanitize engine-export wildcard definitions at the import boundary and use loopback-aware transport checks.",
    )
    _require(
        errors,
        backup_command,
        ("normalize_offhost_http_url",),
        "Backup must share the loopback-aware off-host transport normalization.",
    )
    deployment_text = "\n".join((service_manifest, worker_manifest, cloudbuild, pulumi))
    if ":latest" in service_manifest or ":latest" in worker_manifest:
        errors.append("Cloud Run service manifests must not deploy :latest container images.")
    if "TRUSTED_PROXY_CIDRS" not in service_manifest or "TRUSTED_PROXY_CIDRS" not in worker_manifest:
        errors.append("Cloud Run service manifests must configure explicit trusted proxy CIDRs.")
    _check_proxy_trust_contracts(errors, deployment_text, (service_manifest, worker_manifest, cloudbuild, pulumi))
    _require(
        errors,
        service_manifest,
        ('name: GUNICORN_WORKERS\n          value: "2"',),
        "Web Cloud Run manifest must pin the contracted Gunicorn worker count.",
    )
    _require(
        errors,
        worker_manifest,
        ('name: GUNICORN_WORKERS\n          value: "1"',),
        "Worker Cloud Run manifest must pin the contracted single Gunicorn worker.",
    )
    _require(
        errors,
        cloudbuild,
        (
            "--memory=1Gi",
            "--memory=2Gi",
            "--no-allow-unauthenticated",
            "DATABASE_URL=SUPABASE_DATABASE_URL:latest",
            "TRUSTED_PROXY_CIDRS=",
        ),
        "Cloud Build must retain memory floors, a private worker, explicit trusted proxy CIDRs, and a required Supabase database secret.",
    )

    if "id: 'record-sentry-deploy'" in cloudbuild:
        step_span = cloudbuild.split("id: 'record-sentry-deploy'", 1)[1]
        step_span = step_span.split("\n  - name:", 1)[0].split("\noptions:", 1)[0]
        _require(
            errors,
            step_span,
            ('"$${state}" != "ENABLED"', "waitFor: ['verify-release-identity']", "if ! TOKEN="),
            "The Sentry deploy-marker step must wait for release verification, skip unless the token secret is enabled, and guard the token read against errexit.",
        )
        if "exit 1" in step_span:
            errors.append("The Sentry deploy-marker step must never fail an otherwise successful deployment.")
    _check_sonar_autoscan_contract(errors, sonar_autoscan)


def _check_deployment_identity(errors: list[str], manifests: tuple[str, ...], cloudbuild: str) -> None:
    _check_task_authentication(errors, cloudbuild)
    for manifest in manifests:
        _require(
            errors,
            manifest,
            (
                "cloud-run-source-deploy/korda:${RELEASE_VERSION}",
                'value: "${GCP_QUEUE_LOCATION}"',
                'value: "extractor-tasks-v2"',
                "name: DATABASE_URL",
                "name: SUPABASE_DATABASE_URL",
            ),
            "Cloud Run manifests must use the computed release, independent queue region, and Supabase database secret.",
        )
    _require(
        errors,
        cloudbuild,
        (
            "Submitted source does not match the approved deployment commit",
            'test "$$(git rev-parse --is-shallow-repository)" = "false"',
            'BUILD_SHA="$${SOURCE_SHA:0:7}"',
            "--digest-file=/workspace/korda.image.digest",
            'test "$${REMOTE_DIGEST}" = "$${DIGEST}"',
            "for service in korda-web korda-worker; do",
            'if [ "$${ACTUAL_IMAGE}" != "$${EXPECTED_IMAGE}" ]; then',
            "id: 'update-backup-job'",
            "gcloud run jobs update korda-backup-job",
            "ACTUAL_JOB_IMAGE",
        ),
        "Cloud Build must bind source identity, require full version history, and verify all deployed images.",
    )
    if cloudbuild.count('--image="$${IMAGE_REFERENCE}"') != 3:
        errors.append("Web, worker, and the backup job must all deploy the resolved SBOM image digest.")


def _check_task_authentication(errors: list[str], cloudbuild: str) -> None:
    _require(
        errors,
        _read("extractor/tasks/cloud_tasks.py"),
        (
            "oidc_token.audience = service_url.rstrip",
            "oidc_token.service_account_email = service_account",
            "Cloud Tasks OIDC service account is not configured",
        ),
        "Cloud Tasks requires an explicit signing identity and service-root audience.",
    )
    _require(
        errors,
        _read("infra/pulumi/__main__.py"),
        (
            "korda-task-invoker-account",
            "korda-task-creator-act-as",
            "korda-task-agent-act-as",
            "roles/iam.serviceAccountTokenCreator",
            'worker_service_name = "korda-worker"',
            'worker_task_base_url = f"https://{worker_service_name}-{project_info.number}.{region}.run.app"',
            "service_name=worker_service_name",
        ),
        "Pulumi must provision scoped task identities and bootstrap the worker self URL.",
    )
    _require(
        errors,
        cloudbuild,
        ("require_enabled_secret", "scripts/ops/verify_gcp_prerequisites.py", "korda-tasks-invoker@${PROJECT_ID}"),
        "Deployment must verify enabled secrets and task invocation prerequisites.",
    )


def _load_contract_sources() -> dict[str, str]:
    extractor_dir = ROOT / "extractor"
    surreal_paths = sorted(
        str(path.relative_to(ROOT))
        for pattern in ("surreal_*.py", "surreal/surreal_*.py")
        for path in extractor_dir.glob(pattern)
    )
    export_paths = sorted(
        str(path.relative_to(ROOT))
        for pattern in ("documents/file_*.py", "documents/export_*.py")
        for path in extractor_dir.glob(pattern)
    )
    view_paths = {str(path.relative_to(ROOT)) for path in (extractor_dir / "views").glob("*.py")}
    task_paths = sorted(str(path.relative_to(ROOT)) for path in (extractor_dir / "tasks").glob("*.py"))
    return {
        "settings": _read("core/settings.py"),
        "middleware": _read("core/middleware.py"),
        "surreal": "\n".join(_read(path) for path in surreal_paths),
        "exports": "\n".join(_read(path) for path in export_paths),
        "views": "\n".join(_read(path) for path in sorted(view_paths)),
        "dashboard": _read("static/js/main.js"),
        "login": _read("extractor/templates/extractor/login.html"),
        "recovery": _read("extractor/templates/extractor/reset_password_confirm.html"),
        "base_template": _read("extractor/templates/extractor/base.html"),
        "auth": _read("extractor/auth.py"),
        "models": _read("extractor/models.py"),
        "service_manifest": _read("infra/gcp/service.yaml"),
        "worker_manifest": _read("infra/gcp/service-worker.yaml"),
        "cloudbuild": _read("infra/gcp/cloudbuild.yaml"),
        "pulumi": _read("infra/pulumi/__main__.py"),
        "settings_normalizer": _read("scripts/ops/normalize_system_settings.py"),
        "surreal_schema": _read("schema.surql"),
        "sonar_autoscan": _read(".sonarcloud.properties"),
        "json_security": _read("extractor/json_security.py"),
        "eventarc": _read(_EVENTARC_RECEIVER_PATH),
        "task_handlers": _read("extractor/tasks/task_handlers.py"),
        "tasks_source": "\n".join(_read(path) for path in task_paths),
    }


def _check_runtime_config_contracts(errors: list[str], sources: dict[str, str]) -> None:
    """Runtime configuration, middleware order, debug rejection, and JSON depth budget."""
    settings = sources["settings"]
    views = sources["views"]
    json_security = sources["json_security"]
    tasks_source = sources["tasks_source"]
    eventarc = sources["eventarc"]
    _require(errors, settings, ("SURREAL_EXECUTOR_WORKERS", "max(1,"), "Executor worker count must be positive.")
    _require(
        errors,
        settings,
        ("SupabaseSubjectSessionMiddleware", "ForcePasswordChangeMiddleware"),
        "Production sessions missing supabase_user_id must be invalidated before other authenticated application middleware.",
    )
    _require(
        errors,
        settings,
        ("_validate_runtime_debug_flag", "DJANGO_DEBUG cannot be enabled for production Cloud Run deployments"),
        "Cloud Run startup must reject DJANGO_DEBUG instead of disabling production authentication and transport guards.",
    )
    _require(
        errors,
        json_security,
        ("MAX_JSON_NESTING_DEPTH", "json_nesting_within_budget", "loads_json_within_budget", "_next_lexer_state"),
        "JSON request parsing must enforce a deterministic nesting-depth budget independent of the process C stack.",
    )
    for boundary_name, boundary_source in (
        ("JSON views", views),
        ("Cloud Tasks", tasks_source),
        ("Eventarc", eventarc),
    ):
        if not any(
            token in boundary_source
            for token in ("json_nesting_within_budget", "loads_json_within_budget", "read_json_dict_body")
        ):
            errors.append(f"{boundary_name} must apply the shared JSON nesting-depth budget before json.loads.")


def _check_task_lifecycle_contracts(errors: list[str], sources: dict[str, str]) -> None:
    """Re-embed fencing, bulk-delete cancellation, and reaper latch contracts."""
    surreal = sources["surreal"]
    views = sources["views"]
    tasks_source = sources["tasks_source"]
    _require(
        errors,
        surreal,
        ("def claim_document_for_reembedding", "if task_name:", "cancel_requested != true"),
        "Re-embedding claims must fence named tasks and reject cancellations.",
    )
    _require(
        errors,
        views,
        ("def _abort_inflight_processing", "cancel_document_task(doc_uuid,"),
        "Bulk document deletion must invoke task cancellation for in-flight documents.",
    )
    _require(
        errors,
        tasks_source,
        ("def _reap_single_stale_doc", "CANCEL_REQUESTED: False"),
        "Task reaper auto-retry must clear CANCEL_REQUESTED to avoid recovery latch deadlock.",
    )


def _check_expiry_semantics_contracts(errors: list[str], sources: dict[str, str]) -> None:
    """SurrealDB NONE-ordering guards on expiry comparisons.

    SurrealDB sorts NONE below every datetime, so a bare `expires_at <=`
    or `< time::now()` comparison matches rows with no expiry at all. Every
    expiry-ordering comparison in the purge/retention paths must be guarded
    explicitly; the Django offline legs exclude NULL rows natively, so only
    these assertions pin the production behavior short of the live-engine
    contract tests.
    """
    surreal = sources["surreal"]
    _require(
        errors,
        surreal,
        ("expires_at IS NOT NONE AND expires_at <= <datetime> $now",),
        "list_expired_documents must exclude NONE-expiry rows or the hourly "
        "retention sweep purges every in-flight/FAILED document (they carry "
        "no expires_at until stage-3 completion).",
    )
    _require(
        errors,
        surreal,
        ("(expires_at IS NOT NONE AND expires_at < time::now())", "(expires_at IS NONE OR expires_at < time::now())"),
        "purge_expired_table must guard NONE rows explicitly: unguarded, the "
        "purge deletes permanent kv_cache entries (OCR/refinement caches) and "
        "the reap_null_expires_at opt-in is a no-op.",
    )
    _require(
        errors,
        surreal,
        ("DELETE FROM kv_cache WHERE cache_key = $cache_key AND expires_at IS NOT NONE AND expires_at <= time::now()",),
        "kv_cache_add reclaim must not delete permanent (NONE-expiry) lock "
        "rows or the mutual-exclusion primitive silently voids.",
    )


def _check_export_contracts(errors: list[str], sources: dict[str, str]) -> None:
    """Export escaping and XLSX parser budget contracts."""
    exports = sources["exports"]
    _require(
        errors,
        exports,
        ('replace("\\r", "\\\\r")', 'replace("\\n", "\\\\n")'),
        "YAML export values must escape carriage returns and line feeds.",
    )
    _require(
        errors,
        exports,
        ("_validate_xlsx_archive", "_XLSX_MAX_ROWS", "_XLSX_MAX_MARKDOWN_BYTES", "_bounded_excel_row"),
        "XLSX parsing must enforce archive, row, cell, and rendered-output budgets.",
    )


def _check_dashboard_contracts(errors: list[str], sources: dict[str, str]) -> None:
    """Dashboard polling, RAG streaming, and credential-storage contracts."""
    dashboard = sources["dashboard"]
    login = sources["login"]
    recovery = sources["recovery"]
    _require(
        errors,
        dashboard,
        ("visibilitychange", "document.visibilityState", "newVisibleDocument && !globalThis._reloadTriggered"),
        "Dashboard polling must pause while hidden and guard reloads.",
    )
    _require(
        errors,
        dashboard,
        ("executeRagStream", "'/api/v1/stream-query/'", "ragAnswer.textContent += event.token", "'/rag-search/'"),
        "Dashboard RAG must stream text-safe SSE tokens and retain the JSON fallback.",
    )
    if "sessionStorage" in login or "sessionStorage" in recovery:
        errors.append("Recovery credentials must not be persisted in web storage.")


def _check_dedup_contracts(errors: list[str], sources: dict[str, str]) -> None:
    """Tenant-scoped document deduplication contracts."""
    views = sources["views"]
    dedup_lookup = views.partition("def _find_existing_doc_by_hash")[2].partition("def _get_dedup_field")[0]
    if not dedup_lookup:
        errors.append("Tenant deduplication source anchors are missing.")
    if (
        "status = 'COMPLETED' LIMIT 1" in dedup_lookup
        or "SourceDocument.objects.filter(file_hash=file_hash" in dedup_lookup
    ):
        errors.append("Private document deduplication must not fall back to a global hash lookup.")


def _check_provenance_contracts(errors: list[str], sources: dict[str, str]) -> None:
    """SurrealDB provenance UPSERT, Eventarc generation, and anchor versioning contracts."""
    surreal = sources["surreal"]
    surreal_schema = sources["surreal_schema"]
    _require(
        errors,
        surreal,
        ("UPSERT $s MERGE {", "UPSERT $a MERGE {", "UPSERT $c MERGE {"),
        "Schemafull provenance UPSERT retry paths must merge rather than erase required server-default fields.",
    )
    _require(
        errors,
        sources["eventarc"] + "\n" + surreal_schema + "\n" + surreal,
        (
            "gcs_generation",
            "stale-generation",
            "access_uri=access_uri",
            "DEFINE FIELD IF NOT EXISTS gcs_generation",
            '$sha256 != ""',
        ),
        "Eventarc provenance must persist object generations, skip stale generations, and extract through pinned access URIs.",
    )
    _require(
        errors,
        sources["eventarc"],
        (
            '"status": "dropped", "reason": "permanent-validation-failure"',
            '"status": "dropped", "reason": "invalid-envelope"',
        ),
        "Eventarc terminal validation failures must ack-drop (200): a 4xx is a NACK to Pub/Sub and loops "
        "the immutable poison message for the full subscription retention window with no dead-letter parking.",
    )
    _require(
        errors,
        sources["eventarc"],
        ("_deferred_object_still_exists", "ending the defer chain"),
        "Deferred digitalization must probe the pinned generation and end the chain when lifecycle rules delete the object.",
    )
    _require(
        errors,
        surreal,
        (
            "execute_write_transaction",
            '"version": ver,\n            "anchors": payload_anchors,',
            "source_version",
            "$version = $counter_version",
            "ver != slug_current",
            "ver < max_existing",
            "return 0",
        ),
        "Stale anchor versions must not reactivate superseded provenance in online or offline stores.",
    )


def _check_rate_limit_contracts(errors: list[str], sources: dict[str, str]) -> None:
    """Fail-closed rate-limit backend contracts across Surreal, export, RAG, and SFT paths."""
    surreal = sources["surreal"]
    views = sources["views"]
    _require(
        errors,
        surreal,
        ("Unexpected SurrealDB transaction result; denying request.", "return False"),
        "Unexpected production rate-limit results must deny the request.",
    )
    _require(
        errors,
        views,
        # Round-21 shape: the reservation-token refactor routes backend
        # failures through the shared fail-closed helper (returns None), and
        # the caller must treat None as denial. The triple pins the helper's
        # presence in the consume path, the denial branch, and the backend
        # error log — the semantic contract is unchanged.
        ("_acquire_export_reservation_surreal", "reservation is None", "[ExportRateLimit] SurrealDB rate limit error"),
        "Export rate-limit backend failures must deny the request.",
    )
    _require(
        errors,
        views,
        (
            "[RAGRateLimit] SurrealDB rate limit fallback error",
            "[RAGStreamRateLimit] SurrealDB rate limit fallback error",
            "[SFTPreviewRateLimit] SurrealDB rate limit fallback error",
        ),
        "RAG and SFT rate-limit backend failures must deny the request.",
    )


def _check_auth_credential_contracts(errors: list[str], sources: dict[str, str]) -> None:
    """Credential retirement, Supabase CAPTCHA, Turnstile, and admin-authority contracts."""
    base_template = sources["base_template"]
    models = sources["models"]
    surreal_schema = sources["surreal_schema"]
    views = sources["views"]
    auth = sources["auth"]
    if "openrouter_api_key" in base_template:
        errors.append("The web console must not render an OpenRouter credential input.")
    if "openrouter_api_key" in models or "openrouter_api_key" in surreal_schema:
        errors.append("Retired OpenRouter credentials must not remain in application persistence schemas.")
    _require(
        errors,
        surreal_schema,
        ("DEFINE EVENT OVERWRITE evt_attempt_fsrs_update", 'fsrs_reps += IF $event = "CREATE" THEN 1 ELSE 0 END'),
        "The production FSRS event must be replaceable on schema application and increment reps exactly once per new attempt.",
    )
    _require(
        errors,
        views,
        ("gotrue_meta_security", "SUPABASE_CONFIRM_EMAIL_REQUIRED", "email_confirmed_at"),
        "Supabase Auth must forward CAPTCHA and enforce configured email confirmation.",
    )
    if "verify_turnstile_token" in views + auth:
        errors.append("Single-use Turnstile tokens must not be redeemed before Supabase GoTrue verification.")
    _require(
        errors,
        auth,
        ("ADMIN_EMAIL", "app_metadata"),
        "Supabase app metadata must not be the authority for administrator access.",
    )


def _uses_login_required(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """True when any decorator applies login_required (bare name, attribute, or call form)."""
    return any(
        (isinstance(dec, ast.Name) and dec.id == "login_required")
        or (isinstance(dec, ast.Attribute) and dec.attr == "login_required")
        or (
            isinstance(dec, ast.Call)
            and (
                (isinstance(dec.func, ast.Name) and dec.func.id == "login_required")
                or (isinstance(dec.func, ast.Attribute) and dec.func.attr == "login_required")
            )
        )
        for dec in node.decorator_list
    )


def _view_authz_violation(node: ast.AST, public_view_names: frozenset[str]) -> str | None:
    if isinstance(node, ast.ClassDef) and not node.name.startswith("_"):
        base_names = [ast.unparse(base) for base in node.bases]
        view_base_idx = next((i for i, name in enumerate(base_names) if name.endswith("View")), None)
        if view_base_idx is not None and node.name not in public_view_names:
            if "LoginRequiredMixin" not in base_names:
                return f"View {node.name} must inherit LoginRequiredMixin or be deliberately allowlisted as public."
            # Django CBV dispatch resolves via MRO: LoginRequiredMixin placed
            # after a View base is shadowed and never runs.
            if base_names.index("LoginRequiredMixin") > view_base_idx:
                return (
                    f"View {node.name} must place LoginRequiredMixin before "
                    f"{base_names[view_base_idx]} so its dispatch() wins the MRO."
                )
    elif (
        isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name.endswith("_view")
        and node.name not in public_view_names
        and not _uses_login_required(node)
    ):
        return f"Function-based view {node.name} must use @login_required or be deliberately allowlisted as public."
    return None


def _check_view_authz_contracts(errors: list[str], sources: dict[str, str]) -> None:
    """Every routed view must require authentication unless explicitly classified public."""
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    try:
        from core.public_routes import PUBLIC_VIEW_NAMES, SELF_GATED_VIEW_NAMES
    except ImportError:
        errors.append(
            "core.public_routes must remain importable so the public-route registry stays the single source of truth."
        )
        return
    _require(
        errors,
        sources.get("middleware", ""),
        (
            "core.public_routes",
            "PUBLIC_PATH_PREFIXES",
            "PUBLIC_EXACT_PATHS",
            "PUBLIC_SESSION_REPAIR_URL_NAMES",
            "PASSWORD_CHANGE_EXEMPT_URL_NAMES",
        ),
        "core/middleware.py must consume the canonical public-route registry from core.public_routes.",
    )
    public_view_names = PUBLIC_VIEW_NAMES | SELF_GATED_VIEW_NAMES
    try:
        tree = ast.parse(sources["views"])
    except SyntaxError:
        errors.append("View sources must remain parseable Python for authorization contract checks.")
        return
    for node in ast.walk(tree):
        violation = _view_authz_violation(node, public_view_names)
        if violation:
            errors.append(violation)


def _derives_from_view(node: ast.AST) -> TypeGuard[ast.ClassDef]:
    return isinstance(node, ast.ClassDef) and any(
        (isinstance(base, ast.Name) and base.id == "View") or (isinstance(base, ast.Attribute) and base.attr == "View")
        for base in node.bases
    )


def _calls_oidc_verify(node: ast.AST) -> bool:
    return any(
        isinstance(sub, ast.Call)
        and (
            (isinstance(sub.func, ast.Name) and sub.func.id == "verify_oidc_token")
            or (isinstance(sub.func, ast.Attribute) and sub.func.attr == "verify_oidc_token")
        )
        for sub in ast.walk(node)
    )


def _check_service_receiver_contracts(errors: list[str], sources: dict[str, str]) -> None:
    """Routed machine receivers outside extractor/views must verify OIDC tokens.

    ``CloudTaskHandlerView`` and ``EventarcGCSRawView`` are session-auth
    exempt by design (Cloud Tasks / Eventarc callers carry no Django session);
    their contract is ``verify_oidc_token`` inside the view class, which the
    LoginRequiredMixin sweep cannot see because it only scans view sources.
    """
    for key, label in (
        ("task_handlers", "extractor/tasks/task_handlers.py"),
        ("eventarc", _EVENTARC_RECEIVER_PATH),
    ):
        src = sources.get(key, "")
        try:
            tree = ast.parse(src)
        except SyntaxError:
            errors.append(f"{label} must remain parseable Python for receiver contract checks.")
            continue
        for node in ast.walk(tree):
            if not _derives_from_view(node):
                continue
            if not _calls_oidc_verify(node):
                errors.append(f"Service receiver {node.name} in {label} must call verify_oidc_token before dispatch.")


def _check_settings_write_contracts(errors: list[str], sources: dict[str, str]) -> None:
    """Deletion spend accounting, settings-write authority, and normalizer dry-run contracts."""
    models = sources["models"]
    views = sources["views"]
    settings_normalizer = sources["settings_normalizer"]
    spend_delete_signal = models.partition("def flush_cost_to_monthly_log")[2].partition(
        "@receiver(post_save, sender=SourceDocument)"
    )[0]
    _require(
        errors,
        spend_delete_signal,
        ("is_offline()", "return"),
        "Online document deletion must not double-count spend through the Django mirror signal.",
    )
    _require(
        errors,
        views,
        ("class SaveSettingsView", "is_superuser_only(self.request.user)", "or not parsed.netloc"),
        "Global settings must be superuser-only and accept only strict HTTPS origins.",
    )
    _require(
        errors,
        settings_normalizer,
        ('parser.add_argument("--apply"', "Dry run only", "has_retired_field", "postcondition failed"),
        "System-settings normalization must remain dry-run by default and verify retired-field removal explicitly.",
    )


# Deferred-import boundaries: cycle-closing edges that must stay
# function-local. ``exact`` matches the module path itself (``from extractor
# import surreal_db`` resolves through the ``module.name`` composite);
# ``prefix`` also rejects every submodule under the root. Entries may name a
# package directory (every ``*.py`` inside is checked) or a single file for
# file-scoped seams that would false-positive under a naive directory rule.
_DEFERRED_IMPORT_BOUNDARIES: tuple[tuple[str, tuple[str, ...], str, str], ...] = (
    (
        "extractor/surreal",
        (_SURREAL_DB_FACADE, "extractor.models"),
        "exact",
        "surreal satellites must reach the facade and the Django ORM through function-local imports",
    ),
    (
        "extractor/tasks",
        ("extractor.tasks", "extractor.tasks.tasks_entry"),
        "exact",
        "task satellites must not top-import the package facade or tasks_entry orchestration",
    ),
    (
        "core",
        ("extractor",),
        "prefix",
        "the Django project layer must keep extractor imports function-local",
    ),
    (
        "extractor/utils.py",
        ("extractor.documents.document_projection", _SURREAL_DB_FACADE),
        "exact",
        "utils must keep document_projection and the surreal_db facade function-local to avoid import cycles",
    ),
    (
        "extractor/documents",
        (_SURREAL_DB_FACADE, "extractor.models"),
        "exact",
        "documents satellites must reach the surreal_db facade and the Django ORM through function-local imports",
    ),
    (
        "extractor/documents/document_projection.py",
        ("extractor.documents.file_markup",),
        "exact",
        "document_projection must keep file_markup function-local to avoid import cycles",
    ),
    (
        "extractor/llm/llm_stages_anchors.py",
        ("extractor.llm.llm_stages",),
        "exact",
        "llm_stages satellites must keep the llm_stages facade function-local to avoid import cycles",
    ),
    (
        "extractor/llm/llm_stages_pipeline.py",
        ("extractor.llm.llm_stages",),
        "exact",
        "llm_stages satellites must keep the llm_stages facade function-local to avoid import cycles",
    ),
    (
        "extractor/rag/core.py",
        ("extractor.rag.pipeline",),
        "exact",
        "rag core must keep pipeline function-local to avoid the core<->pipeline import cycle",
    ),
)


def _module_is_forbidden(module: str, forbidden: tuple[str, ...], mode: str) -> bool:
    if mode == "prefix":
        return any(module == root or module.startswith(root + ".") for root in forbidden)
    return module in forbidden


def _top_level_import_hit(node: ast.AST, forbidden: tuple[str, ...], mode: str) -> str | None:
    """Return the forbidden module target imported at module top level, or None."""
    if isinstance(node, ast.ImportFrom):
        module = node.module or ""
        targets = [module] + [f"{module}.{alias.name}" for alias in node.names]
        return next((t for t in targets if _module_is_forbidden(t, forbidden, mode)), None)
    if isinstance(node, ast.Import):
        return next((alias.name for alias in node.names if _module_is_forbidden(alias.name, forbidden, mode)), None)
    return None


def _check_deferred_import_boundaries(errors: list[str]) -> None:
    """Cycle-closing imports must stay function-local, not just the facade seam.

    ``extractor.surreal_db`` eagerly re-exports every satellite at module
    bottom, so a satellite that top-imports the facade creates an
    order-dependent circular ImportError. The same hazard applies to the
    other documented deferred seams: surreal satellites reaching Django
    models, task satellites reaching the ``extractor.tasks`` facade or the
    ``tasks_entry`` orchestration module, and ``core/`` reaching any
    ``extractor.*`` module. Top-level imports on these edges are contract
    violations; function-local imports stay required.
    """
    for relative_path, forbidden, mode, guidance in _DEFERRED_IMPORT_BOUNDARIES:
        target = ROOT / relative_path
        paths = [target] if target.is_file() else sorted(target.glob("*.py"))
        for path in paths:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in tree.body:
                hit = _top_level_import_hit(node, forbidden, mode)
                if hit is not None:
                    errors.append(f"{path.relative_to(ROOT)} must not top-level import '{hit}'; {guidance}.")


def _check_application_contracts(errors: list[str], sources: dict[str, str]) -> None:
    """Run all application-level reliability contract checks in stable order."""
    _check_deferred_import_boundaries(errors)
    _check_runtime_config_contracts(errors, sources)
    _check_task_lifecycle_contracts(errors, sources)
    _check_expiry_semantics_contracts(errors, sources)
    _check_export_contracts(errors, sources)
    _check_dashboard_contracts(errors, sources)
    _check_dedup_contracts(errors, sources)
    _check_provenance_contracts(errors, sources)
    _check_rate_limit_contracts(errors, sources)
    _check_auth_credential_contracts(errors, sources)
    _check_view_authz_contracts(errors, sources)
    _check_service_receiver_contracts(errors, sources)
    _check_settings_write_contracts(errors, sources)


def _deadline_numeric_constant(errors: list[str], src: str, pattern: str, label: str) -> float | None:
    """Evaluate the COMPLETE assigned expression as a numeric constant.

    Regex prefix capture accepts ``1650.0e-3`` as ``1650.0`` — a wrong-value
    pass exactly when the margin collapses (CodeRabbit round-1 on #577).
    Parse the full expression with ast and fail closed on anything that is
    not a plain numeric literal so the contract stays machine-checkable.
    """
    match = re.search(pattern, src)
    if not match:
        errors.append(f"Deadline-margin constants must remain parseable: {label} assignment missing.")
        return None
    try:
        node = ast.parse(match.group(1), mode="eval").body
    except SyntaxError:
        errors.append(f"Deadline-margin constants must remain parseable: {label} expression is not valid Python.")
        return None
    sign = 1.0
    while isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        if isinstance(node.op, ast.USub):
            sign = -sign
        node = node.operand
    if not (isinstance(node, ast.Constant) and isinstance(node.value, (int, float))):
        errors.append(
            f"Deadline-margin constants must stay plain numeric literals: {label} is a compound expression "
            "the checker refuses to evaluate (use the literal, not arithmetic)."
        )
        return None
    value = sign * float(node.value)
    if not math.isfinite(value):
        # 1e309 parses as a plain literal yet overflows to infinity: the
        # margin arithmetic then trivially passes while timedelta(minutes=...)
        # raises OverflowError at runtime — a wrong-value pass exactly when
        # the constant is most broken (CodeRabbit round-2 on #577).
        errors.append(
            f"Deadline-margin constants must stay finite: {label} evaluates to {value}, "
            "which overflows the timedelta arithmetic it feeds."
        )
        return None
    return value


def _check_deadline_margin_contract(errors: list[str]) -> None:
    """The reaper/heartbeat/dispatch-deadline margin invariant (audit round 9 R9-6).

    The reaper duplicates any execution whose heartbeat stopped more than
    ``staleness`` seconds ago. Legitimate executions heart-beat until
    heartbeat_max and die at the dispatch deadline (1740s). Unless
    staleness > deadline - heartbeat_max + beat_interval, a single jittered
    beat lets the reaper double-drive provider spend on live work. Parse the
    actual constants and verify the arithmetic rather than pinning numbers
    that can drift together."""
    pipeline_src = _read("extractor/tasks/tasks_pipeline.py")
    maintenance_src = _read("extractor/tasks/tasks_maintenance.py")

    interval = _deadline_numeric_constant(
        errors, pipeline_src, r"_HEARTBEAT_INTERVAL_SECONDS\s*=\s*([^\n#]+)", "heartbeat interval"
    )
    heartbeat_max = _deadline_numeric_constant(
        errors, pipeline_src, r"_HEARTBEAT_MAX_SECONDS\s*=\s*([^\n#]+)", "heartbeat max"
    )
    staleness_minutes = _deadline_numeric_constant(
        errors,
        maintenance_src,
        r"stale_threshold\s*=\s*timezone\.now\(\)\s*-\s*timedelta\(minutes=([^)\n]+)\)",
        "reaper staleness",
    )
    if interval is None or heartbeat_max is None or staleness_minutes is None:
        return
    staleness = staleness_minutes * 60.0
    dispatch_deadline = 1740.0
    margin = staleness - (dispatch_deadline - heartbeat_max + interval)
    if margin < 120.0:
        errors.append(
            f"Reaper/heartbeat margin is {margin:.0f}s (<120s floor): staleness({staleness:.0f}) must exceed "
            f"dispatch_deadline({dispatch_deadline:.0f}) - heartbeat_max({heartbeat_max:.0f}) + beat_interval({interval:.0f}) "
            "plus real safety, or jittered heartbeats duplicate live executions."
        )


def _check_migration_contract(errors: list[str], surreal_schema: str) -> None:
    migrator = _read("scripts/ops/migrate_surreal_namespace.py")
    schema_tables = set(re.findall(r"DEFINE TABLE IF NOT EXISTS (\w+)", surreal_schema))
    _, marker, table_list_section = migrator.partition("TABLES_TO_MIGRATE")
    if not marker:
        errors.append("Namespace migration table list marker TABLES_TO_MIGRATE is missing.")
        listed_tables: set[str] = set()
    else:
        listed_tables = set(re.findall(r'^\s+"(\w+)",\s*$', table_list_section.split("]")[0], re.M))
    if schema_tables != listed_tables:
        errors.append(
            "Namespace migration table list must cover every schema.surql table "
            f"(missing: {sorted(schema_tables - listed_tables)}, extra: {sorted(listed_tables - schema_tables)})."
        )


def main() -> int:
    """Verify task, tenant, auth, export, and deployment controls before remote checks."""
    try:
        sources = _load_contract_sources()
    except OSError as exc:
        print(f"FAILED: {exc}", file=sys.stderr)
        return 1

    errors: list[str] = []
    _check_application_contracts(errors, sources)
    _check_deadline_margin_contract(errors)
    _check_migration_contract(errors, sources["surreal_schema"])
    _check_infra_contracts(
        errors,
        sources["service_manifest"],
        sources["worker_manifest"],
        sources["cloudbuild"],
        sources["pulumi"],
        sources["sonar_autoscan"],
    )
    _check_deployment_identity(errors, (sources["service_manifest"], sources["worker_manifest"]), sources["cloudbuild"])

    if errors:
        print("FAILED: Reliability contract violation(s):", file=sys.stderr)
        for error in errors:
            print(f"  ✗ {error}", file=sys.stderr)
        return 1
    print("✓ Reliability contracts for task delivery, recovery, exports, and polling are enforced.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
