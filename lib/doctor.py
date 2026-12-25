#!/usr/bin/env python3
"""claude-kitty doctor: 入っているもの・動くものを 1 行ずつ調べ、足りなければ直し方を出す（読むだけ）。

  claude-kitty doctor [--json]

行の頭: OK（よい）・NG（問題。直し方を → の後に）・注意（無くても主なツールは動く）・--（この環境では調べない）。
終了コード: 0 = NG が無い、1 = NG がある。

kitty には `kitten @ ls`（読むだけ）しか送らない。systemd は is-enabled / is-active だけ、launchd は launchctl print
だけ。設定は各ツールの読み込みの関数で読む。
"""
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(REPO / "tools"))

UNITS = ["claude-state-watch.service", "claude-roster-save.timer", "claude-session-stats.timer", "claude-waits.service"]
AGENTS = ["claude-kitty.state-watch", "claude-kitty.roster-save", "claude-kitty.session-stats", "claude-kitty.waits"]
MIN_PYTHON = (3, 9)  # macOS の Command Line Tools の /usr/bin/python3 が 3.9
HOOK_LABELS = {"state": "claude-state（状態の色）", "lang": "claude-lang-check", "guard": "claude-guard", "relay": "claude-relay",
               "model": "claude-presence（モデルの切り替え）", "suffix": "claude-prompt-suffix（文の最後の略号）",
               "waits": "claude-waits（待ちの台帳）", "mode": "claude-mode（活動のモード）"}


class Ctx:
    """調べる環境。テストでは run / which / os_name / env を差し替える。"""

    def __init__(self, env=None, os_name=None, run=None, which=None, repo=REPO, python=None, statvfs=None, procs=None):
        self.env = dict(os.environ if env is None else env)
        self.statvfs = statvfs or os.statvfs
        self.procs = procs  # lib/bgshell.py の Sys の代わり（テスト用）
        self.home = Path(self.env.get("HOME") or os.path.expanduser("~"))
        self.os_name = os_name or os.uname().sysname
        self._run = run
        self._which = which
        self.repo = Path(repo)
        self.python = python or sys.version_info[:3]

    def run(self, argv, timeout=5):
        """(終了コード, stdout)。動かせなければ (None, エラーの文)。"""
        if self._run:
            return self._run(list(argv), timeout)
        try:
            r = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)
            return r.returncode, r.stdout
        except (OSError, subprocess.SubprocessError) as e:
            return None, str(e)

    def which(self, name):
        if self._which:
            return self._which(name)
        return shutil.which(name, path=self.env.get("PATH"))

    @property
    def bin_dir(self):
        return Path(self.env.get("CLAUDE_KITTY_BIN_DIR") or self.home / ".local" / "bin")

    @property
    def settings(self):
        return Path(self.env.get("CLAUDE_CONFIG_DIR") or self.home / ".claude") / "settings.json"

    @property
    def config_home(self):
        return Path(self.env.get("XDG_CONFIG_HOME") or self.home / ".config")

    @property
    def kitty_dir(self):
        return Path(self.env.get("KITTY_CONFIG_DIRECTORY") or self.config_home / "kitty")


class Report:
    def __init__(self):
        self.items = []

    def add(self, status, name, detail, fix=""):
        self.items.append({"status": status, "name": name, "detail": detail, "fix": fix})

    def ok(self, name, detail):
        self.add("ok", name, detail)

    def ng(self, name, detail, fix):
        self.add("ng", name, detail, fix)

    def warn(self, name, detail, fix=""):
        self.add("warn", name, detail, fix)

    def skip(self, name, detail):
        self.add("skip", name, detail)

    @property
    def problems(self):
        return sum(1 for i in self.items if i["status"] == "ng")

    @property
    def warnings(self):
        return sum(1 for i in self.items if i["status"] == "warn")


# ---- kitty ------------------------------------------------------------------

def find_kitty(ctx):
    for p in (ctx.env.get("CLAUDE_KITTY_KITTY"), str(ctx.home / ".local/kitty.app/bin/kitty"), ctx.which("kitty"),
              "/Applications/kitty.app/Contents/MacOS/kitty"):
        if p and os.path.exists(p):
            return p
    return None


def find_kitten(ctx):
    for p in (ctx.env.get("CLAUDE_KITTY_KITTEN"), str(ctx.home / ".local/kitty.app/bin/kitten"), ctx.which("kitten"),
              "/Applications/kitty.app/Contents/MacOS/kitten"):
        if p and os.path.exists(p):
            return p
    return None


def kitty_sockets(ctx):
    if ctx.env.get("KITTY_LISTEN_ON"):
        return [ctx.env["KITTY_LISTEN_ON"]]
    from statewatch import find_sockets
    return find_sockets(ctx.env)


def check_kitty(ctx, rep):
    kitty = find_kitty(ctx)
    if not kitty:
        rep.ng("kitty", "見つからない", "公式のインストーラで入れる（SETUP.md の 1.）か、$CLAUDE_KITTY_KITTY で場所を指す")
        return
    rc, out = ctx.run([kitty, "--version"])
    m = re.search(r"kitty (\d+(?:\.\d+)+)", out or "")
    if rc != 0 or not m:
        rep.ng("kitty", f"版を読めない（{kitty}）", "kitty --version が動くか確認する")
    else:
        rep.ok("kitty", f"{m.group(1)}（{kitty}）")
    kitten = find_kitten(ctx)
    socks = kitty_sockets(ctx)
    if not kitten:
        rep.ng("kitten @ ls", "kitten が見つからない", "kitty と一緒に入る。別の場所なら $CLAUDE_KITTY_KITTEN で指す")
        return
    if not socks:
        rep.warn("kitten @ ls", "動いている kitty のソケットが無い（確認できない）",
                 "claude-kitty で kitty を起動してから、もう一度 claude-kitty doctor")
        rep.warn("layout_state.pairs", "kitty が動いていないので確認できない")
        return
    pairs, splits, failed = 0, 0, []
    for s in socks:
        rc, out = ctx.run([kitten, "@", "--to", s, "ls"], timeout=5)
        try:
            data = json.loads(out) if rc == 0 else None
        except ValueError:
            data = None
        if not isinstance(data, list):
            failed.append(s)
            continue
        for osw in data:
            for t in osw.get("tabs", []) if isinstance(osw, dict) else []:
                st = t.get("layout_state") or {}
                if t.get("layout") == "splits" or st.get("class") == "Splits":
                    splits += 1
                    pairs += "pairs" in st
    if failed:
        where = "/tmp" if ctx.os_name == "Darwin" else "${XDG_RUNTIME_DIR}"
        rep.ng("kitten @ ls", f"{len(failed)}/{len(socks)} の kitty で失敗（{failed[0]}）",
               f"kitty.conf に allow_remote_control socket-only と listen_on unix:{where}/kitty-{{kitty_pid}}"
               "（tools/install.sh --kitty）を入れ、kitty を起動し直す")
    else:
        rep.ok("kitten @ ls", f"{len(socks)} 個の kitty で通る")
    if splits == 0:
        if len(failed) < len(socks):
            rep.warn("layout_state.pairs", "splits のタブが無いので確認できない",
                     "kitty.conf に enabled_layouts splits,stack（tools/install.sh --kitty）")
    elif pairs == splits:
        rep.ok("layout_state.pairs", f"splits の {splits} 個のタブで出る")
    else:
        rep.ng("layout_state.pairs", f"splits の {splits - pairs}/{splits} 個のタブで出ない",
               "kitty が古い。0.51 以降に上げる（claude-view は分割の木を読む）")


def read_kitty_conf(path, conf_dir, env, seen=None):
    """kitty.conf の (キー, 値) の列。include を辿る（相対パスは kitty の設定ディレクトリから）。"""
    seen = set() if seen is None else seen
    real = os.path.realpath(path)
    if real in seen:
        return []
    seen.add(real)
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    out = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, _, val = line.partition(" ")
        val = val.strip()
        if key == "include":
            target = os.path.expandvars(os.path.expanduser(val))
            if not os.path.isabs(target):
                target = os.path.join(conf_dir, target)
            import glob
            for p in sorted(glob.glob(target)) or [target]:
                out.extend(read_kitty_conf(p, conf_dir, env, seen))
        else:
            out.append((key, val))
    return out


def check_kitty_conf(ctx, rep):
    conf = ctx.kitty_dir / "kitty.conf"
    if not conf.exists():
        rep.ng("kitty.conf", f"無い（{conf}）", "tools/install.sh --kitty")
        return
    d = {}
    for k, v in read_kitty_conf(conf, str(ctx.kitty_dir), ctx.env):
        d.setdefault(k, []).append(v)       # watcher は何行でも足される。ほかは最後が効く
    arc = (d.get("allow_remote_control") or [""])[-1]
    lis = (d.get("listen_on") or [""])[-1]
    if arc in ("socket-only", "socket", "yes", "y", "true") and lis.startswith("unix:"):
        rep.ok("kitty.conf のリモート操作", f"allow_remote_control {arc}、listen_on {lis}")
    else:
        rep.ng("kitty.conf のリモート操作", f"allow_remote_control {arc or '（無い）'}、listen_on {lis or '（無い）'}",
               "tools/install.sh --kitty（kitty/claude-kitty.conf を include する）のあと kitty を起動し直す")
    watchers = [w for v in d.get("watcher", []) for w in v.split() if "claude_state_watcher" in w]
    if not watchers:
        rep.warn("kitty.conf の watcher", "claude_state_watcher.py が無い（完了の緑を戻すのは claude-state watch だけになる）",
                 "tools/install.sh --kitty")
    else:
        w = watchers[-1]
        p = w if os.path.isabs(w) else os.path.join(str(ctx.kitty_dir), w)
        if os.path.exists(p):
            rep.ok("kitty.conf の watcher", w)
        else:
            rep.ng("kitty.conf の watcher", f"{p} が無い（kitty が watcher を読めない）", "tools/install.sh --kitty（リンクを張る）")
    fn = d.get("filter_notification") or []
    if fn:
        rep.ok("kitty.conf の filter_notification", fn[-1])
    else:
        rep.warn("kitty.conf の filter_notification", "無い（入力待ちのたびにデスクトップ通知が出る）",
                 "tools/install.sh --kitty か、kitty.conf に filter_notification all")


# ---- python / node ------------------------------------------------------------

def check_runtimes(ctx, rep):
    v = ".".join(map(str, ctx.python))
    want = ".".join(map(str, MIN_PYTHON))
    if tuple(ctx.python[:2]) >= MIN_PYTHON:
        rep.ok("python3", v)
    else:
        fix = ("brew install python で 3.9 以降を入れ、PATH で /usr/bin より前にする" if ctx.os_name == "Darwin"
               else f"python3 を {want} 以降にする")
        rep.ng("python3", f"{v}（{want} より古い）", fix)
    if browser_off(ctx):  # node を使うのは claude-browser の CDP だけ
        rep.skip("node", "調べない（browser.enabled: false）")
        return
    node = ctx.which("node")
    if not node:
        rep.warn("node", "無い（claude-browser の shot などの CDP が使えない）", "Node.js 22 以降を入れる")
        return
    rc, out = ctx.run([node, "--version"])
    m = re.match(r"v(\d+)\.", (out or "").strip())
    if rc != 0 or not m:
        rep.warn("node", f"版を読めない（{node}）", "node --version が動くか確認する")
    elif int(m.group(1)) >= 22:
        rep.ok("node", out.strip())
    else:
        rep.warn("node", f"{out.strip()}（22 より古い。claude-browser の CDP は組み込みの WebSocket を使う）", "Node.js 22 以降にする")


# ---- links / hooks ------------------------------------------------------------

def commands(ctx):
    return sorted(p.name for p in (ctx.repo / "bin").iterdir()
                  if p.is_file() and os.access(p, os.X_OK) and not p.name.startswith("."))


def check_links(ctx, rep):
    missing, other = [], []
    for name in commands(ctx):
        dest = ctx.bin_dir / name
        if not os.path.lexists(dest):
            missing.append(name)
        elif os.path.realpath(dest) != os.path.realpath(ctx.repo / "bin" / name):
            other.append(name)
    total = len(commands(ctx))
    if not missing and not other:
        rep.ok("コマンドのリンク", f"{total} 個（{ctx.bin_dir}）")
    else:
        parts = ([f"無い: {', '.join(missing)}"] if missing else []) + ([f"別のファイル: {', '.join(other)}"] if other else [])
        rep.ng("コマンドのリンク", "、".join(parts),
               "tools/install.sh --links" + ("（別のファイルは自分で消してから）" if other else ""))
    path = ctx.env.get("PATH", "").split(os.pathsep)
    if str(ctx.bin_dir) not in path:
        rep.warn("PATH", f"{ctx.bin_dir} が PATH に無い", f'シェルの rc に export PATH="{ctx.bin_dir}:$PATH"')


def check_hooks(ctx, rep):
    import merge_hooks as M
    try:
        data = M.load(ctx.settings)
    except M.Broken as e:
        rep.ng("settings.json", str(e), "JSON を直す（tools/install.sh はこのままでは書き換えない）")
        return
    for part, (state, missing) in M.status(data).items():
        if part in ("relay", "model"):
            continue  # 使う人だけのもの。relay は check_relay、model は check_model_policy が調べる
        name = f"hook: {HOOK_LABELS[part]}"
        if state == "none" and part == "suffix":
            rep.ok(name, "入っていない（任意。使うなら tools/install.sh --hooks=suffix。docs/prompt-suffix.md）")
            continue
        if state == "none" and part == "mode":
            rep.ok(name, "入っていない（任意。使うなら tools/install.sh --hooks=mode と設定の mode。docs/mode.md）")
            continue
        if state == "none" and part == "waits":
            rep.ok(name, "入っていない（任意。待ちを登録したセッションに見せるなら tools/install.sh --hooks=waits。docs/waits.md）")
            continue
        if state == "none":
            rep.warn(name, "入っていない", f"使うなら tools/install.sh --hooks={part}")
            continue
        details, fixes = [], []
        if state == "some":
            details.append(f"一部だけ（無い: {', '.join(missing)}）")
            fixes.append(f"tools/install.sh --hooks={part}")
        lost = hook_programs_missing(ctx, M, data, part)
        if lost:
            # ツールが見つからない hook は、Claude Code の中で黙って失敗する（色が変わらない・ガードが効かない）
            details.append(f"hook のツールが見つからない: {', '.join(lost)}")
            fixes.append("tools/install.sh --links でリンクを張り PATH に ~/.local/bin を入れるか、settings.json の command を"
                         f"このリポジトリの bin の絶対パス（{ctx.repo / 'bin'}/…）に書き直す")
        if details:
            rep.ng(name, "。".join(details), "。".join(fixes))
        else:
            rep.ok(name, "入っている")
        if part == "lang" and state != "none":
            from langcheck import load_lang_config
            cfg, _problems = load_lang_config(ctx.env)
            if cfg["enabled"] and not cfg["language"]:
                rep.warn(f"{name} の言語", "lang.language が決まっていない（または読めない）ので、hook は何もしない"
                         "（hook は Claude Code の環境で動くので、CLAUDE_LANG_CHECK_LANGUAGE で決めているならそちらが効く）",
                         "設定の lang.language に ja・zh・ko のどれかを書く（docs/config.md）")


def hook_programs_missing(ctx, M, data, part):
    """その部品の hook の command のうち、ツール（最初の語）が絶対パスでも PATH でも見つからないもの。

    PATH は doctor を動かしたシェルのもの（Claude Code を別の環境から起動すると違うことがある。素の名前の hook が
    ここで見つかっても、Claude Code の PATH に無ければ失敗する）。"""
    lost = []
    for c in M.commands(data, part):
        prog = M.program(c)
        if not prog:
            continue
        if not program_found(ctx, prog) and prog not in lost:
            lost.append(prog)
    return lost


def program_found(ctx, prog):
    """command の最初の語のツールが、絶対パス（~・$HOME は調べる環境の HOME）でも PATH でも見つかるか。"""
    p = prog.replace("${HOME}", str(ctx.home)).replace("$HOME", str(ctx.home))
    if p == "~" or p.startswith("~/"):
        p = str(ctx.home) + p[1:]       # 調べる環境の HOME（doctor を動かしたプロセスの HOME ではない）
    else:
        p = os.path.expanduser(p)       # ~user の形
    if "/" in p:
        return os.path.isfile(p) and os.access(p, os.X_OK)
    return bool(ctx.which(p))


def check_statusline(ctx, rep):
    """settings.json の statusLine が claude-statusline か・別のものか・無いか（読むだけ。どれも任意なので NG にしない。
    claude-statusline なのにツールが見つからないときだけ NG: ステータス行が黙って空になるため）。"""
    import merge_hooks as M
    import merge_statusline as MS
    try:
        data = M.load(ctx.settings)
    except M.Broken:
        return  # settings.json の行で NG にする
    sl = data.get("statusLine")
    if sl is None:
        rep.ok("statusLine", "無し（claude-statusline は任意。使うなら tools/install.sh --statusline。docs/statusline.md）")
    elif not MS.ours(sl):
        shown = sl.get("command") if isinstance(sl, dict) else sl
        rep.ok("statusLine", f"別のもの（{shown!r}。claude-statusline は使っていない）")
    elif not program_found(ctx, M.program(sl["command"])):
        rep.ng("statusLine", f"claude-statusline だがツールが見つからない: {sl['command']}",
               "tools/install.sh --links でリンクを張るか、settings.json の command をこのリポジトリの "
               f"{ctx.repo / 'bin' / 'claude-statusline'} に書き直す")
    else:
        rep.ok("statusLine", f"claude-statusline（{sl['command']}）")


# ---- systemd / launchd ----------------------------------------------------------

def check_launchd(ctx, rep):
    """macOS: contrib/launchd の LaunchAgent が入っていて、launchctl に読み込まれているか。"""
    agent_dir = Path(ctx.env.get("CLAUDE_KITTY_LAUNCH_AGENTS") or ctx.home / "Library" / "LaunchAgents")
    lc = ctx.which("launchctl") or ("/bin/launchctl" if os.path.exists("/bin/launchctl") else None)
    uid = os.getuid()
    for label in AGENTS:
        name = f"launchd: {label}"
        if not (agent_dir / f"{label}.plist").exists():
            fix = "tools/install.sh --launchd"
            if label == "claude-kitty.state-watch":
                rep.warn(name, "入っていない（見た完了の緑が idle に戻らない・消えた色が塗り直されない）", fix)
            else:
                rep.warn(name, "入っていない", fix)
            continue
        if not lc:
            rep.warn(name, "launchctl が無いので読み込みを確認できない")
            continue
        rc, _out = ctx.run([lc, "print", f"gui/{uid}/{label}"])
        if rc == 0:
            rep.ok(name, "入っていて、読み込まれている")
        else:
            rep.ng(name, "入っているが、読み込まれていない",
                   f"launchctl bootstrap gui/{uid} {agent_dir / (label + '.plist')}（理由は ~/Library/Logs/claude-kitty/）")


def check_systemd(ctx, rep):
    if ctx.os_name == "Darwin":
        check_launchd(ctx, rep)
        return
    if ctx.os_name != "Linux":
        rep.skip("systemd", f"{ctx.os_name} では使わない")
        return
    sc = ctx.which("systemctl")
    if not sc:
        rep.skip("systemd", "systemctl が無い")
        return
    unit_dir = ctx.config_home / "systemd" / "user"
    for u in UNITS:
        if not (unit_dir / u).exists():
            rep.warn(f"systemd: {u}", "入っていない", "tools/install.sh --systemd")
            continue
        _rc, en = ctx.run([sc, "--user", "is-enabled", u])
        _rc, act = ctx.run([sc, "--user", "is-active", u])
        en, act = (en or "").strip(), (act or "").strip()
        if en != "enabled":
            rep.ng(f"systemd: {u}", f"enable されていない（{en or '?'}）", f"systemctl --user enable --now {u}")
        elif act != "active":
            rep.ng(f"systemd: {u}", f"動いていない（{act or '?'}）",
                   f"journalctl --user -u {u} で理由を見てから systemctl --user restart {u}")
        else:
            rep.ok(f"systemd: {u}", "enable 済み・動いている")


# ---- 設定 ---------------------------------------------------------------------

def check_config(ctx, rep):
    from config import (config_path, load_browser_config, load_kitty_config, load_roster_config, load_state_config,
                        load_view_config)
    path = config_path(ctx.env)
    if not path.exists():
        rep.ok("設定ファイル", f"無い（既定値で動く。例は config.example.json、説明は docs/config.md）: {path}")
        return
    fix = f"{path} を直す（docs/config.md）"

    def strict(name, fn):
        try:
            fn()
            rep.ok(f"設定: {name}", "読める")
        except ValueError as e:
            rep.ng(f"設定: {name}", str(e), fix)

    def lenient(name, fn):
        _out, problems = fn()
        if problems:
            rep.ng(f"設定: {name}", "; ".join(problems), fix)
        else:
            rep.ok(f"設定: {name}", "読める")
    strict("view", lambda: load_view_config(ctx.env, path))
    strict("state", lambda: load_state_config(ctx.env, path))
    from langcheck import load_lang_config
    lenient("lang", lambda: load_lang_config(ctx.env, path))
    from guardhook import load_guard_config
    lenient("guard_hook", lambda: load_guard_config(ctx.env, path))
    from promptsuffix import load_config as load_prompt_suffix_config
    lenient("prompt_suffix", lambda: load_prompt_suffix_config(ctx.env, path))
    from mode import load_config as load_mode_config
    lenient("mode", lambda: load_mode_config(ctx.env, path))
    from sessionstats import load_settings
    strict("session_stats", lambda: load_settings(ctx.env, path))
    strict("roster", lambda: load_roster_config(ctx.env, path))
    strict("kitty", lambda: load_kitty_config(ctx.env, path))
    strict("browser", lambda: load_browser_config(ctx.env, path))
    if uses_relay(path):
        from config import load_relay_config
        strict("relay", lambda: load_relay_config(ctx.env, path))
    from config import load_model_policy
    strict("model_policy", lambda: load_model_policy(ctx.env, path))
    from config import load_disk_watch_config
    strict("disk_watch", lambda: load_disk_watch_config(ctx.env, path))
    from config import load_permission_watch_config
    strict("permission_watch", lambda: load_permission_watch_config(ctx.env, path))
    from config import load_statusline_config
    strict("statusline", lambda: load_statusline_config(ctx.env, path))
    from config import load_waits_config
    strict("waits", lambda: load_waits_config(ctx.env, path))
    from agentcontext import load_config as load_agent_context_config
    try:
        ac = load_agent_context_config(ctx.env, path)
        rep.ok("設定: agent_context", "読める")
        from agentcontext import TOTAL_MAX, worst_total
        if worst_total(ac["rules"]) > TOTAL_MAX:
            rep.warn("agent_context の字数",
                     f"全部の規則が当たると合計 {worst_total(ac['rules'])} 字で、上限 {TOTAL_MAX} 字を超えうる"
                     "（超えた規則の文は入らない）", f"{path} の agent_context.rules の text を短くする")
    except ValueError as e:  # hook はどの規則の文も入れない（docs/agent-context.md）
        rep.ng("設定: agent_context", f"設定が正しくない（サブエージェントに文を入れない）: {e}", fix)


# ---- デスクトップ・Chrome ------------------------------------------------------

def browser_off(ctx):
    """設定の browser.enabled が false か（壊れた設定は「設定: browser」の行で NG にするので、ここでは False）。"""
    from config import load_browser_config
    try:
        return not load_browser_config(ctx.env)["enabled"]
    except ValueError:
        return False


def check_browser(ctx, rep):
    """claude-browser と同じ探し方（lib/browser.py）で、起動する Chrome とプロファイルの置き場を出す。"""
    from browser import FLATPAK_CHROME, SEARCHED, find_browser
    from config import load_browser_config
    if browser_off(ctx):  # Chrome を探さない（flatpak info も呼ばない）
        rep.ok("browser", "オフ（browser.enabled: false）")
        return
    try:
        conf = load_browser_config(ctx.env)
    except ValueError:
        # 壊れた設定は「設定: browser」の行で NG にする
        conf = {"enabled": True, "command": None, "profile_root": None, "save_passwords": False}

    def flatpak_has(app):
        fp = ctx.which("flatpak")
        return bool(fp) and ctx.run([fp, "info", app], timeout=5)[0] == 0

    b = find_browser(conf, ctx.env, ctx.home, ctx.which, os.path.exists, flatpak_has, ctx.os_name)
    if b["command"] is None:
        rep.warn("Chrome", f"見つからない（探したもの: {SEARCHED}）",
                 "claude-browser を使うなら Chrome か Chromium を入れる（Flatpak なら flatpak install flathub "
                 f"{FLATPAK_CHROME}）。別の場所・別の名前なら設定の browser.command（docs/config.md）")
        return
    cmd = b["command"]
    if b["configured"] and not (ctx.which(cmd[0]) or os.path.exists(cmd[0])):
        rep.ng("Chrome", f"設定の browser.command の {cmd[0]} が見つからない", "browser.command を直す（docs/config.md）")
        return
    if b["kind"] == "flatpak":
        how = f"Flatpak の {b['name']}"
    elif b["kind"] == "snap":
        how = f"Snap の {b['name']}"
    else:
        how = cmd[0]
    note = ""
    if b["kind"] in ("flatpak", "snap"):  # 不具合ではないので ok のまま、開き方の違いを知らせる（lib/sandboxfs.py）
        note = "。サンドボックスなのでホームの一部しか見えない。見えない場所の file:// は、アプリから見える場所に写して開く"
    rep.ok("Chrome", f"{how}{'（設定の browser.command）' if b['configured'] else ''}、プロファイル {b['profile_root']}{note}")


def check_desktop(ctx, rep):
    if ctx.os_name == "Linux":
        from kwin import QDBUS_NAMES, qdbus_path
        q = qdbus_path(ctx.env, which=lambda n, path=None: ctx.which(n))
        rc = ctx.run([q, "org.kde.KWin", "/Scripting"], timeout=3)[0] if q else None
        if rc == 0:
            rep.ok("KWin", f"{os.path.basename(q)} で KWin のスクリプトを呼べる")
        else:
            why = "KDE Plasma の KWin が応答しない" if q else f"qdbus（{'・'.join(QDBUS_NAMES)}）が無い"
            rep.warn("KWin", f"使えない（{why}）",
                     "claude-browser の重ね置き・claude-kitty のデスクトップ移動・保護する窓（view.guard）の確認だけが"
                     "使えない（ほかは動く。窓の操作は KDE Plasma 専用）")
        check_browser(ctx, rep)
    elif ctx.os_name == "Darwin":
        rep.skip("KWin", "macOS では使わない（claude-browser の重ね置きは試験的に CoreGraphics と CDP で行う。"
                         "claude-kitty の最大化・デスクトップ移動はしない。SETUP.md の macOS の節）")
        lsappinfo = ctx.which("lsappinfo") or ("/usr/bin/lsappinfo" if os.path.exists("/usr/bin/lsappinfo") else None)
        if lsappinfo:
            rep.ok("前面のアプリ（view.guard）", f"{lsappinfo} で読める")
        else:
            rep.warn("前面のアプリ（view.guard）", "lsappinfo が無い（view.guard を設定すると、当たるプロセスが動いているだけで"
                     "並べ替えを控える）")
        check_browser(ctx, rep)
    else:
        rep.skip("KWin / Chrome", f"{ctx.os_name} では調べない")


# ---- relay（設定に relay の節があるときだけ） ------------------------------------------------

def uses_relay(path):
    try:
        data = json.loads(Path(path).read_text() or "{}")
    except (OSError, ValueError):
        return False
    return isinstance(data, dict) and data.get("relay") is not None


def check_sshd(ctx, rep):
    name = "relay: sshd"
    if ctx.os_name == "Linux":
        sc = ctx.which("systemctl")
        if not sc:
            rep.warn(name, "systemctl が無いので確認できない（受け取るには sshd が要る）")
            return
        for unit in ("sshd", "ssh", "sshd.socket", "ssh.socket"):  # Ubuntu などは socket で起動する
            rc, out = ctx.run([sc, "is-active", unit])
            if rc == 0 and (out or "").strip() == "active":
                rep.ok(name, f"{unit} が動いている")
                return
        rep.warn(name, "動いていない（このままでは受け取れない。送るだけなら要らない）",
                 "sudo systemctl enable --now sshd（Debian・Ubuntu は ssh。無ければ openssh-server を入れる）")
    elif ctx.os_name == "Darwin":
        # 「リモートログイン」の入り切りを確かめる systemsetup は root が要る。launchctl print で分かる範囲だけ見る
        lc = ctx.which("launchctl") or ("/bin/launchctl" if os.path.exists("/bin/launchctl") else None)
        rc = ctx.run([lc, "print", "system/com.openssh.sshd"])[0] if lc else None
        if rc == 0:
            rep.ok(name, "リモートログイン（com.openssh.sshd）が読み込まれている")
        else:
            rep.warn(name, "リモートログインが入っているか確認できない（受け取るには要る）",
                     "システム設定 → 一般 → 共有 → リモートログインを入れる（SETUP.md の「端末をまたぐ連絡」）")
    else:
        rep.skip(name, f"{ctx.os_name} では調べない")


def check_relay(ctx, rep):
    from config import config_path, load_relay_config
    if not uses_relay(config_path(ctx.env)):
        return  # relay を使っていない（行を出さない）
    import relay as R
    try:
        conf = load_relay_config(ctx.env)
    except ValueError:
        return  # 「設定: relay」の行で NG にする
    renv = dict(ctx.env, HOME=str(ctx.home))
    check_sshd(ctx, rep)
    key = R.key_path(renv)
    if not key.exists():
        if conf["peers"]:
            rep.ng("relay: 鍵", f"無い（{key}。送れない）", "claude-relay pair")
        else:
            rep.warn("relay: 鍵", f"無い（{key}。受け取るだけなら要らない）", "送るなら claude-relay pair")
    elif key.stat().st_mode & 0o077:
        rep.ng("relay: 鍵", f"ほかの人が読める（{key}）", f"chmod 600 {key}")
    else:
        rep.ok("relay: 鍵", str(key))
    kh = R.read_text_or_empty(R.known_hosts_path(renv))
    no_hk = [n for n, p in conf["peers"].items() if not R.kh_lines(kh, R.host_marker(p["host"], p["port"]))]
    if not conf["peers"]:
        rep.warn("relay: 送る相手", "relay.peers に誰もいない（送れない）", "相手の claude-relay pair の 1 行を claude-relay trust で")
    elif no_hk:
        rep.ng("relay: 送る相手", f"host key が無い: {', '.join(no_hk)}（送れない）",
               "相手の sshd が動いてから claude-relay trust をもう一度（host key を取る）")
    else:
        rep.ok("relay: 送る相手", f"{len(conf['peers'])} 人（{', '.join(sorted(conf['peers']))}）")
    ak = R.authorized_keys_path(renv)
    text = R.read_text_or_empty(ak)
    names = R.ak_names(text)
    if not names:
        rep.warn("relay: 受け取りの登録", f"{ak} に claude-relay の行が無い（誰からも受け取らない）",
                 "相手の claude-relay pair の 1 行を claude-relay trust で")
    else:
        bad = []
        for line in text.splitlines():
            if R.ak_is_ours(line):
                prog = (R.forced_command(line) or [None])[0]
                if not prog or not (os.path.isfile(prog) and os.access(prog, os.X_OK)):
                    bad.append(line.strip().split()[-1])
        problem = R.ssh_dir_problem(renv)
        if bad:
            rep.ng("relay: 受け取りの登録", f"強制コマンドの claude-relay が見つからない: {', '.join(bad)}",
                   "リポジトリを動かしたなら claude-relay trust をもう一度（同じ名前の行を置き換える）")
        elif problem:
            rep.ng("relay: 受け取りの登録", problem, "権限を直す")
        else:
            rep.ok("relay: 受け取りの登録", f"{len(names)} 人（{', '.join(names)}）。受け取りの役割: {', '.join(conf['receivers'])}"
                   + ("" if conf["enabled"] else "。ただし relay.enabled が false で、受け取りを止めている"))
    # local と自分の relay.name は同じ端末への宛先（send は ssh を通さず、recv はその名前の送り元を断る）。
    # 0.7.7 までの trust で登録した同じ名前の相手は、送っても受け取っても相手に届かない
    clash = sorted(n for n in set(conf["peers"]) | set(names) if R.reserved_name(n, conf))
    if clash:
        rep.warn("relay: 予約した名前", f"相手の名前 {', '.join(clash)} は同じ端末への宛先と同じ（その相手とは送れない・受け取れない）",
                 f"claude-relay untrust {clash[0]} し、相手に pair --name で別の名前を作り直してもらって trust をもう一度")
    import merge_hooks as M
    try:
        data = M.load(ctx.settings)
    except M.Broken:
        return  # settings.json の行で NG にする
    state, missing = M.status(data)["relay"]
    if state == "all":
        rep.ok("hook: claude-relay", "入っている")
    elif state == "some" and missing == ["SessionStart"]:
        # 0.7.0 で入れたまま。渡すのと起こすのは UserPromptSubmit・Stop で足りる（始まったばかりのセッションを起こせないだけ）
        rep.warn("hook: claude-relay", "SessionStart が無い（始まってまだ 1 ターンもしていないセッションは起こせない）",
                 "tools/install.sh --hooks=relay")
    elif state == "some":
        rep.ng("hook: claude-relay", f"一部だけ（無い: {', '.join(missing)}）", "tools/install.sh --hooks=relay")
    else:
        rep.warn("hook: claude-relay", "入っていない（届いたものがセッションに渡らない）", "tools/install.sh --hooks=relay")


# ---- model_policy（離席中のサブエージェントのモデルの切り替え） ----------------------------------

def check_model_policy(ctx, rep):
    """有効か、hook（claude-presence の PreToolUse と、人の入力を記録する claude-state の UserPromptSubmit）が入っているか。"""
    from config import load_model_policy
    import merge_hooks as M
    name = "モデルの切り替え"
    try:
        pol = load_model_policy(ctx.env)
    except ValueError:
        return  # 「設定: model_policy」の行で NG にする
    try:
        data = M.load(ctx.settings)
    except M.Broken:
        return  # settings.json の行で NG にする
    st = M.status(data)
    hook = st["model"][0]
    lost = hook_programs_missing(ctx, M, data, "model") if hook != "none" else []
    if not pol["enabled"]:
        rep.ok(name, "無効（model_policy.enabled が false）" + ("。hook は入っているが何もしない" if hook != "none" else ""))
        return
    from presence import policy_action
    if policy_action(pol) == "advise":
        what = f"知らせるだけ（{pol['away_minutes']:g} 分だれも打たなければ、{pol['away_model']} でない実装のサブエージェントに推奨を知らせる）"
    else:
        what = f"有効（{pol['away_minutes']:g} 分だれも打たなければ、実装のサブエージェントを {pol['away_model']} に）"
    if hook == "none":
        rep.ng(name, f"{what}。だが hook が入っていない（働かない）", "tools/install.sh --hooks=model")
    elif lost:
        rep.ng(name, f"{what}。だが hook のツールが見つからない: {', '.join(lost)}", "tools/install.sh --links")
    elif "UserPromptSubmit" in st["state"][1]:
        rep.ng(name, f"{what}。だが claude-state の UserPromptSubmit の hook が無い（人が打った時刻を記録できず、働かない）",
               "tools/install.sh --hooks=state")
    else:
        rep.ok(name, f"{what}。hook も入っている")


# ---- ディスクの見張り（claude-state watch の disk_watch） --------------------------------------------

def check_disk(ctx, rep):
    """各 path の容量と inode の使用率と、閾値を超えているか（statvfs を読むだけ。直下は数えない）。"""
    from config import load_disk_watch_config
    from diskwatch import KIND_LABEL, status_rows
    try:
        dc = load_disk_watch_config(ctx.env)
    except ValueError:
        return  # 「設定: disk_watch」の行で NG にする
    if not dc["enabled"]:
        rep.skip("ディスク", "見張らない（disk_watch.enabled が false）")
        return
    to = dc["notify_role"] or "デスクトップの通知だけ"
    by_path = {}
    for path, kind, used, total, pct, over in status_rows(ctx.env, dc, ctx.statvfs):
        by_path.setdefault(path, []).append((kind, used, total, pct, over))
    for path, items in by_path.items():
        name = f"ディスク: {path}"
        if items[0][0] is None:
            rep.skip(name, "無い（飛ばす）")
            continue
        parts, worst = [], None
        for kind, used, total, pct, over in items:
            parts.append(f"{KIND_LABEL[kind]} {pct:.0f}%" + (f"（{over:g}% を超えている）" if over is not None else ""))
            if over is not None:
                worst = over if worst is None else max(worst, over)
        if not any(k == "inodes" for k, *_ in items):
            parts.append("inode は数を持たないので見ない")
        detail = "・".join(parts) + f"。閾値 {', '.join(f'{t:g}' for t in dc['thresholds'])}%、知らせる先: {to}"
        if worst is None:
            rep.ok(name, detail)
        else:
            rep.warn(name, detail, f"{path} の中の要らないもの（テストの一時フォルダの残りなど）を確認して消す")


# ---- 許可の待ちの知らせ（claude-state watch の permission_watch） --------------------------------------

def state_watch_running(ctx):
    """常駐の claude-state watch のサービスが動いているか（True / False / 分からなければ None）。macOS は launchd に
    読み込まれているか（動いているかまでは見ない）。"""
    if ctx.os_name == "Darwin":
        lc = ctx.which("launchctl") or ("/bin/launchctl" if os.path.exists("/bin/launchctl") else None)
        if not lc:
            return None
        rc, _out = ctx.run([lc, "print", f"gui/{os.getuid()}/claude-kitty.state-watch"])
        return rc == 0
    sc = ctx.which("systemctl")
    if ctx.os_name != "Linux" or not sc:
        return None
    rc, out = ctx.run([sc, "--user", "is-active", "claude-state-watch.service"])
    if rc is None:
        return None
    return (out or "").strip() == "active"


def check_permission_watch(ctx, rep):
    """有効なときだけ: 知らせの届け先（統括の名前・relay.receivers にいるか）と、watch が動いているか。"""
    from config import load_permission_watch_config, load_relay_config, load_waits_config
    try:
        pc = load_permission_watch_config(ctx.env)
    except ValueError:
        return  # 「設定: permission_watch」の行で NG にする
    if not pc["enabled"]:
        return  # 既定は切。切のときは行を出さない（使わない人の doctor を増やさない）
    name = "許可の待ちの知らせ"
    try:
        master = load_waits_config(ctx.env)["master_role"]
        rconf = load_relay_config(ctx.env)
    except ValueError as e:
        rep.ng(name, f"統括か relay の設定が読めない（知らせない）: {e}", "設定の waits・relay を直す（docs/config.md）")
        return
    running = state_watch_running(ctx)
    detail = (f"{pc['minutes']:g} 分続いた許可の待ちを統括 {master} に知らせる"
              + ("" if running is None else ("。watch のサービスは動いている" if running else "。watch のサービスが動いていない")))
    if not rconf["enabled"] or master not in rconf["receivers"]:
        why = "relay.enabled が false" if not rconf["enabled"] else f"統括 {master} が relay.receivers に無い"
        rep.ng(name, f"{detail}。{why}（知らせを受信箱に置けない）",
               f"設定の relay.receivers に {master} を足す（waits.master_role で統括を変えられる）")
    elif running is False:
        rep.ng(name, detail, "claude-state watch を起動する（systemctl --user restart claude-state-watch.service など。"
               "サービスを使わずに手で動かしているなら、この行は気にしなくてよい）")
    else:
        rep.ok(name, detail + "（設定を変えたら watch を起動し直す）")


# ---- 待ちの台帳（claude-waits） ------------------------------------------------------------------

def check_waits(ctx, rep):
    """台帳の数と、知らせの届け先（統括が relay.receivers にいるか）・届け残り・読めない記録。台帳は読むだけ
    （持ち主がいるかを見るときに、relay の起こすための記録のうち、もう届かないもの（claude が終わった）は relay と同じく消す）。"""
    from config import load_relay_config, load_waits_config
    import waits as W
    try:
        conf = load_waits_config(ctx.env)
        rconf = load_relay_config(ctx.env)
    except ValueError:
        return  # 「設定: waits」「設定: relay」の行で NG にする
    recs, bad = W.all_records(ctx.env)
    name = "待ちの台帳"
    if not recs and not bad:
        rep.ok(name, f"空（{W.ledger_dir(ctx.env)}。claude-waits add で登録する。docs/waits.md）")
        return
    act = [r for r in recs if r["status"] == "active"]
    roles = sorted({r["role"] for r in act})
    detail = (f"登録中 {len(act)} 件" + (f"（役割 {', '.join(roles)}）" if roles else "")
              + f"、済み・期限切れ {len(recs) - len(act)} 件" + ("" if conf["enabled"] else "。ただし waits.enabled が false で調べない"))
    if bad:
        rep.warn(name, f"{detail}。読めない記録 {len(bad)} 件: {', '.join(bad[:3])}",
                 f"{W.ledger_dir(ctx.env)} の中を直すか消す（claude-waits は飛ばして続ける）")
    else:
        rep.ok(name, detail)
    master = conf["master_role"]
    if master not in rconf["receivers"] or not rconf["enabled"]:
        why = "relay.enabled が false" if not rconf["enabled"] else f"統括 {master} が relay.receivers に無い"
        rep.ng("待ちの台帳: 届け先", f"{why}（期限切れ・不在の知らせを受信箱に置けない）",
               f"設定の relay.receivers に {master} を足す（waits.master_role で統括を変えられる）")
    # 持ち主の役割が受け取りの役割でも、relay の起こすための記録が無ければ受信箱が渡らない（hook が無い疑い）
    for role in roles:
        if role in rconf["receivers"] and W.role_alive(ctx.env, role) == "state":
            rep.warn(f"待ちの台帳: {role}", "セッションは動いているが relay の起こすための記録が無い（relay の hook が無い疑い。"
                     "知らせは統括へ回る）", "その役割の置き場に tools/install.sh --hooks=relay")
    check_waits_path(ctx, rep, conf, act)
    stuck = [r for r in recs if r.get("outbox")]
    if stuck:
        r = stuck[0]
        rep.warn("待ちの台帳: 届け残り", f"{len(stuck)} 件（{r['key']}: {W.one_line(r.get('last_error') or '?', 120)}）",
                 "claude-waits check で届け直す。受け取りの役割は relay.receivers と relay の hook（tools/install.sh --hooks=relay）")


ROSTER_STALE_SECONDS = 3600  # 名簿の自動の保存は 5 分ごと。これより古ければ止まっている疑い


def check_roster_leads(ctx, rep, now=None):
    """view.leads（タブごとの統括）を使う端末だけ 1 行: 名簿の leads（役割 → そのタブの統括。待ちと許可の待ちの
    知らせの回し先）が書かれているか。名簿が無い・欄が無い・古いと、知らせは waits.master_role へ回る。"""
    import time
    from config import load_view_config
    import roster as R
    try:
        leads = load_view_config(ctx.env).get("leads") or []
    except ValueError:
        return  # 「設定」の行で NG にする
    if not leads:
        return  # 統括 1 つの端末には行を出さない
    name = "名簿の統括の対応"
    path = R.roster_path(ctx.env)
    try:
        data = json.loads(Path(path).read_text()) if path else None
    except (OSError, ValueError):
        data = None
    fix = "claude-roster の自動の保存（claude-roster-save.timer。docs/roster.md）を入れるか、claude-roster save"
    if not isinstance(data, dict):
        rep.warn(name, f"view.leads があるが名簿が無い・読めない（{path}）。待ちの知らせは waits.master_role へ回る", fix)
        return
    if "leads" not in data:
        rep.warn(name, "view.leads があるが名簿に leads が無い（書いた claude-roster が古い）。待ちの知らせは waits.master_role へ回る",
                 "claude-roster save（新しい版で書き直す。自動の保存のサービスも新しい版を指しているか見る）")
        return
    n = len(R.clean_leads(data.get("leads")))
    saved = data.get("saved_at")
    age = ((time.time() if now is None else now) - saved) if isinstance(saved, (int, float)) else None
    if age is None or age > ROSTER_STALE_SECONDS:
        when = "保存の時刻が無い" if age is None else f"{age / 3600:.0f} 時間前の保存"
        rep.warn(name, f"名簿の leads が古い（{when}、{n} 役割）。タブを移した役割の知らせは前の統括へ回る", fix)
        return
    rep.ok(name, f"{n} 役割（{age / 60:.0f} 分前の保存。不在・期限切れ・許可の待ちの知らせはその役割のいたタブの統括へ）")


def daemon_path(ctx):
    """常駐 claude-waits run が動く PATH（読めなければ None）。Linux は systemd の user manager の環境、macOS は
    入っている plist の EnvironmentVariables（無ければ launchctl getenv PATH）。"""
    if ctx.os_name == "Darwin":
        import plistlib
        agent_dir = Path(ctx.env.get("CLAUDE_KITTY_LAUNCH_AGENTS") or ctx.home / "Library" / "LaunchAgents")
        try:
            with open(agent_dir / "claude-kitty.waits.plist", "rb") as f:
                v = (plistlib.load(f).get("EnvironmentVariables") or {}).get("PATH")
            if isinstance(v, str) and v:
                return v
        except (OSError, ValueError, plistlib.InvalidFileException):
            pass
        lc = ctx.which("launchctl")
        if not lc:
            return None
        rc, out = ctx.run([lc, "getenv", "PATH"])
        return (out or "").strip() or None if rc == 0 else None
    sc = ctx.which("systemctl")
    if not sc:
        return None
    # ユニットに書いた Environment=PATH=…（systemctl --user edit で足したもの）が user manager の環境より先に効く
    rc, out = ctx.run([sc, "--user", "show", "claude-waits.service", "-p", "Environment", "--value"])
    if rc == 0:
        import shlex
        try:
            words = shlex.split(out or "")
        except ValueError:
            words = []
        for w in words:
            if w.startswith("PATH="):
                return w[5:]
    rc, out = ctx.run([sc, "--user", "show-environment"])
    if rc != 0:
        return None
    for line in (out or "").splitlines():
        if line.startswith("PATH="):
            return line[5:]
    return None


def check_waits_path(ctx, rep, conf, act):
    """使う待ちがあるときだけ: 常駐の PATH に gh（--gh-pr）と waits.claude の先頭（--prompt-file）があるか。"""
    import shutil
    need = []
    if any(r["kind"] == "gh_pr" for r in act):
        need.append("gh")
    if any((r.get("action") or {}).get("kind") == "prompt" for r in act):
        need.append(conf["claude"][0])
    if not need:
        return
    path = daemon_path(ctx)
    name = "待ちの台帳: 常駐の PATH"
    if path is None:
        rep.skip(name, "常駐の PATH を読めない（systemd / launchd が無い・入っていない）")
        return
    missing = [n for n in need if not ((os.path.isabs(n) and os.access(n, os.X_OK)) or (not os.path.isabs(n) and shutil.which(n, path=path)))]
    if not missing:
        rep.ok(name, f"{', '.join(need)} が見つかる")
        return
    if ctx.os_name == "Darwin":
        fix = "plist の PATH は tools/install.sh --launchd が作る（~/.local/bin・Homebrew・システム）。ほかの場所なら waits.claude に絶対パスを書く"
    else:
        fix = ("systemctl --user import-environment PATH && systemctl --user restart claude-waits"
               "（または systemctl --user edit claude-waits で Environment=PATH=…。waits.claude に絶対パスでもよい）")
    rep.warn(name, f"常駐の PATH に {', '.join(missing)} が無い（使う待ちが失敗する）: {path}", fix)


def check_bg_shells(ctx, rep):
    """各セッション（claude の pid）の子の背景のシェルのうち、2 時間を超えて続いているものを 1 行ずつ（読むだけ）。

    終わらない待ちのループ（until ! pgrep -f … など）が残ると、セッションの status が "shell" のままになり、
    claude-roster restart が断る。止めるかは人か担当が決める（ここでは止めない）。"""
    import active
    import bgshell
    dirs = []
    for d in (ctx.env.get("CLAUDE_CONFIG_DIR"), str(ctx.home / ".claude")):
        if d and d not in dirs:
            dirs.append(d)
    sessions = active.live_sessions([Path(d) / "sessions" for d in dirs])
    if not sessions:
        rep.skip("背景のシェル", "動いているセッションが無い")
        return
    sys_ = ctx.procs or bgshell.Sys
    kids = bgshell.child_map(sys_)
    found = 0
    for s in sessions:
        who = s.get("name") or str(s.get("sessionId", ""))[:8]
        for t in bgshell.long_shells(s["pid"], sys_=sys_, kids=kids):
            found += 1
            rep.warn(f"背景のシェル: {who}（claude pid {s['pid']}）", bgshell.brief(*t),
                     f"要らない待ちなら kill {t[0]}（終わらない待ちは claude-waitfor に書き換える）")
    if not found:
        rep.ok("背景のシェル", f"{bgshell.LONG_SECONDS // 3600} 時間を超えて続くものは無い（セッション {len(sessions)} 件）")


# ---- Claude Code の背景セッション（agent view） ------------------------------------------------

AGENT_VIEW_ENV = "CLAUDE_CODE_DISABLE_AGENT_VIEW"


def env_truthy(v):
    """環境変数の値が「入」か。1 と true（大文字小文字は問わない）だけ: Claude Code がほかに何を真とみなすかを
    確認できていないので、切ってあると言い過ぎない側に倒す。"""
    return isinstance(v, str) and v.strip().lower() in ("1", "true")


def check_agent_view(ctx, rep):
    """Claude Code の背景セッション（agent view）が切ってあるかと、いま背景で動いている会話（読むだけ）。

    背景に移った会話（入力欄が空のときの ← や /bg）は Claude Code の常駐のサービスの中で動き、hook に
    KITTY_WINDOW_ID が渡らない。claude-state はその知らせを kitty の外として捨てるので、その会話だけペインの色・
    待受中・ステータス行の sub: N・claude-show が働かない。機能が有効なのは Claude Code の初期設定で壊れては
    いないので、NG にせず注意（推奨）にする。読むのはユーザーの settings.json（disableAgentView と env の欄）と
    doctor の環境変数だけ（プロジェクトの設定・settings.local.json・管理者の設定は読まない）。"""
    import active
    import merge_hooks as M
    from parked import parked_bg_record
    from roster import JOB_RE
    name = "背景セッション（agent view）"
    try:
        data = M.load(ctx.settings)
    except M.Broken:
        data = None  # settings.json の行で NG にする
    sets = data if isinstance(data, dict) else {}
    senv = sets.get("env") if isinstance(sets.get("env"), dict) else {}
    off = ([f"{ctx.settings.name} の disableAgentView"] if sets.get("disableAgentView") is True else []) \
        + ([f"{ctx.settings.name} の env の {AGENT_VIEW_ENV}"] if env_truthy(senv.get(AGENT_VIEW_ENV)) else []) \
        + ([f"環境変数 {AGENT_VIEW_ENV}"] if env_truthy(ctx.env.get(AGENT_VIEW_ENV)) else [])
    why = ("背景に移した会話（入力欄が空のときの ← や /bg）は kitty のペインを離れ、その会話だけペインの色・待受中・"
           "ステータス行の sub: N・claude-show が働かない")
    unread = "（プロジェクトの設定・settings.local.json・管理者の設定は読んでいない）"
    fix = f'claude-kitty と一緒に使うなら {ctx.settings} に "disableAgentView": true（または環境変数 {AGENT_VIEW_ENV}=1）'
    if off:
        rep.ok(name, f"切ってある（{'、'.join(off)}）")
    elif data is None:
        rep.skip(name, "settings.json が読めないので確認できない")
    elif sets.get("leftArrowOpensAgents") is False:
        rep.warn(name, f"ユーザーの設定では ← は切ってある（leftArrowOpensAgents: false）が、/bg は残る{unread}。{why}", fix)
    else:
        rep.warn(name, f"ユーザーの設定では有効（Claude Code の初期設定）{unread}。{why}",
                 fix + '。← だけ止めるなら "leftArrowOpensAgents": false')

    dirs = []
    for d in (ctx.env.get("CLAUDE_CONFIG_DIR"), str(ctx.home / ".claude")):
        if d and d not in dirs:
            dirs.append(d)
    seen, live = set(), []
    for s in active.live_sessions([Path(d) / "sessions" for d in dirs], unique=False):
        key = (s.get("pid"), s.get("sessionId"), s.get("kind"))
        if key not in seen:  # 同じ置き場を別の書き方で 2 度読んだとき
            seen.add(key)
            live.append(s)
    # 前面と背景の組は lib/parked.py の規則（jobId と parkedJobId）だけで引く。name は根拠にしない
    front_of = {}
    for f in live:
        bg = parked_bg_record(live, f)
        if bg is not None:
            front_of[id(bg)] = f
    for s in live:
        if s.get("kind") != "bg":
            continue
        sid = s["sessionId"]
        nm = s.get("name") if isinstance(s.get("name"), str) and s.get("name") else None
        who = nm or sid[:8]
        detail = f"sessionId {sid[:8]}（pid {s['pid']}）が背景で動いている（kitty のペインの外）"
        f = front_of.get(id(s))
        job = s.get("jobId")
        # コマンドの文に入れる前に、claude-roster が claude stop に渡すのと同じ規則で確認する
        stop = f"claude stop {job}" if isinstance(job, str) and JOB_RE.fullmatch(job) else "claude stop <claude agents で出る ID>"
        if f is None:
            fix = f"{stop} で止めてから、開きたいペインで claude --resume {sid}"
        else:
            detail += (f"。kitty の側（claude-wait・claude-roster）が覚えているのは、ペインの前面の ID {f['sessionId'][:8]}"
                       f"（pid {f['pid']}）で、背景で進んでいる会話の ID と違う（そのまま起動し直すと古い会話に戻る）")
            fix = ("claude-wait の下のペインなら: claude-roster restart <そのペインの役割> --allow-bg（背景と前面を止めて、"
                   f"続きの会話を開き直す）／それ以外: {stop} → 一覧の画面で残る前面も終わらせる → そのペインで claude --resume {sid}")
        rep.warn(f"背景セッション: {who}", detail, fix)


# ---- 後から数える記録（lib/eventlog.py） ------------------------------------------------

def check_records(ctx, rep):
    """hook が書く記録の置き場と、ファイルごとの大きさ（読むだけ。無いファイルは「まだ無い」）。"""
    import eventlog
    r = eventlog.root(ctx.env)
    name = "記録（後から数える）"
    if r is None:
        rep.skip(name, "HOME も XDG_STATE_HOME も無いので書かない")
        return
    parts, bad = [], []
    for kind, (sub, fname) in eventlog.FILES.items():
        p = r / sub / fname
        if p.is_file():
            size = p.stat().st_size
            parts.append(f"{sub}/{fname} " + (f"{size // 1024} KB" if size >= 1024 else f"{size} B"))
        elif p.exists() or (p.parent.exists() and not p.parent.is_dir()):
            bad.append(f"{sub}/{fname}")
        else:
            parts.append(f"{sub}/{fname} まだ無い")
    unwritable = [d for d in (r, r / "guard", r / "state") if d.is_dir() and not os.access(d, os.W_OK | os.X_OK)]
    if r.exists() and not r.is_dir():
        bad.append(str(r))
    detail = f"{r}: " + "・".join(parts) + "（docs/records.md）"
    if bad or unwritable:
        rep.warn(name, detail + "。書けない: " + ", ".join(bad + [str(d) for d in unwritable]),
                 "その場所のファイルかフォルダを退けるか、書けるようにする（hook は書けなくても黙って続ける）")
    else:
        rep.ok(name, detail)


CHECKS = [check_kitty, check_kitty_conf, check_runtimes, check_links, check_hooks, check_statusline, check_systemd, check_config, check_desktop,
          check_relay, check_model_policy, check_waits, check_roster_leads, check_disk, check_permission_watch, check_bg_shells, check_agent_view, check_records]
MARK = {"ok": "OK  ", "ng": "NG  ", "warn": "注意", "skip": "--  "}


def run_checks(ctx):
    rep = Report()
    for c in CHECKS:
        try:
            c(ctx, rep)
        except Exception as e:  # noqa: BLE001  1 つの確認が落ちても残りは出す
            rep.ng(c.__name__.replace("check_", ""), f"調べる途中で失敗した: {type(e).__name__}: {e}",
                   "claude-kitty の不具合かもしれない（CONTRIBUTING.md の issue へ）")
    return rep


def main(argv=None, ctx=None, out=None):
    argv = sys.argv[1:] if argv is None else argv
    out = out or sys.stdout
    if argv not in ([], ["--json"]):
        print("usage: claude-kitty doctor [--json]", file=sys.stderr)
        return 2
    rep = run_checks(ctx or Ctx())
    if argv == ["--json"]:
        print(json.dumps({"ok": rep.problems == 0, "problems": rep.problems, "warnings": rep.warnings,
                          "checks": rep.items}, ensure_ascii=False, indent=1), file=out)
    else:
        for i in rep.items:
            line = f"{MARK[i['status']]} {i['name']}: {i['detail']}"
            if i["fix"] and i["status"] in ("ng", "warn"):
                line += f"  → {i['fix']}"
            print(line, file=out)
        print(f"\n問題 {rep.problems} 件、注意 {rep.warnings} 件" + ("" if rep.problems else "（主なツールは動く）"), file=out)
    return 1 if rep.problems else 0


if __name__ == "__main__":
    sys.exit(main())
