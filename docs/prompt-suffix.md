# claude-prompt-suffix（文の最後の略号）

指示の文の最後に短い略号を付けて、返答の形を決める（`このやり方どう思う？ wdt` = 意見だけ、`desc 2` = 2 番を解説）。
CLAUDE.md に略号の意味を書いてモデルに任せるだけだと、効いたり効かなかったりする。
`bin/claude-prompt-suffix` は UserPromptSubmit hook で文の最後の略号（と文の頭の `desc <番号か ID>`）を拾い、その意味をモデルに渡す（`additionalContext`）。
画面には 1 行「略号 wdt を適用」と出る（`systemMessage`）。

- 判定はコマンド型の hook の中だけで行う（Python 3 の標準ライブラリ。AI は使わない）。
- 略号が無ければ何も足さない（トークンを毎ターン増やさない）。何が起きても exit 0 で、入力は止めない。
- 入れるかは任意。`tools/install.sh --hooks=suffix` と明示したときだけ入る（`--all` には入らない。`claude-statusline` と同じ）。

## 既定の略号

| 略号 | 意味（モデルに渡す文の要約） |
|---|---|
| `wdt` | 意見だけを聞いている。作業の指示ではない。ファイルの変更・コミット・他のセッションやサブエージェントへの変更の依頼はしない（読むだけの調べものはよい） |
| `opt` | 案を 2〜4 つ、番号を振って出し、それぞれに推奨度と信頼度を付け、おすすめを 1 つ選ぶ。選ばれるまでは実装しない |
| `pre` | 生成物を見せる（HTML なら HTML、画像なら画像を開く。kitty 上なら `claude-show <file>`。デプロイしていればその URL） |
| `desc` | 解説だけ。作業はしない（読むだけの調べものはよい）。直前の話題を解説する |
| `desc <番号か ID>` | 指した項目を解説する。番号は直前の返答の項目（`desc 2`、`desc 2,3`、`desc 1-3`）、ID はタスクリストの `T<ID>`（`desc T7`、`desc T7,T9`）か、直前までの返答に出た「英数字-数字」の ID（`desc 12-3`、`desc ab-3`）。文の頭にも置ける（`desc T7 のところをもう少し`。下の「文の頭の desc」）。どこを指すか分からなければ、確認してから |
| `next` | ユーザーが決めることを、1 回の返答に 1 つだけ聞く。自分で決められるものは決めておく。1 行目に「残り N 件のうち 1 件目」と何を決めるかを書き、その 1 件だけを聞く（残りの件の題は並べない。選択肢に A・B・C を振り、おすすめを添える。「A」や「おすすめで」と一言で答えられるように）。答えを受けたら進め、`next` を打ち直されなくても次の 1 件を同じ形で聞く。全部済んだら決まったことをまとめて知らせる。別の話が始まったら順番に聞くのをやめる。決めることが無ければ「決めることはありません」と書く（`language: "en"` の既定には無い。下の「拾ってしまうもの」。一覧で聞く形が要るなら下の「設定」） |
| `ss` | 最新のスクリーンショットを開いて見てから答える。hook が最新の画像のパスと時刻を添える（下の「スクリーンショット」） |
| `aq` | （any question）作業を始める前に、分からない点や決めておきたい前提を番号を振って聞き、答えを待つ。自分で決められる小さな選択は決めて書いておく。聞くことが無ければ「質問なし」と書いて進める。ほかの略号の指示は答えを受けてから従う |
| `sub` | 作業はサブエージェントにさせ、自分は依頼・確認・報告にとどめる。コードを書かせたら、別のサブエージェントに差分と目的だけを渡してレビューさせる |
| `htpre` | 結果を人が読める HTML のページにまとめてファイルに保存し、開いて見せる（kitty 上なら `claude-show <file>`）。置き場はリポジトリのコミットに紛れない所。`pre` を並べなくてよい |
| `rec` | （recommend）直前の返答で出した推奨（おすすめ）をすべて採用する。聞き返さずに進め、終わったら結果を知らせる。推奨の無い項目、外へ出す操作（push・公開・アップロード）、元に戻せない操作は採用に含めず、確認する |

- 並べると全部効く: `どれがいい？ opt wdt`（案を出す + 意見だけ）。`aq` を並べると、先に質問して答えを待ち、ほかの略号の指示は答えを受けてから従う（`opt aq` = 質問 → 答え → 案）。`sub htpre` = サブエージェントに調べさせ、HTML のレポートで見せる。`wdt sub` = サブエージェントには読むだけの調べものをさせる。`wdt htpre` = 意見を HTML で見せる（見せるための HTML の保存は「変更しない」に数えない）。`opt` の返答の後に `rec` = 案のおすすめで進める。4 つまで。同じものは 1 回に数える。
- 大文字小文字は区別しない（`WDT` も同じ）。
- 使える略号と文は `claude-prompt-suffix list`、ある文で拾うかは `echo 'どう思う？ wdt' | claude-prompt-suffix check`（拾えば exit 0 と足す文、拾わなければ 1。文の最後が `nq` なら、その旨の 1 行も出す）。

### nq（待ちを下ろす）

文の最後の `nq` は、判断待ち（claude-state の pending）の一覧と、セッションが付けた待ち（`claude-state waiting`）を下ろす印。受け持つのは claude-prompt-suffix ではなく `claude-state` の UserPromptSubmit hook で、claude-prompt-suffix を入れていない端末でも動く（動きは [pending.md](pending.md) の「nq」）。

- `nq` の 1 語だけ: 待ちを下ろし、入力を止める（担当には送らず、次に担当へ届く入力に「前の問いは取り下げた」と 1 行添える）。画面に、下ろしたものと残っている待ち（`判断待ち（2 件）と、セッションが付けた待ちを下ろした。残っている待ち: 許可の確認` など）。Claude Code が止めた知らせの頭に固定の 1 行（`UserPromptSubmit operation blocked by hook:`）を付けるので、画面では 2 行になる。
- 文の最後に付けた（`別の件です nq`）: 下ろしてから、文をそのまま送る。画面に 1 行（0 件でも）、担当には断りの 1 行。
- 拾う決まりは、上の「混同を防ぐ決まり」と同じ（最後の語だけ）。claude-prompt-suffix は最後の `nq` を飛ばしてから略号を探すので、`どう？ wdt nq` は wdt も効く。`… nq wdt` の `nq` は最後の語でないので拾わない（並べるなら `wdt nq` の順）。
- 略号の表には入らない（`list` に出ない）。設定の `suffixes` に `nq` を書いても、組み込みの `nq` が先に効く。`notice: false` でも、下ろしたことの 1 行は消えない。

## 混同を防ぐ決まり

拾うのは、次をすべて満たすときだけ。

1. **貼り付けた文は除く。** Claude Code は、まとめて貼り付けた文（入力欄で `[Pasted text #1 +N lines]` に畳まれるもの）を hook の `prompt` の中で `<pasted_content id="1a2b">` … `</pasted_content id="1a2b">` で包む（Claude Code 2.1.331 で確認。id は 4 桁の 16 進だったが、変わっても外れないよう `"` と改行以外の 64 字までを受ける）。この範囲を除いてから見る。貼り付けた文の最後が `next` でも拾わない。
   - 「打った文 + `wdt` + 貼り付け」（`これどう思う？ wdt` と打ってから長い文を貼る）は、貼り付けを除くと最後の語が打った `wdt` なので拾う（意図どおり）。
   - 畳まれない短い貼り付け（数行まで）は、打った文と見分けがつかない。
2. **最後の語が単独のとき。** 最後の行の最後の語で、後ろに何も無い（句読点も付かない）。前は空白（全角の空白も）・改行・**ASCII 以外の字**（ひらがな・漢字・全角の句読点など）なら区切りとみなす: `以上の仕組みについてwdt`・`…は？wdt`・`HTMLでまとめてpre`・`これについてdesc 2` は拾う。ASCII の字と全角の英数字（`ＡＢＣ`・`１２３`）の直後は語の一部とみなして拾わない: `pre-commit`・`xwdt`・`wdt2`・`desc2`・`--pretty=desc`・`ok?wdt`。番号は ASCII の数字だけで、範囲は `-`（`desc 1-3`）、区切りは `,`・`、`・`，`（`desc 2、3`）。ID も番号の位置に書ける（下の「番号と ID」）。最後に画像の `[Image #1]` が付いていれば、それを除いて見る。見るのは最後の行だけなので、番号付きの答えの途中の行に付けた略号（`1. はい wdt` の次に `2. …` が続くもの）は拾わない。`wdt。`・`next.`（後ろに句読点）も拾わない。
3. **最後の行がコード・コマンド・引用なら見ない。** 閉じていないコードブロック（```` ``` ```` か `~~~`）の中、`$ ` か `% ` で始まる行（シェルの入力）、`--` を含む行（オプション付きのコマンド）、`>` で始まる行（引用）。文がスラッシュコマンドの形（`/review …`・`/plugin:cmd …`。`/var/log …` のようなパスは当たらない）か `!` で始まるとき（シェルのモード）も見ない。
4. **打った文でないものは見ない。** 貼り付けを除いた文に次の印があるとき: 別のセッションからのメッセージ（`<cross-session-message`・`<agent-message`・`<teammate-message`）、背景の仕事の知らせ（`<task-notification`）、claude-relay のメッセージ（`<relay-message`）、`[SYSTEM NOTIFICATION`。Claude Code がユーザーの入力の形で渡すことがあるが、最後の語はユーザーの略号ではないため。
5. **拾ったら画面に 1 行。** `略号 desc 2 を適用`・`略号 desc T7 を適用`（`notice: false` で出さない）。思っていないときに拾ったら気づけるように。
6. **足す文は断り付き。** 「ユーザーの文の最後の「X」を略号とみなした。明らかに文の一部なら無視してよい。」の後に、略号ごとの意味を 1 行ずつ。文の頭で拾ったときは「頭の「desc T7」」、両方なら「頭の「desc 2」と最後の「wdt」」。

入力に `agent_id` があるときも見ない（サブエージェントの入力に UserPromptSubmit を呼ぶ版があったときの保険。親のモデルが書いた文なので。Claude Code 2.1.331 がサブエージェントの入力でこの hook を呼ぶかは確認していない）。

### 番号と ID

番号を取る略号（`desc` と、設定の `with_number` を持つもの）の後ろには、番号か ID を `,`・`、`・`，` で 10 個まで並べられる（`desc T7,T9`・`desc 2、T5`）。1 つずつは次のどれか（ASCII の英数字だけ。全角の `Ｔ７` は当たらない）。

| 形 | 例 | 読み |
|---|---|---|
| 数字 3 桁まで | `2` | 直前の返答の番号 |
| `T` か `t` + 数字 4 桁まで | `T7`・`T27` | タスクリストの ID |
| 英数字 12 字まで + `-` + 数字 4 桁まで | `1-3`・`12-3`・`ab-3` | 番号の範囲か、項目の ID |

- 「数字-数字」（`1-3`・`12-3`）は、範囲とも ID とも読める。hook は決めず、書いたとおり（`{n}` = `12-3`）をモデルに渡し、範囲か ID かを直前までの返答と照らして決めさせる。今までの範囲の `desc 1-3` は同じ文字のまま渡るので、読み方は変わらない（モデルに渡す文に「1-3 は範囲」の例を残してある）。
- 大文字小文字も書いたとおりに渡す（`T7` を `t7` にしない）。画面の 1 行も `略号 desc T7 を適用`。
- `T`・`T7x`・`2-`・`ab`（数字の無いもの）・5 桁の数字・`-` を 2 つ以上つないだ形（`1-2-3`。前は拾っていた）は当たらない。番号を取らない略号の後ろの ID（`opt T7`）も拾わない。

### 文の頭の desc

`desc 2 もう少し詳しく` のように、文の頭に `desc <番号か ID>` を置いても拾う（後ろに文が続いてよい）。測ると、番号付きの desc は文の頭に置かれることが多かった。

- 見るのは、貼り付けを除いた文の最初の空でない行の最初の語（頭の `[Image #1]` は除く）。その語が `desc`（大文字小文字は区別しない）で、空白をはさんですぐ後ろに番号か ID があるときだけ。番号・ID の後ろは、行の終わり・空白・ASCII 以外の字（`desc T7のところ`・`desc 2、もう少し`）なら区切り。ASCII の字や全角の英数字が続けば拾わない（`desc 2.5`・`desc 2:`・`desc T7x`）。
- 番号・ID の無い頭の `desc`（`desc を広げる件ですが`・`description …`・`desc is …`）、`desc2`（空白なし）、2 語目より後ろの `desc`（`これ desc 2 について`）は拾わない。
- 上の「混同を防ぐ決まり」の除外は頭の形にもかける: 貼り付けの中、スラッシュコマンドと `!`、打った文でないもの（ほかのセッションからの文など）は見ない。最初の行がコードブロックの区切り（```` ``` ````）、`$ `・`% `・`>` で始まる行、`--` を含む行なら見ない。
- 文の最後の略号と並べてよい: `desc 2 について opt` は `desc 2` と `opt` の両方（頭のものを先に、合わせて 4 つまで。超えたら文の最後の並びは最後に書いた方を残す）。`desc 2、3x について` は `desc 2` を拾う（`、` の後ろは文とみなす。`desc 2、もう少し` と同じ）。文が `desc 2` だけなら、頭と最後で同じものなので 1 回に数える（断りの文は「最後の」）。
- 設定で足した番号を取る略号（`with_number`）も、文の最後では ID を受け、`{n}` に書いたとおりの ID が入る。番号だけを想定した文なら、ID でも意味が通るように書き直す。
- 頭の形を使えるのは `desc` だけ（`LEAD_NAMES`）。設定で足した番号を取る略号（`pick` など）は文の最後でだけ拾う。頭の語は普通の文の始まりと重なりやすく（`pick 3 apples`）、名前を決めるのは設定を書く人なので、頭の形で打たれていると測った `desc` に限った。`desc` を `suffixes` で番号を取らない略号に置き換えた・消したときは、頭の形も使えない。

### 拾ってしまうもの

- **句点の無い英文の終わり**: `what comes next`・`let me know what to do next` の `next`、`I'd like your opt`（まれ）など、句読点を付けずに終えた英語の文の最後の語が略号と同じなら拾う。画面の 1 行で気づけ、モデルには「明らかに文の一部なら無視してよい」と渡すので、多くは害が無い。英語で書く人に向けて、`language: "en"` の既定からは `next` を外してある（使うなら `suffixes` で足す）。
- `sub` も、英文の終わり（`…the main or the sub`）や `$` の無いコマンドの行（`cd sub`）で拾う。
- `rec` も、`$` の無いコマンドの行（`git rec`・`cd rec`）や、録画の意味の英文の終わり（`start the screen rec`）で拾う。英文の終わりの語になることはまれなので、`language: "en"` の既定にも入れてある。
- 日本語の文の最後に英単語を置いた形（`…はnext`）も同じく拾う。
- **`desc` + 数字で始まる英文**: `desc 3 items …` のように、文の頭が `desc` と番号の形なら拾う（まれ）。
- `nq` も、`$` の無いコマンドの行（`which nq`。`nq` は Unix のジョブキューのコマンド名でもある）や英文の終わりで拾う。文の最後なら、前からの判断待ちが消えて断りの 1 行が付くだけで、画面の 1 行で気づける。
- **`$` の無いコマンドの行**: `make pre`・`pip install pre`・`ls -la pre`（`--` が無いもの）のように、コマンドを打っただけの行の最後の語も拾う。無理に見分けず、画面の 1 行と断りの文に任せる。

足す文の例（`どれにする？ opt wdt`）:

```
[claude-prompt-suffix] ユーザーの文の最後の「opt wdt」を略号とみなした。明らかに文の一部なら無視してよい。
- opt: 案を 2〜4 つ出し、番号を振って、それぞれに推奨度と信頼度を付け、おすすめを 1 つ選ぶ。選ばれるまでは実装しない。
- wdt: 意見だけを聞いている。作業の指示ではない。…
```

## 一覧の番号（desc で指すため）

`desc 2` で指せるのは、直前の返答の一覧に番号が振ってあるときだけ（ID の `desc T7`・`desc 12-3` は、タスクリストや返答に ID が出ていれば指せる）。`opt`・`aq` の文には「番号を振る」を入れてある（`next` は 1 件ずつ聞き、選択肢には A・B・C を振る）。
それ以外の返答にも番号を振らせるには、次のどちらか。

- **CLAUDE.md に 1 行書く（勧める）**: 「案・判断・指摘の一覧には番号を振る。答え方の説明（「1 と返してください」など）は書かない」。毎ターン読まれるが、キャッシュに乗るので増える分はほぼ無い。
- **設定 `number_lists: true`**: 略号の無い文にも毎回この 1 行を足す（1 ターンに 60 トークンほど増える）。既定は `false`。

## スクリーンショット（ss）

`ss` の文の `{screenshot}` を、置き場の直下の「スクリーンショットらしい名前」の画像のうち一番新しいもののパスと時刻（`最新: /home/me/Pictures/Screenshots/Screenshot_1.png（11-24 10:31、3 分前）。`）に置き換える。

- 一番新しいものが `screenshot_max_age_min`（既定 120 分）より古ければ「新しいスクリーンショットは無い（120 分以内のもの。最新は <パス>、<時刻>、<何日前>）。ユーザーに確認する」。前の画像を今のものと取り違えないため。`null` で古さを問わない。
- 見つからなければ「見つからなかった（探した場所: …）。ユーザーに置き場を確認する」。
- 名前（`screenshot_names`、大文字小文字は区別しない glob。名前も型も NFC にそろえて比べる）の既定: `Screenshot*`・`Screen Shot*`（古い macOS）・`スクリーンショット*`・`Bildschirmfoto*`・`Capture d’écran*`・`Captura de pantalla*`・`Schermafbeelding*`・`屏幕截图*`・`스크린샷*` など OS のスクリーンショットのツールの既定の名前と、Steam の `YYYYMMDDhhmmss_N.jpg`。拡張子は png・jpg・webp など画像だけ。ほかの名前で保存するなら `screenshot_names` に書く（`["*"]` で全部）。
- 1 つの置き場で見る、名前の合う画像は 2 万個まで（`SCAN_LIMIT`）。フォルダの中の並びは OS 任せなので、それを超えるフォルダでは一番新しいものを取りこぼしうる。

置き場（どれも glob を使える。`~`・`$HOME` も可）は、次の順で 1 つを使う。

1. `screenshot_by_cwd`: 作業フォルダ（hook の入力の `cwd`）→ 置き場。両方をリンクを解いた形（realpath）にしてから、フォルダの区切りで前方一致する一番長いもの。キーに glob は使えない（`{"~/game-mod": "~/.local/share/Steam/userdata/*/760/remote/<appid>/screenshots"}`）。
2. `screenshot_dir`: 文字列かそのリスト。
3. OS の普通の場所（全部を見て、一番新しいものを選ぶ）:

| OS | 見る場所 |
|---|---|
| Linux | `<ピクチャ>/Screenshots`（GNOME・KDE）、`<ピクチャ>/スクリーンショット`（日本語の GNOME）、KDE の Spectacle の保存先（`~/.config/spectaclerc` の `[ImageSave]` の `imageSaveLocation`、無ければ `<ピクチャ>/<translatedScreenshotsFolder>`）、`<ピクチャ>`、`~/Pictures/Screenshots`、`~/Pictures`、Steam（`~/.local/share/Steam/userdata/*/760/remote/*/screenshots`、`~/.steam/steam/…`、Flatpak の `~/.var/app/com.valvesoftware.Steam/.local/share/Steam/…`）。`<ピクチャ>` は `~/.config/user-dirs.dirs` の `XDG_PICTURES_DIR`（日本語の環境では `~/画像` など） |
| macOS | 「スクリーンショット」の保存先の設定（`defaults read com.apple.screencapture location`）、`~/Desktop`、`~/Pictures/Screenshots`、Steam（`~/Library/Application Support/Steam/userdata/*/760/remote/*/screenshots`） |

同じフォルダへのリンク（`~/.steam/steam` → `~/.local/share/Steam` など）は 1 回だけ見る。

## 設定

`~/.config/claude-kitty/config.json` の `prompt_suffix`（[config.md](config.md#prompt_suffixclaude-prompt-suffix-文の最後の略号)）。

```json
{"prompt_suffix": {
  "language": "ja",
  "suffixes": {
    "wdt": "意見だけ。作業はしない。",
    "tldr": "3 行で要約する。",
    "pick": {"text": "おすすめを 1 つだけ選ぶ。", "with_number": "直前の返答の {n} 番を選んだものとして進める。"},
    "pre": null
  },
  "screenshot_dir": "~/Pictures/Screenshots",
  "screenshot_by_cwd": {"~/game-mod": "~/.local/share/Steam/userdata/*/760/remote/*/screenshots"},
  "screenshot_max_age_min": 60
}}
```

- `suffixes` は既定に重ねる。文字列で足す・置き換える、`null` で既定のものを消す。番号を取る略号は `{"text": 番号なしの文, "with_number": 番号ありの文}`（`{n}` が番号に置き換わる）。`{screenshot}` はどの略号の文にも書ける。
- 名前は英字で始まる 20 字までの英数字（`_`・`-` も可）。大文字で書いても小文字で比べる。
- `next` は決めることを 1 件ずつ聞く（0.9.6 までは、決めることを一度に番号付きの一覧で並べていた）。一覧で聞く形も使うなら、別の名前で足す（例 `"list": "ユーザーが決めることだけを、1 行目にその数を書いて、番号を振って並べる。自分で決められるものは決めておく。"`）。`next` そのものを前の形に戻すなら、`"next"` をその文で置き換える。
- `language: "en"` で `next` を使うなら、英語の文で足す。既定の日本語の文と同じ意味の例:

  ```json
  {"prompt_suffix": {"language": "en", "suffixes": {"next": "Ask the user about one decision per reply; settle anything you can decide yourself. On the first line, write \"1 of N remaining\" and what is being decided, then ask about that one only (do not list the titles of the remaining items): label the options A, B, C and add your recommendation (so the user can answer in one word, such as \"A\" or \"your pick\"). After the answer, act on it and ask the next one the same way, even if the user does not type next again. When all are done, summarize what was decided. If the user turns to another topic, stop asking in order. If there is nothing to decide, say \"Nothing to decide\"."}}}
  ```
- `language`: 既定の略号と断りの文の言語（`ja` か `en`）。
- 正しくない項目は、その項目だけ既定に戻す。正しくない略号は使わない（既定にあるものも）。問題は `$XDG_RUNTIME_DIR/claude-prompt-suffix/errors.log` に残り（直前と同じ文は書かない。256 KB を超えたら `errors.log.1` に回す）、`claude-kitty doctor` の「設定: prompt_suffix」が NG になる。
- 環境変数 `CLAUDE_PROMPT_SUFFIX=off` で止める。

## 導入

`tools/install.sh --hooks=suffix`（ほかの hook と並べてよい: `--hooks=state,guard,suffix`）。手で入れるなら `~/.claude/settings.json` の `hooks.UserPromptSubmit` に足す（UserPromptSubmit は matcher を使わない）。

```json
{
  "hooks": {
    "UserPromptSubmit": [
      {"hooks": [{"type": "command", "command": "/path/to/claude-kitty/bin/claude-prompt-suffix", "timeout": 10}]}
    ]
  }
}
```

外すのは `tools/install.sh --uninstall --hooks=suffix`。CLAUDE.md に同じ略号の説明を書いているなら、hook を入れたあと消してよい（両方あっても食い違わなければ害は無い）。

## 単体テスト

`python3 tests/prompt_suffix_test.py`（`python3 tests/run.py` にも入っている）。
