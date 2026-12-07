---
name: desloppify
description: Run or triage Desloppify health scans for AetherOmni when the user explicitly asks for codebase health, technical debt, cleanup planning, or scorecard work. Preserve repository verification and local-first delivery rules.
---

# Desloppify

Read `AGENTS.md` first. It is authoritative and overrides any generic scanner
workflow, especially the prohibition on pushing without explicit user approval.

## Operating rules

- Use the repository root as the scan target for this coherent Python project.
- Apply `docs/scanner_setup.md` for the isolated runtime, scorecard-generation
  requirement, and prohibition on unauthorized state resets.
- Treat scan scores and issue counts as tool output. Do not hardcode them in
  Markdown; use `docs/scorecard.png` as the dynamic project artifact.

## Workflow

1. Inspect the current worktree and preserve unrelated changes.
2. Run `desloppify scan --badge-path docs/scorecard.png` and then `desloppify status`.
3. Run `desloppify next` before choosing work; use its queue ordering rather
   than substituting ad-hoc prioritization.
4. Distinguish mechanical findings, subjective review items, stale assessments,
   skips, and wontfix debt before changing code.
5. Implement only user-approved remediation. Keep commits local unless the
   user explicitly authorizes a push.
6. Verify documentation or chore-only changes with `bash run_checks.sh --fast`
   and source, workflow, deployment, or security changes with `bash run_checks.sh`.
7. After a scan, confirm `docs/scorecard.png` was regenerated before reporting
   setup or scorecard readiness.

## Reporting

Report the scan's own current values without turning them into permanent
documentation. Separate true-positive findings from stale, subjective,
out-of-scope, skipped, and wontfix items. Never hide or suppress findings merely
to improve a score.
