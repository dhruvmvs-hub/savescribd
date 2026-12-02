#!/usr/bin/env python3
"""
scribd_core.py - Shared Scribd manifest resolution and page fetching.

Used by both the CLI (scribd-dl.py) and the local API server (api_server.py)
so there is a single implementation of the parsing/fetching rules.
"""

import atexit
import importlib.util
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.parse
from pathlib import Path

import requests

try:  # optional: presents a real Chrome TLS/HTTP2 fingerprint
    from curl_cffi import requests as browser_requests
except Exception:  # pragma: no cover - optional dependency
    browser_requests = None

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

DOC_ID_RE = re.compile(r"/(?:document|doc|embeds|presentation|read)/(\d+)")
PAGE_COUNT_RE = re.compile(r'"page_count"\s*:\s*(\d+)')

IMG_RE = re.compile(
    r"(https?://(?:html\.scribdassets\.com|html\.scribd\.com))/([0-9a-z]+)/images/(\d+)-([0-9a-f]+)\.(jpe?g|png)"
    r"(?:\?token=([A-Za-z0-9._\-]+))?"
)

JSONP_RE = re.compile(
    r"(https?://(?:html\.scribdassets\.com|html\.scribd\.com))/([0-9a-z]+)/pages/(\d+)-([0-9a-f]+)\.jsonp"
    r"(?:\?token=([A-Za-z0-9._\-]+))?"
)

# The real image URL, extension included, inside a .jsonp page body.
ORIG_URL_RE = re.compile(r'orig=\\?"(https?://[^"\\]+?\.(?:jpe?g|png))')
# Blank pages come back as an empty <div class="newpage" style="width:Wpx; height:Hpx">.
PAGE_DIMS_RE = re.compile(r"width:\s*(\d+)px;\s*height:\s*(\d+)px")

MANIFEST_CHUNK = 20

_lock = threading.Lock()
_refresh_lock = threading.Lock()
_token = {"value": None}
_proxy = {"value": None}
_manifest_proxy = {"value": None}
_thread_local = threading.local()

# Fastly's client challenge is solved by a real browser, not by an IP. A headed
# Chromium passes it from a datacenter IP; the resulting clearance cookie can
# then be replayed through curl_cffi for every manifest request.
#
# A clearance cookie is bound to the egress IP that minted it, so every egress
# path (direct, or a specific proxy) gets its own jar, UA, lock and mint. A jar
# must never be copied from one path to another.
class _Backend:
    __slots__ = ("name", "proxy", "lock", "cookies", "ua", "expires", "generation")

    def __init__(self, name, proxy):
        self.name = name
        self.proxy = proxy
        self.lock = threading.Lock()
        self.cookies = None
        self.ua = None
        self.expires = 0.0
        self.generation = 0


_backends = {}
_backends_lock = threading.Lock()
_pin_lock = threading.Lock()
_pinned_proxy = {"value": None}


def _backend_for(proxy):
    """One clearance state per egress path (direct, or a specific proxy)."""
    proxy = proxy or None
    key = proxy or "direct"
    with _backends_lock:
        backend = _backends.get(key)
        if backend is None:
            backend = _Backend("direct" if not proxy else "proxy", proxy)
            _backends[key] = backend
        return backend


def _configured_proxy():
    """Manifest egress explicitly configured by env/CLI, if any."""
    return _manifest_proxy["value"] or os.environ.get("SCRIBD_MANIFEST_PROXY") or None


def _active_backend():
    """Backend currently authoritative for manifest requests.

    Starts direct. When the direct path is beaten, :func:`_pin_fallback`
    switches to the configured manifest proxy and the pin is sticky for the
    process: falling back per request would thrash two IP-bound cookie jars.
    """
    with _pin_lock:
        pinned = _pinned_proxy["value"]
    if pinned:
        return _backend_for(pinned)
    # A globally configured proxy routes everything, manifest included.
    general = _proxy["value"]
    if general:
        return _backend_for(general)
    return _backend_for(None)


def _pin_fallback(backend):
    """Pin manifest traffic to the proxy backend, or None when unavailable."""
    if backend.proxy:
        return None
    proxy = _configured_proxy()
    if not proxy:
        return None
    with _pin_lock:
        if _pinned_proxy["value"] is None:
            _pinned_proxy["value"] = proxy
            print(
                "[!] Direct manifest path is challenged; pinning manifest "
                "traffic to SCRIBD_MANIFEST_PROXY for this process.",
                flush=True,
            )
        else:
            proxy = _pinned_proxy["value"]
    return _backend_for(proxy)


# Page fetches pause while a browser mint runs: a headed Chromium on a 1 vCPU
# box otherwise competes with the image workers for the same core.
class _FetchGate:
    def __init__(self):
        self._cond = threading.Condition()
        self._paused = False

    def pause(self):
        with self._cond:
            self._paused = True

    def resume(self):
        with self._cond:
            self._paused = False
            self._cond.notify_all()

    def wait(self):
        with self._cond:
            while self._paused:
                self._cond.wait()


_fetch_gate = _FetchGate()

_xvfb = {"proc": None, "display": None}
_mint_warned = {"value": False}


class ScribdError(RuntimeError):
    """Raised when a document cannot be resolved or downloaded."""


def check_challenge(html):
    """Scribd sometimes answers with a JS browser check instead of content."""
    if "<title>Client Challenge</title>" in html:
        raise ScribdError(
            "Scribd returned its browser 'Client Challenge' page instead of the "
            "document. Serve it with a real browser: install Playwright and "
            "Chromium (python -m playwright install chromium) so the server "
            "can mint a clearance cookie automatically, or route only the "
            "manifest through a clean IP with --manifest-proxy / "
            "SCRIBD_MANIFEST_PROXY."
        )


# --------------------------------------------------------------------------
# Session helpers
# --------------------------------------------------------------------------
BROWSER_HEADERS = {
    "User-Agent": UA,
    "Accept": "*/*",
    "Accept-Language": "en-US,en;q=0.9",
    "Sec-Fetch-Site": "cross-site",
    "Sec-Fetch-Mode": "no-cors",
    "Sec-Fetch-Dest": "image",
}


def new_session(referer="https://www.scribd.com/", proxy=None):
    s = requests.Session()
    s.headers.update({**BROWSER_HEADERS, "Referer": referer})
    p = proxy if proxy is not None else get_proxy()
    if p:
        s.proxies.update({"http": p, "https": p})
    return s


def new_manifest_session(referer="https://www.scribd.com/", proxy=None, backend=None):
    """Session for the bot-protected www.scribd.com HTML/token endpoints.

    Two layers are needed on a server:

    1. ``curl_cffi`` reproduces Chrome's TLS/HTTP2 fingerprint (a plain
       ``requests`` call is challenged even from a clean IP).
    2. A real browser pass mints Fastly's clearance cookie. That cookie is
       bound to the egress IP, so each backend keeps its own jar and its own
       mint (see :class:`_Backend` and :func:`mint_clearance`).

    ``SCRIBD_MANIFEST_PROXY`` is a sticky fallback, not a per-request switch:
    once the direct path is beaten, the whole process pins to the proxy.
    """
    if backend is None:
        backend = _backend_for(proxy) if proxy is not None else _active_backend()
    p = backend.proxy
    if browser_requests is not None:
        impersonate = os.environ.get("SCRIBD_IMPERSONATE", "chrome")
        try:
            s = browser_requests.Session(impersonate=impersonate, timeout=40)
        except Exception:
            s = browser_requests.Session(timeout=40)
        s.headers.update({**BROWSER_HEADERS, "Referer": referer})
    else:
        s = new_session(referer, proxy=p)
    if p:
        s.proxies.update({"http": p, "https": p})
    _apply_clearance(s, backend)
    return s


def _mint_mode():
    return (os.environ.get("SCRIBD_MINT_COOKIES") or "auto").strip().lower()


def mint_enabled():
    if _mint_mode() in ("0", "false", "no", "off", "disabled"):
        return False
    if browser_requests is None:
        return False
    return importlib.util.find_spec("playwright") is not None


def _clearance_ttl():
    try:
        return max(60.0, float(os.environ.get("SCRIBD_CLEARANCE_TTL", "600")))
    except ValueError:
        return 600.0


def _ensure_display():
    """True when a browser window can be shown; starts Xvfb when needed."""
    if os.name == "nt" or os.environ.get("DISPLAY"):
        return True
    if os.environ.get("SCRIBD_BROWSER_HEADLESS", "0").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    ):
        return True
    proc = _xvfb.get("proc")
    if proc and proc.poll() is None:
        return True
    xvfb = shutil.which("Xvfb")
    if not xvfb:
        return False
    for n in range(90, 110):
        if Path(f"/tmp/.X11-unix/X{n}").exists():
            continue
        try:
            p = subprocess.Popen(
                [xvfb, f":{n}", "-screen", "0", "1366x768x24", "-nolisten", "tcp"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError:
            return False
        time.sleep(0.5)
        if p.poll() is None:
            os.environ["DISPLAY"] = f":{n}"
            _xvfb.update(proc=p, display=f":{n}")
            return True
    return False


def _stop_xvfb():
    p = _xvfb.get("proc")
    if p and p.poll() is None:
        try:
            p.terminate()
        except Exception:
            pass


atexit.register(_stop_xvfb)


def _apply_clearance(sess, backend):
    """Copy a backend's minted cookie jar + exact UA onto a session."""
    with backend.lock:
        cookies = backend.cookies
        ua = backend.ua
        expires = backend.expires
    if not cookies or time.time() >= expires:
        return False
    if ua:
        sess.headers["User-Agent"] = ua
    for part in cookies.split("; "):
        name, sep, value = part.partition("=")
        if not sep:
            continue
        try:
            sess.cookies.set(name, value, domain=".scribd.com")
        except Exception:
            sess.headers["Cookie"] = cookies
            break
    return True


def clearance_generation(backend=None):
    """Monotonic counter bumped on every successful mint for a backend."""
    backend = backend or _active_backend()
    with backend.lock:
        return backend.generation


def clear_clearance(backend=None):
    """Drop cached cookies so the next manifest request mints again."""
    if backend is not None:
        targets = [backend]
    else:
        with _backends_lock:
            targets = list(_backends.values())
    for b in targets:
        with b.lock:
            b.cookies = None
            b.ua = None
            b.expires = 0.0


def _playwright_proxy(proxy):
    """Split ``http://user:pass@host:port`` into Playwright's proxy dict."""
    if not proxy:
        return None
    parsed = urllib.parse.urlparse(proxy)
    if not parsed.scheme:
        parsed = urllib.parse.urlparse("http://" + proxy)
    server = f"{parsed.scheme}://{parsed.hostname}"
    if parsed.port:
        server += f":{parsed.port}"
    data = {"server": server}
    if parsed.username:
        data["username"] = urllib.parse.unquote(parsed.username)
    if parsed.password:
        data["password"] = urllib.parse.unquote(parsed.password)
    return data


def mint_clearance(doc_id, force=False, timeout=None, newer_than=None, backend=None):
    """Mint a Fastly clearance cookie with a real headed Chromium.

    Every egress path gets its own jar, and the browser is launched through
    that path's proxy when it has one: a clearance cookie is only valid from
    the IP that minted it. Single-flight per backend: concurrent callers wait
    on the same lock, then reuse the winner's cookie via ``newer_than``.

    Headless shells and plain HTTP clients are fingerprinted and blocked; a
    headed Chromium (under Xvfb when there is no display) solves the challenge
    in a couple of seconds even from a datacenter IP.
    """
    backend = backend or _active_backend()
    if not mint_enabled():
        return False

    with backend.lock:
        fresh = bool(backend.cookies) and time.time() < backend.expires
        if fresh and (
            not force
            or (newer_than is not None and backend.generation > newer_than)
        ):
            return True

        if not _ensure_display():
            if not _mint_warned["value"]:
                _mint_warned["value"] = True
                print(
                    "[!] Browser mint skipped: no DISPLAY and Xvfb not found. "
                    "Install xvfb or set SCRIBD_MANIFEST_PROXY.",
                    flush=True,
                )
            return False

        try:
            from playwright.sync_api import sync_playwright
        except Exception:
            if not _mint_warned["value"]:
                _mint_warned["value"] = True
                print(
                    "[!] Browser mint skipped: playwright is not installed. "
                    "Run: pip install playwright && python -m playwright install chromium",
                    flush=True,
                )
            return False

        timeout = timeout or float(os.environ.get("SCRIBD_MINT_TIMEOUT", "35"))
        headless = os.environ.get("SCRIBD_BROWSER_HEADLESS", "0").strip().lower() in (
            "1",
            "true",
            "yes",
            "on",
        )
        url = (
            f"https://www.scribd.com/embeds/{doc_id}/content"
            f"?start_page=1&view_mode=scroll"
        )
        started = time.time()
        html = ""
        ua = None
        cookies = ""
        print(
            f"[*] Minting Scribd clearance on the {backend.name} path with a "
            f"{'headless' if headless else 'headed'} browser...",
            flush=True,
        )
        # A mint is a full headed browser launch; pause image workers so it
        # does not compete for the single core on a small VPS.
        _fetch_gate.pause()
        try:
            with sync_playwright() as p:
                args = [
                    "--disable-blink-features=AutomationControlled",
                    "--disable-dev-shm-usage",
                ]
                if os.name != "nt":
                    args.append("--no-sandbox")
                launch = {"headless": headless, "args": args}
                proxy = _playwright_proxy(backend.proxy)
                if proxy:
                    launch["proxy"] = proxy
                browser = p.chromium.launch(**launch)
                try:
                    ctx = browser.new_context(
                        locale="en-US",
                        timezone_id="America/New_York",
                        viewport={"width": 1366, "height": 768},
                    )
                    page = ctx.new_page()
                    page.add_init_script(
                        "Object.defineProperty(navigator, 'webdriver', "
                        "{get: () => undefined})"
                    )
                    page.goto(
                        url,
                        wait_until="domcontentloaded",
                        timeout=int(timeout * 1000),
                    )
                    deadline = time.time() + timeout
                    while time.time() < deadline:
                        try:
                            if page.title() != "Client Challenge":
                                html = page.content()
                                if "page_count" in html:
                                    break
                        except Exception:
                            pass
                        page.wait_for_timeout(400)
                    ua = page.evaluate("navigator.userAgent")
                    if page.evaluate("navigator.webdriver"):
                        print(
                            "[!] Browser reports navigator.webdriver=true; "
                            "the challenge may not clear.",
                            flush=True,
                        )
                    cookies = "; ".join(
                        f"{c['name']}={c['value']}" for c in ctx.cookies()
                    )
                finally:
                    browser.close()
        except Exception as e:
            print(
                f"[!] Browser mint failed: {type(e).__name__}: {e}",
                flush=True,
            )
            return False
        finally:
            _fetch_gate.resume()

        if "page_count" not in html:
            print(
                "[!] Browser mint did not clear the challenge. "
                "Retry, or set SCRIBD_MANIFEST_PROXY as a fallback.",
                flush=True,
            )
            return False

        backend.cookies = cookies
        backend.ua = ua
        backend.expires = time.time() + _clearance_ttl()
        backend.generation += 1
        print(
            f"[*] Clearance minted on the {backend.name} path in "
            f"{time.time() - started:.1f}s (reused for {_clearance_ttl():.0f}s).",
            flush=True,
        )
        return True


def thread_session(referer="https://www.scribd.com/", proxy=None):
    """One requests.Session per worker thread; a Session is not thread-safe."""
    p = proxy if proxy is not None else get_proxy()
    cached = getattr(_thread_local, "session", None)
    if cached is None or cached[0] != p:
        cached = (p, new_session(referer, proxy=p))
        _thread_local.session = cached
    return cached[1]


def get_proxy():
    return _proxy["value"]


def set_proxy(url):
    """Route all Scribd traffic through an HTTP(S) proxy, e.g. http://user:pass@host:8080."""
    _proxy["value"] = url or None


def get_manifest_proxy():
    """Proxy used only for the challenged HTML/token requests on www.scribd.com.

    Page images and .jsonp files are not challenged on datacenter IPs, so the
    (large) image traffic should go direct. Falls back to SCRIBD_MANIFEST_PROXY,
    then to the general proxy.
    """
    value = _manifest_proxy["value"]
    if value is None:
        value = os.environ.get("SCRIBD_MANIFEST_PROXY") or get_proxy()
    return value or None


def set_manifest_proxy(url):
    _manifest_proxy["value"] = url or None


def get_token():
    with _lock:
        return _token["value"]


def set_token(value):
    with _lock:
        _token["value"] = value


def parse_doc_id(url):
    """Return the numeric Scribd document id, or None."""
    url = (url or "").strip()
    if not url:
        return None
    if url.isdigit():
        return url
    m = DOC_ID_RE.search(url)
    return m.group(1) if m else None


# --------------------------------------------------------------------------
# Manifest
# --------------------------------------------------------------------------
def harvest(html, pages, tokens, jsonp_urls=None, direct_exts=None):
    def add(host, asset, num, digest, ext, tok):
        num = int(num)
        entry = pages.setdefault(num, {"urls": [], "jsonp": None})
        # html.scribd.com serves the full-quality original; html.scribdassets.com
        # is the smaller CDN copy. Keep both, quality ordering happens later.
        for h in (host, "https://html.scribd.com", "https://html.scribdassets.com"):
            h = h.rstrip("/")
            if not h.startswith("http"):
                h = "https://" + h
            h = h.replace("http://", "https://", 1)
            url = f"{h}/{asset}/images/{num}-{digest}.{ext}"
            if url not in entry["urls"]:
                entry["urls"].append(url)
        if tok:
            tokens.add(tok)

    for m in IMG_RE.finditer(html):
        add(*m.groups())
        if direct_exts is not None and m.group(5):
            ext = "jpg" if m.group(5).lower() == "jpeg" else m.group(5).lower()
            direct_exts[ext] = direct_exts.get(ext, 0) + 1
    for m in JSONP_RE.finditer(html):
        host, asset, num, digest, tok = m.groups()
        num_i = int(num)
        entry = pages.setdefault(num_i, {"urls": [], "jsonp": None})
        if not entry["jsonp"]:
            entry["jsonp"] = m.group(0)
        # The .jsonp name only carries the image hash, not its extension.
        # Add both; the real one is resolved from the .jsonp body at fetch time.
        add(host, asset, num, digest, "png", tok)
        add(host, asset, num, digest, "jpg", tok)
        if jsonp_urls is not None:
            jsonp_urls.append(m.group(0))

    return pages


def _ext_of(url):
    ext = Path(urllib.parse.urlparse(url).path).suffix.lstrip(".").lower()
    return "jpg" if ext == "jpeg" else ext


def _normalize_orig(url):
    """Normalize orig URL from .jsonp to a fetchable https URL."""
    if url.startswith("http://"):
        url = "https://" + url[len("http://"):]
    return url


def read_jsonp(jsonp_url, sess):
    """Return (orig_url, page_size, is_blank) for a .jsonp page body.

    A blank page is an empty ``<div class="newpage">`` with no image. Scribd
    still counts it in the document, so the PDF needs a white page there.
    """
    try:
        _fetch_gate.wait()
        r = sess.get(jsonp_url, timeout=20)
        if not r.ok:
            return None, None, False
        text = r.text
        m = ORIG_URL_RE.search(text)
        if m:
            return _normalize_orig(m.group(1)), None, False
        dm = PAGE_DIMS_RE.search(text)
        dims = (int(dm.group(1)), int(dm.group(2))) if dm else None
        blank = "newpage" in text and "<img" not in text.lower()
        return None, dims, blank
    except Exception:
        return None, None, False


def resolve_orig(jsonp_url, sess):
    """Return the real image URL from a .jsonp page body, or None."""
    orig, _dims, _blank = read_jsonp(jsonp_url, sess)
    return orig


def probe_extension(jsonp_urls, sess, limit=3):
    """
    Read the real extension from a .jsonp page body (``orig="...jpg"``).

    Scribd chooses the format per page; probing a few gives a good default.
    """
    for url in list(jsonp_urls)[:limit]:
        orig = resolve_orig(url, sess)
        if orig:
            ext = _ext_of(orig)
            if ext in ("jpg", "png"):
                return ext
    return None


QUALITIES = ("high", "standard")


def normalize_quality(value):
    """Map user input to a supported quality. Defaults to high."""
    v = (value or "").strip().lower()
    if v in ("standard", "std", "sd", "small", "smaller", "low", "fast"):
        return "standard"
    return "high"


def quality_rank(url, preferred_ext=None, quality="high"):
    """Lower is better: preferred host first, then the real extension."""
    host = urllib.parse.urlparse(url).hostname or ""
    ext = _ext_of(url)
    if quality == "standard":
        preferred_host = "html.scribdassets.com"
    else:
        preferred_host = "html.scribd.com"
    host_rank = 0 if host == preferred_host else (1 if host in ("html.scribd.com", "html.scribdassets.com") else 2)
    ext_rank = 0 if (preferred_ext and ext == preferred_ext) else (1 if ext == "png" else 2)
    return (host_rank, ext_rank)


def order_candidates(urls, preferred_ext=None, quality="high"):
    """Dedup and order candidates for quality and likely success."""
    seen, out = set(), []
    for u in urls:
        if u not in seen:
            seen.add(u)
            out.append(u)
    return sorted(out, key=lambda u: quality_rank(u, preferred_ext, quality))


def _is_challenge(resp):
    """Scribd's JS check is usually a 200 page; some edges use 406."""
    return resp.status_code == 406 or (
        resp.status_code == 200 and "<title>Client Challenge</title>" in resp.text
    )


def _manifest_get(sess, url):
    """GET a manifest chunk, letting a challenge response through for handling."""
    r = sess.get(url, timeout=30)
    if r.status_code != 200 and not _is_challenge(r):
        raise ScribdError(
            f"Embed fetch failed ({r.status_code}). "
            "Document may be private or deleted."
        )
    return r


def _manifest_html(sess, backend, url, doc_id):
    """GET a manifest chunk for a backend, minting/pinning as needed."""
    r = _manifest_get(sess, url)
    if not _is_challenge(r):
        return r.text, sess, backend

    # Another thread may have minted on this backend while we were in flight,
    # so retry once with the current jar before paying for a browser pass.
    if _apply_clearance(sess, backend):
        r = _manifest_get(sess, url)
        if not _is_challenge(r):
            return r.text, sess, backend

    # Mint on this backend. The browser runs through this backend's egress, so
    # the clearance cookie it gets is valid there.
    generation = clearance_generation(backend)
    if mint_clearance(doc_id, force=True, newer_than=generation, backend=backend):
        sess = new_manifest_session(backend=backend)
        r = _manifest_get(sess, url)
        if not _is_challenge(r):
            return r.text, sess, backend

    # Direct egress is beaten. Pin to the configured manifest proxy and stay
    # there: its cookie state is separate and must not be mixed with direct.
    # A genuinely clean proxy may not be challenged at all, so try it before
    # requiring a browser mint (proxy-only deployments often have no Chromium).
    fallback = _pin_fallback(backend)
    if fallback is not None:
        backend = fallback
        sess = new_manifest_session(backend=backend)
        r = _manifest_get(sess, url)
        if not _is_challenge(r):
            return r.text, sess, backend

        generation = clearance_generation(backend)
        if mint_clearance(doc_id, force=True, newer_than=generation, backend=backend):
            sess = new_manifest_session(backend=backend)
            r = _manifest_get(sess, url)
            if not _is_challenge(r):
                return r.text, sess, backend

    check_challenge(r.text)
    raise ScribdError(
        "Scribd kept returning its browser challenge after minting a clearance "
        "cookie. Retry, or check SCRIBD_MANIFEST_PROXY."
    )


def build_manifest(
    doc_id,
    want_first=1,
    want_last=None,
    proxy=None,
    quality="high",
    manifest_proxy=None,
):
    """Resolve image URL candidates for the requested page range."""
    quality = normalize_quality(quality)
    if manifest_proxy is not None:
        set_manifest_proxy(manifest_proxy)
    pages, tokens = {}, set()
    jsonp_urls, direct_exts = [], {}
    page_count = None
    start = 1
    backend = _backend_for(proxy) if proxy else _active_backend()
    sess = new_manifest_session(backend=backend)

    for _ in range(200):  # hard stop, mirrors "while True" but can't spin forever
        url = (
            f"https://www.scribd.com/embeds/{doc_id}/content"
            f"?start_page={start}&view_mode=scroll"
        )
        html, sess, backend = _manifest_html(sess, backend, url, doc_id)

        if page_count is None:
            m = PAGE_COUNT_RE.search(html)
            if m:
                page_count = int(m.group(1))

        harvest(html, pages, tokens, jsonp_urls, direct_exts)

        if page_count is None:
            break
        highest = max(pages) if pages else 0
        if highest >= page_count or start > page_count:
            break
        start = highest + 1 if highest else start + MANIFEST_CHUNK

    if not pages:
        raise ScribdError("No page images found in the embed manifest.")

    if tokens:
        set_token(max(tokens, key=len))

    # Learn the likely extension for this document; per-page fetch resolves
    # the exact orig URL for highest quality.
    preferred_ext = None
    if direct_exts:
        preferred_ext = max(direct_exts, key=direct_exts.get)
    elif jsonp_urls:
        preferred_ext = probe_extension(jsonp_urls, sess)

    page_count = page_count or max(pages)
    first = max(1, int(want_first or 1))
    last = page_count if not want_last else min(int(want_last), page_count)
    if first > last:
        raise ScribdError(f"Empty page range: {first}-{last} (document has {page_count} pages).")

    selected = {}
    for n, entry in pages.items():
        if not (first <= n <= last):
            continue
        urls = order_candidates(entry["urls"], preferred_ext, quality)
        selected[n] = {
            "urls": urls,
            "jsonp": entry.get("jsonp"),
            "preferred_ext": preferred_ext,
            "quality": quality,
        }
    if not selected:
        raise ScribdError(f"No pages matched the range {first}-{last}.")

    return selected, page_count


# --------------------------------------------------------------------------
# Page fetching
# --------------------------------------------------------------------------
def looks_like_image(data):
    return (
        data.startswith(b"\xff\xd8\xff")  # JPEG
        or data.startswith(b"\x89PNG\r\n\x1a\n")  # PNG
        or data.startswith(b"GIF87a")
        or data.startswith(b"GIF89a")
        or (data[:4] == b"RIFF" and data[8:12] == b"WEBP")
    )


def refresh_token(doc_id, old):
    """Fetch a new page token, serialized so threads don't invalidate each other."""
    with _refresh_lock:
        current = get_token()
        if current and current != old:
            # Another thread already refreshed while we waited.
            return current

        sess = new_manifest_session()
        try:
            _fetch_gate.wait()
            csrf_resp = sess.post(
                "https://www.scribd.com/csrf_token",
                json={"href": f"https://www.scribd.com/document/{doc_id}"},
                headers={"Content-Type": "application/json"},
                timeout=20,
            )
            csrf = csrf_resp.json().get("csrf_token")
            if not csrf:
                return old

            r = sess.post(
                f"https://www.scribd.com/document/{doc_id}/token",
                json={"current_token": old} if old else {},
                headers={
                    "Content-Type": "application/json",
                    "X-CSRF-Token": csrf,
                    "X-Requested-With": "XMLHttpRequest",
                },
                timeout=20,
            )
            if r.status_code == 200:
                tok = r.json().get("token")
                if tok:
                    set_token(tok)
                    return tok
        except Exception:
            pass
        return old


def _try_fetch(sess, doc_id, url, path, retries):
    """Fetch one URL into path. Returns (ok, last_error)."""
    last_err = None
    for attempt in range(retries):
        _fetch_gate.wait()  # don't compete with a browser mint on small boxes
        tok = get_token()
        full_url = f"{url}?token={tok}" if tok else url
        try:
            r = sess.get(full_url, timeout=60)
            if r.status_code in (403, 404):
                # Usually the wrong extension; just move to the next candidate.
                return False, f"HTTP {r.status_code} for {url}"
            if r.status_code == 401:
                new_tok = refresh_token(doc_id, tok)
                if new_tok and new_tok != tok:
                    # Retry this same URL with the fresh token.
                    continue
                return False, f"HTTP {r.status_code} for {url}"
            r.raise_for_status()
            if not looks_like_image(r.content):
                return False, f"Not an image: {url}"
            path.write_bytes(r.content)
            return True, None
        except Exception as e:
            last_err = e
            time.sleep(0.6 * (attempt + 1))
    return False, str(last_err)


def write_blank_page(path, dims=None):
    """Render a white page for a genuinely blank page in the document."""
    from PIL import Image

    w, h = dims or (1275, 1650)
    w = max(1, min(int(w), 20000))
    h = max(1, min(int(h), 20000))
    Image.new("RGB", (w, h), "white").save(path, "PNG")
    return path


def fetch_page(sess, doc_id, num, entry, dest, retries=3):
    """
    Fetch one page at the highest available quality.

    ``entry`` is either a dict from build_manifest (``urls`` + ``jsonp``) or a
    plain list of URL candidates for backwards compatibility.
    """
    dest.mkdir(parents=True, exist_ok=True)

    for cached in dest.glob(f"{num:04d}.*"):
        if cached.stat().st_size > 0:
            return cached

    if isinstance(entry, dict):
        urls = list(entry.get("urls") or [])
        jsonp = entry.get("jsonp")
        preferred = entry.get("preferred_ext")
        quality = normalize_quality(entry.get("quality"))
    else:
        urls, jsonp, preferred, quality = list(entry), None, None, "high"

    # Requested-quality host first, the other host as fallback; correct
    # extension first inside each host.
    candidates = order_candidates(urls, preferred, quality)

    last_err = None
    seen = set()

    def attempt(url):
        nonlocal last_err
        if url in seen:
            return None
        seen.add(url)
        path = dest / f"{num:04d}{Path(urllib.parse.urlparse(url).path).suffix or '.jpg'}"
        ok, err = _try_fetch(sess, doc_id, url, path, retries)
        if ok:
            return path
        last_err = err
        return None

    for url in candidates:
        hit = attempt(url)
        if hit:
            return hit

    # Last resort: read the exact orig URL from this page's .jsonp. A body with
    # no image is a real blank page, not a failure.
    if jsonp:
        orig, dims, blank = read_jsonp(jsonp, sess)
        if orig:
            hit = attempt(orig)
            if hit:
                return hit
        if blank:
            return write_blank_page(dest / f"{num:04d}.png", dims)

    raise ScribdError(f"page {num} failed: {last_err}")


def fetch_pages(doc_id, pages, dest, jobs=8, on_progress=None, proxy=None):
    """Fetch every page in ``pages`` into ``dest``. Returns (done, failed)."""
    import concurrent.futures as cf

    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    done, failed = {}, []
    total = len(pages)
    finished = {"n": 0}

    def work(item):
        num, urls = item
        try:
            done[num] = fetch_page(
                thread_session(f"https://www.scribd.com/document/{doc_id}", proxy=proxy),
                doc_id,
                num,
                urls,
                dest,
            )
        except Exception as e:
            failed.append((num, str(e)))
        finally:
            with _lock:
                finished["n"] += 1
                n = finished["n"]
            if on_progress:
                try:
                    on_progress(n, total, num)
                except Exception:
                    pass

    workers = max(1, min(int(jobs or 8), total))
    with cf.ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(work, it) for it in sorted(pages.items())]
        for f in cf.as_completed(futures):
            f.result()

    return done, failed


# --------------------------------------------------------------------------
# Assembly
# --------------------------------------------------------------------------
def to_pdf(images, out_path):
    from PIL import Image
    import img2pdf

    try:
        out_path.write_bytes(img2pdf.convert([str(p) for p in images]))
        return
    except Exception:
        pass

    first, *rest = [Image.open(p).convert("RGB") for p in images]
    first.save(
        out_path,
        "PDF",
        resolution=150.0,
        save_all=True,
        append_images=rest,
        quality=90,
        optimize=True,
    )


def is_valid_pdf(path, min_bytes=1024):
    """A real PDF starts with %PDF and ends near %%EOF."""
    try:
        p = Path(path)
        if p.stat().st_size < min_bytes:
            return False
        with p.open("rb") as fh:
            head = fh.read(5)
            fh.seek(-2048, 2)
            tail = fh.read()
        return head == b"%PDF-" and b"%%EOF" in tail
    except Exception:
        return False


def download(
    doc_id,
    out_path,
    first=1,
    last=None,
    jobs=8,
    tmp_dir=None,
    on_progress=None,
    on_manifest=None,
    proxy=None,
    quality="high",
    manifest_proxy=None,
):
    """Resolve, fetch and assemble a PDF. Returns (out_path, fetched, failed)."""
    quality = normalize_quality(quality)
    if manifest_proxy is not None:
        set_manifest_proxy(manifest_proxy)
    out_path = Path(out_path)
    tmp_dir = (
        Path(tmp_dir)
        if tmp_dir
        else Path("scribd_pages") / f"{doc_id}_{quality}"
    )

    pages, total = build_manifest(
        doc_id, first, last, proxy=proxy, quality=quality
    )
    if on_manifest:
        on_manifest(len(pages), total)

    done, failed = fetch_pages(
        doc_id, pages, tmp_dir, jobs=jobs, on_progress=on_progress, proxy=proxy
    )
    images = [done[n] for n in sorted(done)]
    if not images:
        raise ScribdError("No pages could be downloaded.")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    to_pdf(images, out_path)

    if not is_valid_pdf(out_path):
        raise ScribdError("Assembled PDF failed validation.")

    return out_path, len(images), failed
