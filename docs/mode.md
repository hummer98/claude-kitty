# claude-mode（ユーザーの活動のモード）

ユーザーが起きて作業している間（`active`）と寝ている間（`sleep`）で、統括などのセッションの動き方を変えるための仕組み。
統括が合図の言葉を読んで手で切り替えると、会話の要約（compact）や起動し直しのあとにモードを取り違え、ほかの担当もいまのモードを読めない。
`bin/claude-mode` はモードを 1 つのファイルに持ち、決めた役割のペインでの合図の発言で切り替え、そのモードの指示のファイルを会話に渡す。

- claude-kitty が持つのは仕組みだけ。**モードごとに何をするか（指示の本文）は持たない。** 本文はプロジェクトの側のファイルに書き、場所を設定 `mode.files` で渡す（claude-mode は読むだけ）。
- 判定はコマンド型の hook の中だけで行う（Python 3 の標準ライブラリ。AI は使わない）。何が起きても exit 0 で、入力は止めない。
- 入れるかは任意。`tools/install.sh --hooks=mode` と明示したときだけ hook が入る（`--all` には入らない）。設定 `mode` の節が無ければ、モードについては hook を入れても何もしない（別の端末で同じリポジトリを使っても害が無い）。
- 同じ SessionStart の hook は、開発の流れのスキル（dev-workflow）を入れた端末で、要約・起動し直しのあとに読み直しの知らせを出す（下の「開発の流れの知らせ」。設定 `mode` の節は要らない）。

## 使い方

```sh
claude-mode                  # いまのモードを 1 語で（active / sleep）。だれでも読める
claude-mode get --json       # since（UNIX 時刻）・at（JST などの時刻）・合図の原文・via（UserPromptSubmit / set）・session_id など
claude-mode set sleep --reason "手で切り替え"   # 手で切り替える（状態・色・ログの行は合図と同じ。指示の文を stdout に出す）
```

- 記録が無い・読めない・設定が無い（`mode` の節が無い・`enabled: false`・`role` が空）ときは `active`。
- `set` は設定が無ければ断る（終了コード 1）。

## 合図

`mode.role` のペインで、ユーザーが打った発言が次をすべて満たすと合図とみる（UserPromptSubmit hook）。

1. 1 行（前後の空白・改行を除いたあと、改行を含まない）。
2. 前後の空白（全角の空白も）を除いた頭が、合図の言葉（`mode.signals`）で始まる。英字は大文字・小文字・全角を区別しない（NFKC と casefold で比べる）。
3. 合図の言葉のあとに残るのが、「語尾（`mode.tails`。初期値 `ございます`・`なさい`・`します`・`です`・`ー`）を 0 個か 1 個」＋「句読点・記号・空白・絵文字だけ（`。` `！` `.` `〜` `ー` `♪` `…` `、` など。問いの `?` `？` と、語をつなぐ `-` `_` は含めない）」のときだけ。かな・漢字・英数字が残れば合図でない（頭が一致するだけの短い普通の文で切り替えないため）。
4. 全体が `mode.max_chars` 字（既定 20）以下。

| 発言 | 合図か |
|---|---|
| `おはよう`・`おはようございます`・`おはようございます！`・`作業開始`・`作業開始します`・`おやすみ`・`おやすみなさい。`・`おやすみー`・`sleep`・`Sleep.`・`ＳＬＥＥＰ！` | 合図 |
| `sleep.md を読んで`・`sleep の件どうなった？`・`Sleep mode の仕様は？`・`おやすみの間の手順は？`・`おやすみ前に一点だけ`・`おやすみは延期で`・`おやすみ、じゃなくて続けて`・`sleep-mode`・`sleep_x`・`作業開始時刻は？`・`おやすみ？`・`sleep?`・`おはよう、昨日の件は`・長い文・`おはよう`＋改行＋続き | 合図でない |

- **ほかのペインの発言・サブエージェント（入力に `agent_id`）・役割の目印の無いペインでは何もしない。** ペインの役割は claude-relay・claude-waits と同じ見分け方: claude-state の記録の `role`、まだ無ければ `kitten @ ls` のペインの user var `role`（入れ子の claude なら無し）。
- **人が打っていない入力では切り替えない。** UserPromptSubmit の hook の入力には「だれが打ったか」の項目が無いので、文の印で見分ける: `<cross-session-message`・`<agent-message`・`<teammate-message`・`<task-notification`・`<relay-message`・`<system-reminder`・`[SYSTEM NOTIFICATION`・`[relay-wake ids=`・`[claude-kitty disk]`（claude-presence と claude-prompt-suffix の印と同じ）。これらは包みの分だけで 20 字を超えるので、長さの決まりでも外れる。
- 合図でない発言では、役割も調べずにすぐ帰る（毎ターン走るので）。

## 切り替わったとき

1. 状態を書く: `$XDG_STATE_HOME/claude-kitty/mode.json`（既定 `~/.local/state/claude-kitty/mode.json`。再起動で消えない。一時ファイルに書いてから rename）。
2. 背景色を変える（下の「色」）。
3. そのモードの指示のファイルの中身を、頭の文と一緒にその発言の文脈として渡す（`additionalContext`。claude-prompt-suffix と同じ出し方）。画面には 1 行「モード: sleep に切り替え（合図「おやすみ」）」（`systemMessage`）。

   ```
   [claude-mode] モードが sleep に切り替わりました（合図「おやすみ」、2026-11-30 05:10 JST）。次の指示に従ってください:

   （mode.files.sleep の中身）
   ```

   - すでに同じモードなら、状態とログの行は変えず「[claude-mode] すでに sleep です（2026-11-30 05:10 JST から）。」だけ（ファイルは渡さない。色は当て直す）。
   - 指示のファイルが無い・読めないときも切り替えは行い、「指示のファイルが読めない: <パス>」と渡す。9000 字を超えるファイルは頭だけ渡し、全文のパスを添える（読むのは頭の 36000 バイトまで）。普通のファイルでないもの（FIFO・フォルダなど）は開かず「読めない」とする。
4. `mode.log` があれば、その末尾に `MODE: sleep 2026-11-30 05:10 JST 「おやすみなさい。」` を 1 行足す（「」の中は発言の原文。`set` は `--reason` か `claude-mode set`）。時刻は手元の時間帯（`TZ`）で、略称を付ける。

## 要約・起動し直しのあと（SessionStart）

`mode.role` のペインでは、source が `startup`・`resume`・`clear`・`compact`・`fork` のどれでも、いまのモードとその指示のファイルの中身を文脈として渡し、色を当て直す（ほかのペインでは、モードについては何もしない。開発の流れの知らせは下の節）。

```
[claude-mode] いまのモードは sleep です（2026-11-30 05:10 JST から、合図「おやすみ」）。次の指示に従ってください:
…
```

## 開発の流れの知らせ（dev-workflow）

開発の流れの手引き（[`contrib/skills/dev-workflow/SKILL.md`](../contrib/skills/dev-workflow/SKILL.md)、[PRACTICES.md](../PRACTICES.md) の 4.）は、仕事を受けたときにスキルとして読まれる。会話の要約のあとは読んだことが会話から消え、起動し直しのあとは途中の仕事の経路やゴールの場所を取りこぼしやすい。そこで `claude-mode hook SessionStart` が、そのときだけ、手引きの場所を 1 回会話に渡す（止めず、知らせるだけ）。

```
[dev-workflow] コードを変える仕事の途中なら、開発の流れの手引き（dev-workflow のスキル: ~/.claude/skills/dev-workflow/SKILL.md）を読み直す。確認するもの: いまの仕事の経路／ゴールの場所（通常のとき）／タスクリストに載せた「あとでやる仕事」が残っているか。
```

- 出すのは SessionStart の source が `compact`・`resume`・`fork` のときだけ（`fork` は `--resume … --fork-session` で会話を分けて起動し直したとき。途中の仕事を持ったままなので `resume` と同じ扱い）。`startup`・`clear`（新しい会話の頭）では出さない。
- 出す先は全部のセッション（役割で絞らない。設定 `mode` の節も要らない）。開発をしないセッションにも出るので、文は短く「途中なら」で始めている。サブエージェント（入力に `agent_id`）では出さない。
- スキルを入れていない端末では何も出さない。見るのは `$CLAUDE_CONFIG_DIR/skills/dev-workflow/SKILL.md`（`CLAUDE_CONFIG_DIR` が無ければ `~/.claude/skills/…`）。symlink で入れたもの（SETUP.md の手順）は、たどった先が普通のファイルなら入っているとみる。切れた symlink は入っていないとみる。止めるには、そのスキルを外す（専用の設定は無い）。
- `mode.role` のペインでモードの文と両方が出るときは、1 つの `additionalContext` にモードの文・知らせの順で空行をはさんでまとめる（hook の stdout の JSON は 1 つ）。片方の組み立てで例外が起きても、もう片方は出し、例外は `errors.log`（下の「記録」）に残す。設定 `mode` の節が無い端末でも、知らせの側の失敗だけは `errors.log` に残る（hook の出力は何も無く、終了コードは 0）。
- hook を入れるのは `--hooks=mode`（下の「hook の登録」）。モードを使わない端末でも、知らせだけのために入れてよい（設定 `mode` の節が無ければ、モードについては何もしない）。

## 色

sleep のあいだ、`mode.role` のペインの背景を `mode.colors.sleep`（既定 `#2a2438`、暗い紫）にする。active で claude-state の状態の色に戻る。

ペインの背景は claude-state（状態の色）も変えていて、その記録（`$XDG_RUNTIME_DIR/claude-state/<session>.json` の `background`・`idle_background`）が正になっている。`claude-state watch` と kitty の watcher は、`kitten @ load-config` などで色が消えると記録の色に塗り直す。取り合わないよう、次のようにしている。

- claude-mode は切り替えのとき、`mode.role` の生きている記録の `background`・`idle_background` を書き換えてから（セッションごとのロックの中で）`kitten @ set-colors --match id:<ペイン> background=…` する。記録が無ければ、hook を呼んだペイン（`KITTY_WINDOW_ID`）か、`set` では `$KITTY_LISTEN_ON` の kitty で、印 `role` が役割の名前とちょうど同じペインを塗る（`kitten @ ls` で探して id で当てる。名前の一部が同じほかの役割には付かない）。
- claude-state は記録を書くとき、色を `lib/mode.py` の `state_background()` で選ぶ。sleep のあいだ `mode.role` のペインは、working・done・idle とも sleep 色になる。**待受中（waiting）だけは待受中の色のまま**（人に見てほしい唯一の合図なので）。`claude-state repaint` も同じ色を使う。
- そのため、claude-state の状態が変わっても、設定の読み直しのあとも、sleep 色が戻る。SessionStart でも当て直す。
- mode を止めた（`enabled` を `false` にした・`role` を外した）あとは、`claude-state repaint` で色を状態の色に戻す（止めたあとは claude-mode が塗り直さないため）。
- kitty が無い・ペインが見つからない・kitten が失敗したときは黙って何もしない（kitten の呼び出しは 1.5 秒で打ち切る）。使う kitten @ は `set-colors` と、役割を調べるときの `ls` だけ。

## hook の登録

`tools/install.sh --hooks=mode`（`~/.claude/settings.json` に足す）。手で書くなら:

```json
{
  "hooks": {
    "UserPromptSubmit": [{"hooks": [{"type": "command", "command": "/path/to/claude-kitty/bin/claude-mode hook UserPromptSubmit", "timeout": 10}]}],
    "SessionStart": [{"hooks": [{"type": "command", "command": "/path/to/claude-kitty/bin/claude-mode hook SessionStart", "timeout": 10}]}]
  }
}
```

既にある UserPromptSubmit・SessionStart の組の `hooks` に並べてもよい。

## 設定

`config.json` の `mode` の節（[config.md](config.md#modeclaude-mode-ユーザーの活動のモード)）。例:

```json
{"mode": {"role": "main",
          "files": {"active": "~/project/modes/active.md", "sleep": "~/project/modes/sleep.md"},
          "log": "~/project/patrol_log.md"}}
```

合図の言葉は `"signals": {"sleep": ["おやすみ", "寝ます"]}` のように変えられる（書いたモードだけ置き換え）。

## 記録

- 状態: `$XDG_STATE_HOME/claude-kitty/mode.json`（0600）。`{"mode", "since", "at", "signal", "word", "via", "role", "session_id", "window", "reason", "from"}`。
- 設定の問題と例外: `$XDG_RUNTIME_DIR/claude-mode/errors.log`（直前と同じ文は書かない。256 KiB で回す）。
