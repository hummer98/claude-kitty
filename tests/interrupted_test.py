#!/usr/bin/env python3
"""止めたターン（Esc・許可を断った）の印を外す判定（lib/interrupted.py と claude-state watch）の単体テスト。

偽の記録・偽の sessions・偽の kitten・偽の時計だけを使う（本物の claude・kitty・常駐・記録には触れない）。
記録の pid にはこのテスト自身の pid を使い、その「環境」だけを差し替える（起動時刻は本物なので、照合の道も通る）。"""
import isolate  # noqa: F401  本物の KWin・kitty に届かないように、ほかより先に
import contextlib
import fcntl
import importlib.machinery
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
import interrupted as I  # noqa: E402
import proc  # noqa: E402
from state import transition  # noqa: E402

SID = "sess-1"
T0 = 1000.0  # ターンの始まり。Esc は T0 + 1、判定は T0 + 60 が基本
LATE = T0 + 60
PERM = {"tool_name": "Bash", "tool_input": {"command": "ls"}}


def load_claude_state():
    p = ROOT / "bin" / "claude-state"
    loader = importlib.machinery.SourceFileLoader("claude_state_cli_interrupted", str(p))
    spec = importlib.util.spec_from_loader("claude_state_cli_interrupted", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.t = Path(self.tmp.name)
        self.sock = f"unix:{self.t}/kitty-none"
        self.d = self.t / "claude-state"
        self.sessions = self.t / ".claude" / "sessions"
        self.sessions.mkdir(parents=True)
        self.d.mkdir()
        self.kcalls = self.t / "kitten_calls"
        kit = self.t / "kitten"
        kit.write_text(f"#!{sys.executable}\nimport json, sys\n"
                       f"open({str(self.kcalls)!r}, 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n"
                       "print('[]' if 'ls' in sys.argv else '')\n")
        kit.chmod(0o755)
        self.config = self.t / "config.json"
        self.config.write_text('{"state": {"pending_judge": {"enabled": true}}, "disk_watch": {"enabled": false}}')
        self.env = {"XDG_RUNTIME_DIR": str(self.t), "CLAUDE_KITTY_CONFIG": str(self.config), "HOME": str(self.t),
                    "XDG_CONFIG_HOME": str(self.t), "XDG_STATE_HOME": str(self.t / "st"),
                    "CLAUDE_KITTY_KITTEN": str(kit)}
        self.claude_env = {"HOME": str(self.t)}
        p = mock.patch.object(proc, "environ", lambda pid: self.claude_env)
        p.start()
        self.addCleanup(p.stop)
        self.cs = load_claude_state()

    # ---- 用意 ----
    def record(self, *events, **extra):
        """events（(イベント, 入力, 時刻)）を本物の transition に通した記録を置く。"""
        rec = None
        for ev, payload, at in events or (("UserPromptSubmit", {"prompt": "x"}, T0),):
            rec = transition(rec, ev, payload, at) or rec
        rec.update(session_id=SID, window=4, socket=self.sock, pid=os.getpid(), role="dev")
        rec.update(extra)
        self.save(rec)
        return rec

    def save(self, rec):
        (self.d / f"{rec['session_id']}.json").write_text(json.dumps(rec))

    def session(self, status="idle", at=T0 + 1, where=None, **extra):
        s = {"pid": os.getpid(), "sessionId": SID, "procStart": proc.start_time(os.getpid()), "kind": "interactive",
             "status": status, "statusUpdatedAt": int(at * 1000)}
        s.update(extra)
        s = {k: v for k, v in s.items() if v is not None}
        ((where or self.sessions) / f"{os.getpid()}.json").write_text(json.dumps(s))

    def rec(self, sid=SID):
        p = self.d / f"{sid}.json"
        return json.loads(p.read_text()) if p.exists() else None

    # ---- 動かす ----
    def watch(self, *times, **kw):
        """watch を、渡した時刻ごとに 1 回ずつ回す。"""
        class Stop(Exception):
            pass
        clock, left = iter(times), [len(times)]

        def sleep(_sec):
            left[0] -= 1
            if left[0] <= 0:
                raise Stop
        with contextlib.suppress(Stop):
            self.cs.cmd_watch(self.env, [self.sock], sleep=sleep, now=lambda: next(clock), disk=False, perm=False, **kw)

    def assertStays(self, now=LATE):
        """1 回まわしても、記録のファイルが 1 バイトも変わらない。"""
        p = self.d / f"{SID}.json"
        before = p.read_text() if p.exists() else None
        self.watch(now)
        self.assertEqual(p.read_text() if p.exists() else None, before)


class Clears(Base):
    """受入条件 1: 止めたターンの印が外れる。"""

    def test_esc_becomes_idle_within_ten_seconds(self):
        self.record()
        self.session(at=T0 + 1)
        self.watch(T0 + 2, T0 + 5.9)
        self.assertEqual(self.rec()["state"], "working")  # 落ち着くのを待つ
        self.watch(T0 + 6.1)
        r = self.rec()
        self.assertEqual((r["state"], r["main"], r["seen"]), ("idle", False, True))  # 止めたのは見ている本人: 未読にしない
        self.assertEqual((r["window"], r["socket"], r["pid"]), (4, self.sock, os.getpid()))
        calls = [json.loads(x) for x in self.kcalls.read_text().splitlines()]
        self.assertIn(["@", "--to", self.sock, "set-colors", "--match", "id:4", "background=#000000"], calls)

    def test_denied_permission_and_dismissed_question(self):
        """画面が出ている間（waiting）は残し、Esc のあと（idle。背景のコマンドがあれば shell）は外す。"""
        ask = {"tool_name": "AskUserQuestion", "tool_use_id": "q"}
        for ev, p, st in [(e, p, s) for e, p in (("PermissionRequest", PERM), ("PreToolUse", ask))
                          for s in ("idle", "shell")]:
            with self.subTest(ev, status=st):
                r = self.record(("UserPromptSubmit", {"prompt": "x"}, T0), (ev, p, T0 + 1))
                self.assertEqual(r["state"], "waiting")
                self.session("waiting", at=T0 + 1)
                self.assertStays()
                self.session(st, at=T0 + 5)
                self.watch(LATE)
                self.assertEqual((self.rec()["state"], self.rec()["waits"]), ("idle", {}))

    def test_esc_with_a_background_command(self):
        """背景のコマンドがあると、動作中は busy、Esc のあとは idle でなく shell になる。"""
        self.record()
        self.session("busy", at=T0)
        self.assertStays()
        self.session("shell", at=T0 + 1)
        self.watch(T0 + 5.9)
        self.assertEqual(self.rec()["state"], "working")
        self.watch(T0 + 6.1)
        self.assertEqual((self.rec()["state"], self.rec()["main"]), ("idle", False))

    def test_manual_wait_of_this_turn_and_pending_stay_waiting(self):
        self.record(("UserPromptSubmit", {"prompt": "x"}, T0), ("manual-waiting", {}, T0 + 1))
        self.session(at=T0 + 2)
        self.watch(LATE)
        self.assertEqual((self.rec()["state"], self.rec()["reason"], self.rec()["main"]), ("waiting", "manual", False))
        self.record(("UserPromptSubmit", {"prompt": "x"}, T0 - 9), ("Stop", {}, T0 - 8),
                    ("pending-set", {"items": ["A か B か"]}, T0 - 7), ("UserPromptSubmit", {"prompt": "y"}, T0))
        self.assertEqual(self.rec()["state"], "working")
        self.watch(LATE)
        self.assertEqual((self.rec()["state"], self.rec()["reason"]), ("waiting", "pending"))
        self.assertFalse(self.rec()["pending"]["stale"])

    def test_notice_turn_goes_back_to_what_it_was(self):
        self.record(("UserPromptSubmit", {"prompt": "x"}, T0 - 9), ("Stop", {}, T0 - 8),
                    ("UserPromptSubmit", {"prompt": "x", "_notice": True}, T0))
        self.assertTrue(self.rec()["quiet"])
        self.session(at=T0 + 1)
        self.watch(LATE)
        self.assertEqual((self.rec()["quiet"], self.rec()["state"]), (False, "done"))  # 前の状態（未読）のまま

    def test_foreground_agent_goes_background_agent_stays(self):
        self.record(("UserPromptSubmit", {"prompt": "x"}, T0), ("SubagentStart", {"agent_id": "f"}, T0 + 1),
                    ("SubagentStart", {"agent_id": "b"}, T0 + 1))
        r = self.rec()
        r["agents"]["b"]["bg"] = True
        self.save(r)
        self.session(at=T0 + 2)
        self.watch(LATE)
        self.assertEqual((list(self.rec()["agents"]), self.rec()["main"], self.rec()["state"]), (["b"], False, "working"))

    def test_empty_parked_job_id_is_not_parked(self):
        for v in ("", 0):
            with self.subTest(v):
                self.record()
                self.session(parkedJobId=v)
                self.watch(LATE)
                self.assertEqual(self.rec()["state"], "idle")

    def test_unreadable_environ_falls_back_to_the_watchs_own(self):
        """macOS ではほかのプロセスの環境が読めない（None か空）ことがある: 常駐の環境で決まる置き場を見る。"""
        for env in (None, {}):
            with self.subTest(env):
                self.claude_env = env
                self.record()
                self.session(sessionId="other")
                self.assertStays()  # 照合はそのまま
                self.session()
                self.watch(LATE)
                self.assertEqual(self.rec()["state"], "idle")

    def test_config_dir_of_the_claude(self):
        other = self.t / "proj" / ".config"
        (other / "sessions").mkdir(parents=True)
        self.record()
        self.session("busy")  # 既定の置き場にあっても、その claude の置き場の方を見る
        self.session("idle", where=other / "sessions")
        self.claude_env = {"HOME": str(self.t), "CLAUDE_CONFIG_DIR": str(other)}
        self.watch(LATE)
        self.assertEqual(self.rec()["state"], "idle")


class Keeps(Base):
    """受入条件 2: 動いている・分からないときは何もしない。"""

    def test_status_other_than_stopped(self):
        self.record()
        for st in ("busy", "waiting", "", None, 1):
            with self.subTest(st):
                self.session(st)
                self.assertStays()

    def test_waiting_for_a_subagents_permission(self):
        self.record(("UserPromptSubmit", {"prompt": "x"}, T0), ("SubagentStart", {"agent_id": "f"}, T0 + 1),
                    ("PermissionRequest", dict(PERM, agent_id="f"), T0 + 2))
        self.session("waiting", at=T0 + 2)
        self.assertStays()

    def test_other_session_pid_or_kind(self):
        self.record()
        for extra in ({"sessionId": "other"}, {"pid": os.getppid()}, {"kind": "bg"}, {"kind": None},
                      {"parkedJobId": "j1"}, {"statusUpdatedAt": None}, {"statusUpdatedAt": "1"}):
            with self.subTest(extra):
                self.session(**extra)
                self.assertStays()
        if proc.is_linux():  # procStart は Linux だけで比べる（pid の使い回し）
            self.session(procStart="1")
            self.assertStays()

    def test_unreadable(self):
        self.record()
        self.assertStays()  # sessions のファイルが無い
        f = self.sessions / f"{os.getpid()}.json"
        for text in ("", "[]", '{"status": "idle"'):  # 書き直しの一瞬は空になる
            f.write_text(text)
            self.assertStays()
        self.session()
        self.claude_env = {"HOME": str(self.t), "CLAUDE_CONFIG_DIR": ".config"}  # 相対の置き場は広げられない
        self.assertStays()

    def test_record_without_pid_or_of_another_kitty(self):
        self.session()
        self.record(pid=None)
        self.assertStays()
        self.record(socket="unix:/other/kitty-1")
        self.assertStays()

    def test_finished_turn_is_not_touched(self):
        self.record(("UserPromptSubmit", {"prompt": "x"}, T0), ("Stop", {}, T0 + 1))
        self.session()
        self.assertStays()
        self.assertEqual(self.rec()["state"], "done")

    def test_hook_moved_the_record_recently(self):
        self.record(("UserPromptSubmit", {"prompt": "x"}, T0), ("PermissionRequest", PERM, LATE - 1))
        self.session(at=T0)
        self.assertStays()

    def test_status_in_the_future(self):  # 時計が戻った
        self.record()
        self.session(at=LATE + 100)
        self.assertStays()


class NextTurn(Base):
    """受入条件 3: Esc の直後の次のターンを消さない。"""

    def submit(self, now):
        env = dict(self.env, KITTY_WINDOW_ID="4", KITTY_LISTEN_ON=self.sock, CLAUDE_STATE_SKIP_NESTED_CHECK="1")
        return self.cs.apply("UserPromptSubmit", {"session_id": SID, "prompt": "次"}, env, now=now)

    def test_prompt_right_before_the_check(self):
        """作業中のまま次の文を送ると記録は変わらないが、送った時刻は残り、status が追いつくまで外さない。"""
        self.record()
        self.session(at=T0 + 1)
        self.assertEqual(self.submit(T0 + 5.9), "unchanged")
        r = self.rec()
        self.assertEqual((r["updated"], r["prompt_at"], r["state"]), (T0, T0 + 5.9, "working"))
        self.assertStays(T0 + 6.5)
        self.session("busy", at=T0 + 6.6)
        self.assertStays(LATE)

    def test_the_next_turn_stopped_too(self):
        self.record()
        self.submit(T0 + 3)
        self.session(at=T0 + 3)  # hook の時刻より前に idle になったと書かれても
        self.assertStays(T0 + 7.9)
        self.watch(T0 + 8.1)
        self.assertEqual(self.rec()["state"], "idle")


class Race(Base):
    """ロックの中での読み直し。"""

    def test_lock_taken_waits_for_the_next_round(self):
        self.record()
        self.session()
        with open(self.d / f".{SID}.lock", "w") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            with mock.patch.object(self.cs, "session_lock", wraps=self.cs.session_lock) as lock:
                self.assertStays()
        self.assertEqual([c.kwargs for c in lock.call_args_list], [{"timeout": 0}])  # 待つと色の見張りまで止まる
        self.watch(LATE + 1)
        self.assertEqual(self.rec()["state"], "idle")

    def between(self, change):
        """候補に挙がってから、ロックを取るまでの間に change を挟む。"""
        real = self.cs.session_lock

        def lock(*a, **k):
            change()
            return real(*a, **k)
        with mock.patch.object(self.cs, "session_lock", lock):
            self.watch(LATE)

    def test_became_busy(self):
        self.record()
        self.session()
        self.between(lambda: self.session("busy", at=LATE))
        self.assertEqual(self.rec()["state"], "working")

    def test_cleared_meanwhile(self):
        """/clear で前の記録が消えた: 書き戻さない。新しい会話の記録も消さない。"""
        old = self.record()
        self.session()

        def clear():
            (self.d / f"{SID}.json").unlink()
            self.save(dict(old, session_id="sess-2", state="idle", main=False))
        self.between(clear)
        self.assertIsNone(self.rec())
        self.assertEqual(self.rec("sess-2")["state"], "idle")

    def clear_during(self, name, event):
        """cs.<name> の呼び出しの直前に /clear（前の記録が消え、同じペインに新しい会話の記録）を挟んで event を通す。"""
        old = self.rec()
        real = getattr(self.cs, name)

        def hook(*a, **k):
            if self.rec():
                (self.d / f"{SID}.json").unlink()
                self.save(dict(old, session_id="sess-2", state="idle", main=False))
            return real(*a, **k)
        with mock.patch.object(self.cs, name, hook):
            r = event()
        self.assertEqual(r, "no record")
        self.assertIsNone(self.rec())
        self.assertEqual(self.rec("sess-2")["state"], "idle")
        (self.d / "sess-2.json").unlink()

    def test_cleared_after_the_check_inside_the_lock(self):
        """ロックは会話ごとなので、中で確認したあとにも /clear は入る（_apply の読み直しの前・書く直前）。"""
        events = {"interrupted": lambda: self.cs.apply_interrupted(self.env, SID, [self.sock], LATE),
                  "pending": lambda: self.cs.apply("pending-set", {"session_id": SID, "items": ["A か B か"]},
                                                   self.env, now=LATE)}
        for what, event in events.items():
            for name in ("_apply", "pane_bg"):
                with self.subTest(what, at=name):
                    self.kcalls.unlink() if self.kcalls.exists() else None
                    self.record()
                    r = self.rec()
                    del r["role"]  # 役割の無い記録は、書く前に kitten の ls を呼ぶ
                    self.save(r)
                    self.session()
                    self.clear_during(name, event)
                    if name == "_apply":  # 読み直しで無ければ、kitten も呼ばずに戻る
                        self.assertFalse(self.kcalls.exists())

    def test_after_clear_the_session_id_differs(self):
        self.record()
        self.session(sessionId="sess-2")
        self.assertStays()


class Cli(Base):
    def test_once_only_lists(self):
        self.record()
        self.session()
        before = self.rec()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(self.cs.cmd_watch(self.env, [self.sock], once=True, now=lambda: LATE, disk=False,
                                               perm=False), 0)
        self.assertIn(f"window 4: {SID} 止めたターン", out.getvalue())
        self.assertEqual(self.rec(), before)
        self.assertFalse(self.kcalls.exists())

    def test_off(self):
        self.env["CLAUDE_KITTY_STATE"] = "off"
        self.record()
        self.session()
        self.assertStays()

    def test_one_failure_does_not_stop_the_others(self):
        """判定で落ちる記録・外すところで落ちる記録があっても、残りは外れる。同じ失敗は続くあいだ 1 回だけ書く。"""
        base = self.record()
        self.session()
        # 名前の順で先に来る。同じペインの記録は _apply が片付けるので、別のペインに
        self.save(dict(base, session_id="a-judge", window=10))
        self.save(dict(base, session_id="b-apply", window=11))
        judge, apply = I.candidate, self.cs.apply_interrupted
        text = ["boom"]

        def bad_judge(rec, *a):
            if rec["session_id"] == "a-judge":
                raise RuntimeError(text[0])
            return rec["session_id"] == "b-apply" or judge(rec, *a)

        def bad_apply(env, sid, *a):
            if sid == "b-apply":
                raise RuntimeError("bang")
            return apply(env, sid, *a)

        def later(env, sid, *a):  # 2 回目の途中で文が変わる
            text[0] = "other"
            return bad_apply(env, sid, *a)
        with mock.patch.object(I, "candidate", bad_judge):
            with mock.patch.object(self.cs, "apply_interrupted", bad_apply):
                self.watch(LATE, LATE + 1, LATE + 2)
            self.assertEqual(self.rec()["state"], "idle")
            log = (self.d / "errors.log").read_text()
            self.assertEqual((log.count("a-judge: RuntimeError: boom"), log.count("b-apply: RuntimeError: bang")), (1, 1))
            with mock.patch.object(self.cs, "apply_interrupted", later):
                self.watch(LATE, LATE + 1, LATE + 2)
            self.assertEqual((self.d / "errors.log").read_text().count("a-judge: RuntimeError: other"), 1)

    def test_the_same_failure_after_a_success_is_logged_again(self):
        """続くあいだは 1 回だけでも、いったん直ってからの同じ失敗は、新しい失敗として書く。"""
        self.record()
        self.session("busy")
        judge, rounds = I.candidate, iter((True, True, False, True, True))

        def flaky(*a):
            if next(rounds):
                raise RuntimeError("boom")
            return judge(*a)
        with mock.patch.object(I, "candidate", flaky):
            self.watch(*(LATE + i for i in range(5)))
        self.assertEqual((self.d / "errors.log").read_text().count("RuntimeError: boom"), 2)


@unittest.skipUnless(proc.is_linux(), "別のプロセスの環境と起動時刻を本物で読む（Linux）")
class RealProcess(unittest.TestCase):
    def test_reads_environ_of_the_process(self):
        with tempfile.TemporaryDirectory() as t:
            (Path(t) / "sessions").mkdir()
            p = subprocess.Popen([sys.executable, "-c", "print(1, flush=True); input()"], stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, env=dict(os.environ, CLAUDE_CONFIG_DIR=t))
            try:
                p.stdout.readline()  # exec が済むのを待つ
                s = {"pid": p.pid, "sessionId": SID, "procStart": proc.start_time(p.pid), "kind": "interactive",
                     "status": "idle", "statusUpdatedAt": 1000}
                (Path(t) / "sessions" / f"{p.pid}.json").write_text(json.dumps(s))
                rec = {"session_id": SID, "pid": p.pid, "main": True, "updated": 1}
                self.assertTrue(I.interrupted(rec, 10))
            finally:
                p.communicate(b"\n", timeout=10)
            self.assertFalse(I.interrupted(rec, 10))  # 終わったプロセス


if __name__ == "__main__":
    unittest.main()
