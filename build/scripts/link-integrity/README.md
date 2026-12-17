# Link-integrity checking for the published RHDH documentation set

RHDHBUGS-4210 asked for a reproducible link-integrity check for the published
RHDH 2.1 documentation set, so that the four link-defect classes it described
(hardcoded 1.10 links, dead `2.1/html-single` links, stale renamed slugs, and
duplicate assembly entries) cannot recur undetected.

There are two complementary methods.

## 1. Published-site crawl (`link_check.py`)

`link_check.py` crawls every page of a published doc set with a real browser
engine (Playwright + Chrome), extracts every link, and classifies each against
the fetched page inventory:

- `broken` — same-doc-set link whose target was never fetched (the crawl is
  exhaustive, so an unfetched target means the page does not exist).
- `dead-layout` — link to `{version}/html-single/...`; the AEM doc set
  publishes only the page-by-page layout.
- `wrong-version` — link to another version's html layout whose link text does
  not explicitly name that version.

Usage:

```bash
pip install playwright && python3 -m playwright install chromium
python3 build/scripts/link-integrity/link_check.py \
    --product red_hat_developer_hub --version 2.1 \
    --other-versions 1.10 \
    --report link-integrity-report.md
```

Exit codes: `0` = clean, `1` = defects found, `2` = crawl incomplete.

**Network requirement:** docs.redhat.com denies requests from non-allowlisted
clients and networks with HTTP 403 at the edge. The script fails fast with a
clear message when this happens. Run it from an allowlisted network (for
example a self-hosted GitHub Actions runner inside the Red Hat network); cloud
runners are typically blocked. When the seed URL 403s, use method 2 instead.

## 2. AEM source-side verification (MCP)

The same defect classes are detectable in the DITA source before publish, using
the AEM Guides MCP server (`aem-guides`):

1. Export the doc set map:
   `export_map` on `/content/dam/ccs-docs/red-hat-developer-hub/2/2-1/rhdh-2-1-navigation.ditamap`.
2. Run `search_export` over the export for each defect pattern:
   - `red_hat_developer_hub/1.10/html` (wrong-version class)
   - `red_hat_developer_hub/2.1/html-single` (dead-layout class)
3. Classify every hit: occurrences inside `otherprops="rhdh-1-10-only"` elements
   are the intentional version split and correct; **ungated** occurrences are
   defects that will render in the 2.1 output.
4. Run `map_broken_links` on the navigation ditamap; it must return 0 broken
   references (this covers stale internal cross-references and dead assembly
   entries).
5. Spot-check the published pages for the same patterns.

Note: the navigation-map export does not include every published topic (a small
number of sub-assembly topics resolve outside it); cover stragglers with
`search_dam` + `download_file`.

This is the check that closed the residual batch for RHDHBUGS-4210
(2026-12-17) and it is the recommended pre-publish gate.
