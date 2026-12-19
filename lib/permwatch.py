"""許可の待ちの知らせ（claude-state watch の中で動く。設定は config.json の permission_watch、既定は切）。

Claude Code の許可の確認（PermissionRequest・Notification の permission_prompt）がペインに出たまま、誰も気づかずに
長く止まることがある（サブエージェントのツールの確認が親のペインに出ていた、など）。claude-state の記録の許可の待ち
（waits の kind が permission）が minutes 分続いたセッションを、統括（waits.master_role）の受信箱に 1 回知らせる。

- 見るもの: 生きているセッションの記録の、kind が permission の待ち（perm:*・permnote:*。サブエージェントのものも）。
  記録は読むだけで、書かない。
- 同じ待ち: (session_id, 待ちの鍵, at) の組。知らせた印は、この組の sha1 だけを runtime_dir の state.json に置く
  （送る前に書く。書けなければ動いている間だけ覚える）。組が 2 回続けて記録から消えたら印も消す（新しい待ちは
  at が違うので、また鳴る。1 回だけ見えなかったときは残し、同じ待ちで鳴らし直さない）。
- 経過の起点: 待ち始め（at）と、そのペインにフォーカスが入った・出た最後の時刻（statewatch の Watch が知らせる）の遅い方。
  人がそのペインに触れたら時計を巻き戻すだけで、鳴らすのをやめはしない（見たのに答えずに離れた待ちを取りこぼさないため）。
  kitty の外の記録（window が無い）は at だけ。
- 送り先: 待ちの役割のいたタブの統括（名簿の leads。lib/waits.py の lead_for と同じ決め方）。表に無い・その統括が
  relay.receivers に無い・いま動いていないときは waits.master_role。届け先ごとに 1 通にまとめる。
- 外すもの: 統括（waits.master_role）の役割の記録の待ち（統括が自分で見ている）。タブの統括自身の待ちは外さず、
  waits.master_role へ回す（今までどおり）。
- 送り方: relay の受け口（relay.receive の local、via "claude-state"）。受信箱に置いて会話に渡すので、統括が
  relay.receivers に入っている必要がある。送れなければ理由ごとに 1 回だけ errors.log に残し、送り直さない。
- 本文・ログ・印のファイルに、コマンドの本文・ツールの入力・待ちの鍵を出さない（秘密が混じりうる）。

記録の読み方・時計・送り先は差し替えられる（テストでは偽物）。
"""
import hashlib
import json
import os
import time
from pathlib import Path

from rundir import runtime_dir

VIA = "claude-state"
MISSING_CHECKS = 2  # 印の待ちがこの回数の見回りで続けて見えなければ、解消したとして印を消す
CHECK_EVERY = 5.0  # 見回りの間隔（秒。分の単位で数えるので、色の見張りの毎秒より粗くてよい）


def state_path(env):
    return runtime_dir(env) / "claude-perm-watch" / "state.json"


def mark_of(sid, key, at):
    """同じ待ちの印（(session_id, 待ちの鍵, at) の sha1）。鍵そのものはファイルに出さない。"""
    return hashlib.sha1(json.dumps([sid, key, at]).encode()).hexdigest()


def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def perm_waits(entries, alive_fn):
    """[{"mark", "sid", "role", "window", "socket", "agent", "tool", "at"}]。生きている記録の、kind が permission の待ち。"""
    out = []
    for e in entries:
        sid = e.get("session_id")
        waits = e.get("waits")
        if not isinstance(sid, str) or not isinstance(waits, dict) or not waits:
            continue
        if not any(isinstance(w, dict) and w.get("kind") == "permission" for w in waits.values()):
            continue
        if not alive_fn(e):
            continue
        role = e.get("role") if isinstance(e.get("role"), str) and e.get("role") else None
        wid = e.get("window") if isinstance(e.get("window"), int) and not isinstance(e.get("window"), bool) else None
        sock = e.get("socket") if isinstance(e.get("socket"), str) else None
        for k, w in waits.items():
            if not isinstance(w, dict) or w.get("kind") != "permission" or not _num(w.get("at")):
                continue
            tool = w.get("tool") if isinstance(w.get("tool"), str) and w.get("tool") else None
            out.append({"mark": mark_of(sid, k, w["at"]), "sid": sid, "role": role, "window": wid, "socket": sock,
                        "agent": bool(w.get("agent")), "tool": tool, "at": float(w["at"])})
    return out


def started_text(at):
    t = time.localtime(at)
    return f"{t.tm_mon}/{t.tm_mday} {t.tm_hour:02d}:{t.tm_min:02d}"


def who_text(w):
    if w["role"]:
        return f"役割 {w['role']}"
    if w["window"] is not None:
        return f"役割不明（kitty のペイン {w['window']}）"
    return f"役割不明（セッション {w['sid'][:8]}）"


def line_of(w, minutes):
    tool = f"ツール {w['tool']}" if w["tool"] else "ツール不明"
    sub = "（サブエージェントの待ち）" if w["agent"] else ""
    who = who_text(w)
    sep = " " if who[-1].isascii() else ""  # 「役割 dev-a のツール」「役割不明（…）のツール」
    return (f"許可の確認が {minutes:g} 分以上、答えられていない: {who}{sep}の{tool}{sub}、"
            f"待ち始め {started_text(w['at'])}")


def clip_lines(text, limit):
    """1 件 1 行の本文を、UTF-8 で limit バイトに収める（relay.max_bytes を超えて受信箱に断られないように）。
    行の途中では切らず、入らなかった行の数を末尾の「ほか N 件」で示す。1 行も入らなければ「ほか N 件」だけ。"""
    if len(text.encode("utf-8")) <= limit:
        return text
    lines = text.split("\n")
    for keep in range(len(lines) - 1, -1, -1):
        out = "\n".join(lines[:keep] + [f"（ほか {len(lines) - keep} 件。長いので省いた）"])
        if len(out.encode("utf-8")) <= limit:
            return out
    return out.encode("utf-8")[:max(0, limit)].decode("utf-8", "ignore")  # 要約の行も入らないほど小さい上限


def relay_send(env, master, text):
    """統括の受信箱へ（relay.receive の local）。(届いたか, 理由)。受け取りが断ると分かっていれば receive を呼ばない。"""
    import relay
    from config import load_relay_config
    try:
        rconf = load_relay_config(env)
    except ValueError as e:
        return False, f"relay の設定が読めない: {e}"
    if not rconf["enabled"]:
        return False, "relay.enabled が false（受け取りを止めている）"
    if master not in rconf["receivers"]:
        return False, f"統括 {master} が relay.receivers に無い（受け取らない）"
    text = clip_lines(text, rconf["max_bytes"])
    data = json.dumps({"body": text, "via": VIA}, ensure_ascii=False).encode("utf-8")
    line, rc = relay.receive(env, relay.LOCAL, f"recv {master}", data, local=True)
    return rc == 0, line


class PermWatch:
    """check(now) ごとに、minutes 分続いた許可の待ちを統括へ 1 回知らせる。touch は statewatch の Watch から呼ばれる。"""

    def __init__(self, env, conf, master, master_error=None, read=None, alive=None, send=None, log=None,
                 state_file=None, route=None):
        from kstate import all_states, alive as kalive, state_dir
        self.env, self.conf = env, conf
        self.master, self.master_error = master, master_error
        self.read = read or (lambda: all_states(state_dir(env)))
        self.alive = alive or kalive
        self.send = send or (lambda role, text: relay_send(env, role, text))
        # route(役割か None) → (届け先, 注記か None)。知らせる待ちがあるときだけ呼ぶ（5 秒ごとの見回りで名簿を読まない）
        self.route = route or self._route
        self.log = log or (lambda msg: None)
        self.state_file = Path(state_file) if state_file else state_path(env)
        self.fired = self._load()
        self.touched = {}      # (socket, ペイン id) → そのペインにフォーカスが入った・出た最後の時刻
        self.logged = set()    # errors.log に書いた理由（同じ理由を繰り返さない）
        self.missing = {}      # 印 → 続けて見えなかった見回りの回数
        self.next_at = None

    # ---- 印 ----
    def _load(self):
        try:
            data = json.loads(self.state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return set()
        f = data.get("fired") if isinstance(data, dict) else None
        return {x for x in f if isinstance(x, str)} if isinstance(f, list) else set()

    def _save(self):
        try:
            self.state_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            tmp = self.state_file.with_name(f".{self.state_file.name}.{os.getpid()}.tmp")
            tmp.write_text(json.dumps({"fired": sorted(self.fired)}), encoding="utf-8")
            os.replace(tmp, self.state_file)
        except OSError as e:
            self._log_once("save", f"perm: 知らせた印を書けない（動いている間は覚えている）: {e}")

    def _log_once(self, reason, msg):
        if reason not in self.logged:
            self.logged.add(reason)
            self.log(msg)

    # ---- フォーカス ----
    def touch(self, sock, before, after, now):
        """statewatch の Watch から: その kitty の前面のペインが before から after に変わった（None は前面なし）。"""
        for wid in (before, after):
            if wid is not None:
                self.touched[(sock, wid)] = now

    def origin(self, w):
        t = self.touched.get((w["socket"], w["window"])) if w["window"] is not None else None
        return max(w["at"], t) if t is not None else w["at"]

    # ---- 届け先 ----
    def _route(self, role):
        """その役割のいたタブの統括（名簿の leads）。決められなければ waits.master_role（今までどおり）。"""
        if role is None or self.master is None:
            return self.master, None
        try:
            from config import load_relay_config
            from roster import read_leads
            from waits import lead_for
            if not read_leads(self.env)[0].get(role):
                return self.master, None  # 表に無い（名簿が無い端末も）: relay の設定も読まない
            return lead_for(self.env, self.master, load_relay_config(self.env)["receivers"], role)
        except Exception as e:  # noqa: BLE001 — 名簿・設定が読めなくても、今までどおり統括へは知らせる
            self._log_once("route", f"perm: 名簿の統括を引けないので waits.master_role へ回す: {type(e).__name__}: {e}")
            return self.master, None

    def _routes(self, waits):
        """{届け先: (注記の集まり, [待ち])}（届け先の並びは、いちばん早い待ちの順）。"""
        out, memo = {}, {}
        for w in sorted(waits, key=lambda w: w["at"]):
            if w["role"] not in memo:
                memo[w["role"]] = self.route(w["role"])
            to, note = memo[w["role"]]
            notes, items = out.setdefault(to, ([], []))
            if note and note not in notes:
                notes.append(note)
            items.append(w)
        return out

    # ---- 見回り ----
    def due(self, mono):
        if self.next_at is None or mono >= self.next_at:
            self.next_at = mono + CHECK_EVERY
            return True
        return False

    def check(self, now):
        """見回り。知らせた待ちの数を返す。"""
        limit = self.conf["minutes"] * 60
        found = perm_waits(self.read(), self.alive)
        current = {w["mark"] for w in found}
        changed = False
        for m in list(self.fired):
            if m in current:
                self.missing.pop(m, None)
                continue
            # 解消した待ちの印を消す。1 回だけ見えなかった（alive の判定が一瞬はずれたなど）ときは残し、
            # 同じ待ちが戻ってきても鳴らし直さない。2 回続けて見えなければ消す
            self.missing[m] = self.missing.get(m, 0) + 1
            if self.missing[m] >= MISSING_CHECKS:
                self.fired.discard(m)
                self.missing.pop(m, None)
                changed = True
        for k in [k for k, t in self.touched.items() if now - t >= limit]:
            del self.touched[k]  # 古いフォーカスは起点を動かさない（at の方が遅いか、もう過ぎている）
        new = []
        for w in found:
            if w["mark"] in self.fired or w["at"] > now:
                continue
            if self.master is not None and w["role"] == self.master:
                continue  # 統括自身の待ち
            if now - self.origin(w) >= limit:
                new.append(w)
        if new and self.master is None:
            # 印は付けない（設定を直して watch を起動し直せば、続いている待ちを知らせられるように）
            self._log_once("master", f"perm: 統括を決められないので知らせない: {self.master_error}")
            new = []
        for w in new:
            self.fired.add(w["mark"])
        if new or changed:
            self._save()  # 送る前に書く（送る途中で落ちても、起動し直して同じ知らせを繰り返さない）
        if not new:
            return 0
        sent = 0
        for to, (notes, items) in self._routes(new).items():
            text = "\n".join([n + "。" for n in notes] + [line_of(w, self.conf["minutes"]) for w in items])
            try:
                ok, how = self.send(to, text)
            except Exception as e:  # noqa: BLE001 — 送り先の失敗で見張りを止めない
                ok, how = False, f"{type(e).__name__}: {e}"
            if not ok:
                self._log_once(f"send:{to}:{how}", f"perm: 統括 {to} に知らせられない（送り直さない）: {how}")
                continue
            sent += len(items)
        return sent

    def preview(self, now):
        """[(役割の文, ツール, 経過の分, 知らせ済みか, サブエージェントか, 統括か, 届け先)]（送らない・印を付けない。
        --once 用）。届け先は waits.master_role 以外の統括（名簿の leads から引いたもの）のときだけ名前、ほかは None。"""
        rows, memo = [], {}
        for w in sorted(perm_waits(self.read(), self.alive), key=lambda w: w["at"]):
            master = self.master is not None and w["role"] == self.master
            if w["role"] not in memo:
                memo[w["role"]] = None if master else self.route(w["role"])[0]
            to = memo[w["role"]]
            rows.append((who_text(w), w["tool"], max(0.0, now - w["at"]) / 60, w["mark"] in self.fired, w["agent"],
                         master, to if to != self.master else None))
        return rows
