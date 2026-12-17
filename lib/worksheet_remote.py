"""claude-worksheet の段 2: 外の置き場（Cloudflare Worker + D1、contrib/worksheet-worker/）に置き、返答を取りに行く。
仕様は docs/worksheet.md の「外に置く・リンクの形（put --link）」と「上限と、断られたとき」。

- `put FILE --link [--to NAME…]` は、置く前の点検（秘密の値らしい文字列・手元のパス・メールアドレス）を通った頁を、
  `PUT /api/worksheets` で置き、名前ごと（無ければ共用の 1 本）の URL（`/w/<token>/`。token は 128 ビット）を出す。
- 常駐（worksheet.run_serve）は、外に置いた生きているワークシートがある間、30 秒ごとに pull_once で
  `GET /api/replies?via=<流れ>&after=<続きの位置>` を取り、relay の receive()（同じ端末の local の道、via claude-worksheet）で
  置いたペインの役割の受信箱に入れる。続きの位置は流れ（link。段 3 で login・owner）ごとに pull.json に残す。
- 受信箱に rate で断られたら、その流れの続きの位置を進めず、次の回に同じ返答から入れる（ほかの流れは止めない）。
- 落ちても同じ返答を 2 回入れない: 入れる前に「入れかけ（inflight）」を書き、入れたら続きの位置を進める。起き直したとき
  入れかけが残っていれば、受信箱（と delivered/）にその返答の印（from_session = worksheet-pull:<流れ>:<seq>）があるかで決める。

設定（リポジトリの外。フォルダ 700・ファイル 600）: $XDG_CONFIG_HOME/claude-kitty/worksheet/（既定 ~/.config/claude-kitty/worksheet/）
  worker.json  {"url": "https://<置き場のホスト>"}（公開の手順 claude-worksheet deploy が書く）
  token        秘密のトークン（1 行。Worker の secret API_TOKEN と同じ値）。値はファイル・出力・ログに書かない
"""
import contextlib
import fcntl
import json
import os
import re
import secrets
import stat
import time
import urllib.error
import urllib.request
from collections import Counter
from pathlib import Path
from urllib.parse import urlencode, urlsplit

import relay
import worksheet as W

MAX_REMOTE_PAGE = 1024 * 1024   # 外に置ける頁は 1 ファイルの HTML、1 MiB まで（Worker も同じ値で断る）
MAX_REPLIES_LIMIT = 10000       # --max-replies の上限（Worker も同じ値で断る）
MAX_TO = 20                     # --to の名前の数（Worker の MAX_LINKS と同じ）
TO_RE = re.compile(r"^[^\x00-\x1f\x7f-\x9f]{1,40}\Z")
TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{32,256}\Z")
STREAMS = ("owner", "login", "link")  # 取りに行く順（本人の返答を先に入れる）。段 2 で置くのは link だけ
PAGE = 100                      # 1 回に取る返答の数（Worker の上限と同じ）
TIMEOUT = 15
USER_AGENT = "claude-worksheet"
LINK_SENDER = "未確認（リンク）"

# 置く前の点検（docs/worksheet.md）。値そのものは出さず、行番号と種類だけを出す
PRECHECK = (
    ("秘密の値らしい文字列（sk-）", re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{20,}")),
    ("秘密の値らしい文字列（ghp_）", re.compile(r"(?<![A-Za-z0-9])ghp_[A-Za-z0-9]{20,}")),
    ("秘密の値らしい文字列（Bearer）", re.compile(r"Bearer\s+[A-Za-z0-9._~+/=-]{20,}")),
    ("秘密の値らしい文字列（github_pat_）", re.compile(r"(?<![A-Za-z0-9])github_pat_[A-Za-z0-9_]{20,}")),
    ("秘密の値らしい文字列（xox?-）", re.compile(r"(?<![A-Za-z0-9])xox[bpas]-[A-Za-z0-9-]{10,}")),
    ("秘密の値らしい文字列（AKIA）", re.compile(r"(?<![A-Za-z0-9])AKIA[0-9A-Z]{16}(?![A-Za-z0-9])")),
    ("秘密の値らしい文字列（glpat-）", re.compile(r"(?<![A-Za-z0-9])glpat-[A-Za-z0-9_-]{20,}")),
    ("秘密鍵", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("手元のパス", re.compile(r"/(?:var/home|home|Users)/")),
    ("メールアドレス", re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")),
)


class RemoteConfigError(Exception):
    """手元の設定（置き場の URL・秘密のトークン）が無い・正しくない。文に値は入れない。"""


class RemoteError(Exception):
    """置き場が断った・届かない。文に秘密のトークンは入れない。"""


# ---- 設定 ---------------------------------------------------------------------------

def conf_dir(env):
    base = Path(env["XDG_CONFIG_HOME"]) if env.get("XDG_CONFIG_HOME") else relay.home(env) / ".config"
    return base / "claude-kitty" / "worksheet"


def _private_file(path):
    """600 で自分のものか（グループ・ほかの人が読めるなら使わない）。"""
    st = path.stat()
    return stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid() and not st.st_mode & 0o077


def url_ok(url):
    """置き場の URL: https（手元の試験だけ http://127.0.0.1・localhost）。パス・クエリは無し。"""
    try:
        u = urlsplit(url)
    except ValueError:
        return False
    if u.path not in ("", "/") or u.query or u.fragment or u.username or u.password or not u.hostname:
        return False
    return u.scheme == "https" or (u.scheme == "http" and u.hostname in ("127.0.0.1", "localhost"))


def load_remote(env):
    """(置き場の URL, 秘密のトークン)。無い・正しくなければ RemoteConfigError（足し方つき。値は入れない）。"""
    d = conf_dir(env)
    hint = "公開の手順（claude-worksheet deploy --host <ホスト>）で作る。docs/worksheet.md"
    try:
        data = json.loads((d / "worker.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise RemoteConfigError(f"置き場の設定が無い（{d / 'worker.json'}）。{hint}")
    except (OSError, ValueError) as e:
        raise RemoteConfigError(f"置き場の設定が読めない（{d / 'worker.json'}）: {type(e).__name__}")
    url = data.get("url") if isinstance(data, dict) else None
    if not isinstance(url, str) or not url_ok(url):
        raise RemoteConfigError(f"{d / 'worker.json'} の url は https://<ホスト> の形")
    tp = d / "token"
    try:
        if not _private_file(tp):
            raise RemoteConfigError(f"秘密のトークンのファイルが 600 でない（chmod 600 {tp}）")
        token = tp.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        raise RemoteConfigError(f"秘密のトークンのファイルが無い（{tp}）。{hint}")
    except OSError as e:
        raise RemoteConfigError(f"秘密のトークンのファイルが読めない（{tp}）: {type(e).__name__}")
    if not TOKEN_RE.match(token):
        raise RemoteConfigError(f"秘密のトークンの形が正しくない（{tp}。英数字と - _ の 32 字以上）")
    return url.rstrip("/"), token


# ---- 置き場に話す -----------------------------------------------------------------------

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """リダイレクトを追わない（urllib は Authorization を付けたまま、別のホストへも追うため。秘密のトークンを渡さない）。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


class ResetCursor(Exception):
    """置き場が「続きの位置が置き場より先」と言った（D1 を作り直した）。続きの位置を 0 に戻す。"""


class Client:
    def __init__(self, url, token, timeout=TIMEOUT):
        self.url = url.rstrip("/")
        self._token = token
        self.timeout = timeout

    @classmethod
    def from_env(cls, env):
        return cls(*load_remote(env))

    def __repr__(self):  # 秘密のトークンを表示に出さない
        return f"Client({self.url!r})"

    def _req(self, method, path, body=None):
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(self.url + path, data=data, method=method)
        req.add_header("Authorization", f"Bearer {self._token}")
        req.add_header("User-Agent", USER_AGENT)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with _OPENER.open(req, timeout=self.timeout) as r:
                raw = r.read()
        except urllib.error.HTTPError as e:
            try:
                msg = json.loads(e.read().decode("utf-8")).get("error")
            except Exception:  # noqa: BLE001
                msg = None
            if e.code == 409 and path.startswith("/api/replies"):
                raise ResetCursor() from None
            if 300 <= e.code < 400:
                raise RemoteError(f"置き場がリダイレクトした（{e.code}。追わない。worker.json の url を確認する）") from None
            if e.code == 404 and path.startswith("/api/"):
                raise RemoteError("置き場が断った（404。秘密のトークンが置き場と違うか、置き場が古い）") from None
            raise RemoteError(f"置き場が断った（{e.code}{'。' + relay.clean(msg, 200) if isinstance(msg, str) else ''}）") from None
        except (urllib.error.URLError, OSError) as e:
            reason = getattr(e, "reason", e)
            raise RemoteError(f"置き場に届かない（{type(reason).__name__}: {relay.clean(str(reason), 200)}）") from None
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise RemoteError("置き場の返事が JSON でない") from None

    def put(self, payload):
        return self._req("PUT", "/api/worksheets", payload)

    def delete(self, wid):
        return self._req("DELETE", f"/api/worksheets/{wid}")

    def replies(self, via, after, limit=PAGE):
        j = self._req("GET", "/api/replies?" + urlencode({"via": via, "after": int(after), "limit": int(limit)}))
        items = j.get("replies") if isinstance(j, dict) else None
        if not isinstance(items, list):
            raise RemoteError("置き場の返事の形が違う（replies が無い）")
        return items, bool(j.get("more"))


# ---- 置く前の点検 -------------------------------------------------------------------------

def precheck(text):
    """[(行番号, 種類)]（行ごとに種類は 1 回）。"""
    out = []
    for i, line in enumerate(text.split("\n"), 1):  # エディタの行番号と合わせる（splitlines は \x0b や U+2028 でも割る）
        for kind, rx in PRECHECK:
            if rx.search(line):
                out.append((i, kind))
    return out


def precheck_message(file, hits):
    lines = [f"claude-worksheet: 置く前の点検で止めた（{file}）。外に出してよいか確認して、置くなら --checked を付ける:"]
    lines += [f"  {'行 ' + str(n) if isinstance(n, int) else n}: {kind}" for n, kind in hits[:50]]
    if len(hits) > 50:
        lines.append(f"  ほか {len(hits) - 50} か所")
    return "\n".join(lines)


# ---- 置く ---------------------------------------------------------------------------------

def link_url(base, token):
    return f"{base}/w/{token}/"


def write_remote_until(env, until):
    """外に置いた生きているワークシートの、いちばん遅い期限（relay の hook が常駐を起こし直すか見る）。"""
    p = W.state_dir(env) / "remote.until"
    with W.state_lock(env):
        try:
            cur = float(p.read_text().strip())
        except (OSError, ValueError):
            cur = 0.0
        W.write_bytes_private(p, f"{max(cur, until):.0f}\n".encode())


def put(env, file, link=False, to=None, title=None, expires=W.DEFAULT_EXPIRES, max_replies=W.MAX_REPLIES, checked=False,
        role=None, client=None, ensure=None, own_role=None, now=None):
    """外に置く（リンクの形）。(結果の dict か断る文, 終了コード)。0 = 置いた、1 = 置き場が断った・届かない、
    2 = 引数・設定の誤り・置く前の点検で止めた（置かない）。"""
    if not link:
        return ("claude-worksheet: put はいまリンクの形（--link）だけ。ログインの形は段 3（初期値があとから変わらないよう、"
                "いまは --link が必須）"), 2
    role = role if role is not None else (own_role or relay.own_role)(env)
    why = W.check_role(env, role)
    if why:
        return why, 2
    try:
        sec = W.parse_expires(expires)
    except ValueError as e:
        return f"claude-worksheet: {e}", 2
    if isinstance(max_replies, bool) or not isinstance(max_replies, int) or not 1 <= max_replies <= MAX_REPLIES_LIMIT:
        return f"claude-worksheet: --max-replies は 1〜{MAX_REPLIES_LIMIT}: {max_replies!r}", 2
    names = [n.strip() for n in (to or [])]
    if len(names) > MAX_TO:
        return f"claude-worksheet: --to は {MAX_TO} 人まで", 2
    for n in names:
        if not TO_RE.match(n):
            return f"claude-worksheet: --to の名前は 1〜40 字（制御文字なし）: {n!r}", 2
    if len(set(names)) != len(names):
        return "claude-worksheet: --to の名前が重なっている", 2
    p = Path(file)
    try:
        if not p.is_file():
            return f"claude-worksheet: ファイルが無い: {file}", 2
        if p.stat().st_size > MAX_REMOTE_PAGE:
            return f"claude-worksheet: 外に置ける頁は {MAX_REMOTE_PAGE} バイトまで（画像は data: で埋めるか https の外の場所を指す）: {file}", 2
        data = p.read_bytes()
    except OSError as e:
        return f"claude-worksheet: 読めない: {file}: {e}", 2
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return f"claude-worksheet: 頁が UTF-8 でない: {file}", 2
    page_title = title or W.page_title(data, p.name)
    if not checked:
        # 題と名前も外に出る（題は info.json、名前は返答の送り主）。行番号の代わりに「題」「--to」と出す
        hits = precheck(text)
        hits += [("題", k) for _n, k in precheck(page_title.replace("\n", " "))]
        hits += [("--to", k) for n in names for _i, k in precheck(n)]
        if hits:
            return precheck_message(file, hits), 2
    try:
        client = client or Client.from_env(env)
        max_bytes = relay.load_relay_config(env)["max_bytes"]
    except (RemoteConfigError, ValueError) as e:
        return f"claude-worksheet: {e}", 2
    now = time.time() if now is None else now
    tokens = [(n, W.new_id()) for n in names] or [(None, W.new_id())]
    links = [{"to": n, "url": link_url(client.url, t)} for n, t in tokens]
    meta = W.create(env, data, page_title, role, sec, now=now, max_replies=max_replies, file=str(p.resolve()),
                    extra={"via": "link", "remote": True, "streams": ["link"], "links": links, "max_bytes": max_bytes})
    payload = {"id": meta["id"], "title": meta["title"], "html": text, "expires": int(meta["expires"]),
               "max_bytes": max_bytes, "max_replies": max_replies, "links": [{"token": t, "name": n} for n, t in tokens]}
    try:
        client.put(payload)
    except RemoteError as e:
        with W.state_lock(env):  # 置けなかったものは手元にも残さない
            W._remove(env, meta["id"])
        # 時間切れなどで、置き場には置けていたかもしれない。消すのを 1 回だけ試す（それ以上は追わず、ログに残す）
        try:
            r = client.delete(meta["id"])
            gone = (r or {}).get("deleted") if isinstance(r, dict) else None
            W.log(env, f"put failed {meta['id']}: 置き場から消した" if gone is not False else
                  f"put failed {meta['id']}: 置き場に無かった（あとから置かれたなら、期限 {meta['expires_at']} で消える）")
        except Exception as e2:  # noqa: BLE001
            W.log(env, f"put failed {meta['id']}: 置き場から消せない（{type(e2).__name__}）。期限 {meta['expires_at']} で消える")
        return f"claude-worksheet: {e}", 1
    write_remote_until(env, meta["expires"])
    W.log(env, f"put {meta['id']} links={len(links)} expires={meta['expires_at']}")  # URL（token）はログに書かない
    out = {"id": meta["id"], "urls": links, "expires_at": meta["expires_at"]}
    try:
        (ensure or W.ensure_serve)(env)  # 返答を取りに行く常駐（起きなくても、次のコマンドや relay の hook が起こし直す）
    except Exception as e:  # noqa: BLE001
        out["serve_error"] = relay.clean(str(e), 300)
    return out, 0


def revoke(env, meta, client=None):
    """外に置いたものを止める: 先に返答を取り切り（取れなくても続ける）、置き場から消し、手元も消す。
    (止めたか, 断る文)。置き場に届かなければ手元は残す（もう一度止められるように）。"""
    wid = meta["id"]
    try:
        client = client or Client.from_env(env)
    except RemoteConfigError as e:
        return False, f"claude-worksheet: {e}"
    try:
        res = pull_once(env, client=client)
    except Exception as e:  # noqa: BLE001
        res = {"error": f"{type(e).__name__}: {e}"}
    try:
        client.delete(wid)
    except RemoteError as e:
        return False, f"claude-worksheet: 置き場から消せない（手元は残した。もう一度 revoke する）: {e}"
    with W.state_lock(env):
        W._remove(env, wid)
    W.log(env, f"revoke {wid} (remote)")
    W.refresh_remote_until(env)
    # 取り切れなかった（rate で止まっていた・置き場に届かなかった）返答は置き場とともに消えた。数をログと知らせに
    left = unpulled_counts(env, [wid]).get(wid)
    if left or (res or {}).get("error"):
        what = f"{left} 件" if left else "数は分からない"
        W.log(env, f"revoke-unpulled {wid} {left or '?'}")
        return True, f"claude-worksheet: 止めた。受信箱に入れきれなかった返答（{what}）は置き場とともに消えた"
    return True, None


# ---- 取りに行く ------------------------------------------------------------------------------

def pull_path(env):
    return W.state_dir(env) / "pull.json"


def read_pull(env):
    data = W.read_json(pull_path(env)) or {}
    cur = data.get("cursors") if isinstance(data.get("cursors"), dict) else {}
    blocked = data.get("blocked") if isinstance(data.get("blocked"), dict) else {}
    return {"cursors": cur, "blocked": blocked}


def write_pull(env, st):
    W.write_json(pull_path(env), st)


@contextlib.contextmanager
def pull_lock(env):
    """取りに行くのを 1 つずつに（常駐の回と revoke の取り切りが同じ返答を 2 回入れないように）。"""
    d = W.state_dir(env)
    relay.mkdir_private(d)
    fd = os.open(d / "pull.lock", os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def pull_key(stream, seq):
    """受信箱の記録に残す印（from_session）。起き直したとき、入れかけの返答が入ったかを見分ける。"""
    return f"worksheet-pull:{stream}:{seq}"


def kind_of(stream):
    """流れ → relay の数える名前の通し方（local.claude-worksheet.<これ>）。"""
    return {"link": "link", "login": "login", "owner": "owner"}[stream]


def already_received(env, stream, seq):
    """その返答の印のある記録が、受信箱か delivered/ にあるか。"""
    key = pull_key(stream, seq)
    suffix = f"-{relay.LOCAL}.{relay.WORKSHEET_VIA}.{kind_of(stream)}.json"
    for top in ("inbox", "delivered"):
        base = relay.state_root(env) / top
        try:
            roles = os.listdir(base)
        except OSError:
            continue
        for r in roles:
            try:
                names = os.listdir(base / r)
            except OSError:
                continue
            for n in names:
                if n.endswith(suffix):
                    rec = W.read_json(base / r / n)
                    if rec and rec.get("from_session") == key:
                        return True
    return False


def sender_of(stream, item, meta, env):
    """(通し方, 送り主, 本人か) か、飛ばす理由（str）。
    置き場の言い分をそのまま信じない: リンクの名前は、手元の meta の links の to にあるもの（名前なしの URL を置いたときだけ
    名前なし）。"""
    if stream == "link":
        name = item.get("name")
        tos = {l.get("to") for l in (meta.get("links") or []) if isinstance(l, dict)}
        if name is not None and not (isinstance(name, str) and TO_RE.match(name)):
            return "送り主の形が違う"
        if name not in tos:
            return "置いたときに無いリンクの名前"
        return ("link", LINK_SENDER, False) if name is None else ("link", f"未確認（リンク: {name}）", False)
    # 段 3（ログインの流れ）が入るまで、owner・login の流れは受け取らない。置き場の言い分だけで「確認済み・本人」に
    # しないため（段 3 では、本人かどうかを手元の worksheet.owner_emails と照らして決める。docs/worksheet.md の段 3）
    return "段 3 まで、ログインの流れ（owner・login）は受け取らない"


def _value_body(value):
    """置き場から来た返答（JSON の文字列）が厳密な JSON で、受信箱の本文にできるか。本文（そのままの文字列）か None。"""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = json.loads(value, parse_constant=W._reject_constant)
        json.dumps(parsed, allow_nan=False)
        value.encode("utf-8")
    except (ValueError, UnicodeEncodeError, RecursionError):
        return None
    return value


def _deliver(env, stream, item, now):
    """1 件を受信箱へ。("ok"|"skip"|"rate"|"halt", 説明)。"""
    wid = item.get("worksheet")
    meta = W.load_meta(env, wid) if isinstance(wid, str) and W.ID_RE.match(wid) else None
    # 期限の過ぎたものも、手元に残っている（片付ける前の）間は入れる。置き場は期限のあとの返答を断るので、
    # ここに来るのは期限の前に送られたもの（期限の直前の返答を、片付ける前の 1 回で取る）
    if not W.is_remote(meta):
        return "skip", "止めたか、片付けた"
    who = sender_of(stream, item, meta, env)
    if isinstance(who, str):
        return "skip", who
    body = _value_body(item.get("value"))
    if body is None:
        return "skip", "本文が厳密な JSON でない"
    via, sender, owner = who
    try:
        limit = relay.load_relay_config(env)["max_bytes"]
    except ValueError as e:
        return "halt", f"受け取る側の設定が読めない: {e}"
    if len(body.encode("utf-8")) > limit:
        return "skip", f"大きすぎる（{limit} バイトまで）"  # 置いたあとで relay.max_bytes を小さくしたとき
    at = item.get("at")
    data = {"body": body, "via": relay.WORKSHEET_VIA, "from_session": pull_key(stream, item["seq"]),
            "at": relay.now_iso(at) if isinstance(at, (int, float)) and not isinstance(at, bool) else None,
            "worksheet": {"id": wid, "title": meta.get("title") or "", "via": via, "sender": sender, "owner": owner}}
    # 受け取った時刻はその場の時刻で（同じ時刻だと受信箱の名前の順が、取った順と食い違う）
    line, rc = relay.receive(env, relay.LOCAL, f"recv {meta.get('role')}", json.dumps(data, ensure_ascii=False).encode("utf-8"),
                             now=max(time.time(), now), local=True)
    if rc == 0:
        with W.state_lock(env):
            m = W.load_meta(env, wid)
            if m is not None:
                m["replies"] = m.get("replies", 0) + 1
                W.write_json(W.ws_dir(env, wid) / "meta.json", m)
        return "ok", None
    reason = line[len("rejected: "):] if line.startswith("rejected: ") else line
    if reason.startswith("多すぎる"):
        return "rate", reason
    if reason.startswith(("大きすぎる", "本文", "ワークシートの欄", "役割")):
        # この返答はいつまでも入らない（役割を relay.receivers から外した、は、そのワークシートだけの問題）。止めずに次へ
        return "skip", reason
    return "halt", reason      # 受け取りを止めている・役割が受け取らない・書けない など（直れば次の回に同じ返答から）


def pull_once(env, client=None, now=None, page=PAGE):
    """外の返答を 1 回取りに行く。{"inserted", "skipped", "blocked": [流れ], "error"}。
    取る流れは、外に置いた生きているワークシートの streams（段 2 は link）。"""
    now = time.time() if now is None else now
    # 片付ける前の期限切れのものも含める（期限の直前に来た返答を、片付ける前の 1 回で取る）
    wanted = {s for m in W.all_metas(env) if W.is_remote(m) for s in (m.get("streams") or ["link"]) if s in STREAMS}
    res = {"inserted": 0, "skipped": 0, "blocked": [], "error": None}
    if not wanted:
        return res
    try:
        client = client or Client.from_env(env)
    except RemoteConfigError as e:
        res["error"] = str(e)
        return res
    dropped = Counter()
    with pull_lock(env):
        st = read_pull(env)
        try:
            for stream in (s for s in STREAMS if s in wanted):
                cur = st["cursors"].get(stream)
                cur = cur if isinstance(cur, dict) and isinstance(cur.get("after"), int) else {"after": 0}
                st["cursors"][stream] = cur
                inflight = cur.pop("inflight", None)
                if isinstance(inflight, int) and inflight > cur["after"] and already_received(env, stream, inflight):
                    cur["after"] = inflight  # 入れたあと続きを書く前に落ちていた。同じ返答を 2 回入れない
                write_pull(env, st)
                st["blocked"].pop(stream, None)
                halted = False
                while True:
                    before = cur["after"]
                    try:
                        items, more = client.replies(stream, before, page)
                    except ResetCursor:
                        if before == 0:
                            raise RemoteError("置き場が続きの位置 0 を断った") from None
                        # 置き場の D1 が新しくなった（seq が振り直された）。古い位置のままだと、新しい返答を取らずに消させる
                        W.log(env, f"pull reset {stream} after={before}")
                        cur["after"] = 0
                        write_pull(env, st)
                        continue
                    stop = False
                    for i, it in enumerate(items):
                        seq = it.get("seq") if isinstance(it, dict) else None
                        if isinstance(seq, bool) or not isinstance(seq, int) or seq <= cur["after"]:
                            continue  # 置き場の返事が順でない・前のもの（取り直しで重ねない）
                        cur["inflight"] = seq
                        write_pull(env, st)
                        what, why = _deliver(env, stream, it, now)
                        cur.pop("inflight", None)
                        if what == "ok":
                            cur["after"] = seq
                            res["inserted"] += 1
                        elif what == "skip":
                            cur["after"] = seq
                            res["skipped"] += 1
                            dropped[(it.get("worksheet") if isinstance(it.get("worksheet"), str) else "?", why)] += 1
                        else:
                            # 続きの位置を進めない（次の回に同じ返答から）。期限で消えたとき数を残せるよう、残りをワークシートごとに
                            rest = Counter(x.get("worksheet") for x in items[i:] if isinstance(x, dict) and isinstance(x.get("worksheet"), str))
                            st["blocked"][stream] = {w: f"{n}+" if more else n for w, n in rest.items()}
                            res["blocked"].append(stream)
                            stop = True
                            halted = what == "halt"
                            if halted:
                                res["error"] = f"受信箱に入れられない: {why}"
                        write_pull(env, st)
                        if stop:
                            break
                    if stop or not more or not items or cur["after"] == before:
                        break  # 進まない返事（前のものだけ）で同じ問い合わせを繰り返さない
                if halted:
                    break  # 受け取る側の設定の問題は、どの流れでも同じ。次の回に
        except RemoteError as e:
            res["error"] = str(e)
        finally:
            write_pull(env, st)
    for (wid, why), n in sorted(dropped.items()):
        W.log(env, f"pull dropped {wid} {n}: {why}")
    return res


def unpulled_counts(env, gone):
    """期限で消えた ID のうち、受信箱に入れられずに残っていた返答の数（rate で止まっていた流れの残り）。{ID: 数}。"""
    st = read_pull(env)
    out = {}
    for _stream, per in st["blocked"].items():
        if isinstance(per, dict):
            for wid in gone:
                if wid in per:
                    out[wid] = per[wid]
    return out


# ---- 秘密のトークン ----------------------------------------------------------------------------

def new_api_token():
    return secrets.token_urlsafe(32)
