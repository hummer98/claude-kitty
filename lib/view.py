"""claude-view の配置計画（副作用なし、テスト対象）。

kitty の splits レイアウトでは:
- 別タブのペインを detach-window で持ってくると、いま前にあるペインを左右に割って入る。
- `layout_action rotate` は前にあるペインを含む分割の向きを左右↔上下に変える。
- `layout_action bias N` は前にあるペインが、そのすぐ外側の分割で N% を占めるようにする。
差分だけ動かすと形が前の状態に左右されるので、毎回いったん左以外を統括のタブの外へ出してから組み直す。
出す先は、担当は standby タブ、作業用のターミナル（role の無いペイン）と view.leads のタブの全員は作業用のタブ（WORK_TAB）。
"""

from dataclasses import dataclass
from typing import NamedTuple

# 並べ直す間だけペインを置くタブの題。置くのは、統括のいないタブと view.leads のタブの全員（claude-view equalize
# --window）と、統括のタブの作業用のターミナル（どの操作でも）。claude-roster は
# このタブを名簿に書かず、そこにいる役を前の名簿の位置に置く（並べ直しの途中の形を保存しない）
WORK_TAB = "claude-view-work"


@dataclass(frozen=True)
class Terminal:
    """統括のタブにいる role の無いペイン（利用者が作業用に出したターミナル）の、段組みの中だけの名前。

    役割と同じ段組み（plan など）で並べるために付ける。ペインの user var には書かない。文字列にしないのは、
    本物の役割の名前と取り違えないため（引数に #24 と書いても、このペインの指定にはならない）。
    """
    wid: int

    def __str__(self):
        return f"#{self.wid}"


def terminals(tab):
    """タブの中の role の無いペイン（overlay は除く）の対応表 {window id: Terminal}。

    中で claude が動いているかは見分けない（並べて残すだけなので、どちらでも扱いは同じ）。
    """
    skip = overlay_ids(tab)
    return {w["id"]: Terminal(w["id"]) for w in tab.get("windows") or []
            if w["id"] not in skip and not (w.get("user_vars") or {}).get("role")}


def without_terminals(rows, keep=()):
    """rows から、keep に無い Terminal を抜く（空いた段は捨てる。もともと空の段は validate が断るので残す）。"""
    out = []
    for row in rows:
        left = [r for r in row if not isinstance(r, Terminal) or r in keep]
        if left or not row:
            out.append(left)
    return out


def fold_terminals(rows, max_rows=None):
    """段の数が max_rows を超えている間、ターミナルだけの段を上の段の右端へ入れる（1 段目なら下の段の左端へ）。

    ペインを上下に割って出したターミナルは、上端が段と段の間の高さに来て 1 つの段に読まれる。そのまま並べると、
    1 枚だけの幅いっぱいの段が増えるため。担当のいる段はたたまない（段の形は利用者が決めたもの）。
    """
    rows = [list(r) for r in rows]
    while max_rows is not None and len(rows) > max(max_rows, 1):
        i = next((i for i, row in enumerate(rows) if row and all(isinstance(r, Terminal) for r in row)), None)
        if i is None:
            break
        row = rows.pop(i)
        if i:
            rows[i - 1] += row
        else:
            rows[0] = row + rows[0]
    return rows


def keep_terminals(rows, now):
    """now（操作の前の段組み）にいて rows に無いターミナルを、同じ番号の段（無ければ最後の段）の右端に足す。

    focus・pair・rows など、名前を挙げた役だけを残す操作でも、作業用のターミナルは下げずに出しておくため
    （利用者「作業ターミナルを出しておきたいニーズがあります」）。
    """
    rows = [list(r) for r in rows]
    seen = {r for row in rows for r in row}
    for i, row in enumerate(now):
        for r in row:
            if isinstance(r, Terminal) and r not in seen:
                if not rows:
                    rows.append([])
                rows[min(i, len(rows) - 1)].append(r)
    return rows


class Arranged(NamedTuple):
    """arrange の途中と終わりの段組み（途中のものは、指定の誤りの確認と知らせの文に使う）。"""
    picked: list  # 操作のあと
    kept: list    # ターミナルを足したあと
    pinned: list  # pinned を先頭へ移したあと
    rows: list    # 終わり


def arrange(now, pick, pins=(), max_rows=None, balance=False, strays=()):
    """いまの段組み now から、操作 pick（段組み → 段組み）のあとの段組みを決める。

    strays は統括の列に入っていたペイン（read_rows）。順番に意味がある: ターミナルだけの段をたたむ → strays を段に戻す
    （先に戻すと、人数の少ないターミナルだけの段に担当が入り、その段をたためなくなる）→ 操作 → 抜けたターミナルを足す
    （たたんだあとの段の番号で）→ pinned を先頭へ → 段の人数をそろえる（先に切ると、足した分・移した分だけ偏りが残る）。
    """
    now = place_strays(fold_terminals(now, max_rows), strays, balance=balance)
    picked = pick(now)
    kept = keep_terminals(picked, now)
    pinned = pin_rows(kept, pins)
    return Arranged(picked, kept, pinned, balance_rows(pinned, max_rows) if balance else pinned)


def left_percent(rows):
    """等分割: 統括の列も 1 列分に数える（ユーザーの指示「等分割に。以後何もいわないときは守って」）。"""
    widest = max((len(r) for r in rows), default=0)
    return round(100 / (widest + 1))


def current_rows(tab, left, fraction):
    """いまの main タブの右側を段（上から）× 横（左から）の role のリストにする。

    fraction(tab, window_id) → (x, y, w, h)。上端の y が同じペインを同じ段とみなす。
    """
    return read_rows(tab, left, fraction)[0]


def read_rows(tab, left, fraction, edge=None, names=None):
    """current_rows と同じ段組みと、統括の列に入っていて段に読めない role（読む順）の組を返す。

    edge は統括の列の右の境目の x（geometry.left_column_edge）。それより左にいるペインは段に入れない。
    最大化（stack）の間に足したペインは、splits に戻ると統括の列を割って入ることがあり、そのまま読むと
    1 段目の先頭に見えて、並べ直しで段の形が崩れるため。edge が None なら今までどおり全員を段に読む。
    names（terminals の対応表）を渡すと、role の無いペインもその名前で読む。渡さなければ読まない（名簿は
    ターミナルを書かないので渡さない）。
    """
    cells, strays = [], []
    for w in tab.get("windows", []):
        role = (w.get("user_vars") or {}).get("role") or (names or {}).get(w["id"])
        if not role or role == left:
            continue
        x, y, _, _ = fraction(tab, w["id"])
        (strays if edge is not None and x < edge - 1e-6 else cells).append((round(y, 2), x, role))
    rows, last_y = [], None
    order = lambda c: (c[0], c[1], str(c[2]))  # noqa: E731  Terminal は文字列と比べられない
    for y, x, role in sorted(cells, key=order):
        if y != last_y:
            rows.append([])
            last_y = y
        rows[-1].append(role)
    return rows, [role for _, _, role in sorted(strays, key=order)]


def place_strays(rows, strays, balance=False):
    """統括の列に入っていた strays を段に戻す（read_rows）。

    balance（equalize --balance）なら読む順の最後（最後の段の右端）に足す。あとの balance_rows が
    段の数を保ったまま（view.max_rows を超えていれば上限の段の数で）切り直すので、段の人数がそろう。そうでなければ add と同じく人数の少ない段の右端に
    足す（引数なしの equalize は段の人数を変えない作りなので、増えるのはその段の 1 人ずつだけにする）。
    """
    rows = [list(r) for r in rows]
    if balance:
        if rows:
            rows[-1].extend(strays)
        elif strays:
            rows = [list(strays)]
        return rows
    for role in strays:
        rows = add_role(rows, role)
    return rows


def split_two(roles):
    """全員を 2 段に分ける（上が多め）。"""
    if not roles:
        return []
    k = (len(roles) + 1) // 2
    return [r for r in (roles[:k], roles[k:]) if r]


def balance_rows(rows, max_rows=None):
    """段の数を保ったまま、段ごとの人数をそろえる（差は 1 まで、余りは上の段から）。読む順は変えない。

    ペインを足したり下げたりするうちに 6/4 のように偏るのを、キー 1 つで 5/5 に戻すため（利用者の依頼
    「今上段が6、下段が4なんですが、こういう場合は5-5にしてほしい」）。split_two と違い段の数は変えない。
    ただし max_rows（view.max_rows）があり、段の数がそれを超えていれば max_rows 段に切り直す。kitty がペインを
    新しい段として入れると 3 段・4 段のまま等分になるため（利用者「自動レイアウト時に、1列4行になったり、
    3行になったりするんですが、基本的に2行にしてほしい」）。段を増やすことはしない（1 段は 1 段のまま）。
    """
    flat = [r for row in rows for r in row]
    n = len([row for row in rows if row])
    if not n:
        return []
    if max_rows is not None and n > max_rows:
        n = max_rows
    q, extra = divmod(len(flat), n)
    out, i = [], 0
    for k in range(n):
        size = q + (1 if k < extra else 0)
        out.append(flat[i:i + size])
        i += size
    return out


def add_role(rows, role, row=None):
    """role を指定の段（0 始まり）か、一番少ない段の右端に足す。段が無ければ新しい段にする。"""
    rows = remove_role(rows, role)  # すでに右側にいれば、いったん抜いてから足す
    if not rows:
        return [[role]]
    if row is None:
        row = min(range(len(rows)), key=lambda i: len(rows[i]))
    if row >= len(rows):
        return rows + [[role]]
    rows[row].append(role)
    return rows


def remove_role(rows, role):
    return [[r for r in row if r != role] for row in rows if [r for r in row if r != role]]


def swap_roles(rows, a, b):
    """a と b の位置を入れ替える。片方が右側にいなければ（standby など）、いる方の位置に入れる。"""
    flat = [r for row in rows for r in row]
    if a not in flat and b not in flat:
        raise ValueError(f"{a} も {b} も右側にいない")
    return [[b if r == a else a if r == b else r for r in row] for row in rows]


def pin_rows(rows, pinned):
    """pinned（常時表示の役割。設定の view.pinned）を 1 段目の先頭へ、その順に置く。残りの並びは変えない。

    ユーザーの指示「運用担当は統括と同様に、常時表示セッションとしてください。できれば場所も固定で、統括の
    すぐ右上がいいですね」。どの操作の段組みにも最後にかけるので、ほかの段にいても先頭へ移し、空いた段は捨てる。
    """
    pins = list(dict.fromkeys(pinned))
    if not pins:
        return [list(r) for r in rows]
    rest = [[r for r in row if r not in pins] for row in rows]
    first = pins + (rest[0] if rest else [])
    return [first] + [row for row in rest[1:] if row]


def active_pins(pinned, left, known):
    """配置に使う pinned と、警告の行のリストを返す。

    left と同じ役割（設定の誤り）と、kitty にいない役割は外して続ける（並べ替え全体を止めるほどではないため）。
    """
    pins, notes = [], []
    for role in dict.fromkeys(pinned):
        if role == left:
            notes.append(f"view.pinned の {role} は左の枠（--left / view.left）と同じなので、右には置かない（設定を見直す）")
        elif role not in known:
            notes.append(f"view.pinned の {role} が kitty に見つからないので、置かずに続ける")
        else:
            pins.append(role)
    return pins, notes


def parse_rows(spec):
    """"a,b,c/d,e" → [["a","b","c"],["d","e"]]。空の段は捨てる。"""
    return [[r.strip() for r in row.split(",") if r.strip()] for row in spec.split("/") if row.strip()]


def validate(left, rows, known):
    """配置できない指定なら ValueError。known は kitty にいる role の集合。"""
    seen = set()
    for row in rows:
        if not row:
            raise ValueError("空の段がある")
        for role in row:
            if role == left:
                raise ValueError(f"{role} は左の枠に固定なので右には置けない")
            if role in seen:
                raise ValueError(f"{role} が 2 回出てくる")
            seen.add(role)
    missing = (seen | {left}) - set(known)
    if missing:
        raise ValueError("kitty に見つからない: " + ", ".join(sorted(missing)))


def plan(left, rows, main_roles):
    """操作の列を返す。main_roles はいま main タブにいる role（left を含む）。

    操作: ("park", role) 標準タブへ下げる / ("bring", role) main へ持ってくる（前のペインの右に入る）
          ("focus", role) / ("rotate",) / ("bias", percent)
    """
    ops = [("park", r) for r in main_roles if r != left]
    if not rows:
        return ops + [("focus", left)]
    # 1. 左と右の境目
    ops += [("focus", left), ("bring", rows[0][0]), ("focus", left), ("bias", left_percent(rows))]
    return ops + build_rows(rows) + [("focus", left)]


def build_rows(rows):
    """rows[0][0] だけがその場所（統括の右、またはタブにひとり）にいる状態から、残りを持ってきて段を組み、
    段の高さと段の中の幅を等分にする操作の列（plan と tab_plan で共通）。"""
    ops = []
    # 2. 段を縦に積む（各段の先頭だけ）
    for i in range(1, len(rows)):
        ops += [("focus", rows[i - 1][0]), ("bring", rows[i][0]), ("focus", rows[i][0]), ("rotate",)]
    # 3. 段の高さをそろえる（段の中を埋める前に。埋めると先頭のすぐ外側の分割が変わる）
    for i in range(len(rows) - 1):
        ops += [("focus", rows[i][0]), ("bias", round(100 / (len(rows) - i)))]
    # 4. 段の中を左から埋め、幅をそろえる
    for row in rows:
        for j in range(1, len(row)):
            ops += [("focus", row[j - 1]), ("bring", row[j])]
        for j in range(len(row) - 1):
            ops += [("focus", row[j]), ("bias", round(100 / (len(row) - j)))]
    return ops


def tab_rows(tab, fraction):
    """統括のいないタブのペインを段（上から）× 横（左から）の window id のリストにする（read_rows の id 版）。

    role の無いペインも数える（並べ直すだけで、どのペインもタブから出さないので、役割で呼ぶ必要が無い）。
    overlay（claude-show の画像など）は重ねた先と一緒に動くので数えない。上端の y が同じペインを同じ段とみなす。
    """
    skip = overlay_ids(tab)
    cells = []
    for w in tab.get("windows") or []:
        if w.get("id") in skip:
            continue
        x, y, _, _ = fraction(tab, w["id"])
        cells.append((round(y, 2), x, w["id"]))
    rows, last_y = [], None
    for y, _x, wid in sorted(cells):
        if y != last_y:
            rows.append([])
            last_y = y
        rows[-1].append(wid)
    return rows


def tab_plan(rows, back=None):
    """統括のいないタブ（キーを押したペインのタブ）を rows の形に組み直す操作の列。

    統括の列が無いので、rows[0][0]（左上のペイン）をタブに残し、ほかを ("stash", x) で作業用のタブへ一時的に
    移してから build_rows で組み直す（残すペインが無いとタブが消えるため 1 つは残す）。最後に ("focus-id", back)
    で入力先を押したペインへ戻す。ペインが 1 つ以下なら並べ直すものが無いので空。
    """
    flat = [r for row in rows for r in row]
    if len(flat) < 2:
        return []
    ops = [("stash", r) for r in flat[1:]] + build_rows(rows)
    if back is not None:
        ops.append(("focus-id", back))
    return ops


def side_slot(tab, fraction, max_rows=None):
    """統括のいないタブ（standby）に 1 人足す場所。(隣にするペインの window id, "vsplit"／"hsplit", 下の段へ動かすか)。

    前にあるペインを割ると、そのペインだけが細かく割れて段が増えていくので、足す相手を選ぶ:
    - 段が max_rows（view.max_rows。None は上限なし）より少なければ、下に段を足す。最後の段が 1 人ならそのペインを
      上下に割る。2 人以上なら、1 人を割っても段にならないので、いったん右端に足して「下の段へ動かす」を True にする
      （layout_action move_to_screen_edge bottom。動かせなくても、右端に足しただけの崩れない形で残る）。
    - 段が足りていれば、人数の少ない段（同じなら上）の右端に足す。段の切り直しはしない。
    ペインが 1 つも無ければ None。位置の読めないタブは KeyError・ValueError（tab_rows と同じ）。
    """
    rows = tab_rows(tab, fraction)
    if not rows:
        return None
    if max_rows is None or len(rows) < max_rows:
        last = rows[-1]
        return (last[0], "hsplit", False) if len(last) == 1 else (last[-1], "vsplit", True)
    return min(rows, key=len)[-1], "vsplit", False


def rows_even(tab, fraction, slack=0.02):
    """段の高さと、段の中の幅がそろっているか（等分のあとの確認。splits の木の形によっては等分にしてもそろわない）。"""
    rows = tab_rows(tab, fraction)
    if sum(map(len, rows)) < 2:
        return True  # 1 つだけのタブの木は片側が空で、割合が半分に読める
    for row in rows:
        for wid in row:
            _x, _y, w, h = fraction(tab, wid)
            if abs(w - 1 / len(row)) > slack or abs(h - 1 / len(rows)) > slack:
                return False
    return True


def is_stack(tab):
    """タブが stack レイアウト（ユーザーが toggle_layout stack で入力中のペインを最大化している）か。"""
    return str(tab.get("layout") or "").partition(":")[0] == "stack"


def stack_plan(left, rows, tab_roles, front=None, remove=None):
    """統括のタブが最大化中（stack）のときの操作の列。足すのと明示の remove だけで、並べ替えはしない。

    利用者の決定「最大化しているときはpaneの追加だけしてもらって、再レイアウトは自分でキーで打つ、でいいんですが」。
    stack の間は splits の木が ls に出ず段を読めないので、段の入れ替え・rotate・bias は送らない。
    - ("add", role): rows にいて統括のタブにいない役を、統括のタブへ移す（--stay-in-tab で、利用者のいるタブを変えない）。
      kitty は移したペインをタブの入力先にする（stack ではそれが前に出る）ので、移すたびに
      ("front", window id) で、最大化して見えていたペインへ戻す（front が None なら戻さない）。
    - ("park", role): remove の役を standby へ下げる（統括のタブにいるときだけ）。
    tab_roles はいま統括のタブにいる役（left を除く）。
    """
    ops = []
    for row in rows:
        for role in row:
            if role == left or role in tab_roles:
                continue
            ops.append(("add", role))
            if front is not None:
                ops.append(("front", front))
    if remove is not None and remove != left and remove in tab_roles:
        ops.append(("park", remove))
    return ops


def overlay_ids(tab):
    """タブの中の overlay（claude-show の画像など）の window id。

    overlay は重ねた先のペインと同じ window group に入り、kitten @ ls ではふつうのペインと同じように
    並ぶ（role も無い）。並べ替えの対象から外すのに使う。

    group の並びの順は当てにならない（kitty 0.51 で overlay が先頭に来る group を計測した）ので、
    window が 2 つ以上の group では role（user_vars の role）を持つ window を本体とし、残りを overlay とする。
    - role を持つものがちょうど 1 つ: それが本体。
    - role を持つものが無い（作業用のターミナルなど、role の無いペインに重ねたとき）: id のいちばん小さいものが本体
      （重ねる方があとに作られ、kitty の window id は増えるだけなので）。統括のタブの並べ替えは role の無いペインも
      window id で呼んで並べるので、並びの順で決めると overlay を本体と取り違える。
    - 2 つ以上（どれが本体か決められない）: 従来どおり先頭を本体にする（今まで動いていた形を変えない）。
    """
    groups = ((tab.get("layout_state") or {}).get("all_windows") or {}).get("window_groups") or []
    has_role = set()
    for w in tab.get("windows") or []:
        uv = w.get("user_vars") if isinstance(w, dict) else None
        if isinstance(uv, dict) and uv.get("role"):
            has_role.add(w.get("id"))
    out = set()
    for g in groups:
        ids = g.get("window_ids") or []
        if len(ids) < 2:
            continue
        roled = [i for i in ids if i in has_role]
        main = roled[0] if len(roled) == 1 else ids[0] if roled else min(ids)
        out.update(i for i in ids if i != main)
    return out


# --- claude-view hot: 注目のペインを統括の右の 2 列目に縦 100% で出す（kitty の tall レイアウト） ---
# kitty.conf の enabled_layouts に tall:bias=60;full_size=2 がある前提（full_size は enabled_layouts に書いたときだけ効き、
# goto_layout の引数では効かない。kitty 0.51 で計測）。tall ではタブの window group の並び（ls の
# layout_state.all_windows.window_groups）がそのまま列の順になる: 0 番が左の列、1 番が 2 列目、2 番以降が右の列に積まれる。

def tab_groups(tab):
    """タブの window group を列の順に [[window id, …], …] で返す。"""
    groups = ((tab.get("layout_state") or {}).get("all_windows") or {}).get("window_groups")
    if groups is None:
        groups = [{"window_ids": g.get("windows") or []} for g in tab.get("groups") or []]
    return [list(g.get("window_ids") or []) for g in groups]


def base_window(tab, wid):
    """overlay（claude-show の画像など）の id なら、重ねた先の本体の id にする。本体ならそのまま。"""
    skip = overlay_ids(tab)
    if wid not in skip:
        return wid
    for ids in tab_groups(tab):
        if wid in ids:
            return next((i for i in ids if i not in skip), wid)
    return wid


def find_window(osw_list, target):
    """target（window id の数字か role）→ (本体の window id, タブ)。見つからなければ None。"""
    want = int(target) if str(target).isdigit() else None
    for osw in osw_list:
        for tab in osw.get("tabs") or []:
            skip = overlay_ids(tab)
            for w in tab.get("windows") or []:
                if want is not None and w.get("id") == want:
                    return base_window(tab, want), tab
                if want is None and w.get("id") not in skip and (w.get("user_vars") or {}).get("role") == target:
                    return w["id"], tab
    return None


def role_window(tab, role):
    """タブの中の role の本体の window id（いなければ None）。"""
    skip = overlay_ids(tab)
    return next((w["id"] for w in tab.get("windows") or []
                 if w.get("id") not in skip and (w.get("user_vars") or {}).get("role") == role), None)


def tab_lead(tab, left, leads):
    """そのタブの統括の役割（いなければ None）。

    left（view.left / --left）がいればそれ。いなければ leads（view.leads）のうち、そのタブにいる最初のもの。
    1 つの kitty にプロジェクトごとのタブがあり、それぞれに統括がいる使い方のため（利用者の要望「タブごとに統括を
    持てるようにしてほしい」）。leads の役がタブに 2 つ以上いても、統括は並びの先の 1 つだけ（ほかはふつうの役）。
    """
    skip = overlay_ids(tab)
    roles = {(w.get("user_vars") or {}).get("role") for w in tab.get("windows") or [] if w.get("id") not in skip}
    return lead_of_roles(roles - {None}, left, leads)


def lead_of_roles(roles, left, leads):
    """役割の集まり（1 つのタブの本体のペインの役割）の統括（いなければ None）。tab_lead と名簿の leads が使う。

    left がいればそれ。いなければ leads のうち left でなく、集まりにいる最初のもの。
    """
    roles = set(roles or ())
    if left in roles:
        return left
    return next((r for r in leads or () if r != left and r in roles), None)


def lead_notes(leads, left):
    """view.leads の中で left と同じ役（設定の誤り。left として扱うので leads としては外す）の注意の行。"""
    return [f"view.leads の {r} は左の枠（--left / view.left）と同じなので、leads としては使わない（設定を見直す）"
            for r in dict.fromkeys(leads or ()) if r == left]


def column_of(tab, wid):
    """tall の列の順での wid の group の番号（無ければ None）。"""
    return next((i for i, ids in enumerate(tab_groups(tab)) if wid in ids), None)


def is_hot(tab, wid, left_id):
    """tall で、統括が 0 番（左の列）、wid が 1 番（統括のすぐ右の 2 列目）にいる。"""
    return tab.get("layout") == "tall" and column_of(tab, left_id) == 0 and column_of(tab, wid) == 1


def focused_window(osw_list):
    """いま入力先の window id（kitty にフォーカスが無ければ、前面の OS 窓の表示中のタブの入力先）。"""
    for key in ("is_focused", "is_active"):
        for osw in osw_list:
            if not osw.get(key):
                continue
            for tab in osw.get("tabs") or []:
                if tab.get("is_active"):
                    w = next((w for w in tab.get("windows") or [] if w.get("is_active")), None)
                    if w:
                        return w["id"]
    return None
