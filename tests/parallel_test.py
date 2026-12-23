#!/usr/bin/env python3
"""tests/parallel.py（テストを分けて並べて流す仕組み）の単体テスト。

  python3 tests/parallel_test.py

一時の場所に小さなテストのスクリプトを置いて、tests/run.py と同じ入口（parallel.main）で動かし、出力と終了コードを見る。
"""
import isolate  # noqa: F401  本物の KWin・kitty に届かないように、ほかより先に
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import parallel as P  # noqa: E402

HEAD = f"""import os, signal, sys, time, unittest
sys.path.insert(0, {str(HERE)!r})
import parallel
WORKER = "--worker" in sys.argv
"""
GOOD = "".join(f"""
class T{c}(unittest.TestCase):
""" + "".join(f"    def test_{i}(self): pass\n" for i in range(6)) for c in "ABC")


class Script(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.d = Path(self.tmp.name)

    def run_script(self, body, *args, flags=()):
        f = self.d / "run.py"
        f.write_text(HEAD + body + '\nif __name__ == "__main__":\n    parallel.main()\n', encoding="utf-8")
        env = dict(os.environ, TMPDIR=str(self.d), PYTHONIOENCODING="utf-8", NO_COLOR="1")
        r = subprocess.run([sys.executable, *flags, str(f), *args], env=env, capture_output=True, text=True, encoding="utf-8",
                           timeout=60)
        self.assertEqual([p.name for p in self.d.glob("ckt-*")], [])  # 担当の置き場を残さない
        return r

    def test_ok_same_form_and_count_as_serial(self):
        body = GOOD + """
class S(unittest.TestCase):
    @unittest.skip("わけ")
    def test_skip(self): pass
    @unittest.expectedFailure
    def test_xfail(self): self.fail()
"""
        out = [self.run_script(body, "--jobs", n) for n in ("1", "3")]
        for r in out:
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertRegex(r.stderr, r"\nRan 20 tests in [\d.]+s\n\nOK \(skipped=1, expected failures=1\)\n$")
        self.assertEqual(sorted(out[0].stderr.splitlines()[0]), sorted(out[1].stderr.splitlines()[0]))  # 点の数も同じ

    def test_failures_are_readable_and_nonzero(self):
        r = self.run_script(GOOD + """
class Bad(unittest.TestCase):
    def test_fail(self):
        print("途中の出力")
        self.assertEqual("左", "右")
    def test_error(self): raise RuntimeError("こわれた")
    def test_sub(self):
        for i in (1, 2):
            with self.subTest(i=i): self.assertEqual(i, 1)
    @unittest.expectedFailure
    def test_unexpected(self): pass
class BadClass(unittest.TestCase):
    @classmethod
    def setUpClass(cls): raise RuntimeError("支度の失敗")
    def test_x(self): pass
""", "--jobs=3")
        self.assertEqual(r.returncode, 1)
        for text in ("FAIL: test_fail (", "'左' != '右'", "ERROR: test_error (", "RuntimeError: こわれた", "(i=2)", "途中の出力",
                     "支度の失敗"):
            self.assertIn(text, r.stderr)
        self.assertNotIn("(i=1)", r.stderr)
        self.assertRegex(r.stderr, r"\nFAILED \(failures=2, errors=2, unexpected successes=1\)\n$")
        self.assertNotIn("流すはず", r.stderr)  # setUpClass の失敗で流れなかった test_x は、件数の食い違いに数えない

    def test_worker_death_fails(self):
        # 流している最中に死ぬ（終了コード 0 でも・シグナルでも）。死んだテストの名前が出て、残りはほかの担当が流す
        for how, text in (("os._exit(0)", "終了コード 0"), ("os._exit(7)", "終了コード 7"),
                          ("os.kill(os.getpid(), signal.SIGKILL)", "SIGKILL")):
            with self.subTest(how=how):
                r = self.run_script(GOOD + f"""
class Die(unittest.TestCase):
    def test_a(self): print("最後の言葉", flush=True); {how}
    def test_b(self): pass
class Late(unittest.TestCase):
    def test_c(self): time.sleep(1)
""", "--jobs", "2")
                self.assertEqual(r.returncode, 1, r.stderr)
                self.assertIn("ERROR: test_a (", r.stderr)
                self.assertIn(text, r.stderr)
                self.assertIn("最後の言葉", r.stderr)
                self.assertRegex(r.stderr, r"\nRan 21 tests in [\d.]+s\n\nFAILED \(errors=1\)\n$")

    def test_death_is_seen_while_a_forked_child_lives(self):
        # テストが fork した子が管を持ったまま残っていても、担当の死亡に気付く
        r = self.run_script(GOOD + """
class Die(unittest.TestCase):
    def test_a(self):
        if os.fork() == 0:
            time.sleep(4); os._exit(0)
        os._exit(7)
""", "--jobs", "2")
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn("終了コード 7", r.stderr)

    def test_all_workers_dead_or_dead_at_start(self):
        for body in (GOOD + "\nif WORKER: sys.exit(5)\n",                          # 読み込みの途中
                     GOOD.replace("pass", "os._exit(5) if WORKER else None")):     # どのテストでも死ぬ
            r = self.run_script(body, "--jobs", "2")
            self.assertEqual(r.returncode, 1, r.stderr)
            self.assertIn("終了コード 5", r.stderr)
            self.assertIn("流すはずの 18 件に対して", r.stderr)
            self.assertIn("流れなかった: __main__.TC.test_5", r.stderr)

    def test_count_mismatch_fails(self):
        for body, text in (
                ("\nif WORKER: del TB.test_3\n", "担当のプロセスにこのテストが無い"),
                # 担当が 1 件を黙って落とす
                ("""
if WORKER:
    real = parallel.unittest.TestSuite.addTest
    parallel.unittest.TestSuite.addTest = lambda s, t: None if str(t).startswith("test_3 ") and "TB" in str(t) else real(s, t)
""", "")):
            r = self.run_script(GOOD + body, "--jobs", "2")
            self.assertEqual(r.returncode, 1, r.stderr)
            self.assertIn(text, r.stderr)
            self.assertIn("流すはずの 18 件に対して、結果は 17 件\n流れなかった: __main__.TB.test_3", r.stderr)

    def test_same_id_different_tests_fail(self):
        # 関数の中で作った同じ名前のクラス: 直列なら両方流れて落ちる。分けると片方しか流れないので、OK にしない
        r = self.run_script(GOOD + """
def make(ok):
    class T(unittest.TestCase):
        def test_x(self): self.assertTrue(ok)
    return T
X1, X2 = make(False), make(True)
""", "--jobs", "2")
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn("同じ id の別のテスト", r.stderr)
        self.assertIn("make.<locals>.T.test_x", r.stderr)
        r = self.run_script(GOOD + "\nAlias = TA\n", "--jobs", "2", "TA", "Alias", "TA.test_1")  # 同じテストを 2 回以上は、よい
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Ran 13 tests", r.stderr)

    def test_setup_skip_is_same_as_serial(self):
        many = "".join(f"    def test_{i}(self): self.fail()\n" for i in range(9))
        for body in (f"""
class S(unittest.TestCase):
    @classmethod
    def setUpClass(cls): raise unittest.SkipTest("わけ")
{many}""", """
def setUpModule(): raise unittest.SkipTest("わけ")
"""):
            tails = []
            for n in ("1", "3"):
                r = self.run_script(GOOD + body, "--jobs", n)
                self.assertEqual(r.returncode, 0, r.stderr)
                tails.append(re.sub(r" in [\d.]+s", "", r.stderr[r.stderr.index("\nRan "):]))
            self.assertEqual(tails[0], tails[1])
            self.assertIn("OK (skipped=1)", tails[0])

    def test_class_fixtures_run_for_every_chunk(self):
        # 同じ担当が同じクラスの続きを受け取っても、tearDownClass のあとの setUpClass を飛ばさない
        r = self.run_script("""
class F(unittest.TestCase):
    @classmethod
    def setUpClass(cls): cls.up = True
    @classmethod
    def tearDownClass(cls): cls.up = False
""" + "".join(f"    def test_{i:02d}(self): self.assertTrue(self.up)\n" for i in range(20)), "--jobs", "2")
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_stalled_test_is_named(self):
        body = GOOD + "\nparallel.STALL = 0.5\nclass Slow(unittest.TestCase):\n    def test_z(self): time.sleep(%s)\n"
        r = self.run_script(body % 2, "--jobs", "2")
        self.assertEqual(r.returncode, 0, r.stderr)  # 出すだけで、止めない・落とさない
        self.assertRegex(r.stderr, r"まだ終わらない。担当のプロセス \d（pid \d+）: __main__\.Slow\.test_z")

    def test_interrupt_names_running_tests(self):
        r = self.run_script(GOOD + """
class Slow(unittest.TestCase):
    def test_z(self):
        time.sleep(0.7)
        os.kill(os.getppid(), signal.SIGINT)
        time.sleep(30)
""", "--jobs", "2")
        self.assertNotEqual(r.returncode, 0)
        self.assertRegex(r.stderr, r"止めたときに流していた。担当のプロセス \d（pid \d+）: __main__\.Slow\.test_z")

    def test_warning_options_reach_workers(self):
        body = GOOD + """
import warnings
class Warn(unittest.TestCase):
    def test_w(self): warnings.warn("古い", UserWarning)
"""
        self.assertEqual(self.run_script(body, "--jobs", "2").returncode, 0)
        r = self.run_script(body, "--jobs", "2", flags=("-W", "error::UserWarning"))
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn("ERROR: test_w (", r.stderr)

    def test_unittest_arguments(self):
        r = self.run_script(GOOD, "-v", "--jobs", "2", "TA", "TB.test_1")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(re.findall(r"\.\.\. ok$", r.stderr, re.M)), 7)
        self.assertIn("Ran 7 tests", r.stderr)
        r = self.run_script(GOOD, "TA.test_1")  # 少しだけなら分けない
        self.assertEqual((r.returncode, "Ran 1 test in" in r.stderr), (0, True), r.stderr)
        r = self.run_script(GOOD, "--jobs", "2", "TA", "Nothing")  # 無い名前
        self.assertEqual(r.returncode, 1)
        self.assertIn("Nothing", r.stderr)
        self.assertIn("Ran 7 tests", r.stderr)
        for bad in (["--jobs"], ["--jobs", "0"], ["--jobs=x"]):
            r = self.run_script(GOOD, *bad)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("--jobs", r.stderr)

    def test_failfast_is_not_a_count_mismatch(self):
        r = self.run_script(GOOD.replace("pass", "self.fail('x')"), "-f", "--jobs", "2")
        self.assertEqual(r.returncode, 1)
        self.assertNotIn("流すはず", r.stderr)

    def test_each_worker_has_its_own_places(self):
        r = self.run_script("".join(f"""
class T{c}(unittest.TestCase):
    def test_env(self):
        import tempfile
        time.sleep(0.5)  # 1 つの担当が全部を取らないように
        print("ENV", tempfile.gettempdir(), *(os.environ[k] for k in sorted(parallel.XDG)))
        for k in parallel.XDG: self.assertEqual(os.listdir(os.environ[k]), [])
""" for c in "ABC"), "--jobs", "3")
        self.assertEqual(r.returncode, 0, r.stderr)
        rows = [x.split()[1:] for x in r.stderr.splitlines() if "ENV" in x]
        self.assertEqual(len(rows), 3, r.stderr)
        flat = [p for row in rows for p in row]
        self.assertEqual(len(flat), 3 * (1 + len(P.XDG)))
        self.assertEqual(len(set(flat)), len(flat))


class Pure(unittest.TestCase):
    def test_default_jobs(self):
        self.assertEqual([P.default_jobs(n) for n in (1, 2, 4, 8, 16, 32, 128)], [1, 2, 2, 4, 8, 8, 8])

    def test_take_jobs(self):
        self.assertEqual(P.take_jobs(["-v", "--jobs", "3", "A.b"]), (3, ["-v", "A.b"]))
        self.assertEqual(P.take_jobs(["--jobs=1"]), (1, []))
        self.assertEqual(P.take_jobs(["-k", "x"]), (None, ["-k", "x"]))

    def test_how_ended(self):
        self.assertEqual(P.how_ended(0), "")
        self.assertIn("終了コード 3", P.how_ended(3))
        self.assertIn("SIGKILL", P.how_ended(-9))
        self.assertIn("シグナル 40", P.how_ended(-40))  # 名前の無いリアルタイムシグナル

    def test_tally(self):
        self.assertEqual(P.tally(["a", "b", "b"], ["b", "a", "b"]), [])
        self.assertEqual(P.tally(["a", "b", "b"], ["b", "a"])[1:], ["流れなかった: b"])
        self.assertEqual(P.tally(["a"], ["a", "a"])[1:], ["余分に流れた: a"])

    def test_chunks_keep_every_test_once(self):
        tests = [t for c in (Pure, Script) for t in P.flatten(unittest.defaultTestLoader.loadTestsFromTestCase(c))]
        got = P.chunks(tests, size=3)
        self.assertEqual([i for ids in got for i in ids], [t.id() for t in tests])
        self.assertLessEqual(max(map(len, got)), 3)
        self.assertTrue(all(len({i.rsplit(".", 1)[0] for i in ids}) == 1 for ids in got))
        self.assertEqual(sorted(map(tuple, P.chunks(tests, 3, first=("x", Pure.__module__)))), sorted(map(tuple, got)))


if __name__ == "__main__":
    unittest.main()
