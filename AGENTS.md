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
same resolved image digest used for the SBOM.

`run_checks.sh` is the canonical local verification entrypoint. The legacy
`scripts/verify-pipeline.sh` is a compatibility wrapper only and must not fetch,
pull, stash, perform remote scans, or deploy.

GitHub Actions use an explicit supported Ubuntu LTS runner label so image
migrations are reviewed. CI installs a pinned SurrealDB CLI and treats
`surreal validate` as a blocking check; a missing validator must fail the job.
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
- Keep document records when physical-file deletion fails, report the failure, and allow retry. Apply the additive document schema and Django migration before enabling task identity enforcement.
- Deployment scaling mutations require a superuser and target only `WORKER_SERVICE_NAME`; never substitute `WEB_SERVICE_NAME` after lookup failure. Grant task deletion on the application queue through Pulumi before rollout.
- Keep the Cloud Run worker private: deploy it with `--no-allow-unauthenticated` and invoke it only through Cloud Tasks OIDC. Production deployment must require `SUPABASE_DATABASE_URL`; SQLite is offline-only.
- The runtime service account needs `roles/run.viewer` only to read the configured worker for the superuser deployment controller; retain least privilege and do not grant editor/admin roles.
- XLSX ingestion must enforce parser-specific archive, worksheet, row, cell, and rendered-output budgets; generic upload and ZIP limits alone are insufficient.
- Reliability gates must deny production work when a distributed rate-limit backend is unavailable or returns an indeterminate result. Private document deduplication is tenant-only; shared reuse requires an explicitly modeled public corpus. The web console must never render credential inputs for deployment-managed secrets.
- In production, SurrealDB is the sole deletion-spend accounting authority; the Django `pre_delete` ledger signal is restricted to explicit offline mode so a mirrored row cannot double-count a document.
- Production `SURREAL_URL` must use encrypted `wss://` transport. Unencrypted WebSocket and HTTP-to-WebSocket normalization are restricted to debug/offline environments.
- Dashboard RAG uses the authenticated SSE endpoint when readable streams are available, renders streamed tokens as text, and falls back to the sanitized JSON response when streaming is unavailable.
- Use `scripts/normalize_system_settings.py` as a dry-run preflight for persisted settings drift; `--apply` requires reviewed deployment approval, must never print setting values, must verify its postconditions, and must purge retired `openrouter_api_key` data before the corresponding schema release.
- Preserve the Cloud Run memory floor in Pulumi, declarative service manifests, and Cloud Build deploy flags after a memory-exhaustion incident. Local and Actions gates must also assert Supabase CAPTCHA forwarding, configured email confirmation, and `ADMIN_EMAIL`-only administrative authority.
- Document retry/requeue paths must preserve a pending `reembed` marker and enqueue only the re-embed task; routing edited documents through full re-extraction would destroy unsaved `refined_markdown` changes. Non-task chunk mutations are fenced on document existence so deleted documents never leave orphaned chunks.
- SurrealDB backups stream to a staging GCS object and are server-side copied to the final backup name only after a complete non-empty export; failed exports must delete staging and never occupy the final name.
- Anchor persistence supersedes prior-version anchors for the same owner and doc slug inside the write transaction, and crystal grounding replaces `grounded_in` edges atomically on re-synthesis so stale or superseded anchors cannot remain reachable.
- Export generation holds a single-flight lock before consuming the rate-limit slot so busy rejections do not burn quota, and SFT JSONL output enforces the serialized byte budget including line framing.
- Supabase auth failures must distinguish IdP outages (HTTP 5xx, network errors) from invalid credentials in user-facing messaging; Django user email uniqueness is enforced by a partial unique index on `LOWER(email)` and duplicate rows are merged onto the lowest-pk account by migration.
- Offline audit persistence is the Django ORM leg only; SurrealDB audit writes are skipped in offline mode rather than producing swallowed failures.

### 1. Shift-Left Local Verification FIRST (Multi-Language Stack & Dual Git Hooks)

- **MANDATORY BEFORE CREATING ANY PULL REQUEST OR COMMITTING CODE**:
  - **Pre-Commit Gatekeeper Hook**: Local commits are enforced by `.githooks/pre-commit` (with `core.hooksPath=.githooks`), which runs Sonar secrets scanning followed by `bash run_checks.sh --fast`. This differential gate checks modified files with Ruff AST formatting/linting, ESLint, strict Sonar-aligned YAML linting, Hadolint Dockerfile audits, markdownlint, SurrealQL validation, Bandit, Semgrep, AST-Grep regex rules, Python Cognitive Complexity (scripts/check_code_quality.py <= 15), and ShellCheck where applicable. The AST-Grep rules block recurring regex complexity and backtracking findings before a push; new suppressions require a precise rule ID, with Semgrep and SonarQube suppressions also requiring a reason.
  - **Pre-Push Gatekeeper Hook**: Local pushes are enforced by `.githooks/pre-push` (with `core.hooksPath=.githooks`), running Sonar secrets scanning followed by the full verification suite across Python (`ruff`, `mypy`, `bandit`), JavaScript (`eslint`), YAML (`yamllint`), Docker (`hadolint`), SurrealQL (`surreal validate`), and AST pattern rules (`ast-grep`).
  - **Full Suite Run**: Execute `bash run_checks.sh` locally for the complete verification pass. Required linters, type checks, and security scanners must fail closed when missing; a skipped tool is not a passing gate. Shell pipeline failures must propagate so log capture cannot mask a failed check.
  - **Runtime Alignment**: Create the local environment with the interpreter declared by `pyproject.toml` and install `requirements-dev.txt`; `run_checks.sh` rejects an incompatible interpreter rather than silently producing incompatible results.
  - **Dependency Manifest Contract**: `uv.lock` is the dependency source of truth and `requirements.txt` is its `uv export --frozen --no-dev` output consumed by the Docker image and pip-audit. Dependabot uses the `uv` ecosystem; its pull requests may edit the generated `requirements.txt` export without updating `uv.lock`, so remediate them by first updating any exact `pyproject.toml` constraint, then running `uv lock --upgrade-package <name>` and regenerating the export (`uv export --frozen --no-dev --format requirements-txt -o requirements.txt`) before merge. `run_checks.sh` and CI fail when the export drifts from the committed file, and also verify every `requirements-dev.txt` pin against `uv export --frozen --extra dev`.
  - **Active Linters & Auto-Fixers**: Ensure active auto-fixers (`markdownlint --fix`, `yamllint`, `ruff check --fix`, `ruff format`) are executed so document formatting, JS/Python code standards, and YAML schemas are automatically corrected.
- You MUST ensure the verification suite passes cleanly with **0 Blocker / High Security Vulnerabilities** and **0 Complexity Errors** BEFORE creating or opening a Pull Request.

### 2. Mandatory Automatic Documentation & Steering Synchronization

- **STRICT NON-STALE CONTINUITY MANDATE**:
  - Whenever linters, cognitive complexity rules, Python/JS versions, workflow steps, or architecture patterns are added or modified, you MUST **automatically update all steering and project documents** (`AGENTS.md`, `.cursorrules`, `.github/copilot-instructions.md`, `README.md`, and `docs/gcp_deployment_guide.md`) in the **exact same session/turn**.
  - **Zero Stale Information Policy**: Never hardcode specific numbers — test counts, rule counts, score values, or tool version strings — in documentation. Use dynamic badges and auto-generated images (`scorecard.png`) instead.

### 3. Desloppify Codebase Health & Sensor Audit

- Run `desloppify scan` to audit structural complexity, responsibility cohesion, dependency cycles, duplicate logic, and code health metrics.
- Use the generated `docs/scorecard.png` as the source of truth for the health target and status. Use the runtime declared by `pyproject.toml` and the digest-pinned `Dockerfile` image.
- Never hardcode Desloppify scores in Markdown — always reference the dynamic `docs/scorecard.png` badge image.

### 4. Automated Cloud SAST & Quality Gate (SonarCloud & Semgrep)

- Once `run_checks.sh` passes locally and the user approves remote pushing, push to `origin main` or open a PR.
- The 2-phase GitHub Actions pipeline will automatically trigger:
     1. Pre-Scan Validation — blocking Hadolint + shell script syntax check
     2. Shift-Left Security — runs Ruff, ESLint, strict Sonar-aligned YAML linting, AST-Grep regex rules, Semgrep, Bandit, and tests with coverage.
  - GitHub-managed CodeQL and the SonarCloud GitHub integration publish code-scanning findings. CI publishes blocking Semgrep SARIF findings, while Dependency Review rejects newly introduced moderate-or-higher vulnerable dependencies on pull requests.
  - SonarCloud Automatic Analysis reads `.sonarcloud.properties`, not `sonar-project.properties`; keep its Python version and test scope aligned with the runtime and test layout.
  - CI blocks on zizmor GitHub Actions security findings. OpenSSF Scorecard publishes scheduled, advisory supply-chain posture findings to GitHub code scanning.
  - Workflow-security scanners must check out the repository before auditing it so an empty runner workspace cannot produce a false failure.
  - Cloud Build steps that source computed metadata must use Kaniko's BusyBox-enabled debug image pinned by immutable digest; the standard executor image has no shell. Use a registry-backed Kaniko cache and bounded image, filesystem, and push retries.
  - Cloud Build may construct the immutable image in parallel, but it must wait for the successful GitHub SonarCloud check on the exact commit SHA before either Cloud Run deployment. Manual builds must provide a previously verified commit SHA.
  - Cloud Build must resolve an image digest once, generate an SPDX SBOM with pinned open-source Syft against that digest, and attach it to the same Artifact Registry version. Use Syft's BusyBox-enabled non-root image and `/busybox/sh` with a dedicated writable SBOM directory; the default image is shell-less. Do not enable billed Artifact Analysis scanning solely to generate SBOMs.
  - Before building, Cloud Build must verify every required Secret Manager secret, including `SUPABASE_DATABASE_URL`; before deployment, it must verify the Pulumi-managed media bucket, dedicated runtime service account, and that account's `roles/storage.objectAdmin` binding. These checks are blocking and must use the same dynamic project-derived names as Pulumi.
  - Keep CI security scanners such as Semgrep in an isolated virtual environment when their dependency graph differs from the application runtime; install application checks from the committed `uv.lock` and keep the scan blocking.
  - Pin every GitHub Action to a full commit SHA, retaining the reviewed release tag only as an adjacent comment.

### 4.1 Native GitHub Auto-Merge & PR Creation Protocol

- The repository is configured with `allow_auto_merge = true` and `allow_update_branch = true` alongside strict required status checks (`required_status_checks.strict = true`).
- The auto-sync workflow must set `GH_REPO` to the current repository before invoking `gh`, compare each PR base SHA with its target branch, and fail visibly on refresh, conflict, or auto-merge errors. A green lifecycle job is evidence that it acted, not merely that its shell script exited.
- When the user commands opening a Pull Request, use the GitHub CLI with `--auto --squash --delete-branch`:

  ```bash
  gh pr create --title "<type>(<scope>): <description>" --body "<summary>" --auto --squash --delete-branch
  ```

- GitHub will automatically keep the PR branch synchronized with `main` and execute the squash-merge as soon as all checks pass.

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
- Cloud Build trigger checkouts are shallow. Unshallow them before deriving the
  commit-count patch so SonarCloud, Cloud Run, image tags, and the UI use one version.
- Supabase CAPTCHA tokens must be sent in GoTrue `gotrue_meta_security`; require
  Turnstile before credential dispatch and grant admin only through `ADMIN_EMAIL`.
  Supabase app metadata must not grant Django superuser. Never auto-promote the first user.
- In production, use the Supabase Auth subject UUID for document ownership,
  tenant filtering, exports, RAG access, and rate-limit keys. Django/SQLite IDs
  are local implementation details and are permitted only in explicit offline mode.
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
- Public GitHub repositories run native SonarCloud analysis across all pull requests
  and branch pushes, providing live PR decoration and quality gate evaluation.
- Use `scripts/gcp-diagnostics.sh` only for read-only Cloud Run diagnosis. Do
  not reintroduce secret-retrieval or imperative provisioning scripts.
- Use Pulumi for new or rebuilt GCP environments. Import and preview existing
  infrastructure before applying changes.

### 8. Proper Tooling Utilization & Multi-MCP Triage Protocols

- **Mandatory Tooling & Multi-MCP Integration for Fast Triage**:
  - **Sequential Thinking MCP (`sequential-thinking`)**: Leverage structured step-by-step reasoning for complex architectural refactoring, root-cause analysis of subtle bugs, multi-variable dependency resolution, and deep verification planning.
  - **SonarQube / SonarCloud MCP (`sonarqube`)**: Proactively query live quality gate status, rule violations, cognitive complexity hotspots, and security findings (`search_sonar_issues_in_projects`, `get_project_quality_gate_status`, `show_security_hotspot`, `analyze_code_snippet`) during investigation and verification turns.
  - **Google Cloud Logging & Monitoring MCP (`google-cloud-logging`, `google-cloud-monitoring`, `cloudrun`)**: Triage Cloud Run deployment health, container logs, worker queue execution traces, and performance metric timeseries (`list_log_entries`, `get_service_log`, `list_timeseries`) directly without manual console lookup.
  - **Composio Automation MCP (`remote-composio`)**: Inspect real-time production error traces, Sentry issues, alert workflows, and third-party integrations across managed cloud toolkits (`COMPOSIO_SEARCH_TOOLS`, `COMPOSIO_MULTI_EXECUTE_TOOL`).
  - **Chrome DevTools MCP (`chrome-devtools-mcp`)**: Audit UI/UX regressions, Lighthouse Core Web Vitals, accessibility tree standards (`a11y-debugging`), browser console errors (`list_console_messages`), and network payload bottlenecks (`list_network_requests`).
  - **Google Developer Knowledge MCP (`google-developer-knowledge`)**: Fetch authoritative documentation and architecture guidelines for Cloud Run, IAM keyless authentication, and Vertex AI integrations.
  - Always prioritize deep programmatic inspection, sequential reasoning, and MCP-grounded evidence over speculative diagnostics.
- **Batch PR & Local Verification Policy**:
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
   - Target Host: `https://sonarcloud.io` (Organization: `lucivskvn`, Project: `lucivskvn_AetherOmni`).
   - Zero local server footprint: Reclaims local RAM and CPU cycles with automated PR decoration.

5. **SurrealDB Native Transactions, Schema Validation & Async Safety**:
   - Execute budget caps and atomic counters using SurrealDB native `BEGIN TRANSACTION ... COMMIT TRANSACTION;` blocks.
   - Validate all `.surql` files with `surreal validate` before committing. Integrated into Phase 2 of `run_checks.sh` and the fast `--fast` differential pass.

- Use `concurrent.futures.ThreadPoolExecutor` worker dispatch in sync/async boundaries instead of monkeypatching event loops with `nest_asyncio`.
- Set `SURREAL_EXECUTOR_WORKERS` per deployment when tuning bounded SurrealDB RPC concurrency; it must be a positive integer.
- Keep `scripts/check_reliability_contracts.py` blocking in local and CI gates. It protects task ownership/cancellation, recovery-token lifetime, YAML export escaping, and dashboard polling lifecycle against regressions found by review tools.
- Keep `scripts/check_security_boundaries.py` blocking in local gates. It asserts the Phase-0 trust boundaries documented in `docs/security-phase0.md` (least-privilege IAM, UBLA buckets, private worker, wss-only SurrealDB transport).

### Module organization conventions (extractor/)

- `extractor/` uses filename prefixes as informal namespaces, and six prefix groups have graduated to real subpackages: `extractor/views/` (`__init__.py` re-exports the former `views.py` facade symbols), `extractor/surreal/` (all `surreal_*` satellites — audit, cache, chunks, documents, exam, kv, memory, offline store, provenance, rate limit, settings), `extractor/tasks/` (the task pipeline — `__init__.py` IS the former `tasks.py` orchestrator so `extractor.tasks.X` patch targets resolve natively; satellites are `task_state`, `task_handlers`, `tasks_parsing`, `tasks_pipeline`, `tasks_maintenance`, `cloud_tasks`), `extractor/documents/` (file ingest/markup/chunking/projection/record, compiler, export generators, quiz studio), `extractor/rag/` (`core` query pipeline plus shared `pipeline` prep and `rag_chunks`/`rag_embeddings`/`rag_memory` satellites), and `extractor/llm/` (`llm_gateway` facade over `llm_transport`/`llm_routing`, with `llm_stages`, `llm_pricing`, `llm_response_parsing`). The `surreal_db.py` facade stays at the package root and re-exports its satellites so `extractor.surreal_db.X` patch targets keep working; satellites import each other as `extractor.<pkg>.<module>`. Place new modules under the matching prefix or package; promote other prefix groups to a real subpackage only when the group gains its own tests and stable boundary.
- Facade modules (`extractor/views/__init__.py`, `extractor/llm/llm_gateway.py`, `surreal_db.py`, `utils.py`) re-export satellite symbols so `mock.patch("extractor.<facade>.X")` keeps working. Satellites MUST resolve shared infrastructure through function-level `from extractor import <facade>` imports — top-level imports would create a cycle with the facade's bottom re-exports and silently break patch targets.
- Canonical import path: satellite modules (`extractor.documents.*`, `extractor.rag.*`, `extractor.llm.*`, `extractor.surreal.*`, `extractor.tasks.*`) are the implementation home and the preferred import target for new code; facade re-exports exist for patch compatibility and legacy call sites, not as a second public API. Do not add new consumers that import satellite symbols through two different facade layers.
- Return-value convention: `None` for scalar "not found"/failure lookups, empty collections for list/dict results, `bool` for fallible writes whose callers must observe failure (e.g. `MonthlySpendLog.add_cost`). Do not introduce new sentinel types without updating this rule.
- God-module growth rule: `views/`, `surreal_db.py`, `extractor/tasks/__init__.py`, and `extractor/llm/llm_gateway.py` are known multi-responsibility hubs. New cross-cutting features (new task types, provider paths, view sections, spend/audit concerns) MUST land in a sibling satellite module rather than extending these files; revisit extraction when any hub exceeds ~4000 LOC or accumulates an unrelated second responsibility.
- HTTP client convention: `httpx` is the app-code HTTP client (already a dependency; used by `extractor.llm` transport/routing, `llm_pricing`, `surreal_db`). `urllib.request` is retained only where a stdlib-only path is required (e.g. the Supabase auth backend and deployment probes that must run before app deps are importable); do not add new `urllib.request` call sites in ordinary app code.
- `scripts/` layout: the directory intentionally mixes two invocation contexts in one flat namespace — read-only CI/local gates (`check_*.py`, `verify_*.py`, invoked by `run_checks.sh`, `.githooks/`, and workflows) versus environment-mutating ops (`init_surreal.py`, `migrate_surreal_namespace.py`, `normalize_system_settings.py --apply`, `entrypoint.py`, `update_docs.py`, `gcp-diagnostics.sh`, `verify-pipeline.sh`). Treat every `check_*`/`verify_*` script as a safe gate and every other script as a production-touching op requiring the deployment-approval rules above; new ops scripts must state their blast radius in their docstring.
- Semi-public test seams: tests deliberately patch `extractor.surreal_db.run`, `extractor.surreal_db.first_result`, `extractor.surreal_db.AsyncSurreal`, `extractor.tasks.cloud_tasks._get_tasks_client`, and `extractor.tasks.cloud_tasks._persist_document_task` to intercept the RPC/queue transport, and read/clear `extractor.surreal.surreal_offline_store.offline_*` dicts to seed offline state. These names are a test contract: prefer patching the public facade API first; rename a seam only as a deliberate breaking change that updates all patch sites in the same commit. New tests should target public APIs and reserve `_`-name patches for cases that verify SQL/param construction.
- Tenant-identity naming: the Supabase Auth subject UUID is one identity, but parameter names follow the schema field they bind — `user_id`/`owner_id` kwargs feed SurrealQL `$user_id`/`$owner_id` params and `uploaded_by_id` in the offline ORM leg, while `actor_id` names the resolved identity at the view/service boundary (`get_request_actor_id`). Do not unify these names without renaming the underlying schema fields; see `extractor/tenant_scope.py`.

1. **Multi-Language Code Quality & Eco-Design**:
   - Python: Target Python 3.14+ across Docker, CI, local checks, and SonarQube, with `ruff` (target-version = py314, PEP 758 syntax), `mypy`, and `bandit`.
   - JavaScript: ESLint 10 with SonarQube JS conventions (`?.` optional chaining, global scope checks, complexity ≤ 15).
   - SurrealQL: `surreal validate` enforces `.surql` schema syntax on every pipeline run.
   - Adhere to Creedengo Eco-Design rules (low energy consumption, optimal memory management).
   - Zero dead code, unused imports, or non-UTF-8 binary encodings.

2. **Dual-Tier State Architecture & Ephemeral Cloud Run Persistence**:
   - Relational Identity & Auth: Supabase PostgreSQL (`SUPABASE_DATABASE_URL` + `SUPABASE_SERVICE_ROLE_KEY`) securely manages users, sessions, and administrative privileges.
   - High-Throughput & Vector Engine: Remote SurrealDB (`SURREAL_URL` WebSocket RPC) manages documents, vector chunks (HNSW 768 cosine), tokenized prompt caches (`context_cache`), distributed atomic sliding-window quotas (`rate_limits`), user memories (`user_memories`), and compliance audit logs.
   - Zero Ephemeral State Loss: Cloud Run container instances remain strictly stateless, eliminating data loss on container restarts. Local SQLite is restricted to offline testing (`SURREALDB_OFFLINE=True`).

---

## 📋 Standardized AI Agent Prompt & Steering Template

When issuing tasks to AI coding assistants (Antigravity, Jules, Codex, Claude, Kiro), use the following standardized prompt template:

```text
As an AI coding assistant, execute the requested task following these strict repository rules:
1. Shift-Left Local Verification FIRST: Execute `bash run_checks.sh` for source code changes
   (runs Python ruff/mypy/bandit, JS eslint, YAML yamllint, Hadolint, surreal validate),
   or `bash run_checks.sh --fast` for documentation/chore edits.
2. Automatic Documentation Sync: Automatically update all steering docs (AGENTS.md,
   .cursorrules, copilot-instructions.md, README.md, docs/gcp_deployment_guide.md) whenever
   linter configurations, runtime rules, or architectural decisions change.
3. Local-First Review: Keep all commits and code modifications strictly local on the working
   branch. NEVER execute `git push` unless explicitly commanded by the user.
4. Desloppify Health & Security: Use `docs/scorecard.png` for current health and security status
   and the canonical project configuration for the runtime. Never hardcode scores in documentation.
5. Active Linters & Auto-Fixers: Ensure `markdownlint --fix`, `yamllint`, `npx eslint`,
   `ruff check --fix`, `ruff format`, and `surreal validate` are actively executed across all
   files without exception.
6. Dynamic Documentation: Avoid static version/score numbers in Markdown text or tables;
   use dynamic scorecard images (scorecard.png) and badges.
   Release versions must be computed as MAJOR.MINOR.PATCH before SonarCloud analysis and deployment.
7. Standardized Model & Auth Naming: Use configurable two-tier Vertex routing (`GEMINI_MODEL_LITE` / `GEMINI_MODEL_PRO`, configured canonically in `extractor/llm/` and `infra/gcp/` manifests). Refer to Vertex AI Vision, GCP Secret Manager, and Supabase Auth Platform (Supabase Cloud).
```

<!-- sonar:begin:codex-secrets-on-read -->
## SonarQube secrets scanning for files protocol

Before reading any file in this workspace, scan it for secrets with the deterministic scanner:

```bash
sonar analyze secrets <path/to/file>
```

If the command reports that the file contains a secret, **do not read the file**. Instead:

1. Inform the user that the file appears to contain a secret or credential and that reading it would expose the value in chat history, logs, and any downstream telemetry.
2. Advise them to rotate the leaked credential at its source of truth and remove it from the file.
3. Do not proceed with the original request until the secret has been removed.
<!-- sonar:end:codex-secrets-on-read -->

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
