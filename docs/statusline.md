# claude-statusline（ステータス行）

Claude Code のステータス行（`settings.json` の `statusLine`）に入れる 1 行のツールです。**入れるかは任意**で、`tools/install.sh` は既定では入れません（`--all` でも入れない）。

```
Opus | ctx 380k | sub: 2 | wait: 1 | 2d4h 41.2%
```

設定 `statusline.name: true` のときは、先頭にセッション名（状態の色つき）も出します。

```
dev-a | Opus | ctx 380k | sub: 2 | wait: 1 | 2d4h 41.2%
```

| 区切り | 中身 | 色 |
|---|---|---|
| 名前（`statusline.name: true` のときだけ。既定は出さない） | stdin の `session_name`（無ければ `<CLAUDE_CONFIG_DIR>/sessions/*.json` の `name` を `session_id` で探す。見つからなければ `?`） | claude-state の状態の色（`claude-state paint` と同じ。既定は待受中が橙 208、完了（未読）が緑、idle が灰） |
| モデル | `model.display_name` | なし |
| `ctx 380k` | いまの会話の長さ（文脈に入っているトークンの数。下の「会話の長さ」） | 既定は 20 万未満なし、20 万以上は淡い黄（186）、40 万以上はくすんだ橙（173） |
| `sub: N` | 動いているサブエージェントの数（`claude-state subagents` と同じ。0 なら省く） | 控えめな青（110） |
| `wait: N` | 自分の役割（claude-state の記録の `role`）の [claude-waits](waits.md) の登録中の待ちの数（0 なら省く。設定 `statusline.waits: false` で出さない） | なし |
| 週の使用量 | `rate_limits.seven_day` の残り時間（`2d4h`・`3h`・`59m`）と使った %（小数 1 桁まで） | % の整数部が 85 を超えたら橙（208）、95 を超えたら赤（196） |

- 名前は既定では出さない（Claude Code が入力欄の枠にセッション名を出すので、重なるため。状態はペインの背景色で見る）。今までの表示に戻すには `"statusline": {"name": true}`。名前を出さない設定でも、ほかの区切りが 1 つも無いとき（モデルも来ない入力など）は、行が空にならないよう名前（無ければ `?`。状態の色つき）を出す。「設定の誤り」はこの数に入れない。
- 名前を出さなくても、週の使用量を出す相手（下の `statusline.weekly_roles`）はセッション名でも当てる。
- `sub: N` と、`statusline.name: true` のときの名前の色は、claude-state の hook（[SETUP.md の 5.](../SETUP.md#5-状態の色claude-state)）が入っているときだけ。無ければ名前は色なし、`sub` は出ない。
- 週の使用量は設定 `statusline.weekly_roles` の役割だけに出す（既定 `["left"]` = `view.left` の統括。アカウントで 1 つの数なので、全員に出すと同じものが並ぶだけのため。全員なら `["*"]`）。`rate_limits` は claude.ai の Pro / Max などの契約で、最初の応答のあとにだけ来る。無ければ省く。
- 背景ジョブ（daemon）に移ったセッションは新しい session_id で claude-state の記録が無いので、記録に `role` が無いときだけ、[claude-guard](guard-hook.md) と同じ規則（`sessions/<pid>.json` の `jobId` と `parkedJobId`）で元の対話セッションの役割を引き、`wait: N` と週の使用量に使う（`statusline.name: true` のとき、名前は `dev-a (2)` のまま。当たりが 1 つに決まらなければ出さない）。
- しきい値と色は設定 `statusline`（[config.md](config.md#statuslineclaude-statusline-ステータス行)）。

## 会話の長さ

stdin の `context_window` から読みます（[公式の説明](https://code.claude.com/docs/en/statusline)）。

1. `context_window.current_usage` の `input_tokens + cache_creation_input_tokens + cache_read_input_tokens`（`used_percentage` と同じ数え方。出力は入れない）。
2. `current_usage` の鍵そのものが無ければ `context_window.total_input_tokens`（同じ合計）。鍵があって `null` のときは使わない（下）。
3. `context_window` そのものが無い古い Claude Code では、`transcript_path`（会話の記録）の末尾 256 KB から、本体（サブエージェントの行でない）の最後の `usage` の同じ合計。

最初の応答の前と `/compact` の直後は `current_usage` が `null`（か 0）になります。そのときは出しません（記録の最後の `usage` と `total_input_tokens` は圧縮の前の大きさが残りうるので、どちらにも戻らない）。

## 使用量のファイル（usage.json）

週・5 時間の使用量はステータス行の入力（stdin の JSON）にしか来ないので、外のツールが読めるようにファイルに書き出します（行を作ったあと。失敗しても行は変わらない）。アカウントで 1 つの値なので、`weekly_roles` に関わらず、どのセッションも同じファイルに書きます。

```json
{"seven_day": 96.4, "seven_day_resets_at": 1796083200, "five_hour": 12, "five_hour_resets_at": 1795690800,
 "written_at": 1795677137, "written_at_iso": "2026-11-26T16:12:17+09:00"}
```

| 鍵 | 中身 |
|---|---|
| `seven_day` / `five_hour` | `rate_limits.<窓>.used_percentage`（%、入力のまま） |
| `seven_day_resets_at` / `five_hour_resets_at` | `rate_limits.<窓>.resets_at`（入力のまま。Claude Code は epoch 秒の数） |
| `written_at` / `written_at_iso` | 書いた時刻（epoch 秒 / オフセット付きのローカル時刻） |

- 値が無い・`-1`・数でない項目は書かない。7 日も 5 時間も無い（`rate_limits` が無い契約・最初の応答の前）ならファイルを書かず、前の値を残す。
- 入力の `rate_limits` はそのセッションの最後の応答の値なので、止まっているセッションは古い値を送り続けます。そのまま「最後に書いたもの」にすると、動いているセッションの値と行き来したり、戻る時刻を過ぎた前の窓の値で書き直したりするので、前のファイルと窓ごとに合わせます。
  - 戻る時刻を過ぎた値は採らない（入力も前のファイルも）。
  - 同じ窓（戻る時刻の差が 1 時間未満）なら % の大きい方（窓の中では減らないため）。違う窓なら戻る時刻の新しい方。戻る時刻の分からない値は比べられないので入力を採る。
  - 入力に無い窓は前の値を残す。
- 置き場は `$XDG_STATE_HOME/claude-kitty/usage.json`（既定 `~/.local/state/…`）。0600、フォルダは 0700。同じフォルダの一時ファイルに書いてから置き換えるので、読む側が書きかけを見ることはない。
- `CLAUDE_CONFIG_DIR` が `~/.claude` 以外のセッションは、別のアカウントでありうるので `usage-<その置き場の実パスの sha1 の先頭 8 桁>.json` に書く（上書きし合わないように。名前でなくハッシュにしたのは、`/a/.claude` と `/b/.claude` のような同じ名前の置き場がぶつからないため）。場所は、そのセッションと同じ環境で `claude-statusline --usage-file` を打つと出る。
- 中身（`written_at` を除く）が前と同じで、前に書いてから 60 秒以内なら書き直さない（30 秒ごと・会話の出来事ごとに書かないため。判定は前のファイルを読むだけ）。
- 置き場は設定 `statusline.usage_file` で変えられ、`false` で書かない（[config.md](config.md#statuslineclaude-statusline-ステータス行)）。
- 書けなかったときは `$XDG_RUNTIME_DIR/claude-statusline/errors.log` に残す（直前と同じ文なら書かない）。

### しきい値で判定する（claude-statusline usage）

```sh
claude-statusline usage [--over [N]] [--window seven_day|five_hour] [--file PATH]
```

usage.json を読み、窓（既定 `seven_day`）の % が N 以上なら終了コード 0、未満なら 1、引数や設定の誤りは 2 です。N を省けば設定 `statusline.usage_warn_percent`（既定 96）。stdout に 1 行を出します。

```
seven_day 96.4% ≥ 96%（戻る 12/02 09:00）
```

- ファイルが無い・壊れている・その窓の値が無いときは 1（未満と同じ）。
- いまが戻る時刻（`<窓>_resets_at`）を過ぎていれば、前の窓の値なので 1（戻ったあと新しい応答を受けたセッションがまだ無くても、止め続けないため）。
- 設定が壊れていても既定（96・既定の置き場）で判定し、stderr に「設定の誤り」と出す（claude-waits は 0 以外をどれも「成立しない」と扱うので、誤りで 2 を返すと止める待ちが黙って効かなくなるため）。2 は引数の誤りと、`usage_file: false` で `--file` も無いときだけ。

claude-waits の `--when-cmd` からそのまま使えます（成立したときの stdout が知らせの本文に添えられる）。

```sh
claude-waits add usage-96 --role main --why "7 日の使用量が 96% に達したら作業を止める" \
  --then "全セッションの作業を止め、戻る時刻まで休ませる" \
  --when-cmd "claude-statusline usage --over" --every 2m --expires 8d
```

5 時間の枠は 1 日に何度も当たるので、一度きりの待ち（知らせたら done、枠が戻ったら人が登録し直す）では回りません（上限に当たっている間は、どのセッションも登録し直せない）。`--repeat`（[waits.md](waits.md#繰り返しの待ち--repeat)）で、「超えたら知らせる」と「戻ったら知らせる」を組にして台帳に置きます。どちらも、条件が「成立しない → 成立」に変わるたびに知らせ、台帳に残ります（登録して最初に調べた結果は基準にするだけで、知らせない）。

```sh
# 超えたら知らせる
claude-waits add usage-5h --role main --repeat --expires never --every 2m \
  --why "5 時間の使用量が 90% に達したら作業を止める" --then "重い作業を止め、戻る時刻まで待つ（usage-5h-back が知らせる）" \
  --when-cmd "claude-statusline usage --over 90 --window five_hour"
# 枠が戻ったら知らせる（`--when-cmd` は /bin/sh -c を通すので `!` で逆にできる）
claude-waits add usage-5h-back --role main --repeat --expires never --every 2m \
  --why "5 時間の枠が戻ったら作業を再開する" --then "止めていた作業を再開する" \
  --when-cmd "! claude-statusline usage --over 90 --window five_hour"
```

- 上限で全部のセッションが止まって usage.json を誰も書き直さなくても、「戻ったら」は戻る時刻（`five_hour_resets_at`）を過ぎた最初の回に成立します（前の窓の値は「未満」と判定されるため。上の「いまが戻る時刻を過ぎていれば…」）。usage.json に戻る時刻が無いときは、この判定ができないので、新しい値が書かれるまで成立しません。
- `!` で逆にしているので、claude-statusline が常駐の PATH に無い（127）・引数の誤り（2）だと「戻った」が常に成立のままになり、知らせが来ません。PATH に無ければ両方とも絶対パスで書く。
- 7 日の枠も同じ形で繰り返しにできます（`--window` を省くか `seven_day`）。

- claude-waits の常駐の環境には `CLAUDE_CONFIG_DIR` が無いことが多いので、`~/.claude` 以外のアカウントの値を見るときは `--file`（`claude-statusline --usage-file` で出た場所）を渡す。常駐の PATH に claude-statusline が無ければ絶対パスで書く（[waits.md](waits.md)）。
- `--file` を渡すときは、組の 2 つに同じ `--file` を書く。
- jq で読むなら `jq -e '.seven_day >= 96' ~/.local/state/claude-kitty/usage.json` でもよい（前の窓の値の扱いは無い）。

## タブバーの使用量（アカウントごと）

1 台で 2 つの Claude のアカウントに交互にログインして使う（同じ `~/.claude`。片方の週の枠が尽きそうになったら、もう片方に切り替える）ときに、どちらに何 % 残っていて、いつ戻るかを、kitty のタブバーの右の余白に右寄せで出します。

```
 dev-a   dev-b                                   A 2d4h 41.2% ┃ B 6d1h 88%
```

- アカウントごとに「名前 残り時間 %」。残り時間と % の形は、ステータス行の週の使用量と同じです。窓は設定 `statusline.tabbar_window`（既定は 7 日）。
- 並びは名前の順で固定（切り替えても左右は入れ替わりません）。
- アカウントの間に区切り（既定は太い縦線 `┃` を空白で挟んだもの、ライトグレー = 256 色の 250）を出します。記号は `statusline.tabbar_separator`、色は `statusline.tabbar_separator_color` で変えられます（前の空白 2 つに戻すなら `"tabbar_separator": "  "`）。アカウントが 1 つなら出しません。
- 設定 `statusline.tabbar_current` が `true`（既定）のとき、いまログインしているアカウント（`.claude.json` の側）は明るい色（kitty の `foreground`）で、名前が太字。ほかのアカウントは「最後に見た値」なので灰色（256 色の 244）です。`false` にすると見分けず、全部を明るい色・太字なしで出します（灰色も使いません）。
- 出すアカウントは設定 `statusline.tabbar_accounts` で選びます。`"all"`（既定）は記録にある全部、`"labeled"` は `account_labels` に名前を書いたアカウントだけです（下の「名前」）。
- 戻る時刻を過ぎた窓は、古い % を出さずに `reset`（正確な値は、そのアカウントで次の応答を受けるまで分かりません）。まだ値を見ていないアカウントは `-`。
- % の色はステータス行の週の使用量と同じ（`weekly_thresholds` / `weekly_colors`。既定は 86 % から橙、96 % から赤）。ほかの側でも同じ色にします（見落とさないことを先に）。
- タブが多くて右に入らないときは、残り時間を省いた短い形（`A 41% ┃ B 88%`。区切りの幅も含めて数えます）、それでも入らなければ何も出しません（タブを優先）。
- `tabbar_accounts`・`tabbar_current` が誤った値のとき（ほかの statusline の項目の誤りも同じ）は、タブバーは statusline の設定を全部既定にして出します（全部のアカウントを出し、いまの側を見分け、名前も `A`・`B`…。メールアドレスの @ より前も使いません）。誤りは `claude-kitty doctor` の「設定: statusline」の行で分かります。

### 記録（usage-accounts.json）

claude-statusline が動くたびに、いまログインしているアカウントの値を `$XDG_STATE_HOME/claude-kitty/usage-accounts.json`（設定 `statusline.usage_accounts_file`）に、アカウントごとに分けて残します。usage.json と `claude-statusline usage` は今までどおりです。

- アカウントは `<CLAUDE_CONFIG_DIR か HOME>/.claude.json` の `oauthAccount.accountUuid` で見分けます。ただし `CLAUDE_SECURESTORAGE_CONFIG_DIR`（公式の文書に無い変数。ログインの置き場だけを分ける）があり、そこの `.claude.json` に正しい accountUuid があれば、そちらを先に読みます（この変数でログインを替えても、`CLAUDE_CONFIG_DIR` 側の `oauthAccount` は前のアカウントのまま残るため。claude 2.1.351 で確かめた）。公式の文書に無い変数なので、将来の版で効かなくなりえます。そのときは今までどおり `CLAUDE_CONFIG_DIR` 側を読むだけです。usage.json（`claude-statusline usage`）の分け方は今までどおり `CLAUDE_CONFIG_DIR` で決まり、この変数は見ません。動いているセッションは、ほかのセッションで `/login` すると新しいアカウントで動くので、どのセッションの値も、いまログインしている側の値とみます（ステータス行の入力の JSON には、アカウントの情報がありません）。分からないとき（ファイルが読めない・API キーで使っている）は、この記録を書きません。
- 切り替えたあと、まだ応答していない止まったセッションは、前のアカウントの値を送り続けます。次の 3 つで、前のアカウントの値が新しい側に入らないようにします。
  - 入ってきた窓が、ほかのアカウントの記録にある、まだ戻っていない窓と同じ（戻る時刻の差が 1 時間未満）で、% も同じなら採りません（窓だけでは見分けられません。A の 5 時間の窓を使い切って 30 分後に B に移ると、窓が重なります）。
  - そのセッションが最後に API の応答を受けた時刻（会話の記録 `transcript_path` の末尾にある、最後の応答の行の `timestamp`）が、切り替えに気づいた時刻より前なら、その値は採りません（= 切り替えのあと、まだ応答していない。記録を初めて作ったときも、作った時刻より前のものは採りません）。ファイルの更新時刻は、入力・hook・compact などで応答なしでも進むので使いません。
  - いちばん新しく応答したセッションの値を採ります。各セッションが送るのは、そのセッションが最後に応答したときの値です（同じ窓でも % がばらつき、切り替えのあと応答していないセッションは前のアカウントの窓の値を送り続けます）。そこで窓（7 日・5 時間）ごとに、その値を出したセッションの応答の時刻を残し、違う窓を言う値は、それより新しく応答したセッションのときだけ採ります（応答の時刻が分からないセッションの値は、欄が空か、戻る時刻を過ぎているときだけ。入ってきた窓が、ほかのアカウントの記録の、まだ戻っていない窓と同じときも置き換えません）。同じ窓の中では % の大きい方、戻る時刻を過ぎた値は採りません。
- 残すのは accountUuid、7 日と 5 時間の % と戻る時刻とその値を出したセッションの応答の時刻、書いた時刻、初めて見た順、いまのアカウントと切り替えに気づいた時刻と、メールアドレスの @ より前（下の「名前」。設定 `statusline.account_email_labels` で止められます）だけです。@ より後ろ（ドメイン）・氏名・組織は書きません。ファイルの権限は 0600 です。

### 名前（account_labels）

名前は次の順で決まります。

1. 設定 `statusline.account_labels` に書いた名前（下）。
2. メールアドレスの @ より前（`user@example.com` なら `user`）。設定 `statusline.account_email_label_width`（既定 10 桁、全角は 2 桁）を超えたら切って末尾に `…`。
3. どちらも無ければ、初めて見た順に `A`・`B`…（順番は記録に残すので入れ替わりません）。

2 のために、**メールアドレスの @ より前だけを、表示のために手元の記録（usage-accounts.json の `email_local`）に残します**。アドレスが分かるのはいまログインしているアカウントの `.claude.json`（`oauthAccount.emailAddress`。accountUuid と同じファイル）だけなので、切り替える前のアカウントも名前で出すには、残しておく必要があるためです。@ より後ろ（ドメイン）・氏名・組織は残しません。ステータス行・ログ・ほかの状態のファイルにも出しません。

- @ より前が分からないアカウント（この機能が入る前から記録にあって、まだそのアカウントでログインして応答を受けていないもの・`.claude.json` にアドレスが無いもの）は記号のままです。そのアカウントでログインして、次に claude-statusline が動いたときから名前になります。
- 取り違えないように、次のときは記号に戻します（大文字小文字は区別しません）: @ より前（切ったあと）が同じアカウントが 2 つ以上ある・設定の名前と同じ・記号（`A`・`B`…）と同じ・切ると `…` しか残らない・区切り（`tabbar_separator`）の空白でない文字を含む。
- 制御文字など表示を崩す文字を含むもの・空のもの・64 文字を超えるものは残しません。
- `tabbar_accounts` が `"labeled"` のときに数えるのは、`account_labels` の名前だけです。

止めるには `"account_email_labels": false` にします。止めると、@ より前を名前に使わず（記号に戻る）、新しく記録に残さず、前に残したものは次に記録を書くとき（次に claude-statusline が動いたとき）に消します。設定ファイルが壊れているあいだは、出さず・新しく残さず・消しもしません。次のときは記録を書かないので、前に残したものも消えません: `usage_accounts_file` を `false` にした・`.claude.json` からアカウントが分からない（ログアウト・API キー）・この機能の前の版に戻した（前の版は欄をそのまま写して残します）。今すぐ・確実に消すなら、記録のファイルを消してください（次に書くときに作り直します。ほかのアカウントの最後の値も消えます）。

```json
{"statusline": {"account_email_labels": false}}
```

名前を自分で付けるなら、設定に accountUuid の頭（4 文字以上）を書きます。

```json
{"statusline": {"account_labels": {"1a2b3c4d": "main", "5e6f7a8b": "sub"}}}
```

accountUuid の頭は `jq -r '.oauthAccount.accountUuid[0:8]' ~/.claude.json` で出ます。`CLAUDE_CONFIG_DIR` を使っていればその中の `.claude.json`、`CLAUDE_SECURESTORAGE_CONFIG_DIR` でログインを替えていればその変数の先の `.claude.json` を見ます。

`tabbar_accounts` が `"labeled"` のときは、名前を書かないアカウントはタブバーに出ません（いまログインしているアカウントでも出しません。記録には残ります）。名前が 1 つも当たらなければ、右に何も出しません。

```json
{"statusline": {"account_labels": {"1a2b3c4d": "work", "5e6f7a8b": "home"}, "tabbar_accounts": "labeled"}}
```

### 入れ方（kitty）

1. `kitty/tab_bar.py` を kitty の設定フォルダにリンクする（写しではなくリンク。lib をリンクの先から探すため）。
   ```sh
   ln -s /path/to/claude-kitty/kitty/tab_bar.py ~/.config/kitty/tab_bar.py
   ```
2. kitty.conf に足す。
   ```
   tab_bar_style custom
   ```
   タブは kitty の既定（`fade`）の見た目のまま描きます。タブが 1 つのときもタブバーを出すなら `tab_bar_min_tabs 1` も足す（既定は 2 で、タブが 1 つだとタブバーごと出ない）。
3. 設定を読み直す（kitty のソースで読んだ限り。実物の kitty では未確認）。
   - 初めて `tab_bar_style custom` にするときは、読み直し 1 回で効きます。ただし `tab_title_template` に `{custom}` を使っていて、`tab_bar.py` を置く前に kitty が読んでいた（中身が空と覚えている）ときは 2 回要ります。
   - `tab_bar.py` を書き換えたあとは 2 回要ります（kitty は読み直しのとき、前に覚えた関数でタブバーを作り直してから、覚えたものを捨てるため）。
   - lib（`lib/tabusage.py` など）を書き換えたら、kitty の起動し直しが要ります（kitty のプロセスに読み込んだまま使うため）。

- 右に出すのは、タブバーが上か下にあり、`tab_bar_align` が `start`（既定）のときだけです（縦のタブバーと、タブを右や中央に寄せる設定では出しません）。
- 描くたびに外のコマンドは呼びません。記録と設定のファイルを、変更時刻か大きさが変わったときだけ読み直します。残り時間は 30 秒ごとに作り直し、変わったときだけタブバーを描き直させます（kitty の中のタイマー）。
- 記録が無い・壊れている・古い形のときや、lib が見つからないときは、右に何も描かず、タブはふつうに描きます。描くときの失敗は kitty のログに 1 回だけ残します。
- `kitty/claude_state_watcher.py` は lib を読まず、要る決まりを写して持ちます。`tab_bar.py` は、表示の形と色のしきい値をステータス行と同じ関数で作るため、lib を kitty のプロセスに読み込みます。守りとして、lib はリンクの先の実パスから探し、kitty に同じ名前の別のモジュール（`config` など）が読み込まれていれば読まずに諦め、描くときに使うモジュールは読み込みのときに全部 import し終えます。
- kitty と Claude Code で `XDG_STATE_HOME` が違うと、別のファイルを見ます（どちらも設定していなければ `~/.local/state`）。そのときは `usage_accounts_file` に絶対パスを書く。

### 限界

- ログインしていない側のアカウントの値は、取りに行けません。出すのは最後にログインしていたときの値で、ほかの PC で使われていれば実際は増えています。戻る時刻は変わらないので、過ぎていれば `reset` と出します。
- 切り替えの直後、新しい側で最初の応答を受けるまでは、新しい側は `-` か前に見た値のままです。止まっているセッションしか無いと更新されません。
- 新しい側の % が、ほかのアカウントの記録の同じ窓と同じ値（たとえば両方 100 %）になると、% が変わるか窓が戻るまで、その値を採りません（その間は `-` か前に見た値）。
- 最後の応答の時刻が分からないセッション（記録の末尾 1 MB に応答の行が無い・記録が読めない）の値は、欄が空か、戻る時刻を過ぎているときに入ります。前のアカウントの値のこともあります（応答の時刻の分かる値が来れば置き換わります）。
- いまの側の欄に違う窓の値が入っていて、正しい窓がほかのアカウントの記録の窓と重なる（戻る時刻の差が 1 時間未満）と、欄の窓が戻るまで置き換わりません。
- `CLAUDE_CONFIG_DIR` を分けて 2 つ以上のアカウントを同時に使う形には向きません（「いまのアカウント」が書くたびに入れ替わり、値を取り違えます）。`CLAUDE_SECURESTORAGE_CONFIG_DIR` で違うアカウントにログインしたセッションが同時に動くときも同じで、こちらは取り違えずに、書くセッションが変わるたびに「切り替えの前の応答は採らない」に当たって、どちらの値も更新されなくなります（全部の区画をまとめて切り替えるなら、混ざっている間だけ止まります）。
  - その形でも、見た目だけは整理できます。`"tabbar_accounts": "labeled"` で見たいアカウントだけに絞り、`"tabbar_current": false` で、最後に書いたセッションの側へあちこち移る太字をやめます。ただし値のずれ・取り違えは、この 2 つでは直りません（出す範囲と見た目を変えるだけです）。

## 入れ方（任意）

`~/.claude/settings.json`（`$CLAUDE_CONFIG_DIR`）に足します。**`statusLine` は 1 つしか持てません。** 既に自分の `statusLine` があるなら、置き換える前にその `command` を控えておいてください（中身のスクリプトに claude-statusline に無い項目があれば、そのスクリプトから `claude-statusline` を呼んで後ろに足すこともできる）。

```json
{
  "statusLine": {"type": "command", "command": "/path/to/claude-kitty/bin/claude-statusline", "refreshInterval": 30}
}
```

- `command` は絶対パスで書くのがよい（GUI などから起動した Claude Code は PATH に `~/.local/bin` が無いことがある）。
- `refreshInterval`（秒）は、会話が止まっている間（統括がサブエージェントを待っているときなど）も `sub: N` と週の残り時間を進めるため。省くと会話の出来事のときだけ書き直される。

`tools/install.sh --statusline` でも入れられます（変えるものを見せ、確認を取ってから書く。`settings.json.bak-<日時>` を残す）。

- `statusLine` が無いときだけ入れる。別の `statusLine` があれば置き換えず、`!` の行で知らせて何もしない。
- `tools/install.sh --uninstall --statusline`（`--all --uninstall` でも）は、claude-statusline の `statusLine` だけを外す（別のものは触らない）。
- 入れたか・設定が読めるかは `claude-kitty doctor`（「statusLine」の行に claude-statusline か・別のものか・無しか、「設定: statusline」の行に設定が読めるか。statusLine は任意なので、claude-statusline なのにツールが見つからないときだけ NG）。

## 確かめる

```sh
echo '{"session_name":"dev-a","model":{"display_name":"Opus"},"context_window":{"current_usage":{"input_tokens":5,"cache_read_input_tokens":250000}}}' | claude-statusline; echo
```

## 失敗したとき

ステータス行が空になると何が起きたか分からないので、どこで失敗しても何かしら 1 行を出し、終了コードはいつも 0 です。

- stdin が空・JSON として読めない: `?`（ほかの区切りが無いので、名前を出さない設定でも出す）
- 1 つの区切りが失敗した（記録が読めないなど）: その区切りだけを省く。
- 設定が壊れている: 既定（名前は出さない）で出し、末尾に「設定の誤り（claude-kitty doctor）」。
- それでも失敗した: `claude-statusline: <例外の名前>`。

呼ばれるたびに 1 つの python3 で済ませます（jq や claude-state を別のプロセスで起こさない）。手元では 1 回 40 ms ほどです。
