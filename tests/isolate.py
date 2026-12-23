"""試験が、動いている本物の KWin・kitty に届かないようにする（import するだけで効く）。

差し替えが足りない試験でも、ユーザーの画面の窓を動かしたり、本物の kitty に話しかけたりしないため。tests/run.py と、直接
動かせるどの *_test.py も、ほかの import より先に読む。環境変数を写して子プロセスを起こす試験にも効く。
偽の qdbus・kitty を使う試験は、その試験の中で自分の値を決める。
"""
import atexit
import os
import shutil
import tempfile

NOWHERE = "/nonexistent/claude-kitty-test"
os.environ["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={NOWHERE}"  # KWin・通知など、session bus の全部
os.environ["CLAUDE_KITTY_QDBUS"] = f"{NOWHERE}/qdbus"
for _name in ("KITTY_LISTEN_ON", "KITTY_WINDOW_ID"):
    os.environ.pop(_name, None)
# KITTY_LISTEN_ON が無いと、XDG_RUNTIME_DIR の kitty-* を探しに行く。並べて流すときの担当（tests/parallel.py）は
# もう自分の置き場を持っているので、そのまま使う
if not os.environ.get("CLAUDE_KITTY_TEST_RUNTIME"):
    _run = tempfile.mkdtemp(prefix="claude-kitty-test-run-")
    os.environ["XDG_RUNTIME_DIR"] = os.environ["CLAUDE_KITTY_TEST_RUNTIME"] = _run
    atexit.register(shutil.rmtree, _run, True)
