"""Regression pins for the vendored-library advisory checker (T11-OPS2)."""

from __future__ import annotations

import io
import json
import unittest
from pathlib import Path

from scripts.ops.check_vendor_advisories import (
    NPM_PACKAGE_BY_PROJECT,
    parse_vendor_inventory,
    query_osv_advisories,
)


class VendorInventoryParserTestCase(unittest.TestCase):
    def test_parse_inventory_rows(self):
        readme = """
| File | Project | Version | License | Previously loaded from |
| ---- | ------- | ------- | ------- | ---------------------- |
| `lucide.min.js` | lucide | 0.453.0 | ISC (LUCIDE-LICENSE) | unpkg.com |
| `chart.umd.js` | Chart.js | 4.4.1 | MIT (CHARTJS-LICENSE) | cdnjs.cloudflare.com |
| `supabase.js` | supabase-js | 2.112.3 | MIT (SUPABASE-JS-LICENSE) | cdn.jsdelivr.net |
"""
        rows = parse_vendor_inventory(readme)
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0], {"file": "lucide.min.js", "project": "lucide", "version": "0.453.0"})
        self.assertEqual(rows[2]["version"], "2.112.3")

    def test_parse_ignores_non_table_lines(self):
        rows = parse_vendor_inventory("some prose\n| not | a | row |\n|`a.js` | proj | 1.0.0 | lic | cdn |")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["project"], "proj")

    def test_parse_captures_non_semver_versions_as_rows(self):
        # Rows must surface independently of version validity — validation
        # happens in main() so malformed versions fail loudly as inconclusive
        # rather than silently escaping the scan.
        rows = parse_vendor_inventory("|`new.js` | new-lib | 1.0.0-beta.1 | MIT | upstream |")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["version"], "1.0.0-beta.1")

    def test_every_inventoried_project_has_an_npm_mapping(self):
        # The checker fails loudly on unmapped projects, but this pin catches
        # the drift statically: every project currently in the shipped README
        # must already resolve to an npm package name.
        readme = (Path(__file__).resolve().parents[3] / "static" / "vendor" / "README.md").read_text()
        rows = parse_vendor_inventory(readme)
        self.assertGreaterEqual(
            len(rows), 3, "shipped vendor inventory should list at least the three runtime libraries"
        )
        unmapped = [row["project"] for row in rows if row["project"] not in NPM_PACKAGE_BY_PROJECT]
        self.assertEqual(unmapped, [])


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class OsvQueryTestCase(unittest.TestCase):
    def test_query_returns_vuln_list(self):
        payload = json.dumps({"vulns": [{"id": "GHSA-x", "summary": "test"}]}).encode()

        def opener(request, timeout):
            return FakeResponse(payload)

        vulns = query_osv_advisories("chart.js", "4.4.1", opener=opener)
        self.assertEqual(len(vulns), 1)
        self.assertEqual(vulns[0]["id"], "GHSA-x")

    def test_query_empty_result(self):
        def opener(request, timeout):
            return FakeResponse(json.dumps({}).encode())

        self.assertEqual(query_osv_advisories("lucide", "0.453.0", opener=opener), [])

    def test_query_rejects_non_dict_payload(self):
        # A list-shaped or scalar OSV response must never read as a clean bill.
        def opener(request, timeout):
            return FakeResponse(json.dumps([]).encode())

        with self.assertRaises(ValueError):
            query_osv_advisories("chart.js", "4.4.1", opener=opener)

    def test_query_rejects_non_list_vulns(self):
        # {"vulns": false} and kindred type confusion must never collapse into
        # a false clean result — only absent/null legitimately means no match.
        for confused in (False, "not-a-list", 0):
            with self.subTest(shape=confused):

                def opener(request, timeout, _c=confused):
                    return FakeResponse(json.dumps({"vulns": _c}).encode())

                with self.assertRaises(ValueError):
                    query_osv_advisories("chart.js", "4.4.1", opener=opener)

    def test_query_rejects_non_dict_vuln_entries(self):
        def opener(request, timeout):
            return FakeResponse(json.dumps({"vulns": ["not-an-object"]}).encode())

        with self.assertRaises(ValueError):
            query_osv_advisories("chart.js", "4.4.1", opener=opener)

    def test_query_posts_exact_pinned_version(self):
        captured = {}

        def opener(request, timeout):
            captured["body"] = json.loads(request.data.decode())
            return FakeResponse(json.dumps({}).encode())

        query_osv_advisories("@supabase/supabase-js", "2.112.3", opener=opener)
        self.assertEqual(captured["body"]["version"], "2.112.3")
        self.assertEqual(captured["body"]["package"]["ecosystem"], "npm")
        self.assertEqual(captured["body"]["package"]["name"], "@supabase/supabase-js")


if __name__ == "__main__":
    unittest.main()
