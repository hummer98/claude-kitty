"""kitty のタブバー（kitty.conf の `tab_bar_style custom`）: タブは kitty の既定の見た目（fade）のまま描き、
最後のタブのあとの右の余白に、Claude のアカウントごとの使用量を右寄せで出す（docs/statusline.md の「タブバーの使用量」）。

  [ タブ1 ][ タブ2 ]                                 A 2d4h 41.2%  B 6d1h 88%

中身を決めるのは lib/tabusage.py（kitty の外で単体テストする純粋な関数）。ここは kitty の型に触る薄い皮で:
- このファイルの実パス（~/.config/kitty/tab_bar.py はリポジトリの kitty/tab_bar.py へのリンク）から lib を探して読む。
  写しで置かれて lib が見つからないときは、右に何も描かない（タブはふつうに描く）
- 描くたびに外のコマンドを呼ばない。記録（usage-accounts.json）と設定（config.json）は、変更時刻か大きさが変わったときだけ読み直す
- 残り時間は時間がたつと変わるので、kitty の中のタイマー（fast_data_types.add_timer）で REFRESH_SEC ごとに作り直し、
  前に描いた文字と違えばタブバーを描き直させる（mark_tab_bar_dirty）
- 右に描くのは、タブバーが上か下にあり（縦のタブバーでは描かない）、tab_bar_align が start のときだけ
  （center / end はタブを右へずらすので、右の文字と重なる）
- どこで失敗しても、右に何も描かないだけにする（例外を kitty に投げると、kitty はそのタブを fade で描き直すが、
  右の文字が半分残りうる）
"""
import os
import sys
import time

try:  # kitty の中だけにある。外（単体テストの py_compile・import）では無い
    from kitty.fast_data_types import add_timer, get_boss, get_options, remove_timer, wcswidth
    from kitty.tab_bar import draw_tab_with_fade
except ImportError:  # pragma: no cover
    add_timer = get_boss = get_options = remove_timer = wcswidth = draw_tab_with_fade = None

REFRESH_SEC = 30   # 残り時間の表示は分単位（1 時間を切ってから）なので、30 秒ごとに見れば十分
GAP = 2            # 最後のタブと右の文字の間に空ける桁
STATE_KEY = "claude_kitty_tab_bar_state"  # sys.modules に置く: 設定の読み直しでこのファイルが読み直されても、タイマーを 1 つに保つ
LIB_MODULES = ("tabusage", "statusline", "config", "view")


def _state():
    st = sys.modules.get(STATE_KEY)
    if st is None:
        import types
        st = types.ModuleType(STATE_KEY)
        st.timer = None       # add_timer の id
        st.lib = None         # 読み込んだ lib/tabusage（読めなければ False）
        st.cache = {}         # 読んだファイルの (変更時刻, 大きさ) と中身
        st.text = None        # 最後に描いた文字（タイマーで同じなら描き直さない）
        st.avail = None       # 最後に描いたときの空き桁
        sys.modules[STATE_KEY] = st
    return st


def _lib():
    """lib/tabusage を読む。lib が見つからない・同じ名前の別のモジュールが kitty に読み込まれていれば None。"""
    st = _state()
    if st.lib is not None:
        return st.lib or None
    st.lib = False
    try:
        lib = os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "lib")
        if not os.path.isfile(os.path.join(lib, "tabusage.py")):
            return None
        for name in LIB_MODULES:  # 別の config.py などを掴むと、別物を読む
            m = sys.modules.get(name)
            if m is not None and os.path.dirname(os.path.realpath(getattr(m, "__file__", "") or "")) != lib:
                return None
        sys.path.insert(0, lib)
        try:
            import tabusage
        finally:
            try:
                sys.path.remove(lib)
            except ValueError:
                pass
        st.lib = tabusage
    except Exception:  # noqa: BLE001
        st.lib = False
    return st.lib or None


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
    """右に描く [(文字, SGR)]（描かないなら []）。"""
    tu = _lib()
    if tu is None:
        return []
    env = os.environ
    from config import config_path
    cpath = str(config_path(env))
    conf = _read("conf", cpath, lambda p: tu.load_conf(env))
    if conf is None:  # 設定ファイルが無い: 既定
        conf = tu.load_conf(env)
    apath = tu.accounts_path(env, conf)
    if apath is None:
        return []
    doc = _read("doc", str(apath), tu.load_doc)
    return tu.render(doc, conf, time.time(), avail, width=wcswidth or tu.text_width)


def _tick(timer_id=None):
    """タイマー: 描く文字が変わっていれば、全部の OS 窓のタブバーを描き直させる。"""
    st = _state()
    try:
        if get_options().tab_bar_style != "custom":  # 設定を読み直して custom をやめた: タイマーを止める
            remove_timer(st.timer)
            st.timer = None
            return
        if st.avail is None:
            return
        tu = _lib()
        text = tu.plain(_pieces(st.avail)) if tu else ""
        if text != (st.text or ""):
            for tm in get_boss().all_tab_managers:
                tm.mark_tab_bar_dirty()
    except Exception:  # noqa: BLE001 — kitty のメインループで動くので、何があっても投げない
        pass


def _ensure_timer():
    st = _state()
    if st.timer is None and add_timer is not None:
        st.timer = add_timer(_tick, REFRESH_SEC, True)


def _draw_right(draw_data, screen):
    st = _state()
    if draw_data.tab_bar_edge not in ("top", "bottom"):
        return
    if get_options().tab_bar_align not in ("start", "left"):
        return
    _ensure_timer()
    last = screen.columns - 1  # 最後の桁は空けておく（kitty が最後のタブのあとを erase_in_line で消すのはカーソルの桁から）
    avail = last - screen.cursor.x - GAP
    st.avail = avail
    ps = _pieces(avail)
    st.text = "".join(t for t, _ in ps)
    if not ps:
        return
    w = sum(wcswidth(t) for t, _ in ps)
    screen.cursor.x = last - w
    for text, sgr in ps:
        screen.apply_sgr(sgr)
        screen.draw(text)
    screen.apply_sgr("0")


def draw_tab(draw_data, screen, tab, before, max_tab_length, index, is_last, extra_data):
    """kitty の draw_tab（kitty/tab_bar.py の draw_tab_with_* と同じ引数）。タブは既定の fade で描く。"""
    end = draw_tab_with_fade(draw_data, screen, tab, before, max_tab_length, index, is_last, extra_data)
    # 幅を測るための呼び出し（for_layout）では描かない: 右の文字まで最後のタブの幅に数えられ、タブが縮められる
    if is_last and not extra_data.for_layout:
        x = screen.cursor.x
        try:
            _draw_right(draw_data, screen)
        except Exception:  # noqa: BLE001
            try:
                screen.apply_sgr("0")
            except Exception:  # noqa: BLE001
                pass
            screen.cursor.x = x
    return end
