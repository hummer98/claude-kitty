#!/usr/bin/env python3
"""許可の待ちの知らせ（lib/permwatch.py・config の permission_watch・claude-state watch・doctor）の単体テスト。

偽の記録・偽の送り先・偽の時計だけを使う（本物の relay の受信箱・kitty・常駐には触れない）。"""
import isolate  # noqa: F401  本物の KWin・kitty に届かないように、ほかより先に
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
import permwatch as PW  # noqa: E402
from config import DEFAULT_PERMISSION_WATCH, load_permission_watch_config  # noqa: E402

SECRET = "SECRET_TOKEN=xyz"
KEY = "perm:main:abc123def456"  # 待ちの鍵（入力のハッシュの頭を含む）。本文・ログ・印のどこにも出さない
SOCK = "unix:/fake/kitty-1"


def load_claude_state():
    p = ROOT / "bin" / "claude-state"
    loader = importlib.machinery.SourceFileLoader("claude_state_cli_perm", str(p))
    spec = importlib.util.spec_from_loader("claude_state_cli_perm", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def record(sid="s1", role="dev-a", window=4, at=1000, key=KEY, tool="Bash", agent=None, **extra):
    w = {"kind": "permission", "agent": agent, "at": at}
    if tool:
        w["tool"] = tool
    rec = {"session_id": sid, "state": "waiting", "socket": SOCK, "waits": {key: w},
           "tool_input": {"command": SECRET}}  # 記録にあっても、どこにも出さないこと
    if role is not None:
        rec["role"] = role
    if window is not None:
        rec["window"] = window
    rec.update(extra)
    return rec


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.t = Path(self.tmp.name)
        self.records = [record()]
        self.sent, self.logs = [], []
        self.state_file = self.t / "perm" / "state.json"
        self.pw = self.make()

    def make(self, minutes=5, master="main", send=None):
        return PW.PermWatch({}, {"enabled": True, "minutes": minutes}, master, read=lambda: list(self.records),
                            alive=lambda e: True, send=send or self.send, log=self.logs.append,
                            state_file=self.state_file)

    def send(self, role, text):
        self.sent.append((role, text))
        return True, "ok"


class Config(unittest.TestCase):
    """A1: 設定の読み込み。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "c.json"

    def load(self, section):
        self.path.write_text(json.dumps({"permission_watch": section}))
        return load_permission_watch_config({}, self.path)

    def test_defaults(self):
        self.assertEqual(load_permission_watch_config({}, self.path), {"enabled": False, "minutes": 5})  # ファイルなし
        self.assertEqual(DEFAULT_PERMISSION_WATCH, {"enabled": False, "minutes": 5})
        self.path.write_text('{"permission_watch": null}')
        self.assertEqual(load_permission_watch_config({}, self.path), {"enabled": False, "minutes": 5})
        self.assertEqual(self.load({"enabled": True, "minutes": 1440}), {"enabled": True, "minutes": 1440})
        self.assertEqual(self.load({"enabled": True, "minutes": 2.5})["minutes"], 2.5)

    def test_errors(self):
        for bad in ({"minute": 5}, {"minutes": 0}, {"minutes": True}, {"minutes": "5"}, {"minutes": 1441},
                    {"enabled": "yes"}, {"enabled": None}):
            with self.assertRaises(ValueError, msg=bad):
                self.load(bad)
        self.path.write_text('{"permission_watch": [1]}')
        with self.assertRaises(ValueError):
            load_permission_watch_config({}, self.path)

    def test_example_and_docs(self):
        self.assertEqual(load_permission_watch_config({}, ROOT / "config.example.json"), DEFAULT_PERMISSION_WATCH)
        doc = (ROOT / "docs/config.md").read_text()
        self.assertIn("## permission_watch", doc)
        for k in DEFAULT_PERMISSION_WATCH:
            self.assertIn(f"`{k}`", doc.split("## permission_watch", 1)[1].split("\n## ", 1)[0])


class OnceAfterMinutes(Base):
    """A3・A4・A5・A6: minutes 分で 1 回だけ。本文に秘密が無い。印で起動し直しても繰り返さない。解消で印が消える。"""

    def test_fires_once_after_minutes(self):
        self.assertEqual(self.pw.check(1299), 0)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.pw.check(1300), 1)
        self.assertEqual(self.pw.check(1400), 0)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0][0], "main")

    def test_body_has_role_tool_time_but_no_secret(self):
        import time
        self.pw.check(1300)
        body = self.sent[0][1]
        self.assertIn("dev-a", body)
        self.assertIn("Bash", body)
        t = time.localtime(1000)
        self.assertIn(f"待ち始め {t.tm_mon}/{t.tm_mday} {t.tm_hour:02d}:{t.tm_min:02d}", body)
        self.assertIn("5 分以上", body)
        self.assertNotIn("サブエージェント", body)
        stored = self.state_file.read_text()
        for where in (body, stored, "\n".join(self.logs)):
            self.assertNotIn(SECRET, where)
            self.assertNotIn(KEY, where)
            self.assertNotIn("abc123def456", where)
        # 送れなかったときのログにも出ない
        self.records = [record(sid="s2", at=1100)]
        pw = self.make(send=lambda r, x: (False, "受け取らない"))
        pw.check(1500)
        self.assertTrue(self.logs)
        for line in self.logs:
            self.assertNotIn(SECRET, line)
            self.assertNotIn(KEY, line)
        self.assertEqual(json.loads(stored), {"fired": [PW.mark_of("s1", KEY, 1000)]})  # 組の sha1 だけ

    def test_restart_keeps_marks(self):
        self.pw.check(1300)
        pw2 = self.make()
        self.assertEqual(pw2.check(1400), 0)
        self.assertEqual(len(self.sent), 1)

    def test_resolved_then_new_wait_fires_again(self):
        self.pw.check(1300)
        self.records = []  # 待ちが外れた
        self.pw.check(1310)
        self.assertEqual(len(json.loads(self.state_file.read_text())["fired"]), 1)  # 1 回だけでは消さない
        self.pw.check(1315)
        self.assertEqual(json.loads(self.state_file.read_text()), {"fired": []})
        self.records = [record(at=2000)]  # 同じ鍵で新しい待ち
        self.assertEqual(self.pw.check(2299), 0)
        self.assertEqual(self.pw.check(2300), 1)
        self.assertEqual(len(self.sent), 2)
        self.records = []
        self.assertEqual(self.pw.check(5000), 0)
        self.assertEqual(len(self.sent), 2)

    def test_future_and_bad_at_are_skipped(self):
        self.records = [record(at=9999), record(sid="s2", at="1000"), record(sid="s3", at=True)]
        self.assertEqual(self.pw.check(5000), 0)
        self.assertEqual(self.sent, [])

    def test_many_in_one_message(self):
        self.records = [record(), record(sid="s2", role="dev-b", at=900, tool=None)]
        self.assertEqual(self.pw.check(1300), 2)
        [(_r, body)] = self.sent
        lines = body.splitlines()
        self.assertEqual(len(lines), 2)
        self.assertIn("役割 dev-b のツール不明", lines[0])  # 古い順
        self.assertIn("役割 dev-a のツール Bash", lines[1])

    def test_dead_record_drops_mark(self):
        self.pw.check(1300)
        pw = PW.PermWatch({}, {"enabled": True, "minutes": 5}, "main", read=lambda: list(self.records),
                          alive=lambda e: False, send=self.send, log=self.logs.append, state_file=self.state_file)
        pw.check(1310)
        pw.check(1315)
        self.assertEqual(pw.fired, set())

    def test_one_missed_check_does_not_fire_again(self):
        self.pw.check(1300)
        self.records = []  # 1 回の見回りだけ見えなかった（alive が一瞬はずれたなど）
        self.pw.check(1305)
        self.records = [record()]  # 同じ待ちが戻った
        self.assertEqual(self.pw.check(1310), 0)
        self.records = []
        self.pw.check(1315)
        self.records = [record()]  # 数えたのは続けての回数だけ（間に見えたら数え直す）
        self.assertEqual(self.pw.check(1320), 0)
        self.assertEqual(len(self.sent), 1)

    def test_two_missed_checks_then_new_at_fires(self):
        self.pw.check(1300)
        self.records = []
        self.pw.check(1305)
        self.pw.check(1310)
        self.assertEqual(self.pw.fired, set())
        self.records = [record(at=1400)]  # 同じ鍵で新しい待ち
        self.assertEqual(self.pw.check(1699), 0)
        self.assertEqual(self.pw.check(1700), 1)
        self.assertEqual(len(self.sent), 2)

    def test_unwritable_state_kept_in_memory(self):
        blocker = self.t / "file"
        blocker.write_text("")
        pw = PW.PermWatch({}, {"enabled": True, "minutes": 5}, "main", read=lambda: list(self.records),
                          alive=lambda e: True, send=self.send, log=self.logs.append,
                          state_file=blocker / "sub" / "state.json")
        self.assertEqual(pw.check(1300), 1)
        self.assertEqual(pw.check(1400), 0)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(len([x for x in self.logs if "書けない" in x]), 1)


class Master(Base):
    """A7: 統括の待ちは送らない。サブエージェントの待ちは送る。"""

    def test_master_wait_is_skipped(self):
        self.records = [record(role="main")]
        self.assertEqual(self.pw.check(1300), 0)
        self.assertEqual(self.sent, [])

    def test_subagent_wait_is_sent(self):
        self.records = [record(agent="agent-1")]
        self.assertEqual(self.pw.check(1300), 1)
        self.assertIn("（サブエージェントの待ち）", self.sent[0][1])

    def test_master_from_view_left(self):
        with tempfile.TemporaryDirectory() as t:
            cfg = Path(t) / "c.json"
            cfg.write_text(json.dumps({"view": {"left": "lead"}, "permission_watch": {"enabled": True}}))
            env = {"XDG_RUNTIME_DIR": t, "CLAUDE_KITTY_CONFIG": str(cfg), "HOME": t}
            pw = load_claude_state().make_perm_watch(env)
            self.assertEqual(pw.master, "lead")
            pw.read, pw.alive = (lambda: [record(role="lead")]), (lambda e: True)
            pw.send = self.send
            self.assertEqual(pw.check(1300), 0)
            self.assertEqual(self.sent, [])

    def test_broken_waits_config_logs_once(self):
        with tempfile.TemporaryDirectory() as t:
            cfg = Path(t) / "c.json"
            cfg.write_text(json.dumps({"waits": {"master_role": "bad name!"}, "permission_watch": {"enabled": True}}))
            env = {"XDG_RUNTIME_DIR": t, "CLAUDE_KITTY_CONFIG": str(cfg), "HOME": t}
            pw = load_claude_state().make_perm_watch(env)
            self.assertIsNone(pw.master)
            pw.read, pw.alive, pw.send = (lambda: [record(), record(sid="s2")]), (lambda e: True), self.send
            pw.check(1300)
            pw.read = lambda: [record(), record(sid="s2"), record(sid="s3")]
            pw.check(1400)
            self.assertEqual(self.sent, [])
            log = (Path(t) / "claude-state" / "errors.log").read_text()
            self.assertEqual(log.count("統括を決められない"), 1)
            self.assertEqual(pw.fired, set())  # 送っていない待ちに印を付けない（設定を直して起動し直せば知らせる）


class TabLeads(Base):
    """届け先を、待ちの役割のいたタブの統括（名簿の leads）にする。届け先ごとに 1 通。"""

    ROUTES = {"dev-c": ("lead-b", None), "dev-d": ("lead-b", None), "dev-e": ("lead-e", None)}

    def make(self, minutes=5, master="main", send=None, route=None):
        return PW.PermWatch({}, {"enabled": True, "minutes": minutes}, master, read=lambda: list(self.records),
                            alive=lambda e: True, send=send or self.send, log=self.logs.append,
                            state_file=self.state_file,
                            route=route or (lambda role: self.ROUTES.get(role, (master, None))))

    def test_perm_routes_to_tab_lead(self):
        self.records = [record(role="dev-c")]
        self.assertEqual(self.pw.check(1300), 1)
        self.assertEqual([to for to, _ in self.sent], ["lead-b"])
        self.assertIn("役割 dev-c のツール Bash", self.sent[0][1])

    def test_perm_groups_by_lead(self):
        self.records = [record(sid="s1", role="dev-c", at=1000), record(sid="s2", role="dev-e", at=1001),
                        record(sid="s3", role="dev-d", at=1002), record(sid="s4", role="dev-a", at=1003)]
        self.assertEqual(self.pw.check(1400), 4)
        self.assertEqual([to for to, _ in self.sent], ["lead-b", "lead-e", "main"])  # いちばん早い待ちの順
        self.assertEqual(self.sent[0][1].count("\n"), 1)  # dev-c と dev-d の 2 行を 1 通に
        self.assertEqual(self.pw.check(1500), 0)          # 知らせ済み

    def test_perm_send_failure_to_one_lead_keeps_others(self):
        def send(role, text):
            self.sent.append((role, text))
            return (role != "lead-b"), "断られた"
        self.pw = self.make(send=send)
        self.records = [record(sid="s1", role="dev-c"), record(sid="s2", role="dev-e", at=1001)]
        self.assertEqual(self.pw.check(1400), 1)
        self.assertEqual(len([x for x in self.logs if "lead-b" in x]), 1)
        self.assertEqual(self.pw.check(1500), 0)  # 送り直さない（今までどおり）

    def test_perm_lead_note_is_prefixed(self):
        self.pw = self.make(route=lambda role: ("main", "名簿の統括 lead-b は relay.receivers に無いので waits.master_role の main へ回した"))
        self.records = [record(role="dev-c")]
        self.pw.check(1300)
        self.assertEqual(self.sent[0][0], "main")
        self.assertTrue(self.sent[0][1].startswith("名簿の統括 lead-b は relay.receivers に無いので"), self.sent[0][1])

    def test_perm_lead_own_wait_goes_to_master(self):
        # タブの統括自身の待ちは外さず、waits.master_role へ（今までどおり。route は waits.lead_for = 自分自身なら master）
        self.pw = self.make(route=None)
        self.pw.route = lambda role: ("main", None) if role == "lead-b" else self.ROUTES.get(role, ("main", None))
        self.records = [record(role="lead-b")]
        self.assertEqual(self.pw.check(1300), 1)
        self.assertEqual(self.sent[0][0], "main")

    def test_route_not_called_without_due_waits(self):
        calls = []
        self.pw = self.make(route=lambda role: calls.append(role) or ("main", None))
        self.records = [record(role="dev-c", at=1290)]
        self.assertEqual(self.pw.check(1300), 0)
        self.assertEqual(calls, [])  # 知らせる待ちが無ければ名簿を読まない

    def test_perm_preview_shows_lead(self):
        self.records = [record(role="dev-c", at=0), record(sid="s2", role="dev-a", at=0), record(sid="s3", role="main", at=0)]
        rows = self.pw.preview(600)
        self.assertEqual([r[6] for r in rows], ["lead-b", None, None])
        self.assertEqual(self.sent, [])


class TabLeadsRoster(unittest.TestCase):
    """名簿（一時の HOME の roster.json）から引く、既定の届け先（waits.lead_for）。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        t = Path(self.tmp.name)
        self.cfg = t / "c.json"
        (t / "run" / "claude-state").mkdir(parents=True)
        self.env = {"HOME": str(t), "CLAUDE_KITTY_CONFIG": str(self.cfg), "XDG_STATE_HOME": str(t / "st"),
                    "XDG_RUNTIME_DIR": str(t / "run"), "PATH": "/usr/bin:/bin"}
        d = t / ".local" / "share" / "claude-kitty"
        d.mkdir(parents=True)
        (d / "roster.json").write_text(json.dumps({"version": 1, "left": "main", "tabs": [], "sessions": {},
                                                   "leads": {"dev-c": "lead-b", "lead-b": "lead-b"}}))
        self.sent = []

    def write_cfg(self, receivers):
        self.cfg.write_text(json.dumps({"view": {"left": "main"}, "relay": {"receivers": receivers},
                                        "permission_watch": {"enabled": True, "minutes": 5}}))

    def watch(self):
        pw = load_claude_state().make_perm_watch(self.env)
        pw.read, pw.alive = (lambda: [record(role="dev-c")]), (lambda e: True)
        pw.send = lambda role, text: self.sent.append((role, text)) or (True, "ok")
        return pw

    def test_tab_lead_absent_falls_back_to_master(self):
        self.write_cfg(["main", "lead-b"])
        self.assertEqual(self.watch().check(1300), 1)  # lead-b のセッションが無い（記録が無い）
        self.assertEqual(self.sent[0][0], "main")
        self.assertTrue(self.sent[0][1].startswith("名簿の統括 lead-b は不在（動いているセッションが無い）なので"
                                                   " waits.master_role の main へ回した。"), self.sent[0][1])

    def test_tab_lead_not_receiver_falls_back(self):
        self.write_cfg(["main"])
        self.watch().check(1300)
        self.assertEqual(self.sent[0][0], "main")
        self.assertIn("名簿の統括 lead-b は relay.receivers に無いので", self.sent[0][1])

    def test_tab_lead_alive_gets_it(self):
        import waits as W
        self.write_cfg(["main", "lead-b"])
        pw = self.watch()
        pw.route = lambda role: W.lead_for(self.env, "main", ["main", "lead-b"], role, alive=lambda env, r: "socket")
        pw.check(1300)
        self.assertEqual(self.sent[0][0], "lead-b")
        self.assertTrue(self.sent[0][1].startswith("許可の確認が"), self.sent[0][1])

    def test_no_roster_unchanged(self):
        self.write_cfg(["main", "lead-b"])
        (Path(self.env["HOME"]) / ".local/share/claude-kitty/roster.json").unlink()
        self.watch().check(1300)
        self.assertEqual(self.sent[0][0], "main")
        self.assertTrue(self.sent[0][1].startswith("許可の確認が"))


class UnknownRole(Base):
    """A13: 役割の無い記録の本文。"""

    def test_window_and_session(self):
        self.records = [record(sid="abcdef0123456789", role=None, window=12),
                        record(sid="0123456789abcdef", role=None, window=None, at=1001)]
        self.pw.check(1400)
        body = self.sent[0][1]
        self.assertIn("役割不明（kitty のペイン 12）のツール Bash", body)
        self.assertIn("役割不明（セッション 01234567）のツール Bash", body)


class Focus(Base):
    """A8: そのペインのフォーカスが入った・出た時刻から数え直す。最初の観測と ls の失敗のあとは数えない。"""

    def setUp(self):
        super().setUp()
        from statewatch import RcError, Watch
        from state import merge_colors
        self.RcError = RcError
        self.d = self.t / "state"
        self.d.mkdir()
        self.lss = {}
        self.watch = Watch(self.d, merge_colors(None), "#232627", ls=self.ls, get_bg=lambda s, w: None,
                           set_bg=lambda s, w, b: True, log=self.logs.append, alive=lambda e: True,
                           repaint=False, on_focus=self.pw.touch)

    def ls(self, sock):
        v = self.lss.get(sock)
        if v is None:
            raise self.RcError("refused")
        return v

    def view(self, wid, front=True):
        wins = [{"id": w, "is_focused": w == wid, "is_active": w == wid} for w in (4, 5)]
        return [{"id": 1, "is_focused": front, "tabs": [{"id": 1, "is_active": True, "windows": wins}]}]

    def at(self, t, wid=None, front=True, fail=False):
        self.lss = {} if fail else {SOCK: self.view(wid, front)}
        self.watch.tick([SOCK], t)

    def expect(self, quiet, fires):
        self.assertEqual(self.pw.check(quiet), 0)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.pw.check(fires), 1)

    def test_enter_pane(self):
        self.at(990, 5)
        self.at(1200, 4)  # 入った
        self.expect(1300, 1500)

    def test_leave_pane(self):
        self.at(990, 4)
        self.at(1200, 5)  # 出た
        self.expect(1499, 1500)

    def test_other_app(self):
        self.at(990, 4)
        self.at(1200, 4, front=False)  # ほかのアプリへ移った
        self.expect(1300, 1500)

    def test_first_observation_does_not_move(self):
        self.at(1200, 4)  # 起動のときの最初の観測
        self.assertEqual(self.pw.check(1300), 1)

    def test_after_ls_failure_does_not_move(self):
        self.at(990, 5)
        self.at(1100, fail=True)
        self.at(1200, 4)  # ls の失敗から戻った最初の観測
        self.assertEqual(self.pw.check(1300), 1)

    def test_other_pane_does_not_move(self):
        self.lss = {SOCK: [{"id": 1, "is_focused": True, "tabs": [{"id": 1, "is_active": True, "windows": [
            {"id": w, "is_focused": w == f, "is_active": w == f} for w in (5, 6)]}]}] for f in (5,)}
        self.watch.tick([SOCK], 990)
        self.lss = {SOCK: [{"id": 1, "is_focused": True, "tabs": [{"id": 1, "is_active": True, "windows": [
            {"id": w, "is_focused": w == 6, "is_active": w == 6} for w in (5, 6)]}]}]}
        self.watch.tick([SOCK], 1200)  # 5 → 6 は、ペイン 4 の待ちに関係しない
        self.assertEqual(self.pw.check(1300), 1)

    def test_windowless_record_counts_from_at(self):
        self.records = [record(window=None)]
        self.at(990, 5)
        self.at(1200, 4)
        self.assertEqual(self.pw.check(1300), 1)

    def test_touch_failure_does_not_stop_watch(self):
        def boom(*a):
            raise RuntimeError("x")
        self.watch.on_focus = boom
        self.at(990, 5)
        self.at(1200, 4)
        self.assertEqual(self.watch.focus[SOCK][0], 4)
        self.assertTrue(any("フォーカスの知らせに失敗" in x for x in self.logs))


class RelayDelivery(unittest.TestCase):
    """A9: relay の受け口。receivers に統括が無ければ receive を呼ばず、ログは 1 行。受け取れたら via claude-state。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        t = Path(self.tmp.name)
        self.cfg = t / "c.json"
        (t / "run").mkdir()
        self.env = {"HOME": str(t), "CLAUDE_KITTY_CONFIG": str(self.cfg), "XDG_STATE_HOME": str(t / "st"),
                    "XDG_RUNTIME_DIR": str(t / "run"), "PATH": "/usr/bin:/bin"}
        self.sdir = t / "run" / "claude-state"
        self.sdir.mkdir()
        self.errors = self.sdir / "errors.log"

    def put(self, rec):
        (self.sdir / f"{rec['session_id']}.json").write_text(json.dumps(rec))

    def write_cfg(self, receivers):
        self.cfg.write_text(json.dumps({"view": {"left": "main"}, "relay": {"receivers": receivers},
                                        "permission_watch": {"enabled": True, "minutes": 5}}))

    def test_not_in_receivers(self):
        import relay as R
        self.write_cfg(["dev-b"])
        self.put(record())
        pw = load_claude_state().make_perm_watch(self.env)
        pw.check(1300)
        self.put(record(sid="s2", at=1100))
        pw.check(1400)
        lines = [x for x in self.errors.read_text().splitlines() if "perm:" in x]
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("relay.receivers に無い", lines[0])
        self.assertFalse(R.inbox_dir(self.env, "main").exists())  # receive を呼んでいない

    def test_delivered_with_via(self):
        import relay as R
        self.write_cfg(["main"])
        self.put(record())
        pw = load_claude_state().make_perm_watch(self.env)
        self.assertEqual(pw.check(1300), 1)
        [rec] = R.inbox_items(self.env, "main")
        self.assertEqual(rec["via"], "claude-state")
        self.assertIn("dev-a", rec["body"])
        self.assertNotIn(SECRET, rec["body"])
        f = R.frame(rec, receivers=["main"])
        self.assertTrue(f.startswith('<relay-message from="claude-state"'), f[:60])
        self.assertIn('reply_note="返信不要"', f)
        text, _n = R.compose([rec])
        self.assertIn(R.NOTICE_TOOL, text)
        self.assertNotIn(SECRET, json.dumps(json.loads((R.state_root(self.env) / "log.jsonl").read_text().splitlines()[-1])))


class Clip(unittest.TestCase):
    """本文を relay.max_bytes に収める（行の途中で切らず、「ほか N 件」を添える）。"""

    def test_clip_whole_lines(self):
        lines = [PW.line_of({"role": f"dev-{i}", "window": 4, "sid": "s", "agent": False, "tool": "Bash",
                             "at": 1000.0}, 5) for i in range(5)]
        text = "\n".join(lines)
        self.assertEqual(PW.clip_lines(text, 100000), text)
        one = len(lines[0].encode("utf-8"))
        out = PW.clip_lines(text, one * 2 + 80)
        self.assertLessEqual(len(out.encode("utf-8")), one * 2 + 80)
        got = out.split("\n")
        self.assertEqual(got[:2], lines[:2])  # 入った行はそのまま
        self.assertEqual(got[2], "（ほか 3 件。長いので省いた）")
        self.assertEqual(PW.clip_lines(text, 100), "（ほか 5 件。長いので省いた）")
        self.assertLessEqual(len(PW.clip_lines(text, 10).encode("utf-8")), 10)  # 要約も入らない上限でも超えない

    def test_relay_send_clips_to_max_bytes(self):
        import relay as R
        with tempfile.TemporaryDirectory() as t:
            (Path(t) / "run").mkdir()
            cfg = Path(t) / "c.json"
            cfg.write_text(json.dumps({"relay": {"receivers": ["main"], "max_bytes": 300}}))
            env = {"HOME": t, "CLAUDE_KITTY_CONFIG": str(cfg), "XDG_STATE_HOME": t + "/st", "XDG_RUNTIME_DIR": t + "/run"}
            text = "\n".join(PW.line_of({"role": f"dev-{i}", "window": 4, "sid": "s", "agent": False, "tool": "Bash",
                                         "at": 1000.0}, 5) for i in range(4))
            ok, how = PW.relay_send(env, "main", text)
            self.assertTrue(ok, how)
            [rec] = R.inbox_items(env, "main")
            self.assertLessEqual(len(rec["body"].encode("utf-8")), 300)
            self.assertRegex(rec["body"], r"（ほか [0-9]+ 件。長いので省いた）$")


class StateTool(unittest.TestCase):
    """A10: PermissionRequest の待ちにツール名だけを残す。"""

    def test_tool_name_kept_input_not(self):
        from state import transition
        r = transition(None, "PermissionRequest", {"tool_name": "Bash", "tool_input": {"command": SECRET}}, 10)
        [w] = r["waits"].values()
        self.assertEqual(w["tool"], "Bash")
        self.assertEqual(w["kind"], "permission")
        self.assertNotIn(SECRET, json.dumps(r))
        r = transition(None, "PermissionRequest", {"tool_name": "mcp__srv__do-it.x:y", "tool_input": {}}, 10)
        self.assertEqual(list(r["waits"].values())[0]["tool"], "mcp__srv__do-it.x:y")

    def test_bad_names_not_kept(self):
        from state import transition
        for bad in ("rm -rf /", "x" * 129, "", None, 5, "ツール"):
            r = transition(None, "PermissionRequest", {"tool_name": bad, "tool_input": {}}, 10)
            [w] = r["waits"].values()
            self.assertNotIn("tool", w, bad)

    def test_permnote_has_no_tool(self):
        from state import transition
        r = transition(None, "Notification", {"notification_type": "permission_prompt"}, 10)
        self.assertTrue(all("tool" not in w for w in r["waits"].values()))

    def test_post_tool_use_still_clears(self):
        from state import transition
        p = {"tool_name": "Bash", "tool_input": {"command": "ls"}}
        r = transition(None, "PermissionRequest", p, 10)
        r = transition(r, "PostToolUse", p, 11)
        self.assertEqual(r["waits"], {})


class WatchCli(unittest.TestCase):
    """A2・A11・P13: watch の中での動き。"""

    class Disk:
        def due(self, mono):
            return False

    def env(self, t, cfg):
        return {"XDG_RUNTIME_DIR": t, "CLAUDE_KITTY_CONFIG": str(cfg), "XDG_CONFIG_HOME": t, "HOME": t,
                "XDG_STATE_HOME": t + "/st"}

    def test_off_by_default(self):
        with tempfile.TemporaryDirectory() as t:
            cs = load_claude_state()
            env = self.env(t, Path(t) / "none.json")
            self.assertIsNone(cs.make_perm_watch(env))
            sdir = Path(t) / "claude-state"
            sdir.mkdir()
            (sdir / "s1.json").write_text(json.dumps(record(at=0)))
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(cs.cmd_watch(env, ["unix:" + t + "/none"], once=True, disk=self.Disk()), 0)
            self.assertNotIn("perm", out.getvalue())
            self.assertFalse((Path(t) / "claude-perm-watch").exists())
            self.assertFalse((Path(t) / "st").exists())  # relay に何も置いていない
            cfg = Path(t) / "c.json"
            cfg.write_text('{"permission_watch": {"enabled": false}}')
            self.assertIsNone(cs.make_perm_watch(self.env(t, cfg)))
            cfg.write_text('{"permission_watch": {"minutes": 0}}')
            self.assertIsNone(cs.make_perm_watch(self.env(t, cfg)))
            self.assertIn("perm: 設定が正しくないので知らせない", (sdir / "errors.log").read_text())

    def test_records_untouched_and_send_error_keeps_watch(self):
        with tempfile.TemporaryDirectory() as t:
            cs = load_claude_state()
            sdir = Path(t) / "claude-state"
            sdir.mkdir()
            p = sdir / "s1.json"
            p.write_text(json.dumps(record(at=1)))
            os.utime(p, (1000, 1000))
            before = (p.read_text(), p.stat().st_mtime)
            calls = []

            def send(role, text):
                calls.append(text)
                raise RuntimeError("boom")
            pw = PW.PermWatch({}, {"enabled": True, "minutes": 5}, "main", read=lambda: cs.all_states(sdir),
                              alive=lambda e: True, send=send, log=lambda m: cs.log_error({"XDG_RUNTIME_DIR": t}, "watch", m),
                              state_file=Path(t) / "pw" / "state.json")

            class Stop(Exception):
                pass
            sleeps = []

            def sleep(sec):
                sleeps.append(sec)
                pw.next_at = None  # 毎回見回る
                if len(sleeps) >= 3:
                    raise Stop
            with self.assertRaises(Stop):
                cs.cmd_watch(self.env(t, Path(t) / "none.json"), ["unix:" + t + "/none"], sleep=sleep,
                             disk=self.Disk(), perm=pw)
            self.assertEqual(len(sleeps), 3)  # 送り先が落ちても、色の見張りの回は続く
            self.assertEqual(len(calls), 1)    # 送り直さない
            self.assertEqual((p.read_text(), p.stat().st_mtime), before)
            log = (sdir / "errors.log").read_text()
            self.assertIn("RuntimeError: boom", log)
            self.assertNotIn(SECRET, log)

    def test_once_lists_without_sending(self):
        with tempfile.TemporaryDirectory() as t:
            cs = load_claude_state()
            sent = []
            pw = PW.PermWatch({}, {"enabled": True, "minutes": 5}, "main",
                              read=lambda: [record(at=0), record(sid="s2", role=None, window=7, tool=None, agent="x", at=0),
                                            record(sid="s3", role="main", at=time.time())],
                              alive=lambda e: True, send=lambda r, x: sent.append(x) or (True, ""),
                              state_file=Path(t) / "pw" / "state.json")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(cs.cmd_watch(self.env(t, Path(t) / "none.json"), ["unix:" + t + "/none"], once=True,
                                              disk=self.Disk(), perm=pw), 0)
            text = out.getvalue()
            self.assertIn("perm 役割 dev-a: ツール Bash、", text)
            self.assertIn("perm 役割不明（kitty のペイン 7）: ツール 不明（サブエージェント）", text)
            self.assertIn("perm 役割 main: ツール Bash、0 分（統括。知らせない）", text)
            self.assertEqual(text.count("（統括。知らせない）"), 1)  # 統括でない行には付けない
            self.assertNotIn("→ 統括", text)  # 名簿の無い端末は今までの文のまま
            self.assertEqual(sent, [])
            self.assertFalse(pw.state_file.exists())
            self.assertEqual(pw.fired, set())


class Doctor(unittest.TestCase):
    """A12: doctor の行。"""

    def run_doctor(self, section, receivers=("main",), active="active"):
        import doctor as D
        with tempfile.TemporaryDirectory() as t:
            cfg = Path(t) / "config.json"
            cfg.write_text(json.dumps({"permission_watch": section, "relay": {"receivers": list(receivers)}}))
            ctx = D.Ctx(env={"HOME": t, "CLAUDE_KITTY_CONFIG": str(cfg), "XDG_RUNTIME_DIR": t}, os_name="Linux",
                        run=lambda a, timeout: (0, active + "\n"), which=lambda n: "/usr/bin/" + n)
            rep = D.Report()
            D.check_config(ctx, rep)
            D.check_permission_watch(ctx, rep)
            return {i["name"]: i for i in rep.items}

    def test_config_row(self):
        self.assertEqual(self.run_doctor({"enabled": False})["設定: permission_watch"]["status"], "ok")
        by = self.run_doctor({"minutes": "5"})
        self.assertEqual(by["設定: permission_watch"]["status"], "ng")
        self.assertNotIn("許可の待ちの知らせ", by)

    def test_disabled_has_no_row(self):
        self.assertNotIn("許可の待ちの知らせ", self.run_doctor({"enabled": False}))
        self.assertNotIn("許可の待ちの知らせ", self.run_doctor(None))

    def test_enabled_rows(self):
        r = self.run_doctor({"enabled": True})["許可の待ちの知らせ"]
        self.assertEqual(r["status"], "ok")
        self.assertIn("統括 main", r["detail"])
        self.assertIn("watch のサービスは動いている", r["detail"])
        r = self.run_doctor({"enabled": True}, receivers=("dev-b",))["許可の待ちの知らせ"]
        self.assertEqual(r["status"], "ng")
        self.assertIn("relay.receivers に無い", r["detail"])
        r = self.run_doctor({"enabled": True}, active="inactive")["許可の待ちの知らせ"]
        self.assertEqual(r["status"], "ng")
        self.assertIn("watch のサービスが動いていない", r["detail"])


if __name__ == "__main__":
    unittest.main()
