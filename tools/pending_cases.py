#!/usr/bin/env python3
"""判断待ちの判定の例（tests/fixtures/pending_judge_cases.json）を、実際の判定器に流して合否を出す。

  tools/pending_cases.py [--prompt-file F] [--model M] [--runs N] [--jobs J] [--case ID ...]

指示文（lib/pending_prompt.txt）を直すときに使う（docs/pending.md の「指示文を直すとき」）。判定は揺れるので、
例ごとに N 回（既定 4）流す。呼び方は本番と同じ（lib/pending.py の build_message と run_judge。cwd は空の一時フォルダ）。
トークンを使うので、単体テストからは呼ばない（単体テストは check の判定と例の形だけを見る）。
終了コード: 0 = 全部正解、1 = 外れか判定器の失敗がある、2 = 引数かファイルが正しくない。
"""
import argparse
import concurrent.futures as cf
import json
import os
import re
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
import pending as P  # noqa: E402

CASES = ROOT / "tests" / "fixtures" / "pending_judge_cases.json"


def check(expect, items):
    """判定器の一覧が例の expect に合うか。(合否, 理由)。"""
    must = expect.get("must") or []
    why = [f"欠け: {m}" for m in must if not any(re.search(m, x) for x in items)]
    forbid = expect.get("forbid")
    if forbid:
        why += [f"出てはいけない行: {x}" for x in items if re.search(forbid, x)]
    if expect.get("only_must"):
        why += [f"ほかの行: {x}" for x in items if not any(re.search(m, x) for m in must)
                and not (forbid and re.search(forbid, x))]
    return not why, why


def load(path=CASES):
    return json.loads(Path(path).read_text(encoding="utf-8"))["cases"]


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--prompt-file", help="指示文のファイル（既定 lib/pending_prompt.txt）")
    ap.add_argument("--model", default="haiku")
    ap.add_argument("--runs", type=int, default=4)
    ap.add_argument("--jobs", type=int, default=4)
    ap.add_argument("--case", nargs="*", help="流す例の id（既定は全部）")
    ap.add_argument("--cases-file", default=str(CASES))
    a = ap.parse_args(argv)
    try:
        cases = load(a.cases_file)
        conf = P.merge_pending_judge({"model": a.model, "prompt_file": a.prompt_file})
    except (OSError, ValueError, KeyError) as e:
        print(f"pending_cases: {e}", file=sys.stderr)
        return 2
    if a.case:
        cases = [c for c in cases if c["id"] in a.case]
    if not cases or a.runs < 1:
        print("pending_cases: 流す例が無い", file=sys.stderr)
        return 2
    with tempfile.TemporaryDirectory(prefix="pending-cases-") as cwd:
        def one(c):
            try:
                items = P.run_judge(conf, P.build_message(c["prev"], c["turn"]), dict(os.environ), cwd)
            except ValueError as e:
                return c["id"], False, [f"判定器の失敗: {e}"], None
            ok, why = check(c["expect"], items)
            return c["id"], ok, why, items
        jobs = [c for c in cases for _ in range(a.runs)]
        with cf.ThreadPoolExecutor(max(1, a.jobs)) as ex:
            results = list(ex.map(one, jobs))
    total = 0
    for c in cases:
        rs = [r for r in results if r[0] == c["id"]]
        good = sum(1 for r in rs if r[1])
        total += good
        print(f"{c['id']}: {good}/{len(rs)}")
        for _, ok, why, items in rs:
            if not ok:
                print(f"    外れ: {'; '.join(why)[:300]}")
    print(f"合計: {total}/{len(results)}")
    return 0 if total == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
