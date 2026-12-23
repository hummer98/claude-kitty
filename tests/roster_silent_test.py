#!/usr/bin/env python3
"""claude-roster: 動いている kitty のどれかが kitten @ に答えないときの単体テスト（本物の kitty・claude・名簿には触らない）。

  python3 tests/roster_silent_test.py

偽の kitty は sleep するだけのプロセス（pid を socket の名前にする）、kitten は socket ごとの答えのファイルを読む偽物。
答えない形は 2 つ: hang（claude-roster の側の上限で切られる）と、kitten 自身が先に諦めた文（すぐ終わるので、待ちに
頼らず確認できる。ほとんどの試験はこちら）。
"""
import isolate  # noqa: F401  本物の KWin・kitty に届かないように、ほかより先に
import argparse
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent

SID_L, SID_A, SID_S = (str(uuid.uuid4()) for _ in range(3))
TIMED_OUT = "Error: read unix @->/x: i/o timeout"

# <socket の名前>.json = ls の答え、.hang = 答えずに眠る、.say = この文を出して失敗する
FAKE_KITTEN = """#!{python}
import json, os, sys, time
a = sys.argv[1:]
base = os.path.join({d!r}, os.path.basename(a[a.index("--to") + 1])) if "--to" in a else ""
open({d!r} + "/kitten.log", "a").write(json.dumps(a) + "\\n")
if os.path.exists(base + ".hang"):
    time.sleep(60)
if os.path.exists(base + ".say"):
    sys.exit(open(base + ".say").read())
if "ls" in a:
    sys.stdout.write(open(base + ".json").read())
if "launch" in a:
    print(90)
"""


def win(wid, role):
    return {"id": wid, "user_vars": {"role": role}, "foreground_processes": [], "cwd": "/w", "columns": 80, "lines": 24}


def ls_of(*roles, cls="kitty-claude"):
    ws = [win(i + 1, r) for i, r in enumerate(roles)]
    pairs = {"one": 1, "two": 2} if len(ws) > 1 else {"one": 1}
    return [{"id": 1, "wm_class": cls, "tabs": [{
        "id": 1, "title": "main", "layout": "splits", "windows": ws, "groups": [{"id": w["id"], "windows": [w["id"]]} for w in ws],
        "layout_state": {"class": "Splits", "pairs": pairs}}]}]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        d = self.d = Path(self.tmp.name)
        for sub in ("sessions", "rt", "data", "home", "work"):
            (d / sub).mkdir()
        (d / "rt").chmod(0o700)
        for name, body in (("kitten", FAKE_KITTEN.format(python=sys.executable, d=str(d))),
                           ("launcher", f"#!/bin/sh\necho 1 >> '{d}/launcher.log'\n")):
            (d / name).write_text(body)
            (d / name).chmod(0o755)
        (d / "config.json").write_text(json.dumps({"view": {"left": "lead", "guard": []}}))
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE", "KITTY", "XDG"))}
        self.env.update(HOME=str(d / "home"), XDG_RUNTIME_DIR=str(d / "rt"), CLAUDE_ROSTER_DIR=str(d / "data"),
                        CLAUDE_SESSIONS_DIR=str(d / "sessions"), CLAUDE_PROJECTS_DIR=str(d / "projects"),
                        CLAUDE_KITTY_CONFIG=str(d / "config.json"), CLAUDE_KITTY_KITTEN=str(d / "kitten"),
                        CLAUDE_ROSTER_LAUNCHER=str(d / "launcher"), CLAUDE_ROSTER_KITTY_WAIT="1",
                        CLAUDE_ROSTER_DETACH="double-fork", CLAUDE_ROSTER_NEW_WAIT="0")

    def kitty(self, ls=None, say=None, hang=False, cls_arg=False):
        """偽の kitty を 1 つ置いて socket の名前を返す。cls_arg: 引数に claude-kitty のクラスを持つ。"""
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"] +
                             (["--class", "kitty-claude"] if cls_arg else []))
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        name = f"kitty-{p.pid}"
        (self.d / "rt" / name).write_text("")
        if ls is not None:
            (self.d / f"{name}.json").write_text(json.dumps(ls))
        if say:
            (self.d / f"{name}.say").write_text(say)
        if hang:
            (self.d / f"{name}.hang").write_text("")
        return name

    def sock(self, name):
        return f"unix:{self.d}/rt/{name}"

    def roster(self, *args, rc=0):
        r = subprocess.run([sys.executable, str(ROOT / "bin/claude-roster"), *args], env=self.env,
                           capture_output=True, text=True, timeout=90)
        self.assertEqual(r.returncode, rc, r.stdout + r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        return r

    def write_roster(self, socket=None):
        rost = {"version": 1, "saved_at": 1.0, "left": "lead", "socket": socket,
                "tabs": [{"title": "main", "roles": ["lead", "a"], "rows": [["a"]]}, {"title": "standby", "roles": ["s"]}],
                "sessions": {"lead": {"session_id": SID_L, "cwd": "/w"}, "a": {"session_id": SID_A, "cwd": "/w"},
                             "s": {"session_id": SID_S, "cwd": "/w", "sleeping": True, "slept_at": 1.0,
                                   "sleep_place": {"tab": "standby"}}}}
        (self.d / "data/roster.json").write_text(json.dumps(rost))

    def saved(self):
        return json.loads((self.d / "data/roster.json").read_text())

    def verbs(self):
        log = self.d / "kitten.log"
        return {json.loads(x)[3] for x in log.read_text().splitlines()} if log.exists() else set()

    def module(self):
        """bin/claude-roster を、この試験の環境で読み込む。"""
        with mock.patch.dict(os.environ, self.env, clear=True):
            loader = importlib.machinery.SourceFileLoader("claude_roster_silent", str(ROOT / "bin/claude-roster"))
            mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
            loader.exec_module(mod)
        mod.ENV = dict(self.env)
        return mod


class UnrelatedSilent(Base):
    """統括のいる kitty が答えていれば、関係の無い kitty が答えなくてもふつうに終わる。"""

    def test_hanging_kitties_are_asked_at_once(self):
        lead = self.kitty(ls_of("lead", "a"))
        for _ in range(4):
            self.kitty(hang=True)
        self.env["CLAUDE_ROSTER_KITTEN_TIMEOUT"] = "3"
        t = time.monotonic()
        self.roster("save", "--auto")
        self.assertLess(time.monotonic() - t, 9)  # 1 つずつなら 12 秒
        self.assertEqual((self.saved()["socket"], sorted(self.saved()["sessions"])), (self.sock(lead), ["a", "lead"]))

    def test_commands_work(self):
        lead = self.kitty(ls_of("lead", "a"))
        self.kitty(say=TIMED_OUT)
        self.write_roster(self.sock(lead))
        self.roster("save")
        self.roster("status")
        self.assertIn("欠けている役割は無い", self.roster("restore").stdout)
        self.assertIn("足す: s", self.roster("wake", "s", "--dry-run").stdout)
        self.roster("new", "n", "--cwd", str(self.d / "work"))
        self.assertIn("n", self.saved()["sessions"])
        for args in (("rename", "s", "s2"), ("forget", "s2")):
            self.assertIn("答えない kitty の中は見ていない", self.roster(*args).stderr)
        self.assertNotIn("s2", self.saved()["sessions"])

    def test_lead_in_another_class(self):
        # 窓のクラスが claude-kitty のものでない kitty でも（macOS など）、答えない側がそのクラスでなければ進める
        self.kitty(ls_of("lead", "a", cls="kitty"))
        self.kitty(say=TIMED_OUT)
        self.roster("save", "--auto")
        self.assertIn("lead", self.saved()["sessions"])


class LeadSilent(Base):
    """統括のいる kitty が見つからず、答えない kitty がある: 「いない」とみなさない。"""

    def refused(self, *args, rc=1):
        before = (self.d / "data/roster.json").read_text()
        r = self.roster(*args, rc=rc)
        self.assertIn("答えない", r.stderr, args)
        self.assertEqual(len(r.stderr.splitlines()), 1, r.stderr)
        self.assertEqual((self.d / "data/roster.json").read_text(), before, args)
        self.assertFalse((self.d / "launcher.log").exists(), args)  # 新しい kitty を開かない
        self.assertLessEqual(self.verbs(), {"ls"}, args)             # 役割を足さない
        return r

    def every_command(self):
        self.assertIn("今回は保存しない", self.refused("save", "--auto", rc=0).stderr)
        for args in (("save",), ("status",), ("restore",), ("restore", "--dry-run"), ("wake", "s"), ("sleep", "a"),
                     ("restart", "a"), ("reboot",), ("fork", "a", "b"), ("new", "n", "--cwd", str(self.d / "work")),
                     ("rename", "s", "s2"), ("forget", "s")):
            with self.subTest(args=args):
                self.refused(*args)

    def test_only_kitty_is_silent(self):
        self.write_roster(self.sock(self.kitty(say=TIMED_OUT)))
        self.every_command()

    def test_other_kitty_has_a_roster_role(self):
        # 前は、名簿の役割がいるだけの別の kitty を選んで、統括のいない名簿で上書きしていた
        self.kitty(ls_of("a"))
        self.kitty(say=TIMED_OUT)
        self.write_roster()
        self.every_command()

    def test_hang(self):
        self.write_roster(self.sock(self.kitty(hang=True)))
        self.env["CLAUDE_ROSTER_KITTEN_TIMEOUT"] = "0.3"
        self.refused("save", "--auto", rc=0)
        self.refused("restore")

    def test_full_backlog_is_silent_but_refused_socket_is_absent(self):
        k = self.kitty(say="Error: Failed to connect: dial unix /x: connect: resource temporarily unavailable")
        self.write_roster(self.sock(k))
        self.refused("restore")
        # 落ちて残った socket（つながらない）は、今までどおり「無い」
        (self.d / f"{k}.say").write_text("Error: Failed to connect: dial unix /x: connect: connection refused")
        self.assertIn("対象の kitty が無い", self.roster("save", "--auto").stderr)
        self.roster("restore", rc=1)  # 偽の起動役は kitty を出さないので、見つからずに終わる
        self.assertTrue((self.d / "launcher.log").exists())

    def test_same_role_name_in_a_test_kitty(self):
        # 同じ役割名の試験用の kitty（別のクラス）だけが答えた: 本物が答えていないので、そちらで上書きしない
        self.kitty(ls_of("lead", cls="kitty-test"))
        self.kitty(say=TIMED_OUT, cls_arg=True)
        self.write_roster()
        self.refused("save", "--auto", rc=0)

    def test_roster_kitty_is_silent(self):
        # クラスで見分けられなくても、名簿を保存した kitty が答えないなら、同じ役割名の別の kitty で上書きしない
        self.kitty(ls_of("lead", cls="kitty-test"))
        k = self.kitty(say=TIMED_OUT)
        self.write_roster(self.sock(k))
        self.refused("save", "--auto", rc=0)


class To(Base):
    def test_to_silent(self):
        k = self.kitty(say=TIMED_OUT)
        self.write_roster()
        self.assertIn("に繋がらない", self.roster("save", "--to", self.sock(k), rc=1).stderr)
        self.assertIn("に繋がらない", self.roster("save", "--auto", "--to", self.sock(k)).stderr)
        self.assertIsNone(self.saved()["socket"])  # 書き直していない

    def test_to_answering_ignores_others(self):
        lead = self.kitty(ls_of("lead", "a"))
        self.write_roster(self.sock(self.kitty(say=TIMED_OUT)))
        self.roster("save", "--to", self.sock(lead))
        self.assertEqual(self.saved()["socket"], self.sock(lead))
        self.roster("save", "--auto")  # 名簿の kitty が変わったので、次からは --to が要らない


class RebootRestore(Base):
    """reboot の作業プロセスの restore（exclude つき）と確認。"""

    def restore(self, mod, exclude):
        self.write_roster()
        ns = argparse.Namespace(roles=None, source=None, dry_run=False, include_absent=False, include_sleeping=False,
                                force=True, to=None, exclude=exclude, started=None, launched=False, arranged=None)
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            try:
                mod.restore(ns, mod.load_view_config(mod.ENV), mod.roster_conf(), self.saved())
            except SystemExit:
                pass  # 偽の起動役は kitty を出さない
        return (self.d / "launcher.log").exists()

    def test_new_silent_kitty_stops_second_launch(self):
        mod = self.module()
        self.kitty(say=TIMED_OUT)
        for _ in range(2):  # 作業プロセスは同じプロセスで試し直す（前の回が名簿のロックを持ったままだと進めない）
            with self.assertRaises(mod.NoAnswer):
                self.restore(mod, set())
        self.assertFalse((self.d / "launcher.log").exists())

    def test_silent_kitty_from_before_does_not_block(self):
        mod = self.module()
        k = self.kitty(say=TIMED_OUT)
        self.assertTrue(self.restore(mod, {self.sock(k)}))
        self.assertEqual(self.verbs(), set())  # 前からある kitty には聞かない（答えを待たない）

    def test_check_says_silent(self):
        mod = self.module()
        self.kitty(say=TIMED_OUT)
        self.write_roster()
        _, bad, _ = mod.RebootWorker.check(None, self.saved(), ["lead"], None, {"pinned": []}, set())
        self.assertEqual(bad, [("lead", "kitty が答えない")])


if __name__ == "__main__":
    unittest.main()
