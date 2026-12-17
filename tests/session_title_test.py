#!/usr/bin/env python3
"""SessionStart でセッションの名前をペインの役割にそろえる設定 state.session_title（lib/state.py の
session_title_output・lib/config.py・claude-state の SessionStart の hook）の試験。

偽の kitten（ウィンドウ 4 = 役割 dev-a。呼ばれた引数を calls に残す）・作り物の設定・一時の状態の置き場だけを使う
（本物の kitty・設定には触れない）。"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
from config import load_state_config  # noqa: E402
from state import session_title_output  # noqa: E402

STATE_BIN = ROOT / "bin" / "claude-state"
SID = "sess-1"


def fake_kitten(d, role="dev-a"):
    """ls に、ウィンドウ 4（役割 role）がある kitty を返す偽の kitten。ls 以外の呼び出しは calls に 1 行ずつ残す。"""
    ls = [{"id": 1, "is_focused": False, "tabs": [{"id": 1, "title": "t", "is_active": True, "windows": [
        {"id": 4, "user_vars": {"role": role} if role else {}, "is_focused": False}]}]}]
    k = d / "kitten"
    calls = d / "calls"
    k.write_text(f"#!{sys.executable}\nimport sys\n"
                 f"if 'ls' in sys.argv:\n    sys.stdout.write({json.dumps(json.dumps(ls))})\n"
                 f"else:\n    open({str(calls)!r}, 'a').write(' '.join(sys.argv[1:]) + '\\n')\n")
    k.chmod(0o755)
    return k


class Units(unittest.TestCase):
    """判定の純粋関数。"""

    def out(self, enabled=True, event="SessionStart", payload=None, role="dev-a", result="idle"):
        p = {"session_id": SID, "source": "startup"} if payload is None else payload
        return session_title_output(enabled, event, p, role, result)

    def title(self, s):
        obj = json.loads(s)
        self.assertEqual(list(obj), ["hookSpecificOutput"])
        self.assertEqual(obj["hookSpecificOutput"]["hookEventName"], "SessionStart")
        self.assertEqual(set(obj["hookSpecificOutput"]), {"hookEventName", "sessionTitle"})
        self.assertTrue(s.endswith("\n") and s.count("\n") == 1)  # 1 行だけ
        return obj["hookSpecificOutput"]["sessionTitle"]

    def test_off(self):
        self.assertIsNone(self.out(enabled=False))
        self.assertIsNone(self.out(enabled=None))

    def test_no_role(self):
        for role in (None, ""):
            self.assertIsNone(self.out(role=role))

    def test_same_name(self):
        self.assertIsNone(self.out(payload={"source": "resume", "session_title": "dev-a"}))

    def test_other_name(self):
        # 人が付けた別の名前でも、役割の名前に戻す
        self.assertEqual(self.title(self.out(payload={"source": "resume", "session_title": "my-name"})), "dev-a")

    def test_no_title_field(self):
        self.assertEqual(self.title(self.out(payload={"source": "startup"})), "dev-a")

    def test_sources(self):
        for src in ("startup", "resume", "fork"):
            self.assertEqual(self.title(self.out(payload={"source": src})), "dev-a", src)
        for src in ("clear", "compact", "other", None):
            self.assertIsNone(self.out(payload={"source": src}), src)
        self.assertIsNone(self.out(payload={}))

    def test_other_events(self):
        for ev in ("UserPromptSubmit", "Stop", "SubagentStart", "SessionEnd"):
            self.assertIsNone(self.out(event=ev), ev)

    def test_nested_and_unrecorded_results(self):
        for res in ("nested claude", "outside kitty", "busy", "no session id", "off", "unchanged", "end", None):
            self.assertIsNone(self.out(result=res), res)
        for res in ("working", "waiting", "done", "idle"):
            self.assertIsNotNone(self.out(result=res), res)

    def test_subagent(self):
        self.assertIsNone(self.out(payload={"source": "startup", "agent_id": "a1"}))

    def test_odd_title_types(self):
        # 名前の欄が文字列でなくても落ちず、役割の名前を返す
        self.assertEqual(self.title(self.out(payload={"source": "startup", "session_title": 3})), "dev-a")
        self.assertIsNone(self.out(payload="x"))


class Config(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "config.json"
        self.env = {"XDG_CONFIG_HOME": self.tmp.name, "KITTY_CONFIG_DIRECTORY": self.tmp.name}

    def load(self, st):
        self.path.write_text(json.dumps({"state": st}))
        return load_state_config(self.env, self.path)

    def test_default_false(self):
        self.assertIs(self.load({})["session_title"], False)
        self.assertIs(load_state_config(self.env, Path(self.tmp.name) / "none.json")["session_title"], False)

    def test_bool(self):
        self.assertIs(self.load({"session_title": True})["session_title"], True)
        self.assertIs(self.load({"session_title": False})["session_title"], False)

    def test_not_bool_is_error(self):
        for v in ("yes", 1, 0, None, [], {}):
            with self.assertRaises(ValueError, msg=repr(v)):
                self.load({"session_title": v})


class Hook(unittest.TestCase):
    """hook を偽環境で通しで動かす。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.d = Path(self.tmp.name)
        self.cfg = self.d / "config.json"
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE_", "KITTY_"))}
        self.env.update(CLAUDE_KITTY_KITTEN=str(fake_kitten(self.d)), CLAUDE_KITTY_CONFIG=str(self.cfg),
                        XDG_CONFIG_HOME=str(self.d), XDG_RUNTIME_DIR=str(self.d), XDG_STATE_HOME=str(self.d / "xstate"),
                        CLAUDE_STATE_SKIP_NESTED_CHECK="1", KITTY_WINDOW_ID="4", KITTY_LISTEN_ON="unix:/fake/kitty-1")

    def enable(self, on=True):
        self.cfg.write_text(json.dumps({"state": {"session_title": on}}))

    def hook(self, event, payload=None, **env):
        p = dict({"session_id": SID, "cwd": "/w"}, **(payload or {}))
        r = subprocess.run([sys.executable, str(STATE_BIN), "hook", event], input=json.dumps(p), capture_output=True,
                           text=True, env=dict(self.env, **env), timeout=20)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r

    def state(self):
        p = self.d / "claude-state" / f"{SID}.json"
        return json.loads(p.read_text()) if p.exists() else None

    def calls(self):
        p = self.d / "calls"
        return p.read_text() if p.exists() else ""

    def errors(self):
        p = self.d / "claude-state" / "errors.log"
        return p.read_text() if p.exists() else ""

    def test_enabled_startup_outputs_one_json_line(self):
        self.enable()
        r = self.hook("SessionStart", {"source": "startup"})
        self.assertEqual(r.stdout.count("\n"), 1)
        obj = json.loads(r.stdout)
        self.assertEqual(obj, {"hookSpecificOutput": {"hookEventName": "SessionStart", "sessionTitle": "dev-a"}})
        self.assertEqual(self.state()["role"], "dev-a")  # 色の記録は今までどおり
        self.assertEqual(self.errors(), "")

    def test_enabled_same_title_outputs_nothing(self):
        self.enable()
        self.assertEqual(self.hook("SessionStart", {"source": "resume", "session_title": "dev-a"}).stdout, "")

    def test_disabled_outputs_nothing(self):
        r = self.hook("SessionStart", {"source": "startup"})  # 設定ファイルなし
        self.assertEqual((r.stdout, r.stderr), ("", ""))
        self.enable(False)
        self.assertEqual(self.hook("SessionStart", {"source": "startup"}).stdout, "")
        self.assertEqual(self.state()["role"], "dev-a")

    def test_broken_config_outputs_nothing(self):
        self.cfg.write_text(json.dumps({"state": {"session_title": "yes"}}))
        r = self.hook("SessionStart", {"source": "startup"})
        self.assertEqual(r.stdout, "")
        self.assertEqual(self.state()["state"], "idle")  # 色は既定で続ける

    def test_enabled_other_events_output_nothing(self):
        self.enable()
        for ev, p in [("SessionStart", {"source": "clear"}), ("SessionStart", {"source": "compact"}),
                      ("UserPromptSubmit", {"prompt": "hi"}), ("Stop", {}), ("SubagentStart", {"agent_id": "a1"}),
                      ("SessionStart", {"source": "startup", "agent_id": "a1"}), ("SessionEnd", {})]:
            self.assertEqual(self.hook(ev, p).stdout, "", (ev, p))

    def test_enabled_outside_kitty_outputs_nothing(self):
        self.enable()
        self.assertEqual(self.hook("SessionStart", {"source": "startup"}, KITTY_WINDOW_ID="").stdout, "")

    def test_enabled_nested_outputs_nothing_and_keeps_colors(self):
        # 祖先に argv[0] が claude で CLAUDECODE=1 のプロセスを置いて、入れ子の判定を抜け道なしで通す
        self.enable()
        env = dict(self.env, CLAUDECODE="1")
        env.pop("CLAUDE_STATE_SKIP_NESTED_CHECK")
        inner = f"{sys.executable} {STATE_BIN} hook SessionStart; true"  # true: bash が exec で置き換わらないように
        r = subprocess.run(["bash", "-c", f'exec -a claude bash -c "{inner}"'],
                           input=json.dumps({"session_id": SID, "source": "startup"}),
                           capture_output=True, text=True, env=env, timeout=20)
        self.assertEqual((r.returncode, r.stdout), (0, ""))
        self.assertIsNone(self.state())
        self.assertNotIn("set-colors", self.calls())

    def test_stale_record_role_is_replaced_by_current_pane_role(self):
        # SessionEnd が届かず、別の役割の古い記録が同じセッションに残っている
        self.enable()
        sdir = self.d / "claude-state"
        sdir.mkdir(parents=True, exist_ok=True)
        (sdir / f"{SID}.json").write_text(json.dumps({"state": "idle", "role": "old-role", "window": 4,
                                                      "socket": "unix:/fake/kitty-1", "session_id": SID}))
        r = self.hook("SessionStart", {"source": "resume", "session_title": "old-role"})
        self.assertEqual(json.loads(r.stdout)["hookSpecificOutput"]["sessionTitle"], "dev-a")
        self.assertEqual(self.state()["role"], "dev-a")  # 色の記録の role も今のペインのもの

    def test_stale_record_role_updated_when_disabled(self):
        sdir = self.d / "claude-state"
        sdir.mkdir(parents=True, exist_ok=True)
        (sdir / f"{SID}.json").write_text(json.dumps({"state": "idle", "role": "old-role", "window": 4,
                                                      "socket": "unix:/fake/kitty-1", "session_id": SID}))
        self.assertEqual(self.hook("SessionStart", {"source": "startup"}).stdout, "")
        self.assertEqual(self.state()["role"], "dev-a")

    def test_pane_without_role(self):
        self.enable()
        self.env["CLAUDE_KITTY_KITTEN"] = str(fake_kitten(self.d, None))
        self.assertEqual(self.hook("SessionStart", {"source": "startup"}).stdout, "")

    def test_ls_failure_outputs_nothing(self):
        # ls が読めなければ、古い記録の role で名前を付けない
        self.enable()
        sdir = self.d / "claude-state"
        sdir.mkdir(parents=True, exist_ok=True)
        (sdir / f"{SID}.json").write_text(json.dumps({"state": "idle", "role": "old-role", "window": 4,
                                                      "socket": "unix:/fake/kitty-1", "session_id": SID}))
        k = self.d / "kitten"
        k.write_text("#!/bin/sh\nexit 1\n")
        self.assertEqual(self.hook("SessionStart", {"source": "startup"}).stdout, "")
        self.assertIsNone(self.state().get("role"))


if __name__ == "__main__":
    unittest.main()
