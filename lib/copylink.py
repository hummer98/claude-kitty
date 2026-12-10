"""copy: のリンクの中身をクリップボードに入れる（bin/claude-copy-link の中身）。

kitty の open-actions.conf（kitty/open-actions.conf）から `launch --type=background claude-copy-link ${URL}` で呼ばれる。
返答の Markdown の `[見える文字](copy://パーセント符号化した中身)` を ctrl+shift+クリックすると、中身がクリップボードに入る。

- URL は `copy://…` か `copy:…`（スキームの大文字小文字は問わない）。スキームと先頭の `//` を 1 回だけ除き、
  パーセント符号化を UTF-8 として戻す。
- 中身は実行しない・シェルに渡さない。コピーのコマンドには stdin で渡し、引数には入れない（先頭が `-` の文字列や
  引用符・`$`・バッククォートも、そのままの文字として入る）。
- 中身は 1 行の文字列だけ。改行と制御文字は断る（unsafe_char）。貼った先の端末で、改行は即実行に、ESC の列は
  bracketed paste を抜ける手口になり、双方向の制御文字は見える並びを偽れるため。複数行はコードブロックと /copy で足りる。
- 断るもの（クリップボードは変えない）: 引数が無い・多い、スキームが copy でない、中身が空、UTF-8 として戻せない
  符号（`%FF`・途中で切れた `%E6%97` など。U+FFFD に置き換えて違う文字を入れるより、入れない方がよい）、
  改行・制御文字を含む、長すぎる（MAX_URL_BYTES）。`%` の後ろが 16 進の 2 桁でないもの（`100%`・`%zz`）は符号ではないので、そのままの文字で入れる。
- 終了コード: 0 = 入れた、2 = 断った、3 = コピーのコマンドが無い、4 = コピーのコマンドが失敗した。
  kitty の background から呼ばれると stderr はどこにも出ないので、失敗は <runtime_dir>/claude-copy-link/errors.log
  にも 1 行残す（中身は書かない。理由と長さだけ）。
"""
import os
import shutil
import subprocess
import time
from urllib.parse import unquote_to_bytes

SCHEME = "copy"
# kitty は OSC 8 のリンクを「id:URL」の形で 2046 バイトまでしか持たず、超えた分を黙って切る（kitty/hyperlink.c の
# MAX_KEY_LEN 2048、id は 256 バイトまで）。切られた URL は途中までの中身として届き、見分けられない。id が最長でも
# 切られない長さ（2046 - 1 - 256 = 1789 未満）だけを受け取る。日本語は 1 字が %XX×3 の 9 バイトなので、198 字ほど。
MAX_URL_BYTES = 1788
TIMEOUT_SEC = 5
LOG_MAX = 256 * 1024

OK, REFUSED, NO_TOOL, TOOL_FAILED = 0, 2, 3, 4


# 断る文字の種類（errors.log に残すのは種類の名前だけで、中身は書かない）。タブだけは C0 でも通す
BIDI = set(range(0x202A, 0x202F)) | set(range(0x2066, 0x206A))


def unsafe_char(ch):
    """1 行の文字列に入れない文字なら、その種類の名前。入れてよければ None。"""
    c = ord(ch)
    if c in (0x0A, 0x0D):
        return "改行"
    if c == 0x00:
        return "NUL"
    if c < 0x20 and c != 0x09:
        return "C0 の制御文字"
    if c == 0x7F:
        return "DEL"
    if 0x80 <= c <= 0x9F:
        return "C1 の制御文字"
    if c in BIDI:
        return "双方向の制御文字"
    if c in (0x2028, 0x2029):
        return "行・段落の区切り"
    return None


class Refused(ValueError):
    """入れない理由（中身を含めない文）。"""


def decode(url):
    """copy: の URL → クリップボードに入れる文字列。入れないなら Refused。"""
    if not isinstance(url, str) or ":" not in url:
        raise Refused("copy: の URL ではない")
    scheme, rest = url.split(":", 1)
    if scheme.lower() != SCHEME:
        raise Refused("スキームが copy でない")
    n = len(url.encode("utf-8", "surrogateescape"))
    if n > MAX_URL_BYTES:
        raise Refused(f"長すぎる（{n} バイト、上限 {MAX_URL_BYTES}。kitty が途中で切っているかもしれない）")
    if rest.startswith("//"):
        rest = rest[2:]
    try:
        text = unquote_to_bytes(rest).decode("utf-8")
    except UnicodeError:
        raise Refused("パーセント符号化が UTF-8 として戻せない") from None
    if not text:
        raise Refused("中身が空")
    for ch in text:
        kind = unsafe_char(ch)
        if kind:
            raise Refused(f"中身に{kind}がある（1 行の文字列だけを入れる）")
    return text


def os_name(env):
    # install.sh と同じく、テストでは CLAUDE_KITTY_UNAME で偽の OS にする
    return env.get("CLAUDE_KITTY_UNAME") or os.uname().sysname


def pick_tool(env, which=None):
    """クリップボードに書くコマンドの argv（中身は stdin で渡す）。見つからなければ None。

    macOS は pbcopy。ほかは Wayland（WAYLAND_DISPLAY）なら wl-copy、X11（DISPLAY）なら xclip、無ければ xsel。
    Wayland でも wl-copy が無く DISPLAY（XWayland）があれば xclip・xsel を使う。"""
    if which is None:
        def which(name):
            return shutil.which(name, path=env.get("PATH") or os.defpath)
    if os_name(env) == "Darwin":
        p = which("pbcopy")
        return [p] if p else None
    if env.get("WAYLAND_DISPLAY"):
        p = which("wl-copy")
        if p:
            return [p]
    if env.get("DISPLAY"):
        p = which("xclip")
        if p:
            return [p, "-selection", "clipboard"]
        p = which("xsel")
        if p:
            return [p, "--clipboard", "--input"]
    return None


def tool_env(env, argv):
    """コピーのコマンドに渡す環境。pbcopy はロケールで stdin の文字コードを決め、Dock から起動した kitty の子のように
    UTF-8 のロケールが無いと日本語が化けるので、そのときだけ LANG を UTF-8 にする。"""
    e = dict(env)
    if os.path.basename(argv[0]) == "pbcopy":
        loc = e.get("LC_ALL") or e.get("LC_CTYPE") or e.get("LANG") or ""
        if "utf-8" not in loc.lower() and "utf8" not in loc.lower():
            e.pop("LC_ALL", None)
            e.pop("LC_CTYPE", None)    # LANG より先に効くので、残すと LANG を変えても効かない
            e["LANG"] = "en_US.UTF-8"
    return e


def copy(text, argv, env, run=subprocess.run):
    """text をコマンドの stdin に渡す。終了コードが 0 なら True。wl-copy・xclip は自分を切り離して残るので、
    stdout・stderr はつながない（つなぐと、残った子が閉じるまで待ってしまう）。"""
    try:
        r = run(argv, input=text.encode("utf-8"), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                env=tool_env(env, argv), timeout=TIMEOUT_SEC)
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode == 0


def log_error(env, msg):
    try:
        from rundir import runtime_dir
        log = runtime_dir(env) / "claude-copy-link" / "errors.log"
        log.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # 上限を超えたら .1 に回す（止めると、いちばん見たい新しい失敗が残らない）
        if log.exists() and log.stat().st_size >= LOG_MAX:
            os.replace(log, log.with_name("errors.log.1"))
        with open(log, "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {msg}\n")
    except OSError:
        pass


def main(argv, env, run=subprocess.run, which=None):
    """終了コードを返す。stdout には何も出さない。"""
    import sys
    args = list(argv)
    if args[:1] == ["--"]:
        args = args[1:]
    if len(args) != 1:
        msg = "使い方: claude-copy-link copy://パーセント符号化した中身"
        print(msg, file=sys.stderr)
        log_error(env, f"断った: 引数が {len(args)} 個")
        return REFUSED
    try:
        text = decode(args[0])
    except Refused as e:
        print(f"claude-copy-link: {e}", file=sys.stderr)
        log_error(env, f"断った: {e}")
        return REFUSED
    tool = pick_tool(env, which)
    if tool is None:
        msg = "クリップボードに書くコマンドが無い（wl-copy・xclip・xsel・pbcopy）"
        print(f"claude-copy-link: {msg}", file=sys.stderr)
        log_error(env, msg)
        return NO_TOOL
    if not copy(text, tool, env, run):
        msg = f"{os.path.basename(tool[0])} が失敗した（{len(text)} 字）"
        print(f"claude-copy-link: {msg}", file=sys.stderr)
        log_error(env, msg)
        return TOOL_FAILED
    return OK
