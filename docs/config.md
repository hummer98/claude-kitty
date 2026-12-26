# 設定ファイル（config.json）

claude-kitty のツールは、1 つの設定ファイルの節（`view`・`kitty`・`browser`・`state`・`lang`・`guard_hook`・`session_stats`・`roster`・`relay`・`model_policy`・`disk_watch`・`statusline`・`waits`・`prompt_suffix`・`mode`・`agent_context`）から読みます。
**どの節も、どの項目も省けます。** ファイルが無ければ、すべて下の表の既定値で動きます。

- 場所: `$CLAUDE_KITTY_CONFIG` > `$XDG_CONFIG_HOME/claude-kitty/config.json` > `~/.config/claude-kitty/config.json`。リポジトリの外に置きます（手元の役割名やパスが入るため）。
- 全項目の例: リポジトリの [config.example.json](../config.example.json)。JSON はコメントを書けないので、意味はこのファイルに書きます。
  - 使う節だけを写して、値を自分のものに変えてください。例をまるごと写しても動きますが、例のガード（`guard_hook.guards.presenting`）は `enabled: false` にしてあるので何も止めません。例の `lang.language` は `null`（何もしない）なので、使うなら `"ja"` などに変えます。例の `agent_context.rules` は空（何も入れない）なので、使うなら規則を書きます。
- 書いたあとは `claude-kitty doctor` で、各ツールがその設定を読めるかを確認できます（「設定: <節>」の行）。
- 読み直すのはツールを呼ぶたび（hook は毎回）。常駐の `claude-state watch` だけは起動時に読むので、`state` を変えたら `systemctl --user restart claude-state-watch`（macOS は `launchctl kickstart -k gui/$(id -u)/claude-kitty.state-watch`）。

役割名（role）は、kitty のセッションファイルの `--var role=<名前>` でペインに付けた名前です（[SETUP.md](../SETUP.md#自分のセッション配置)）。例の `main`・`dev-a`・`dev-b` は [kitty/example.session](../kitty/example.session) の名前です。

## view（claude-view・claude-show・claude-roster）

| 項目 | 既定 | 意味 |
|---|---|---|
| `left` | `"main"` | 左の列に固定する統括の役割名。`claude-view` はこの役割のいる kitty を操作し、`claude-browser --area right` はこのペインを除いた右側を範囲にする（`--area others` = `--mode show` の既定は、タブの左右の半分で決め、このペインも覆う） |
| `pinned` | `[]` | 左の列と同じく常時表示にする役割のリスト（文字列 1 つでもよい）。`claude-view` のどの操作のあとも右側の 1 段目の先頭（統括のすぐ右上。複数なら書いた順）に置き、`focus`・`remove` などで standby に下げない。`rows` で別の位置を指定しても先頭へ移す（`pair A B` は 1 段目が pinned,A、2 段目が B）。`swap` で入れ替えようとすると断る。`claude-roster restore` も統括のタブの 1 段目の先頭に開く（名簿で別のタブにいても）。kitty にいない役割・`left` と同じ役割は警告を出して置かない。名前に `,` `/` 空白は使えない |
| `leads` | `[]` | タブごとの統括にする役割のリスト（文字列 1 つでもよい。1 つの kitty にプロジェクトごとのタブがあり、それぞれに統括がいる使い方のため）。「そのタブの統括」は、そのタブに `left` がいればそれ、いなければ `leads` のうちそのタブにいる最初の役割（2 つ以上いれば書いた順の先。ほかはふつうの役として段に並ぶ）。使うのはキーから呼ぶ 2 つだけ: `claude-view equalize --window`（押したタブの統括を左の列の縦 100% にして、統括のタブと同じ並べ方。`--balance`・最大化中（`stack`）と `tall` の扱い・入力先を押したペインへ戻す、も同じ）と `claude-view hot`（そのタブの統括のすぐ右の 2 列目に出す）。`leads` の役が統括のタブでは `pinned` を使わず、並べるのはそのタブにいるペインだけ（role の無い作業用のターミナルも 1 枠として並べる。ほかのタブのペインは動かさない。並べ直しの間は standby でなく作業用のタブ `claude-view-work` へ一時的に移す）。`pinned` を使わない・作業用のタブへ移すのは、この 2 つで `leads` の役を統括にしたときだけ。`--window` の無い操作（`add`・`remove`・`rows`・`focus`・`restore` など）は今までどおり `left` のタブだけを扱うので、`leads` のタブを扱うなら `--left ROLE` を付ける。そのときは通常の並べ替えなので `pinned` が効き、下げる先は standby。`--left` を明示したときは `leads` を見ない（明示した役がそのタブにいなければ統括なし）。`left` と同じ役割は `leads` として使わない（`equalize --window` のときは警告を 1 行出す）。名前に `,` `/` 空白は使えない。`relay.receivers` の `"left"`、`statusline.weekly_roles`、`claude-roster` が段組みを覚えるタブ（`left` のタブだけ）は変わらない。`claude-roster sleep` は `leads` の役も `left` と同じく断る（exit 3。`--force` を付ければ寝かせる。`left` は `--force` でも断る）。`claude-view all` は今までどおり、`leads` のタブにいる役も `left` のタブへ引き込む |
| `restore` | `[["dev-a"], ["dev-b"]]` | `claude-view restore` の配置。段（上から）のリストで、各段は左から並べる役割名。`"dev-a,dev-c/dev-b"` の文字列でも書ける |
| `guard` | `[]` | 前面にあったら画面を並べ替えない窓のプロセス（`pgrep -f` の正規表現。文字列 1 つでもよい）。全画面のアプリや発表中の画面など。空なら前面の窓を調べない。前面の窓は KDE Plasma なら KWin、macOS なら `lsappinfo` で読む（macOS で読めないときは、当たるプロセスが動いているだけで並べ替えを控える） |
| `max_rows` | `2` | `claude-view equalize --balance`（`--window` つきも。統括のタブ・統括のいないタブ・`leads` のタブ）で切り直す段の数の上限（1 以上の整数）。段の数がこの値を超えていれば、読む順のまま max_rows 段に切り直す（上が多め、差は 1 まで。`2` なら 1 列 4 段 → 2/2、5 段 → 3/2）。段を増やすことはしない（1 段は 1 段のまま）。書かなければ `2`。上限なし（段の数を保つ。0.9.20 までの既定の動き）にするなら `"max_rows": null` と明示で書く。`claude-view` の `rows`・`restore`・`pair`・`add`・`--balance` の無い `equalize` では、担当のいる段は切り直さない（作業用のターミナルだけの段は、段の数がこの値を超える間、上の段に入れる。[README の claude-view](../README.md#claude-view統括用の配置)）。`claude-roster` の `restore`・`wake`・`reboot` には効く: 名簿の統括のタブの段組みが上限を超えていれば同じく切り直して開き（上限以下は名簿のまま）、kitty ごと開くとき統括のいないタブ（standby・`leads` のタブ）も縦 1 列でなく max_rows 段までに組む（[docs/roster.md](roster.md)）。名簿に保存する段組みは切り直さない。0・負の数・文字列・小数・真偽値は設定の誤り |
| `playtest_guard` | `null` | `claude-show` が「人がテストプレイ中か」を見る claude-guard のガードの名前（例 `"tf3-running"`）。そのガードの `process` が動いていて、`commands` の `allow_owner` の起動の記録が無い・記録の pid が動いていないか別のプロセス・owner が役割（`claude-roster` の名簿か `claude-state` の記録の role）でない、のどれかなら、人がプレイ中として何も開かない（exit 2）。記録が生きていて、共同作業の印（`coop` のキー）が無く、owner が役割なら担当の e2e として今までどおり。記録に期限切れ・形の誤りの印が残っていれば、ユーザーがいる扱いで誰が呼んでも断る（理由に「共同作業の期限（HH:MM JST）が切れた。続けるならユーザーと決めてから coop start で延ばす（サブエージェントには打たせない）。終えるなら coop end」か「共同作業の印の形が正しくない」。coop end でキーが消えるか、ゲームが終わって pid が違えば元に戻る）。記録に共同作業の印（`coop`。[docs/guard-hook.md](guard-hook.md#共同作業coop)）があり、呼んだペインの役割（claude-state の記録の `window`・`socket` が `KITTY_WINDOW_ID`・`KITTY_LISTEN_ON` と同じもの）が `coop.with` にあれば、ユーザーと一緒に操作しているので開く（結果の `coop` に印の説明）。ただしゲームの窓（そのガードの `process`）が前面なら断る（exit 2、`skipped` は「ゲームの窓が前面にある」。前面を確認できないときも断る）。共同作業の HTML は claude-browser に `--no-above` も付ける（常に最前面にしない）。印が効いている間、ほかの担当は owner が役割（`launch --coop`）でも人がプレイ中として断る（e2e とみなすのは印が無いときだけ）。ユーザーが見せてと頼んだときは `claude-show --force` で、人がプレイ中・共同作業でゲームの窓が前面の断りを越えて開ける（結果の `forced` に越えた理由、HTML は `--no-above`。`view.guard` の断りは越えない）。`null`・ガードが無い・無効・プロセスが動いていない（ガードの `process_unless` が 0 で終わったときも）ときは今までどおり（[README の claude-show](../README.md#claude-show見てほしいものを開く)） |

環境変数が設定より優先します: `CLAUDE_VIEW_LEFT`、`CLAUDE_VIEW_RESTORE`（`"a,b/c"`）、`CLAUDE_VIEW_GUARD`（`none` で止める）。空文字は未設定と同じです。

## kitty（claude-kitty: kitty の起動）

| 項目 | 既定 | 意味 |
|---|---|---|
| `desktop` | `null` | 起動した kitty の窓を移す仮想デスクトップの番号（1 から。KDE Plasma の KWin だけ）。`null` なら移さない |
| `maximize` | `false` | `true` なら最大化して起動する（`--start-as maximized`。`desktop` があれば KWin でも最大化する）。macOS では使わない（注意を出して、最大化しないで起動する。`desktop` も同じ） |

環境変数 `CLAUDE_KITTY_START_AS` が `maximize` より優先します。

## browser（claude-browser・claude-show: 重ねる Chrome）

| 項目 | 既定 | 意味 |
|---|---|---|
| `enabled` | `true` | `false` でブラウザの機能を止める（ブラウザの使い方を自分で決めているとき）。`claude-browser` は `close` のほか（`open`・`move`・`shot`・`url`・`status`・`list`・`profiles`・`note`）を何もしないで、stderr に「browser.enabled が false なのでオフ」と 1 行出し、**終了コード 3** で終わる（`--help`・`--version` は今まで通り）。`close` だけは、前に開いた claude-browser の Chrome を片づけられるよう動く（Chrome を探し、動いていれば CDP で閉じる・応答しなければそのプロファイルのプロセスに SIGTERM。新しく起動はしない）。`claude-show` は HTML・画像・URL（ほかの種類のファイルも、kitty の外と同じく）を OS の既定のアプリ（`xdg-open`、macOS は `open`）で開き、結果の JSON の `shown` がそのコマンド、`via` が `"browser.enabled: false"` になる。`claude-kitty doctor` は Chrome を探さず「browser: オフ（browser.enabled: false）」と出す（node も調べない）。`true` / `false` 以外は設定の誤り（`claude-kitty doctor` の「設定: browser」が NG。claude-browser の `open`・`move` は止まり、ほかは今まで通り知らせて既定で続ける） |
| `command` | `null`（自動で探す） | Chrome（Chromium）の起動のコマンド。文字列のリストで、引数も足せる（`["google-chrome", "--ozone-platform=wayland"]`、`["flatpak", "run", "com.google.Chrome"]` など）。プロファイル・CDP のポート・`--class` などの引数は claude-browser が後ろに足す |
| `profile_root` | `null`（下の置き場） | プロファイルと台帳（`ledger.json`）を置くフォルダ。`~` を使える |
| `save_passwords` | `false` | `false` なら、起動する Chrome に新しいパスワードを保存させない（保存するかの申し出も出ない）。`true` なら、止めてあったものを戻し、Chrome のふつうの動きで保存する。Chrome を新しく起動するたびに、プロファイルの設定（`Default/Preferences`）をこの値に合わせる（動いている Chrome には、次に起動したときから効く。`false` の間は、Chrome の設定画面で保存を入れても次の起動で切れる）。保存済みのパスワードは消さず、その自動入力は残る。止めるには Chrome の設定画面で消す。Google パスワード マネージャーに新しいパスキーを作ることも止まる（今あるパスキーでのログインは止まらない。Chromium のソースから。動かしての確認はしていない）。設定を同期する Google アカウントでログインしたプロファイルでは、アカウント側の設定が勝ち、`false` が効かないことがある（未確認）。`command` に `--profile-directory` を足して `Default` 以外を使うときは効かない。設定を合わせられなければ stderr に 1 行出して、そのまま開く。`true` / `false` 以外は設定の誤り（`enabled` と同じく、`open`・`move` は止まる） |
| `login_hosts` | `[]` | `claude-browser login` がログイン画面とみなすホストを足す（手元の SSO・IdP。`"sso.example.com"` と書けば、その下のホストも当たる。`*.` は付けても付けなくてもよい）。よく知られた IdP のホストは既定で入っている。ログインのあとに使うページが同じホストにあるものは書かない（ログイン済みの画面もログイン画面と数えてしまう）。ホスト名の文字列のリストか `null`（`/` を含むものは誤り。誤りのときは `claude-browser login` が stderr に知らせて、足したホストなしで続ける。`open`・`move` は止めない）。[docs/browser-login.md](browser-login.md) |

`command` が `null` のときに探す順（最初に見つかったもの）:

1. 下の 2〜5 のうち、入っていて、その置き場（下の表）が既にあるもの（後から別の Chrome を入れても、ログイン済みのプロファイルから黙って移らない。0.4 までの Flatpak の Chrome の `~/.var/app/com.google.Chrome/claude-profiles` もこれで引き継ぐ）。複数あれば下の順
2. ネイティブの Chrome: `google-chrome-stable`・`google-chrome`（PATH から。macOS は `/Applications` か `~/Applications` の `Google Chrome.app`）
3. Flatpak の Chrome（`com.google.Chrome`）
4. ネイティブの Chromium: `chromium`・`chromium-browser`（macOS は `Chromium.app`）
5. Flatpak の Chromium（`org.chromium.Chromium`）

`profile_root` が `null` のときの置き場:

| 起動のしかた | 置き場 |
|---|---|
| Flatpak（`flatpak run <アプリ ID>`。`command` に書いたときも） | `~/.var/app/<アプリ ID>/claude-profiles`（サンドボックスから書ける場所。Chrome は 0.4 までと同じ） |
| Snap（`/snap/bin/…`） | `~/snap/<名前>/common/claude-kitty-profiles`（隠しフォルダはサンドボックスから書けない） |
| それ以外 | `$XDG_DATA_HOME/claude-kitty/browser-profiles`（既定 `~/.local/share/claude-kitty/browser-profiles`。macOS は `$XDG_DATA_HOME` が無ければ `~/Library/Application Support/claude-kitty/browser-profiles`）。ネイティブの Chromium は同じ所の `chromium-profiles`（Chrome とは cookie の鍵が違うので共有しない） |

どれを使っているかは `claude-browser status`（`browser` と `profile_root`）と `claude-kitty doctor`（「Chrome」の行）で分かります。
Flatpak / Snap の Chrome（`command` に `flatpak run …` を書いたときも。`--filesystem=` の引数も判定に入る）から見えない場所の file:// は、表示用のコピーをアプリから見える場所に写して開きます（[README の claude-browser の節](../README.md#claude-browser)）。
置き場を変えると、前のプロファイル（ログイン）と台帳は引き継がれません。窓の配置は KDE Plasma の KWin で、Chrome の窓は `--class=claude-browser-<名前>`（X11 では WM_CLASS、Wayland では app_id になる）で見分けます。macOS は試験的に、kitty の窓の位置を CoreGraphics で読み、Chrome の窓を CDP（`Browser.setWindowBounds`）で置きます（「常に最前面」は無い。置けなければ普通の窓のまま開く。[SETUP.md の macOS の節](../SETUP.md#macos-での導入)）。

## state（claude-state: 状態の色）

| 項目 | 既定 | 意味 |
|---|---|---|
| `base_background` | kitty.conf の `background`（無ければ `#000000`） | idle のときに戻すペインの背景（`#rrggbb`） |
| `colors.<状態>.background` | 下の表 | その状態のペインの背景（`#rrggbb`）。`null` は元の色 |
| `colors.<状態>.name` | 下の表 | ステータス行の名前の色（256 色の番号 0〜255）。`null` は色を付けない |
| `done_dwell_seconds` | `2` | 完了（未読）のペインに、これだけ続けてフォーカスしたら idle に戻す（0〜3600 秒） |
| `watch_sockets` | `null` | `claude-state watch` が見る kitty のソケット（`"unix:/…"` のリスト）。`null` なら `$XDG_RUNTIME_DIR/kitty-*` の動いているもの全部 |
| `notice.contains` | `[]` | 他のセッションからのメッセージの本文にこれのどれかがあれば「通知」とみて、色を変えない |
| `notice.prefix` | `[]` | 本文がこれのどれかで始まれば「通知」 |
| `subagent_colors.running` | `110` | `claude-state subagents`（ステータス行の `sub: N`）の色。`null` は色なし。前の版の `.ended`（終了済みの色）は、終了済みを出さなくなったので読み捨てる（書いてあっても断らない。値が 0〜255 か null でなければ今までどおり断る） |
| `session_title` | `false` | `true` なら、セッションの始まり（SessionStart の source が `startup`・`resume`・`fork`）で、Claude Code のセッションの名前をペインの役割（`user_vars` の `role`）にそろえる（`/rename` と同じ効き目。名前が役割と同じなら何もしない）。真偽値以外は設定の誤り（README の [claude-state](../README.md#claude-state状態の色)） |
| `pending_judge.enabled` | `false` | 判断待ち（pending）の判定をするか。ターンが終わるたびに外から安いモデルに判断待ちの一覧を決め直させ、一覧があれば待受中の色にする（トークンを使うので既定では無効。[pending.md](pending.md)） |
| `pending_judge.model` | `"haiku"` | 判定に使うモデル（`claude -p --model`） |
| `pending_judge.timeout_sec` | `60` | 1 回の判定の上限（1〜600 秒）。超えたら失敗として一覧を保つ |
| `pending_judge.command` | `null` | 判定器の差し替え（argv のリストか文字列）。標準入力に判定の文、標準出力に `{"pending": [...]}`。`null` は `claude -p --safe-mode` |
| `pending_judge.prompt_file` | `null` | 判定の指示文のファイル。`null` は `lib/pending_prompt.txt` |

`notice` の既定は空で、他のセッションからのメッセージはどれも普通の依頼と同じに色を変えます。セッション同士で「返事も作業も要らない知らせ」の決まった言い回しを使うなら、それを書きます。日本語で連絡するチームの例（0.4 までの既定）:

```json
{"state": {"notice": {"contains": ["返事は不要", "返事不要"], "prefix": ["【通知】"]}}}
```

状態の色の既定（`colors`）:

| 状態 | `background` | `name` |
|---|---|---|
| `working`（作業中） | `#22282e` | `null` |
| `waiting`（待受中） | `#2e2a22` | `208` |
| `done`（完了・未読） | `#222b25` | `108` |
| `idle` | `null`（元の色） | `245` |

`colors` は書いた状態・書いた項目だけを既定に重ねます。止めるのは環境変数 `CLAUDE_KITTY_STATE=off`。

## lang（claude-lang-check: 返答の言語）

| 項目 | 既定 | 意味 |
|---|---|---|
| `enabled` | `true` | `false` で調べない |
| `language` | `null` | 返答に求める言語: `ja`・`zh`・`ko`。**決めていなければ何もしない**（hook を入れただけでは書き直させない） |
| `threshold` | `0.3` | 返答の頭の部分で、その言語の字の割合がこれ未満なら書き直させる（0〜1） |
| `head` | `200` | 割合を数える頭の字数 |
| `min` | `20` | これより短い返答は調べない |

hook は `tools/install.sh --hooks=lang` と明示したときだけ入ります（`--all` には入りません）。環境変数が優先します: `CLAUDE_LANG_CHECK=off`、`CLAUDE_LANG_CHECK_LANGUAGE`、`CLAUDE_LANG_CHECK_THRESHOLD`、`CLAUDE_LANG_CHECK_HEAD`、`CLAUDE_LANG_CHECK_MIN`。判定の詳細は [lang-check.md](lang-check.md)。

## guard_hook（claude-guard: 状態で働く安全装置）

`guard_hook.guards` に、ガードの名前（英数字と `_ . -`、`all` は不可）ごとに書きます。**既定ではガードは 1 つも無く、ガードとしては何も止めません。**
ただし、until / while のループの中の `pgrep -f`（待つシェル自身に一致して終わらない形）だけは、既定で常に止めます（`wait_loop_check`）。

| 項目（`guard_hook` の直下） | 既定 | 意味 |
|---|---|---|
| `wait_loop_check` | `true` | `false` で、ループの中の `pgrep -f` を止める判定を切る（[guard-hook.md](guard-hook.md#待つシェル自身に一致する-pgrep--f-のループ)）。true / false でない値は有効のまま「問題:」に出す。これだけを書いて `guards` を書かなくてもよい |

ガードごとの項目:

| 項目 | 既定 | 意味 |
|---|---|---|
| `enabled` | `true` | `false` でこのガードを使わない |
| `process` | なし | 働く条件: `pgrep -f` の正規表現（リスト可。どれか 1 つが動いていれば働く） |
| `command` | なし | 働く条件: 判定のコマンド（文字列は `sh -c`、リストはそのまま）。終了コード 0 なら働く |
| `command_timeout` | `2` | `command` の打ち切り（秒、30 まで）。時間切れは働かないと数える |
| `process_unless` | なし | `process` の例外: 判定のコマンド（書き方は `command` と同じ）。`process` が当たったときだけ呼び、終了コード 0 なら `process` の条件を外す（落ちてダイアログを出したまま残っているだけ、など）。0 以外・動かせない・時間切れは外さない。旗と `command` には効かない。`process` の無いガードでは使わない（「問題:」に出す） |
| `process_unless_timeout` | `3` | `process_unless` の打ち切り（秒、30 まで）。時間切れは外さない（`process` で働く） |
| `paths` | `[]` | 働いている間、書き込みを止めるパス（絶対パスか `~` で始める。その下も含む） |
| `commands` | `[]` | 働いている間、止める Bash のコマンドの形（文字列 = 語の並びの頭、`{"regex": …}`、`{"program": …, "block": […]}`）。`{"program"}` の項目には `allow_owner`（起動の記録のファイルの owner と同じ担当だけ通す。[guard-hook.md](guard-hook.md#起動した担当だけ通すallow_owner)）を足せる。`allow_owner` に `"open_unless_owned": true` を足すと、担当が占有で起動したゲームでないときは、その項目をだれのものでも通す（`block` の項目の `"owner_only": true` のものを除く。[guard-hook.md](guard-hook.md#占有でないゲームは止めないopen_unless_owned)） |
| `allow_commands` | `[]` | 例外として通すコマンドの形（書き方は `commands` と同じ） |
| `message` | `""` | 止めたときの理由の文に足す一文。`{name}`・`{reason}`・`{condition}`・`{what}` を差し込める |

働く条件は `process`・`command`・旗（`claude-guard on` / `acquire`）のどれか 1 つ。`paths` と `commands` のどちらかは要ります。書き方と判定の詳細は [guard-hook.md](guard-hook.md)。

## session_stats（claude-session-stats: 会話の記録の数字）

| 項目 | 既定 | 意味 |
|---|---|---|
| `master` | `""` | 統括のセッション名（`/rename` の名前）。空なら統括を分けない |
| `roles` | `[]` | 担当のセッション名。空なら、名前のある記録を全部その名前で数える |
| `role_dir_prefix` | `""` | 担当ごとのフォルダで claude を起動しているとき、記録のフォルダ名（ホームのフォルダ名に続く部分）の頭。空なら使わない |
| `rephrase` | `[]` | ユーザーの言い直しの数え方: `[key, 表に出す名前, 正規表現]` のリスト |
| `echo` | Claude Code のシステム文 1 つ | 返答の冒頭に写ってしまう文: `[key, 表に出す名前, 正規表現]` のリスト |
| `redact` | `[]` | 書き出しで伏せる語（ユーザー名とホームのフォルダ名は必ず伏せる） |
| `glossary` | `null` | 用語集のツール `{"module": ".py", "file": "用語集", "scene": "reply"}`。`null` なら使わない（例でも `null`。写すときは実在のファイルを書く） |
| `projects` | `"~/.claude/projects"` | Claude Code の会話の記録の場所 |
| `home_project` | `""`（ホームのパスから作る） | 統括の記録があるフォルダの名前 |
| `out_dir` | `""`（`~/.local/share/claude-kitty/stats`） | 書き出すフォルダ |
| `notes` | `[]` | 書き出しの「数え方」の頭に足す文 |
| `timezone` | `""`（このマシンのローカルの時刻） | 日付の区切りのタイムゾーン（`"Asia/Tokyo"` など、IANA の名前） |

知らない項目があると読み込みで止まります（打ち間違いに気づくため）。詳細は [session-stats.md](session-stats.md)。

## roster（claude-roster: セッションの名簿）

| 項目 | 既定 | 意味 |
|---|---|---|
| `models` | `{}` | 役割 → モデル名（`"opus"` など）。開き直すときにこのモデルで開く |
| `ignore` | `[]` | 名簿に入れない役割 |
| `generations` | `5` | 残す名簿の世代の数（1〜50） |
| `keep_absent_hours` | `24` | ペインが無くなった役割を、自動の保存で名簿に残す時間（`claude-roster sleep` で寝かせた役割には効かない。ずっと残す） |
| `claude` | `{}` | フォルダ → 開き直すときに claude の代わりに使う、引数なしの実行ファイル（`claude-wait` の `CLAUDE_WAIT_CLAUDE`。1 語として起動するので、引数が要るなら包みのスクリプトに書く。空白・制御文字は使えない）。プロジェクトごとに権限のモードや環境の守りを決めた包みを使うとき。いちばん長く当たるフォルダを選ぶ。先頭の `~` は広げる |
| `outdated` | `{"hold_cmd": null}` | `hold_cmd`: `claude-roster restart --outdated` で、いま開き直さずに待たせる役割を出すコマンド（文字列。`/bin/sh -c` で動かし、標準出力の 1 行に 1 つの役割名）。例 `{"outdated": {"hold_cmd": "~/bin/roles-in-use"}}`。0 以外で終わる・10 秒で終わらないときは、だれも止めずに待つ。`outdated` に知らない項目があると読み込みで止まる（打ち間違いで、待たせるはずの人を止めないため） |

名簿の場所は `$CLAUDE_ROSTER_DIR`（既定 `~/.local/share/claude-kitty`）。詳細は [roster.md](roster.md)。

## relay（claude-relay: 端末をまたぐ連絡）

この節があると `claude-kitty doctor` が relay の行（sshd・鍵・相手・受け取りの登録・hook）を出す。`peers` は `claude-relay trust` / `untrust` が書き換える（手で書いてもよい）。詳細は [relay.md](relay.md)。

| 項目 | 既定 | 意味 |
|---|---|---|
| `enabled` | `true` | `false` で受け取りを全部止める（recv が拒否し、hook も渡さない）。送ることはできる |
| `name` | `null` | 自分の端末名（`claude-relay pair` が相手に渡す 1 行に使う）。`null` ならホスト名の頭。設定に書いたときだけ、`claude-relay send <この名前>/…` は `local/…` と同じく同じ端末への宛先になり、その名前は相手の名前に使えない（`null` のときのホスト名の頭は、同じ端末とみなさない） |
| `receivers` | `["left"]` | 受け取ってよい役割。`"left"` は設定ファイルの `view.left`（統括）の役割を指す（`$CLAUDE_VIEW_LEFT` は見ない。sshd から動く受け取りの側と食い違わないよう）。宛先を省いた送信は最初の役割へ |
| `max_bytes` | `16384` | 1 通の本文の上限（UTF-8 のバイト数。1〜1048576） |
| `rate` | `{"count": 30, "per_seconds": 600}` | 送り元ごとの通数の上限（`per_seconds` 秒に `count` 通） |
| `peers` | `{}` | 送る相手: 名前 → `{"host", "user", "port"}`（`port` の既定は 22）。名前は英数字と `. _ -`（64 字まで） |

## model_policy（claude-presence: 離席中のサブエージェントのモデル）

人がいないとき（離席中）の作業はゆっくりでよくトークンの少ない方を、人がいるときは呼び出しどおり（速さ優先）にする。**既定は無効**。使うには `enabled: true` と、`tools/install.sh --hooks=model`（Agent ツールの PreToolUse の hook。`--all` には入らない）が要る。人が打った時刻は claude-state の UserPromptSubmit の hook（`--hooks=state`）が記録する。

| 項目 | 既定 | 意味 |
|---|---|---|
| `enabled` | `false` | `true` で切り替える。`false` なら hook は何もしない |
| `away_minutes` | `20` | 最後に人が打ってからこれだけ（分。1〜10080）たったら離席とみなす |
| `away_model` | `"haiku"` | 離席中の実装のサブエージェントの `model`。Agent ツールの `model` に書ける別名（`haiku`・`sonnet`・`opus` など）を書く |
| `keep` | `["review", "レビュー", "評価", "verify", "検証", "調べ", "guide"]` | Agent の呼び出しの `description` か `prompt` にこのどれかがあれば変えない（レビュー・評価・調べもの）。英数字だけの語は単語として探す（大文字・小文字を区別しない。`guide` は `guideline` に当たらない）。ほかは部分一致。prompt の全体を見るので、実装の依頼に「検証してからコミット」などと書くと変わらない |
| `action` | `"deny"` | 離席中の、`away_model` でない実装の呼び出しの扱い。`"deny"` は断って `away_model` での出し直しを頼む（下の「切り替えの仕方」）。`"advise"` は断らずに通し、`away_model` が推奨であることを呼んだ Claude に知らせる（下の「知らせるだけ」）。ほかの値は設定の誤り |

- 人の入力の記録: `<置き場>/claude-presence/last.json`（置き場は `$XDG_RUNTIME_DIR`、無ければ `/tmp/claude-kitty-<uid>`）。全セッション共通の 1 つで、時刻・セッション・役割（claude-state の記録の `role`）・cwd。人の入力でないものは書かない: 頭が `<task-notification`（背景の作業の完了）・`<agent-message`（サブエージェントの報告）・`<system-reminder` のもの、`<cross-session-message`（Claude Code のセッション間メッセージ）か `[relay-wake ids=`（claude-relay の起こす知らせ）を含むもの、`state.notice` に当たるもの、`CLAUDE_KITTY_STATE=off` のセッション、入れ子の claude（ツールから動かした `claude -p` など）。印の一覧は `lib/presence.py` の `MACHINE_PREFIXES`・`MACHINE_MARKS`（claude-kitty のツールが socket に直接送る文には、このどれかを入れる）。
- 止めるのは離席中の実装の呼び出しだけ。変えないもの（呼び出しどおりに通す）: 在席中、記録が無い（一度も人が打っていない）、`keep` の語を含む、`subagent_type` が `claude-code-guide`・`Explore`・`Plan`・`web-fetch`・`fork`、`model` が `fable` か既に `away_model`、設定が壊れている、hook の途中で何かが失敗した。
- 切り替えの仕方: 入力は書き換えない。PreToolUse の `hookSpecificOutput.permissionDecision: "deny"` で呼び出しを断り、`permissionDecisionReason` で「離席中なので model を `away_model` にして同じ呼び出しを出し直してください（ほかの項目はそのまま）」と頼む。Claude が `model: "haiku"` で出し直したものは、既に `away_model` なので通る。`updatedInput` で書き換えないのは、auto mode では hook が入力を変えると判定が「a hook changed this call's input after auto mode reviewed it」で無効になって断られ、同じ返答のほかの呼び出し（Bash など）まで「another call in this response was changed after auto mode reviewed it」で断られたため（実測）。deny は判定なので入力の書き換えにはならず、ほかの呼び出しを巻き込まない見込み（実機の auto mode ではまだ確かめていない）。
- 知らせるだけ（`action: "advise"`）: 止める条件（上）に当たる呼び出しを断らず、入力も判定も変えずに通す。`hookSpecificOutput.additionalContext`（`permissionDecision` は付けない。付けなければふだんの許可の流れのまま）で、「離席中は `away_model` が推奨。足りない仕事ならこのままでよく、その場合は報告に、何に・なぜ `away_model` 以外を使ったかを 1 行」と Claude の文脈に入れる。Claude Code はこの文を system reminder として、呼び出しの結果の隣に入れる（チャットには出ない。Agent の呼び出しでは、サブエージェントが終わった・背景で始まった結果の隣なので、その呼び出しには効かず、次の呼び出しと報告に効く）。`systemMessage` は人にだけ見え Claude に届かず、終了コード 0 の stderr は Claude に見えないので使わない。haiku だけでは段取りが進まない仕事で、断ると作業が止まって本末転倒になったため（2026-12-08）。同じセッションの同じ `prompt` に 300 秒以内に知らせていれば、もう出さない（同じ依頼の出し直しに同じ文を重ねない）。止めない条件（在席・記録が無い・`keep`・種類・`fable`・既に `away_model`・設定が壊れている・失敗）は `deny` と同じで、何も出さない。
- 2 度は断らない: 同じセッションの同じ `prompt` を 300 秒以内に断っていたら、元の model のまま（または model を外して）出し直したものも通す（Claude が従わなかったとき・人が model を指定したときに、断りをくり返して作業を止めないため）。断りの文ではこのことを知らせない（毎回そう出し直されると切り替わらないため）。
- 記録: 断ったら `<置き場>/claude-presence/denials.jsonl` に、時刻・セッション・役割・元と新しい model・description・prompt の hash を残す。出し直しが `away_model` で通ったら `<置き場>/claude-presence/switches.jsonl` に、同じ項目と断った時刻（`denied_at`）を残す。切り替えの記録は、実際に軽い model で動いた呼び出しだけにするため、断ったときでなく出し直しが通ったときに書く（従わずに元の model で通ったもの、`prompt` を変えて出し直したものは載らない）。知らせたら（`advise`）`<置き場>/claude-presence/advisories.jsonl` に、断りと同じ項目を残す（断りの記録とは分ける。断りの 2 度目の見分けと切り替えの数に混ぜないため）。知らせの記録が書けない・読めないときも知らせる（数えられないだけ）。断った記録が書けない・読めないときは、2 度目を見分けられないので断らずに通す。2 度目の見分けは、件数でなく 300 秒の内の記録（回した `.1` も）で探す（ほかのセッションの断りが多くても見失わない）。
- `claude-presence [--json] [--recent N]` で、最後に人が打ってからの分数・在席/離席・どのセッションか・設定・hook・直近の切り替え・断った数（うち出し直しで切り替わった数。`--json` では `denials`）・断らずに知らせた数（`--json` では `advisories`。動き方は `action`）を見る。`claude-kitty doctor` の「モデルの切り替え」の行が、有効か（知らせるだけか）・hook が入っているかを出す。

## disk_watch（claude-state watch: ディスクの使用率の見張り）

常駐の `claude-state watch`（systemd の `claude-state-watch.service`）が、`interval_sec` ごとに各 path の `os.statvfs` で容量と inode の使用率を測り、閾値を超えたら知らせる。2026-11-23 に /tmp（tmpfs）の inode が 100% になり、全部のセッションでコマンドが起動できなくなった（テストの一時フォルダの残り）ため、その前に人と統括に知らせる。

| 項目 | 既定 | 意味 |
|---|---|---|
| `enabled` | `true` | `false` で見張らない |
| `paths` | `["/tmp"]` | 見る場所。`~` と `$VAR` / `${VAR}` を展開する（`"$XDG_RUNTIME_DIR"` など）。無い場所・無い変数を含むものは飛ばす |
| `thresholds` | `[70, 85]` | 知らせる使用率（%。20〜100）。小さい順・重なり無しにそろえる |
| `notify_role` | `null` | 知らせを送る役割のセッション（`"main"` など）。`null` ならデスクトップの通知だけ |
| `interval_sec` | `60` | 測る間隔（秒。5〜86400）。watch を起動したときにも 1 回測る |

- `claude-show` の文書の一覧の写しは自動では消えない（[README](../README.md#文書の一覧--docs--record-only--summary)）。ディスクを見張るなら、その置き場（Flatpak の Chrome なら `~/.var/app/<アプリ ID>/claude-docs` など）を `paths` に足す。
- 知らせ方: 閾値ごとに 1 回だけ。閾値より 10 ポイント下に下がってから、また超えたら、もう 1 回（閾値のあたりで上下して何度も知らせないため）。1 回で 2 つの閾値を超えたら、上の閾値の 1 通にまとめる。容量と inode は別々に数える。inode の総数が 0 以下のファイルシステム（btrfs など、数を持たないもの）は inode を見ない。
- 知らせた印は `$XDG_RUNTIME_DIR/claude-disk-watch/state.json`（無ければ `/tmp/claude-kitty-<uid>/…`）に置き、watch を起動し直しても同じ知らせを繰り返さない。送る前に書く。書けない（inode が尽きているなど）ときは、動いている間だけ覚えて errors.log に残す。
- 送り先: `notify_role` のセッションに、claude-relay 第 2 段の起こす部品（`lib/relay.py` の `WAKERS`。今は Claude Code の cross-session の socket）で 1 通。止まっているセッションも新しいターンで受け取る。socket と token は、そのセッションの hook が `relay/wake/<役割>/` に書いた記録を使うので、**その役割が `relay.receivers` に入っていて、relay の hook（`tools/install.sh --hooks=relay`）が入っている必要がある**（[relay.md](relay.md)）。claude-relay の回数の上限・受領の控えは使わない（受信箱を通らないため）。
- 送れない（記録が無い・セッションが終わった・socket の失敗）か `notify_role` が `null` なら、デスクトップの通知（Linux は `notify-send`、macOS は `osascript`）。それも出せなければ errors.log に残す（毎分くり返さない）。
- 本文の例: `[claude-kitty disk] /tmp の inode が 72%（754,975 / 1,048,576）。70% を超えました。直下は 812,400 項目。多いもの（名前の頭でまとめた数）: tmp*（810,002）、lua_*（2,301）、claude-*（1）。（claude-kitty の見張りの知らせで、ユーザーが打ったものではない。…）`。手がかりは、その場所の直下の項目を名前の頭（数字・乱数の部分から先を `*` にした形。`tmp0`・`tmpp1rtt87k` → `tmp*`、`lua_ab12` → `lua_*`、`pytest-123` → `pytest-*`）でまとめた数の上位 3 つと、直下の項目の数。区切りの無い頭に乱数が続く名前（`mktemp -d /tmp/fooXXXXXX` の形）は、共通の頭（`foo*`）にまとめ直す。直下が 2,000 項目より少ないときは、残りの時間で直下のフォルダごとの中の数も数え、上位 2 つを「中が多いもの」として出す（1 つのフォルダの下に積もる形。`claude-<uid>/` の scratchpad・`pytest-of-<user>/` など。時間切れなら、数えたところまでを「以上」で出す）。直下の小さな一時フォルダが何十万も並ぶ形では、中は数えず名前の頭でまとめた数で指す（中を数えた上位は `tmp0（5）` のように原因を指さないため）。場所がリンクなら、たどった先を数える。直下を 1 秒で数え終わらなければ省く。頭の `[claude-kitty disk]` は claude-presence が人の入力と数えない印（`lib/presence.py` の `MACHINE_MARKS`）。
- 知らない項目があれば設定の誤りとする（書き間違いで黙って既定のまま動かないため）。`"disk_watch": null` は書いていないのと同じ（既定で見張る）。
- `claude-state watch --once` は測った値（と超えている閾値）を出すだけで、知らせず、印も付けない（常駐の watch の知らせを横取りしないため）。
- watch は色の見張りと同じ流れで動くので、測る・数える・送る間は色の見張りが待つ。直下を数えるのは 1 秒まで、送るのは閾値を超えたときだけ（socket は 1 つにつき 3 秒、通知は 5 秒まで）。`os.statvfs` には時間の上限が無いので、応答しなくなりうるネットワークのマウントは `paths` に入れない。
- 送れずデスクトップの通知も出せなかった知らせは送り直さない（印は付くので、次は 10 ポイント下がってから超えたとき）。
- `claude-kitty doctor` の「ディスク: <path>」の行に、使用率と、閾値を超えているか（超えていれば注意）を出す。設定が壊れていれば「設定: disk_watch」が NG になり、watch は見張りだけを止めて（色の見張りは続ける）errors.log に残す。
- 設定を変えたら `systemctl --user restart claude-state-watch.service`（watch は起動したときに設定を読む）。

## permission_watch（claude-state watch: 許可の待ちの知らせ）

常駐の `claude-state watch` が、claude-state の記録の許可の待ち（Claude Code の許可の確認。サブエージェントのツールのものも）が `minutes` 分続いたセッションを、統括の受信箱に 1 回知らせる。確認がペインに出たまま誰も気づかずに、長く止まることがあるため。既定は切。

| 項目 | 既定 | 意味 |
|---|---|---|
| `enabled` | `false` | `true` で知らせる |
| `minutes` | `5` | 待ちがこれだけ（分。1〜1440）続いたら知らせる。人がそのペインの前にいて、すぐ答える場合に鳴らさないため |

- 送り先は、待ちの役割のいたタブの統括（名簿の `leads`。[roster.md](roster.md#役割--その統括leads)）。名簿に無い・その統括が自分自身か `view.left`・`relay.receivers` に無い・いま動いていない（relay の起こすための記録が無い）ときは `waits.master_role`（`null` なら `view.left`、無ければ `main`）で、統括へ回した理由を本文の頭に 1 行添える（決め方は claude-waits と同じ。[waits.md](waits.md#届け方)）。届け先ごとに 1 通にまとめる。名簿は知らせる待ちがあるときだけ読む（watch を起動し直さなくても、名簿の変化が効く）。`disk_watch.notify_role` とは別の設定で、受信箱に置いて会話に渡すため（claude-relay の受け口。止まっているセッションでも、次のターンで受け取る）。**統括が `relay.receivers` に入っていて、relay の hook（`tools/install.sh --hooks=relay`）が入っている必要がある**（[relay.md](relay.md)）。届いた枠の送り元は `claude-state`、返信不要。
- 本文は、1 回の見回り（5 秒ごと）で見つかった分を 1 通に、1 件 1 行: `許可の確認が 5 分以上、答えられていない: 役割 dev-a のツール Bash（サブエージェントの待ち）、待ち始め 12/16 10:03`。役割の無い記録は「役割不明（kitty のペイン 12）」か「役割不明（セッション <id の頭 8 文字>）」、ツール名が分からなければ「ツール不明」。本文は `relay.max_bytes` に収め、入らない行は行ごと省いて末尾に「（ほか N 件。長いので省いた）」と添える。コマンドの本文・ツールの入力は、本文にもログにも出さない（秘密が混じりうるため）。
- 同じ待ち（セッション・待ち・待ち始めの時刻の組）は 1 回だけ。待ちが解消したら（2 回続けての見回りで記録に見えなければ。1 回だけ見えなかったときは、同じ待ちで鳴らし直さない）、次の待ちでまた知らせる。統括自身の待ちは知らせない（`view.leads` のタブごとの統括は統括として扱わず、その待ちも知らせる）。
- 数え始めは、待ち始めと、そのあとにそのペインへフォーカスが入った・出た最後の時刻の遅い方（人がそのペインに触れたら数え直すが、見て答えずに離れた待ちも、そこから `minutes` 分で知らせる）。kitty の外のセッションは待ち始めからだけ数える。
- 知らせた印は `$XDG_RUNTIME_DIR/claude-perm-watch/state.json`（無ければ `/tmp/claude-kitty-<uid>/…`）。中は組の sha1 だけ。送る前に書き、watch を起動し直しても同じ知らせを繰り返さない。
- 送れない（relay の受け取りを止めている・統括が `relay.receivers` に無い・受け取りの失敗）ときは、理由ごとに 1 回だけ errors.log に残し、送り直さない。デスクトップの通知・音は出さない。
- `claude-state watch --once` は、許可の待ちの一覧（役割・ツール・待ち始めからの分・知らせ済みか）を出すだけで、送らず、印も付けない（フォーカスでの数え直しは常駐だけが知っているので、分は待ち始めから数える）。統括自身の待ちには「（統括。知らせない）」と添える。`waits.master_role` 以外の統括へ届く待ちには「 → 統括 lead-b」と添える。
- `claude-kitty doctor` の「設定: permission_watch」が設定の誤りを、有効なときの「許可の待ちの知らせ」が、統括の名前・`relay.receivers` に入っているか・watch のサービスが動いているか（macOS は launchd に読み込まれているか）を出す。設定が壊れていれば、watch はこの知らせだけを止めて（色の見張りは続ける）errors.log に残す。知らない項目は設定の誤り。`"permission_watch": null` は書いていないのと同じ。
- 設定と統括の名前は watch の起動時に読む。変えたら `systemctl --user restart claude-state-watch.service`。限界は [README](../README.md) の claude-state の節。

## statusline（claude-statusline: ステータス行）

任意の `bin/claude-statusline`（Claude Code の `statusLine` に入れたときだけ使う。[statusline.md](statusline.md)）の表示を変える。

| 項目 | 既定 | 意味 |
|---|---|---|
| `name` | `false` | `true` で行の先頭にセッション名を、claude-state の状態の色つきで出す（今までの表示）。既定は出さない（Claude Code が入力欄の枠にセッション名を出し、重なるため。状態はペインの背景色で見る）。名前の色も一緒に出なくなる。ほかの区切りが 1 つも無いときだけは、設定によらず名前（無ければ `?`）を出す。`true` / `false` 以外（`null` も）は誤り |
| `context` | `true` | `false` でいまの会話の長さ（`ctx 380k`）を出さない |
| `context_thresholds` | `[200000, 400000]` | 会話の長さの色を変えるトークン数（小さい順・重なり無し。1〜10 億）。この数**以上**で、同じ位置の色にする（既定: 20 万未満は色なし、20 万以上は淡い黄、40 万以上はくすんだ橙）。`[]` なら色を付けない |
| `context_colors` | `[186, 173]` | `context_thresholds` の各段の色（256 色の番号 0〜255。しきい値と同じ数）。週の使用量（`208`・`196`）と待受中の名前（`208`）と見分けられるよう、淡い色にしてある |
| `weekly_roles` | `["left"]` | 週の使用量（`rate_limits.seven_day` の残り時間と %）を出す役割のリスト。セッションの名前（`session_name`）か、claude-state の記録の役割（kitty の `role`）が当たれば出す。`"left"` は `view.left`（環境変数 `CLAUDE_VIEW_LEFT` が優先）、`"*"` は全員、`[]` は誰にも出さない。週の使用量はアカウントで 1 つなので、既定は統括だけ |
| `weekly_thresholds` | `[85, 95]` | 週の使用量の色を変える %（0〜100、小さい順）。% の整数部がこの数を**超え**たら、同じ位置の色にする（既定: 86 % から橙、96 % から赤） |
| `weekly_colors` | `[208, 196]` | `weekly_thresholds` の各段の色（0〜255。しきい値と同じ数） |
| `waits` | `true` | `false` で自分の役割の claude-waits の待ちの数（`wait: N`。0 なら出さない）を出さない（[waits.md](waits.md)） |
| `usage_file` | `true` | `rate_limits` の 7 日・5 時間の % と戻る時刻を書き出す場所（[statusline.md の「使用量のファイル」](statusline.md#使用量のファイルusagejson)）。`true` は既定の置き場（`$XDG_STATE_HOME/claude-kitty/usage.json`。`CLAUDE_CONFIG_DIR` が `~/.claude` 以外なら `usage-<8 桁>.json`）。絶対パスか `~/…` で変える（どの `CLAUDE_CONFIG_DIR` のセッションもそこに書く）。`false` / `null` で書かない。相対パスと `~` だけは誤り |
| `usage_warn_percent` | `96` | `claude-statusline usage` が「以上」と判定する %（0〜100）。1 つの数なら両方の窓に、`{"seven_day": 96, "five_hour": 90}` の形なら窓ごと（書かない窓は 96）。`--over N` が優先 |
| `usage_accounts_file` | `true` | アカウントごとの使用量の記録（kitty のタブバーの右に出す。[statusline.md の「タブバーの使用量」](statusline.md#タブバーの使用量アカウントごと)）の置き場。`true` は `$XDG_STATE_HOME/claude-kitty/usage-accounts.json`（`CLAUDE_CONFIG_DIR` で分けない）。書き方は `usage_file` と同じ（絶対パスか `~/…`、`false` / `null` で書かない） |
| `account_labels` | `{}` | タブバーに出すアカウントの名前。`{"<accountUuid の頭 4 文字以上>": "名前"}`（名前は 16 文字まで。大文字小文字は区別しない。いくつも合えば長い方）。書かないアカウントは、メールアドレスの @ より前（`account_email_labels`）、分からなければ初めて見た順に `A`・`B`…（`tabbar_accounts` が `"labeled"` のときは出さない） |
| `account_email_labels` | `true` | `account_labels` に名前の無いアカウントを、タブバーで記号（`A`・`B`…）の代わりにメールアドレスの @ より前で出す。そのため、ログインしているアカウントの @ より前だけを記録（`usage_accounts_file`）に残す（@ より後ろ・氏名・組織は残さない）。`false` で出さず、新しく残さず、前に残したものも次に記録を書くときに消す。`true` / `false` 以外（`null` も）は誤り（[statusline.md の「名前」](statusline.md#名前account_labels)） |
| `account_email_label_width` | `10` | `account_email_labels` で出す名前の幅（桁。全角は 2）。超えたら切って末尾に `…`。2〜32 の整数以外は誤り |
| `tabbar_window` | `"seven_day"` | タブバーに出す窓（`"seven_day"` か `"five_hour"`）。% の色は `weekly_thresholds` / `weekly_colors` を使う（文字の色そのものは変えられない） |
| `tabbar_accounts` | `"all"` | タブバーに出すアカウント。`"all"` は記録にある全部、`"labeled"` は `account_labels` に名前を書いたアカウントだけ（いまログインしているアカウントでも、名前が無ければ出さない。名前が 1 つも当たらなければ右に何も出さない）。記録（`usage_accounts_file`）には、どちらでも全部を残す。`"all"` / `"labeled"` 以外は誤り |
| `tabbar_current` | `true` | `false` で、いまログインしているアカウントを明るい色と太字で見分ける表示をやめ、全部を同じ明るい色・太字なしで出す（灰色も使わない。% の色は `weekly_thresholds` / `weekly_colors` のまま）。`true` / `false` 以外（`null` も）は誤り |
| `tabbar_separator` | `" \u2503 "` | タブバーのアカウントの間の区切り（既定は太い縦線 `┃` を空白で挟んだもの）。そのまま出す（`"  "` で前の空白 2 つに戻る）。アカウントが 1 つなら出さない。幅は短い形に切り替える判断に入る。1〜8 文字の文字列で、空文字列・制御文字（タブ・改行など）・文字列以外は誤り |
| `tabbar_separator_color` | `250` | `tabbar_separator` の色（256 色の番号 0〜255。既定はライトグレーで、ほかのアカウントの古い値の灰 `244` と見分ける）。整数以外（`null`・`true` も）は誤り |

- 設定が壊れていれば、既定で出したうえで、行の末尾に「設定の誤り（claude-kitty doctor）」と出す（`claude-kitty doctor` の「設定: statusline」が NG）。`state` が壊れていても同じ（`name: true` のときの名前の色は既定に戻す）。
- `name: true` のときの名前の色は `state.colors.<状態>.name`、`sub: N` の色は `state.subagent_colors.running`（claude-state と同じ設定）。

## waits（claude-waits: 待ちと定例の台帳）

`claude-waits`（[waits.md](waits.md)）の常駐と届け方を変える。

| 項目 | 既定 | 意味 |
|---|---|---|
| `enabled` | `true` | `false` で `check`・`run` が何も調べず、届けない（台帳への登録・一覧・hook はできる） |
| `poll_seconds` | `60` | 常駐 `claude-waits run` が台帳を調べる間隔（秒。5〜3600）。出来事の待ちは、これと各自の `--every` の長い方ごとに調べる。時刻の待ちは、予定の時刻からこの秒数ほど遅れて届く |
| `master_role` | `null` | 統括の役割。期限切れの知らせと、持ち主が不在・`relay.receivers` に無いときの知らせの届け先。`null` なら設定ファイルの `view.left`（無ければ `main`。`$CLAUDE_VIEW_LEFT` は見ない: 常駐は kitty の外から動くので、`relay.receivers` の `"left"` と同じ決め方） |
| `catchup_hours` | `12` | 常駐が止まっていた（PC が寝ていた）間に過ぎた時刻の待ちを、後追いで発火する窓（時間。0〜168）。いちばん近い予定がこの時間より前なら発火せずに次の予定へ。何回分過ぎていても後追いは 1 回だけ。窓は少なくとも `poll_seconds` の 2 倍（0 でも定刻の分は届く） |
| `claude` | `["claude", "-p"]` | `--prompt-file` の待ちを動かすコマンドと引数（プロンプトは標準入力で渡す）。権限のモードなどを足すならここに |
| `prompt_timeout_seconds` | `1800` | `claude -p` の上限（秒。10〜21600）。超えたら止め、そこまでの出力を届ける |
| `cmd_timeout_seconds` | `60` | `--when-cmd` と `gh api` 1 回の上限（秒。1〜600）。超えたら成立しないとみなす |
| `body_max` | `1000` | 知らせに添える出力（`--when-cmd` の stdout・`claude -p` の出力）の先頭の字数（100〜8000）。全文は `claude -p` ならファイルに残る。知らせ全体は `relay.max_bytes` に収める |
| `keep_days` | `7` | 済み（done）・期限切れ（expired）の記録と `claude -p` の出力（`waits/out/`。こちらは最低 1 日）を残す日数（0〜365）。過ぎたら check が消す |

- 知らない項目があれば設定の誤りとする（書き間違いで黙って既定のまま動かないため）。`"waits": null` は書いていないのと同じ。
- 常駐は毎回この節を読み直すので、変えても起動し直さなくてよい。

## prompt_suffix（claude-prompt-suffix: 文の最後の略号）

任意の `bin/claude-prompt-suffix`（`tools/install.sh --hooks=suffix` で入れたときだけ使う。[prompt-suffix.md](prompt-suffix.md)）の略号と文を変える。

| 項目 | 既定 | 意味 |
|---|---|---|
| `enabled` | `true` | `false` で何も足さない |
| `language` | `"ja"` | 既定の略号の文と断りの文の言語（`ja`・`en`）。`en` の既定には `next` が無い（句点の無い英文の終わりの語と重なるため） |
| `suffixes` | `{}` | 既定の略号（`wdt`・`opt`・`pre`・`desc`・`next`・`ss`・`aq`・`sub`・`htpre`・`rec`）に重ねる略号。名前 → 文字列（足す・置き換える）か `null`（消す）か `{"text": …, "with_number": …}`（`desc 2`・`desc T7` のように番号か ID を取る略号。`{n}` がユーザーの書いたとおりの番号か ID。文の頭に置けるのは `desc` だけ）。文に `{screenshot}` を書くと最新のスクリーンショットのパスと時刻になる |
| `number_lists` | `false` | `true` で、略号の無い文にも毎回「案・判断・指摘の一覧には番号を振る」を足す（`desc 2` で指せるように。毎ターン 60 トークンほど増えるので、CLAUDE.md に書く方を勧める） |
| `notice` | `true` | 拾ったときに画面に「略号 wdt を適用」の 1 行を出す |
| `screenshot_dir` | `null` | `ss` が見るスクリーンショットの置き場（文字列か、そのリスト。glob・`~` を使える）。`null` は OS の普通の場所（Linux は `<ピクチャ>/Screenshots`・Spectacle の保存先・Steam など、macOS は保存先の設定・`~/Desktop`・Steam） |
| `screenshot_by_cwd` | `{}` | 作業フォルダ → 置き場（文字列かリスト）。両方を realpath にして、フォルダの区切りで前方一致する一番長いものを、`screenshot_dir` より先に使う（キーに glob は使えない） |
| `screenshot_names` | `null` | スクリーンショットとみなす名前（大文字小文字を区別しない glob のリスト）。`null` は既定（`Screenshot*`・`スクリーンショット*`・`Bildschirmfoto*` などと Steam の `YYYYMMDDhhmmss_N.jpg`）。`["*"]` で全部の画像 |
| `screenshot_max_age_min` | `120` | 一番新しいものがこの分数より古ければ「新しいスクリーンショットは無い（最新は…）」と書く。`null` で古さを問わない |

- 正しくない項目はその項目だけ既定に戻し、正しくない略号は使わない（`claude-kitty doctor` の「設定: prompt_suffix」が NG）。止めるのは環境変数 `CLAUDE_PROMPT_SUFFIX=off`。

## mode（claude-mode: ユーザーの活動のモード）

任意の `bin/claude-mode`（`tools/install.sh --hooks=mode` で hook を入れたときだけ働く。[mode.md](mode.md)）のモード（`active` / `sleep`）の合図・指示のファイル・色を決める。
節が無い・`enabled` が `false`・`role` が空なら、hook は何も読まず何も書かない（`claude-mode get` は `active`）。

| 項目 | 既定 | 意味 |
|---|---|---|
| `enabled` | `true` | `false` で止める（`role` を書いても働かない） |
| `role` | `""` | 合図を聞く役割（kitty のペインの `--var role=<名前>`。ふつうは統括）。このペインの、人が打った発言だけを合図とみる。空なら止める |
| `signals.active` / `signals.sleep` | `["おはよう", "作業開始"]` / `["おやすみ", "sleep"]` | 合図の言葉のリスト（文字列 1 つでもよい）。書いたモードだけ置き換える。発言が 1 行で、前後の空白を除いた頭がこの言葉で始まり、残りが `tails` の語尾と句読点・記号だけで、`max_chars` 字以下のときだけ合図（英字は大文字・小文字・全角を区別しない） |
| `tails` | `["ございます", "なさい", "します", "です", "ー"]` | 合図の言葉のあとに 1 つだけ付けてよい語尾。そのあとに残ってよいのは句読点・記号・空白・絵文字だけ（`?` `？` `-` `_` を除く）。それ以外が残れば合図でない（「sleep.md を読んで」「おやすみの間の手順は？」）。空のリストなら語尾は付けられない |
| `max_chars` | `20` | 合図とみる発言の長さの上限（1〜200 字。前後の空白を除いて数える） |
| `files.active` / `files.sleep` | `null` | そのモードの指示のファイル（`~` を使える）。切り替えたときと、要約・起動し直し（SessionStart）のときに中身を会話に渡す（頭の 9000 字まで）。`null` なら渡さない。claude-mode は読むだけ |
| `colors.sleep` | `"#2a2438"` | sleep のあいだの `role` のペインの背景（`#rrggbb`）。待受中（waiting）の色だけはそのまま。active では claude-state の状態の色に戻る |
| `log` | `null` | 切り替えのたびに `MODE: sleep 2026-11-30 05:10 JST 「合図の原文」` を 1 行足すファイル（`~` を使える。フォルダは作らない）。`null` なら書かない |

- 正しくない項目はその項目だけ既定に戻し、`<runtime_dir>/claude-mode/errors.log` に残す（`claude-kitty doctor` の「設定: mode」が NG）。

## agent_context（claude-state: サブエージェントの会話の先頭に入れる文）

サブエージェントが起動するたびに、決めた文をその会話の先頭（最初の依頼文の前）に入れる。依頼文に毎回手で書いている決まり文句（「報告にこの欄を付ける」など）を、書き忘れないようにするため。
入れるのは `claude-state hook SubagentStart`（状態の色のために入っている hook。`settings.json` は変えない）が返す `hookSpecificOutput.additionalContext`。節が無い・`rules` が空なら、hook は今までどおり何も出力しない。仕組みと限界は [agent-context.md](agent-context.md)。

```json
"agent_context": {
  "rules": [
    {"roles": ["env"], "except_types": ["web-fetch", "claude-code-guide", "statusline-setup"],
     "text": "報告の頭に『引いた資料』の欄を付ける。関係のない仕事なら『引いた資料: 関係なし』と 1 行だけ書く。"}
  ]
}
```

| 項目 | 既定 | 意味 |
|---|---|---|
| `rules` | `[]` | 規則の並び。上から順に見て、当たったもの全部の `text` を空行でつなげて入れる。1 つも当たらなければ何も出さない |
| `rules[].roles` | `["*"]` | 文を入れるセッションの役割の名前の並び（空にはできない）。`"*"` は役割の付いたセッション全部。役割は、サブエージェントを起こした親のセッションの claude-state の記録から読む（kitty には聞かず、作業フォルダからは推さない）。役割の無いセッション（kitty の外など）には入れない |
| `rules[].except_types` | `[]` | 文を入れないサブエージェントの種類（hook の入力の `agent_type`）の並び。入力に `agent_type` が無いときは除かない |
| `rules[].text` | （必須） | 入れる文（空白だけでない 1〜4,000 字） |

- 入れる文の合計（つなぎの空行を含む）が 9,000 字を超えるときは、超える規則の分を入れず（後ろの規則は続けて見る）、claude-state の errors.log に 1 行残す（直前に書いた agent_context の行と同じ文なら書き足さない。`additionalContext` は 10,000 字を超えるとファイルに回され、読まれないため）。
- 設定の形が正しくないとき（`rules` が並びでない・`text` が空や 4,000 字超え・知らない項目がある、など）は、どの規則の文も入れず、errors.log に理由を 1 行残す（同じ文が続くときは書き足さない。設定ファイル全体が JSON として読めないときは errors.log に書かない）。`claude-kitty doctor` の「設定: agent_context」が「設定が正しくない」と NG。全部の規則が当たったときの合計が 9,000 字を超えうるなら、doctor の「agent_context の字数」が WARN。状態の記録は今までどおり行う。`"agent_context": null` は書いていないのと同じ。
- 入れたかどうかは記録しない。読み直すのは hook のたび（変えたらすぐ効く）。

## 設定ファイルの外のもの

| 環境変数 | 意味 |
|---|---|
| `CLAUDE_KITTY_KITTY` / `CLAUDE_KITTY_KITTEN` | kitty / kitten の場所（既定は公式インストーラの `~/.local/kitty.app/bin/`、無ければ PATH、macOS は `/Applications/kitty.app/Contents/MacOS/`） |
| `CLAUDE_KITTY_QDBUS` | KWin を呼ぶ qdbus の場所（既定は PATH の `qdbus`・`qdbus6`・`qdbus-qt6` の最初のもの） |
| `CLAUDE_KITTY_CLASS` / `CLAUDE_KITTY_START_AS` | `claude-kitty` が起動する kitty の窓のクラス（既定 `kitty-claude`。Linux だけ。macOS の kitty には `--class` が無い）と起動の形（既定は `kitty.maximize` で `maximized` か `normal`） |
| `CLAUDE_KITTY_UNSET` | `claude-kitty` が kitty を起動する前に消す環境変数を足す（空白区切りで、名前か `FOO_*` の形の接頭辞）。`CLAUDE*`（`CLAUDE_KITTY_*`・`CLAUDE_VIEW_*` を除く）と、呼んだ側の端末のもの（`CMUX_*`・`C11_*`・`GHOSTTY_*`・`TMUX` など）は既定で消す |
| `CLAUDE_KITTY_WAIT` | macOS で、起動した kitty がすぐに失敗していないかを見る秒数（既定 2） |
| `CLAUDE_KITTY_BIN_DIR` | `tools/install.sh` と `claude-kitty doctor` が見るコマンドのリンクの場所（既定 `~/.local/bin`） |
| `CLAUDE_CONFIG_DIR` | Claude Code の設定のフォルダ（既定 `~/.claude`。`settings.json` の hook をここで探す） |
| `CLAUDE_GUARD_ALLOW` | claude-guard のガードを名前で通す（[guard-hook.md](guard-hook.md#通す道)） |
| `CLAUDE_KITTY_LAUNCH_AGENTS` | macOS: `tools/install.sh --launchd` と `claude-kitty doctor` が見る LaunchAgent の場所（既定 `~/Library/LaunchAgents`） |
| `CLAUDE_BROWSER_MAC_TITLEBAR` | macOS: claude-browser が kitty の窓から差し引くタイトルバーの高さ（ポイント。既定は kitty.conf の `hide_window_decorations` が `titlebar-only` などなら 0、それ以外は 28） |
| `XDG_RUNTIME_DIR` | ツールの記録（claude-state・claude-browser・claude-wait など）と kitty の socket の置き場。無ければ（macOS など）記録は `/tmp/claude-kitty-<uid>`、socket は `/tmp/kitty-<pid>`（macOS は両方を探す） |
