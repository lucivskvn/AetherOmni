#!/usr/bin/env python3
"""Fail-closed checks for reliability controls derived from review incidents."""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _read(relative_path: str) -> str:
    path = ROOT / relative_path
    if not path.is_file():
        raise FileNotFoundError(f"Required reliability-control file is missing: {relative_path}")
    return path.read_text(encoding="utf-8")


def _require(errors: list[str], source: str, required: tuple[str, ...], message: str) -> None:
    if not all(value in source for value in required):
        errors.append(message)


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
            "objects/raw/**",
            "korda-backup-schedule",
            "gcp.cloudscheduler.Job",
        ),
        "Pulumi must retain memory floors, private worker invoker role, Eventarc raw/ scope, and backup schedule.",
    )
    if ":latest" in service_manifest or ":latest" in worker_manifest:
        errors.append("Cloud Run service manifests must not deploy :latest container images.")
    if "https://*.run.app" in service_manifest or "https://*.run.app" in worker_manifest:
        errors.append("Cloud Run service manifests must not trust the shared run.app wildcard for CSRF.")
    if "TRUSTED_PROXY_CIDRS" not in service_manifest or "TRUSTED_PROXY_CIDRS" not in worker_manifest:
        errors.append("Cloud Run service manifests must configure explicit trusted proxy CIDRs.")
    broad_proxy_tokens = (
        "10.0.0.0/8",  # NOSONAR python:S1313 -- private CIDR denylist needle, not a trusted endpoint
        "172.16.0.0/12",  # NOSONAR python:S1313 -- private CIDR denylist needle, not a trusted endpoint
        "192.168.0.0/16",  # NOSONAR python:S1313 -- private CIDR denylist needle, not a trusted endpoint
        "fc00::/7",
    )
    deployment_text = "\n".join((service_manifest, worker_manifest, cloudbuild, pulumi))
    if any(token in deployment_text for token in broad_proxy_tokens):
        errors.append("Cloud Run trusted proxy configuration must not re-encode broad private-network trust.")
    if "*.cloudflareaccess.com" in deployment_text or ",.cloudflareaccess.com" in deployment_text:
        errors.append("Production trust configuration must not include registerable Cloudflare Access wildcards.")
    turnstile_surfaces = (service_manifest, worker_manifest, cloudbuild, pulumi)
    if any("CF_TURNSTILE_SECRET_KEY" in surface for surface in turnstile_surfaces):
        errors.append(
            "The Turnstile secret must remain in Supabase GoTrue configuration, not Django deployment surfaces, because tokens are single-use."
        )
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
    _require(
        errors,
        sonar_autoscan,
        (
            "sonar.sources=.",
            "sonar.tests=extractor/tests,core/tests,static/js/tests",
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
        ),
        "Cloud Build must bind source identity, require full version history, and verify both deployed images.",
    )
    if cloudbuild.count('--image="$${IMAGE_REFERENCE}"') != 2:
        errors.append("Both Cloud Run deploys must use the resolved SBOM image digest.")


def _check_task_authentication(errors: list[str], cloudbuild: str) -> None:
    _require(
        errors,
        _read("extractor/tasks/cloud_tasks.py"),
        ('"audience": service_url.rstrip("/")', "Cloud Tasks OIDC service account is not configured"),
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
        ("require_enabled_secret", "scripts/verify_gcp_prerequisites.py", "korda-tasks-invoker@${PROJECT_ID}"),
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
        for pattern in ("file_*.py", "export_*.py", "documents/file_*.py", "documents/export_*.py")
        for path in extractor_dir.glob(pattern)
    )
    views_dir = extractor_dir / "views"
    view_paths = {str(path.relative_to(ROOT)) for path in extractor_dir.glob("view_*.py")}
    if views_dir.is_dir():
        view_paths |= {str(path.relative_to(ROOT)) for path in views_dir.glob("*.py")}
    elif (extractor_dir / "views.py").is_file():
        view_paths.add("extractor/views.py")
    task_paths = sorted(str(path.relative_to(ROOT)) for path in (extractor_dir / "tasks").glob("*.py"))
    return {
        "settings": _read("core/settings.py"),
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
        "settings_normalizer": _read("scripts/normalize_system_settings.py"),
        "surreal_schema": _read("schema.surql"),
        "sonar_autoscan": _read(".sonarcloud.properties"),
        "json_security": _read("extractor/json_security.py"),
        "eventarc": _read("extractor/eventarc_gcs.py"),
        "tasks_source": "\n".join(_read(path) for path in task_paths),
    }


def _check_application_contracts(errors: list[str], sources: dict[str, str]) -> None:
    settings = sources["settings"]
    surreal = sources["surreal"]
    exports = sources["exports"]
    views = sources["views"]
    dashboard = sources["dashboard"]
    login = sources["login"]
    recovery = sources["recovery"]
    base_template = sources["base_template"]
    auth = sources["auth"]
    models = sources["models"]
    settings_normalizer = sources["settings_normalizer"]
    surreal_schema = sources["surreal_schema"]
    json_security = sources["json_security"]
    eventarc = sources["eventarc"]
    tasks_source = sources["tasks_source"]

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
        ("MAX_JSON_NESTING_DEPTH", "json_nesting_within_budget", "_next_lexer_state"),
        "JSON request parsing must enforce a deterministic nesting-depth budget independent of the process C stack.",
    )
    for boundary_name, boundary_source in (
        ("JSON views", views),
        ("Cloud Tasks", tasks_source),
        ("Eventarc", eventarc),
    ):
        if "json_nesting_within_budget" not in boundary_source:
            errors.append(f"{boundary_name} must apply the shared JSON nesting-depth budget before json.loads.")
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
    dedup_lookup = views.partition("def _find_existing_doc_by_hash")[2].partition("def _get_dedup_field")[0]
    if not dedup_lookup:
        errors.append("Tenant deduplication source anchors are missing.")
    if (
        "status = 'COMPLETED' LIMIT 1" in dedup_lookup
        or "SourceDocument.objects.filter(file_hash=file_hash" in dedup_lookup
    ):
        errors.append("Private document deduplication must not fall back to a global hash lookup.")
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
        surreal,
        (
            "_execute_write_transaction",
            '"version": ver,\n            "anchors": payload_anchors,',
            "$existing.version + 1",
            "UPDATE source SET updated_at = time::now()",
            "WHERE id = $s AND version = $version",
            "ver < max_existing",
            "return 0",
        ),
        "Stale anchor versions must not reactivate superseded provenance in online or offline stores.",
    )
    _require(
        errors,
        surreal,
        ("Unexpected SurrealDB transaction result; denying request.", "return False"),
        "Unexpected production rate-limit results must deny the request.",
    )
    _require(
        errors,
        views,
        ("[ExportRateLimit] SurrealDB rate limit fallback error", "return False"),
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


def _check_migration_contract(errors: list[str], surreal_schema: str) -> None:
    migrator = _read("scripts/migrate_surreal_namespace.py")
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
