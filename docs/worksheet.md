# claude-worksheet（即興の HTML を置いて、返答をセッションで受け取る）

セッションが即興で作った HTML の頁（ワークシート）を置き、開いた人がその頁で操作した結果（返答）を、置いたセッションが claude-relay の受信箱で受け取る。`claude-show` は見せるだけ、`claude-worksheet` は見せて返答を受け取る。

置き方は 2 つ。**手元**（この PC の Chrome の窓に開く。口は 127.0.0.1）と、**外**（Cloudflare の Worker の置き場に置き、URL を人に渡す）。頁から見た作りはどちらも同じで、頁は `worksheet.send(…)` を呼ぶだけ。

> この文書は 3 段で作る計画の仕様。段ごとに実装し、まだ無い段は節の頭に【段 N・まだ無い】と書く。実装が入ったら札を外す。

## 全体の形

```
セッション                       常駐（claude-worksheet serve）           開く人のブラウザ
claude-worksheet show a.html ──→ 127.0.0.1:<port> で頁を配る ←──────── 手元の Chrome（claude-show の窓）
                                  返答を受ける → 受信箱（claude-relay）
claude-worksheet put a.html ───→ Worker に置く（秘密のトークン）
                                  30 秒ごとに Worker へ返答を取りに行く    Worker（頁を配る・返答を預かる）←── 外の人
                                  → 受信箱（claude-relay）
```

- 返答は、置いたセッションの役割の受信箱（`inbox/<役割>/`）に入り、いまの relay の hook（UserPromptSubmit / Stop）と、止まっているセッションを起こす仕組みで届く。
- 外から手元へ入る口は開けない。外の分は、手元の常駐が Worker に取りに行く。
- 常駐は `show`・`put` が要るときに起動し、生きているワークシートが無くなったら終わる。

## 頁の側（worksheet.js）

即興の HTML に足すのは 2 行。

```html
<script src="/worksheet.js"></script>
<button onclick="worksheet.send({choice: 'B', note: memo.value})">送る</button>
```

- `worksheet.send(value)`: `value`（JSON にできる値）を返答として送る。Promise を返す（成功で `{ok: true}`、失敗で reject）。頁の隅に「送りました」「送れませんでした（理由）」を 3 秒出す。何度でも送れ、送った分は全部届く（上書きしない）。
- `worksheet.comments()`: コメントのモードを入れる。頁の文字を選ぶと「コメント」の小さなボタンが出て、書くと頁の右下の一覧にたまる。「まとめて送る」で、たまった全部を 1 つの返答として送る。1 件は `{where, quote, comment}`（`where` = 選んだ所の直前の見出しを上から並べたもの、`quote` = 選んだ文字。200 字で切る）。返答の `value` は `{comments: [...]}`。
- `worksheet.info`: `{id, title, via}`（`via` は `local`・`link`・`login`）。
- `<script src="/worksheet.js">` を書いていない頁も置ける（読むだけの頁）。

## 返答が届く形

受信箱には、ツールからの知らせ（`via: "claude-worksheet"`）として入り、次の枠で渡る。

```
<relay-message from="claude-worksheet" id="…" at="…" reply_note="返信不要">
worksheet: k3f9a2…（配色の案）
via: link
sender: 未確認（リンク: tanaka）
{"choice": "B", "note": "見出しはもう少し濃く"}
</relay-message>
```

- 本文の頭の 3 行（`worksheet:`・`via:`・`sender:`）は常駐が書く。頁の JavaScript は書き換えられない。4 行目からが返答の JSON。
- `sender` の値:

| via | sender | 扱い |
|---|---|---|
| `local` | `手元の窓` | この PC で開いた頁への記入。頁の中身（見せた資料）への直しの求めとして扱ってよい。権限・設定・外への送り出しに関わることは、ペインでユーザーに確認する |
| `link` | `未確認（リンク）`、相手ごとのリンクなら `未確認（リンク: <名前>）` | 意見として読む |
| `login` | `確認済み: <メールアドレス>` | 意見として読む |
| `login`（本人のアドレス） | `確認済み・本人: <メールアドレス>` | ユーザーの指示として扱ってよい。権限・設定に関わることは、ペインで確認する |

- 返答 1 件の大きさは、設定の `relay.max_bytes`（既定 16384 バイト）まで。超えたら頁に「大きすぎる」と出し、届けない。多すぎる返答は relay の rate（既定 600 秒に 30 通）で断る。
- 届け先の役割は、`show`・`put` を打ったペインの役割。その役割が `relay.receivers` に無ければ、`show`・`put` は置く前に終了コード 2 で断り、足し方を 1 行出す。

## コマンド

```
claude-worksheet show FILE [--title T] [--expires 24h]            手元に開く
claude-worksheet put FILE --link [--to NAME…] [--title T] [--expires 24h]   外に置く（リンクの形）【段 2】
claude-worksheet put FILE [--to EMAIL…] …                          外に置く（ログインの形）【段 3】
claude-worksheet list [--json]                                    生きているワークシート
claude-worksheet revoke ID                                        期限の前に止める
claude-worksheet serve                                            常駐（ふつうは show・put が起動する）
```

- `ID` は 128 ビットの乱数（URL に使える 22 字）。推測できない。
- `--expires` は `30m`・`24h`・`7d` の形。既定は 24 時間、上限は 30 日。期限が来たら頁も未回収の返答も消え、URL は 404 になる。
- 状態は `$XDG_STATE_HOME/claude-kitty/worksheet/`（`<ID>/meta.json`・`<ID>/page.html`・`serve.json` = 常駐の pid と port）。フォルダは 700、ファイルは 600。
- `show` の出力は JSON 1 行（`id`・`url`・`expires_at`・`shown`）。`put` は `id`・`urls`（`--to` があれば名前ごと）・`expires_at`。

### 手元（show）

- 常駐が `127.0.0.1` の空いている port で待ち、`http://127.0.0.1:<port>/w/<ID>/` を `claude-show` で開く（置き場所・入力先の扱いは claude-show のとおり）。
- 常駐が受けるのは、`Host` が `127.0.0.1:<port>` で、返答の POST は `Origin` が同じ・`Content-Type: application/json` のものだけ（ほかのサイトの頁から手元の口へ送らせないため）。合わなければ 403。知らない ID・期限切れ・止めた ID は 404。
- 頁を閉じても、期限までは開き直せる（`claude-show <url>`）。

### 外に置く・リンクの形（put --link）【段 2・まだ無い】

- 置き場は Worker（`contrib/worksheet-worker/`）。ホスト・トークンは設定ファイルで、リポジトリには書かない。

| 口 | だれが | 通し方 |
|---|---|---|
| `GET /w/<token>/`、`GET /worksheet.js`、`POST /w/<token>/reply` | 開く人 | URL の `token`（128 ビット）。期限の中なら何度でも開け、何度でも送れる（開いただけでは使い切らない。Slack などがプレビューで取りに来ても影響しない） |
| `PUT /api/worksheets`、`GET /api/replies?after=…`、`DELETE /api/worksheets/<ID>` | 手元の常駐とコマンド | `Authorization: Bearer <秘密のトークン>`。無い・違うときは 404 |

- `--to NAME…` を付けると、名前ごとに別の `token` の URL を出す。返答の `sender` に、どの名前のリンクから来たかが付く。付けなければ共用の URL 1 本。
- 保存は D1（書いた直後に読めるため。KV は一覧に出るまで遅れることがある）。期限切れは、読むときに断り、1 時間ごとの cron で消す。
- 配る頁に付けるヘッダ: `Content-Security-Policy`（`connect-src 'self'`・`form-action 'self'`・`frame-ancestors 'none'`。script・style・img・font は https を許す）、`Referrer-Policy: no-referrer`、`X-Robots-Tag: noindex`、`Cache-Control: no-store`。
- 置ける頁は 1 ファイルの HTML、1 MiB まで（画像は data: で埋めるか、https の外の場所を指す）。
- **置く前の点検**: HTML の中に、秘密の値らしい文字列（`sk-`・`ghp_`・`Bearer ` に続く長い英数字、`-----BEGIN … PRIVATE KEY-----`）、手元のパス（`/home/`・`/var/home/`・`/Users/`）、メールアドレスがあれば、置かずに終了コード 2 で、行番号と種類を出す。確認して置くなら `--checked` を付ける。
- 常駐は、外に置いたワークシートが生きている間、30 秒ごとに `GET /api/replies?after=<前回の続き>` で返答を取り、受信箱に入れる。続きの位置は状態に残す（常駐が落ちても、次に起きたとき続きから取る。同じ返答を 2 回入れない）。常駐が動いていなければ、`claude-worksheet` のどのコマンドも起こし直す。relay の hook も、外に置いた生きているワークシートがあって常駐がいなければ、起こし直す。
- 秘密のトークンは `~/.config/claude-kitty/worksheet/`（700・600）。値はファイル・出力・ログに書かない。

### 外に置く・ログインの形（put）【段 3・まだ無い】

- Cloudflare Access を、置き場の `/l/*` に付ける。ログインは、メールに届く 1 回かぎりのコード。持続は 1 か月（同じブラウザなら、その間に置かれた別のワークシートもログインなしで開ける）。リンクの形の `/w/*` と、機械の口 `/api/*` は Access の外。
- `GET /l/<ID>/`・`POST /l/<ID>/reply`: Worker が `Cf-Access-Jwt-Assertion` を検証する（署名 RS256・`iss`・`aud`・`exp`・`nbf`。鍵は Access の certs の口から取り、`kid` で選ぶ）。通らなければ 403。メールアドレスは、検証した JWT の `email` だけを使う。
- `--to EMAIL…` を付けると、そのアドレスだけが開ける（ほかは Access を通っても 403）。付けなければ、Access が通した人は開ける。
- 本人のアドレスは設定（`worksheet.owner_emails`）に書く。一致した返答だけ、`sender` が `確認済み・本人: …` になる。
- 段 3 が入ったら、`put` の初期値はログインの形。段 3 までは `--link` が必須（無ければ終了コード 2 で断る。初期値があとから変わらないように）。

## 受入条件

### 段 1（手元）

| # | 条件 | 確認のしかた |
|---|---|---|
| A1 | `show` が頁を 127.0.0.1 で配り、ID が 22 字で毎回違う | 単体テスト `worksheet_test.py::show_serves_page` |
| A2 | 頁から `worksheet.send({…})` 相当の POST を送ると、打った役割の受信箱に、頭の 3 行（via: local・sender: 手元の窓）つきで 1 通入る | 単体テスト `::reply_reaches_inbox`（偽の受信箱） |
| A3 | `Host`・`Origin`・`Content-Type` が合わない POST は 403、知らない ID・期限切れ・`revoke` のあとは 404 | 単体テスト `::rejects_foreign_origin`・`::expired_is_404`・`::revoked_is_404` |
| A4 | `relay.max_bytes` を超える返答は断り、受信箱に入らない | 単体テスト `::too_large_is_refused` |
| A5 | 打った役割が `relay.receivers` に無ければ、`show` は置かずに終了コード 2 | 単体テスト `::refuses_role_not_receiver` |
| A6 | 枠が `from="claude-worksheet"`・`reply_note="返信不要"` で、本文の頭の 3 行を、返答の中身で偽れない（返答の JSON に改行や `sender:` を入れても、頭の 3 行は常駐の書いたもの） | 単体テスト `relay_test.py` に足す `::worksheet_frame`・`worksheet_test.py::header_not_spoofable` |
| A7 | 生きているワークシートが無くなったら常駐が終わり、`serve.json` が消える | 単体テスト `::serve_exits_when_idle` |
| A8 | 実際の窓: `claude-worksheet show` で開いた頁で、2 か所を選んでコメントし「まとめて送る」と、開いたセッションに 2 件が 1 通で届く | 動かして確認（CDP で頁を操作し、受信箱で読む） |

### 段 2（置き場とリンクの形）

| # | 条件 | 確認のしかた |
|---|---|---|
| B1 | Worker: 秘密のトークンなしの `/api/*` は 404。置いた頁が `/w/<token>/` で配られ、ヘッダ 4 つが付く | Worker の単体テスト（miniflare か `wrangler dev`） |
| B2 | Worker: 返答が保存され、`GET /api/replies?after=` で 1 回ずつ取れる。期限切れ・`DELETE` のあとは `/w/<token>/` が 404 | Worker の単体テスト |
| B3 | `--to a b` で URL が 2 本出て、返答の `sender` が `未確認（リンク: a）` になる | 単体テスト `::per_recipient_links` |
| B4 | 置く前の点検が、秘密らしい文字列・手元のパス・メールアドレスで断り、`--checked` で通す | 単体テスト `::precheck_*` |
| B5 | 常駐が落ちて起き直しても、同じ返答を 2 回入れない | 単体テスト `::pull_resumes_from_cursor` |
| B6 | 実際の置き場: 置いた URL を別の端末のブラウザで開いて送ると、30 秒ほどで、置いたセッションに `未確認（リンク）` で届く。`revoke` のあとは開けない（24 時間の期限は、`--expires 1m` で確認する） | 動かして確認（公開の承認のあと） |

### 段 3（ログインの形）

| # | 条件 | 確認のしかた |
|---|---|---|
| C1 | Worker: JWT の無い・署名や `aud`・`exp` の合わない `/l/*` は 403。合えば `email` が返答に付く | Worker の単体テスト（テスト用の鍵で署名した JWT） |
| C2 | `--to` に無いアドレスは 403。`worksheet.owner_emails` のアドレスだけ `確認済み・本人` | Worker と手元の単体テスト |
| C3 | 実際の置き場: 1 回ログインしたブラウザで、あとから置いた別のワークシートが、ログインなしで開ける。返答に確認済みのアドレスが付く。通していないアドレスでは開けない | 動かして確認（ユーザーのブラウザで。Access の設定のあと） |
