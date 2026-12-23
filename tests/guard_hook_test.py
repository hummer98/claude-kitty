#!/usr/bin/env python3
"""claude-guard の単体テスト。python3 tests/guard_hook_test.py（標準ライブラリだけ）"""
import isolate  # noqa: F401  本物の KWin・kitty に届かないように、ほかより先に
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
import guardhook as gh  # noqa: E402

BIN = ROOT / "bin" / "claude-guard"


def fake_probe(process=False, command=False, calls=None, unless=False):
    class P:
        @staticmethod
        def process(pats):
            if calls is not None:
                calls.append(("process", tuple(pats)))
            return process

        @staticmethod
        def command(argv, timeout):
            if calls is not None:
                calls.append(("command", tuple(argv)))
            return command

        @staticmethod
        def unless(argv, timeout):
            if calls is not None:
                calls.append(("unless", tuple(argv), timeout))
            return unless
    return P


class Base(unittest.TestCase):
    """偽の HOME（中に /home → /var/home に当たるシンボリックリンク）、設定、状態の置き場所を作る。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name)
        self.real_home = t / "var" / "home" / "u"
        self.shared_dir = self.real_home / "app" / "shared" / "files"
        (self.shared_dir / "m1").mkdir(parents=True)
        (self.real_home / "dev" / "m1").mkdir(parents=True)
        (t / "home").symlink_to(t / "var" / "home")       # /home → /var/home の形
        self.link_home = t / "home" / "u"
        self.run_dir = t / "run"
        self.run_dir.mkdir()
        self.cfg = t / "config.json"
        self.env = {"HOME": str(self.real_home), "XDG_RUNTIME_DIR": str(self.run_dir), "CLAUDE_KITTY_CONFIG": str(self.cfg)}
        self.write_config(self.default_guards())

    def tearDown(self):
        self.tmp.cleanup()

    def default_guards(self):
        return {
            "app-running": {
                "process": "^\\./fullscreen-app",
                "paths": ["~/app/shared/files"],
                "commands": [{"program": "^svcctl(\\.py)?$", "value_options": ["--owner"],
                              "block": ["deploy", "scale", "backup", {"sub": "config", "if_any": ["--set"]},
                                        {"sub": "reset", "unless_any": ["--list", "--dry-run"]}]}],
                "allow_commands": [{"regex": "^svcctl(\\.py)? .*deploy .*--dry-run"}],
                "message": "{name} の後で。",
            },
            "deploy": {
                "paths": ["~/svc/deploy"],
                "commands": ["git push", {"regex": "^deploy\\.sh\\b"}],
                "allow_commands": ["git push --dry-run"],
                "message": "デプロイ中: {reason}",
            },
            "device-test": {
                "command": ["test", "-e", "/nonexistent"],
                "paths": ["~/lab/config"],
            },
        }

    def write_config(self, guards, other=None):
        data = dict(other or {"view": {"left": "main"}})
        data["guard_hook"] = {"guards": guards}
        self.cfg.write_text(json.dumps(data))

    def hook_input(self, tool, tool_input, cwd=None, session="s-other"):
        return {"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": tool_input,
                "cwd": cwd or str(self.real_home), "session_id": session}

    def bash(self, command, cwd=None, probe=None, session="s-other", env=None):
        data = self.hook_input("Bash", {"command": command}, cwd, session)
        return gh.evaluate(data, env or self.env, probe or fake_probe(process=True))

    def write(self, path, tool="Write", cwd=None, probe=None):
        key = "notebook_path" if tool == "NotebookEdit" else "file_path"
        data = self.hook_input(tool, {key: path}, cwd)
        return gh.evaluate(data, self.env, probe or fake_probe(process=True))


class NotRunning(Base):
    """働いていなければ、どの例も止めない。"""

    CASES = ["git -C {m} merge main", "cd {m}/m1 && git pull", "rm -rf {m}/m1", "echo x > {m}/m1/a.cfg",
             "mkdir {m}/new", "svcctl.py --owner me deploy v1", "python3 tools/svcctl.py scale 4"]

    def test_bash_cases_pass(self):
        calls = []
        for c in self.CASES:
            self.assertIsNone(self.bash(c.format(m=self.shared_dir), probe=fake_probe(calls=calls)), c)
        self.assertTrue(calls)       # 候補があれば条件は調べる

    def test_write_passes(self):
        self.assertIsNone(self.write(str(self.shared_dir / "m1" / "a.cfg"), probe=fake_probe()))

    def test_no_candidate_no_probe(self):
        calls = []
        self.assertIsNone(self.bash("ls -la && git status", probe=fake_probe(process=True, calls=calls)))
        self.assertEqual(calls, [])  # 止める候補が無ければ pgrep を呼ばない


class Paths(Base):
    def test_edit_write_notebook_blocked(self):
        for tool in ("Edit", "Write", "NotebookEdit", "MultiEdit"):
            r = self.write(str(self.shared_dir / "m1" / "a.cfg"), tool=tool)
            self.assertIsNotNone(r, tool)
            self.assertIn("[claude-guard]", r)
            self.assertIn("app-running", r)

    def test_write_elsewhere_passes(self):
        self.assertIsNone(self.write(str(self.real_home / "dev" / "m1" / "a.cfg")))

    def test_home_symlink_form(self):
        self.assertIsNotNone(self.write(str(self.link_home / "app" / "shared" / "files" / "m1" / "a.cfg")))

    def test_relative_path_with_cwd(self):
        self.assertIsNotNone(self.write("m1/a.cfg", cwd=str(self.shared_dir)))
        self.assertIsNotNone(self.write("../files/m1/a.cfg", cwd=str(self.shared_dir / "m1")))
        self.assertIsNone(self.write("m1/a.cfg", cwd=str(self.real_home / "dev")))

    def test_root_itself_and_prefix_sibling(self):
        self.assertIsNotNone(self.bash(f"rm -rf {self.shared_dir}"))
        self.assertIsNone(self.write(str(self.shared_dir) + "_backup/x"))   # files_backup は別のフォルダ


class BashWrites(Base):
    def test_git_under_files(self):
        for c in ("merge main", "pull", "commit -m x", "checkout .", "reset --hard", "rebase main",
                  "cherry-pick abc", "stash pop", "stash"):
            self.assertIsNotNone(self.bash(f"git -C {self.shared_dir}/m1 {c}"), c)
            self.assertIsNotNone(self.bash(f"cd {self.shared_dir}/m1 && git {c}"), c)

    def test_git_reads_pass(self):
        for c in ("status", "log --oneline", "diff", "stash list", "show HEAD", "add -n ."):
            self.assertIsNone(self.bash(f"cd {self.shared_dir}/m1 && git {c}"), c)

    def test_git_elsewhere_passes(self):
        self.assertIsNone(self.bash(f"cd {self.real_home}/dev/m1 && git pull && git merge x && git commit -m y"))
        self.assertIsNone(self.bash("cd ~/dev/m1 && git reset --hard"))

    def test_cd_tilde_and_home_var(self):
        self.assertIsNotNone(self.bash("cd ~/app/shared/files/m1 && git pull"))
        self.assertIsNotNone(self.bash("cd $HOME/app/shared/files && mkdir x"))
        self.assertIsNotNone(self.bash("D=~/app/shared/files; cd \"$D\" && rm a"))
        self.assertIsNotNone(self.bash(f"cd {self.link_home}/app/shared/files/m1; git merge x"))

    def test_relative_cd_chain(self):
        self.assertIsNotNone(self.bash("cd app && cd shared/files && mv a b"))
        self.assertIsNone(self.bash("cd app/shared/files && cd ~/dev && mv a b"))

    def test_file_ops(self):
        m = self.shared_dir
        for c in (f"mkdir -p {m}/new", f"mv {m}/m1 {m}/m2", f"rm {m}/m1/a", f"cp ~/dev/m1/a.cfg {m}/m1/",
                  f"ln -s ~/dev/m1 {m}/m3", f"rsync -a ~/dev/m1/ {m}/m1/", f"touch {m}/x",
                  f"tar xzf ~/a.tgz -C {m}", f"cd {m} && tar -xf ~/a.tar", f"unzip ~/a.zip -d {m}",
                  f"cd {m} && unzip ~/a.zip", f"sed -i s/a/b/ {m}/m1/a.cfg", f"find {m} -name '*.bak' -delete",
                  f"echo hi | tee {m}/x"):
            self.assertIsNotNone(self.bash(c), c)

    def test_copy_out_is_read(self):
        m = self.shared_dir
        for c in (f"cp -r {m}/m1 ~/dev/", f"rsync -a {m}/m1/ ~/dev/m1/", f"tar czf ~/b.tgz -C {m} m1",
                  f"unzip -l ~/a.zip", f"sed -n 1,5p {m}/m1/a.cfg", f"cat {m}/m1/a.cfg", f"ls {m}",
                  f"grep -r x {m}", f"find {m} -name '*.cfg'"):
            self.assertIsNone(self.bash(c), c)

    def test_redirects(self):
        m = self.shared_dir
        self.assertIsNotNone(self.bash(f"echo x > {m}/m1/a.cfg"))
        self.assertIsNotNone(self.bash(f"echo x >> {m}/m1/a.cfg"))
        self.assertIsNotNone(self.bash(f"cd {m}/m1 && echo x>a.cfg"))
        self.assertIsNotNone(self.bash(f"cat > {m}/m1/a.cfg <<'EOF'\ndon't\nEOF"))
        self.assertIsNone(self.bash(f"cd {m}/m1 && ls 2>&1 > /dev/null"))
        self.assertIsNone(self.bash(f"cat {m}/m1/a.cfg > ~/dev/out.txt 2>/dev/null"))

    def test_heredoc_body_is_not_a_command(self):
        self.assertIsNone(self.bash(f"cat <<EOF > ~/dev/x\nrm -rf {self.shared_dir}\nEOF\necho ok"))

    def test_bash_c_and_wrappers(self):
        self.assertIsNotNone(self.bash(f"bash -c 'cd {self.shared_dir} && git pull'"))
        self.assertIsNotNone(self.bash(f"timeout 30 env A=1 rm -r {self.shared_dir}/m1"))
        self.assertIsNotNone(self.bash(f"(cd {self.shared_dir}/m1; git stash pop)"))

    def test_broken_quotes_are_split_roughly(self):
        self.assertIsNotNone(self.bash(f"rm -rf {self.shared_dir}/m1 'unclosed"))
        self.assertIsNone(self.bash("echo 'unclosed"))


class ShellForms(Base):
    """レビューで見つかった穴と誤検出の回帰テスト。"""

    def test_fd_numbers_are_not_arguments(self):
        m = self.shared_dir
        for c in (f"cp a {m}/ 2>&1", f"cp ~/dev/a {m}/ 2>/dev/null", f"rsync -a ~/dev/ {m}/ 2>&1"):
            self.assertIsNotNone(self.bash(c), c)
        for c in (f"cd {m} && rm ~/dev/x 2>/dev/null", f"cd {m} && mkdir -p ~/dev/x 2>&1",
                  f"cd {m} && cp ~/dev/a ~/dev/b 2>/dev/null", f"cd {m} && ls 2> ~/dev/err"):
            self.assertIsNone(self.bash(c), c)

    def test_hash_inside_word_is_not_comment(self):
        m = self.shared_dir
        for c in (f"echo a#b; rm -rf {m}/m1", f"curl http://x/#a; rm -rf {m}/m1", f"git log --format=%H#x; rm -rf {m}/m1"):
            self.assertIsNotNone(self.bash(c), c)
        self.assertIsNone(self.bash(f"ls  # rm -rf {m}/m1"))
        self.assertIsNone(self.bash(f"echo '# x'; ls {m}"))

    def test_compound_statements(self):
        m = self.shared_dir
        for c in (f"if true; then rm -rf {m}/m1; fi", f"for f in a b; do rm {m}/$f; done",
                  f"while false; do mkdir {m}/x; done", f"{{ rm -rf {m}/m1; }}", f"! rm -rf {m}/m1",
                  f"x=`rm -rf {m}/m1`", f"if [ -d x ]; then echo; else mv {m}/a {m}/b; fi"):
            self.assertIsNotNone(self.bash(c), c)
        self.assertIsNone(self.bash(f"for f in {m}/*; do echo $f; done"))

    def test_git_global_options_with_prefix_rule(self):
        gh.write_state(self.env, "deploy", "on", 10, "r")
        p = fake_probe()
        for c in ("git -C ~/dev push", "git -c x=y push origin", "git --no-pager push"):
            self.assertIsNotNone(self.bash(c, probe=p), c)
        self.assertIsNone(self.bash("git -C ~/dev push --dry-run", probe=p))

    def test_allow_commands_keep_path_reasons(self):
        gh.write_state(self.env, "deploy", "on", 10, "r")
        r = self.bash(f"git push --dry-run > {self.real_home}/svc/deploy/a", probe=fake_probe())
        self.assertIsNotNone(r)

    def test_shell_combined_flags(self):
        for c in (f"bash -lc 'rm -rf {self.shared_dir}/m1'", f"sh -ec 'cd {self.shared_dir}; git pull'"):
            self.assertIsNotNone(self.bash(c), c)

    def test_wrapper_flags(self):
        self.assertIsNotNone(self.bash(f"env -i rm -rf {self.shared_dir}/m1"))
        self.assertIsNotNone(self.bash("python3 -X dev svcctl.py deploy a"))
        self.assertIsNotNone(self.bash(f"sudo -u me rm {self.shared_dir}/x"))

    def test_more_git_writes(self):
        m = self.shared_dir
        for c in ("bisect start", "submodule update", "sparse-checkout set x", "checkout-index -a", "read-tree -u HEAD",
                  "format-patch HEAD~1", "archive -o x.zip HEAD"):
            self.assertIsNotNone(self.bash(f"cd {m}/m1 && git {c}"), c)
        self.assertIsNotNone(self.bash(f"GIT_WORK_TREE={m}/m1 git reset --hard"))
        for c in ("submodule status", "read-tree HEAD", "archive HEAD", "add -A", "branch -a", "tag"):
            self.assertIsNone(self.bash(f"cd {m}/m1 && git {c}"), c)

    def test_git_clone_value_options(self):
        # 回帰: clone の値をとるオプション（--branch master）の値を元、元を行き先と読み、保護した所から外へ写すのを止めていた
        m, out = self.shared_dir / "m1", self.real_home / "dev" / "wt"
        for opts in ("-q --branch master", "--branch=master", "-b master", "-bmaster", "-qb master", "-qbmaster",
                     "--depth 1", "--bra master", "-o up -c core.x=1 --filter blob:none", "--reference ~/dev/m1",
                     "-j 4 --shallow-since 2020-01-01 --revision v1", "--no-template --single-branch", "-- "):
            self.assertIsNone(self.bash(f"git clone {opts} {m} {out}"), opts)
            self.assertIsNotNone(self.bash(f"git clone {opts} ~/dev/m1 {m}/new"), opts)
        self.assertIsNone(self.bash(f"git clone {m} {out}"))
        self.assertIsNotNone(self.bash(f"cd {m} && git clone -b master ~/dev/m1"))   # 行き先なしは cwd の下
        self.assertIsNone(self.bash(f"cd {m} && git clone -b master ~/dev/m1 ~/dev/x"))

    def test_git_clone_init_git_dir_options(self):
        m = self.shared_dir
        for opts in (f"--separate-git-dir {m}/g", f"--separate-git-dir={m}/g", f"--sep {m}/g", f"--template {m}/t",
                     f"--template={m}/t"):
            self.assertIsNotNone(self.bash(f"git clone {opts} ~/dev/m1 ~/dev/wt"), opts)
            self.assertIsNotNone(self.bash(f"git init {opts} ~/dev/wt"), opts)
        self.assertIsNone(self.bash("git clone --separate-git-dir ~/dev/g ~/dev/m1 ~/dev/wt"))
        self.assertIsNotNone(self.bash(f"git clone --sep={m}/g ~/dev/m1 ~/dev/wt"))
        # GIT_DIR / --git-dir の場所にもリポジトリを作る
        self.assertIsNotNone(self.bash(f"GIT_DIR={m}/g git init ~/dev/x"))
        self.assertIsNotNone(self.bash(f"git --git-dir={m}/g init ~/dev/x"))
        self.assertIsNone(self.bash("GIT_DIR=~/dev/g git init ~/dev/x"))
        self.assertIsNone(self.bash(f"cd {m} && git init ~/dev/x"))     # cwd だけなら行き先で決める

    def test_git_clone_attached_and_unknown_values(self):
        m = self.shared_dir
        for opts in ("-ccore.x=1", "-nb x", "-qj4"):
            self.assertIsNone(self.bash(f"git clone {opts} {m} ~/dev/wt"), opts)
            self.assertIsNotNone(self.bash(f"git clone {opts} ~/dev/m1 {m}/x"), opts)
        # 知らない値をとるオプション（--future v）で行き先がずれても、後ろの引数を全部見る
        self.assertIsNotNone(self.bash(f"git clone --future v ~/dev/m1 {m}/x"))
        self.assertIsNotNone(self.bash(f"git init --future v {m}/x"))

    def test_git_format_patch_o_inside_other_short_options(self):
        # 回帰: -Sfoo / -Gbo の中の o を -o と読み、前の -o <保護> を上書きして通していた
        m = self.shared_dir
        for extra in ("-Sfoo", "-Gbo"):
            self.assertIsNotNone(self.bash(f"cd ~/dev/m1 && git format-patch -o {m}/p {extra} HEAD~1"), extra)
            self.assertIsNotNone(self.bash(f"cd ~/dev/m1 && git format-patch {extra} -o {m}/p HEAD~1"), extra)
            self.assertIsNone(self.bash(f"cd ~/dev/m1 && git format-patch -o ~/dev/p {extra} HEAD~1"), extra)
        self.assertIsNotNone(self.bash(f"cd ~/dev/m1 && git format-patch -ko {m}/p HEAD~1"))    # 本当の -o のまとまり
        self.assertIsNotNone(self.bash(f"cd ~/dev/m1 && git archive -9o{m}/a.tar HEAD"))
        self.assertIsNone(self.bash("cd ~/dev/m1 && git archive -9 HEAD"))                      # 標準出力へ

    def test_git_clone_init_work_tree_and_git_dir_separately(self):
        # 回帰: GIT_WORK_TREE / --work-tree が保護した所で GIT_DIR / --git-dir が外だと、最後の値だけを見て通していた
        m = self.shared_dir
        for sub in ("clone ~/dev/m1 ~/dev/out", "init ~/dev/out"):
            for pre in (f"GIT_WORK_TREE={m}/w GIT_DIR=~/dev/x git", f"GIT_DIR={m}/g GIT_WORK_TREE=~/dev/w git",
                        f"git --work-tree={m}/w --git-dir=~/dev/x", f"git --git-dir={m}/g --work-tree ~/dev/w"):
                self.assertIsNotNone(self.bash(f"{pre} {sub}"), f"{pre} {sub}")
            self.assertIsNone(self.bash(f"GIT_WORK_TREE=~/dev/w GIT_DIR=~/dev/x git {sub}"), sub)

    def test_git_clone_init_dash_c_only_moves_cwd(self):
        # 回帰: -C を GIT_DIR などと同じく「明示した場所」と数え、-C <保護> で外へ clone するのを止めていた
        m = self.shared_dir
        self.assertIsNone(self.bash(f"git -C {m} clone -b master ~/dev/src ~/dev/out"))
        self.assertIsNone(self.bash(f"git -C {m} init ~/dev/out"))
        self.assertIsNotNone(self.bash(f"git -C {m} clone -b master ~/dev/src out"))     # 相対は -C の下
        self.assertIsNotNone(self.bash(f"git -C {m} init"))
        self.assertIsNotNone(self.bash(f"git -C ~/dev clone ~/dev/src ../app/shared/files/x"))

    def test_git_worktree_prune_lock_unlock_pass(self):
        # prune / lock / unlock / list は .git の管理情報だけを書く。守るのは作業ファイルなので、cwd が保護した所でも通す
        m = self.shared_dir
        for c in ("prune", "prune -n", "prune --expire now", "lock ~/dev/wt", "lock --reason r ~/dev/wt",
                  f"lock {m}/wt", f"unlock {m}/wt", "unlock ~/dev/wt", "list --porcelain"):
            self.assertIsNone(self.bash(f"cd {m}/m1 && git worktree {c}"), c)
            self.assertIsNone(self.bash(f"cd ~/dev/m1 && git worktree {c}"), c)

    def test_git_archive_format_patch_output_forms(self):
        m = self.shared_dir
        for c in (f"archive -o{m}/a.tar HEAD", f"archive --out={m}/a.tar HEAD", f"archive --output {m}/a.tar HEAD",
                  f"format-patch -o{m}/p HEAD~1", f"format-patch --output-dir {m}/p HEAD~1",
                  f"format-patch -o {m}/p HEAD~1"):
            self.assertIsNotNone(self.bash(f"cd ~/dev/m1 && git {c}"), c)
        self.assertIsNone(self.bash("cd ~/dev/m1 && git archive -o~/dev/a.tar HEAD"))
        self.assertIsNone(self.bash(f"cd {m}/m1 && git format-patch -o ~/dev/p HEAD~1"))

    def test_git_init_value_options(self):
        # init -b main <dir> の main を行き先と読むと、保護した <dir> を通してしまう
        m = self.shared_dir
        for opts in ("-b main", "--initial-branch main", "--initial-branch=main", "-qb main", "--object-format sha256"):
            self.assertIsNotNone(self.bash(f"git init {opts} {m}/new"), opts)
            self.assertIsNone(self.bash(f"git init {opts} ~/dev/new"), opts)
        self.assertIsNotNone(self.bash(f"cd {m} && git init -b main"))

    def test_git_worktree_branch_options(self):
        m = self.shared_dir
        for opts in ("-b feat", "-B feat", "--orphan -b feat", "--orphan", "--lock --reason r", "-f --detach",
                     "-bfeat", "-qb feat", "--reason=r --lock", "--rea r --lock"):
            self.assertIsNotNone(self.bash(f"cd ~/dev/m1 && git worktree add {opts} {m}/wt"), opts)
            self.assertIsNone(self.bash(f"cd {m}/m1 && git worktree add {opts} ~/dev/wt"), opts)   # 場所だけでは止めない
            self.assertIsNone(self.bash(f"cd ~/dev/m1 && git worktree add {opts} ~/dev/wt"), opts)
        self.assertIsNotNone(self.bash(f"cd ~/dev/m1 && git worktree repair {m}/wt"))
        self.assertIsNotNone(self.bash(f"cd ~/dev/m1 && git worktree repair ~/dev/wt {m}/wt"))
        self.assertIsNone(self.bash(f"cd {m}/m1 && git worktree repair ~/dev/wt"))
        self.assertIsNone(self.bash(f"cd {m}/m1 && git worktree repair"))     # 引数なしは worktree の .git ファイルだけ
        self.assertIsNone(self.bash("cd ~/dev/m1 && git worktree list"))

    def test_git_worktree_add_from_protected_repo_to_outside(self):
        # 回帰: cwd が保護した所というだけで、外へ worktree を作るのを止めていた（-b wt/x は cwd からの相対で保護の中に見える）
        m = self.shared_dir
        self.assertIsNone(self.bash(f"cd {m}/m1 && git worktree add -b wt/x ~/elsewhere/x 0d529a4"))
        self.assertIsNone(self.bash(f"cd {m}/m1 && git worktree add -b wt/x ~/elsewhere/x"))
        self.assertIsNone(self.bash(f"git -C {m}/m1 worktree add ~/dev/wt"))
        self.assertIsNone(self.bash(f"git -C {m}/m1 worktree add -b wt/x ~/dev/wt HEAD~1"))
        # -b の値が保護の中のパスに見える名前でも、行き先が外なら通す
        self.assertIsNone(self.bash("cd ~ && git worktree add -b app/shared/files/x ~/dev/wt"))
        self.assertIsNone(self.bash("cd ~ && git worktree add -B app/shared/files/x ~/dev/wt"))
        self.assertIsNone(self.bash(f"cd ~/dev/m1 && git worktree add -b {m}/x ~/dev/wt"))
        self.assertIsNone(self.bash(f"cd ~ && git worktree add --lock --reason {m}/x ~/dev/wt"))

    def test_git_worktree_add_into_protected(self):
        m = self.shared_dir
        self.assertIsNotNone(self.bash(f"cd ~/dev/m1 && git worktree add {m}/wt"))               # 絶対
        self.assertIsNotNone(self.bash(f"cd ~/dev/m1 && git worktree add ../../app/shared/files/wt"))   # 相対
        self.assertIsNotNone(self.bash(f"cd {m}/m1 && git worktree add ../wt"))                  # 保護の中の相対
        self.assertIsNotNone(self.bash(f"cd {m}/m1 && git worktree add -b wt/x sub/x 0d529a4"))
        self.assertIsNotNone(self.bash(f"git -C {m}/m1 worktree add sub/x"))                     # -C からの相対
        self.assertIsNotNone(self.bash("git -C ~/app/shared worktree add files/wt"))
        self.assertIsNotNone(self.bash(f"cd ~/dev/m1 && git worktree add -- {m}/wt"))
        self.assertIsNotNone(self.bash(f"cd {m}/m1 && git worktree add"))                        # 行き先が読めない: 場所で止める
        self.assertIsNone(self.bash("cd ~/dev/m1 && git worktree add"))
        # 知らない値をとるオプションで行き先が 2 つ目にずれても、パスとしか読めない形なら見る
        self.assertIsNotNone(self.bash(f"cd ~/dev/m1 && git worktree add --future v {m}/wt"))

    def test_git_worktree_remove_move(self):
        m = self.shared_dir
        self.assertIsNone(self.bash(f"cd {m}/m1 && git worktree remove ~/dev/wt"))
        self.assertIsNone(self.bash(f"cd {m}/m1 && git worktree remove -f ~/dev/wt"))
        self.assertIsNotNone(self.bash(f"cd ~/dev/m1 && git worktree remove {m}/wt"))
        self.assertIsNotNone(self.bash(f"cd ~/dev/m1 && git worktree remove --force {m}/wt"))
        self.assertIsNotNone(self.bash(f"cd {m}/m1 && git worktree remove ."))
        self.assertIsNotNone(self.bash(f"cd ~/dev/m1 && git worktree move {m}/wt ~/dev/wt"))     # 元が保護の中
        self.assertIsNotNone(self.bash(f"cd ~/dev/m1 && git worktree move ~/dev/wt {m}/wt"))     # 行き先が保護の中
        self.assertIsNone(self.bash(f"cd {m}/m1 && git worktree move ~/dev/wt ~/dev/wt2"))

    def _fake_worktrees(self):
        """~/dev/repo（メイン）に、保護の中の <保護>/wt と外の ~/dev/wt2 を登録した形を作る（git は使わない）。"""
        m, h = self.shared_dir, self.real_home
        common = h / "dev" / "repo" / ".git"
        for i, wt in (("wt", m / "wt"), ("wt2", h / "dev" / "wt2")):
            (common / "worktrees" / i).mkdir(parents=True)
            (common / "worktrees" / i / "gitdir").write_text(f"{wt}/.git\n")
            (common / "worktrees" / i / "commondir").write_text("../..\n")
            wt.mkdir(parents=True, exist_ok=True)
            (wt / ".git").write_text(f"gitdir: {common}/worktrees/{i}\n")

    def test_git_worktree_remove_move_by_name(self):
        # 回帰: <worktree> は登録した worktree のパスの末尾でも指せる。cwd からの相対に解くだけで、
        # 外の cwd から保護の中の worktree を名前で消す・動かすのを通していた
        self._fake_worktrees()
        for c in ("remove wt", "remove -f wt", "remove wt/", "remove files/wt", "move wt ~/dev/out"):
            self.assertIsNotNone(self.bash(f"cd ~/dev/repo && git worktree {c}"), c)
            self.assertIsNotNone(self.bash(f"cd ~/dev/wt2 && git worktree {c}"), c)       # linked worktree から
            self.assertIsNotNone(self.bash(f"git -C ~/dev/repo worktree {c}"), c)
        for c in ("remove wt2", "remove -f dev/wt2", "move wt2 ~/dev/wt3"):
            self.assertIsNone(self.bash(f"cd ~/dev/repo && git worktree {c}"), c)
        # 回帰: --work-tree / GIT_WORK_TREE で別のリポジトリを指すと、そちらの一覧だけで照らして通していた
        (self.real_home / "dev" / "other" / ".git").mkdir(parents=True)
        for pre in ("git --work-tree=~/dev/other", "GIT_WORK_TREE=~/dev/other git"):
            self.assertIsNotNone(self.bash(f"cd ~/dev/repo && {pre} worktree remove wt"), pre)
        # リポジトリが見つからず照らせないときは、名前の形を止める側
        self.assertIsNotNone(self.bash("cd ~/dev/m1 && git worktree remove wt"))
        self.assertIsNone(self.bash("cd ~/dev/m1 && git worktree remove ~/dev/wt"))

    def test_git_worktree_remove_by_name_relative_gitdir_and_bare(self):
        # --relative-paths の worktree（gitdir が相対）と、--git-dir で bare を指す形
        m, h = self.shared_dir, self.real_home
        bare = h / "dev" / "bare.git"
        (bare / "objects").mkdir(parents=True)
        (bare / "HEAD").write_text("ref: refs/heads/main\n")
        (bare / "worktrees" / "rel").mkdir(parents=True)
        rel = os.path.relpath(m / "rel" / ".git", bare / "worktrees" / "rel")
        (bare / "worktrees" / "rel" / "gitdir").write_text(rel + "\n")
        self.assertIsNotNone(self.bash("git --git-dir=~/dev/bare.git worktree remove rel"))
        self.assertIsNotNone(self.bash("GIT_DIR=~/dev/bare.git git worktree move rel ~/dev/out"))
        self.assertIsNotNone(self.bash("cd ~/dev/bare.git && git worktree remove rel"))
        self.assertIsNone(self.bash("cd ~/dev/bare.git && git worktree remove other"))

    def test_subshell_cd_does_not_leak(self):
        self.assertIsNone(self.bash(f"(cd {self.shared_dir}; ls) ; mkdir ~/dev/x"))
        self.assertIsNone(self.bash(f"(cd {self.shared_dir}; ls) && mkdir x"))
        self.assertIsNotNone(self.bash(f"(cd {self.shared_dir}; mkdir x)"))

    def test_low_items(self):
        m = self.shared_dir
        self.assertIsNone(self.bash(f"cd {m} && unzip -l ~/a.zip"))
        self.assertIsNone(self.bash(f"cd {m}/m1 && git push --help"))
        self.assertIsNotNone(self.bash(f"rsync -a ~/dev/ {m}/ --exclude x"))
        self.assertIsNotNone(self.bash(f"cd {m} && ln -s ~/dev/a"))
        self.assertIsNotNone(self.bash(f"curl -o {m}/x.zip http://e/x"))
        self.assertIsNotNone(self.bash(f"wget -O {m}/x.zip http://e/x"))
        self.assertIsNone(self.bash("curl -o ~/dev/x.zip http://e/x"))


class QuotedText(Base):
    """引用符の中とヒアドキュメントの本文は文字列。止める対象の名前が入っていただけで止めない（回帰: README に
    <<'EOF' で使い方を追記したら、本文の `svcctl deploy` で止められた）。bash が実際に動かすもの（bash -c の中身、
    二重引用符の中と引用しない <<EOF の本文の $(...) と `...`）は今までどおり読む。"""

    def test_quoted_heredoc_body_with_backticks_and_apostrophe(self):
        # 実際に起きた形: 区切りを引用したヒアドキュメント、本文の行頭のバッククォートとアポストロフィ
        cmd = "cd ~/dev && cat >> README.md <<'EOF'\n## 使い方\n`svcctl.py deploy v1` で出す。it's\nEOF\ngit status"
        self.assertIsNone(self.bash(cmd))
        for delim in ("'EOF'", '"EOF"', "\\EOF", "E'O'F"):
            self.assertIsNone(self.bash(f"cat > ~/dev/x <<{delim}\n$(svcctl deploy a)\n`svcctl deploy b`\nEOF"), delim)
        self.assertIsNone(self.bash(f"cat <<'EOF'\nrm -rf {self.shared_dir}\nEOF"))

    def test_strings_are_not_commands(self):
        for c in ('echo "svcctl deploy a"', "printf '%s\\n' 'svcctl deploy a; git push'",
                  'git commit -m "fix: svcctl deploy a; svcctl scale 2"', "echo '$(svcctl deploy a)'",
                  "echo 'it''s'  # don't svcctl deploy a", f'echo "rm -rf {self.shared_dir}"',
                  'git commit -m "$(cat <<\'EOF\'\nrun `svcctl deploy a`\n1) step\nEOF\n)"'):
            self.assertIsNone(self.bash(c), c)

    def test_multiline_string_with_heredoc_marker_hides_nothing(self):
        # 二重引用符の中の << はヒアドキュメントでない。後ろの行のコマンドを本文と取り違えて見逃さない
        self.assertIsNotNone(self.bash('git commit -m "a\nsee <<EOF\n"\nsvcctl deploy a'))
        self.assertIsNone(self.bash('git commit -m "a\nsee <<EOF\n"\necho ok'))

    def test_commands_after_heredoc_still_read(self):
        self.assertIsNotNone(self.bash("cat <<'EOF' > ~/dev/x\nhello\nEOF\nsvcctl deploy a"))
        self.assertIsNotNone(self.bash(f"cat <<'A' <<B\na\nA\nb\nB\nrm -rf {self.shared_dir}/m1"))
        self.assertIsNotNone(self.bash(f"cat <<-EOF\n\tx\n\tEOF\nrm -rf {self.shared_dir}/m1"))

    def test_shell_c_is_still_read(self):
        for c in ('bash -c "svcctl deploy a"', "sh -c 'cd ~ && svcctl deploy a'", 'bash -lc "echo x; svcctl deploy a"',
                  f'bash -c "cat <<\'EOF\'\nx\nEOF\nrm -rf {self.shared_dir}/m1"'):
            self.assertIsNotNone(self.bash(c), c)

    def test_substitutions_inside_strings_are_read(self):
        m = self.shared_dir
        for c in ('echo "$(svcctl deploy a)"', 'echo "`svcctl deploy a`"', 'git commit -m "x $(svcctl deploy a) y"',
                  'echo "$(echo "$(svcctl deploy a)")"', "cat <<EOF\n$(svcctl deploy a)\nEOF",
                  "cat <<EOF\n`svcctl deploy a`\nEOF", "cat <<'A' <<B\na\nA\n$(svcctl deploy a)\nB",
                  "x=$(svcctl deploy a)", f'echo "$(cd {m} && git pull)"'):
            self.assertIsNotNone(self.bash(c), c)
        # 置換の中の cd は外に持ち出さない。置換の後の語は元の字に戻る（パスの判定は前と同じ）
        self.assertIsNone(self.bash(f'echo "$(cd {m}; ls)" && mkdir ~/dev/x'))
        self.assertIsNotNone(self.bash(f'echo x > "{m}/$(date +%s)"'))
        # 引用しない本文の置換は、そのコマンドの cwd で読む
        self.assertIsNotNone(self.bash(f"cd {m}/m1 && cat <<EOF\n$(git pull)\nEOF"))

    def test_heredoc_fed_to_a_shell_is_read(self):
        # 本文を stdin から動かすもの（-c の無いシェル、ssh）は、本文をコマンドとして読む（レビューの指摘）
        m = self.shared_dir
        for c in ("bash <<'EOF'\nsvcctl deploy a\nEOF", "bash -s <<'EOF'\nsvcctl deploy a\nEOF",
                  "sh <<EOF\nsvcctl deploy a\nEOF", "ssh host <<'EOF'\nsvcctl deploy a\nEOF",
                  f"cd {m} && bash <<'EOF'\ngit pull\nEOF", "timeout 5 bash <<'EOF'\nsvcctl deploy a\nEOF"):
            self.assertIsNotNone(self.bash(c), c)
        for c in ("cat <<'EOF'\nsvcctl deploy a\nEOF", "bash -c 'echo hi' <<'EOF'\nsvcctl deploy a\nEOF",
                  "python3 - <<'EOF'\nprint('svcctl deploy a')\nEOF"):
            self.assertIsNone(self.bash(c), c)

    def test_arithmetic_shift_is_not_a_heredoc(self):
        # $((1<<2)) の << をヒアドキュメントとみて、後ろの行を読み飛ばさない（レビューの指摘）
        for c in ('echo "$((1<<2))"\nsvcctl deploy a', "echo $((1<<2))\nsvcctl deploy a",
                  "((x = 1 << 2))\nsvcctl deploy a", 'echo "$(( (1+2) << 1 ))"; svcctl deploy a'):
            self.assertIsNotNone(self.bash(c), c)
        self.assertIsNone(self.bash("echo $((1<<2))"))

    def test_scan_keeps_text_outside_strings(self):
        text, subs = gh.scan("a \"b $(c) d\" <<'E' && f\nbody\nE\ng")
        self.assertEqual(subs, [("c", "$(c)"), ("body\n", "")])      # 置換と、ヒアドキュメントの本文
        self.assertNotIn("body", text)
        self.assertIn("&& f", text)
        self.assertTrue(text.endswith("\ng"))


class Commands(Base):
    def test_program_rule(self):
        for c in ("svcctl.py --owner me deploy v1", "python3 ~/x/tools/svcctl.py --owner=me scale 4",
                  "svcctl backup s1", "svcctl config --set 1,2", "svcctl reset"):
            self.assertIsNotNone(self.bash(c), c)
        for c in ("svcctl.py --owner me status", "svcctl.py ping", "svcctl config", "svcctl reset --list",
                  "svcctl deploy --dry-run s1", "svcctl log --grep backup"):
            self.assertIsNone(self.bash(c), c)

    def road_config(self, entry):
        g = self.default_guards()
        g["app-running"]["commands"].append({"program": "^gamectl(\\.py)?$", "value_options": ["--owner"], "block": [entry]})
        self.write_config(g)
        _, problems = gh.load_guard_config(self.env)
        return problems

    def test_but_if_any(self):
        # 読むだけ（--inspect-node）か --dry-run なら通すが、--engine-check が付けば止める
        problems = self.road_config({"sub": "road", "unless_any": ["--dry-run", "--inspect-node"],
                                     "but_if_any": ["--engine-check"]})
        self.assertEqual(problems, [])
        for c in ("gamectl road --dry-run", "gamectl road --inspect-node 5", "gamectl.py --owner me road --dry-run",
                  "gamectl road --inspect-node=5", "gamectl status --engine-check"):
            self.assertIsNone(self.bash(c), c)
        for c in ("gamectl road --dry-run --engine-check", "gamectl road --engine-check --dry-run",
                  "gamectl road --from 1,2 --to 3,4", "gamectl road --inspect-node 5 --engine-check",
                  "gamectl road --dry-run --engine-check=1", "gamectl road --engine-check=1 --inspect-node=5",
                  "gamectl road --engine-check", "gamectl road"):
            self.assertIsNotNone(self.bash(c), c)
        # --engine-checker のような別のフラグは but_if_any に当てない
        self.assertIsNone(self.bash("gamectl road --dry-run --engine-checker"))

    def test_abbrev_flags_block(self):
        # argparse の省略形（allow_abbrev）: 止める側の if_any / but_if_any は前方一致で当てる
        self.road_config({"sub": "road", "unless_any": ["--dry-run", "--inspect-node"],
                          "but_if_any": ["--engine-check"]})
        for c in ("gamectl road --dry-run --engine", "gamectl road --dry-run --eng", "gamectl road --inspect-node 5 --e",
                  "gamectl road --dry-run --eng=1", "gamectl road --e --dry-run",
                  "gamectl road --dry",                     # unless_any は完全一致のまま（省略形では通さない）
                  "gamectl road --inspect 5"):
            self.assertIsNotNone(self.bash(c), c)
        for c in ("gamectl road --dry-run", "gamectl road --dry-run -- --x",   # "--" だけは省略形とみない
                  "gamectl road --dry-run --engine-checker", "gamectl road --dry-run -e"):
            self.assertIsNone(self.bash(c), c)
        # 既存の if_any も省略形で当てる（svcctl config --se 1 は argparse では --set）
        for c in ("svcctl config --se 1", "svcctl config --s=1", "svcctl config --set"):
            self.assertIsNotNone(self.bash(c), c)
        for c in ("svcctl config --get x", "svcctl config --setx 1", "svcctl config --", "svcctl config -s 1"):
            self.assertIsNone(self.bash(c), c)

    def test_abbrev_not_in_allow_commands(self):
        # allow_commands（通す側）の if_any は完全一致のまま: 省略形で例外が広がらない
        g = self.default_guards()
        g["app-running"]["allow_commands"] = [{"program": "^svcctl$", "block": [{"sub": "deploy", "if_any": ["--dry-run"]}]}]
        self.write_config(g)
        self.assertIsNone(self.bash("svcctl deploy --dry-run"))
        self.assertIsNotNone(self.bash("svcctl deploy --d"))
        self.assertIsNotNone(self.bash("svcctl deploy --dry"))
        entry = gh._compile_entry({"program": "^svcctl$", "block": [{"sub": "deploy", "if_any": ["--dry-run"]}]}, "x", [])
        self.assertTrue(gh.match_entry(entry, ["svcctl", "deploy", "--d"]))
        self.assertIsNone(gh.match_entry(entry, ["svcctl", "deploy", "--d"], abbrev=False))

    def test_but_if_any_with_if_any(self):
        # if_any を満たさなければ but_if_any があっても通す（if_any が先）
        self.road_config({"sub": "road", "if_any": ["--apply"], "unless_any": ["--dry-run"],
                          "but_if_any": ["--engine-check"]})
        self.assertIsNone(self.bash("gamectl road --engine-check"))
        self.assertIsNone(self.bash("gamectl road --apply --dry-run"))
        self.assertIsNotNone(self.bash("gamectl road --apply"))
        self.assertIsNotNone(self.bash("gamectl road --apply --dry-run --engine-check"))

    def test_but_if_any_config_problems(self):
        for bad in ({"sub": "road", "unless_any": ["--dry-run"], "but_if_any": [3]},
                    {"sub": "road", "unless_any": ["--dry-run"], "but_if_any": {"x": 1}},
                    {"sub": "road", "unless_any": ["--dry-run"], "but_if_any": [""]}):
            problems = self.road_config(bad)
            self.assertTrue(any("app-running.commands[1].block[0]" in p and "but_if_any" in p for p in problems), bad)
            self.assertIsNone(self.bash("gamectl road --from 1"), bad)     # 型の誤りは今と同じく項目ごと読まない
        problems = self.road_config({"sub": "road", "but_if_any": ["--engine-check"]})
        self.assertTrue(any("but_if_any は unless_any と一緒に" in p for p in problems), problems)
        # 項目は止める側で残す
        self.assertIsNotNone(self.bash("gamectl road --dry-run"))
        self.assertIsNotNone(self.bash("gamectl road --engine-check"))
        problems = self.road_config({"sub": "road", "unless_any": [], "but_if_any": ["--engine-check"]})
        self.assertTrue(any("but_if_any は unless_any と一緒に" in p for p in problems), problems)
        # 既存の if_any / unless_any の誤りも今と同じに出る
        problems = self.road_config({"sub": "road", "unless_any": [1]})
        self.assertTrue(any("block[0] の if_any / unless_any" in p for p in problems), problems)

    def test_existing_entries_unchanged(self):
        # but_if_any の無い項目は今までと同じ（unless_any があれば通す・if_any が無ければ通す）
        self.assertIsNone(self.bash("svcctl reset --list --dry-run"))
        self.assertIsNone(self.bash("svcctl reset --dry-run=1"))
        self.assertIsNotNone(self.bash("svcctl reset --force"))
        self.assertIsNone(self.bash("svcctl config --get x"))
        self.assertIsNotNone(self.bash("svcctl config --set=1"))
        self.assertIsNotNone(self.bash("svcctl deploy v1 --force"))         # 文字列の項目は無条件
        _, problems = gh.load_guard_config(self.env)
        self.assertEqual(problems, [])

    def test_unless_any_flag_value(self):
        # "--check 0"（フラグと値の 2 語）は `--check 0` と `--check=0` の両方を通す（argparse は同じに読む）
        problems = self.road_config({"sub": "fit", "unless_any": ["--check 0"]})
        self.assertEqual(problems, [])
        for c in ("gamectl fit --check 0", "gamectl fit --check=0", "gamectl fit 3 --check 0 --x",
                  "gamectl.py --owner me fit --check 0", "gamectl fit --check 5 --check 0",
                  "gamectl fit --check 0 --", "gamectl fit --check 0 -- --check 5"):
            self.assertIsNone(self.bash(c), c)
        for c in ("gamectl fit", "gamectl fit --check 5", "gamectl fit --check 00", "gamectl fit --check",
                  "gamectl fit --check 0x", "gamectl fit --check=00", "gamectl fit --che 0", "gamectl fit --che=0",
                  "gamectl fit --other 0", "gamectl fit --check --other 0", "gamectl fit 0 --check",
                  "gamectl fit --check 0 --check 5",      # argparse は後のものが勝つ
                  "gamectl fit --check 0 --che 5",        # 省略形も後の 1 つに数える
                  "gamectl fit --check=0 --check=1",
                  "gamectl fit -- --check 0",             # "--" より後ろは位置引数
                  "gamectl --check=0 fit"):               # サブコマンドより前は見ない
            self.assertIsNotNone(self.bash(c), c)

    def test_unless_any_flag_value_with_but_if_any(self):
        problems = self.road_config({"sub": "fit", "unless_any": ["--check 0", "--dry-run"],
                                     "but_if_any": ["--engine-check"]})
        self.assertEqual(problems, [])
        for c in ("gamectl fit --check 0", "gamectl fit --dry-run", "gamectl fit --check=0 --dry-run"):
            self.assertIsNone(self.bash(c), c)
        for c in ("gamectl fit --check 0 --engine-check", "gamectl fit --check=0 --eng", "gamectl fit --check 1"):
            self.assertIsNotNone(self.bash(c), c)

    def test_unless_any_equals_only_unchanged(self):
        # 今までの `--check=0` だけの項目は今までどおり（空白の綴りは通さない）
        problems = self.road_config({"sub": "fit", "unless_any": ["--check=0"]})
        self.assertEqual(problems, [])
        self.assertIsNone(self.bash("gamectl fit --check=0"))
        self.assertIsNotNone(self.bash("gamectl fit --check 0"))
        self.assertIsNotNone(self.bash("gamectl fit --check=5"))

    def test_flag_value_config_problems(self):
        # unless_any の読めない形はそのフラグだけ捨てる（止める側）
        for bad in ("--check 0 1", "check 0", "--check=1 0", "--check  0", "--check\t0", " ", "\t",
                    "-c 0", "- 0", "-- 0", "--check --x"):
            problems = self.road_config({"sub": "fit", "unless_any": [bad, "--dry-run"]})
            self.assertTrue(any("block[0] の unless_any" in p and "フラグ 値" in p for p in problems), (bad, problems))
            self.assertIsNotNone(self.bash("gamectl fit --check 0"), bad)
            self.assertIsNone(self.bash("gamectl fit --dry-run"), bad)
        # unless_any が読めない形だけなら空になり、but_if_any の誤りも知らせて止める側で使う
        problems = self.road_config({"sub": "fit", "unless_any": ["-c 0"], "but_if_any": ["--engine-check"]})
        self.assertTrue(any("but_if_any は unless_any と一緒に" in p for p in problems), problems)
        self.assertIsNotNone(self.bash("gamectl fit -c 0"))
        # 空白だけの if_any / but_if_any は落ちずに知らせる（hook が例外で全部通さないように）
        for key in ("if_any", "but_if_any"):
            entry = {"sub": "fit", key: [" ", "\t"]}
            if key == "but_if_any":
                entry["unless_any"] = ["--dry-run"]
            problems = self.road_config(entry)
            self.assertTrue(any(f"{key} の ' ' はフラグの形でない" in p for p in problems), problems)
            self.assertIsNone(self.bash("gamectl fit --dry-run"), key)
        # if_any / but_if_any の値つきの形は知らせて、値を見ずにフラグだけで当てる（止める範囲を狭めない）
        problems = self.road_config({"sub": "fit", "if_any": ["--mode write"]})
        self.assertTrue(any("if_any の '--mode write'" in p for p in problems), problems)
        for c in ("gamectl fit --mode write", "gamectl fit --mode read", "gamectl fit --mo=x"):
            self.assertIsNotNone(self.bash(c), c)
        self.assertIsNone(self.bash("gamectl fit"))
        problems = self.road_config({"sub": "fit", "unless_any": ["--dry-run"], "but_if_any": ["--engine-check 1"]})
        self.assertTrue(any("but_if_any の '--engine-check 1'" in p for p in problems), problems)
        for c in ("gamectl fit --dry-run --engine-check 1", "gamectl fit --dry-run --engine-check 0",
                  "gamectl fit --dry-run --eng"):
            self.assertIsNotNone(self.bash(c), c)
        self.assertIsNone(self.bash("gamectl fit --dry-run"))
        # allow_commands（通す側）では空白を含む項目ごと使わない
        g = self.default_guards()
        g["app-running"]["allow_commands"] = [{"program": "^svcctl$", "block": [
            {"sub": "deploy", "if_any": ["--dry-run 1"]}, {"sub": "scale", "unless_any": ["--check 0"]}, "backup"]}]
        self.write_config(g)
        _, problems = gh.load_guard_config(self.env)
        self.assertTrue(any("allow_commands[0].block[0]" in p and "allow_commands では使えない" in p
                            for p in problems), problems)
        self.assertTrue(any("allow_commands[0].block[1]" in p for p in problems), problems)
        for c in ("svcctl deploy --dry-run 1", "svcctl deploy --dry-run", "svcctl scale 2", "svcctl scale --check 0"):
            self.assertIsNotNone(self.bash(c), c)
        self.assertIsNone(self.bash("svcctl backup s1"))      # 同じ項目のほかの block は今までどおり

    def test_env_prefix_allow(self):
        self.assertIsNone(self.bash("CLAUDE_GUARD_ALLOW=app-running svcctl.py deploy s1"))
        self.assertIsNone(self.bash("CLAUDE_GUARD_ALLOW=all svcctl.py deploy s1"))
        self.assertIsNone(self.bash("CLAUDE_GUARD_ALLOW=1 svcctl.py deploy s1"))
        self.assertIsNone(self.bash("export CLAUDE_GUARD_ALLOW=app-running; svcctl deploy a && svcctl restart"))
        self.assertIsNotNone(self.bash("CLAUDE_GUARD_ALLOW=deploy svcctl.py deploy s1"))    # 別のガードの名前
        self.assertIsNotNone(self.bash("CLAUDE_GUARD_ALLOW=app-running svcctl deploy a && svcctl scale 2"))

    def test_hook_env_allow(self):
        env = dict(self.env, CLAUDE_GUARD_ALLOW="app-running,deploy")
        self.assertIsNone(self.bash("svcctl deploy a", env=env))

    def test_allow_file(self):
        now = time.time()
        gh.write_state(self.env, "app-running", "allow", 30, "e2e", now=now)
        self.assertIsNone(self.bash("svcctl deploy a"))
        gh.write_state(self.env, "app-running", "allow", 1, "e2e", now=now - 120)   # 期限切れ
        self.assertIsNotNone(self.bash("svcctl deploy a"))
        gh.write_state(self.env, "all", "allow", 5, "e2e")
        self.assertIsNone(self.bash("svcctl deploy a"))
        gh.remove_state(self.env, "all", "allow")
        self.assertIsNotNone(self.bash("svcctl deploy a"))

    def test_allow_needs_reason_and_bounds(self):
        with self.assertRaises(ValueError):
            gh.write_state(self.env, "x", "allow", 30, "")
        with self.assertRaises(ValueError):
            gh.write_state(self.env, "x", "allow", 0, "r")
        with self.assertRaises(ValueError):
            gh.write_state(self.env, "../x", "allow", 5, "r")


class Conditions(Base):
    def test_flag_on_off_and_expiry(self):
        probe = fake_probe()               # process も command も働いていない
        self.assertIsNone(self.bash("git push origin main", probe=probe))
        gh.write_state(self.env, "deploy", "on", 10, "v1.2 を出している")
        r = self.bash("cd ~/dev && git push origin main", probe=probe)
        self.assertIsNotNone(r)
        self.assertIn("v1.2 を出している", r)        # {reason} が入る
        self.assertIsNone(self.bash("git push --dry-run origin main", probe=probe))  # allow_commands
        self.assertIsNotNone(self.write(str(self.real_home / "svc" / "deploy" / "a.yml"), probe=probe))
        gh.remove_state(self.env, "deploy", "on")
        self.assertIsNone(self.bash("git push origin main", probe=probe))
        gh.write_state(self.env, "deploy", "on", 1, "old", now=time.time() - 120)
        self.assertIsNone(self.bash("git push origin main", probe=probe))

    def test_command_condition(self):
        p = str(self.real_home / "lab" / "config" / "a.ini")
        self.assertIsNone(self.write(p, probe=fake_probe(command=False)))
        self.assertIsNotNone(self.write(p, probe=fake_probe(command=True)))

    def test_command_condition_real(self):
        self.assertFalse(gh.command_true(["false"], 2))
        self.assertTrue(gh.command_true(["true"], 2))
        self.assertIsNone(gh.command_true(["sleep", "5"], 0.2))
        self.assertIsNone(gh.command_true(["/nonexistent-cmd"], 1))

    def test_or_of_conditions(self):
        g = self.default_guards()
        g["device-test"]["process"] = "^never"
        self.write_config(g)
        p = str(self.real_home / "lab" / "config" / "a.ini")
        self.assertIsNotNone(self.write(p, probe=fake_probe(process=True, command=False)))
        self.assertIsNotNone(self.write(p, probe=fake_probe(process=False, command=True)))
        self.assertIsNone(self.write(p, probe=fake_probe(process=False, command=False)))
        gh.write_state(self.env, "device-test", "on", 5, "")
        self.assertIsNotNone(self.write(p, probe=fake_probe(process=False, command=False)))

    def test_guards_are_independent(self):
        gh.write_state(self.env, "deploy", "on", 10, "r")
        probe = fake_probe()                 # app-running は働いていない
        self.assertIsNone(self.bash("svcctl deploy a", probe=probe))
        self.assertIsNotNone(self.bash("git push", probe=probe))
        r = self.bash("svcctl deploy a && git push", probe=fake_probe(process=True))
        self.assertIn("app-running", r)
        self.assertIn("deploy", r)

    def test_disabled_guard(self):
        g = self.default_guards()
        g["app-running"]["enabled"] = False
        self.write_config(g)
        self.assertIsNone(self.bash("svcctl deploy a"))

    def test_real_pgrep(self):
        self.assertFalse(gh.process_running(["^no-such-process-for-claude-guard$"]))
        self.assertTrue(gh.process_running([f"^{sys.executable}", "^python"]) in (True, False))


class ProcessUnless(Base):
    """process_unless: process が当たったときだけ呼び、exit 0 なら process の条件を外す。判定できなければ外さない。"""

    UNLESS = ["app-status", "--crashed"]

    def setUp(self):
        super().setUp()
        g = self.default_guards()
        g["app-running"]["process_unless"] = self.UNLESS
        self.write_config(g)
        self.p = str(self.shared_dir / "m1" / "a.cfg")

    def errors(self):
        f = self.run_dir / "claude-guard" / "errors.log"
        return f.read_text() if f.exists() else ""

    def test_exit_zero_passes(self):
        calls = []
        self.assertIsNone(self.write(self.p, probe=fake_probe(process=True, unless=True, calls=calls)))
        self.assertIn(("unless", tuple(self.UNLESS), 3.0), calls)       # 既定の打ち切りは 3 秒
        self.assertIsNone(self.bash("svcctl deploy a", probe=fake_probe(process=True, unless=True)))

    def test_nonzero_blocks(self):
        r = self.write(self.p, probe=fake_probe(process=True, unless=False))
        self.assertIn("app-running", r)
        self.assertEqual(self.errors(), "")                             # 0 以外は普通の答え。ログに残さない

    def test_cannot_run_or_timeout_blocks_and_logs_once(self):
        for _ in range(2):
            self.assertIsNotNone(self.write(self.p, probe=fake_probe(process=True, unless=None)))
        log = self.errors()
        self.assertIn("app-running: process_unless を動かせないか時間切れ", log)
        self.assertEqual(len(log.splitlines()), 1)

    def test_real_command_timeout_and_missing_blocks(self):
        # Probe の本物（command_true）で: 時間切れ・無いコマンドは止める、true は通す
        g = self.default_guards()
        for argv, t, blocked in ((["sleep", "5"], 0.2, True), (["/nonexistent-unless-cmd"], 1, True),
                                 (["false"], 1, True), (["true"], 1, False)):
            g["app-running"]["process_unless"] = argv
            g["app-running"]["process_unless_timeout"] = t
            self.write_config(g)

            class P(gh.Probe):
                process = staticmethod(lambda pats: True)
            r = gh.evaluate(self.hook_input("Write", {"file_path": self.p}), self.env, P)
            self.assertEqual(r is not None, blocked, argv)
        self.assertIn("process_unless を動かせないか時間切れ", self.errors())

    def test_probe_without_unless_falls_back_to_real_command(self):
        # unless を持たない Probe（今までの形）でも壊れず、本物の command_true で判定する
        class P:
            process = staticmethod(lambda pats: True)
            command = staticmethod(lambda argv, t: False)
        g = self.default_guards()
        for argv, blocked in ((["true"], False), (["false"], True)):
            g["app-running"]["process_unless"] = argv
            self.write_config(g)
            self.assertEqual(self.write(self.p, probe=P) is not None, blocked, argv)

    def test_not_called_when_process_not_running(self):
        calls = []
        self.assertIsNone(self.write(self.p, probe=fake_probe(process=False, unless=True, calls=calls)))
        self.assertEqual([c for c in calls if c[0] == "unless"], [])
        calls = []
        self.assertIsNone(self.write(self.p, probe=fake_probe(process=None, unless=True, calls=calls)))
        self.assertEqual([c for c in calls if c[0] == "unless"], [])

    def test_not_called_without_candidates(self):
        calls = []
        self.assertIsNone(self.bash("ls -la", probe=fake_probe(process=True, unless=True, calls=calls)))
        self.assertEqual(calls, [])

    def test_flag_is_not_excused(self):
        gh.write_state(self.env, "app-running", "on", 5, "r")
        calls = []
        self.assertIsNotNone(self.write(self.p, probe=fake_probe(process=True, unless=True, calls=calls)))
        self.assertEqual(calls, [])                                     # 旗で働けば process も unless も調べない

    def test_command_condition_is_not_excused(self):
        g = self.default_guards()
        g["app-running"]["process_unless"] = self.UNLESS
        g["app-running"]["command"] = ["test", "-e", "/x"]
        self.write_config(g)
        calls = []
        r = self.write(self.p, probe=fake_probe(process=True, unless=True, command=True, calls=calls))
        self.assertIn("判定のコマンド", r)                              # process は外れても command で働く
        self.assertEqual([c[0] for c in calls], ["process", "unless", "command"])
        self.assertIsNone(self.write(self.p, probe=fake_probe(process=True, unless=True, command=False)))

    def test_config_problems(self):
        g = self.default_guards()
        g["deploy"]["process_unless"] = ["true"]                        # process の無いガード
        g["app-running"]["process_unless"] = 5
        g["app-running"]["process_unless_timeout"] = 0
        self.write_config(g)
        guards, problems = gh.load_guard_config(self.env)
        by = {x["name"]: x for x in guards}
        self.assertIsNone(by["deploy"]["process_unless"])
        self.assertIsNone(by["app-running"]["process_unless"])
        self.assertEqual(by["app-running"]["process_unless_timeout"], 3.0)
        text = "\n".join(problems)
        self.assertIn("guard_hook.guards.deploy: process_unless は process", text)
        self.assertIn("guard_hook.guards.app-running.process_unless は文字列", text)
        self.assertIn("guard_hook.guards.app-running.process_unless_timeout は 0 より大きく", text)
        # 形の誤りでは外さない（process で今までどおり止める）
        self.assertIsNotNone(self.write(self.p, probe=fake_probe(process=True, unless=True)))
        lines, bad = gh.status_lines(self.env, fake_probe())
        self.assertTrue(bad)
        self.assertTrue(any("deploy: process_unless は process" in l for l in lines))

    def test_string_form_and_timeout(self):
        g = self.default_guards()
        g["app-running"]["process_unless"] = "app-status --crashed"
        g["app-running"]["process_unless_timeout"] = 1.5
        self.write_config(g)
        guards, problems = gh.load_guard_config(self.env)
        a = next(x for x in guards if x["name"] == "app-running")
        self.assertEqual(a["process_unless"], ["sh", "-c", "app-status --crashed"])
        self.assertEqual(a["process_unless_timeout"], 1.5)
        self.assertEqual(problems, [])

    def test_status_shows_setting_and_excused(self):
        line = lambda probe: next(l for l in gh.status_lines(self.env, probe)[0] if l.startswith("app-running:"))
        excused = line(fake_probe(process=True, unless=True))
        self.assertIn("働いていない", excused)
        self.assertIn("条件 process（process_unless あり）/旗", excused)
        self.assertIn("process_unless が 0 で終わった", excused)
        running = line(fake_probe(process=True, unless=False))
        self.assertIn("働いている（プロセス", running)
        self.assertNotIn("0 で終わった", running)
        failed = line(fake_probe(process=True, unless=None))
        self.assertIn("働いている（プロセス", failed)
        self.assertIn("process_unless を動かせないか時間切れ → process の条件で働く", failed)
        idle = line(fake_probe(process=False, unless=True))
        self.assertIn("process（process_unless あり）", idle)
        self.assertNotIn("0 で終わった", idle)
        # 設定の無いガードは今までどおりの表示
        dev = next(l for l in gh.status_lines(self.env, fake_probe())[0] if l.startswith("device-test:"))
        self.assertNotIn("process_unless", dev)

    def test_playtest_state_uses_unless(self):
        g = self.default_guards()
        g["app-running"]["process_unless"] = self.UNLESS
        self.write_config(g)
        calls = []
        kind, why = gh.playtest_state(self.env, "app-running", running=lambda pats: True,
                                      unless=lambda argv, t: calls.append(argv) or True)
        self.assertIsNone(kind)
        self.assertIn("process_unless が 0 で終わった", why)
        self.assertEqual(calls, [self.UNLESS])
        kind, _ = gh.playtest_state(self.env, "app-running", running=lambda pats: True, unless=lambda argv, t: False)
        self.assertEqual(kind, "human")                                 # 記録が無い = 人がプレイ中（今までどおり）
        kind, _ = gh.playtest_state(self.env, "app-running", running=lambda pats: True, unless=lambda argv, t: None)
        self.assertEqual(kind, "human")
        calls = []
        kind, _ = gh.playtest_state(self.env, "app-running", running=lambda pats: False,
                                    unless=lambda argv, t: calls.append(argv) or True)
        self.assertIsNone(kind)
        self.assertEqual(calls, [])


class Lock(Base):
    def test_acquire_conflict_only_one(self):
        results = []
        barrier = threading.Barrier(8)

        def worker(i):
            barrier.wait()
            results.append(gh.acquire(self.env, "deploy", 10, "r", f"s{i}")[0])
        ts = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(results.count(True), 1)

    def test_acquire_conflict_processes(self):
        code = ("import sys; sys.path.insert(0, %r); import guardhook as gh, os;"
                "print(gh.acquire(dict(os.environ), 'deploy', 10, 'r', sys.argv[1])[0])") % str(ROOT / "lib")
        env = dict(os.environ, **self.env)
        ps = [subprocess.Popen([sys.executable, "-c", code, f"p{i}"], env=env, stdout=subprocess.PIPE, text=True)
              for i in range(6)]
        outs = [p.communicate()[0].strip() for p in ps]
        self.assertEqual(outs.count("True"), 1, outs)

    def test_second_acquire_fails_shows_owner(self):
        self.assertTrue(gh.acquire(self.env, "deploy", 10, "v1", "sA")[0])
        ok, held = gh.acquire(self.env, "deploy", 10, "v2", "sB")
        self.assertFalse(ok)
        self.assertEqual(held["owner"], "sA")

    def test_expired_can_be_retaken(self):
        gh.acquire(self.env, "deploy", 1, "old", "sA", now=time.time() - 120)
        ok, held = gh.acquire(self.env, "deploy", 10, "new", "sB")
        self.assertTrue(ok)
        self.assertEqual(held["owner"], "sB")

    def test_owner_passes_others_blocked(self):
        gh.acquire(self.env, "deploy", 10, "v1", "sA")
        probe = fake_probe()
        self.assertIsNone(self.bash("git push origin main", probe=probe, session="sA"))
        r = self.bash("git push origin main", probe=probe, session="sB")
        self.assertIsNotNone(r)
        self.assertIn("sA", r)

    def test_release_only_owner(self):
        gh.acquire(self.env, "deploy", 10, "v1", "sA")
        self.assertEqual(gh.release(self.env, "deploy", "sB")[0], "not-owner")
        self.assertIsNotNone(gh.read_state(self.env, "deploy", "on"))
        self.assertEqual(gh.release(self.env, "deploy", "sA")[0], "released")
        self.assertIsNone(gh.read_state(self.env, "deploy", "on"))
        gh.acquire(self.env, "deploy", 10, "v1", "sA")
        self.assertEqual(gh.release(self.env, "deploy", "sB", force=True)[0], "released")
        self.assertEqual(gh.release(self.env, "deploy", "sB")[0], "none")

    def test_on_off_respect_lock(self):
        gh.acquire(self.env, "deploy", 10, "v1", "sA")
        self.assertFalse(gh.set_flag(self.env, "deploy", 10, "x")[0])
        self.assertEqual(gh.read_state(self.env, "deploy", "on")["owner"], "sA")
        self.assertEqual(gh.clear_flag(self.env, "deploy")[0], "locked")
        self.assertEqual(gh.clear_flag(self.env, "deploy", force=True)[0], "removed")
        self.assertTrue(gh.set_flag(self.env, "deploy", 10, "x")[0])
        self.assertEqual(gh.clear_flag(self.env, "deploy")[0], "removed")
        self.assertEqual(gh.clear_flag(self.env, "deploy")[0], "none")

    def test_on_flag_blocks_everyone_and_blocks_acquire(self):
        gh.write_state(self.env, "deploy", "on", 10, "maintenance")
        self.assertIsNotNone(self.bash("git push", probe=fake_probe(), session="sA"))
        self.assertFalse(gh.acquire(self.env, "deploy", 10, "", "sA")[0])


class VarCommand(Base):
    """同じコマンドの中で代入した変数をコマンドの位置で使った形（T=...; $T quit）。値を語に分けて読む。"""

    def test_assignment_forms_at_command_position(self):
        for c in ('T="python3 /x/tools/svcctl.py --owner a"; $T deploy s1',
                  "T='python3 /x/tools/svcctl.py'; $T deploy s1",
                  "T=svcctl; $T deploy s1",
                  "T=svcctl && ${T} deploy s1",
                  'export T="python3 /x/svcctl.py --owner a"; $T deploy s1',
                  'export T="python3 /x/svcctl.py" && $T --owner=a deploy s1',
                  'T="python3 /x/svcctl.py"\n$T deploy s1',
                  'T="python3 /x/svcctl.py"; timeout 5 $T deploy s1',
                  'T="python3 /x/svcctl.py"; X=1 nohup $T deploy s1 &',
                  'T="python3 \'/x y/svcctl.py\'"; $T deploy s1',          # 値の中の引用
                  'T=/x/svcctl.py; python3 $T --owner a deploy s1',        # 前からあった引数の展開
                  'T="python3 /x/svcctl.py"; if true; then $T deploy s1; fi',
                  'T="python3 /x/svcctl.py"; bash -c "$T deploy s1"'):
            self.assertIsNotNone(self.bash(c), c)

    def test_wrapper_arguments_from_variables(self):
        # 前に付けたものの引数（timeout の時間など）に代入した変数を使っても、後ろのコマンドを見失わない（レビューの指摘）
        for c in ("D=5; timeout $D svcctl deploy s1", "D=5; timeout -s KILL $D svcctl deploy s1",
                  "D=1h; timeout ${D} svcctl deploy s1", "T=/x/svcctl.py; D=5; timeout $D python3 $T deploy s1",
                  "F=/tmp/l; flock $F svcctl deploy s1", "N=5; nice -n $N svcctl deploy s1",
                  "U=me; sudo -u $U svcctl deploy s1", "V=A=1; env $V svcctl deploy s1"):
            self.assertIsNotNone(self.bash(c), c)

    def test_several_assignments(self):
        self.assertIsNotNone(self.bash("A=python3; B=/x/svcctl.py; $A $B deploy s1"))
        self.assertIsNotNone(self.bash("P=python3 B=/x/svcctl.py; $P $B --owner a deploy s1"))
        self.assertIsNotNone(self.bash("T=ls; T=svcctl; $T deploy s1"))          # 後の代入が効く
        self.assertIsNone(self.bash("T=svcctl; T=ls; $T deploy s1"))

    def test_not_expanded(self):
        for c in ("$T deploy s1",                                  # 外の変数（このコマンドで代入していない）
                  "T=$(echo svcctl); $T deploy s1",                # コマンド置換
                  'f() { svcctl "$@"; }; f deploy s1',              # 関数の呼び出しは見えない
                  "(T=svcctl); $T deploy s1",                       # サブシェルの代入は外に出ない
                  "T=svcctl; echo $T deploy s1",                    # 引数の位置は値 1 語のまま
                  'T="svcctl deploy"; printf %s "$T"',
                  "T=svcctl ls; $T deploy s1"):                    # T=… cmd は代入でなく cmd の環境
            self.assertIsNone(self.bash(c), c)
        # hook の環境の変数は、前からどおり値 1 語として置き換えるだけ（語に分けない）
        self.assertIsNotNone(self.bash("$T deploy s1", env=dict(self.env, T="svcctl")))
        self.assertIsNone(self.bash("$T deploy s1", env=dict(self.env, T="python3 /x/svcctl.py --owner a")))

    def test_quoted_value_with_spaces_at_command_position(self):
        # "$S" は bash では分けずに 1 語で動く。引用の有無は読めないので、分けた形と分けない形の両方で読む（退行の修正）
        tf3 = self.default_guards()
        for c in ('S="/opt/my tools/svcctl"; "$S" deploy s1',
                  "S='/opt/my tools/svcctl'; \"${S}\" deploy s1",
                  'S="/opt/my tools/svcctl"; timeout 5 "$S" deploy s1',
                  'S="/opt/my tools/svcctl.py"; python3 "$S" deploy s1',
                  'S=/opt/svcctl; $S deploy s1',
                  'S=/opt/svcctl; "$S" deploy s1',
                  'D=5; timeout $D svcctl deploy s1',
                  'S="/opt/my tools/bash"; "$S" -c "svcctl deploy s1"',
                  'S="/opt/my tools/bash"; "$S" <<\'EOF\'\nsvcctl deploy s1\nEOF'):   # 本文を動かす（レビューの指摘）
            self.assertIsNotNone(self.bash(c), c)
        tf3["app-running"]["commands"].append({"program": "^tf3ctl(\\.py)?$", "value_options": ["--owner"],
                                               "block": ["quit"]})
        self.write_config(tf3)
        for c in ('T="python3 /p/tf3ctl.py --owner x"; $T quit',
                  'T="python3 /p/tf3ctl.py --owner x"; timeout 5 $T quit',
                  'T="python3 /p/tf3ctl.py --owner x"; env $T quit',
                  'T="/p/tf3ctl.py --owner x"; python3 $T quit',
                  'T="python3 /p/tf3ctl.py --owner x"; if true; then $T quit; fi'):
            self.assertIsNotNone(self.bash(c), c)
        # 分けない形で読んでも、cd などの状態は分けた形のものだけが残る / 通すものは通す
        self.assertIsNone(self.bash('S="/opt/my tools/svcctl"; "$S" status'))
        self.assertIsNone(self.bash('T="python3 /p/tf3ctl.py --owner x"; $T status'))

    def test_quoted_argument_with_spaces_unchanged(self):
        # 引数の位置の "$Q" は今までどおり値 1 語（空白入りのパス）
        d = self.shared_dir / "a b"
        d.mkdir()
        self.assertIsNotNone(self.bash(f'Q="{d}"; rm "$Q"'))
        self.assertIsNone(self.bash(f'Q="{self.real_home}/dev/a b"; rm "$Q"'))
        self.assertIsNone(self.bash(f'Q="{self.real_home}/dev {self.shared_dir}"; rm "$Q"'))

    def test_empty_value_and_paths_still_expand(self):
        self.assertIsNone(self.bash('T=""; $T ls'))
        self.assertIsNotNone(self.bash(f"D={self.shared_dir}/m1; rm -rf $D"))
        self.assertIsNotNone(self.bash(f'R="rm -rf"; $R {self.shared_dir}/m1'))


class AllowOwner(Base):
    """起動した担当だけ通す例外（commands の {"program"} の項目の allow_owner）。"""

    def setUp(self):
        super().setUp()
        self.rec_dir = self.run_dir / "svcctl"
        self.rec_dir.mkdir()
        self.rec = self.rec_dir / "launched.json"
        self.write_owner_config()
        self.argv = {4242: ["./fullscreen-app", "--x"]}
        p1 = mock.patch("proc.argv", side_effect=lambda pid: self.argv.get(pid))
        p2 = mock.patch("proc.alive", side_effect=lambda pid: pid in self.argv)
        p1.start()
        p2.start()
        self.addCleanup(p1.stop)
        self.addCleanup(p2.stop)

    def write_owner_config(self, **extra):
        g = self.default_guards()
        ao = {"file": "$XDG_RUNTIME_DIR/svcctl/launched.json", "option": "--owner", "env": "SVCCTL_OWNER"}
        ao.update(extra)
        g["app-running"]["commands"] = [
            {"program": "^svcctl(\\.py)?$", "block": ["deploy", "quit"], "allow_owner": ao}]
        self.write_config(g)

    def launched(self, owner="probe", pid=4242, **kw):
        self.rec.write_text(json.dumps(dict({"v": 1, "owner": owner, "pid": pid, "started_at": 1, "cmd": "launch"}, **kw)))

    def role(self, session, role):
        d = self.run_dir / "claude-state"
        d.mkdir(exist_ok=True)
        (d / f"{session}.json").write_text(json.dumps({"session_id": session, "role": role}))

    def test_owner_passes(self):
        self.launched()
        self.role("s-probe", "probe")
        for c in ("svcctl --owner probe quit", "python3 /x/svcctl.py --owner=probe quit",
                  "SVCCTL_OWNER=probe svcctl quit", "env SVCCTL_OWNER=probe svcctl.py quit",
                  "export SVCCTL_OWNER=probe; svcctl quit",
                  'T="python3 /x/svcctl.py --owner probe"; $T quit'):
            self.assertIsNone(self.bash(c, session="s-probe"), c)
        env = dict(self.env, SVCCTL_OWNER="probe")                    # セッションの環境にある担当の名前
        self.assertIsNone(self.bash("svcctl quit", session="s-probe", env=env))

    def test_owner_mismatch_or_missing(self):
        self.launched()
        self.role("s-probe", "probe")
        for c in ("svcctl --owner other quit", "svcctl quit", "svcctl --owner= quit",
                  "SVCCTL_OWNER=probe svcctl --owner other quit",           # --owner が環境変数より先
                  "svcctl quit --owner probe",                              # サブコマンドの後は全体のオプションでない
                  "SVCCTL_OWNER=probe; svcctl quit",                        # export していない代入は子に渡らない
                  "export SVCCTL_OWNER=probe; env -u SVCCTL_OWNER svcctl quit",   # 消した名乗り
                  "export SVCCTL_OWNER=probe; env --unset=SVCCTL_OWNER svcctl quit",
                  "export SVCCTL_OWNER=probe; unset SVCCTL_OWNER; svcctl quit"):
            self.assertIsNotNone(self.bash(c, session="s-probe"), c)
        # 同じコマンドの中で、例外に当たるものと当たらないものが並んでいれば止める
        self.assertIsNotNone(self.bash("svcctl --owner probe quit && svcctl --owner x deploy", session="s-probe"))

    def test_flag_or_lock_disables_owner(self):
        # 旗・ロックは「全員を止める」。process も動いていて owner が合っていても、起動した担当を止める
        self.launched()
        self.role("s-probe", "probe")
        c = "svcctl --owner probe quit"
        self.assertIsNone(self.bash(c, session="s-probe"))                 # 旗なし + process 動作中 → 通す
        gh.write_state(self.env, "app-running", "on", 10, "maintenance")
        self.assertIsNotNone(self.bash(c, session="s-probe"))
        self.assertIsNotNone(self.bash('T="python3 /x/svcctl.py --owner probe"; $T quit', session="s-probe"))
        line = next(l for l in gh.status_lines(self.env, fake_probe(process=True))[0] if l.startswith("app-running:"))
        self.assertIn("旗（ロック）の間は使わない", line)
        gh.remove_state(self.env, "app-running", "on")
        self.assertTrue(gh.acquire(self.env, "app-running", 10, "deploy", "s-deployer")[0])   # 別のセッションのロック
        self.assertIsNotNone(self.bash(c, session="s-probe"))
        gh.release(self.env, "app-running", "s-deployer")
        self.assertIsNone(self.bash(c, session="s-probe"))

    # ---- 名乗りを付け忘れた担当への文（owner_hint） ----

    HINT = ("起動の記録の owner は probe（このセッションの役割）です。"
            "サブコマンドより前に `--owner probe` を付けるか、環境変数 SVCCTL_OWNER=probe を前に付ければ通ります。")

    def test_hint_for_owner_without_claim(self):
        self.launched()
        self.role("s-probe", "probe")
        for c in ("svcctl quit", "python3 /x/svcctl.py deploy",
                  "svcctl quit --owner probe"):                     # サブコマンドの後は名乗りでない（文は「前に」と書く）
            r = self.bash(c, session="s-probe")
            self.assertIsNotNone(r, c)
            self.assertIn(self.HINT, r, c)
        self.assertIsNone(self.bash("svcctl --owner probe quit", session="s-probe"))   # 文のとおりに名乗れば通る
        self.assertIsNone(self.bash("SVCCTL_OWNER=probe svcctl quit", session="s-probe"))

    def test_no_hint_for_other_or_unknown_role(self):
        # 他の担当に名乗り方を教えない。役割が分からないセッションにも出さない
        self.launched()
        self.role("s-ui", "ui")
        self.role("s-blank", None)
        for s in ("s-ui", "s-blank", "s-none"):
            r = self.bash("svcctl quit", session=s)
            self.assertIsNotNone(r, s)
            self.assertNotIn("通ります", r, s)
            self.assertNotIn("probe", r, s)

    def test_no_hint_when_claim_is_other(self):
        self.launched()
        self.role("s-probe", "probe")
        for c in ("svcctl --owner other quit", "SVCCTL_OWNER=other svcctl quit"):
            r = self.bash(c, session="s-probe")
            self.assertIsNotNone(r, c)
            self.assertNotIn("通ります", r, c)
        r = self.bash("svcctl quit", session="s-probe", env=dict(self.env, SVCCTL_OWNER="other"))   # hook の環境の名乗り
        self.assertIsNotNone(r)
        self.assertNotIn("通ります", r)
        # --owner= は env より先に読まれて名乗りを消す: env の案に従っても通らないので足さない
        for c in ("svcctl --owner= quit", "SVCCTL_OWNER=probe svcctl --owner= quit"):
            r = self.bash(c, session="s-probe")
            self.assertIsNotNone(r, c)
            self.assertNotIn("通ります", r, c)

    def test_no_hint_under_flag_or_bad_record(self):
        self.role("s-probe", "probe")
        self.launched()
        gh.write_state(self.env, "app-running", "on", 10, "maintenance")    # 旗の間は名乗っても通らない
        r = self.bash("svcctl quit", session="s-probe")
        self.assertIsNotNone(r)
        self.assertNotIn("通ります", r)
        gh.remove_state(self.env, "app-running", "on")
        for prep in (lambda: self.launched(pid=999),                        # 記録が生きていない
                     lambda: self.rec.unlink()):                            # 記録が無い
            prep()
            r = self.bash("svcctl quit", session="s-probe")
            self.assertIsNotNone(r)
            self.assertNotIn("通ります", r)

    def test_hint_with_one_way_config(self):
        self.launched()
        self.role("s-probe", "probe")
        self.write_owner_config(env=None)
        r = self.bash("svcctl quit", session="s-probe")
        self.assertIn("起動の記録の owner は probe（このセッションの役割）です。サブコマンドより前に `--owner probe` を付ければ通ります。", r or "")
        self.assertNotIn("環境変数", r)
        self.write_owner_config(option=None)
        r = self.bash("svcctl quit", session="s-probe")
        self.assertIn("起動の記録の owner は probe（このセッションの役割）です。環境変数 SVCCTL_OWNER=probe を前に付ければ通ります。",
                      r or "")
        self.assertNotIn("--owner", r)

    def test_hint_without_same_role_shows_owner(self):
        self.launched()
        self.write_owner_config(same_role=False)
        r = self.bash("svcctl quit", session="s-none")
        self.assertIn("起動の記録の owner は probe です。サブコマンドより前に `--owner probe` を付けるか、", r or "")
        self.assertNotIn("このセッションの役割", r)
        self.launched(owner=None, coop={"with": "probe", "until": 4e9})     # owner の無い記録: 示す owner が無い
        r = self.bash("svcctl quit", session="s-none")
        self.assertIsNotNone(r)
        self.assertNotIn("通ります", r)

    def test_pid_dead_or_other_process(self):
        self.role("s-probe", "probe")
        self.launched(pid=999)                                              # 動いていない
        self.assertIsNotNone(self.bash("svcctl --owner probe quit", session="s-probe"))
        self.argv[999] = ["/usr/bin/sleep", "100"]                         # pid の使い回し（別のプロセス）
        self.assertIsNotNone(self.bash("svcctl --owner probe quit", session="s-probe"))

    def test_file_missing_or_broken(self):
        self.role("s-probe", "probe")
        self.assertIsNotNone(self.bash("svcctl --owner probe quit", session="s-probe"))
        for text in ("{", "[]", "null", json.dumps({"owner": "probe", "pid": 4242}),          # v が無い
                     json.dumps({"v": 2, "owner": "probe", "pid": 4242}),
                     json.dumps({"v": 1, "owner": "", "pid": 4242}),
                     json.dumps({"v": 1, "owner": "probe", "pid": "4242"}),
                     json.dumps({"v": 1, "owner": "probe", "pid": True}),
                     json.dumps({"v": 1, "owner": "probe", "pid": -1})):
            self.rec.write_text(text)
            self.assertIsNotNone(self.bash("svcctl --owner probe quit", session="s-probe"), text)
        self.rec.unlink()
        self.rec.mkdir()                                                    # ファイルでない
        self.assertIsNotNone(self.bash("svcctl --owner probe quit", session="s-probe"))

    def test_symlinked_record_is_not_trusted(self):
        self.role("s-probe", "probe")
        real = self.run_dir / "elsewhere.json"
        real.write_text(json.dumps({"v": 1, "owner": "probe", "pid": 4242}))
        self.rec.symlink_to(real)
        self.assertIsNotNone(self.bash("svcctl --owner probe quit", session="s-probe"))

    def test_role_mismatch_or_unknown(self):
        self.launched()
        self.role("s-model", "model")
        self.assertIsNotNone(self.bash("svcctl --owner probe quit", session="s-model"))   # 役割が違う
        self.assertIsNotNone(self.bash("svcctl --owner probe quit", session="s-none"))    # 記録が無い
        self.role("s-blank", None)
        self.assertIsNotNone(self.bash("svcctl --owner probe quit", session="s-blank"))   # ペインに role が無い
        self.assertIsNotNone(gh.evaluate({"tool_name": "Bash", "tool_input": {"command": "svcctl --owner probe quit"},
                                          "cwd": str(self.real_home)}, self.env, fake_probe(process=True)))
        self.write_owner_config(same_role=False)                            # 役割を見ない設定
        self.assertIsNone(self.bash("svcctl --owner probe quit", session="s-none"))
        self.assertIsNotNone(self.bash("svcctl --owner model quit", session="s-model"))

    def test_only_that_entry_and_paths_still_blocked(self):
        self.launched()
        self.role("s-probe", "probe")
        g = json.loads(self.cfg.read_text())["guard_hook"]["guards"]
        g["app-running"]["commands"].append(                               # 例外の無い別の項目
            {"program": "^svcctl$", "value_options": ["--owner"], "block": ["deploy"]})
        self.write_config(g)
        self.assertIsNone(self.bash("svcctl --owner probe quit", session="s-probe"))
        self.assertIsNotNone(self.bash("svcctl --owner probe deploy", session="s-probe"))
        # 例外は項目の block 全部に効く（setUp の項目は deploy と quit）。絞るなら項目を分ける（この形）
        self.write_owner_config()
        self.assertIsNone(self.bash("svcctl --owner probe deploy", session="s-probe"))
        self.assertIsNotNone(self.bash(f"svcctl --owner probe quit > {self.shared_dir}/x", session="s-probe"))

    def test_without_xdg_runtime_dir(self):
        env = {k: v for k, v in self.env.items() if k != "XDG_RUNTIME_DIR"}
        self.assertEqual(gh.launch_file("$XDG_RUNTIME_DIR/svcctl/launched.json", env),
                         f"/tmp/svcctl-{os.getuid()}/launched.json")
        self.assertEqual(gh.launch_file("${XDG_RUNTIME_DIR}/svcctl/a/b.json", self.env),
                         str(self.run_dir / "svcctl" / "a" / "b.json"))
        self.assertEqual(gh.launch_file("~/r/launched.json", self.env), f"{self.real_home}/r/launched.json")

    def test_value_option_added_for_subcommand(self):
        # value_options に --owner を書かなくても、--owner の値をサブコマンドと取り違えない
        self.assertIsNotNone(self.bash("svcctl --owner x quit"))
        self.assertIsNone(self.bash("svcctl --owner quit status"))

    def test_config_problems(self):
        bad = [{"file": 3}, {"file": "rel/launched.json", "option": "--owner"},
               {"file": "$HOME/x.json", "option": "--owner"}, {"file": "$XDG_RUNTIME_DIR/launched.json", "option": "--owner"},
               {"file": "/r/x.json"}, {"file": "/r/x.json", "option": "owner"}, {"file": "/r/x.json", "env": "A-B"},
               {"file": "/r/x.json", "option": "--owner", "same_role": "yes"}, "x"]
        for ao in bad:
            g = self.default_guards()
            g["app-running"]["commands"] = [{"program": "^svcctl$", "value_options": ["--owner"], "block": ["quit"],
                                             "allow_owner": ao}]
            self.write_config(g)
            _, problems = gh.load_guard_config(self.env)
            self.assertTrue(any("allow_owner" in p for p in problems), ao)
            self.assertIsNotNone(self.bash("svcctl --owner probe quit", session="s-probe"), ao)
        g = self.default_guards()
        ao = {"file": "/r/x.json", "option": "--owner"}
        g["app-running"]["commands"] = [{"regex": "^svcctl quit", "allow_owner": ao}]
        g["app-running"]["allow_commands"] = [{"program": "^svcctl$", "block": ["x"], "allow_owner": ao}]
        g["deploy"]["commands"] = [{"program": "^svcctl$", "block": ["quit"], "allow_owner": ao}]    # process が無い
        self.write_config(g)
        _, problems = gh.load_guard_config(self.env)
        text = "\n".join(problems)
        self.assertIn("app-running.commands[0].allow_owner は commands の", text)
        self.assertIn("app-running.allow_commands[0].allow_owner", text)
        self.assertIn("deploy: allow_owner は process", text)

    def test_status_shows_record(self):
        lines, bad = gh.status_lines(self.env, fake_probe(process=True))
        self.assertFalse(bad)
        line = next(l for l in lines if l.startswith("app-running:"))
        self.assertIn("記録のファイルが無い → 例外にならない", line)
        self.launched()
        line = next(l for l in gh.status_lines(self.env, fake_probe(process=True))[0] if l.startswith("app-running:"))
        self.assertIn("owner probe、pid 4242 が動いている", line)
        self.launched(pid=999)
        line = next(l for l in gh.status_lines(self.env, fake_probe(process=True))[0] if l.startswith("app-running:"))
        self.assertIn("owner probe、pid 999 が動いていない", line)
        self.rec.write_text("{")
        line = next(l for l in gh.status_lines(self.env, fake_probe(process=True))[0] if l.startswith("app-running:"))
        self.assertIn("形が違う", line)

    def test_real_process(self):
        mock.patch.stopall()
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", "claude-guard-owner-test"])
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        g = self.default_guards()
        g["app-running"]["process"] = "claude-guard-owner-test"
        g["app-running"]["commands"] = [{"program": "^svcctl$", "block": ["quit"],
                                         "allow_owner": {"file": "$XDG_RUNTIME_DIR/svcctl/launched.json",
                                                         "option": "--owner"}}]
        self.write_config(g)
        self.launched(pid=child.pid)
        self.role("s-probe", "probe")
        self.assertIsNone(self.bash("svcctl --owner probe quit", session="s-probe"))
        self.launched(pid=os.getpid())                                       # 生きているが別のプロセス
        self.assertIsNotNone(self.bash("svcctl --owner probe quit", session="s-probe"))
        # 本物の hook（proc・pgrep を差し替えない）で、process で働いているときは例外が効き、速い
        self.launched(pid=child.pid)
        e = dict(os.environ, **self.env)
        e.pop("CLAUDE_GUARD_ALLOW", None)

        def run(c, sid):
            return subprocess.run([sys.executable, str(BIN), "hook"], text=True, capture_output=True, env=e,
                                  input=json.dumps(self.hook_input("Bash", {"command": c}, session=sid)))
        t0 = time.monotonic()
        r = run("svcctl --owner probe quit", "s-probe")
        self.assertLess(time.monotonic() - t0, 1.0)
        self.assertEqual((r.returncode, r.stdout), (0, ""))
        r = run("svcctl --owner probe quit", "s-other")
        self.assertIn("deny", r.stdout)
        # 旗が立てば「全員を止める」。起動した担当も止める
        gh.write_state(self.env, "app-running", "on", 5, "")
        r = run("svcctl --owner probe quit", "s-probe")
        self.assertIn("deny", r.stdout)


class ParkedSession(Base):
    """背景ジョブ（daemon）に移ったセッション: hook の session_id が新しい ID になり claude-state の記録が無い。
    Claude Code の sessions/<pid>.json の parkedJobId と jobId で元の対話セッションの役割を引く。"""
    PARENT = "cf7e6693-d1dd-4c53-a40e-c51ab074cf90"
    BG = "3294a010-8a2d-43cf-aa17-458961786793"
    HINT = AllowOwner.HINT
    write_owner_config = AllowOwner.write_owner_config      # AllowOwner の試験を二重に回さないよう、継がずに借りる
    launched = AllowOwner.launched
    role = AllowOwner.role

    def setUp(self):
        super().setUp()
        self.rec_dir = self.run_dir / "svcctl"
        self.rec_dir.mkdir()
        self.rec = self.rec_dir / "launched.json"
        self.write_owner_config()
        self.argv = {4242: ["./fullscreen-app", "--x"]}
        for p in (mock.patch("proc.argv", side_effect=lambda pid: self.argv.get(pid)),
                  mock.patch("proc.alive", side_effect=lambda pid: pid in self.argv)):
            p.start()
            self.addCleanup(p.stop)
        self.sess_dir = self.real_home / ".claude" / "sessions"
        self.sess_dir.mkdir(parents=True)
        self.launched()
        self.role(self.PARENT, "probe")

    def sess(self, file_pid, **data):
        (self.sess_dir / f"{file_pid}.json").write_text(json.dumps(data))

    def interactive(self, pid=1892661, sid=PARENT, parked="3294a010", name="probe"):
        self.sess(pid, pid=pid, sessionId=sid, kind="interactive", name=name, status="idle", parkedJobId=parked)

    def bg(self, pid=467655, sid=BG, job="3294a010", name="probe"):
        self.sess(pid, pid=pid, sessionId=sid, kind="bg", name=name, jobId=job, status="busy")

    def test_bg_session_gets_parent_role_and_owner_passes(self):
        self.interactive()
        self.bg()
        self.assertEqual(gh.session_role(self.env, self.BG), "probe")
        self.assertIsNone(self.bash("svcctl --owner probe quit", session=self.BG))       # allow_owner の端から端
        self.assertIsNotNone(self.bash("svcctl --owner other quit", session=self.BG))    # 別の名乗りは止める
        r = self.bash("svcctl quit", session=self.BG)                                     # 名乗り忘れの文も役割で出る
        self.assertIn(self.HINT, r or "")

    def test_end_to_end_through_decide(self):
        self.interactive()
        self.bg()
        data = self.hook_input("Bash", {"command": "svcctl --owner probe quit"}, session=self.BG)
        out = gh.decide(json.dumps(data), self.env, probe=fake_probe(process=True))
        self.assertIsNone(out)

    def test_own_record_wins_without_reading_sessions(self):
        self.role(self.BG, "ui")
        self.interactive()
        self.bg()
        with mock.patch.object(gh, "parked_session_role", side_effect=AssertionError("sessions を読んだ")):
            self.assertEqual(gh.session_role(self.env, self.BG), "ui")

    def test_parked_job_mismatch(self):
        self.interactive(parked="deadbeef")
        self.bg()
        self.assertIsNone(gh.session_role(self.env, self.BG))
        self.assertIsNotNone(self.bash("svcctl --owner probe quit", session=self.BG))

    def test_no_bg_record_does_not_fall_back_to_prefix(self):
        self.interactive()                                   # parkedJobId は BG の頭と同じだが bg の記録が無い
        self.assertIsNone(gh.session_role(self.env, self.BG))
        self.assertIsNotNone(self.bash("svcctl --owner probe quit", session=self.BG))

    def test_parent_state_missing_or_without_role(self):
        self.interactive()
        self.bg()
        (self.run_dir / "claude-state" / f"{self.PARENT}.json").unlink()
        self.assertIsNone(gh.session_role(self.env, self.BG))
        self.role(self.PARENT, None)
        self.assertIsNone(gh.session_role(self.env, self.BG))
        self.assertIsNotNone(self.bash("svcctl --owner probe quit", session=self.BG))

    def test_broken_empty_and_odd_records(self):
        self.interactive()
        self.bg()
        (self.sess_dir / "1.json").write_text("")                       # 書き直しの瞬間の空のファイル
        (self.sess_dir / "2.json").write_text("{broken")
        (self.sess_dir / "3.json").write_text("[1, 2]")
        self.sess(4, sessionId=None, kind="interactive", parkedJobId=["3294a010"])
        self.sess(5, sessionId=self.BG, kind="bg", jobId=None)          # jobId の無い bg 記録 → あいまい
        self.assertIsNone(gh.session_role(self.env, self.BG))
        (self.sess_dir / "5.json").unlink()
        self.assertEqual(gh.session_role(self.env, self.BG), "probe")   # 壊れたものは飛ばして引ける
        # bg の記録自体が壊れていれば None
        (self.sess_dir / "467655.json").write_text("")
        self.assertIsNone(gh.session_role(self.env, self.BG))
        self.assertIsNotNone(self.bash("svcctl --owner probe quit", session=self.BG))

    def test_odd_types_in_matching_records(self):
        self.sess(1892661, sessionId={"x": 1}, kind="interactive", parkedJobId="3294a010")
        self.bg()
        self.assertIsNone(gh.session_role(self.env, self.BG))
        self.sess(1892661, sessionId="../../etc", kind="interactive", parkedJobId="3294a010")
        self.assertIsNone(gh.session_role(self.env, self.BG))

    def test_no_sessions_dir(self):
        import shutil
        shutil.rmtree(self.sess_dir.parent)
        self.assertIsNone(gh.session_role(self.env, self.BG))
        env = {k: v for k, v in self.env.items() if k != "HOME"}         # HOME も無ければ探さない
        self.assertIsNone(gh.session_role(env, self.BG))

    def test_multiple_matches_are_ambiguous(self):
        self.interactive()
        self.interactive(pid=2, sid="other-parent")                     # 同じ parkedJobId の対話が 2 つ
        self.role("other-parent", "probe")
        self.bg()
        self.assertIsNone(gh.session_role(self.env, self.BG))
        (self.sess_dir / "2.json").unlink()
        self.bg(pid=3, job="aaaaaaaa")                                   # 同じ sessionId の bg が別の jobId で 2 つ
        self.assertIsNone(gh.session_role(self.env, self.BG))
        self.assertIsNotNone(self.bash("svcctl --owner probe quit", session=self.BG))

    def test_name_alone_is_not_evidence(self):
        self.interactive(parked=None)                                    # name は同じでも parkedJobId が無い
        self.bg()
        self.assertIsNone(gh.session_role(self.env, self.BG))

    def test_claude_config_dir(self):
        alt = Path(self.tmp.name) / "cfgdir" / "sessions"
        alt.mkdir(parents=True)
        self.interactive()
        self.bg()
        env = dict(self.env, CLAUDE_CONFIG_DIR=str(alt.parent))         # HOME の下は見ない
        self.assertIsNone(gh.session_role(env, self.BG))
        self.assertIsNotNone(self.bash("svcctl --owner probe quit", session=self.BG, env=env))
        for f in self.sess_dir.glob("*.json"):
            f.rename(alt / f.name)
        self.assertEqual(gh.session_role(env, self.BG), "probe")
        self.assertIsNone(self.bash("svcctl --owner probe quit", session=self.BG, env=env))
        self.assertIsNone(gh.session_role(self.env, self.BG))           # CLAUDE_CONFIG_DIR が無ければ HOME の下

    def test_any_exception_is_none_and_blocks(self):
        # OSError・ValueError 以外（深い入れ子の JSON の RecursionError）が外へ出ると hook 全体が素通しになる
        self.interactive()
        self.bg()
        n = 200000
        (self.sess_dir / "9.json").write_text("[" * n + "]" * n)
        with self.assertRaises(RecursionError):
            json.loads((self.sess_dir / "9.json").read_text())         # 前提: json が RecursionError を出す
        self.assertIsNone(gh.session_role(self.env, self.BG))
        self.assertIsNotNone(self.bash("svcctl --owner probe quit", session=self.BG))
        with mock.patch("parked._parked_session_role", side_effect=MemoryError()):  # 引き方は lib/parked.py
            self.assertIsNone(gh.parked_session_role(self.env, self.BG))

    def test_other_role_session_side_by_side(self):
        # 別の役割の対話セッション（別のジョブを持つ）が並んでいても、正しい側の役割を引く
        self.interactive()
        self.bg()
        other_parent, other_bg = "aaaa1111-0000-0000-0000-000000000000", "bbbb2222-0000-0000-0000-000000000000"
        self.role(other_parent, "ui")
        self.interactive(pid=11, sid=other_parent, parked="bbbb2222", name="ui")
        self.bg(pid=12, sid=other_bg, job="bbbb2222", name="ui")
        self.assertEqual(gh.session_role(self.env, self.BG), "probe")
        self.assertEqual(gh.session_role(self.env, other_bg), "ui")
        self.assertIsNone(self.bash("svcctl --owner probe quit", session=self.BG))
        self.assertIsNotNone(self.bash("svcctl --owner ui quit", session=self.BG))      # 別の役割の名乗りは止める
        self.assertIsNotNone(self.bash("svcctl --owner probe quit", session=other_bg))  # ui の背景ジョブは probe でない

    def test_non_interactive_record_is_not_parent(self):
        self.bg()
        self.sess(20, sessionId=self.PARENT, kind="bg", jobId="cccccccc", parkedJobId="3294a010")
        self.assertIsNone(gh.session_role(self.env, self.BG))
        self.sess(20, sessionId=self.PARENT, parkedJobId="3294a010")     # kind が無い記録も数えない
        self.assertIsNone(gh.session_role(self.env, self.BG))
        self.assertIsNotNone(self.bash("svcctl --owner probe quit", session=self.BG))

    def test_block_log_records_parent_role(self):
        self.interactive()
        self.bg()
        state = Path(self.tmp.name) / "state"
        env = dict(self.env, XDG_STATE_HOME=str(state))
        data = self.hook_input("Bash", {"command": "svcctl --owner other quit"}, session=self.BG)
        self.assertIsNotNone(gh.decide(json.dumps(data), env, probe=fake_probe(process=True)))
        lines = (state / "claude-kitty" / "guard" / "blocks.jsonl").read_text().splitlines()
        rec = json.loads(lines[-1])
        self.assertEqual((rec["ev"], rec["role"], rec["sid"]), ("guard-block", "probe", self.BG))


class OpenUnlessOwned(Base):
    """allow_owner の open_unless_owned: 占有（記録が生きていて owner が役割）でないゲームでは、だれの命令も止めない。"""
    NOW = 1_800_000_000

    def setUp(self):
        Base.setUp(self)
        self.rec_dir = self.run_dir / "svcctl"
        self.rec_dir.mkdir()
        self.rec = self.rec_dir / "launched.json"
        self.write_open_config()
        self.argv = {4242: ["./fullscreen-app", "--x"]}
        for name, fn in (("argv", lambda pid: self.argv.get(pid)), ("alive", lambda pid: pid in self.argv)):
            pt = mock.patch(f"proc.{name}", side_effect=fn)
            pt.start()
            self.addCleanup(pt.stop)
        self.role("s-a", "aom-a")
        self.role("s-b", "aom-b")

    role = AllowOwner.role

    def write_open_config(self, open_=True, block=None, **extra):
        g = self.default_guards()
        ao = {"file": "$XDG_RUNTIME_DIR/svcctl/launched.json", "option": "--owner", "env": "SVCCTL_OWNER"}
        if open_ is not None:
            ao["open_unless_owned"] = open_
        ao.update(extra)
        g["app-running"]["commands"] = [
            {"program": "^svcctl(\\.py)?$", "value_options": ["--owner"],
             "block": block if block is not None else
             ["window", "event", "quit", {"sub": "modhub", "if_any": ["publish"], "owner_only": True}],
             "allow_owner": ao}]
        self.write_config(g)

    def launched(self, owner="aom-a", pid=4242, coop=None):
        rec = {"v": 1, "pid": pid, "started_at": 1, "cmd": "launch"}
        if owner is not None:
            rec["owner"] = owner
        if coop is not None:
            rec["coop"] = coop
        self.rec.write_text(json.dumps(rec))

    def run_(self, c, session="s-b"):
        data = self.hook_input("Bash", {"command": c}, session=session)
        return gh.evaluate(data, self.env, fake_probe(process=True), now=self.NOW)

    FREE = ("svcctl --owner aom-b window open x", "python3 /x/svcctl.py --owner aom-b event ping",
            "svcctl window open x", "svcctl quit", "SVCCTL_OWNER=alice svcctl event x")
    # 別の役割の名前（s-b から aom-a）を名乗った形は、占有でないゲームでも止める（RoleMismatch）

    def test_default_is_unchanged(self):
        # 設定なし（と false）: 記録が無ければ今までどおり止める
        for v in (None, False):
            self.write_open_config(open_=v)
            for c in self.FREE:
                self.assertIsNotNone(self.run_(c), (v, c))
            self.launched(owner="alice")
            self.assertIsNotNone(self.run_("svcctl --owner aom-b window x"), v)
            self.rec.unlink()

    def test_no_record_passes_everyone(self):
        for s in ("s-b", "s-none"):
            for c in self.FREE:
                self.assertIsNone(self.run_(c, session=s), (s, c))

    def test_owner_not_role_or_missing_passes(self):
        stale = ({"with": "aom-b", "until": self.NOW - 60}, "bad", 5, {"with": [], "until": self.NOW + 60},
                 {"with": "aom-x", "until": self.NOW + 600})
        for owner in ("alice", None):
            for coop in (None,) + stale:
                if owner is None and coop is None:
                    self.rec.write_text(json.dumps({"v": 1, "pid": 4242}))       # owner も coop も無い（形の誤り）
                else:
                    self.launched(owner=owner, coop=coop)
                for c in self.FREE:
                    self.assertIsNone(self.run_(c), (owner, coop, c))

    def test_owned_game_keeps_check(self):
        self.launched(owner="aom-a")
        self.assertIsNone(self.run_("svcctl --owner aom-a window x", session="s-a"))
        r = self.run_("svcctl --owner aom-b window x", session="s-b")
        self.assertIsNotNone(r)
        self.assertNotIn("owner_only", r)
        self.assertIsNotNone(self.run_("svcctl window x", session="s-b"))
        self.assertIsNotNone(self.run_("svcctl --owner aom-a window x", session="s-b"))     # 名乗りだけでは通らない
        # 名乗り忘れの文は今までどおり（占有のゲームなので、名乗れば通る）
        self.assertIn("起動の記録の owner は aom-a（このセッションの役割）です。", self.run_("svcctl window x", session="s-a"))
        # 占有のゲームの期限切れの印は、今までどおり owner も止める
        self.launched(owner="aom-a", coop={"with": "aom-b", "until": self.NOW - 60})
        self.assertIn("共同作業の期限", self.run_("svcctl --owner aom-a window x", session="s-a") or "")
        # 生きている共同作業の with は通る
        self.launched(owner="aom-a", coop={"with": "aom-b", "until": self.NOW + 600})
        self.assertIsNone(self.run_("svcctl --owner aom-b window x", session="s-b"))

    def test_coop_on_owned_game_is_still_owned(self):
        # 担当が launch --coop で起動したゲームは占有（coop の印は占有かどうかに使わない）。with に無い担当は止まる
        self.role("s-c", "aom-c")
        self.launched(owner="aom-a", coop={"with": "aom-b", "until": self.NOW + 600})
        self.assertIsNone(self.run_("svcctl --owner aom-b window x", session="s-b"))
        self.assertIsNotNone(self.run_("svcctl --owner aom-c window x", session="s-c"))

    def test_argv_unreadable_counts_as_owned(self):
        # pid が生きていて引数だけ読めない: owner が役割なら占有の側（今までどおり、だれも通らない）
        self.argv[4242] = None
        self.launched(owner="aom-a")
        with mock.patch("proc.alive", return_value=True):
            self.assertIsNotNone(self.run_("svcctl --owner aom-b window x", session="s-b"))
            self.launched(owner="alice")                            # owner が役割でなければ占有でない
            self.assertIsNone(self.run_("svcctl --owner aom-b window x", session="s-b"))

    def test_dead_or_other_pid_is_not_owned(self):
        self.launched(owner="aom-a", pid=999)
        self.assertIsNone(self.run_("svcctl --owner aom-b window x"))
        self.argv[999] = ["/usr/bin/sleep", "100"]
        self.assertIsNone(self.run_("svcctl window x"))

    def test_owner_only_entry(self):
        c = "svcctl --owner aom-a modhub publish"
        for prep in (lambda: None, lambda: self.launched(owner="alice")):
            prep()
            r = self.run_(c, session="s-a")
            self.assertIsNotNone(r)
            self.assertIn("占有で起動したゲームでなくても止める項目（owner_only）", r)
            self.assertNotIn("通ります", r)
            self.assertIsNone(self.run_("svcctl modhub list", session="s-a"))     # if_any に当たらない形は対象外
            self.assertIsNone(self.run_("svcctl window x", session="s-a"))
        # owner_only の項目は今までの照合のまま: 人が起動したゲームの生きている共同作業の with は通り、ほかは止まる
        self.launched(owner=None, coop={"with": "aom-a", "until": self.NOW + 600})
        self.assertIsNone(self.run_(c, session="s-a"))
        self.assertIsNotNone(self.run_("svcctl --owner aom-b modhub publish", session="s-b"))
        r = self.run_("svcctl modhub publish", session="s-a")                     # 名乗り忘れの文は今までどおり（正しい）
        self.assertIn("共同作業の担当に aom-a（このセッションの役割）が入っています。", r or "")
        self.launched(owner=None, coop={"with": "aom-a", "until": self.NOW - 60})      # 期限切れの印: 今までの文
        r = self.run_(c, session="s-a")
        self.assertIn("共同作業の期限", r or "")
        self.assertIsNone(self.run_("svcctl --owner aom-b window x", session="s-b"))  # 印のない項目は通る
        self.launched(owner="aom-a")                                   # 占有: owner は通り、ほかは止まる
        self.assertIsNone(self.run_(c, session="s-a"))
        r = self.run_("svcctl --owner aom-b modhub publish", session="s-b")
        self.assertIsNotNone(r)
        self.assertNotIn("owner_only", r)

    def test_owner_only_string_form_and_marked_wins(self):
        self.write_open_config(block=["window", {"sub": "quit", "owner_only": True}])
        self.assertIsNone(self.run_("svcctl window x"))
        self.assertIsNotNone(self.run_("svcctl quit"))
        # 同じ block に印あり・なしの両方: 印ありが勝つ
        self.write_open_config(block=["quit", {"sub": "quit", "owner_only": True}, "window"])
        self.assertIsNotNone(self.run_("svcctl quit"))
        self.write_open_config(block=[{"sub": "quit", "owner_only": True}, "quit"])
        self.assertIsNotNone(self.run_("svcctl quit"))
        # 別の項目に当たる場合（印なしの項目と、例外の無い項目）: どちらかが止めれば止める
        g = json.loads(self.cfg.read_text())["guard_hook"]["guards"]
        g["app-running"]["commands"].append({"program": "^svcctl$", "block": ["window"]})
        self.write_config(g)
        self.assertIsNotNone(self.run_("svcctl window x"))

    def test_paths_still_blocked(self):
        for prep in (lambda: None, lambda: self.launched(owner="aom-a")):
            prep()
            self.assertIsNotNone(self.run_(f"svcctl window x > {self.shared_dir}/x", session="s-a"))
            self.assertIsNotNone(self.run_(f"git -C {self.shared_dir} pull", session="s-a"))
            data = self.hook_input("Write", {"file_path": f"{self.shared_dir}/m1/a.lua"}, session="s-a")
            self.assertIsNotNone(gh.evaluate(data, self.env, fake_probe(process=True), now=self.NOW))

    def test_flag_blocks_everyone(self):
        gh.write_state(self.env, "app-running", "on", 10, "maintenance", now=self.NOW)
        for c in self.FREE:
            self.assertIsNotNone(self.run_(c), c)
        line = next(l for l in gh.status_lines(self.env, fake_probe(process=True), now=self.NOW)[0]
                    if l.startswith("app-running:"))
        self.assertIn("旗（ロック）の間は使わない", line)
        self.assertNotIn("占有でない", line)

    def test_no_process_guard_does_not_open(self):
        # process の無いガード（command で働く）では記録の pid を確認できないので、占有でない扱いで開けない
        g = self.default_guards()
        g["deploy"]["command"] = ["true"]
        g["deploy"]["commands"] = [{"program": "^svcctl$", "block": ["quit"],
                                    "allow_owner": {"file": "$XDG_RUNTIME_DIR/svcctl/launched.json",
                                                    "option": "--owner", "open_unless_owned": True}}]
        self.write_config(g)
        data = self.hook_input("Bash", {"command": "svcctl quit"})
        r = gh.evaluate(data, self.env, fake_probe(command=True), now=self.NOW)
        self.assertIn("deploy", r or "")

    def test_unknown_roles_count_as_owned(self):
        # 役割の名前が 1 つも読めない: owner のある記録は占有とみなす（担当の e2e を全員に開けない）
        for f in (self.run_dir / "claude-state").glob("*.json"):
            f.unlink()
        self.launched(owner="aom-a")
        self.assertIsNotNone(self.run_("svcctl --owner aom-b window x", session="s-b"))
        line = next(l for l in gh.status_lines(self.env, fake_probe(process=True), now=self.NOW)[0]
                    if l.startswith("app-running:"))
        self.assertIn("役割の名前が読めない", line)
        self.rec.unlink()                                       # 記録が無ければ、役割が読めなくても占有でない
        self.assertIsNone(self.run_("svcctl --owner aom-b window x", session="s-b"))
        # 名簿にある役割は役割
        roster = self.real_home / ".local/share/claude-kitty"
        roster.mkdir(parents=True)
        (roster / "roster.json").write_text(json.dumps({"sessions": {"aom-a": {}}}))
        self.launched(owner="alice")
        self.assertIsNone(self.run_("svcctl window x"))
        self.launched(owner="aom-a")
        self.assertIsNotNone(self.run_("svcctl window x"))

    def test_config_problems(self):
        for v in ("yes", 1, None, [True]):
            g = self.default_guards()
            g["app-running"]["commands"] = [{"program": "^svcctl$", "block": ["quit"],
                                             "allow_owner": {"file": "$XDG_RUNTIME_DIR/svcctl/launched.json",
                                                             "option": "--owner", "open_unless_owned": v}}]
            self.write_config(g)
            _, problems = gh.load_guard_config(self.env)
            self.assertTrue(any("open_unless_owned は true / false" in p for p in problems), v)
            self.assertIsNotNone(self.run_("svcctl quit"), v)                  # 例外ごと使わない（止める）
        for v in ("yes", 1, None):
            self.write_open_config(block=["window", {"sub": "quit", "owner_only": v}])
            _, problems = gh.load_guard_config(self.env)
            self.assertTrue(any("owner_only は true / false" in p for p in problems), v)
            self.assertIsNotNone(self.run_("svcctl quit"), v)                  # 印ありとみなす（止める）
            self.assertIsNone(self.run_("svcctl window x"), v)
        self.write_open_config(block=["window", {"sub": "quit", "owner_only": False}])
        self.assertEqual(gh.load_guard_config(self.env)[1], [])
        self.assertIsNone(self.run_("svcctl quit"))
        g = json.loads(self.cfg.read_text())["guard_hook"]["guards"]
        g["app-running"]["allow_commands"] = [{"program": "^svcctl$", "block": [{"sub": "quit", "owner_only": True}]}]
        self.write_config(g)
        self.assertTrue(any("owner_only は commands の項目でだけ" in p for p in gh.load_guard_config(self.env)[1]))

    def test_status(self):
        def line():
            return next(l for l in gh.status_lines(self.env, fake_probe(process=True), now=self.NOW)[0]
                        if l.startswith("app-running:"))
        self.assertIn("記録のファイルが無い → 占有でない: だれの命令も止めない（owner_only の 1 件を除く）", line())
        self.launched(owner="alice", coop={"with": "aom-b", "until": self.NOW - 60})
        t = line()
        self.assertIn("owner alice（役割でない）、pid 4242 が動いている → 占有でない", t)
        self.assertIn("占有でないので照合に使わない", t)
        self.assertNotIn("誰も通さない", t)
        self.assertNotIn("担当の命令は止める", t)
        self.launched(owner="aom-a", pid=999)
        self.assertIn("pid 999 が動いていない → 占有でない", line())
        self.launched(owner="aom-a")
        self.assertIn("owner aom-a、pid 4242 が動いている → 占有: aom-a は通す（役割も同じとき）", line())
        self.write_open_config(open_=None)                          # 設定なしは今までの文
        self.assertIn("owner aom-a、pid 4242 が動いている → aom-a は通す", line())

    def test_playtest_state_unchanged(self):
        self.assertEqual(gh.playtest_state(self.env, "app-running", running=lambda p: True)[0], "human")
        self.launched(owner="aom-a")
        self.assertEqual(gh.playtest_state(self.env, "app-running", running=lambda p: True, now=self.NOW)[0], "e2e")


class Coop(Base):
    """共同作業（起動の記録の coop）: 期限内で pid が生きていれば、with の担当も owner と同じ照合で通す。"""
    NOW = 1_800_000_000          # 2027-01-15 17:00 JST

    def setUp(self):
        Base.setUp(self)
        self.rec_dir = self.run_dir / "svcctl"
        self.rec_dir.mkdir()
        self.rec = self.rec_dir / "launched.json"
        self.write_owner_config()
        self.argv = {4242: ["./fullscreen-app", "--x"]}
        for name, fn in (("argv", lambda pid: self.argv.get(pid)), ("alive", lambda pid: pid in self.argv)):
            pt = mock.patch(f"proc.{name}", side_effect=fn)
            pt.start()
            self.addCleanup(pt.stop)

    write_owner_config = AllowOwner.write_owner_config
    role = AllowOwner.role

    def launched(self, owner="aom-master", pid=4242, coop=None, **kw):
        rec = {"v": 1, "pid": pid, "started_at": 1, "cmd": "launch"}
        if owner is not None:
            rec["owner"] = owner
        if coop is not None:
            rec["coop"] = coop
        rec.update(kw)
        self.rec.write_text(json.dumps(rec))

    def coop(self, who="probe", **kw):
        return dict({"with": who, "reason": "一緒に列車を走らせる", "since": self.NOW - 60, "until": self.NOW + 3600}, **kw)

    def bash(self, command, session="s-probe", env=None):
        data = self.hook_input("Bash", {"command": command}, None, session)
        return gh.evaluate(data, env or self.env, fake_probe(process=True), now=self.NOW)

    def status(self):
        return next(l for l in gh.status_lines(self.env, fake_probe(process=True), now=self.NOW)[0]
                    if l.startswith("app-running:"))

    def test_coop_member_passes(self):
        self.launched(coop=self.coop())
        self.role("s-probe", "probe")
        for c in ("svcctl --owner probe quit", "SVCCTL_OWNER=probe svcctl deploy"):
            self.assertIsNone(self.bash(c), c)

    def test_hint_for_coop_member_without_claim(self):
        self.launched(coop=self.coop())
        self.role("s-probe", "probe")
        self.role("s-ui", "ui")
        r = self.bash("svcctl quit")
        self.assertIn("共同作業の担当に probe（このセッションの役割）が入っています。"
                      "サブコマンドより前に `--owner probe` を付けるか、環境変数 SVCCTL_OWNER=probe を前に付ければ通ります。", r or "")
        r = self.bash("svcctl quit", session="s-ui")                        # with に無い担当
        self.assertIsNotNone(r)
        self.assertNotIn("通ります", r)
        self.launched(owner=None, coop=self.coop())                         # 人が起動した記録（owner なし）でも同じ
        self.assertIn("共同作業の担当に probe", self.bash("svcctl quit") or "")
        self.launched(coop=self.coop(until=self.NOW - 60))                  # 期限切れは期限切れの文だけ
        r = self.bash("svcctl quit")
        self.assertIn(self.EXPIRED_TEXT, r or "")
        self.assertNotIn("通ります", r)
        self.launched(owner="probe", coop="probe")                          # 形の誤りの印: owner にも足さない
        r = self.bash("svcctl quit")
        self.assertIn("共同作業の印の形が正しくない", r or "")
        self.assertNotIn("通ります", r)

    def test_without_coop_unchanged(self):
        self.launched()                                                     # owner は別の担当、印なし
        self.role("s-probe", "probe")
        self.assertIsNotNone(self.bash("svcctl --owner probe quit"))

    def test_other_member_or_role_blocked(self):
        self.launched(coop=self.coop())
        self.role("s-probe", "probe")
        self.role("s-ui", "ui")
        self.assertIsNotNone(self.bash("svcctl --owner ui quit", session="s-ui"))       # with に無い担当
        self.assertIsNotNone(self.bash("svcctl --owner probe quit", session="s-ui"))    # 名乗りと役割が違う
        self.assertIsNotNone(self.bash("svcctl quit"))                                  # 名乗らない

    def test_expired_or_broken_coop_blocked(self):
        self.role("s-probe", "probe")
        for c in (self.coop(until=self.NOW), self.coop(until=self.NOW - 1), self.coop(until="later"),
                  self.coop(until=True), self.coop(who=""), self.coop(who=[]), self.coop(who=["probe", 3]),
                  self.coop(until=self.NOW + 8 * 24 * 3600), self.coop(until=1e20),
                  {"with": "probe"}, "probe", ["probe"]):
            self.launched(coop=c)
            self.assertIsNotNone(self.bash("svcctl --owner probe quit"), c)

    def test_nan_or_infinite_until(self):
        # json は NaN・Infinity を読む。形の誤りの印 = ユーザーがいる扱い（owner も止める）で、status も落ちない
        self.role("s-probe", "probe")
        self.role("s-m", "m")
        for v in ("NaN", "Infinity", "-Infinity"):
            self.rec.write_text('{"v": 1, "owner": "m", "pid": 4242, "coop": {"with": "probe", "until": %s, "since": NaN}}' % v)
            self.assertIsNotNone(self.bash("svcctl --owner probe quit"), v)
            r = self.bash("svcctl --owner m quit", session="s-m")
            self.assertIn("共同作業の印の形が正しくない", r or "", v)
            self.assertIn("共同作業: 印の形が正しくない。ユーザーがいる扱いで、担当の命令は止める", self.status(), v)
        self.rec.write_text('{"v": 1, "owner": "m", "pid": 4242, "coop": {"with": "probe", "until": %d, "since": NaN}}'
                            % (self.NOW + 60))
        self.assertIn("共同作業: probe", self.status())                     # since が NaN でも表示だけの欄

    # ---- 期限切れ・形の誤りの印: ユーザーがいる扱い（owner も with も止める） ----

    EXPIRED_TEXT = "共同作業の期限（16:59 JST）が切れた。続けるならユーザーと決めてから coop start で延ばす（サブエージェントには打たせない）。終えるなら coop end"

    def test_expired_coop_blocks_owner(self):
        self.launched(owner="master", coop=self.coop(until=self.NOW - 60))
        self.role("s-master", "master")
        r = self.bash("svcctl --owner master quit", session="s-master")
        self.assertIsNotNone(r)
        self.assertIn(self.EXPIRED_TEXT, r)

    def test_expired_coop_blocks_with_member(self):
        self.launched(owner="master", coop=self.coop(until=self.NOW - 60))
        self.role("s-probe", "probe")
        for c in ("svcctl --owner probe quit", "SVCCTL_OWNER=probe svcctl deploy"):
            r = self.bash(c)
            self.assertIsNotNone(r, c)
            self.assertIn(self.EXPIRED_TEXT, r, c)
        self.launched(owner=None, coop=self.coop(until=self.NOW))            # 期限ちょうども切れ
        self.assertIn("共同作業の期限（17:00 JST）が切れた", self.bash("svcctl --owner probe quit") or "")

    def test_expired_coop_with_other_pid_is_unchanged(self):
        # ゲームが終わって pid が違えば記録ごと無効: 今までどおり止める（期限切れの文は付けない）
        self.role("s-master", "master")
        self.launched(owner="master", pid=999, coop=self.coop(until=self.NOW - 60))
        r = self.bash("svcctl --owner master quit", session="s-master")
        self.assertIsNotNone(r)
        self.assertNotIn("共同作業", r)
        self.launched(owner="master", coop=self.coop(until=self.NOW - 60))
        self.assertIsNotNone(self.bash("svcctl --owner master quit", session="s-master"))
        self.launched(owner="master")                                       # 新しい起動の記録（印なし）: owner は通る
        self.assertIsNone(self.bash("svcctl --owner master quit", session="s-master"))

    def test_coop_end_leftover_is_unchanged(self):
        # coop end のあと（coop のキーが消えて coopChanges だけ）は印でない: owner は通り、with だった担当は止まる
        self.launched(owner="master", coopChanges=3)
        self.role("s-master", "master")
        self.role("s-probe", "probe")
        self.assertIsNone(self.bash("svcctl --owner master quit", session="s-master"))
        r = self.bash("svcctl --owner probe quit")
        self.assertIsNotNone(r)
        self.assertNotIn("共同作業", r)
        self.launched(owner="master", coop=None)
        self.rec.write_text(json.dumps({"v": 1, "owner": "master", "pid": 4242, "coop": None}))   # null も印なし
        self.assertIsNone(self.bash("svcctl --owner master quit", session="s-master"))

    def test_broken_coop_blocks_owner(self):
        self.role("s-master", "master")
        self.role("s-probe", "probe")
        for c in (self.coop(until=self.NOW + 8 * 24 * 3600), self.coop(until=1e20), self.coop(until="later"),
                  self.coop(until=True), self.coop(until=0), self.coop(until=-5), self.coop(who=""), self.coop(who=[]),
                  self.coop(who=["probe", 3]), {"with": "probe"}, "probe", ["probe"]):
            self.launched(owner="master", coop=c)
            r = self.bash("svcctl --owner master quit", session="s-master")
            self.assertIn("共同作業の印の形が正しくない", r or "", c)
            self.assertIsNotNone(self.bash("svcctl --owner probe quit"), c)
            self.assertIn("共同作業: 印の形が正しくない", self.status(), c)
        for c in ("probe", ["probe"], self.coop(until=1e20)):              # owner の無い記録の形の誤りの印も同じ
            self.launched(owner=None, coop=c)
            self.assertIn("共同作業の印の形が正しくない", self.bash("svcctl --owner probe quit") or "", c)
            self.assertIn("共同作業: 印の形が正しくない", self.status(), c)

    def test_stale_coop_under_flag_keeps_flag_wording(self):
        # 旗の間は例外をもともと使わない: 断りの文に期限切れの文は足さない
        self.launched(owner="master", coop=self.coop(until=self.NOW - 60))
        self.role("s-master", "master")
        gh.write_state(self.env, "app-running", "on", 10, "maintenance", now=self.NOW)
        r = self.bash("svcctl --owner master quit", session="s-master")
        self.assertIsNotNone(r)
        self.assertNotIn("共同作業の期限", r)

    def test_pid_dead_or_other_process_blocked(self):
        self.role("s-probe", "probe")
        self.launched(pid=999, coop=self.coop())
        self.assertIsNotNone(self.bash("svcctl --owner probe quit"))
        self.argv[999] = ["/usr/bin/sleep", "100"]
        self.assertIsNotNone(self.bash("svcctl --owner probe quit"))

    def test_owner_less_record_with_coop(self):
        # 人が --owner なしで起動して、共同作業の印だけを付けた形
        self.role("s-probe", "probe")
        self.launched(owner=None, coop=self.coop())
        self.assertIsNone(self.bash("svcctl --owner probe quit"))
        self.rec.write_text(json.dumps({"v": 1, "owner": None, "pid": 4242, "coop": self.coop()}))   # owner: null も同じ
        self.assertIsNone(self.bash("svcctl --owner probe quit"))
        self.launched(owner=None)                                           # owner も coop も無い → 形が違う
        self.assertIsNotNone(self.bash("svcctl --owner probe quit"))
        self.assertIn("形が違う", self.status())
        self.launched(owner=None, coop=self.coop(until=self.NOW - 1))       # 期限切れ: 誰も通さない
        self.assertIsNotNone(self.bash("svcctl --owner probe quit"))

    def test_with_list(self):
        self.launched(owner=None, coop=self.coop(who=["ui", "probe"]))
        self.role("s-probe", "probe")
        self.role("s-ui", "ui")
        self.role("s-text", "text")
        self.assertIsNone(self.bash("svcctl --owner probe quit"))
        self.assertIsNone(self.bash("svcctl --owner ui quit", session="s-ui"))
        self.assertIsNotNone(self.bash("svcctl --owner text quit", session="s-text"))

    def test_owner_still_passes_with_coop(self):
        self.launched(owner="master", coop=self.coop())
        self.role("s-master", "master")
        self.assertIsNone(self.bash("svcctl --owner master quit", session="s-master"))

    def test_paths_and_git_still_blocked(self):
        self.launched(coop=self.coop())
        self.role("s-probe", "probe")
        for c in (f"echo x > {self.shared_dir}/a", f"cp /tmp/x {self.shared_dir}/m1/",
                  f"cd {self.shared_dir}/m1 && git pull", f"git -C {self.shared_dir}/m1 checkout main",
                  f"svcctl --owner probe quit > {self.shared_dir}/log"):
            self.assertIsNotNone(self.bash(c), c)
        data = self.hook_input("Write", {"file_path": f"{self.shared_dir}/m1/a.lua"}, None, "s-probe")
        self.assertIsNotNone(gh.evaluate(data, self.env, fake_probe(process=True), now=self.NOW))

    def test_flag_or_lock_disables_coop(self):
        self.launched(coop=self.coop())
        self.role("s-probe", "probe")
        gh.write_state(self.env, "app-running", "on", 10, "maintenance", now=self.NOW)
        self.assertIsNotNone(self.bash("svcctl --owner probe quit"))
        self.assertIn("（旗（ロック）の間は使わない）", self.status())
        gh.remove_state(self.env, "app-running", "on")
        self.assertTrue(gh.acquire(self.env, "app-running", 10, "deploy", "s-deployer", now=self.NOW)[0])
        self.assertIsNotNone(self.bash("svcctl --owner probe quit"))

    def test_status_line(self):
        self.launched(coop=self.coop())
        line = self.status()
        self.assertIn("共同作業: probe、18:00（JST）まで（一緒に列車を走らせる）", line)
        self.assertNotIn("セーブ", line)
        self.launched(owner=None, coop=self.coop(who=["ui", "probe"], reason=""))
        line = self.status()
        self.assertIn("owner なし、pid 4242 が動いている", line)
        self.assertIn("共同作業: ui, probe、18:00（JST）まで", line)
        self.launched(coop=self.coop(until=self.NOW - 60))
        line = self.status()
        self.assertIn("共同作業: 期限切れ（16:59）。ユーザーがいる扱いで、担当の命令は止める", line)
        self.assertIn("owner aom-master、pid 4242 が動いている → 共同作業の印が期限切れなので誰も通さない", line)
        self.assertNotIn("aom-master は通す", line)
        self.launched(pid=999, coop=self.coop())
        self.assertNotIn("共同作業", self.status())
        self.launched(pid=999, coop=self.coop(until=self.NOW - 60))          # ゲームが終わった: 印は無効
        self.assertNotIn("共同作業", self.status())
        self.launched(coopChanges=3)                                        # coop end のあと
        line = self.status()
        self.assertNotIn("共同作業", line)
        self.assertIn("aom-master は通す", line)

    def test_status_save_changes(self):
        self.launched(coop=self.coop(modified=True, changes=3))
        self.assertIn("（一緒に列車を走らせる）、プレイ用のセーブを 3 回変えた", self.status())
        # 欄が無い・形が違うときは黙って省く（判定にも使わない）
        self.role("s-probe", "probe")
        for extra in ({"modified": True}, {"changes": 3}, {"modified": "yes", "changes": 3},
                      {"modified": True, "changes": "3"}, {"modified": True, "changes": True},
                      {"modified": True, "changes": 0}, {"modified": False, "changes": 2}):
            self.launched(coop=self.coop(**extra))
            line = self.status()
            self.assertIn("共同作業: probe", line, extra)
            self.assertNotIn("セーブ", line, extra)
            self.assertIsNone(self.bash("svcctl --owner probe quit"), extra)


class RoleMismatch(Base):
    """allow_owner（same_role）の項目のプログラムを、このセッションと別の役割の名前で名乗った呼び出しは、
    ガードが働いていなくても止める（別の役割の名前で起動すると、起動した本人が自分で止められなくなるため）。"""

    MSG = "名乗った owner probe は、このセッションの役割 probe-2 と違います"
    WAYS = "サブコマンドより前に `--owner probe-2` を付けるか、環境変数 SVCCTL_OWNER=probe-2 を前に付けてください"
    role = AllowOwner.role

    def setUp(self):
        super().setUp()
        self.rec_dir = self.run_dir / "svcctl"
        self.rec_dir.mkdir()
        self.rec = self.rec_dir / "launched.json"
        self.write_cfg()
        self.argv = {4242: ["./fullscreen-app", "--x"]}
        for name, fn in (("argv", lambda pid: self.argv.get(pid)), ("alive", lambda pid: pid in self.argv)):
            pt = mock.patch(f"proc.{name}", side_effect=fn)
            pt.start()
            self.addCleanup(pt.stop)
        self.role("s-probe", "probe")
        self.role("s-p2", "probe-2")

    def write_cfg(self, guard_extra=None, **extra):
        g = self.default_guards()
        ao = {"file": "$XDG_RUNTIME_DIR/svcctl/launched.json", "option": "--owner", "env": "SVCCTL_OWNER"}
        ao.update(extra)
        g["app-running"]["commands"] = [{"program": "^svcctl(\\.py)?$", "block": ["deploy", "quit"], "allow_owner": ao}]
        g["app-running"]["allow_commands"] = [{"regex": "^svcctl(\\.py)? .*launch .*--dry-run"}]
        g["app-running"].update(guard_extra or {})
        self.write_config(g)

    def launched(self, owner="probe", pid=4242, **kw):
        self.rec.write_text(json.dumps(dict({"v": 1, "owner": owner, "pid": pid, "started_at": 1, "cmd": "launch"}, **kw)))

    def run_(self, c, session="s-p2", process=False, env=None, calls=None, blocks=None):
        data = self.hook_input("Bash", {"command": c}, session=session)
        return gh.evaluate(data, env or self.env, fake_probe(process=process, calls=calls), blocks=blocks)

    LAUNCHES = ("svcctl --owner probe launch", "python3 /x/svcctl.py --owner=probe launch",
                "SVCCTL_OWNER=probe svcctl launch", "env SVCCTL_OWNER=probe svcctl.py launch",
                "export SVCCTL_OWNER=probe; svcctl launch", "bash -c 'svcctl --owner probe launch'",
                "bash -lc 'SVCCTL_OWNER=probe svcctl launch'", 'echo "$(svcctl --owner probe launch)"',
                "cd /x && nohup svcctl --owner probe launch &", "svcctl --owner probe status",
                "bash <<'EOF'\nsvcctl --owner probe launch\nEOF", 'T="svcctl --owner probe"; "$T" launch',
                'S=svcctl; "$S" --owner probe launch')

    def test_blocked_before_process_runs(self):
        for c in self.LAUNCHES:
            calls, blocks = [], []
            r = self.run_(c, calls=calls, blocks=blocks)
            self.assertIsNotNone(r, c)
            self.assertIn(self.MSG, r, c)
            self.assertIn(self.WAYS, r, c)
            self.assertEqual(calls, [], c)                   # 働く条件は調べない（名乗りだけで決まる）
            self.assertEqual(blocks, [("app-running", "owner")], c)
        r = self.run_("svcctl launch", env=dict(self.env, SVCCTL_OWNER="probe"))   # hook の環境の名乗り
        self.assertIn(self.MSG, r or "")
        self.assertIsNone(self.run_("svcctl --owner probe-2 launch"))             # 文のとおりに名乗れば通る
        self.assertIsNone(self.run_("SVCCTL_OWNER=probe-2 svcctl launch"))
        self.assertIsNone(self.run_("SVCCTL_OWNER=probe svcctl --owner probe-2 launch"))   # --owner が先

    def test_blocked_while_running_with_this_reason(self):
        self.launched(owner="probe")
        for c in ("svcctl --owner probe quit", "SVCCTL_OWNER=probe svcctl deploy", "svcctl --owner probe launch"):
            r = self.run_(c, process=True)
            self.assertIn(self.MSG, r or "", c)
            self.assertNotIn("働いている間", r, c)            # 名乗りの誤りの文だけ（重ねない）
        self.assertIsNone(self.run_("svcctl --owner probe quit", session="s-probe", process=True))   # 本人は通る
        # ほかの理由（保護したパスへの書き込み）は今までどおり重ねて出す
        r = self.run_(f"svcctl --owner probe quit > {self.shared_dir}/x", process=True)
        self.assertIn(self.MSG, r or "")
        self.assertIn("働いている間", r)

    def test_not_blocked_cases(self):
        self.role("s-blank", None)
        for c, s in (("svcctl --owner probe launch", "s-none"),          # 役割の記録が無い
                     ("svcctl --owner probe launch", "s-blank"),         # ペインに role が無い
                     ("svcctl launch", "s-p2"),                          # 名乗っていない
                     ("svcctl --owner= launch", "s-p2"),
                     ("svcctl --owner alice launch", "s-p2"),            # 役割の名前でない（人の名前など）
                     ("svcctl --owner probe-2 launch", "s-p2"),          # 自分の役割
                     ("svcctl launch --owner probe", "s-p2"),            # サブコマンドの後は名乗りでない
                     ("echo svcctl --owner probe launch", "s-p2"),       # プログラムの呼び出しでない
                     ("svcctl --owner probe launch --help", "s-p2"),     # 使い方を見るだけ
                     ("svcctl --owner probe launch --dry-run", "s-p2"),  # allow_commands の形
                     ("CLAUDE_GUARD_ALLOW=app-running svcctl --owner probe launch", "s-p2")):
            self.assertIsNone(self.run_(c, session=s), (c, s))
        self.assertIsNone(gh.evaluate({"tool_name": "Bash", "tool_input": {"command": "svcctl --owner probe launch"},
                                       "cwd": str(self.real_home)}, self.env, fake_probe()))    # session_id が無い
        gh.write_state(self.env, "app-running", "allow", 10, "e2e")       # 許可の間
        self.assertIsNone(self.run_("svcctl --owner probe launch"))
        gh.remove_state(self.env, "app-running", "allow")
        self.write_cfg(same_role=False)                                   # 役割を見ない設定
        self.assertIsNone(self.run_("svcctl --owner probe launch"))
        self.write_cfg(guard_extra={"enabled": False})                    # 無効のガード
        self.assertIsNone(self.run_("svcctl --owner probe launch"))
        self.write_config(self.default_guards())                          # allow_owner の無い項目
        self.assertIsNone(self.run_("svcctl --owner probe deploy"))

    def test_coop_with_names_own_role(self):
        # 共同作業の with の担当は自分の役割の名前を名乗るので、この検査で止まらない
        self.launched(owner="probe", coop={"with": ["probe-2"], "until": time.time() + 600})
        self.assertIsNone(self.run_("svcctl --owner probe-2 quit", process=True))
        self.assertIsNone(self.run_("SVCCTL_OWNER=probe-2 svcctl quit", process=True))
        self.assertIsNone(self.run_("svcctl --owner probe quit", session="s-probe", process=True))

    def test_flag_and_lock(self):
        # 旗・ロックの間も名乗りの誤りは止める。旗は全員を止めるので、block の形には旗の理由も重ねる
        gh.write_state(self.env, "app-running", "on", 10, "maintenance")
        r = self.run_("svcctl --owner probe launch")
        self.assertIn(self.MSG, r or "")
        self.assertNotIn("働いている間", r)
        r = self.run_("svcctl --owner probe quit")
        self.assertIn(self.MSG, r or "")
        self.assertIn("働いている間", r)
        self.assertIsNotNone(self.run_("svcctl --owner probe-2 quit"))    # 名乗りが正しくても旗で止まる
        self.assertIsNone(self.run_("svcctl --owner probe-2 launch"))
        gh.remove_state(self.env, "app-running", "on")
        self.assertTrue(gh.acquire(self.env, "app-running", 10, "deploy", "s-p2")[0])   # ロックの持ち主は止めない
        self.assertIsNone(self.run_("svcctl --owner probe launch"))

    def test_one_way_config(self):
        self.write_cfg(env=None)
        r = self.run_("svcctl --owner probe launch")
        self.assertIn("サブコマンドより前に `--owner probe-2` を付けてください", r or "")
        self.assertNotIn("環境変数", r)
        self.write_cfg(option=None)
        r = self.run_("SVCCTL_OWNER=probe svcctl launch")
        self.assertIn("環境変数 SVCCTL_OWNER=probe-2 を前に付けてください", r or "")
        self.assertNotIn("--owner", r)

    def test_role_from_roster(self):
        # 役割の名前は名簿からも読む（claude-state に記録の無い役割）
        roster = self.run_dir / "roster"
        roster.mkdir()
        (roster / "roster.json").write_text(json.dumps({"sessions": {"other-role": {}}}))
        env = dict(self.env, CLAUDE_ROSTER_DIR=str(roster))
        r = self.run_("svcctl --owner other-role launch", env=env)
        self.assertIn("名乗った owner other-role は、このセッションの役割 probe-2 と違います", r or "")

    def test_open_unless_owned_still_checks_name(self):
        # 占有でないゲーム（open_unless_owned）でも、別の役割の名前の名乗りは止める（起動の時点がこれに当たる）
        self.write_cfg(open_unless_owned=True)
        self.assertIn(self.MSG, self.run_("SVCCTL_OWNER=probe svcctl quit", process=True) or "")
        self.assertIsNone(self.run_("SVCCTL_OWNER=alice svcctl quit", process=True))
        self.assertIsNone(self.run_("svcctl quit", process=True))
        self.assertIsNone(self.run_("SVCCTL_OWNER=probe svcctl quit", session="s-none", process=True))   # 役割が分からない


class Robustness(Base):
    def run_hook(self, stdin, env=None):
        e = dict(os.environ, **(env or self.env))
        e.pop("CLAUDE_GUARD_ALLOW", None)
        return subprocess.run([sys.executable, str(BIN), "hook"], input=stdin, text=True, capture_output=True, env=e)

    def test_broken_json_exit0(self):
        for s in ("", "{", "[]", "null", json.dumps({"tool_name": 3}), json.dumps({"tool_name": "Bash", "tool_input": "x"})):
            r = self.run_hook(s)
            self.assertEqual(r.returncode, 0, s)
            self.assertEqual(r.stdout, "")

    def test_bad_configs_pass(self):
        for text in ("{", "[]", json.dumps({"guard_hook": []}), json.dumps({"guard_hook": {"guards": []}}),
                     json.dumps({"guard_hook": {"guards": {"x": {"process": "(", "paths": [str(self.shared_dir)]}}}}),
                     json.dumps({"guard_hook": {"guards": {"x": {"process": 3, "paths": 5}}}}),
                     json.dumps({"guard_hook": {"guards": {"x": {"process": "^a", "commands": [{"regex": "("}]}}}})):
            self.cfg.write_text(text)
            r = self.run_hook(json.dumps(self.hook_input("Bash", {"command": f"rm -rf {self.shared_dir}"})))
            self.assertEqual(r.returncode, 0, text)
            self.assertEqual(r.stdout, "", text)
        self.assertTrue((self.run_dir / "claude-guard" / "errors.log").exists())

    def test_bad_entry_keeps_other_guards(self):
        g = self.default_guards()
        g["broken"] = {"process": "(", "paths": ["relative/path"]}
        self.write_config(g)
        self.assertIsNotNone(self.bash("svcctl deploy a"))
        lines, bad = gh.status_lines(self.env, fake_probe())
        self.assertTrue(bad)
        self.assertTrue(any(l.startswith("問題:") and "broken" in l for l in lines))

    def test_status_shows_each_guard(self):
        gh.acquire(self.env, "deploy", 10, "v1", "sA")
        gh.write_state(self.env, "app-running", "allow", 30, "e2e")
        lines, bad = gh.status_lines(self.env, fake_probe(process=True))
        self.assertFalse(bad)
        text = "\n".join(lines)
        self.assertIn("app-running: 働いている（プロセス", text)
        self.assertIn("許可あり", text)
        self.assertIn("deploy: 働いている（旗", text)
        self.assertIn("持ち主 sA", text)
        self.assertIn("device-test: 働いていない", text)

    def test_status_no_config(self):
        self.cfg.unlink()
        lines, bad = gh.status_lines(self.env, fake_probe())
        self.assertIn("ガードなし", lines[0])

    def test_hook_output_shape_and_time(self):
        # 本物の pgrep で、動いていない名前のガードは何も出さない（そして速い）
        g = self.default_guards()
        g["app-running"]["process"] = "^no-such-process-for-claude-guard$"
        self.write_config(g)
        inp = json.dumps(self.hook_input("Bash", {"command": f"git -C {self.shared_dir}/m1 pull"}))
        t0 = time.monotonic()
        r = self.run_hook(inp)
        self.assertEqual((r.returncode, r.stdout), (0, ""))
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 1.0)
        gh.write_state(self.env, "app-running", "on", 5, "")
        r = self.run_hook(inp)
        out = json.loads(r.stdout)
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertEqual(out["hookSpecificOutput"]["hookEventName"], "PreToolUse")
        self.assertIn("[claude-guard]", out["hookSpecificOutput"]["permissionDecisionReason"])

    def test_other_event_ignored(self):
        d = self.hook_input("Bash", {"command": f"rm -rf {self.shared_dir}"})
        d["hook_event_name"] = "PostToolUse"
        gh.write_state(self.env, "app-running", "on", 5, "")
        self.assertIsNone(gh.decide(json.dumps(d), self.env, fake_probe(process=True)))

    def test_cli_acquire_release(self):
        e = dict(os.environ, **self.env)
        e["CLAUDE_CODE_SESSION_ID"] = "sA"
        run = lambda *a, env=e: subprocess.run([sys.executable, str(BIN), *a], env=env, capture_output=True, text=True)
        self.assertEqual(run("acquire", "deploy", "--minutes", "5", "--reason", "v1").returncode, 0)
        eb = dict(e, CLAUDE_CODE_SESSION_ID="sB")
        r = run("acquire", "deploy", env=eb)
        self.assertEqual(r.returncode, 1)
        self.assertIn("sA", r.stderr)
        self.assertEqual(run("release", "deploy", env=eb).returncode, 1)
        self.assertEqual(run("release", "deploy").returncode, 0)
        r = run("check", "--assume-active", f"rm -r {self.shared_dir}/m1")
        self.assertEqual(r.returncode, 1)
        self.assertIn("block:", r.stdout)
        self.assertEqual(run("check", "--assume-active", "ls").returncode, 0)

    def test_errors_log_does_not_grow_with_many_problems(self):
        self.cfg.write_text(json.dumps({"guard_hook": {"guards": {
            "a": {"process": "(", "paths": ["rel"]}, "b": {"process": 3, "commands": [{"regex": "("}]}}}}))
        inp = json.dumps(self.hook_input("Bash", {"command": "ls"}))
        for _ in range(4):
            gh.decide(inp, self.env)
        n1 = len((self.run_dir / "claude-guard" / "errors.log").read_text().splitlines())
        for _ in range(4):
            gh.decide(inp, self.env)
        n2 = len((self.run_dir / "claude-guard" / "errors.log").read_text().splitlines())
        self.assertGreaterEqual(n1, 4)
        self.assertEqual(n1, n2)

    def test_cli_assume_active_flag_only_guard(self):
        e = dict(os.environ, **self.env)
        r = subprocess.run([sys.executable, str(BIN), "check", "--assume-active", "git push origin main"],
                           env=e, capture_output=True, text=True)
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("deploy", r.stdout)

    def test_cli_on_off_refuse_lock(self):
        e = dict(os.environ, **self.env, CLAUDE_CODE_SESSION_ID="sA")
        run = lambda *a: subprocess.run([sys.executable, str(BIN), *a], env=e, capture_output=True, text=True)
        self.assertEqual(run("acquire", "deploy").returncode, 0)
        self.assertEqual(run("on", "deploy").returncode, 1)
        self.assertEqual(run("off", "deploy").returncode, 1)
        self.assertEqual(run("off", "deploy", "--force").returncode, 0)

    def test_allow_skips_probe(self):
        calls = []
        gh.write_state(self.env, "app-running", "allow", 30, "e2e")
        self.assertIsNone(self.bash("svcctl deploy a", probe=fake_probe(process=True, calls=calls)))
        self.assertEqual(calls, [])

    def test_config_other_sections_untouched_by_reading(self):
        before = self.cfg.read_text()
        gh.load_guard_config(self.env)
        self.assertEqual(self.cfg.read_text(), before)


class WaitLoop(Base):
    """until / while のループの中の pgrep -f は、待つシェル自身に一致して終わらないので、ガードに関係なく止める。"""

    BLOCK = [
        ('until ! pgrep -f "luajit tests/run.lua" >/dev/null; do sleep 2; done; echo ok', "luajit tests/run.lua"),
        ("cd ~/x && until ! pgrep -f rail_v2.sh >/dev/null; do sleep 3; done; tail -22 b.log", "rail_v2.sh"),
        ("while pgrep -f 'svc worker'; do sleep 1; done", "svc worker"),
        ("while true; do\n  if ! pgrep -af tool.py; then break; fi\n  sleep 2\ndone", "tool.py"),
        ('while [ -n "$(pgrep -f foo)" ]; do sleep 1; done', "foo"),
        ("while x=$(pgrep -f foo); do :; done", "foo"),
        ("while `pgrep -f foo`; do :; done", "foo"),
        ('bash -c "until ! pgrep -f inner; do sleep 1; done"', "inner"),
        ("while timeout 5 pgrep -f foo; do sleep 1; done", "foo"),
        ("while pgrep -u me -f foo; do sleep 1; done", "foo"),
        ("while pgrep -fu me foo; do sleep 1; done", "foo"),
        ("while pgrep --full -- foo; do sleep 1; done", "foo"),
        ('P="luajit t"; until ! pgrep -f "$P"; do sleep 1; done', "luajit t"),   # 代入の字もシェルの行に残る
        ("for i in 1 2; do while pgrep -f foo; do sleep 1; done; done", "foo"),
        ("while pgrep -f '^.*app'; do sleep 1; done", "^.*app"),
    ]
    PASS = [
        'pgrep -f "luajit tests/run.lua"',                                  # 単発
        "pgrep -f foo && echo running",
        'until ! pgrep -f "[l]uajit tests/run.lua" >/dev/null; do sleep 2; done',  # [x] 形式
        "while pgrep -f '^[l]uajit'; do sleep 1; done",
        "while pgrep -f '^\\./TransportFever3'; do sleep 2; done",          # ^ で頭を決めた形
        "while pgrep -f ^\\./TransportFever3; do sleep 2; done",
        "while pgrep -fx 'luajit x'; do sleep 1; done",                     # 全体の一致
        "while pgrep luajit; do sleep 1; done",                             # -f なし（名前だけ）
        'while read p; do pgrep -f "$p"; done < list',                      # 値の分からない変数
        "for i in 1 2; do pgrep -f foo; done",                              # for は待ちのループでない
        "while true; do sleep 1; done; pgrep -f foo",                       # ループの後の単発
        'echo "while pgrep -f x; do sleep 1; done"',                        # 文字列
        "cat <<'EOF'\nwhile pgrep -f x; do :; done\nEOF",                   # ヒアドキュメントの本文
        "git commit -m 'until pgrep -f x; do'",
        "while read l; do echo $l; done < <(pgrep -f foo)",
        "claude-waitfor proc 'luajit tests/run.lua'",
    ]

    def setUp(self):
        super().setUp()
        self.write_config({})                    # ガードなしでも効く

    def test_blocks_without_any_guard(self):
        for cmd, pat in self.BLOCK:
            r = self.bash(cmd, probe=fake_probe(process=False))
            self.assertIsNotNone(r, cmd)
            self.assertIn(f"claude-waitfor proc '{pat}'", r, cmd)
            self.assertIn("待つシェル自身に一致して終わらない", r)
            self.assertTrue(r.startswith(gh.TAG))

    def test_passes(self):
        for cmd in self.PASS:
            self.assertIsNone(self.bash(cmd, probe=fake_probe(process=False)), cmd)
            self.assertEqual(gh.self_match_waits(cmd), [], cmd)

    def test_suggests_bracket_form(self):
        r = self.bash('until ! pgrep -f "luajit tests/run.lua"; do sleep 2; done')
        self.assertIn("pgrep -f '[l]uajit tests/run.lua'", r)
        self.assertIn("'\"'\"'", gh.wait_loop_text(["it's"]))       # 一重引用符の中の ' を閉じて書く

    def test_judged_by_matching_the_shell_line(self):
        # 形で決め打ちせず、待つシェルのコマンド行を模したもの（bash -c と Claude Code の包み）に当てて決める
        launch = "luajit tests/run.lua > log & until ! pgrep -f '[l]uajit tests/run.lua'; do sleep 1; done"
        r = self.bash(launch)
        self.assertIsNotNone(r)                       # 同じコマンドで字のまま起動していれば [l]uajit も当たる
        self.assertIn("claude-waitfor proc '[l]uajit tests/run.lua'", r)
        self.assertNotIn("ループのまま書くなら", r)    # 当たる形は勧めない
        for pat in ("^bash", "^/bin/bash -c", "source.*snapshot", "eval '", "^.*app"):
            cmd = f"while pgrep -f {gh._sq(pat)}; do sleep 1; done"
            self.assertEqual(gh.self_match_waits(cmd), [pat], cmd)
        self.assertEqual(gh.self_match_waits("while pgrep -f 'a('; do :; done"), [])   # 読めない正規表現は判定しない
        self.assertEqual(gh.self_matches("a(", ["a("]), None)
        self.assertTrue(gh.self_matches("x.y", ["/bin/bash -c x\ny"]))            # . は改行にも当たる（regexec と同じ）

    def test_bracket_form_suggested_only_when_it_works(self):
        r = self.bash("until ! pgrep -f 'luajit tests/run.lua'; do sleep 2; done")
        self.assertIn("ループのまま書くなら pgrep -f '[l]uajit tests/run.lua'", r)
        self.assertEqual(gh.bracket_form("^luajit"), "^[l]uajit")
        self.assertIsNone(gh.bracket_form(".*x"))

    def test_ignore_ancestors_passes(self):
        for cmd in ("while pgrep -Af foo; do sleep 1; done", "while pgrep -f --ignore-ancestors foo; do :; done",
                    "while pgrep -f -A foo; do :; done"):
            self.assertIsNone(self.bash(cmd), cmd)

    def test_not_judged_on_macos(self):
        # BSD の pgrep は自分と祖先を除くので、自分に一致しない
        with mock.patch.object(gh, "PLATFORM", "darwin"):
            self.assertIsNone(self.bash("while pgrep -f foo; do sleep 1; done"))
        with mock.patch.object(gh, "PLATFORM", "linux"):
            self.assertIsNotNone(self.bash("while pgrep -f foo; do sleep 1; done"))

    def test_only_the_switch_without_guards_is_not_a_problem(self):
        for v in (True, False):
            self.cfg.write_text(json.dumps({"guard_hook": {"wait_loop_check": v}}))
            guards, problems = gh.load_guard_config(self.env)
            self.assertEqual((guards, problems), ([], []))
            lines, bad = gh.status_lines(self.env, fake_probe())
            self.assertFalse(bad, lines)
        self.cfg.write_text(json.dumps({"guard_hook": {"guards": []}}))     # guards を書いて形が違うのは今までどおり問題
        self.assertTrue(gh.load_guard_config(self.env)[1])
        # 空の節・綴りの誤り（guards が無い）は今までどおり問題に出す（ガードを書いたつもりで何も止めないのに気づけるよう）
        for sec in ({}, {"gaurds": {"x": {"process": "^a", "paths": ["/x"]}}},
                    {"wait_loop_check": True, "gaurds": {}}):
            self.cfg.write_text(json.dumps({"guard_hook": sec}))
            self.assertTrue(gh.load_guard_config(self.env)[1], sec)
            self.assertTrue(gh.status_lines(self.env, fake_probe())[1], sec)

    def test_guard_allowances_do_not_release_it(self):
        # CLAUDE_GUARD_ALLOW・許可のファイルはガードの名前ごとの通す道で、この判定は外さない
        gh.write_state(self.env, "all", "allow", 30, "e2e")
        self.assertIsNotNone(self.bash("while pgrep -f foo; do sleep 1; done", env=dict(self.env, CLAUDE_GUARD_ALLOW="all")))

    def test_no_config_file_still_blocks(self):
        self.cfg.unlink()
        self.assertIsNotNone(self.bash("while pgrep -f foo; do sleep 1; done"))

    def test_can_be_turned_off(self):
        self.cfg.write_text(json.dumps({"guard_hook": {"wait_loop_check": False, "guards": {}}}))
        self.assertIsNone(self.bash("while pgrep -f foo; do sleep 1; done"))
        lines, bad = gh.status_lines(self.env, fake_probe())
        self.assertFalse(bad)
        self.assertIn("止めない（guard_hook.wait_loop_check: false）", "\n".join(lines))

    def test_bad_switch_keeps_it_on_and_is_reported(self):
        self.cfg.write_text(json.dumps({"guard_hook": {"wait_loop_check": "no", "guards": {}}}))
        self.assertIsNotNone(self.bash("while pgrep -f foo; do sleep 1; done"))
        lines, bad = gh.status_lines(self.env, fake_probe())
        self.assertTrue(bad)
        self.assertTrue(any(l.startswith("問題: guard_hook.wait_loop_check") for l in lines))

    def test_status_line_default(self):
        lines, _bad = gh.status_lines(self.env, fake_probe())
        self.assertIn("待つシェル自身に一致する pgrep -f のループ: 常に止める", lines)

    def test_combined_with_guard_reasons(self):
        # ガードの止める理由と並べて返す（どちらも消さない）
        self.write_config(self.default_guards())
        r = self.bash(f"rm -rf {self.shared_dir}/m1; while pgrep -f foo; do sleep 1; done",
                      probe=fake_probe(process=True))
        self.assertIn("claude-waitfor proc 'foo'", r)
        self.assertIn("app-running", r)

    def test_no_pgrep_reads_nothing(self):
        # pgrep の字が無いコマンドは、この判定のために設定も読まない（hook を遅くしない）
        with mock.patch.object(gh, "load_wait_loop_check", side_effect=AssertionError("読んだ")):
            self.assertIsNone(self.bash("while true; do sleep 1; done", probe=fake_probe()))

    def test_real_hook(self):
        e = dict(os.environ, **self.env)
        e.pop("CLAUDE_GUARD_ALLOW", None)
        stdin = json.dumps(self.hook_input("Bash", {"command": "until ! pgrep -f x.lua; do sleep 2; done"}))
        r = subprocess.run([sys.executable, str(BIN), "hook"], input=stdin, text=True, capture_output=True, env=e)
        self.assertEqual(r.returncode, 0)
        out = json.loads(r.stdout)["hookSpecificOutput"]
        self.assertEqual(out["permissionDecision"], "deny")
        self.assertIn("claude-waitfor proc 'x.lua'", out["permissionDecisionReason"])

    def test_pgrep_options(self):
        self.assertEqual(gh._pgrep_full_pattern(["-f", "a"]), "a")
        self.assertEqual(gh._pgrep_full_pattern(["-l", "-f", "a"]), "a")
        self.assertEqual(gh._pgrep_full_pattern(["-cf", "a"]), "a")          # -c は数だけ（値をとらない）
        self.assertEqual(gh._pgrep_full_pattern(["-f", "-O", "60", "a"]), "a")   # -O / --older は値をとる（procps-ng 4）
        self.assertEqual(gh._pgrep_full_pattern(["-fO", "60", "a"]), "a")
        self.assertEqual(gh._pgrep_full_pattern(["-f", "--older", "60", "a"]), "a")
        self.assertEqual(gh._pgrep_full_pattern(["-f", "--older=60", "a"]), "a")
        self.assertEqual(gh._pgrep_full_pattern(["-f", "-n", "--", "-a"]), "-a")
        self.assertEqual(gh._pgrep_full_pattern(["--full", "--uid=me", "a"]), "a")
        self.assertIsNone(gh._pgrep_full_pattern(["-f"]))
        self.assertIsNone(gh._pgrep_full_pattern(["a"]))
        self.assertIsNone(gh._pgrep_full_pattern(["-f", "--exact", "a"]))


if __name__ == "__main__":
    unittest.main(verbosity=1)
