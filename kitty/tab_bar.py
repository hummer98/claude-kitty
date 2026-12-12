"""kitty のタブバー（kitty.conf の `tab_bar_style custom`）: タブは kitty の既定の見た目（fade）のまま描き、
最後のタブのあとの右の余白に、Claude のアカウントごとの使用量を右寄せで出す（docs/statusline.md の「タブバーの使用量」）。

  [ タブ1 ][ タブ2 ]                                 A 2d4h 41.2%  B 6d1h 88%

中身を決めるのは lib/tabusage.py（kitty の外で単体テストする純粋な関数）。ここは kitty の型に触る薄い皮。
値は claude-statusline が、いまログインしているアカウント（.claude.json）の欄に書いたもの。ほかの側は最後に見た値で、
切り替えの直後は、新しい側で最初の応答を受けるまで「-」か前の値のまま（lib/tabusage.py の頭）。

lib を kitty のプロセスに読み込む理由と守り:
  kitty/claude_state_watcher.py は lib を読まず、要る決まりを写して持つ。ここでは表示の形（「2d4h 41.2%」）と色の
  しきい値をステータス行と同じ関数で作りたい（写すと、ステータス行だけ直してずれる）ので、lib を読み込む。そのための守り:
  - このファイルの実パス（~/.config/kitty/tab_bar.py はリポジトリの kitty/tab_bar.py へのリンク）から lib を探す。
    写しで置かれて lib が見つからなければ、右に何も描かない（タブはふつうに描く）
  - kitty に同じ名前の別のモジュール（config・view など）が読み込まれていれば、読まずに諦める（別物を掴まないため）
  - 読み込むときに、描く道で使うモジュールを全部 import し終える。sys.path は読み込みのあと元に戻すので、描く道で
    lib を遅延 import すると失敗する。描く道の失敗は kitty のログに 1 回だけ残す（黙って右が消えないように）

ほかの決まり:
- 描くたびに外のコマンドを呼ばない。記録（usage-accounts.json）と設定（config.json）は、変更時刻か大きさが変わったときだけ読み直す
- 残り時間は時間がたつと変わるので、kitty の中のタイマー（fast_data_types.add_timer）で REFRESH_SEC ごとに作り直し、
  OS 窓ごとに前に描いた文字と比べて、違う窓のタブバーだけを描き直させる（mark_tab_bar_dirty）
- 右に描くのは、タブバーが上か下にあり（縦のタブバーでは描かない）、tab_bar_align が start のときだけ
  （center / end はタブを右へずらすので、右の文字と重なる）
- どこで失敗しても、右に何も描かないだけにする（カーソルを描き始めの桁に戻すと、kitty がそこから右を消す）
"""
import os
import sys
import time

try:  # kitty の中だけにある。外（単体テストの py_compile・import）では無い
    from kitty.fast_data_types import add_timer, get_boss, get_options, remove_timer, wcswidth
    from kitty.tab_bar import draw_tab_with_fade
    from kitty.utils import log_error
except ImportError:  # pragma: no cover
    add_timer = get_boss = get_options = remove_timer = wcswidth = draw_tab_with_fade = log_error = None

REFRESH_SEC = 30   # 残り時間の表示は分単位（1 時間を切ってから）なので、30 秒ごとに見れば十分
GAP = 2            # 最後のタブと右の文字の間に空ける桁
STATE_KEY = "claude_kitty_tab_bar_state"  # sys.modules に置く: 設定の読み直しでこのファイルが読み直されても、タイマーを 1 つに保つ
LIB_MODULES = ("tabusage", "statusline", "config", "view")  # lib から読み込まれる名前（ぶつかりを調べる）


def _state():
    st = sys.modules.get(STATE_KEY)
    if st is None:
        import types
        st = types.ModuleType(STATE_KEY)
        st.timer = None       # add_timer の id
        st.lib = None         # 読み込んだ lib/tabusage（読めなければ False）
        st.cache = {}         # 読んだファイルの (変更時刻, 大きさ) と中身
        st.drawn = {}         # OS 窓 id → (空き桁, 最後に描いた文字)
        st.logged = set()     # kitty のログに残した失敗（同じものを重ねない）
        st.tick = None        # タイマーが呼ぶ関数（読み直しのたびに新しいコードに差し替える）
        sys.modules[STATE_KEY] = st
    return st


def _lib_dir():
    return os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "lib")


def _lib():
    """lib/tabusage を読む。lib が見つからない・同じ名前の別のモジュールが kitty に読み込まれていれば None。"""
    st = _state()
    if st.lib is not None:
        return st.lib or None
    st.lib = False
    try:
        lib = _lib_dir()
        if not os.path.isfile(os.path.join(lib, "tabusage.py")):
            return None
        for name in LIB_MODULES:  # 別の config.py などを掴むと、別物を読む
            m = sys.modules.get(name)
            if m is not None and os.path.dirname(os.path.realpath(getattr(m, "__file__", "") or "")) != lib:
                _log(f"claude-kitty tab_bar: {name} という別のモジュールが読み込まれているので、使用量を出さない")
                return None
        sys.path.insert(0, lib)
        try:
            import tabusage  # statusline・config・view もここで読まれる（描く道では import しない）
        finally:
            try:
                sys.path.remove(lib)
            except ValueError:
                pass
        st.lib = tabusage
    except Exception as e:  # noqa: BLE001
        _log(f"claude-kitty tab_bar: lib を読めない: {type(e).__name__}: {e}")
        st.lib = False
    return st.lib or None


def _log(msg):
    st = _state()
    if msg in st.logged:
        return
    st.logged.add(msg)
    try:
        if log_error is not None:
            log_error(msg)
    except Exception:  # noqa: BLE001
        pass


def _read(key, path, loader):
    """path の変更時刻と大きさが前と同じなら前の中身、違えば loader(path) で読み直す。無ければ None。"""
    st = _state()
    try:
        s = os.stat(path)
        sig = (s.st_mtime_ns, s.st_size)
    except (OSError, TypeError):
        sig = None
    hit = st.cache.get(key)
    if hit and hit[0] == (path, sig):
        return hit[1]
    value = loader(path) if sig is not None else None
    st.cache[key] = ((path, sig), value)
    return value


def _pieces(avail):
    """右に描く [(文字, (太字か, 色))]（描かないなら []）。"""
    tu = _lib()
    if tu is None:
        return []
    env = os.environ
    conf = _read("conf", str(tu.config_path(env)), lambda p: tu.load_conf(env))
    if conf is None:  # 設定ファイルが無い: 既定
        conf = tu.load_conf(env)
    apath = tu.accounts_path(env, conf)
    if apath is None:
        return []
    doc = _read("doc", str(apath), tu.load_doc)
    return tu.render(doc, conf, time.time(), avail, width=wcswidth or tu.text_width)


def _fg_sgr():
    """いまの側の色: kitty の foreground（タブバーの既定の前景 inactive_tab_foreground #444 は、暗い背景に溶ける）。"""
    try:
        v = int(get_options().foreground)
        return f"38;2;{(v >> 16) & 255};{(v >> 8) & 255};{v & 255}"
    except Exception:  # noqa: BLE001
        return "38;5;252"


def tick(timer_id=None):
    """タイマー: 描く文字が変わった OS 窓のタブバーだけを描き直させる。"""
    st = _state()
    try:
        if get_options().tab_bar_style != "custom":  # 設定を読み直して custom をやめた: タイマーを止める
            if st.timer is not None:
                remove_timer(st.timer)
            st.timer = None
            return
        if not st.drawn:
            return
        tu = _lib()
        for tm in get_boss().all_tab_managers:
            prev = st.drawn.get(getattr(tm, "os_window_id", None))
            if prev is None:
                continue
            avail, text = prev
            if (tu.plain(_pieces(avail)) if tu else "") != text:
                tm.mark_tab_bar_dirty()
    except Exception as e:  # noqa: BLE001 — kitty のメインループで動くので、何があっても投げない
        _log(f"claude-kitty tab_bar: タイマーで失敗: {type(e).__name__}: {e}")


def _ensure_timer():
    st = _state()
    st.tick = tick  # 読み直したあとは新しいコードを呼ぶ（タイマーは前に作ったものを使い続ける）
    if st.timer is None and add_timer is not None:
        st.timer = add_timer(lambda t: st.tick(t), REFRESH_SEC, True)


def _draw_right(draw_data, screen):
    st = _state()
    wid = getattr(draw_data, "os_window_id", 0)
    if draw_data.tab_bar_edge not in ("top", "bottom") or get_options().tab_bar_align not in ("start", "left"):
        st.drawn.pop(wid, None)  # この窓には描かない: タイマーで描き直しを頼み続けない
        return
    _ensure_timer()
    last = screen.columns - 1  # 最後の桁は空けておく（kitty が最後のタブのあとを erase_in_line で消すのはカーソルの桁から）
    avail = last - screen.cursor.x - GAP
    ps = _pieces(avail)
    st.drawn[wid] = (avail, "".join(t for t, _ in ps))  # 何も出さないときも残す（記録が現れたら描き直す）
    if not ps:
        return
    tu = _lib()
    fg = _fg_sgr()
    w = sum(wcswidth(t) for t, _ in ps)
    screen.cursor.x = last - w
    for text, style in ps:
        screen.apply_sgr(tu.sgr(style, fg))
        screen.draw(text)
    screen.apply_sgr("0")


def draw_tab(draw_data, screen, tab, before, max_tab_length, index, is_last, extra_data):
    """kitty の draw_tab（kitty/tab_bar.py の draw_tab_with_* と同じ引数）。タブは既定の fade で描く。"""
    end = draw_tab_with_fade(draw_data, screen, tab, before, max_tab_length, index, is_last, extra_data)
    # 幅を測るための呼び出し（for_layout）では描かない: 右の文字まで最後のタブの幅に数えられ、タブが縮められる
    if is_last and not getattr(extra_data, "for_layout", False):
        x = screen.cursor.x
        try:
            _draw_right(draw_data, screen)
        except Exception as e:  # noqa: BLE001
            _log(f"claude-kitty tab_bar: 右の使用量を描けない: {type(e).__name__}: {e}")
            try:
                screen.apply_sgr("0")
            except Exception:  # noqa: BLE001
                pass
            screen.cursor.x = x
    return end


_state().tick = tick  # 設定の読み直しでこのファイルが読み直されたら、動いているタイマーも新しいコードを呼ぶ
