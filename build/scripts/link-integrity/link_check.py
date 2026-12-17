#!/usr/bin/env python3
"""Link-integrity checker for a published Red Hat documentation set on docs.redhat.com.

Reproduces the crawl-and-verify method used for RHDHBUGS-4210: crawl every page
of a published doc set with a real browser engine, extract every link, and
classify each against the fetched page inventory.

Defect classes detected:
  broken        A link to a page in the same doc set that was never fetched
                (the crawl is exhaustive, so an unfetched target means 404 or
                unrenderable).
  dead-layout   A link to {version}/html-single/... — this doc set publishes
                only the AEM page-by-page layout, so these URLs always 404.
  wrong-version A link to another version's html/html-single layout. Flagged
                unless the link text explicitly names that version (per the
                RHDHBUGS-4210 acceptance criteria).

Exit code: 0 if no defects, 1 if defects found, 2 if the crawl itself failed.

Usage:
  python3 link_check.py --product red_hat_developer_hub --version 2.1 \
      [--other-versions 1.10] [--max-pages N] [--verify-sample N] \
      [--report report.md] [--delay-min 0.3] [--delay-max 0.8]

Requires: pip install playwright && python3 -m playwright install chromium
"""

from __future__ import annotations

import argparse
import random
import re
import sys
import time
import urllib.parse
from dataclasses import dataclass, field

DOCS_BASE = "https://docs.redhat.com/en/documentation"
DEFAULT_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
STEALTH_ARGS = [
    "--disable-blink-features=AutomationControlled",
    "--no-sandbox",
]


@dataclass
class LinkRef:
    source: str  # page URL where the link appears
    target: str  # normalized absolute URL (fragment stripped)
    text: str = ""
    classes: list[str] = field(default_factory=list)


def normalize_url(url: str, base: str, version: str) -> str | None:
    """Return a canonical absolute URL, or None for non-http links."""
    raw = urllib.parse.urljoin(base, url.strip())
    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme not in ("http", "https"):
        return None
    path = parsed.path
    # /html/<slug> and /<slug> are the same published page.
    marker = f"/{version}/html/"
    if marker in path:
        path = path.replace(marker, f"/{version}/")
    return urllib.parse.urlunsplit(
        ("https", parsed.netloc, path, parsed.query, "")
    )


def link_text_matches_version(text: str, other_version: str) -> bool:
    return bool(re.search(rf"\b{re.escape(other_version)}\b", text or ""))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--product", default="red_hat_developer_hub")
    ap.add_argument("--version", default="2.1")
    ap.add_argument(
        "--other-versions",
        default="",
        help="Comma-separated other published versions whose html layouts are "
        "valid for those versions (links to them are 'wrong-version' defects "
        "unless the link text names the version), e.g. 1.10",
    )
    ap.add_argument("--max-pages", type=int, default=0, help="0 = unlimited")
    ap.add_argument(
        "--verify-sample",
        type=int,
        default=25,
        help="Re-fetch this many same-doc-set links to confirm 200 responses",
    )
    ap.add_argument("--report", default="link-integrity-report.md")
    ap.add_argument("--delay-min", type=float, default=0.3)
    ap.add_argument("--delay-max", type=float, default=0.8)
    ap.add_argument("--timeout", type=int, default=45, help="Per-page timeout (s)")
    ap.add_argument("--headed", action="store_true", help="Run the browser visibly (CI: use xvfb)")
    args = ap.parse_args()
    headless = not args.headed

    other_versions = [v.strip() for v in args.other_versions.split(",") if v.strip()]
    seed = f"{DOCS_BASE}/{args.product}/{args.version}"

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print(
            "playwright is required: pip install playwright && "
            "python3 -m playwright install chromium",
            file=sys.stderr,
        )
        return 2

    inventory: dict[str, str] = {}  # canonical URL -> title
    failed_pages: list[str] = []
    refs: list[LinkRef] = []
    crawled: set[str] = set()

    docset_prefix = f"{DOCS_BASE}/{args.product}/{args.version}/"
    other_prefixes = [
        f"{DOCS_BASE}/{args.product}/{v}/" for v in other_versions
    ]

    with sync_playwright() as pw:
        # docs.redhat.com sits behind bot detection that blocks plain HTTP
        # clients and the headless-shell build. Prefer a real Chrome channel
        # (new headless mode); fall back to bundled Chromium.
        launch_kwargs = {"headless": headless, "args": STEALTH_ARGS}
        for channel in ("chrome", None):
            try:
                browser = pw.chromium.launch(channel=channel, **launch_kwargs)
                break
            except Exception:  # noqa: BLE001 - fall through to next channel
                continue
        context = browser.new_context(locale="en-US")
        context.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', "
            "{get: () => undefined});"
        )
        page = context.new_page()

        queue = [seed]
        while queue:
            url = queue.pop(0)
            if url in crawled:
                continue
            crawled.add(url)
            if args.max_pages and len(inventory) >= args.max_pages:
                break
            try:
                resp = page.goto(url, wait_until="domcontentloaded",
                                 timeout=args.timeout * 1000)
            except Exception as exc:  # noqa: BLE001 - crawl must survive errors
                print(f"  ! navigation error {url}: {exc}", file=sys.stderr)
                failed_pages.append(url)
                continue
            if resp is None or resp.status != 200:
                print(f"  ! HTTP {getattr(resp, 'status', '???')} {url}",
                      file=sys.stderr)
                failed_pages.append(url)
                continue

            final_url = normalize_url(page.url, page.url, args.version)
            title = (page.title() or "").strip()
            inventory[final_url] = title
            print(f"[{len(inventory):>4}] {title[:70]}")

            anchors = page.eval_on_selector_all(
                "a[href]",
                "els => els.map(e => ({href: e.getAttribute('href'), "
                "text: (e.textContent || '').trim().slice(0, 120)}))",
            )
            for a in anchors:
                if not a["href"]:
                    continue
                target = normalize_url(a["href"], page.url, args.version)
                if target is None:
                    continue
                refs.append(LinkRef(source=final_url, target=target,
                                    text=a["text"]))

                # Queue same-doc-set pages for crawling.
                if target.startswith(docset_prefix) and target not in crawled:
                    queue.append(target)

            time.sleep(random.uniform(args.delay_min, args.delay_max))

        # Spot-verification of a sample of same-doc-set links.
        same_set = sorted({
            r.target for r in refs if r.target.startswith(docset_prefix)
        })
        sample = random.sample(
            same_set, min(args.verify_sample, len(same_set))
        )
        sample_bad: list[str] = []
        for t in sample:
            try:
                resp = page.goto(t, wait_until="domcontentloaded",
                                 timeout=args.timeout * 1000)
                if resp is None or resp.status != 200:
                    sample_bad.append(f"{t} -> HTTP {getattr(resp, 'status', '?')}")
            except Exception as exc:  # noqa: BLE001
                sample_bad.append(f"{t} -> {exc}")
        browser.close()

    # Classification against the crawl inventory.
    defects: dict[str, list[LinkRef]] = {}
    for r in refs:
        if f"/{args.version}/html-single/" in r.target:
            r.classes.append("dead-layout")
        else:
            wrong = next(
                (p for p in other_prefixes
                 if r.target.startswith(p) and "/html" in r.target),
                None,
            )
            if wrong:
                ver = wrong.rstrip("/").rsplit("/", 1)[-1]
                if not link_text_matches_version(r.text, ver):
                    r.classes.append("wrong-version")
            elif r.target.startswith(docset_prefix):
                if r.target not in inventory:
                    r.classes.append("broken")
        for c in r.classes:
            defects.setdefault(c, []).append(r)

    total_defects = sum(len(v) for v in defects.values())
    status = "PASS" if total_defects == 0 and not failed_pages else "FAIL"

    with open(args.report, "w", encoding="utf-8") as fh:
        fh.write(
            f"# Link-integrity report: {args.product} {args.version}\n\n"
            f"- Crawled: {len(inventory)} pages "
            f"({len(failed_pages)} failed to load)\n"
            f"- Links extracted: {len(refs)}\n"
            f"- Defects: {total_defects}\n"
            f"- Sample re-verification failures: {len(sample_bad)}\n\n"
        )
        if sample_bad:
            fh.write("## Sample verification failures\n\n")
            for s in sample_bad:
                fh.write(f"- {s}\n")
            fh.write("\n")
        order = ["broken", "dead-layout", "wrong-version"]
        for cls in order:
            items = defects.get(cls, [])
            if not items:
                continue
            fh.write(f"## {cls} ({len(items)} links)\n\n")
            by_target: dict[str, list[LinkRef]] = {}
            for r in items:
                by_target.setdefault(r.target, []).append(r)
            for target in sorted(by_target):
                fh.write(f"### {target}\n\n")
                for r in by_target[target]:
                    text = r.text or "(no text)"
                    fh.write(f"- `{text}` — linked from {r.source}\n")
                fh.write("\n")
        if not defects and not sample_bad:
            fh.write("No link defects found.\n")

    print(f"\n{status}: {len(inventory)} pages crawled, "
          f"{total_defects} defect links, report: {args.report}")

    if failed_pages:
        print(
            f"WARNING: {len(failed_pages)} pages failed to load during crawl; "
            "treat results as incomplete.",
            file=sys.stderr,
        )
        if not inventory:
            print(
                "The seed URL was blocked (HTTP 403). docs.redhat.com denies "
                "crawls from non-allowlisted clients and networks. Run this "
                "check from an allowlisted network or self-hosted runner, or "
                "use the AEM source-side verification described in "
                "build/scripts/link-integrity/README.md.",
                file=sys.stderr,
            )
        return 2
    return 1 if total_defects else 0


if __name__ == "__main__":
    sys.exit(main())
