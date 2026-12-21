#!/usr/bin/env python3
# Copyright (c) 2026 KORDA Contributors.
#
# This file is part of KORDA.
#
# KORDA is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as
# published by the Free Software Foundation, either version 3 of the
# License, or (at your option) any later version.
#
# KORDA is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with KORDA.  If not, see <https://www.gnu.org/licenses/>.
"""Enforce the depth-budget contract on direct ``json.loads``/``json.load`` calls.

CPython's JSON failure depth depends on the process C-stack size, so deeply
nested input can crash a small-stack worker thread before ``RecursionError``
is even raised — catching it is not a portable defense (AGENTS.md contract).
Anything attacker-influenced — request bodies, uploaded documents, LLM output
shaped by document content, brokered event payloads — must parse through
``extractor.json_security``'s budget-enforcing helpers instead.

Direct parsing is still legitimate for system-generated or operator-trusted
payloads; those call sites are inventory-listed below with their justification
so a *new* unguarded call site fails this gate until a human classifies it.

Regression net origin: LLM-output and user-upload parsing sites caught
``json.JSONDecodeError`` but not the uncaught ``RecursionError`` a deeply
nested poison payload raises — deterministic task failure plus retry-loop
spend (found during the post-incident audit, fixed before merge here).
"""

from __future__ import annotations

import ast
import subprocess  # nosec B404 -- git ls-files invocation is required for index inventory
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

# Files whose direct json.loads/json.load calls are justified: every payload
# they parse is system-generated or operator-trusted, or the parse is already
# depth-guarded within the same module. A file listed here that stops parsing
# directly is flagged stale — the inventory must not silently rot.
JUSTIFIED_DIRECT_PARSE_FILES: dict[str, str] = {
    "extractor/json_security.py": "the guarded implementation itself",
    "extractor/models.py": "system-written monthly-spend KV payloads",
    "extractor/surreal/surreal_kv.py": "system-written cache values",
    "extractor/views/view_audit.py": "system-generated audit metadata read back from the database",
    "extractor/views/view_auth.py": "Supabase IdP error responses (trusted upstream, bounded body)",
    "extractor/management/commands/restore_surreal.py": "SurrealDB engine control-envelope responses in operator restore tooling (bounded, infrastructure-trusted)",
    "scripts/ops/init_surreal.py": "SurrealDB engine bootstrap-envelope responses (bounded, infrastructure-trusted)",
    "scripts/ops/migrate_surreal_namespace.py": "SurrealDB engine responses in operator migration tooling (infrastructure-trusted)",
    "scripts/ops/normalize_system_settings.py": "SurrealDB engine responses in operator preflight tooling (infrastructure-trusted)",
    "extractor/gcp/deployment.py": "gcloud CLI subprocess output (operator-trusted)",
    "extractor/gcp/eventarc_gcs.py": "depth-guarded inline before parsing (the reference implementation)",
    "infra/hardstop/main.py": "vendored depth budget enforced before parsing",
    "scripts/checks/check_deployment_freshness.py": "GitHub API responses (operator tooling)",
    "scripts/checks/filter_sarif_suppressions.py": "CI-generated SARIF scan output",
    "scripts/ops/assert_deploy_freshness.py": "gcloud CLI subprocess output for GCP build metadata (pipeline system trust)",
    "scripts/ops/check_vendor_advisories.py": "OSV.dev advisory API responses (operator audit tooling)",
    "scripts/ops/verify_gcp_prerequisites.py": "gcloud CLI subprocess output (operator tooling)",
    "scripts/sync_sonarcloud_scope.py": "SonarCloud API responses (operator tooling)",
    "scripts/update_docs.py": "repository-owned configuration files",
}

_PARSE_METHODS = {"load", "loads"}


def _tracked_python_files() -> list[str]:
    result = subprocess.run(  # nosec B603 B607 -- fixed argv list, no shell, git resolved from the gate PATH deliberately
        ["git", "ls-files", "*.py"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    return [line for line in result.stdout.splitlines() if line]


def _is_exempt_path(rel_path: str) -> bool:
    parts = Path(rel_path).parts
    return (
        "test" in rel_path
        or "migrations" in parts
        or "node_modules" in parts
        or "__pycache__" in parts
        or "/venv/" in f"/{rel_path}"
        or rel_path.startswith(".venv")
    )


def _direct_parse_call_lines(path: Path) -> list[int]:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except SyntaxError, UnicodeDecodeError:
        return []
    lines: list[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if (
            isinstance(func, ast.Attribute)
            and func.attr in _PARSE_METHODS
            and isinstance(func.value, ast.Name)
            and func.value.id == "json"
        ) or (isinstance(func, ast.Name) and func.id in {"loads", "load"}):
            lines.append(node.lineno)
            continue
        # response.json() is json.loads underneath — same recursion hazard,
        # different call shape. Only zero-argument attribute calls match
        # httpx/requests response parsing; receivers are intentionally
        # unrestricted because any object may be a response wrapper.
        if (
            isinstance(func, ast.Attribute)
            and func.attr == "json"
            and not node.args
            and not node.keywords
            and not (isinstance(func.value, ast.Name) and func.value.id == "json")
        ):
            lines.append(node.lineno)
    return sorted(set(lines))


def main() -> int:
    failures: list[str] = []
    observed: dict[str, list[int]] = {}
    for rel_path in _tracked_python_files():
        if _is_exempt_path(rel_path):
            continue
        lines = _direct_parse_call_lines(ROOT / rel_path)
        if lines:
            observed[rel_path] = lines

    for rel_path, lines in sorted(observed.items()):
        if rel_path not in JUSTIFIED_DIRECT_PARSE_FILES:
            joined = ", ".join(str(line) for line in lines)
            failures.append(
                f"{rel_path}:{joined}: direct json parse (json.loads/json.load/response.json()) on "
                "unclassified input — parse attacker-influenced payloads through "
                "extractor.json_security's budget helpers, or add a justified inventory entry in "
                "scripts/checks/check_json_parse_hygiene.py"
            )
    for rel_path in sorted(JUSTIFIED_DIRECT_PARSE_FILES):
        if rel_path not in observed and (ROOT / rel_path).exists():
            failures.append(f"{rel_path}: inventory entry is stale — no direct json parse calls remain")

    if failures:
        print("[JSON Parse Hygiene] FAILURES:")
        for failure in failures:
            print(f"  - {failure}")
        return 1
    print(f"[JSON Parse Hygiene] {len(observed)} inventoried parse site(s), no unguarded additions.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
