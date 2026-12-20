#!/usr/bin/env python3
"""claude-view equalize --window（キーを押したペインのタブを並べ直す）のテスト。

利用者の報告「ctrl+shift+lの再レイアウトすると、先頭のタブだけ切り替わって今操作中のタブは変わりません」。
kitty は偽物（tests/run.py の決まり）。偽の kitten はタブごとの splits の分割の木・入力先・前のタブを持ち、
kitty 0.51 のソースの動きをまねる:
- detach-window: 移すのは window group ごと（overlay も一緒。Tab.detach_window）。移した先のタブでは、入力先の葉を
  左右に割って右に入り（Splits.add_non_overlay_window、split_axis の既定 horizontal、after=True）、入力先になる。
  移した先のタブが前に出て、--stay-in-tab なら呼ぶ前に前にあったタブへ戻る（rc/detach_window.py、
  Boss._move_window_to）。空になったタブは消える（_cleanup_tab_after_window_removal）。--target-tab @title は題が
  ちょうど同じタブ、無ければ --create-if-missing で末尾に作る。
- action layout_action rotate / bias N: 前のタブの入力先の葉のすぐ外側の分割の向きを変える／入力先が N% になる。
- focus-window: そのペインのタブを前に出し、入力先にする。
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
from geometry import split_rects, tab_pane_fraction  # noqa: E402
from view import lead_notes, lead_of_roles, plan, tab_lead, tab_plan, tab_rows  # noqa: E402

VIEW = ROOT / "bin" / "claude-view"
WORK = "claude-view-work"

FAKE = r'''#!PYTHON
import json, sys
state_path, calls_path = STATE, CALLS
a = sys.argv[1:]
st = json.load(open(state_path))
cmd = [x for i, x in enumerate(a) if x != "@" and x != "--to" and (i == 0 or a[i - 1] != "--to")]
open(calls_path, "a").write(json.dumps(cmd) + "\n")
if st.get("fail_on") and st["fail_on"] in cmd:
    sys.exit(1)
if st.get("fail_nth") and cmd[:1] == [st["fail_nth"][0]]:
    # その種類の操作の n 回目で kitty が失敗する（途中で失敗したときの戻しのテスト）
    st["fail_nth"][1] -= 1
    if st["fail_nth"][1] == 0:
        st["fail_nth"] = None
        json.dump(st, open(state_path, "w"))
        sys.exit(1)

def arg(name):
    return cmd[cmd.index(name) + 1] if name in cmd else None

def leaves(t):
    if t is None:
        return []
    if isinstance(t, int):
        return [t]
    return leaves(t.get("one")) + leaves(t.get("two"))

def prune(t, wid):
    if t is None or t == wid:
        return None
    if isinstance(t, int):
        return t
    one, two = prune(t.get("one"), wid), prune(t.get("two"), wid)
    if one is None or two is None:
        return one if two is None else two
    return dict(t, one=one, two=two)

def replace(t, old, new):
    if t == old:
        return new
    if isinstance(t, dict):
        return dict(t, one=replace(t.get("one"), old, new), two=replace(t.get("two"), old, new))
    return t

def parent(t, wid):
    if isinstance(t, dict):
        if t.get("one") == wid or t.get("two") == wid:
            return t
        return parent(t.get("one"), wid) or parent(t.get("two"), wid)
    return None

def base(wid):
    for b, ovs in st["overlays"].items():
        if wid in ovs:
            return int(b)
    return wid

def tab_of(wid):
    return next((t for t in st["tabs"] if base(wid) in leaves(t["tree"])), None)

def front_tab():
    return next(t for t in st["tabs"] if t["id"] == st["active_tab"])

if cmd[:1] == ["ls"]:
    tabs = []
    for t in st["tabs"]:
        ids = leaves(t["tree"])
        groups = [{"id": g, "windows": [g] + st["overlays"].get(str(g), [])} for g in ids]
        ls_state = {"class": t["layout"].capitalize(),
                    "all_windows": {"window_groups": [{"id": g["id"], "window_ids": g["windows"]} for g in groups]}}
        if t["layout"] == "splits":
            ls_state["pairs"] = t["tree"] if isinstance(t["tree"], dict) else {"one": t["tree"]}
        wins = []
        for g in groups:
            for w in g["windows"]:
                role = st["roles"].get(str(w))
                wins.append({"id": w, "is_active": w == t["active"], "columns": 50, "lines": 40, "neighbors": {},
                             "user_vars": {"role": role} if role else {}})
        tabs.append({"id": t["id"], "title": t["title"], "is_active": t["id"] == st["active_tab"],
                     "layout": t["layout"], "layout_state": ls_state, "groups": groups, "windows": wins})
    sys.stdout.write(json.dumps([{"id": 1, "is_active": True, "is_focused": True, "tabs": tabs}]))
    if st.pop("lead_joins_after_ls", False):
        # 1 回目の ls のあとで、統括（1）が利用者のタブ（2）の左の列へ移ってきた
        main = next(t for t in st["tabs"] if t["id"] == 1)
        main["tree"] = prune(main["tree"], 1)
        main["active"] = leaves(main["tree"])[0]
        user = next(t for t in st["tabs"] if t["id"] == 2)
        user["tree"] = {"bias": 0.25, "one": 1, "two": user["tree"]}
    st["ls_count"] = st.get("ls_count", 0) + 1
    mv = st.get("move_after_ls")
    if mv and st["ls_count"] == mv["n"]:
        # n 回目の ls のあとで、ペイン wid がタブ to の左の列へ移った（ロックを待つ間に利用者が動かした）
        src = tab_of(mv["wid"])
        src["tree"] = prune(src["tree"], mv["wid"])
        if src["active"] == mv["wid"]:
            src["active"] = (leaves(src["tree"]) or [None])[0]
        dest = next(t for t in st["tabs"] if t["id"] == mv["to"])
        dest["tree"] = mv["wid"] if dest["tree"] is None else {"bias": 0.25, "one": mv["wid"], "two": dest["tree"]}
        st["move_after_ls"] = None
elif cmd[:1] == ["set-tab-title"]:
    t = next(t for t in st["tabs"] if t["id"] == int(arg("--match").split(":")[1]))
    t["title"] = cmd[-1]
elif cmd[:1] == ["detach-window"]:
    wid = int(arg("--match").split(":")[1])
    target = arg("--target-tab")
    if target == "@title":
        dest = next((t for t in st["tabs"] if t["title"] == arg("--tab-title")), None)
        if dest is None and "--create-if-missing" in cmd:
            dest = {"id": max(t["id"] for t in st["tabs"]) + 1, "title": arg("--tab-title"), "layout": "splits",
                    "tree": None, "active": None}
            st["tabs"].append(dest)
    else:
        dest = next(t for t in st["tabs"] if t["id"] == int(target.split(":")[1]))
    src = tab_of(wid)
    before = st["active_tab"]
    if src is not dest:
        src["tree"] = prune(src["tree"], wid)
        if src["active"] == wid:
            src["active"] = (leaves(src["tree"]) or [None])[0]
        if dest["tree"] is None:
            dest["tree"] = wid
        else:
            dest["tree"] = replace(dest["tree"], dest["active"], {"one": dest["active"], "two": wid})
        dest["active"] = wid
        st["active_tab"] = dest["id"]
        if "--stay-in-tab" in cmd:
            st["active_tab"] = before
        if src["tree"] is None:
            st["tabs"].remove(src)
elif cmd[:1] == ["focus-window"]:
    wid = int(arg("--match").split(":")[1])
    t = tab_of(wid)
    st["active_tab"] = t["id"]
    t["active"] = base(wid)
    st["focused"] = wid
elif cmd[:1] == ["goto-layout"]:
    t = tab_of(int(arg("--match").split(":")[1]))
    t["layout"] = cmd[-1]
elif cmd[:3] == ["action", "layout_action", "rotate"]:
    t = front_tab()
    p = parent(t["tree"], t["active"])
    if p is not None:
        p["horizontal"] = not p.get("horizontal", True)
elif cmd[:3] == ["action", "layout_action", "bias"]:
    t = front_tab()
    p = parent(t["tree"], t["active"])
    if p is not None:
        b = int(cmd[3]) / 100
        p["bias"] = b if p["one"] == t["active"] else 1 - b
st.setdefault("fronts", []).append(st["active_tab"])
if cmd[:1] == ["focus-window"] or cmd[:1] == ["detach-window"]:
    t = front_tab()
    if st.get("focused") is None or base(st["focused"]) != t["active"]:
        st["focused"] = t["active"]
json.dump(st, open(state_path, "w"))
'''

ROLES = {"1": "lead", "2": "dev-a", "3": "dev-b", "4": "dev-c",
         "11": "w-a", "12": "w-b", "13": "w-c", "14": "w-d", "15": "w-e", "16": "w-f"}
# 統括のタブ: 左 lead、右は上段 dev-a,dev-b、下段 dev-c
MAIN_TREE = {"bias": 0.33, "one": 1, "two": {"horizontal": False, "one": {"one": 2, "two": 3}, "two": 4}}
# 統括のいないタブ（題 standby）: 2/1/1/2 の 4 段で、大きさが不ぞろい
UNEVEN = {"horizontal": False, "bias": 0.4,
          "one": {"bias": 0.3, "one": 11, "two": 12},
          "two": {"horizontal": False, "bias": 0.2, "one": 13,
                  "two": {"horizontal": False, "bias": 0.6, "one": 14, "two": {"bias": 0.7, "one": 15, "two": 16}}}}
# 4/2 の 2 段（報告の例）
TWO_ROWS = {"horizontal": False, "bias": 0.62,
            "one": {"bias": 0.1, "one": 11, "two": {"bias": 0.4, "one": 12, "two": {"one": 13, "two": 14}}},
            "two": {"bias": 0.8, "one": 15, "two": 16}}


def rows_of(tree):
    """木から、上端の y が同じ葉を同じ段にした [[(葉, x, w, h), …], …]。"""
    rects = split_rects(tree if isinstance(tree, dict) else {"one": tree})
    if isinstance(tree, int):
        rects = {tree: (0.0, 0.0, 1.0, 1.0)}
    cells = sorted((round(y, 2), x, g, w, h) for g, (x, y, w, h) in rects.items())
    rows, last = [], None
    for y, x, g, w, h in cells:
        if y != last:
            rows.append([])
            last = y
        rows[-1].append((g, x, w, h))
    return rows


class TabHarness(unittest.TestCase):
    """偽の kitten と設定の用意（テストを持たない土台。EqualizeTab と EqualizeLeads で共有）。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.state = self.d / "state.json"
        self.calls = self.d / "calls"
        k = self.d / "kitten"
        k.write_text(FAKE.replace("PYTHON", sys.executable).replace("STATE", repr(str(self.state)))
                     .replace("CALLS", repr(str(self.calls))))
        k.chmod(0o755)
        self.conf = self.d / "config.json"
        # 段の数の上限は明示で外す（既定の 2 では 4 段・3 段のタブの切り直しの試験にならない）。既定の 2 は
        # test_max_rows_default_is_two で見る
        self.conf.write_text(json.dumps({"view": {"guard": [], "left": "lead", "max_rows": None}}))
        (self.d / "run").mkdir()
        self.env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(self.d), "LANG": "C.UTF-8",
                    "CLAUDE_KITTY_KITTEN": str(k), "CLAUDE_KITTY_CONFIG": str(self.conf),
                    "XDG_RUNTIME_DIR": str(self.d / "run")}
        self.set_state()

    def tearDown(self):
        self.tmp.cleanup()

    def set_state(self, tree=UNEVEN, layout="splits", active=14, overlays=None, roles=None, main_tree=MAIN_TREE,
                  active_tab=2, **extra):
        st = {"roles": dict(ROLES if roles is None else roles), "overlays": overlays or {},
              "active_tab": active_tab, "focused": active, "tabs": [
                  {"id": 1, "title": "main", "layout": "splits", "tree": main_tree, "active": 1},
                  {"id": 2, "title": "standby", "layout": layout, "tree": tree, "active": active}]}
        st.update(extra)
        self.state.write_text(json.dumps(st))

    def st(self):
        return json.loads(self.state.read_text())

    def tab(self, tid):
        return next((t for t in self.st()["tabs"] if t["id"] == tid), None)

    def run_view(self, *args, pinned=None, **env):
        if pinned is not None:
            self.conf.write_text(json.dumps({"view": {"guard": [], "left": "lead", "pinned": pinned, "max_rows": None}}))
        return subprocess.run([sys.executable, str(VIEW), "--to", "unix:/fake.sock", *args], env=dict(self.env, **env),
                              capture_output=True, text=True, timeout=60)

    def errors(self):
        log = self.d / "run" / "claude-view" / "errors.log"
        return log.read_text() if log.exists() else ""

    def add_tab(self, tab):
        st = self.st()
        st["tabs"].append(tab)
        self.state.write_text(json.dumps(st))

    def windows_of(self, tid):
        t = self.tab(tid)
        return sorted(g for row in rows_of(t["tree"]) for g, *_ in row) if t else []

    def changes(self):
        if not self.calls.exists():
            return []
        return [c for c in (json.loads(x) for x in self.calls.read_text().splitlines())
                if c[0] not in ("ls", "set-tab-title")]

    def assert_equal_rows(self, tree, sizes):
        rows = rows_of(tree)
        self.assertEqual([len(r) for r in rows], sizes)
        for row in rows:
            self.assertAlmostEqual(row[0][3], 1 / len(rows), delta=0.011)   # 段の高さは等分
            for _, _, w, h in row:
                self.assertAlmostEqual(w, 1 / len(row), delta=0.011)        # 段の中の幅は等分
                self.assertAlmostEqual(h, row[0][3], delta=1e-9)

    def assert_main_untouched(self):
        self.assertEqual(self.tab(1)["tree"], MAIN_TREE)
        matched = {c[c.index("--match") + 1] for c in self.changes() if "--match" in c}
        self.assertFalse(matched & {f"id:{w}" for w in (1, 2, 3, 4)}, matched)
        targets = {c[c.index("--target-tab") + 1] for c in self.changes() if "--target-tab" in c}
        self.assertNotIn("id:1", targets)
        self.assertNotIn("standby", json.dumps(self.changes()))  # standby タブへ下げる（park）操作も出ない



class EqualizeTab(TabHarness):
    # --- (1)(2) 統括のいないタブだけを並べ直し、--balance で段の数を保って人数をそろえる ---

    def test_other_tab_balance_2_1_1_2(self):
        r = self.run_view("equalize", "--balance", "--window", "14")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("段の人数をそろえた: w-a,w-b/w-c,w-d/w-e/w-f", r.stdout)
        tree = self.tab(2)["tree"]
        self.assertEqual(sorted(tree and [g for row in rows_of(tree) for g, *_ in row]), [11, 12, 13, 14, 15, 16])
        self.assertEqual([[g for g, *_ in row] for row in rows_of(tree)], [[11, 12], [13, 14], [15], [16]])
        self.assert_equal_rows(tree, [2, 2, 1, 1])
        self.assert_main_untouched()
        self.assertIsNone(next((t for t in self.st()["tabs"] if t["title"] == WORK), None))  # 作業用のタブは消えた
        self.assertEqual([t["title"] for t in self.st()["tabs"]], ["main", "standby"])

    def test_other_tab_plain_keeps_rows(self):
        r = self.run_view("equalize", "--window", "14")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("段の人数をそろえた", r.stdout)
        self.assert_equal_rows(self.tab(2)["tree"], [2, 1, 1, 2])
        self.assert_main_untouched()

    def test_two_rows_4_2_to_3_3(self):
        self.set_state(tree=TWO_ROWS, active=12)
        r = self.run_view("equalize", "--balance", "--window", "12")
        self.assertEqual(r.returncode, 0, r.stderr)
        tree = self.tab(2)["tree"]
        self.assertEqual([[g for g, *_ in row] for row in rows_of(tree)], [[11, 12, 13], [14, 15, 16]])
        self.assert_equal_rows(tree, [3, 3])
        self.assert_main_untouched()

    def test_dry_run_ops_for_two_rows(self):
        self.set_state(tree=TWO_ROWS, active=12)
        r = self.run_view("--dry-run", "equalize", "--balance", "--window", "12")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.splitlines(), [
            "段の人数をそろえた: w-a,w-b,w-c/w-d,w-e,w-f",
            "stash w-b", "stash w-c", "stash w-d", "stash w-e", "stash w-f",
            "focus w-a", "bring w-d", "focus w-d", "rotate",
            "focus w-a", "bias 50",
            "focus w-a", "bring w-b", "focus w-b", "bring w-c",
            "focus w-a", "bias 33", "focus w-b", "bias 50",
            "focus w-d", "bring w-e", "focus w-e", "bring w-f",
            "focus w-d", "bias 33", "focus w-e", "bias 50",
            "focus-id w-b"])
        self.assertEqual(self.changes(), [])

    def test_max_rows_other_tab(self):
        # view.max_rows: 統括のいないタブの 2/1/1/2 の 4 段を 2 段に切り直す（利用者「基本的に2行にしてほしい」）
        self.conf.write_text(json.dumps({"view": {"guard": [], "left": "lead", "max_rows": 2}}))
        r = self.run_view("--dry-run", "equalize", "--balance", "--window", "14")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.splitlines()[0], "段の人数をそろえた: w-a,w-b,w-c/w-d,w-e,w-f")
        self.assertEqual(r.stdout.splitlines()[1:], [" ".join(map(str, (
            {11: "w-a", 12: "w-b", 13: "w-c", 14: "w-d", 15: "w-e", 16: "w-f"}.get(x, x)
            if isinstance(x, int) and op[0] != "bias" else x for x in op)))
            for op in tab_plan([[11, 12, 13], [14, 15, 16]], back=14)])
        self.assertEqual(self.changes(), [])
        # --balance が無ければ段の数は変えない
        r = self.run_view("--dry-run", "equalize", "--window", "14")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("段の人数をそろえた", r.stdout)
        self.assertEqual(r.stdout.splitlines(), [" ".join(map(str, (
            {11: "w-a", 12: "w-b", 13: "w-c", 14: "w-d", 15: "w-e", 16: "w-f"}.get(x, x)
            if isinstance(x, int) and op[0] != "bias" else x for x in op)))
            for op in tab_plan([[11, 12], [13], [14], [15, 16]], back=14)])

    def test_max_rows_main_tab(self):
        # 統括のタブ: 右が 1 列 3 段（dev-a/dev-b/dev-c）を 2 段に切り直す
        three = {"bias": 0.33, "one": 1,
                 "two": {"horizontal": False, "one": 2, "two": {"horizontal": False, "one": 3, "two": 4}}}
        self.set_state(active_tab=1, main_tree=three)
        self.conf.write_text(json.dumps({"view": {"guard": [], "left": "lead", "max_rows": 2}}))
        want = [" ".join(map(str, op)) for op in plan("lead", [["dev-a", "dev-b"], ["dev-c"]],
                                                        ["lead", "dev-a", "dev-b", "dev-c"])]
        for extra, tail in (((), []), (("--window", "3"), ["focus-id 3"])):
            with self.subTest(extra=extra):
                r = self.run_view("--dry-run", "equalize", "--balance", *extra)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(r.stdout.splitlines(), ["段の人数をそろえた: dev-a,dev-b/dev-c"] + want + tail)
        # 明示の null なら 3 段のまま（上限なし）
        self.conf.write_text(json.dumps({"view": {"guard": [], "left": "lead", "max_rows": None}}))
        r = self.run_view("--dry-run", "equalize", "--balance")
        self.assertEqual(r.stdout.splitlines(), [" ".join(map(str, op)) for op in plan(
            "lead", [["dev-a"], ["dev-b"], ["dev-c"]], ["lead", "dev-a", "dev-b", "dev-c"])])
        # 書かなければ既定の 2 段に切り直す
        self.conf.write_text(json.dumps({"view": {"guard": [], "left": "lead"}}))
        r = self.run_view("--dry-run", "equalize", "--balance")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.splitlines(), ["段の人数をそろえた: dev-a,dev-b/dev-c"] + want)

    def test_max_rows_default_is_two(self):
        # view.max_rows を書かなければ 2: 統括のいないタブの 2/1/1/2 の 4 段を 2 段に切り直す
        for conf in ({"view": {"guard": [], "left": "lead"}}, {"view": {"guard": [], "left": "lead", "max_rows": 2}}):
            with self.subTest(conf=conf):
                self.conf.write_text(json.dumps(conf))
                r = self.run_view("--dry-run", "equalize", "--balance", "--window", "14")
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(r.stdout.splitlines()[0], "段の人数をそろえた: w-a,w-b,w-c/w-d,w-e,w-f")
        # 設定ファイルが無いときも 2
        self.conf.unlink()
        r = self.run_view("--dry-run", "equalize", "--balance", "--window", "14")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.splitlines()[0], "段の人数をそろえた: w-a,w-b,w-c/w-d,w-e,w-f")
        # --balance が無ければ既定でも段の数は変えない（効く場面は増えない）
        self.conf.write_text(json.dumps({"view": {"guard": [], "left": "lead"}}))
        r = self.run_view("--dry-run", "equalize", "--window", "14")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("段の人数をそろえた", r.stdout)

    def test_stash_goes_to_work_tab_not_standby(self):
        # standby タブ自身を並べ直すので、standby へは下げない（下げると移らず、組み直しが崩れる）
        r = self.run_view("equalize", "--balance", "--window", "14")
        self.assertEqual(r.returncode, 0, r.stderr)
        stashes = [c for c in self.changes() if c[0] == "detach-window" and "@title" in c]
        self.assertEqual(len(stashes), 5)
        for c in stashes:
            self.assertEqual(c[c.index("--tab-title") + 1], WORK)
            self.assertIn("--stay-in-tab", c)
        for c in self.changes():
            if c[0] == "detach-window" and "@title" not in c:
                self.assertEqual(c[c.index("--target-tab") + 1], "id:2")

    # --- (3) 入力先は押したペインに戻り、利用者のいるタブは変わらない ---

    def test_focus_returns_to_pressed_pane(self):
        for pressed in (11, 14, 16):
            with self.subTest(pressed=pressed):
                self.set_state(active=pressed)
                self.calls.unlink(missing_ok=True)
                r = self.run_view("equalize", "--balance", "--window", str(pressed))
                self.assertEqual(r.returncode, 0, r.stderr)
                st = self.st()
                self.assertEqual(st["focused"], pressed)
                self.assertEqual(st["active_tab"], 2)
                self.assertEqual(self.tab(2)["active"], pressed)
                self.assertEqual(self.changes()[-1], ["focus-window", "--match", f"id:{pressed}"])
                # どの操作のあとも、前に出ているのは利用者のタブ（統括のタブ・作業用のタブを前に出したままにしない）
                self.assertEqual(set(st["fronts"]), {2})

    def test_no_close_or_send_text(self):
        r = self.run_view("equalize", "--balance", "--window", "14")
        self.assertEqual(r.returncode, 0, r.stderr)
        flat = json.dumps(self.changes())
        for bad in ("close-window", "close-tab", "close-os-window", "send-text", "send-key", "goto-layout"):
            self.assertNotIn(bad, flat)

    # --- (4) 引数なし・統括のタブで押したときは今までどおり ---

    def test_no_window_is_unchanged(self):
        self.set_state(active_tab=1)
        r = self.run_view("--dry-run", "equalize", "--balance")
        self.assertEqual(r.returncode, 0, r.stderr)
        want = [" ".join(map(str, op)) for op in plan("lead", [["dev-a", "dev-b"], ["dev-c"]],
                                                        ["lead", "dev-a", "dev-b", "dev-c"])]
        self.assertEqual(r.stdout.splitlines(), want)
        # 押したタブの指定が無いと、利用者がほかのタブにいても統括のタブを並べ替える（今までの動き）
        self.set_state(active_tab=2)
        r = self.run_view("--dry-run", "equalize", "--balance")
        self.assertEqual(r.stdout.splitlines(), want)

    def test_plan_unchanged_by_refactor(self):
        # build_rows に切り出す前の plan の出力（0.9.12 の lib/view.py）
        self.assertEqual(plan("L", [["a", "b"], ["c"]], ["L", "a", "b", "c"]), [
            ("park", "a"), ("park", "b"), ("park", "c"), ("focus", "L"), ("bring", "a"), ("focus", "L"),
            ("bias", 33), ("focus", "a"), ("bring", "c"), ("focus", "c"), ("rotate",), ("focus", "a"), ("bias", 50),
            ("focus", "a"), ("bring", "b"), ("focus", "a"), ("bias", 50), ("focus", "L")])
        self.assertEqual(plan("L", [], ["L", "x"]), [("park", "x"), ("focus", "L")])

    def test_window_in_lead_tab_same_plus_focus_back(self):
        self.set_state(active_tab=1)
        want = [" ".join(map(str, op)) for op in plan("lead", [["dev-a", "dev-b"], ["dev-c"]],
                                                        ["lead", "dev-a", "dev-b", "dev-c"])]
        r = self.run_view("--dry-run", "equalize", "--balance", "--window", "3")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.splitlines(), want + ["focus-id 3"])
        # 押したのが統括なら、plan の最後（統括へ戻す）のまま
        r = self.run_view("--dry-run", "equalize", "--balance", "--window", "1")
        self.assertEqual(r.stdout.splitlines(), want)

    def test_window_in_lead_tab_runs_and_returns_focus(self):
        self.set_state(active_tab=1)
        r = self.run_view("equalize", "--balance", "--window", "3")
        self.assertEqual(r.returncode, 0, r.stderr)
        st = self.st()
        self.assertEqual((st["focused"], st["active_tab"]), (3, 1))
        self.assertEqual(self.tab(2)["tree"], UNEVEN)  # ほかのタブはそのまま

    # --- (5) stack・tall のタブでは何も送らない ---

    def test_stack_and_tall_send_nothing(self):
        for layout in ("stack", "tall"):
            with self.subTest(layout=layout):
                self.set_state(layout=layout)
                self.calls.unlink(missing_ok=True)
                log = self.d / "run" / "claude-view" / "errors.log"
                log.unlink(missing_ok=True)
                r = self.run_view("equalize", "--balance", "--window", "14")
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(len(r.stderr.splitlines()), 1, r.stderr)
                self.assertIn(layout, r.stderr)
                self.assertIn("並べ直さない", log.read_text())
                self.assertEqual(self.changes(), [])

    # --- (6) 端: ペインが 1 つだけ、overlay、role の無いペイン ---

    def test_single_pane(self):
        self.set_state(tree=15, active=15)
        r = self.run_view("equalize", "--balance", "--window", "15")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.changes(), [])
        self.assertEqual(self.tab(2)["tree"], 15)

    def test_overlay_not_counted_and_focus_returns_to_overlay(self):
        # w-b（12）に claude-show の画像（99）を重ねている。押したのはその画像
        tree = {"horizontal": False, "bias": 0.7, "one": {"bias": 0.2, "one": 11, "two": 12}, "two": 13}
        self.set_state(tree=tree, active=12, overlays={"12": [99]}, focused=99)
        st = self.st(); st["focused"] = 99; self.state.write_text(json.dumps(st))
        r = self.run_view("--dry-run", "equalize", "--balance", "--window", "99")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("#99", "".join(r.stdout.splitlines()[:-1]))   # 段に数えない
        self.assertEqual(r.stdout.splitlines()[-1], "focus-id #99")
        r = self.run_view("equalize", "--balance", "--window", "99")
        self.assertEqual(r.returncode, 0, r.stderr)
        tree = self.tab(2)["tree"]
        self.assertEqual([[g for g, *_ in row] for row in rows_of(tree)], [[11, 12], [13]])
        self.assert_equal_rows(tree, [2, 1])
        self.assertEqual(self.st()["focused"], 99)
        self.assertEqual(self.st()["overlays"], {"12": [99]})

    def test_roleless_pane_is_arranged(self):
        # role の無いペイン（ただのシェルなど）もタブから出さずに並べ直す（id で呼ぶので役割が要らない）
        roles = dict(ROLES)
        del roles["13"]
        self.set_state(roles=roles)
        r = self.run_view("equalize", "--balance", "--window", "14")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("段の人数をそろえた: w-a,w-b/#13,w-d/w-e/w-f", r.stdout)
        self.assert_equal_rows(self.tab(2)["tree"], [2, 2, 1, 1])

    def test_pinned_not_applied_to_other_tab(self):
        r = self.run_view("--dry-run", "equalize", "--balance", "--window", "14", pinned=["w-e"])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("段の人数をそろえた: w-a,w-b/w-c,w-d/w-e/w-f", r.stdout)

    def test_failure_brings_panes_back(self):
        # 途中（bias）で kitty が失敗しても、作業用のタブに移したペインを元のタブへ戻し、入力先を押したペインへ戻す
        self.set_state(fail_on="bias")
        r = self.run_view("equalize", "--balance", "--window", "14")
        self.assertEqual(r.returncode, 1)
        self.assertTrue((self.d / "run" / "claude-view" / "errors.log").exists())
        st = self.st()
        self.assertEqual([t["title"] for t in st["tabs"]], ["main", "standby"])
        self.assertEqual(sorted(g for row in rows_of(self.tab(2)["tree"]) for g, *_ in row), [11, 12, 13, 14, 15, 16])
        self.assertEqual(st["focused"], 14)

    def test_failure_while_stashing_or_bringing_brings_panes_back(self):
        # 退避の 3 回目（stash）・持ってくる 2 回目（bring = id 指定の detach-window の 2 回目）で kitty が失敗する
        for nth in (3, 7):
            with self.subTest(nth=nth):
                self.set_state(fail_nth=["detach-window", nth])
                self.calls.unlink(missing_ok=True)
                r = self.run_view("equalize", "--balance", "--window", "14")
                self.assertEqual(r.returncode, 1, r.stderr)
                st = self.st()
                self.assertEqual([t["title"] for t in st["tabs"]], ["main", "standby"])
                self.assertEqual(self.windows_of(2), [11, 12, 13, 14, 15, 16])
                self.assertEqual((st["focused"], st["active_tab"]), (14, 2))
                self.assert_main_untouched()

    def test_pressed_in_leftover_work_tab_stops(self):
        self.add_tab({"id": 3, "title": WORK, "layout": "splits", "tree": {"one": 17, "two": 18}, "active": 17})
        r = self.run_view("equalize", "--balance", "--window", "17")
        self.assertEqual(r.returncode, 1)
        self.assertIn(WORK, r.stderr)
        self.assertIn(WORK, self.errors())
        self.assertEqual(self.changes(), [])

    def test_leftover_work_tab_is_used_and_left_as_is(self):
        # 前の並べ直しが途中で止まって残った作業用のタブ（17 がいる）: そこへ退避して全員を戻し、17 は残す
        self.add_tab({"id": 3, "title": WORK, "layout": "splits", "tree": 17, "active": 17})
        r = self.run_view("equalize", "--balance", "--window", "14")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.windows_of(2), [11, 12, 13, 14, 15, 16])
        self.assert_equal_rows(self.tab(2)["tree"], [2, 2, 1, 1])
        self.assertEqual(self.tab(3)["tree"], 17)
        self.assertEqual(len([t for t in self.st()["tabs"] if t["title"] == WORK]), 1)  # 2 つめを作らない
        self.assertEqual(self.st()["focused"], 14)

    def test_lead_joins_while_waiting_for_lock(self):
        # 1 回目の ls では統括がいないタブだったが、ロックを取ったあとの ls では統括がいる: 統括のタブとして並べる
        self.set_state(lead_joins_after_ls=True)
        st = self.st(); st["tabs"][1]["title"] = "side"; self.state.write_text(json.dumps(st))
        r = self.run_view("--dry-run", "equalize", "--balance", "--window", "14")
        self.assertEqual(r.returncode, 0, r.stderr)
        out = r.stdout.splitlines()
        self.assertFalse(any(x.startswith("stash") for x in out), out)
        self.assertIn("focus lead", out)
        self.assertEqual(out[0], "段の人数をそろえた: w-a,w-b/w-c,w-d/w-e/w-f")
        self.assertTrue(out[1].startswith("park "), out)
        self.assertEqual(out[-1], "focus-id 14")

    def test_marks_restored_after_failure(self):
        # 待受中のペイン（15）がいるタブの題の「●」は、並べ直しが途中で失敗しても付け直す
        sd = self.d / "run" / "claude-state"
        sd.mkdir(parents=True)
        (sd / "11111111-2222-3333-4444-555555555555.json").write_text(json.dumps(
            {"state": "waiting", "socket": "unix:/fake.sock", "window": 15}))
        self.set_state(fail_on="bias")
        st = self.st(); st["tabs"][1]["title"] = "● standby"; self.state.write_text(json.dumps(st))
        r = self.run_view("equalize", "--balance", "--window", "14")
        self.assertEqual(r.returncode, 1)
        calls = [json.loads(x) for x in self.calls.read_text().splitlines()]
        titles = [c[-1] for c in calls if c[0] == "set-tab-title"]
        self.assertEqual(titles, ["standby", "● standby"])  # 外してから付け直した
        self.assertEqual(self.tab(2)["title"], "● standby")

    def test_guard_in_front_exit_2(self):
        s = subprocess.Popen(["sleep", "34"])
        self.addCleanup(s.wait)
        self.addCleanup(s.kill)
        d = self.d
        tok = d / "token"
        (d / "qdbus").write_text(f"#!/bin/sh\ncase \"$3\" in *loadScript) echo \"$5\" > {tok}; echo 1;; esac\n")
        (d / "journalctl").write_text(f"#!/bin/sh\nt=$(cat {tok}); echo \"$t {s.pid}\"; echo \"$t END\"\n")
        for n in ("qdbus", "journalctl"):
            (d / n).chmod(0o755)
        self.conf.write_text(json.dumps({"view": {"guard": ["^sleep 34$"], "left": "lead", "max_rows": None}}))
        r = self.run_view("equalize", "--balance", "--window", "14",
                          PATH=f"{d}:/usr/bin:/bin", CLAUDE_KITTY_QDBUS=str(d / "qdbus"))
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("保護する窓", self.errors())
        self.assertEqual(self.changes(), [])

    def test_lead_tab_stack_or_tall_with_window(self):
        # 統括のタブが stack: 並べ替えない（今までどおり）。キーから呼んだので「省いた」を errors.log にも残す
        self.set_state(active_tab=1)
        st = self.st(); st["tabs"][0]["layout"] = "stack"; self.state.write_text(json.dumps(st))
        r = self.run_view("equalize", "--balance", "--window", "3")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("並べ替えは省いた", r.stderr)
        self.assertIn("並べ替えは省いた", self.errors())
        self.assertEqual(self.changes(), [])
        # 引数なしの呼び方は errors.log に書かない（今までどおり）
        (self.d / "run" / "claude-view" / "errors.log").unlink()
        r = self.run_view("equalize", "--balance")
        self.assertIn("並べ替えは省いた", r.stderr)
        self.assertEqual(self.errors(), "")
        # 統括のタブが tall: splits に戻してから並べ、最後に押したペインへ戻す（hot の戻しと同じ）
        st = self.st(); st["tabs"][0]["layout"] = "tall"; self.state.write_text(json.dumps(st))
        r = self.run_view("--dry-run", "equalize", "--balance", "--window", "3")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("goto-layout splits", r.stdout)

    def test_bad_window_arg(self):
        r = self.run_view("equalize", "--window", "abc")
        self.assertEqual(r.returncode, 1)
        r = self.run_view("equalize", "--window", "777")
        self.assertEqual(r.returncode, 1)
        self.assertIn("777", r.stderr)
        self.assertEqual(self.changes(), [])


# view.leads の役（タブごとの統括）がいるタブ。21 が proj-main（左の列）、右は 3/1 の 2 段で幅も高さも不ぞろい
PROJ_TREE = {"bias": 0.2, "one": 21,
             "two": {"horizontal": False, "bias": 0.7, "one": {"bias": 0.3, "one": 22, "two": {"one": 23, "two": 24}},
                     "two": 25}}
# 別の leads のタブ（dev-main = 31）
DEV_TREE = {"bias": 0.5, "one": 31, "two": 32}
LEAD_ROLES = dict(ROLES, **{"21": "proj-main", "22": "p-a", "23": "p-b", "24": "p-c", "25": "p-d",
                           "31": "dev-main", "32": "d-a"})


class EqualizeLeads(TabHarness):
    """view.leads: view.left のいないタブで、そのタブにいる leads の役を統括（左の列）にして並べる。

    利用者の要望「タブごとに統括を持てるようにしてほしい」。
    """

    def setUp(self):
        super().setUp()
        self.write_conf()
        self.set_leads_state()

    def write_conf(self, leads=("proj-main", "dev-main"), pinned=None):
        view = {"guard": [], "left": "lead", "leads": list(leads), "max_rows": None}
        if pinned is not None:
            view["pinned"] = pinned
        self.conf.write_text(json.dumps({"view": view}))

    def set_leads_state(self, proj_layout="splits", active=23, **extra):
        st = {"roles": dict(LEAD_ROLES), "overlays": {}, "active_tab": 2, "focused": active, "tabs": [
            {"id": 1, "title": "main", "layout": "splits", "tree": MAIN_TREE, "active": 1},
            {"id": 2, "title": "proj", "layout": proj_layout, "tree": PROJ_TREE, "active": active},
            {"id": 3, "title": "standby", "layout": "splits", "tree": {"one": 11, "two": 12}, "active": 11},
            {"id": 4, "title": "dev", "layout": "splits", "tree": DEV_TREE, "active": 31}]}
        st.update(extra)
        self.state.write_text(json.dumps(st))

    def assert_others_untouched(self):
        self.assertEqual(self.tab(1)["tree"], MAIN_TREE)
        self.assertEqual(self.tab(3)["tree"], {"one": 11, "two": 12})
        self.assertEqual(self.tab(4)["tree"], DEV_TREE)
        mine = (21, 22, 23, 24, 25, 99)  # 99 は proj のタブの overlay（test_overlay_in_lead_tab）
        ours = {f"id:{w}" for w in mine} | {f"window_id:{w}" for w in mine}
        for c in self.changes():
            if "--match" in c:
                self.assertIn(c[c.index("--match") + 1], ours, c)
            if "--target-tab" in c:
                self.assertIn(c[c.index("--target-tab") + 1], ("id:2", "@title"), c)
            if "--tab-title" in c:
                self.assertEqual(c[c.index("--tab-title") + 1], WORK, c)  # standby へは下げない
        self.assertEqual([t["title"] for t in self.st()["tabs"]], ["main", "proj", "standby", "dev"])

    def right_rows(self):
        tree = self.tab(2)["tree"]
        self.assertEqual(tree["one"], 21)  # 統括（proj-main）が左の列の縦 100%
        self.assertTrue(tree.get("horizontal", True))
        return tree

    # (1) leads の役のいるタブで equalize --balance --window
    def test_lead_tab_balance(self):
        r = self.run_view("equalize", "--balance", "--window", "23")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("段の人数をそろえた: p-a,p-b/p-c,p-d", r.stdout)
        tree = self.right_rows()
        self.assertAlmostEqual(tree["bias"], 0.33, delta=0.011)  # 統括の列も 1 列分（右は 2 列）
        self.assertEqual([[g for g, *_ in row] for row in rows_of(tree["two"])], [[22, 23], [24, 25]])
        self.assert_equal_rows(tree["two"], [2, 2])
        self.assert_others_untouched()
        st = self.st()
        self.assertEqual((st["focused"], st["active_tab"]), (23, 2))  # 入力先は押したペインへ戻る
        self.assertEqual(self.changes()[-1], ["focus-window", "--match", "id:23"])
        self.assertEqual(set(st["fronts"]), {2})  # ほかのタブを前に出したままにしない

    def test_lead_tab_max_rows(self):
        # view.max_rows は leads の役のタブでも効く（3/1 の 2 段を、上限 1 で 1 段に）
        view = {"guard": [], "left": "lead", "leads": ["proj-main", "dev-main"], "max_rows": 1}
        self.conf.write_text(json.dumps({"view": view}))
        r = self.run_view("--dry-run", "equalize", "--balance", "--window", "23")
        self.assertEqual(r.returncode, 0, r.stderr)
        want = [" ".join(map(str, ("stash", op[1]) if op[0] == "park" else op))
                for op in plan("proj-main", [["p-a", "p-b", "p-c", "p-d"]], ["proj-main", "p-a", "p-b", "p-c", "p-d"])]
        self.assertEqual(r.stdout.splitlines(), ["段の人数をそろえた: p-a,p-b,p-c,p-d"] + want + ["focus-id 23"])
        self.assertEqual(self.changes(), [])

    def test_lead_tab_plain_keeps_rows(self):
        self.set_leads_state(active=25)
        r = self.run_view("equalize", "--window", "25")
        self.assertEqual(r.returncode, 0, r.stderr)
        tree = self.right_rows()
        self.assertAlmostEqual(tree["bias"], 0.25, delta=0.011)
        self.assertEqual([[g for g, *_ in row] for row in rows_of(tree["two"])], [[22, 23, 24], [25]])
        self.assert_equal_rows(tree["two"], [3, 1])
        self.assert_others_untouched()
        self.assertEqual(self.st()["focused"], 25)

    def test_lead_tab_dry_run_is_plan_with_stash(self):
        r = self.run_view("--dry-run", "equalize", "--balance", "--window", "23")
        self.assertEqual(r.returncode, 0, r.stderr)
        want = [" ".join(map(str, ("stash", op[1]) if op[0] == "park" else op))
                for op in plan("proj-main", [["p-a", "p-b"], ["p-c", "p-d"]],
                               ["proj-main", "p-a", "p-b", "p-c", "p-d"])]
        self.assertEqual(r.stdout.splitlines(), ["段の人数をそろえた: p-a,p-b/p-c,p-d"] + want + ["focus-id 23"])
        self.assertEqual(self.changes(), [])
        # 押したのが統括（proj-main）なら plan の最後（統括へ戻す）のまま
        r = self.run_view("--dry-run", "equalize", "--balance", "--window", "21")
        self.assertEqual(r.stdout.splitlines()[1:], want)

    def test_second_lead_tab(self):
        st = self.st(); st["active_tab"] = 4; self.state.write_text(json.dumps(st))
        r = self.run_view("equalize", "--balance", "--window", "32")
        self.assertEqual(r.returncode, 0, r.stderr)
        tree = self.tab(4)["tree"]
        self.assertEqual((tree["one"], tree["two"]), (31, 32))
        self.assertAlmostEqual(tree["bias"], 0.5, delta=0.011)
        self.assertEqual(self.tab(2)["tree"], PROJ_TREE)
        self.assertEqual(self.tab(1)["tree"], MAIN_TREE)
        self.assertEqual(self.st()["focused"], 32)

    def test_failure_brings_panes_back(self):
        self.set_leads_state(fail_on="bias")
        r = self.run_view("equalize", "--balance", "--window", "23")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.windows_of(2), [21, 22, 23, 24, 25])
        self.assertEqual([t["title"] for t in self.st()["tabs"]], ["main", "proj", "standby", "dev"])

    # (2) leads のタブでは pinned を使わない
    def test_pinned_not_used_in_lead_tab(self):
        for pinned in (["w-a"], ["dev-a"], ["p-c"], ["d-a"]):
            with self.subTest(pinned=pinned):
                self.set_leads_state()
                self.calls.unlink(missing_ok=True)
                self.write_conf(pinned=pinned)
                r = self.run_view("equalize", "--balance", "--window", "23")
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertNotIn("常時表示", r.stdout + r.stderr)
                tree = self.right_rows()
                self.assertEqual([[g for g, *_ in row] for row in rows_of(tree["two"])], [[22, 23], [24, 25]])
                self.assert_others_untouched()

    # (3) view.left と leads の両方がいるタブでは view.left が統括
    def test_left_beats_leads_in_same_tab(self):
        self.write_conf(leads=("dev-b", "proj-main"))
        st = self.st(); st["active_tab"] = 1; self.state.write_text(json.dumps(st))
        want = [" ".join(map(str, op)) for op in plan("lead", [["dev-a", "dev-b"], ["dev-c"]],
                                                        ["lead", "dev-a", "dev-b", "dev-c"])]
        r = self.run_view("--dry-run", "equalize", "--balance", "--window", "3")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.splitlines(), want + ["focus-id 3"])

    def test_first_lead_wins_when_two_in_tab(self):
        # proj-main と dev-main が同じタブにいる: 並びの先（ここでは dev-main）を統括にし、proj-main は段に並べる
        self.write_conf(leads=("dev-main", "proj-main"))
        st = self.st()
        st["tabs"][1]["tree"] = {"bias": 0.2, "one": 31, "two": {"horizontal": False, "one": 21, "two": 22}}
        st["tabs"][1]["active"] = 22
        st["tabs"][3]["tree"] = 32
        st["tabs"][3]["active"] = 32
        self.state.write_text(json.dumps(st))
        r = self.run_view("--dry-run", "equalize", "--balance", "--window", "22")
        self.assertEqual(r.returncode, 0, r.stderr)
        out = r.stdout.splitlines()
        self.assertEqual(out[:2], ["stash proj-main", "stash p-a"])
        self.assertIn("focus dev-main", out)

    # (4) leads が空・--window なしは今までと同じ
    def test_no_window_unchanged_with_leads(self):
        want = [" ".join(map(str, op)) for op in plan("lead", [["dev-a", "dev-b"], ["dev-c"]],
                                                        ["lead", "dev-a", "dev-b", "dev-c"])]
        r = self.run_view("--dry-run", "equalize", "--balance")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.splitlines(), want)

    def test_empty_leads_same_as_before(self):
        outs = []
        for view in ({"guard": [], "left": "lead"}, {"guard": [], "left": "lead", "leads": []}):
            self.conf.write_text(json.dumps({"view": view}))
            r = self.run_view("--dry-run", "equalize", "--balance", "--window", "23")
            self.assertEqual(r.returncode, 0, r.stderr)
            outs.append(r.stdout.splitlines())
        self.assertEqual(outs[0], outs[1])
        # 統括の列なしで、左上のペイン（proj-main）を残してほかを作業用のタブへ移す（今までの run_tab）
        self.assertFalse(any(x.startswith("park") for x in outs[0]), outs[0])
        self.assertIn("stash p-a", outs[0])
        self.assertNotIn("stash proj-main", outs[0])
        self.assertEqual(outs[0][-1], "focus-id p-b")

    def test_explicit_left_unchanged(self):
        # --left で明示すれば、その役を view.left として扱う（今までの呼び方。standby へ下げる）
        r = self.run_view("--left", "proj-main", "--dry-run", "equalize", "--balance", "--window", "23")
        self.assertEqual(r.returncode, 0, r.stderr)
        out = r.stdout.splitlines()
        self.assertTrue(any(x.startswith("park ") for x in out), out)
        self.assertFalse(any(x.startswith("stash ") for x in out), out)
        self.assertIn("focus proj-main", out)

    def test_lead_same_as_left_noted(self):
        self.write_conf(leads=("lead", "proj-main"))
        r = self.run_view("--dry-run", "equalize", "--balance", "--window", "23")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("view.leads の lead", r.stderr)
        self.assertIn("focus proj-main", r.stdout.splitlines())

    # (7) leads のタブが stack・tall
    def test_lead_tab_stack(self):
        self.set_leads_state(proj_layout="stack")
        r = self.run_view("equalize", "--balance", "--window", "23")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("並べ替えは省いた", r.stderr)
        self.assertIn("並べ替えは省いた", self.errors())
        self.assertEqual(self.changes(), [])

    def test_lead_tab_tall(self):
        self.set_leads_state(proj_layout="tall")
        r = self.run_view("--dry-run", "equalize", "--balance", "--window", "23")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("goto-layout splits", r.stdout)
        self.assertEqual(self.changes(), [])
        r = self.run_view("equalize", "--balance", "--window", "23")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.changes()[0], ["goto-layout", "--match", "window_id:21", "splits"])
        self.assertEqual(self.tab(2)["layout"], "splits")
        tree = self.right_rows()
        self.assert_equal_rows(tree["two"], [2, 2])
        self.assert_others_untouched()
        self.assertEqual(self.st()["focused"], 23)


    # role の無いペインがあれば、何も送る前に止める（tall でも splits に戻さない）
    def test_roleless_pane_in_lead_tab_stops_before_any_op(self):
        for layout in ("splits", "tall"):
            with self.subTest(layout=layout):
                self.set_leads_state(proj_layout=layout)
                st = self.st(); del st["roles"]["24"]; self.state.write_text(json.dumps(st))
                self.calls.unlink(missing_ok=True)
                (self.d / "run" / "claude-view" / "errors.log").unlink(missing_ok=True)
                r = self.run_view("equalize", "--balance", "--window", "23")
                self.assertEqual(r.returncode, 1, r.stderr)
                self.assertIn("このタブ（proj）に role の無いペインがある", r.stderr)
                self.assertIn("統括 proj-main", r.stderr)
                self.assertIn("role の無いペイン", self.errors())
                self.assertEqual(self.changes(), [])
                self.assertEqual(self.tab(2)["layout"], layout)
                self.assertEqual(self.tab(2)["tree"], PROJ_TREE)

    # 途中で失敗しても、ペインを戻し、入力先を押したペインへ戻し、「●」を付け直す
    def test_failure_restores_focus_and_marks(self):
        sd = self.d / "run" / "claude-state"
        sd.mkdir(parents=True)
        (sd / "11111111-2222-3333-4444-555555555555.json").write_text(json.dumps(
            {"state": "waiting", "socket": "unix:/fake.sock", "window": 12}))
        self.set_leads_state(fail_on="bias")
        st = self.st(); st["tabs"][2]["title"] = "● standby"; self.state.write_text(json.dumps(st))
        r = self.run_view("equalize", "--balance", "--window", "23")
        self.assertEqual(r.returncode, 1)
        st = self.st()
        self.assertEqual((st["focused"], st["active_tab"]), (23, 2))
        self.assertEqual(self.windows_of(2), [21, 22, 23, 24, 25])
        calls = [json.loads(x) for x in self.calls.read_text().splitlines()]
        titles = [c[-1] for c in calls if c[0] == "set-tab-title"]
        self.assertEqual(titles, ["standby", "● standby"])  # 外してから付け直した
        self.assertEqual(self.tab(3)["title"], "● standby")

    # ロックを待つ間の取り違え
    def test_view_left_joins_while_waiting_stops(self):
        self.set_leads_state(lead_joins_after_ls=True)  # 1 回目の ls のあと、view.left（1）が proj のタブへ来る
        r = self.run_view("equalize", "--balance", "--window", "23")
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn("lead（view.left）がこのタブへ来た", r.stderr)
        self.assertIn("view.left", self.errors())
        self.assertEqual(self.changes(), [])

    def test_run_tab_recheck_switches_to_lead(self):
        # 1 回目の ls では proj-main が standby にいて統括のいないタブ。ロックのあとの ls では proj のタブの左の列にいる
        self.set_leads_state(move_after_ls={"n": 1, "wid": 21, "to": 2})
        st = self.st()
        st["tabs"][1]["tree"] = PROJ_TREE["two"]
        st["tabs"][2]["tree"] = {"one": {"one": 11, "two": 12}, "two": 21}
        self.state.write_text(json.dumps(st))
        r = self.run_view("--dry-run", "equalize", "--balance", "--window", "23")
        self.assertEqual(r.returncode, 0, r.stderr)
        out = r.stdout.splitlines()
        self.assertIn("stash p-a", out)
        self.assertIn("focus proj-main", out)
        self.assertEqual(out[-1], "focus-id 23")

    def test_lead_moved_away_while_waiting_stops(self):
        # 2 回目の ls（run_main の読み取り）のあと、proj-main が standby へ移った: どのタブにも並べ替えを送らない
        self.set_leads_state(move_after_ls={"n": 2, "wid": 21, "to": 3})
        r = self.run_view("equalize", "--balance", "--window", "23")
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn("別のタブへ移った", r.stderr)
        self.assertIn("別のタブへ移った", self.errors())
        self.assertEqual(self.changes(), [])
        self.assertEqual(self.tab(1)["tree"], MAIN_TREE)
        self.assertEqual(self.tab(4)["tree"], DEV_TREE)

    # --left の明示は view.leads を見ない
    def test_explicit_left_ignores_leads(self):
        outs = []
        for leads in (("proj-main", "dev-main"), ()):
            self.write_conf(leads=leads)
            r = self.run_view("--left", "nobody", "--dry-run", "equalize", "--balance", "--window", "23")
            self.assertEqual(r.returncode, 0, r.stderr)
            outs.append(r.stdout.splitlines())
        self.assertEqual(outs[0], outs[1])  # 統括なし（run_tab）のまま
        self.assertNotIn("stash proj-main", outs[0])
        self.assertIn("stash p-a", outs[0])

    def test_explicit_left_same_as_lead_no_note(self):
        self.write_conf(leads=("proj-main",))
        r = self.run_view("--left", "proj-main", "--dry-run", "equalize", "--balance", "--window", "23")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("view.leads", r.stderr)
        # 設定・環境変数の left は明示ではない: CLAUDE_VIEW_LEFT=proj-main なら leads の proj-main に注意が出る
        r = self.run_view("--dry-run", "equalize", "--balance", "--window", "23", CLAUDE_VIEW_LEFT="proj-main")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("view.leads の proj-main", r.stderr)

    # overlay のあるタブ
    def test_overlay_in_lead_tab(self):
        self.set_leads_state(active=23, overlays={"23": [99]})
        st = self.st(); st["focused"] = 99; self.state.write_text(json.dumps(st))
        r = self.run_view("--dry-run", "equalize", "--balance", "--window", "99")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.splitlines()[-1], "focus-id 99")
        r = self.run_view("equalize", "--balance", "--window", "99")
        self.assertEqual(r.returncode, 0, r.stderr)
        tree = self.right_rows()
        self.assertEqual([[g for g, *_ in row] for row in rows_of(tree["two"])], [[22, 23], [24, 25]])
        self.assertEqual(self.st()["focused"], 99)
        self.assertEqual(self.st()["overlays"], {"23": [99]})
        self.assert_others_untouched()


    def test_lead_moved_while_waiting_stack_or_tall_sends_nothing(self):
        # stack・tall の道でも、待つ間に統括（proj-main）が別のタブへ移ったら、何も送らない（layout も変えない）
        for layout, to in (("stack", 4), ("stack", 3), ("tall", 3), ("tall", 4)):
            with self.subTest(layout=layout, to=to):
                self.set_leads_state(proj_layout=layout, move_after_ls={"n": 2, "wid": 21, "to": to})
                self.calls.unlink(missing_ok=True)
                r = self.run_view("equalize", "--balance", "--window", "23")
                self.assertEqual(r.returncode, 1, r.stderr)
                self.assertIn("別のタブへ移った", r.stderr)
                self.assertEqual(self.changes(), [])
                self.assertEqual([t["layout"] for t in self.st()["tabs"]], ["splits", layout, "splits", "splits"])
                self.assertEqual(self.windows_of(2), [22, 23, 24, 25])
                self.assertEqual(self.tab(1)["tree"], MAIN_TREE)

    def test_leftover_work_tab_with_lead_stops(self):
        st = self.st(); st["tabs"][1]["title"] = WORK; self.state.write_text(json.dumps(st))
        r = self.run_view("equalize", "--balance", "--window", "23")
        self.assertEqual(r.returncode, 1)
        self.assertIn(f"作業用のタブ（{WORK}）は並べ直さない", r.stderr)
        self.assertIn(WORK, self.errors())
        self.assertEqual(self.changes(), [])
        self.assertEqual(self.tab(2)["tree"], PROJ_TREE)


class EqualizeTabPure(unittest.TestCase):
    def test_tab_plan(self):
        self.assertEqual(tab_plan([]), [])
        self.assertEqual(tab_plan([[5]], back=5), [])
        self.assertEqual(tab_plan([[1, 2]], back=2), [
            ("stash", 2), ("focus", 1), ("bring", 2), ("focus", 1), ("bias", 50), ("focus-id", 2)])
        self.assertEqual(tab_plan([[1], [2]]), [
            ("stash", 2), ("focus", 1), ("bring", 2), ("focus", 2), ("rotate",), ("focus", 1), ("bias", 50)])
        for op in tab_plan([[1, 2, 3], [4, 5]], back=9):
            self.assertIn(op[0], ("stash", "focus", "bring", "rotate", "bias", "focus-id"))

    def test_tab_lead(self):
        tab = {"windows": [{"id": 1, "user_vars": {"role": "a"}}, {"id": 2, "user_vars": {"role": "b"}},
                           {"id": 3, "user_vars": {"role": "c"}}]}
        self.assertEqual(tab_lead(tab, "a", ["b"]), "a")
        self.assertEqual(tab_lead(tab, "x", ["c", "b"]), "c")
        self.assertEqual(tab_lead(tab, "x", ["y", "b"]), "b")
        self.assertIsNone(tab_lead(tab, "x", []))
        self.assertIsNone(tab_lead(tab, "x", None))
        self.assertIsNone(tab_lead({}, "x", ["b"]))
        self.assertEqual(len(lead_notes(["x", "b", "x"], "x")), 1)
        self.assertEqual(lead_notes([], "x"), [])

    def test_tab_lead_skips_overlay(self):
        # overlay（group の 2 つめ）の役割は統括に数えない（role_window と同じ）
        tab = {"windows": [{"id": 1, "user_vars": {"role": "a"}}, {"id": 9, "user_vars": {"role": "b"}}],
               "layout_state": {"all_windows": {"window_groups": [{"id": 1, "window_ids": [1, 9]}]}}}
        self.assertIsNone(tab_lead(tab, "x", ["b"]))
        self.assertEqual(tab_lead(tab, "x", ["a"]), "a")

    def test_lead_of_roles_left_then_leads(self):
        self.assertEqual(lead_of_roles({"a", "b"}, "a", ["b"]), "a")            # left が先
        self.assertEqual(lead_of_roles(["c", "b"], "x", ["b", "c"]), "b")        # leads の並びの順
        self.assertEqual(lead_of_roles({"x2", "b"}, "x", ["x", "b"]), "b")       # left と同じ leads は外す
        self.assertIsNone(lead_of_roles({"c"}, "x", ["b"]))
        self.assertIsNone(lead_of_roles((), "x", ["b"]))
        self.assertIsNone(lead_of_roles(None, "x", None))

    def test_tab_rows(self):
        tab = {"layout": "splits", "layout_state": {"class": "Splits", "pairs": UNEVEN},
               "groups": [{"id": i, "windows": [i]} for i in (11, 12, 13, 14, 15, 16)],
               "windows": [{"id": i} for i in (11, 12, 13, 14, 15, 16)]}
        self.assertEqual(tab_rows(tab, tab_pane_fraction), [[11, 12], [13], [14], [15, 16]])


if __name__ == "__main__":
    unittest.main()
