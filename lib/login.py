"""claude-browser login: タブがログイン画面かの判定と、ログイン画面を抜けるまでの待ち（副作用は呼ぶ側が渡す）。

人に頼むのは本人の証明（パスワードの選択・パスキー・MFA）だけにし、タブを探す・「入れた」と伝えるのは AI 側で
済ませるための部品。Chrome とのやりとり（CDP）・窓の配置・台帳の書き込みは bin/claude-browser が持ち、ここは
判定の規則と待ちの手順だけを持つ（単体テストの対象）。

判定の材料（cdp.mjs の login-probe が各タブで数えるもの。入力欄の値・cookie・保存されたパスワードは読まない）:
  pw     見えているパスワード欄の数
  pwNew  そのうち autocomplete に new-password を持つもの（登録・パスワード変更の欄）
  user   見えている、ID・メールらしい入力欄の数（type=email、autocomplete の username / email、name・id に
         user・email・login など。type=search は数えない）
  code   見えている、ワンタイムコードらしい欄の数（autocomplete=one-time-code、name・id に otp・totp・mfa・2fa など）
  visible  document.visibilityState（"visible" なら、その窓で前面のタブ）

線の引き方（上から順に、最初に当たったもの）:
  1. http / https でないタブ（chrome://・about:・file:// など）はログイン画面でない
  2. よく知られた IdP のホスト（DEFAULT_IDP_HOSTS と設定の browser.login_hosts。そのホストかその下のホスト）は、
     欄が無くても（ID を先に聞く画面・アカウントの選択・MFA の画面）ログイン画面
  3. 見えているパスワード欄がちょうど 1 つで、new-password でない → ログイン画面（再認証の画面も含む）。
     2 つ以上、または new-password があれば、登録かパスワード変更の画面とみなしてログイン画面でない
  3b. ワンタイムコードの欄が見えている → ログイン画面（2 段階認証の画面）
  4. パスの区切りのどれかがログインの語（LOGIN_SEGMENTS）で、ID・メールらしい欄が見えている → ログイン画面
     （ID を先に聞く画面。語だけでは決めない: /docs/sso のような説明のページを拾わないため）
  ほかはログイン画面でない（ページの隅の検索欄は type=search か、ID らしい名前を持たないので数えない）。
"""
import ipaddress
import re
from urllib.parse import urlparse

# 既定の IdP のホスト（ログインのためだけに使うホスト。ログインのあと使うページが同じホストにあるものは入れない:
# 入れると、ログイン済みのページもログイン画面と数えてしまう）。手元の IdP は設定の browser.login_hosts で足す
DEFAULT_IDP_HOSTS = (
    "accounts.google.com",
    "login.microsoftonline.com", "login.microsoft.com", "login.live.com",
    "idmsa.apple.com",
    "signin.aws.amazon.com",
    "login.salesforce.com",
)
# 2 段階認証の途中を表すパスの区切り（パスワードのあとのワンタイムコードの画面。wait の中で「まだログイン中」に数える）
MFA_SEGMENTS = frozenset({"two-factor", "two_factor", "2fa", "mfa", "otp", "totp", "verify", "verification",
                          "challenge", "mfa-otp-challenge"})
# パスの区切り 1 つ（小文字、拡張子を除いたもの）がこれなら「ログインの語」
LOGIN_SEGMENTS = frozenset({
    "login", "log-in", "log_in", "signin", "sign-in", "sign_in", "logon", "servicelogin",
    "sso", "saml", "saml2", "oauth", "oauth2", "authorize", "openid-connect", "auth", "session", "sessions",
})

# 待ちの結果（終了コードにそのまま使う。bin/claude-browser の login の説明と docs/browser-login.md も同じ値）
NONE = 0         # ログイン画面でない（はじめから・抜けた）
ERROR = 1        # Chrome は動いているが、CDP でタブを読めない（check の「読めない」と同じ）
FOUND = 4        # check: ログイン画面がある
NOT_RUNNING = 5  # Chrome が動いていない（待っている途中で消えたときも）
TIMEOUT = 6      # 時間切れ（ログイン画面のまま）
CLOSED = 7       # ログイン画面のタブが閉じられた（ログインできたかは分からないので台帳に書かない）
ABORTED = 8      # 呼んだ側が終わった・止められた
LEFT = 9         # ログイン画面から、ログインと関係の無いサイト・空のページ・読めないページへ移った（台帳に書かない）
BUSY = 10        # 同じプロファイルで、すでに login wait が待っている（2 本目は何もしないで終わる）

SKIP = "skip"              # poll の戻り: Chrome は動いているが、この回は読めなかった
DEFAULT_TIMEOUT_MIN = 30   # 既定の時間切れ（分）。claude-waitfor の既定の上限と同じ
POLL_SECONDS = 2.0
CLEAN_POLLS = 2            # ログイン画面でない、が続いたら抜けたとみなす回数（リダイレクトの途中の一瞬を数えない）
# ログイン画面と同じホストでパスに語が残っている間は、欄が見えなくても「まだログイン中」とみなす。その上限の回数:
STICKY_LOGIN_POLLS = 15    # ログインの語（login・auth・session など）: 約 30 秒（ログインのあとのパスにも残るサイトがあるため短く）
STICKY_MFA_POLLS = 150     # 2 段階認証の語（verify・mfa など）: 約 5 分（アプリで承認するプッシュ型は欄が無く、時間がかかる）
FIRST_POLL_TRIES = 3       # 最初の確認で「動いているが読めない」なら、これだけやり直す
GONE_POLLS = 2             # Chrome に届かない、が続いたら消えたとみなす回数


def host_of(url):
    """URL のホスト（小文字）。http / https でなければ None。"""
    try:
        u = urlparse(url or "")
    except ValueError:
        return None
    if u.scheme not in ("http", "https"):
        return None
    return (u.hostname or "").lower() or None


def short_path(url):
    """URL のパス（クエリと # の後ろは除く: OAuth の state・SAMLRequest などの値が入るため）。判定に使う形。"""
    try:
        return urlparse(url or "").path or "/"
    except ValueError:
        return "/"


TOKENISH = re.compile(r"(?=[^/]*[0-9])[A-Za-z0-9_\-.~%+=]{24,}")  # 数字を含むものだけ（長い英単語の区切りは伏せない）


def masked_path(url):
    """表示用のパス: 長いトークンらしい区切り（24 文字以上の英数字など）は … に伏せる（パスワード再設定・
    ログイン用のリンクのトークンを、出力と AI の記録に残さないため）。"""
    return "/".join("…" if TOKENISH.fullmatch(seg) else seg for seg in short_path(url).split("/"))


# 2 段ある国別のドメイン（example.co.jp の co.jp など）。登録できるドメインを、公開の一覧なしで近似するため
SECOND_LEVEL = frozenset({"co", "ac", "ne", "or", "go", "ed", "gr", "lg", "com", "net", "org", "gov", "edu"})


# 間借りのドメイン（その下のホストは、別々の人のサイト）。仲間とみなさない（短い表。網羅はしない）
SHARED_SUFFIXES = ("github.io", "herokuapp.com", "vercel.app", "netlify.app", "pages.dev", "amazonaws.com",
                   "azurewebsites.net", "web.app", "firebaseapp.com", "cloudfront.net", "appspot.com",
                   "glitch.me", "onrender.com", "fly.dev", "workers.dev", "ngrok.io", "ngrok-free.app")


def site_of(host):
    """登録できるドメインの近似（mail.google.com → google.com、a.example.co.jp → example.co.jp）。
    IP アドレスと間借りのドメインの下のホストは丸めない（ホストそのもの。完全一致だけを仲間とする）。"""
    h = (host or "").lower().strip(".").strip("[]")
    try:
        ipaddress.ip_address(h)
        return h
    except ValueError:
        pass
    if any(h == sfx or h.endswith("." + sfx) for sfx in SHARED_SUFFIXES):
        return h
    parts = h.split(".")
    if len(parts) <= 2:
        return ".".join(parts)
    if len(parts[-1]) == 2 and parts[-2] in SECOND_LEVEL:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def normalize_hosts(hosts):
    """設定のホストの一覧をそろえる（小文字、先頭の . と * は外す）。"""
    out = []
    for h in hosts or ():
        h = str(h).strip().lower().lstrip("*").lstrip(".")
        if h and h not in out:
            out.append(h)
    return tuple(out)


def idp_host(host, extra_hosts=()):
    """host が IdP のホスト（またはその下のホスト）なら、当たった名前。そうでなければ None。"""
    if not host:
        return None
    for h in tuple(DEFAULT_IDP_HOSTS) + normalize_hosts(extra_hosts):
        if host == h or host.endswith("." + h):
            return h
    return None


def login_segment(url):
    """パスの区切りのうち、ログインの語に当たった最初のもの（小文字）。無ければ None。"""
    for seg in short_path(url).lower().split("/"):
        seg = re.sub(r"\.[a-z0-9]{1,5}$", "", seg)  # login.php・signin.html
        if seg in LOGIN_SEGMENTS:
            return seg
    return None


def mfa_segment(url):
    """パスの区切りのうち、2 段階認証の語に当たった最初のもの。無ければ None。"""
    for seg in short_path(url).lower().split("/"):
        if seg in MFA_SEGMENTS:
            return seg
    return None


def still_logging_in(result, url, login_hosts):
    """ログイン画面と判定されなくても、ログインの手順の途中とみなすか（wait の中だけ）。ログイン画面と同じホストで、
    パスに 2 段階認証の語が残っていれば "mfa"、ログインの語が残っていれば "login"、どちらでもなければ None。
    上限（STICKY_MFA_POLLS・STICKY_LOGIN_POLLS）は wait が数える: パスワードの「表示」で欄が text になった画面・
    欄の無い 2 段階認証では粘り、ログインのあとのパスにも /auth/ などが残るサイトでも時間切れにしない。"""
    if result.get("host") not in login_hosts:
        return None
    if mfa_segment(url):
        return "mfa"
    if login_segment(url):
        return "login"
    return None


def related(host, login_hosts, origin_hosts, extra_hosts=()):
    """抜けた先のホストが、ログインの続きと言えるか。ログイン画面のホストが IdP（既定の一覧か login_hosts）なら、
    どこでも関係がある（ふつうの SSO は、アプリ → IdP → アプリと戻り、戻る履歴にアプリが残らないことがある）。
    ほかは、ログイン画面のホスト・その登録できるドメインの仲間・頼んだ時点で開いていた元のサイト（タブと、
    ログインのタブの戻る履歴のホスト）とその仲間のどれか。"""
    if not host:
        return False
    if any(idp_host(h, extra_hosts) for h in login_hosts):
        return True
    sites = {site_of(h) for h in list(login_hosts) + list(origin_hosts) if h}
    return host in login_hosts or host in origin_hosts or site_of(host) in sites


def _count(probe, name):
    v = (probe or {}).get(name)
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else 0


def classify(url, probe, extra_hosts=()):
    """(ログイン画面か, 理由)。probe はタブで数えたもの（読めなかったタブは None）。"""
    host = host_of(url)
    if not host:
        return False, "http / https のページでない"
    hit = idp_host(host, extra_hosts)
    if hit:
        return True, f"IdP のホスト（{hit}）"
    pw, pw_new, user = _count(probe, "pw"), _count(probe, "pwNew"), _count(probe, "user")
    if pw_new:
        return False, "新しいパスワードの欄がある（登録・パスワード変更の画面とみなす）"
    if pw == 1:
        return True, "見えているパスワード欄がある"
    if pw >= 2:
        return False, f"パスワード欄が {pw} つある（パスワード変更の画面とみなす）"
    if _count(probe, "code"):
        return True, "ワンタイムコードの欄がある（2 段階認証）"
    seg = login_segment(url)
    if seg and user:
        return True, f"ログインのパス（/{seg}）で、ID・メールの欄がある"
    if seg:
        return False, f"ログインのパス（/{seg}）だが、ID・メール・パスワードの欄が見えない"
    if probe is None:
        return False, "ページを読めなかった"
    return False, "ログインの印が無い"


def describe(page, extra_hosts=()):
    """タブ 1 つの判定の dict（表示と台帳に使う。URL はクエリを除いた形だけ）。"""
    url = page.get("url") or ""
    login, why = classify(url, page.get("probe"), extra_hosts)
    # パスはログイン画面のタブにだけ出す（ほかのタブのパスにトークンなどが入っていても記録に残さない）
    return {"id": page.get("id"), "host": host_of(url), "path": masked_path(url) if login else None,
            "login": login, "reason": why,
            "front": ((page.get("probe") or {}).get("visible") == "visible")}


def scan(pages, extra_hosts=()):
    """全部のタブの判定（並びは受け取った順 = 最近使った順）。"""
    return [dict(describe(p, extra_hosts), index=i) for i, p in enumerate(pages or [])]


def first_login(results):
    return next((r for r in results if r["login"]), None)


def check_line(results, total=None):
    """check の 1 行。"""
    total = len(results) if total is None else total
    hit = first_login(results)
    if hit is None:
        return f"login: none（タブ {total} 個、ログイン画面なし）"
    more = sum(1 for r in results if r["login"]) - 1
    tail = f"、ほかに {more} 個" if more > 0 else ""
    return (f"login: {hit['host']}{hit['path']}（タブ {hit['index'] + 1}/{total}、id {str(hit['id'])[:8]}、"
            f"{hit['reason']}{tail}）")


def wait(poll, show, now, sleep, timeout, parent_alive=lambda: True, extra_hosts=(), interval=POLL_SECONDS,
         say=lambda line: None, history=lambda target_id: []):
    """ログイン画面を抜けるまで待つ。(結果のコード, 台帳に書くホストの一覧) を返す。

    poll() はタブの一覧 [{"id", "url", "probe"}]（Chrome が動いていなければ None、動いているが読めなかった回は
    SKIP。SKIP は数えずに次の回へ。最初の確認だけは FIRST_POLL_TRIES 回やり直し、だめなら ERROR）。
    show(result) は人の前に出して頼む（出せたら True。保護する窓が前面などで出せなければ False で、次の回に呼び直す）。
    history(target_id) はログインのタブの戻る履歴のホスト（頼む時点で 1 回だけ呼ぶ）。
    抜けた判定: 頼んだタブがまだあり、ログイン画面でない、が CLEAN_POLLS 回続いた。台帳に書くのは、ログイン画面の
    ホストと抜けた先のホスト（同じなら 1 つ）。抜けた先がログインと関係の無いサイト（related() でない）・空の
    ページ・読めないページ（ホストが取れない）なら LEFT で、台帳には書かない。頼んだタブが消え、ほかにログイン画面の
    タブも無ければ CLOSED（ログインのポップアップが自分で閉じたのか、人が閉じたのか見分けられないので書かない）。
    """
    pages = poll()
    for _ in range(FIRST_POLL_TRIES - 1):
        if pages is not SKIP:
            break
        sleep(interval)
        pages = poll()
    if pages is SKIP:
        say("error: Chrome は動いているが、CDP でタブを読めない（もう一度呼ぶ。続くなら claude-browser close で止めて"
            " open し直す）")
        return ERROR, []
    if pages is None:
        say("gone: このプロファイルの Chrome が動いていない")
        return NOT_RUNNING, []
    target = first_login(scan(pages, extra_hosts))
    if target is None:
        say(check_line(scan(pages, extra_hosts)))
        return NONE, []
    # 頼んだ時点で開いていた元のサイト（抜けた先が、ログインと関係の無いサイトかを見分けるため。ホストだけ持つ）
    origin = {host_of(p.get("url")) for p in pages} - {None}
    try:
        origin |= {h for h in (history(target["id"]) or []) if isinstance(h, str) and h}
    except Exception:  # noqa: BLE001 — 履歴は手がかりの 1 つ。読めなくても待ちは続ける
        pass
    deadline = now() + timeout
    asked = False
    login_hosts = []
    clean = gone = sticky = 0
    while True:
        if target["host"] not in login_hosts:
            login_hosts.append(target["host"])
        if not parent_alive():  # 頼む前に見る（終わったセッションのために窓を出さない）
            say("aborted: 呼んだ側が終わったので待つのをやめた")
            return ABORTED, []
        if not asked:
            asked = bool(show(target))  # 頼むのは 1 回だけ（同じログインの手順で IdP に移っても頼み直さない）
        if now() >= deadline:
            say(f"timeout: {target['host']} のログイン画面のまま {timeout / 60:g} 分たった")
            return TIMEOUT, []
        sleep(interval)
        pages = poll()
        if pages is None:
            gone += 1
            if gone >= GONE_POLLS:
                say("gone: 待っている途中で Chrome が閉じられた")
                return NOT_RUNNING, []
            continue
        gone = 0
        if pages is SKIP:
            continue
        results = scan(pages, extra_hosts)
        cur = next((r for r in results if r["id"] == target["id"]), None)
        if cur is not None and cur["login"]:
            clean, sticky, target = 0, 0, cur  # 同じタブでログインの手順が進んでいる（IdP に移ったなど）
            continue
        if cur is None:
            other = first_login(results)
            if other is not None:
                clean, sticky, target = 0, 0, other  # ログインが別のタブ（ポップアップなど）に移った
                continue
            say(f"closed: {target['host']} のログイン画面のタブが閉じられた（ログインできたかは分からないので、"
                "台帳には書かない）")
            return CLOSED, []
        url = next((p.get("url") for p in pages if p.get("id") == target["id"]), "")
        sticky += 1
        kind = still_logging_in(cur, url, login_hosts)
        if kind and sticky < (STICKY_MFA_POLLS if kind == "mfa" else STICKY_LOGIN_POLLS):
            clean = 0
            continue
        clean += 1
        if clean >= CLEAN_POLLS:
            if not cur["host"]:
                say(f"left: {target['host']} のログイン画面から、空のページか読めないページ（about:blank・新しいタブ・"
                    "読み込みの失敗など）へ移った（ログインできたかは分からないので、台帳には書かない）")
                return LEFT, []
            if not related(cur["host"], login_hosts, origin, extra_hosts):
                say(f"left: {target['host']} のログイン画面から、関係の無いサイト（{cur['host']}）へ移った"
                    "（ログインできたかは分からないので、台帳には書かない）")
                return LEFT, []
            hosts = list(login_hosts)
            if cur["host"] not in hosts:
                hosts.append(cur["host"])
            say(f"done: {target['host']} のログイン画面を抜けた（いまのタブ: {cur['host']}）")
            return NONE, hosts
