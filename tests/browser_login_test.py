#!/usr/bin/env python3
"""claude-browser login（ログイン画面の判定・人の前に出す・抜けるまで待つ・台帳）と、claude-state の名前つきの手の待ち。

本物の Chrome・Node・KWin・kitty・claude-state は動かさない（CDP の結果・窓の配置・待受中の印は差し替える）。
台帳は一時のフォルダにだけ書く（本物のプロファイルの置き場に触れない）。
"""
import argparse
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import signal
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
import login as L  # noqa: E402
from config import load_browser_config, load_login_hosts  # noqa: E402
from core import ledger_touch  # noqa: E402
from state import derive, manual_key, transition  # noqa: E402


def probe(pw=0, pw_new=0, user=0, visible="visible"):
    return {"pw": pw, "pwNew": pw_new, "user": user, "visible": visible}


def page(pid, url, p=None):
    return {"id": pid, "url": url, "probe": p if p is not None else probe()}


def load_browser():
    loader = importlib.machinery.SourceFileLoader("claude_browser_login", str(ROOT / "bin" / "claude-browser"))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader("claude_browser_login", loader))
    loader.exec_module(mod)
    return mod


class Classify(unittest.TestCase):
    def test_idp_host_without_fields(self):
        # ID を先に聞く画面・アカウントの選択でも（パスワード欄が無くても）ログイン画面
        ok, why = L.classify("https://accounts.google.com/v3/signin/identifier?continue=x", probe())
        self.assertTrue(ok)
        self.assertIn("accounts.google.com", why)
        self.assertTrue(L.classify("https://login.microsoftonline.com/common/oauth2/authorize", None)[0])

    def test_idp_subdomain_and_config_hosts(self):
        self.assertFalse(L.classify("https://sso.corp.example/app", probe())[0])
        self.assertTrue(L.classify("https://sso.corp.example/app", probe(), ["sso.corp.example"])[0])
        self.assertTrue(L.classify("https://a.sso.corp.example/", probe(), ["*.sso.corp.example"])[0])
        self.assertFalse(L.classify("https://notsso.corp.example/", probe(), ["sso.corp.example"])[0])  # 名前の途中は当てない

    def test_password_field(self):
        ok, why = L.classify("https://app.example.com/", probe(pw=1, user=1))
        self.assertTrue(ok)
        self.assertIn("パスワード", why)

    def test_password_change_is_not_login(self):
        # 設定画面のパスワード変更: 欄が 2 つ以上か new-password
        self.assertFalse(L.classify("https://app.example.com/settings/security", probe(pw=3))[0])
        self.assertFalse(L.classify("https://app.example.com/settings", probe(pw=1, pw_new=1))[0])
        self.assertFalse(L.classify("https://app.example.com/signup", probe(pw=2, pw_new=2, user=1))[0])

    def test_search_box_on_logged_in_page(self):
        # ログイン済みのページの隅の検索欄は数えない（probe の user に入らない）
        self.assertFalse(L.classify("https://app.example.com/dashboard", probe())[0])

    def test_login_path_needs_id_field(self):
        self.assertTrue(L.classify("https://app.example.com/users/sign_in", probe(user=1))[0])
        self.assertTrue(L.classify("https://app.example.com/login.php", probe(user=1))[0])
        # 説明のページ（/docs/sso）や、ログインの語のパスだけでは決めない
        ok, why = L.classify("https://docs.example.com/docs/sso", probe())
        self.assertFalse(ok)
        self.assertIn("/sso", why)
        self.assertFalse(L.classify("https://app.example.com/catalog", probe(user=1))[0])  # 語の無いパスの ID 欄

    def test_one_time_code_field(self):
        ok, why = L.classify("https://app.example.com/sessions/two-factor", {"pw": 0, "user": 0, "code": 1})
        self.assertTrue(ok)
        self.assertIn("2 段階認証", why)

    def test_former_idp_hosts_with_account_pages(self):
        # ログイン済みの管理画面が同じホストにあるものは、既定の IdP の一覧に入れない
        for url in ("https://appleid.apple.com/account/manage", "https://id.atlassian.com/manage-profile",
                    "https://login.yahoo.com/account/personalinfo"):
            self.assertFalse(L.classify(url, probe())[0], url)

    def test_not_http(self):
        for url in ("chrome://newtab/", "about:blank", "file:///x/login.html", "", None, "devtools://x"):
            self.assertFalse(L.classify(url, probe(pw=1))[0], url)

    def test_unreadable_probe(self):
        self.assertFalse(L.classify("https://app.example.com/", None)[0])
        self.assertFalse(L.classify("https://app.example.com/", {"pw": "1", "user": True})[0])  # 形の違う値は 0 に数える

    def test_path_only_for_login_tabs(self):
        d = L.describe(page("T1", "https://app.example.com/reset/tok123abc", probe()))
        self.assertIsNone(d["path"])

    def test_describe_hides_query(self):
        d = L.describe(page("T1", "https://app.example.com/login?token=secret#frag", probe(pw=1)))
        self.assertEqual((d["host"], d["path"], d["login"], d["front"]), ("app.example.com", "/login", True, True))
        self.assertNotIn("secret", json.dumps(d))


class Scan(unittest.TestCase):
    def test_zero_tabs(self):
        self.assertEqual(L.scan([]), [])
        self.assertIsNone(L.first_login(L.scan(None)))
        self.assertIn("タブ 0 個", L.check_line([]))

    def test_one_of_many(self):
        rs = L.scan([page("A1234567890", "https://app.example.com/"),
                     page("B1234567890", "https://app.example.com/login", probe(pw=1, visible="hidden")),
                     page("C", "chrome://newtab/")])
        hit = L.first_login(rs)
        self.assertEqual((hit["id"], hit["index"], hit["front"]), ("B1234567890", 1, False))
        line = L.check_line(rs)
        self.assertTrue(line.startswith("login: app.example.com/login（タブ 2/3、id B1234567"), line)
        self.assertNotIn("ほかに", line)

    def test_more_than_one(self):
        rs = L.scan([page("A", "https://accounts.google.com/"), page("B", "https://x.example/", probe(pw=1))])
        self.assertIn("ほかに 1 個", L.check_line(rs))


class Clock:
    def __init__(self):
        self.t = 0.0

    def now(self):
        return self.t

    def sleep(self, s):
        self.t += s


class Wait(unittest.TestCase):
    LOGIN = page("T", "https://app.example.com/login", probe(pw=1))

    def run_(self, polls, show=None, timeout=600, parent=None):
        seq = list(polls)
        clock = Clock()
        self.shown, self.lines = [], []

        def poll():
            return seq.pop(0) if len(seq) > 1 else seq[0]

        def show_(t):
            self.shown.append(t["host"])
            return True if show is None else show(t)
        return L.wait(poll, show_, clock.now, clock.sleep, timeout, parent_alive=parent or (lambda: True),
                      say=self.lines.append, interval=2)

    def test_not_running(self):
        self.assertEqual(self.run_([None]), (L.NOT_RUNNING, []))
        self.assertEqual(self.shown, [])

    def test_no_login_returns_at_once(self):
        self.assertEqual(self.run_([[page("A", "https://app.example.com/")]]), (L.NONE, []))
        self.assertEqual(self.shown, [])
        self.assertEqual(self.run_([[]]), (L.NONE, []))  # タブが 0 個

    def test_leaves_login(self):
        app = page("T", "https://app.example.com/home")
        code, hosts = self.run_([[self.LOGIN], [self.LOGIN], [app], [app]])
        self.assertEqual((code, hosts), (L.NONE, ["app.example.com"]))
        self.assertEqual(self.shown, ["app.example.com"])  # 頼んだのは 1 回
        self.assertTrue(self.lines[-1].startswith("done: app.example.com"))

    def test_idp_flow_records_both_hosts_and_asks_once(self):
        idp = page("T", "https://accounts.google.com/signin")
        app = page("T", "https://app.example.com/home")
        code, hosts = self.run_([[self.LOGIN], [idp], [idp], [app], [app]])
        self.assertEqual((code, hosts), (L.NONE, ["app.example.com", "accounts.google.com"]))
        self.assertEqual(self.shown, ["app.example.com"])

    def test_two_factor_page_without_known_fields_is_not_done(self):
        # パスワードのあとの 2 段階認証の画面（欄の名前で拾えない）: 同じホストでパスに語が残る間は抜けていない
        mfa = page("T", "https://app.example.com/sessions/two-factor")
        app = page("T", "https://app.example.com/home")
        code, hosts = self.run_([[self.LOGIN], [mfa], [mfa], [mfa], [app], [app]])
        self.assertEqual((code, hosts), (L.NONE, ["app.example.com"]))
        self.assertEqual(sum(1 for l in self.lines if l.startswith("done")), 1)

    def test_skip_is_not_counted(self):
        app = page("T", "https://app.example.com/")
        self.assertEqual(self.run_([[self.LOGIN], L.SKIP, L.SKIP, L.SKIP, [app], [app]])[0], L.NONE)

    def test_parent_checked_before_show(self):
        self.assertEqual(self.run_([[self.LOGIN]], parent=lambda: False)[0], L.ABORTED)
        self.assertEqual(self.shown, [])

    def test_redirect_blip_is_not_done(self):
        # ログイン画面でない、が 1 回だけ（リダイレクトの途中）なら、まだ抜けていない
        blank = page("T", "about:blank")
        app = page("T", "https://app.example.com/home")
        code, _ = self.run_([[self.LOGIN], [blank], [self.LOGIN], [app], [app]])
        self.assertEqual(code, L.NONE)
        self.assertEqual(sum(1 for l in self.lines if l.startswith("done")), 1)

    def test_chrome_gone_while_waiting(self):
        self.assertEqual(self.run_([[self.LOGIN], None, None]), (L.NOT_RUNNING, []))
        self.assertTrue(self.lines[-1].startswith("gone"))

    def test_one_missed_poll_is_not_gone(self):
        app = page("T", "https://app.example.com/")
        self.assertEqual(self.run_([[self.LOGIN], None, [app], [app]])[0], L.NONE)

    def test_timeout(self):
        code, hosts = self.run_([[self.LOGIN]], timeout=10)
        self.assertEqual((code, hosts), (L.TIMEOUT, []))
        self.assertEqual(self.shown, ["app.example.com"])
        self.assertTrue(self.lines[-1].startswith("timeout: app.example.com"))

    def test_guard_holds_show_until_allowed(self):
        # 出せない間（保護する窓が前面など）は頼まずに待ち、出せるようになったら 1 回だけ頼む
        answers = [False, False, True]
        app = page("T", "https://app.example.com/")
        code, _ = self.run_([[self.LOGIN], [self.LOGIN], [self.LOGIN], [app], [app]],
                            show=lambda t: answers.pop(0) if answers else True)
        self.assertEqual(code, L.NONE)
        self.assertEqual(len(self.shown), 3)  # False・False・True で止まる（以後は呼ばない）

    def test_never_allowed_times_out(self):
        code, _ = self.run_([[self.LOGIN]], show=lambda t: False, timeout=10)
        self.assertEqual(code, L.TIMEOUT)

    def test_tab_closed(self):
        code, hosts = self.run_([[self.LOGIN], [page("X", "https://app.example.com/")]])
        self.assertEqual((code, hosts), (L.CLOSED, []))

    def test_login_moves_to_popup(self):
        popup = page("P", "https://accounts.google.com/o/oauth2/auth")
        app = page("X", "https://app.example.com/")
        code, hosts = self.run_([[self.LOGIN], [popup, app], [app]])
        # ポップアップが自分で閉じた: ログインできたかは分からないので書かない
        self.assertEqual((code, hosts), (L.CLOSED, []))

    def test_parent_gone(self):
        self.assertEqual(self.run_([[self.LOGIN]], parent=lambda: False)[0], L.ABORTED)


class Ledger(unittest.TestCase):
    def test_logins_replace_same_host_and_keep_notes(self):
        led = ledger_touch({}, "role-a", "2026-01-01 10:00", note="github: passkey")
        led = ledger_touch(led, "role-a", "2026-01-02 10:00", logins=["app.example.com"])
        led = ledger_touch(led, "role-a", "2026-01-03 10:00", logins=["app.example.com", "accounts.google.com"])
        e = led["role-a"]
        self.assertEqual(e["logins"], {"app.example.com": "2026-01-03 10:00", "accounts.google.com": "2026-01-03 10:00"})
        self.assertEqual(e["notes"], ["2026-01-01 10:00 github: passkey"])

    def test_other_keys_untouched(self):
        other = {"role-b": {"created": "x", "notes": ["n"], "logins": {"h": "t"}}}
        led = ledger_touch(other, "role-a", "now", logins=["app.example.com"])
        self.assertEqual(led["role-b"], other["role-b"])

    def test_broken_shapes(self):
        for bad in (None, [], "x", {"role-a": "broken"}, {"role-a": {"logins": [1], "notes": "x"}}):
            led = ledger_touch(bad, "role-a", "now", logins=["h.example"], note="m")
            self.assertEqual(led["role-a"]["logins"], {"h.example": "now"}, repr(bad))
            self.assertEqual(led["role-a"]["notes"][-1], "now m")


class BrowserTmp(unittest.TestCase):
    def setUp(self):
        self.b = load_browser()
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.b.PROFILE_ROOT = self.root
        self.b.LEDGER = self.root / "ledger.json"
        self.b.STATE_DIR = self.root / "state"
        self.err = io.StringIO()

    def tearDown(self):
        self.tmp.cleanup()

    def ledger(self):
        return json.loads(self.b.LEDGER.read_text())


class UpdateLedger(BrowserTmp):
    def test_empty_then_second_time_same_host(self):
        self.b.update_ledger("role-a", logins=["app.example.com"])
        first = self.ledger()["role-a"]["logins"]
        self.b.update_ledger("role-a", logins=["app.example.com"])
        self.assertEqual(list(self.ledger()["role-a"]["logins"]), ["app.example.com"])
        self.assertEqual(set(first), {"app.example.com"})

    def test_broken_ledger_is_kept_aside(self):
        self.b.LEDGER.write_text("{broken")
        with contextlib.redirect_stderr(self.err):
            self.b.update_ledger("role-a", logins=["app.example.com"])
        self.assertEqual(list(self.ledger()), ["role-a"])
        kept = list(self.root.glob("ledger.broken-*.json"))
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0].read_text(), "{broken")
        self.assertIn("作り直す", self.err.getvalue())

    def test_unreadable_ledger_is_not_replaced(self):
        # 読めない（権限など）だけの台帳は、壊れたとみなして作り直さない
        self.b.LEDGER.write_text('{"role-b": {"notes": ["keep"]}}')
        real = Path.read_text

        def deny(p, *a, **k):
            if p == self.b.LEDGER:
                raise PermissionError("denied")
            return real(p, *a, **k)
        Path.read_text = deny
        try:
            with contextlib.redirect_stderr(self.err):
                self.b.update_ledger("role-a", logins=["h.example"])
        finally:
            Path.read_text = real
        self.assertEqual(self.ledger(), {"role-b": {"notes": ["keep"]}})
        self.assertEqual(list(self.root.glob("ledger.broken-*")), [])
        self.assertIn("更新できない", self.err.getvalue())

    def test_not_a_dict_is_broken(self):
        self.b.LEDGER.write_text("[1, 2]")
        with contextlib.redirect_stderr(self.err):
            self.b.update_ledger("role-a", logins=["h.example"])
        self.assertEqual(self.ledger()["role-a"]["logins"], {"h.example": self.ledger()["role-a"]["last_used"]})


class Cli(BrowserTmp):
    """cmd_login_check / cmd_login_wait（CDP・窓・印・台帳は差し替え）。"""

    def setUp(self):
        super().setUp()
        self.marks, self.fronts = [], []
        self.b.chrome_port = lambda key: 9222
        self.b.mark_waiting = lambda on, env=None: self.marks.append(on)
        self.b.bring_to_front = lambda key, st, target, coop: (self.fronts.append((target["id"], coop)), None)[1]
        self.b.show_allowed = lambda env: (True, None, None)
        self.b.caller_alive_check = lambda: (lambda: True)
        self.b.login_extra_hosts = lambda: []
        self.saved = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)}

    def tearDown(self):
        for s, h in self.saved.items():
            signal.signal(s, h)
        super().tearDown()

    def pages(self, *seq):
        seq = list(seq)
        self.b.login_pages = lambda port: seq.pop(0) if len(seq) > 1 else seq[0]

    def check(self, as_json=False):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = self.b.cmd_login_check(argparse.Namespace(json=as_json), "role-a")
        return code, out.getvalue()

    def wait(self, timeout=1.0):
        out = io.StringIO()
        clock = Clock()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(self.err):
            code = self.b.cmd_login_wait(argparse.Namespace(timeout=timeout), "role-a", now=clock.now, sleep=clock.sleep)
        return code, out.getvalue()

    def test_check_not_running(self):
        self.b.chrome_port = lambda key: None
        code, out = self.check()
        self.assertEqual(code, L.NOT_RUNNING)
        self.assertIn("動いていない", out)
        self.assertEqual(json.loads(self.check(True)[1]), {"key": "role-a", "running": False})

    def test_check_found_and_json(self):
        self.pages([page("A", "https://app.example.com/"), page("B", "https://app.example.com/login?x=1", probe(pw=1))])
        code, out = self.check()
        self.assertEqual(code, L.FOUND)
        self.assertEqual(len(out.strip().splitlines()), 1)
        code, out = self.check(True)
        got = json.loads(out)
        self.assertEqual((got["tabs"], got["login"]["host"], got["login"]["path"]), (2, "app.example.com", "/login"))
        self.assertNotIn("x=1", out)

    def test_check_none(self):
        self.pages([])
        self.assertEqual(self.check()[0], L.NONE)

    def test_wait_no_login_does_not_show_or_mark(self):
        self.pages([page("A", "https://app.example.com/")])
        code, out = self.wait()
        self.assertEqual((code, self.marks, self.fronts), (L.NONE, [], []))
        self.assertFalse(self.b.LEDGER.exists())

    def test_wait_full_flow(self):
        login = page("T", "https://app.example.com/login", probe(pw=1, visible="hidden"))
        app = page("T", "https://app.example.com/home")
        self.pages([login], [login], [app], [app])
        code, out = self.wait()
        self.assertEqual(code, L.NONE)
        self.assertEqual(self.fronts, [("T", None)])
        self.assertEqual(self.marks, [True, False])     # 待受中にして、抜けたら戻す
        asks = [l for l in out.splitlines() if l.startswith("ask:")]
        self.assertEqual(asks, ["ask: app.example.com にログインしてください"])
        self.assertEqual(list(self.ledger()["role-a"]["logins"]), ["app.example.com"])

    def test_wait_timeout_clears_mark_and_writes_nothing(self):
        self.pages([page("T", "https://app.example.com/login", probe(pw=1))])
        code, out = self.wait(timeout=0.05)
        self.assertEqual(code, L.TIMEOUT)
        self.assertEqual(self.marks, [True, False])
        self.assertFalse(self.b.LEDGER.exists())

    def test_wait_chrome_gone_clears_mark(self):
        ports = [9222, 9222]
        self.b.chrome_port = lambda key: ports.pop(0) if ports else None  # 最初の確認のあとで Chrome が消えた
        self.pages([page("T", "https://app.example.com/login", probe(pw=1))], None, None)
        self.assertEqual(self.wait()[0], L.NOT_RUNNING)
        self.assertEqual(self.marks, [True, False])

    def test_wait_unreadable_poll_with_chrome_alive_is_skipped(self):
        # Chrome は動いているが CDP で読めない回が続いても、消えたとは数えない
        app = page("T", "https://app.example.com/")
        self.pages([page("T", "https://app.example.com/login", probe(pw=1))], None, None, None, [app], [app])
        self.assertEqual(self.wait()[0], L.NONE)

    def test_wait_restores_previous_placement(self):
        # 「頼む前の置き方」は、wait を始めた時点でなく、頼んだ時点の state から取る
        states = [{"class": "c", "mode": "show", "area": "others", "over": None, "ratio": 1.0},
                  {"class": "c", "mode": "self", "area": "pane", "over": None, "ratio": 0.65}]
        self.b.load_state = lambda key: states.pop(0) if len(states) > 1 else states[0]
        self.b.bring_to_front = lambda key, st, target, coop: {"mode": "show"}
        got = []
        self.b.restore_place = lambda key, st, prev, placed, coop: got.append((prev, placed, coop))
        app = page("T", "https://app.example.com/")
        self.pages([page("T", "https://app.example.com/login", probe(pw=1))], [app], [app])
        self.wait()
        self.assertEqual(got, [({"mode": "self", "area": "pane", "over": None, "ratio": 0.65}, {"mode": "show"}, None)])

    def test_signal_handlers_restored_after_wait(self):
        before = signal.getsignal(signal.SIGTERM)
        app = page("T", "https://app.example.com/")
        self.pages([page("T", "https://app.example.com/login", probe(pw=1))], [app], [app])
        self.wait()
        self.assertIs(signal.getsignal(signal.SIGTERM), before)

    def test_check_running_but_unreadable_is_an_error(self):
        self.b.login_pages = lambda port: None
        with contextlib.redirect_stderr(self.err), self.assertRaises(SystemExit) as cm:
            self.check()
        self.assertEqual(cm.exception.code, 1)
        self.assertIn("CDP", self.err.getvalue())

    def test_wait_guarded_never_shows(self):
        self.b.show_allowed = lambda env: (False, "保護する窓（view.guard）が前面にある", None)
        self.pages([page("T", "https://app.example.com/login", probe(pw=1))])
        code, out = self.wait(timeout=0.05)
        self.assertEqual((code, self.marks, self.fronts), (L.TIMEOUT, [], []))
        held = [l for l in out.splitlines() if l.startswith("held:")]
        self.assertEqual(len(held), 1)  # 同じ理由は 1 回だけ。呼んだ AI が人に伝えられるよう stdout に
        self.assertIn("app.example.com", held[0])
        self.assertNotIn("ask:", out)

    def test_wait_coop_passes_guard_name(self):
        self.b.show_allowed = lambda env: (True, None, "game")
        app = page("T", "https://app.example.com/")
        self.pages([page("T", "https://app.example.com/login", probe(pw=1))], [app], [app])
        self.wait()
        self.assertEqual(self.fronts, [("T", "game")])

    def test_wait_aborted_by_signal(self):
        # シグナルの手当て（on_signal）は Aborted を投げる。2 回目の poll の最中に届いたことにする
        first = []

        def pages(port):
            if first:
                raise self.b.Aborted()
            first.append(1)
            return [page("T", "https://app.example.com/login", probe(pw=1))]
        self.b.login_pages = pages
        code, out = self.wait()
        self.assertEqual(code, L.ABORTED)
        self.assertEqual(self.marks, [True, False])
        self.assertIn("aborted", out)

    def test_wait_not_running(self):
        self.b.chrome_port = lambda key: None
        self.assertEqual(self.wait()[0], L.NOT_RUNNING)

    def test_bad_timeout(self):
        for bad in (0, -1, float("inf"), float("nan")):  # 時間切れの来ない値は受けない（背景に残り続けないため）
            with contextlib.redirect_stderr(self.err), self.assertRaises(SystemExit, msg=repr(bad)):
                self.b.cmd_login_wait(argparse.Namespace(timeout=bad), "role-a")


class BringToFront(BrowserTmp):
    def setUp(self):
        super().setUp()
        self.calls = []
        self.b.node = lambda port, *a, check=True: self.calls.append(("node", a))
        self.b.kwin_active_window = lambda: (self.calls.append(("active",)), "K1")[1]
        self.b.kwin_restore_active = lambda wid, cls: self.calls.append(("restore", wid, cls))
        self.b.ACTIVATE_SETTLE = 0
        self.b.prepare = lambda args, st, move=False: (self.calls.append(
            ("prepare", args.mode, args.area, args.focus, args.no_above, move)), ("opts",))[1]
        self.b.placement = lambda st, *prep: self.calls.append(("place",))
        self.b.save_state = lambda key, st: None
        self.b.is_mac = lambda: False
        self.b.own_window_id = lambda: 4

    def run_(self, front, coop=None):
        with contextlib.redirect_stderr(self.err):
            self.b.bring_to_front("role-a", {"port": 1}, {"id": "T", "front": front}, coop)
        return [c[0] for c in self.calls]

    def test_background_tab_is_activated_and_focus_restored(self):
        # 入力先は、タブを前に出した直後に（置く前に）、このプロファイルの Chrome に移っていたときだけ戻す
        self.assertEqual(self.run_(False), ["active", "node", "restore", "prepare", "place"])
        self.assertIn(("node", ("activate", "T")), self.calls)
        self.assertIn(("restore", "K1", "claude-browser-role-a"), self.calls)
        # 人に見せる置き方で、入力先は動かさない
        self.assertIn(("prepare", "show", "others", "none", False, True), self.calls)

    def test_front_tab_is_not_activated(self):
        self.assertEqual(self.run_(True), ["prepare", "place"])

    def test_coop_is_not_above(self):
        self.run_(True, coop="game")
        self.assertIn(("prepare", "show", "others", "none", True, True), self.calls)

    def test_outside_kitty_only_activates(self):
        self.b.own_window_id = lambda: None
        self.assertEqual(self.run_(False), ["active", "node", "restore"])

    def test_mac_warns_and_does_not_call_kwin(self):
        self.b.is_mac = lambda: True
        self.assertEqual(self.run_(False), ["node", "prepare", "place"])
        self.assertIn("macOS", self.err.getvalue())

    def test_placement_failure_does_not_stop(self):
        def fail(st, *prep):
            raise SystemExit(1)
        self.b.placement = fail
        self.run_(False)
        self.assertIn("置けなかった", self.err.getvalue())
        self.assertIn("restore", [c[0] for c in self.calls])

    PREV = {"mode": "self", "area": "pane", "over": None, "ratio": 0.65}
    PLACED = {"mode": "show", "area": "others", "over": None, "ratio": 1.0}

    def restore(self, coop=None, prev=None, placed="default"):
        with contextlib.redirect_stderr(self.err):
            self.b.restore_place("role-a", {"port": 1}, prev or self.PREV,
                                 self.PLACED if placed == "default" else placed, coop)

    def test_restore_place_uses_previous_options(self):
        self.b.load_state = lambda key: dict(self.PLACED)
        self.b.show_allowed = lambda env: (True, None, None)
        self.restore()
        self.assertIn(("prepare", "self", "pane", "none", False, True), self.calls)
        self.calls.clear()
        self.restore(prev={"mode": None})  # 前に置いたことが無ければ動かさない
        self.restore(placed=None)          # 頼んだときに置いていなければ動かさない
        self.assertEqual(self.calls, [])

    def test_restore_keeps_coop_not_above(self):
        # 共同作業で頼んだ（常に最前面にしなかった）なら、戻すときも最前面を付け直さない
        self.b.load_state = lambda key: dict(self.PLACED)
        self.b.show_allowed = lambda env: (True, None, "game")
        self.restore(coop="game")
        self.assertIn(("prepare", "self", "pane", "none", True, True), self.calls)

    def test_restore_rechecks_guard(self):
        self.b.load_state = lambda key: dict(self.PLACED)
        self.b.show_allowed = lambda env: (False, "保護する窓（view.guard）が前面にある", None)
        self.restore()
        self.assertEqual(self.calls, [])
        self.assertIn("戻さない", self.err.getvalue())

    def test_restore_skips_when_moved_meanwhile(self):
        # 待っている間に open・move で置き方が変えられていたら、戻さない（上書きしない）
        self.b.load_state = lambda key: {"mode": "self", "area": "pane", "over": "dev-b", "ratio": 0.65}
        self.b.show_allowed = lambda env: (True, None, None)
        self.restore()
        self.assertEqual(self.calls, [])
        self.assertIn("変えられた", self.err.getvalue())

    def test_bring_to_front_reports_placement(self):
        def place(st, *prep):
            st.update(mode="show", area="others", over=None, ratio=1.0)
        self.b.placement = place
        with contextlib.redirect_stderr(self.err):
            got = self.b.bring_to_front("role-a", {"port": 1}, {"id": "T", "front": True}, None)
        self.assertEqual(got, self.PLACED)
        self.b.own_window_id = lambda: None
        self.assertIsNone(self.b.bring_to_front("role-a", {"port": 1}, {"id": "T", "front": True}, None))

    def test_restore_script_only_takes_back_from_own_chrome(self):
        scripts = []
        self.b.kwin = lambda js: (scripts.append(js), [])[1]
        b = load_browser()
        b.kwin = self.b.kwin
        b.kwin_restore_active("K1", "claude-browser-role-a")
        self.assertIn('a.resourceClass === "claude-browser-role-a"', scripts[0])


class ShowAllowed(BrowserTmp):
    def fake(self, playing=False, coop=None, game_front=False, guarded=False):
        class S:
            pass
        s = S()
        s.playtesting = lambda env: (playing, "記録が無い" if playing else None, None, coop)
        s.game_in_front = lambda env, name: game_front
        s.is_guarded = lambda env: (guarded, "保護する窓（view.guard）が前面にある")
        self.b.show_rules = lambda: s

    def test_rules(self):
        self.fake()
        self.assertEqual(self.b.show_allowed({}), (True, None, None))
        self.fake(playing=True)
        self.assertFalse(self.b.show_allowed({})[0])
        self.fake(coop="game", game_front=True)
        self.assertEqual(self.b.show_allowed({})[:2], (False, "ゲームの窓が前面にある"))
        self.fake(coop="game")
        self.assertEqual(self.b.show_allowed({}), (True, None, "game"))
        self.fake(guarded=True)
        self.assertFalse(self.b.show_allowed({})[0])

    def test_real_show_module_has_the_rules(self):
        s = self.b.show_rules()
        for name in ("playtesting", "game_in_front", "is_guarded"):
            self.assertTrue(callable(getattr(s, name)), name)


class Command(unittest.TestCase):
    """bin/claude-browser login を本当に動かす（Chrome の無い一時のプロファイルの置き場。node・kitty・KWin まで行かない）。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "bin").mkdir()
        self.cfg = self.root / "config.json"
        self.cfg.write_text(json.dumps({"browser": {"command": ["/nonexistent-chrome"],
                                                    "profile_root": str(self.root / "profiles")}}))

    def tearDown(self):
        self.tmp.cleanup()

    def run_(self, *args):
        import subprocess
        env = {"PATH": str(self.root / "bin"), "HOME": str(self.root), "XDG_RUNTIME_DIR": str(self.root / "run"),
               "CLAUDE_KITTY_CONFIG": str(self.cfg)}
        return subprocess.run([sys.executable, str(ROOT / "bin" / "claude-browser"), "--key", "role-x", *args],
                              env=env, capture_output=True, text=True, timeout=20)

    def test_not_running(self):
        r = self.run_("login", "check")
        self.assertEqual(r.returncode, L.NOT_RUNNING, r.stderr)
        self.assertIn("動いていない", r.stdout)
        r = self.run_("login", "check", "--json")
        self.assertEqual((r.returncode, json.loads(r.stdout)["running"]), (L.NOT_RUNNING, False))
        r = self.run_("login", "wait", "--timeout", "1")
        self.assertEqual(r.returncode, L.NOT_RUNNING, r.stderr)
        self.assertFalse((self.root / "profiles" / "ledger.json").exists())

    def test_off(self):
        self.cfg.write_text(json.dumps({"browser": {"enabled": False}}))
        self.assertEqual(self.run_("login", "check").returncode, 3)

    def test_needs_subcommand(self):
        self.assertEqual(self.run_("login").returncode, 2)  # argparse の誤り


class ProbeScript(unittest.TestCase):
    def test_probe_reads_no_values_or_cookies(self):
        src = (ROOT / "lib" / "cdp.mjs").read_text()
        body = src.split("const LOGIN_PROBE = `", 1)[1].split("`;", 1)[0]
        for bad in (".value", "cookie", "localStorage", "sessionStorage", "credentials"):
            self.assertNotIn(bad, body)


class Config(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.p = Path(self.tmp.name) / "c.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_default_and_values(self):
        self.assertEqual(load_login_hosts({}, self.p), [])
        self.p.write_text(json.dumps({"browser": {"login_hosts": [" sso.corp.example "]}}))
        self.assertEqual(load_login_hosts({}, self.p), ["sso.corp.example"])
        self.p.write_text(json.dumps({"browser": {"login_hosts": None}}))
        self.assertEqual(load_login_hosts({}, self.p), [])

    def test_bad_shapes(self):
        for bad in ("sso.example", [""], [1], ["https://sso.example/login"], {}):
            self.p.write_text(json.dumps({"browser": {"login_hosts": bad}}))
            with self.assertRaises(ValueError, msg=repr(bad)):
                load_login_hosts({}, self.p)
            # 書き間違いで open・move（と claude-show）を止めない（login だけが知らせて、足したホストなしで続ける）
            self.assertTrue(load_browser_config({}, self.p)["enabled"])

    def test_browser_config_shape_unchanged(self):
        self.p.write_text(json.dumps({"browser": {"login_hosts": ["a.example"]}}))
        self.assertEqual(load_browser_config({}, self.p), {"enabled": True, "command": None, "profile_root": None})


class ManualTag(unittest.TestCase):
    """claude-state waiting --tag login（名前つきの手の待ち）。"""

    def test_set_and_clear_only_own_tag(self):
        rec = transition({"state": "working", "main": True}, "manual-waiting", {}, 1)
        rec = transition(rec, "manual-waiting", {"tag": "login"}, 2)
        self.assertEqual(set(rec["waits"]), {"manual", "manual:login"})
        rec = transition(rec, "manual-clear", {"tag": "login"}, 3)
        self.assertEqual(set(rec["waits"]), {"manual"})  # 担当が自分で付けた手の待ちは残る
        self.assertEqual(rec["state"], "waiting")

    def test_tagged_wait_makes_waiting_and_clears(self):
        rec = transition({"state": "idle", "seen": True}, "manual-waiting", {"tag": "login"}, 1)
        self.assertEqual((rec["state"], rec["reason"]), ("waiting", "manual"))
        rec = transition(rec, "manual-clear", {"tag": "login"}, 2)
        self.assertNotEqual(derive(rec), "waiting")

    def test_clear_when_absent_is_unchanged(self):
        self.assertIsNone(transition({"state": "idle", "seen": True}, "manual-clear", {"tag": "login"}, 1))

    def test_login_hold_survives_turns_and_human_input(self):
        # tag login は、ターンの規則（次のターンの終わりで外す）と人の入力では外れない。外すのは --clear だけ
        rec = transition({"state": "working", "main": True}, "manual-waiting", {"tag": "login"}, 1)
        steps = [("Stop", {}), ("UserPromptSubmit", {"prompt": "<cross-session-message from=\"x\">hi</cross-session-message>"}),
                 ("PreToolUse", {"tool_name": "Bash", "tool_input": {}}), ("Stop", {}),
                 ("UserPromptSubmit", {"prompt": "<task-notification>x</task-notification>"}), ("Stop", {}),
                 ("UserPromptSubmit", {"prompt": "hi"}), ("Stop", {}),
                 ("Notification", {"notification_type": "idle_prompt"})]
        for i, (ev, pl) in enumerate(steps):
            rec = transition(rec, ev, pl, 2 + i) or rec
            self.assertIn("manual:login", rec["waits"], ev)
            self.assertEqual(derive(rec), "waiting", ev)
        rec = transition(rec, "manual-clear", {"tag": "login"}, 50)
        self.assertNotIn("manual:login", rec["waits"])
        rec = transition(transition({"state": "idle", "seen": True}, "manual-waiting", {"tag": "login"}, 1),
                         "SessionStart", {"source": "clear"}, 2)
        self.assertEqual(rec["waits"], {})  # SessionStart の掃除で消える

    def test_untagged_manual_unchanged(self):
        rec = transition({"state": "working", "main": True}, "manual-waiting", {}, 1)
        rec = transition(rec, "Stop", {}, 2)
        rec = transition(rec, "UserPromptSubmit", {"prompt": "hi"}, 3)
        self.assertNotIn("manual", rec["waits"])  # 人が打てば外れる（今までどおり）

    def test_other_tags_follow_manual_rules(self):
        # login 以外の tag は、今までの手の待ちと同じ外れ方（次のターンで本体が動き始めたら外れる）
        rec = transition({"state": "working", "main": True}, "manual-waiting", {"tag": "other"}, 1)
        rec = transition(rec, "Stop", {}, 2)
        self.assertIsNone(transition(rec, "Notification", {"notification_type": "permission_prompt"}, 3))
        rec = transition(rec, "UserPromptSubmit", {"prompt": "<task-notification>x</task-notification>"}, 4)
        rec = transition(rec, "PreToolUse", {"tool_name": "Bash", "tool_input": {}}, 5)
        self.assertNotIn("manual:other", rec["waits"])

    def test_login_hold_does_not_hide_permission_wait(self):
        # 印が付いていても、許可の待ちは数える（印を外したあとも、許可を待っているペインが待受中のまま）
        rec = transition({"state": "working", "main": True}, "manual-waiting", {"tag": "login"}, 1)
        rec = transition(rec, "Notification", {"notification_type": "permission_prompt"}, 2)
        rec = transition(rec, "manual-clear", {"tag": "login"}, 3)
        self.assertEqual(derive(rec), "waiting")

    def test_cli_rejects_bad_tag(self):
        import subprocess
        r = subprocess.run([sys.executable, str(ROOT / "bin" / "claude-state"), "waiting", "--tag", "Bad/Tag"],
                           env={"PATH": "/usr/bin:/bin", "CLAUDE_KITTY_STATE": "off"}, capture_output=True, text=True,
                           timeout=20)
        self.assertEqual(r.returncode, 1)
        self.assertIn("tag", r.stderr)

    def test_tag_validation(self):
        self.assertEqual(manual_key(None), "manual")
        self.assertEqual(manual_key("login"), "manual:login")
        for bad in ("Login", "a/b", "x" * 33, 3):
            with self.assertRaises(ValueError):
                manual_key(bad)



class LoginFollowups(unittest.TestCase):
    """2 回目のレビューの指摘（Keycloak のような /auth/ のサイト・関係の無いサイトへの移動・パスの伏せ字）。"""

    def run_(self, polls, timeout=600):
        seq = list(polls)
        clock = Clock()
        self.lines = []
        code = L.wait(lambda: seq.pop(0) if len(seq) > 1 else seq[0], lambda t: True, clock.now, clock.sleep,
                      timeout, say=self.lines.append, interval=2)
        return code

    def test_auth_prefixed_app_is_done(self):
        # ログインのあとのページのパスにも /auth/ が残るサイトで、時間切れにしない
        kc = page("T", "https://kc.example.com/auth/realms/master/protocol/openid-connect/auth", probe(pw=1))
        console = page("T", "https://kc.example.com/auth/admin/master/console/")
        code, hosts = self.run_([[kc], [console], [console], [console]])
        self.assertEqual((code, hosts), (L.NONE, ["kc.example.com"]))

    def test_mfa_sticky_has_a_limit(self):
        # 2 段階認証の語がパスに残っても、欄の無い画面が 30 秒ほど続いたら抜けたとみなす
        login = page("T", "https://app.example.com/login", probe(pw=1))
        verify = page("T", "https://app.example.com/account/verify")
        seq = [[login]] + [[verify]] * 40
        polls = []

        def poll():
            polls.append(1)
            return seq.pop(0)
        clock = Clock()
        code, _ = L.wait(poll, lambda t: True, clock.now, clock.sleep, 600, interval=2)
        self.assertEqual(code, L.NONE)
        # 最初の 1 回 + 粘る STICKY_POLLS 回 + 抜けたと数える 2 回目まで（2 秒ごとで約 30 秒）
        self.assertEqual(len(polls), 1 + L.STICKY_POLLS + 1)

    def test_unrelated_site_is_left(self):
        login = page("T", "https://app.example.com/login", probe(pw=1))
        other = page("T", "https://news.other.org/")
        code, hosts = self.run_([[login], [other], [other]])
        self.assertEqual((code, hosts), (L.LEFT, []))
        self.assertTrue(self.lines[-1].startswith("left: "))

    def test_related_sites_are_done(self):
        login = page("T", "https://accounts.google.com/signin")
        mail = page("T", "https://mail.google.com/")
        self.assertEqual(self.run_([[login], [mail], [mail]])[0], L.NONE)  # 登録できるドメインの仲間
        # IdP から元のサイトへ戻る（元のサイトはログインのタブの戻る履歴か、ほかのタブにある）
        idp = dict(page("T", "https://corp.idp.example/login", probe(pw=1)), hist=["app.example.com"])
        app = page("T", "https://app.example.com/home")
        code, hosts = self.run_([[idp], [app], [app]])
        self.assertEqual((code, hosts), (L.NONE, ["corp.idp.example", "app.example.com"]))
        other_tab = page("O", "https://tool.example.net/")
        idp2 = page("T", "https://corp.idp.example/login", probe(pw=1))
        tool = page("T", "https://tool.example.net/x")
        self.assertEqual(self.run_([[idp2, other_tab], [tool, other_tab], [tool, other_tab]])[0], L.NONE)

    def test_site_of(self):
        self.assertEqual(L.site_of("a.b.example.com"), "example.com")
        self.assertEqual(L.site_of("www.example.co.jp"), "example.co.jp")
        self.assertEqual(L.site_of("localhost"), "localhost")

    def test_token_segments_are_masked(self):
        tok = "AbCdEf0123456789ghijKLMNop"
        d = L.describe(page("T", f"https://app.example.com/magic/{tok}/login", probe(pw=1)))
        self.assertEqual(d["path"], "/magic/…/login")
        line = L.check_line(L.scan([page("T", f"https://app.example.com/reset/{tok}", probe(pw=1))]))
        self.assertNotIn(tok, line)
        self.assertIn("/reset/…", line)
        # 数字を含まない長い語は伏せない
        self.assertEqual(L.masked_path("https://x.example/authentication-settings-pages"),
                         "/authentication-settings-pages")

    def test_masked_in_json(self):
        tok = "AbCdEf0123456789ghijKLMNop"
        rs = L.scan([page("T", f"https://app.example.com/login/{tok}", probe(pw=1))])
        self.assertNotIn(tok, json.dumps(rs))


class WaitControl(BrowserTmp):
    """呼んだ側の検知（祖先の claude）・同じプロファイルの 2 本目・柵の確認の間隔。"""

    def test_second_wait_is_busy(self):
        self.b.chrome_port = lambda key: 9222
        first = self.b.login_wait_lock("role-a")
        self.assertIsNotNone(first)
        try:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = self.b.cmd_login_wait(argparse.Namespace(timeout=1.0), "role-a")
            self.assertEqual(code, L.BUSY)
            self.assertTrue(out.getvalue().startswith("busy:"))
            self.assertIsNotNone(self.b.login_wait_lock("role-b"))  # ほかのプロファイルは別
        finally:
            first.close()
        again = self.b.login_wait_lock("role-a")
        self.assertIsNotNone(again)
        again.close()

    def test_caller_is_claude_ancestor(self):
        tree = {100: (50, ["bash", "-c", "x"]), 50: (10, ["node", "/opt/claude-code/cli.js"]), 10: (1, ["kitty"])}
        alive = {"claude": True}

        def argv(pid):
            if pid == 50 and not alive["claude"]:
                return None
            return tree.get(pid, (None, None))[1]
        self.b.proc = type("P", (), {"argv": staticmethod(argv), "ppid": staticmethod(lambda pid: tree[pid][0])})
        real = self.b.os.getppid
        self.b.os.getppid = lambda: 100
        try:
            self.assertEqual(self.b.claude_ancestor(), (50, ["node", "/opt/claude-code/cli.js"]))
            check = self.b.caller_alive_check()
            self.assertTrue(check())
            alive["claude"] = False  # 直接の親のシェルが残っていても、claude が終わったら止まる
            self.assertFalse(check())
        finally:
            self.b.os.getppid = real

    def test_caller_falls_back_to_parent(self):
        tree = {100: (10, ["bash"]), 10: (1, ["sh"])}
        self.b.proc = type("P", (), {"argv": staticmethod(lambda pid: tree.get(pid, (None, None))[1]),
                                     "ppid": staticmethod(lambda pid: tree[pid][0])})
        pp = [100]
        real = self.b.os.getppid
        self.b.os.getppid = lambda: pp[0]
        try:
            self.assertIsNone(self.b.claude_ancestor())
            check = self.b.caller_alive_check()
            self.assertTrue(check())
            pp[0] = 1  # 親が替わった
            self.assertFalse(check())
        finally:
            self.b.os.getppid = real

    def test_guard_rechecked_at_intervals(self):
        self.b.chrome_port = lambda key: 9222
        self.b.caller_alive_check = lambda: (lambda: True)
        self.b.mark_waiting = lambda on, env=None: None
        calls = []
        self.b.show_allowed = lambda env: (calls.append(1), (False, "保護する窓（view.guard）が前面にある", None))[1]
        self.b.login_pages = lambda port: [page("T", "https://app.example.com/login", probe(pw=1))]
        clock = Clock()
        saved = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)}
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                code = self.b.cmd_login_wait(argparse.Namespace(timeout=2.0), "role-a", now=clock.now, sleep=clock.sleep)
        finally:
            for s, h in saved.items():
                signal.signal(s, h)
        self.assertEqual(code, L.TIMEOUT)
        # 120 秒の間、タブは 2 秒ごと（約 60 回）見るが、柵の確認は 20 秒ごと（7 回ほど）
        self.assertLessEqual(len(calls), 8)
        self.assertGreaterEqual(len(calls), 5)


class StateCliTag(unittest.TestCase):
    """mark_waiting の argv を、本物の claude-state（偽の置き場・偽の kitten）に通す。"""

    SID = "sess-login-1"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        kitten = self.d / "kitten"
        kitten.write_text("#!/bin/sh\nexit 0\n")
        kitten.chmod(0o755)
        self.cfg = self.d / "c.json"
        self.cfg.write_text("{}")
        self.env = {"PATH": "/usr/bin:/bin", "HOME": str(self.d), "XDG_RUNTIME_DIR": str(self.d / "run"),
                    "XDG_STATE_HOME": str(self.d / "state"), "CLAUDE_KITTY_CONFIG": str(self.cfg),
                    "CLAUDE_KITTY_KITTEN": str(kitten), "KITTY_WINDOW_ID": "7",
                    "KITTY_LISTEN_ON": "unix:/fake/kitty-1", "CLAUDE_CODE_SESSION_ID": self.SID,
                    "CLAUDE_STATE_SKIP_NESTED_CHECK": "1"}
        from kstate import state_dir
        self.sdir = state_dir(self.env)
        self.b = load_browser()

    def tearDown(self):
        self.tmp.cleanup()

    def record(self, sid=None):
        from kstate import load, state_file
        return load(state_file(self.sdir, sid or self.SID))

    def put(self, sid, updated, state="working"):
        from kstate import save, state_file
        save(state_file(self.sdir, sid), {"session_id": sid, "state": state, "window": 7,
                                          "socket": "unix:/fake/kitty-1", "updated": updated, "main": True,
                                          "waits": {}, "agents": {}, "seen": False, "role": "dev-a"})

    def test_mark_and_clear_through_real_claude_state(self):
        self.put(self.SID, 1)
        self.b.mark_waiting(True, env=self.env)
        rec = self.record()
        self.assertEqual(rec["state"], "waiting")
        self.assertTrue(rec["waits"]["manual:login"]["hold"])
        self.b.mark_waiting(False, env=self.env)
        self.assertNotIn("manual:login", self.record()["waits"])

    def test_no_record_is_not_created(self):
        self.b.mark_waiting(True, env=self.env)
        self.assertIsNone(self.record())

    def test_other_session_in_pane_is_untouched(self):
        # /clear や起こし直しのあと: ペインのいまのセッションは別。その記録にも、古い記録にも触れない
        self.put(self.SID, 1)
        self.put("sess-new", 5)
        self.b.mark_waiting(True, env=self.env)
        self.assertEqual(self.record()["waits"], {})
        self.assertEqual(self.record("sess-new")["waits"], {})
        self.assertIsNotNone(self.record())  # 古い記録も消さない


if __name__ == "__main__":
    unittest.main()
