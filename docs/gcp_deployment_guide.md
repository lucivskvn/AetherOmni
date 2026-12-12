# Google Cloud Run Production Deployment Guide

This guide describes how to provision, configure, build, and deploy the **KORDA** application to production on **Google Cloud Run**, utilizing Supabase PostgreSQL for Django relational state, **SurrealDB** for vector storage/RAG caches, **Google Cloud Tasks** for background task queuing, Google Cloud Storage, and Google Secret Manager. SQLite is restricted to explicit offline/test use.

---

## 1. Production Architecture Overview

The production system consists of:

1. **Cloud Run Service (`korda-web`)**: Handles user HTTP traffic and serves dashboard/login pages. Production users, sessions, audit logs, spend history, and settings persist in Supabase PostgreSQL; document ownership and retrieval use stable Supabase Auth subject UUIDs in SurrealDB. Production sessions missing `supabase_user_id` are invalidated and forced through reauthentication rather than falling back to local Django IDs.
2. **Cloud Run Service (`korda-worker`)**: Private worker instance that processes heavy background OCR, visual diagram processing, and RAG ingestion; only Cloud Tasks OIDC delivery is authorized.
3. **Google Cloud Tasks Queue (`extractor-tasks-v2`)**: Orchestrates background document processing. Tasks are dispatched from `web` to Cloud Tasks, which trigger HTTP POST callbacks targeting the `/internal/tasks/<task_name>/` endpoint on the `worker` service.
4. **Remote SurrealDB (RPC via WebSockets)**: Deployed as a secure, standalone service (configured via `SURREAL_URL` WebSocket RPC). Production configuration must use `wss://`; the application rejects unencrypted transport outside debug/offline environments. It serves as the primary database store for all document metadata (`SourceDocument`), compliance audit logs (`AuditLog`), system settings (`SystemSettings`), vector chunk databases (`chunks`), and semantic search caches (`rag_cache`).
5. **Vertex AI & Gemini Multi-Modal Gateway**: Direct Application Default Credentials (ADC) access (`roles/aiplatform.user`) for stable Vertex v1 Gemini 2.5 Flash / Flash-Lite and Vertex AI Vision.
6. **Cloud Storage (GCS)**: Stores raw, uploaded PDF assets securely in GCP bucket (`GS_BUCKET_NAME`).
7. **Supabase Auth (GoTrue REST API)**: Handles user credentials, login, and registration securely (configured via `SUPABASE_URL`).
8. **GCP Secret Manager (Source of Truth for Credentials)**: Sourced and mounted at container runtime into environment variables (`DJANGO_SECRET_KEY`, `SURREAL_URL`, `SURREAL_USER`, `SURREAL_PASS`, `GEMINI_API_KEY`, `SUPABASE_URL`, `SUPABASE_PUBLIC_KEY`, `SUPABASE_SERVICE_ROLE_KEY`, `SUPABASE_DATABASE_URL`, `CF_TURNSTILE_SITE_KEY`, `SENTRY_DSN`, `ADMIN_EMAIL`).

`SURREAL_EXECUTOR_WORKERS` is a non-secret positive integer configuration value. Set it with Cloud Run runtime configuration to bound synchronous SurrealDB RPC dispatch for the available instance CPU and concurrency.

The release gate also runs `scripts/check_reliability_contracts.py`. Keep it blocking: it verifies durable Cloud Task ownership/cancellation, limits password-recovery credential lifetime to the page closure, protects YAML exports from line-break injection, prevents hidden dashboard tabs from polling continuously, keeps production deletion-spend accounting exclusively in SurrealDB rather than the mirrored Django row, and prevents a dashboard streaming client from treating SSE tokens as HTML.

XLSX ingestion has dedicated archive, worksheet, row, cell, and rendered-output limits. Keep these parser budgets aligned with the worker memory allocation; the generic upload size ceiling is not a parser-memory guarantee.

Before a deployment that changes the `system_settings` contract, run `python scripts/normalize_system_settings.py` against a non-production copy. Review only its boolean status output; use `--apply` only in an approved change after confirming valid CSRF origins will be preserved. The command never displays persisted settings values and fails if its postcondition readback is not normalized. For the retired `openrouter_api_key` field, run the approved purge before applying the Surreal schema and Django migration that remove the field.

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

---

## 3. Declarative Provisioning via Pulumi (Recommended)

Provision or update the entire platform topology across Cloud Run, Cloud Tasks, GCS, and IAM with Pulumi:

```bash
# Navigate to the Pulumi IaC stack
cd infra/pulumi

# Set your target project ID (if not already set in environment)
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
  --location=${REGION} \
  --max-concurrent-tasks=10 \
  --max-attempts=5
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

gcloud secrets create SUPABASE_SERVICE_ROLE_KEY --replication-policy="automatic"
echo -n "YOUR_SUPABASE_SERVICE_ROLE_KEY" | gcloud secrets versions add SUPABASE_SERVICE_ROLE_KEY --data-file=-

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
for secret in DJANGO_SECRET_KEY GEMINI_API_KEY SURREAL_URL SURREAL_USER SURREAL_PASS ADMIN_EMAIL SUPABASE_URL SUPABASE_PUBLIC_KEY SUPABASE_SERVICE_ROLE_KEY SUPABASE_DATABASE_URL CF_TURNSTILE_SITE_KEY SENTRY_DSN; do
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
    DJANGO_SECRET_KEY|GEMINI_API_KEY|SURREAL_URL|SURREAL_USER|SURREAL_PASS|ADMIN_EMAIL|SUPABASE_URL|SUPABASE_PUBLIC_KEY|SUPABASE_SERVICE_ROLE_KEY|SUPABASE_DATABASE_URL|CF_TURNSTILE_SITE_KEY|SENTRY_DSN)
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
for secret in DJANGO_SECRET_KEY GEMINI_API_KEY SURREAL_URL SURREAL_USER SURREAL_PASS ADMIN_EMAIL SUPABASE_URL SUPABASE_PUBLIC_KEY SUPABASE_SERVICE_ROLE_KEY SUPABASE_DATABASE_URL CF_TURNSTILE_SITE_KEY SENTRY_DSN; do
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

## 8. SurrealDB Setup and HNSW Vector Indexes

### Automated Schema Bootstrap

The shell-free Python container entrypoint runs migrations, starts `init_surreal.py` as a bounded bootstrap process, and then `exec`s Gunicorn. The bootstrap waits for SurrealDB to become healthy, ensures the namespace and database are pre-defined, and imports the full schema without making the application command depend on a shell interpreter.

### Manual Schema Initialization

If you need to manually initialize or verify the SurrealDB schema, run the following queries (compatible with SurrealDB v3.x HNSW syntax).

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

The PR lifecycle workflow uses the repository identity explicitly when it refreshes
open branches after a `main` merge. It compares the PR base SHA to its target
branch before updating, enables squash auto-merge only for a mergeable PR, and
fails visibly if GitHub cannot refresh the branch or enable auto-merge. Branch
protection also requires conversation resolution, so green checks do not complete
the merge while unresolved scanner or review threads remain.

```surrealql
-- ── 1. documents ─────────────────────────────────────────────
DEFINE TABLE IF NOT EXISTS documents SCHEMAFULL;

DEFINE FIELD IF NOT EXISTS doc_uuid          ON documents TYPE string;
DEFINE FIELD IF NOT EXISTS uploaded_by_id    ON documents TYPE option<string>;
DEFINE FIELD IF NOT EXISTS file              ON documents TYPE string;
DEFINE FIELD IF NOT EXISTS original_filename ON documents TYPE string;
DEFINE FIELD IF NOT EXISTS file_hash         ON documents TYPE string;
DEFINE FIELD IF NOT EXISTS status            ON documents TYPE string;
DEFINE FIELD IF NOT EXISTS error_message     ON documents TYPE string DEFAULT "";
DEFINE FIELD IF NOT EXISTS language          ON documents TYPE string DEFAULT "Unknown";
DEFINE FIELD IF NOT EXISTS author            ON documents TYPE string DEFAULT "Unknown";
DEFINE FIELD IF NOT EXISTS title             ON documents TYPE string DEFAULT "Untitled";
DEFINE FIELD IF NOT EXISTS document_type     ON documents TYPE string DEFAULT "PDF";
DEFINE FIELD IF NOT EXISTS page_count        ON documents TYPE int    DEFAULT 0;
DEFINE FIELD IF NOT EXISTS raw_markdown      ON documents TYPE string DEFAULT "";
DEFINE FIELD IF NOT EXISTS refined_markdown  ON documents TYPE string DEFAULT "";
DEFINE FIELD IF NOT EXISTS yaml_metadata     ON documents TYPE string DEFAULT "";
DEFINE FIELD IF NOT EXISTS qa_dataset        ON documents TYPE array  DEFAULT [];
DEFINE FIELD IF NOT EXISTS input_tokens      ON documents TYPE int    DEFAULT 0;
DEFINE FIELD IF NOT EXISTS output_tokens     ON documents TYPE int    DEFAULT 0;
DEFINE FIELD IF NOT EXISTS cost_usd          ON documents TYPE float  DEFAULT 0.0;
DEFINE FIELD IF NOT EXISTS semantic_signature ON documents TYPE string DEFAULT "";
DEFINE FIELD IF NOT EXISTS retry_count       ON documents TYPE int    DEFAULT 0;
DEFINE FIELD IF NOT EXISTS expires_at        ON documents TYPE option<datetime>;
DEFINE FIELD IF NOT EXISTS publisher         ON documents TYPE option<string> DEFAULT "Unknown";
DEFINE FIELD IF NOT EXISTS publication_year  ON documents TYPE option<string> DEFAULT "";
DEFINE FIELD IF NOT EXISTS license_type      ON documents TYPE option<string> DEFAULT "Unknown";
DEFINE FIELD IF NOT EXISTS doi               ON documents TYPE option<string> DEFAULT "";
DEFINE FIELD IF NOT EXISTS created_at        ON documents TYPE datetime DEFAULT time::now();
DEFINE FIELD IF NOT EXISTS updated_at        ON documents TYPE datetime DEFAULT time::now();

DEFINE INDEX IF NOT EXISTS idx_documents_uuid ON documents FIELDS doc_uuid UNIQUE;
DEFINE INDEX IF NOT EXISTS idx_documents_hash ON documents FIELDS file_hash;

-- ── 2. chunks ─────────────────────────────────────────────────
DEFINE TABLE IF NOT EXISTS chunks SCHEMAFULL;

DEFINE FIELD IF NOT EXISTS doc_uuid        ON chunks TYPE string;
DEFINE FIELD IF NOT EXISTS chunk_index     ON chunks TYPE int;
DEFINE FIELD IF NOT EXISTS content         ON chunks TYPE string;
DEFINE FIELD IF NOT EXISTS token_count     ON chunks TYPE int    DEFAULT 0;
DEFINE FIELD IF NOT EXISTS language        ON chunks TYPE string DEFAULT "";
DEFINE FIELD IF NOT EXISTS page_number     ON chunks TYPE option<int> DEFAULT 1;
DEFINE FIELD IF NOT EXISTS chapter_title   ON chunks TYPE option<string> DEFAULT "";
DEFINE FIELD IF NOT EXISTS anchor_id       ON chunks TYPE option<string> DEFAULT "";
DEFINE FIELD IF NOT EXISTS embedding       ON chunks TYPE array<float>;
DEFINE FIELD IF NOT EXISTS created_at      ON chunks TYPE datetime DEFAULT time::now();

DEFINE INDEX IF NOT EXISTS idx_chunks_doc  ON chunks FIELDS doc_uuid;
DEFINE INDEX IF NOT EXISTS idx_chunks_hnsw ON chunks FIELDS embedding HNSW DIMENSION 768 DIST COSINE;

-- ── 3. rag_cache ──────────────────────────────────────────────
DEFINE TABLE IF NOT EXISTS rag_cache SCHEMAFULL;

DEFINE FIELD IF NOT EXISTS query_text      ON rag_cache TYPE string;
DEFINE FIELD IF NOT EXISTS query_embedding ON rag_cache TYPE array<float>;
DEFINE FIELD IF NOT EXISTS answer_text     ON rag_cache TYPE string;
DEFINE FIELD IF NOT EXISTS sources         ON rag_cache TYPE array<string>;
DEFINE FIELD IF NOT EXISTS user_id         ON rag_cache TYPE string;
DEFINE FIELD IF NOT EXISTS created_at      ON rag_cache TYPE datetime DEFAULT time::now();
DEFINE FIELD IF NOT EXISTS expires_at      ON rag_cache TYPE datetime DEFAULT time::now() + 7d;

DEFINE INDEX IF NOT EXISTS idx_rag_cache_user ON rag_cache FIELDS user_id;
DEFINE INDEX IF NOT EXISTS idx_rag_cache_hnsw ON rag_cache FIELDS query_embedding HNSW DIMENSION 768 DIST COSINE;

-- ── 4. kv_cache ───────────────────────────────────────────────
DEFINE TABLE IF NOT EXISTS kv_cache SCHEMAFULL;

DEFINE FIELD IF NOT EXISTS cache_key       ON kv_cache TYPE string;
DEFINE FIELD IF NOT EXISTS cache_value     ON kv_cache TYPE string;
DEFINE FIELD IF NOT EXISTS expires_at      ON kv_cache TYPE option<datetime>;
DEFINE FIELD IF NOT EXISTS created_at      ON kv_cache TYPE datetime DEFAULT time::now();

DEFINE INDEX IF NOT EXISTS idx_kv_cache_key ON kv_cache FIELDS cache_key UNIQUE;

-- ── 5. audit_logs ─────────────────────────────────────────────
DEFINE TABLE IF NOT EXISTS audit_logs SCHEMAFULL;

DEFINE FIELD IF NOT EXISTS action          ON audit_logs TYPE string;
DEFINE FIELD IF NOT EXISTS user_id         ON audit_logs TYPE string;
DEFINE FIELD IF NOT EXISTS doc_uuid        ON audit_logs TYPE option<string>;
DEFINE FIELD IF NOT EXISTS metadata        ON audit_logs TYPE string DEFAULT "{}";
DEFINE FIELD IF NOT EXISTS ip_address      ON audit_logs TYPE string DEFAULT "";
DEFINE FIELD IF NOT EXISTS timestamp       ON audit_logs TYPE datetime DEFAULT time::now();

DEFINE INDEX IF NOT EXISTS idx_audit_user  ON audit_logs FIELDS user_id;
DEFINE INDEX IF NOT EXISTS idx_audit_time  ON audit_logs FIELDS timestamp;

-- ── 6. user_memories ─────────────────────────────────────────
DEFINE TABLE IF NOT EXISTS user_memories SCHEMAFULL;

DEFINE FIELD IF NOT EXISTS user_id          ON user_memories TYPE string;
DEFINE FIELD IF NOT EXISTS memory_text      ON user_memories TYPE string;
DEFINE FIELD IF NOT EXISTS category         ON user_memories TYPE string DEFAULT "general";
DEFINE FIELD IF NOT EXISTS confidence       ON user_memories TYPE float DEFAULT 1.0;
DEFINE FIELD IF NOT EXISTS embedding        ON user_memories TYPE array<float>;
DEFINE FIELD IF NOT EXISTS last_accessed_at ON user_memories TYPE datetime DEFAULT time::now();
DEFINE FIELD IF NOT EXISTS created_at       ON user_memories TYPE datetime DEFAULT time::now();

DEFINE INDEX IF NOT EXISTS idx_mem_user     ON user_memories FIELDS user_id;
DEFINE INDEX IF NOT EXISTS idx_mem_cat      ON user_memories FIELDS category;
DEFINE INDEX IF NOT EXISTS idx_mem_hnsw     ON user_memories FIELDS embedding HNSW DIMENSION 768 DIST COSINE;

-- ── 7. system_settings ───────────────────────────────────────
DEFINE TABLE IF NOT EXISTS system_settings SCHEMAFULL;
DEFINE FIELD IF NOT EXISTS monthly_budget_usd ON system_settings TYPE float DEFAULT 10.00;
DEFINE FIELD IF NOT EXISTS selected_model     ON system_settings TYPE string DEFAULT "auto";
DEFINE FIELD IF NOT EXISTS currency           ON system_settings TYPE string DEFAULT "auto";

-- ── 8. context_cache ─────────────────────────────────────────
DEFINE TABLE IF NOT EXISTS context_cache SCHEMAFULL;
DEFINE FIELD IF NOT EXISTS context_hash    ON context_cache TYPE string;
DEFINE FIELD IF NOT EXISTS doc_uuid        ON context_cache TYPE option<string>;
DEFINE FIELD IF NOT EXISTS user_id         ON context_cache TYPE option<string>;
DEFINE FIELD IF NOT EXISTS context_text    ON context_cache TYPE string;
DEFINE FIELD IF NOT EXISTS token_count     ON context_cache TYPE int DEFAULT 0;
DEFINE FIELD IF NOT EXISTS hit_count       ON context_cache TYPE int DEFAULT 0;
DEFINE FIELD IF NOT EXISTS expires_at      ON context_cache TYPE datetime DEFAULT time::now() + 3d;
DEFINE FIELD IF NOT EXISTS created_at      ON context_cache TYPE datetime DEFAULT time::now();
DEFINE FIELD IF NOT EXISTS updated_at      ON context_cache TYPE datetime DEFAULT time::now();

DEFINE INDEX IF NOT EXISTS idx_context_hash ON context_cache FIELDS context_hash UNIQUE;
DEFINE INDEX IF NOT EXISTS idx_context_doc  ON context_cache FIELDS doc_uuid;
DEFINE INDEX IF NOT EXISTS idx_context_exp  ON context_cache FIELDS expires_at;

-- ── 9. rate_limits ───────────────────────────────────────────
DEFINE TABLE IF NOT EXISTS rate_limits SCHEMAFULL;
DEFINE FIELD IF NOT EXISTS key             ON rate_limits TYPE string;
DEFINE FIELD IF NOT EXISTS request_count   ON rate_limits TYPE int DEFAULT 0;
DEFINE FIELD IF NOT EXISTS token_count     ON rate_limits TYPE int DEFAULT 0;
DEFINE FIELD IF NOT EXISTS window_start    ON rate_limits TYPE datetime DEFAULT time::now();
DEFINE FIELD IF NOT EXISTS expires_at      ON rate_limits TYPE datetime DEFAULT time::now() + 1h;

DEFINE INDEX IF NOT EXISTS idx_rate_limits_key ON rate_limits FIELDS key UNIQUE;
DEFINE INDEX IF NOT EXISTS idx_rate_limits_exp ON rate_limits FIELDS expires_at;
```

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
 `/healthz` is a separate public liveness endpoint that intentionally avoids the settings/database backend so a data-plane outage does not make Cloud Run replace an otherwise serving process.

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
   - `extractor/llm/llm_transport.py` evaluates the local region **SG (`asia-southeast1` Singapore)** first for all Vertex AI Gemini 2.5 Flash and Flash-Lite inference calls.
   - Cross-regional fallbacks cascade in strict order of network latency, data privacy, and carbon footprint:
     1. **SG** (`asia-southeast1` — Singapore: primary APAC hub with full Gemini 2.5 Flash support)
     2. **EU** (`europe-west9` / `europe-west4` — Paris/Netherlands: GDPR-compliant EU hubs)
     3. **CA** (`northamerica-northeast1` — Montreal: low-carbon, on-par Canadian privacy hub)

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
