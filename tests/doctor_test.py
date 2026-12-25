#!/usr/bin/env python3
"""claude-kitty doctor（lib/doctor.py）と config.example.json の単体テスト（偽の環境だけを使う）。"""
import isolate  # noqa: F401  本物の KWin・kitty に届かないように、ほかより先に
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(ROOT / "tools"))
import doctor as D  # noqa: E402
import merge_hooks as M  # noqa: E402

LS_OK = [{"tabs": [{"layout": "splits", "layout_state": {"class": "Splits", "pairs": {"one": 1, "two": 2}}, "windows": []}]}]
LS_OLD = [{"tabs": [{"layout": "splits", "layout_state": {"class": "Splits"}, "windows": []}]}]


class FakeWorld:
    """一時の HOME に「全部入った」状態を作り、外のコマンドの答えを決める。"""

    def __init__(self, root):
        self.root = Path(root)
        self.home = self.root / "home"
        kbin = self.home / ".local/kitty.app/bin"
        kbin.mkdir(parents=True)
        for n in ("kitty", "kitten"):
            (kbin / n).write_text("")
        self.bin = self.home / ".local/bin"
        self.bin.mkdir(parents=True)
        for p in (ROOT / "bin").iterdir():
            if p.is_file() and os.access(p, os.X_OK):
                (self.bin / p.name).symlink_to(p)
        (self.home / ".claude").mkdir()
        _l, data = M.install({"model": "x"}, str(ROOT), list(M.PARTS))
        data["disableAgentView"] = True  # 「全部入った」= 背景セッションも勧めどおり切ってある
        (self.home / ".claude/settings.json").write_text(json.dumps(data))
        self.kdir = self.home / ".config/kitty"
        self.kdir.mkdir(parents=True)
        (self.kdir / "kitty.conf").write_text(f"font_size 11\ninclude {ROOT}/kitty/claude-kitty.conf\n")
        (self.kdir / "claude_state_watcher.py").symlink_to(ROOT / "kitty/claude_state_watcher.py")
        udir = self.home / ".config/systemd/user"
        udir.mkdir(parents=True)
        for u in D.UNITS:
            (udir / u).write_text("[Unit]\n")
        self.run_dir = self.root / "run"
        self.run_dir.mkdir()
        self.answers = {"kitty": (0, "kitty 0.51.0 created by Kovid Goyal\n"), "ls": (0, json.dumps(LS_OK)),
                        "is-enabled": (0, "enabled\n"), "is-active": (0, "active\n"), "node": (0, "v22.3.0\n"),
                        "qdbus": (0, ""), "flatpak": (0, "")}
        self.which_map = {"systemctl": "/usr/bin/systemctl", "node": "/usr/bin/node", "qdbus": "/usr/bin/qdbus",
                          "flatpak": "/usr/bin/flatpak"}
        self.calls = []

    def env(self, **extra):
        e = {"HOME": str(self.home), "PATH": f"{self.bin}:/usr/bin", "XDG_RUNTIME_DIR": str(self.run_dir),
             "KITTY_LISTEN_ON": "unix:/fake/kitty-1", "CLAUDE_KITTY_CONFIG": str(self.root / "config.json"),
             "CLAUDE_LANG_CHECK_LANGUAGE": "ja"}
        e.update(extra)
        return {k: v for k, v in e.items() if v is not None}

    def run(self, argv, timeout):
        self.calls.append(argv)
        name = os.path.basename(argv[0])
        if name == "kitten":
            return self.answers["ls"]
        if name == "systemctl":
            return self.answers[argv[2]]
        return self.answers.get(name, (None, "no such command"))

    def ctx(self, os_name="Linux", python=(3, 12, 1), **env):
        # ディスクは偽の statvfs で（手元の /tmp の使い方で結果が変わらないよう）。容量 10%・inode 5%
        low = os.statvfs_result((4096, 4096, 1000, 900, 900, 1000, 950, 950, 0, 255))
        return D.Ctx(env=self.env(**env), os_name=os_name, run=self.run, which=self.which_map.get, repo=ROOT, python=python,
                     statvfs=lambda p: low)


class Doctor(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.w = FakeWorld(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def result(self, ctx, *args):
        out = io.StringIO()
        rc = D.main(list(args), ctx=ctx, out=out)
        return rc, out.getvalue()

    def by_name(self, ctx):
        return {i["name"]: i for i in D.run_checks(ctx).items}

    def test_all_good(self):
        rc, text = self.result(self.w.ctx())
        self.assertEqual(rc, 0, text)
        self.assertIn("問題 0 件、注意 0 件", text)
        self.assertNotIn("NG", text)
        self.assertIn("OK   kitty: 0.51.0", text)
        self.assertIn("OK   layout_state.pairs", text)
        self.assertIn("OK   hook: claude-guard: 入っている", text)
        self.assertIn("OK   設定ファイル: 無い", text)
        # kitty には ls だけ、systemd には is-enabled / is-active だけ
        for argv in self.w.calls:
            if os.path.basename(argv[0]) == "kitten":
                self.assertEqual(argv[1:], ["@", "--to", "unix:/fake/kitty-1", "ls"])
            if os.path.basename(argv[0]) == "systemctl":
                self.assertIn(argv[2], ("is-enabled", "is-active"))

    def test_records_row(self):
        name = "記録（後から数える）"
        row = self.by_name(self.w.ctx())[name]
        self.assertEqual(row["status"], "ok")
        self.assertIn(str(self.w.home / ".local/state/claude-kitty"), row["detail"])
        self.assertIn("guard/blocks.jsonl まだ無い", row["detail"])
        st = self.w.root / "xs"
        (st / "claude-kitty" / "state").mkdir(parents=True)
        (st / "claude-kitty" / "state" / "tasks.jsonl").write_text("{}\n" * 1000)
        (st / "claude-kitty" / "guard").write_text("not a folder")
        row = self.by_name(self.w.ctx(XDG_STATE_HOME=str(st)))[name]
        self.assertEqual(row["status"], "warn")  # 書けない置き場は注意（hook は黙って続ける）
        self.assertIn("state/tasks.jsonl 2 KB", row["detail"])
        (st / "claude-kitty" / "state" / "transitions.jsonl").write_text("")
        self.assertIn("state/transitions.jsonl 0 B", self.by_name(self.w.ctx(XDG_STATE_HOME=str(st)))[name]["detail"])
        self.assertIn("書けない: guard/blocks.jsonl", row["detail"])

    def test_json(self):
        rc, text = self.result(self.w.ctx(), "--json")
        data = json.loads(text)
        self.assertEqual((rc, data["ok"], data["problems"]), (0, True, 0))
        self.assertTrue(all(set(i) == {"status", "name", "detail", "fix"} for i in data["checks"]))
        self.assertEqual(self.result(self.w.ctx(), "--bogus")[0], 2)

    def test_problems_are_reported_with_fixes(self):
        os.unlink(self.w.bin / "claude-view")
        (self.w.bin / "claude-show").unlink()
        (self.w.bin / "claude-show").write_text("other")
        data = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "claude-state hook Stop"}]}]}}
        (self.w.home / ".claude/settings.json").write_text(json.dumps(data))
        (self.w.kdir / "kitty.conf").write_text("font_size 11\n")
        (self.w.kdir / "claude_state_watcher.py").unlink()
        self.w.answers.update({"ls": (1, "Error: remote control is disabled"), "is-enabled": (1, "disabled\n"),
                               "node": (0, "v18.0.0\n"), "qdbus": (1, ""), "flatpak": (1, "")})
        (self.w.root / "config.json").write_text('{"view": {"left": ""}, "lang": {"threshold": 5}, "roster": {"generations": 0}}')
        ctx = self.w.ctx(python=(3, 8, 10))
        rc, text = self.result(ctx)
        self.assertEqual(rc, 1)
        items = self.by_name(ctx)
        expect_ng = {"kitten @ ls": "install.sh --kitty", "kitty.conf のリモート操作": "install.sh --kitty",
                     "python3": "3.9", "コマンドのリンク": "install.sh --links",
                     "hook: claude-state（状態の色）": "--hooks=state",
                     "systemd: claude-state-watch.service": "enable --now", "設定: view": "docs/config.md",
                     "設定: lang": "docs/config.md", "設定: roster": "docs/config.md"}
        for name, fix in expect_ng.items():
            self.assertEqual(items[name]["status"], "ng", name)
            self.assertIn(fix, items[name]["fix"], name)
        self.assertIn("claude-view", items["コマンドのリンク"]["detail"])
        self.assertIn("別のファイル: claude-show", items["コマンドのリンク"]["detail"])
        for name in ("node", "KWin", "Chrome", "hook: claude-guard", "kitty.conf の watcher", "kitty.conf の filter_notification"):
            self.assertEqual(items[name]["status"], "warn", name)
        self.assertEqual(items["設定: state"]["status"], "ok")
        # 1 行ずつ、直し方は → の後
        line = next(x for x in text.splitlines() if x.startswith("NG   コマンドのリンク"))
        self.assertIn("  → tools/install.sh --links", line)

    def test_lang_is_only_a_warning(self):
        # lang は --hooks=lang で入れる人だけのもの。入っていなくても、言語が無くても NG にしない
        _l, data = M.install({}, str(ROOT), ["state", "guard"])
        (self.w.home / ".claude/settings.json").write_text(json.dumps(data))
        rc, text = self.result(self.w.ctx())
        self.assertEqual(rc, 0, text)
        self.assertIn("注意 hook: claude-lang-check: 入っていない  → 使うなら tools/install.sh --hooks=lang", text)
        _l, data = M.install({}, str(ROOT), list(M.PARTS))
        (self.w.home / ".claude/settings.json").write_text(json.dumps(data))
        items = self.by_name(self.w.ctx(CLAUDE_LANG_CHECK_LANGUAGE=None))
        self.assertEqual(items["hook: claude-lang-check の言語"]["status"], "warn")

    def test_prompt_suffix_rows(self):
        # suffix は任意: 入っていなくても OK（注意も出さない）。入っていてツールが無ければ NG。設定の誤りは NG
        name = "hook: claude-prompt-suffix（文の最後の略号）"
        settings = self.w.home / ".claude/settings.json"
        items = self.by_name(self.w.ctx())                       # FakeWorld は全部入れる
        self.assertEqual((items[name]["status"], items[name]["detail"]), ("ok", "入っている"))
        (self.w.root / "config.json").write_text('{"prompt_suffix": {"suffixes": {"tldr": "要約する。"}}}')
        self.assertEqual(self.by_name(self.w.ctx())["設定: prompt_suffix"]["status"], "ok")
        _l, data = M.install({}, str(ROOT), ["state", "guard"])
        settings.write_text(json.dumps(data))
        items = self.by_name(self.w.ctx())
        self.assertEqual(items[name]["status"], "ok")
        self.assertIn("--hooks=suffix", items[name]["detail"])
        data["hooks"]["UserPromptSubmit"].append({"hooks": [{"type": "command", "command": "/nonexistent/claude-prompt-suffix"}]})
        settings.write_text(json.dumps(data))
        self.assertEqual(self.by_name(self.w.ctx())[name]["status"], "ng")
        (self.w.root / "config.json").write_text('{"prompt_suffix": {"suffixes": {"wdt": 3}}}')
        items = self.by_name(self.w.ctx())
        self.assertEqual(items["設定: prompt_suffix"]["status"], "ng")
        self.assertIn("suffixes.wdt", items["設定: prompt_suffix"]["detail"])

    def test_model_policy_rows(self):
        name = "モデルの切り替え"
        cfg = self.w.root / "config.json"
        settings = self.w.home / ".claude/settings.json"
        items = self.by_name(self.w.ctx())                       # 設定なし = 無効。hook は入っている（FakeWorld は全部入れる）
        self.assertEqual(items[name]["status"], "ok")
        self.assertIn("無効", items[name]["detail"])
        self.assertIn("何もしない", items[name]["detail"])
        _l, data = M.install({}, str(ROOT), ["state", "guard"])
        settings.write_text(json.dumps(data))
        items = self.by_name(self.w.ctx())
        self.assertEqual((items[name]["status"], items[name]["detail"]), ("ok", "無効（model_policy.enabled が false）"))
        self.assertNotIn("hook: claude-presence（モデルの切り替え）", items)   # 使う人だけのもの（注意を出さない）
        cfg.write_text('{"model_policy": {"enabled": true}}')
        items = self.by_name(self.w.ctx())
        self.assertEqual(items[name]["status"], "ng")
        self.assertIn("--hooks=model", items[name]["fix"])
        self.assertEqual(items["設定: model_policy"]["status"], "ok")
        _l, data = M.install({}, str(ROOT), ["state", "guard", "model"])
        settings.write_text(json.dumps(data))
        items = self.by_name(self.w.ctx())
        self.assertEqual(items[name]["status"], "ok")
        self.assertIn("20 分", items[name]["detail"])
        self.assertIn("haiku", items[name]["detail"])
        _l, data = M.install({}, str(ROOT), ["guard", "model"])  # 人の入力を記録する claude-state が無い
        settings.write_text(json.dumps(data))
        items = self.by_name(self.w.ctx())
        self.assertEqual(items[name]["status"], "ng")
        self.assertIn("--hooks=state", items[name]["fix"])
        cfg.write_text('{"model_policy": {"enabled": "yes"}}')
        items = self.by_name(self.w.ctx())
        self.assertEqual(items["設定: model_policy"]["status"], "ng")
        self.assertNotIn(name, items)

    def test_model_policy_rows_advise(self):
        name = "モデルの切り替え"
        cfg = self.w.root / "config.json"
        settings = self.w.home / ".claude/settings.json"
        cfg.write_text('{"model_policy": {"enabled": true, "action": "advise"}}')
        items = self.by_name(self.w.ctx())                       # FakeWorld は hook を全部入れる
        self.assertEqual(items[name]["status"], "ok")
        self.assertIn("知らせるだけ", items[name]["detail"])
        self.assertIn("haiku でない", items[name]["detail"])
        self.assertNotIn("有効（", items[name]["detail"])         # 切り替えるとは書かない
        self.assertEqual(items["設定: model_policy"]["status"], "ok")
        _l, data = M.install({}, str(ROOT), ["state", "guard"])  # claude-presence の hook が無い
        settings.write_text(json.dumps(data))
        items = self.by_name(self.w.ctx())
        self.assertEqual(items[name]["status"], "ng")
        self.assertIn("知らせるだけ", items[name]["detail"])
        self.assertIn("hook が入っていない", items[name]["detail"])
        self.assertIn("--hooks=model", items[name]["fix"])
        cfg.write_text('{"model_policy": {"enabled": true, "action": "warn"}}')
        items = self.by_name(self.w.ctx())
        self.assertEqual(items["設定: model_policy"]["status"], "ng")
        self.assertNotIn(name, items)

    def test_old_kitty_without_pairs(self):
        self.w.answers["ls"] = (0, json.dumps(LS_OLD))
        items = self.by_name(self.w.ctx())
        self.assertEqual(items["layout_state.pairs"]["status"], "ng")
        self.assertIn("0.51", items["layout_state.pairs"]["fix"])

    def test_no_running_kitty_is_only_a_warning(self):
        items = self.by_name(self.w.ctx(KITTY_LISTEN_ON=None))
        self.assertEqual(items["kitten @ ls"]["status"], "warn")
        self.assertEqual(items["layout_state.pairs"]["status"], "warn")

    def test_missing_kitty(self):
        shutil.rmtree(self.w.home / ".local/kitty.app")
        items = self.by_name(self.w.ctx())
        self.assertEqual(items["kitty"]["status"], "ng")
        self.assertIn("SETUP.md", items["kitty"]["fix"])

    def test_broken_settings_json(self):
        (self.w.home / ".claude/settings.json").write_text("{nope")
        items = self.by_name(self.w.ctx())
        self.assertEqual(items["settings.json"]["status"], "ng")

    def test_service_enabled_but_failed(self):
        self.w.answers["is-active"] = (3, "failed\n")
        items = self.by_name(self.w.ctx())
        self.assertEqual(items["systemd: claude-state-watch.service"]["status"], "ng")
        self.assertIn("journalctl", items["systemd: claude-state-watch.service"]["fix"])

    def test_unit_not_installed_is_warning(self):
        (self.w.home / ".config/systemd/user/claude-session-stats.timer").unlink()
        items = self.by_name(self.w.ctx())
        self.assertEqual(items["systemd: claude-session-stats.timer"]["status"], "warn")

    def test_macos(self):
        # Chrome は claude-browser と同じ探し方（lib/browser.py。~/Applications の Google Chrome.app の実行ファイル）
        app = self.w.home / "Applications/Google Chrome.app/Contents/MacOS"
        os.makedirs(app)
        (app / "Google Chrome").write_text("")
        rc, text = self.result(self.w.ctx(os_name="Darwin"))
        self.assertEqual(rc, 0, text)
        items = self.by_name(self.w.ctx(os_name="Darwin"))
        self.assertNotIn("systemd", items)
        self.assertEqual(items["launchd: claude-kitty.state-watch"]["status"], "warn")   # 入っていない
        self.assertIn("--launchd", items["launchd: claude-kitty.state-watch"]["fix"])
        self.assertEqual(items["KWin"]["status"], "skip")
        self.assertEqual(items["Chrome"]["status"], "ok")
        self.assertIn("Library/Application Support/claude-kitty/browser-profiles", items["Chrome"]["detail"])
        self.assertIn("python3", items)
        # 3.9（macOS の Command Line Tools の python3）で通り、3.8 は NG で Homebrew を案内する
        self.assertEqual(self.by_name(self.w.ctx(os_name="Darwin", python=(3, 9, 6)))["python3"]["status"], "ok")
        old = self.by_name(self.w.ctx(os_name="Darwin", python=(3, 8, 9)))["python3"]
        self.assertEqual(old["status"], "ng")
        self.assertIn("brew install python", old["fix"])
        self.assertFalse([a for a in self.w.calls if os.path.basename(a[0]) in ("systemctl", "qdbus", "flatpak")])

    def test_kitty_conf_include_and_relative_watcher(self):
        # include を辿る（相対パスは設定ディレクトリから）、最後の listen_on が効く
        (self.w.kdir / "extra.conf").write_text("listen_on none\n")
        (self.w.kdir / "kitty.conf").write_text(f"include {ROOT}/kitty/claude-kitty.conf\ninclude extra.conf\n")
        items = self.by_name(self.w.ctx())
        self.assertEqual(items["kitty.conf のリモート操作"]["status"], "ng")
        (self.w.kdir / "kitty.conf").write_text(f"include extra.conf\ninclude {ROOT}/kitty/claude-kitty.conf\n")
        items = self.by_name(self.w.ctx())
        self.assertEqual(items["kitty.conf のリモート操作"]["status"], "ok")
        self.assertEqual(items["kitty.conf の watcher"]["status"], "ok")
        (self.w.kdir / "kitty.conf").write_text("include kitty.conf\n")       # 循環しても止まる
        self.assertEqual(self.by_name(self.w.ctx())["kitty.conf のリモート操作"]["status"], "ng")

    def test_pid_check_without_proc(self):
        # /proc の無い macOS でもソケットの kitty が生きているかを見分ける（signal 0）
        import statewatch
        self.assertTrue(statewatch._proc_exists(os.getpid()))
        p = subprocess.Popen(["true"])
        p.wait()
        self.assertFalse(statewatch._proc_exists(p.pid))
        self.assertFalse(statewatch._proc_exists(2 ** 40))

    def test_a_crashing_check_does_not_hide_the_rest(self):
        def boom(ctx, rep):
            raise RuntimeError("x")
        old = D.CHECKS
        D.CHECKS = [boom] + old
        try:
            rep = D.run_checks(self.w.ctx())
        finally:
            D.CHECKS = old
        self.assertEqual(rep.items[0]["status"], "ng")
        self.assertGreater(len(rep.items), 5)

    def test_cli_entry(self):
        # claude-kitty doctor が lib/doctor.py を呼ぶ（偽の HOME。kitty が無いので NG で 1）
        # 本物の qdbus・flatpak・Chrome に届かないよう、PATH は起動に要るものへのリンクだけにする
        tools = self.w.root / "cli-tools"
        tools.mkdir()
        for name in ("python3", "dirname", "readlink"):
            (tools / name).symlink_to(shutil.which(name))
        env = {"HOME": str(self.w.root / "empty"), "PATH": str(tools), "XDG_RUNTIME_DIR": str(self.w.run_dir),
               "CLAUDE_KITTY_CONFIG": str(self.w.root / "none.json")}
        r = subprocess.run([str(ROOT / "bin/claude-kitty"), "doctor", "--json"], env=env, capture_output=True,
                           text=True, timeout=60)
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertFalse(json.loads(r.stdout)["ok"])


    def test_statusline_row(self):
        # statusLine は任意: 無し・別のもの・claude-statusline のどれでも ok。claude-statusline のツールが無いときだけ NG
        sp = self.w.home / ".claude/settings.json"
        base = json.loads(sp.read_text())

        def row(sl):
            sp.write_text(json.dumps(dict(base, **({} if sl is None else {"statusLine": sl}))))
            return self.by_name(self.w.ctx())["statusLine"]
        r = row(None)
        self.assertEqual(r["status"], "ok")
        self.assertIn("無し", r["detail"])
        r = row({"type": "command", "command": "~/.claude/mine.sh"})
        self.assertEqual(r["status"], "ok")
        self.assertIn("別のもの", r["detail"])
        r = row({"type": "command", "command": str(ROOT / "bin/claude-statusline")})
        self.assertEqual(r["status"], "ok")
        self.assertIn("claude-statusline（", r["detail"])
        r = row({"type": "command", "command": "~/.local/bin/claude-statusline"})  # FakeWorld のリンク
        self.assertEqual(r["status"], "ok")
        r = row({"type": "command", "command": "/nonexistent/bin/claude-statusline"})
        self.assertEqual(r["status"], "ng")
        self.assertIn("install.sh --links", r["fix"])
        sp.write_text("{broken")
        self.assertNotIn("statusLine", self.by_name(self.w.ctx()))  # settings.json の行で NG にする

    def test_statusline_name_config_row(self):
        # statusline.name は知っている項目（知らない項目の検査に掛からない）。true / false 以外は NG
        cfg = self.w.root / "config.json"
        for v in (True, False):
            with self.subTest(v=v):
                cfg.write_text(json.dumps({"statusline": {"name": v}}))
                self.assertEqual(self.by_name(self.w.ctx())["設定: statusline"]["status"], "ok")
        cfg.write_text(json.dumps({"statusline": {"name": None}}))
        r = self.by_name(self.w.ctx())["設定: statusline"]
        self.assertEqual(r["status"], "ng")
        self.assertIn("statusline.name", r["detail"])

    def test_statusline_tabbar_config_row(self):
        # tabbar_accounts・tabbar_current は知っている項目。正しい値は ok、誤った値は NG で項目の名前が出る
        cfg = self.w.root / "config.json"
        for sl in ({"tabbar_accounts": "labeled", "tabbar_current": False}, {"tabbar_accounts": "all", "tabbar_current": True}):
            with self.subTest(sl=sl):
                cfg.write_text(json.dumps({"statusline": sl}))
                self.assertEqual(self.by_name(self.w.ctx())["設定: statusline"]["status"], "ok")
        for key, v in (("tabbar_accounts", "some"), ("tabbar_current", None)):
            with self.subTest(key=key):
                cfg.write_text(json.dumps({"statusline": {key: v}}))
                r = self.by_name(self.w.ctx())["設定: statusline"]
                self.assertEqual(r["status"], "ng")
                self.assertIn(f"statusline.{key}", r["detail"])


class RosterLeads(unittest.TestCase):
    """view.leads を使う端末だけ: 名簿の leads（待ちの知らせの回し先）が書かれているかの 1 行。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.w = FakeWorld(self.tmp.name)
        self.rdir = self.w.home / ".local/share/claude-kitty"
        self.rdir.mkdir(parents=True)

    def config(self, view):
        (self.w.root / "config.json").write_text(json.dumps({"view": view}))

    def roster(self, **data):
        (self.rdir / "roster.json").write_text(json.dumps(dict({"version": 1, "left": "main", "tabs": [],
                                                                "sessions": {}}, **data)))

    def item(self):
        return {i["name"]: i for i in D.run_checks(self.w.ctx()).items}.get("名簿の統括の対応")

    def test_no_line_single_lead(self):
        self.roster(leads={"dev-a": "main"}, saved_at=time.time())
        self.assertIsNone(self.item())                       # 設定ファイルなし
        self.config({"left": "main"})
        self.assertIsNone(self.item())                       # view.leads なし

    def test_ok_line(self):
        self.config({"left": "main", "leads": ["lead-b"]})
        self.roster(leads={"dev-a": "main", "dev-c": "lead-b", "bad,x": "lead-b"}, saved_at=time.time() - 120)
        it = self.item()
        self.assertEqual(it["status"], "ok", it)
        self.assertIn("2 役割（2 分前の保存", it["detail"])

    def test_warn_without_leads_field(self):
        self.config({"left": "main", "leads": ["lead-b"]})
        self.roster(saved_at=time.time())
        it = self.item()
        self.assertEqual(it["status"], "warn", it)
        self.assertIn("名簿に leads が無い", it["detail"])

    def test_warn_old_or_missing_roster(self):
        self.config({"left": "main", "leads": ["lead-b"]})
        self.roster(leads={"dev-c": "lead-b"}, saved_at=time.time() - 3 * 3600)
        self.assertIn("3 時間前の保存", self.item()["detail"])
        self.assertEqual(self.item()["status"], "warn")
        (self.rdir / "roster.json").unlink()
        it = self.item()
        self.assertEqual(it["status"], "warn")
        self.assertIn("名簿が無い", it["detail"])


class ConfigExample(unittest.TestCase):
    """config.example.json の全部の節が、各ツールの読み込みで問題なく読め、docs/config.md に全部の項目がある。"""

    PATH = ROOT / "config.example.json"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = {"HOME": self.tmp.name, "CLAUDE_KITTY_CONFIG": str(self.PATH)}
        self.data = json.loads(self.PATH.read_text())

    def tearDown(self):
        self.tmp.cleanup()

    def test_every_section_present(self):
        self.assertEqual(set(self.data), {"view", "kitty", "browser", "state", "lang", "guard_hook", "session_stats", "roster",
                                          "relay", "model_policy", "disk_watch", "statusline", "waits", "prompt_suffix",
                                          "mode", "permission_watch", "agent_context"})

    def test_loaders_read_example(self):
        from config import load_roster_config, load_state_config, load_view_config
        from guardhook import load_guard_config
        from langcheck import load_lang_config
        from sessionstats import DEFAULTS, load_settings
        v = load_view_config(self.env, self.PATH)
        self.assertEqual((v["left"], v["restore"], v["guard"]), ("main", [["dev-a"], ["dev-b"]], []))
        self.assertEqual(v["leads"], [])
        s = load_state_config(self.env, self.PATH)
        self.assertEqual(s["base"], "#232627")
        self.assertEqual(s["colors"]["waiting"], {"background": "#2e2a22", "name": 208})
        self.assertEqual(s["notice"], {"contains": [], "prefix": []})  # 既定と同じ（印は例として docs/config.md に）
        from config import load_browser_config
        self.assertEqual(load_browser_config(self.env, self.PATH), {"enabled": True, "command": None, "profile_root": None,
                                                                    "save_passwords": False})
        lang, problems = load_lang_config(self.env, self.PATH)
        self.assertEqual(problems, [])
        self.assertEqual(lang, self.data["lang"])
        guards, problems = load_guard_config(self.env, self.PATH)
        self.assertEqual(problems, [])
        g = guards[0]
        self.assertEqual((g["name"], g["enabled"], len(g["commands"]), len(g["allow_commands"])), ("presenting", False, 3, 1))
        self.assertEqual(set(self.data["guard_hook"]["guards"]["presenting"]) - {"enabled"},
                         {k for k in g if k not in ("name", "enabled")})                # 全項目を書いている
        st = load_settings(self.env, self.PATH)
        self.assertEqual(st["master"], "main")
        self.assertEqual(set(self.data["session_stats"]), set(DEFAULTS))
        r = load_roster_config(self.env, self.PATH)
        self.assertEqual(r, self.data["roster"])
        from config import load_kitty_config
        self.assertEqual(load_kitty_config(self.env, self.PATH), self.data["kitty"])
        from config import load_relay_config
        rl = load_relay_config(self.env, self.PATH)
        self.assertEqual(rl["receivers"], ["main"])  # "left" は view.left
        self.assertEqual(rl["peers"], self.data["relay"]["peers"])
        self.assertEqual({k: rl[k] for k in self.data["relay"] if k not in ("receivers",)},
                         {k: v for k, v in self.data["relay"].items() if k != "receivers"})
        from config import load_model_policy
        from presence import DEFAULT_MODEL_POLICY
        self.assertEqual(load_model_policy(self.env, self.PATH), self.data["model_policy"])
        self.assertEqual(self.data["model_policy"], DEFAULT_MODEL_POLICY)  # 写しただけでは切り替えない（既定と同じ）
        from config import DEFAULT_DISK_WATCH, load_disk_watch_config
        self.assertEqual(load_disk_watch_config(self.env, self.PATH), self.data["disk_watch"])
        self.assertEqual(self.data["disk_watch"], DEFAULT_DISK_WATCH)  # 写しただけでは送らない（既定と同じ）
        from config import DEFAULT_PERMISSION_WATCH, load_permission_watch_config
        self.assertEqual(load_permission_watch_config(self.env, self.PATH), self.data["permission_watch"])
        self.assertEqual(self.data["permission_watch"], DEFAULT_PERMISSION_WATCH)  # 写しただけでは知らせない（既定と同じ）
        from config import DEFAULT_STATUSLINE, load_statusline_config
        self.assertEqual(self.data["statusline"], DEFAULT_STATUSLINE)  # 写しても既定と同じ動き
        self.assertEqual(load_statusline_config(self.env, self.PATH)["weekly_roles"], ["main"])  # "left" は view.left
        from promptsuffix import DEFAULTS as PS, load_config as load_ps
        self.assertEqual(self.data["prompt_suffix"], PS)                # 写しても既定と同じ動き
        self.assertEqual(load_ps(self.env, self.PATH)[1], [])
        from mode import load_config as load_mode
        m, problems = load_mode(self.env, self.PATH)
        self.assertEqual(problems, [])
        self.assertFalse(m["on"])                                        # 写しただけでは働かない（enabled: false）
        self.assertEqual({k: m[k] for k in self.data["mode"]}, self.data["mode"])
        from agentcontext import DEFAULT_AGENT_CONTEXT, load_config as load_agent_context
        self.assertEqual(load_agent_context(self.env, self.PATH), self.data["agent_context"])
        self.assertEqual(self.data["agent_context"], DEFAULT_AGENT_CONTEXT)  # 写しただけでは何も入れない（既定と同じ）

    def test_example_guard_blocks_nothing_when_copied(self):
        import guardhook as gh
        data = {"tool_name": "Bash", "tool_input": {"command": "claude-view all"}, "cwd": "/", "session_id": "s"}
        self.assertIsNone(gh.evaluate(data, self.env, path=self.PATH))
        self.assertEqual(gh.load_wait_loop_check(self.env, self.PATH), (True, None))

    def test_docs_mention_every_key(self):
        doc = (ROOT / "docs/config.md").read_text()
        for section, body in self.data.items():
            self.assertIn(f"## {section}", doc)
            keys = list(body)
            if section == "guard_hook":
                keys = list(body["guards"]["presenting"]) + [k for k in body if k != "guards"]
            for k in keys:
                self.assertTrue(re.search(rf"`{re.escape(k)}[`.]", doc), f"{section}.{k} が docs/config.md に無い")
        for k in self.data["state"]["colors"]:
            self.assertIn(f"`{k}`", doc)

    def test_defaults_in_docs_match_code(self):
        # 表の「既定」の列が、コードの既定と食い違わない（よく変わるものだけ）
        from config import DEFAULT_KITTY, DEFAULT_ROSTER, DEFAULT_VIEW
        from langcheck import DEFAULTS as LANG
        doc = (ROOT / "docs/config.md").read_text()

        def default_of(key, section):
            part = doc.split(f"## {section}", 1)[1].split("\n## ", 1)[0]
            m = re.search(rf"^\| `{re.escape(key)}` \| ([^|]+) \|", part, re.M)
            return m.group(1).strip() if m else None
        for k, v in LANG.items():
            self.assertEqual(default_of(k, "lang"), f"`{json.dumps(v)}`", k)
        for k, v in DEFAULT_KITTY.items():
            self.assertEqual(default_of(k, "kitty"), f"`{json.dumps(v)}`", k)
        for k, v in DEFAULT_ROSTER.items():
            self.assertEqual(default_of(k, "roster"), f"`{json.dumps(v)}`", k)
        from config import DEFAULT_RELAY
        for k, v in DEFAULT_RELAY.items():
            self.assertEqual(default_of(k, "relay"), f"`{json.dumps(v)}`", k)
        from presence import DEFAULT_MODEL_POLICY
        for k, v in DEFAULT_MODEL_POLICY.items():
            self.assertEqual(default_of(k, "model_policy"), f"`{json.dumps(v, ensure_ascii=False)}`", k)
        from config import DEFAULT_DISK_WATCH
        for k, v in DEFAULT_DISK_WATCH.items():
            self.assertEqual(default_of(k, "disk_watch"), f"`{json.dumps(v)}`", k)
        from config import DEFAULT_PERMISSION_WATCH
        for k, v in DEFAULT_PERMISSION_WATCH.items():
            self.assertEqual(default_of(k, "permission_watch"), f"`{json.dumps(v)}`", k)
        from config import DEFAULT_STATUSLINE
        for k, v in DEFAULT_STATUSLINE.items():
            self.assertEqual(default_of(k, "statusline"), f"`{json.dumps(v)}`", k)
        from promptsuffix import DEFAULTS as PS
        for k, v in PS.items():
            self.assertEqual(default_of(k, "prompt_suffix"), f"`{json.dumps(v)}`", k)
        self.assertEqual(default_of("left", "view"), f"`{json.dumps(DEFAULT_VIEW['left'])}`")
        self.assertEqual(default_of("max_rows", "view"), f"`{json.dumps(DEFAULT_VIEW['max_rows'])}`")


class BgShells(unittest.TestCase):
    """doctor の「背景のシェル」: セッションの claude の子のシェルで、2 時間を超えて続くもの。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.w = FakeWorld(self.tmp.name)
        sd = self.w.home / ".claude/sessions"
        sd.mkdir()
        import proc
        me = os.getpid()
        (sd / f"{me}.json").write_text(json.dumps({"pid": me, "sessionId": "s-1", "name": "dev-a",
                                                   "procStart": proc.start_time(me)}))

    def tearDown(self):
        self.tmp.cleanup()

    def procs(self, table):
        class P:
            pids = staticmethod(lambda: list(table))
            ppid = staticmethod(lambda p: table[p][0])
            argv = staticmethod(lambda p: table[p][1])
            age = staticmethod(lambda p: table[p][2])
        return P

    def ctx(self, table):
        c = self.w.ctx()
        c.procs = self.procs(table)
        return c

    def test_long_shell_is_a_warning(self):
        me = os.getpid()
        table = {me: (1, ["claude"], 9e4), 50: (me, ["/bin/bash", "-c", "until ! pgrep -f x; do sleep 2; done"], 3 * 3600),
                 51: (me, ["/bin/bash", "-c", "sleep 1"], 30)}
        items = [i for i in D.run_checks(self.ctx(table)).items if i["name"].startswith("背景のシェル")]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["status"], "warn")
        self.assertEqual(items[0]["name"], f"背景のシェル: dev-a（claude pid {me}）")
        self.assertEqual(items[0]["detail"], "pid 50（3時間0分）: until ! pgrep -f x; do sleep 2; done")
        self.assertIn("kill 50", items[0]["fix"])

    def test_none_is_ok(self):
        me = os.getpid()
        item = {i["name"]: i for i in D.run_checks(self.ctx({me: (1, ["claude"], 9e4)})).items}["背景のシェル"]
        self.assertEqual(item["status"], "ok")
        self.assertIn("セッション 1 件", item["detail"])

    def test_no_sessions_is_skipped(self):
        for f in (self.w.home / ".claude/sessions").iterdir():
            f.unlink()
        item = {i["name"]: i for i in D.run_checks(self.ctx({})).items}["背景のシェル"]
        self.assertEqual(item["status"], "skip")


class AgentView(unittest.TestCase):
    """doctor の「背景セッション（agent view）」: 切ってあるかと、いま背景で動いている会話。"""

    NAME = "背景セッション（agent view）"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.w = FakeWorld(self.tmp.name)
        self.sd = self.w.home / ".claude/sessions"
        self.sd.mkdir()
        self.settings = self.w.home / ".claude/settings.json"
        data = json.loads(self.settings.read_text())
        del data["disableAgentView"]
        self.settings.write_text(json.dumps(data))

    def tearDown(self):
        self.tmp.cleanup()

    def set(self, **kv):
        data = json.loads(self.settings.read_text())
        data.update(kv)
        self.settings.write_text(json.dumps(data))

    def session(self, fname, kind, sid, name, alive=True, folder=None, **extra):
        import proc
        me = os.getpid()
        st = proc.start_time(me)
        rec = {"pid": me, "sessionId": sid, "name": name, "kind": kind,
               "procStart": st if alive else f"{st}0"}  # 違う procStart = pid が別のプロセスに使い回された
        rec.update(extra)
        ((folder or self.sd) / f"{fname}.json").write_text(json.dumps(rec))

    def rows(self, **env):
        rep = D.run_checks(self.w.ctx(**env))
        return rep, [i for i in rep.items if i["name"].startswith("背景セッション")]

    def test_default_is_recommendation_not_problem(self):
        rep, rows = self.rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["name"], rows[0]["status"]), (self.NAME, "warn"))
        self.assertIn("ユーザーの設定では有効（Claude Code の初期設定）", rows[0]["detail"])
        self.assertIn("settings.local.json", rows[0]["detail"])  # 読んでいない場所があると添える
        self.assertIn("ペインの色", rows[0]["detail"])
        self.assertIn('"disableAgentView": true', rows[0]["fix"])
        self.assertIn("CLAUDE_CODE_DISABLE_AGENT_VIEW=1", rows[0]["fix"])
        self.assertEqual(rep.problems, 0)
        out = io.StringIO()
        self.assertEqual(D.main([], ctx=self.w.ctx(), out=out), 0)
        self.assertIn(f"注意 {self.NAME}: ユーザーの設定では有効", out.getvalue())
        self.assertIn("問題 0 件、注意 1 件", out.getvalue())

    def test_disabled_in_settings(self):
        self.set(disableAgentView=True)
        _rep, rows = self.rows()
        self.assertEqual([(r["status"], r["detail"]) for r in rows], [("ok", "切ってある（settings.json の disableAgentView）")])

    def test_string_true_is_not_disabled(self):
        self.set(disableAgentView="true")
        _rep, rows = self.rows()
        self.assertEqual(rows[0]["status"], "warn")

    def test_disabled_by_env(self):
        _rep, rows = self.rows(CLAUDE_CODE_DISABLE_AGENT_VIEW="1")
        self.assertEqual([(r["status"], r["detail"]) for r in rows],
                         [("ok", "切ってある（環境変数 CLAUDE_CODE_DISABLE_AGENT_VIEW）")])
        self.assertEqual(self.rows(CLAUDE_CODE_DISABLE_AGENT_VIEW="TRUE")[1][0]["status"], "ok")
        for v in ("0", "yes", "on", ""):
            self.assertEqual(self.rows(CLAUDE_CODE_DISABLE_AGENT_VIEW=v)[1][0]["status"], "warn", v)

    def test_disabled_by_settings_env(self):
        self.set(env={"CLAUDE_CODE_DISABLE_AGENT_VIEW": "1"})
        _rep, rows = self.rows()
        self.assertEqual([(r["status"], r["detail"]) for r in rows],
                         [("ok", "切ってある（settings.json の env の CLAUDE_CODE_DISABLE_AGENT_VIEW）")])
        self.set(env={"CLAUDE_CODE_DISABLE_AGENT_VIEW": "0"})
        self.assertEqual(self.rows()[1][0]["status"], "warn")
        self.set(env="not a dict")
        self.assertEqual(self.rows()[1][0]["status"], "warn")

    def test_settings_in_claude_config_dir(self):
        cfg = self.w.root / "cfg"
        cfg.mkdir()
        (cfg / "settings.json").write_text(json.dumps({"disableAgentView": True}))
        _rep, rows = self.rows(CLAUDE_CONFIG_DIR=str(cfg))
        self.assertEqual(rows[0]["status"], "ok")

    def test_left_arrow_only(self):
        self.set(leftArrowOpensAgents=False)
        rep, rows = self.rows()
        self.assertEqual(rows[0]["status"], "warn")
        self.assertIn("← は切ってある（leftArrowOpensAgents: false）が、/bg は残る", rows[0]["detail"])
        self.assertIn('"disableAgentView": true', rows[0]["fix"])
        self.assertEqual(rep.problems, 0)

    def bg_rows(self):
        rep, rows = self.rows()
        return rep, {r["name"]: r for r in rows if r["name"] != self.NAME}

    def test_parked_pair_by_job_id(self):
        self.set(disableAgentView=True)
        self.session("100", "interactive", "aaaaaaaa-1111", "dev-a", parkedJobId="job1")
        self.session("200", "bg", "bbbbbbbb-2222", "dev-a", jobId="job1")
        self.session("300", "interactive", "cccccccc-3333", "dev-b")
        rep, rows = self.bg_rows()
        self.assertEqual(list(rows), ["背景セッション: dev-a"])
        bg = rows["背景セッション: dev-a"]
        self.assertEqual(bg["status"], "warn")
        self.assertIn(f"sessionId bbbbbbbb（pid {os.getpid()}）が背景で動いている", bg["detail"])
        self.assertIn("覚えているのは、ペインの前面の ID aaaaaaaa", bg["detail"])
        self.assertIn("背景で進んでいる会話の ID と違う", bg["detail"])
        self.assertIn("claude stop job1", bg["fix"])
        self.assertIn("claude --resume bbbbbbbb-2222", bg["fix"])  # そのまま打てる完全な ID
        self.assertIn("一覧の画面で残る前面も終わらせる", bg["fix"])
        self.assertIn("claude-roster restart <そのペインの役割> --allow-bg", bg["fix"])
        self.assertLess(bg["fix"].index("claude-roster restart"), bg["fix"].index("claude stop"))  # roster の案内が先
        self.assertNotIn("restart dev-a", bg["fix"])  # name を役割として入れない
        self.assertEqual(rep.problems, 0)

    def test_same_name_without_job_pair_is_not_linked(self):
        # name が同じでも jobId／parkedJobId の組が無ければ、ID が違うとは言わない
        self.session("100", "interactive", "aaaaaaaa-1111", "dev-a")
        self.session("200", "bg", "bbbbbbbb-2222", "dev-a", jobId="job1")
        _rep, rows = self.bg_rows()
        bg = rows["背景セッション: dev-a"]
        self.assertNotIn("違う", bg["detail"])
        self.assertEqual(bg["fix"], "claude stop job1 で止めてから、開きたいペインで claude --resume bbbbbbbb-2222")
        for word in ("前面", "claude-roster", "そのペイン"):
            self.assertNotIn(word, bg["fix"])

    def test_same_name_unrelated_parked_job(self):
        # 同じ name の前面が、別の jobId を parkedJobId に持つ（つなぎ替えたあと）: 組にしない
        self.session("100", "interactive", "aaaaaaaa-1111", "dev-a", parkedJobId="job-old")
        self.session("200", "bg", "bbbbbbbb-2222", "dev-a", jobId="job1")
        _rep, rows = self.bg_rows()
        self.assertNotIn("違う", rows["背景セッション: dev-a"]["detail"])

    def test_pair_with_different_names(self):
        # 組は jobId で引くので、name が違っても結び付く
        self.session("100", "interactive", "aaaaaaaa-1111", "dev-a-2", parkedJobId="job1")
        self.session("200", "bg", "bbbbbbbb-2222", "dev-a", jobId="job1")
        _rep, rows = self.bg_rows()
        self.assertIn("背景で進んでいる会話の ID と違う", rows["背景セッション: dev-a"]["detail"])

    def test_parked_front_without_bg(self):
        self.session("100", "interactive", "aaaaaaaa-1111", "dev-a", parkedJobId="job1")
        _rep, rows = self.bg_rows()
        self.assertEqual(rows, {})

    def test_same_name_in_other_config_dir(self):
        # 別の置き場の同じ name の前面とも、組が無ければ結び付けない
        cfg = self.w.root / "cfg"
        (cfg / "sessions").mkdir(parents=True)
        self.session("100", "interactive", "aaaaaaaa-1111", "dev-a", folder=cfg / "sessions")
        self.session("200", "bg", "bbbbbbbb-2222", "dev-a", jobId="job1")
        _rep, rows = self.rows(CLAUDE_CONFIG_DIR=str(cfg))
        bg = [r for r in rows if r["name"] == "背景セッション: dev-a"]
        self.assertEqual(len(bg), 1)
        self.assertNotIn("違う", bg[0]["detail"])

    def test_bg_without_job_id(self):
        self.session("200", "bg", "bbbbbbbb-2222", "dev-a")
        _rep, rows = self.bg_rows()
        self.assertIn("claude stop <claude agents で出る ID>", rows["背景セッション: dev-a"]["fix"])

    def test_job_id_not_matching_job_re(self):
        # claude-roster の JOB_RE に合わない jobId はコマンドの文に入れない
        for i, job in enumerate(("-job", "job; rm -rf x", "a" * 129, "job\n", 12345)):
            self.session(str(200 + i), "bg", f"bbbbbbbb-{i}", f"dev-{i}", jobId=job)
        _rep, rows = self.bg_rows()
        self.assertEqual(len(rows), 5)
        for r in rows.values():
            self.assertIn("claude stop <claude agents で出る ID>", r["fix"], r)

    def test_live_bg_with_same_id_as_front(self):
        # 前面と同じ sessionId でも、背景の記録を落とさない（ID の食い違いの行は足さない）
        self.session("100", "interactive", "aaaaaaaa-1111", "dev-a", parkedJobId="job1")
        self.session("200", "bg", "aaaaaaaa-1111", "dev-a", jobId="job1")
        _rep, rows = self.bg_rows()
        self.assertEqual(list(rows), ["背景セッション: dev-a"])
        self.assertNotIn("違う", rows["背景セッション: dev-a"]["detail"])

    def test_bg_without_name(self):
        self.session("200", "bg", "bbbbbbbb-2222", None)
        self.session("201", "bg", "dddddddd-4444", "")
        _rep, rows = self.rows()
        self.assertEqual(sorted(r["name"] for r in rows), sorted([self.NAME, "背景セッション: bbbbbbbb", "背景セッション: dddddddd"]))

    def test_same_folder_given_twice_is_counted_once(self):
        self.session("200", "bg", "bbbbbbbb-2222", "dev-a", jobId="job1")
        alias = self.w.root / "alias"
        alias.symlink_to(self.w.home / ".claude")
        _rep, rows = self.rows(CLAUDE_CONFIG_DIR=str(alias))
        self.assertEqual([r["name"] for r in rows].count("背景セッション: dev-a"), 1)

    def test_dead_bg_is_not_counted(self):
        self.session("200", "bg", "bbbbbbbb-2222", "dev-a", alive=False)
        _rep, rows = self.rows()
        self.assertEqual([r["name"] for r in rows], [self.NAME])

    def test_broken_and_empty_session_files(self):
        (self.sd / "1.json").write_text("{not json")
        (self.sd / "2.json").write_text("")
        (self.sd / "3.json").write_text("[]")
        (self.sd / "4.json").write_bytes(b"\xff\xfe")
        self.session("200", "bg", "bbbbbbbb-2222", "dev-a")
        rep, rows = self.rows()
        self.assertEqual([r["name"] for r in rows], [self.NAME, "背景セッション: dev-a"])
        self.assertFalse([i for i in rep.items if i["name"] == "agent_view"])  # 落ちていない

    def test_no_sessions_folder(self):
        self.sd.rmdir()
        rep, rows = self.rows()
        self.assertEqual([r["name"] for r in rows], [self.NAME])
        self.assertFalse([i for i in rep.items if i["name"] == "agent_view"])

    def test_broken_settings_json(self):
        self.settings.write_text("{oops")
        rep, rows = self.rows()
        self.assertEqual(rows[0]["status"], "skip")
        _rep, rows = self.rows(CLAUDE_CODE_DISABLE_AGENT_VIEW="true")
        self.assertEqual(rows[0]["status"], "ok")

    def test_read_only(self):
        before = self.settings.read_text()
        self.session("200", "bg", "bbbbbbbb-2222", "dev-a")
        files = sorted(p.name for p in self.sd.iterdir())
        self.rows()
        self.assertEqual(self.settings.read_text(), before)
        self.assertEqual(sorted(p.name for p in self.sd.iterdir()), files)

if __name__ == "__main__":
    unittest.main(verbosity=1)
