#!/usr/bin/env python3
"""claude-worksheet（lib/worksheet.py・bin/claude-worksheet・lib/worksheet.js）の単体テスト。
段 1（手元）と段 2（外の置き場・リンクの形。lib/worksheet_remote.py・lib/worksheet_deploy.py・contrib/worksheet-worker/）。
置き場は偽物（FakeWorker）か、手元だけで動かす Worker（contrib/worksheet-worker/test/serve.mjs。node が無ければ飛ばす）。
Cloudflare には触らない。

本物の受信箱（~/.local/state/claude-kitty/relay/）と設定には触らない: HOME・XDG_STATE_HOME・設定ファイルは一時のフォルダ。
常駐は切り離さず、同じプロセスのスレッドで動かす。開くコマンド（claude-show）と常駐を起こす関数は差し替える。
受入条件の番号は docs/worksheet.md の「段 1（手元）」「段 2（置き場とリンクの形）」。
"""
import isolate  # noqa: F401  本物の KWin・kitty に届かないように、ほかより先に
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
import unittest.mock
import urllib.error
import urllib.request
import contextlib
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

    def test_put_requires_link(self):
        # ログインの形（段 3）はまだ無い。初期値があとから変わらないよう、いまは --link が必須
        r = self.cli("put", str(self.page))
        self.assertEqual(r.returncode, 2)
        self.assertIn("--link", r.stderr)
        # 置き場の設定が無ければ、置かずに終了コード 2（作り方を 1 行）
        r = self.cli("put", str(self.page), "--link")
        self.assertEqual(r.returncode, 2)  # kitty の外なので役割が分からない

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



# ---- 段 2（外の置き場・リンクの形） ---------------------------------------------------------------

import worksheet_remote as WR  # noqa: E402
import worksheet_deploy as WD  # noqa: E402

WORKER_DIR = ROOT / "contrib" / "worksheet-worker"
API_TOKEN = "T" * 8 + "0123456789abcdefghijklmnopqrstuvwxyz"  # 使い捨て（テストの中だけ）


class FakeWorker:
    """置き場の偽物（Client と同じ口）。返答の取り方（after で受け取った印、via ごと、limit と more）は Worker に合わせる。"""

    def __init__(self, url="https://ws.test"):
        self.url = url
        self.ws, self.store, self.seq, self.calls, self.deleted = {}, [], 0, [], []
        self.fail = None

    def put(self, payload):
        if self.fail:
            raise WR.RemoteError(self.fail)
        self.ws[payload["id"]] = payload
        return {"ok": True}

    def delete(self, wid):
        if self.fail:
            raise WR.RemoteError(self.fail)
        self.deleted.append(wid)
        self.ws.pop(wid, None)
        self.store = [r for r in self.store if r["worksheet"] != wid]
        return {"ok": True}

    def add(self, wid, value, via="link", name=None, email=None):
        self.seq += 1
        r = {"seq": self.seq, "worksheet": wid, "via": via, "name": name, "value": json.dumps(value, separators=(",", ":"), ensure_ascii=False),
             "at": int(time.time())}
        if email:
            r["email"] = email
        self.store.append(r)
        return self.seq

    def replies(self, via, after, limit=100):
        if self.fail:
            raise WR.RemoteError(self.fail)
        self.calls.append((via, after))
        if after > self.seq:
            raise WR.ResetCursor()  # Worker の 409 reset（D1 を作り直した）
        self.store = [r for r in self.store if not (r["via"] == via and r["seq"] <= after)]
        items = [dict(r) for r in self.store if r["via"] == via and r["seq"] > after]
        return items[:limit], len(items) > limit


class RemoteBase(Base):
    def setUp(self):
        super().setUp()
        self.fake = FakeWorker()

    def write_conf(self, url="https://ws.test", token=API_TOKEN, mode=0o600):
        d = WR.conf_dir(self.env)
        d.mkdir(parents=True, exist_ok=True)
        os.chmod(d, 0o700)
        (d / "worker.json").write_text(json.dumps({"url": url}))
        os.chmod(d / "worker.json", 0o600)
        (d / "token").write_text(token + "\n")
        os.chmod(d / "token", mode)
        return d

    def put(self, page=None, **kw):
        path = self.d / "p.html"
        path.write_text(page if page is not None else PAGE, encoding="utf-8")
        kw.setdefault("link", True)
        kw.setdefault("role", "main")
        kw.setdefault("client", self.fake)
        kw.setdefault("ensure", lambda env: 1)
        return WR.put(self.env, str(path), **kw)

    def pull(self, **kw):
        kw.setdefault("client", self.fake)
        return WR.pull_once(self.env, **kw)

    def link_meta(self, streams=("link",), **kw):
        """外に置いたワークシートの meta（置き場には偽物の上で置いたことにする）。"""
        return W.create(self.env, PAGE.encode(), "外の案", "main", 3600,
                        extra={"via": "link", "remote": True, "streams": list(streams),
                               "links": [{"to": None, "url": "https://ws.test/w/x/"}, {"to": "a", "url": "https://ws.test/w/xa/"}],
                               "max_bytes": 16384}, **kw)

    def log_text(self):
        try:
            return (W.state_dir(self.env) / "serve.log").read_text(encoding="utf-8")
        except FileNotFoundError:
            return ""


class Put(RemoteBase):
    def test_per_recipient_links(self):
        # B3: --to a b で URL が 2 本出て、返答の sender が「未確認（リンク: a）」になる
        out, rc = self.put(to=["a", "b"], title="配色の案")
        self.assertEqual(rc, 0, out)
        self.assertEqual([u["to"] for u in out["urls"]], ["a", "b"])
        urls = [u["url"] for u in out["urls"]]
        self.assertEqual(len(set(urls)), 2)
        for u in urls:
            self.assertRegex(u, r"^https://ws\.test/w/[A-Za-z0-9_-]{22}/\Z")
        payload = self.fake.ws[out["id"]]
        self.assertEqual([(l["name"], f"https://ws.test/w/{l['token']}/") for l in payload["links"]], list(zip(["a", "b"], urls)))
        self.assertEqual(payload["max_bytes"], 16384)  # relay.max_bytes を置き場に渡す
        self.assertEqual(payload["max_replies"], W.MAX_REPLIES)
        self.assertEqual(payload["html"], PAGE)
        meta = W.load_meta(self.env, out["id"])
        self.assertEqual((meta["via"], meta["remote"], meta["streams"], meta["role"]), ("link", True, ["link"], "main"))
        # 返答: a のリンクから来たものは「未確認（リンク: a）」、b は b
        self.fake.add(out["id"], {"choice": "B"}, name="a")
        self.fake.add(out["id"], [1], name="b")
        res = self.pull()
        self.assertEqual((res["inserted"], res["error"]), (2, None), res)
        a, b = self.inbox()
        self.assertEqual(a["worksheet"], {"id": out["id"], "title": "配色の案", "via": "link", "sender": "未確認（リンク: a）", "owner": False})
        self.assertEqual(b["worksheet"]["sender"], "未確認（リンク: b）")
        self.assertEqual(json.loads(a["body"]), {"choice": "B"})
        f = R.frame(a)
        self.assertIn('via="link" sender="未確認（リンク: a）"', f)
        self.assertTrue(f.endswith("扱い: " + R.HANDLING_OTHER), f)
        self.assertTrue(a["id"].endswith("-local.claude-worksheet.link"), a["id"])
        self.assertEqual(W.load_meta(self.env, out["id"])["replies"], 2)
        # --to が無ければ共用の URL 1 本で、送り主は「未確認（リンク）」
        out2, rc = self.put()
        self.assertEqual(rc, 0, out2)
        self.assertEqual(len(out2["urls"]), 1)
        self.assertIsNone(out2["urls"][0]["to"])
        self.fake.add(out2["id"], "x")
        self.pull()
        self.assertEqual(self.inbox()[-1]["worksheet"]["sender"], "未確認（リンク）")
        # URL の token はログに書かない
        log = self.log_text()
        self.assertIn(f"put {out['id']}", log)
        for l in payload["links"] + self.fake.ws[out2["id"]]["links"]:
            self.assertNotIn(l["token"], log)

    def test_put_bad_args(self):
        for kw in ({"to": ["a", "a"]}, {"to": ["x" * 41]}, {"to": ["a\nb"]}, {"to": [str(i) for i in range(21)]},
                   {"expires": "31d"}, {"max_replies": 0}, {"max_replies": 10001}, {"link": False}):
            out, rc = self.put(**kw)
            self.assertEqual(rc, 2, (kw, out))
        out, rc = self.put(page="x" * (WR.MAX_REMOTE_PAGE + 1))
        self.assertEqual(rc, 2)
        self.assertIn("1048576", out)
        # 受け取れない役割なら置かない
        out, rc = self.put(role="dev")
        self.assertEqual(rc, 2)
        self.assertIn("relay.receivers", out)
        self.assertEqual(self.fake.ws, {})
        self.assertEqual(W.live(self.env), [])

    def test_put_remote_refused_keeps_nothing(self):
        self.fake.fail = "置き場が断った（409）"
        out, rc = self.put()
        self.assertEqual(rc, 1)
        self.assertIn("409", out)
        self.assertEqual(W.live(self.env), [])
        self.assertFalse((W.state_dir(self.env) / "remote.until").exists())

    def test_put_failure_tries_delete_once(self):
        # 時間切れなどで置き場に置けていたかもしれない。消すのを 1 回だけ試し、結果をログに残す
        self.fake.put = lambda payload: (_ for _ in ()).throw(WR.RemoteError("置き場に届かない（timeout）"))
        out, rc = self.put()
        self.assertEqual(rc, 1, out)
        self.assertEqual(len(self.fake.deleted), 1)
        self.assertIn(f"put failed {self.fake.deleted[0]}: 置き場から消した", self.log_text())
        # 置き場に無かった（deleted: false）ときは、そう残す
        self.fake.delete = lambda wid: {"ok": True, "deleted": False}
        out, rc = self.put()
        self.assertEqual(rc, 1, out)
        self.assertIn(": 置き場に無かった", self.log_text())
        del self.fake.delete
        # 消すのも失敗したら、それ以上は追わず、ログに残す
        self.fake.fail = "置き場に届かない"
        out, rc = self.put()
        self.assertEqual(rc, 1, out)
        self.assertEqual(len(self.fake.deleted), 1)
        self.assertRegex(self.log_text(), r"put failed \S+: 置き場から消せない（RemoteError）")
        self.assertEqual(W.live(self.env), [])

    def test_put_writes_remote_until_and_serves_nothing_locally(self):
        srv = self.start_server()
        port = srv.server_address[1]
        out, rc = self.put(expires="2h")
        self.assertEqual(rc, 0, out)
        until = float((W.state_dir(self.env) / "remote.until").read_text())
        self.assertAlmostEqual(until, W.load_meta(self.env, out["id"])["expires"], delta=1)
        # 外に置いたものの ID は、手元の口（127.0.0.1）では開けず、送れない（「手元の窓」の札で届かないように）
        self.assertEqual(self.request(port, "GET", f"/w/{out['id']}/")[0], 404)
        self.assertEqual(self.request(port, "GET", f"/w/{out['id']}/info.json")[0], 404)
        self.assertEqual(self.post(port, out["id"], 1)[0], 404)
        self.assertEqual(self.inbox(), [])
        # list は外の URL を出す
        [item] = W.list_items(self.env, ensure=lambda env: port)
        self.assertEqual((item["via"], item["url"], item["urls"]), ("link", out["urls"][0]["url"], out["urls"]))

    def test_put_serve_error_is_reported_not_fatal(self):
        def boom(env):
            raise RuntimeError("常駐が起きない")
        out, rc = self.put(ensure=boom)
        self.assertEqual(rc, 0, out)
        self.assertIn("常駐が起きない", out["serve_error"])
        self.assertEqual(len(W.live(self.env)), 1)


class Precheck(RemoteBase):
    def check(self, page, kinds):
        out, rc = self.put(page=page)
        self.assertEqual(rc, 2, out)
        for k in kinds:
            self.assertIn(k, out)
        self.assertIn("--checked", out)
        self.assertEqual(self.fake.ws, {})
        self.assertEqual(W.live(self.env), [])
        return out

    def test_precheck_secrets(self):
        sk = "sk-" + "a1B2" * 8
        ghp = "ghp_" + "Z9y8" * 8
        bearer = "Bearer " + "q" * 30
        key = "-----BEGIN OPENSSH PRIVATE KEY-----"
        page = f"<p>ok</p>\n<p>{sk}</p>\n<p>{ghp}</p>\n<code>Authorization: {bearer}</code>\n<pre>{key}\nAAAA</pre>\n"
        out = self.check(page, ["行 2: 秘密の値らしい文字列（sk-）", "行 3: 秘密の値らしい文字列（ghp_）",
                                "行 4: 秘密の値らしい文字列（Bearer）", "行 5: 秘密鍵"])
        for secret in (sk, ghp, "q" * 30):
            self.assertNotIn(secret, out)  # 値そのものは出さない
        self.assertNotIn("行 1", out)
        # 語の途中の sk- や短いものは当たらない
        out, rc = self.put(page="<p>task-runner disk-usage sk-short Bearer abc</p>")
        self.assertEqual(rc, 0, out)

    def test_new_id_never_starts_with_dash(self):
        with unittest.mock.patch.object(W.secrets, "token_urlsafe", side_effect=["-abc" + "x" * 18, "Aabc" + "x" * 18]):
            self.assertEqual(W.new_id(), "Aabc" + "x" * 18)

    def test_precheck_more_token_kinds(self):
        pat = "github_pat_" + "11ABCDEFG0" * 4
        slack = "xoxb-" + "1234567890-abcdef"
        aws = "AKIA" + "IOSFODNN7EXAMPLE"
        gl = "glpat-" + "x1Y2z3" * 4
        page = f"<p>ok</p>\n<p>{pat}</p>\n<p>{slack}</p>\n<p>{aws}</p>\n<p>{gl}</p>\n"
        out = self.check(page, ["行 2: 秘密の値らしい文字列（github_pat_）", "行 3: 秘密の値らしい文字列（xox?-）",
                                "行 4: 秘密の値らしい文字列（AKIA）", "行 5: 秘密の値らしい文字列（glpat-）"])
        for secret in (pat, slack, aws, gl):
            self.assertNotIn(secret, out)
        # 短いもの・語の途中は当たらない
        out, rc = self.put(page="<p>xoxb-1 AKIA1234 glpat-short myAKIAIOSFODNN7EXAMPLE</p>")
        self.assertEqual(rc, 0, out)

    def test_precheck_paths(self):
        self.check("<p>a</p>\n<p>/home/taro/x</p>\n<p>/var/home/hanako/y</p>\n<p>/Users/jiro/z</p>",
                   ["行 2: 手元のパス", "行 3: 手元のパス", "行 4: 手元のパス"])

    def test_precheck_email(self):
        out = self.check("<p>連絡は\ntaro.yamada+ws@example.co.jp まで</p>", ["行 2: メールアドレス"])
        self.assertNotIn("taro.yamada", out)

    def test_precheck_on_title_and_to(self):
        # 題（info.json で外に出る）と --to の名前（返答の送り主）も点検する
        out, rc = self.put(title="taro@example.com の案")
        self.assertEqual(rc, 2, out)
        self.assertIn("題: メールアドレス", out)
        out, rc = self.put(to=["/home/taro"])
        self.assertEqual(rc, 2, out)
        self.assertIn("--to: 手元のパス", out)
        self.assertEqual(self.fake.ws, {})
        out, rc = self.put(title="taro@example.com の案", checked=True)
        self.assertEqual(rc, 0, out)

    def test_precheck_line_numbers_follow_newlines_only(self):
        out, rc = self.put(page="a\x0bb\u2028c\n/home/x")
        self.assertEqual(rc, 2)
        self.assertIn("行 2: 手元のパス", out)

    def test_precheck_checked_passes(self):
        page = "<p>/home/taro</p><p>a@example.com</p>"
        out, rc = self.put(page=page)
        self.assertEqual(rc, 2)
        out, rc = self.put(page=page, checked=True)
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.fake.ws[out["id"]]["html"], page)


class Pull(RemoteBase):
    def test_pull_resumes_from_cursor(self):
        # B5: 常駐が落ちて起き直しても、同じ返答を 2 回入れない
        out, _ = self.put()
        wid = out["id"]
        s1 = self.fake.add(wid, 1)
        s2 = self.fake.add(wid, 2)
        self.assertEqual(self.pull()["inserted"], 2)
        self.assertEqual(WR.read_pull(self.env)["cursors"]["link"], {"after": s2})
        # 次の回は続きから（置き場は受け取った印より前を消すので、取り直しても重ねない）
        self.assertEqual(self.pull()["inserted"], 0)
        self.assertEqual(self.fake.calls[-1], ("link", s2))
        self.assertEqual([json.loads(r["body"]) for r in self.inbox()], [1, 2])
        # 受信箱に入れた直後、続きの位置を書く前に落ちた（入れかけ inflight が残る）
        s3 = self.fake.add(wid, 3)
        real = WR._deliver

        def crash_after(env, stream, item, now):
            r = real(env, stream, item, now)
            raise KeyboardInterrupt("落ちた")
        with unittest.mock.patch.object(WR, "_deliver", crash_after):
            with self.assertRaises(KeyboardInterrupt):
                self.pull()
        self.assertEqual(WR.read_pull(self.env)["cursors"]["link"], {"after": s2, "inflight": s3})
        self.assertEqual(len(self.inbox()), 3)
        # 起き直した常駐（新しい pull）: 入れかけが受信箱にあるので進め、2 回目は入れない
        res = self.pull()
        self.assertEqual(res["inserted"], 0, res)
        self.assertEqual([json.loads(r["body"]) for r in self.inbox()], [1, 2, 3])
        self.assertEqual(WR.read_pull(self.env)["cursors"]["link"], {"after": s3})
        # 入れかけが受信箱に無い（入れる前に落ちた）なら、同じ返答から入れる
        s4 = self.fake.add(wid, 4)
        st = WR.read_pull(self.env)
        st["cursors"]["link"]["inflight"] = s4
        WR.write_pull(self.env, st)
        self.assertEqual(self.pull()["inserted"], 1)
        self.assertEqual([json.loads(r["body"]) for r in self.inbox()], [1, 2, 3, 4])
        # delivered/ に移ったあとでも見分ける
        R.take(self.env, "main")
        st = WR.read_pull(self.env)
        st["cursors"]["link"] = {"after": s3, "inflight": s4}
        WR.write_pull(self.env, st)
        self.fake.store.append({"seq": s4, "worksheet": wid, "via": "link", "name": None, "value": "4", "at": 0})
        self.assertEqual(self.pull()["inserted"], 0)
        self.assertEqual(WR.read_pull(self.env)["cursors"]["link"], {"after": s4})
        # 続きの位置のファイルは 600
        self.assertEqual(stat.S_IMODE(WR.pull_path(self.env).stat().st_mode), 0o600)

    def test_pull_refused_keeps_cursor(self):
        # B5: 受信箱に rate で断られたら続きの位置を進めず、次の回に同じ返答から入る
        self.set_relay(rate={"count": 1, "per_seconds": 600})
        out, _ = self.put()
        wid = out["id"]
        seqs = [self.fake.add(wid, i) for i in range(3)]
        res = self.pull()
        self.assertEqual((res["inserted"], res["blocked"]), (1, ["link"]), res)
        self.assertEqual(WR.read_pull(self.env)["cursors"]["link"], {"after": seqs[0]})
        self.assertEqual(WR.read_pull(self.env)["blocked"]["link"], {wid: 2})
        res = self.pull()
        self.assertEqual((res["inserted"], res["blocked"]), (0, ["link"]))
        self.assertEqual(self.fake.calls[-1], ("link", seqs[0]))  # 同じ返答から取り直す
        self.assertEqual(len(self.inbox()), 1)
        # 数が空けば、断られた返答から順に入る
        self.set_relay(rate={"count": 10, "per_seconds": 600})
        res = self.pull()
        self.assertEqual((res["inserted"], res["blocked"]), (2, []))
        self.assertEqual([json.loads(r["body"]) for r in self.inbox()], [0, 1, 2])
        self.assertNotIn("link", WR.read_pull(self.env)["blocked"])
        # 受け取りを止めている（設定の問題）ときも進めない。error を返し、直れば同じ返答から
        s = self.fake.add(wid, 3)
        self.set_relay(enabled=False)
        res = self.pull()
        self.assertEqual(res["inserted"], 0)
        self.assertIn("受け取りを止めている", res["error"])
        self.assertEqual(WR.read_pull(self.env)["cursors"]["link"]["after"], seqs[2])
        self.set_relay()
        self.assertEqual(self.pull()["inserted"], 1)
        self.assertEqual(WR.read_pull(self.env)["cursors"]["link"]["after"], s)

    def test_owner_not_blocked_by_link_backlog(self):
        # B5: 続きの位置は通し方ごと。リンクの形の返答が断られている間も、本人の返答は先に入る
        self.set_relay(rate={"count": 1, "per_seconds": 600})
        meta = self.link_meta(streams=("link", "owner"))
        wid = meta["id"]
        for i in range(3):
            self.fake.add(wid, f"link{i}", name="a")
        res = self.pull()
        self.assertEqual((res["inserted"], res["blocked"]), (1, ["link"]))
        o1 = self.fake.add(wid, {"ok": "本人"}, via="owner", email="me@example.com")
        res = self.pull()
        # 本人の流れは、リンクが断られている間も進む（段 3 までは、置き場の言い分だけで本人にしないので、受け取らずに飛ばす）
        self.assertEqual((res["inserted"], res["skipped"], res["blocked"]), (0, 1, ["link"]), res)
        self.assertFalse([r for r in self.inbox() if r["worksheet"].get("owner")])
        self.assertIn(f"pull dropped {wid} 1: 段 3 まで、ログインの流れ（owner・login）は受け取らない", self.log_text())
        cur = WR.read_pull(self.env)["cursors"]
        self.assertEqual(cur["owner"], {"after": o1})
        self.assertEqual(len([r for r in self.inbox() if r["worksheet"]["via"] == "link"]), 1)
        # 取りに行く順は本人が先
        self.assertEqual([c[0] for c in self.fake.calls[-2:]], ["owner", "link"])

    def test_pull_skips_gone_and_bad_items(self):
        out, _ = self.put()
        wid = out["id"]
        other = W.new_id()
        self.fake.add(other, 1)                  # 手元に無いワークシート（止めた・期限切れ）
        self.fake.store.append({"seq": 99, "worksheet": wid, "via": "link", "name": None, "value": "[1e400]", "at": 0})
        self.fake.store.append({"seq": 100, "worksheet": wid, "via": "link", "name": "a\nb", "value": "1", "at": 0})
        self.fake.seq = 100
        self.fake.add(wid, "ok")
        res = self.pull()
        self.assertEqual((res["inserted"], res["skipped"]), (1, 3), res)
        self.assertEqual([json.loads(r["body"]) for r in self.inbox()], ["ok"])
        log = self.log_text()
        self.assertIn(f"pull dropped {other} 1: 止めたか、片付けた", log)
        self.assertIn(f"pull dropped {wid} 1: 本文が厳密な JSON でない", log)
        self.assertEqual(WR.read_pull(self.env)["cursors"]["link"]["after"], 101)

    def test_pull_link_name_must_match_local_links(self):
        # 置き場から来た名前は、手元の meta の links の to と照らす（名前なしは、名前なしの URL を置いたときだけ）
        out, _ = self.put(to=["a", "b"])
        wid = out["id"]
        self.fake.add(wid, "a から", name="a")
        self.fake.add(wid, "名前なし", name=None)
        self.fake.add(wid, "c から", name="c")
        res = self.pull()
        self.assertEqual((res["inserted"], res["skipped"]), (1, 2), res)
        self.assertEqual([json.loads(r["body"]) for r in self.inbox()], ["a から"])
        self.assertIn(f"pull dropped {wid} 2: 置いたときに無いリンクの名前", self.log_text())
        # 名前なしの URL だけを置いたときは、名前つきを飛ばす
        out2, _ = self.put()
        self.fake.add(out2["id"], "名前なし")
        self.fake.add(out2["id"], "a を名乗る", name="a")
        res = self.pull()
        self.assertEqual((res["inserted"], res["skipped"]), (1, 1), res)
        self.assertEqual(json.loads(self.inbox()[-1]["body"]), "名前なし")

    def test_pull_login_stream_is_not_taken_before_stage3(self):
        # 段 3 が入るまで、login の流れも、置き場の言い分だけで「確認済み」にしない
        meta = self.link_meta(streams=("link", "login"))
        self.fake.add(meta["id"], "x", via="login", email="someone@example.com")
        res = self.pull()
        self.assertEqual((res["inserted"], res["skipped"]), (0, 1), res)
        self.assertEqual(self.inbox(), [])

    def test_pull_takes_reply_of_expired_unswept_worksheet(self):
        # 期限の直前に来た返答: 期限が過ぎても、片付ける前なら取る
        meta = self.link_meta()
        self.fake.add(meta["id"], "直前")
        later = time.time() + 7200
        res = self.pull(now=later)
        self.assertEqual(res["inserted"], 1, res)

    def test_pull_role_refusal_skips_only_that_item(self):
        # 役割を relay.receivers から外したワークシートの返答は飛ばし、ほかのワークシートの返答は止めない
        out, _ = self.put()
        other = W.create(self.env, PAGE.encode(), "別", "dev", 3600,
                         extra={"via": "link", "remote": True, "streams": ["link"], "links": [{"to": None, "url": "https://ws.test/w/y/"}], "max_bytes": 16384})
        self.fake.add(other["id"], "dev あて")
        self.fake.add(out["id"], "main あて")
        res = self.pull()
        self.assertEqual((res["inserted"], res["skipped"], res["error"]), (1, 1, None), res)
        self.assertEqual([json.loads(r["body"]) for r in self.inbox()], ["main あて"])
        self.assertIn(f"pull dropped {other['id']} 1: 役割 dev は受け取らない", self.log_text())

    def test_pull_escaped_body_within_limit(self):
        # 本文が上限の内側なら、記録の JSON の中で " や \ が膨らんでも入る（置き場が 200 を返したものを黙って捨てない）
        out, _ = self.put()
        self.fake.add(out["id"], '"' * 6000)  # 本文 12,002 バイト・記録は 24 KB ほど
        self.fake.add(out["id"], "\x01" * 2700)  # 本文 16,202 バイト（\u0001 で 6 倍）
        res = self.pull()
        self.assertEqual((res["inserted"], res["skipped"]), (2, 0), res)
        # 置いたあとで relay.max_bytes を小さくしたら、上限を超える本文は飛ばす（続きは進める）
        self.set_relay(max_bytes=100)
        self.fake.add(out["id"], "x" * 200)
        res = self.pull()
        self.assertEqual((res["inserted"], res["skipped"]), (0, 1), res)

    def test_pull_resets_cursor_when_store_is_new(self):
        # 置き場の D1 を作り直した（seq が振り直された）: 409 reset を受けて続きの位置を 0 に戻し、新しい返答を取る
        out, _ = self.put()
        st = WR.read_pull(self.env)
        st["cursors"]["link"] = {"after": 500}
        WR.write_pull(self.env, st)
        self.fake.add(out["id"], "新しい置き場の 1 通目")
        res = self.pull()
        self.assertEqual(res["inserted"], 1, res)
        self.assertEqual(WR.read_pull(self.env)["cursors"]["link"], {"after": 1})
        self.assertIn("pull reset link after=500", self.log_text())

    def test_pull_nothing_when_no_remote_alive(self):
        self.create()  # 手元のものだけ
        self.assertEqual(self.pull(), {"inserted": 0, "skipped": 0, "blocked": [], "error": None})
        self.assertEqual(self.fake.calls, [])
        # 置き場の設定が無ければ error（値は出さない）
        self.link_meta()
        res = WR.pull_once(self.env)
        self.assertIn("worker.json", res["error"])
        # 置き場に届かなければ error、続きの位置はそのまま
        self.fake.fail = "置き場に届かない（URLError）"
        res = self.pull()
        self.assertIn("届かない", res["error"])

    def test_expired_unpulled_is_logged(self):
        self.set_relay(rate={"count": 0, "per_seconds": 600})
        meta = self.link_meta(now=time.time() - 3590)  # あと 10 秒で期限
        for i in range(2):
            self.fake.add(meta["id"], i)
        self.assertEqual(self.pull()["blocked"], ["link"])
        gone = W.sweep(self.env, now=time.time() + 60)
        self.assertEqual(gone, [meta["id"]])
        W._log_expired(self.env, gone)
        log = self.log_text()
        self.assertIn(f"expired 1: {meta['id']}", log)
        self.assertIn(f"expired-unpulled {meta['id']} 2", log)

    def test_revoke_remote(self):
        out, _ = self.put()
        wid = out["id"]
        self.fake.add(wid, "最後の返答")
        meta = W.load_meta(self.env, wid)
        # 置き場に届かなければ手元は残す（もう一度止められるように）
        self.fake.fail = "置き場に届かない"
        ok, why = WR.revoke(self.env, meta, client=self.fake)
        self.assertFalse(ok)
        self.assertIn("手元は残した", why)
        self.assertEqual(len(W.live(self.env)), 1)
        # 届けば、先に返答を取り切ってから置き場と手元を消す
        self.fake.fail = None
        ok, why = WR.revoke(self.env, meta, client=self.fake)
        self.assertTrue(ok, why)
        self.assertIsNone(why)
        self.assertEqual(self.fake.deleted, [wid])
        self.assertEqual([json.loads(r["body"]) for r in self.inbox()], ["最後の返答"])
        self.assertEqual(W.live(self.env), [])
        self.assertFalse((W.state_dir(self.env) / "remote.until").exists())  # 外のものが無くなれば消す

    def test_revoke_remote_with_rate_backlog_logs_count(self):
        # rate で止まっている返答があるまま止めたら、消えた数をログと知らせに残す
        self.set_relay(rate={"count": 1, "per_seconds": 600})
        out, _ = self.put()
        keep, _ = self.put()
        for i in range(3):
            self.fake.add(out["id"], i)
        ok, why = WR.revoke(self.env, W.load_meta(self.env, out["id"]), client=self.fake)
        self.assertTrue(ok)
        self.assertIn("2 件", why)
        self.assertIn(f"revoke-unpulled {out['id']} 2", self.log_text())
        # 残っている外のものの期限に縮める
        until = float((W.state_dir(self.env) / "remote.until").read_text())
        self.assertAlmostEqual(until, W.load_meta(self.env, keep["id"])["expires"], delta=1)


class RemoteServe(RemoteBase):
    def test_serve_pulls_while_remote_alive(self):
        meta = self.link_meta()
        calls = []
        stop = threading.Event()
        self.addCleanup(stop.set)
        res = {}
        t = threading.Thread(target=lambda: res.setdefault("rc", W.run_serve(
            self.env, check_seconds=0.05, stop=stop, pull=lambda env: calls.append(1) or {"error": None})), daemon=True)
        t.start()
        end = time.time() + 5
        while time.time() < end and len(calls) < 3:
            time.sleep(0.02)
        self.assertGreaterEqual(len(calls), 3)  # 起きてすぐと、回ごと
        self.assertTrue(t.is_alive())           # 外のものが生きている間は続く
        W.revoke(self.env, meta["id"])
        t.join(5)
        self.assertFalse(t.is_alive())
        self.assertEqual(res.get("rc"), 0)

    def test_serve_pulls_once_more_before_sweeping_expired(self):
        # 期限が過ぎた外のワークシートは、片付ける前に 1 回取りに行く（起きたときと、回ごとの両方）
        for wait_first in (False, True):
            with self.subTest(wait_first=wait_first):
                meta = self.link_meta()
                seen = []
                stop = threading.Event()
                self.addCleanup(stop.set)

                def pull(env):
                    seen.append(W.load_meta(env, meta["id"]) is not None)
                    return {"error": None}
                if not wait_first:
                    self._expire(meta["id"])
                    rc = W.run_serve(self.env, check_seconds=0.05, stop=stop, pull=pull)
                    self.assertEqual(rc, 0)
                    self.assertEqual(seen, [True])  # 片付ける前に 1 回
                else:
                    t = threading.Thread(target=lambda: W.run_serve(self.env, check_seconds=0.05, stop=stop, pull=pull), daemon=True)
                    t.start()
                    end = time.time() + 5
                    while time.time() < end and not seen:
                        time.sleep(0.02)
                    n = len(seen)
                    self._expire(meta["id"])
                    t.join(5)
                    self.assertFalse(t.is_alive())
                    self.assertGreater(len(seen), n)
                    self.assertTrue(seen[-1])  # 最後の 1 回は、片付ける前
                self.assertIsNone(W.load_meta(self.env, meta["id"]))

    def test_serve_answers_while_first_pull_hangs(self):
        # 期限の過ぎた外のものが残っていて、頭の取り込みが固まっても、手元の口は先に応え、show は通る（段 1 の退行を防ぐ）
        meta = self.link_meta()
        self._expire(meta["id"])
        self.page.write_text(PAGE, encoding="utf-8")
        pulling, release, stop = threading.Event(), threading.Event(), threading.Event()
        seen = []

        def pull(env):
            seen.append(W.load_meta(env, meta["id"]) is not None)
            pulling.set()
            release.wait(10)
            return {"error": None}
        t = threading.Thread(target=lambda: W.run_serve(self.env, check_seconds=0.05, stop=stop, pull=pull), daemon=True)
        t.start()
        self.addCleanup(t.join, 5)  # 置き場を消す前に、常駐が書き終わるのを待つ（途中で落ちたときも）
        self.addCleanup(release.set)
        self.addCleanup(stop.set)
        t0 = time.monotonic()
        out, rc = W.show(self.env, str(self.page), role="main", opener=lambda url, env: (True, ""),
                         ensure=lambda env: W.ensure_serve(env, spawn=lambda env: None, timeout=3))
        self.assertEqual(rc, 0, out)
        self.assertLess(time.monotonic() - t0, 3)
        # show は serve.json が出た時点で戻る。常駐が取り込みに入るのはそのすぐ後なので、固まったのを見てから先を確認する
        self.assertTrue(pulling.wait(5), "取り込みが始まらない")
        self.assertFalse(release.is_set())          # 取り込みは固まったまま
        r = self.request(W.running_port(self.env), "GET", f"/w/{out['id']}/")
        self.assertEqual(r[0], 200)
        self.assertEqual(seen, [True])              # 片付けは取ったあと（取りに行ったとき、期限の過ぎたものはまだ残っている）
        self.assertIsNotNone(W.load_meta(self.env, meta["id"]))
        release.set()
        end = time.time() + 5
        while time.time() < end and W.load_meta(self.env, meta["id"]) is not None:
            time.sleep(0.02)
        self.assertIsNone(W.load_meta(self.env, meta["id"]))  # 取ったあとに片付けた
        stop.set()
        W.revoke(self.env, out["id"])
        t.join(5)

    def test_serve_does_not_exit_when_expiry_falls_during_pull(self):
        # 取りに行っている間に最後の外のものの期限が来ても、取らずに終わらない（次の回に取ってから片付けて終わる）
        meta = self.link_meta()
        seen = []
        stop = threading.Event()
        self.addCleanup(stop.set)

        def pull(env):
            alive_now = W.load_meta(env, meta["id"]) is not None
            seen.append(alive_now)
            if len(seen) == 2:
                self._expire(meta["id"], at=time.time())  # この回の途中（取りに行ったあと）で期限が来た
                time.sleep(0.01)
            return {"error": None}
        rc = W.run_serve(self.env, check_seconds=0.05, stop=stop, pull=pull)
        self.assertEqual(rc, 0)
        self.assertEqual(seen, [True, True, True])  # 期限の来た回の次にもう 1 回取ってから終わる
        self.assertIsNone(W.load_meta(self.env, meta["id"]))

    def _expire(self, wid, at=None):
        with W.state_lock(self.env):
            m = W.load_meta(self.env, wid)
            m["expires"] = time.time() - 1 if at is None else at
            W.write_json(W.ws_dir(self.env, wid) / "meta.json", m)

    def test_serve_logs_pull_errors_once(self):
        self.link_meta()
        stop = threading.Event()
        self.addCleanup(stop.set)
        n = []

        def pull(env):
            n.append(1)
            if len(n) >= 4:
                stop.set()
            return {"error": "置き場に届かない（x）"}
        W.run_serve(self.env, check_seconds=0.01, stop=stop, pull=pull)
        self.assertEqual(self.log_text().count("pull error: 置き場に届かない（x）"), 1)

    def test_old_serve_without_pull_is_retired(self):
        # 前の版の常駐（serve.json に caps の pull が無い）が動いたままだと外の返答を取らないので、外のものがあれば止めて起こす
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.addCleanup(lambda: (child.kill(), child.wait()))
        import proc
        W.write_serve_info(self.env, {"pid": child.pid, "start": proc.start_time(child.pid), "port": 4567})
        self.create()
        self.assertFalse(W.retire_old_serve(self.env))  # 手元のものだけなら、そのまま使う
        self.assertEqual(W.running_port(self.env), 4567)
        self.link_meta()
        self.assertTrue(W.retire_old_serve(self.env))
        self.assertIsNone(W.running_port(self.env))
        self.assertIn("retire old serve", self.log_text())
        # 新しい版（caps に pull）は止めない
        W.write_serve_info(self.env, {"pid": os.getpid(), "start": proc.start_time(os.getpid()), "port": 4568, "caps": ["pull"]})
        self.assertFalse(W.retire_old_serve(self.env))

    def test_revive_from_relay_hook(self):
        # relay の hook: 外に置いた生きているワークシートがあって常駐がいなければ起こし直す（続けては起こさない）
        import importlib.machinery
        import importlib.util
        loader = importlib.machinery.SourceFileLoader("claude_relay_bin", str(ROOT / "bin" / "claude-relay"))
        spec = importlib.util.spec_from_loader("claude_relay_bin", loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        started = []
        with unittest.mock.patch.object(W, "spawn_detached", lambda env: started.append(1)):
            self.assertFalse(mod.revive_worksheet(self.env))  # remote.until が無い
            self.create()
            WR.write_remote_until(self.env, time.time() + 3600)
            self.assertFalse(mod.revive_worksheet(self.env))  # 生きているのは手元のものだけ
            self.link_meta()
            self.assertTrue(mod.revive_worksheet(self.env))
            self.assertFalse(mod.revive_worksheet(self.env))  # REVIVE_GAP の間は起こさない
            self.assertTrue(W.revive(self.env, now=time.time() + W.REVIVE_GAP + 1))
            self.assertFalse(mod.revive_worksheet(self.env, now=time.time() + 7200))  # 期限の過ぎた remote.until
        self.assertEqual(started, [1, 1])
        self.assertIn("revive (relay hook)", self.log_text())
        # 常駐が動いていれば起こさない
        import proc
        W.write_serve_info(self.env, {"pid": os.getpid(), "start": proc.start_time(os.getpid()), "port": 4567, "caps": ["pull"]})
        with unittest.mock.patch.object(W, "spawn_detached", lambda env: started.append(1)):
            self.assertFalse(W.revive(self.env, now=time.time() + 3 * W.REVIVE_GAP))
        self.assertEqual(started, [1, 1])
        # hook の全体（cmd_hook）は、起こし直しで落ちても exit 0
        with unittest.mock.patch.object(mod, "revive_worksheet", side_effect=RuntimeError("x")):
            with unittest.mock.patch("sys.stdin", None):
                self.assertEqual(mod.cmd_hook("Stop", self.env), 0)


class RemoteConf(RemoteBase):
    def test_load_remote(self):
        with self.assertRaises(WR.RemoteConfigError) as cm:
            WR.load_remote(self.env)
        self.assertIn("deploy", str(cm.exception))
        out, rc = self.put(client=None)  # 置き場の設定が無ければ、置かずに終了コード 2（作り方を 1 行）
        self.assertEqual(rc, 2)
        self.assertIn("deploy", out)
        self.assertEqual(W.live(self.env), [])
        d = self.write_conf()
        self.assertEqual(WR.load_remote(self.env), ("https://ws.test", API_TOKEN))
        self.assertEqual(repr(WR.Client.from_env(self.env)), "Client('https://ws.test')")
        os.chmod(d / "token", 0o644)
        with self.assertRaises(WR.RemoteConfigError) as cm:
            WR.load_remote(self.env)
        self.assertIn("600", str(cm.exception))
        self.assertNotIn(API_TOKEN, str(cm.exception))
        for url in ("http://ws.test", "https://ws.test/path", "ftp://x", "https://u:p@ws.test"):
            self.write_conf(url=url)
            with self.assertRaises(WR.RemoteConfigError, msg=url):
                WR.load_remote(self.env)
        self.write_conf(url="http://127.0.0.1:8787")  # 手元の試験だけ http を許す
        self.assertEqual(WR.load_remote(self.env)[0], "http://127.0.0.1:8787")
        self.write_conf(token="short")
        with self.assertRaises(WR.RemoteConfigError) as cm:
            WR.load_remote(self.env)
        self.assertNotIn("short", str(cm.exception))

    def test_client_does_not_follow_redirects(self):
        # リダイレクトは追わない（urllib は Authorization を付けたまま別のホストへ追うため）
        import http.server
        seen = []

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                seen.append((self.path, self.headers.get("Authorization")))
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{self.server.server_address[1]}/elsewhere")
                self.end_headers()
        srv = http.server.HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        c = WR.Client(f"http://127.0.0.1:{srv.server_address[1]}", API_TOKEN, timeout=5)
        with self.assertRaises(WR.RemoteError) as cm:
            c.replies("link", 0)
        self.assertIn("リダイレクト", str(cm.exception))
        self.assertEqual(len(seen), 1)
        self.assertNotIn(API_TOKEN, str(cm.exception))

    def test_client_errors_do_not_leak_token(self):
        c = WR.Client("http://127.0.0.1:9", API_TOKEN, timeout=2)  # 誰も待っていない port
        with self.assertRaises(WR.RemoteError) as cm:
            c.replies("link", 0)
        self.assertNotIn(API_TOKEN, str(cm.exception))
        self.assertIn("届かない", str(cm.exception))


def _node(case=None, what="Worker のテスト"):
    """Worker を動かす node。無ければ（case を渡したら）飛ばし、飛ばしたことを標準エラーに 1 行出す。"""
    node, why = shutil.which("node"), None
    if not node:
        why = "node が無い"
    else:
        r = subprocess.run([node, "-e", "require('node:sqlite')"], capture_output=True, text=True)
        if r.returncode != 0 and not (WORKER_DIR / "node_modules" / "miniflare").is_dir():
            node, why = None, "node:sqlite の無い node（22.5 より前）で、miniflare も入っていない"
    if not node and case is not None:
        sys.stderr.write(f"\n[{what}を飛ばした: {why}] ")
        case.skipTest(f"{what}を飛ばした（{why}）")
    return node, why


class WorkerJs(unittest.TestCase):
    """B1・B2・B5b: Worker の単体テスト（contrib/worksheet-worker/test/worker.test.mjs）を node で回す。"""

    def test_worker_unit_tests(self):
        node, _why = _node(self)
        r = subprocess.run([node, "--test", "test/worker.test.mjs"], cwd=str(WORKER_DIR), capture_output=True, text=True, timeout=300)
        runtime = re.search(r"# runtime: (\w+)", r.stdout)
        sys.stderr.write(f"\n[Worker のテスト: runtime {runtime.group(1) if runtime else '?'}] ")
        self.assertEqual(r.returncode, 0, r.stdout[-4000:] + r.stderr[-2000:])
        self.assertRegex(r.stdout, r"(?m)^\S+ pass [1-9]")
        self.assertRegex(r.stdout, r"(?m)^\S+ fail 0$")


class WorkerEndToEnd(RemoteBase):
    """put → 開く人が頁を開いて送る → 常駐の取りに行く係 → 受信箱 → revoke、を手元だけで動かす Worker で通しに。"""

    def start_worker(self):
        node, _why = _node(self, "手元の Worker での通しのテスト")
        p = subprocess.Popen([node, "test/serve.mjs"], cwd=str(WORKER_DIR), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True)

        def stop():
            with contextlib.suppress(Exception):
                p.stdin.close()
            try:
                p.wait(10)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait(5)
            p.stdout.close()
            p.stderr.close()
        self.addCleanup(stop)
        p.stdin.write(API_TOKEN + "\n")
        p.stdin.flush()
        line = p.stdout.readline()
        self.assertTrue(line, p.stderr.read() if p.poll() is not None else "serve.mjs が URL を出さない")
        return json.loads(line)["url"]

    def http(self, method, url, body=None, headers=None):
        req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, r.headers, r.read()  # 名前の大小を問わずに引ける（node の台は小文字で返す）
        except urllib.error.HTTPError as e:
            return e.code, e.headers, e.read()

    def test_put_reply_pull_revoke_against_local_worker(self):
        base = self.start_worker()
        self.write_conf(url=base)
        out, rc = self.put(client=None, to=["tanaka"], title="配色の案")
        self.assertEqual(rc, 0, out)
        [link] = out["urls"]
        self.assertTrue(link["url"].startswith(base + "/w/"))
        st, hd, body = self.http("GET", link["url"])
        self.assertEqual((st, body.decode()), (200, PAGE))
        self.assertEqual(hd["X-Robots-Tag"], "noindex")
        origin = base
        st, _hd, body = self.http("POST", link["url"] + "reply", json.dumps({"value": {"choice": "B", "note": "濃く"}}).encode(),
                                  {"Content-Type": "application/json", "Origin": origin})
        self.assertEqual((st, json.loads(body)), (200, {"ok": True}))
        # 大きすぎる返答は置き場が断る（put が relay.max_bytes = 16384 を渡している）
        st, _hd, body = self.http("POST", link["url"] + "reply", json.dumps({"value": "x" * 16400}).encode(),
                                  {"Content-Type": "application/json", "Origin": origin})
        self.assertEqual(st, 413, body)
        st, _hd, _b = self.http("POST", link["url"] + "reply", json.dumps({"value": [2]}).encode(),
                                {"Content-Type": "application/json", "Origin": origin})
        self.assertEqual(st, 200)
        res = WR.pull_once(self.env)
        self.assertEqual((res["inserted"], res["error"]), (2, None), res)
        first = self.inbox()[0]
        self.assertEqual(json.loads(first["body"]), {"choice": "B", "note": "濃く"})
        self.assertEqual(first["worksheet"]["sender"], "未確認（リンク: tanaka）")
        self.assertEqual(WR.pull_once(self.env)["inserted"], 0)  # 2 回目は入れない
        # revoke: 置き場から消え、URL は 404
        meta = W.load_meta(self.env, out["id"])
        ok, why = WR.revoke(self.env, meta)
        self.assertTrue(ok, why)
        self.assertEqual(self.http("GET", link["url"])[0], 404)
        self.assertEqual(W.live(self.env), [])
        # 秘密のトークンが違えば、置き場は /api を 404 にし、put は終了コード 1
        self.write_conf(url=base, token="W" * 40)
        out, rc = self.put(client=None)
        self.assertEqual(rc, 1)
        self.assertIn("404", out)
        self.assertNotIn("W" * 40, out)


class FakeCF:
    """Cloudflare の API の読むだけの呼び出しの偽物（deploy の api に渡す）。本物の API は呼ばない。"""
    D1_UUID = "11111111-2222-3333-4444-555555555555"

    def __init__(self, made):
        self.made = made  # 偽の wrangler が d1 create で作る印
        self.zones = [{"name": "example.com", "id": "zone1"}]
        self.d1, self.scripts, self.domains, self.dns = [], [], [], []
        self.calls, self.fail = [], None

    def __call__(self, path, params=None):
        params = dict(params or {})
        self.calls.append((path, params))
        if self.fail and self.fail in path:
            raise WD.CheckError(f"{path} が 403（トークンの権限が足りないか、無い）")
        if path == "/zones":
            return [z for z in self.zones if z["name"] == params.get("name")]
        if path.endswith("/d1/database"):
            rows = list(self.d1) + ([{"name": "claude-worksheet", "uuid": self.D1_UUID}] if self.made.exists() else [])
            return [r for r in rows if r["name"] == params.get("name")]
        if path.endswith("/workers/scripts"):
            return list(self.scripts)
        if path.endswith("/workers/domains"):
            return [r for r in self.domains if r["hostname"] == params.get("hostname")]
        if path.endswith("/dns_records"):
            return [r for r in self.dns if r["name"] == params.get("name")]
        raise AssertionError(path)

    def publish(self, host="ws.example.com", name="claude-worksheet"):
        """wrangler deploy が作るもの（Worker・カスタムドメイン・その DNS の記録）が、置き場にできたことにする。"""
        self.scripts = [{"id": name}]
        self.domains = [{"hostname": host, "service": name}]
        self.dns = [{"name": host, "type": "AAAA"}]


class Deploy(RemoteBase):
    FAKE = """#!/usr/bin/env python3
import json, os, sys
d = os.environ["FAKE_WRANGLER_DIR"]
argv = sys.argv[1:]
stdin = "" if sys.stdin is None or sys.stdin.isatty() else sys.stdin.read()
with open(os.path.join(d, "calls.jsonl"), "a") as f:
    f.write(json.dumps({"argv": argv, "cwd": os.getcwd(), "stdin": stdin,
                        "cf": [os.environ.get("CLOUDFLARE_API_TOKEN"), os.environ.get("CLOUDFLARE_ACCOUNT_ID")]}) + "\\n")
if argv[:2] == ["d1", "create"]:
    open(os.path.join(d, "made"), "w").close()
    print("created")
sys.exit(int(os.environ.get("FAKE_WRANGLER_FAIL_" + argv[0].replace("-", "_"), "0")))
"""

    def setUp(self):
        super().setUp()
        self.fw = self.d / "fw"
        self.fw.mkdir()
        exe = self.fw / "wrangler"
        exe.write_text(self.FAKE)
        exe.chmod(0o755)
        self.denv = dict(self.env, CLAUDE_WORKSHEET_WRANGLER=f"{sys.executable} {exe}", FAKE_WRANGLER_DIR=str(self.fw))
        self.cf = FakeCF(self.fw / "made")

    def creds(self):
        self.denv.update(CLOUDFLARE_API_TOKEN="cf-fake-token", CLOUDFLARE_ACCOUNT_ID="acc-fake")

    def run_deploy(self, *a, **kw):
        lines = []
        kw.setdefault("api", self.cf)
        rc = WD.deploy(self.denv, *a, out=lines.append, err=lines.append, **kw)
        return rc, "\n".join(lines)

    def calls(self):
        p = self.fw / "calls.jsonl"
        return [json.loads(l) for l in p.read_text().splitlines()] if p.exists() else []

    def assert_nothing_written(self):
        self.assertEqual(self.calls(), [])
        self.assertFalse(WD.deploy_dir(self.env).exists())
        self.assertFalse((WR.conf_dir(self.env) / "token").exists())
        self.assertFalse((WR.conf_dir(self.env) / "worker.json").exists())

    def test_deploy_steps_and_secret_handling(self):
        cfd = WR.conf_dir(self.env)
        cfd.mkdir(parents=True)
        (cfd / "cloudflare.env").write_text('export CLOUDFLARE_API_TOKEN="cf-fake-token"\nCLOUDFLARE_ACCOUNT_ID=acc-fake\nOTHER=x\n')
        (cfd / "cloudflare.env").chmod(0o600)
        rc, out = self.run_deploy("WS.Example.com")
        self.assertEqual(rc, 0, out)
        self.assertIn("ぶつかり無し", out)
        calls = self.calls()
        self.assertEqual([c["argv"][:2] for c in calls],
                         [["d1", "create"], ["d1", "execute"], ["deploy", "--config"], ["secret", "put"]])
        for c in calls:
            self.assertEqual(c["cf"], ["cf-fake-token", "acc-fake"])  # cloudflare.env から渡す
            self.assertEqual(c["cwd"], str(WD.deploy_dir(self.env)))
        # 読むだけの調べ: ゾーン（長い親から）・D1・Worker・カスタムドメイン・DNS の記録
        paths = [c[0] for c in self.cf.calls]
        self.assertEqual(paths[:2], ["/zones", "/zones"])
        self.assertEqual(self.cf.calls[0][1]["name"], "ws.example.com")
        for part in ("/accounts/acc-fake/d1/database", "/accounts/acc-fake/workers/scripts", "/accounts/acc-fake/workers/domains",
                     "/zones/zone1/dns_records"):
            self.assertIn(part, paths)
        token = (cfd / "token").read_text().strip()
        self.assertRegex(token, r"^[A-Za-z0-9_-]{40,}\Z")
        self.assertEqual(calls[-1]["stdin"], token)   # secret は標準入力だけで（改行なし）
        self.assertEqual(calls[-1]["argv"][:3], ["secret", "put", "API_TOKEN"])
        for c in calls:
            self.assertNotIn(token, " ".join(c["argv"]))
            self.assertNotIn("cf-fake-token", " ".join(c["argv"]))
        self.assertNotIn(token, out)                   # 出力にも出さない
        self.assertNotIn("cf-fake-token", out)
        self.assertEqual(calls[1]["argv"][:4], ["d1", "execute", "claude-worksheet", "--remote"])
        # 手元の設定: 700・600、URL は https://<ホスト>
        self.assertEqual(json.loads((cfd / "worker.json").read_text()), {"url": "https://ws.example.com"})
        self.assertEqual(stat.S_IMODE(cfd.stat().st_mode), 0o700)
        for f in ("token", "worker.json"):
            self.assertEqual(stat.S_IMODE((cfd / f).stat().st_mode), 0o600, f)
        self.assertEqual(WR.load_remote(self.env), ("https://ws.example.com", token))
        # 作ったものの印
        self.assertEqual(WD.read_owned(self.env), {"account": "acc-fake", "d1_id": FakeCF.D1_UUID, "worker": "claude-worksheet",
                                                    "host": "ws.example.com"})
        # wrangler.toml はリポジトリの外に、ホスト・D1 の uuid・cron つきで。カスタムドメインだけで配る
        dd = WD.deploy_dir(self.env)
        toml = (dd / "wrangler.toml").read_text()
        for part in ('pattern = "ws.example.com"', "custom_domain = true", f'database_id = "{FakeCF.D1_UUID}"',
                     'crons = ["17 * * * *"]', 'binding = "DB"', 'main = "src/index.mjs"', "workers_dev = false",
                     "preview_urls = false"):
            self.assertIn(part, toml)
        self.assertNotIn(token, toml)
        js = (dd / "src" / "worksheet_js.mjs").read_text()
        self.assertEqual(js, "export default " + json.dumps((ROOT / "lib" / "worksheet.js").read_text()) + ";\n")
        self.assertEqual((dd / "src" / "worker.mjs").read_bytes(), (WORKER_DIR / "src" / "worker.mjs").read_bytes())
        self.assertFalse(str(dd).startswith(str(ROOT)))
        # 2 回目: 置き場には前に作った Worker・カスタムドメイン・DNS の記録・D1 がある。自分のものなので通り、
        # D1 は作り直さず、秘密のトークンも変えない
        self.cf.publish()
        (self.fw / "calls.jsonl").unlink()
        rc, out = self.run_deploy("ws.example.com")
        self.assertEqual(rc, 0, out)
        self.assertIn("前に作ったものを使う", out)
        self.assertEqual([c["argv"][:2] for c in self.calls()], [["d1", "execute"], ["deploy", "--config"], ["secret", "put"]])
        self.assertEqual((cfd / "token").read_text().strip(), token)

    def test_deploy_refuses_existing_things_not_made_by_it(self):
        # 人のもの（この deploy の印に無いもの）があれば、何も書かずに終了コード 2。--force は無い
        self.creds()
        cases = [
            ("dns", lambda cf: cf.dns.append({"name": "ws.example.com", "type": "CNAME"}), "DNS の記録がもうある（CNAME）"),
            ("domain", lambda cf: cf.domains.append({"hostname": "ws.example.com", "service": "blog"}), "カスタムドメインがもうある（Worker blog）"),
            ("script", lambda cf: cf.scripts.append({"id": "claude-worksheet"}), "Worker claude-worksheet がもうある"),
            ("d1", lambda cf: cf.d1.append({"name": "claude-worksheet", "uuid": "99999999-2222-3333-4444-555555555555"}), "D1 claude-worksheet がもうある"),
            ("zone", lambda cf: cf.zones.clear(), "ゾーンが、このアカウントに無い"),
        ]
        for label, setup, want in cases:
            with self.subTest(label):
                self.cf = FakeCF(self.fw / "made")
                setup(self.cf)
                rc, out = self.run_deploy("ws.example.com")
                self.assertEqual(rc, 2, out)
                self.assertIn(want, out)
                self.assertIn("何も書かずに止めた", out)
                self.assert_nothing_written()
                rc, out = self.run_deploy("ws.example.com", dry_run=True)  # dry-run も、ぶつかりまで出して 2
                self.assertEqual(rc, 2, out)
                self.assertIn(want, out)
        # 自分が前に作った印があっても、別のホスト名・別のもの（違う uuid の D1）はぶつかり
        self.cf = FakeCF(self.fw / "made")
        WD.write_owned(self.env, account="acc-fake", worker="claude-worksheet", host="old.example.com", d1_id=FakeCF.D1_UUID)
        self.cf.publish(host="ws.example.com", name="claude-worksheet")
        rc, out = self.run_deploy("ws.example.com")
        self.assertEqual(rc, 2, out)
        self.assertIn("カスタムドメインがもうある", out)
        self.assertIn("DNS の記録がもうある", out)
        self.assertNotIn("Worker claude-worksheet がもうある", out)  # Worker は自分のもの
        self.assertEqual(self.calls(), [])
        self.assertFalse((WR.conf_dir(self.env) / "token").exists())
        # 印が別のアカウントのものなら、同じ名前・同じ uuid でも自分のものとみなさない
        self.cf = FakeCF(self.fw / "made")
        WD.write_owned(self.env, account="acc-other", worker="claude-worksheet", host="ws.example.com", d1_id=FakeCF.D1_UUID)
        self.cf.publish()
        self.cf.d1.append({"name": "claude-worksheet", "uuid": FakeCF.D1_UUID})
        rc, out = self.run_deploy("ws.example.com")
        self.assertEqual(rc, 2, out)
        for want in ("Worker claude-worksheet がもうある", "D1 claude-worksheet がもうある", "カスタムドメインがもうある", "DNS の記録がもうある"):
            self.assertIn(want, out)
        self.assertEqual(self.calls(), [])

    def test_deploy_refuses_when_check_fails(self):
        # 読むだけの調べが失敗した（権限が無い・届かない）ら進まない
        self.creds()
        for part in ("/zones", "/dns_records", "/workers/domains", "/workers/scripts", "/d1/database"):
            with self.subTest(part):
                self.cf = FakeCF(self.fw / "made")
                self.cf.fail = part
                rc, out = self.run_deploy("ws.example.com")
                self.assertEqual(rc, 2, out)
                self.assertIn("読むだけの調べが失敗したので進まない", out)
                self.assertNotIn("cf-fake-token", out)
                self.assert_nothing_written()

    def test_deploy_dry_run_and_refusals(self):
        # 認証が無ければ、調べずに打つコマンドだけを出す
        rc, out = self.run_deploy("ws.example.com", dry_run=True)
        self.assertEqual(rc, 0, out)
        self.assertIn("調べない", out)
        self.assertEqual(self.cf.calls, [])
        self.assert_nothing_written()
        self.assertFalse(WR.conf_dir(self.env).exists())
        for word in ("d1 create claude-worksheet", "d1 execute", "secret put API_TOKEN", "deploy --config"):
            self.assertIn(word, out)
        # 認証があれば、読むだけの調べの結果まで出す。前に作った D1 があれば d1 create は出さない
        self.creds()
        rc, out = self.run_deploy("ws.example.com", dry_run=True)
        self.assertEqual(rc, 0, out)
        self.assertIn("ぶつかり無し", out)
        self.assertIn("d1 create claude-worksheet", out)
        self.assert_nothing_written()
        self.cf.d1.append({"name": "claude-worksheet", "uuid": FakeCF.D1_UUID})
        WD.write_owned(self.env, account="acc-fake", d1_id=FakeCF.D1_UUID)
        rc, out = self.run_deploy("ws.example.com", dry_run=True)
        self.assertEqual(rc, 0, out)
        self.assertIn("前に作ったものを使う", out)
        self.assertNotIn("d1 create", out)
        self.assertEqual(self.calls(), [])
        WD.owned_path(self.env).unlink()
        # 認証が無ければ打たない（値の名前だけ出す）
        for k in ("CLOUDFLARE_API_TOKEN", "CLOUDFLARE_ACCOUNT_ID"):
            self.denv.pop(k)
        rc, out = self.run_deploy("ws.example.com")
        self.assertEqual(rc, 2)
        self.assertIn("CLOUDFLARE_API_TOKEN", out)
        self.assertEqual(self.calls(), [])
        for bad in ("", "localhost", "ws_example.com", "https://ws.example.com", "ws.example.com/x"):
            self.assertEqual(self.run_deploy(bad, dry_run=True)[0], 2, bad)
        self.assertEqual(self.run_deploy("ws.example.com", name="Bad_Name", dry_run=True)[0], 2)
        # wrangler が失敗したら 1
        self.creds()
        self.cf = FakeCF(self.fw / "made")
        self.denv["FAKE_WRANGLER_FAIL_deploy"] = "1"
        rc, out = self.run_deploy("ws.example.com")
        self.assertEqual(rc, 1, out)
        self.assertFalse((WR.conf_dir(self.env) / "worker.json").exists())
        # 作る前に印を残してある（打ち直したとき、途中まで作った Worker・ホスト名を自分のものと分かるように）
        self.assertEqual(WD.read_owned(self.env).get("host"), "ws.example.com")

    def test_cf_api_reads_pages_and_hides_token(self):
        # 本物の API は呼ばない: 開く口を差し替えて、ページ送り・認証の付け方・失敗の文を見る
        import io
        import urllib.error
        seen = []

        class Resp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def fake_open(req, timeout=None):
            seen.append((req.get_method(), req.full_url, req.get_header("Authorization")))
            page = int(req.full_url.split("page=")[1].split("&")[0])
            body = {"success": True, "result": [{"n": page}], "result_info": {"total_pages": 2}}
            return Resp(json.dumps(body).encode())
        with unittest.mock.patch.object(WR._OPENER, "open", fake_open):
            get = WD.cf_api({"CLOUDFLARE_API_TOKEN": "cf-secret-x"})
            self.assertEqual(get("/zones", {"name": "example.com"}), [{"n": 1}, {"n": 2}])
        self.assertEqual([m for m, _u, _a in seen], ["GET", "GET"])
        self.assertTrue(all(a == "Bearer cf-secret-x" and "cf-secret-x" not in u for _m, u, a in seen))

        def denied(req, timeout=None):
            raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, None)
        with unittest.mock.patch.object(WR._OPENER, "open", denied):
            with self.assertRaises(WD.CheckError) as cm:
                WD.cf_api({"CLOUDFLARE_API_TOKEN": "cf-secret-x"})("/zones")
        self.assertIn("403", str(cm.exception))
        with unittest.mock.patch.object(WR._OPENER, "open", denied):
            with self.assertRaises(WD.CheckError) as cm:
                WD.cf_api({"CLOUDFLARE_API_TOKEN": "t"})("/accounts/acc-secret-id/d1/database")
        self.assertIn("/accounts/<account>/d1/database", str(cm.exception))
        self.assertNotIn("acc-secret-id", str(cm.exception))
        self.assertNotIn("cf-secret-x", str(cm.exception))
        with unittest.mock.patch.object(WR._OPENER, "open", lambda req, timeout=None: Resp(b'{"success": false, "result": null}')):
            with self.assertRaises(WD.CheckError):
                WD.cf_api({"CLOUDFLARE_API_TOKEN": "t"})("/zones")

    def test_cf_api_paging_edges(self):
        # total_pages が読めないとき: ちょうど per_page 件なら次のページも引く。ページ送りを無視する口（同じ並びが
        # もう 1 度来る）はそこで止める。上限のページに届いたら黙って止めずに CheckError
        import io

        class Resp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def opener(pages, info=None):
            seen = []

            def fake_open(req, timeout=None):
                page = int(req.full_url.split("page=")[1].split("&")[0])
                seen.append(page)
                body = {"success": True, "result": pages(page)}
                if info is not None:
                    body["result_info"] = info
                return Resp(json.dumps(body).encode())
            return fake_open, seen
        full = [{"id": f"w{i}"} for i in range(WD.PER_PAGE)]
        cases = [
            ("名前つきの total が無い・2 ページ目で短い", lambda p: full if p == 1 else [{"id": "last"}], None, WD.PER_PAGE + 1, [1, 2]),
            ("total が文字", lambda p: full if p == 1 else [], {"total_pages": "2"}, WD.PER_PAGE, [1, 2]),
            ("ページ送りを無視する口", lambda p: full, {}, WD.PER_PAGE, [1, 2]),
        ]
        for label, pages, info, n, want_pages in cases:
            with self.subTest(label):
                fake_open, seen = opener(pages, info)
                with unittest.mock.patch.object(WR._OPENER, "open", fake_open):
                    self.assertEqual(len(WD.cf_api({"CLOUDFLARE_API_TOKEN": "t"})("/accounts/a/workers/scripts")), n)
                self.assertEqual(seen, want_pages)
        fake_open, seen = opener(lambda p: [{"id": f"p{p}-{i}"} for i in range(WD.PER_PAGE)], {"total_pages": 999})
        with unittest.mock.patch.object(WR._OPENER, "open", fake_open):
            with self.assertRaises(WD.CheckError) as cm:
                WD.cf_api({"CLOUDFLARE_API_TOKEN": "t"})("/accounts/acc-x/workers/scripts")
        self.assertIn("ページを超えた", str(cm.exception))
        self.assertEqual(len(seen), WD.MAX_PAGES)

    def test_write_owned_resets_on_other_account(self):
        WD.write_owned(self.env, account="acc-old", worker="claude-worksheet", host="old.example.com", d1_id=FakeCF.D1_UUID)
        WD.write_owned(self.env, account="acc-new", d1_id="22222222-2222-3333-4444-555555555555")
        self.assertEqual(WD.read_owned(self.env), {"account": "acc-new", "d1_id": "22222222-2222-3333-4444-555555555555"})
        WD.write_owned(self.env, account="acc-new", worker="claude-worksheet", host="ws.example.com")
        self.assertEqual(WD.read_owned(self.env)["d1_id"], "22222222-2222-3333-4444-555555555555")  # 同じアカウントなら足し込む

    def test_wrangler_version_is_pinned(self):
        npx = self.d / "bin" / "npx"
        npx.parent.mkdir()
        npx.write_text("#!/bin/sh\n")
        npx.chmod(0o755)
        self.assertEqual(WD.wrangler_argv({"PATH": str(npx.parent)}), [str(npx), "--yes", "wrangler@4.170.0"])

    def test_cli_deploy_dry_run(self):
        # 認証の無い環境の dry-run（Cloudflare の API を呼ばない）
        r = subprocess.run([sys.executable, str(BIN), "deploy", "--host", "ws.example.com", "--dry-run"], capture_output=True,
                           text=True, env=self.denv, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("dry-run", r.stdout)
        self.assertIn("調べない", r.stdout)


class RepoHasNoValues(unittest.TestCase):
    def test_worker_dir_has_no_deploy_values(self):
        # 公開予定のリポジトリに、ホスト・アカウント ID・D1 の ID・トークンの値を置かない（ひな形だけ）
        for p in WORKER_DIR.rglob("*"):
            if "node_modules" in p.parts or not p.is_file():
                continue
            text = p.read_text(encoding="utf-8", errors="replace")
            self.assertNotRegex(text, r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", str(p))
            self.assertNotRegex(text, r"(?i)account_id\s*=\s*\"[0-9a-f]{32}\"", str(p))
        self.assertFalse((WORKER_DIR / "wrangler.toml").exists())


if __name__ == "__main__":
    unittest.main(verbosity=1)
