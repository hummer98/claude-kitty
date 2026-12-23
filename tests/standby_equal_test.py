#!/usr/bin/env python3
"""standby に足したあとの等分（claude-roster の new・fork・wake・restore）の単体テスト。

  python3 tests/standby_equal_test.py

本物の kitty・claude には触らない。kitten は偽のスクリプトで、splits の分割の木（足す・段の端へ動かす・等分）を
kitty 0.51 の layout/splits.py と同じ決まりで動かし、呼ばれた引数を記録する。会話の ID は動かすたびに作る。
kitty が入っていれば、同じ手順を kitty の本物の layout のモジュールでも動かす（窓は開かない）。
"""
import isolate  # noqa: F401  本物の KWin・kitty に届かないように、ほかより先に
import fcntl
import importlib.machinery
import importlib.util
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
import roster as R  # noqa: E402
from geometry import tab_pane_fraction  # noqa: E402
from view import rows_even, side_slot, tab_rows  # noqa: E402

# 偽の kitty の中身。standby_equal_test と、偽の kitten のスクリプトの両方が使う
TREE = r'''
def leaves(t):
    return [t] if isinstance(t, int) else [x for k in ("one", "two") if t.get(k) is not None for x in leaves(t[k])]

def split(t, at, new, horizontal):
    """木 t の葉 at を、at と new の組に割る。"""
    if t == at:
        return {"horizontal": horizontal, "bias": 0.5, "one": at, "two": new}
    if isinstance(t, int):
        return t
    return dict(t, **{k: split(t[k], at, new, horizontal) for k in ("one", "two") if t.get(k) is not None})

def drop(t, wid):
    if isinstance(t, int):
        return None if t == wid else t
    a, b = (drop(t[k], wid) if t.get(k) is not None else None for k in ("one", "two"))
    return b if a is None else a if b is None else dict(t, one=a, two=b)

def units(t, horizontal):
    if t is None:
        return 0
    if isinstance(t, int) or t["horizontal"] != horizontal:
        return 1
    return units(t["one"], horizontal) + units(t["two"], horizontal)

def equalize(t):
    if isinstance(t, int):
        return t
    a, b = units(t["one"], t["horizontal"]), units(t["two"], t["horizontal"])
    return dict(t, bias=a / (a + b), one=equalize(t["one"]), two=equalize(t["two"]))
'''
exec(TREE)  # noqa: S102  上の関数をこのファイルでも使う

FAKE_KITTEN = r'''#!{python}
import json, os, re, sys
{tree}
D = os.path.dirname(os.path.abspath(__file__))
a = sys.argv[1:]
if a == ["--version"]:
    open(D + "/asked_version", "w").close()
    print(open(D + "/version").read())
    sys.exit(0)
assert a[:2] == ["@", "--to"], a
a = a[3:]
open(D + "/calls", "a").write(json.dumps(a) + "\n")
tabs = json.load(open(D + "/tabs.json"))   # [{{"id", "title", "layout", "active", "tree", "roles": {{wid: role}}}}]
front = json.load(open(D + "/front.json"))
def opt(name):
    return a[a.index(name) + 1] if name in a else None
def tab_of(wid):
    return next(t for t in tabs if wid in leaves(t["tree"]))
def save():
    json.dump(tabs, open(D + "/tabs.json", "w"))
if a[0] == "ls":
    out = []
    for t in tabs:
        ids = leaves(t["tree"])
        out.append({{"id": t["id"], "title": t["title"], "layout": t["layout"], "is_active": front in ids,
            "windows": [{{"id": i, "title": "", "cwd": "/w", "is_active": i == t["active"], "is_focused": i == front,
                          "user_vars": {{"role": t["roles"][str(i)]}} if t["roles"].get(str(i)) else {{}},
                          "foreground_processes": []}} for i in ids],
            "groups": [{{"id": i, "windows": [i]}} for i in ids],
            "layout_state": {{"class": "Splits", "pairs": {{"one": t["tree"]}} if isinstance(t["tree"], int) else t["tree"]}}}})
    print(json.dumps([{{"id": 1, "wm_class": "kitty-claude", "tabs": out}}]))
elif a[0] == "launch":
    new = max(i for t in tabs for i in leaves(t["tree"])) + 1
    role = next(x.split("=", 1)[1] for x in a if x.startswith("role="))
    if "--type=tab" in a:
        tabs.append({{"id": 50 + new, "title": opt("--tab-title"), "layout": "splits", "active": new, "tree": new,
                      "roles": {{str(new): role}}}})
    else:
        kind, val = opt("--match").split(":")
        t = next(t for t in tabs if t["id"] == int(val)) if kind == "id" else tab_of(int(val))
        near = int(opt("--next-to").split(":")[1]) if opt("--next-to") else t["active"]
        t["tree"] = split(t["tree"], near, new, "--location=vsplit" in a)
        t["roles"][str(new)] = role
        if front not in leaves(t["tree"]):
            t["active"] = new      # --keep-focus でも、人のいないタブでは開いたペインが前に出る
    save()
    print(new)
elif a[0] == "detach-window":      # claude-view が統括のタブへ出す・下げる
    wid = int(opt("--match").split(":")[1])
    src, to = tab_of(wid), opt("--target-tab")
    role = src["roles"].pop(str(wid))
    src["tree"] = drop(src["tree"], wid)
    if src["tree"] is None:
        tabs.remove(src)
    elif src["active"] == wid:
        src["active"] = leaves(src["tree"])[0]
    title = opt("--tab-title")
    dst = next((t for t in tabs if (t["title"] == title if to == "@title" else t["id"] == int(to.split(":")[1]))), None)
    if dst is None:
        tabs.append({{"id": 90, "title": title, "layout": "splits", "active": wid, "tree": wid, "roles": {{str(wid): role}}}})
    else:
        dst["tree"] = split(dst["tree"], dst["active"], wid, True)
        dst["roles"][str(wid)], dst["active"] = role, wid
    save()
elif a[0] == "action" and opt("--match") and "layout_action" in a:
    if os.path.exists(D + "/action_fails"):
        print("boom", file=sys.stderr)
        sys.exit(1)
    t = tab_of(int(opt("--match").split(":")[1]))
    if a[-1] == "equalize":
        t["tree"] = equalize(t["tree"])
    elif a[-2:] == ["move_to_screen_edge", "bottom"]:
        t["tree"] = {{"horizontal": False, "bias": 0.5, "one": drop(t["tree"], t["active"]), "two": t["active"]}}
    save()
'''


def load_bin():
    loader = importlib.machinery.SourceFileLoader("claude_roster_standby_equal", str(ROOT / "bin/claude-roster"))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(mod)
    return mod


def as_tab(tree):
    ids = leaves(tree)  # noqa: F821
    return {"windows": [{"id": i} for i in ids], "groups": [{"id": i, "windows": [i]} for i in ids],
            "layout_state": {"class": "Splits", "pairs": {"one": tree} if isinstance(tree, int) else tree}}


class Pure(unittest.TestCase):
    H = staticmethod(lambda a, b: {"horizontal": True, "one": a, "two": b})
    V = staticmethod(lambda a, b: {"horizontal": False, "one": a, "two": b})

    def slot(self, tree, max_rows=2):
        return side_slot(as_tab(tree), tab_pane_fraction, max_rows)

    def test_side_slot(self):
        H, V = self.H, self.V
        self.assertEqual(self.slot(1), (1, "hsplit", False))                          # 1 人 → 下の段
        self.assertEqual(self.slot(V(1, 2)), (1, "vsplit", False))                    # 同じ人数なら上の段
        self.assertEqual(self.slot(V(H(1, 3), 2)), (2, "vsplit", False))              # 人数の少ない段
        self.assertEqual(self.slot(V(H(1, 3), H(2, 4))), (3, "vsplit", False))        # 段の右端
        self.assertEqual(self.slot(H(1, 2)), (2, "vsplit", True))                     # 1 段に 2 人 → 右端に足して下へ
        self.assertEqual(self.slot(H(1, 2), 1), (2, "vsplit", False))                 # 上限 1 段
        self.assertEqual(self.slot(V(1, V(2, 3))), (1, "vsplit", False))              # すでに 3 段: 切り直さない
        self.assertEqual(self.slot(V(1, 2), 3), (2, "hsplit", False))
        self.assertEqual(self.slot(V(1, V(2, 3)), None), (3, "hsplit", False))        # null = 上限なし
        self.assertIsNone(side_slot({"windows": []}, tab_pane_fraction, 2))

    def test_rows_even(self):
        H, V = self.H, self.V
        self.assertTrue(rows_even(as_tab(1), tab_pane_fraction))
        self.assertTrue(rows_even(as_tab(V(H(1, 2), 3)), tab_pane_fraction))
        self.assertFalse(rows_even(as_tab(V(1, V(2, 3))), tab_pane_fraction))         # 高さ 50/25/25
        self.assertFalse(rows_even(as_tab(H(1, V(2, 3))), tab_pane_fraction))         # 左だけ縦いっぱい


@unittest.skipUnless(shutil.which("kitty"), "kitty が無い")
class RealLayout(unittest.TestCase):
    """足す場所と等分を、kitty の本物の layout のモジュールで動かす（窓は開かない）。1〜14 人・すでに 3 段・1 段から。"""

    SCRIPT = r'''
import json, sys
sys.path.insert(0, sys.argv[-1])
from types import SimpleNamespace as NS
from kitty.layout.splits import Pair, Splits
if not hasattr(Splits, "equalize_biases"):
    raise SystemExit("too old")
from geometry import tab_pane_fraction as frac
from view import rows_even, side_slot, tab_rows

class Tab:
    def __init__(self):
        self.l = Splits.__new__(Splits)
        self.l.pairs_root, self.l.layout_opts, self.n = Pair(), NS(proportional=False), 0
    def tab(self):
        ids = list(self.l.pairs_root.all_window_ids())
        return {"windows": [{"id": i} for i in ids], "groups": [{"id": i, "windows": [i]} for i in ids],
                "layout_state": {"class": "Splits", "pairs": self.l.pairs_root.serialize()}}
    def act(self, name, *args):
        if self.l.layout_action(name, args, NS(active_group=NS(id=self.n))) is not True:
            raise SystemExit(f"{name} failed")
    def put(self, near, where):
        self.n += 1
        if near is None:
            self.l.pairs_root.balanced_add(self.n)
        else:
            pair = self.l.pairs_root.pair_for_window(near)
            self.l.split_and_add_window(pair, near, self.n, where == "vsplit", True, None)
    def add(self, max_rows=2):
        s = side_slot(self.tab(), frac, max_rows)
        self.put(*(s[:2] if s else (None, None)))
        if s and s[2]:
            self.act("move_to_screen_edge", "bottom")
    def result(self):
        self.act("equalize")
        return [[len(r) for r in tab_rows(self.tab(), frac)], rows_even(self.tab(), frac)]

out = {"each": [], "once": [], "three": [], "one_row": []}
t = Tab()
for _ in range(14):
    t.add(); out["each"].append(t.result())
for n in range(1, 15):
    t = Tab()
    for _ in range(n):
        t.add()
    out["once"].append(t.result())
t = Tab()
for near in (None, 1, 2):
    t.put(near, "hsplit")
for _ in range(4):
    t.add(); out["three"].append(t.result())
t = Tab()
for near in (None, 1, 2):
    t.put(near, "vsplit")
for _ in range(3):
    t.add(); out["one_row"].append(t.result())
print(json.dumps(out))
'''

    def test_rows_and_widths_are_even(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "layout.py"
            f.write_text(self.SCRIPT)
            r = subprocess.run(["kitty", "+launch", str(f), str(ROOT / "lib")], capture_output=True, text=True, timeout=60)
        if "too old" in r.stderr or "No module named 'kitty" in r.stderr:
            self.skipTest("この版の kitty には equalize が無い")
        self.assertEqual(r.returncode, 0, r.stderr)
        got = json.loads(r.stdout)
        two = [[[1], True]] + [[[(n + 1) // 2, n // 2], True] for n in range(2, 15)]
        self.assertEqual(got["each"], two)
        self.assertEqual(got["once"], two)
        self.assertEqual(got["three"], [[[2, 1, 1], True], [[2, 2, 1], True], [[2, 2, 2], True], [[3, 2, 2], True]])
        self.assertEqual(got["one_row"], [[[3, 1], True], [[3, 2], True], [[3, 3], True]])


class Base(unittest.TestCase):
    """統括のタブ（1 = lead、2 = a）と standby のタブ。人の入力先は統括（1）。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        d = self.d = Path(self.tmp.name)
        for sub in ("sessions", "rt", "data", "work", "home", "k"):
            (d / sub).mkdir()
        (d / "rt").chmod(0o700)
        k = d / "k/kitten"
        k.write_text(FAKE_KITTEN.format(python=sys.executable, tree=TREE))
        k.chmod(0o755)
        (d / "k/version").write_text("kitten 0.51.0 created by Kovid Goyal")
        self.sids = {}
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE", "KITTY", "XDG"))}
        self.env.update(HOME=str(d / "home"), XDG_RUNTIME_DIR=str(d / "rt"), XDG_STATE_HOME=str(d / "state"),
                        XDG_CONFIG_HOME=str(d / "xconf"), XDG_DATA_HOME=str(d / "xdata"),
                        CLAUDE_SESSIONS_DIR=str(d / "sessions"), CLAUDE_PROJECTS_DIR=str(d / "projects"),
                        CLAUDE_KITTY_KITTEN=str(k), CLAUDE_KITTY_CONFIG=str(d / "config.json"),
                        CLAUDE_ROSTER_DIR=str(d / "data"), CLAUDE_ROSTER_WAIT_CMD="claude-wait",
                        CLAUDE_ROSTER_NEW_WAIT="0", CLAUDE_ROSTER_FORK_WAIT="0")
        self.sock = d / "rt" / f"kitty-{os.getpid()}"
        self.sock.write_text("")
        self.config()

    def config(self, **view):
        (self.d / "config.json").write_text(json.dumps({"view": dict({"left": "lead", "guard": []}, **view)}))

    def put(self, tree, roles, front=1, **standby):
        tabs = [{"id": 1, "title": "main", "layout": "splits", "active": 1, "roles": {"1": "lead", "2": "a"},
                 "tree": {"horizontal": True, "bias": 0.5, "one": 1, "two": 2}}]
        if tree is not None:
            tabs.append(dict({"id": 2, "title": "● standby", "layout": "splits", "active": leaves(tree)[-1],  # noqa: F821
                              "roles": roles, "tree": tree}, **standby))
        (self.d / "k/tabs.json").write_text(json.dumps(tabs))
        (self.d / "k/front.json").write_text(json.dumps(front))

    def put_n(self, n, **kw):
        """standby に n 人（s10・s11 …）。足す決まりのとおりの段で、等分はまだ。"""
        tree = None
        for i in range(10, 10 + n):
            if tree is None:
                tree = i
            else:
                near, where, _ = side_slot(as_tab(tree), tab_pane_fraction, 2)
                tree = split(tree, near, i, where == "vsplit")  # noqa: F821
        self.put(tree, {str(i): f"s{i}" for i in range(10, 10 + n)}, **kw)

    def tabs(self):
        return json.loads((self.d / "k/tabs.json").read_text())

    def standby(self):
        return next(t for t in self.tabs() if t["title"].endswith("standby"))

    def shape(self):
        tab = as_tab(self.standby()["tree"])
        return [len(r) for r in tab_rows(tab, tab_pane_fraction)], rows_even(tab, tab_pane_fraction)

    def calls(self, name=None):
        f = self.d / "k/calls"
        got = [json.loads(x) for x in f.read_text().splitlines()] if f.exists() else []
        return [c for c in got if name is None or c[0] == name]

    def run_(self, *args, ok=0):
        (self.d / "k/calls").unlink(missing_ok=True)
        r = subprocess.run([sys.executable, str(ROOT / "bin/claude-roster"), *args], env=self.env, capture_output=True,
                           text=True, timeout=90)
        self.assertEqual(r.returncode, ok, r.stdout + r.stderr)
        return r

    def new(self, role="dev-x", *args):
        return self.run_("new", role, "--cwd", str(self.d / "work"), *args)

    def roster(self, roles, sleeping=(), rows=(("a",),), side=()):
        sess = {r: {"session_id": str(uuid.uuid4()), "cwd": str(self.d / "work")} for r in ("lead", "a", *roles)}
        for r in sleeping:
            sess[r].update(sleeping=True, slept_at=1.0, state="sleeping")
        main = [x for row in rows for x in row]
        rost = {"version": R.VERSION, "saved_at": time.time(), "left": "lead", "sessions": sess, "leads": {},
                "tabs": [{"title": "main", "roles": ["lead", *main], "rows": [list(r) for r in rows]},
                         {"title": "standby", "roles": [r for r in roles if r not in main and r not in side]}]}
        if side:
            rost["tabs"].append({"title": "side", "roles": list(side)})
        (self.d / "data/roster.json").write_text(json.dumps(rost))
        return rost

    def saved(self):
        return json.loads((self.d / "data/roster.json").read_text())

    def wait_for(self, cond, p, t=15):
        deadline = time.monotonic() + t
        while not cond():
            if p.poll() is not None or time.monotonic() > deadline:
                p.kill()
                self.fail(f"待った形にならない: {p.communicate()}")
            time.sleep(0.02)

    def assert_quiet(self, equalize=1):
        """入力先を動かす命令が 0 件で、等分は standby の中のペインに equalize 回だけ。"""
        self.assertEqual(self.calls("focus-window") + self.calls("detach-window") + self.calls("goto-layout"), [])
        actions = self.calls("action")
        self.assertEqual([a for a in actions if "--match" not in a], [])
        eq = [a for a in actions if a[-2:] == ["layout_action", "equalize"]]
        self.assertEqual(len(eq), equalize, actions)
        if equalize:
            self.assertIn(int(eq[0][eq[0].index("--match") + 1].split(":")[1]), leaves(self.standby()["tree"]))  # noqa: F821
        for a in self.calls("launch"):
            self.assertIn("--keep-focus", a)


class Add(Base):
    def test_new_makes_standby_even(self):
        for n in (1, 2, 3, 4, 7, 8, 13):
            with self.subTest(before=n):
                self.put_n(n)
                main = self.tabs()[0]
                r = self.new(f"dev-{n}")
                self.assertNotIn("注意: ", r.stderr)
                self.assertEqual(self.shape(), ([(n + 2) // 2, (n + 1) // 2], True))
                self.assert_quiet()
                self.assertEqual(self.tabs()[0], main)  # 統括のタブは変わらない

    def test_first_one_needs_no_equalize(self):
        self.put(None, {})
        self.assertEqual(self.new().stderr, "")
        self.assert_quiet(equalize=0)

    def test_new_row_when_one_row_has_two(self):
        # 1 段に 2 人（下の段が閉じたあとなど）: 右端に足してから、下の段へ動かす
        self.put({"horizontal": True, "bias": 0.7, "one": 10, "two": 11}, {"10": "s10", "11": "s11"})
        self.new()
        self.assertEqual(self.shape(), ([2, 1], True))
        self.assertEqual([a[-3:] for a in self.calls("action")],
                         [["layout_action", "move_to_screen_edge", "bottom"], ["id:12", "layout_action", "equalize"]])
        self.assert_quiet()

    def test_user_in_standby(self):
        # 人が standby のペインで打っていても等分にする（入力先は動かない）。前にあるのは人のペインなので、下の段へは動かさない
        self.put({"horizontal": True, "bias": 0.7, "one": 10, "two": 11}, {"10": "s10", "11": "s11"}, front=10, active=10)
        self.new()
        self.assertEqual(self.shape(), ([3], True))
        self.assert_quiet()
        self.assertEqual(self.standby()["active"], 10)

    def test_three_rows_are_kept(self):
        V = Pure.V
        self.put(V(10, V(11, 12)), {"10": "s10", "11": "s11", "12": "s12"})
        self.new()
        self.assertEqual(self.shape(), ([2, 1, 1], True))
        self.assert_quiet()

    def test_uneven_tree_is_told(self):
        # 段の中の 1 人だけが上下に割れている: 等分にしても段はそろわないので、直し方を 1 行出す
        H, V = Pure.H, Pure.V
        self.put(V(H(10, 11), H(V(12, 14), 13)), {str(i): f"s{i}" for i in range(10, 15)})
        err = self.new().stderr
        self.assertIn("そろっていない", err)
        self.assertEqual(len(err.splitlines()), 1)
        self.assert_quiet()

    def test_new_json_stays_one_line(self):
        self.put_n(2)
        json.loads(self.new("dev-x", "--json").stdout)
        self.assert_quiet()

    def test_dry_run_sends_nothing(self):
        self.put_n(3)
        r = self.new("dev-x", "--dry-run")
        self.assertIn("--next-to id:11 --location=vsplit", r.stdout)
        self.assertEqual({c[0] for c in self.calls()}, {"ls"})

    def test_restore_many_equalizes_once(self):
        self.put_n(1)
        roles = [f"r{i}" for i in range(6)]
        self.roster(["s10", *roles])
        self.run_("restore")
        self.assertEqual(self.shape(), ([4, 3], True))
        self.assertEqual(len(self.calls("launch")), 6)
        self.assert_quiet()

    def test_restore_into_new_standby(self):
        self.put(None, {})
        self.roster([f"r{i}" for i in range(5)])
        self.run_("restore")
        self.assertEqual(self.shape(), ([3, 2], True))
        self.assert_quiet()

    def test_wake_into_standby(self):
        self.put_n(4)
        self.roster(["s10", "s11", "s12", "s13", "z"], sleeping=["z"])
        self.run_("wake", "z")
        self.assertEqual(self.shape(), ([3, 2], True))
        self.assert_quiet()
        self.assertNotIn("sleeping", self.saved()["sessions"]["z"])

    def test_restore_to_other_tab_or_lead_tab_leaves_standby(self):
        # standby に残った役がいなければ、等分は送らない（統括のタブへ出した・ほかのタブへ開いた）
        self.put_n(3)
        self.roster(["s10", "s11", "s12", "b"], rows=(("a",), ("b",)))
        self.run_("restore")
        self.assertEqual([a for a in self.calls("action") if "equalize" in a], [])
        self.assertIn("b", self.tabs()[0]["roles"].values())
        self.put_n(3)
        self.roster(["s10", "s11", "s12", "q"], side=["q"])
        self.run_("restore")
        self.assert_quiet(equalize=0)

    def test_restore_mixed_equalizes_after_the_lead_tab(self):
        self.put_n(3)
        self.roster(["s10", "s11", "s12", "b", "r0"], rows=(("a",), ("b",)))
        self.run_("restore")
        names = [("equalize" if "equalize" in c else c[0]) for c in self.calls() if c[0] != "ls"]
        self.assertEqual(names.count("equalize"), 1)
        self.assertGreater(names.index("equalize"), max(i for i, n in enumerate(names) if n == "detach-window"))
        self.assertIn("r0", self.standby()["roles"].values())

    def test_fork(self):
        self.put_n(3)
        rost = self.roster(["s10", "s11", "s12", "src"], sleeping=["src"])
        (self.d / "data/roster.json.1").write_text(json.dumps(dict(rost, left="old")))
        self.run_("fork", "src", "dev-f", "--cwd", str(self.d / "forked"))
        self.assertEqual(self.shape(), ([2, 2], True))
        self.assert_quiet()
        self.assertIn("dev-f", self.saved()["sessions"])
        self.assertEqual(json.loads((self.d / "data/roster.json.1").read_text())["left"], "lead")
        self.assertEqual(json.loads((self.d / "data/roster.json.2").read_text())["left"], "old")  # 世代は 1 つだけ回す


    def test_fork_is_in_roster_before_waiting_for_id(self):
        # 等分・ID の待ちの途中で止められても、開いた役割は名簿に残る（会話の ID はまだ無い）
        self.put_n(3)
        self.roster(["s10", "s11", "s12", "src"], sleeping=["src"])
        p = subprocess.Popen([sys.executable, str(ROOT / "bin/claude-roster"), "fork", "src", "dev-f", "--cwd",
                              str(self.d / "forked")], env=dict(self.env, CLAUDE_ROSTER_FORK_WAIT="15"),
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        try:
            self.wait_for(lambda: any("equalize" in c for c in self.calls()), p)
            self.assertIsNone(p.poll())  # まだ終わっていない（ID を待つ前か、待っている間）
        finally:
            p.kill()
            p.communicate()
        self.assertIn("dev-f", self.saved()["sessions"])
        self.assertIsNone(self.saved()["sessions"]["dev-f"].get("session_id"))
        self.assertIn("dev-f", next(t for t in self.saved()["tabs"] if t["title"] == "standby")["roles"])

    def reopen(self, exclude):
        """動いている kitty への restore を、reboot の作業プロセスと同じ引数（exclude）で呼ぶ。"""
        with mock.patch.dict(os.environ, self.env, clear=True):
            mod = load_bin()
            view, conf = mod.load_view_config(os.environ), mod.roster_conf()
            args = mod.argparse.Namespace(roles=[], dry_run=False, include_absent=False, include_sleeping=False,
                                          force=True, to=f"unix:{self.sock}", exclude=exclude, started=None, source=None)
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                return mod.restore(args, view, conf, mod.load_roster())

    def test_reboot_worker_does_not_touch_the_shape(self):
        # 1 段に 2 人の standby に足す: ふつうは下の段へ動かして等分。reboot の作業プロセスでは、足すだけ
        for exclude, actions in ((None, 2), (set(), 0)):
            with self.subTest(exclude=exclude):
                (self.d / "k/calls").unlink(missing_ok=True)
                self.put({"horizontal": True, "bias": 0.7, "one": 10, "two": 11}, {"10": "s10", "11": "s11"})
                self.roster(["s10", "s11", "r0"])
                self.assertEqual(self.reopen(exclude)[:2], (0, ["r0"]))
                self.assertEqual(len(self.calls("launch")), 1)
                self.assertEqual(len(self.calls("action")), actions, self.calls("action"))

    def test_restore_dry_run_tells_places_will_change(self):
        note = "2 人目からの足す場所"
        for n, count in ((1, 0), (2, 1), (4, 1)):
            with self.subTest(n=n):
                self.put_n(1)
                self.roster(["s10", *(f"r{i}" for i in range(n))])
                self.assertEqual(self.run_("restore", "--dry-run").stdout.count(note), count)


class Skip(Base):
    """しない条件 1 つずつ: 等分は送らず、注意を 1 行。足した役割と終了コードは変わらない。"""

    def check(self, part, *args, lines=1):
        r = self.new("dev-x", *args)
        self.assertIn(part, r.stderr)
        self.assertEqual(len(r.stderr.splitlines()), lines, r.stderr)
        self.assertIn("足した役割はそのまま", r.stderr)
        self.assert_quiet(equalize=0)
        self.assertIn("dev-x", self.standby()["roles"].values())

    def test_maximized(self):
        self.put_n(3, layout="stack")
        self.check("最大化中")

    def test_other_layout(self):
        self.put_n(3, layout="tall:bias=60")
        self.check("tall のレイアウト")

    def test_view_left_in_standby(self):
        self.put_n(3)
        tabs = self.tabs()
        tabs[0]["roles"]["1"], tabs[1]["roles"]["10"] = "x", "lead"
        (self.d / "k/tabs.json").write_text(json.dumps(tabs))
        self.check("統括の lead が standby にいる")

    def test_view_leads_in_standby(self):
        self.config(leads=["s11"])
        self.put_n(3)
        self.check("統括の s11 が standby にいる")

    def test_old_kitty(self):
        (self.d / "k/version").write_text("kitten 0.46.2 created by Kovid Goyal")
        self.put_n(3)
        self.check("equalize が無い")

    def test_failure_keeps_exit_code(self):
        (self.d / "k/action_fails").write_text("")
        self.put_n(3)
        r = self.new()
        self.assertIn("等分にしなかった（boom）", r.stderr)
        self.assertEqual(len(r.stderr.splitlines()), 1)

    def test_other_claude_view_is_running(self):
        self.put_n(3)
        with open(self.d / "rt/claude-view.lock", "w") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            t0 = time.monotonic()
            self.check("claude-view が並べ替えの途中")
            self.assertLess(time.monotonic() - t0, 9)  # 待つのは 5 秒まで

    def test_maximized_while_waiting_for_lock(self):
        # ロックを待つ間に最大化された: 取ったあとに読み直して、等分を送らない
        self.put_n(3)
        with open(self.d / "rt/claude-view.lock", "w") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            p = subprocess.Popen([sys.executable, str(ROOT / "bin/claude-roster"), "new", "dev-x", "--cwd", str(self.d / "work")],
                                 env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            self.addCleanup(lambda: p.poll() is None and p.kill())
            # 版を聞くのは、最初に並びを読んだあと・ロックの前
            self.wait_for((self.d / "k/asked_version").exists, p)
            tabs = self.tabs()
            tabs[1]["layout"] = "stack"
            (self.d / "k/tabs.json").write_text(json.dumps(tabs))
        out, err = p.communicate(timeout=30)
        self.assertEqual(p.returncode, 0, out + err)
        self.assertIn("最大化中", err)
        self.assert_quiet(equalize=0)

    def test_guard_in_front(self):
        # 保護する窓が前面か（KWin・lsappinfo）は試験の画面によるので、そこだけ差し替えて同じプロセスで呼ぶ
        self.put_n(3)
        with mock.patch.dict(os.environ, self.env, clear=True):
            mod = load_bin()
        for front, why in ((lambda pats: True, "前面"), (mock.Mock(side_effect=ValueError("pgrep")), "ValueError")):
            err = io.StringIO()
            with mock.patch.object(mod, "guarded_in_front", front), contextlib.redirect_stderr(err):
                mod.equalize_standby(f"unix:{self.sock}", {"left": "lead", "leads": [], "guard": ["x"]}, "lead", ["s10"])
            self.assertIn(why, err.getvalue())
            self.assertEqual(len(err.getvalue().splitlines()), 1)
        for exc in (SystemExit(1), subprocess.TimeoutExpired("kitten", 10)):  # kitten が答えない・途中で止める道でも続ける
            err = io.StringIO()
            with mock.patch.object(mod, "ls", side_effect=exc), contextlib.redirect_stderr(err):
                mod.equalize_standby("unix:x", {"left": "lead", "leads": [], "guard": []}, "lead", ["s10"])
                mod.standby_new_row("unix:x", (10, "vsplit", True), "11")
            self.assertEqual(len(err.getvalue().splitlines()), 1)
        self.assertEqual(self.calls("action"), [])


if __name__ == "__main__":
    unittest.main(verbosity=1)
