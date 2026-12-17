"""claude-worksheet deploy: 外の置き場（Cloudflare Worker + D1、contrib/worksheet-worker/）を少ない手数で公開する。

  claude-worksheet deploy --host ws.example.com [--name claude-worksheet] [--dry-run]

手順（何度打っても同じ所に落ちる。あるものは作り直さない）:
  1. D1 を作る（`wrangler d1 list --json` に名前が無ければ `wrangler d1 create`）
  2. リポジトリの外（$XDG_STATE_HOME/claude-kitty/worksheet/deploy/）に wrangler.toml と Worker の写しを作る
     （ホスト名・D1 の uuid はここにだけ書く。lib/worksheet.js を src/worksheet_js.mjs に埋める）
  3. スキーマを入れる（`wrangler d1 execute --remote --file schema.sql`。IF NOT EXISTS なので何度でも）
  4. 秘密のトークンを、無ければ作って手元の設定（~/.config/claude-kitty/worksheet/token、600）に置く
  5. Worker を公開する（`wrangler deploy`。カスタムドメインと 1 時間ごとの cron は wrangler.toml に）
  6. 同じトークンを Worker の secret API_TOKEN に入れる（`wrangler secret put`。値は標準入力で渡し、引数・出力に出さない）
  7. 手元の設定 worker.json に置き場の URL を書く
秘密のトークンを先に Worker へ入れないのは、まだ無い Worker に secret を入れると wrangler が下書きの Worker を作ろうとするため。
公開から secret が入るまでの間、Worker は /api を全部 404 にする（API_TOKEN が無い・短いときは通さない）。

Cloudflare の認証は環境変数 CLOUDFLARE_API_TOKEN・CLOUDFLARE_ACCOUNT_ID。環境に無ければ
~/.config/claude-kitty/worksheet/cloudflare.env（KEY=VALUE の行）から読む。値は出さない。
wrangler は `npx --yes wrangler@4`（$CLAUDE_WORKSHEET_WRANGLER で別のコマンドにできる。空白で区切る）。
"""
import contextlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import relay
import worksheet as W
import worksheet_remote as R

REPO = Path(__file__).resolve().parent.parent
WORKER_DIR = REPO / "contrib" / "worksheet-worker"
HOST_RE = re.compile(r"^(?=.{1,253}\Z)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,61}[a-z0-9]\Z")
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}\Z")
CF_KEYS = ("CLOUDFLARE_API_TOKEN", "CLOUDFLARE_ACCOUNT_ID")
COMPAT_DATE = "2025-06-01"
CRON = "17 * * * *"  # 1 時間ごと（毎時 0 分の混み合いを避ける）
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z")


def deploy_dir(env):
    return W.state_dir(env) / "deploy"


def read_env_file(path):
    """KEY=VALUE（頭の export・引用符を許す）から CF_KEYS だけ。無ければ {}。"""
    out = {}
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return out
    for line in text.splitlines():
        m = re.match(r"^\s*(?:export\s+)?([A-Z_][A-Z0-9_]*)\s*=\s*(.*?)\s*$", line)
        if not m or m.group(1) not in CF_KEYS:
            continue
        v = m.group(2)
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
            v = v[1:-1]
        out[m.group(1)] = v
    return out


def cf_env(env):
    """wrangler に渡す環境（CF_KEYS は環境が先、無ければ cloudflare.env）。足りない名前の並びも返す。"""
    e = dict(env)
    f = R.conf_dir(env) / "cloudflare.env"
    with contextlib.suppress(OSError):
        if f.exists() and not R._private_file(f):
            print(f"claude-worksheet deploy: 注意: {f} が 600 でない（chmod 600 {f}）", file=sys.stderr, flush=True)
    file_vals = read_env_file(f)
    for k in CF_KEYS:
        if not e.get(k) and file_vals.get(k):
            e[k] = file_vals[k]
    return e, [k for k in CF_KEYS if not e.get(k)]


def wrangler_argv(env):
    if env.get("CLAUDE_WORKSHEET_WRANGLER"):
        return shlex.split(env["CLAUDE_WORKSHEET_WRANGLER"])
    npx = shutil.which("npx", path=env.get("PATH"))
    return [npx, "--yes", "wrangler@4"] if npx else None


def wrangler_toml(name, host, d1_id):
    return "\n".join([
        "# claude-worksheet deploy が作った（手で直さない。リポジトリの contrib/worksheet-worker/wrangler.toml.example と同じ形）",
        f'name = "{name}"',
        'main = "src/index.mjs"',
        f'compatibility_date = "{COMPAT_DATE}"',
        "workers_dev = false",
        "",
        "[[d1_databases]]",
        'binding = "DB"',
        f'database_name = "{name}"',
        f'database_id = "{d1_id}"',
        "",
        "[[routes]]",
        f'pattern = "{host}"',
        "custom_domain = true",
        "",
        "[triggers]",
        f'crons = ["{CRON}"]',
        "",
    ])


def stage(env, name, host, d1_id):
    """deploy/ に Worker の写しと wrangler.toml を作る（700・600）。場所を返す。"""
    d = deploy_dir(env)
    relay.mkdir_private(d)
    relay.mkdir_private(d / "src")
    for f in ("worker.mjs", "index.mjs"):
        W.write_bytes_private(d / "src" / f, (WORKER_DIR / "src" / f).read_bytes())
    js = (REPO / "lib" / "worksheet.js").read_text(encoding="utf-8")
    W.write_bytes_private(d / "src" / "worksheet_js.mjs", f"export default {json.dumps(js)};\n".encode("utf-8"))
    W.write_bytes_private(d / "schema.sql", (WORKER_DIR / "schema.sql").read_bytes())
    W.write_bytes_private(d / "wrangler.toml", wrangler_toml(name, host, d1_id).encode("utf-8"))
    return d


def ensure_token(env):
    """手元の秘密のトークン（無ければ作る。600）。値を返す（出さない）。"""
    d = R.conf_dir(env)
    relay.mkdir_private(d)
    os.chmod(d, 0o700)  # 秘密を置くフォルダ（cloudflare.env を置くために先に作られていても 700 に）
    p = d / "token"
    if p.exists():
        if not R._private_file(p):
            raise R.RemoteConfigError(f"秘密のトークンのファイルが 600 でない（chmod 600 {p}）")
        tok = p.read_text(encoding="utf-8").strip()
        if not R.TOKEN_RE.match(tok):
            raise R.RemoteConfigError(f"秘密のトークンの形が正しくない（{p}）。消して打ち直すと作り直す")
        return tok, False
    tok = R.new_api_token()
    W.write_bytes_private(p, (tok + "\n").encode())
    return tok, True


def find_d1(rows, name):
    if not isinstance(rows, list):
        return None
    for r in rows:
        if isinstance(r, dict) and r.get("name") == name:
            u = r.get("uuid") or r.get("id")
            if isinstance(u, str) and UUID_RE.match(u):
                return u
    return None


def deploy(env, host, name="claude-worksheet", dry_run=False, run=subprocess.run, out=None, err=None):
    """公開する。終了コード（0 = 済んだ、1 = wrangler が失敗した、2 = 引数・設定の誤り）。"""
    out = out or (lambda s: print(s, flush=True))
    err = err or (lambda s: print(s, file=sys.stderr, flush=True))
    host = (host or "").strip().lower().rstrip(".")
    if not HOST_RE.match(host):
        err(f"claude-worksheet deploy: --host はホスト名（例 ws.example.com）: {host!r}")
        return 2
    if not NAME_RE.match(name or ""):
        err(f"claude-worksheet deploy: --name は英小文字・数字・- の 63 字まで: {name!r}")
        return 2
    wr = wrangler_argv(env)
    if not wr and not dry_run:
        err("claude-worksheet deploy: npx が無い（node を入れる）。$CLAUDE_WORKSHEET_WRANGLER で wrangler のコマンドを指せる")
        return 2
    wr = wr or ["npx", "--yes", "wrangler@4"]
    renv, missing = cf_env(env)
    if missing and not dry_run:
        err(f"claude-worksheet deploy: Cloudflare の認証が無い（{', '.join(missing)}）。環境か {R.conf_dir(env) / 'cloudflare.env'} に置く")
        return 2
    d = deploy_dir(env)
    cfg = ["--config", str(d / "wrangler.toml")]

    def show(step, argv, note=""):
        out(f"[{step}] {shlex.join(argv)}{note}")

    def call(step, argv, stdin=None, capture=False):
        show(step, argv, "（秘密のトークンは標準入力で渡す）" if stdin is not None else "")
        if dry_run:
            return 0, ""
        # 標準入力は渡すもの（秘密のトークン）か空（wrangler の確認は、端末でなければ既定の答えで進む）
        io = {"input": stdin} if stdin is not None else {"stdin": subprocess.DEVNULL}
        r = run(argv, stdout=subprocess.PIPE if capture else None, text=True, env=renv, cwd=str(d), **io)
        return r.returncode, (r.stdout or "") if capture else ""

    if dry_run:
        out("（--dry-run: 打つコマンドを出すだけ。Cloudflare にも手元の設定にも触らない）")
    else:
        relay.mkdir_private(d)
    # 1. D1
    rc, text = call("1/7 D1 を探す", wr + ["d1", "list", "--json"], capture=True)
    if rc != 0:
        err("claude-worksheet deploy: d1 list が失敗した")
        return 1
    d1_id = None if dry_run else find_d1(_json(text), name)
    if not d1_id:
        rc, _ = call("1/7 D1 を作る", wr + ["d1", "create", name])
        if rc != 0:
            err("claude-worksheet deploy: d1 create が失敗した")
            return 1
        rc, text = call("1/7 D1 を探す", wr + ["d1", "list", "--json"], capture=True)
        d1_id = "<d1 の uuid>" if dry_run else find_d1(_json(text), name)
        if rc != 0 or not d1_id:
            err(f"claude-worksheet deploy: 作った D1（{name}）の uuid が読めない")
            return 1
    # 2. 写しと wrangler.toml
    if dry_run:
        out(f"[2/7 写しを作る] {d}（wrangler.toml・src/・schema.sql）")
    else:
        stage(env, name, host, d1_id)
        out(f"[2/7 写しを作る] {d}")
    # 3. スキーマ
    rc, _ = call("3/7 スキーマを入れる", wr + ["d1", "execute", name, "--remote", "--file", str(d / "schema.sql")] + cfg)
    if rc != 0:
        err("claude-worksheet deploy: スキーマを入れられない")
        return 1
    # 4. 秘密のトークン（手元）
    if dry_run:
        out(f"[4/7 秘密のトークン] 無ければ作って {R.conf_dir(env) / 'token'} に 600 で置く")
        token = None
    else:
        try:
            token, made = ensure_token(env)
        except (R.RemoteConfigError, OSError) as e:
            err(f"claude-worksheet deploy: {e}")
            return 2
        out(f"[4/7 秘密のトークン] {'作った' if made else 'ある'}: {R.conf_dir(env) / 'token'}（600）")
    # 5. 公開（カスタムドメイン・cron）
    rc, _ = call("5/7 Worker を公開する", wr + ["deploy"] + cfg)
    if rc != 0:
        err("claude-worksheet deploy: wrangler deploy が失敗した")
        return 1
    # 6. secret
    rc, _ = call("6/7 秘密のトークンを Worker に入れる", wr + ["secret", "put", "API_TOKEN"] + cfg, stdin=token or "")  # 改行を付けない（secret に改行が入らないように）
    if rc != 0:
        err("claude-worksheet deploy: secret put が失敗した")
        return 1
    # 7. 手元の設定
    url = f"https://{host}"
    if dry_run:
        out(f"[7/7 手元の設定] {R.conf_dir(env) / 'worker.json'} に {{\"url\": \"{url}\"}}")
        return 0
    relay.mkdir_private(R.conf_dir(env))
    W.write_json(R.conf_dir(env) / "worker.json", {"url": url})
    out(f"[7/7 手元の設定] {R.conf_dir(env) / 'worker.json'}")
    out(f"済んだ。試すなら: claude-worksheet put <頁.html> --link --expires 30m（カスタムドメインの証明書が出るまで数分かかることがある）")
    return 0


def _json(text):
    try:
        return json.loads(text)
    except ValueError:
        # wrangler が JSON の前に案内の行を出すことがある。最初の [ から読む
        i = text.find("[")
        try:
            return json.loads(text[i:]) if i >= 0 else None
        except ValueError:
            return None
