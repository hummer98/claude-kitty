# 判断待ち（claude-state の pending）

ユーザーの判断を待っているセッションを、ターンをまたいで待受中（waiting）の色で見せる仕組み。既定は無効（`state.pending_judge.enabled`）。

## なぜ

`claude-state waiting`（手の印）は「付けたターンのもの」で、次のターン（サブエージェントの完了の通知、ほかのセッションからのメッセージ、ユーザーが質問で返しただけ、など）で外れる。判断待ちが残っているのに色が消え、何本ものセッションを見ているユーザーが、どこが自分の答えを待っているかを見失っていた。

セッション自身に「まだ答えをもらっていない問い」を管理させると、付け忘れ・外し忘れが起きる。そこで、ターンが終わるたびに、セッションの外から安いモデル（既定 Haiku）に「前の判断待ちの一覧＋そのターンの入力＋担当の返答」を読ませ、新しい一覧を返させて、claude-state の記録に持たせる。過去の会話の 39 事例・113 ターンの試験で 111 ターンが正解、1 回あたり約 3.5 秒・入力約 2,900 トークンだった（指示文は `lib/pending_prompt.txt`）。

## 動き

1. `claude-state hook Stop`（本体のターンの終わり）が、いつもの処理のあとに、そのターンの手がかり（会話記録の場所と Stop の時点の大きさ、`last_assistant_message`）を待ち行列 `$XDG_RUNTIME_DIR/claude-state/pending-judge/<session_id>/` に置き、切り離した子 `claude-state judge <session_id>` を起動する。hook は待たない。
   - 起動しないもの: 設定で無効・`CLAUDE_KITTY_STATE=off`・入れ子の claude・サブエージェントの Stop（`agent_id` のあるもの）・StopFailure・kitty の外。
2. `judge` はセッションごとのロックを取り、待ち行列を古い順に 1 つずつ処理する。前の一覧はロックを取ったあとに記録から読む（一覧は前の判定の出力をつないでいくので、ターンの順を崩さない）。溜まりすぎたら（8 件を超えたら）古いものから捨てる（判定器が長く落ちていたときに何十回も呼ばないため。捨てたターンで新しく出た問いは、下の「制限」のとおり入らないことがある）。
3. 判定器の出力を厳しく調べ（`{"pending": [文字列…]}` だけ。10 件まで、1 件 300 字まで。改行は 1 行にし、同じものは 1 つに）、`pending-set` で記録に入れる。空なら一覧を消す。
4. 失敗（終了コード・時間切れ・JSON でない・形が違う）は `pending-keep`（一覧はそのまま、決め直し待ちだけ外して色を戻す）にし、`errors.log` に 1 行残す。Claude Code の自動更新の数秒間は呼び出しが落ちることがある（落ちたターンの扱いは下の「制限」）。

そのターンの入力は会話記録から読む。頭の候補は `turnOrigin` か `origin.kind`（human・peer・task-notification）の付いた入力と、`<task-notification` で始まる入力（完了の通知の一部は `turnOrigin` が無いため）。要約（`isCompactSummary`）は頭にしない。ほかのセッションの知らせ・サブエージェントの報告・人が作業中に打ち足した入力は、ターンの途中（ツールを呼ぶ返答とその結果の間）にも入るので、本体の返答の `stop_reason`（`tool_use` ならターンが続く）・system の `turn_duration`（ターンの終わり）・中断の印（`[Request interrupted`）で、ターンの途中かを追い、途中に入ったものは頭にしない。途中に人が打ち足した入力は「ターンの途中に届いたユーザーの入力」として足し、途中に届いた知らせ・報告は足さない。同じターンの頭にまとめて届いた入力（返答の無いまま並んだ知らせ 2 通など）はつなぐ。ターンが長く、頭が末尾の 4 MB に無ければ、64 MB まで広げて探す。ほかのセッションからの知らせは `origin.body`、サブエージェントの報告は `handbackReportText`。返答は、その入力のあとの本体の文（サブエージェントの文と `<synthetic>` は除く）をつなぎ、会話記録にまだ無ければ `last_assistant_message` を足す。長い入力・返答は頭と尻を残して切り詰める（入力は 1,200＋800 字、返答は 2,500＋3,500 字）。

## 色

| 起きたこと | 一覧 | 色 |
|---|---|---|
| 判定が一覧を返した | 入れ替える | 一覧があれば待受中（reason `pending`） |
| 判定が空を返した | 消す | 待受中でなくなる |
| 人が打った（UserPromptSubmit。通知でも、背景の作業の完了の通知でも、ほかのセッションのメッセージでもないもの） | そのまま。決め直し待ち（`stale`）の印を付ける | そのターンの間は出さない（答えたかもしれないため）。Stop のあとの判定で決め直す |
| 通知・背景の作業の完了の通知・ほかのセッションのメッセージで始まったターン | そのまま | 残す（人はまだ答えていない） |
| Stop・ツールの hook・入力欄に戻った通知 | そのまま | — |
| 判定に失敗した | そのまま | 決め直し待ちを外して、色を戻す |
| 人が打ったターンが StopFailure で終わった、または Esc で止めたあとに `idle_prompt` の通知が来た（判定は起動しない） | そのまま | 決め直し待ちを外して、色を戻す |
| 判定の途中に `claude-state pending --clear` で下ろした | その判定の結果は捨てる | — |
| 判定したターンより後に人がまた打っていた（記録の `human_at`。一覧が無かったときに打った分も数える） | 入れ替える（失敗なら保つ） | 次の判定まで出さない |
| SessionStart の resume | 残す（SessionEnd で記録が消えたときも、残しておいた一覧を戻す） | 一覧があれば待受中 |
| SessionStart の startup・clear | 消す（別の会話） | — |
| SessionStart の compact | 何もしない（同じ作業の続き） | — |

待ちの理由の強さは `manual`・`ask`・`permission`・`notify`・`pending`・`relay` の順（`claude-state list` と状態の移りの記録の `reason` に出るのは、いちばん強いもの）。`claude-state waiting` の手の印とは別に持つので、両方が付いていても互いに外さない。

記録に足す欄は `pending`（`items`・`at`・`stale`・`stale_at`）と `human_at`（人が最後に打った時刻）。どちらも判定を有効にしたときだけ増える（無効なら記録の形は前と同じ）。

SessionEnd で記録が消えるときは、一覧を `pending-judge/.kept/<session_id>.json` に残し、同じ会話を resume したら戻す（7 日より古いものは捨てる）。置き場が `$XDG_RUNTIME_DIR` なので、OS を起動し直すと消える。

## コマンド

- `claude-state pending [SESSION_ID] [--json]`: 判断待ちの一覧を出す。SESSION_ID を省くと `$CLAUDE_CODE_SESSION_ID`、それも無ければいまのペインの記録。決め直し待ちのときはその旨を 1 行添える。`--json` は `{"session", "items", "stale", "at"}`。
- `claude-state pending --clear [SESSION_ID]`: 手で下ろす（判定が外し損ねたとき）。呼んだペインではなく、記録にあるペインの色を変える（統括のペインからほかのセッションの分を下ろせる）。
- `claude-state list`: 判断待ちで待受中のセッションは `(pending 2)` のように件数を出す。
- `claude-state judge SESSION_ID`: Stop の hook が起動する。手では呼ばない。

## 設定

`~/.config/claude-kitty/config.json` の `state.pending_judge`（[config.md](config.md#stateclaude-state-状態の色)）:

```json
{"state": {"pending_judge": {"enabled": true}}}
```

| 項目 | 既定 | 意味 |
|---|---|---|
| `enabled` | `false` | 判定するか。トークンを使うので既定では動かさない |
| `model` | `"haiku"` | `claude -p --model` に渡すモデル |
| `timeout_sec` | `60` | 1 回の判定の上限（1〜600 秒）。超えたら失敗として扱う |
| `command` | `null` | 判定器を差し替える（argv のリストか、シェルの語に分けられる文字列）。標準入力に判定の文、標準出力に `{"pending": [...]}`（または `claude -p --output-format json` と同じ `{"result": "<その JSON>"}`）。環境には `CLAUDE_STATE_PENDING_PROMPT`（指示文のファイル）と `CLAUDE_STATE_PENDING_MODEL` が入る |
| `prompt_file` | `null` | 指示文のファイル（`~` 可）。`null` は `lib/pending_prompt.txt` |

`command` を書かなければ、次のように呼ぶ（cwd は `pending-judge/.cwd` の空のフォルダ。環境は、ログインの置き場と使い方に要るもの（`HOME`・`PATH`・`LANG`・`CLAUDE_CONFIG_DIR`・`ANTHROPIC_*`・Bedrock / Vertex・`AWS_*`・プロキシ・証明書など。`lib/pending.py` の `PASS_ENV`）と `TERM=dumb`・`CLAUDE_KITTY_STATE=off` だけ。ペインの `KITTY_*` やセッションの `CLAUDE_CODE_SESSION_ID`・`CLAUDECODE` は渡さない。`CLAUDE_CONFIG_DIR` を渡すので、判定の使用量はそのセッションのアカウントに付く）:

```sh
claude -p --safe-mode --model haiku --system-prompt "<指示文>" \
  --tools "" --strict-mcp-config --no-session-persistence --output-format json   # 標準入力に判定の文
```

`--safe-mode` で、設定の hook は動かず CLAUDE.md も読まれない（判定の claude から判定がまた起動しない）。`--bare` は API 鍵が要るので使わない（ログインのまま使う）。

## 制限

- 判定はターンが終わってから数秒後に効く（Haiku で約 3.5 秒）。その間は前の色のまま。
- 判定の誤り（任意の申し出を判断待ちに入れる、など）は `claude-state pending --clear` で下ろす。次のターンの判定で戻ることがある。
- 入れ子の claude（ツールの中の `claude -p`）とサブエージェントのターンは判定しない。
- 判定に失敗したターン・待ち行列から捨てたターンで新しく出た問いは、後のターンの返答が言い直さない限り、一覧に入らない（判定器が読むのは、前の一覧とそのターンの入力・返答だけ）。
- 人が答えたあとにそのターンの判定が失敗すると、答え済みの問いが一覧に残り、色が戻る（答えたかは判定でしか分からないので、保つ側に倒している）。`claude-state pending --clear` で下ろす。
- Esc で止めたターンは判定しない。`idle_prompt` の通知が来なければ（Esc のあとは来ないことがある。README の「既知の制限」）、決め直し待ちのまま色は出ず、次のターンの判定で戻る。Esc で止めたターンで人が打った答えは判定器に渡らないので、答え済みの問いが一覧に残ることがある（`claude-state pending --clear` で下ろす）。
- 定期の作業（cron・`/loop`）で始まったターンは本文が平文なので人が打ったものと見分けられず、そのターンの間は色を出さない（Stop のあとの判定で戻る）。
- 有効から無効に戻すと、次の Stop で残っていた一覧を下ろす。
- 多くのセッションが同じころにターンを終えると、`claude -p` がセッションの数だけ並んで動く（1 本ごとに node のプロセス）。
- 既定の指示文は、作者のチームの試験で通った文そのもの（ほかのセッションの名前の例や、文の最後の略号 rec などを含む）。チームの言い回しが違えば `prompt_file` で差し替える。
