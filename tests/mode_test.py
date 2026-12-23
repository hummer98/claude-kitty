#!/usr/bin/env python3
"""claude-mode（lib/mode.py・bin/claude-mode）と、claude-state の色との両立の単体テスト。python3 tests/mode_test.py

実機の kitty には触らない: kitten は偽物（呼ばれた引数を記録するだけ）。置き場はすべて一時のフォルダ。
"""
import isolate  # noqa: F401  本物の KWin・kitty に届かないように、ほかより先に
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
import mode as M  # noqa: E402

BIN = ROOT / "bin" / "claude-mode"
STATE_BIN = ROOT / "bin" / "claude-state"
SLEEP = M.DEFAULT_SLEEP_COLOR
BASE = "#232627"
NOW = 1_800_000_000
FORBIDDEN = ("close-window", "close-tab", "close-os-window", "send-text", "send-key")
SOURCES = ("startup", "resume", "clear", "compact")


def ls_with(role, wid=4):
    return [{"id": 1, "is_focused": True, "tabs": [
        {"id": 1, "title": "main", "is_active": True,
         "windows": [{"id": wid, "is_focused": True, "user_vars": {"role": role} if role else {}}]}]}]


def fake_kitten(d, ls):
    """引数を 1 行 1 JSON で記録し、ls に ls を返す偽の kitten（実機の kitty に何も送らない）。"""
    calls = d / "kitten_calls"
    (d / "ls.json").write_text(json.dumps(ls))
    k = d / "kitten"
    k.write_text(f"""#!{sys.executable}
import json, sys
a = sys.argv[1:]
open({str(calls)!r}, 'a').write(json.dumps(a) + '\\n')
if 'ls' in a:
    sys.stdout.write(open({str(d / 'ls.json')!r}).read())
""")
    k.chmod(0o755)
    return k, calls


def read_calls(calls):
    return [json.loads(x) for x in calls.read_text().splitlines()] if calls.exists() else []


class Recorder:
    """paint に渡す偽の kitten（socket ごとの呼び出しを記録する）。"""

    def __init__(self, ok=True):
        self.calls, self.ok = [], ok

    def __call__(self, sock):
        def run(*args):
            self.calls.append((sock, list(args)))
            return object() if self.ok else None
        return run

    def backgrounds(self):
        return [(s, a[a.index("--match") + 1], a[-1]) for s, a in self.calls if a and a[0] == "set-colors"]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        (self.d / "home").mkdir()
        (self.d / "xdg" / "kitty").mkdir(parents=True)
        (self.d / "xdg" / "kitty" / "kitty.conf").write_text(f"background {BASE}\n")
        (self.d / "proj").mkdir()
        self.cfg_path = self.d / "config.json"
        self.env = {"HOME": str(self.d / "home"), "CLAUDE_KITTY_CONFIG": str(self.cfg_path),
                    "XDG_RUNTIME_DIR": str(self.d / "run"), "XDG_STATE_HOME": str(self.d / "state"),
                    "XDG_CONFIG_HOME": str(self.d / "xdg")}
        (self.d / "run").mkdir()
        self.active_md = self.d / "proj" / "active.md"
        self.sleep_md = self.d / "proj" / "sleep.md"
        self.active_md.write_text("# 起きている間\n- 担当を回す\n")
        self.sleep_md.write_text("# 寝ている間\n- 呼び出さない\n")
        self.log = self.d / "proj" / "patrol_log.md"
        self.kit = Recorder()

    def tearDown(self):
        for _sock, a in self.kit.calls:
            for bad in FORBIDDEN:
                self.assertNotIn(bad, a)
        self.tmp.cleanup()

    def write_cfg(self, section=None, **extra):
        if section is None:
            section = {"role": "aom-master", "files": {"active": str(self.active_md), "sleep": str(self.sleep_md)},
                       "log": str(self.log)}
        section = dict(section, **extra)
        self.cfg_path.write_text(json.dumps({"mode": section}))

    def cfg(self):
        return M.load_config(self.env)[0]

    def hook(self, event, payload=None, raw=None, role="aom-master", env=None):
        text = raw if raw is not None else json.dumps(dict({"hook_event_name": event, "session_id": "s1"},
                                                           **(payload or {})))
        return M.hook_output(event, text, env or self.env, now=NOW, role_of=lambda env, sid: role, kitten=self.kit)

    def prompt(self, text, **kw):
        return self.hook("UserPromptSubmit", {"prompt": text}, **kw)

    def files_written(self):
        return sorted(str(p.relative_to(self.d)) for p in self.d.rglob("*")
                      if p.is_file() and not str(p.relative_to(self.d)).startswith(("proj", "xdg", "config.json")))


class Signal(Base):
    def match(self, text):
        hit = M.match_signal(text, self.cfg())
        return hit[0] if hit else None

    def test_signals(self):
        self.write_cfg()
        for text, want in [("おはよう", "active"), ("おはようございます", "active"), ("おはようございます！", "active"),
                           ("作業開始", "active"), ("作業開始します", "active"),
                           ("おやすみ", "sleep"), ("おやすみなさい。", "sleep"), ("おやすみー", "sleep"),
                           ("sleep", "sleep"), ("Sleep.", "sleep"), ("ＳＬＥＥＰ！", "sleep"), ("SLEEP", "sleep"),
                           ("Sleep!", "sleep"), ("ＳＬＥＥＰ", "sleep"), ("おやすみ！", "sleep"), ("おやすみ〜♪", "sleep"),
                           ("おやすみなさい…", "sleep"), ("おはよう😊", "active"), ("おやすみ、", "sleep"),
                           ("　おやすみ　", "sleep"), ("おやすみ\n", "sleep"), ("  sleep  ", "sleep")]:
            self.assertEqual(self.match(text), want, text)

    def test_not_signals(self):
        self.write_cfg()
        for text in ["", "   ", None, 3, "\n\n",
                     "おやすみの前に、あの件を見ておいてください。長くなるけれど",  # 長い
                     "昨日 sleep の件で", "mod の sleep 色を…", "あ、おやすみ",       # 文の途中
                     "おはよう\nあと一つ", "sleep\nmore",                            # 改行入り
                     "sleepy", "sleep2", "sleeping",                                 # 英字の語の途中
                     "<cross-session-message from=x>おやすみ", "[relay-wake ids=1]",  # 人が打っていない
                     "/sleep",
                     # 頭が一致するだけの短い普通の文（レビューで計測した 10 個）と問い
                     "sleep.md を読んで", "sleep の件どうなった？", "Sleep mode の仕様は？", "おやすみの間の手順は？",
                     "おやすみ前に一点だけ", "おやすみは延期で", "おやすみ、じゃなくて続けて", "sleep-mode", "sleep_x",
                     "作業開始時刻は？", "おやすみ？", "sleep?", "おはよう、昨日の件は", "おやすみなさいませ",
                     "おはようございますか"]:
            self.assertIsNone(self.match(text), repr(text))

    def test_length_limit_and_custom(self):
        self.write_cfg()
        self.assertEqual(self.match("おやすみ" + "！" * 16), "sleep")     # 20 字ちょうど
        self.assertIsNone(self.match("おやすみ" + "！" * 17))             # 21 字
        self.write_cfg(signals={"sleep": ["寝ます"]}, max_chars=5)
        self.assertEqual(self.match("寝ます"), "sleep")
        self.assertIsNone(self.match("おやすみ"))                         # 置き換えた
        self.assertEqual(self.match("おはよう"), "active")                # 書かないモードは初期値のまま
        self.assertIsNone(self.match("寝ますね、では"))
        self.write_cfg(tails=["ね"])
        self.assertEqual(self.match("おやすみね！"), "sleep")
        self.assertIsNone(self.match("おやすみなさい"))                    # 語尾を置き換えた
        self.write_cfg(tails=[])
        self.assertIsNone(self.match("おはようございます"))
        self.assertEqual(self.match("おはよう。"), "active")
        self.write_cfg(tails="ね")
        self.assertEqual(M.load_config(self.env)[0]["tails"], M.DEFAULTS["tails"])

    def test_signal_text_is_whole_prompt(self):
        self.write_cfg()
        self.assertEqual(M.match_signal("  おやすみなさい。 ", self.cfg()), ("sleep", "おやすみ", "おやすみなさい。"))


class Config(Base):
    def test_no_file_or_section_is_off(self):
        self.assertFalse(self.cfg()["on"])
        self.cfg_path.write_text(json.dumps({"view": {}}))
        self.assertFalse(self.cfg()["on"])
        self.cfg_path.write_text(json.dumps({"mode": None}))
        self.assertEqual(M.load_config(self.env), (M.load_config(self.env)[0], []))
        self.assertFalse(self.cfg()["on"])

    def test_disabled_or_empty_role_is_off(self):
        self.write_cfg(enabled=False)
        self.assertFalse(self.cfg()["on"])
        self.write_cfg({"role": ""})
        self.assertFalse(self.cfg()["on"])
        self.write_cfg({"role": "aom-master"})
        self.assertTrue(self.cfg()["on"])

    def test_bad_values_fall_back(self):
        self.write_cfg({"role": "aom-master", "enabled": "yes", "max_chars": 0, "signals": {"sleep": [], "x": ["a"]},
                        "colors": {"sleep": "purple"}, "files": {"sleep": 3}, "log": "", "extra": 1})
        cfg, problems = M.load_config(self.env)
        self.assertTrue(cfg["on"])
        self.assertEqual((cfg["max_chars"], cfg["signals"], cfg["colors"]["sleep"], cfg["files"]["sleep"], cfg["log"]),
                         (20, M.DEFAULTS["signals"], SLEEP, None, None))
        self.assertEqual(len(problems), 8)

    def test_broken_file(self):
        self.cfg_path.write_text("{broken")
        cfg, problems = M.load_config(self.env)
        self.assertFalse(cfg["on"])
        self.assertEqual(len(problems), 1)


class NoConfig(Base):
    def test_hooks_do_nothing_and_write_nothing(self):
        for cfg in (None, {"role": "aom-master", "enabled": False}, {"role": ""}):
            if cfg is not None:
                self.write_cfg(cfg)
            self.assertIsNone(self.prompt("おやすみ"))
            for src in SOURCES:
                self.assertIsNone(self.hook("SessionStart", {"source": src}))
        self.assertEqual(self.kit.calls, [])
        self.assertEqual(self.files_written(), [])
        self.assertEqual(M.current(self.env, self.cfg()), "active")

    def test_bin_hook_without_config(self):
        env = dict(self.env, CLAUDE_KITTY_KITTEN=str(self.d / "no-kitten"))
        for event in ("UserPromptSubmit", "SessionStart"):
            r = subprocess.run([sys.executable, str(BIN), "hook", event], input=json.dumps({"prompt": "おやすみ"}),
                               capture_output=True, text=True, env=env, timeout=20)
            self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""))
        self.assertEqual(self.files_written(), [])


class Switch(Base):
    def setUp(self):
        super().setUp()
        self.write_cfg()

    def test_sleep_signal_switches(self):
        out = self.prompt("おやすみなさい。")
        ctx = out["hookSpecificOutput"]["additionalContext"]
        self.assertEqual(out["hookSpecificOutput"]["hookEventName"], "UserPromptSubmit")
        self.assertIn(f"モードが sleep に切り替わりました（合図「おやすみなさい。」、{M.clock(NOW)}）", ctx)
        self.assertIn("次の指示に従ってください:", ctx)
        self.assertIn("# 寝ている間\n- 呼び出さない", ctx)
        self.assertNotIn("起きている間", ctx)
        self.assertIn("sleep", out["systemMessage"])
        st = M.read_state(self.env)
        self.assertEqual((st["mode"], st["since"], st["signal"], st["word"], st["via"], st["role"], st["from"]),
                         ("sleep", NOW, "おやすみなさい。", "おやすみ", "UserPromptSubmit", "aom-master", "active"))
        self.assertEqual(oct(M.state_path(self.env).stat().st_mode & 0o777), "0o600")
        self.assertEqual(self.log.read_text(), f"MODE: sleep {M.clock(NOW)} 「おやすみなさい。」\n")
        self.assertEqual(M.current(self.env, self.cfg()), "sleep")

    def test_paints_own_pane_without_records(self):
        env = dict(self.env, KITTY_WINDOW_ID="7", KITTY_LISTEN_ON="unix:/fake/kitty-1")
        self.prompt("sleep", env=env)
        self.assertEqual(self.kit.backgrounds(), [("unix:/fake/kitty-1", "id:7", f"background={SLEEP}")])
        self.prompt("おはよう", env=env)
        self.assertEqual(self.kit.backgrounds()[-1], ("unix:/fake/kitty-1", "id:7", f"background={BASE}"))

    def test_outside_kitty_paints_nothing(self):
        out = self.prompt("おやすみ")
        self.assertIsNotNone(out)
        self.assertEqual(self.kit.calls, [])

    def test_same_mode_repeat(self):
        self.prompt("おやすみ")
        out = M.hook_output("UserPromptSubmit", json.dumps({"session_id": "s1", "prompt": "sleep"}), self.env,
                            now=NOW + 60, role_of=lambda e, s: "aom-master", kitten=self.kit)
        ctx = out["hookSpecificOutput"]["additionalContext"]
        self.assertEqual(ctx, f"{M.TAG} すでに sleep です（{M.clock(NOW)} から）。")
        self.assertEqual(M.read_state(self.env)["since"], NOW)              # 状態は変えない
        self.assertEqual(len(self.log.read_text().splitlines()), 1)          # ログも足さない
        # 記録が無いときの「おはよう」は、すでに active
        os.unlink(M.state_path(self.env))
        out = self.prompt("おはよう")
        self.assertIn("すでに active です", out["hookSpecificOutput"]["additionalContext"])
        self.assertIsNone(M.read_state(self.env))

    def test_back_to_active(self):
        self.prompt("おやすみ")
        out = M.hook_output("UserPromptSubmit", json.dumps({"session_id": "s1", "prompt": "おはようございます"}),
                            self.env, now=NOW + 3600, role_of=lambda e, s: "aom-master", kitten=self.kit)
        ctx = out["hookSpecificOutput"]["additionalContext"]
        self.assertIn("モードが active に切り替わりました", ctx)
        self.assertIn("# 起きている間", ctx)
        self.assertEqual(M.read_state(self.env)["from"], "sleep")
        self.assertEqual(self.log.read_text().splitlines()[-1], f"MODE: active {M.clock(NOW + 3600)} 「おはようございます」")

    def test_other_role_and_no_role_do_nothing(self):
        for role in ("aom-ui", None, ""):
            self.assertIsNone(self.prompt("おやすみ", role=role))
        self.assertIsNone(M.read_state(self.env))
        self.assertEqual(self.kit.calls, [])
        self.assertFalse(self.log.exists())

    def test_not_a_signal_does_not_look_up_role(self):
        def boom(env, sid):
            raise AssertionError("合図でない発言で役割を調べた")
        M.hook_output("UserPromptSubmit", json.dumps({"prompt": "昨日 sleep の件で"}), self.env, role_of=boom)

    def test_subagent_and_machine_input(self):
        self.assertIsNone(self.hook("UserPromptSubmit", {"prompt": "おやすみ", "agent_id": "a1"}))
        self.assertIsNone(self.prompt("<cross-session-message>sleep"))
        self.assertIsNone(self.hook("UserPromptSubmit", {"prompt": "おやすみ", "hook_event_name": "Stop"}))
        self.assertIsNone(M.read_state(self.env))

    def test_missing_instruction_file(self):
        self.sleep_md.unlink()
        out = self.prompt("おやすみ")
        ctx = out["hookSpecificOutput"]["additionalContext"]
        self.assertIn("モードが sleep に切り替わりました", ctx)
        self.assertIn(f"指示のファイルが読めない: {self.sleep_md}", ctx)
        self.assertEqual(M.read_state(self.env)["mode"], "sleep")          # 切り替えは行う

    def test_unset_instruction_file_and_tilde(self):
        (self.d / "home" / "s.md").write_text("ホームの指示")
        self.write_cfg({"role": "aom-master", "files": {"sleep": "~/s.md"}})
        self.assertIn("ホームの指示", self.prompt("おやすみ")["hookSpecificOutput"]["additionalContext"])
        ctx = self.prompt("おはよう")["hookSpecificOutput"]["additionalContext"]
        self.assertIn("active の指示のファイルは設定されていない", ctx)

    def test_long_instruction_file_is_cut(self):
        self.sleep_md.write_text("あ" * (M.FILE_MAX + 100))
        ctx = self.prompt("おやすみ")["hookSpecificOutput"]["additionalContext"]
        self.assertIn(f"全文は {self.sleep_md} を読む", ctx)
        self.assertLess(len(ctx), M.FILE_MAX + 300)

    def test_instruction_file_not_regular_or_huge(self):
        fifo = self.d / "proj" / "fifo.md"
        os.mkfifo(fifo)
        for target in (fifo, self.d / "proj"):
            self.write_cfg({"role": "aom-master", "files": {"sleep": str(target)}})
            M.state_path(self.env).unlink(missing_ok=True)
            ctx = self.prompt("おやすみ")["hookSpecificOutput"]["additionalContext"]  # FIFO を開けば、ここで止まる
            self.assertIn(f"指示のファイルが読めない: {target}", ctx)
        big = self.d / "proj" / "big.md"
        with open(big, "wb") as f:
            f.write(("い" * 1000 + "\n").encode() * 20000)                   # 約 60 MB
        real_open = open
        sizes = []

        class Spy:
            def __init__(self, f):
                self.f = f
            def read(self, n=-1):
                sizes.append(n)
                return self.f.read(n)
            def __enter__(self):
                return self
            def __exit__(self, *a):
                self.f.close()
        import builtins
        from unittest import mock
        with mock.patch.object(builtins, "open", lambda p, *a, **k: Spy(real_open(p, *a, **k)) if str(p) == str(big) else real_open(p, *a, **k)):
            body, note = M.instructions({"files": {"sleep": str(big)}}, "sleep", self.env)
        self.assertIsNone(note)
        self.assertEqual(sizes, [M.READ_MAX + 1])                         # 全文は読まない
        self.assertIn(f"全文は {big} を読む", body)
        self.assertTrue(body.startswith("い" * 1000))
        # 切ったところで割れた最後の 1 字は落として読む（読めない扱いにしない）
        odd = self.d / "proj" / "odd.md"
        odd.write_bytes(b"a" + "い".encode() * (M.READ_MAX // 3 + 10))
        body, note = M.instructions({"files": {"sleep": str(odd)}}, "sleep", self.env)
        self.assertIsNone(note)
        bad = self.d / "proj" / "bad.md"
        bad.write_bytes(b"\xff\xfe abc")
        self.assertIsNotNone(M.instructions({"files": {"sleep": str(bad)}}, "sleep", self.env)[1])

    def test_paint_uses_latest_mode(self):
        """switch がロックを放したあとに別の切り替えが入っても、paint は記録の最新のモードで塗る。"""
        env = dict(self.env, KITTY_WINDOW_ID="7", KITTY_LISTEN_ON="unix:/fake/kitty-1")
        self.prompt("おやすみ", env=env)
        real = M.paint

        def racing(env_, cfg, **kw):
            p = M.state_path(env_)
            rec = json.loads(p.read_text())
            p.write_text(json.dumps(dict(rec, mode="active")))          # 割り込んだ「おはよう」
            return real(env_, cfg, **kw)
        from unittest import mock
        self.kit.calls.clear()
        with mock.patch.object(M, "paint", racing):
            M.switch(env, self.cfg(), "sleep", "sleep", "test", now=NOW, own=("unix:/fake/kitty-1", 7), kitten=self.kit)
        self.assertEqual(self.kit.backgrounds(), [("unix:/fake/kitty-1", "id:7", f"background={BASE}")])

    def test_broken_state_file(self):
        p = M.state_path(self.env)
        p.parent.mkdir(parents=True)
        for bad in ("{broken", "[]", json.dumps({"mode": "night"})):
            p.write_text(bad)
            self.assertIsNone(M.read_state(self.env))
            self.assertEqual(M.current(self.env, self.cfg()), "active")
            ctx = self.hook("SessionStart", {"source": "compact"})["hookSpecificOutput"]["additionalContext"]
            self.assertIn("いまのモードは active です（記録なし、初期値）", ctx)
        self.prompt("おやすみ")
        self.assertEqual(M.read_state(self.env)["mode"], "sleep")          # 壊れた記録は上書きする

    def test_broken_hook_input(self):
        for raw in ("{broken", "", "[1, 2]", "null", '"おやすみ"'):
            self.assertIsNone(self.hook("UserPromptSubmit", raw=raw))
            self.assertIsNone(self.hook("SessionStart", raw=raw))
        self.assertIsNone(M.read_state(self.env))
        r = subprocess.run([sys.executable, str(BIN), "hook", "UserPromptSubmit"], input="{broken",
                           capture_output=True, text=True, env=self.env, timeout=20)
        self.assertEqual((r.returncode, r.stdout), (0, ""))

    def test_log_line_details(self):
        self.log.write_text("前の行（改行なし）")
        self.prompt("おやすみ")
        self.assertEqual(self.log.read_text(), f"前の行（改行なし）\nMODE: sleep {M.clock(NOW)} 「おやすみ」\n")
        self.write_cfg({"role": "aom-master", "log": str(self.d / "no-such-dir" / "log.md")})
        self.prompt("おはよう")                                              # フォルダが無ければ書かない（作らない）
        self.assertFalse((self.d / "no-such-dir").exists())
        self.write_cfg({"role": "aom-master"})
        self.prompt("おやすみ")                                              # log が無ければ書かない
        self.assertEqual(len(self.log.read_text().splitlines()), 2)


class SessionStart(Base):
    def setUp(self):
        super().setUp()
        self.write_cfg()

    def test_every_source_gets_current_mode(self):
        for src in SOURCES:
            ctx = self.hook("SessionStart", {"source": src})["hookSpecificOutput"]["additionalContext"]
            self.assertIn("いまのモードは active です", ctx)
            self.assertIn("# 起きている間", ctx)
        self.prompt("おやすみ")
        for src in SOURCES:
            out = self.hook("SessionStart", {"source": src})
            self.assertEqual(out["hookSpecificOutput"]["hookEventName"], "SessionStart")
            ctx = out["hookSpecificOutput"]["additionalContext"]
            self.assertIn(f"いまのモードは sleep です（{M.clock(NOW)} から、合図「おやすみ」）", ctx)
            self.assertIn("# 寝ている間", ctx)
            self.assertNotIn("起きている間", ctx)
        self.assertEqual(len(self.log.read_text().splitlines()), 1)         # SessionStart はログを書かない

    def test_repaints_on_session_start(self):
        self.prompt("おやすみ")
        env = dict(self.env, KITTY_WINDOW_ID="7", KITTY_LISTEN_ON="unix:/fake/kitty-1")
        self.kit.calls.clear()
        self.hook("SessionStart", {"source": "resume"}, env=env)
        self.assertEqual(self.kit.backgrounds(), [("unix:/fake/kitty-1", "id:7", f"background={SLEEP}")])

    def test_other_role_does_nothing(self):
        self.prompt("おやすみ")
        self.kit.calls.clear()
        for src in SOURCES:
            self.assertIsNone(self.hook("SessionStart", {"source": src}, role="aom-ui"))
        self.assertEqual(self.kit.calls, [])

    def test_kitten_failure_is_silent(self):
        self.kit = Recorder(ok=False)
        env = dict(self.env, KITTY_WINDOW_ID="7", KITTY_LISTEN_ON="unix:/fake/kitty-1")
        self.assertIsNotNone(self.prompt("おやすみ", env=env))
        self.assertIsNotNone(self.hook("SessionStart", {"source": "startup"}, env=env))


class ExactRole(Base):
    """記録の無いペインを塗るとき、名前の一部が同じほかの役割に色を付けない。"""

    ROLES = {1: "dev", 2: "dev-2", 3: "my-dev", 4: "dev(1", 5: "DEV"}

    def paint(self, role):
        self.write_cfg({"role": role})
        ls = [{"tabs": [{"windows": [{"id": i, "user_vars": {"role": r}} for i, r in self.ROLES.items()]
                         + [{"id": 9, "user_vars": {}}, {"id": 10}]}]}]
        kitten, calls = fake_kitten(self.d, ls)
        env = dict(self.env, CLAUDE_KITTY_KITTEN=str(kitten), KITTY_LISTEN_ON="unix:/fake/kitty-1")
        done = M.paint(env, self.cfg())
        return done, [c[c.index("--match") + 1] for c in read_calls(calls) if "set-colors" in c]

    def test_only_the_same_name_is_painted(self):
        for role, wid in (("dev", 1), ("dev-2", 2), ("dev(1", 4)):
            with self.subTest(role=role):
                (self.d / "kitten_calls").unlink(missing_ok=True)
                done, matches = self.paint(role)
                self.assertEqual(matches, [f"id:{wid}"])
                self.assertEqual([d[1] for d in done], [f"id:{wid}"])

    def test_absent_role_paints_nothing(self):
        self.assertEqual(self.paint("de"), ([], []))

    def test_unreadable_ls_paints_nothing(self):
        self.write_cfg({"role": "dev"})
        env = dict(self.env, KITTY_LISTEN_ON="unix:/fake/kitty-1")
        self.assertEqual(M.paint(env, self.cfg(), kitten=Recorder(ok=False)), [])
        self.assertEqual(M.paint(env, self.cfg(), kitten=Recorder()), [])


class SessionFocusLine(unittest.TestCase):
    """セッションファイルの focus_matching_window も、役割 1 つだけに当たる。"""

    ROLES = ["dev", "dev-2", "my-dev", "dev(1", "dev(1)", "back\\x"]

    def test_text(self):
        import roster as R
        self.assertEqual(R._focus_line("dev-2"), "focus_matching_window var:role=^dev\\-2$")
        self.assertEqual(R._focus_line("dev(1)"), 'focus_matching_window var:"role=^dev\\\\(1\\\\)$"')

    @unittest.skipUnless(shutil.which("kitty"), "kitty が無い")
    def test_with_kitty_query_parser(self):
        # kitty の検索式の解析（窓は開かない）を通したあとに、1 つの役割だけに当たる
        import roster as R
        script = (
            "import json, re, sys\n"
            "from kitty.search_query_parser import search\n"
            "roles, queries = json.loads(sys.argv[-1])\n"
            "gm = lambda loc, q, cand: {r for r in cand if re.search(q.partition('=')[2], r)}\n"
            "print(json.dumps([sorted(search(q, ('id', 'title', 'var'), set(roles), gm)) for q in queries]))\n")
        queries = [R._focus_line(r).split(" ", 1)[1] for r in self.ROLES]
        with tempfile.TemporaryDirectory() as t:
            f = Path(t) / "query.py"
            f.write_text(script)
            r = subprocess.run(["kitty", "+launch", str(f), json.dumps([self.ROLES, queries])],
                               capture_output=True, text=True, timeout=30)
        if "No module named" in r.stderr:
            self.skipTest("この版の kitty には検索式の解析のモジュールが無い")
        self.assertEqual(json.loads(r.stdout), [[x] for x in self.ROLES], r.stderr)


class StateRecords(Base):
    """claude-state の記録があるペインは、記録の色を書き換えてから塗る（watch・watcher の塗り直しと取り合わない）。"""

    def setUp(self):
        super().setUp()
        self.write_cfg()
        self.sdir = self.d / "run" / "claude-state"
        self.sdir.mkdir()

    def put(self, sid, **kw):
        rec = dict({"session_id": sid, "state": "idle", "window": 7, "socket": "unix:/s", "role": "aom-master",
                    "background": BASE, "idle_background": BASE, "updated": 1}, **kw)
        (self.sdir / f"{sid}.json").write_text(json.dumps(rec))

    def rec(self, sid):
        return json.loads((self.sdir / f"{sid}.json").read_text())

    def test_records_rewritten_and_painted(self):
        self.put("a")
        self.put("b", window=8, state="waiting", background="#2e2a22")
        self.put("c", window=9, role="aom-ui")
        self.prompt("おやすみ")
        self.assertEqual((self.rec("a")["background"], self.rec("a")["idle_background"]), (SLEEP, SLEEP))
        self.assertEqual((self.rec("b")["background"], self.rec("b")["idle_background"]), ("#2e2a22", SLEEP))
        self.assertEqual(self.rec("c")["background"], BASE)                 # ほかの役割には触らない
        self.assertEqual(sorted(self.kit.backgrounds()), [("unix:/s", "id:7", f"background={SLEEP}"),
                                                          ("unix:/s", "id:8", "background=#2e2a22")])
        self.kit.calls.clear()
        self.prompt("おはよう")
        self.assertEqual((self.rec("a")["background"], self.rec("a")["idle_background"]), (BASE, BASE))
        self.assertEqual(sorted(self.kit.backgrounds())[0], ("unix:/s", "id:7", f"background={BASE}"))

    def test_working_and_done_follow_state_colors_when_active(self):
        self.put("a", state="working")
        self.prompt("おやすみ")
        self.assertEqual(self.rec("a")["background"], SLEEP)
        self.prompt("おはよう")
        self.assertEqual(self.rec("a")["background"], "#22282e")

    def test_state_background_for_claude_state(self):
        colors, base = M._state_colors(self.env)
        self.assertEqual(M.state_background(self.env, "aom-master", "working", colors, base), "#22282e")
        self.prompt("おやすみ")
        self.assertEqual(M.state_background(self.env, "aom-master", "working", colors, base), SLEEP)
        self.assertEqual(M.state_background(self.env, "aom-master", "idle", colors, base), SLEEP)
        self.assertEqual(M.state_background(self.env, "aom-master", "waiting", colors, base), "#2e2a22")
        self.assertEqual(M.state_background(self.env, "aom-ui", "idle", colors, base), BASE)
        self.assertEqual(M.state_background(self.env, None, "idle", colors, base), BASE)
        self.cfg_path.write_text("{broken")
        self.assertEqual(M.state_background(self.env, "aom-master", "idle", colors, base), BASE)

    def test_repaint_ops_bg_of(self):
        from state import merge_colors, repaint_ops
        entries = [{"window": 7, "socket": "unix:/s", "state": "idle", "role": "aom-master"}]
        self.assertEqual(repaint_ops(entries, "unix:/s", merge_colors(None), BASE), [(7, BASE)])
        self.assertEqual(repaint_ops(entries, "unix:/s", merge_colors(None), BASE, bg_of=lambda e: SLEEP), [(7, SLEEP)])


class ClaudeStateTogether(Base):
    """bin/claude-state の hook が、sleep のあいだ mode.role のペインを sleep 色で記録・塗る（偽の kitten）。"""

    def run_state(self, event, role, extra=None):
        kitten, calls = fake_kitten(self.d, ls_with(role))
        env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE_", "KITTY_"))}
        env.update(self.env, CLAUDE_KITTY_KITTEN=str(kitten), CLAUDE_STATE_SKIP_NESTED_CHECK="1",
                   KITTY_WINDOW_ID="4", KITTY_LISTEN_ON="unix:/fake/kitty-1")
        r = subprocess.run([sys.executable, str(STATE_BIN), "hook", event],
                           input=json.dumps(dict({"session_id": "s1"}, **(extra or {}))),
                           capture_output=True, text=True, env=env, timeout=20)
        self.assertEqual((r.returncode, r.stdout), (0, ""), r.stderr)
        rec = json.loads((self.d / "run" / "claude-state" / "s1.json").read_text())
        cols = [c[-1] for c in read_calls(calls) if "set-colors" in c]
        for c in read_calls(calls):
            for bad in FORBIDDEN:
                self.assertNotIn(bad, c)
        calls.unlink(missing_ok=True)
        return rec, cols

    def test_sleep_color_kept_by_claude_state(self):
        self.write_cfg()
        rec, cols = self.run_state("UserPromptSubmit", "aom-master")
        self.assertEqual((rec["background"], cols[-1]), ("#22282e", "background=#22282e"))  # active: いつもの色
        M.switch(self.env, self.cfg(), "sleep", "おやすみ", "test", now=NOW, kitten=self.kit)
        rec, cols = self.run_state("Stop", "aom-master")
        # ペインを見ている（偽の ls で入力先）ので done にならず idle。どちらでも sleep 色
        self.assertEqual((rec["state"], rec["background"], rec["idle_background"]), ("idle", SLEEP, SLEEP))
        self.assertEqual(cols[-1], f"background={SLEEP}")

    def expected(self, state, base=BASE):
        from state import background_for, merge_colors
        return background_for(state, merge_colors(None), base)

    def test_without_mode_section_same_as_before(self):
        """mode の節が無い・設定が壊れているとき、claude-state の色は mode の導入前と同じ（状態の色だけ）。"""
        from state import DEFAULT_BASE
        for text, base in ((json.dumps({"view": {}}), BASE), ("{broken", DEFAULT_BASE)):
            self.cfg_path.write_text(text)
            for event, state in (("UserPromptSubmit", "working"), ("Notification", "waiting")):
                rec, cols = self.run_state(event, "aom-master",
                                           {"notification_type": "permission_prompt"} if event == "Notification" else None)
                self.assertEqual((rec["state"], rec["background"], rec["idle_background"]),
                                 (state, self.expected(state, base), base), text)
                self.assertEqual(cols, [f"background={self.expected(state, base)}"])
            (self.d / "run" / "claude-state" / "s1.json").unlink()

    def test_waiting_keeps_its_color_in_sleep(self):
        self.write_cfg()
        M.switch(self.env, self.cfg(), "sleep", "おやすみ", "test", now=NOW, kitten=self.kit)
        rec, cols = self.run_state("UserPromptSubmit", "aom-master")
        self.assertEqual((rec["background"], cols[-1]), (SLEEP, f"background={SLEEP}"))
        rec, cols = self.run_state("Notification", "aom-master", {"notification_type": "permission_prompt"})
        self.assertEqual((rec["state"], rec["background"], rec["idle_background"]), ("waiting", "#2e2a22", SLEEP))
        self.assertEqual(cols[-1], "background=#2e2a22")

    def test_repaint_cli_uses_sleep_color(self):
        self.write_cfg()
        self.run_state("UserPromptSubmit", "aom-master")
        M.switch(self.env, self.cfg(), "sleep", "おやすみ", "test", now=NOW, kitten=self.kit)
        kitten, calls = fake_kitten(self.d, ls_with("aom-master"))
        env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE_", "KITTY_"))}
        env.update(self.env, CLAUDE_KITTY_KITTEN=str(kitten))
        r = subprocess.run([sys.executable, str(STATE_BIN), "repaint", "--to", "unix:/fake/kitty-1"],
                           capture_output=True, text=True, env=env, timeout=20)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"window 4: {SLEEP}", r.stdout)
        self.assertIn(["@", "--to", "unix:/fake/kitty-1", "set-colors", "--match", "id:4", f"background={SLEEP}"],
                      read_calls(calls))

    def test_state_falls_back_when_mode_unloadable(self):
        loader = importlib.machinery.SourceFileLoader("claude_state_cli_mode", str(STATE_BIN))
        spec = importlib.util.spec_from_loader("claude_state_cli_mode", loader)
        cs = importlib.util.module_from_spec(spec)
        loader.exec_module(cs)
        self.write_cfg()
        M.switch(self.env, self.cfg(), "sleep", "おやすみ", "test", now=NOW, kitten=self.kit)
        from state import merge_colors
        c = {"colors": merge_colors(None), "base": BASE}
        self.assertEqual(cs.pane_bg(self.env, "aom-master", "working", c), SLEEP)
        from unittest import mock
        with mock.patch.dict(sys.modules, {"mode": None}):                 # import mode が ImportError になる
            self.assertEqual(cs.pane_bg(self.env, "aom-master", "working", c), "#22282e")
            self.assertEqual(cs.pane_bg(self.env, "aom-master", "idle", c), BASE)

    def test_other_role_unaffected(self):
        self.write_cfg()
        M.switch(self.env, self.cfg(), "sleep", "おやすみ", "test", now=NOW, kitten=self.kit)
        rec, cols = self.run_state("UserPromptSubmit", "aom-ui")
        self.assertEqual((rec["background"], rec["idle_background"]), ("#22282e", BASE))

    def test_bin_hook_end_to_end(self):
        """bin/claude-mode の hook（役割は偽の kitten の ls から）→ 状態・色・文脈。"""
        self.write_cfg()
        kitten, calls = fake_kitten(self.d, ls_with("aom-master"))
        env = dict(self.env, CLAUDE_KITTY_KITTEN=str(kitten), CLAUDE_STATE_SKIP_NESTED_CHECK="1",
                   KITTY_WINDOW_ID="4", KITTY_LISTEN_ON="unix:/fake/kitty-1")
        r = subprocess.run([sys.executable, str(BIN), "hook", "UserPromptSubmit"],
                           input=json.dumps({"session_id": "s9", "prompt": "おやすみ"}),
                           capture_output=True, text=True, env=env, timeout=20)
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        self.assertIn("# 寝ている間", out["hookSpecificOutput"]["additionalContext"])
        self.assertIn(["@", "--to", "unix:/fake/kitty-1", "set-colors", "--match", "id:4", f"background={SLEEP}"],
                      read_calls(calls))
        r = subprocess.run([sys.executable, str(BIN), "hook", "SessionStart"],
                           input=json.dumps({"session_id": "s9", "source": "compact"}),
                           capture_output=True, text=True, env=env, timeout=20)
        self.assertIn("いまのモードは sleep です", json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"])
        (self.d / "ls.json").write_text(json.dumps(ls_with("aom-ui")))     # ほかの役割のペイン
        r = subprocess.run([sys.executable, str(BIN), "hook", "SessionStart"],
                           input=json.dumps({"session_id": "s8", "source": "startup"}),
                           capture_output=True, text=True, env=env, timeout=20)
        self.assertEqual((r.returncode, r.stdout), (0, ""))
        for c in read_calls(calls):
            for bad in FORBIDDEN:
                self.assertNotIn(bad, c)


class Cli(Base):
    def run_cli(self, *args, **env):
        return subprocess.run([sys.executable, str(BIN), *args], capture_output=True, text=True,
                              env=dict(self.env, CLAUDE_KITTY_KITTEN=str(self.d / "no-kitten"), **env), timeout=20)

    def test_get_and_set(self):
        self.assertEqual(self.run_cli().stdout, "active\n")
        self.write_cfg()
        self.assertEqual(self.run_cli("get").stdout, "active\n")
        r = self.run_cli("set", "sleep", "--reason", "手で")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("モードが sleep に切り替わりました（合図「手で」", r.stdout)
        self.assertIn("# 寝ている間", r.stdout)
        self.assertEqual(self.run_cli().stdout, "sleep\n")
        j = json.loads(self.run_cli("get", "--json").stdout)
        self.assertEqual((j["mode"], j["via"], j["reason"], j["signal"], j["configured"], j["recorded"]),
                         ("sleep", "set", "手で", "手で", True, True))
        self.assertEqual(json.loads(self.run_cli("--json").stdout)["mode"], "sleep")
        self.assertEqual(self.log.read_text().splitlines()[-1], f"MODE: sleep {j['at']} 「手で」")
        r = self.run_cli("set", "sleep")
        self.assertIn("すでに sleep", r.stdout)
        r = self.run_cli("set", "active")
        self.assertIn("「claude-mode set」", r.stdout)

    def test_set_without_config_refuses(self):
        r = self.run_cli("set", "sleep")
        self.assertEqual(r.returncode, 1)
        self.assertIsNone(M.read_state(self.env))
        self.assertEqual(self.run_cli("set", "night").returncode, 2)

    def test_get_ignores_state_when_unconfigured(self):
        self.write_cfg()
        self.run_cli("set", "sleep")
        self.cfg_path.unlink()
        self.assertEqual(self.run_cli("get").stdout, "active\n")


class DevWorkflow(Base):
    """SessionStart の開発の流れの知らせ（lib/devworkflow.py）。compact・resume のときだけ、スキルを入れた端末だけ。"""
    SKILL_SRC = ROOT / "contrib" / "skills" / "dev-workflow"

    def install_skill(self, cfgdir=None, how="copy"):
        skills = Path(cfgdir or (self.d / "home" / ".claude")) / "skills"
        skills.mkdir(parents=True, exist_ok=True)
        dst = skills / "dev-workflow"
        if how == "copy":
            dst.mkdir()
            (dst / "SKILL.md").write_text((self.SKILL_SRC / "SKILL.md").read_text(encoding="utf-8"), encoding="utf-8")
        elif how == "symlink":
            dst.symlink_to(self.SKILL_SRC)                    # SETUP.md の手順と同じ（フォルダへの symlink）
        elif how == "broken":
            dst.symlink_to(self.d / "no-such-dir" / "dev-workflow")
        elif how == "empty":
            dst.mkdir()                                       # フォルダだけあって SKILL.md が無い
        return dst / "SKILL.md"

    def ctx(self, out):
        self.assertEqual(sorted(out), ["hookSpecificOutput"])
        self.assertEqual(out["hookSpecificOutput"]["hookEventName"], "SessionStart")
        return out["hookSpecificOutput"]["additionalContext"]

    def test_only_compact_and_resume(self):
        path = self.install_skill()
        for src in ("compact", "resume", "fork"):          # fork = --resume … --fork-session（resume と同じ扱い）
            ctx = self.ctx(self.hook("SessionStart", {"source": src}))
            self.assertTrue(ctx.startswith("[dev-workflow] コードを変える仕事の途中なら"), ctx)
            self.assertIn(f"dev-workflow のスキル: {path}", ctx)
            self.assertIn("タスクリストに載せた「あとでやる仕事」が残っているか", ctx)
            self.assertNotIn("[claude-mode]", ctx)
        for src in ("startup", "clear", None, "", "other"):
            payload = {} if src is None else {"source": src}
            self.assertIsNone(self.hook("SessionStart", payload), src)
        self.assertIsNone(self.hook("UserPromptSubmit", {"prompt": "compact"}))  # SessionStart だけ
        self.assertEqual(self.kit.calls, [])
        self.assertEqual(self.files_written(), ["home/.claude/skills/dev-workflow/SKILL.md"])  # 何も書かない

    def test_without_skill_nothing(self):
        for src in SOURCES:
            self.assertIsNone(self.hook("SessionStart", {"source": src}))
        self.install_skill(how="empty")
        for src in SOURCES:
            self.assertIsNone(self.hook("SessionStart", {"source": src}))

    def test_claude_config_dir(self):
        other = self.d / "cc"
        self.install_skill()                                   # ~/.claude にはあるが、CLAUDE_CONFIG_DIR の先に無い
        env = dict(self.env, CLAUDE_CONFIG_DIR=str(other))
        self.assertIsNone(self.hook("SessionStart", {"source": "compact"}, env=env))
        path = self.install_skill(other)
        ctx = self.ctx(self.hook("SessionStart", {"source": "resume"}, env=env))
        self.assertIn(str(path), ctx)
        claude_home = self.d / "home" / ".claude"
        self.assertNotIn(str(claude_home), ctx)
        env = dict(self.env, CLAUDE_CONFIG_DIR="")              # 空は無いのと同じ（~/.claude）
        self.assertIn(str(claude_home), self.ctx(self.hook("SessionStart", {"source": "compact"}, env=env)))
        env = {k: v for k, v in self.env.items() if k != "HOME"}  # HOME も無ければ出さない（落ちない）
        self.assertIsNone(self.hook("SessionStart", {"source": "compact"}, env=env))

    def test_symlinked_skill(self):
        path = self.install_skill(how="symlink")
        self.assertIn(str(path), self.ctx(self.hook("SessionStart", {"source": "compact"})))

    def test_broken_symlink(self):
        self.install_skill(how="broken")
        for src in SOURCES:
            self.assertIsNone(self.hook("SessionStart", {"source": src}))

    def test_broken_or_empty_input(self):
        self.install_skill()
        for raw in ("{broken", "", "   ", "[1, 2]", "null", '"compact"', json.dumps({"source": "compact",
                                                                                     "hook_event_name": "Stop"})):
            self.assertIsNone(self.hook("SessionStart", raw=raw), raw)
        self.assertIsNone(self.hook("SessionStart", {"source": "compact", "agent_id": "a1"}))  # サブエージェント

    def test_together_with_mode(self):
        self.install_skill()
        self.write_cfg()
        ctx = self.ctx(self.hook("SessionStart", {"source": "compact"}))
        mode_part, note = ctx.split("\n\n[dev-workflow] ")
        self.assertTrue(mode_part.startswith("[claude-mode] いまのモードは active です"))
        self.assertIn("# 起きている間", mode_part)
        self.assertTrue(note.startswith("コードを変える仕事の途中なら"))
        for src in ("startup", "clear"):                       # モードの文だけ（今までと同じ）
            ctx = self.ctx(self.hook("SessionStart", {"source": src}))
            self.assertNotIn("[dev-workflow]", ctx)
            self.assertIn("いまのモードは active です", ctx)
        ctx = self.ctx(self.hook("SessionStart", {"source": "resume"}, role="dev-b"))  # ほかの役割: 知らせだけ
        self.assertTrue(ctx.startswith("[dev-workflow] "))
        self.assertIsNone(self.hook("SessionStart", {"source": "startup"}, role="dev-b"))

    def test_one_side_failing_keeps_the_other(self):
        self.install_skill()
        self.write_cfg()

        def bad_role(env, sid):
            raise RuntimeError("role lookup broke")
        out = M.hook_output("SessionStart", json.dumps({"session_id": "s1", "source": "compact"}), self.env,
                            now=NOW, role_of=bad_role, kitten=self.kit)
        self.assertTrue(self.ctx(out).startswith("[dev-workflow] "))
        import devworkflow
        orig = devworkflow.notice
        devworkflow.notice = lambda source, env: 1 / 0
        try:
            ctx = self.ctx(self.hook("SessionStart", {"source": "compact"}))
        finally:
            devworkflow.notice = orig
        self.assertNotIn("[dev-workflow]", ctx)
        self.assertIn("いまのモードは active です", ctx)
        log = (self.d / "run" / "claude-mode" / "errors.log").read_text()
        self.assertIn("hook SessionStart: RuntimeError: role lookup broke", log)
        self.assertIn("hook SessionStart dev-workflow: ZeroDivisionError", log)

    def test_notice_failure_without_mode_config(self):
        """設定 mode の節が無い端末で知らせの側が例外: 何も出さず、終了コード 0 で、errors.log にだけ残す。"""
        self.install_skill()
        import devworkflow
        loader = importlib.machinery.SourceFileLoader("claude_mode_cli", str(BIN))
        CLI = importlib.util.module_from_spec(importlib.util.spec_from_loader("claude_mode_cli", loader))
        loader.exec_module(CLI)
        with mock.patch.object(devworkflow, "notice", side_effect=RuntimeError("notice broke")):
            self.assertIsNone(self.hook("SessionStart", {"source": "compact"}))
            buf = io.StringIO()
            with mock.patch.object(sys, "stdin", io.StringIO(json.dumps({"session_id": "s1", "source": "compact"}))), \
                    contextlib.redirect_stdout(buf):
                rc = CLI.cmd_hook("SessionStart", self.env)
        self.assertEqual((rc, buf.getvalue()), (0, ""))
        log = (self.d / "run" / "claude-mode" / "errors.log").read_text()
        self.assertIn("hook SessionStart dev-workflow: RuntimeError: notice broke", log)
        self.assertEqual(len(log.splitlines()), 1)              # 直前と同じ文は書かない（2 回目は重ならない）

    def test_paint_failure_keeps_both_texts(self):
        """モードの文の組み立ての中で paint だけが例外: モードの文と知らせの両方が出て、paint の失敗は記録に残る。"""
        self.install_skill()
        self.write_cfg()
        with mock.patch.object(M, "paint", side_effect=RuntimeError("paint broke")):
            ctx = self.ctx(self.hook("SessionStart", {"source": "resume"}))
        self.assertTrue(ctx.startswith("[claude-mode] いまのモードは active です"))
        self.assertIn("\n\n[dev-workflow] ", ctx)
        self.assertIn("paint: RuntimeError: paint broke", (self.d / "run" / "claude-mode" / "errors.log").read_text())

    def test_bin_hook(self):
        self.install_skill(how="symlink")
        env = dict(self.env, CLAUDE_KITTY_KITTEN=str(self.d / "no-kitten"))
        for src, want in (("compact", True), ("resume", True), ("fork", True), ("startup", False), ("clear", False)):
            r = subprocess.run([sys.executable, str(BIN), "hook", "SessionStart"],
                               input=json.dumps({"session_id": "s1", "source": src}),
                               capture_output=True, text=True, env=env, timeout=20)
            self.assertEqual((r.returncode, r.stderr), (0, ""), src)
            if want:
                self.assertTrue(r.stdout.isascii())
                self.assertIn("[dev-workflow]", json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"])
            else:
                self.assertEqual(r.stdout, "", src)
        for raw in ("{broken", ""):
            r = subprocess.run([sys.executable, str(BIN), "hook", "SessionStart"], input=raw,
                               capture_output=True, text=True, env=env, timeout=20)
            self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""))

    def test_skill_file_in_repo(self):
        text = (self.SKILL_SRC / "SKILL.md").read_text(encoding="utf-8")
        head = text.split("---\n")[1]
        self.assertIn("name: dev-workflow\n", head)
        self.assertIn("description: ", head)


class Install(unittest.TestCase):
    def test_merge_hooks_part(self):
        sys.path.insert(0, str(ROOT / "tools"))
        import merge_hooks as MH
        _lines, new = MH.install({}, "/r", ["mode"])
        self.assertEqual(sorted(new["hooks"]), ["SessionStart", "UserPromptSubmit"])
        self.assertEqual(new["hooks"]["SessionStart"][0]["hooks"][0],
                         {"type": "command", "command": "/r/bin/claude-mode hook SessionStart", "timeout": 10})
        self.assertEqual(MH.status(new)["mode"], ("all", []))
        self.assertNotIn("mode", MH.parse_parts(""))  # 明示したときだけ（--all にも入れない）
        text = (ROOT / "tools/install.sh").read_text()
        self.assertIn("hook_parts=state,guard;", text)
        self.assertIn('"waits","mode"}', text)


if __name__ == "__main__":
    unittest.main(verbosity=1)
