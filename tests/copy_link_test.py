#!/usr/bin/env python3
"""claude-copy-link（lib/copylink.py・bin/claude-copy-link）と kitty/open-actions.conf のテスト。

本物のクリップボードは書き換えない: コピーのコマンドは、stdin と引数をファイルに残すだけの偽物を PATH に置く。"""
import isolate  # noqa: F401  本物の KWin・kitty に届かないように、ほかより先に
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
import copylink as C  # noqa: E402

BIN = ROOT / "bin" / "claude-copy-link"
INSTALL = ROOT / "tools" / "install.sh"

# 受け取った stdin と引数を残すだけの偽のコピーのコマンド（名前ごとに別のファイル）
FAKE_TOOL = """#!/bin/sh
n=${0##*/}
/bin/cat > "$FAKE_CLIP/$n.in"
printf '%s\\n' "$@" > "$FAKE_CLIP/$n.args"
printf '%s' "${LC_ALL:-${LC_CTYPE:-$LANG}}" > "$FAKE_CLIP/$n.lang"
exit "${FAKE_RC:-0}"
"""


class Decode(unittest.TestCase):
    def test_both_forms_and_case(self):
        self.assertEqual(C.decode("copy://a%20b"), "a b")
        self.assertEqual(C.decode("copy:a%20b"), "a b")
        self.assertEqual(C.decode("COPY://x"), "x")
        self.assertEqual(C.decode("copy:///etc"), "/etc")      # 先頭の // は 1 回だけ除く
        self.assertEqual(C.decode("copy:a+b"), "a+b")          # + は空白にしない（クエリの符号ではない）

    def test_japanese_encoded_and_raw(self):
        self.assertEqual(C.decode("copy://%E6%97%A5%E6%9C%AC%E8%AA%9E"), "日本語")
        self.assertEqual(C.decode("copy://日本 語"), "日本 語")

    def test_percent_itself(self):
        self.assertEqual(C.decode("copy://100%25"), "100%")
        self.assertEqual(C.decode("copy://100%"), "100%")        # 16 進 2 桁が続かない % はそのまま
        self.assertEqual(C.decode("copy://%zz%2"), "%zz%2")

    def test_broken_utf8_is_refused(self):
        for url in ("copy://%FF", "copy://%E6%97", "copy://a%C3", "copy://%ED%A0%80"):
            with self.subTest(url=url), self.assertRaises(C.Refused):
                C.decode(url)

    def test_refused_inputs(self):
        for url in ("copy://", "copy:", "http://x", "file:///x", "copyx://a", "x", "", "copy://%00", "copy://a%00b"):
            with self.subTest(url=url), self.assertRaises(C.Refused):
                C.decode(url)

    def test_size_limit(self):
        head = "copy://"
        ok = head + "a" * (C.MAX_URL_BYTES - len(head))
        self.assertEqual(len(C.decode(ok)), C.MAX_URL_BYTES - len(head))
        with self.assertRaises(C.Refused):
            C.decode(ok + "a")
        with self.assertRaises(C.Refused):    # 数えるのはバイト（日本語は 1 字 3 バイト）
            C.decode(head + "あ" * ((C.MAX_URL_BYTES - len(head)) // 3 + 1))

    def test_control_characters_are_refused_by_kind(self):
        # 中身は 1 行の文字列だけ。種類ごとに 1 件（理由の文に種類の名前が入り、中身は入らない）
        cases = [("\n", "改行"), ("\r", "改行"), ("\x00", "NUL"), ("\x1b[201~", "C0 の制御文字"), ("\x07", "C0 の制御文字"),
                 ("\x7f", "DEL"), ("\x9b", "C1 の制御文字"), ("\x85", "C1 の制御文字"), ("\u202e", "双方向の制御文字"),
                 ("\u202a", "双方向の制御文字"), ("\u2066", "双方向の制御文字"), ("\u2069", "双方向の制御文字"),
                 ("\u2028", "行・段落の区切り"), ("\u2029", "行・段落の区切り")]
        from urllib.parse import quote
        for ch, kind in cases:
            with self.subTest(ch=ch):
                with self.assertRaises(C.Refused) as cm:
                    C.decode("copy://" + quote("ok" + ch + "ok", safe=""))
                self.assertIn(kind, str(cm.exception))
                with self.assertRaises(C.Refused):       # 符号化しない生の文字でも同じ
                    C.decode("copy://ok" + ch)
        # 境の外は通す: タブ、U+00A0（C1 の次）、U+202F（双方向の範囲の次）、U+2065、U+206A
        for ch in ("\t", "\u00a0", "\u202f", "\u2065", "\u206a", "\u2027", "\u2030"):
            with self.subTest(ok=ch):
                self.assertEqual(C.decode("copy://" + quote("a" + ch, safe="")), "a" + ch)

    def test_dangerous_strings_come_back_verbatim(self):
        for s in ["$(rm -rf ~)", "`id`", "a'b\"c", "-n --help", "; | & > <", "${URL}", "\t\\", "a\tb", "é ü 日本 ‐"]:
            from urllib.parse import quote
            with self.subTest(s=s):
                self.assertEqual(C.decode("copy://" + quote(s, safe="")), s)


class PickTool(unittest.TestCase):
    def which_of(self, *names):
        return lambda n: f"/x/{n}" if n in names else None

    def test_wayland(self):
        env = {"WAYLAND_DISPLAY": "wayland-0", "DISPLAY": ":0", "CLAUDE_KITTY_UNAME": "Linux"}
        self.assertEqual(C.pick_tool(env, self.which_of("wl-copy", "xclip")), ["/x/wl-copy"])

    def test_wayland_without_wl_copy_uses_xwayland(self):
        env = {"WAYLAND_DISPLAY": "wayland-0", "DISPLAY": ":0", "CLAUDE_KITTY_UNAME": "Linux"}
        self.assertEqual(C.pick_tool(env, self.which_of("xclip")), ["/x/xclip", "-selection", "clipboard"])
        self.assertIsNone(C.pick_tool(dict(env, DISPLAY=""), self.which_of("xclip")))

    def test_x11(self):
        env = {"DISPLAY": ":0", "CLAUDE_KITTY_UNAME": "Linux"}
        self.assertEqual(C.pick_tool(env, self.which_of("xclip", "xsel", "wl-copy")), ["/x/xclip", "-selection", "clipboard"])
        self.assertEqual(C.pick_tool(env, self.which_of("xsel")), ["/x/xsel", "--clipboard", "--input"])

    def test_macos(self):
        env = {"CLAUDE_KITTY_UNAME": "Darwin", "DISPLAY": ":0"}
        self.assertEqual(C.pick_tool(env, self.which_of("pbcopy", "xclip")), ["/x/pbcopy"])
        self.assertIsNone(C.pick_tool(env, self.which_of("xclip")))

    def test_none(self):
        self.assertIsNone(C.pick_tool({"CLAUDE_KITTY_UNAME": "Linux"}, self.which_of("wl-copy", "xclip", "xsel")))
        self.assertIsNone(C.pick_tool({"CLAUDE_KITTY_UNAME": "Linux", "WAYLAND_DISPLAY": "w"}, self.which_of()))

    def test_pbcopy_gets_utf8_locale(self):
        self.assertEqual(C.tool_env({}, ["/usr/bin/pbcopy"])["LANG"], "en_US.UTF-8")
        e = C.tool_env({"LC_ALL": "C", "LC_CTYPE": "C", "LANG": "C"}, ["/usr/bin/pbcopy"])
        self.assertEqual((e.get("LC_ALL"), e.get("LC_CTYPE"), e["LANG"]), (None, None, "en_US.UTF-8"))
        self.assertEqual(C.tool_env({"LC_CTYPE": "UTF-8"}, ["/usr/bin/pbcopy"]), {"LC_CTYPE": "UTF-8"})
        self.assertEqual(C.tool_env({"LANG": "ja_JP.UTF-8"}, ["/usr/bin/pbcopy"])["LANG"], "ja_JP.UTF-8")
        self.assertNotIn("LANG", C.tool_env({}, ["/usr/bin/wl-copy"]))   # ほかのコマンドの環境は変えない


class Command(unittest.TestCase):
    """bin/claude-copy-link を偽のコピーのコマンドで流す。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.fake = self.d / "fakebin"
        self.fake.mkdir()
        self.clip = self.d / "clip"
        self.clip.mkdir()
        self.run_dir = self.d / "run"
        self.run_dir.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def tools(self, *names):
        for n in names:
            p = self.fake / n
            p.write_text(FAKE_TOOL)
            p.chmod(0o755)

    def run_cmd(self, *args, uname="Linux", rc=0, **env):
        e = {"HOME": str(self.d), "FAKE_CLIP": str(self.clip),
             "XDG_RUNTIME_DIR": str(self.run_dir), "CLAUDE_KITTY_UNAME": uname, "FAKE_RC": str(rc), "LANG": "C"}
        # /usr/bin にある本物の wl-copy などに当たらないよう、PATH は偽物の置き場だけにする（python は sys.executable で
        # 呼び、偽物は /bin/cat と sh の組み込みだけを使う）
        e["PATH"] = str(self.fake)
        e.update(env)
        return subprocess.run([sys.executable, str(BIN), *args], env=e, capture_output=True, timeout=30)

    def clipped(self, name):
        p = self.clip / f"{name}.in"
        return p.read_bytes() if p.exists() else None

    def errors(self):
        p = self.run_dir / "claude-copy-link" / "errors.log"
        return p.read_text() if p.exists() else ""

    def test_wayland_copies_decoded_text_by_stdin(self):
        self.tools("wl-copy", "xclip")
        s = "$(touch pwned) `id` 'q' \"d\"\t-n --x 日本 100%"
        from urllib.parse import quote
        r = self.run_cmd("copy://" + quote(s, safe=""), WAYLAND_DISPLAY="wayland-0", DISPLAY=":0")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((r.stdout, r.stderr), (b"", b""))
        self.assertEqual(self.clipped("wl-copy"), s.encode("utf-8"))
        self.assertEqual((self.clip / "wl-copy.args").read_text(), "\n")   # 中身は引数に入らない
        self.assertIsNone(self.clipped("xclip"))
        self.assertFalse((self.d / "pwned").exists())
        self.assertFalse(Path("pwned").exists())

    def test_copy_colon_form_and_double_dash(self):
        self.tools("wl-copy")
        r = self.run_cmd("--", "copy:a%20b", WAYLAND_DISPLAY="w")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.clipped("wl-copy"), b"a b")

    def test_x11_xclip_and_xsel(self):
        self.tools("xclip")
        self.assertEqual(self.run_cmd("copy://x", DISPLAY=":0").returncode, 0)
        self.assertEqual(self.clipped("xclip"), b"x")
        self.assertEqual((self.clip / "xclip.args").read_text().split(), ["-selection", "clipboard"])
        (self.fake / "xclip").unlink()
        self.tools("xsel")
        self.assertEqual(self.run_cmd("copy://y", DISPLAY=":0").returncode, 0)
        self.assertEqual(self.clipped("xsel"), b"y")
        self.assertEqual((self.clip / "xsel.args").read_text().split(), ["--clipboard", "--input"])

    def test_macos_pbcopy_with_utf8_locale(self):
        self.tools("pbcopy", "wl-copy")
        r = self.run_cmd("copy://%E6%97%A5", uname="Darwin", WAYLAND_DISPLAY="w")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.clipped("pbcopy"), "日".encode())
        # 効いているロケールが UTF-8 であること（python は C のロケールを LC_CTYPE=C.UTF-8 などに直すことがある: PEP 538）
        self.assertRegex((self.clip / "pbcopy.lang").read_text().lower(), "utf-?8")
        self.assertIsNone(self.clipped("wl-copy"))

    def test_no_tool(self):
        r = self.run_cmd("copy://x", WAYLAND_DISPLAY="w", DISPLAY=":0")
        self.assertEqual(r.returncode, C.NO_TOOL)
        self.assertIn("コマンドが無い", self.errors())

    def test_tool_failure(self):
        self.tools("wl-copy")
        r = self.run_cmd("copy://secret-text", WAYLAND_DISPLAY="w", rc=1)
        self.assertEqual(r.returncode, C.TOOL_FAILED)
        self.assertIn("wl-copy が失敗した", self.errors())
        self.assertNotIn("secret-text", self.errors())     # 中身は記録に残さない

    def test_refusals_leave_clipboard_alone(self):
        self.tools("wl-copy")
        cases = [(), ("copy://a", "copy://b"), ("http://example.com",), ("copy://",), ("copy://%FF",),
                 ("copy://a%00b",), ("copy://ls%0Arm",), ("copy://x%1B%5B201~",), ("copy://a%E2%80%AEb",),
                 ("copy://" + "a" * C.MAX_URL_BYTES,)]
        for args in cases:
            with self.subTest(args=args):
                r = self.run_cmd(*args, WAYLAND_DISPLAY="w")
                self.assertEqual(r.returncode, C.REFUSED, r.stderr)
                self.assertEqual(r.stdout, b"")
                self.assertIsNone(self.clipped("wl-copy"))
        self.assertEqual(self.errors().count("断った"), len(cases))
        self.assertNotIn("example.com", self.errors())
        for kind in ("改行", "C0 の制御文字", "双方向の制御文字"):
            self.assertIn(kind, self.errors())
        self.assertNotIn("rm", self.errors())

    def test_version(self):
        r = self.run_cmd("--version")
        self.assertEqual(r.returncode, 0)
        self.assertTrue(r.stdout.decode().startswith("claude-copy-link "))


class OpenActionsConf(unittest.TestCase):
    """kitty/open-actions.conf の形。kitty（open_actions.py の parse）と同じく、空行で entry を分け、# の行を飛ばす。"""

    def entries(self):
        out, cur = [], []
        for line in (ROOT / "kitty" / "open-actions.conf").read_text().splitlines():
            line = line.strip()
            if line.startswith("#"):
                continue
            if not line:
                if cur:
                    out.append(cur)
                cur = []
                continue
            cur.append(tuple(line.split(maxsplit=1)))
        if cur:
            out.append(cur)
        return out

    def test_only_copy_protocol(self):
        es = self.entries()
        self.assertEqual(len(es), 1)
        self.assertEqual(len(es[0]), 2)
        crit, act = es[0]
        self.assertEqual(crit, ("protocol", "copy"))
        self.assertEqual(act[0], "action")
        # kitty は action を先に引数に分けてから ${URL} を置き換える: URL は 1 つの引数のまま、シェルを通らない
        argv = shlex.split(act[1])
        self.assertEqual(argv, ["launch", "--type=background", "claude-copy-link", "${URL}"])
        self.assertTrue((ROOT / "bin" / argv[2]).is_file())

    def test_no_absolute_paths(self):
        text = (ROOT / "kitty" / "open-actions.conf").read_text()
        self.assertNotIn("/home/", text)
        self.assertNotIn("/Users/", text)


class InstallOpenActions(unittest.TestCase):
    """install.sh --kitty が open-actions.conf のリンクを張り、自分のファイルは上書きしない。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(os.path.realpath(self.tmp.name))
        self.home = self.root / "home"
        self.home.mkdir()
        self.kdir = self.home / ".config" / "kitty"

    def tearDown(self):
        self.tmp.cleanup()

    def run_install(self, *args, os_name="Linux"):
        env = {"PATH": "/usr/bin:/bin", "HOME": str(self.home), "LANG": "C.UTF-8", "CLAUDE_KITTY_UNAME": os_name,
               "TMPDIR": str(self.root)}
        return subprocess.run(["sh", str(INSTALL), "--kitty", "--yes", *args], env=env, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=120)

    def test_links_and_unlinks(self):
        for os_name in ("Linux", "Darwin"):
            with self.subTest(os_name=os_name):
                r = self.run_install(os_name=os_name)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertEqual(os.path.realpath(self.kdir / "open-actions.conf"),
                                 str((ROOT / "kitty" / "open-actions.conf").resolve()))
                self.assertNotIn("自分の", r.stdout)
                r = self.run_install("--uninstall", os_name=os_name)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertFalse((self.kdir / "open-actions.conf").exists())

    def test_own_file_is_kept(self):
        self.kdir.mkdir(parents=True)
        mine = "protocol copy\naction launch --type=background my-copy ${URL}\n"
        (self.kdir / "open-actions.conf").write_text(mine)
        r = self.run_install()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual((self.kdir / "open-actions.conf").read_text(), mine)
        self.assertIn("open-actions.conf に別のファイルがある", r.stdout)
        self.assertIn("自分の", r.stdout)
        r = self.run_install("--uninstall")
        self.assertEqual((self.kdir / "open-actions.conf").read_text(), mine)


if __name__ == "__main__":
    unittest.main()
