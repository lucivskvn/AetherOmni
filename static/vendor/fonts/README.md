# Vendored self-hosted fonts

Captured from the Google Fonts css2 response previously loaded via `@import`
in `static/css/main.css` — the `@font-face` subset structure in `fonts.css` is
byte-preserved (same families, weights, styles, unicode-ranges, `font-display:
swap`), only the `url()` targets are local. Self-hosting removes the runtime
dependency on `fonts.googleapis.com` / `fonts.gstatic.com`: visitor IP
addresses no longer leak to Google on every page load (privacy), and rendering
no longer depends on a third-party service's availability (resilience). Both
host-sources are removed from CSP as part of the migration.

| Family | Weights/styles vendored | License | Copyright |
| ------ | ----------------------- | ------- | --------- |
| Inter | 300–700 variable, latin/latin-ext/cyrillic/cyrillic-ext/greek/greek-ext/vietnamese | OFL 1.1 (`OFL-inter.txt`) | 2020 The Inter Project Authors |
| Outfit | 300–800 variable, latin/latin-ext | OFL 1.1 (`OFL-outfit.txt`) | 2021 The Outfit Project Authors |
| Amiri | 400/700 normal+italic static, arabic/latin/latin-ext | OFL 1.1 (`OFL-amiri.txt`) | 2010-2022 The Amiri Project Authors |
| Scheherazade New | 400/700 static, arabic/latin/latin-ext | OFL 1.1 (`OFL-scheherazadenew.txt`) | 1994-2026 SIL Global |

File integrity pins (sha256, first 16 chars shown — full values in
`sha256-manifest.txt`):

| File | sha256 prefix |
| ---- | ------------- |
| `amiri-400-arabic.woff2` | `9abf8a10b4a2f27b…` |
| `amiri-400-latin-ext.woff2` | `199be132b6fbb2fe…` |
| `amiri-400-latin.woff2` | `d600850a2b0f3d86…` |
| `amiri-400i-arabic.woff2` | `fa136cff7ec9ae56…` |
| `amiri-400i-latin-ext.woff2` | `a0f8dc901c91acda…` |
| `amiri-400i-latin.woff2` | `16b81d5e6b7b7536…` |
| `amiri-700-arabic.woff2` | `c775d9f8c3a7cf0d…` |
| `amiri-700-latin-ext.woff2` | `caca5182eb853679…` |
| `amiri-700-latin.woff2` | `f53eb332acb23ec7…` |
| `amiri-700i-arabic.woff2` | `8f0a132295c9b1c7…` |
| `amiri-700i-latin-ext.woff2` | `0b0e2a7646a79ac1…` |
| `amiri-700i-latin.woff2` | `9da931ec723715b9…` |
| `inter-cyrillic-ext.woff2` | `3dbdfc81234bd786…` |
| `inter-cyrillic.woff2` | `1edcfd00add24ab7…` |
| `inter-greek-ext.woff2` | `9f4d457df581f971…` |
| `inter-greek.woff2` | `3200c2fa36ae1ea9…` |
| `inter-latin-ext.woff2` | `8bfb02595f5ea5b0…` |
| `inter-latin.woff2` | `7607354f1c7c3aff…` |
| `inter-vietnamese.woff2` | `b3d4ae8f6a279afb…` |
| `outfit-latin-ext.woff2` | `0f53d1c03b3918d7…` |
| `outfit-latin.woff2` | `6c18d579fd87c377…` |
| `scheherazadenew-400-arabic.woff2` | `667b988ea3f67429…` |
| `scheherazadenew-400-latin-ext.woff2` | `71988b5e01d5de35…` |
| `scheherazadenew-400-latin.woff2` | `24e1e2226a8d454c…` |
| `scheherazadenew-700-arabic.woff2` | `1418369ec0041972…` |
| `scheherazadenew-700-latin-ext.woff2` | `f14b4ef4dc998118…` |
| `scheherazadenew-700-latin.woff2` | `1549b0ed51c192e6…` |

Fonts are data files, not executable code: OSV.dev carries no meaningful
advisory stream for them, so they are deliberately absent from the advisory
table in `static/vendor/README.md` (whose parser is the inventory source of
truth for executable vendored libraries). Update procedure: re-fetch the css2
payload with a modern browser UA, re-capture changed woff2 files, update the
manifest, and review license files for upstream changes.
