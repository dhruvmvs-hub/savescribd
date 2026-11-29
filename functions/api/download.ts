import { PDFDocument } from 'pdf-lib';

const UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36";
const IMG_RE = /https?:\/\/(?:html\.scribdassets\.com|html\.scribd\.com)\/([0-9a-z]+)\/images\/(\d+)-([0-9a-f]+)\.jpg(?:\?token=([A-Za-z0-9._\-]+))?/g;
const JSONP_RE = /https?:\/\/(?:html\.scribdassets\.com|html\.scribd\.com)\/([0-9a-z]+)\/pages\/(\d+)-([0-9a-f]+)\.jsonp(?:\?token=([A-Za-z0-9._\-]+))?/g;
const PAGE_COUNT_RE = /"page_count"\s*:\s*(\d+)/;

async function buildManifest(docId: string, maxPages = 100) {
  const pages: Record<number, string> = {};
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

    let m: RegExpExecArray | null;
    while ((m = IMG_RE.exec(html)) !== null) {
      const [, asset, num, digest] = m;
      pages[parseInt(num, 10)] = `https://html.scribdassets.com/${asset}/images/${num}-${digest}.jpg`;
    }

    while ((m = JSONP_RE.exec(html)) !== null) {
      const [, asset, num, digest] = m;
      const n = parseInt(num, 10);
      if (!pages[n]) {
        pages[n] = `https://html.scribdassets.com/${asset}/images/${num}-${digest}.jpg`;
      }
    }

    if (pageCount === null) break;
    const pageNums = Object.keys(pages).map(Number);
    const highest = pageNums.length ? Math.max(...pageNums) : 0;
    if (highest >= pageCount || start > pageCount || (maxPages && highest >= maxPages)) break;
    start = highest ? highest + 1 : start + 20;
  }

  return { pages, pageCount: pageCount || Object.keys(pages).length };
}

export async function onRequestGet(context: any) {
  const reqUrl = new URL(context.request.url);
  const rawId = reqUrl.searchParams.get("id") || reqUrl.searchParams.get("url");

  if (!rawId) {
    return new Response(JSON.stringify({ error: "Missing document id or url" }), {
      status: 400,
      headers: { "Content-Type": "application/json" }
    });
  }

  const idMatch = rawId.match(/(?:document|doc|presentation|embeds)\/(\d+)/i) || rawId.match(/\b(\d{7,12})\b/);
  const docId = idMatch ? idMatch[1] : null;

  if (!docId) {
    return new Response(JSON.stringify({ error: "Invalid document ID" }), {
      status: 400,
      headers: { "Content-Type": "application/json" }
    });
  }

  let docTitle = reqUrl.searchParams.get("title") || `scribd_${docId}`;
  docTitle = docTitle.replace(/[^a-zA-Z0-9_-]/g, "_");

  try {
    const { pages, pageCount } = await buildManifest(docId, 100);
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
          try {
            const r = await fetch(pages[num], {
              headers: { "User-Agent": UA, "Referer": "https://www.scribd.com/" }
            });
            if (r.ok) {
              const buf = await r.arrayBuffer();
              return { num, buf };
            }
          } catch {}
          return null;
        })
      );

      for (const res of results) {
        if (res && res.buf) {
          try {
            const embedded = await pdfDoc.embedJpg(res.buf);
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
