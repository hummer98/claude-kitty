"""テストを複数のプロセスに分けて並べて流す（標準ライブラリだけ。tests/run.py が使う）。

    python3 tests/run.py                  既定の数（default_jobs）に分ける
    python3 tests/run.py --jobs 1         分けずに、このプロセスで順に流す（今までと同じ流れ方）
    python3 tests/run.py --jobs 4 -v …    ほかの引数は unittest のものがそのまま通る

- 親は何を流すかを決めて（引数の読み方は unittest のまま）、テストを少しずつ担当のプロセスに渡す。担当は同じ
  スクリプトを --worker で起こしたもの。結果は 1 件ごとに受け取り、親の unittest の結果に足す（出す形は unittest のまま）。
- 担当ごとに TMPDIR と XDG_* を分ける（テストどうしが、同じ置き場・ロック・記録でぶつからないように）。HOME は分けない
  （git の設定などを読むテストがあるため。順に流すときと同じ）。
- 渡したテストが 1 件ずつ返ってきたかを最後に照らす。足りない・多い・担当が途中で死んだときは、エラーにする
  （流れなかったテストがあるのに OK と出さないため）。
- setUpClass・setUpModule は、渡すかたまりごとに走る（同じクラスが 2 つ以上の担当に分かれることがあるため）。
"""
import collections
import json
import os
import selectors
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import warnings
from pathlib import Path

MAX_JOBS = 8          # 既定の上限（ほかの作業も動いているマシンを埋め尽くさない）
SERIAL_UPTO = 20      # --jobs が無いとき、これ以下の件数なら分けない（担当を起こす方が高くつく）
CHUNK = 4             # 1 回に渡す件数（同じクラスの続きだけ。大きくすると、最後に 1 つの担当だけが残りやすい）
STALL = 120.0         # 担当から知らせがこの秒数来なければ、流しているテストの名前を出す（止めはしない）
EXIT_WAIT = 30.0      # 流し終えた担当が終わるのを待つ秒数
XDG = {"XDG_RUNTIME_DIR": "run", "XDG_STATE_HOME": "state", "XDG_CONFIG_HOME": "config",
       "XDG_DATA_HOME": "data", "XDG_CACHE_HOME": "cache"}


def default_jobs(cpus=None):
    """既定の並べる数。CPU の半分まで、上限 MAX_JOBS。2 つ以上あれば 2 は使う。"""
    if cpus is None:
        try:
            cpus = len(os.sched_getaffinity(0))
        except (AttributeError, OSError):  # macOS には無い
            cpus = os.cpu_count() or 1
    return 1 if cpus < 2 else min(MAX_JOBS, max(2, cpus // 2))


def take_jobs(args):
    """引数から --jobs N（--jobs=N）を抜く。(N か None, 残りの引数)。"""
    jobs, rest, it = None, [], iter(args)
    for a in it:
        if a == "--jobs":
            val = next(it, "")
        elif a.startswith("--jobs="):
            val = a.split("=", 1)[1]
        else:
            rest.append(a)
            continue
        if not val.isdigit() or int(val) < 1:
            raise ValueError(f"--jobs には 1 以上の整数を書く: {val!r}")
        jobs = int(val)
    return jobs, rest


def flatten(suite):
    for t in suite:
        if isinstance(t, unittest.TestSuite):
            yield from flatten(t)
        else:
            yield t


def load_index(module):
    """({テストの id: テスト}, 重なった id)（スクリプトの全部のテスト）。親と担当が、同じテストを id で指すため。"""
    tests = list(flatten(unittest.defaultTestLoader.loadTestsFromModule(sys.modules[module])))
    return {t.id(): t for t in tests}, clashes(tests)


def clashes(tests):
    """別のテストなのに同じ id のもの（関数の中で作った同じ名前のクラスなど）。id で渡すと片方しか流れない。
    同じクラスの同じテストが 2 回あるだけ（A と A.test_x を両方指定したときなど）は数えない。"""
    seen, bad = {}, set()
    for t in tests:
        first = seen.setdefault(t.id(), t)
        if type(first) is not type(t) or vars(first) != vars(t):
            bad.add(t.id())
    return bad


def chunks(tests, size=CHUNK, first=()):
    """同じクラスの続きを size 件ずつに分けた id の並びのリスト。first のモジュールのものを先に置く
    （長いテストが最後に残って、1 つの担当だけを待つのを減らす）。"""
    out, cls = [], None
    for t in tests:
        if type(t) is not cls or len(out[-1][1]) >= size:
            cls = type(t)
            out.append((cls.__module__, []))
        out[-1][1].append(t.id())
    rank = {m: i for i, m in enumerate(first)}
    out.sort(key=lambda c: rank.get(c[0], len(rank)))  # 同じ順位の中の並びは変わらない
    return [ids for _, ids in out]


def how_ended(rc):
    """終了コードの説明（0 なら空）。"""
    if rc >= 0:
        return f"終了コード {rc} で終わった" if rc else ""
    try:
        name = signal.Signals(-rc).name
    except ValueError:  # リアルタイムシグナルの大部分には名前が無い
        name = str(-rc)
    return f"シグナル {name} で死んだ"


def tally(want, got):
    """渡した id と返ってきた id の数の食い違いを書いた行のリスト（合っていれば空）。"""
    w, g = collections.Counter(want), collections.Counter(got)
    lines = [f"流れなかった: {i}" for i in (w - g).elements()] + [f"余分に流れた: {i}" for i in (g - w).elements()]
    return [f"流すはずの {len(want)} 件に対して、結果は {len(got)} 件"] + lines if lines else []


# ---- 担当の側 ----------------------------------------------------------------------


class Recorder(unittest.TestResult):
    """1 件ごとの結果を、親に送る形にまとめる。"""

    def __init__(self, send, log, **kw):
        super().__init__(**kw)
        self.send, self.log = send, log
        self.current, self.events = None, []
        self.begin([])

    def begin(self, ids):
        """かたまりを流し始める。前のかたまりと同じクラスでも、setUpClass からやり直す（終わりに tearDownClass を済ませて
        いるため。unittest は、直前のクラスと同じなら setUpClass を呼ばない）。"""
        self._previousTestClass, self._moduleSetUpFailed = None, False
        self.left, self.setup_ended = list(ids), False

    def startTest(self, test):
        super().startTest(test)
        self.current, self.events, self.t0 = test, [], time.perf_counter()
        self.started(test)
        self.send({"start": test.id()})

    def stopTest(self, test):
        super().stopTest(test)
        took = time.perf_counter() - self.t0
        self.send({"done": test.id(), "events": self.events, "time": took, "out": self.output()})
        self.current = None

    def started(self, test):
        if test.id() in self.left:
            self.left.remove(test.id())

    def not_run(self):
        """setUpClass・setUpModule が失敗か SkipTest で終わったために、始まらなかったテストの id（unittest の決まりどおりで、
        落としたのではない）。"""
        return self.left if self.setup_ended else []

    def output(self):
        """前に読んだあとに標準出力・標準エラーに出たもの（テストの子のプロセスの分も）。"""
        for f in (sys.stdout, sys.stderr):
            f.flush()
        return self.log.read().decode("utf-8", "replace")

    def note(self, kind, test, text=""):
        if self.current is not None:
            self.events.append([kind, None if test is self.current else str(test), text])
        elif isinstance(test, unittest.TestCase):
            # startTest を呼ばずに飛ばす版の Python（3.12.1）でも、1 件に数える
            self.started(test)
            self.send({"start": test.id()})
            self.send({"done": test.id(), "events": [[kind, None, text]], "time": 0.0, "out": self.output()})
        else:  # setUpClass・setUpModule などの失敗か SkipTest（テスト 1 件の結果ではない）
            self.setup_ended |= str(test).startswith("setUp")
            self.send({"extra": [kind, str(test), text]})

    def addSuccess(self, test):
        self.note("success", test)

    def addError(self, test, err):
        self.note("error", test, self._exc_info_to_string(err, test))

    def addFailure(self, test, err):
        self.note("failure", test, self._exc_info_to_string(err, test))

    def addSubTest(self, test, subtest, err):
        if err is not None:
            kind = "failure" if issubclass(err[0], test.failureException) else "error"
            self.note(kind, subtest, self._exc_info_to_string(err, test))

    def addSkip(self, test, reason):
        self.note("skip", test, reason)

    def addExpectedFailure(self, test, err):
        self.note("xfail", test, self._exc_info_to_string(err, test))

    def addUnexpectedSuccess(self, test):
        self.note("xpass", test)


def worker(module, rfd, wfd):
    """親から id の並びを受け取っては流す。rfd が閉じたら終わる（親が死んだときも）。"""
    for fd in (rfd, wfd):
        os.set_inheritable(fd, False)  # テストの子のプロセスに渡すと、担当が死んでも親から見て閉じない

    def send(msg):
        data = json.dumps(msg).encode() + b"\n"
        while data:
            data = data[os.write(wfd, data):]

    with os.fdopen(rfd, "rb") as tasks:
        conf = json.loads(tasks.readline())
        index, _ = load_index(module)
        with open(conf["log"], "rb") as log, warnings.catch_warnings():
            if conf["warnings"]:
                warnings.simplefilter(conf["warnings"])
            res = Recorder(send, log)
            res.buffer, res.tb_locals = conf["buffer"], conf["tb_locals"]
            send({"idle": True, "not_run": []})
            for line in tasks:
                suite, ids = unittest.TestSuite(), json.loads(line)
                for i in ids:
                    if i in index:
                        suite.addTest(index[i])
                    else:
                        send({"extra": ["error", i, "担当のプロセスにこのテストが無い\n"]})
                res.begin(i for i in ids if i in index)
                suite(res)
                send({"idle": True, "not_run": res.not_run()})
    os.close(wfd)  # 残ったスレッドなどで終われないときも、親が「流し終えた」と分かるように


# ---- 親の側 ------------------------------------------------------------------------


class Named:
    """結果の持ち主の名前だけを表すもの（subTest・担当そのものなど、テスト 1 件ではないもの）。"""

    def __init__(self, name):
        self.name = name

    def __str__(self):
        return self.name

    id = __str__

    def shortDescription(self):
        return None


class Result(unittest.TextTestResult):
    """担当が文字にして送ってきた traceback を、そのまま載せる。"""

    def _exc_info_to_string(self, err, test):
        return err if isinstance(err, str) else super()._exc_info_to_string(err, test)

    def add(self, kind, who, text):
        if kind == "success":
            self.addSuccess(who)
        elif kind == "xpass":
            self.addUnexpectedSuccess(who)
        else:
            {"failure": self.addFailure, "error": self.addError, "skip": self.addSkip,
             "xfail": self.addExpectedFailure}[kind](who, text)

    def take(self, test, msg):
        self.startTest(test)
        for kind, name, text in msg["events"]:
            self.add(kind, test if name is None else Named(name), text)
        self.stopTest(test)
        if hasattr(self, "addDuration"):  # 3.12 から（--durations）
            self.addDuration(test, msg["time"])


class Worker:
    def __init__(self, n, base, conf):
        self.n, self.ids, self.running, self.closed = n, [], None, False
        self.heard = self.told = time.monotonic()  # 最後に知らせが来た・固まっていると出した時刻
        tmp, xdg = base / f"w{n}", base / f"x{n}"
        env = dict(os.environ, TMPDIR=str(tmp))
        for d in (tmp, xdg):
            d.mkdir(mode=0o700)
        for key, sub in XDG.items():
            (xdg / sub).mkdir(mode=0o700)
            env[key] = str(xdg / sub)
        self.log = base / f"log{n}"
        child_r, self.w = os.pipe()
        self.r, child_w = os.pipe()
        try:
            with open(self.log, "ab") as log:
                self.proc = subprocess.Popen(
                    [sys.executable, *(f"-W{o}" for o in sys.warnoptions), os.path.abspath(sys.argv[0]),
                     "--worker", str(child_r), str(child_w)], env=env,
                    stdin=subprocess.DEVNULL, stdout=log, stderr=log, pass_fds=(child_r, child_w))
        finally:
            os.close(child_r)
            os.close(child_w)
        os.set_blocking(self.r, False)
        self.buf = b""
        self.send(dict(conf, log=str(self.log)))

    def send(self, obj):
        try:
            os.write(self.w, json.dumps(obj).encode() + b"\n")
        except BrokenPipeError:
            pass  # 死んでいる。読む側で見つける

    def give(self, ids):
        self.ids = list(ids)
        self.send(ids)

    def close(self):
        """もう渡さない（担当は読み終わって終わる）。"""
        if not self.closed:
            os.close(self.w)
            self.closed = True

    def read(self):
        """(届いた知らせのリスト, 閉じたか)。"""
        eof = False
        while True:
            try:
                data = os.read(self.r, 65536)
            except BlockingIOError:
                break
            if not data:
                eof = True
                break
            self.buf += data
        *lines, self.buf = self.buf.split(b"\n")
        return [json.loads(x) for x in lines], eof

    def end(self, wait):
        """終わるのを待つ（待っても終わらなければ止める）。終わり方がおかしければその説明。"""
        self.close()
        try:
            rc = self.proc.wait(wait)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
            return f"流し終えたのに {wait:.0f} 秒待っても終わらないので止めた"
        return how_ended(rc)

    def doing(self):
        now = time.monotonic()
        return f"担当のプロセス {self.n}（pid {self.proc.pid}）: {self.running}（{now - self.heard:.0f} 秒）"

    def tail(self):
        return self.log.read_bytes()[-4000:].decode("utf-8", "replace")


class ParallelSuite:
    """TextTestRunner に渡す 1 つのテストに見せる。呼ばれると、担当に分けて流し、結果を result に足す。"""

    def __init__(self, tests, jobs, module, conf, first=()):
        self.tests, self.jobs, self.module, self.conf, self.first = tests, jobs, module, conf, first

    def countTestCases(self):
        return len(self.tests)

    def __call__(self, result):
        index, bad = load_index(self.module)
        bad = sorted((bad | clashes(self.tests)) & {t.id() for t in self.tests})
        if bad:
            result.addError(Named("テストの id の検査"), "同じ id の別のテストがある（分けて流すと片方しか流れない）。"
                            "クラスの名前を変える:\n" + "\n".join(bad) + "\n")
        # 読み込めなかった名前（unittest が作る失敗のテスト）などは担当が知らないので、ここで流す
        for t in [t for t in self.tests if t.id() not in index]:
            if not result.shouldStop:
                t(result)
        todo = [t for t in self.tests if t.id() in index]
        queue, got = collections.deque(chunks(todo, first=self.first)), []
        base = Path(tempfile.mkdtemp(prefix="ckt-"))  # 短く（中に置く socket のパスは 104〜108 バイトまで）
        workers, sel = [], selectors.DefaultSelector()
        self.extras = set()
        try:
            for n in range(min(self.jobs, len(queue))):
                w = Worker(n, base, self.conf)
                workers.append(w)
                sel.register(w.r, selectors.EVENT_READ, w)
            live = set(workers)
            while live:
                ready = {key.data for key, _ in sel.select(0.5)}
                # テストが fork した子が管を持ったままだと閉じないので、プロセスそのものも見る
                for w in sorted(ready | {w for w in live if w.proc.poll() is not None}, key=lambda w: w.n):
                    dead = w.proc.poll() is not None  # 読む前に見る（見たあとに書かれた分を落とさない）
                    msgs, eof = w.read()
                    if msgs:
                        w.heard = w.told = time.monotonic()
                    for m in msgs:
                        self.handle(w, m, index, queue, result, got)
                    if eof or dead:
                        sel.unregister(w.r)
                        live.discard(w)
                        self.finish(w, index, queue, result, got)
                for w in live:
                    if w.running and time.monotonic() - w.told > STALL:
                        w.told = time.monotonic()
                        sys.stderr.write(f"\nまだ終わらない。{w.doing()}\n")
                        sys.stderr.flush()
        except KeyboardInterrupt:
            sys.stderr.write("".join(f"\n止めたときに流していた。{w.doing()}" for w in workers if w.running) + "\n")
            raise
        finally:
            for w in workers:
                w.close()
                if w.proc.poll() is None:
                    w.proc.terminate()
                    w.end(5)
                os.close(w.r)
            sel.close()
            shutil.rmtree(base, True)
        if not result.shouldStop:  # -f・Ctrl-C（-c）で途中でやめたときは、足りなくて当たり前
            bad = tally([t.id() for t in todo], got)
            if bad:
                result.addError(Named("流した件数の検査"), "\n".join(bad) + "\n")

    def handle(self, w, m, index, queue, result, got):
        if "start" in m:
            w.running = m["start"]
        elif "done" in m:
            w.running = None
            if m["done"] in w.ids:
                w.ids.remove(m["done"])
            got.append(m["done"])
            if m["out"]:
                sys.stderr.write(m["out"])
                sys.stderr.flush()
            result.take(index[m["done"]], m)
        elif "extra" in m:
            kind, name, text = m["extra"]
            if (kind, name, text) not in self.extras:  # setUpClass の結果は、かたまりの数だけ来る。直列と同じく 1 回にする
                self.extras.add((kind, name, text))
                result.add(kind, Named(name), text)
        else:
            got.extend(m["not_run"])
            w.ids = []
            if queue and not result.shouldStop:
                w.give(queue.popleft())
            else:
                w.close()

    def finish(self, w, index, queue, result, got):
        """担当の管が閉じた。流し終えて普通に終わったのでなければ、エラーにする。"""
        asked = w.closed
        why = w.end(EXIT_WAIT)
        if asked and not why:
            return
        why = f"担当のプロセス {w.n} が{'' if asked else '途中で'}{why or '終わった（終了コード 0）'}\n--- 出力の末尾 ---\n{w.tail()}\n"
        if w.running is None:
            result.add("error", Named(f"担当のプロセス {w.n}"), why)
        else:  # 流していたテストのエラーにする
            got.append(w.running)
            w.ids = [i for i in w.ids if i != w.running]
            result.take(index[w.running], {"events": [["error", None, why]], "time": 0.0})
        if w.ids:
            queue.appendleft(w.ids)  # まだ始めていなかった分は、ほかの担当に回す（誰も残っていなければ件数の検査で分かる）


def runner_class(jobs, module, first=()):
    class Runner(unittest.TextTestRunner):
        resultclass = Result

        def run(self, test):
            tests = list(flatten(test)) if isinstance(test, unittest.TestSuite) else [test]
            n = jobs or (1 if len(tests) <= SERIAL_UPTO else default_jobs())
            if n > 1 and len(tests) > 1:
                conf = {"buffer": self.buffer, "tb_locals": self.tb_locals, "warnings": self.warnings}
                test = ParallelSuite(tests, n, module, conf, first)
            return super().run(test)
    return Runner


def main(module="__main__", first=()):
    """unittest.main の代わり。first は、先に流すモジュールの名前（時間のかかるもの）。"""
    if len(sys.argv) == 4 and sys.argv[1] == "--worker":
        worker(module, int(sys.argv[2]), int(sys.argv[3]))
        sys.exit(0)
    try:
        jobs, rest = take_jobs(sys.argv[1:])
    except ValueError as e:
        sys.exit(f"{os.path.basename(sys.argv[0])}: {e}")
    if "-h" in rest or "--help" in rest:
        print(f"--jobs N   N 個のプロセスに分けて流す（1 なら分けない。既定は CPU の半分までで上限 {MAX_JOBS}、"
              f"{SERIAL_UPTO} 件以下なら 1）\n")
    res = unittest.main(module=module, argv=[sys.argv[0]] + rest, verbosity=1, exit=False,
                        testRunner=runner_class(jobs, module, first)).result
    # 3.12 からの unittest は、1 件も流れなければ、失敗があっても 5 で終わる（担当が全部すぐ死んだときなど）。失敗は必ず 1 にする
    if not res.wasSuccessful():
        sys.exit(1)
    sys.exit(5 if sys.version_info >= (3, 12) and not res.testsRun and not res.skipped else 0)
