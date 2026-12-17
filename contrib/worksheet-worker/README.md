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
claude-worksheet deploy --host ws.example.com --dry-run   # 打つコマンドを見るだけ
claude-worksheet deploy --host ws.example.com
```

前提:

- `npx`（node）。wrangler は `npx --yes wrangler@4` で取る（`$CLAUDE_WORKSHEET_WRANGLER` で別のコマンドにできる）。
- Cloudflare の認証: 環境変数 `CLOUDFLARE_API_TOKEN`・`CLOUDFLARE_ACCOUNT_ID`。環境に無ければ `~/.config/claude-kitty/worksheet/cloudflare.env`（`KEY=VALUE` の行。600）から読む。値は出さない。トークンに要る権限: Workers Scripts の編集、D1 の編集、ゾーンの Workers Routes の編集（カスタムドメイン）。
- ホスト名のゾーンが、そのアカウントの Cloudflare にあること（カスタムドメインは、そのゾーンに DNS の記録と証明書を作る）。

`deploy` がすること:

1. D1 を作る（`wrangler d1 list --json` に名前が無ければ `wrangler d1 create <名前>`。名前は `--name`、既定 `claude-worksheet`）
2. リポジトリの外（`$XDG_STATE_HOME/claude-kitty/worksheet/deploy/`）に `wrangler.toml` と Worker の写しを作る（ホスト名・D1 の uuid はここにだけ書く）
3. スキーマを入れる（`wrangler d1 execute <名前> --remote --file schema.sql`）
4. 秘密のトークンを、無ければ作って `~/.config/claude-kitty/worksheet/token`（600）に置く
5. Worker を公開する（`wrangler deploy`。カスタムドメインと cron は `wrangler.toml` に）
6. 同じトークンを Worker の secret `API_TOKEN` に入れる（`wrangler secret put API_TOKEN`。値は標準入力で渡す）
7. `~/.config/claude-kitty/worksheet/worker.json` に `{"url": "https://<ホスト>"}` を書く

secret を公開のあとに入れるのは、まだ無い Worker に secret を入れると wrangler が下書きの Worker を作ろうとするため。入るまでの間、Worker は `/api` を全部 404 にする。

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
