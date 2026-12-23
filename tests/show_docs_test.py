#!/usr/bin/env python3
"""claude-show の文書の一覧（lib/showdocs.py・bin/claude-show の --docs・--record-only・--summary）の単体テスト。

偽の HOME・XDG_DATA_HOME と偽の kitten の ls だけを使う。kitty・Chrome・claude-browser は動かさない
（claude-browser の呼び出しは run を差し替えて記録するだけ）。タブは 2 つのプロジェクト（view.left=main のタブと
view.leads=["lead-b"] のタブ）と、統括のいない standby、claude-view の作業用のタブ。
"""
import isolate  # noqa: F401  本物の KWin・kitty に届かないように、ほかより先に
import contextlib
import datetime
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
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
import browser as B  # noqa: E402
import sandboxfs as S  # noqa: E402
import showdocs as SD  # noqa: E402
from view import WORK_TAB  # noqa: E402

SHOW_BIN = ROOT / "bin" / "claude-show"
VIEW = {"left": "main", "leads": ["lead-b"], "guard": []}


def win(id, role):
    return {"id": id, "user_vars": {"role": role}, "is_focused": False}


LS = [{"id": 1, "is_focused": True, "tabs": [
    {"id": 1, "title": "main", "is_active": True, "windows": [win(1, "main"), win(2, "dev-a")]},
    {"id": 2, "title": "proj-b", "is_active": False, "windows": [win(5, "lead-b"), win(6, "dev-c")]},
    {"id": 3, "title": "standby", "is_active": False, "windows": [win(4, "dev-d")]},
    {"id": 4, "title": WORK_TAB, "is_active": False, "windows": [win(7, "dev-e")]},
]}]

T0 = datetime.datetime(2026, 1, 2, 3, 4, 5, tzinfo=datetime.timezone(datetime.timedelta(hours=9)))


def no_find(*a, **kw):
    raise AssertionError("Chrome を探してはいけない")


class Tmp(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(os.path.realpath(self.tmp.name))
        self.home = self.d / "home"
        self.home.mkdir()
        self.data = self.d / "data"

    def tearDown(self):
        self.tmp.cleanup()

    def page(self, name="r.html", body="<title>T</title><p>x", where=None, res=None):
        where = where or (self.d / "src")
        where.mkdir(parents=True, exist_ok=True)
        for rel, content in (res or {}).items():
            (where / rel).parent.mkdir(parents=True, exist_ok=True)
            (where / rel).write_bytes(content)
        p = where / name
        p.write_text(body)
        return p


# ---------- 段 1: 置き場・プロジェクト・写し ----------
class Root(Tmp):
    def env(self, **kw):
        return dict({"HOME": str(self.home), "XDG_DATA_HOME": str(self.data),
                     "CLAUDE_KITTY_CONFIG": str(self.d / "none.json")}, **kw)

    def test_docs_root_flatpak_under_app_dir(self):
        find = lambda conf, env, home: {"sandbox": {"type": "flatpak", "id": "com.google.Chrome"}}  # noqa: E731
        self.assertEqual(SD.resolve_root(self.env(), find=find),
                         self.home / ".var/app/com.google.Chrome/claude-docs")
        find = lambda conf, env, home: {"sandbox": {"type": "snap", "id": "chromium"}}  # noqa: E731
        self.assertEqual(SD.resolve_root(self.env(), find=find), self.home / "snap/chromium/common/claude-docs")
        # 一時の写し（claude-show/、24 時間で消す）とは別のフォルダ
        self.assertNotEqual(B.DOCS_DIR, S.COPY_DIR)

    def test_docs_root_native_xdg_data(self):
        find = lambda conf, env, home: {"sandbox": None}  # noqa: E731
        self.assertEqual(SD.resolve_root(self.env(), find=find), self.data / "claude-kitty/docs")
        env = self.env(); env.pop("XDG_DATA_HOME")
        self.assertEqual(SD.resolve_root(env, find=find, os_name="Linux"), self.home / ".local/share/claude-kitty/docs")
        self.assertEqual(SD.resolve_root(env, find=find, os_name="Darwin"),
                         self.home / "Library/Application Support/claude-kitty/docs")
        # browser.enabled: false は「それ以外」（Chrome を探さない）
        conf = self.d / "c.json"; conf.write_text(json.dumps({"browser": {"enabled": False}}))
        self.assertEqual(SD.resolve_root(self.env(CLAUDE_KITTY_CONFIG=str(conf)), find=no_find),
                         self.data / "claude-kitty/docs")
        # HOME も XDG_DATA_HOME も無い env では決めない（書かない）
        with self.assertRaises(SD.Skip):
            SD.resolve_root({}, find=no_find)
        # 設定の誤りは書かない（別の置き場に黙って書かない）
        conf.write_text("{")
        with self.assertRaises(SD.Skip):
            SD.resolve_root(self.env(CLAUDE_KITTY_CONFIG=str(conf)), find=no_find)

    def test_docs_dir_env_overrides_root(self):
        to = self.d / "docs-x"
        # あれば Chrome の種類によらずそこ。Chrome は探さない（本物の which・flatpak を呼ばない）
        self.assertEqual(SD.resolve_root(self.env(CLAUDE_SHOW_DOCS_DIR=str(to)), find=no_find), to)
        self.assertEqual(SD.resolve_root({"CLAUDE_SHOW_DOCS_DIR": str(to)}, find=no_find), to)


class Project(unittest.TestCase):
    def test_project_is_left_in_left_tab(self):
        self.assertEqual(SD.resolve_project(LS, 2, VIEW), {"project": "main", "project_from": "tab", "role": "dev-a"})
        self.assertEqual(SD.resolve_project(LS, 1, VIEW)["project"], "main")

    def test_project_is_lead_in_leads_tab(self):
        self.assertEqual(SD.resolve_project(LS, 6, VIEW),
                         {"project": "lead-b", "project_from": "tab", "role": "dev-c"})

    def test_no_lead_falls_back_to_view_left(self):
        got = SD.resolve_project(LS, 4, VIEW)
        self.assertEqual((got["project"], got["role"]), ("main", "dev-d"))
        self.assertEqual(got["project_from"], SD.LEFT_FALLBACK)

    def test_work_tab_skips_record(self):
        with self.assertRaises(SD.Skip) as c:
            SD.resolve_project(LS, 7, VIEW)
        self.assertIn(WORK_TAB, str(c.exception))
        # claude-state の印（●）が付いていても作業用のタブ
        from state import MARK
        ls = json.loads(json.dumps(LS)); ls[0]["tabs"][3]["title"] = MARK + WORK_TAB
        with self.assertRaises(SD.Skip):
            SD.resolve_project(ls, 7, VIEW)

    def test_own_pane_missing_and_outside_kitty(self):
        with self.assertRaises(SD.Skip):
            SD.resolve_project(LS, 99, VIEW)
        with self.assertRaises(SD.Skip):
            SD.project_of_env({}, ls_fn=lambda: LS)
        with self.assertRaises(SD.Skip):  # ls に失敗
            SD.project_of_env({"KITTY_WINDOW_ID": "2", "KITTY_LISTEN_ON": "unix:/x",
                               "CLAUDE_KITTY_CONFIG": "/nonexistent/c.json"}, ls_fn=lambda: None)


class Snapshot(Tmp):
    def test_title_of(self):
        self.assertEqual(SD.title_of("<title> A &amp;\n B </title><h1>H</h1>", "f.html"), "A & B")
        self.assertEqual(SD.title_of("<h1>見出し</h1><h1>2</h1>", "f.html"), "見出し")
        self.assertEqual(SD.title_of("<p>x", "f.html"), "f.html")
        self.assertEqual(len(SD.title_of("<title>" + "あ" * 300, "f")), SD.TITLE_MAX)

    def test_clean_summary(self):
        self.assertEqual(SD.clean_summary("a\nb\r\n c"), "a b c")
        self.assertEqual(len(SD.clean_summary("x" * 500)), SD.SUMMARY_MAX)
        self.assertIsNone(SD.clean_summary("  \n"))
        self.assertIsNone(SD.clean_summary(None))

    def test_snapshot_copies_resources_and_reuses_same_content(self):
        src = self.page(body='<img src="img/a.png"><link rel=stylesheet href="s.css">',
                        res={"img/a.png": b"PNG", "s.css": b"body{background:url(b.png)}", "b.png": b"B"})
        proj = self.d / "docs" / "main"
        a = SD.snapshot(src, proj, T0)
        self.assertTrue(a["new"])
        self.assertRegex(a["snapshot"], r"^20260102-030405-[0-9a-f]{12}$")
        self.assertEqual(a["file"], a["snapshot"] + "/r.html")
        self.assertEqual(a["resources"], 3)
        self.assertEqual((proj / a["snapshot"] / "img/a.png").read_bytes(), b"PNG")
        self.assertEqual((proj / a["snapshot"] / "b.png").read_bytes(), b"B")
        self.assertEqual(oct((proj / a["snapshot"]).stat().st_mode & 0o777), oct(0o700))
        self.assertEqual(oct((proj / a["file"]).stat().st_mode & 0o777), oct(0o600))
        b = SD.snapshot(src, proj, T0 + datetime.timedelta(minutes=5))
        self.assertEqual((b["snapshot"], b["new"]), (a["snapshot"], False))
        # 資源だけが変わっても別の写し（中身のハッシュに資源も入る）
        (src.parent / "img/a.png").write_bytes(b"PNG2")
        c = SD.snapshot(src, proj, T0 + datetime.timedelta(minutes=6))
        self.assertTrue(c["new"])
        self.assertNotEqual(c["sha"], a["sha"])
        self.assertEqual([p.name for p in proj.iterdir() if p.name.startswith(".tmp")], [])  # 一時のフォルダは残さない

    def test_records_append_and_read(self):
        proj = self.d / "p"; proj.mkdir()
        SD.append_record(proj, {"v": 1, "snapshot": "a"})
        with (proj / SD.RECORDS).open("a") as f:
            f.write("壊れた行\n")
        SD.append_record(proj, {"v": 1, "snapshot": "b", "title": "日本語"})
        self.assertEqual([r["snapshot"] for r in SD.read_records(proj)], ["a", "b"])
        self.assertEqual(oct((proj / SD.RECORDS).stat().st_mode & 0o777), oct(0o600))
        self.assertEqual(SD.read_records(self.d / "none"), [])


class Sandbox(Tmp):
    def test_staged_cleanup_leaves_docs(self):
        app = self.home / ".var/app/com.google.Chrome"
        docs = app / B.DOCS_DIR / "main"
        docs.mkdir(parents=True)
        (docs / SD.RECORDS).write_text("{}\n")
        old = time.time() - 10 * 24 * 3600
        os.utime(app / B.DOCS_DIR, (old, old))
        os.utime(docs, (old, old))
        src = self.page()
        S.copy_for(str(src), app / S.COPY_DIR, now=time.time() + 30 * 24 * 3600)  # 一時の写しの掃除を走らせる
        self.assertTrue((docs / SD.RECORDS).is_file())
        # copy_for は今までどおり（copy_tree を切り出しただけ）
        dest, n, notes = S.copy_for(str(src), app / S.COPY_DIR)
        self.assertEqual((dest.name, n, notes), ("r.html", 0, []))

    def test_prepare_url_does_not_copy_docs_root(self):
        # Flatpak はアプリの場所 ~/.var/app/<ID>、Snap は ~/snap/<名前> が見えるので、一覧は写さずに開く
        run =lambda argv, **kw: SimpleNamespace(returncode=0, stdout="[Context]\nfilesystems=xdg-download;\n", stderr="")  # noqa: E731
        for sandbox, root in (({"type": "flatpak", "id": "com.google.Chrome"},
                               SD.browser_docs_root({"type": "flatpak", "id": "com.google.Chrome"}, {}, self.home)),
                              ({"type": "snap", "id": "chromium"},
                               SD.browser_docs_root({"type": "snap", "id": "chromium"}, {}, self.home))):
            index = root / "main" / SD.INDEX
            index.parent.mkdir(parents=True)
            index.write_text("<p>x")
            url, info = S.prepare_url(index.as_uri(), sandbox, self.home, {}, run=run)
            self.assertEqual((url, info), (index.as_uri(), None), sandbox)
        self.assertFalse((self.home / ".var/app/com.google.Chrome" / S.COPY_DIR).exists())
        self.assertFalse((self.home / "snap/chromium/common" / S.COPY_DIR).exists())



# ---------- 段 2: 一覧と CLI ----------
def fake_kitten(d, ls):
    """引数を 1 行 1 JSON で記録し、ls に ls を返す偽の kitten。"""
    calls = d / "kitten_calls"
    (d / "ls.json").write_text(json.dumps(ls))
    k = d / "kitten"
    k.write_text(f"""#!{sys.executable}
import json, sys
a = sys.argv[1:]
open({str(calls)!r}, 'a').write(json.dumps(a) + '\\n')
if 'ls' in a:
    sys.stdout.write(open({str(d / "ls.json")!r}).read())
""")
    k.chmod(0o755)
    return k, calls


def load_show():
    loader = importlib.machinery.SourceFileLoader("claude_show_docs_t", str(SHOW_BIN))
    spec = importlib.util.spec_from_loader("claude_show_docs_t", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class Cli(Tmp):
    """bin/claude-show の main。claude-browser・pgrep・xdg-open は run の偽物で記録するだけ。"""

    def setUp(self):
        super().setUp()
        self.show = load_show()
        self.kitten, self.calls = fake_kitten(self.d, LS)
        self.conf = self.d / "c.json"
        self.write_conf()
        self.rundir = self.d / "run"; self.rundir.mkdir()
        self.env = {"HOME": str(self.home), "XDG_DATA_HOME": str(self.data), "XDG_RUNTIME_DIR": str(self.rundir),
                    "CLAUDE_KITTY_KITTEN": str(self.kitten), "CLAUDE_KITTY_CONFIG": str(self.conf),
                    "KITTY_WINDOW_ID": "2", "KITTY_LISTEN_ON": "unix:/fake/kitty-1", "PATH": ""}
        self.runs = []
        self.game = False
        self.front = None
        orig = self.show.show

        def show(t, env, ratio, force=False):
            return orig(t, env, ratio, run=self.run_, active_pid=lambda: self.front, force=force)
        self.show.show = show

    def write_conf(self, view=None, playtest=False, guard=()):
        view = dict(VIEW if view is None else view, guard=list(guard))
        data = {"view": view, "browser": {"command": ["chrome-x"]}}  # Chrome を探さない（ネイティブ扱い）
        if playtest:
            view["playtest_guard"] = "game-running"
            data["guard_hook"] = {"guards": {"game-running": {
                "process": "^\\./game",
                "commands": [{"program": "^gamectl$", "value_options": ["--owner"], "block": ["launch"],
                              "allow_owner": {"file": "$XDG_RUNTIME_DIR/game/launched.json", "option": "--owner"}}]}}}
        self.conf.write_text(json.dumps(data))

    def run_(self, argv, **kw):
        self.runs.append(list(argv))
        if argv[0] == "pgrep":
            return SimpleNamespace(returncode=0 if self.game else 1, stdout="77\n" if self.game else "", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def main(self, *argv, env=None, wid=None):
        env = dict(self.env if env is None else env)
        if wid is not None:
            env["KITTY_WINDOW_ID"] = str(wid)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = self.show.main(list(argv), env=env)
        lines = out.getvalue().strip().splitlines()
        return code, (json.loads(lines[-1]) if lines else None)

    def root(self):
        return self.data / "claude-kitty/docs"

    def records(self, project="main"):
        return SD.read_records(self.root() / project)

    def index(self, project="main"):
        return (self.root() / project / SD.INDEX).read_text()

    def browser_runs(self):
        return [a for a in self.runs if a[0].endswith("claude-browser")]

    def kitten_calls(self):
        return [json.loads(x) for x in self.calls.read_text().splitlines()] if self.calls.exists() else []

    def links(self, project="main"):
        import re
        return re.findall(r'<a href="([^"]+)" data-snap="([^"]+)"', self.index(project))

    # ---- 載る・元を消しても開ける ----
    def test_show_html_records_copy_and_resources(self):
        src = self.page(body='<title>報告</title><img src="img/a.png">', res={"img/a.png": b"PNG"})
        code, out = self.main(str(src), "--summary", "説明")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.browser_runs()[0][2], src.as_uri())  # 見せ方は今までどおり元のファイル
        rec = out["record"]
        self.assertEqual((rec["project"], rec["new"]), ("main", True))
        self.assertEqual(rec["list"], str(self.root() / "main" / SD.INDEX))
        r = self.records()[0]
        self.assertEqual(set(r), {"v", "at", "project", "project_from", "role", "snapshot", "file", "sha", "title",
                                  "summary", "source", "shown", "resources", "notes", "bytes"})
        self.assertEqual((r["v"], r["project"], r["project_from"], r["role"], r["title"], r["summary"], r["shown"],
                          r["resources"], r["notes"], r["source"]),
                         (1, "main", "tab", "dev-a", "報告", "説明", "shown", 1, [], str(src)))
        self.assertEqual(datetime.datetime.fromisoformat(r["at"]).utcoffset() is not None, True)
        self.assertEqual(r["snapshot"], rec["snapshot"])
        self.assertEqual((self.root() / "main" / r["snapshot"] / "img/a.png").read_bytes(), b"PNG")
        self.assertGreater(r["bytes"], 0)

    def test_source_deleted_list_link_still_resolves(self):
        import shutil
        src = self.page(body='<title>消える</title><img src="a.png">', res={"a.png": b"PNG"})
        self.assertEqual(self.main(str(src))[0], 0)
        shutil.rmtree(src.parent)
        self.runs.clear()
        code, out = self.main("--docs")
        self.assertEqual(code, 0, out)
        index = self.root() / "main" / SD.INDEX
        self.assertEqual(self.browser_runs()[0][2], index.as_uri())
        (href, snap), = self.links()
        from urllib.parse import unquote
        doc = index.parent / unquote(href)
        self.assertTrue(doc.is_file())
        self.assertIn("消える", doc.read_text())
        self.assertEqual((doc.parent / "a.png").read_bytes(), b"PNG")

    def test_same_content_reuses_snapshot(self):
        src = self.page()
        self.main(str(src))
        self.main(str(src))
        snaps = [p for p in (self.root() / "main").iterdir() if SD.SNAP_RE.match(p.name)]
        self.assertEqual(len(snaps), 1)
        self.assertEqual(len(self.records()), 2)
        self.assertEqual(len(self.links()), 1)  # 一覧では 1 行
        self.assertIn("2 回", self.index())

    def test_changed_content_new_row(self):
        src = self.page(body="<title>v1</title>")
        self.main(str(src))
        src.write_text("<title>v2</title>")
        self.main(str(src))
        links = self.links()
        self.assertEqual(len(links), 2)
        for href, _snap in links:  # 前の版も開ける
            self.assertTrue((self.root() / "main" / href).is_file())
        self.assertLess(self.index().index("v2"), self.index().index("v1"))

    def test_relative_outside_refs_noted(self):
        (self.d / "up.png").write_bytes(b"x")
        src = self.page(body='<img src="../up.png"><img src="/abs/b.png"><img src="in.png">', res={"in.png": b"I"})
        code, out = self.main(str(src))
        self.assertEqual(code, 0)
        r = self.records()[0]
        self.assertEqual(r["resources"], 1)
        self.assertTrue(any("../up.png" in n and "/abs/b.png" in n for n in r["notes"]), r["notes"])
        self.assertTrue(any("../up.png" in w for w in out["warnings"]), out)
        self.assertIn("資源の欠け", self.index())

    def test_resource_limit_html_only(self):
        src = self.page(body='<img src="big.png">', res={"big.png": b"x" * 100})
        with mock.patch.object(SD, "COPY_LIMIT", 10):
            self.main(str(src))
        r = self.records()[0]
        self.assertEqual(r["resources"], 0)
        self.assertFalse((self.root() / "main" / r["snapshot"] / "big.png").exists())
        self.assertTrue(any("上限" in n for n in r["notes"]))

    # ---- 別のタブが混ざらない ----
    def test_two_tabs_lists_do_not_mix(self):
        a = self.page("a.html", "<title>文書A</title>")
        b = self.page("b.html", "<title>文書B</title>")
        self.assertEqual(self.main(str(a), wid=2)[1]["record"]["project"], "main")
        self.assertEqual(self.main(str(b), wid=6)[1]["record"]["project"], "lead-b")
        code, out = self.main("--docs", wid=6)
        self.assertEqual((code, out["project"], out["count"]), (0, "lead-b", 1))
        self.assertIn("文書B", self.index("lead-b"))
        self.assertNotIn("文書A", self.index("lead-b"))
        code, out = self.main("--docs", wid=4)  # standby（統括がいない）は view.left
        self.assertEqual(out["project"], "main")
        self.assertIn("文書A", self.index("main"))
        self.assertNotIn("文書B", self.index("main"))

    def test_work_tab_skips_record_cli(self):
        code, out = self.main(str(self.page()), wid=7)
        self.assertEqual(code, 0)
        self.assertIn(WORK_TAB, out["record_skipped"])
        self.assertFalse(self.root().exists())
        self.assertEqual(self.main("--docs", wid=7)[0], 1)

    # ---- 柵 ----
    def test_docs_refused_during_playtest(self):
        self.write_conf(playtest=True)
        self.game = True
        code, out = self.main("--docs")
        self.assertEqual(code, 2, out)
        self.assertEqual(out["skipped"], "ゲームをテストプレイ中")
        self.assertEqual(self.browser_runs(), [])

    def test_docs_force_passes_playtest_with_no_above(self):
        self.write_conf(playtest=True)
        self.game = True
        code, out = self.main("--docs", "--force")
        self.assertEqual(code, 0, out)
        self.assertIn("forced", out)
        self.assertIn("--no-above", self.browser_runs()[0])

    def test_docs_guarded_front_exit2_even_forced(self):
        self.write_conf(guard=["^\\./fullscreen"])
        self.game = True   # pgrep が 77 を返す
        self.front = 77    # その窓が前面
        for args in (("--docs",), ("--docs", "--force")):
            code, out = self.main(*args)
            self.assertEqual(code, 2, out)
        self.assertEqual(self.browser_runs(), [])

    def test_docs_uses_show_args(self):
        code, out = self.main("--docs")
        index = self.root() / "main" / SD.INDEX
        self.assertEqual(self.browser_runs()[-1][1:], ["open", index.as_uri(), "--area", "others", "--mode", "show",
                                                       "--focus", "none", "--ratio", "1.0"])
        self.main("--docs", "--ratio", "0.6")
        self.assertEqual(self.browser_runs()[-1][-2:], ["--ratio", "0.6"])
        self.assertEqual([c for c in self.kitten_calls() if "ls" not in c], [])
        self.assertEqual(self.records(), [])  # 一覧そのものは記録しない

    def test_docs_empty_page(self):
        code, out = self.main("--docs")
        self.assertEqual((code, out["count"], out["project"]), (0, 0, "main"))
        self.assertIn("まだ", self.index())

    def test_record_only_opens_nothing(self):
        self.write_conf(playtest=True)
        self.game = True   # テストプレイ中でも、画面に何も出さないので載せる
        code, out = self.main("--record-only", str(self.page()), "--summary", "s")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.runs, [])  # claude-browser・pgrep・xdg-open を呼ばない
        self.assertEqual([c[-1] for c in self.kitten_calls()], ["ls"])
        r = self.records()[0]
        self.assertEqual((r["shown"], r["summary"]), ("record-only", "s"))
        self.assertIn("載せるだけ", self.index())

    def test_skipped_show_still_recorded(self):
        self.write_conf(playtest=True)
        self.game = True
        code, out = self.main(str(self.page()))
        self.assertEqual(code, 2)  # 終了コードは見せた結果のまま
        self.assertEqual(out["record"]["project"], "main")
        self.assertEqual(self.records()[0]["shown"], "refused")

    def test_skipped_show_row_marked_not_shown(self):
        self.write_conf(playtest=True)
        self.game = True
        self.main(str(self.page()))
        self.assertIn("見せていない", self.index())

    def test_later_shown_clears_mark(self):
        self.write_conf(playtest=True)
        self.game = True
        src = self.page()
        self.main(str(src))
        self.game = False
        self.write_conf()
        self.assertEqual(self.main(str(src))[0], 0)
        self.assertEqual([r["shown"] for r in self.records()], ["refused", "shown"])
        self.assertNotIn("見せていない", self.index())
        self.main(str(src))  # 見せたあとに断られても、1 回でも見せていれば印なし
        self.write_conf(playtest=True); self.game = True
        self.main(str(src))
        self.assertNotIn("見せていない", self.index())

    # ---- 引数 ----
    def test_record_only_rejects_url_image(self):
        img = self.d / "a.png"; img.write_bytes(b"\x89PNG")
        txt = self.d / "a.txt"; txt.write_text("x")
        for target in ("https://example.com/", str(img), str(txt), str(self.d / "none.html")):
            code, out = self.main("--record-only", target)
            self.assertEqual(code, 1, target)
            self.assertIn("error", out)
        self.assertEqual(self.runs, [])
        self.assertFalse(self.root().exists())

    def test_docs_with_target_is_error_exit1(self):
        for argv in (("--docs", str(self.page())), ("--docs", "--record-only"), ("--docs", "--summary", "x"),
                     (), ("--record-only",), ("--no-such-option",)):
            code, out = self.main(*argv)
            self.assertEqual(code, 1, argv)  # argparse の 2（「断った」と同じ）にしない
            self.assertIn("error", out)
        self.assertEqual(self.runs, [])

    def test_summary_single_line_and_escaped(self):
        self.main(str(self.page(body="<title>a</title>")), "--summary", "<b>一\n行</b>")
        self.assertEqual(self.records()[0]["summary"], "<b>一 行</b>")
        self.assertIn("&lt;b&gt;一 行&lt;/b&gt;", self.index())
        self.assertNotIn("<b>一", self.index())

    def test_summary_on_image_warns(self):
        img = self.d / "a.png"; img.write_bytes(b"\x89PNG")
        code, out = self.main(str(img), "--summary", "x")
        self.assertEqual(code, 0, out)
        self.assertEqual(out["shown"], "overlay")  # 見せ方はそのまま
        self.assertTrue(any("--summary" in w for w in out["warnings"]))
        self.assertNotIn("record", out)

    # ---- 失敗しても見せる ----
    def test_record_failure_keeps_show_exit_code(self):
        bad = self.d / "a-file"; bad.write_text("x")  # 置き場がファイル: フォルダを作れない
        env = dict(self.env, CLAUDE_SHOW_DOCS_DIR=str(bad))
        code, out = self.main(str(self.page()), env=env)
        self.assertEqual(code, 0)
        self.assertIn("record_error", out)
        self.assertEqual(out["shown"], "browser")
        self.write_conf(playtest=True)
        self.game = True
        code, out = self.main(str(self.page()), env=env)
        self.assertEqual(code, 2)
        self.assertIn("record_error", out)
        self.assertEqual(self.main("--record-only", str(self.page()), env=env)[0], 1)

    def test_outside_kitty_skips_record(self):
        env = {k: v for k, v in self.env.items() if not k.startswith("KITTY_")}
        code, out = self.main(str(self.page()), env=env)
        self.assertEqual(code, 0)
        self.assertEqual(self.runs[-1][0], "xdg-open")
        self.assertIn("kitty の外", out["record_skipped"])
        self.assertFalse(self.root().exists())
        self.assertEqual(self.main("--record-only", str(self.page()), env=env)[0], 1)
        self.assertEqual(self.main("--docs", env=env)[0], 1)

    def test_no_home_writes_nothing_and_no_ls(self):
        env = {k: v for k, v in self.env.items() if k not in ("HOME", "XDG_DATA_HOME")}
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CLAUDE_SHOW_DOCS_DIR", None)
            code, out = self.main(str(self.page()), env=env)
            self.assertEqual(code, 0)
            self.assertIn("record_skipped", out)
            self.assertEqual(self.main("--docs", env=env)[0], 1)
            self.assertEqual(self.main("--record-only", str(self.page()), env=env)[0], 1)
        self.assertEqual([c for c in self.kitten_calls() if "ls" in c], [])
        self.assertEqual(list(self.d.glob("**/records.jsonl")), [])

    # ---- 今の試験の手当て ----
    def test_existing_main_tests_write_nothing_under_real_home(self):
        # 既存の試験は os.environ（本物の HOME・XDG_DATA_HOME）のまま main を通る。tests/run.py の頭の差し替えが効き、
        # 本物の置き場に何も増えないこと
        real = Path.home()
        cands = [Path(os.environ.get("XDG_DATA_HOME") or real / ".local/share") / "claude-kitty/docs"]
        cands += list((real / ".var/app").glob("*/" + B.DOCS_DIR)) + list((real / "snap").glob("*/common/" + B.DOCS_DIR))
        before = {str(p): sorted(x.name for x in p.rglob("*")) if p.is_dir() else None for p in cands}
        override = os.environ.get("CLAUDE_SHOW_DOCS_DIR")
        self.assertTrue(override, "tests/run.py が CLAUDE_SHOW_DOCS_DIR を一時の場所に向けていない")
        env = {k: v for k, v in self.env.items() if k not in ("HOME", "XDG_DATA_HOME")}
        with mock.patch.dict(os.environ, env, clear=False):
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = self.show.main([str(self.page(body="<title>既存の道</title>"))])
        self.assertEqual(code, 0)
        got = json.loads(out.getvalue().strip().splitlines()[-1])
        self.assertTrue(got["record"]["list"].startswith(override), got)
        self.assertFalse(str(Path(got["record"]["list"]).resolve()).startswith(str(real.resolve()) + "/.var/app"))
        after = {str(p): sorted(x.name for x in p.rglob("*")) if p.is_dir() else None for p in cands}
        self.assertEqual(before, after)


class List(Tmp):
    def rec(self, snap, at, title="t", shown="shown", **kw):
        return dict({"v": 1, "at": at, "project": "main", "role": "dev-a", "snapshot": snap,
                     "file": f"{snap}/r.html", "title": title, "summary": None, "shown": shown, "notes": [],
                     "bytes": 10}, **kw)

    def make(self, *names):
        for n in names:
            (self.d / n).mkdir()
            (self.d / n / "r.html").write_text("x")

    def test_list_newest_first(self):
        a, b, c = "20260101-000000-" + "a" * 12, "20260102-000000-" + "b" * 12, "20260103-000000-" + "c" * 12
        self.make(a, b, c)
        html = SD.render_list("main", [self.rec(b, "2026-01-02T00:00:00+09:00", "B"),
                                       self.rec(a, "2026-01-01T00:00:00+09:00", "A"),
                                       self.rec(c, "2026-01-03T00:00:00+09:00", "C"),
                                       self.rec(a, "2026-01-04T10:20:00+09:00", "A")], self.d)
        self.assertLess(html.index(">A<"), html.index(">C<"))
        self.assertLess(html.index(">C<"), html.index(">B<"))
        self.assertIn("01/04 10:20", html)
        self.assertIn("2 回", html)

    def test_list_escapes_title(self):
        s = "20260101-000000-" + "a" * 12
        self.make(s)
        html = SD.render_list("main", [self.rec(s, "2026-01-01T00:00:00+09:00", '<script>alert(1)</script>"',
                                                role="<i>r</i>", summary="<u>s</u>")], self.d)
        self.assertNotIn("<script>alert", html)
        self.assertNotIn("<i>r", html)
        self.assertNotIn("<u>s", html)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;&quot;", html)
        # 名前の形に合わない snapshot は JS に渡さず、リンクにもしない
        bad = '"><script>x</script>'
        html = SD.render_list("main", [self.rec(bad, "2026-01-01T00:00:00+09:00")], self.d)
        self.assertNotIn("<script>x", html)
        self.assertNotIn("data-snap=\"\\\"", html)

    def test_list_has_read_marker_script(self):
        s = "20260101-000000-" + "a" * 12
        self.make(s)
        html = SD.render_list("main", [self.rec(s, "2026-01-01T00:00:00+09:00")], self.d)
        for want in ("localStorage", '"claude-docs:main:"', "click", "auxclick", "未読", f'data-snap="{s}"'):
            self.assertIn(want, html)



# ---------- 段 3: 写しがたまること・消えた写し ----------
class Cap(Cli):
    def test_over_cap_warns_and_keeps_all(self):
        pages = [self.page(f"p{i}.html", f"<title>文書{i}</title>" + "x" * 200) for i in range(3)]
        with mock.patch.object(SD, "CAP_BYTES", 300):
            outs = [self.main(str(p))[1] for p in pages]
            self.assertFalse(any("写しが" in w for w in outs[0].get("warnings", [])), outs[0])
            self.assertTrue(any("写しが" in w for w in outs[-1]["warnings"]), outs[-1])
            code, out = self.main("--docs")
        self.assertEqual(code, 0)
        self.assertTrue(any("写しが" in w for w in out["warnings"]))
        self.assertIn('class="warn"', self.index())
        # 自動では消さない: 写しも記録も全部残る
        snaps = [p for p in (self.root() / "main").iterdir() if SD.SNAP_RE.match(p.name)]
        self.assertEqual(len(snaps), 3)
        self.assertEqual(len(self.links()), 3)
        # 同じ写しを何回見せても、数えるのは 1 回（写しのフォルダごと）
        recs = [dict(r, bytes=200) for r in self.records()[:1]] * 5
        self.assertEqual(SD.cap_warnings(self.root() / "main", recs), [])
        with mock.patch.object(SD, "CAP_BYTES", 300):
            self.assertEqual(SD.cap_warnings(self.root() / "main", recs), [])

    def test_missing_snapshot_row_is_grey(self):
        import shutil
        a = self.page("a.html", "<title>残る</title>")
        b = self.page("b.html", "<title>消した</title>")
        self.main(str(a))
        snap_b = self.main(str(b))[1]["record"]["snapshot"]
        shutil.rmtree(self.root() / "main" / snap_b)  # 人が写しのフォルダを消した
        code, out = self.main("--docs")
        self.assertEqual((code, out["count"]), (0, 2))  # 記録の行は残る
        html = self.index()
        self.assertEqual([s for _h, s in self.links()], [self.records()[0]["snapshot"]])
        self.assertIn('class="doc missing"', html)
        self.assertIn("写しが無い", html)
        self.assertNotIn(f'data-snap="{snap_b}"', html)
        self.assertIn("消した", html)


if __name__ == "__main__":
    unittest.main()
