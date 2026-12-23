"""止めたターン（Esc・許可を断った）を見つける。claude-state watch が、残った「作業中」「待受中」の印を外すのに使う。

Esc で止めると Stop の hook が来ず、入力欄のまま 60 秒の idle_prompt の通知も来ない（Claude Code 2.1.357 で確認）ので、
hook だけでは、次に打つまで印が残る。Claude Code が書く <設定の置き場>/sessions/<pid>.json の status は、止めると
1 秒ほどで idle（背景のコマンドが残っていれば shell）になるので、記録では本体が動いているのに status がそのまま
続いていれば、止めたとみなす。

ここは読むだけ。記録を書くのは bin/claude-state の apply_interrupted（idle_prompt の通知と同じ処理を通す）。
分からないとき（読めない・ID や pid が合わない・status が知らない値）は、必ず「止めていない」に倒す: 印が残っても
次に打てば直るが、動いているターンの印を消すと、手が空いたと取り違えるため。
"""
import json

import proc
from parked import claude_sessions_dir

# 本体が止まっているとみなす status。shell は、背景のコマンドだけが残っているとき（2.1.357 の実物では、背景のコマンドが
# あっても、本体の動作中と手動の compact の間は busy、許可・質問の画面の間は waiting で、止めたあとに shell になった）
STOPPED_STATUS = ("idle", "shell")
# status がそうなってから・記録が最後に変わってから・文が送られてから、どれもこれだけ経つのを待つ（秒）。
# 終わりがけの Stop の hook や、送った直後でまだ status が busy になっていないターンと競り合わないため
SETTLE = 5.0


def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def read_session(pid, env=None):
    """その claude の sessions/<pid>.json（dict）。読めない・その pid のものでないなら None。

    置き場はその claude が起動したときの環境で決める（CLAUDE_CONFIG_DIR をプロジェクトごとに分けていることがあるため）。
    環境が読めなければ（macOS では起きる。空で返ることもある）、env（呼んだ側の環境）で決まる置き場を見る。違う置き場でも、
    pid と会話の ID を照らすので、ほかの claude のものを取り違えない。"""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0 or not proc.alive(pid):
        return None
    d = claude_sessions_dir(proc.environ(pid) or env or {})
    if d is None or not d.is_absolute():
        return None  # 相対の CLAUDE_CONFIG_DIR は、その claude の cwd が分からないと広げられない
    try:
        s = json.loads((d / f"{pid}.json").read_text())
    except (OSError, ValueError):
        return None  # 書き直しの一瞬は空になる。次の回に読む
    if not isinstance(s, dict) or s.get("pid") != pid or not proc.proc_start_matches(s.get("procStart"), proc.start_time(pid)):
        return None
    return s


def interrupted(rec, now, env=None):
    """記録では本体が動いているのに、Claude Code の側では SETTLE 秒以上止まっているか。"""
    if not isinstance(rec, dict) or not (rec.get("main") is True or rec.get("quiet") is True):
        return False  # sessions を読む前に帰る（ほとんどの記録はここ）
    last = [rec[k] for k in ("updated", "prompt_at") if _num(rec.get(k))]
    if last and now - max(last) < SETTLE:
        return False
    s = read_session(rec.get("pid"), env)
    if s is None or s.get("sessionId") != rec.get("session_id"):
        return False  # /clear の直後は、同じ pid で会話の ID だけが替わる
    if s.get("kind") != "interactive" or (isinstance(s.get("parkedJobId"), str) and s["parkedJobId"]):
        return False  # 続きを背景のジョブが持っている: このプロセスの status は本体のものでない
    at = s.get("statusUpdatedAt")
    return s.get("status") in STOPPED_STATUS and _num(at) and now - at / 1000 >= SETTLE


def candidate(rec, sockets, now, env=None):
    """見ている kitty（sockets）の、止めたターンの記録か。"""
    return rec.get("socket") in sockets and interrupted(rec, now, env)
