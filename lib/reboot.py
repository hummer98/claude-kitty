"""claude-roster reboot の、kitty にも claude にも触らない部分（決めるだけの関数）。

reboot は kitty の中の claude が自分で呼び、呼んだ claude も kitty と一緒に終わる。続きは kitty の外で生き残る
切り離した作業プロセス（bin/claude-roster _reboot-worker）が行う。ここに置くのは:

- worker_env: 作業プロセスの環境（CLAUDE_*・KITTY_* を消す。bin/claude-kitty と同じ理由）
- detach_methods: 切り離す手段の順（Linux は systemd-run --user --scope、無ければ二重 fork。macOS は二重 fork）
- busy_reason / unrostered_claudes / closing_terminals / caller_pid: 止めてよいか・名簿に載らない claude・
  閉じるターミナル・呼んだ claude
- plan_lines: --dry-run と実行の前に出す計画
- check_restored: 戻ったか（会話の ID・配置）の確認
- notify_argv / failure_text: 失敗したときのデスクトップの通知（音なしで 1 つ）
"""
import re

# 呼んだ側の環境から作業プロセスに足す、claude-kitty 自身の設定（と試験用の置き場）。ペインごとに付く変数
# （CLAUDE_WAIT_CLAUDE・CLAUDE_CONFIG_DIR。lib/roster.py の pane_command）は呼んだペインのものなので足さない
KEEP_PREFIXES = ("CLAUDE_KITTY_", "CLAUDE_VIEW_", "CLAUDE_ROSTER_")
KEEP_NAMES = {"CLAUDE_SESSIONS_DIR", "CLAUDE_PROJECTS_DIR", "XDG_RUNTIME_DIR"}
# kitty 本体の環境に元からあれば残すもの（人が kitty ごとに決めた claude-wait の設定）
BASE_KEEP_PREFIXES = KEEP_PREFIXES + ("CLAUDE_WAIT_",)
# 残す KITTY_*（人が決める kitty の設定の場所。kitty がペインに置くもの（KITTY_WINDOW_ID など）は消す）
KEEP_KITTY = {"KITTY_CONFIG_DIRECTORY"}
OTHER_DROP = {"WINDOWID", "TMUX", "TMUX_PANE", "TERM_PROGRAM", "TERM_PROGRAM_VERSION"}
# kitty 本体の環境が読めないときに、呼んだ側の環境から通すもの（デスクトップの会話に要るものだけ）
FALLBACK_NAMES = {"PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "LANGUAGE", "TZ", "TMPDIR", "DISPLAY",
                  "WAYLAND_DISPLAY", "DBUS_SESSION_BUS_ADDRESS", "SSH_AUTH_SOCK", "XAUTHORITY", "__CF_USER_TEXT_ENCODING",
                  "KITTY_CONFIG_DIRECTORY"}
FALLBACK_PREFIXES = ("LC_", "XDG_")


def stop_ok(word, rec):
    """reboot で止めてよい claude-state か。restart と同じ規則（lib/roster.py の wait_refusal）: 空・idle・done はよい。
    waiting（待受中）は、記録で本体もサブエージェントも動いておらず、残っているのが、セッションが付けた待ち（tag なし）と判断待ちだけのとき。"""
    from roster import wait_refusal
    return wait_refusal(word, rec) is None


# セッションが付けた待ちは、付いている役割があるときだけ、役割の名前と一緒に別の行で出す（plan_lines の waiting）
NOT_RESTORED = ("ペインの背景のシェルとそのジョブ（claude の背景のタスクを含む）", "ペインのスクロールバック",
                "claude-browser・claude-show の重ね表示",
                "claude と claude-wait 以外でペインの前面にいたプロセス",
                "kitty のペインの大きさの細かい違い（等分割に戻す）")


def worker_env(env, base=None):
    """作業プロセスに渡す環境。

    土台は base（いまの kitty 本体が起動したときの環境。Linux は /proc/<pid>/environ、macOS は sysctl）。
    新しい kitty とその全部のペインはこの環境を受け継ぐので、呼んだ claude の Bash の環境（GIT_EDITOR=true・
    AI_AGENT・SHLVL・PWD など）を土台にしない。base が読めなければ、呼んだ側の環境のうち FALLBACK_NAMES と
    LC_*・XDG_* だけ。どちらにも、呼んだ側の claude-kitty 自身の設定（KEEP_PREFIXES・KEEP_NAMES）を足す。

    そのうえで CLAUDE_*（CLAUDECODE・CLAUDE_CODE_*・CLAUDE_CONFIG_DIR を含む）を消す。残すと、起動し直した kitty の
    中の claude が「子セッション」扱いになり、会話記録を残さない（bin/claude-kitty と同じ）。KITTY_*（KITTY_WINDOW_ID・
    KITTY_LISTEN_ON・KITTY_PID など）も消す: 終わらせた kitty のペインとソケットを指したまま、新しい kitty の中の
    ツールが読み違えないように。"""
    if base is None:
        src = {k: v for k, v in env.items() if k in FALLBACK_NAMES or k.startswith(FALLBACK_PREFIXES)}
    else:
        src = dict(base)
    for k, v in env.items():
        if k.startswith(KEEP_PREFIXES) or k in KEEP_NAMES:
            src[k] = v
    out = {}
    for k, v in src.items():
        if k.startswith("CLAUDE") and not (k.startswith(BASE_KEEP_PREFIXES) or k in KEEP_NAMES):
            continue
        if k.startswith("KITTY_") and k not in KEEP_KITTY:
            continue
        if k in OTHER_DROP:
            continue
        out[k] = v
    return out


def detach_methods(platform, which, override=None):
    """切り離す手段の順。[(名前, 実行ファイルか None)]。

    override（$CLAUDE_ROSTER_DETACH）: systemd-run / double-fork / none（試験用。none は手段が無い扱い）。
    Linux: systemd-run --user --scope（自分の scope に入るので、kitty の scope が片付いても巻き込まれない）、
    使えなければ二重 fork（setsid して親を init に移す）。macOS: systemd が無いので二重 fork
    （kitty が終わると、kitty の子は端末の SIGHUP で終わるが、setsid した孫は端末を持たない）。
    """
    sd = which("systemd-run")
    if override == "none":
        return []
    if override == "systemd-run":
        return [("systemd-run", sd)] if sd else []
    if override == "double-fork":
        return [("double-fork", None)]
    out = []
    if platform.startswith("linux") and sd:
        out.append(("systemd-run", sd))
    if platform.startswith("linux") or platform == "darwin":
        out.append(("double-fork", None))
    return out


def systemd_argv(systemd_run, unit, argv):
    return [systemd_run, "--user", "--scope", "--quiet", "--collect", f"--unit={unit}", "--"] + list(argv)


def caller_pid(ancestors, session_pids, hint=None):
    """呼んだ claude の pid。自分の祖先のうち、生きているセッションの pid に当たる最初のもの。
    当たらなければ hint（$CLAUDE_PID）がセッションなら、それ。無ければ None（kitty の外から呼んだ）。"""
    for pid in ancestors:
        if pid in session_pids:
            return pid
    if hint in session_pids:
        return hint
    return None


def busy_reason(role, pane, session_json, state_word, state_rec=None):
    """止めてよいか（idle か）。よければ None、だめなら理由。claude の動いていないペインは None。"""
    if not pane or pane.get("state") != "running":
        return None
    if not session_json:
        return f"{role}: セッションの記録（~/.claude/sessions）が見つからず、idle か分からない"
    status = session_json.get("status")
    if status != "idle":
        hint = "。背景のシェルが残っているかもしれない（claude-roster status で見る）" if status == "shell" else ""
        return f"{role}: idle でない（status={status}）{hint}"
    from roster import wait_refusal
    why = wait_refusal(state_word, state_rec)
    if why:
        return f"{role}: idle でない（{why}）"
    return None


def unrostered_panes(osw_list, rostered, pane_fn, skip_fn=None):
    """名簿に載らないペイン: (window, 役割か None, pane_fn の結果) を順に返す。overlay（skip_fn）は除く。

    role の無いペイン・名前に区切り文字がある role・roster.ignore の role。kitty と一緒に閉じ、名簿に無いので戻らない。"""
    for osw in osw_list or []:
        for tab in osw.get("tabs", []):
            skip = skip_fn(tab) if skip_fn else set()
            for w in tab.get("windows", []):
                if w.get("id") in skip:
                    continue
                role = (w.get("user_vars") or {}).get("role")
                if role in rostered:
                    continue
                yield w, role, pane_fn(w)


def unrostered_claudes(osw_list, rostered, pane_fn, skip_fn=None):
    """名簿に載らないペインで動いている claude: [(window id, 役割か None, セッション ID か None, pid)]。
    止めるが、戻さない（名簿に無いので）。"""
    return [(w.get("id"), role, ps.get("session_id"), ps.get("front_pid") or ps.get("pid"))
            for w, role, ps in unrostered_panes(osw_list, rostered, pane_fn, skip_fn) if ps.get("state") == "running"]


def closing_terminals(osw_list, rostered, pane_fn, skip_fn=None):
    """名簿に載らず、claude も動いていないペイン（作業用のターミナルなど）: [(window id, 役割か None, [前面のプログラムの名前])]。
    まだ claude を開いていない claude-wait だけのペインも入れる（同じく閉じて戻らないので）。"""
    return [(w.get("id"), role, program_names(w))
            for w, role, ps in unrostered_panes(osw_list, rostered, pane_fn, skip_fn) if ps.get("state") != "running"]


def program_names(win):
    """ペインの前面のプログラムの名前（重複を除く。読めないものは入れない）。引数は秘密が混ざりうるので出さない。
    cmdline を 1 つの長い文字列に書き換えるプロセスがあるので、先頭の要素も空白で切ってからファイル名を取る。"""
    names = []
    for p in win.get("foreground_processes") or []:
        name = re.split(r"\s", (p.get("cmdline") or [""])[0] or "", maxsplit=1)[0].rsplit("/", 1)[-1]
        # 名前はプロセスが書き換えられる。端末を操作する文字（ESC など）と、print で落ちるサロゲート文字を出さない
        name = "".join(c for c in name if c.isprintable()).lstrip("-")
        if name and name not in names:
            names.append(name)
    return names


def plan_lines(sock, kitty_pid, stops, rost, launch, skipped, expected_rows, unrostered, caller_role, method,
               waiting=(), terminals=()):
    """計画の行。stops: [(役割, セッション ID, pid)]。launch/skipped: plan_restore の結果（kitty が無い前提）。
    terminals: closing_terminals の結果。"""
    out = [f"kitty: {sock}（pid {kitty_pid}）を終わらせ、名簿から起動し直す"]
    out.append(f"止める claude（{len(stops)} 人。SIGTERM で穏やかに。会話記録が書き終わるのを待つ）:")
    for role, sid, pid in stops:
        mark = "（呼んだ本人。このターンが終わってから）" if role == caller_role and caller_role else ""
        mark += "（統括）" if role == rost.get("left") else ""
        out.append(f"  {role or '-'}: {(sid or '-')[:8]} pid {pid}{mark}")
    out.append(f"戻す役割（{len(launch)} 人）:")
    for t in rost["tabs"]:
        roles = [r for r in t["roles"] if r in launch]
        if not roles:
            continue
        shape = ""
        if "rows" in t and expected_rows is not None:
            shape = "  段組み " + " / ".join(",".join(r) for r in expected_rows)
        out.append(f"  [{t['title']}] {', '.join(roles)}{shape}")
    for role, why in skipped:
        if rost["sessions"].get(role, {}).get("sleeping"):
            out.append(f"寝たまま: {role}")
        else:
            out.append(f"戻さない: {role}: {why}")
    for wid, role, sid, pid in unrostered:
        out.append(f"名簿に載らない claude（止めるが戻さない。claude --resume {sid or '<ID>'} で手で戻す）: "
                   f"window {wid}{f'（role {role}）' if role else ''} pid {pid}")
    if terminals:
        out.append(f"閉じるターミナル（戻さない）: {len(terminals)} つ（" + "、".join(
            f"window {wid}{f'（role {role}）' if role else ''}{' ' if names else ''}{'・'.join(names)}"
            for wid, role, names in terminals) + "）")
    if waiting:
        out.append("セッションが付けた待ち（claude-state waiting）は戻らない（会話と判断待ちの一覧は戻る）: " + ", ".join(waiting))
    out.append("戻らないもの: " + "、".join(NOT_RESTORED))
    if method:
        out.append(f"切り離し: {method}")
    return out


def check_restored(rost, expect_roles, panes, rows_now, rows_expected):
    """戻ったかの確認。panes: {役割: pane_session の結果}（いまの kitty）。
    返り値 (戻った役割, [(戻らなかった役割, 理由)], 配置の違いの文か None)。"""
    ok, bad = [], []
    for role in expect_roles:
        ps = panes.get(role)
        if ps is None:
            bad.append((role, "ペインが無い"))
            continue
        want = rost["sessions"][role].get("session_id")
        have = {ps.get("session_id"), ps.get("wait_id")} - {None}
        if want and want not in have:
            bad.append((role, f"会話の ID が違う（名簿 {want[:8]}、いま {','.join(sorted(h[:8] for h in have)) or '無し'}）"))
            continue
        ok.append(role)
    layout = None
    if rows_expected is not None and rows_now != rows_expected:
        fmt = lambda rows: " / ".join(",".join(r) for r in rows or []) or "無し"  # noqa: E731
        layout = f"段組みが違う（名簿 {fmt(rows_expected)}、いま {fmt(rows_now)}）"
    return ok, bad, layout


def result_text(ok, bad, layout, log, aborted=None):
    if aborted:
        return f"claude-roster reboot をやめた: {aborted}（kitty はそのまま）。ログ: {log}"
    lines = [f"claude-roster reboot: 戻った {len(ok)}/{len(ok) + len(bad)} 人。"]
    if bad:
        lines.append("戻らなかった: " + "、".join(f"{r}（{why}）" for r, why in bad))
    lines.append(layout or "配置: 名簿どおり")
    lines.append(f"ログ: {log}")
    return "\n".join(lines)


def failure_text(why, log):
    """失敗したときのデスクトップの通知の本文（手で戻す手順とログの場所を入れる）。"""
    return f"{why}\n手で戻す: 端末で claude-roster restore\nログ: {log}"


def _applescript_str(s):
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def notify_argv(platform, title, body, which):
    """デスクトップの通知のコマンド（音なし）。使えるものが無ければ None（黙る）。

    Linux: notify-send に suppress-sound の hint。macOS: osascript の display notification（sound name を
    付けなければ鳴らない）。"""
    if platform == "darwin":
        osa = which("osascript")
        if not osa:
            return None
        return [osa, "-e", f"display notification {_applescript_str(body)} with title {_applescript_str(title)}"]
    ns = which("notify-send")
    if not ns:
        return None
    return [ns, "--app-name=claude-roster", "--hint=boolean:suppress-sound:true", title, body]


def kitty_quit_ok(start_before, start_now):
    """kitty に SIGTERM を送ってよいか: 計画のときと同じプロセス（pid の再利用で別のものを止めない）。"""
    return start_before is not None and start_now is not None and start_before == start_now
