/* Worker を手元だけで動かす台（テストと test/serve.mjs が使う）。Cloudflare には触らない。
 *
 * 動かし方は 2 つ。miniflare（workerd。本物の Workers の実行環境）が入っていればそれを使い（`npm install`）、
 * 無ければ node の中で、D1 を node:sqlite で真似て動かす（node 22.5 以上。npm から何も取らずに回るように）。
 * $WORKSHEET_WORKER_RUNTIME=miniflare|node で選べる（miniflare を選んで入っていなければ失敗）。
 */
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const HERE = dirname(fileURLToPath(import.meta.url));
export const WORKER_DIR = join(HERE, "..");
export const REPO = join(WORKER_DIR, "..", "..");
export const PAGE_JS = readFileSync(join(REPO, "lib", "worksheet.js"), "utf8");
export const SCHEMA = readFileSync(join(WORKER_DIR, "schema.sql"), "utf8");

// schema.sql を文ごとに（D1 の exec は 1 行 1 文を前提にするので、prepare で 1 つずつ流す）
export function schemaStatements(text) {
  return text.split("\n").map((l) => l.replace(/--.*$/, "")).join("\n")
    .split(";").map((s) => s.trim()).filter(Boolean);
}

// ---- node:sqlite で D1 を真似る（prepare・bind・first・all・run・batch だけ） -------------------------
class Stmt {
  constructor(db, sql, args) { this.db = db; this.sql = sql; this.args = args || []; }
  bind(...a) { return new Stmt(this.db, this.sql, a); }
  _exec() {
    const st = this.db.prepare(this.sql);
    if (/^\s*select\b/i.test(this.sql)) {
      return { success: true, results: st.all(...this.args).map((r) => ({ ...r })), meta: { changes: 0 } };
    }
    const r = st.run(...this.args);
    return { success: true, results: [], meta: { changes: Number(r.changes), last_row_id: Number(r.lastInsertRowid) } };
  }
  async run() { return this._exec(); }
  async all() { return this._exec(); }
  async first(col) {
    const r = this.db.prepare(this.sql).get(...this.args);
    if (!r) return null;
    const o = { ...r };
    return col ? o[col] : o;
  }
}

class FakeD1 {
  constructor(db) { this.db = db; }
  prepare(sql) { return new Stmt(this.db, sql); }
  async batch(stmts) {
    this.db.exec("BEGIN");
    try {
      const out = stmts.map((s) => s._exec());
      this.db.exec("COMMIT");
      return out;
    } catch (e) {
      this.db.exec("ROLLBACK");
      throw e;
    }
  }
}

async function nodeHarness(apiToken) {
  const { DatabaseSync } = await import("node:sqlite");
  const { makeWorker } = await import(join(WORKER_DIR, "src", "worker.mjs"));
  const db = new DatabaseSync(":memory:");
  for (const s of schemaStatements(SCHEMA)) db.exec(s);
  const env = { DB: new FakeD1(db), API_TOKEN: apiToken };
  const worker = makeWorker(PAGE_JS);
  return {
    runtime: "node",
    env,
    async fetch(url, init) { return worker.fetch(new Request(url, init), env, {}); },
    async sql(q, ...binds) { return (await env.DB.prepare(q).bind(...binds).all()).results; },
    async cron() { await worker.scheduled({ cron: "17 * * * *", scheduledTime: Date.now() }, env, { waitUntil() {} }); },
    async listen() {
      const http = await import("node:http");
      const server = http.createServer(async (req, res) => {
        const chunks = [];
        for await (const c of req) chunks.push(c);
        const body = chunks.length ? Buffer.concat(chunks) : undefined;
        const headers = new Headers();
        for (const [k, v] of Object.entries(req.headers)) if (typeof v === "string") headers.set(k, v);
        const r = await worker.fetch(new Request(`http://${req.headers.host}${req.url}`, {
          method: req.method, headers, body: ["GET", "HEAD"].includes(req.method) ? undefined : body,
        }), env, {});
        const out = Buffer.from(await r.arrayBuffer());
        const h = {};
        r.headers.forEach((v, k) => { h[k] = v; });
        res.writeHead(r.status, h);
        res.end(req.method === "HEAD" ? undefined : out);
      });
      await new Promise((ok) => server.listen(0, "127.0.0.1", ok));
      this._server = server;
      return `http://127.0.0.1:${server.address().port}`;
    },
    async close() { if (this._server) await new Promise((ok) => this._server.close(ok)); db.close(); },
  };
}

async function miniflareHarness(apiToken) {
  const { Miniflare } = await import(join(WORKER_DIR, "node_modules", "miniflare", "dist", "src", "index.js"));
  const src = (f) => readFileSync(join(WORKER_DIR, "src", f), "utf8");
  const opts = {
    modules: [
      { type: "ESModule", path: join(WORKER_DIR, "src", "index.mjs"), contents: src("index.mjs") },
      { type: "ESModule", path: join(WORKER_DIR, "src", "worker.mjs"), contents: src("worker.mjs") },
      { type: "ESModule", path: join(WORKER_DIR, "src", "worksheet_js.mjs"), contents: `export default ${JSON.stringify(PAGE_JS)};` },
    ],
    modulesRoot: WORKER_DIR,
    compatibilityDate: "2025-06-01",
    d1Databases: ["DB"],
    bindings: apiToken === undefined ? {} : { API_TOKEN: apiToken },
    host: "127.0.0.1",
    port: 0,
  };
  let mf = new Miniflare(opts);
  const base = (await mf.ready).toString().replace(/\/$/, "");
  const db = await mf.getD1Database("DB");
  for (const s of schemaStatements(SCHEMA)) await db.prepare(s).run();
  return {
    runtime: "miniflare",
    async fetch(url, init) {
      // dispatchFetch は Host を URL から作る。テストの URL（http://ws.test/…）を、そのまま Worker に見せる
      return mf.dispatchFetch(url, init);
    },
    async sql(q, ...binds) { return (await db.prepare(q).bind(...binds).all()).results; },
    async cron() {
      const w = await mf.getWorker();
      await w.scheduled({ cron: "17 * * * *", scheduledTime: new Date() });
    },
    async listen() { return base; },
    async close() { await mf.dispose(); mf = null; },
  };
}

export async function miniflareAvailable() {
  try {
    await import(join(WORKER_DIR, "node_modules", "miniflare", "dist", "src", "index.js"));
    return true;
  } catch (e) {
    return false;
  }
}

export async function makeHarness(apiToken) {
  const want = process.env.WORKSHEET_WORKER_RUNTIME || (await miniflareAvailable() ? "miniflare" : "node");
  if (want === "miniflare") return miniflareHarness(apiToken);
  if (want === "node") return nodeHarness(apiToken);
  throw new Error(`WORKSHEET_WORKER_RUNTIME は miniflare か node: ${want}`);
}
