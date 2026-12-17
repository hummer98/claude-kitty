/* claude-worksheet の Worker の単体テスト（docs/worksheet.md の受入条件 B1・B2・B5b）。
 * 回し方: このフォルダで `node --test test/`（miniflare が入っていれば workerd で、無ければ node:sqlite の真似の D1 で）。
 * Cloudflare には触らない。秘密のトークンはテストの中で作る使い捨ての値。
 */
import { test, before, after } from "node:test";
import assert from "node:assert/strict";
import { randomBytes } from "node:crypto";
import { makeHarness, PAGE_JS } from "./harness.mjs";

const API = "t".repeat(8) + randomBytes(24).toString("base64url"); // 使い捨て
const BASE = "http://ws.test";
const PAGE = "<!DOCTYPE html><html><head><title>頁</title><script src=\"/worksheet.js\"></script></head><body><h1>案</h1></body></html>";
let h;

const tok = () => randomBytes(16).toString("base64url"); // 22 字
const auth = (t) => ({ Authorization: `Bearer ${t === undefined ? API : t}` });
const nowSec = () => Math.floor(Date.now() / 1000);

async function put(over, token) {
  const w = Object.assign({
    id: tok(), title: "配色の案", html: PAGE, expires: nowSec() + 3600, max_bytes: 16384, max_replies: 200,
    links: [{ token: tok(), name: null }],
  }, over || {});
  const r = await h.fetch(`${BASE}/api/worksheets`, {
    method: "PUT", headers: Object.assign({ "Content-Type": "application/json" }, auth(token)), body: JSON.stringify(w),
  });
  return { r, w, j: await r.json().catch(() => null) };
}

async function reply(token, value, opts) {
  const o = opts || {};
  const body = o.raw !== undefined ? o.raw : JSON.stringify({ value });
  const r = await h.fetch(`${BASE}/w/${token}/reply`, {
    method: "POST",
    headers: Object.assign({ "Content-Type": "application/json", Origin: BASE }, o.headers || {}),
    body,
  });
  return { status: r.status, j: await r.json().catch(() => null) };
}

async function replies(after, via, token) {
  const q = new URLSearchParams({ after: String(after || 0) });
  if (via) q.set("via", via);
  const r = await h.fetch(`${BASE}/api/replies?${q}`, { headers: auth(token) });
  return { status: r.status, j: r.status === 200 ? await r.json() : null };
}

before(async () => { h = await makeHarness(API); console.log(`# runtime: ${h.runtime}`); });
after(async () => { await h.close(); });

test("B1: 秘密のトークンの無い・違う /api/* は 404", async () => {
  const { r } = await put({}, "");
  assert.equal(r.status, 404);
  assert.equal((await put({}, "x".repeat(40))).r.status, 404);
  for (const [method, path] of [["GET", "/api/replies?after=0"], ["DELETE", `/api/worksheets/${tok()}`], ["PUT", "/api/worksheets"],
    ["GET", "/api/nothing"]]) {
    const none = await h.fetch(`${BASE}${path}`, { method });
    assert.equal(none.status, 404, `${method} ${path}`);
    const wrong = await h.fetch(`${BASE}${path}`, { method, headers: auth(API + "x") });
    assert.equal(wrong.status, 404, `${method} ${path} wrong`);
    const basic = await h.fetch(`${BASE}${path}`, { method, headers: { Authorization: `Basic ${API}` } });
    assert.equal(basic.status, 404, `${method} ${path} basic`);
  }
  // 正しいトークンなら通る（知らない口は 404 のまま）
  assert.equal((await replies(0)).status, 200);
  assert.equal((await h.fetch(`${BASE}/api/nothing`, { headers: auth() })).status, 404);
});

test("B1: 置いた頁が /w/<token>/ で配られ、ヘッダ 4 つが付く", async () => {
  const { r, w, j } = await put();
  assert.equal(r.status, 200, JSON.stringify(j));
  const token = w.links[0].token;
  const page = await h.fetch(`${BASE}/w/${token}/`);
  assert.equal(page.status, 200);
  assert.equal(await page.text(), PAGE);
  assert.match(page.headers.get("Content-Type"), /^text\/html/);
  const csp = page.headers.get("Content-Security-Policy");
  for (const part of ["connect-src 'self'", "form-action 'self'", "frame-ancestors 'none'"]) assert.ok(csp.includes(part), part);
  for (const part of ["script-src 'self' 'unsafe-inline' https:", "img-src 'self' data: blob: https:", "font-src 'self' data: https:"]) {
    assert.ok(csp.includes(part), part);
  }
  assert.equal(page.headers.get("Referrer-Policy"), "no-referrer");
  assert.equal(page.headers.get("X-Robots-Tag"), "noindex");
  assert.equal(page.headers.get("Cache-Control"), "no-store");
  // 末尾の / が無ければ付けて移す。info.json は URL の token と題と通し方（ワークシートの ID は出さない）
  const redir = await h.fetch(`${BASE}/w/${token}`, { redirect: "manual" });
  assert.equal(redir.status, 301);
  assert.equal(redir.headers.get("Location"), `/w/${token}/`);
  const info = await h.fetch(`${BASE}/w/${token}/info.json`);
  assert.deepEqual(await info.json(), { id: token, title: "配色の案", via: "link" });
  // 頁の JavaScript（lib/worksheet.js と同じもの）
  const js = await h.fetch(`${BASE}/worksheet.js`);
  assert.equal(js.status, 200);
  assert.match(js.headers.get("Content-Type"), /javascript/);
  assert.equal(await js.text(), PAGE_JS);
  // 知らない token・形の違う道は 404。D1 には token そのものを置かない（SHA-256 だけ）
  assert.equal((await h.fetch(`${BASE}/w/${tok()}/`)).status, 404);
  assert.equal((await h.fetch(`${BASE}/w/short/`)).status, 404);
  assert.equal((await h.fetch(`${BASE}/`)).status, 404);
  const rows = await h.sql("SELECT token_hash FROM links WHERE ws_id = ?1", w.id);
  assert.equal(rows.length, 1);
  assert.notEqual(rows[0].token_hash, token);
  assert.match(rows[0].token_hash, /^[0-9a-f]{64}$/);
  // 同じ ID は 2 回置けない。1 MiB を超える頁は置けない
  const again = await h.fetch(`${BASE}/api/worksheets`, { method: "PUT", headers: auth(), body: JSON.stringify(w) });
  assert.equal(again.status, 409);
  assert.equal((await put({ html: "x".repeat(1024 * 1024 + 1) })).r.status, 400);
  assert.equal((await put({ expires: nowSec() + 31 * 86400 })).r.status, 400);
  assert.equal((await put({ links: [] })).r.status, 400);
  // 字数はコードポイントで数える（絵文字 40 字の名前は通る）
  assert.equal((await put({ links: [{ token: tok(), name: "\u{1F600}".repeat(40) }] })).r.status, 200);
  assert.equal((await put({ links: [{ token: tok(), name: "\u{1F600}".repeat(41) }] })).r.status, 400);
  assert.equal((await put({ title: "\u{1F600}".repeat(200) })).r.status, 200);
});

test("B1: 秘密のトークンが短い（入れ忘れ・入れ間違い）なら /api は全部 404", async () => {
  for (const secret of ["short", "", undefined]) {
    const h2 = await makeHarness(secret);
    try {
      const r = await h2.fetch(`${BASE}/api/replies?after=0`, { headers: { Authorization: `Bearer ${secret || "x"}` } });
      assert.equal(r.status, 404, String(secret));
    } finally {
      await h2.close();
    }
  }
});

test("B2: 返答が保存され、GET /api/replies?after= で 1 回ずつ取れる", async () => {
  const a = tok(), b = tok();
  const { w } = await put({ links: [{ token: a, name: "a" }, { token: b, name: "b" }] });
  const start = (await replies(0)).j.replies.reduce((m, x) => Math.max(m, x.seq), 0);
  assert.deepEqual(await reply(a, { choice: "B", note: "見出しはもう少し濃く" }), { status: 200, j: { ok: true } });
  assert.equal((await reply(b, [1, 2, "三"])).status, 200);
  const got = await replies(start);
  assert.equal(got.status, 200);
  const mine = got.j.replies.filter((x) => x.worksheet === w.id);
  assert.equal(mine.length, 2);
  assert.deepEqual(mine.map((x) => [x.via, x.name, JSON.parse(x.value)]),
    [["link", "a", { choice: "B", note: "見出しはもう少し濃く" }], ["link", "b", [1, 2, "三"]]]);
  assert.ok(mine[0].seq < mine[1].seq);
  assert.ok(Number.isInteger(mine[0].at));
  // 続きの位置から先はもう無い（1 回ずつ）。after は受け取った印で、それ以前の返答は置き場から消える
  const last = mine[1].seq;
  assert.deepEqual((await replies(last)).j.replies, []);
  assert.equal((await h.sql("SELECT COUNT(*) AS n FROM replies WHERE ws_id = ?1", w.id))[0].n, 0);
  // 前の位置から取り直しても、消えたものは出ない（重ねて入れない）
  assert.deepEqual((await replies(start)).j.replies.filter((x) => x.worksheet === w.id), []);
  // 流れ（via）ごと。段 2 で入るのは link だけ
  assert.equal((await replies(0, "owner")).j.replies.length, 0);
  assert.equal((await replies(0, "nope")).status, 400);
  // 置き場の振った seq より先の位置（D1 を作り直した）は、消さずに 409 reset
  const ahead = await replies(last + 1000);
  assert.equal(ahead.status, 409);
  assert.equal((await replies(last)).status, 200);
  assert.equal((await replies("x")).status, 400);
});

test("B2: 多い返答は limit ごとに more で続く", async () => {
  const t = tok();
  await put({ links: [{ token: t, name: null }] });
  let start = (await replies(0)).j.replies.reduce((m, x) => Math.max(m, x.seq), 0);
  for (let i = 0; i < 5; i++) assert.equal((await reply(t, i)).status, 200);
  const r1 = await h.fetch(`${BASE}/api/replies?after=${start}&limit=3`, { headers: auth() });
  const j1 = await r1.json();
  assert.equal(j1.replies.length, 3);
  assert.equal(j1.more, true);
  const r2 = await h.fetch(`${BASE}/api/replies?after=${j1.replies[2].seq}&limit=3`, { headers: auth() });
  const j2 = await r2.json();
  assert.deepEqual(j2.replies.map((x) => JSON.parse(x.value)), [3, 4]);
  assert.equal(j2.more, false);
  assert.equal(j2.replies[0].name, null);
});

test("B2: 期限切れ・DELETE のあとは /w/<token>/ が 404。cron が消す", async () => {
  const t1 = tok(), t2 = tok();
  const one = (await put({ links: [{ token: t1, name: null }] })).w;
  const two = (await put({ links: [{ token: t2, name: null }] })).w;
  assert.equal((await h.fetch(`${BASE}/w/${t1}/`)).status, 200);
  assert.equal((await reply(t1, 1)).status, 200);
  // 期限切れ（期限を過去にする）: 頁も info も返答の口も 404
  await h.sql("UPDATE worksheets SET expires = ?1 WHERE id = ?2", nowSec() - 1, one.id);
  assert.equal((await h.fetch(`${BASE}/w/${t1}/`)).status, 404);
  assert.equal((await h.fetch(`${BASE}/w/${t1}/info.json`)).status, 404);
  assert.equal((await reply(t1, 2)).status, 404);
  await h.cron();
  for (const table of ["worksheets", "links", "replies"]) {
    const col = table === "worksheets" ? "id" : "ws_id";
    assert.equal((await h.sql(`SELECT COUNT(*) AS n FROM ${table} WHERE ${col} = ?1`, one.id))[0].n, 0, table);
  }
  assert.equal((await h.fetch(`${BASE}/w/${t2}/`)).status, 200); // 期限の中のものは残る
  // DELETE（revoke）: 頁・リンク・未回収の返答ごと消す
  assert.equal((await reply(t2, 1)).status, 200);
  const del = await h.fetch(`${BASE}/api/worksheets/${two.id}`, { method: "DELETE", headers: auth() });
  assert.deepEqual(await del.json(), { ok: true, deleted: true });
  assert.equal((await h.fetch(`${BASE}/w/${t2}/`)).status, 404);
  assert.equal((await reply(t2, 2)).status, 404);
  assert.equal((await h.sql("SELECT COUNT(*) AS n FROM replies WHERE ws_id = ?1", two.id))[0].n, 0);
  const again = await h.fetch(`${BASE}/api/worksheets/${two.id}`, { method: "DELETE", headers: auth() });
  assert.deepEqual(await again.json(), { ok: true, deleted: false });
});

test("返答の口: Origin・Content-Type が合わない POST は 403、形の誤りは 400", async () => {
  const t = tok();
  const { w } = await put({ links: [{ token: t, name: null }] });
  assert.equal((await reply(t, 1, { headers: { Origin: "http://evil.example" } })).status, 403);
  assert.equal((await reply(t, 1, { headers: { Origin: "null" } })).status, 403);
  assert.equal((await reply(t, 1, { headers: { "Content-Type": "text/plain" } })).status, 403);
  assert.equal((await reply(t, null, { raw: "not json" })).status, 400);
  assert.equal((await reply(t, null, { raw: '{"x": 1}' })).status, 400);
  // 厳密な JSON でないもの（JSON.parse で Infinity になる数・対になっていないサロゲート）は 400
  for (const raw of ['{"value": 1e400}', '{"value": [-1e999]}', '{"value": "\\ud83d"}', '{"value": {"\\udc00": 1}}', '{"value": NaN}']) {
    assert.equal((await reply(t, null, { raw })).status, 400, raw);
  }
  assert.equal((await reply(t, "\u{1F600}")).status, 200); // 対になったものは通す
  assert.equal((await h.sql("SELECT COUNT(*) AS n FROM replies WHERE ws_id = ?1", w.id))[0].n, 1);
  assert.equal((await h.fetch(`${BASE}/w/${t}/reply`)).status, 404); // GET では受けない
});

test("B5b: put で渡した大きさを超える返答は 413、件数の上限を超えたら 429 で、保存しない", async () => {
  const t = tok();
  const { w } = await put({ max_bytes: 50, max_replies: 2, links: [{ token: t, name: null }] });
  const big = await reply(t, "x".repeat(60));
  assert.equal(big.status, 413);
  assert.match(big.j.error, /^大きすぎる/);
  assert.equal((await reply(t, "あ".repeat(17))).status, 413); // 数えるのは UTF-8 のバイト（51 + 引用符 2）
  // 本文そのものが上限＋枠の分より大きければ、読まずに 413
  assert.equal((await reply(t, null, { raw: "x".repeat(50 + 8192 + 1) })).status, 413);
  // Content-Length の無い（chunked の）本文でも、上限を超えたら読むのをやめて 413
  let pulled = 0;
  const endless = new ReadableStream({
    pull(c) { pulled += 1; if (pulled > 10000) { c.close(); return; } c.enqueue(new TextEncoder().encode("x".repeat(1024))); },
  });
  // workerd（miniflare）では、送り手が書いている途中で Worker が読むのをやめると、送り手の側は 413 を受け取る前に
  // 接続を切られることがある（ECONNRESET・EPIPE）。それも「上限の先を読まなかった」の結果として受ける
  try {
    const r = await h.fetch(`${BASE}/w/${t}/reply`, {
      method: "POST", duplex: "half", body: endless,
      headers: { "Content-Type": "application/json", Origin: BASE },
    });
    assert.equal(r.status, 413);
    await r.text();
  } catch (e) {
    if (h.runtime === "node" || !/ECONNRESET|EPIPE|other side closed/.test(String(e && e.cause))) throw e;
  }
  assert.ok(pulled < 10000, `読んだ塊 ${pulled}`);
  if (h.runtime === "node") assert.ok(pulled < 100, `読んだ塊 ${pulled}`); // 上限（約 8 KB）の先を読まない
  assert.equal((await h.sql("SELECT COUNT(*) AS n FROM replies WHERE ws_id = ?1", w.id))[0].n, 0);
  assert.equal((await reply(t, "x".repeat(48))).status, 200); // ちょうど 50 バイト
  assert.equal((await reply(t, 2)).status, 200);
  const full = await reply(t, 3);
  assert.equal(full.status, 429);
  assert.match(full.j.error, /このワークシートは返答がいっぱい/);
  assert.equal((await h.sql("SELECT COUNT(*) AS n FROM replies WHERE ws_id = ?1", w.id))[0].n, 2);
  assert.equal((await h.sql("SELECT replies FROM worksheets WHERE id = ?1", w.id))[0].replies, 2);
});
