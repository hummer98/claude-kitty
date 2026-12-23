"""KWin スクリプトを一回だけ実行して結果を受け取る（claude-browser / claude-view 共通）。

窓の操作は KDE Plasma の KWin だけ（qdbus でスクリプトを読ませ、結果を journalctl --user から読む）。
KWin が無い環境では、何が足りないかを書いて止める（die）。"""
import contextlib
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

from core import parse_journal
from rundir import runtime_dir

STATE_DIR = runtime_dir() / "claude-browser"


def die(msg):
    print(f"{Path(sys.argv[0]).name}: {msg}", file=sys.stderr)
    sys.exit(1)


# Plasma 6 の qdbus は、ディストリビューションによって qdbus6・qdbus-qt6 の名前で入る
QDBUS_NAMES = ("qdbus", "qdbus6", "qdbus-qt6")
NO_KWIN = "窓の配置は KDE Plasma の KWin だけで動く（ほかのデスクトップは SETUP.md の移植の手引き）"


def qdbus_path(env, which=shutil.which):
    """qdbus の場所: $CLAUDE_KITTY_QDBUS > PATH の qdbus・qdbus6・qdbus-qt6。無ければ None。"""
    if env.get("CLAUDE_KITTY_QDBUS"):
        return env["CLAUDE_KITTY_QDBUS"]
    for name in QDBUS_NAMES:
        found = which(name, path=env.get("PATH"))
        if found:
            return found
    return None


def _qdbus():
    qdbus = qdbus_path(os.environ)
    if not qdbus:
        die(f"qdbus（{'・'.join(QDBUS_NAMES)}）が無いので KWin を呼べない。{NO_KWIN}")
    return qdbus


def _load_and_run(qdbus, path, token):
    """スクリプトを読み込んで動かす。run は、スクリプトの本体を最後まで評価してから返る。"""
    try:
        r = subprocess.run([qdbus, "org.kde.KWin", "/Scripting", "org.kde.kwin.Scripting.loadScript",
                            str(path), token], capture_output=True, text=True)
    except OSError as e:
        die(f"qdbus を動かせない（{qdbus}: {e}）。{NO_KWIN}")
    sid = r.stdout.strip()
    if not sid.lstrip("-").isdigit() or int(sid) < 0:
        # KWin が動いていない（KDE 以外のデスクトップ）と、qdbus は何も返さずにエラーを出す
        why = (r.stderr or "").strip().splitlines()
        die(f"KWin スクリプトを読み込めない（KWin が動いていない？）: {sid or (why[-1] if why else '応答なし')!r}。{NO_KWIN}")
    return subprocess.run([qdbus, "org.kde.KWin", f"/Scripting/Script{sid}", "org.kde.kwin.Script.run"],
                          capture_output=True)


def _unload(qdbus, token):
    try:
        subprocess.run([qdbus, "org.kde.KWin", "/Scripting", "org.kde.kwin.Scripting.unloadScript", token],
                       capture_output=True)
    except OSError:
        pass


def kwin(js_body):
    """KWin スクリプトを実行し、console.info の出力（トークン付き行）を返す。"""
    qdbus = _qdbus()
    if not shutil.which("journalctl", path=os.environ.get("PATH")):
        die(f"journalctl が無いので KWin スクリプトの結果を受け取れない。{NO_KWIN}")
    token = f"cb{os.getpid()}x{time.time_ns()}"
    js = js_body.replace("@@OUT@@", f'console.info("{token} " + ')
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    path = STATE_DIR / f"{token}.js"
    path.write_text(js)
    since = int(time.time()) - 1
    try:
        _load_and_run(qdbus, path, token)
        for _ in range(40):  # journal への反映を待つ（最大 6 秒）
            time.sleep(0.15)
            j = subprocess.run(["journalctl", "--user", "-o", "cat", f"--since=@{since}"],
                               capture_output=True, text=True).stdout
            lines, ended = parse_journal(j, token)
            if ended:
                return lines
        die("KWin スクリプトの応答が journal に出ない")
    finally:
        _unload(qdbus, token)
        path.unlink(missing_ok=True)


WATCH_SIGNALS = (signal.SIGTERM, signal.SIGHUP)


@contextlib.contextmanager
def kwin_watch(js_body):
    """with の間だけ KWin スクリプトを読み込んだままにする（workspace.windowAdded などを待つ監視）。

    入った時点で、スクリプトの本体（connect）は動き終わっている。どう抜けても外す: 例外・die（SystemExit）・Ctrl+C と、
    SIGTERM・SIGHUP（ふつうは後片付けなしで落ちるので、間だけ SystemExit に変える）。SIGKILL では外せないので、
    スクリプトの側でも時間で自分を外せるよう、本体の @@TOKEN@@ を自分の名前（文字列）に置き換える。
    読み込めなければ stderr に 1 行出し、監視なしで続ける（監視は補助で、本来の操作を止めるほどではない）。"""
    qdbus = _qdbus()
    token = f"cb{os.getpid()}w{time.time_ns()}"

    def on_signal(signum, frame):
        raise SystemExit(128 + signum)

    saved = {}
    path = STATE_DIR / f"{token}.js"
    loaded = False
    try:
        for sig in WATCH_SIGNALS:
            if signal.getsignal(sig) != signal.SIG_IGN:  # nohup で無視しているものは、無視のまま
                saved[sig] = signal.signal(sig, on_signal)
        try:
            STATE_DIR.mkdir(parents=True, exist_ok=True)
            path.write_text(js_body.replace("@@TOKEN@@", f'"{token}"'))
            loaded = True  # 読み込みの途中で止められても外す（無い名前の unload は何もしない）
            _load_and_run(qdbus, path, token)
        except SystemExit as e:
            if e.code != 1:  # シグナル（die は 1）
                raise
            loaded = False
            print(f"{Path(sys.argv[0]).name}: KWin の監視を張れない（理由は上の行）。監視なしで続ける", file=sys.stderr)
        yield
    finally:
        # 外している途中で止められても残さないよう、間はシグナルを受けない
        for sig in saved:
            signal.signal(sig, signal.SIG_IGN)
        if loaded:
            _unload(qdbus, token)
        path.unlink(missing_ok=True)
        for sig, handler in saved.items():
            signal.signal(sig, handler)


def active_window_pid():
    out = kwin("""
const a = workspace.activeWindow;
@@OUT@@String(a ? a.pid : -1));
@@OUT@@"END");""")
    return int(out[0]) if out else -1
