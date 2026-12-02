# Astro Starter Kit: Basics

```sh
npm create astro@latest -- --template basics
```

> 🧑‍🚀 **Seasoned astronaut?** Delete this file. Have fun!

## 🚀 Project Structure

Inside of your Astro project, you'll see the following folders and files:

```text
/
├── public/
│   └── favicon.svg
├── src
│   ├── assets
│   │   └── astro.svg
│   ├── components
│   │   └── Welcome.astro
│   ├── layouts
│   │   └── Layout.astro
│   └── pages
│       └── index.astro
└── package.json
```

To learn more about the folder structure of an Astro project, refer to [our guide on project structure](https://docs.astro.build/en/basics/project-structure/).

## 🧞 Commands

All commands are run from the root of the project, from a terminal:

| Command                   | Action                                           |
| :------------------------ | :----------------------------------------------- |
| `npm install`             | Installs dependencies                            |
| `npm run dev`             | Starts local dev server at `localhost:4321`      |
| `npm run build`           | Build your production site to `./dist/`          |
| `npm run preview`         | Preview your build locally, before deploying     |
| `npm run astro ...`       | Run CLI commands like `astro add`, `astro check` |
| `npm run astro -- --help` | Get help using the Astro CLI                     |

## Downloader backend

The site calls a small Python API that resolves Scribd's page manifest and
assembles the PDF. No browser rendering is involved.

### Local development

```sh
python -m venv .venv
.venv\Scripts\activate        # Windows
pip install -r requirements.txt

python api_server.py           # http://127.0.0.1:4322
npm run dev                    # http://localhost:4321
```

Astro dev does not serve `functions/`, so `/api/download` falls back to the
local API on port 4322.

### Quality

| Value | Source | Typical 400-page PDF |
| --- | --- | --- |
| `high` (default) | `html.scribd.com` originals | ~106 MB |
| `standard` | `html.scribdassets.com` CDN images | ~39 MB |

### Running on a VPS

Image hosts (`html.scribd.com`, `html.scribdassets.com`) are not bot-protected,
but `www.scribd.com` (the embed manifest and token endpoints) is protected by
Fastly. That check is solved by a **real headed browser**, not by IP reputation
alone:

- headed Chromium passes in about two seconds, even on a datacenter IP;
- Playwright's headless shell is fingerprinted and stays challenged;
- plain HTTP clients (`requests` and `curl_cffi`) cannot solve the challenge by
  themselves. A clean IP may avoid it, but that is not reliable (and is why the
  proxy path below is a fallback, not the primary one).

`scribd_core.py` therefore mints and reuses a clearance cookie:

1. On a challenge it launches a headed Chromium through Playwright and loads the
   embed page once. On Linux, Xvfb is started automatically when there is no
   display.
2. It captures Fastly's clearance cookies plus the browser's exact user agent,
   caches them for `SCRIBD_CLEARANCE_TTL` seconds (default 600), and replays
   them through `curl_cffi` with a Chrome TLS fingerprint.
3. Page images and `.jsonp` requests stay direct, so the browser pass and the
   proxy are only used for the small manifest requests.

Install the browser once on the VPS:

```sh
pip install -r requirements.txt
python -m playwright install chromium
sudo python -m playwright install-deps chromium   # missing system libraries
sudo apt-get install -y xvfb                      # only if there is no display
```

Then start the API normally; the log shows one `Minting Scribd clearance...`
line followed by reuse:

```sh
python api_server.py
```

Set `SCRIBD_MINT_COOKIES=0` to disable the browser, or
`SCRIBD_BROWSER_HEADLESS=1` to try a headless build (vanilla headless Chromium
does not pass the challenge).

If the browser path is unavailable, route **only the manifest** through a clean
IP as a fallback:

```sh
SCRIBD_MANIFEST_PROXY=http://user:pass@residential-proxy:8080 python api_server.py
```

or, with the CLI:

```sh
python scribd-dl.py 854545646 --manifest-proxy http://127.0.0.1:18899
```

The proxy is a **sticky fallback**, not a per-request switch. Direct is tried
first; once it is challenged the process pins manifest traffic to the proxy and
stays there until restart. That matters because a clearance cookie is bound to
the egress IP that minted it: a direct cookie and a proxy cookie cannot share a
jar, and alternating between them produces 406 loops. Each egress path therefore
has its own cookie state, its own browser mint, and its own single-flight lock.
A genuinely clean proxy is tried with a plain request before any browser mint, so
proxy-only deployments do not need Chromium at all.

The same rule applies horizontally: three API hosts behind one domain have three
sets of cookies. Either stick clients to one host (`ip_hash` in nginx) or give
each host its own hostname/state. A cookie copied between hosts passes on the
minting host and fails on the others.

`SCRIBD_PROXY` (or `--proxy`) still routes everything through a proxy when that
is what you want.

### Production deployment

`deploy/` has a `systemd` unit, an env template, and an nginx config; the
repository root has a `Dockerfile` with Chromium, Xvfb, and fonts baked in.

```sh
# On the VPS, as root:
useradd -m scribd
mkdir -p /srv/scribd && chown scribd:scribd /srv/scribd
mkdir -p /srv/scribd/.cache && chown scribd:scribd /srv/scribd/.cache
# copy the app into /srv/scribd, then:
sudo -u scribd python3 -m venv /srv/scribd/.venv
sudo -u scribd /srv/scribd/.venv/bin/pip install -r /srv/scribd/requirements.txt
sudo -u scribd env PLAYWRIGHT_BROWSERS_PATH=/srv/scribd/.playwright \
  /srv/scribd/.venv/bin/python -m playwright install chromium
sudo env PLAYWRIGHT_BROWSERS_PATH=/srv/scribd/.playwright \
  /srv/scribd/.venv/bin/python -m playwright install-deps chromium
apt-get install -y xvfb

cp deploy/scribd-api.service /etc/systemd/system/
cp deploy/scribd-api.env.example /etc/scribd-api.env
chmod 600 /etc/scribd-api.env      # then set API_TOKEN and CACHE_MAX_BYTES
systemctl daemon-reload && systemctl enable --now scribd-api
```

The API binds `127.0.0.1` by default; nginx terminates TLS and is the only public
surface. Set `API_TOKEN` before exposing it, keep `MAX_JOBS` at 1-2 on a small
VPS, and enable `X_ACCEL_PREFIX=/_pdf/` only when nginx is in front and its
`location /_pdf/` alias points at the same `downloads/` directory (the env
template leaves it commented out so a bare `python api_server.py` still streams
PDFs itself).

The systemd unit deliberately stops at `ProtectSystem=full`: a headed Chromium
needs a writable home for its profile and crash database, and it dies at launch
(`SIGTRAP`) under `ProtectSystem=strict` or `NoNewPrivileges`. If you add
hardening of your own, re-test a real download afterwards, not just startup.

Cached PDFs get a small `.json` sidecar recording the cache format version, so a
build made by older page-assembly code is rebuilt once instead of being served
with a wrong page count. Bump `CACHE_VERSION` in `api_server.py` (or delete
`downloads/`) after changing how pages are assembled. `CACHE_MAX_BYTES` evicts
least-recently-used PDFs and never deletes one that is currently streaming.

On Cloudflare Pages, set `SCRIBD_API_URL=https://dl.example.com` (and
`SCRIBD_API_TOKEN` if the API requires one) so `functions/api/download.ts`
proxies to the VPS. Workers cannot run the browser mint, so the proxy is the
production path; without `SCRIBD_API_URL` the function falls back to resolving
the manifest itself (capped by an optional `maxPages` query parameter).

#### Cloudflare Tunnel instead of nginx

If a `cloudflared` tunnel already runs on the host, publish the API through it
and skip nginx and certificates entirely: add a Public Hostname in Zero Trust →
Networks → Tunnels pointing at `http://127.0.0.1:4322`. Cloudflare terminates
TLS, so `X_ACCEL_PREFIX` stays empty. Ordering matters — Cloudflare cuts an
origin request off at 100 s, and a 397-page high build takes ~15 s, so keep the
sync API only while builds stay well under that limit.

The container listens on `0.0.0.0:4322` and is unauthenticated until you set
`API_TOKEN`, so put it behind nginx (or a private network) and mount
`/srv/scribd/downloads` as a volume if the cache should survive restarts:

```sh
docker build -t savescribd-api .
docker run -d --name scribd-api -p 127.0.0.1:4322:4322 \
  -e API_TOKEN="$(openssl rand -hex 24)" \
  -e MAX_JOBS=2 -e CACHE_MAX_BYTES=21474836480 \
  -v scribd-downloads:/srv/scribd/downloads \
  savescribd-api
```

Set `X_ACCEL_PREFIX=/_pdf/` in the container only if nginx shares the downloads
path; the default lets Python stream the file.

### CLI

```sh
python scribd-dl.py 854545646
python scribd-dl.py https://www.scribd.com/document/514223544 -o book.pdf --quality standard
```

## 👀 Want to learn more?

Feel free to check [our documentation](https://docs.astro.build) or jump into our [Discord server](https://astro.build/chat).
