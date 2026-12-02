import { PDFDocument } from 'pdf-lib';

const UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36";
const IMG_RE = /(https?:\/\/(?:html\.scribdassets\.com|html\.scribd\.com))\/([0-9a-z]+)\/images\/(\d+)-([0-9a-f]+)\.(jpe?g|png)(?:\?token=([A-Za-z0-9._\-]+))?/g;
const JSONP_RE = /(https?:\/\/(?:html\.scribdassets\.com|html\.scribd\.com))\/([0-9a-z]+)\/pages\/(\d+)-([0-9a-f]+)\.jsonp(?:\?token=([A-Za-z0-9._\-]+))?/g;
const PAGE_COUNT_RE = /"page_count"\s*:\s*(\d+)/;

// Workers cannot launch the headed Chromium that Fastly's challenge requires.
// When SCRIBD_API_URL is configured, proxy to the Python API (which can mint a
// clearance cookie) instead of resolving the manifest here.
async function proxyToApi(context: any, reqUrl: URL): Promise<Response | null> {
  const env =
    context.env || (globalThis as any).process?.env || {};
  const base = env.SCRIBD_API_URL || env.SCRIBD_API_BASE;
  if (!base) return null;

  let target: URL;
  try {
    target = new URL("/api/download", base);
  } catch {
    return new Response(JSON.stringify({ error: "SCRIBD_API_URL is invalid" }), {
      status: 500,
      headers: { "Content-Type": "application/json" }
    });
  }
  reqUrl.searchParams.forEach((value, key) => target.searchParams.set(key, value));

  const headers: Record<string, string> = {};
  const token = env.SCRIBD_API_TOKEN;
  if (token) headers.Authorization = `Bearer ${token}`;

  const upstream = await fetch(target.toString(), { headers });
  const out = new Headers();
  for (const key of [
    "content-type",
    "content-disposition",
    "x-document-quality",
    "cache-control"
  ]) {
    const value = upstream.headers.get(key);
    if (value) out.set(key, value);
  }
  out.set("Access-Control-Allow-Origin", "*");
  return new Response(upstream.body, { status: upstream.status, headers: out });
}

async function buildManifest(docId: string, maxPages = 9999, quality = "high") {
  const preferredHost = quality === "standard" ? "html.scribdassets.com" : "html.scribd.com";
  const pages: Record<number, string[]> = {};
  const jsonpUrls: string[] = [];
  const directExts: Record<string, number> = {};
  let pageCount: number | null = null;
  let start = 1;

  while (true) {
    const url = `https://www.scribd.com/embeds/${docId}/content?start_page=${start}&view_mode=scroll`;
    const res = await fetch(url, {
      headers: {
        "User-Agent": UA,
        "Accept": "*/*",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": "https://www.scribd.com/",
        "Sec-Fetch-Site": "cross-site",
        "Sec-Fetch-Mode": "no-cors",
        "Sec-Fetch-Dest": "image"
      }
    });

    if (!res.ok) {
      throw new Error(`Failed to fetch Scribd embed: ${res.status}`);
    }

    const html = await res.text();

    if (pageCount === null) {
      const pm = html.match(PAGE_COUNT_RE);
      if (pm) pageCount = parseInt(pm[1], 10);
    }

    const add = (n: number, candidate: string) => {
      const list = (pages[n] ||= []);
      if (!list.includes(candidate)) list.push(candidate);
    };

    // html.scribd.com serves the full-quality original; html.scribdassets.com
    // is the smaller CDN copy. Try the original first.
    const addBoth = (host: string, asset: string, num: string, digest: string, ext: string) => {
      const n = parseInt(num, 10);
      add(n, `https://html.scribd.com/${asset}/images/${num}-${digest}.${ext}`);
      add(n, `${host}/${asset}/images/${num}-${digest}.${ext}`);
    };

    let m: RegExpExecArray | null;
    IMG_RE.lastIndex = 0;
    while ((m = IMG_RE.exec(html)) !== null) {
      const [, host, asset, num, digest, ext] = m;
      addBoth(host, asset, num, digest, ext);
      const e = ext.toLowerCase() === "jpeg" ? "jpg" : ext.toLowerCase();
      directExts[e] = (directExts[e] || 0) + 1;
    }

    // The .jsonp name only carries the image hash, not the image extension.
    // Try both extensions; the wrong one returns 403 and is skipped.
    JSONP_RE.lastIndex = 0;
    while ((m = JSONP_RE.exec(html)) !== null) {
      const [, host, asset, num, digest] = m;
      addBoth(host, asset, num, digest, "png");
      addBoth(host, asset, num, digest, "jpg");
      jsonpUrls.push(m[0]);
    }

    if (pageCount === null) break;
    const pageNums = Object.keys(pages).map(Number);
    const highest = pageNums.length ? Math.max(...pageNums) : 0;
    if (highest >= pageCount || start > pageCount || (maxPages && highest >= maxPages)) break;
    start = highest ? highest + 1 : start + 20;
  }

  // Learn the document's real image format. Reading one .jsonp body is cheap
  // and avoids a wasted 403 for every page when it is not .png.
  let preferredExt: string | null = null;
  const extEntries = Object.entries(directExts);
  if (extEntries.length) {
    preferredExt = extEntries.sort((a, b) => b[1] - a[1])[0][0];
  } else if (jsonpUrls.length) {
    try {
      const r = await fetch(jsonpUrls[0], {
        headers: { "User-Agent": UA, "Referer": "https://www.scribd.com/" }
      });
      if (r.ok) {
        const body = await r.text();
        const om = body.match(/orig=\\?"(https?:\/\/[^"\\]+?\.(jpe?g|png))/);
        if (om) preferredExt = om[2].toLowerCase() === "jpeg" ? "jpg" : om[2].toLowerCase();
      }
    } catch {}
  }

  for (const list of Object.values(pages)) {
    list.sort((a, b) => {
      const rank = (u: string) => {
        const lower = u.toLowerCase();
        const hostRank = lower.includes(`//${preferredHost}/`) ? 0 : 1;
        const ext = lower.endsWith(".png") ? "png" : "jpg";
        const extRank = preferredExt ? (ext === preferredExt ? 0 : 1) : ext === "png" ? 0 : 1;
        return hostRank * 10 + extRank;
      };
      return rank(a) - rank(b);
    });
  }

  return { pages, pageCount: pageCount || Object.keys(pages).length, preferredExt };
}

export async function onRequestGet(context: any) {
  const reqUrl = new URL(context.request.url);

  const proxied = await proxyToApi(context, reqUrl);
  if (proxied) return proxied;

  const rawId = reqUrl.searchParams.get("id") || reqUrl.searchParams.get("url");

  if (!rawId) {
    return new Response(JSON.stringify({ error: "Missing document id or url" }), {
      status: 400,
      headers: { "Content-Type": "application/json" }
    });
  }

  const idMatch = rawId.match(/(?:document|doc|presentation|embeds|read)\/(\d+)/i) || rawId.match(/\b(\d{7,12})\b/);
  const docId = idMatch ? idMatch[1] : null;

  if (!docId) {
    return new Response(JSON.stringify({ error: "Invalid document ID" }), {
      status: 400,
      headers: { "Content-Type": "application/json" }
    });
  }

  const quality =
    (reqUrl.searchParams.get("quality") || "high").toLowerCase() === "standard"
      ? "standard"
      : "high";

  let docTitle = reqUrl.searchParams.get("title") || `scribd_${docId}`;
  docTitle = docTitle.replace(/[^a-zA-Z0-9_-]/g, "_");

  // The self-resolving fallback is not capped at 100 pages any more: a long
  // document used to stop at page 100 with no error. Callers can still pass a
  // smaller `maxPages` to limit work.
  const requestedMax = parseInt(reqUrl.searchParams.get("maxPages") || "", 10);
  const maxPages = Number.isFinite(requestedMax) && requestedMax > 0 ? requestedMax : 9999;

  try {
    const { pages, pageCount } = await buildManifest(docId, maxPages, quality);
    const pageNums = Object.keys(pages).map(Number).sort((a, b) => a - b);

    if (pageNums.length === 0) {
      return new Response(JSON.stringify({ error: "No document pages found" }), {
        status: 404,
        headers: { "Content-Type": "application/json" }
      });
    }

    const pdfDoc = await PDFDocument.create();

    const chunkSize = 5;
    for (let i = 0; i < pageNums.length; i += chunkSize) {
      const chunk = pageNums.slice(i, i + chunkSize);
      const results = await Promise.all(
        chunk.map(async (num) => {
          for (const url of pages[num]) {
            try {
              const r = await fetch(url, {
                headers: { "User-Agent": UA, "Referer": "https://www.scribd.com/" }
              });
              if (!r.ok) continue;

              const buf = await r.arrayBuffer();
              const head = new Uint8Array(buf.slice(0, 4));
              const isPng = head[0] === 0x89 && head[1] === 0x50 && head[2] === 0x4e && head[3] === 0x47;
              const isJpg = head[0] === 0xff && head[1] === 0xd8 && head[2] === 0xff;
              if (!isPng && !isJpg) continue;

              return { num, buf, isPng };
            } catch {}
          }
          return null;
        })
      );

      for (const res of results) {
        if (res && res.buf) {
          try {
            const embedded = res.isPng
              ? await pdfDoc.embedPng(res.buf)
              : await pdfDoc.embedJpg(res.buf);
            const p = pdfDoc.addPage([embedded.width, embedded.height]);
            p.drawImage(embedded, {
              x: 0,
              y: 0,
              width: embedded.width,
              height: embedded.height
            });
          } catch {}
        }
      }
    }

    if (pdfDoc.getPageCount() === 0) {
      return new Response(JSON.stringify({ error: "No readable pages could be extracted." }), {
        status: 404,
        headers: { "Content-Type": "application/json" }
      });
    }

    const pdfBytes = await pdfDoc.save();

    return new Response(pdfBytes, {
      status: 200,
      headers: {
        "Content-Type": "application/pdf",
        "Content-Disposition": `attachment; filename="${docTitle}.pdf"`,
        "Content-Length": pdfBytes.byteLength.toString(),
        "X-Document-Quality": quality,
        "Access-Control-Allow-Origin": "*"
      }
    });
  } catch (err: any) {
    return new Response(JSON.stringify({ error: err.message || "Failed to generate PDF" }), {
      status: 500,
      headers: { "Content-Type": "application/json" }
    });
  }
}
