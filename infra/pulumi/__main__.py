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

"""
Pulumi GCP Infrastructure for KORDA Platform.
Provisions:
- Ephemeral & Backup GCS buckets via ComplianceBucket (Soft Delete OFF on ephemeral)
- Cloud Tasks Queue for asynchronous document processing
- Least-privilege IAM Service Account & worker-scoped bindings
- Cloud Run v2 Services: korda-web & korda-worker via ScaleToZeroWorker
- Eventarc Trigger scoped to raw/ GCS uploads
"""

from __future__ import annotations

import base64
import os

import pulumi
import pulumi_gcp as gcp
from components import ComplianceBucket, EventarcRawTrigger, ScaleToZeroWorker, WorkerSizing

config = pulumi.Config()
gcp_config = pulumi.Config("gcp")

project = (
    gcp_config.get("project")
    or os.getenv("GCP_PROJECT_ID")
    or os.getenv("GOOGLE_CLOUD_PROJECT")
    or os.getenv("CLOUDSDK_CORE_PROJECT")
)
if not project or "${" in project:
    raise ValueError(
        "GCP project ID must be specified via 'pulumi config set gcp:project <id>' or GCP_PROJECT_ID env var."
    )

region = config.get("resource_region") or os.getenv("GCP_REGION") or "asia-southeast1"
provider_region = gcp_config.get("region") or region
# queue_region fails closed like release_version: silently deriving it from
# the provider region diverges from Cloud Build's independent _QUEUE_REGION
# default (asia-southeast2 vs asia-southeast1), so a fresh stack would create
# the queue in one region while the next deploy train points both services at
# another — every create_task then NotFounds after the task identity is
# already persisted, stranding documents in PENDING. Requiring the explicit
# pin surfaces the placement decision once at stack setup instead of at the
# first stranded extraction.
queue_region = config.get("queue_region") or os.getenv("GCP_QUEUE_LOCATION")
if not queue_region:
    raise ValueError(
        "Cloud Tasks queue region must be specified explicitly via 'pulumi config set korda-infra:queue_region <region>'"
        " or GCP_QUEUE_LOCATION env var — it is independently configured from the provider region by contract."
    )


def _is_semver(value: str) -> bool:
    parts = value.split(".")
    return len(parts) == 3 and all(part.isascii() and part.isdigit() for part in parts)


# Stack configuration parameters
release_version = config.get("release_version") or os.getenv("RELEASE_VERSION")
image_tag = config.get("image_tag") or os.getenv("IMAGE_TAG")
if not release_version or not _is_semver(release_version):
    raise ValueError("A computed semantic release_version is required for the Pulumi stack.")
if not image_tag or image_tag == "latest":
    raise ValueError("A computed IMAGE_TAG is required; floating 'latest' is not deployable.")
if image_tag != release_version:
    raise ValueError("IMAGE_TAG must match the computed release_version for release verification.")
web_min_instances = config.get_int("web_min_instances") or 0
web_max_instances = config.get_int("web_max_instances") or 5
worker_min_instances = config.get_int("worker_min_instances") or 0
worker_max_instances = config.get_int("worker_max_instances") or 5

# Pin invokes to the configured project/region rather than ambient credentials
gcp_provider = gcp.Provider("gcp-provider", project=project, region=provider_region)
project_info = gcp.organizations.get_project(project_id=project, opts=pulumi.InvokeOptions(provider=gcp_provider))

# 1. Ephemeral Media & Export Bucket (Soft Delete OFF, Versioning OFF, Prefix Lifecycles)
media_bucket = ComplianceBucket(
    "korda-media",
    bucket_name=f"{project}-media-korda",
    location=region,
    project=project,
    ephemeral=True,
    legacy_name="korda-media-bucket",
    protect=True,
    opts=pulumi.ResourceOptions(provider=gcp_provider),
)

# 1b. Off-Host SurrealDB Backup Bucket (Soft Delete ON, Versioning ON)
backup_bucket = ComplianceBucket(
    "korda-backup",
    bucket_name=f"{project}-backup-korda",
    location=region,
    project=project,
    ephemeral=False,
    backup_retention_days=90,
    protect=True,
    opts=pulumi.ResourceOptions(provider=gcp_provider),
)

queue_name = config.get("queue_name") or os.getenv("CLOUD_TASKS_QUEUE") or "extractor-tasks-v2"

# 2. Cloud Tasks Queue
tasks_queue = gcp.cloudtasks.Queue(
    "korda-tasks-queue",
    name=queue_name,
    location=queue_region,
    project=project,
    rate_limits=gcp.cloudtasks.QueueRateLimitsArgs(
        max_concurrent_dispatches=10,
        max_dispatches_per_second=50.0,
    ),
    retry_config=gcp.cloudtasks.QueueRetryConfigArgs(
        max_attempts=5,
        min_backoff="1s",
        max_backoff="300s",
        max_doublings=4,
    ),
    opts=pulumi.ResourceOptions(provider=gcp_provider),
)

# 3. Dedicated Service Account for Cloud Run & Tasks
service_account = gcp.serviceaccount.Account(
    "korda-service-account",
    account_id="korda-runtime",
    display_name="KORDA Cloud Run Runtime Service Account",
    project=project,
    opts=pulumi.ResourceOptions(provider=gcp_provider),
)

# Keep task tokens separate from the runtime identity's data-access permissions.
task_invoker_account = gcp.serviceaccount.Account(
    "korda-task-invoker-account",
    account_id="korda-tasks-invoker",
    display_name="KORDA Cloud Tasks worker invocation",
    opts=pulumi.ResourceOptions(provider=gcp_provider),
)

# Least-privilege IAM bindings
RUN_INVOKER_ROLE = "roles/run.invoker"
# Index alignment contract: resource names korda-iam-N are positional in
# existing stack state. Indices 0-4 mirror the roles recorded in the prod
# state so reconciliation produces no spurious replacements; genuinely new
# roles append at fresh indices. Retired roles (secretAccessor pending
# per-secret migration verification, run.invoker superseded by the dedicated
# task-invoker identity) are dropped in a separate contract-phase apply only
# after the replacement bindings are verified live.
iam_roles = [
    "roles/aiplatform.user",
    "roles/secretmanager.secretAccessor",
    "roles/cloudtasks.enqueuer",
    "roles/run.invoker",
    "roles/run.viewer",
    "roles/eventarc.eventReceiver",
]

iam_members = []
for idx, role in enumerate(iam_roles):
    member = gcp.projects.IAMMember(
        f"korda-iam-{idx}",
        project=project,
        role=role,
        member=service_account.email.apply(lambda email: f"serviceAccount:{email}"),
        opts=pulumi.ResourceOptions(provider=gcp_provider),
    )
    iam_members.append(member)

# serviceAccountUser on itself supports self-referential act-as flows.
# serviceAccountTokenCreator is scoped to the runtime account itself so Cloud
# Run can IAM-sign short-lived, generation-pinned GCS URLs without storing a
# private service-account key in the image or Secret Manager.
for sa_idx, sa_role in enumerate(["roles/iam.serviceAccountUser", "roles/iam.serviceAccountTokenCreator"]):
    sa_member = gcp.serviceaccount.IAMMember(
        f"korda-sa-self-iam-{sa_idx}",
        service_account_id=service_account.name,
        role=sa_role,
        member=service_account.email.apply(lambda email: f"serviceAccount:{email}"),
        opts=pulumi.ResourceOptions(provider=gcp_provider),
    )
    iam_members.append(sa_member)

for resource_name, principal in (
    ("korda-task-creator-act-as", service_account.email.apply(lambda email: f"serviceAccount:{email}")),
    (
        "korda-task-agent-act-as",
        f"serviceAccount:service-{project_info.number}@gcp-sa-cloudtasks.iam.gserviceaccount.com",
    ),
):
    iam_members.append(
        gcp.serviceaccount.IAMMember(
            resource_name,
            service_account_id=task_invoker_account.name,
            role="roles/iam.serviceAccountUser",
            member=principal,
            opts=pulumi.ResourceOptions(provider=gcp_provider),
        )
    )

gcp.projects.IAMMember(
    "korda-gcs-pubsub-publisher",
    project=project,
    role="roles/pubsub.publisher",
    member=f"serviceAccount:service-{project_info.number}@gs-project-accounts.iam.gserviceaccount.com",
    opts=pulumi.ResourceOptions(provider=gcp_provider),
)

gcp.cloudtasks.QueueIamMember(
    "korda-queue-task-deleter",
    name=tasks_queue.name,
    location=queue_region,
    project=project,
    role="roles/cloudtasks.taskDeleter",
    member=service_account.email.apply(lambda email: f"serviceAccount:{email}"),
    opts=pulumi.ResourceOptions(
        provider=gcp_provider,
        aliases=[pulumi.Alias(name="korda-task-deleter")],
    ),
)

# document_task_still_queued() calls tasks.get on recorded task names; grant a
# queue-scoped custom role with only that permission (least privilege over
# roles/cloudtasks.viewer, which adds list/full-view).
tasks_reader_role = gcp.projects.IAMCustomRole(
    "korda-tasks-reader-role",
    project=project,
    role_id="kordaTasksReader",
    title="KORDA Cloud Tasks Reader",
    description="Read a single Cloud Task by name so the stale-task reaper can verify queued deliveries.",
    permissions=["cloudtasks.tasks.get"],
    stage="GA",
    opts=pulumi.ResourceOptions(provider=gcp_provider),
)

gcp.cloudtasks.QueueIamMember(
    "korda-queue-task-reader",
    name=tasks_queue.name,
    location=queue_region,
    project=project,
    role=tasks_reader_role.name,
    member=service_account.email.apply(lambda email: f"serviceAccount:{email}"),
    opts=pulumi.ResourceOptions(provider=gcp_provider),
)

media_bucket_object_admin = gcp.storage.BucketIAMMember(
    "korda-bucket-object-admin",
    bucket=media_bucket.name,
    role="roles/storage.objectAdmin",
    member=service_account.email.apply(lambda email: f"serviceAccount:{email}"),
    opts=pulumi.ResourceOptions(
        provider=gcp_provider,
        aliases=[pulumi.Alias(name="korda-bucket-iam")],
    ),
)

# backups/ objects stay write-only (objectCreator) so the runtime identity
# cannot read or delete backup history. The staged-export lifecycle needs
# get/create/update/delete ONLY under staging/, granted via an IAM condition.
backup_bucket_object_creator = gcp.storage.BucketIAMMember(
    "korda-backup-bucket-object-creator",
    bucket=backup_bucket.name,
    role="roles/storage.objectCreator",
    member=service_account.email.apply(lambda email: f"serviceAccount:{email}"),
    opts=pulumi.ResourceOptions(provider=gcp_provider),
)

backup_staging_role = gcp.projects.IAMCustomRole(
    "korda-backup-staging-role",
    project=project,
    role_id="kordaBackupStagingManager",
    title="KORDA Backup Staging Manager",
    description="Object access limited to the staging/ prefix for in-flight SurrealDB export promotion.",
    permissions=[
        "storage.objects.create",
        "storage.objects.delete",
        "storage.objects.get",
        "storage.objects.update",
    ],
    stage="GA",
    opts=pulumi.ResourceOptions(provider=gcp_provider),
)

backup_staging_binding = gcp.storage.BucketIAMMember(
    "korda-backup-bucket-staging-manager",
    bucket=backup_bucket.name,
    role=backup_staging_role.name,
    member=service_account.email.apply(lambda email: f"serviceAccount:{email}"),
    condition=backup_bucket.bucket.name.apply(
        lambda b: gcp.storage.BucketIAMMemberConditionArgs(
            title="backup-staging-prefix-only",
            description="Restrict object access to the staging/ prefix used for in-flight exports.",
            expression=f"resource.name.startsWith('projects/_/buckets/{b}/objects/staging/')",
        )
    ),
    opts=pulumi.ResourceOptions(provider=gcp_provider),
)

# The GitHub-connected Cloud Build trigger runs as the default compute service
# account. scripts/ops/verify_gcp_prerequisites.py performs get/getIamPolicy reads
# on the media bucket, runtime/invoker service accounts, worker service, and
# tasks queue; without these permissions every deploy fails at the
# validate-prerequisites step. Grant a narrow custom role covering exactly
# those reads — no write or IAM-mutation permissions.
deployer_preflight_role = gcp.projects.IAMCustomRole(
    "korda-deploy-preflight-role",
    project=project,
    role_id="kordaDeployPreflight",
    title="KORDA Deploy Preflight Reader",
    description=(
        "Read-only resource and IAM-policy access required by scripts/ops/verify_gcp_prerequisites.py during Cloud Build."
    ),
    permissions=[
        "storage.buckets.get",
        "storage.buckets.getIamPolicy",
        "iam.serviceAccounts.get",
        "iam.serviceAccounts.getIamPolicy",
        "run.services.get",
        "run.services.getIamPolicy",
        "cloudtasks.queues.get",
        "cloudtasks.queues.getIamPolicy",
    ],
    stage="GA",
    opts=pulumi.ResourceOptions(provider=gcp_provider),
)

gcp.projects.IAMMember(
    "korda-deploy-preflight-binding",
    project=project,
    role=deployer_preflight_role.name,
    member=f"serviceAccount:{project_info.number}-compute@developer.gserviceaccount.com",
    opts=pulumi.ResourceOptions(provider=gcp_provider),
)

# 4. Artifact Registry Repository (for container images)
artifact_repo_id = config.get("artifact_repo_id") or "cloud-run-source-deploy"
artifact_repo = gcp.artifactregistry.Repository(
    "korda-artifact-registry",
    repository_id=artifact_repo_id,
    location=region,
    format="DOCKER",
    description="Cloud Run Source Deployments",
    cleanup_policy_dry_run=False,
    cleanup_policies=[
        # Tagged (release) images must never auto-delete: the deployed digest
        # falls out of any most-recent KEEP window within weeks, and deleting
        # it leaves every future scale-up, revision restart, and self-healing
        # event failing image-pull — a silent ticking outage exactly the
        # digest-pinning contract exists to prevent. Only untagged scratch
        # images are garbage-collected.
        gcp.artifactregistry.RepositoryCleanupPolicyArgs(
            id="delete-untagged-after-1-day",
            action="DELETE",
            condition=gcp.artifactregistry.RepositoryCleanupPolicyConditionArgs(
                older_than="86400s",
                tag_state="UNTAGGED",
            ),
        ),
        gcp.artifactregistry.RepositoryCleanupPolicyArgs(
            id="keep-10-most-recent-per-package",
            action="KEEP",
            most_recent_versions=gcp.artifactregistry.RepositoryCleanupPolicyMostRecentVersionsArgs(keep_count=10),
        ),
    ],
    opts=pulumi.ResourceOptions(provider=gcp_provider),
)

# Retain the pre-existing registry so state reconciliation never deletes its images.
legacy_artifact_repo = gcp.artifactregistry.Repository(
    "korda-repo",
    repository_id="korda-repo",
    location=region,
    format="DOCKER",
    description="Docker container registry for KORDA images",
    opts=pulumi.ResourceOptions(provider=gcp_provider, protect=True),
)

container_image = (
    config.get("container_image") or f"{region}-docker.pkg.dev/{project}/{artifact_repo_id}/korda:{image_tag}"
)

custom_domain = config.get("custom_domain")
extra_allowed_hosts = config.get("extra_allowed_hosts") or ""
extra_csrf_origins = config.get("extra_csrf_origins") or ""

# The task handler verifies OIDC audience against this WORKER_URL value, so
# scheduler dispatches must target the same project-number URL form. Derive it
# from the single service-name constant so a rename cannot desync the env var,
# the OIDC audience, and the Cloud Run service itself.
worker_service_name = "korda-worker"
worker_task_base_url = f"https://{worker_service_name}-{project_info.number}.{region}.run.app"

common_env = [
    gcp.cloudrunv2.ServiceTemplateContainerEnvArgs(name="WORKER_URL", value=worker_task_base_url),
    gcp.cloudrunv2.ServiceTemplateContainerEnvArgs(
        name="TRUSTED_PROXY_CIDRS",
        value="169.254.0.0/16",  # NOSONAR python:S1313 -- explicit link-local Cloud Run proxy boundary, not a routable application endpoint
    ),
    gcp.cloudrunv2.ServiceTemplateContainerEnvArgs(name="DJANGO_DEBUG", value="False"),
    gcp.cloudrunv2.ServiceTemplateContainerEnvArgs(name="RELEASE_VERSION", value=release_version),
    gcp.cloudrunv2.ServiceTemplateContainerEnvArgs(name="GCP_PROJECT_ID", value=project),
    # settings.GCP_PROJECT resolves this variable (not GCP_PROJECT_ID); the
    # Cloud Build deploy path and service manifests already inject it, so a
    # Pulumi-only provisioned environment must not diverge.
    gcp.cloudrunv2.ServiceTemplateContainerEnvArgs(name="GOOGLE_CLOUD_PROJECT", value=project),
    gcp.cloudrunv2.ServiceTemplateContainerEnvArgs(name="GCP_REGION", value=region),
    gcp.cloudrunv2.ServiceTemplateContainerEnvArgs(name="GCP_QUEUE_LOCATION", value=queue_region),
    gcp.cloudrunv2.ServiceTemplateContainerEnvArgs(name="GCP_QUEUE_NAME", value=tasks_queue.name),
    gcp.cloudrunv2.ServiceTemplateContainerEnvArgs(name="GS_BUCKET_NAME", value=media_bucket.name),
    gcp.cloudrunv2.ServiceTemplateContainerEnvArgs(name="BACKUP_BUCKET_NAME", value=backup_bucket.name),
    gcp.cloudrunv2.ServiceTemplateContainerEnvArgs(name="SURREAL_NS", value="korda"),
    gcp.cloudrunv2.ServiceTemplateContainerEnvArgs(name="SURREAL_DB", value="extractor"),
    gcp.cloudrunv2.ServiceTemplateContainerEnvArgs(name="SURREALDB_OFFLINE", value="False"),
    gcp.cloudrunv2.ServiceTemplateContainerEnvArgs(
        name="CLOUD_TASKS_SERVICE_ACCOUNT", value=task_invoker_account.email
    ),
    gcp.cloudrunv2.ServiceTemplateContainerEnvArgs(
        name="EVENTARC_SERVICE_ACCOUNT",
        value=service_account.email,
    ),
    gcp.cloudrunv2.ServiceTemplateContainerEnvArgs(name="CLOUD_TASKS_QUEUE", value=queue_name),
]

# LLM model pins belong only to the services that invoke Gemini. The backup
# job deliberately excludes them: backups never call the LLM, and the train
# advances the job image (not its env) on every deploy — pins baked here
# fossilize at the last Pulumi reconcile (observed live: gemini-2.5 pins
# surviving the fleet's 3.x migration), while an unpinned job inherits the
# correct defaults from the train-advanced image forever.
llm_model_env = [
    gcp.cloudrunv2.ServiceTemplateContainerEnvArgs(name="GEMINI_MODEL_BATCH", value="gemini-3.5-flash-lite"),
    gcp.cloudrunv2.ServiceTemplateContainerEnvArgs(name="GEMINI_MODEL_LITE", value="gemini-3.5-flash-lite"),
    gcp.cloudrunv2.ServiceTemplateContainerEnvArgs(name="GEMINI_MODEL_PRO", value="gemini-3.8-flash"),
]

if extra_allowed_hosts:
    common_env.append(
        gcp.cloudrunv2.ServiceTemplateContainerEnvArgs(name="EXTRA_ALLOWED_HOSTS", value=extra_allowed_hosts)
    )
if extra_csrf_origins:
    common_env.append(
        gcp.cloudrunv2.ServiceTemplateContainerEnvArgs(name="EXTRA_CSRF_ORIGINS", value=extra_csrf_origins)
    )

secret_keys = [
    "DJANGO_SECRET_KEY",
    "SUPABASE_DATABASE_URL",
    "GEMINI_API_KEY",
    "SURREAL_URL",
    "SURREAL_USER",
    "SURREAL_PASS",
    "ADMIN_EMAIL",
    "SUPABASE_URL",
    "SUPABASE_PUBLIC_KEY",
    "CF_TURNSTILE_SITE_KEY",
    "SENTRY_DSN",
]

secret_envs = [
    gcp.cloudrunv2.ServiceTemplateContainerEnvArgs(
        name="DATABASE_URL" if key == "SUPABASE_DATABASE_URL" else key,
        value_source=gcp.cloudrunv2.ServiceTemplateContainerEnvValueSourceArgs(
            secret_key_ref=gcp.cloudrunv2.ServiceTemplateContainerEnvValueSourceSecretKeyRefArgs(
                secret=key,
                version="latest",
            )
        ),
    )
    for key in secret_keys
]

# Scope secret reads to exactly the secrets mounted into the services instead
# of a project-wide secretAccessor grant. Cloud Run validates secret access at
# revision creation, so these bindings must exist before the services apply.
secret_access_members = []
for idx, key in enumerate(secret_keys):
    secret_access_members.append(
        gcp.secretmanager.SecretIamMember(
            f"korda-secret-access-{idx}",
            secret_id=key,
            role="roles/secretmanager.secretAccessor",
            member=service_account.email.apply(lambda email: f"serviceAccount:{email}"),
            opts=pulumi.ResourceOptions(provider=gcp_provider),
        )
    )

# 5. Cloud Run Worker Service (korda-worker, private, scale-to-zero)
worker_component = ScaleToZeroWorker(
    "korda-worker",
    service_name=worker_service_name,
    location=region,
    project=project,
    image=container_image,
    service_account_email=service_account.email,
    envs=common_env
    + llm_model_env
    + secret_envs
    + [
        gcp.cloudrunv2.ServiceTemplateContainerEnvArgs(name="GUNICORN_WORKERS", value="1"),
        # Worker requests are synchronous Cloud Tasks deliveries; document
        # pipelines run up to ~25 minutes, so the request ceiling must cover
        # the 1740s dispatch deadline set in cloud_tasks.py.
        gcp.cloudrunv2.ServiceTemplateContainerEnvArgs(name="GUNICORN_TIMEOUT", value="1800"),
        gcp.cloudrunv2.ServiceTemplateContainerEnvArgs(name="RUN_MIGRATIONS_ON_STARTUP", value="False"),
    ],
    sizing=WorkerSizing(
        cpu="2000m",
        memory="2Gi",
        min_instances=worker_min_instances,
        max_instances=worker_max_instances,
        timeout="1800s",
        # One slot per gunicorn thread (1 worker x 4 threads): requests beyond
        # capacity must queue at the platform layer — where they migrate to
        # freshly scaled instances — instead of piling into one instance behind
        # long-running extractions and burning their dispatch deadlines.
        concurrency=4,
    ),
    is_public=False,
    legacy_name="korda-worker",
    opts=pulumi.ResourceOptions(
        provider=gcp_provider,
        depends_on=[
            *iam_members,
            *secret_access_members,
            media_bucket_object_admin,
            backup_bucket_object_creator,
        ],
    ),
)
worker_service = worker_component.service

# Cloud Tasks signs worker callbacks with this project-scoped OIDC identity.
worker_invoker_binding = gcp.cloudrunv2.ServiceIamMember(
    "korda-worker-cloud-tasks-invoker",
    name=worker_service.name,
    location=region,
    project=project,
    role=RUN_INVOKER_ROLE,
    member=task_invoker_account.email.apply(lambda email: f"serviceAccount:{email}"),
    opts=pulumi.ResourceOptions(provider=gcp_provider),
)

worker_runtime_invoker = gcp.cloudrunv2.ServiceIamMember(
    "korda-worker-runtime-invoker",
    name=worker_service.name,
    location=region,
    project=project,
    role=RUN_INVOKER_ROLE,
    member=service_account.email.apply(lambda email: f"serviceAccount:{email}"),
    opts=pulumi.ResourceOptions(provider=gcp_provider),
)

# 5b. Eventarc Trigger scoped to raw/ uploads -> korda-worker
raw_trigger = EventarcRawTrigger(
    "korda-raw-upload",
    trigger_name="korda-raw-upload-trigger",
    location=region,
    project=project,
    bucket_name=media_bucket.name,
    worker_service_name=worker_service.name,
    service_account_email=service_account.email,
    opts=pulumi.ResourceOptions(
        provider=gcp_provider, depends_on=[*iam_members, worker_runtime_invoker, worker_invoker_binding]
    ),
)

# 6. Cloud Run Web Service (korda-web, public, scale-to-zero)
# APP_URL feeds Supabase auth redirects and the auto-derived CSRF trusted
# origin, so it must always be set: the custom domain when configured,
# otherwise the deterministic project-number run.app URL (same derivation
# as worker_task_base_url above and the Cloud Build WEB_URL fallback).
app_url = f"https://{custom_domain}" if custom_domain else f"https://korda-web-{project_info.number}.{region}.run.app"
web_env = [
    gcp.cloudrunv2.ServiceTemplateContainerEnvArgs(name="GUNICORN_WORKERS", value="2"),
    # Match the worker/Cloud Run 900s request ceiling: SSE RAG streams and large
    # exports legitimately exceed Gunicorn's 120s default worker timeout.
    gcp.cloudrunv2.ServiceTemplateContainerEnvArgs(name="GUNICORN_TIMEOUT", value="900"),
    gcp.cloudrunv2.ServiceTemplateContainerEnvArgs(name="APP_URL", value=app_url),
]

web_component = ScaleToZeroWorker(
    "korda-web",
    service_name="korda-web",
    location=region,
    project=project,
    image=container_image,
    service_account_email=service_account.email,
    envs=common_env + llm_model_env + secret_envs + web_env,
    sizing=WorkerSizing(
        cpu="1000m",
        memory="1Gi",
        min_instances=web_min_instances,
        max_instances=web_max_instances,
        # Same one-slot-per-thread discipline as the worker (2 workers x 4
        # threads): SSE generation streams pin a thread for their full
        # duration, so the default 80 would pile up to nine times real
        # capacity into one instance behind those streams instead of letting
        # the platform layer redistribute to freshly scaled instances.
        concurrency=8,
    ),
    is_public=True,
    legacy_name="korda-web",
    opts=pulumi.ResourceOptions(
        provider=gcp_provider,
        depends_on=[*iam_members, *secret_access_members, media_bucket_object_admin, worker_invoker_binding],
    ),
)
web_service = web_component.service

if custom_domain:
    gcp.cloudrun.DomainMapping(
        "korda-custom-domain-mapping",
        name=custom_domain,
        location=region,
        project=project,
        metadata=gcp.cloudrun.DomainMappingMetadataArgs(namespace=project),
        spec=gcp.cloudrun.DomainMappingSpecArgs(route_name=web_service.name),
        opts=pulumi.ResourceOptions(provider=gcp_provider),
    )

# 7. Cloud Run Job for Scheduled Off-Host SurrealDB Backups
# The job only reads SurrealDB and writes to the backup bucket; mounting
# every service secret would over-provision it. It needs the Django secret
# key (settings fail closed without it), the SurrealDB credentials, and the
# common env (bucket names, GCP_PROJECT_ID, SURREAL_NS/DB).
# SUPABASE_DATABASE_URL is mounted as DATABASE_URL defensively: if Cloud Run
# ever sets K_SERVICE for jobs, settings require DATABASE_URL to be configured.
backup_secret_keys = [
    "DJANGO_SECRET_KEY",
    "SUPABASE_DATABASE_URL",
    "SURREAL_URL",
    "SURREAL_USER",
    "SURREAL_PASS",
]
# Mirror the service remap: settings read DATABASE_URL, not the secret's name.
backup_secret_envs = [
    gcp.cloudrunv2.ServiceTemplateContainerEnvArgs(
        name="DATABASE_URL" if key == "SUPABASE_DATABASE_URL" else key,
        value_source=gcp.cloudrunv2.ServiceTemplateContainerEnvValueSourceArgs(
            secret_key_ref=gcp.cloudrunv2.ServiceTemplateContainerEnvValueSourceSecretKeyRefArgs(
                secret=key,
                version="latest",
            )
        ),
    )
    for key in backup_secret_keys
]

backup_job = gcp.cloudrunv2.Job(
    "korda-backup-job",
    name="korda-backup-job",
    location=region,
    project=project,
    template=gcp.cloudrunv2.JobTemplateArgs(
        template=gcp.cloudrunv2.JobTemplateTemplateArgs(
            service_account=service_account.email,
            max_retries=1,
            # Explicit task timeout: the platform default (~600s) is sized for
            # request-scale work, not a full-database export+gzip+upload. As
            # the corpus grows the job would be SIGKILLed mid-export — the
            # orphan staging object ages out, and both the job retry and the
            # scheduler retries hit the same ceiling, so backups silently
            # stall permanently once the threshold is crossed.
            timeout="3600s",
            containers=[
                gcp.cloudrunv2.JobTemplateTemplateContainerArgs(
                    image=container_image,
                    args=["manage.py", "backup_surreal"],
                    envs=common_env + backup_secret_envs,
                    resources=gcp.cloudrunv2.JobTemplateTemplateContainerResourcesArgs(
                        limits={"cpu": "1000m", "memory": "1Gi"}
                    ),
                )
            ],
        )
    ),
    opts=pulumi.ResourceOptions(
        provider=gcp_provider,
        depends_on=[*iam_members, *secret_access_members, backup_bucket_object_creator],
        # The release train advances the job image to the exact squash digest
        # on every deploy so backup/restore logic stays aligned with schema
        # evolution. Without this ignore, any routine `pulumi up` reconciles
        # the job back to the stack's configured tag-form image: digest→tag
        # drift on a same-version apply, or a silent rollback of backup code
        # when the stack pins an older release — re-creating the exact
        # schema-drift hazard the train step exists to prevent. Unlike the
        # services (whose envs Cloud Build also owns via --set-env-vars), the
        # train updates the image plus the RELEASE_VERSION env that must track
        # it (backup artifacts record it as restore-floor evidence). The ignore
        # is still scoped to the image alone: a stale-config pulumi up resetting
        # the variable is a bounded, operator-visible skew that the next train
        # closes, while image reconciliation would silently downgrade backup
        # code against a schema-evolved database — the irreversible direction.
        ignore_changes=["template.template.containers[0].image"],
    ),
)

backup_job_invoker = gcp.cloudrunv2.JobIamMember(
    "korda-backup-job-invoker",
    name=backup_job.name,
    location=region,
    project=project,
    role=RUN_INVOKER_ROLE,
    member=service_account.email.apply(lambda email: f"serviceAccount:{email}"),
    opts=pulumi.ResourceOptions(provider=gcp_provider),
)

backup_schedule = gcp.cloudscheduler.Job(
    "korda-backup-schedule",
    name="korda-backup-daily",
    description="Daily off-host SurrealDB backup export to GCS",
    schedule="0 3 * * *",
    time_zone="UTC",
    region=region,
    project=project,
    http_target=gcp.cloudscheduler.JobHttpTargetArgs(
        http_method="POST",
        uri=f"https://{region}-run.googleapis.com/apis/run.googleapis.com/v1/namespaces/{project}/jobs/korda-backup-job:run",
        oauth_token=gcp.cloudscheduler.JobHttpTargetOauthTokenArgs(
            service_account_email=service_account.email,
        ),
    ),
    # Bounded retries mirror the worker maintenance schedulers: a transient
    # 403/503 must not silently cost an entire day of backups.
    retry_config=gcp.cloudscheduler.JobRetryConfigArgs(
        retry_count=3,
        min_backoff_duration="30s",
        max_backoff_duration="300s",
        max_doublings=3,
    ),
    # Order after the invoker binding converges or the first fire 403s — the
    # worker maintenance schedulers already carry this ordering edge.
    opts=pulumi.ResourceOptions(provider=gcp_provider, depends_on=[backup_job, backup_job_invoker]),
)

# 8. Cloud Scheduler maintenance dispatches -> private worker task handler.
#    The worker scales to zero, so in-process periodic threads cannot run in
#    production; scheduled OIDC POSTs wake it for bounded maintenance work.
#    The task-invoker identity is already allowlisted by the handler's OIDC
#    check and holds run.invoker on the worker.
#
#    NOTE: these jobs were first created imperatively (gcloud) before this
#    code existed. On the first `pulumi up` after this change, import them
#    once or the create will fail with 409 AlreadyExists:
#      pulumi import gcp:cloudscheduler/job:Job \
#        projects/esbpcs-lab-un/locations/asia-southeast1/jobs/korda-reaper-schedule \
#        <pulumi-resource-name>
#    (same for korda-cleanup-schedule). After import, subsequent ups converge.
worker_maintenance_jobs = {
    "korda-reaper-schedule": (
        "*/15 * * * *",
        "reap_stale_tasks",
        "Recover documents stuck in non-terminal states",
    ),
    "korda-cleanup-schedule": (
        "0 * * * *",
        "cleanup_expired_documents",
        "Purge documents past their retention expiry",
    ),
}
for sched_name, (cron, task_name, description) in worker_maintenance_jobs.items():
    gcp.cloudscheduler.Job(
        sched_name,
        name=sched_name,
        description=description,
        schedule=cron,
        time_zone="UTC",
        region=region,
        project=project,
        http_target=gcp.cloudscheduler.JobHttpTargetArgs(
            http_method="POST",
            uri=f"{worker_task_base_url}/internal/tasks/{task_name}/",
            headers={"Content-Type": "application/json"},
            body=base64.b64encode(b"{}").decode("ascii"),
            oidc_token=gcp.cloudscheduler.JobHttpTargetOidcTokenArgs(
                service_account_email=task_invoker_account.email,
                audience=worker_task_base_url,
            ),
        ),
        # Bounded retries: a transient worker/SurrealDB 503 must not wait a full
        # cron period for the next attempt (the Cloud Tasks queue retry policy
        # does not apply to direct Scheduler dispatches).
        retry_config=gcp.cloudscheduler.JobRetryConfigArgs(
            retry_count=3,
            min_backoff_duration="30s",
            max_backoff_duration="300s",
            max_doublings=3,
        ),
        opts=pulumi.ResourceOptions(provider=gcp_provider, depends_on=[worker_service, worker_invoker_binding]),
    )

# Stack Outputs
pulumi.export("web_url", web_service.uri)
pulumi.export("worker_url", worker_service.uri)
pulumi.export("bucket_name", media_bucket.name)
pulumi.export("backup_bucket_name", backup_bucket.name)
pulumi.export("backup_job_name", backup_job.name)
pulumi.export("backup_schedule_name", backup_schedule.name)
pulumi.export("service_account_email", service_account.email)
pulumi.export("queue_name", tasks_queue.name)
pulumi.export("artifact_registry_name", artifact_repo.name)
if custom_domain:
    pulumi.export("custom_domain", custom_domain)
