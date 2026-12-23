#!/usr/bin/env python3
"""claude-roster forget の単体テスト（本物の kitty・claude・名簿には触らない）。

  python3 tests/forget_test.py

kitten は ls の JSON を返すだけの偽のスクリプト、置き場はすべて一時のフォルダ。会話の ID は、ほかの試験と同時に
流してもぶつからないよう、動かすたびに作る。
"""
import isolate  # noqa: F401  本物の KWin・kitty に届かないように、ほかより先に
import fcntl
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
import roster as R  # noqa: E402

SID_L, SID_A, SID_C = (str(uuid.uuid4()) for _ in range(3))

FAKE_KITTEN = """#!{python}
import json, os, sys
a = sys.argv[1:]
open({log!r}, "a").write(json.dumps(a) + "\\n")
if "ls" in a:
    sys.stdout.write(open({ls!r}).read())
if "launch" in a:
    print(90)
"""


def win(wid, role):
    return {"id": wid, "user_vars": {"role": role}, "foreground_processes": [], "cwd": "/w", "columns": 80, "lines": 24}


class Pure(unittest.TestCase):
    def roster(self):
        return {"version": R.VERSION, "left": "lead",
                "sessions": {"lead": {"session_id": SID_L}, "x": {"session_id": SID_A, "sleeping": True},
                             "y": {"session_id": None, "dup_of": "x"},
                             "z": {"session_id": SID_C, "forked_from": {"role": "x", "session_id": SID_A}}},
                "tabs": [{"title": "main", "roles": ["lead", "x", "y"], "rows": [["x"], ["y"]]},
                         {"title": "side", "roles": ["x"]}, {"title": "standby", "roles": ["z", "x"]}],
                "leads": {"x": "lead", "z": "x", "y": "lead"}}

    def test_every_place(self):
        got = R.forget_roster(self.roster(), "x")
        self.assertEqual(list(got["sessions"]), ["lead", "y", "z"])
        self.assertEqual(got["tabs"], [{"title": "main", "roles": ["lead", "y"], "rows": [["y"]]},
                                       {"title": "standby", "roles": ["z"]}])      # 空のタブは消す
        self.assertEqual(got["leads"], {"y": "lead"})                              # 鍵か値が x の行を消す
        self.assertNotIn("dup_of", got["sessions"]["y"])
        self.assertEqual(got["sessions"]["z"]["forked_from"], {"role": "x", "session_id": SID_A})  # 分岐元は残す
        R.check_roster(got)

    def test_lead_tab_stays_when_empty(self):
        rost = {"version": R.VERSION, "left": "lead", "sessions": {"x": {"session_id": SID_A}},
                "tabs": [{"title": "main", "roles": ["x"], "rows": [["x"]]}]}
        self.assertEqual(R.forget_roster(rost, "x")["tabs"], [{"title": "main", "roles": [], "rows": []}])

    def test_reopen_command(self):
        e = {"session_id": SID_A, "cwd": "/a b", "config_dir": "/c"}
        self.assertEqual(R.reopen_command(e), f"cd '/a b' && env CLAUDE_CONFIG_DIR=/c claude --resume {SID_A}")
        self.assertEqual(R.reopen_command({"session_id": SID_A}, "/bin/wrap"), f"/bin/wrap --resume {SID_A}")
        self.assertIsNone(R.reopen_command({"session_id": None, "cwd": "/a"}))


class Live(unittest.TestCase):
    ROLE = "dev-c"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        d = self.d = Path(self.tmp.name)
        for sub in ("sessions", "rt", "data", "work", "home", "cdir"):
            (d / sub).mkdir()
        (d / "rt").chmod(0o700)
        self.klog = d / "kitten.log"
        k = d / "kitten"
        k.write_text(FAKE_KITTEN.format(python=sys.executable, log=str(self.klog), ls=str(d / "ls.json")))
        k.chmod(0o755)
        self.conf = {"view": {"left": "lead", "guard": []}, "relay": {"receivers": ["dev-c"]},
                     "browser": {"command": ["true"], "profile_root": str(d / "profiles")}}
        (d / "config.json").write_text(json.dumps(self.conf))
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE", "KITTY", "XDG"))}
        self.env.update(HOME=str(d / "home"), XDG_RUNTIME_DIR=str(d / "rt"), XDG_STATE_HOME=str(d / "state"),
                        XDG_CONFIG_HOME=str(d / "xconf"), XDG_DATA_HOME=str(d / "xdata"),
                        CLAUDE_SESSIONS_DIR=str(d / "sessions"), CLAUDE_PROJECTS_DIR=str(d / "projects"),
                        CLAUDE_KITTY_KITTEN=str(k), CLAUDE_KITTY_CONFIG=str(d / "config.json"),
                        CLAUDE_ROSTER_DIR=str(d / "data"), CLAUDE_ROSTER_WAIT_CMD="claude-wait",
                        CLAUDE_ROSTER_RENAME_LOCK_WAIT="0.3")
        (d / "rt" / f"kitty-{os.getpid()}").write_text("")  # 偽の kitty の socket（名前の pid が生きていればよい）
        self.procs = []
        self.addCleanup(self.stop)
        self.write_ls([win(1, "lead"), win(2, "a")])
        self.rost = {"version": R.VERSION, "saved_at": time.time(), "left": "lead",
                     "sessions": {"lead": {"session_id": SID_L, "cwd": "/w"}, "a": {"session_id": SID_A, "cwd": "/w"},
                                  self.ROLE: {"session_id": SID_C, "cwd": str(d / "work"), "config_dir": str(d / "cdir"),
                                              "sleeping": True, "slept_at": time.time(), "state": "sleeping",
                                              "sleep_place": {"tab": "standby"}}},
                     "tabs": [{"title": "main", "roles": ["lead", "a"], "rows": [["a"]]},
                              {"title": "standby", "roles": [self.ROLE]}],
                     "leads": {self.ROLE: "lead", "a": "lead"}}
        self.put()

    def stop(self):
        for p in self.procs:
            if p.poll() is None:
                p.kill()
            p.communicate()

    def write_ls(self, windows):
        ids = [w["id"] for w in windows]
        pairs = {"one": ids[0]} if len(ids) == 1 else {"one": ids[0], "two": ids[1]}
        (self.d / "ls.json").write_text(json.dumps([{"id": 1, "wm_class": "kitty-claude", "tabs": [
            {"id": 1, "title": "main", "layout": "splits", "windows": windows,
             "groups": [{"id": i, "windows": [i]} for i in ids], "layout_state": {"class": "Splits", "pairs": pairs}}]}]))

    @property
    def path(self):
        return self.d / "data/roster.json"

    def put(self):
        self.path.write_text(json.dumps(self.rost))

    def saved(self):
        return json.loads(self.path.read_text())

    def run_(self, *args, ok=0):
        r = subprocess.run([sys.executable, str(ROOT / "bin/claude-roster"), *args], env=self.env, capture_output=True,
                           text=True, timeout=60)
        self.assertEqual(r.returncode, ok, r.stdout + r.stderr)
        return r

    def assert_refused(self, part, code=3):
        before = {p.name: p.read_bytes() for p in (self.d / "data").iterdir() if p.name != ".lock"}
        r = self.run_("forget", self.ROLE, ok=code)
        self.assertIn(part, r.stderr)
        self.assertEqual(r.stdout, "")
        self.assertEqual({p.name: p.read_bytes() for p in (self.d / "data").iterdir() if p.name != ".lock"}, before)

    def test_forget_sleeping_and_auto_save_does_not_bring_it_back(self):
        r = self.run_("forget", self.ROLE)
        self.assertIn(f"{self.ROLE} を名簿から消した", r.stdout)
        self.assertIn(f"cd {self.d / 'work'} && env CLAUDE_CONFIG_DIR={self.d / 'cdir'} claude --resume {SID_C}", r.stdout)
        self.assertIn("relay.receivers", r.stdout)       # 設定に残っている名前
        self.assertIn("roster.json.1", r.stdout)         # 世代の控えには残る
        self.assertIn(self.ROLE, json.loads((self.d / "data/roster.json.1").read_text())["sessions"])
        for step in ("forget", "save --auto", "save"):
            if step != "forget":
                self.run_(*step.split())
            with self.subTest(after=step):
                rost = R.check_roster(self.saved())
                self.assertEqual(sorted(rost["sessions"]), ["a", "lead"])
                self.assertNotIn(self.ROLE, json.dumps(rost))
                self.assertNotIn(self.ROLE, self.run_("status").stdout)
        self.assertFalse([c for c in self.klog.read_text().splitlines() if "ls" not in json.loads(c)])  # kitty は読むだけ

    def test_leftovers_are_kept_and_listed(self):
        inbox = self.d / "state/claude-kitty/relay/inbox" / self.ROLE
        inbox.mkdir(parents=True)
        (inbox / "20261222T000000000000-local.json").write_text(json.dumps({"body": "b", "from": "local"}))
        prof = self.d / "profiles" / f"role-{self.ROLE}"
        prof.mkdir(parents=True)
        out = self.run_("forget", self.ROLE).stdout
        line = next(x for x in out.splitlines() if "残っているもの" in x)
        self.assertIn("relay の inbox", line)
        self.assertIn(f"role-{self.ROLE}", line)
        self.assertIn("引き継ぐ", line)
        self.assertTrue(prof.is_dir() and list(inbox.iterdir()))

    def test_dry_run_and_json(self):
        before = self.path.read_bytes()
        r = self.run_("forget", self.ROLE, "--dry-run", "--json")
        got = json.loads(r.stdout)
        self.assertEqual((got["ok"], got["dry_run"], got["role"], got["session_id"]), (True, True, self.ROLE, SID_C))
        self.assertIn(SID_C, got["reopen"])
        self.assertEqual(self.path.read_bytes(), before)
        self.assertFalse((self.d / "data/.lock").exists())
        self.assertFalse(json.loads(self.run_("forget", self.ROLE, "--json").stdout)["dry_run"])

    def test_refuses_unknown_role(self):
        del self.rost["sessions"][self.ROLE]
        self.rost["tabs"].pop()
        self.put()
        self.assert_refused("名簿に無い")

    def test_refuses_without_sleeping_mark(self):
        self.rost["sessions"][self.ROLE].pop("sleeping")
        self.put()
        self.assert_refused(f"claude-roster sleep {self.ROLE} で印を付けてから")

    def test_refuses_with_pane(self):
        self.write_ls([win(1, "lead"), win(3, self.ROLE)])
        self.assert_refused("ペインがある")

    def test_refuses_running_conversation(self):
        # kitty の外で、その ID の claude が動いている
        p = subprocess.Popen(["bash", "-c", f"exec -a claude python3 -c 'import time; time.sleep(60)' --resume {SID_C}"])
        self.procs.append(p)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and b"claude\0" not in Path(f"/proc/{p.pid}/cmdline").read_bytes()[:7]:
            time.sleep(0.05)
        st = Path(f"/proc/{p.pid}/stat").read_text().rsplit(")", 1)[1].split()[19]
        (self.d / "sessions" / f"{p.pid}.json").write_text(json.dumps({"pid": p.pid, "sessionId": SID_C, "procStart": st}))
        self.assert_refused("は動いている")

    def test_refuses_during_rename(self):
        for pend in ({"old": self.ROLE, "new": "dev-x"}, {"old": "dev-x", "new": self.ROLE}):
            with self.subTest(pend):
                (self.d / "data/rename.pending.json").write_text(json.dumps(dict(pend, session_id=SID_C)))
                self.assert_refused("付け替えの途中")
        # ほかの役割の付け替えの控えなら、関わらないので消せる
        (self.d / "data/rename.pending.json").write_text(json.dumps({"old": "dev-x", "new": "dev-y"}))
        self.run_("forget", self.ROLE)

    def test_refuses_during_reboot(self):
        (self.d / "rt/claude-roster").mkdir()
        with open(self.d / "rt/claude-roster/reboot.lock", "w") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            self.assert_refused("reboot の最中")

    def test_locked_and_broken_roster(self):
        with open(self.d / "data/.lock", "w") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            self.assert_refused("ロックを取れない", code=1)
        self.path.write_text("{")
        self.assert_refused("名簿を読めない", code=1)
        self.path.unlink()
        self.assert_refused("名簿が無い")

    def test_waiting_wake_and_restore_do_not_open_forgotten_role(self):
        # ロックを待っている間に消された役割を、前に読んだ名簿で開かない
        for args in (["wake", self.ROLE], ["restore", self.ROLE, "--include-sleeping"], ["restore", "--include-sleeping"]):
            with self.subTest(args=args):
                self.put()
                self.klog.write_text("")
                with open(self.d / "data/.lock", "w") as fh:
                    fcntl.flock(fh, fcntl.LOCK_EX)
                    p = subprocess.Popen([sys.executable, str(ROOT / "bin/claude-roster"), *args], env=self.env,
                                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                    self.procs.append(p)
                    self.wait_flock(p.pid)
                    self.path.write_text(json.dumps(R.forget_roster(json.loads(json.dumps(self.rost)), self.ROLE)))
                out, err = p.communicate(timeout=30)
                self.assertNotIn("launch", self.klog.read_text(), out + err)
                self.assertNotIn(self.ROLE, self.saved()["sessions"])

    def wait_flock(self, pid):
        """pid が flock の待ちに入るまで（名簿を読み終えて、ロックで止まったところ）。"""
        deadline = time.monotonic() + 15
        ino = str(os.stat(self.d / "data/.lock").st_ino)
        while time.monotonic() < deadline:
            for line in Path("/proc/locks").read_text().splitlines():
                f = line.split()
                if "->" in f and str(pid) in f and any(x.endswith(":" + ino) for x in f):
                    return
            time.sleep(0.05)
        self.fail("ロックの待ちに入らない")


if __name__ == "__main__":
    unittest.main(verbosity=1)
