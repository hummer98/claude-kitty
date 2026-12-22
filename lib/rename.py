"""claude-roster rename の、役割の名前で引く手元のデータの付け替え（名簿の外の分）。

付け替えるもの（どれも「OLD の側にあり、NEW の側に無ければ移す」の形。済んだものは飛ばすので、打ち直せば続きから終わる）:
  relay       inbox/<役割>/・delivered/<役割>/・wake/<役割>/<セッション id>.json（中の role 欄も）・
              wake/<役割>.pending.json・wake/<役割>.sent.json（lib/relay.py）
  waits       記録の role と、outbox の owner（lib/waits.py）
  ワークシート 期限内の meta.json の role（lib/worksheet.py）
  claude-browser プロファイルのフォルダ role-<役割>・台帳 ledger.json の鍵・runtime の残り（lib/core.py の sanitize）
ロックは入れ子にせず、置き場ごとに 1 つずつ短く持つ。dry=True なら何も変えずに数だけ返す。
同じ名前のファイルが NEW の側にもあれば、中身が同じなら OLD の側を消し、違えば残して conflicts に (OLD の側, NEW の側)
を入れる（打ち直しでは解けないので、呼ぶ側が両方のパスを出し、手で片付けてもらう。断る条件で NEW の側は空のはずなので、
競り合いのときだけ起きる）。ロックは timeout 秒まで待ち、取れなければ relay.Refused。
"""
import contextlib
import fcntl
import json
import os
import tempfile
import time
from pathlib import Path

import relay
import waits
import worksheet
from core import profile_processes, sanitize


def _names(d, suffix=".json"):
    try:
        return sorted(n for n in os.listdir(d) if n.endswith(suffix) and not n.startswith("."))
    except OSError:
        return []


def _same(a, b):
    try:
        return Path(a).read_bytes() == Path(b).read_bytes()
    except OSError:
        return False


def _move(src, dst, conflicts):
    """src を dst へ。dst があれば、中身が同じなら src を消す、違えば残して conflicts に足す。移した（消した）なら True。"""
    if dst.exists():
        if _same(src, dst):
            with contextlib.suppress(FileNotFoundError):
                src.unlink()
            return True
        conflicts.append((str(src), str(dst)))
        return False
    relay.mkdir_private(dst.parent)
    os.replace(src, dst)
    return True


def _rmdir(d):
    with contextlib.suppress(OSError):
        os.rmdir(d)  # 空のときだけ（残りがあれば消さない）


# ---- relay ------------------------------------------------------------------------------

def _wake_root(env):
    return relay.state_root(env) / "wake"


def relay_counts(env, role):
    """役割の relay の残り {"inbox", "delivered", "wake", "pending", "sent"}（数。pending・sent はファイルがあれば 1）。"""
    return {"inbox": len(_names(relay.inbox_dir(env, role))), "delivered": len(_names(relay.delivered_dir(env, role))),
            "wake": len(_names(relay.wake_dir(env, role))), "pending": int(relay.pending_path(env, role).exists()),
            "sent": int(relay.sent_path(env, role).exists())}


def relay_blockers(env, role):
    """NEW の名前で使われている relay のデータ（断る理由の文のリスト）。未読の受信箱と、使える起こす記録だけ
    （delivered は履歴、使えない起こす記録は使うときに消えるだけなので、断らない）。記録は消さずに読む。"""
    out = []
    n = len(relay.inbox_items(env, role))
    if n:
        out.append(f"relay の受信箱 inbox/{role} に未読が {n} 件")
    d = relay.wake_dir(env, role)
    live = [x for x in _names(d) if relay.wake_usable(relay._read_json(d / x, dict))]
    if live:
        out.append(f"relay の起こす記録 wake/{role} に動いているセッションが {len(live)} 件")
    return out


def _merge_json(src, dst, kind, conflicts):
    """pending（dict）・sent（list）を dst へまとめる。dst が無ければ移すだけ。"""
    if not src.exists():
        return 0
    if not dst.exists():
        os.replace(src, dst)
        return 1
    a, b = relay._read_json(src, kind), relay._read_json(dst, kind)
    if kind is dict:
        merged = dict(a)
        merged.update(b)  # 同じ id は NEW の側を残す
    else:
        merged = sorted(x for x in b + a if isinstance(x, (int, float)) and not isinstance(x, bool))
    relay.write_private(dst, json.dumps(merged))
    src.unlink()
    return 1


def move_relay(env, old, new, dry=False, conflicts=None, timeout=10.0):
    """relay の OLD の分を NEW へ。移した数 {"inbox", "delivered", "wake", "pending", "sent"} を返す。"""
    conflicts = [] if conflicts is None else conflicts
    counts = relay_counts(env, old)
    if dry or not any(counts.values()):
        return counts
    root = relay.state_root(env)
    got = {k: 0 for k in counts}
    with relay.locked(root, timeout=timeout):  # 受け取り（receive）・渡す（take）と並べる
        for kind, fn in (("inbox", relay.inbox_dir), ("delivered", relay.delivered_dir)):
            src_d, dst_d = fn(env, old), fn(env, new)
            for n in _names(src_d):
                got[kind] += _move(src_d / n, dst_d / n, conflicts)
            _rmdir(src_d)
    wr = _wake_root(env)
    if wr.is_dir():
        with relay.locked(wr, name=".pending.lock", timeout=timeout):  # check_wakes と並べる
            src_d, dst_d = relay.wake_dir(env, old), relay.wake_dir(env, new)
            for n in _names(src_d):
                rec = relay._read_json(src_d / n, dict)
                dst = dst_d / n
                if dst.exists():
                    got["wake"] += _move(src_d / n, dst, conflicts)
                    continue
                rec["role"] = new
                relay.mkdir_private(dst_d)
                relay.write_private(dst, json.dumps(rec, ensure_ascii=False))  # token を含むので 0600
                (src_d / n).unlink()
                got["wake"] += 1
            _rmdir(src_d)
            got["pending"] = _merge_json(relay.pending_path(env, old), relay.pending_path(env, new), dict, conflicts)
            got["sent"] = _merge_json(relay.sent_path(env, old), relay.sent_path(env, new), list, conflicts)
    return got


# ---- waits ------------------------------------------------------------------------------

def _touches(rec, role):
    return rec.get("role") == role or any(isinstance(x, dict) and x.get("owner") == role for x in rec.get("outbox") or [])


def waits_blockers(env, role):
    keys = [r["key"] for r in waits.all_records(env)[0] if r.get("role") == role and r.get("status") == "active"]
    return [f"claude-waits の待ち {', '.join(keys)} の持ち主が {role}"] if keys else []


def move_waits(env, old, new, dry=False, timeout=10.0):
    """記録の role と outbox の owner を OLD から NEW へ（ほかの役割の記録の outbox の宛先も）。付け替えた記録のキーを返す。"""
    if not waits.ledger_dir(env).is_dir():
        return []
    if dry:
        return [r["key"] for r in waits.all_records(env)[0] if _touches(r, old)]
    done = []
    with waits.ledger_lock(env, timeout=timeout):  # 取れなければ OSError
        for r in waits.all_records(env)[0]:
            if not _touches(r, old):
                continue
            if r.get("role") == old:
                r["role"] = new
            for x in r.get("outbox") or []:
                if isinstance(x, dict) and x.get("owner") == old:
                    x["owner"] = new
            waits.write_record(env, r)
            done.append(r["key"])
    return done


# ---- ワークシート ---------------------------------------------------------------------------

@contextlib.contextmanager
def _ws_lock(env, timeout):
    """worksheet.state_lock と同じロックを、時間の上限つきで取る（state_lock は待ち続けるので、rename では使わない）。"""
    d = worksheet.state_dir(env)
    relay.mkdir_private(d)
    fd = os.open(d / ".lock", os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        end = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= end:
                    raise relay.Refused("ワークシートのロックを取れない")
                time.sleep(0.05)
        yield
    finally:
        os.close(fd)


def move_worksheets(env, old, new, now=None, dry=False, timeout=10.0):
    """期限内のワークシートの meta の role を OLD から NEW へ。付け替えた ID を返す（期限の過ぎたものは返答を受けないので触らない）。"""
    now = time.time() if now is None else now
    if not worksheet.state_dir(env).is_dir():
        return []
    hits = [m for m in worksheet.all_metas(env) if worksheet.alive(m, now) and m.get("role") == old]
    if dry or not hits:
        return [m["id"] for m in hits]
    done = []
    with _ws_lock(env, timeout):
        for m in worksheet.all_metas(env):  # ロックの中で読み直す（返答の数を数え直した meta を古い写しで上書きしない）
            if worksheet.alive(m, now) and m.get("role") == old:
                m["role"] = new
                worksheet.write_json(worksheet.ws_dir(env, m["id"]) / "meta.json", m)
                done.append(m["id"])
    return done


# ---- claude-browser ----------------------------------------------------------------------

def profile_key(role):
    return sanitize(f"role-{role}")


def browser_running(root, role, procs):
    """OLD のプロファイルで動いている Chrome の pid（procs = [(pid, argv)]、lib/proc.py の processes()）。"""
    import proc
    return [pid for pid, _ in profile_processes(procs, str(Path(root) / profile_key(role)), loose=not proc.is_linux())]


def browser_blockers(root, role):
    p = Path(root) / profile_key(role)
    return [f"claude-browser のプロファイル {p.name} がある"] if p.exists() else []


def key_or_none(role):
    try:
        return profile_key(role)
    except ValueError:
        return None


def key_clash(new, others):
    """NEW のプロファイルの鍵か小文字の名前が、ほかの役割（others）のそれと重なるなら、その役割の名前のリスト。"""
    kn = key_or_none(new)
    return [r for r in others if r != new and (r.lower() == new.lower() or (kn is not None and key_or_none(r) == kn))]


def key_shared(old, others):
    """OLD のプロファイルの鍵を共有しているほかの役割（others。OLD 自身は除く）。"""
    ko = key_or_none(old)
    return [r for r in others if r != old and ko is not None and key_or_none(r) == ko]


def move_browser(root, state_dir, old, new, dry=False, conflicts=None):
    """プロファイルのフォルダと台帳の鍵を移し、runtime の残り（<鍵>.json・.log・.login-wait.lock）を消す。
    runtime の記録は窓のクラスとプロファイルのパスを OLD の鍵で持つので、移さずに消す（Chrome が止まっているときだけ呼ぶ）。
    フォルダか台帳の鍵が NEW の側にもあれば、移さずに conflicts へ入れ、runtime の記録も消さない。
    OLD の鍵をほかの役割と共有しているとき（sanitize で同じ鍵）は呼ばない（呼ぶ側が注意に出す）。
    {"profile": 0/1, "ledger": 0/1, "runtime": 消した数} を返す。"""
    conflicts = [] if conflicts is None else conflicts
    ko, kn = profile_key(old), profile_key(new)
    root, state_dir = Path(root), Path(state_dir)
    got = {"profile": 0, "ledger": 0, "runtime": 0}
    if ko == kn:
        return got
    src, dst = root / ko, root / kn
    clash = False
    if src.exists():
        if dst.exists():
            conflicts.append((str(src), str(dst)))
            clash = True
        else:
            got["profile"] = 1
            if not dry:
                os.replace(src, dst)
    ledger = root / "ledger.json"
    if ledger.exists():
        try:
            cur0 = json.loads(ledger.read_text())
        except (OSError, ValueError):
            cur0 = None
        if isinstance(cur0, dict) and ko in cur0 and kn in cur0:
            conflicts.append((f"{ledger} の鍵 {ko}", f"{ledger} の鍵 {kn}"))
            clash = True

        def change(cur):
            if not isinstance(cur, dict) or ko not in cur or kn in cur:
                return None
            e = cur.pop(ko)
            if isinstance(e, dict) and isinstance(e.get("pane"), dict) and e["pane"].get("role") == old:
                e = dict(e, pane=dict(e["pane"], role=new))
            cur[kn] = e
            return cur
        if dry:
            try:
                got["ledger"] = int(change(json.loads(ledger.read_text())) is not None)
            except (OSError, ValueError):
                pass
        else:
            with open(root / "ledger.lock", "w") as lock:  # claude-browser の update_ledger と同じロック
                fcntl.flock(lock, fcntl.LOCK_EX)
                try:
                    new_ledger = change(json.loads(ledger.read_text()))
                except (OSError, ValueError):
                    new_ledger = None  # 壊れた台帳は claude-browser が作り直す。ここでは書かない
                if new_ledger is not None:
                    # 本人だけ（mkstemp は 0600 で作る）。claude-browser の update_ledger と同じ置き換え方
                    with tempfile.NamedTemporaryFile("w", dir=root, delete=False, suffix=".tmp") as tmp:
                        tmp.write(json.dumps(new_ledger, ensure_ascii=False, indent=1))
                    os.replace(tmp.name, ledger)
                    got["ledger"] = 1
    if clash:
        return got  # 片付くまで runtime の記録は残す（どちらのプロファイルの記録か、人が見て決める）
    for suffix in (".json", ".log", ".login-wait.lock"):
        f = state_dir / f"{ko}{suffix}"
        if f.exists():
            got["runtime"] += 1
            if not dry:
                with contextlib.suppress(FileNotFoundError):
                    f.unlink()
    return got


# ---- 残り --------------------------------------------------------------------------------

def state_lines(env, old, new, root=None):
    """どこまで移ったか（--abandon で出す）。役割ごとに、名前の残りがある所。"""
    out = []
    for r in (old, new):
        c = relay_counts(env, r)
        parts = [f"relay の {k} {v}" for k, v in c.items() if v]
        if move_waits(env, r, r, dry=True):
            parts.append("claude-waits の待ち")
        if move_worksheets(env, r, r, dry=True):
            parts.append("ワークシート")
        if root is not None and key_or_none(r) and (Path(root) / profile_key(r)).exists():
            parts.append(f"プロファイル {profile_key(r)}")
        out.append(f"{r}: " + ("・".join(parts) if parts else "残りなし"))
    return out


def leftovers(env, role, now=None):
    """OLD の名前の残り（最後の見回し）。relay の受信箱・起こす記録・pending・sent・delivered、待ち、ワークシート。"""
    c = relay_counts(env, role)
    out = [f"relay の {k}" for k, v in c.items() if v]
    if move_waits(env, role, role, dry=True):
        out.append("claude-waits の待ち")
    if move_worksheets(env, role, role, now, dry=True):
        out.append("ワークシート")
    return out
