"""claude-roster の名簿（副作用なし、テスト対象）。

名簿 = kitty の中の Claude Code セッションの一覧と配置。kitty を起動し直したり落ちたりしても、
同じ配置・フォルダ・モデル・会話（セッション ID）に戻すために使う。

  {"version": 1, "saved_at": 1795000000.0, "left": "main",
   "tabs": [{"title": "main", "roles": ["main", "dev-a", "dev-b"], "rows": [["dev-a"], ["dev-b"]]},
            {"title": "standby", "roles": ["dev-c"]}],
   "sessions": {"dev-a": {"session_id": "…", "cwd": "/…", "name": "dev-a", "kind": "interactive",
                          "model": "opus", "model_source": "config", "state": "running", …}}}

rows は統括（left）のいるタブだけ。左の列を除いた右側を、段（上から）× 横（左から）で表す（claude-view rows の形）。
state は running（claude が動いている）/ waiting（claude-wait が待っている）/ shell（claude がいない）。
寝かせた役割（claude-roster sleep）は sleeping: true・slept_at・sleep_place（寝かせる前のタブと段組みの位置）を持ち、
state は sleeping。ペインは無いが、どの保存でも消さず、restore では開かない（wake・名指し・--include-sleeping のときだけ）。
leads（任意）は {役割: その役割が最後に統括のいるタブにいたときの、そのタブの統括}（統括自身も載る）。claude-waits と
許可の待ちの知らせの回し先に使う（pick_lead）。standby・作業用のタブにいる間は前の値のまま、ペインが無くなっても消さない。
"""
import json
import os
import re
import shlex
import time

from geometry import left_column_edge
from parked import parked_bg_record
from view import (WORK_TAB, balance_rows, left_percent, overlay_ids, pin_rows, place_strays, read_rows, split_two,
                  tab_lead)

MARK = "● "  # claude-state が待受中のペインのいるタブの題に付ける印（lib/state.py の MARK と同じ）


def strip_mark(title):
    """タブの題から claude-state の印を外す（印の有無で別のタブとして記録しないように）。"""
    title = title or ""
    while title.startswith(MARK):
        title = title[len(MARK):]
    return title



VERSION = 1
SID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
# claude-view rows の "a,b/c" に入れるので、区切りや空白を含む名前は扱わない
ROLE_RE = re.compile(r"^[^\s,/'\"]+$")
STANDBY = "standby"
# 署名（変わったかどうか）に入れる項目。status や pid は 5 分ごとに変わるので入れない（世代が無駄に回らないように）
SIG_KEYS = ("session_id", "cwd", "model", "name", "kind", "absent_since", "sleeping", "config_dir")
SLEEP_KEYS = ("sleeping", "slept_at", "sleep_place")
SHELLS = {"bash", "zsh", "sh", "dash", "fish"}  # 閉じてよいペインの前面（claude が終わってシェルだけが残った）
NEXT_MAX_AGE = 300  # 続きの指示のファイルの有効期限（秒）。止められなかったあと、後で /exit したときに勝手に再開しないように


def tab_matches(osw_list):
    """動いている kitty のタブの題（印を外したもの）→ そのタブに当てる kitten @ launch の --match（id:<タブの id>）。

    題の文字で当てると、印の付いたタブ（「● standby」）が見つからず、同じ題の新しいタブを作ってしまうので、
    ls で見つけたタブの id で当てる。同じ題のタブが複数あれば、印の無いタブを先に（印を見ずに題で当てていた
    ころと同じタブ）、その中では ls の順で最初のタブ。"""
    out, marked = {}, {}
    for osw in osw_list or []:
        for tab in osw.get("tabs", []):
            if tab.get("id") is None:
                continue
            raw = tab.get("title") or ""
            title = strip_mark(raw)
            into = out if raw == title else marked
            into.setdefault(title, f"id:{tab['id']}")
    for title, match in marked.items():
        out.setdefault(title, match)
    return out


def launched_tab_match(stdout, tab_title):
    """--type=tab で開いたタブに、続けて足すときの --match。kitten @ launch が出す新しいペインの id から
    そのペインのタブ（window_id:）で当てる。id が読めなければ題で当てる（開いた直後のタブには印が無い）。"""
    text = (stdout or "").strip()
    if text.isdigit():
        return f"window_id:{text}"
    return f"title:^{re.escape(tab_title)}$"


def valid_sid(sid):
    return isinstance(sid, str) and bool(SID_RE.match(sid))


def valid_role(role):
    return isinstance(role, str) and bool(ROLE_RE.match(role))


# ---- コマンド行の読み取り -------------------------------------------------

def _opt(argv, i, names):
    """argv[i] が names のどれか（--x v / --x=v）なら (値, 次の位置)。違えば None。"""
    a = argv[i]
    for n in names:
        if a == n and i + 1 < len(argv):
            return argv[i + 1], i + 2
        if n.startswith("--") and a.startswith(n + "="):
            return a[len(n) + 1:], i + 1
    return None


def parse_argv(argv):
    """claude か claude-wait のコマンド行から {"tool", "session_id", "model", "name", "role"} を読む。

    どちらでもなければ None。claude-wait は bash や python3 から呼ばれるので、どの位置にあってもよい。
    """
    argv = list(argv or [])
    base = [os.path.basename(a) for a in argv]
    if "claude-wait" in base:
        i = base.index("claude-wait")
        rest = argv[i + 1:]
        pos, model, j = [], None, 0
        while j < len(rest):
            got = _opt(rest, j, ("--model",))
            if got:
                model, j = got
                continue
            got = _opt(rest, j, ("--prompt-file",))
            if got:  # 値（ファイルのパス）を位置引数に数えない
                j = got[1]
                continue
            if not rest[j].startswith("-"):
                pos.append(rest[j])
            j += 1
        if len(pos) >= 2:
            return {"tool": "claude-wait", "role": pos[0], "session_id": pos[1] if valid_sid(pos[1]) else None,
                    "model": model, "name": None}
        return None
    for i, b in enumerate(base):
        if b in ("claude", "claude.exe"):
            break
    else:
        return None
    out = {"tool": "claude", "role": None, "session_id": None, "model": None, "name": None}
    j = i + 1
    while j < len(argv):
        for key, names in (("session_id", ("--resume", "-r", "--session-id")), ("model", ("--model",)),
                           ("name", ("-n", "--name"))):
            got = _opt(argv, j, names)
            if got:
                out[key], j = got
                break
        else:
            j += 1
    if out["session_id"] is not None and not valid_sid(out["session_id"]):
        out["session_id"] = None
    out["fork_of"] = None
    if "--fork-session" in argv[i + 1:]:
        out["fork_of"] = out["session_id"]  # 分けた元の ID（このプロセスの ID ではない）
        # --resume <元の ID> --fork-session は新しい ID で始まる。元の ID を持っていると見なすと、元の役割を
        # 「どこかで開いている」と取り違えて wake・restore を断り、名簿にも元の ID を記録してしまう
        out["session_id"] = None
    return out


# ---- モデルの決め方 --------------------------------------------------------

def settings_model(cwd, read_text):
    """そのフォルダの .claude/settings.local.json、無ければ .claude/settings.json の model。"""
    if not cwd:
        return None
    for name in ("settings.local.json", "settings.json"):
        try:
            data = json.loads(read_text(os.path.join(cwd, ".claude", name)))
        except (OSError, ValueError):
            continue
        m = data.get("model") if isinstance(data, dict) else None
        if isinstance(m, str) and m:
            return m
    return None


def transcript_model(lines):
    """会話記録（jsonl の行、古い順）のうち、最後の本体の assistant の model。合成の応答（<synthetic>）は飛ばす。"""
    for line in reversed(list(lines)):
        if '"assistant"' not in line:
            continue
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if not isinstance(d, dict) or d.get("type") != "assistant" or d.get("isSidechain"):
            continue
        m = (d.get("message") or {}).get("model")
        if isinstance(m, str) and m and not m.startswith("<"):
            return m
    return None


def resolve_model(role, cwd, sid, argv_model, conf_models, settings_fn, transcript_fn):
    """(model, source)。順: 設定の roster.models > 起動時の --model > フォルダの settings > 会話記録。

    起動時の --model は、そのセッションを開いた人が選んだもので、フォルダの既定より強い（claude も同じ順で効かせる）。
    会話記録は /model で途中で変えたものも映るが、一時的な切り替えかもしれないので最後にする。
    """
    if isinstance(conf_models, dict) and isinstance(conf_models.get(role), str) and conf_models[role]:
        return conf_models[role], "config"
    if argv_model:
        return argv_model, "argv"
    m = settings_fn(cwd)
    if m:
        return m, "settings"
    m = transcript_fn(sid) if sid else None
    if m:
        return m, "transcript"
    return None, None


# ---- 名簿の組み立て --------------------------------------------------------

def pane_session(win, sessions_by_pid, sessions_by_sid):
    """ペインの前面のプロセスから、そのペインのセッションを読む。

    返り値 {"state", "session_id", "pid", "session"(JSON), "argv_model", "argv_name", "front_pid", "waiter_pid",
    "wait_id"(claude-wait の引数の ID。/clear のあとは session_id と違う)}。
    - claude の pid に ~/.claude/sessions/<pid>.json があれば、それが正（/clear で ID が変わっても追える）。
    - 無ければ（背景セッションの前面・起動の直後）コマンド行の --resume の ID で JSON を探す。
    - claude-wait だけが動いていれば waiting（まだ claude を開いていない）。
    """
    procs = win.get("foreground_processes") or []
    out = {"state": "shell", "session_id": None, "pid": None, "session": None, "argv_model": None,
           "argv_name": None, "front_pid": None, "waiter_pid": None, "cwd": None, "wait_id": None}
    parsed = [(p, parse_argv(p.get("cmdline"))) for p in procs]
    # 並び順によらず、先に claude-wait を拾う（claude が先に並んでも waiter を取りこぼさない）
    wait_info = None
    for p, info in parsed:
        if info and info["tool"] == "claude-wait":
            out["waiter_pid"], out["wait_id"] = p.get("pid"), info["session_id"]
            wait_info = info
            break
    for p, info in parsed:
        if not info or info["tool"] == "claude-wait":
            continue
        out["front_pid"] = p.get("pid")
        out["argv_model"], out["argv_name"] = info["model"], info["name"]
        out["cwd"] = p.get("cwd")
        js = sessions_by_pid.get(p.get("pid"))
        if js is None and info["session_id"]:
            js = sessions_by_sid.get(info["session_id"])
        sid = (js or {}).get("sessionId") or info["session_id"]
        if info.get("fork_of") and sid == info["fork_of"]:
            # 分けた直後、sessions/<pid>.json がまだ元の ID を持っていることがある。元の ID をこのペインの ID と
            # 見なすと、名簿で元の役割と ID が重なり、dedupe で元の役割の ID が消えうる
            sid, js = None, None
        out.update(state="running", session_id=sid if valid_sid(sid) else None, session=js,
                   pid=(js or {}).get("pid") or p.get("pid"))
        return out
    if wait_info:
        out.update(state="waiting", session_id=wait_info["session_id"], argv_model=wait_info["model"])
    return out


def build_roster(osw_list, sessions, left, fraction, conf_models=None, settings_fn=None, transcript_fn=None,
                 now=0.0, ignore=(), config_dir_fn=None, leads=()):
    """kitten @ ls と ~/.claude/sessions/*.json（dict のリスト）から名簿を作る。

    fraction(tab, window_id) → (x, y, w, h)（geometry.tab_pane_fraction）。role の無いペイン・overlay・
    ignore の role・名前に区切り文字を含む role は入れない（復元できないか、claude-view で扱えないため）。
    config_dir_fn(pid) → その claude の CLAUDE_CONFIG_DIR（既定の置き場なら None）。プロジェクトごとに
    設定の置き場を分けている（direnv の .envrc など）とき、開き直すのに同じ置き場が要るので名簿に残す。
    leads（view.leads）: タブごとの統括を view.tab_lead と同じ決め方で求め、そのタブの役割ごとに new["leads"] に書く。
    standby と作業用のタブ（view.WORK_TAB）は、統括の役がいても「統括のいないタブ」として数えない（standby に下げた
    統括の下に、standby の役全部が入ってしまわないように）。
    """
    settings_fn = settings_fn or (lambda cwd: None)
    transcript_fn = transcript_fn or (lambda sid: None)
    by_pid = {s.get("pid"): s for s in sessions if isinstance(s, dict) and s.get("pid")}
    by_sid = {s.get("sessionId"): s for s in sessions if isinstance(s, dict) and s.get("sessionId")}
    tabs, entries, skipped, lead_of = [], {}, [], {}
    for osw in osw_list:
        for tab in osw.get("tabs", []):
            skip = overlay_ids(tab)
            title = strip_mark(tab.get("title"))
            lead = None if title in (WORK_TAB, STANDBY) else tab_lead(tab, left, leads)
            roles = []
            for w in tab.get("windows", []):
                if w.get("id") in skip:
                    continue
                role = (w.get("user_vars") or {}).get("role")
                if not role or role in ignore:
                    continue
                if not valid_role(role) or role in entries:
                    skipped.append(role)
                    continue
                ps = pane_session(w, by_pid, by_sid)
                js = ps["session"] or {}
                cwd = js.get("cwd") or ps["cwd"] or w.get("cwd")
                model, source = resolve_model(role, cwd, ps["session_id"], ps["argv_model"], conf_models,
                                              settings_fn, transcript_fn)
                entries[role] = {
                    "session_id": ps["session_id"], "cwd": cwd, "name": js.get("name") or ps["argv_name"],
                    "kind": js.get("kind"), "status": js.get("status"), "state": ps["state"],
                    "pid": ps["pid"], "model": model, "model_source": source,
                    "window_id": w.get("id"), "tab": strip_mark(tab.get("title")),
                    "slot": (w.get("user_vars") or {}).get("slot"),
                }
                # 動いている claude の置き場。claude-wait が待っているだけのペインは、claude-wait の置き場（同じ環境で開く）
                cpid = (ps["front_pid"] or ps["pid"]) if ps["state"] == "running" else ps["waiter_pid"] if ps["state"] == "waiting" else None
                cdir = config_dir_fn(cpid) if config_dir_fn and cpid else None
                if cdir:
                    entries[role]["config_dir"] = cdir
                roles.append(role)
                if lead is not None:
                    lead_of[role] = lead
            if not roles:
                continue
            t = {"title": strip_mark(tab.get("title")), "roles": roles}
            if left in roles:
                # 入れなかったペイン（ignore など）は段組みからも外す（位置は元のタブの分割の木で計算する）
                kept = dict(tab, windows=[w for w in tab.get("windows", [])
                                          if (w.get("user_vars") or {}).get("role") in roles])
                t["rows"], unread = tab_rows(kept, left, fraction)
                if unread:
                    t["rows_unread"] = True  # carry_over が前に保存した段組みに戻す
            tabs.append(t)
    # 統括のいるタブを先頭に（復元のとき main タブとして最初に作る）
    tabs.sort(key=lambda t: 0 if "rows" in t else 1)
    dedupe_ids(entries)
    return {"version": VERSION, "saved_at": now, "left": left, "tabs": tabs, "sessions": entries,
            "skipped": skipped, "leads": lead_of}


UNREADABLE_LAYOUTS = ("stack", "tall")


def tab_rows(tab, left, fraction):
    """統括のタブの段組みと、木から読めなかったか（True なら仮の値）の組。

    stack（最大化中）と tall（claude-view hot）の間は splits の分割の木が ls に出ず、位置からはでたらめな段に
    なる。そのまま保存すると次の restore・reboot がその形を作るので、仮の値（タブの並びを 2 段に分けたもの。
    claude-view all と同じ形）を返し、carry_over で前に保存した段組みに戻す。
    splits では claude-view と同じく、最大化の間に足されて統括の列に入ったペインを段の先頭にせず、
    引数なしの equalize と同じ場所（人数の少ない段の右端）に置く。
    """
    if str(tab.get("layout") or "").partition(":")[0] in UNREADABLE_LAYOUTS:
        skip = overlay_ids(tab)
        roles = [(w.get("user_vars") or {}).get("role") for w in tab.get("windows", []) if w.get("id") not in skip]
        return split_two([r for r in roles if r and r != left]), True
    left_id = next((w.get("id") for w in tab.get("windows", []) if (w.get("user_vars") or {}).get("role") == left), None)
    rows, strays = read_rows(tab, left, fraction, left_column_edge(tab, left_id))
    return place_strays(rows, strays), False


def _keep_saved_rows(tabs, old, left):
    """rows_unread の付いたタブ（tab_rows が仮の値を入れた）の段組みを、前の名簿の段組みに戻す（tabs を書き換える）。

    前の名簿に段組みが無い（初めての保存、統括が変わった）ときは仮の値のまま（段組みが無いと restore が
    統括のタブを並べ直さず、セッションファイルも統括のタブを割らないため、無いよりは近い形を残す）。
    """
    prev = None
    if old and old.get("left") == left:
        prev = next((t["rows"] for t in old.get("tabs", []) if isinstance(t.get("rows"), list)), None)
    for t in tabs:
        if t.pop("rows_unread", False) and prev is not None:
            t["rows"] = [list(r) for r in prev]


def _fold_work_tab(tabs, sess, old):
    """claude-view equalize --window の作業用のタブ（view.WORK_TAB）を名簿に書かない（tabs・sess を書き換える）。

    並べ直しの途中に保存が重なると、ペインが一時的に作業用のタブにいる。その題を名簿に書くと、次の restore が
    そのタブを作ってしまうので、そこにいる役は前の名簿のタブ（無ければ standby）に置く。置いた先のタブは、
    役の並びを前の名簿の順に戻し（いまは並べ直しの途中で順がでたらめ）、段組みがあれば前の値のまま残す
    （rows_unread。stack・tall のときと同じ扱い）。
    前の名簿に載っていない役（前の保存より後に来た役）は standby に置く。次の保存で実際のタブに直る。
    """
    work = [t for t in tabs if t.get("title") == WORK_TAB]
    if not work:
        return
    tabs[:] = [t for t in tabs if t.get("title") != WORK_TAB]
    old_tabs = [t for t in (old or {}).get("tabs") or [] if isinstance(t, dict)]
    where = {r: t.get("title") for t in old_tabs for r in t.get("roles") or [] if t.get("title") != WORK_TAB}
    touched = set()
    for t in work:
        for role in t["roles"]:
            title = where.get(role) or STANDBY
            dest = next((x for x in tabs if x.get("title") == title), None)
            if dest is None:
                dest = {"title": title, "roles": []}
                tabs.append(dest)
            if role not in dest["roles"]:
                dest["roles"].append(role)
            if role in sess:
                sess[role]["tab"] = title
            touched.add(title)
    for x in tabs:
        if x.get("title") not in touched:
            continue
        prev = next((o for o in old_tabs if o.get("title") == x["title"]), None)
        if prev is not None:
            order = [r for r in prev.get("roles") or [] if r in x["roles"]]
            x["roles"] = order + [r for r in x["roles"] if r not in order]
        if "rows" in x:
            x["rows_unread"] = True


def dedupe_ids(entries):
    """同じセッション ID を 2 人が持たないようにする（claude-wait で別のペインへ移している途中など）。

    claude が動いている役割を正とし、待っているだけ・引き継いだだけの役割の ID は消す（restore で二重に開かず、
    名簿が check_roster で読めなくなって保存も復元も止まる、ということが無いように）。
    """
    rank = {"running": 0, "waiting": 1}
    holders = {}
    for role, e in entries.items():
        if e.get("session_id"):
            holders.setdefault(e["session_id"], []).append(role)
    for sid, roles in holders.items():
        if len(roles) < 2:
            continue
        roles.sort(key=lambda r: (rank.get(entries[r].get("state"), 2), 1 if entries[r].get("carried") else 0))
        for r in roles[1:]:
            entries[r]["session_id"] = None
            entries[r]["dup_of"] = roles[0]
    return entries


def carry_over(new, old, now, keep_seconds, drop_absent=False):
    """前の名簿から引き継ぐ。

    - ペインはあるが claude がいない（/exit してシェルに戻った）role は、前の ID・フォルダ・モデルを残す
      （次に開くとき、同じ会話に戻れるように）。
    - ペインごと無くなった role は absent_since を付けて残す（誤ってペインを閉じたときに戻せるように）。
      keep_seconds を過ぎたもの、drop_absent（手で save したとき = いまが正）のときは残さない。
    - 寝かせた role（sleeping）は、keep_seconds も drop_absent も見ずに残す（あとで wake で会話ごと戻すため）。
      ただし、その ID をいまほかの役割が開いていれば残さない（同じ ID を 2 人に持たせない。会話はそちらにある）。
    - leads は、前の名簿の行（形の正しいもの）に、いまのタブから決まった行を上書きする。absent の期限・drop_absent・
      寝かせたかに関係なく消さない（standby に下げた役割・ペインの無くなった役割にも、前の統括へ知らせを回すため）。
    """
    leads = carry_leads(new.get("leads"), (old or {}).get("leads"))
    if not old or not isinstance(old.get("sessions"), dict):
        tabs = [dict(t, roles=list(t["roles"])) for t in new["tabs"]]
        sess = {k: dict(v) for k, v in new["sessions"].items()}
        _fold_work_tab(tabs, sess, None)
        _keep_saved_rows(tabs, None, new.get("left"))
        return dict(new, tabs=tabs, sessions=sess, leads=leads)
    out = dict(new)
    sess = {k: dict(v) for k, v in new["sessions"].items()}
    _drop_fork_source_ids(sess, old["sessions"])
    held = {e.get("session_id") for e in sess.values() if e.get("session_id")}
    for role, e in sess.items():
        prev = old["sessions"].get(role)
        # ほかの役割がいま持っている ID は引き継がない（同じ ID を 2 人に持たせない）
        if prev and not e.get("session_id") and prev.get("session_id") and prev["session_id"] not in held:
            for k in ("session_id", "model", "model_source", "name", "kind", "config_dir"):
                e[k] = prev.get(k)
            if not e.get("config_dir"):
                e.pop("config_dir", None)
            e["carried"] = True
        # 同じ会話で置き場が読めなかった（環境を読めない・ペインの claude が入れ替わる途中）ときは前の置き場を残す
        elif (prev and e.get("session_id") and e["session_id"] == prev.get("session_id")
              and not e.get("config_dir") and prev.get("config_dir")):
            e["config_dir"] = prev["config_dir"]
        # fork で足した役割の分岐元（claude-roster fork）。ID がまだ無かったとき（起動の直後に足した項目）と、
        # 同じ会話のあいだだけ引き継ぐ（/clear で別の会話になれば、分岐元とは言えないので落とす）
        if (prev and isinstance(prev.get("forked_from"), dict) and "forked_from" not in e
                and (not prev.get("session_id") or prev.get("session_id") == e.get("session_id"))):
            e["forked_from"] = dict(prev["forked_from"])
    tabs = [dict(t, roles=list(t["roles"])) for t in new["tabs"]]
    _fold_work_tab(tabs, sess, old)
    _keep_saved_rows(tabs, old, new.get("left"))
    # 寝ている役割はタブに載っていなくても拾う（手で直した名簿などで、タブから漏れても失わないように）
    listed = [(t_old.get("title"), role) for t_old in old.get("tabs", []) for role in t_old.get("roles", [])]
    seen = {r for _, r in listed}
    listed += [(STANDBY, r) for r, e in old["sessions"].items() if r not in seen and (e or {}).get("sleeping")]
    for title, role in listed:
        prev = old["sessions"].get(role)
        if role in sess or not prev or role == new.get("left") or prev.get("session_id") in held:
            continue
        if prev.get("sleeping"):
            sess[role] = dict(prev, state="sleeping", window_id=None, pid=None)
            sess[role].pop("absent_since", None)
        else:
            if drop_absent:
                continue
            since = prev.get("absent_since") or now
            if now - since > keep_seconds:
                continue
            sess[role] = dict(prev, absent_since=since, state="absent", window_id=None, pid=None)
        if prev.get("session_id"):
            held.add(prev["session_id"])
        # 前と同じ題のタブに置く（無ければ standby）。段組みには入れない（いまの配置を崩さない）
        # 寝ている役割は、元のタブが閉じて無くなっていても、その題のタブを名簿に作って載せる（wake で元のタブに開く）
        _side_tab(tabs, title, create=bool(prev.get("sleeping")))["roles"].append(role)
    out["sessions"], out["tabs"], out["leads"] = sess, tabs, leads
    dedupe_ids(sess)
    return out


def clean_leads(leads):
    """leads の欄のうち形の正しい行（鍵も値も valid_role）だけの dict。欄が無い・形が違えば {}。
    おかしい行は黙って落とす（名簿全体を退けない。restore のための名簿を、この欄のせいで失わないように）。"""
    if not isinstance(leads, dict):
        return {}
    return {r: v for r, v in leads.items() if valid_role(r) and valid_role(v)}


def carry_leads(new_leads, old_leads):
    """前の名簿の leads に、いまのタブから決まった leads を上書きしたもの（消さない。片付けもしない）。"""
    out = clean_leads(old_leads)
    out.update(clean_leads(new_leads))
    return out


# ---- 役割 → 統括（claude-waits・許可の待ちの知らせの回し先） ------------------------------------

def roster_dir_of(env):
    """名簿の置き場（$CLAUDE_ROSTER_DIR → $XDG_DATA_HOME/claude-kitty → $HOME/.local/share/claude-kitty）。
    env だけから決め、どれも無ければ None（HOME の無い試験などで、手元の本物の名簿を読まないように）。"""
    if env.get("CLAUDE_ROSTER_DIR"):
        return env["CLAUDE_ROSTER_DIR"]
    if env.get("XDG_DATA_HOME"):
        return os.path.join(env["XDG_DATA_HOME"], "claude-kitty")
    if env.get("HOME"):
        return os.path.join(env["HOME"], ".local", "share", "claude-kitty")
    return None


def roster_path(env):
    """名簿のファイル（roster.json）のパス。置き場が決まらなければ None。"""
    d = roster_dir_of(env)
    return os.path.join(d, "roster.json") if d else None


def read_leads(env):
    """名簿の (leads の dict, 名簿の left)。読めない・無い・形が違えば ({}, None)。ロックは取らない
    （書く側が一時ファイル → os.replace なので、半端な中身は読まない）。roster.json が無い・読めないときは、
    1 つ前の世代（roster.json.1）を読む（世代を回す保存は、roster.json を .1 へ動かしてから書くので、その間は無い）。"""
    path = roster_path(env)
    if not path:
        return {}, None
    for p in (path, path + ".1"):
        try:
            with open(p, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        left = data.get("left") if valid_role(data.get("left")) else None
        return clean_leads(data.get("leads")), left
    return {}, None


def pick_lead(leads, roster_left, role, master, receivers):
    """role の知らせ（不在・受け取れない・期限切れ・許可の待ち）の回し先の統括と、注記（無ければ None）。副作用なし。

    - role が None・leads に無い・統括が role 自身・統括が名簿の left か master と同じ → master（今までどおり。
      統括 1 つの端末はここに入る。統括自身の待ちも今までどおり master へ）。
    - 統括が receivers（relay.receivers）に無い → master と、その理由の注記。
    - それ以外 → leads の統括。
    統括がいま動いているかは見ない（呼ぶ側が見る。waits.lead_for）。
    """
    lead = leads.get(role) if role and isinstance(leads, dict) else None
    if not lead or lead == role or lead == roster_left or lead == master:
        return master, None
    if lead not in (receivers or ()):
        return master, f"名簿の統括 {lead} は relay.receivers に無いので waits.master_role の {master} へ回した"
    return lead, None


def _drop_fork_source_ids(sess, old_sessions):
    """fork で足した役割（前の名簿に forked_from）が、分けた元の ID を持っていたら外す（sess は書き換える）。

    分けた直後の sessions/<pid>.json は元の ID を持っていることがある（pane_session はコマンド行の --fork-session で
    外すが、コマンド行が読めないときのため）。build_roster の dedupe が元の役割の ID を消していたら（dup_of）戻す。
    """
    for role, e in sess.items():
        ff = (old_sessions.get(role) or {}).get("forked_from")
        if not isinstance(ff, dict) or not ff.get("session_id") or ff.get("role") == role:
            continue
        sid = ff["session_id"]
        if e.get("session_id") != sid:
            continue
        e["session_id"] = None
        for r2, e2 in sess.items():
            if (r2 != role and e2.get("dup_of") == role and not e2.get("session_id")
                    and (old_sessions.get(r2) or {}).get("session_id") == sid):
                e2["session_id"] = sid
                e2.pop("dup_of", None)


def _side_tab(tabs, title, create=False):
    """段組みの無い、題が title のタブ（無ければ standby。それも無ければ作る）。

    create: 題が title のタブがどこにも無ければ、standby でなくその題で作る（統括のタブと同じ題なら作らない）。
    """
    dest = next((t for t in tabs if t["title"] == title and "rows" not in t), None)
    if dest is None and create and title and not any(t["title"] == title for t in tabs):
        dest = {"title": title, "roles": []}
        tabs.append(dest)
    if dest is None:
        dest = next((t for t in tabs if t["title"] == STANDBY), None)
    if dest is None:
        dest = {"title": STANDBY, "roles": []}
        tabs.append(dest)
    return dest


def signature(roster):
    """名簿が意味のある変化をしたか比べるための値（保存の時刻・状態・pid・window id は入れない）。"""
    if not roster:
        return None
    sess = {r: {k: e.get(k) for k in SIG_KEYS} for r, e in (roster.get("sessions") or {}).items()}
    tabs = [(t.get("title"), t.get("roles"), t.get("rows")) for t in roster.get("tabs", [])]
    return json.dumps({"left": roster.get("left"), "tabs": tabs, "sessions": sess}, sort_keys=True)


def has_control(text):
    """改行などの制御文字を含むか（kitty のセッションファイルは 1 行 1 命令なので、改行で行を足せてしまう）。"""
    return any(ord(c) < 32 or ord(c) == 127 for c in text)


def check_roster(roster):
    """読み込んだ名簿の形を確認する。おかしければ ValueError（壊れた名簿で別のセッションを開かないように）。"""
    if not isinstance(roster, dict) or roster.get("version") != VERSION:
        raise ValueError("名簿の形か版が違う")
    sess = roster.get("sessions")
    if not isinstance(sess, dict) or not isinstance(roster.get("tabs"), list):
        raise ValueError("名簿に sessions か tabs が無い")
    seen = {}
    for role, e in sess.items():
        if not valid_role(role):
            raise ValueError(f"役割の名前が使えない: {role!r}")
        sid = e.get("session_id")
        if sid is not None and not valid_sid(sid):
            raise ValueError(f"{role} のセッション ID の形が違う: {sid!r}")
        if sid and sid in seen:
            raise ValueError(f"{seen[sid]} と {role} が同じセッション ID {sid[:8]} を持っている")
        if sid:
            seen[sid] = role
        cdir = e.get("config_dir")
        if cdir is not None and not (isinstance(cdir, str) and cdir.startswith("/") and not has_control(cdir)):
            raise ValueError(f"{role} の config_dir が絶対パスでない（か制御文字を含む）: {cdir!r}")
        cwd = e.get("cwd")
        if cwd is not None and not (isinstance(cwd, str) and not has_control(cwd)):
            raise ValueError(f"{role} の cwd に制御文字がある: {cwd!r}")
        ff = e.get("forked_from")
        if ff is not None and not (isinstance(ff, dict) and isinstance(ff.get("role"), str)
                                   and (ff.get("session_id") is None or valid_sid(ff.get("session_id")))):
            raise ValueError(f"{role} の forked_from の形が違う: {ff!r}")
    for t in roster["tabs"]:
        for role in t.get("roles", []):
            if role not in sess:
                raise ValueError(f"タブ {t.get('title')} の {role} が sessions に無い")
    return roster


# ---- 復元 ------------------------------------------------------------------

def rows_spec(rows):
    """[["a","b"],["c"]] → "a,b/c"（claude-view rows に渡す形）。"""
    return "/".join(",".join(r) for r in rows if r)


def filter_rows(rows, keep):
    return [r2 for r2 in ([x for x in r if x in keep] for r in rows or []) if r2]


def restore_rows(rows, keep, pins, max_rows=None):
    """名簿の段組みから、開く・並べ直す段組みを作る（keep の役だけ、pins を 1 段目の先頭に）。

    max_rows（設定の view.max_rows）があり、段の数がそれを超えていれば、読む順のまま max_rows 段に切り直す
    （利用者「復元のときも2段にそろえてください」）。上限以下の段組みは名簿のまま（6/4 を 5/5 にしない）。
    切り直したあとにもう一度 pin_rows をかけるのは、claude-view rows が渡された段に最後に pin_rows をかける
    ため（pins が 1 段目に収まらないときも、ここで作る期待値と実際の配置をそろえる）。
    """
    rows = pin_rows(filter_rows(rows, keep), pins)
    if max_rows is not None and len(rows) > max_rows:
        rows = pin_rows(balance_rows(rows, max_rows), pins)
    return rows


def pane_command(role, entry, wait_cmd, new=False, prompt_file=None):
    """ペインで動かすコマンド（argv）。セッション ID があれば claude-wait で resume、無ければシェル。

    new（claude-roster new）: claude-wait に --new を付け、最初の 1 回をその ID の新しい会話として始めさせる。
    prompt_file: 最初の文のファイル（claude-wait が読んで消す。new のときだけ）。名簿から作るコマンドには付けない。"""
    sid = entry.get("session_id")
    if not sid:
        return ["bash", "-l"]
    inner = [wait_cmd, role, sid]
    if entry.get("model"):
        inner += ["--model", entry["model"]]
    if entry.get("name") and entry["name"] != role:
        inner.append("--rename")  # resume では -n が効かないので、claude-wait が /rename の案内を出す
    if new:
        inner.append("--new")
        if prompt_file:
            inner += ["--prompt-file", prompt_file]
    # 設定の置き場（名簿の config_dir）と、claude の代わりに開くコマンド（設定の roster.claude）は環境で渡す
    env = []
    if entry.get("config_dir"):
        env.append(f"CLAUDE_CONFIG_DIR={entry['config_dir']}")
    if entry.get("claude"):
        env.append(f"CLAUDE_WAIT_CLAUDE={entry['claude']}")
    if env:
        inner = ["env"] + env + inner
    # ログインシェルの PATH（~/.local/bin など）で claude を見つける。claude-wait が最後にシェルへ戻る
    return ["bash", "-lic", shlex.join(inner)]


def claude_for(cwd, mapping, expand=os.path.expanduser):
    """設定の roster.claude（フォルダ → コマンド）から、cwd に当たるもの。いちばん長く当たるフォルダを選ぶ。

    コマンドの先頭の ~ は広げる（claude-wait は CLAUDE_WAIT_CLAUDE をそのまま 1 語として起動するため）。"""
    if not cwd or not mapping:
        return None
    cwd = os.path.normpath(cwd)
    best = None
    for folder, cmd in mapping.items():
        f = os.path.normpath(expand(folder))
        if cwd == f or cwd.startswith(f.rstrip("/") + "/"):
            if best is None or len(f) > len(best[0]):
                best = (f, cmd)
    return expand(best[1]) if best else None


def _launch_line(role, entry, wait_cmd, extra=()):
    args = ["launch", "--title", role, "--var", f"role={role}"]
    if entry.get("slot"):
        args += ["--var", f"slot={entry['slot']}"]
    if entry.get("cwd"):
        args += ["--cwd", entry["cwd"]]
    args += list(extra)
    return shlex.join(args + pane_command(role, entry, wait_cmd))


def _focus_line(role):
    """セッションファイルで role のペインに入力先を移す行。

    kitty の var: の照合は正規表現の部分一致（re.search。kitty 0.51 で確認）なので、`var:role=dev` は dev-2 にも当たる。
    役割の名前全体に当てるため ^…$ で囲み、名前の中の記号は re.escape する（行の残りはそのまま kitty に渡る）。"""
    pattern = f"^{re.escape(role)}$"
    if re.search(r"[()\\]", role):
        # 括弧とバックスラッシュは kitty の検索式の文字でもあり、そのままでは式として読めない・別の意味になる。引用符で囲めば、
        # 中はバックスラッシュを重ねるだけでそのまま正規表現に渡る（kitty 0.51 の search_query_parser で確認）
        return 'focus_matching_window var:"role=' + pattern.replace("\\", "\\\\") + '"'
    return f"focus_matching_window var:role={pattern}"


def main_tab_lines(left, rows, sessions, wait_cmd, pinned=()):
    """統括のタブ: 左に統括、右に段組みどおり（等分割に近い比で。最後は claude-view rows で正確にそろえる）。

    kitty のセッションの launch は、いま前にあるペインを割る（--bias は新しいペインの割合）。
    claude-view の plan と同じく、先に各段の先頭を縦に積み、そのあと段の中を左から埋める。
    pinned（設定の view.pinned。常時表示）は claude-view と同じく 1 段目の先頭に置く。left と同じもの・
    sessions に無いものは置かない。
    """
    rows = pin_rows(rows, [p for p in pinned if p != left and p in sessions])
    out = [_launch_line(left, sessions[left], wait_cmd)]
    if not rows:
        return out
    out.append(_launch_line(rows[0][0], sessions[rows[0][0]], wait_cmd,
                            ["--location=vsplit", f"--bias={100 - left_percent(rows)}"]))
    n = len(rows)
    for i in range(1, n):
        out.append(_focus_line(rows[i - 1][0]))
        out.append(_launch_line(rows[i][0], sessions[rows[i][0]], wait_cmd,
                                ["--location=hsplit", f"--bias={round(100 * (n - i) / (n - i + 1))}"]))
    for row in rows:
        k = len(row)
        for j in range(1, k):
            out.append(_focus_line(row[j - 1]))
            out.append(_launch_line(row[j], sessions[row[j]], wait_cmd,
                                    ["--location=vsplit", f"--bias={round(100 * (k - j) / (k - j + 1))}"]))
    return out


def plan_restore(roster, present_roles, busy, only=None, include_absent=False, include_sleeping=False):
    """復元で開く role と、開かない理由を決める。

    present_roles: いまの kitty にいる role。busy: {session_id: 理由}（どこかで動いている・待っている）。
    only: 指定があれば、その role だけ（absent でも、寝ていても開く）。
    返り値 (launch: [role], skipped: [(role, 理由)])。
    """
    sess = roster["sessions"]
    order = [r for t in roster["tabs"] for r in t["roles"]]
    if only:
        unknown = [r for r in only if r not in sess]
        if unknown:
            raise ValueError("名簿に無い役割: " + ", ".join(unknown))
        order = [r for r in order if r in only]
    launch, skipped = [], []
    for role in order:
        e = sess[role]
        if role in present_roles:
            continue
        if e.get("sleeping") and not include_sleeping and not only:
            skipped.append((role, "寝かせてある（claude-roster wake か、--include-sleeping か、役割を名指しで開く）"))
            continue
        if e.get("absent_since") and not include_absent and not only:
            skipped.append((role, "保存の前からペインが無かった（--include-absent か、役割を名指しで開く）"))
            continue
        sid = e.get("session_id")
        if sid and sid in busy:
            skipped.append((role, f"{sid[:8]} は{busy[sid]}（二重に開かない）"))
            continue
        launch.append(role)
    return launch, skipped


def _stack_lines(roles, sess, wait_cmd, max_rows):
    """統括のいないタブのペイン。max_rows が無ければ縦 1 列、あれば max_rows 段までに組む。

    段に組むときは main_tab_lines と同じく、先に各段の先頭を縦に積み、そのあと段の中を左から埋める
    （最初のペインはタブを開いたときのものなので位置を付けない）。
    """
    if max_rows is None:
        return [_launch_line(role, sess[role], wait_cmd, [] if i == 0 else ["--location=hsplit"])
                for i, role in enumerate(roles)]
    rows = balance_rows([[r] for r in roles], max_rows)
    out = [_launch_line(rows[0][0], sess[rows[0][0]], wait_cmd)]
    n = len(rows)
    for i in range(1, n):
        out.append(_focus_line(rows[i - 1][0]))
        out.append(_launch_line(rows[i][0], sess[rows[i][0]], wait_cmd,
                                ["--location=hsplit", f"--bias={round(100 * (n - i) / (n - i + 1))}"]))
    for row in rows:
        k = len(row)
        for j in range(1, k):
            out.append(_focus_line(row[j - 1]))
            out.append(_launch_line(row[j], sess[row[j]], wait_cmd,
                                    ["--location=vsplit", f"--bias={round(100 * (k - j) / (k - j + 1))}"]))
    return out


def session_file(roster, launch, wait_cmd, header="", pinned=(), max_rows=None):
    """kitty のセッションファイルの本文。launch の role だけを開く（統括は必ず先頭のタブの左）。

    統括のタブ以外は、名簿のタブの題のまま作り、縦に積む（claude-view は standby を題で探す）。
    max_rows（設定の view.max_rows）があれば、統括のタブの段も、統括のいないタブも、その段の数までにする
    （restore_rows・_stack_lines）。
    pinned（設定の view.pinned）は、名簿で別のタブや段にいても統括のタブの 1 段目の先頭に開く
    （保存したあとで設定に足した役割も、開き直したときから常時表示にするため）。
    """
    sess, left = roster["sessions"], roster["left"]
    keep = set(launch)
    lines = [f"# {header}" if header else "# claude-roster が名簿から作った", ""]
    main = next((t for t in roster["tabs"] if "rows" in t), None)
    first = True
    placed = set()
    if main and left in keep:
        lines += ["new_tab " + shlex.quote(main["title"] or "main"), "layout splits"]
        rows = restore_rows(main.get("rows"), keep, [p for p in pinned if p in keep and p != left], max_rows)
        lines += main_tab_lines(left, rows, sess, wait_cmd)
        placed = {left} | {r for row in rows for r in row}
        # 段組みに無かったが統括のタブにいた role（段の計算から漏れたもの）は standby に回す
        rest_main = [r for r in main["roles"] if r in keep and r not in placed]
        lines.append(_focus_line(left))
        first = False
    else:
        rest_main = [r for r in (main["roles"] if main else []) if r in keep and r != left]
    others = []
    for t in roster["tabs"]:
        if t is main:
            continue
        roles = [r for r in t["roles"] if r in keep and r not in placed]
        if t["title"] == STANDBY:
            roles = rest_main + roles
            rest_main = []
        if roles:
            others.append((t["title"] or STANDBY, roles))
    if rest_main:
        others.append((STANDBY, rest_main))
    for title, roles in others:
        lines += ["", "new_tab " + shlex.quote(title), "layout splits"]
        lines += _stack_lines(roles, sess, wait_cmd, max_rows)
        first = False
    if first:
        return None  # 開くものが無い
    return "\n".join(lines) + "\n"


def launch_args(role, entry, wait_cmd, tab_title, tab_match, command=None, place=None):
    """動いている kitty に 1 人足す kitten @ launch の引数（フォーカスは動かさない）。

    tab_match: 足す先のタブがあればその --match（tab_matches・launched_tab_match）。無ければ None で、
    tab_title の新しいタブを作る。
    command: ペインで動かすコマンド（argv）。省けば pane_command（claude-wait で resume）。
    place: 足す場所 (隣にするペインの window id, "vsplit"／"hsplit")（view.side_slot）。無ければ、そのタブの前にあるペインの下。"""
    args = ["launch", "--keep-focus", "--title", role, "--var", f"role={role}"]
    if entry.get("slot"):
        args += ["--var", f"slot={entry['slot']}"]
    if entry.get("cwd"):
        args += ["--cwd", entry["cwd"]]
    if tab_match:
        args += ["--type=window", "--match", tab_match]
        args += ["--next-to", f"id:{place[0]}", f"--location={place[1]}"] if place else ["--location=hsplit"]
    else:
        args += ["--type=tab", "--tab-title", tab_title]
    return args + (list(command) if command is not None else pane_command(role, entry, wait_cmd))


def target_tab(roster, role, pinned=()):
    """足すときに入れるタブの題。統括のタブの役と常時表示（pinned）は standby に入れて、claude-view rows で前に出す。"""
    if role in pinned:
        return STANDBY
    for t in roster["tabs"]:
        if role in t["roles"]:
            return STANDBY if "rows" in t else (t["title"] or STANDBY)
    return STANDBY


# ---- restart ---------------------------------------------------------------

IDLE_WORDS = ("", "idle", "done")
# 待受中のうち、同じ会話を開き直してよい待ちの鍵: 手で付けた「問いを残した」（claude-state waiting、tag なし）だけ。
# 判断待ちの一覧（pending）は waits の外にあり、resume の SessionStart で戻るので、いつでもよい
REOPEN_OK_WAITS = ("manual",)


def wait_refusal(word, rec):
    """claude-state から見て、同じ会話を開き直してよいか（restart・fork の元・reboot で共通）。
    よければ None、だめなら理由の断片。

    空・idle・done はよい。waiting（待受中）は「何も実行しておらず、人の返事を待っている」ときだけよい:
    記録（rec）で本体が動いておらず（main が偽）、動いているサブエージェントも無く（待ちが 1 つでもあると、背景の
    サブエージェントが動いていても waiting になる。lib/state.py の derive）、残っているのが、セッションが付けた待ち（tag なし）と判断待ち
    （pending）だけのとき。許可の確認・AskUserQuestion・通知の待ちは、その場の画面の上の問いで、開き直すと消える。
    名前つき（tag つき）の待ち（claude-browser login wait の login など）は、背景で動くツールが付け外しする印で、開き直すと
    ツールの待ちと食い違いうる。relay（別の端末から届いて渡していない）は開き直すと印が外れる。どれも断る。"""
    if word in IDLE_WORDS:
        return None
    if word != "waiting":
        return f"claude-state={word}"
    if not isinstance(rec, dict):
        return "claude-state=waiting。記録が読めず、本体やサブエージェントが動いていないか分からない"
    from state import normalize, running_agents
    r = normalize(rec)
    if r.get("main") or running_agents(r):
        return "claude-state=waiting。待受中だが、本体か背景のサブエージェントが動いている"
    for k, w in sorted(r["waits"].items()):
        kind = w.get("kind")
        if k in REOPEN_OK_WAITS and kind == "manual" and not w.get("hold"):
            continue
        if kind == "manual":
            return f"claude-state=waiting。名前つきの待ち（{k.partition(':')[2] or k}）がある（ツールが付けた印。開き直すと食い違う）"
        if kind == "ask":
            return "claude-state=waiting。AskUserQuestion の問いに答える途中"
        if kind in ("permission", "notify"):
            return "claude-state=waiting。許可の確認か入力の求めが出ている"
        return f"claude-state=waiting。開き直してよいか分からない待ち（{kind}）がある"
    if r.get("relay"):
        return "claude-state=waiting。別の端末から届いた知らせ（claude-relay）を渡していない"
    return None


def wait_mark_lost(rec):
    """開き直すと外れる待受中の印があるか: セッションが付けた待ち（tag なし）があって、判断待ち（pending）が無い・決め直し待ち。
    resume の SessionStart は待ち（waits）を空にし、判断待ちだけを戻す（lib/state.py の transition）。"""
    if not isinstance(rec, dict):
        return False
    from state import normalize, pending_active
    r = normalize(rec)
    return any(k in REOPEN_OK_WAITS for k in r["waits"]) and not pending_active(r)


def restart_blocked(role, pane, session_json, waiter):
    """起動し直せない理由のうち、待っても解けないもの（文字列）。無ければ None。

    自分を予約で開き直すとき（bin/claude-roster の RestartWorker）は、いまターンの途中なので、予約の前に見るのはこちらだけ。
    pane: pane_session() の結果。session_json: そのセッションの ~/.claude/sessions の JSON。
    waiter: そのセッションを開いた claude-wait の記録 {"pid"}（無ければ None）。"""
    if pane is None:
        return f"{role} のペインが kitty に無い（claude-roster restore {role} で開く）"
    if pane["state"] != "running" or not pane.get("session_id"):
        return f"{role} のペインで claude が動いていない（{pane['state']}）"
    if not session_json:
        return f"{role} のセッションの記録（~/.claude/sessions）が見つからない"
    if not waiter or not pane.get("waiter_pid") or waiter.get("pid") != pane["waiter_pid"]:
        return (f"{role} の claude は、続きの指示に対応した claude-wait から開かれていない"
                "（止めるとシェルに戻るだけなので止めない。一度 /exit して claude-wait で開き直す）")
    return None


def restart_not_idle(role, session_json, state_word, state_rec=None):
    """起動し直せない理由のうち、待てば解けるもの（idle でない）。idle なら None。

    state_word: claude-state get の 1 語（無ければ ""）。
    state_rec: claude-state の記録（waiting のとき、開き直してよい待ちかを見る。wait_refusal）。"""
    status = (session_json or {}).get("status")
    if status != "idle":
        hint = "。背景のシェルが残っているかもしれない（claude-roster status で見る）" if status == "shell" else ""
        return f"{role} は idle でない（status={status}）{hint}"
    why = wait_refusal(state_word, state_rec)
    return f"{role} は idle でない（{why}）" if why else None


def restart_refusal(role, pane, session_json, state_word, waiter, state_rec=None):
    """いますぐ起動し直してよいか。だめなら理由（文字列）、よければ None。引数は上の 2 つと同じ。

    保護するプロセス（view.guard）は見ない: 開き直すのは 1 人の claude だけで、窓は動かさず、全画面のアプリの邪魔をしない。"""
    return (restart_blocked(role, pane, session_json, waiter)
            or restart_not_idle(role, session_json, state_word, state_rec))


def stop_target(pane, session_json, sessions, allow_bg=False):
    """SIGTERM を送る pid。

    ふつうは前面の claude。背景セッション（kind=bg）は daemon の中の、そのセッションの host が本体で、
    前面を止めても終わらない。JSON の pid がそれ。daemon 本体を止めると他の背景セッションも落ちるので、
    同じ pid を持つセッションが他にあれば None（止めない）。
    """
    if (session_json or {}).get("kind") != "bg":
        return pane.get("front_pid")
    if not allow_bg:
        return None  # 実物の背景セッションで確認していないので、明示したときだけ
    pid = session_json.get("pid")
    if not pid:
        return None
    shared = [s for s in sessions if s.get("pid") == pid and s.get("sessionId") != session_json.get("sessionId")]
    return None if shared else pid


def parked_record(pane, session_json, sessions):
    """ペインの会話が背景に移っていれば（← や /bg）、続きを持つ背景セッション（kind=bg）の記録。違えば None。

    前面の claude（kind=interactive、parkedJobId あり）は古い ID のまま idle で残り、会話の続きは daemon の中の host
    （別の ID）に書かれる。組の引き方は lib/parked.py。sessions は生きている記録だけ（死んだ host とは組にしない）。
    前面の記録がそのペインの前面の pid のものでなければ（コマンド行の ID で引いた記録など）組にしない。"""
    if not pane or not session_json or session_json.get("pid") != pane.get("front_pid"):
        return None
    bg = parked_bg_record(sessions, session_json)
    if bg is None or not valid_sid(bg.get("sessionId")) or not isinstance(bg.get("pid"), int):
        return None
    return bg


# claude stop に渡す job id（実物では sessionId の頭 8 文字の形）。先頭の - を許さない（オプションと取り違えない）
JOB_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")  # fullmatch で当てる（$ は末尾の改行を通す）


def parked_stop_argv(claude, bg):
    """背景に移った会話の host を止めるコマンド（claude stop <jobId>）。jobId の形が違えば None。

    実物（2026-12、linux）で、claude stop <長い sessionId> は「No session matching」で rc=1、
    claude stop <jobId> は stopped で rc=0 になり、host は数秒で消え、supervisor は起動し直さなかった。"""
    job = (bg or {}).get("jobId")
    if not isinstance(job, str) or not JOB_RE.fullmatch(job) or not claude:
        return None
    return [claude, "stop", job]


def parked_front_refusal(role, front_sj, state_word, state_rec=None):
    """背景に移った会話の前面（古い ID の claude）が idle か。だめなら理由、よければ None。
    前面の記録は背景が busy でも idle のままなので、背景の記録（restart_refusal）と両方を見る。
    claude-state の待受中は restart_refusal と同じ規則（wait_refusal）。"""
    status = (front_sj or {}).get("status")
    if status != "idle":
        return f"{role} の前面の claude は idle でない（status={status}）"
    why = wait_refusal(state_word, state_rec)
    if why:
        return f"{role} の前面の claude は idle でない（{why}）"
    return None


def parked_front_same(front_sj, now_sj):
    """止める直前に読んだ前面の記録が、最初に見たものと同じ会話のままか（同じ ID・同じ parkedJobId）。"""
    return bool(now_sj) and all(now_sj.get(k) == front_sj.get(k) for k in ("sessionId", "parkedJobId", "kind"))


def reopened_record(sessions, sid, stopped):
    """開き直した claude の記録。sid の生きている記録のうち、止めた pid でなく、前面の会話として開いたもの
    （kind=bg は daemon の中の背景セッションで、前面に開いたことにならない）。"""
    for s in sessions:
        if s.get("sessionId") == sid and s.get("pid") not in stopped and s.get("kind") != "bg":
            return s
    return None


def reopened_note(role, rec, parked):
    """開き直したあとの /rename の案内。背景に移った会話を開き直すと、名前が変わることがある（実物で 1 例、
    <役割>-f9 のような名前になった）。parked のときは、名前が役割と違うときだけ具体的に出す。"""
    if not parked:
        return f"/rename {role} が要るかもしれない"
    name = (rec or {}).get("name")
    if isinstance(name, str) and name and name != role:
        return f"名前が {name} になった。/rename {role} を"
    return None


def parked_plan_lines(role, old_sid, bg, host, front, cwd, model):
    """背景に移った会話の restart で、何を止めてどの ID を開き直すか（--dry-run と実行の前に出す 2 行）。"""
    new = bg["sessionId"]
    return [f"{role}: 背景に移った会話（前面は {old_sid[:8]}、続きは {new[:8]}）。{new[:8]} を {cwd} / "
            f"モデル {model or '既定'} で、このペインの前面に開き直す",
            f"  止める: 背景の host（pid {host}。claude stop {bg.get('jobId')}）→ 止まったのを確認してから前面（pid {front}）"]


def next_payload(waiter_pid, wait_id, sid, cwd, model, now):
    """wait_id: claude-wait の引数の ID（ファイルの名前）。sid: 開き直す ID（/clear のあとは wait_id と違う）。"""
    return {"waiter_pid": waiter_pid, "wait_id": wait_id, "session_id": sid, "cwd": cwd, "model": model, "at": now,
            "by": "claude-roster restart"}


def read_next(text, waiter_pid, wait_id, now, max_age=NEXT_MAX_AGE):
    """続きの指示のファイルの中身を確認して {"session_id", "cwd", "model"} を返す。使えなければ None。

    別の claude-wait 宛て・別の claude-wait の ID 宛て・古いもの（止められずに残ったもの）・ID の形が違うものは使わない。
    claude-roster sleep の「終わる」の指示（exit_payload）なら {"action": "exit"}。
    """
    try:
        d = json.loads(text)
    except (TypeError, ValueError):
        return None
    if not isinstance(d, dict) or d.get("waiter_pid") != waiter_pid or d.get("wait_id") != wait_id:
        return None
    at = d.get("at")
    if not isinstance(at, (int, float)) or not (now - max_age <= at <= now + 5):
        return None
    if d.get("action") == "exit":
        return {"action": "exit"}
    if d.get("action") is not None or not valid_sid(d.get("session_id")):
        return None  # 知らない指示は使わない（勝手に開き直さない）
    cwd, model = d.get("cwd"), d.get("model")
    if cwd is not None and not (isinstance(cwd, str) and cwd):
        return None
    if model is not None and not (isinstance(model, str) and model):
        return None
    return {"session_id": d["session_id"], "cwd": cwd, "model": model}


# ---- fork ------------------------------------------------------------------

# fork で作る役割の名前。フォルダの名前と -n の名前にもなるので、ROLE_RE より狭くする（英数字とハイフン）
FORK_ROLE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]*$")


def fork_refusal(src, new, entry, pane, session_json, state_word, taken, busy, state_rec=None):
    """分岐してよいか。だめなら理由（文字列）、よければ None。

    entry: 名簿の src の項目（無ければ None）。pane: src のペインの pane_session()（ペインが無ければ None）。
    session_json: src の ~/.claude/sessions の JSON。state_word: claude-state get の 1 語。
    taken: 使われている役割の名前（いまの kitty のペインと名簿。寝ている・ペインの無い役割も入る）。
    busy: busy_sessions() の {session_id: 理由}。state_rec: src の claude-state の記録（wait_refusal）。
    元が動いているときは idle のときだけ（ターンの途中で分けると、新しい側がやりかけのターンを持って始まる）。
    待受中は restart と同じ規則で通す（元は止めないので、問いの画面も消えない）。
    元が動いていない（寝ている・ペインが無い・シェルに戻った）なら、名簿の ID がどこでも開かれていないときだけ。
    """
    if not isinstance(new, str) or not FORK_ROLE_RE.match(new):
        return f"新しい名前が使えない: {new!r}（英数字とハイフン。先頭は英数字）"
    if new == src:
        return "元と同じ名前には分けられない"
    if new in taken:
        return f"{new} はもう使われている（kitty のペインか名簿にいる。claude-roster show で見る）"
    if pane is None and not entry:
        return f"{src} は名簿にもいまの kitty にもいない"
    if pane is not None and pane["state"] == "running":
        if not pane.get("session_id"):
            return f"{src} のペインの claude のセッション ID が分からない"
        if not session_json:
            return f"{src} のセッションの記録（~/.claude/sessions）が見つからない"
        status = session_json.get("status")
        if status != "idle":
            hint = "。背景のシェルが残っているかもしれない（claude-roster status で見る）" if status == "shell" else ""
            return f"{src} は idle でない（status={status}）{hint}"
        why = wait_refusal(state_word, state_rec)
        if why:
            return f"{src} は idle でない（{why}）"
        return None
    if pane is not None and pane["state"] == "waiting":
        return f"{src} のペインで claude-wait が待っている（開く途中なので分けない）"
    sid = (entry or {}).get("session_id")
    if not sid:
        return f"{src} のペインで claude が動いておらず、名簿にセッション ID も無い（分ける会話が無い）"
    if sid in busy:
        return f"{src} の {sid[:8]} は{busy[sid]}（ペインが無く idle か分からないので分けない）"
    return None


def fork_source_sid(pane, entry):
    """分ける元の会話の ID: 動いている claude のいまの ID（/clear のあとはそちら）、無ければ名簿の ID。"""
    if pane is not None and pane["state"] == "running" and pane.get("session_id"):
        return pane["session_id"]
    return (entry or {}).get("session_id")


def fork_memory_dir(src_value, src, new, home):
    """新しい役割の autoMemoryDirectory。

    元の値の最後から 2 番目の要素が元の役割の名前なら、そこを新しい名前に替える
    （~/.claude/projects/mod-keeper/memory → ~/.claude/projects/bhp/memory）。そうでなければ
    <home>/.claude/projects/<new>/memory（共有のメモリを指す元から写すと、2 人が同じメモリに書くため）。
    """
    if isinstance(src_value, str) and src_value:
        parts = src_value.rstrip("/").split("/")
        if len(parts) >= 2 and parts[-2] == src:
            parts[-2] = new
            return "/".join(parts)
    return os.path.join(home, ".claude", "projects", new, "memory")


def fork_settings(src_settings, src, new, model, home):
    """新しい役割のフォルダの .claude/settings.json の中身（dict）。

    model: 元のフォルダの settings のモデル（settings_model）、無ければ名簿のモデル。呼ぶ側で決める（無ければ書かない）。
    permissions.additionalDirectories は元を写す（元に無ければ書かない）。ほかの項目は写さない。
    """
    s = src_settings if isinstance(src_settings, dict) else {}
    out = {}
    if model:
        out["model"] = model
    out["autoMemoryDirectory"] = fork_memory_dir(s.get("autoMemoryDirectory"), src, new, home)
    dirs = (s.get("permissions") or {}).get("additionalDirectories") if isinstance(s.get("permissions"), dict) else None
    if isinstance(dirs, list) and dirs:
        out["permissions"] = {"additionalDirectories": list(dirs)}
    return out


def fork_memory_plan(settings_present, existing, computed, src_value, src, expand=os.path.expanduser):
    """作る・見せるメモリの置き場と、注意の文。(パス か None, 注意 か None)。

    settings_present: 新しいフォルダに settings.json がすでにあるか。あれば上書きしないので、効くのはその中身の
    autoMemoryDirectory（existing。読めなければ None）。欄が無い・読めないなら None（元から計算した場所は作らない）。
    その置き場が元（src_value）と同じなら注意を返す（断らない。先に用意した人の意図かもしれないので）。
    """
    if not settings_present:
        return computed, None
    v = existing.get("autoMemoryDirectory") if isinstance(existing, dict) else None
    if not isinstance(v, str) or not v:
        return None, None
    mem = expand(v)
    warn = None
    if isinstance(src_value, str) and src_value and os.path.normpath(expand(src_value)) == os.path.normpath(mem):
        warn = (f"注意: すでにある settings.json の autoMemoryDirectory（{v}）が {src} と同じ。"
                "2 人が同じメモリに書く（直すなら、開く前にその settings.json を直す）")
    return mem, warn


def fork_cwd_refusal(new, cwd, others, norm=os.path.normpath):
    """新しいフォルダが、ほかの役割（名簿か kitty にいる。元も含む）のフォルダと同じなら理由。

    others: [(役割, フォルダ)]。同じフォルダだと、2 人が同じメモリ（フォルダの settings）と同じ会話記録の置き場に書く。
    norm: パスをそろえる関数（呼ぶ側は realpath を渡す。/home と /var/home のような別名をそろえるため）。
    """
    me = norm(cwd)
    for role, other in others:
        if role != new and isinstance(other, str) and other and norm(other) == me:
            return (f"{new} のフォルダ {cwd} は {role} のフォルダと同じ（2 人が同じメモリと会話記録の置き場に書くので分けない。"
                    "--cwd で別のフォルダを指定する）")
    return None


def fork_items(cwd, memory_dir, exists):
    """作るもの・あるものの一覧 [(名前, パス, "作る"|"すでにある"|"作らない")]。exists(path) → bool。

    すでにあるものは上書きしない（フォルダや CLAUDE.md を先に用意しておけるように）。CLAUDE.md は作らない。
    memory_dir が None（すでにある settings.json に autoMemoryDirectory が無い・読めない）なら、メモリのフォルダは作らない。
    """
    items = [("フォルダ", cwd), ("設定のフォルダ", os.path.join(cwd, ".claude")),
             ("settings.json", os.path.join(cwd, ".claude", "settings.json"))]
    out = [(name, p, "すでにある" if exists(p) else "作る") for name, p in items]
    if memory_dir is None:
        out.append(("メモリのフォルダ", "（すでにある settings.json に autoMemoryDirectory が無いか読めない）", "作らない"))
    else:
        out.append(("メモリのフォルダ", memory_dir, "すでにある" if exists(memory_dir) else "作る"))
    md = os.path.join(cwd, "CLAUDE.md")
    out.append(("CLAUDE.md", md, "すでにある" if exists(md) else "作らない"))
    return out


PROMPT_MAX_BYTES = 64 * 1024  # 最初の文の上限（UTF-8）。コマンド行に載るので、kitty と exec の引数の上限より十分小さく


def fork_prompt_refusal(text):
    """最初の 1 通に使えないなら理由。空・NUL を含む・- で始まる（claude がオプションと読む）・長すぎるものは断る。"""
    if text is None:
        return None
    if not text.strip():
        return "最初の文が空"
    if "\0" in text:
        return "最初の文に NUL がある"
    if text.lstrip().startswith("-"):
        return "最初の文が - で始まる（claude がオプションと読むので、前に何か書く）"
    n = len(text.encode("utf-8", "surrogatepass"))
    if n > PROMPT_MAX_BYTES:
        return f"最初の文が長すぎる（{n} バイト。上限 {PROMPT_MAX_BYTES} バイト）"
    return None


def fork_command(src_sid, new, model, prompt=None, config_dir=None, claude="claude"):
    """新しいペインで動かすコマンド（argv）。claude を --resume <元の ID> --fork-session で開き、終わればシェルに戻る。

    claude-wait は通さない（claude-wait は引数の ID が終わるまで待つが、元は動いたままでよいので）。
    文は shlex で 1 語にして埋め込む（引用符・改行・$・バッククォートを bash に読ませない）。
    """
    inner = [claude, "--resume", src_sid, "--fork-session", "-n", new]
    if model:
        inner += ["--model", model]
    if prompt is not None:
        inner.append(prompt)
    if config_dir:
        inner = ["env", f"CLAUDE_CONFIG_DIR={config_dir}"] + inner
    return ["bash", "-lic", shlex.join(inner) + "; exec bash -l"]


def fork_entry(src, src_sid, new, cwd, model, config_dir, now):
    """名簿に足す新しい役割の項目。ID は起動のあとで分かるので無し（次の save がペインから拾う）。"""
    e = {"session_id": None, "cwd": cwd, "name": new, "kind": None, "status": None, "state": "absent",
         "absent_since": now, "pid": None, "model": model, "model_source": "argv" if model else None,
         "window_id": None, "tab": STANDBY, "forked_from": {"role": src, "session_id": src_sid, "at": now}}
    if config_dir:
        e["config_dir"] = config_dir
    return e


def add_forked(roster, new, entry):
    """名簿に new を足す（standby のタブに載せる。名簿は書き換える）。"""
    roster["sessions"][new] = entry
    _side_tab(roster["tabs"], STANDBY)["roles"].append(new)
    return roster


# ---- new --------------------------------------------------------------------

def new_refusal(role, left, ignore, taken, entry):
    """新しい会話の役割を起こしてよいか。だめなら理由、よければ None。

    left: view.left（統括）。ignore: 設定の roster.ignore。taken: 使われている役割の名前（kitty のペインと名簿）。
    entry: 名簿の role の項目（無ければ None。寝ているかの案内に使う）。"""
    if not isinstance(role, str) or not FORK_ROLE_RE.match(role):
        return f"名前が使えない: {role!r}（英数字とハイフン。先頭は英数字）"
    if role == left:
        return f"{role} は統括（view.left）の名前なので、new では起こさない"
    if role in (ignore or ()):
        return f"{role} は roster.ignore にあり名簿に載らないので、new では起こさない"
    if role in taken:
        msg = f"{role} はもう使われている（kitty のペインか名簿にいる。claude-roster show で見る）"
        if (entry or {}).get("sleeping"):
            msg += f"。寝ているなら claude-roster wake {role}。新しい会話にするなら、起こしてから /clear"
        return msg
    return None


def new_folder_refusal(cwd, isdir=os.path.isdir):
    """new で開くフォルダが使えないなら理由（フォルダは作らない）。"""
    if has_control(cwd):
        return f"フォルダの名前に制御文字がある: {cwd!r}"
    if not isdir(cwd):
        return f"フォルダが無い（かフォルダでない）: {cwd}（new はフォルダを作らないので、先に用意する）"
    return None


def same_cwd_roles(role, cwd, others, norm=os.path.normpath):
    """ほかの役割のうち、フォルダが cwd と同じもの（出てきた順、重なりなし）。others: [(役割, フォルダ)]。

    norm: パスをそろえる関数（呼ぶ側は realpath を渡す）。"""
    me, out = norm(cwd), []
    for r, other in others:
        if r != role and r not in out and isinstance(other, str) and other and norm(other) == me:
            out.append(r)
    return out


def same_cwd_note(role, cwd, roles):
    """同じフォルダの役割がいるときの注意の 1 行（いなければ None）。"""
    if not roles:
        return None
    return (f"注意: {role} のフォルダ {cwd} は {'・'.join(roles)} と同じ"
            "（同じフォルダの設定・メモリ・会話記録の置き場を使う）")


def new_config_dir_refusal(cdir, isdir=os.path.isdir):
    """new の --config-dir（設定の置き場）が使えないなら理由（置き場は作らない）。"""
    if has_control(cdir):
        return f"設定の置き場の名前に制御文字がある: {cdir!r}"
    if not isdir(cdir):
        return f"設定の置き場が無い（かフォルダでない）: {cdir}（new は置き場を作らないので、先に用意する）"
    return None


def new_entry(role, sid, cwd, model, model_source, window_id, config_dir=None):
    """名簿に足す新しい会話の役割の項目。ID は new が先に決めるので最初から書く。

    absent_since は付けない（ペインはあるので。付けると、次の save の前に kitty が落ちたとき restore が飛ばす）。
    config_dir（--config-dir）は付けたときだけ書く（restore・wake・restart が同じ置き場で開くため。save と同じ形）。"""
    e = {"session_id": sid, "cwd": cwd, "name": role, "kind": None, "status": None, "state": "waiting",
         "pid": None, "model": model, "model_source": model_source if model else None,
         "window_id": window_id, "tab": STANDBY}
    if config_dir:
        e["config_dir"] = config_dir
    return e


def launched_window_id(stdout):
    """kitten @ launch の出力（開いたペインの id）。数字でなければ None。"""
    t = (stdout or "").strip()
    return int(t) if t.isdigit() else None


def new_plan_lines(role, sid, cwd, model, note, prompt, shown, dry_run, config_dir=None):
    """new の計画の人の行。shown: 見せる kitten @ の引数（最初の文のファイルは置き換え済み）。
    config_dir: --config-dir の置き場（付けたときだけ 1 行出す）。"""
    head = f"{role}: 新しい会話 {sid} を {cwd} / モデル {model or '既定'} で standby に開く"
    lines = [head + ("（--dry-run なので ID は仮。実行のときに作り直す）" if dry_run else "")]
    if config_dir:
        lines.append(f"  設定の置き場: {config_dir}（CLAUDE_CONFIG_DIR）")
    if note:
        lines.append("  " + note)
    if prompt is not None:
        ps = prompt.strip().splitlines()
        more = "…" if len(ps[0]) > 60 or len(ps) > 1 else ""
        lines.append(f"  最初の文: {ps[0][:60]}{more}（{len(prompt)} 文字、{len(ps)} 行）")
    lines.append("  kitten @ " + shlex.join(shown))
    return lines


# ---- rename -----------------------------------------------------------------

def rename_name_refusal(old, new, left, ignore, leads=(), pinned=()):
    """名前だけで決まる rename の断り（理由）。よければ None。

    NEW は fork・new と同じ形。大文字と小文字だけが違う付け替えは断る（claude-browser のプロファイルの鍵が同じになり、
    大文字小文字を分けないファイルシステムではフォルダが重なるため）。統括（view.left）・roster.ignore は OLD も NEW も
    断る。OLD が view.leads・view.pinned にあるときも断る（設定が OLD を指したままになるので、先に設定を直してもらう）。"""
    if not valid_role(old):
        return f"名前が使えない: {old!r}"
    if not isinstance(new, str) or not FORK_ROLE_RE.match(new):
        return f"名前が使えない: {new!r}（英数字とハイフン。先頭は英数字）"
    if old == new:
        return "OLD と NEW が同じ"
    if old.lower() == new.lower():
        return f"{old} と {new} は大文字と小文字だけが違う（プロファイルの鍵が同じになるので付け替えない）"
    for r in (old, new):
        if r == left:
            return f"{r} は統括（view.left）の名前なので、rename では付け替えない"
        if r in (ignore or ()):
            return f"{r} は roster.ignore にあるので、rename では付け替えない"
    for key, names in (("view.leads", leads), ("view.pinned", pinned)):
        if old in (names or ()):
            return f"{old} は設定の {key} にある（先に設定の {key} を {new} に直してから）"
    return None


def rename_roster(roster, old, new):
    """名簿の役割 OLD を NEW に付け替えた名簿を返す（書き換える）。sessions の鍵（順は保つ）・tabs の roles と rows・
    leads の鍵と値・ほかの項目の forked_from.role と dup_of。項目の name（Claude Code のセッション名）は書き換えない
    （次に開くとき、claude-wait の /rename の案内と state.session_title が NEW にそろえる）。NEW が名簿にいれば ValueError。"""
    sess = roster["sessions"]
    if new in sess:
        # 最後の守り: 同じ鍵に上書きすると、NEW の項目（会話の ID ごと）が名簿から消える
        raise ValueError(f"名簿に {new} がもういる（付け替えると {new} の項目を失う）")
    roster["sessions"] = {(new if r == old else r): e for r, e in sess.items()}
    for e in roster["sessions"].values():
        ff = e.get("forked_from")
        if isinstance(ff, dict) and ff.get("role") == old:
            e["forked_from"] = dict(ff, role=new)
        if e.get("dup_of") == old:
            e["dup_of"] = new
    for t in roster.get("tabs", []):
        t["roles"] = [new if r == old else r for r in t.get("roles", [])]
        if isinstance(t.get("rows"), list):
            t["rows"] = [[new if r == old else r for r in row] for row in t["rows"]]
    if isinstance(roster.get("leads"), dict):
        roster["leads"] = {(new if r == old else r): (new if v == old else v) for r, v in roster["leads"].items()}
    return roster


def config_mentions(data, role, path=""):
    """設定（JSON）の中で、役割の名前 role が書いてある所（"relay.receivers"・"roster.models" のようなキーの道）。
    値が role の文字列・role を含むリスト・role を鍵にした辞書を拾う（設定は書き換えないので、注意に出すだけ）。"""
    out = []
    if isinstance(data, dict):
        for k, v in data.items():
            p = f"{path}.{k}" if path else str(k)
            if k == role and p not in out:
                out.append(path or str(k))
            out += [x for x in config_mentions(v, role, p) if x not in out]
    elif isinstance(data, list):
        for v in data:
            if v == role:
                if path not in out:
                    out.append(path)
            else:
                out += [x for x in config_mentions(v, role, path) if x not in out]
    elif data == role and path:
        out.append(path)
    return out


# ---- forget -----------------------------------------------------------------

def forget_roster(roster, role):
    """名簿から role を消した名簿を返す（書き換える）。sessions の項目・tabs の roles と rows・leads の role の行と、
    role を統括にしている行・ほかの項目の dup_of。空になったタブは消す（段組みのあるタブ = 統括のタブは残す）。
    ほかの項目の forked_from は残す（分けた側が、起動の直後に元の会話の ID を名乗るのを見分けるのに使うため）。"""
    roster["sessions"].pop(role, None)
    for e in roster["sessions"].values():
        if e.get("dup_of") == role:
            e.pop("dup_of")
    for t in roster.get("tabs", []):
        t["roles"] = [r for r in t.get("roles", []) if r != role]
        if isinstance(t.get("rows"), list):
            t["rows"] = _remove_role(t["rows"], role)
    roster["tabs"] = [t for t in roster.get("tabs", []) if t.get("roles") or "rows" in t]
    if isinstance(roster.get("leads"), dict):
        roster["leads"] = {r: v for r, v in roster["leads"].items() if role not in (r, v)}
    return roster


def reopen_command(entry, claude=None):
    """名簿の項目の会話を、手で開き直す 1 行（会話の ID が無ければ None）。claude: 設定の roster.claude の包み。"""
    sid = (entry or {}).get("session_id")
    if not sid:
        return None
    cmd = [claude or "claude", "--resume", sid]
    if entry.get("config_dir"):
        cmd = ["env", f"CLAUDE_CONFIG_DIR={entry['config_dir']}"] + cmd
    line = shlex.join(cmd)
    return f"cd {shlex.quote(entry['cwd'])} && {line}" if entry.get("cwd") else line


# ---- sleep / wake ----------------------------------------------------------

def sleep_refusal(role, left, pinned, entry, pane, session_json, state_word, force=False, leads=()):
    """寝かせてよいか。だめなら理由（文字列）、よければ None。

    entry: その時点の名簿の項目（いまの kitty から作ったもの。ペインが無ければ前の名簿の項目）。
    pane: pane_session() の結果（ペインが無ければ None）。force: idle の確認と、leads を断るのを省く。
    leads（view.leads）: タブごとの統括。そのタブの知らせの回し先と並べ方の基準が無くなるので、view.left と同じく断る。
    ただし force で通す（view.left・view.pinned は force でも断る）。いまどのタブの統括かは見ず、書いてあれば断る。
    ペインが無い役割（absent）は、止めるものが無いので名簿に印を付けるだけ（ID があれば）。
    """
    if role == left:
        return f"{role} は統括（view.left）なので寝かせない"
    if role in (pinned or ()):
        return f"{role} は常時表示（view.pinned）なので寝かせない（設定から外してから）"
    if role in (leads or ()) and not force:
        return f"{role} はタブごとの統括（view.leads）なので寝かせない（--force で寝かせる）"
    if not entry:
        return f"{role} は名簿にもいまの kitty にもいない"
    if entry.get("sleeping") and pane is None:
        return f"{role} はもう寝ている"
    if pane is None:
        if not entry.get("session_id"):
            return f"{role} のペインが無く、名簿にセッション ID も無い（戻す会話が無い）"
        return None
    if pane["state"] != "running" or not pane.get("session_id"):
        return (f"{role} のペインで claude が動いていない（{pane['state']}）。"
                "閉じてよいペインなら閉じてから sleep する（名簿の ID に印を付ける）")
    if not session_json:
        return f"{role} のセッションの記録（~/.claude/sessions）が見つからない"
    if force:
        return None
    status = session_json.get("status")
    if status != "idle":
        return f"{role} は idle でない（status={status}。--force で確認を省く）"
    if state_word and state_word not in ("idle", "done"):
        return f"{role} は idle でない（claude-state={state_word}。--force で確認を省く）"
    return None


def exit_payload(waiter_pid, wait_id, now):
    """claude-wait に「claude が終わったら、シェルに戻らずに終わる」を伝える続きの指示。

    session_id は入れない（null）。この印を知らない前の版の claude-wait の read_next は ID の形で断るので、
    そちらはシェルに戻るだけで、同じ会話を開き直すことは無い（シェルのペインは claude-roster が閉じる）。
    """
    return {"waiter_pid": waiter_pid, "wait_id": wait_id, "session_id": None, "action": "exit", "at": now,
            "by": "claude-roster sleep"}


def _only_claude_wait(cmd):
    """シェルの -c の文字列が claude-wait の呼び出し 1 つだけか（; や && で続きがある・置換を含むものは違う）。"""
    if any(c in cmd for c in ";&|<>()`$\n"):
        return False  # 区切り・置換・改行（shlex は改行を空白として読むので、分ける前に見る）
    try:
        lex = shlex.shlex(cmd, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        words = list(lex)
    except ValueError:
        return False
    if not words or os.path.basename(words[0]) != "claude-wait":
        return False
    return True


def pane_closable(win):
    """閉じてよいペインか: 前面がシェルだけ（claude も claude-wait も、シェルが動かしているスクリプトも無い）。

    前面のプロセスが読めない・空のときは、何が動いているか分からないので閉じない側に倒す
    （中のプロセスが全部終わったペインは kitty が自分で閉じるので、ここに来ない）。
    """
    procs = (win or {}).get("foreground_processes")
    if not isinstance(procs, list) or not procs:
        return False
    for p in procs:
        argv = (p or {}).get("cmdline") or []
        if not argv or parse_argv(argv):
            return False
        if os.path.basename(argv[0]).lstrip("-") not in SHELLS:
            return False
        args = argv[1:]
        i = 0
        while i < len(args):
            a = args[i]
            if a.startswith("--"):
                i += 1  # --login など
                continue
            if not a.startswith("-") or a == "-":
                return False  # bash run-claude.sh のように、スクリプトを動かしている途中
            if "c" in a[1:]:
                # bash -c '…' は閉じない。restore が開く形（bash -lic 'claude-wait …'）の親だけは、claude-wait が
                # 終わったあとにだけ残るので閉じてよい（その後ろに引数があれば、別の使い方なので閉じない）
                return i + 2 == len(args) and _only_claude_wait(args[i + 1])
            i += 1
    return True


def bg_front_stoppable(start_before, start_now, ppid_now, waiter_pid):
    """背景セッションの host を止めたあと、残った前面も止めてよいか。

    止める前に覚えた起動時刻と同じプロセスのままのときだけ（pid の再利用で別のプロセスを止めない）。
    claude-wait がいれば、その子であることも見る（restart と同じ）。
    """
    if start_before is None or start_now is None or start_now != start_before:
        return False
    return waiter_pid is None or ppid_now == waiter_pid


def _remove_role(rows, role):
    return [r2 for r2 in ([x for x in r if x != role] for r in rows or []) if r2]


def mark_sleeping(roster, role, entry, now):
    """名簿の role を寝かせた形にして返す（名簿は書き換える）。

    entry: 寝かせる直前の項目（ID・フォルダ・モデル・名前・slot を残す）。段組みとタブの位置は sleep_place に残し、
    段組みからは外して、段組みの無いタブ（統括のタブにいたなら standby）へ移す。
    """
    sess, tabs = roster["sessions"], roster["tabs"]
    place = {"tab": None}
    for t in tabs:
        if role in t.get("roles", []):
            place["tab"] = t.get("title")
            for i, row in enumerate(t.get("rows") or []):
                if role in row:
                    place.update(row=i, col=row.index(role), alone=len(row) == 1)
            if "rows" in t:
                t["rows"] = _remove_role(t["rows"], role)
            t["roles"] = [r for r in t["roles"] if r != role]
    e = dict(entry or sess.get(role) or {})
    e.pop("absent_since", None)
    e.update(sleeping=True, slept_at=now, sleep_place=place, state="sleeping", window_id=None, pid=None, status=None)
    sess[role] = e
    # 空になったタブを消す前に載せる（1 人だけのタブにいた役割が standby へ移らず、元のタブに残るように）
    _side_tab(tabs, place["tab"], create=True)["roles"].append(role)
    roster["tabs"] = [t for t in tabs if t.get("roles") or "rows" in t]
    return roster


def put_back(rows, role, place):
    """寝かせる前の段組みの位置（sleep_place）に role を戻した rows（新しいリスト）。"""
    rows = _remove_role(rows, role)
    i = (place or {}).get("row")
    if not isinstance(i, int) or i < 0:
        return rows
    j = place.get("col") if isinstance(place.get("col"), int) else 0
    if place.get("alone") or i >= len(rows):
        rows.insert(min(i, len(rows)), [role])  # 1 人だけの段だった（寝かせたときに段ごと消えた）
    else:
        rows[i].insert(max(0, min(j, len(rows[i]))), role)
    return rows


def mark_awake(roster, role):
    """寝ている印を外し、寝かせる前に統括のタブの段組みにいたなら、そこへ戻した名簿を返す（名簿は書き換える）。"""
    e = roster["sessions"].get(role)
    if e is None:
        return roster
    place = e.get("sleep_place") or {}
    for k in SLEEP_KEYS:
        e.pop(k, None)
    if e.get("state") == "sleeping":
        e["state"] = "absent"  # 開いたばかり。次の保存で、いまの状態に置き換わる
    main = next((t for t in roster["tabs"] if "rows" in t), None)
    if main is not None and isinstance(place.get("row"), int):
        for t in roster["tabs"]:
            t["roles"] = [r for r in t["roles"] if r != role]
        main["roles"].append(role)
        main["rows"] = put_back(main["rows"], role, place)
        roster["tabs"] = [t for t in roster["tabs"] if t.get("roles") or "rows" in t]
    return roster


def sleep_label(e):
    """「寝ている（2026-11-23 10:00 から）」。"""
    at = e.get("slept_at")
    when = time.strftime("%F %H:%M", time.localtime(at)) if isinstance(at, (int, float)) else "いつからか不明"
    return f"寝ている（{when} から）"


# ---- status ----------------------------------------------------------------

def diff_lines(saved, now_roster):
    """名簿といまの差を 1 行ずつ。差が無ければ空のリスト。"""
    out = []
    cur = now_roster["sessions"] if now_roster else {}
    for role, e in saved["sessions"].items():
        c = cur.get(role)
        sid = e.get("session_id")
        if e.get("sleeping"):
            if c is None:
                out.append(f"{role}: {sleep_label(e)}。claude-roster wake {role} で起こす")
            else:
                out.append(f"{role}: 寝ている印があるが、ペインがある（次の save で印が外れる）")
            continue
        if e.get("absent_since"):
            out.append(f"{role}: 保存の前からペインが無い（名簿に残しているだけ）")
            continue
        if c is None:
            out.append(f"{role}: いない（名簿では {(sid or '-')[:8]}、{e.get('cwd')}）")
            continue
        if c.get("state") != "running" and e.get("state", "running") == "running":
            out.append(f"{role}: claude が動いていない（{c.get('state')}）")
        if (c.get("session_id") or None) != (sid or None) and c.get("session_id"):
            out.append(f"{role}: ID が変わった {(sid or '-')[:8]} → {c['session_id'][:8]}")
        if c.get("cwd") and e.get("cwd") and os.path.normpath(c["cwd"]) != os.path.normpath(e["cwd"]):
            out.append(f"{role}: 別のフォルダにいる {c['cwd']}（名簿では {e['cwd']}）")
    for role in cur:
        if role not in saved["sessions"]:
            out.append(f"{role}: 名簿に無い（save で足す）")
    return out


def session_pids(saved, now_roster, live):
    """[(役割, claude の pid)]。いまの名簿の pid を先に、無ければ名簿の session_id で生きているセッションから引く。"""
    by_sid = {s.get("sessionId"): s.get("pid") for s in live if isinstance(s, dict)}
    cur = now_roster["sessions"] if now_roster else {}
    out = []
    for role in list(saved["sessions"]) + [r for r in cur if r not in saved["sessions"]]:
        c = cur.get(role) or {}
        pid = c.get("pid") if c.get("state") == "running" else None
        if not isinstance(pid, int):
            pid = by_sid.get(c.get("session_id") or (saved["sessions"].get(role) or {}).get("session_id"))
        if isinstance(pid, int) and pid > 0 and (role, pid) not in out:
            out.append((role, pid))
    return out


def shell_lines(role_pids, long_fn, line_fn):
    """各役割の claude の子の、長く続いている背景のシェルを 1 行ずつ（restart が status=shell で断る元）。"""
    out = []
    for role, pid in role_pids:
        for t in long_fn(pid):
            out.append(f"{role}: {line_fn(*t)}")
    return out
