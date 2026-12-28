#!/usr/bin/env python3
"""claude-prompt-suffix の単体テスト。python3 tests/prompt_suffix_test.py（標準ライブラリだけ）"""
import isolate  # noqa: F401  本物の KWin・kitty に届かないように、ほかより先に
import json
import os
import plistlib
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
import promptsuffix as P  # noqa: E402

BIN = ROOT / "bin" / "claude-prompt-suffix"


def paste(body, pid="f280"):
    """Claude Code 2.1.331 が hook の prompt に入れる、貼り付けた文の形（実物を写したもの）。"""
    return f'\n\n<pasted_content id="{pid}">\n{body}\n</pasted_content id="{pid}">\n'


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.cfg_path = self.d / "config.json"
        self.env = {"HOME": str(self.d / "home"), "CLAUDE_KITTY_CONFIG": str(self.cfg_path),
                    "XDG_RUNTIME_DIR": str(self.d), "XDG_CONFIG_HOME": str(self.d / "xdg")}
        (self.d / "home").mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def write_cfg(self, section):
        self.cfg_path.write_text(json.dumps({"prompt_suffix": section}))

    def cfg(self):
        return P.load_config(self.env)

    def find(self, text):
        return P.find(text, self.cfg()[0]["table"])

    def hook(self, prompt, **extra):
        data = dict({"hook_event_name": "UserPromptSubmit", "session_id": "s", "prompt": prompt}, **extra)
        return P.decide(json.dumps(data), self.env, now=1_800_000_000, os_name="Linux")


class Find(Base):
    def test_each_default(self):
        for name in ("wdt", "opt", "pre", "desc", "next", "ss", "aq", "sub", "htpre", "rec"):
            self.assertEqual(self.find(f"これはどう？ {name}"), [(name, None)], name)

    def test_case_insensitive_and_alone(self):
        self.assertEqual(self.find("WDT"), [("wdt", None)])
        self.assertEqual(self.find("Desc 2"), [("desc", "2")])

    def test_multiple(self):
        self.assertEqual(self.find("どれがいい？ opt wdt"), [("opt", None), ("wdt", None)])
        self.assertEqual(self.find("どれ opt wdt opt"), [("opt", None), ("wdt", None)])  # 同じものは 1 回

    def test_desc_with_number(self):
        self.assertEqual(self.find("ありがとう desc 2"), [("desc", "2")])
        self.assertEqual(self.find("desc 2,3"), [("desc", "2,3")])
        self.assertEqual(self.find("desc 1-3"), [("desc", "1-3")])
        self.assertEqual(self.find("opt desc 3"), [("opt", None), ("desc", "3")])

    def test_number_forms(self):
        self.assertEqual(self.find("desc 2、3"), [("desc", "2、3")])     # 全角の読点も番号の区切り
        self.assertEqual(self.find("desc 2，3"), [("desc", "2，3")])
        self.assertEqual(self.find("desc ２"), [])                        # 番号は ASCII の数字だけ
        self.assertEqual(self.find("desc2"), [])                          # 略号と番号の間には空白が要る（wdt2 と同じ）

    def test_ids_at_tail(self):
        # タスクリストの T<ID> と「英数字-数字」の項目の ID。書いたとおり（大文字小文字も）を渡す
        self.assertEqual(self.find("これについて desc T7"), [("desc", "T7")])
        self.assertEqual(self.find("desc T7,T9"), [("desc", "T7,T9")])
        self.assertEqual(self.find("どれ？ desc T27、T5"), [("desc", "T27、T5")])
        self.assertEqual(self.find("ここ desc 806-1"), [("desc", "806-1")])
        self.assertEqual(self.find("ここ desc ab-3"), [("desc", "ab-3")])
        self.assertEqual(self.find("ここ desc 1-3"), [("desc", "1-3")])         # 範囲の形は今までどおり
        self.assertEqual(self.find("ここ desc t7"), [("desc", "t7")])
        self.assertEqual(self.find("これについてdesc T7"), [("desc", "T7")])
        self.assertEqual(self.find("desc T7 wdt"), [("desc", "T7"), ("wdt", None)])
        # ID の形でないもの・番号を取らない略号の後ろの ID は拾わない
        for text in ("ここ desc T", "ここ desc T7x", "ここ desc 2-", "ここ desc -1", "ここ desc ab", "ここ desc ab-c",
                     "ここ desc Ｔ７", "ここ opt T7", "ここ T7", "ここ desc 12345", "ここ desc T12345"):
            self.assertEqual(self.find(text), [], text)

    def test_lead_form(self):
        # 文の頭に「desc 番号か ID」。後ろに文が続いてよい
        cases = {
            "desc 806-1": [("desc", "806-1")],
            "desc 2 もう少し詳しく": [("desc", "2")],
            "desc T7 のところをもう少し": [("desc", "T7")],
            "desc T7のところ": [("desc", "T7")],                 # ID の後ろが ASCII 以外の字なら区切り
            "desc 2、3について": [("desc", "2、3")],
            "desc 2、もう少し": [("desc", "2")],
            "Desc T5 please": [("desc", "T5")],
            "  desc 1-3 をまとめて": [("desc", "1-3")],
            "\n\ndesc 2 について\n2 行目": [("desc", "2")],      # 最初の空でない行
            "[Image #1] desc 3 の画面": [("desc", "3")],          # 頭の画像は除く
            "desc 2 について opt": [("desc", "2"), ("opt", None)],   # 頭と最後の両方
            "desc 2 ここ desc 2": [("desc", "2")],                # 同じものは 1 回
            paste("長いログ") + "desc 4 の件": [("desc", "4")],      # 貼り付けを除いた最初の行
        }
        for text, want in cases.items():
            self.assertEqual(self.find(text), want, text)

    def test_lead_form_not_picked(self):
        for text in ("desc を広げる件ですが", "description of the change", "desc is short for description",
                     "desc\n2","descT7 のところ", "desc2 のところ", "desc 2.5 は", "desc 2: について",
                     "desc T7x の件", "desc ２ について", "これ desc 2 について", "opt 2 について", "wdt T7 について",
                     "> desc 2 の引用", "$ desc 2 foo", "desc 2 --flag", "```\ndesc 2\n```", "/review desc 2 x",
                     "!desc 2 x", paste("desc 2 について") + "ありがとう",
                     "<task-notification>x</task-notification>\ndesc 2 について",
                     '<cross-session-message from="a">desc 2 について</cross-session-message>'):
            self.assertEqual(self.find(text), [], text)

    def test_lead_and_tail_cap(self):
        # 頭と最後で上限を超えたら、最後の並びは最後に書いた方を残す
        self.assertEqual(self.find("desc 2 について opt wdt pre aq"),
                         [("desc", "2"), ("wdt", None), ("pre", None), ("aq", None)])

    def test_id_shaped_custom_name_keeps_previous(self):
        # 名前が ID の形の独自の略号（t2）でも、前の略号を食わない
        self.write_cfg({"suffixes": {"t2": "x"}})
        self.assertEqual(P.find("ここ opt t2", self.cfg()[0]["table"]), [("opt", None), ("t2", None)])

    def test_lead_form_only_desc(self):
        # 設定で足した番号を取る略号は、頭の形では拾わない（文の最後では拾う）
        self.write_cfg({"suffixes": {"pick": {"text": "a", "with_number": "b {n}"}}})
        table = self.cfg()[0]["table"]
        self.assertEqual(P.find("pick 3 apples", table), [])
        self.assertEqual(P.find("これ pick 3", table), [("pick", "3")])
        self.assertEqual(P.find("これ pick T7", table), [("pick", "T7")])
        # desc を番号を取らない略号に置き換えたら、頭の形は使えない
        self.write_cfg({"suffixes": {"desc": "解説だけ"}})
        self.assertEqual(P.find("desc 2 について", self.cfg()[0]["table"]), [])

    def test_fullwidth_alnum_is_part_of_word(self):
        for text in ("ＡＢＣwdt", "１２３pre", "ｘopt"):
            self.assertEqual(self.find(text), [], text)
        self.assertEqual(self.find("１２３ wdt"), [("wdt", None)])

    def test_image_placeholder_at_end(self):
        self.assertEqual(self.find("この画面どう？ wdt [Image #1]"), [("wdt", None)])
        self.assertEqual(self.find("見て opt [Image #1] [Image #2]\n"), [("opt", None)])
        self.assertEqual(self.find("[Image #1]"), [])

    def test_real_forms_regression(self):
        # history.jsonl で見た打ち方を、中身を短く置き換えたもの
        cases = {
            "この案の仕組みについてwdt": [("wdt", None)],
            "「Aは対象外です」の書き方は？wdt": [("wdt", None)],
            "全体像を知りたいので、改修案をHTMLでまとめてpre": [("pre", None)],
            "- 項目 1\n- 項目 2\n\n検討してください。wdt": [("wdt", None)],
            "どこまで面倒をみるべきでしょうかwdt": [("wdt", None)],
            "次が要ります、についてのopt": [("opt", None)],
            "1. はい wdt\n2. いいえ\n3. あとで": [],          # 項目ごとの略号（途中の行）は拾わない
            "1. はい\n2. いいえ\n\nopt": [("opt", None)],
        }
        for text, want in cases.items():
            self.assertEqual(self.find(text), want, text)

    def test_number_only_after_number_taking_suffix(self):
        self.assertEqual(self.find("案は 2"), [])
        self.assertEqual(self.find("opt 2"), [])            # opt は番号を取らない
        self.assertEqual(self.find("これ desc 2 3"), [])    # 最後の 3 の前は番号で、略号でない
        self.assertEqual(self.find("desc 2 3"), [("desc", "2")])   # 頭の形として desc 2 を拾う（後ろの 3 は文）

    def test_boundary_before(self):
        # 前が空白・改行・ASCII 以外の字なら区切り。history.jsonl で見た実際の打ち方
        for text in ("以上の仕組みについてwdt", "「ライトレールが含まれる路線は特急・急行の対象外です」は？wdt",
                     "全体像を把握したいので、改修案をHTMLでまとめてpre", "検討してください。wdt",
                     "どこまでclaude-kittyで面倒をみるべきでしょうかwdt", "次が要ります、についてのopt"):
            self.assertEqual(len(self.find(text)), 1, text)
        self.assertEqual(self.find("これについてdesc 2"), [("desc", "2")])
        self.assertEqual(self.find("どれ？opt wdt"), [("opt", None), ("wdt", None)])
        # ASCII の英数字の直後は語の一部
        for text in ("pre-commit", "xwdt", "wdt2", "foo_next", "is it ok?wdt"):
            self.assertEqual(self.find(text), [], text)
        self.assertEqual(self.find("どう思う？　wdt"), [("wdt", None)])   # 全角の空白も区切り
        self.assertEqual(self.find("どう思う？\nwdt"), [("wdt", None)])

    def test_nothing_after_not_even_punctuation(self):
        for text in ("wdt。", "wdt.", "what comes next.", "next?", "(wdt)", "`wdt`"):
            self.assertEqual(self.find(text), [], text)
        self.assertEqual(self.find("どう思う wdt  \n\n"), [("wdt", None)])    # 後ろの空白と空行は許す

    def test_aq_needs_its_own_word(self):
        # aq はほかの語の一部（aqua・aom-aq・faq）では拾わない
        for text in ("aqua", "aom-aq", "faq", "aq2", "これはaq?"):
            self.assertEqual(self.find(text), [], text)
        self.assertEqual(self.find("これを直して aq"), [("aq", None)])
        self.assertIn("質問なし", self.hook("これを直して aq")["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(self.find("これを直してaq"), [("aq", None)])

    def test_sub_and_htpre(self):
        # 語の一部（sub-agent・subagent・htpre2・pre）では拾わない。並べると両方
        for text in ("sub-agent", "subagent", "a/sub", "htpre2", "xhtpre"):
            self.assertEqual(self.find(text), [], text)
        self.assertEqual(self.find("調べてsub htpre"), [("sub", None), ("htpre", None)])
        self.assertIn("サブエージェント", self.hook("調べて sub")["hookSpecificOutput"]["additionalContext"])
        self.assertIn("HTML", self.hook("まとめて htpre")["hookSpecificOutput"]["additionalContext"])
        # htpre を設定で消しても、中の pre を拾わない
        self.write_cfg({"suffixes": {"htpre": None}})
        self.assertIsNone(self.hook("まとめて htpre"))

    def test_rec(self):
        # 既定で拾い、推奨を採用する文を足す。語の一部（record・rec2・xrec・rec-mode）では拾わない
        for text in ("record", "rec2", "xrec", "a/rec", "rec-mode", "これはrec?"):
            self.assertEqual(self.find(text), [], text)
        self.assertEqual(self.find("それで rec"), [("rec", None)])
        self.assertEqual(self.find("それでrec"), [("rec", None)])
        ctx = self.hook("それで rec")["hookSpecificOutput"]["additionalContext"]
        self.assertIn("推奨（おすすめ）をすべて採用する", ctx)
        self.assertIn("元に戻せない操作は採用に含めず", ctx)
        # ほかの略号と並べると両方（書いた順）。番号は取らない
        self.assertEqual(self.find("どれ？ opt rec"), [("opt", None), ("rec", None)])
        self.assertEqual(self.find("rec sub"), [("rec", None), ("sub", None)])
        self.assertEqual(self.find("desc 2 rec"), [("desc", "2"), ("rec", None)])
        self.assertEqual(self.find("それで rec 2"), [])
        self.assertEqual(self.hook("どれ？ opt rec")["systemMessage"], "略号 opt・rec を適用")

    def test_rec_config_override_and_remove(self):
        # 設定で同じ名前を書いた端末は、設定の文が勝つ。null で消せる
        self.write_cfg({"suffixes": {"rec": "設定の rec の文。"}})
        cfg, problems = self.cfg()
        self.assertEqual(problems, [])
        self.assertEqual(cfg["table"]["rec"], {"text": "設定の rec の文。"})
        ctx = self.hook("それで rec")["hookSpecificOutput"]["additionalContext"]
        self.assertIn("設定の rec の文。", ctx)
        self.assertNotIn("推奨（おすすめ）をすべて採用する", ctx)
        self.write_cfg({"suffixes": {"rec": None}})
        self.assertNotIn("rec", self.cfg()[0]["table"])
        self.assertIsNone(self.hook("それで rec"))
        self.assertIsNotNone(self.hook("それで opt"))          # ほかの既定は残る

    def test_english_sentence_middle_next(self):
        self.assertEqual(self.find("do the next step and commit"), [])
        self.assertEqual(self.find("next we should fix it"), [])

    def test_word_part(self):
        for text in ("git log --pretty=desc", "--pretty=desc", "pre-commit", "wdt2", "a/next", "ss:"):
            self.assertEqual(self.find(text), [], text)

    def test_only_last_line(self):
        self.assertEqual(self.find("wdt\nこれを直して"), [])

    def test_empty(self):
        for text in ("", "   ", "\n\n", None, 3):
            self.assertEqual(P.find(text, self.cfg()[0]["table"]), [], repr(text))

    def test_code_block(self):
        self.assertEqual(self.find("これを見て\n```\nmake next"), [])            # 閉じていない
        self.assertEqual(self.find("これを見て\n~~~sh\nls\nopt"), [])
        self.assertEqual(self.find("```\nls\n```\nどう？ wdt"), [("wdt", None)])  # 閉じた後は見る
        self.assertEqual(self.find("````\n```\nx\n```\nopt"), [])                 # 長い区切りは同じ長さ以上で閉じる
        self.assertEqual(self.find("```\nx\n```"), [])

    def test_command_like(self):
        for text in ("$ make next", "% make next", "  $ run pre", "cargo build --release pre", "> 引用の wdt"):
            self.assertEqual(self.find(text), [], text)

    def test_slash_and_bang(self):
        self.assertEqual(self.find("/review next"), [])
        self.assertEqual(self.find("/plugin:cmd next"), [])
        self.assertEqual(self.find("!ls next"), [])
        self.assertEqual(self.find("/var/log/x を見て wdt"), [("wdt", None)])   # パスで始まる文はスラッシュコマンドでない

    def test_paste_excluded(self):
        # 貼り付けた文の最後が略号でも拾わない（Claude Code が貼り付けの範囲を包んで渡す）
        self.assertEqual(self.find("これを校閲して" + paste("line four end next")), [])
        self.assertEqual(self.find("見て " + paste("a\nb\nc wdt") + "\n\n opt"), [("opt", None)])
        self.assertEqual(self.find("look at this \n" + paste("x\ny") + "\n wdt"), [("wdt", None)])
        self.assertEqual(self.find('見て\n<pasted_content id="abcd">\nnot closed wdt'), [])   # 閉じなければ最後まで

    def test_paste_id_forms(self):
        self.assertEqual(self.find('見て\n<pasted_content id="paste-12">\nx wdt\n</pasted_content id="paste-12">\n'), [])
        self.assertEqual(self.find('<pasted_content id="">\nwdt'), [("wdt", None)])   # id の無いものは包みでない

    def test_typed_suffix_then_paste(self):
        # 打った文 + wdt + 貼り付け: 貼り付けを除くと最後の語は打った wdt なので拾う（意図どおり）
        self.assertEqual(self.find("これどう思う？ wdt" + paste("長い文\n二行目\n三行目")), [("wdt", None)])

    def test_marker_inside_paste_does_not_exclude(self):
        # 貼り付けたログに <task-notification> などがあっても、打った文の略号は拾う
        self.assertEqual(self.find("このログどう？ wdt" + paste("<task-notification>\nx\n</task-notification>")),
                         [("wdt", None)])

    def test_not_typed_messages(self):
        for head in ('<cross-session-message from="uds:/x">', "<task-notification>", '<relay-message from="a">',
                     "<agent-message>", "[SYSTEM NOTIFICATION - NOT USER INPUT]"):
            self.assertEqual(self.find(f"{head}\n終わったら next"), [], head)

    def test_cap(self):
        self.assertEqual(len(self.find("opt wdt pre ss next desc")), P.MAX_SUFFIXES)


class Nq(Base):
    """nq（判断待ちを下ろす。claude-state の hook が受け持つ）の見分け方と、略号の拾い方との並び。"""

    def test_kinds(self):
        for text in ("nq", "NQ", " nq ", "\u3000nq\n"):
            self.assertEqual(P.nq_kind(text), "only", repr(text))
        for text in ("見てください nq", "見てくださいnq", "これどう？ wdt nq", "nq [Image #1]",
                     "nq" + paste("長い文\n二行目"), "別の件\n二行目 Nq"):
            self.assertEqual(P.nq_kind(text), "tail", repr(text))
        for text in ("nq wdt", "xnq", "nq2", "abc-nq", "nq.", "nq。", "見て nq?", "",
                     paste("nq"), "見て" + paste("x nq"), "$ nq", "> nq", "```\nnq", "```\nx\n```\nnq\n```",
                     "/cmd nq", "!nq", '<task-notification>x</task-notification>\nnq',
                     '<cross-session-message from="x">y nq</cross-session-message>', None, 3):
            self.assertIsNone(P.nq_kind(text), repr(text))

    def test_find_skips_trailing_nq(self):
        self.assertEqual(self.find("これどう？ wdt nq"), [("wdt", None)])
        self.assertEqual(self.find("desc 2 nq"), [("desc", "2")])
        self.assertEqual(self.find("どれがいい？ opt wdt nq"), [("opt", None), ("wdt", None)])
        self.assertEqual(self.find("見てくださいnq"), [])
        self.assertEqual(self.find("nq"), [])
        self.assertEqual(self.find("これどう？ nq wdt"), [("wdt", None)])   # nq は最後の語でないので拾わない
        self.assertIsNone(P.nq_kind("これどう？ nq wdt"))
        self.assertIsNone(self.hook("nq"))
        self.assertEqual(self.hook("どう？ wdt nq")["systemMessage"], "略号 wdt を適用")

    def test_builtin_nq_wins_over_config(self):
        # 設定の suffixes に nq を書いても、文の最後の nq は略号として拾わない（claude-state が受け持つ）
        self.write_cfg({"suffixes": {"nq": "なにか"}})
        self.assertEqual(self.find("見て nq"), [])
        self.assertEqual(self.find("見て wdt nq"), [("wdt", None)])

    def test_cli_check(self):
        env = dict(os.environ, **self.env)
        r = subprocess.run([str(BIN), "check"], input="desc 2 nq", env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("nq: 判断待ちと、セッションが付けた待ちを下ろす（文の最後。下ろしてから送る", r.stdout)
        self.assertIn("略号 desc 2 を適用", r.stdout)
        r = subprocess.run([str(BIN), "check"], input="nq", env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 1)
        self.assertIn("nq: 判断待ちと、セッションが付けた待ちを下ろす（1 語だけ。担当には送らない", r.stdout)
        r = subprocess.run([str(BIN), "check"], input="直して", env=env, capture_output=True, text=True, timeout=30)
        self.assertNotIn("nq:", r.stdout)


class Config(Base):
    def test_defaults_without_file(self):
        cfg, problems = self.cfg()
        self.assertEqual(problems, [])
        self.assertEqual(set(cfg["table"]), {"wdt", "opt", "pre", "desc", "next", "ss", "aq", "sub", "htpre", "rec"})
        self.assertTrue(cfg["enabled"] and cfg["notice"])
        self.assertFalse(cfg["number_lists"])

    def test_add_replace_remove(self):
        self.write_cfg({"suffixes": {"TLDR": "3 行で要約する。", "wdt": "意見だけ。", "pre": None, "ss": "",
                                     "pick": {"text": "1 つ選ぶ。", "with_number": "{n} 番で進める。"}}})
        cfg, problems = self.cfg()
        self.assertEqual(problems, [])
        self.assertEqual(cfg["table"]["tldr"], {"text": "3 行で要約する。"})
        self.assertEqual(cfg["table"]["wdt"], {"text": "意見だけ。"})
        self.assertNotIn("pre", cfg["table"])
        self.assertNotIn("ss", cfg["table"])
        self.assertEqual(self.find("まとめて tldr"), [("tldr", None)])
        self.assertEqual(self.find("pick 3"), [("pick", "3")])
        self.assertEqual(self.find("見せて pre"), [])

    def test_errors_only_drop_that_item(self):
        self.write_cfg({"enabled": "yes", "language": "fr", "number_lists": 1, "bogus": 1, "screenshot_dir": 5,
                        "suffixes": {"1bad": "x", "wdt": 3, "desc": {"text": "a", "with_number": "no placeholder"},
                                     "pre": {"text": "a", "extra": 1}, "ok": "fine", "long": "x" * 3000}})
        cfg, problems = self.cfg()
        text = "\n".join(problems)
        for word in ("enabled", "language", "number_lists", "bogus", "screenshot_dir", "1bad", "suffixes.wdt",
                     "suffixes.desc", "{n}", "suffixes.pre", "extra", "suffixes.long"):
            self.assertIn(word, text, word)
        self.assertTrue(cfg["enabled"])                       # 誤った値は既定に戻す
        self.assertEqual(cfg["language"], "ja")
        self.assertNotIn("wdt", cfg["table"])                 # 誤った略号は既定のものも使わない
        self.assertNotIn("desc", cfg["table"])
        self.assertIn("ok", cfg["table"])
        self.assertIn("opt", cfg["table"])                    # ほかの既定はそのまま

    def test_broken_file_and_section(self):
        self.cfg_path.write_text("{broken")
        cfg, problems = self.cfg()
        self.assertIn("読めない", problems[0])
        self.assertIn("wdt", cfg["table"])
        self.write_cfg([1, 2])
        self.assertIn("オブジェクトでない", self.cfg()[1][0])
        self.write_cfg({"suffixes": ["wdt"]})
        cfg, problems = self.cfg()
        self.assertIn("suffixes", problems[0])
        self.assertIn("wdt", cfg["table"])

    def test_env_off(self):
        self.env["CLAUDE_PROMPT_SUFFIX"] = "off"
        self.assertFalse(self.cfg()[0]["enabled"])
        self.assertIsNone(self.hook("どう？ wdt"))

    def test_english(self):
        self.write_cfg({"language": "en"})
        out = self.hook("thoughts? wdt")
        self.assertIn("Treated the trailing \"wdt\"", out["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(out["systemMessage"], "Shorthand wdt applied")
        self.assertIn("No questions", self.hook("ok aq")["hookSpecificOutput"]["additionalContext"])
        self.assertIn("subagents", self.hook("ok sub")["hookSpecificOutput"]["additionalContext"])
        self.assertIn("HTML page", self.hook("ok htpre")["hookSpecificOutput"]["additionalContext"])
        self.assertIn("Adopt every recommendation", self.hook("go rec")["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(set(self.cfg()[0]["table"]),
                         {"wdt", "opt", "pre", "desc", "ss", "aq", "sub", "htpre", "rec"})
        self.assertIsNone(self.hook("what comes next"))       # en の既定に next は無い（英語の文の終わりと重なる）
        self.write_cfg({"language": "en", "suffixes": {"next": "List decisions."}})
        self.assertIsNotNone(self.hook("ok next"))


class Hook(Base):
    def test_output_shape(self):
        out = self.hook("これどう思う？ opt wdt")
        self.assertEqual(out["systemMessage"], "略号 opt・wdt を適用")
        hso = out["hookSpecificOutput"]
        self.assertEqual(hso["hookEventName"], "UserPromptSubmit")
        ctx = hso["additionalContext"]
        lines = ctx.splitlines()
        self.assertTrue(lines[0].startswith(P.TAG))
        self.assertIn("「opt wdt」を略号とみなした。明らかに文の一部なら無視してよい", lines[0])
        self.assertTrue(lines[1].startswith("- opt: 案を 2〜4 つ"))
        self.assertTrue(lines[2].startswith("- wdt: 意見だけ"))

    def test_next_asks_one_at_a_time(self):
        # 一覧で一度に聞くと、さかのぼって読みながら番号を書いて答えることになるので、1 件ずつ A・B・C で聞かせる
        ctx = self.hook("決めること教えて next")["hookSpecificOutput"]["additionalContext"]
        self.assertIn("- next: ", ctx)
        for part in ("1 回の返答に 1 つだけ聞く", "残り N 件のうち 1 件目", "その 1 件だけを聞く", "残りの件の題は並べない", "A・B・C",
                     "おすすめ", "next を打ち直されなくても、次の 1 件を同じ形で聞く", "決まったことをまとめて知らせる",
                     "別の話を始めたら、順番に聞くのをやめる", "決めることはありません"):
            self.assertIn(part, ctx, part)
        # 問いのたびに残りの題が頭に並ぶと、いまの問いを読むのに目が滑る。前の形に戻っていないこと
        self.assertNotIn("1 行ずつ並べてから", ctx)
        self.assertNotIn("番号を振って並べる", ctx)          # 前の「一覧で並べる」文が残っていない

    def test_next_can_be_restored_or_listed_by_config(self):
        old = "ユーザーが決めることだけを、1 行目にその数を書いて、番号を振って並べる。"
        self.write_cfg({"suffixes": {"list": old, "next": old}})
        cfg, problems = self.cfg()
        self.assertEqual(problems, [])
        self.assertEqual(cfg["table"]["next"], {"text": old})
        self.assertIn(old, self.hook("一覧で list")["hookSpecificOutput"]["additionalContext"])

    def test_desc_number_text(self):
        out = self.hook("desc 2")
        self.assertEqual(out["systemMessage"], "略号 desc 2 を適用")
        ctx = out["hookSpecificOutput"]["additionalContext"]
        self.assertIn("- desc 2: ", ctx)
        self.assertIn("ユーザーが「2」で指した項目", ctx)
        self.assertIn("どこを指すか分からなければ、ユーザーに確認", ctx)
        self.assertIn("直前の話題", self.hook("ここ desc")["hookSpecificOutput"]["additionalContext"])

    def test_desc_id_text(self):
        out = self.hook("これ desc T7")
        self.assertEqual(out["systemMessage"], "略号 desc T7 を適用")
        ctx = out["hookSpecificOutput"]["additionalContext"]
        self.assertIn("- desc T7: ", ctx)
        self.assertIn("ユーザーが「T7」で指した項目", ctx)
        self.assertIn("タスクリストの T<ID>", ctx)
        self.assertIn("範囲か ID か", ctx)
        self.assertIn("「806-1」", self.hook("desc 806-1")["hookSpecificOutput"]["additionalContext"])

    def test_lead_text(self):
        out = self.hook("desc T7 のところをもう少し")
        self.assertEqual(out["systemMessage"], "略号 desc T7 を適用")
        ctx = out["hookSpecificOutput"]["additionalContext"]
        self.assertIn("ユーザーの文の頭の「desc T7」を略号とみなした", ctx)
        out = self.hook("desc 2 について opt wdt")
        self.assertEqual(out["systemMessage"], "略号 desc 2・opt・wdt を適用")
        self.assertIn("頭の「desc 2」と最後の「opt wdt」を略号とみなした",
                      out["hookSpecificOutput"]["additionalContext"])
        # 文が「desc 2」だけなら今までどおり「最後の」
        self.assertIn("最後の「desc 2」", self.hook("desc 2")["hookSpecificOutput"]["additionalContext"])

    def test_lead_text_english(self):
        self.write_cfg({"language": "en"})
        out = self.hook("desc T7 a bit more, wdt")
        ctx = out["hookSpecificOutput"]["additionalContext"]
        self.assertEqual(out["systemMessage"], "Shorthand desc T7, wdt applied")
        self.assertIn('Treated the leading "desc T7" and the trailing "wdt" in the user\'s message', ctx)
        self.assertIn('pointed at with "T7"', ctx)
        self.assertIn("task-list ID such as T7", ctx)

    def test_nothing_when_no_suffix(self):
        self.assertIsNone(self.hook("テストを直して"))
        self.assertIsNone(self.hook(""))

    def test_broken_input(self):
        for raw in ("", "{broken", "[]", "null", json.dumps({"prompt": 3}),
                    json.dumps({"hook_event_name": "Stop", "prompt": "wdt"})):
            self.assertIsNone(P.decide(raw, self.env), raw)

    def test_subagent_prompt_ignored(self):
        self.assertIsNone(self.hook("報告して next", agent_id="a1", agent_type="general-purpose"))

    def test_notice_off(self):
        self.write_cfg({"notice": False})
        out = self.hook("どう？ wdt")
        self.assertNotIn("systemMessage", out)
        self.assertIn("wdt", out["hookSpecificOutput"]["additionalContext"])

    def test_number_lists(self):
        self.write_cfg({"number_lists": True})
        out = self.hook("テストを直して")
        self.assertNotIn("systemMessage", out)               # 毎回の決まりは画面に出さない
        self.assertIn("番号を振る", out["hookSpecificOutput"]["additionalContext"])
        self.assertIn("答え方の説明", out["hookSpecificOutput"]["additionalContext"])  # 番号の問いに答え方の説明を付けさせない
        ctx = self.hook("どう？ wdt")["hookSpecificOutput"]["additionalContext"]
        self.assertIn("- wdt:", ctx)
        self.assertIn("番号を振る", ctx)

    def test_config_problem_logged_not_printed(self):
        self.write_cfg({"suffixes": {"wdt": 3}})
        self.assertIsNone(self.hook("どう？ wdt"))
        log = (self.d / "claude-prompt-suffix" / "errors.log").read_text()
        self.assertIn("suffixes.wdt", log)

    def test_errors_log_not_repeated(self):
        self.write_cfg({"suffixes": {"wdt": 3}})
        for _ in range(3):
            self.hook("どう？ wdt")
        log = (self.d / "claude-prompt-suffix" / "errors.log").read_text()
        self.assertEqual(log.count("suffixes.wdt"), 1)

    def test_errors_log_rotates(self):
        d = self.d / "claude-prompt-suffix"
        d.mkdir()
        (d / "errors.log").write_text("x" * (P.LOG_MAX + 10) + "\n")
        P.log_error(self.env, "new problem")
        self.assertTrue((d / "errors.log.1").exists())
        self.assertIn("new problem", (d / "errors.log").read_text())

    def test_cli_hook_and_check(self):
        env = dict(os.environ, **self.env)
        inp = json.dumps({"hook_event_name": "UserPromptSubmit", "prompt": "どう？ wdt"})
        r = subprocess.run([str(BIN)], input=inp, env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0)
        self.assertEqual(json.loads(r.stdout)["systemMessage"], "略号 wdt を適用")
        self.assertTrue(r.stdout.isascii())                   # 端末の文字コードに左右されないよう ASCII で出す
        r = subprocess.run([str(BIN)], input="{broken", env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""))
        r = subprocess.run([str(BIN), "check"], input="直して", env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 1)
        r = subprocess.run([str(BIN), "check"], input="desc 2", env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0)
        self.assertIn("略号 desc 2 を適用", r.stdout)
        r = subprocess.run([str(BIN), "list"], env=env, capture_output=True, text=True, timeout=30)
        self.assertIn("desc <番号か ID>:", r.stdout)

    def test_cli_never_fails_on_internal_error(self):
        # lib が例外を投げても、入力は止めない（exit 0、出力なし）。errors.log に残す
        env = dict(os.environ, **self.env)
        fake = self.d / "fake"
        (fake / "bin").mkdir(parents=True)
        (fake / "lib").mkdir()
        (fake / "bin/claude-prompt-suffix").write_text(BIN.read_text())
        real = (ROOT / "lib/promptsuffix.py").read_text()
        (fake / "lib/promptsuffix.py").write_text(real + "\n\ndef decide(t, e):\n    raise RuntimeError('boom')\n")
        r = subprocess.run([sys.executable, str(fake / "bin/claude-prompt-suffix")], input='{"prompt": "wdt"}', env=env,
                           capture_output=True, text=True, timeout=30)
        self.assertEqual((r.returncode, r.stdout), (0, ""), r.stderr)
        self.assertIn("RuntimeError: boom", (self.d / "claude-prompt-suffix" / "errors.log").read_text())


class Screenshot(Base):
    def touch(self, path, mtime):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")
        os.utime(path, (mtime, mtime))

    def test_latest_in_configured_dir(self):
        shots = self.d / "shots"
        self.touch(shots / "Screenshot_old.png", 1_799_990_000)
        self.touch(shots / "Screenshot_new.PNG", 1_799_999_820)
        self.touch(shots / "Screenshot_newer.txt", 1_799_999_900)   # 画像でないものは数えない
        self.touch(shots / "photo.png", 1_799_999_950)              # スクリーンショットらしくない名前も数えない
        self.write_cfg({"screenshot_dir": str(shots)})
        ctx = self.hook("これ ss")["hookSpecificOutput"]["additionalContext"]
        self.assertIn(str(shots / "Screenshot_new.PNG"), ctx)
        self.assertIn("3 分前", ctx)
        self.assertNotIn("{screenshot}", ctx)

    def test_list_of_dirs_and_tilde(self):
        self.touch(self.d / "home/a/Screenshot one.png", 1_799_000_000)
        self.touch(self.d / "home/b/スクリーンショット two.jpg", 1_799_500_000)
        self.write_cfg({"screenshot_dir": ["~/a", "$HOME/b", "~/missing"]})
        cfg = self.cfg()[0]
        self.assertEqual(P.latest_screenshot(P.screenshot_dirs(cfg, self.env, "Linux"))[0],
                         self.d / "home/b/スクリーンショット two.jpg")

    def test_none_found(self):
        self.write_cfg({"screenshot_dir": str(self.d / "nowhere")})
        ctx = self.hook("ss")["hookSpecificOutput"]["additionalContext"]
        self.assertIn("見つからなかった", ctx)
        self.assertIn(str(self.d / "nowhere"), ctx)

    def test_linux_default_uses_xdg_pictures(self):
        xdg = self.d / "xdg"
        xdg.mkdir()
        (xdg / "user-dirs.dirs").write_text('XDG_PICTURES_DIR="$HOME/画像"\n')
        dirs = P.screenshot_dirs(self.cfg()[0], self.env, "Linux")
        home = self.d / "home"
        self.assertEqual(dirs[:3], [home / "画像/Screenshots", home / "画像/スクリーンショット", home / "画像"])
        self.assertIn(home / "Pictures/Screenshots", dirs)
        self.touch(home / "画像/Screenshots/Screenshot_1.png", 1_799_999_000)
        self.assertEqual(P.latest_screenshot(dirs)[0], home / "画像/Screenshots/Screenshot_1.png")

    def test_linux_default_without_user_dirs(self):
        dirs = P.screenshot_dirs(self.cfg()[0], self.env, "Linux")
        self.assertEqual(dirs[0], self.d / "home/Pictures/Screenshots")
        self.assertEqual(len(dirs), len(set(dirs)))

    def test_macos_location_setting(self):
        home = self.d / "home"
        prefs = home / "Library/Preferences"
        prefs.mkdir(parents=True)
        with open(prefs / "com.apple.screencapture.plist", "wb") as f:
            plistlib.dump({"location": "~/Shots"}, f)
        dirs = P.screenshot_dirs(self.cfg()[0], dict(self.env, HOME=str(home)), "Darwin")
        self.assertEqual(dirs[0], Path(os.path.expanduser("~/Shots")))
        self.assertIn(home / "Desktop", dirs)
        (prefs / "com.apple.screencapture.plist").write_bytes(b"broken")
        self.assertEqual(P.screenshot_dirs(self.cfg()[0], self.env, "Darwin")[0], home / "Desktop")
        steam = home / "Library/Application Support/Steam/userdata/1/760/remote/42/screenshots"
        self.touch(steam / "20261124041518_1.jpg", 1_799_999_000)
        self.assertIn(steam, P.screenshot_dirs(self.cfg()[0], self.env, "Darwin"))

    def test_placeholder_in_custom_suffix(self):
        shots = self.d / "shots"
        self.touch(shots / "Screenshot a.webp", 1_799_999_990)
        self.write_cfg({"screenshot_dir": str(shots), "suffixes": {"look": "画面を見る。{screenshot}"}})
        ctx = self.hook("ここ look")["hookSpecificOutput"]["additionalContext"]
        self.assertIn(str(shots / "Screenshot a.webp"), ctx)
        self.assertIn("1 分以内", ctx)


    def test_steam_default_glob_and_symlink_dedupe(self):
        home = self.d / "home"
        steam = home / ".local/share/Steam/userdata/51/760/remote/123450/screenshots"
        self.touch(steam / "20261124041518_1.jpg", 1_799_999_000)
        self.touch(steam / "thumbnails/20261124041518_1.jpg", 1_799_999_500)   # 直下だけを見る
        (home / ".steam").mkdir()
        (home / ".steam/steam").symlink_to(home / ".local/share/Steam")
        dirs = P.screenshot_dirs(self.cfg()[0], self.env, "Linux")
        self.assertEqual(sum(1 for d in dirs if d.name == "screenshots"), 1)    # リンク先が同じなら 1 回
        self.assertEqual(P.latest_screenshot(dirs)[0], steam / "20261124041518_1.jpg")

    def test_glob_in_config(self):
        self.touch(self.d / "g/x1/Screenshot a.png", 1_799_999_000)
        self.touch(self.d / "g/x2/Screenshot b.png", 1_799_999_500)
        self.write_cfg({"screenshot_dir": [str(self.d / "g/*")]})
        ctx = self.hook("ss")["hookSpecificOutput"]["additionalContext"]
        self.assertIn(str(self.d / "g/x2/Screenshot b.png"), ctx)

    def test_spectacle_location(self):
        xdg = self.d / "xdg"
        xdg.mkdir()
        (xdg / "spectaclerc").write_text("[ImageSave]\nimageSaveLocation=file:///tmp/spec\n"
                                         "translatedScreenshotsFolder=スクリーンショット\n[Other]\nimageSaveLocation=file:///no\n")
        dirs = P.screenshot_dirs(self.cfg()[0], self.env, "Linux")
        self.assertIn(Path("/tmp/spec"), dirs)
        self.assertNotIn(Path("/no"), dirs)

    def test_names_setting(self):
        shots = self.d / "shots"
        self.touch(shots / "photo.png", 1_799_999_900)
        self.write_cfg({"screenshot_dir": str(shots), "screenshot_names": ["photo*"]})
        self.assertIn("photo.png", self.hook("ss")["hookSpecificOutput"]["additionalContext"])

    def test_old_screenshot(self):
        shots = self.d / "shots"
        self.touch(shots / "Screenshot old.png", 1_800_000_000 - 3 * 3600)
        self.write_cfg({"screenshot_dir": str(shots)})
        ctx = self.hook("ss")["hookSpecificOutput"]["additionalContext"]
        self.assertIn("新しいスクリーンショットは無い（120 分以内", ctx)
        self.assertIn("Screenshot old.png", ctx)
        self.write_cfg({"screenshot_dir": str(shots), "screenshot_max_age_min": 240})
        self.assertIn("最新: ", self.hook("ss")["hookSpecificOutput"]["additionalContext"])
        self.write_cfg({"screenshot_dir": str(shots), "screenshot_max_age_min": None})   # null は古さを問わない
        self.assertIn("最新: ", self.hook("ss")["hookSpecificOutput"]["additionalContext"])

    def test_by_cwd(self):
        a, b = self.d / "shots_a", self.d / "shots_b"
        self.touch(a / "Screenshot a.png", 1_799_999_000)
        self.touch(b / "Screenshot b.png", 1_799_999_500)
        proj = self.d / "proj"
        self.write_cfg({"screenshot_dir": str(b), "screenshot_by_cwd": {str(proj): str(a), str(proj / "sub"): [str(b)]}})
        ctx = lambda cwd: self.hook("ss", cwd=cwd)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("Screenshot a.png", ctx(str(proj / "x")))
        self.assertIn("Screenshot b.png", ctx(str(proj / "sub/y")))         # 長い方が勝つ
        self.assertIn("Screenshot b.png", ctx(str(self.d / "projector")))  # 区切りでない前方一致は当てない
        self.assertIn("Screenshot b.png", ctx(str(self.d)))

    def test_by_cwd_through_symlink(self):
        # 回帰: /home → /var/home のようなリンクの片側で書いても当たる（macOS の /tmp → /private/tmp も同じ）
        real = self.d / "real"
        (real / "proj/sub").mkdir(parents=True)
        link = self.d / "link"
        link.symlink_to(real)
        shots = self.d / "shots_link"
        self.touch(shots / "Screenshot l.png", 1_799_999_000)
        for key, cwd in ((link / "proj", real / "proj/sub"), (real / "proj", link / "proj/sub")):
            self.write_cfg({"screenshot_dir": str(self.d / "none"), "screenshot_by_cwd": {str(key): str(shots)}})
            ctx = self.hook("ss", cwd=str(cwd))["hookSpecificOutput"]["additionalContext"]
            self.assertIn("Screenshot l.png", ctx, (key, cwd))

    def test_nfd_file_name(self):
        import unicodedata
        shots = self.d / "shots"
        name = unicodedata.normalize("NFD", "スクリーンショット 2026-11-24.png")   # macOS が付ける形
        self.touch(shots / name, 1_799_999_000)
        self.assertIsNotNone(P.latest_screenshot([shots]))

    def test_screenshot_config_errors(self):
        self.write_cfg({"screenshot_by_cwd": {"/x": 3, "~/g*": "~/s"}, "screenshot_names": [],
                        "screenshot_max_age_min": 0})
        problems = self.cfg()[1]
        self.assertTrue(any("glob" in x and "~/g*" in x for x in problems), problems)
        text = "\n".join(problems)
        for word in ("screenshot_by_cwd", "screenshot_names", "screenshot_max_age_min"):
            self.assertIn(word, text)

    def test_scan_limit_counts_only_matching_images(self):
        shots = self.d / "shots"
        for i in range(30):
            self.touch(shots / f"note{i}.txt", 1_799_999_000)
        self.touch(shots / "Screenshot z.png", 1_799_999_100)
        old = P.SCAN_LIMIT
        P.SCAN_LIMIT = 1
        try:
            self.assertEqual(P.latest_screenshot([shots])[0].name, "Screenshot z.png")
        finally:
            P.SCAN_LIMIT = old


class Install(unittest.TestCase):
    def test_merge_hooks_part_is_optional(self):
        sys.path.insert(0, str(ROOT / "tools"))
        import merge_hooks as M
        self.assertIn("suffix", M.OPTIONAL)
        self.assertNotIn("suffix", M.parse_parts(""))
        _l, data = M.install({}, "/r", ["suffix"])
        self.assertEqual(data["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"], "/r/bin/claude-prompt-suffix")
        self.assertEqual(M.status(data)["suffix"][0], "all")
        self.assertEqual(M.uninstall(data, ["suffix"])[1], {})


if __name__ == "__main__":
    unittest.main()
