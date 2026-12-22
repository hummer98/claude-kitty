"""claude-mode の中身。ユーザーの活動のモード（active = 起きて作業している／sleep = 寝ている）を 1 つのファイルに持ち、
決めた役割（設定 mode.role。ふつうは統括）のペインでの合図の発言で切り替え、そのモードの指示のファイルを会話に渡す。

統括が合図の言葉を読んで手で切り替えると、会話の要約（compact）や起動し直しのあとにモードを取り違える。ほかの担当も
いまのモードを読めない。仕組みに持たせ、判断の中身（モードごとに何をするか）はプロジェクトの側のファイルに置く
（claude-kitty は指示の本文を持たない。場所を設定 mode.files で受け取るだけ）。

- 状態: $XDG_STATE_HOME/claude-kitty/mode.json（既定 ~/.local/state/claude-kitty/。再起動で消えない）。
  {"mode", "since", "signal"（合図の原文）, "word"（当たった合図の言葉）, "via", "role", "session_id", "window", "reason"}
  無い・読めない・設定が無いときは active。
- 合図（UserPromptSubmit）: mode.role のペインの、人が打った発言だけ。1 行で、前後の空白を除いた頭が合図の言葉で
  始まり、全体が mode.max_chars 字以下のとき（NFKC + casefold で比べる。英字の合図の直後に英数字が続けば語の途中）。
- 色: sleep のとき mode.role のペインの背景を mode.colors.sleep に。ペインの色は claude-state の記録（background・
  idle_background）が正で、claude-state watch と kitty の watcher はその色に塗り直すので、ここでは記録を書き換えてから
  set-colors する。claude-state も記録を書くときに state_background() で同じ色を選ぶ（取り合わない）。
  待受中（waiting）の色だけは sleep でもそのまま（目立たせる唯一の合図なので）。
- どんな失敗でも hook は黙る（呼ぶ側が exit 0）。設定の問題と例外は <runtime_dir>/claude-mode/errors.log に残す。
"""
import fcntl
import json
import os
import re
import time
import unicodedata
from pathlib import Path

TAG = "[claude-mode]"
MODES = ("active", "sleep")
DEFAULT_SLEEP_COLOR = "#2a2438"  # 暗い紫。地の #232627 と、working（青み）・waiting（暖色）・done（緑）のどれとも色相が違う
DEFAULTS = {
    "enabled": True,
    "role": "",
    "signals": {"active": ["おはよう", "作業開始"], "sleep": ["おやすみ", "sleep"]},
    "max_chars": 20,
    "tails": ["ございます", "なさい", "します", "です", "ー"],
    "files": {"active": None, "sleep": None},
    "colors": {"sleep": DEFAULT_SLEEP_COLOR},
    "log": None,
}
FILE_MAX = 9000          # 渡す指示の字数の上限（超えたら頭だけ渡し、全文のパスを添える）
READ_MAX = FILE_MAX * 4  # 読むバイト数の上限（UTF-8 の 1 字は 4 バイトまで）
KITTEN_TIMEOUT = 1.5     # hook は 10 秒の制限時間の中でほかの hook と並ぶので短く
LOCK_TIMEOUT = 1.0
LOG_MAX = 256 * 1024
COLOR = re.compile(r"^#[0-9a-fA-F]{6}$")
ROLE = re.compile(r"^[^\s\x00-\x1f]{1,64}$")


# ---- 設定 ------------------------------------------------------------------

def config_path(env):
    """lib/config.py と同じ場所（hook を決して失敗させないよう、config.py を読み込まずに持つ。promptsuffix と同じ）。"""
    if env.get("CLAUDE_KITTY_CONFIG"):
        return Path(env["CLAUDE_KITTY_CONFIG"])
    base = Path(env["XDG_CONFIG_HOME"]) if env.get("XDG_CONFIG_HOME") else Path.home() / ".config"
    return base / "claude-kitty" / "config.json"


def _words(v):
    if isinstance(v, str):
        v = [v]
    if isinstance(v, list) and v and all(isinstance(x, str) and x.strip() and "\n" not in x for x in v):
        return [x.strip() for x in v]
    return None


def load_config(env, path=None):
    """(設定, 問題のリスト)。壊れた項目は例外にせず、その項目だけ既定に戻す。設定の "on" が偽なら何もしない。"""
    out = json.loads(json.dumps(DEFAULTS))
    problems = []
    path = Path(path) if path else config_path(env)
    section = None
    try:
        data = json.loads(path.read_text())
        section = data.get("mode") if isinstance(data, dict) else None
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as e:
        problems.append(f"設定ファイルを読めない: {path}: {e}")
    if section is None:
        section = {}
    if not isinstance(section, dict):
        problems.append(f"{path} の mode がオブジェクトでない")
        section = {}
    for key in set(section) - set(DEFAULTS):
        problems.append(f"mode.{key} は知らない項目")
    if "enabled" in section:
        if isinstance(section["enabled"], bool):
            out["enabled"] = section["enabled"]
        else:
            problems.append(f"mode.enabled が true / false でない: {section['enabled']!r}")
    if "role" in section:
        v = section["role"]
        if v is None or v == "":
            out["role"] = ""
        elif isinstance(v, str) and ROLE.match(v):
            out["role"] = v
        else:
            problems.append(f"mode.role は空白を含まない役割の名前: {v!r}")
    if "signals" in section:
        v = section["signals"]
        if not isinstance(v, dict):
            problems.append(f"mode.signals がオブジェクトでない: {v!r}")
        else:
            for k, words in v.items():
                if k not in MODES:
                    problems.append(f"mode.signals.{k} は知らないモード（{' / '.join(MODES)}）")
                    continue
                w = _words(words)
                if w is None:
                    problems.append(f"mode.signals.{k} は空でない 1 行の文字列のリスト: {words!r}")
                else:
                    out["signals"][k] = w
    if "tails" in section:
        v = section["tails"]
        if isinstance(v, list) and all(isinstance(x, str) and x.strip() and "\n" not in x for x in v):
            out["tails"] = [x.strip() for x in v]
        else:
            problems.append(f"mode.tails は空でない 1 行の文字列のリスト（空のリストも可）: {v!r}")
    if "max_chars" in section:
        v = section["max_chars"]
        if isinstance(v, int) and not isinstance(v, bool) and 1 <= v <= 200:
            out["max_chars"] = v
        else:
            problems.append(f"mode.max_chars は 1〜200 の整数: {v!r}")
    if "files" in section:
        v = section["files"]
        if not isinstance(v, dict):
            problems.append(f"mode.files がオブジェクトでない: {v!r}")
        else:
            for k, p in v.items():
                if k not in MODES:
                    problems.append(f"mode.files.{k} は知らないモード（{' / '.join(MODES)}）")
                elif p is None or (isinstance(p, str) and p.strip()):
                    out["files"][k] = p
                else:
                    problems.append(f"mode.files.{k} はファイルのパスか null: {p!r}")
    if "colors" in section:
        v = section["colors"]
        if not isinstance(v, dict):
            problems.append(f"mode.colors がオブジェクトでない: {v!r}")
        else:
            for k, c in v.items():
                if k != "sleep":
                    problems.append(f"mode.colors.{k} は知らない項目（sleep だけ）")
                elif isinstance(c, str) and COLOR.match(c):
                    out["colors"]["sleep"] = c.lower()
                else:
                    problems.append(f"mode.colors.sleep は #rrggbb: {c!r}")
    if "log" in section:
        v = section["log"]
        if v is None or (isinstance(v, str) and v.strip()):
            out["log"] = v
        else:
            problems.append(f"mode.log はファイルのパスか null: {v!r}")
    out["on"] = bool(out["enabled"] and out["role"])
    return out, problems


def expand(p, env):
    home = env.get("HOME") or str(Path.home())
    p = p.strip()
    if p == "~" or p.startswith("~/"):
        p = home + p[1:]
    return Path(p)


# ---- 状態 ------------------------------------------------------------------

def state_path(env):
    """$XDG_STATE_HOME/claude-kitty/mode.json（既定 ~/.local/state/claude-kitty/）。どちらも無ければ None。"""
    if env.get("XDG_STATE_HOME"):
        return Path(env["XDG_STATE_HOME"]) / "claude-kitty" / "mode.json"
    if env.get("HOME"):
        return Path(env["HOME"]) / ".local" / "state" / "claude-kitty" / "mode.json"
    return None


def read_state(env):
    """記録（dict）か None（無い・読めない・形が違う）。"""
    p = state_path(env)
    if p is None:
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("mode") not in MODES:
        return None
    return data


def current(env, cfg):
    """いまのモード。設定が無い・無効、記録が無い・読めないときは active。"""
    if not cfg.get("on"):
        return "active"
    rec = read_state(env)
    return rec["mode"] if rec else "active"


def _mkdir_private(d):
    missing = []
    while not d.is_dir():
        missing.append(d)
        if d.parent == d:
            break
        d = d.parent
    for m in reversed(missing):
        try:
            m.mkdir(mode=0o700)
        except FileExistsError:
            if not m.is_dir():
                raise


def write_state(env, rec):
    """一時ファイルに書いてから rename（読む側に書きかけを見せない）。"""
    p = state_path(env)
    if p is None:
        raise OSError("状態の置き場が決まらない（XDG_STATE_HOME も HOME も無い）")
    _mkdir_private(p.parent)
    tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False))
    os.replace(tmp, p)


class _Lock:
    """mode.json の読み書きを 1 つずつにする（取れなくても進む。hook を待たせない）。"""

    def __init__(self, env, timeout=LOCK_TIMEOUT):
        self.env, self.timeout, self.f = env, timeout, None

    def __enter__(self):
        p = state_path(self.env)
        if p is None:
            return False
        try:
            _mkdir_private(p.parent)
            self.f = open(p.with_name(".mode.lock"), "w")
        except OSError:
            return False
        end = time.monotonic() + self.timeout
        while True:
            try:
                fcntl.flock(self.f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return True
            except OSError:
                if time.monotonic() >= end:
                    return False
                time.sleep(0.05)

    def __exit__(self, *exc):
        if self.f:
            self.f.close()


# ---- 合図 ------------------------------------------------------------------

def _norm(s):
    return unicodedata.normalize("NFKC", s).casefold()


def _machine_marks():
    """人が打っていない入力の印（claude-presence と claude-prompt-suffix の見分け方を合わせたもの）。"""
    marks = ["<task-notification", "<cross-session-message", "<agent-message", "<system-reminder", "<teammate-message",
             "<relay-message", "[SYSTEM NOTIFICATION", "[relay-wake ids=", "[claude-kitty disk]"]
    try:
        from presence import MACHINE_MARKS, MACHINE_PREFIXES
        marks += list(MACHINE_PREFIXES) + list(MACHINE_MARKS)
    except Exception:  # noqa: BLE001
        pass
    try:
        from promptsuffix import NOT_TYPED
        marks += list(NOT_TYPED)
    except Exception:  # noqa: BLE001
        pass
    return tuple(dict.fromkeys(marks))


def is_typed(prompt):
    return not any(m in prompt for m in _machine_marks())


# 合図の言葉（と語尾）のあとに残ってよい字: 句読点・記号・空白・絵文字（Unicode の P・S・Z の類）と長音の「ー」。
# 問い（? ？）と、語をつなぐ - _ は除く（「sleep?」「sleep-mode」「sleep_x」は合図でない）。比べるのは NFKC の後
_NOT_TRAILING = set("?-_")


def _only_trailing(rest):
    for c in rest:
        if c == "ー":
            continue
        if c in _NOT_TRAILING or unicodedata.category(c)[0] not in "PSZ":
            return False
    return True


def match_signal(prompt, cfg):
    """合図なら (モード, 当たった合図の言葉, 合図の原文)、そうでなければ None。

    1 行で、前後の空白（全角も）を除いた頭が合図の言葉で始まり、全体が max_chars 字以下で、合図の言葉のあとに残るのが
    「語尾（mode.tails）を 0 個か 1 個」＋「句読点・記号・空白・絵文字だけ（? ？ - _ を除く）」のときだけ。
    頭が一致するだけの短い普通の文（「sleep.md を読んで」「おやすみの間の手順は？」）で切り替えないため。
    英字は大文字・小文字・全角を区別しない（NFKC + casefold）。両方のモードに当たれば、長い合図の言葉の方。
    """
    if not isinstance(prompt, str):
        return None
    s = prompt.strip()
    if not s or "\n" in s or "\r" in s or len(s) > cfg["max_chars"]:
        return None
    if not is_typed(s):
        return None
    n = _norm(s)
    tails = sorted({_norm(t) for t in cfg.get("tails", []) if t.strip()}, key=len, reverse=True)
    best = None
    for mode in MODES:
        for word in cfg["signals"][mode]:
            w = _norm(word.strip())
            if not w or not n.startswith(w):
                continue
            rest = n[len(w):]
            ok = _only_trailing(rest) or any(rest.startswith(t) and _only_trailing(rest[len(t):]) for t in tails)
            if ok and (best is None or len(w) > best[3]):
                best = (mode, word, s, len(w))
    return best[:3] if best else None


# ---- 文 --------------------------------------------------------------------

def clock(t):
    """'2026-11-30 05:10 JST'（手元の時刻と、その時間帯の略称）。"""
    lt = time.localtime(t)
    return f"{time.strftime('%Y-%m-%d %H:%M', lt)} {time.strftime('%Z', lt) or 'local'}"


def instructions(cfg, mode, env):
    """(指示の本文 or None, 断りの文 or None)。"""
    p = cfg["files"].get(mode)
    if not p:
        return None, f"（{mode} の指示のファイルは設定されていない: mode.files.{mode}）"
    path = expand(p, env)
    try:
        if not path.is_file():  # FIFO・フォルダ・デバイスを開いて hook を止めない
            raise OSError("普通のファイルでない")
        with open(path, "rb") as f:
            data = f.read(READ_MAX + 1)  # 全文は読まない（巨大なファイルで hook を止めない）
        cut = len(data) > READ_MAX
        data = data[:READ_MAX]
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as e:
            if not cut or e.start < len(data) - 3:
                raise
            text = data[:e.start].decode("utf-8")  # 切ったところで割れた最後の 1 字だけ落とす
    except (OSError, UnicodeDecodeError):
        return None, f"指示のファイルが読めない: {path}"
    text = text.strip()
    if cut or len(text) > FILE_MAX:
        text = text[:FILE_MAX] + f"\n\n…（長いので頭の {FILE_MAX} 字だけ。全文は {path} を読む）"
    return text, None


def _with_instructions(head, cfg, mode, env):
    body, note = instructions(cfg, mode, env)
    if body is None:
        return f"{head}{note}"
    return f"{head}次の指示に従ってください:\n\n{body}"


def switch_text(cfg, mode, signal, t, env):
    return _with_instructions(f"{TAG} モードが {mode} に切り替わりました（合図「{signal}」、{clock(t)}）。", cfg, mode, env)


def same_text(mode, rec):
    since = f"（{clock(rec['since'])} から）" if rec and isinstance(rec.get("since"), (int, float)) else ""
    return f"{TAG} すでに {mode} です{since}。"


def session_text(cfg, mode, rec, env):
    if rec and isinstance(rec.get("since"), (int, float)):
        how = f"{clock(rec['since'])} から、合図「{rec.get('signal') or '-'}」"
    else:
        how = "記録なし、初期値"
    return _with_instructions(f"{TAG} いまのモードは {mode} です（{how}）。", cfg, mode, env)


# ---- 色 --------------------------------------------------------------------

def pane_background(mode, cfg, state, colors, base):
    """そのモードでの、mode.role のペインの背景。sleep なら sleep 色（待受中だけは待受中の色のまま）。"""
    from state import background_for
    if mode == "sleep" and state != "waiting":
        return cfg["colors"]["sleep"]
    return background_for(state, colors, base)


def state_background(env, role, state, colors, base):
    """claude-state が記録を書くときの背景。mode が sleep で role が mode.role なら sleep 色。何があっても色を返す。"""
    from state import background_for
    normal = background_for(state, colors, base)
    try:
        cfg, _ = load_config(env)
        if not cfg["on"] or role != cfg["role"]:
            return normal
        mode = current(env, cfg)
        return pane_background(mode, cfg, state, colors, base) if mode == "sleep" else normal
    except Exception:  # noqa: BLE001 — 色のために claude-state を止めない
        return normal


def _state_colors(env):
    from state import DEFAULT_BASE, merge_colors
    try:
        from config import load_state_config
        c = load_state_config(env)
        return c["colors"], c["base"]
    except Exception:  # noqa: BLE001 — 壊れた設定は claude-state と同じく既定の色で
        return merge_colors(None), DEFAULT_BASE


def _default_kitten(env):
    from config import kitten_path
    from kstate import Kitten
    path = kitten_path(env)
    return lambda sock: Kitten(path, sock, KITTEN_TIMEOUT)


def paint(env, cfg, own=None, kitten=None):
    """mode.role のペインを、いまのモードの色にする。[(socket, match, 背景, できたか)] を返す。

    モードは渡さず、ペインごとにロックの中で記録（mode.json）を読み直す（切り替えのロックを放したあとに別の切り替えが
    入っても、最後のモードで塗るため）。

    claude-state の記録のある（生きている）ペインは、記録の background・idle_background を書き換えてから塗る
    （watch と kitty の watcher が記録の色に塗り直すため）。記録が無ければ own（hook を呼んだペイン (socket, window id)）か、
    $KITTY_LISTEN_ON の kitty で、印 role が役割の名前とちょうど同じペイン（id で当てる）を塗る。kitty が無い・ペインが
    無いときは何もしない（失敗は黙る）。
    """
    from kstate import all_states, alive, load, save, session_lock, state_dir, state_file
    kitten = kitten or _default_kitten(env)
    colors, base = _state_colors(env)
    role = cfg["role"]
    done, seen = [], set()
    d = state_dir(env)
    entries = all_states(d) if d.is_dir() else []
    for e in sorted(entries, key=lambda e: e.get("updated") or 0, reverse=True):
        sid, wid, sock = e.get("session_id"), e.get("window"), e.get("socket")
        if e.get("role") != role or not isinstance(wid, int) or not isinstance(sock, str) or (sock, wid) in seen:
            continue
        if not alive(e):
            continue
        seen.add((sock, wid))
        try:
            lock = session_lock(d, sid, timeout=LOCK_TIMEOUT)
        except ValueError:
            continue
        with lock as got:
            rec = load(state_file(d, sid)) if got else e
            if not rec or rec.get("role") != role:
                continue
            mode = current(env, cfg)
            bg = pane_background(mode, cfg, rec.get("state"), colors, base)
            if got:
                rec["background"] = bg
                rec["idle_background"] = pane_background(mode, cfg, "idle", colors, base)
                save(state_file(d, sid), rec)
            r = kitten(sock)("set-colors", "--match", f"id:{wid}", f"background={bg}")
            done.append((sock, f"id:{wid}", bg, r is not None))
    if done:
        return done
    bg = pane_background(current(env, cfg), cfg, "idle", colors, base)
    if own and own[0]:
        targets = [(own[0], f"id:{own[1]}")]
    elif env.get("KITTY_LISTEN_ON"):
        sock = env["KITTY_LISTEN_ON"]
        targets = [(sock, f"id:{wid}") for wid in role_windows(kitten(sock), role)]
    else:
        return []
    return [(sock, match, bg, kitten(sock)("set-colors", "--match", match, f"background={bg}") is not None)
            for sock, match in targets]


def role_windows(kit, role):
    """kitty の中で、印（user_vars.role）が role とちょうど同じペインの id。読めなければ空。

    `--match var:role=<役割>` で当てると、kitty は正規表現の部分一致で比べるので、dev が dev-2 にも当たる。括弧などを含む
    名前は検索式としても読めない。ls で比べて id で当てれば、どちらも起きない。"""
    r = kit("ls")
    try:
        data = json.loads(r.stdout)
        return [w["id"] for osw in data for t in osw.get("tabs") or [] for w in t.get("windows") or []
                if (w.get("user_vars") or {}).get("role") == role]
    except (AttributeError, KeyError, TypeError, ValueError):
        return []


# ---- ログの行 ----------------------------------------------------------------

def append_log(cfg, env, mode, t, signal):
    """設定 mode.log のファイルの末尾に `MODE: sleep 2026-11-30 05:10 JST 「合図の原文」` を 1 行。書いたら True。

    フォルダは作らない（書き間違いのパスに勝手にフォルダを作らないため）。"""
    if not cfg.get("log"):
        return False
    p = expand(cfg["log"], env)
    if not p.parent.is_dir():
        return False
    line = f"MODE: {mode} {clock(t)} 「{signal}」\n"
    with open(p, "a+b") as f:
        head = b""
        if f.seek(0, os.SEEK_END) > 0:
            f.seek(-1, os.SEEK_END)
            if f.read(1) != b"\n":
                head = b"\n"
        f.write(head + line.encode("utf-8"))
    return True


# ---- 切り替え ----------------------------------------------------------------

def switch(env, cfg, mode, signal, via, now=None, word=None, session_id=None, window=None, reason=None,
           own=None, kitten=None):
    """モードを切り替える。{"changed", "mode", "text", "notice", "painted", "logged"} を返す。

    すでに同じモードなら状態とログは変えず、短い文だけ（色は当て直す。害が無く、ずれていれば直るため）。"""
    if mode not in MODES:
        raise ValueError(f"モードは {' / '.join(MODES)}: {mode!r}")
    now = time.time() if now is None else now
    with _Lock(env):
        prev = read_state(env)
        prev_mode = prev["mode"] if prev else "active"
        changed = prev_mode != mode
        if changed:
            write_state(env, {"mode": mode, "since": now, "at": clock(now), "signal": signal, "word": word, "via": via,
                              "role": cfg["role"], "session_id": session_id, "window": window, "reason": reason,
                              "from": prev_mode})
    painted = []
    try:
        painted = paint(env, cfg, own=own, kitten=kitten)
    except Exception as e:  # noqa: BLE001 — 色が塗れなくても切り替えは済んでいる
        log_error(env, f"paint: {type(e).__name__}: {e}")
    logged = False
    if changed:
        try:
            logged = append_log(cfg, env, mode, now, signal)
        except OSError as e:
            log_error(env, f"log: {e}")
        text = switch_text(cfg, mode, signal, now, env)
        notice = f"モード: {mode} に切り替え（合図「{signal}」）"
    else:
        text = same_text(mode, prev)
        notice = f"モード: すでに {mode}"
    return {"changed": changed, "mode": mode, "text": text, "notice": notice, "painted": painted, "logged": logged}


# ---- hook --------------------------------------------------------------------

def default_role_of(env, sid):
    """hook を呼んだセッションの役割（claude-state の記録、無ければ kitty のペインの user var。入れ子の claude は None）。
    claude-relay・claude-waits と同じ見分け方。"""
    import relay
    return relay.session_role(env, sid)


def _own_pane(env):
    try:
        wid = int(env.get("KITTY_WINDOW_ID", ""))
    except ValueError:
        return None
    sock = env.get("KITTY_LISTEN_ON")
    return (sock, wid) if sock else None


def _payload(stdin_text, event):
    """hook の入力の dict か None（壊れている・空・別のイベント・サブエージェントの入力）。"""
    try:
        payload = json.loads(stdin_text) if stdin_text and stdin_text.strip() else None
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    if payload.get("hook_event_name", event) != event or payload.get("agent_id"):
        return None  # サブエージェントの入力に hook が呼ばれる版があっても、それはユーザーのセッションではない
    return payload


def _session_start(stdin_text, env, now, role_of, kitten):
    """SessionStart: mode.role のペインには、いまのモードと指示（設定 mode があるときだけ）。全部のセッションに、要約・
    起動し直しのあとの開発の流れの知らせ（dev-workflow のスキルを入れているときだけ。lib/devworkflow.py）。

    両方あれば 1 つの additionalContext にまとめる（hook の stdout に JSON は 1 つだけ）。片方が例外で落ちても、
    もう片方は出す（例外は errors.log に残す）。"""
    texts = []
    cfg, problems = load_config(env)
    if cfg["on"]:
        for p in problems:
            log_error(env, f"設定: {p}")
    payload = _payload(stdin_text, "SessionStart")
    if payload is None:
        return None
    if cfg["on"]:
        try:
            if (role_of or default_role_of)(env, payload.get("session_id")) == cfg["role"]:
                mode = current(env, cfg)
                try:
                    paint(env, cfg, own=_own_pane(env), kitten=kitten)
                except Exception as e:  # noqa: BLE001
                    log_error(env, f"paint: {type(e).__name__}: {e}")
                texts.append(session_text(cfg, mode, read_state(env), env))
        except Exception as e:  # noqa: BLE001 — モードの文が出せなくても、知らせは出す
            log_error(env, f"hook SessionStart: {type(e).__name__}: {e}")
    try:
        import devworkflow
        note = devworkflow.notice(payload.get("source"), env)
        if note:
            texts.append(note)
    except Exception as e:  # noqa: BLE001 — 知らせが出せなくても、モードの文は出す
        log_error(env, f"hook SessionStart dev-workflow: {type(e).__name__}: {e}")
    if not texts:
        return None
    return {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": "\n\n".join(texts)}}


def hook_output(event, stdin_text, env, now=None, role_of=None, kitten=None):
    """hook の stdout に出す JSON（dict）か None。例外は呼ぶ側が捕まえる。"""
    if event not in ("UserPromptSubmit", "SessionStart"):
        return None
    if event == "SessionStart":
        return _session_start(stdin_text, env, now, role_of, kitten)
    cfg, problems = load_config(env)
    if not cfg["on"]:
        return None  # 設定の無い環境（別の端末など）: 何も読まず、何も書かない
    for p in problems:
        log_error(env, f"設定: {p}")
    payload = _payload(stdin_text, event)
    if payload is None:
        return None
    sid = payload.get("session_id")
    role_of = role_of or default_role_of
    hit = match_signal(payload.get("prompt"), cfg)
    if hit is None:
        return None  # 合図でない発言は、役割も調べずに帰る（毎ターン走るので速く）
    if role_of(env, sid) != cfg["role"]:
        return None
    own = _own_pane(env)
    r = switch(env, cfg, hit[0], hit[2], "UserPromptSubmit", now=now, word=hit[1], session_id=sid,
               window=own[1] if own else None, own=own, kitten=kitten)
    return {"systemMessage": r["notice"],
            "hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": r["text"]}}


# ---- 記録 ------------------------------------------------------------------

def log_error(env, message):
    """設定の問題や例外を残す（stdout・stderr には出さない）。直前の行と同じ文なら書かない。"""
    try:
        from rundir import runtime_dir
        d = runtime_dir(env) / "claude-mode"
        d.mkdir(mode=0o700, parents=True, exist_ok=True)
        log = d / "errors.log"
        try:
            size = log.stat().st_size
            with open(log, "rb") as f:
                f.seek(max(0, size - 4096))
                last = f.read().decode("utf-8", "replace").rstrip("\n").rsplit("\n", 1)[-1]
            if last.split(" ", 1)[-1] == message:
                return
            if size > LOG_MAX:
                os.replace(log, d / "errors.log.1")
        except FileNotFoundError:
            pass
        with open(log, "a") as f:
            f.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {message}\n")
    except Exception:  # noqa: BLE001
        pass
