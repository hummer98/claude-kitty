#!/usr/bin/env python3
"""claude-roster restart の、自分を指定した予約と、止める区間のロックの単体テスト（本物の kitty も claude も使わない）。

  python3 tests/restart_self_test.py

kitty は偽物（sleep のプロセスの pid を名前にした socket のファイルと、偽の kitten が返す ls の JSON）、claude は roster_test の
偽の claude、claude-wait は本物。claude-relay・notify-send・systemd-run も偽物にして、呼ばれた引数を記録する。
会話の ID は試験ごとに作る（固定の ID だと、並べて流したほかの試験の claude-wait を「その ID を開いている」と数えるため）。
"""
import isolate  # noqa: F401  本物の KWin・kitty に届かないように、ほかより先に
import fcntl
import hashlib
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import proc as P  # noqa: E402
import roster as R  # noqa: E402
from reboot_test import FAKE_SYSTEMD_RUN, load_roster_bin  # noqa: E402
from roster_test import FAKE_CLAUDE, FAKE_KITTEN, asked, proc, win  # noqa: E402

# 偽の kitten: $FAKE_LOGDIR/ls-fail の数だけ ls に失敗してから、roster_test の偽物に渡す
FLAKY_KITTEN = r"""#!/bin/sh
f="$FAKE_LOGDIR/ls-fail"
case " $* " in *" ls "*)
  n=$(cat "$f" 2>/dev/null || echo 0)
  if [ "$n" -gt 0 ]; then echo $((n - 1)) > "$f"; echo "ls failed" >> "$FAKE_LOGDIR/ls-failed.log"; exit 1; fi;;
esac
exec "$(dirname "$0")/kitten-real" "$@"
"""

# 偽の claude-relay・notify-send: 引数と標準入力を記録する。$FAKE_LOGDIR/<名前>.rc があれば、その値で終わる
FAKE_NOTIFIER = r"""#!/bin/sh
n=$(basename "$0")
{ printf '%s\n' "$*"; if [ "$1" = send ]; then cat; echo; fi; echo ---; } >> "$FAKE_LOGDIR/$n.log"
exit "$(cat "$FAKE_LOGDIR/$n.rc" 2>/dev/null || echo 0)"
"""


class Refusal(unittest.TestCase):
    """断る理由を、待っても解けないもの（予約の前に見る）と、待てば解けるものに分ける。"""

    def test_split(self):
        sid = str(uuid.uuid4())
        pane = {"state": "running", "session_id": sid, "front_pid": 12, "waiter_pid": 101}
        busy, w = {"status": "busy", "pid": 12, "sessionId": sid}, {"pid": 101}
        self.assertIsNone(R.restart_blocked("dev-a", pane, busy, w))  # ターンの途中は、予約なら断らない
        self.assertIn("status=busy", R.restart_not_idle("dev-a", busy, ""))
        self.assertIsNone(R.restart_not_idle("dev-a", dict(busy, status="idle"), "waiting", asked()))
        self.assertIn("claude-wait", R.restart_blocked("dev-a", pane, busy, None))
        self.assertIn("ペインが kitty に無い", R.restart_blocked("dev-a", None, busy, w))
        self.assertIn("見つからない", R.restart_blocked("dev-a", pane, None, w))
        self.assertIn("status=None", R.restart_not_idle("dev-a", None, ""))  # 記録が無い（nil）
        # まとめた判定は両方を見る
        self.assertIn("status=busy", R.restart_refusal("dev-a", pane, busy, "", w))
        self.assertIn("claude-wait", R.restart_refusal("dev-a", pane, dict(busy, status="idle"), "", None))


@unittest.skipUnless(sys.platform.startswith("linux"), "偽の claude が /proc を読む")
class LiveBase(unittest.TestCase):
    """偽の kitty・claude と本物の claude-wait（試験は持たない。restart_outdated_test も使う）。"""

    def setUp(self):
        base = os.environ.get("TMPDIR")
        self.tmp = tempfile.TemporaryDirectory(dir=base if base and os.path.isdir(base) else None)
        d = self.d = Path(self.tmp.name).resolve()  # TMPDIR がリンクを通っていても、claude の $PWD（実体）と比べられるように
        for sub in ("sessions", "rt", "bin", "data", "work", "other", "logs"):
            (d / sub).mkdir()
        (d / "rt").chmod(0o700)
        for name, body in (("claude", FAKE_CLAUDE), ("kitten", FLAKY_KITTEN), ("kitten-real", FAKE_KITTEN),
                           ("claude-relay", FAKE_NOTIFIER), ("notify-send", FAKE_NOTIFIER), ("systemd-run", FAKE_SYSTEMD_RUN)):
            (d / "bin" / name).write_text(body)
            (d / "bin" / name).chmod(0o755)
        self.config()
        self.log = d / "claude.log"
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE", "KITTY_")) and k != "WINDOWID"}
        self.env.update(
            PATH=f"{d / 'bin'}:{os.environ.get('PATH', '/usr/bin:/bin')}", HOME=str(d),
            CLAUDE_SESSIONS_DIR=str(d / "sessions"), CLAUDE_PROJECTS_DIR=str(d / "projects"), XDG_RUNTIME_DIR=str(d / "rt"),
            CLAUDE_WAIT_CLAUDE=str(d / "bin/claude"), CLAUDE_WAIT_INTERVAL="0.1", CLAUDE_WAIT_NO_SHELL="1",
            FAKE_CLAUDE_LOG=str(self.log), FAKE_STATUS_FILE=str(d / "status"),
            CLAUDE_KITTY_KITTEN=str(d / "bin/kitten"), FAKE_KITTEN_LOG=str(d / "kitten.log"), FAKE_LS=str(d / "ls.json"),
            CLAUDE_KITTY_CONFIG=str(d / "config.json"), CLAUDE_ROSTER_DIR=str(d / "data"),
            CLAUDE_ROSTER_WAIT_CMD="claude-wait", CLAUDE_ROSTER_RELAY_CMD=str(d / "bin/claude-relay"),
            FAKE_LOGDIR=str(d / "logs"), CLAUDE_ROSTER_DETACH="double-fork",
            CLAUDE_ROSTER_SYSTEMD_RUN=str(d / "bin/systemd-run"), CLAUDE_ROSTER_RESTART_POLL="0.1",
            CLAUDE_ROSTER_RESTART_SETTLE="0.3", CLAUDE_ROSTER_RESTART_REOPEN_WAIT="10", LANG="C.UTF-8")
        self.sid = {r: str(uuid.uuid4()) for r in ("lead", "dev-a", "dev-b")}
        self.procs, self.panes = [], {}
        self.kitty = self.spawn(["sleep", "300"])  # 作業プロセスの環境の土台（/proc/<pid>/environ）
        (d / "rt" / f"kitty-{self.kitty.pid}").write_text("")

    def tearDown(self):
        for f in self.d.glob("rt/claude-roster/restart-*.state.json"):
            f.with_name(f.name.replace(".state.json", ".cancel")).write_text("")
        for f in self.d.glob("rt/claude-roster/restart-*.state.json"):
            pid = (json.loads(f.read_text() or "{}") or {}).get("pid")
            deadline = time.monotonic() + 30
            while pid and P.alive(pid) and time.monotonic() < deadline:
                time.sleep(0.05)
        for p in self.procs:
            if p.poll() is None:
                p.kill()
            p.wait()
        for f in (self.d / "sessions").glob("*.json"):
            try:
                os.kill(int(f.stem), signal.SIGKILL)
            except (OSError, ValueError):
                pass
        self.tmp.cleanup()

    # ---- 部品 ----

    def config(self, guard=()):
        (self.d / "config.json").write_text(json.dumps({"view": {"left": "lead", "max_rows": None, "guard": list(guard)}}))

    def spawn(self, argv, **kw):
        kw.setdefault("env", self.env)
        p = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **kw)
        self.procs.append(p)
        return p

    def wait_until(self, cond, t=20, what="条件"):
        deadline = time.monotonic() + t
        while time.monotonic() < deadline:
            v = cond()
            if v:
                return v
            time.sleep(0.03)
        self.fail(f"{what} にならない。ログ:\n{self.worker_log()}\n{self.lines()}")

    def worker_log(self):
        return "\n".join(f.read_text() for f in self.d.glob("rt/claude-roster/*.log"))

    def lines(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def logged(self, name):
        f = self.d / "logs" / f"{name}.log"
        return f.read_text() if f.exists() else ""

    def session(self, role):
        for f in (self.d / "sessions").glob("*.json"):
            try:
                js = json.loads(f.read_text())
            except ValueError:
                continue
            if js.get("sessionId") == self.sid[role]:
                return js
        return None

    def set_session(self, role, **kw):
        """その役割の claude の記録を書き直す（本物の claude と違い、読む側に半端な中身を見せないよう rename する）。"""
        f = self.d / "sessions" / f"{self.panes[role]['front']}.json"
        d = json.loads(f.read_text())
        d.update(kw)
        tmp = f.with_name(".tmp")
        tmp.write_text(json.dumps(d))
        os.replace(tmp, f)

    def open_pane(self, role, status="busy", wid=None, **env):
        (self.d / "status").write_text(status)
        p = self.spawn([sys.executable, str(ROOT / "bin/claude-wait"), role, self.sid[role], "--model", "opus"],
                       cwd=self.d / "work", env=dict(self.env, **env))
        js = self.wait_until(lambda: self.session(role), what=f"{role} の偽の claude")
        (self.d / "status").write_text("idle")  # 開き直したあとの claude は idle で始まる
        self.panes[role] = {"wid": wid or len(self.panes) + 2, "wait": p, "front": js["pid"]}
        self.write_ls()
        return p, js["pid"]

    def write_ls(self, rename=None, drop=(), renumber=None):
        ws = [win(1, "lead", [])]
        for role, x in self.panes.items():
            if role in drop:
                continue
            ws.append(win((renumber or {}).get(role, x["wid"]), (rename or {}).get(role, role),
                          [proc(x["wait"].pid, "python3", "claude-wait", role, self.sid[role]),
                           proc(x["front"], "/bin/bash", str(self.d / "bin/claude"), "--resume", self.sid[role])]))
        pairs = ws[-1]["id"]  # 左に lead、右に縦に並べる（sleep・reboot は配置から名簿を作る）
        for w in reversed(ws[1:-1]):
            pairs = {"horizontal": False, "one": w["id"], "two": pairs}
        tabs = [{"id": 1, "title": "main", "windows": ws, "groups": [{"id": w["id"], "windows": [w["id"]]} for w in ws],
                 "layout_state": {"class": "Splits", "pairs": {"bias": 0.33, "one": 1, "two": pairs}}}]
        tmp = self.d / "ls.tmp"
        tmp.write_text(json.dumps([{"id": 1, "wm_class": "kitty-claude", "tabs": tabs}]))
        os.replace(tmp, self.d / "ls.json")

    def write_state(self, role, rec):
        d = self.d / "rt/claude-state"
        d.mkdir(exist_ok=True)
        tmp = d / ".tmp"
        tmp.write_text(json.dumps(dict(rec, session_id=self.sid[role])))
        os.replace(tmp, d / f"{self.sid[role]}.json")

    def roster_argv(self, *args):
        return [sys.executable, str(ROOT / "bin/claude-roster"), *args]

    def as_self(self, role):
        """その役割の claude が呼んだときの環境（ふつうは祖先をたどって見つける。無ければ $CLAUDE_PID）。"""
        return dict(self.env, CLAUDE_PID=str(self.panes[role]["front"]))

    def roster(self, *args, me=None, ok=(0,)):
        r = subprocess.run(self.roster_argv(*args), env=self.as_self(me) if me else self.env, capture_output=True, text=True,
                           timeout=60)
        self.assertIn(r.returncode, ok, r.stdout + r.stderr + self.worker_log())
        return r

    def reserve(self, *args, role="dev-a"):
        out = self.roster("restart", role, *args, me=role).stdout
        self.assertIn("予約した", out)
        return out

    def results(self):
        out = []
        for f in sorted(self.d.glob("rt/claude-roster/restart-*.state.json")):
            st = json.loads(f.read_text() or "{}")
            if st.get("phase") == "done":
                out.append(st["result"])
        return out

    def result(self, t=30, n=1):
        """n 個目の予約の作業プロセスの結果（終わるまで待つ）。"""
        return self.wait_until(lambda: self.results()[n - 1:] or None, t=t, what="作業プロセスの終わり")[-1]

    def next_file(self, role="dev-a"):
        return self.d / "rt/claude-wait" / f"{self.sid[role]}.next"

    def assert_not_stopped(self, role="dev-a"):
        self.assertNotIn(f"term {self.sid[role]}", self.lines())
        self.assertFalse(self.next_file(role).exists())

    def still_waiting(self, t=0.8):
        time.sleep(t)
        self.assertEqual(self.results(), [], self.worker_log())
        self.assert_not_stopped()

    def hook(self, body, at="before-recheck"):
        """止める直前（at の段階）に python の body を動かす差し込み。"""
        h = self.d / "bin/restart-hook"
        h.write_text("#!/usr/bin/env python3\nimport json, os, signal, sys, time\n"
                     f"if sys.argv[1] != {at!r}:\n    sys.exit(0)\n" + body)
        h.chmod(0o755)
        self.env["CLAUDE_ROSTER_RESTART_TEST_HOOK"] = str(h)

    def lock_path(self, kind, role):
        return self.d / "rt/claude-roster" / f"{kind}-{hashlib.sha256(role.encode()).hexdigest()[:32]}.lock"

    def hold(self, path, how=fcntl.LOCK_EX):
        path.parent.mkdir(mode=0o700, exist_ok=True)
        fh = open(path, "a")
        self.addCleanup(fh.close)
        fcntl.flock(fh, how | fcntl.LOCK_NB)
        return fh

    def guard(self):
        """保護するプロセス（view.guard）を動かし、設定に書く。"""
        self.spawn(["bash", "-c", f"exec -a guard{self.sid['lead']} sleep 300"])
        name = f"^guard{self.sid['lead']}"
        self.wait_until(lambda: subprocess.run(["pgrep", "-f", "--", name], capture_output=True).stdout, what="保護するプロセス")
        self.config([name])


@unittest.skipUnless(sys.platform.startswith("linux"), "偽の claude が /proc を読む")
class Live(LiveBase):
    # ---- ほかの役割（その場の restart） ----

    def test_guard_does_not_stop_restart_of_others(self):  # 受入 1
        self.open_pane("dev-a", status="idle")
        self.guard()
        self.assertIn("保護するプロセス", self.roster("sleep", "dev-a", ok=(2,)).stderr)
        self.assertIn("保護するプロセス", self.roster("reboot", ok=(2,)).stderr)
        self.assert_not_stopped()
        self.assertIn("開き直した", self.roster("restart", "dev-a").stdout)
        self.assertEqual(self.lines()[1:], [f"term {self.sid['dev-a']}",
                                            f"start {self.sid['dev-a']} model=opus cwd={self.d / 'work'}"])

    def test_others_not_idle_are_refused(self):  # 受入 2・20
        self.open_pane("dev-a", status="idle")
        self.open_pane("dev-b")
        for status in ("busy", "shell"):
            self.set_session("dev-a", status=status)
            r = self.roster("restart", "dev-a", "--wait", "5", me="dev-b", ok=(3,))
            self.assertIn(f"status={status}", r.stderr)
            self.assertIn("--wait は自分を指定した予約のときだけ効く", r.stderr)
        self.set_session("dev-a", status="idle")
        self.write_state("dev-a", {"state": "working", "main": True})
        self.assertIn("claude-state=working", self.roster("restart", "dev-a", me="dev-b", ok=(3,)).stderr)
        self.assert_not_stopped()
        self.assertFalse(list(self.d.glob("rt/claude-roster/restart-*.json")))
        for bad in ("0", "-1", "nan", "inf"):
            self.assertIn("--wait", self.roster("restart", "dev-a", "--wait", bad, ok=(2,)).stderr)

    # ---- 自分の予約 ----

    def test_reserve_reopens_after_the_turn(self):  # 受入 3・17
        p, front = self.open_pane("dev-a")
        out = self.reserve("--model", "haiku")
        self.assertIn("このターンが終わったら開き直す", out)
        self.assertIn("touch ", out)
        self.still_waiting()
        self.set_session("dev-a", status="idle")
        self.assertEqual(self.result()["stage"], "ok")
        self.assertEqual(self.lines(), [f"start {self.sid['dev-a']} model=opus cwd={self.d / 'work'}", f"term {self.sid['dev-a']}",
                                        f"start {self.sid['dev-a']} model=haiku cwd={self.d / 'work'}"])
        self.assertIsNone(p.poll())  # 同じ claude-wait = 同じペイン
        self.assertNotEqual(self.session("dev-a")["pid"], front)
        self.assertFalse(self.next_file().exists())
        self.assertEqual(self.logged("claude-relay") + self.logged("notify-send"), "")  # 成功は知らせない

    def test_reserve_keeps_model_and_resolves_relative_cwd(self):  # 受入 3
        self.open_pane("dev-a")
        r = subprocess.run(self.roster_argv("restart", "dev-a", "--cwd", "other"), env=self.as_self("dev-a"), cwd=self.d,
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.set_session("dev-a", status="idle")
        self.result()
        self.assertEqual(self.lines()[-1], f"start {self.sid['dev-a']} model=opus cwd={self.d / 'other'}")

    def test_waits_while_not_idle(self):  # 受入 4
        self.open_pane("dev-a")
        self.write_state("dev-a", {"state": "working", "main": True})
        self.reserve()
        self.set_session("dev-a", status="shell")  # 背景のコマンド
        self.still_waiting()
        self.set_session("dev-a", status="idle")  # サブエージェント（status は idle でも claude-state が working）
        self.still_waiting()
        self.write_state("dev-a", asked(waits={"perm:main:x": {"kind": "permission", "at": 1}}))  # 許可の確認
        self.still_waiting()
        self.write_state("dev-a", asked())  # 人の返事を待っているだけ: 開き直してよい
        self.assertEqual(self.result()["stage"], "ok")
        self.assertIn(f"term {self.sid['dev-a']}", self.lines())

    def test_idle_must_last(self):
        # idle になってすぐ次のターンが始まる（背景の作業の終わりの知らせなど）: 続けて idle になるまで止めない
        self.env["CLAUDE_ROSTER_RESTART_SETTLE"] = "1.5"
        self.open_pane("dev-a")
        self.reserve()
        self.set_session("dev-a", status="idle")
        time.sleep(0.7)
        self.set_session("dev-a", status="busy")
        self.still_waiting(1.5)
        self.set_session("dev-a", status="idle")
        self.assertEqual(self.result()["stage"], "ok")

    def test_timeout_tells_self_once(self):  # 受入 5・17
        self.open_pane("dev-a")
        self.reserve("--wait", "0.6")
        res = self.result()
        self.assertEqual(res["stage"], "timeout")
        self.assertIn("status=busy", res["why"])
        self.assert_not_stopped()
        log = self.logged("claude-relay")
        self.assertEqual(log.count("---"), 1)
        self.assertIn("send local/dev-a -", log)
        self.assertIn("予約をやめた", log)
        self.assertEqual(self.logged("notify-send"), "")

    def test_changes_while_waiting(self):  # 受入 6・15
        def sleeper():
            return self.spawn(["sleep", "300"]).pid
        cases = {
            "会話の ID": lambda: self.set_session("dev-a", sessionId=str(uuid.uuid4())),
            "claude": lambda: os.kill(self.panes["dev-a"]["front"], signal.SIGKILL),
            "claude-wait": lambda: self.panes["dev-a"]["wait"].kill(),
            "背景（kind）": lambda: self.set_session("dev-a", kind="bg"),
            "背景（parkedJobId）": lambda: self.set_session("dev-a", parkedJobId="abcd1234"),
            # ペインと役割の名前は kitty にしか無いので、idle になったときに見る
            "役割の名前": lambda: (self.write_ls(rename={"dev-a": "dev-x"}), self.set_session("dev-a", status="idle")),
            "ペイン": lambda: (self.write_ls(renumber={"dev-a": 77}), self.set_session("dev-a", status="idle")),
            "ペインの前面": lambda: (self.panes["dev-a"].update(real=self.panes["dev-a"]["front"], front=sleeper()),
                               self.write_ls(), self.panes["dev-a"].update(front=self.panes["dev-a"]["real"]),
                               self.set_session("dev-a", status="idle")),
        }
        for i, (name, change) in enumerate(cases.items(), 1):
            with self.subTest(name):
                self.sid["dev-a"] = str(uuid.uuid4())
                self.open_pane("dev-a")
                self.reserve()
                change()
                self.assertEqual(self.result(n=i)["stage"], "changed")
                self.assert_not_stopped()
                self.assertEqual(self.logged("claude-relay").count("---"), i)

    def test_changes_right_before_the_stop(self):  # 受入 6・15
        self.open_pane("dev-a")
        front, wait = self.panes["dev-a"]["front"], self.panes["dev-a"]["wait"].pid
        sf = str(self.d / "sessions" / f"{front}.json")
        edit = "d = json.load(open({f!r})); d.update({kw}); json.dump(d, open({f!r}, 'w'))\n"
        ls = str(self.d / "ls.json")
        cases = {
            "会話の ID": edit.format(f=sf, kw=f"sessionId={str(uuid.uuid4())!r}"),
            "背景": edit.format(f=sf, kw="parkedJobId='abcd1234'"),
            "役割の名前": f"d = json.load(open({ls!r})); d[0]['tabs'][0]['windows'][1]['user_vars']['role'] = 'dev-x'; "
                     f"json.dump(d, open({ls!r}, 'w'))\n",
            "ペイン": f"d = json.load(open({ls!r})); d[0]['tabs'][0]['windows'][1]['id'] = 77; json.dump(d, open({ls!r}, 'w'))\n",
            "claude-wait": f"os.kill({wait}, signal.SIGKILL); time.sleep(0.2)\n",
        }
        orig = json.loads(Path(sf).read_text())
        for i, (name, body) in enumerate(cases.items(), 1):
            with self.subTest(name):
                Path(sf).write_text(json.dumps(dict(orig, status="busy")))
                self.write_ls()
                self.hook(body)
                self.reserve()
                self.set_session("dev-a", status="idle")
                self.assertEqual(self.result(n=i)["stage"], "changed")
                self.assert_not_stopped()

    def test_claude_gone_right_before_the_stop(self):  # 受入 6
        self.open_pane("dev-a")
        self.hook(f"os.kill({self.panes['dev-a']['front']}, signal.SIGKILL); time.sleep(0.3)\n")
        self.reserve()
        self.set_session("dev-a", status="idle")
        self.assertEqual(self.result()["stage"], "changed")
        self.assertFalse(self.next_file().exists())

    def test_busy_right_before_the_stop_waits_again(self):
        # 止める直前に次のターンが始まった: やめずに、そのターンの終わりを待つ
        self.open_pane("dev-a")
        sf, flag = str(self.d / "sessions" / f"{self.panes['dev-a']['front']}.json"), str(self.d / "hooked")
        self.hook(f"if os.path.exists({flag!r}):\n    sys.exit(0)\nopen({flag!r}, 'w').close()\n"
                  f"d = json.load(open({sf!r})); d['status'] = 'busy'; json.dump(d, open({sf!r}, 'w'))\n")
        self.reserve()
        self.set_session("dev-a", status="idle")
        self.wait_until(lambda: Path(flag).exists(), what="差し込み")
        self.still_waiting()
        self.set_session("dev-a", status="idle")
        self.assertEqual(self.result()["stage"], "ok")

    def test_unreadable_once_is_not_a_change(self):  # 受入 14
        self.open_pane("dev-a")
        self.write_state("dev-a", {"state": "idle"})
        self.reserve()
        f = self.d / "sessions" / f"{self.panes['dev-a']['front']}.json"
        keep = f.read_text()
        f.write_text("")  # 本物の claude は書き直すたびに一瞬空にする
        self.wait_until(lambda: "セッションの記録を読めない" in self.worker_log(), what="空の記録に気づく")
        f.write_text(keep)
        st = self.d / "rt/claude-state" / f"{self.sid['dev-a']}.json"
        st.rename(st.with_suffix(".away"))  # claude-state の答えが空: 記録があったので「動いていない」とみなさない
        self.set_session("dev-a", status="idle")
        self.wait_until(lambda: "claude-state の答えが空" in self.worker_log(), what="空の答えに気づく")
        self.assert_not_stopped()
        (self.d / "logs/ls-fail").write_text("1")
        st.with_suffix(".away").rename(st)
        self.assertEqual(self.result()["stage"], "ok")
        self.assertIn("ls failed", self.logged("ls-failed"))

    def test_ls_failing_right_before_the_stop_is_retried_until_the_limit(self):  # 受入 14・5
        self.open_pane("dev-a")
        self.hook(f"open({str(self.d / 'logs/ls-fail')!r}, 'w').write('1')\n")
        self.reserve("--wait", "6")  # 遅い端末（CI）でも 2 回は見直せる長さ
        self.set_session("dev-a", status="idle")
        self.assertEqual(self.result()["stage"], "timeout")  # 失敗し続けても、終わらない待ちにはしない
        self.assertGreater(self.logged("ls-failed").count("ls failed"), 1)
        self.assert_not_stopped()

    def test_second_reservation_is_refused(self):  # 受入 7
        self.open_pane("dev-a")
        self.open_pane("dev-b")
        self.reserve("--wait", "60")
        r = self.roster("restart", "dev-a", me="dev-a", ok=(3,))
        self.assertIn("もう予約してある", r.stderr)
        self.assertIn(".log", r.stderr)
        self.reserve(role="dev-b")  # 別の役割は同時に予約できる
        self.set_session("dev-a", status="idle")
        self.set_session("dev-b", status="idle")
        self.wait_until(lambda: len(self.results()) == 2, what="2 人の開き直し")
        self.assertEqual([x["stage"] for x in self.results()], ["ok", "ok"])
        # 終わったあとは、また予約できる
        self.panes["dev-a"]["front"] = self.session("dev-a")["pid"]
        self.write_ls()
        self.set_session("dev-a", status="busy")
        self.reserve()

    def test_simultaneous_reservations(self):  # 受入 16
        self.open_pane("dev-a")
        ps = [subprocess.Popen(self.roster_argv("restart", "dev-a"), env=self.as_self("dev-a"), stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, text=True) for _ in range(2)]
        outs = [p.communicate(timeout=60) for p in ps]
        self.assertEqual(sorted(p.returncode for p in ps), [0, 3], outs)
        self.assertEqual(sum("予約した" in o for o, _ in outs), 1)
        self.assertEqual(sum("もう予約してある" in e for _, e in outs), 1)

    def test_not_reservable(self):  # 受入 8
        self.open_pane("dev-a")
        front = self.panes["dev-a"]["front"]
        cases = [("フォルダが無い", lambda: None, ("--cwd", str(self.d / "nope"))),
                 ("背景で動いている会話", lambda: self.set_session("dev-a", kind="bg"), ()),
                 ("切り離して動かす手段が無い", lambda: self.env.update(CLAUDE_ROSTER_DETACH="none"), ())]
        for why, change, args in cases:
            with self.subTest(why):
                change()
                self.assertIn(why, self.roster("restart", "dev-a", *args, me="dev-a", ok=(3,)).stderr)
                self.set_session("dev-a", kind="interactive")
                self.env["CLAUDE_ROSTER_DETACH"] = "double-fork"
        with self.subTest("背景に移った会話"):
            host = self.spawn(["sleep", "300"])
            st = Path(f"/proc/{host.pid}/stat").read_text().rsplit(")", 1)[1].split()[19]
            (self.d / "sessions" / f"{host.pid}.json").write_text(json.dumps(
                {"pid": host.pid, "sessionId": str(uuid.uuid4()), "procStart": st, "status": "busy", "kind": "bg", "jobId": "abcd1234"}))
            self.set_session("dev-a", parkedJobId="abcd1234", status="idle")
            env = dict(self.env, CLAUDE_PID=str(host.pid))  # 呼んだのは前面でなく host
            r = subprocess.run(self.roster_argv("restart", "dev-a", "--allow-bg"), env=env, capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 3, r.stdout)
            self.assertIn("背景で動いている会話", r.stderr)
        with self.subTest("claude-wait からでない"):
            self.set_session("dev-a", parkedJobId=None, status="busy")
            other = self.spawn(["sleep", "300"])
            self.panes["dev-a"]["wait"] = other
            self.write_ls()
            self.assertIn("claude-wait から開かれていない", self.roster("restart", "dev-a", me="dev-a", ok=(3,)).stderr)
        self.assertTrue(P.alive(front))
        self.assertFalse(list(self.d.glob("rt/claude-roster/restart-*")))  # 作業プロセスを起こしていない
        self.assert_not_stopped()

    def test_dry_run_leaves_nothing(self):  # 受入 9
        self.open_pane("dev-a")
        out = self.roster("restart", "dev-a", "--dry-run", "--wait", "90", me="dev-a").stdout
        self.assertIn("このターンが終わってから", out)
        self.assertIn(self.sid["dev-a"][:8], out)
        self.assertIn("最大 90 秒", out)
        self.assertFalse((self.d / "rt/claude-roster").exists())
        self.assert_not_stopped()

    def test_worker_outlives_the_caller(self):  # 受入 10
        # 呼んだ側をプロセスグループごと終わらせても、作業プロセスは残って開き直す
        self.open_pane("dev-a")
        out = self.d / "out"
        sh = subprocess.Popen(["bash", "-c", f"{' '.join(self.roster_argv('restart', 'dev-a'))} > {out} 2>&1; exec sleep 300"],
                              env=self.as_self("dev-a"), start_new_session=True)
        self.procs.append(sh)
        self.wait_until(lambda: out.exists() and "取り消すには" in out.read_text(), what="予約")
        os.killpg(sh.pid, signal.SIGHUP)
        os.killpg(sh.pid, signal.SIGKILL)
        sh.wait()
        self.still_waiting()
        self.set_session("dev-a", status="idle")
        self.assertEqual(self.result()["stage"], "ok")

    def test_self_is_found_from_ancestors(self):  # 受入 3（本物と同じく、claude の子のシェルから呼ぶ）
        turn, out = self.d / "bin/turn", self.d / "out"
        turn.write_text(f"#!/bin/sh\n[ -e '{self.d}/turned' ] && exit 0\ntouch '{self.d}/turned'\n"
                        f"while [ ! -e '{self.d}/go' ]; do sleep 0.05; done\n"
                        f"{' '.join(self.roster_argv('restart', 'dev-a'))} > '{out}' 2>&1\n")
        turn.chmod(0o755)
        self.open_pane("dev-a", FAKE_HOOK=str(turn))
        (self.d / "go").write_text("")
        self.wait_until(lambda: out.exists() and "取り消すには" in out.read_text(), what="予約")
        self.set_session("dev-a", status="idle")
        self.assertEqual(self.result()["stage"], "ok")
        self.assertIn(f"term {self.sid['dev-a']}", self.lines())

    def test_systemd_run_unit_has_no_role_name(self):
        self.env.pop("CLAUDE_ROSTER_DETACH")
        self.open_pane("dev-a")
        self.assertIn("予約した（systemd-run）", self.reserve())
        self.assertRegex(self.logged("systemd-run"), r"--unit=claude-roster-restart-\d{8}-\d{6}-\d+ ")
        self.set_session("dev-a", status="idle")
        self.assertEqual(self.result()["stage"], "ok")

    def test_guard_does_not_stop_self(self):  # 受入 18
        self.guard()
        self.open_pane("dev-a")
        self.reserve()
        self.set_session("dev-a", status="idle")
        self.assertEqual(self.result()["stage"], "ok")

    def test_cancel(self):  # 受入 19
        self.open_pane("dev-a")
        out = self.reserve()
        cancel = Path(out.rsplit("touch ", 1)[1].strip())
        cancel.write_text("")
        self.assertEqual(self.result()["stage"], "cancelled")
        self.set_session("dev-a", status="idle")
        time.sleep(0.6)
        self.assert_not_stopped()
        self.assertEqual(self.logged("claude-relay") + self.logged("notify-send"), "")  # 自分で取り消したので知らせない

    def test_cancel_right_before_the_stop(self):  # 受入 19
        self.open_pane("dev-a")
        self.hook("import glob\nfor f in glob.glob(os.environ['XDG_RUNTIME_DIR'] + '/claude-roster/restart-*.state.json'):\n"
                  "    open(f.replace('.state.json', '.cancel'), 'w').close()\n")
        self.reserve()
        self.set_session("dev-a", status="idle")
        self.assertEqual(self.result()["stage"], "cancelled")
        self.assert_not_stopped()

    def test_late_worker_after_failed_start_does_nothing(self):  # 受入 19
        self.open_pane("dev-a")
        self.env.pop("CLAUDE_ROSTER_DETACH")
        self.env["CLAUDE_ROSTER_REBOOT_START_WAIT"] = "0.3"
        (self.d / "bin/systemd-run").write_text("#!/bin/sh\nsleep 1.5\n" + FAKE_SYSTEMD_RUN.split("\n", 1)[1])
        r = self.roster("restart", "dev-a", me="dev-a", ok=(1,))
        self.assertIn("予約は取り消した", r.stderr)
        self.set_session("dev-a", status="idle")
        self.wait_until(lambda: "取り消されていた" in self.worker_log(), what="遅れて始まった作業プロセス")
        time.sleep(0.5)
        self.assert_not_stopped()

    # ---- 知らせ ----

    def test_failure_after_the_stop_tells_the_lead(self):  # 受入 17
        self.open_pane("dev-a", FAKE_IGNORE_TERM="1")
        self.reserve("--timeout", "0.5")
        self.set_session("dev-a", status="idle")
        self.assertEqual(self.result()["stage"], "failed")
        log = self.logged("claude-relay")
        self.assertEqual(log.count("---"), 1)
        self.assertIn("send local/lead -", log)
        self.assertIn("止まらなかった", log)
        self.assertEqual(self.logged("notify-send"), "")
        self.assertFalse(self.next_file().exists())

    def test_relay_failure_falls_back_to_desktop(self):  # 受入 17
        (self.d / "logs/claude-relay.rc").write_text("1")
        self.open_pane("dev-a")
        self.reserve("--wait", "0.3")
        self.result()
        log = self.logged("notify-send")
        self.assertEqual(log.count("---"), 1)
        self.assertIn("suppress-sound:true", log)
        self.assertIn("予約をやめた", log)

    def test_lead_failure_after_the_stop_goes_to_desktop(self):  # 受入 17
        self.sid["dev-a"], self.sid["lead"] = self.sid["lead"], self.sid["dev-a"]
        self.panes.clear()
        self.open_pane("lead", FAKE_IGNORE_TERM="1")
        data = json.loads((self.d / "ls.json").read_text())
        data[0]["tabs"][0]["windows"] = data[0]["tabs"][0]["windows"][1:]  # 中身の無い lead のペインを除く
        (self.d / "ls.json").write_text(json.dumps(data))
        self.reserve("--timeout", "0.5", role="lead")
        self.set_session("lead", status="idle")
        self.assertEqual(self.result()["stage"], "failed")
        self.assertEqual(self.logged("claude-relay"), "")
        self.assertEqual(self.logged("notify-send").count("---"), 1)

    def test_exceptions_are_reported(self):  # 受入 17
        for i, (at, rc, stage, to) in enumerate((("before-recheck", 10, "error", "dev-a"), ("before-recheck", 11, "error", "dev-a"),
                                                 ("after-term", 10, "failed", "lead")), 1):
            with self.subTest(at=at, rc=rc):
                self.sid["dev-a"] = str(uuid.uuid4())
                self.open_pane("dev-a", FAKE_IGNORE_TERM="1")
                self.hook(f"sys.exit({rc})\n", at=at)
                self.reserve()
                self.set_session("dev-a", status="idle")
                self.assertEqual(self.result(n=i)["stage"], stage)
                self.assertEqual(self.logged("claude-relay").count("---"), i)
                self.assertIn(f"send local/{to} -", self.logged("claude-relay").split("---\n")[i - 1])
                self.assertFalse(self.next_file().exists())

    def test_waits_for_the_pending_judge(self):
        # 判断待ちの判定が残っている間は止めない。上限を過ぎたら進む
        q = self.d / "rt/claude-state/pending-judge" / self.sid["dev-a"]
        q.mkdir(parents=True)
        (q / "1.json").write_text("{}")
        self.env["CLAUDE_ROSTER_RESTART_JUDGE_WAIT"] = "2.5"
        self.open_pane("dev-a")
        self.reserve()
        self.set_session("dev-a", status="idle")
        self.wait_until(lambda: "判断待ちの判定" in self.worker_log(), what="判定の待ち")
        self.still_waiting(0.5)
        self.assertEqual(self.result()["stage"], "ok")

    # ---- 止める区間のロック ----

    def test_reboot_in_progress(self):  # 受入 11・21
        self.open_pane("dev-a")
        self.open_pane("dev-b", status="idle")
        self.env["CLAUDE_ROSTER_RESTART_LOCK_WAIT"] = "0.5"
        lock = self.hold(self.d / "rt/claude-roster/reboot.lock")
        self.assertIn("reboot・rename・forget のどれかが進行中", self.roster("restart", "dev-b", ok=(3,)).stderr)
        self.reserve()  # 待つ間は reboot のロックを見ない
        self.set_session("dev-a", status="idle")
        self.assertEqual(self.result()["stage"], "held")
        self.assertIn("send local/dev-a -", self.logged("claude-relay"))
        for role in ("dev-a", "dev-b"):
            self.assert_not_stopped(role)
        lock.close()
        self.assertIn("開き直した", self.roster("restart", "dev-b").stdout)

    def test_reboot_lock_taken_for_a_moment(self):
        # reboot --dry-run・断って終わる reboot・rename も reboot のロックを一瞬取る: 予約はそれで取り消さず、少し待つ
        self.open_pane("dev-a")
        self.env["CLAUDE_ROSTER_RESTART_LOCK_WAIT"] = "20"
        lock = self.hold(self.d / "rt/claude-roster/reboot.lock")
        self.reserve()
        self.set_session("dev-a", status="idle")
        self.wait_until(lambda: "段階: stopping" in self.worker_log(), what="止める区間")
        self.still_waiting(0.6)
        self.set_session("dev-a", status="busy")  # ロックを待つ間に次のターンが始まった: 取れたあとの確認で気づく
        lock.close()
        self.still_waiting()
        self.set_session("dev-a", status="idle")
        self.assertEqual(self.result()["stage"], "ok")

    def test_forget_while_reserved_is_refused(self):
        # 予約中の役割は動いているので forget は断り、名簿も予約もそのまま
        self.open_pane("dev-a")
        self.roster("save")
        before = (self.d / "data/roster.json").read_text()
        self.reserve()
        self.assertIn("動いている", self.roster("forget", "dev-a", ok=(3,)).stderr)
        self.assertEqual((self.d / "data/roster.json").read_text(), before)
        self.set_session("dev-a", status="idle")
        self.assertEqual(self.result()["stage"], "ok")

    def test_dead_state_record_does_not_block(self):
        # 前の claude の古い記録（pid が死んでいる）: claude-state get は初めから空なので、空でも「読めない」とみなさない
        dead = subprocess.Popen(["true"])
        dead.wait()
        self.open_pane("dev-a")
        self.write_state("dev-a", {"state": "working", "main": True, "pid": dead.pid})
        self.reserve("--wait", "4")
        self.set_session("dev-a", status="idle")
        self.assertEqual(self.result()["stage"], "ok")

    def test_reused_pid_is_a_change(self):
        # 同じ pid でも起動時刻が違えば別のプロセス（pid の使い回し）。止めない
        p, front = self.open_pane("dev-a", status="idle")
        with mock.patch.dict(os.environ, self.env, clear=True):
            m = load_roster_bin("claude_roster_restart_check")
            sid = self.sid["dev-a"]
            t = {"role": "dev-a", "sid": sid, "old_sid": sid, "bg": None, "front_sj": None, "rec_pid": front, "target": front,
                 "start": m.start_time(front), "front": front, "waiter_pid": p.pid, "waiter_start": m.start_time(p.pid),
                 "reserve": True, "parked_job": None, "had_state": False}
            self.assertEqual(m.restart_check(t), (None, None))
            other = "1" if isinstance(t["start"], str) else 1
            for key, why in (("start", "別のプロセス"), ("waiter_start", "claude-wait が変わった")):
                stage, said = m.restart_check(dict(t, **{key: other}))
                self.assertEqual(stage, "changed", key)
                self.assertIn(why, said)

    def test_restart_blocks_sleep_restart_and_reboot_of_the_same_role(self):  # 受入 21
        self.open_pane("dev-a", status="idle")
        self.open_pane("dev-b", status="idle")
        at, go = self.d / "at", self.d / "go"
        self.hook(f"if os.path.exists({str(at)!r}):\n    sys.exit(0)\nopen({str(at)!r}, 'w').close()\n"
                  f"while not os.path.exists({str(go)!r}):\n    time.sleep(0.05)\n")
        first = subprocess.Popen(self.roster_argv("restart", "dev-a"), env=self.env, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, text=True)
        self.procs.append(first)
        self.wait_until(at.exists, what="1 つ目の止める区間")
        self.assertIn("止めている途中", self.roster("restart", "dev-a", ok=(3,)).stderr)
        self.assertIn("止めている途中", self.roster("sleep", "dev-a", ok=(3,)).stderr)
        self.assertIn("進行中", self.roster("reboot", ok=(3,)).stderr)
        self.assertIn("消さない", self.roster("forget", "dev-a", ok=(3,)).stderr)
        self.assertIn("開き直した", self.roster("restart", "dev-b").stdout)  # 別の役割どうしはぶつからない
        go.write_text("")
        out, err = first.communicate(timeout=60)
        self.assertEqual(first.returncode, 0, out + err)
        self.assertEqual(self.lines().count(f"term {self.sid['dev-a']}"), 1)
        self.assertFalse(self.next_file().exists())

    def test_sleep_blocks_restart(self):  # 受入 21
        self.open_pane("dev-a", status="idle", FAKE_IGNORE_TERM="1")
        first = subprocess.Popen(self.roster_argv("sleep", "dev-a", "--force", "--timeout", "4"), env=self.env,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.procs.append(first)
        self.wait_until(lambda: f"ignored {self.sid['dev-a']}" in self.lines() or first.poll() is not None, what="sleep の SIGTERM")
        self.assertIn("止めている途中", self.roster("restart", "dev-a", ok=(3,)).stderr)
        self.assertTrue(self.next_file().exists())  # sleep の続きの指示を、断った restart が消さない
        out, err = first.communicate(timeout=60)
        self.assertIn("止まらなかった", err)
        self.assertFalse(self.next_file().exists())

    def test_restart_of_reserved_role_by_another(self):  # 予約中でも、その場の restart は打てる（予約が気づいてやめる）
        self.open_pane("dev-a")
        self.env["CLAUDE_ROSTER_RESTART_SETTLE"] = "5"
        self.reserve()
        self.set_session("dev-a", status="idle")
        self.assertIn("開き直した", self.roster("restart", "dev-a").stdout)
        self.assertEqual(self.result()["stage"], "changed")
        self.assertEqual(self.lines().count(f"term {self.sid['dev-a']}"), 1)


if __name__ == "__main__":
    unittest.main(verbosity=1)
