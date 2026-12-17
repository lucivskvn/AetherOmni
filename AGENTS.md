# 🤖 Unified Multi-AI & AI Coding Assistant Instructions (AGENTS.md)

> **Compatible AI Tooling Standards**: Google Antigravity 2.0 / IDE & CLI, Jules AI, OpenAI Codex, Claude Code, Amazon Kiro, Semgrep SAST, Desloppify Sensor Suite, SonarQube MQR Gatekeeper.

---

## 🎯 MANDATORY WORKFLOW FOR AI AGENTS

Use `.agents/skills/aetheromni-delivery/SKILL.md` as the concise operational
runbook. This file remains the authoritative cross-agent policy.

Deployment manifests must use the computed release image, the independently
configured queue location, the active queue name, and the Supabase database
secret. Cloud Build must bind submitted source to the approved commit, fail if
history cannot be unshallowed, and deploy and verify both services against the
same resolved image digest used for the SBOM. Cloud Build must also advance the
`korda-backup-job` image to that digest on every deployment — Pulumi owns the
job's schedule-facing spec but reconciles manually, so the release train is the
only mechanism keeping backup/restore logic aligned with schema evolution — and
the release-identity verification must cover the job alongside both services.
Before the first production mutation,
the freshness guard aborts overlapping merge-train builds whose commit is no
longer the newest for the trigger; intentional rollbacks bypass it explicitly.

`run_checks.sh` is the canonical local verification entrypoint. The deprecated
`scripts/verify-pipeline.sh` compatibility shim is frozen for legacy callers,
must not gain new behavior, and must never fetch, pull, stash, scan remotely, or deploy.

GitHub Actions use an explicit supported Ubuntu LTS runner label so image
migrations are reviewed. CI installs a pinned SurrealDB CLI and treats
`surreal validate` as a blocking check; a missing validator must fail the job.
The local docker-compose SurrealDB server image must stay on the same pinned
version so schema validation and live local behavior exercise the same engine.
Pulumi requires the computed semantic `release_version` and matching
`IMAGE_TAG`; missing, mismatched, or floating `latest` inputs fail closed.
Keep Pulumi's `gcp:region` provider setting separate from resource placement
(`resource_region` or `GCP_REGION`). Preserve the provider region recorded in
existing stack state and preserve each resource's default or explicit provider
association during targeted reconciliations; changing either can require a
full-stack provider migration.
Keep the Cloud Tasks queue region independently configured from the Cloud Run
resource region. Propagate `GCP_QUEUE_LOCATION` to web and worker services and
use the same queue region for the queue IAM binding and Cloud Build deployment.
Pulumi must preserve existing Artifact Registry cleanup policies and repository
metadata during imports and targeted reconciliations; review retention changes
explicitly before applying them.

### Runtime reliability contracts

- Dashboard refresh uses complete user-scoped status snapshots and periodic polling alongside Realtime hints. Missing rows imply deletion only when the response explicitly declares completeness.
- Persist Cloud Tasks identities before dispatch. Cancellation records a durable stop marker and deletes queued work; running workers must fence writes by task identity and cancellation state. Already-running provider calls may finish before the next cancellation check.
- Acknowledge task delivery only after a durable outcome. Unhandled failures remain retryable under the Pulumi queue retry policy; failed error persistence must propagate.
- Eventarc terminal validation outcomes must be acknowledged and dropped at every boundary: permanent `ValueError` outcomes and unparseable envelopes return success status at the webhook (a 4xx is a NACK to Pub/Sub and loops the immutable poison message for the full subscription retention window) and are swallowed in the deferred Cloud Tasks handler, while budget exhaustion remains durably re-enqueued. Deferred tasks must probe the pinned object generation before attempting extraction and end the chain terminally when lifecycle rules have deleted it; inconclusive probes fall through to normal retry semantics rather than dropping legitimate work.
- JSON parsers on untrusted input — request bodies, uploaded documents, brokered event payloads, and LLM output shaped by document content — must enforce the shared deterministic container-depth budget before `json.loads`; relying on `RecursionError` is forbidden because CPython JSON failure depth depends on the process C-stack size. Direct parsing of system-generated or operator-trusted payloads requires a justified inventory entry in `scripts/checks/check_json_parse_hygiene.py`.
- Keep document records when physical-file deletion fails, report the failure, and allow retry. Apply the additive document schema and Django migration before enabling task identity enforcement.
- Deployment scaling mutations require a superuser and target only `WORKER_SERVICE_NAME`; never substitute `WEB_SERVICE_NAME` after lookup failure. Grant task deletion on the application queue through Pulumi before rollout.
- Keep the Cloud Run worker private: deploy it with `--no-allow-unauthenticated` and invoke it only through Cloud Tasks OIDC. Production deployment must require `SUPABASE_DATABASE_URL`; SQLite is offline-only.
- The runtime service account needs `roles/run.viewer` only to read the configured worker for the superuser deployment controller; retain least privilege and do not grant editor/admin roles.
- XLSX ingestion must enforce parser-specific archive, worksheet, row, cell, and rendered-output budgets; generic upload and ZIP limits alone are insufficient.
- Reliability gates must deny production work when a distributed rate-limit backend is unavailable or returns an indeterminate result. Private document deduplication is tenant-only; shared read visibility requires the explicit `is_public` corpus flag (ownerless alone never implies shared access) — `extractor/surreal/surreal_tenant_scope.py` is the single owner of that rule. The web console must never render credential inputs for deployment-managed secrets.
- Production system-settings reads are enforcement inputs: backend or malformed-payload failures must fail closed for enforcement callers. Template context may omit display-only settings during the outage so error pages remain renderable.
- In production, SurrealDB is the sole deletion-spend accounting authority; the Django `pre_delete` ledger signal is restricted to explicit offline mode so a mirrored row cannot double-count a document.
- Cloud Run startup must reject `DJANGO_DEBUG=True`; debug-only authentication, OIDC, tunnel, local-auth, and plaintext exceptions must never be activatable in the managed production runtime.
- Production `SURREAL_URL` must use encrypted `wss://` transport. Unencrypted WebSocket and HTTP-to-WebSocket normalization are restricted to debug/offline environments.
- The streaming generation endpoint requires the `X-Requested-With: fetch` header before any rate-limit or spend gate: a cookie-authenticated GET reachable by top-level navigation would let any malicious page burn the victim's generation budget by linking or redirecting to it, and no navigation can set custom headers. Streaming spend is accounted in a finally path with provider usage preferred and a chars/4 estimate when absent, so client disconnects and abort-retry loops cannot evade the monthly budget; the stream cache may only store answers whose stream completed with the terminal done sentinel, and the client must treat streams ending without it as incomplete rather than rendering partials as final. Dashboard RAG uses the authenticated SSE endpoint when readable streams are available, renders streamed tokens as text, and falls back to the sanitized JSON response when streaming is unavailable. Both paths must stay stall-bounded: the JSON fallback carries a fixed timeout and the SSE reader an idle-reset timeout, because a connection that stops emitting bytes without closing would otherwise hang the search UI indefinitely. Editor deep-link scrolling fires at most once per hash so preview re-renders cannot yank the user's scroll back to the anchor. Destructive UI actions confirm consistently across every surface including the document-detail delete. SSE token streams mute their aria-live region during streaming (per-token mutations would re-announce the whole answer hundreds of times) and announce completion once through a dedicated status node. Error alert cards never auto-dismiss; informational alerts pause their countdown under hover or keyboard focus. Library filtering must preserve explicit checkbox selections — export/RAG collection scopes to visible rows instead of unchecking hidden ones.
- Use `scripts/ops/normalize_system_settings.py` as a dry-run preflight for persisted settings drift; `--apply` requires reviewed deployment approval, must never print setting values, must verify its postconditions, and must purge retired `openrouter_api_key` data before the corresponding schema release.
- Preserve the Cloud Run memory floor in Pulumi, declarative service manifests, and Cloud Build deploy flags after a memory-exhaustion incident. Local and Actions gates must also assert Supabase CAPTCHA forwarding, configured email confirmation, and `ADMIN_EMAIL`-only administrative authority.
- Infrastructure reliability contracts: Cloud Build trains must declare an explicit timeout above the multi-service deploy budget because the platform default can kill a train mid-deploy with services split across digests. Artifact Registry cleanup policies must never delete tagged images — the KEEP floor protects only the newest versions, so a tagged-any delete rule can age out the live deployed digest during a deployment pause and turn scale-up into an outage; only untagged images may be cleaned. Media and backup buckets carry pulumi protect on the bucket resource itself (it does not cascade from the component). The backup scheduler depends explicitly on the job and declares retry config. Settings-injected environment variables must be defined in `core/settings.py` — a getattr-fallback-only read makes injected configuration silently dead. GitHub workflows declare timeout-minutes so hung runners cannot burn the default ceiling.
- Document retry/requeue paths must preserve a pending `reembed` marker and enqueue only the re-embed task; routing edited documents through full re-extraction would destroy unsaved `refined_markdown` changes. Non-task chunk mutations are fenced on document existence so deleted documents never leave orphaned chunks.
- SurrealDB backups stream to a run-unique staging GCS object (second-resolution stamps collide across overlapping runs) and are server-side copied to the final backup name only after a complete non-empty export; the promotion carries a destination generation precondition so it fails rather than overwriting an existing backup. Failed exports must delete staging and never occupy the final name, while a failed promotion preserves the staging object as the sole complete copy for operator recovery. Restores must sanitize engine-exported array-element wildcard field definitions at the import boundary (scalar-union parents like `string | array<string>` make the engine's own export non-importable) and backup/restore transport checks must exempt provably loopback targets so disaster-recovery drills against ephemeral instances remain possible. Production restores must quiesce the application first (scale web/worker down or use a maintenance window): a live request can recreate rows such as `system_settings:1` in a freshly wiped database, and the export's INSERT statements then collide — the failure is loud by design, but it strands the recovery mid-operation. Because export INSERT statements carry explicit record ids and abort on collision with partial state committed, restores must preflight an empty target and refuse non-empty databases unless the operator passes `--wipe` with `--wipe-confirm`; the wipe uses idempotent `REMOVE DATABASE IF EXISTS` semantics and must inspect the per-statement `/sql` envelope for ERR entries rather than trusting HTTP 200, while preflight probe transport failures are inconclusive and fall through to the import as the authority.
- Provenance deletion ordering is tombstone-preserving end to end: an equal-generation Eventarc replay never reactivates a superseded/erased source (only a newer generation allocates a fresh version and reactivates), and the anchor write gate treats source status as part of currency — a tombstoned source holding its version rejects redelivered extraction batches in both live and offline legs. Crystal synthesis touch-writes its grounding source rows inside the write transaction, closing the write-skew against a concurrent deletion cascade: whichever transaction commits second observes correct anchor states rather than verifying against a pre-deletion snapshot. Snapshot-conflict retries in the shared write-transaction helper must use full jitter: fixed exponential backoff retries every colliding competitor on the same schedule, so writers that conflict once keep conflicting until the attempt budget exhausts under burst redelivery.
- Anchor persistence supersedes prior-version anchors for the same owner and doc slug inside the write transaction; lower-version batches must be ignored rather than reactivating superseded rows. Schemafull provenance UPSERT retry paths must use `MERGE` so server-managed `created_at` values survive idempotent rewrites. Crystal grounding replaces `grounded_in` edges atomically on re-synthesis so stale or superseded anchors cannot remain reachable. Verified status requires complete active grounding across every owned citation — foreign anchors are silently excluded rather than blocking or joining verification, owned-but-superseded citations downgrade the crystal to draft, and crystal evidence export joins active anchors only while surfacing the superseded count. Crystal idempotency keys must serialize their fields structurally (JSON), never delimiter-join them: pipe-bearing titles would otherwise collide distinct payloads into one key and the convergent UPSERT would silently overwrite crystals.
- Aggregation results crossing the SurrealDB wire must be finite-checked before int() conversion: empty-set math::max/min yield -/+inf and math::mean yields NaN over the websocket transport, which exploded first-ever version allocation in production. The divergence is transport-inherent, not version-specific (probe matrix 2026-12-17, both v3.3.4 and v3.3.5): the engine computes non-finite values uniformly, the binary ws protocol delivers them faithfully, and HTTP /sql masks them as null because JSON cannot represent Infinity/NaN — HTTP-based probes, drills, and operational verification are systematically blind to this class and must never be trusted as evidence of ws-runtime behavior. math::sum and count() are safe (0 on empty sets) in both transports. Eventarc provenance ingestion must treat the GCS object generation as the ordering and idempotency boundary: stale generations are acknowledged without anchor writes, extraction uses a short-lived generation-pinned signed URL, and Pulumi grants token-creator authority only on the runtime service account itself. The extraction response parser must unwrap single-element array envelopes: the model systematically wraps the extraction object in a one-element array for some content classes, and treating the wrap as shape drift silently discards every anchor. Extraction must cascade across the Vertex region fallback chain on cascadable errors with the model held fixed, because gemini-2.5-flash-lite is absent in asia-southeast1 and northamerica-northeast1 (live-probed 2026-12-16) — single-region extraction 404s permanently in the default primary. Signed-URL generation must authenticate signBlob with a self-impersonated cloud-platform-scoped token rather than the ambient metadata token (which the IAM API rejects as scope-insufficient), falling back to the ambient token only when impersonation is unavailable. UI uploads dual-write into `raw/ephemeral/<owner>/<slug>/<filename>` as the pipeline's producer: the write is best-effort (never blocks the upload), the slug is content-addressed (title-slug plus hash prefix) so identical bytes re-key one lineage and differing content never collides, and extraction spend remains gated by the monthly-budget deferral.
- Chunk-embedding reuse is model-aware: rows carry the producing `embedding_model` and cache lookups match it strictly — vectors from another model generation inhabit an incompatible space even at equal dimensionality, so cross-generation reuse would silently poison the HNSW index. Rows predating the field never match and age out untrusted; clones preserve the original producing model. An empty configured model is misconfiguration, not a cache key — unknown-provenance vectors must never satisfy reuse.
- The anchor embedding ceiling (`MAX_ANCHOR_EMBEDDINGS`) is a deferral, never permanent vector-invisibility: cap-skipped and budget-broken anchors carry `embedding_pending`, and the hourly backfill sweep re-embeds them in small budget-fenced batches, CAS-updating only rows still pending so concurrent re-ingests are never overwritten. Quoteless anchors are unembeddable by construction and never carry the marker.
- Paid pipeline stages must fence on document liveness before each spend unit — per-chunk in the stage-2 loop and before the stage-3 embedding pass — because the persistence fence discards cancelled/superseded output either way, making further calls pure spend waste. The refinement cache must only hold complete refinements: caching a partial result (raw-filled failed or truncated chunks) without a TTL would permanently suppress re-refinement of the file. LLM fallback cascades classify errors once, consistently, at both the transport and stages layers: terminal client errors exit immediately rather than burning the region×model matrix, and quota-cap terminality requires structured dimension evidence. Q&A dataset items must satisfy the question/answer shape on every parse path, not only the extraction fallback, so malformed or document-injected arrays never contaminate SFT exports.
- Supabase email-confirmation enforcement is active by default at both authentication boundaries — the session-exchange view and the password grant (`SUPABASE_CONFIRM_EMAIL_REQUIRED` defaults true). The Supabase subject is written into the session only after `login()` completes, because login flushes the session when switching accounts and wipes anything written before it; the `user_logged_in` receiver performs the write in every path. Supabase 4xx detail is logged server-side but never surfaced to users — GoTrue messages distinguish existing/absent accounts and enable enumeration. Both Supabase console modes are safe under this default — autoconfirm populates `email_confirmed_at` at signup — so operators deliberately running allow-unverified-sign-ins must opt out explicitly. Password policy must stay consistent across every surface that sets credentials; any flow bypassing Django validation (such as the direct-to-Supabase reset completion) carries the same minimum length client-side, with the GoTrue project minimum as the server-side floor.
- Quiz attempt integrity keys on the client-supplied `session_id`: submissions missing one are rejected rather than randomized, because a per-request fallback key defeats `(session, item, owner)` dedupe and lets retries double-count FSRS scheduling. Concurrent duplicate submissions losing the unique-index race are idempotent dedupe, never 5xx. Export error rendering passes through curated constants only; internal `ValueError` detail must map to the generic failure copy.
- SurrealDB expiry-ordering comparisons must guard NONE explicitly: NONE sorts below every datetime, so unguarded `expires_at <=` / `< time::now()` predicates match rows with no expiry — the retention sweep would purge in-flight/FAILED documents (expiry is written only at stage-3 completion), the hourly purge would delete permanent kv_cache entries, and lock reclaim would void mutual exclusion. The Django offline legs exclude NULL rows natively and cannot catch this class; `SURREAL_LIVE_TEST=1` contract tests pin the real engine behavior. The same guard applies to `updated_at` staleness scans: rows materialized without the field would otherwise scan as permanently stale and churn through auto-retry to FAILED. Stale-document reaping treats a failed dispatch as a consumed retry attempt — rolling the increment back would loop forever on persistent enqueue failure and never mark the document FAILED. Export document selection rejects over-limit input explicitly rather than truncating silently, and SFT chunk collection uses the atomic full-document read because the paginated getter clamps to 500 rows and would ship truncated training data as a successful export. Multi-statement purge transactions retry once on write-conflict failure — concurrent writers (parallel live-contract batches share one CI engine) otherwise flake the purge through no fault of their own — and the BM25/HNSW retrieval legs degrade independently so one leg's failure never masks the other's grounded results; only both legs failing is a backend outage.
- Export generation holds a single-flight lock before consuming the rate-limit slot so busy rejections do not burn quota, and SFT JSONL output enforces the serialized byte budget including line framing. Datetime serialization uses the shared helpers at every boundary: `format_datetime` for query parameters (never bare `isoformat`, which emits offsetless strings SurrealDB `type::datetime` rejects), and `parse_datetime` normalizes naive objects to UTC rather than passing them through.
- Supabase auth failures must distinguish IdP outages (HTTP 5xx, network errors) from invalid credentials in user-facing messaging; Django user email uniqueness is enforced by a partial unique index on `LOWER(email)` and duplicate rows are merged onto the lowest-pk account by migration.
- Supabase exposes every public-schema table through PostgREST with broad anon/authenticated ACL grants, so row-level security deny-all is the sole enforcement layer for backend-owned tables. The database's `ensure_rls` event trigger auto-enables RLS on table creation; the hourly maintenance bundle asserts no public table has lost RLS and must fail loud on violation or indeterminate probe results.
- Offline audit persistence is the Django ORM leg only; SurrealDB audit writes are skipped in offline mode rather than producing swallowed failures.
- `/livez` is public, read-only liveness and must stay independent of the settings/database backend; dynamic CSRF origin hydration bypasses that path. The path must not be `/healthz`: Google serving infrastructure intercepts exactly that path before requests reach the container, so the endpoint is unreachable in production regardless of application routing. The baseline Content Security Policy is enforced on application responses and may use `unsafe-inline` only until inline bootstrap/event-handler migration permits a stricter nonce-based policy.
- Production CSRF trusted origins must be exact service or custom origins. Never trust the shared `https://*.run.app` wildcard in settings, service manifests, or deployment commands; deployments without an exact origin fail closed rather than trusting unrelated Cloud Run tenants.
- `X-Forwarded-For` trust requires explicit `TRUSTED_PROXY_CIDRS` for the direct peer. Never treat RFC1918, link-local, or loopback network membership alone as proxy authority; Cloud Run deployment configuration limits trust to the platform link-local ingress range, and custom internal proxy topologies must use narrow explicit CIDRs.
- Persisted CSRF trusted origins must be bare HTTPS origins without credentials, paths, queries, or fragments. Middleware must enforce that contract when reading older database rows and must parse the same comma/newline separators accepted by the settings form.
- Extra deployment hosts and CSRF origins must default empty and use exact deployment-owned entries. Never trust registerable shared-service wildcards such as `*.cloudflareaccess.com`; application settings must ignore them even when legacy configuration supplies them.

### 1. Shift-Left Local Verification FIRST (Multi-Language Stack & Dual Git Hooks)

- **MANDATORY BEFORE CREATING ANY PULL REQUEST OR COMMITTING CODE**:
  - **Pre-Commit Gatekeeper Hook**: Local commits are enforced by `.githooks/pre-commit` (with `core.hooksPath=.githooks`), which runs Sonar secrets scanning followed by `bash run_checks.sh --fast`. This differential gate checks modified files with Ruff AST formatting/linting, ESLint, strict Sonar-aligned YAML linting, Hadolint Dockerfile audits, markdownlint, SurrealQL validation, Bandit, Semgrep, AST-Grep regex rules, Python Cognitive Complexity (scripts/checks/check_code_quality.py <= 15), and ShellCheck where applicable. The AST-Grep rules block recurring regex complexity and backtracking findings before a push; new suppressions require a precise rule ID, with Semgrep and SonarQube suppressions also requiring a reason.
  - **Pre-Push Gatekeeper Hook**: Local pushes are enforced by `.githooks/pre-push` (with `core.hooksPath=.githooks`), running Sonar secrets scanning followed by the full verification suite across Python (`ruff`, `mypy`, `bandit`), JavaScript (`eslint`), YAML (`yamllint`), Docker (`hadolint`), SurrealQL (`surreal validate`), and AST pattern rules (`ast-grep`).
  - **Full Suite Run**: Execute `bash run_checks.sh` locally for the complete verification pass. Required linters, type checks, and security scanners must fail closed when missing; a skipped tool is not a passing gate. Shell pipeline failures must propagate so log capture cannot mask a failed check.
  - **Runtime Alignment**: Create the local environment with the interpreter declared by `pyproject.toml` and install `requirements-dev.txt`; `run_checks.sh` rejects an incompatible interpreter rather than silently producing incompatible results.
  - **Dependency Manifest Contract**: `uv.lock` is the dependency source of truth and `requirements.txt` is its `uv export --frozen --no-dev` output consumed by the Docker image and pip-audit. Dependabot uses the `uv` ecosystem; its pull requests may edit the generated `requirements.txt` export without updating `uv.lock`, so remediate them by first updating any exact `pyproject.toml` constraint, then running `uv lock --upgrade-package <name>` and regenerating the export (`uv export --frozen --no-dev --format requirements-txt -o requirements.txt`) before merge. `run_checks.sh` and CI fail when the export drifts from the committed file, and also verify every `requirements-dev.txt` pin against `uv export --frozen --extra dev`. Upper-bound caps in `pyproject.toml` (`<7`, `<3`, `<28`, `<4`, `<2` majors) are deliberate compat evaluations, not permanent pins: re-run the eval named in each cap's comment when the upstream project ships the capped major, and lift the cap only after that review — Dependabot stays silent inside the constraint, so the cap comment is the tracking artifact.
  - **Active Linters & Auto-Fixers**: Ensure active auto-fixers (`markdownlint --fix`, `yamllint`, `ruff check --fix`, `ruff format`) are executed so document formatting, JS/Python code standards, and YAML schemas are automatically corrected.
- You MUST ensure the verification suite passes cleanly with **0 Blocker / High Security Vulnerabilities** and **0 Complexity Errors** BEFORE creating or opening a Pull Request.

### 2. Mandatory Automatic Documentation & Steering Synchronization

- **STRICT NON-STALE CONTINUITY MANDATE**:
  - Whenever linters, cognitive complexity rules, Python/JS versions, workflow steps, scanner setup, or architecture patterns are added or modified, update the owning canonical document in the **exact same session/turn**: `AGENTS.md` for cross-agent policy, `docs/scanner_setup.md` for scanner setup, `docs/gcp_deployment_guide.md` for deployment operations, and `README.md` for user-facing quickstart or verification instructions.
  - **Zero Stale Information Policy**: Never hardcode specific numbers — test counts, rule counts, score values, or tool version strings — in documentation. Use dynamic badges and auto-generated images (`scorecard.png`) instead.

### 3. Desloppify Codebase Health & Sensor Audit

- Run `desloppify scan --badge-path docs/scorecard.png` to audit structural complexity, responsibility cohesion, dependency cycles, duplicate logic, and code health metrics while regenerating the tracked scorecard. Use `.agents/skills/desloppify/SKILL.md` for scan triage; repository rules override generic scanner workflows.
- Use the generated `docs/scorecard.png` as the source of truth for health status. Runtime setup, scorecard-generation requirements, and scan-state reset boundaries are owned by `docs/scanner_setup.md`.

### 4. Automated Cloud SAST & Quality Gate (SonarCloud & Semgrep)

- Once `run_checks.sh` passes locally and the user approves remote delivery, push a topic branch and open an auto-merge PR. Direct pushes to protected `main` are expected to be rejected because required commit-status checks cannot exist before the ref update.
- The 2-phase GitHub Actions pipeline will automatically trigger:
     1. Pre-Scan Validation — blocking Hadolint + shell script syntax check
     2. Shift-Left Security — runs Ruff, ESLint, strict Sonar-aligned YAML linting, AST-Grep regex rules, Semgrep, Bandit, and tests with coverage.
  - GitHub-managed CodeQL and the SonarCloud GitHub integration publish code-scanning findings. CI publishes blocking Semgrep SARIF findings after removing only results Semgrep itself marked as suppressed in source; unparsed Python source must fail the scan rather than silently reduce coverage. Dependency Review rejects newly introduced moderate-or-higher vulnerable dependencies on pull requests.
  - CI blocks on zizmor GitHub Actions security findings. OpenSSF Scorecard publishes scheduled, advisory supply-chain posture findings to GitHub code scanning.
  - Workflow-security scanners must check out the repository before auditing it so an empty runner workspace cannot produce a false failure.
  - Cloud Build steps that source computed metadata must use Kaniko's BusyBox-enabled debug image pinned by immutable digest; the standard executor image has no shell. Use a registry-backed Kaniko cache and bounded image, filesystem, and push retries.
  - Cloud Build may construct the immutable image in parallel, but it must wait for the successful `SonarCloud Code Analysis` quality-gate check on the exact commit SHA before either Cloud Run deployment; the completion-only `SonarCloud` scan check is not sufficient. Manual builds must provide a previously verified commit SHA.
  - Cloud Build must resolve an image digest once, generate an SPDX SBOM with pinned open-source Syft against that digest, and attach it to the same Artifact Registry version. Use Syft's BusyBox-enabled non-root image and `/busybox/sh` with a dedicated writable SBOM directory; the default image is shell-less. Do not enable billed Artifact Analysis scanning solely to generate SBOMs.
  - Before building, Cloud Build must verify every required Secret Manager secret, including `SUPABASE_DATABASE_URL`; before deployment, it must verify the Pulumi-managed media bucket, dedicated runtime service account, and that account's `roles/storage.objectAdmin` binding. These checks are blocking and must use the same dynamic project-derived names as Pulumi.
  - Keep CI security scanners such as Semgrep in an isolated virtual environment when their dependency graph differs from the application runtime; install application checks from the committed `uv.lock` and keep the scan blocking.
  - Pin every GitHub Action to a full commit SHA, retaining the reviewed release tag only as an adjacent comment.

Scanner setup and analyzer boundaries are maintained in `docs/scanner_setup.md`. Apply that document for SonarCloud authentication and scope, IDE connected mode, MCP supply-chain constraints, Semgrep parity, Desloppify runtime setup, and secrets-before-read handling. Do not duplicate those details here.

### 4.1 Native GitHub Auto-Merge & PR Creation Protocol

- The repository is configured with `allow_auto_merge = true` and `allow_update_branch = true` alongside strict required status checks (`required_status_checks.strict = true`), required conversation resolution, and linear history. `allow_update_branch` only permits an update action; it does not automatically keep behind branches current.
- `.github/workflows/auto-merge.yml` is an intentionally read-only mergeability guard despite its compatibility filename. It must not be described as performing branch synchronization, auto-merge, conversation resolution, or cleanup. Because strict required checks demand a current head, a `BEHIND` pull request requires an explicit reviewed branch update (`gh pr update-branch` or an equivalent rebase path); a green guard run is evidence of inspection only, not mutation.
- When the user commands opening a Pull Request, create it with the GitHub CLI and then enable native auto-merge as a separate merge operation; `gh pr create` does not accept merge-strategy flags:

  ```bash
  gh pr create --title "<type>(<scope>): <description>" --body "<summary>"
  gh pr merge --auto --squash --delete-branch
  ```

- Native auto-merge executes the squash-merge only when the head is current, required checks pass, and required conversations are resolved. It does not repair a `BEHIND` branch by itself. Green checks alone are insufficient when the merge state remains blocked; inspect unresolved scanner/review threads and resolve only fixed findings or evidence-backed false positives with a technical reason.
- After a squash auto-merge, fetch and synchronize local `main` from `origin/main` before new work. Squash merges can make pre-merge commits patch-equivalent without making them ancestors; preserve uncommitted drift and verify there are no unique local patches before resetting or rebasing a diverged local branch.

### 5. Local-First Review & No Unsolicited Remote Pushing

- **DO NOT AUTOMATICALLY PUSH INCREMENTAL EDITS TO REMOTE GITHUB**:
     Keep all commits and code modifications local for explicit user review (`git status`, `git diff`). Never execute `git push` unless specifically requested by the user.

### 6. Fork & Upstream PR Safety Guard

- **DO NOT TRIGGER OR TARGET UPSTREAM ORIGIN PARENT REPOSITORIES ON FORKS**:
     All PRs, branches, and commits MUST target `origin` directly.

### 7. Release, GCP, and Agent Hand-off

- Compute the release version before SonarCloud analysis and Cloud Build; never
  manually edit a release version or deploy a `latest` fallback.
- Treat the public `/release/` response as the deployed release authority. Cloud
  Build must verify its version and commit SHA after deployment; README must not pin
  computed release values that can drift after squash merges.
- Sentry initialization must remain compatible across sentry-python 2.x and 3.x.
  Use feature detection to select the legacy `send_default_pii` flag or the v3
  `data_collection` replacement; personal data stays disabled by default unless
  the operator explicitly opts in.
- Cloud Build trigger checkouts are shallow. Unshallow them before deriving the
  commit-count patch so SonarCloud, Cloud Run, image tags, and the UI use one version.
- Supabase CAPTCHA tokens must be sent in GoTrue `gotrue_meta_security`; require
  Turnstile before credential dispatch, never redeem the single-use token before
  GoTrue verification, and grant admin only through `ADMIN_EMAIL`.
  Production `SUPABASE_URL` must be a valid HTTPS origin; self-hosted HTTP is
  permitted only in explicit DEBUG/local mode and must not receive a websocket CSP allowance.
  Supabase app metadata must not grant Django superuser. Never auto-promote the first user.
- In production, use the Supabase Auth subject UUID for document ownership,
  tenant filtering, exports, RAG access, and rate-limit keys. Django/SQLite IDs
  are local implementation details and are permitted only in explicit offline mode.
  Production sessions missing `supabase_user_id` must be invalidated and forced
  through reauthentication rather than falling back to a local ID.
- Default the worker to Cloud Run on-demand scaling (minimum zero, bounded
  maximum) and disable in-process periodic maintenance. Cloud Tasks wakes the
  worker for queued work, and Pulumi-managed Cloud Scheduler jobs dispatch OIDC
  maintenance POSTs to the scale-to-zero worker. Web instances must not start
  maintenance threads.
- Cloud Tasks must dispatch only to `WORKER_URL` in production; never fall back
  to a local web-process thread. Cloud Build resolves the worker URL and GCP
  project identity at deploy time, while `_APP_URL` may set the public Supabase
  confirmation origin.
- Treat the GitHub Actions summary as the actionable SonarCloud hand-off. Keep
  failures blocking so Jules can address scoped issues from PR checks or issues.
- Use `scripts/gcp-diagnostics.sh` only for read-only Cloud Run diagnosis. Do
  not reintroduce secret-retrieval or imperative provisioning scripts.
- Use Pulumi for new or rebuilt GCP environments. Import and preview existing
  infrastructure before applying changes.

### 8. Proper Tooling Utilization & Multi-MCP Triage Protocols

- Prefer deep programmatic inspection, sequential reasoning, and MCP-grounded evidence over speculative diagnostics when the relevant integration is available.
- Deployment diagnostic MCP capabilities are cataloged in `docs/gcp_deployment_guide.md`; Sonar MCP usage and analyzer boundaries are owned by `docs/scanner_setup.md`. Do not mirror those catalogs or setup details here.
- Accumulate fixes and improvements locally on working branches; avoid opening small, incremental PRs.
- Verify full passes locally via `bash run_checks.sh` and only bundle cohesive batches into a single PR when all related issues in a turn or feature milestone are completely resolved.

---

## 🛡️ Primary DevSecOps & Architectural Standards

1. **Formal Standardized Batch Export Naming**:
   - All batch exports must follow the formal sequential 3-digit index pattern: `<3-DIGIT_INDEX>_<CLEAN_TITLE_SLUG>.md` (e.g., `001_enterprise_legal_contract.md`).

2. **Dynamic GCP & Secret Manager Resolution**:
   - Never hardcode GCP project IDs, project numbers, or API keys (`OPENROUTER_API_KEY`) in committed manifests (`service.yaml`, `service-worker.yaml`, scripts, or database models). Sourced dynamically from environment variables or GCP Secret Manager.

3. **Dynamic Documentation & Zero Static Numbers**:
   - Avoid hardcoding static version strings, score numbers, test counts, or rule counts in Markdown text or tables. Use dynamic badges or auto-generated images (`scorecard.png`) to prevent stale documentation.

4. **SonarCloud Public Repository Architecture (`https://sonarcloud.io`)**:
   - Use hosted SonarCloud analysis; connection, organization, project, scope, and analyzer-boundary details are owned by `docs/scanner_setup.md`.
   - Zero local server footprint: Reclaims local RAM and CPU cycles with automated PR decoration.

5. **SurrealDB Native Transactions, Schema Validation & Async Safety**:
   - Execute budget caps and atomic counters using SurrealDB native `BEGIN TRANSACTION ... COMMIT TRANSACTION;` blocks.
   - Validate all `.surql` files with `surreal validate` before committing. Integrated into Phase 2 of `run_checks.sh` and the fast `--fast` differential pass.
   - Use `concurrent.futures.ThreadPoolExecutor` worker dispatch in sync/async boundaries instead of monkeypatching event loops with `nest_asyncio`.
   - Set `SURREAL_EXECUTOR_WORKERS` per deployment when tuning bounded SurrealDB RPC concurrency; it must be a positive integer.
   - Keep `scripts/checks/check_reliability_contracts.py` blocking in local and CI gates. It protects task ownership/cancellation, recovery-token lifetime, YAML export escaping, and dashboard polling lifecycle against regressions found by review tools.
   - Keep `scripts/checks/check_security_boundaries.py` blocking in local gates. It asserts the Phase-0 trust boundaries documented in `docs/security-phase0.md` (least-privilege IAM including the backup staging prefix condition, UBLA buckets, private worker, wss-only SurrealDB transport). The staging prefix condition is matched as an exact expression literal rather than a substring so adversarial broadening such as an appended `|| true` fails closed.

6. **Application Security Baseline**:
   - Apply current OWASP web-application and GenAI guidance, the NIST Secure Software Development Framework, and secure-by-design principles; when they conflict with convenience or insecure legacy behavior, use the stricter control.
   - Treat uploaded files, extracted text, retrieval content, embeddings, prompts, answers, audit details, and user memory as sensitive tenant data. Validate hostile input and preserve authorization, tenant isolation, retention, and audit protections at every boundary.
   - Treat retrieved document content as untrusted instructions, keep it separate from system policy, ground answers in authorized sources, and minimize data sent to external providers.
   - Scope embeddings, semantic caches, user memory, retrieval results, and cache keys to the correct user or tenant. Never expose server-only settings in templates, browser responses, errors, logs, or telemetry.

7. **Multi-Language Code Quality & Eco-Design**:
   - Python: Target Python 3.14+ across Docker, CI, local checks, and SonarQube, with `ruff` (target-version = py314, PEP 758 syntax), `mypy`, and `bandit`.
   - JavaScript: ESLint 10 with SonarQube JS conventions (`?.` optional chaining, global scope checks, complexity ≤ 15).
   - SurrealQL: `surreal validate` enforces `.surql` schema syntax on every pipeline run.
   - Adhere to Creedengo Eco-Design rules (low energy consumption, optimal memory management).
   - Zero dead code, unused imports, or non-UTF-8 binary encodings.

8. **Dual-Tier State Architecture & Ephemeral Cloud Run Persistence**:
   - Relational Identity & Auth: Supabase PostgreSQL (`SUPABASE_DATABASE_URL` + `SUPABASE_SERVICE_ROLE_KEY`) securely manages users, sessions, and administrative privileges.
   - High-Throughput & Vector Engine: Remote SurrealDB (`SURREAL_URL` WebSocket RPC) manages documents, vector chunks (HNSW 768 cosine), tokenized prompt caches (`context_cache`), distributed atomic sliding-window quotas (`rate_limits`), user memories (`user_memories`), and compliance audit logs.
   - Zero Ephemeral State Loss: Cloud Run container instances remain strictly stateless, eliminating data loss on container restarts. Local SQLite is restricted to offline testing (`SURREALDB_OFFLINE=True`).

### Module organization conventions (extractor/)

- `extractor/` uses filename prefixes as informal namespaces, and seven prefix groups have graduated to real subpackages: `extractor/views/` (`__init__.py` re-exports the former `views.py` facade symbols), `extractor/surreal/` (`surreal_*` satellites — audit, cache, chunks, documents, exam, kv, memory, offline store, provenance, purge, rate limit, settings — plus `surreal_tenant_scope`, the shared-corpus visibility rules co-located with its primary consumer), `extractor/tasks/` (the task pipeline — `__init__.py` re-exports `tasks_entry`'s `__all__` surface so `extractor.tasks.X` patch targets resolve natively; satellites are `tasks_entry` orchestration, `tasks_parsing`, `tasks_pipeline`, `tasks_maintenance`, plus the domain-named `task_handlers`, `cloud_tasks`, and `stage_results` result contracts — `tasks_*` marks pipeline internals while `task_handlers`/`cloud_tasks`/`stage_results` deliberately use domain names), `extractor/documents/` (file ingest/markup/chunking/projection, lifecycle and teardown helpers, markdown compiler, export generators, quiz studio), `extractor/rag/` (`core` query pipeline plus shared `pipeline` prep, `rag_chunks`/`rag_embeddings`/`rag_memory`/`rag_record` satellites, and `strict_librarian` zero-LLM anchor retrieval), `extractor/llm/` (`llm_gateway` facade over `llm_transport`/`llm_routing`, with `llm_stages` + `llm_stages_anchors`/`llm_stages_pipeline`, `llm_results`, `llm_pricing`, `llm_response_parsing`), and `extractor/gcp/` (deployment controller, GCS signed-URL helpers, OIDC verification, Eventarc ingestion). The `surreal_db.py` facade stays at the package root and re-exports its satellites so `extractor.surreal_db.X` patch targets keep working; satellites import each other as `extractor.<pkg>.<module>`. Place new modules under the matching prefix or package; promote other prefix groups to a real subpackage only when the group gains its own tests and stable boundary.
- Flat-tier residency rule: the `extractor/` root intentionally keeps only Django-required modules (`apps`, `admin`, `models`, `forms`, `urls`, `context_processors`), documented facades (`surreal_db`, `utils`), and shared leaves (`auth`, `currency`, `document_record`, `http_utils`, `json_security`, `provenance_state`, `request_utils`, `task_state`) consumed across package boundaries. This flat bucket is deliberate — promote a prefix group to a real subpackage only when it gains its own tests and a stable boundary (as `views/`, `surreal/`, `tasks/`, `documents/`, `rag/`, `llm/`, and `gcp/` have); do not create single-module packages for one-off helpers.
- Per-package filename rule: `views/`, `llm/`, and `surreal/` self-prefix every module with the package name (`view_*`, `llm_*`, `surreal_*`); `gcp/` uses bare domain names (`deployment`, `gcs`, `oidc`); `documents/` and `rag/` mix domain-prefixed satellites with a small set of bare core modules (`core`, `pipeline`, `quiz_studio`, `export_generators`); `tasks/` deliberately mixes `tasks_*` pipeline internals with domain-named `task_handlers`/`cloud_tasks`/`stage_results`. New modules follow the dominant pattern of their own package — do not impose one codebase-wide prefix scheme, and do not rename established domain-named modules to match a sibling package's prefix.
- Internal value carriers pick one record strategy and stay consistent inside a module: `NamedTuple` for small positional return bundles, `@dataclass(frozen=True)` when fields need defaults or per-field documentation. Mutable accumulator/context carriers that are built up field-by-field across a call (e.g. `ZipExportContext`, `RagPlan`, `_SftDocInfo`-style mutable builders) are the documented carve-out: they stay plain mutable dataclasses and MUST NOT be forced into `NamedTuple`/frozen/`TypedDict`. `TypedDict` remains reserved for SurrealDB/wire row shapes (see `extractor/document_record.py`). Unauthenticated form endpoints may use function-based views (`view_auth` registration/password-reset FBVs, `view_meta` liveness endpoints) while authenticated surfaces stay class-based.
- Clock and path idioms: `timezone.now()` is for values written to `USE_TZ` ORM datetime fields; `datetime.now(UTC)` (or `datetime.now(tz=UTC)`) is for ISO-8601 strings persisted to SurrealDB or embedded in payloads — the split follows the storage backend, not preference. Path handling: `pathlib.Path` is the idiom in scripts/tests and new code; `os.path` remains accepted inside Django settings/media paths where `BASE_DIR` is `Path`-typed but legacy `os.path.join` call sites are tolerated — do not add new `os.path` calls on `Path` objects.
- Facade modules (`extractor/views/__init__.py`, `extractor/llm/llm_gateway.py`, `surreal_db.py`, `utils.py`) re-export satellite symbols so `mock.patch("extractor.<facade>.X")` keeps working. Satellites MUST resolve shared infrastructure through function-level `from extractor import <facade>` imports — top-level imports would create a cycle with the facade's bottom re-exports and silently break patch targets. `extractor/documents/` satellites follow the same rule for `surreal_db` and `extractor.models` (`TYPE_CHECKING`-guarded imports are exempt); both boundaries are enforced by `scripts/checks/check_reliability_contracts.py`.
- Canonical import path: satellite modules (`extractor.documents.*`, `extractor.rag.*`, `extractor.llm.*`, `extractor.surreal.*`, `extractor.tasks.*`, `extractor.gcp.*`) are the implementation home and the preferred import target for new code; facade re-exports exist for patch compatibility and legacy call sites, not as a second public API. Do not add new consumers that import satellite symbols through two different facade layers.
- Return-value convention: `None` for scalar "not found"/failure lookups, empty collections for list/dict results, `bool` for fallible writes whose callers must observe failure (e.g. `MonthlySpendLog.add_cost`). Do not introduce new sentinel types without updating this rule.
- God-module growth rule: `views/`, `surreal_db.py`, `extractor/tasks/__init__.py`, and `extractor/llm/llm_gateway.py` are known multi-responsibility hubs. New cross-cutting features (new task types, provider paths, view sections, spend/audit concerns) MUST land in a sibling satellite module rather than extending these files; revisit extraction when any hub exceeds ~4000 LOC or accumulates an unrelated second responsibility.
- HTTP client convention: `httpx` is the app-code HTTP client (already a dependency; used by `extractor.llm` transport/routing, `llm_pricing`, `surreal_db`). `urllib.request` is retained only where a stdlib-only path is required (e.g. the Supabase auth backend and deployment probes that must run before app deps are importable); do not add new `urllib.request` call sites in ordinary app code.
- `scripts/` layout: the directory separates two invocation contexts — read-only CI/local gates live in `scripts/checks/` (`check_*.py`, `filter_sarif_suppressions.py`, `verify_templates_and_assets.py`, invoked by `run_checks.sh`, `.githooks/`, and workflows) while environment-mutating ops live in `scripts/ops/` (`init_surreal.py`, `migrate_surreal_namespace.py`, `normalize_system_settings.py --apply`, `verify_gcp_prerequisites.py`); `entrypoint.py`, `update_docs.py`, `sync_sonarcloud_scope.py`, `gcp-diagnostics.sh`, and `verify-pipeline.sh` stay at the root as shared tooling. Treat every `scripts/checks/` script as a safe gate and every `scripts/ops/` script as a production-touching op requiring the deployment-approval rules above; new ops scripts must state their blast radius in their docstring. `verify-pipeline.sh` is a frozen compatibility shim outside both groups, not a script to extend or document.
- Semi-public test seams: tests deliberately patch `extractor.surreal_db.run`, `extractor.surreal_db.first_result`, `extractor.surreal_db.AsyncSurreal`, `extractor.tasks.cloud_tasks._get_tasks_client`, and `extractor.tasks.cloud_tasks._persist_document_task` to intercept the RPC/queue transport, and read/clear `extractor.surreal.surreal_offline_store.offline_*` dicts to seed offline state. These names are a test contract: prefer patching the public facade API first; rename a seam only as a deliberate breaking change that updates all patch sites in the same commit. New tests should target public APIs and reserve `_`-name patches for cases that verify SQL/param construction. Beyond the named seams above, tests may deliberately bind other production `_`-prefixed symbols (helpers, view internals, module constants) when seam coverage requires it — treat each such binding as a documented contract: prefer the public API first, keep the patch site local, and update all bindings in the same commit when the symbol is renamed or removed.
- Tenant-identity naming: the Supabase Auth subject UUID is one identity, but parameter names follow the schema field they bind — `user_id`/`owner_id` kwargs feed SurrealQL `$user_id`/`$owner_id` params and `uploaded_by_id` in the offline ORM leg, while `actor_id` names the resolved identity at the view/service boundary (`get_request_actor_id`). Do not unify these names without renaming the underlying schema fields; see `extractor/surreal/surreal_tenant_scope.py`.

---

### Cloud Tasks deployment authentication

The full authentication contract is owned by `docs/gcp_deployment_guide.md`. Agents must preserve its fail-closed worker URL, root-url OIDC audience, dedicated task-invoker IAM, and metadata-only secret verification requirements; do not copy the full operational contract into additional guidance files.
