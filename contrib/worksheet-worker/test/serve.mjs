/* 手元の試験用に Worker を 127.0.0.1 の空いている port で動かす（tests/worksheet_test.py が put・取りに行く係を通しで試す）。
 * 秘密のトークンは標準入力の 1 行目で受け取る（引数・環境に載せない）。準備ができたら {"url", "runtime"} を 1 行出し、
 * 標準入力が閉じたら終わる。Cloudflare には触らない。
 */
import { createInterface } from "node:readline";
import { makeHarness } from "./harness.mjs";

const rl = createInterface({ input: process.stdin });
const it = rl[Symbol.asyncIterator]();
const first = await it.next();
const token = first.done ? "" : first.value.trim();
const h = await makeHarness(token);
const url = await h.listen();
process.stdout.write(JSON.stringify({ url, runtime: h.runtime }) + "\n");
for await (const _ of it) { /* 閉じるまで待つ */ }
await h.close();
process.exit(0);
