# Deployment runbook — Oracle account 2

This is the live backend for savescribd.com.

| | |
| --- | --- |
| Host | Linux VPS (Ubuntu 24.04 aarch64, 2 vCPU / 12 GB) |
| SSH | `ubuntu@<vps-ip>` with your deploy key |
| App | `/srv/scribd` (owner `scribd`) |
| venv | `/srv/scribd/.venv` |
| Browser | `/srv/scribd/.playwright` (Chromium 1255) |
| Service | `scribd-api.service` (enabled, `127.0.0.1:4322`) |
| Env | `/etc/scribd-api.env` (mode 600, root) |
| Cache | `/srv/scribd/downloads`, 40 GiB LRU |

## Updating the code

```sh
# from the repo root
scp -i ~/.ssh/<key> scribd_core.py api_server.py scribd-dl.py requirements.txt \
  ubuntu@<vps-ip>:/tmp/scribd-deploy/
ssh -i ~/.ssh/<key> ubuntu@<vps-ip> \
  'sudo install -m 644 -o scribd -g scribd /tmp/scribd-deploy/*.py /srv/scribd/ \
   && sudo systemctl restart scribd-api'
```

Bump `CACHE_VERSION` in `api_server.py` whenever page assembly changes, otherwise
old PDFs keep being served.

## Verifying

```sh
# on the host
TOKEN=$(sudo sed -n 's/^API_TOKEN=//p' /etc/scribd-api.env)
curl -sS -o /tmp/t.pdf -w '%{http_code} %{size_download} %{time_total}\n' \
  -H "Authorization: Bearer $TOKEN" \
  'http://127.0.0.1:4322/api/download?id=514223544&quality=high'
sudo -u scribd /srv/scribd/.venv/bin/python -c \
  'import pypdf;print(len(pypdf.PdfReader("/tmp/t.pdf").pages))'
```

Expected: `200`, ~106 MB, 397 pages. Fresh builds take ~15 s; a mint adds ~9 s
once per `SCRIBD_CLEARANCE_TTL` (600 s).

## Public access

The service is loopback-only. Cloudflare Tunnel publishes it as
`api.savescribd.com` → `http://127.0.0.1:4322` (Zero Trust → Networks → Tunnels →
the existing tunnel → Public Hostname). The Pages function then uses:

```
SCRIBD_API_URL=https://api.savescribd.com
SCRIBD_API_TOKEN=<value from /etc/scribd-api.env>
```

`SCRIBD_API_TOKEN` must be a Pages **secret**, never a public variable.

## Things to know

- **Do not harden the unit past `ProtectSystem=full`.** Chromium needs a
  writable home and dies at launch with `SIGTRAP` under `strict` or
  `NoNewPrivileges`. Re-test a real download after any unit change.
- Port 80 was freed by retiring the old screenshot service
  (`savescribd.service`, files kept in `/home/ubuntu/savescribd`). Do not
  re-enable it; it produces blank pages after ~3.
- A 397-page high build is ~15 s, under Cloudflare's 100 s proxy limit. If a
  future change makes builds slower than that, switch to an async job API
  instead of raising timeouts.
- Cleared cookies are IP-bound. If this host ever moves behind another egress,
  its clearance state must be re-minted there; never copy the jar.
