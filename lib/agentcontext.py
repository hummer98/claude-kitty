"""サブエージェントの会話の先頭に、設定に書いた決まった文を入れる（設定 agent_context。docs/agent-context.md）。

claude-state の SubagentStart の hook が、状態の記録を済ませたあとで build_output を呼び、返った JSON を標準出力に
1 つ出す（hookSpecificOutput.additionalContext）。依頼文に毎回手で書いている決まり文句を、書き忘れないようにするため。
依頼文は書き換えない（PreToolUse の updatedInput は auto モードの判定を無効にするため。lib/presence.py の頭）。

役割は、サブエージェントを起こした親のセッションの claude-state の記録から読む（kitty には聞かない。作業フォルダからは
推さない）。設定が無ければ何も出さない。副作用は設定と記録を読むことだけ（入れたかどうかは残さない）。
"""
import json
from pathlib import Path

DEFAULT_AGENT_CONTEXT = {"rules": []}
RULE_KEYS = ("roles", "except_types", "text")
TEXT_MAX = 4000    # 規則 1 つの文の上限（字）
TOTAL_MAX = 9000   # 入れる文の合計の上限（字）。additionalContext は 10,000 字を超えるとファイルに回され、読まれないため
ANY_ROLE = "*"
LOG_TAIL = 16 * 1024  # 直前の agent_context の行を探す errors.log の末尾の大きさ


class ConfigFileError(ValueError):
    """設定ファイル全体が読めない（agent_context の節の誤りとは分ける。hook はこれを errors.log に書かない）。"""


def _names(v, where, allow_empty):
    if not (isinstance(v, list) and all(isinstance(x, str) and x for x in v)) or (not v and not allow_empty):
        what = "文字列の並び" if allow_empty else "空でない文字列の並び"
        raise ValueError(f"{where} は{what}: {v!r}")
    return list(v)


def load_config(env, path=None):
    """設定 agent_context を {"rules": [{"roles", "except_types", "text"}]} にそろえて返す（無ければ規則なし）。

      {"agent_context": {"rules": [{"roles": ["env"], "except_types": ["web-fetch"], "text": "…"}]}}

    roles を省くと ["*"]、except_types を省くと []。形が正しくなければ ValueError（hook は何も入れず、errors.log に残す）。"""
    from config import config_path
    path = Path(path) if path else config_path(env)
    out = {"rules": []}
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return out
    except (OSError, ValueError) as e:
        raise ConfigFileError(f"設定ファイルを読めない: {path}: {e}")
    a = data.get("agent_context", {}) if isinstance(data, dict) else {}
    if a is None:
        a = {}  # "agent_context": null は書いていないのと同じ
    if not isinstance(a, dict):
        raise ValueError(f"{path} の agent_context がオブジェクトでない")
    unknown = sorted(set(a) - set(DEFAULT_AGENT_CONTEXT))
    if unknown:  # 書き間違いで、黙って入らない
        raise ValueError(f"{path} の agent_context に知らない項目: {', '.join(unknown)}")
    rules = a.get("rules", [])
    if not isinstance(rules, list):
        raise ValueError(f"{path} の agent_context.rules が並びでない: {rules!r}")
    for i, r in enumerate(rules):
        where = f"{path} の agent_context.rules[{i}]"
        if not isinstance(r, dict):
            raise ValueError(f"{where} がオブジェクトでない")
        unknown = sorted(set(r) - set(RULE_KEYS))
        if unknown:
            raise ValueError(f"{where} に知らない項目: {', '.join(unknown)}")
        roles = _names(r.get("roles", [ANY_ROLE]), f"{where}.roles", allow_empty=False)
        excepts = _names(r.get("except_types", []), f"{where}.except_types", allow_empty=True)
        t = r.get("text")
        if not isinstance(t, str) or not t.strip():
            raise ValueError(f"{where}.text が空（空白だけでない 1 文字以上の文字列）")
        if len(t) > TEXT_MAX:
            raise ValueError(f"{where}.text が {TEXT_MAX} 字を超える（{len(t)} 字）")
        out["rules"].append({"roles": roles, "except_types": excepts, "text": t})
    return out


def matches(rule, role, agent_type):
    """規則がこのセッションの役割とサブエージェントの種類に当たるか（役割が無ければ当たらない）。"""
    if not role:
        return False
    if ANY_ROLE not in rule["roles"] and role not in rule["roles"]:
        return False
    return not (isinstance(agent_type, str) and agent_type in rule["except_types"])


def build(rules, role, agent_type):
    """当たった規則の文を上から順に空行でつなげる。(文 または None, 合計の上限で入れなかった規則の番号の並び)。

    合計（つなぎの空行を含む）が TOTAL_MAX を超える規則は入れず、その後ろの規則は続けて見る。"""
    parts, dropped, total = [], [], 0
    for i, r in enumerate(rules):
        if not matches(r, role, agent_type):
            continue
        add = len(r["text"]) + (2 if parts else 0)
        if total + add > TOTAL_MAX:
            dropped.append(i)
            continue
        parts.append(r["text"])
        total += add
    return ("\n\n".join(parts) if parts else None), dropped


def worst_total(rules):
    """全部の規則が当たったときの文の合計（つなぎの空行を含む）。doctor が上限を超えうるかを見るため。"""
    return sum(len(r["text"]) for r in rules) + 2 * max(0, len(rules) - 1)


def last_logged(log_path, mark):
    """errors.log の末尾で mark を含む最後の行の、時刻より後ろの文（無ければ None）。"""
    try:
        with open(log_path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - LOG_TAIL))
            lines = f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        if mark in line:
            return line.split(" ", 1)[-1]
    return None


def build_output(payload, env, role_of, log):
    """SubagentStart の hook が出す JSON の文字列（入れる文が無ければ None）。

    role_of(sid) は親のセッションの役割（記録から）。節の誤りと、合計の上限で入れなかった規則は log(理由) に渡す
    （同じ文を続けて書かないのは log の側）。設定ファイル全体が読めないときは何も渡さない（前の版と同じく、
    errors.log を増やさない。誤りは claude-kitty doctor が出す）。"""
    try:
        cfg = load_config(env)
    except ConfigFileError:
        return None
    except ValueError as e:
        log(f"agent_context: 設定が正しくない（何も入れない）: {e}")
        return None
    if not cfg["rules"]:
        return None
    role = role_of(payload.get("session_id"))
    text, dropped = build(cfg["rules"], role, payload.get("agent_type"))
    if dropped:
        log(f"agent_context: 文の合計が {TOTAL_MAX} 字を超えるため、rules[{', '.join(map(str, dropped))}] を入れなかった")
    if text is None:
        return None
    # ensure_ascii: ロケールが UTF-8 でない端末でも、標準出力に書けずに空になることがないように
    return json.dumps({"hookSpecificOutput": {"hookEventName": "SubagentStart", "additionalContext": text}},
                      ensure_ascii=True)
