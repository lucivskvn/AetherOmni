"""Audit-time advisory check for the vendored runtime libraries.

Vendored byte-pinned libraries (static/vendor/) are invisible to dependabot,
npm audit, and every manifest-driven scanner: a future CVE in lucide,
Chart.js, or supabase-js would never surface automatically. This script is the
compensating control — it parses the vendor README inventory table (the single
source of truth for what is vendored and at which version) and queries the
OSV.dev API for advisories affecting each exact pinned version.

Deliberately NOT part of deterministic CI gates: the check is network-dependent
and advisory databases change daily, so a transient outage or a new CVE must
never block unrelated delivery work. Run it in audit turns and after dependency
reviews:

    python3 scripts/ops/check_vendor_advisories.py

Exit codes: 0 = no advisories affect the pinned versions; 1 = at least one
advisory affects a pinned version; 2 = inconclusive (network or parse failure).
"""

from __future__ import annotations

import http.client
import json
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

VENDOR_README = Path(__file__).resolve().parents[2] / "static" / "vendor" / "README.md"
OSV_QUERY_URL = "https://api.osv.dev/v1/query"

# The README table's Project column names the upstream project, which does not
# always match the npm package name OSV indexes. Mapping is explicit so a new
# vendored project fails loudly here instead of silently going unchecked.
NPM_PACKAGE_BY_PROJECT = {
    "lucide": "lucide",
    "Chart.js": "chart.js",
    "supabase-js": "@supabase/supabase-js",
}

# Inventory rows are recognized by the backticked file column alone — the
# version column is captured loosely and validated separately, so a malformed
# or non-semver version fails loudly downstream instead of the row silently
# never reaching the scan (the exact blind spot this tool exists to close).
_ROW_RE = re.compile(r"^\|\s*`(?P<file>[^`]+)`\s*\|\s*(?P<project>[^|]+)\|\s*(?P<version>[^|]+)\|")
_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")


def parse_vendor_inventory(readme_text: str) -> list[dict[str, str]]:
    """Parse the README inventory table into {file, project, version} rows."""
    rows = []
    for line in readme_text.splitlines():
        match = _ROW_RE.match(line.strip())
        if match:
            rows.append(
                {
                    "file": match.group("file"),
                    "project": match.group("project").strip(),
                    "version": match.group("version").strip(),
                }
            )
    return rows


def query_osv_advisories(
    package: str, version: str, *, opener=urllib.request.urlopen, timeout: float = 15.0
) -> list[dict]:
    """Return OSV advisory entries affecting package@version, or raise on transport failure."""
    body = json.dumps({"package": {"name": package, "ecosystem": "npm"}, "version": version}).encode()
    request = urllib.request.Request(OSV_QUERY_URL, data=body, headers={"Content-Type": "application/json"})
    with opener(request, timeout=timeout) as response:
        payload = json.loads(response.read().decode())
    if not isinstance(payload, dict):
        raise ValueError(f"OSV response is not a JSON object: {type(payload).__name__}")
    raw_vulns = payload.get("vulns")
    if raw_vulns is None:
        return []
    if not isinstance(raw_vulns, list):
        # {"vulns": false} and kindred type confusion must never collapse into
        # a false clean result — only absent/null legitimately means no match.
        raise ValueError("OSV response 'vulns' is not a list")
    vulns = raw_vulns
    if any(not isinstance(vuln, dict) for vuln in vulns):
        raise ValueError("OSV advisory entry is not an object")
    return vulns


def main() -> int:
    try:
        inventory = parse_vendor_inventory(VENDOR_README.read_text())
    except OSError as exc:
        print(f"INCONCLUSIVE: cannot read {VENDOR_README}: {exc}")
        return 2
    if not inventory:
        print("INCONCLUSIVE: vendor README inventory table parsed empty — format may have changed.")
        return 2

    unmapped = [row["project"] for row in inventory if row["project"] not in NPM_PACKAGE_BY_PROJECT]
    if unmapped:
        print(f"INCONCLUSIVE: unmapped vendored projects {unmapped} — extend NPM_PACKAGE_BY_PROJECT.")
        return 2

    malformed = [f"{row['project']} ({row['version']})" for row in inventory if not _VERSION_RE.match(row["version"])]
    if malformed:
        print(f"INCONCLUSIVE: non-semver inventory versions {malformed} — fix the README table or extend validation.")
        return 2

    findings = []
    inconclusive = []
    for row in inventory:
        package = NPM_PACKAGE_BY_PROJECT[row["project"]]
        try:
            vulns = query_osv_advisories(package, row["version"])
        except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as exc:
            inconclusive.append(f"{package}@{row['version']}: {exc}")
            continue
        for vuln in vulns:
            findings.append(
                f"{package}@{row['version']} ({row['file']}): {vuln.get('id', '?')} — {vuln.get('summary', '(no summary)')}"
            )

    if findings:
        print("ADVISORIES AFFECTING VENDORED LIBRARIES:")
        for finding in findings:
            print(f"  - {finding}")
        print("Upgrade the vendored bytes per static/vendor/README.md and re-pin the sha256 digests.")
        return 1
    if inconclusive:
        print("INCONCLUSIVE: advisory lookups failed — re-run before relying on a clean result:")
        for item in inconclusive:
            print(f"  - {item}")
        return 2
    print(f"Clean: no OSV advisories affect the {len(inventory)} vendored pinned versions.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
