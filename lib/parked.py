"""背景ジョブ（daemon）に移ったセッションの役割を、元の対話セッションから引く。

対話セッションが背景に移ると、hook やステータス行に来る session_id が新しい ID に変わり、その環境には
KITTY_WINDOW_ID が無いので claude-state の記録が作られない（2026-12-07 に計測）。役割の分からないセッションに
なってしまうので、Claude Code の sessions/<pid>.json の jobId（kind=bg）と parkedJobId（kind=interactive）の組で
元の対話セッションを引き、その claude-state の記録の role を使う。

claude-guard（guardhook.session_role）と claude-statusline が同じ規則で引くよう、ここにだけ書く。
どちらも呼ぶのは「自分の記録に role が無いとき」だけ（ふつうのセッションで sessions のファイルを読まない）。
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

    def text(v):
        return v if isinstance(v, str) and v else None

    jobs = {text(r.get("jobId")) for r in records if r.get("kind") == "bg" and r.get("sessionId") == session}
    if len(jobs) != 1 or None in jobs:
        return None
    job = jobs.pop()
    parents = {text(r.get("sessionId")) for r in records
               if r.get("kind") == "interactive" and text(r.get("parkedJobId")) == job}
    if len(parents) != 1 or None in parents:
        return None
    parent = parents.pop()
    if parent == session or not SESSION_RE.fullmatch(parent):
        return None
    return state_role(env, parent)
