/* claude-worksheet の外の置き場（Cloudflare Worker + D1）。仕様は docs/worksheet.md の「外に置く・リンクの形」。
 *
 *   開く人（URL の token = 128 ビット。期限の中なら何度でも開け、何度でも送れる）
 *     GET  /worksheet.js            頁の JavaScript（lib/worksheet.js と同じもの。公開の手順が埋める）
 *     GET  /w/<token>/              置いた頁（CSP・Referrer-Policy・X-Robots-Tag・Cache-Control を付ける）
 *     GET  /w/<token>/info.json     {id, title, via: "link"}（id は URL の token。ワークシートの ID は見せない）
 *     POST /w/<token>/reply         {"value": …}（厳密な JSON）。大きすぎる 413・件数の上限 429・知らない／期限切れ 404
 *   手元の常駐とコマンド（Authorization: Bearer <秘密のトークン>。無い・違うときは、口の有無も見せないよう 404）
 *     PUT    /api/worksheets         置く {id, title, html, expires, max_bytes, max_replies, links: [{token, name}]}
 *     GET    /api/replies?via=link&after=N[&limit=M]   seq が N より後の返答。N 以前の返答は、受け取った印として消す
 *     DELETE /api/worksheets/<ID>    止める（頁・リンク・未回収の返答ごと消す）
 *   cron（1 時間ごと）: 期限の来たワークシートを、リンク・返答ごと消す。
 *
 * D1 に置くのは token の SHA-256 だけ（D1 が読まれても、そこから URL は作れない）。秘密のトークンは Worker の secret API_TOKEN。
 * この JavaScript は makeWorker(頁の JavaScript) で Worker を作る（index.mjs が公開の手順の埋めた worksheet_js.mjs を渡す）。
 */

export const ID_RE = /^[A-Za-z0-9_-]{22}$/;
export const VIAS = ["link", "login", "owner"]; // 返答の流れ。段 2 で入るのは link だけ（login・owner は段 3 が足す）
export const MAX_HTML_BYTES = 1024 * 1024;      // 置ける頁は 1 ファイルの HTML、1 MiB まで
export const MAX_EXPIRES = 30 * 86400;          // 期限の上限（30 日）。時計のずれの分 5 分を足して受ける
export const MAX_LINKS = 20;
export const BODY_SLACK = 8192;                  // 返答の POST の本文に、max_bytes に足して許す分（{"value": …} の枠）
const MIN_API_TOKEN = 32;                        // secret がこれより短ければ、/api は全部 404（入れ忘れ・入れ間違い）
const PAGE_LIMIT = 100;                          // /api/replies の 1 回の件数の上限

// 外の頁は https の script・style・img・font を許す（仕様）。返答を送れる先は同じ origin だけ
export const PAGE_CSP = "default-src 'self'; script-src 'self' 'unsafe-inline' https:; style-src 'self' 'unsafe-inline' data: https:; " +
  "img-src 'self' data: blob: https:; font-src 'self' data: https:; connect-src 'self'; form-action 'self'; " +
  "frame-ancestors 'none'; base-uri 'none'";
export const PAGE_HEADERS = {
  "Content-Security-Policy": PAGE_CSP,
  "Referrer-Policy": "no-referrer",
  "X-Robots-Tag": "noindex",
  "Cache-Control": "no-store",
  "X-Content-Type-Options": "nosniff",
};

const enc = new TextEncoder();
const bytes = (s) => enc.encode(s).length;
const now = () => Math.floor(Date.now() / 1000);
const cps = (s) => [...s].length; // 字数はコードポイントで（手元の Python と同じ数え方。絵文字を 2 と数えない）

function json(status, data, extra) {
  return new Response(JSON.stringify(data), {
    status,
    headers: Object.assign({ "Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store",
      "X-Robots-Tag": "noindex" }, extra || {}),
  });
}

function text(status, body, ctype, extra) {
  return new Response(body, {
    status,
    headers: Object.assign({ "Content-Type": ctype || "text/plain; charset=utf-8", "Cache-Control": "no-store",
      "X-Robots-Tag": "noindex" }, extra || {}),
  });
}

const notFound = () => text(404, "not found");

async function sha256hex(s) {
  const d = new Uint8Array(await crypto.subtle.digest("SHA-256", enc.encode(s)));
  return Array.from(d, (b) => b.toString(16).padStart(2, "0")).join("");
}

// 秘密のトークンの比べ方: 両方の SHA-256 を、長さによらず全部比べる（時間で中身を推せないように）
async function authorized(request, env) {
  const secret = typeof env.API_TOKEN === "string" ? env.API_TOKEN : "";
  if (secret.length < MIN_API_TOKEN) return false;
  const h = request.headers.get("Authorization") || "";
  const m = h.match(/^Bearer ([^\s]+)$/);
  if (!m) return false;
  const [a, b] = await Promise.all([sha256hex(m[1]), sha256hex(secret)]);
  let diff = 0;
  for (let i = 0; i < a.length; i++) diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return diff === 0;
}

// 厳密な JSON の値か（1e400 のように JSON.parse で Infinity になる数、対になっていないサロゲートは断る。
// 受け取った手元で、受信箱の本文を、ほかの読み手が読めない JSON にしないため）
const LONE = /[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?:^|[^\uD800-\uDBFF])[\uDC00-\uDFFF]/;
function strictValue(v, depth) {
  if (depth > 64) return false;
  if (v === null || typeof v === "boolean") return true;
  if (typeof v === "number") return Number.isFinite(v);
  if (typeof v === "string") return !LONE.test(v);
  if (Array.isArray(v)) return v.every((x) => strictValue(x, depth + 1));
  if (typeof v === "object") return Object.keys(v).every((k) => !LONE.test(k) && strictValue(v[k], depth + 1));
  return false;
}

async function linkFor(env, token) {
  if (!ID_RE.test(token)) return null;
  const row = await env.DB.prepare(
    "SELECT w.id AS id, w.title AS title, w.expires AS expires, w.max_bytes AS max_bytes, w.max_replies AS max_replies, " +
    "l.name AS name FROM links l JOIN worksheets w ON w.id = l.ws_id WHERE l.token_hash = ?1"
  ).bind(await sha256hex(token)).first();
  if (!row || row.expires <= now()) return null; // 期限切れは読むときに断る（消すのは cron）
  return row;
}

async function servePage(env, token, rest, request) {
  const link = await linkFor(env, token);
  if (!link) return notFound();
  if (rest === "") return new Response(null, { status: 301, headers: { Location: `/w/${token}/`, "Cache-Control": "no-store" } });
  if (rest === "/info.json") return json(200, { id: token, title: link.title, via: "link" });
  const row = await env.DB.prepare("SELECT html FROM worksheets WHERE id = ?1").bind(link.id).first();
  if (!row) return notFound();
  return text(200, request.method === "HEAD" ? null : row.html, "text/html; charset=utf-8", PAGE_HEADERS);
}

// 本文を max バイトまで読む。超えたら読むのをやめて null（Content-Length の無い chunked の POST でも、上限の先を読まない）
async function readCapped(request, max) {
  if (!request.body) return "";
  const reader = request.body.getReader();
  const chunks = [];
  let n = 0;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    n += value.byteLength;
    if (n > max) {
      await reader.cancel().catch(() => {});
      return null;
    }
    chunks.push(value);
  }
  const all = new Uint8Array(n);
  let o = 0;
  for (const c of chunks) { all.set(c, o); o += c.byteLength; }
  return new TextDecoder().decode(all);
}

async function acceptReply(env, token, request, url) {
  // ほかのサイトの頁から送らせない: Origin が同じで、JSON の Content-Type のものだけ（ほかの origin からは preflight が要り、
  // この口は CORS を返さない）
  if (request.headers.get("Origin") !== url.origin) return json(403, { ok: false, error: "受け付けない送り元" });
  const ctype = (request.headers.get("Content-Type") || "").split(";")[0].trim().toLowerCase();
  if (ctype !== "application/json") return json(403, { ok: false, error: "Content-Type は application/json だけ" });
  const link = await linkFor(env, token);
  if (!link) return json(404, { ok: false, error: "このワークシートは無い（期限切れか、止めた）" });
  const limit = link.max_bytes;
  const declared = Number(request.headers.get("Content-Length") || "0");
  if (declared > limit + BODY_SLACK) return json(413, { ok: false, error: `大きすぎる（${limit} バイトまで）` });
  const raw = await readCapped(request, limit + BODY_SLACK);
  if (raw === null) return json(413, { ok: false, error: `大きすぎる（${limit} バイトまで）` });
  let msg;
  try { msg = JSON.parse(raw); } catch (e) { return json(400, { ok: false, error: "JSON として読めない" }); }
  if (!msg || typeof msg !== "object" || Array.isArray(msg) || !("value" in msg)) return json(400, { ok: false, error: "value が無い" });
  if (!strictValue(msg.value, 0)) return json(400, { ok: false, error: "JSON として読めない（NaN・Infinity・壊れた文字）" });
  const value = JSON.stringify(msg.value);
  const size = bytes(value);
  if (size > limit) return json(413, { ok: false, error: `大きすぎる（${size} バイト。${limit} バイトまで）` });
  // 保存と数え上げを 1 つのトランザクションで、同じ条件（件数の上限・期限）で（同時に送られても上限を越えず、
  // 片方だけが効いて数と中身が食い違わない）
  const t = now();
  const res = await env.DB.batch([
    env.DB.prepare("INSERT INTO replies (ws_id, via, name, value, at) SELECT ?1, 'link', ?2, ?3, ?4 " +
      "WHERE EXISTS (SELECT 1 FROM worksheets WHERE id = ?1 AND replies < max_replies AND expires > ?4)")
      .bind(link.id, link.name, value, t),
    env.DB.prepare("UPDATE worksheets SET replies = replies + 1 WHERE id = ?1 AND replies < max_replies AND expires > ?2")
      .bind(link.id, t),
  ]);
  if (!res[0].meta || res[0].meta.changes !== 1) {
    return json(429, { ok: false, error: `このワークシートは返答がいっぱい（${link.max_replies} 件まで）` });
  }
  return json(200, { ok: true });
}

function badPut(msg) { return json(400, { ok: false, error: msg }); }

async function putWorksheet(env, request) {
  let w;
  try { w = JSON.parse(await request.text()); } catch (e) { return badPut("JSON として読めない"); }
  if (!w || typeof w !== "object") return badPut("形が正しくない");
  const t = now();
  if (typeof w.id !== "string" || !ID_RE.test(w.id)) return badPut("id が正しくない");
  if (typeof w.title !== "string" || cps(w.title) > 200) return badPut("title が正しくない");
  if (typeof w.html !== "string" || bytes(w.html) > MAX_HTML_BYTES) return badPut(`html が無いか、${MAX_HTML_BYTES} バイトを超える`);
  if (!Number.isInteger(w.expires) || w.expires <= t || w.expires > t + MAX_EXPIRES + 300) return badPut("expires が正しくない");
  if (!Number.isInteger(w.max_bytes) || w.max_bytes < 1 || w.max_bytes > 1024 * 1024) return badPut("max_bytes が正しくない");
  if (!Number.isInteger(w.max_replies) || w.max_replies < 1 || w.max_replies > 10000) return badPut("max_replies が正しくない");
  if (!Array.isArray(w.links) || w.links.length < 1 || w.links.length > MAX_LINKS) return badPut("links が正しくない");
  const seen = new Set();
  for (const l of w.links) {
    if (!l || typeof l.token !== "string" || !ID_RE.test(l.token) || seen.has(l.token)) return badPut("links の token が正しくない");
    seen.add(l.token);
    if (l.name !== null && l.name !== undefined && (typeof l.name !== "string" || !l.name || cps(l.name) > 40 ||
        /[\u0000-\u001f\u007f-\u009f]/.test(l.name))) return badPut("links の name が正しくない");
  }
  const exists = await env.DB.prepare("SELECT 1 AS x FROM worksheets WHERE id = ?1").bind(w.id).first();
  if (exists) return json(409, { ok: false, error: "その id はもうある" });
  const stmts = [env.DB.prepare(
    "INSERT INTO worksheets (id, title, html, created, expires, max_bytes, max_replies, replies) VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, 0)"
  ).bind(w.id, w.title, w.html, t, w.expires, w.max_bytes, w.max_replies)];
  for (const l of w.links) {
    stmts.push(env.DB.prepare("INSERT INTO links (token_hash, ws_id, name) VALUES (?1, ?2, ?3)")
      .bind(await sha256hex(l.token), w.id, l.name || null));
  }
  try {
    await env.DB.batch(stmts); // まとめて 1 つのトランザクション（リンクの欠けたワークシートを残さない）
  } catch (e) {
    return json(409, { ok: false, error: "置けない（token が重なった）" });
  }
  return json(200, { ok: true, id: w.id, expires: w.expires });
}

async function listReplies(env, url) {
  const via = url.searchParams.get("via") || "link";
  if (!VIAS.includes(via)) return badPut("via が正しくない");
  const afterText = url.searchParams.get("after") || "0";
  if (!/^[0-9]{1,15}$/.test(afterText)) return badPut("after が正しくない");
  const after = Number(afterText);
  let limit = Number(url.searchParams.get("limit") || PAGE_LIMIT);
  if (!Number.isInteger(limit) || limit < 1) limit = PAGE_LIMIT;
  limit = Math.min(limit, PAGE_LIMIT);
  // 手元の続きの位置が、置き場の振った最大の seq より先なら、D1 を作り直した（seq が振り直された）。消さずに 409 で
  // 手元に位置を 0 に戻させる（古い位置のままだと、新しい返答を「受け取った印」として消してしまう）
  if (after > 0) {
    const hi = await env.DB.prepare("SELECT seq FROM sqlite_sequence WHERE name = 'replies'").first();
    if (!hi || after > hi.seq) return json(409, { ok: false, reset: true, error: "続きの位置が置き場より先（D1 を作り直した）" });
    // after 以前は手元が受け取った印。置き場に返答を残しておく時間を短くする
    await env.DB.prepare("DELETE FROM replies WHERE via = ?1 AND seq <= ?2").bind(via, after).run();
  }
  const rows = await env.DB.prepare(
    "SELECT seq, ws_id, via, name, value, at FROM replies WHERE via = ?1 AND seq > ?2 ORDER BY seq LIMIT ?3"
  ).bind(via, after, limit + 1).all();
  const list = (rows.results || []).map((r) => ({ seq: r.seq, worksheet: r.ws_id, via: r.via, name: r.name, value: r.value, at: r.at }));
  const more = list.length > limit;
  return json(200, { replies: list.slice(0, limit), more });
}

async function deleteWorksheet(env, id) {
  if (!ID_RE.test(id)) return badPut("id が正しくない");
  const res = await env.DB.batch([
    env.DB.prepare("DELETE FROM replies WHERE ws_id = ?1").bind(id),
    env.DB.prepare("DELETE FROM links WHERE ws_id = ?1").bind(id),
    env.DB.prepare("DELETE FROM worksheets WHERE id = ?1").bind(id),
  ]);
  const gone = res[2] && res[2].meta ? res[2].meta.changes : 0;
  return json(200, { ok: true, deleted: gone > 0 });
}

export async function purgeExpired(env, at) {
  const t = at === undefined ? now() : at;
  const res = await env.DB.batch([
    env.DB.prepare("DELETE FROM replies WHERE ws_id IN (SELECT id FROM worksheets WHERE expires <= ?1)").bind(t),
    env.DB.prepare("DELETE FROM links WHERE ws_id IN (SELECT id FROM worksheets WHERE expires <= ?1)").bind(t),
    env.DB.prepare("DELETE FROM worksheets WHERE expires <= ?1").bind(t),
  ]);
  return res[2] && res[2].meta ? res[2].meta.changes : 0;
}

export function makeWorker(pageJs) {
  return {
    async fetch(request, env) {
      const url = new URL(request.url);
      const path = url.pathname;
      const method = request.method;
      if (path.startsWith("/api/")) {
        if (!(await authorized(request, env))) return notFound();
        if (path === "/api/worksheets" && method === "PUT") return putWorksheet(env, request);
        if (path === "/api/replies" && method === "GET") return listReplies(env, url);
        const m = path.match(/^\/api\/worksheets\/([^/]+)$/);
        if (m && method === "DELETE") return deleteWorksheet(env, m[1]);
        return notFound();
      }
      if (path === "/worksheet.js" && (method === "GET" || method === "HEAD")) {
        return text(200, method === "HEAD" ? null : pageJs, "text/javascript; charset=utf-8", { "X-Content-Type-Options": "nosniff" });
      }
      const m = path.match(/^\/w\/([A-Za-z0-9_-]{22})(\/|\/info\.json|\/reply)?$/);
      if (!m) return notFound();
      const rest = m[2] || "";
      if (rest === "/reply") return method === "POST" ? acceptReply(env, m[1], request, url) : notFound();
      if (method !== "GET" && method !== "HEAD") return notFound();
      return servePage(env, m[1], rest === "/" ? "/" : rest, request);
    },
    async scheduled(event, env, ctx) {
      const p = purgeExpired(env);
      if (ctx && ctx.waitUntil) ctx.waitUntil(p);
      await p;
    },
  };
}
