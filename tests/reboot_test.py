#!/usr/bin/env python3
"""claude-roster reboot の単体テスト（本物の kitty も claude も使わない）。

  python3 tests/reboot_test.py

kitty は偽物（sleep のプロセスの pid を名前にした socket のファイルと、偽の kitten が返す ls の JSON）、
claude は roster_test の偽の claude（sessions の代わりのフォルダに JSON を書いて眠る）、claude-wait は本物。
kitty を起動し直す役（CLAUDE_ROSTER_LAUNCHER）は、セッションファイルを読んで新しい偽の kitty と ls を作る偽物。
claude-relay・notify-send・osascript・systemd-run も偽物にして、呼ばれた引数を記録する。
"""
import isolate  # noqa: F401  本物の KWin・kitty に届かないように、ほかより先に
import contextlib
import importlib.machinery
import importlib.util
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import proc as P  # noqa: E402
import reboot as RB  # noqa: E402
from roster_test import (FAKE_CLAUDE, FAKE_KITTEN, SID_A, SID_B, SID_C, SID_D, SID_L, kill_sleepers, proc,  # noqa: E402
                         win)

# 偽の起動役: セッションファイルの launch の行から ls の JSON を作り、新しい偽の kitty（sleep）を起こして socket を置く
FAKE_LAUNCHER = r"""#!/usr/bin/env python3
import json, os, shlex, subprocess, sys
text = open(sys.argv[1]).read()
open(os.environ["FAKE_OPENED"], "w").write(text)
open(os.path.join(os.environ["FAKE_LOGDIR"], "launcher.log"), "a").write("1\n")
if os.environ.get("FAKE_LAUNCH_FAIL"):
    sys.exit(1)
tabs, wid = [], 100
for line in text.splitlines():
    if line.startswith("new_tab "):
        tabs.append({"id": len(tabs) + 1, "title": shlex.split(line)[1], "windows": [], "groups": [],
                     "is_active": not tabs})
    elif line.startswith("launch "):
        a = shlex.split(line)
        role = a[a.index("--var") + 1].split("=", 1)[1]
        inner = shlex.split(a[-1]) if a[-2] == "-lic" else []
        cmd = ["python3", "/x/claude-wait"] + inner[1:] if inner[:1] and inner[0].endswith("claude-wait") else ["bash", "-l"]
        wid += 1
        tabs[-1]["windows"].append({"id": wid, "user_vars": {"role": role}, "cwd": "/",
                                    "foreground_processes": [{"pid": 4000000 + wid, "cmdline": cmd, "cwd": "/"}]})
for t in tabs:
    ids = [w["id"] for w in t["windows"]]
    t["groups"] = [{"id": i, "windows": [i]} for i in ids]
    pairs = ids[-1]
    for i in reversed(ids[1:-1]):
        pairs = {"horizontal": False, "one": i, "two": pairs}
    pairs = {"bias": 0.33, "one": ids[0], "two": pairs} if len(ids) > 1 else {"one": ids[0]}
    t["layout_state"] = {"class": "Splits", "pairs": pairs}
json.dump([{"id": 1, "wm_class": "kitty-claude", "tabs": tabs}], open(os.environ["FAKE_LS"], "w"))
k = subprocess.Popen(["sleep", "300"], start_new_session=True)
open(os.environ["FAKE_NEW_KITTY"], "w").write(str(k.pid))
sock = os.path.join(os.environ["XDG_RUNTIME_DIR"], f"kitty-{k.pid}")
if os.environ.get("FAKE_LAUNCH_DELAY"):  # 起動に時間がかかる kitty（socket が遅れて現れる）
    subprocess.Popen(["sh", "-c", f"sleep {os.environ['FAKE_LAUNCH_DELAY']}; : > '{sock}'"], start_new_session=True)
else:
    open(sock, "w").close()
"""

FAKE_LOGGER = r"""#!/bin/sh
{ printf '%s\n' "$*"; if [ "$1" = send ]; then cat; echo; fi; echo ---; } >> "$FAKE_LOGDIR/$(basename "$0").log"
[ "$1" = send ] && echo "ok delivered"
exit 0
"""

# 偽の systemd-run: 引数を記録して、「--」の後ろを動かす（FAKE_SD_FAIL なら何もせずに失敗する）
# 試験の差し込み: 作業プロセスが段階の名前で呼ぶ。$FAKE_LOGDIR/hook.at の段階でだけ、hook.busy の ID のセッションを
# busy に書き換え、hook.rc の値で終わる（10 例外・11 SystemExit・12 TimeoutExpired）。値はファイルで渡す
# （作業プロセスの環境は kitty 本体の環境が土台なので、あとから変えた環境変数は届かない）
FAKE_HOOK = r"""#!/bin/sh
[ "$1" = "$(cat "$FAKE_LOGDIR/hook.at" 2>/dev/null)" ] || exit 0
busy=$(cat "$FAKE_LOGDIR/hook.busy" 2>/dev/null)
if [ -n "$busy" ]; then
  python3 - "$CLAUDE_SESSIONS_DIR" "$busy" <<'EOF2'
import glob, json, sys
for f in glob.glob(sys.argv[1] + "/*.json"):
    d = json.load(open(f))
    if d.get("sessionId") == sys.argv[2]:
        d["status"] = "busy"
        json.dump(d, open(f, "w"))
EOF2
fi
exit "$(cat "$FAKE_LOGDIR/hook.rc" 2>/dev/null || echo 0)"
"""

# restore の 1 回目だけ、会話の ID（hook.sid）の claude が動いていると見せる: 1 回目の直前に、その ID の記録を持つプロセスを
# 置き、2 回目の直前に止めて、終わるのを待つ（消えかけのプロセスがいつ消えるかに頼らず、試し直しの道を必ず通すため）
FAKE_LINGER = r"""#!/usr/bin/env python3
import json, os, signal, subprocess, sys, time
mark = os.path.join(os.environ["FAKE_LOGDIR"], "linger.pid")
def stat(pid):
    try:
        return open(f"/proc/{pid}/stat").read().rsplit(")", 1)[1].split()
    except OSError:
        return ["X"]
if sys.argv[1] == "restore-1":
    sid = open(os.path.join(os.environ["FAKE_LOGDIR"], "hook.sid")).read()
    p = subprocess.Popen(["sleep", "60"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
    with open(os.path.join(os.environ["CLAUDE_SESSIONS_DIR"], f"{p.pid}.json"), "w") as f:
        json.dump({"pid": p.pid, "sessionId": sid, "procStart": stat(p.pid)[19], "status": "idle"}, f)
    with open(mark, "w") as f:
        f.write(str(p.pid))
elif sys.argv[1] == "restore-2":
    pid = int(open(mark).read())
    os.kill(pid, signal.SIGKILL)
    while stat(pid)[0] not in "ZX":
        time.sleep(0.01)
"""

FAKE_SYSTEMD_RUN = r"""#!/bin/sh
printf '%s\n' "$*" >> "$FAKE_LOGDIR/systemd-run.log"
[ -n "$FAKE_SD_FAIL" ] && exit 1
while [ "$1" != -- ]; do shift; done
shift
exec "$@"
"""


def proc_start(pid):
    return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19]


class Pure(unittest.TestCase):
    def test_worker_env_drops_claude_and_kitty(self):
        env = {"PATH": "/bin", "HOME": "/h", "CLAUDECODE": "1", "CLAUDE_CODE_SESSION_ID": "x", "CLAUDE_PID": "5",
               "CLAUDE_CONFIG_DIR": "/c", "CLAUDE_CODE_ENTRYPOINT": "cli", "KITTY_WINDOW_ID": "3",
               "KITTY_LISTEN_ON": "unix:/x", "KITTY_PID": "9", "KITTY_PUBLIC_KEY": "k", "WINDOWID": "1",
               "CLAUDE_KITTY_CLASS": "c", "CLAUDE_VIEW_LEFT": "lead", "CLAUDE_ROSTER_DIR": "/r",
               "CLAUDE_SESSIONS_DIR": "/s", "KITTY_CONFIG_DIRECTORY": "/k", "XDG_RUNTIME_DIR": "/run"}
        env.update(GIT_EDITOR="true", AI_AGENT="claude", SHLVL="3", PWD="/w", LC_ALL="C",
                   CLAUDE_WAIT_CLAUDE="/pane/wrapper")  # 呼んだペインだけに付いた変数
        # kitty 本体の環境が読めないとき: 決まった名前だけ（呼んだ claude の Bash の環境は渡さない）
        got = RB.worker_env(env)
        self.assertEqual(sorted(got), ["CLAUDE_KITTY_CLASS", "CLAUDE_ROSTER_DIR", "CLAUDE_SESSIONS_DIR",
                                       "CLAUDE_VIEW_LEFT", "HOME", "KITTY_CONFIG_DIRECTORY", "LC_ALL", "PATH",
                                       "XDG_RUNTIME_DIR"])
        # 読めたとき: kitty 本体の環境が土台。呼んだ側からは claude-kitty の設定だけを足す
        base = {"PATH": "/kitty/bin", "HOME": "/h", "FROM_KITTY": "1", "KITTY_PID": "1", "CLAUDECODE": "1",
                "XDG_RUNTIME_DIR": "/old", "CLAUDE_WAIT_INTERVAL": "2"}
        got = RB.worker_env(env, base)
        self.assertEqual(got["PATH"], "/kitty/bin")
        self.assertEqual(got["FROM_KITTY"], "1")
        self.assertEqual(got["XDG_RUNTIME_DIR"], "/run")  # 呼んだ側と同じ置き場（計画のファイルがそこにある）
        for bad in ("GIT_EDITOR", "AI_AGENT", "SHLVL", "PWD", "KITTY_PID", "CLAUDECODE", "CLAUDE_PID",
                    "CLAUDE_WAIT_CLAUDE"):
            self.assertNotIn(bad, got)
        self.assertEqual(got["CLAUDE_WAIT_INTERVAL"], "2")  # kitty 本体に元からある claude-wait の設定は残す
        self.assertEqual(got["CLAUDE_ROSTER_DIR"], "/r")

    def test_detach_methods(self):
        has = lambda n: "/usr/bin/" + n  # noqa: E731
        none = lambda n: None  # noqa: E731
        self.assertEqual(RB.detach_methods("linux", has), [("systemd-run", "/usr/bin/systemd-run"), ("double-fork", None)])
        self.assertEqual(RB.detach_methods("linux", none), [("double-fork", None)])
        # macOS: systemd-run があっても使わない（launchd の世界。二重 fork で kitty の終わりを生き延びる）
        self.assertEqual(RB.detach_methods("darwin", has), [("double-fork", None)])
        self.assertEqual(RB.detach_methods("win32", none), [])
        self.assertEqual(RB.detach_methods("linux", has, "none"), [])
        self.assertEqual(RB.detach_methods("linux", none, "systemd-run"), [])
        self.assertEqual(RB.detach_methods("darwin", has, "double-fork"), [("double-fork", None)])
        argv = RB.systemd_argv("/usr/bin/systemd-run", "u1", ["python3", "x"])
        self.assertEqual(argv[:5], ["/usr/bin/systemd-run", "--user", "--scope", "--quiet", "--collect"])
        self.assertEqual(argv[-3:], ["--", "python3", "x"])

    def test_caller_pid(self):
        self.assertEqual(RB.caller_pid([30, 20, 10], {20, 10}), 20)
        self.assertEqual(RB.caller_pid([30], {20}, hint=20), 20)
        self.assertIsNone(RB.caller_pid([30], {20}, hint=99))
        self.assertIsNone(RB.caller_pid([], set()))

    def test_busy_reason(self):
        run = {"state": "running"}
        self.assertIsNone(RB.busy_reason("a", {"state": "shell"}, None, ""))
        self.assertIsNone(RB.busy_reason("a", {"state": "waiting"}, None, ""))
        self.assertIsNone(RB.busy_reason("a", run, {"status": "idle"}, "done"))
        self.assertIn("idle か分からない", RB.busy_reason("a", run, None, ""))
        self.assertIn("status=busy", RB.busy_reason("a", run, {"status": "busy"}, ""))
        self.assertIn("claude-roster status", RB.busy_reason("a", run, {"status": "shell"}, ""))
        self.assertIn("claude-state=running", RB.busy_reason("a", run, {"status": "idle"}, "running"))
        # 待受中（waiting）は、本体もサブエージェントも動いていないときだけ止めてよい（restart・fork と同じ規則。
        # lib/roster.py の wait_refusal）
        idle_wait = {"state": "waiting", "waits": {"manual": {"kind": "manual"}}, "main": False, "agents": {}}
        with_agent = dict(idle_wait, agents={"ag1": {"end": None}})
        self.assertIsNone(RB.busy_reason("a", run, {"status": "idle"}, "waiting", idle_wait))
        self.assertIn("サブエージェント", RB.busy_reason("a", run, {"status": "idle"}, "waiting", with_agent))
        self.assertIn("サブエージェント", RB.busy_reason("a", run, {"status": "idle"}, "waiting", dict(idle_wait, main=True)))
        self.assertIn("サブエージェント", RB.busy_reason("a", run, {"status": "idle"}, "waiting", None))  # 記録が読めない
        self.assertTrue(RB.stop_ok("waiting", dict(with_agent, agents={"ag1": {"end": 5}})))  # 終わったサブエージェント
        self.assertFalse(RB.stop_ok("working", None))
        self.assertIn("claude-state=working", RB.busy_reason("a", run, {"status": "idle"}, "working"))
        # 判断待ちだけの待受中は止めてよい（resume で戻る）。tag login・許可の確認・問いの途中は断る
        pend = dict(idle_wait, waits={}, pending={"items": ["A か B か"], "at": 1, "stale": False})
        self.assertIsNone(RB.busy_reason("a", run, {"status": "idle"}, "waiting", pend))
        login = dict(idle_wait, waits={"manual:login": {"kind": "manual", "at": 1, "hold": True, "expires": 9e9}})
        self.assertIn("名前つきの待ち（login）", RB.busy_reason("a", run, {"status": "idle"}, "waiting", login))
        self.assertFalse(RB.stop_ok("waiting", login))
        perm = dict(idle_wait, waits={"perm:main:x": {"kind": "permission", "at": 1}})
        self.assertIn("許可の確認", RB.busy_reason("a", run, {"status": "idle"}, "waiting", perm))
        ask = dict(idle_wait, waits={"ask:t": {"kind": "ask", "at": 1}})
        self.assertIn("AskUserQuestion", RB.busy_reason("a", run, {"status": "idle"}, "waiting", ask))
        # status が idle でなければ、待受中でも断る
        self.assertIn("status=busy", RB.busy_reason("a", run, {"status": "busy"}, "waiting", idle_wait))

    def test_notify_is_silent_and_says_how_to_restore(self):
        which = lambda n: "/bin/" + n  # noqa: E731
        body = RB.failure_text("失敗した", "/run/x.log")
        self.assertIn("claude-roster restore", body)
        self.assertIn("/run/x.log", body)
        lin = RB.notify_argv("linux", "t", body, which)
        self.assertEqual(lin[0], "/bin/notify-send")
        self.assertIn("--hint=boolean:suppress-sound:true", lin)
        self.assertEqual(lin[-1], body)
        mac = RB.notify_argv("darwin", "t", 'say "hi" \\ ok', which)
        self.assertEqual(mac[:2], ["/bin/osascript", "-e"])
        self.assertIn('display notification "say \\"hi\\" \\\\ ok" with title "t"', mac[2])
        self.assertNotIn("sound name", mac[2])  # 音なし
        self.assertIsNone(RB.notify_argv("linux", "t", "b", lambda n: None))
        self.assertIsNone(RB.notify_argv("darwin", "t", "b", lambda n: None))

    def test_check_restored(self):
        rost = {"sessions": {"a": {"session_id": SID_A}, "b": {"session_id": SID_B}, "c": {"session_id": None},
                             "d": {"session_id": SID_D}}}
        panes = {"a": {"session_id": None, "wait_id": SID_A}, "b": {"session_id": SID_C, "wait_id": None},
                 "c": {"session_id": None, "wait_id": None}}
        ok, bad, layout = RB.check_restored(rost, ["a", "b", "c", "d"], panes, [["a"]], [["a"]])
        self.assertEqual(ok, ["a", "c"])
        self.assertEqual([r for r, _ in bad], ["b", "d"])
        self.assertIn("会話の ID が違う", bad[0][1])
        self.assertIsNone(layout)
        self.assertIn("段組みが違う", RB.check_restored(rost, [], {}, [["b"], ["a"]], [["a", "b"]])[2])
        text = RB.result_text(ok, bad, None, "/l")
        self.assertIn("戻った 2/4 人", text)
        self.assertIn("戻らなかった: b（", text)
        self.assertIn("やめた", RB.result_text([], [], None, "/l", aborted="x"))

    def test_kitty_quit_only_same_process(self):
        self.assertTrue(RB.kitty_quit_ok("5", "5"))
        self.assertFalse(RB.kitty_quit_ok("5", "6"))   # pid が別のプロセスに使われた
        self.assertFalse(RB.kitty_quit_ok("5", None))  # もういない

    def test_plan_lines(self):
        rost = {"left": "lead", "tabs": [{"title": "main", "roles": ["lead", "a"], "rows": [["a"]]},
                                         {"title": "standby", "roles": ["s", "x"]}],
                "sessions": {"lead": {}, "a": {}, "s": {"sleeping": True}, "x": {"absent_since": 1}}}
        lines = RB.plan_lines("unix:/k", 7, [("a", SID_A, 11), ("lead", SID_L, 10)], rost, ["lead", "a"],
                              [("s", "寝かせてある"), ("x", "保存の前からペインが無かった")], [["a"]],
                              [(9, None, SID_C, 12)], "lead", "systemd-run", ["a"])
        text = "\n".join(lines)
        self.assertIn("pid 7", text)
        self.assertIn("lead: aaaaaaaa pid 10（呼んだ本人。このターンが終わってから）（統括）", text)
        self.assertIn("[main] lead, a  段組み a", text)
        self.assertIn("寝たまま: s", text)
        self.assertIn("戻さない: x: 保存の前から", text)
        self.assertIn(f"claude --resume {SID_C}", text)
        self.assertIn("スクロールバック", text)
        self.assertIn("切り離し: systemd-run", text)
        self.assertIn("セッションが付けた待ち（claude-state waiting）は戻らない（会話と判断待ちの一覧は戻る）: a", text)

    def closing(self, windows, rostered=("a",), overlays=()):
        """windows を 1 つのタブに並べたときの (名簿に載らない claude, 閉じるターミナル, その計画の行)。"""
        from roster import pane_session
        args = ([{"tabs": [{"windows": windows}]}], set(rostered), lambda w: pane_session(w, {}, {}), lambda tab: set(overlays))
        terms = RB.closing_terminals(*args)
        return RB.unrostered_claudes(*args), terms, [x for x in self.plan(terminals=terms) if "閉じるターミナル" in x]

    def plan(self, **kw):
        rost = {"left": "lead", "tabs": [], "sessions": {}}
        return RB.plan_lines("unix:/k", 7, [], rost, [], [], None, [(9, None, SID_C, 12)], None, "double-fork", **kw)

    def test_closing_terminals_line(self):
        two = [win(24, None, [proc(1, "/usr/bin/sleep", "--token=secret")]), win(31, None, [proc(2, "-bash")])]
        self.assertEqual(self.closing(two)[2], ["閉じるターミナル（戻さない）: 2 つ（window 24 sleep、window 31 bash）"])
        self.assertEqual(self.closing(two[:1])[2], ["閉じるターミナル（戻さない）: 1 つ（window 24 sleep）"])
        # 名簿に載らない claude の行の次に出る
        lines = self.plan(terminals=self.closing(two)[1])
        at = next(i for i, x in enumerate(lines) if "名簿に載らない claude" in x)
        self.assertTrue(lines[at + 1].startswith("閉じるターミナル"))

    def test_closing_terminals_zero_is_silent(self):
        self.assertEqual(self.closing([win(1, "a", [proc(1, "bash")])])[1:], ([], []))
        self.assertEqual(self.plan(terminals=[]), self.plan())

    def test_closing_terminals_program_names(self):
        def names(*procs):
            return self.closing([win(5, None, list(procs))])[1][0][2]
        # cmdline を 1 つの長い文字列に書き換えるプロセスでも、引数は出さない
        self.assertEqual(names(proc(1, "/opt/x/worker --password=/run/secret")), ["worker"])
        self.assertEqual(names(proc(1, "worker:\tsecret")), ["worker:"])
        self.assertEqual(names(proc(1, "-/bin/zsh")), ["zsh"])
        # 前面が 2 つ以上なら、重複を除いて全部
        self.assertEqual(names(proc(1, "make"), proc(2, "/bin/sh", "-c", "secret"), proc(3, "sh")), ["make", "sh"])
        # 名前が読めなければ番号だけ
        for procs in ([], [proc(1)], [proc(1, "")], [proc(1, " secret")], [proc(1, "-")], [{"pid": 1, "cmdline": None}]):
            self.assertEqual(self.closing([win(5, None, procs)])[2], ["閉じるターミナル（戻さない）: 1 つ（window 5）"], procs)
        self.assertEqual(self.closing([dict(win(5, None, []), foreground_processes=None)])[1], [(5, None, [])])
        self.assertEqual(self.closing([win(5, None, [proc(1, "make"), proc(2, "sh")])])[2],
                         ["閉じるターミナル（戻さない）: 1 つ（window 5 make・sh）"])

    def test_closing_terminals_drops_unprintable(self):
        # 名前はプロセスが書き換えられる: 端末を操作する文字や、print で落ちるサロゲート文字を出さない
        for argv0, line in (("/x/\x1b[31mvim\x07", "window 5 [31mvim"), ("/x/v\udce3im", "window 5 vim"),
                            ("\x1b-bash", "window 5 bash"), ("\x1b\udce3", "window 5")):
            got = self.closing([win(5, None, [proc(1, argv0)])])[2]
            self.assertEqual(got, [f"閉じるターミナル（戻さない）: 1 つ（{line}）"], ascii(argv0))
            got[0].encode("utf-8")
        # 落とした結果が同じ名前なら 1 つにまとめる
        self.assertEqual(self.closing([win(5, None, [proc(1, "vim"), proc(2, "vim\x07")])])[1], [(5, None, ["vim"])])

    def test_closing_terminals_what_counts(self):
        ws = [win(1, "a", [proc(1, "bash")]),                                             # 名簿に載っている（claude の終わった担当）
              win(2, None, [proc(2, "claude", "--resume", SID_C)]),                       # 名簿に載らない claude の行に出る
              win(3, None, [proc(3, "kitten", "icat")]),                                  # overlay
              win(4, "scratch", [proc(4, "vim", "/secret")]),                             # 名簿に入れない role（roster.ignore など）
              win(5, None, [proc(5, "python3", "/x/claude-wait", "x", SID_D)])]           # まだ claude を開いていない claude-wait
        claudes, terms, lines = self.closing(ws, overlays={3})
        self.assertEqual([c[0] for c in claudes], [2])
        self.assertEqual(terms, [(4, "scratch", ["vim"]), (5, None, ["python3"])])
        self.assertEqual(lines, ["閉じるターミナル（戻さない）: 2 つ（window 4（role scratch） vim、window 5 python3）"])


def load_roster_bin(modname):
    loader = importlib.machinery.SourceFileLoader(modname, str(ROOT / "bin/claude-roster"))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(mod)
    return mod


class CheckMaxRows(unittest.TestCase):
    """reboot のあとの照らし合わせ: view.max_rows で切り直した段組みと比べる（偽の kitty の読み取りを差し替える）。"""

    def setUp(self):
        self.b = load_roster_bin("claude_roster_check_max_rows")
        self.rost = {"left": "lead", "tabs": [{"title": "main", "roles": ["lead", "a", "b", "c"], "rows": [["a"], ["b"], ["c"]]}],
                     "sessions": {r: {"session_id": None} for r in ("lead", "a", "b", "c")}}

    def check(self, appeared, rows_now, max_rows, arranged=None):
        b = self.b
        b.kitties = lambda skip=(): ([("sock", [])], [])
        b.roles_in = lambda data: set(appeared)
        b.reboot_panes = lambda data: ([{"role": r, "ps": {}} for r in appeared], None)
        b._current_roster = lambda data, left, conf: {"tabs": [{"title": "main", "rows": rows_now}]}
        b.conf_for_check = lambda: {}
        view = {"pinned": [], "max_rows": max_rows}
        expect, _, _ = b.reboot_expect(self.rost, {}, [], max_rows)
        return b.RebootWorker.check(None, self.rost, expect, self.rost["tabs"][0], view, set(), arranged)

    def test_cut_rows_match(self):
        ok, bad, layout = self.check(["lead", "a", "b", "c"], [["a", "b"], ["c"]], 2)
        self.assertEqual((sorted(ok), bad, layout), (["a", "b", "c", "lead"], [], None))
        # 名簿の 3 段のままなら違う（claude-view rows が 2 段にするはず）
        self.assertIn("段組みが違う", self.check(["lead", "a", "b", "c"], [["a"], ["b"], ["c"]], 2)[2])
        # 上限なしなら名簿の 3 段と比べる（前と同じ）
        self.assertIsNone(self.check(["lead", "a", "b", "c"], [["a"], ["b"], ["c"]], None)[2])

    def test_missing_role_is_not_a_layout_difference(self):
        # b がペインごと現れなかった: 開いた集合で切り直した a,b/c から b を抜いた a/c と比べる（切り直さない）
        ok, bad, layout = self.check(["lead", "a", "c"], [["a"], ["c"]], 2)
        self.assertEqual([r for r, _ in bad], ["b"])
        self.assertIsNone(layout)
        self.assertEqual(self.b.reboot_expect(self.rost, {}, [], 2)[2], [["a", "b"], ["c"]])
        # 4 段の名簿: 開いた a,b/c,d から b を抜くと a/c,d。現れた役割で切り直す（a,c/d）と、名簿どおりなのに違うと出る
        self.rost["tabs"][0].update(roles=["lead", "a", "b", "c", "d"], rows=[["a"], ["b"], ["c"], ["d"]])
        self.rost["sessions"]["d"] = {"session_id": None}
        ok, bad, layout = self.check(["lead", "a", "c", "d"], [["a"], ["c", "d"]], 2)
        self.assertEqual(([r for r, _ in bad], layout), (["b"], None))
        self.assertIn("段組みが違う", self.check(["lead", "a", "c", "d"], [["a", "c"], ["d"]], 2)[2])
        # b を restore が開かなかった（動いていて二重に開かない）: 並べた a,c,d で切り直した a,c/d と比べる
        ok, bad, layout = self.check(["lead", "a", "c", "d"], [["a", "c"], ["d"]], 2, arranged={"lead", "a", "c", "d"})
        self.assertEqual(([r for r, _ in bad], layout), (["b"], None))

    def worker(self, attempts, appeared, rows_now, max_rows=2):
        """restore_and_check の試し直しのループを、restore と kitty の読み取りを差し替えて通す。

        attempts: 回ごとに (arranged か None, launch, skipped, 止まるか)。"""
        b = self.b
        b.kitties = lambda skip=(): ([("sock", [])], [])
        b.roles_in = lambda data: set(appeared)
        b.reboot_panes = lambda data: ([{"role": r, "ps": {}} for r in appeared], None)
        b._current_roster = lambda data, left, conf: {"tabs": [{"title": "main", "rows": rows_now}]}
        b.conf_for_check = lambda: {}
        b.envf = lambda name, default: 0
        # 待ちを飛ばす（time モジュールそのものは変えず、この写しの名前だけを差し替える）
        b.time = types.SimpleNamespace(**{k: getattr(time, k) for k in dir(time) if not k.startswith("_")})
        b.time.sleep = lambda s: None
        calls = []

        def fake_restore(ns, view, conf, rost):
            arranged, launch, skipped, fail = attempts[len(calls)]
            calls.append(ns.roles)
            ns.launched = ns.launched or len(calls) == 1
            if arranged is not None:
                ns.arranged = set(arranged)
            if fail:
                raise SystemExit(1)
            return 0, launch, skipped
        b.restore = fake_restore
        w = b.RebootWorker.__new__(b.RebootWorker)
        out = {}
        for name in ("release_roster_lock", "phase", "test_point", "say", "relay", "desktop"):
            setattr(w, name, lambda *a, **k: None)
        w.finish = lambda res: out.update(res)
        w.wait_new_kitty = lambda exclude, left, expect: "sock"
        w.before_socks, w.log_path = set(), "/log"
        rc = w.restore_and_check({"pinned": [], "max_rows": max_rows}, {}, self.rost)
        return rc, out, calls

    def test_retry_after_launch_keeps_first_arrangement(self):
        # 1 回目が kitty を起動したあとで止まり、2 回目は足すものが無かった: 1 回目のセッションファイルの並び
        # （a,b/c）と比べる。前は開いた集合が空になり「段組みが違う（名簿 無し…）」と誤って出していた
        everyone = ["lead", "a", "b", "c"]
        rc, out, calls = self.worker([(everyone, [], [], True), (None, [], [], False)],
                                     everyone, [["a", "b"], ["c"]])
        self.assertEqual(len(calls), 2)
        self.assertEqual((rc, out["bad"], out["layout"]), (0, [], None))

    def test_retry_uses_last_arrangement(self):
        # 2 回目の restore が、ペインの消えた d を抜いて並べ直した（a,b/c,e）。照らし合わせも同じ集合で切り直す
        self.rost["tabs"][0].update(roles=["lead", "a", "b", "c", "d", "e"], rows=[["a"], ["b"], ["c"], ["d"], ["e"]])
        self.rost["sessions"].update(d={"session_id": None}, e={"session_id": None})
        busy = [("e", "いま動いている")]
        rc, out, calls = self.worker([(["lead", "a", "b", "c", "d"], ["lead", "a", "b", "c", "d"], busy, False),
                                      (["lead", "a", "b", "c", "e"], ["e"], [], False)],
                                     ["lead", "a", "b", "c", "e"], [["a", "b"], ["c", "e"]])
        self.assertEqual(calls, [None, ["e"]])
        self.assertEqual(([r for r, _ in out["bad"]], out["layout"]), (["d"], None))


class LeftoverWait(unittest.TestCase):
    """片付けの信号を送ったあと、終わるのを見届けてから restore へ進む（SIGKILL でも、送った直後はまだ生きて見える）。"""

    def quit(self, dies_after):
        """残った claude（pid 11）と claude-wait（pid 12）が、信号から dies_after 秒で消える。(送った信号, かかった秒, ログ)。"""
        b = load_roster_bin("claude_roster_leftover_wait")
        now, sent, said = [0.0], {}, []
        b.time = types.SimpleNamespace(**{k: getattr(time, k) for k in dir(time) if not k.startswith("_")})
        b.time.monotonic = lambda: now[0]
        b.time.sleep = lambda s: now.__setitem__(0, now[0] + s)
        b.start_time = lambda pid: None if pid == 10 or (pid in sent and now[0] >= sent[pid][1] + dies_after) else "s"
        b.send_signal = lambda pid, sig: sent.__setitem__(pid, (sig, now[0]))
        b.envf = lambda name, default: 0
        w = b.RebootWorker.__new__(b.RebootWorker)
        w.plan = {"kitty_pid": 10, "kitty_start": "s"}
        w.stops = [{"pid": 11, "start": "s", "role": "a", "sid": SID_A, "wid": 2}]
        w.waiters = [("a", 12, "s")]
        w.phase = w.test_point = lambda *a, **k: None
        w.say = said.append
        w.quit_kitty()
        return {p: s for p, (s, _) in sent.items()}, now[0], "\n".join(said)

    def test_waits_until_gone(self):
        sent, took, log = self.quit(1.0)
        self.assertEqual(sent, {11: signal.SIGKILL, 12: signal.SIGTERM})
        self.assertGreaterEqual(took, 1.0)
        self.assertLess(took, 2.0)
        self.assertNotIn("まだ終わらない", log)

    def test_gives_up_and_goes_on(self):
        _, took, log = self.quit(1e9)  # 終わらないものがあっても、止まらずに restore へ進む（restore が試し直す）
        self.assertLess(took, 6.0)
        self.assertIn("まだ終わらない: a pid 11, a pid 12", log)


class MacNotify(unittest.TestCase):
    """作業プロセスのデスクトップの通知: macOS は osascript、Linux は notify-send、1 回の reboot に 1 つだけ。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        (self.d / "bin").mkdir()
        for name in ("osascript", "notify-send"):
            f = self.d / "bin" / name
            f.write_text(FAKE_LOGGER)
            f.chmod(0o755)
        self.mod = load_roster_bin("claude_roster_reboot_mac")

    def tearDown(self):
        self.tmp.cleanup()

    @contextlib.contextmanager
    def env(self, platform):
        old = (P.PLATFORM, os.environ.get("PATH"), os.environ.get("FAKE_LOGDIR"))
        P.PLATFORM = platform
        os.environ["PATH"] = f"{self.d / 'bin'}:/usr/bin:/bin"
        os.environ["FAKE_LOGDIR"] = str(self.d)
        try:
            yield
        finally:
            P.PLATFORM = old[0]
            os.environ["PATH"] = old[1]
            if old[2] is None:
                os.environ.pop("FAKE_LOGDIR", None)
            else:
                os.environ["FAKE_LOGDIR"] = old[2]

    def worker(self):
        w = self.mod.RebootWorker.__new__(self.mod.RebootWorker)
        w.log_path, w.notified, w.plan = "/run/r.log", False, {}
        w.say = lambda msg: None
        return w

    def test_darwin_uses_osascript_once(self):
        w = self.worker()
        with self.env("darwin"):
            w.desktop("失敗 1")
            w.desktop("失敗 2")
        log = (self.d / "osascript.log").read_text()
        self.assertEqual(log.count("---"), 1)
        self.assertIn("claude-roster restore", log)
        self.assertIn("/run/r.log", log)
        self.assertFalse((self.d / "notify-send.log").exists())

    def test_linux_uses_notify_send(self):
        w = self.worker()
        with self.env("linux"):
            w.desktop("失敗")
        log = (self.d / "notify-send.log").read_text()
        self.assertIn("suppress-sound:true", log)
        self.assertFalse((self.d / "osascript.log").exists())

    def test_no_command_is_quiet(self):
        w = self.worker()
        (self.d / "bin" / "notify-send").unlink()
        with self.env("linux"):
            os.environ["PATH"] = str(self.d / "bin")  # 本物の notify-send も見えないように
            w.desktop("失敗")  # 例外にならない
        self.assertTrue(w.notified)


@unittest.skipUnless(sys.platform.startswith("linux"), "偽の claude が /proc を読む")
class Live(unittest.TestCase):
    """偽の kitty で、予約 → 切り離し → 止める → kitty を終わらせる → restore → 確認 → 知らせる、を通す。"""

    def setUp(self):
        base = os.environ.get("TMPDIR")
        self.tmp = tempfile.TemporaryDirectory(dir=base if base and os.path.isdir(base) else None)
        d = self.d = Path(self.tmp.name)
        for sub in ("sessions", "rt", "bin", "data", "work", "logs"):
            (d / sub).mkdir()
        (d / "rt").chmod(0o700)
        for name, body in (("claude", FAKE_CLAUDE), ("kitten", FAKE_KITTEN), ("launcher", FAKE_LAUNCHER),
                           ("claude-relay", FAKE_LOGGER), ("notify-send", FAKE_LOGGER), ("osascript", FAKE_LOGGER),
                           ("systemd-run", FAKE_SYSTEMD_RUN)):
            (d / "bin" / name).write_text(body)
            (d / "bin" / name).chmod(0o755)
        self.config({})
        self.log = d / "claude.log"
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith(("CLAUDE", "KITTY_")) and k not in ("WINDOWID",)}
        self.env.update(
            PATH=f"{d / 'bin'}:{os.environ.get('PATH', '/usr/bin:/bin')}", HOME=str(d),
            CLAUDE_SESSIONS_DIR=str(d / "sessions"), CLAUDE_PROJECTS_DIR=str(d / "projects"), XDG_RUNTIME_DIR=str(d / "rt"),
            CLAUDE_WAIT_CLAUDE=str(d / "bin/claude"), CLAUDE_WAIT_INTERVAL="0.1", CLAUDE_WAIT_NO_SHELL="1",
            FAKE_CLAUDE_LOG=str(self.log), FAKE_STATUS_FILE=str(d / "status"),
            CLAUDE_KITTY_KITTEN=str(d / "bin/kitten"), FAKE_KITTEN_LOG=str(d / "kitten.log"), FAKE_LS=str(d / "ls.json"),
            FAKE_LAUNCH_SHOWS="1",  # restore が動いている kitty に足したペインも ls に出す（無いと、足しても「ペインが無い」になる）
            CLAUDE_KITTY_CONFIG=str(d / "config.json"), CLAUDE_ROSTER_DIR=str(d / "data"),
            CLAUDE_ROSTER_WAIT_CMD="claude-wait", CLAUDE_ROSTER_LAUNCHER=str(d / "bin/launcher"),
            CLAUDE_ROSTER_RELAY_CMD=str(d / "bin/claude-relay"), FAKE_LOGDIR=str(d / "logs"),
            FAKE_OPENED=str(d / "opened.session"), FAKE_NEW_KITTY=str(d / "new_kitty"),
            CLAUDE_ROSTER_DETACH="double-fork", CLAUDE_ROSTER_SYSTEMD_RUN=str(d / "bin/systemd-run"),
            CLAUDE_ROSTER_REBOOT_POLL="0.1", CLAUDE_ROSTER_REBOOT_GRACE="0", CLAUDE_ROSTER_REBOOT_STOP_TIMEOUT="5",
            CLAUDE_ROSTER_REBOOT_KITTY_TIMEOUT="3", CLAUDE_ROSTER_REBOOT_LEFTOVER_WAIT="2",
            CLAUDE_ROSTER_REBOOT_VERIFY_WAIT="5", CLAUDE_ROSTER_REBOOT_RETRY_DELAY="0.3",
            CLAUDE_ROSTER_REBOOT_CALLER_WAIT="20", CLAUDE_ROSTER_KITTY_WAIT="5",
            CLAUDE_ROSTER_REBOOT_NEW_KITTY_WAIT="6", LANG="C.UTF-8")
        self.procs = []
        self.kitty = None

    def start_kitty(self):
        """偽の kitty。作業プロセスはこの環境を土台にする（/proc/<pid>/environ）ので、試験の環境を決めてから起こす。"""
        kenv = {k: v for k, v in self.env.items() if k not in ("GIT_EDITOR", "AI_AGENT")}  # 試験を動かす側の環境の分
        self.kitty = self.spawn(["sleep", "300"], env=dict(kenv, BASE_FROM_KITTY_MARK="1"))
        self.sock = self.d / "rt" / f"kitty-{self.kitty.pid}"
        self.sock.write_text("")

    def config(self, view):
        # 段の数の上限は明示で外す（名簿の段組みのまま戻す試験のため）。既定の 2 は test_dry_run_plan_cuts_rows_to_max_rows で見る
        (self.d / "config.json").write_text(json.dumps({"view": dict({"left": "lead", "guard": [], "max_rows": None}, **view)}))

    def spawn(self, argv, **kw):
        p = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **kw)
        self.procs.append(p)
        return p

    def tearDown(self):
        # 作業プロセスが残っていれば終わるのを待つ（試験の置き場を消す前に）
        for f in self.d.glob("rt/claude-roster/*.state.json"):
            pid = (json.loads(f.read_text() or "{}") or {}).get("pid")
            deadline = time.monotonic() + 30
            while pid and P.alive(pid) and time.monotonic() < deadline:
                time.sleep(0.1)
        for p in self.procs:
            if p.poll() is None:
                p.kill()
            p.wait()
        for f in [self.d / "new_kitty"] + list((self.d / "sessions").glob("*.json")):
            try:
                os.kill(int(f.read_text().strip()) if f.name == "new_kitty" else int(f.stem), signal.SIGKILL)
            except (OSError, ValueError):
                pass
        kill_sleepers(self.log)
        self.tmp.cleanup()

    def wait_until(self, cond, t=30, what="条件"):
        deadline = time.monotonic() + t
        while time.monotonic() < deadline:
            v = cond()
            if v:
                return v
            time.sleep(0.05)
        self.fail(f"{what} にならない。ログ:\n{self.worker_log()}")

    def worker_log(self):
        return "\n".join(f.read_text() for f in self.d.glob("rt/claude-roster/*.log"))

    def session_json(self, sid):
        for f in (self.d / "sessions").glob("*.json"):
            try:
                js = json.loads(f.read_text())
            except ValueError:
                continue
            if js.get("sessionId") == sid:
                return js
        return None

    def start_wait(self, role, sid, **extra):
        env = dict(self.env, **extra)
        p = subprocess.Popen([sys.executable, str(ROOT / "bin/claude-wait"), role, sid], env=env, cwd=self.d / "work",
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.procs.append(p)
        js = self.wait_until(lambda: self.session_json(sid), what=f"{role} の偽の claude")
        return p, js["pid"]

    def setup_panes(self, status_a="idle", ignore_term_a=False):
        """main: lead・a（claude-wait から開いた claude）、standby: b（シェル）、名簿の外: role の無いペインの claude。
        名簿には寝ている s。lead が呼んだ本人。"""
        (self.d / "status").write_text("idle")
        self.wl, self.fl = self.start_wait("lead", SID_L)
        (self.d / "status").write_text(status_a)
        self.wa, self.fa = self.start_wait("a", SID_A, **({"FAKE_IGNORE_TERM": "1"} if ignore_term_a else {}))
        (self.d / "status").write_text("idle")
        self.stray = self.spawn([str(self.d / "bin/claude"), "--resume", SID_C], env=self.env, cwd=self.d / "work")
        self.wait_until(lambda: self.session_json(SID_C), what="名簿の外の claude")
        main = [win(1, "lead", [proc(self.wl.pid, "python3", "claude-wait", "lead", SID_L),
                                proc(self.fl, "/bin/bash", str(self.d / "bin/claude"), "--resume", SID_L)]),
                win(2, "a", [proc(self.wa.pid, "python3", "claude-wait", "a", SID_A),
                             proc(self.fa, "/bin/bash", str(self.d / "bin/claude"), "--resume", SID_A)])]
        standby = [win(3, "b", [proc(4100001, "bash")], cwd="/b"),
                   win(4, None, [proc(self.stray.pid, "/bin/bash", str(self.d / "bin/claude"), "--resume", SID_C)])]
        tabs = [{"id": 1, "title": "main", "windows": main, "groups": [{"id": 1, "windows": [1]}, {"id": 2, "windows": [2]}],
                 "layout_state": {"class": "Splits", "pairs": {"bias": 0.33, "one": 1, "two": 2}}},
                {"id": 2, "title": "standby", "windows": standby, "groups": [],
                 "layout_state": {"class": "Splits", "pairs": {"one": 3, "two": 4}}}]
        (self.d / "ls.json").write_text(json.dumps([{"id": 1, "wm_class": "kitty-claude", "tabs": tabs}]))
        old = {"version": 1, "saved_at": 1.0, "left": "lead",
               "tabs": [{"title": "main", "roles": ["lead", "a"], "rows": [["a"]]}, {"title": "standby", "roles": ["b", "s"]}],
               "sessions": {"lead": {"session_id": SID_L, "cwd": "/l"}, "a": {"session_id": SID_A, "cwd": "/a"},
                            "b": {"session_id": None, "cwd": "/b"},
                            "s": {"session_id": SID_D, "cwd": "/s", "sleeping": True, "slept_at": 1.0,
                                  "sleep_place": {"tab": "standby"}}}}
        (self.d / "data/roster.json").write_text(json.dumps(old))
        self.env["CLAUDE_PID"] = str(self.fl)  # 呼んだ claude（ふつうは祖先をたどって見つける）
        self.start_kitty()

    def reboot(self, *args, ok=(0,)):
        r = subprocess.run([sys.executable, str(ROOT / "bin/claude-roster"), "reboot", *args], env=self.env,
                           capture_output=True, text=True, timeout=60)
        self.assertIn(r.returncode, ok, r.stdout + r.stderr)
        return r

    def result(self, t=60):
        def done():
            for f in self.d.glob("rt/claude-roster/*.state.json"):
                st = json.loads(f.read_text() or "{}")
                if st.get("phase") == "done":
                    return st["result"]
            return None
        return self.wait_until(done, t=t, what="作業プロセスの終わり")

    def lines(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def logged(self, name):
        f = self.d / "logs" / f"{name}.log"
        return f.read_text() if f.exists() else ""

    # ---- 断る ----

    def test_dry_run_plans_without_touching(self):
        self.setup_panes()
        out = self.reboot("--dry-run").stdout
        self.assertIn(f"pid {self.kitty.pid}", out)
        self.assertIn("lead: aaaaaaaa pid", out)
        self.assertIn("（呼んだ本人。このターンが終わってから）（統括）", out)
        self.assertIn("寝たまま: s", out)
        self.assertIn(f"claude --resume {SID_C}", out)  # 名簿の外の claude は止めるが戻さない
        self.assertIn("[main] lead, a  段組み a", out)
        self.assertIn("[standby] b", out)
        self.assertIn("スクロールバック", out)
        time.sleep(0.3)
        self.assertIsNone(self.kitty.poll())
        self.assertNotIn("term", self.log.read_text())
        self.assertEqual(json.loads((self.d / "data/roster.json").read_text())["saved_at"], 1.0)  # 保存もしない
        self.assertFalse(list(self.d.glob("rt/claude-roster/*.json")))

    def add_terminals(self, *wins, overlay=None):
        """standby に作業用のターミナルを足す。overlay: (重ねた window の id, 重ねた先の id)。"""
        data = json.loads((self.d / "ls.json").read_text())
        tab = data[0]["tabs"][1]
        tab["windows"] += wins
        if overlay:
            tab["layout_state"]["all_windows"] = {"window_groups": [{"id": 9, "window_ids": list(overlay)}]}
        tmp = self.d / "ls.json.tmp"
        tmp.write_text(json.dumps(data))
        os.replace(tmp, self.d / "ls.json")  # reboot が待っている間に読んでも、書きかけを見せない

    def test_dry_run_shows_closing_terminals(self):
        self.setup_panes()
        before = self.reboot("--dry-run").stdout
        self.assertNotIn("閉じるターミナル", before)
        self.add_terminals(win(24, None, [proc(4100024, "/usr/bin/sleep", "987654")]), win(31, None, [proc(4100031, "-bash")]),
                           win(32, None, [proc(4100032, "kitten", "icat")]), overlay=(32, 31))
        out = self.reboot("--dry-run").stdout
        line = "閉じるターミナル（戻さない）: 2 つ（window 24 sleep、window 31 bash）\n"
        self.assertIn(line, out)
        self.assertNotIn("987654", out)
        self.assertEqual(out.replace(line, ""), before)  # ほかの行は変わらない

    def test_dry_run_counts_ignored_role_as_terminal(self):
        self.setup_panes()
        (self.d / "config.json").write_text(json.dumps({"view": {"left": "lead", "guard": []}, "roster": {"ignore": ["scratch"]}}))
        self.add_terminals(win(24, "scratch", [proc(4100024, "vim")]))
        self.assertIn("閉じるターミナル（戻さない）: 1 つ（window 24（role scratch） vim）", self.reboot("--dry-run").stdout)

    def test_reboot_shows_closing_terminals_and_plan_file_is_unchanged(self):
        self.setup_panes()
        self.add_terminals(win(24, None, [proc(4100024, "/usr/bin/sleep", "987654")]))
        out = self.reboot().stdout
        self.assertIn("閉じるターミナル（戻さない）: 1 つ（window 24 sleep）", out)
        self.assertIn("予約した", out)
        res = self.result()
        self.assertEqual(sorted(res["ok"]), ["a", "b", "lead"], self.worker_log())
        plan = next(f for f in self.d.glob("rt/claude-roster/reboot-*.json") if f.name.count(".") == 1)
        js = json.loads(plan.read_text())
        self.assertEqual(sorted(js), sorted(["version", "created", "socket", "kitty_pid", "kitty_start", "roster", "left", "caller",
                                             "wait", "force", "allow_bg", "config_dirs", "notify", "state", "log"]))
        self.assertEqual(sorted(js["roster"]["sessions"]), ["a", "b", "lead", "s"])

    def test_terminal_opened_while_waiting_is_counted(self):
        self.setup_panes(status_a="busy")
        p = subprocess.Popen([sys.executable, str(ROOT / "bin/claude-roster"), "reboot", "--wait", "30"], text=True,
                             env=dict(self.env, PYTHONUNBUFFERED="1"), stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        self.procs.append(p)
        first = p.stdout.readline()
        self.assertIn("最大 30 秒待つ", first)
        self.add_terminals(win(24, None, [proc(4100024, "sleep", "987654")]))
        # 足したあとの ls を読ませてから idle にする（先に idle になると、足す前の ls のまま進みうる）
        calls = lambda: (self.d / "kitten.log").read_text().count('["ls"')  # noqa: E731
        n = calls()
        self.wait_until(lambda: calls() > n, what="待っている間の ls")
        f = self.d / "sessions" / f"{self.fa}.json"
        js = json.loads(f.read_text())
        tmp = self.d / "a.json.tmp"
        tmp.write_text(json.dumps(dict(js, status="idle")))
        os.replace(tmp, f)
        out = p.communicate(timeout=60)[0]
        self.assertEqual(p.returncode, 0, out)
        self.assertIn("閉じるターミナル（戻さない）: 1 つ（window 24 sleep）", out)
        self.result()

    def test_dry_run_plan_cuts_rows_to_max_rows(self):
        # 統括のタブが 3 段（a / x / y）で、view.max_rows が 2: 計画の段組みは restore が開く 2 段で出す
        self.setup_panes()
        data = json.loads((self.d / "ls.json").read_text())
        main = data[0]["tabs"][0]
        main["windows"] += [win(5, "x", [proc(4100005, "bash")], cwd="/x"), win(6, "y", [proc(4100006, "bash")], cwd="/y")]
        main["groups"] += [{"id": 5, "windows": [5]}, {"id": 6, "windows": [6]}]
        main["layout_state"]["pairs"] = {"bias": 0.33, "one": 1, "two": {"horizontal": False, "one": 2,
                                                                         "two": {"horizontal": False, "one": 5, "two": 6}}}
        (self.d / "ls.json").write_text(json.dumps(data))
        self.assertIn("段組み a / x / y", self.reboot("--dry-run").stdout)
        self.config({"max_rows": 2})
        out = self.reboot("--dry-run").stdout
        self.assertIn("段組み a,x / y", out)
        # 書かなければ既定の 2
        (self.d / "config.json").write_text(json.dumps({"view": {"left": "lead", "guard": []}}))
        self.assertIn("段組み a,x / y", self.reboot("--dry-run").stdout)
        self.assertIsNone(self.kitty.poll())

    def test_refuses_when_someone_is_busy(self):
        self.setup_panes(status_a="busy")
        r = self.reboot(ok=(3,))
        self.assertIn("idle でない claude がいる", r.stderr)
        self.assertIn("a: idle でない（status=busy）", r.stderr)
        self.assertNotIn("lead", r.stderr.split("\n", 1)[1])  # 呼んだ本人はターンの途中なので数えない
        r = self.reboot("--wait", "1", ok=(3,))
        self.assertIn("最大 1 秒待つ", r.stdout)
        self.assertIsNone(self.kitty.poll())
        self.assertNotIn("term", self.log.read_text())

    def test_refuses_guard_lock_and_no_detach(self):
        self.setup_panes()
        token = f"guardtoken{os.getpid()}x"
        self.spawn([sys.executable, "-c", "import time; time.sleep(60)", token])
        self.config({"guard": [token]})
        self.assertIn("保護するプロセス", self.reboot(ok=(2,)).stderr)
        self.config({})
        import fcntl
        (self.d / "rt/claude-roster").mkdir(mode=0o700, exist_ok=True)
        with open(self.d / "rt/claude-roster/reboot.lock", "w") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            self.assertIn("進行中", self.reboot(ok=(3,)).stderr)
        self.env["CLAUDE_ROSTER_DETACH"] = "none"
        self.assertIn("切り離して動かす手段が無い", self.reboot(ok=(3,)).stderr)
        self.assertIsNone(self.kitty.poll())
        self.assertNotIn("term", self.log.read_text())

    def test_refuses_without_lead_pane_and_kitty(self):
        self.setup_panes()
        data = json.loads((self.d / "ls.json").read_text())
        data[0]["tabs"][0]["windows"] = data[0]["tabs"][0]["windows"][1:]
        (self.d / "ls.json").write_text(json.dumps(data))
        self.assertIn("統括 lead のペインが kitty に無い", self.reboot(ok=(3,)).stderr)
        self.sock.unlink()
        self.assertIn("対象の kitty が無い", self.reboot(ok=(1,)).stderr)

    # ---- 通しで ----

    def test_full_reboot(self):
        self.setup_panes()
        out = self.reboot().stdout
        self.assertIn("予約した（double-fork）。このターンが終わったら始まる", out)
        res = self.result()
        self.assertEqual(sorted(res["ok"]), ["a", "b", "lead"], self.worker_log())
        self.assertEqual(res["bad"], [])
        self.assertIsNone(res["layout"])
        # 止める: 全員に SIGTERM（呼んだ本人は最後）、会話記録が書き終わるのを待ってから kitty を終わらせる
        terms = [x for x in self.lines() if x.startswith("term")]
        self.assertEqual(sorted(terms), sorted([f"term {SID_L}", f"term {SID_A}", f"term {SID_C}"]))
        log = self.worker_log()
        order = [line for line in log.splitlines() if "SIGTERM:" in line]
        self.assertIn("lead", order[-1])
        self.assertLess(log.index("段階: stopping"), log.index("段階: quitting-kitty"))
        self.assertLess(log.index("段階: quitting-kitty"), log.index("段階: restoring"))
        self.assertLess(log.index("段階: restoring"), log.index("段階: checking\n"))
        self.wait_until(lambda: self.kitty.poll() is not None, what="古い kitty の終わり")
        # claude-wait は「終わる」の指示を読んで、開き直さずに終わる
        self.assertIsNotNone(self.wl.wait(timeout=10))
        self.assertIsNotNone(self.wa.wait(timeout=10))
        self.assertEqual(len([x for x in self.lines() if x.startswith("start")]), 3)
        self.assertFalse(list((self.d / "rt/claude-wait").glob("*.next")))
        # 名簿から起動し直す（寝ている s は寝たまま、名簿の外の claude は戻さない）
        opened = (self.d / "opened.session").read_text()
        self.assertIn(f"claude-wait lead {SID_L}", opened)
        self.assertIn(f"claude-wait a {SID_A}", opened)
        self.assertIn("role=b", opened)
        self.assertNotIn(SID_D, opened)
        self.assertNotIn(SID_C, opened)
        saved = json.loads((self.d / "data/roster.json").read_text())
        self.assertTrue(saved["sessions"]["s"]["sleeping"])
        self.assertNotEqual(saved["saved_at"], 1.0)
        # 知らせる: 呼んだ本人（= 統括）に 1 通。成功ならデスクトップの通知は出さない
        relay = self.logged("claude-relay")
        self.assertEqual(relay.count("send local/lead -"), 1)
        self.assertIn("戻った 3/3 人", relay)
        self.assertIn("配置: 名簿どおり", relay)
        self.assertEqual(self.logged("notify-send"), "")

    def test_stubborn_claude_is_killed_after_kitty(self):
        self.setup_panes(ignore_term_a=True)
        self.reboot()
        res = self.result()
        self.assertEqual(sorted(res["ok"]), ["a", "b", "lead"], self.worker_log())
        log = self.worker_log()
        self.assertIn("止まらなかった（kitty を終わらせたあとで片付ける）: a", log)
        self.assertIn("SIGKILL（残った claude）: a", log)
        self.assertLess(log.index("段階: quitting-kitty"), log.index("SIGKILL（残った claude）"))
        self.assertNotIn("もう一度開く", log)  # 片付けたものが終わるのを待ってから開くので、試し直しは要らない

    def test_role_seen_running_is_opened_on_retry(self):
        # 1 回目の restore で a がまだ動いていると見えた: 起動した kitty に、もう一度の restore で足して並べ直す
        h = self.d / "bin/linger"
        h.write_text(FAKE_LINGER)
        h.chmod(0o755)
        self.env["CLAUDE_ROSTER_REBOOT_TEST_HOOK"] = str(h)
        (self.d / "logs/hook.sid").write_text(SID_A)
        self.setup_panes()
        self.reboot()
        res = self.result()
        log = self.worker_log()
        self.assertIn("まだ動いていると見えた役割をもう一度開く（0 秒後）: a", log)
        self.assertNotIn(f"claude-wait a {SID_A}", (self.d / "opened.session").read_text())  # 1 回目では開いていない
        self.assertEqual(sorted(res["ok"]), ["a", "b", "lead"], log)
        self.assertEqual((res["bad"], res["layout"]), ([], None), log)
        self.assertEqual(self.logged("launcher").count("1"), 1)  # kitty の起動は 1 回だけ
        calls = [json.loads(x) for x in (self.d / "kitten.log").read_text().splitlines()]
        self.assertEqual([c[c.index("--var") + 1] for c in calls if c[0] == "launch"], ["role=a"])

    def test_restore_failure_notifies_once_with_manual_steps(self):
        self.env["FAKE_LAUNCH_FAIL"] = "1"
        self.setup_panes()
        self.reboot()
        res = self.result(t=90)
        self.assertEqual(res["ok"], [])
        self.assertEqual(sorted(r for r, _ in res["bad"]), ["a", "b", "lead"])
        self.assertEqual(self.worker_log().count("restore が止まった"), 1)
        self.assertIn("もう 1 つは起動しない", self.worker_log())
        self.assertEqual(self.logged("launcher").count("1"), 1)  # kitty の起動は 1 回だけ
        note = self.logged("notify-send")
        self.assertEqual(note.count("---"), 1)  # 音なしで 1 つだけ
        self.assertIn("suppress-sound:true", note)
        self.assertIn("手で戻す: 端末で claude-roster restore", note)
        self.assertIn(".log", note)
        self.assertIn("戻った 0/3 人", self.logged("claude-relay"))

    def test_caller_never_idle_aborts_before_stopping_with_systemd_run(self):
        self.setup_panes()
        self.env.pop("CLAUDE_ROSTER_DETACH")
        self.env["CLAUDE_ROSTER_REBOOT_CALLER_WAIT"] = "1"
        f = self.d / "sessions" / f"{self.fl}.json"
        f.write_text(json.dumps(dict(json.loads(f.read_text()), status="busy")))  # 呼んだ本人のターンが終わらない
        out = self.reboot().stdout
        self.assertIn("予約した（systemd-run）", out)
        res = self.result()
        self.assertIn("ターンを終えない", res["aborted"])
        sd = self.logged("systemd-run")
        self.assertIn("--user --scope --quiet --collect --unit=claude-roster-reboot-", sd)
        self.assertIsNone(self.kitty.poll())  # kitty には何もしない
        self.assertNotIn("term", self.log.read_text())
        self.assertIn("やめた", self.logged("claude-relay"))
        self.assertIn("claude-roster restore", self.logged("notify-send"))

    def test_systemd_run_failure_falls_back_to_double_fork(self):
        self.env["FAKE_SD_FAIL"] = "1"
        self.setup_panes()
        self.env.pop("CLAUDE_ROSTER_DETACH")
        self.env["CLAUDE_ROSTER_REBOOT_CALLER_WAIT"] = "1"
        f = self.d / "sessions" / f"{self.fl}.json"
        f.write_text(json.dumps(dict(json.loads(f.read_text()), status="busy")))
        out = self.reboot().stdout
        self.assertIn("予約した（double-fork）", out)
        self.assertIn("--scope", self.logged("systemd-run"))
        self.result()

    def test_worker_env_is_based_on_kitty(self):
        # 作業プロセス（と、そこから起動する kitty）の環境は、いまの kitty 本体の環境が土台。呼んだ claude の
        # Bash の環境（GIT_EDITOR=true など）も、CLAUDE_*・KITTY_* も渡さない
        self.env["CLAUDE_ROSTER_LAUNCHER"] = str(self.d / "bin/launcher2")
        (self.d / "bin/launcher2").write_text(
            f"#!/bin/sh\nenv > {self.d / 'launcher.env'}\nexec {self.d / 'bin/launcher'} \"$@\"\n")
        (self.d / "bin/launcher2").chmod(0o755)
        self.setup_panes()
        self.env.update(CLAUDECODE="1", CLAUDE_CODE_SESSION_ID="x", KITTY_WINDOW_ID="3", GIT_EDITOR="true",
                        AI_AGENT="claude", CLAUDE_ROSTER_REBOOT_VERIFY_WAIT="4")
        self.reboot()
        self.result()
        names = {line.split("=", 1)[0] for line in (self.d / "launcher.env").read_text().splitlines()}
        for bad in ("CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CLAUDE_PID", "KITTY_WINDOW_ID", "GIT_EDITOR", "AI_AGENT"):
            self.assertNotIn(bad, names)
        self.assertIn("BASE_FROM_KITTY_MARK", names)      # kitty 本体の環境から
        self.assertIn("CLAUDE_ROSTER_DIR", names)    # 呼んだ側の claude-kitty の設定
        self.assertIn("4", [l.split("=", 1)[1] for l in (self.d / "launcher.env").read_text().splitlines()
                            if l.startswith("CLAUDE_ROSTER_REBOOT_VERIFY_WAIT=")])

    # ---- 例外の道 ----

    def hook(self, at, rc=0, busy=None):
        h = self.d / "bin/hook"
        h.write_text(FAKE_HOOK)
        h.chmod(0o755)
        self.env["CLAUDE_ROSTER_REBOOT_TEST_HOOK"] = str(h)
        (self.d / "logs/hook.at").write_text(at)
        (self.d / "logs/hook.rc").write_text(str(rc))
        (self.d / "logs/hook.busy").write_text(busy or "")

    def assert_locks_free(self):
        import fcntl
        for f in (self.d / "data/.lock", self.d / "rt/claude-roster/reboot.lock"):
            with open(f, "a") as fh:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)  # 取れなければ BlockingIOError

    def assert_untouched(self):
        time.sleep(0.3)
        self.assertIsNone(self.kitty.poll())
        self.assertNotIn("term", self.log.read_text())

    def test_failure_before_stop_aborts(self):
        for rc, what in ((10, "TestFault"), (11, "終了コード 1")):
            with self.subTest(rc=rc):
                for f in self.d.glob("rt/claude-roster/*"):
                    f.unlink()
                for f in self.d.glob("logs/*"):
                    f.unlink()
                self.hook("after-lock", rc)
                if self.kitty is None:
                    self.setup_panes()
                self.reboot()
                res = self.result()
                self.assertIn("止める前に失敗した", res["aborted"])
                self.assertIn(what, res["aborted"])
                self.assert_untouched()
                self.assertEqual(self.logged("notify-send").count("---"), 1)
                self.assertIn("やめた", self.logged("claude-relay"))
                self.assertFalse(list((self.d / "rt/claude-wait").glob("*.next")))
                self.assert_locks_free()   # 名簿のロックも reboot のロックも放してある

    def test_failure_after_term_still_quits_and_restores(self):
        self.hook("after-term", 10)
        self.setup_panes()
        self.reboot()
        res = self.result()
        self.assertIn("TestFault", res["failed"])
        self.assertEqual(sorted(res["ok"]), ["a", "b", "lead"], self.worker_log())
        self.wait_until(lambda: self.kitty.poll() is not None, what="古い kitty の終わり")
        note = self.logged("notify-send")
        self.assertEqual(note.count("---"), 1)
        self.assertIn("途中で失敗", note)
        self.assertIn("途中で失敗した", self.logged("claude-relay"))
        self.assert_locks_free()

    def test_restore_exception_is_retried(self):
        self.hook("restore-1", 12)
        self.setup_panes()
        self.reboot()
        res = self.result()
        self.assertEqual(sorted(res["ok"]), ["a", "b", "lead"], self.worker_log())
        self.assertIn("restore が止まった（1 回目、TimeoutExpired", self.worker_log())
        self.assertEqual(self.logged("notify-send"), "")

    def test_recheck_right_before_term(self):
        # 保存と「終わる」の指示を書いたあと、SIGTERM の前に a が動き出した: やめて、指示も消す
        self.hook("before-recheck", 0, busy=SID_A)
        self.setup_panes()
        self.reboot()
        res = self.result()
        self.assertIn("止める直前に動き出した claude がいる", res["aborted"])
        self.assert_untouched()
        self.assertFalse(list((self.d / "rt/claude-wait").glob("*.next")))
        self.assert_locks_free()

    def test_cancelled_reservation_does_not_run_later(self):
        self.setup_panes()
        self.env["CLAUDE_ROSTER_REBOOT_START_WAIT"] = "0"  # 印を待たない = 「起こせなかった」と戻る
        r = self.reboot(ok=(1,))
        self.assertIn("予約は取り消した", r.stderr)
        self.wait_until(lambda: "取り消されていた" in self.worker_log(), what="作業プロセスが取り消しを見る")
        self.assert_untouched()
        self.assertFalse(list(self.d.glob("rt/claude-roster/*.result.json")))

    def test_other_kitty_is_not_used(self):
        # 終わらせる前からある別の kitty（試験用など。名簿の役割 b がいる）には足さず、新しく起動する
        other = self.spawn(["sleep", "300"])
        osock = self.d / "rt" / f"kitty-{other.pid}"
        osock.write_text("")
        (self.d / "other.json").write_text(json.dumps([{"id": 1, "wm_class": "kitty-rostertest", "tabs": [
            {"id": 1, "title": "t", "windows": [win(50, "b", [proc(4200001, "bash")])], "groups": [],
             "layout_state": {"class": "Splits", "pairs": {"one": 50}}}]}]))
        real = self.d / "bin/kitten.real"
        os.replace(self.d / "bin/kitten", real)
        (self.d / "bin/kitten").write_text(
            "#!/bin/sh\nif [ \"$3\" = \"unix:$FAKE_OTHER_SOCK\" ]; then echo \"$*\" >> \"$FAKE_LOGDIR/other.log\"; "
            "[ \"$4\" = ls ] && cat \"$FAKE_OTHER_LS\"; exit 0; fi\n"
            f"exec {real} \"$@\"\n")
        (self.d / "bin/kitten").chmod(0o755)
        self.env.update(FAKE_OTHER_SOCK=str(osock), FAKE_OTHER_LS=str(self.d / "other.json"))
        self.setup_panes()
        self.reboot()
        res = self.result()
        self.assertEqual(sorted(res["ok"]), ["a", "b", "lead"], self.worker_log())
        self.assertTrue((self.d / "opened.session").exists())   # 新しく起動した
        self.assertNotIn("launch", self.logged("other"))          # 別の kitty には足していない
        self.assertIsNone(other.poll())

    def test_late_kitty_is_waited_not_launched_again(self):
        # 起動した kitty の socket が restore の待ち（5 秒）より遅れて現れる: もう 1 つは起動せず、現れたものに足す
        self.env["FAKE_LAUNCH_DELAY"] = "7"
        self.setup_panes()
        self.reboot()
        res = self.result(t=90)
        self.assertEqual(sorted(res["ok"]), ["a", "b", "lead"], self.worker_log())
        self.assertIn("起動した kitty が現れた", self.worker_log())
        self.assertEqual(self.logged("launcher").count("1"), 1)

    def silence(self, cond):
        """本物の代わりの kitten を包み、cond（sh の条件。$n は ls の回数）のときの ls を「答えない」にする。"""
        real = self.d / "bin/kitten.real"
        os.replace(self.d / "bin/kitten", real)
        (self.d / "bin/kitten").write_text(
            "#!/bin/sh\nif [ \"$4\" = ls ]; then echo x >> \"$FAKE_LOGDIR/ls.n\"; n=$(wc -l < \"$FAKE_LOGDIR/ls.n\"); "
            f"if {cond}; then echo 'Error: read unix @->/x: i/o timeout' >&2; exit 1; fi; fi\n"
            f"exec {real} \"$@\"\n")
        (self.d / "bin/kitten").chmod(0o755)

    def test_silent_before_stop_aborts(self):
        # 作業プロセスの ls（2 回目から）に答えない: 何も止めずにやめる
        self.silence("[ $n -ge 2 ]")
        self.setup_panes()
        self.reboot()
        self.assertIn("答えない", self.result()["aborted"])
        self.assert_untouched()

    def set_status(self, sid, status):
        js = self.session_json(sid)
        f = self.d / "sessions" / f"{js['pid']}.json"
        tmp = f.with_name(f".{f.name}.tmp")
        tmp.write_text(json.dumps(dict(js, status=status)))
        os.replace(tmp, f)

    def test_silent_once_while_waiting_idle_goes_on(self):
        # 作業プロセスが全員の idle を待つ間に、1 回だけ答えない: 予約をやめず、次の回に見直して進む
        logs = self.d / "logs"
        self.silence('mv "$FAKE_LOGDIR/mute" "$FAKE_LOGDIR/muted" 2>/dev/null')
        self.setup_panes()
        self.set_status(SID_L, "busy")  # 呼んだ本人のターンが続く間に、a が動き出す
        self.reboot("--wait", "40")
        self.set_status(SID_A, "busy")
        self.set_status(SID_L, "idle")
        self.wait_until(lambda: "段階: checking-idle" in self.worker_log(), what="idle の待ち")
        (logs / "mute").write_text("")
        self.wait_until((logs / "muted").exists, what="答えない回")
        self.set_status(SID_A, "idle")
        res = self.result()
        self.assertNotIn("aborted", res, self.worker_log())
        self.assertEqual((sorted(res["ok"]), res["bad"]), (["a", "b", "lead"], []), self.worker_log())

    def test_silent_unrelated_kitty_does_not_stop_reboot(self):
        other = self.spawn(["sleep", "300"])
        (self.d / "rt" / f"kitty-{other.pid}").write_text("")
        self.silence(f"[ \"${{3##*-}}\" = {other.pid} ]")
        self.setup_panes()
        self.reboot()
        res = self.result()
        self.assertEqual((sorted(res["ok"]), res["bad"]), (["a", "b", "lead"], []), self.worker_log())
        self.assertEqual(self.logged("launcher").count("1"), 1)

    def write_state(self, sid, rec):
        d = self.d / "rt/claude-state"
        d.mkdir(exist_ok=True)
        (d / f"{sid}.json").write_text(json.dumps(dict(rec, session_id=sid)))

    def test_waiting_with_running_subagent_is_busy(self):
        self.setup_panes()
        base = {"state": "waiting", "waits": {"manual": {"kind": "manual", "agent": None, "at": 1}}, "main": False}
        self.write_state(SID_A, dict(base, agents={"ag1": {"start": 1, "end": None}}))
        r = self.reboot(ok=(3,))
        self.assertIn("a: idle でない（claude-state=waiting。待受中だが、本体か背景のサブエージェントが動いている）", r.stderr)
        self.assert_untouched()
        # 待受中だけ（サブエージェントも本体も動いていない）なら止めてよい
        self.write_state(SID_A, dict(base, agents={}))
        out = self.reboot("--dry-run").stdout
        self.assertNotIn("実行すると断る", out)
        self.assertIn("セッションが付けた待ち（claude-state waiting）は戻らない（会話と判断待ちの一覧は戻る）: a", out)
        # 判断待ちの一覧もあれば、待受中の色は resume で戻るので、印の注意には出さない
        self.write_state(SID_A, dict(base, agents={}, pending={"items": ["A か B か"], "at": 1, "stale": False}))
        out = self.reboot("--dry-run").stdout
        self.assertNotIn("実行すると断る", out)
        self.assertNotIn("セッションが付けた待ち（claude-state waiting）は戻らない（会話と判断待ちの一覧は戻る）: a", out)
        # claude-browser のログイン待ち（tag login）は断る
        self.write_state(SID_A, dict(base, agents={}, waits={"manual:login": {"kind": "manual", "at": 1, "hold": True,
                                                                             "expires": 9e9}}))
        r = self.reboot(ok=(3,))
        self.assertIn("a: idle でない（claude-state=waiting。名前つきの待ち（login）", r.stderr)
        self.assert_untouched()

    def test_failure_before_config_is_reported(self):
        self.hook("before-config", 11)
        self.setup_panes()
        self.reboot()
        res = self.result()
        self.assertIn("止める前に失敗した（途中で止まった（終了コード 1））", res["aborted"])
        self.assertIn("やめた", self.logged("claude-relay"))
        self.assertEqual(self.logged("notify-send").count("---"), 1)
        self.assert_untouched()
        self.assert_locks_free()

    def test_kitty_that_will_not_quit_is_not_doubled(self):
        # kitty を終わらせるのが 2 回とも失敗した: 新しい kitty は起動しない（古いものと並べない）
        self.hook("quit-kitty", 10)
        self.setup_panes()
        self.reboot()
        res = self.result()
        self.assertTrue(res["kitty_alive"])
        self.assertIsNone(self.kitty.poll())
        self.assertEqual(self.logged("launcher"), "")
        self.assertIn("起動し直していない", self.logged("claude-relay"))
        self.assertEqual(self.logged("notify-send").count("---"), 1)
        self.assert_locks_free()

if __name__ == "__main__":
    unittest.main(verbosity=1)
