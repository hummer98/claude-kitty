"""Claude のアカウントごとの使用量: 記録（claude-statusline が書く）と、kitty のタブバーの右に出す文字（kitty/tab_bar.py が読む）。

1 台で 2 つのアカウントに交互にログインして使うとき、どちらに何 % 残っていて、いつ戻るかを、タブバーの右でいつでも見るため。

  A 2d4h 41.2%  B 6d1h 88%

記録（write_accounts。設定 statusline.usage_accounts_file、既定 $XDG_STATE_HOME/claude-kitty/usage-accounts.json）:

    {"version": 2, "current": "<uuid>", "order": ["<uuid>", ...],
     "accounts": {"<uuid>": {"seven_day": 41.2, "seven_day_resets_at": 1800100000,
                            "five_hour": 3, "five_hour_resets_at": 1800010000, "written_at": 1800000000}}}

  - 値がどのアカウントのものか: そのセッションの会話の記録（transcript_path の jsonl）の最後の
    {"type": "session-owner", "accountUuid": …} の行。Claude Code はこの行を応答のたびに書き、動いている
    セッションは起動したときのアカウントのまま動き続ける（別のセッションで /login しても変わらない）ので、
    .claude.json（最後にログインしたアカウント）より確かである。transcript_path が無い・記録が読めないときだけ
    .claude.json を使う。記録は読めたのに行が見つからない（末尾 1 MB を超える 1 行の向こうなど）ときは、値を書かない。
  - current: .claude.json の accountUuid（最後にログインしたアカウント = 表示の「いまの側」）。読めなければ前の値のまま。
  - order: 初めて見た順（設定に名前の無いアカウントの「A」「B」… はこの順。入れ替わらないように残す）。
  - アカウントがどちらからも分からなければ何も書かない。メールアドレス・氏名は書かない（見分けは accountUuid だけ）。
  - 窓ごとの合わせ方（merge_account）: 戻る時刻を過ぎた値は採らない／同じ窓（戻る時刻の差が SAME_WINDOW_SEC 未満）は
    % の大きい方／違う窓なら入ってきた方（usage.json の「戻る時刻の新しい方」と違い、誤って入った値が居座らない）。
  - .claude.json で持ち主を決めたときだけ、ほかのアカウントの同じ窓の値と同じ % の値は採らない（取り違えの写りを防ぐ）。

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

VERSION = 2
ACCOUNTS_NAME = "usage-accounts.json"
SEP = "  "
RESET_MARK = "reset"   # 戻る時刻を過ぎた（正確な値は次の応答まで分からないので、0% とは書かない）
NONE_MARK = "-"        # まだ値を見ていない
STALE_COLOR = 244      # ほかの側（最後に見た値）の灰。SGR 2（薄く）は描き方しだいで見えないので、色で指す
FG = "fg"              # いまの側: kitty の foreground（タブバーの既定の前景 inactive_tab_foreground は暗い背景に溶けるため）
OWNER_TAILS = (64 * 1024, 1024 * 1024)  # session-owner の行を探す末尾の大きさ（ふつうは最初の 64 KB で見つかる）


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
    """最後にログインしたアカウントの accountUuid（小文字）。分からなければ None（例外は投げない）。"""
    try:
        data = json.loads(claude_json_path(env).read_text())
    except (OSError, ValueError):
        return None
    oa = data.get("oauthAccount") if isinstance(data, dict) else None
    u = oa.get("accountUuid") if isinstance(oa, dict) else None
    return u.lower() if _valid_uuid(u) else None


def read_owner(path, tails=OWNER_TAILS):
    """会話の記録の最後の session-owner。("found", accountUuid の小文字) / ("missing", None)（読めたが行が無い）/
    ("unreadable", None)（transcript_path が無い・読めない）。本文は解かない（session-owner を含む行だけを JSON として読み、
    type を照合する。本文の中に同じ文字があっても、その行の type は違うので取り違えない）。"""
    if not isinstance(path, str) or not path:
        return "unreadable", None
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
                    if b'"session-owner"' not in raw:
                        continue
                    try:
                        rec = json.loads(raw)
                    except ValueError:
                        continue
                    if isinstance(rec, dict) and rec.get("type") == "session-owner" and _valid_uuid(rec.get("accountUuid")):
                        return "found", rec["accountUuid"].lower()
                if size <= tail:
                    break
    except OSError:
        return "unreadable", None
    return "missing", None


def session_owner(path, tails=OWNER_TAILS):
    """会話の記録の最後の session-owner の accountUuid（小文字）。読めない・無ければ None。"""
    return read_owner(path, tails)[1]


def empty_doc():
    return {"version": VERSION, "current": None, "order": [], "accounts": {}}


def valid_doc(doc):
    """読める形の記録か（古い形・壊れたものは False）。"""
    if not (isinstance(doc, dict) and doc.get("version") == VERSION):
        return False
    order, accts = doc.get("order"), doc.get("accounts")
    if not (isinstance(order, list) and all(_valid_uuid(u) for u in order) and len(set(order)) == len(order)):
        return False
    if not (isinstance(accts, dict) and all(_valid_uuid(u) and isinstance(e, dict) for u, e in accts.items())
            and set(accts) <= set(order)):
        return False
    cur = doc.get("current")
    return cur is None or (_valid_uuid(cur) and cur in order)


def _values(entry):
    return {k: v for k, v in entry.items() if k != "written_at"}


def merge_account(old, rec, now):
    """1 つのアカウントの前の値 old と入ってきた値 rec を窓ごとに合わせる（何も無ければ None）。

    statusline.merge_usage と違い、違う窓なら入ってきた方を採る: usage.json はどのアカウントの値も 1 つに混ぜるので
    「戻る時刻の新しい方」で前の窓を退けるが、ここはアカウントごとなので、同じアカウントの値が違う窓を言ってきたら
    そちらが新しい（前の窓の値は、戻る時刻を過ぎて採られない）。誤って入った値も、次の本当の値で置き換わる。"""
    out = {}
    for key in USAGE_WINDOWS:
        rk = f"{key}_resets_at"
        cands = []
        for src in (old, rec):
            pct = _pct(src.get(key))
            if pct is None:
                continue
            reset = _epoch(src.get(rk))
            if reset is not None and not (isinstance(reset, (int, float)) and math.isfinite(reset) and reset >= now):
                continue  # 過ぎた（か読めない）窓
            cands.append((pct, reset, src.get(rk)))
        if not cands:
            continue
        pick = cands[-1]
        if len(cands) == 2:
            (op, orr, _), (np_, nr, _) = cands
            if orr is not None and nr is not None and abs(orr - nr) < SAME_WINDOW_SEC and op > np_:
                pick = cands[0]  # 同じ窓の中では % は減らない
        out[key] = pick[0]
        if pick[2] is not None and pick[1] is not None:
            out[rk] = pick[2]
    return out or None


def drop_copies(rec, doc, uuid):
    """rec から、ほかのアカウントの同じ窓（戻る時刻の差が SAME_WINDOW_SEC 未満）と同じ % の窓を除く（何も残らなければ None）。"""
    if not rec:
        return rec
    out = dict(rec)
    for key in USAGE_WINDOWS:
        if key not in out:
            continue
        r = _epoch(out.get(f"{key}_resets_at"))
        for u, e in doc["accounts"].items():
            if u == uuid or _pct(e.get(key)) != out[key]:
                continue
            er = _epoch(e.get(f"{key}_resets_at"))
            if r is not None and er is not None and isinstance(r, (int, float)) and isinstance(er, (int, float)) \
                    and abs(r - er) < SAME_WINDOW_SEC:
                out.pop(key)
                out.pop(f"{key}_resets_at", None)
                break
    return out or None


def update_accounts(old, owner, current, rec, now, guess=False):
    """前の記録 old に、値の持ち主 owner（session-owner か .claude.json。None なら値は書かない）の値 rec
    （statusline.usage_record の形か None）と、最後にログインしたアカウント current（None なら前のまま）を合わせた新しい記録。
    guess は owner を .claude.json で決めたとき（このときだけ、ほかのアカウントの写りを除く。session-owner で分かった
    値に効かせると、5 時間の窓で両方 0% のときなどに本当の値を捨て続ける）。old が壊れていれば作り直す。"""
    doc = json.loads(json.dumps(old)) if valid_doc(old) else empty_doc()
    for u in (current, owner):
        if u is not None and u not in doc["order"]:
            doc["order"].append(u)
    if current is not None:
        doc["current"] = current
        doc["accounts"].setdefault(current, {})  # 値がまだ無くても「いまの側」として出す（「-」）
    if owner is None:
        return doc
    entry = doc["accounts"].get(owner, {})
    if guess:
        rec = drop_copies(rec, doc, owner)
    if rec:
        before = _values(entry)
        merged = merge_account(before, rec, now)
        at = entry.get("written_at")
        recent = isinstance(at, (int, float)) and not isinstance(at, bool) and 0 <= now - at < USAGE_KEEP_SEC
        if merged is not None and (merged != before or not recent):
            entry = dict(merged, written_at=int(now))
    doc["accounts"][owner] = entry
    return doc


def write_accounts(data, env, now, conf):
    """usage-accounts.json を更新する。書いたら path、書かなければ None。例外は投げない（errors.log に残す）。"""
    try:
        path = accounts_path(env, conf)
        if path is None:
            return None
        current = account_uuid(env)
        status, owner = read_owner(data.get("transcript_path"))
        guess = status == "unreadable"  # 記録が読めて行が無い（1 MB を超える行の向こうなど）ときは、値の持ち主が分からない
        if guess:
            owner = current
        if owner is None and current is None:
            return None
        old = _read_old(path)
        doc = update_accounts(old, owner, current, usage_record(data), now, guess)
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
