#!/bin/bash

# Ensure virtual env is active safely before setting set -e
if [[ -d ".venv" ]] && [[ -z "${VIRTUAL_ENV:-}" ]]; then
    # shellcheck disable=SC1091  # .venv is optional and not available at static analysis time
    source .venv/bin/activate || true
fi

set -euo pipefail

# Parse optional arguments
AUTOFIX=false
DOCS_ONLY=false
for arg in "$@"; do
    if [[ "$arg" == "--fix" ]] || [[ "$arg" == "--autofix" ]]; then
        AUTOFIX=true
    fi
    if [[ "$arg" == "--docs" ]] || [[ "$arg" == "--docs-only" ]] || [[ "$arg" == "--fast" ]]; then
        DOCS_ONLY=true
    fi
done

# ANSI styling colors
GREEN='\033[0;32m'
RED='\033[0;31m'
YELLOW='\033[1;33m'
CYAN='\033[0;36m'
NC='\033[0;m'

PYTHON_BIN="${PYTHON_BIN:-}"
if [[ -z "$PYTHON_BIN" ]]; then
    for PYTHON_CANDIDATE in .venv/bin/python3.14 .venv/bin/python3 .venv/bin/python python3.14 python3; do
        if [[ "$PYTHON_CANDIDATE" == */* ]]; then
            PYTHON_RESOLVED="$PYTHON_CANDIDATE"
        else
            PYTHON_RESOLVED="$(command -v "$PYTHON_CANDIDATE" 2>/dev/null || true)"
        fi
        if [[ -n "$PYTHON_RESOLVED" && -x "$PYTHON_RESOLVED" ]] && \
            "$PYTHON_RESOLVED" -c 'import sys; raise SystemExit(sys.version_info < (3, 14))' &> /dev/null; then
            PYTHON_BIN="$PYTHON_RESOLVED"
            break
        fi
    done
fi

if [[ -z "$PYTHON_BIN" ]] || ! "$PYTHON_BIN" -c 'import sys; raise SystemExit(sys.version_info < (3, 14))'; then
    echo -e "${RED}✗ Python 3.14 or newer is required. Recreate .venv with Python 3.14 and install requirements-dev.txt.${NC}" >&2
    exit 1
fi

echo -e "${YELLOW}[Bytecode] Validating Python syntax & compilation across codebase...${NC}"
"$PYTHON_BIN" -m compileall -q core extractor scripts infra/pulumi manage.py
echo -e "${GREEN}✓ Python bytecode compiled cleanly with 0 syntax errors.${NC}"

echo -e "${YELLOW}[Reliability Contracts] Verifying task, recovery, export, and polling controls...${NC}"
"$PYTHON_BIN" scripts/checks/check_reliability_contracts.py

echo -e "${YELLOW}[Security Boundaries] Verifying Phase-0 IAM, bucket, and transport controls...${NC}"
"$PYTHON_BIN" scripts/checks/check_security_boundaries.py

echo -e "${YELLOW}[Runtime Grammar] Verifying infra components parse under their deployment-target grammars...${NC}"
"$PYTHON_BIN" scripts/checks/check_infra_runtime_grammar.py

echo -e "${YELLOW}[JSON Parse Hygiene] Verifying depth-budget enforcement on direct JSON parsing...${NC}"
"$PYTHON_BIN" scripts/checks/check_json_parse_hygiene.py

echo -e "${YELLOW}[Index Hygiene] Verifying no symlinks, dependency content, or secret-shaped files are tracked...${NC}"
"$PYTHON_BIN" scripts/checks/check_index_hygiene.py

APP_VERSION=$("$PYTHON_BIN" scripts/update_docs.py --print-version 2>/dev/null || echo "0.0.0")

echo -e "${CYAN}======================================================================${NC}"
echo -e "${CYAN} 🚀 KORDA Pre-Production Quality & DevSecOps Verification Suite        ${NC}"
echo -e "${CYAN}    Release Version: ${APP_VERSION}                                         ${NC}"
echo -e "${CYAN}    Automated Fix Mode: ${AUTOFIX}                                       ${NC}"
echo -e "${CYAN}======================================================================${NC}"

export DJANGO_SECRET_KEY="${DJANGO_SECRET_KEY:-local-verification-only-dummy-key}"

# Session-scoped temp directory — cleaned up on exit regardless of success/failure.
# Used by the test-output capture step to avoid /tmp/ path collisions.
TMPDIR_AET=$(mktemp -d)
# Failure attribution (audit round 14 GATE-F2): under set -e a bare phase
# failure aborts the suite with no marker identifying the phase — round-13's
# lane-D mypy failures died silently twice. The ERR trap fires before exit and
# names the line; EXIT still owns TMPDIR cleanup. Deliberately no errtrace:
# tolerated-failure contexts (|| guards, conditionals) would print spurious
# banners while the suite continues.
trap 'echo -e "${RED}✗ run_checks.sh FAILED at line ${LINENO} (exit $?) — the phase above is the failure point${NC}" >&2' ERR
trap 'rm -rf "$TMPDIR_AET"' EXIT

# Ensure SurrealDB CLI is in PATH (installed via https://install.surrealdb.com)
if [[ -d "${HOME}/.surrealdb" ]]; then
    export PATH="${HOME}/.surrealdb:${PATH}"
fi

# Hooks wiring visibility (audit round 14 GATE-F6): .githooks/ only executes when
# core.hooksPath is configured, and nothing else in the repo verifies it — a
# fresh clone otherwise runs zero local gates with no signal. Warning only:
# run_checks.sh is itself the verification logic, so it must stay runnable
# regardless (CI never has the hooks path set).
HOOKS_PATH=$(git config core.hooksPath 2>/dev/null || true)
if [[ "$HOOKS_PATH" != ".githooks" ]]; then
    echo -e "${YELLOW}⚠ git core.hooksPath is not '.githooks' — pre-commit/pre-push hooks will not run in this clone.${NC}" >&2
    echo -e "${YELLOW}  Wire them with: git config core.hooksPath .githooks${NC}" >&2
fi

verify_semgrep_ci_parity() {
    local ci_requirement ci_version local_version
    if ! command -v semgrep &> /dev/null; then
        echo -e "${RED}✗ Semgrep is required for static application security analysis.${NC}" >&2
        exit 1
    fi
    ci_requirement=$(grep -Eo 'semgrep==[0-9]+\.[0-9]+\.[0-9]+' .github/workflows/ci.yml | head -n 1 || true)
    if [[ -z "$ci_requirement" ]]; then
        echo -e "${RED}✗ Could not derive the pinned CI Semgrep version from .github/workflows/ci.yml.${NC}" >&2
        exit 1
    fi
    ci_version="${ci_requirement#semgrep==}"
    local_version=$(semgrep --version 2>/dev/null | tail -n 1)
    if [[ "$local_version" != "$ci_version" ]]; then
        echo -e "${RED}✗ Local Semgrep $local_version does not match the pinned CI version $ci_version.${NC}" >&2
        echo "  Align it with: uv tool install --force 'semgrep==$ci_version'" >&2
        exit 1
    fi
}

verify_ast_grep_ci_parity() {
    local ci_requirement ci_version local_version
    if ! command -v ast-grep &> /dev/null; then
        echo -e "${RED}✗ ast-grep is required for repository pattern checks.${NC}" >&2
        exit 1
    fi
    ci_requirement=$(grep -Eo '@ast-grep/cli@[0-9]+\.[0-9]+\.[0-9]+' .github/workflows/ci.yml | head -n 1 || true)
    if [[ -z "$ci_requirement" ]]; then
        echo -e "${RED}✗ Could not derive the pinned CI ast-grep version from .github/workflows/ci.yml.${NC}" >&2
        exit 1
    fi
    ci_version="${ci_requirement##*@}"
    local_version=$(ast-grep --version 2>/dev/null | awk 'NR == 1 {print $2}')
    if [[ "$local_version" != "$ci_version" ]]; then
        echo -e "${RED}✗ Local ast-grep $local_version does not match the pinned CI version $ci_version.${NC}" >&2
        echo "  Align it with: npm install -g --ignore-scripts '@ast-grep/cli@$ci_version'" >&2
        exit 1
    fi
}

verify_surreal_ci_parity() {
    local ci_version local_version
    if ! command -v surreal &> /dev/null || ! surreal version &> /dev/null; then
        echo -e "${RED}✗ SurrealDB CLI is required for SurrealQL validation.${NC}" >&2
        exit 1
    fi
    ci_version=$(grep -Eo 'download\.surrealdb\.com/v[0-9]+\.[0-9]+\.[0-9]+' .github/workflows/ci.yml | head -n 1 | sed 's|.*/v||')
    if [[ -z "$ci_version" ]]; then
        echo -e "${RED}✗ Could not derive the pinned CI SurrealDB version from .github/workflows/ci.yml.${NC}" >&2
        exit 1
    fi
    local_version=$(surreal version 2>/dev/null | awk 'NR == 1 {print $1}')
    if [[ "$local_version" != "$ci_version" ]]; then
        echo -e "${RED}✗ Local SurrealDB CLI $local_version does not match the pinned CI version $ci_version.${NC}" >&2
        echo "  Align it with the pinned SurrealDB artifact in .github/workflows/ci.yml." >&2
        exit 1
    fi
}

if [[ "$DOCS_ONLY" != true ]]; then
    for REQUIRED_TOOL in markdownlint yamllint hadolint shellcheck ast-grep semgrep; do
        if ! command -v "$REQUIRED_TOOL" &> /dev/null; then
            echo -e "${RED}✗ Required verification tool '$REQUIRED_TOOL' is not installed or not on PATH.${NC}" >&2
            exit 1
        fi
    done
    if ! "$PYTHON_BIN" -m mypy --version &> /dev/null \
        && ! command -v mypy &> /dev/null; then
        echo -e "${RED}✗ mypy is required for static type checking.${NC}" >&2
        exit 1
    fi
    verify_semgrep_ci_parity
    verify_ast_grep_ci_parity
    verify_surreal_ci_parity
fi

if [[ "$DOCS_ONLY" = true ]]; then
    echo -e "\n${CYAN}⚡ Executing Fast Differential Verification Pass (Targeting Changed Files Only)...${NC}"
    
    # Identify changed or staged files against HEAD
    CHANGED_FILES=$({ git diff --name-only --diff-filter=ACMR HEAD; git ls-files --others --exclude-standard; } | sort -u)
    
    if [[ -z "$CHANGED_FILES" ]]; then
        echo -e "${GREEN}✓ No changed files detected in working tree. Skipping differential scan.${NC}"
        exit 0
    fi

    # Filter changed markdown files
    echo -e "${YELLOW}[Docs Sync] Verifying workflow/scanner changes carry canonical documentation updates...${NC}"
    # Deletions count as workflow/scanner changes for the documentation mandate
    # (the linting input above correctly excludes them because the files no longer exist).
    { git diff --name-only --diff-filter=ACMRD HEAD; git ls-files --others --exclude-standard; } | sort -u | "$PYTHON_BIN" scripts/checks/check_docs_sync.py || exit 1

    CHANGED_MD=$(echo "$CHANGED_FILES" | grep -E '\.(md|markdown)$' || true)
    if [[ -n "$CHANGED_MD" ]]; then
        if ! command -v markdownlint &> /dev/null; then
            echo -e "${RED}✗ markdownlint is required for changed Markdown files.${NC}" >&2
            exit 1
        fi
        echo -e "${YELLOW}[Diff Audit] Scanning changed Markdown files...${NC}"
        # shellcheck disable=SC2086  # intentional word-splitting: CHANGED_MD holds space-separated filenames
        markdownlint --fix $CHANGED_MD 2>/dev/null || true
        # shellcheck disable=SC2086
        markdownlint $CHANGED_MD || exit 1
        echo -e "${GREEN}✓ Changed Markdown files verified cleanly.${NC}"
    fi

    # Filter changed YAML files
    CHANGED_YAML=$(echo "$CHANGED_FILES" | grep -E '\.(yml|yaml)$' || true)
    if [[ -n "$CHANGED_YAML" ]]; then
        if ! command -v yamllint &> /dev/null; then
            echo -e "${RED}✗ yamllint is required for changed YAML files.${NC}" >&2
            exit 1
        fi
        echo -e "${YELLOW}[Diff Audit] Scanning changed YAML files...${NC}"
        # shellcheck disable=SC2086  # intentional word-splitting: CHANGED_YAML holds space-separated filenames
        yamllint -d "{extends: default, rules: {line-length: {max: 180}, document-start: disable, comments: disable, truthy: disable, indentation: disable}}" $CHANGED_YAML
        echo -e "${GREEN}✓ Changed YAML structures verified cleanly.${NC}"
    fi

    if [[ -n "$CHANGED_YAML" ]]; then
        for SONAR_YAML_FILE in bandit.yaml docker-compose.yml; do
            if echo "$CHANGED_YAML" | grep -Fxq "$SONAR_YAML_FILE"; then
                yamllint "$SONAR_YAML_FILE"
            fi
        done
    fi

    # Filter changed Python files
    CHANGED_PY=$(echo "$CHANGED_FILES" | grep -E '\.py$' || true)
    if [[ -n "$CHANGED_PY" ]]; then
        if ! "$PYTHON_BIN" -m ruff --version &> /dev/null; then
            echo -e "${RED}✗ Ruff is required for changed Python files but is not installed.${NC}" >&2
            exit 1
        fi
        echo -e "${YELLOW}[Diff Audit] Scanning changed Python files with Ruff AST & Django Linters...${NC}"
        # shellcheck disable=SC2086  # intentional word-splitting: CHANGED_PY holds space-separated filenames
        "$PYTHON_BIN" -m ruff check $CHANGED_PY
        # shellcheck disable=SC2086
        "$PYTHON_BIN" -m ruff format --check $CHANGED_PY
        echo -e "${GREEN}✓ Changed Python files verified cleanly.${NC}"
    fi

    echo -e "${YELLOW}[Diff Audit] Validating new static-analysis suppressions...${NC}"
    "$PYTHON_BIN" scripts/checks/check_suppressions.py

    # Vendored third-party bundles (static/vendor/) are byte-pinned against
    # upstream SRI digests and must not be scanned as first-party source:
    # first-party security/style rules are noise on minified library code, and
    # semgrep bypasses .semgrepignore for explicitly passed target files.
    CHANGED_SAST=$(echo "$CHANGED_FILES" | grep -E '\.(py|js|html|ya?ml)$' | grep -v '^static/vendor/' || true)
    if [[ -n "$CHANGED_SAST" ]]; then
        verify_ast_grep_ci_parity
        verify_semgrep_ci_parity
        echo -e "${YELLOW}[Diff Audit] Running Semgrep and AST-Grep security rules on changed files...${NC}"
        # shellcheck disable=SC2086  # intentional word-splitting: CHANGED_SAST holds space-separated filenames
        semgrep scan --config=auto --quiet --error $CHANGED_SAST
        # shellcheck disable=SC2086  # intentional word-splitting: CHANGED_SAST holds space-separated filenames
        AST_STATUS=0
        # shellcheck disable=SC2086  # intentional word-splitting: CHANGED_SAST holds space-separated filenames
        AST_OUTPUT=$(ast-grep scan --color never $CHANGED_SAST 2>&1) || AST_STATUS=$?
        AST_ERRORS=$(echo "$AST_OUTPUT" | grep -c '^error' || true)
        # ast-grep exits 0 even with findings but non-zero on execution failure
        # (broken config exit 8) — inspect the status explicitly: under set -e
        # an unguarded failure would die silently, and a zero-error output
        # parse alone would masquerade a crashed scan as a clean one (GATE-F3).
        if [[ "$AST_STATUS" -ne 0 ]]; then
            echo "$AST_OUTPUT" >&2
            echo -e "${RED}✗ AST-Grep scan failed to execute (exit $AST_STATUS) — refusing to treat a non-scan as a clean scan.${NC}" >&2
            exit 1
        fi
        if [[ "$AST_ERRORS" -gt 0 ]]; then
            echo "$AST_OUTPUT" >&2
            echo -e "${RED}✗ AST-Grep found $AST_ERRORS security or policy error(s).${NC}" >&2
            exit 1
        fi
    fi

    if [[ -n "$CHANGED_PY" ]]; then
        echo -e "${YELLOW}[Diff Audit] Running Bandit on changed Python files...${NC}"
        # shellcheck disable=SC2086  # intentional word-splitting: CHANGED_PY holds space-separated filenames
        "$PYTHON_BIN" -m bandit -c bandit.yaml $CHANGED_PY
        echo -e "${YELLOW}[Diff Audit] Running Cognitive Complexity & Literal Quality gate on changed Python files...${NC}"
        # shellcheck disable=SC2086
        "$PYTHON_BIN" scripts/checks/check_code_quality.py $CHANGED_PY || exit 1
        echo -e "${GREEN}✓ Changed Python files satisfy Cognitive Complexity <=15 and literal deduplication.${NC}"
    fi

    CHANGED_DOCKER=$(echo "$CHANGED_FILES" | grep -E '(^|/)Dockerfile' || true)
    if [[ -n "$CHANGED_DOCKER" ]]; then
        if ! command -v hadolint &> /dev/null; then
            echo -e "${RED}✗ Hadolint is required for changed Dockerfiles.${NC}" >&2
            exit 1
        fi
        echo -e "${YELLOW}[Diff Audit] Running Hadolint on changed Dockerfiles...${NC}"
        # shellcheck disable=SC2086
        hadolint $CHANGED_DOCKER || exit 1
        echo -e "${GREEN}✓ Changed Dockerfile standards verified cleanly.${NC}"
    fi

    CHANGED_SHELL=$(echo "$CHANGED_FILES" | grep -E '(^|/)[^/]+\.sh$' || true)
    if [[ -n "$CHANGED_SHELL" ]]; then
        if ! command -v shellcheck &> /dev/null; then
            echo -e "${RED}✗ ShellCheck is required for changed shell scripts.${NC}" >&2
            exit 1
        fi
        echo -e "${YELLOW}[Diff Audit] Running ShellCheck on changed shell scripts...${NC}"
        # shellcheck disable=SC2086  # intentional word-splitting: CHANGED_SHELL holds space-separated filenames
        shellcheck $CHANGED_SHELL
    fi

    # Perform fast Django system integrity & template check if Python or HTML files changed
    CHANGED_TEMPLATES=$(echo "$CHANGED_FILES" | grep -E '\.(py|html|js|css)$' || true)
    if [[ -n "$CHANGED_TEMPLATES" ]]; then
        echo -e "${YELLOW}[Diff Audit] Verifying Django System Integrity & Template Configuration...${NC}"
        SURREALDB_OFFLINE=True DATABASE_URL=sqlite:///db.sqlite3 \
            "$PYTHON_BIN" manage.py check --deploy --fail-level=ERROR || exit 1
        "$PYTHON_BIN" scripts/checks/verify_templates_and_assets.py || exit 1
        echo -e "${GREEN}✓ Django system check & template asset integrity passed cleanly (0 errors).${NC}"
    fi

    # Filter changed SurrealQL files
    CHANGED_SURQL=$(echo "$CHANGED_FILES" | grep -E '\.surql$' || true)
    if [[ -n "$CHANGED_SURQL" ]]; then
        verify_surreal_ci_parity
        echo -e "${YELLOW}[Diff Audit] Validating changed SurrealQL files...${NC}"
        # shellcheck disable=SC2086  # intentional word-splitting: CHANGED_SURQL holds space-separated filenames
        surreal validate $CHANGED_SURQL 2>&1 || exit 1
        echo -e "${GREEN}✓ Changed SurrealQL files validated cleanly.${NC}"
    fi

    # Filter changed JS files
    CHANGED_JS=$(echo "$CHANGED_FILES" | grep -E '\.js$' || true)
    if [[ -n "$CHANGED_JS" ]]; then
        if [[ -x "./node_modules/.bin/eslint" ]]; then
            echo -e "${YELLOW}[Diff Audit] Scanning changed JS files with local ESLint...${NC}"
            # shellcheck disable=SC2086  # intentional word-splitting: CHANGED_JS holds space-separated filenames
            ./node_modules/.bin/eslint --no-warn-ignored --max-warnings 0 $CHANGED_JS
            echo -e "${GREEN}✓ Changed JavaScript files verified cleanly.${NC}"
        elif command -v npx &> /dev/null; then
            echo -e "${YELLOW}[Diff Audit] Scanning changed JS files with ESLint...${NC}"
            # shellcheck disable=SC2086
            npx --no-install eslint --no-warn-ignored --max-warnings 0 $CHANGED_JS || ./node_modules/.bin/eslint --no-warn-ignored --max-warnings 0 $CHANGED_JS
            echo -e "${GREEN}✓ Changed JavaScript files verified cleanly.${NC}"
        else
            echo -e "${RED}✗ Changed JavaScript files detected but eslint was not found in PATH or node_modules!${NC}" >&2
            exit 1
        fi

        echo -e "${YELLOW}[Diff Audit] Running JavaScript unit tests (Vitest)...${NC}"
        if [[ -x "./node_modules/.bin/vitest" ]]; then
            ./node_modules/.bin/vitest run
        elif command -v npm &> /dev/null; then
            npm test
        else
            echo -e "${RED}✗ Changed JavaScript files detected but no JS test runner (vitest/npm) is available.${NC}" >&2
            exit 1
        fi
        echo -e "${GREEN}✓ JavaScript unit tests passed cleanly.${NC}"
    fi

    "$PYTHON_BIN" scripts/update_docs.py || exit 1
    echo -e "${GREEN}======================================================================${NC}"
    echo -e "${GREEN} ✅ DIFFERENTIAL FAST VERIFICATION PASSED CLEANLY!                  ${NC}"
    echo -e "${GREEN}======================================================================${NC}"
    exit 0
fi

# ── AUTOMATED CORRECTION & FORMATTING PASS ────────────────────────────────────

if [[ "$AUTOFIX" = true ]]; then
    echo -e "\n${YELLOW}🛠️ Executing Automated Code Formatting & Lint Fix Pass...${NC}"
    if "$PYTHON_BIN" -m ruff --version &> /dev/null; then
        "$PYTHON_BIN" -m ruff check --fix . || true
        "$PYTHON_BIN" -m ruff format . || true
    fi
    if command -v markdownlint &> /dev/null; then
        markdownlint --fix README.md docs/gcp_deployment_guide.md docs/scanner_setup.md AGENTS.md 2>/dev/null || true
    fi
    if command -v yamllint &> /dev/null; then
        yamllint infra/gcp/service.yaml infra/gcp/service-worker.yaml infra/gcp/cloudbuild.yaml bandit.yaml .coderabbit.yaml .github/workflows/*.yml .github/dependabot.yml 2>/dev/null || true
    fi
    echo -e "${GREEN}✓ Automated code formatting and lint fixes applied across entire codebase.${NC}"
fi

echo -e "\n${YELLOW}[Code Quality] Executing Ruff AST Linter & Cyclomatic Complexity Check...${NC}"
if "$PYTHON_BIN" -m ruff --version &> /dev/null; then
    "$PYTHON_BIN" -m ruff check .
    echo -e "${GREEN}✓ Python code quality & cyclomatic complexity checks passed cleanly.${NC}"
else
    echo -e "${RED}✗ Ruff is not installed! Please execute 'pip install ruff'.${NC}" >&2
    exit 1
fi

echo -e "\n${YELLOW}[Code Quality] Executing JavaScript ESLint & SonarQube JS Convention Check...${NC}"
if [[ -x "./node_modules/.bin/eslint" ]]; then
    ./node_modules/.bin/eslint --no-warn-ignored --max-warnings 0 "static/js/**/*.js" "tests/js/**/*.js"
    echo -e "${GREEN}✓ JavaScript quality, globals & SonarQube conventions verified cleanly.${NC}"
elif command -v npx &> /dev/null; then
    npx --no-install eslint --no-warn-ignored --max-warnings 0 "static/js/**/*.js" "tests/js/**/*.js" || ./node_modules/.bin/eslint --no-warn-ignored --max-warnings 0 "static/js/**/*.js" "tests/js/**/*.js"
    echo -e "${GREEN}✓ JavaScript quality, globals & SonarQube conventions verified cleanly.${NC}"
else
    echo -e "${RED}✗ eslint not found in local node_modules or PATH! Run 'npm ci' to install.${NC}" >&2
    exit 1
fi

echo -e "\n${YELLOW}[Unit Testing] Executing JavaScript Unit Test Suite (Vitest)...${NC}"
if [[ -x "./node_modules/.bin/vitest" ]]; then
    ./node_modules/.bin/vitest run
    echo -e "${GREEN}✓ JavaScript unit tests passed cleanly (0 failures).${NC}"
elif command -v npm &> /dev/null; then
    npm test
    echo -e "${GREEN}✓ JavaScript unit tests passed cleanly (0 failures).${NC}"
else
    echo -e "${RED}✗ Vitest / npm is required for JavaScript unit tests.${NC}" >&2
    exit 1
fi

echo -e "\n${YELLOW}[Code Quality] Verifying Source Code Formatting Consistency...${NC}"
"$PYTHON_BIN" -m ruff format --check .
echo -e "${GREEN}✓ Source code formatting is fully consistent.${NC}"


# ── PHASE 2: INFRASTRUCTURE & SCHEMA VALIDATION ──────────────────────────────

echo -e "\n${YELLOW}[Schema Audit] Verifying YAML & Configuration File Structure...${NC}"
if command -v yamllint &> /dev/null; then
    yamllint bandit.yaml docker-compose.yml
    yamllint -d "{extends: default, rules: {line-length: {max: 180}, document-start: disable, comments: disable, truthy: disable, indentation: disable}}" \
        docker-compose.yml bandit.yaml sgconfig.yml .agents/rules/no-eval.yml .github/workflows/*.yml .github/dependabot.yml .markdownlint.json infra/gcp/service.yaml infra/gcp/service-worker.yaml infra/gcp/cloudbuild.yaml infra/pulumi/esc/korda-base.yaml
    echo -e "${GREEN}✓ Configuration schemas and YAML structures verified successfully.${NC}"
else
    echo -e "${RED}✗ yamllint is required for configuration validation.${NC}" >&2
    exit 1
fi

echo -e "\n${YELLOW}[Container Security] Executing Hadolint Dockerfile Hardening Audit...${NC}"
if command -v hadolint &> /dev/null; then
    hadolint Dockerfile
    echo -e "${GREEN}✓ Container hardening and Dockerfile standards verified.${NC}"
else
    echo -e "${RED}✗ Hadolint is required for Dockerfile validation.${NC}" >&2
    exit 1
fi

echo -e "\n${YELLOW}[Infrastructure as Code] Auditing Pulumi Python Stack Integrity...${NC}"
if [[ -f "infra/pulumi/Pulumi.yaml" && -f "infra/pulumi/__main__.py" ]]; then
    "$PYTHON_BIN" -m ruff check infra/pulumi/
    "$PYTHON_BIN" -m ruff format --check infra/pulumi/
    echo -e "${GREEN}✓ Pulumi Python IaC stack verified cleanly.${NC}"
else
    echo -e "${YELLOW}⚠ Pulumi stack not found in infra/pulumi (skipping).${NC}"
fi

echo -e "\n${YELLOW}[SurrealQL] Validating SurrealQL schema syntax (surreal validate)...${NC}"
verify_surreal_ci_parity
mapfile -t SURQL_FILES < <(find . -name "*.surql" -not -path "./.git/*" -not -path "./.venv/*" -not -path "./node_modules/*" 2>/dev/null)
if (( ${#SURQL_FILES[@]} > 0 )); then
    if surreal validate "${SURQL_FILES[@]}" 2>&1; then
        echo -e "${GREEN}✓ SurrealQL schema syntax verified cleanly (0 errors).${NC}"
    else
        echo -e "${RED}✗ SurrealQL validation found schema errors! Fix before committing.${NC}" >&2
        exit 1
    fi
else
    echo -e "${GREEN}✓ No .surql files found (skipping).${NC}"
fi

echo -e "\n${YELLOW}[UI/UX Gatekeeper] Auditing Template & Static Asset Integrity...${NC}"
"$PYTHON_BIN" scripts/checks/verify_templates_and_assets.py || exit 1

echo -e "\n${YELLOW}[Shell Security] Executing ShellCheck Shell Script Audit...${NC}"
if command -v shellcheck &> /dev/null; then
    shellcheck run_checks.sh scripts/*.sh
    echo -e "${GREEN}✓ ShellCheck script conventions & POSIX safety verified cleanly.${NC}"
else
    echo -e "${RED}✗ ShellCheck is required for shell validation.${NC}" >&2
    exit 1
fi

echo -e "\n${YELLOW}[Template Audit] Checking HTML templates for SRI integrity and security standards...${NC}"
MISSING_SRI=$(grep -rnE '<script[^>]+src="https?://' extractor/templates/ | grep -v 'integrity=' | grep -v 'challenges.cloudflare.com/turnstile' || true)
if [[ -n "$MISSING_SRI" ]]; then
    echo -e "${RED}✗ External scripts in templates missing Subresource Integrity (SRI) 'integrity' attribute:${NC}" >&2
    echo "$MISSING_SRI" >&2
    exit 1
fi
echo -e "${GREEN}✓ HTML templates verified for SRI integrity compliance.${NC}"

# ── PHASE 3: DEEP SECURITY & DATA FLOW SAST ───────────────────────────────────

echo -e "\n${YELLOW}[Type & Data Flow] Performing Mypy Static Type & Data Flow Analysis...${NC}"
if "$PYTHON_BIN" -m mypy --version &> /dev/null; then
    "$PYTHON_BIN" -m mypy core/ extractor/
    echo -e "${GREEN}✓ Static type definitions & data flow analysis passed cleanly (0 errors).${NC}"
elif command -v mypy &> /dev/null; then
    mypy core/ extractor/
    echo -e "${GREEN}✓ Static type definitions & data flow analysis passed cleanly (0 errors).${NC}"
else
    echo -e "${RED}✗ mypy is required for static type checking.${NC}" >&2
    exit 1
fi

echo -e "\n${YELLOW}[AST Security] Executing AST-Grep Code Pattern Auditor...${NC}"
if command -v ast-grep &> /dev/null; then
    AST_STATUS=0
    AST_OUTPUT=$(ast-grep scan --color never 2>&1) || AST_STATUS=$?
    AST_ERRORS=$(echo "$AST_OUTPUT" | grep -c '^error' || true)
    AST_WARNS=$(echo "$AST_OUTPUT" | grep -c '^warning' || true)
    if [[ "$AST_STATUS" -ne 0 ]]; then
        echo "$AST_OUTPUT" >&2
        echo -e "${RED}✗ AST pattern scan failed to execute (exit $AST_STATUS) — refusing to treat a non-scan as a clean scan.${NC}" >&2
        exit 1
    fi
    if [[ "$AST_ERRORS" -gt 0 ]]; then
        echo "$AST_OUTPUT" >&2
        echo -e "${RED}✗ AST pattern scan found $AST_ERRORS error(s). Fix before committing.${NC}" >&2
        exit 1
    fi
    echo -e "${GREEN}✓ AST pattern scan completed: 0 errors, $AST_WARNS warning(s).${NC}"
else
    echo -e "${RED}✗ ast-grep is required for repository pattern checks.${NC}" >&2
    exit 1
fi

echo -e "\n${YELLOW}[SAST Engine] Executing Semgrep Static Application Security Testing...${NC}"
if command -v semgrep &> /dev/null; then
    SEMGREP_SARIF="$TMPDIR_AET/semgrep.sarif"
    if semgrep scan --config=auto --quiet --error --sarif --output="$SEMGREP_SARIF"; then
        if ! "$PYTHON_BIN" scripts/checks/filter_sarif_suppressions.py "$SEMGREP_SARIF" "$SEMGREP_SARIF"; then
            echo -e "${RED}✗ Semgrep could not parse Python source or produced invalid SARIF; security coverage is incomplete.${NC}" >&2
            exit 1
        fi
        echo -e "${GREEN}✓ Semgrep SAST security scan completed successfully (0 unsuppressed findings).${NC}"
    else
        echo -e "${RED}✗ Semgrep SAST security scan detected security findings!${NC}" >&2
        exit 1
    fi
else
    echo -e "${RED}✗ Semgrep is required for static application security analysis.${NC}" >&2
    exit 1
fi

echo -e "\n${YELLOW}[Code Quality & Cognitive Complexity] Running AST Gatekeeper & Literal Deduplication...${NC}"
if "$PYTHON_BIN" scripts/checks/check_code_quality.py; then
    echo -e "${GREEN}✓ Cognitive Complexity (<=15) & literal deduplication gate passed cleanly.${NC}"
else
    echo -e "${RED}✗ Cognitive Complexity or literal duplication gate failed!${NC}" >&2
    exit 1
fi

echo -e "\n${YELLOW}[Security Audit] Running Bandit Vulnerability & ReDoS Audit...${NC}"
if "$PYTHON_BIN" -m bandit -c bandit.yaml -r extractor/ core/ scripts/; then
    echo -e "${GREEN}✓ Bandit security audit passed (0 security vulnerabilities).${NC}"
else
    echo -e "${RED}✗ Bandit security audit identified issues! Please review output above.${NC}" >&2
    exit 1
fi

echo -e "\n${YELLOW}[Supply Chain] Performing Pip-Audit Dependency Security Scan...${NC}"
# Attribution matters (round-14 wording finding): pip-audit also exits non-zero
# when its advisory-db fetch or environment bootstrap fails, and the old
# message sent operators chasing phantom upgrades during what was actually a
# transient network outage. Capture the output once, replay it verbatim, and
# branch the verdict on the evidence.
PIP_AUDIT_LOG="$TMPDIR_AET/pip_audit.log"
if "$PYTHON_BIN" -m pip_audit -r requirements.txt >"$PIP_AUDIT_LOG" 2>&1; then
    cat "$PIP_AUDIT_LOG"
    echo -e "${GREEN}✓ Dependency security audit passed cleanly (0 vulnerability advisories).${NC}"
else
    cat "$PIP_AUDIT_LOG" >&2
    if grep -aqi "known vulnerabilit" "$PIP_AUDIT_LOG"; then
        echo -e "${RED}✗ Pip-Audit detected vulnerable dependencies! Please upgrade them.${NC}" >&2
    else
        echo -e "${RED}✗ Pip-Audit could not complete (no vulnerability report in the output above) — this is an operational failure (network/advisory-db/toolchain), not a dependency verdict. Re-run before investigating upgrades.${NC}" >&2
    fi
    exit 1
fi

echo -e "\n${YELLOW}[Dependency Drift] Verifying requirements.txt matches uv.lock export...${NC}"
if ! command -v uv &> /dev/null; then
    echo -e "${RED}✗ uv is required to verify the requirements.txt/uv.lock export contract.${NC}" >&2
    exit 1
fi
# uv export echoes the full resolved requirements to stdout even when -o
# writes the file; under git hooks that fd is a non-blocking pipe and the
# ~100KB dump can panic uv with EAGAIN, so keep both streams on regular
# files and replay them only when the export actually fails.
uv export --frozen --no-dev --format requirements-txt -o "$TMPDIR_AET/requirements_export.txt" >"$TMPDIR_AET/uv_export_no_dev.out" 2>"$TMPDIR_AET/uv_export_no_dev.log" || { cat "$TMPDIR_AET/uv_export_no_dev.out" "$TMPDIR_AET/uv_export_no_dev.log" >&2; exit 1; }
# The generated header embeds the output path; compare package bodies only.
if ! diff <(tail -n +3 "$TMPDIR_AET/requirements_export.txt") <(tail -n +3 requirements.txt) > /dev/null; then
    echo -e "${RED}✗ requirements.txt is out of sync with uv.lock.${NC}" >&2
    echo "  Regenerate it with: uv export --frozen --no-dev --format requirements-txt -o requirements.txt" >&2
    exit 1
fi
echo -e "${GREEN}✓ requirements.txt is an exact uv.lock export (0 drift).${NC}"

# requirements-dev.txt pins the dev tools on top of `-r requirements.txt`;
# verify each pin matches the locked --extra dev resolution.
uv export --frozen --extra dev --format requirements-txt -o "$TMPDIR_AET/requirements_dev_export.txt" >"$TMPDIR_AET/uv_export_dev.out" 2>"$TMPDIR_AET/uv_export_dev.log" || { cat "$TMPDIR_AET/uv_export_dev.out" "$TMPDIR_AET/uv_export_dev.log" >&2; exit 1; }
DEV_DRIFT=$("$PYTHON_BIN" - "$TMPDIR_AET/requirements_dev_export.txt" <<'PYEOF'
import re, sys
locked = {}
for line in open(sys.argv[1]):
    m = re.match(r"^([A-Za-z0-9_.-]+)==([^\s\\]+)", line)
    if m:
        locked[m.group(1).lower()] = m.group(2)
pinned = {}
for line in open("requirements-dev.txt"):
    m = re.match(r"^([A-Za-z0-9_.-]+)==([^\s\\]+)", line.strip())
    if m:
        pinned[m.group(1).lower()] = m.group(2)
bad = {k: (pinned[k], locked.get(k)) for k in pinned if locked.get(k) != pinned[k]}
for k, (p, l) in bad.items():
    print(f"{k}: pinned {p}, locked {l}")
sys.exit(1 if bad else 0)
PYEOF
) || {
    echo -e "${RED}✗ requirements-dev.txt pins drifted from uv.lock:${NC}" >&2
    echo "$DEV_DRIFT" >&2
    echo "  Sync pins with: uv export --frozen --extra dev --format requirements-txt | grep -E '^(mypy|bandit|pip-audit|coverage|yamllint)=='" >&2
    exit 1
}
echo -e "${GREEN}✓ requirements-dev.txt pins match uv.lock (0 drift).${NC}"

# ── PHASE 4: RUNTIME INTEGRITY & AUTOMATED VERIFICATION ──────────────────────

echo -e "\n${YELLOW}[System Integrity] Verifying Django Application Configuration...${NC}"
SURREALDB_OFFLINE=True DATABASE_URL=sqlite:///db.sqlite3 \
    "$PYTHON_BIN" manage.py check
echo -e "${GREEN}✓ Django system integrity verification completed cleanly.${NC}"

echo -e "\n${YELLOW}[Schema Drift] Checking for missing Django database migrations...${NC}"
SURREALDB_OFFLINE=True DATABASE_URL="sqlite:///$TMPDIR_AET/db.sqlite3" \
    "$PYTHON_BIN" manage.py makemigrations --check --dry-run
echo -e "${GREEN}✓ Database schema is synchronized with Django models (0 unapplied model changes).${NC}"

echo -e "\n${YELLOW}[Automated Testing] Executing Django Unit Test Suite & Coverage Analysis...${NC}"
echo -e "${YELLOW}Running dynamic discovered tests in memory-bounded offline verification mode...${NC}"

rm -f .coverage .coverage.* coverage.xml .test_count "$TMPDIR_AET"/test_output*.txt 2>/dev/null || true
# Coverage data files live in this run's private TMPDIR: parallel-mode files of a
# concurrent run_checks.sh invocation in the same worktree must never be swept into
# this run's combine step (the phantom coverage-collapse class that cost full-suite
# reruns). COVERAGE_FILE controls both the parallel-file prefix and the combined path.
export COVERAGE_FILE="$TMPDIR_AET/coverage-data"

# Dynamic test module discovery & balanced partitioning (zero hardcoded lists)
BATCH_DISPATCHER=$("$PYTHON_BIN" -c "
import glob

modules = [
    p.replace('/', '.').removesuffix('.py')
    for p in sorted(glob.glob('core/tests/**/test_*.py', recursive=True) + glob.glob('extractor/tests/**/test_*.py', recursive=True))
    if not p.endswith('__init__.py')
]
chunk_size = 10
batches = [modules[i:i+chunk_size] for i in range(0, len(modules), chunk_size)]

for b in batches:
    print(' '.join(b))
")

BATCH_NUM=1
TESTS_FAILED=false

while IFS= read -r BATCH_MODULES; do
    [[ -z "$BATCH_MODULES" ]] && continue
    echo -e "${CYAN}→ Executing Test Batch $BATCH_NUM: $BATCH_MODULES${NC}"
    set +e
    # shellcheck disable=SC2086
    # verify_surreal_ci_parity already requires the pinned surreal CLI earlier
    # in this path; export the live-contract gate to match CI coverage.
    # DATABASE_URL lives in this run's TMPDIR (GATE-F9): the repo-root db.sqlite3
# was shared across concurrent same-worktree runs, and --keepdb preserved the
# interleaved result. Within one run the batches still share the file, which
# is exactly what makes --keepdb worthwhile.
SURREALDB_OFFLINE=True DATABASE_URL="sqlite:///$TMPDIR_AET/db.sqlite3" MALLOC_ARENA_MAX=2 SURREAL_LIVE_TEST=1 \
        "$PYTHON_BIN" -m coverage run -p \
        manage.py test $BATCH_MODULES --buffer --keepdb \
        >"$TMPDIR_AET/test_output_batch_${BATCH_NUM}.txt" 2>&1
    BATCH_STATUS=$?
    set -e

    cat "$TMPDIR_AET/test_output_batch_${BATCH_NUM}.txt" >> "$TMPDIR_AET/test_output.txt"
    if [[ $BATCH_STATUS -ne 0 ]]; then
        cat "$TMPDIR_AET/test_output_batch_${BATCH_NUM}.txt" >&2
        TESTS_FAILED=true
    fi
    ((BATCH_NUM++))
done <<< "$BATCH_DISPATCHER"

if [[ "$TESTS_FAILED" = true ]]; then
    echo -e "${RED}✗ Automated Django test suite encountered failures! See logs above.${NC}" >&2
    exit 1
fi

"$PYTHON_BIN" -m coverage combine "$TMPDIR_AET"
# Enforce the repo-wide coverage floor ([tool.coverage.report] fail_under);
# coverage report exits non-zero below the threshold.
"$PYTHON_BIN" -m coverage report --format=total
"$PYTHON_BIN" -m coverage xml -o coverage.xml 2>/dev/null
# Portable extraction (GATE-F8): grep -oP is GNU-only; on BSD-grep macOS the
# count silently vanished and .test_count kept the PREVIOUS run's number —
# update_docs.py then published stale test counts with no signal. sed -n with
# a basic regex is POSIX. The deletion above guarantees absence over staleness.
TEST_COUNT=$(sed -n 's/.*Ran \([0-9][0-9]*\) tests.*/\1/p' "$TMPDIR_AET/test_output.txt" 2>/dev/null | awk '{s+=$1} END {if (s) print s}')
if [[ -n "$TEST_COUNT" ]]; then echo "$TEST_COUNT" > .test_count; fi
echo -e "${GREEN}✓ Automated Django unit test suite executed successfully with coverage.xml generated (${TEST_COUNT:-0} tests passed).${NC}"

echo -e "\n${YELLOW}[JavaScript Testing] Executing JavaScript Unit Test Suite & Coverage...${NC}"
if [[ -x "./node_modules/.bin/vitest" ]]; then
    ./node_modules/.bin/vitest run --coverage
    echo -e "${GREEN}✓ JavaScript unit tests & lcov coverage generated cleanly.${NC}"
elif command -v npm &> /dev/null; then
    npm run test:coverage --if-present
    echo -e "${GREEN}✓ JavaScript unit tests & lcov coverage generated cleanly.${NC}"
else
    echo -e "${YELLOW}⚠ Vitest/npm not available. Skipping JS tests.${NC}"
fi

# ── PHASE 5: DOCUMENTATION GOVERNANCE & RELEASE SYNCHRONIZATION ─────────────

echo -e "\n${YELLOW}[Documentation] Auditing Markdown Formatting & Structure...${NC}"
if command -v markdownlint &> /dev/null; then
    markdownlint README.md docs/gcp_deployment_guide.md
    echo -e "${GREEN}✓ Documentation syntax & markdown standards verified.${NC}"
else
    echo -e "${RED}✗ markdownlint is required for documentation validation.${NC}" >&2
    exit 1
fi

echo -e "\n${YELLOW}[Release Governance] Synchronizing Documentation & Version Metadata...${NC}"
if "$PYTHON_BIN" scripts/update_docs.py; then
    echo -e "${GREEN}✓ Release documentation & version metadata synchronized successfully.${NC}"
else
    echo -e "${YELLOW}⚠ Documentation update skipped (non-fatal).${NC}"
fi

echo -e "\n${GREEN}======================================================================${NC}"
echo -e "${GREEN} ✅ ALL PRE-PRODUCTION QUALITY & DEVSECOPS CHECKS PASSED CLEANLY!     ${NC}"
echo -e "${GREEN}======================================================================${NC}"
