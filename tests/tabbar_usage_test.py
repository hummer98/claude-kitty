#!/usr/bin/env python3
"""アカウントごとの使用量（lib/tabusage.py）と kitty のタブバーの皮（kitty/tab_bar.py）の単体テスト。

一時の HOME・XDG_STATE_HOME・設定ファイルだけを使う。accountUuid は作りもの。
"""
import isolate  # noqa: F401  本物の KWin・kitty に届かないように、ほかより先に
import importlib.machinery
import importlib.util
import json
from datetime import datetime, timezone
import random
import os
import py_compile
import subprocess
import sys
import tempfile
from unittest import mock
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
import statusline as SL  # noqa: E402
import tabusage as TU  # noqa: E402
from config import DEFAULT_STATUSLINE, load_statusline_config  # noqa: E402

BIN = ROOT / "bin" / "claude-statusline"
TAB_BAR = ROOT / "kitty" / "tab_bar.py"
NOW = 1_800_000_000
UA = "0a0a0a0a-1111-4111-8111-000000000001"  # 作りもの
UB = "0b0b0b0b-2222-4222-8222-000000000002"
ORG = "0c0c0c0c-3333-4333-8333-000000000003"  # 組織の ID（アカウントの ID と別。記録に写らないことを見る）
UC2 = "0d0d0d0d-4444-4444-8444-000000000004"
UD = "0e0e0e0e-5555-4555-8555-000000000005"
FIVE = 5 * 3600
LEFT = 2 * 86400 + 4 * 3600 + 59  # 「2d4h」


def conf(**kw):
    c = json.loads(json.dumps(DEFAULT_STATUSLINE))
    c.update(kw)
    return c


def limits(seven=None, seven_reset=None, five=None, five_reset=None, transcript=None):
    rl = {}
    if seven is not None:
        rl["seven_day"] = {"used_percentage": seven, "resets_at": seven_reset}
    if five is not None:
        rl["five_hour"] = {"used_percentage": five, "resets_at": five_reset}
    d = {"session_name": "x", "rate_limits": rl}
    if transcript:
        d["transcript_path"] = str(transcript)
    return d


def iso(t):
    return datetime.fromtimestamp(t, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def response(t, **over):
    """API の応答の行（実物の形: type assistant・timestamp は UTC の ISO 8601・message に model と usage）。"""
    rec = {"type": "assistant", "isSidechain": False, "timestamp": iso(t),
           "message": {"model": "claude-test", "usage": {"input_tokens": 1}}}
    rec.update(over)
    return rec


def doc(current, *entries):
    """entries: (uuid, % か None, 戻る時刻)。"""
    d = TU.empty_doc(NOW)
    d["current"] = current
    for u, pct, reset in entries:
        d["order"].append(u)
        d["accounts"][u] = {} if pct is None else {"seven_day": pct, "seven_day_resets_at": reset, "written_at": NOW}
    return d


class Env(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.home = self.d / "home"
        self.home.mkdir()
        self.cfg = self.d / "config.json"
        self.env = {"HOME": str(self.home), "CLAUDE_KITTY_CONFIG": str(self.cfg), "XDG_STATE_HOME": str(self.d / "state"),
                    "XDG_RUNTIME_DIR": str(self.d / "run"), "KITTY_CONFIG_DIRECTORY": str(self.d / "nokitty"),
                    "PATH": os.environ.get("PATH", "/usr/bin:/bin")}
        self.path = self.d / "state" / "claude-kitty" / "usage-accounts.json"
        self.usage = self.d / "state" / "claude-kitty" / "usage.json"

    def tearDown(self):
        self.tmp.cleanup()

    def login(self, uuid, where=None, extra=None):
        """.claude.json に作りもののアカウントを書く（メール・氏名も入れて、記録に写らないことを見る）。"""
        oa = {"accountUuid": uuid, "emailAddress": "someone@example.invalid", "displayName": "Someone",
              "organizationName": "Example Org", "organizationUuid": ORG}
        oa.update(extra or {})
        (where or self.home).mkdir(parents=True, exist_ok=True)
        (where or self.home).joinpath(".claude.json").write_text(json.dumps({"numStartups": 3, "oauthAccount": oa}))

    def read(self):
        return json.loads(self.path.read_text())

    def transcript(self, name, *owners, at=None, touched=None):
        """会話の記録（jsonl）。owners の順に session-owner の行を書く（読まないことを見るため）。最後の応答の時刻は at
        （既定はずっと後 = now で切られる）。ファイルの更新時刻は touched（既定 at。応答なしの更新を作るため）。"""
        p = self.d / f"{name}.jsonl"
        t = NOW + 10 ** 6 if at is None else at
        with open(p, "w") as f:
            for u in owners:
                f.write(json.dumps({"type": "session-owner", "accountUuid": u, "organizationUuid": ORG,
                                    "sessionId": "s-1"}) + "\n")
            f.write(json.dumps(response(t)) + "\n")
            f.write(json.dumps({"type": "last-prompt"}) + "\n")
        tt = t if touched is None else touched
        os.utime(p, (tt, tt))
        return p

    def write(self, data, now=NOW, env=None, c=None):
        return TU.write_accounts(data, env or self.env, now, c or conf())


class Record(Env):
    def test_two_accounts_alternate_without_overwriting(self):
        self.login(UA)
        self.assertEqual(self.write(limits(41.2, NOW + LEFT, 3, NOW + 600)), self.path)
        self.login(UB)
        self.write(limits(90, NOW + 5 * 86400), now=NOW + 100)
        got = self.read()
        self.assertEqual(got["current"], UB)
        self.assertEqual(got["order"], [UA, UB])
        self.assertEqual(got["accounts"][UA], {"seven_day": 41.2, "seven_day_resets_at": NOW + LEFT, "five_hour": 3,
                                               "five_hour_resets_at": NOW + 600, "written_at": NOW})
        self.assertEqual(got["accounts"][UB], {"seven_day": 90, "seven_day_resets_at": NOW + 5 * 86400, "written_at": NOW + 100})
        # A に戻る: A の値を更新し、B は残す。並び（order）は変わらない
        self.login(UA)
        self.write(limits(45, NOW + LEFT), now=NOW + 200)
        got = self.read()
        self.assertEqual((got["current"], got["order"]), (UA, [UA, UB]))
        self.assertEqual(got["accounts"][UA]["seven_day"], 45)
        self.assertEqual(got["accounts"][UB]["seven_day"], 90)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_no_personal_info_in_file(self):
        # 止める設定: @ より前も入らない
        self.login(UA)
        off = conf(account_email_labels=False)
        self.write(limits(10, NOW + LEFT), c=off)
        self.write(limits(11, NOW + LEFT, transcript=self.transcript("t", UA)), now=NOW + 100, c=off)
        text = self.path.read_text()
        for s in ("someone", "example.invalid", "Someone", "Example Org", "email", "displayName", ORG, "0c0c", "s-1"):
            self.assertNotIn(s, text)
        # 有効（既定）: @ より前だけが入り、@ より後ろ・氏名・組織・アドレスの欄の名前は入らない
        self.path.unlink()
        self.write(limits(10, NOW + LEFT))
        self.write(limits(11, NOW + LEFT, transcript=self.transcript("t", UA)), now=NOW + 200)
        text = self.path.read_text()
        self.assertEqual(self.read()["email_local"], {UA: "someone"})
        for s in ("@", "example.invalid", "invalid", "Someone", "Example Org", "emailAddress", "displayName", ORG, "0c0c", "s-1"):
            self.assertNotIn(s, text)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_unknown_account_writes_nothing(self):
        cases = {
            "no file": None,
            "broken": "{broken",
            "not object": "[1]",
            "api key (no oauthAccount)": json.dumps({"numStartups": 1}),
            "oauthAccount null": json.dumps({"oauthAccount": None}),
            "no uuid": json.dumps({"oauthAccount": {"emailAddress": "someone@example.invalid"}}),
            "bad uuid": json.dumps({"oauthAccount": {"accountUuid": "../../x"}}),
            "uuid not str": json.dumps({"oauthAccount": {"accountUuid": 12}}),
        }
        owned = self.transcript("owned", UA)
        for name, content in cases.items():
            with self.subTest(name=name):
                f = self.home / ".claude.json"
                if content is None:
                    f.unlink(missing_ok=True)
                else:
                    f.write_text(content)
                self.assertIsNone(TU.account_uuid(self.env))
                self.assertIsNone(self.write(limits(10, NOW + LEFT)))
                self.assertIsNone(self.write(limits(10, NOW + LEFT, transcript=owned)))  # 会話の記録の session-owner は読まない
                self.assertFalse(self.path.exists())

    def test_claude_config_dir_is_read_and_file_is_shared(self):
        acc = self.d / "acc"
        self.login(UB, where=acc)
        self.login(UA)
        env = dict(self.env, CLAUDE_CONFIG_DIR=str(acc))
        self.assertEqual(TU.account_uuid(env), UB)
        self.assertEqual(TU.accounts_path(env, conf()), self.path)  # 置き場は CLAUDE_CONFIG_DIR で分けない
        self.write(limits(20, NOW + LEFT), env=env)
        self.assertEqual(self.read()["current"], UB)

    def test_securestorage_dir_is_read_first(self):
        proj, sec = self.d / "proj", self.d / "sec"
        self.login(UA, where=proj)  # プロジェクト側には前のアカウントが残っている
        self.login(UB, where=sec)
        env = dict(self.env, CLAUDE_CONFIG_DIR=str(proj), CLAUDE_SECURESTORAGE_CONFIG_DIR=str(sec))
        self.assertEqual(TU.account_uuid(env), UB)
        self.write(limits(20, NOW + LEFT), env=env)
        self.assertEqual(self.read()["current"], UB)

    def test_securestorage_dir_without_uuid_falls_back(self):
        proj, sec = self.d / "proj", self.d / "sec"
        self.login(UA, where=proj)
        for name, content in {"no dir": None, "no file": "", "no uuid": json.dumps({"numStartups": 1}),
                              "bad uuid": json.dumps({"oauthAccount": {"accountUuid": "../../x"}})}.items():
            with self.subTest(name=name):
                if content is not None:
                    sec.mkdir(exist_ok=True)
                    f = sec / ".claude.json"
                    if content:
                        f.write_text(content)
                    else:
                        f.unlink(missing_ok=True)
                env = dict(self.env, CLAUDE_CONFIG_DIR=str(proj), CLAUDE_SECURESTORAGE_CONFIG_DIR=str(sec))
                self.assertEqual(TU.account_uuid(env), UA)

    def test_securestorage_edge_cases(self):
        proj, sec = self.d / "proj", self.d / "sec"
        self.login(UA, where=proj)
        self.login(UB, where=sec)
        env = dict(self.env, CLAUDE_CONFIG_DIR=str(proj), CLAUDE_SECURESTORAGE_CONFIG_DIR="")
        self.assertEqual(TU.account_uuid(env), UA)  # 空文字は無いのと同じ
        (sec / ".claude.json").write_text("{broken")
        env = dict(self.env, CLAUDE_CONFIG_DIR=str(proj), CLAUDE_SECURESTORAGE_CONFIG_DIR=str(sec))
        self.assertEqual(TU.account_uuid(env), UA)  # 壊れていれば今までどおり
        self.login(UB, where=sec)
        self.login(UA)  # HOME 側
        env = {k: v for k, v in self.env.items() if k != "CLAUDE_CONFIG_DIR"}
        env["CLAUDE_SECURESTORAGE_CONFIG_DIR"] = str(sec)
        self.assertEqual(TU.account_uuid(env), UB)  # CLAUDE_CONFIG_DIR が無くても変数の先を先に読む
        del env["CLAUDE_SECURESTORAGE_CONFIG_DIR"]
        self.assertEqual(TU.account_uuid(env), UA)

    def test_concurrent_sessions_on_two_logins_freeze_values(self):
        """いまの動きを固定する: 違うアカウントにログインしたセッションが交互に書くと、current が行き来し、
        書くたびに switched_at が進むので、切り替えの前の応答として両方とも採られなくなる（docs の「向きません」）。"""
        reset = NOW + 5 * 86400

        def rec(p):
            return TU.usage_record(limits(p, reset))
        doc = None
        for i, (u, p) in enumerate([(UA, 5), (UB, 20), (UA, 6), (UB, 21), (UA, 7)]):
            now = NOW + i * 100
            doc = TU.update_accounts(doc, u, rec(p), now, None if i == 0 else now - 50)
            self.assertEqual((doc["current"], doc["switched_at"]), (u, now))
        self.assertEqual(doc["accounts"][UA]["seven_day"], 5)
        self.assertIsNone(doc["accounts"][UB].get("seven_day"))

    def test_uuid_is_lowercased(self):
        self.login(UA.upper())
        self.assertEqual(TU.account_uuid(self.env), UA)

    def test_no_rate_limits_still_marks_current(self):
        self.login(UA)
        self.write(limits(30, NOW + LEFT))
        self.login(UB)
        self.write({"session_name": "x"}, now=NOW + 10)  # 切り替えた直後で、まだ応答が無い
        got = self.read()
        self.assertEqual(got["current"], UB)
        self.assertEqual(got["accounts"][UB], {})
        self.assertEqual(got["accounts"][UA]["seven_day"], 30)

    def test_old_session_of_other_owner_counts_for_current(self):
        """実物の形: いまは B。A で起動した古いセッションも、B の資格情報で動いて B の値を送る → B の欄にだけ入る。"""
        self.login(UA)
        self.write(limits(30, NOW + LEFT, transcript=self.transcript("a0", UA)), now=NOW)
        self.login(UB)
        self.write({"session_name": "x"}, now=NOW + 10)  # 切り替えに気づく
        ta = self.transcript("a", UA, at=NOW + 50)  # 記録の持ち主の行は A のまま、切り替えのあとに応答
        self.write(limits(7, NOW + 7 * 86400, transcript=ta), now=NOW + 60)
        got = self.read()
        self.assertEqual(got["accounts"][UB]["seven_day"], 7)
        self.assertEqual(got["accounts"][UA], {"seven_day": 30, "seven_day_resets_at": NOW + LEFT,
                                               "seven_day_as_of": NOW, "written_at": NOW})

    def test_stale_session_with_known_other_window_is_dropped(self):
        """(a) 切り替えのあと、止まっていたセッションが A の値を送る: A の記録に、まだ戻っていない同じ窓・同じ % があれば採らない。"""
        self.login(UA)
        self.write(limits(30, NOW + LEFT, 12, NOW + 3600, transcript=self.transcript("a0", UA)), now=NOW)
        self.login(UB)
        self.write({"session_name": "x"}, now=NOW + 10)
        fresh = self.transcript("s", at=NOW + 100)  # 更新時刻では弾けない（入力の直後など）
        self.write(limits(30, NOW + LEFT + 600, 12.04, NOW + 3700, transcript=fresh), now=NOW + 110)
        self.assertEqual(self.read()["accounts"][UB], {})
        self.assertEqual(self.read()["accounts"][UA]["seven_day"], 30)
        # B 自身の窓（A と 1 時間以上ずれる）は採る。戻る時刻の分からない窓は比べられないので採る
        self.write(limits(5, NOW + 6 * 86400, transcript=fresh), now=NOW + 120)
        self.assertEqual(self.read()["accounts"][UB]["seven_day"], 5)
        self.assertEqual(TU.drop_others_windows({"five_hour": 9}, self.read(), UB, NOW + 120), {"five_hour": 9})

    def test_overlapping_window_of_other_account_is_taken_when_percent_differs(self):
        """(a) 再現の形: A の 5 時間の窓を使い切り（100%）、30 分後に B に移る → 窓が 1 時間以内で重なるが、B の 7% は採る。"""
        self.login(UA)
        self.write(limits(60, NOW + LEFT, 100, NOW + FIVE, transcript=self.transcript("a0", UA)), now=NOW)
        self.login(UB)
        self.write({"session_name": "x"}, now=NOW + 1800)
        fresh = self.transcript("b", at=NOW + 1850)
        self.write(limits(20, NOW + 6 * 86400, 7, NOW + 1800 + FIVE, transcript=fresh), now=NOW + 1860)
        self.assertEqual(self.read()["accounts"][UB]["five_hour"], 7)
        # A の窓が戻る前も後も、B の値は続けて入る
        for at, pct in ((NOW + 3000, 9), (NOW + 3 * 3600, 30), (NOW + FIVE + 60, 31)):
            with self.subTest(at=at):
                self.write(limits(20, NOW + 6 * 86400, pct, NOW + 1800 + FIVE, transcript=fresh), now=at)
                self.assertEqual(self.read()["accounts"][UB]["five_hour"], pct)
        self.assertEqual(self.read()["accounts"][UA]["five_hour"], 100)

    def test_same_percent_in_same_window_is_dropped_until_it_changes(self):
        """(a) の限界: B が A の記録と同じ % になると、% が変わるまで採らない。A の窓が戻ったあとは比べない。"""
        d = doc(UB, (UA, None, None))
        d["accounts"][UA] = {"five_hour": 100, "five_hour_resets_at": NOW + FIVE}
        rec = {"five_hour": 100, "five_hour_resets_at": NOW + 1800 + FIVE}  # 差 30 分 = 同じ窓
        self.assertIsNone(TU.drop_others_windows(rec, d, UB, NOW + 3000))
        self.assertEqual(TU.drop_others_windows(dict(rec, five_hour=99.9), d, UB, NOW + 3000)["five_hour"], 99.9)
        # A の窓の戻る時刻ちょうどまでは比べ、過ぎたら比べない
        self.assertIsNone(TU.drop_others_windows(rec, d, UB, NOW + FIVE))
        self.assertEqual(TU.drop_others_windows(rec, d, UB, NOW + FIVE + 1), rec)
        # % が読めなければ、今までどおり捨てる側（入ってきた側・記録の側のどちらでも）
        self.assertIsNone(TU.drop_others_windows(dict(rec, five_hour=None), d, UB, NOW + 3000))
        d["accounts"][UA]["five_hour"] = None
        self.assertIsNone(TU.drop_others_windows(dict(rec, five_hour=3), d, UB, NOW + 3000))
        # 自分の記録とは比べない
        d["accounts"][UB] = {"five_hour": 100, "five_hour_resets_at": NOW + FIVE}
        del d["accounts"][UA]
        self.assertEqual(TU.drop_others_windows(rec, d, UB, NOW + 3000), rec)

    def test_latest_response_wins_real_sessions(self):
        """実物の形（2026-12-13）: いまは B。各セッションは最後の応答のときの値を送る。どの順で何周流しても、
        B の欄は、いちばん新しく応答したセッションの窓の最大（8%・B の窓）に落ち着き、A の窓の値（95・68・2）は入らない。"""
        rb, ra = NOW + 163 * 3600, NOW + 35 * 3600
        rows = [(8, rb, 58), (7, rb, 83), (4, rb, 713), (5, rb, 2411), (6, rb, 1400), (7, rb, 1500), (6, rb, 1700),
                (7, rb, 1900), (6, rb, 2000), (95, ra, 753), (68, ra, 3303), (2, ra, 473420)] + [None] * 5
        self.login(UB)
        self.write({"session_name": "x"}, now=NOW - 1023)  # 記録を作り直した時刻 = switched_at
        sessions = []
        for i, r in enumerate(rows):
            if r is None:
                sessions.append({"session_name": "x"})
            else:
                pct, reset, age = r
                sessions.append(limits(pct, reset, transcript=self.transcript(f"s{i}", at=NOW - age)))
        rnd = random.Random(20261213)
        orders = [sorted(sessions, key=lambda d: -d.get("rate_limits", {}).get("seven_day", {}).get(
            "used_percentage", 0))]  # 95 が先に入る順
        orders += [rnd.sample(sessions, len(sessions)) for _ in range(30)]
        t = NOW
        for n, order in enumerate(orders):
            for d in order:
                t += 1
                self.write(d, now=t)
                if n:  # 1 周目のあとは、どの 1 つを書いても動かない
                    got = self.read()["accounts"][UB]
                    self.assertEqual((got["seven_day"], got["seven_day_resets_at"]), (8, rb))
            with self.subTest(round=n):
                got = self.read()
                self.assertEqual((got["accounts"][UB]["seven_day"], got["accounts"][UB]["seven_day_resets_at"]), (8, rb))
                self.assertEqual((got["order"], set(got["accounts"])), ([UB], {UB}))

    def test_switch_back_takes_first_response_of_new_side(self):
        """B の値が入ったあと A にログインし直す: A で最初に応答したセッションの値が A の欄に入り、B の欄は変わらない。
        止まったセッション（切り替えより前に応答）の B の値は A の欄に入らない。"""
        rb, ra = NOW + 6 * 86400, NOW + LEFT
        self.login(UB)
        self.write({"session_name": "x"}, now=NOW)
        stopped = self.transcript("stopped", at=NOW + 50)
        self.write(limits(20, rb, transcript=stopped), now=NOW + 60)
        self.login(UA)
        self.write({"session_name": "x"}, now=NOW + 100)  # 切り替えに気づく
        self.write(limits(20, rb, transcript=stopped), now=NOW + 110)
        self.assertEqual(self.read()["accounts"][UA], {})
        first = self.transcript("first", at=NOW + 150)
        self.write(limits(41, ra, transcript=first), now=NOW + 160)
        for _ in range(2):
            self.write(limits(20, rb, transcript=stopped), now=NOW + 170)
        got = self.read()
        self.assertEqual((got["accounts"][UA]["seven_day"], got["accounts"][UA]["seven_day_resets_at"]), (41, ra))
        self.assertEqual((got["accounts"][UB]["seven_day"], got["accounts"][UB]["seven_day_resets_at"]), (20, rb))

    def test_as_of_rules(self):
        w1, w2 = NOW + LEFT, NOW + 6 * 86400
        m = TU.merge_account
        # 同じ窓は % の大きい方、as_of は新しい方へ進む → その後の、間の時刻の違う窓は採らない
        f = m({}, {"seven_day": 4, "seven_day_resets_at": w1}, NOW, 100)
        f = m(f, {"seven_day": 8, "seven_day_resets_at": w1 + 60}, NOW, 200)
        self.assertEqual(f, {"seven_day": 8, "seven_day_resets_at": w1 + 60, "seven_day_as_of": 200})
        self.assertEqual(m(f, {"seven_day": 3, "seven_day_resets_at": w1}, NOW, 50)["seven_day_as_of"], 200)
        self.assertEqual(m(f, {"seven_day": 95, "seven_day_resets_at": w2}, NOW, 150), f)
        self.assertEqual(m(f, {"seven_day": 95, "seven_day_resets_at": w2}, NOW, 200), f)  # 同じ時刻なら前のまま
        self.assertEqual(m(f, {"seven_day": 95, "seven_day_resets_at": w2}, NOW, 201),
                         {"seven_day": 95, "seven_day_resets_at": w2, "seven_day_as_of": 201})
        # 窓ごとに別々: 7 日の as_of が新しくても、5 時間の欄は 5 時間の as_of と比べる
        g = {"seven_day": 8, "seven_day_resets_at": w1, "seven_day_as_of": 200,
             "five_hour": 50, "five_hour_resets_at": NOW + 3600, "five_hour_as_of": 10}
        got = m(g, {"five_hour": 3, "five_hour_resets_at": NOW + FIVE}, NOW, 50)
        self.assertEqual((got["five_hour"], got["five_hour_as_of"], got["seven_day"]), (3, 50, 8))
        # m が分からない値: 空の欄・過ぎた欄には入る、違う窓の欄は置き換えない、同じ窓なら大きい % を入れる（as_of はそのまま）
        self.assertEqual(m({}, {"seven_day": 5, "seven_day_resets_at": w1}, NOW), {"seven_day": 5, "seven_day_resets_at": w1})
        old = {"seven_day": 9, "seven_day_resets_at": NOW - 1, "seven_day_as_of": 300}
        self.assertEqual(m(old, {"seven_day": 5, "seven_day_resets_at": w1}, NOW), {"seven_day": 5, "seven_day_resets_at": w1})
        self.assertEqual(m(f, {"seven_day": 95, "seven_day_resets_at": w2}, NOW), f)
        self.assertEqual(m(f, {"seven_day": 9, "seven_day_resets_at": w1}, NOW),
                         {"seven_day": 9, "seven_day_resets_at": w1, "seven_day_as_of": 200})
        # as_of の無い欄（m の分からなかった値）は、m の分かる違う窓の値で置き換わる
        self.assertEqual(m({"seven_day": 5, "seven_day_resets_at": w1}, {"seven_day": 7, "seven_day_resets_at": w2}, NOW, 1),
                         {"seven_day": 7, "seven_day_resets_at": w2, "seven_day_as_of": 1})
        # 壊れた as_of は無いものとみる
        for bad in (True, "9", float("inf")):
            with self.subTest(bad=bad):
                h = {"seven_day": 5, "seven_day_resets_at": w1, "seven_day_as_of": bad}
                self.assertEqual(m(h, {"seven_day": 7, "seven_day_resets_at": w2}, NOW, 1)["seven_day"], 7)

    def test_touched_without_response_does_not_count(self):
        """レビューの再現: B 8% のあと、A の値を持ったまま止まったセッションの記録が、応答なしで更新される
        （入力・hook・連絡の受信・compact）。新しさは最後の応答の時刻で見るので、B の欄は 8% のまま。"""
        rb, ra = NOW + 6 * 86400, NOW + LEFT
        self.login(UB)
        self.write({"session_name": "x"}, now=NOW)  # switched_at = NOW
        self.write(limits(8, rb, transcript=self.transcript("b", at=NOW + 100)), now=NOW + 110)
        stopped = self.transcript("a", at=NOW - 3600, touched=NOW + 500)
        for t in (NOW + 510, NOW + 4 * 3600):
            self.write(limits(95, ra, transcript=stopped), now=t)
            got = self.read()["accounts"][UB]
            self.assertEqual((got["seven_day"], got["seven_day_resets_at"], got["seven_day_as_of"]), (8, rb, NOW + 100))

    def test_switch_back_input_to_stopped_session_does_not_count(self):
        """B → A に戻した直後に、止まっていた B のセッションに入力しても（記録は更新、応答はまだ）、A の欄に入らない。"""
        rb = NOW + 6 * 86400
        self.login(UA)
        self.write({"session_name": "x"}, now=NOW)
        self.login(UB)
        self.write(limits(20, rb, transcript=self.transcript("b", at=NOW + 50)), now=NOW + 60)
        self.login(UA)
        self.write({"session_name": "x"}, now=NOW + 100)
        typed = self.transcript("b", at=NOW + 50, touched=NOW + 120)
        self.write(limits(20, rb, transcript=typed), now=NOW + 130)
        self.assertEqual(self.read()["accounts"][UA], {})

    def test_future_times_do_not_freeze(self):
        """未来の時刻: m は now で切る。記録の as_of が未来なら「分からない」とみて、応答の時刻の分かる値で置き換える。"""
        w1, w2 = NOW + LEFT, NOW + 6 * 86400
        d = TU.update_accounts({}, UB, {"seven_day": 5, "seven_day_resets_at": w1}, NOW, NOW + 10 ** 6)
        self.assertEqual(d["accounts"][UB]["seven_day_as_of"], NOW)
        self.assertEqual(TU.merge_account({}, {"seven_day": 5, "seven_day_resets_at": w1}, NOW, NOW + 9)["seven_day_as_of"], NOW)
        old = {"seven_day": 5, "seven_day_resets_at": w1, "seven_day_as_of": NOW + 10 ** 6}
        got = TU.merge_account(old, {"seven_day": 7, "seven_day_resets_at": w2}, NOW + 100, NOW + 50)
        self.assertEqual(got, {"seven_day": 7, "seven_day_resets_at": w2, "seven_day_as_of": NOW + 50})

    def test_replacing_with_other_accounts_live_window_is_refused(self):
        """違う窓で置き換える道だけ: 入ってきた窓が、ほかのアカウントの記録の、まだ戻っていない窓と同じなら採らない（% は見ない）。"""
        w_a, w_b = NOW + LEFT, NOW + 6 * 86400
        field = {"seven_day": 8, "seven_day_resets_at": w_b, "seven_day_as_of": NOW}
        others = {"seven_day": [w_a]}
        m = TU.merge_account
        self.assertEqual(m(field, {"seven_day": 41, "seven_day_resets_at": w_a + 600}, NOW + 10, NOW + 5, others), field)
        # ほかのアカウントの窓と重ならなければ置き換える
        self.assertEqual(m(field, {"seven_day": 41, "seven_day_resets_at": w_a + 3600}, NOW + 10, NOW + 5, others)["seven_day"], 41)
        # 欄が空・過ぎているときは効かせない（5 時間の窓が重なる切り替え）
        self.assertEqual(m({}, {"seven_day": 41, "seven_day_resets_at": w_a}, NOW + 10, NOW + 5, others)["seven_day"], 41)
        past = dict(field, seven_day_resets_at=NOW - 1)
        self.assertEqual(m(past, {"seven_day": 41, "seven_day_resets_at": w_a}, NOW + 10, NOW + 5, others)["seven_day"], 41)
        # update_accounts から: 相手の窓が戻っていれば比べない
        d = doc(UB, (UA, 41, w_a), (UB, None, None))
        d["accounts"][UB] = dict(field)
        got = TU.update_accounts(d, UB, {"seven_day": 42, "seven_day_resets_at": w_a + 60}, NOW + 10, NOW + 5)
        self.assertEqual(got["accounts"][UB]["seven_day"], 8)
        got = TU.update_accounts(d, UB, {"seven_day": 42, "seven_day_resets_at": w_a + 60}, w_a + 1, w_a)
        self.assertEqual(got["accounts"][UB]["seven_day"], 42)


    def test_stale_session_before_switch_is_dropped(self):
        """(b) A の記録が無くても、会話の記録の更新が切り替えに気づいた時刻より前のセッションの値は採らない。"""
        self.login(UA)
        self.write({"session_name": "x"}, now=NOW)  # A の値はまだ無い
        self.login(UB)
        self.write({"session_name": "x"}, now=NOW + 100)
        self.assertEqual(self.read()["switched_at"], NOW + 100)
        old = self.transcript("old", UA, at=NOW + 50)
        self.write(limits(70, NOW + 6 * 86400, transcript=old), now=NOW + 200)
        self.assertEqual(self.read()["accounts"][UB], {})
        # 境目: 切り替えに気づいた時刻ちょうどに更新された記録は採る（1 秒前は採らない）
        d = self.read()
        self.assertEqual(TU.update_accounts(d, UB, {"seven_day": 6, "seven_day_resets_at": NOW + 86400}, NOW + 200,
                                            responded_at=NOW + 99)["accounts"][UB], {})
        self.assertEqual(TU.update_accounts(d, UB, {"seven_day": 6, "seven_day_resets_at": NOW + 86400}, NOW + 200,
                                            responded_at=NOW + 100)["accounts"][UB]["seven_day"], 6)
        # 記録の無い・stat できないセッションの値は採る
        self.write(limits(8, NOW + 5 * 86400, transcript=self.d / "gone.jsonl"), now=NOW + 300)
        self.assertEqual(self.read()["accounts"][UB]["seven_day"], 8)

    def test_slipped_value_is_replaced_by_next_real_value(self):
        """(c) (b) をすり抜けた前のアカウントの値（入力の直後で応答の前）は、次の本当の値で置き換わる。"""
        self.login(UB)
        self.write({"session_name": "x"}, now=NOW)
        typed = self.transcript("t", at=NOW + 50)
        self.write(limits(70, NOW + 6 * 86400, transcript=typed), now=NOW + 60)  # A の値がすり抜けた
        self.assertEqual(self.read()["accounts"][UB]["seven_day"], 70)
        typed = self.transcript("t", at=NOW + 110)  # 応答で会話の記録が更新される
        self.write(limits(7, NOW + 2 * 86400, transcript=typed), now=NOW + 120)  # 応答のあとの B の値
        got = self.read()["accounts"][UB]
        self.assertEqual((got["seven_day"], got["seven_day_resets_at"]), (7, NOW + 2 * 86400))

    def test_new_file_does_not_take_old_sessions(self):
        """記録を初めて作ったときは、作った時刻より前に止まったセッションの値を採らない。"""
        self.login(UA)
        self.write(limits(30, NOW + LEFT, transcript=self.transcript("o", at=NOW - 10)), now=NOW)
        got = self.read()
        self.assertEqual((got["switched_at"], got["accounts"][UA]), (NOW, {}))

    def test_session_owner_lines_are_not_read(self):
        self.login(UB)
        self.write({"session_name": "x"}, now=NOW)
        self.write(limits(9, NOW + LEFT, transcript=self.transcript("t", UA, UA)), now=NOW + 10)
        got = self.read()
        self.assertEqual(got["order"], [UB])
        self.assertEqual(got["accounts"][UB]["seven_day"], 9)
        self.assertFalse(hasattr(TU, "read_owner") or hasattr(TU, "session_owner"))

    def test_wrong_window_does_not_stick(self):
        """誤って入った値（戻る時刻の遅い別の窓）は、より新しく応答したセッションの値で置き換わる（usage.json とは違う）。"""
        d = TU.update_accounts({}, UB, {"seven_day": 70, "seven_day_resets_at": NOW + 6 * 86400}, NOW, NOW + 1)
        d = TU.update_accounts(d, UB, {"seven_day": 21, "seven_day_resets_at": NOW + LEFT}, NOW + 100, NOW + 90)
        self.assertEqual(d["accounts"][UB]["seven_day"], 21)
        self.assertEqual(d["accounts"][UB]["seven_day_resets_at"], NOW + LEFT)
        # 同じ窓（差 1 時間未満）の中では大きい方
        self.assertEqual(TU.merge_account({"seven_day": 30, "seven_day_resets_at": NOW + 100},
                                          {"seven_day": 25, "seven_day_resets_at": NOW + 130}, NOW),
                         {"seven_day": 30, "seven_day_resets_at": NOW + 100})
        # 過ぎた窓は採らない
        self.assertIsNone(TU.merge_account({}, {"seven_day": 25, "seven_day_resets_at": NOW - 1}, NOW))
        self.assertIsNone(TU.merge_account({}, {"seven_day": 25, "seven_day_resets_at": float("inf")}, NOW))

    def test_same_content_not_rewritten_within_60s(self):
        self.login(UA)
        self.assertIsNotNone(self.write(limits(30, NOW + LEFT)))
        self.assertIsNone(self.write(limits(30, NOW + LEFT), now=NOW + 30))
        self.assertIsNotNone(self.write(limits(30, NOW + LEFT), now=NOW + 61))
        self.assertEqual(self.read()["accounts"][UA]["written_at"], NOW + 61)

    def test_version_2_is_rebuilt(self):
        """版 2 の記録は、ほかのアカウントの値が入っていることがあるので捨てて作り直す。"""
        self.path.parent.mkdir(parents=True)
        self.path.write_text(json.dumps({"version": 2, "current": UB, "order": [UB, UA],
                                         "accounts": {UB: {"seven_day": 7}, UA: {"seven_day": 7}}}))
        self.login(UB)
        self.write(limits(8, NOW + LEFT), now=NOW)
        got = self.read()
        self.assertEqual((got["version"], got["order"], set(got["accounts"])), (4, [UB], {UB}))
        self.assertEqual(got["accounts"][UB]["seven_day"], 8)

    def test_version_3_is_rebuilt(self):
        """版 3 の記録は as_of が無い（どの値が新しい応答のものか分からない）ので、捨てて作り直す。"""
        self.path.parent.mkdir(parents=True)
        self.path.write_text(json.dumps({"version": 3, "current": UB, "switched_at": NOW - 10, "order": [UB, UA],
                                         "accounts": {UB: {"seven_day": 95, "seven_day_resets_at": NOW + LEFT},
                                                      UA: {"seven_day": 7}}}))
        self.login(UB)
        self.write({"session_name": "x"}, now=NOW)
        got = self.read()
        self.assertEqual((got["version"], got["order"], got["accounts"], got["switched_at"]), (4, [UB], {UB: {}}, NOW))

    def test_broken_or_old_file_is_rebuilt(self):
        self.login(UA)
        self.path.parent.mkdir(parents=True)
        for old in ("{broken", "[1]", json.dumps({"version": 0, "accounts": {}}),
                    json.dumps({"version": 4, "current": UA, "switched_at": NOW, "order": "x", "accounts": {}}),
                    json.dumps({"version": 4, "current": UA, "order": [UA], "accounts": {}}),  # switched_at が無い
                    json.dumps({"version": 4, "current": UA, "switched_at": True, "order": [UA], "accounts": {}}),
                    json.dumps({"version": 4, "current": UA, "switched_at": "1", "order": [UA], "accounts": {}}),
                    json.dumps({"version": 1, "current": UA, "order": [UA], "accounts": {}})):
            with self.subTest(old=old):
                self.path.write_text(old)
                self.assertEqual(self.write(limits(30, NOW + LEFT)), self.path)
                self.assertEqual(self.read()["order"], [UA])
                sw = self.read()["switched_at"]
                self.assertTrue(isinstance(sw, int) and not isinstance(sw, bool), sw)

    def test_disabled_and_custom_place(self):
        self.login(UA)
        for v in (False, None):
            with self.subTest(v=v):
                self.assertIsNone(self.write(limits(30), c=conf(usage_accounts_file=v)))
        self.assertFalse(self.path.exists())
        self.assertEqual(self.write(limits(30), c=conf(usage_accounts_file="~/a/acc.json")), self.home / "a" / "acc.json")

    def test_unwritable_place_does_not_raise(self):
        self.login(UA)
        blocker = self.d / "file"
        blocker.write_text("")
        self.assertIsNone(self.write(limits(30), c=conf(usage_accounts_file=str(blocker / "x.json"))))
        log = self.d / "run" / "claude-statusline" / "errors.log"
        self.assertIn("usage_accounts_file", log.read_text())


    def test_labeled_setting_still_records_unnamed_accounts(self):
        # tabbar_accounts は表示だけの設定: "labeled" でも、名前の無いアカウントを記録に入れて残す
        c = conf(tabbar_accounts="labeled", tabbar_current=False, account_labels={"0b0b": "work"})
        self.login(UA)
        self.assertEqual(self.write(limits(10, NOW + LEFT), c=c), self.path)
        self.login(UB)
        self.write(limits(20, NOW + LEFT), now=NOW + 100, c=c)
        got = self.read()
        self.assertEqual((got["current"], got["order"]), (UB, [UA, UB]))
        self.assertEqual((got["accounts"][UA]["seven_day"], got["accounts"][UB]["seven_day"]), (10, 20))
        # 純粋な関数でも同じ（設定を受け取らない）
        d = TU.update_accounts(got, UA, SL.usage_record(limits(11, NOW + LEFT)), NOW + 200)
        self.assertEqual(set(d["accounts"]), {UA, UB})


class EmailLabels(Env):
    """名前の無いアカウントに、メールアドレスの @ より前を名前として出す（記録の email_local）。アドレスは作りもの。"""

    def login_as(self, uuid, email):
        self.login(uuid, extra={"emailAddress": email} if email is not None else None)
        if email is None:
            f = self.home / ".claude.json"
            d = json.loads(f.read_text())
            d["oauthAccount"].pop("emailAddress")
            f.write_text(json.dumps(d))

    def shown(self, c=None, avail=80):
        return TU.plain(TU.render(TU.load_doc(self.path), c or conf(), NOW, avail))

    def test_local_part_only(self):
        cases = {"user@example.com": "user", " user@example.com": "user", "first.last+tag@example.com": "first.last+tag",
                 "a@b@example.com": "a", "@example.com": None, "user": None, "": None, None: None, 12: None,
                 "us\ter@example.com": None, "us\u200ber@example.com": None, "x" * 65 + "@example.com": None,
                 "x" * 64 + "@example.com": "x" * 64, "山田@example.com": "山田", "  @example.com": None}
        for v, want in cases.items():
            with self.subTest(v=v):
                self.assertEqual(TU.email_local(v), want)

    def test_name_shown_instead_of_letter(self):
        self.login_as(UA, "alice@example.com")
        self.write(limits(10, NOW + LEFT))
        self.login_as(UB, "bob@example.com")
        self.write(limits(20, NOW + LEFT), now=NOW + 100)
        # 切り替える前のアカウント（A）も名前で出る
        self.assertEqual(self.read()["email_local"], {UA: "alice", UB: "bob"})
        self.assertEqual(self.shown(), "alice 2d4h 10% ┃ bob 2d4h 20%")
        # 設定の名前が先
        self.assertEqual(self.shown(conf(account_labels={"0a0a": "main"})), "bob 2d4h 20% ┃ main 2d4h 10%")
        # labeled は設定の名前だけを数える（@ より前の名前では出さない）
        self.assertEqual(self.shown(conf(account_labels={"0a0a": "main"}, tabbar_accounts="labeled")), "main 2d4h 10%")

    def test_unknown_local_keeps_letter_and_order(self):
        # この機能の前からの記録（email_local が無い）: 記号のまま。あとから B だけ分かっても、A は A のまま
        d = doc(UA, (UA, 10, NOW + LEFT), (UB, 20, NOW + LEFT), (UC2, 30, NOW + LEFT))
        self.path.parent.mkdir(parents=True)
        self.path.write_text(json.dumps(d))
        self.assertEqual(self.shown(), "A 2d4h 10% ┃ B 2d4h 20% ┃ C 2d4h 30%")
        self.login_as(UB, "bob@example.com")
        self.write(limits(21, NOW + LEFT), now=NOW + 100)
        self.assertEqual(self.read()["order"], [UA, UB, UC2])
        self.assertEqual(self.shown(), "A 2d4h 10% ┃ C 2d4h 30% ┃ bob 2d4h 21%")
        # アドレスの無い .claude.json・@ の無い値・空の @ より前: 残さない（前に残したものは消さない）
        for email in (None, "bob", "@example.com"):
            with self.subTest(email=email):
                self.login_as(UB, email)
                self.write(limits(22, NOW + LEFT), now=NOW + 200)
                self.assertEqual(self.read()["email_local"], {UB: "bob"})
        self.login_as(UC2, "@example.com")
        self.write(limits(31, NOW + LEFT), now=NOW + 300)
        self.assertEqual(self.read()["email_local"], {UB: "bob"})

    def test_duplicates_and_clashes_fall_back_to_letters(self):
        d = doc(UA, (UA, 10, None), (UB, 20, None), (UC2, 30, None), (UD, 40, None))
        d["email_local"] = {UA: "user", UB: "User", UC2: "main", UD: "dave"}
        names = TU.labels(d, {}, email=True)
        self.assertEqual(names, {UA: "A", UB: "B", UC2: "main", UD: "dave"})  # 同じ @ より前（大文字小文字も）は記号
        # 設定の名前と同じなら記号（設定の名前が先に取る）
        self.assertEqual(TU.labels(d, {"0e0e": "Main"}, email=True), {UA: "A", UB: "B", UC2: "C", UD: "Main"})
        # 記号と同じ文字（"b" と B）も記号
        d["email_local"] = {UA: "b"}
        self.assertEqual(TU.labels(d, {}, email=True), {UA: "A", UB: "B", UC2: "C", UD: "D"})
        # 切ったあとに同じになる 2 つも記号
        d["email_local"] = {UA: "verylongname1", UB: "verylongname2", UC2: "short"}
        self.assertEqual(TU.labels(d, {}, email=True), {UA: "A", UB: "B", UC2: "short", UD: "D"})
        self.assertEqual(TU.labels(d, {}, email=True, width=13)[UA], "verylongname1")
        # 切ると「…」しか残らないものは記号（全角は 2 桁なので、幅 2 では 1 文字も入らない）
        d["email_local"] = {UA: "山田", UB: "abc"}
        self.assertEqual(TU.labels(d, {}, email=True, width=2), {UA: "A", UB: "a…", UC2: "C", UD: "D"})
        # 区切りの文字を含むものは記号（空白は数えない）
        d["email_local"] = {UA: "x┃y", UB: "x y", UC2: "p|q"}
        self.assertEqual(TU.labels(d, {}, email=True, separator=" ┃ "), {UA: "A", UB: "x y", UC2: "p|q", UD: "D"})
        self.assertEqual(TU.labels(d, {}, email=True, separator=" | ")[UC2], "C")
        self.assertEqual(TU.plain(TU.render(d, conf(), NOW, 80)), "A 10% ┃ D 40% ┃ p|q 30% ┃ x y 20%")
        # 27 個目からの記号（#27…）と同じものも記号
        many = [f"{i:08x}-0000-4000-8000-{i:012x}" for i in range(28)]
        big = doc(many[0], *[(u, 1, None) for u in many])
        big["email_local"] = {many[1]: "#27", many[27]: "#2"}
        got = TU.labels(big, {}, email=True)
        self.assertEqual((got[many[1]], got[many[26]], got[many[27]]), ("B", "#27", "#2"))

    def test_long_and_wide_names_are_cut(self):
        self.assertEqual(TU.fit_width("abcdefghij", 10), "abcdefghij")
        self.assertEqual(TU.fit_width("abcdefghijk", 10), "abcdefghi…")
        self.assertEqual(TU.fit_width("山田太郎五六", 10), "山田太郎…")  # 全角は 2 桁: 8 + 1
        self.assertEqual(TU.fit_width("山田太郎五", 10), "山田太郎五")
        self.assertEqual(TU.fit_width("a山田太郎五", 10), "a山田太郎…")
        for s in ("abcdefghijk", "山田太郎五六", "a山田太郎五六"):
            for w in range(2, 12):
                with self.subTest(s=s, w=w):
                    self.assertLessEqual(TU.text_width(TU.fit_width(s, w)), w)
        d = doc(UA, (UA, 10, None))
        d["email_local"] = {UA: "first.last.long"}
        self.assertEqual(TU.plain(TU.render(d, conf(), NOW, 80)), "first.las… 10%")
        self.assertEqual(TU.plain(TU.render(d, conf(account_email_label_width=4), NOW, 80)), "fir… 10%")

    def test_disabled_hides_stops_and_removes(self):
        self.login_as(UA, "alice@example.com")
        self.write(limits(10, NOW + LEFT))
        self.login_as(UB, "bob@example.com")
        self.write(limits(20, NOW + LEFT), now=NOW + 100)
        off = conf(account_email_labels=False)
        # (a) 止めると、記録に残っていても出さない
        self.assertEqual(self.shown(off), "A 2d4h 10% ┃ B 2d4h 20%")
        # (b)(c) 次に書くときに消え、新しく書かない（値が同じでも書き直す）
        self.assertEqual(self.write(limits(20, NOW + LEFT), now=NOW + 110, c=off), self.path)
        self.assertNotIn("email_local", self.read())
        for s in ("alice", "bob"):
            self.assertNotIn(s, self.path.read_text())
        self.login_as(UA, "alice@example.com")
        self.write(limits(11, NOW + LEFT), now=NOW + 200, c=off)
        self.assertNotIn("email_local", self.read())
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        # 戻すと、ログインしている側から付く
        self.write(limits(12, NOW + LEFT), now=NOW + 300)
        self.assertEqual(self.read()["email_local"], {UA: "alice"})

    def test_broken_config_neither_adds_nor_removes(self):
        self.login_as(UA, "alice@example.com")
        self.write(limits(10, NOW + LEFT))
        self.login_as(UB, "bob@example.com")
        self.cfg.write_text(json.dumps({"statusline": {"account_email_labels": False, "tabbar_window": "x"}}))
        r = subprocess.run([str(BIN)], input=json.dumps(limits(20, NOW + 10 ** 7)).encode(), env=self.env,
                           capture_output=True, timeout=20)
        self.assertEqual(r.returncode, 0)
        self.assertNotIn(b"alice", r.stdout)
        self.assertNotIn(b"bob", r.stdout)
        got = self.read()
        self.assertEqual(got["email_local"], {UA: "alice"})  # 前のものは消さず、B は新しく残さない
        self.assertIn(UB, got["accounts"])
        # タブバーの側も、壊れた設定では @ より前を出さない
        self.assertIsNone(TU.load_conf(self.env)["account_email_labels"])
        self.assertEqual(TU.labels(got, {}, TU.load_conf(self.env)["account_email_labels"] is True), {UA: "A", UB: "B"})

    def test_bad_field_is_ignored_not_rebuilt(self):
        self.login_as(UA, "alice@example.com")
        self.write(limits(10, NOW + LEFT))
        for bad in ([1], "x", {UA: 3, UB: "bob"}, {UA: "a@b"}, {UA: "a\nb"}, {UA: ""}):
            with self.subTest(bad=bad):
                d = self.read()
                d["email_local"] = bad
                self.path.write_text(json.dumps(d))
                self.assertIsNotNone(TU.load_doc(self.path))  # 記録は読める（値は捨てない）
                self.assertEqual(TU.labels(TU.load_doc(self.path), {}, email=True), {UA: "A"})
                self.write(limits(10, NOW + LEFT), now=NOW + 100)
                self.assertEqual(self.read()["email_local"], {UA: "alice"})  # 書くときに直る（order に無い B は捨てる）
                self.assertEqual(self.read()["accounts"][UA]["seven_day"], 10)

    def test_old_record_is_read_and_kept(self):
        # この機能の前の記録（版 4、email_local なし）は捨てずに使い続け、欄を足す
        d = doc(UB, (UB, 20, NOW + LEFT), (UA, 10, NOW + LEFT))
        d["switched_at"] = NOW - 10
        self.path.parent.mkdir(parents=True)
        self.path.write_text(json.dumps(d))
        self.login_as(UA, "alice@example.com")
        self.write(limits(11, NOW + LEFT), now=NOW)
        got = self.read()
        self.assertEqual((got["version"], got["order"], got["accounts"][UB]["seven_day"]), (4, [UB, UA], 20))
        self.assertEqual(got["email_local"], {UA: "alice"})
        # 欄の無い記録は前と同じ形（止めた設定・分からないとき）
        self.assertEqual(set(TU.update_accounts(d, UA, None, NOW)), set(d))

    def test_pure_function_default_keeps_but_does_not_add(self):
        d = doc(UA, (UA, 10, None), (UB, 20, None))
        d["email_local"] = {UB: "bob"}
        self.assertEqual(TU.update_accounts(d, UA, None, NOW, local="alice")["email_local"], {UB: "bob"})
        self.assertEqual(TU.update_accounts(d, UA, None, NOW, local="alice", email_labels=True)["email_local"],
                         {UA: "alice", UB: "bob"})
        self.assertNotIn("email_local", TU.update_accounts(d, UA, None, NOW, local="alice", email_labels=False))

    def test_name_comes_from_the_same_file_as_uuid(self):
        # CLAUDE_SECURESTORAGE_CONFIG_DIR の側のアカウントには、その側のアドレスの名前を付ける
        sec = self.d / "sec"
        self.login_as(UA, "alice@example.com")
        self.login(UB, where=sec, extra={"emailAddress": "bob@example.com"})
        env = dict(self.env, CLAUDE_SECURESTORAGE_CONFIG_DIR=str(sec))
        self.assertEqual(TU.current_account(env), (UB, "bob"))
        self.write(limits(10, NOW + LEFT), env=env)
        self.assertEqual(self.read()["email_local"], {UB: "bob"})
        self.assertEqual(TU.current_account(self.env), (UA, "alice"))

    def test_nothing_leaks_to_line_logs_or_usage_json(self):
        self.login_as(UA, "alice@example.com")
        self.cfg.write_text(json.dumps({"statusline": {"weekly_roles": ["*"], "name": True}}))
        r = subprocess.run([str(BIN)], input=json.dumps(limits(41.2, NOW + 10 ** 7, 3)).encode(), env=self.env,
                           capture_output=True, timeout=20)
        self.assertEqual(r.returncode, 0)
        self.assertEqual(self.read()["email_local"], {UA: "alice"})
        for out in (r.stdout, r.stderr):
            self.assertNotIn(b"alice", out)
        files = [p for p in self.d.rglob("*") if p.is_file() and p != self.path and p.name != ".claude.json"]
        for p in files:
            with self.subTest(p=p.name):
                self.assertNotIn(b"alice", p.read_bytes())
        # 書けない置き場の errors.log にも出さない
        blocker = self.d / "file"
        blocker.write_text("")
        self.write(limits(30), c=conf(usage_accounts_file=str(blocker / "x.json")))
        self.assertNotIn("alice", (self.d / "run" / "claude-statusline" / "errors.log").read_text())


class Cli(Env):
    """claude-statusline からの書き出し。既存の行・usage.json・claude-statusline usage は変わらない。"""

    def cli(self, data):
        r = subprocess.run([str(BIN)], input=json.dumps(data).encode(), env=self.env, capture_output=True, timeout=20)
        return r.returncode, r.stdout.decode()

    def test_line_and_usage_json_unchanged(self):
        self.cfg.write_text(json.dumps({"statusline": {"weekly_roles": ["*"], "name": True}}))
        data = limits(41.2, NOW + 10 ** 7, 3)
        self.assertEqual(self.cli(data)[0], 0)
        before = json.loads(self.usage.read_text())
        self.assertFalse(self.path.exists())  # アカウントが分からない: アカウントごとの記録は書かない
        self.usage.unlink()
        self.login(UA)
        rc, line = self.cli(data)
        self.assertEqual(rc, 0)
        self.assertRegex(line, r"^x \| \d+d\d+h 41\.2%$")
        after = json.loads(self.usage.read_text())
        for d in (before, after):
            d.pop("written_at"), d.pop("written_at_iso")
        self.assertEqual(after, before)  # usage.json の形は同じ
        self.assertEqual(self.read()["accounts"][UA]["seven_day"], 41.2)
        r = subprocess.run([str(BIN), "usage", "--over", "40"], env=self.env, capture_output=True, text=True, timeout=20)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("seven_day 41.2%", r.stdout)


class Render(unittest.TestCase):
    def r(self, d, avail=60, now=NOW, **kw):
        return TU.render(d, conf(**kw), now, avail)

    def test_current_and_stale(self):
        d = doc(UB, (UA, 41.23, NOW + LEFT), (UB, 12, NOW + 6 * 86400 + 3600))
        ps = self.r(d)
        self.assertEqual(TU.plain(ps), "A 2d4h 41.2% ┃ B 6d1h 12%")
        # A は最後に見た値: 灰（244）。B はいまのアカウント: kitty の foreground でラベルが太字。SGR 2（薄く）には頼らない
        G, FG = TU.STALE_COLOR, TU.FG
        self.assertEqual(G, 244)
        self.assertEqual(ps, [("A", (False, G)), (" 2d4h 41.2%", (False, G)), (" ┃ ", (False, 250)),
                              ("B", (True, FG)), (" 6d1h 12%", (False, FG))])
        self.assertEqual([TU.sgr(st, "38;2;1;2;3") for _, st in ps],
                         ["0;38;5;244", "0;38;5;244", "0;38;5;250", "0;1;38;2;1;2;3", "0;38;2;1;2;3"])
        self.assertNotIn(";2m", TU.as_ansi(ps))
        self.assertTrue(TU.as_ansi(ps).endswith("\033[0m"))

    def test_same_text_as_statusline_weekly(self):
        d = doc(UA, (UA, 41.23, NOW + LEFT))
        seg = SL.weekly_segment({"rate_limits": {"seven_day": {"used_percentage": 41.23, "resets_at": NOW + LEFT}}},
                                NOW, conf())
        self.assertEqual(TU.plain(self.r(d)), "A " + seg)

    def test_reset_passed_and_no_value(self):
        d = doc(UA, (UA, None, None), (UB, 99, NOW - 1))
        self.assertEqual(TU.plain(self.r(d)), "A - ┃ B reset")
        self.assertNotIn("99", TU.plain(self.r(d)))
        self.assertEqual([st for _, st in self.r(d)][-1], (False, TU.STALE_COLOR))  # 戻った窓の古い % で色を付けない

    def test_high_percent_colors_follow_weekly_thresholds(self):
        d = doc(UA, (UA, 96, NOW + LEFT), (UB, 86, NOW + LEFT))
        ps = self.r(d)
        self.assertEqual(ps[1][1], (False, 196))
        self.assertEqual(ps[4][1], (False, 208))  # ほかの側も同じ警告の色（ラベルは灰のまま）
        self.assertEqual(ps[3][1], (False, TU.STALE_COLOR))
        ps = self.r(d, weekly_thresholds=[90], weekly_colors=[160])
        self.assertEqual((ps[1][1], ps[4][1]), ((False, 160), (False, TU.STALE_COLOR)))
        self.assertEqual(self.r(doc(UA, (UA, 85.9, NOW + LEFT)))[1][1], (False, TU.FG))  # 整数部が 85 を「超え」たら

    def test_labels_from_config_and_fixed_order(self):
        d = doc(UA, (UA, 10, NOW + LEFT), (UB, 20, NOW + LEFT))
        self.assertEqual(TU.plain(self.r(d, account_labels={"0b0b": "1st", "0a0a": "2nd"})), "1st 2d4h 20% ┃ 2nd 2d4h 10%")
        # 切り替えても左右は入れ替わらない
        d["current"] = UB
        self.assertEqual(TU.plain(self.r(d, account_labels={"0b0b": "1st", "0a0a": "2nd"})), "1st 2d4h 20% ┃ 2nd 2d4h 10%")
        self.assertEqual(TU.plain(self.r(d)), "A 2d4h 10% ┃ B 2d4h 20%")
        # 長く合う鍵が勝つ。設定の無いアカウントは初めて見た順の文字のまま（ほかに名前を付けても詰めない）
        self.assertEqual(TU.labels(d, {"0b0b": "x", "0b0b0b0b-2222": "y"}), {UA: "A", UB: "y"})
        self.assertEqual(TU.labels(d, {"0a0a": "main"}), {UA: "main", UB: "B"})

    def test_five_hour_window(self):
        d = doc(UA, (UA, 10, NOW + LEFT))
        d["accounts"][UA].update(five_hour=55.5, five_hour_resets_at=NOW + 3 * 3600)
        self.assertEqual(TU.plain(self.r(d, tabbar_window="five_hour")), "A 3h 55.5%")

    def test_narrow_width(self):
        d = doc(UB, (UA, 41.23, NOW + LEFT), (UB, 12, NOW + 6 * 86400 + 3600))
        full = "A 2d4h 41.2% ┃ B 6d1h 12%"
        self.assertEqual(TU.plain(self.r(d, avail=len(full))), full)
        self.assertEqual(TU.plain(self.r(d, avail=len(full) - 1)), "A 41% ┃ B 12%")
        self.assertEqual(self.r(d, avail=len("A 41% ┃ B 12%") - 1), [])
        self.assertEqual(self.r(d, avail=0), [])
        self.assertLessEqual(len(full), 40)

    def test_wide_label_width(self):
        d = doc(UA, (UA, 10, None))
        self.assertEqual(TU.plain(self.r(d, avail=8, account_labels={"0a0a": "主"})), "主 10%")
        self.assertEqual(self.r(d, avail=5, account_labels={"0a0a": "主主"}), [])  # 全角は 2 桁

    def test_broken_or_missing_file(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = Path(tmp.name) / "a.json"
        self.assertIsNone(TU.load_doc(p))
        bad = ["{broken", "[]", json.dumps({"version": 2, "order": [], "accounts": {}, "current": None}),
               json.dumps({"version": 4, "switched_at": NOW, "order": [UA], "accounts": {UB: {}}, "current": UA}),
               json.dumps({"version": 4, "switched_at": NOW, "order": [UA], "accounts": {}, "current": UB}),
               json.dumps({"version": 4, "switched_at": NOW, "order": [UA, UA], "accounts": {}, "current": None}),
               json.dumps({"version": 4, "switched_at": NOW, "order": [UA], "accounts": {UA: []}, "current": None})]
        for b in bad:
            with self.subTest(b=b):
                p.write_text(b)
                self.assertIsNone(TU.load_doc(p))
        self.assertEqual(TU.render(None, conf(), NOW, 80), [])
        p.write_text(json.dumps(doc(UA, (UA, 10, None))))
        self.assertIsNotNone(TU.load_doc(p))
        # 値の型が違う項目は、落ちずに「-」
        d = doc(UA, (UA, None, None))
        d["accounts"][UA] = {"seven_day": "x", "seven_day_resets_at": [1]}
        self.assertEqual(TU.plain(self.r(d)), "A -")
        d["accounts"][UA] = {"seven_day": 10, "seven_day_resets_at": "2000-01-01T00:00:00Z"}
        self.assertEqual(TU.plain(self.r(d)), "A reset")


class TabbarSettings(unittest.TestCase):
    """statusline.tabbar_accounts（"all" / "labeled"）と statusline.tabbar_current（true / false）。"""
    LABELS = {"0b0b": "work", "0D0D0D0D": "home"}  # 鍵の大文字小文字は区別しない（load_statusline_config が小文字にする）

    def four(self, current=UB):
        return doc(current, (UA, 10, NOW + LEFT), (UB, 20, NOW + LEFT), (UC2, 30, NOW + LEFT), (UD, None, None))

    def c(self, **kw):
        kw.setdefault("account_labels", {k.lower(): v for k, v in self.LABELS.items()})
        return conf(**kw)

    def test_default_is_all_and_current_marked(self):
        self.assertEqual((DEFAULT_STATUSLINE["tabbar_accounts"], DEFAULT_STATUSLINE["tabbar_current"]), ("all", True))
        d = self.four()
        explicit = TU.render(d, self.c(tabbar_accounts="all", tabbar_current=True), NOW, 200)
        self.assertEqual(TU.render(d, self.c(), NOW, 200), explicit)
        self.assertEqual(TU.plain(explicit), "A 2d4h 10% ┃ D - ┃ home 2d4h 30% ┃ work 2d4h 20%")

    def test_labeled_shows_only_named_accounts(self):
        d = self.four()
        before = json.loads(json.dumps(d))
        c = self.c(tabbar_accounts="labeled")
        self.assertEqual([(it["label"], it["current"]) for it in TU.items(d, c, NOW)], [("home", False), ("work", True)])
        ps = TU.render(d, c, NOW, 200)
        self.assertEqual(TU.plain(ps), "home 2d4h 30% ┃ work 2d4h 20%")
        self.assertEqual(ps[3][1], (True, TU.FG))  # いまの側の見分けは今までどおり
        self.assertEqual(d, before)  # 記録は書き換えない
        # 長く合う鍵が勝つ（labels と同じ規則）
        c = self.c(tabbar_accounts="labeled", account_labels={"0b0b": "x", "0b0b0b0b-2222": "y"})
        self.assertEqual(TU.plain(TU.render(d, c, NOW, 200)), "y 2d4h 20%")

    def test_labeled_without_any_match_draws_nothing(self):
        d = self.four()
        for labels in ({}, None, {"ffff": "x"}):
            with self.subTest(labels=labels):
                c = self.c(tabbar_accounts="labeled", account_labels=labels)
                self.assertEqual(TU.items(d, c, NOW), [])
                self.assertEqual(TU.render(d, c, NOW, 200), [])

    def test_labeled_hides_current_without_name(self):
        d = self.four(current=UA)
        c = self.c(tabbar_accounts="labeled")
        self.assertEqual(TU.plain(TU.render(d, c, NOW, 200)), "home 2d4h 30% ┃ work 2d4h 20%")
        self.assertFalse(any(it["current"] for it in TU.items(d, c, NOW)))

    def test_current_false_draws_all_alike(self):
        d = doc(UB, (UA, 96, NOW + LEFT), (UB, 86, NOW + LEFT), (UC2, 10, NOW + LEFT), (UD, 99, NOW - 1),
                ("0f0f0f0f-6666-4666-8666-000000000006", None, None))
        on, off = TU.pieces(d, self.c(), NOW), TU.pieces(d, self.c(tabbar_current=False), NOW)
        self.assertEqual(TU.plain(on), TU.plain(off))
        self.assertEqual([t for t, _ in off if t.strip() in ("reset", "-")], [" reset", " -"])
        self.assertFalse(any(bold for _, (bold, _) in off))
        warn = {196, 208}
        for (t, (_, c_on)), (_, (_, c_off)) in zip(on, off):
            with self.subTest(t=t):
                if t == DEFAULT_STATUSLINE["tabbar_separator"]:
                    self.assertEqual(c_off, c_on)  # 区切りの色は見分けの設定によらない
                elif c_on in warn:
                    self.assertEqual(c_off, c_on)  # しきい値の色は同じ
                else:
                    self.assertEqual(c_off, TU.FG)  # 名前・% の文・reset・- は全部明るい色（灰は使わない）
        self.assertEqual(sorted({c for _, (_, c) in off if c in warn}), [196, 208])
        self.assertNotIn(TU.STALE_COLOR, [c for _, (_, c) in off])
        # 短い形でも同じ
        self.assertFalse(any(b for _, (b, _) in TU.pieces(d, self.c(tabbar_current=False), NOW, short=True)))

    def test_both_settings_together(self):
        d = self.four(current=UB)
        ps = TU.render(d, self.c(tabbar_accounts="labeled", tabbar_current=False), NOW, 200)
        self.assertEqual(ps, [("home", (False, TU.FG)), (" 2d4h 30%", (False, TU.FG)), (" ┃ ", (False, 250)),
                              ("work", (False, TU.FG)), (" 2d4h 20%", (False, TU.FG))])


class Separator(unittest.TestCase):
    """アカウントの間の区切り（statusline.tabbar_separator / tabbar_separator_color）。"""

    def two(self):
        return doc(UB, (UA, 41.23, NOW + LEFT), (UB, 12, NOW + 6 * 86400 + 3600))

    def seps(self, ps, sep=" ┃ "):
        return [st for t, st in ps if t == sep]

    def test_default_is_heavy_bar_in_light_grey(self):
        self.assertEqual((DEFAULT_STATUSLINE["tabbar_separator"], DEFAULT_STATUSLINE["tabbar_separator_color"]), (" \u2503 ", 250))
        self.assertNotEqual(DEFAULT_STATUSLINE["tabbar_separator_color"], TU.STALE_COLOR)  # 古い値の灰とは別の色
        ps = TU.render(self.two(), conf(), NOW, 200)
        self.assertEqual(TU.plain(ps), "A 2d4h 41.2% ┃ B 6d1h 12%")
        self.assertEqual(self.seps(ps), [(False, 250)])
        self.assertIn("\033[0;38;5;250m ┃ ", TU.as_ansi(ps))

    def test_three_accounts_two_separators_none_at_ends(self):
        d = doc(UB, (UA, 10, NOW + LEFT), (UB, 20, NOW + LEFT), (UC2, 30, NOW + LEFT))
        for short in (False, True):
            with self.subTest(short=short):
                ps = TU.pieces(d, conf(), NOW, short)
                self.assertEqual(len(self.seps(ps)), 2)
                self.assertNotEqual(ps[0][0], " ┃ ")
                self.assertNotEqual(ps[-1][0], " ┃ ")
        self.assertEqual(TU.plain(TU.render(d, conf(), NOW, 200)), "A 2d4h 10% ┃ B 2d4h 20% ┃ C 2d4h 30%")

    def test_one_account_has_no_separator(self):
        for short in (False, True):
            ps = TU.pieces(doc(UA, (UA, 10, NOW + LEFT)), conf(), NOW, short)
            self.assertNotIn("┃", TU.plain(ps))
            self.assertEqual(len(ps), 2)
        # labeled で 1 つに絞られたときも出さない
        c = conf(tabbar_accounts="labeled", account_labels={"0b0b": "work"})
        self.assertEqual(TU.plain(TU.render(self.two(), c, NOW, 200)), "work 6d1h 12%")

    def test_custom_separator_and_color(self):
        ps = TU.render(self.two(), conf(tabbar_separator=" / ", tabbar_separator_color=33), NOW, 200)
        self.assertEqual(TU.plain(ps), "A 2d4h 41.2% / B 6d1h 12%")
        self.assertEqual(self.seps(ps, " / "), [(False, 33)])
        # "  " で前と同じ空白 2 つに戻せる
        ps = TU.render(self.two(), conf(tabbar_separator="  "), NOW, 200)
        self.assertEqual(TU.plain(ps), "A 2d4h 41.2%  B 6d1h 12%")

    def test_separator_width_counts_toward_short_form(self):
        d = self.two()
        old_full = "A 2d4h 41.2%  B 6d1h 12%"  # 前の区切り（空白 2 つ）ならぎりぎり収まった幅
        self.assertEqual(TU.plain(TU.render(d, conf(tabbar_separator="  "), NOW, len(old_full))), old_full)
        # 既定の区切りは 1 桁広いので、同じ幅では短い形に切り替わる
        self.assertEqual(TU.plain(TU.render(d, conf(), NOW, len(old_full))), "A 41% ┃ B 12%")
        # 全角の区切りは 2 桁と数える
        wide = conf(tabbar_separator="｜")
        self.assertEqual(TU.plain(TU.render(d, wide, NOW, len("A 41%｜B 12%") + 1)), "A 41%｜B 12%")
        self.assertEqual(TU.render(d, wide, NOW, len("A 41%｜B 12%")), [])

    def test_heavy_bar_is_one_column(self):
        # ┃ は East Asian Width が Ambiguous。kitty の wcswidth は 1 桁と数えるので、外の数え方も 1 桁にそろえる
        self.assertEqual(TU.text_width(" ┃ "), 3)


class Config(Env):
    def test_values(self):
        self.cfg.write_text(json.dumps({"statusline": {"account_labels": {"0A0A0A0A": " main "}, "tabbar_window": "five_hour",
                                                       "usage_accounts_file": "~/x.json"}}))
        c = load_statusline_config(self.env)
        self.assertEqual((c["account_labels"], c["tabbar_window"], c["usage_accounts_file"]),
                         ({"0a0a0a0a": "main"}, "five_hour", "~/x.json"))
        self.cfg.write_text(json.dumps({"statusline": {"account_labels": None}}))
        self.assertEqual(load_statusline_config(self.env)["account_labels"], {})
        self.cfg.write_text("{}")
        c = load_statusline_config(self.env)
        self.assertEqual((c["account_labels"], c["tabbar_window"], c["usage_accounts_file"]), ({}, "seven_day", True))

    def test_errors(self):
        bad = [{"account_labels": []}, {"account_labels": {"0a0": "x"}}, {"account_labels": {"zzzz": "x"}},
               {"account_labels": {"0a0a": ""}}, {"account_labels": {"0a0a": "  "}}, {"account_labels": {"0a0a": "x" * 17}},
               {"account_labels": {"0a0a": "a\nb"}}, {"account_labels": {"0a0a": 1}},
               {"account_labels": {"0a0a": "x", "0A0A": "y"}},
               {"tabbar_window": "week"}, {"usage_accounts_file": "rel.json"}, {"usage_accounts_file": 1},
               {"tabbar_accounts": "some"}, {"tabbar_accounts": 1}, {"tabbar_accounts": None}, {"tabbar_accounts": ["all"]},
               {"tabbar_accounts": "Labeled"}, {"tabbar_current": "no"}, {"tabbar_current": 0}, {"tabbar_current": None},
               {"tabbar_separator": 1}, {"tabbar_separator": None}, {"tabbar_separator": True}, {"tabbar_separator": ["|"]},
               {"tabbar_separator": ""}, {"tabbar_separator": " \t "}, {"tabbar_separator": "x" * 9},
               {"tabbar_separator_color": 256}, {"tabbar_separator_color": -1}, {"tabbar_separator_color": True},
               {"tabbar_separator_color": None}, {"tabbar_separator_color": "250"}, {"tabbar_separator_color": 250.0}]
        for sl in bad:
            with self.subTest(sl=sl):
                self.cfg.write_text(json.dumps({"statusline": sl}))
                with self.assertRaises(ValueError):
                    load_statusline_config(self.env)

    def test_tabbar_accounts_and_current_values(self):
        self.cfg.write_text(json.dumps({"statusline": {"tabbar_accounts": "labeled", "tabbar_current": False}}))
        for c in (load_statusline_config(self.env), TU.load_conf(self.env)):
            self.assertEqual((c["tabbar_accounts"], c["tabbar_current"]), ("labeled", False))
        self.cfg.write_text("{}")
        c = load_statusline_config(self.env)
        self.assertEqual((c["tabbar_accounts"], c["tabbar_current"]), ("all", True))
        # 誤りは「知らない項目」ではなく、値の検査で出る
        for key, v in (("tabbar_accounts", "some"), ("tabbar_accounts", None), ("tabbar_current", "no"), ("tabbar_current", None)):
            with self.subTest(key=key, v=v):
                self.cfg.write_text(json.dumps({"statusline": {key: v}}))
                with self.assertRaisesRegex(ValueError, f"statusline\\.{key} は"):
                    load_statusline_config(self.env)

    def test_account_email_label_values(self):
        self.cfg.write_text("{}")
        c = load_statusline_config(self.env)
        self.assertEqual((c["account_email_labels"], c["account_email_label_width"]), (True, 10))
        self.cfg.write_text(json.dumps({"statusline": {"account_email_labels": False, "account_email_label_width": 2}}))
        for c in (load_statusline_config(self.env), TU.load_conf(self.env)):
            self.assertEqual((c["account_email_labels"], c["account_email_label_width"]), (False, 2))
        self.cfg.write_text(json.dumps({"statusline": {"account_email_label_width": 32}}))
        self.assertEqual(load_statusline_config(self.env)["account_email_label_width"], 32)
        for key, v in (("account_email_labels", None), ("account_email_labels", "no"), ("account_email_labels", 0),
                       ("account_email_label_width", 1), ("account_email_label_width", 33), ("account_email_label_width", 10.0),
                       ("account_email_label_width", True), ("account_email_label_width", None), ("account_email_label_width", "10")):
            with self.subTest(key=key, v=v):
                self.cfg.write_text(json.dumps({"statusline": {key: v}}))
                with self.assertRaisesRegex(ValueError, f"statusline\\.{key} は"):
                    load_statusline_config(self.env)

    def test_tabbar_separator_values(self):
        self.cfg.write_text(json.dumps({"statusline": {"tabbar_separator": "  ", "tabbar_separator_color": 0}}))
        for c in (load_statusline_config(self.env), TU.load_conf(self.env)):
            self.assertEqual((c["tabbar_separator"], c["tabbar_separator_color"]), ("  ", 0))
        self.cfg.write_text(json.dumps({"statusline": {"tabbar_separator": " | ", "tabbar_separator_color": 255}}, ensure_ascii=False))
        c = load_statusline_config(self.env)
        self.assertEqual((c["tabbar_separator"], c["tabbar_separator_color"]), (" | ", 255))
        self.cfg.write_text("{}")
        c = load_statusline_config(self.env)
        self.assertEqual((c["tabbar_separator"], c["tabbar_separator_color"]), (" ┃ ", 250))
        for key, v in (("tabbar_separator", ""), ("tabbar_separator", 1), ("tabbar_separator_color", 256),
                       ("tabbar_separator_color", False)):
            with self.subTest(key=key, v=v):
                self.cfg.write_text(json.dumps({"statusline": {key: v}}))
                with self.assertRaisesRegex(ValueError, f"statusline\\.{key} は"):
                    load_statusline_config(self.env)
                self.assertEqual(TU.load_conf(self.env)[key], DEFAULT_STATUSLINE[key])  # タブバーは既定で出す

    def test_broken_config_falls_back_to_defaults_for_display(self):
        self.cfg.write_text("{broken")
        self.assertEqual(TU.load_conf(self.env)["tabbar_window"], "seven_day")
        # 誤った値も、タブバーは既定で出す（"labeled" に絞らず、いまの側も見分ける）
        self.cfg.write_text(json.dumps({"statusline": {"tabbar_accounts": "some", "tabbar_current": False}}))
        c = TU.load_conf(self.env)
        self.assertEqual((c["tabbar_accounts"], c["tabbar_current"]), ("all", True))


# ---- kitty/tab_bar.py（kitty の型は偽物） ---------------------------------------------

class FakeCursor:
    def __init__(self):
        self.x, self.y, self.fg, self.bg, self.bold, self.italic = 0, 0, 0, 0, False, False


class FakeScreen:
    def __init__(self, columns, fail_after=None):
        self.columns = columns
        self.cursor = FakeCursor()
        self.cells = [" "] * columns
        self.sgr = []
        self.fail_after = fail_after  # この桁より右に描こうとしたら例外（描いている途中の失敗）

    def draw(self, text):
        if self.fail_after is not None and self.cursor.x > self.fail_after:
            raise RuntimeError("draw")
        for ch in text:
            if self.cursor.x >= self.columns:
                raise AssertionError("右端を越えて描いた")
            self.cells[self.cursor.x] = ch
            self.cursor.x += 1

    def apply_sgr(self, s):
        self.sgr.append(s)

    def line(self):
        return "".join(self.cells)


class FakeDrawData:
    def __init__(self, edge="top", os_window_id=1):
        self.tab_bar_edge = edge
        self.os_window_id = os_window_id


class FakeOpts:
    def __init__(self, align="start", style="custom"):
        self.tab_bar_align = align
        self.tab_bar_style = style
        self.foreground = 0xFCFCFC  # kitty の Color は int() で 0xRRGGBB


class Extra:
    def __init__(self, for_layout=False):
        self.for_layout = for_layout


class OldExtra:
    """for_layout の無い古い kitty の ExtraData。"""


class TM:
    def __init__(self, wid, marked):
        self.os_window_id, self.marked = wid, marked

    def mark_tab_bar_dirty(self):
        self.marked.append(self.os_window_id)


class TabBarSkin(Env):
    def setUp(self):
        super().setUp()
        sys.modules.pop("claude_kitty_tab_bar_state", None)
        self.addCleanup(sys.modules.pop, "claude_kitty_tab_bar_state", None)
        loader = importlib.machinery.SourceFileLoader("claude_kitty_tab_bar", str(TAB_BAR))
        self.m = importlib.util.module_from_spec(importlib.util.spec_from_loader("claude_kitty_tab_bar", loader))
        loader.exec_module(self.m)
        self.timers = []
        self.opts = FakeOpts()

        def fade(draw_data, screen, tab, before, max_tab_length, index, is_last, extra_data):
            screen.draw(f" {tab} ")
            end = screen.cursor.x
            screen.draw(" ")
            return end
        self.m.draw_tab_with_fade = fade
        self.m.wcswidth = TU.text_width
        self.m.get_options = lambda: self.opts
        self.m.add_timer = lambda cb, iv, rep: self.timers.append((cb, iv, rep)) or 7
        self.m.remove_timer = lambda tid: self.timers.clear()
        self.logged = []
        self.m.log_error = self.logged.append
        old = dict(os.environ)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(old)))
        os.environ.update(self.env)
        self.path.parent.mkdir(parents=True)
        self.path.write_text(json.dumps(doc(UB, (UA, 41.23, 4102444800), (UB, 12, 4102444800))))

    def draw(self, columns=60, tabs=("t1", "t2"), edge="top", for_layout=False, wid=1, extra=None, fail_after=None):
        s = FakeScreen(columns, fail_after)
        ends = [self.m.draw_tab(FakeDrawData(edge, wid), s, t, s.cursor.x, 99, i + 1, i == len(tabs) - 1,
                                extra or Extra(for_layout))
                for i, t in enumerate(tabs)]
        return s, ends

    def test_right_aligned_after_last_tab(self):
        s, ends = self.draw()
        line = s.line()
        self.assertTrue(line.startswith(" t1   t2  "))
        self.assertRegex(line, r"A \d+d\d+h 41\.2% ┃ B \d+d\d+h 12% $")  # 最後の桁は空ける
        self.assertEqual(s.cursor.x, 59)  # kitty はカーソルの桁から右を消す: 空けた最後の桁だけ
        self.assertEqual(ends, [4, 9])    # タブの範囲（クリックの当たり）は右の文字を含めない
        self.assertEqual(s.sgr[-1], "0")
        # 色: いまの側（B）は kitty の foreground で太字、ほかの側（A）は灰 244
        self.assertIn("0;1;38;2;252;252;252", s.sgr)
        self.assertIn("0;38;5;244", s.sgr)
        self.assertEqual(len(self.timers), 1)
        self.assertEqual(self.timers[0][1:], (self.m.REFRESH_SEC, True))
        self.draw()
        self.assertEqual(len(self.timers), 1)  # 描くたびにタイマーを増やさない

    def test_not_drawn_for_layout_vertical_or_aligned(self):
        s, _ = self.draw(for_layout=True)
        self.assertEqual(s.line().rstrip(), " t1   t2")
        self.assertEqual(s.cursor.x, 10)  # 測る呼び出しでは、最後のタブの幅に右の文字を数えない
        for edge in ("left", "right"):
            self.assertEqual(self.draw(edge=edge)[0].line().rstrip(), " t1   t2")
        for align in ("center", "end"):
            self.opts = FakeOpts(align=align)
            self.assertEqual(self.draw()[0].line().rstrip(), " t1   t2")

    def test_short_form_then_nothing_when_narrow(self):
        s, _ = self.draw(columns=27)
        self.assertEqual(s.line(), " t1   t2" + " " * 5 + "A 41% ┃ B 12% ")  # 空き 14 桁（27 - 最後の 1 - タブ 10 - 間 2）
        s, _ = self.draw(columns=20)
        self.assertEqual(s.line().rstrip(), " t1   t2")

    def test_missing_or_broken_file_draws_tabs_only(self):
        for content in (None, "{broken", json.dumps({"version": 9})):
            with self.subTest(content=content):
                if content is None:
                    self.path.unlink()
                else:
                    self.path.write_text(content)
                s, ends = self.draw()
                self.assertEqual(s.line().rstrip(), " t1   t2")
                self.assertEqual(ends, [4, 9])
                if content is None:
                    self.path.write_text("{}")

    def test_reads_file_only_when_changed(self):
        calls = []
        tu = self.m._lib()
        orig = tu.load_doc
        self.addCleanup(setattr, tu, "load_doc", orig)
        tu.load_doc = lambda p: calls.append(p) or orig(p)
        self.draw()
        self.draw()
        self.assertEqual(len(calls), 1)
        self.path.write_text(json.dumps(doc(UA, (UA, 50, None))))
        os.utime(self.path, ns=(1, 1))
        s, _ = self.draw()
        self.assertEqual(len(calls), 2)
        self.assertIn("A 50%", s.line())

    def test_old_kitty_extra_data_without_for_layout(self):
        s, _ = self.draw(extra=OldExtra())
        self.assertIn("B ", s.line())
        self.assertEqual(self.logged, [])

    def test_exception_while_drawing_restores_cursor_and_logs_once(self):
        s, ends = self.draw(fail_after=40)  # 右の文字の途中（カーソルを右へ動かしたあと）で失敗
        self.assertEqual(ends, [4, 9])
        self.assertEqual(s.cursor.x, 10)  # kitty がここから右を消すので、描きかけは残らない
        self.assertEqual(s.sgr[-1], "0")
        self.draw(fail_after=40)
        self.assertEqual(len(self.logged), 1)
        self.assertIn("RuntimeError", self.logged[0])

    def test_exception_keeps_tabs(self):
        def boom(*a):
            raise RuntimeError("x")
        tu = self.m._lib()
        orig = tu.render
        self.addCleanup(setattr, tu, "render", orig)
        tu.render = boom
        s, ends = self.draw()
        self.assertEqual(ends, [4, 9])
        self.assertEqual(s.cursor.x, 10)  # 右へ動かしたカーソルを戻す（kitty がそこから右を消す）

    def test_timer_marks_dirty_only_when_text_changes(self):
        marked = []
        tms = [TM(1, marked), TM(2, marked), TM(3, marked)]

        class Boss:
            all_tab_managers = tms
        self.m.get_boss = lambda: Boss()
        self.draw(wid=1)
        self.draw(columns=36, wid=2)  # 窓ごとに空きが違う（2 は短い形）。3 はまだ描いていない
        self.m.tick(7)
        self.assertEqual(marked, [])
        self.path.write_text(json.dumps(doc(UB, (UA, 41.23, 4102444800), (UB, 13, 4102444800))))
        os.utime(self.path, ns=(2, 2))
        self.m.tick(7)
        self.assertEqual(marked, [1, 2])  # 描いていない窓は触らない
        marked.clear()
        self.draw(wid=1)
        self.m.tick(7)
        self.assertEqual(marked, [2])  # 描き直した窓 1 は同じ文字、窓 2 は古いまま
        self.opts = FakeOpts(style="fade")  # custom をやめたらタイマーを止める
        self.m.tick(7)
        self.assertEqual(self.timers, [])

    def test_window_not_drawn_is_forgotten(self):
        marked = []

        class Boss:
            all_tab_managers = [TM(1, marked)]
        self.m.get_boss = lambda: Boss()
        self.draw(wid=1)
        self.assertIn(1, self.m._state().drawn)
        self.opts = FakeOpts(align="center")  # この窓では描かなくなった
        self.draw(wid=1)
        self.assertNotIn(1, self.m._state().drawn)
        self.opts = FakeOpts()
        self.path.write_text(json.dumps(doc(UA, (UA, 77, None))))
        os.utime(self.path, ns=(3, 3))
        self.m.tick(7)
        self.assertEqual(marked, [])  # 描いていない窓に描き直しを頼まない
        self.draw(wid=1, edge="left")
        self.assertNotIn(1, self.m._state().drawn)

    def test_tick_does_nothing_before_first_draw(self):
        calls = []
        self.m.get_boss = lambda: calls.append(1)
        self.m.tick(7)
        self.assertEqual(calls, [])
        self.assertEqual(self.logged, [])

    def test_timer_calls_latest_code(self):
        self.draw()
        cb = self.timers[0][0]
        got = []
        self.m._state().tick = got.append  # 設定の読み直しでこのファイルが読み直されたときの差し替え
        cb(7)
        self.assertEqual(got, [7])
        loader = importlib.machinery.SourceFileLoader("claude_kitty_tab_bar_again", str(TAB_BAR))
        m2 = importlib.util.module_from_spec(importlib.util.spec_from_loader("claude_kitty_tab_bar_again", loader))
        loader.exec_module(m2)
        self.assertIs(self.m._state().tick, m2.tick)  # 読み直すだけで、動いているタイマーの先が新しいコードになる

    def test_name_clash_disables_lib(self):
        import types
        fake = types.ModuleType("config")
        fake.__file__ = str(self.d / "other" / "config.py")
        real = sys.modules["config"]
        self.addCleanup(sys.modules.__setitem__, "config", real)
        sys.modules["config"] = fake
        self.assertIsNone(self.m._lib())
        self.assertEqual(self.m._pieces(80), [])
        self.assertEqual(len(self.logged), 1)
        self.assertIn("config", self.logged[0])
        s, _ = self.draw()
        self.assertEqual(s.line().rstrip(), " t1   t2")

    def test_sys_path_restored_after_import(self):
        before = list(sys.path)
        self.assertIs(self.m._lib(), TU)
        self.assertEqual(sys.path, before)

    def test_lib_not_found_when_copied(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        copy = Path(tmp.name) / "kitty" / "tab_bar.py"
        copy.parent.mkdir()
        copy.write_text(TAB_BAR.read_text())
        sys.modules.pop("claude_kitty_tab_bar_state", None)
        loader = importlib.machinery.SourceFileLoader("claude_kitty_tab_bar_copy", str(copy))
        m = importlib.util.module_from_spec(importlib.util.spec_from_loader("claude_kitty_tab_bar_copy", loader))
        loader.exec_module(m)
        self.assertIsNone(m._lib())
        self.assertEqual(m._pieces(80), [])

    def test_lib_found_through_symlink(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        link = Path(tmp.name) / "tab_bar.py"
        link.symlink_to(TAB_BAR)
        sys.modules.pop("claude_kitty_tab_bar_state", None)
        loader = importlib.machinery.SourceFileLoader("claude_kitty_tab_bar_link", str(link))
        m = importlib.util.module_from_spec(importlib.util.spec_from_loader("claude_kitty_tab_bar_link", loader))
        loader.exec_module(m)
        self.assertIs(m._lib(), TU)

    def test_compiles(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        py_compile.compile(str(TAB_BAR), cfile=str(Path(tmp.name) / "t.pyc"), doraise=True)


class ResponseTime(unittest.TestCase):
    """last_response_at: 会話の記録の末尾から、最後に API の応答を受けた時刻を読む。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.p = Path(self.tmp.name) / "t.jsonl"

    def tearDown(self):
        self.tmp.cleanup()

    def put(self, *lines):
        self.p.write_bytes(b"".join((x if isinstance(x, bytes) else json.dumps(x).encode()) + b"\n" for x in lines))
        return str(self.p)

    def test_lines_after_the_response(self):
        p = self.put(response(NOW - 50), response(NOW), {"type": "user", "timestamp": iso(NOW + 5)},
                     {"type": "system", "subtype": "stop_hook_summary", "timestamp": iso(NOW + 6)},
                     {"type": "attachment", "timestamp": iso(NOW + 7)}, {"type": "last-prompt"}, b"{broken")
        self.assertEqual(TU.last_response_at(p), NOW)

    def test_synthetic_and_other_lines_do_not_count(self):
        for bad in (response(NOW + 9, message={"model": "<synthetic>", "usage": {"input_tokens": 0}}),
                    response(NOW + 9, isApiErrorMessage=True),
                    response(NOW + 9, isSidechain=True),
                    response(NOW + 9, message={"model": "claude-test"}),
                    response(NOW + 9, message={"usage": {"input_tokens": 1}}),
                    response(NOW + 9, type="user", message={"role": "assistant", "model": "claude-test",
                                                            "usage": {"input_tokens": 1}}),
                    response(NOW + 9, timestamp="garbage"),
                    response(NOW + 9, timestamp="2026-12-13T00:00:00"),  # 時差が無い
                    response(NOW + 9, timestamp=NOW + 9)):
            with self.subTest(bad=bad):
                self.assertEqual(TU.last_response_at(self.put(response(NOW), bad)), NOW)

    def test_first_line_of_partial_read_is_dropped(self):
        late = json.dumps(response(NOW + 9)).encode()
        user = json.dumps({"type": "user"}).encode()
        p = self.put(response(NOW), b"XXXX" + late, user)
        self.assertEqual(TU.last_response_at(p, tails=(len(late) + len(user) + 2, 10 ** 6)), NOW)

    def test_second_tail_and_not_found(self):
        pad = [{"type": "user", "pad": "x" * 100}] * 5
        p = self.put(response(NOW), *pad)
        self.assertEqual(TU.last_response_at(p, tails=(200, 2000)), NOW)
        self.assertIsNone(TU.last_response_at(p, tails=(200, 400)))
        self.assertIsNone(TU.last_response_at(self.put({"type": "user"})))
        self.assertIsNone(TU.last_response_at(self.put()))
        for bad in (None, "", 3, str(Path(self.tmp.name) / "gone.jsonl"), self.tmp.name):
            with self.subTest(bad=bad):
                self.assertIsNone(TU.last_response_at(bad))

    def test_reads_z_like_python_3_9(self):
        """Python 3.9・3.10 の fromisoformat（末尾の Z を読めない。小数は 3 桁か 6 桁だけ）に見立てても読める。"""
        real = TU.datetime

        class Old(real):
            @classmethod
            def fromisoformat(cls, s):
                frac = s.split(".", 1)[1][:-6] if "." in s and s[-6] in "+-" else None
                if s.endswith(("Z", "z")) or (frac is not None and len(frac) not in (3, 6)):
                    raise ValueError(s)
                return real.fromisoformat(s)

        p = self.put(response(NOW + 0.302), {"type": "user"})
        self.assertTrue(json.loads(Path(p).read_text().split("\n")[0])["timestamp"].endswith(".302Z"))
        with mock.patch.object(TU, "datetime", Old):
            self.assertAlmostEqual(TU.last_response_at(p), NOW + 0.302, places=3)
            self.assertIsNone(TU.last_response_at(self.put(response(NOW, timestamp="2026-12-13T00:00:00.3Z"))))

    def test_default_tails_read_up_to_1mb(self):
        """既定: 末尾 64 KB に無ければ 1 MB まで読む（大きなツールの結果が後ろに続く記録）。1 MB の外なら分からない。"""
        big = {"type": "user", "pad": "x" * (100 * 1024)}
        self.assertEqual(TU.last_response_at(self.put(response(NOW), *[big] * 3)), NOW)  # 300 KB 後ろ
        self.assertIsNone(TU.last_response_at(self.put(response(NOW), *[big] * 11)))  # 1.1 MB 後ろ

    def test_file_mtime_is_not_used(self):
        p = self.put(response(NOW))
        os.utime(p, (NOW + 999, NOW + 999))
        self.assertEqual(TU.last_response_at(p), NOW)


if __name__ == "__main__":
    unittest.main()
