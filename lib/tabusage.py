"""Claude のアカウントごとの使用量: 記録（claude-statusline が書く）と、kitty のタブバーの右に出す文字（kitty/tab_bar.py が読む）。

1 台で 2 つのアカウントに交互にログインして使うとき、どちらに何 % 残っていて、いつ戻るかを、タブバーの右でいつでも見るため。

  A 2d4h 41.2% ┃ B 6d1h 88%

記録（write_accounts。設定 statusline.usage_accounts_file、既定 $XDG_STATE_HOME/claude-kitty/usage-accounts.json）:

    {"version": 4, "current": "<uuid>", "switched_at": 1800000000, "order": ["<uuid>", ...],
     "accounts": {"<uuid>": {"seven_day": 41.2, "seven_day_resets_at": 1800100000, "seven_day_as_of": 1799999990.5,
                            "five_hour": 3, "five_hour_resets_at": 1800010000, "five_hour_as_of": 1799999990.5,
                            "written_at": 1800000000}}}

  - 値の持ち主: いまログインしているアカウント（<CLAUDE_CONFIG_DIR か HOME>/.claude.json の oauthAccount.accountUuid。
    CLAUDE_SECURESTORAGE_CONFIG_DIR があり、そこの .claude.json に正しい accountUuid があれば、そちらを先に読む）。
    動いているセッションは、ほかで /login すると新しいアカウントの資格情報で動くので、どのセッションの rate_limits も
    いまの側の値とみる（ステータス行の入力の JSON にはアカウントの情報が無い）。分からなければ何も書かない。
  - current: そのアカウント（表示の「いまの側」）。switched_at: current が変わったのに気づいた時刻（記録を作ったときは作った時刻）。
  - order: 初めて見た順（設定に名前の無いアカウントの「A」「B」… はこの順。入れ替わらないように残す）。
  - email_local（無いこともある）: {"<uuid>": "<メールアドレスの @ より前>"}。設定 statusline.account_labels に名前の無い
    アカウントを、記号でなく名前で出すため（切り替える前のアカウントのアドレスは、記録に残さないと分からない）。
    残すのは @ より前だけ（最初の @ から後ろ = ドメインは残さない）。氏名・組織は書かない。見分けは accountUuid だけ。
    設定 statusline.account_email_labels が false なら書かず、次に記録を書くときに消す（write_accounts）。
    版は上げない: 足した欄は任意で、前の版の claude-kitty は知らない欄を読まずに残す（valid_doc は欄の有無を見ない。
    update_accounts は前の記録を写して current・order・accounts だけを変える）。
  - 切り替えのあと、まだ応答していない止まったセッションは、前のアカウントの値を送り続ける。守りを 3 つ重ねる:
    (a) 入ってきた窓が、ほかのアカウントの記録にある、まだ戻っていない窓と同じ（戻る時刻の差が SAME_WINDOW_SEC 未満）で、
        % も同じなら採らない（窓だけでは見分けられない: A の 5 時間の窓が尽きて 30 分後に B に移ると、窓が重なる）
    (b) そのセッションが最後に API の応答を受けた時刻（会話の記録 transcript_path の末尾の、最後の応答の行の timestamp。
        last_response_at）が switched_at より前なら採らない（= 切り替えのあと、まだ応答していない。記録が無い・末尾に
        応答が無ければ「分からない」= いちばん弱い値として採る）。ファイルの更新時刻は、応答なしでも進むので使わない
    (c) 同じアカウントの中の合わせ方（merge_account）: いちばん新しく応答したセッションの値が勝つ。各セッションは
        最後の応答のときの値を送り続ける（同じ窓でも % がばらつき、止まったセッションは前の側の窓の値を送る）ので、
        欄ごとに値を出したセッションの応答の時刻（{窓}_as_of。未来は now で切る）を持ち、違う窓はそれより新しいときだけ
        置き換える。ただし、入ってきた窓がほかのアカウントの記録の、まだ戻っていない窓と同じなら置き換えない。
        同じ窓は % の大きい方。戻る時刻を過ぎた値は採らない
  - 限界: 切り替えの直後、最初の応答までは、新しい側は「-」か前の値のまま。止まっているセッションしか無いと更新されない。
    新しい側の % が、ほかのアカウントの記録の同じ窓と同じ値（たとえば両方 100%）になると、% が変わるか窓が戻るまで採らない。
    最後の応答が分からないセッション（末尾 1 MB に応答の行が無い・記録が読めない）の値は、欄が空か過ぎているときに入る
    （前の側の値のこともある。次に応答の時刻の分かる値が来れば置き換わる）。いまの側の欄に違う窓の値が入っていて、
    正しい窓がほかのアカウントの記録の窓と重なる（戻る時刻の差が 1 時間未満）と、欄の窓が戻るまで置き換わらない。

表示（render。kitty/tab_bar.py が描く）:
  - アカウントごとに「ラベル 残り時間 %」（statusline.usage_text と同じ形）。窓は設定 statusline.tabbar_window（既定 7 日）。
  - ラベルは account_labels の名前、無ければ email_local（statusline.account_email_label_width 桁で切り、切ったら「…」）、
    それも無い・ほかのラベルと取り違えうる（同じ @ より前が 2 つ・設定の名前や記号と同じ。大文字小文字は区別しない）なら
    初めて見た順の記号（A・B…）。account_email_labels が false なら email_local を使わない。
  - 並びはラベルの順で固定。いまの側は明るい色（kitty の foreground）でラベルを太字、ほかは「最後に見た値」なので灰（244）。
    設定 statusline.tabbar_current が false なら見分けない（全部を明るい色、太字なし。置き場を分けて同時に何個もの
    アカウントを使う端末では「いまの側」が最後に書いたセッションの側になり、太字があちこちへ移るため）。
  - 設定 statusline.tabbar_accounts が "labeled" なら、account_labels に名前のあるアカウントだけを出す（記録は全部残す）。
  - 戻る時刻を過ぎた窓は、古い % を出さずに「reset」。値がまだ無いアカウントは「-」。
  - % の色は週の使用量と同じ（statusline.usage_color = weekly_thresholds / weekly_colors。ほかの側も同じ色）。
  - アカウントの間（先頭・末尾には出さない）に区切り（設定 statusline.tabbar_separator、既定「 ┃ 」）を
    statusline.tabbar_separator_color（既定 250）で出す。
  - 幅が足りなければ、残り時間を省いた短い形（「A 41%」）、それでも入らなければ何も出さない（タブを優先）。
    幅は区切りも含めて数える。
"""
import json
import math
from collections import Counter
import os
import unicodedata
from datetime import datetime
from pathlib import Path

from config import DEFAULT_STATUSLINE, config_path, load_statusline_config  # noqa: F401 — config_path は kitty/tab_bar.py が使う
from statusline import (SAME_WINDOW_SEC, USAGE_KEEP_SEC, USAGE_WINDOWS, _epoch, _pct, _read_old, log_error, state_file,
                        usage_color, usage_record, usage_text, write_json)

VERSION = 4
ACCOUNTS_NAME = "usage-accounts.json"
SAME_PCT = 0.05       # (a) で「% が同じ」とみる差（写しなら同じ値。小数 1 桁の表示で別の値は別とみる）
RESET_MARK = "reset"   # 戻る時刻を過ぎた（正確な値は次の応答まで分からないので、0% とは書かない）
NONE_MARK = "-"        # まだ値を見ていない
STALE_COLOR = 244      # ほかの側（最後に見た値）の灰。SGR 2（薄く）は描き方しだいで見えないので、色で指す
EMAIL_KEY = "email_local"  # 記録の欄: {uuid: メールアドレスの @ より前}
EMAIL_LOCAL_MAX = 64       # 記録に残す @ より前の長さの上限（RFC 5321 の local-part の上限。超えるものは残さない）
ELLIPSIS = "\u2026"        # 切った名前の末尾
FG = "fg"              # いまの側: kitty の foreground（タブバーの既定の前景 inactive_tab_foreground は暗い背景に溶けるため）


# ---- 記録 ---------------------------------------------------------------------------

def accounts_path(env, conf):
    """usage-accounts.json の場所（書かない設定なら None）。CLAUDE_CONFIG_DIR に関わらず 1 つ（アカウントで分けるので）。"""
    return state_file(env, conf.get("usage_accounts_file", True), ACCOUNTS_NAME)


def claude_json_path(env):
    cd = env.get("CLAUDE_CONFIG_DIR")
    if cd:
        return Path(cd) / ".claude.json"
    return Path(env.get("HOME") or os.path.expanduser("~")) / ".claude.json"


def _valid_uuid(u):
    return isinstance(u, str) and 0 < len(u) <= 64 and all(c in "0123456789abcdefABCDEF-" for c in u)


def email_local(v):
    """メールアドレス v の @ より前（最初の @ まで。前後の空白は除く）。@ が無い・空・長すぎる・制御文字などの
    表示を崩す文字（str.isprintable でない）を含むなら None。ドメインは返さない。"""
    if not isinstance(v, str) or "@" not in v:
        return None
    local = v.partition("@")[0].strip()
    return local if _valid_local(local) else None


def _valid_local(s):
    return isinstance(s, str) and 0 < len(s) <= EMAIL_LOCAL_MAX and "@" not in s and s == s.strip() and s.isprintable()


def _account_in(path):
    """path（.claude.json）の (oauthAccount.accountUuid（小文字）, emailAddress の @ より前)。分からなければ None の組
    （@ より前だけ分からなければ (uuid, None)。例外は投げない）。"""
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None, None
    oa = data.get("oauthAccount") if isinstance(data, dict) else None
    u = oa.get("accountUuid") if isinstance(oa, dict) else None
    if not _valid_uuid(u):
        return None, None
    return u.lower(), email_local(oa.get("emailAddress"))


def _uuid_in(path):
    """path（.claude.json）の oauthAccount.accountUuid（小文字）。分からなければ None（例外は投げない）。"""
    return _account_in(path)[0]


def current_account(env):
    """いまログインしているアカウントの (accountUuid（小文字）, メールアドレスの @ より前)。どちらも、分からなければ None。
    @ より前は accountUuid と同じ .claude.json から読む（ほかのアカウントの名前を付けないため。置き場の選び方は account_uuid）。"""
    sec = env.get("CLAUDE_SECURESTORAGE_CONFIG_DIR")
    if sec:
        got = _account_in(Path(sec) / ".claude.json")
        if got[0]:
            return got
    return _account_in(claude_json_path(env))


def account_uuid(env):
    """いまログインしているアカウントの accountUuid（小文字）。分からなければ None（例外は投げない）。

    CLAUDE_SECURESTORAGE_CONFIG_DIR（公式の文書に無い変数。ログインの置き場だけを CLAUDE_CONFIG_DIR から分ける）が
    あり、そこの .claude.json に正しい accountUuid があれば、それを先に読む。ログインをこの変数で切り替えると、
    CLAUDE_CONFIG_DIR 側の .claude.json の oauthAccount は前のアカウントのまま残る（2026-12-17 に claude 2.1.351 で
    1 往復させて確かめた）ので、そちらを読むと値を別のアカウントの欄に書いてしまう。無ければ今までどおり。
    """
    return current_account(env)[0]


def empty_doc(now):
    return {"version": VERSION, "current": None, "switched_at": int(now), "order": [], "accounts": {}}


def valid_doc(doc):
    """読める形の記録か（古い形・壊れたものは False。版 3 以前は、ほかのアカウントの値が入っていることがある・as_of が無いので捨てる）。"""
    if not (isinstance(doc, dict) and doc.get("version") == VERSION):
        return False
    order, accts = doc.get("order"), doc.get("accounts")
    if not (isinstance(order, list) and all(_valid_uuid(u) for u in order) and len(set(order)) == len(order)):
        return False
    if not (isinstance(accts, dict) and all(_valid_uuid(u) and isinstance(e, dict) for u, e in accts.items())
            and set(accts) <= set(order)):
        return False
    sw = doc.get("switched_at")
    if not (isinstance(sw, (int, float)) and not isinstance(sw, bool)):
        return False
    cur = doc.get("current")
    return cur is None or (_valid_uuid(cur) and cur in order)


def _values(entry):
    return {k: v for k, v in entry.items() if k != "written_at"}


def _as_of(src, key, now):
    """欄の as_of（読めなければ None）。未来の時刻（時計が戻った・手で書いた）は「分からない」とみる: now で切るだけでは、
    どの応答の時刻（<= now）も勝てず、窓が戻るまで欄が固まるため。書くときは m を now で切るので、ふつうは起きない。"""
    v = src.get(f"{key}_as_of")
    ok = isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v <= now
    return v if ok else None


def merge_account(old, rec, now, m=None, others=None):
    """1 つのアカウントの前の値 old と入ってきた値 rec を窓ごとに合わせる（何も無ければ None）。

    m は rec を送ったセッションが最後に API の応答を受けた時刻（last_response_at。分からなければ None。未来は now で切る）。
    各セッションは自分の最後の応答のときの値を送り続けるので、いちばん新しく応答したセッションの値を正しいとみる。
    others は {窓: [ほかのアカウントの記録にある、まだ戻っていない窓の戻る時刻, ...]}。
    欄ごとに、その値を出したセッションの応答の時刻を {窓}_as_of に持つ（7 日と 5 時間で別々）:
      - 欄が空・欄の窓が戻る時刻を過ぎている: 採る
      - 同じ窓（戻る時刻の差が SAME_WINDOW_SEC 未満）: % の大きい方（同じ窓の中では % は減らない）。as_of は新しい方へ進める
      - 違う窓（戻る時刻の分からない窓も、比べられないので違う窓とみる）: m が as_of より新しいときだけ置き換える。
        m の分からない値はいちばん弱い（違う窓では、欄が空か過ぎているときだけ入る）。
        さらに、入ってきた窓がほかのアカウントの記録の、まだ戻っていない窓と同じなら（% は見ない）置き換えない。
        この守りは置き換える道にだけ効かせる（欄が空・過ぎているときに入る道に効かせると、A の 5 時間の窓を使い切って
        30 分後に B に移ったときのように、別々のアカウントの窓が重なったとき B の値が入らなくなる）"""
    if m is not None:
        m = min(m, now)
    others = others or {}
    out = {}
    for key in USAGE_WINDOWS:
        rk, ak = f"{key}_resets_at", f"{key}_as_of"
        cands = []
        for src, at in ((old, _as_of(old, key, now)), (rec, m)):
            pct = _pct(src.get(key))
            if pct is None:
                continue
            reset = _epoch(src.get(rk))
            if reset is not None and not (isinstance(reset, (int, float)) and math.isfinite(reset) and reset >= now):
                continue  # 過ぎた（か読めない）窓
            cands.append((pct, reset, src.get(rk), at))
        if not cands:
            continue
        pick = cands[-1]
        if len(cands) == 2:
            (op, orr, _, oa), (np_, nr, _, na) = cands
            if orr is not None and nr is not None and abs(orr - nr) < SAME_WINDOW_SEC:
                if op > np_:
                    pick = cands[0]
                ats = [x for x in (oa, na) if x is not None]
                pick = pick[:3] + (max(ats) if ats else None,)
            elif na is None or (oa is not None and na <= oa):
                pick = cands[0]  # 前の値を出したセッションのほうが新しく応答している
            elif nr is not None and any(abs(nr - r) < SAME_WINDOW_SEC for r in others.get(key, ())):
                pick = cands[0]  # ほかのアカウントの窓の値とみる
        out[key] = pick[0]
        if pick[2] is not None and pick[1] is not None:
            out[rk] = pick[2]
        if pick[3] is not None:
            out[ak] = pick[3]
    return out or None


def drop_others_windows(rec, doc, uuid, now):
    """rec から、ほかのアカウントの値の写しとみえる窓を除く。何も残らなければ None。

    除くのは、次の 3 つがそろう窓だけ: ほかのアカウントの記録に同じ窓がある（戻る時刻の差が SAME_WINDOW_SEC 未満）／
    その窓の戻る時刻をまだ過ぎていない／% も同じ（差 SAME_PCT 未満。どちらかの % が読めなければ同じとみる）。
    % まで見るのは、A の 5 時間の窓が尽きて 30 分後に B に移ったときのように、別々のアカウントの窓が 1 時間以内で
    重なることが実際にあるため（% が違えば B 自身の値）。戻る時刻の分からない窓は比べられないので残す。"""
    if not rec:
        return rec
    out = dict(rec)
    for key in USAGE_WINDOWS:
        if key not in out:
            continue
        r = _epoch(out.get(f"{key}_resets_at"))
        if not isinstance(r, (int, float)):
            continue
        p = _pct(out.get(key))
        for u, e in doc["accounts"].items():
            if u == uuid or key not in e:
                continue
            er = _epoch(e.get(f"{key}_resets_at"))
            if not (isinstance(er, (int, float)) and abs(r - er) < SAME_WINDOW_SEC and er >= now):
                continue
            ep = _pct(e.get(key))
            if p is None or ep is None or abs(p - ep) < SAME_PCT:
                out.pop(key)
                out.pop(f"{key}_resets_at", None)
                break
    return out or None


def email_locals(doc):
    """記録の email_local のうち、正しい形のもの {uuid: @ より前}（order の順）。欄が無い・壊れていれば {}。
    欄が壊れていても記録全体は捨てない（使用量の値は正しいので）。"""
    got = doc.get(EMAIL_KEY) if isinstance(doc, dict) else None
    if not isinstance(got, dict):
        return {}
    return {u: got[u] for u in doc.get("order", ()) if u in got and _valid_local(got[u])}


def update_accounts(old, current, rec, now, responded_at=None, local=None, email_labels=None):
    """前の記録 old に、いまのアカウント current の値 rec（statusline.usage_record の形か None）を合わせた新しい記録。

    responded_at はこのセッションが最後に API の応答を受けた時刻（last_response_at。分からなければ None = いちばん弱い値
    として採る）。old が壊れている・古い形なら作り直す（switched_at は作った時刻 = 初めて動かしたとき、それより前に
    応答したきりのセッションの値は採らない）。

    local は current のメールアドレスの @ より前（分からなければ None = 前に残したものを使い続ける）。
    email_labels（設定 statusline.account_email_labels）: True = local を残す、False = 残さず、前に残したものも消す、
    None（設定が壊れていて分からない）= 前に残したものはそのまま、新しくは残さない。"""
    doc = json.loads(json.dumps(old)) if valid_doc(old) else empty_doc(now)
    if doc["current"] != current:
        if doc["current"] is not None:
            doc["switched_at"] = int(now)
        doc["current"] = current
    if current not in doc["order"]:
        doc["order"].append(current)
    entry = doc["accounts"].get(current, {})
    stale = responded_at is not None and responded_at < doc["switched_at"]
    rec = None if stale else drop_others_windows(rec, doc, current, now)
    if rec:
        before = _values(entry)
        merged = merge_account(before, rec, now, responded_at, _others_windows(doc, current, now))
        at = entry.get("written_at")
        recent = isinstance(at, (int, float)) and not isinstance(at, bool) and 0 <= now - at < USAGE_KEEP_SEC
        if merged is not None and (merged != before or not recent):
            entry = dict(merged, written_at=int(now))
    doc["accounts"][current] = entry  # 値がまだ無くても「いまの側」として出す（「-」）
    names = {} if email_labels is False else email_locals(doc)
    if email_labels is True and _valid_local(local):
        names[current] = local
    doc.pop(EMAIL_KEY, None)
    if names:  # 1 つも無ければ欄ごと書かない（前の形のまま）
        doc[EMAIL_KEY] = {u: names[u] for u in doc["order"] if u in names}
    return doc


def _others_windows(doc, uuid, now):
    """{窓: [ほかのアカウントの記録にある、まだ戻っていない窓の戻る時刻, ...]}（merge_account の守り）。"""
    out = {}
    for u, e in doc["accounts"].items():
        if u == uuid:
            continue
        for key in USAGE_WINDOWS:
            r = _epoch(e.get(f"{key}_resets_at"))
            if _pct(e.get(key)) is not None and isinstance(r, (int, float)) and math.isfinite(r) and r >= now:
                out.setdefault(key, []).append(r)
    return out


RESPONSE_TAILS = (64 * 1024, 1024 * 1024)  # 最後の応答を探す末尾の大きさ（ふつうは 64 KB で見つかる。大きなツールの結果が
                                           # 後ろに続くときだけ 1 MB まで読む。30 秒ごと × セッションの数なので軽く）


def _is_response(rec):
    """API を呼んで受けた応答の行か（合成の行 = API のエラー・model "<synthetic>"、サブエージェントの行は数えない）。"""
    if not (isinstance(rec, dict) and rec.get("type") == "assistant") or rec.get("isSidechain") or rec.get("isApiErrorMessage"):
        return False
    msg = rec.get("message")
    if not isinstance(msg, dict) or not isinstance(msg.get("usage"), dict):
        return False
    model = msg.get("model")
    return isinstance(model, str) and bool(model) and model != "<synthetic>"


def _timestamp(x):
    """記録の timestamp（"2026-12-12T16:14:38.302Z"）を epoch 秒に。読めなければ None。
    読み方は active.parse_ts と同じ（active は proc・presence を読み込むので、kitty の中で読み込まれるここからは使わない）。"""
    if not isinstance(x, str) or not x:
        return None
    try:
        t = datetime.fromisoformat(x[:-1] + "+00:00" if x.endswith("Z") else x)  # 3.9・3.10 は末尾の Z を読めない
    except ValueError:
        return None
    if t.tzinfo is None:
        return None  # 時差の分からない時刻は使わない
    v = t.timestamp()
    return v if math.isfinite(v) else None


def last_response_at(path, tails=RESPONSE_TAILS):
    """会話の記録（jsonl）で、最後に API の応答を受けた時刻（epoch 秒）。見つからない・読めなければ None。

    ファイルの更新時刻は使わない（入力・hook・連絡の受信・compact でも更新され、応答していないセッションが新しく見える）。
    timestamp の壊れた応答の行は飛ばして、その前の応答を探す。"""
    if not isinstance(path, str) or not path:
        return None
    try:
        with open(os.path.expanduser(path), "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            for tail in tails:
                f.seek(max(0, size - tail))
                lines = f.read().split(b"\n")
                if size > tail:
                    lines = lines[1:]  # 途中から読んだ最初の行は欠けている
                for raw in reversed(lines):
                    if b'"assistant"' not in raw:
                        continue
                    try:
                        rec = json.loads(raw)
                    except ValueError:
                        continue
                    t = _timestamp(rec.get("timestamp")) if _is_response(rec) else None
                    if t is not None:
                        return t
                if size <= tail:
                    break
    except OSError:
        return None
    return None


def _responded_at(data):
    return last_response_at(data.get("transcript_path"))


def write_accounts(data, env, now, conf):
    """usage-accounts.json を更新する。書いたら path、書かなければ None。例外は投げない（errors.log に残す）。"""
    try:
        path = accounts_path(env, conf)
        if path is None:
            return None
        current, local = current_account(env)
        if current is None:
            return None
        old = _read_old(path)
        doc = update_accounts(old, current, usage_record(data), now, _responded_at(data), local,
                              conf.get("account_email_labels", True))
        if doc == old:
            return None
        write_json(path, doc)
        return path
    except Exception as e:  # noqa: BLE001 — 書けなくてもステータス行は変えない
        log_error(env, " ".join(f"usage_accounts_file: {type(e).__name__}: {e}".split()))
        return None


# ---- 表示 ---------------------------------------------------------------------------

def load_conf(env):
    """statusline の設定（壊れていれば既定。タブバーに「設定の誤り」を出す場所は無いので、doctor に任せる）。"""
    try:
        return load_statusline_config(env)
    except ValueError:
        conf = json.loads(json.dumps(DEFAULT_STATUSLINE))
        conf["account_email_labels"] = None  # 止めたつもりの設定かもしれないので、@ より前は出さない（記号）
        return conf


def load_doc(path):
    """記録を読む。無い・壊れている・古い形なら None。"""
    try:
        doc = json.loads(Path(path).read_text())
    except (OSError, ValueError, TypeError):
        return None
    return doc if valid_doc(doc) else None


def default_label(i):
    return chr(ord("A") + i) if i < 26 else f"#{i + 1}"


def configured_labels(doc, account_labels):
    """{uuid: 表示名} のうち、設定（accountUuid の頭 → 名前。大文字小文字を区別しない頭の一致、長く合うものが勝つ）に
    当たるものだけ。"""
    conf = {k.lower(): v for k, v in (account_labels or {}).items()}
    out = {}
    for u in doc["order"]:
        hits = [k for k in conf if u.startswith(k)]
        if hits:
            out[u] = conf[max(hits, key=len)]
    return out


def fit_width(s, width, measure=None):
    """s が width 桁を超えるなら、width - 1 桁に収まるところで切って「…」を付ける（全角は 2 桁）。"""
    measure = measure or text_width
    if measure(s) <= width:
        return s
    out = ""
    for ch in s:
        if measure(out + ch) > width - measure(ELLIPSIS):
            break
        out += ch
    return out + ELLIPSIS


def email_labels(doc, account_labels, width=DEFAULT_STATUSLINE["account_email_label_width"], separator=""):
    """{uuid: 表示名} のうち、設定に名前が無く、記録に @ より前のあるアカウントのもの（width 桁で切る）。
    取り違えを避けるため、次のものは入れない（そのアカウントは記号に戻る）: 切ったあとの名前がほかのアカウントの
    @ より前の名前と同じ・設定の名前と同じ・記号（A・B…、#27…）のどれかと同じ（どれも大文字小文字を区別しない）・
    切ると「…」しか残らない・区切り separator の空白でない文字を含む（アカウントの境目と見間違えるため）。"""
    named = configured_labels(doc, account_labels)
    found = email_locals(doc)
    sep = {ch for ch in separator if not ch.isspace()}
    cand = {u: fit_width(found[u], width) for u in doc["order"]
            if u in found and u not in named and not sep & set(found[u])}
    cand = {u: v for u, v in cand.items() if v != ELLIPSIS}
    seen = Counter(v.casefold() for v in cand.values())
    taken = {v.casefold() for v in named.values()} | {default_label(i).casefold() for i in range(len(doc["order"]))}
    return {u: v for u, v in cand.items() if seen[v.casefold()] == 1 and v.casefold() not in taken}


def labels(doc, account_labels, email=False, width=DEFAULT_STATUSLINE["account_email_label_width"], separator=""):
    """{uuid: 表示名}。設定に名前が無ければ、email が真なら記録の @ より前（email_labels）、それも無ければ初めて見た順に A, B, …"""
    named = configured_labels(doc, account_labels)
    if email:
        named = dict(email_labels(doc, account_labels, width, separator), **named)
    return {u: named.get(u, default_label(i)) for i, u in enumerate(doc["order"])}


def text_width(s):
    """端末の桁数（全角は 2、結合文字は 0）。kitty の中では kitty の wcswidth を渡す。"""
    w = 0
    for ch in s:
        if unicodedata.combining(ch):
            continue
        w += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return w


def items(doc, conf, now):
    """並べる順（ラベル順、同じラベルは初めて見た順）の [{label, current, pct, reset, state}]。
    state: "value"（% がある）/ "reset"（戻る時刻を過ぎた）/ "none"（値が無い）。"""
    window = conf.get("tabbar_window", "seven_day")
    names = labels(doc, conf.get("account_labels"), conf.get("account_email_labels") is True,
                   conf.get("account_email_label_width", DEFAULT_STATUSLINE["account_email_label_width"]),
                   conf.get("tabbar_separator", DEFAULT_STATUSLINE["tabbar_separator"]))
    # labeled: account_labels に名前を付けたアカウントだけ（いまの側でも、名前が無ければ出さない）。記録には全部が残る。
    # @ より前の名前は数えない（ほぼ全部のアカウントに付くので、絞りにならない）
    shown = configured_labels(doc, conf.get("account_labels")) if conf.get("tabbar_accounts") == "labeled" else names
    out = []
    for i, u in enumerate(doc["order"]):
        if u not in doc["accounts"] or u not in shown:
            continue
        e = doc["accounts"][u]
        pct = _pct(e.get(window))
        reset = _epoch(e.get(f"{window}_resets_at"))
        if reset is not None and not isinstance(reset, (int, float)):
            reset = None
        state = "none" if pct is None else "reset" if reset is not None and reset <= now else "value"
        out.append({"label": names[u], "current": u == doc["current"], "pct": pct, "reset": reset, "state": state, "i": i})
    out.sort(key=lambda x: (x["label"], x["i"]))
    return out


def pieces(doc, conf, now, short=False):
    """[(文字, (太字か, 色))] の並び。色は FG（kitty の foreground）か 256 色の番号。"""
    out = []
    sep = conf.get("tabbar_separator", DEFAULT_STATUSLINE["tabbar_separator"])
    sep_style = (False, conf.get("tabbar_separator_color", DEFAULT_STATUSLINE["tabbar_separator_color"]))
    mark = conf.get("tabbar_current", True)  # false: いまの側を見分けない（全部 FG・太字なし。灰は使わない）
    for n, it in enumerate(items(doc, conf, now)):
        if n:
            out.append((sep, sep_style))
        cur = it["current"] if mark else False
        base = FG if cur or not mark else STALE_COLOR
        out.append((it["label"], (cur, base)))
        color = base
        if it["state"] == "value":
            body = f"{int(round(it['pct']))}%" if short else usage_text(it["pct"], it["reset"], now)
            warn = usage_color(it["pct"], conf)
            color = warn if warn is not None else base  # 高い % は、ほかの側でも同じ色（見落とさないことを先に）
        else:
            body = RESET_MARK if it["state"] == "reset" else NONE_MARK
        out.append((" " + body, (False, color)))
    return out


def render(doc, conf, now, avail, width=text_width):
    """幅 avail に入る形の [(文字, (太字か, 色))]。入らない・記録が無ければ []。まず長い形、次に短い形。"""
    if doc is None or avail <= 0:
        return []
    for short in (False, True):
        p = pieces(doc, conf, now, short)
        if p and sum(width(t) for t, _ in p) <= avail:
            return p
    return []


def plain(ps):
    return "".join(t for t, _ in ps)


def sgr(style, fg_sgr="39"):
    """style を SGR の中身に（ESC[ と m を除く。"0" で始めて前の色を持ち越さない）。FG は fg_sgr（kitty では foreground の色）。"""
    bold, color = style
    parts = ["0"] + (["1"] if bold else [])
    if color == FG:
        parts.append(fg_sgr)
    elif isinstance(color, int):
        parts.append(f"38;5;{color}")
    return ";".join(parts)


def as_ansi(ps, fg_sgr="39"):
    return "".join(f"\033[{sgr(st, fg_sgr)}m{t}" for t, st in ps) + ("\033[0m" if ps else "")
