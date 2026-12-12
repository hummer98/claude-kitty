"""Claude のアカウントごとの使用量: 記録（claude-statusline が書く）と、kitty のタブバーの右に出す文字（kitty/tab_bar.py が読む）。

1 台で 2 つのアカウントに交互にログインして使うとき、どちらに何 % 残っていて、いつ戻るかを、タブバーの右でいつでも見るため。

  A 2d4h 41.2%  B 6d1h 88%

記録（write_accounts。設定 statusline.accounts_file、既定 $XDG_STATE_HOME/claude-kitty/usage-accounts.json）:
  claude-statusline が動くたびに、いまログインしているアカウント（<CLAUDE_CONFIG_DIR か HOME>/.claude.json の
  oauthAccount.accountUuid。ステータス行の入力の JSON にはアカウントの情報が無い）の rate_limits を、アカウントごとに残す。
  アカウントが分からない（.claude.json が読めない・API キーでの利用など）ときは何も書かない。
  メールアドレス・氏名は書かない（見分けは accountUuid だけ）。

    {"version": 1, "current": "<uuid>", "switched_at": 1800000000, "order": ["<uuid>", ...],
     "accounts": {"<uuid>": {"seven_day": 41.2, "seven_day_resets_at": 1800100000,
                            "five_hour": 3, "five_hour_resets_at": 1800010000, "written_at": 1800000000}}}

  - current: 最後に見た、いまログインしているアカウント。switched_at: current が変わった時刻（初めては null）。
  - order: 初めて見た順（設定に名前の無いアカウントの「A」「B」… はこの順。入れ替わらないように残す）。
  - 窓ごとの合わせ方は usage.json と同じ（statusline.merge_usage）。
  - 切り替えのあと、止まっているセッションは前のアカウントの rate_limits を送り続ける。会話の記録（transcript_path）の
    更新が switched_at より前のセッションの値は、いまのアカウントのものとは限らないので採らない。

表示（render。kitty/tab_bar.py が描く）:
  - アカウントごとに「ラベル 残り時間 %」（statusline.usage_text と同じ形）。窓は設定 statusline.tabbar_window（既定 7 日）。
  - 並びはラベルの順で固定。いまのアカウントはラベルを太字、ほかは「最後に見た値」なので全体を薄く（SGR 2）。
  - 戻る時刻を過ぎた窓は、古い % を出さずに「reset」。値がまだ無いアカウントは「-」。
  - % の色は週の使用量と同じ（statusline.usage_color = weekly_thresholds / weekly_colors）。
  - 幅が足りなければ、残り時間を省いた短い形（「A 41%」）、それでも入らなければ何も出さない（タブを優先）。
"""
import json
import os
import unicodedata
from pathlib import Path

from config import DEFAULT_STATUSLINE, load_statusline_config
from statusline import (USAGE_KEEP_SEC, _epoch, _pct, _read_old, log_error, merge_usage, state_file, usage_color,
                        usage_record, usage_text, write_json)

VERSION = 1
ACCOUNTS_NAME = "usage-accounts.json"
SEP = "  "
RESET_MARK = "reset"   # 戻る時刻を過ぎた（正確な値は次の応答まで分からないので、0% とは書かない）
NONE_MARK = "-"        # まだ値を見ていない


# ---- 記録 ---------------------------------------------------------------------------

def accounts_path(env, conf):
    """usage-accounts.json の場所（書かない設定なら None）。CLAUDE_CONFIG_DIR に関わらず 1 つ（アカウントで分けるので）。"""
    return state_file(env, conf.get("accounts_file", True), ACCOUNTS_NAME)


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


def empty_doc():
    return {"version": VERSION, "current": None, "switched_at": None, "order": [], "accounts": {}}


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
    cur, sw = doc.get("current"), doc.get("switched_at")
    if not (cur is None or (_valid_uuid(cur) and cur in order)):
        return False
    return sw is None or (isinstance(sw, (int, float)) and not isinstance(sw, bool))


def _values(entry):
    return {k: v for k, v in entry.items() if k != "written_at"}


def update_accounts(old, uuid, rec, now, transcript_mtime=None):
    """前の記録 old に、いまのアカウント uuid と入力の値 rec（statusline.usage_record の形か None）を合わせた新しい記録。

    old が壊れていれば作り直す。transcript_mtime はこのセッションの会話の記録の更新時刻（分からなければ None）。"""
    doc = json.loads(json.dumps(old)) if valid_doc(old) else empty_doc()
    if doc["current"] != uuid:
        if doc["current"] is not None:
            doc["switched_at"] = int(now)
        doc["current"] = uuid
    if uuid not in doc["order"]:
        doc["order"].append(uuid)
    entry = doc["accounts"].get(uuid, {})
    sw = doc["switched_at"]
    from_before_switch = sw is not None and transcript_mtime is not None and transcript_mtime < sw
    if rec and not from_before_switch:
        before = _values(entry)
        merged = merge_usage(before, rec, now)
        at = entry.get("written_at")
        recent = isinstance(at, (int, float)) and not isinstance(at, bool) and 0 <= now - at < USAGE_KEEP_SEC
        if merged is not None and (merged != before or not recent):
            entry = dict(merged, written_at=int(now))
    doc["accounts"][uuid] = entry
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
        uuid = account_uuid(env)
        if uuid is None:
            return None
        old = _read_old(path)
        doc = update_accounts(old, uuid, usage_record(data), now, _transcript_mtime(data))
        if doc == old:
            return None
        write_json(path, doc)
        return path
    except Exception as e:  # noqa: BLE001 — 書けなくてもステータス行は変えない
        log_error(env, " ".join(f"accounts_file: {type(e).__name__}: {e}".split()))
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
    """[(文字, SGR)] の並び（SGR は ESC[ と m を除いた中身。"0" で始めて前の色を持ち越さない）。"""
    out = []
    for n, it in enumerate(items(doc, conf, now)):
        if n:
            out.append((SEP, "0"))
        dim = "" if it["current"] else ";2"
        out.append((it["label"], ("0;1" if it["current"] else "0;2")))
        if it["state"] == "value":
            if short:
                body = f"{int(round(it['pct']))}%"
            else:
                body = usage_text(it["pct"], it["reset"], now)
            c = usage_color(it["pct"], conf)
            sgr = "0" + dim + (f";38;5;{c}" if c is not None else "")
        else:
            body = RESET_MARK if it["state"] == "reset" else NONE_MARK
            sgr = "0" + dim
        out.append((" " + body, sgr))
    return out


def render(doc, conf, now, avail, width=text_width):
    """幅 avail に入る形の [(文字, SGR)]。入らない・記録が無ければ []。まず長い形、次に短い形。"""
    if doc is None or avail <= 0:
        return []
    for short in (False, True):
        p = pieces(doc, conf, now, short)
        if p and sum(width(t) for t, _ in p) <= avail:
            return p
    return []


def plain(ps):
    return "".join(t for t, _ in ps)


def as_ansi(ps):
    return "".join(f"\033[{s}m{t}" for t, s in ps) + ("\033[0m" if ps else "")
