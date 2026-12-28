#!/usr/bin/env python3
"""claude-roster restart --outdated（版の古いセッションを 1 人ずつ開き直す）の単体テスト（本物の kitty も claude も使わない）。

  python3 tests/restart_outdated_test.py

部品は restart_self_test の LiveBase（偽の kitty・claude-relay・notify-send、本物の claude-wait）。ここでは偽の claude に版を持たせ、
偽の kitten に入力欄の画面を返させる。
"""
import isolate  # noqa: F401  本物の KWin・kitty に届かないように、ほかより先に
import ast
import json
import os
import signal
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
sys.path.insert(0, str(Path(__file__).resolve().parent))
import config as C  # noqa: E402
import proc as P  # noqa: E402
import restart_self_test as base  # noqa: E402
import rollout as RO  # noqa: E402
import waits as W  # noqa: E402
from reboot_test import load_roster_bin  # noqa: E402
from roster_test import FAKE_CLAUDE, asked  # noqa: E402

OLD, NEW, NEWER = "2.1.1", "2.1.2", "2.1.3"
NB = "\u00a0"
LINE = "\x1b[m\x1b[38:2:136:136:136m" + "─" * 40


def screen(prompt=f"\x1b[m❯{NB}", *more):
    """本物の画面の下の方と同じ形（上の罫線には会話の名前が入る）。"""
    return "\n".join(["❯ 前に送った文", "● 返答", LINE[:-9] + " worker ──", prompt, *more, LINE, "  状態の行", ""])


EMPTY = screen()
DRAFT = screen(f"\x1b[m❯{NB}SECRET-DRAFT")
HINT = screen(f"\x1b[m❯{NB}\x1b[22;2m薄い字の提案")
TRUST = "\n".join([LINE, " このフォルダを信頼しますか", "", " ❯ 1. はい", "   2. いいえ", "", " Enter で決定"])

# 版つきの偽の claude: --version は、そのフォルダの .version（無ければ $FAKE_VERSION）の中身。記録にも起動したときの版を書く
VERSIONED = FAKE_CLAUDE.replace("sid=$2; model=\"\"", r"""
v=$(cat ./.version 2>/dev/null || cat "$FAKE_VERSION")
if [ "$1" = --version ]; then echo "$PWD" >> "$FAKE_LOGDIR/version.log"; [ -n "$v" ] || exit 1; echo "$v (Claude Code)"; exit 0; fi
[ -s "$FAKE_LOGDIR/open-as" ] && v=$(cat "$FAKE_LOGDIR/open-as")
[ -s "$FAKE_START_DELAY_FILE" ] && sleep "$(cat "$FAKE_START_DELAY_FILE")"
sid=$2; model=""
""", 1).replace(
    '''"$([ -n "$nm" ] && printf ',"name":"%s"' "$nm")" >''', '''",\\"version\\":\\"$v\\"" >''')

KITTEN = r"""#!/bin/sh
case " $* " in *" get-text "*)
  for a in "$@"; do case "$a" in id:*) n=${a#id:};; esac; done
  echo "get-text $n" >> "$FAKE_LOGDIR/text.log"
  cat "$FAKE_LOGDIR/screen-$n" 2>/dev/null || cat "$FAKE_LOGDIR/screen"
  at=on-text; . "$(dirname "$0")/at-last"
  exit 0;;
esac
"$(dirname "$0")/kitten-flaky" "$@"; rc=$?
case " $* " in *" ls "*) at=on-ls; . "$(dirname "$0")/at-last";; esac
exit $rc
"""

# 続きの指示（.next）があり、まだ止めていない間 = 止める直前の最後の確認の中。そのときに $FAKE_LOGDIR/$at の文を 1 回だけ動かす
# （「. ファイル 引数」の引数は dash では渡らないので、変数で渡す）
AT_LAST = r"""f="$FAKE_LOGDIR/$at"
if [ -f "$f" ] && ls "$XDG_RUNTIME_DIR"/claude-wait/*.next > /dev/null 2>&1; then mv "$f" "$f.ran"; . "$f.ran"; fi
"""


class Input(unittest.TestCase):
    """入力欄の行の読み方（受入 7・21）。"""

    def test_empty_and_hint(self):
        for text in (EMPTY, HINT, screen(f"\x1b[m\x1b[38:2:168:168:168m❯{NB}"), screen(f"\x1b[38;5;2m❯\x1b[0m{NB}\x1b[2mhint\x1b[22m "),
                     EMPTY.replace("\n", "\r\n"), screen(f"\x1b]8;;http://x\x1b\\❯{NB}\x1b]8;;\x07")):
            self.assertEqual(RO.input_state(text), "empty", repr(text))

    def test_draft(self):
        for p in ("abc", "\x1b[1mabc", "\x1b[38;2;1;2;3mabc", "\x1b[38;5;2mabc", "\x1b[38:2:1:2:3mabc", "\x1b[2mhint\x1b[22mabc",
                  "\x1b[2mhint\x1b[mabc", "1. a"):
            self.assertEqual(RO.input_state(screen(f"\x1b[m❯{NB}{p}")), "draft", repr(p))

    def test_unknown(self):
        multi = screen(f"❯{NB}一行目", "  二行目")
        bang = EMPTY.replace(f"\x1b[m❯{NB}", "\x1b[m! ls")
        for text in ("", None, "$ ", multi, bang, TRUST, f"❯{NB}", screen(f"❯{NB}", "  二行目だけ")):
            self.assertEqual(RO.input_state(text), "unknown", repr(text))

    def test_choice_screen(self):  # 受入 20
        self.assertTrue(RO.is_choice_screen(TRUST))
        for text in (EMPTY, DRAFT, "", screen(f"❯{NB}1. 一行目", "  2. 二行目"), EMPTY.replace(f"\x1b[m❯{NB}", "\x1b[m! ls")):
            self.assertFalse(RO.is_choice_screen(text), repr(text))

    def test_back(self):  # 受入 25
        self.assertTrue(RO.back_state("busy", None))
        self.assertTrue(RO.back_state("idle", False))
        for status, scr in (("idle", True), ("idle", None), (None, False), ("waiting", False)):
            self.assertFalse(RO.back_state(status, scr), (status, scr))


def row(role, version=OLD, installed=NEW, blocked=None):
    return {"role": role, "version": version, "installed": installed, "blocked": blocked}


def people(**status):
    out = []
    for r, s in status.items():
        out.append(dict(RO.new_person(r, {}, OLD, r == "lead"), status=s))
    return out


class Decide(unittest.TestCase):
    def test_version(self):
        self.assertEqual(RO.parse_version("2.1.358 (Claude Code)\n"), "2.1.358")
        self.assertEqual(RO.parse_version("claude 2.2.0-beta.1"), "2.2.0-beta.1")
        for bad in ("", None, "error", "2.1"):
            self.assertIsNone(RO.parse_version(bad))

    def test_targets(self):  # 受入 1・19・23
        rows = [row("lead"), row("a"), row("b", NEW), row("c", blocked="claude-wait からでない", installed=None),
                row("d", NEW, None, "背景"), row("e", None), row("f", installed=None), row("g", "3.0.0", "3.0.0")]
        t, skipped, versions = RO.choose_targets(rows, "lead")
        self.assertEqual([r["role"] for r in t], ["a", "lead"])
        self.assertEqual([r for r, _ in skipped], ["c", "e", "f"])  # d は動いている版が新しい
        self.assertEqual(versions, [NEW, "3.0.0"])
        self.assertEqual(RO.choose_targets([], "lead"), ([], [], []))
        t, skipped, _ = RO.choose_targets([row("a"), row("a")], "lead")
        self.assertEqual((t, len(skipped)), ([], 2))

    def test_opened_version(self):  # 受入 19・27
        self.assertTrue(RO.opened_ok(OLD, NEW, NEW))
        self.assertTrue(RO.opened_ok(OLD, NEW, NEWER, NEWER))
        for want, opened, after in ((NEW, OLD, OLD), (NEW, NEWER, NEW), (NEW, None, None), (NEW, "1.0.0", NEWER)):
            self.assertFalse(RO.opened_ok(OLD, want, opened, after), (want, opened, after))

    def test_order(self):  # 受入 1・16
        ps = people(a="waiting", b="waiting", lead="waiting")
        a, b, lead = ps
        a["free_since"], b["free_since"], lead["free_since"] = 5, 3, 1
        self.assertIs(RO.next_person([a, b, lead], ps, 0, 3600), b)
        self.assertIsNone(RO.next_person([lead], ps, 0, 3600))      # ほかの人が待ちのまま
        self.assertIs(RO.next_person([lead], ps, 3600, 3600), lead)  # 60 分
        self.assertIs(RO.next_person([a, lead], ps, 3600, 3600), a)  # 番が来ても、空いているほかの人が先
        a["status"], b["status"] = "done", "skipped"
        self.assertIs(RO.next_person([lead], ps, 0, 3600), lead)
        self.assertIsNone(RO.next_person([], ps, 9999, 3600))

    def test_settle(self):  # 受入 17・28
        def run(*stages):
            p = people(a="running")[0]
            for s in stages:
                RO.settle(p, s, "理由", 10, 30)
            return p
        self.assertEqual(run("ok")["status"], "done")
        self.assertEqual(run("failed")["status"], "failed")
        self.assertEqual(run("changed")["status"], "skipped")
        for s in ("held", "deferred", "timeout", "busy", "unknown", "cancelled", "died"):
            p = run(s)
            self.assertEqual((p["status"], p["next_try"]), ("waiting", 40), s)
        self.assertEqual(run("died", "died")["status"], "skipped")
        self.assertEqual(run("died", "held", "died")["status"], "waiting")  # 続けてでない

    def test_result_line(self):
        ps = people(a="done", b="waiting", c="failed", lead="waiting")
        ps[2]["why"] = "戻らない"
        ps[0]["mark_lost"] = True
        line = RO.result_line(ps, "failed", "戻らない", [("z", "背景")], True, [NEW])
        for x in ("夜の自動", NEW, "済み 1", "飛ばした 1: z（背景）", "失敗: c（戻らない）", "手を付けていない 2: b、lead", "待ちが外れた: a"):
            self.assertIn(x, line)
        self.assertNotIn("\n", line)
        RO.close(ps, "failed")
        self.assertEqual(ps[1]["status"], "waiting")
        ps[1]["why"] = "打ちかけ"
        RO.close(ps, "limit")
        self.assertIn("b（打ちかけ）", RO.result_line(ps, "limit", None))

    def test_night(self):  # 受入 9・18
        self.assertEqual(RO.night_word("sleep", 5.0, None, 1), "night")
        self.assertEqual(RO.night_word("sleep", 5.0, 5.0, 0), "paused")
        for rc in (2, None, 127):
            self.assertEqual(RO.night_word("sleep", 5.0, 5.0, rc), "paused")  # 読めないときは止めない
        for mode, since, plan in (("active", 5.0, None), ("sleep", None, None), ("sleep", 6.0, 5.0), (None, 5.0, None)):
            self.assertEqual(RO.night_word(mode, since, plan, 1), "day")
        self.assertTrue(RO.may_start_night(None, 5.0))
        self.assertFalse(RO.may_start_night({"since": 5.0}, 5.0))
        self.assertTrue(RO.may_start_night({"since": 4.0}, 5.0))
        self.assertIsNone(RO.night_report(None))
        self.assertIsNone(RO.night_report({"ended": None, "line": None}))
        self.assertEqual(RO.night_report({"ended": 1, "line": "x"}), "x")

    def test_failed_versions(self):  # 受入 9
        self.assertEqual(RO.failed_after(["1.0.0"], people(a="failed"), [], NEW), ["1.0.0", NEW])
        self.assertEqual(RO.failed_after(["1.0.0", NEW], people(a="done"), [NEW], NEW), ["1.0.0"])
        self.assertEqual(RO.drop_failed([row("a"), row("b", installed=NEWER)], [NEW])[0]["role"], "b")

    def test_config(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "c.json"
            for body, want in (({}, None), ({"roster": {"outdated": {"hold_cmd": "x y"}}}, "x y")):
                f.write_text(json.dumps(body))
                self.assertEqual(C.load_roster_config({}, f)["outdated"]["hold_cmd"], want)
            for bad in ([], {"hold": "x"}, {"hold_cmd": ["x"]}, {"hold_cmd": ""}):
                f.write_text(json.dumps({"roster": {"outdated": bad}}))
                with self.assertRaises(ValueError):
                    C.load_roster_config({}, f)


class NoSignal(unittest.TestCase):
    """進行役から、合図を送る関数へたどり着けない。組の道に SIGKILL が無い（受入 6・26）。"""

    SENDERS = {"send_signal", "claude_stop", "restart_stop", "_restart_stop", "kill", "killpg"}

    def reach(self, roots):
        tree = ast.parse((ROOT / "bin/claude-roster").read_text())
        defs = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
        classes = {n.name: {m.name: m for m in n.body if isinstance(m, ast.FunctionDef)} for n in tree.body
                   if isinstance(n, ast.ClassDef)}
        todo, seen, called = [m for r in roots for m in classes[r].values()], set(), set()
        while todo:
            node = todo.pop()
            for c in ast.walk(node):
                # 呼び出しだけでなく、名前を渡すだけの形も数える
                name = c.id if isinstance(c, ast.Name) else c.attr if isinstance(c, ast.Attribute) else None
                if name is None:
                    continue
                called.add(name)
                if isinstance(c, ast.Name) and name in defs and name not in seen:
                    seen.add(name)
                    todo.append(defs[name])
        return called

    def test_coordinator_never_reaches_a_signal(self):
        called = self.reach(["Worker", "RolloutWorker"])
        self.assertIn("spawn_worker", called)  # たどれている
        self.assertEqual(called & self.SENDERS, set())

    def test_worker_sends_only_sigterm(self):
        called = self.reach(["Worker", "RestartWorker"])
        self.assertIn("send_signal", called)
        self.assertIn("SIGTERM", called)
        self.assertNotIn("SIGKILL", called)


@unittest.skipUnless(sys.platform.startswith("linux"), "偽の claude が /proc を読む")
class RolloutBase(base.LiveBase):
    ROLES = ("lead", "dev-a", "dev-b")

    def setUp(self):
        super().setUp()
        d = self.d
        (d / "bin/kitten").rename(d / "bin/kitten-flaky")
        for name, body in (("claude", VERSIONED), ("kitten", KITTEN)):
            (d / "bin" / name).write_text(body)
            (d / "bin" / name).chmod(0o755)
        (d / "bin/at-last").write_text(AT_LAST)
        (d / "bin/active").write_text('#!/bin/sh\nexit "$(cat "$FAKE_LOGDIR/active.rc")"\n')
        (d / "bin/active").chmod(0o755)
        (d / "logs/active.rc").write_text("1")
        (d / "logs/screen").write_text(EMPTY)
        self.version(OLD)
        self.env.update(FAKE_VERSION=str(d / "version"), XDG_STATE_HOME=str(d / "state"), CLAUDE_ROSTER_ACTIVE_CMD=str(d / "bin/active"),
                        CLAUDE_ROSTER_ROLLOUT_POLL="0.1", CLAUDE_ROSTER_ROLLOUT_RETRY="0.4", CLAUDE_ROSTER_ROLLOUT_CACHE="0.2",
                        CLAUDE_ROSTER_ROLLOUT_ALIVE="0.5", CLAUDE_ROSTER_ROLLOUT_BACK_WAIT="4", CLAUDE_ROSTER_ROLLOUT_STEP="3",
                        CLAUDE_ROSTER_ROLLOUT_GONE="3", CLAUDE_ROSTER_RESTART_SETTLE="0.1", CLAUDE_ROSTER_RESTART_LOCK_WAIT="0.2")
        # base の kitty は、上の環境が入る前に起こしている（作業プロセスの環境の土台になる）
        (d / "rt" / f"kitty-{self.kitty.pid}").unlink()
        self.kitty = self.spawn(["sleep", "300"])
        (d / "rt" / f"kitty-{self.kitty.pid}").write_text("")

    # ---- 部品 ----

    def config(self, guard=(), **roster):
        (self.d / "config.json").write_text(json.dumps(
            {"view": {"left": "lead", "max_rows": None, "guard": list(guard)}, "roster": roster, "mode": {"role": "lead"}}))

    def version(self, v, folder=None):
        (self.d / "version" if folder is None else folder / ".version").write_text(v)

    def write_ls(self, **kw):
        super().write_ls(**kw)
        if "lead" in self.panes:  # base は中身の無い lead のペインを足す
            data = json.loads((self.d / "ls.json").read_text())
            tab = data[0]["tabs"][0]
            tab["windows"] = tab["windows"][1:]
            (self.d / "ls.json").write_text(json.dumps(data))

    def open_all(self, *roles, status="idle"):
        for r in roles or self.ROLES:
            self.open_pane(r, status=status)
        self.version(NEW)

    def wid(self, role):
        return self.panes[role]["wid"]

    def screen_file(self, role):
        return str(self.d / "logs" / f"screen-{self.wid(role)}")

    def screen(self, role, text):
        f = self.screen_file(role)
        Path(f + ".tmp").write_text(text)
        os.replace(f + ".tmp", f)

    def outdated(self, *args, ok=(0,), me=None):
        return self.roster("restart", "--outdated", *args, ok=ok, me=me)

    def batches(self):
        return [json.loads(f.read_text() or "{}") for f in sorted(self.d.glob("rt/claude-roster/restart-batch-*.state.json"))]

    def batch_end(self, n=1, t=40):
        def ended():
            done = [b for b in self.batches() if b.get("phase") == "done"]
            return len(done) >= n and done[-1]
        return self.wait_until(ended, t=t, what=f"組 {n} の終わり")

    def status_of(self, b):
        return {p["role"]: p["status"] for p in b["people"]}

    def why_of(self, role):
        return next((p["why"] or "" for b in self.batches()[-1:] for p in b.get("people", []) if p["role"] == role), "")

    def wait_why(self, role, word):
        self.wait_until(lambda: word in self.why_of(role), what=f"{role} が「{word}」で待つ")

    def terms(self):
        by = {s: r for r, s in self.sid.items()}
        return [by[x.split()[1]] for x in self.lines() if x.startswith("term ")]

    def marks(self):
        return [json.loads(f.read_text()) for f in sorted(self.d.glob("rt/claude-roster/restart-*.stopping"))]

    def relayed(self):
        return self.logged("claude-relay").count("---")

    def refresh(self):
        """開き直したあとの前面の pid を、偽の ls に反映する。"""
        for r in self.panes:
            js = self.session(r)
            if js:
                self.panes[r]["front"] = js["pid"]
        self.write_ls()

    def mode(self, mode, since):
        f = self.d / "state/claude-kitty/mode.json"
        f.parent.mkdir(parents=True, exist_ok=True)
        tmp = f.with_suffix(".tmp")
        tmp.write_text(json.dumps({"mode": mode, "since": since}))
        os.replace(tmp, f)

    def send_during(self, what, role):
        """止める直前の確認の what（on-ls・on-text・on-state）を答えた瞬間に、人が送信して busy になる。"""
        f = self.d / "sessions" / f"{self.panes[role]['front']}.json"
        (self.d / "logs" / what).write_text(f"sed 's/\"status\": *\"idle\"/\"status\":\"busy\"/' '{f}' > '{f}.tmp' && mv '{f}.tmp' '{f}'\n")

    def failed_versions(self):
        return json.loads((self.d / "state/claude-kitty/restart-outdated.json").read_text())["failed_versions"]

    def coordinator(self):
        return self.batches()[-1]["pid"]

    def fresh(self, *roles, busy=()):
        """新しい会話の偽の claude を、古い版で開き直す（1 つの試験で何度も試すため）。"""
        self.sid = {r: str(uuid.uuid4()) for r in self.ROLES}
        self.panes.clear()
        self.version(OLD)
        self.open_all(*roles)
        for r in busy:
            self.set_session(r, status="busy")

    def kill_reopened(self, role):
        self.wait_until(lambda: f"term {self.sid[role]}" in self.lines(), what="止めた")
        pid = self.wait_until(lambda: (self.session(role) or {}).get("version") == NEW and self.session(role)["pid"], what="開き直した")
        time.sleep(0.8)  # 専用のプロセスが、開き直したのを見つける（restart_stop は 0.5 秒ごと）
        os.kill(pid, signal.SIGKILL)


class Manual(RolloutBase):
    def test_everyone_one_by_one_lead_last(self):  # 受入 1・2・3・6・14'
        self.open_all()
        other = self.spawn(["sleep", "300"])
        pids = {self.panes[r]["front"] for r in self.ROLES}
        out = self.outdated(me="dev-a").stdout
        self.assertIn(f"dev-a: {OLD} → {NEW}", out)
        self.assertLess(out.index("dev-b:"), out.index("lead:"))
        b = self.batch_end()
        self.assertEqual(self.status_of(b), dict.fromkeys(self.ROLES, "done"))
        self.assertEqual(self.terms()[-1], "lead")
        self.assertEqual(sorted(self.terms()), sorted(self.ROLES))
        seq = [x.split()[0] for x in self.lines()[3:]]
        self.assertEqual(seq, ["term", "start"] * 3)  # 1 人が戻ってから次の人を止める
        for r in self.ROLES:
            js = self.session(r)
            work = os.path.realpath(self.d / "work")  # TMPDIR がリンクを通っていても、claude の $PWD は実体
            self.assertEqual((js["version"], os.path.realpath(js["cwd"])), (NEW, work))
            opened = [x.split(" cwd=") for x in self.lines()[3:] if x.startswith(f"start {self.sid[r]} ")]
            self.assertEqual([(a, os.path.realpath(b)) for a, b in opened], [(f"start {self.sid[r]} model=opus", work)])
            self.assertIsNone(self.panes[r]["wait"].poll())  # 同じ claude-wait = 同じペイン
        self.assertEqual({m["pid"] for m in self.marks()}, pids)  # 合図の相手は、計画の pid だけ
        self.assertIsNone(other.poll())
        log = self.logged("claude-relay")
        self.assertEqual(log.count("---"), 1)
        self.assertIn("send local/lead -", log)
        self.assertIn("済み 3", log)
        self.assertIn("終わった", self.outdated("--status").stdout)
        self.refresh()
        self.assertIn(f"全員が {NEW}", self.outdated().stdout)

    def test_dry_run_leaves_nothing(self):  # 受入 1・23
        self.open_all()
        self.set_session("dev-b", version=NEW)
        other = self.panes["dev-a"]["wait"]
        self.panes["dev-a"]["wait"] = self.spawn(["sleep", "300"])
        self.write_ls()
        out = self.outdated("--dry-run").stdout
        self.assertIn(f"lead: {OLD} → {NEW}", out)
        self.assertIn("飛ばす: dev-a（", out)
        self.assertIn("claude-wait から開かれていない", out)
        self.assertNotIn("dev-b", out)
        self.panes["dev-a"]["wait"] = other
        self.set_session("dev-a", kind="bg")
        self.set_session("lead", cwd=str(self.d / "nope"))
        self.write_ls()
        out = self.outdated("--dry-run").stdout
        self.assertIn("飛ばす: dev-a（背景", out)
        self.assertIn("飛ばす: lead（フォルダが無い", out)
        self.assertFalse((self.d / "rt/claude-roster").exists())
        self.assertFalse((self.d / "state").exists())
        self.assertEqual(self.terms(), [])

    def test_version_unreadable(self):
        self.open_all("dev-a")
        self.version("")
        self.assertIn("版を読めない", self.outdated(ok=(1,)).stderr)
        self.assertFalse(list(self.d.glob("rt/claude-roster/restart-*")))

    def test_nobody_can_be_reopened(self):  # 版を読めないのとは別
        self.open_all("dev-a")
        self.set_session("dev-a", kind="bg")
        r = self.outdated()
        self.assertIn("飛ばす: dev-a（背景", r.stdout)
        self.assertIn("開き直せる人の中に、古い版の人はいない", r.stdout)
        self.assertNotIn("版を読めない", r.stderr)

    def test_bad_arguments(self):
        for args in (["restart"], ["restart", "--night"], ["restart", "--outdated", "dev-a"], ["restart", "--outdated", "--model", "x"],
                     ["restart", "--outdated", "--status", "--cancel"], ["restart", "--outdated", "--night", "--dry-run"]):
            self.roster(*args, ok=(2,))

    def test_waits_until_free(self):  # 受入 2・5
        self.open_all("dev-a", "dev-b")
        self.set_session("dev-a", status="busy")
        self.write_state("dev-b", asked(waits={"perm:main:x": {"kind": "permission", "at": 1}}))
        self.outdated()
        self.wait_why("dev-a", "status=busy")
        self.wait_why("dev-b", "許可の確認")
        self.set_session("dev-a", status="shell")
        self.wait_why("dev-a", "status=shell")
        self.write_state("dev-a", {"state": "working", "main": True})
        self.set_session("dev-a", status="idle")
        self.wait_why("dev-a", "claude-state=working")
        self.assertEqual(self.terms(), [])
        self.write_state("dev-b", asked())
        self.wait_until(lambda: self.terms() == ["dev-b"], what="先に手の空いた dev-b")
        self.write_state("dev-a", {"state": "idle"})
        self.assertEqual(self.status_of(self.batch_end()), {"dev-a": "done", "dev-b": "done"})

    def fail_dev_a(self, i):
        """dev-a が失敗し、dev-b は手が空いても止まらず、知らせは 1 通。"""
        b = self.batch_end(i)
        self.assertEqual(self.status_of(b), {"dev-a": "failed", "dev-b": "waiting"})
        self.set_session("dev-b", status="idle")
        time.sleep(0.6)
        self.assertNotIn(f"term {self.sid['dev-b']}", self.lines())
        self.assertEqual(self.relayed(), i)
        self.assertIn("失敗: dev-a", b["line"])

    def test_opened_with_another_version(self):  # 受入 4'
        self.fresh("dev-a", "dev-b", busy=["dev-b"])
        (self.d / "logs/open-as").write_text("2.0.0")
        self.outdated()
        self.fail_dev_a(1)

    def test_stuck_at_a_choice_or_gone_at_once(self):  # 受入 4'・20
        self.env["CLAUDE_ROSTER_ROLLOUT_ALIVE"] = "2"
        self.fresh("dev-a", "dev-b", busy=["dev-b"])
        self.outdated()
        self.kill_reopened("dev-a")
        self.fail_dev_a(1)
        self.fresh("dev-a", "dev-b", busy=["dev-b"])
        self.screen("dev-a", EMPTY)
        self.hook(f"open({self.screen_file('dev-a')!r}, 'w').write({TRUST!r})\n", at="after-term")
        self.outdated()
        self.fail_dev_a(2)

    def test_changed_people_are_skipped(self):  # 受入 5
        def sleeper():
            return self.spawn(["sleep", "300"]).pid
        a = "dev-a"
        cases = {
            "会話の ID": lambda: self.set_session(a, sessionId=str(uuid.uuid4())),
            "claude": lambda: os.kill(self.panes[a]["front"], signal.SIGKILL),
            "claude-wait": lambda: (self.panes[a]["wait"].kill(), self.set_session(a, status="idle")),
            "役割の名前": lambda: (self.write_ls(rename={a: "dev-x"}), self.set_session(a, status="idle")),
            "ペイン": lambda: (self.write_ls(renumber={a: 77}), self.set_session(a, status="idle")),
            "ペインの前面": lambda: (self.panes[a].update(real=self.panes[a]["front"], front=sleeper()), self.write_ls(),
                               self.panes[a].update(front=self.panes[a]["real"]), self.set_session(a, status="idle")),
        }
        self.env["CLAUDE_ROSTER_ROLLOUT_GONE"] = "0.5"
        for i, (name, change) in enumerate(cases.items(), 1):
            with self.subTest(name):
                self.fresh("dev-a", "dev-b", busy=["dev-a", "dev-b"])
                self.outdated()
                self.wait_why("dev-a", "status=busy")
                change()
                self.wait_until(lambda: self.status_of(self.batches()[-1])["dev-a"] == "skipped", what="dev-a を飛ばす")
                self.set_session("dev-b", status="idle")
                b = self.batch_end(i)
                self.assertEqual(self.status_of(b), {"dev-a": "skipped", "dev-b": "done"})
                self.assertNotIn(f"term {self.sid['dev-a']}", self.lines())

    def test_draft_waits(self):  # 受入 7・21
        self.open_all("dev-a")
        self.screen("dev-a", DRAFT)
        self.outdated()
        self.wait_why("dev-a", "打ちかけの文がある")
        for text in (screen(f"❯{NB}SECRET-DRAFT", "  つづき"), TRUST, ""):
            self.screen("dev-a", text)
            self.wait_why("dev-a", "入力欄が空か分からない")
        self.assertEqual(self.terms(), [])
        self.screen("dev-a", HINT)
        b = self.batch_end()
        self.assertEqual(self.status_of(b), {"dev-a": "done"})
        for f in self.d.rglob("*"):
            if f.is_file() and "rt/claude-roster" in str(f) or f.name.endswith(".log") and f.is_file():
                self.assertNotIn("SECRET", f.read_text(errors="replace"), f)

    def test_draft_right_before_the_stop(self):  # 受入 7（続きの指示を書いたあとの最後の確認）
        self.open_all("dev-a")
        self.hook(f"open({self.screen_file('dev-a')!r}, 'w').write({DRAFT!r})\n")
        self.outdated()
        self.wait_why("dev-a", "打ちかけの文がある")
        self.assertEqual((self.terms(), self.marks()), ([], []))
        self.assertFalse(self.next_file().exists())

    def test_sent_while_reading_the_screen(self):  # 受入 2・7（送信した瞬間の入力欄は空に見える）
        self.open_all("dev-a")
        self.send_during("on-text", "dev-a")
        self.outdated()
        self.wait_why("dev-a", "status=busy")
        self.assertTrue((self.d / "logs/on-text.ran").exists())
        self.assertEqual((self.terms(), self.marks()), ([], []))
        self.assertFalse(self.next_file().exists())
        self.set_session("dev-a", status="idle")
        self.assertEqual(self.status_of(self.batch_end()), {"dev-a": "done"})

    def test_sent_right_before_the_stop_of_a_reservation(self):
        """自分の予約: 最後の kitten ls の間に送信された。"""
        self.open_all("dev-a", status="busy")
        self.reserve()
        self.send_during("on-ls", "dev-a")
        self.set_session("dev-a", status="idle")
        self.wait_until(lambda: (self.d / "logs/on-ls.ran").exists(), what="最後の ls")
        self.wait_until(lambda: not self.next_file().exists(), what="続きの指示を消した")
        self.assertEqual(self.terms(), [])
        self.set_session("dev-a", status="idle")
        self.assertEqual(self.result()["stage"], "ok")

    def test_sent_right_before_the_stop_of_a_restart(self):
        """その場の restart: 最後の claude-state get の間に送信された。"""
        self.open_all("dev-a")
        shim = self.d / "bin/python3"
        shim.write_text(f"""#!/bin/sh
case "$1" in */claude-state) at=on-state; . "{self.d}/bin/at-last";; esac
exec "{sys.executable}" "$@"
""")
        shim.chmod(0o755)
        self.send_during("on-state", "dev-a")
        self.assertIn("status=busy", self.roster("restart", "dev-a", ok=(3,)).stderr)
        self.assertTrue((self.d / "logs/on-state.ran").exists())
        self.assertEqual(self.terms(), [])
        self.assertFalse(self.next_file().exists())

    def confirming(self, *roles):
        """dev-a が開き直って、戻ったかの確認の途中（ALIVE 秒）にする。"""
        self.env["CLAUDE_ROSTER_ROLLOUT_ALIVE"] = "3"
        self.open_all(*roles)
        self.outdated()
        self.wait_until(lambda: (self.session("dev-a") or {}).get("version") == NEW, what="開き直した")
        time.sleep(0.8)  # 専用のプロセスが開き直したのを見つけて、止めるロックを放す
        self.refresh()

    def test_manual_restart_while_confirming(self):
        self.confirming("dev-a", "dev-b")
        self.assertIn("開き直した", self.roster("restart", "dev-a").stdout)
        b = self.batch_end()
        self.assertEqual(self.status_of(b), {"dev-a": "done", "dev-b": "done"}, b)
        self.assertEqual(self.terms(), ["dev-a", "dev-a", "dev-b"])
        self.assertEqual(self.failed_versions(), [])

    def test_slow_manual_restart_while_confirming(self):
        """止まってから開くまでが長くても、止めるロックが持たれている間は待つ。"""
        self.env["CLAUDE_ROSTER_ROLLOUT_FOLLOW"] = "0.3"
        self.env["FAKE_START_DELAY_FILE"] = str(self.d / "delay")
        self.confirming("dev-a")
        (self.d / "delay").write_text("2")
        self.roster("restart", "dev-a")
        self.assertEqual(self.status_of(self.batch_end()), {"dev-a": "done"})

    def test_sleep_while_confirming(self):
        self.env.update(FAKE_LS_LIVE="1", FAKE_LS_AUTOCLOSE="1")
        self.confirming("lead", "dev-a", "dev-b")
        self.assertIn("寝かせた", self.roster("sleep", "dev-a").stdout)
        b = self.batch_end()
        self.assertEqual(self.status_of(b), {"lead": "done", "dev-a": "done", "dev-b": "done"}, b)
        self.assertEqual(self.failed_versions(), [])

    def test_broken_screen_text(self):
        """文字として読めない画面の人は待つだけで、ほかの人は続く。"""
        self.open_all("dev-a", "dev-b")
        Path(self.screen_file("dev-a")).write_bytes(EMPTY.encode() + b"\xff\xfe")
        self.outdated()
        self.wait_until(lambda: self.terms() == ["dev-b"], what="dev-b")
        self.wait_why("dev-a", "入力欄が空か分からない")
        self.screen("dev-a", EMPTY)
        self.assertEqual(self.status_of(self.batch_end()), {"dev-a": "done", "dev-b": "done"})

    def test_draft_until_the_limit(self):
        self.env["CLAUDE_ROSTER_ROLLOUT_LIMIT"] = "1.5"
        self.open_all("dev-a")
        self.screen("dev-a", DRAFT)
        self.outdated()
        self.assertIn("飛ばした 1: dev-a（入力欄に打ちかけの文がある）", self.batch_end()["line"])

    def test_hold_cmd(self):  # 受入 8
        held, rc = self.d / "held", self.d / "held.rc"
        held.write_text("dev-a\nknown-nobody\n")
        rc.write_text("0")
        self.config(outdated={"hold_cmd": f"cat '{held}'; exit $(cat '{rc}')"})
        self.open_all("dev-a", "dev-b")
        self.outdated()
        self.wait_until(lambda: self.terms() == ["dev-b"], what="待たせていない dev-b")
        self.wait_why("dev-a", "待たせている")
        held.write_text("")
        rc.write_text("3")
        self.wait_why("dev-a", "失敗した")
        self.assertEqual(self.terms(), ["dev-b"])
        rc.write_text("0")
        self.assertEqual(self.status_of(self.batch_end()), {"dev-a": "done", "dev-b": "done"})

    def test_hold_right_before_the_stop(self):  # 受入 8（専用のプロセスが読み直す）
        held = self.d / "held"
        held.write_text("")
        self.config(outdated={"hold_cmd": f"cat '{held}'"})
        self.hook(f"open({str(held)!r}, 'w').write('dev-a\\n')\n")
        self.open_all("dev-a")
        self.outdated()
        self.wait_why("dev-a", "待たせている")
        self.assertEqual((self.terms(), self.marks()), ([], []))

    def test_hold_cmd_timeout_leaves_nothing_running(self):
        self.env["CLAUDE_ROSTER_ROLLOUT_HOLD_TIMEOUT"] = "0.5"
        self.config(outdated={"hold_cmd": f"sleep 300 & echo $! > '{self.d}/child'; wait"})
        self.open_all("dev-a")
        self.outdated()
        self.wait_why("dev-a", "終わらない")
        pid = int((self.d / "child").read_text())
        self.addCleanup(lambda: P.alive(pid) and os.kill(pid, signal.SIGKILL))
        self.outdated("--cancel")
        self.batch_end()
        pid = int((self.d / "child").read_text())
        self.wait_until(lambda: not P.alive(pid), t=3, what="hold_cmd の子の終わり")

    def test_only_one_batch_and_cancel(self):  # 受入 11
        self.open_all("dev-a", status="busy")
        self.outdated("--cancel", ok=(1,))
        self.outdated()
        self.wait_why("dev-a", "status=busy")
        r = self.outdated(ok=(3,))
        self.assertIn(".log", r.stderr)
        self.assertIn("動いている", self.outdated("--status").stdout)
        self.assertIn("取り消した", self.outdated("--cancel").stdout)
        self.set_session("dev-a", status="idle")
        b = self.batch_end()
        self.assertEqual(self.status_of(b), {"dev-a": "waiting"})
        self.assertEqual(self.terms(), [])

    def test_simultaneous_batches(self):  # 受入 11
        self.open_all("dev-a", status="busy")
        ps = [subprocess.Popen(self.roster_argv("restart", "--outdated"), env=self.env, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, text=True) for _ in range(2)]
        outs = [p.communicate(timeout=60) for p in ps]
        self.assertEqual(sorted(p.returncode for p in ps), [0, 3], outs)
        self.outdated("--cancel")

    def test_cancel_right_before_the_stop(self):  # 受入 11
        self.open_all("dev-a")
        self.hook("import glob\nfor f in glob.glob(os.environ['XDG_RUNTIME_DIR'] + '/claude-roster/restart-batch-*.state.json'):\n"
                  "    open(f.replace('.state.json', '.cancel'), 'w').close()\n")
        self.outdated()
        self.batch_end()
        self.assertEqual((self.terms(), self.marks()), ([], []))

    def test_lead_goes_after_an_hour(self):  # 受入 16
        self.env["CLAUDE_ROSTER_ROLLOUT_LEAD_AFTER"] = "1.5"
        self.open_all()
        self.set_session("dev-a", status="busy")
        self.outdated()
        self.wait_until(lambda: self.terms() == ["dev-b"], what="dev-b")
        self.wait_until(lambda: self.terms() == ["dev-b", "lead"], what="忙しい人を残して統括")
        self.set_session("dev-a", status="idle")
        self.assertEqual(self.status_of(self.batch_end()), dict.fromkeys(self.ROLES, "done"))

    def test_coordinator_dies(self):  # 受入 17・26
        self.open_all("dev-a", status="busy")
        self.outdated()
        self.wait_why("dev-a", "status=busy")
        os.kill(self.coordinator(), signal.SIGKILL)
        self.wait_until(lambda: not P.alive(self.coordinator()), what="進行役の終わり")
        self.set_session("dev-a", status="idle")
        self.assertIn("途中で落ちた", self.outdated("--status").stdout)
        time.sleep(0.6)
        self.assertEqual(self.terms(), [])

    def test_coordinator_dies_before_and_after_the_mark(self):  # 受入 17
        for at, want in (("before-recheck", []), ("after-term", ["dev-a"])):
            with self.subTest(at):
                self.fresh("dev-a", "dev-b", busy=["dev-b"])
                self.hook("import glob\nf = max(glob.glob(os.environ['XDG_RUNTIME_DIR'] + '/claude-roster/restart-batch-*.state.json'))\n"
                          "os.kill(json.load(open(f))['pid'], signal.SIGKILL); time.sleep(0.3)\n", at=at)
                n = len(self.lines())
                self.outdated()
                def worker_done():
                    fs = [f for f in self.d.glob("rt/claude-roster/restart-*.result.json") if "batch" not in f.name]
                    return any(self.sid["dev-a"] in f.with_name(f.name.replace(".result.json", ".json")).read_text() for f in fs)
                self.wait_until(worker_done, what="専用のプロセスの終わり")
                self.assertEqual([x for x in self.lines()[n:] if x.startswith("term")], [f"term {self.sid[r]}" for r in want])
                if want:
                    self.assertEqual(self.session("dev-a")["version"], NEW)  # 止め始めた 1 人は最後まで
                self.assertIn("途中で落ちた", self.outdated("--status").stdout)

    def kill_worker(self, at, once):
        flag = self.d / "killed"
        self.hook((f"if os.path.exists({str(flag)!r}):\n    sys.exit(0)\nopen({str(flag)!r}, 'w').close()\n" if once else "")
                  + "os.kill(os.getppid(), signal.SIGKILL)\n", at=at)

    def test_worker_dies_before_the_stop(self):  # 受入 17（1 回なら続き、2 回続いたら飛ばす）
        self.kill_worker("before-recheck", once=True)
        self.open_all("dev-a", "dev-b")
        self.outdated()
        self.assertEqual(self.status_of(self.batch_end()), {"dev-a": "done", "dev-b": "done"})

    def test_worker_dies_twice_before_the_stop(self):  # 受入 17
        self.kill_worker("before-recheck", once=False)
        self.open_all("dev-a")
        self.outdated()
        self.assertEqual(self.status_of(self.batch_end()), {"dev-a": "skipped"})
        self.assertEqual(self.terms(), [])

    def test_worker_dies_after_the_stop(self):  # 受入 17
        self.kill_worker("after-term", once=True)
        self.open_all("dev-a", "dev-b")
        self.set_session("dev-b", status="busy")
        self.outdated()
        b = self.batch_end()
        self.assertEqual(self.status_of(b), {"dev-a": "failed", "dev-b": "waiting"})
        self.set_session("dev-b", status="idle")
        self.wait_until(lambda: (self.session("dev-a") or {}).get("version") == NEW, what="claude-wait が開き直す")
        self.assertEqual(self.terms(), ["dev-a"])
        self.assertIn("失敗", self.outdated("--status").stdout)

    def test_update_during_the_batch(self):  # 受入 19・27
        self.open_all("dev-a", "dev-b")
        self.set_session("dev-b", status="busy")
        # 版を読んでから開くまでの間に更新が入る
        self.hook(f"open({str(self.d / 'version')!r}, 'w').write({NEWER!r})\n", at="marked")
        self.outdated()
        self.wait_until(lambda: self.status_of(self.batches()[-1])["dev-a"] == "done", what="dev-a")
        self.set_session("dev-b", status="idle")
        b = self.batch_end()
        self.assertEqual(self.status_of(b), {"dev-a": "done", "dev-b": "done"})
        self.assertEqual({self.session(r)["version"] for r in ("dev-a", "dev-b")}, {NEWER})

    def test_version_per_folder(self):  # 受入 19
        self.open_all("dev-a")
        own = self.d / "other"
        self.version(OLD, own)
        self.version(OLD)
        p = self.spawn([sys.executable, str(ROOT / "bin/claude-wait"), "dev-b", self.sid["dev-b"]], cwd=own)
        js = self.wait_until(lambda: self.session("dev-b"), what="dev-b")
        self.panes["dev-b"] = {"wid": 9, "wait": p, "front": js["pid"]}
        self.write_ls()
        self.version(NEW)
        out = self.outdated("--dry-run").stdout
        self.assertIn("dev-a:", out)
        self.assertNotIn("dev-b", out)  # そのフォルダの版では古くない
        self.version(NEWER, own)
        self.outdated()
        self.batch_end()
        self.assertEqual((self.session("dev-a")["version"], self.session("dev-b")["version"]), (NEW, NEWER))

    def test_manual_restart_and_own_reservation_go_first(self):  # 受入 22
        self.open_all("dev-a", "dev-b", status="busy")
        self.outdated()
        self.wait_why("dev-a", "status=busy")
        self.wait_why("dev-b", "status=busy")
        self.reserve(role="dev-b")
        self.screen("dev-a", DRAFT)  # 組は待つが、1 人の restart は今までどおり通る
        self.set_session("dev-a", status="idle")
        self.wait_why("dev-a", "打ちかけ")
        self.assertIn("開き直した", self.roster("restart", "dev-a").stdout)
        self.set_session("dev-b", status="idle")
        b = self.batch_end()
        self.assertEqual(self.status_of(b), {"dev-a": "done", "dev-b": "done"})
        self.assertEqual(sorted(self.terms()), ["dev-a", "dev-b"])

    def test_own_reservation_is_not_overtaken(self):  # 受入 22（予約がある間、組はその人を止めない）
        self.open_all("dev-a")
        self.screen("dev-a", DRAFT)
        self.outdated()
        self.wait_why("dev-a", "打ちかけ")
        self.env["CLAUDE_ROSTER_RESTART_SETTLE"] = "4"  # 予約の方を遅くして、組が先に止められる形にする
        self.reserve()
        self.screen("dev-a", EMPTY)
        self.wait_why("dev-a", "ほかで予約してある")
        self.assertEqual(self.status_of(self.batch_end()), {"dev-a": "done"})
        self.assertEqual((self.terms(), self.marks()), (["dev-a"], []))  # 止めたのは予約の方

    def test_short_conflict_is_retried(self):  # 受入 28
        self.open_all("dev-a")
        lock = self.hold(self.d / "rt/claude-roster/reboot.lock")
        self.outdated()
        self.wait_why("dev-a", "進行中")
        self.assertEqual(self.terms(), [])
        lock.close()
        self.assertEqual(self.status_of(self.batch_end()), {"dev-a": "done"})

    def test_busy_right_after_reopening(self):  # 受入 25
        self.open_all("dev-a")
        self.screen("dev-a", EMPTY)
        (self.d / "status").write_text("busy")
        self.outdated()
        self.assertEqual(self.status_of(self.batch_end()), {"dev-a": "done"})

    def test_lead_failure_goes_to_desktop(self):
        self.open_all("lead")
        (self.d / "logs/open-as").write_text("2.0.0")
        self.outdated()
        self.batch_end()
        self.assertEqual(self.relayed(), 0)
        self.assertEqual(self.logged("notify-send").count("---"), 1)

    def test_nothing_outside_the_sandbox(self):
        """置き場を全部差し替えているか: 記録は試験のフォルダの下にだけできる。"""
        with mock.patch.dict(os.environ, self.env, clear=True):
            m = load_roster_bin("claude_roster_outdated_paths")
            for p in (m.outdated_path(), m.reboot_dir(), m.SESSIONS, m.PROJECTS, m.roster_dir(), Path(m.KITTEN)):
                self.assertTrue(str(p).startswith(str(self.d)), p)


class Remark(RolloutBase):
    """セッションが付けた待ちの付け直し（受入 24・29）。本物の claude-state と、SessionStart の hook を通す。"""

    def setUp(self):
        super().setUp()
        self.after = self.d / "after"  # SessionStart のあとに起きること（この試験が書く sh の文）
        self.after.write_text("")
        h = self.d / "bin/hook"
        h.write_text(f"""#!/bin/bash
export KITTY_WINDOW_ID=2 KITTY_LISTEN_ON="unix:$XDG_RUNTIME_DIR/kitty-{self.kitty.pid}" CLAUDE_STATE_SKIP_NESTED_CHECK=1
state() {{ python3 "{ROOT}/bin/claude-state" hook "$1"; }}
echo "{{\\"session_id\\":\\"$1\\",\\"source\\":\\"resume\\"}}" | state SessionStart
sid=$1; . "{self.after}"
echo done >> "{self.d}/hook.log"
""")
        h.chmod(0o755)
        self.env.update(FAKE_HOOK=str(h), CLAUDE_KITTY_STATE="on", CLAUDE_ROSTER_ROLLOUT_ALIVE="2")  # hook が終わってから確認が済む
        self.open_all("dev-a")
        self.hooked(1)
        self.assertEqual(self.wid("dev-a"), 2)
        self.sock = f"unix:{self.d}/rt/kitty-{self.kitty.pid}"

    def hooked(self, n):
        f = self.d / "hook.log"
        self.wait_until(lambda: f.exists() and len(f.read_text().split()) >= n, what=f"hook {n} 回目の終わり")

    def rec(self):
        return json.loads((self.d / "rt/claude-state" / f"{self.sid['dev-a']}.json").read_text())

    def ask(self, **kw):
        self.write_state("dev-a", asked(window=2, socket=self.sock, role="dev-a", updated=time.time(), **kw))

    def end(self):
        self.outdated()
        b = self.batch_end()
        self.assertEqual(self.status_of(b), {"dev-a": "done"}, b)
        return b["line"]

    def test_mark_comes_back(self):  # 受入 24
        self.ask()
        self.assertNotIn("待ちが外れた", self.end())
        rec = self.rec()
        self.assertEqual((rec["state"], rec["reason"], list(rec["waits"])), ("waiting", "manual", ["manual"]))
        self.assertGreater(rec["waits"]["manual"]["at"], 1e9)  # 前の記録が残ったのではなく、付け直したもの
        sent = [" ".join(json.loads(x)) for x in (self.d / "kitten.log").read_text().splitlines()]
        self.assertTrue([x for x in sent if "set-colors --match id:2 " in x], sent)  # 記録にあるペインに塗る

    def test_no_mark_before_none_after(self):
        self.write_state("dev-a", {"state": "idle", "window": 2, "socket": self.sock})
        self.assertNotIn("待ちが外れた", self.end())
        self.assertFalse(self.rec().get("waits"))

    def test_user_typed_after_reopening(self):  # 受入 29
        for name, then in (("打っただけ", ""), ("ターンも終わった", 'echo "{\\"session_id\\":\\"$sid\\"}" | state Stop\n')):
            with self.subTest(name):
                self.after.write_text('echo "{\\"session_id\\":\\"$sid\\",\\"prompt\\":\\"hi\\"}" | state UserPromptSubmit\n' + then)
                if then:
                    self.refresh()
                    self.version(NEWER)
                self.ask()
                self.outdated()
                line = self.batch_end(2 if then else 1)["line"]
                self.assertIn("待ちが外れた: dev-a", line)
                self.assertEqual(self.rec()["waits"], {})

    def test_user_typed_and_saw_the_answer(self):  # 受入 29
        """打って、ターンが終わり、人が見て idle になった: 残っている手がかりは、打った時刻だけ。"""
        said = 'echo "{\\"session_id\\":\\"$sid\\",\\"prompt\\":\\"hi\\"}" | state '
        self.after.write_text(said + "UserPromptSubmit\n" + said + "Stop\n" + said + "seen\n")
        self.ask()
        self.assertIn("待ちが外れた: dev-a", self.end())
        rec = self.rec()
        self.assertEqual((rec["state"], rec["waits"], rec["main"]), ("idle", {}, False))

    def test_user_typed_nq(self):
        """印を読んでから付け直すまでの間に nq で下ろした: 付け直さず、「待ちが外れた」とも知らせない。"""
        out = str(self.d / "nq.out")
        type_nq = ("import subprocess\n"
                   f"subprocess.run([sys.executable, {str(ROOT / 'bin/claude-state')!r}, 'hook', 'UserPromptSubmit'], text=True,\n"
                   f"               input=json.dumps({{'session_id': {self.sid['dev-a']!r}, 'prompt': 'nq'}}), stdout=open({out!r}, 'a'),\n"
                   f"               env=dict(os.environ, KITTY_WINDOW_ID='2', KITTY_LISTEN_ON={self.sock!r}, CLAUDE_STATE_SKIP_NESTED_CHECK='1'))\n")
        for i, at in enumerate(("before-recheck", "after-term", None)):
            with self.subTest(at):
                if i:
                    self.refresh()
                    self.version(NEWER if i == 1 else "2.9.9")
                if at:
                    self.hook(type_nq, at=at)
                else:
                    self.env.pop("CLAUDE_ROSTER_RESTART_TEST_HOOK")
                    self.after.write_text('echo "{\\"session_id\\":\\"$sid\\",\\"prompt\\":\\"nq\\"}" | '
                                          f"state UserPromptSubmit >> '{out}'\n")
                self.ask()
                self.outdated()
                b = self.batch_end(i + 1)
                self.assertEqual(self.status_of(b), {"dev-a": "done"}, b)
                self.assertNotIn("待ちが外れた", b["line"])
                self.assertEqual((self.rec()["waits"], "nq_at" in self.rec()), ({}, True))
                self.assertEqual((self.d / "nq.out").read_text().count('"block"'), i + 1)

    def test_mark_is_read_after_a_running_nq(self):
        """nq の hook が時刻を取ったあと、書く前（kitten を待つ間）に印を読みに行く: 書き終わるのを待ち、下ろした印を見ない。"""
        slow = self.d / "bin/slow-kitten"
        slow.write_text(f"#!/bin/sh\ntouch '{self.d}/in-kitten'\nsleep 1\necho '[]'\n")
        slow.chmod(0o755)
        self.ask()
        p = subprocess.Popen([sys.executable, str(ROOT / "bin/claude-state"), "hook", "UserPromptSubmit"], text=True,
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             env=dict(self.env, CLAUDE_KITTY_KITTEN=str(slow), KITTY_WINDOW_ID="2", KITTY_LISTEN_ON=self.sock,
                                      CLAUDE_STATE_SKIP_NESTED_CHECK="1"))
        p.stdin.write(json.dumps({"session_id": self.sid["dev-a"], "prompt": "nq"}))
        p.stdin.close()
        self.wait_until((self.d / "in-kitten").exists, what="nq の hook が kitten を呼ぶ")
        self.assertIn("manual", self.rec()["waits"])  # まだ書いていない
        with mock.patch.dict(os.environ, self.env, clear=True):
            m = load_roster_bin("claude_roster_read_mark")
            w = m.RestartWorker.__new__(m.RestartWorker)
            w.t, w.batch = {"sid": self.sid["dev-a"]}, {}
            # ロックを持ったままコマンドを起動しない（同じセッションの hook を長く待たせないため）
            with mock.patch.object(m.subprocess, "run", side_effect=AssertionError("コマンドを起動した")):
                w.read_mark()
        self.assertIn('"block"', p.stdout.read())
        p.stdout.close()
        self.assertEqual(p.wait(10), 0)
        self.assertIs(w.batch["mark_lost"], False)
        self.assertLess(self.rec()["nq_at"], w.batch["mark_read"])

    def test_not_before_session_start(self):
        """SessionStart がまだなら待つ（前に付けると、SessionStart が消すため）。"""
        cmd = [sys.executable, str(ROOT / "bin/claude-state"), "remark", self.sid["dev-a"], "--since", repr(time.time() + 60)]
        self.ask()
        self.assertEqual(subprocess.run(cmd, env=self.env, capture_output=True, text=True).stdout.strip(), "not yet")
        (self.d / "rt/claude-state" / f"{self.sid['dev-a']}.json").unlink()
        self.assertEqual(subprocess.run(cmd, env=self.env, capture_output=True, text=True).stdout.strip(), "not yet")


class Night(RolloutBase):
    SINCE = 1000.5

    def setUp(self):
        super().setUp()
        self.mode("sleep", self.SINCE)

    def night(self, rc):
        return self.outdated("--night", ok=(rc,)).stdout

    def record(self):
        return json.loads((self.d / "state/claude-kitty/restart-outdated.json").read_text())

    def test_starts_only_at_night(self):  # 受入 9・18
        self.open_all("dev-a")
        self.mode("active", 2000.0)
        self.assertEqual(self.night(1), "")
        self.mode("sleep", self.SINCE)
        for rc in ("0", "2"):  # 人が起きている・分からない
            (self.d / "logs/active.rc").write_text(rc)
            self.assertEqual(self.night(1), "")
        (self.d / "logs/active.rc").write_text("1")
        good = (self.d / "config.json").read_text()
        (self.d / "config.json").write_text("{}")  # claude-mode の設定が無い
        self.assertEqual(self.night(1), "")
        (self.d / "config.json").write_text(good)
        self.assertEqual(self.batches(), [])
        self.night(1)
        self.assertEqual(self.status_of(self.batch_end()), {"dev-a": "done"})

    def test_reports_once_per_batch(self):  # 受入 10'・18
        """claude-waits の繰り返しの待ちの道を通して、終わった組 1 つにつき 1 通。"""
        env = dict(self.env, CLAUDE_KITTY_CONFIG=str(self.d / "waits.json"))
        (self.d / "waits.json").write_text("{}")
        self.open_all("dev-a", status="busy")
        self.version(OLD)
        argv = " ".join(self.roster_argv("restart", "--outdated", "--night"))
        cmd = f"CLAUDE_KITTY_CONFIG='{self.d / 'config.json'}' {argv}"
        rec, fired = {"key": "k", "rev": 1, "cond": {"cmd": cmd}, "action": {}, "role": "lead"}, []
        conf = {"cmd_timeout_seconds": 60, "body_max": 2000}

        def commit(_env, _key, _rev, fn, active=False):
            before = rec.get("fired") or 0
            fn(rec)
            if (rec.get("fired") or 0) > before:
                fired.append(1)
            return True
        bodies = []

        def poll():
            with mock.patch.object(W, "_commit", commit), mock.patch.object(W, "child_env", lambda e: e), \
                    mock.patch.object(W, "_add_outbox", lambda r, role, body, now, label: bodies.append(body)):
                W.check_repeat(env, conf, rec, time.time())
        poll()  # 基準
        poll()
        self.assertEqual((fired, self.batches()), ([], []))  # 古い人がいない
        self.version(NEW)
        poll()  # 始めた
        self.wait_why("dev-a", "status=busy")
        poll()  # 動いている
        self.assertEqual(fired, [])
        self.mode("active", 3000.0)  # 昼になって終わる
        self.batch_end()
        for _ in range(3):
            poll()
        self.assertEqual(len(fired), 1)
        self.assertIn("飛ばした 1: dev-a", bodies[0])
        self.assertEqual(self.terms(), [])
        self.set_session("dev-a", status="idle")
        self.mode("sleep", 4000.0)  # 次の夜
        poll()
        self.batch_end(2)
        (self.d / "logs/ls-fail").write_text("1")  # kitty が答えない回があっても、もう 1 通にならない
        for _ in range(3):
            poll()
        self.assertEqual(len(fired), 2)
        self.assertIn("済み 1", bodies[1])
        self.assertEqual(self.relayed(), 0)  # 夜は、ほかの道では知らせない

    def test_day_comes_during_the_batch(self):  # 受入 9
        self.open_all("dev-a", "dev-b")
        self.set_session("dev-b", status="busy")
        self.night(1)
        self.wait_until(lambda: self.status_of(self.batches()[-1])["dev-a"] == "done", what="dev-a")
        self.mode("active", 2000.0)
        self.set_session("dev-b", status="idle")
        b = self.batch_end()
        self.assertEqual(self.status_of(b), {"dev-a": "done", "dev-b": "skipped"})
        self.assertEqual(self.terms(), ["dev-a"])

    def test_day_comes_right_before_the_stop(self):  # 受入 9
        self.open_all("dev-a")
        mode = self.d / "state/claude-kitty/mode.json"
        self.hook(f"open({str(mode)!r}, 'w').write(json.dumps({{'mode': 'active', 'since': 9.0}}))\n")
        self.night(1)
        self.batch_end()
        self.assertEqual((self.terms(), self.marks()), ([], []))

    def test_pauses_while_the_user_talks(self):  # 受入 18
        self.open_all("dev-a")
        self.set_session("dev-a", status="busy")
        self.night(1)
        self.wait_why("dev-a", "status=busy")
        (self.d / "logs/active.rc").write_text("0")
        time.sleep(0.4)
        self.set_session("dev-a", status="idle")
        self.wait_why("dev-a", "人が最近話した")
        self.assertEqual(self.terms(), [])
        (self.d / "logs/active.rc").write_text("1")
        self.assertEqual(self.status_of(self.batch_end()), {"dev-a": "done"})
        self.assertEqual(len(self.batches()), 1)

    def test_once_per_sleep(self):  # 受入 18
        self.open_all("dev-a")
        self.night(1)
        self.batch_end()
        self.refresh()
        self.version(NEWER)
        self.assertIn("済み 1", self.night(0))
        self.assertEqual(len(self.batches()), 1)
        self.mode("sleep", 5000.0)
        self.assertEqual(self.night(1), "")
        self.batch_end(2)

    def test_only_blocked_people(self):  # 受入 18
        self.open_all("dev-a")
        self.set_session("dev-a", kind="bg")
        self.assertEqual(self.night(1), "")
        self.assertEqual(self.batches(), [])

    def test_failed_version_is_not_retried(self):  # 受入 9
        self.open_all("dev-a")
        (self.d / "logs/open-as").write_text("2.0.0")
        self.night(1)
        self.batch_end()
        self.assertEqual(self.record()["failed_versions"], [NEW])
        self.assertEqual(self.relayed(), 0)  # シェルに戻ってはいないので、朝の 1 行だけ
        (self.d / "logs/open-as").write_text("")
        self.refresh()
        self.mode("sleep", 5000.0)
        self.assertIn("失敗: dev-a", self.night(0))
        self.assertEqual(len(self.batches()), 1)
        self.outdated()  # 手動で成功すれば、また夜も始める
        self.batch_end(2)
        self.assertEqual(self.record()["failed_versions"], [])

    def test_left_in_a_shell_is_told_at_once(self):  # 受入 4'（夜でもその場で 1 通）
        self.env["CLAUDE_ROSTER_ROLLOUT_ALIVE"] = "2"
        self.open_all("dev-a")
        self.night(1)
        self.kill_reopened("dev-a")
        self.batch_end()
        self.assertEqual(self.relayed(), 1)
        self.assertIn("失敗: dev-a", self.night(0))

    def test_stuck_at_a_choice_is_told_at_once(self):  # 受入 4'・20（夜でもその場で 1 通）
        self.open_all("dev-a")
        self.hook(f"open({self.screen_file('dev-a')!r}, 'w').write({TRUST!r})\n", at="after-term")
        self.night(1)
        self.batch_end()
        self.assertEqual(self.relayed(), 1)

    def test_not_stopped_in_time_is_told_at_once(self):
        """時間切れのあとで終わると、続きの指示が無いのでシェルに戻る。"""
        self.open_pane("dev-a", status="idle", FAKE_IGNORE_TERM="1")
        self.version(NEW)
        self.outdated("--night", "--timeout", "1", ok=(1,))
        self.assertEqual(self.status_of(self.batch_end()), {"dev-a": "failed"})
        self.assertEqual(self.relayed(), 1)

    def test_record_is_private(self):
        self.open_all("dev-a")
        old = os.umask(0o022)
        self.addCleanup(os.umask, old)
        self.night(1)
        self.batch_end()
        f = self.d / "state/claude-kitty/restart-outdated.json"
        self.assertEqual(f.stat().st_mode & 0o777, 0o600)

    def test_crashed_coordinator_and_reboot_of_the_pc(self):  # 受入 17・30
        self.open_all("dev-a", status="busy")
        self.night(1)
        self.wait_why("dev-a", "status=busy")
        self.assertEqual(self.night(1), "")  # 動いている間
        pid = self.coordinator()
        os.kill(pid, signal.SIGKILL)
        self.wait_until(lambda: not P.alive(pid), what="進行役の終わり")
        for f in self.d.glob("rt/claude-roster/*"):  # PC の再起動で XDG_RUNTIME_DIR が空になる
            f.unlink()
        self.assertIn("途中で終わった", self.outdated("--status").stdout)
        self.assertIn("途中で終わった", self.night(0))
        self.assertIn("途中で終わった", self.night(0))
        self.set_session("dev-a", status="idle")
        self.night(0)
        self.assertEqual(self.terms(), [])  # 同じ sleep では始め直さない

    def test_manual_batch_keeps_the_last_report(self):
        self.open_all("dev-a")
        self.night(1)
        self.batch_end()
        self.refresh()
        self.version(NEWER)
        self.set_session("dev-a", status="busy")
        self.outdated()
        self.wait_why("dev-a", "status=busy")
        self.assertIn("済み 1", self.night(0))
        self.outdated("--cancel")


if __name__ == "__main__":
    unittest.main(verbosity=1)
