"""背景ジョブ（daemon）に移ったセッションの役割を、元の対話セッションから引く。

対話セッションが背景に移ると、hook やステータス行に来る session_id が新しい ID に変わり、その環境には
KITTY_WINDOW_ID が無いので claude-state の記録が作られない（2026-12-07 に計測）。役割の分からないセッションに
なってしまうので、Claude Code の sessions/<pid>.json の jobId（kind=bg）と parkedJobId（kind=interactive）の組で
元の対話セッションを引き、その claude-state の記録の role を使う。

claude-guard（guardhook.session_role）と claude-statusline が同じ規則で引くよう、ここにだけ書く。
どちらも呼ぶのは「自分の記録に role が無いとき」だけ（ふつうのセッションで sessions のファイルを読まない）。
claude-roster restart は逆向き（ペインの前面の対話セッションから、続きを持つ背景の記録）を parked_bg_record で引く。
"""
import json
import re
from pathlib import Path

SESSION_RE = re.compile(r"[A-Za-z0-9_-]{1,128}")


def state_role(env, session):
    """claude-state/<session>.json の role（空でない文字列）か None。"""
    try:
        from rundir import runtime_dir
        data = json.loads((runtime_dir(env, create=False) / "claude-state" / f"{session}.json").read_text())
    except (OSError, ValueError, ImportError):
        return None
    role = data.get("role") if isinstance(data, dict) else None
    return role if isinstance(role, str) and role else None


def claude_sessions_dir(env):
    """Claude Code のセッション情報の置き場（$CLAUDE_CONFIG_DIR/sessions、無ければ $HOME/.claude/sessions）。
    env だけから決める（テストが偽の環境で実物の ~/.claude を読まないよう、Path.home() には頼らない）。"""
    if env.get("CLAUDE_CONFIG_DIR"):
        return Path(env["CLAUDE_CONFIG_DIR"]) / "sessions"
    if env.get("HOME"):
        return Path(env["HOME"]) / ".claude" / "sessions"
    return None


def parked_session_role(env, session):
    """背景ジョブ（daemon）に移ったセッションの役割。
    sessions/<pid>.json から、sessionId が session の kind=bg の記録の jobId を取り、parkedJobId がそれと同じ
    kind=interactive の記録の sessionId の claude-state の role を返す。
    - bg の記録が見つからないときは、session_id の頭と parkedJobId の一致では代えない（jobId が ID の頭と同じなのは
      観察 1 件だけで約束ではなく、古い対話の記録に残った parkedJobId に当たる恐れがある。読めないのは書き直しの
      一瞬のことが多く、分からない側に倒しても次の呼び出しで引ける）。
    - jobId・対話セッションが 2 つ以上に当たればあいまいなので None。name は根拠にしない。
    どんな例外でも None: 呼び手（claude-guard）は外へ出た例外で通す側に倒れ、hook 全体が素通しになる
    （極端に深い入れ子の JSON の RecursionError など、OSError・ValueError 以外もありうる）。"""
    try:
        return _parked_session_role(env, session)
    except Exception:  # noqa: BLE001
        return None


def _parked_session_role(env, session):
    if not isinstance(session, str) or not SESSION_RE.fullmatch(session):
        return None
    d = claude_sessions_dir(env)
    if d is None:
        return None
    try:
        records = []
        for f in sorted(d.glob("*.json")):
            try:
                data = json.loads(f.read_text())
            except (OSError, ValueError):
                continue                                  # 書き直しの瞬間の空のファイル・壊れた JSON
            if isinstance(data, dict):
                records.append(data)
    except OSError:
        return None

    jobs = {_text(r.get("jobId")) for r in records if r.get("kind") == "bg" and r.get("sessionId") == session}
    if len(jobs) != 1 or None in jobs:
        return None
    parent = _parked_parent(records, jobs.pop())
    if parent is None or parent == session or not SESSION_RE.fullmatch(parent):
        return None
    return state_role(env, parent)


def _text(v):
    return v if isinstance(v, str) and v else None


def _parked_parent(records, job):
    """parkedJobId が job の kind=interactive の記録の sessionId。無い・2 つ以上なら None。"""
    parents = {_text(r.get("sessionId")) for r in records
               if r.get("kind") == "interactive" and _text(r.get("parkedJobId")) == job}
    if len(parents) != 1 or None in parents:
        return None
    return parents.pop()


def parked_bg_record(records, front):
    """前面の対話セッションの記録（front）が背景に移った会話なら、その続きを持つ kind=bg の記録。違えば None。

    records: sessions/<pid>.json の dict のリスト（生きているものだけに絞るのは呼び手。死んだ bg の記録を渡すと組になる）。
    組の引き方は parked_session_role と同じ（jobId と parkedJobId。name は根拠にしない）で、向きが逆:
    front は kind=interactive で parkedJobId を持ち、同じ jobId の kind=bg の記録がちょうど 1 つ、その jobId を
    parkedJobId に持つ対話セッションも front だけのとき。bg の sessionId は front と違う ID の形のもの。"""
    try:
        if not isinstance(front, dict) or front.get("kind") != "interactive":
            return None
        job, sid = _text(front.get("parkedJobId")), _text(front.get("sessionId"))
        if job is None or sid is None or _parked_parent(records, job) != sid:
            return None
        bgs = [r for r in records if isinstance(r, dict) and r.get("kind") == "bg" and _text(r.get("jobId")) == job]
        if len(bgs) != 1:
            return None
        new = _text(bgs[0].get("sessionId"))
        if new is None or new == sid or not SESSION_RE.fullmatch(new):
            return None
        return bgs[0]
    except Exception:  # noqa: BLE001  形の崩れた記録で呼び手（restart）を落とさない。分からない側（ふつうのペイン）に倒す
        return None
