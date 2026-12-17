"""claude-show の文書の一覧: 見せた HTML を、プロジェクト（kitty のタブの統括）ごとに写しと記録として残す。

置き場（docs_root）は Chrome が file:// で読める場所（lib/browser.py の docs_root）:
  <docs_root>/<project>/records.jsonl          1 行 1 件の記録（追記だけ）
  <docs_root>/<project>/<snapshot>/<元の名前>   写し（同じフォルダの中の相対参照の資源も同じ位置に）
  <docs_root>/<project>/index.html             一覧（記録のたびと --docs のたびに作り直す）
写しは時間では消さない（元のファイルが消えても一覧から開けるように）。要らなければ人がフォルダを消す。

<project> は、そのペインのいるタブの統括の役割（view.left、いなければ view.leads のうちタブにいる最初のもの）。
タブに統括がいなければ（standby など）view.left に倒す。claude-view の作業用のタブ（並べ替えの途中で一時的に
いるだけ）では、どのプロジェクトか決められないので記録しない。

置き場は env の CLAUDE_SHOW_DOCS_DIR で差し替えられる（試験用の口。あれば Chrome の種類によらずそこを使い、
Chrome を探さない。Chrome から見えない場所を指すと、一覧のリンクが開けないことがある）。
HOME も XDG_DATA_HOME も無い env では何も書かない（偽の環境の試験が本物の置き場に書かないように）。
外のもの（時計・kitten の ls・Chrome の判定）は引数で差し替えられる。
"""
import datetime
import hashlib
import json
import os
import re
import shutil
import subprocess
import uuid
from html.parser import HTMLParser
from pathlib import Path

from browser import docs_root as browser_docs_root, find_browser
from config import load_browser_config, load_view_config
from core import sanitize
from sandboxfs import COPY_LIMIT, copy_tree
from state import find_window, strip_mark
from view import WORK_TAB, tab_lead

RECORDS = "records.jsonl"
INDEX = "index.html"
CAP_BYTES = 1024 ** 3   # 1 プロジェクトの写しの合計がこれを超えたら知らせる（消しはしない。設定は増やさない）
TITLE_MAX = 120
SUMMARY_MAX = 200
SNAP_RE = re.compile(r"^[0-9]{8}-[0-9]{6}-[0-9a-f]{12}$")  # 一覧の JS に渡すので英数字と - だけ
SHOWN = ("shown", "refused", "failed", "record-only")
LEFT_FALLBACK = "view.left（タブに統括がいない）"


class Skip(Exception):
    """記録しない（kitty の外・置き場が決まらない・作業用のタブなど）。理由は str(e)。"""


# ---------- 置き場 ----------
def _flatpak_has(app):
    try:
        return subprocess.run(["flatpak", "info", app], stdin=subprocess.DEVNULL, capture_output=True,
                              timeout=5).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _find(conf, env, home):
    """claude-browser と同じ決め方で Chrome を探す（find_browser）。"""
    return find_browser(conf, env, home, lambda n: shutil.which(n, path=env.get("PATH")),
                        os.path.exists, _flatpak_has, os.uname().sysname)


def resolve_root(env, find=None, os_name=None):
    """文書の置き場。HOME も XDG_DATA_HOME も無ければ Skip。設定の誤りも Skip（別の置き場に黙って書かない）。"""
    if env.get("CLAUDE_SHOW_DOCS_DIR"):
        return Path(os.path.expanduser(env["CLAUDE_SHOW_DOCS_DIR"]))
    if not env.get("HOME") and not env.get("XDG_DATA_HOME"):
        raise Skip("HOME も XDG_DATA_HOME も無いので、文書の置き場を決められない")
    home = Path(env["HOME"]) if env.get("HOME") else None
    os_name = os_name or os.uname().sysname
    try:
        conf = load_browser_config(env)
    except ValueError as e:
        raise Skip(str(e))
    sandbox = None
    if conf.get("enabled", True) and home is not None:  # browser.enabled: false は OS の既定のアプリで開くので「それ以外」
        sandbox = (find or _find)(conf, env, home).get("sandbox")
    root = browser_docs_root(sandbox, env, home, os_name)
    if root is None:
        raise Skip("HOME が無いので、文書の置き場を決められない")
    return root


# ---------- プロジェクト ----------
def resolve_project(ls, wid, view):
    """{"project", "project_from", "role"}。決められなければ Skip。view は load_view_config の結果。"""
    hit = find_window(ls or [], int(wid))
    if hit is None:
        raise Skip(f"自分のペイン (id {wid}) が kitty に見つからない")
    _osw, tab, w = hit
    if strip_mark(tab.get("title")) == WORK_TAB:
        raise Skip(f"作業用のタブ（{WORK_TAB}）にいる間は、どのプロジェクトか決められないので記録しない")
    role = (w.get("user_vars") or {}).get("role") or None
    lead = tab_lead(tab, view["left"], view.get("leads"))
    src = "tab"
    if lead is None:  # standby など、統括のいないタブ: そこへ下げたのは view.left のタブから
        lead, src = view["left"], LEFT_FALLBACK
    try:
        project = sanitize(lead)
    except ValueError as e:
        raise Skip(str(e))
    return {"project": project, "project_from": src, "role": role}


def project_of_env(env, ls_fn=None):
    """env（KITTY_WINDOW_ID・KITTY_LISTEN_ON）から自分のプロジェクト。kitten の ls を 1 回だけ呼ぶ。"""
    wid, sock = env.get("KITTY_WINDOW_ID"), env.get("KITTY_LISTEN_ON")
    if not wid or not sock or not wid.isdigit():
        raise Skip("kitty の外なので、どのプロジェクトか決められない")
    try:
        view = load_view_config(env)
    except ValueError as e:
        raise Skip(str(e))
    if ls_fn is None:
        from config import kitten_path
        from kstate import Kitten
        ls_fn = Kitten(kitten_path(env), sock, 5.0).ls
    ls = ls_fn()
    if ls is None:
        raise Skip("kitten @ ls に失敗した")
    return resolve_project(ls, wid, view)


# ---------- 題 ----------
class _Title(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.title, self.h1, self._in = None, None, None

    def handle_starttag(self, tag, attrs):
        if tag == "title" and self.title is None:
            self._in, self._buf = "title", []
        elif tag == "h1" and self.h1 is None and self._in is None:
            self._in, self._buf = "h1", []

    def handle_endtag(self, tag):
        if tag == self._in:
            setattr(self, self._in, "".join(self._buf))
            self._in = None

    def handle_data(self, data):
        if self._in:
            self._buf.append(data)


def _clean(text, limit):
    return " ".join((text or "").split())[:limit]


def title_of(text, fallback):
    """<title>、無ければ最初の <h1>、無ければ fallback（ファイル名）。空白をまとめて TITLE_MAX 字まで。"""
    p = _Title()
    try:
        p.feed(text)
        p.close()
    except Exception:  # 壊れた HTML でも、拾えた分だけ使う  # noqa: BLE001
        pass
    if p._in:  # 閉じていない <title>・<h1> も、そこまでの文字を使う
        setattr(p, p._in, "".join(p._buf))
    for t in (p.title, p.h1, fallback):
        t = _clean(t, TITLE_MAX)
        if t:
            return t
    return _clean(fallback, TITLE_MAX)


def clean_summary(text):
    """--summary: 改行を空白にして SUMMARY_MAX 字で切る。空なら None。"""
    s = _clean(text, SUMMARY_MAX) if text is not None else ""
    return s or None


# ---------- 写し ----------
def _secure(path):
    """写しは手元の文書の中身なので、自分だけが読めるようにする（フォルダ 0700・ファイル 0600）。"""
    for dirpath, dirnames, filenames in os.walk(path):
        os.chmod(dirpath, 0o700)
        for f in filenames:
            os.chmod(os.path.join(dirpath, f), 0o600)


def _tree_sha(dest_dir, main_name):
    """HTML の中身 + 写した資源の相対パスと中身の sha256（同じ中身なら同じ値）。"""
    h = hashlib.sha256()
    h.update((Path(dest_dir) / main_name).read_bytes())
    rels = []
    for dirpath, _d, filenames in os.walk(dest_dir):
        for f in filenames:
            rel = os.path.relpath(os.path.join(dirpath, f), dest_dir)
            if rel != main_name:
                rels.append(rel)
    for rel in sorted(rels):
        h.update(b"\0" + rel.encode() + b"\0")
        h.update((Path(dest_dir) / rel).read_bytes())
    return h.hexdigest()[:12]


def tree_bytes(path):
    total = 0
    for dirpath, _d, filenames in os.walk(path):
        for f in filenames:
            try:
                total += os.path.getsize(os.path.join(dirpath, f))
            except OSError:
                pass
    return total


def ensure_dir(path):
    Path(path).mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)


def snapshot(src, project_dir, now, limit=COPY_LIMIT, records=None):
    """src を project_dir/<YYYYMMDD-HHMMSS>-<sha12>/ に写す。中身が同じ写しが既にあれば、写し直さずそれを使う。

    {"snapshot", "file", "sha", "resources", "notes", "bytes", "new"}。"""
    project_dir = Path(project_dir)
    ensure_dir(project_dir)
    tmp = project_dir / f".tmp-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    try:
        dest, copied, notes = copy_tree(str(src), tmp, limit)
        sha = _tree_sha(tmp, dest.name)
        existing = next((e for e in sorted(project_dir.iterdir()) if SNAP_RE.match(e.name)
                         and e.name.endswith("-" + sha) and e.is_dir()), None)
        if existing is None:
            name = f"{now.strftime('%Y%m%d-%H%M%S')}-{sha}"
            _secure(tmp)
            try:
                os.rename(tmp, project_dir / name)
            except OSError:
                if not (project_dir / name).is_dir():
                    raise
                existing = project_dir / name  # 同じ中身を同時に写した別の呼び出しが先に置いた
            else:
                return {"snapshot": name, "file": f"{name}/{dest.name}", "sha": sha, "resources": copied,
                        "notes": notes, "bytes": tree_bytes(project_dir / name), "new": True}
        # 同じ中身: 前の記録の file を使う（元の名前が違っても中身は同じ）
        prev = next((r for r in reversed(records or []) if r.get("snapshot") == existing.name), None)
        file = prev["file"] if prev and prev.get("file") else f"{existing.name}/{dest.name}"
        if not (project_dir / file).is_file():
            file = f"{existing.name}/{dest.name}"
        return {"snapshot": existing.name, "file": file, "sha": sha, "resources": copied, "notes": notes,
                "bytes": tree_bytes(existing), "new": False}
    finally:
        if tmp.exists():
            shutil.rmtree(tmp, ignore_errors=True)


# ---------- 記録 ----------
def append_record(project_dir, rec):
    """records.jsonl に 1 行足す（O_APPEND。同時に書いても行は混ざらない）。"""
    line = (json.dumps(rec, ensure_ascii=False) + "\n").encode()
    fd = os.open(Path(project_dir) / RECORDS, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(fd, line)
    finally:
        os.close(fd)


def read_records(project_dir):
    """記録の一覧（古い順）。読めない行は飛ばす。"""
    try:
        text = (Path(project_dir) / RECORDS).read_text(errors="replace")
    except OSError:
        return []
    out = []
    for line in text.splitlines():
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if isinstance(r, dict) and isinstance(r.get("snapshot"), str):
            out.append(r)
    return out


def now_local():
    return datetime.datetime.now().astimezone()
