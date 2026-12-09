---
name: aetheromni-delivery
description: Safely deliver, diagnose, or plan AetherOmni changes across local checks, GitHub Actions, SonarCloud, Supabase Auth, Cloud Build, Cloud Run, release versions, and Sentry/Pulumi delivery. Use for any AetherOmni implementation, CI failure, security finding, deployment, production incident, or roadmap task.
---

# AetherOmni Delivery

Use the repository root as the working directory. Read `AGENTS.md` first; it
is the cross-agent source of truth.

## Delivery flow

1. Inspect the worktree and relevant code before editing. Preserve unrelated changes.
2. Run `bash run_checks.sh --fast` for documentation/chore-only work; run
   `bash run_checks.sh` for source, workflow, deployment, or security changes.
3. Keep commits local unless the user explicitly authorizes a push. Target
   `origin`, never an upstream parent. When instructed to create a PR, run
   `gh pr create --title "<title>" --body "<summary>"` and then enable
   auto-merge separately with `gh pr merge --auto --squash --delete-branch`.
   Native auto-merge does not repair a `BEHIND` branch; use the explicit
   reviewed update path in `AGENTS.md` when strict status checks stall it.
4. On GitHub, treat the Actions summary as the agent hand-off: resolve the
   failing job and logs before changing code. Sonar failures must be visible as
   a failed check, not only in the Sonar dashboard.
5. Before declaring auto-merge ready, inspect the merge state beyond green
   checks. Required conversation resolution can block merging; audit unresolved
   scanner/review threads and resolve only fixed findings or evidence-backed
   false positives.
6. After a squash auto-merge, fetch `origin` and synchronize local `main`
   before new work. Pre-squash branch commits may be patch-equivalent without
   being ancestors; preserve uncommitted drift and verify that no unique local
   patches exist before resetting or rebasing a diverged branch.
7. Compute the release version before Sonar analysis and Cloud Build. Do not
   manually edit the release version or restore a `latest` deployment fallback.
8. Diagnose Cloud Run with `bash scripts/gcp-diagnostics.sh --service all`.
   It is read-only; never retrieve or print secret values.

## Security and platform boundaries

- Use Supabase for interactive authentication. Verify OAuth, session,
  redirect, and CSRF changes with focused tests plus the full gate.
- Keep application credentials in GCP Secret Manager. Do not add credentials to
  `.env` examples, GitHub Actions output, logs, or tracked manifests.
- Use Pulumi for any new or rebuilt GCP environment. Import and preview first;
  do not replace live Cloud Run or Secret Manager resources with an imperative
  script.
- Sentry release observability correlates production issues and deployments
  with the computed release version, keeping personal data disabled by default and DSN stored in Secret Manager.

## Scanner and analysis boundaries

Apply `docs/scanner_setup.md` as the canonical scanner reference. Do not mirror its setup, authentication, parity, or analyzer-boundary rules here.

## MVP priority

Prioritize functional login, safe document processing, reproducible releases,
actionable CI/security findings, and production observability before enterprise
RBAC, graph RAG, or autonomous agents.

## MCP Triage & Diagnostic Tooling

Use available MCP servers for grounded diagnostics when they match the task. The deployment diagnostic catalog is owned by `docs/gcp_deployment_guide.md`; Sonar MCP operation is owned by `docs/scanner_setup.md`. Do not mirror those catalogs here.
