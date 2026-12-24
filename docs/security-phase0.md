# KORDA — Phase 0 Security & Boundary Artifacts

This document records the trust boundaries enforced by the KORDA stack and the
static checks that keep them from drifting. It describes the **implemented**
controls; `scripts/checks/check_security_boundaries.py` fails CI/local gates when the
code or manifests stop matching this document.

> Spec mapping note: the reference design called for `infra/index.ts`
> (TypeScript Pulumi) and a `src/` service layout. KORDA's canonical
> implementation is **Python Pulumi** (`infra/pulumi/`) driving a **Django**
> application (`extractor/` + `core/`). The boundaries below are identical;
> only the file layout differs.

## 1. IAM least-privilege boundaries

Runtime identities: `korda-runtime` runs both Cloud Run services, the backup
job, and acts as the Eventarc trigger identity; `korda-tasks-invoker` is the
Cloud Tasks/Scheduler OIDC dispatch identity (both created in
`infra/pulumi/__main__.py`).

| Grant | Scope | Role |
| --- | --- | --- |
| Project | runtime SA | `roles/aiplatform.user` (Vertex AI extract/embed) |
| Project | runtime SA | `roles/cloudtasks.enqueuer` |
| Project | runtime SA | `roles/run.viewer` (deployment controller reads worker only) |
| Project | runtime SA | `roles/eventarc.eventReceiver` |
| Media bucket only | runtime SA | `roles/storage.objectAdmin` |
| Backup bucket only | runtime SA | `roles/storage.objectCreator` (create-only, no read/delete) plus custom `kordaBackupStagingManager` granting get/update/delete confined to the `staging/` prefix by IAM condition — net effect: `backups/` history stays write-only |
| Each secret individually | runtime SA | `roles/secretmanager.secretAccessor` — **no project-wide grant** |
| `korda-worker` service | task-invoker SA | `roles/run.invoker` (Cloud Tasks/Scheduler OIDC) |
| `korda-worker` service | runtime SA | `roles/run.invoker` (Eventarc trigger identity) |
| `korda-backup-job` job | runtime SA | `roles/run.invoker` |
| Application queue | runtime SA | `roles/cloudtasks.taskDeleter` (cancellation path) |
| Application queue | runtime SA | custom `kordaTasksReader` role (`cloudtasks.tasks.get` only — stale-task reaper) |

The deployment controller may scale only `WORKER_SERVICE_NAME`; superuser-only,
never substitutes the web service (enforced in `extractor/gcp/deployment.py` and
contract-checked).

## 2. GCS bucket posture

Both buckets are created by `ComplianceBucket` (`infra/pulumi/components.py`)
with `uniform_bucket_level_access=True` and
`public_access_prevention="enforced"` — no ACLs, no per-object IAM, and no
public access even if an over-broad binding is added later.

- **Media bucket** (`ephemeral=True`): Soft Delete retention `0`, versioning
  **off**, lifecycle deletes `raw/ephemeral/` objects after 1 day, `exports/`
  after `export_retention_days` (14), and aborts incomplete multipart uploads.
- **Backup bucket** (`ephemeral=False`): Soft Delete retention 7 days,
  versioning **on** — survives accidental overwrite during namespace rebuilds.

Spec deviation: lifecycle tiers are `raw/ephemeral/` + `exports/` (media) and a
separate versioned backup bucket, rather than `latest-only/`/`archive/`
prefixes. Same intent — hot data expires, cold data is versioned.

## 3. SurrealDB network & auth

- Transport: production requires `wss://`; `extractor/surreal_db.py`
  `_get_surreal_url` raises when `DEBUG=False` and the URL uses the `ws` or `http` scheme.
  Plaintext is permitted only in debug/offline (`SURREALDB_OFFLINE=True`,
  `TESTING`).
- Credentials: `SURREAL_USER`/`SURREAL_PASS` are mandatory outside debug; empty
  credentials raise `ImproperlyConfigured`. `scripts/ops/init_surreal.py` aborts in
  production when the password is empty or `root`.
- Scope: namespace `korda`, database `extractor` (set by Pulumi env
  `SURREAL_NS`/`SURREAL_DB`); identifiers are validated against an allowlist
  pattern before schema import.
- Tenant isolation is enforced in application queries (`owner_id` = Supabase
  auth subject UUID on every read/write path).

## 4. Pulumi ESC & secret injection

`infra/pulumi/esc/*.yaml` holds environment configuration; secrets resolve via
Pulumi ESC / Secret Manager references — never literals in `Pulumi.*.yaml`.
Cloud Build verifies every required secret (including `SUPABASE_DATABASE_URL`)
exists before building, using the same project-derived names as Pulumi.

## 5. Cloud Run auth posture

- `korda-web`: public — `allUsers` `run.invoker` (browser access).
- `korda-worker`: **private** — deployed `--no-allow-unauthenticated`; invoked
  only via Cloud Tasks OIDC and Eventarc OIDC to `/internal/tasks/` and
  `/internal/events/gcs-raw/` (both CSRF-exempt but OIDC/token verified in
  `extractor/tasks/task_handlers.py`).
- Both scale to zero (`min_instance_count=0`); the worker's memory floor
  (2Gi / pinned `GUNICORN_WORKERS`) is contract-checked in Pulumi, manifests,
  and Cloud Build flags.

## 6. Application-layer boundaries

- Supabase Auth subject UUID is the tenant key for documents, RAG, exports,
  and rate limits; production sessions missing the subject are invalidated
  rather than falling back to Django/SQLite IDs. Django integer IDs are
  offline-only.
- Supabase-side session revocation (ban, password reset, admin sign-out)
  propagates into Django sessions through the revalidation heartbeat:
  revocation invalidates GoTrue refresh tokens, and the renewal credential
  itself is the server-side refresh token captured at login — held in the
  DB-backed session, never in browser storage, because the SDK-local session
  is deliberately wiped after exchange. The heartbeat endpoint renews through
  GoTrue's refresh grant; rotation replaces the stored credential on every
  success, and a rejected renewal (ban, revocation) stops restamping, so the
  subject middleware flushes any Django session whose revalidation stamp
  outlives `SUPABASE_SESSION_REVALIDATION_TTL_SECONDS` (default 5400s).
  Worst-case propagation is bounded by (GoTrue access-token lifetime + TTL);
  typical propagation is far faster because heartbeat failure stops restamping
  at the next beat. The TTL must be at least twice the freshness floor or the
  heartbeat can never restamp before expiry — the settings layer fails fast on
  that misconfiguration at boot. Refresh-token rotation makes concurrent
  same-session beats theoretically racy (the loser replays a dead token);
  the freshness floor makes overlap rare and the next successful beat
  re-establishes the chain, so the residual is a convergent missed beat, not
  a lockout. Residual, documented honestly: a stolen Django session cookie
  rides the victim's own heartbeats while the victim stays active (the rows
  are shared), so cookie exfiltration is not independently detectable by this
  mechanism — the defense is that operator response actions (ban/reset) now
  actually terminate the web session instead of silently not doing so. Django
  admin-side deactivation (`is_active=False`) remains the required immediate
  ban action and is enforced per-request independently of this TTL.
- JSON request-boundary parsers enforce the shared deterministic
  container-depth budget before `json.loads`. Deeply nested hostile payloads
  fail consistently instead of depending on the process C-stack recursion
  limit.
- `ADMIN_EMAIL` is the only administrative authority; Supabase app metadata
  never grants Django superuser.
- Credential inputs are never rendered for deployment-managed secrets.
- Rate-limit backends fail closed; dedup is tenant-scoped.
- `X-Forwarded-For` is trusted only when the direct peer belongs to explicit
  `TRUSTED_PROXY_CIDRS`; RFC1918 or loopback network membership alone does not
  make a client a trusted proxy. Cloud Run deployments trust only the platform link-local ingress range;
  custom internal proxy topologies must declare their narrower proxy CIDRs
  explicitly.
- Turnstile tokens are single-use. Django requires token presence but must
  never call Cloudflare siteverify before dispatch; the token is forwarded to
  Supabase GoTrue, which is configured as the sole CAPTCHA verifier.
- Extra deployment hosts and CSRF origins are empty by default and must be
  exact deployment-owned entries. The registerable `*.cloudflareaccess.com`
  wildcard is ignored by application settings even if legacy deployment
  configuration still supplies it.
- Persisted CSRF origins are constrained to bare HTTPS origins at both write
  and consumption time. Middleware rejects legacy plaintext, credentialed,
  malformed, or path-bearing entries rather than trusting stale database rows,
  and accepts the same comma/newline separators as the settings form.
- Cloud Run startup fails closed if `DJANGO_DEBUG=True`; DEBUG-only OIDC,
  local authentication, tunnel-origin, and plaintext-transport exceptions are
  local development controls and must never be selectable in production.
- SurrealDB is the sole deletion-spend accounting authority in production;
  the Django ledger signal is offline-only (no double counting).

## 7. Verification

```bash
python3 scripts/checks/check_security_boundaries.py   # static boundary assertions
python3 scripts/checks/check_reliability_contracts.py  # JSON parser and reliability assertions
bash run_checks.sh                              # canonical full gate
```

The security checker asserts the IAM, bucket, transport, and deployment
invariants above directly against `infra/pulumi/components.py`,
`infra/pulumi/__main__.py`, `infra/gcp/service*.yaml`,
`infra/gcp/cloudbuild.yaml`, `extractor/surreal_db.py`, and
`core/settings.py`. The reliability checker independently enforces the shared
JSON-depth guard at the view, Cloud Tasks, and Eventarc parser boundaries.
