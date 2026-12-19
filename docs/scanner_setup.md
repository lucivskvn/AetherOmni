# Scanner setup and analysis boundaries

This is the canonical scanner reference for AetherOmni. `AGENTS.md` defines cross-agent policy, while this document owns the detailed SonarCloud, Semgrep, and Desloppify setup. Other documentation must link here rather than mirroring these instructions.

## Local verification and hooks

- `run_checks.sh` is the canonical local verification entrypoint. Required scanners must fail closed when unavailable; a skipped tool is not a pass.
- Enable the repository hooks per checkout with `git config core.hooksPath .githooks`. The hooks combine Sonar secrets scanning with the repository gate; do not replace them with generic `sonar integrate git` hooks.
- Run `sonar analyze secrets <file>` before reading local configuration or hook files. If a scanner reports a credential, do not read or echo that file; rotate the credential and remove the secret before continuing.
- Test fixtures must not contain password-shaped literals. Generate per-test credentials instead; when a scanner flags an existing fixture, remove the literal and disposition the dashboard incident rather than relying on a false-positive label alone.
- Resolve scanner or review conversations only after verifying that the finding is fixed or is an evidence-backed false positive. Record the technical reason in the thread; never suppress a rule merely to make a gate green.
- `scripts/checks/check_json_parse_hygiene.py` inventory-enforces the depth-budget contract: direct `json.loads`/`json.load` calls outside budget-guarded modules must carry a justification in the check's registry, and stale registry entries fail closed. Attacker-influenced payloads — request bodies, uploaded documents, LLM output shaped by document content — must parse through `extractor.json_security` helpers because CPython's JSON failure depth depends on the process C-stack size. Standalone deployables that vendor the lexer (currently `infra/hardstop/main.py`) must re-vendor the canonical state-machine shape rather than fork it: the canonical floors depth at zero so unmatched closers cannot mint negative-depth headroom for over-budget payloads, and drifted copies lose that property silently.
- `scripts/checks/check_index_hygiene.py` fails when the git index contains symlinks, dependency-environment content (`node_modules`, `.venv`, `__pycache__`), compiled artifacts, or secret-shaped filenames; exceptions require a justified entry in the check's allowlist registry. Per-entry classification lives in `_entry_failures` so the scan loop stays flat as new hygiene classes are added.
- `scripts/checks/check_infra_runtime_grammar.py` blocks infra components whose syntax exceeds their deployment target's feature grammar: repo-wide tooling targets the newest interpreter, so modern-only syntax otherwise reaches older runtimes undetected. The `RUNTIME_TARGETS` registry inside the script maps component directories to their `(major, minor)` runtime grammars; when a component's deployment runtime changes or a component is added/renamed, update the registry in the same change — the check fails closed on missing directories and stale registrations.
- `scripts/checks/verify_templates_and_assets.py` pins the strict-CSP inline-script inventory: every inline script block outside the single sanctioned base.html pre-paint theme bootstrap fails the gate, and the bootstrap's exact bytes must sha256-match `PRE_PAINT_THEME_SCRIPT_HASH` in `core/middleware.py` — drift in either direction fails closed so whitespace edits can never silently disable theme initialization under the strict policy. Script-tag scanning is case-insensitive because HTML tag matching is case-insensitive per spec, and closing-tag matching tolerates whitespace (`</script >`) per the HTML tokenizer: neither an uppercase `<SCRIPT>` variant, a whitespace/attribute-padded close tag (`</script foo="bar">` is a valid script end per the HTML tokenizer), nor a decoy `data-src` attribute that merely contains the substring `src` can evade the inventory (mutation-tested end to end). Extraction is a linear scan rather than a regex — super-linear backtracking over pathological markup cannot stall the gate — and malformed structure fails closed: unterminated or boundary-broken blocks count as inline content because a browser would treat the remainder of the page as script too. Scanning is ASCII-folded (str.lower() is not length-preserving — U+0130 expands — which would misalign offsets), delimiter-strict per the HTML tokenizer, quote-aware inside open tags so `src` tokens in attribute *values* cannot masquerade as external references, and comment-aware so commented-out decoy opens cannot swallow real scripts. The walk is tokenizer-aligned rather than substring-based: foreign open and end tags are consumed quote-aware, so attribute text can neither hide real opens behind quoted `<!--` decoys nor counterfeit phantom opens from `<script`/`<style` sequences inside attribute values (both confusion classes validated by CodeRabbit review and pinned in extractor/tests/scripts/test_verify_templates_scanner.py); a `<` not followed by a tag letter is literal text per the HTML tokenizer. Inventory coverage spans every rendered template tree — extractor/templates plus the root templates/ overrides (admin login) — while asset/SRI reference checks stay scoped to the app tree because admin templates reference Django's own package statics. An unterminated open tag also fails closed (its remainder counts as inline content unless the tag is obviously external) because browser error-correction around broken tags is not something a gate can model safely. The same checker enforces the style-element inventory: every `<style>` element anywhere in the templates tree fails the gate (zero exceptions — unlike the pre-paint bootstrap there is no pre-paint styling need a same-origin stylesheet cannot serve), with matching scanner discipline so uppercase variants, `<stylex` non-elements, and comment-region phantoms are all classified correctly. This is what licenses `style-src-elem` to be strict in the CSP. The same checker additionally enforces the style-attribute inventory: any inline style attribute anywhere in the template trees fails the gate (scanning quote-blanked tag text, so `style=` inside attribute *values* cannot counterfeit an attribute, while conditional-attribute template constructs still convict because the attribute name is never inside quotes; the attribute-name boundary excludes attribute-name characters rather than requiring whitespace, so `%}style=` abutting template syntax cannot evade), and any cssText assignment or setAttribute('style') write in static/js fails the gate because CSP3 gates those APIs on style-src-attr while explicitly exempting property-level CSSOM (el.style.x = ...). This is what licenses `style-src-attr 'none'` — the strictest possible posture — with dynamic styling confined to the spec-exempt property-level channel. Scanner internals are decomposed into per-state handlers (quoted-region, template-construct, bare-step) so no single walk function exceeds the SonarCloud cognitive-complexity gate; edits to scan semantics must additionally be verified byte-exact against the pre-edit implementation across the real template corpus, because conviction matrices validate verdicts only — a mis-consumed construct terminator can corrupt the scan text (phantom or dropped characters) while verdicts stay accidentally correct, a failure class now also pinned by golden byte-exactness tests in the scanner suite.
- `scripts/checks/check_docs_sync.py` — diff-scoped continuity-mandate enforcement in the fast gate: changes (including deletions) to workflow steps, hooks, scanner configuration, `.sonarcloud.properties`, or `run_checks.sh` fail unless an `AGENTS.md` or `docs/scanner_setup.md` update rides in the same diff. Test fixtures and documentation files never trigger; the full suite does not re-run it because there is no meaningful diff scope there.
- Coverage data files are isolated per `run_checks.sh` invocation under the run's private temporary directory (`COVERAGE_FILE`); concurrent suites in the same worktree can no longer sweep each other's parallel data into the wrong combine step, and combine failures are surfaced rather than swallowed.

## SonarCloud connection and analysis scope

- This repository uses SonarCloud organization `esbpcs` and project `lucivskvn_AetherOmni`.
- Use a user token held in the Sonar CLI keychain. Never copy tokens into shell startup files or reuse tokens across servers.
- If a stale process exports another server or token, invoke `env -u SONARQUBE_CLI_TOKEN -u SONARQUBE_CLI_SERVER sonar` and confirm `sonar auth status` before relying on results.
- Reauthenticate the CLI against the required server with the browser flow when the active connection is missing or points elsewhere:

  ```bash
  env -u SONARQUBE_CLI_TOKEN -u SONARQUBE_CLI_SERVER sonar auth login --server https://sonarcloud.io --org esbpcs
  ```

  Complete the provider sign-in personally; agents must not request, print, or inspect the token stored by the operating-system keychain.
- Keep `.vscode/settings.json` bound to SonarCloud connection ID `esbpcs` and project `lucivskvn_AetherOmni`. Create the matching IDE connection in user settings or secure storage; never commit its token or bind this repository to a self-hosted server.
- Keep `.sonar-config.json` committed as the shared CLI/IDE project binding. It names only the project key, root path, SonarCloud EU region, and organization; it must never contain a token. Validate binding discovery with `sonar link list --path .` after changing it.
- SonarCloud Automatic Analysis reads `.sonarcloud.properties`, not `sonar-project.properties`. It covers default-branch pushes and pull requests, does not analyze arbitrary non-PR feature branches, and does not import coverage reports.
- `.sonarcloud.properties` supports simple paths only. Wildcard scope and duplication settings belong in SonarCloud project settings and are synchronized from `sonar-project.properties` with:

  ```bash
  python3 scripts/sync_sonarcloud_scope.py --apply
  ```

  Omit `--apply` for a read-only drift check. Keep exclusions limited to generated or runtime artifacts rather than hiding source, migrations, workflows, scripts, or infrastructure.
- The sync script uses the authenticated Sonar CLI as an API proxy by default and verifies that the active connection is SonarCloud before reading or writing settings; it never asks the CLI to print the token. `SONARCLOUD_TOKEN` is only for ephemeral non-interactive use and must never be written to startup files or printed.
- SonarCloud quality gates and issue lists describe the analyzed remote revision. They do not certify an unpushed worktree, and a passing quality gate is not proof that all existing issues are absent.
- Protected branches must require both SonarCloud GitHub checks: `SonarCloud` confirms that hosted analysis completed, while `SonarCloud Code Analysis` carries the quality-gate result. Requiring only the completion check allows blocker-rated new code to merge.
- Without a Vortex entitlement, `sonar analyze` provides local secrets detection but not local project code analysis. Do not treat a successful exit as a clean code scan; use the GitHub SonarCloud integration for authoritative code analysis.

## Sonar MCP operation

- Do not run `sonar integrate devin --non-interactive` as a repository setup step. That mode accepts every offered component, while the generated MCP entry runs `sonar run mcp` without explicit read-only or project arguments. The current CLI launcher also starts the unversioned `sonarsource/sonarqube-mcp` image with `--pull=always`, so it does not satisfy this repository's immutable-container or project-isolation requirements.
- Enable the Sonar MCP only when it is configured read-only, pinned by immutable image digest, and bound explicitly to `lucivskvn_AetherOmni`. Do not mount a workspace or infer a project key in a long-lived global server; use project search when the intended project is uncertain rather than guessing.
- The Devin secrets-detection hooks are separate from the MCP and Vortex components. If global Devin hooks are desired, install them interactively after SonarCloud authentication and explicitly decline components that do not satisfy this section.
- Use the MCP for read-only project, issue, hotspot, measure, branch, pull-request, and quality-gate retrieval. Do not assume issue-transition, mutation, or write tools are available.
- Use `branch` for branch-based analysis and `pullRequest` only for a SonarCloud pull-request key; never pass a Git branch name to a pull-request parameter.
- Remote results reflect completed server analysis and can lag local edits. Do not use them to verify a just-created local fix before a remote analysis exists, and treat snippet or single-file analysis as advisory rather than a substitute for hosted analysis or `run_checks.sh`.

## Semgrep

- The canonical Semgrep gate is the configured scan in `run_checks.sh`; CI installs its pinned version in an isolated environment. `run_checks.sh` derives that pin from `.github/workflows/ci.yml` and fails before scanning when the local `semgrep` executable version differs. Repair local drift with `uv tool install --force 'semgrep==<ci-version>'` rather than scanning with a mismatched parser; tool-version drift is not evidence of a code regression. The CI pin must fully parse the repository's active Python grammar, including PEP 758 exception syntax in Python 3.14-targeted code, before its result is treated as authoritative.
- For a local version-parity smoke test, derive the CI version from `.github/workflows/ci.yml` and run:

  ```bash
  uv tool run --from 'semgrep==<version>' semgrep scan --config=auto --error <files>
  ```

- Do not combine `--metrics=off` with `--config=auto` for versions that reject it; use metrics disabling only with explicit rule sources.
- A scanner that partially parses Python source produces a false-passing security gate. `scripts/checks/filter_sarif_suppressions.py` fails the workflow when SARIF reports unparsed Python files; expected Django-template parse noise is not treated as Python coverage loss. The filter accepts only input/output paths named `semgrep.sarif` beneath the project checkout or system temporary root, canonicalizes them, and rejects symlink or outside-root escapes before rewriting SARIF. Write scan output to that sanctioned location rather than weakening path validation.
- The template inline-handler gate strips `<script>` blocks before scanning so JavaScript source cannot false-positive as handler attributes. The strip is imperative open/close scanning rather than a single non-greedy regex — the regex form is super-linear under backtracking once the end tag tolerates whitespace — and the close match must tolerate HTML5 end-tag whitespace (`</script >`), which browsers honor when closing the element. Unterminated blocks are left in place because over-scanning is the safe direction for this gate.
- GitHub code scanning does not honor SARIF `suppressions` as dismissal authority. Before upload, CI removes only results that Semgrep itself marked as suppressed in source; unsuppressed results remain blocking. Do not bypass that filter or upload the raw SARIF.
- Semgrep Pro cross-file scans require `semgrep install-semgrep-pro` and a single directory target. Their rule behavior differs from OSS-only and CI scans, so report Pro results separately rather than claiming CI parity.

## Other analyzer parity

- `run_checks.sh` also derives the pinned ast-grep and SurrealDB CLI versions from `.github/workflows/ci.yml` before their respective scans. Treat mismatches as local setup drift and align the tool with the workflow pin rather than accepting a false-passing or non-comparable result.
- YAML linting runs in two passes locally and in the CI Shift-Left gate: a strict default-rules pass over `bandit.yaml` and `docker-compose.yml`, then a relaxed pass (line length 180; document-start, comments, truthy, and indentation rules disabled) over `docker-compose.yml`, `bandit.yaml`, and the remaining configuration YAML — every `.github/workflows/*.yml`, `.github/dependabot.yml`, `.markdownlint.json`, `sgconfig.yml`, `.agents/rules/no-eval.yml`, the `infra/gcp` manifests, `infra/gcp/cloudbuild.yaml`, and `infra/pulumi/esc/korda-base.yaml`. `run_checks.sh` phase 2 and the CI step lint the same file set; `run_checks.sh` remains the canonical reference for the rule configuration rather than duplicating it here.
- AST-grep rewrite fixes must preserve JavaScript regex literals and replacement semantics. The `js-prefer-replaceall` rewrite therefore emits `replaceAll(/pattern/g, ...)`, not a stringified pattern; HTML entity escaping chains are excluded because their ordered sanitization is governed separately. `js-no-duplicate-char-class` is a disabled tombstone because generic ast-grep patterns cannot evaluate duplicate characters inside regex character classes without producing false positives.
- Use the CI workflow as the source of truth for those pins. Do not hardcode the current versions in documentation; repair commands must substitute the version reported by the gate.

## Desloppify

- Install or repair Desloppify in an isolated `uv` tool environment using the project interpreter and Pillow:

  ```bash
  uv tool install --force --python "$PWD/.venv/bin/python" --with pillow desloppify
  ```

- Use the explicit tracked scorecard path for every scan rather than depending on ignored machine-local `.desloppify` configuration:

  ```bash
  desloppify scan --badge-path docs/scorecard.png
  ```

  A scan that writes only the default root-level `scorecard.png` is not setup-complete because that artifact is ignored and is not the tracked project badge.
- Never hardcode Desloppify scores in Markdown; use the generated `docs/scorecard.png` artifact.
- Do not force a fresh scan or reset plan state without explicit user authorization because those operations reset plan-cycle state.
