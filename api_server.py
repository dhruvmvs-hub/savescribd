#!/usr/bin/env python3
"""
api_server.py - Local SaveScribd download API.

Serves GET /api/download?id=<doc_id>&title=<name> by resolving Scribd's image
manifest directly (the same path as scribd-dl.py). No browser rendering, so a
400-page document is a few minutes of parallel image fetches instead of a
Playwright screenshot loop that blanks out after page ~3.

Run:  python api_server.py
"""

import http.server
import json
import os
import re
import shutil
import socketserver
import sys
import threading
import time
import urllib.parse
from pathlib import Path

import scribd_core as core

PORT = int(os.environ.get("PORT", "4322"))
HOST = os.environ.get("HOST", "127.0.0.1")
DOWNLOADS = Path("downloads")
PAGES_ROOT = Path("scribd_pages")
JOBS = 12
PROXY = (
    os.environ.get("SCRIBD_PROXY")
    or os.environ.get("HTTPS_PROXY")
    or os.environ.get("HTTP_PROXY")
)
MANIFEST_PROXY = os.environ.get("SCRIBD_MANIFEST_PROXY")
CACHE_MAX_BYTES = int(os.environ.get("CACHE_MAX_BYTES", str(20 * 1024 ** 3)))
MAX_JOBS = max(1, int(os.environ.get("MAX_JOBS", "2")))
API_TOKEN = os.environ.get("API_TOKEN", "").strip()
# When set (e.g. "/_pdf/"), serve PDFs through nginx's internal location instead
# of streaming them from Python. Keep empty for local/dev use.
X_ACCEL_PREFIX = os.environ.get("X_ACCEL_PREFIX", "").strip()

# Bump when page assembly changes (for example, rendering blank pages white).
# Cached PDFs without a matching sidecar are rebuilt once instead of being
# served with an old page count.
CACHE_VERSION = "2"

# One in-flight render per (doc id, quality), so a double-click doesn't start
# two jobs while high and standard builds can still run side by side.
_inflight: dict[tuple[str, str], threading.Event] = {}
_inflight_lock = threading.Lock()

# Distinct documents may build concurrently, but a 1 vCPU box should not run
# several browser mints and image pools at once.
_job_slots = threading.BoundedSemaphore(MAX_JOBS)

# PDFs currently being streamed; cache eviction must not unlink them.
_serving: set[Path] = set()
_serving_lock = threading.Lock()


def log(msg):
    print(msg, flush=True)


def redact(url):
    """Hide proxy credentials in logs."""
    if not url:
        return url
    try:
        p = urllib.parse.urlsplit(url)
        if p.username or p.password:
            host = p.hostname or ""
            if p.port:
                host += f":{p.port}"
            return urllib.parse.urlunsplit(
                (p.scheme, f"***@{host}", p.path, p.query, p.fragment)
            )
    except Exception:
        pass
    return url


def cache_path(doc_id, quality):
    return DOWNLOADS / f"{doc_id}.{quality}.pdf"


def cache_meta_path(pdf_path):
    return pdf_path.with_name(pdf_path.name + ".json")


def cache_is_current(pdf_path):
    try:
        data = json.loads(cache_meta_path(pdf_path).read_text())
        return str(data.get("version")) == CACHE_VERSION
    except Exception:
        return False


def cache_mark(pdf_path, page_count):
    meta = cache_meta_path(pdf_path)
    tmp = meta.with_name(meta.name + ".part")
    tmp.write_text(json.dumps({"version": CACHE_VERSION, "pages": page_count}))
    tmp.replace(meta)


def find_cached_pdf(doc_id, quality):
    """Return a current cached PDF, or None after purging stale files.

    Older builds used downloads/<id>.pdf (high quality) and
    downloads/<id>_<title>.pdf (Playwright screenshots that went blank after a
    few pages), so both are removed. A PDF is only reused when its sidecar
    matches CACHE_VERSION, which catches builds made before a page-assembly fix.
    """
    quality = core.normalize_quality(quality)

    # Migrate downloads/<id>.pdf, which was the high-quality build. Those
    # predate the cache sidecar, so they are stale by definition.
    legacy = DOWNLOADS / f"{doc_id}.pdf"
    if legacy.exists():
        log(f"[!] Removing legacy cached PDF: {legacy.name}")
        legacy.unlink(missing_ok=True)

    target = cache_path(doc_id, quality)
    if core.is_valid_pdf(target) and cache_is_current(target):
        try:
            os.utime(target, None)  # mtime is the LRU clock
        except OSError:
            pass
        return target
    if target.exists():
        log(f"[!] Rebuilding stale cached PDF: {target.name}")
        target.unlink(missing_ok=True)
        cache_meta_path(target).unlink(missing_ok=True)

    for stale in DOWNLOADS.glob(f"{doc_id}_*.pdf"):
        log(f"[!] Removing legacy cached PDF: {stale.name}")
        stale.unlink(missing_ok=True)
    return None


def prune_cache(keep=None):
    """Evict least-recently-used PDFs until the cache fits CACHE_MAX_BYTES.

    ``keep`` is the file just written (or about to be served); files currently
    being streamed are skipped so a long download is never cut off.
    """
    keep = Path(keep) if keep else None
    with _serving_lock:
        in_use = set(_serving)
    files = sorted(DOWNLOADS.glob("*.pdf"), key=lambda p: p.stat().st_mtime)
    used = sum(p.stat().st_size for p in files)
    for p in files:
        if used <= CACHE_MAX_BYTES:
            break
        # `keep` and files being streamed must survive. A PDF without a sidecar
        # is either a concurrent build (protected until it is marked) or a
        # legacy build that is discarded on its next request, so leave it too.
        if p == keep or p in in_use or not cache_meta_path(p).exists():
            continue
        try:
            size = p.stat().st_size
            p.unlink()
            cache_meta_path(p).unlink(missing_ok=True)
            used -= size
            log(f"[*] Cache evicted: {p.name} ({size / 1024 / 1024:.1f} MB)")
        except OSError as e:
            log(f"[!] Could not evict {p.name}: {e}")


def build_pdf(doc_id, quality):
    quality = core.normalize_quality(quality)
    out_pdf = cache_path(doc_id, quality)
    tmp_dir = PAGES_ROOT / f"{doc_id}_{quality}_render"

    log(f"[*] Resolving {doc_id} ({quality} quality)...")

    def on_manifest(found, total):
        log(f"[*] {doc_id}: {found} of {total} pages")

    state = {"last": -1}

    def on_progress(done, total, _num):
        pct = int(done * 100 / max(total, 1))
        if pct >= state["last"] + 10 or done == total:
            state["last"] = pct
            log(f"[*] {doc_id}: {done}/{total} pages ({pct}%)")

    started = time.time()
    path, fetched, failed = core.download(
        doc_id,
        out_pdf,
        jobs=JOBS,
        tmp_dir=tmp_dir,
        on_manifest=on_manifest,
        on_progress=on_progress,
        quality=quality,
        manifest_proxy=MANIFEST_PROXY,
    )

    if failed:
        bad = ", ".join(str(n) for n, _ in sorted(failed)[:10])
        reasons = "; ".join(f"page {n}: {err}" for n, err in sorted(failed)[:3])
        log(
            f"[!] {doc_id} ({quality}): {len(failed)} page(s) failed ({bad}). "
            f"PDF built from the rest. First errors: {reasons}"
        )

    log(
        f"[+] {doc_id}: {path.name} ({path.stat().st_size / 1024:.0f} KB, "
        f"{fetched} pages, {time.time() - started:.1f}s)"
    )
    shutil.rmtree(tmp_dir, ignore_errors=True)
    prune_cache(keep=path)
    cache_mark(path, fetched)
    return path


def ensure_pdf(doc_id, quality):
    """Return a valid PDF path, building it if needed (deduped per doc + quality)."""
    quality = core.normalize_quality(quality)
    cached = find_cached_pdf(doc_id, quality)
    if cached:
        return cached

    key = (doc_id, quality)
    with _inflight_lock:
        event = _inflight.get(key)
        if event is None:
            event = threading.Event()
            _inflight[key] = event
            owner = True
        else:
            owner = False

    if not owner:
        log(f"[*] {doc_id} ({quality}): waiting for the existing job to finish...")
        event.wait(timeout=900)
        cached = find_cached_pdf(doc_id, quality)
        if cached:
            return cached
        raise core.ScribdError("The concurrent download for this document failed.")

    try:
        with _job_slots:
            return build_pdf(doc_id, quality)
    finally:
        with _inflight_lock:
            _inflight.pop(key, None)
        event.set()


class ScribdHandler(http.server.SimpleHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def handle_one_request(self):
        # A client that hangs up mid-download is normal (tab closed, cancel
        # pressed). http.server prints a full traceback for it otherwise.
        try:
            super().handle_one_request()
        except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError):
            self.close_connection = True

    def log_message(self, fmt, *args):  # quieter, timestamped access log
        log(f"{time.strftime('%H:%M:%S')} {self.address_string()} {fmt % args}")

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")

    def _json_error(self, status, message):
        body = json.dumps({"error": message}).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self._cors()
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Methods", "GET, HEAD, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "*")
        self._cors()
        self.end_headers()

    def do_HEAD(self):
        self._handle(include_body=False)

    def do_GET(self):
        self._handle(include_body=True)

    def _handle(self, include_body):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path != "/api/download":
            self._json_error(404, "Not found")
            return

        if API_TOKEN and self.headers.get("Authorization", "") != f"Bearer {API_TOKEN}":
            self._json_error(401, "Unauthorized")
            return

        query = urllib.parse.parse_qs(parsed.query)
        raw_id = query.get("id", [""])[0] or query.get("url", [""])[0]
        title = query.get("title", ["document"])[0]
        quality = core.normalize_quality(query.get("quality", ["high"])[0])
        safe_title = re.sub(r"[^A-Za-z0-9 _-]", "", title).strip() or "document"

        doc_id = core.parse_doc_id(urllib.parse.unquote(raw_id))
        if not doc_id:
            self._json_error(400, "Invalid document ID")
            return

        DOWNLOADS.mkdir(parents=True, exist_ok=True)
        PAGES_ROOT.mkdir(parents=True, exist_ok=True)

        try:
            pdf_path = ensure_pdf(doc_id, quality)
        except core.ScribdError as e:
            log(f"[!] {doc_id} ({quality}): {e}")
            self._json_error(502, str(e))
            return
        except Exception as e:  # unexpected: still return JSON, not a traceback page
            log(f"[!] {doc_id} ({quality}): unexpected error: {e}")
            self._json_error(500, f"Unexpected server error: {e}")
            return

        size = pdf_path.stat().st_size

        if X_ACCEL_PREFIX and include_body:
            # Let nginx stream the file; Python returns immediately.
            self.send_response(200)
            self.send_header(
                "X-Accel-Redirect", f"{X_ACCEL_PREFIX}{pdf_path.name}"
            )
            self.send_header("Content-Type", "application/pdf")
            self.send_header(
                "Content-Disposition", f'attachment; filename="{safe_title}.pdf"'
            )
            self.send_header("X-Document-Quality", quality)
            self.send_header("Cache-Control", "private, max-age=86400")
            self.send_header("Connection", "close")
            self._cors()
            self.end_headers()
            self.close_connection = True
            return

        self.send_response(200)
        self.send_header("Content-Type", "application/pdf")
        self.send_header(
            "Content-Disposition", f'attachment; filename="{safe_title}.pdf"'
        )
        self.send_header("Content-Length", str(size))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Document-Quality", quality)
        self._cors()
        self.end_headers()

        if not include_body:
            return

        with _serving_lock:
            _serving.add(pdf_path)
        try:
            with pdf_path.open("rb") as fh:
                while chunk := fh.read(256 * 1024):
                    self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            log(f"[!] {doc_id}: client disconnected during transfer")
        finally:
            with _serving_lock:
                _serving.discard(pdf_path)


class ThreadedServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


if __name__ == "__main__":
    if PROXY:
        core.set_proxy(PROXY)
        log(f"[*] Using proxy for all Scribd traffic: {redact(PROXY)}")
    if MANIFEST_PROXY:
        core.set_manifest_proxy(MANIFEST_PROXY)
        log(f"[*] Using manifest-only proxy: {redact(MANIFEST_PROXY)}")
    if core.mint_enabled():
        log(
            "[*] Browser clearance minting enabled: a headed Chromium mints "
            "Fastly's cookie on demand (Xvfb starts automatically on Linux)."
        )
    if MANIFEST_PROXY and not PROXY:
        log(
            "[*] Manifest proxy is a sticky fallback: direct is tried first, "
            "then the process pins to the proxy until restart."
        )
    if API_TOKEN:
        log("[*] API token required (Authorization: Bearer <token>).")
    else:
        log("[!] No API_TOKEN set: the download endpoint is unauthenticated.")
    log(
        f"[*] Cache budget {CACHE_MAX_BYTES / (1024 ** 3):.1f} GB, "
        f"max concurrent jobs {MAX_JOBS}."
    )
    if X_ACCEL_PREFIX:
        log(f"[*] X-Accel-Redirect enabled: {X_ACCEL_PREFIX}<file>.pdf")
    if core.browser_requests is None:
        log(
            "[!] curl_cffi not installed: manifest requests use plain requests "
            "and will hit Scribd's bot challenge."
        )
    else:
        log("[*] Manifest requests impersonate a desktop Chrome TLS fingerprint.")
    DOWNLOADS.mkdir(parents=True, exist_ok=True)
    PAGES_ROOT.mkdir(parents=True, exist_ok=True)
    prune_cache()
    with ThreadedServer((HOST, PORT), ScribdHandler) as httpd:
        log(f"[*] SaveScribd API listening on http://{HOST}:{PORT}")
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            log("\n[*] Shutting down.")
            sys.exit(0)
