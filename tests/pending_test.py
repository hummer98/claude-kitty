#!/usr/bin/env python3
"""判断待ち（pending。lib/state.py の遷移・lib/pending.py・bin/claude-state の judge と pending）の単体テスト。

本物の claude（Haiku）は呼ばない: 判定器は設定の command で偽物に差し替える（標準入力を記録し、決めた順に答える）。
kitten も偽物（引数を記録するだけ）。置き場はすべて一時のフォルダ。
"""
import isolate  # noqa: F401  本物の KWin・kitty に届かないように、ほかより先に
import fcntl
import importlib.machinery
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
import pending as P  # noqa: E402
from state import format_list, list_rows, normalize, transition  # noqa: E402

STATE_BIN = ROOT / "bin" / "claude-state"
FORBIDDEN = ("close-window", "close-tab", "close-os-window", "send-text", "send-key")
WAITING_BG = "#2e2a22"
Q = ["トンマナ A・B・C のどれにするか"]


def load_cli():
    loader = importlib.machinery.SourceFileLoader("claude_state_pending_cli", str(STATE_BIN))
    spec = importlib.util.spec_from_loader("claude_state_pending_cli", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def with_pending(items, stale=False, **kw):
    rec = transition(None, "UserPromptSubmit", {}, 1)
    rec = transition(rec, "Stop", {}, 2)
    rec = transition(rec, "pending-set", {"items": items, "turn_at": 2}, 3)
    if stale:
        rec["pending"].update(stale=True, stale_at=kw.get("stale_at", 2.5))
        rec["human_at"] = kw.get("stale_at", 2.5)
    return rec


# ---- 遷移（lib/state.py） ---------------------------------------------------------------

class Transition(unittest.TestCase):
    def test_set_makes_waiting_with_reason(self):
        rec = with_pending(Q)
        self.assertEqual((rec["state"], rec["reason"], rec["pending"]["items"], rec["pending"]["stale"]),
                         ("waiting", "pending", Q, False))

    def test_human_prompt_hides_until_judged_again(self):
        rec = with_pending(Q)
        rec = transition(rec, "UserPromptSubmit", {"prompt": "B ってどういう意味？"}, 10)
        self.assertEqual(rec["state"], "working")  # 答えたかもしれないので、そのターンの間は色を出さない
        self.assertEqual((rec["pending"]["items"], rec["pending"]["stale"]), (Q, True))
        rec = transition(rec, "Stop", {}, 20)
        self.assertEqual(rec["state"], "done")
        rec = transition(rec, "pending-set", {"items": Q, "turn_at": 20}, 25)  # 質問で返しただけ: 同じ一覧
        self.assertEqual((rec["state"], rec["reason"]), ("waiting", "pending"))
        self.assertEqual(rec["pending"]["at"], 3)  # 同じ一覧なら、付いた時刻は前のまま

    def test_notice_and_machine_turns_keep_the_colour(self):
        for payload in ({"prompt": "<cross-session-message from=\"x\">【通知】済み</cross-session-message>", "_notice": True},
                        {"prompt": "<cross-session-message from=\"x\">これを頼む</cross-session-message>"},
                        {"prompt": "<task-notification><task-id>a</task-id></task-notification>"}):
            rec = transition(with_pending(Q), "UserPromptSubmit", payload, 10)
            self.assertEqual((rec["state"], rec["pending"]["stale"]), ("waiting", False), payload)
            rec = transition(rec, "Stop", {}, 20)
            self.assertEqual(rec["state"], "waiting", payload)  # Stop でも外れない

    def test_tool_and_idle_events_do_not_drop(self):
        rec = with_pending(Q)
        # 変わるもの（本体が動き始めた・止まった）は返り値の一覧を、変わらないもの（None）はそう返すことを確認する
        for ev, pl, changes in (("PreToolUse", {"tool_name": "Bash", "tool_input": {}}, True),
                                ("PostToolUse", {"tool_name": "Bash"}, False),
                                ("Notification", {"notification_type": "idle_prompt"}, True), ("Stop", {}, False),
                                ("StopFailure", {}, False)):
            n = transition(rec, ev, pl, 30)
            if not changes:
                self.assertIsNone(n, ev)
                continue
            self.assertIsNotNone(n, ev)
            self.assertEqual((n["pending"]["items"], n["state"]), (Q, "waiting"), ev)
            rec = n

    def test_empty_list_clears(self):
        rec = transition(with_pending(Q), "pending-set", {"items": [], "turn_at": 5}, 6)
        self.assertNotIn("pending", rec)
        self.assertEqual(rec["state"], "done")
        self.assertIsNone(transition(rec, "pending-set", {"items": []}, 7))  # 無いものを空にしても変わらない

    def test_keep_restores_colour_without_changing_items(self):
        rec = with_pending(Q, stale=True)
        self.assertEqual(rec["state"], "waiting")  # 手で stale を付けただけ（_finish を通していない）
        rec = transition(rec, "pending-keep", {"turn_at": 3}, 9)
        self.assertEqual((rec["pending"]["items"], rec["pending"]["stale"], rec["state"]), (Q, False, "waiting"))
        self.assertNotIn("stale_at", rec["pending"])
        self.assertIsNone(transition(rec, "pending-keep", {"turn_at": 3}, 10))  # stale でなければ何もしない

    def test_newer_human_prompt_stays_hidden(self):
        # 判定したターン（turn_at=20）の後に、人がまた打った（stale_at=30）: その答えはまだ判定していない
        rec = with_pending(Q, stale=True, stale_at=30)
        n = transition(rec, "pending-set", {"items": ["別の問い"], "turn_at": 20}, 35)
        self.assertEqual((n["pending"]["items"], n["pending"]["stale"], n["pending"]["stale_at"]), (["別の問い"], True, 30))
        self.assertNotEqual(n["state"], "waiting")
        self.assertIsNone(transition(rec, "pending-keep", {"turn_at": 20}, 35))
        n = transition(rec, "pending-set", {"items": ["別の問い"], "turn_at": 31}, 35)
        self.assertEqual((n["pending"]["stale"], n["state"]), (False, "waiting"))

    def test_answer_before_judge_arrives(self):
        # 問いを出したターンの判定が届く前に、人が答えた: 届いた一覧は、次の判定まで色を出さない
        rec = transition(None, "UserPromptSubmit", {"prompt": "x"}, 1)
        rec = transition(rec, "Stop", {}, 10)
        rec = transition(rec, "UserPromptSubmit", {"prompt": "B で"}, 11)
        self.assertEqual(rec["human_at"], 11)
        rec = transition(rec, "pending-set", {"items": Q, "turn_at": 10}, 12)
        self.assertEqual((rec["state"], rec["pending"]["stale"]), ("working", True))
        rec = transition(rec, "Stop", {}, 20)
        self.assertEqual(rec["state"], "done")
        self.assertIsNone(transition(rec, "pending-keep", {"turn_at": 10}, 21))  # 古いターンの失敗では戻さない
        n = transition(rec, "pending-keep", {"turn_at": 20}, 21)  # 答えたターンの判定の失敗: 一覧を保って色を戻す
        self.assertEqual(n["state"], "waiting")
        n = transition(rec, "pending-set", {"items": [], "turn_at": 20}, 21)
        self.assertNotIn("pending", n)

    def test_human_at_not_set_by_machine_turns(self):
        rec = transition(None, "UserPromptSubmit", {"prompt": "<task-notification>x</task-notification>"}, 5)
        self.assertNotIn("human_at", rec)

    def test_turn_ended_without_judge_restores_colour(self):
        # 人が打ったターンが StopFailure・Esc（入力欄に戻った通知）で終わった: 判定が起動しないので、stale を外す
        for ev, pl in (("StopFailure", {}), ("Notification", {"notification_type": "idle_prompt"})):
            rec = transition(with_pending(Q), "UserPromptSubmit", {"prompt": "B で"}, 10)
            self.assertEqual(rec["state"], "working")
            n = transition(rec, ev, pl, 20)
            self.assertIsNotNone(n, ev)
            self.assertEqual((n["state"], n["pending"]["items"], n["pending"]["stale"]), ("waiting", Q, False), ev)
            self.assertNotIn("stale_at", n["pending"])
        # 通常の Stop では外さない（判定が決め直す）
        rec = transition(with_pending(Q), "UserPromptSubmit", {"prompt": "B で"}, 10)
        self.assertTrue(transition(rec, "Stop", {}, 20)["pending"]["stale"])

    def test_result_dropped_when_cleared_meanwhile(self):
        rec = with_pending(Q)
        base = rec["pending"]["at"]
        cleared = transition(rec, "pending-clear", {}, 5)
        self.assertIsNone(transition(cleared, "pending-set", {"items": Q, "turn_at": 4, "base_at": base}, 6))
        n = transition(rec, "pending-set", {"items": ["別"], "turn_at": 4, "base_at": base}, 6)
        self.assertEqual(n["pending"]["items"], ["別"])  # 下ろされていなければ入れる
        moved = transition(rec, "pending-set", {"items": ["別"], "turn_at": 4}, 6)
        self.assertIsNone(transition(moved, "pending-set", {"items": Q, "turn_at": 4, "base_at": base}, 7))
        # 前の一覧が無かった判定（base_at を付けない）は、そのまま入れる
        self.assertEqual(transition(cleared, "pending-set", {"items": Q, "turn_at": 4}, 6)["pending"]["items"], Q)

    def test_clear(self):
        rec = transition(with_pending(Q), "pending-clear", {}, 9)
        self.assertNotIn("pending", rec)
        self.assertEqual(rec["state"], "done")
        self.assertIsNone(transition(rec, "pending-clear", {}, 10))

    def test_invalid_items_refused(self):
        rec = with_pending(Q)
        for items in (None, "a", [1], [""], ["x" * 301], ["a"] * 11, [["a"]]):
            self.assertIsNone(transition(rec, "pending-set", {"items": items}, 9), items)

    def test_old_and_broken_records_read(self):
        old = {"state": "done", "since": 1, "waits": {}, "agents": {}, "main": False, "seen": False}
        n = transition(old, "UserPromptSubmit", {"prompt": "hi"}, 2)
        self.assertEqual(n["state"], "working")
        self.assertNotIn("pending", n)
        for bad in ({"items": "x"}, {"items": []}, [], {"items": [1]}, "x"):
            r = normalize(dict(old, pending=bad))
            self.assertNotIn("pending", r, bad)
        self.assertEqual(transition(dict(old, pending={"items": []}), "pending-clear", {}, 3), None)

    def test_stronger_waits_win(self):
        rec = transition(with_pending(Q), "manual-waiting", {}, 9)
        self.assertEqual(rec["reason"], "manual")
        rec = transition(with_pending(Q), "relay", {}, 9)
        self.assertEqual(rec["reason"], "pending")  # relay より強い

    def test_session_start(self):
        rec = with_pending(Q)
        self.assertIsNone(transition(rec, "SessionStart", {"source": "compact"}, 9))
        self.assertIsNone(transition(rec, "SessionStart", {"source": "resume"}, 9))  # 待受のまま（何も変わらない）
        n = transition(dict(rec, main=True), "SessionStart", {"source": "resume"}, 9)
        self.assertEqual((n["state"], n["pending"]["items"]), ("waiting", Q))
        for src in ("startup", "clear", None):
            n = transition(rec, "SessionStart", {"source": src}, 9)
            self.assertNotIn("pending", n, src)
            self.assertEqual(n["state"], "idle")
        # SessionEnd で記録が消えた後の resume: 呼ぶ側が残しておいた一覧を _pending で渡す
        n = transition(None, "SessionStart", {"source": "resume", "_pending": {"items": Q, "at": 1, "stale": False}}, 9)
        self.assertEqual((n["state"], n["pending"]["items"]), ("waiting", Q))
        self.assertNotIn("pending", transition(None, "SessionStart", {"source": "startup", "_pending": {"items": Q}}, 9))
        self.assertEqual(transition(rec, "SessionEnd", {}, 9), {"state": "end"})

    def test_nq_clear(self):
        # nq だけ: 一覧と、セッションが付けた待ちを下ろし、時刻を残す。relay・作業中かどうか・人が打った時刻には触れない
        rec = transition(with_pending(Q + ["もう 1 つ"]), "manual-waiting", {}, 4)
        rec = transition(rec, "relay", {}, 4)
        rec["human_at"] = 1
        n = transition(rec, "nq-clear", {}, 9)
        self.assertNotIn("pending", n)
        self.assertEqual((n["pending_cut_at"], n["main"], n["human_at"], n["state"], n["reason"]), (9, False, 1, "waiting", "relay"))
        self.assertEqual((n["waits"], n["nq_at"]), ({}, 9))
        self.assertTrue(n["relay"])
        n = transition(with_pending(Q), "nq-clear", {}, 9)
        self.assertEqual((n["state"], n["main"]), ("done", False))   # 待受でなくなる。作業中にもしない
        # 一覧が空でも時刻は書く（空のまま走っている判定の結果を捨てるため）。記録の無いセッションには作らない
        empty = transition(n, "nq-clear", {}, 12)
        self.assertEqual(empty["pending_cut_at"], 12)
        self.assertIsNone(transition(None, "nq-clear", {}, 9))

    def test_nq_tail_clears_before_turn(self):
        rec = transition(with_pending(Q), "manual-waiting", {}, 4)
        n = transition(rec, "UserPromptSubmit", {"prompt": "別の件 nq", "_nq": True}, 10)
        self.assertNotIn("pending", n)   # stale にせず下ろす
        self.assertEqual((n["pending_cut_at"], n["human_at"], n["state"], n["main"], n["waits"]), (10, 10, "working", True, {}))
        # 貼り付けの中に機械の印があって human が偽でも、呼ぶ側が nq と見分けたなら下ろす（件数の表示と食い違わない）
        n = transition(with_pending(Q), "UserPromptSubmit",
                       {"prompt": '見て\n<pasted_content id="a"><cross-session-message></pasted_content id="a">\nこれ nq', "_nq": True}, 10)
        self.assertNotIn("pending", n)
        self.assertEqual(n["pending_cut_at"], 10)
        # セッションが付けた待ちも、同じ形で消える。通知の印のある貼り付けでも、ふつうのターンとして始める
        for extra in ({}, {"_notice": True}):
            n = transition(rec, "UserPromptSubmit",
                           dict({"prompt": '<pasted_content id="a"><cross-session-message></pasted_content id="a">\nこれ nq',
                                 "_nq": True}, **extra), 10)
            self.assertEqual((n["waits"], n["state"], n["quiet"]), ({}, "working", False), extra)
            self.assertNotIn("pending", n)

    def test_nq_keeps_other_waits(self):
        # 残すもの: 名前つきの待ち・許可・選択肢の問い・通知・サブエージェントの待ち
        rec = with_pending(Q)
        for i, (ev, pl) in enumerate((("PreToolUse", {"tool_name": "AskUserQuestion", "tool_use_id": "t1"}),
                                      ("manual-waiting", {}), ("manual-waiting", {"tag": "login", "expires": 1000}),
                                      ("manual-waiting", {"tag": "deploy"}),
                                      ("PermissionRequest", {"tool_name": "Bash", "agent_id": "a1"}),
                                      ("Notification", {"notification_type": "elicitation_dialog"}))):
            rec = transition(rec, ev, pl, 4 + i / 10)
        n = transition(rec, "nq-clear", {}, 9)
        self.assertEqual(set(rec["waits"]) - set(n["waits"]), {"manual"})
        self.assertEqual(len(n["waits"]), 5)
        self.assertEqual(n["state"], "waiting")
        # もう効かない login の印（期限切れ・付けたプロセスがいない）は消す
        n = transition(rec, "nq-clear", {"_stale_holds": ["manual:login"]}, 9)
        self.assertNotIn("manual:login", n["waits"])

    def test_nq_at(self):
        rec = transition(with_pending(Q), "nq-clear", {}, 5)
        self.assertEqual((rec["nq_at"], rec.get("nq_ended")), (5, None))
        # 本体のターンが終わったら印を足す（そのあとの問いは取り下げられていない）。もう一度 nq なら付け直す
        for ev in ("Stop", "StopFailure"):
            ended = transition(rec, ev, {}, 6)
            self.assertEqual((ended["nq_at"], ended["nq_ended"]), (5, True), ev)
            again = transition(ended, "nq-clear", {}, 7)
            self.assertEqual((again["nq_at"], again.get("nq_ended")), (7, None), ev)
        self.assertIsNone(transition(rec, "Stop", {"agent_id": "a1"}, 6))
        self.assertNotIn("nq_ended", transition(with_pending(Q), "UserPromptSubmit", {}, 6))
        # 次の入力で消える（ターンの途中で、記録がほかに変わらないときも）。サブエージェントのものでは消えない
        for payload in ({"prompt": "x"}, {"prompt": "<task-notification>x</task-notification>"},
                        {"prompt": '<cross-session-message from="x">【通知】y</cross-session-message>', "_notice": True},
                        {"prompt": "y nq", "_nq": True}):
            for r in (rec, ended, dict(rec, main=True, state="working", seen=False)):
                n = transition(r, "UserPromptSubmit", payload, 8)
                self.assertNotIn("nq_at", n, payload)
                self.assertNotIn("nq_ended", n, payload)
        self.assertEqual(transition(rec, "UserPromptSubmit", {"prompt": "x", "agent_id": "a1"}, 8)["nq_at"], 5)
        for bad in ("5", True, None):
            self.assertNotIn("nq_at", normalize(dict(rec, nq_at=bad)), bad)
            self.assertNotIn("nq_ended", normalize(dict(ended, nq_at=bad)), bad)

    def test_nq_at_over_session_start(self):
        ended = transition(transition(with_pending(Q), "nq-clear", {}, 5), "Stop", {}, 6)
        n = transition(dict(ended, main=True), "SessionStart", {"source": "resume"}, 9)
        self.assertEqual((n["nq_at"], n["nq_ended"]), (5, True))
        for src in ("startup", "clear", "fork", None):
            n = transition(ended, "SessionStart", {"source": src}, 9)
            self.assertFalse({"nq_at", "nq_ended"} & set(n), src)
        # SessionEnd で残した控え（_pending）から。前の記録に nq_at があれば、控えの一覧は戻さない（取り下げた問いなので）
        kept = {"items": Q, "at": 1, "stale": False}
        n = transition(None, "SessionStart", {"source": "resume", "_pending": dict(kept, nq_at=5, nq_ended=True)}, 9)
        self.assertEqual((n["nq_at"], n["nq_ended"], n["pending"]["items"]), (5, True, Q))
        self.assertNotIn("nq_at", transition(None, "SessionStart", {"source": "startup", "_pending": {"nq_at": 5}}, 9))
        n = transition(dict(ended, main=True), "SessionStart", {"source": "resume", "_pending": kept}, 9)
        self.assertNotIn("pending", n)

    def test_result_before_cut_dropped(self):
        base = transition(transition(None, "UserPromptSubmit", {}, 1), "Stop", {}, 2)
        cut = transition(base, "nq-clear", {}, 5)
        self.assertIsNone(transition(cut, "pending-set", {"items": Q, "turn_at": 4}, 6))   # 前の一覧が空の判定でも捨てる
        self.assertIsNone(transition(cut, "pending-set", {"items": Q, "turn_at": 5}, 6))
        self.assertEqual(transition(cut, "pending-set", {"items": Q, "turn_at": 7}, 8)["pending"]["items"], Q)
        manual = transition(base, "pending-clear", {"cut": True}, 5)   # 手の --clear も同じ（一覧が空でも時刻を書く）
        self.assertEqual(manual["pending_cut_at"], 5)
        self.assertIsNone(transition(manual, "pending-set", {"items": Q, "turn_at": 4}, 6))
        # 数でない時刻は比べない（捨てない）
        for bad in ("5", True, None):
            r = dict(cut, pending_cut_at=bad)
            self.assertEqual(transition(r, "pending-set", {"items": Q, "turn_at": 4}, 6)["pending"]["items"], Q, bad)
            self.assertNotIn("pending_cut_at", normalize(r), bad)
        self.assertEqual(transition(cut, "pending-set", {"items": Q, "turn_at": "4"}, 6)["pending"]["items"], Q)

    def test_session_start_keeps_cut(self):
        cut = transition(with_pending(Q), "nq-clear", {}, 5)
        for src in ("startup", "resume", "clear", "fork", None):
            n = transition(dict(cut, main=True), "SessionStart", {"source": src}, 9)
            self.assertEqual(n["pending_cut_at"], 5, src)
            self.assertIsNone(transition(n, "pending-set", {"items": Q, "turn_at": 4}, 10), src)

    def test_list_shows_count(self):
        rec = dict(with_pending(Q + ["もう 1 つ"]), role="dev-a")
        rows = list_rows([rec], 100)
        self.assertEqual(rows[0]["pending"], 2)
        self.assertIn("(pending 2)", format_list(rows))
        self.assertEqual(list_rows([{"role": "x", "state": "idle"}], 1)[0]["pending"], 0)


# ---- lib/pending.py ----------------------------------------------------------------

def tline(**j):
    return json.dumps(j, ensure_ascii=False, separators=(",", ":"))  # Claude Code の会話記録と同じ詰めた形


def user(text, origin="human", **extra):
    return tline(type="user", turnOrigin=origin, isSidechain=False, message={"role": "user", "content": text}, **extra)


def assistant(text, mid="m1", model="claude-x", sidechain=False):
    return tline(type="assistant", isSidechain=sidechain,
                 message={"id": mid, "model": model, "content": [{"type": "text", "text": text}]})


def tool_result():
    return tline(type="user", isSidechain=False, message={"role": "user", "content": [{"type": "tool_result", "content": "x"}]})


class ReadTurn(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.t = Path(self.tmp.name) / "t.jsonl"

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, *lines):
        self.t.write_text("".join(x + "\n" for x in lines))

    def test_last_turn_only(self):
        self.write(user("前の入力"), assistant("前の返答", "m0"), user("A と B どちら？に答えて"),
                   assistant("調べます", "m1"), tool_result(), assistant("サブの文", "m9", sidechain=True),
                   assistant("A と B のどちらにしますか", "m2"), assistant("合成", "m3", model="<synthetic>"))
        t = P.read_turn(self.t)
        self.assertEqual((t["kind"], t["input"]), ("ユーザー", "A と B どちら？に答えて"))
        self.assertEqual(t["reply"], "調べます\n\nA と B のどちらにしますか")

    def test_end_offset_and_last_message(self):
        self.write(user("1 回目"), assistant("返答 1", "m1"))
        end = self.t.stat().st_size
        with open(self.t, "a") as f:
            f.write(user("2 回目") + "\n" + assistant("返答 2", "m2") + "\n")
        t = P.read_turn(self.t, end, "最後の返答（まだ書かれていない）")
        self.assertEqual((t["input"], t["reply"]), ("1 回目", "返答 1\n\n最後の返答（まだ書かれていない）"))
        t = P.read_turn(self.t, None, "返答 2")  # 既に書かれていれば二重にしない
        self.assertEqual(t["reply"], "返答 2")

    def test_kinds(self):
        peer = tline(type="user", turnOrigin="peer", isSidechain=False, message={"content": "Another…<cross-session-message>本文</cross-session-message>"},
                     origin={"kind": "peer", "name": "aom-ops", "body": "本文"})
        hb = tline(type="user", turnOrigin="peer", isSidechain=False, message={"content": "x"},
                   origin={"kind": "peer", "handback": True, "handbackReportText": "報告"})
        comp = user("<artifact-content-authored-by-others/>\nThe summarized conversation…", origin="human")
        task = user("<task-notification>…</task-notification>", origin="task_notification")
        for line, kind, inp in ((peer, "他のセッションからの知らせ（送り手: aom-ops）", "本文"),
                                (hb, "サブエージェントの作業報告（ユーザーではない）", "報告"),
                                (comp, "不明（入力は読めない）", ""),  # 要約は頭にしない（前に頭が無ければ不明）
                                (task, "背景の作業の通知（ユーザーではない）", "<task-notification>…</task-notification>")):
            self.write(line, assistant("返答"))
            t = P.read_turn(self.t)
            self.assertEqual((t["kind"], t["input"]), (kind, inp))

    def test_mid_turn_records_are_not_heads(self):
        # 人が始めたターンの途中（ツールを呼ぶ返答と結果の間）に、サブエージェントの報告（turnOrigin peer・isMeta）・
        # 要約（isCompactSummary）・人の打ち足しが入る: 頭は人の入力のまま、打ち足しは入力に足す
        def call(mid):
            return tline(type="assistant", isSidechain=False, message={"id": mid, "model": "m", "stop_reason": "tool_use",
                                                                         "content": [{"type": "tool_use", "id": mid}]})
        hb = tline(type="user", turnOrigin="peer", isMeta=True, isSidechain=False, message={"content": "Another…"},
                   origin={"kind": "peer", "handback": True, "handbackReportText": "報告"})
        comp = tline(type="user", turnOrigin="human", isCompactSummary=True, isSidechain=False,
                     message={"content": "This session is being continued from a previous conversation"})
        done = tline(type="system", subtype="turn_duration", isSidechain=False)
        end = tline(type="assistant", isSidechain=False, message={"id": "e", "model": "m", "stop_reason": "end_turn",
                                                                    "content": [{"type": "text", "text": "前の返答"}]})
        self.write(user("前の入力"), end, done, user("B で"), call("c1"), tool_result(), hb, call("c2"), tool_result(),
                   comp, user("急いで", origin="human"), call("c3"), tool_result(), assistant("B で実装しました", "m9"))
        t = P.read_turn(self.t)
        self.assertEqual(t["kind"], "ユーザー")
        self.assertEqual(t["input"], "B で\n\n（ターンの途中に届いたユーザーの入力）\n急いで")
        self.assertEqual(t["reply"], "B で実装しました")
        # Esc で止めた後の入力は、新しいターンの頭
        stop = tline(type="user", isSidechain=False, message={"content": [{"type": "text", "text": "[Request interrupted by user]"}]})
        self.write(user("前"), call("c1"), stop, user("やり直して"), assistant("はい", "m2"))
        self.assertEqual(P.read_turn(self.t)["input"], "やり直して")
        # 返答の無いまま並んだ知らせ 2 通は、つないで 1 つのターンの入力にする
        p1 = tline(type="user", turnOrigin="peer", isMeta=True, isSidechain=False, message={"content": "x"},
                   origin={"kind": "peer", "name": "a", "body": "1 通目"})
        p2 = tline(type="user", turnOrigin="peer", isMeta=True, isSidechain=False, message={"content": "y"},
                   origin={"kind": "peer", "name": "b", "body": "2 通目"})
        self.write(user("前"), end, done, p1, p2, assistant("了解", "m3"))
        t = P.read_turn(self.t)
        self.assertIn("1 通目", t["input"])
        self.assertIn("2 通目", t["input"])

    def test_head_beyond_window(self):
        self.write(user("頭"), tool_result(), *[assistant("x" * 1000, f"m{i}") for i in range(20)])
        self.assertEqual(P.read_turn(self.t, window=2000)["input"], "頭")  # 窓を広げて探す

    def test_task_notification_without_turn_origin(self):
        # 完了の通知の一部は turnOrigin が無く origin.kind だけ: 前の人の入力をターンの頭と取り違えない
        note = tline(type="user", isSidechain=False, origin={"kind": "task-notification"},
                     message={"content": "<task-notification><task-id>a</task-id></task-notification>"})
        bare = tline(type="user", isSidechain=False, message={"content": "<task-notification>b</task-notification>"})
        for head in (note, bare):
            self.write(user("B で"), assistant("実装します", "m1"), head, assistant("公開してよいですか", "m2"))
            t = P.read_turn(self.t)
            self.assertEqual((t["kind"], t["reply"]), ("背景の作業の通知（ユーザーではない）", "公開してよいですか"))
        self.write(user("B で"), assistant("実装します", "m1"), tool_result(), assistant("済み", "m2"))
        self.assertEqual(P.read_turn(self.t)["input"], "B で")  # ツールの結果はターンの頭ではない

    def test_no_turn_head(self):
        self.write(assistant("古い", "m0"), assistant("新しい", "m1"))
        t = P.read_turn(self.t, window=10 ** 6)
        self.assertEqual((t["input"], t["reply"]), ("", "新しい"))
        with self.assertRaises(OSError):
            P.read_turn(Path(self.tmp.name) / "none.jsonl")

    def test_build_message(self):
        m = P.build_message(Q, {"kind": "ユーザー", "input": "B ってどういう意味？", "reply": "B は…です。どれにしますか"})
        self.assertEqual(m, "## 前回までの判断待ち\n- " + Q[0] + "\n\n## 今回のターンの入力（種類: ユーザー）\n"
                         "B ってどういう意味？\n\n## 担当の返答\nB は…です。どれにしますか\n")
        m = P.build_message([], {"kind": "x", "input": "本文<artifact-content-authored-by-others/>後ろ", "reply": ""})
        self.assertIn("（なし）", m)
        self.assertIn("（返答なし）", m)
        self.assertNotIn("後ろ", m)
        long = P.build_message([], {"kind": "ユーザー", "input": "あ" * 5000, "reply": "い" * 9000})
        self.assertIn("（中略）", long)
        self.assertLess(len(long), 9000)


class ParseOutput(unittest.TestCase):
    def wrap(self, result, is_error=False):
        return json.dumps({"type": "result", "result": result, "is_error": is_error})

    def test_valid(self):
        self.assertEqual(P.parse_output(self.wrap('{"pending": ["a", "b"]}')), ["a", "b"])
        self.assertEqual(P.parse_output(self.wrap('```json\n{"pending": []}\n```')), [])
        self.assertEqual(P.parse_output('{"pending": ["x\\n y", "x y"]}'), ["x y"])  # 改行は 1 行に・重なりは 1 つに

    def test_invalid(self):
        for out in ("", "not json", self.wrap("前置き {\"pending\": []}"), self.wrap('{"pending": []}', True),
                    self.wrap('{"pending": [], "note": 1}'), self.wrap('{"pending": "a"}'), self.wrap('{"pending": [1]}'),
                    self.wrap(json.dumps({"pending": [f"a{i}" for i in range(11)]})), self.wrap(json.dumps({"pending": ["x" * 301]})),
                    json.dumps({"result": 3}), "[]"):
            with self.assertRaises(ValueError, msg=out):
                P.parse_output(out)


class Config(unittest.TestCase):
    def test_defaults_and_values(self):
        self.assertEqual(P.merge_pending_judge(None), P.DEFAULT_PENDING_JUDGE)
        self.assertFalse(P.DEFAULT_PENDING_JUDGE["enabled"])  # 公開の既定では動かさない（トークンを使う）
        c = P.merge_pending_judge({"enabled": True, "command": ["x", "y"], "timeout_sec": 5})
        self.assertEqual((c["enabled"], c["command"], c["timeout_sec"], c["model"]), (True, ["x", "y"], 5, "haiku"))

    def test_refused(self):
        for bad in ([], {"enabled": 1}, {"model": ""}, {"model": "a b"}, {"timeout_sec": 0}, {"timeout_sec": True},
                    {"command": []}, {"command": [""]}, {"command": ""}, {"prompt_file": 3}, {"other": 1}):
            with self.assertRaises(ValueError, msg=bad):
                P.merge_pending_judge(bad)

    def test_in_state_config(self):
        from config import load_state_config
        with tempfile.TemporaryDirectory() as t:
            conf = Path(t) / "c.json"
            env = {"CLAUDE_KITTY_CONFIG": str(conf), "XDG_CONFIG_HOME": t}
            self.assertFalse(load_state_config(env)["pending_judge"]["enabled"])
            conf.write_text(json.dumps({"state": {"pending_judge": {"enabled": True}}}))
            self.assertTrue(load_state_config(env)["pending_judge"]["enabled"])
            conf.write_text(json.dumps({"state": {"pending_judge": {"enabled": "yes"}}}))
            with self.assertRaises(ValueError):
                load_state_config(env)

    def test_argv(self):
        a = P.judge_argv(P.merge_pending_judge(None), "指示")
        self.assertEqual(a[:5], ["claude", "-p", "--safe-mode", "--model", "haiku"])
        self.assertIn("--no-session-persistence", a)
        self.assertEqual(a[a.index("--tools") + 1], "")
        self.assertEqual(P.judge_argv({"command": "judge --x 'a b'"}, "p"), ["judge", "--x", "a b"])
        e = P.judge_env({"HOME": "/h", "PATH": "/p", "KITTY_WINDOW_ID": "4", "CLAUDE_CODE_SESSION_ID": "s",
                         "CLAUDECODE": "1", "CLAUDE_CONFIG_DIR": "/acct2", "ANTHROPIC_API_KEY": "k", "HTTPS_PROXY": "p",
                         "CLAUDE_CODE_USE_BEDROCK": "1", "AWS_REGION": "r", "LANG": "en_US.UTF-8",
                         "CLAUDE_CODE_OAUTH_TOKEN": "t", "CLAUDE_CODE_ENTRYPOINT": "cli",
                         "CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR": "5"}, "/pf", "haiku")
        self.assertEqual((e["CLAUDE_KITTY_STATE"], e["HOME"], e["TERM"]), ("off", "/h", "dumb"))
        self.assertNotIn("CLAUDE_CODE_ENTRYPOINT", e)  # ほかの CLAUDE_CODE_* は渡さない
        self.assertNotIn("CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR", e)  # 名前がちょうど一致するものだけ（子に無い fd を指す）
        for k in ("CLAUDE_CONFIG_DIR", "ANTHROPIC_API_KEY", "HTTPS_PROXY", "CLAUDE_CODE_USE_BEDROCK", "AWS_REGION",
                  "CLAUDE_CODE_OAUTH_TOKEN"):
            self.assertIn(k, e)  # 別のアカウント・API 鍵・Bedrock・プロキシの利用者でも判定が動くように
        self.assertEqual(e["LANG"], "en_US.UTF-8")
        self.assertFalse(any(k.startswith("KITTY_") or k in ("CLAUDE_CODE_SESSION_ID", "CLAUDECODE") for k in e))
        self.assertEqual(P.judge_env({}, "/pf", None)["LANG"], "ja_JP.UTF-8")

    def test_run_judge_errors(self):
        with tempfile.TemporaryDirectory() as t:
            def run(argv, **kw):
                return subprocess.CompletedProcess(argv, 0, '{"pending": ["a"]}', "")
            self.assertEqual(P.run_judge(P.merge_pending_judge(None), "m", {}, t, run=run), ["a"])

            def timeout(argv, **kw):
                raise subprocess.TimeoutExpired(argv, kw["timeout"])
            with self.assertRaisesRegex(ValueError, "60 秒"):
                P.run_judge(P.merge_pending_judge(None), "m", {}, t, run=timeout)

            def rc(argv, **kw):
                return subprocess.CompletedProcess(argv, 1, "", "auto-update in progress")
            with self.assertRaisesRegex(ValueError, "終了コード 1"):
                P.run_judge(P.merge_pending_judge(None), "m", {}, t, run=rc)
            with self.assertRaisesRegex(ValueError, "指示文"):
                P.run_judge(dict(P.merge_pending_judge(None), prompt_file=t + "/none"), "m", {}, t, run=run)

    def test_prompt_file_shipped(self):
        text = P.PROMPT_FILE.read_text(encoding="utf-8")
        self.assertIn('{"pending": [', text)
        self.assertIn("判断待ち", text)
        # 誤りの事例から足した決まり（docs/pending.md の「指示文を直すとき」）。言い換えるときはここも直す
        for rule in ("報告・申し送り", "第三者", "説明のために引いただけ", "前の問い", "保留にした", "決めることはありません",
                     "答えを前提にしなければ", "全部終えた", "1 件だけの締め",
                     "質問に答え終えたあと", "そうすれば〜できます"):
            self.assertIn(rule, text)

    def test_judge_examples_fixture(self):
        """指示文を直すときに流す例（tests/fixtures/pending_judge_cases.json）の形。判定器は呼ばない。"""
        import re
        data = json.loads((ROOT / "tests" / "fixtures" / "pending_judge_cases.json").read_text(encoding="utf-8"))
        ids = [c["id"] for c in data["cases"]]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertGreaterEqual(len(ids), 5)
        for c in data["cases"]:
            self.assertTrue(P.valid_pending_items(c["prev"]) or c["prev"] == [], c["id"])
            t = c["turn"]
            self.assertTrue(t["kind"] and t["input"] and t["reply"], c["id"])
            msg = P.build_message(c["prev"], t)
            self.assertIn(t["reply"].strip()[:20], msg)
            self.assertIn("（なし）" if not c["prev"] else c["prev"][0], msg)
            e = c["expect"]
            self.assertLessEqual(set(e), {"must", "forbid", "only_must"}, c["id"])
            self.assertIsInstance(e.get("only_must", False), bool, c["id"])
            for rx in e["must"] + ([e["forbid"]] if e.get("forbid") else []):
                re.compile(rx)
            # 正しい答えが空の一覧の例は、何か 1 行でも出たら誤りにする（forbid "."）
            if not e["must"]:
                self.assertEqual(e.get("forbid"), ".", c["id"])

    def test_judge_examples_check(self):
        """tools/pending_cases.py の合否（判定器は呼ばない）。"""
        sys.path.insert(0, str(ROOT / "tools"))
        from pending_cases import check
        self.assertEqual(check({"must": [], "forbid": "."}, [])[0], True)
        self.assertEqual(check({"must": [], "forbid": "."}, ["何か"])[0], False)
        self.assertEqual(check({"must": ["A"]}, ["A の件", "B の件"])[0], True)  # only_must が無ければほかの行は許す
        self.assertEqual(check({"must": ["A"], "only_must": True}, ["A の件", "B の件"])[0], False)
        self.assertEqual(check({"must": ["A"], "only_must": True}, ["A の件"])[0], True)
        self.assertEqual(check({"must": ["A"], "only_must": True}, [])[0], False)  # 欠け
        self.assertEqual(check({"must": ["A"], "forbid": "Q-5"}, ["A の件", "Q-5 の件"])[0], False)


class Queue(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_in_order_and_cleans_up(self):
        for i in range(3):
            P.enqueue(self.d, "s1", {"i": i})
        seen = []
        self.assertEqual(P.drain(self.d, "s1", lambda e: seen.append(e["i"])), 3)
        self.assertEqual(seen, [0, 1, 2])
        self.assertFalse(P.queue_dir(self.d, "s1").exists())

    def test_picks_up_items_added_while_running(self):
        P.enqueue(self.d, "s1", {"i": 0})
        seen = []

        def process(e):
            seen.append(e["i"])
            if e["i"] == 0:
                P.enqueue(self.d, "s1", {"i": 1})  # 判定の途中で次のターンが終わった
        P.drain(self.d, "s1", process)
        self.assertEqual(seen, [0, 1])

    def test_other_judge_running(self):
        P.enqueue(self.d, "s1", {"i": 0})
        P.judge_root(self.d).mkdir(parents=True, exist_ok=True)
        with open(P.judge_root(self.d) / ".s1.lock", "w") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            self.assertEqual(P.drain(self.d, "s1", lambda e: self.fail("動いている judge に任せる")), 0)
        self.assertEqual(len(P.queued(self.d, "s1")), 1)

    def test_too_many_drops_oldest(self):
        for i in range(P.MAX_QUEUE + 3):
            P.enqueue(self.d, "s1", {"i": i})
        seen, logs = [], []
        P.drain(self.d, "s1", lambda e: seen.append(e["i"]), log=logs.append)
        self.assertEqual(seen, list(range(3, P.MAX_QUEUE + 3)))
        self.assertEqual(len(logs), 1)

    def test_kept(self):
        P.keep(self.d, "s1", {"items": Q}, now=time.time())
        old = P.kept_path(self.d, "old")
        old.write_text("{}")
        os.utime(old, (1, 1))
        P.keep(self.d, "s2", {"items": Q})
        self.assertFalse(old.exists())  # 古いものは捨てる
        self.assertEqual(P.take_kept(self.d, "s1"), {"items": Q})
        P.drop_kept(self.d, "s1")
        self.assertIsNone(P.take_kept(self.d, "s1"))


# ---- bin/claude-state（偽の kitten と偽の判定器） ------------------------------------------------

LS = [{"id": 1, "is_focused": True, "tabs": [
    {"id": 1, "title": "main", "is_active": True, "windows": [{"id": 1, "user_vars": {"role": "main"}, "is_focused": True}]},
    {"id": 3, "title": "standby", "is_active": False, "windows": [{"id": 4, "user_vars": {"role": "dev-b"}, "is_focused": True}]},
]}]

FAKE_JUDGE = r'''#!{py}
# 偽の判定器: 標準入力を 1 つずつ記録し、answers の頭から 1 つ答える（"FAIL" は終了コード 1、"SLEEP" は眠る）
import json, os, sys, time
d = {d!r}
msg = sys.stdin.read()
with open(os.path.join(d, "judge_inputs.jsonl"), "a") as f:
    f.write(json.dumps({{"msg": msg, "env": {{k: os.environ.get(k) for k in ("CLAUDE_KITTY_STATE", "KITTY_WINDOW_ID", "CLAUDE_STATE_PENDING_PROMPT")}}}}) + "\n")
p = os.path.join(d, "answers.json")
answers = json.load(open(p))
a = answers.pop(0) if answers else "FAIL"
json.dump(answers, open(p, "w"))
if a == "FAIL":
    sys.exit(1)
if a == "SLEEP":
    time.sleep(30)
sys.stdout.write(a)
'''


class Cli(unittest.TestCase):
    SID = "sess-p"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        calls = self.d / "kitten_calls"
        (self.d / "ls.json").write_text(json.dumps(LS))
        k = self.d / "kitten"
        k.write_text(f"#!{sys.executable}\nimport json, sys\na = sys.argv[1:]\n"
                     f"open({str(calls)!r}, 'a').write(json.dumps(a) + '\\n')\n"
                     f"if 'ls' in a:\n    sys.stdout.write(open({str(self.d / 'ls.json')!r}).read())\n")
        k.chmod(0o755)
        self.calls = calls
        j = self.d / "judge"
        j.write_text(FAKE_JUDGE.format(py=sys.executable, d=str(self.d)))
        j.chmod(0o755)
        self.answers([])
        (self.d / "kitty").mkdir()
        (self.d / "kitty" / "kitty.conf").write_text("background #232627\n")
        self.conf = self.d / "c.json"
        self.set_conf(enabled=True)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE_", "KITTY_"))}
        self.env.update(CLAUDE_KITTY_KITTEN=str(k), CLAUDE_KITTY_CONFIG=str(self.conf), XDG_CONFIG_HOME=str(self.d),
                        XDG_RUNTIME_DIR=str(self.d), XDG_STATE_HOME=str(self.d / "xstate"),
                        CLAUDE_STATE_SKIP_NESTED_CHECK="1", KITTY_WINDOW_ID="4", KITTY_LISTEN_ON="unix:/fake/kitty-1")
        self.sdir = self.d / "claude-state"
        self.transcript = self.d / "t.jsonl"
        self.transcript.write_text("")

    def tearDown(self):
        self.wait_judge()
        for c in self.kcalls():
            for bad in FORBIDDEN:
                self.assertNotIn(bad, c)
        self.tmp.cleanup()

    def set_conf(self, **pj):
        pj.setdefault("command", [str(self.d / "judge")])
        self.conf.write_text(json.dumps({"state": {"pending_judge": pj, "notice": {"prefix": ["【通知】"]}}}))

    def answers(self, items):
        (self.d / "answers.json").write_text(json.dumps(
            [a if isinstance(a, str) else json.dumps({"type": "result", "result": json.dumps({"pending": a}),
                                                      "is_error": False}) for a in items]))

    def kcalls(self):
        return [json.loads(x) for x in self.calls.read_text().splitlines()] if self.calls.exists() else []

    def inputs(self):
        p = self.d / "judge_inputs.jsonl"
        return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []

    def hook(self, event, payload=None, **env):
        text = json.dumps(dict({"session_id": self.SID, "transcript_path": str(self.transcript)}, **(payload or {})))
        r = subprocess.run([sys.executable, str(STATE_BIN), "hook", event], input=text, capture_output=True, text=True,
                           env=dict(self.env, **env), timeout=20)
        self.assertEqual((r.returncode, r.stdout), (0, ""), r.stderr)

    def hook_out(self, event, payload=None, **env):
        """hook を呼び、stdout の JSON（無ければ None）を返す。"""
        text = json.dumps(dict({"session_id": self.SID, "transcript_path": str(self.transcript)}, **(payload or {})))
        r = subprocess.run([sys.executable, str(STATE_BIN), "hook", event], input=text, capture_output=True, text=True,
                           env=dict(self.env, **env), timeout=20)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(r.stdout.isascii())
        return json.loads(r.stdout) if r.stdout else None

    def cli(self, *args, **env):
        return subprocess.run([sys.executable, str(STATE_BIN), *args], capture_output=True, text=True,
                              env=dict(self.env, **env), timeout=30)

    def state(self):
        p = self.sdir / f"{self.SID}.json"
        return json.loads(p.read_text()) if p.exists() else None

    def wait_judge(self, timeout=15):
        """切り離して起動された judge が終わるまで待つ（待ち行列が空で、ロックが空いている）。"""
        root = self.d / "claude-state" / "pending-judge"
        end = time.time() + timeout
        while time.time() < end:
            if not list((root / self.SID).glob("*.json")) if (root / self.SID).exists() else True:
                lock = root / f".{self.SID}.lock"
                if not lock.exists():
                    return
                with open(lock, "w") as f:
                    try:
                        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        return
                    except BlockingIOError:
                        pass
            time.sleep(0.05)
        self.fail("judge が終わらない")

    def turn(self, prompt, reply, origin="human", **payload):
        """1 ターン: UserPromptSubmit → 会話記録に書く → Stop（判定が起動する）→ 判定の終わりを待つ。"""
        self.hook("UserPromptSubmit", dict({"prompt": prompt}, **payload))
        mid = self.state()
        with open(self.transcript, "a") as f:
            f.write(user(prompt, origin=origin) + "\n" + assistant(reply, mid=f"m{time.time_ns()}") + "\n")
        self.hook("Stop", {"last_assistant_message": reply})
        self.wait_judge()
        return mid

    def errors(self):
        p = self.sdir / "errors.log"
        return p.read_text() if p.exists() else ""

    def test_question_back_keeps_waiting(self):
        self.answers([Q, Q])
        self.turn("色を決めたい", "トンマナ A・B・C のどれにしますか")
        st = self.state()
        self.assertEqual((st["state"], st["reason"], st["pending"]["items"]), ("waiting", "pending", Q))
        self.assertEqual([c[-1] for c in self.kcalls() if "set-colors" in c][-1], f"background={WAITING_BG}")
        during = self.turn("B ってどういう意味？", "B は落ち着いた色です。どれにしますか")
        self.assertEqual((during["state"], during["pending"]["stale"]), ("working", True))  # 人が打ったターンの間は色を出さない
        st = self.state()
        self.assertEqual((st["state"], st["pending"]["stale"]), ("waiting", False))  # 判定で同じ一覧 → 戻る
        msgs = [x["msg"] for x in self.inputs()]
        self.assertIn("（なし）", msgs[0])
        self.assertIn("## 前回までの判断待ち\n- " + Q[0], msgs[1])
        self.assertIn("（種類: ユーザー）\nB ってどういう意味？", msgs[1])
        self.assertIn("B は落ち着いた色です", msgs[1])
        e = self.inputs()[0]["env"]
        self.assertEqual((e["CLAUDE_KITTY_STATE"], e["KITTY_WINDOW_ID"]), ("off", None))
        self.assertTrue(e["CLAUDE_STATE_PENDING_PROMPT"].endswith("pending_prompt.txt"))

    def test_answer_clears(self):
        self.answers([Q, []])
        self.turn("色を決めたい", "トンマナ A・B・C のどれにしますか")
        self.turn("B で", "B にしました")
        st = self.state()
        self.assertNotIn("pending", st)
        self.assertEqual(st["state"], "done")

    def test_notice_turn_keeps_colour(self):
        self.answers([Q, Q])
        self.turn("色を決めたい", "トンマナ A・B・C のどれにしますか")
        prompt = '<cross-session-message from="x" from-name="aom-ops">【通知】ゲームを空けました</cross-session-message>'
        during = self.turn(prompt, "了解", origin="peer")
        self.assertEqual((during["state"], during["pending"]["stale"]), ("waiting", False))
        self.assertEqual(self.state()["state"], "waiting")

    def test_judge_failure_keeps_list(self):
        self.answers([Q, "FAIL", "not json", json.dumps({"result": '{"pending": [1]}'})])
        self.turn("色を決めたい", "トンマナ A・B・C のどれにしますか")
        for i in range(3):
            self.turn(f"質問 {i}", "答え")
            st = self.state()
            self.assertEqual((st["state"], st["pending"]["items"], st["pending"]["stale"]), ("waiting", Q, False), i)
        log = self.errors()
        self.assertIn("終了コード 1", log)
        self.assertIn("JSON でない", log)
        self.assertIn("文字列のリスト", log)

    def test_timeout(self):
        self.set_conf(enabled=True, timeout_sec=1)
        self.answers([Q, "SLEEP"])
        self.turn("色を決めたい", "トンマナ A・B・C のどれにしますか")
        self.turn("うーん", "どれにしますか")
        self.assertEqual((self.state()["state"], self.state()["pending"]["items"]), ("waiting", Q))
        self.assertIn("1 秒で終わらなかった", self.errors())

    def test_disabled_does_not_start(self):
        self.set_conf(enabled=False)
        self.answers([Q])
        self.turn("色を決めたい", "トンマナ A・B・C のどれにしますか")
        self.assertEqual(self.inputs(), [])
        self.assertFalse((self.sdir / "pending-judge" / self.SID).exists())
        # 無効のときは、判定のための欄の無い記録だけ（pending・human_at を増やさない）
        old_keys = {"session_id", "state", "since", "updated", "reason", "waits", "agents", "main", "seen", "quiet",
                    "seen_before", "window", "socket", "role", "pid", "cwd", "background", "idle_background", "done_dwell",
                    "prompt_at"}  # prompt_at は判定と関係なく残す（止めたターンの判定。lib/interrupted.py）
        self.assertLessEqual(set(self.state()), old_keys)
        self.conf.write_text(json.dumps({"state": {}}))  # 書かなければ無効（既定）
        self.turn("もう一度", "はい")
        self.assertEqual(self.inputs(), [])

    def test_disabling_clears_left_list(self):
        self.answers([Q])
        self.turn("色を決めたい", "トンマナ A・B・C のどれにしますか")
        self.assertEqual(self.state()["state"], "waiting")
        self.set_conf(enabled=False)
        self.turn("<cross-session-message from=\"x\">【通知】済み</cross-session-message>", "了解", origin="peer")
        self.assertNotIn("pending", self.state())
        self.assertNotEqual(self.state()["state"], "waiting")

    def test_unexpected_error_keeps_queue_going(self):
        cs = load_cli()
        self.hook("UserPromptSubmit", {"prompt": "x"})
        for i in range(2):
            cs.start_judge({"session_id": self.SID, "transcript_path": str(self.transcript)}, self.env, "done",
                           now=10 + i, spawn=lambda a: None)
        calls = []

        def run(argv, **kw):
            calls.append(1)
            if len(calls) == 1:
                raise KeyError("boom")
            return subprocess.CompletedProcess(argv, 0, json.dumps({"pending": Q}), "")
        env = dict(self.env)
        old = dict(os.environ)
        os.environ.clear()
        os.environ.update(env)
        try:
            self.assertEqual(cs.cmd_judge(env, self.SID, run=run), 0)
        finally:
            os.environ.clear()
            os.environ.update(old)
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.state()["pending"]["items"], Q)
        self.assertIn("KeyError", self.errors())

    def test_clear_during_judge_wins(self):
        self.answers([Q])
        self.turn("色を決めたい", "トンマナ A・B・C のどれにしますか")
        cs = load_cli()
        cs.start_judge({"session_id": self.SID, "transcript_path": str(self.transcript)}, self.env, "done",
                       spawn=lambda a: None)

        def run(argv, **kw):  # 判定の途中に、手で下ろす
            r = self.cli("pending", "--clear", self.SID)
            self.assertEqual(r.returncode, 0, r.stderr)
            return subprocess.CompletedProcess(argv, 0, json.dumps({"pending": Q}), "")
        old = dict(os.environ)
        os.environ.clear()
        os.environ.update(self.env)
        try:
            cs.cmd_judge(dict(self.env), self.SID, run=run)
        finally:
            os.environ.clear()
            os.environ.update(old)
        self.assertNotIn("pending", self.state())  # 判定の結果で戻さない

    def test_not_started_for_subagent_off_or_outside(self):
        self.answers([Q])
        self.hook("UserPromptSubmit", {"prompt": "x"})
        self.hook("Stop", {"agent_id": "a1"})
        self.hook("Stop", {}, CLAUDE_KITTY_STATE="off")
        self.hook("Stop", {}, KITTY_WINDOW_ID="")
        self.hook("StopFailure", {})
        self.wait_judge()
        self.assertEqual(self.inputs(), [])

    def test_start_judge_skips(self):
        cs = load_cli()
        env = dict(self.env)
        got = []
        base = {"session_id": self.SID, "transcript_path": str(self.transcript)}
        for result, payload in (("off", base), ("nested claude", base), ("outside kitty", base),
                                ("done", dict(base, agent_id="a")), ("done", dict(base, transcript_path=None))):
            self.assertEqual(cs.start_judge(payload, env, result, spawn=got.append), "skip", (result, payload))
        self.assertEqual(cs.start_judge(base, env, "done", spawn=got.append), "started")
        self.assertEqual(got[0][-2:], ["judge", self.SID])
        self.assertEqual(len(P.queued(self.sdir, self.SID)), 1)
        for f in P.queued(self.sdir, self.SID):
            f.unlink()  # 起動していない judge の分（後片付けで待たない）

    def test_two_turns_in_order(self):
        # 判定が走る前に 2 つのターンが終わった: 古い順に、前の出力をつないで判定する
        cs = load_cli()
        self.hook("UserPromptSubmit", {"prompt": "x"})
        with open(self.transcript, "a") as f:
            f.write(user("1 つ目") + "\n" + assistant("A と B どちらに？", "m1") + "\n")
        cs.start_judge({"session_id": self.SID, "transcript_path": str(self.transcript)}, self.env, "done", now=10,
                       spawn=lambda a: None)
        with open(self.transcript, "a") as f:
            f.write(user("2 つ目") + "\n" + assistant("C もどうしますか", "m2") + "\n")
        cs.start_judge({"session_id": self.SID, "transcript_path": str(self.transcript)}, self.env, "done", now=11,
                       spawn=lambda a: None)
        self.answers([["A か B"], ["A か B", "C"]])
        r = self.cli("judge", self.SID)
        self.assertEqual(r.returncode, 0, r.stderr)
        msgs = [x["msg"] for x in self.inputs()]
        self.assertEqual(len(msgs), 2)
        self.assertIn("1 つ目", msgs[0])
        self.assertNotIn("2 つ目", msgs[0])  # Stop の時点の大きさまでしか読まない
        self.assertIn("- A か B", msgs[1])
        self.assertIn("2 つ目", msgs[1])
        self.assertEqual(self.state()["pending"]["items"], ["A か B", "C"])

    def test_pending_command_and_clear_from_another_pane(self):
        self.answers([Q])
        self.turn("色を決めたい", "トンマナ A・B・C のどれにしますか")
        r = self.cli("pending", self.SID)
        self.assertEqual(r.stdout, f"- {Q[0]}\n")
        r = self.cli("pending", "--json", CLAUDE_CODE_SESSION_ID=self.SID)
        self.assertEqual(json.loads(r.stdout)["items"], Q)
        r = self.cli("pending")  # ペインの記録から探す
        self.assertEqual(r.stdout, f"- {Q[0]}\n")
        n = len(self.kcalls())
        r = self.cli("pending", "--clear", self.SID, KITTY_WINDOW_ID="9")  # 統括のペインから下ろす
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "done"), r.stderr)
        st = self.state()
        self.assertEqual((st["window"], st["state"]), (4, "done"))  # 記録のペインのまま
        self.assertNotIn("pending", st)
        self.assertIn(["@", "--to", "unix:/fake/kitty-1", "set-colors", "--match", "id:4", "background=#222b25"],
                      self.kcalls()[n:])
        self.assertEqual(self.cli("pending", self.SID).stdout, "（判断待ちは無い）\n")
        self.assertEqual(self.cli("pending", "--clear", "nobody").returncode, 1)
        r = self.cli("list")
        self.assertIn("done", r.stdout)

    def test_list_shows_pending(self):
        self.answers([Q])
        self.turn("色を決めたい", "トンマナ A・B・C のどれにしますか")
        self.assertIn("(pending 1)", self.cli("list").stdout)

    def test_resume_restores_after_session_end(self):
        self.answers([Q])
        self.turn("色を決めたい", "トンマナ A・B・C のどれにしますか")
        self.hook("SessionEnd")
        self.assertIsNone(self.state())
        self.hook("SessionStart", {"source": "resume"})
        st = self.state()
        self.assertEqual((st["state"], st["pending"]["items"]), ("waiting", Q))
        self.assertFalse((self.sdir / "pending-judge" / ".kept" / f"{self.SID}.json").exists())
        self.hook("SessionEnd")
        self.hook("SessionStart", {"source": "startup"})  # 新しい会話には持ち越さない
        self.assertNotIn("pending", self.state())

    def test_resume_restores_waiting_color_and_tab_mark(self):
        # claude-roster restart・reboot は、待受中（問いを残した・判断待ち）のセッションも止めて同じ会話を resume する。
        # 開き直したあと、判断待ちの一覧と一緒に、待受中の色とタブの「●」が戻ること
        self.answers([Q])
        self.turn("色を決めたい", "トンマナ A・B・C のどれにしますか")
        self.assertEqual(self.cli("waiting").returncode, 0)  # 担当が手で付けた「問いを残した」
        waiting_bg = ["@", "--to", "unix:/fake/kitty-1", "set-colors", "--match", "id:4", "background=#2e2a22"]
        mark = ["@", "--to", "unix:/fake/kitty-1", "set-tab-title", "--match", "id:3", "● standby"]
        for end in (True, False):  # SessionEnd が来た（SIGTERM で穏やかに終わった）・来なかった
            if end:
                self.hook("SessionEnd")
                self.assertIsNone(self.state())
            n = len(self.kcalls())
            self.hook("SessionStart", {"source": "resume"})
            st = self.state()
            self.assertEqual((st["state"], st["reason"], st["pending"]["items"]), ("waiting", "pending", Q), end)
            self.assertEqual(st["waits"], {}, end)  # セッションが付けた待ちは戻らない（判断待ちが待受中を保つ）
            calls = self.kcalls()[n:]
            if end:
                self.assertIn(waiting_bg, calls)
                self.assertIn(mark, calls)

    def test_judge_after_session_end_is_dropped(self):
        cs = load_cli()
        self.hook("UserPromptSubmit", {"prompt": "x"})
        cs.start_judge({"session_id": self.SID, "transcript_path": str(self.transcript)}, self.env, "done",
                       spawn=lambda a: None)
        self.hook("SessionEnd")
        self.answers([Q])
        self.assertEqual(self.cli("judge", self.SID).returncode, 0)
        self.assertEqual(self.inputs(), [])
        self.assertIsNone(self.state())

    # ---- nq ----------------------------------------------------------------------------------

    def assert_block(self, out, reason):
        self.assertEqual(out, {"decision": "block", "reason": reason,
                               "hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "suppressOriginalPrompt": True}})

    def with_two(self, manual=False):
        """判断待ち 2 件の記録を作る（manual なら担当が手で付けた「問いを残した」も）。"""
        self.answers([Q + ["もう 1 つ"]])
        self.turn("色を決めたい", "トンマナ A・B・C のどれにしますか。もう 1 つ")
        if manual:
            self.assertEqual(self.cli("waiting").returncode, 0)
        st = self.state()
        self.assertEqual((st["state"], len(st["pending"]["items"])), ("waiting", 2))
        return st

    def run_in_env(self, fn):
        old = dict(os.environ)
        os.environ.clear()
        os.environ.update(self.env)
        try:
            return fn()
        finally:
            os.environ.clear()
            os.environ.update(old)

    def test_nq_only_clears_without_turn(self):
        before = self.with_two()
        n = len(self.kcalls())
        self.assert_block(self.hook_out("UserPromptSubmit", {"prompt": "nq"}), "判断待ちを下ろした（2 件）")
        st = self.state()
        self.assertNotIn("pending", st)
        self.assertEqual((st["state"], st["main"], st.get("human_at")), ("done", False, before.get("human_at")))
        self.assertIn(["@", "--to", "unix:/fake/kitty-1", "set-colors", "--match", "id:4", "background=#222b25"],
                      self.kcalls()[n:])   # 待受の色が下りる
        self.assertEqual(self.inputs()[1:], [])   # 判定は起動しない（Stop が来ない）

    def test_nq_only_writes_no_message_record(self):
        cs = load_cli()
        payload = {"session_id": self.SID, "prompt": "nq"}
        self.assertEqual(cs.note_records("UserPromptSubmit", payload, self.env, "done"), 0)
        self.assertEqual(cs.nq_kind_of("UserPromptSubmit", payload, self.env), "only")
        self.assertIsNone(cs.nq_kind_of("UserPromptSubmit", payload, dict(self.env, CLAUDE_KITTY_STATE="off")))
        self.assertIsNone(cs.nq_kind_of("Stop", payload, self.env))

    LOGIN = ("waiting", "--tag", "login", "--until", "9999999999")

    def edit(self, **kw):
        p = self.sdir / f"{self.SID}.json"
        p.write_text(json.dumps(dict(self.state(), **kw)))

    def nq(self, reason=None, prompt="nq"):
        out = self.hook_out("UserPromptSubmit", {"prompt": prompt})
        if reason is not None:
            self.assert_block(out, reason)
        return out

    def test_nq_only_clears_manual(self):
        self.with_two(manual=True)
        self.nq("判断待ち（2 件）と、セッションが付けた待ちを下ろした", " NQ ")
        st = self.state()
        self.assertEqual((st["state"], st["main"], st["waits"]), ("done", False, {}))
        self.assertNotIn("pending", st)
        # 新しいターンで付けた待ち・新しい判断待ちは、ふつうに立つ
        self.hook_out("UserPromptSubmit", {"prompt": "次"})
        self.assertEqual(self.cli("waiting").stdout.strip(), "waiting")
        self.answers([["新しい問い"]])
        self.hook("Stop")
        self.wait_judge()
        st = self.state()
        self.assertEqual((st["state"], list(st["waits"]), st["pending"]["items"]), ("waiting", ["manual"], ["新しい問い"]))

    def test_nq_only_manual_alone(self):
        for enabled in (True, False):   # 判断待ちの判定を使わない端末でも同じ
            with self.subTest(enabled=enabled):
                self.set_conf(enabled=enabled)
                self.hook_out("UserPromptSubmit", {"prompt": "x"})
                self.assertEqual(self.cli("waiting").stdout.strip(), "waiting")
                self.hook("Stop")
                self.wait_judge()
                self.assertEqual(self.state()["state"], "waiting")
                n = len(self.kcalls())
                self.nq("セッションが付けた待ちを下ろした")
                st = self.state()
                self.assertEqual((st["state"], st["main"], st["waits"]), ("done", False, {}))
                self.assertEqual("pending_cut_at" in st, enabled)
                self.assertIn(["@", "--to", "unix:/fake/kitty-1", "set-colors", "--match", "id:4", "background=#222b25"],
                              self.kcalls()[n:])

    def test_nq_keeps_and_names_the_rest(self):
        self.with_two(manual=True)
        self.assertEqual(self.cli(*self.LOGIN).stdout.strip(), "waiting")
        self.assertEqual(self.cli("waiting", "--tag", "deploy").stdout.strip(), "waiting")
        w = self.state()["waits"]
        for k, kind, agent in (("perm:main:1", "permission", None), ("perm:a1:2", "permission", "a1"), ("ask:t", "ask", None),
                               ("note:elicitation_dialog:main", "notify", None)):
            w[k] = {"kind": kind, "agent": agent, "at": 1}
        self.edit(waits=w, relay={"at": 1})
        rest = ("。残っている待ち: 許可の確認（2 件）、選択肢の問い、入力待ちの通知、ログイン待ち、名前つきの待ち（deploy）、"
                "ほかの端末からの連絡")
        self.nq("判断待ち（2 件）と、セッションが付けた待ちを下ろした" + rest)
        st = self.state()
        self.assertEqual((st["state"], set(st["waits"]), st["relay"]), ("waiting", set(w) - {"manual"}, {"at": 1}))
        self.nq("下ろす待ちは無い（0 件）" + rest)
        # 文の最後: 名前つきの待ちは人の入力の規則で消え、セッションが付けた待ちに数える。許可・選択肢の問いが閉じたことと、
        # 同じ入力で渡る連絡は出さない
        out = self.nq(prompt="次 nq")
        self.assertEqual(out["systemMessage"], "セッションが付けた待ちを下ろした。残っている待ち: 許可の確認、ログイン待ち")

    def test_nq_each_kept_wait(self):
        self.with_two()
        base = self.state()
        for k, w, relay, name in (("perm:main:1", {"kind": "permission", "agent": None, "at": 1}, None, "許可の確認"),
                                  ("perm:a1:1", {"kind": "permission", "agent": "a1", "at": 1}, None, "許可の確認"),
                                  ("ask:t", {"kind": "ask", "agent": None, "at": 1}, None, "選択肢の問い"),
                                  ("note:agent_needs_input:main", {"kind": "notify", "agent": None, "at": 1}, None, "入力待ちの通知"),
                                  ("manual:login", {"kind": "manual", "agent": None, "at": 1, "hold": True, "expires": 9e9}, None,
                                   "ログイン待ち"),
                                  ("manual:x", {"kind": "manual", "agent": None, "at": 1}, None, "名前つきの待ち（x）"),
                                  (None, None, {"at": 1}, "ほかの端末からの連絡")):
            with self.subTest(name):
                self.edit(**dict(base, waits={k: w} if k else {}, relay=relay))
                self.nq(f"判断待ちを下ろした（2 件）。残っている待ち: {name}")
                self.assertEqual(self.state()["state"], "waiting")

    def test_nq_drops_dead_login(self):
        self.with_two()
        self.edit(waits={"manual:login": {"kind": "manual", "agent": None, "at": 1, "hold": True, "expires": 2}})
        self.nq("判断待ちを下ろした（2 件）")   # 期限の切れた印は、残りにも消したものにも出さない
        self.assertEqual((self.state()["state"], self.state()["waits"]), ("done", {}))

    def context(self, prompt="次の件です", **payload):
        """ふつうの入力の hook が担当に添える文（無ければ None）。画面の行は出さない。"""
        out = self.hook_out("UserPromptSubmit", dict({"prompt": prompt}, **payload))
        if out is None:
            return None
        self.assertEqual((set(out), set(out["hookSpecificOutput"])),
                         ({"hookSpecificOutput"}, {"hookEventName", "additionalContext"}))
        return out["hookSpecificOutput"]["additionalContext"]

    def idle(self):
        self.hook("UserPromptSubmit", {"prompt": "x"})
        self.hook("Stop")
        self.wait_judge()

    NOTE = ("[claude-state] ユーザーは {} に `nq` と打って、直前までの問い（まだ答えていない問い）を取り下げた。"
            "聞き直さなくてよい。返答で nq に触れなくてよい。")
    NOTE_ENDED = ("[claude-state] ユーザーは {} に `nq` と打って、その時点までの問いを取り下げた。聞き直さなくてよい。"
                  "そのあとの返答で出した問いは、取り下げられていない。返答で nq に触れなくてよい。")

    def when(self):
        return time.strftime("%H:%M", time.localtime(self.state()["nq_at"]))

    def test_next_prompt_tells_once(self):
        self.idle()
        for enabled in (True, False):
            self.set_conf(enabled=enabled)
            for prompt in ("次の件です", '<cross-session-message from="x">お願い</cross-session-message>',
                           '<cross-session-message from="x">【通知】済み</cross-session-message>',
                           "<task-notification><task-id>a</task-id></task-notification>"):
                with self.subTest(prompt, enabled=enabled):
                    self.nq("下ろす待ちは無い（0 件）")
                    self.nq("下ろす待ちは無い（0 件）")
                    want = self.NOTE.format(self.when())
                    self.assertIsNone(self.context(prompt, agent_id="a1"))
                    self.assertEqual(self.context(prompt), want)
                    self.assertIsNone(self.context(prompt))
                    self.hook("Stop")
                    self.wait_judge()

    def test_next_prompt_in_the_middle_of_a_turn(self):
        self.idle()
        self.hook("UserPromptSubmit", {"prompt": "y"})
        self.nq()
        self.assertEqual(self.context(), self.NOTE.format(time.strftime("%H:%M")))
        self.assertIsNone(self.context())

    def test_next_prompt_after_another_turn_ended(self):
        # UserPromptSubmit なしで本体が再開し、新しい問いを出して終わった: その問いは取り下げられていない
        for end in ("Stop", "StopFailure"):
            with self.subTest(end):
                self.idle()
                self.nq()
                self.hook("PreToolUse", {"tool_name": "Bash", "tool_input": {}})
                self.hook(end)
                self.wait_judge()
                want = self.NOTE_ENDED.format(self.when())
                self.assertEqual(self.context(), want)
                self.assertIsNone(self.context())

    def test_note_shows_date_of_another_day(self):
        self.idle()
        self.nq()
        at = time.mktime((2026, 3, 4, 5, 6, 0, 0, 0, -1))
        self.edit(nq_at=at)
        self.assertEqual(self.context(), self.NOTE.format("3/4 05:06"))

    def test_note_waits_for_a_written_record(self):
        import contextlib
        self.idle()
        self.nq()
        want = self.NOTE.format(self.when())
        cs = load_cli()

        @contextlib.contextmanager
        def no_lock(*a, **k):
            yield False
        cs.session_lock = no_lock
        self.assertIsNone(self.call_hook_inproc(cs, "x"))
        cs = load_cli()
        cs.who = lambda env: (None, True)   # 入れ子の claude
        self.assertIsNone(self.call_hook_inproc(cs, "x"))
        self.assertEqual(self.context(), want)

    def test_note_over_resume(self):
        for end in (True, False):
            for source in ("resume", "startup", "clear"):
                with self.subTest(end=end, source=source):
                    self.idle()
                    self.nq()
                    self.hook("Stop")
                    self.wait_judge()
                    want = self.NOTE_ENDED.format(self.when())
                    if end:
                        self.hook("SessionEnd")
                        self.assertIsNone(self.state())
                    self.hook("SessionStart", {"source": source})
                    self.assertEqual(self.context(), want if source == "resume" else None)
                    if source == "resume":
                        self.assertFalse(P.kept_path(self.sdir, self.SID).exists())

    def test_session_end_and_the_kept_list(self):
        kept = P.kept_path(self.sdir, self.SID)
        P.keep(self.sdir, self.SID, {"items": Q, "at": 1, "stale": False})   # 古い形（一覧だけ）
        self.hook("SessionEnd")
        self.assertTrue(kept.exists())    # 記録の無い終わりでは消さない
        self.hook("SessionStart", {"source": "resume"})
        self.assertEqual(self.state()["pending"]["items"], Q)
        self.nq("判断待ちを下ろした（1 件）")
        P.keep(self.sdir, self.SID, {"items": Q, "at": 1, "stale": False})
        self.hook("SessionStart", {"source": "resume"})   # SessionEnd が来なかった開き直し: 取り下げた問いを控えから戻さない
        self.assertNotIn("pending", self.state())
        self.assertFalse(kept.exists())
        self.assertIsNotNone(self.context())
        P.keep(self.sdir, self.SID, {"items": Q, "at": 1, "stale": False})
        self.hook("SessionEnd")    # 残すものが無い終わり: 古い控えも消す
        self.assertFalse(kept.exists())

    def test_nq_tail_only_its_own_note(self):
        self.with_two(manual=True)
        self.nq()
        out = self.nq(prompt="別の件です nq")
        self.assertIn("ユーザーの文の最後の「nq」", out["hookSpecificOutput"]["additionalContext"])
        self.assertIsNone(self.context())

    def test_nq_tail_with_pasted_mark(self):
        for body in ("お願い", "【通知】済み"):
            with self.subTest(body):
                self.hook_out("UserPromptSubmit", {"prompt": "x"})
                self.cli("waiting")
                self.hook("Stop")
                self.wait_judge()
                out = self.nq(prompt=f'<pasted_content id="a"><cross-session-message from="x">{body}</cross-session-message>'
                                     '</pasted_content id="a">\nこれ nq')
                self.assertEqual(out["systemMessage"], "セッションが付けた待ちを下ろした")
                self.assertEqual((self.state()["state"], self.state()["waits"]), ("working", {}))
                self.hook("Stop")
                self.wait_judge()

    def remark(self, since, checked=None):
        r = self.cli("remark", self.SID, "--since", repr(since), *(["--checked", repr(checked)] if checked else []))
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.strip()

    def test_remark_after_nq(self):
        # 開き直しの印の付け直しは、付け直すかを決める印を読んだあとの nq を見て、やめる
        for name in ("印を読んだ後", "止め始めた後", "開き直した後", "引数の無い呼び方"):
            with self.subTest(name):
                self.hook_out("UserPromptSubmit", {"prompt": "x"})
                self.cli("waiting")
                self.hook("Stop")
                self.wait_judge()
                checked = time.time()
                if name == "印を読んだ後":
                    self.nq()
                since = time.time()
                if name == "止め始めた後":
                    self.nq()
                self.hook("SessionEnd")
                self.assertEqual(self.remark(since, checked), "not yet")
                self.hook("SessionStart", {"source": "resume"})
                if name in ("開き直した後", "引数の無い呼び方"):
                    self.nq()
                self.assertEqual(self.remark(since, None if name == "引数の無い呼び方" else checked), "moved on (nq)")
                self.assertEqual(self.state()["waits"], {})
        # 印を読む前の nq（そのあとに付けた待ち）は、付け直しを止めない
        checked = time.time()
        self.hook("SessionEnd")
        self.hook("SessionStart", {"source": "resume"})
        self.assertEqual(self.remark(checked, checked), "waiting")

    def test_nq_only_zero_and_edges(self):
        self.hook("UserPromptSubmit", {"prompt": "x"})
        self.hook("Stop")
        self.wait_judge()
        self.assert_block(self.hook_out("UserPromptSubmit", {"prompt": "nq"}), "下ろす待ちは無い（0 件）")
        self.assertIsInstance(self.state()["pending_cut_at"], float)
        self.assert_block(self.hook_out("UserPromptSubmit", {"prompt": "nq"}, KITTY_WINDOW_ID=""), "下ろす待ちは無い（0 件）")
        self.assert_block(self.hook_out("UserPromptSubmit", {"prompt": "nq", "session_id": "nobody"}), "下ろす待ちは無い（0 件）")
        self.assertFalse((self.sdir / "nobody.json").exists())   # 記録の無いセッションに記録を作らない
        self.assertIsNone(self.hook_out("UserPromptSubmit", {"prompt": "nq"}, CLAUDE_KITTY_STATE="off"))
        self.assertIsNone(self.hook_out("UserPromptSubmit", {"prompt": "nq", "agent_id": "a1"}))
        self.assertNotIn("decision", self.hook_out("UserPromptSubmit", {"prompt": "nq wdt"}))   # ふつうの入力として送る

    def test_nq_disabled_keeps_no_cut(self):
        self.set_conf(enabled=False)
        self.hook("UserPromptSubmit", {"prompt": "x"})
        self.hook("Stop")
        self.assert_block(self.hook_out("UserPromptSubmit", {"prompt": "nq"}), "下ろす待ちは無い（0 件）")
        self.assertEqual(self.hook_out("UserPromptSubmit", {"prompt": "y nq"})["systemMessage"], "下ろす待ちは無い（0 件）")
        self.assertEqual(self.cli("pending", "--clear", self.SID).returncode, 0)
        self.assertNotIn("pending_cut_at", self.state())

    def test_nq_tail_clears_then_sends(self):
        self.with_two(manual=True)
        out = self.hook_out("UserPromptSubmit", {"prompt": "別の件です nq"})
        self.assertEqual(out["systemMessage"], "判断待ち（2 件）と、セッションが付けた待ちを下ろした")
        ctx = out["hookSpecificOutput"]["additionalContext"]
        self.assertEqual(out["hookSpecificOutput"]["hookEventName"], "UserPromptSubmit")
        for part in ("[claude-state]", "nq", "判断待ち", "聞き直さなくて", "明らかに文の一部なら"):
            self.assertIn(part, ctx)
        st = self.state()
        self.assertNotIn("pending", st)
        self.assertEqual((st["state"], st["main"], st["waits"]), ("working", True, {}))   # ふつうの入力の処理
        # そのターンの判定は、空の一覧から始まり、新しく尋ねた問いは立つ
        self.answers([["新しい問い"]])
        with open(self.transcript, "a") as f:
            f.write(user("別の件です nq") + "\n" + assistant("新しい問いです。どうしますか", mid="m-nq") + "\n")
        self.hook("Stop", {"last_assistant_message": "新しい問いです。どうしますか"})
        self.wait_judge()
        self.assertIn("## 前回までの判断待ち\n（なし）", self.inputs()[-1]["msg"])
        st = self.state()
        self.assertEqual((st["state"], st["pending"]["items"]), ("waiting", ["新しい問い"]))

    def test_nq_tail_zero_still_explains(self):
        self.hook("UserPromptSubmit", {"prompt": "x"})
        self.hook("Stop")
        self.wait_judge()
        out = self.hook_out("UserPromptSubmit", {"prompt": "見てくださいnq"})
        self.assertEqual(out["systemMessage"], "下ろす待ちは無い（0 件）")
        self.assertIn("明らかに文の一部なら", out["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(self.state()["state"], "working")
        self.assertIsNone(self.hook_out("UserPromptSubmit", {"prompt": "見てください"}))   # nq でなければ今までどおり

    def judge_with(self, during, first=None):
        """判定の途中に during() を呼ぶ。first があれば、その一覧を前のターンで立ててから。"""
        if first:
            self.answers([first])
            self.turn("色を決めたい", "トンマナ A・B・C のどれにしますか")
        else:
            self.hook("UserPromptSubmit", {"prompt": "x"})
        cs = load_cli()
        cs.start_judge({"session_id": self.SID, "transcript_path": str(self.transcript)}, self.env, "done",
                       spawn=lambda a: None)
        got = []

        def run(argv, **kw):
            got.append(during())
            return subprocess.CompletedProcess(argv, 0, json.dumps({"pending": ["判定中に出た問い"]}), "")
        self.run_in_env(lambda: cs.cmd_judge(dict(self.env), self.SID, run=run))
        self.assertEqual(len(got), 1)
        return got[0]

    def test_nq_during_judge_drops_result(self):
        cases = (("only", lambda: self.hook_out("UserPromptSubmit", {"prompt": "nq"})),
                 ("tail", lambda: self.hook_out("UserPromptSubmit", {"prompt": "y nq"})),
                 ("clear", lambda: self.cli("pending", "--clear", self.SID).returncode))
        fresh = False
        for first in (None, Q):
            for name, during in cases:
                with self.subTest(first=first, kind=name):
                    if fresh:   # 1 つずつ新しい置き場で（最後の分は tearDown が片付ける）
                        self.tearDown()
                        self.setUp()
                    fresh = True
                    out = self.judge_with(during, first)
                    self.assertNotIn("pending", self.state())   # 判定の結果で立てない
                    if name == "only" and not first:
                        self.assert_block(out, "下ろす待ちは無い（0 件。判定中のターンの分も立てない）")
                    elif name == "only":
                        self.assert_block(out, "判断待ちを下ろした（1 件）")
                    elif name == "clear":
                        self.assertEqual(out, 0)
                    else:
                        self.assertEqual(out["systemMessage"], "判断待ちを下ろした（1 件）" if first
                                         else "下ろす待ちは無い（0 件。判定中のターンの分も立てない）")

    def test_queue_before_nq_skipped(self):
        cs = load_cli()
        self.hook("UserPromptSubmit", {"prompt": "x"})
        cs.start_judge({"session_id": self.SID, "transcript_path": str(self.transcript)}, self.env, "done",
                       spawn=lambda a: None)
        self.assert_block(self.hook_out("UserPromptSubmit", {"prompt": "nq"}), "下ろす待ちは無い（0 件。判定中のターンの分も立てない）")
        # 時刻が数でない entry は飛ばさない（比べで例外を出さず、待ち行列を止めない）
        for bad in ("x", None, True):
            P.enqueue(self.sdir, self.SID, {"transcript_path": str(self.transcript), "end": 0, "at": bad})
        self.answers([[], [], []])
        self.assertEqual(self.cli("judge", self.SID).returncode, 0)
        self.assertEqual(len(self.inputs()), 3)   # nq より前の 1 件は判定器を呼ばない
        self.assertEqual(P.queued(self.sdir, self.SID), [])

    def test_cut_survives_resume(self):
        cs = load_cli()
        self.hook("UserPromptSubmit", {"prompt": "x"})
        cs.start_judge({"session_id": self.SID, "transcript_path": str(self.transcript)}, self.env, "done",
                       spawn=lambda a: None)
        self.hook_out("UserPromptSubmit", {"prompt": "nq"})
        self.hook("SessionStart", {"source": "resume"})
        self.assertIn("pending_cut_at", self.state())
        self.answers([Q])
        self.assertEqual(self.cli("judge", self.SID).returncode, 0)
        self.assertEqual(self.inputs(), [])
        self.assertNotIn("pending", self.state())

    def call_hook_inproc(self, cs, prompt):
        import io
        old_in, old_out = sys.stdin, sys.stdout
        sys.stdin = io.StringIO(json.dumps({"session_id": self.SID, "prompt": prompt}))
        sys.stdout = buf = io.StringIO()
        try:
            self.assertEqual(self.run_in_env(lambda: cs.cmd_hook("UserPromptSubmit", dict(self.env))), 0)
        finally:
            sys.stdin, sys.stdout = old_in, old_out
        return json.loads(buf.getvalue()) if buf.getvalue() else None

    def test_nq_only_blocks_on_busy_and_errors(self):
        import contextlib
        self.with_two()
        cs = load_cli()

        @contextlib.contextmanager
        def no_lock(*a, **k):
            yield False
        cs.session_lock = no_lock
        self.assert_block(self.call_hook_inproc(cs, "nq"),
                          "待ちを下ろせなかった（busy）。この区画で claude-state pending --clear と claude-state waiting --clear を打つと下ろせる")
        self.assertEqual(len(self.state()["pending"]["items"]), 2)   # 下ろしていない
        out = self.call_hook_inproc(cs, "y nq")
        self.assertTrue(out["systemMessage"].startswith("待ちを下ろせなかった（busy）"))
        self.assertIn("下ろすのには失敗し", out["hookSpecificOutput"]["additionalContext"])
        cs = load_cli()
        cs.nq_clear = lambda *a, **k: 1 / 0
        self.assert_block(self.call_hook_inproc(cs, "nq"),
                          "待ちを下ろせなかった（error）。この区画で claude-state pending --clear と claude-state waiting --clear を打つと下ろせる")
        cs = load_cli()
        cs.nq_output = lambda *a, **k: 1 / 0
        self.assert_block(self.call_hook_inproc(cs, "nq"),
                          "待ちを下ろせなかった（error）。この区画で claude-state pending --clear と claude-state waiting --clear を打つと下ろせる")
        self.assertIsNone(self.call_hook_inproc(cs, "y nq"))   # 文を送るほうは、何も出さずに送る
        cs = load_cli()
        cs.nq_kind_of = lambda *a, **k: 1 / 0   # 見分けるところで落ちても、nq だけなら止める
        self.assert_block(self.call_hook_inproc(cs, " nq "),
                          "待ちを下ろせなかった（error）。この区画で claude-state pending --clear と claude-state waiting --clear を打つと下ろせる")
        self.assertIsNone(self.call_hook_inproc(cs, "x"))
        self.assertIn("ZeroDivisionError", self.errors())

    def test_nq_time_is_taken_under_the_lock(self):
        # ロックを待つ間に終わったターンの判定も捨てる
        import contextlib
        self.with_two()
        cs = load_cli()
        real, got = cs.session_lock, []

        @contextlib.contextmanager
        def slow(*a, **k):
            time.sleep(0.05)
            with real(*a, **k) as ok:
                got.append(time.time())
                yield ok
        cs.session_lock = slow
        self.call_hook_inproc(cs, "nq")
        st = self.state()
        self.assertGreaterEqual(st["nq_at"], got[0])
        self.assertEqual(st["pending_cut_at"], st["nq_at"])

    def test_nq_and_other_prompt_in_parallel(self):
        self.with_two()
        procs = []
        for prompt in ("nq", "x", "nq", "x"):
            text = json.dumps({"session_id": self.SID, "transcript_path": str(self.transcript), "prompt": prompt})
            pr = subprocess.Popen([sys.executable, str(STATE_BIN), "hook", "UserPromptSubmit"], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=self.env)
            procs.append((pr, text))
        for pr, text in procs:
            pr.communicate(text, timeout=30)
            self.assertEqual(pr.returncode, 0)
        st = self.state()   # 壊れずに読める
        self.assertEqual(st["session_id"], self.SID)
        self.assertNotIn("pending", st)
        self.assertEqual(self.errors(), "")


if __name__ == "__main__":
    unittest.main(verbosity=1)
