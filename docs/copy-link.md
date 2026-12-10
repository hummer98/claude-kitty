# claude-copy-link（copy: のリンクをクリックでクリップボードへ）

Claude Code の返答に `[見える文字](copy://中身)` と書かれたリンクを、kitty で **ctrl+shift+クリック** すると、中身がクリップボードに入る。コマンドや ID を、返答から選択せずに 1 回で写すため。

Claude Code（fullscreen の表示）は、Markdown のリンクを独自のスキームのまま OSC 8 のリンクとして端末に出す。kitty は ctrl+shift+クリックでリンクを受け取り、`~/.config/kitty/open-actions.conf` の一致した entry の action を動かす。このリポジトリの `kitty/open-actions.conf` は、`copy` のスキームだけを `claude-copy-link` に渡す。ほかのスキーム（`https:` など）は今までどおり開く。

## リンクの書き方

```markdown
[git status -sb](copy://git%20status%20-sb)
[日本語](copy://%E6%97%A5%E6%9C%AC%E8%AA%9E)
```

- 中身はパーセント符号化する（空白は `%20`、`%` そのものは `%25`、`(` `)` は `%28` `%29`。Markdown のリンクの括弧と空白を壊さないため）。日本語もそのまま書けるが、符号化した方が崩れない。`[` `]` は必ず `%5B` `%5D` にする（`copy://` の後ろに生のまま入ると、kitty が URL を読めず（Python の urlparse が IPv6 の書き方とみて失敗する）、copy の entry に当たらずに既定の開き方へ回る）。
- **1 行だけ。改行と制御文字は断る**（タブは通す。複数行はコードブロックと `/copy`。細部は下の「決まり」）。
- **見える文字と中身は同じにする**（見えている文字と違うものがクリップボードに入ると、貼ってから気づけない）。長くて同じにできないときは、見える文字に何が入るかを書く。
- `copy://中身` と `copy:中身` のどちらでもよい（先頭の `//` は 1 回だけ除く）。
- 上限は URL 全体で 1788 バイト（日本語を符号化すると 1 字 9 バイトなので約 198 字、ASCII なら約 1780 字）。kitty が OSC 8 のリンクを 2046 バイト（id を含む）で黙って切るため、切られていないと言える長さだけを受け取る。超えたものは入れない。

## 使い方

- **ctrl+shift+クリック**（Linux と macOS で同じ。kitty の既定の `mouse_map ctrl+shift+left release grabbed,ungrabbed mouse_handle_click link`）。
- ctrl だけ・修飾なしのクリックは効かない。Claude Code の fullscreen はマウスを受け取っている（grabbed）ので、それらのクリックは Claude Code に渡る。kitty の既定で grabbed のときもリンクを開くのは ctrl+shift+クリックと、shift+クリック（選択が無いとき。ダブルクリックと見分けるため `click_interval` の分だけ遅れる）。
- 入らなかったときは `$XDG_RUNTIME_DIR/claude-copy-link/errors.log`（macOS で `XDG_RUNTIME_DIR` が無ければ `/tmp/claude-kitty-<uid>/claude-copy-link/errors.log`）に理由が 1 行残る。中身は残さない。

## 決まり

| 場合 | 結果（終了コード） |
|---|---|
| 入れた | 0 |
| 引数が無い・2 つ以上、スキームが copy でない、中身が空、UTF-8 として戻せない符号（`%FF`、途中で切れた `%E6%97`）、改行・制御文字を含む（下）、長すぎる | 2（クリップボードは変えない） |
| コピーのコマンドが無い | 3 |
| コピーのコマンドが失敗した・5 秒で終わらない | 4 |

- コピーのコマンド: macOS は `pbcopy`（UTF-8 のロケールが無ければ `LANG=en_US.UTF-8` で呼ぶ。Dock から起動した kitty の子では日本語が化けるため）。ほかは `WAYLAND_DISPLAY` があれば `wl-copy`、`DISPLAY` があれば `xclip -selection clipboard`、無ければ `xsel --clipboard --input`。Wayland でも `wl-copy` が無ければ XWayland の `xclip`・`xsel` を使う。探すのは PATH だけ。
- **中身は 1 行だけ。改行と制御文字は断る**: 改行（`\n`・`\r`）・C0 の制御文字（U+0000〜001F。タブ `\t` だけは通す）・DEL（U+007F）・C1 の制御文字（U+0080〜009F）・双方向の制御文字（U+202A〜202E、U+2066〜2069）・行と段落の区切り（U+2028、U+2029）。貼った先の端末で、改行は即実行に、ESC の列は bracketed paste を抜ける手口になり、双方向の制御文字は見える並びを偽れるため。複数行のものはコードブロックと `/copy` で写す。errors.log には種類の名前（「改行」「C1 の制御文字」など）だけを残す。
- 中身は stdin で渡し、コマンドの引数に入れない。シェルも通さない。引用符・`$`・バッククォート・先頭が `-` の文字列も、そのままの文字として入る。
- `%` の後ろが 16 進の 2 桁でないもの（`100%`・`%zz`）は符号ではないので、そのままの文字として入る。`+` は空白にしない。
- UTF-8 として戻せない符号は、U+FFFD に置き換えて違う文字を入れるより入れない方がよいので、断る。
- kitty の background から呼ばれるので、画面には何も出ない。stderr にも 1 行出す（手で呼んだときに見える）。

## 入れ方

`tools/install.sh --kitty` が `~/.config/kitty/open-actions.conf` に `kitty/open-actions.conf` へのリンクを張る（`--uninstall` で外す。`claude-copy-link` そのものは `--links` が `~/.local/bin` にリンクする）。kitty は open-actions.conf を 1 つしか読まないので、**自分の open-actions.conf がすでにあれば、上書きせずに知らせるだけ**。そのときは、`kitty/open-actions.conf` の 2 行を自分のファイルに写す（ほかの entry とは空行で分ける）:

```conf
protocol copy
action launch --type=background claude-copy-link ${URL}
```

手で入れるなら:

```sh
ln -s ~/claude-kitty/bin/claude-copy-link ~/.local/bin/claude-copy-link      # tools/install.sh --links と同じ
ln -s ~/claude-kitty/kitty/open-actions.conf ~/.config/kitty/open-actions.conf  # 自分のものが無ければ
```

- open-actions.conf は、kitty がリンクを開くたびに読み直す（ファイルの更新時刻を見る）ので、kitty の起動し直しも `load-config` も要らない。
- `claude-copy-link` は、kitty が PATH・`~/.local/bin`・ログインシェルの PATH の順に探す（kitty.conf の `map … launch --type=background claude-view …` と同じ）。見つからない置き場に入れたなら、action の行に絶対パスで書く。
- kitty は action の行を先に引数に分けてから `${URL}` を置き換えるので、URL は空白などを含んでも 1 つの引数のまま届き、シェルを通らない。

## 確認のしかた

1. kitty の中のシェルで、本物のクリップボードを使ってよいときだけ:
   ```sh
   printf '\e]8;;copy://hello%%20world\e\\click me\e]8;;\e\\\n'
   ```
   出た `click me` を ctrl+shift+クリックし、貼り付けて `hello world` になること。
2. 入らなければ `errors.log`（上）を見る。何も残っていなければ、kitty が open-actions.conf を読んでいない（`~/.config/kitty/open-actions.conf` があるか、`KITTY_CONFIG_DIRECTORY` を変えていないか）か、`claude-copy-link` が見つかっていない。
