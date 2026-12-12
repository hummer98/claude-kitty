"""Claude のアカウントごとの使用量: 記録（claude-statusline が書く）と、kitty のタブバーの右に出す文字（kitty/tab_bar.py が読む）。

1 台で 2 つのアカウントに交互にログインして使うとき、どちらに何 % 残っていて、いつ戻るかを、タブバーの右でいつでも見るため。

  A 2d4h 41.2%  B 6d1h 88%

記録（write_accounts。設定 statusline.usage_accounts_file、既定 $XDG_STATE_HOME/claude-kitty/usage-accounts.json）:

    {"version": 4, "current": "<uuid>", "switched_at": 1800000000, "order": ["<uuid>", ...],
     "accounts": {"<uuid>": {"seven_day": 41.2, "seven_day_resets_at": 1800100000, "seven_day_as_of": 1799999990.5,
                            "five_hour": 3, "five_hour_resets_at": 1800010000, "five_hour_as_of": 1799999990.5,
                            "written_at": 1800000000}}}

  - 値の持ち主: いまログインしているアカウント（<CLAUDE_CONFIG_DIR か HOME>/.claude.json の oauthAccount.accountUuid）。
    動いているセッションは、ほかで /login すると新しいアカウントの資格情報で動くので、どのセッションの rate_limits も
    いまの側の値とみる（ステータス行の入力の JSON にはアカウントの情報が無い）。分からなければ何も書かない。
  - current: そのアカウント（表示の「いまの側」）。switched_at: current が変わったのに気づいた時刻（記録を作ったときは作った時刻）。
  - order: 初めて見た順（設定に名前の無いアカウントの「A」「B」… はこの順。入れ替わらないように残す）。
  - メールアドレス・氏名は書かない（見分けは accountUuid だけ）。
  - 切り替えのあと、まだ応答していない止まったセッションは、前のアカウントの値を送り続ける。守りを 3 つ重ねる:
    (a) 入ってきた窓が、ほかのアカウントの記録にある、まだ戻っていない窓と同じ（戻る時刻の差が SAME_WINDOW_SEC 未満）で、
        % も同じなら採らない（窓だけでは見分けられない: A の 5 時間の窓が尽きて 30 分後に B に移ると、窓が重なる）
    (b) 会話の記録（transcript_path）の更新時刻が switched_at より前のセッションの値は採らない（記録が無い・stat
        できなければ採る）
    (c) 同じアカウントの中の合わせ方（merge_account）: いちばん新しく応答したセッションの値が勝つ。各セッションは
        最後の応答のときの値を送り続ける（同じ窓でも % がばらつき、止まったセッションは前の側の窓の値を送る）ので、
        欄ごとに値を出したセッションの会話の記録の更新時刻（{窓}_as_of）を持ち、違う窓はそれより新しいときだけ置き換える。
        同じ窓は % の大きい方。戻る時刻を過ぎた値は採らない
  - 限界: 切り替えの直後、最初の応答までは、新しい側は「-」か前の値のまま。止まっているセッションしか無いと更新されない。
    新しい側の % が、ほかのアカウントの記録の同じ窓と同じ値（たとえば両方 100%）になると、% が変わるか窓が戻るまで採らない。
    切り替えのあと、止まっていたセッションに入力した直後（応答の前）は、そのセッションの前の側の値が、いちばん新しい
    ものとして一時的に入る（応答が来れば、そのセッションの本当の値で置き換わる）。

表示（render。kitty/tab_bar.py が描く）:
  - アカウントごとに「ラベル 残り時間 %」（statusline.usage_text と同じ形）。窓は設定 statusline.tabbar_window（既定 7 日）。
  - 並びはラベルの順で固定。いまの側は明るい色（kitty の foreground）でラベルを太字、ほかは「最後に見た値」なので灰（244）。
  - 戻る時刻を過ぎた窓は、古い % を出さずに「reset」。値がまだ無いアカウントは「-」。
  - % の色は週の使用量と同じ（statusline.usage_color = weekly_thresholds / weekly_colors。ほかの側も同じ色）。
  - 幅が足りなければ、残り時間を省いた短い形（「A 41%」）、それでも入らなければ何も出さない（タブを優先）。
"""
import json
import math
import os
import unicodedata
from pathlib import Path

from config import DEFAULT_STATUSLINE, config_path, load_statusline_config  # noqa: F401 — config_path は kitty/tab_bar.py が使う
from statusline import (SAME_WINDOW_SEC, USAGE_KEEP_SEC, USAGE_WINDOWS, _epoch, _pct, _read_old, log_error, state_file,
                        usage_color, usage_record, usage_text, write_json)

VERSION = 4
ACCOUNTS_NAME = "usage-accounts.json"
SAME_PCT = 0.05       # (a) で「% が同じ」とみる差（写しなら同じ値。小数 1 桁の表示で別の値は別とみる）
SEP = "  "
RESET_MARK = "reset"   # 戻る時刻を過ぎた（正確な値は次の応答まで分からないので、0% とは書かない）
NONE_MARK = "-"        # まだ値を見ていない
STALE_COLOR = 244      # ほかの側（最後に見た値）の灰。SGR 2（薄く）は描き方しだいで見えないので、色で指す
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


def account_uuid(env):
    """いまログインしているアカウントの accountUuid（小文字）。分からなければ None（例外は投げない）。"""
    try:
        data = json.loads(claude_json_path(env).read_text())
    except (OSError, ValueError):
        return None
    oa = data.get("oauthAccount") if isinstance(data, dict) else None
    u = oa.get("accountUuid") if isinstance(oa, dict) else None
    return u.lower() if _valid_uuid(u) else None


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


def _as_of(src, key):
    v = src.get(f"{key}_as_of")
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) else None


def merge_account(old, rec, now, m=None):
    """1 つのアカウントの前の値 old と入ってきた値 rec を窓ごとに合わせる（何も無ければ None）。

    m は rec を送ったセッションの会話の記録の更新時刻（= そのセッションが最後に応答した時刻。分からなければ None）。
    各セッションは自分の最後の応答のときの値を送り続けるので、いちばん新しく応答したセッションの値を正しいとみる。
    欄ごとに、その値を出したセッションの更新時刻を {窓}_as_of に持つ（7 日と 5 時間で別々）:
      - 欄が空・欄の窓が戻る時刻を過ぎている: 採る
      - 同じ窓（戻る時刻の差が SAME_WINDOW_SEC 未満）: % の大きい方（同じ窓の中では % は減らない）。as_of は新しい方へ進める
      - 違う窓（戻る時刻の分からない窓も、比べられないので違う窓とみる）: m が as_of より新しいときだけ置き換える。
        m の分からない値はいちばん弱い（違う窓では、欄が空か過ぎているときだけ入る）"""
    out = {}
    for key in USAGE_WINDOWS:
        rk, ak = f"{key}_resets_at", f"{key}_as_of"
        cands = []
        for src, at in ((old, _as_of(old, key)), (rec, m)):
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


def update_accounts(old, current, rec, now, transcript_mtime=None):
    """前の記録 old に、いまのアカウント current の値 rec（statusline.usage_record の形か None）を合わせた新しい記録。

    transcript_mtime はこのセッションの会話の記録の更新時刻（分からなければ None = 採る）。old が壊れている・古い形なら
    作り直す（switched_at は作った時刻 = 初めて動かしたとき、止まっているセッションの値は採らない）。"""
    doc = json.loads(json.dumps(old)) if valid_doc(old) else empty_doc(now)
    if doc["current"] != current:
        if doc["current"] is not None:
            doc["switched_at"] = int(now)
        doc["current"] = current
    if current not in doc["order"]:
        doc["order"].append(current)
    entry = doc["accounts"].get(current, {})
    stale = transcript_mtime is not None and transcript_mtime < doc["switched_at"]
    rec = None if stale else drop_others_windows(rec, doc, current, now)
    if rec:
        before = _values(entry)
        merged = merge_account(before, rec, now, transcript_mtime)
        at = entry.get("written_at")
        recent = isinstance(at, (int, float)) and not isinstance(at, bool) and 0 <= now - at < USAGE_KEEP_SEC
        if merged is not None and (merged != before or not recent):
            entry = dict(merged, written_at=int(now))
    doc["accounts"][current] = entry  # 値がまだ無くても「いまの側」として出す（「-」）
    return doc


def _transcript_mtime(data):
    p = data.get("transcript_path")
    if not isinstance(p, str) or not p:
        return None
    try:
        return os.stat(os.path.expanduser(p)).st_mtime
    except OSError:
        return None


def write_accounts(data, env, now, conf):
    """usage-accounts.json を更新する。書いたら path、書かなければ None。例外は投げない（errors.log に残す）。"""
    try:
        path = accounts_path(env, conf)
        if path is None:
            return None
        current = account_uuid(env)
        if current is None:
            return None
        old = _read_old(path)
        doc = update_accounts(old, current, usage_record(data), now, _transcript_mtime(data))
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
        return json.loads(json.dumps(DEFAULT_STATUSLINE))


def load_doc(path):
    """記録を読む。無い・壊れている・古い形なら None。"""
    try:
        doc = json.loads(Path(path).read_text())
    except (OSError, ValueError, TypeError):
        return None
    return doc if valid_doc(doc) else None


def default_label(i):
    return chr(ord("A") + i) if i < 26 else f"#{i + 1}"


def labels(doc, account_labels):
    """{uuid: 表示名}。設定（accountUuid の頭 → 名前。長く合うものが勝つ）が無ければ、初めて見た順に A, B, …"""
    conf = {k.lower(): v for k, v in (account_labels or {}).items()}
    out = {}
    for i, u in enumerate(doc["order"]):
        hits = [k for k in conf if u.startswith(k)]
        out[u] = conf[max(hits, key=len)] if hits else default_label(i)
    return out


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
    names = labels(doc, conf.get("account_labels"))
    out = []
    for i, u in enumerate(doc["order"]):
        if u not in doc["accounts"]:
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
    """[(文字, (太字か, 色))] の並び。色は FG（kitty の foreground）か 256 色の番号か None（区切りの空白）。"""
    out = []
    for n, it in enumerate(items(doc, conf, now)):
        if n:
            out.append((SEP, (False, None)))
        base = FG if it["current"] else STALE_COLOR
        out.append((it["label"], (it["current"], base)))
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
