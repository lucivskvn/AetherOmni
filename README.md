# KORDA

KORDA is a secure knowledge workspace for turning document collections into searchable, grounded answers. Upload source material, follow its processing status, and retrieve answers with links back to the documents that support them.

Production delivery binds submitted source to the approved commit and deploys
both services from the same resolved image digest used for the SBOM. Fallback
manifests require the computed release, an independent queue location, and the
Supabase database secret while preserving the configured memory floors.

[![CI](https://github.com/lucivskvn/AetherOmni/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/lucivskvn/AetherOmni/actions/workflows/ci.yml)
[![Quality Gate](https://sonarcloud.io/api/project_badges/measure?project=lucivskvn_AetherOmni&metric=alert_status)](https://sonarcloud.io/summary/new_code?id=lucivskvn_AetherOmni)
[![License](https://img.shields.io/badge/License-AGPL--3.0-blue.svg)](LICENSE)

## What it does

- Ingests PDF, office documents, images, lecture/walkthrough videos, text, structured data, and ZIP batches.
- Tracks asynchronous extraction, curation, embedding, and cancellation safely.
- Provides tenant-scoped semantic search with grounded source references.
- Exports curated document bundles and dataset-ready formats.
- Applies configurable spend limits, audit logging, and production-grade authentication controls.

## How people use KORDA

1. Sign in and upload one or more source files from the dashboard.
2. Follow each document through queued, processing, completed, or failed states.
3. Open a document to review and refine its extracted content, or retry and cancel work when needed.
4. Ask a question in Semantic Spotlight Search and inspect the grounded source material returned with the answer.
5. Select documents and export a Markdown archive, SFT JSONL, SQLite FTS database, or CSV metadata summary.

The dashboard keeps document activity, monthly AI spend, processing status, and semantic search in the same workspace. Administrators additionally have access to configuration, audit history, and the deployment controller.

## Detailed use cases

### Compliance, legal, and policy research

Bring contracts, policy manuals, regulatory guidance, and internal procedures into one searchable workspace. KORDA keeps the original document relationship visible through grounded source references, so a reviewer can move from an answer back to the supporting material instead of treating generated text as the only record. Curated exports provide a portable review or archive package when a matter needs to leave the workspace.

### Research libraries and long-form source material

Researchers can ingest papers, reports, scans, notes, and structured datasets in batches, then ask focused questions across the collection. Document-level editing helps correct or enrich extracted material before it is used for retrieval. The JSONL and SQLite exports are useful when a project needs a reproducible hand-off to an offline analysis or evaluation workflow.

### Operational knowledge and incident follow-up

For runbooks, support material, post-incident notes, and architecture documents, the dashboard gives a small team a live view of what is still processing, what failed, and what can be retried. Semantic search is designed for finding relevant material quickly while retaining the references a responder needs to validate an answer.

### AI and data preparation

KORDA is useful before model evaluation or dataset curation: it transforms mixed document input into reviewed, structured output with provenance retained in the workspace. Teams can export selected documents as an SFT JSONL dataset, a full-text SQLite database, a Markdown archive, or CSV metadata rather than building separate conversion scripts for each hand-off.

## Typical workflow

| Step | What happens | What the user can do |
| --- | --- | --- |
| Upload | The dashboard validates accepted files and records the submission. | Add individual files or batches, then see them immediately in the library. |
| Process | A queued worker extracts, curates, and indexes document content. | Follow status, cancel work that is no longer needed, or retry a failed document. |
| Review | The document detail view exposes the resulting content and metadata. | Refine a document before it becomes part of a downstream export or search workflow. |
| Retrieve | Hybrid search locates relevant content and produces a grounded response. | Ask a question, read the answer, and inspect its returned source context. |
| Export | Selected content is packaged for a specific downstream use. | Download a Markdown archive, SFT JSONL, SQLite FTS database, or CSV summary. |

## Current capabilities

| Area | Available now |
| --- | --- |
| Document intake | PDF, office files, images, lecture/walkthrough videos (mp4/mov/m4v/webm with timestamped transcripts), text, JSON, CSV, spreadsheets, and recursive ZIP batches. |
| Processing | Queued worker execution with durable task identity, cancellation fencing, retry controls, and safe failure handling. |
| Knowledge retrieval | Tenant-scoped hybrid retrieval, grounded source references, and streaming answers with a safe JSON fallback. |
| Curation and export | Editable document detail views plus Markdown ZIP, SFT JSONL, SQLite FTS, and CSV exports. |
| Governance | Spend caps, immutable audit records, user-scoped data access, and administrator-only operational controls. |
| Delivery | Private Cloud Run worker, Cloud Tasks OIDC delivery, Pulumi-managed GCP resources with release-pinned image inputs, immutable image release verification, and blocking CI schema checks. |

## Current milestone

**Reliable knowledge-workspace MVP — active.** The current focus is a dependable path from authenticated upload to worker processing, grounded retrieval, and portable export. Reliability work now includes task-identity fencing, recoverable storage cleanup, user-scoped dashboard status refreshes, production-only distributed controls, and release verification before deployment.

## Roadmap and status

| Initiative | Status | Outcome |
| --- | --- | --- |
| Reliable knowledge-workspace MVP | **Active** | Complete the dependable upload, processing, retrieval, and export path before expanding collaboration features. |
| Task identity, cancellation, and recovery hardening | **Delivered** | Prevent stale or cancelled work from writing results and retain recoverable document state on storage failures. |
| User-scoped dashboard refresh and streamed search fallback | **Delivered** | Keep status views accurate and preserve usable retrieval when streaming is unavailable. |
| Saved searches and document collections | **Proposed** | Preserve recurring research views and reuse well-defined source sets. |
| Organization roles and shared workspaces | **Proposed** | Add explicit membership and role boundaries before introducing broader collaboration. |
| User-facing processing explanations | **Proposed** | Show actionable failure reasons, retry guidance, and worker progress milestones alongside each document. |
| Feedback and evaluation workflow | **Proposed** | Capture answer usefulness and citation quality against real team tasks. |
| Retention and export lifecycle controls | **Proposed** | Give administrators scheduled retention, export history, and recovery visibility without weakening deletion guarantees. |

Proposed items are intentionally not represented as shipped capabilities. Their order reflects the recommended sequence: preserve individual research workflows first, establish collaboration boundaries second, then add richer operational and evaluation tooling.

## Architecture

KORDA uses Django for the web workspace, Supabase Auth and PostgreSQL for identity, and SurrealDB for high-throughput document and vector operations. Production tenant ownership uses stable Supabase subject UUIDs; sessions missing that subject are invalidated rather than falling back to local database IDs. Cloud Tasks dispatches ingestion to a private Cloud Run worker. The production deployment uses Pulumi-managed GCP resources and immutable container images.

```text
Browser → Django workspace → Cloud Tasks → private worker
                         ↘              ↙
                     Supabase       SurrealDB
```

The browser dashboard uses complete, authenticated status snapshots with Realtime hints. This keeps the interface correct even if a transient notification is missed, while the worker remains the only production path that performs document processing.

## Local development

KORDA targets the Python version declared in `pyproject.toml` and uses Node.js for the browser test suite.

```bash
uv venv .venv
source .venv/bin/activate
uv pip install -r requirements-dev.txt
npm ci
export SURREALDB_OFFLINE=True
python manage.py migrate
python manage.py runserver
```

Enable the repository verification hooks for this checkout and use the canonical gates before committing:

```bash
git config core.hooksPath .githooks
bash run_checks.sh --fast   # documentation or chore-only changes
bash run_checks.sh          # source, workflow, deployment, or security changes
```

Scanner setup, SonarCloud scope synchronization, IDE binding, MCP constraints, Semgrep parity, and Desloppify runtime requirements are maintained in [docs/scanner_setup.md](docs/scanner_setup.md). Follow that canonical reference instead of copying scanner instructions into other documents.

For offline development, set `SURREALDB_OFFLINE=True`; this uses the local SQLite database `db.sqlite3` and does not require `DATABASE_URL` or SurrealDB credentials. Production configuration is documented in the [GCP deployment guide](docs/gcp_deployment_guide.md).

To run the full local stack (web + SurrealDB) with Docker Compose instead:

```bash
cp .env.example .env   # set SURREAL_PASS and DJANGO_SECRET_KEY
docker compose up --build
```

The compose stack mirrors the production architecture: `DJANGO_DEBUG=True` is set on the web service so the unencrypted ws-scheme SurrealDB transport is permitted locally, and port `8080` is bound to localhost only.

## Quality and security

Run the complete local gate before committing source, UI, workflow, or infrastructure changes:

```bash
bash run_checks.sh
```

`bash run_checks.sh` is the local lint, type, test, and security gate. Required local scanners must fail closed when unavailable; a skipped tool does not count as a pass. Scanner configuration, hosted-analysis scope, parity constraints, and analyzer limitations are maintained in [docs/scanner_setup.md](docs/scanner_setup.md). GitHub Actions adds Dependency Review, CodeQL, filtered Semgrep SARIF, and zizmor; Cloud Build validates required secrets and infrastructure, then requires commit-scoped passing SonarCloud, CodeQL, and Semgrep results before deployment. Production images receive an SPDX SBOM generated with pinned non-root Syft in a dedicated writable SBOM directory and attached to the same resolved Artifact Registry digest.

Report suspected vulnerabilities privately through the process in [SECURITY.md](SECURITY.md). Production Cloud Run startup rejects `DJANGO_DEBUG=True`, and production SurrealDB connections require encrypted `wss://` transport; unencrypted connections remain limited to explicit local development. Client-IP resolution trusts forwarded headers only from explicit `TRUSTED_PROXY_CIDRS`; Cloud Run limits direct-peer forwarding trust to the platform link-local ingress range through deployment configuration rather than treating every private-network peer as a proxy; custom internal proxy topologies must declare narrower explicit CIDRs. Persisted CSRF origins are likewise limited to validated bare HTTPS origins, including when older database rows are read. Production Turnstile tokens are forwarded to Supabase GoTrue as the sole CAPTCHA verifier because Cloudflare tokens are single-use; Django must never redeem them before dispatch. Extra deployment origins default empty, must be exact deployment-owned entries, and must not use registerable shared-service wildcards.

## Contributing

Keep changes focused, preserve tenant boundaries and task-identity fencing, and run the relevant verification gate. For GCP changes, use the existing Pulumi project and preview infrastructure changes before applying them. Keep Pulumi's `gcp:region` provider setting separate from resource placement (`resource_region` or `GCP_REGION`), and configure the Cloud Tasks queue's region separately through `queue_region` and `GCP_QUEUE_LOCATION`. Preserve each existing resource's default or explicit provider association and Artifact Registry cleanup policies during targeted state reconciliation.

## Cloud Tasks deployment authentication

The worker dispatch and OIDC authentication contract is documented in the [GCP deployment guide](docs/gcp_deployment_guide.md#cloud-tasks-deployment-authentication).

## License

KORDA is licensed under [AGPL-3.0](LICENSE).
