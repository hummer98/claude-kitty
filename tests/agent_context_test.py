#!/usr/bin/env python3
"""サブエージェントの会話の先頭に決まった文を入れる設定 agent_context（lib/agentcontext.py・claude-state の
SubagentStart の hook・doctor）の単体テスト。docs/agent-context.md の受入条件 1 を 1 行ずつ試す。

偽の kitten（ウィンドウ 4 = 役割 env）・作り物の設定・一時の状態の置き場だけを使う（本物の kitty・設定には触れない）。"""
import isolate  # noqa: F401  本物の KWin・kitty に届かないように、ほかより先に
import contextlib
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

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
import agentcontext as AC  # noqa: E402

STATE_BIN = ROOT / "bin" / "claude-state"
SID = "sess-1"
RULE_TEXT = "報告の頭に『引いた資料』の欄を付ける。関係のない仕事なら『引いた資料: 関係なし』と 1 行だけ書く。"


def fake_kitten(d, role="env"):
    """ls に、ウィンドウ 4（役割 role）がある kitty を返す偽の kitten（ls 以外は何もしない）。"""
    ls = [{"id": 1, "is_focused": False, "tabs": [{"id": 1, "title": "t", "is_active": True, "windows": [
        {"id": 4, "user_vars": {"role": role} if role else {}, "is_focused": True}]}]}]
    k = d / "kitten"
    k.write_text(f"#!{sys.executable}\nimport sys\nif 'ls' in sys.argv:\n    sys.stdout.write({json.dumps(json.dumps(ls))})\n")
    k.chmod(0o755)
    return k


def load_claude_state():
    loader = importlib.machinery.SourceFileLoader("claude_state_cli_agent_context", str(STATE_BIN))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class Base(unittest.TestCase):
    ROLE = "env"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.d = Path(self.tmp.name)
        self.cfg = self.d / "config.json"
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE_", "KITTY_"))}
        self.env.update(CLAUDE_KITTY_KITTEN=str(fake_kitten(self.d, self.ROLE)), CLAUDE_KITTY_CONFIG=str(self.cfg),
                        XDG_CONFIG_HOME=str(self.d), XDG_RUNTIME_DIR=str(self.d), XDG_STATE_HOME=str(self.d / "xstate"),
                        CLAUDE_STATE_SKIP_NESTED_CHECK="1", KITTY_WINDOW_ID="4", KITTY_LISTEN_ON="unix:/fake/kitty-1")

    def config(self, agent_context):
        self.cfg.write_text(json.dumps({"agent_context": agent_context}, ensure_ascii=False))

    def rules(self, *rules):
        self.config({"rules": list(rules)})

    def hook(self, event, payload=None, **env):
        p = dict({"session_id": SID, "cwd": "/w"}, **(payload or {}))
        r = subprocess.run([sys.executable, str(STATE_BIN), "hook", event], input=json.dumps(p), capture_output=True,
                           text=True, env=dict(self.env, **env), timeout=20)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r

    def start(self, agent_type="general-purpose", agent_id="a1", **extra):
        """親のセッションのターンを始めてから（役割の記録ができる）、SubagentStart の hook の標準出力を返す。"""
        self.hook("UserPromptSubmit", {"prompt": "hi"})
        payload = dict({"agent_id": agent_id}, **extra)
        if agent_type is not None:
            payload["agent_type"] = agent_type
        return self.hook("SubagentStart", payload).stdout

    def context(self, out):
        """標準出力が 1 つの JSON で、SubagentStart の additionalContext を持つこと。その文を返す。"""
        obj = json.loads(out)
        self.assertEqual(list(obj), ["hookSpecificOutput"])
        self.assertEqual(obj["hookSpecificOutput"]["hookEventName"], "SubagentStart")
        self.assertEqual(set(obj["hookSpecificOutput"]), {"hookEventName", "additionalContext"})
        return obj["hookSpecificOutput"]["additionalContext"]

    def state(self):
        p = self.d / "claude-state" / f"{SID}.json"
        return json.loads(p.read_text()) if p.exists() else None

    def errors(self):
        p = self.d / "claude-state" / "errors.log"
        return p.read_text().splitlines() if p.exists() else []


class Hook(Base):
    def test_no_config_output_is_empty(self):
        self.hook("UserPromptSubmit", {"prompt": "hi"})
        r = self.hook("SubagentStart", {"agent_id": "a1", "agent_type": "general-purpose"})
        self.assertEqual((r.stdout, r.stderr), ("", ""))
        self.assertEqual(self.errors(), [])
        self.cfg.write_text(json.dumps({"view": {"left": "main"}}))  # 設定ファイルはあるが agent_context が無い
        r = self.hook("SubagentStart", {"agent_id": "a2", "agent_type": "general-purpose"})
        self.assertEqual((r.stdout, r.stderr), ("", ""))
        self.config(None)  # null は書いていないのと同じ
        self.assertEqual(self.hook("SubagentStart", {"agent_id": "a3"}).stdout, "")
        self.assertEqual(self.errors(), [])

    def test_matching_role_outputs_one_json_with_text(self):
        self.rules({"roles": ["env"], "text": RULE_TEXT})
        self.assertEqual(self.context(self.start()), RULE_TEXT)

    def test_other_role_gets_nothing(self):
        self.rules({"roles": ["main"], "text": RULE_TEXT})
        self.assertEqual(self.start(), "")

    def test_except_types_gets_nothing(self):
        self.rules({"roles": ["env"], "except_types": ["web-fetch", "statusline-setup"], "text": RULE_TEXT})
        self.assertEqual(self.start(agent_type="web-fetch"), "")
        self.assertEqual(self.context(self.hook("SubagentStart", {"agent_id": "a2", "agent_type": "Explore"}).stdout),
                         RULE_TEXT)

    def test_missing_agent_type_still_outputs(self):
        self.rules({"roles": ["env"], "except_types": ["web-fetch"], "text": RULE_TEXT})
        self.assertEqual(self.context(self.start(agent_type=None)), RULE_TEXT)

    def test_roles_omitted_or_star_matches_any_role(self):
        self.rules({"text": "A"})
        self.assertEqual(self.context(self.start()), "A")
        self.rules({"roles": ["*"], "text": "B"})
        self.assertEqual(self.context(self.hook("SubagentStart", {"agent_id": "a2"}).stdout), "B")

    def test_two_matching_rules_join_with_blank_line(self):
        self.rules({"roles": ["env"], "text": "一つ目"}, {"roles": ["main"], "text": "当たらない"}, {"text": "二つ目"})
        self.assertEqual(self.context(self.start()), "一つ目\n\n二つ目")

    def test_total_over_limit_drops_rule_and_logs_one_line(self):
        big = "あ" * AC.TEXT_MAX
        self.rules({"text": big}, {"text": big}, {"text": big}, {"text": "短い"})
        text = self.context(self.start())
        self.assertEqual(text, big + "\n\n" + big + "\n\n短い")  # 3 つ目（合計 12,004 字になる）だけ入らない
        self.assertLessEqual(len(text), AC.TOTAL_MAX)
        for i in range(2):  # 起動のたびに同じ行を書き足さない
            self.hook("SubagentStart", {"agent_id": f"b{i}"})
        lines = [x for x in self.errors() if "agent_context" in x]
        self.assertEqual(len(lines), 1)
        self.assertIn("rules[2]", lines[0])

    def test_config_shape_errors_output_nothing_and_log_reason(self):
        cases = [({"rules": {"text": "x"}}, "並びでない"),
                 ({"rules": [{"text": ""}]}, "text が空"),
                 ({"rules": [{"text": "x", "role": ["env"]}]}, "知らない項目: role"),
                 ({"rules": [{"text": "x"}], "enabled": True}, "知らない項目: enabled"),
                 ({"rules": [{"text": "x" * (AC.TEXT_MAX + 1)}]}, f"{AC.TEXT_MAX} 字を超える"),
                 ({"rules": [{"text": "   "}]}, "text が空"),  # 直前の行と違う文になる並びにする（同じ文は書き足さない）
                 ({"rules": [{"text": "ok"}, {"text": 3}]}, "text が空"),  # 正しい規則の分も入れない
                 ({"rules": [{"roles": "env", "text": "x"}]}, "roles"),
                 ({"rules": [{"roles": [], "text": "x"}]}, "roles"),
                 ({"rules": [{"except_types": [""], "text": "x"}]}, "except_types"),
                 ({"rules": ["x"]}, "オブジェクトでない"),
                 ("x", "オブジェクトでない")]
        self.hook("UserPromptSubmit", {"prompt": "hi"})
        for i, (section, reason) in enumerate(cases):
            self.config(section)
            n = len(self.errors())
            self.assertEqual(self.hook("SubagentStart", {"agent_id": f"a{i}"}).stdout, "", section)
            new = self.errors()[n:]
            self.assertEqual(len(new), 1, section)
            self.assertIn("設定が正しくない", new[0])
            self.assertIn(reason, new[0], section)
        self.assertEqual(len(self.state()["agents"]), len(cases))  # 状態の記録は今までどおり

    def test_broken_config_file_adds_nothing_to_errors_log(self):
        self.hook("UserPromptSubmit", {"prompt": "hi"})
        self.cfg.write_text("{broken")
        n = len(self.errors())
        for i in range(3):
            self.assertEqual(self.hook("SubagentStart", {"agent_id": f"a{i}"}).stdout, "")
        self.assertEqual(len(self.errors()), n)
        self.assertEqual(len(self.state()["agents"]), 3)

    def test_same_section_error_logged_once_until_it_changes(self):
        self.hook("UserPromptSubmit", {"prompt": "hi"})
        self.rules({"text": ""})
        for i in range(3):
            self.hook("SubagentStart", {"agent_id": f"a{i}"})
        self.assertEqual(len(self.errors()), 1)
        self.rules({"text": "x", "rolez": ["env"]})  # 誤りの文が変わった
        self.hook("SubagentStart", {"agent_id": "b"})
        self.assertEqual(len(self.errors()), 2)
        self.assertIn("rolez", self.errors()[-1])
        self.rules({"text": ""})  # 前の誤りに戻ったら、直前の行と違うのでまた書く
        self.hook("SubagentStart", {"agent_id": "c"})
        self.assertEqual(len(self.errors()), 3)

    def test_output_survives_non_utf8_stdout(self):
        self.rules({"text": RULE_TEXT})
        self.hook("UserPromptSubmit", {"prompt": "hi"})
        r = self.hook("SubagentStart", {"agent_id": "a1"}, PYTHONIOENCODING="ascii", LC_ALL="C", LANG="C")
        self.assertTrue(r.stdout.isascii())
        self.assertEqual(self.context(r.stdout), RULE_TEXT)

    def test_exception_while_building_keeps_state_and_exits_zero_silently(self):
        self.rules({"text": RULE_TEXT})
        self.hook("UserPromptSubmit", {"prompt": "hi"})
        cs = load_claude_state()

        def boom(payload, env):
            raise RuntimeError("壊れた")
        cs.agent_context_output = boom
        out = io.StringIO()
        old_stdin = sys.stdin
        sys.stdin = io.StringIO(json.dumps({"session_id": SID, "agent_id": "a1", "agent_type": "general-purpose"}))
        try:
            with contextlib.redirect_stdout(out):
                rc = cs.cmd_hook("SubagentStart", dict(self.env))
        finally:
            sys.stdin = old_stdin
        self.assertEqual((rc, out.getvalue()), (0, ""))
        self.assertIn("a1", self.state()["agents"])  # サブエージェントの数の記録は済んでいる
        self.assertTrue(any("agent_context: RuntimeError" in x for x in self.errors()))

    def test_role_from_parent_record_not_cwd(self):
        # 記録の役割（env）と、いま kitty が答える役割（main）を別にして、記録の側が使われることを見る
        self.env["CLAUDE_KITTY_KITTEN"] = str(fake_kitten(self.d, "main"))
        self.rules({"roles": ["env"], "text": RULE_TEXT}, {"roles": ["main"], "text": "kitty の役割"})
        self.hook("UserPromptSubmit", {"prompt": "hi", "cwd": "/somewhere/main"})
        rec = self.state()
        self.assertEqual(rec["role"], "main")
        rec["role"] = "env"
        (self.d / "claude-state" / f"{SID}.json").write_text(json.dumps(rec))
        out = self.hook("SubagentStart", {"agent_id": "a1", "cwd": "/elsewhere/other-role"}).stdout
        self.assertEqual(self.context(out), RULE_TEXT)
        r = subprocess.run([sys.executable, str(STATE_BIN), "hook", "SubagentStart"],  # hook の作業フォルダも別
                           input=json.dumps({"session_id": SID, "agent_id": "a2"}), capture_output=True, text=True,
                           env=self.env, cwd=str(self.d), timeout=20)
        self.assertEqual(self.context(r.stdout), RULE_TEXT)

    def test_other_events_output_unchanged(self):
        self.rules({"text": RULE_TEXT})
        for ev, p in [("SessionStart", {"source": "startup"}), ("UserPromptSubmit", {"prompt": "hi"}),
                      ("PreToolUse", {"tool_name": "Agent", "tool_input": {"prompt": "x"}}),
                      ("PostToolUse", {"tool_name": "Bash", "tool_use_id": "t"}), ("SubagentStop", {"agent_id": "a1"}),
                      ("Notification", {"notification_type": "idle_prompt"}), ("Stop", {}), ("SessionEnd", {})]:
            self.assertEqual(self.hook(ev, p).stdout, "", ev)

    def test_subagent_count_recorded_with_config(self):
        self.rules({"text": RULE_TEXT})
        self.start()
        self.assertEqual(self.state()["agents"]["a1"]["type"], "general-purpose")


class NoRole(Base):
    ROLE = None

    def test_session_without_role_gets_nothing(self):
        self.rules({"text": RULE_TEXT})
        self.assertEqual(self.start(), "")
        self.assertIsNone(self.state().get("role"))

    def test_outside_kitty_gets_nothing(self):
        self.rules({"text": RULE_TEXT})
        r = self.hook("SubagentStart", {"agent_id": "a1"}, KITTY_WINDOW_ID="")
        self.assertEqual(r.stdout, "")


class Units(unittest.TestCase):
    def test_build_without_role(self):
        self.assertEqual(AC.build([{"roles": ["*"], "except_types": [], "text": "x"}], None, "a"), (None, []))

    def test_load_defaults_filled(self):
        with tempfile.TemporaryDirectory() as t:
            p = Path(t) / "c.json"
            p.write_text(json.dumps({"agent_context": {"rules": [{"text": "x"}]}}))
            self.assertEqual(AC.load_config({}, p), {"rules": [{"roles": ["*"], "except_types": [], "text": "x"}]})
            self.assertEqual(AC.load_config({}, Path(t) / "none.json"), {"rules": []})


class Doctor(unittest.TestCase):
    def run_doctor(self, section):
        import doctor as D
        with tempfile.TemporaryDirectory() as t:
            cfg = Path(t) / "config.json"
            cfg.write_text(json.dumps({"agent_context": section}))
            ctx = D.Ctx(env={"HOME": t, "CLAUDE_KITTY_CONFIG": str(cfg), "XDG_RUNTIME_DIR": t}, os_name="Linux",
                        run=lambda a, timeout: (0, ""), which=lambda n: "/usr/bin/" + n)
            rep = D.Report()
            D.check_config(ctx, rep)
            return {i["name"]: i for i in rep.items}

    def test_bad_config_has_one_row(self):
        row = self.run_doctor({"rules": [{"text": ""}]})["設定: agent_context"]
        self.assertEqual(row["status"], "ng")
        self.assertIn("設定が正しくない", row["detail"])

    def test_worst_case_total_over_limit_warns(self):
        big = "あ" * AC.TEXT_MAX
        row = self.run_doctor({"rules": [{"text": big}, {"roles": ["main"], "text": big}, {"text": "x" * 999}]})
        self.assertEqual(row["設定: agent_context"]["status"], "ok")
        self.assertEqual(row["agent_context の字数"]["status"], "warn")  # 4000 + 2 + 4000 + 2 + 999 = 9003
        self.assertIn("超えうる", row["agent_context の字数"]["detail"])
        self.assertNotIn("agent_context の字数",
                         self.run_doctor({"rules": [{"text": big}, {"text": big}, {"text": "x" * 996}]}))  # ちょうど 9000

    def test_good_config_ok(self):
        self.assertEqual(self.run_doctor({"rules": [{"roles": ["env"], "text": "x"}]})["設定: agent_context"]["status"], "ok")


if __name__ == "__main__":
    unittest.main()
