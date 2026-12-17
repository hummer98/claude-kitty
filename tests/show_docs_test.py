#!/usr/bin/env python3
"""claude-show の文書の一覧（lib/showdocs.py・bin/claude-show の --docs・--record-only・--summary）の単体テスト。

偽の HOME・XDG_DATA_HOME と偽の kitten の ls だけを使う。kitty・Chrome・claude-browser は動かさない
（claude-browser の呼び出しは run を差し替えて記録するだけ）。タブは 2 つのプロジェクト（view.left=main のタブと
view.leads=["lead-b"] のタブ）と、統括のいない standby、claude-view の作業用のタブ。
"""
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


if __name__ == "__main__":
    unittest.main()
