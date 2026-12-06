# Scanner setup and analysis boundaries

This is the canonical scanner reference for AetherOmni. `AGENTS.md` defines cross-agent policy, while this document owns the detailed SonarCloud, Semgrep, and Desloppify setup. Other documentation must link here rather than mirroring these instructions.

## Local verification and hooks

- `run_checks.sh` is the canonical local verification entrypoint. Required scanners must fail closed when unavailable; a skipped tool is not a pass.
- Enable the repository hooks per checkout with `git config core.hooksPath .githooks`. The hooks combine Sonar secrets scanning with the repository gate; do not replace them with generic `sonar integrate git` hooks.
- Run `sonar analyze secrets <file>` before reading local configuration or hook files. If a scanner reports a credential, do not read or echo that file; rotate the credential and remove the secret before continuing.

## SonarCloud connection and analysis scope

- This repository uses SonarCloud organization `esbpcs` and project `lucivskvn_AetherOmni`.
- Use a user token held in the Sonar CLI keychain. Never copy tokens into shell startup files or reuse tokens across servers.
- If a stale process exports another server or token, invoke `env -u SONARQUBE_CLI_TOKEN -u SONARQUBE_CLI_SERVER sonar` and confirm `sonar auth status` before relying on results.
- Keep `.vscode/settings.json` bound to SonarCloud connection ID `esbpcs` and project `lucivskvn_AetherOmni`. Create the matching IDE connection in user settings or secure storage; never commit its token or bind this repository to a self-hosted server.
- SonarCloud Automatic Analysis reads `.sonarcloud.properties`, not `sonar-project.properties`. It covers default-branch pushes and pull requests, does not analyze arbitrary non-PR feature branches, and does not import coverage reports.
- `.sonarcloud.properties` supports simple paths only. Wildcard scope and duplication settings belong in SonarCloud project settings and are synchronized from `sonar-project.properties` with:

  ```bash
  python3 scripts/sync_sonarcloud_scope.py --apply
  ```

  Omit `--apply` for a read-only drift check. Keep exclusions limited to generated or runtime artifacts rather than hiding source, migrations, workflows, scripts, or infrastructure.
- The sync script reads the Sonar CLI keychain by default. `SONARCLOUD_TOKEN` is only for ephemeral non-interactive use and must never be written to startup files or printed.
- SonarCloud quality gates and issue lists describe the analyzed remote revision. They do not certify an unpushed worktree, and a passing quality gate is not proof that all existing issues are absent.
- Without a Vortex entitlement, `sonar analyze` provides local secrets detection but not local project code analysis. Do not treat a successful exit as a clean code scan; use the GitHub SonarCloud integration for authoritative code analysis.

## Sonar MCP operation

- Configure the Sonar MCP server read-only and pin its container image by immutable digest. The CLI-generated launcher currently pulls a floating image tag, so do not treat it as supply-chain pinned.
- Do not mount a workspace or infer a project key in the long-lived global server. Pass project keys explicitly so one session cannot contaminate another project.
- Use the MCP for issue, hotspot, measure, and quality-gate retrieval. Do not assume issue-transition or write tools are available.

## Semgrep

- The canonical Semgrep gate is the configured scan in `run_checks.sh`; CI installs its pinned version in an isolated environment.
- For a local version-parity smoke test, derive the CI version from `.github/workflows/ci.yml` and run:

  ```bash
  uv tool run --from 'semgrep==<version>' semgrep scan --config=auto --error <files>
  ```

- Do not combine `--metrics=off` with `--config=auto` for versions that reject it; use metrics disabling only with explicit rule sources.
- A scanner that partially parses Python source produces a false-passing security gate. `scripts/filter_sarif_suppressions.py` fails the workflow when SARIF reports unparsed Python files; expected Django-template parse noise is not treated as Python coverage loss.
- GitHub code scanning does not honor SARIF `suppressions` as dismissal authority. Before upload, CI removes only results that Semgrep itself marked as suppressed in source; unsuppressed results remain blocking. Do not bypass that filter or upload the raw SARIF.
- Semgrep Pro cross-file scans require `semgrep install-semgrep-pro` and a single directory target. Their rule behavior differs from OSS-only and CI scans, so report Pro results separately rather than claiming CI parity.

## Desloppify

- Install or repair Desloppify in its isolated Python runtime with the project interpreter and Pillow so `docs/scorecard.png` can be generated. A scan that fails to write the scorecard is not setup-complete.
- Never hardcode Desloppify scores in Markdown; use the generated `docs/scorecard.png` artifact.
- Do not force a fresh scan or reset plan state without explicit user authorization because those operations reset plan-cycle state.
