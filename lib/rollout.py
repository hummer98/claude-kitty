"""claude-roster restart --outdated の、kitty にも claude にも触らない部分（決めるだけの関数）。

版の古い claude を 1 人ずつ開き直す。動かすのは bin/claude-roster の 2 種類の作業プロセス:

- 進行役（_rollout-worker、1 本）: 全員の状態を見て待ち、手の空いた人が出たら、その人専用の作業プロセスを 1 本だけ
  起こして、結果が出るまで次へ進まない。合図（SIGTERM）は送らない。
- 1 人専用（_restart-worker）: 計画のファイルに書いた 1 人だけを止めて開き直し、戻ったことまで確認する。

ここに置くのは、版の読み方・入力欄の読み方・だれを対象にするか・順番・結果の扱い・夜の開始条件・結果の 1 行。
"""
import re
import time

VERSION_RE = re.compile(r"\b(\d+\.\d+\.\d+[0-9A-Za-z.+-]*)")
ENDED = ("done", "skipped", "failed")  # もう手を付けない人
DIED_MAX = 2  # 止める前に専用のプロセスがこの回数続けて死んだら、その人は飛ばす


def parse_version(text):
    """claude --version の出力（"2.1.0 (Claude Code)"）から版。読めなければ None。"""
    m = VERSION_RE.search(text or "")
    return m.group(1) if m else None


# ---- 入力欄 --------------------------------------------------------------------
# kitten @ get-text --ansi の文字から、打ちかけの文があるかを見る。中身は返さない（呼ぶ側がログに書けないように）。

PROMPT = "❯"
RULE = "───"
_TOKEN = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[([0-9;:?<=>]*)[ -/]*([@-~])|\x1b[()][0-9A-Za-z]|\x1b.|.", re.S)
_MENU = re.compile(r"\s*(?:❯\s*)?\d+\.\s")


def _dim_after(params, dim):
    """SGR の引数を読んだあとの「薄い字」。38;2;R;G;B の 2 は色の指定なので、薄い字と取り違えない。"""
    if any(c in params for c in "?<=>"):
        return dim
    it = iter(params.split(";"))
    for p in it:
        if ":" in p:
            continue  # 38:2:… の形（1 語で完結する）
        if p in ("38", "48", "58"):
            kind = next(it, "")
            for _ in range({"5": 1, "2": 3}.get(kind, 0)):
                next(it, None)
        elif p in ("", "0", "00", "22"):
            dim = False
        elif p == "2":
            dim = True
    return dim


def screen_lines(ansi):
    """[[(文字, 薄い字か)]]。1 行 1 リスト。"""
    lines, dim = [[]], False
    for m in _TOKEN.finditer((ansi or "").replace("\r", "")):
        tok = m.group(0)
        if tok == "\n":
            lines.append([])
        elif m.group(2) is not None:
            if m.group(2) == "m":
                dim = _dim_after(m.group(1), dim)
        elif not tok.startswith("\x1b"):
            lines[-1].append((tok, dim))
    return lines


def _text(line):
    return "".join(c for c, _ in line)


def _prompt_at(lines):
    """下から探した最後の「❯」の行の番号（無ければ None）。"""
    return next((i for i in range(len(lines) - 1, -1, -1) if _text(lines[i]).lstrip().startswith(PROMPT)), None)


def input_state(ansi):
    """入力欄の様子: "empty"（空。薄い字の提案だけも空）/ "draft"（打ちかけの文がある）/ "unknown"（入力欄と決められない）。

    「❯」の行のすぐ次が罫線のときだけ入力欄とみなす。複数行の打ちかけ・「!」で始めた入力・選択の画面はこの形にならないので
    unknown になる。止めてよいのは empty だけ。"""
    lines = screen_lines(ansi)
    i = _prompt_at(lines)
    if i is None or i + 1 >= len(lines) or not _text(lines[i + 1]).lstrip().startswith(RULE):
        return "unknown"
    text = _text(lines[i])
    rest = lines[i][len(text) - len(text.lstrip()) + 1:]
    return "draft" if any(not c.isspace() and not dim for c, dim in rest) else "empty"


INPUT_WHY = {"draft": "入力欄に打ちかけの文がある",
             "unknown": "入力欄が空か分からない（複数行の打ちかけか、別の画面）"}


def is_choice_screen(ansi):
    """確認や選択の画面で止まっているか（開き直した直後の確認）。

    「❯」の行の上か下のすぐ隣が罫線なら入力欄（人が何行打ちかけていてもよい）。そうでなく、番号つきの選択肢なら確認の画面。"""
    lines = screen_lines(ansi)
    i = _prompt_at(lines)
    if i is None:
        return False
    near = [_text(lines[j]) for j in (i - 1, i + 1) if 0 <= j < len(lines)]
    if any(x.lstrip().startswith(RULE) for x in near):
        return False
    return bool(_MENU.match(_text(lines[i])))


def back_state(status, screen):
    """開き直した claude が戻ったか: True / False（まだ分からない）。screen: is_choice_screen の答えか、読めなければ None。"""
    if status in ("busy", "shell"):
        return True  # ターンが動いている（開き直した直後に知らせが届いたなど）
    return status == "idle" and screen is False


def opened_ok(before, want, opened, after=None):
    """入っている版で開いたか。want: 止める直前に読んだ版、after: 開いたあとに読んだ版（間に更新が入ることがある）。"""
    return bool(opened) and opened != before and opened in (want, after)


# ---- だれを対象にするか ----------------------------------------------------------

def choose_targets(rows, left):
    """(対象, 飛ばす人 [(役割, 理由)], 入っている版の一覧)。対象は統括（left）が最後で、ほかは渡された順。

    rows: [{"role", "version"(動いている版), "installed"(その人の開き方で読んだ版か None), "blocked"(開き直せない理由か None)}]。
    開き直せない人は開き方も分からないので、ほかの人の版と比べる（だれの版も読めなければ、古いかもしれない人として出す）。"""
    known = [r["installed"] for r in rows if r.get("installed")]
    versions = sorted(set(known))
    names = [r["role"] for r in rows]
    targets, skipped = [], []
    for r in rows:
        why = r.get("blocked")
        if why is None and names.count(r["role"]) > 1:
            why = "同じ名前のペインが 2 つ以上ある"
        if why:
            if r.get("version") not in versions:
                skipped.append((r["role"], why))
        elif not r.get("installed"):
            skipped.append((r["role"], "入っている版を読めない（claude --version）"))
        elif not r.get("version"):
            skipped.append((r["role"], "動いている版がセッションの記録に無い"))
        elif r["version"] != r["installed"]:
            targets.append(r)
    targets.sort(key=lambda r: r["role"] == left)
    return targets, skipped, versions


def hold_names(stdout):
    """hold_cmd の出力（1 行に 1 つの役割名）。"""
    return {x.strip() for x in (stdout or "").splitlines() if x.strip()}


def hold_why(role, names, error=None):
    """hold_cmd のために待つ理由（待たなくてよければ None）。names が None は、コマンドが失敗した（全員が待つ）。"""
    if names is None:
        return f"待たせる人を調べるコマンド（roster.outdated.hold_cmd）が失敗した: {error}"
    return "roster.outdated.hold_cmd が待たせている" if role in names else None


# ---- 順番と結果 ----------------------------------------------------------------

def new_person(role, target, before, lead):
    return {"role": role, "target": target, "before": before, "lead": bool(lead), "status": "waiting", "why": None,
            "died": 0, "next_try": 0.0, "free_since": None, "mark_lost": False}


def waiting(people):
    return [p for p in people if p["status"] == "waiting"]


def lead_turn(people, elapsed, lead_after):
    """統括の番か: ほかの全員が終わったか、始めてから lead_after 秒たった（忙しい人が残っても、統括が開き直るように）。"""
    return elapsed >= lead_after or all(p["status"] in ENDED for p in people if not p["lead"])


def next_person(free, people, elapsed, lead_after):
    """手の空いた人（free）から次の 1 人。先に手が空いた順で、統括は番が来ていて、ほかに空いた人がいないときだけ。"""
    others = sorted((p for p in free if not p["lead"]), key=lambda p: p["free_since"] or 0)
    if others:
        return others[0]
    return next((p for p in free if p["lead"]), None) if lead_turn(people, elapsed, lead_after) else None


def settle(person, stage, why, now, retry):
    """専用の作業プロセスの結果を、その人に反映する。新しい status を返す。

    stage: ok / failed / changed / gone（フォルダが無いなど、待っても解けない）/ died・error（止める前に死んだ・落ちた）/
    ほか（held・deferred・timeout・busy・unknown・cancelled。止めていないので、待ちに戻す）。"""
    if stage in ("died", "error"):
        person["died"] += 1
    else:
        person["died"] = 0  # 続けて死んだ回数
    if stage == "ok":
        person.update(status="done", why=None)
    elif stage == "failed":
        person.update(status="failed", why=why)
    elif stage in ("changed", "gone") or person["died"] >= DIED_MAX:
        person.update(status="skipped", why=why)
    else:
        person.update(status="waiting", why=why, next_try=now + retry, free_since=None)
    return person["status"]


def close(people, stage):
    """組の終わりに、待ちのまま残った人を締める。時間や夜の終わりで終わったなら「飛ばした」、途中の中止なら残りのまま。"""
    if stage in ("limit", "day"):
        for p in waiting(people):
            p.update(status="skipped", why=p["why"] or "手が空かなかった")


def summary(people):
    return [{k: p.get(k) for k in ("role", "status", "why", "lead", "mark_lost")} for p in people]


def _named(people):
    return "、".join(p["role"] + (f"（{p['why']}）" if p.get("why") else "") for p in people)


def result_line(people, stage, why, skipped=(), night=False, versions=()):
    """結果の 1 行（知らせと --status に出す）。"""
    by = {s: [p for p in people if p["status"] == s] for s in ("done", "failed", "skipped", "waiting", "running")}
    out = [f"済み {len(by['done'])}"]
    gone = by["skipped"] + [{"role": r, "why": w} for r, w in skipped]
    if gone:
        out.append(f"飛ばした {len(gone)}: {_named(gone)}")
    if by["failed"]:
        out.append(f"失敗: {_named(by['failed'])}。残りは止めずにやめた")
    left = by["waiting"] + by["running"]
    if left:
        out.append(f"手を付けていない {len(left)}: {'、'.join(p['role'] for p in left)}")
    lost = [p["role"] for p in people if p.get("mark_lost")]
    if lost:
        out.append(f"セッションが付けた待ちが外れた: {'、'.join(lost)}")
    if stage in ("cancelled", "error", "crashed"):
        out.append(f"途中で終わった（{why}）")
    head = "版の古いセッションの開き直し" + ("（夜の自動）" if night else "")
    return " ".join(f"{head}{'、' + '・'.join(versions) if versions else ''}: {'。'.join(out)}".split())


# ---- 夜 ------------------------------------------------------------------------

def night_word(mode, since, plan_since, active_rc):
    """いま夜か: "night" / "paused"（人が最近話した・起きているか読めない。止めるのを休む）/ "day"（夜が終わった・夜でない）。

    mode・since: claude-mode の記録。plan_since: 組を始めたときの since（まだ無ければ None）。
    active_rc: claude-active の終了コード（0 起きている、1 起きていない、ほかは分からない）。読めないものは夜とみなさない。"""
    if mode != "sleep" or not isinstance(since, (int, float)) or isinstance(since, bool):
        return "day"
    if plan_since is not None and since != plan_since:
        return "day"
    return "night" if active_rc == 1 else "paused"


def may_start_night(record, since):
    """この sleep（since）で組を始めてよいか（1 回の sleep に 1 つだけ）。record: 最後の夜の組の記録か None。"""
    return not record or record.get("since") != since


def drop_failed(targets, failed_versions):
    """前に失敗した版で開くことになる人を、夜の対象から外す。"""
    return [r for r in targets if r["installed"] not in failed_versions]


def night_report(record):
    """夜の組の結果の 1 行（終わっていなければ None）。次の組が始まるまで同じ行を返し続ける: 1 回だけ知らせるのは、
    繰り返しの待ち（claude-waits --repeat。0 以外 → 0 の変わり目）に任せるため。"""
    return record.get("line") if record and record.get("ended") else None


def failed_after(old, people, opened, tried):
    """失敗した版の覚え。失敗があればその版を足し、失敗なしで開けた版は消す。"""
    bad = {v for v in old if isinstance(v, str)}
    if any(p["status"] == "failed" for p in people):
        return sorted(bad | ({tried} if tried else set()))
    return sorted(bad - set(opened))


def status_lines(state, alive, log):
    """--status の行。state: 進行役の記録、alive: 進行役が動いているか。"""
    done = state.get("phase") == "done"
    word = "終わった" if done else "動いている" if alive else "途中で落ちた"
    at = state.get("started")
    out = [f"{'夜の自動' if state.get('night') else '手動'}の組: "
           + (f"{time.strftime('%F %T', time.localtime(at))} に始めた。" if at else "") + word]
    names = {"done": "済み", "skipped": "飛ばした", "failed": "失敗", "waiting": "待ち", "running": "開き直している"}
    for p in state.get("people") or []:
        w = names.get(p["status"], p["status"])
        if not done and not alive:
            w = {"待ち": "手を付けていない", "開き直している": "途中（ペインを見る）"}.get(w, w)
        out.append(f"  {p['role']}: {w}" + (f"（{p['why']}）" if p.get("why") else ""))
    if done and state.get("line"):
        out.append(state["line"])
    out.append(f"ログ: {log}")
    return out
