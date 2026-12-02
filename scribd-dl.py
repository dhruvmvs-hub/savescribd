#!/usr/bin/env python3
"""
scribd-dl.py - Universal public Scribd document downloader.

CLI wrapper around scribd_core (shared with api_server.py).

Examples:
    python scribd-dl.py 854545646
    python scribd-dl.py https://www.scribd.com/document/514223544/... -o anatomy.pdf
    python scribd-dl.py 854545646 --pages 5-6
"""

import argparse
import os
import shutil
import sys
from pathlib import Path

import scribd_core as core


def parse_range(value):
    if not value:
        return 1, None
    if "-" in value:
        a, b = value.split("-", 1)
        return int(a), int(b or a)
    return int(value), int(value)


def main():
    ap = argparse.ArgumentParser(description="Universal Scribd embed document downloader.")
    ap.add_argument("url", help="Scribd document URL or numeric ID")
    ap.add_argument("-o", "--out", help="Output PDF file path")
    ap.add_argument("--pages", help="Page range to download, e.g. 1-20")
    ap.add_argument("--jobs", type=int, default=8, help="Number of concurrent worker threads")
    ap.add_argument(
        "--quality",
        choices=core.QUALITIES,
        default="high",
        help="high = Scribd originals (larger files); standard = smaller CDN images",
    )
    ap.add_argument("--keep", action="store_true", help="Keep downloaded raw page images")
    ap.add_argument("--tmp", default="scribd_pages", help="Temporary directory")
    ap.add_argument(
        "--proxy",
        help="HTTP(S) proxy for all Scribd traffic, e.g. http://user:pass@host:8080",
    )
    ap.add_argument(
        "--manifest-proxy",
        help=(
            "HTTP(S) proxy used only for the challenged www.scribd.com HTML/token "
            "requests. Page images stay direct. Useful on a VPS whose IP is "
            "challenged but can still fetch html.scribd.com images."
        ),
    )
    ap.add_argument(
        "--no-browser-mint",
        action="store_true",
        help=(
            "Disable the headed-browser clearance minter. By default a challenge "
            "is solved with Playwright + Chromium (Xvfb on Linux) and the cookie "
            "is reused through curl_cffi."
        ),
    )
    args = ap.parse_args()

    if args.no_browser_mint:
        os.environ["SCRIBD_MINT_COOKIES"] = "0"
    if args.proxy:
        core.set_proxy(args.proxy)
    if args.manifest_proxy:
        core.set_manifest_proxy(args.manifest_proxy)

    doc_id = core.parse_doc_id(args.url)
    if not doc_id:
        sys.exit(f"Could not find a valid Scribd document ID in: {args.url}")

    first, last = parse_range(args.pages)
    out = Path(args.out or f"scribd_{doc_id}.pdf")
    tmp = Path(args.tmp) / f"{doc_id}_{args.quality}"
    tmp.mkdir(parents=True, exist_ok=True)

    print(f"[*] Resolving manifest for {doc_id} ({args.quality} quality)...")

    last_pct = {"v": -1}

    def progress(n, total, num):
        pct = int(n * 100 / max(total, 1))
        if pct >= last_pct["v"] + 10 or n == total:
            last_pct["v"] = pct
            print(f"    {n}/{total} pages ({pct}%)")

    def manifest(found, total):
        print(f"[*] Found {found} of {total} pages.")

    try:
        out, fetched, failed = core.download(
            doc_id,
            out,
            first=first,
            last=last,
            jobs=args.jobs,
            tmp_dir=tmp,
            on_progress=progress,
            on_manifest=manifest,
            quality=args.quality,
            manifest_proxy=args.manifest_proxy,
        )
    except core.ScribdError as e:
        sys.exit(f"[!] {e}")

    if failed:
        print(f"[!] {len(failed)} page(s) failed: {', '.join(str(n) for n, _ in sorted(failed))}")
        for num, err in sorted(failed):
            print(f"    page {num}: {err}")
        print("[!] The PDF was built from the pages that succeeded.")

    print(f"[+] Successfully wrote {out} ({out.stat().st_size / 1024:.1f} KB, {fetched} pages)")

    if not args.keep:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
