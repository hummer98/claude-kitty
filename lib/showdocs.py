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


def snapshot(src, project_dir, now, limit=None, records=None):
    """src を project_dir/<YYYYMMDD-HHMMSS>-<sha12>/ に写す。中身が同じ写しが既にあれば、写し直さずそれを使う。

    {"snapshot", "file", "sha", "resources", "notes", "bytes", "new"}。"""
    limit = COPY_LIMIT if limit is None else limit  # 呼ぶときに読む（試験で上限を小さくできるように）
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


# ---------- 一覧 ----------
def _at_key(r):
    try:
        return datetime.datetime.fromisoformat(r.get("at") or "").timestamp()
    except (TypeError, ValueError):
        return 0.0


def _when(at):
    try:
        return datetime.datetime.fromisoformat(at).strftime("%m/%d %H:%M")
    except (TypeError, ValueError):
        return str(at or "")


def _doc_path(project_dir, r):
    """写しのファイルの場所（名前の形が合わない・外を指す・無いなら None）。"""
    snap, file = r.get("snapshot"), r.get("file")
    if not SNAP_RE.match(snap or "") or not isinstance(file, str) or not file.startswith(snap + "/"):
        return None
    rest = file[len(snap) + 1:]
    if not rest or "/" in rest or rest in (".", ".."):
        return None
    p = Path(project_dir) / file
    return p if p.is_file() else None


def group_records(records):
    """写しごとにまとめた行（新しい順）。各行は最後の記録に count・mark を足したもの。"""
    by = {}
    for i, r in enumerate(records):
        by.setdefault(r.get("snapshot"), []).append((i, r))
    rows = []
    for snap, irs in by.items():
        # 時刻が同じ（同じ秒）なら、後から足した記録を新しいとみなす
        i, last = max(irs, key=lambda x: (_at_key(x[1]), x[0]))
        rs = [r for _i, r in irs]
        shown = {r.get("shown") for r in rs}
        # 1 回でも見せていれば印なし。断られた・失敗した回だけなら「見せていない」（テストプレイ中に断られた文書を
        # あとで拾えるように）、載せただけなら「載せるだけ」
        mark = None if "shown" in shown else ("見せていない" if shown & {"refused", "failed"} else "載せるだけ")
        rows.append((_at_key(last), i, dict(last, count=len(rs), mark=mark)))
    rows.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return [r for _k, _i, r in rows]


STYLE = """body{font-family:sans-serif;margin:1.5em;color:#222;background:#fafafa}
h1{font-size:1.3em}h1 small{color:#777;font-weight:normal}
table{border-collapse:collapse;width:100%}th,td{text-align:left;padding:.4em .6em;border-bottom:1px solid #ddd;
vertical-align:top}th{font-size:.85em;color:#666}td.when{white-space:nowrap;color:#555}
tr.read td{opacity:.55}tr.missing td{color:#999}
.mark{display:inline-block;font-size:.8em;padding:0 .4em;margin-right:.3em;border:1px solid #bbb;border-radius:3px;
color:#555}#unread{font-weight:bold}.warn{color:#a40}"""

SCRIPT = """(function () {
  var P = KEY_PREFIX;  // 既読の鍵: claude-docs:<project>:<snapshot>（Chrome が役割ごとなので既読も役割ごと）
  function get(s) { try { return localStorage.getItem(P + s); } catch (e) { return null; } }
  function count() {
    var n = 0;
    document.querySelectorAll("a[data-snap]").forEach(function (a) {
      var tr = a.closest("tr");
      if (get(a.getAttribute("data-snap"))) { tr.classList.add("read"); } else { tr.classList.remove("read"); n++; }
    });
    document.getElementById("unread").textContent = n ? "未読 " + n + " 件" : "未読は無い";
  }
  function mark(a) {
    try { localStorage.setItem(P + a.getAttribute("data-snap"), "1"); } catch (e) {}
    count();
  }
  document.querySelectorAll("a[data-snap]").forEach(function (a) {
    a.addEventListener("click", function () { mark(a); });
    a.addEventListener("auxclick", function () { mark(a); });
  });
  window.addEventListener("pageshow", count);  // 戻るで開き直したときも数え直す
  window.addEventListener("storage", count);
  count();
})();"""


def render_list(project, records, project_dir, warnings=()):
    """一覧の HTML。文字は全部 html.escape。JS に渡すのは snapshot の名前（英数字と -）とプロジェクト名だけ。"""
    from html import escape
    from urllib.parse import quote
    rows = group_records(records)
    out = ["<!DOCTYPE html>", '<html lang="ja"><head><meta charset="utf-8">',
           f"<title>文書の一覧: {escape(project)}</title><style>{STYLE}</style></head><body>",
           f"<h1>文書の一覧 <small>{escape(project)}</small></h1>"]
    for w in warnings:
        out.append(f'<p class="warn">{escape(w)}</p>')
    if not rows:
        out.append("<p>まだ文書が無い。claude-show で HTML を見せると（または --record-only で載せると）ここに載る。</p>")
    else:
        out.append('<p id="unread"></p><table><thead><tr><th>題</th><th>説明</th><th>出した役割</th><th>時刻</th>'
                   "<th>印</th></tr></thead><tbody>")
        for r in rows:
            doc = _doc_path(project_dir, r)
            marks = []
            if r.get("mark"):
                marks.append(r["mark"])
            if r.get("notes"):
                marks.append("資源の欠け")
            if doc is None:
                marks.append("写しが無い")
            title = escape(str(r.get("title") or r.get("file") or ""))
            if doc is not None:
                snap = r["snapshot"]
                cell = f'<a href="{escape(quote(r["file"]))}" data-snap="{snap}">{title}</a>'
                cls = "doc"
            else:
                cell, cls = f"<span>{title}</span>", "doc missing"
            when = escape(_when(r.get("at"))) + (f"（{r['count']} 回）" if r.get("count", 1) > 1 else "")
            mark_html = "".join(
                f'<span class="mark" title="{escape(" / ".join(r.get("notes") or []))}">{escape(m)}</span>'
                if m == "資源の欠け" else f'<span class="mark">{escape(m)}</span>' for m in marks)
            out.append(f'<tr class="{cls}"><td>{cell}</td><td>{escape(str(r.get("summary") or ""))}</td>'
                       f'<td>{escape(str(r.get("role") or ""))}</td><td class="when">{when}</td><td>{mark_html}</td></tr>')
        out.append("</tbody></table>")
        out.append("<script>var KEY_PREFIX = " + json.dumps(f"claude-docs:{project}:") + ";\n" + SCRIPT + "</script>")
    out.append("</body></html>")
    return "\n".join(out) + "\n"


def write_index(project_dir, project, records=None, warnings=()):
    """index.html を作り直す（一時ファイル → os.replace。開いている途中の Chrome に半端な頁を見せない）。"""
    project_dir = Path(project_dir)
    records = read_records(project_dir) if records is None else records
    text = render_list(project, records, project_dir, warnings)
    tmp = project_dir / f".{INDEX}.{os.getpid()}.{uuid.uuid4().hex[:8]}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
        os.replace(tmp, project_dir / INDEX)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return project_dir / INDEX


def cap_warnings(project_dir, records):
    """写しの合計（写しのフォルダごとに 1 回だけ数える。消えたものは数えない）が CAP_BYTES を超えたら知らせる文。

    自動では消さない（「元が消えても一覧から開ける」を守るため）。要らないものを消すのは人。"""
    seen = {}
    for r in records:
        snap = r.get("snapshot")
        if SNAP_RE.match(snap or "") and isinstance(r.get("bytes"), int):
            seen[snap] = r["bytes"]
    total = sum(b for snap, b in seen.items() if (Path(project_dir) / snap).is_dir())
    if total <= CAP_BYTES:
        return []
    return [f"写しが {total / 1024 ** 3:.1f} GB ある（目安 {CAP_BYTES / 1024 ** 3:.0f} GB を超えた）。"
            f"要らないものは置き場のフォルダ（{project_dir}/<写し>）を消す（一覧の行は残り、灰色になる）"]


# ---------- claude-show から呼ぶ ----------
def record(src, env, shown, summary=None, ls_fn=None, find=None, now=None):
    """見せた（見せなかった）HTML を写して記録する。(結果に足す dict, warnings)。

    dict は {"record": {project, snapshot, new, list}} / {"record_skipped": 理由} / {"record_error": 理由}。
    置き場を先に決める（決まらなければ kitten も呼ばない）。失敗しても例外にしない（見せることは止めない）。"""
    try:
        root = resolve_root(env, find)
        proj = project_of_env(env, ls_fn)
    except Skip as e:
        return {"record_skipped": str(e)}, []
    now = now or now_local()
    try:
        pdir = Path(root) / proj["project"]
        ensure_dir(root)
        records = read_records(pdir) if pdir.is_dir() else []
        snap = snapshot(src, pdir, now, records=records)
        text = (pdir / snap["file"]).read_text(errors="replace")
        rec = {"v": 1, "at": now.isoformat(timespec="seconds"), "project": proj["project"],
               "project_from": proj["project_from"], "role": proj["role"], "snapshot": snap["snapshot"],
               "file": snap["file"], "sha": snap["sha"], "title": title_of(text, Path(src).name),
               "summary": summary, "source": str(src), "shown": shown, "resources": snap["resources"],
               "notes": snap["notes"], "bytes": snap["bytes"]}
        append_record(pdir, rec)
    except (OSError, ValueError) as e:
        return {"record_error": f"写す・記録するのに失敗した: {e}"}, []
    records.append(rec)
    warnings = list(snap["notes"]) + cap_warnings(pdir, records)
    out = {"project": proj["project"], "snapshot": snap["snapshot"], "new": snap["new"],
           "list": str(pdir / INDEX)}
    try:
        write_index(pdir, proj["project"], records, cap_warnings(pdir, records))
    except OSError as e:  # 一覧が作れなくても記録の行は残す（次の記録・--docs で作り直す）
        warnings.append(f"一覧を作り直せなかった: {e}")
    return {"record": out}, warnings


def docs_index(env, ls_fn=None, find=None):
    """--docs: 自分のプロジェクトの一覧を作り直す。(index のパス, プロジェクト, 件数, warnings)。
    決められなければ Skip、書けなければ OSError。"""
    root = resolve_root(env, find)
    proj = project_of_env(env, ls_fn)
    pdir = Path(root) / proj["project"]
    ensure_dir(root)
    ensure_dir(pdir)
    records = read_records(pdir)
    warnings = cap_warnings(pdir, records)
    index = write_index(pdir, proj["project"], records, warnings)
    return index, proj["project"], len(group_records(records)), warnings
