# Google Cloud Run Production Deployment Guide

This guide describes how to provision, configure, build, and deploy the **KORDA** application to production on **Google Cloud Run**, utilizing Supabase PostgreSQL for Django relational state, **SurrealDB** for vector storage/RAG caches, **Google Cloud Tasks** for background task queuing, Google Cloud Storage, and Google Secret Manager. SQLite is restricted to explicit offline/test use.

---

## 1. Production Architecture Overview

The production system consists of:

1. **Cloud Run Service (`korda-web`)**: Handles user HTTP traffic and serves dashboard/login pages. Production users and sessions persist in Supabase PostgreSQL; audit logs, spend history, and system settings live in SurrealDB. Document ownership and retrieval use stable Supabase Auth subject UUIDs in SurrealDB. Production sessions missing `supabase_user_id` are invalidated and forced through reauthentication rather than falling back to local Django IDs.
2. **Cloud Run Service (`korda-worker`)**: Private worker instance that processes heavy background OCR, visual diagram processing, and RAG ingestion; only Cloud Tasks OIDC delivery is authorized.
3. **Google Cloud Tasks Queue (`extractor-tasks-v2`)**: Orchestrates background document processing. Tasks are dispatched from `web` to Cloud Tasks, which trigger HTTP POST callbacks targeting the `/internal/tasks/<task_name>/` endpoint on the `worker` service.
4. **Remote SurrealDB (RPC via WebSockets)**: Deployed as a secure, standalone service (configured via `SURREAL_URL` WebSocket RPC). Production configuration must use `wss://`; the application rejects unencrypted transport outside debug/offline environments. It serves as the primary database store for all document metadata (`SourceDocument`), compliance audit logs (`AuditLog`), system settings (`SystemSettings`), vector chunk databases (`chunks`), and semantic search caches (`rag_cache`).
5. **Vertex AI & Gemini Multi-Modal Gateway**: Direct Application Default Credentials (ADC) access (`roles/aiplatform.user`) for stable Vertex v1 Gemini inference across the configured model fleet (`GEMINI_MODEL_*` settings) and Vertex AI Vision.
6. **Cloud Storage (GCS)**: Stores raw, uploaded PDF assets securely in GCP bucket (`GS_BUCKET_NAME`).
7. **Supabase Auth (GoTrue REST API)**: Handles user credentials, login, and registration securely (configured via `SUPABASE_URL`).
8. **GCP Secret Manager (Source of Truth for Credentials)**: Sourced and mounted at container runtime into environment variables (`DJANGO_SECRET_KEY`, `SURREAL_URL`, `SURREAL_USER`, `SURREAL_PASS`, `GEMINI_API_KEY`, `SUPABASE_URL`, `SUPABASE_PUBLIC_KEY`, `SUPABASE_DATABASE_URL`, `CF_TURNSTILE_SITE_KEY`, `SENTRY_DSN`, `ADMIN_EMAIL`).

`SURREAL_EXECUTOR_WORKERS` is a non-secret positive integer configuration value. Set it with Cloud Run runtime configuration to bound synchronous SurrealDB RPC dispatch for the available instance CPU and concurrency.

The release gate also runs `scripts/checks/check_reliability_contracts.py`. Keep it blocking: it verifies durable Cloud Task ownership/cancellation, limits password-recovery credential lifetime to the page closure, protects YAML exports from line-break injection, prevents hidden dashboard tabs from polling continuously, keeps production deletion-spend accounting exclusively in SurrealDB rather than the mirrored Django row, and prevents a dashboard streaming client from treating SSE tokens as HTML.

XLSX ingestion has dedicated archive, worksheet, row, cell, and rendered-output limits. Keep these parser budgets aligned with the worker memory allocation; the generic upload size ceiling is not a parser-memory guarantee.

Before a deployment that changes the `system_settings` contract, run `python scripts/ops/normalize_system_settings.py` against a non-production copy. Review only its boolean status output; use `--apply` only in an approved change after confirming valid CSRF origins will be preserved. The command never displays persisted settings values and fails if its postcondition readback is not normalized. For the retired `openrouter_api_key` field, run the approved purge before applying the Surreal schema and Django migration that remove the field.

Use `bash run_checks.sh` for local delivery verification. Required linters,
type checks, and security scanners must fail closed when missing; skipped tools
do not constitute a successful gate. Do not document or automate alternate
verification entrypoints.
GitHub Actions pin a supported Ubuntu LTS runner label and install a versioned
SurrealDB CLI; SurrealQL validation is blocking, so a missing validator or
invalid schema stops the build. Pulumi requires the computed semantic release
version and matching image tag; missing, mismatched, or floating `latest`
inputs fail closed.

Scanner setup and analyzer boundaries are maintained in
[scanner_setup.md](scanner_setup.md). The deployment-relevant
boundary is that SonarCloud evidence describes the analyzed remote revision, so
Cloud Build must wait for the exact commit's hosted SonarCloud check instead of
treating a local secrets scan or an unpushed worktree as deployment evidence.

---

## 2. Infrastructure as Code (IaC) & Deployment Policy

Infrastructure provisioning and teardown are managed declaratively using **Pulumi Python IaC** (`infra/pulumi/`), replacing imperative manual provisioning scripts.

Key operational policies:

- **Task cancellation rollout**: Apply the additive `cloud_task_name` and `cancel_requested` fields in `schema.surql` and the Django document-task migration before rolling out this application. Preview and apply the Pulumi queue-scoped `roles/cloudtasks.taskDeleter` binding for the runtime account. The dispatcher saves task identity before enqueueing and refuses dispatch if persistence fails. Existing unnamed tasks rely on cooperative cancellation; queued deletion is available for newly named tasks.
- **Delivery acknowledgement**: Unexpected handler errors and failure-recording errors return a retryable response. The Pulumi queue bounds retry attempts; operators must investigate exhausted deliveries. A completed or failed document is a durable outcome, while unfinished duplicate delivery remains retryable. Do not enable unlimited retries.
- **Operational controls**: `WORKER_SERVICE_NAME` and `WEB_SERVICE_NAME` select service identities. Only superusers may change worker scaling; worker lookup failure never redirects the action to the web service. The idle scaling mode still permits requests to start an instance and incur costs.
- **Deployment-controller IAM**: the runtime service account has `roles/run.viewer` only to inspect the configured worker before a superuser scaling action. It must not receive broad project editor or owner roles.
- **Deletion recovery**: A storage deletion error retains the document and returns an explicit failure for retry. Investigate retained documents and storage permissions before retrying; do not report physical erasure until storage deletion succeeds.

- **Zero Committed Secrets & Dynamic Project Resolution**: Cloud Run service manifests and Pulumi configurations resolve project IDs and Secret Manager references dynamically at runtime (`GCP_PROJECT_ID`, `GOOGLE_CLOUD_PROJECT`).
- **Independent Resource Placement**: Cloud Run and the media bucket use the resource region. Cloud Tasks uses its independently configured queue region; preserve the existing queue location when reconciling infrastructure and pass it to both services.
- **Continuous Deployment**: Automated builds trigger via `infra/gcp/cloudbuild.yaml` with Kaniko layer caching, an SPDX SBOM attached to the immutable Artifact Registry image, and SonarCloud Quality Gate verification. Required secrets, including `SUPABASE_DATABASE_URL`, are verified before the image build and infrastructure contracts before deployment; production must not silently use SQLite.
- **Billing hardstop boundary**: the `hardstop-billing` Cloud Function is intentionally outside Pulumi and the Cloud Build pipeline it guards. `infra/hardstop/` holds the audited reference copy and manual runbook; deployment and trigger retry policy are deliberate operator actions documented there.

---

## 3. Declarative Provisioning via Pulumi (Recommended)

Provision or update the entire platform topology across Cloud Run, Cloud Tasks, GCS, and IAM with Pulumi:

```bash
# Navigate to the Pulumi IaC stack
cd infra/pulumi

# Provision the Python environment once per machine. The uv-created venv
# needs `packaging` for dependency discovery, and the CrossGuard policy pack
# executes under the same interpreter resolution as the main program.
uv pip install --python venv/bin/python -r requirements.txt packaging

# Required inputs may come from stack config OR environment variables;
# the ESC environments under infra/pulumi/esc/ are templates pending
# instantiation, so environment variables are the supported path today:
export GCP_PROJECT_ID=<YOUR_GCP_PROJECT_ID>
export RELEASE_VERSION=<computed semver>   # e.g. 1.5.747
export IMAGE_TAG="$RELEASE_VERSION"        # must match release_version

# Alternatively pin them into stack config:
pulumi config set gcp:project <YOUR_GCP_PROJECT_ID>
# Keep existing provider settings and per-resource provider assignments during state reconciliation.
pulumi config set gcp:region "$GCP_PROVIDER_REGION"
pulumi config set korda-infra:resource_region "$GCP_REGION"
pulumi config set korda-infra:queue_region "$GCP_QUEUE_REGION"

# Set both values from the approved release computation before previewing.
pulumi config set korda-infra:release_version "$RELEASE_VERSION"
pulumi config set korda-infra:image_tag "$IMAGE_TAG"

# Preview resource topology (CrossGuard policy pack is mandatory)
pulumi preview --stack prod --policy-pack ./policy

# Deploy infrastructure (policy pack re-validated on apply)
pulumi up --stack prod --yes --policy-pack ./policy
```

Never pass `--refresh=false` (or target the backup job in a way that skips its
refresh) when reconciling: the job carries `ignore_changes` on its container
image so the release train — not Pulumi — owns backup-code advancement, and an
ignored property is rewritten from stack state whenever an unrelated job
property updates. Refresh (the default) syncs that state to the live
train-deployed image first; a stale state would write the older image back
over the train's. Prefer `--target` exclusions that leave the job untouched
entirely for partial reconciliations.

The `policy/` directory contains the CrossGuard compliance pack
(`ephemeral-bucket-zero-soft-delete`, `cloud-run-scale-to-zero`,
`private-worker-no-all-users`). Without `--policy-pack` those invariants
are documentation only — always pass the flag so `pulumi up` fails on
violations such as a nonzero `min_instance_count` or a public worker IAM
grant. `pulumi-policy` is already pinned in `infra/pulumi/requirements.txt`.

Cloud Tasks may run in a different region from Cloud Run. Set `_QUEUE_REGION`
in Cloud Build and `queue_region` in Pulumi to the existing queue's location;
the deployment must pass that value as `GCP_QUEUE_LOCATION` to both services.
When importing or reconciling Artifact Registry, preserve its existing cleanup
policies and repository metadata so an infrastructure update does not silently
change image retention.

---

## 4. Manual Provisioning Reference (Fallback)

Before any Cloud Build deployment, the local and GitHub Actions reliability-contract gate must pass. It protects the production boundary by requiring tenant-scoped document reuse, fail-closed rate-limit behavior, deployment-managed credentials, Supabase CAPTCHA and email-confirmation enforcement, and synchronized Cloud Run memory limits across Pulumi, service manifests, and deploy commands. This gate contains no secret values and does not replace the Cloud Build release-identity verification.

Run these commands using the Google Cloud CLI (`gcloud`) or Cloud Shell if bootstrapping without Pulumi:

### A. Set Environment Variables

```bash
export PROJECT_ID="your-gcp-project-id"
export REGION="asia-southeast1" # Primary region (Singapore)
export ARTIFACT_REGISTRY="cloud-run-source-deploy"
export BUCKET_NAME="${PROJECT_ID}-media-korda"
export SERVICE_ACCOUNT="korda-runtime@${PROJECT_ID}.iam.gserviceaccount.com"
export QUEUE_NAME="extractor-tasks-v2"
# Cloud Tasks uses its own independently configured location, which differs
# from the resource region in this deployment — set it to the actual queue's
# location rather than copying ${REGION}.
export QUEUE_LOCATION="asia-southeast2" # Queue region (Jakarta)
```

### B. Enable GCP Services

```bash
gcloud services enable \
  run.googleapis.com \
  cloudtasks.googleapis.com \
  secretmanager.googleapis.com \
  artifactregistry.googleapis.com \
  cloudbuild.googleapis.com \
  aiplatform.googleapis.com
```

### C. Create Artifact Registry

```bash
gcloud artifacts repositories create ${ARTIFACT_REGISTRY} \
  --repository-format=docker \
  --location=${REGION} \
  --description="Docker repository for KORDA"
```

### D. Create GCS Media Bucket

```bash
gcloud storage buckets create gs://${BUCKET_NAME} \
  --location=${REGION} \
  --uniform-bucket-level-access
```

### E. Create Google Cloud Tasks Queue

Create the Cloud Tasks queue to handle task rates:

```bash
gcloud tasks queues create ${QUEUE_NAME} \
  --location=${QUEUE_LOCATION} \
  --max-concurrent-dispatches=10 \
  --max-dispatches-per-second=50 \
  --max-attempts=5 \
  --min-backoff=1s \
  --max-backoff=300s \
  --max-doublings=4
```

---

## 5. Security & IAM Configuration

To follow security best practices (OWASP/SOC2 compliance), create a dedicated service account for Cloud Run services.

### A. Create Service Account

```bash
gcloud iam service-accounts create korda-runtime \
  --description="Runtime identity for KORDA Cloud Run services" \
  --display-name="KORDA Cloud Run Runtime"
```

### B. Grant Storage, Tasks, and Invoker Roles

```bash
# Grant Cloud Tasks Enqueuer permission (so web container can enqueue tasks)
gcloud projects add-iam-policy-binding ${PROJECT_ID} \
  --member="serviceAccount:${SERVICE_ACCOUNT}" \
  --role="roles/cloudtasks.enqueuer"

# Grant Storage Admin access to the media bucket
gcloud storage buckets add-iam-policy-binding gs://${BUCKET_NAME} \
  --member="serviceAccount:${SERVICE_ACCOUNT}" \
  --role="roles/storage.objectAdmin"

# Grant Cloud Run Invoker permission to service account (so Cloud Tasks can call web hooks securely)
gcloud projects add-iam-policy-binding ${PROJECT_ID} \
  --member="serviceAccount:${SERVICE_ACCOUNT}" \
  --role="roles/run.invoker"
```

> [!NOTE]
> This fallback grants project-level `roles/run.invoker` to keep manual
> bootstrapping simple. The Pulumi-managed deployment instead uses a dedicated
> `korda-tasks-invoker` service account with worker-scoped invocation and
> queue-scoped task deletion; prefer Pulumi for any environment running the
> Cloud Tasks worker.

---

## 6. Secret Manager Configuration

Store sensitive credentials in Secret Manager.

### A. Create Secrets

```bash
# 1. Django Secret Key
gcloud secrets create DJANGO_SECRET_KEY --replication-policy="automatic"
echo -n "YOUR_SECURE_SECRET_KEY" | gcloud secrets versions add DJANGO_SECRET_KEY --data-file=-

# 2. Gemini API Key
gcloud secrets create GEMINI_API_KEY --replication-policy="automatic"
echo -n "YOUR_GEMINI_API_KEY" | gcloud secrets versions add GEMINI_API_KEY --data-file=-

# 3. SurrealDB Credentials
gcloud secrets create SURREAL_URL --replication-policy="automatic"
echo -n "wss://<SURREALDB_HOST>/rpc" | gcloud secrets versions add SURREAL_URL --data-file=-

gcloud secrets create SURREAL_USER --replication-policy="automatic"
echo -n "admin" | gcloud secrets versions add SURREAL_USER --data-file=-

gcloud secrets create SURREAL_PASS --replication-policy="automatic"
echo -n "YOUR_SURREALDB_PASSWORD" | gcloud secrets versions add SURREAL_PASS --data-file=-

# 4. Bootstrap contact
gcloud secrets create ADMIN_EMAIL --replication-policy="automatic"
echo -n "admin@example.com" | gcloud secrets versions add ADMIN_EMAIL --data-file=-


# 5. Supabase Auth Configuration (for user authentication)
gcloud secrets create SUPABASE_URL --replication-policy="automatic"
echo -n "https://<YOUR_PROJECT_ID>.supabase.co" | gcloud secrets versions add SUPABASE_URL --data-file=-

gcloud secrets create SUPABASE_PUBLIC_KEY --replication-policy="automatic"
echo -n "YOUR_SUPABASE_PUBLIC_KEY" | gcloud secrets versions add SUPABASE_PUBLIC_KEY --data-file=-

# Supabase PostgreSQL connection URI, mounted into Cloud Run as DATABASE_URL.
# Use the Supavisor transaction-pooler URI (Dashboard → Connect → Transaction
# pooler, port 6543); it must be a postgres:// or postgresql:// URI with a host,
# database name, and sslmode=require or stronger or startup fails closed.
gcloud secrets create SUPABASE_DATABASE_URL --replication-policy="automatic"
echo -n "postgresql://postgres.<PROJECT_REF>:<DB_PASSWORD>@aws-0-<REGION>.pooler.supabase.com:6543/postgres?sslmode=require" | gcloud secrets versions add SUPABASE_DATABASE_URL --data-file=-

# 6. Cloudflare Turnstile Bot Defense
gcloud secrets create CF_TURNSTILE_SITE_KEY --replication-policy="automatic"
echo -n "YOUR_CF_TURNSTILE_SITE_KEY" | gcloud secrets versions add CF_TURNSTILE_SITE_KEY --data-file=-

Configure the paired Turnstile secret in Supabase Dashboard → Authentication →
Bot and Abuse Protection. Do not mount that secret into Django or call Cloudflare
siteverify before forwarding the token: Turnstile tokens are single-use, and
Supabase GoTrue must be the sole verifier for signup, login, and recovery.

# 7. Sentry Observability DSN (optional)
gcloud secrets create SENTRY_DSN --replication-policy="automatic"
echo -n "YOUR_SENTRY_DSN" | gcloud secrets versions add SENTRY_DSN --data-file=-
```

### B. Grant Secret Access to the Service Account

```bash
for secret in DJANGO_SECRET_KEY GEMINI_API_KEY SURREAL_URL SURREAL_USER SURREAL_PASS ADMIN_EMAIL SUPABASE_URL SUPABASE_PUBLIC_KEY SUPABASE_DATABASE_URL CF_TURNSTILE_SITE_KEY SENTRY_DSN; do
  gcloud secrets add-iam-policy-binding ${secret} \
    --member="serviceAccount:${SERVICE_ACCOUNT}" \
    --role="roles/secretmanager.secretAccessor" 2>/dev/null || true
done
```

### C. Secure Batch Provisioning from Local `.env` (Automated & Zero-Leak)

To provision all secrets directly from a local `.env` file without echoing values in shell history or logs:

```bash
# Safely parse .env and create/update secrets via STDIN pipeline
while IFS='=' read -r key value || [ -n "$key" ]; do
  # Skip comments and empty lines
  [[ "$key" =~ ^[[:space:]]*# ]] && continue
  [[ -z "$key" ]] && continue
  
  # Strip surrounding quotes and whitespace
  key=$(echo "$key" | xargs)
  value=$(echo "$value" | sed -e 's/^["'\''']//' -e 's/["'\''']$//')
  
  # Filter only required production secrets
  case "$key" in
    DJANGO_SECRET_KEY|GEMINI_API_KEY|SURREAL_URL|SURREAL_USER|SURREAL_PASS|ADMIN_EMAIL|SUPABASE_URL|SUPABASE_PUBLIC_KEY|SUPABASE_DATABASE_URL|CF_TURNSTILE_SITE_KEY|SENTRY_DSN)
      echo "🔒 Syncing secret: $key"
      # Create secret if it does not exist
      gcloud secrets describe "$key" --project="${PROJECT_ID}" >/dev/null 2>&1 || \
        gcloud secrets create "$key" --replication-policy="automatic" --project="${PROJECT_ID}"
      
      # Add new secret version securely via standard input
      printf "%s" "$value" | gcloud secrets versions add "$key" --data-file=- --project="${PROJECT_ID}" >/dev/null
      ;;
  esac
done < .env

# Grant runtime IAM access to all synced secrets
for secret in DJANGO_SECRET_KEY GEMINI_API_KEY SURREAL_URL SURREAL_USER SURREAL_PASS ADMIN_EMAIL SUPABASE_URL SUPABASE_PUBLIC_KEY SUPABASE_DATABASE_URL CF_TURNSTILE_SITE_KEY SENTRY_DSN; do
  gcloud secrets add-iam-policy-binding "$secret" \
    --project="${PROJECT_ID}" \
    --member="serviceAccount:${SERVICE_ACCOUNT}" \
    --role="roles/secretmanager.secretAccessor" >/dev/null 2>&1 || true
done
```

> [!IMPORTANT]
> **Production Sentry Release Tracking**: When `SENTRY_DSN` is configured in production (`DEBUG=False`), Cloud Run deployments must receive a non-empty `RELEASE_VERSION` environment variable (e.g. derived via `python scripts/update_docs.py --print-version` during Cloud Build). If `RELEASE_VERSION` is missing or whitespace-only, Django will fail fast with `ImproperlyConfigured` on startup.
>
> **Sentry SDK privacy compatibility**: sentry-python 3.x removed `send_default_pii` and made request/user/AI data collection more permissive by default. The application must feature-detect the installed SDK and use `data_collection` on 3.x so personal data remains disabled unless `SENTRY_SEND_DEFAULT_PII` is explicitly enabled. Do not fix startup `Unknown option 'send_default_pii'` errors by merely deleting the privacy control.
>
> **Optional Sentry deploy markers**: the pipeline's `record-sentry-deploy` step
> records a production deploy on each release so regression timestamps correlate
> with deployments. It is inert until operators create the secret — the step
> skips cleanly when it is missing or disabled, and marker failures never fail
> the deployment. To enable it, create a Sentry internal-integration token with
> release write permission for the organization, then:
>
> ```bash
> gcloud secrets create SENTRY_AUTH_TOKEN --replication-policy="automatic" --project="${PROJECT_ID}"
> printf "%s" "YOUR_SENTRY_INTERNAL_INTEGRATION_TOKEN" | gcloud secrets versions add SENTRY_AUTH_TOKEN --data-file=- --project="${PROJECT_ID}"
> # The Cloud Build service account reads the token at build time (not the runtime
> # SA). PROJECT_NUMBER is not part of the base setup — resolve it explicitly:
> PROJECT_NUMBER="$(gcloud projects describe "${PROJECT_ID}" --format='value(projectNumber)')"
> gcloud secrets add-iam-policy-binding SENTRY_AUTH_TOKEN \
>   --project="${PROJECT_ID}" \
>   --member="serviceAccount:${PROJECT_NUMBER}@cloudbuild.gserviceaccount.com" \
>   --role="roles/secretmanager.secretAccessor"
> ```
>
> The target organization, project, and region host are the `_SENTRY_ORG`,
> `_SENTRY_PROJECT`, and `_SENTRY_BASE_URL` substitutions in `cloudbuild.yaml`;
> region-hosted organizations must use their regional API host.
>
> **Supabase transport**: production `SUPABASE_URL` must use `https://`; startup fails closed for plaintext or malformed origins. Self-hosted HTTP is only a DEBUG/local exception. Cloud Run startup also fails closed if `DJANGO_DEBUG=True`, so DEBUG-only authentication, OIDC, tunnel-origin, and plaintext exceptions cannot be enabled in the managed runtime.

---

## 7. Cloud Build Pipeline Contract

Cloud Build is the reviewed build and deployment pipeline. Use the single submission command in [Deploying to Cloud Run](#9-deploying-to-cloud-run); this section records the pipeline contract rather than duplicating that command.

Cloud Build resolves the current Cloud Run web and worker URLs before deployment,
sets `GOOGLE_CLOUD_PROJECT` for Vertex AI ADC, and passes `WORKER_URL` to both
services. The web process must only enqueue tasks; it must not run production
ingestion locally when the worker routing configuration is missing. Production
CSRF origins must be exact service or custom origins; do not reintroduce the
shared `https://*.run.app` wildcard in service manifests or deploy environment
variables. Additional hostnames and CSRF origins are empty by default; configure
only exact deployment-owned entries through `_EXTRA_ALLOWED_HOSTS`,
`_EXTRA_CSRF_ORIGINS`, or the corresponding Pulumi stack values. Cloudflare
Access team origins must be exact `https://<team>.cloudflareaccess.com` values;
the registerable shared wildcard is rejected by application settings and the
reliability contract. Cloud Run also sets `TRUSTED_PROXY_CIDRS` explicitly for its
link-local ingress path; keep the pipe-separated value intact because comma and
semicolon are Cloud Run batch-environment delimiters. Reviewed internal proxy
topologies may override `_TRUSTED_PROXY_CIDRS` with narrow proxy CIDRs, but
must not re-encode broad RFC1918 trust. Non-Cloud-Run deployments must replace
it with their own narrow proxy CIDRs rather than trusting every RFC1918 client.
When the browser-facing origin differs from the derived Cloud
Run or custom-domain URL, add the optional `_APP_URL` substitution to the single
deployment command and use the public origin allow-listed in Supabase Auth so
confirmation and recovery links return to the login page.

Push-triggered Cloud Build checkouts are shallow by default. The reviewed build
configuration unshallows Git history before computing the commit-count patch so
its image tag and `RELEASE_VERSION` match the SonarCloud analysis version. Manual
source uploads must pass `_RELEASE_VERSION` and `_DEPLOY_COMMIT_SHA` explicitly
as shown in [Deploying to Cloud Run](#9-deploying-to-cloud-run). The latter must
identify a commit with a successful quality gate.

Cloud Build may construct and publish the immutable image while GitHub Actions
analyzes the same commit, but the web and worker deployment steps wait for that
exact SHA's successful SonarCloud quality gate check. Failed, cancelled, missing, or
timed-out checks stop deployment. The Actions log and summary both contain the
condition table, and failing metrics are emitted as annotations for automated triage.
After the web and worker deployments complete, the pipeline also advances the
`korda-backup-job` Cloud Run job to the same resolved release image. Pulumi owns
the job's schedule-facing spec (args, environment, secrets) but is reconciled
manually, so without this step the backup/restore logic would silently age while
the services ride every release — schema evolution in backup-relevant code must
reach the job exactly when it reaches the application. The release-identity
verification covers all three fleet members and fails the deployment when the
job's image diverges from the resolved digest.
After the runtime release-identity verification proves the exact image and commit
are serving, the pipeline records a Sentry deploy marker for the release. That
step is observability-only: it skips unless an enabled `SENTRY_AUTH_TOKEN` secret
exists, and it never fails an otherwise successful deployment.

Before worker deployment, Cloud Build also verifies the Pulumi-managed media bucket,
the dedicated runtime service account, and that account's object-storage IAM binding.
This blocks deployment when the storage name or runtime identity has drifted from the
declarative infrastructure contract.

Supabase CAPTCHA-protected password, signup, and recovery calls forward the
Turnstile response inside GoTrue `gotrue_meta_security`. Admin authority comes
from the configured `ADMIN_EMAIL`, never from Supabase app metadata;
the application never promotes the first authenticated user automatically.

Cloud Run deploys the worker in bounded on-demand mode by default. Cloud Tasks
wakes it for queued ingestion and it scales back to zero when idle; in-process
periodic maintenance threads stay disabled. Instead, Pulumi-managed Cloud
Scheduler jobs (`korda-reaper-schedule`, `korda-cleanup-schedule`) dispatch OIDC
POSTs to the worker's `/internal/tasks/` endpoints, so stale-task recovery and
retention cleanup run against the scale-to-zero worker without an always-on
instance. Web instances never start maintenance threads. Paid document deletion
stops if spend-ledger persistence fails.

---

### Deploy-freshness guard (merge-train ordering)

Rapid merge trains can overlap Cloud Build executions, and Cloud Run deploys
are last-writer-wins: without protection, an older commit's build finishing
after a newer commit's build would silently regress production while every
individual build reports green. The `assert-deploy-freshness` step runs after
the quality gate and before the first production mutation: it inspects builds
of the same trigger (plus trigger-less manual `gcloud builds submit` runs, which
deploy the same services) and aborts when a newer build carrying a different
commit exists, so only the newest commit's build may deploy. Same-commit rebuilds
never block each other. The guard fails closed when build metadata is
unreadable, matching the pipeline's supply-chain posture. The scheduled
deploy-watchdog workflow remains the detection layer for staleness that
escapes the pipeline (e.g. rollbacks); this guard is the prevention layer.

**Intentional rollback escape hatch:** manual or rollback trigger runs that
deliberately deploy an older commit set the `_ALLOW_STALE_DEPLOY`
substitution to `"true"`; the step then logs the operator bypass and
proceeds. Merge-train builds must never set it.

## 7A. Troubleshooting: Deployment Pipeline Blocked at `validate-prerequisites`

**Symptom**: every merge to `main` is green on all PR checks, yet the
`AetherOmni-main` Cloud Build check-run concludes `failure` on every commit
and production stops advancing (no new `korda@<version>` release appears in
Sentry). Merges continue normally because nothing in the PR path exercises the
deployment pipeline.

**Cause**: `validate-prerequisites` verifies live IAM/storage contracts against
the Pulumi-managed infrastructure before any deployment mutation. When a pull
request adds a new infrastructure requirement (for example the runtime service
account's self-scoped `roles/iam.serviceAccountTokenCreator`, which backs
IAM-signed provenance URLs) the Pulumi program declares it, but Cloud Build
never applies Pulumi — a reviewed `pulumi up` must reconcile live
infrastructure first. Until then every build fails closed at the prerequisite
step, which is the intended behavior.

**Diagnosis** (metadata only, no secret values):

```bash
# Confirm the failure pattern across several recent main commits (the API
# reads the live ref, so a stale local origin/main cannot mislead you):
for sha in $(gh api "repos/<owner>/<repo>/commits?sha=main&per_page=5" \
    --jq '.[].sha' | head -5); do
  echo "$sha: $(gh api "repos/<owner>/<repo>/commits/${sha}/check-runs" \
    --jq '[.check_runs[] | select(.name | startswith("AetherOmni-main"))] | .[0].conclusion // "no-build"')"
done

# Identify the missing binding from the build log, then confirm against live IAM
gcloud iam service-accounts get-iam-policy \
  korda-runtime@<PROJECT>.iam.gserviceaccount.com --project=<PROJECT>
```

**Remediation** — grant the missing binding, then re-run the latest failed
build or push the next merge (the pipeline is self-resuming):

```bash
# Targeted console/gcloud path for the TokenCreator self-binding:
gcloud iam service-accounts add-iam-policy-binding \
  korda-runtime@<PROJECT>.iam.gserviceaccount.com \
  --member="serviceAccount:korda-runtime@<PROJECT>.iam.gserviceaccount.com" \
  --role="roles/iam.serviceAccountTokenCreator" --project=<PROJECT>
```

The preferred path is the reviewed Pulumi reconcile, which converges every
binding rather than one. Complete the setup in section 3 first — the program
requires its release and image configuration — and run both commands from
`infra/pulumi`, where the project and the `policy/` pack resolve:

```bash
cd infra/pulumi
pulumi preview --stack prod --policy-pack ./policy   # review first
pulumi up --stack prod --yes --policy-pack ./policy
```

**Process rule**: any pull request that changes `infra/pulumi/` resource or IAM
shape must note in its description whether a `pulumi up` reconcile is required
before the next deployment can pass; merges that add prerequisites without a
completed reconcile are expected to stall deployments by design.

**Detection**: the scheduled `Deployment Watchdog` workflow
(`scripts/checks/check_deployment_freshness.py`) scans recent `main` commits
every few hours and fails loudly when any commit stays undeployed beyond the
grace window — even while fresh merges keep landing, so a dead trigger cannot
hide inside per-sample grace periods. Note the boundary: the watchdog only
turns the Actions run red; it sends no notification itself. Operators must
either watch the Actions tab or enable GitHub's workflow-failure email/web
notifications (Settings → Notifications → Actions) for the alert to actually
reach someone.

---

## 8. SurrealDB Setup and HNSW Vector Indexes

### Automated Schema Bootstrap

The shell-free Python container entrypoint runs migrations, starts `init_surreal.py` as a bounded bootstrap process, and then `exec`s Gunicorn. The bootstrap waits for SurrealDB to become healthy, ensures the namespace and database are pre-defined, and imports the full schema without making the application command depend on a shell interpreter.

### Manual Schema Initialization

If you need to manually initialize or verify the SurrealDB schema, use the canonical [`schema.surql`](../schema.surql) at the repository root (SurrealDB v3.x compatible).

> **SurrealQL Validation**: Before importing, validate the schema file locally using the official `surreal` CLI:
>
> ```bash
> # Install surreal CLI (Linux/macOS)
> curl -sSf https://install.surrealdb.com | sh
> # Validate schema syntax
> surreal validate schema.surql
> ```
>
> The `surreal validate` command enforces SurrealQL syntax correctness and runs automatically in `run_checks.sh`. Use the tool and interpreter versions declared by repository configuration with `requirements-dev.txt`; the gate rejects incompatible versions, keeping local checks aligned with Cloud Run and GitHub Actions.

GitHub Action dependencies are pinned to reviewed commit SHAs, preventing a mutable action tag from changing the deployment or quality-gate workflow unexpectedly.

`.github/workflows/auto-merge.yml` is an intentionally read-only mergeability
guard despite its compatibility filename: it inspects each open pull request's
mergeable state, merge-state status, review decision, and existing auto-merge
request, and reports them in the job summary without modifying repository
state. It must not be described as performing branch synchronization,
auto-merge, conversation resolution, or cleanup. Strict required checks
demand a current head, so a `BEHIND` pull request requires an explicit reviewed
branch update (`gh pr update-branch`) before native squash auto-merge can
complete; required conversation resolution means green checks alone do not
merge while unresolved scanner or review threads remain.

The container entrypoint applies `schema.surql` automatically through
`scripts/ops/init_surreal.py`, which also defines the `korda` namespace and
`extractor` database idempotently. Do not apply the file with
`surreal import`: SurrealDB v3 requires a leading `OPTION IMPORT;`
directive for the `/import` endpoint, and `schema.surql` omits it on
purpose — import semantics skip the field `DEFAULT` clauses and
`DEFINE EVENT` side effects the schema relies on. For a manual bootstrap,
ensure that namespace and database exist, then POST the file to the `/sql`
endpoint exactly as `init_surreal.py` does, deriving the REST origin from
`SURREAL_URL` (`wss://` maps to `https://`; the local docker-compose
stack already serves plain HTTP on `127.0.0.1:8001`, so that origin can
be used directly). Set `SURREAL_URL`, `SURREAL_PASS`, and optionally
`SURREAL_USER` (which defaults to the Compose `root` account) in the
shell first, then run:

```bash
SURREAL_REST="$(printf '%s' "${SURREAL_URL:?Set SURREAL_URL to the wss:// or http:// origin}" \
  | sed -e 's|/*$||' -e 's|/rpc$||' -e 's|/*$||' -e 's|^wss://|https://|')"
curl -fsS -X POST "${SURREAL_REST}/sql" \
  -H "surreal-ns: ${SURREAL_NS:-korda}" \
  -H "surreal-db: ${SURREAL_DB:-extractor}" \
  -H "Accept: application/json" \
  -H "Content-Type: text/plain" \
  -u "${SURREAL_USER:-root}:${SURREAL_PASS:?Set SURREAL_PASS}" \
  --data-binary @schema.surql
```

`/sql` returns HTTP 200 with a per-statement JSON array; scan the response
for `"status":"ERR"` entries before treating the bootstrap as complete.

Do not copy schema statements from this guide: an embedded snapshot previously
drifted behind `schema.surql` and omitted the spend-ledger, provenance, and
quiz tables, so following it produced an incomplete database.

For manual SurrealDB work, [`db/queries.surql`](../db/queries.surql) is the
canonical reference query suite (hybrid retrieval, tombstone-aware reads,
FSRS scheduling, Markdown export projections) and
[`db/seed.surql`](../db/seed.surql) is the dev-only seed companion applied
through the same `/sql` endpoint. Neither file is referenced by application
code; both are operator-run artifacts.

### Backup and Restore Operations

Scheduled backups export the namespace as gzip-compressed SurrealQL into the
write-only `backups/` prefix of the backup bucket. The export streams to a
`staging/` object first and is server-side promoted only after completing, so
the final prefix never holds a truncated snapshot. Every backup object carries
`uncompressed_bytes` and `uncompressed_sha256` metadata recorded at export
time. Operators never need to inspect or mutate these objects directly —
list them with:

```bash
gcloud storage ls "gs://${PROJECT_ID}-backup-korda/backups/korda/extractor/" --project="${PROJECT_ID}"
```

**Quiesce the application before any production restore.** Export INSERT
statements carry explicit record ids and abort on collision; a live request
(or a scheduler-fired maintenance task) can recreate rows such as
`system_settings:1` in a freshly wiped database mid-import, stranding the
recovery in a partial state whose only recovery is another `--wipe` that
destroys the already-imported prefix. Before step 2 (and before any
`--wipe`), stop traffic and background work for the duration of the import:

```bash
gcloud run services update korda-web --max-instances=0 \
  --region="${GCP_REGION}" --project="${PROJECT_ID}"
gcloud run services update korda-worker --max-instances=0 \
  --region="${GCP_REGION}" --project="${PROJECT_ID}"
```

Cloud Tasks deliveries and scheduler jobs fired during the window fail
against the scaled-down services and retry with backoff after restoration —
they are not lost. After the import verifies cleanly, restore concurrency:

```bash
gcloud run services update korda-web --max-instances=10 \
  --region="${GCP_REGION}" --project="${PROJECT_ID}"
gcloud run services update korda-worker --max-instances=10 \
  --region="${GCP_REGION}" --project="${PROJECT_ID}"
```

(Use the configured production max-instances values if they differ from the
defaults above — check `gcloud run services describe` before scaling down so
the restoration values are recorded rather than guessed.)

Restore with the reviewed management command. It downloads the object twice:
the first pass only recomputes the uncompressed SHA-256 and compares it
against the export-time metadata — a corrupt or truncated backup dies before
any byte reaches the database. The second pass streams the verified payload
into `/import`. Nothing spools through memory-backed `/tmp`:

```bash
# 1. Inspect first — verifies integrity without touching the database:
python manage.py restore_surreal \
  --backup "backups/korda/extractor/<STAMP>.surql.gz" --dry-run

# 2. Restore only after the dry run verifies cleanly:
python manage.py restore_surreal \
  --backup "backups/korda/extractor/<STAMP>.surql.gz" --confirm-restore

# 3. Retry after a failed/partial restore, or restore over a non-empty
#    database: exports INSERT rows by explicit record id, so already-imported
#    rows collide and abort the import mid-stream (statements before the
#    failure are committed — there is no import transaction). The target must
#    be replaced, which requires the type-the-name interlock:
python manage.py restore_surreal \
  --backup "backups/korda/extractor/<STAMP>.surql.gz" --confirm-restore \
  --wipe --wipe-confirm extractor
```

Without `--wipe` the command preflights the target and fails fast when it
already holds tables, rather than burning both download passes toward an
inevitable mid-import collision. `--timeout <seconds>` raises the 300-second
default import budget for large backups; a transport abort leaves the same
partial state and the same `--wipe` retry requirement.

The command refuses objects without integrity metadata, refuses empty
snapshots, and requires the explicit confirmation flag because importing
overwrites and merges live state.

**Backup scope is database rows only — physical document blobs are not
backed up.** Uploaded files live in the media bucket, which is deliberately
ephemeral (no versioning, no soft delete) because the corpus is treated as
re-derivable user content. A restore after media-bucket loss — or into a
fresh project during region/project disaster recovery — yields a fully
populated `documents` table whose `file` pointers reference objects that no
longer exist: the rows render in the dashboard but their content cannot be
served, Eventarc will not refire for the missing objects, and re-uploading
the same bytes collides with the resurrected rows' `file_hash`/`dedupe_key`
uniqueness. The honest recovery paths are: (a) operators hold the original
corpus outside the platform — purge the dangling rows and re-ingest; or
(b) treat database restores as what they are — recovery from database
corruption/loss with the media bucket intact — and plan media durability
separately if the corpus ever becomes irreplaceable (bucket versioning or a
mirrored copy is a deliberate cost decision, not an oversight to patch
silently). Verify which scenario you are in before celebrating a
"successful" restore.

**Restore execution path — read carefully, this is not yet a managed flow.**
The runtime service account is deliberately write-only on the backup bucket
(`roles/storage.objectCreator` plus a staging-prefix-conditioned role), so a
restore CANNOT run under the production workload identity — not in the job,
not in an exec'd container. The container entrypoint allowlists
`manage.py backup_surreal` only, so `gcloud run jobs execute` cannot drive a
restore either. The operator path today: run the restore from a local checkout
**of the same or newer release as the backup-producing image** (newer backups
carry schema-evolved wildcard definitions a stale restore cannot sanitize —
the backup records its `uncompressed_sha256` but not yet its producing
release; check the backup object's creation time against the release train),
using credentials with `roles/storage.objectViewer` on the backup bucket (a
break-glass grant or a principal that already has it), plus
`BACKUP_BUCKET_NAME` and the standard SurrealDB connection variables. A
managed restore job identity is tracked as a follow-up; until it lands,
recovery drills must exercise exactly this operator path so the improvised
version is never the first attempt.

The import stream is adapted at the restore boundary: SurrealDB exports
serialize auto-materialized array-element wildcard field definitions, which
the importer rejects when the parent type is a scalar/array union (the
`correct_answer` field). The restore strips only wildcard definitions whose
type exactly matches the parent array element type — provably lossless,
because the engine re-materializes the identical definition from the parent.
Without this adaptation the engine's own export cannot round-trip through its
own importer.

For drills against a local ephemeral engine (`surreal start memory`), plaintext
`http://` loopback URLs are accepted — the encrypted-transport requirement
applies only to off-host endpoints. A drill is therefore:

```bash
surreal start --user root --pass root memory &
SURREAL_URL="http://127.0.0.1:8000" SURREAL_USER=root SURREAL_PASS=root \
python manage.py restore_surreal \
  --backup "backups/korda/extractor/<STAMP>.surql.gz" --confirm-restore
```

> [!IMPORTANT]
> A backup that has never been restored is not a backup. After the first
> production backup lands, perform one dry-run verification and one restore
> drill into a scratch namespace so the recovery path is proven before it is
> needed. This drill was performed against the first production backup; the
> wildcard-adaptation behavior above is what it surfaced.

---

## 9. Deploying to Cloud Run

We deploy both the `web` service and the `worker` service. Deployments are managed declaratively using Knative service specifications in `service.yaml` and `service-worker.yaml` (which reference Secret Manager for credentials).

Render fallback manifests with the computed `RELEASE_VERSION` and explicit
`GCP_QUEUE_LOCATION`. They use the active queue and the Supabase database secret.
Preserve each service's memory floor. Cloud Build binds source to the approved
commit and deploys both services using the same resolved digest as the SBOM;
it verifies both deployed images before checking the public release identity.
Manual builds must supply `COMMIT_SHA` and submit the repository at that exact
Git revision, so source identity remains verifiable without local Git metadata.

### Deploy Services Declaratively (Recommended)

Cloud Build computes the release version before it builds or deploys. The production
container, GitHub verification workflow, local checks, and SonarCloud analysis use
the Python runtime declared by project configuration (`pyproject.toml`). It passes that
same value to Cloud Run and SonarCloud, so a production issue can be traced to one
release. The Kaniko build step uses an official, digest-pinned debug image because
it needs BusyBox to source computed release metadata; the standard executor image
does not include a shell. Its layer cache is stored in Artifact Registry and
network-sensitive operations use bounded retries:

After deploying the worker and web service, Cloud Build calls the web service’s public
`/release/` endpoint and fails unless its release version and commit SHA match the
computed build identity. This runtime response—not static README text—is the source
of truth for a deployed release.
 `/livez` is a separate public liveness endpoint that intentionally avoids the settings/database backend, so a data-plane outage cannot take down the liveness signal for external monitors. It must not be named `/healthz`: Google's serving edge intercepts exactly `/healthz` before requests reach the container (probe-verified), so any endpoint on that path is silently unreachable in production. Cloud Run's own instance health is TCP-probed independently of this endpoint.

```bash
# Run the pipeline to build and deploy web + worker services
RELEASE_VERSION=$(python scripts/update_docs.py --print-version)
DEPLOY_COMMIT_SHA=$(git rev-parse HEAD)
gcloud builds submit https://github.com/lucivskvn/AetherOmni.git \
  --git-source-revision="${DEPLOY_COMMIT_SHA}" --config infra/gcp/cloudbuild.yaml \
  --substitutions="COMMIT_SHA=${DEPLOY_COMMIT_SHA},_RELEASE_VERSION=${RELEASE_VERSION},_DEPLOY_COMMIT_SHA=${DEPLOY_COMMIT_SHA}"
```

### Emergency recovery

Do not deploy individual services with ad-hoc `gcloud run deploy` commands.
They drift secret bindings, service configuration, and release metadata. Recover
through the reviewed Cloud Build configuration; Pulumi will become the supported
provisioning and reconciliation path after infrastructure import and preview.

---

## 10. Continuous Updates & Redeployment

Whenever you update your code, run the local verification suite first. Its differential pre-commit gate runs Bandit, Semgrep, AST-Grep, and ShellCheck on relevant changed files and rejects newly added unreasoned suppressions. Pipeline failures propagate through output capture, so a failed test cannot be reported as successful. Scanner configuration and analyzer boundaries are owned by [scanner_setup.md](scanner_setup.md). GitHub-managed CodeQL and the SonarCloud GitHub integration publish their own code-scanning results; CI blocks on repository-native shift-left checks, filtered Semgrep SARIF publication, zizmor, dependency review, and the test suite with coverage without resubmitting a duplicate SonarCloud scan. OpenSSF Scorecard reports supply-chain posture on the default branch without blocking delivery. Cloud Build automatically builds the immutable container, but updates both Cloud Run services only after the exact commit's required `SonarCloud Code Analysis` quality-gate check succeeds; the completion-only `SonarCloud` scan check does not release deployment:

CI installs application checks from the committed `uv.lock` and keeps dependency-divergent Python security scanners such as Semgrep in an isolated environment. Workflow-security scanners check out the repository before auditing it so an empty runner workspace cannot produce a false failure. Cloud Build resolves the pushed image digest once and uses that same immutable reference for both Syft SBOM generation and Artifact Registry attachment. The SBOM step uses Syft's pinned BusyBox-enabled non-root image and `/busybox/sh` because the default image is shell-less; it writes only to a dedicated writable SBOM directory rather than changing permissions on the full workspace. AST-Grep is invoked through its pinned official npm CLI because the similarly named Python package does not expose a command-line executable. This preserves reproducible application tests and keeps all required scanner results blocking.

Use the same reviewed Cloud Build submission shown in [Deploying to Cloud Run](#9-deploying-to-cloud-run); do not maintain a second copy of the deployment command here.

---

## 11. MCP Triage & Diagnostic Observability

AI agents and platform operators leverage Model Context Protocol (MCP) servers for live, zero-overhead diagnostic triage across the deployment lifecycle:

- **Sequential Thinking MCP (`sequential-thinking`)**: Deconstruct complex multi-stage deployment anomalies, trace inter-service race conditions between Cloud Tasks and SurrealDB transactions, and formulate deterministic root-cause hypotheses.
- **Google Cloud Logging MCP (`google-cloud-logging`)**: Triage Cloud Run service logs (`get_service_log`, `list_log_entries`) to pinpoint unhandled container exceptions or startup timeouts without navigating the GCP web console.
- **Google Cloud Monitoring MCP (`google-cloud-monitoring`)**: Query live Cloud Run latency percentiles, worker CPU/memory usage, and Cloud Tasks queue depths (`list_timeseries`, `list_alerts`).
- **SonarQube / SonarCloud MCP (`sonarqube`)**: Query real-time quality gate status, rule violations, and security hotspots (`get_project_quality_gate_status`, `search_sonar_issues_in_projects`).
- **Chrome DevTools MCP (`chrome-devtools-mcp`)**: Audit production frontend performance, Core Web Vitals, accessibility compliance (`a11y-debugging`), and browser runtime console errors.
- **Google Developer Knowledge MCP (`google-developer-knowledge`)**: Verify up-to-date Cloud Run and Vertex AI configuration blueprints.

---

## 12. Intra-Region & Inter-Service Network Cost Optimization

To control regional placement and assess transfer costs:

1. **Explicit Resource and Queue Regions**:
   - Keep Cloud Run and the media bucket in their configured resource region. Preserve the queue's independently configured region and pass it consistently to dispatch, IAM, and deployment configuration.
   - Review current transfer pricing for the configured resource and queue regions; an independently placed queue does not imply that every data path is free.

2. **Vertex AI Multimodal Regional Gateway Routing (Latency-Ranked)**:
   - Generation paths evaluate the configured primary region (`GCP_REGION`, defaulting to the Singapore APAC hub) first. Anchor extraction is the exception: it attempts the half-price flex tier on the `global` endpoint *before* the regional cascade (`extractor/llm/llm_stages_anchors.py`), because the flex tier exists only on `global` — operators reading processing-location evidence should expect that ordering for anchor stages.
   - Cross-regional fallbacks cascade through the ordered `VERTEX_REGION_FALLBACK_CHAIN` setting (env-overridable; see `core/settings.py` for the live order), whose legs are ranked by network latency, data-privacy residency, and carbon footprint — APAC, EU GDPR hubs, and the low-carbon Canadian region — and whose default terminates at the `global` endpoint backstop so extraction survives regional model-generation unavailability. An override **replaces** the list wholesale: `global` is only the default's final entry, so an override that omits it exhausts the chain without that backstop — include `global` explicitly when the backstop is required.

3. **Signed URLs & Streaming Content Delivery**:
   - Large raw PDF documents and curated ZIP export bundles stream directly from GCS via short-lived signed URLs rather than being proxied through the Web service container memory, avoiding double egress billing.
   - Eventarc digitalization signs the exact finalized object generation so delayed or out-of-order deliveries cannot accidentally extract a later overwrite. Pulumi grants `roles/iam.serviceAccountTokenCreator` only on the runtime service account itself; no private service-account key is stored in the image or Secret Manager.

4. **Zero Scale-to-Idle Worker Strategy**:
   - `korda-worker` scales to `0` minimum instances when idle (`min_instance_count: 0`). Cloud Tasks wakes the worker on-demand via OIDC authenticated HTTP invocation, preventing continuous compute fees.

### Cloud Tasks deployment authentication

Use the deterministic Cloud Run worker service URL derived from the project
number and resource region as `WORKER_URL` on both services, including the
worker itself. OIDC audiences must be the service root URL, without handler
paths. Dispatch fails closed without the configured signing identity.
Pulumi provisions a dedicated task invoker with worker-scoped invocation;
only the runtime account and Cloud Tasks service agent receive account-scoped
`roles/iam.serviceAccountUser` on that identity. Cloud Build verifies these
metadata-only IAM prerequisites before deployment and requires enabled latest
versions of deployment secrets without accessing their values.
Keep text checkouts in LF format for consistent Windows, WSL, and CI behavior.
