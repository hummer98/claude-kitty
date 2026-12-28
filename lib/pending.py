"""判断待ち（pending）の判定: ターンが終わるたびに、セッションの外から安いモデルに一覧を決め直させる（docs/pending.md）。

流れ:
  1. claude-state hook Stop が、そのターンの手がかり（会話記録の場所と、Stop の時点の大きさ・最後の返答）を
     待ち行列 <state_dir>/pending-judge/<session>/ に 1 つ置き、切り離した子 `claude-state judge <session>` を起動する（待たない）。
  2. judge はセッションごとのロックを取り、待ち行列を古い順に 1 つずつ処理する: 前の一覧（記録の pending）と、
     そのターンの入力・返答から判定器への文を作り、判定器（既定は claude -p --model haiku）の出力の一覧を pending-set で入れる。
     一覧は「前の出力をつないでいく」ので、ターンの順を崩さない。
  3. 失敗（終了コード・時間切れ・出力の形）は pending-keep（一覧はそのまま、決め直し待ちだけ外す）と errors.log に 1 行。

副作用のない部分（文の組み立て・出力の検証・設定）はここでテストする。プロセスとファイルの部分も、差し替えられる形にしてある。
"""
import fcntl
import json
import os
import re
import shlex
import subprocess
import time
from pathlib import Path

from state import PENDING_MAX_CHARS, PENDING_MAX_ITEMS, valid_pending_items

DEFAULT_PENDING_JUDGE = {"enabled": False, "model": "haiku", "timeout_sec": 60, "command": None, "prompt_file": None}
PROMPT_FILE = Path(__file__).resolve().parent / "pending_prompt.txt"
# 会話記録の末尾からまず読む量。ターンの頭（turnOrigin の付いた入力）がこれより前なら、MAX_WINDOW まで広げて探す
TRANSCRIPT_WINDOW = 4 * 1024 * 1024
MAX_WINDOW = 64 * 1024 * 1024  # 頭が見つからないときに広げる上限（判定は切り離した子なので、たまに大きく読んでよい）
# 待ち行列に溜まってよい数。溜まりすぎたら古いものを捨てる（判定器が長く落ちていたときに、何十回も呼ばないため。
# 捨てたターンで新しく出た問いは、後の返答が言い直さない限り入らない。docs/pending.md の「制限」）
MAX_QUEUE = 8
KEPT_DAYS = 7  # SessionEnd で残した一覧を、resume を待って持っておく日数
_SKIP_INPUT = ("<artifact-content-authored-by-others/>", "This session is being continued")


def merge_pending_judge(user):
    """設定の state.pending_judge を既定に重ねる。形が違えば ValueError。"""
    out = dict(DEFAULT_PENDING_JUDGE)
    if user is None:
        return out
    if not isinstance(user, dict):
        raise ValueError(f"state.pending_judge がオブジェクトでない: {user!r}")
    for k, v in user.items():
        if k == "enabled":
            ok = isinstance(v, bool)
        elif k == "model":
            ok = isinstance(v, str) and bool(re.fullmatch(r"[A-Za-z0-9._:\[\]-]{1,100}", v))
        elif k == "timeout_sec":
            ok = isinstance(v, (int, float)) and not isinstance(v, bool) and 1 <= v <= 600
        elif k == "command":
            ok = v is None or (isinstance(v, str) and bool(v.strip())) or (
                isinstance(v, list) and bool(v) and all(isinstance(x, str) and x for x in v))
        elif k == "prompt_file":
            ok = v is None or (isinstance(v, str) and bool(v))
        else:
            raise ValueError(f"state.pending_judge に知らないキー: {k}")
        if not ok:
            raise ValueError(f"state.pending_judge.{k} が正しくない: {v!r}")
        out[k] = v
    return out


# ---- 会話記録からそのターンを取り出す ----------------------------------------------------

def clip(s, head, tail):
    if len(s) <= head + tail:
        return s
    return s[:head] + "\n……（中略）……\n" + s[-tail:]


def _text_of(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    return ""


def _kind(j):
    """ターンを始めた記録の種類の見出し（判定器に「ユーザーの答えか」を分けて見せるため）と本文。"""
    origin = j.get("origin") if isinstance(j.get("origin"), dict) else {}
    text = _text_of((j.get("message") or {}).get("content")).strip()
    if j.get("isCompactSummary") or text.startswith(_SKIP_INPUT):
        return "会話の要約のあとの続き（入力は読めない）", ""
    to = j.get("turnOrigin") or origin.get("kind")
    if to == "peer":
        if origin.get("handback"):
            body = origin.get("handbackReportText") or origin.get("body") or text
            return "サブエージェントの作業報告（ユーザーではない）", str(body)
        name = origin.get("name") or origin.get("from") or "?"
        return f"他のセッションからの知らせ（送り手: {name}）", str(origin.get("body") or text)
    if to == "human":
        return "ユーザー", text
    return "背景の作業の通知（ユーザーではない）", text


def _turn_head(j):
    """ターンを始めた user の記録か。turnOrigin が無く origin.kind だけの記録（背景の作業の完了の通知の一部）もある
    【計測 2026-12-06、2.1.322〜2.1.336 の会話記録で完了の通知の約 2 割】ので、両方を見る（lib/active.py と同じ見方）。"""
    if j.get("type") != "user":
        return False
    if j.get("isCompactSummary") or _text_of((j.get("message") or {}).get("content")).lstrip().startswith(_SKIP_INPUT):
        return False  # 要約（compact）は前の会話の言い直し。本当の頭はその前にある
    if "turnOrigin" in j:
        return True
    origin = j.get("origin") if isinstance(j.get("origin"), dict) else {}
    if origin.get("kind") in ("human", "peer", "task-notification"):
        return True
    c = (j.get("message") or {}).get("content")
    return isinstance(c, str) and c.lstrip().startswith("<task-notification")


_INTERRUPTED = "[Request interrupted"


def _turn_heads(recs):
    """頭の候補（_turn_head）を、ターンを始めたもの（starts）と、ターンの途中に入ったもの（mids）の添字に分ける。

    会話記録では、ほかのセッションの知らせ・サブエージェントの報告（turnOrigin peer、isMeta）・人が作業中に
    打ち足した入力が、ターンの途中（ツールを呼ぶ返答 stop_reason "tool_use" とその結果の間・後）にも入る
    【計測 2026-12-06、aom-* の会話記録 6 本。直前の記録が tool_result・ツールを呼ぶ返答のもの】。
    それを頭にすると、そのターンを始めた人の入力が判定器に渡らない。本体の返答の stop_reason（tool_use で
    ターンが続く、end_turn などで終わる）・system の turn_duration（ターンの終わり）・中断の印で、いまターンの
    途中かを追う。途中から読み始めたときは、ターンの外から始まるとみなす。"""
    starts, mids, open_ = [], [], False
    for i, j in enumerate(recs):
        t = j.get("type")
        if t == "assistant":
            sr = (j.get("message") or {}).get("stop_reason")
            if sr == "tool_use":
                open_ = True
            elif sr is not None:
                open_ = False
        elif t == "system":
            if j.get("subtype") == "turn_duration":
                open_ = False
        elif t == "user":
            if _text_of((j.get("message") or {}).get("content")).lstrip().startswith(_INTERRUPTED):
                open_ = False  # Esc で止めた: 次の入力は新しいターン
            elif _turn_head(j):
                (mids if open_ else starts).append(i)
    return starts, mids


def _records(data, partial):
    lines = data.split(b"\n")
    if partial:
        lines = lines[1:]  # 途中から読んだ最初の行は欠けている
    recs = []
    for raw in lines:
        if b'"user"' not in raw and b'"assistant"' not in raw and b'"system"' not in raw:  # 速く飛ばす
            continue
        try:
            j = json.loads(raw)
        except ValueError:
            continue
        if isinstance(j, dict) and not j.get("isSidechain"):
            recs.append(j)
    return recs


def read_turn(transcript, end=None, last_message=None, window=TRANSCRIPT_WINDOW):
    """会話記録（JSONL）の end バイトまでで、最後のターンの {"kind", "input", "reply"} を返す。

    end は Stop の時点の大きさ（判定が遅れて走っても、後のターンを混ぜないため）。最後の返答が会話記録に
    まだ書かれていなければ last_message（Stop の last_assistant_message）を足す。読めなければ OSError。
    """
    with open(transcript, "rb") as f:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        stop = size if not isinstance(end, int) or end <= 0 or end > size else end
        while True:
            # ツールの結果が大きいターンは頭が窓の外にある。見つかるまで窓を広げる（上限 MAX_WINDOW）
            start = max(0, stop - window)
            f.seek(start)
            recs = _records(f.read(stop - start), start > 0)
            starts, mids = _turn_heads(recs)
            if starts or start == 0 or window >= MAX_WINDOW:
                break
            window = min(MAX_WINDOW, window * 4)
    head = starts[-1] if starts else None
    if head is None:
        kind, inp, body = "不明（入力は読めない）", "", recs
    else:
        # 同じターンの頭にまとめて届いた入力（間に返答の無い頭の並び。ほかのセッションの知らせが 2 通など）
        group = [head]
        for i in reversed(starts[:-1]):
            if any(r.get("type") == "assistant" for r in recs[i:group[0]]):
                break
            group.insert(0, i)
        parts = [_kind(recs[i]) for i in group]
        kinds = [k for k, _ in parts]
        kind = "ユーザー" if "ユーザー" in kinds else kinds[-1]
        inp = parts[0][1] if len(parts) == 1 else "\n\n".join(f"［{k}］{t}" for k, t in parts)
        # ターンの途中に人が打った入力（作業中に打ち足したもの）は、判断待ちへの答えのことがあるので足す。
        # 途中に届いたほかのセッションの知らせ・サブエージェントの報告は、頭と取り違えないよう飛ばすだけにする
        extra = [_kind(recs[i])[1] for i in mids if i > head and _kind(recs[i])[0] == "ユーザー"]
        if extra:
            inp = inp + "\n\n（ターンの途中に届いたユーザーの入力）\n" + "\n\n".join(extra)
        body = recs[head + 1:]
    replies, seen = [], set()
    for j in body:
        m = j.get("message") or {}
        if j.get("type") != "assistant" or m.get("model") == "<synthetic>":
            continue
        for b in m.get("content") or []:
            if isinstance(b, dict) and b.get("type") == "text" and b.get("text", "").strip():
                key = (m.get("id"), b["text"][:80])
                if key not in seen:
                    seen.add(key)
                    replies.append(b["text"].strip())
    if head is None:
        replies = replies[-1:]  # ターンの頭が分からない: 前のターンの返答を混ぜないよう、最後の 1 つだけ
    last = last_message.strip() if isinstance(last_message, str) else ""
    if last and (not replies or replies[-1] != last) and last not in replies:
        replies.append(last)
    return {"kind": kind, "input": inp, "reply": "\n\n".join(replies)}


def build_message(prev, turn):
    """判定器の標準入力に渡す文（試験の run.py の build_msg と同じ形）。"""
    prev_txt = "\n".join(f"- {p}" for p in prev) if prev else "（なし）"
    inp = turn.get("input") or ""
    if turn.get("kind") != "ユーザー":
        inp = inp.split("<artifact-content-authored-by-others/>")[0]
    reply = (turn.get("reply") or "").strip()
    return (f"## 前回までの判断待ち\n{prev_txt}\n\n"
            f"## 今回のターンの入力（種類: {turn.get('kind')}）\n{clip(inp.strip(), 1200, 800)}\n\n"
            f"## 担当の返答\n{clip(reply, 2500, 3500) or '（返答なし）'}\n")


# ---- 判定器の出力 --------------------------------------------------------------------

def parse_output(stdout):
    """判定器の標準出力から一覧を取り出す。形が違えば ValueError（理由つき）。

    claude -p --output-format json の形（{"result": "<文>", "is_error": …}）なら result の中の JSON を、
    そうでなければ標準出力そのものを {"pending": [...]} として読む（command で差し替えた判定器のため）。
    """
    try:
        d = json.loads(stdout)
    except ValueError:
        raise ValueError("標準出力が JSON でない")
    if isinstance(d, dict) and "result" in d and "pending" not in d:
        if d.get("is_error"):
            raise ValueError(f"判定器がエラーを返した: {str(d.get('result'))[:200]}")
        res = d.get("result")
        if not isinstance(res, str):
            raise ValueError("result が文字列でない")
        s = res.strip()
        m = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", s, re.S)  # コードの囲みだけは外す（指示文では書かせない）
        if m:
            s = m.group(1)
        try:
            d = json.loads(s)
        except ValueError:
            raise ValueError(f"result が JSON でない: {s[:200]!r}")
    if not isinstance(d, dict) or set(d) != {"pending"}:
        raise ValueError(f"{{\"pending\": [...]}} の形でない: {str(d)[:200]}")
    items = d["pending"]
    if not isinstance(items, list) or not all(isinstance(x, str) for x in items):
        raise ValueError("pending が文字列のリストでない")
    out = []
    for x in (" ".join(x.split()) for x in items):  # 改行を 1 行に（一覧は 1 件 1 行で見せる）
        if x and x not in out:
            out.append(x)
    if not valid_pending_items(out):
        raise ValueError(f"件数（{PENDING_MAX_ITEMS} 件まで）か 1 件の長さ（{PENDING_MAX_CHARS} 字まで）を超えた")
    return out


def judge_argv(conf, prompt):
    """判定器のコマンド。command を書けばそれ（標準入力に文、標準出力に JSON）、無ければ claude -p。"""
    cmd = conf.get("command")
    if cmd:
        return shlex.split(cmd) if isinstance(cmd, str) else list(cmd)
    # --safe-mode: 設定の hook と CLAUDE.md を読まない（hook から判定がまた起動しない・指示文だけで決める）。
    # --bare は API 鍵が要るので使わない（ログインのまま使う）
    return ["claude", "-p", "--safe-mode", "--model", conf.get("model") or "haiku", "--system-prompt", prompt,
            "--tools", "", "--strict-mcp-config", "--no-session-persistence", "--output-format", "json"]


# 判定器に渡す環境の名前（頭が一致するもの）。ログインの置き場・API 鍵・Bedrock / Vertex・プロキシ・証明書は、
# 利用者の claude がそのまま動くように渡す。ペインの KITTY_*・セッションの CLAUDE_CODE_SESSION_ID・CLAUDECODE などは
# 渡さない（入れ子の claude として振る舞わせない）
PASS_ENV = ("HOME", "PATH", "USER", "LOGNAME", "LANG", "LC_", "TZ", "TMPDIR", "XDG_CONFIG_HOME", "XDG_DATA_HOME",
            "XDG_CACHE_HOME", "XDG_RUNTIME_DIR", "CLAUDE_CONFIG_DIR", "ANTHROPIC_", "CLAUDE_CODE_USE_BEDROCK",
            "CLAUDE_CODE_USE_VERTEX", "AWS_", "GOOGLE_", "CLOUD_ML_", "VERTEX_", "HTTP_PROXY", "HTTPS_PROXY",
            "NO_PROXY", "http_proxy", "https_proxy", "no_proxy", "NODE_EXTRA_CA_CERTS", "SSL_CERT_")


# 名前がちょうど一致するものだけ渡す（CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR のような、切り離した子には無い fd を
# 指す変数まで渡さないため）
PASS_ENV_EXACT = ("CLAUDE_CODE_OAUTH_TOKEN",)


def judge_env(env, prompt_path, model):
    """判定器に渡す環境: 要るものだけ（PASS_ENV）。"""
    out = {k: v for k, v in env.items() if isinstance(v, str) and (k.startswith(PASS_ENV) or k in PASS_ENV_EXACT)}
    out.setdefault("HOME", str(Path.home()))
    out.setdefault("PATH", os.defpath)
    out.setdefault("LANG", "ja_JP.UTF-8")
    out.update({"TERM": "dumb",
           "CLAUDE_KITTY_STATE": "off",  # 子の claude の hook が、もし動いても色を変えない
           "CLAUDE_STATE_PENDING_PROMPT": str(prompt_path), "CLAUDE_STATE_PENDING_MODEL": model or "haiku"})
    return out


def run_judge(conf, message, env, cwd, run=subprocess.run):
    """判定器を 1 回呼んで一覧を返す。失敗は ValueError（理由つき）。"""
    pf = Path(os.path.expanduser(conf["prompt_file"])) if conf.get("prompt_file") else PROMPT_FILE
    try:
        prompt = pf.read_text(encoding="utf-8")
    except OSError as e:
        raise ValueError(f"指示文を読めない: {pf}: {e}")
    Path(cwd).mkdir(parents=True, exist_ok=True)
    timeout = conf.get("timeout_sec") or 60
    try:
        r = run(judge_argv(conf, prompt), input=message, capture_output=True, text=True, cwd=str(cwd),
                env=judge_env(env, pf, conf.get("model")), timeout=timeout)
    except subprocess.TimeoutExpired:
        raise ValueError(f"{timeout:g} 秒で終わらなかった")
    except OSError as e:
        raise ValueError(f"起動できない: {e}")
    if r.returncode != 0:
        raise ValueError(f"終了コード {r.returncode}: {(r.stderr or r.stdout or '').strip()[-200:]}")
    return parse_output(r.stdout)


# ---- 待ち行列 ------------------------------------------------------------------------

def judge_root(d):
    return Path(d) / "pending-judge"


def queue_dir(d, sid):
    return judge_root(d) / sid


def judge_cwd(d):
    """判定器を動かす空のフォルダ（プロジェクトの設定や CLAUDE.md を拾わないため）。"""
    return judge_root(d) / ".cwd"


def enqueue(d, sid, entry):
    """待ち行列に 1 つ置く（名前は時刻の順。書きかけを読ませないよう rename する）。"""
    q = queue_dir(d, sid)
    name = f"{time.time_ns():020d}-{os.getpid()}.json"
    tmp = q / f".{name}.tmp"
    for attempt in range(3):
        # 処理し終えた judge が空のフォルダを消すのと重なったら、作り直して書き直す
        q.mkdir(parents=True, exist_ok=True)
        try:
            tmp.write_text(json.dumps(entry, ensure_ascii=False))
            os.replace(tmp, q / name)
            return q / name
        except FileNotFoundError:
            if attempt == 2:
                raise


def queued(d, sid):
    try:
        return sorted(p for p in queue_dir(d, sid).glob("*.json"))
    except OSError:
        return []


def drain(d, sid, process, log=lambda m: None):
    """セッションの待ち行列を古い順に処理する。ほかの judge が処理中なら何もせずに返す（そちらが拾う）。

    置く側は「置いてからロックを試す」、処理する側は「ロックを外してから残りを見る」ので、取りこぼさない。
    処理した数を返す。
    """
    root = judge_root(d)
    root.mkdir(parents=True, exist_ok=True)
    n = 0
    with open(root / f".{sid}.lock", "w") as lk:
        while True:
            try:
                fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return n
            try:
                while True:
                    files = queued(d, sid)
                    if not files:
                        break
                    if len(files) > MAX_QUEUE:
                        for f in files[:len(files) - MAX_QUEUE]:
                            f.unlink(missing_ok=True)
                        log(f"待ち行列が {len(files)} 件に溜まったので、古い {len(files) - MAX_QUEUE} 件を捨てた")
                        continue
                    f = files[0]
                    try:
                        entry = json.loads(f.read_text())
                    except (OSError, ValueError):
                        entry = None
                    f.unlink(missing_ok=True)
                    if isinstance(entry, dict):
                        process(entry)
                        n += 1
            finally:
                fcntl.flock(lk, fcntl.LOCK_UN)
            if not queued(d, sid):
                try:
                    queue_dir(d, sid).rmdir()
                except OSError:
                    pass
                return n


def busy(d, sid):
    """判定の待ち行列にターンが残っているか、judge が処理中（ロックを持っている）か。画面の文を選ぶためだけに使う。

    ロックは試してすぐ返す。待ち行列が空のときだけ試すので、その一瞬に起動した judge が処理を譲っても、そのターンは
    次の judge が拾う（drain の決まり）。"""
    if queued(d, sid):
        return True
    lock = judge_root(d) / f".{sid}.lock"
    if not lock.exists():
        return False
    try:
        with open(lock, "r") as lk:
            try:
                fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(lk, fcntl.LOCK_UN)
    except OSError:
        return False
    return bool(queued(d, sid))   # ロックを持っていた一瞬に置かれ、judge が譲った分も「判定中」に数える


# ---- SessionEnd で残した一覧（resume で戻す） ------------------------------------------------

def kept_path(d, sid):
    return judge_root(d) / ".kept" / f"{sid}.json"  # 頭の . で、セッションの待ち行列（id に . は入らない）と分ける


def keep(d, sid, pending, now=None):
    """SessionEnd で消える記録から、一覧（と、nq で取り下げた印 nq_at・nq_ended）を残す（同じ会話を resume したら戻す）。
    古いものはここで捨てる。"""
    now = time.time() if now is None else now
    p = kept_path(d, sid)
    p.parent.mkdir(parents=True, exist_ok=True)
    for old in p.parent.glob("*.json"):
        try:
            if old.stat().st_mtime < now - KEPT_DAYS * 86400:
                old.unlink()
        except OSError:
            pass
    tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(pending, ensure_ascii=False))
    os.replace(tmp, p)


def take_kept(d, sid):
    """残した一覧（印だけのこともある）を読む（無ければ None）。消すのは呼ぶ側が記録に戻してから（drop_kept）。"""
    try:
        v = json.loads(kept_path(d, sid).read_text())
    except (OSError, ValueError):
        return None
    return v if isinstance(v, dict) else None


def drop_kept(d, sid):
    try:
        kept_path(d, sid).unlink()
    except OSError:
        pass
