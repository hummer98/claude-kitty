#!/usr/bin/env python3
"""claude-worksheet（lib/worksheet.py・bin/claude-worksheet・lib/worksheet.js）の段 1（手元）の単体テスト。

本物の受信箱（~/.local/state/claude-kitty/relay/）と設定には触らない: HOME・XDG_STATE_HOME・設定ファイルは一時のフォルダ。
常駐は切り離さず、同じプロセスのスレッドで動かす。開くコマンド（claude-show）と常駐を起こす関数は差し替える。
受入条件の番号は docs/worksheet.md の「段 1（手元）」。
"""
import http.client
import json
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
import relay as R  # noqa: E402
import worksheet as W  # noqa: E402

BIN = ROOT / "bin" / "claude-worksheet"
PAGE = "<!DOCTYPE html><html><head><title>頁の題</title><script src=\"/worksheet.js\"></script></head><body><h1>案</h1></body></html>"


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.d = Path(self.tmp.name)
        self.cfg = self.d / "c.json"
        self.set_relay()
        (self.d / "run").mkdir()
        self.env = {"HOME": str(self.d), "CLAUDE_KITTY_CONFIG": str(self.cfg), "XDG_STATE_HOME": str(self.d / "st"),
                    "XDG_RUNTIME_DIR": str(self.d / "run"), "PATH": "/usr/bin:/bin"}
        self.page = self.d / "a.html"
        self.page.write_text(PAGE, encoding="utf-8")

    def set_relay(self, **kv):
        self.cfg.write_text(json.dumps({"relay": dict({"receivers": ["main"]}, **kv)}))

    def start_server(self, port=0):
        srv = W.make_server(self.env, port)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()

        def stop():
            srv.shutdown()
            srv.server_close()
        self.addCleanup(stop)
        return srv

    def create(self, title="配色の案", expires=3600, now=None, **kw):
        return W.create(self.env, PAGE.encode(), title, "main", expires, now=now, **kw)

    def request(self, port, method, path, body=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            c.request(method, path, body=body, headers=headers or {})
            r = c.getresponse()
            return r.status, dict(r.getheaders()), r.read()
        finally:
            c.close()

    def post(self, port, wid, value, headers=None, raw=None):
        h = {"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{port}"}
        h.update(headers or {})
        body = raw if raw is not None else json.dumps({"value": value}, ensure_ascii=False).encode()
        st, hd, b = self.request(port, "POST", f"/w/{wid}/reply", body, h)
        try:
            j = json.loads(b)
        except ValueError:
            j = None
        return st, j

    def inbox(self):
        return R.inbox_items(self.env, "main")


class Show(Base):
    def test_show_serves_page(self):
        # A1: show が頁を 127.0.0.1 で配り、ID が 22 字で毎回違う
        srv = self.start_server()
        self.assertEqual(srv.server_address[0], "127.0.0.1")
        port = srv.server_address[1]
        opened = []
        out, rc = W.show(self.env, str(self.page), title="T", role="main",
                         opener=lambda url, env: (opened.append(url) or True, "ok"), ensure=lambda env: port)
        self.assertEqual(rc, 0, out)
        wid = out["id"]
        self.assertRegex(wid, r"^[A-Za-z0-9_-]{22}\Z")
        self.assertEqual(out["url"], f"http://127.0.0.1:{port}/w/{wid}/")
        self.assertEqual(opened, [out["url"]])
        self.assertIs(out["shown"], True)
        self.assertIn("expires_at", out)
        st, hd, body = self.request(port, "GET", f"/w/{wid}/")
        self.assertEqual(st, 200)
        self.assertEqual(body.decode(), PAGE)
        csp = hd["Content-Security-Policy"]
        for part in ("connect-src 'self'", "form-action 'self'", "frame-ancestors 'none'", "script-src 'self' 'unsafe-inline'"):
            self.assertIn(part, csp)
        self.assertEqual(hd["Referrer-Policy"], "no-referrer")
        self.assertEqual(hd["Cache-Control"], "no-store")
        self.assertTrue(hd["Content-Type"].startswith("text/html"))
        # 頁の JavaScript と、info（題と通し方）
        st, hd, js = self.request(port, "GET", "/worksheet.js")
        self.assertEqual(st, 200)
        self.assertIn("javascript", hd["Content-Type"])
        self.assertIn(b"worksheet", js)
        st, _hd, info = self.request(port, "GET", f"/w/{wid}/info.json")
        self.assertEqual((st, json.loads(info)), (200, {"id": wid, "title": "T", "via": "local"}))
        st, hd, _b = self.request(port, "GET", f"/w/{wid}")
        self.assertEqual((st, hd.get("Location")), (301, f"/w/{wid}/"))
        # 2 回目は別の ID
        out2, rc = W.show(self.env, str(self.page), role="main", opener=lambda url, env: (True, ""), ensure=lambda env: port)
        self.assertEqual(rc, 0)
        self.assertNotEqual(out2["id"], wid)
        self.assertEqual(W.load_meta(self.env, out2["id"])["title"], "頁の題")  # --title が無ければ頁の <title>
        # 状態の置き場は 700・600
        sd = W.state_dir(self.env)
        self.assertEqual(stat.S_IMODE(sd.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((sd / wid).stat().st_mode), 0o700)
        for f in ("meta.json", "page.html"):
            self.assertEqual(stat.S_IMODE((sd / wid / f).stat().st_mode), 0o600, f)
        # 開けなかったら shown は false（置いた頁は残る。list で URL が出る）
        out3, rc = W.show(self.env, str(self.page), role="main", opener=lambda url, env: (False, "guard"), ensure=lambda env: port)
        self.assertEqual((rc, out3["shown"], out3["show_error"]), (0, False, "guard"))
        self.assertEqual(len(W.live(self.env)), 3)

    def test_refuses_role_not_receiver(self):
        # A5: 打った役割が relay.receivers に無ければ、置かずに終了コード 2（足し方を 1 行）
        def boom(*a):
            raise AssertionError("呼ばない")
        msg, rc = W.show(self.env, str(self.page), role="dev", opener=boom, ensure=boom)
        self.assertEqual(rc, 2)
        self.assertIn("relay.receivers", msg)
        self.assertIn("dev", msg)
        self.assertEqual(W.live(self.env), [])
        self.assertFalse(W.state_dir(self.env).exists() and any(W.state_dir(self.env).iterdir()))
        # 役割が分からない（kitty の外など）・受け取りを止めている も同じく置かない
        msg, rc = W.show(self.env, str(self.page), role=None, opener=boom, ensure=boom, own_role=lambda env: None)
        self.assertEqual(rc, 2, msg)
        self.set_relay(enabled=False)
        msg, rc = W.show(self.env, str(self.page), role="main", opener=boom, ensure=boom)
        self.assertEqual(rc, 2, msg)
        self.assertEqual(W.live(self.env), [])
        # 役割は relay の send と同じ見分け方（relay.own_role）から
        self.set_relay()
        port = self.start_server().server_address[1]
        out, rc = W.show(self.env, str(self.page), role=None, opener=lambda u, e: (True, ""), ensure=lambda env: port,
                         own_role=lambda env: "main")
        self.assertEqual(rc, 0, out)
        self.assertEqual(W.load_meta(self.env, out["id"])["role"], "main")

    def test_show_bad_args(self):
        port = 1
        ok = (lambda u, e: (True, ""))
        msg, rc = W.show(self.env, str(self.d / "none.html"), role="main", opener=ok, ensure=lambda env: port)
        self.assertEqual(rc, 2, msg)
        for bad in ("0m", "31d", "abc", "5", "-1h"):
            msg, rc = W.show(self.env, str(self.page), role="main", expires=bad, opener=ok, ensure=lambda env: port)
            self.assertEqual(rc, 2, (bad, msg))
        self.assertEqual([W.parse_expires(x) for x in ("30m", "24h", "7d", "30d")], [1800, 86400, 7 * 86400, 30 * 86400])
        self.assertEqual(W.live(self.env), [])


class Reply(Base):
    def setUp(self):
        super().setUp()
        self.srv = self.start_server()
        self.port = self.srv.server_address[1]

    def test_reply_reaches_inbox(self):
        # A2: 頁からの POST が、打った役割の受信箱に worksheet の欄つきで 1 通
        meta = self.create()
        st, j = self.post(self.port, meta["id"], {"choice": "B", "note": "見出しはもう少し濃く"})
        self.assertEqual((st, j), (200, {"ok": True}))
        [rec] = self.inbox()
        self.assertEqual(rec["via"], "claude-worksheet")
        self.assertEqual(rec["worksheet"], {"id": meta["id"], "title": "配色の案", "via": "local", "sender": "手元の窓", "owner": False})
        self.assertEqual(json.loads(rec["body"]), {"choice": "B", "note": "見出しはもう少し濃く"})
        self.assertEqual(rec["from"], R.LOCAL)
        f = R.frame(rec)
        self.assertTrue(f.startswith(f'<worksheet-reply id="{rec["id"]}" worksheet="{meta["id"]}" title="配色の案" via="local" '
                                     'sender="手元の窓"'), f)
        self.assertTrue(f.endswith("扱い: " + R.HANDLING_LOCAL))
        # コメントのモードの形（{comments: [...]}）も 1 通で
        value = {"comments": [{"where": "案 > 色", "quote": "青", "comment": "濃く"}, {"where": "案", "quote": "題", "comment": "短く"}]}
        self.assertEqual(self.post(self.port, meta["id"], value)[0], 200)
        self.assertEqual(json.loads(self.inbox()[-1]["body"]), value)
        self.assertEqual(W.load_meta(self.env, meta["id"])["replies"], 2)
        # 形の誤り: value の無い JSON・JSON でない本文は 400
        self.assertEqual(self.post(self.port, meta["id"], None, raw=b'{"x": 1}')[0], 400)
        self.assertEqual(self.post(self.port, meta["id"], None, raw=b"not json")[0], 400)
        self.assertEqual(len(self.inbox()), 2)
        # 厳密な JSON でないもの（NaN・Infinity）は 400（受信箱の本文を、ほかの読み手が読めない JSON にしない）
        for raw in (b'{"value": NaN}', b'{"value": [Infinity]}', b'{"value": {"a": -Infinity}}',
                    b'{"value": 1e400}', b'{"value": [-1e999]}'):
            self.assertEqual(self.post(self.port, meta["id"], None, raw=raw)[0], 400, raw)
        # 対になっていないサロゲート（頁の側で絵文字の途中を切ったもの）は、切断せずに 400
        st, j = self.post(self.port, meta["id"], None, raw=b'{"value": "\\ud83d"}')
        self.assertEqual(st, 400, j)
        self.assertEqual(len(self.inbox()), 2)
        self.assertEqual(self.post(self.port, meta["id"], "\U0001F600")[0], 200)  # 対になったものは通す

    def test_rejects_foreign_origin(self):
        # A3: Host・Origin・Content-Type が合わない POST は 403
        meta = self.create()
        wid, p = meta["id"], self.port
        bad = [
            {"Origin": "http://evil.example"},
            {"Origin": f"http://localhost:{p}"},
            {"Origin": "null"},
            {"Origin": None},
            {"Content-Type": "text/plain"},
            {"Content-Type": "application/x-www-form-urlencoded"},
            {"Host": f"evil.example:{p}"},
            {"Host": f"localhost:{p}"},
        ]
        for h in bad:
            hh = {"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{p}", "Host": f"127.0.0.1:{p}"}
            hh.update(h)
            hh = {k: v for k, v in hh.items() if v is not None}
            st, _hd, _b = self.request(p, "POST", f"/w/{wid}/reply", json.dumps({"value": 1}).encode(), hh)
            self.assertEqual(st, 403, h)
        # Host の合わない GET（DNS の付け替えで、ほかのサイトの頁から読ませない）も 403
        self.assertEqual(self.request(p, "GET", f"/w/{wid}/", headers={"Host": f"evil.example:{p}"})[0], 403)
        self.assertEqual(self.request(p, "GET", "/worksheet.js", headers={"Host": "evil.example"})[0], 403)
        self.assertEqual(self.inbox(), [])
        # charset つきの application/json は通す
        st, j = self.post(p, wid, 1, headers={"Content-Type": "application/json; charset=utf-8"})
        self.assertEqual(st, 200, j)

    def test_expired_is_404(self):
        old = self.create(expires=60, now=time.time() - 120)
        for wid in (old["id"], "A" * 22, "short"):
            self.assertEqual(self.request(self.port, "GET", f"/w/{wid}/")[0], 404, wid)
            self.assertEqual(self.post(self.port, wid, 1)[0], 404, wid)
        self.assertEqual(self.request(self.port, "GET", "/")[0], 404)
        self.assertEqual(self.inbox(), [])
        self.assertEqual(W.live(self.env), [])
        W.sweep(self.env)
        self.assertFalse((W.state_dir(self.env) / old["id"]).exists())  # 期限が来たら頁も消える

    def test_revoked_is_404(self):
        meta = self.create()
        self.assertEqual(self.request(self.port, "GET", f"/w/{meta['id']}/")[0], 200)
        self.assertTrue(W.revoke(self.env, meta["id"]))
        self.assertEqual(self.request(self.port, "GET", f"/w/{meta['id']}/")[0], 404)
        self.assertEqual(self.post(self.port, meta["id"], 1)[0], 404)
        self.assertFalse(W.revoke(self.env, meta["id"]))
        self.assertEqual(self.inbox(), [])

    def test_too_large_is_refused(self):
        # A4: relay.max_bytes を超える返答は 413
        self.set_relay(max_bytes=100)
        meta = self.create()
        st, j = self.post(self.port, meta["id"], "x" * 200)
        self.assertEqual(st, 413)
        self.assertTrue(j["error"].startswith("大きすぎる"), j)
        st, _ = self.post(self.port, meta["id"], "あ" * 40)  # 120 バイト + 引用符
        self.assertEqual(st, 413)
        self.assertEqual(self.inbox(), [])
        st, _ = self.post(self.port, meta["id"], "x" * 90)
        self.assertEqual(st, 200)
        # 本文が上限より大きく送られてきたら読まずに 413
        st, _hd, _b = self.request(self.port, "POST", f"/w/{meta['id']}/reply", b"x" * (100 + W.BODY_SLACK + 1),
                                   {"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{self.port}"})
        self.assertEqual(st, 413)
        self.assertEqual(len(self.inbox()), 1)

    def test_max_replies_is_refused(self):
        # A4: 1 つのワークシートの件数の上限を超えたら 429（既定 200 件）
        self.assertEqual(W.MAX_REPLIES, 200)
        meta = self.create(max_replies=2)
        self.assertEqual(self.post(self.port, meta["id"], 1)[0], 200)
        self.assertEqual(self.post(self.port, meta["id"], 2)[0], 200)
        st, j = self.post(self.port, meta["id"], 3)
        self.assertEqual(st, 429)
        self.assertIn("このワークシートは返答がいっぱい", j["error"])
        self.assertEqual(len(self.inbox()), 2)
        other = self.create(max_replies=2)  # 件数はワークシートごと
        self.assertEqual(self.post(self.port, other["id"], 1)[0], 200)

    def test_rate_counted_per_via(self):
        # A4: rate を超えたら 429。local の通数は link の通数と別に数える
        self.set_relay(rate={"count": 1, "per_seconds": 600})
        meta = self.create()
        self.assertEqual(self.post(self.port, meta["id"], 1)[0], 200)
        st, j = self.post(self.port, meta["id"], 2)
        self.assertEqual(st, 429)
        self.assertEqual(j["error"], "多すぎる。少し待って送り直してください")
        self.assertEqual(len(self.inbox()), 1)
        self.assertEqual(W.load_meta(self.env, meta["id"])["replies"], 1)  # 断った分は数えない
        # リンクの形の返答（段 2 で取りに行く係が入れるもの）は別の名前で数えるので、断られない
        data = {"body": "1", "via": R.WORKSHEET_VIA,
                "worksheet": {"id": meta["id"], "title": "t", "via": "link", "sender": "未確認（リンク）", "owner": False}}
        line, rc = R.receive(self.env, R.LOCAL, "recv main", json.dumps(data).encode(), local=True)
        self.assertEqual(rc, 0, line)
        self.assertEqual(R.recent_count(self.env, "local.claude-worksheet.local", 0), 1)
        self.assertEqual(R.recent_count(self.env, "local.claude-worksheet.link", 0), 1)
        # セッション同士の local 送り・claude-waits の知らせとも別に数える
        line, rc = R.receive(self.env, R.LOCAL, "recv main", json.dumps({"body": "x", "via": "claude-waits"}).encode(), local=True)
        self.assertEqual(rc, 0, line)


class Serve(Base):
    def run_serve(self, check=0.05):
        stop = threading.Event()
        res = {}
        t = threading.Thread(target=lambda: res.setdefault("rc", W.run_serve(self.env, check_seconds=check, stop=stop)),
                             daemon=True)
        t.start()
        self.addCleanup(stop.set)
        end = time.time() + 5
        while time.time() < end:
            info = W.read_serve(self.env)
            if info and info.get("pid") == os.getpid():
                return t, stop, info["port"], res
            time.sleep(0.02)
        self.fail("serve.json が出ない")

    def test_serve_exits_when_idle(self):
        # A7: 生きているワークシートが無くなったら常駐が終わり、serve.json が消える
        meta = self.create()
        t, _stop, port, res = self.run_serve()
        self.assertEqual(self.request(port, "GET", f"/w/{meta['id']}/")[0], 200)
        time.sleep(0.2)
        self.assertTrue(t.is_alive())  # 生きている間は続く
        W.revoke(self.env, meta["id"])
        t.join(5)
        self.assertFalse(t.is_alive())
        self.assertEqual(res.get("rc"), 0)
        self.assertFalse((W.state_dir(self.env) / "serve.json").exists())
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", port), timeout=1).close()
        # 期限切れでも同じ
        self.create(expires=1)
        t, _stop, _port, _res = self.run_serve()
        t.join(5)
        self.assertFalse(t.is_alive())
        self.assertIsNone(W.read_serve(self.env))
        # 生きているものが無ければ、起きてすぐ終わる
        self.assertEqual(W.run_serve(self.env, check_seconds=0.05), 0)

    def test_port_is_reused(self):
        # A7: 起き直すと前と同じ port を使う。ふさがっていれば別の port にし、list が今の URL を出す
        meta = self.create()
        t, stop, port1, _ = self.run_serve()
        stop.set()
        t.join(5)
        self.assertFalse(t.is_alive())
        self.assertIsNone(W.read_serve(self.env))
        t, stop, port2, _ = self.run_serve()
        self.assertEqual(port2, port1)
        stop.set()
        t.join(5)
        blocker = socket.socket()
        blocker.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        blocker.bind(("127.0.0.1", port1))
        blocker.listen(1)
        self.addCleanup(blocker.close)
        t, stop, port3, _ = self.run_serve()
        self.assertNotEqual(port3, port1)
        [item] = W.list_items(self.env)
        self.assertEqual(item["url"], f"http://127.0.0.1:{port3}/w/{meta['id']}/")
        stop.set()
        t.join(5)

    def test_second_serve_does_not_run_twice(self):
        self.create()
        t, stop, port, _ = self.run_serve()
        # 2 つ目はロックが取れず、待ったあと何もせずに終わる（serve.json は 1 つ目のまま）
        self.assertEqual(W.run_serve(self.env, check_seconds=0.05, lock_timeout=0.2), 0)
        self.assertEqual(W.read_serve(self.env)["port"], port)
        stop.set()
        t.join(5)

    def test_ensure_serve_uses_running_or_spawns(self):
        self.create()
        t, stop, port, _ = self.run_serve()
        self.assertEqual(W.ensure_serve(self.env, spawn=lambda env: self.fail("起こさない")), port)
        stop.set()
        t.join(5)
        started = []

        def spawn(env):
            started.append(1)
            threading.Thread(target=lambda: W.run_serve(env, check_seconds=0.05, stop=stop2), daemon=True).start()
        stop2 = threading.Event()
        self.addCleanup(stop2.set)
        self.assertEqual(W.ensure_serve(self.env, spawn=spawn), port)
        self.assertEqual(started, [1])
        stop2.set()

    def test_serve_env_and_log_mode(self):
        env = dict(self.env, KITTY_LISTEN_ON="unix:/x", CLAUDE_CODE_SESSION_ID="s", LANG="C.UTF-8")
        e = W.serve_env(env)
        self.assertNotIn("KITTY_LISTEN_ON", e)
        self.assertNotIn("CLAUDE_CODE_SESSION_ID", e)
        for k in ("HOME", "XDG_STATE_HOME", "XDG_RUNTIME_DIR", "CLAUDE_KITTY_CONFIG", "PATH", "LANG"):
            self.assertEqual(e[k], env[k], k)
        fd = W.open_log(self.env)
        os.close(fd)
        self.assertEqual(stat.S_IMODE((W.state_dir(self.env) / "serve.log").stat().st_mode), 0o600)

    def test_detach_argv(self):
        argv = W.serve_argv()
        self.assertEqual(argv[1:], [str(BIN), "serve"])
        m = W.detach_methods("linux", lambda n: "/usr/bin/systemd-run")
        self.assertEqual([x[0] for x in m], ["systemd-run", "double-fork"])
        self.assertEqual([x[0] for x in W.detach_methods("linux", lambda n: None)], ["double-fork"])
        sd = W.systemd_argv("/usr/bin/systemd-run", "claude-worksheet-serve-1", argv)
        self.assertEqual(sd[:3], ["/usr/bin/systemd-run", "--user", "--scope"])
        self.assertEqual(sd[-3:], argv)


class Cli(Base):
    def cli(self, *args):
        env = dict(self.env, CLAUDE_WORKSHEET_DETACH="none")  # 常駐は起こさない
        return subprocess.run([sys.executable, str(BIN), *args], capture_output=True, text=True, env=env, timeout=30)

    def test_put_is_not_yet(self):
        r = self.cli("put", str(self.page), "--link")
        self.assertEqual(r.returncode, 2)
        self.assertIn("段 2", r.stderr)

    def test_list_and_revoke(self):
        r = self.cli("list")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("無い", r.stdout)
        meta = self.create()
        import proc
        W.write_serve_info(self.env, {"pid": os.getpid(), "start": proc.start_time(os.getpid()), "port": 4567})
        r = self.cli("list", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        [item] = json.loads(r.stdout)
        self.assertEqual((item["id"], item["title"], item["url"]), (meta["id"], "配色の案", f"http://127.0.0.1:4567/w/{meta['id']}/"))
        r = self.cli("revoke", meta["id"])
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.cli("revoke", meta["id"])
        self.assertEqual(r.returncode, 1)
        self.assertEqual(json.loads(self.cli("list", "--json").stdout), [])

    def test_version(self):
        r = self.cli("--version")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("claude-worksheet", r.stdout)


class Js(unittest.TestCase):
    JS = ROOT / "lib" / "worksheet.js"

    def test_js_api_and_syntax(self):
        text = self.JS.read_text(encoding="utf-8")
        for word in ("send", "comments", "info", "attachShadow", "まとめて送る", "コメント", "h1,h2,h3,h4,h5,h6", " > ", "Array.from", "sending"):
            self.assertIn(word, text)
        self.assertNotRegex(text, r"(?m)^\s*import\s|require\(")  # 依存なし・1 ファイル
        node = shutil.which("node")
        if node:
            r = subprocess.run([node, "--check", str(self.JS)], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=1)
