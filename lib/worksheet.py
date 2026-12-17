"""claude-worksheet: 即興の HTML の頁（ワークシート）を置き、開いた人がその頁で送った返答を、置いたセッションの役割の
受信箱（claude-relay）で受け取る（bin/claude-worksheet の中身）。仕様は docs/worksheet.md。ここは段 1（手元）と、
常駐の中の段 2（外の置き場に置いたもの）の取りに行く係の呼び出し。外に置く・取りに行く・公開の中身は lib/worksheet_remote.py と
lib/worksheet_deploy.py。

- `show` は頁を状態の置き場に写し、常駐（`serve`）を起こして、`http://127.0.0.1:<port>/w/<ID>/` を claude-show で開く。
- 常駐は 127.0.0.1 だけで待ち、頁・頁の JavaScript（lib/worksheet.js）を配り、返答の POST を relay の receive()
  （同じ端末の local の道、via claude-worksheet）で受信箱に入れる。生きているワークシートが無くなったら終わる。
- 頁の JavaScript が送れるのは返答の値（JSON）だけ。枠の属性（どのワークシート・通し方・送り主）は常駐が
  受信箱の記録の worksheet の欄に書き、relay が枠と「扱い」の行をそこから作る。

置き場: $XDG_STATE_HOME/claude-kitty/worksheet/（フォルダ 700・ファイル 600）
  <ID>/meta.json・<ID>/page.html、serve.json（常駐の pid・起動時刻・port）、port（前に使った port。起き直しで同じ port を使う）、
  serve.log（常駐のログ）、.lock（作る・止める・返答の数・常駐の終わりを並べる）、serve.lock（常駐を 1 つにする）、
  remote.until（外に置いた生きているワークシートの、いちばん遅い期限。relay の hook が常駐を起こし直すか見る）、
  revive.at（hook が起こした時刻。起こし続けない歯止め）、pull.json・pull.lock（取りに行く係の続きの位置。worksheet_remote）、
  deploy/（公開の手順が作る wrangler.toml と Worker の写し。worksheet_deploy）
"""
import contextlib
import fcntl
import html
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import relay

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
JS_PATH = HERE / "worksheet.js"
BIN = REPO / "bin" / "claude-worksheet"
SHOW = REPO / "bin" / "claude-show"

HOST = "127.0.0.1"
ID_RE = relay.WORKSHEET_ID_RE
MAX_REPLIES = 200                 # 1 つのワークシートが受ける返答の数（put は --max-replies で変えられる）
MAX_EXPIRES = 30 * 86400          # --expires の上限（30 日）
DEFAULT_EXPIRES = "24h"
MAX_PAGE_BYTES = 16 * 1024 * 1024  # 手元の頁の大きさの歯止め（画像を data: で埋めた頁も置けるよう、外の 1 MiB より大きく）
BODY_SLACK = 8192                 # 返答の POST の本文に、relay.max_bytes に足して許す分（{"value": …} の枠と符号の分）
CHECK_SECONDS = 30                # 常駐が、生きているワークシートが残っているか・期限切れを見て、外の返答を取りに行く間隔
SERVE_CAPS = ("pull",)            # 常駐ができること（serve.json に書く。pull の無い前の版の常駐は、外のものがあれば起こし直す）
REVIVE_GAP = 60                   # relay の hook が常駐を起こし直したあと、次に起こすまで空ける秒数
LOCK_WAIT = 10.0                  # 起き直すとき、終わりかけの前の常駐が serve.lock を放すのを待つ秒数
START_WAIT = 10.0                 # show などが、起こした常駐の serve.json を待つ秒数
LOCAL_SENDER = "手元の窓"
# 配る頁のヘッダ。手元の頁は script を同じ origin と頁の中に書いたものだけにする（外の script が「手元の窓」の札で送れないように）
PAGE_CSP = ("default-src 'self' data: blob:; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline' data: https:; "
            "img-src 'self' data: blob: https:; font-src 'self' data: https:; connect-src 'self'; form-action 'self'; "
            "frame-ancestors 'none'; base-uri 'none'")
PAGE_HEADERS = {"Content-Security-Policy": PAGE_CSP, "Referrer-Policy": "no-referrer", "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff"}
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title\s*>", re.I | re.S)
_EXPIRES_RE = re.compile(r"^([1-9][0-9]{0,5})([mhd])\Z")


# ---- 置き場 -----------------------------------------------------------------------

def state_dir(env):
    base = Path(env["XDG_STATE_HOME"]) if env.get("XDG_STATE_HOME") else relay.home(env) / ".local" / "state"
    return base / "claude-kitty" / "worksheet"


def ws_dir(env, wid):
    if not isinstance(wid, str) or not ID_RE.match(wid):
        raise ValueError(f"ID が正しくない（22 字の英数字と - _）: {wid!r}")
    return state_dir(env) / wid


@contextlib.contextmanager
def state_lock(env):
    """作る・止める・返答の数・常駐の終わりの判断を並べる（常駐が「残りなし」と決めた直後に show が置いて、
    消えかけの常駐の URL を開かないように）。"""
    d = state_dir(env)
    relay.mkdir_private(d)
    fd = os.open(d / ".lock", os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def write_bytes_private(path, data):
    path = Path(path)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())  # 電源断で続きの位置（pull.json）が空・古い版に戻って、返答を重ねて入れないように
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise


def write_json(path, data):
    write_bytes_private(path, json.dumps(data, ensure_ascii=False).encode("utf-8"))


def read_json(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def open_log(env):
    """serve.log を 600 で開いた fd（追記）。"""
    p = state_dir(env) / "serve.log"
    relay.mkdir_private(p.parent)
    return os.open(p, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)


def serve_env(env):
    """常駐に渡す環境。起こしたセッションの kitty・Claude Code の値を最長 30 日抱えないよう、置き場と言語と PATH だけ。"""
    keep = ("HOME", "PATH", "LANG", "LC_ALL", "LC_CTYPE", "USER", "LOGNAME", "XDG_STATE_HOME", "XDG_CONFIG_HOME",
            "XDG_RUNTIME_DIR", "CLAUDE_KITTY_CONFIG", "DBUS_SESSION_BUS_ADDRESS")
    return {k: env[k] for k in keep if env.get(k)}


def log(env, text):
    """serve.log に 1 行（失敗しても止めない）。256 KiB を超えたら serve.log.1 に回す。"""
    with contextlib.suppress(OSError):
        p = state_dir(env) / "serve.log"
        relay.mkdir_private(p.parent)
        with contextlib.suppress(FileNotFoundError):
            if p.stat().st_size > 256 * 1024:
                os.replace(p, p.with_name("serve.log.1"))
        with os.fdopen(open_log(env), "a", encoding="utf-8") as f:
            f.write(f"{relay.now_iso()} {text}\n")


# ---- ワークシート ------------------------------------------------------------------

def new_id():
    """128 ビットの乱数（URL に使える 22 字）。- で始まるものは引き直す（`claude-worksheet revoke <ID>` で
    オプションと読まれないように。64 回に 1 回、試験が揺れていた）。"""
    while True:
        wid = secrets.token_urlsafe(16)
        if not wid.startswith("-"):
            return wid


def parse_expires(text):
    """'30m'・'24h'・'7d' を秒に。上限は 30 日。違えば ValueError。"""
    m = _EXPIRES_RE.match(text or "")
    if not m:
        raise ValueError(f"--expires は 30m・24h・7d の形: {text!r}")
    sec = int(m.group(1)) * {"m": 60, "h": 3600, "d": 86400}[m.group(2)]
    if sec > MAX_EXPIRES:
        raise ValueError(f"--expires は 30 日まで: {text!r}")
    return sec


def page_title(data, fallback):
    m = _TITLE_RE.search(data.decode("utf-8", "replace"))
    t = html.unescape(re.sub(r"\s+", " ", m.group(1))).strip() if m else ""
    return t or fallback


def create(env, page, title, role, expires, now=None, max_replies=MAX_REPLIES, file=None, extra=None, wid=None):
    """ワークシートを置く。meta を返す。page は頁の HTML（bytes）、expires は秒。
    extra は meta に足す欄（外に置くもの: via link・remote・streams・links・max_bytes）。wid を渡せばその ID で（無ければ乱数）。"""
    now = time.time() if now is None else now
    with state_lock(env):
        d = state_dir(env)
        while wid is None or (d / wid).exists():
            wid = new_id()
        wd = d / wid
        relay.mkdir_private(wd)
        meta = {"id": wid, "title": relay.clean(title, 200).replace("\n", " "), "role": role, "via": "local",
                "created": now, "created_at": relay.now_iso(now), "expires": now + expires,
                "expires_at": relay.now_iso(now + expires), "max_replies": max_replies, "replies": 0, "file": file}
        meta.update(extra or {})
        write_bytes_private(wd / "page.html", page)
        write_json(wd / "meta.json", meta)
    return meta


def load_meta(env, wid):
    try:
        return read_json(ws_dir(env, wid) / "meta.json")
    except ValueError:
        return None


def alive(meta, now=None):
    now = time.time() if now is None else now
    return isinstance(meta, dict) and isinstance(meta.get("expires"), (int, float)) and meta["expires"] > now


def live_meta(env, wid, now=None):
    meta = load_meta(env, wid)
    return meta if alive(meta, now) else None


def is_remote(meta):
    return isinstance(meta, dict) and meta.get("remote") is True


def live_local_meta(env, wid, now=None):
    """手元の口（127.0.0.1）で配る・受けるワークシート。外に置いたものの ID を手元の口で開かせない
    （開けると、外の人向けの頁への記入が「手元の窓」の札で届くため）。"""
    meta = live_meta(env, wid, now)
    return meta if meta is not None and not is_remote(meta) else None


def all_metas(env):
    d = state_dir(env)
    try:
        names = sorted(os.listdir(d))
    except OSError:
        return []
    out = []
    for n in names:
        if ID_RE.match(n):
            m = read_json(d / n / "meta.json")
            if m is not None:
                out.append(m)
    return out


def live(env, now=None):
    """生きている（期限の中の）ワークシートの meta（作った順）。"""
    return sorted((m for m in all_metas(env) if alive(m, now)), key=lambda m: m.get("created") or 0)


def _remove(env, wid):
    wd = ws_dir(env, wid)
    if not wd.is_dir():
        return False
    shutil.rmtree(wd, ignore_errors=True)
    return True


def revoke(env, wid):
    """期限の前に止める（頁ごと消す。以後は 404）。止めたら True、無ければ False。"""
    try:
        ws_dir(env, wid)
    except ValueError:
        return False
    with state_lock(env):
        return _remove(env, wid)


def sweep(env, now=None, keep_remote=False):
    """期限の来たワークシートを、頁ごと消す。消した ID を返す。keep_remote なら外に置いたものは残す（取ってから片付けるため）。"""
    gone = []
    with state_lock(env):
        for m in all_metas(env):
            if keep_remote and is_remote(m):
                continue
            if not alive(m, now) and isinstance(m.get("id"), str) and _remove(env, m["id"]):
                gone.append(m["id"])
    return gone


def url_for(port, wid):
    return f"http://{HOST}:{port}/w/{wid}/"


# ---- 返答 ---------------------------------------------------------------------------

def accept_reply(env, wid, value, now=None):
    """頁から届いた返答を、打った役割の受信箱へ。(HTTP の状態, 返す JSON)。
    413 = 大きすぎる、429 = 返答がいっぱい・多すぎる、404 = 知らない・期限切れ・止めた ID。"""
    now = time.time() if now is None else now
    try:
        conf = relay.load_relay_config(env)
    except ValueError as e:
        return 503, {"ok": False, "error": f"受け取る側の設定が読めない: {e}"}
    try:
        # 1e400 のように、数の書き方で inf になるものも断る（parse_constant は NaN・Infinity の字しか見ない）
        body = json.dumps(value, ensure_ascii=False, allow_nan=False)
    except ValueError:
        return 400, {"ok": False, "error": "JSON として読めない"}
    try:
        size = len(body.encode("utf-8"))
    except UnicodeEncodeError:
        # 対になっていないサロゲート（JSON の \\ud83d だけ）。UTF-8 にできず、受信箱にも書けない
        return 400, {"ok": False, "error": "文字が壊れている（対になっていないサロゲート）"}
    if size > conf["max_bytes"]:
        return 413, {"ok": False, "error": f"大きすぎる（{size} バイト。{conf['max_bytes']} バイトまで）"}
    with state_lock(env):
        meta = live_local_meta(env, wid, now)
        if meta is None:
            return 404, {"ok": False, "error": "このワークシートは無い（期限切れか、止めた）"}
        if meta.get("replies", 0) >= meta.get("max_replies", MAX_REPLIES):
            return 429, {"ok": False, "error": f"このワークシートは返答がいっぱい（{meta.get('max_replies', MAX_REPLIES)} 件まで）"}
        role = meta.get("role")
        data = {"body": body, "via": relay.WORKSHEET_VIA,
                "worksheet": {"id": wid, "title": meta.get("title") or "", "via": "local", "sender": LOCAL_SENDER, "owner": False}}
        line, rc = relay.receive(env, relay.LOCAL, f"recv {role}", json.dumps(data, ensure_ascii=False).encode("utf-8"),
                                 now=now, local=True)
        if rc != 0:
            reason = line[len("rejected: "):] if line.startswith("rejected: ") else line
            if reason.startswith("多すぎる"):
                return 429, {"ok": False, "error": "多すぎる。少し待って送り直してください"}
            if reason.startswith("大きすぎる"):
                return 413, {"ok": False, "error": reason}
            return 503, {"ok": False, "error": reason}
        meta["replies"] = meta.get("replies", 0) + 1
        if ws_dir(env, wid).is_dir():  # 止めたフォルダを、数の書き戻しで作り直さない
            write_json(ws_dir(env, wid) / "meta.json", meta)
    return 200, {"ok": True}


# ---- 常駐（HTTP） ---------------------------------------------------------------------

def _reject_constant(name):
    """厳密な JSON に無い NaN・Infinity を断る（受信箱の本文を、ほかの読み手が読めない JSON にしない）。"""
    raise ValueError(f"JSON に無い値: {name}")


class Handler(BaseHTTPRequestHandler):
    server_version = "claude-worksheet"
    sys_version = ""

    def log_message(self, fmt, *args):  # 標準エラーに出さない（切り離した常駐の出力はログのファイル）
        pass

    def _origin(self):
        return f"http://{HOST}:{self.server.server_address[1]}"

    def _host_ok(self):
        # DNS の付け替え（rebinding）で、ほかのサイトの名前からこの口を読ませない
        return self.headers.get("Host") == f"{HOST}:{self.server.server_address[1]}"

    def _send(self, status, body=b"", ctype="text/plain; charset=utf-8", headers=None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            if k != "Cache-Control":
                self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status, data):
        self._send(status, json.dumps(data, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def do_GET(self):
        if not self._host_ok():
            return self._send(403, b"forbidden")
        env, path = self.server.env, urlsplit(self.path).path
        if path == "/worksheet.js":
            try:
                js = JS_PATH.read_bytes()
            except OSError:
                return self._send(500, b"worksheet.js")
            return self._send(200, js, "text/javascript; charset=utf-8", {"X-Content-Type-Options": "nosniff"})
        m = re.match(r"^/w/([A-Za-z0-9_-]{22})(/|/info\.json)?\Z", path)
        meta = live_local_meta(env, m.group(1)) if m else None
        if meta is None:
            return self._send(404, b"not found")
        wid = meta["id"]
        if not m.group(2):
            return self._send(301, b"", headers={"Location": f"/w/{wid}/"})
        if m.group(2) == "/info.json":
            return self._json(200, {"id": wid, "title": meta.get("title") or "", "via": "local"})
        try:
            page = (ws_dir(env, wid) / "page.html").read_bytes()
        except OSError:
            return self._send(404, b"not found")
        return self._send(200, page, "text/html; charset=utf-8", PAGE_HEADERS)

    def do_POST(self):
        # ほかのサイトの頁から手元の口へ送らせない: Host・Origin が同じで、JSON の Content-Type のものだけ
        # （JSON の Content-Type はほかの origin からは preflight が要り、この口は CORS を返さない）
        if not self._host_ok() or self.headers.get("Origin") != self._origin():
            return self._json(403, {"ok": False, "error": "受け付けない送り元"})
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            return self._json(403, {"ok": False, "error": "Content-Type は application/json だけ"})
        m = re.match(r"^/w/([A-Za-z0-9_-]{22})/reply\Z", urlsplit(self.path).path)
        if not m or live_local_meta(self.server.env, m.group(1)) is None:
            return self._json(404, {"ok": False, "error": "このワークシートは無い（期限切れか、止めた）"})
        try:
            length = int(self.headers.get("Content-Length") or "")
        except ValueError:
            return self._json(400, {"ok": False, "error": "Content-Length が無い"})
        try:
            limit = relay.load_relay_config(self.server.env)["max_bytes"]
        except ValueError as e:
            return self._json(503, {"ok": False, "error": f"受け取る側の設定が読めない: {e}"})
        if length < 0 or length > limit + BODY_SLACK:
            self.close_connection = True  # 読まない本文が残るので、つなぎを使い回さない
            return self._json(413, {"ok": False, "error": f"大きすぎる（{limit} バイトまで）"})
        raw = self.rfile.read(length)
        try:
            msg = json.loads(raw.decode("utf-8"), parse_constant=_reject_constant)
        except (UnicodeDecodeError, ValueError):
            return self._json(400, {"ok": False, "error": "JSON として読めない"})
        if not isinstance(msg, dict) or "value" not in msg:
            return self._json(400, {"ok": False, "error": "value が無い"})
        with self.server.reply_lock:
            status, out = accept_reply(self.server.env, m.group(1), msg["value"])
        return self._json(status, out)

    def do_HEAD(self):
        return self._send(405, b"")


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, env, port):
        self.env = env
        self.reply_lock = threading.Lock()
        super().__init__((HOST, port), Handler)


def make_server(env, port=0):
    """127.0.0.1 の port で待つ。port が使えなければ空いている port で（起き直しで前の port がふさがっていたとき）。"""
    if port:
        try:
            return Server(env, port)
        except OSError:
            pass
    return Server(env, 0)


def serve_json_path(env):
    return state_dir(env) / "serve.json"


def read_serve(env):
    return read_json(serve_json_path(env))


def write_serve_info(env, info):
    relay.mkdir_private(state_dir(env))
    write_json(serve_json_path(env), info)


def running_port(env):
    """動いている常駐の port（いなければ None）。pid と起動時刻で、使い回された pid と見分ける。"""
    info = read_serve(env)
    if not info or not isinstance(info.get("port"), int):
        return None
    return info["port"] if relay.same_process(info.get("pid"), info.get("start")) else None


def last_port(env):
    try:
        p = int((state_dir(env) / "port").read_text().strip())
    except (OSError, ValueError):
        return 0
    return p if 1024 <= p <= 65535 else 0


def _pull_tick(env, pull, state):
    """外に置いたワークシートが手元に残っていれば（期限が過ぎて、まだ片付けていないものも）、返答を 1 回取りに行く
    （失敗しても常駐は止めない。同じ失敗はログに 1 回）。期限の直前に来た返答を、片付ける前に取るため、sweep の前に呼ぶ。"""
    if not any(is_remote(m) for m in all_metas(env)):
        return
    try:
        res = pull(env)
        err = (res or {}).get("error")
    except Exception as e:  # noqa: BLE001 — 置き場に届かなくても、手元の口は続ける
        err = f"{type(e).__name__}: {e}"
    if err and err != state.get("err"):
        log(env, f"pull error: {err}")
    elif not err and state.get("err"):
        log(env, "pull ok")
    state["err"] = err


def _log_expired(env, gone):
    """期限で消えたワークシートを 1 行に。外に置いたもので、受信箱に入れられずに残っていた返答があれば、その数も
    （期限までに入れられなかった返答は置き場とともに消える。docs/worksheet.md の「上限と、断られたとき」）。"""
    import worksheet_remote
    unpulled = worksheet_remote.unpulled_counts(env, gone)
    log(env, f"expired {len(gone)}: {','.join(gone)}")
    for wid, n in unpulled.items():
        log(env, f"expired-unpulled {wid} {n}")


def run_serve(env, check_seconds=CHECK_SECONDS, stop=None, lock_timeout=LOCK_WAIT, pull=None):
    """常駐の本体。生きているワークシートが無くなったら（stop が立っても）終わり、serve.json を消す。終了コード。
    ほかの常駐が動いていれば（serve.lock が取れなければ）、lock_timeout 秒待ってから何もせずに終わる。
    外に置いた生きているワークシートがあれば、check_seconds ごとに pull（既定 worksheet_remote.pull_once）で返答を取りに行く。"""
    import proc
    if pull is None:
        import worksheet_remote
        pull = worksheet_remote.pull_once
    stop = stop or threading.Event()
    d = state_dir(env)
    relay.mkdir_private(d)
    lfd = os.open(d / "serve.lock", os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        end = time.monotonic() + lock_timeout
        while True:
            try:
                fcntl.flock(lfd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= end:
                    return 0
                time.sleep(0.05)
        pull_state = {}
        # 手元のものは先に片付ける。外のものは、期限が過ぎていても、待ち受けを始めて取りに行ってから片付ける
        # （置き場への通信が固まっても、serve.json を先に書き、手元の口と show を待たせない）
        gone = sweep(env, keep_remote=True)
        if gone:
            _log_expired(env, gone)
        if not live(env) and not any(is_remote(m) for m in all_metas(env)):
            return 0
        srv = make_server(env, last_port(env))
        port = srv.server_address[1]
        pid = os.getpid()
        write_serve_info(env, {"pid": pid, "start": proc.start_time(pid), "port": port, "started_at": relay.now_iso(),
                               "caps": list(SERVE_CAPS)})
        write_bytes_private(d / "port", f"{port}\n".encode())
        log(env, f"start pid={pid} port={port}")
        t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.2}, daemon=True)
        t.start()
        try:
            first = True  # 起き直したら、待たずにまず続きから取る
            while first or not stop.wait(check_seconds):
                first = False
                t0 = time.time()
                _pull_tick(env, pull, pull_state)  # 片付ける前に取る（期限の直前に来た返答を落とさない）
                gone = sweep(env, t0)  # 取りに行く前に期限の過ぎていたものだけ（取ったあとに過ぎたものは次の回）
                if gone:
                    _log_expired(env, gone)
                    refresh_remote_until(env)
                with state_lock(env):
                    if not live(env, t0):  # 取ったあとに期限の来たものは、次の回に取ってから片付ける
                        # 残りなしと決めたら、ロックの中で serve.json を消す（このあと置いた show は、新しい常駐を起こす）
                        with contextlib.suppress(FileNotFoundError):
                            if (read_serve(env) or {}).get("pid") == pid:
                                serve_json_path(env).unlink()
                        break
        finally:
            srv.shutdown()
            srv.server_close()
            with state_lock(env):
                with contextlib.suppress(FileNotFoundError):
                    if (read_serve(env) or {}).get("pid") == pid:
                        serve_json_path(env).unlink()
            log(env, f"stop pid={pid} port={port}")
        return 0
    finally:
        os.close(lfd)


# ---- 常駐を起こす（切り離して） ------------------------------------------------------------

def serve_argv():
    return [sys.executable, str(BIN), "serve"]


def detach_methods(platform, which, override=None):
    """切り離す手段の順（claude-roster の reboot と同じ: Linux は systemd-run --user --scope、無ければ二重 fork）。
    override（$CLAUDE_WORKSHEET_DETACH）: systemd-run / double-fork / none（試験用。none は起こさない）。"""
    import reboot
    return reboot.detach_methods(platform, which, override)


def systemd_argv(systemd_run, unit, argv):
    import reboot
    return reboot.systemd_argv(systemd_run, unit, argv)


def double_fork(argv, env, log_path):
    """setsid した孫で argv を動かす（打ったセッションや kitty が終わっても残る）。"""
    sys.stdout.flush()
    sys.stderr.flush()
    pid = os.fork()
    if pid == 0:
        try:
            os.setsid()
            if os.fork():
                os._exit(0)
            nul = os.open(os.devnull, os.O_RDONLY)
            fd = os.open(log_path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            os.dup2(nul, 0)
            os.dup2(fd, 1)
            os.dup2(fd, 2)
            os.chdir(str(Path.home()))
            os.execve(argv[0], argv, env)
        finally:
            os._exit(127)
    os.waitpid(pid, 0)


def spawn_detached(env):
    """常駐を切り離して起こす。使えた手段の名前（起こせなければ RuntimeError）。"""
    methods = detach_methods(sys.platform, shutil.which, env.get("CLAUDE_WORKSHEET_DETACH"))
    if not methods:
        raise RuntimeError("常駐を起こす手段が無い（CLAUDE_WORKSHEET_DETACH=none か、systemd-run も fork も使えない）")
    os.close(open_log(env))  # 600 で作っておく（systemd-run の道でも、二重 fork の道でも）
    log_path = str(state_dir(env) / "serve.log")
    argv = serve_argv()
    senv = serve_env(env)
    name, exe = methods[0]
    if name == "systemd-run":
        with os.fdopen(open_log(env), "ab") as logf:
            subprocess.Popen(systemd_argv(exe, f"claude-worksheet-serve-{os.getpid()}-{int(time.time())}", argv),
                             stdin=subprocess.DEVNULL, stdout=logf, stderr=subprocess.STDOUT, env=senv,
                             cwd=str(Path.home()), start_new_session=True)
    else:
        double_fork(argv, senv, log_path)
    return name


def retire_old_serve(env, wait=3.0):
    """外に置いた生きているワークシートがあるのに、動いている常駐が取りに行けない前の版（serve.json に caps の pull が
    無い）なら止める（その常駐は外のものも生きていると数えて終わらず、返答を 1 度も取らないため）。止めたら True。"""
    import signal
    info = read_serve(env)
    if not info or "pull" in (info.get("caps") or []) or not relay.same_process(info.get("pid"), info.get("start")):
        return False
    if not any(is_remote(m) for m in live(env)):
        return False
    with contextlib.suppress(OSError):
        os.kill(info["pid"], signal.SIGTERM)
    end = time.monotonic() + wait
    while time.monotonic() < end and relay.same_process(info.get("pid"), info.get("start")):
        time.sleep(0.05)
    log(env, f"retire old serve pid={info.get('pid')} (no pull)")
    return True


def ensure_serve(env, spawn=None, timeout=START_WAIT):
    """常駐の port。動いていなければ起こし、serve.json が出るまで待つ。起こせなければ RuntimeError。"""
    retire_old_serve(env)
    port = running_port(env)
    if port:
        return port
    (spawn or spawn_detached)(env)
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        port = running_port(env)
        if port:
            return port
        time.sleep(0.05)
    raise RuntimeError(f"常駐が起きない（{timeout:.0f} 秒待った。ログ {state_dir(env) / 'serve.log'}）")


# ---- コマンド ------------------------------------------------------------------------

def open_with_show(url, env):
    """claude-show で開く。(開けたか, 説明)。"""
    try:
        r = subprocess.run([str(SHOW), url], capture_output=True, text=True, env=dict(env), timeout=60)
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, f"{type(e).__name__}: {e}"
    text = (r.stdout.strip() or r.stderr.strip()).splitlines()
    return r.returncode == 0, relay.clean(text[-1] if text else f"claude-show の終了コード {r.returncode}", 300)


def check_role(env, role):
    """届け先の役割が受け取れるか。受け取れなければ断る文（足し方の 1 行つき）。"""
    try:
        conf = relay.load_relay_config(env)
    except ValueError as e:
        return f"claude-worksheet: 設定が読めない: {e}"
    if not conf["enabled"]:
        return "claude-worksheet: 受け取りを止めている（relay.enabled が false）。返答を受け取るなら relay.enabled を true にする"
    if not role:
        return "claude-worksheet: 打ったペインの役割が分からない（kitty の外など）。返答は役割の受信箱に届くので、役割のあるペインで打つ"
    if role not in conf["receivers"]:
        return (f"claude-worksheet: 役割 {role} は返答を受け取れない（relay.receivers に無い）。"
                f"受け取るなら設定の relay.receivers に {role} を足す")
    return None


def show(env, file, title=None, expires=DEFAULT_EXPIRES, role=None, opener=None, ensure=None, own_role=None, now=None):
    """手元に置いて開く。(結果の dict か断る文, 終了コード)。0 = 置いた（開けなくても。shown が false）、
    1 = 常駐が起きない、2 = 引数・設定の誤り（置かない）。"""
    role = role if role is not None else (own_role or relay.own_role)(env)
    why = check_role(env, role)
    if why:
        return why, 2
    try:
        sec = parse_expires(expires)
    except ValueError as e:
        return f"claude-worksheet: {e}", 2
    p = Path(file)
    try:
        if not p.is_file():
            return f"claude-worksheet: ファイルが無い: {file}", 2
        if p.stat().st_size > MAX_PAGE_BYTES:
            return f"claude-worksheet: 頁が大きすぎる（{MAX_PAGE_BYTES} バイトまで）: {file}", 2
        data = p.read_bytes()
    except OSError as e:
        return f"claude-worksheet: 読めない: {file}: {e}", 2
    meta = create(env, data, title or page_title(data, p.name), role, sec, now=now, file=str(p.resolve()))
    try:
        port = (ensure or ensure_serve)(env)
    except Exception as e:  # noqa: BLE001 — 開けないワークシートは残さない
        revoke(env, meta["id"])
        return f"claude-worksheet: {e}", 1
    url = url_for(port, meta["id"])
    ok, detail = (opener or open_with_show)(url, env)
    out = {"id": meta["id"], "url": url, "expires_at": meta["expires_at"], "shown": bool(ok)}
    if not ok:
        out["show_error"] = detail
    return out, 0


def list_items(env, ensure=None):
    """生きているワークシートの一覧（今の URL つき）。常駐がいなければ起こす（起こせなければ手元の url は None）。
    外に置いたものは urls（名前ごとの URL）と、その 1 本目を url に。"""
    items = live(env)
    port = running_port(env)
    if items and not port:
        try:
            port = (ensure or ensure_serve)(env)
        except Exception:  # noqa: BLE001
            port = None
    out = []
    for m in items:
        it = {"id": m["id"], "title": m.get("title") or "", "via": m.get("via") or "local",
              "url": url_for(port, m["id"]) if port else None,
              "expires_at": m.get("expires_at"), "replies": m.get("replies", 0), "role": m.get("role")}
        if is_remote(m):
            links = [x for x in (m.get("links") or []) if isinstance(x, dict)]
            it["urls"] = links
            it["url"] = links[0].get("url") if links else None
        out.append(it)
    return out


def refresh_remote_until(env, now=None):
    """remote.until を、残っている外のワークシートのいちばん遅い期限に書き直す（無ければ消す。relay の hook が
    止めたあとまで毎ターン worksheet を読み込まないように）。"""
    p = state_dir(env) / "remote.until"
    with state_lock(env):
        ends = [m["expires"] for m in live(env, now) if is_remote(m)]
        if ends:
            write_bytes_private(p, f"{max(ends):.0f}\n".encode())
        else:
            with contextlib.suppress(FileNotFoundError):
                p.unlink()


def revive(env, now=None, spawn=None):
    """relay の hook から: 外に置いた生きているワークシートがあって常駐がいなければ、起こし直す（待たない）。
    起こしたら True。続けて起こさないよう、起こしたあと REVIVE_GAP 秒は起こさない。"""
    now = time.time() if now is None else now
    if not any(is_remote(m) for m in live(env, now)):
        return False
    retire_old_serve(env)
    if running_port(env):
        return False
    mark = state_dir(env) / "revive.at"
    with contextlib.suppress(OSError):
        if now - mark.stat().st_mtime < REVIVE_GAP:
            return False
    write_bytes_private(mark, f"{now:.0f}\n".encode())
    (spawn or spawn_detached)(env)
    log(env, "revive (relay hook)")
    return True


def main(argv, env):
    import argparse
    ap = argparse.ArgumentParser(prog="claude-worksheet", description="即興の HTML を置いて、返答をセッションの受信箱で受け取る")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("show", help="手元に開く")
    s.add_argument("file")
    s.add_argument("--title")
    s.add_argument("--expires", default=DEFAULT_EXPIRES)
    pu = sub.add_parser("put", help="外に置く（いまはリンクの形 --link だけ）")
    pu.add_argument("file")
    pu.add_argument("--link", action="store_true", help="リンクの形（URL の token で開く。ログインなし）")
    pu.add_argument("--to", nargs="+", metavar="NAME", help="名前ごとに別の URL を出す（返答の送り主に名前が付く）")
    pu.add_argument("--title")
    pu.add_argument("--expires", default=DEFAULT_EXPIRES)
    pu.add_argument("--max-replies", type=int, default=MAX_REPLIES)
    pu.add_argument("--checked", action="store_true", help="置く前の点検で止まったものを、確認したうえで置く")
    dp = sub.add_parser("deploy", help="外の置き場（Cloudflare Worker + D1）を公開する（contrib/worksheet-worker/README.md）")
    dp.add_argument("--host", required=True, help="置き場のホスト名（カスタムドメイン）")
    dp.add_argument("--name", default="claude-worksheet", help="Worker と D1 の名前")
    dp.add_argument("--dry-run", action="store_true", help="書かずに、打つコマンドを出す。Cloudflare の認証があれば、読むだけの調べ（既存のものとぶつからないか）は Cloudflare の API に打つ")
    li = sub.add_parser("list", help="生きているワークシート")
    li.add_argument("--json", action="store_true")
    rv = sub.add_parser("revoke", help="期限の前に止める")
    rv.add_argument("id")
    sub.add_parser("serve", help="常駐（ふつうは show が起こす）")
    a = ap.parse_args(argv)

    if a.cmd == "put":
        import worksheet_remote
        out, rc = worksheet_remote.put(env, a.file, link=a.link, to=a.to, title=a.title, expires=a.expires,
                                       max_replies=a.max_replies, checked=a.checked)
        if rc == 0:
            print(json.dumps(out, ensure_ascii=False))
        else:
            print(out, file=sys.stderr)
        return rc
    if a.cmd == "deploy":
        import worksheet_deploy
        return worksheet_deploy.deploy(env, a.host, name=a.name, dry_run=a.dry_run)
    if a.cmd == "serve":
        return run_serve(env)
    if a.cmd == "show":
        out, rc = show(env, a.file, a.title, a.expires)
        if rc == 0:
            print(json.dumps(out, ensure_ascii=False))
        else:
            print(out, file=sys.stderr)
        return rc
    if a.cmd == "revoke":
        meta = live_meta(env, a.id) if ID_RE.match(a.id or "") else None
        if is_remote(meta):
            import worksheet_remote
            ok, why = worksheet_remote.revoke(env, meta)
            if why:
                print(why, file=sys.stderr)
            if not ok:
                return 1
        elif not revoke(env, a.id):
            print(f"claude-worksheet: {a.id} は無い（期限切れか、止めた）", file=sys.stderr)
            return 1
        print(f"止めた: {a.id}")
        if live(env) and not running_port(env):  # 残りがあれば常駐を起こし直す（PC を起動し直したあとなど）
            with contextlib.suppress(Exception):
                ensure_serve(env)
        return 0
    items = list_items(env)  # list
    if a.json:
        print(json.dumps(items, ensure_ascii=False))
        return 0
    if not items:
        print("生きているワークシートは無い")
        return 0
    for it in items:
        if "urls" in it:
            where = "  ".join(f"{x.get('to') + ': ' if x.get('to') else ''}{x.get('url')}" for x in it["urls"])
        else:
            where = it["url"] or "（常駐が起きない）"
        print(f"{it['id']}  {it['title']}  {where}  期限 {it['expires_at']}  返答 {it['replies']}")
    return 0
