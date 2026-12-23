#!/usr/bin/env python3
"""統括のタブが最大化中（kitty の stack。super+shift+enter = toggle_layout stack）の claude-view のテスト。

利用者の決定「最大化しているときはpaneの追加だけしてもらって、再レイアウトは自分でキーで打つ、でいいんですが」。
kitty は偽物（tests/run.py の決まり）。偽の kitten はタブごとのペインの並び・入力先・入力先の履歴・splits の木を持ち、
kitty 0.51 のソースの動きをまねる:
- detach-window: 移したペインは移した先のタブの入力先になり（WindowList.add_window の make_active）、前の入力先は
  履歴に積まれる。移した先のタブが前に出て、--stay-in-tab なら呼ぶ前に前にあったタブへ戻る（rc/detach_window.py、
  Boss._move_window_to）。
- action --match id:N nth_window -1: N のいるタブで、履歴の最後の入力先へ戻す（Tab.nth_window。タブは切り替えない）。
- goto-layout splits: 木に無いペインを Pair.balanced_add で足し、いないペインを木から外す（layout/splits.py の do_layout）。
"""
import isolate  # noqa: F401  本物の KWin・kitty に届かないように、ほかより先に
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
from geometry import left_column_edge, tab_pane_fraction  # noqa: E402
from view import is_stack, place_strays, plan, read_rows, stack_plan  # noqa: E402

VIEW = ROOT / "bin" / "claude-view"

# kitty 0.51 の layout/splits.py の Pair.balanced_add を、ls の pairs（dict）の上で写したもの
BALANCED_ADD = r'''
def count(x):
    return 1 if isinstance(x, int) else count(x.get("one")) + count(x.get("two")) if x else 0

def balanced_add(p, wid):
    one, two = p.get("one"), p.get("two")
    if one is None or two is None:
        if one is None:
            if two is None:
                p["one"] = wid
                return
            p["one"], p["two"] = two, None
        p["two"] = wid
        return
    if isinstance(one, dict) and isinstance(two, dict):
        balanced_add(one if count(one) < count(two) else two, wid)
        return
    if not isinstance(one, dict) and not isinstance(two, dict):
        pair = {}
        if not p.get("horizontal", True):
            pair["horizontal"] = False
        balanced_add(pair, one)
        balanced_add(pair, two)
        p["one"], p["two"] = pair, wid
        return
    key = "two" if isinstance(one, dict) else "one"
    pair = {} if p.get("horizontal", True) else {"horizontal": False}
    split = p[key]
    p[key] = pair
    balanced_add(pair, split)
    balanced_add(pair, wid)

def leaves(x):
    if isinstance(x, int):
        return [x]
    return (leaves(x["one"]) if x.get("one") is not None else []) + (leaves(x["two"]) if x.get("two") is not None else [])

def prune(x, keep):
    if isinstance(x, int):
        return x if x in keep else None
    if not x:
        return None
    one, two = prune(x.get("one"), keep), prune(x.get("two"), keep)
    if one is None or two is None:
        return one if two is None else two
    return dict(x, one=one, two=two)
'''

FAKE = r'''#!PYTHON
import json, sys
state_path, calls_path = STATE, CALLS
BALANCED
a = sys.argv[1:]
st = json.load(open(state_path))
to = a[a.index("--to") + 1] if "--to" in a else None
cmd = [x for i, x in enumerate(a) if x != "@" and x != "--to" and (i == 0 or a[i - 1] != "--to")]
open(calls_path, "a").write(json.dumps(cmd) + "\n")

def arg(name):
    return cmd[cmd.index(name) + 1] if name in cmd else None

def tab_of(wid):
    return next(t for t in st["tabs"] if wid in t["windows"])

def set_active(t, wid):
    if t.get("active") is not None and t["active"] != wid:
        t["history"] = [h for h in t.get("history", []) if h != t["active"]] + [t["active"]]
    t["active"] = wid

def remove(t, wid):
    t["windows"].remove(wid)
    t["history"] = [h for h in t.get("history", []) if h != wid]
    if t.get("active") == wid:
        t["active"] = t["history"].pop() if t["history"] else (t["windows"][-1] if t["windows"] else None)

if cmd[:1] == ["ls"]:
    tabs = []
    for t in st["tabs"]:
        if t["layout"] == "splits" and t.get("pairs") is not None:
            ls_state = {"class": "Splits", "pairs": t["pairs"]}
        else:
            ls_state = {"class": t["layout"].capitalize()}
        wins = [{"id": w, "is_active": w == t.get("active"), "columns": 50, "lines": 40, "neighbors": {},
                 "user_vars": {"role": st["roles"][str(w)]} if str(w) in st["roles"] else {}} for w in t["windows"]]
        tabs.append({"id": t["id"], "title": t["title"], "is_active": t["id"] == st["active_tab"], "layout": t["layout"],
                     "layout_state": ls_state, "groups": [{"id": w, "windows": [w]} for w in t["windows"]], "windows": wins})
    sys.stdout.write(json.dumps([{"id": 1, "is_active": True, "is_focused": st.get("focused", True), "tabs": tabs}]))
    if st.pop("maximize_after_ls", False):
        st["tabs"][0]["layout"] = "stack"  # 1 回目の ls のあとで利用者が最大化した
elif cmd[:1] == ["detach-window"]:
    wid = int(arg("--match").split(":")[1])
    target = arg("--target-tab")
    if target == "@title":
        dest = next((t for t in st["tabs"] if t["title"] == arg("--tab-title")), None)
        if dest is None:
            dest = {"id": max(t["id"] for t in st["tabs"]) + 1, "title": arg("--tab-title"), "layout": "splits",
                    "windows": [], "active": None, "history": []}
            st["tabs"].append(dest)
    else:
        dest = next(t for t in st["tabs"] if t["id"] == int(target.split(":")[1]))
    before = st["active_tab"]
    src = tab_of(wid)
    if src is not dest:
        remove(src, wid)
        i = dest["windows"].index(dest["active"]) + 1 if dest.get("active") in dest["windows"] else len(dest["windows"])
        dest["windows"].insert(i, wid)
        set_active(dest, wid)
        st["active_tab"] = dest["id"]
        if "--stay-in-tab" in cmd:
            st["active_tab"] = before
elif cmd[:2] == ["action", "--match"] and cmd[3:] == ["nth_window", "-1"]:
    t = tab_of(int(cmd[2].split(":")[1]))
    if t.get("history"):
        set_active(t, t["history"][-1])
elif cmd[:1] == ["focus-window"]:
    wid = int(arg("--match").split(":")[1])
    t = tab_of(wid)
    st["active_tab"] = t["id"]
    set_active(t, wid)
elif cmd[:1] == ["goto-layout"]:
    t = tab_of(int(arg("--match").split(":")[1]))
    t["layout"] = cmd[-1]
    if cmd[-1] == "splits":
        tree = prune(t.get("pairs") or {}, set(t["windows"])) or {}
        if isinstance(tree, int):
            tree = {"one": tree}
        for w in t["windows"]:
            if w not in leaves(tree):
                balanced_add(tree, w)
        t["pairs"] = tree
json.dump(st, open(state_path, "w"))
'''

exec(BALANCED_ADD)  # テストの中でも同じ写しを使う

ROLES = {"1": "main", "2": "dev-a", "3": "dev-b", "4": "dev-c", "5": "dev-d", "6": "dev-e", "7": "dev-f"}
# 並べ替えのあとの splits の木（plan の形）: 左 main（25%）、右は上段 dev-a,dev-b、下段 dev-c,dev-d
TREE_2X2 = {"bias": 0.33, "one": 1, "two": {"horizontal": False, "one": {"one": 2, "two": 3}, "two": {"one": 4, "two": 5}}}
LAYOUT_OPS = ("layout_action", "goto-layout", "goto_layout", "toggle_layout", "focus-window", "resize-window")
FORBIDDEN = ("close-window", "close-tab", "close-os-window", "send-text", "send-key")


class StackCli(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.state = self.d / "state.json"
        self.calls = self.d / "calls"
        k = self.d / "kitten"
        k.write_text(FAKE.replace("PYTHON", sys.executable).replace("STATE", repr(str(self.state)))
                     .replace("CALLS", repr(str(self.calls))).replace("BALANCED", BALANCED_ADD))
        k.chmod(0o755)
        self.conf = self.d / "config.json"
        self.conf.write_text(json.dumps({"view": {"guard": []}}))
        (self.d / "run").mkdir()
        self.env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(self.d), "LANG": "C.UTF-8",
                    "CLAUDE_KITTY_KITTEN": str(k), "CLAUDE_KITTY_CONFIG": str(self.conf),
                    "XDG_RUNTIME_DIR": str(self.d / "run")}
        self.set_state()

    def tearDown(self):
        self.tmp.cleanup()

    def set_state(self, main=(1, 2, 3, 4, 5), standby=(6, 7), layout="stack", active=3, active_tab=1, pairs=None):
        """main タブ（統括 1 と右側）を stack で、入力先 active（最大化して見えているペイン）。standby に残り。"""
        st = {"roles": dict(ROLES), "active_tab": active_tab, "tabs": [
            {"id": 1, "title": "main", "layout": layout, "windows": list(main), "active": active, "history": [1],
             "pairs": pairs if pairs is not None else TREE_2X2},
            {"id": 2, "title": "standby", "layout": "splits", "windows": list(standby),
             "active": standby[0] if standby else None, "history": [], "pairs": None}]}
        self.state.write_text(json.dumps(st))

    def st(self):
        return json.loads(self.state.read_text())

    def tab(self, title):
        return next(t for t in self.st()["tabs"] if t["title"] == title)

    def run_view(self, *args, pinned=None):
        if pinned is not None:
            self.conf.write_text(json.dumps({"view": {"guard": [], "pinned": pinned}}))
        return subprocess.run([sys.executable, str(VIEW), "--to", "unix:/fake.sock", *args], env=self.env,
                              capture_output=True, text=True, timeout=30)

    def changes(self):
        if not self.calls.exists():
            return []
        return [c for c in (json.loads(x) for x in self.calls.read_text().splitlines())
                if c[0] not in ("ls", "set-tab-title")]

    def assert_no_layout_ops(self):
        flat = json.dumps(self.changes())
        for bad in LAYOUT_OPS + FORBIDDEN:
            self.assertNotIn(bad, flat)

    def assert_note_only(self, r):
        self.assertEqual(r.returncode, 0, r.stderr)
        lines = r.stderr.splitlines()
        self.assertEqual(len(lines), 1, r.stderr)
        self.assertIn("最大化中（stack）なので並べ替えは省いた", lines[0])
        self.assertIn("ctrl+shift+l（equalize --balance）", lines[0])

    # --- 1・2・4・5: 足すだけ、並べ替えない、前のペインと入力先は変えない ---

    def test_add_moves_pane_only_and_keeps_front(self):
        r = self.run_view("add", "dev-e")
        self.assert_note_only(r)
        self.assert_no_layout_ops()
        self.assertEqual(self.changes(), [
            ["detach-window", "--match", "id:6", "--target-tab", "id:1", "--stay-in-tab"],
            ["action", "--match", "id:3", "nth_window", "-1"]])
        main = self.tab("main")
        self.assertIn(6, main["windows"])
        self.assertEqual(main["layout"], "stack")      # 最大化は解かない
        self.assertEqual(main["active"], 3)            # 最大化して見えていたペインのまま
        self.assertEqual(self.st()["active_tab"], 1)
        self.assertNotIn(6, self.tab("standby")["windows"])

    def test_rows_from_roster_adds_every_missing_role(self):
        # claude-roster restore が呼ぶ形（rows）。並べ替えず、段の指定にいて統括のタブにいない役を全部移す
        r = self.run_view("rows", "dev-a,dev-b/dev-c,dev-d/dev-e,dev-f")
        self.assert_note_only(r)
        self.assert_no_layout_ops()
        main = self.tab("main")
        self.assertEqual(sorted(main["windows"]), [1, 2, 3, 4, 5, 6, 7])
        self.assertEqual((main["active"], self.st()["active_tab"]), (3, 1))
        adds = [c for c in self.changes() if c[0] == "detach-window"]
        self.assertEqual([c[2] for c in adds], ["id:6", "id:7"])
        self.assertTrue(all("--stay-in-tab" in c for c in adds))
        # 名前の挙がらなかった役（ここでは無し）を下げない・統括のタブの役を下げない
        self.assertFalse(any("standby" in c for c in adds))

    def test_rows_does_not_park_unnamed_roles(self):
        r = self.run_view("rows", "dev-e")
        self.assert_note_only(r)
        self.assertEqual(sorted(self.tab("main")["windows"]), [1, 2, 3, 4, 5, 6])  # dev-a〜dev-d は残る

    def test_equalize_adds_pinned_only(self):
        # roster が常時表示だけを足したあとに呼ぶ形（equalize）。pinned が standby にいれば移す
        r = self.run_view("equalize", pinned=["dev-f"])
        self.assert_note_only(r)
        self.assertEqual(self.changes(), [
            ["detach-window", "--match", "id:7", "--target-tab", "id:1", "--stay-in-tab"],
            ["action", "--match", "id:3", "nth_window", "-1"]])
        self.assertEqual(self.tab("main")["active"], 3)

    def test_nothing_to_move_prints_one_line(self):
        for args in (["equalize"], ["equalize", "--balance"], ["add", "dev-a"], ["focus", "dev-b"],
                     ["swap", "dev-a", "dev-b"], ["remove", "dev-e"]):
            with self.subTest(args=args):
                self.calls.unlink(missing_ok=True)
                r = self.run_view(*args)
                self.assert_note_only(r)
                self.assertEqual(r.stdout, "")
                self.assertEqual(self.changes(), [])
        self.assertEqual(self.tab("main")["layout"], "stack")

    def test_focus_and_swap_only_add(self):
        r = self.run_view("focus", "dev-e")
        self.assert_note_only(r)
        self.assertEqual(sorted(self.tab("main")["windows"]), [1, 2, 3, 4, 5, 6])  # ほかを standby に下げない
        self.set_state()
        self.calls.unlink()
        r = self.run_view("swap", "dev-a", "dev-f")
        self.assert_note_only(r)
        self.assertEqual(sorted(self.tab("main")["windows"]), [1, 2, 3, 4, 5, 7])  # dev-a は下げない
        self.assert_no_layout_ops()

    def test_all_adds_everyone(self):
        r = self.run_view("all")
        self.assert_note_only(r)
        self.assertEqual(sorted(self.tab("main")["windows"]), [1, 2, 3, 4, 5, 6, 7])
        self.assertEqual(self.tab("main")["active"], 3)
        self.assert_no_layout_ops()

    def test_user_on_other_tab_stays_there(self):
        # 利用者が standby タブを見ている: タブを切り替えず、統括のタブの前のペインも変えない
        self.set_state(active_tab=2)
        r = self.run_view("add", "dev-f")
        self.assert_note_only(r)
        self.assertEqual(self.st()["active_tab"], 2)
        self.assertEqual(self.tab("main")["active"], 3)
        self.assertIn(7, self.tab("main")["windows"])

    def test_maximized_left_stays_in_front(self):
        # 統括そのものを最大化しているときも、前は統括のまま
        self.set_state(active=1)
        r = self.run_view("add", "dev-e")
        self.assert_note_only(r)
        self.assertEqual(self.tab("main")["active"], 1)

    def test_two_adds_each_return_front(self):
        r = self.run_view("rows", "dev-e/dev-f")
        self.assert_note_only(r)
        ch = self.changes()
        self.assertEqual([c[0] for c in ch], ["detach-window", "action", "detach-window", "action"])
        self.assertEqual(self.tab("main")["active"], 3)

    # --- 3: remove は standby へ移すだけ ---

    def test_remove_parks_only(self):
        r = self.run_view("remove", "dev-b")
        self.assert_note_only(r)
        self.assert_no_layout_ops()
        self.assertEqual(self.changes(), [["detach-window", "--match", "id:3", "--target-tab", "@title", "--tab-title",
                                           "standby", "--create-if-missing", "--stay-in-tab"]])
        self.assertIn(3, self.tab("standby")["windows"])
        self.assertEqual(self.tab("main")["layout"], "stack")

    def test_remove_other_keeps_front(self):
        r = self.run_view("remove", "dev-d")
        self.assert_note_only(r)
        self.assertEqual((self.tab("main")["active"], self.st()["active_tab"]), (3, 1))
        self.assertNotIn(5, self.tab("main")["windows"])

    def test_remove_pinned_is_kept(self):
        r = self.run_view("remove", "dev-b", pinned=["dev-b"])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("下げない", r.stderr)
        self.assertIn("最大化中（stack）", r.stderr)
        self.assertEqual(self.changes(), [])
        self.assertIn(3, self.tab("main")["windows"])

    # --- 5: --dry-run ---

    def test_dry_run_shows_ops_only(self):
        r = self.run_view("--dry-run", "rows", "dev-a/dev-e")
        self.assert_note_only(r)
        self.assertEqual(r.stdout.splitlines(), ["add dev-e", "front 3"])
        self.assertEqual(self.changes(), [])
        r = self.run_view("--dry-run", "remove", "dev-a")
        self.assertEqual(r.stdout.splitlines(), ["park dev-a"])
        self.assertEqual(self.changes(), [])

    def test_spec_errors_still_refused(self):
        r = self.run_view("rows", "dev-a/dev-a")
        self.assertEqual(r.returncode, 1)
        self.assertIn("2 回", r.stderr)
        r = self.run_view("add", "ghost")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.changes(), [])

    def test_splits_unchanged(self):
        # stack でなければ今までどおり並べ替える
        self.set_state(layout="splits", active=1)
        r = self.run_view("add", "dev-e")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("最大化中", r.stderr)
        self.assertTrue(any(c[:2] == ["action", "layout_action"] for c in self.changes()))

    def test_maximized_while_waiting_for_lock(self):
        # 1 回目の ls では splits、ロックを取ったあとの ls では stack: 木から読んだ並べ替えを送らず、足すだけ
        self.set_state(layout="splits", active=3)
        st = self.st(); st["maximize_after_ls"] = True; self.state.write_text(json.dumps(st))
        r = self.run_view("add", "dev-e")
        self.assert_note_only(r)
        self.assert_no_layout_ops()
        self.assertEqual(self.tab("main")["active"], 3)
        self.assertIn(6, self.tab("main")["windows"])

    # --- 作業用のターミナル（role の無いペイン 8）: 最大化中は移さない・並べ替えない ---

    def test_terminal_not_touched_while_maximized(self):
        for args in (["equalize"], ["equalize", "--balance"], ["focus", "dev-b"], ["pair", "dev-a", "dev-b"],
                     ["rows", "dev-a/dev-b"], ["add", "dev-e"], ["remove", "dev-b"], ["all"]):
            with self.subTest(args=args):
                self.set_state(main=(1, 2, 3, 4, 5, 8), active=2)
                self.calls.unlink(missing_ok=True)
                self.assert_note_only(self.run_view(*args))
                self.assert_no_layout_ops()
                self.assertNotIn("id:8", json.dumps(self.changes()))
                self.assertIn(8, self.tab("main")["windows"])
                self.assertEqual(self.tab("main")["active"], 2)

    def test_maximized_terminal_stays_in_front(self):
        # 最大化して見えているのがターミナル: 担当を足したあとも、ターミナルが前（nth_window だけを送る）
        self.set_state(main=(1, 2, 3, 4, 5, 8), active=8)
        self.assert_note_only(self.run_view("add", "dev-e"))
        self.assertEqual(self.changes(), [
            ["detach-window", "--match", "id:6", "--target-tab", "id:1", "--stay-in-tab"],
            ["action", "--match", "id:8", "nth_window", "-1"]])
        self.assertEqual(self.tab("main")["active"], 8)

    def test_maximized_while_waiting_with_terminal(self):
        # 段を読んだあと（ターミナルも段に入っている）、ロックを待つ間に最大化された
        tree = {"bias": 0.33, "one": 1, "two": {"horizontal": False, "one": {"one": 2, "two": 3},
                                                "two": {"one": 4, "two": {"one": 5, "two": 8}}}}
        for args in (["add", "dev-e"], ["focus", "dev-e"], ["rows", "dev-e"]):
            with self.subTest(args=args):
                self.set_state(main=(1, 2, 3, 4, 5, 8), layout="splits", active=3, pairs=tree)
                self.calls.unlink(missing_ok=True)
                st = self.st(); st["maximize_after_ls"] = True; self.state.write_text(json.dumps(st))
                self.assert_note_only(self.run_view(*args))
                self.assert_no_layout_ops()
                self.assertNotIn("id:8", json.dumps(self.changes()))
                self.assertEqual(sorted(self.tab("main")["windows"]), [1, 2, 3, 4, 5, 6, 8])

    # --- 7: 解除したあとの equalize --balance ---

    def unmaximize_after_add(self, *roles):
        """stack の間に roles を足し、利用者が解除した（goto-layout splits）あとの状態にする。"""
        r = self.run_view("rows", "/".join(roles))
        self.assert_note_only(r)
        st = self.st()
        main = st["tabs"][0]
        main["layout"] = "splits"
        tree = prune(main["pairs"], set(main["windows"]))
        for w in main["windows"]:
            if w not in leaves(tree):
                balanced_add(tree, w)
        main["pairs"] = tree
        self.state.write_text(json.dumps(st))
        self.calls.unlink()
        return tree

    def assert_same_plan(self, got, want):
        """下げる順（タブの中の並び）は問わず、組み直しの操作は同じ。"""
        k = want.index("focus main")
        self.assertEqual(sorted(got[:k]), sorted(want[:k]))
        self.assertEqual(got[k:], want[k:])

    def test_kitty_puts_added_pane_into_left_column(self):
        # 前提の確認【ソース】: 根が「統括 | 右側」なら、足したペインは統括の葉を割って左の列に入る
        tree = self.unmaximize_after_add("dev-e")
        self.assertEqual(tree["one"], {"one": 1, "two": 6})
        self.assertEqual(tree["two"], TREE_2X2["two"])

    def test_balance_after_unmaximize_restores_left_column(self):
        self.unmaximize_after_add("dev-e")
        r = self.run_view("--dry-run", "equalize", "--balance")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("最大化中", r.stderr)
        out = r.stdout.splitlines()
        self.assertIn("統括の列に入っていたペインを段に戻した: dev-e", out)
        self.assertIn("段の人数をそろえた: dev-a,dev-b,dev-c/dev-d,dev-e", out)
        want = [" ".join(map(str, op)) for op in plan("main", [["dev-a", "dev-b", "dev-c"], ["dev-d", "dev-e"]],
                                                         ["main", "dev-a", "dev-b", "dev-c", "dev-d", "dev-e"])]
        got = [x for x in out if not x.startswith(("統括の列", "段の人数"))]
        self.assert_same_plan(got, want)
        # 統括は左の列の縦 100%: 最初に統括の右へ 1 段目の先頭を入れ、統括の幅を等分割にする
        self.assertEqual(want[want.index("bring dev-a") - 1:want.index("bring dev-a") + 3],
                         ["focus main", "bring dev-a", "focus main", "bias 25"])

    def test_balance_after_two_adds(self):
        self.set_state(standby=(6, 7))
        self.unmaximize_after_add("dev-e", "dev-f")
        r = self.run_view("--dry-run", "equalize", "--balance")
        self.assertEqual(r.returncode, 0, r.stderr)
        # kitty は移したペインを入力先（最大化して見えているペイン）のすぐ後ろの group に入れ、splits に戻ると
        # group の並びの順に左の列へ足す。2 つめ（dev-f）が先に並ぶので、読む順（左から）もその順
        self.assertIn("統括の列に入っていたペインを段に戻した: dev-f, dev-e", r.stdout)
        self.assertIn("段の人数をそろえた: dev-a,dev-b,dev-c/dev-d,dev-f,dev-e", r.stdout)

    def test_plain_equalize_puts_stray_in_shortest_row(self):
        # 自分で決めた点: 引数なしの equalize は段の人数を変えない作りなので、add と同じく人数の少ない段の右端へ
        self.set_state(main=(1, 2, 3, 4), pairs={"bias": 0.33, "one": 1, "two": {
            "horizontal": False, "one": {"one": 2, "two": 3}, "two": 4}}, active=2)
        self.unmaximize_after_add("dev-e")
        r = self.run_view("--dry-run", "equalize")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("統括の列に入っていたペインを段に戻した: dev-e", r.stdout)
        ops = r.stdout.splitlines()
        want = [" ".join(map(str, op)) for op in plan("main", [["dev-a", "dev-b"], ["dev-c", "dev-e"]],
                                                         ["main", "dev-a", "dev-b", "dev-c", "dev-e"])]
        self.assert_same_plan([x for x in ops if not x.startswith("統括の列")], want)

    def test_right_side_insert_keeps_row_count(self):
        # 限界の記録【ソース】: 左の列の数が右側の数以上になると、kitty は右側に入れる。右側が 1 人ずつの段の
        # 上下の分割なら新しい段になり、--balance は段の数（3）を保って切り直す（view.max_rows が null のとき。
        # 既定の 2 なら 2 段に切り直す）
        self.set_state(main=(1, 2, 3), standby=(6, 7), active=2,
                       pairs={"bias": 0.5, "one": 1, "two": {"horizontal": False, "one": 2, "two": 3}})
        self.unmaximize_after_add("dev-e", "dev-f")
        self.conf.write_text(json.dumps({"view": {"guard": [], "max_rows": None}}))
        r = self.run_view("--dry-run", "equalize", "--balance")
        self.assertEqual(r.returncode, 0, r.stderr)
        # group の並びで先の dev-f が統括の列を割り、次の dev-e は右側の 2 段の下に新しい 3 段目として入る
        self.assertIn("統括の列に入っていたペインを段に戻した: dev-f", r.stdout)
        self.assertIn("段の人数をそろえた: dev-a,dev-b/dev-e/dev-f", r.stdout)
        brought = [x for x in r.stdout.splitlines() if x.startswith("bring ")]
        self.assertEqual(sorted(brought), sorted(f"bring dev-{c}" for c in "abef"))  # 誰も standby に落ちない
        # view.max_rows を書かなければ 2 段に切り直す
        self.conf.write_text(json.dumps({"view": {"guard": []}}))
        r = self.run_view("--dry-run", "equalize", "--balance")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("段の人数をそろえた: dev-a,dev-b/dev-e,dev-f", r.stdout)
        brought = [x for x in r.stdout.splitlines() if x.startswith("bring ")]
        self.assertEqual(sorted(brought), sorted(f"bring dev-{c}" for c in "abef"))

    def test_no_notices_when_maximized_while_waiting_for_lock(self):
        # 1 回目の ls は解除のあとの splits（統括の列にペイン・pinned が先頭でない・段が偏る）で、ロックを取ったあとの
        # ls では再び stack: 並べ替えないので、並べ替えの知らせ（段に戻した・先頭に置いた・そろえた）は出さない
        self.unmaximize_after_add("dev-e")
        st = self.st(); st["maximize_after_ls"] = True; self.state.write_text(json.dumps(st))
        r = self.run_view("equalize", "--balance", pinned=["dev-d"])
        self.assert_note_only(r)
        self.assertEqual(r.stdout, "")
        self.assert_no_layout_ops()

    def test_stray_notice_only_when_added_back(self):
        self.unmaximize_after_add("dev-e")
        note = "統括の列に入っていたペインを段に戻した"
        for args in (["rows", "dev-a,dev-b/dev-c"], ["remove", "dev-e"], ["focus", "dev-a"]):
            with self.subTest(args=args):
                r = self.run_view("--dry-run", *args)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertNotIn(note, r.stdout)
        for args in (["add", "dev-f"], ["equalize"], ["remove", "dev-a"]):
            with self.subTest(args=args):
                r = self.run_view("--dry-run", *args)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertIn(f"{note}: dev-e", r.stdout)

    def test_balance_runs_for_real_after_unmaximize(self):
        self.unmaximize_after_add("dev-e")
        r = self.run_view("equalize", "--balance")
        self.assertEqual(r.returncode, 0, r.stderr)
        ch = self.changes()
        self.assertTrue(any(c[:2] == ["action", "layout_action"] for c in ch))
        self.assertNotIn("close", json.dumps(ch))


class StackPure(unittest.TestCase):
    def test_is_stack(self):
        self.assertTrue(is_stack({"layout": "stack"}))
        self.assertFalse(is_stack({"layout": "splits"}))
        self.assertFalse(is_stack({"layout": "tall"}))
        self.assertFalse(is_stack({}))
        self.assertFalse(is_stack({"layout": None}))

    def test_stack_plan(self):
        ops = stack_plan("main", [["a", "b"], ["c"]], ["a"], front=9)
        self.assertEqual(ops, [("add", "b"), ("front", 9), ("add", "c"), ("front", 9)])
        self.assertEqual(stack_plan("main", [["a"]], ["a"], front=9), [])
        self.assertEqual(stack_plan("main", [], [], front=None), [])
        self.assertEqual(stack_plan("main", [["b"]], [], front=None), [("add", "b")])  # 前が分からなければ戻さない
        self.assertEqual(stack_plan("main", [["a"]], ["a", "b"], front=9, remove="b"), [("park", "b")])
        self.assertEqual(stack_plan("main", [], ["a"], front=9, remove="ghost"), [])  # 統括のタブにいない
        self.assertEqual(stack_plan("main", [["main"]], [], front=9, remove="main"), [])  # 統括は動かさない
        for op in stack_plan("main", [["x", "y"]], [], front=1, remove="z"):
            self.assertIn(op[0], ("add", "front", "park"))

    def tab(self, pairs, ids):
        return {"layout": "splits", "layout_state": {"class": "Splits", "pairs": pairs},
                "groups": [{"id": i, "windows": [i]} for i in ids],
                "windows": [{"id": i, "user_vars": {"role": ROLES[str(i)]}} for i in ids]}

    def test_read_rows_strays(self):
        tree = json.loads(json.dumps(TREE_2X2))
        balanced_add(tree, 6)
        t = self.tab(tree, [1, 2, 3, 4, 5, 6])
        edge = left_column_edge(t, 1)
        self.assertEqual(edge, 0.33)
        rows, strays = read_rows(t, "main", tab_pane_fraction, edge)
        self.assertEqual((rows, strays), ([["dev-a", "dev-b"], ["dev-c", "dev-d"]], ["dev-e"]))
        # 境目を使わない（今までの読み方）と、足したペインが 1 段目の先頭に見えていた
        self.assertEqual(read_rows(t, "main", tab_pane_fraction)[0][0][0], "dev-e")

    def test_read_rows_normal_has_no_strays(self):
        t = self.tab(TREE_2X2, [1, 2, 3, 4, 5])
        self.assertEqual(read_rows(t, "main", tab_pane_fraction, left_column_edge(t, 1)),
                         ([["dev-a", "dev-b"], ["dev-c", "dev-d"]], []))

    def test_left_column_edge_none(self):
        self.assertIsNone(left_column_edge(self.tab({"one": 1}, [1]), 1))  # 1 枚だけ
        self.assertIsNone(left_column_edge({"layout_state": {"class": "Stack"}}, 1))
        self.assertIsNone(left_column_edge({}, 1))
        vertical = {"horizontal": False, "one": 1, "two": 2}
        self.assertIsNone(left_column_edge(self.tab(vertical, [1, 2]), 1))  # 根が上下の分割
        self.assertIsNone(left_column_edge(self.tab({"one": 2, "two": 1}, [1, 2]), 1))  # 統括が右側
        self.assertEqual(left_column_edge(self.tab({"one": 1, "two": 2}, [1, 2]), 1), 0.5)  # bias の既定

    def test_place_strays(self):
        rows = [["a", "b"], ["c"]]
        self.assertEqual(place_strays(rows, ["x"], balance=True), [["a", "b"], ["c", "x"]])
        self.assertEqual(place_strays(rows, ["x"]), [["a", "b"], ["c", "x"]])
        self.assertEqual(place_strays([["a"], ["c"]], ["x", "y"]), [["a", "x"], ["c", "y"]])
        self.assertEqual(place_strays([], ["x"], balance=True), [["x"]])
        self.assertEqual(place_strays([], ["x"]), [["x"]])
        self.assertEqual(place_strays(rows, []), rows)
        self.assertEqual(rows, [["a", "b"], ["c"]])  # 渡した段を書き換えない


if __name__ == "__main__":
    unittest.main()
