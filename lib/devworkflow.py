"""開発の流れ（dev-workflow のスキル）を、会話の要約（compact）・起動し直し（resume）・
会話を分けての起動し直し（fork。`--resume … --fork-session`）のあとに思い出させる知らせ。

手引きの本文はスキル（contrib/skills/dev-workflow/SKILL.md）にあり、仕事を受けたときに読まれる。要約のあとは読んだことが
会話から消え、起動し直しのあとは途中の仕事の経路やゴールの場所を取りこぼしやすいので、そのときだけ場所を 1 回差し直す（fork も途中の仕事を持ったまま
会話を分けるので、resume と同じ扱い）。
新しい会話の頭（startup・clear）では出さない（開発をしないセッションにも出る文なので、ノイズを増やさない）。

- 出すのは claude-mode の SessionStart の hook の中（lib/mode.py の hook_output）。止めず、知らせるだけ。
- スキルを入れていない端末（$CLAUDE_CONFIG_DIR か ~/.claude の skills/dev-workflow/SKILL.md が無い）では何も出さない。
  symlink で入れたスキルは、たどった先が普通のファイルなら入っているとみる（切れた symlink は入っていない）。
"""
from pathlib import Path

TAG = "[dev-workflow]"
SKILL = "dev-workflow"
SOURCES = ("compact", "resume", "fork")  # startup・clear では出さない


def config_dir(env):
    """Claude Code の設定の置き場（$CLAUDE_CONFIG_DIR、無ければ ~/.claude）。HOME も無ければ None。"""
    if env.get("CLAUDE_CONFIG_DIR"):
        return Path(env["CLAUDE_CONFIG_DIR"]).expanduser()
    home = env.get("HOME")
    return Path(home) / ".claude" if home else None


def skill_file(env):
    """入っているスキルの SKILL.md のパスか None。"""
    d = config_dir(env)
    if d is None:
        return None
    p = d / "skills" / SKILL / "SKILL.md"
    try:
        return p if p.is_file() else None  # is_file は symlink をたどる。切れた symlink・フォルダは False
    except OSError:
        return None


def notice(source, env):
    """SessionStart の source が compact・resume・fork のどれかで、スキルが入っていれば、会話に渡す文。そうでなければ None。"""
    if source not in SOURCES:
        return None
    p = skill_file(env)
    if p is None:
        return None
    return (f"{TAG} コードを変える仕事の途中なら、開発の流れの手引き（{SKILL} のスキル: {p}）を読み直す。"
            "確認するもの: いまの仕事の経路／ゴールの場所（通常のとき）／タスクリストに載せた「あとでやる仕事」が残っているか。")
