# Vendored third-party runtime libraries

Byte-verified against the SRI integrity hashes previously referenced by the
CDN script tags — these files are exactly what production browsers executed
before vendoring (verification digests in git history). `chart.umd.js` and `lucide.min.js`
differ from upstream only by their stripped trailing `sourceMappingURL`
comment — a devtools-only hint whose missing `.map` target breaks collectstatic
post-processing; executable bytes are untouched. Self-hosting removes
the public-CDN host-sources from `script-src`: unpkg/jsdelivr serve arbitrary
attacker-published npm packages, so their presence as host-sources defeated
strict-CSP against any HTML-injection primitive.

| File | Project | Version | License | Previously loaded from |
| ---- | ------- | ------- | ------- | ---------------------- |
| `lucide.min.js` | lucide | 0.453.0 | ISC (LUCIDE-LICENSE) | unpkg.com |
| `chart.umd.js` | Chart.js | 4.4.1 | MIT (CHARTJS-LICENSE) | cdnjs.cloudflare.com |
| `supabase.js` | supabase-js | 2.112.3 | MIT (SUPABASE-JS-LICENSE) | cdn.jsdelivr.net |

Update procedure: download the new version's UMD build, verify the digest
against the upstream release attestation, replace the file, and bump the
version in this table and the template comments.

Advisory tracking: these pins are invisible to dependabot and npm audit, so
`python3 scripts/ops/check_vendor_advisories.py` is the compensating control —
it parses the table above (the single inventory source of truth) and queries
OSV.dev for advisories affecting each exact pinned version. Run it in every
audit turn and dependency review; it exits 1 with upgrade instructions when a
pinned version is affected and 2 when the lookup itself is inconclusive. The
script stays out of deterministic CI gates deliberately: advisory databases
change daily and a network outage must never block unrelated delivery.
