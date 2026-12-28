#!/usr/bin/env python3
"""claude-roster と claude-wait の続きの指示の単体テスト（kitty も claude も使わない）。

  python3 tests/roster_test.py

kitten は偽のスクリプト（ls の JSON を返し、ほかの呼び出しを記録する）、claude は偽のシェルスクリプト
（~/.claude/sessions の代わりのディレクトリに JSON を書いて眠る）にする。
"""
import isolate  # noqa: F401  本物の KWin・kitty に届かないように、ほかより先に
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import threading
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
import proc as process  # noqa: E402（proc はこのファイルの関数の名前）
import roster as R  # noqa: E402
from view import WORK_TAB  # noqa: E402
from geometry import tab_pane_fraction  # noqa: E402

# 会話の ID は流すプロセスごとに変える: claude-roster はマシン全体のプロセスの引数から「もう開いている ID」を探すので、
# 決まった ID だと、同時に流れているほかのテストの偽の claude に当たる。頭 8 文字は表示の確認に使うので固定
_RUN = "{0:04x}-{1:04x}-{2:04x}".format(*(uuid.uuid4().int >> n & 0xffff for n in (0, 16, 32)))
SID_L, SID_A, SID_B, SID_C, SID_D = (f"aaaaaaaa-{_RUN}-{n:012d}" for n in range(1, 6))
SID_N = f"bbbbbbbb-{_RUN}-{6:012d}"  # 背景に移った会話の続き（頭 8 文字が違う）
JOB = SID_N[:8]


def proc(pid, *argv, cwd="/w"):
    return {"pid": pid, "cmdline": list(argv), "cwd": cwd}


def win(wid, role, procs, cwd="/w"):
    return {"id": wid, "user_vars": {"role": role} if role else {}, "foreground_processes": procs, "cwd": cwd,
            "columns": 80, "lines": 24}


def fake_ls():
    """main タブ: 左 lead、右上 a,b、右下 c。standby タブ: d（claude-wait が待っているだけ）、e（シェル）。"""
    main = {"id": 1, "title": "main", "windows": [
        win(1, "lead", [proc(101, "/bin/bash", "/u/bin/claude-wait", "lead", SID_L), proc(11, "claude", "--resume", SID_L)]),
        win(2, "a", [proc(12, "claude", "--resume", SID_A, "--model", "sonnet")]),
        win(3, "b", [proc(13, "node", "x"), proc(14, "claude", "--resume", SID_B)]),  # JSON は無い（背景の前面など）
        win(4, "c", [proc(15, "claude", "-n", "c")]),
        win(9, None, []),  # overlay（group の 2 つめ）
    ], "groups": [{"id": 1, "windows": [1]}, {"id": 2, "windows": [2]}, {"id": 3, "windows": [3]},
                  {"id": 4, "windows": [4, 9]}],
        "layout_state": {"class": "Splits", "all_windows": {"window_groups": [
            {"id": 1, "window_ids": [1]}, {"id": 2, "window_ids": [2]}, {"id": 3, "window_ids": [3]},
            {"id": 4, "window_ids": [4, 9]}]},
            "pairs": {"bias": 0.33, "one": 1, "two": {"horizontal": False, "one": {"one": 2, "two": 3}, "two": 4}}}}
    standby = {"id": 2, "title": "standby", "windows": [
        win(5, "d", [proc(105, "python3", "/u/bin/claude-wait", "d", SID_D, "--model", "haiku")]),
        win(6, "e", [proc(106, "bash")], cwd="/e"),
        win(7, "bad,name", [])], "groups": [], "layout_state": {"class": "Splits", "pairs": {"one": 5}}}
    return [{"id": 1, "tabs": [standby, main]}]


def fake_sessions():
    return [{"pid": 11, "sessionId": SID_L, "cwd": "/lead", "name": "lead", "kind": "interactive", "status": "idle"},
            {"pid": 12, "sessionId": SID_A, "cwd": "/a", "name": "a", "kind": "interactive", "status": "busy"},
            {"pid": 900, "sessionId": SID_B, "cwd": "/b", "name": "bee", "kind": "bg", "status": "idle"},
            {"pid": 15, "sessionId": SID_C, "cwd": "/c", "name": "c", "kind": "interactive", "status": "idle"}]


def built(**kw):
    return R.build_roster(fake_ls(), fake_sessions(), "lead", tab_pane_fraction, now=100.0, **kw)


def plain_roster(tabs):
    """段組みの試験用の名簿（ID の無い役だけ。開くとシェル）。"""
    roles = [r for t in tabs for r in t["roles"]]
    return {"version": 1, "saved_at": 1.0, "left": "lead", "tabs": tabs,
            "sessions": {r: {"session_id": None, "cwd": "/" + r} for r in roles}}


def launch_shape(lines):
    """セッションファイルの行を (役割, --location, --bias) と focus の行の並びにする。"""
    out = []
    for x in lines:
        if x.startswith("launch "):
            a = shlex.split(x)
            out.append((a[a.index("--var") + 1].split("=", 1)[1],
                        next((y for y in a if y.startswith("--location")), None),
                        next((y for y in a if y.startswith("--bias")), None)))
        elif x.startswith("focus_matching_window"):
            out.append(x)
    return out


def tab_lines(text, title):
    lines = text.splitlines()
    i = lines.index("new_tab " + title) + 2
    j = next((k for k in range(i, len(lines)) if lines[k].startswith("new_tab ") or not lines[k]), len(lines))
    return lines[i:j]


class RestoreRows(unittest.TestCase):
    """名簿の段組みから開く段組みを作る（view.max_rows で段の数の上限。利用者「復元のときも2段にそろえてください」）。"""

    def test_cut_to_max_rows(self):
        self.assertEqual(R.restore_rows([["a"], ["b"], ["c"]], {"a", "b", "c"}, [], 2), [["a", "b"], ["c"]])
        self.assertEqual(R.restore_rows([["a"], ["b"], ["c"], ["d"], ["e"]], set("abcde"), [], 2),
                         [["a", "b", "c"], ["d", "e"]])
        # 開かない役を抜いてから数える（抜いた結果が上限以下なら名簿のまま）
        self.assertEqual(R.restore_rows([["a"], ["b"], ["c"]], {"a", "c"}, [], 2), [["a"], ["c"]])

    def test_within_limit_keeps_roster_shape(self):
        rows = [list("abcdef"), list("ghij")]
        self.assertEqual(R.restore_rows(rows, set("abcdefghij"), [], 2), rows)  # 6/4 は 5/5 にしない
        self.assertEqual(R.restore_rows([["a", "b", "c"]], set("abc"), [], 2), [["a", "b", "c"]])  # 段を増やさない

    def test_without_max_rows_is_filter_then_pin(self):
        rows = [["a"], ["b"], ["c"], ["d"]]
        for keep, pins in ((set("abcd"), []), ({"a", "c", "d"}, ["d"]), (set("abcd"), ["c", "x"])):
            self.assertEqual(R.restore_rows(rows, keep, pins), R.pin_rows(R.filter_rows(rows, keep), pins))
            self.assertEqual(R.restore_rows(rows, keep, pins, None), R.pin_rows(R.filter_rows(rows, keep), pins))

    def test_pinned_stay_first(self):
        self.assertEqual(R.restore_rows([["a"], ["b"], ["c"]], set("abcp"), ["p"], 2), [["p", "a"], ["b", "c"]])
        self.assertEqual(R.restore_rows([["a"], ["b"], ["p"]], set("abp"), ["p"], 2), [["p", "a"], ["b"]])

    def test_many_pinned_is_stable_under_claude_view_pin(self):
        # pinned が切り直した 1 段目に収まらない端（3 人のうち 2 人）。claude-view rows は渡された段にもう一度
        # pin_rows をかけるので、それで変わらない形を渡す
        rows = R.restore_rows([["a"], ["p"], ["q"]], {"a", "p", "q"}, ["p", "q"], 1)
        self.assertEqual(rows, [["p", "q", "a"]])
        rows = R.restore_rows([["x"], ["y"], ["a"]], {"x", "y", "a", "p", "q"}, ["p", "q"], 2)
        self.assertEqual(rows[0][:2], ["p", "q"])
        self.assertEqual(R.pin_rows(rows, ["p", "q"]), rows)
        self.assertLessEqual(len(rows), 2)
        rows = R.restore_rows([["p"], ["q"], ["a"]], {"a", "p", "q"}, ["p", "q"], 2)
        self.assertEqual(rows, [["p", "q"], ["a"]])
        self.assertEqual(R.pin_rows(rows, ["p", "q"]), rows)
        # 切り直すと pinned が 2 段に分かれる端: もう一度 pin_rows をかけて 1 段目に集める（claude-view と同じ形）
        pins = ["p1", "p2", "p3", "p4", "p5"]
        rows = R.restore_rows([["a"], ["b"], ["c"]], set(pins) | {"a", "b", "c"}, pins, 2)
        self.assertEqual(rows, [pins, ["a", "b", "c"]])  # 切り直しだけなら p5 が 2 段目に落ちていた
        self.assertEqual(R.pin_rows(rows, pins), rows)


class SessionFileMaxRows(unittest.TestCase):
    def roster(self, main_rows, standby):
        roles = ["lead"] + [r for row in main_rows for r in row]
        return plain_roster([{"title": "main", "roles": roles, "rows": main_rows},
                             {"title": "standby", "roles": standby}])

    def test_main_tab_cut_to_two_rows(self):
        r = self.roster([["a"], ["b"], ["c"]], [])
        text = R.session_file(r, ["lead", "a", "b", "c"], "w", max_rows=2)
        self.assertEqual(launch_shape(tab_lines(text, "main")), launch_shape(
            R.main_tab_lines("lead", [["a", "b"], ["c"]], r["sessions"], "w") + ["focus_matching_window var:role=^lead$"]))
        # 上限なしなら名簿の 3 段のまま
        text = R.session_file(r, ["lead", "a", "b", "c"], "w")
        self.assertEqual(launch_shape(tab_lines(text, "main")), launch_shape(
            R.main_tab_lines("lead", [["a"], ["b"], ["c"]], r["sessions"], "w") + ["focus_matching_window var:role=^lead$"]))

    def test_main_tab_within_limit_unchanged(self):
        r = self.roster([list("abcdef"), list("ghij")], [])
        launch = ["lead"] + list("abcdefghij")
        self.assertEqual(R.session_file(r, launch, "w", max_rows=2), R.session_file(r, launch, "w"))

    def test_standby_five_is_three_over_two(self):
        r = self.roster([["a"]], ["s1", "s2", "s3", "s4", "s5"])
        text = R.session_file(r, ["lead", "a", "s1", "s2", "s3", "s4", "s5"], "w", max_rows=2)
        self.assertEqual(launch_shape(tab_lines(text, "standby")), [
            ("s1", None, None),
            "focus_matching_window var:role=^s1$", ("s4", "--location=hsplit", "--bias=50"),
            "focus_matching_window var:role=^s1$", ("s2", "--location=vsplit", "--bias=67"),
            "focus_matching_window var:role=^s2$", ("s3", "--location=vsplit", "--bias=50"),
            "focus_matching_window var:role=^s4$", ("s5", "--location=vsplit", "--bias=50")])

    def test_standby_two_and_one(self):
        r = self.roster([["a"]], ["s1", "s2"])
        text = R.session_file(r, ["lead", "a", "s1", "s2"], "w", max_rows=2)
        self.assertEqual(launch_shape(tab_lines(text, "standby")), [
            ("s1", None, None), "focus_matching_window var:role=^s1$", ("s2", "--location=hsplit", "--bias=50")])
        text = R.session_file(r, ["lead", "a", "s1"], "w", max_rows=2)
        self.assertEqual(launch_shape(tab_lines(text, "standby")), [("s1", None, None)])
        # 統括を開かないとき（統括のタブの役も standby へ）も同じ組み方
        text = R.session_file(r, ["a", "s1", "s2"], "w", max_rows=2)
        self.assertEqual(launch_shape(tab_lines(text, "standby")), [
            ("a", None, None), "focus_matching_window var:role=^a$", ("s2", "--location=hsplit", "--bias=50"),
            "focus_matching_window var:role=^a$", ("s1", "--location=vsplit", "--bias=50")])

    def test_main_tab_focus_matches_whole_role_name(self):
        # 統括のタブも同じ（統括 main と役 main-2、a と a-b のように、前方が同じ名前を取り違えない）
        r = plain_roster([{"title": "main", "roles": ["main", "a", "a-b", "main-2"], "rows": [["a"], ["a-b"], ["main-2"]]}])
        r["left"] = "main"
        text = R.session_file(r, ["main", "a", "a-b", "main-2"], "w")
        focus = [x for x in text.splitlines() if x.startswith("focus_matching_window")]
        self.assertIn("focus_matching_window var:role=^main$", focus)
        for line in focus:
            pat = line.split("=", 1)[1]
            self.assertEqual(len([n for n in ("main", "a", "a-b", "main-2") if re.search(pat, n)]), 1, line)

    def test_standby_focus_matches_whole_role_name(self):
        # kitty の var: は部分一致の正規表現なので、似た名前（dev と dev-2、a.b と axb）を取り違えないよう全体に当てる
        r = self.roster([["a"]], ["dev-2", "dev", "a.b", "axb"])
        text = R.session_file(r, ["lead", "a", "dev-2", "dev", "a.b", "axb"], "w", max_rows=2)
        focus = [x for x in tab_lines(text, "standby") if x.startswith("focus_matching_window")]
        self.assertIn("focus_matching_window var:role=^dev\\-2$", focus)
        for line in focus:
            key, _, pat = line.split(" ", 1)[1].partition(":")[2].partition("=")
            self.assertEqual(key, "role")
            hits = [n for n in ("dev-2", "dev", "a.b", "axb", "lead", "a") if re.search(pat, n)]  # kitty と同じ search
            self.assertEqual(len(hits), 1, (line, hits))

    def test_without_max_rows_standby_is_one_column(self):
        r = self.roster([["a"], ["b"], ["c"]], ["s1", "s2", "s3"])
        launch = ["lead", "a", "b", "c", "s1", "s2", "s3"]
        text = R.session_file(r, launch, "w")
        self.assertEqual(launch_shape(tab_lines(text, "standby")), [
            ("s1", None, None), ("s2", "--location=hsplit", None), ("s3", "--location=hsplit", None)])
        self.assertEqual(R.session_file(r, launch, "w", max_rows=None), text)
        # 上限が段の数より大きければ、統括のタブは名簿のまま
        self.assertEqual(tab_lines(R.session_file(r, launch, "w", max_rows=5), "main"), tab_lines(text, "main"))


class ParseArgv(unittest.TestCase):
    def test_claude_forms(self):
        self.assertEqual(R.parse_argv(["claude", "--resume", SID_A, "--model", "opus", "-n", "x"])["model"], "opus")
        got = R.parse_argv(["/opt/claude.exe", "--model=fable", "-r", SID_A])
        self.assertEqual((got["session_id"], got["model"]), (SID_A, "fable"))
        self.assertIsNone(R.parse_argv(["claude", "--resume", "not-a-sid"])["session_id"])
        self.assertIsNone(R.parse_argv(["bash", "-l"]))
        self.assertIsNone(R.parse_argv([]))
        self.assertIsNone(R.parse_argv(None))

    def test_claude_wait_forms(self):
        got = R.parse_argv(["python3", "/x/claude-wait", "dev", SID_A, "--model", "opus", "--rename"])
        self.assertEqual((got["tool"], got["role"], got["session_id"], got["model"]), ("claude-wait", "dev", SID_A, "opus"))
        # bash -lic 'claude-wait …' の bash の引数は 1 つの文字列なので、claude-wait とは見なさない
        self.assertIsNone(R.parse_argv(["bash", "-lic", f"claude-wait dev {SID_A}"]))


class Build(unittest.TestCase):
    def test_roles_tabs_and_rows(self):
        r = built()
        self.assertEqual([t["title"] for t in r["tabs"]], ["main", "standby"])  # 統括のタブが先頭
        self.assertEqual(r["tabs"][0]["rows"], [["a", "b"], ["c"]])
        self.assertEqual(r["tabs"][0]["roles"], ["lead", "a", "b", "c"])  # overlay（role 無し）は入らない
        self.assertEqual(r["tabs"][1]["roles"], ["d", "e"])
        self.assertEqual(r["skipped"], ["bad,name"])
        self.assertEqual(r["left"], "lead")

    def test_sessions_matched_by_pid_cmdline_and_waiter(self):
        s = built()["sessions"]
        self.assertEqual((s["lead"]["session_id"], s["lead"]["cwd"], s["lead"]["state"]), (SID_L, "/lead", "running"))
        self.assertEqual(s["b"]["session_id"], SID_B)  # pid の JSON が無くても --resume の ID で
        self.assertEqual((s["b"]["kind"], s["b"]["name"]), ("bg", "bee"))
        self.assertEqual(s["c"]["session_id"], SID_C)  # -n だけで始めたものは JSON の ID
        self.assertEqual((s["d"]["state"], s["d"]["session_id"], s["d"]["model"]), ("waiting", SID_D, "haiku"))
        self.assertEqual((s["e"]["state"], s["e"]["session_id"], s["e"]["cwd"]), ("shell", None, "/e"))

    def test_waiter_found_whatever_the_order(self):
        w = win(1, "x", [proc(14, "claude", "--resume", SID_B), proc(101, "python3", "/u/claude-wait", "x", SID_A)])
        ps = R.pane_session(w, {}, {})
        self.assertEqual((ps["waiter_pid"], ps["wait_id"], ps["session_id"], ps["front_pid"]), (101, SID_A, SID_B, 14))

    def test_duplicate_ids_kept_once(self):
        # x の claude-wait が SID_A を待っていて、y で SID_A が動いている（別の場所から移している途中）
        osw = [{"tabs": [{"title": "t", "windows": [
            win(1, "x", [proc(101, "python3", "/u/claude-wait", "x", SID_A)]),
            win(2, "y", [proc(12, "claude", "--resume", SID_A)])]}]}]
        r = R.build_roster(osw, [{"pid": 12, "sessionId": SID_A}], "lead", tab_pane_fraction)
        self.assertEqual(r["sessions"]["y"]["session_id"], SID_A)
        self.assertIsNone(r["sessions"]["x"]["session_id"])
        self.assertEqual(r["sessions"]["x"]["dup_of"], "y")
        R.check_roster(json.loads(json.dumps(r)))  # 名簿として読める（保存も復元も止まらない）

    def test_carry_does_not_duplicate(self):
        old = built()
        old["sessions"]["e"]["session_id"] = SID_A  # e は前に SID_A を開いていた。いまは a が SID_A を持つ
        new = R.carry_over(built(), old, 200.0, 3600)
        self.assertIsNone(new["sessions"]["e"]["session_id"])
        R.check_roster(json.loads(json.dumps(new)))

    def maximized_ls(self, layout="stack"):
        """統括のタブが最大化中（stack）か hot（tall）: 分割の木が ls に無い。stack の間に standby の d を足した。"""
        ls = fake_ls()
        main = ls[0]["tabs"][1]
        main["layout"] = layout
        main["layout_state"] = {"class": layout.capitalize()}
        d = ls[0]["tabs"][0]["windows"].pop(0)
        main["windows"].insert(2, d)
        main["groups"].insert(2, {"id": 5, "windows": [5]})
        return ls

    def test_maximized_save_keeps_saved_rows(self):
        old = built()
        for layout in ("stack", "tall"):
            with self.subTest(layout=layout):
                new = R.build_roster(self.maximized_ls(layout), fake_sessions(), "lead", tab_pane_fraction, now=200.0)
                self.assertTrue(new["tabs"][0]["rows_unread"])
                kept = R.carry_over(new, old, 200.0, 3600)
                main = kept["tabs"][0]
                self.assertEqual(main["rows"], [["a", "b"], ["c"]])  # 前に保存した段組みのまま
                self.assertNotIn("rows_unread", main)
                self.assertIn("d", main["roles"])  # 役の一覧は今までどおり更新する
                R.check_roster(json.loads(json.dumps(kept)))

    def test_maximized_save_without_previous_rows(self):
        # 前の名簿が無い（初めての保存）: 仮の値（タブの並びを 2 段に分けたもの）を残す
        new = R.build_roster(self.maximized_ls(), fake_sessions(), "lead", tab_pane_fraction, now=200.0)
        kept = R.carry_over(new, None, 200.0, 3600)
        self.assertEqual(kept["tabs"][0]["rows"], [["a", "d"], ["b", "c"]])
        self.assertNotIn("rows_unread", kept["tabs"][0])
        # 統括が変わった前の名簿の段組みは使わない
        other = dict(built(), left="z")
        kept = R.carry_over(new, other, 200.0, 3600)
        self.assertEqual(kept["tabs"][0]["rows"], [["a", "d"], ["b", "c"]])

    def test_save_after_unmaximize_does_not_put_stray_first(self):
        # 解除のあと: kitty は足した d を統括の葉を割って左の列に入れる。段の先頭でなく、人数の少ない段の右端へ
        ls = self.maximized_ls()
        main = ls[0]["tabs"][1]
        main["layout"] = "splits"
        main["layout_state"] = dict(fake_ls()[0]["tabs"][1]["layout_state"])
        main["layout_state"]["pairs"] = {"bias": 0.33, "one": {"one": 1, "two": 5},
                                         "two": {"horizontal": False, "one": {"one": 2, "two": 3}, "two": 4}}
        new = R.build_roster(ls, fake_sessions(), "lead", tab_pane_fraction, now=200.0)
        self.assertEqual(new["tabs"][0]["rows"], [["a", "b"], ["c", "d"]])
        self.assertNotIn("rows_unread", new["tabs"][0])
        self.assertEqual(R.carry_over(new, built(), 200.0, 3600)["tabs"][0]["rows"], [["a", "b"], ["c", "d"]])

    def test_terminal_not_in_roster(self):
        # 統括のタブに作業用のターミナル（role の無いペイン 8）があっても、名簿は無いときと同じ（claude-view だけが並べる）
        ls = fake_ls()
        main = ls[0]["tabs"][1]
        main["windows"].append(win(8, None, [proc(108, "bash")]))
        main["groups"].append({"id": 8, "windows": [8]})
        state = main["layout_state"]
        state["all_windows"]["window_groups"].append({"id": 8, "window_ids": [8]})
        state["pairs"]["two"] = dict(state["pairs"]["two"], two={"horizontal": False, "one": 4, "two": 8})
        r = R.build_roster(ls, fake_sessions(), "lead", tab_pane_fraction, now=100.0)
        self.assertEqual(r, built())

    def test_tab_mark_stripped(self):
        ls = fake_ls()
        ls[0]["tabs"][0]["title"] = "● standby"
        r = R.build_roster(ls, fake_sessions(), "lead", tab_pane_fraction)
        self.assertEqual([t["title"] for t in r["tabs"]], ["main", "standby"])
        self.assertEqual(R.signature(r), R.signature(built()))

    def test_ignore(self):
        r = built(ignore={"c"})
        self.assertNotIn("c", r["sessions"])
        self.assertEqual(r["tabs"][0]["rows"], [["a", "b"]])

    def test_empty_and_odd_inputs(self):
        r = R.build_roster([], [], "lead", tab_pane_fraction)
        self.assertEqual((r["tabs"], r["sessions"]), ([], {}))
        r = R.build_roster([{"tabs": [{"title": "t", "windows": [win(1, "x", None)]}]}], [None, 3], "lead", tab_pane_fraction)
        self.assertEqual(r["sessions"]["x"]["state"], "shell")
        self.assertNotIn("rows", r["tabs"][0])  # 統括のいないタブに段組みは無い


def pairs_of(ids):
    if len(ids) == 1:
        return {"one": ids[0]}
    right = ids[1] if len(ids) == 2 else {"horizontal": False, "one": ids[1], "two": ids[2]}
    return {"bias": 0.33, "one": ids[0], "two": right}


def leads_tab(tid, title, roles, base):
    """役割だけのタブ（window id は base から。claude はいない）。"""
    ws = [win(base + i, r, []) for i, r in enumerate(roles)]
    return {"id": tid, "title": title, "windows": ws, "groups": [{"id": w["id"], "windows": [w["id"]]} for w in ws],
            "layout_state": {"class": "Splits", "pairs": pairs_of([w["id"] for w in ws])}}


def leads_ls(*tabs):
    return [{"id": 1, "tabs": [leads_tab(i + 1, t, roles, 10 * (i + 1)) for i, (t, roles) in enumerate(tabs)]}]


def leads_built(*tabs, leads=("lead-b",), now=100.0):
    return R.build_roster(leads_ls(*tabs), [], "main", tab_pane_fraction, now=now, leads=list(leads))


class Leads(unittest.TestCase):
    """名簿の leads の欄（役割 → そのタブの統括）と、読む口 read_leads・pick_lead。"""

    def test_build_roster_leads_per_tab(self):
        r = leads_built(("main", ["main", "dev-a"]), ("proj-b", ["dev-c", "lead-b", "dev-d"]), ("other", ["dev-e"]))
        self.assertEqual(r["leads"], {"main": "main", "dev-a": "main", "dev-c": "lead-b", "lead-b": "lead-b",
                                      "dev-d": "lead-b"})  # 統括のいないタブ（other）の役は載らない
        R.check_roster(json.loads(json.dumps(r)))

    def test_build_roster_without_view_leads(self):
        r = R.build_roster(leads_ls(("main", ["main", "dev-a"]), ("proj-b", ["lead-b", "dev-c"])), [], "main",
                           tab_pane_fraction)
        self.assertEqual(r["leads"], {"main": "main", "dev-a": "main"})  # view.leads が無い端末は left のタブだけ

    def test_leads_skip_standby_and_work_tab(self):
        r = leads_built(("main", ["main"]), ("standby", ["lead-b", "dev-c"]), ("● " + WORK_TAB, ["dev-d", "main2"]),
                        leads=("lead-b", "dev-d"))
        self.assertEqual(r["leads"], {"main": "main"})

    def test_same_role_in_two_tabs_first_tab_wins(self):
        r = leads_built(("proj-b", ["lead-b", "dev-c"]), ("main", ["main", "dev-c"]))
        self.assertEqual(r["leads"]["dev-c"], "lead-b")

    def test_carry_keeps_lead_when_moved_to_standby(self):
        old = R.carry_over(leads_built(("main", ["main"]), ("proj-b", ["lead-b", "dev-c"])), None, 100.0, 3600)
        new = leads_built(("main", ["main"]), ("proj-b", ["lead-b"]), ("standby", ["dev-c"]), now=200.0)
        got = R.carry_over(new, old, 200.0, 3600)
        self.assertEqual(got["leads"]["dev-c"], "lead-b")
        # 統括ごと standby に下げても、前の値のまま
        new = leads_built(("main", ["main"]), ("standby", ["lead-b", "dev-c"]), now=300.0)
        self.assertEqual(R.carry_over(new, got, 300.0, 3600)["leads"], {"main": "main", "lead-b": "lead-b",
                                                                        "dev-c": "lead-b"})

    def test_carry_keeps_lead_after_absent_expired_and_manual_save(self):
        old = R.carry_over(leads_built(("main", ["main"]), ("proj-b", ["lead-b", "dev-c"])), None, 100.0, 3600)
        new = leads_built(("main", ["main"]), ("proj-b", ["lead-b"]), now=200.0)
        gone = R.carry_over(new, old, 200.0, 3600)
        self.assertEqual(gone["sessions"]["dev-c"]["absent_since"], 200.0)
        late = R.carry_over(new, gone, 200.0 + 3601, 3600)
        self.assertNotIn("dev-c", late["sessions"])  # keep_absent_hours を過ぎて sessions からは消えた
        self.assertEqual(late["leads"]["dev-c"], "lead-b")
        manual = R.carry_over(new, old, 150.0, 3600, drop_absent=True)
        self.assertNotIn("dev-c", manual["sessions"])
        self.assertEqual(manual["leads"]["dev-c"], "lead-b")
        R.check_roster(json.loads(json.dumps(manual)))  # sessions に無い役の行があっても名簿は読める

    def test_carry_keeps_lead_of_sleeping_role(self):
        old = R.carry_over(leads_built(("main", ["main"]), ("proj-b", ["lead-b", "dev-c"])), None, 100.0, 3600)
        old["sessions"]["dev-c"].update(sleeping=True, state="sleeping")
        new = leads_built(("main", ["main"]), ("proj-b", ["lead-b"]), now=200.0)
        self.assertEqual(R.carry_over(new, old, 200.0, 3600)["leads"]["dev-c"], "lead-b")

    def test_carry_updates_lead_when_tab_changes(self):
        old = R.carry_over(leads_built(("main", ["main", "dev-c"]), ("proj-b", ["lead-b"])), None, 100.0, 3600)
        self.assertEqual(old["leads"]["dev-c"], "main")
        new = leads_built(("main", ["main"]), ("proj-b", ["lead-b", "dev-c"]), now=200.0)
        self.assertEqual(R.carry_over(new, old, 200.0, 3600)["leads"]["dev-c"], "lead-b")

    def test_carry_work_tab_keeps_previous_lead(self):
        old = R.carry_over(leads_built(("main", ["main"]), ("proj-b", ["lead-b", "dev-c"])), None, 100.0, 3600)
        new = leads_built(("main", ["main"]), ("proj-b", ["lead-b"]), (WORK_TAB, ["dev-c"]), now=200.0)
        self.assertEqual(R.carry_over(new, old, 200.0, 3600)["leads"]["dev-c"], "lead-b")

    def test_carry_drops_malformed_leads(self):
        old = R.carry_over(leads_built(("main", ["main"]), ("proj-b", ["lead-b", "dev-c"])), None, 100.0, 3600)
        old["leads"].update({"bad,name": "lead-b", "dev-x": 3, "dev-y": "a b"})
        new = leads_built(("main", ["main"]), now=200.0)
        got = R.carry_over(new, old, 200.0, 3600)
        self.assertEqual(got["leads"], {"main": "main", "lead-b": "lead-b", "dev-c": "lead-b"})
        for bad in (None, [], "x", {"a": ["b"]}):
            o = dict(old, leads=bad)
            self.assertEqual(R.carry_over(new, o, 200.0, 3600)["leads"], {"main": "main"})
        R.check_roster(dict(old, leads={"bad,name": 1}))  # 欄の中身で名簿全体を断らない（古い版も読める）

    def test_roster_path_env_only(self):
        self.assertEqual(R.roster_path({"CLAUDE_ROSTER_DIR": "/r", "XDG_DATA_HOME": "/x", "HOME": "/h"}),
                         "/r/roster.json")
        self.assertEqual(R.roster_path({"XDG_DATA_HOME": "/x", "HOME": "/h"}), "/x/claude-kitty/roster.json")
        self.assertEqual(R.roster_path({"HOME": "/h"}), "/h/.local/share/claude-kitty/roster.json")
        self.assertIsNone(R.roster_path({}))
        self.assertEqual(R.read_leads({}), ({}, None))  # 置き場が無ければ読まない（本物の名簿を読まない）

    def test_read_leads(self):
        with tempfile.TemporaryDirectory() as t:
            env = {"CLAUDE_ROSTER_DIR": t}
            p = Path(t) / "roster.json"
            self.assertEqual(R.read_leads(env), ({}, None))                       # 名簿が無い
            p.write_text(json.dumps({"version": 1, "left": "main", "tabs": [], "sessions": {}}))
            self.assertEqual(R.read_leads(env), ({}, "main"))                     # 欄が無い（古い版の名簿）
            p.write_text(json.dumps({"version": 1, "left": "main", "leads": {}}))
            self.assertEqual(R.read_leads(env), ({}, "main"))                     # 空
            p.write_text(json.dumps({"left": "main", "leads": {"dev-c": "lead-b", "x,y": "lead-b"}}))
            self.assertEqual(R.read_leads(env), ({"dev-c": "lead-b"}, "main"))
            (Path(t) / "roster.json.1").write_text(json.dumps({"left": "main", "leads": {"dev-d": "lead-b"}}))
            p.write_text("{壊れた")
            self.assertEqual(R.read_leads(env), ({"dev-d": "lead-b"}, "main"))   # 壊れていれば 1 つ前の世代
            p.unlink()
            self.assertEqual(R.read_leads(env), ({"dev-d": "lead-b"}, "main"))   # 世代を回している途中（.1 だけ）
            (Path(t) / "roster.json.1").write_text("[1, 2]")
            self.assertEqual(R.read_leads(env), ({}, None))

    def test_pick_lead_table(self):
        L = {"dev-c": "lead-b", "lead-b": "lead-b", "dev-a": "main", "dev-z": "lead-z"}
        rx = ["main", "lead-b", "dev-c"]
        self.assertEqual(R.pick_lead(L, "main", None, "main", rx), ("main", None))       # 役割が分からない
        self.assertEqual(R.pick_lead(L, "main", "dev-q", "main", rx), ("main", None))    # 表に無い
        self.assertEqual(R.pick_lead(L, "main", "lead-b", "main", rx), ("main", None))   # 統括が自分自身
        self.assertEqual(R.pick_lead(L, "main", "dev-a", "main", rx), ("main", None))    # 名簿の left
        self.assertEqual(R.pick_lead(L, "main", "dev-a", "boss", rx + ["boss"]), ("boss", None))  # master_role が別でも
        self.assertEqual(R.pick_lead({"dev-a": "boss"}, "main", "dev-a", "boss", ["boss"]), ("boss", None))
        to, note = R.pick_lead(L, "main", "dev-z", "main", rx)                           # receivers に無い
        self.assertEqual(to, "main")
        self.assertIn("lead-z", note)
        self.assertIn("relay.receivers", note)
        self.assertEqual(R.pick_lead(L, "main", "dev-c", "main", rx), ("lead-b", None))  # それ以外
        self.assertEqual(R.pick_lead({}, None, "dev-c", "main", rx), ("main", None))     # 名簿が無い
        self.assertEqual(R.pick_lead(None, None, "dev-c", "main", rx), ("main", None))


class Model(unittest.TestCase):
    def call(self, conf=None, argv=None, settings=None, transcript=None):
        return R.resolve_model("a", "/a", SID_A, argv, conf, lambda cwd: settings, lambda sid: transcript)

    def test_order(self):
        self.assertEqual(self.call({"a": "fable"}, "opus", "sonnet", "haiku"), ("fable", "config"))
        self.assertEqual(self.call({"b": "fable"}, "opus", "sonnet", "haiku"), ("opus", "argv"))
        self.assertEqual(self.call(None, None, "sonnet", "haiku"), ("sonnet", "settings"))
        self.assertEqual(self.call(None, None, None, "claude-x"), ("claude-x", "transcript"))
        self.assertEqual(self.call(None, None, None, None), (None, None))
        self.assertEqual(self.call({"a": ""}, None, None, None), (None, None))  # 空の指定は無視

    def test_no_sid_skips_transcript(self):
        self.assertEqual(R.resolve_model("a", "/a", None, None, None, lambda c: None, lambda s: 1 / 0), (None, None))

    def test_settings_local_first(self):
        files = {"/p/.claude/settings.local.json": '{"model": "haiku"}', "/p/.claude/settings.json": '{"model": "opus"}',
                 "/q/.claude/settings.json": '{"model": "opus"}', "/r/.claude/settings.json": "broken"}

        def read(p):
            if p not in files:
                raise FileNotFoundError(p)
            return files[p]
        self.assertEqual(R.settings_model("/p", read), "haiku")
        self.assertEqual(R.settings_model("/q", read), "opus")
        self.assertIsNone(R.settings_model("/r", read))
        self.assertIsNone(R.settings_model(None, read))

    def test_transcript_last_main_assistant(self):
        lines = [json.dumps({"type": "assistant", "message": {"model": "old"}}),
                 json.dumps({"type": "assistant", "message": {"model": "new"}}),
                 json.dumps({"type": "assistant", "isSidechain": True, "message": {"model": "sub"}}),
                 json.dumps({"type": "assistant", "message": {"model": "<synthetic>"}}),
                 json.dumps({"type": "user", "message": {"model": "x"}}), "{broken"]
        self.assertEqual(R.transcript_model(lines), "new")
        self.assertIsNone(R.transcript_model([]))

    def test_build_records_source(self):
        s = R.build_roster(fake_ls(), fake_sessions(), "lead", tab_pane_fraction, conf_models={"c": "fable"},
                           settings_fn=lambda cwd: "opus" if cwd == "/lead" else None,
                           transcript_fn=lambda sid: "tmodel")["sessions"]
        self.assertEqual((s["c"]["model"], s["c"]["model_source"]), ("fable", "config"))
        self.assertEqual((s["a"]["model"], s["a"]["model_source"]), ("sonnet", "argv"))
        self.assertEqual((s["lead"]["model"], s["lead"]["model_source"]), ("opus", "settings"))
        self.assertEqual((s["b"]["model"], s["b"]["model_source"]), ("tmodel", "transcript"))
        self.assertEqual((s["e"]["model"], s["e"]["model_source"]), (None, None))  # ID が無ければ記録も見ない


class ConfigDir(unittest.TestCase):
    """プロジェクトごとに CLAUDE_CONFIG_DIR で設定の置き場を分けているとき（direnv の .envrc など）。"""

    def test_build_records_config_dir_of_running_claude(self):
        osw = [{"tabs": [{"title": "t", "windows": [
            win(1, "x", [proc(12, "claude", "--resume", SID_A)]),
            win(2, "y", [proc(13, "claude", "--resume", SID_B)]),
            win(3, "z", [proc(101, "python3", "/u/claude-wait", "z", SID_C)])]}]}]
        dirs = {12: "/p/blog/.config"}
        r = R.build_roster(osw, [], "lead", tab_pane_fraction, config_dir_fn=dirs.get)
        self.assertEqual(r["sessions"]["x"]["config_dir"], "/p/blog/.config")
        self.assertNotIn("config_dir", r["sessions"]["y"])  # 既定の置き場なら書かない
        self.assertNotIn("config_dir", r["sessions"]["z"])  # claude-wait が待っているだけのものは読まない
        R.check_roster(json.loads(json.dumps(r)))

    def test_pane_command_passes_config_dir_and_claude(self):
        e = {"session_id": SID_A, "model": "opus", "config_dir": "/p/blog/.config", "claude": "/h/bin/claude-bypass"}
        cmd = R.pane_command("x", e, "/bin/claude-wait")
        self.assertEqual(cmd[:2], ["bash", "-lic"])
        self.assertEqual(shlex.split(cmd[2]), ["env", "CLAUDE_CONFIG_DIR=/p/blog/.config",
                                               "CLAUDE_WAIT_CLAUDE=/h/bin/claude-bypass",
                                               "/bin/claude-wait", "x", SID_A, "--model", "opus"])
        # どちらも無ければ前と同じ形
        self.assertEqual(shlex.split(R.pane_command("x", {"session_id": SID_A}, "/bin/claude-wait")[2]),
                         ["/bin/claude-wait", "x", SID_A])

    def test_claude_for_longest_folder(self):
        m = {"/p": "/bin/a", "/p/blog": "~/bin/b", "/q/": "/bin/q"}
        home = lambda s: s.replace("~", "/h", 1) if s.startswith("~") else s
        self.assertEqual(R.claude_for("/p/blog/apps", m, home), "/h/bin/b")
        self.assertEqual(R.claude_for("/p/other", m, home), "/bin/a")
        self.assertEqual(R.claude_for("/q", m, home), "/bin/q")
        self.assertIsNone(R.claude_for("/pp", m, home))  # 名前の頭が同じだけの別のフォルダには当てない
        self.assertIsNone(R.claude_for(None, m, home))
        self.assertIsNone(R.claude_for("/p", {}, home))

    def test_check_rejects_relative_config_dir(self):
        r = built()
        r["sessions"]["a"]["config_dir"] = "rel/.config"
        with self.assertRaises(ValueError):
            R.check_roster(json.loads(json.dumps(r)))

    def test_check_rejects_control_chars(self):
        # kitty のセッションファイルは 1 行 1 命令なので、改行で行を足せないように
        for key, val in (("config_dir", "/p/.config\nlaunch evil"), ("cwd", "/p\nlaunch evil")):
            r = built()
            r["sessions"]["a"][key] = val
            with self.assertRaises(ValueError, msg=key):
                R.check_roster(json.loads(json.dumps(r)))

    def test_waiting_pane_reads_config_dir_of_claude_wait(self):
        osw = [{"tabs": [{"title": "t", "windows": [
            win(3, "z", [proc(101, "python3", "/u/claude-wait", "z", SID_C)])]}]}]
        r = R.build_roster(osw, [], "lead", tab_pane_fraction, config_dir_fn={101: "/p/blog/.config"}.get)
        self.assertEqual(r["sessions"]["z"]["config_dir"], "/p/blog/.config")

    def test_carry_over_keeps_config_dir(self):
        old = built()
        old["sessions"]["a"]["config_dir"] = "/p/blog/.config"
        old["sessions"]["c"]["config_dir"] = "/p/dear/.config"
        new = built()
        new["sessions"]["a"].update(session_id=None, state="shell")  # /exit してシェルに戻った
        new["sessions"]["c"].pop("config_dir", None)                # 同じ会話だが置き場が読めなかった
        got = R.carry_over(new, old, 200.0, 3600)["sessions"]
        self.assertEqual((got["a"]["session_id"], got["a"]["config_dir"]), (old["sessions"]["a"]["session_id"], "/p/blog/.config"))
        self.assertEqual(got["c"]["config_dir"], "/p/dear/.config")
        self.assertIn("config_dir", R.SIG_KEYS)  # 置き場が変われば世代を回す


class RosterClaudeConfig(unittest.TestCase):
    def test_bad_shapes_rejected(self):
        from config import load_roster_config
        with tempfile.TemporaryDirectory() as t:
            path = Path(t) / "config.json"
            good = {"/p/blog": "~/bin/claude-bypass"}
            path.write_text(json.dumps({"roster": {"claude": good}}))
            self.assertEqual(load_roster_config({}, path)["claude"], good)
            for bad in ({"/p": "~/bin/wrap --flag"}, {"/p": ""}, {"/p": "/bin/x\nlaunch"}, {"/p\n": "/bin/x"},
                        {"/p": 1}, ["/p"]):
                path.write_text(json.dumps({"roster": {"claude": bad}}))
                with self.assertRaises(ValueError, msg=bad):
                    load_roster_config({}, path)


class ConfigDirBin(unittest.TestCase):
    """bin/claude-roster の置き場の読み方（config_dir_of・ほかの置き場の sessions と会話の記録）。"""

    def setUp(self):
        import importlib.machinery as m
        import importlib.util as u
        from unittest import mock
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        (self.d / "home/.claude").mkdir(parents=True)
        self.proj = self.d / "proj/.config"
        (self.proj / "sessions").mkdir(parents=True)
        (self.proj / "projects/-proj").mkdir(parents=True)
        env = {"HOME": str(self.d / "home"), "CLAUDE_CONFIG_DIR": str(self.proj),  # 自分は direnv の効いたシェルから
               "CLAUDE_SESSIONS_DIR": str(self.d / "none/sessions"), "CLAUDE_PROJECTS_DIR": str(self.d / "none/projects"),
               "PATH": os.environ.get("PATH", "/usr/bin:/bin")}
        self.patch = mock.patch.dict(os.environ, env, clear=True)
        self.patch.start()
        loader = m.SourceFileLoader("claude_roster_bin", str(ROOT / "bin/claude-roster"))
        self.b = u.module_from_spec(u.spec_from_loader("claude_roster_bin", loader))
        loader.exec_module(self.b)
        # proc はほかのテストと共有のモジュール。差し替えたまま残すと、このあと同じプロセスで流れるテストが落ちる
        self.addCleanup(setattr, self.b.proc, "environ", self.b.proc.environ)

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def test_config_dir_of_compares_with_default_home(self):
        envs = {1: {"CLAUDE_CONFIG_DIR": str(self.proj)}, 2: {"CLAUDE_CONFIG_DIR": str(self.d / "home/.claude")}, 3: {}}
        self.b.proc.environ = envs.get
        # claude-roster 自身の CLAUDE_CONFIG_DIR と同じでも、既定（~/.claude）でなければ記録する
        self.assertEqual(self.b.config_dir_of(1), str(self.proj))
        self.assertIsNone(self.b.config_dir_of(2))
        self.assertIsNone(self.b.config_dir_of(3))
        self.assertIsNone(self.b.config_dir_of(None))

    def test_relative_and_bad_config_dir(self):
        # direnv の export CLAUDE_CONFIG_DIR=.config（相対パス）: そのプロセスの cwd から広げて、名簿として読める形で残す
        envs = {12: {"CLAUDE_CONFIG_DIR": ".config"}, 13: {"CLAUDE_CONFIG_DIR": "/p/x\nlaunch evil"},
                14: {"CLAUDE_CONFIG_DIR": ".config"}}
        self.b.proc.environ = envs.get
        osw = [{"tabs": [{"title": "t", "windows": [
            win(1, "x", [proc(12, "claude", "--resume", SID_A, cwd="/p/blog")]),
            win(2, "y", [proc(13, "claude", "--resume", SID_B, cwd="/p/dear")])]}]}]
        self.b.note_pane_config_dirs(osw)
        r = R.build_roster(osw, [], "lead", tab_pane_fraction, config_dir_fn=self.b.config_dir_of)
        self.assertEqual(r["sessions"]["x"]["config_dir"], "/p/blog/.config")
        self.assertNotIn("config_dir", r["sessions"]["y"])  # 制御文字の入った値は記録しない
        self.assertIn("/p/blog/.config", self.b.config_dirs())
        R.check_roster(json.loads(json.dumps(r)))           # 名簿として読める（次の保存で退けられない）
        self.assertIsNone(self.b.config_dir_of(14))         # cwd が分からない相対パスは記録しない

    def test_reads_sessions_and_transcript_of_noted_dir(self):
        pid = os.getpid()
        st = self.b.start_time(pid)
        (self.proj / "sessions" / f"{pid}.json").write_text(json.dumps(
            {"pid": pid, "sessionId": SID_A, "procStart": st if isinstance(st, str) else None, "status": "idle"}))
        (self.proj / "projects/-proj" / f"{SID_A}.jsonl").write_text(json.dumps(
            {"type": "assistant", "message": {"model": "claude-opus-5-5", "role": "assistant", "content": []}}) + "\n")
        self.assertEqual(self.b.live_sessions(), [])  # 覚えていない置き場は読まない
        self.assertIsNone(self.b.transcript_model(SID_A))
        self.b.note_config_dirs([str(self.proj)])
        self.assertEqual([s["sessionId"] for s in self.b.live_sessions()], [SID_A])
        self.assertEqual(self.b.transcript_model(SID_A), "claude-opus-5-5")


class SessionFile(unittest.TestCase):
    def roster(self):
        r = built()
        r["sessions"]["lead"]["model"] = "opus"
        r["sessions"]["b"]["model"] = "my model"  # 空白も壊れずに渡る
        return R.check_roster(json.loads(json.dumps(r)))

    def launches(self, text):
        out = {}
        for line in text.splitlines():
            if line.startswith("launch "):
                a = shlex.split(line)
                role = a[a.index("--var") + 1].split("=", 1)[1]
                out[role] = a
        return out

    def test_file_contents(self):
        r = self.roster()
        text = R.session_file(r, ["lead", "a", "b", "c", "d", "e"], "/bin/claude-wait")
        L = self.launches(text)
        self.assertEqual(set(L), {"lead", "a", "b", "c", "d", "e"})
        lead = L["lead"]
        self.assertEqual(lead[lead.index("--cwd") + 1], "/lead")
        self.assertEqual(lead[-3:-1], ["bash", "-lic"])
        self.assertEqual(shlex.split(lead[-1]), ["/bin/claude-wait", "lead", SID_L, "--model", "opus"])
        self.assertEqual(shlex.split(L["b"][-1]), ["/bin/claude-wait", "b", SID_B, "--model", "my model", "--rename"])
        self.assertEqual(L["e"][-2:], ["bash", "-l"])  # ID の無い役はシェルだけ（役の名前と場所は戻す）
        # 統括のタブが先頭で、統括が最初のペイン。standby は題で作る（claude-view が題で探す）
        lines = text.splitlines()
        self.assertEqual(lines[lines.index("new_tab main") + 2].split()[2], "lead")
        self.assertIn("new_tab standby", lines)
        self.assertLess(lines.index("new_tab main"), lines.index("new_tab standby"))
        for bad in ("close", "send-text", "send_text"):
            self.assertNotIn(bad, text)

    def test_main_tab_shape(self):
        lines = R.main_tab_lines("lead", [["a", "b"], ["c"]], self.roster()["sessions"], "w")
        loc = [(shlex.split(x)[2], next((y for y in shlex.split(x) if y.startswith("--location")), None),
                next((y for y in shlex.split(x) if y.startswith("--bias")), None))
               if x.startswith("launch") else x for x in lines]
        self.assertEqual(loc, [
            ("lead", None, None),
            ("a", "--location=vsplit", "--bias=67"),  # 右側 2 列 + 統括 1 列の等分 → 統括 33%
            "focus_matching_window var:role=^a$", ("c", "--location=hsplit", "--bias=50"),
            "focus_matching_window var:role=^a$", ("b", "--location=vsplit", "--bias=50")])

    def test_main_tab_pinned_first(self):
        sess = self.roster()["sessions"]
        lines = R.main_tab_lines("lead", [["a", "b"], ["c"]], sess, "w", pinned=["c"])
        first = [shlex.split(x)[2] for x in lines if x.startswith("launch")]
        self.assertEqual(first[:2], ["lead", "c"])  # 統括のすぐ右 = 1 段目の先頭
        self.assertIn("--bias=75", lines[1])  # c が抜けて 1 段になり、c,a,b の 3 列 + 統括 → 統括 25%
        self.assertEqual(first, ["lead", "c", "a", "b"])
        # left と同じ・名簿に無い pinned は置かない
        self.assertEqual(R.main_tab_lines("lead", [["a"]], sess, "w", pinned=["lead", "ghost"]),
                         R.main_tab_lines("lead", [["a"]], sess, "w"))

    def test_session_file_pinned_from_other_tab(self):
        r = self.roster()
        text = R.session_file(r, ["lead", "a", "b", "c", "d", "e"], "w", pinned=["d"])
        lines = text.splitlines()
        i = lines.index("new_tab main")
        self.assertEqual(shlex.split(lines[i + 3])[2], "d")  # 統括の次 = 1 段目の先頭
        launches = [x for x in lines if x.startswith("launch ") and "role=d" in shlex.split(x)]
        self.assertEqual(len(launches), 1, text)  # 元のタブ（standby）には開かない（二重に開かない）
        # 開かない pinned は置かない
        self.assertNotIn("role=d", R.session_file(r, ["lead", "a"], "w", pinned=["d"]))
        self.assertEqual(R.target_tab(r, "d", ["d"]), R.STANDBY)

    def test_only_launched_roles_and_missing_rows(self):
        r = self.roster()
        text = R.session_file(r, ["lead", "c", "d"], "w")
        self.assertEqual(set(self.launches(text)), {"lead", "c", "d"})
        self.assertIsNone(R.session_file(r, [], "w"))

    def test_without_left(self):
        text = R.session_file(self.roster(), ["a", "d"], "w")
        self.assertNotIn("new_tab main", text)
        self.assertEqual(set(self.launches(text)), {"a", "d"})  # 統括のタブにいた a も standby に開く

    def test_rows_spec_and_filter(self):
        self.assertEqual(R.rows_spec([["a", "b"], ["c"]]), "a,b/c")
        self.assertEqual(R.rows_spec([]), "")
        self.assertEqual(R.filter_rows([["a", "b"], ["c"]], {"b", "c"}), [["b"], ["c"]])
        self.assertEqual(R.filter_rows([["a"], ["c"]], {"c"}), [["c"]])
        self.assertEqual(R.filter_rows(None, {"c"}), [])


class Plan(unittest.TestCase):
    def roster(self):
        return R.check_roster(json.loads(json.dumps(built())))

    def test_only_missing(self):
        launch, skipped = R.plan_restore(self.roster(), {"lead", "a", "d"}, {})
        self.assertEqual((launch, skipped), (["b", "c", "e"], []))

    def test_busy_ids_are_not_opened_twice(self):
        launch, skipped = R.plan_restore(self.roster(), {"lead"}, {SID_A: "いま動いている (pid 5)", SID_D: "claude-wait が待っている"})
        self.assertNotIn("a", launch)
        self.assertNotIn("d", launch)
        self.assertEqual([r for r, _ in skipped], ["a", "d"])
        self.assertIn("二重に開かない", skipped[0][1])

    def test_nothing_present(self):
        launch, _ = R.plan_restore(self.roster(), set(), {})
        self.assertEqual(launch, ["lead", "a", "b", "c", "d", "e"])

    def test_absent_and_named(self):
        r = self.roster()
        r["sessions"]["c"]["absent_since"] = 50.0
        launch, skipped = R.plan_restore(r, {"lead"}, {})
        self.assertNotIn("c", launch)
        self.assertEqual(skipped[0][0], "c")
        self.assertIn("c", R.plan_restore(r, {"lead"}, {}, include_absent=True)[0])
        self.assertEqual(R.plan_restore(r, {"lead"}, {}, only=["c"])[0], ["c"])
        self.assertEqual(R.plan_restore(r, {"lead", "c"}, {}, only=["c"])[0], [])  # いれば開かない
        with self.assertRaises(ValueError):
            R.plan_restore(r, set(), {}, only=["nobody"])

    def test_launch_args(self):
        r = self.roster()
        self.assertEqual(R.target_tab(r, "a"), "standby")  # 統括のタブの役は standby に足して claude-view で出す
        self.assertEqual(R.target_tab(r, "e"), "standby")
        a = R.launch_args("a", r["sessions"]["a"], "w", "standby", "id:2")
        self.assertEqual(a[:2], ["launch", "--keep-focus"])  # 入力先を動かさない
        self.assertEqual(a[a.index("--match") + 1], "id:2")
        self.assertIn("--type=window", a)
        self.assertEqual(a[a.index("--cwd") + 1], "/a")
        b = R.launch_args("a", r["sessions"]["a"], "w", "new tab", None)
        self.assertIn("--type=tab", b)
        self.assertEqual(b[b.index("--tab-title") + 1], "new tab")
        self.assertNotIn("--match", b)

    def test_tab_matches_ignores_mark(self):
        # claude-state が題に「● 」を付けたタブも、印を外した題で見つけて id で当てる
        osw = [{"tabs": [{"id": 1, "title": "main"}, {"id": 2, "title": R.MARK + "standby"},
                         {"id": 3, "title": R.MARK + R.MARK + "dev"}]}]
        m = R.tab_matches(osw)
        self.assertEqual(m, {"main": "id:1", "standby": "id:2", "dev": "id:3"})
        a = R.launch_args("a", {"cwd": "/a"}, "w", "standby", m.get("standby"))
        self.assertNotIn("--type=tab", a)
        self.assertEqual(a[a.index("--match") + 1], "id:2")

    def test_tab_matches_plain_and_duplicates(self):
        # 印の無い題はそのまま。同じ題が複数なら印の無いタブ、その中では ls の順で最初（OS の窓をまたいでも）
        osw = [{"tabs": [{"id": 4, "title": R.MARK + "standby"}, {"id": 5, "title": "dev"}]},
               {"tabs": [{"id": 6, "title": "standby"}, {"id": 7, "title": "standby"}, {"id": 8, "title": "dev"}]}]
        self.assertEqual(R.tab_matches(osw), {"standby": "id:6", "dev": "id:5"})
        osw2 = [{"tabs": [{"id": 4, "title": R.MARK + "standby"}, {"id": 9, "title": R.MARK + "standby"}]}]
        self.assertEqual(R.tab_matches(osw2), {"standby": "id:4"})
        # 空・None・id の無いタブ
        self.assertEqual(R.tab_matches(None), {})
        self.assertEqual(R.tab_matches([]), {})
        self.assertEqual(R.tab_matches([{"tabs": [{"title": "x"}, {"id": 1, "title": None}]}]), {"": "id:1"})
        self.assertNotIn("standby", R.tab_matches([{"tabs": [{"id": 1, "title": "main"}]}]))

    def test_launched_tab_match(self):
        # 開いたタブへ続けて足すときは、kitten @ launch が出した新しいペインの id でそのタブに当てる
        self.assertEqual(R.launched_tab_match("17\n", "dev"), "window_id:17")
        self.assertEqual(R.launched_tab_match("", "a.b"), "title:^a\\.b$")
        self.assertEqual(R.launched_tab_match(None, "dev"), "title:^dev$")

    def test_check_roster(self):
        r = self.roster()
        r["sessions"]["e"]["session_id"] = SID_A
        with self.assertRaises(ValueError):
            R.check_roster(r)  # 同じ ID を 2 人に持たせない
        for bad in ({}, {"version": 99}, {"version": 1, "sessions": [], "tabs": []},
                    {"version": 1, "sessions": {"x": {}}, "tabs": [{"roles": ["y"]}]},
                    {"version": 1, "sessions": {"x": {"session_id": "nope"}}, "tabs": []},
                    {"version": 1, "sessions": {"a,b": {}}, "tabs": []}):
            with self.assertRaises(ValueError):
                R.check_roster(bad)


class Carry(unittest.TestCase):
    def test_shell_pane_keeps_previous_id(self):
        old = built()
        old["sessions"]["e"].update(session_id=SID_C.replace("4", "6"), model="opus", name="e")
        new = R.carry_over(built(), old, 200.0, 3600)
        self.assertEqual(new["sessions"]["e"]["session_id"], old["sessions"]["e"]["session_id"])
        self.assertTrue(new["sessions"]["e"]["carried"])

    def test_absent_kept_then_dropped(self):
        old = built()
        cur = R.build_roster([{"tabs": [t for t in fake_ls()[0]["tabs"] if t["title"] == "main"]}], fake_sessions(),
                             "lead", tab_pane_fraction, now=200.0)
        new = R.carry_over(cur, old, 200.0, 3600)
        self.assertEqual(new["sessions"]["d"]["absent_since"], 200.0)
        self.assertIn("d", next(t for t in new["tabs"] if t["title"] == "standby")["roles"])
        R.check_roster(json.loads(json.dumps(new)))
        later = R.carry_over(cur, new, 200.0 + 3599, 3600)
        self.assertEqual(later["sessions"]["d"]["absent_since"], 200.0)  # 消えた時刻は最初のまま
        gone = R.carry_over(cur, new, 200.0 + 3601, 3600)
        self.assertNotIn("d", gone["sessions"])
        self.assertNotIn("d", R.carry_over(cur, old, 200.0, 3600, drop_absent=True)["sessions"])  # 手の save はいまが正

    def test_no_old(self):
        self.assertEqual(R.carry_over(built(), None, 1, 1), built())

    def mid_rearrange_ls(self, work_roles=("e",), keep_main=True):
        """claude-view equalize --window の途中: standby の役の一部が作業用のタブ（view.WORK_TAB）にいる。"""
        data = fake_ls()
        tabs = data[0]["tabs"]
        standby = next(t for t in tabs if t["title"] == "standby")
        moved = [w for w in standby["windows"] if (w["user_vars"] or {}).get("role") in work_roles]
        standby["windows"] = [w for w in standby["windows"] if w not in moved]
        tabs.append({"id": 3, "title": "● " + WORK_TAB, "windows": moved, "groups": [],
                     "layout_state": {"class": "Splits", "pairs": {"one": moved[0]["id"]}}})
        if not keep_main:
            tabs.remove(next(t for t in tabs if t["title"] == "main"))
        return data

    def test_work_tab_not_written_and_roles_keep_old_place(self):
        old = built()
        old_standby = next(t for t in old["tabs"] if t["title"] == "standby")
        old_standby["roles"] = ["e", "d"]  # 前の名簿の順（いまの kitty の並びと違う）
        cur = R.build_roster(self.mid_rearrange_ls(), fake_sessions(), "lead", tab_pane_fraction, now=200.0)
        self.assertIn(WORK_TAB, [t["title"] for t in cur["tabs"]])  # 前提: 読んだままなら作業用のタブが載る
        new = R.carry_over(cur, old, 200.0, 3600)
        self.assertNotIn(WORK_TAB, [t["title"] for t in new["tabs"]])
        self.assertEqual(next(t for t in new["tabs"] if t["title"] == "standby")["roles"], ["e", "d"])
        self.assertEqual(new["sessions"]["e"]["tab"], "standby")
        self.assertNotIn("absent_since", new["sessions"]["e"])
        main = next(t for t in new["tabs"] if "rows" in t)
        self.assertEqual(main["rows"], old["tabs"][0]["rows"])  # 統括のタブは触らない
        R.check_roster(json.loads(json.dumps(new)))

    def test_work_tab_role_from_lead_tab_keeps_saved_rows(self):
        # 統括のタブにいた役が作業用のタブにいる瞬間（ふつうは起きないが）: 段組みは前の名簿の値のまま
        old = built()
        data = fake_ls()
        main = next(t for t in data[0]["tabs"] if t["title"] == "main")
        c = next(w for w in main["windows"] if (w["user_vars"] or {}).get("role") == "c")
        main["windows"].remove(c)
        main["layout_state"]["pairs"] = {"bias": 0.5, "one": 1, "two": {"one": 2, "two": 3}}
        main["groups"] = [g for g in main["groups"] if g["id"] != 4]
        data[0]["tabs"].append({"id": 3, "title": WORK_TAB, "windows": [c], "groups": [],
                                "layout_state": {"class": "Splits", "pairs": {"one": 4}}})
        cur = R.build_roster(data, fake_sessions(), "lead", tab_pane_fraction, now=200.0)
        new = R.carry_over(cur, old, 200.0, 3600)
        main_new = next(t for t in new["tabs"] if "rows" in t)
        self.assertEqual(main_new["rows"], old["tabs"][0]["rows"])
        self.assertIn("c", main_new["roles"])
        self.assertNotIn("rows_unread", main_new)
        self.assertNotIn(WORK_TAB, [t["title"] for t in new["tabs"]])

    def test_work_tab_roles_return_to_side_tab_by_old_title(self):
        # standby でない脇のタブ「foo」にいた d・e が作業用のタブにいる: 名簿では foo に、前の名簿の順で戻す
        old = built()
        st_old = next(t for t in old["tabs"] if t["title"] == "standby")
        old["tabs"].remove(st_old)
        old["tabs"].append({"title": "foo", "roles": ["e", "d"]})
        for r in ("d", "e"):
            old["sessions"][r]["tab"] = "foo"
        data = self.mid_rearrange_ls(("d", "e"))
        standby = next(t for t in data[0]["tabs"] if t["title"] == "standby")
        data[0]["tabs"].remove(standby)
        cur = R.build_roster(data, fake_sessions(), "lead", tab_pane_fraction, now=200.0)
        new = R.carry_over(cur, old, 200.0, 3600)
        titles = [t["title"] for t in new["tabs"]]
        self.assertNotIn(WORK_TAB, titles)
        self.assertNotIn("standby", titles)
        self.assertEqual(next(t for t in new["tabs"] if t["title"] == "foo")["roles"], ["e", "d"])
        self.assertEqual((new["sessions"]["d"]["tab"], new["sessions"]["e"]["tab"]), ("foo", "foo"))
        R.check_roster(json.loads(json.dumps(new)))

    def test_work_tab_without_old_goes_to_standby(self):
        cur = R.build_roster(self.mid_rearrange_ls(("d", "e")), fake_sessions(), "lead", tab_pane_fraction, now=1.0)
        new = R.carry_over(cur, None, 1.0, 3600)
        self.assertNotIn(WORK_TAB, [t["title"] for t in new["tabs"]])
        self.assertEqual(sorted(next(t for t in new["tabs"] if t["title"] == "standby")["roles"]), ["d", "e"])
        self.assertEqual(new["sessions"]["d"]["tab"], "standby")
        self.assertIsNot(new["sessions"], cur["sessions"])  # 読んだ名簿は書き換えない
        self.assertEqual(cur["sessions"]["d"]["tab"], WORK_TAB)

    def test_signature_ignores_volatile(self):
        a, b = built(), built()
        b["saved_at"] = 999
        b["sessions"]["a"].update(status="idle", pid=1, window_id=77, state="shell")
        self.assertEqual(R.signature(a), R.signature(b))
        b["sessions"]["a"]["session_id"] = SID_C
        self.assertNotEqual(R.signature(a), R.signature(b))


# 待受中の記録の形（lib/state.py）。セッションが付けた待ち（claude-state waiting、tag なし）で、本体もサブエージェントも止まっている
ASKED = {"state": "waiting", "waits": {"manual": {"kind": "manual", "agent": None, "at": 1}}, "main": False, "agents": {}}
PENDING = {"items": ["色は A・B のどちらにしますか"], "at": 1, "stale": False}


def asked(**kw):
    return json.loads(json.dumps(dict(ASKED, **kw)))


class WaitRefusal(unittest.TestCase):
    """待受中（claude-state の waiting）のうち、同じ会話を開き直してよいもの（restart・fork・reboot で共通）。"""

    def test_idle_words_and_working(self):
        for w in ("", "idle", "done"):
            self.assertIsNone(R.wait_refusal(w, None), w)
        self.assertIn("claude-state=working", R.wait_refusal("working", asked()))

    def test_plain_question_and_pending_pass(self):
        self.assertIsNone(R.wait_refusal("waiting", asked()))
        self.assertIsNone(R.wait_refusal("waiting", asked(waits={}, pending=PENDING)))  # 判断待ちだけ
        self.assertIsNone(R.wait_refusal("waiting", asked(pending=PENDING)))
        self.assertIsNone(R.wait_refusal("waiting", asked(agents={"ag1": {"end": 5}})))  # 終わったサブエージェント
        # 前の版の記録（state と reason だけ）は、本体が動いていないか分からないので断る（normalize が main を真にする）
        self.assertIn("本体か", R.wait_refusal("waiting", {"state": "waiting", "reason": "manual"}))

    def test_running_or_unknown_refused(self):
        self.assertIn("本体か背景のサブエージェントが動いている", R.wait_refusal("waiting", asked(main=True)))
        self.assertIn("本体か背景のサブエージェントが動いている",
                      R.wait_refusal("waiting", asked(agents={"ag1": {"start": 1, "end": None}})))
        self.assertIn("記録が読めず", R.wait_refusal("waiting", None))

    def test_kinds_that_stay_refused(self):
        login = {"kind": "manual", "agent": None, "at": 1, "hold": True, "expires": 9e9}
        self.assertIn("名前つきの待ち（login）", R.wait_refusal("waiting", asked(waits={"manual:login": login})))
        self.assertIn("名前つきの待ち（deploy）",
                      R.wait_refusal("waiting", asked(waits={"manual:deploy": {"kind": "manual", "at": 1}})))
        # 名前の無い待ちと一緒でも、ほかの種類が 1 つあれば断る
        both = asked(waits={"manual": ASKED["waits"]["manual"], "manual:login": login})
        self.assertIn("login", R.wait_refusal("waiting", both))
        self.assertIn("AskUserQuestion", R.wait_refusal("waiting", asked(waits={"ask:t1": {"kind": "ask", "at": 1}})))
        perm = {"perm:main:abc": {"kind": "permission", "agent": None, "at": 1, "tool": "Bash"}}
        self.assertIn("許可の確認", R.wait_refusal("waiting", asked(waits=perm)))
        note = {"note:elicitation_dialog:main": {"kind": "notify", "agent": None, "at": 1}}
        self.assertIn("許可の確認か入力の求め", R.wait_refusal("waiting", asked(waits=note)))
        self.assertIn("分からない待ち（zzz）", R.wait_refusal("waiting", asked(waits={"x": {"kind": "zzz"}})))
        self.assertIn("claude-relay", R.wait_refusal("waiting", asked(waits={}, relay={"at": 1})))
        # 名前の無い待ちの鍵でも、印（hold）なら断る（期限つきでツールが外す印）
        self.assertIn("名前つきの待ち",
                      R.wait_refusal("waiting", asked(waits={"manual": dict(ASKED["waits"]["manual"], hold=True)})))

    def test_wait_mark_lost(self):
        self.assertTrue(R.wait_mark_lost(asked()))
        self.assertFalse(R.wait_mark_lost(asked(pending=PENDING)))  # 判断待ちが戻るので、待受中の色も戻る
        self.assertTrue(R.wait_mark_lost(asked(pending=dict(PENDING, stale=True))))  # 決め直し待ちは待受中に数えない
        self.assertFalse(R.wait_mark_lost(asked(waits={}, pending=PENDING)))
        self.assertFalse(R.wait_mark_lost(None))
        self.assertFalse(R.wait_mark_lost({"state": "idle"}))


class Restart(unittest.TestCase):
    def pane(self, **kw):
        p = {"state": "running", "session_id": SID_A, "front_pid": 12, "waiter_pid": 101}
        p.update(kw)
        return p

    def test_refusals(self):
        sj = {"status": "idle", "pid": 12, "sessionId": SID_A}
        w = {"pid": 101}
        ok = R.restart_refusal("a", self.pane(), sj, "idle", w)
        self.assertIsNone(ok)
        self.assertIsNone(R.restart_refusal("a", self.pane(), sj, "done", w))
        self.assertIsNone(R.restart_refusal("a", self.pane(), sj, "", w))
        self.assertIn("idle でない", R.restart_refusal("a", self.pane(), dict(sj, status="busy"), "idle", w))
        self.assertIn("idle でない", R.restart_refusal("a", self.pane(), dict(sj, status=None), "idle", w))
        # status=shell は背景のシェルが残っている形。status で元を見られると添える
        self.assertIn("claude-roster status", R.restart_refusal("a", self.pane(), dict(sj, status="shell"), "idle", w))
        self.assertNotIn("claude-roster status", R.restart_refusal("a", self.pane(), dict(sj, status="busy"), "idle", w))
        self.assertIn("claude-state=working", R.restart_refusal("a", self.pane(), sj, "working", w))
        self.assertIn("claude-state=waiting", R.restart_refusal("a", self.pane(), sj, "waiting", w))  # 記録が無い
        # 待受中（ふつうの問いの待ち・判断待ち）は、本体が idle なら通す。working・status が idle でないときは断る
        self.assertIsNone(R.restart_refusal("a", self.pane(), sj, "waiting", w, state_rec=asked()))
        self.assertIsNone(R.restart_refusal("a", self.pane(), sj, "waiting", w, state_rec=asked(waits={}, pending=PENDING)))
        self.assertIn("status=busy", R.restart_refusal("a", self.pane(), dict(sj, status="busy"), "waiting", w,
                                                       state_rec=asked()))
        self.assertIn("status=waiting", R.restart_refusal("a", self.pane(), dict(sj, status="waiting"), "waiting", w,
                                                          state_rec=asked()))
        self.assertIn("claude-state=working", R.restart_refusal("a", self.pane(), sj, "working", w, state_rec=asked()))
        self.assertIn("サブエージェント", R.restart_refusal("a", self.pane(), sj, "waiting", w, state_rec=asked(main=True)))
        login = {"manual:login": {"kind": "manual", "at": 1, "hold": True, "expires": 9e9}}
        self.assertIn("login", R.restart_refusal("a", self.pane(), sj, "waiting", w, state_rec=asked(waits=login)))
        perm = {"perm:main:abc": {"kind": "permission", "at": 1}}
        self.assertIn("許可の確認", R.restart_refusal("a", self.pane(), sj, "waiting", w, state_rec=asked(waits=perm)))
        # 待受中でも、claude-wait から開かれていなければ断る（ほかの確認は変わらない）
        self.assertIn("claude-wait", R.restart_refusal("a", self.pane(), sj, "waiting", None, state_rec=asked()))
        self.assertIn("claude-wait", R.restart_refusal("a", self.pane(), sj, "idle", None))
        self.assertIn("claude-wait", R.restart_refusal("a", self.pane(), sj, "idle", {"pid": 5}))
        self.assertIn("claude-wait", R.restart_refusal("a", self.pane(waiter_pid=None), sj, "idle", w))
        self.assertIn("ペインが kitty に無い", R.restart_refusal("a", None, sj, "idle", w))
        self.assertIn("動いていない", R.restart_refusal("a", self.pane(state="waiting"), sj, "idle", w))
        self.assertIn("見つからない", R.restart_refusal("a", self.pane(), None, "idle", w))

    def test_stop_target(self):
        sj = {"pid": 12, "sessionId": SID_A, "kind": "interactive"}
        self.assertEqual(R.stop_target(self.pane(), sj, [sj]), 12)
        bg = {"pid": 900, "sessionId": SID_A, "kind": "bg"}
        self.assertIsNone(R.stop_target(self.pane(), bg, [bg]))  # 既定では背景セッションは止めない
        self.assertEqual(R.stop_target(self.pane(), bg, [bg], allow_bg=True), 900)  # 前面でなく daemon の中の host
        other = {"pid": 900, "sessionId": SID_B, "kind": "bg"}
        self.assertIsNone(R.stop_target(self.pane(), bg, [bg, other], allow_bg=True))  # 共有の pid は止めない
        self.assertIsNone(R.stop_target(self.pane(), {"kind": "bg", "sessionId": SID_A}, [], allow_bg=True))

    def test_parked_record(self):
        # 背景に移った会話: 前面（古い ID、parkedJobId）と、同じ jobId の背景の記録（新しい ID）の組
        front = {"pid": 12, "sessionId": SID_A, "kind": "interactive", "status": "idle", "parkedJobId": JOB}
        bg = {"pid": 900, "sessionId": SID_N, "kind": "bg", "status": "busy", "jobId": JOB}
        other = {"pid": 15, "sessionId": SID_C, "kind": "interactive", "status": "idle"}
        self.assertIs(R.parked_record(self.pane(), front, [front, bg, other]), bg)
        # bg が死んでいる（生きている記録に無い）・parkedJobId だけ・parkedJobId が無い: ふつうのペイン
        self.assertIsNone(R.parked_record(self.pane(), front, [front, other]))
        self.assertIsNone(R.parked_record(self.pane(), dict(front, parkedJobId=None), [front, bg]))
        # 別の jobId の bg とは組にしない。前面がペインの前面の pid の記録でなければ組にしない
        self.assertIsNone(R.parked_record(self.pane(), front, [front, dict(bg, jobId="cccccccc")]))
        self.assertIsNone(R.parked_record(self.pane(front_pid=13), front, [front, bg]))
        # あいまい（同じ jobId の bg が 2 つ・同じ parkedJobId の対話が 2 つ）・bg が前面と同じ ID・形の違う ID
        self.assertIsNone(R.parked_record(self.pane(), front, [front, bg, dict(bg, pid=901, sessionId=SID_D)]))
        self.assertIsNone(R.parked_record(self.pane(), front, [front, bg, dict(other, parkedJobId=JOB)]))
        self.assertIsNone(R.parked_record(self.pane(), front, [front, dict(bg, sessionId=SID_A)]))
        self.assertIsNone(R.parked_record(self.pane(), front, [front, dict(bg, sessionId="x y")]))
        self.assertIsNone(R.parked_record(self.pane(), front, [front, dict(bg, pid=None)]))
        # 前面が kind=bg・JSON が無い・ペインが無い・形の崩れた記録
        self.assertIsNone(R.parked_record(self.pane(), dict(front, kind="bg"), [front, bg]))
        self.assertIsNone(R.parked_record(self.pane(), None, [bg]))
        self.assertIsNone(R.parked_record(None, front, [front, bg]))
        self.assertIs(R.parked_record(self.pane(), front, [front, bg, {"kind": "bg", "jobId": ["x"]}]), bg)

    def test_parked_helpers(self):
        self.assertEqual(R.parked_stop_argv("claude", {"jobId": JOB}), ["claude", "stop", JOB])
        for bad in ({}, {"jobId": None}, {"jobId": "-rf"}, {"jobId": "a b"}, {"jobId": ["x"]}, None, {"jobId": JOB + "\n"}):
            self.assertIsNone(R.parked_stop_argv("claude", bad), bad)
        front = {"status": "idle", "sessionId": SID_A, "parkedJobId": JOB, "kind": "interactive"}
        self.assertIsNone(R.parked_front_refusal("a", front, ""))
        self.assertIsNone(R.parked_front_refusal("a", front, "done"))
        self.assertIn("status=busy", R.parked_front_refusal("a", dict(front, status="busy"), ""))
        self.assertIn("status=None", R.parked_front_refusal("a", None, ""))
        self.assertIn("claude-state=waiting", R.parked_front_refusal("a", front, "waiting"))
        self.assertIsNone(R.parked_front_refusal("a", front, "waiting", asked()))
        self.assertIn("サブエージェント", R.parked_front_refusal("a", front, "waiting", asked(main=True)))
        self.assertIn("status=busy", R.parked_front_refusal("a", dict(front, status="busy"), "waiting", asked()))
        self.assertTrue(R.parked_front_same(front, dict(front, status="busy")))
        self.assertFalse(R.parked_front_same(front, dict(front, sessionId=SID_N)))
        self.assertFalse(R.parked_front_same(front, dict(front, parkedJobId=None)))
        self.assertFalse(R.parked_front_same(front, None))
        recs = [{"pid": 900, "sessionId": SID_N, "kind": "bg"}, {"pid": 12, "sessionId": SID_N, "kind": "interactive"},
                {"pid": 30, "sessionId": SID_N, "kind": "interactive"}]
        self.assertEqual(R.reopened_record(recs, SID_N, {900, 12})["pid"], 30)
        self.assertIsNone(R.reopened_record(recs[:2], SID_N, {12}))  # kind=bg は数えない
        self.assertIsNone(R.reopened_record(recs, SID_A, set()))
        self.assertIsNone(R.reopened_note("a", {"name": "a"}, True))
        self.assertIsNone(R.reopened_note("a", {}, True))
        self.assertEqual(R.reopened_note("a", {"name": "a-f9"}, True), "名前が a-f9 になった。/rename a を")
        self.assertEqual(R.reopened_note("a", {"name": "a"}, False), "/rename a が要るかもしれない")

    def test_parked_plan_lines(self):
        bg = {"pid": 900, "sessionId": SID_N, "kind": "bg", "jobId": JOB}
        lines = R.parked_plan_lines("a", SID_A, bg, 900, 12, "/w", None)
        self.assertEqual(len(lines), 2)
        self.assertIn("背景に移った会話（前面は aaaaaaaa、続きは bbbbbbbb）", lines[0])
        self.assertIn("bbbbbbbb を /w / モデル 既定 で", lines[0])
        self.assertIn(f"pid 900。claude stop {JOB}", lines[1])
        self.assertIn("pid 12", lines[1])
        self.assertLess(lines[1].index("pid 900"), lines[1].index("pid 12"))  # host が先

    def test_read_next(self):
        good = json.dumps(R.next_payload(42, SID_A, SID_A, "/x", "opus", 1000.0))
        self.assertEqual(R.read_next(good, 42, SID_A, 1010.0), {"session_id": SID_A, "cwd": "/x", "model": "opus"})
        # /clear のあと: ファイルは claude-wait の引数の ID 宛て、開くのはいまの ID
        cleared = json.dumps(R.next_payload(42, SID_A, SID_C, None, None, 1000.0))
        self.assertEqual(R.read_next(cleared, 42, SID_A, 1010.0)["session_id"], SID_C)
        self.assertIsNone(R.read_next(json.dumps(dict(json.loads(good), session_id="x")), 42, SID_A, 1010.0))
        self.assertIsNone(R.read_next(good, 43, SID_A, 1010.0))  # 別の claude-wait 宛て
        self.assertIsNone(R.read_next(good, 42, SID_B, 1010.0))
        self.assertIsNone(R.read_next(good, 42, SID_A, 1000.0 + R.NEXT_MAX_AGE + 1))  # 古い
        self.assertIsNone(R.read_next(good, 42, SID_A, 900.0))  # 未来の時刻
        self.assertIsNone(R.read_next("{", 42, SID_A, 1010.0))
        self.assertIsNone(R.read_next(None, 42, SID_A, 1010.0))
        self.assertIsNone(R.read_next(json.dumps(dict(json.loads(good), cwd=3)), 42, SID_A, 1010.0))
        self.assertEqual(R.read_next(json.dumps(R.next_payload(42, SID_A, SID_A, None, None, 1000.0)), 42, SID_A, 1000.0),
                         {"session_id": SID_A, "cwd": None, "model": None})


class Status(unittest.TestCase):
    def test_diff(self):
        saved = built()
        now = json.loads(json.dumps(saved))
        self.assertEqual(R.diff_lines(saved, now), [])
        del now["sessions"]["c"]
        now["sessions"]["a"]["session_id"] = SID_C
        now["sessions"]["b"]["cwd"] = "/elsewhere"
        now["sessions"]["new"] = {"state": "running"}
        now["sessions"]["lead"]["state"] = "shell"
        lines = R.diff_lines(saved, now)
        self.assertTrue(any(x.startswith("c: いない") for x in lines))
        self.assertTrue(any(x.startswith("a: ID が変わった aaaaaaaa → aaaaaaaa") for x in lines))
        self.assertTrue(any(x.startswith("b: 別のフォルダ") for x in lines))
        self.assertTrue(any(x.startswith("new: 名簿に無い") for x in lines))
        self.assertTrue(any(x.startswith("lead: claude が動いていない（shell）") for x in lines))
        self.assertTrue(all(x.split(":")[0] for x in R.diff_lines(saved, None)))


class Sleep(unittest.TestCase):
    def roster(self):
        return R.check_roster(json.loads(json.dumps(built())))

    def slept(self, role="b", now=500.0):
        r = self.roster()
        return R.mark_sleeping(r, role, r["sessions"][role], now)

    def test_mark_sleeping_keeps_entry_and_place(self):
        r = self.slept("b")
        e = r["sessions"]["b"]
        self.assertEqual((e["sleeping"], e["slept_at"], e["state"]), (True, 500.0, "sleeping"))
        self.assertEqual((e["session_id"], e["cwd"], e["name"], e["kind"]), (SID_B, "/b", "bee", "bg"))
        self.assertEqual(e["sleep_place"], {"tab": "main", "row": 0, "col": 1, "alone": False})
        main = r["tabs"][0]
        self.assertEqual(main["rows"], [["a"], ["c"]])  # 段組みからは外す
        self.assertNotIn("b", main["roles"])
        self.assertIn("b", next(t for t in r["tabs"] if t["title"] == "standby")["roles"])
        R.check_roster(json.loads(json.dumps(r)))

    def test_put_back_and_wake_roundtrip(self):
        for role in ("a", "b", "c"):
            with self.subTest(role=role):
                r = R.mark_awake(self.slept(role), role)
                self.assertEqual(r["tabs"][0]["rows"], [["a", "b"], ["c"]])  # 元の位置に戻る（1 人の段も段ごと）
                self.assertIn(role, r["tabs"][0]["roles"])
                self.assertFalse(any(role in t["roles"] for t in r["tabs"][1:]))
                for k in R.SLEEP_KEYS:
                    self.assertNotIn(k, r["sessions"][role])
                R.check_roster(json.loads(json.dumps(r)))
        # 段組みが変わっていても、範囲に収めて戻す
        self.assertEqual(R.put_back([["x"]], "b", {"row": 5, "col": 3}), [["x"], ["b"]])
        self.assertEqual(R.put_back([["x", "y"]], "b", {"row": 0, "col": 9}), [["x", "y", "b"]])
        self.assertEqual(R.put_back([["x"]], "b", {"tab": "standby"}), [["x"]])  # 段組みにいなかった
        self.assertEqual(R.put_back([], "b", {"row": 0, "col": 0, "alone": True}), [["b"]])
        self.assertEqual(R.put_back(None, "b", None), [])
        # 段組みの外のタブで寝かせた役割は、そのタブのまま
        r = R.mark_awake(self.slept("d"), "d")
        self.assertIn("d", next(t for t in r["tabs"] if t["title"] == "standby")["roles"])
        self.assertEqual(R.mark_awake(self.roster(), "nobody")["sessions"].keys(), self.roster()["sessions"].keys())

    def test_carry_keeps_sleeping_on_every_save(self):
        old = self.slept("b")
        cur = R.build_roster([{"tabs": [t for t in fake_ls()[0]["tabs"] if t["title"] == "main"]}], fake_sessions(),
                             "lead", tab_pane_fraction, now=600.0)
        cur["sessions"].pop("b"); cur["tabs"][0]["roles"].remove("b"); cur["tabs"][0]["rows"] = [["a"], ["c"]]
        for kw in ({}, {"drop_absent": True}):
            with self.subTest(**kw):
                new = R.carry_over(cur, old, 600.0 + 10 * 86400, 3600, **kw)  # keep_seconds を大きく過ぎても
                e = new["sessions"]["b"]
                self.assertTrue(e["sleeping"])
                self.assertEqual((e["slept_at"], e["session_id"], e["state"]), (500.0, SID_B, "sleeping"))
                self.assertNotIn("absent_since", e)
                self.assertIn("b", next(t for t in new["tabs"] if t["title"] == "standby")["roles"])
                self.assertEqual(new["tabs"][0]["rows"], [["a"], ["c"]])  # 段組みには入れない
                R.check_roster(json.loads(json.dumps(new)))
                # もう一度保存しても残る
                again = R.carry_over(cur, new, 600.0 + 20 * 86400, 3600, **kw)
                self.assertTrue(again["sessions"]["b"]["sleeping"])
        # 寝ている役割がタブから漏れていても拾う
        lost = json.loads(json.dumps(old))
        for t in lost["tabs"]:
            t["roles"] = [r for r in t["roles"] if r != "b"]
        self.assertTrue(R.carry_over(cur, lost, 600.0, 3600)["sessions"]["b"]["sleeping"])

    def test_carry_drops_sleeping_when_id_reopened_or_pane_back(self):
        old = self.slept("d")
        cur = built()
        cur["sessions"]["e"]["session_id"] = SID_D  # e がいま SID_D を開いている
        cur["sessions"].pop("d"); cur["tabs"][1]["roles"].remove("d")
        self.assertNotIn("d", R.carry_over(cur, old, 600.0, 3600)["sessions"])
        # ペインが戻っていれば（手で開いた）、いまの kitty が正で印は外れる
        back = R.carry_over(built(), old, 600.0, 3600)
        self.assertNotIn("sleeping", back["sessions"]["d"])
        self.assertNotEqual(R.signature(old), R.signature(back))

    def test_plan_restore(self):
        r = self.slept("b")
        launch, skipped = R.plan_restore(r, {"lead"}, {})
        self.assertNotIn("b", launch)
        self.assertIn(("b", "寝かせてある（claude-roster wake か、--include-sleeping か、役割を名指しで開く）"), skipped)
        self.assertNotIn("b", R.plan_restore(r, {"lead"}, {}, include_absent=True)[0])  # absent の指定では開かない
        self.assertIn("b", R.plan_restore(r, {"lead"}, {}, include_sleeping=True)[0])
        self.assertEqual(R.plan_restore(r, {"lead"}, {}, only=["b"])[0], ["b"])
        # 寝ていても、ID がどこかで動いていれば開かない
        self.assertEqual(R.plan_restore(r, {"lead"}, {SID_B: "いま動いている"}, only=["b"])[0], [])

    def test_refusals(self):
        sj = {"status": "idle", "sessionId": SID_A}
        pane = {"state": "running", "session_id": SID_A}
        e = {"session_id": SID_A}
        self.assertIsNone(R.sleep_refusal("a", "lead", [], e, pane, sj, "idle"))
        self.assertIsNone(R.sleep_refusal("a", "lead", [], e, pane, sj, ""))
        self.assertIn("統括", R.sleep_refusal("lead", "lead", [], e, pane, sj, "idle", force=True))
        self.assertIn("常時表示", R.sleep_refusal("a", "lead", ["a"], e, pane, sj, "idle", force=True))
        self.assertIn("idle でない", R.sleep_refusal("a", "lead", [], e, pane, dict(sj, status="busy"), "idle"))
        self.assertIn("claude-state=working", R.sleep_refusal("a", "lead", [], e, pane, sj, "working"))
        # 待受中は断ったまま（ペインを閉じるので、ユーザーへの問いが画面から消える）。--force で省く
        self.assertIn("claude-state=waiting", R.sleep_refusal("a", "lead", [], e, pane, sj, "waiting"))
        self.assertIsNone(R.sleep_refusal("a", "lead", [], e, pane, sj, "waiting", force=True))
        self.assertIsNone(R.sleep_refusal("a", "lead", [], e, pane, dict(sj, status="busy"), "working", force=True))
        self.assertIn("動いていない", R.sleep_refusal("a", "lead", [], e, dict(pane, state="shell"), sj, "", force=True))
        self.assertIn("見つからない", R.sleep_refusal("a", "lead", [], e, pane, None, "", force=True))
        self.assertIn("いない", R.sleep_refusal("a", "lead", [], None, None, None, ""))
        # ペインが無ければ印だけ（ID が無ければ断る。もう寝ていれば断る）
        self.assertIsNone(R.sleep_refusal("a", "lead", [], e, None, None, ""))
        self.assertIn("セッション ID も無い", R.sleep_refusal("a", "lead", [], {"session_id": None}, None, None, ""))
        self.assertIn("もう寝ている", R.sleep_refusal("a", "lead", [], dict(e, sleeping=True), None, None, ""))
        # view.leads（タブごとの統括）: view.left と同じく断る。ただし force で通す（view.left・view.pinned は force でも断る）
        self.assertIn("タブごとの統括（view.leads）", R.sleep_refusal("a", "lead", [], e, pane, sj, "idle", leads=["a"]))
        self.assertIn("タブごとの統括", R.sleep_refusal("a", "lead", [], e, None, None, "", leads=("b", "a")))  # ペインが無くても
        self.assertIsNone(R.sleep_refusal("a", "lead", [], e, pane, sj, "idle", force=True, leads=["a"]))
        self.assertIsNone(R.sleep_refusal("a", "lead", [], e, pane, sj, "idle", leads=["b"]))
        self.assertIsNone(R.sleep_refusal("a", "lead", [], e, pane, sj, "idle", leads=[]))
        self.assertIsNone(R.sleep_refusal("a", "lead", [], e, pane, sj, "idle", leads=None))
        self.assertIn("統括（view.left）", R.sleep_refusal("lead", "lead", [], e, pane, sj, "idle", force=True, leads=["lead"]))
        self.assertIn("常時表示", R.sleep_refusal("a", "lead", ["a"], e, pane, sj, "idle", force=True, leads=["a"]))

    def test_exit_payload(self):
        text = json.dumps(R.exit_payload(42, SID_A, 1000.0))
        self.assertEqual(R.read_next(text, 42, SID_A, 1010.0), {"action": "exit"})
        self.assertIsNone(R.read_next(text, 43, SID_A, 1010.0))  # 別の claude-wait 宛て
        self.assertIsNone(R.read_next(text, 42, SID_A, 1000.0 + R.NEXT_MAX_AGE + 1))  # 古い
        self.assertIsNone(R.read_next(json.dumps(dict(json.loads(text), action="dance")), 42, SID_A, 1010.0))
        # 前の版の read_next（ID の形で断る）でも開き直さないよう、ID は入れない
        self.assertIsNone(json.loads(text)["session_id"])

    def test_pane_closable(self):
        # 前面が読めない・空なら、何が動いているか分からないので閉じない
        self.assertFalse(R.pane_closable(win(1, "a", [])))
        self.assertFalse(R.pane_closable(win(1, "a", None)))
        self.assertFalse(R.pane_closable(None))
        self.assertTrue(R.pane_closable(win(1, "a", [proc(1, "-bash"), proc(2, "/bin/zsh", "-l")])))
        self.assertTrue(R.pane_closable(win(1, "a", [proc(1, "bash", "--login")])))
        self.assertTrue(R.pane_closable(win(1, "a", [proc(1, "bash", "-l", "-c", f"claude-wait a {SID_A}")])))
        self.assertTrue(R.pane_closable(win(1, "a", [proc(1, "bash", "-lic", f"/x/claude-wait a {SID_A}")])))
        self.assertTrue(R.pane_closable(win(1, "a", [proc(1, "bash", "-lic",
                                                         f"/x/claude-wait a {SID_A} --model 'my model' --rename")])))
        # シェルがスクリプトを動かしている途中は閉じない
        self.assertFalse(R.pane_closable(win(1, "a", [proc(1, "bash", "run-claude.sh")])))
        self.assertFalse(R.pane_closable(win(1, "a", [proc(1, "bash", "-l", "run-claude.sh")])))
        self.assertFalse(R.pane_closable(win(1, "a", [proc(1, "bash", "-")])))
        # claude-wait のあとに続きがある形・置換を含む形・-c の後ろに引数がある形は閉じない
        for cmd in (f"claude-wait a {SID_A}; make deploy", f"claude-wait a {SID_A} && echo done",
                    f"claude-wait a {SID_A} | tee log", f"claude-wait a $(cat sid)", f"claude-wait a `cat sid`",
                    f"claude-wait a {SID_A}\nmake deploy", f"claude-wait a {SID_A} &"):
            with self.subTest(cmd=cmd):
                self.assertFalse(R.pane_closable(win(1, "a", [proc(1, "bash", "-lic", cmd)])))
        self.assertFalse(R.pane_closable(win(1, "a", [proc(1, "bash", "-c", f"claude-wait a {SID_A}", "name", "x")])))
        self.assertFalse(R.pane_closable(win(1, "a", [proc(1, "bash", "-c")])))
        self.assertFalse(R.pane_closable(win(1, "a", [proc(1, "bash", "-lic", "make test")])))
        self.assertFalse(R.pane_closable(win(1, "a", [proc(1, "bash", "-c", "'unterminated")])))
        self.assertFalse(R.pane_closable(win(1, "a", [proc(1, "bash"), proc(2, "claude", "--resume", SID_A)])))
        self.assertFalse(R.pane_closable(win(1, "a", [proc(1, "python3", "/x/claude-wait", "a", SID_A)])))
        self.assertFalse(R.pane_closable(win(1, "a", [proc(1, "bash"), proc(2, "vim", "x")])))
        self.assertFalse(R.pane_closable(win(1, "a", [proc(1)])))  # コマンド行が読めないものは閉じない

    def test_single_role_side_tab_returns_to_its_tab(self):
        # 統括のタブ以外で 1 人だけだったタブ（work）の役割は、寝ている間も wake のあとも work に載る
        r = R.check_roster({"version": 1, "saved_at": 1.0, "left": "lead",
                            "tabs": [{"title": "main", "roles": ["lead", "a"], "rows": [["a"]]},
                                     {"title": "work", "roles": ["w"]}, {"title": "standby", "roles": ["s"]}],
                            "sessions": {"lead": {"session_id": SID_L}, "a": {"session_id": SID_A},
                                         "w": {"session_id": SID_B}, "s": {"session_id": SID_C}}})
        r = R.mark_sleeping(r, "w", r["sessions"]["w"], 500.0)
        self.assertEqual(r["sessions"]["w"]["sleep_place"], {"tab": "work"})
        self.assertEqual(next(t for t in r["tabs"] if t["title"] == "work")["roles"], ["w"])
        self.assertNotIn("w", next(t for t in r["tabs"] if t["title"] == "standby")["roles"])
        # ペインと一緒に work のタブが kitty から無くなったあとの保存でも、work の題で残す
        cur = {"version": 1, "saved_at": 600.0, "left": "lead", "sessions": {k: dict(r["sessions"][k]) for k in ("lead", "a", "s")},
               "tabs": [{"title": "main", "roles": ["lead", "a"], "rows": [["a"]]}, {"title": "standby", "roles": ["s"]}]}
        for kw in ({}, {"drop_absent": True}):
            with self.subTest(**kw):
                new = R.carry_over(cur, r, 600.0, 3600, **kw)
                self.assertEqual(next(t for t in new["tabs"] if t["title"] == "work")["roles"], ["w"])
                self.assertEqual(R.target_tab(new, "w"), "work")
                awake = R.mark_awake(new, "w")
                self.assertEqual(R.target_tab(awake, "w"), "work")
                R.check_roster(json.loads(json.dumps(awake)))
        # 統括のタブと同じ題では作らない（standby へ）
        tabs = [{"title": "main", "roles": ["lead"], "rows": []}]
        self.assertEqual(R._side_tab(tabs, "main", create=True)["title"], R.STANDBY)

    def test_bg_front_stoppable(self):
        self.assertTrue(R.bg_front_stoppable("100", "100", 7, None))  # claude-wait がいなくても、同じプロセスなら
        self.assertTrue(R.bg_front_stoppable("100", "100", 7, 7))
        self.assertFalse(R.bg_front_stoppable("100", "200", 7, None))  # pid が別のプロセスに再利用された
        self.assertFalse(R.bg_front_stoppable("100", None, 7, None))  # もう終わった
        self.assertFalse(R.bg_front_stoppable(None, "100", 7, None))  # 止める前に覚えていない
        self.assertFalse(R.bg_front_stoppable("100", "100", 8, 7))  # claude-wait の子でない

    def test_status_line(self):
        r = self.slept("b")
        now = json.loads(json.dumps(built()))
        del now["sessions"]["b"]
        lines = R.diff_lines(r, now)
        self.assertTrue(any(x.startswith("b: 寝ている（") and "wake b" in x for x in lines), lines)
        self.assertFalse(any(x.startswith("b: いない") for x in lines))
        self.assertTrue(any(x.startswith("b: 寝ている印があるが") for x in R.diff_lines(r, built())))
        self.assertIn("いつからか不明", R.sleep_label({}))


class Fork(unittest.TestCase):
    def pane(self, **kw):
        p = {"state": "running", "session_id": SID_A, "front_pid": 12, "waiter_pid": None}
        p.update(kw)
        return p

    def test_refusals(self):
        sj = {"status": "idle", "pid": 12, "sessionId": SID_A}
        e = {"session_id": SID_A, "cwd": "/r/a"}
        ok = lambda **kw: R.fork_refusal(**dict(dict(src="a", new="bhp", entry=e, pane=self.pane(), session_json=sj,
                                                     state_word="idle", taken={"a", "lead"}, busy={}), **kw))
        self.assertIsNone(ok())
        self.assertIsNone(ok(state_word="done"))
        self.assertIsNone(ok(entry=None))  # 名簿に無くても、ペインで idle なら分けられる
        self.assertIsNone(ok(busy={SID_A: "いま動いている"}))  # 動いている元は idle を見る（busy なのは当たり前）
        self.assertIn("idle でない", ok(session_json=dict(sj, status="busy")))
        self.assertIn("claude-roster status", ok(session_json=dict(sj, status="shell")))
        self.assertIn("claude-state=working", ok(state_word="working"))
        # 待受中の元: 本体が idle で、ふつうの問いの待ち・判断待ちなら分けられる（元は止めない）
        self.assertIsNone(ok(state_word="waiting", state_rec=asked()))
        self.assertIsNone(ok(state_word="waiting", state_rec=asked(waits={}, pending=PENDING)))
        self.assertIn("claude-state=waiting", ok(state_word="waiting"))  # 記録が無い
        self.assertIn("サブエージェント", ok(state_word="waiting", state_rec=asked(main=True)))
        self.assertIn("status=busy", ok(session_json=dict(sj, status="busy"), state_word="waiting", state_rec=asked()))
        self.assertIn("AskUserQuestion", ok(state_word="waiting", state_rec=asked(waits={"ask:t": {"kind": "ask", "at": 1}})))
        self.assertIn("login", ok(state_word="waiting",
                                  state_rec=asked(waits={"manual:login": {"kind": "manual", "at": 1, "hold": True}})))
        self.assertIn("見つからない", ok(session_json=None))
        self.assertIn("もう使われている", ok(new="lead"))
        self.assertIn("もう使われている", ok(new="zz", taken={"zz"}))  # 寝ている・名簿だけの役割も taken に入る
        self.assertIn("同じ名前", ok(new="a", taken=set()))
        for bad in ("", "a b", "a/b", "a,b", "-x", "a_b", "ア", "a.b", None):
            self.assertIn("名前が使えない", ok(new=bad), bad)
        self.assertIsNone(ok(new="aom-probe-2"))
        self.assertIn("いない", ok(entry=None, pane=None))
        # ペインが無い（寝ている）・シェルに戻った: 名簿の ID がどこでも開かれていなければ分けられる
        self.assertIsNone(ok(pane=None, session_json=None))
        self.assertIsNone(ok(pane=self.pane(state="shell", session_id=None), session_json=None))
        self.assertIn("ペインが無く", ok(pane=None, busy={SID_A: "いま動いている (pid 1)"}))
        self.assertIn("セッション ID も無い", ok(pane=None, entry={"cwd": "/r/a"}))
        self.assertIn("claude-wait が待っている", ok(pane=self.pane(state="waiting")))

    def test_source_sid(self):
        self.assertEqual(R.fork_source_sid(self.pane(session_id=SID_C), {"session_id": SID_A}), SID_C)  # /clear のあと
        self.assertEqual(R.fork_source_sid(None, {"session_id": SID_A}), SID_A)
        self.assertEqual(R.fork_source_sid(self.pane(state="shell"), {"session_id": SID_B}), SID_B)

    def test_memory_dir(self):
        h = "/h"
        self.assertEqual(R.fork_memory_dir("/h/.claude/projects/mod-keeper/memory", "mod-keeper", "bhp", h),
                         "/h/.claude/projects/bhp/memory")
        self.assertEqual(R.fork_memory_dir("~/.claude/projects/mod-keeper/memory/", "mod-keeper", "bhp", h),
                         "~/.claude/projects/bhp/memory")
        # 想定外の形（共有のメモリ・元の名前が別の位置・空・文字列でない）は新しい置き場
        for v in ("/h/.claude/projects/-home-alice/memory", "/h/mod-keeper/projects/memory/x", "", None, 3,
                  "memory"):
            self.assertEqual(R.fork_memory_dir(v, "mod-keeper", "bhp", h), "/h/.claude/projects/bhp/memory", v)

    def test_settings(self):
        src = {"model": "opus", "autoMemoryDirectory": "/h/.claude/projects/mk/memory",
               "permissions": {"additionalDirectories": ["/h"], "allow": ["Bash"]}, "hooks": {}}
        self.assertEqual(R.fork_settings(src, "mk", "bhp", "opus", "/h"),
                         {"model": "opus", "autoMemoryDirectory": "/h/.claude/projects/bhp/memory",
                          "permissions": {"additionalDirectories": ["/h"]}})
        # 元の settings が無い: 名簿のモデル、既定のメモリ
        self.assertEqual(R.fork_settings(None, "mk", "bhp", "sonnet", "/h"),
                         {"model": "sonnet", "autoMemoryDirectory": "/h/.claude/projects/bhp/memory"})
        self.assertEqual(R.fork_settings({}, "mk", "bhp", None, "/h"), {"autoMemoryDirectory": "/h/.claude/projects/bhp/memory"})
        # model は呼ぶ側が決めたもの（元の settings の model は見ない。settings_model で読むので）
        self.assertEqual(R.fork_settings({"permissions": "x", "model": "z"}, "mk", "bhp", "m", "/h")["model"], "m")
        self.assertNotIn("permissions", R.fork_settings({"permissions": "x"}, "mk", "bhp", None, "/h"))
        # 写したリストは元と別のもの
        out = R.fork_settings(src, "mk", "bhp", None, "/h")
        out["permissions"]["additionalDirectories"].append("/y")
        self.assertEqual(src["permissions"]["additionalDirectories"], ["/h"])

    def test_memory_plan(self):
        comp, src_v = "/h/.claude/projects/bhp/memory", "/h/.claude/projects/mk/memory"
        ex = lambda p: p.replace("~", "/h")
        # settings.json が無い: 元から計算した場所を作る
        self.assertEqual(R.fork_memory_plan(False, None, comp, src_v, "mk", ex), (comp, None))
        # ある: その中身の置き場（~ を広げる）
        self.assertEqual(R.fork_memory_plan(True, {"autoMemoryDirectory": "~/m/bhp"}, comp, src_v, "mk", ex),
                         ("/h/m/bhp", None))
        # 欄が無い・読めない・形が違う: 作らない（元から計算した場所も作らない）
        for existing in ({"model": "x"}, None, {"autoMemoryDirectory": ""}, {"autoMemoryDirectory": 3}, []):
            self.assertEqual(R.fork_memory_plan(True, existing, comp, src_v, "mk", ex), (None, None), existing)
        # 元と同じ置き場: 注意（断らない）
        mem, warn = R.fork_memory_plan(True, {"autoMemoryDirectory": "~/.claude/projects/mk/memory/"}, comp, src_v, "mk", ex)
        self.assertEqual(mem, "/h/.claude/projects/mk/memory/")
        self.assertIn("mk と同じ", warn)
        self.assertIsNone(R.fork_memory_plan(True, {"autoMemoryDirectory": comp}, comp, None, "mk", ex)[1])

    def test_cwd_refusal(self):
        others = [("lead", "/r/lead"), ("a", "/r/a/"), ("s", None), ("t", "")]
        self.assertIsNone(R.fork_cwd_refusal("bhp", "/r/bhp", others))
        self.assertIn("a のフォルダと同じ", R.fork_cwd_refusal("bhp", "/r/a", others))  # 元と同じ（末尾の / はそろえる）
        self.assertIn("lead のフォルダと同じ", R.fork_cwd_refusal("bhp", "/r/x/../lead", others))
        # norm で別名をそろえる（呼ぶ側は realpath）
        alias = lambda p: os.path.normpath(p.replace("/home/", "/var/home/", 1) if p.startswith("/home/") else p)
        self.assertIn("lead", R.fork_cwd_refusal("bhp", "/home/r", [("lead", "/var/home/r")], norm=alias))
        self.assertIsNone(R.fork_cwd_refusal("bhp", "/r/bhp", [("bhp", "/r/bhp")]))  # 自分自身は数えない

    def test_items(self):
        have = {"/r/bhp", "/r/bhp/CLAUDE.md"}
        got = R.fork_items("/r/bhp", "/m/bhp", lambda p: p in have)
        self.assertEqual(got, [("フォルダ", "/r/bhp", "すでにある"), ("設定のフォルダ", "/r/bhp/.claude", "作る"),
                               ("settings.json", "/r/bhp/.claude/settings.json", "作る"), ("メモリのフォルダ", "/m/bhp", "作る"),
                               ("CLAUDE.md", "/r/bhp/CLAUDE.md", "すでにある")])
        self.assertEqual(R.fork_items("/r/x", "/m", lambda p: False)[-1][2], "作らない")  # CLAUDE.md は作らない
        mem = [i for i in R.fork_items("/r/x", None, lambda p: True) if i[0] == "メモリのフォルダ"][0]
        self.assertEqual(mem[2], "作らない")

    def test_command_quotes_prompt(self):
        text = "1 行目 \"二重\" 'single' $HOME `uname` \\n\n2 行目; exit 3 && rm -rf /\n"
        cmd = R.fork_command(SID_A, "bhp", "opus", text, "/c dir", "claude")
        self.assertEqual(cmd[:2], ["bash", "-lic"])
        self.assertTrue(cmd[2].endswith("; exec bash -l"))
        # bash に読ませて、claude に渡る引数がそのままか（偽の claude が引数を書き出す）
        with tempfile.TemporaryDirectory() as t:
            fake = Path(t) / "claude"
            fake.write_text('#!/usr/bin/env python3\nimport json, os, sys\n'
                            'print(json.dumps([os.environ.get("CLAUDE_CONFIG_DIR")] + sys.argv[1:]))\n')
            fake.chmod(0o755)
            line = cmd[2].replace("; exec bash -l", "")
            r = subprocess.run(["bash", "-c", line], capture_output=True, text=True,
                               env=dict(os.environ, PATH=f"{t}:{os.environ['PATH']}"), timeout=10)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(json.loads(r.stdout), ["/c dir", "--resume", SID_A, "--fork-session", "-n", "bhp",
                                                    "--model", "opus", text])
        self.assertEqual(shlex.split(R.fork_command(SID_A, "bhp", None)[2].rsplit(";", 1)[0]),
                         ["claude", "--resume", SID_A, "--fork-session", "-n", "bhp"])

    def test_prompt_refusal(self):
        self.assertIsNone(R.fork_prompt_refusal(None))
        self.assertIsNone(R.fork_prompt_refusal("やあ\n'x'"))
        self.assertIn("空", R.fork_prompt_refusal(""))
        self.assertIn("空", R.fork_prompt_refusal(" \n\t"))
        self.assertIn("NUL", R.fork_prompt_refusal("a\0b"))
        self.assertIn("- で始まる", R.fork_prompt_refusal("  --help"))
        # 上限は UTF-8 のバイトで数える（日本語 1 字は 3 バイト）
        self.assertIsNone(R.fork_prompt_refusal("a" * R.PROMPT_MAX_BYTES))
        self.assertIn("長すぎる", R.fork_prompt_refusal("a" * (R.PROMPT_MAX_BYTES + 1)))
        self.assertIsNone(R.fork_prompt_refusal("あ" * (R.PROMPT_MAX_BYTES // 3)))
        self.assertIn("長すぎる", R.fork_prompt_refusal("あ" * (R.PROMPT_MAX_BYTES // 3 + 1)))

    def test_fork_argv_does_not_hold_source_id(self):
        # 分けた側の claude のコマンド行の --resume は元の ID。元を「開いている」と数えない（wake を断らない）
        got = R.parse_argv(["claude", "--resume", SID_A, "--fork-session", "-n", "bhp", "最初の文"])
        self.assertIsNone(got["session_id"])
        self.assertEqual(got["name"], "bhp")
        self.assertEqual(got["fork_of"], SID_A)
        self.assertEqual(R.parse_argv(["claude", "--resume", SID_A])["session_id"], SID_A)
        self.assertIsNone(R.parse_argv(["claude", "--resume", SID_A])["fork_of"])

    def test_pane_ignores_source_id_in_fresh_json(self):
        # 分けた直後の sessions/<pid>.json が元の ID のまま: そのペインの ID とは見なさない
        w = win(8, "bhp", [proc(77, "claude", "--resume", SID_A, "--fork-session", "-n", "bhp")])
        ps = R.pane_session(w, {77: {"pid": 77, "sessionId": SID_A}}, {})
        self.assertEqual((ps["state"], ps["session_id"]), ("running", None))
        ps = R.pane_session(w, {77: {"pid": 77, "sessionId": SID_B, "cwd": "/n"}}, {})
        self.assertEqual(ps["session_id"], SID_B)

    def test_carry_drops_source_id_and_restores_source(self):
        # コマンド行が読めず、build_roster が bhp に元の ID を入れ、dedupe が元（a）の ID を消した形
        old = {"version": 1, "saved_at": 1.0, "left": "lead", "tabs": [{"title": "standby", "roles": ["a", "bhp"]}],
               "sessions": {"a": {"session_id": SID_A, "cwd": "/r/a"},
                            "bhp": R.fork_entry("a", SID_A, "bhp", "/r/bhp", None, None, 1.0)}}
        cur = {"version": 1, "saved_at": 2.0, "left": "lead", "tabs": [{"title": "standby", "roles": ["a", "bhp"]}],
               "sessions": {"a": {"session_id": None, "dup_of": "bhp", "state": "running", "cwd": "/r/a"},
                            "bhp": {"session_id": SID_A, "state": "running", "cwd": "/r/bhp"}}}
        got = R.carry_over(cur, old, 2.0, 3600)
        self.assertEqual(got["sessions"]["a"]["session_id"], SID_A)
        self.assertNotIn("dup_of", got["sessions"]["a"])
        self.assertIsNone(got["sessions"]["bhp"]["session_id"])
        self.assertEqual(got["sessions"]["bhp"]["forked_from"]["session_id"], SID_A)
        R.check_roster(json.loads(json.dumps(got)))

    def test_entry_roster_and_carry(self):
        r = json.loads(json.dumps(built()))
        r["sessions"] = {k: v for k, v in r["sessions"].items() if k != "e"}  # e を外す（tabs も合わせる）
        r["tabs"] = [dict(t, roles=[x for x in t["roles"] if x != "e"]) for t in r["tabs"]]
        before = json.loads(json.dumps(r["sessions"]["a"]))
        R.add_forked(r, "bhp", R.fork_entry("a", SID_A, "bhp", "/r/bhp", "opus", None, 50.0))
        R.check_roster(json.loads(json.dumps(r)))
        self.assertIn("bhp", next(t for t in r["tabs"] if t["title"] == "standby")["roles"])
        self.assertEqual(r["sessions"]["a"], before)  # 元の項目は変えない
        self.assertEqual(r["sessions"]["bhp"]["forked_from"], {"role": "a", "session_id": SID_A, "at": 50.0})
        # 次の保存: ペインに出てきた bhp（新しい ID）に forked_from を引き継ぐ
        new_sid = SID_D.replace("5", "9")
        cur = {"version": 1, "saved_at": 60.0, "left": "lead", "tabs": [{"title": "standby", "roles": ["bhp"]}],
               "sessions": {"bhp": {"session_id": new_sid, "cwd": "/r/bhp", "state": "running"}}}
        got = R.carry_over(cur, r, 60.0, 3600)
        self.assertEqual(got["sessions"]["bhp"]["forked_from"]["session_id"], SID_A)
        # その次も同じ会話なら残り、/clear で別の会話になれば落ちる
        again = R.carry_over(cur, got, 70.0, 3600)
        self.assertIn("forked_from", again["sessions"]["bhp"])
        cleared = json.loads(json.dumps(cur))
        cleared["sessions"]["bhp"]["session_id"] = SID_C
        self.assertNotIn("forked_from", R.carry_over(cleared, got, 80.0, 3600)["sessions"]["bhp"])
        # 形の違う forked_from は名簿として読まない
        bad = json.loads(json.dumps(r))
        bad["sessions"]["bhp"]["forked_from"] = {"role": "a", "session_id": "x"}
        with self.assertRaises(ValueError):
            R.check_roster(bad)
        # config_dir は付けたときだけ
        self.assertEqual(R.fork_entry("a", SID_A, "b", "/c", None, "/cfg", 1.0)["config_dir"], "/cfg")
        self.assertIsNone(R.fork_entry("a", SID_A, "b", "/c", None, None, 1.0)["model_source"])

    def test_launch_args_command(self):
        a = R.launch_args("dev", {"cwd": "/r/dev"}, None, "standby", "id:2", command=["bash", "-lic", "x"])
        self.assertEqual(a[-3:], ["bash", "-lic", "x"])
        self.assertIn("id:2", a)
        b = R.launch_args("dev", {"cwd": "/r/dev"}, None, "standby", None, command=["bash"])
        self.assertIn("--type=tab", b)


class New(unittest.TestCase):
    """claude-roster new の純粋関数。"""

    def test_pane_command_new(self):
        e = {"session_id": SID_A, "model": "opus", "config_dir": "/p/x/.config", "claude": "/h/bin/claude-wrap"}
        cmd = R.pane_command("dev-c", e, "/bin/claude-wait", new=True, prompt_file="/rt/claude-wait/p.prompt")
        self.assertEqual(cmd[:2], ["bash", "-lic"])
        self.assertEqual(shlex.split(cmd[2]), ["env", "CLAUDE_CONFIG_DIR=/p/x/.config", "CLAUDE_WAIT_CLAUDE=/h/bin/claude-wrap",
                                               "/bin/claude-wait", "dev-c", SID_A, "--model", "opus", "--new",
                                               "--prompt-file", "/rt/claude-wait/p.prompt"])
        self.assertEqual(shlex.split(R.pane_command("dev-c", {"session_id": SID_A}, "claude-wait", new=True)[2]),
                         ["claude-wait", "dev-c", SID_A, "--new"])
        # new でなければ、文のファイルを渡されても付けない（名簿から作るコマンドは今までどおり）
        self.assertEqual(shlex.split(R.pane_command("dev-c", {"session_id": SID_A}, "claude-wait", prompt_file="/x")[2]),
                         ["claude-wait", "dev-c", SID_A])

    def test_parse_argv_new_forms(self):
        got = R.parse_argv(["python3", "/x/claude-wait", "dev-c", SID_A, "--model", "opus", "--new",
                            "--prompt-file", "/rt/claude-wait/p.prompt"])
        self.assertEqual((got["tool"], got["role"], got["session_id"], got["model"]), ("claude-wait", "dev-c", SID_A, "opus"))
        # 文のファイルが先に来ても、その値を役割や ID と取り違えない
        got = R.parse_argv(["claude-wait", "--prompt-file", "/p", "--new", "dev-c", SID_A])
        self.assertEqual((got["role"], got["session_id"]), ("dev-c", SID_A))
        got = R.parse_argv(["claude-wait", "--prompt-file=/p", "dev-c", SID_A])
        self.assertEqual((got["role"], got["session_id"]), ("dev-c", SID_A))
        got = R.parse_argv(["/bin/bash", "/x/claude", "--session-id", SID_A, "-n", "dev-c", "--model", "haiku", "最初の文"])
        self.assertEqual((got["tool"], got["session_id"], got["name"], got["model"]), ("claude", SID_A, "dev-c", "haiku"))

    def test_refusal_table(self):
        taken = {"dev-a", "dev-b", "dev-s"}
        for role, entry, part in (("-x", None, "名前が使えない"), ("a b", None, "名前が使えない"), ("", None, "名前が使えない"),
                                  ("dev_x", None, "名前が使えない"), ("lead", None, "統括"),
                                  ("scratch", None, "roster.ignore"), ("dev-a", None, "もう使われている"),
                                  ("dev-s", {"sleeping": True}, "claude-roster wake dev-s")):
            with self.subTest(role=role):
                self.assertIn(part, R.new_refusal(role, "lead", ["scratch"], taken, entry))
        self.assertNotIn("wake", R.new_refusal("dev-b", "lead", [], taken, {"state": "absent"}))
        self.assertIsNone(R.new_refusal("dev-c", "lead", ["scratch"], taken, None))
        self.assertIsNone(R.new_refusal("dev-c", None, None, set(), None))

    def test_folder_refusal(self):
        with tempfile.TemporaryDirectory() as t:
            f = Path(t) / "file"
            f.write_text("")
            self.assertIsNone(R.new_folder_refusal(t))
            self.assertIn("フォルダが無い", R.new_folder_refusal(str(Path(t) / "nope")))
            self.assertIn("フォルダが無い", R.new_folder_refusal(str(f)))
            self.assertIn("制御文字", R.new_folder_refusal(t + "/a\nb"))

    def test_same_cwd_roles(self):
        with tempfile.TemporaryDirectory() as t:
            real_dir = Path(t) / "shared"
            real_dir.mkdir()
            (Path(t) / "alias").symlink_to(real_dir)
            others = [("dev-a", str(real_dir)), ("dev-b", str(Path(t) / "alias")), ("dev-a", str(real_dir) + "/"),
                      ("dev-c", str(real_dir)), ("dev-d", str(Path(t) / "other")), ("dev-e", None), ("dev-f", "")]
            got = R.same_cwd_roles("dev-c", str(real_dir), others, norm=os.path.realpath)
            self.assertEqual(got, ["dev-a", "dev-b"])  # 自分は除く、別名もそろえる、重ねない
            self.assertEqual(R.same_cwd_roles("dev-c", str(Path(t) / "other2"), others, norm=os.path.realpath), [])
        self.assertIsNone(R.same_cwd_note("dev-c", "/w", []))
        self.assertEqual(R.same_cwd_note("dev-c", "/w", ["dev-a", "dev-b"]),
                         "注意: dev-c のフォルダ /w は dev-a・dev-b と同じ（同じフォルダの設定・メモリ・会話記録の置き場を使う）")

    def test_config_dir_refusal_entry_and_plan(self):
        with tempfile.TemporaryDirectory() as t:
            f = Path(t) / "file"
            f.write_text("")
            self.assertIsNone(R.new_config_dir_refusal(t))
            self.assertIn("設定の置き場が無い", R.new_config_dir_refusal(str(Path(t) / "nope")))
            self.assertIn("設定の置き場が無い", R.new_config_dir_refusal(str(f)))
            self.assertIn("制御文字", R.new_config_dir_refusal(t + "/a\nb"))
        e = R.new_entry("dev-c", SID_A, "/w/dev-c", None, None, 42, "/p/x/.config")
        self.assertEqual(e["config_dir"], "/p/x/.config")
        self.assertNotIn("config_dir", R.new_entry("dev-c", SID_A, "/w/dev-c", None, None, 42))
        R.check_roster({"version": R.VERSION, "sessions": {"dev-c": e}, "tabs": [{"title": "standby", "roles": ["dev-c"]}]})
        lines = R.new_plan_lines("dev-c", SID_A, "/w", None, None, None, ["launch"], False, "/p/x/.config")
        self.assertIn("  設定の置き場: /p/x/.config（CLAUDE_CONFIG_DIR）", lines)
        self.assertFalse([x for x in R.new_plan_lines("dev-c", SID_A, "/w", None, None, None, ["launch"], False)
                          if "設定の置き場" in x])

    def test_entry_and_window_id(self):
        e = R.new_entry("dev-c", SID_A, "/w/dev-c", "haiku", "argv", 42)
        self.assertEqual(e, {"session_id": SID_A, "cwd": "/w/dev-c", "name": "dev-c", "kind": None, "status": None,
                             "state": "waiting", "pid": None, "model": "haiku", "model_source": "argv", "window_id": 42,
                             "tab": "standby"})
        self.assertNotIn("absent_since", e)
        self.assertIsNone(R.new_entry("dev-c", SID_A, "/w", None, "argv", None)["model_source"])
        rost = {"version": R.VERSION, "sessions": {}, "tabs": [{"title": "main", "rows": [["lead"]], "roles": ["lead"]}]}
        rost["sessions"]["lead"] = {"session_id": SID_L, "cwd": "/w"}
        R.add_forked(rost, "dev-c", e)
        R.check_roster(rost)  # 名簿の形として読める
        self.assertIn("dev-c", next(t for t in rost["tabs"] if t["title"] == "standby")["roles"])
        for out, want in (("42\n", 42), ("7", 7), ("", None), ("abc", None), (None, None), ("-1", None)):
            self.assertEqual(R.launched_window_id(out), want)

    def test_plan_lines(self):
        lines = R.new_plan_lines("dev-c", SID_A, "/w", None, None, "一行目\n二行目", ["launch", "x y"], True)
        self.assertIn(SID_A, lines[0])
        self.assertIn("モデル 既定", lines[0])
        self.assertIn("ID は仮", lines[0])
        self.assertEqual(lines[1], "  最初の文: 一行目…（7 文字、2 行）")
        self.assertEqual(lines[-1], "  kitten @ launch 'x y'")
        self.assertEqual(len(R.new_plan_lines("dev-c", SID_A, "/w", "m", "注意: x", None, ["launch"], False)), 3)


def load_claude_wait():
    """bin/claude-wait を部品として読む（main は動かさない）。"""
    import importlib.machinery
    import importlib.util
    loader = importlib.machinery.SourceFileLoader("claude_wait_mod", str(ROOT / "bin/claude-wait"))
    spec = importlib.util.spec_from_loader("claude_wait_mod", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class WaitParts(unittest.TestCase):
    """claude-wait の始め直しの判定に使う部品。"""

    @classmethod
    def setUpClass(cls):
        cls.W = load_claude_wait()

    def test_projects_dir_table(self):
        home = Path.home() / ".claude" / "projects"
        for env, want in (({"CLAUDE_PROJECTS_DIR": "/p", "CLAUDE_CONFIG_DIR": "/c", "CLAUDE_WAIT_CLAUDE": "/w"}, Path("/p")),
                          ({"CLAUDE_CONFIG_DIR": "/c", "CLAUDE_WAIT_CLAUDE": "/w"}, Path("/c/projects")),
                          ({"CLAUDE_WAIT_CLAUDE": "/w"}, None),  # 包みのコマンドだけ: 別の置き場かもしれない
                          ({"CLAUDE_SESSIONS_DIR": "/s"}, None),
                          ({}, home)):
            with self.subTest(env=env):
                self.assertEqual(self.W.projects_dir(env), want)

    def test_transcript_state_unreadable_is_unknown(self):
        with tempfile.TemporaryDirectory() as t:
            proj = Path(t) / "projects"
            env = {"CLAUDE_PROJECTS_DIR": str(proj)}
            self.assertEqual(self.W.transcript_state(SID_A, env), "unknown")  # 置き場が無い
            (proj / "-w").mkdir(parents=True)
            self.assertEqual(self.W.transcript_state(SID_A, env), "absent")
            (proj / "-w" / f"{SID_A}.jsonl").write_text("{}\n")
            self.assertEqual(self.W.transcript_state(SID_A, env), "present")
            self.assertEqual(self.W.transcript_state(SID_B, env), "absent")
            if os.geteuid() == 0:
                self.skipTest("root では読めてしまう")  # ここから先は、権限で読めないフォルダの話
            # 読めない・入れないフォルダがあれば「確実に無い」とは言えない（glob は黙って飛ばす）
            locked = proj / "-locked"
            locked.mkdir()
            for mode in (0o000, 0o311, 0o600):
                with self.subTest(sub=oct(mode)):
                    locked.chmod(mode)
                    try:
                        self.assertEqual(self.W.transcript_state(SID_B, env), "unknown")
                        self.assertEqual(self.W.transcript_state(SID_A, env), "present")
                    finally:
                        locked.chmod(0o700)
            for mode in (0o000, 0o311):
                with self.subTest(top=oct(mode)):
                    proj.chmod(mode)
                    try:
                        self.assertEqual(self.W.transcript_state(SID_B, env), "unknown")
                    finally:
                        proj.chmod(0o700)

    def test_read_prompt_deletes_only_prompt_files_in_its_dir(self):
        with tempfile.TemporaryDirectory() as t:
            wdir = Path(t) / "claude-wait"
            wdir.mkdir()
            ok, other, outside = wdir / f"{SID_A}.prompt", wdir / "notes.txt", Path(t) / "x.prompt"
            for f in (ok, other, outside):
                f.write_text("文")
            self.assertEqual([self.W.read_prompt(str(f), wdir) for f in (ok, other, outside)], ["文"] * 3)
            self.assertEqual((ok.exists(), other.exists(), outside.exists()), (False, True, True))


# ---- 実際のプロセスを使うもの（偽の claude と偽の kitten） ---------------------------

FAKE_CLAUDE = r"""#!/bin/bash
# 偽の claude: --resume SID [--model M] [-n N]。sessions に JSON を書いて眠る。SIGTERM で JSON を消して終わる
# sessions の置き場は本物と同じ決め方（CLAUDE_SESSIONS_DIR が無ければ CLAUDE_CONFIG_DIR か ~/.claude の下）
CLAUDE_SESSIONS_DIR=${CLAUDE_SESSIONS_DIR:-${CLAUDE_CONFIG_DIR:-$HOME/.claude}/sessions}
sid=$2; model=""
[ "$3" = --model ] && model=$4
echo "start $sid model=$model cwd=$PWD" >> "$FAKE_CLAUDE_LOG"
# 全部の引数（--session-id の形と最初の文を見る試験のため）
[ -n "$FAKE_ARGV_LOG" ] && python3 -c 'import json, sys; print(json.dumps(sys.argv[1:]))' "$@" >> "$FAKE_ARGV_LOG"
# 会話記録のある ID に --session-id を打ったときの本物の断り方（すぐ exit 1）
if [ -n "$FAKE_REFUSE_SESSION_ID" ] && [ "$1" = --session-id ]; then echo "Error: Session ID $2 is already in use." >&2; exit 1; fi
st=$(cut -d' ' -f22 /proc/$$/stat)
# kind と name は、ファイルがあればその中身（開き直したあとの claude だけを変える試験のため）
kind=$(cat "$FAKE_KIND_FILE" 2>/dev/null || echo interactive); nm=$(cat "$FAKE_NAME_FILE" 2>/dev/null)
printf '{"pid":%d,"sessionId":"%s","cwd":"%s","procStart":"%s","status":"%s","kind":"%s"%s}' \
  $$ "$sid" "$PWD" "$st" "$(cat "$FAKE_STATUS_FILE" 2>/dev/null || echo idle)" "$kind" \
  "$([ -n "$nm" ] && printf ',"name":"%s"' "$nm")" > "$CLAUDE_SESSIONS_DIR/$$.json"
if [ -n "$FAKE_HOOK" ]; then "$FAKE_HOOK" "$sid"; fi
if [ -n "$FAKE_ONESHOT" ]; then rm -f "$CLAUDE_SESSIONS_DIR/$$.json"; exit "${FAKE_EXIT_RC:-0}"; fi
if [ -n "$FAKE_IGNORE_TERM" ]; then trap 'echo "ignored $sid" >> "$FAKE_CLAUDE_LOG"' TERM
else trap 'rm -f "$CLAUDE_SESSIONS_DIR/$$.json"; echo "term $sid" >> "$FAKE_CLAUDE_LOG"; [ -n "$FAKE_TERM_TOUCH" ] && touch "$FAKE_TERM_TOUCH"; kill $! 2>/dev/null; exit 0' TERM; fi
sleep 120 & echo $! >> "$FAKE_CLAUDE_LOG.sleepers"  # SIGKILL で止めたときに残る分は、テストが片付ける（kill_sleepers）
while :; do wait && break; done
"""


def kill_sleepers(log):
    """偽の claude が SIGKILL などで止まって残った子の sleep を止める（使い回された pid には触らない）。"""
    try:
        pids = [int(x) for x in Path(f"{log}.sleepers").read_text().split()]
    except OSError:
        return
    for pid in pids:
        if process.argv(pid) == ["sleep", "120"]:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass


FAKE_CLAUDE_STOP = r"""#!/usr/bin/env python3
# 偽の claude stop <jobId>: 引数と、そのときの CLAUDE_CONFIG_DIR・前面が生きていたかを記録する。
# FAKE_STOP_MODE: ok（host に SIGTERM）/ fail（rc=1）/ hang（終わらない）/ nokill（rc=0 だが host は残る）/
# front-json（ok に加えて、前面の記録を新しい ID の対話セッションに書き換える）/
# orphan-front（ok に加えて claude-wait を消す。前面は claude-wait の子でなくなる）
import json, os, signal, sys, time
front = os.environ.get("FAKE_STOP_FRONT")
with open(os.environ["FAKE_STOP_LOG"], "a") as f:
    f.write(json.dumps({"argv": sys.argv[1:], "config_dir": os.environ.get("CLAUDE_CONFIG_DIR"), "cwd": os.getcwd(),
                        "front_alive": bool(front) and os.path.exists(f"/proc/{front}")}) + "\n")
mode = os.environ.get("FAKE_STOP_MODE", "ok")
if mode == "hang":
    time.sleep(60)
if mode == "fail":
    print("No session matching", file=sys.stderr)
    sys.exit(1)
if mode in ("ok", "front-json", "orphan-front"):
    os.kill(int(os.environ["FAKE_STOP_HOST"]), signal.SIGTERM)
if mode == "orphan-front":
    os.kill(int(os.environ["FAKE_STOP_WAITER"]), signal.SIGKILL)
if mode == "front-json":
    fj = os.environ["FAKE_STOP_FRONT_JSON"]
    d = json.load(open(fj))
    d.update(sessionId=os.environ["FAKE_STOP_NEW"], kind="interactive")
    d.pop("parkedJobId", None)
    json.dump(d, open(fj, "w"))
print("stopped " + sys.argv[-1])
"""


FAKE_KITTEN = r"""#!/usr/bin/env python3
import json, os, sys
a = sys.argv[1:]
if a[:1] == ["@"]:
    a = a[1:]
if a[:1] == ["--to"]:
    a = a[2:]
with open(os.environ["FAKE_KITTEN_LOG"], "a") as f:
    f.write(json.dumps(a) + "\n")
def alive(pid):
    try:
        return open(f"/proc/{pid}/stat").read().rsplit(")", 1)[1].split()[0] != "Z"
    except (OSError, IndexError):
        return False
data = json.load(open(os.environ["FAKE_LS"])) if a[:1] in (["ls"], ["close-window"]) else None
if a[:1] == ["close-window"] and os.environ.get("FAKE_LS_LIVE"):
    # --match id:N のペインを ls から消す（本物の kitty が閉じたのと同じに見せる）
    wid = int(a[a.index("--match") + 1].split(":", 1)[1])
    if os.environ.get("FAKE_CLOSE_BREAKS_LS"):
        open(os.environ["FAKE_LS_FAIL_FILE"], "w").close()  # 閉じたあと kitty に繋がらなくなる
    for osw in data:
        for t in osw["tabs"]:
            t["windows"] = [w for w in t["windows"] if w["id"] != wid]
    json.dump(data, open(os.environ["FAKE_LS"], "w"))
if a[:1] == ["launch"] and os.environ.get("FAKE_LAUNCH_ADDS"):
    # 開いたペインを ls に出す（本物の kitty と同じに見せる。中身は FAKE_LAUNCH_ADDS の window の JSON）
    data = json.load(open(os.environ["FAKE_LS"]))
    data[0]["tabs"][-1]["windows"].append(json.load(open(os.environ["FAKE_LAUNCH_ADDS"])))
    json.dump(data, open(os.environ["FAKE_LS"], "w"))
if a[:1] == ["launch"] and os.environ.get("FAKE_LAUNCH_SHOWS"):
    # 開いたペインを、足したタブの下に出す（本物の kitty と同じに見せる。中身は起動せず、引数から作る）
    import shlex
    data = json.load(open(os.environ["FAKE_LS"]))
    tabs = [t for osw in data for t in osw["tabs"]]
    wid = max(w["id"] for t in tabs for w in t["windows"]) + 1
    key, _, val = a[a.index("--match") + 1].partition(":") if "--match" in a else ("", "", "")
    tab = next((t for t in tabs if key == "id" and str(t["id"]) == val), None)
    if tab is None:
        tab = {"id": max(t["id"] for t in tabs) + 1, "title": a[a.index("--tab-title") + 1], "windows": [], "groups": [],
               "layout_state": {"class": "Splits", "pairs": {}}}
        data[0]["tabs"].append(tab)
    inner = shlex.split(a[-1])
    tab["windows"].append({"id": wid, "cwd": a[a.index("--cwd") + 1], "foreground_processes": [{"pid": 4200000 + wid,
                           "cmdline": ["python3", "/x/claude-wait"] + inner[1:], "cwd": "/"}],
                           "user_vars": {"role": next(x.split("=", 1)[1] for x in a if x.startswith("role="))}})
    tab["groups"].append({"id": wid, "windows": [wid]})
    pairs = tab["layout_state"]["pairs"]
    tab["layout_state"]["pairs"] = {"horizontal": False, "one": pairs, "two": wid} if pairs else {"one": wid}
    json.dump(data, open(os.environ["FAKE_LS"], "w"))
    print(wid)
if a[:1] == ["detach-window"] and os.environ.get("FAKE_LAUNCH_SHOWS"):
    # claude-view の並べ直し: 右の役を standby へ下げてから（@title）、統括のタブの右の列へ出す（id:N）
    data = json.load(open(os.environ["FAKE_LS"]))
    wid, to = int(a[a.index("--match") + 1].split(":")[1]), a[a.index("--target-tab") + 1]
    def drop(p):
        if not isinstance(p, dict):
            return None if p == wid else p
        one, two = drop(p.get("one")), drop(p.get("two"))
        return dict(p, one=one, two=two) if one and two else one or two
    tabs = data[0]["tabs"]
    src = next(t for t in tabs if any(w["id"] == wid for w in t["windows"]))
    if to == "@title":
        title = a[a.index("--tab-title") + 1]
        dst = next((t for t in tabs if t["title"] == title), None)
        if dst is None:
            dst = {"id": max(t["id"] for t in tabs) + 1, "title": title, "windows": [], "groups": [], "is_active": False,
                   "layout_state": {"class": "Splits", "pairs": {}}}
            tabs.append(dst)
    else:
        dst = next(t for t in tabs if f"id:{t['id']}" == to)
    if dst is not src:
        dst["windows"] += [w for w in src["windows"] if w["id"] == wid]
        dst["groups"].append({"id": wid, "windows": [wid]})
        src["windows"] = [w for w in src["windows"] if w["id"] != wid]
        src["groups"] = [g for g in src["groups"] if g["id"] != wid]
        left, base = drop(src["layout_state"]["pairs"]), drop(dst["layout_state"]["pairs"])
        src["layout_state"]["pairs"] = left if isinstance(left, dict) else {"one": left}
        dst["layout_state"]["pairs"] = {"one": base, "two": wid} if base else {"one": wid}
        if not src["windows"]:
            tabs.remove(src)  # 空になったタブは閉じる
        json.dump(data, open(os.environ["FAKE_LS"], "w"))
if a[:1] == ["launch"] and os.environ.get("FAKE_LAUNCH_FAIL"):
    print("launch failed", file=sys.stderr)
    sys.exit(1)
if a[:1] == ["launch"] and os.environ.get("FAKE_LAUNCH_SPAWN"):
    # ペインの中身を本当に動かす（bash -lic '<コマンド>' の中のコマンドを、ログインシェルを通さずに起動する）。
    # 開いたペインを、そのプロセスを前面にして ls に出す（子のプロセスは FAKE_LS_CHILDREN で前面に足す）
    import shlex, subprocess
    inner = shlex.split(a[-1])
    cwd = a[a.index("--cwd") + 1]
    role = next(x.split("=", 1)[1] for x in a if x.startswith("role="))
    with open(os.environ["FAKE_LAUNCH_SPAWN"] + ".out", "ab") as out:
        sp = subprocess.Popen(inner, cwd=cwd, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                              start_new_session=True)
    with open(os.environ["FAKE_LAUNCH_SPAWN"], "a") as f:
        f.write(f"{sp.pid}\n")
    data = json.load(open(os.environ["FAKE_LS"]))
    wid = int(os.environ.get("FAKE_LAUNCH_WID") or 90)
    data[0]["tabs"][-1]["windows"].append({"id": wid, "title": role, "cwd": cwd, "user_vars": {"role": role},
                                           "foreground_processes": [{"pid": sp.pid, "cmdline": inner, "cwd": cwd}]})
    json.dump(data, open(os.environ["FAKE_LS"], "w"))
if a[:1] == ["launch"] and os.environ.get("FAKE_LAUNCH_WID"):
    print(os.environ["FAKE_LAUNCH_WID"])  # 本物の kitten @ launch と同じく、開いたペインの id を出す
if a[:1] == ["ls"] and os.environ.get("FAKE_LS_FAIL_FILE") and os.path.exists(os.environ["FAKE_LS_FAIL_FILE"]):
    sys.exit(1)  # kitty に繋がらない
for rule in os.environ.get("FAKE_NO_ANSWER", "").split():
    # 答えない kitty。"launch" なら launch を済ませたうえで答えない、"launch>ls" なら launch のあとの ls に答えない
    # （"a>b>c" なら、a のあとに b があったあとの c）
    after, _, verb = rule.rpartition(">")
    done = [json.loads(x)[0] for x in open(os.environ["FAKE_KITTEN_LOG"])][:-1]  # この呼び出しは除く
    left = iter(done)
    if a[:1] == [verb] and all(v in left for v in after.split(">") if v):
        sys.exit("Error: read unix @->/x: i/o timeout")
if a[:1] == ["ls"]:
    if os.environ.get("FAKE_LS_LIVE"):
        # 終わったプロセスは前面から消す（claude が終わったあとのペインを見せる）
        for osw in data:
            for t in osw["tabs"]:
                for w in t["windows"]:
                    w["foreground_processes"] = [p for p in w.get("foreground_processes") or [] if alive(p["pid"])]
                    if os.environ.get("FAKE_LS_CHILDREN"):
                        # 前面のプロセスの子（claude-wait が開いた claude）も前面に出す（本物の kitty と同じに見せる）
                        known = {p["pid"] for p in w["foreground_processes"]}
                        for pd in os.listdir("/proc"):
                            if not pd.isdigit() or int(pd) in known:
                                continue
                            try:
                                ppid = int(open(f"/proc/{pd}/stat").read().rsplit(")", 1)[1].split()[1])
                                if ppid in known and alive(int(pd)):
                                    w["foreground_processes"].append({"pid": int(pd), "cwd": os.readlink(f"/proc/{pd}/cwd"),
                                        "cmdline": open(f"/proc/{pd}/cmdline").read().split("\0")[:-1]})
                            except (OSError, IndexError, ValueError):
                                pass
                    if os.environ.get("FAKE_LS_REAL_CMDLINE"):
                        # exec したあとのコマンド行（claude-wait がシェルになった）を見せる
                        for p in w["foreground_processes"]:
                            try:
                                p["cmdline"] = open(f"/proc/{p['pid']}/cmdline").read().split("\0")[:-1]
                            except OSError:
                                pass
                if os.environ.get("FAKE_LS_AUTOCLOSE"):
                    # 中のプロセスが全部終わったペインは、本物の kitty と同じく自分で閉じる
                    t["windows"] = [w for w in t["windows"] if w["foreground_processes"] or w.get("keep")]
    sys.stdout.write(json.dumps(data))
"""


FAKE_FORK_CLAUDE = r"""#!/bin/bash
# 偽の分けた claude: --resume SRC --fork-session -n NEW。起動の直後は sessions の JSON に元の ID を書き、
# FAKE_FORK_HOLD のファイルができたら（無ければすぐ）FAKE_FORK_SID に書き直す
st=$(cut -d' ' -f22 /proc/$$/stat)
w() { printf '{"pid":%d,"sessionId":"%s","cwd":"%s","procStart":"%s","status":"idle","kind":"interactive"}' \
  $$ "$1" "$PWD" "$st" > "$CLAUDE_SESSIONS_DIR/.$$.tmp" && mv "$CLAUDE_SESSIONS_DIR/.$$.tmp" "$CLAUDE_SESSIONS_DIR/$$.json"; }
w "$2"
if [ -n "$FAKE_FORK_HOLD" ]; then while [ ! -e "$FAKE_FORK_HOLD" ]; do sleep 0.05; done; fi
w "$FAKE_FORK_SID"
trap 'rm -f "$CLAUDE_SESSIONS_DIR/$$.json"; exit 0' TERM
while :; do sleep 0.2; done
"""


class Live(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.d = Path(self.tmp.name)
        for sub in ("sessions", "rt", "bin", "data", "work", "other"):
            (d / sub).mkdir()
        (d / "rt").chmod(0o700)
        for name, body in (("claude", FAKE_CLAUDE), ("kitten", FAKE_KITTEN)):
            (d / "bin" / name).write_text(body)
            (d / "bin" / name).chmod(0o755)
        # 段の数の上限は明示で外す（名簿の段組みのまま開く試験のため）。既定の 2 は max_rows の試験で見る
        (d / "config.json").write_text(json.dumps({"view": {"left": "lead", "max_rows": None, "guard": []}}))
        self.log = d / "claude.log"
        self.klog = d / "kitten.log"
        self.env = dict(os.environ, CLAUDE_SESSIONS_DIR=str(d / "sessions"), XDG_RUNTIME_DIR=str(d / "rt"),
                        CLAUDE_WAIT_CLAUDE=str(d / "bin/claude"), CLAUDE_WAIT_INTERVAL="0.1", CLAUDE_WAIT_NO_SHELL="1",
                        FAKE_CLAUDE_LOG=str(self.log), FAKE_STATUS_FILE=str(d / "status"),
                        CLAUDE_KITTY_KITTEN=str(d / "bin/kitten"), FAKE_KITTEN_LOG=str(self.klog), FAKE_LS=str(d / "ls.json"),
                        CLAUDE_KITTY_CONFIG=str(d / "config.json"), CLAUDE_ROSTER_DIR=str(d / "data"),
                        CLAUDE_PROJECTS_DIR=str(d / "projects"), CLAUDE_ROSTER_WAIT_CMD="claude-wait")
        for k in ("KITTY_LISTEN_ON", "CLAUDE_VIEW_LEFT", "CLAUDE_VIEW_GUARD", "CLAUDE_KITTY_CLASS"):
            self.env.pop(k, None)
        # 偽の kitty の socket（名前の pid が生きていればよい）
        (d / "rt" / f"kitty-{os.getpid()}").write_text("")
        self.procs = []

    def tearDown(self):
        for p in self.procs:
            if p.poll() is None:
                p.kill()
            p.wait()
            if p.stdout:
                p.stdout.close()
            if p.stdin:
                p.stdin.close()
        # 偽の claude が残っていれば止める
        for f in (self.d / "sessions").glob("*.json"):
            try:
                os.kill(int(f.stem), 9)
            except (OSError, ValueError):
                pass
        kill_sleepers(self.log)
        self.tmp.cleanup()

    def wait_until(self, cond, t=15, what="条件"):
        deadline = time.monotonic() + t
        while time.monotonic() < deadline:
            v = cond()
            if v:
                return v
            time.sleep(0.05)
        self.fail(f"{what} にならない。claude.log={self.log.read_text() if self.log.exists() else ''!r}")

    def lines(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def start_wait(self, *args, cwd=None):
        p = subprocess.Popen([sys.executable, str(ROOT / "bin/claude-wait"), *args], env=self.env, cwd=cwd or self.d / "work",
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
        self.procs.append(p)
        return p

    def roster(self, *args, ok=(0,)):
        r = subprocess.run([sys.executable, str(ROOT / "bin/claude-roster"), *args], env=self.env,
                           capture_output=True, text=True, timeout=90)
        self.assertIn(r.returncode, ok, r.stdout + r.stderr)
        return r

    def session_json(self, sid=SID_A):
        for f in (self.d / "sessions").glob("*.json"):
            try:
                d = json.loads(f.read_text())
            except ValueError:
                continue
            if d.get("sessionId") == sid:
                return d
        return None

    # -- claude-wait の続きの指示 --

    def test_wait_passes_model(self):
        self.env["FAKE_ONESHOT"] = "1"
        p = self.start_wait("t", SID_A, "--model", "opus")
        p.wait(timeout=15)
        self.assertEqual(self.lines(), [f"start {SID_A} model=opus cwd={self.d / 'work'}"])
        self.assertFalse((self.d / "rt/claude-wait" / f"{SID_A}.waiter").exists())  # 終われば消す

    def write_next_hook(self, at_offset=0, waiter=True, cwd=None, model="haiku"):
        """偽の claude の 1 回目に、続きの指示を書かせる（restart の代わり）。2 回目以降は書かない。"""
        hook = self.d / "bin/hook"
        nxt = self.d / "rt/claude-wait" / f"{SID_A}.next"
        waiter_file = self.d / "rt/claude-wait" / f"{SID_A}.waiter"
        hook.write_text(f"""#!/usr/bin/env python3
import json, os, sys, time
flag = {str(self.d / 'hooked')!r}
if os.path.exists(flag):
    sys.exit(0)
open(flag, "w").close()
pid = json.load(open({str(waiter_file)!r}))["pid"] if {waiter!r} else 1
json.dump({{"waiter_pid": pid, "wait_id": {SID_A!r}, "session_id": {SID_A!r}, "cwd": {str(cwd or self.d / 'other')!r},
           "model": {model!r}, "at": time.time() + {at_offset}}}, open({str(nxt)!r}, "w"))
""")
        hook.chmod(0o755)
        self.env.update(FAKE_HOOK=str(hook), FAKE_ONESHOT="1")

    def test_wait_follows_next_file(self):
        self.write_next_hook()
        p = self.start_wait("t", SID_A, "--model", "opus", "--rename")
        p.wait(timeout=20)
        out = p.stdout.read().decode()
        self.assertEqual(self.lines(), [f"start {SID_A} model=opus cwd={self.d / 'work'}",
                                        f"start {SID_A} model=haiku cwd={self.d / 'other'}"])
        self.assertIn("続きの指示で再開します", out)
        self.assertEqual(out.count("/rename t"), 2)  # 開き直すたびに案内する
        self.assertFalse((self.d / "rt/claude-wait" / f"{SID_A}.next").exists())  # 1 回で消える

    def test_wait_ignores_stale_or_foreign_next(self):
        for kw in ({"at_offset": -R.NEXT_MAX_AGE - 10}, {"waiter": False}):
            with self.subTest(**kw):
                for f in (self.d / "hooked", self.log):
                    f.unlink(missing_ok=True)
                self.write_next_hook(**kw)
                p = self.start_wait("t", SID_A)
                p.wait(timeout=20)
                self.assertEqual(len(self.lines()), 1)  # シェルに戻る（勝手に開き直さない）

    def test_wait_bad_cwd_stays(self):
        self.write_next_hook(cwd=str(self.d / "nope"))
        p = self.start_wait("t", SID_A)
        p.wait(timeout=20)
        self.assertEqual(self.lines()[1], f"start {SID_A} model=haiku cwd={self.d / 'work'}")

    # -- claude-roster を偽の kitty で --

    def write_ls(self, windows_main, windows_standby=()):
        tabs = [{"id": 1, "title": "main", "windows": windows_main,
                 "groups": [{"id": w["id"], "windows": [w["id"]]} for w in windows_main],
                 "layout_state": {"class": "Splits", "pairs": self.pairs([w["id"] for w in windows_main])}}]
        if windows_standby:
            tabs.append({"id": 2, "title": "standby", "windows": list(windows_standby), "groups": [],
                         "layout_state": {"class": "Splits", "pairs": {"one": windows_standby[0]["id"]}}})
        (self.d / "ls.json").write_text(json.dumps([{"id": 1, "wm_class": "kitty-claude", "tabs": tabs}]))

    @staticmethod
    def pairs(ids):
        if len(ids) == 1:
            return {"one": ids[0]}
        right = ids[1] if len(ids) == 2 else {"horizontal": False, "one": ids[1], "two": ids[2]}
        return {"bias": 0.33, "one": ids[0], "two": right}

    def saved(self):
        return json.loads((self.d / "data/roster.json").read_text())

    def test_save_generations_and_no_kitty(self):
        self.write_ls([win(1, "lead", []), win(2, "a", []), win(3, "b", [])])
        self.roster("save")
        r = self.saved()
        self.assertEqual(r["tabs"][0]["rows"], [["a"], ["b"]])
        self.roster("save")
        self.assertFalse((self.d / "data/roster.json.1").exists())  # 中身が同じなら世代を回さない
        self.write_ls([win(1, "lead", []), win(2, "a", [])])
        self.roster("save")
        self.assertTrue((self.d / "data/roster.json.1").exists())
        self.assertEqual(json.loads((self.d / "data/roster.json.1").read_text())["tabs"][0]["rows"], [["a"], ["b"]])
        # kitty が無いときは上書きしない（落ちた直後のタイマーで名簿を失わない）
        (self.d / "rt" / f"kitty-{os.getpid()}").unlink()
        self.roster("save", "--auto")
        self.assertEqual(self.saved()["tabs"][0]["rows"], [["a"]])
        self.roster("save", ok=(1,))

    def test_save_writes_leads_with_view_leads(self):
        (self.d / "config.json").write_text(json.dumps({"view": {"left": "lead", "max_rows": None, "guard": [], "leads": ["lead-b"]}}))
        tabs = [{"id": 1, "title": "main", "windows": [win(1, "lead", []), win(2, "a", [])],
                 "groups": [{"id": 1, "windows": [1]}, {"id": 2, "windows": [2]}],
                 "layout_state": {"class": "Splits", "pairs": self.pairs([1, 2])}},
                {"id": 2, "title": "proj-b", "windows": [win(3, "lead-b", []), win(4, "dev-c", [])],
                 "groups": [{"id": 3, "windows": [3]}, {"id": 4, "windows": [4]}],
                 "layout_state": {"class": "Splits", "pairs": self.pairs([3, 4])}}]
        (self.d / "ls.json").write_text(json.dumps([{"id": 1, "wm_class": "kitty-claude", "tabs": tabs}]))
        self.roster("save", "--auto")
        self.assertEqual(self.saved()["leads"], {"lead": "lead", "a": "lead", "lead-b": "lead-b", "dev-c": "lead-b"})
        self.assertEqual(R.read_leads({"CLAUDE_ROSTER_DIR": str(self.d / "data")})[0]["dev-c"], "lead-b")
        # dev-c を閉じて手で save（いまが正）: sessions からは消えるが、leads は残る
        tabs[1]["windows"].pop()
        tabs[1]["groups"].pop()
        tabs[1]["layout_state"]["pairs"] = self.pairs([3])
        (self.d / "ls.json").write_text(json.dumps([{"id": 1, "wm_class": "kitty-claude", "tabs": tabs}]))
        self.roster("save")
        self.assertNotIn("dev-c", self.saved()["sessions"])
        self.assertEqual(self.saved()["leads"]["dev-c"], "lead-b")

    def test_concurrent_auto_saves_keep_roster_readable(self):
        # 起動時の hook が、同時に起こした役割の数だけ save --auto を呼ぶ: 名簿は壊れず、世代も無駄に回らない
        self.write_ls([win(1, "lead", []), win(2, "a", []), win(3, "b", [])])
        self.roster("save", "--auto")
        ps = [subprocess.Popen([sys.executable, str(ROOT / "bin/claude-roster"), "save", "--auto"], env=self.env,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT) for _ in range(6)]
        for p in ps:
            out = p.communicate(timeout=90)[0]
            self.assertEqual(p.returncode, 0, out)
        R.check_roster(self.saved())
        self.assertEqual(self.saved()["leads"], {"lead": "lead", "a": "lead", "b": "lead"})
        self.assertFalse((self.d / "data/roster.json.1").exists())  # 中身が同じなので世代は回らない
        self.assertEqual([p.name for p in (self.d / "data").iterdir() if p.name.endswith(".tmp")], [])

    def test_auto_save_while_maximized_keeps_rows(self):
        # 定期の save --auto が、統括のタブの最大化中（stack）に走る: 段組みは前の値のまま、役の一覧は更新する
        self.write_ls([win(1, "lead", []), win(2, "a", []), win(3, "b", [])])
        self.roster("save")
        self.assertEqual(self.saved()["tabs"][0]["rows"], [["a"], ["b"]])
        self.write_ls([win(1, "lead", []), win(3, "b", []), win(2, "a", []), win(4, "c", [])])
        data = json.loads((self.d / "ls.json").read_text())
        data[0]["tabs"][0].update(layout="stack", layout_state={"class": "Stack"})
        (self.d / "ls.json").write_text(json.dumps(data))
        self.roster("save", "--auto")
        main = self.saved()["tabs"][0]
        self.assertEqual(main["rows"], [["a"], ["b"]])
        self.assertEqual(main["roles"], ["lead", "b", "a", "c"])
        self.assertNotIn("rows_unread", main)

    def test_auto_save_keeps_closed_pane(self):
        self.write_ls([win(1, "lead", []), win(2, "a", []), win(3, "b", [])])
        self.roster("save")
        self.write_ls([win(1, "lead", []), win(2, "a", [])])
        self.roster("save", "--auto")
        self.assertIn("absent_since", self.saved()["sessions"]["b"])
        st = self.roster("status").stdout
        self.assertIn("b: 保存の前からペインが無い", st)
        self.roster("save")
        self.assertNotIn("b", self.saved()["sessions"])

    def test_restore_adds_only_missing_and_skips_live_ids(self):
        sleeper = subprocess.Popen(["sleep", "60"]); self.procs.append(sleeper)
        st = Path(f"/proc/{sleeper.pid}/stat").read_text().rsplit(")", 1)[1].split()[19]
        roster = {"version": 1, "saved_at": 1.0, "left": "lead",
                  "tabs": [{"title": "main", "roles": ["lead", "a", "b"], "rows": [["a", "b"]]},
                           {"title": "standby", "roles": ["c"]}],
                  "sessions": {"lead": {"session_id": SID_L, "cwd": "/l"}, "a": {"session_id": SID_A, "cwd": "/a"},
                               "b": {"session_id": SID_B, "cwd": "/b", "model": "opus"},
                               "c": {"session_id": SID_C, "cwd": "/c"}}}
        (self.d / "data/roster.json").write_text(json.dumps(roster))
        # c の ID は別の場所で動いている（開けば二重になる）
        (self.d / "sessions" / f"{sleeper.pid}.json").write_text(
            json.dumps({"pid": sleeper.pid, "sessionId": SID_C, "procStart": st}))
        self.write_ls([win(1, "lead", []), win(2, "a", [])])
        out = self.roster("restore").stdout
        calls = [json.loads(x) for x in self.klog.read_text().splitlines()]
        launches = [c for c in calls if c[:1] == ["launch"]]
        self.assertEqual(len(launches), 1, out)
        la = launches[0]
        self.assertEqual(la[la.index("--var") + 1], "role=b")
        self.assertEqual(shlex.split(la[-1]), ["claude-wait", "b", SID_B, "--model", "opus"])
        self.assertIn("--keep-focus", la)
        self.assertIn("開かない: c", out)
        self.assertIn("claude-view rows 'a,b'", out)
        flat = json.dumps(calls)
        for bad in ("close-window", "close-tab", "send-text", "send-key"):
            self.assertNotIn(bad, flat)

    def restore_into_standby(self, standby_title):
        """standby タブ（題は standby_title）に役 c を戻す restore の launch の引数。"""
        roster = {"version": 1, "saved_at": 1.0, "left": "lead",
                  "tabs": [{"title": "main", "roles": ["lead"], "rows": []},
                           {"title": "standby", "roles": ["d", "c"]}],
                  "sessions": {"lead": {"session_id": SID_L, "cwd": "/l"}, "c": {"session_id": SID_C, "cwd": "/c"},
                               "d": {"session_id": SID_A, "cwd": "/d"}}}
        (self.d / "data/roster.json").write_text(json.dumps(roster))
        self.write_ls([win(1, "lead", [])], [win(5, "d", [])])
        data = json.loads((self.d / "ls.json").read_text())
        data[0]["tabs"][1]["title"] = standby_title
        (self.d / "ls.json").write_text(json.dumps(data))
        out = self.roster("restore").stdout
        calls = [json.loads(x) for x in self.klog.read_text().splitlines()]
        launches = [c for c in calls if c[:1] == ["launch"]]
        self.assertEqual(len(launches), 1, out)
        return launches[0]

    def test_restore_into_marked_standby_tab(self):
        # 回帰: 待受中の印で題が「● standby」になっていても、新しい standby タブを作らず、そのタブ（id:2）へ足す
        la = self.restore_into_standby(R.MARK + "standby")
        self.assertEqual(la[la.index("--var") + 1], "role=c")
        self.assertNotIn("--type=tab", la)
        self.assertNotIn("--tab-title", la)
        self.assertIn("--type=window", la)
        self.assertEqual(la[la.index("--match") + 1], "id:2")

    def test_restore_into_plain_standby_tab(self):
        la = self.restore_into_standby("standby")
        self.assertNotIn("--type=tab", la)
        self.assertEqual(la[la.index("--match") + 1], "id:2")

    def test_restore_two_into_new_tab_uses_launched_window(self):
        # 行き先のタブが無い: 1 人目が新しいタブを作り、2 人目は 1 人目のペインの id（window_id:）でそのタブへ足す
        roster = {"version": 1, "saved_at": 1.0, "left": "lead",
                  "tabs": [{"title": "main", "roles": ["lead"], "rows": []}, {"title": "dev", "roles": ["c", "d"]}],
                  "sessions": {"lead": {"session_id": SID_L, "cwd": "/l"}, "c": {"session_id": SID_C, "cwd": "/c"},
                               "d": {"session_id": SID_A, "cwd": "/d"}}}
        (self.d / "data/roster.json").write_text(json.dumps(roster))
        self.write_ls([win(1, "lead", [])], [win(5, "x", [])])
        self.env["FAKE_LAUNCH_WID"] = "42"
        out = self.roster("restore").stdout
        launches = [json.loads(x) for x in self.klog.read_text().splitlines() if json.loads(x)[:1] == ["launch"]]
        self.assertEqual(len(launches), 2, out)
        first, second = launches
        self.assertEqual(first[first.index("--tab-title") + 1], "dev")
        self.assertIn("--type=tab", first)
        self.assertNotIn("--type=tab", second)
        self.assertEqual(second[second.index("--match") + 1], "window_id:42")
        # --dry-run でも 2 人目は同じタブに足す形で見せる（新しいタブを 2 つ作るようには見せない）
        self.klog.unlink()
        dry = self.roster("restore", "--dry-run").stdout
        self.assertEqual(dry.count("--type=tab"), 1, dry)
        self.assertIn("title:^dev$", dry)

    def test_restore_into_maximized_tab_only_adds(self):
        # 統括のタブが最大化中（stack）: restore が起こした役は standby に開き、claude-view rows が統括のタブへ
        # 移すだけ（並べ替え・最大化の解除はしない）。roster は終了コード 0 のまま
        roster = {"version": 1, "saved_at": 1.0, "left": "lead",
                  "tabs": [{"title": "main", "roles": ["lead", "a", "b"], "rows": [["a", "b"]]}],
                  "sessions": {"lead": {"session_id": SID_L, "cwd": "/l"}, "a": {"session_id": SID_A, "cwd": "/a"},
                               "b": {"session_id": SID_B, "cwd": "/b"}}}
        (self.d / "data/roster.json").write_text(json.dumps(roster))
        main = [dict(win(1, "lead", []), is_active=False), dict(win(2, "a", []), is_active=True)]
        tabs = [{"id": 1, "title": "main", "layout": "stack", "windows": main,
                 "groups": [{"id": w["id"], "windows": [w["id"]]} for w in main], "layout_state": {"class": "Stack"}},
                {"id": 2, "title": "standby", "layout": "splits", "windows": [], "groups": [],
                 "layout_state": {"class": "Splits", "pairs": {}}}]
        (self.d / "ls.json").write_text(json.dumps([{"id": 1, "wm_class": "kitty-claude", "tabs": tabs}]))
        added = self.d / "added.json"
        added.write_text(json.dumps(win(7, "b", [])))
        self.env["FAKE_LAUNCH_ADDS"] = str(added)
        r = self.roster("restore")
        self.assertIn("並べ直す: claude-view rows 'a,b'", r.stdout)
        self.assertIn("最大化中（stack）なので並べ替えは省いた", r.stderr)
        calls = [json.loads(x) for x in self.klog.read_text().splitlines()]
        launch = next(c for c in calls if c[:1] == ["launch"])
        self.assertEqual(launch[launch.index("--match") + 1], "id:2")  # 統括のタブでなく standby（id 2）に開く
        after = calls[calls.index(launch) + 1:]
        self.assertIn(["detach-window", "--match", "id:7", "--target-tab", "id:1", "--stay-in-tab"], after)
        self.assertIn(["action", "--match", "id:2", "nth_window", "-1"], after)  # 最大化して見えていた a を前に戻す
        flat = json.dumps(after)
        for bad in ("layout_action", "goto-layout", "focus-window", "close-window", "send-text"):
            self.assertNotIn(bad, flat)

    def pinned_restore(self, ls_roles, main_tab=True):
        cfg = json.loads((self.d / "config.json").read_text())
        cfg["view"]["pinned"] = ["c"]
        (self.d / "config.json").write_text(json.dumps(cfg))
        tabs = ([{"title": "main", "roles": ["lead", "a", "b"], "rows": [["a"], ["b"]]}] if main_tab else []) + [
            {"title": "work", "roles": ["c"]}]
        roster = {"version": 1, "saved_at": 1.0, "left": "lead", "tabs": tabs,
                  "sessions": {r: {"session_id": sid, "cwd": "/" + r}
                               for r, sid in (("lead", SID_L), ("a", SID_A), ("b", SID_B), ("c", SID_C))}}
        if not main_tab:
            roster["tabs"].insert(0, {"title": "main", "roles": ["lead", "a", "b"]})
        (self.d / "data/roster.json").write_text(json.dumps(roster))
        self.write_ls([win(i + 1, r, []) for i, r in enumerate(ls_roles)])
        out = self.roster("restore").stdout
        calls = [json.loads(x) for x in self.klog.read_text().splitlines()]
        tabs_of = {c[c.index("--var") + 1]: (c[c.index("--match") + 1] if "--match" in c else c[c.index("--tab-title") + 1])
                   for c in calls if c[:1] == ["launch"]}
        return out, tabs_of

    def test_restore_pinned_only_uses_equalize(self):
        # 足したのが常時表示だけなら、保存した段組みでなく、いまの並びのまま先頭に置く
        out, tabs_of = self.pinned_restore(["lead", "b", "a"])
        self.assertEqual(tabs_of, {"role=c": "standby"})  # 名簿のタブ（work）でなく standby から前に出す
        self.assertIn("並べ直す: claude-view equalize", out)
        self.assertNotIn("claude-view rows", out)

    def test_restore_pinned_with_row_role_goes_first(self):
        out, tabs_of = self.pinned_restore(["lead", "a"])
        self.assertEqual(set(tabs_of), {"role=b", "role=c"})
        self.assertIn("並べ直す: claude-view rows 'c,a/b'", out)

    def test_restore_pinned_without_rearrange_keeps_roster_tab(self):
        # 統括のタブに段組みが無い（並べ直しが走らない）なら、standby に入れず名簿のタブへ
        out, tabs_of = self.pinned_restore(["lead", "a", "b"], main_tab=False)
        self.assertEqual(tabs_of, {"role=c": "work"})
        self.assertNotIn("並べ直す", out)

    def launch_restore(self, tabs):
        """kitty が無いときの restore を通しで（偽の起動役が socket を作り、ls に開いた役割を載せる）。"""
        cfg = json.loads((self.d / "config.json").read_text())
        cfg["view"]["pinned"] = ["c"]
        (self.d / "config.json").write_text(json.dumps(cfg))
        roles = [r for t in tabs for r in t["roles"]]
        roster = {"version": 1, "saved_at": 1.0, "left": "lead", "tabs": tabs,
                  "sessions": {r: {"session_id": None, "cwd": "/" + r} for r in roles}}
        (self.d / "data/roster.json").write_text(json.dumps(roster))
        sock = self.d / "rt" / f"kitty-{os.getpid()}"
        sock.unlink()
        self.write_ls([win(i + 1, r, []) for i, r in enumerate(roles)])
        launcher = self.d / "bin/launcher"
        launcher.write_text(f"#!/bin/sh\ncp \"$1\" {self.d / 'opened.session'}\ntouch {sock}\n")
        launcher.chmod(0o755)
        self.env["CLAUDE_ROSTER_LAUNCHER"] = str(launcher)
        out = self.roster("restore").stdout
        return out, (self.d / "opened.session").read_text()

    def test_restore_new_kitty_pinned_first(self):
        out, text = self.launch_restore([{"title": "main", "roles": ["lead", "a"], "rows": [["a"]]},
                                         {"title": "work", "roles": ["c"]}])
        self.assertIn("並べ直す: claude-view rows 'c,a'", out)
        self.assertNotIn("new_tab work", text)  # c は統括のタブに開き、元のタブは作らない

    def test_restore_new_kitty_without_rows_tab_does_not_rearrange(self):
        # 段組みのタブが名簿に無ければ、pinned だけの段組みで claude-view rows を走らせない
        out, text = self.launch_restore([{"title": "main", "roles": ["lead"]}, {"title": "work", "roles": ["c"]}])
        self.assertNotIn("並べ直す", out)
        self.assertIn("new_tab work", text)

    def test_restore_without_kitty_writes_session_file(self):
        roster = {"version": 1, "saved_at": 1.0, "left": "lead",
                  "tabs": [{"title": "main", "roles": ["lead", "a"], "rows": [["a"]]}],
                  "sessions": {"lead": {"session_id": SID_L, "cwd": "/l"}, "a": {"session_id": SID_A, "cwd": "/a"}}}
        (self.d / "data/roster.json").write_text(json.dumps(roster))
        (self.d / "rt" / f"kitty-{os.getpid()}").unlink()
        out = self.roster("restore", "--dry-run").stdout
        self.assertIn("kitty が無いので", out)
        self.assertIn(f"claude-wait lead {SID_L}", out)
        self.assertIn("--var role=a", out)

    # -- view.max_rows（利用者「復元のときも2段にそろえてください」） --

    def max_rows_config(self, n=2):
        cfg = json.loads((self.d / "config.json").read_text())
        cfg["view"]["max_rows"] = n
        (self.d / "config.json").write_text(json.dumps(cfg))

    def write_stacked_ls(self, roles):
        """統括 + 右に縦 1 列（1 人 1 段）の偽の kitty。"""
        ws = [win(i + 1, r, []) for i, r in enumerate(["lead"] + roles)]
        ids = [w["id"] for w in ws]
        right = ids[-1]
        for i in reversed(ids[1:-1]):
            right = {"horizontal": False, "one": i, "two": right}
        tabs = [{"id": 1, "title": "main", "windows": ws, "groups": [{"id": i, "windows": [i]} for i in ids],
                 "layout_state": {"class": "Splits", "pairs": {"bias": 0.25, "one": ids[0], "two": right}}}]
        (self.d / "ls.json").write_text(json.dumps([{"id": 1, "wm_class": "kitty-claude", "tabs": tabs}]))

    def three_row_roster(self, extra_sessions=None):
        roster = plain_roster([{"title": "main", "roles": ["lead", "a", "b", "c"], "rows": [["a"], ["b"], ["c"]]}])
        roster["sessions"].update(extra_sessions or {})
        (self.d / "data/roster.json").write_text(json.dumps(roster))
        return roster

    def test_restore_partial_cuts_to_max_rows(self):
        self.three_row_roster()
        self.write_ls([win(1, "lead", []), win(2, "a", [])])
        self.max_rows_config()
        out = self.roster("restore", "--dry-run").stdout
        self.assertIn("並べ直す: claude-view rows 'a,b/c'", out)
        self.max_rows_config(5)  # 上限より少ない段は名簿のまま
        self.assertIn("並べ直す: claude-view rows 'a/b/c'", self.roster("restore", "--dry-run").stdout)

    def test_restore_partial_without_max_rows_keeps_three_rows(self):
        # 明示の null は上限なし（名簿の 3 段のまま）
        self.three_row_roster()
        self.write_ls([win(1, "lead", []), win(2, "a", [])])
        self.assertIn("並べ直す: claude-view rows 'a/b/c'", self.roster("restore", "--dry-run").stdout)

    def drop_max_rows(self):
        cfg = json.loads((self.d / "config.json").read_text())
        cfg["view"].pop("max_rows", None)
        (self.d / "config.json").write_text(json.dumps(cfg))

    def test_restore_partial_default_max_rows_is_two(self):
        # view.max_rows を書かなければ 2: 名簿の 3 段を 2 段に切り直す
        self.three_row_roster()
        self.write_ls([win(1, "lead", []), win(2, "a", [])])
        self.drop_max_rows()
        self.assertIn("並べ直す: claude-view rows 'a,b/c'", self.roster("restore", "--dry-run").stdout)

    def test_restore_new_kitty_default_max_rows_is_two(self):
        # kitty ごと開くときも既定は 2 段: 統括のタブを 2 段に、統括のいないタブも 2 段までに組む
        self.drop_max_rows()
        out, text = self.launch_restore([{"title": "main", "roles": ["lead", "a", "b", "x"], "rows": [["a"], ["b"], ["x"]]},
                                         {"title": "standby", "roles": ["c", "s1", "s2", "s3"]}])
        self.assertIn("並べ直す: claude-view rows 'c,a/b,x'", out)
        st = launch_shape(tab_lines(text, "standby"))
        self.assertEqual([x[0] for x in st if isinstance(x, tuple)], ["s1", "s3", "s2"])

    def test_wake_cuts_to_max_rows(self):
        roster = plain_roster([{"title": "main", "roles": ["lead", "a", "b"], "rows": [["a"], ["b"]]},
                               {"title": "standby", "roles": ["c"]}])
        roster["sessions"]["c"].update(sleeping=True, slept_at=1.0,
                                       sleep_place={"tab": "main", "row": 2, "col": 0, "alone": True})
        (self.d / "data/roster.json").write_text(json.dumps(roster))
        self.write_stacked_ls(["a", "b"])
        self.assertIn("並べ直す: claude-view rows 'a/b/c'", self.roster("wake", "c", "--dry-run").stdout)
        self.max_rows_config()
        self.assertIn("並べ直す: claude-view rows 'a,b/c'", self.roster("wake", "c", "--dry-run").stdout)
        self.drop_max_rows()  # 書かなければ 2
        self.assertIn("並べ直す: claude-view rows 'a,b/c'", self.roster("wake", "c", "--dry-run").stdout)

    def test_restore_new_kitty_cuts_to_max_rows(self):
        self.max_rows_config()
        out, text = self.launch_restore([{"title": "main", "roles": ["lead", "a", "b", "x"], "rows": [["a"], ["b"], ["x"]]},
                                         {"title": "standby", "roles": ["c", "s1", "s2", "s3"]}])
        self.assertIn("並べ直す: claude-view rows 'c,a/b,x'", out)  # pinned の c を先頭に 4 人を 2 段
        self.assertEqual(launch_shape(tab_lines(text, "main"))[:2],
                         [("lead", None, None), ("c", "--location=vsplit", "--bias=67")])  # セッションファイルも同じ 2 段
        st = launch_shape(tab_lines(text, "standby"))
        self.assertEqual([x[0] for x in st if isinstance(x, tuple)], ["s1", "s3", "s2"])  # 2/1 の 2 段で開く
        self.assertIn(("s3", "--location=hsplit", "--bias=50"), st)

    def test_save_keeps_three_rows_with_max_rows(self):
        self.max_rows_config()
        self.write_stacked_ls(["a", "b", "c"])
        self.roster("save")
        self.assertEqual(self.saved()["tabs"][0]["rows"], [["a"], ["b"], ["c"]])  # 保存では切り直さない

    def start_pane(self, role, sid, model):
        """claude-wait で偽の claude を開いたペインを作り、ls にそのプロセスを載せる。"""
        p = self.start_wait(role, sid, "--model", model)
        js = self.wait_until(lambda: self.session_json(sid), what="偽の claude の起動")
        front = js["pid"]
        return p, front

    def test_restart_resumes_in_same_pane_with_new_model(self):
        p, front = self.start_pane("a", SID_A, "opus")
        self.write_ls([win(1, "lead", []),
                       win(2, "a", [proc(p.pid, "python3", "claude-wait", "a", SID_A),
                                    proc(front, "/bin/bash", str(self.d / "bin/claude"), "--resume", SID_A)])])
        out = self.roster("restart", "a", "--model", "haiku", "--cwd", str(self.d / "other")).stdout
        self.assertIn("開き直した", out)
        self.assertEqual(self.lines(), [f"start {SID_A} model=opus cwd={self.d / 'work'}", f"term {SID_A}",
                                        f"start {SID_A} model=haiku cwd={self.d / 'other'}"])
        self.assertIsNone(p.poll())  # claude-wait は同じまま（ペインも同じ）
        self.assertNotEqual(self.session_json()["pid"], front)

    def pane_ls(self, p, front, sid=SID_A, wait_id=SID_A):
        self.write_ls([win(1, "lead", []),
                       win(2, "a", [proc(p.pid, "python3", "claude-wait", "a", wait_id),
                                    proc(front, "/bin/bash", str(self.d / "bin/claude"), "--resume", sid)])])

    def test_restart_twice_and_stale_roster_entry(self):
        p, front = self.start_pane("a", SID_A, "opus")
        self.pane_ls(p, front)
        self.roster("save")
        self.roster("restart", "a", "--model", "haiku")
        js = self.wait_until(lambda: (lambda j: j if j and j["pid"] != front else None)(self.session_json()), what="1 回目")
        self.pane_ls(p, js["pid"])
        # 2 回目: 同じ claude-wait で、また開き直せる（モデルの指定が無ければ、いまのモデルのまま）
        self.roster("restart", "a")
        self.wait_until(lambda: len(self.lines()) == 5, what="2 回目")
        self.assertEqual(self.lines()[-1], f"start {SID_A} model=haiku cwd={self.d / 'work'}")
        # 名簿の ID が違う（保存のあとにセッションが替わった）なら、名簿のフォルダは使わない
        roster = self.saved()
        roster["sessions"]["a"].update(session_id=SID_B, cwd=str(self.d / "other"), model="fable")
        (self.d / "data/roster.json").write_text(json.dumps(roster))
        js = self.session_json()
        self.pane_ls(p, js["pid"])
        self.roster("restart", "a")
        self.wait_until(lambda: len(self.lines()) == 7, what="3 回目")
        self.assertEqual(self.lines()[-1], f"start {SID_A} model=haiku cwd={self.d / 'work'}")

    def test_restart_after_clear(self):
        # claude-wait は SID_A で開いたが、/clear で SID_C になった（JSON の ID が変わる）
        p, front = self.start_pane("a", SID_A, "opus")
        f = self.d / "sessions" / f"{front}.json"
        f.write_text(json.dumps(dict(json.loads(f.read_text()), sessionId=SID_C)))
        self.pane_ls(p, front)
        out = self.roster("restart", "a").stdout
        self.assertIn("開き直した", out)
        self.assertEqual(self.lines()[-1], f"start {SID_C} model=opus cwd={self.d / 'work'}")  # いまの会話に戻る

    def test_broken_roster_does_not_stop_autosave(self):
        (self.d / "data/roster.json").write_text("{broken")
        self.write_ls([win(1, "lead", []), win(2, "a", [])])
        self.roster("save", "--auto")
        self.assertEqual(self.saved()["tabs"][0]["rows"], [["a"]])
        self.assertTrue((self.d / "data/roster.json.bad").exists())

    def test_autosave_skips_when_lead_missing(self):
        self.write_ls([win(1, "lead", []), win(2, "a", [])])
        self.roster("save")
        self.write_ls([win(2, "a", [])])
        self.roster("save", "--auto")
        self.assertIn("lead", self.saved()["sessions"])
        self.assertEqual(self.saved()["tabs"][0]["rows"], [["a"]])

    def test_restart_refuses_busy_and_foreign(self):
        (self.d / "status").write_text("busy")
        p, front = self.start_pane("a", SID_A, "opus")
        self.write_ls([win(1, "lead", []),
                       win(2, "a", [proc(p.pid, "python3", "claude-wait", "a", SID_A),
                                    proc(front, "/bin/bash", str(self.d / "bin/claude"), "--resume", SID_A)])])
        r = self.roster("restart", "a", ok=(3,))
        self.assertIn("idle でない", r.stderr)
        f = self.d / "sessions" / f"{front}.json"
        f.write_text(json.dumps(dict(json.loads(f.read_text()), status="idle")))
        # claude-wait から開かれていない claude（親が違う）は止めない
        other = subprocess.Popen(["sleep", "60"]); self.procs.append(other)
        self.write_ls([win(1, "lead", []),
                       win(2, "a", [proc(other.pid, "python3", "claude-wait", "a", SID_A),
                                    proc(front, "/bin/bash", str(self.d / "bin/claude"), "--resume", SID_A)])])
        r = self.roster("restart", "a", ok=(3,))
        self.assertIn("claude-wait から開かれていない", r.stderr)
        self.assertEqual(self.lines(), [f"start {SID_A} model=opus cwd={self.d / 'work'}"])  # 一度も止めていない
        self.assertFalse((self.d / "rt/claude-wait" / f"{SID_A}.next").exists())

    def write_state(self, sid, rec):
        d = self.d / "rt/claude-state"
        d.mkdir(exist_ok=True)
        (d / f"{sid}.json").write_text(json.dumps(dict(rec, session_id=sid)))

    def test_restart_waiting_for_answer_is_reopened(self):
        # 問いを残して手を止めた（claude-state waiting）セッション: 何も実行していないので開き直す
        p, front = self.start_pane("a", SID_A, "opus")
        self.pane_ls(p, front)
        self.write_state(SID_A, asked())
        out = self.roster("restart", "a", "--model", "haiku").stdout
        self.assertIn("セッションが付けた待ち（claude-state waiting）は、開き直すと外れる", out)
        self.assertIn("開き直した", out)
        self.assertEqual(self.lines(), [f"start {SID_A} model=opus cwd={self.d / 'work'}", f"term {SID_A}",
                                        f"start {SID_A} model=haiku cwd={self.d / 'work'}"])

    def test_restart_waiting_with_pending_has_no_mark_note(self):
        p, front = self.start_pane("a", SID_A, "opus")
        self.pane_ls(p, front)
        self.write_state(SID_A, asked(pending=PENDING))  # 判断待ちは resume で戻るので、待受中の色も戻る
        out = self.roster("restart", "a", "--dry-run").stdout
        self.assertNotIn("開き直すと外れる", out)
        self.assertIn("を止めて", out)

    def test_restart_refuses_waiting_kinds_that_stay(self):
        p, front = self.start_pane("a", SID_A, "opus")
        self.pane_ls(p, front)
        cases = [(asked(waits={"manual:login": {"kind": "manual", "at": 1, "hold": True, "expires": 9e9}}),
                  "名前つきの待ち（login）"),
                 (asked(waits={"perm:main:x": {"kind": "permission", "at": 1}}), "許可の確認"),
                 (asked(main=True), "本体か背景のサブエージェントが動いている"),
                 ({"state": "working", "main": True}, "claude-state=working")]
        for rec, why in cases:
            self.write_state(SID_A, rec)
            r = self.roster("restart", "a", ok=(3,))
            self.assertIn(why, r.stderr)
        # sessions の status が idle でなければ、ふつうの問いの待ちでも断る
        self.write_state(SID_A, asked())
        f = self.d / "sessions" / f"{front}.json"
        f.write_text(json.dumps(dict(json.loads(f.read_text()), status="busy")))
        r = self.roster("restart", "a", ok=(3,))
        self.assertIn("idle でない（status=busy）", r.stderr)
        self.assertEqual(self.lines(), [f"start {SID_A} model=opus cwd={self.d / 'work'}"])  # 一度も止めていない
        self.assertFalse((self.d / "rt/claude-wait" / f"{SID_A}.next").exists())

    def test_restart_recheck_uses_the_same_waiting_rule(self):
        # 1 回目の確認は待受中（ふつうの問い）で通り、止める直前に許可の確認が出た: やめる
        p, front = self.start_pane("a", SID_A, "opus")
        self.pane_ls(p, front)
        self.write_state(SID_A, asked())
        sf = self.d / "rt/claude-state" / f"{SID_A}.json"
        perm = dict(asked(waits={"perm:main:x": {"kind": "permission", "at": 1}}), session_id=SID_A)
        self.recheck_hook(f"json.dump({perm!r}, open({str(sf)!r}, 'w'))\n")
        r = self.roster("restart", "a", ok=(3,))
        self.assertIn("止める直前に状態が変わった", r.stderr)
        self.assertEqual(self.lines(), [f"start {SID_A} model=opus cwd={self.d / 'work'}"])
        self.assertFalse((self.d / "rt/claude-wait" / f"{SID_A}.next").exists())
        # 1 回目は idle、止める直前に待受中（ふつうの問い）になった: 同じ規則なので止めて開き直す
        sf.write_text(json.dumps({"state": "idle", "session_id": SID_A}))
        waiting = dict(asked(), session_id=SID_A)
        self.recheck_hook(f"json.dump({waiting!r}, open({str(sf)!r}, 'w'))\n")
        out = self.roster("restart", "a").stdout
        self.assertIn("開き直した", out)
        self.assertEqual(self.lines()[1:], [f"term {SID_A}", f"start {SID_A} model=opus cwd={self.d / 'work'}"])

    # -- 背景に移った会話（← や /bg）の restart --

    def parked_setup(self, bg_status="idle", host_alive=True, stop_mode="ok"):
        """claude-wait で開いた前面（SID_A、parkedJobId）と、daemon の中の host（SID_N、kind=bg）の組を作る。
        host は偽の claude stop（FAKE_STOP_MODE）で止める。開き直したあとの claude の kind・name は、あとで
        self.d/kind・self.d/name を書けば変わる（claude-wait の環境は起動のときに決まるので、先に渡しておく）。"""
        self.env.update(FAKE_KIND_FILE=str(self.d / "kind"), FAKE_NAME_FILE=str(self.d / "name"))
        p, front = self.start_pane("a", SID_A, "opus")
        f = self.d / "sessions" / f"{front}.json"
        f.write_text(json.dumps(dict(json.loads(f.read_text()), parkedJobId=JOB)))
        host = self.detached("sh", "-c", "exec sleep 60")
        st = self.wait_until(lambda: (lambda t: t if t.split()[0] == "S" else None)(
            Path(f"/proc/{host}/stat").read_text().rsplit(")", 1)[1]), what="host の起動").split()[19]
        if not host_alive:
            st = str(int(st) + 1)  # procStart が合わない = 死んだ host の古い記録（pid の再利用）
        self.write_host(host, st, bg_status)
        stop = self.d / "bin/claude-stop"
        stop.write_text(FAKE_CLAUDE_STOP)
        stop.chmod(0o755)
        self.stop_log = self.d / "stop.log"
        self.env.update(CLAUDE_ROSTER_CLAUDE=str(stop), FAKE_STOP_LOG=str(self.stop_log), FAKE_STOP_MODE=stop_mode,
                        FAKE_STOP_HOST=str(host), FAKE_STOP_FRONT=str(front), FAKE_STOP_FRONT_JSON=str(f),
                        FAKE_STOP_NEW=SID_N, FAKE_STOP_WAITER=str(p.pid), CLAUDE_ROSTER_RESTART_REOPEN_WAIT="2")
        self.pane_ls(p, front)
        return p, front, host

    def write_host(self, host, st, status="idle", **kw):
        rec = {"pid": host, "sessionId": SID_N, "procStart": st, "status": status, "kind": "bg", "jobId": JOB,
               "cwd": str(self.d / "work")}
        rec.update(kw)
        (self.d / "sessions" / f"{host}.json").write_text(json.dumps(rec))

    def stops(self):
        return [json.loads(x) for x in self.stop_log.read_text().splitlines()] if self.stop_log.exists() else []

    def gone(self, pid):
        stat = Path(f"/proc/{pid}/stat")
        try:
            return stat.read_text().rsplit(")", 1)[1].split()[0] in ("Z", "X")
        except (OSError, IndexError):
            return True

    def recheck_hook(self, body):
        """止める直前の確認の前（.next を書いたあと）に、状態を変える試験用の差し込み。"""
        hook = self.d / "bin/restart-hook"
        hook.write_text("#!/usr/bin/env python3\nimport json, os, signal, sys\n" + body)
        hook.chmod(0o755)
        self.env["CLAUDE_ROSTER_RESTART_TEST_HOOK"] = str(hook)

    def assert_untouched(self, host, front):
        """何も止めていない: claude stop を呼んでいない、host と前面が生きている、続きの指示が残っていない。"""
        self.assertEqual(self.stops(), [])
        self.assertFalse(self.gone(host))
        self.assertNotIn(f"term {SID_A}", self.lines())
        self.assertFalse((self.d / "rt/claude-wait" / f"{SID_A}.next").exists())

    def test_restart_parked_dry_run(self):
        p, front, host = self.parked_setup()
        for extra in ((), ("--allow-bg",)):
            with self.subTest(extra=extra):
                out = self.roster("restart", "a", "--dry-run", *extra).stdout
                self.assertIn("背景に移った会話（前面は aaaaaaaa、続きは bbbbbbbb）", out)
                self.assertIn(f"host（pid {host}。claude stop {JOB}）", out)
                self.assertIn(f"前面（pid {front}）", out)
                self.assertEqual("--allow-bg" in out, not extra)  # 付けていなければ、実行に要ると添える
        self.assert_untouched(host, front)
        # 保護するプロセスが動いていても、restart は計画も実行も変わらない（1 人を開き直すだけで、窓は動かさない）
        guarded = subprocess.Popen(["sleep", "61.345"]); self.procs.append(guarded)
        (self.d / "config.json").write_text(json.dumps({"view": {"left": "lead", "max_rows": None, "guard": ["^sleep 61\\.345"]}}))
        out = self.roster("restart", "a", "--dry-run", "--allow-bg").stdout
        self.assertNotIn("保護するプロセス", out)
        self.assertIn("続きは bbbbbbbb", out)
        self.assert_untouched(host, front)
        self.assertIn("開き直した", self.roster("restart", "a", "--allow-bg").stdout)

    def test_restart_parked_refusals(self):
        p, front, host = self.parked_setup(bg_status="busy")
        # 前面の JSON は idle でも、背景の host が busy なら断る
        r = self.roster("restart", "a", "--allow-bg", ok=(3,))
        self.assertIn("idle でない（status=busy）", r.stderr)
        st = Path(f"/proc/{host}/stat").read_text().rsplit(")", 1)[1].split()[19]
        self.write_host(host, st)
        r = self.roster("restart", "a", ok=(3,))
        self.assertIn("--allow-bg を付ける", r.stderr)
        # 前面が busy・前面（古い ID）の claude-state が working
        f = self.d / "sessions" / f"{front}.json"
        idle = json.loads(f.read_text())
        f.write_text(json.dumps(dict(idle, status="busy")))
        r = self.roster("restart", "a", "--allow-bg", ok=(3,))
        self.assertIn("前面の claude は idle でない（status=busy）", r.stderr)
        f.write_text(json.dumps(idle))
        cs = self.d / "rt/claude-state"
        cs.mkdir(exist_ok=True)
        (cs / f"{SID_A}.json").write_text(json.dumps({"state": "working"}))
        r = self.roster("restart", "a", "--allow-bg", ok=(3,))
        self.assertIn("前面の claude は idle でない（claude-state=working）", r.stderr)
        (cs / f"{SID_A}.json").unlink()
        # host の pid をほかのセッションも持っている: 理由に合う文で断る
        other = self.d / "sessions" / "other.json"
        other.write_text(json.dumps({"pid": host, "sessionId": SID_D, "procStart": st, "kind": "bg", "jobId": "dddddddd"}))
        r = self.roster("restart", "a", "--allow-bg", ok=(3,))
        self.assertIn("ほかのセッションも持っている", r.stderr)
        self.assertNotIn("--allow-bg を付けたときだけ", r.stderr)
        other.unlink()
        # 前面が claude-wait の子でない（ペインの claude-wait が別のプロセス）: 止めない
        stray = subprocess.Popen(["sleep", "60"]); self.procs.append(stray)
        self.write_ls([win(1, "lead", []),
                       win(2, "a", [proc(stray.pid, "python3", "claude-wait", "a", SID_A),
                                    proc(front, "/bin/bash", str(self.d / "bin/claude"), "--resume", SID_A)])])
        r = self.roster("restart", "a", "--allow-bg", ok=(3,))
        self.assertIn("claude-wait から開かれていない", r.stderr)
        self.assert_untouched(host, front)

    def test_restart_parked_recheck_host_pid_replaced(self):
        p, front, host = self.parked_setup()
        other = self.detached("sh", "-c", "exec sleep 60")
        self.wait_until(lambda: Path(f"/proc/{other}/stat").read_text().rsplit(")", 1)[1].split()[0] == "S", what="起動")
        ost = Path(f"/proc/{other}/stat").read_text().rsplit(")", 1)[1].split()[19]
        hf = self.d / "sessions" / f"{host}.json"
        self.recheck_hook(f"""d = json.load(open({str(hf)!r}))
os.remove({str(hf)!r})
d.update(pid={other}, procStart={ost!r})
json.dump(d, open({str(self.d / 'sessions' / f'{other}.json')!r}, "w"))
""")
        r = self.roster("restart", "a", "--allow-bg", ok=(3,))
        self.assertIn("止める直前に状態が変わった", r.stderr)
        self.assert_untouched(host, front)
        self.assertFalse(self.gone(other))

    def test_restart_parked_recheck_front_busy(self):
        p, front, host = self.parked_setup()
        f = self.d / "sessions" / f"{front}.json"
        self.recheck_hook(f"""d = json.load(open({str(f)!r}))
d["status"] = "busy"
json.dump(d, open({str(f)!r}, "w"))
""")
        r = self.roster("restart", "a", "--allow-bg", ok=(3,))
        self.assertIn("止める直前に状態が変わった", r.stderr)
        self.assert_untouched(host, front)

    def test_restart_parked_recheck_front_gone(self):
        p, front, host = self.parked_setup()
        # 前面が消えた（SIGKILL。記録は残る）。claude-wait は続きの指示を読んで host の終わりを待つが、host は止めない
        self.recheck_hook(f"os.kill({front}, signal.SIGKILL)\n")
        r = self.roster("restart", "a", "--allow-bg", ok=(3,))
        self.assertIn("止める直前に状態が変わった", r.stderr)
        self.assertEqual(self.stops(), [])
        self.assertFalse(self.gone(host))
        self.assertFalse((self.d / "rt/claude-wait" / f"{SID_A}.next").exists())

    def test_restart_parked_claude_stop_fails(self):
        for mode, msg in (("fail", "終了コード 1: No session matching"), ("hang", "終わらなかった"),
                          ("nokill", "止まらなかった")):
            with self.subTest(mode=mode):
                p, front, host = self.parked_setup(stop_mode=mode)
                r = self.roster("restart", "a", "--allow-bg", "--timeout", "1", ok=(1,))
                self.assertIn(msg, r.stderr)
                self.assertIn("前面は止めていない", r.stderr)
                self.assertFalse((self.d / "rt/claude-wait" / f"{SID_A}.next").exists())  # 続きの指示は消す
                self.assertEqual([s["argv"] for s in self.stops()], [["stop", JOB]])
                self.assertFalse(self.gone(host))
                self.assertNotIn(f"term {SID_A}", self.lines())  # 前面には合図を送っていない
                self.assertIsNone(p.poll())
                p.kill(); p.wait()
                for pid in (front, host):
                    subprocess.run(["kill", "-9", str(pid)], capture_output=True)
                for x in list((self.d / "sessions").glob("*.json")) + [self.stop_log, self.log]:
                    x.unlink(missing_ok=True)

    def test_restart_parked_reopens_new_id_and_save_records_it(self):
        p, front, host = self.parked_setup()
        (self.d / "name").write_text("a-f9")  # 開き直した会話の名前が変わる（実物で 1 例）
        self.roster("save")
        self.assertEqual(self.saved()["sessions"]["a"]["session_id"], SID_A)  # 保存は前面の古い ID（直す前の穴）
        orig = self.d / "rt/claude-wait" / f"{SID_A}.next"
        out = self.roster("restart", "a", "--allow-bg", "--model", "haiku").stdout
        self.assertIn("続きは bbbbbbbb", out)
        self.assertIn("開き直した", out)
        self.assertIn("名前が a-f9 になった。/rename a を", out)
        # host は claude stop <jobId> で、前面より先に止めた（呼んだときは前面がまだ生きていた）
        # 開き直すフォルダで動かした
        self.assertEqual(self.stops(), [{"argv": ["stop", JOB], "config_dir": None, "cwd": str(self.d / "work"),
                                         "front_alive": True}])
        self.assertTrue(self.gone(host))
        self.assertIn(f"term {SID_A}", self.lines())
        # claude-wait が、新しい ID を、余計な引数なしで前面に開き直した（.next は読まれて消えている）
        self.assertEqual(self.lines()[-1], f"start {SID_N} model=haiku cwd={self.d / 'work'}")
        self.assertFalse(orig.exists())
        self.assertIsNone(p.poll())  # claude-wait は同じまま
        (self.d / "sessions" / f"{host}.json").unlink()  # 止めた host の古い記録（restart は procStart で除いている）
        js = self.session_json(SID_N)
        self.assertNotIn(js["pid"], (front, host))
        # 次の保存で、名簿の ID は新しい ID になる
        self.pane_ls(p, js["pid"], sid=SID_N)
        self.roster("save")
        self.assertEqual(self.saved()["sessions"]["a"]["session_id"], SID_N)

    def test_restart_parked_claude_stop_gets_front_config_dir(self):
        # 前面の claude が CLAUDE_CONFIG_DIR を持つ（プロジェクトごとの置き場）: claude stop にも同じ値を渡す。
        # roster 自身の環境には無いので、渡し忘れると偽の claude stop には届かない
        cfg = self.d / "cfg"
        cfg.mkdir()
        self.env["CLAUDE_CONFIG_DIR"] = str(cfg)
        p, front, host = self.parked_setup()
        self.env.pop("CLAUDE_CONFIG_DIR")
        self.roster("restart", "a", "--allow-bg")
        self.assertEqual([s["config_dir"] for s in self.stops()], [str(cfg)])

    def test_restart_parked_front_not_child_after_host_stop(self):
        # host を止めたあと、前面が claude-wait の子でなくなっていた: 前面には合図を送らず、続きの指示を消して 1
        p, front, host = self.parked_setup(stop_mode="orphan-front")
        r = self.roster("restart", "a", "--allow-bg", "--timeout", "3", ok=(1,))
        self.assertIn("claude-wait の子でないので止めない", r.stderr)
        self.assertIn("続きの指示は消した", r.stderr)
        self.assertTrue(self.gone(host))
        self.assertFalse(self.gone(front))
        self.assertNotIn(f"term {SID_A}", self.lines())
        self.assertFalse((self.d / "rt/claude-wait" / f"{SID_A}.next").exists())

    def test_restart_parked_reopened_as_bg_is_not_success(self):
        # 開き直した記録が kind=bg（背景の job につなぎ直した）なら、前面に開いたことにしない
        p, front, host = self.parked_setup()
        (self.d / "kind").write_text("bg")
        r = self.roster("restart", "a", "--allow-bg", "--timeout", "5", ok=(1,))
        self.assertIn("開き直したのを確認できない", r.stderr)
        self.wait_until(lambda: len(self.lines()) == 3, what="開き直し")
        self.assertEqual(self.lines()[-1], f"start {SID_N} model=opus cwd={self.d / 'work'}")
        self.assertFalse((self.d / "rt/claude-wait" / f"{SID_A}.next").exists())

    def test_restart_parked_front_with_new_id_is_not_reopened(self):
        # host を止めたとき、残った前面の記録が新しい ID になっても（前面は TERM で終わらない）、開き直したとは数えない。
        # 続きの指示は消す（あとで人が前面を終えたときに、勝手に別の ID が開かないように）
        self.env["FAKE_IGNORE_TERM"] = "1"
        p, front, host = self.parked_setup(stop_mode="front-json")
        r = self.roster("restart", "a", "--allow-bg", "--timeout", "3", ok=(1,))
        self.assertIn("開き直したのを確認できない", r.stderr)
        self.assertIn(f"ignored {SID_A}", self.lines())  # 前面には合図を送った
        self.assertTrue(self.gone(host))
        self.assertFalse((self.d / "rt/claude-wait" / f"{SID_A}.next").exists())

    def test_restart_parked_pair_without_live_host_is_ordinary(self):
        # parkedJobId はあるが、組の host が死んでいる: いままでどおり前面を止めて、古い ID を開き直す
        p, front, host = self.parked_setup(host_alive=False)
        out = self.roster("restart", "a").stdout
        self.assertNotIn("背景に移った会話", out)
        self.assertIn("開き直した", out)
        self.assertIn("/rename a が要るかもしれない", out)  # ふつうのペインの案内は前と同じ
        self.assertEqual(self.lines()[-1], f"start {SID_A} model=opus cwd={self.d / 'work'}")
        self.assertFalse(self.gone(host))  # host の pid には触らない
        self.assertEqual(self.stops(), [])

    # -- sleep / wake --

    def test_wait_exit_instruction_ends_without_shell(self):
        hook = self.d / "bin/hook"
        waiter_file = self.d / "rt/claude-wait" / f"{SID_A}.waiter"
        hook.write_text(f"""#!/usr/bin/env python3
import json, sys, time
sys.path.insert(0, {str(ROOT / 'lib')!r})
import roster
pid = json.load(open({str(waiter_file)!r}))["pid"]
json.dump(roster.exit_payload(pid, {SID_A!r}, time.time()), open({str(self.d / 'rt/claude-wait' / (SID_A + '.next'))!r}, "w"))
""")
        hook.chmod(0o755)
        self.env.update(FAKE_HOOK=str(hook), FAKE_ONESHOT="1")
        p = self.start_wait("t", SID_A)
        p.wait(timeout=20)
        out = p.stdout.read().decode()
        self.assertEqual(p.returncode, 0)
        self.assertEqual(len(self.lines()), 1)  # 開き直さない
        self.assertIn("寝かせました。起こすには: claude-roster wake t", out)
        self.assertNotIn("claude が終了しました", out)  # シェルに戻る道を通らない
        self.assertFalse(waiter_file.exists())
        self.assertFalse((self.d / "rt/claude-wait" / f"{SID_A}.next").exists())

    def sleep_ls(self, a_procs):
        # keep: FAKE_LS_AUTOCLOSE で、中のプロセスを書いていない統括と b のペインまで閉じないように
        self.write_ls([dict(win(1, "lead", []), keep=True), win(2, "a", a_procs), dict(win(3, "b", []), keep=True)])

    def kcalls(self):
        return [json.loads(x) for x in self.klog.read_text().splitlines()] if self.klog.exists() else []

    def test_sleep_wake_roundtrip_with_claude_wait(self):
        self.env.update(FAKE_LS_LIVE="1", FAKE_LS_AUTOCLOSE="1")
        # restore は全部のプロセスのコマンド行で二重開きを見るので、同時に走るほかのテストと ID が重ならないように
        sid = str(uuid.uuid4())
        p, front = self.start_pane("a", sid, "opus")
        self.sleep_ls([proc(p.pid, "python3", "claude-wait", "a", sid),
                       proc(front, "/bin/bash", str(self.d / "bin/claude"), "--resume", sid, "--model", "opus")])
        self.roster("save")
        out = self.roster("sleep", "a").stdout
        self.assertIn("寝かせた: a", out)
        self.assertIn("claude-wait にシェルへ戻らず終わるよう伝える", out)
        p.wait(timeout=15)
        self.assertIn("寝かせました", p.stdout.read().decode())  # claude-wait はシェルに戻らずに終わった
        self.assertEqual(self.lines(), [f"start {sid} model=opus cwd={self.d / 'work'}", f"term {sid}"])
        # claude-wait が終わってペインが自分で閉じたので、close-window は送らない
        self.assertFalse([c for c in self.kcalls() if c[:1] == ["close-window"]])
        self.assertIn("並べ直す: claude-view equalize", out)
        r = self.saved()
        e = r["sessions"]["a"]
        self.assertTrue(e["sleeping"])
        self.assertIsInstance(e["slept_at"], float)
        self.assertEqual((e["session_id"], e["cwd"], e["model"]), (sid, str(self.d / "work"), "opus"))
        self.assertEqual(e["sleep_place"], {"tab": "main", "row": 0, "col": 0, "alone": True})
        self.assertEqual(r["tabs"][0]["rows"], [["b"]])
        # 自動の保存でも手の保存でも、keep_absent_hours が 0 でも消えない
        cfg = json.loads((self.d / "config.json").read_text())
        cfg["roster"] = {"keep_absent_hours": 0}
        (self.d / "config.json").write_text(json.dumps(cfg))
        for args in (("save", "--auto"), ("save",), ("save", "--auto")):
            self.roster(*args)
            e2 = self.saved()["sessions"]["a"]
            self.assertTrue(e2.get("sleeping"), args)
            self.assertEqual(e2["slept_at"], e["slept_at"])
        self.assertEqual(self.saved()["tabs"][0]["rows"], [["b"]])
        self.assertIn("a: 寝ている（", self.roster("status").stdout)
        self.assertIn("寝ている（", self.roster("show").stdout)
        # restore では開かない。--include-sleeping か名指しなら開く
        self.klog.unlink()
        out = self.roster("restore").stdout
        self.assertIn("開かない: a: 寝かせてある", out)
        self.assertFalse([c for c in self.kcalls() if c[:1] == ["launch"]])
        self.assertIn("足す: a", self.roster("restore", "--include-sleeping", "--dry-run").stdout)
        self.assertIn("足す: a", self.roster("restore", "a", "--dry-run").stdout)
        self.assertNotIn("launch", json.dumps(self.kcalls()))  # --dry-run は開かない
        self.assertTrue(self.saved()["sessions"]["a"]["sleeping"])  # restore の --dry-run では印を外さない
        # wake: claude-wait の形で同じ会話を開き、元の段組みの位置に戻して並べ直す
        out = self.roster("wake", "a").stdout
        launches = [c for c in self.kcalls() if c[:1] == ["launch"]]
        self.assertEqual(len(launches), 1, out)
        la = launches[0]
        self.assertIn("role=a", la)
        self.assertEqual(la[la.index("--cwd") + 1], str(self.d / "work"))
        self.assertEqual(shlex.split(la[-1]), ["claude-wait", "a", sid, "--model", "opus"])
        self.assertIn("standby", la)  # restore で 1 人を足すときと同じく standby から claude-view rows で前に出す
        self.assertIn("並べ直す: claude-view rows 'a/b'", out)
        self.assertIn("起こした: a", out)
        r = self.saved()
        for k in R.SLEEP_KEYS:
            self.assertNotIn(k, r["sessions"]["a"])
        self.assertEqual(r["tabs"][0]["rows"], [["a"], ["b"]])
        self.roster("wake", "a", ok=(1,))  # もう寝ていない

    def test_sleep_with_previous_claude_wait_closes_its_shell(self):
        # 前の版（v0.7.4）の claude-wait: 「終わる」の指示を断ってシェルに戻る。開き直さず、残ったシェルを閉じる。
        # git の履歴でなく写しから動かす（CI の checkout は履歴を 1 つしか取らない）。lib も写しのもの（前の版の read_next）
        old = ROOT / "tests/fixtures/claude-wait-0.7.4"
        self.assertIn("v0.7.4", (old / "bin/claude-wait").read_text().splitlines()[1])
        shell = self.d / "oldbin/bash"  # 戻る先のシェル（本物の bash。HOME を仮のものにして、入力を開いたままにする）
        shell.parent.mkdir()
        shell.symlink_to(shutil.which("bash"))
        self.env.update(FAKE_LS_LIVE="1", FAKE_LS_REAL_CMDLINE="1", SHELL=str(shell), HOME=str(self.d))
        self.env.pop("CLAUDE_WAIT_NO_SHELL")
        p = subprocess.Popen([sys.executable, str(old / "bin/claude-wait"), "a", SID_A, "--model", "opus"], env=self.env,
                             cwd=self.d / "work", stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.PIPE)
        self.procs.append(p)
        front = self.wait_until(lambda: self.session_json(SID_A), what="偽の claude の起動")["pid"]
        self.sleep_ls([proc(p.pid, "python3", "claude-wait"), proc(front, "claude")])  # コマンド行は /proc から読み直す
        out = self.roster("sleep", "a").stdout
        self.assertIn("claude-wait にシェルへ戻らず終わるよう伝える", out)  # .waiter はあるので指示は書く
        self.assertIn("寝かせた: a", out)
        self.assertEqual(self.lines(), [f"start {SID_A} model=opus cwd={self.d / 'work'}", f"term {SID_A}"])  # 開き直さない
        self.assertEqual(Path(f"/proc/{p.pid}/cmdline").read_text().split("\0")[0], str(shell))  # シェルに戻った
        self.assertEqual([c for c in self.kcalls() if c[:1] == ["close-window"]],
                         [["close-window", "--match", "id:2", "--ignore-no-match"]])
        self.assertTrue(self.saved()["sessions"]["a"]["sleeping"])
        self.assertFalse((self.d / "rt/claude-wait" / f"{SID_A}.next").exists())

    def test_sleep_force_skips_idle_check(self):
        self.env.update(FAKE_LS_LIVE="1", FAKE_LS_AUTOCLOSE="1")
        (self.d / "status").write_text("busy")
        p, front = self.start_pane("a", SID_A, "opus")
        self.sleep_ls([proc(p.pid, "python3", "claude-wait", "a", SID_A),
                       proc(front, "/bin/bash", str(self.d / "bin/claude"), "--resume", SID_A)])
        self.roster("sleep", "a", ok=(3,))
        out = self.roster("sleep", "a", "--force").stdout
        self.assertIn("寝かせた: a", out)
        self.assertEqual(self.lines()[-1], f"term {SID_A}")
        self.assertTrue(self.saved()["sessions"]["a"]["sleeping"])

    def set_view(self, **view):
        (self.d / "config.json").write_text(json.dumps({"view": dict({"left": "lead", "max_rows": None, "guard": []}, **view)}))

    def a_pane(self):
        p, front = self.start_pane("a", SID_A, "opus")
        self.sleep_ls([proc(p.pid, "python3", "claude-wait", "a", SID_A),
                       proc(front, "/bin/bash", str(self.d / "bin/claude"), "--resume", SID_A)])
        return p

    def assert_not_slept(self, p):
        self.assertEqual(self.lines(), [f"start {SID_A} model=opus cwd={self.d / 'work'}"])  # 一度も止めていない
        self.assertFalse([c for c in self.kcalls() if c[:1] == ["close-window"]])
        self.assertFalse((self.d / "data/roster.json").exists())  # 名簿も書いていない
        self.assertFalse((self.d / "rt/claude-wait" / f"{SID_A}.next").exists())
        self.assertIsNone(p.poll())

    def test_sleep_refuses_tab_lead_unless_forced(self):
        # view.leads（タブごとの統括）は view.left と同じく exit 3 で断る。--dry-run も同じ判定。--force で通す
        self.set_view(leads=["dev-b", "a"])
        p = self.a_pane()
        for extra in ((), ("--dry-run",)):
            err = self.roster("sleep", "a", *extra, ok=(3,)).stderr
            self.assertIn("a はタブごとの統括（view.leads）なので寝かせない（--force で寝かせる）", err)
        self.assertIn("を止めてペイン", self.roster("sleep", "a", "--force", "--dry-run").stdout)
        self.assert_not_slept(p)

    def test_sleep_force_sleeps_tab_lead(self):
        self.env.update(FAKE_LS_LIVE="1", FAKE_LS_AUTOCLOSE="1")
        self.set_view(leads=["a"])
        self.a_pane()
        self.assertIn("寝かせた: a", self.roster("sleep", "a", "--force").stdout)
        self.assertEqual(self.lines()[-1], f"term {SID_A}")
        self.assertTrue(self.saved()["sessions"]["a"]["sleeping"])

    def test_sleep_tab_lead_edge_configs(self):
        # 同じ役割を 2 度書いても断る（設定で 1 つにまとまる）。空の leads・leads の無い設定では今までどおり（dry-run で通る）
        p = self.a_pane()
        self.set_view(leads=["a", "a"])
        self.assertIn("タブごとの統括", self.roster("sleep", "a", "--dry-run", ok=(3,)).stderr)
        self.set_view(leads="a")  # 文字列 1 つの形も
        self.assertIn("タブごとの統括", self.roster("sleep", "a", "--dry-run", ok=(3,)).stderr)
        for view in ({"leads": []}, {"leads": ["dev-b"]}, {}):
            self.set_view(**view)
            self.assertIn("を止めてペイン", self.roster("sleep", "a", "--dry-run").stdout)
        # view.left と同じ役割を leads に書いても、view.left として --force でも断る（今までどおり）
        self.set_view(leads=["lead"])
        for extra in ((), ("--force",)):
            err = self.roster("sleep", "lead", *extra, ok=(3,)).stderr
            self.assertIn("lead は統括（view.left）なので寝かせない", err)
        # 常時表示と leads の両方なら、常時表示として --force でも断る
        self.set_view(leads=["a"], pinned=["a"])
        self.assertIn("常時表示", self.roster("sleep", "a", "--force", ok=(3,)).stderr)
        self.assert_not_slept(p)

    def test_sleep_ls_failing_keeps_roster(self):
        # claude を止めたあと kitten @ ls が失敗し続ける: 閉じたか確かめられないので、閉じず名簿も変えない
        fail = self.d / "ls-fail"
        self.env.update(FAKE_LS_LIVE="1", FAKE_TERM_TOUCH=str(fail), FAKE_LS_FAIL_FILE=str(fail))
        p, front = self.start_pane("a", SID_A, "opus")
        self.sleep_ls([proc(p.pid, "python3", "claude-wait", "a", SID_A),
                       proc(front, "/bin/bash", str(self.d / "bin/claude"), "--resume", SID_A)])
        r = self.roster("sleep", "a", "--timeout", "1", ok=(1,))
        self.assertIn("ls に失敗し続けて", r.stderr)
        self.assertNotIn("claude か claude-wait かシェル以外", r.stderr)
        self.assertFalse([c for c in self.kcalls() if c[:1] == ["close-window"]])
        self.assertFalse((self.d / "data/roster.json").exists())

    def test_sleep_ls_failing_after_close_keeps_roster(self):
        # close-window のあと ls が失敗: 閉じたか確かめられないので名簿を変えない
        self.env.update(FAKE_LS_LIVE="1", FAKE_CLOSE_BREAKS_LS="1", FAKE_LS_FAIL_FILE=str(self.d / "ls-fail"))
        self.bare_claude()
        r = self.roster("sleep", "a", ok=(1,))
        self.assertIn("閉じたか ls で確かめられなかった", r.stderr)
        self.assertEqual(len([c for c in self.kcalls() if c[:1] == ["close-window"]]), 1)
        self.assertFalse((self.d / "data/roster.json").exists())

    def test_sleep_close_without_answer_is_checked_by_ls(self):
        # close-window に答えなくても、閉じたのが見えれば寝かせ終える（済んだのに失敗として名簿に印が残らないのを防ぐ）
        self.env.update(FAKE_LS_LIVE="1", FAKE_NO_ANSWER="close-window")
        self.bare_claude()
        self.assertIn("寝かせた: a", self.roster("sleep", "a").stdout)
        self.assertTrue(self.saved()["sessions"]["a"]["sleeping"])

    def test_sleep_no_answer_after_close_keeps_roster(self):
        self.env.update(FAKE_LS_LIVE="1", FAKE_NO_ANSWER="close-window>ls")
        self.bare_claude()
        self.assertIn("閉じたか ls で確かめられなかった", self.roster("sleep", "a", ok=(1,)).stderr)
        self.assertFalse((self.d / "data/roster.json").exists())

    def test_sleep_no_answer_at_last_rearrange_is_done(self):
        # 名簿に書いたあと、並べ直しの前の ls に答えない: 寝かせ終えているので失敗にしない（並べ直しだけ飛ばす）
        self.env.update(FAKE_LS_LIVE="1", FAKE_NO_ANSWER="close-window>ls>ls")
        self.bare_claude()
        out = self.roster("sleep", "a").stdout
        self.assertIn("寝かせた: a", out)
        self.assertNotIn("並べ直す", out)
        self.assertEqual([c[0] for c in self.kcalls()][-3:], ["close-window", "ls", "ls"])
        self.assertTrue(self.saved()["sessions"]["a"]["sleeping"])

    def test_sleep_no_answer_while_waiting_drops_instruction(self):
        # 止めたあと ls に答えない: 例外で落ちず、続きの指示を片付けて、閉じずに終わる
        self.env.update(FAKE_LS_LIVE="1")
        p, front = self.start_pane("a", SID_A, "opus")
        self.sleep_ls([proc(p.pid, "python3", "claude-wait", "a", SID_A),
                       proc(front, "/bin/bash", str(self.d / "bin/claude"), "--resume", SID_A)])
        self.env["FAKE_NO_ANSWER"] = "ls>ls"  # 初めの 1 回だけ答える
        r = self.roster("sleep", "a", "--timeout", "1", ok=(1,))
        self.assertIn("ls に失敗し続けて", r.stderr)
        self.assertFalse(list((self.d / "rt/claude-wait").glob("*.next")))
        self.assertFalse([c for c in self.kcalls() if c[:1] == ["close-window"]])

    def test_sleep_empty_front_message(self):
        # 中のプロセスが終わったのにペインが残り、前面が空: 原因に合った文で断る
        self.env["FAKE_LS_LIVE"] = "1"
        p, front = self.start_pane("a", SID_A, "opus")
        self.sleep_ls([proc(p.pid, "python3", "claude-wait", "a", SID_A),
                       proc(front, "/bin/bash", str(self.d / "bin/claude"), "--resume", SID_A)])
        r = self.roster("sleep", "a", "--timeout", "1", ok=(1,))
        self.assertIn("前面のプロセスが読めない", r.stderr)
        self.assertFalse([c for c in self.kcalls() if c[:1] == ["close-window"]])
        self.assertFalse((self.d / "data/roster.json").exists())

    def detached(self, *argv):
        """親の無い（init が片付ける）プロセスの pid。止めたあとゾンビで「動いている」と見えないように。"""
        r = subprocess.run(["sh", "-c", shlex.join(argv) + " >/dev/null 2>&1 & echo $!"], capture_output=True, text=True)
        pid = int(r.stdout.strip())
        self.addCleanup(lambda: subprocess.run(["kill", "-9", str(pid)], capture_output=True))
        return pid

    def test_sleep_bg_stops_host_then_same_front(self):
        # 背景セッション: daemon の中の host を止め、残った前面は、止める前と同じプロセスのときだけ止める
        self.env["FAKE_LS_LIVE"] = "1"
        host, front, sh = self.detached("sleep", "61"), self.detached("sleep", "62"), self.detached("sleep", "63")
        st = Path(f"/proc/{host}/stat").read_text().rsplit(")", 1)[1].split()[19]
        (self.d / "sessions" / f"{host}.json").write_text(json.dumps(
            {"pid": host, "sessionId": SID_A, "procStart": st, "status": "idle", "kind": "bg", "cwd": str(self.d / "work")}))
        self.sleep_ls([proc(sh, "bash"), proc(front, "claude", "--resume", SID_A)])
        self.roster("sleep", "a", ok=(3,))  # --allow-bg が無ければ止めない
        out = self.roster("sleep", "a", "--allow-bg").stdout
        self.assertIn("寝かせた: a", out)
        for pid in (host, front):
            # init の無いコンテナ（CI の python:3.9-slim）では、止めたプロセスがゾンビで /proc に残る
            stat = Path(f"/proc/{pid}/stat")
            self.assertTrue(not stat.exists() or stat.read_text().rsplit(")", 1)[1].split()[0] in ("Z", "X"), pid)
        self.assertTrue(Path(f"/proc/{sh}").exists())  # シェルは close-window に任せる
        self.assertEqual(len([c for c in self.kcalls() if c[:1] == ["close-window"]]), 1)

    def test_sleep_pane_closes_by_itself(self):
        # claude-wait が「終わる」の指示で終わり、ペインが自分で閉じた: close-window は送らず、印は付ける
        self.env.update(FAKE_LS_LIVE="1", FAKE_LS_AUTOCLOSE="1")
        p, front = self.start_pane("a", SID_A, "opus")
        self.write_ls([dict(win(1, "lead", []), keep=True),
                       win(2, "a", [proc(p.pid, "python3", "claude-wait", "a", SID_A),
                                    proc(front, "/bin/bash", str(self.d / "bin/claude"), "--resume", SID_A)]),
                       dict(win(3, "b", []), keep=True)])
        out = self.roster("sleep", "a").stdout
        self.assertIn("寝かせた: a", out)
        self.assertFalse([c for c in self.kcalls() if c[:1] == ["close-window"]])
        self.assertTrue(self.saved()["sessions"]["a"]["sleeping"])

    def test_sleep_refuses_without_lead_pane(self):
        p, front = self.start_pane("a", SID_A, "opus")
        self.write_ls([win(1, "lead", []), win(2, "a", [proc(p.pid, "python3", "claude-wait", "a", SID_A),
                                                         proc(front, "/bin/bash", str(self.d / "bin/claude"),
                                                              "--resume", SID_A)])])
        self.roster("save")
        self.write_ls([win(2, "a", [proc(p.pid, "python3", "claude-wait", "a", SID_A),
                                    proc(front, "/bin/bash", str(self.d / "bin/claude"), "--resume", SID_A)])])
        self.assertIn("統括 lead のペインが無い", self.roster("sleep", "a", ok=(3,)).stderr)
        self.assertEqual(len(self.lines()), 1)  # 止めていない
        self.assertIn("lead", self.saved()["sessions"])

    def test_sleep_refuses_lead_pinned_and_busy(self):
        cfg = {"view": {"left": "lead", "max_rows": None, "guard": [], "pinned": ["b"]}}
        (self.d / "config.json").write_text(json.dumps(cfg))
        (self.d / "status").write_text("busy")
        p, front = self.start_pane("a", SID_A, "opus")
        self.sleep_ls([proc(p.pid, "python3", "claude-wait", "a", SID_A),
                       proc(front, "/bin/bash", str(self.d / "bin/claude"), "--resume", SID_A)])
        self.assertIn("統括", self.roster("sleep", "lead", ok=(3,)).stderr)
        self.assertIn("常時表示", self.roster("sleep", "b", ok=(3,)).stderr)
        self.assertIn("常時表示", self.roster("sleep", "b", "--force", ok=(3,)).stderr)
        self.assertIn("idle でない", self.roster("sleep", "a", ok=(3,)).stderr)
        self.assertIn("を止めてペイン", self.roster("sleep", "a", "--force", "--dry-run").stdout)  # --force は idle を省く
        self.assertEqual(self.lines(), [f"start {SID_A} model=opus cwd={self.d / 'work'}"])  # 一度も止めていない
        self.assertFalse([c for c in self.kcalls() if c[:1] == ["close-window"]])
        self.assertFalse((self.d / "data/roster.json").exists())  # 名簿も書いていない
        self.assertFalse((self.d / "rt/claude-wait" / f"{SID_A}.next").exists())
        self.assertIsNone(p.poll())

    def test_sleep_does_not_close_when_claude_keeps_running(self):
        self.env.update(FAKE_LS_LIVE="1", FAKE_IGNORE_TERM="1")
        p, front = self.start_pane("a", SID_A, "opus")
        self.sleep_ls([proc(p.pid, "python3", "claude-wait", "a", SID_A),
                       proc(front, "/bin/bash", str(self.d / "bin/claude"), "--resume", SID_A)])
        r = self.roster("sleep", "a", "--timeout", "1", ok=(1,))
        self.assertIn("止まらなかったので、ペインは閉じない", r.stderr)
        self.assertFalse([c for c in self.kcalls() if c[:1] == ["close-window"]])
        self.assertFalse((self.d / "data/roster.json").exists())
        self.assertFalse((self.d / "rt/claude-wait" / f"{SID_A}.next").exists())  # 後の /exit で勝手に終わらない
        self.assertIsNone(p.poll())

    def bare_claude(self, extra=()):
        """claude-wait を通さずにシェルから開いた claude（止めるとシェルに戻るだけ）。"""
        # 親のシェルが claude を片付ける（終わった claude がゾンビのまま「動いている」と見えないように）
        sh = subprocess.Popen(["bash", "-c", f"{shlex.quote(str(self.d / 'bin/claude'))} --resume {SID_A}; exec sleep 60"],
                              env=self.env, cwd=self.d / "work", stdin=subprocess.DEVNULL); self.procs.append(sh)
        js = self.wait_until(lambda: self.session_json(SID_A), what="偽の claude の起動")
        self.sleep_ls([proc(sh.pid, "bash")] + list(extra) +
                      [proc(js["pid"], "/bin/bash", str(self.d / "bin/claude"), "--resume", SID_A)])
        return sh

    def test_sleep_bare_claude_closes_shell_pane(self):
        self.env["FAKE_LS_LIVE"] = "1"
        self.bare_claude()
        out = self.roster("sleep", "a").stdout
        self.assertIn("シェルに戻ったあとペインを閉じる", out)
        self.assertEqual(self.lines()[-1], f"term {SID_A}")
        self.assertEqual([c for c in self.kcalls() if c[:1] == ["close-window"]],
                         [["close-window", "--match", "id:2", "--ignore-no-match"]])
        self.assertTrue(self.saved()["sessions"]["a"]["sleeping"])
        self.assertFalse((self.d / "rt/claude-wait" / f"{SID_A}.next").exists())

    def test_sleep_keeps_pane_with_other_process(self):
        self.env["FAKE_LS_LIVE"] = "1"
        other = subprocess.Popen(["sleep", "60"]); self.procs.append(other)
        self.bare_claude([proc(other.pid, "vim", "notes.txt")])
        r = self.roster("sleep", "a", "--timeout", "1", ok=(1,))
        self.assertIn("閉じない", r.stderr)
        self.assertEqual(self.lines()[-1], f"term {SID_A}")  # claude は止めたが
        self.assertFalse([c for c in self.kcalls() if c[:1] == ["close-window"]])  # ペインは閉じない
        self.assertFalse((self.d / "data/roster.json").exists())

    def test_sleep_absent_role_marks_only(self):
        sid = str(uuid.uuid4())  # 二重開きの確認は全部のプロセスを見るので、ほかのテストと重ならない ID
        roster = {"version": 1, "saved_at": 1.0, "left": "lead",
                  "tabs": [{"title": "main", "roles": ["lead", "a"], "rows": [["a"]]}, {"title": "standby", "roles": ["b"]}],
                  "sessions": {"lead": {"session_id": SID_L, "cwd": "/l"}, "a": {"session_id": SID_A, "cwd": "/a"},
                               "b": {"session_id": sid, "cwd": "/b", "absent_since": 1.0, "slot": "s2"}}}
        (self.d / "data/roster.json").write_text(json.dumps(roster))
        self.write_ls([win(1, "lead", []), win(2, "a", [])])
        out = self.roster("sleep", "b").stdout
        self.assertIn("印だけ付ける", out)
        e = self.saved()["sessions"]["b"]
        self.assertEqual((e["sleeping"], e["slot"], e["session_id"]), (True, "s2", sid))
        self.assertNotIn("absent_since", e)
        self.assertFalse([c for c in self.kcalls() if c[:1] in (["close-window"], ["launch"])])
        self.assertIn("もう寝ている", self.roster("sleep", "b", ok=(3,)).stderr)
        # 手の save（drop_absent）でも残る
        self.roster("save")
        self.assertTrue(self.saved()["sessions"]["b"]["sleeping"])
        # wake: 段組みの外のタブにいたので、そのタブ（standby）に足すだけで並べ直さない
        out = self.roster("wake", "b").stdout
        la = [c for c in self.kcalls() if c[:1] == ["launch"]][0]
        self.assertIn("slot=s2", la)
        self.assertNotIn("並べ直す", out)
        self.assertNotIn("sleeping", self.saved()["sessions"]["b"])

    # -- fork --

    def fork_setup(self, settings=None, status="idle"):
        """a が偽の claude で動いているペイン（claude-wait から）。a のフォルダは work、HOME は一時フォルダ。"""
        (self.d / "status").write_text(status)
        (self.d / "home").mkdir(exist_ok=True)
        self.env["HOME"] = str(self.d / "home")  # 既定のメモリの置き場を本物の ~/.claude にしない
        self.env["CLAUDE_ROSTER_FORK_WAIT"] = "0"  # 偽の kitten はペインを開かないので、新しい ID は待たない
        if settings is not None:
            (self.d / "work/.claude").mkdir(exist_ok=True)
            (self.d / "work/.claude/settings.json").write_text(json.dumps(settings))
        sid = str(uuid.uuid4())
        p, front = self.start_pane("a", sid, "opus")
        self.write_ls([win(1, "lead", []),
                       win(2, "a", [proc(p.pid, "python3", "claude-wait", "a", sid),
                                    proc(front, "/bin/bash", str(self.d / "bin/claude"), "--resume", sid,
                                         "--model", "opus")])],
                      [win(3, "s", [])])
        self.roster("save")
        return sid

    def snapshot(self):
        return sorted(str(p.relative_to(self.d)) for p in self.d.rglob("*")
                      if "rt" not in p.relative_to(self.d).parts and p.name not in ("kitten.log", ".lock"))

    def test_fork_dry_run_writes_nothing(self):
        mem = self.d / "mem/a/memory"
        sid = self.fork_setup({"model": "sonnet", "autoMemoryDirectory": str(mem),
                               "permissions": {"additionalDirectories": ["/x"]}, "hooks": {"y": 1}})
        before, roster_before = self.snapshot(), (self.d / "data/roster.json").read_text()
        out = self.roster("fork", "a", "bhp", "--dry-run").stdout
        self.assertEqual(self.snapshot(), before)
        self.assertEqual((self.d / "data/roster.json").read_text(), roster_before)
        self.assertFalse([c for c in self.kcalls() if c[:1] == ["launch"]])
        self.assertIn(f"フォルダ: {self.d / 'bhp'}（作る）", out)
        self.assertIn(f"メモリのフォルダ: {self.d / 'mem/bhp/memory'}（作る）", out)
        self.assertIn("CLAUDE.md", out)
        self.assertIn('"model": "sonnet"', out)  # 元のフォルダの settings.json の model
        self.assertNotIn("hooks", out)  # ほかの項目は写さない
        self.assertIn(f"--resume {sid} --fork-session -n bhp --model opus", out)  # 起動のモデルは名簿（argv）
        self.assertEqual(self.lines(), [f"start {sid} model=opus cwd={self.d / 'work'}"])  # 元は止めていない

    def test_fork_into_marked_standby_tab(self):
        # 回帰: standby タブの題に待受中の印が付いていても、新しい standby タブを作らず、そのタブへ開く
        self.fork_setup({"autoMemoryDirectory": str(self.d / "mem/a/memory")})
        data = json.loads((self.d / "ls.json").read_text())
        data[0]["tabs"][1]["title"] = R.MARK + "standby"
        (self.d / "ls.json").write_text(json.dumps(data))
        self.roster("fork", "a", "dev2")
        la = [c for c in self.kcalls() if c[:1] == ["launch"]]
        self.assertEqual(len(la), 1)
        self.assertNotIn("--type=tab", la[0])
        self.assertEqual(la[0][la[0].index("--match") + 1], "id:2")

    def test_fork_creates_and_launches(self):
        sid = self.fork_setup({"autoMemoryDirectory": str(self.d / "mem/a/memory")})
        out = self.roster("fork", "a", "bhp", "--model", "haiku").stdout
        self.assertIn("開いた: bhp", out)
        st = json.loads((self.d / "bhp/.claude/settings.json").read_text())
        self.assertEqual(st, {"model": "opus", "autoMemoryDirectory": str(self.d / "mem/bhp/memory")})
        self.assertTrue((self.d / "mem/bhp/memory").is_dir())
        self.assertFalse((self.d / "bhp/CLAUDE.md").exists())  # CLAUDE.md は作らない
        calls = self.kcalls()
        la = [c for c in calls if c[:1] == ["launch"]]
        self.assertEqual(len(la), 1)
        la = la[0]
        self.assertEqual(la[la.index("--var") + 1], "role=bhp")
        self.assertEqual(la[la.index("--cwd") + 1], str(self.d / "bhp"))
        self.assertEqual(la[la.index("--match") + 1], "id:2")  # standby タブの id
        self.assertIn("--keep-focus", la)
        self.assertEqual(la[-3:-1], ["bash", "-lic"])
        self.assertEqual(shlex.split(la[-1].rsplit(";", 1)[0]),
                         ["claude", "--resume", sid, "--fork-session", "-n", "bhp", "--model", "haiku"])
        flat = json.dumps(calls)
        for bad in ("close-window", "close-tab", "send-text", "send-key", "set-user-vars"):
            self.assertNotIn(bad, flat)
        e = self.saved()["sessions"]["bhp"]
        self.assertEqual(e["forked_from"]["role"], "a")
        self.assertEqual(e["forked_from"]["session_id"], sid)
        self.assertIsNone(e["session_id"])
        self.assertEqual(e["model"], "haiku")
        self.assertEqual(self.saved()["sessions"]["a"]["session_id"], sid)  # 元の項目はそのまま
        self.assertEqual(self.lines(), [f"start {sid} model=opus cwd={self.d / 'work'}"])  # 元は止めていない
        # 同じ名前ではもう分けない（名簿にいる）
        self.assertIn("もう使われている", self.roster("fork", "a", "bhp", "--dry-run", ok=(3,)).stderr)

    def test_fork_keeps_existing_folder_files(self):
        self.fork_setup(None)  # 元のフォルダに settings.json が無い
        (self.d / "bhp/.claude").mkdir(parents=True)
        (self.d / "bhp/CLAUDE.md").write_text("先に置いた\n")
        (self.d / "bhp/.claude/settings.json").write_text('{"model": "mine"}\n')
        out = self.roster("fork", "a", "bhp", "--dry-run").stdout
        self.assertIn(f"フォルダ: {self.d / 'bhp'}（すでにある）", out)
        self.assertIn(f"CLAUDE.md: {self.d / 'bhp/CLAUDE.md'}（すでにある）", out)
        self.assertIn("settings.json はすでにあるので上書きしない", out)
        # すでにある settings.json に autoMemoryDirectory が無い: 元から計算した場所は作らない
        self.assertIn("メモリのフォルダ: （すでにある settings.json に autoMemoryDirectory が無いか読めない）（作らない）", out)
        self.roster("fork", "a", "bhp")
        self.assertEqual((self.d / "bhp/CLAUDE.md").read_text(), "先に置いた\n")
        self.assertEqual((self.d / "bhp/.claude/settings.json").read_text(), '{"model": "mine"}\n')
        self.assertFalse((self.d / "home/.claude/projects/bhp").exists())

    def test_fork_existing_settings_memory(self):
        src_mem = str(self.d / "mem/a/memory")
        self.fork_setup({"autoMemoryDirectory": src_mem})
        (self.d / "bhp/.claude").mkdir(parents=True)
        mine = self.d / "mine/memory"
        (self.d / "bhp/.claude/settings.json").write_text(json.dumps({"autoMemoryDirectory": str(mine)}))
        out = self.roster("fork", "a", "bhp", "--dry-run").stdout
        self.assertIn(f"メモリのフォルダ: {mine}（作る）", out)
        self.assertNotIn("mem/bhp", out)
        self.assertNotIn("注意", out)
        self.roster("fork", "a", "bhp")
        self.assertTrue(mine.is_dir())
        self.assertFalse((self.d / "mem/bhp").exists())
        # 元と同じ置き場なら注意（断らない）
        (self.d / "c/.claude").mkdir(parents=True)
        (self.d / "c/.claude/settings.json").write_text(json.dumps({"autoMemoryDirectory": src_mem}))
        out = self.roster("fork", "a", "c", "--dry-run").stdout
        self.assertIn("注意: すでにある settings.json の autoMemoryDirectory", out)

    def test_fork_refuses_same_cwd(self):
        self.fork_setup(None)
        r = self.roster("fork", "a", "bhp", "--cwd", str(self.d / "work"), ok=(3,))  # 元と同じフォルダ
        self.assertIn("a のフォルダと同じ", r.stderr)
        self.assertIn("制御文字", self.roster("fork", "a", "bhp", "--cwd", str(self.d / "x\ny"), ok=(3,)).stderr)
        self.assertFalse([c for c in self.kcalls() if c[:1] == ["launch"]])

    def test_fork_dry_run_does_not_take_lock(self):
        self.fork_setup(None)
        import fcntl
        with open(self.d / "data/.lock", "w") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)  # 自動の保存が名簿を書いている最中
            r = subprocess.run([sys.executable, str(ROOT / "bin/claude-roster"), "fork", "a", "bhp", "--dry-run"],
                               env=self.env, capture_output=True, text=True, timeout=20)
        self.assertEqual(r.returncode, 0, r.stderr)
        # 名簿の置き場が無くても作らない
        self.env["CLAUDE_ROSTER_DIR"] = str(self.d / "nodata")
        self.roster("fork", "a", "bhp", "--dry-run")
        self.assertFalse((self.d / "nodata").exists())

    def test_fork_without_src_settings_uses_roster_model(self):
        self.fork_setup(None)
        self.roster("fork", "a", "bhp")
        st = json.loads((self.d / "bhp/.claude/settings.json").read_text())
        self.assertEqual(st, {"model": "opus", "autoMemoryDirectory": str(self.d / "home/.claude/projects/bhp/memory")})

    def test_fork_refuses_busy_and_unknown(self):
        sid = self.fork_setup(None, status="busy")
        r = self.roster("fork", "a", "bhp", ok=(3,))
        self.assertIn("idle でない", r.stderr)
        self.assertFalse((self.d / "bhp").exists())
        self.assertFalse([c for c in self.kcalls() if c[:1] == ["launch"]])
        self.assertIn("いない", self.roster("fork", "nobody", "bhp", ok=(3,)).stderr)
        self.assertIn("もう使われている", self.roster("fork", "a", "s", ok=(3,)).stderr)  # ペインにいる
        self.assertIn("名前が使えない", self.roster("fork", "a", "b_x", ok=(3,)).stderr)
        self.assertEqual(self.lines(), [f"start {sid} model=opus cwd={self.d / 'work'}"])

    def start_forked(self, src_sid, new_sid, hold=None):
        """--resume SRC --fork-session のプロセス（偽）を動かし、開いたときに ls に出るペインを用意する。"""
        fk = self.d / "fk"
        fk.mkdir(exist_ok=True)
        (fk / "claude").write_text(FAKE_FORK_CLAUDE)
        (fk / "claude").chmod(0o755)
        env = dict(self.env, FAKE_FORK_SID=new_sid)
        if hold:
            env["FAKE_FORK_HOLD"] = str(hold)
        argv = [str(fk / "claude"), "--resume", src_sid, "--fork-session", "-n", "bhp"]
        p = subprocess.Popen(argv, env=env, cwd=self.d / "other", stdin=subprocess.DEVNULL)
        self.procs.append(p)
        self.wait_until(lambda: (self.d / "sessions" / f"{p.pid}.json").exists(), what="偽の分けた claude の起動")
        (self.d / "bhp_win.json").write_text(json.dumps(dict(win(10, "bhp", [proc(p.pid, "/bin/bash", *argv)]), keep=True)))
        self.env["FAKE_LAUNCH_ADDS"] = str(self.d / "bhp_win.json")
        return p

    def test_fork_sees_new_id_after_launch(self):
        src = self.fork_setup(None)
        new_sid = str(uuid.uuid4())
        self.start_forked(src, new_sid)
        self.env["CLAUDE_ROSTER_FORK_WAIT"] = "10"
        out = self.roster("fork", "a", "bhp").stdout
        self.assertIn(f"新しいセッション ID: {new_sid[:8]}", out)
        e = self.saved()["sessions"]["bhp"]
        self.assertEqual((e["session_id"], e["forked_from"]["session_id"]), (new_sid, src))
        self.assertEqual(self.saved()["sessions"]["a"]["session_id"], src)

    def test_fork_end_to_end_save_sleep_wake(self):
        """分けた側のプロセスがいる間の save・元の sleep と wake（parse_argv の --fork-session の扱いが効く先）。"""
        src = self.fork_setup(None)
        self.env.update(FAKE_LS_LIVE="1", FAKE_LS_AUTOCLOSE="1")
        wpid = int(json.loads((self.d / "ls.json").read_text())[0]["tabs"][0]["windows"][1]["foreground_processes"][0]["pid"])
        # 統括・s は中のプロセスを書いていないので、FAKE_LS_AUTOCLOSE で閉じないように keep を付ける
        data = json.loads((self.d / "ls.json").read_text())
        for t in data[0]["tabs"]:
            t["windows"] = [dict(w, keep=True) if w["user_vars"].get("role") != "a" else w for w in t["windows"]]
        (self.d / "ls.json").write_text(json.dumps(data))
        new_sid = str(uuid.uuid4())
        hold = self.d / "hold"
        self.start_forked(src, new_sid, hold=hold)
        self.env["CLAUDE_ROSTER_FORK_WAIT"] = "1"
        out = self.roster("fork", "a", "bhp").stdout
        self.assertIn("見えなかった", out)  # JSON はまだ元の ID なので、新しい ID とは見なさない
        self.assertIsNone(self.saved()["sessions"]["bhp"]["session_id"])
        # 起動の直後（JSON が元の ID）の save: bhp に元の ID を入れず、a の ID も消さない
        self.roster("save")
        r = self.saved()
        self.assertIsNone(r["sessions"]["bhp"]["session_id"])
        self.assertEqual(r["sessions"]["a"]["session_id"], src)
        self.assertNotIn("dup_of", r["sessions"]["a"])
        # (a) 新しい ID になったあとの save
        hold.write_text("")
        self.wait_until(lambda: (self.session_json(new_sid) or {}).get("sessionId"), what="新しい ID の JSON")
        self.roster("save")
        r = self.saved()
        self.assertEqual(r["sessions"]["bhp"]["session_id"], new_sid)
        self.assertEqual(r["sessions"]["a"]["session_id"], src)
        # (b) forked_from が残る
        self.assertEqual(r["sessions"]["bhp"]["forked_from"]["role"], "a")
        self.assertEqual(r["sessions"]["bhp"]["forked_from"]["session_id"], src)
        # (c) 元を寝かせて起こす: 分けた側のコマンド行の --resume <元の ID> を「開いている」と数えない
        out = self.roster("sleep", "a").stdout
        self.assertIn("寝かせた: a", out)
        next(x for x in self.procs if x.pid == wpid).wait(timeout=15)  # a の claude-wait はシェルに戻らずに終わる
        out = self.roster("wake", "a", "--dry-run").stdout
        self.assertNotIn("開かない", out)
        self.assertNotIn("claude が開いている", out)
        self.assertIn("足す: a", out)
        self.assertEqual(self.saved()["sessions"]["bhp"]["forked_from"]["session_id"], src)

    def test_fork_prompt_file(self):
        self.fork_setup(None)
        text = "最初の \"文\" と 'これ'\n$HOME `id` \\ も\n"
        pf = self.d / "prompt.txt"
        pf.write_text(text)
        out = self.roster("fork", "a", "bhp", "--prompt-file", str(pf), "--dry-run").stdout
        self.assertIn(f"最初の文: 最初の \"文\" と 'これ'…（{len(text)} 文字、2 行）", out)
        self.assertNotIn("$HOME `id`", out)  # 文そのものは出さない
        self.roster("fork", "a", "bhp", "--prompt-file", str(pf))
        la = [c for c in self.kcalls() if c[:1] == ["launch"]][0]
        self.assertEqual(shlex.split(la[-1].rsplit(";", 1)[0])[-1], text)
        # 断る: 両方・無いファイル・空のファイル
        self.assertIn("片方だけ", self.roster("fork", "a", "c", "--prompt", "x", "--prompt-file", str(pf),
                                              ok=(1,)).stderr)
        self.assertIn("読めない", self.roster("fork", "a", "c", "--prompt-file", str(self.d / "nope"), ok=(1,)).stderr)
        (self.d / "empty.txt").write_text(" \n")
        self.assertIn("空", self.roster("fork", "a", "c", "--prompt-file", str(self.d / "empty.txt"), ok=(1,)).stderr)


    # -- claude-wait --new（claude-roster new が開くペイン） --

    def argv_log(self):
        f = self.d / "argv.log"
        return [json.loads(x) for x in f.read_text().splitlines()] if f.exists() else []

    def new_prompt_file(self, sid, text):
        wdir = self.d / "rt/claude-wait"
        wdir.mkdir(mode=0o700, exist_ok=True)
        pf = wdir / f"{sid}.prompt"
        pf.write_text(text)
        return pf

    def test_wait_new_starts_session_then_resumes(self):
        self.env["FAKE_ARGV_LOG"] = str(self.d / "argv.log")
        pf = self.new_prompt_file(SID_A, "最初の 'ok'\n2 行目")
        self.write_next_hook(model="haiku")
        p = self.start_wait("dev-c", SID_A, "--model", "opus", "--new", "--prompt-file", str(pf))
        p.wait(timeout=20)
        claude = str(self.d / "bin/claude")
        # 1 回目は新しい会話（-n が効く）と最初の文、2 回目（続きの指示）は今までどおり --resume で文なし
        # （会話記録の置き場が無い試験の環境では「分からない」ので --resume に倒す）
        self.assertEqual(self.argv_log(), [["--session-id", SID_A, "-n", "dev-c", "--model", "opus", "最初の 'ok'\n2 行目"],
                                           ["--resume", SID_A, "--model", "haiku"]])
        self.assertFalse(pf.exists())  # 読んだら消す（開き直しで二度送らない）
        self.assertTrue(claude)

    def test_wait_restarts_fresh_when_transcript_missing(self):
        # 何も送らないまま止めた会話は --resume で開けないので、同じ ID を --session-id で始め直す
        self.env["FAKE_ARGV_LOG"] = str(self.d / "argv.log")
        (self.d / "projects/-w").mkdir(parents=True)
        self.write_next_hook(model="haiku")
        p = self.start_wait("dev-c", SID_A, "--new")
        p.wait(timeout=20)
        out = p.stdout.read().decode()
        self.assertEqual(self.argv_log(), [["--session-id", SID_A, "-n", "dev-c"],
                                           ["--session-id", SID_A, "-n", "dev-c", "--model", "haiku"]])
        self.assertIn("同じ ID で新しく始めます", out)
        self.assertIn(f"始めるには: claude-wait dev-c {SID_A}", out)  # --resume では開けないので、その案内は出さない
        self.assertNotIn("claude --resume", out)
        # 名簿から開く形（--new なし。wake・restore）でも同じ判定が効く
        for f in (self.d / "hooked", self.d / "argv.log"):
            f.unlink(missing_ok=True)
        self.env["FAKE_ONESHOT"] = "1"
        self.env.pop("FAKE_HOOK")
        p = self.start_wait("dev-c", SID_A, "--model", "opus", "--rename")
        p.wait(timeout=20)
        self.assertEqual(self.argv_log(), [["--session-id", SID_A, "-n", "dev-c", "--model", "opus"]])
        out = p.stdout.read().decode()
        # 寝かせている間に記録が消えた役割を、知らせずに空の会話で開かない
        self.assertIn("会話記録が無いので、同じ ID で新しく始めます（前の経緯はありません）", out)
        self.assertNotIn("/rename", out)
        # 会話記録があれば --resume（--new の最初の 1 回でも、文は渡さない）
        (self.d / "projects/-w" / f"{SID_A}.jsonl").write_text("{}\n")
        (self.d / "argv.log").unlink()
        pf = self.new_prompt_file(SID_A, "x")
        p = self.start_wait("dev-c", SID_A, "--new", "--prompt-file", str(pf))
        p.wait(timeout=20)
        self.assertEqual(self.argv_log(), [["--resume", SID_A]])
        self.assertIn("最初の文は渡さずに再開する", p.stdout.read().decode())

    def test_wait_fresh_refused_falls_back_to_resume(self):
        # 記録が無いと見誤って --session-id で開き、claude がすぐ断ったら（already in use）、--resume で開き直す
        self.env.update(FAKE_ARGV_LOG=str(self.d / "argv.log"), FAKE_REFUSE_SESSION_ID="1", FAKE_ONESHOT="1")
        (self.d / "projects/-w").mkdir(parents=True)
        p = self.start_wait("dev-c", SID_A, "--model", "opus")
        p.wait(timeout=20)
        out = p.stdout.read().decode()
        self.assertEqual(self.argv_log(), [["--session-id", SID_A, "-n", "dev-c", "--model", "opus"],
                                           ["--resume", SID_A, "--model", "opus"]])
        self.assertIn("--resume で開き直します", out)
        # 終わりの案内は、同じ失敗を繰り返させない（--session-id で始める案内を出さない）
        self.assertIn(f"再開するには: claude --resume {SID_A}", out)
        self.assertNotIn("会話はまだ始まっていない", out)
        # --new の最初の 1 回（ID は新しく作ったもの）は、断られても --resume で開き直さない
        (self.d / "argv.log").unlink()
        p = self.start_wait("dev-c", SID_A, "--new")
        p.wait(timeout=20)
        self.assertEqual(self.argv_log(), [["--session-id", SID_A, "-n", "dev-c"]])

    def test_wait_fresh_stopped_by_signal_or_next_is_not_refusal(self):
        # 始め直した直後に restart・sleep で止められた（シグナルの終わり方・.next がある）のを「断られた」と取り違えない
        for rc, want_resume in (("143", False), ("1", True)):
            with self.subTest(rc=rc):
                for f in (self.d / "hooked", self.d / "argv.log"):
                    f.unlink(missing_ok=True)
                self.env.update(FAKE_ARGV_LOG=str(self.d / "argv.log"), FAKE_EXIT_RC=rc)
                (self.d / "projects/-w").mkdir(parents=True, exist_ok=True)
                self.write_next_hook(model="haiku")  # 1 回目の claude の間に .next を置き、すぐ終わる
                p = self.start_wait("dev-c", SID_A)
                p.wait(timeout=20)
                want = [["--session-id", SID_A, "-n", "dev-c"], ["--session-id", SID_A, "-n", "dev-c", "--model", "haiku"]]
                # 1 回目は .next があるので開き直さない。2 回目（.next なし）は 143 ならシグナルとみて開き直さない、
                # 1 なら断られたとみて --resume で開き直す
                if want_resume:
                    want.append(["--resume", SID_A, "--model", "haiku"])
                self.assertEqual(self.argv_log(), want, p.stdout.read().decode())

    def test_wait_new_prompt_file_edges(self):
        self.env.update(FAKE_ARGV_LOG=str(self.d / "argv.log"), FAKE_ONESHOT="1")
        outside = self.d / "mine.txt"
        outside.write_text("ほかの場所の文")
        for args, want, note in (
                (("--new", "--prompt-file", str(outside)), ["--session-id", SID_A, "-n", "c", "ほかの場所の文"], None),
                (("--new", "--prompt-file", str(self.d / "nope")), ["--session-id", SID_A, "-n", "c"], "読めない"),
                (("--prompt-file", str(outside)), ["--resume", SID_A], "--new のときだけ"),
        ):
            with self.subTest(args=args):
                (self.d / "argv.log").unlink(missing_ok=True)
                p = self.start_wait("c", SID_A, *args)
                p.wait(timeout=20)
                out = p.stdout.read().decode()
                self.assertEqual(self.argv_log(), [want], out)
                if note:
                    self.assertIn(note, out)
        self.assertTrue(outside.exists())  # claude-wait の置き場の外のファイルは消さない
        # - で始まる文は claude-wait でも断る（オプションと読まれないように）
        for text in ("--model x", "  -p", " \n"):
            with self.subTest(text=text):
                (self.d / "argv.log").unlink(missing_ok=True)
                pf = self.new_prompt_file(SID_A, text)
                p = self.start_wait("c", SID_A, "--new", "--prompt-file", str(pf))
                p.wait(timeout=20)
                self.assertEqual(self.argv_log(), [["--session-id", SID_A, "-n", "c"]])
                self.assertIn("文なしで開く", p.stdout.read().decode())
                self.assertFalse(pf.exists())

    def test_wait_new_interrupted_hint(self):
        self.env["CLAUDE_WAIT_TRACE"] = "1"
        other = subprocess.Popen([str(self.d / "bin/claude"), "--resume", SID_A], env=self.env, stdin=subprocess.DEVNULL)
        self.procs.append(other)
        self.wait_until(lambda: self.session_json(SID_A), what="ほかの場所の claude")
        p = self.start_wait("dev-c", SID_A, "--model", "haiku", "--new")
        while b"trace: live" not in p.stdout.readline():
            pass
        p.send_signal(signal.SIGINT)
        out = p.stdout.read().decode()
        p.wait(timeout=10)
        self.assertIn(f"始めるには: claude-wait dev-c {SID_A} --new --model haiku", out)
        other.terminate()  # SIGTERM なら偽の claude が自分の sleep も止める（kill -9 だと孫が残る）
        other.wait(timeout=10)

    # -- claude-roster new --

    def new_setup(self, standby_title="standby", roster=True):
        """統括と a（フォルダ work）と standby のタブ。ID の確認は待たない（偽の kitten はペインを開かない）。"""
        self.env.update(FAKE_LAUNCH_WID="42", CLAUDE_ROSTER_NEW_WAIT="0")
        (self.d / "dev-c").mkdir()
        self.write_ls([win(1, "lead", []), win(2, "a", [], cwd=str(self.d / "work"))], [win(3, "s", [])])
        if standby_title != "standby":
            data = json.loads((self.d / "ls.json").read_text())
            data[0]["tabs"][1]["title"] = standby_title
            (self.d / "ls.json").write_text(json.dumps(data))
        if roster:
            self.roster("save")

    def launches(self):
        return [c for c in self.kcalls() if c[:1] == ["launch"]]

    def test_new_dry_run_writes_nothing(self):
        self.new_setup()
        before, rbefore = self.snapshot(), (self.d / "data/roster.json").read_text()
        (self.d / "data/.lock").unlink(missing_ok=True)
        out = self.roster("new", "dev-c", "--cwd", str(self.d / "dev-c"), "--prompt", "最初の文", "--dry-run").stdout
        self.assertEqual(self.snapshot(), before)
        self.assertEqual((self.d / "data/roster.json").read_text(), rbefore)
        self.assertFalse((self.d / "data/.lock").exists())
        self.assertFalse((self.d / "rt/claude-wait").exists())
        self.assertFalse(self.launches())
        self.assertIn("dev-c: 新しい会話", out)
        self.assertIn("ID は仮", out)
        self.assertIn("最初の文: 最初の文（4 文字、1 行）", out)
        line = next(x for x in out.splitlines() if "kitten @ launch" in x)
        self.assertIn(" --new --prompt-file ", line)
        self.assertIn("<最初の文のファイル>", line)
        r = self.roster("new", "dev-c", "--cwd", str(self.d / "dev-c"), "--dry-run", "--json")
        got = json.loads(r.stdout)
        self.assertEqual((got["ok"], got["dry_run"], got["role"], got["prompt"]), (True, True, "dev-c", False))
        self.assertIn("dev-c: 新しい会話", r.stderr)  # 人の行は標準エラー

    def test_new_launches_into_standby_and_adds_roster(self):
        self.new_setup()
        r = self.roster("new", "dev-c", "--cwd", str(self.d / "dev-c"), "--model", "haiku", "--prompt", "動作の試験")
        la = self.launches()
        self.assertEqual(len(la), 1)
        a = la[0]
        self.assertEqual(a[a.index("--match") + 1], "id:2")
        self.assertIn("--keep-focus", a)
        self.assertIn("role=dev-c", a)
        self.assertEqual(a[a.index("--cwd") + 1], str(self.d / "dev-c"))
        inner = shlex.split(a[-1])
        sid = inner[2]
        self.assertTrue(R.valid_sid(sid))
        pf = self.d / "rt/claude-wait" / f"{sid}.prompt"
        self.assertEqual(inner, ["claude-wait", "dev-c", sid, "--model", "haiku", "--new", "--prompt-file", str(pf)])
        self.assertEqual({c[0] for c in self.kcalls()}, {"ls", "launch"})  # close・send-text などを打たない
        e = self.saved()["sessions"]["dev-c"]
        self.assertEqual((e["session_id"], e["cwd"], e["model"], e["model_source"], e["window_id"], e["tab"]),
                         (sid, str(self.d / "dev-c"), "haiku", "argv", 42, "standby"))
        self.assertNotIn("absent_since", e)
        self.assertIn("dev-c", next(t for t in self.saved()["tabs"] if t["title"] == "standby")["roles"])
        self.assertIn(f"セッション ID: {sid}", r.stdout)
        self.assertIn("window 42", r.stdout)
        self.assertIn("名簿に足した", r.stdout)
        # 確認を待たない設定（CLAUDE_ROSTER_NEW_WAIT=0）なので、文のファイルは消さず、渡ったかは分からないと出す
        self.assertTrue(pf.exists())
        self.assertIn("最初の文が渡ったかは確認していない", r.stdout)
        self.assertNotIn("渡っていない", r.stdout)
        # 次の自動の save でも名簿の ID は変わらない（偽の kitten にペインが無いので absent になるだけ）
        self.roster("save", "--auto")
        self.assertEqual(self.saved()["sessions"]["dev-c"]["session_id"], sid)

    def test_new_json(self):
        self.new_setup()
        r = self.roster("new", "dev-c", "--cwd", str(self.d / "dev-c"), "--prompt", "x", "--json")
        got = json.loads(r.stdout)
        self.assertEqual(r.stdout.count("\n"), 1)
        self.assertEqual(set(got), {"ok", "dry_run", "role", "session_id", "window_id", "cwd", "model", "tab", "confirmed",
                                    "roster", "same_cwd", "prompt", "prompt_delivered"})
        self.assertEqual((got["ok"], got["dry_run"], got["window_id"], got["roster"], got["confirmed"], got["prompt"],
                          got["prompt_delivered"], got["same_cwd"], got["model"]),
                         (True, False, 42, "added", False, True, None, [], None))
        self.assertEqual(self.saved()["sessions"]["dev-c"]["session_id"], got["session_id"])
        self.assertIn("開いた: dev-c", r.stderr)
        # 文なしなら prompt_delivered は null。window id が数字でなければ null
        self.env["FAKE_LAUNCH_WID"] = "abc"
        (self.d / "dev-d").mkdir()
        got = json.loads(self.roster("new", "dev-d", "--cwd", str(self.d / "dev-d"), "--json").stdout)
        self.assertEqual((got["window_id"], got["prompt"], got["prompt_delivered"]), (None, False, None))
        self.assertIsNone(self.saved()["sessions"]["dev-d"]["window_id"])

    def test_new_wait_timeout_removes_prompt_file(self):
        # 待ったのに ID の claude が見えない（偽の kitten は開かない）: 文のファイルを消して、渡っていないと出す
        self.new_setup()
        self.env["CLAUDE_ROSTER_NEW_WAIT"] = "0.6"
        r = self.roster("new", "dev-c", "--cwd", str(self.d / "dev-c"), "--prompt", "x", "--json")
        got = json.loads(r.stdout)
        self.assertEqual((got["confirmed"], got["prompt_delivered"]), (False, False))
        self.assertFalse(list((self.d / "rt").glob("claude-wait/*.prompt")))
        self.assertIn("最初の文は渡っていない", r.stderr)

    def test_new_tab_forms(self):
        self.new_setup(standby_title=R.MARK + "standby")
        self.roster("new", "dev-c", "--cwd", str(self.d / "dev-c"))
        a = self.launches()[0]
        self.assertNotIn("--type=tab", a)
        self.assertEqual(a[a.index("--match") + 1], "id:2")
        # standby のタブが無ければ作る
        self.write_ls([win(1, "lead", [])])
        self.klog.unlink()
        (self.d / "dev-d").mkdir()
        self.roster("new", "dev-d", "--cwd", str(self.d / "dev-d"))
        a = self.launches()[0]
        self.assertIn("--type=tab", a)
        self.assertEqual(a[a.index("--tab-title") + 1], "standby")

    def test_new_model_from_config_and_same_cwd(self):
        self.new_setup()
        cfg = json.loads((self.d / "config.json").read_text())
        cfg["roster"] = {"models": {"dev-c": "sonnet"}}
        (self.d / "config.json").write_text(json.dumps(cfg))
        (self.d / "alias").symlink_to(self.d / "work")
        r = self.roster("new", "dev-c", "--cwd", str(self.d / "alias"), "--json")
        got = json.loads(r.stdout)
        self.assertEqual(got["same_cwd"], ["a"])  # 別名のパスでもそろえて、断らずに開く
        self.assertIn(f"注意: dev-c のフォルダ {self.d / 'alias'} は a と同じ", r.stderr)
        self.assertEqual(r.stderr.count("注意:"), 1)
        self.assertEqual(got["model"], "sonnet")
        self.assertIn("--model sonnet", self.launches()[0][-1])
        self.assertEqual(self.saved()["sessions"]["dev-c"]["model_source"], "config")

    def test_new_refusals_leave_nothing(self):
        self.new_setup()
        cfg = json.loads((self.d / "config.json").read_text())
        cfg["roster"] = {"ignore": ["scratch"]}
        (self.d / "config.json").write_text(json.dumps(cfg))
        rost = self.saved()
        rost["sessions"]["slept"] = {"session_id": SID_D, "cwd": str(self.d / "work"), "sleeping": True}
        rost["sessions"]["gone"] = {"session_id": SID_C, "cwd": str(self.d / "work"), "state": "absent",
                                    "absent_since": time.time()}
        rost["tabs"].append({"title": "standby", "roles": ["slept", "gone"]})
        (self.d / "data/roster.json").write_text(json.dumps(rost))
        before = (self.d / "data/roster.json").read_text()
        (self.d / "file").write_text("")
        dc = str(self.d / "dev-c")
        pf = self.d / "p.txt"
        pf.write_text("x")
        cases = [
            (["x.y", "--cwd", dc], 3, "名前が使えない"), (["dev_c", "--cwd", dc], 3, "名前が使えない"),
            (["a", "--cwd", dc], 3, "もう使われている"), (["slept", "--cwd", dc], 3, "claude-roster wake slept"),
            (["gone", "--cwd", dc], 3, "もう使われている"), (["lead", "--cwd", dc], 3, "統括"),
            (["scratch", "--cwd", dc], 3, "roster.ignore"), (["dev-c", "--cwd", str(self.d / "nope")], 3, "フォルダが無い"),
            (["dev-c", "--cwd", str(self.d / "file")], 3, "フォルダが無い"),
            (["dev-c", "--cwd", dc + "\nx"], 3, "制御文字"),
            (["dev-c"], 1, "--cwd"), (["dev-c", "--cwd", dc, "--prompt=-x"], 1, "- で始まる"),
            (["dev-c", "--cwd", dc, "--prompt", " "], 1, "空"),
            (["dev-c", "--cwd", dc, "--prompt", "x", "--prompt-file", str(pf)], 1, "片方だけ"),
            (["dev-c", "--cwd", dc, "--prompt-file", str(self.d / "nope")], 1, "読めない"),
        ]
        for args, code, part in cases:
            for js in ([], ["--json"]):
                with self.subTest(args=args, json=js):
                    r = self.roster("new", *args, *js, "--model", "haiku", ok=(code,))
                    self.assertIn(part, r.stderr)
                    self.assertEqual(r.stdout, "")  # 断ったときは JSON も出さない
        self.assertFalse(self.launches())
        self.assertEqual((self.d / "data/roster.json").read_text(), before)
        self.assertFalse(list((self.d / "rt").glob("claude-wait/*.prompt")))
        # kitty が無い
        (self.d / "rt" / f"kitty-{os.getpid()}").unlink()
        self.assertIn("kitty が無い", self.roster("new", "dev-c", "--cwd", dc, ok=(1,)).stderr)
        self.assertFalse(self.launches())

    def test_new_launch_failure_leaves_no_prompt_file(self):
        self.new_setup()
        before = (self.d / "data/roster.json").read_text()
        self.env["FAKE_LAUNCH_FAIL"] = "1"
        r = self.roster("new", "dev-c", "--cwd", str(self.d / "dev-c"), "--prompt", "x", ok=(1,))
        self.assertIn("launch に失敗", r.stderr)
        self.assertFalse(list((self.d / "rt").glob("claude-wait/*.prompt")))
        self.assertEqual((self.d / "data/roster.json").read_text(), before)

    def test_new_no_answer_after_launch(self):
        # 開いたあとの ls に答えない: 開けているので、落ちずに JSON まで出す
        self.new_setup()
        self.env.update(FAKE_NO_ANSWER="launch>ls", CLAUDE_ROSTER_NEW_WAIT="0.6")
        got = json.loads(self.roster("new", "dev-c", "--cwd", str(self.d / "dev-c"), "--json").stdout)
        self.assertEqual((got["ok"], got["roster"], got["confirmed"]), (True, "added", False))
        self.assertIn("dev-c", self.saved()["sessions"])

    def test_new_launch_without_answer_is_not_opened_twice(self):
        self.new_setup()
        self.env.pop("FAKE_LAUNCH_WID")
        self.env.update(FAKE_NO_ANSWER="launch", FAKE_LAUNCH_SHOWS="1")
        r = self.roster("new", "dev-c", "--cwd", str(self.d / "dev-c"), "--prompt", "x", ok=(1,))
        self.assertIn("dev-c は開いたかもしれない", r.stderr)
        self.assertIn("開いていなければ消してよい", r.stderr)
        self.assertEqual(len(list((self.d / "rt").glob("claude-wait/*.prompt"))), 1)  # 遅れて開いた claude-wait が読む
        self.assertNotIn("dev-c", self.saved()["sessions"])
        self.roster("new", "dev-c", "--cwd", str(self.d / "dev-c"), ok=(3,))  # 打ち直しても 2 つ目は開かない
        self.assertEqual(len(self.launches()), 1)

    def test_fork_no_answer_after_launch(self):
        self.fork_setup(None)
        self.env.update(FAKE_NO_ANSWER="launch>ls", CLAUDE_ROSTER_FORK_WAIT="0.6")
        self.assertIn("開いた: dev-b", self.roster("fork", "a", "dev-b").stdout)
        self.assertIsNone(self.saved()["sessions"]["dev-b"]["session_id"])

    def test_restore_launch_without_answer_is_not_opened_twice(self):
        self.new_setup()
        rost = self.saved()
        rost["sessions"]["x"] = {"session_id": None, "cwd": str(self.d)}
        next(t for t in rost["tabs"] if t["title"] == "standby")["roles"].append("x")
        (self.d / "data/roster.json").write_text(json.dumps(rost))
        self.env.pop("FAKE_LAUNCH_WID")
        self.env.update(FAKE_NO_ANSWER="launch", FAKE_LAUNCH_SHOWS="1")
        self.assertIn("済んだかもしれない", self.roster("restore", "x", ok=(1,)).stderr)
        self.assertIn("欠けている役割は無い", self.roster("restore", "x").stdout)
        self.assertEqual(len(self.launches()), 1)

    def test_new_without_roster_file(self):
        self.new_setup(roster=False)
        out = self.roster("new", "dev-c", "--cwd", str(self.d / "dev-c")).stdout
        self.assertIn("名簿が無いので、claude-roster save で載せる", out)
        self.assertFalse((self.d / "data/roster.json").exists())

    def test_new_end_to_end_restart_sleep_wake(self):
        """new で開いたペイン（本当に claude-wait と偽の claude を動かす）に、すぐ restart・sleep・wake が効く。"""
        self.env.update(FAKE_LAUNCH_SPAWN=str(self.d / "spawned"), FAKE_LS_LIVE="1", FAKE_LS_CHILDREN="1",
                        FAKE_LS_AUTOCLOSE="1", FAKE_ARGV_LOG=str(self.d / "argv.log"),
                        CLAUDE_ROSTER_WAIT_CMD=str(ROOT / "bin/claude-wait"), CLAUDE_ROSTER_NEW_WAIT="10",
                        FAKE_LAUNCH_WID="90")
        self.addCleanup(self.kill_spawned)
        (self.d / "projects").mkdir()  # 会話記録の置き場はあるが、この ID の記録はまだ無い（何も送っていない）
        (self.d / "dev-c").mkdir()
        self.write_ls([dict(win(1, "lead", []), keep=True)], [dict(win(3, "s", []), keep=True)])
        self.roster("save")
        r = self.roster("new", "dev-c", "--cwd", str(self.d / "dev-c"), "--model", "opus", "--prompt", "最初の文", "--json")
        got = json.loads(r.stdout)
        sid = got["session_id"]
        self.assertEqual((got["confirmed"], got["prompt_delivered"], got["window_id"]), (True, True, 90), r.stderr)
        self.assertEqual(self.argv_log(), [["--session-id", sid, "-n", "dev-c", "--model", "opus", "最初の文"]])
        self.assertIn(f"claude の起動を確認した", r.stderr)
        # restart: claude-wait から開いているので断らず、同じペインで同じ ID を開き直す（記録が無いので始め直す）
        out = self.roster("restart", "dev-c", "--model", "haiku").stdout
        self.assertIn("開き直した", out)
        self.assertEqual(self.argv_log()[1], ["--session-id", sid, "-n", "dev-c", "--model", "haiku"])
        # 名簿の ID は変わらない
        self.roster("save")
        self.assertEqual(self.saved()["sessions"]["dev-c"]["session_id"], sid)
        # sleep → wake（wake は claude-wait の形で同じ ID を開く）
        out = self.roster("sleep", "dev-c").stdout
        self.assertIn("寝かせた: dev-c", out)
        self.assertTrue(self.saved()["sessions"]["dev-c"]["sleeping"])
        self.wait_until(lambda: not self.session_json(sid), what="寝かせた claude の終わり")
        self.assertIn("足す: dev-c", self.roster("wake", "dev-c", "--dry-run").stdout)
        self.klog.unlink()
        self.roster("wake", "dev-c")
        la = self.launches()
        self.assertEqual(len(la), 1)
        self.assertEqual(shlex.split(la[0][-1]), [str(ROOT / "bin/claude-wait"), "dev-c", sid, "--model", "haiku"])
        # 起こしたあとも restart が効く
        self.wait_until(lambda: len(self.argv_log()) >= 3, what="起こした claude の起動")
        self.assertEqual(self.argv_log()[2], ["--session-id", sid, "-n", "dev-c", "--model", "haiku"])
        self.assertIn("開き直した", self.roster("restart", "dev-c").stdout)
        self.kill_spawned()

    # -- claude-roster new --config-dir（プロジェクトごとの設定の置き場） --

    def cfg_env(self):
        """sessions・projects を CLAUDE_CONFIG_DIR から決める環境（本物の使い方。既定の置き場は試験用の HOME の下）。"""
        for k in ("CLAUDE_SESSIONS_DIR", "CLAUDE_PROJECTS_DIR", "CLAUDE_CONFIG_DIR"):
            self.env.pop(k, None)
        self.env["HOME"] = str(self.d / "home")
        (self.d / "home/.claude/sessions").mkdir(parents=True)
        (self.d / "home/.claude/projects").mkdir(parents=True)
        cfg = self.d / "proj/.config"
        (cfg / "sessions").mkdir(parents=True)
        (cfg / "projects").mkdir(parents=True)
        return cfg

    def test_new_config_dir_dry_run_json_and_wrapper(self):
        cfg = self.cfg_env()  # 既定の置き場も試験のフォルダの下（HOME）に向ける
        self.new_setup()
        # 設定の roster.claude（包み）と一緒でも、両方を環境で渡す
        c = json.loads((self.d / "config.json").read_text())
        c["roster"] = {"claude": {str(self.d / "dev-c"): "/h/bin/claude-wrap"}}
        (self.d / "config.json").write_text(json.dumps(c))
        r = self.roster("new", "dev-c", "--cwd", str(self.d / "dev-c"), "--config-dir", str(cfg), "--dry-run", "--json")
        got = json.loads(r.stdout)
        self.assertEqual(got["config_dir"], str(cfg))
        self.assertIn(f"設定の置き場: {cfg}（CLAUDE_CONFIG_DIR）", r.stderr)
        line = next(x for x in r.stderr.splitlines() if "kitten @ launch" in x)
        inner = shlex.split(shlex.split(line.split("kitten @ ", 1)[1])[-1])
        self.assertEqual(inner[:3], ["env", f"CLAUDE_CONFIG_DIR={cfg}", "CLAUDE_WAIT_CLAUDE=/h/bin/claude-wrap"])
        self.assertFalse(self.launches())
        # 実行: 起動の命令と名簿の項目に置き場が入る
        r = self.roster("new", "dev-c", "--cwd", str(self.d / "dev-c"), "--config-dir", str(cfg), "--json")
        got = json.loads(r.stdout)
        inner = shlex.split(self.launches()[0][-1])
        self.assertEqual(inner[:3], ["env", f"CLAUDE_CONFIG_DIR={cfg}", "CLAUDE_WAIT_CLAUDE=/h/bin/claude-wrap"])
        self.assertEqual(inner[3:6], ["claude-wait", "dev-c", got["session_id"]])
        e = self.saved()["sessions"]["dev-c"]
        self.assertEqual(e["config_dir"], str(cfg))
        self.assertEqual(got["config_dir"], str(cfg))

    def test_new_config_dir_paths_and_refusals(self):
        self.new_setup()
        self.env["HOME"] = str(self.d / "home")
        (self.d / "home/cfg").mkdir(parents=True)
        (self.d / "home/.claude").mkdir()
        dc = str(self.d / "dev-c")
        # ~ と相対パスは絶対パスに直して記録する
        got = json.loads(self.roster("new", "dev-c", "--cwd", dc, "--config-dir", "~/cfg", "--dry-run", "--json").stdout)
        self.assertEqual(got["config_dir"], str(self.d / "home/cfg"))
        r = subprocess.run([sys.executable, str(ROOT / "bin/claude-roster"), "new", "dev-c", "--cwd", dc,
                            "--config-dir", "cfg", "--dry-run", "--json"], env=self.env, cwd=self.d / "home",
                           capture_output=True, text=True, timeout=90)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["config_dir"], str(self.d / "home/cfg"))
        # 既定の置き場（~/.claude）を指定したら付けない（save と同じ形）
        r = self.roster("new", "dev-c", "--cwd", dc, "--config-dir", "~/.claude", "--dry-run", "--json")
        self.assertIsNone(json.loads(r.stdout)["config_dir"])
        self.assertIn("設定の置き場: 既定（~/.claude）なので付けない", r.stderr)
        # 付けないときは JSON にも出さない（今までどおり）
        self.assertNotIn("config_dir", json.loads(self.roster("new", "dev-c", "--cwd", dc, "--dry-run", "--json").stdout))
        # 無い・フォルダでない・制御文字: --cwd が無いフォルダのときと同じ exit 3。何も書かない
        before = (self.d / "data/roster.json").read_text()
        (self.d / "file").write_text("")
        for bad, part in ((str(self.d / "nope"), "設定の置き場が無い"), (str(self.d / "file"), "設定の置き場が無い"),
                          (str(self.d / "home/cfg") + "\nx", "制御文字"), ("", "--config-dir が空")):
            for js in ([], ["--json"]):
                with self.subTest(bad=bad, json=js):
                    r = self.roster("new", "dev-c", "--cwd", dc, "--config-dir", bad, *js, ok=(3,))
                    self.assertIn(part, r.stderr)
                    self.assertEqual(r.stdout, "")
        self.assertFalse(self.launches())
        self.assertEqual((self.d / "data/roster.json").read_text(), before)

    def test_wait_sees_same_id_in_config_dir(self):
        # 置き場を環境で渡した claude-wait は、その置き場の sessions で同じ ID の claude を待つ
        cfg = self.cfg_env()
        self.env["CLAUDE_WAIT_TRACE"] = "1"
        other = subprocess.Popen([str(self.d / "bin/claude"), "--resume", SID_A], stdin=subprocess.DEVNULL,
                                 env=dict(self.env, CLAUDE_CONFIG_DIR=str(cfg)))
        self.procs.append(other)
        self.wait_until(lambda: list((cfg / "sessions").glob("*.json")), what="置き場の中の claude")
        self.env["CLAUDE_CONFIG_DIR"] = str(cfg)
        p = self.start_wait("dev-c", SID_A, "--new")
        # 置き場を見ない退行で試験が止まらないよう、15 秒で claude-wait を止める（読みは EOF で抜ける）
        timer = threading.Timer(15, p.kill)
        timer.start()
        self.addCleanup(timer.cancel)
        seen = []
        while True:
            line = p.stdout.readline()
            if not line or b"trace: live" in line:
                break
            seen.append(line)
            self.assertNotIn(b"trace: none", line, b"".join(seen))  # 同じ ID の claude を見落とした
        self.assertTrue(line, b"".join(seen))
        timer.cancel()
        p.send_signal(signal.SIGINT)
        p.wait(timeout=10)
        other.terminate()
        other.wait(timeout=10)

    def test_new_config_dir_end_to_end(self):
        """--config-dir で開いたペイン（本当に claude-wait と偽の claude）が、その置き場で起き、save・restart・sleep・wake の
        あとも同じ置き場で開く。会話記録の有無もその置き場で見る。"""
        cfg = self.cfg_env()
        self.env.update(FAKE_LAUNCH_SPAWN=str(self.d / "spawned"), FAKE_LS_LIVE="1", FAKE_LS_CHILDREN="1",
                        FAKE_LS_AUTOCLOSE="1", FAKE_ARGV_LOG=str(self.d / "argv.log"),
                        CLAUDE_ROSTER_WAIT_CMD=str(ROOT / "bin/claude-wait"), CLAUDE_ROSTER_NEW_WAIT="10",
                        FAKE_LAUNCH_WID="90")
        self.addCleanup(self.kill_spawned)
        (self.d / "dev-c").mkdir()
        self.write_ls([dict(win(1, "lead", []), keep=True)], [dict(win(3, "s", []), keep=True)])
        self.roster("save")
        r = self.roster("new", "dev-c", "--cwd", str(self.d / "dev-c"), "--config-dir", str(cfg), "--prompt", "最初の文",
                        "--json")
        got = json.loads(r.stdout)
        sid = got["session_id"]
        # 起動の確認は置き場の sessions で見る（既定の置き場には書かれない）
        self.assertEqual((got["confirmed"], got["prompt_delivered"], got["config_dir"]), (True, True, str(cfg)), r.stderr)
        self.assertTrue(list((cfg / "sessions").glob("*.json")))
        self.assertFalse(list((self.d / "home/.claude/sessions").glob("*.json")))
        self.assertEqual(self.argv_log(), [["--session-id", sid, "-n", "dev-c", "最初の文"]])
        # 自動の save が置き場を消さない・食い違わせない（動いている claude の環境から読んでも同じ値）
        self.roster("save", "--auto")
        self.assertEqual(self.saved()["sessions"]["dev-c"]["config_dir"], str(cfg))
        # restart: 何も送っていない会話（置き場の projects に記録が無い）は同じ ID で始め直す。
        # 既定の置き場の記録は囮（こちらを見ていれば --resume になる）
        (self.d / "home/.claude/projects/-w").mkdir()
        (self.d / "home/.claude/projects/-w" / f"{sid}.jsonl").write_text("{}\n")
        self.assertIn("開き直した", self.roster("restart", "dev-c").stdout)
        self.assertEqual(self.argv_log()[1], ["--session-id", sid, "-n", "dev-c"])
        self.roster("save")
        self.assertEqual((self.saved()["sessions"]["dev-c"]["session_id"], self.saved()["sessions"]["dev-c"]["config_dir"]),
                         (sid, str(cfg)))
        # sleep → wake: 同じ置き場で開く。会話記録が置き場にできていれば --resume
        self.assertIn("寝かせた: dev-c", self.roster("sleep", "dev-c").stdout)
        self.wait_until(lambda: not list((cfg / "sessions").glob("*.json")), what="寝かせた claude の終わり")
        self.assertEqual(self.saved()["sessions"]["dev-c"]["config_dir"], str(cfg))
        (cfg / "projects/-w").mkdir()
        (cfg / "projects/-w" / f"{sid}.jsonl").write_text("{}\n")
        self.klog.unlink()
        self.roster("wake", "dev-c")
        la = self.launches()
        self.assertEqual(len(la), 1)
        self.assertEqual(shlex.split(la[0][-1]), ["env", f"CLAUDE_CONFIG_DIR={cfg}", str(ROOT / "bin/claude-wait"),
                                                  "dev-c", sid])
        self.wait_until(lambda: len(self.argv_log()) >= 3, what="起こした claude の起動")
        self.assertEqual(self.argv_log()[2], ["--resume", sid])
        self.roster("save")
        self.assertEqual(self.saved()["sessions"]["dev-c"]["config_dir"], str(cfg))
        self.kill_spawned()

    def kill_spawned(self):
        """偽の kitten が動かしたペインの中身を、プロセスグループごと止める（claude-wait・偽の claude・その sleep）。
        グループは偽の kitten が start_new_session で作ったもの（pid = グループの id）なので、ほかには当たらない。"""
        f = self.d / "spawned"
        if f.exists():
            for line in f.read_text().split():
                try:
                    os.killpg(int(line), signal.SIGKILL)
                except (OSError, ValueError):
                    pass

class RenamePure(unittest.TestCase):
    """claude-roster rename の純粋関数（名前の断り・名簿の付け替え・設定の中の名前）。"""

    def test_name_refusal_table(self):
        for old, new, part in (("dev-a", "x_y", "名前が使えない"), ("dev-a", "-x", "名前が使えない"),
                               ("dev-a", "dev-a", "同じ"), ("dev-a", "Dev-A", "大文字と小文字"),
                               ("lead", "dev-b", "統括"), ("dev-a", "lead", "統括"),
                               ("scratch", "dev-b", "roster.ignore"), ("dev-a", "scratch", "roster.ignore"),
                               ("lead-b", "dev-b", "view.leads"), ("pin", "dev-b", "view.pinned")):
            with self.subTest(old=old, new=new):
                self.assertIn(part, R.rename_name_refusal(old, new, "lead", ["scratch"], ["lead-b"], ["pin"]))
        self.assertIsNone(R.rename_name_refusal("dev-a", "dev-b", "lead", ["scratch"], ["lead-b"], ["pin"]))
        self.assertIsNone(R.rename_name_refusal("dev-a", "dev-b", None, None))

    def test_rename_roster_all_places(self):
        rost = {"version": R.VERSION, "left": "lead",
                "sessions": {"lead": {"session_id": SID_L}, "x": {"session_id": SID_A, "name": "x"},
                             "y": {"session_id": None, "dup_of": "x", "forked_from": {"role": "x", "session_id": SID_A}},
                             "z": {"session_id": SID_B, "forked_from": {"role": "q"}}},
                "tabs": [{"title": "main", "roles": ["lead", "x", "y"], "rows": [["x", "y"]]},
                         {"title": "standby", "roles": ["z"]}],
                "leads": {"x": "lead", "z": "x"}}
        got = R.rename_roster(rost, "x", "x2")
        self.assertEqual(list(got["sessions"]), ["lead", "x2", "y", "z"])  # 順は保つ
        self.assertEqual(got["sessions"]["x2"], {"session_id": SID_A, "name": "x"})  # name は書き換えない
        self.assertEqual((got["sessions"]["y"]["dup_of"], got["sessions"]["y"]["forked_from"]["role"]), ("x2", "x2"))
        self.assertEqual(got["sessions"]["z"]["forked_from"], {"role": "q"})
        self.assertEqual(got["tabs"][0], {"title": "main", "roles": ["lead", "x2", "y"], "rows": [["x2", "y"]]})
        self.assertEqual(got["leads"], {"x2": "lead", "z": "x2"})
        R.check_roster(got)

    def test_config_mentions(self):
        data = {"view": {"left": "lead", "pinned": ["dev-a"]}, "roster": {"models": {"dev-a": "haiku", "b": "x"}},
                "relay": {"receivers": ["left", "dev-a"]}, "mode": {"role": "dev-a"}, "other": {"note": "dev-ab"}}
        self.assertEqual(R.config_mentions(data, "dev-a"), ["view.pinned", "roster.models", "relay.receivers", "mode.role"])
        self.assertEqual(R.config_mentions(None, "dev-a"), [])


class RenameLive(unittest.TestCase):
    """claude-roster rename を偽の kitty・試験用の置き場で（relay・waits・ワークシート・プロファイルも試験の置き場だけ）。"""

    setUp_live = Live.setUp
    tearDown = Live.tearDown
    roster = Live.roster
    saved = Live.saved
    write_ls = Live.write_ls
    pairs = staticmethod(Live.pairs)
    kcalls = Live.kcalls
    wait_until = Live.wait_until

    OLD, NEW = "dev-a", "dev-b"
    INBOX_ID = "20261222T000000000000-local"

    def setUp(self):
        self.setUp_live()
        d = self.d
        # 本物の置き場（~/.local/state など）に触らない
        self.env.update(HOME=str(d / "home"), XDG_STATE_HOME=str(d / "state"), XDG_CONFIG_HOME=str(d / "xconf"),
                        XDG_DATA_HOME=str(d / "xdata"))
        (d / "home").mkdir()
        self.conf = {"view": {"left": "lead", "max_rows": None, "guard": []},
                     "browser": {"command": ["true"], "profile_root": str(d / "profiles")}}
        self.write_conf()
        self.write_ls([win(1, "lead", []), win(2, "a", [])])
        self.roster("save")
        rost = self.saved()
        rost["sessions"][self.OLD] = {"session_id": SID_C, "cwd": str(d / "work"), "name": self.OLD, "kind": None,
                                      "model": "haiku", "sleeping": True, "slept_at": time.time(), "state": "sleeping",
                                      "sleep_place": {"tab": "main", "row": 0, "col": 1, "alone": False}}
        rost["sessions"]["a"]["forked_from"] = {"role": self.OLD, "session_id": SID_C, "at": 1.0}
        rost["tabs"].append({"title": "standby", "roles": [self.OLD]})
        rost["leads"] = {self.OLD: "lead", "a": "lead"}
        (d / "data/roster.json").write_text(json.dumps(rost))
        self.state = d / "state/claude-kitty"
        self.relay = self.state / "relay"
        for sub in ("inbox", "delivered"):
            for role in (self.OLD, "a"):
                (self.relay / sub / role).mkdir(parents=True)
                (self.relay / sub / role / f"{self.INBOX_ID}.json").write_text(json.dumps({"body": f"{sub} {role}", "from": "local"}))
        (self.relay / "wake" / self.OLD).mkdir(parents=True)
        (self.relay / "wake" / self.OLD / f"{SID_C}.json").write_text(json.dumps(
            {"role": self.OLD, "session_id": SID_C, "socket": "/nonexistent/1.sock", "claude_pid": 1, "claude_start": "x"}))
        (self.relay / "wake" / f"{self.OLD}.pending.json").write_text(json.dumps({self.INBOX_ID: {"t": 1, "unacked": False}}))
        (self.relay / "wake" / f"{self.OLD}.sent.json").write_text(json.dumps([1.0]))
        self.waits = self.state / "waits"
        self.waits.mkdir(parents=True)
        for key, role in (("k-old", self.OLD), ("k-other", "a")):
            (self.waits / f"{key}.json").write_text(json.dumps(
                {"key": key, "role": role, "kind": "cmd", "cond": {"cmd": "true", "every": 300}, "rev": "r1",
                 "status": "active", "why": "", "then": "", "expires": None, "action": {"kind": "deliver"},
                 "outbox": [{"id": "o1", "owner": role, "body": "b", "t": 1, "what": "w"}]}))
        self.ws = self.state / "worksheet"
        for wid, expires in (("A" * 22, time.time() + 3600), ("B" * 22, time.time() - 10)):
            (self.ws / wid).mkdir(parents=True)
            (self.ws / wid / "meta.json").write_text(json.dumps({"id": wid, "role": self.OLD, "expires": expires}))
        self.profiles = d / "profiles"
        (self.profiles / f"role-{self.OLD}").mkdir(parents=True)
        (self.profiles / f"role-{self.OLD}/Local State").write_text("{}")
        (self.profiles / "ledger.json").write_text(json.dumps(
            {f"role-{self.OLD}": {"pane": {"role": self.OLD}, "notes": ["n"]}, "role-a": {"pane": {"role": "a"}}}))
        (d / "rt/claude-browser").mkdir()
        (d / "rt/claude-browser" / f"role-{self.OLD}.json").write_text("{}")

    def write_conf(self):
        (self.d / "config.json").write_text(json.dumps(self.conf))

    def snap(self):
        out = {}
        for top in ("data", "state", "profiles", "rt/claude-browser"):
            for f in sorted((self.d / top).rglob("*")):
                if f.is_file() and not f.name.endswith(".lock") and f.name != ".lock":
                    out[str(f.relative_to(self.d))] = f.read_bytes()
        out["config"] = (self.d / "config.json").read_bytes()
        return out

    def test_rename_sleeping_moves_everything(self):
        before_conf = (self.d / "config.json").read_bytes()
        r = self.roster("rename", self.OLD, self.NEW, "--json")
        got = json.loads(r.stdout)
        self.assertEqual((got["ok"], got["dry_run"], got["old"], got["new"], got["session_id"], got["resumed"]),
                         (True, False, self.OLD, self.NEW, SID_C, False))
        self.assertEqual(set(got), {"ok", "dry_run", "old", "new", "session_id", "resumed", "sweep", "moved", "notes"})
        # 名簿: 鍵・tabs・leads・forked_from。ID と name はそのまま
        rost = self.saved()
        self.assertNotIn(self.OLD, rost["sessions"])
        e = rost["sessions"][self.NEW]
        self.assertEqual((e["session_id"], e["name"], e["model"]), (SID_C, self.OLD, "haiku"))
        self.assertIn(self.NEW, next(t for t in rost["tabs"] if t["title"] == "standby")["roles"])
        self.assertEqual(rost["leads"], {self.NEW: "lead", "a": "lead"})
        self.assertEqual(rost["sessions"]["a"]["forked_from"]["role"], self.NEW)
        # relay: 全部 NEW の側へ（wake の記録の role 欄も）。ほかの役割は変わらない
        for sub in ("inbox", "delivered"):
            self.assertFalse((self.relay / sub / self.OLD).exists())
            self.assertEqual(json.loads((self.relay / sub / self.NEW / f"{self.INBOX_ID}.json").read_text())["body"],
                             f"{sub} {self.OLD}")
            self.assertTrue((self.relay / sub / "a" / f"{self.INBOX_ID}.json").exists())
        self.assertFalse((self.relay / "wake" / self.OLD).exists())
        self.assertEqual(json.loads((self.relay / "wake" / self.NEW / f"{SID_C}.json").read_text())["role"], self.NEW)
        for kind in ("pending", "sent"):
            self.assertFalse((self.relay / "wake" / f"{self.OLD}.{kind}.json").exists())
            self.assertTrue((self.relay / "wake" / f"{self.NEW}.{kind}.json").exists())
        # waits: role と outbox の owner。ほかの役割の記録は変わらない
        k = json.loads((self.waits / "k-old.json").read_text())
        self.assertEqual((k["role"], k["outbox"][0]["owner"], k["rev"]), (self.NEW, self.NEW, "r1"))
        k = json.loads((self.waits / "k-other.json").read_text())
        self.assertEqual((k["role"], k["outbox"][0]["owner"]), ("a", "a"))
        # ワークシート: 期限内だけ
        self.assertEqual(json.loads((self.ws / ("A" * 22) / "meta.json").read_text())["role"], self.NEW)
        self.assertEqual(json.loads((self.ws / ("B" * 22) / "meta.json").read_text())["role"], self.OLD)
        # browser: フォルダ・台帳の鍵（pane.role も）・runtime の残り
        self.assertFalse((self.profiles / f"role-{self.OLD}").exists())
        self.assertTrue((self.profiles / f"role-{self.NEW}/Local State").exists())
        ledger = json.loads((self.profiles / "ledger.json").read_text())
        self.assertEqual(ledger[f"role-{self.NEW}"], {"pane": {"role": self.NEW}, "notes": ["n"]})
        self.assertNotIn(f"role-{self.OLD}", ledger)
        self.assertEqual(ledger["role-a"], {"pane": {"role": "a"}})
        self.assertFalse((self.d / "rt/claude-browser" / f"role-{self.OLD}.json").exists())
        self.assertFalse((self.d / "data/rename.pending.json").exists())
        self.assertEqual((self.d / "config.json").read_bytes(), before_conf)
        self.assertFalse(self.kcalls() and any(c[:1] != ["ls"] for c in self.kcalls()))  # kitty へは ls だけ
        # wake NEW の計画: 同じ ID・NEW の印・--rename（name が OLD のままなので、/rename の案内が出る）
        out = self.roster("wake", self.NEW, "--dry-run").stdout
        line = next(x for x in out.splitlines() if "launch" in x and "claude-wait" in x)
        self.assertIn(f"role={self.NEW}", line)
        self.assertIn(f"claude-wait {self.NEW} {SID_C} --model haiku --rename", line)
        # 直後の save: NEW のペインがいない・いる、のどちらでも OLD は戻らない
        self.roster("save", "--auto")
        self.assertEqual((set(self.saved()["sessions"]) & {self.OLD, self.NEW}), {self.NEW})
        self.write_ls([win(1, "lead", []), win(2, "a", []), win(3, self.NEW, [])])
        self.roster("save")
        self.assertEqual((set(self.saved()["sessions"]) & {self.OLD, self.NEW}), {self.NEW})
        self.assertEqual(self.saved()["leads"].get(self.NEW), "lead")
        # 全部済んだあとの打ち直しは断る
        self.assertIn("名簿に無い", self.roster("rename", self.OLD, self.NEW, ok=(3,)).stderr)

    def test_rename_dry_run_changes_nothing(self):
        before = self.snap()
        r = self.roster("rename", self.OLD, self.NEW, "--dry-run", "--json")
        got = json.loads(r.stdout)
        self.assertTrue(got["dry_run"])
        self.assertEqual(got["moved"]["roster"], 1)
        self.assertEqual(got["moved"]["relay"], {"inbox": 1, "delivered": 1, "wake": 1, "pending": 1, "sent": 1})
        self.assertEqual(got["moved"]["waits"], ["k-old"])
        self.assertEqual(got["moved"]["worksheet"], ["A" * 22])
        self.assertEqual(got["moved"]["browser"], {"profile": 1, "ledger": 1, "runtime": 1})
        self.assertIn("--dry-run なので何も変えない", r.stderr)
        self.assertEqual(self.snap(), before)
        self.assertFalse((self.d / "data/rename.pending.json").exists())

    def test_rename_notes_list_config_keys(self):
        self.conf["roster"] = {"models": {self.OLD: "haiku"}}
        self.conf["relay"] = {"receivers": ["left", self.OLD, self.NEW]}
        self.write_conf()
        before = (self.d / "config.json").read_bytes()
        out = self.roster("rename", self.OLD, self.NEW).stdout
        self.assertIn(f"注意: 設定ファイルに {self.OLD} が書いてある（書き換えていない）: roster.models, relay.receivers", out)
        self.assertIn(f"claude-roster rename {self.OLD} {self.NEW} --sweep", out)
        self.assertIn("世代の控え", out)
        self.assertEqual((self.d / "config.json").read_bytes(), before)

    def test_rename_refusals_change_nothing(self):
        import fcntl
        procs = []
        self.addCleanup(lambda: [p.kill() or p.wait() for p in procs])

        def check(args, part, setup=None, undo=None):
            with self.subTest(args=args, part=part):
                if setup:
                    setup()
                before = self.snap()
                r = self.roster("rename", *args, ok=(3,))
                self.assertIn(part, r.stderr)
                self.assertEqual(r.stdout, "")
                self.assertEqual(self.snap(), before)
                if undo:
                    undo()
        O, N = self.OLD, self.NEW
        check([O, "x_y"], "名前が使えない")
        check([O, O], "同じ")
        check([O, "Dev-A"], "大文字と小文字")
        check(["lead", N], "統括")
        check([O, "lead"], "統括")
        check(["nobody", N], "名簿に無い")
        # 動いている: ペインがある / その ID の claude が動いている / claude-state の記録
        check(["a", N], "claude-roster sleep a → claude-roster rename a dev-b → claude-roster wake dev-b")

        def start_claude():
            p = subprocess.Popen([str(self.d / "bin/claude"), "--resume", SID_C], env=self.env, stdin=subprocess.DEVNULL)
            procs.append(p)
            self.wait_until(lambda: any(json.loads(f.read_text()).get("sessionId") == SID_C
                                        for f in (self.d / "sessions").glob("*.json")), what="偽の claude")

        def stop_claude():
            procs[-1].terminate()
            procs[-1].wait()
            self.wait_until(lambda: not list((self.d / "sessions").glob("*.json")), what="偽の claude の終わり")
        check([O, N], "は動いている", start_claude, stop_claude)
        st = self.d / "rt/claude-state"

        def state_rec():
            p = subprocess.Popen(["bash", "-c", 'exec -a claude sleep 60'])
            procs.append(p)
            st.mkdir(exist_ok=True)
            (st / f"{SID_D}.json").write_text(json.dumps({"role": O, "pid": p.pid}))
            self.wait_until(lambda: os.path.basename(Path(f"/proc/{p.pid}/cmdline").read_text().split("\0")[0]) == "claude",
                            what="claude の名前のプロセス")
        check([O, N], "claude-state の記録がある", state_rec, lambda: (st / f"{SID_D}.json").unlink())
        # NEW がもう使われている
        check([O, "a"], "名簿に a がいる")
        inbox_new = self.relay / "inbox" / N
        check([O, N], f"受信箱 inbox/{N} に未読が 1 件",
              lambda: (inbox_new.mkdir(), (inbox_new / f"{self.INBOX_ID}.json").write_text('{"body": "x"}')),
              lambda: shutil.rmtree(inbox_new))
        wn = self.waits / "k-new.json"
        check([O, N], f"claude-waits の待ち k-new の持ち主が {N}",
              lambda: wn.write_text((self.waits / "k-other.json").read_text().replace('"k-other"', '"k-new"')
                                    .replace('"role": "a"', f'"role": "{N}"')),
              lambda: wn.unlink())
        pn = self.profiles / f"role-{N}"
        check([O, N], f"プロファイル role-{N} がある", lambda: pn.mkdir(), lambda: pn.rmdir())

        # 設定: ignore・leads・pinned・relay.receivers
        def conf(**kw):
            def f():
                c = json.loads(json.dumps(self.conf))
                for k, v in kw.items():
                    c.setdefault(k.split("_")[0], {})[k.split("_", 1)[1]] = v
                (self.d / "config.json").write_text(json.dumps(c))
            return f
        check([O, N], "roster.ignore", conf(roster_ignore=[O]), self.write_conf)
        check([O, N], "view.leads", conf(view_leads=[O]), self.write_conf)
        check([O, N], "view.pinned", conf(view_pinned=[O]), self.write_conf)
        check([O, N], f"relay.receivers に {N} を足す", conf(relay_receivers=["left", O]), self.write_conf)
        # reboot の最中
        lk = {}

        def hold():
            (self.d / "rt/claude-roster").mkdir(exist_ok=True)
            lk["f"] = open(self.d / "rt/claude-roster/reboot.lock", "w")
            fcntl.flock(lk["f"], fcntl.LOCK_EX)
        check([O, N], "reboot の最中", hold, lambda: lk["f"].close())
        # ゲームの起動の記録の持ち主
        launched = self.d / "rt/game/launched.json"

        def game():
            p = subprocess.Popen(["sleep", "61"])
            procs.append(p)
            launched.parent.mkdir(exist_ok=True)
            launched.write_text(json.dumps({"v": 1, "owner": O, "pid": p.pid}))
            c = json.loads(json.dumps(self.conf))
            c["guard_hook"] = {"guards": {"game": {"process": "^sleep 61$", "commands": [
                {"program": "^gamectl$", "block": ["quit"], "allow_owner": {"file": "$XDG_RUNTIME_DIR/game/launched.json",
                                                                           "option": "--owner"}}]}}}
            (self.d / "config.json").write_text(json.dumps(c))
        check([O, N], "ゲームを止めてから", game, self.write_conf)
        # OLD の Chrome が動いている
        def chrome():
            p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)",
                                  f"--user-data-dir={self.profiles / ('role-' + O)}"])
            procs.append(p)
        check([O, N], "claude-browser の Chrome が動いている", chrome, lambda: (procs[-1].kill(), procs[-1].wait()))
        # 一致しない控え
        pend = self.d / "data/rename.pending.json"
        check([O, N], "前の付け替え（x → y）が終わっていない",
              lambda: pend.write_text(json.dumps({"old": "x", "new": "y"})), lambda: pend.unlink())
        # --sweep は付け替えのあとだけ
        check([O, N, "--sweep"], "--sweep は付け替えが済んだあと")
        # 断ったあとは、ふつうに通る
        self.roster("rename", O, N)

    def test_rename_resumes_after_failure(self):
        O, N = self.OLD, self.NEW
        pend = self.d / "data/rename.pending.json"
        self.env["CLAUDE_ROSTER_RENAME_FAIL"] = "roster"
        r = self.roster("rename", O, N, ok=(1,))
        self.assertIn(f"claude-roster rename {O} {N} をもう一度", r.stderr)
        self.assertIn(N, self.saved()["sessions"])
        self.assertTrue((self.relay / "inbox" / O).exists())  # relay はまだ
        self.assertEqual(json.loads(pend.read_text())["session_id"], SID_C)
        # 違う付け替えは控えと合わないので断る
        self.assertIn(f"前の付け替え（{O} → {N}）", self.roster("rename", "a", "dev-z", ok=(3,)).stderr)
        self.env.pop("CLAUDE_ROSTER_RENAME_FAIL")
        r = self.roster("rename", O, N, "--json")
        self.assertTrue(json.loads(r.stdout)["resumed"])
        self.assertIn("前の付け替えの続き", r.stderr)
        self.assertFalse((self.relay / "inbox" / O).exists())
        self.assertEqual(json.loads((self.waits / "k-old.json").read_text())["role"], N)
        self.assertTrue((self.profiles / f"role-{N}").exists())
        self.assertFalse(pend.exists())
        # waits のあとで失敗（名簿・relay・waits は済み、ワークシートと browser が残る）→ 打ち直しで残りが移る
        self.env["CLAUDE_ROSTER_RENAME_FAIL"] = "waits"
        self.roster("rename", N, "dev-c", ok=(1,))
        self.assertEqual(json.loads((self.waits / "k-old.json").read_text())["role"], "dev-c")
        self.assertEqual(json.loads((self.ws / ("A" * 22) / "meta.json").read_text())["role"], N)
        self.assertTrue((self.profiles / f"role-{N}").exists())
        self.env.pop("CLAUDE_ROSTER_RENAME_FAIL")
        self.roster("rename", N, "dev-c")
        self.assertEqual(json.loads((self.ws / ("A" * 22) / "meta.json").read_text())["role"], "dev-c")
        self.assertTrue((self.profiles / "role-dev-c").exists())
        self.assertFalse((self.profiles / f"role-{N}").exists())
        self.assertFalse(pend.exists())
        self.assertIn("名簿に無い", self.roster("rename", N, "dev-c", ok=(3,)).stderr)

    def test_rename_sweep_moves_late_arrivals(self):
        O, N = self.OLD, self.NEW
        self.roster("rename", O, N)
        late = "20261222T000001000000-local"
        (self.relay / "inbox" / O).mkdir(parents=True)
        (self.relay / "inbox" / O / f"{late}.json").write_text('{"body": "遅れて届いた"}')
        before = self.saved()
        r = self.roster("rename", O, N, "--sweep", "--json")
        got = json.loads(r.stdout)
        self.assertTrue(got["sweep"])
        self.assertEqual(got["moved"]["relay"]["inbox"], 1)
        self.assertNotIn("roster", got["moved"])
        self.assertFalse((self.relay / "inbox" / O).exists())
        self.assertTrue((self.relay / "inbox" / N / f"{late}.json").exists())
        self.assertEqual(self.saved(), before)  # 名簿は触らない
        # 同じ名前のファイルが NEW の側にあり中身が違えば、残して「もう一度」と出す
        (self.relay / "inbox" / O).mkdir()
        (self.relay / "inbox" / O / f"{late}.json").write_text('{"body": "別"}')
        r = self.roster("rename", O, N, "--sweep", ok=(1,))
        # 打ち直しでは解けないので、手で片付ける両方のパスを出す
        self.assertIn(f"{self.relay / 'inbox' / O / (late + '.json')} と {self.relay / 'inbox' / N / (late + '.json')}", r.stderr)
        self.assertIn("手で消すか移して", r.stderr)
        self.assertTrue((self.relay / "inbox" / O / f"{late}.json").exists())

    # -- 続きから・控え --

    def add_sleeping(self, role, sid):
        rost = self.saved()
        rost["sessions"][role] = {"session_id": sid, "cwd": str(self.d / "work"), "name": role, "sleeping": True,
                                  "state": "sleeping", "slept_at": time.time()}
        next(t for t in rost["tabs"] if t["title"] == "standby")["roles"].append(role)
        (self.d / "data/roster.json").write_text(json.dumps(rost))

    def test_rename_resume_refuses_when_roster_disagrees(self):
        O, N = self.OLD, self.NEW
        pend = self.d / "data/rename.pending.json"
        # 名簿に OLD と NEW の両方がいる控え（NEW の項目を上書きしない）
        self.add_sleeping(N, SID_D)
        pend.write_text(json.dumps({"old": O, "new": N, "session_id": SID_C}))
        before = self.snap()
        r = self.roster("rename", O, N, ok=(3,))
        self.assertIn(f"名簿に {O} と {N} の両方がいる", r.stderr)
        self.assertEqual(self.snap(), before)
        self.assertEqual({O, N} & set(self.saved()["sessions"]), {O, N})
        # 控えの ID と名簿の OLD の ID が違う
        rost = self.saved()
        del rost["sessions"][N]
        next(t for t in rost["tabs"] if t["title"] == "standby")["roles"].remove(N)
        (self.d / "data/roster.json").write_text(json.dumps(rost))
        pend.write_text(json.dumps({"old": O, "new": N, "session_id": SID_D}))
        before = self.snap()
        r = self.roster("rename", O, N, ok=(3,))
        self.assertIn(f"名簿の {O} の会話 {SID_C[:8]} が、控えの会話 {SID_D[:8]} と違う", r.stderr)
        self.assertEqual(self.snap(), before)
        # 名簿に OLD がいなくて、NEW の ID が控えと違う（無関係な役割を吸い込まない）
        rost = self.saved()
        rost["sessions"][N] = rost["sessions"].pop(O)
        rost["sessions"][N]["session_id"] = SID_D
        for t in rost["tabs"]:
            t["roles"] = [N if x == O else x for x in t["roles"]]
        (self.d / "data/roster.json").write_text(json.dumps(rost))
        pend.write_text(json.dumps({"old": O, "new": N, "session_id": SID_C}))
        before = self.snap()
        r = self.roster("rename", O, N, ok=(3,))
        self.assertIn(f"名簿の {N} の会話 {SID_D[:8]} が、控えの会話 {SID_C[:8]} と違う", r.stderr)
        self.assertEqual(self.snap(), before)
        self.assertTrue((self.relay / "inbox" / O).exists())

    def test_rename_roster_refuses_to_overwrite(self):
        rost = {"version": R.VERSION, "sessions": {"a": {"session_id": SID_A}, "b": {"session_id": SID_B}},
                "tabs": [{"title": "standby", "roles": ["a", "b"]}]}
        with self.assertRaises(ValueError):
            R.rename_roster(rost, "a", "b")
        self.assertEqual(set(rost["sessions"]), {"a", "b"})

    def test_new_and_fork_refuse_names_in_pending(self):
        (self.d / "data/rename.pending.json").write_text(json.dumps({"old": "dev-x", "new": "dev-y", "session_id": None}))
        (self.d / "dev-y").mkdir()
        for role in ("dev-x", "dev-y"):
            with self.subTest(role=role):
                r = self.roster("new", role, "--cwd", str(self.d / "dev-y"), "--dry-run", ok=(3,))
                self.assertIn("付け替えの途中（dev-x → dev-y）", r.stderr)
        self.assertIn("付け替えの途中", self.roster("fork", "a", "dev-y", "--dry-run", ok=(3,)).stderr)
        self.roster("new", "dev-z", "--cwd", str(self.d / "dev-y"), "--dry-run")  # 控えに無い名前は通る

    def test_rename_resume_after_wake_points_to_sleep_new(self):
        O, N = self.OLD, self.NEW
        self.env["CLAUDE_ROSTER_RENAME_FAIL"] = "roster"
        self.roster("rename", O, N, ok=(1,))
        self.env.pop("CLAUDE_ROSTER_RENAME_FAIL")
        # 途中で wake NEW 済み（NEW のペインがいる）
        self.write_ls([win(1, "lead", []), win(2, "a", []), win(3, N, [])])
        r = self.roster("rename", O, N, ok=(3,))
        self.assertIn(f"claude-roster sleep {N} → claude-roster rename {O} {N} をもう一度", r.stderr)
        self.assertNotIn(f"sleep {O}", r.stderr)

    def test_rename_resume_after_relay_and_worksheet_steps(self):
        O, N = self.OLD, self.NEW
        for step, done, rest in (("relay", self.relay / "inbox" / N, self.waits / "k-old.json"),
                                 ("worksheet", self.ws / ("A" * 22) / "meta.json", self.profiles / f"role-{O}")):
            with self.subTest(step=step):
                self.env["CLAUDE_ROSTER_RENAME_FAIL"] = step
                old_name, new_name = (O, N) if step == "relay" else (N, "dev-c")
                self.roster("rename", old_name, new_name, ok=(1,))
                self.env.pop("CLAUDE_ROSTER_RENAME_FAIL")
                if step == "relay":
                    self.assertTrue(done.exists())
                    self.assertEqual(json.loads(rest.read_text())["role"], O)  # waits はまだ
                else:
                    self.assertEqual(json.loads(done.read_text())["role"], "dev-c")
                    self.assertTrue((self.profiles / f"role-{N}").exists())  # browser はまだ
                self.roster("rename", old_name, new_name)
                self.assertFalse((self.d / "data/rename.pending.json").exists())
        self.assertTrue((self.profiles / "role-dev-c").exists())
        self.assertEqual(json.loads((self.waits / "k-old.json").read_text())["role"], "dev-c")

    def test_rename_abandon(self):
        O, N = self.OLD, self.NEW
        self.assertIn("控えが無い", self.roster("rename", "--abandon", ok=(3,)).stderr)
        self.env["CLAUDE_ROSTER_RENAME_FAIL"] = "relay"
        self.roster("rename", O, N, ok=(1,))
        self.env.pop("CLAUDE_ROSTER_RENAME_FAIL")
        before = self.snap()
        out = self.roster("rename", "--abandon").stdout
        self.assertIn(f"付け替えの控え（{O} → {N}）を捨てた。この命令は何も移さない。いまの状態:", out)
        self.assertIn(f"プロファイル role-{O} は --sweep では移らない", out)
        self.assertIn(f"名簿: {N}", out)
        self.assertIn(f"{O}: claude-waits の待ち・ワークシート・プロファイル role-{O}", out)
        self.assertIn(f"{N}: relay の inbox 1", out)
        self.assertFalse((self.d / "data/rename.pending.json").exists())
        after = self.snap()
        before.pop("data/rename.pending.json")
        self.assertEqual(after, before)  # 控えを消すだけ
        self.assertIn("単独で", self.roster("rename", O, N, "--abandon", ok=(1,)).stderr)
        # 名簿が読めなくても控えは消せる
        pend = self.d / "data/rename.pending.json"
        pend.write_text(json.dumps({"old": O, "new": N, "session_id": SID_C}))
        (self.d / "data/roster.json").write_text("{壊れた")
        out = self.roster("rename", "--abandon").stdout
        self.assertIn("名簿: 読めない", out)
        self.assertFalse(pend.exists())

    def test_rename_reads_kitty_inside_lock(self):
        # 名簿のロックを待っている間に wake OLD が終わった（OLD のペインが出た）: ロックの中で読み直して断る
        import fcntl
        with open(self.d / "data/.lock", "w") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            p = subprocess.Popen([sys.executable, str(ROOT / "bin/claude-roster"), "rename", self.OLD, self.NEW],
                                 env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            time.sleep(1.0)  # rename がロックを待っている（前の作りなら、この間に kitty を読み終えている）
            self.assertIsNone(p.poll())
            self.write_ls([win(1, "lead", []), win(2, "a", []), win(3, self.OLD, [])])
        out, err = p.communicate(timeout=30)
        self.assertEqual(p.returncode, 3, out + err)
        self.assertIn("kitty に印のペインがある", err)
        self.assertIn(self.OLD, self.saved()["sessions"])

    # -- プロファイルの鍵 --

    def test_rename_refuses_new_whose_key_clashes(self):
        self.add_sleeping("dev.q", SID_D)  # 鍵は role-devq
        before = self.snap()
        r = self.roster("rename", self.OLD, "devq", ok=(3,))
        self.assertIn("dev.q と名前の小文字かプロファイルの鍵 role-devq が重なる", r.stderr)
        self.assertEqual(self.snap(), before)

    def test_rename_shared_key_keeps_profile(self):
        # OLD（dev.q）の鍵 role-devq を devq と共有: プロファイルは移さず・消さず、Chrome が動いていても断らない
        self.add_sleeping("dev.q", SID_D)
        self.add_sleeping("devq", SID_B)
        prof = self.profiles / "role-devq"
        prof.mkdir()
        (self.d / "rt/claude-browser/role-devq.json").write_text("{}")
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", f"--user-data-dir={prof}"])
        self.addCleanup(lambda: (p.kill(), p.wait()))
        out = self.roster("rename", "dev.q", "dev-r").stdout
        self.assertIn("プロファイル role-devq は devq と共有なので移さない", out)
        self.assertTrue(prof.exists())
        self.assertFalse((self.profiles / "role-dev-r").exists())
        self.assertTrue((self.d / "rt/claude-browser/role-devq.json").exists())
        self.assertIn("dev-r", self.saved()["sessions"])

    def test_move_browser_ledger_clash_keeps_runtime(self):
        import rename as RN
        root, st = self.profiles, self.d / "rt/claude-browser"
        led = json.loads((root / "ledger.json").read_text())
        led["role-dev-b"] = {"notes": ["新"]}
        (root / "ledger.json").write_text(json.dumps(led))
        conflicts = []
        RN.move_browser(root, st, self.OLD, self.NEW, conflicts=conflicts)
        self.assertIn((f"{root / 'ledger.json'} の鍵 role-dev-a", f"{root / 'ledger.json'} の鍵 role-dev-b"), conflicts)
        self.assertTrue((st / "role-dev-a.json").exists())  # 衝突のあいだは runtime の記録を残す
        self.assertEqual(json.loads((root / "ledger.json").read_text())["role-dev-b"], {"notes": ["新"]})
        # フォルダの衝突も同じ
        (root / "role-dev-b").mkdir(exist_ok=True)
        (root / "role-dev-c").mkdir()
        conflicts = []
        RN.move_browser(root, st, "dev-b", "dev-c", conflicts=conflicts)
        self.assertEqual(conflicts, [(str(root / "role-dev-b"), str(root / "role-dev-c"))])
        # フォルダだけの衝突でも、台帳の鍵は動かさない（半端に移さない）
        led = json.loads((root / "ledger.json").read_text())
        self.assertEqual((led.get("role-dev-b"), "role-dev-c" in led), ({"notes": ["新"]}, False))
        self.assertTrue((root / "role-dev-a").exists())  # 台帳の衝突のときはフォルダも動かさない
        # 台帳の書き換えは 0600 の一時ファイルから
        (root / "ledger.json").write_text(json.dumps({"role-x1": {}}))
        RN.move_browser(root, st, "x1", "x2")
        self.assertEqual(oct((root / "ledger.json").stat().st_mode & 0o777), oct(0o600))

    # -- ロック・合わせ方・最後の見回し --

    def test_rename_relay_lock_timeout_is_retryable(self):
        import fcntl
        self.env["CLAUDE_ROSTER_RENAME_LOCK_WAIT"] = "0.3"
        with open(self.relay / ".lock", "w") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            r = self.roster("rename", self.OLD, self.NEW, ok=(1,))
        self.assertIn("ロックを取れない", r.stderr)
        self.assertIn(f"claude-roster rename {self.OLD} {self.NEW} をもう一度", r.stderr)
        self.assertTrue((self.d / "data/rename.pending.json").exists())
        # ワークシートのロックも上限つき
        with open(self.ws / ".lock", "w") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            r = self.roster("rename", self.OLD, self.NEW, ok=(1,))
        self.assertIn("ワークシートのロックを取れない", r.stderr)
        self.roster("rename", self.OLD, self.NEW)
        self.assertFalse((self.d / "data/rename.pending.json").exists())

    def test_rename_merges_pending_sent_and_fixes_other_outbox(self):
        O, N = self.OLD, self.NEW
        (self.relay / "wake" / f"{N}.pending.json").write_text(json.dumps({"20261222T000009000000-x": {"t": 9}}))
        (self.relay / "wake" / f"{N}.sent.json").write_text(json.dumps([5.0]))
        k = json.loads((self.waits / "k-other.json").read_text())
        k["outbox"].append({"id": "o2", "owner": O, "body": "b2", "t": 2, "what": "w"})
        (self.waits / "k-other.json").write_text(json.dumps(k))
        self.roster("rename", O, N)
        pend = json.loads((self.relay / "wake" / f"{N}.pending.json").read_text())
        self.assertEqual(set(pend), {self.INBOX_ID, "20261222T000009000000-x"})
        self.assertEqual(json.loads((self.relay / "wake" / f"{N}.sent.json").read_text()), [1.0, 5.0])
        k = json.loads((self.waits / "k-other.json").read_text())
        self.assertEqual((k["role"], [x["owner"] for x in k["outbox"]]), ("a", ["a", N]))

    def test_rename_final_sweep_moves_late_arrival(self):
        hook = self.d / "bin/rename-hook"
        late = self.relay / "inbox" / self.OLD / "20261222T000002000000-local.json"
        hook.write_text(f"#!/bin/bash\n[ \"$1\" = browser ] && mkdir -p {late.parent} && echo '{{\"body\": \"x\"}}' > {late}\nexit 0\n")
        hook.chmod(0o755)
        self.env["CLAUDE_ROSTER_RENAME_TEST_HOOK"] = str(hook)
        self.roster("rename", self.OLD, self.NEW)
        self.assertFalse(late.exists())
        self.assertTrue((self.relay / "inbox" / self.NEW / late.name).exists())


class StatusShells(unittest.TestCase):
    """claude-roster status の「背景のシェル」の行（長く続く子のシェル）。"""

    def test_session_pids(self):
        saved = {"sessions": {"a": {"session_id": SID_A}, "b": {"session_id": SID_B}, "c": {"session_id": SID_C},
                              "z": {"session_id": SID_D, "sleeping": True}}}
        now = {"sessions": {"a": {"pid": 11, "state": "running", "session_id": SID_A},
                            "b": {"pid": None, "state": "waiting", "session_id": SID_B},
                            "n": {"pid": 15, "state": "running", "session_id": SID_L}}}
        live = [{"sessionId": SID_B, "pid": 12}, {"sessionId": SID_C, "pid": 13}, "x"]
        self.assertEqual(R.session_pids(saved, now, live), [("a", 11), ("b", 12), ("c", 13), ("n", 15)])
        # kitty が見つからない（いまの名簿が無い）ときは、名簿の session_id で生きているセッションから引く
        self.assertEqual(R.session_pids(saved, None, live), [("b", 12), ("c", 13)])
        self.assertEqual(R.session_pids({"sessions": {}}, None, []), [])

    def test_shell_lines(self):
        long = {11: [(901, 7300, "until ! pgrep -f x; do sleep 2; done")], 12: []}
        lines = R.shell_lines([("a", 11), ("b", 12)], lambda pid: long.get(pid, []),
                              lambda pid, age, cmd: f"背景のシェル pid {pid}: {cmd}")
        self.assertEqual(lines, ["a: 背景のシェル pid 901: until ! pgrep -f x; do sleep 2; done"])


if __name__ == "__main__":
    unittest.main()
