# claude-worksheet の外の置き場（Cloudflare Worker + D1）

`claude-worksheet put FILE --link` が頁を置き、開いた人の返答を預かる Worker。手元の常駐が 30 秒ごとに取りに来る（外から手元へ入る口は開けない）。仕様は [docs/worksheet.md](../../docs/worksheet.md) の「外に置く・リンクの形」。

このフォルダには**値を書かない**（公開するリポジトリのため）。ホスト名・アカウント ID・D1 の ID・秘密のトークンは、公開の手順がリポジトリの外に置く。

| ファイル | 中身 |
|---|---|
| `src/worker.mjs` | Worker の本体（`makeWorker(頁の JavaScript)`） |
| `src/index.mjs` | 入口。`src/worksheet_js.mjs`（`lib/worksheet.js` を埋めたもの）は公開の手順が作る |
| `schema.sql` | D1 の表（`worksheets`・`links`・`replies`）。何度入れても同じ |
| `wrangler.toml.example` | wrangler の設定のひな形（値なし） |
| `test/worker.test.mjs` | 単体テスト（受入条件 B1・B2・B5b） |
| `test/harness.mjs`・`test/serve.mjs` | 手元だけで Worker を動かす台（テストと、`tests/worksheet_test.py` の通しのテスト） |

## 口

| 口 | だれが | 通し方 |
|---|---|---|
| `GET /w/<token>/`・`GET /w/<token>/info.json`・`GET /worksheet.js`・`POST /w/<token>/reply` | 開く人 | URL の token（128 ビット）。期限の中なら何度でも |
| `PUT /api/worksheets`・`GET /api/replies?via=link&after=N`・`DELETE /api/worksheets/<ID>` | 手元の常駐とコマンド | `Authorization: Bearer <秘密のトークン>`。無い・違うときは 404 |

- D1 に置くのは token の SHA-256 だけ。`GET /api/replies?after=N` の N 以前の返答は、手元が受け取った印として消す。
- 返答は `put` が渡した大きさ（手元の `relay.max_bytes`）を超えると 413、件数の上限（既定 200）を超えると 429。
- 期限切れは読むときに断り（404）、1 時間ごとの cron（`17 * * * *`）が消す。

## テストの回し方（手元だけ。Cloudflare には触らない）

```sh
cd contrib/worksheet-worker
node --test test/worker.test.mjs          # node 22.5 以上なら、npm から何も取らずに回る（D1 は node:sqlite で真似る）
npm install                               # miniflare（workerd = 本物の Workers の実行環境）を入れると、
node --test test/worker.test.mjs          #   以後は miniflare で回る（node_modules はコミットしない）
WORKSHEET_WORKER_RUNTIME=node node --test test/worker.test.mjs   # 入れたあとで node の台を選ぶ
```

`python3 tests/run.py` もこのテストを回す（`Worksheet*WorkerJs`）。node が無ければ飛ばし、飛ばしたと出す。

## 公開の手順

公開は 1 回のコマンドで行う（何度打っても同じ所に落ちる。あるものは作り直さない）。

```sh
claude-worksheet deploy --host ws.example.com --dry-run   # 何も書かずに打つコマンドを見る（認証があれば、読むだけの調べは Cloudflare に打つ）
claude-worksheet deploy --host ws.example.com
```

前提:

- `npx`（node）。wrangler は確認した版に固めて `npx --yes wrangler@4.170.0` で取る（`$CLAUDE_WORKSHEET_WRANGLER` で別のコマンドにできる）。
- Cloudflare の認証: 環境変数 `CLOUDFLARE_API_TOKEN`・`CLOUDFLARE_ACCOUNT_ID`。環境に無ければ `~/.config/claude-kitty/worksheet/cloudflare.env`（`KEY=VALUE` の行。600）から読む。値は出さない。トークンに要る権限: Workers Scripts の編集、D1 の編集、ゾーンの Workers Routes の編集（カスタムドメイン）。0 の調べのために、ゾーンと DNS の記録の読み取りも要る。
- ホスト名のゾーンが、そのアカウントの Cloudflare にあること（カスタムドメインは、そのゾーンに DNS の記録と証明書を作る）。

`deploy` がすること:

0. ぶつかりを調べる（Cloudflare の API の読むだけの呼び出し）。そのホスト名の DNS の記録・Workers のカスタムドメイン、同じ名前の Worker・D1 のどれかがあって、この `deploy` が前に作ったもの（`deploy/owned.json` の印。作ったアカウント・Worker の名前・ホスト名・D1 の uuid。同じアカウントのときだけ効く）でなければ、何も書かずに終了コード 2 で、何がぶつかったかを出す。調べが失敗した（権限が無い・届かない）ときも進まない。wrangler は端末でないと、既存の DNS の記録やカスタムドメインを確認なしに上書きするため。上書きを通す `--force` は無い（要らないなら、人がダッシュボードで消してから打ち直す。`--name`・`--host` を変えてもよい）。`--dry-run` も、認証があればこの調べの結果まで出す。印を失ったら、自分が作ったものでも断る（ダッシュボードで消してから打ち直す）。ワイルドカードの DNS の記録・ルートは調べない
1. D1 を作る（前に作ったものがあれば使う。無ければ `wrangler d1 create <名前>`、uuid は API で読む。名前は `--name`、既定 `claude-worksheet`）
2. リポジトリの外（`$XDG_STATE_HOME/claude-kitty/worksheet/deploy/`）に `wrangler.toml` と Worker の写しを作る（ホスト名・D1 の uuid はここにだけ書く）
3. スキーマを入れる（`wrangler d1 execute <名前> --remote --file schema.sql`）
4. 秘密のトークンを、無ければ作って `~/.config/claude-kitty/worksheet/token`（600）に置く
5. Worker を公開する（`wrangler deploy`。カスタムドメインと cron は `wrangler.toml` に）
6. 同じトークンを Worker の secret `API_TOKEN` に入れる（`wrangler secret put API_TOKEN`。値は標準入力で渡す）
7. `~/.config/claude-kitty/worksheet/worker.json` に `{"url": "https://<ホスト>"}` を書く

secret を公開のあとに入れるのは、まだ無い Worker に secret を入れると wrangler が下書きの Worker を作ろうとするため。入るまでの間、Worker は `/api` を全部 404 にする。

`wrangler.toml` は `workers_dev = false`・`preview_urls = false`（`*.workers.dev` と版ごとの preview の URL を出さず、カスタムドメインだけで配る）。

**1 つの置き場（と秘密のトークン）を使うのは 1 台だけ。** 取りに行くと、置き場はそれより前の返答を消す。同じ置き場とトークンを 2 台で使うと、片方が取った返答をもう片方は受け取れず、返答が消える。

**無料枠と Rate Limiting**: 頁と返答の口（`/w/*`・`/worksheet.js`）は認証なしで、知らない人が叩いても Workers の要求数（と D1 の読み書き）の無料枠を使う（知らない token は D1 を 1 回引いて 404）。気になるなら、そのゾーンに Rate Limiting のルール（例: そのホスト名の `/w/` に、IP ごとに 10 秒で 20 回まで）を足す。

手元の設定（`~/.config/claude-kitty/worksheet/`。フォルダ 700・ファイル 600）:

| ファイル | 中身 | 作るもの |
|---|---|---|
| `worker.json` | `{"url": "https://<ホスト>"}` | deploy |
| `token` | 秘密のトークン（1 行） | deploy（無ければ作る） |
| `cloudflare.env` | `CLOUDFLARE_API_TOKEN`・`CLOUDFLARE_ACCOUNT_ID` | 人が置く（deploy だけが読む） |

トークンを替えるときは `token` を消して `deploy` を打ち直す（新しい値を作って secret も入れ直す）。

## 止める・消す

- 1 つのワークシート: `claude-worksheet revoke <ID>`（返答を取り切ってから、置き場から消す）。
- 置き場ごと: `npx wrangler delete --config $XDG_STATE_HOME/claude-kitty/worksheet/deploy/wrangler.toml`、D1 は `npx wrangler d1 delete <名前>`。
