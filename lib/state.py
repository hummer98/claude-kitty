"""claude-state の副作用のない部分（テスト対象）: 状態の遷移・色・一覧の整形・タブの印。

状態は 4 つ:
  working  作業中（ユーザーの入力を受けてから終わるまで）
  waiting  待受中（許可の確認・AskUserQuestion・手で付けた「問いを残した」・判断待ちの一覧 pending）
  done     終わって、まだユーザーがそのペインを見ていない（完了・未読）
  idle     終わって何も待っていない（done のペインを見たあと）
目立たせるのは waiting だけにする（working・done・idle は控えめ）。
"""
import hashlib
import json
import os
import re

STATES = ("working", "waiting", "done", "idle")

# background が None なら kitty.conf の background（元の色）に戻す。name は 256 色の番号（None ならそのまま）
DEFAULT_COLORS = {
    "working": {"background": "#22282e", "name": None},
    "waiting": {"background": "#2e2a22", "name": 208},
    "done": {"background": "#222b25", "name": 108},
    "idle": {"background": None, "name": 245},
}
DEFAULT_BASE = "#000000"  # kitty の既定の背景（kitty.conf に background が無いとき）

# 許可・入力を待っている通知。idle_prompt（入力欄で 60 秒放置）は待ちではなく「本体が止まっている」印として別に扱う
WAIT_NOTIFICATIONS = ("permission_prompt", "elicitation_dialog", "elicitation_url_dialog", "agent_needs_input")
ASK_TOOL = "AskUserQuestion"
STOP_TOOL = "TaskStop"
MARK = "● "
# Stop の background_tasks のうち、「まだ作業している」と数える種類（shell・monitor は数えない: tail -f などが
# 何日も残り、ペインがずっと作業中に見えてしまうため）
BG_AGENT_TYPES = ("subagent", "workflow", "teammate", "cloud session")
BG_FINISHED = ("completed", "failed", "killed", "stopped", "cancelled")
# 許可を待っている同じエージェントが、これより後に別のツールを呼び始めたら、その許可は片付いた（断られた）と見なす。
# 並行するツール呼び出しの PreToolUse は 1 秒以内に続けて来るので、それより長くとる
STALE_WAIT = 2.0
_TOOL_NAME = re.compile(r"[A-Za-z0-9_.:-]{1,128}")  # 記録の許可の待ちに残すツール名の形（mcp__x__y も入る）
# 他のセッションからの「通知」（返事も作業も要らない知らせ）の印。そのターンは色を変えない（設定 state.notice で決める）。
# 印の言い回しはチームの約束ごとなので、既定は空（何も通知とみなさない）。例は docs/config.md
DEFAULT_NOTICE = {"contains": [], "prefix": []}
_PEER = re.compile(r"<cross-session-message\b[^>]*>(.*?)</cross-session-message>", re.S)
# 待ちの理由の強さ（list と waiting の reason に出すのは、いちばん強いもの）
# pending（判断待ちの一覧。外の判定器が付ける。docs/pending.md）は、その場の待ち（許可・問い）より弱く、
# 別の端末から届いて渡していない relay より強い（自分のペインの人の判断を待っているので）
KIND_ORDER = ("manual", "ask", "permission", "notify", "pending", "relay")
# 判断待ちの一覧の上限（判定器の出力を受けるときの検証と、記録を読むときの両方で使う）
PENDING_MAX_ITEMS = 10
PENDING_MAX_CHARS = 300


def parse_hook_input(text):
    """hook の stdin（JSON）を dict にする。壊れていれば {}（hook は決して失敗させない）。"""
    try:
        data = json.loads(text) if text and text.strip() else {}
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def valid_session_id(sid):
    """ファイル名に使うので、英数字と - _ だけの id を受け付ける（../ で外へ出さない）。"""
    return isinstance(sid, str) and bool(re.fullmatch(r"[A-Za-z0-9_-]{1,128}", sid))


MANUAL_TAG = re.compile(r"[a-z0-9_-]{1,32}")
# ターンの規則（次のターンで外す）と、人がペインに打ったときの外し方の対象にしない tag。外れるのは、付けた側の
# manual-clear と SessionStart の掃除だけ。claude-browser login wait（上限つきで必ず終わり、終わりに外す）の印で、
# 待っている間にほかのセッションからのメッセージや人の入力でターンが始まっても、ログインを頼んだ印を消さないため
HELD_TAGS = ("login",)
HOLD_DEFAULT_SECONDS = 31 * 60  # 期限を渡されなかったときの印の期限（login wait の既定の上限 30 分 + 余裕）


def stale_holds(prev, now, alive):
    """印（hold）のうち、もう効かないものの鍵の一覧: 期限（expires）が無い・過ぎた、または付けたプロセス（pid と
    起動時刻 pstart）がもういない。alive(pid, pstart) は呼ぶ側が渡す（このモジュールは純粋に保つ）。
    印を付けた login wait が SIGKILL・OOM で落ちた、終わりの --clear が捨てられた、などで印が残り続けないため。"""
    waits = (prev or {}).get("waits")
    if not isinstance(waits, dict):
        return []
    out = []
    for k, w in waits.items():
        if not isinstance(w, dict) or not w.get("hold"):
            continue
        exp = w.get("expires")
        if not isinstance(exp, (int, float)) or isinstance(exp, bool) or exp < now:
            out.append(k)
        elif isinstance(w.get("pid"), int) and not alive(w["pid"], w.get("pstart")):
            out.append(k)
    return out


def manual_key(tag):
    """claude-state waiting で付けた待ちの鍵: tag が無ければ "manual"、あれば "manual:<tag>"（tag は英小文字・数字・- _ の 32 文字まで）。"""
    if tag is None or tag == "":
        return "manual"
    if not isinstance(tag, str) or not MANUAL_TAG.fullmatch(tag):
        raise ValueError(f"待ちの tag は英小文字・数字・- _ の 32 文字まで: {tag!r}")
    return f"manual:{tag}"


def _agent(payload):
    a = payload.get("agent_id")
    return a if isinstance(a, str) and a else None


def _perm_key(agent, payload):
    """許可の待ちの鍵。PermissionRequest には tool_use_id が無いので、エージェント・ツール名・入力で照合する
    （同じ入力の PostToolUse / PostToolUseFailure で外す）。"""
    try:
        body = json.dumps([payload.get("tool_name"), payload.get("tool_input")], sort_keys=True, ensure_ascii=False,
                          default=str)
    except (TypeError, ValueError):
        body = repr(payload.get("tool_name"))
    return f"perm:{agent or 'main'}:{hashlib.sha1(body.encode()).hexdigest()[:12]}"


def normalize(prev):
    """記録を新しい形（waits・agents・main・seen を持つ）にそろえた写しを返す。

    前の版の記録（state と reason だけ）も読めるようにする: 待受中なら、その理由の待ちを 1 つ持たせる。
    """
    rec = dict(prev or {})
    st = rec.get("state")
    waits = rec.get("waits")
    if not isinstance(waits, dict):
        waits = {}
        if st == "waiting":
            r = rec.get("reason")
            if r == "manual":
                waits["manual"] = {"kind": "manual", "agent": None, "at": rec.get("since") or 0}
            elif r == "ask":
                waits[f"ask:{rec.get('tool_use_id') or '?'}"] = {"kind": "ask", "agent": None, "at": rec.get("since") or 0}
            else:
                waits["permnote:main"] = {"kind": "permission", "agent": None, "at": rec.get("since") or 0}
    rec["waits"] = {k: dict(v) for k, v in waits.items() if isinstance(v, dict)}
    agents = rec.get("agents")
    rec["agents"] = {k: dict(v) for k, v in agents.items() if isinstance(v, dict)} if isinstance(agents, dict) else {}
    if not isinstance(rec.get("main"), bool):
        rec["main"] = st in ("working", "waiting")
    if not isinstance(rec.get("seen"), bool):
        rec["seen"] = st not in ("done", "working", "waiting")
    rec["quiet"] = rec.get("quiet") is True
    rec.pop("tool_use_id", None)
    p = _norm_pending(rec.get("pending"))
    if p:
        rec["pending"] = p
    else:
        rec.pop("pending", None)
    if not _num(rec.get("pending_cut_at")):
        rec.pop("pending_cut_at", None)
    if not _num(rec.get("nq_at")):
        rec.pop("nq_at", None)
    if "nq_at" not in rec or rec.get("nq_ended") is not True:
        rec.pop("nq_ended", None)
    return rec


def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def valid_pending_items(items):
    """判断待ちの一覧として受け付けられるか（文字列のリストで、件数と 1 件の長さが上限まで）。"""
    return (isinstance(items, list) and len(items) <= PENDING_MAX_ITEMS
            and all(isinstance(x, str) and x.strip() and len(x) <= PENDING_MAX_CHARS for x in items))


def _norm_pending(p):
    """記録の pending をそろえた写し。形が違う・一覧が空なら None（壊れた記録で待受の色を出さない）。"""
    if not isinstance(p, dict) or not p.get("items") or not valid_pending_items(p.get("items")):
        return None
    out = {"items": list(p["items"]), "at": p.get("at") if isinstance(p.get("at"), (int, float)) else None,
           "stale": p.get("stale") is True}
    if out["stale"] and isinstance(p.get("stale_at"), (int, float)):
        out["stale_at"] = p["stale_at"]
    return out


def pending_active(rec):
    """判断待ちの一覧があって、人が打った後の決め直し待ち（stale）でない。"""
    p = (rec or {}).get("pending")
    return isinstance(p, dict) and bool(p.get("items")) and not p.get("stale")


def running_agents(rec):
    return [k for k, v in (rec.get("agents") or {}).items() if isinstance(v, dict) and v.get("end") is None]


def derive(rec):
    """ペインの状態: 待ちが 1 つでもあれば waiting > 本体かサブエージェントが動いていれば working
    > まだ見ていなければ done > idle。"""
    if rec.get("waits") or rec.get("relay") or pending_active(rec):
        return "waiting"
    if rec.get("main") or running_agents(rec):
        return "working"
    return "idle" if rec.get("seen") else "done"


# 比べる欄（どれかが変われば記録を書き直す）。pending_cut_at（判断待ちを nq・--clear で下ろした時刻）を入れるのは、
# 一覧が空のときに下ろしても時刻を書くため（空のまま走っている判定の結果を捨てる）。SessionStart で消す欄とは別に扱う。
# nq_at（nq だけを打った時刻。次に担当へ届く入力に「前の問いは取り下げた」と添えるまで持つ）と nq_ended（そのあとに本体の
# ターンが終わった）も、ほかが変わらない入力で消したことを書くために入れる
_COMPARED = ("state", "reason", "waits", "agents", "main", "seen", "quiet", "relay", "pending", "pending_cut_at", "nq_at",
             "nq_ended")


def _finish(prev, rec, now):
    st = derive(rec)
    if st in ("working", "waiting") and not rec.get("quiet"):
        rec["seen"] = False  # 次に終わったら未読にする（通知のターンは、終わっても前の状態に戻す）
    kinds = ([w.get("kind") for w in rec["waits"].values()] + (["relay"] if rec.get("relay") else [])
             + (["pending"] if pending_active(rec) else []))
    rec["reason"] = next((k for k in KIND_ORDER if k in kinds), None) if st == "waiting" else None
    if prev.get("state") != st:
        rec["since"] = now
    rec["state"] = st
    old = normalize(prev)
    if prev and all(old.get(k) == rec.get(k) for k in _COMPARED):
        return None  # 何も変わらない（ほとんどの PreToolUse / PostToolUse はここで終わる）
    rec["updated"] = now
    return rec


MAX_ENDED = 50  # 終わった背景のサブエージェントを残す数（記録が限りなく育たないよう、古いものから捨てる）


def _system_prompt(prompt):
    """人が打ったものでない入力（背景の作業の完了の通知・他のセッションからのメッセージ）。"""
    t = prompt.lstrip() if isinstance(prompt, str) else ""
    return t.startswith("<task-notification") or "<cross-session-message" in t


def _trim_ended(agents):
    ended = sorted((v.get("end"), k) for k, v in agents.items()
                   if isinstance(v.get("end"), (int, float)))
    for _end, k in ended[:max(0, len(ended) - MAX_ENDED)]:
        del agents[k]


def _reconcile(agents, tasks, now):
    """Stop の background_tasks（本体の止まった時点で動いている背景の作業）に、数えているサブエージェントを合わせる。

    本体が止まった時点で、前面のサブエージェントはもう終わっている。SubagentStop を取りこぼしても残らないように。
    """
    live = {t["id"]: t for t in tasks if isinstance(t, dict) and isinstance(t.get("id"), str)
            and t.get("type") in BG_AGENT_TYPES and t.get("status") not in BG_FINISHED}
    for k in list(agents):
        ag = agents[k]
        if ag.get("end") is None and k not in live:
            if ag.get("bg"):
                ag["end"] = now
            else:
                del agents[k]
    for k, t in live.items():
        ag = agents.get(k)
        if ag is None or ag.get("end") is not None:
            agents[k] = {"type": t.get("agent_type") or t.get("type"), "start": (ag or {}).get("start", now),
                         "end": None, "bg": True}
        else:
            ag["bg"] = True
    _trim_ended(agents)


def transition(prev, event, payload, now):
    """前の状態 prev（state ファイルの中身か None）と hook のイベントから、次の記録を返す。

    記録は待ち（waits: 鍵 → {kind, agent, at}。許可の待ちは形に合うツール名 tool も持つ。セッションが付けた待ちは、付けた後のターンに入ると older も持つ）・
    サブエージェント（agents: id → {type, start, end, bg}）・本体が動いているか（main）・終わったあと見たか（seen）を持ち、state はそこから derive() で決める。
    変えないときは None。SessionEnd は {"state": "end"}（ファイルを消して色を戻す）。
    """
    prev = prev or {}
    payload = payload if isinstance(payload, dict) else {}
    if event == "SessionEnd":
        return {"state": "end"}
    if event == "SessionStart":
        if payload.get("source") == "compact" and prev:
            return None  # 自動の compact は同じ作業の続き。今の状態を保つ
        rec = {k: v for k, v in prev.items() if k not in _COMPARED}
        rec.update(waits={}, agents={}, main=False, seen=True, quiet=False)
        if _num(prev.get("pending_cut_at")):
            # 下ろした時刻は会話が変わっても残す: 待ち行列に残った、下ろす前のターンの判定を開き直しのあとも捨てるため
            rec["pending_cut_at"] = prev["pending_cut_at"]
        if payload.get("source") == "resume":
            # 判断待ちは会話の中身のもの。同じ会話を開き直したなら、まだ答えていない（SessionEnd で記録が消えたときは
            # 呼ぶ側が残しておいた一覧を _pending で渡す。startup・clear は別の会話なので持ち越さない）。
            # nq で取り下げた印も同じ。前の記録に印があれば、控えの一覧は取り下げた問いのものなので戻さない
            kept = payload.get("_pending") or {}
            withdrawn = _num(prev.get("nq_at"))
            p = _norm_pending(prev.get("pending")) or (None if withdrawn else _norm_pending(kept))
            if p:
                rec["pending"] = p
            src = prev if withdrawn else kept
            if _num(src.get("nq_at")):
                rec["nq_at"] = src["nq_at"]
                if src.get("nq_ended") is True:
                    rec["nq_ended"] = True
        return _finish(prev, rec, now)
    rec = normalize(prev)
    a = _agent(payload)
    waits, agents = rec["waits"], rec["agents"]
    for k in payload.get("_stale_holds") or []:
        # もう効かない印（呼ぶ側が stale_holds で調べた）: ふつうの待ちに戻す（このあとの規則で外れる）
        w = waits.get(k)
        if isinstance(w, dict):
            for f in ("hold", "expires", "pid", "pstart"):
                w.pop(f, None)
    tuid = payload.get("tool_use_id") if isinstance(payload.get("tool_use_id"), str) else None
    tool = payload.get("tool_name")

    def busy():
        # ツールの hook が来た = そのエージェントは動いている。Stop の後に本体が自分で再開したとき
        # （背景の作業の完了の通知など）や、SubagentStart を取りこぼしたときのため
        if a:
            ag = agents.get(a)
            if ag is None or ag.get("end") is not None:
                agents[a] = {"type": payload.get("agent_type"), "start": now, "end": None, "bg": bool((ag or {}).get("bg"))}
        elif not rec.get("quiet"):  # 通知で始まったターンは、作業中にも見せない
            new_turn()  # UserPromptSubmit なしで本体が自分で再開したターン（背景の作業の完了など）も、新しいターン
            if not rec["main"]:
                rec["seen_before"] = rec["seen"]
            rec["main"] = True

    def drop(pred):
        for k in [k for k, w in waits.items() if pred(k, w)]:
            del waits[k]

    def new_turn():
        # 手の「問いを残した」は付けたターンのもの。本体の新しいターンが始まったら印を付け、そのターンの Stop までに
        # 付け直されなければ外す（最後の返答が問いでなくなったのに待受の色が残らないよう）。ターンの途中に来た
        # UserPromptSubmit では付けない（付けたそのターンで消えてしまう）
        if rec["main"] or rec.get("quiet"):
            return
        for w in waits.values():
            if w.get("agent") is None and w.get("kind") == "manual" and not w.get("hold"):
                w["older"] = True

    if event == "UserPromptSubmit":
        rec["prompt_at"] = now  # 止めたターンの判定（lib/interrupted.py）が、始まったばかりのターンを見分ける
        if a is None:
            # 前の nq を担当に伝えるのは、この入力の 1 回だけ（呼ぶ側が、消した記録を書けたときに添える）。通知のターンでも伝える
            rec.pop("nq_at", None)
            rec.pop("nq_ended", None)
        new_turn()
        # 文の最後に nq があれば人が打った文: 貼り付けの中に通知の印があっても、下ろしてふつうのターンとして始める
        if payload.get("_notice") and not payload.get("_nq") and not rec["main"]:
            # 他のセッションからの通知で始まったターン: 前の状態（idle / done）のまま見せ、終わっても done にしない
            # （前のターンでセッションが付けた待ちは、ほかのターンと同じくこのターンの Stop で外す）
            rec["quiet"] = True
        else:
            # 本体が入力を受けた = 本体の問い・許可の画面は閉じている。サブエージェントの待ちは、そのエージェントの
            # hook で外す（背景の作業の完了の通知や、他のセッションからの依頼でも UserPromptSubmit は来るため）。
            # 手の「問いを残した」は、人が打ったときはすぐ外す（そうでなければ、このターンの Stop で外す）
            human = not _system_prompt(payload.get("prompt"))
            drop(lambda k, w: w.get("agent") is None and not w.get("hold") and (human or w.get("kind") != "manual"))
            if human:
                # 人が打った時刻は一覧が無くても残す（前のターンの判定が、この入力より後に届いたときに stale にするため）。
                # 比べる項目には入れない: これだけで記録を書き直さない（ターンの途中の入力では残らないが、そのターンを
                # 始めた入力の時刻が、前のターンの Stop より後なので足りる）
                rec["human_at"] = now
            if payload.get("_nq"):
                # 文の最後の nq（呼ぶ側が promptsuffix.nq_kind で、打った文と見分けたもの。貼り付けの中の印では
                # human が偽になることがあるので、human では絞らない）: 前からの一覧を下ろしてから送る（このターンの判定は空の一覧から始まる）。
                # 下ろした時刻より前に終わったターンの判定の結果は、届いても捨てる（pending-set の _cut_after）
                rec.pop("pending", None)
                rec["pending_cut_at"] = now
                drop(lambda k, w: k == "manual" or k in (payload.get("_stale_holds") or []))
            if human and rec.get("pending"):
                # 人が打った = 判断待ちに答えたかもしれない。このターンの間は色を出さず、Stop のあとの判定で決め直す
                # （通知・完了の通知・他のセッションのメッセージで始まったターンでは、人はまだ答えていないので残す）
                rec["pending"]["stale"] = True
                rec["pending"]["stale_at"] = now
            if not rec["main"]:
                rec["seen_before"] = rec["seen"]  # 通知のターンだったと後で分かったら、ここへ戻す
            rec["main"] = True
            rec["quiet"] = False
    elif event in ("Stop", "StopFailure"):
        rec["main"] = False
        if a is None and "nq_at" in rec:
            rec["nq_ended"] = True  # nq のあとに返答が 1 回終わった: その返答で出した問いは、取り下げられていない
        if rec.get("quiet"):
            rec["quiet"] = False  # 通知のターンの終わり: 前の状態（seen）のまま
        elif payload.get("_notice_turn") and isinstance(rec.get("seen_before"), bool):
            # UserPromptSubmit では分からず、Stop で会話記録から通知のターンだったと分かった: 始まる前に戻す
            rec["seen"] = rec["seen_before"]
        else:
            rec["seen"] = False  # 応答が 1 回終わった = 新しく読むものがある（見ていれば呼ぶ側が seen にする）
        # 担当が手で「問いを残した」と付けたターンの Stop では待受のまま。次のターン（他のセッションからのメッセージ・
        # 背景の作業の完了の通知で始まったものも）で付け直さなければ、そのターンの Stop で外す
        # StopFailure（API のエラーなど）では返答を書けていないので、前のターンで付けた待ちは次のターンまで残す
        drop(lambda k, w: w.get("agent") is None
             and (w.get("kind") != "manual" or (w.get("older") and event == "Stop")))
        if event == "StopFailure":
            # 残した印は「付けたターンのもの」に戻す（後の Esc の通知で外れないように。次のターンでまた older が付く）
            for w in waits.values():
                if w.get("agent") is None and w.get("kind") == "manual":
                    w.pop("older", None)
            _unstale(rec)  # 判定は起動しない（返答を書けていない）: 判断待ちの色を戻す
        if isinstance(payload.get("background_tasks"), list):
            _reconcile(agents, payload["background_tasks"], now)
            running = set(running_agents(rec))
            drop(lambda k, w: w.get("agent") is not None and w.get("agent") not in running)
    elif event == "SubagentStart":
        if not a:
            return None
        old = agents.get(a) or {}
        agents[a] = {"type": payload.get("agent_type"), "start": now, "end": None, "bg": bool(old.get("bg"))}
    elif event == "SubagentStop":
        if not a:
            return None
        drop(lambda k, w: w.get("agent") == a)
        tasks = payload.get("background_tasks")
        bg = isinstance(tasks, list) and any(isinstance(t, dict) and t.get("id") == a for t in tasks)
        if bg or (agents.get(a) or {}).get("bg"):
            # 背景のサブエージェント: 終わった時刻と bg の印を残す（SendMessage で続きを動かしたときに背景のものと分かるように）
            agents[a] = dict(agents.get(a) or {"type": payload.get("agent_type"), "start": now}, end=now, bg=True)
            _trim_ended(agents)
        else:
            agents.pop(a, None)  # 前面のもの（と、Claude Code の内部のエージェント）は終われば消す
    elif event == "PreToolUse":
        busy()
        # armed は PR #1 の版が書いた印（前の版の記録を読んだときのため。今の版は書かない）
        # 待ちを付けたターンの後で、本体が動き始めた（名前つきの待ち manual:<tag> も同じ）
        if a is None:
            drop(lambda k, w: w.get("agent") is None and w.get("kind") == "manual"
                 and (w.get("older") or w.get("armed")))
        key = _perm_key(a, payload)
        # 許可を待っていたエージェントが別のツールを呼び始めた = その許可は片付いた（断られたなど）
        drop(lambda k, w: w.get("agent") == a and w.get("kind") in ("permission", "notify") and k != key
             and isinstance(w.get("at"), (int, float)) and w["at"] <= now - STALE_WAIT)
        if tool == ASK_TOOL:
            waits[f"ask:{tuid or '?'}"] = {"kind": "ask", "agent": a, "at": now}
    elif event == "PermissionRequest":
        busy()
        w = {"kind": "permission", "agent": a, "at": now}
        if isinstance(tool, str) and _TOOL_NAME.fullmatch(tool):
            w["tool"] = tool  # 許可の待ちの知らせ（lib/permwatch.py）に出す名前だけ。入力は記録に持たない（秘密が混じりうる）
        waits[_perm_key(a, payload)] = w
    elif event in ("PostToolUse", "PostToolUseFailure"):
        busy()
        if tuid:
            waits.pop(f"ask:{tuid}", None)
        waits.pop(_perm_key(a, payload), None)
        # 前の版の記録・PermissionRequest の hook が無いときの許可（どのツールのものか分からない）は、どれかが終われば外す
        drop(lambda k, w: k.startswith("permnote:") or (w.get("agent") == a and (w.get("kind") == "notify" or k == "ask:?")))
        if tool == STOP_TOOL and isinstance(payload.get("tool_input"), dict):
            tid = payload["tool_input"].get("task_id") or payload["tool_input"].get("shell_id")
            if isinstance(tid, str):
                agents.pop(tid, None)  # 本体が背景の作業を止めた（一覧からも消える）
    elif event == "Notification":
        nt = payload.get("notification_type")
        if nt == "idle_prompt":
            # 入力欄のまま 60 秒。Esc で止めたときは Stop が来ないので、ここで本体を止まったことにする
            # （この通知も来ない版があるので、watch が止めたターンを見つけたときも、この形で通す。lib/interrupted.py）
            interrupted = rec["main"]
            rec["main"] = False
            rec["quiet"] = False
            # Esc で止めたターンも Stop と同じ: 前のターンで付けた待ちは外す
            drop(lambda k, w: w.get("agent") is None and (w.get("kind") != "manual" or w.get("older")))
            # 前面のサブエージェントは本体のターンの中でしか動かない。入力欄に戻っているなら終わっている
            for k in [k for k, v in agents.items() if v.get("end") is None and not v.get("bg")]:
                del agents[k]
                drop(lambda kk, w: w.get("agent") == k)
            if interrupted:
                rec["seen"] = True  # 止めたのはユーザー自身（見ている）
                _unstale(rec)  # Esc で止めたターンは Stop が来ず判定が起動しない: 判断待ちの色を戻す
        elif nt is None or nt == "permission_prompt":
            # matcher で絞って登録するので、種類が書かれていない通知は許可の待ちと見なす。
            # PermissionRequest で既に数えている（約 6 秒前に来る）か、より強い理由があれば足さない
            # 印（hold）は待ちの理由として数えない: 印が外れたあとも許可の待ちが残るように
            if any(w.get("kind") in ("permission", "ask") or (w.get("kind") == "manual" and not w.get("hold"))
                   for k, w in waits.items()):
                return None
            waits[f"permnote:{a or 'main'}"] = {"kind": "permission", "agent": a, "at": now}
        elif nt in WAIT_NOTIFICATIONS:
            waits[f"note:{nt}:{a or 'main'}"] = {"kind": "notify", "agent": a, "at": now}
        else:
            return None
    elif event == "manual-waiting":
        # tag つき（claude-state waiting --tag login など）は別の鍵に持つ: 外すとき（manual-clear）に、担当が
        # 自分で付けた待ちまで外さないため。外れ方（人が打てば外れる・次のターンの Stop で外れる）は同じ
        waits[manual_key(payload.get("tag"))] = {"kind": "manual", "agent": None, "at": now}
        if payload.get("tag") in HELD_TAGS:
            exp = payload.get("expires")
            w = waits[manual_key(payload.get("tag"))]
            w.update(hold=True, expires=exp if isinstance(exp, (int, float)) and not isinstance(exp, bool)
                     else now + HOLD_DEFAULT_SECONDS)
            if isinstance(payload.get("pid"), int) and not isinstance(payload.get("pid"), bool):
                w["pid"] = payload["pid"]
                w["pstart"] = payload.get("pstart")
    elif event == "manual-clear":
        if waits.pop(manual_key(payload.get("tag")), None) is None:
            return None
    elif event == "seen":
        # ユーザーがペインを見た（フォーカスを移した）。done だけが idle になる
        if derive(rec) != "done":
            return None
        rec["seen"] = True
    elif event == "relay":
        # 別の端末から届いた（claude-relay recv）。waits に入れないのは、Stop・入力で外れず、渡したとき（relay-clear）だけ外すため
        rec["relay"] = rec.get("relay") or {"at": now}
    elif event == "relay-clear":
        if not rec.pop("relay", None):
            return None
    elif event == "pending-set":
        # 判定器の新しい一覧（claude-state judge）。waits に入れないのは、Stop・入力で外れず、判定でだけ入れ替えるため
        items = payload.get("items")
        if not valid_pending_items(items) or _cleared_meanwhile(rec, payload) or _cut_after(rec, payload):
            return None
        old = rec.get("pending") or {}
        if not items:
            if not rec.pop("pending", None):
                return None
        else:
            items = list(items)
            rec["pending"] = {"items": items, "at": old.get("at") if old.get("items") == items else now, "stale": False}
            if _newer_prompt(rec, payload):
                # 判定したターンの後に人がまた打った: その入力への答えはまだ出ていないので、次の判定まで色を出さない
                rec["pending"].update(stale=True, stale_at=rec["human_at"])
    elif event == "pending-keep":
        # 判定に失敗した: 一覧はそのまま、決め直し待ちだけ外す（色を戻す。答えたかは次のターンの判定で分かる）
        p = rec.get("pending")
        if not p or not p.get("stale") or _newer_prompt(rec, payload):
            return None
        p["stale"] = False
        p.pop("stale_at", None)
    elif event == "pending-clear":
        if payload.get("cut"):
            # 手で下ろした（claude-state pending --clear）: 一覧が空でも時刻を残し、それより前のターンの判定の結果を捨てる
            rec.pop("pending", None)
            rec["pending_cut_at"] = now
        elif not rec.pop("pending", None):
            return None
    elif event == "nq-clear":
        # その区画で nq だけを打った（入力は hook が止め、ターンは始まらない）: 一覧と、セッションが付けた待ち（tag なし）を
        # 下ろす。名前つきの待ち（ツールが付け外しする）・許可・選択肢の問い・サブエージェントの待ち・relay は、取り下げても
        # 片付かないので残す。作業中かどうか・見たかどうかには触れない。記録の無いセッションに記録を作らない
        if not prev:
            return None
        rec.pop("pending", None)
        rec["pending_cut_at"] = rec["nq_at"] = now
        rec.pop("nq_ended", None)
        drop(lambda k, w: k == "manual" or k in (payload.get("_stale_holds") or []))
    else:
        return None
    return _finish(prev, rec, now)


def nq_changes(prev, new, dead=(), relay=True):
    """nq で画面に出す (下ろした判断待ちの件数, 下ろした「セッションが付けた待ち」の数, 残っている待ち [(種類, 数), ...])。

    処理の前後の記録を比べて、実際に消えたものだけを数える（消えていないのに「下ろした」と出さない）。本体の許可・選択肢の
    問いが同じ入力で閉じたことは、nq の働きではないので出さない。dead（もう効かない login の印）はどちらにも出さない。
    relay=False は、ほかの端末からの連絡を残りに出さない（同じ入力で claude-relay の hook が渡すとき）。"""
    prev, new = normalize(prev), normalize(new)
    before, after = (len((r.get("pending") or {}).get("items") or []) for r in (prev, new))
    gone = [k for k, w in prev["waits"].items() if w.get("kind") == "manual" and k not in new["waits"] and k not in dead]
    names = [_wait_name(k, w) for k, w in new["waits"].items()] + ([(6, "ほかの端末からの連絡")] if relay and new.get("relay") else [])
    return max(0, before - after), len(gone), [(x[1], names.count(x)) for x in sorted(set(names))]


def _wait_name(key, w):
    """残っている待ちの (画面に出す順, 種類の名前)。"""
    kind, tag = w.get("kind"), key.partition(":")[2]
    if kind == "manual":
        return ((4, "ログイン待ち") if tag in HELD_TAGS else (5, f"名前つきの待ち（{tag}）") if tag
                else (0, "セッションが付けた待ち"))
    return {"permission": (1, "許可の確認"), "ask": (2, "選択肢の問い")}.get(kind, (3, "入力待ちの通知"))


def _unstale(rec):
    """判断待ちの決め直し待ち（stale）を外す（判定が起動しないまま終わったターン。pending-keep と同じ扱い）。"""
    p = rec.get("pending")
    if p and p.get("stale"):
        p["stale"] = False
        p.pop("stale_at", None)


def _cleared_meanwhile(rec, payload):
    """判定の前に読んだ一覧（payload の base_at = その一覧の at。一覧が無ければ省く）が、入れる時点までに手で
    下ろされたか（claude-state pending --clear）。下ろされていれば判定の結果を捨てる（前の一覧から作った結果で戻さない）。"""
    if "base_at" not in payload:
        return False
    cur = rec.get("pending")
    return not cur or cur.get("at") != payload["base_at"]


def _cut_after(rec, payload):
    """判定したターン（turn_at）が、判断待ちを下ろした時刻（記録の pending_cut_at）以前に終わったか。両方が数のときだけ比べる。"""
    cut, ta = rec.get("pending_cut_at"), payload.get("turn_at")
    return _num(cut) and _num(ta) and ta <= cut


def _newer_prompt(rec, payload):
    """判定したターン（payload の turn_at = その Stop の時刻）より後に、人が打ったか（記録の human_at）。"""
    ha, ta = rec.get("human_at"), payload.get("turn_at")
    return isinstance(ha, (int, float)) and isinstance(ta, (int, float)) and ha > ta


def peer_body(prompt):
    """他のセッションからのメッセージ（<cross-session-message> の中身）。そうでなければ None。"""
    m = _PEER.search(prompt) if isinstance(prompt, str) else None
    return m.group(1).strip() if m else None


def is_notice(prompt, markers=None, body=None):
    """他のセッションからのメッセージで、「通知」の印（本文に contains のどれか、または prefix のどれかで始まる）があるか。

    body を渡せばそれを本文とする（会話記録の origin.body から判定するとき）。
    """
    body = peer_body(prompt) if body is None else body.strip()
    if body is None:
        return False
    m = markers or DEFAULT_NOTICE
    return any(c and c in body for c in m.get("contains", ())) or any(x and body.startswith(x) for x in m.get("prefix", ()))


def merge_notice(user):
    """設定の state.notice を既定に重ねる。形が違えば ValueError。"""
    out = {k: list(v) for k, v in DEFAULT_NOTICE.items()}
    if user is None:
        return out
    if not isinstance(user, dict):
        raise ValueError(f"state.notice がオブジェクトでない: {user!r}")
    for k, v in user.items():
        if k not in out or not isinstance(v, list) or not all(isinstance(x, str) and x for x in v):
            raise ValueError(f"state.notice.{k} は空でない文字列のリスト: {v!r}")
        out[k] = list(v)
    return out


def merge_colors(user):
    """設定の state.colors を既定に重ねる。形が違えば ValueError。"""
    out = {s: dict(v) for s, v in DEFAULT_COLORS.items()}
    if user is None:
        return out
    if not isinstance(user, dict):
        raise ValueError(f"state.colors がオブジェクトでない: {user!r}")
    for s, v in user.items():
        if s not in STATES or not isinstance(v, dict):
            raise ValueError(f"state.colors.{s} が正しくない: {v!r}")
        for k, x in v.items():
            if k == "background":
                if x is not None and not (isinstance(x, str) and re.fullmatch(r"#[0-9a-fA-F]{6}", x)):
                    raise ValueError(f"state.colors.{s}.background は #rrggbb か null: {x!r}")
            elif k == "name":
                if x is not None and not (isinstance(x, int) and not isinstance(x, bool) and 0 <= x <= 255):
                    raise ValueError(f"state.colors.{s}.name は 0〜255 か null: {x!r}")
            else:
                raise ValueError(f"state.colors.{s} に知らないキー: {k}")
            out[s][k] = x
    return out


def background_for(state, colors, base):
    """その状態のペインの背景色。指定が無い（None）か知らない状態なら元の色。"""
    c = (colors.get(state) or {}).get("background") if state in STATES else None
    return c or base


def paint(text, state, colors):
    """ステータス行の名前に色を付ける（256 色の ANSI）。色の指定が無ければそのまま。"""
    n = (colors.get(state) or {}).get("name") if state in STATES else None
    return text if n is None else f"\033[38;5;{n}m{text}\033[0m"


DEFAULT_SUBAGENT_COLORS = {"running": 110}  # 動いているもの: 控えめな青
# 前の版の「終了済み」の色。表示をやめたので、設定に残っていても断らずに読み捨てる（後方互換）
IGNORED_SUBAGENT_COLORS = ("ended",)


def subagent_summary(rec, now, colors=None):
    """ステータス行の 1 区切り「sub: N」（動いているサブエージェントの数）。0 なら空文字。

    終わった背景のサブエージェントは数えない。Claude Code の一覧から消えたことを知る hook が無く、
    数が実物と合わずに増え続けるだけで、見てもやることが無いため（記録は bg の印のために残す）。
    now は前の版との呼び出しの互換のために受ける。
    """
    c = dict(DEFAULT_SUBAGENT_COLORS, **(colors or {}))
    raw = (rec or {}).get("agents")
    agents = [v for v in raw.values() if isinstance(v, dict)] if isinstance(raw, dict) else []
    n = sum(1 for v in agents if v.get("end") is None)
    if not n:
        return ""
    text = f"sub: {n}"
    return text if c.get("running") is None else f"\033[38;5;{c['running']}m{text}\033[0m"


def merge_subagent_colors(user):
    out = dict(DEFAULT_SUBAGENT_COLORS)
    if user is None:
        return out
    if not isinstance(user, dict):
        raise ValueError(f"state.subagent_colors がオブジェクトでない: {user!r}")
    for k, x in user.items():
        known = k in out or k in IGNORED_SUBAGENT_COLORS
        if not known or not (x is None or (isinstance(x, int) and not isinstance(x, bool) and 0 <= x <= 255)):
            raise ValueError(f"state.subagent_colors.{k} は 0〜255 か null: {x!r}")
        if k in out:
            out[k] = x
    return out


def kitty_conf_background(text):
    """kitty.conf の中身から background の値（最後の指定）を返す。無ければ None。"""
    found = None
    for line in (text or "").splitlines():
        m = re.match(r"\s*background\s+(#[0-9a-fA-F]{6})\s*$", line)
        if m:
            found = m.group(1)
    return found


def duration(seconds):
    s = max(0, int(seconds))
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m"
    if s < 86400:
        return f"{s // 3600}h{s % 3600 // 60:02d}m"
    return f"{s // 86400}d{s % 86400 // 3600}h"


def list_rows(entries, now):
    """state ファイルの中身のリストを、表示用の dict に（待受を先頭に、長く続いている順）。"""
    order = {"waiting": 0, "done": 1, "working": 2, "idle": 3}
    rows = []
    for e in entries:
        st = e.get("state")
        since = e.get("since") if isinstance(e.get("since"), (int, float)) else now
        rows.append({"role": e.get("role") or (f"w{e['window']}" if e.get("window") is not None else "?"),
                     "state": st, "minutes": int(max(0, now - since) // 60), "for": duration(now - since),
                     "reason": e.get("reason"), "session": e.get("session_id"), "window": e.get("window"),
                     "pending": len((_norm_pending(e.get("pending")) or {}).get("items") or [])})
    rows.sort(key=lambda r: (order.get(r["state"], 4), -r["minutes"], str(r["role"])))
    return rows


def format_list(rows):
    if not rows:
        return "（記録されたセッションは無い）"
    w = max(len(str(r["role"])) for r in rows)
    out = []
    for r in rows:
        extra = f"  ({r['reason']})" if r["state"] == "waiting" and r.get("reason") else ""
        if r["state"] == "waiting" and r.get("reason") == "pending" and r.get("pending"):
            extra = f"  (pending {r['pending']})"  # 判断待ちの件数（中身は claude-state pending で）
        out.append(f"{str(r['role']).ljust(w)}  {str(r['state']).ljust(7)}  {r['for']:>6}{extra}")
    return "\n".join(out)


def repaint_ops(entries, sock, colors, base, alive=lambda e: True, bg_of=None):
    """記録から塗り直す [(window id, 背景色)]。同じペインに記録が 2 つあれば新しい方。
    bg_of（記録 → 色）を渡せばそれで決める（claude-mode の sleep 色を含めるため）。"""
    best = {}
    for e in entries:
        w = e.get("window")
        if e.get("socket") != sock or not isinstance(w, int) or not alive(e):
            continue
        if w not in best or (e.get("updated") or 0) > (best[w].get("updated") or 0):
            best[w] = e
    return [(w, bg_of(e) if bg_of else background_for(e.get("state"), colors, base)) for w, e in sorted(best.items())]


def strip_mark(title):
    title = title or ""
    while title.startswith(MARK):
        title = title[len(MARK):]
    return title


def main_tab_ids(osw_list, left):
    """各 OS 窓の「main」タブ: 統括（role=left）のいるタブ。いなければその OS 窓のアクティブなタブ。"""
    out = set()
    for osw in osw_list:
        tabs = osw.get("tabs", [])
        hit = [t["id"] for t in tabs if any((w.get("user_vars") or {}).get("role") == left
                                            for w in t.get("windows", []))]
        if not hit:
            hit = [t["id"] for t in tabs if t.get("is_active")]
        out.update(hit)
    return out


def tab_mark_ops(osw_list, waiting_windows, left, clear=False):
    """タブの題の「●」を付け外しする操作 [(tab id, 新しい題)] を返す。

    main 以外のタブに waiting のペインがあれば付け、無ければ外す。clear なら全部外す（claude-view が
    standby タブを題で探す前など）。変える必要の無いタブは返さない。
    """
    mains = main_tab_ids(osw_list, left)
    waiting = set(waiting_windows or ())
    ops = []
    for osw in osw_list:
        for t in osw.get("tabs", []):
            title = t.get("title") or ""
            base = strip_mark(title)
            want = (not clear and t["id"] not in mains
                    and any(w.get("id") in waiting for w in t.get("windows", [])))
            new = MARK + base if want else base
            if new != title and base:
                ops.append((t["id"], new))
    return ops


def viewing(osw_list, wid):
    """ユーザーがそのペインを見ているか: OS 窓が前面で、そのタブが表示中で、ペインが入力先。

    ペインの is_focused はタブごとの「最後の入力先」なので、それだけでは決めない。
    kitty の窓が前面でなければ（別のアプリや別のデスクトップを見ていれば）見ていないとする。
    """
    hit = find_window(osw_list or [], wid)
    if not hit:
        return False
    osw, tab, w = hit
    return bool(osw.get("is_focused") and tab.get("is_active") and w.get("is_focused"))


def find_window(osw_list, wid):
    """(OS 窓, タブ, ペイン) か None。"""
    for osw in osw_list:
        for t in osw.get("tabs", []):
            for w in t.get("windows", []):
                if w.get("id") == wid:
                    return osw, t, w
    return None


TITLE_SOURCES = ("startup", "resume", "fork")  # Claude Code が SessionStart の sessionTitle を効かせる source


def session_title_output(enabled, event, payload, role, result):
    """SessionStart の hook の標準出力に出す、セッションの名前を役割にそろえる JSON の 1 行（出さないなら None）。

    enabled は設定 state.session_title、role はいまのペインの役割（apply が kitty から読み直して記録に書いたもの）、
    result は apply の結果。状態を記録した回（STATES）だけ出す: 入れ子の claude・kitty の外・ロックが取れない・
    off などの回は、どのペインのセッションか確かでないので名前を付けない。標準出力は Claude の文脈に入りうるので、
    出さないときは何も返さない。"""
    if enabled is not True or event != "SessionStart" or result not in STATES:
        return None
    if not isinstance(payload, dict) or payload.get("source") not in TITLE_SOURCES or payload.get("agent_id"):
        return None
    if not isinstance(role, str) or not role or payload.get("session_title") == role:
        return None  # 同じ名前なら出さない（resume のたびに名前を付け直す出力を文脈に入れない）
    return json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart", "sessionTitle": role}},
                      ensure_ascii=False) + "\n"


ROSTER_SAVE_SOURCES = TITLE_SOURCES  # 起動・resume・fork（clear・compact はタブが変わらないので呼ばない）


def roster_save_wanted(event, payload, role, result):
    """SessionStart の hook が、名簿の自動の保存（claude-roster save --auto）を 1 回呼ぶか（副作用なし）。

    役割のあるペインで、状態を記録した回（kitty の中・入れ子でない・ロックが取れた）の、本体のセッションの起動・
    resume・fork だけ。名簿の leads（役割 → そのタブの統括）に、5 分ごとのタイマーを待たずに載せるため。"""
    if event != "SessionStart" or result not in STATES or not isinstance(payload, dict):
        return False
    if payload.get("source") not in ROSTER_SAVE_SOURCES or payload.get("agent_id"):
        return False
    return isinstance(role, str) and bool(role)


def is_claude_argv(argv):
    if not argv:
        return False
    base = os.path.basename(argv[0])
    if base in ("claude", "claude.exe"):
        return True
    return base in ("node", "bun") and any("claude-code" in a or os.path.basename(a) == "claude" for a in argv[1:3])


def nested_claude(ancestors):
    """ancestors=[(argv, environ dict or None)]（近い順）。いちばん近い claude が別の claude の
    中から起動されたもの（環境に CLAUDECODE がある）なら True。

    ペインの中の claude が Bash ツールで起動した claude（-p など）が、親のペインの色を変えないように。
    """
    for argv, env in ancestors:
        if is_claude_argv(argv):
            # 値が空（CLAUDECODE= で起動された、など）なら入れ子ではない
            return bool(env) and bool(env.get("CLAUDECODE") or env.get("CLAUDE_CODE_CHILD_SESSION"))
    return False


def claude_pid(ancestors_with_pid):
    """[(pid, argv)] から、いちばん近い claude の pid（無ければ None）。"""
    for pid, argv in ancestors_with_pid:
        if is_claude_argv(argv):
            return pid
    return None

