#!/usr/bin/env python3
"""claude-browser の静かな置き方（--mode self: Chrome も kitty も前に出さず、入力先も変えない）。

KWin のスクリプトは、文字を比べるだけでなく、窓の並び・入力先・仮想デスクトップを真似た偽の KWin（Node）で動かして、
結果の並びを見る（Node が無ければ飛ばす）。本物の Chrome・KWin・kitty は呼ばない。
"""
import isolate  # noqa: F401  本物の KWin・kitty に届かないように、ほかより先に
import argparse
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
import kwin as K  # noqa: E402
from core import resolve_place_opts  # noqa: E402

NODE = shutil.which("node")
CLS = "claude-browser-role-a"
TAB = {"is_active": True, "layout_state": {"class": "Splits", "pairs": 1}, "groups": [{"id": 1, "windows": [1]}],
       "windows": [{"id": 1, "is_active": True, "title": "t", "user_vars": {"role": "role-a"}}]}

# KWin 6 の動きのうち、並びと入力先に関わるものだけ: 入力先にすると前に上がり、別のデスクトップなら切り替わり、
# 最小化が解ける。親のあるダイアログを上げると親も上がる。使っている全画面の窓は、ふつうの窓より上の層になる
FAKE_KWIN = r"""
const inp = JSON.parse(require("fs").readFileSync(0, "utf8"));
const W = inp.world, out = [], log = [];
const sig = () => { const f = []; return { connect: (g) => f.push(g), emit: (...a) => f.forEach((g) => g(...a)) }; };
const make = (o) => {
  const w = Object.assign({ minimized: false, keepAbove: false, keepBelow: false, fullScreen: false, normalWindow: true,
    base: 2, desktops: ["d1"], parent: null, demandsAttention: false, maximizeMode: 0, pid: 0 }, o);
  w.internalId = { toString: () => o.id };
  w.caption = w.caption || o.id;
  w.frameGeometry = w.frameGeometry || { x: 0, y: 0, width: 10, height: 10 };
  w.clientGeometry = w.frameGeometry;
  w.demandsAttentionChanged = sig();
  let demands = !!o.demandsAttention;
  Object.defineProperty(w, "demandsAttention", { get: () => demands,
    set: (v) => { if (v === demands) return; demands = v; log.push("demands " + o.id + " " + v); w.demandsAttentionChanged.emit(); } });
  w.setMaximize = () => { w.maximizeMode = 0; };
  Object.defineProperty(w, "layer", { get: () => w.fullScreen && active === w ? 5 : w.keepAbove ? 3 : w.keepBelow ? 1 : w.base });
  return w;
};
let active = null, stack = W.windows.map(make);
active = stack.find((w) => w.id === W.active) || null;
const raise = (w) => {
  if (w.parent) { const p = stack.find((x) => x.id === w.parent); if (p) raise(p); }
  stack = stack.filter((x) => x !== w).concat([w]);
};
const workspace = {
  currentDesktop: W.desktop || "d1", windowAdded: sig(), windowActivated: sig(),
  windowList: () => stack.slice(),
  get stackingOrder() { return stack.map((w, i) => [w, i]).sort((a, b) => a[0].layer - b[0].layer || a[1] - b[1]).map((x) => x[0]); },
  raiseWindow: (w) => { log.push("raise " + w.id); raise(w); },
  get activeWindow() { return active; },
  set activeWindow(w) {
    log.push("activate " + (w ? w.id : null));
    if (w) {
      raise(w); w.minimized = false; w.demandsAttention = false;
      if (w.desktops.length && !w.desktops.includes(workspace.currentDesktop)) { workspace.currentDesktop = w.desktops[0]; log.push("desktop"); }
    }
    active = w; workspace.windowActivated.emit(w);
  },
};
const timers = [];
class QTimer { constructor() { this.timeout = sig(); } start(ms) { log.push("timer " + ms); timers.push(this); } stop() {} }
const callDBus = (...a) => log.push("dbus " + a.join(" "));
for (const s of inp.steps) {
  if (s.js) new Function("workspace", "QTimer", "callDBus", "console", s.js)(workspace, QTimer, callDBus, { info: (x) => out.push(x) });
  if (s.activate) workspace.activeWindow = stack.find((w) => w.id === s.activate);
  if (s.demand) stack.find((w) => w.id === s.demand).demandsAttention = true;
  if (s.expire) for (const t of timers) t.timeout.emit();
  if (s.add) { const w = make(s.add); stack.push(w); if (s.focus !== false) workspace.activeWindow = w; workspace.windowAdded.emit(w); }
}
const dump = (w) => ({ id: w.id, resourceClass: w.resourceClass, minimized: w.minimized, keepAbove: w.keepAbove,
  keepBelow: w.keepBelow, fullScreen: w.fullScreen, normalWindow: w.normalWindow, base: w.base, desktops: w.desktops,
  demandsAttention: w.demandsAttention, parent: w.parent, pid: w.pid, frameGeometry: w.frameGeometry, caption: w.caption });
console.log(JSON.stringify({ out, log, world: { desktop: workspace.currentDesktop, active: active && active.id, windows: stack.map(dump) },
  order: workspace.stackingOrder.map((w) => w.id) }));
"""


def win(wid, cls=None, **kw):
    return dict({"id": wid, "resourceClass": cls or wid}, **kw)


def load_browser(name="claude_browser_quiet"):
    loader = importlib.machinery.SourceFileLoader(name, str(ROOT / "bin" / "claude-browser"))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(name, loader))
    loader.exec_module(mod)
    return mod


class World:
    """偽の KWin。windows は下から上への並び。"""

    def __init__(self, windows, active, desktop="d1"):
        self.world = {"windows": windows, "active": active, "desktop": desktop}
        self.log, self.scripts, self.watching, self.watched = [], [], [], 0
        self.order = [w["id"] for w in windows]

    def run(self, *steps):
        r = subprocess.run([NODE, "-e", FAKE_KWIN], input=json.dumps({"world": self.world, "steps": list(steps)}),
                           capture_output=True, text=True)
        if r.returncode:
            raise AssertionError(r.stderr)
        got = json.loads(r.stdout)
        self.world, self.order = got["world"], got["order"]
        self.log += got["log"]
        return got["out"]

    def kwin(self, js):
        self.scripts.append(js)
        out = self.run({"js": js.replace("@@OUT@@", "console.info(")})
        return [x for x in out if x != "END"]

    @contextlib.contextmanager
    def watch(self, js, *a, **kw):
        self.watched += 1
        self.watching.append(js.replace("@@TOKEN@@", '"tok"'))
        try:
            yield
        finally:
            self.watching.pop()

    def add(self, w, focus=True, before=(), after=()):
        """窓が出る（KWin は新しい窓を入力先にしてから windowAdded を出す）。監視が張られていれば、それも動かす。"""
        self.run(*({"js": js} for js in self.watching), *before, {"add": w, "focus": focus}, *after)

    @property
    def active(self):
        return self.world["active"]

    def get(self, wid):
        return next(w for w in self.world["windows"] if w["id"] == wid)


CHROME = dict(id="C", resourceClass=CLS)


@unittest.skipUnless(NODE, "Node が無い")
class Quiet(unittest.TestCase):
    def setUp(self):
        self.b = load_browser()
        self.b.is_mac = lambda: False
        self.b.own_window_id = lambda: 1
        self.b.kitty_socket = lambda: "s"
        self.b.kitty_ls = lambda sock: [{"tabs": [TAB]}]
        self.b.kitty_pid_from_socket = lambda sock: 7
        self.b.left_window_id = lambda tab: None
        self.b.SETTLE = 0
        self.b.placement.__defaults__ = (0,)
        self.err = io.StringIO()

    def use(self, *windows, active, desktop="d1"):
        self.w = World(list(windows), active, desktop)
        self.b.kwin = self.w.kwin
        self.b.kwin_watch = self.w.watch
        return self.w

    def place(self, st=None, move=False, **given):
        st = dict({"class": CLS}, **(st or {}))
        args = argparse.Namespace(**dict(dict(mode=None, ratio=None, over=None, focus=None, area=None, no_above=False), **given))
        with contextlib.redirect_stderr(self.err):
            self.b.placement(st, *self.b.prepare(args, st, move=move))
        return st

    KITTY = dict(id="K", resourceClass="kitty", pid=7)

    def test_stays_under_the_window_in_use(self):
        # 別の窓が kitty の上で入力先のまま。前の show で付いた最前面も外れる。2 度目も 3 度目も同じ
        w = self.use(win("a"), self.KITTY, win("b"), win("c"), win("panel", base=3, normalWindow=False),
                     dict(CHROME, keepAbove=True), active="c")
        for i in range(3):
            with self.subTest(i):
                self.place(move=bool(i))
                self.assertEqual(w.order, ["a", "K", "C", "b", "c", "panel"])
                self.assertEqual(w.active, "c")
                self.assertFalse(w.get("C")["keepAbove"])
        self.assertFalse([x for x in w.log if x.startswith("activate")])
        self.assertNotIn("raise panel", w.log)
        self.assertEqual(self.err.getvalue(), "")

    def test_kitty_on_top_shows_chrome(self):
        w = self.use(CHROME, win("a"), self.KITTY, active="K")
        self.place()
        self.assertEqual((w.order, w.active), (["a", "K", "C"], "K"))

    def test_quiet_is_decided_by_mode_only(self):
        for given in ({"area": "right"}, {"area": "others"}, {"no_above": True}, {"over": "1"}, {"focus": "none"}):
            with self.subTest(given):
                w = self.use(self.KITTY, win("b"), dict(CHROME, keepAbove=True), active="b")
                self.place(mode="self", **given)
                self.assertEqual((w.order, w.active, w.get("C")["keepAbove"]), (["K", "C", "b"], "b", False))

    def test_explicit_focus_still_works(self):
        w = self.use(win("a"), self.KITTY, win("b"), CHROME, active="b")
        self.place(focus="kitty")  # kitty を前に出しても、Chrome はその上に見える
        self.assertEqual((w.order, w.active), (["a", "b", "K", "C"], "K"))
        w = self.use(self.KITTY, CHROME, win("b"), active="b")
        self.place(focus="browser")
        self.assertEqual((w.order, w.active), (["K", "b", "C"], "C"))

    def test_chrome_in_use_is_not_hidden(self):
        # 人が Chrome を触っている最中の置き直し: 最前面だけ外し、並びもデスクトップも変えない
        w = self.use(dict(self.KITTY, desktops=["d2"]), win("b"), dict(CHROME, keepAbove=True), active="C")
        self.place()
        self.assertEqual((w.order, w.active, w.get("C")["keepAbove"]), (["K", "b", "C"], "C", False))
        self.assertEqual(w.get("C")["desktops"], ["d1"])
        # 同じ Chrome のポップアップを触っているときも同じ
        w = self.use(self.KITTY, win("b"), CHROME, win("P", CLS, frameGeometry=dict(x=0, y=0, width=1, height=1)), active="P")
        self.place()
        self.assertEqual((w.order, w.active), (["K", "b", "C", "P"], "P"))

    def test_kitty_always_on_top_takes_chrome_with_it(self):
        # kitty 自身が「常に最前面」なら、Chrome も同じ層に入れないと、kitty の後ろに完全に隠れる
        pinned = dict(self.KITTY, keepAbove=True)
        for step in ("動いている", "新しい", "触っている"):
            with self.subTest(step):
                w = self.use(pinned, win("top", keepAbove=True), win("b"), *([] if step == "新しい" else [CHROME]),
                             active="C" if step == "触っている" else "b")
                self.open_() if step == "新しい" else self.place()
                self.assertTrue(w.get("C")["keepAbove"])
                self.assertEqual((w.order[:2], w.active), (["b", "K"], w.world["active"]))
                if step != "触っている":
                    self.assertEqual((w.order, w.active), (["b", "K", "C", "top"], "b"))
        self.assertEqual(self.err.getvalue(), "")
        # 外したあとに置き直すと、Chrome の分も外れる
        w = self.use(self.KITTY, win("b"), dict(CHROME, keepAbove=True), active="b")
        self.place()
        self.assertEqual((w.order, w.get("C")["keepAbove"]), (["K", "C", "b"], False))

    def test_pinned_but_minimized_or_bottom_kitty_does_not_lift_chrome(self):
        for kitty in ({"keepAbove": True, "minimized": True}, {"keepBelow": True}):
            with self.subTest(kitty):
                w = self.use(dict(self.KITTY, **kitty), win("a"), win("b"), CHROME, active="b")
                self.place()
                self.assertEqual([x for x in w.order if x != "K"], ["C", "a", "b"])
                self.assertFalse(w.get("C")["keepAbove"])

    def test_attention_mark_is_cleared_only_from_chrome(self):
        w = self.use(self.KITTY, win("a", demandsAttention=True), win("b"), dict(CHROME, demandsAttention=True), active="b")
        self.place()
        self.assertEqual((w.get("C")["demandsAttention"], w.get("a")["demandsAttention"]), (False, True))
        # 新しい窓が出たあと、起動を待つ間に付いた分も消す
        w = self.use(self.KITTY, win("a", demandsAttention=True), win("b"), active="b")
        self.b.place_quiet = lambda cls, bid, kid, rect, focus: rect  # 置くときに消した分と分ける
        self.open_(launch=lambda: self.w.add(CHROME, after=[{"demand": "C"}]))
        self.assertIn("demands C true", w.log)
        self.assertEqual((w.get("C")["demandsAttention"], w.get("a")["demandsAttention"]), (False, True))

    def test_popup_of_same_chrome_stays_above(self):
        w = self.use(self.KITTY, CHROME, win("P", CLS, frameGeometry=dict(x=0, y=0, width=1, height=1)), win("b"), active="b")
        self.place()
        self.assertEqual(w.order, ["K", "C", "P", "b"])

    def test_minimized_kitty_puts_chrome_under_everything(self):
        w = self.use(win("a"), dict(self.KITTY, minimized=True), win("b"), CHROME, active="a")
        self.place()
        self.assertEqual((w.order, w.active), (["C", "a", "K", "b"], "a"))
        self.assertTrue(w.get("K")["minimized"])

    def test_kitty_on_another_desktop(self):
        w = self.use(dict(self.KITTY, desktops=["d2"]), win("b"), CHROME, active="b")
        self.place()
        self.assertEqual((w.order, w.active, w.world["desktop"]), (["K", "C", "b"], "b", "d1"))
        self.assertEqual(w.get("C")["desktops"], ["d2"])

    def test_fullscreen_window_in_use_stays_above_after_it_loses_focus(self):
        # 使っている全画面の窓は上の層にいるが、入力先を離れるとふつうの層に戻る。そのとき Chrome が上に来ない
        w = self.use(self.KITTY, win("game", fullScreen=True), CHROME, win("b"), active="game")
        self.place()
        self.assertEqual((w.order[-1], w.active, self.err.getvalue()), ("game", "game", ""))
        w.world["active"] = "b"
        w.run()
        self.assertLess(w.order.index("C"), w.order.index("game"))

    def test_dialog_that_drags_its_parent_is_reported(self):
        # 親が kitty の下にあるダイアログは、上げると親ごと上がる。並びが戻せなかったことを 1 行で知らせる
        self.use(win("p"), self.KITTY, win("d", parent="p"), CHROME, active="d")
        self.place()
        self.assertEqual(len(self.err.getvalue().strip().splitlines()), 1)
        self.assertIn("並び", self.err.getvalue())
        self.assertNotIn("ダイアログ", self.err.getvalue())  # 原因は見ていないので、決めつけない

    def test_replacing_changes_only_the_rect(self):
        w = self.use(self.KITTY, win("b"), CHROME, active="b")
        seq = [(0, 0, 10, 500), (0, 0, 10, 500), (0, 0, 10, 10)]  # 1 度目は Chrome が大きさを戻した
        self.b.browser_rect = lambda bid: seq.pop(0) if seq else (0, 0, 10, 10)
        self.place()
        writes = [s for s in w.scripts if "frameGeometry = " in s]
        self.assertGreater(len(writes), 1)
        for s in writes[1:]:
            for word in ("raiseWindow", "activeWindow", "keepAbove", "desktops"):
                self.assertNotIn(word, s)

    def test_kitty_window_gone_does_not_touch_the_order(self):
        w = self.use(win("a"), CHROME, win("b"), active="b")
        self.b.place_quiet(CLS, "C", "K", (0, 0, 5, 5), "none")
        self.assertEqual((w.order, w.active), (["a", "C", "b"], "b"))

    def test_show_after_self_is_on_top_again(self):
        w = self.use(self.KITTY, CHROME, win("b"), active="b")
        self.place()
        self.place(move=True, mode="show", area="others", focus="none")
        self.assertEqual((w.order, w.active, w.get("C")["keepAbove"]), (["K", "b", "C"], "b", True))

    def test_login_wait_goes_back_quietly(self):
        # login wait が頼むときは最前面。頼む前が self なら、戻すときに最前面を付け直さない（入力先が Chrome なら隠さない）
        w = self.use(self.KITTY, win("b"), CHROME, active="b")
        st = self.place()
        prev = self.b.place_of(st)
        saved = {}
        self.b.save_state = lambda key, s: saved.update(s)
        self.b.load_state = lambda key: dict(saved)
        self.b.show_allowed = lambda env: (True, None, None)
        with contextlib.redirect_stderr(self.err):
            placed = self.b.show_login_window("role-a", st, {"id": "T", "front": True}, None)
            self.assertTrue(w.get("C")["keepAbove"])
            self.b.restore_place("role-a", st, prev, placed, None)
        self.assertEqual((w.order, w.active, w.get("C")["keepAbove"]), (["K", "C", "b"], "b", False))

    # ---------- 新しい窓 ----------
    def open_(self, pids=(), pages=True, launch=None, **given):
        """cmd_open を、偽の Chrome で動かす。launch は窓が出る瞬間に呼ぶ。"""
        b = self.b
        launch = launch or (lambda: self.w.add(CHROME))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        b.PROFILE_ROOT = b.STATE_DIR = Path(tmp.name)
        b.CHROME = ["chrome"]
        b.visible_url = lambda url: (url, None)
        b.running = lambda profile: (list(pids), 9222 if pids else None)
        b.wait_http = b.http_ok = lambda *a: True
        b.has_page = lambda port: pages
        b.update_ledger = lambda *a, **k: None
        b.time = types.SimpleNamespace(sleep=lambda s: None, time=time.time, strftime=time.strftime)

        def node(port, cmd, *a, check=True):
            if cmd == "goto" and not pages:
                launch()
            return types.SimpleNamespace(returncode=0, stdout="", stderr="")
        b.node = node
        args = argparse.Namespace(**dict(dict(url="http://x/", mode=None, ratio=None, over=None, focus=None, area=None,
                                              no_above=False), **given))
        b.subprocess = types.SimpleNamespace(Popen=lambda *a, **k: launch(), DEVNULL=subprocess.DEVNULL)
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(self.err):
            b.cmd_open(args, "role-a")

    def test_new_chrome_gives_the_focus_back(self):
        w = self.use(win("a"), self.KITTY, win("b"), win("c"), active="c")
        self.open_()
        self.assertEqual((w.order, w.active, w.watched, w.watching), (["a", "K", "C", "b", "c"], "c", 1, []))

    def test_new_chrome_with_a_lower_window_in_use(self):
        # 入力先の窓が一番上でないとき、戻すと前に上がるので、元の並びに直す
        w = self.use(win("a"), self.KITTY, win("b"), win("c"), active="a")
        self.open_()
        self.assertEqual((w.order, w.active), (["a", "K", "C", "b", "c"], "a"))

    def test_focus_returns_to_the_window_used_while_waiting(self):
        w = self.use(self.KITTY, win("b"), win("c"), active="c")
        self.open_(launch=lambda: self.w.add(CHROME, before=[{"activate": "b"}]))
        self.assertEqual((w.order, w.active), (["K", "C", "c", "b"], "b"))

    def test_new_window_that_did_not_take_focus(self):
        w = self.use(self.KITTY, win("b"), active="b")
        self.open_(launch=lambda: self.w.add(CHROME, focus=False))
        self.assertEqual((w.order, w.active), (["K", "C", "b"], "b"))
        self.assertFalse([x for x in w.log if x.startswith("activate")])

    def test_no_return_to_other_desktop_or_minimized(self):
        for bad in ({"desktops": ["d2"]}, {"minimized": True}):
            with self.subTest(bad):
                w = self.use(self.KITTY, win("b", **bad), active="b")
                self.open_()
                self.assertEqual((w.active, w.world["desktop"]), ("C", "d1"))
                self.assertNotIn("activate b", w.log)

    def test_other_windows_are_left_alone_by_the_watch(self):
        w = self.use(self.KITTY, win("b"), active="b")

        def launch():
            self.w.add(win("other"))
            self.w.add(CHROME)
        self.open_(launch=launch)
        self.assertEqual((w.order, w.active), (["K", "C", "b", "other"], "other"))

    def test_special_windows_of_chrome_are_left_alone(self):
        # 同じ Chrome でも、ふつうの窓でないもの（ポップアップなど）が出たときは、入力先も並びも触らない
        w = self.use(self.KITTY, win("b"), active="b")
        with contextlib.suppress(SystemExit):  # ふつうの窓が無いので open は止まる
            self.open_(launch=lambda: self.w.add(win("P", CLS, normalWindow=False)))
        self.assertEqual((w.order, w.active), (["K", "b", "P"], "P"))

    def test_watch_ends_by_itself(self):
        # SIGKILL などで外せなかった監視は、時間が来たら自分の名前で自分を外す
        w = self.use(self.KITTY, win("b"), active="b")
        self.open_(launch=lambda: self.w.add(CHROME, after=[{"expire": True}]))
        self.assertIn(f"timer {self.b.WATCH_MAX * 1000}", w.log)
        self.assertIn("dbus org.kde.KWin /Scripting org.kde.kwin.Scripting unloadScript tok", w.log)

    def test_kitty_on_other_desktop_or_minimized_with_new_chrome(self):
        w = self.use(dict(self.KITTY, desktops=["d2"]), win("b"), active="b")
        self.open_()
        self.assertEqual((w.order, w.active, w.world["desktop"], w.get("C")["desktops"]),
                         (["K", "C", "b"], "b", "d1", ["d2"]))
        w = self.use(dict(self.KITTY, minimized=True), win("b"), active="b")
        self.open_()
        self.assertEqual((w.order, w.active), (["C", "K", "b"], "b"))

    def test_running_chrome_without_tabs_is_watched(self):
        w = self.use(self.KITTY, win("b"), active="b")
        self.open_(pids=[5], pages=False)
        self.assertEqual((w.order, w.active, w.watched), (["K", "C", "b"], "b", 1))

    def test_running_chrome_with_tabs_is_not_watched(self):
        w = self.use(self.KITTY, win("b"), CHROME, active="b")
        self.open_(pids=[5])
        self.assertEqual((w.order, w.active, w.watched), (["K", "C", "b"], "b", 0))

    def test_show_is_not_watched(self):
        w = self.use(self.KITTY, win("b"), active="b")
        self.open_(mode="show")
        self.assertEqual((w.watched, w.get("C")["keepAbove"], w.active), (0, True, "K"))

    def test_failed_launch_ends_the_watch(self):
        w = self.use(self.KITTY, win("b"), active="b")

        def boom():
            raise OSError("no chrome")
        with self.assertRaises(SystemExit):
            self.open_(launch=boom)
        self.assertEqual((w.watched, w.watching), (1, []))
        with self.assertRaises(SystemExit):  # 窓が出てこないまま時間切れ
            self.open_(launch=lambda: None)
        self.assertEqual((w.watched, w.watching), (2, []))


class Script(unittest.TestCase):
    """Node が無くても見られること（スクリプトの文字と既定の値）。"""

    def test_show_script_is_unchanged(self):
        b = load_browser()
        got = []
        b.kwin = lambda js: (got.append(js), ["[1,2,3,4]"])[1]
        b.place_browser("c", "B", "K", (1, 2, 3, 4), "none")
        self.assertIn("b.keepAbove = true;", got[0])
        self.assertNotIn("stackingOrder", got[0])

    def test_default_focus_depends_on_mode(self):
        self.assertEqual(resolve_place_opts({}, {})["focus"], "none")
        self.assertEqual(resolve_place_opts({"mode": "show"}, {})["focus"], "kitty")
        self.assertEqual(resolve_place_opts({"focus": "kitty"}, {})["focus"], "kitty")

    def test_mac_does_not_watch(self):
        b = load_browser()
        b.is_mac = lambda: True
        b.kwin_watch = lambda *a, **k: self.fail("macOS で KWin を呼んだ")
        with b.keep_focus(CLS, None, {"mode": "self"}):
            pass


# 偽の KWin: 番号の衝突（COLLIDE）では run が別のスクリプトに届き、start で初めて動く。動くと本体の console.info の分を
# 偽の journal に足す（同じスクリプトは 1 度しか動かないのも本物と同じ）
FAKE_QDBUS = """#!/bin/sh
echo "$@" >> "$LOG"
ran() { [ -e "$LOG.ran" ] || { echo x >> "$LOG.ran"; sed -n 's/" + "//;s/^console.info("\\(.* END\\)");$/\\1/p' "$LOG.js" >> "$LOG.journal"; }; }
case "$3" in
  *loadScript) [ -n "$NOLOAD" ] && exit 1; rm -f "$LOG.ran"; cp "$4" "$LOG.js"; echo 5;;
  *Script.run) [ -n "$COLLIDE" ] || ran;;
  *Scripting.start) ran;;
esac
"""


class Watch(unittest.TestCase):
    """lib/kwin.py の kwin_watch: どう終わっても、張った監視を外す。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.log = self.dir / "log"
        self.q = self.dir / "qdbus"
        self.q.write_text(FAKE_QDBUS)
        self.q.chmod(0o755)
        (self.dir / "journalctl").write_text('#!/bin/sh\ncat "$LOG.journal" 2>/dev/null\n')
        (self.dir / "journalctl").chmod(0o755)
        self.env = {"PATH": f"{self.dir}:{os.environ['PATH']}", "CLAUDE_KITTY_QDBUS": str(self.q), "LOG": str(self.log), "XDG_RUNTIME_DIR": str(self.dir)}

    @contextlib.contextmanager
    def patched(self, **extra):
        self.err = io.StringIO()
        with mock.patch.dict(os.environ, dict(self.env, **extra)), mock.patch.object(K, "STATE_DIR", self.dir), \
                contextlib.redirect_stderr(self.err):
            yield

    def calls(self):
        return [line.split()[2].rsplit(".", 1)[-1] for line in self.log.read_text().splitlines()]

    ALL = ["loadScript", "run", "unloadScript"]

    def test_number_collision_is_started_by_scripting_start(self):
        with self.patched(COLLIDE="1"):
            t0 = time.monotonic()
            self.assertEqual(K.kwin('@@OUT@@"END");'), [])
            self.assertLess(time.monotonic() - t0, 1.0)
            self.assertEqual(self.calls(), ["loadScript", "run", "start", "unloadScript"])
            self.log.write_text("")
            with K.kwin_watch("X"):
                self.assertEqual(self.calls(), ["loadScript", "run", "start"])  # 張れてから先へ進む
            self.assertEqual(self.calls()[-1], "unloadScript")
            self.assertEqual(self.err.getvalue(), "")
        self.log.write_text("")
        with self.patched():
            with K.kwin_watch("X"):
                pass
        self.assertNotIn("start", self.calls())  # 衝突していなければ呼ばない

    def test_ignored_signal_stays_ignored(self):
        # nohup で起こしたもの（SIGHUP を無視）は、監視の間に SIGHUP が来ても止まらない
        code = (f"import sys, time; sys.path.insert(0, {str(ROOT / 'lib')!r}); import kwin\n"
                "with kwin.kwin_watch('X'):\n    print('in', flush=True); sys.stdin.readline()\nprint('out')\n")
        p = subprocess.Popen([sys.executable, "-c", code], env=dict(os.environ, **self.env), stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, preexec_fn=lambda: signal.signal(signal.SIGHUP, signal.SIG_IGN))
        self.assertEqual(p.stdout.readline(), b"in\n")
        p.send_signal(signal.SIGHUP)
        time.sleep(0.2)
        with contextlib.suppress(BrokenPipeError):
            p.stdin.write(b"\n")
            p.stdin.close()
        self.assertEqual((p.stdout.read(), p.wait(10)), (b"out\n", 0))
        p.stdout.close()
        self.assertEqual(self.calls(), self.ALL)

    def test_unloaded_after_success_and_exceptions(self):
        with self.patched():
            with K.kwin_watch("X(@@TOKEN@@);"):
                self.assertEqual(self.calls(), self.ALL[:2])
            self.assertEqual(self.calls(), self.ALL)
            token = self.log.read_text().split()[-1]
            self.assertIn(f'X("{token}");', Path(f"{self.log}.js").read_text())
            for exc in (SystemExit(1), RuntimeError("x"), KeyboardInterrupt()):
                self.log.write_text("")
                with self.assertRaises(type(exc)), K.kwin_watch("X"):
                    raise exc
                self.assertEqual(self.calls(), self.ALL)
        self.assertFalse(list(self.dir.glob("*.js.js")) + list(self.dir.glob("cb*.js")))  # 一時のファイルを残さない

    def test_cannot_load_goes_on_with_a_message(self):
        ran = []
        with self.patched(NOLOAD="1"):
            with K.kwin_watch("X"):
                ran.append(1)
        self.assertEqual((ran, self.calls()), ([1], ["loadScript", "unloadScript"]))
        self.assertIn("監視なしで続ける", self.err.getvalue())

    def test_unloaded_on_signals(self):
        code = (f"import sys, time; sys.path.insert(0, {str(ROOT / 'lib')!r}); import kwin\n"
                "with kwin.kwin_watch('X'):\n    print('in', flush=True); time.sleep(30)\n")
        for sig in (signal.SIGTERM, signal.SIGHUP):
            with self.subTest(sig):
                self.log.write_text("")
                p = subprocess.Popen([sys.executable, "-c", code], env=dict(os.environ, **self.env), stdout=subprocess.PIPE)
                self.assertEqual(p.stdout.readline(), b"in\n")
                p.send_signal(sig)
                self.assertEqual(p.wait(10), 128 + sig)
                p.stdout.close()
                self.assertEqual(self.calls(), self.ALL)

    def test_handlers_are_put_back(self):
        before = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGHUP)}
        with self.patched(), K.kwin_watch("X"):
            self.assertNotEqual(signal.getsignal(signal.SIGTERM), before[signal.SIGTERM])
        self.assertEqual({s: signal.getsignal(s) for s in before}, before)


class Isolated(unittest.TestCase):
    """差し替えが足りない試験でも、本物の KWin・kitty に届かない（tests/isolate.py）。"""

    def test_environment_points_nowhere(self):
        self.assertTrue(os.environ["DBUS_SESSION_BUS_ADDRESS"].startswith("unix:path=/nonexistent/"))
        self.assertFalse(os.path.exists(K.qdbus_path(os.environ)))
        self.assertNotIn("KITTY_LISTEN_ON", os.environ)
        self.assertEqual(load_browser().live_kitty_sockets(os.environ), [])  # 置き場を探しても本物は見つからない
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            K.kwin('@@OUT@@"END");')

    def test_every_test_file_is_isolated_first(self):
        # 直接動かした（tests/run.py を通さない）ときも効くように、どのファイルも最初に読む
        for f in [ROOT / "tests" / "run.py", *sorted((ROOT / "tests").glob("*_test.py"))]:
            first = next(line for line in f.read_text().splitlines() if line.startswith(("import ", "from ")))
            self.assertTrue(first.startswith("import isolate"), f.name)


if __name__ == "__main__":
    unittest.main()
