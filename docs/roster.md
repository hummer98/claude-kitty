# claude-roster（名簿と復元）

kitty の中で動く複数の Claude Code セッションについて、名簿（役割・セッション ID・フォルダ・モデル・kitty の配置）を保ち、
kitty を起動し直したり落ちたりしても、1 つのコマンドで元の配置・フォルダ・モデル・会話に戻す。1 人だけ起動し直すことも、
kitty の中の claude が自分で kitty ごと起動し直すこと（`reboot`）もできる。

```sh
claude-roster save                 # いまの名簿を保存して表示する（ふつうはタイマーが 5 分ごとに --auto で行う）
claude-roster status               # 名簿といまの差（いない役割・ID が変わった役割・別のフォルダにいる役割）と、2 時間を超えて続く背景のシェル
claude-roster restore              # 名簿の役割のうち、いないものを開いて並べ直す（kitty が無ければ kitty ごと）
claude-roster restore dev-a        # その役割だけ開く
claude-roster restart dev-a --model sonnet   # 1 人を、同じペインで開き直す（idle か、何も実行せず人の返事を待っているときだけ）
claude-roster restart dev-a        # dev-a の claude が自分で打つと予約になり、いまのターンが終わってから開き直す
claude-roster restart --outdated   # Claude Code の更新のあと、古い版で動いている全員を、手の空いた人から 1 人ずつ開き直す
claude-roster sleep dev-a          # 1 人を寝かせる（claude を止めてペインを閉じ、名簿に残す。idle のときだけ）
claude-roster wake dev-a           # 寝かせた役割を開き直し、同じ会話を resume する
claude-roster fork dev-a dev-b     # dev-a の会話を分けて、新しい役割 dev-b のペインで開く（dev-a はそのまま）
claude-roster new dev-c --cwd ~/work/dev-c --model sonnet   # 新しい会話の役割 dev-c を standby に開く（すぐ restart・sleep・wake が効く）
claude-roster new dev-d --cwd ~/work/blog --config-dir ~/work/blog/.config   # 設定の置き場（CLAUDE_CONFIG_DIR）を指定して開く
claude-roster rename dev-a dev-x   # 寝ている役割 dev-a を dev-x に付け替える（会話と ID はそのまま）
claude-roster forget dev-a         # 寝ている役割 dev-a を名簿から消す（会話の記録などは残す）
claude-roster reboot [--dry-run]   # kitty ごと起動し直して元に戻す（kitty の中の claude が自分で呼べる。全員が idle か、人の返事を待っているときだけ）
claude-roster show [--from FILE]   # 名簿の中身
```

共通: `--to SOCKET`（対象の kitty。省くと `view.left` の役割がいる kitty、無ければ名簿の役割がいちばん多い kitty。
`claude-kitty` のクラス（`kitty-claude`、`$CLAUDE_KITTY_CLASS`）の窓を、試験用の kitty より優先する）。

### 答えない kitty があるとき

動いている kitty には `kitten @ ls` を同時に聞き、10 秒答えないもの（負荷の高いとき・固まっているとき）は「いない」ではなく
「分からない」として扱う。

- 統括（`view.left`）のいる kitty が答えていれば、ほかの kitty が答えなくてもふつうに進む。
- 統括のいる kitty が見つからず、答えない kitty があるときは、何もせずに失敗で終わる（exit 1。`--dry-run` も）。別の kitty で名簿を
  上書きしたり、同じ役割をもう 1 つ開いたりしないため。`save --auto` だけは、その回をやめて前の名簿を残し、exit 0 で終わる。
- 統括のいる kitty が見つかっても、名簿を最後に保存した kitty が答えないときと、見つけたのが別のクラスの窓で、答えない側が
  `claude-kitty` のクラスで起動したものかもしれないとき（`--class` の引数で見る）は、同じく進めない（同じ役割名の試験用の kitty を、
  本物と取り違えないため）。
- 抜けるには: 答えるようになるのを待つ、要らない kitty（文に socket が出る。`kitty-` の後ろが pid）を終わらせる、対象が分かっていれば
  `--to` で指定する（`rename`・`forget` では効かない）。統括がその kitty にいれば、`save --to` で一度保存すると、次からは `--to` が要らない。
  統括がどの kitty にもいないときは、`save --to` で保存しても、`--to` なしでは進めない（統括が答えない kitty にいるかもしれないため）。
  固まった kitty を終わらせるか、答える kitty で統括を開いてから打つ。
- `rename`・`forget` は、進めたときも「答えない kitty の中は見ていない」と注意を出す。
- 変える途中で答えなくなったとき: ペインを開く `launch` に答えなければ、開いたかもしれないので、もう一度は送らずに失敗で終わる
  （打ち直すと、開いていた役割は開かない）。開いたあと・止めたあとの確認に答えないのは「確認できない」として扱い、
  確認できなければ `sleep` は名簿を変えない。

## standby に足したあとの等分

`new`・`fork`・`wake`・`restore` が動いている kitty の standby タブに役割を足したときは、足し終わったあとに standby を等分にする
（何人足しても最後に 1 回）。足すたびに前のペインが割れて、段が増えたり、後から足したペインほど細くなったりするため。
**足すことと等分では、入力先（打っているペイン）・前面のタブ・ほかのタブは、途中も動かない**（standby の中で打っていても）。
`wake`・`restore` で統括のタブの役割を足したときの、統括のタブへ出す並べ直し（`claude-view`）は今までどおりで、途中で入力先が
動き、最後は統括（左の枠）のペインに移る。

- 足す場所: 段の数が `view.max_rows`（書かなければ 2、`null` で上限なし）より少なければ下に段を足し、足りていれば人数の少ない段
  （同じなら上）の右端に足す（`kitten @ launch --next-to`）。1 段に 2 人以上いるときは、右端に足してから
  `layout_action move_to_screen_edge bottom` で下の段にする（standby で前にあるのが、足したペインのときだけ。人が standby にいれば右端のまま）。
- 等分: `kitten @ action --match id:<standby のペイン> layout_action equalize`。`claude-view equalize --window` は、作業用のタブへ移して組み直し、
  途中で入力先が動くので使わない。すでに `max_rows` を超えている段の切り直しや、段の人数のそろえ直しはしない（今までどおり、
  `ctrl+shift+l` = `claude-view equalize --balance` で）。
- しないとき（足すことは成功のまま、stderr に 1 行）: standby が最大化中（`stack`）・`splits` でない／統括（`view.left`・`view.leads`）が
  standby にいる／保護する窓（`view.guard`）が前面／ほかの `claude-view` が並べ替えの途中（5 秒待つ）／kitty が 0.47.2 より古い
  （`equalize` が無い）。等分の命令が失敗したときも同じ。
- 段の中の 1 人だけが上下に割れているような形は、等分にしてもそろわないので、そう知らせる（直すのは `ctrl+shift+l`）。
- 足した役割がだれも standby に残らないとき（`wake` で統括のタブへ出したときなど）は何もしない。kitty ごと開くとき（`restore`・`reboot`）は、
  セッションファイルが段を組むので対象外。`reboot` が、戻らなかった役割を開き直すときも、戻ったかの確認の前なので、等分も下の段への移動もしない。
- `restore --dry-run` が出す足す場所は、いまの並びで決めたもの。standby に 2 人以上足すときは、2 人目からの場所が実行のときに変わる（1 行で知らせる）。

## 名簿

`$CLAUDE_ROSTER_DIR`（既定 `$XDG_DATA_HOME/claude-kitty`、無ければ `~/.local/share/claude-kitty`）の `roster.json`（本人だけ読める）。
意味のある変化（役割・ID・フォルダ・モデル・配置）があったときだけ、前のものを `roster.json.1` … へ回す（既定で 5 世代）。
ステータスや pid だけの変化では回さない。

集めるもの:

- `kitten @ ls`: ペインの user var `role`・window id・タブ・分割の木。統括（`view.left`）のいるタブは、左の列を除いた右側を
  段（上から）× 横（左から）で記録する（`claude-view rows` の形。`lib/roster.py` の `tab_rows`）。ほかのタブは並び順。
  統括のタブが最大化中（`stack`）か `hot`（`tall`）の間は分割の木が読めないので、段組みは前に保存した値のまま残す（前の名簿が無ければ、
  タブの並びを 2 段に分けた仮の値）。解除のあとに統括の列に入っているペイン（最大化の間に足したもの）は、段の先頭にせず
  `claude-view equalize` と同じく人数の少ない段の右端に記録する。
  role の無いペイン、overlay（`claude-show` の画像など）、名前に空白・`,`・`/`・引用符を含む role、設定の `roster.ignore` は入れない。
- `~/.claude/sessions/<pid>.json`: ペインの前面のプロセスの pid と結び付けて、sessionId・cwd・name・kind・status を読む
  （`/clear` で ID が変わっても pid で追える）。JSON の無い claude（背景セッションの前面など）はコマンド行の `--resume` の ID で探す。
  claude-wait が待っているだけのペインは、claude-wait の引数の ID を記録する（state = waiting）。
- モデル（どれで決めたかを `model_source` に残す）:
  1. 設定の `roster.models`（役割 → モデル）: `config`
  2. 起動したときの `--model`: `argv`（開いた人が選んだもので、フォルダの既定より強い。claude 自身もこの順で効かせる）
  3. そのフォルダの `.claude/settings.local.json`、`.claude/settings.json` の `model`: `settings`
  4. 会話記録（`~/.claude/projects/*/<ID>.jsonl`）の最後の本体の assistant の `model`: `transcript`

前の名簿からの引き継ぎ:

- ペインはあるが claude がいない（/exit してシェルに戻った）役割は、前の ID・モデルを残す（`carried`）。
- ペインごと無くなった役割は、自動の保存（`--auto`）では `absent_since` を付けて 24 時間（`roster.keep_absent_hours`）残す。
  誤ってペインを閉じても `claude-roster restore <役割>` で戻せる。手で `save` したときは、いまの kitty が正として消す。
- 寝かせた役割（`sleeping`。[sleep](#sleep--wake)）は、自動の保存でも手の保存でも、`keep_absent_hours` を過ぎても消さない。
  段組みには入れず、寝かせる前のタブ（統括のタブにいたなら standby）に載せる。1 人だけのタブにいて、そのタブがペインと一緒に
  kitty から無くなっても、名簿にはその題のタブを作って載せる（wake でそのタブに開く）。その役割のペインが kitty に戻っていれば
  （手で開いたなど）、いまの kitty が正として印は外れる。その ID をほかの役割がいま開いていれば、寝ている記録は残さない
  （同じ ID を 2 人に持たせない。会話はそちらにある）。
- kitty が無いとき・役割のあるペインが 1 つも無いとき・（自動の保存で）統括のペインが無いときは保存しない
  （落ちた直後のタイマーで名簿を失わない。統括と段組みを名簿から落とさない）。
- 同じセッション ID を 2 人が持つ（claude-wait で別のペインへ移している途中など）ときは、claude が動いている役割を正とし、
  待っているだけの役割の ID は消して `dup_of` を付ける。読めない名簿は `roster.json.bad` へ退けて、保存を続ける。
- タブの題に claude-state の「● 」が付いていても外して記録する。

### 役割 → その統括（`leads`）

名簿のトップレベルの欄 `leads` は、役割ごとに「最後に統括のいるタブにいたときの、そのタブの統括」を持つ
（例 `{"dev-a": "main", "dev-c": "lead-b", "lead-b": "lead-b"}`。統括自身も載る）。
claude-waits の不在・受け取れない・期限切れの知らせと、許可の待ちの知らせ（`permission_watch`）の回し先に使う（[waits.md](waits.md#届け方)）。

- タブの統括の決め方は `claude-view` と同じ: `view.left` がいればそれ、いなければ `view.leads` のうちそのタブにいる最初のもの。
  `view.leads` が無い端末では、`view.left` のタブの役割だけが載る（回し先は今までどおり）。
- `standby` と並べ直しの途中の作業用のタブは「統括のいないタブ」として数えず、前の値を残す（統括を standby に下げても、
  standby の役全部がその下に入らないように）。ペインが無くなった役割・寝かせた役割・手の `save` で消えた役割の行も消さない
  （廃止した役割の知らせも、前の統括に届くように）。要らなくなった行は `roster.json` から手で消してよい（次の保存も消したまま）。
- ペインを別のタブへ移したときは、次の保存（最長 5 分）で書き換わる。それまでは前の統括へ回る。
- 同じ役割の名前が 2 つのタブにあるときは、先に読んだタブの統括が載る（役割の名前は端末の中で重ねない前提）。
- 形のおかしい行（区切りを含む名前など）は読むときに落とすだけで、名簿全体は断らない。名簿の版（`version`）は変えないので、
  この欄を知らない古い claude-roster も同じ名簿を読める。

## プロジェクトごとの設定の置き場と包み

プロジェクトごとに `CLAUDE_CONFIG_DIR` で設定の置き場を分けている（direnv の `.envrc` など）と、セッションの記録と会話の記録はその置き場にある。

- `save` は、ペインの claude が起動したときの `CLAUDE_CONFIG_DIR` を読み、Claude Code の既定の置き場（`~/.claude`）でなければ名簿の役割に `config_dir` として残す（セッションの記録とモデルもその置き場から読む）。claude-wait が待っているだけのペインは claude-wait の環境から読む。/exit してシェルに戻ったペインや、置き場が読めなかったときは、前の名簿の `config_dir` を引き継ぐ。
- `restore` は、`config_dir` のある役割を `env CLAUDE_CONFIG_DIR=<置き場> claude-wait …` で開く（同じ置き場で resume しないと会話が見つからない）。
- 開くときに claude の代わりに使う、引数なしの実行ファイル（権限のモードや環境の守りを決めた包み）は、設定の `roster.claude`（フォルダ → コマンド）で決める。当たれば `CLAUDE_WAIT_CLAUDE=<コマンド>` を付ける（[config.md](config.md#roster)）。
- 見る置き場は、kitty のペインにいる claude の置き場と名簿に記録した置き場だけ。マシンの全部の claude からは集めない（関係の無い置き場まで読むと、macOS では保護されたフォルダで止まる）。

## 自動の保存

systemd のユーザータイマー（5 分ごと）。Claude Code の `settings.json`（hook）は変えない。

```sh
cp contrib/systemd/claude-roster-save.* ~/.config/systemd/user/
systemctl --user daemon-reload && systemctl --user enable --now claude-roster-save.timer
```

`restore` の間はロックを持つので、途中の半端な名簿を書かない（そのときの自動の保存は 1 回休む）。
統括のいる kitty が答えないときも、理由を標準エラーに 1 行出して 1 回休む（exit 0。[答えない kitty があるとき](#答えない-kitty-があるとき)）。

あわせて、役割のセッションの起動（`claude-state` の SessionStart の hook。source が `startup`・`resume`・`fork`）でも、
同じ `claude-roster save --auto` を背景で 1 回呼ぶ（名簿の `leads` に、5 分を待たずに載せるため）。待たず、出力は捨てる。
書く決まり（ロック・統括のペインが無ければ書かない・中身が同じなら世代を回さない）はタイマーと同じで、何人も同時に
起こしたときは、ロックを取れなかった分が 1 回休む。kitty の外・役割の無いペイン・サブエージェント・`/clear`・compact では呼ばない。名簿（`roster.json` か `.1`）がまだ無い端末（自動の保存を入れていない端末）でも呼ばない（hook のせいで名簿を作らない）。
プロジェクトごとの `CLAUDE_CONFIG_DIR` と `CLAUDE_VIEW_*` は渡さない（タイマーと同じ名簿を作るため）。

## restore

- 保護する窓（`view.guard`。全画面のアプリなど）が前面にあるときは何もしない（新しい kitty の窓がその上に出ないように。`--force` で実行）。
- **二重に開かない**: 名簿の ID が、どこかで動いている claude（`~/.claude/sessions` の生きているプロセス、または `/proc` のコマンド行の
  `claude --resume <ID>`）か、待っている claude-wait にあれば、その役割は開かない（理由を出す）。claude-wait のロックは試しに取らない
  （ちょうど起動した claude-wait を追い返してしまうため）。開いたペインも claude-wait を通すので、相手が終わるまで待つ。
- **kitty が無いとき**: 保護するプロセスが動いているだけでも起動しない（新しい窓は最大化して出るので。`--force` で実行）。名簿からセッションファイル（`$XDG_RUNTIME_DIR/claude-roster/restore-<時刻>.session`）を作り、
  `claude-kitty <ファイル>` で起動する。各ペインは `--var role=<役割> --cwd <フォルダ>` で、
  `bash -lic 'claude-wait <役割> <ID> --model <モデル>'` を開く（ID が無い役割はシェルだけ）。統括のタブは段組みどおりに割り、
  最後に `claude-view rows "<段組み>"` で元の並びと等分割にそろえる。設定の `view.pinned`（常時表示）の役割は、名簿で別のタブにいても
  統括のタブの 1 段目の先頭に開く。統括のいないタブ（standby など）は縦に積む（下の段の数の上限まで）。`--dry-run` はファイルを表示するだけ。
- **段の数の上限（設定の `view.max_rows`。書かなければ 2）**: 統括のタブの段組みは、開く役割（と pinned）で組んだ段の数がこれを
  超えたときだけ、読む順のまま max_rows 段に切り直す（上が多め、差は 1 まで。`2` なら名簿の 3 段 a/b/c → a,b/c）。上限以下の段組みは
  名簿のまま（6/4 を 5/5 にはしない）。kitty ごと開くとき・一部だけ足すとき・`wake`・`reboot` のどれも同じ。統括のいないタブ
  （standby・`view.leads` の統括のいるタブも）は、kitty ごと開くとき縦 1 列でなく max_rows 段までに組む（`2` なら 5 人 → 3/2、2 人 → 上下）。
  寝かせた役割を `wake` で戻して段の数が上限を超えると、統括のタブ全体が切り直されるので、ほかの役割の段も動く。保存する段組みは
  いまの配置のまま（保存のときには切り直さない）。`"max_rows": null` と明示で書いたときは上限なしで、名簿の段組みのまま、統括のいないタブも縦 1 列（0.9.20 までの既定の動き）。
- **kitty が動いていて一部だけ欠けているとき**: `kitten @ launch --keep-focus` で欠けた役割だけ足し（統括のタブの役割は standby タブへ、
  ほかは名簿のタブへ。`view.pinned` の役割は、並べ直しが走るとき（統括とそのタブがあるとき）だけ standby タブへ）、統括のタブの役割を足したときだけ `claude-view rows` で並べ直す。足したのが pinned だけなら、保存した段組みには戻さず `claude-view equalize`（いまの並びのまま、pinned を 1 段目の先頭に置く）。新しいペインの環境は kitty のもの
  （呼んだ claude の `CLAUDE_*` は入らない）。統括のタブが最大化中（kitty の `stack`）なら、`claude-view` は並べ直さず、
  standby に開いた役を統括のタブへ移すだけ（最大化して見えているペインはそのまま。解除してから `claude-view equalize --balance`）。
- ペインはあるが claude がいない（シェルに戻った）役割は開かない（ペインを作らないので）。そのペインで `claude-wait <役割> <ID>` を打つ。
- kitty が落ちた直後は、claude の後片付けが終わらず「いま動いている」と見えることがある。数秒後にもう一度 `restore` する。
- 保存の前からペインが無かった役割（`absent_since`）は、`--include-absent` か役割を名指ししたときだけ開く。
- 寝かせた役割（`sleeping`）は、`--include-sleeping` か役割を名指ししたときだけ開く（`--include-absent` では開かない）。
  名指しで開いたときは、寝ている印は次の保存で外れる（印をすぐ外し、段組みの元の位置へ戻すのは `wake`）。
- 名前が役割と違うセッションには `--rename` を付ける（resume では `-n` が効かないので、claude-wait が `/rename <役割>` の案内を出す）。

## restart

1 人を同じペインで開き直す。send-text と send-key は使わず、SIGTERM と claude-wait の「続きの指示」で行う。

1. 設定の `view.guard` のプロセス（全画面のアプリなど）が動いていても通す（1 人の claude を同じペインで開き直すだけで、窓を開かず、
   並べ替えもしないため。sleep・reboot は断る）。自分を指定したときは、その場で止めずに予約になる（下の「自分を開き直す」）。
2. そのペインの claude が idle であること: `~/.claude/sessions` の `status` が `idle`、かつ `claude-state get` が空・idle・done、
   または下の「開き直してよい待受中」（exit 3）。
   背景のシェル（終わらない待ちのループなど）が残っていると `status` は `shell` のままになる。そのときは断りの文に
   「claude-roster status で見る」を添える（`status` は 2 時間を超えて続く背景のシェルを pid・経過時間・コマンドの先頭で出す。
   [waitfor.md](waitfor.md#長く続く背景のシェルを見る)）。
3. その claude が、続きの指示に対応した claude-wait（`$XDG_RUNTIME_DIR/claude-wait/<ID>.waiter` の pid と、claude の親の pid が一致）から
   開かれていること。そうでなければ止めない（止めてもシェルに戻るだけなので）。
4. `$XDG_RUNTIME_DIR/claude-wait/<ID>.next` に cwd・モデル・claude-wait の pid・時刻を書き、止める直前にもう一度、同じプロセス・同じ会話・同じ claude-wait のままで
   idle（2 と同じ規則）かを確認してから SIGTERM を送る。`.next` を書く前から開き直しの確認までは、役割ごとの「止める」ロック（sleep と共通）と
   reboot のロックを持つ（restart どうしは共有）。同じ役割を restart・sleep が止めている途中か、reboot（予約して待っている間も）・rename・forget が進行中なら exit 3。
   逆に、restart が止めて開き直している間に打った reboot・rename・forget は断られる（文は「reboot の最中」など）。モデルは `--model` > 名簿、フォルダは `--cwd` > 名簿。
5. claude-wait は claude が終わったあと、自分宛て（pid が一致）で 5 分以内の `.next` があれば消して読み、シェルに戻らずに、
   その cwd とモデルで、指示の中の ID（いまの会話。/clear のあとは claude-wait の引数の ID と違う）を resume し直す
   （前のプロセスが確実に終わるのを待ってから）。`.waiter` と `.next` の名前は claude-wait の引数の ID。

開き直してよい待受中（restart・fork の SRC・reboot で同じ。`lib/roster.py` の `wait_refusal`）: claude-state が waiting でも、
何も実行しておらず人の返事を待っているだけなら、同じ会話を resume するので通す。claude-state の記録で、本体が動いておらず
（`main` が偽）、動いているサブエージェントも無く（待ちが 1 つでもあると、背景のサブエージェントが動いていても waiting になる）、
待ちが次のものだけのとき:

| 待ち | 開き直すか | 理由 |
|---|---|---|
| 手で付けた「問いを残した」（`claude-state waiting`、tag なし） | 通す | 問いは会話の中にあり、resume で戻る。待受中の印は resume で外れる（下） |
| 判断待ちの一覧（pending） | 通す | resume の SessionStart で一覧が戻り、待受中の色とタブの「●」も戻る（SessionEnd で記録が消えても残しておいた一覧を戻す） |
| 名前つきの待ち（`claude-state waiting --tag`。`claude-browser login wait` の `login` など） | 断る | 背景で動くツールが付け外しする印。開き直すと、ツールの待ちと食い違いうる |
| 許可の確認・AskUserQuestion・入力の求め（elicitation） | 断る | その場の画面の上の問い。開き直すと消える（その間はたいてい本体も動いている扱いで、そちらでも断る） |
| 別の端末から届いて渡していない知らせ（claude-relay） | 断る | 開き直すと印が外れる |
| 記録が読めない・前の版の記録（本体が動いていないか分からない） | 断る | |

`~/.claude/sessions` の `status` が `idle` でなければ、待受中でも断る（許可の確認が出ている最中などを通さないため）。
resume の SessionStart は待ち（waits）を空にし、判断待ちの一覧だけを戻すので、判断待ちが無い（か決め直し待ちの）ときは、
手で付けた待受中の印（色・「●」）は開き直すと外れる。restart はその前に「注意: … 開き直すと外れる」を出し、reboot は計画に役割を出す。
`sleep` はペインを閉じてユーザーへの問いが画面から消えるので、待受中はいままでどおり断る（`--force` で省く）。
6. 止まらなければ（既定 30 秒）、続きの指示を消す（あとで人が /exit したときに勝手に開き直さない）。

フォルダとモデルの既定: `--cwd` > 名簿（名簿の ID がいまの ID と同じときだけ）> いまのフォルダ。`--model` > 名簿（同じ条件）>
いまの claude の `--model` > claude-wait の既定（いまのモデルのまま）。名簿のモデルは `roster.models` が先なので、`--model` で替えても、
次の保存の記録は `roster.models` の値になる。

背景セッション（kind=bg）は、`--allow-bg` を付けたときだけ止める。前面ではなく JSON の pid（daemon の中の、そのセッションの host）に
SIGTERM を送る（この形は実物では確認していない）。同じ pid を他のセッションも持っていれば（daemon 本体かもしれない）止めない。
host が止まっても前面が残っていれば、少し待って前面も止める（claude-wait が続きを開く）。

背景に移った会話（入力欄が空のときの `←` や `/bg`）: 前面の claude は古い ID のまま `kind=interactive`・`status=idle` で残り
（`parkedJobId` を持つ）、会話の続きは daemon の中の host（`kind=bg`、同じ `jobId`、新しい ID）が持つ。組の引き方は
`lib/parked.py`（生きている記録どうしで、組が 1 つに決まるときだけ）。組が見つかれば restart は:

- idle は背景の記録の `status` と、前面の記録の `status`・前面（古い ID）の `claude-state get` の両方で見る（前面の記録は背景が
  busy でも idle のまま。背景の会話には claude-state の記録が無いので、そちらは空で通る）。止める直前にも、host が同じ pid のまま、
  前面が同じプロセス・同じ会話・claude-wait の子で idle のままかを確認する。
- 続きの指示（`.next`）の ID は新しい ID。claude-wait は `/clear` のあとと同じ道で、その ID を（host が終わったのを待ってから）前面に開き直す。
- host は `claude stop <jobId>` で止める（`$CLAUDE_ROSTER_CLAUDE` で差し替えられる。無ければ設定の `roster.claude` のそのフォルダの
  コマンド、無ければ `claude`。`CLAUDE_CONFIG_DIR` は前面の claude と同じにし、開き直すフォルダで動かす）。止まったのを起動時刻で確認してから、前面
  （止める前と同じプロセスで claude-wait の子のとき）に SIGTERM を送る。host が止まっても、前面は agent view の画面で残るため。
  `claude stop` が失敗した（rc≠0・`--timeout` で終わらない）・host が消えない（`claude stop` が返ってから `--timeout` 秒）ときは、前面には合図を送らず、続きの指示を消して exit 1。
- 開き直したことは、新しい ID の生きている記録のうち、止めた pid でなく、`kind` が `bg` でないもので判定する（前面に開いたものだけ）。
  開き直した会話の名前が役割と違えば（実物で 1 例、`<役割>-f9` のような名前になった）、`/rename <役割>` を促す。
- 実物で確認した（2026-12、linux）: `claude stop <長い sessionId>` は「No session matching」で rc=1、`claude stop <jobId>` は
  `stopped` で rc=0、host は数秒で消え、supervisor は起動し直さなかった。そのあと前面に SIGTERM を送ると、claude-wait が新しい ID を
  `kind=interactive` で開いた。それでも `--allow-bg` は要る（背景の会話も止めることを明示する）。無ければ exit 3。
- `--dry-run` は止めるもの（host の pid と `claude stop` の jobId、前面の pid）と開き直す ID を出す。`--allow-bg` が無ければ、要ると
  添えて exit 0（計画を見せるのが `--dry-run` の役目で、`--allow-bg` が要るのは実行のときだけ。ふつうの kind=bg の `--dry-run` は、
  止める pid を決められないので前のまま exit 3）。
- 名簿の ID は、次の保存で新しい ID になる（保存は前面の claude の記録の ID を読むため）。

組が見つからない（host が死んでいる・`parkedJobId` だけがある）ときは、ふつうのペインとして前面を止め、前面の ID を開き直す。

止めたあと開き直したのを確認できない・前面を止められないときも、続きの指示を消して exit 1（あとで人が前面を終えたときに、
勝手に別の ID が開かないように）。止め始めたあとに Ctrl-C で restart をやめたときも消すので、claude の終わりが遅いと、開き直らずに
シェルに戻ることがある（表示された `claude --resume <ID>` か、`claude-wait <役割> <ID>` で開く）。

### 自分を開き直す（予約）

`claude-roster restart <自分の役割> [--model M] [--cwd DIR] [--wait 秒] [--dry-run]`

claude が自分の役割を指定すると（見つけ方は [reboot](#reboot) の「呼んだ claude」と同じ）、いまはターンの途中なので、その場では止めない。
**切り離した作業プロセス**（reboot と同じ切り離し）を起こして「予約した」ですぐ戻り（exit 0）、作業プロセスがターンの終わりを待って、
上と同じ手順で開き直す。版を上げた Claude Code や、書き換えた設定・モデルで、自分を同じ会話のまま開き直すときに使う。

**入力欄の打ちかけの文は、開き直すと消える。**

- 予約の前に見るもの（だめなら予約せず exit 3）: 上の 3（claude-wait）、ペインとセッションの記録、開き直すフォルダ、切り離す手段。背景に
  移った会話と背景セッション（kind=bg）は予約できない（別の claude か端末から `--allow-bg` で開き直す）。idle かどうかは見ない。
- 待つ: 2 と同じ規則で idle が 3 秒続くまで。背景のコマンド・サブエージェントの実行中、許可の確認や質問の画面が出ている間は待つ。
  上限は 1800 秒（`--wait 秒` で変える。ほかの役割を指定したときは効かず、注意を出す）。過ぎたら、止めずにやめる。
  判断待ちの判定（[pending.md](pending.md)）が残っていれば、その結果も待つ（最大 60 秒。過ぎたら進む）。
- 待つ間か止める直前に、予約のときと違うものになっていたら、止めずにやめる: claude のプロセス（pid と起動時刻）・会話の ID（`/clear`）・
  背景に移った・claude-wait・ペイン（window id と、その前面の claude）・役割の名前。ペインと名前は idle になったときと止める直前に見る。
  セッションの記録が一瞬空になった・`kitten @ ls` が失敗したのは「変わった」とみなさず、次の回に見直す。
- 止めるときに reboot・rename・forget が進行中なら、5 秒待ってからやめる（`reboot --dry-run` なども同じロックを一瞬取るため）。
- 予約は 1 人に 1 つ（2 つ目は exit 3）。予約中でも、その場の restart・sleep はほかから打てる（予約のほうが気づいてやめる）。
- 取り消す: 予約の出力にある `touch …/restart-<時刻>-<pid>.cancel`。
- 知らせ: うまくいったときはログだけ（開き直した会話に余計なターンを起こさない）。止める前にやめたら本人へ、止め始めたあとの失敗は
  本人に届かないので統括（`view.left`）へ、`claude-relay send local/<役割>` で 1 通。送れない（`relay.receivers` に無いなど）か、
  統括自身の予約で止め始めたあとに失敗したときは、音なしのデスクトップの通知。
- `--dry-run` は、予約になることと対象を出すだけ（ファイルも残さない）。
- 記録: `$XDG_RUNTIME_DIR/claude-roster/restart-<時刻>-<pid>` の `.json`（計画。フォルダ・モデル・`--timeout` は予約のときの値を使う）・
  `.log`・`.state.json`・`.result.json`。

### 版の古い全員を開き直す（--outdated）

`claude-roster restart --outdated [--dry-run | --night | --status | --cancel] [--timeout 秒]`

Claude Code を更新しても、動いているセッションは古い版のまま残る。`--outdated` は、動いている版（セッションの記録の `version`）が、
開き直したら動く版と違う全員を、**手の空いた人から 1 人ずつ**、同じペイン・同じ会話で開き直す。すぐ戻り（exit 0）、続きは
切り離した作業プロセスが行う。

- `--dry-run`: 対象と順番、飛ばす人と理由を出すだけ（ファイルも残さない）。古い人がいなければ「全員が X」。
- `--status`: いま（か最後）の組の様子。`--cancel`: やめる（止めている途中の 1 人は、最後まで開き直す）。
- 組は同時に 1 つ（2 つ目は exit 3）。`--model`・`--cwd`・`--wait`・`--allow-bg` とは一緒に使えない（exit 2）。

だれを・どの版に:

- 入っている版は、人ごとに、その claude-wait が開くのと同じコマンド（`roster.claude`）・PATH・フォルダで `--version` を呼んで読む。
  1 人も読めなければ、だれも開き直さず exit 1。
- 飛ばす人（理由を出す）: claude-wait から開いていない・フォルダが無い・背景で動いている会話・版が分からない・同じ名前のペインが 2 つある。
- 順番は手の空いた順で、統括（`view.left`）は最後。ただし始めて 60 分たっても忙しい人が残っていれば、統括を先に開き直し、残りの人は
  上限（12 時間）まで待つ。

待つ条件: [自分を開き直す](#自分を開き直す予約)のと同じ（作業中・背景のコマンド・サブエージェント・許可や質問の画面の間は待つ）に、次を足す。
どれも止める直前にもう一度見て、最後にセッションの記録だけを読み直す（画面を読む間に送信された人を止めないため。1 人の `restart` と予約も同じ）。

- **入力欄に打ちかけの文がある人は待つ。** 画面（`kitten @ get-text --ansi`）の入力欄の行だけを見る。薄い字の提案は打ちかけに数えない。
  複数行の打ちかけ・`!` の入力・選択の画面など、空の入力欄と決められないときも止めない。文の中身は、ログにも知らせにも書かない。
- 設定 `roster.outdated.hold_cmd` のコマンドが名前を出した役割は待つ（1 行に 1 つ。ほかのプログラムの続きを待っている人など、idle に見えても
  止めたくない人がいるとき）。コマンドが失敗した・10 秒で終わらないときは、だれも止めずに待つ。

1 人ずつの確認と、やめるとき:

- 開き直したあと、入っている版で開き、10 秒生き続けて、入力を受けられる（かターンが動いている）ことを見てから、次の人へ進む。
  その間に手動の `restart`・`reboot` で開き直されたら、新しい方で確認し直す。`sleep` で寝かせたら済みに数える。`/exit` で閉じたときは、
  起動してすぐ落ちたのと見分けられないので失敗になる。
- 止めたのに戻らない・確認の画面で 60 秒止まっている・違う版で開いた人が 1 人でも出たら、**残りの人は止めずに終わる**。
- 待つ間に会話・プロセス・ペインなどが変わった人は飛ばす（ほかの操作で新しい版に開き直っていれば、済みに数える）。
  ほかの操作（reboot・rename など）と一瞬ぶつかっただけなら、また待つ。
- 1 人の restart と本人の予約は、組が動いている間も通る（そちらが先）。
- 止める相手は、始めたときに決めた claude（pid と起動時刻・会話の ID・ペイン）だけ。送るのは SIGTERM だけ。待って順番を決める進行役は合図を
  送らず、1 人ごとに起こす専用の作業プロセスが、自分の計画に書いてある 1 人だけを止める。進行役が落ちたら、だれも新しく止まらない。

知らせ: 組が終わったら（失敗でも）、統括へ `claude-relay` で 1 通だけ。統括自身が戻らなかったとき・送れないときは、音なしのデスクトップの通知。

限界:

- Remote Control でつないでいるセッションは、開き直すと外の接続が切れることがありうる（確認していない）。
- Claude Code の Artifact のコメントを自動で見張っているセッションは、開き直すと見張りが止まる。戻すには、その Artifact をもう一度公開する。
- 打ちかけの文で待つのは `--outdated` だけ。1 人の `restart` は今までどおり、打ちかけの文が消える。
- 組の途中で Claude Code がまた更新されても続ける。先に済んだ人は、次に `--outdated` を打ったときに新しい版になる。
- セッションが付けた待ち（`claude-state waiting`）は開き直すと外れるので、付け直す（1 人の `restart` では外れたまま）。戻るのは色と「●」だけ。
  開き直したあとに人が打った・ターンが始まったときは付けない。付け直さなかった人の名前は、結果の 1 行に出す。
  途中で `nq` を打って下ろした待ちも付け直さない（下ろしたのは人なので、名前は出さない）。

記録: `$XDG_RUNTIME_DIR/claude-roster/restart-batch-<時刻>-<pid>` の `.json`・`.log`・`.state.json`・`.result.json`。1 人ごとの分は
`restart-<時刻>-<進行役の pid>-<番号>`（`.stopping` は止め始めた印）。

#### 夜に自動で開き直す（--night）

`--night` を [claude-waits](waits.md) の繰り返しの待ちに登録しておくと、夜の間に自動で始まり、結果が 1 通届く。
[claude-mode](mode.md) を使っていることが前提。

```sh
claude-waits add restart-outdated --role main --repeat --expires never --every 10m \
  --when-cmd "claude-roster restart --outdated --night" \
  --why "Claude Code の更新のあと、古い版のセッションを夜の間に開き直す" --then "朝の報告に 1 行で入れる。返信も操作も要らない"
```

- 夜 = `claude-mode` が sleep で、かつ `claude-active --minutes 20` が「起きていない」（どちらかが読めないときは夜とみなさない）。
- 始めるのは、1 回の sleep に 1 つまで。開き直せる古い版の人が 1 人もいなければ始めない。前に失敗した版では始めない（手動の
  `--outdated` で、失敗なしでその版にできれば忘れる）。
- モードが sleep でなくなったら、残りの人は止めずに終わる。夜の間に人が話したら、20 分たつまで止めるのを休む。
- 終了コードは、終わった夜の組があれば、次の組が始まるまでずっと 0（標準出力に結果の 1 行）、ほかは 1。1 回だけ届けるのは
  `--repeat`（0 以外 → 0 の変わり目だけ知らせる）に任せている。
- 夜の組は `claude-relay` では知らせない。ただし、使える状態に戻ったと言えない失敗（シェルに戻った・確認や選択の画面で
  止まった・時間内に止まらず、あとで終わるとシェルに戻る）は、その場でも知らせる。違う版で開いただけなら、結果の 1 行だけ。
- 夜の組の結果と失敗した版は `$XDG_STATE_HOME/claude-kitty/restart-outdated.json`（PC を起動し直しても残る。途中で起動し直した組は
  「途中で終わった」と届く）。

## sleep / wake

役目を終えた担当のセッションを止めてペインを閉じ（実行レーンを減らす）、あとで会話ごと戻す。

`claude-roster sleep <役割>`:

1. 統括（`view.left`）と常時表示（`view.pinned`）の役割は寝かせない（exit 3。`--force` でも断る）。タブごとの統括（`view.leads` に書いた役割）も
   同じく断る（exit 3。そのタブの知らせの回し先と並べ方の基準が無くなるので）。こちらは `--force` で寝かせる。いまどのタブの統括かは見ず、
   `view.leads` に書いてあれば断る（`view.left` と同じ役割は `view.left` として扱う）。`--dry-run` も同じ判定で断る。
   保護するプロセス（`view.guard`）が動いていれば止めない（exit 2。restart と違う）。
2. そのペインの claude が idle であること（restart と同じ: `~/.claude/sessions` の `status` が `idle`、`claude-state get` が空・idle・done。
   exit 3）。`--force` で idle の確認を省く（1 のタブごとの統括を断るのも省く）。claude がいない（シェルや待っているだけの）ペインは断る。
3. その claude を開いた claude-wait が続きの指示に対応していれば、`<ID>.next` に「終わる」の指示（`"action": "exit"`。
   `session_id` は null）を書く。claude-wait は claude が終わったあと、シェルに戻らずに終わる（ペインが閉じる）。
   前の版の claude-wait はこの指示を ID の形で断ってシェルに戻るだけで、同じ会話を開き直すことは無い。
   ここから終わりまで、restart と同じ「止める」ロックを持つ（同じ役割を restart が止めている途中なら exit 3）。
4. 止める直前にもう一度 idle と保護するプロセスを確認し、claude に SIGTERM を送る（send-text の /exit は使わない。
   打ち込む先を取り違えないように）。背景セッション（kind=bg）は `--allow-bg` を付けたときだけ。host を止めたあとに前面が残っていれば、
   止める前に覚えた起動時刻と同じプロセスのとき（claude-wait がいればその子のときも）だけ前面も止める。
5. `--timeout`（既定 30 秒）で止まらなければ、続きの指示を消し、ペインは閉じず名簿も変えない（exit 1）。
6. 閉じる前に、そのセッションの claude がどこにもいないこと（`~/.claude/sessions`）と、ペインの前面にシェル（bash・zsh など）しか
   残っていないことを確かめる。シェルはオプションだけのもの（`bash -l`・`bash --login`）と、restore が開く形の親
   （`bash -lic 'claude-wait …'`。claude-wait の呼び出し 1 つだけで、`;`・`&&`・`|`・置換・改行で続きが無いもの）に限る。
   スクリプトを動かしているシェル（`bash run-claude.sh`）、claude-wait、別のコマンド（エディタなど）が残っていれば閉じない。
   前面のプロセスが読めない・空のときも閉じない（中が全部終わったペインは kitty が自分で閉じる）。`kitten @ ls` が失敗し続けて
   確かめられないときも閉じない（どれも exit 1。名簿も変えない）。ペインが自分で閉じていなければ `kitten @ close-window --match id:<window>` で閉じる。
   見るのは前面のプロセスだけなので、そのシェルの背景のジョブ（`npm run dev &` など）は閉じると止まる。素のシェルから claude を開いた役割は
   先に確かめる。閉じたのにペインが残ったときは、名簿を変えない（残ったペインで次の保存が印を外すので）。
7. 名簿のその役割に `sleeping: true`・`slept_at`（時刻）・`sleep_place`（寝かせる前のタブ、段組みの段・列・1 人だけの段だったか）を書く。
   セッション ID（/clear のあとならいまの ID）・cwd・model・name・slot は残す。段組みからは外す。統括のタブにいたなら
   `claude-view equalize` で並べ直す。

ペインがもう無い役割（`absent_since`）は、止めるものが無いので名簿に印を付けるだけ（その ID がどこかで動いていれば断る）。
統括のペインが kitty に無いときは寝かせない（自動の保存と同じく、統括と段組みを名簿から落とさないため。exit 3）。
`--dry-run` は止めずに、何をするかだけを出す。寝かせている間はロックを持つ（自動の保存は 1 回休む）。

`claude-roster wake <役割>`: 寝かせた役割を `restore <役割>` と同じ決まりで開く（claude-wait で同じ会話を resume。統括のタブの役割は
standby に足して `claude-view rows` で前に出す、kitty が無ければ kitty ごと）。そのとき段組みは `sleep_place` の位置に戻す
（段組みが変わっていれば、範囲に収めて入れる）。開けたら寝ている印を外す。その ID がどこかで動いていれば開かない（exit 1）。
`--dry-run` は開かず、印も外さない。

`claude-roster status` は「寝ている（2026-11-23 10:00 から）」、`show` も同じ印を出す。`claude-state` の色の見張りと
`claude-kitty doctor` は名簿の役割を見ないので、寝ている役割を「いない」とは言わない。

## reboot

`claude-roster reboot [--wait 秒] [--force] [--dry-run] [--allow-bg] [--to SOCKET]`

kitty そのものを終わらせて起動し直し、元の配置・会話に戻す。kitty の中の claude（AI）が自分で呼べるように作ってある。
呼んだ claude も kitty と一緒に終わるので、コマンドは計画を出して名簿を保存し、**切り離した作業プロセスを起こしてすぐ戻る**
（「予約した。このターンが終わったら始まる」）。続きは作業プロセスが、呼んだ claude のターンが終わってから行う。

### 断る条件（何もしない）

| 条件 | 終了コード |
|---|---|
| 設定の `view.guard` のプロセスが動いている（前面かどうかによらない。sleep と同じ。1 人だけ開き直す restart は断らない。`--force` でも断る） | 2 |
| ほかの reboot が進行中（`$XDG_RUNTIME_DIR/claude-roster/reboot.lock` を作業プロセスが最後まで持つ）か、restart が 1 人を止めて開き直している途中（同じロックを短い間持つ。文は同じ「進行中」） | 3 |
| 切り離して動かす手段が無い | 3 |
| 統括（`view.left`）のペインが kitty に無い（段組みを名簿に残せないので） | 3 |
| 背景セッション（kind=bg）の claude がいる（`--allow-bg` で、restart と同じく JSON の pid を止める） | 3 |
| 呼んだ claude 以外に idle でない claude がいる（判定は restart と同じ。claude-state の waiting（待受中）は、restart の「開き直してよい待受中」なら止めてよいに数える。理由を 1 人 1 行で出す）。`--wait 秒` はその秒数まで全員の idle を待つ。`--force` は進める | 3 |
| 対象の kitty が無い（kitty ごと開くのは `restore`）・kitty が複数あって決められない（`--to` で指定） | 1 |

呼んだ claude は、自分の祖先のプロセスのうち `~/.claude/sessions` にある pid（見つからなければ `$CLAUDE_PID`）。
kitty の外から呼んだときは呼んだ claude がいないので、作業プロセスはすぐ始まる。

### 流れ

1. 名簿をその場で保存し直す（配置を含む）。保存のしかたは自動の保存と同じで、ペインの無い役割（`absent_since`）と寝ている役割は
   引き継ぐ（消さない）。
2. 計画を出す: 終わらせる kitty（socket・pid）、止める claude（役割・ID・pid。呼んだ本人と統括の印）、戻す役割とタブ・段組み、
   寝たままの役割、戻さない役割（保存の前からペインが無い・別の場所で動いている）、名簿に載らない claude（role の無いペイン・
   `roster.ignore`。止めるが戻さないので `claude --resume <ID>` で手で戻す）、閉じるターミナル（下）、戻らないもの（下の表）。
   `--dry-run` はここで終わる（名簿も保存しない）。
   - 閉じるターミナル: 名簿に載らず、claude も動いていないペイン（作業用に出したシェル、まだ claude を開いていない `claude-wait` など）。
     `閉じるターミナル（戻さない）: 2 つ（window 24 sleep、window 31 bash）` のように 1 行で出す。無ければ出さない。
     出すのは window の番号と前面のプログラムの名前だけで、引数は出さない（秘密が混ざりうるため）。
     そのため、スクリプトはインタプリタの名前（`python3` など）で出る。知らせるだけで、断る条件にはしない。
3. 切り離した作業プロセスを起こす。Linux は `systemd-run --user --scope`（自分の scope に入る。kitty の scope に巻き込まれない）、
   使えなければ二重 fork（setsid）。macOS は二重 fork（kitty が終わると子は端末の SIGHUP で終わるが、setsid した孫は端末を持たない）。
   作業プロセスの環境は、**いまの kitty 本体が起動したときの環境**を土台にする（Linux は `/proc/<kitty の pid>/environ`、
   macOS は sysctl）。新しい kitty と全部のペインはこの環境を受け継ぐので、呼んだ claude の Bash の環境（`GIT_EDITOR=true`・
   `AI_AGENT`・`SHLVL`・`PWD` など）を土台にしない。kitty 本体の環境が読めないときは、呼んだ側の環境のうち決まった名前
   （`PATH`・`HOME`・`USER`・`LOGNAME`・`SHELL`・`LANG`・`LANGUAGE`・`TZ`・`TMPDIR`・`DISPLAY`・`WAYLAND_DISPLAY`・
   `DBUS_SESSION_BUS_ADDRESS`・`SSH_AUTH_SOCK`・`XAUTHORITY`・`KITTY_CONFIG_DIRECTORY`・`LC_*`・`XDG_*`）だけを渡し、
   そのことを出す。どちらにも呼んだ側から claude-kitty 自身の設定（`CLAUDE_KITTY_*`・`CLAUDE_VIEW_*`・`CLAUDE_ROSTER_*`・
   `CLAUDE_SESSIONS_DIR`・`CLAUDE_PROJECTS_DIR`・`XDG_RUNTIME_DIR`）を足す。呼んだペインだけに付いた変数（restore が付ける
   `CLAUDE_WAIT_CLAUDE`・`CLAUDE_CONFIG_DIR`）は足さない（`CLAUDE_WAIT_*` は kitty 本体に元からあるものだけ残す）。そのうえで `CLAUDE_*`
   （`CLAUDECODE`・`CLAUDE_CODE_*`・`CLAUDE_CONFIG_DIR` など）と `KITTY_*`（`KITTY_CONFIG_DIRECTORY` を除く）を消す
   （起動し直した kitty の中の claude が子セッション扱いになって会話記録を残さない・終わった kitty を指し続ける、を防ぐ）。
   作業プロセスが始まった印を確認してから戻る。印が来ないまま「起こせなかった」と戻るときは、取り消しの印
   （`reboot-*.cancel`）を置いてからロックを放すので、遅れて始まった作業プロセスは何もせずに終わる。
4. 作業プロセス:
   1. 呼んだ claude がターンを終えるのを待つ（`status` が idle で、claude-state が空・idle・done、または restart の「開き直してよい待受中」。最大 600 秒。
      `$CLAUDE_ROSTER_REBOOT_CALLER_WAIT`）。終えなければやめる（`--force` なら進む）。
   2. 保護するプロセスと、全員（呼んだ claude も）の idle をもう一度確認する（`--wait` の秒数まで待つ）。だめならやめる。
   3. 名簿のロックを持ち（自動の保存が途中の名簿を書かないように）、名簿をもう一度保存する。
   4. 各 claude を止める: claude-wait から開いたものは `<ID>.next` に「終わる」の指示（sleep と同じ）を書き、claude-wait が開き直さずに
      終わるようにする。止める直前にもう一度、全員の idle（restart と同じ規則）と保護するプロセスを確認し、だめならやめる（書いた指示は消す）。
      SIGTERM は全員に続けて送り（順番に意味は無い）、会話記録が書き終わるよう、全員が終わるのを待つ（30 秒）。
   5. kitty に SIGTERM を送る（確認のダイアログを出さずに終わる。kitty 0.51 で `confirm_os_window_close 1` でも出ないのを計測した）。
      送る前に pid の起動時刻が計画のときと同じかを見る。20 秒で終わらなければ SIGKILL。
   6. 残ったもの（SIGTERM でも端末の SIGHUP でも終わらなかった claude、ペインの claude-wait）は、同じプロセスのときだけ止める
      （残ると restore が「いま動いている」として開かない）。信号のあと、終わるのを最大 5 秒待つ。名簿のロックを放す。
   7. `restore` と同じ処理で起動する（kitty が無いので `claude-kitty <セッションファイル>`、段組みは `claude-view rows`）。kitty を
      終わらせたあとなので、保護する窓・プロセスがあっても起動する（`--force` と同じ。終わらせたまま放っておかない）。
      終わらせる前からあった kitty（試験用など）には足さず、新しく起動した kitty だけを見る（確認も同じ）。新しい kitty が答えない
      ときは、もう 1 つは起動しない（起動した kitty がまだ答えないだけかもしれないため）。
      「いま動いている」と見えて開かなかった役割は、5 秒おいてその役割だけ、起動した kitty にもう一度開く（落ちた直後の待ち）。
      restore が止まった（`die`・kitten の時間切れなどの例外）ときも、同じく最大 3 回まで試し直す。ただし kitty の起動は 1 回だけ:
      起動したあとで止まった（起動した kitty が 20 秒で見つからないなど）ときは、もう 1 つ起動せず、現れるのを最大 60 秒待って
      （`$CLAUDE_ROSTER_REBOOT_NEW_KITTY_WAIT`）そこへ足す（kitty が 2 つになり、同じ会話を 2 か所で開くのを防ぐ）。
   8. 戻ったかを確認する（最大 30 秒）: 名簿の役割のペインがあり、会話の ID（claude-wait の引数か、動いている claude の ID）が
      名簿と同じか。統括のタブの段組みが名簿どおりか（`view.max_rows` が null でなければ、restore が最後に統括のタブを並べた役割
      （試し直しで足したときはその回の、何も足さなかった回は前の回の）で切り直した段組みから、現れた役割だけを残したものと比べる。
      1 人が現れなかっただけでは「段組みが違う」と出さない）。
   9. 結果をログに書き、呼んだ役割と統括に `claude-relay send local/<役割>` で 1 通知らせる（戻った人数、戻らなかった役割と理由、
      配置、ログの場所）。
5. 途中で失敗したとき（例外も、中の `die` による終了も）: ログに書き、デスクトップに通知を 1 つだけ出す（音なし。Linux は `notify-send` に `suppress-sound`、
   macOS は `osascript` の `display notification`。無ければ黙る）。通知の文には、手で戻す手順（端末で `claude-roster restore`）と
   ログの場所を入れる。SIGTERM を 1 人にでも送ったあとなら、kitty を終わらせて restore まで進める（半分止まった kitty を
   残さない）。ただし kitty を終わらせるのが 2 回とも失敗して古い kitty が生きているときは、新しい kitty を起動せず、失敗として
   知らせる（古い kitty と並べない）。名簿のロックはどの道でも restore の前に放す。設定が読めない・作業プロセスの準備で
   止まったときも、止める前の失敗として知らせる。止める前にやめたとき（呼んだ claude の
   ターンが終わらない・idle でない・保護するプロセス）は kitty に何もせず、relay とデスクトップで知らせる。戻らなかった役割があるときも
   デスクトップに通知を出す。

記録: `$XDG_RUNTIME_DIR/claude-roster/reboot-<時刻>-<pid>.json`（計画）・`.log`（作業プロセスの出力）・`.state.json`（段階）・
`.result.json`（結果）。macOS で `XDG_RUNTIME_DIR` が無ければ `/tmp/claude-kitty-<uid>/claude-roster/`。

### 戻るもの・戻らないもの

| 戻る | 戻らない |
|---|---|
| 名簿の役割のペイン（タブ・統括のタブの段組み・等分割・`view.pinned`）、フォルダ、モデル、会話（同じ ID を resume）、`config_dir`、寝ている役割は寝たまま。会話に付いているもの（タスクリスト・会話の中で登録した cron・claude-state の判断待ちの一覧と、それによる待受中の印）は resume で戻る（cron は Linux で 1 回確認: 一覧に残り、次の時刻に発火した） | ペインの背景のシェルとそのジョブ（claude の背景のタスクを含む）、スクロールバック、`claude-browser`・`claude-show` の重ね表示、claude-state の手で付けた待受中（waiting）の印（判断待ちの一覧が無い役割を計画に出す。会話と判断待ちの一覧は戻る）、claude と claude-wait 以外でペインの前面にいたプロセス、名簿に載らない claude（止めるだけ）、名簿に載らないターミナル（閉じるだけ）、保存の前からペインが無かった役割 |

### 失敗したときに手で戻す

端末（kitty の外。Konsole・ターミナル.app など）で:

```sh
claude-roster restore            # 名簿から kitty ごと開く（落ちた直後で「いま動いている」と出たら、数秒後にもう一度）
claude-roster status             # 名簿といまの差
```

kitty は動いていて一部だけ欠けているときも同じ `claude-roster restore`（欠けた役割だけ足す）。作業プロセスのログは
`$XDG_RUNTIME_DIR/claude-roster/reboot-*.log`。

## fork

`claude-roster fork SRC NEW [--cwd DIR] [--model M] [--prompt TEXT | --prompt-file FILE] [--dry-run] [--force]`

役割 SRC の会話の経緯を持ったまま、持ち場を分けた新しい役割や番号つきの 2 人目（NEW）を起こす。Claude Code の
`claude --resume <SRC の ID> --fork-session` を NEW のフォルダで開くので、NEW は新しいセッション ID で始まり、会話記録は NEW の
フォルダの側に作られる（写す手順は要らない）。**SRC には何もしない**（止めない・ペインも名簿の項目も変えない）。

1. 断る（exit 3）: NEW の名前が英数字とハイフン以外（先頭は英数字。フォルダの名前と `-n` になるので、名簿の名前の決まりより狭い）・
   SRC と同じ・すでに使われている（kitty のペインか名簿にいる。寝ている・ペインの無い役割も）。SRC が名簿にも kitty にもいない。
   SRC の claude が動いていれば idle のときだけ（restart と同じ判定: `~/.claude/sessions` の `status` が `idle`、`claude-state get` が
   空・idle・done、または restart の「開き直してよい待受中」。SRC は止めないので、問いの画面も消えない）。ターンの途中で分けると、NEW がやりかけのターンを持って始まるため。SRC が動いていない（寝ている・ペインが無い・
   シェルに戻った）なら名簿の ID で分ける。その ID がどこかで開かれていれば断る。claude-wait が待っているだけのペインも断る。
   NEW のフォルダが、名簿か kitty にいるほかの役割（SRC を含む）のフォルダと同じときも断る（2 人が同じメモリと同じ会話記録の
   置き場に書くため。パスは realpath でそろえる）。フォルダが分からない・名前に制御文字があるときも exit 3。
2. 保護する窓（`view.guard`）が前面にあるときは開かない（restore・wake と同じ。`--force` で実行、exit 2）。sleep と違って
   止めるものが無いので、保護するプロセスが背面で動いているだけなら開く。
3. NEW のフォルダ（既定は SRC のフォルダの親/NEW、`--cwd` で指定）を作る。**すでにあるものは上書きせず、足りないものだけ作る**
   （フォルダと CLAUDE.md を先に用意しておいてよい）。`.claude/settings.json` が無ければ作る:
   - `model`: SRC のフォルダの settings の値（`settings.local.json`、無ければ `settings.json`。保存と同じ読み方）、無ければ名簿の SRC のモデル。
     **settings.json は元のフォルダの値、起動（`--model`）は `--model` か名簿**で、2 つは違うことがある
   - `autoMemoryDirectory`: SRC の値の最後から 2 番目の要素が SRC の名前ならそこを NEW に替えたもの
     （`~/.claude/projects/dev-a/memory` → `~/.claude/projects/dev-b/memory`）。そうでなければ（共有のメモリなど）
     `~/.claude/projects/<NEW>/memory`。そのフォルダも作る（中身は写さない）
   - `permissions.additionalDirectories`: SRC から写す。ほかの項目は写さない
   - CLAUDE.md は作らない
   - settings.json がすでにあれば、メモリのフォルダはその中身の `autoMemoryDirectory` で決める（無いものだけ作る）。欄が無い・
     読めないなら「作らない」と出し、SRC から計算した場所も作らない。その置き場が SRC のものと同じなら注意を出す（断らない）
4. `kitten @ launch --keep-focus` で standby タブ（無ければ作る）に NEW のペインを足す（`--var role=NEW --cwd <フォルダ>`）。名簿に NEW を足し
   （ID はまだ無し）、standby を等分にする（[上](#standby-に足したあとの等分)）。
   ペインでは `bash -lic 'claude --resume <SRC の ID> --fork-session -n NEW --model M [<最初の文>]; exec bash -l'` を開く。
   claude-wait は通さない（claude-wait は引数の ID が終わるまで待つが、SRC は動いたままでよいので）。claude が終わればシェルに戻る。
   モデルは `--model` > 名簿の SRC のモデル（名簿の ID がいまの ID と同じとき）> SRC の起動の `--model`。SRC の `config_dir` があれば
   `CLAUDE_CONFIG_DIR` を付ける。設定の `roster.claude` が NEW のフォルダに当たれば、`claude` の代わりにそのコマンド。
5. 開いたあと、最大 15 秒（0.5 秒おき）だけ NEW のペインの claude の sessions の JSON を待ち、SRC と違う ID が見えたら名簿に書く。
   見えなければ「見えなかった」と出して `session_id` は無しのまま続ける。
   名簿の NEW の項目は standby のタブに載せ、`forked_from: {"role", "session_id", "at"}` を付ける。新しい ID は起動のあとで
   分かるので、次の `save`（5 分ごとの自動の保存）がペインから拾う。`forked_from` は同じ会話のあいだ引き継ぐ（/clear で落ちる）。
   分けた側の claude のコマンド行には SRC の ID が `--resume` で残るが、`--fork-session` があれば SRC の ID を開いているとは数えない
   （SRC の wake・restore を断らず、NEW に SRC の ID を記録しない）。分けた直後の JSON がまだ SRC の ID を持っていても、
   そのペインの ID とは見なさない（`--fork-session` のコマンド行と、名簿の `forked_from.session_id` の両方で外す。
   重なりで SRC の ID が消えていれば戻す）。

最初の 1 通: `--prompt TEXT`（短い文）か `--prompt-file FILE`。片方だけ。claude の位置引数（対話のまま最初の文になる）で渡す。
文は shlex で 1 語にして埋め込むので、引用符・改行・`$`・バッククォートはそのまま届く。ファイルが無い・空（空白だけ）・NUL を含む・
`-` で始まる（claude がオプションと読む）・64 KiB（UTF-8 のバイト）を超える文は断る（exit 1）。

`--dry-run` は何も作らず開かず（名簿のロックも待たず、名簿の置き場も作らない）、項目ごとに「すでにある／作る／作らない」、作る settings.json の中身、打つ命令を出す。
最初の文は頭の 1 行（60 字まで）と長さ・行数だけ出し、命令の中では `<最初の文>` に置き換える。

NEW は claude-wait から開いていないので、そのままでは `restart` できない（断る）。一度 `sleep` して `wake` すれば claude-wait で開き直す。
経緯の要らない新しい役割で、最初から `restart` したいなら `new` を使う。
`-n NEW` が分岐で効かなければ（resume では効かない）、NEW のペインで `/rename NEW` と打つ（claude-roster は打たない）。

## new

`claude-roster new ROLE --cwd DIR [--config-dir CDIR] [--model M] [--prompt TEXT | --prompt-file FILE] [--json] [--dry-run] [--force]`

新しい会話（新しいセッション ID）の役割 ROLE を、DIR で standby のタブに開く。fork と違って元の会話は持たない。
ペインは restore・wake と同じく claude-wait から開くので、**開いた直後から `restart`・`sleep`・`wake` が効く**。

1. 断る（exit 3）: ROLE が英数字とハイフン以外（先頭は英数字。fork と同じ）・すでに使われている（kitty のペインか名簿にいる。
   寝ている役割なら「`claude-roster wake ROLE`。新しい会話にするなら、起こしてから /clear」と案内する）・統括（`view.left`）と同じ名前
   （統括を standby に開くと並べ方の前提が崩れる）・設定の `roster.ignore` にある（保存が名簿に載せないので）。
   DIR が無い・フォルダでない・名前に制御文字がある（**フォルダは作らない**。CLAUDE.md や `.claude/settings.json` も先に用意しておく）。
   `--config-dir` の CDIR が無い・フォルダでない・名前に制御文字がある（置き場も作らない）。
   作った ID がどこかで開かれている（uuid4 なので実際には起きない）。
2. exit 1: `--cwd` が無い（呼ぶ側のいまのフォルダを既定にすると、呼んだ役割と同じフォルダで開く取り違えになるため、何を足せばよいかを
   文で返す）・最初の文の誤り（fork と同じ規則）・kitty が無い・`kitten @ launch` の失敗。
   保護する窓（`view.guard`）が前面にあるときは開かない（exit 2。`--force` で実行。`--dry-run` は通る）。
3. ほかの役割（名簿か kitty にいる。寝ている役割も）と同じフォルダでも開く。そのときは注意を 1 行出す（パスは realpath でそろえる）:
   `注意: dev-c のフォルダ /w は dev-a・dev-b と同じ（同じフォルダの設定・メモリ・会話記録の置き場を使う）`
4. ID は new が作り（uuid4）、`kitten @ launch --keep-focus` で standby タブ（印つきの「● standby」にも当たる。無ければ作る）に
   `bash -lic 'claude-wait ROLE ID [--model M] --new [--prompt-file F]'` を開く（`--var role=ROLE --cwd DIR`）。設定の `roster.claude` が
   DIR に当たれば、restore と同じく `CLAUDE_WAIT_CLAUDE` で渡す。モデルは `--model`、無ければ設定の `roster.models[ROLE]`、
   どちらも無ければ付けない（claude がフォルダの settings か既定で決める）。
   `--config-dir CDIR` を付けると、`env CLAUDE_CONFIG_DIR=CDIR claude-wait …` で開き（restore・wake と同じ形）、名簿の項目に
   `config_dir` を書く。restart・sleep → wake・restore も同じ置き場で開き、claude-wait は会話記録の有無と同じ ID が動いているかを
   その置き場で見る。CDIR の `~` と相対パスは絶対パスに直す（相対パスは呼んだシェルのいまのフォルダから。`--cwd` からではない）。空の CDIR は断る（exit 3）。既定の置き場（`~/.claude`）を指定したときは付けない（save と同じ形。そのため kitty の環境に別の `CLAUDE_CONFIG_DIR` があると、そちらで起きる）。
   付けなければ今までどおり（kitty の環境の置き場）。`roster.claude` の包みと一緒なら両方を渡し、包みが中で置き場を決め直すときは
   包みの決めたほうが効く（new は包みの中を見ない。claude-wait の会話記録の確認は CDIR を見たまま）。
5. 開いたらすぐ名簿に足し、standby を等分にする（[上](#standby-に足したあとの等分)）。載せるのは standby のタブで、ID を先に決めているので `session_id` も書く（`absent_since` は付けない）。名簿のファイルが
   無ければ書かず、「claude-roster save で載せる」と出す。名簿のロックは開く前から書き終わりまで持つ。
6. 最大 15 秒（`CLAUDE_ROSTER_NEW_WAIT`）、そのペインで ID の claude が動き出すのを待つ（`~/.claude/sessions` と、`--config-dir` を
   付けたときはその置き場の `sessions` の記録）。見えなくても exit 0（DIR が別の `CLAUDE_CONFIG_DIR` を使うと見えないことがある。
   次の save がペインから拾う）。
7. 出力: 計画の行（完全な ID・フォルダ・モデル・設定の置き場（`--config-dir` のとき）・最初の文の頭・打つ命令）、`開いた: ROLE（window N。名簿に足した）`、
   `セッション ID: <ID>（claude の起動を確認した | N 秒で見えなかった。ペインを見る）`。
   `--json` なら、人の行は標準エラーへ回し、成功したときだけ標準出力に JSON を 1 行:
   `{"ok", "dry_run", "role", "session_id", "window_id", "cwd", "model", "tab", "confirmed", "roster", "same_cwd", "prompt", "prompt_delivered"}`
   （`--config-dir` を付けたときだけ `config_dir` も。既定の置き場を指定したときは `null`。`window_id` は `kitten @ launch` の出力が数字でなければ `null`。`roster` は `added`／`none`。`prompt_delivered` は文なしなら `null`）。
   断り・失敗は、ほかの命令と同じく終了コードと標準エラーの文だけ。

最初の 1 通: `--prompt TEXT` か `--prompt-file FILE`（fork と同じ規則）。new は文を `$XDG_RUNTIME_DIR/claude-wait/<ID>.prompt`（本人だけ）に
写して claude-wait に渡し、claude-wait が claude を開く直前に読んで消し、`claude --session-id <ID> -n ROLE [--model M] <文>` の
最後の引数にする（kitty と claude-wait のコマンド行に長い文を載せない。読んだら消すので、開き直しで二度送らない）。
`kitten @ launch` が失敗したとき・待ちの間に読まれなかったときは、new がファイルを消し、「最初の文は渡っていない」と出す
（`prompt_delivered: false`）。文は claude のコマンド行には残る（`ps` で見える。秘密を書かない）。

`--dry-run` は何も書かず開かず（名簿のロック・名簿の置き場・文のファイルも作らない）、計画と打つ命令（文のファイルは
`<最初の文のファイル>` に置き換える）を出す。ID は仮（実行のときに作り直す）。

claude-wait の `--new`: 最初の 1 回だけ `--session-id` で新しく始める（`-n ROLE` もここで効く）。まだ何も送っていない会話は会話記録が
無く `--resume` で開けないので、claude-wait は開く前に毎回会話記録を探し、確実に無いときは `--resume` の代わりに同じ ID を
`--session-id` で始め直す（restart・sleep → wake のあとも同じ。会話記録のある ID に `--session-id` を打つと claude は断る）。
置き場が分からない（`roster.claude` の包みで開いていて `CLAUDE_CONFIG_DIR` が無いなど）・置き場かその下のフォルダのどれかを
読めないときは `--resume` のまま。`--new` の最初の 1 回でない始め直しのときは「会話記録が無いので、同じ ID で新しく始めます」と 1 行出し、
claude がすぐ（5 秒以内に）0 でない値で終わったら（会話記録のある ID として断られた形）、`--resume` でもう一度開く。

## rename

`claude-roster rename OLD NEW [--sweep] [--json] [--dry-run]`、`claude-roster rename --abandon`

寝ている役割（名簿にあり、ペインも claude も無い）OLD の名前を NEW に付け替える。会話とセッション ID はそのまま。
動いている役割は付け替えない（kitty の印・claude-state の記録・作業中の hook と競り合うため）。動いているなら 3 手で:
`claude-roster sleep OLD` → `claude-roster rename OLD NEW` → `claude-roster wake NEW`。wake で開き直すと、claude-wait の引数・
ペインの印と題が NEW になる。名簿の `name`（Claude Code のセッション名）は書き換えないので、wake のとき claude-wait が
「/rename NEW と打って」と案内する（設定の `state.session_title` が有効なら、開いたときに hook がセッション名を NEW にそろえる）。

付け替えるもの:

- 名簿: sessions の鍵、タブの roles と段組み（rows）、leads の鍵と値、ほかの項目の `forked_from.role`・`dup_of`。
- relay: `inbox/OLD/`・`delivered/OLD/`・`wake/OLD/<ID>.json`（中の role 欄も）・`wake/OLD.pending.json`・`wake/OLD.sent.json` を NEW の側へ。
- claude-waits: 持ち主が OLD の待ちの role と、宛先が OLD の届け残り（outbox の owner）。
- ワークシート: 期限内のものの役割（meta の role）。
- claude-browser: プロファイルのフォルダ `role-OLD` と台帳の鍵（runtime の残りの記録は消す。次に開くとき作り直す）。

付け替えないもの（該当があれば「注意」に出す）: 設定ファイル（OLD が書いてあるキーの名前を出す）・名簿の世代の控え
（`roster.json.1` …。`restore --from` で古い世代を開くと OLD で開く）・作業フォルダ・履歴（ログ）・外のツールの記録・文書。

断る（exit 3。何も変えない）:

1. NEW が使えない名前（英数字とハイフン。先頭は英数字）・OLD と同じ・大文字と小文字だけが違う（プロファイルの鍵が同じになる）。
2. NEW がもう使われている: 名簿・kitty のペイン・claude-state の記録・relay の未読の受信箱と動いているセッションの起こす記録・
   持ち主が NEW の動いている待ち・プロファイル `role-NEW`（届いて渡した履歴の `delivered/NEW` だけなら断らない）。
   名簿と kitty のほかの役割と、名前の小文字かプロファイルの鍵（`role-<名前>` を小文字にし、英数字と `-` `_` 以外を落としたもの。
   `dev.b` と `devb` は同じ鍵）が重なる。
3. OLD か NEW が統括（`view.left`）・`roster.ignore` にある。OLD が `view.leads`・`view.pinned` にある（先に設定を NEW に直す）。
4. OLD が動いている: kitty に OLD の印のペインがある・その ID の claude か claude-wait が動いている・role が OLD の生きている
   claude-state の記録がある。文に上の 3 手を出す。
5. 設定の `relay.receivers` に OLD があって NEW が無い（付け替えると relay を受け取れなくなる。先に NEW を足す）。
6. reboot の最中（restart がだれかを開き直している途中の数秒も、同じ文で断る）。
7. ガード（`guard_hook`）の起動の記録の owner か coop の with が OLD で、そのゲームが動いている。
8. OLD が名簿に無い（全部済んだあとの打ち直しもこれで断る）。OLD の claude-browser の Chrome が動いている（先に `claude-browser close`）。

続きから: 付け替えを始める前に名簿の置き場に控え `rename.pending.json`（OLD・NEW・ID）を書き、全部済んだら消す。途中で
失敗したら（exit 1。ロックの時間切れも）、同じ命令を打ち直すと、済んだ所を飛ばして残りを移す。

- 違う付け替えの控えが残っているときは断り、終わっていない付け替えの命令を出す。控えがある間は、`new`・`fork` も控えの
  OLD・NEW の名前では開かない。
- 打ち直しでも、名簿に OLD と NEW の両方がいる・名簿の OLD（OLD がいなければ NEW）の会話の ID が控えと違う、なら断る
  （NEW の項目を上書きしない・無関係な役割を吸い込まない）。途中で `wake NEW` していたら、`sleep NEW` → 同じ rename を案内する。
- 同じ名前のファイルが NEW の側にもあれば、中身が同じなら OLD の側を消す。中身が違うもの・プロファイルのフォルダや台帳の鍵が
  両方にあるものは、打ち直しでは片付かないので、両方のパスを出して exit 1。手でどちらかを消すか移してから打ち直す。
- やめるときは `claude-roster rename --abandon`: 控えを消すだけで、この命令は何も移さない。いまの状態（名簿にどちらがいるか、
  OLD と NEW のそれぞれに relay・待ち・ワークシート・プロファイルの何が残っているか）を出す。名簿が読めなくても控えは消せる
  （状態は出せる分だけ）。名簿に NEW がいれば、relay・待ち・ワークシートの残りは `--sweep` で移せる。プロファイルは `--sweep` では
  移らないので、OLD の側に残っていれば手で移すか、もう一度 `rename OLD NEW` を打つ。
- フォルダか台帳の鍵の片方でも衝突していれば、プロファイルはフォルダも台帳も runtime の記録も動かさない。

OLD のプロファイルの鍵をほかの役割と共有している（`dev.b` と `devb`）ときは、そのプロファイルは移さず・消さず、注意に出す
（NEW の claude-browser は新しいプロファイルで開く）。Chrome が動いているかも、そのときは見ない。

`--sweep`: 付け替えのあと（名簿に NEW がいて OLD がいない）に OLD 宛てに届いた残り（relay・待ち・ワークシート）を NEW へ移すだけ。
名簿とプロファイルは触らない。設定の `relay.receivers` から OLD を外すまでは、OLD 宛ての relay が届きうる。

`--dry-run` は何も変えずに、移すものの数を出す。`--json` は成功したときだけ標準出力に 1 行
`{"ok", "dry_run", "old", "new", "session_id", "resumed", "sweep", "moved", "notes"}`（人の行は標準エラー）。
名簿のロックは待ちの上限つき（`CLAUDE_ROSTER_RENAME_LOCK_WAIT`、既定 10 秒）で取り、最後まで持つ。下の置き場のロック（relay・
claude-waits・ワークシート・プロファイルの台帳）は入れ子にせず、1 つずつ短く持つ。relay・claude-waits・ワークシートは名簿と
同じ上限で待つ（プロファイルの台帳のロックは claude-browser と同じく上限なしで待つ）。kitty の役割はロックを取ってから読む。kitty へは書かない（ls で読むだけ）。

## forget

`claude-roster forget ROLE [--json] [--dry-run]`

もう使わない役割を名簿から消す。寝かせた役割は、期限も手の `save` も見ずに名簿に残り続けるので、片付ける手段が要るため。
**寝ている役割だけ**を受け付ける。動いている役割は `claude-roster sleep ROLE` → `claude-roster forget ROLE`。

断る（exit 3。何も変えない）:

- 名簿に無い・名簿が無い。
- 動いている（kitty に印のペインがある・その ID の claude か claude-wait が動いている・`claude-state` の生きている記録がある。rename と同じ見方）。
- 寝ている印が無い（ペインが無いだけ）。落ちた・誤って閉じただけかもしれないので、先に `claude-roster sleep ROLE` で印を付ける
  （ペインの無い役割には印だけが付く）。
- 付け替えの途中（`rename` の控えにその名前がある）・`reboot` の最中。

名簿が読めない・ロックを取れないときは exit 1（rename と同じ）。

消すのは名簿の項目だけ: `sessions`、タブの `roles` と `rows`（空になったタブも。統括のタブは残す）、`leads` のその役割の行と、
その役割を統括にしている行、ほかの項目の `dup_of`。ほかの役割の `forked_from` は残す（分けた側が元の会話の ID を名乗るのを
見分けるのに使う）。書く前に、消したあとの名簿が読める形かを確認する。前の名簿は世代の控え（`roster.json.1` …）に残る。

消さないもの: 会話の記録・`claude-browser` のプロファイル・relay の受信箱・claude-waits の待ち・ワークシート・設定ファイル。残っているものと、
設定の中で名前が書いてあるキーを注意に出す。**同じ名前で `new`・`fork` すると、新しい役割がそれを引き継ぐ。**

出力には、会話を手で開き直す 1 行（`cd <フォルダ> && [env CLAUDE_CONFIG_DIR=<置き場>] claude --resume <ID>`）を出す。
`--json` なら、人の行は標準エラーへ回し、標準出力に JSON を 1 行:
`{"ok", "dry_run", "role", "session_id", "cwd", "config_dir", "reopen", "notes"}`。

`restore`（`--from` なし）と `wake` は、名簿のロックを取ってから名簿を読み直すので、待っている間に消された役割を開かない。

## 設定

`~/.config/claude-kitty/config.json`（どれも省ける）:

```json
{
  "roster": {
    "models": {"dev-a": "opus"},
    "ignore": ["scratch"],
    "generations": 5,
    "keep_absent_hours": 24
  }
}
```

環境変数: `CLAUDE_ROSTER_DIR`（名簿の場所）、`CLAUDE_ROSTER_WAIT_CMD`（ペインで動かす claude-wait。既定はこのリポジトリの `bin/claude-wait`）、
`CLAUDE_ROSTER_LAUNCHER`（kitty を起動するコマンド。既定は `bin/claude-kitty`）、`CLAUDE_SESSIONS_DIR`・`CLAUDE_PROJECTS_DIR`（試験用）。
reboot: `CLAUDE_ROSTER_DETACH`（`systemd-run`・`double-fork`・`none`。既定は OS で決める）、`CLAUDE_ROSTER_RELAY_CMD`（知らせる claude-relay）、
`CLAUDE_ROSTER_REBOOT_CALLER_WAIT`（呼んだ claude を待つ秒、既定 600）、`CLAUDE_ROSTER_REBOOT_STOP_TIMEOUT`（30）、
`CLAUDE_ROSTER_REBOOT_KITTY_TIMEOUT`（20）、`CLAUDE_ROSTER_REBOOT_VERIFY_WAIT`（30）、`CLAUDE_ROSTER_KITTY_WAIT`（restore が新しい kitty を待つ秒、20）。
ほかの `CLAUDE_ROSTER_REBOOT_*`・`CLAUDE_ROSTER_SYSTEMD_RUN` は試験用（`CLAUDE_ROSTER_REBOOT_TEST_HOOK` は段階の名前で呼ぶ差し込み。本番では設定しない）。
restart: `CLAUDE_ROSTER_CLAUDE`（背景に移った会話の host を止める `claude stop` のコマンド。既定は設定の `roster.claude`、無ければ `claude`）。
自分の予約: `CLAUDE_ROSTER_RESTART_SETTLE`（idle が続く秒、既定 3）、`CLAUDE_ROSTER_RESTART_JUDGE_WAIT`（判断待ちの判定を待つ秒、60）、
`CLAUDE_ROSTER_RESTART_LOCK_WAIT`（reboot・rename・forget のロックを待つ秒、5）、`CLAUDE_ROSTER_RESTART_POLL`（見る間隔の秒、1）。`CLAUDE_ROSTER_DETACH`・`CLAUDE_ROSTER_RELAY_CMD` は reboot と共通。
試験用: `CLAUDE_ROSTER_KITTEN_TIMEOUT`（kitten の答えを待つ秒、既定 10。kitten 自身も `ls` は 10 秒で諦めるので、長くしても延びない）、`CLAUDE_ROSTER_RESTART_TEST_HOOK`（止める直前の確認の前に `before-recheck`、SIGTERM のあとに `after-term` で呼ぶ差し込み。本番では設定しない）、
`CLAUDE_ROSTER_RESTART_REOPEN_WAIT`（止めたあと開き直しを待つ秒、既定 30）。
new: `CLAUDE_ROSTER_NEW_WAIT`（開いたあと ID の claude を待つ秒、既定 15。0 で待たない。0 のときは最初の文のファイルを消さず、
渡ったかは確認しない = `prompt_delivered: null`）。claude-wait: `CLAUDE_WAIT_FRESH_FAIL`（始め直しが断られたと見なす早さの秒、既定 5）。fork: `CLAUDE_ROSTER_FORK_WAIT`（同じく 15）。
`claude-kitty` は `CLAUDE_KITTY_CLASS`（窓のクラス。`kitty-claude` 以外のときは KWin で動かさない）と `CLAUDE_KITTY_START_AS` で、
試験用の kitty を別に起動できる。claude-wait は `CLAUDE_WAIT_CLAUDE`（試験用の偽の claude）。

## 試験

`python3 tests/roster_test.py`（kitty も claude も使わない。偽の kitten と偽の claude で、restart の停止から開き直しまでを通す）。
`python3 tests/reboot_test.py`（reboot。偽の kitty（sleep の pid の socket）・偽の起動役・偽の claude-relay・notify-send・osascript・
systemd-run で、予約から切り離し・止める・kitty を終わらせる・restore・確認・知らせるまでを通す）。
`python3 tests/roster_silent_test.py`（答えない kitty があるとき。偽の kitty を複数置き、socket ごとに答え方を変える）。
`python3 tests/restart_self_test.py`（自分を指定した restart の予約と、restart・sleep・reboot の止める区間のロック）。
`python3 tests/forget_test.py`（forget）。`python3 tests/standby_equal_test.py`（standby の等分。偽の kitty が分割の木を動かす。
kitty が入っていれば、足す場所と等分を kitty の本物の layout のモジュールでも動かす。窓は開かない）。

kitty を使った確認は、本物の kitty に触れないよう、見えない画面（`cage` の headless backend）に別の `XDG_RUNTIME_DIR`・別のクラスの
kitty を起動し、ダミーの名簿と偽の claude で行う:

```sh
S=$(mktemp -d); mkdir -m 700 $S/rt
XDG_RUNTIME_DIR=$S/rt WLR_BACKENDS=headless WLR_RENDERER=pixman WLR_LIBINPUT_NO_DEVICES=1 setsid cage -- sleep 900 &
# kitty.conf は allow_remote_control socket-only / listen_on unix:${XDG_RUNTIME_DIR}/kitty-{kitty_pid} / enabled_layouts splits
env -u DISPLAY XDG_RUNTIME_DIR=$S/rt WAYLAND_DISPLAY=wayland-0 KITTY_CONFIG_DIRECTORY=$S/kconf \
    CLAUDE_KITTY_CLASS=kitty-rostertest CLAUDE_ROSTER_DIR=$S/data CLAUDE_ROSTER_WAIT_CMD=$S/bin/test-wait \
    claude-roster restore
```

## 既知の制限

- 答えない kitty があるときの動きは、偽の kitten でだけ確かめている（kitten 0.51 が、答えない socket に 10 秒で
  `i/o timeout` を出して終わることは、答えないだけの socket で計測した）。macOS の kitty には窓のクラスが無いので、名簿にまだ
  載っていない統括の kitty が答えず、同じ役割名の別の kitty だけが答えたときは見分けられない。
- kitten の失敗のうち「答えない」とみなすのは、文が `i/o timeout` か `resource temporarily unavailable` のときだけ。知らない文（`EOF` など）は
  「いない」とみなす。macOS で接続の待ち行列があふれたときに出る文は確かめていない。
- 動いている claude-wait は、更新前のものだと続きの指示に対応していない。restart はそれを見分けて断る（一度 `restore` か
  `claude-wait` で開き直せば使える）。
- ふつうの背景セッション（kind=bg）の restart（SIGTERM）は、実物では確認していない（単体テストだけ）ので、`--allow-bg` が要る。
  背景に移った会話の restart（`claude stop <jobId>`）は実物で確認した（2026-12、linux）が、これも `--allow-bg` が要る。
- 自分の予約（restart）は、偽の kitty と偽の claude でだけ通した（本物の systemd-run の作業プロセスが残ることも、まだ）。
- 自分の予約が、同じ会話から打った reboot の進行中に当たると、やめたことを本人に知らせる 1 通が新しいターンを起こし、reboot が待つ
  idle が延びることがある（両方を続けて打たない。reboot だけで全員が開き直る）。
- 背景の Bash・Monitor の間は `status` が `shell`、背景のサブエージェントの間は `status` が `busy`（claude-state も working）なので、
  その場の restart は断り、自分の予約は終わるまで待つ（0.5 秒ごとに見て計測した。2026-12）。claude-state は背景の Bash・Monitor を
  数えない（`done` のまま）ので、見分けるのは `status` だけ。
- kitty を `claude-roster restore` 以外の方法（ふつうのセッションファイルで新しい claude）で起動し直すと、5 分後の自動の保存で
  新しい ID が名簿に入る。古い ID は世代（`roster.json.1` …）にだけ残る。起動し直すときは `claude-roster restore` を使う。
- 別のフォルダ（`--cwd`）で resume したとき、Claude Code がその ID の会話記録を見つけられるかは、版によって違う見込み。
- 統括のセッションが別の場所で動いていて開かなかったときは、並べ直さない（`claude-view` は統括のいる kitty を前提にする）。
- sleep の close-window と、claude-wait が終わってペインが自分で閉じる流れは、偽の kitten でだけ確かめている（本物の kitty ではまだ）。
- reboot の通しは偽の kitty でだけ確かめている。kitty（0.51）が SIGTERM で確認のダイアログを出さずに終わり、ペインの中に SIGHUP が
  届くことは、見えない画面の試験用の kitty で確かめた。本物の kitty の中の claude を止めて起動し直す通しは、まだ。systemd-run の scope に
  入った作業プロセスが、呼んだ claude と kitty が終わっても残ることも、本物ではまだ確かめていない。macOS の二重 fork と osascript の
  通知は、偽の環境でだけ確かめている。
- reboot で起動し直した kitty は、作業プロセスの scope（Linux の systemd-run のとき `claude-roster-reboot-*.scope`）の中で動く。
