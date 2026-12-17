"""claude-worksheet deploy: 外の置き場（Cloudflare Worker + D1、contrib/worksheet-worker/）を少ない手数で公開する。

  claude-worksheet deploy --host ws.example.com [--name claude-worksheet] [--dry-run]

手順（何度打っても同じ所に落ちる。あるものは作り直さない）:
  0. ぶつかりを調べる（Cloudflare の API の読むだけの呼び出し）: そのホスト名の DNS の記録・Workers のカスタムドメイン、
     同じ名前の Worker・D1 のどれかがあって、この deploy が前に作ったもの（deploy/owned.json の印）でなければ、何も書かずに
     終了コード 2。調べが失敗しても進まない。上書きを通す --force は無い（要るときは人がダッシュボードで消す）
  1. D1 を作る（前に作ったものがあれば使う。無ければ `wrangler d1 create`、uuid は API で読む）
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
wrangler は `npx --yes wrangler@4.170.0`（確認した版に固める。$CLAUDE_WORKSHEET_WRANGLER で別のコマンドにできる。空白で区切る）。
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
    return [npx, "--yes", f"wrangler@{WRANGLER_VERSION}"] if npx else None


def wrangler_toml(name, host, d1_id):
    return "\n".join([
        "# claude-worksheet deploy が作った（手で直さない。リポジトリの contrib/worksheet-worker/wrangler.toml.example と同じ形）",
        f'name = "{name}"',
        'main = "src/index.mjs"',
        f'compatibility_date = "{COMPAT_DATE}"',
        "workers_dev = false",
        "preview_urls = false",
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


WRANGLER_VERSION = "4.170.0"  # 確認した版に固める（非 TTY での振る舞いが版で変わらないように）
CF_API = "https://api.cloudflare.com/client/v4"
PER_PAGE = 50
MAX_PAGES = 50


class CheckError(Exception):
    """読むだけの調べが失敗した（権限が無い・届かない）。文に認証の値は入れない。"""


def cf_api(renv, timeout=20):
    """Cloudflare の API の読むだけの呼び出し get(path, params) → 全部のページの result の並び。失敗は CheckError。"""
    import urllib.error
    import urllib.parse
    import urllib.request
    token = renv.get("CLOUDFLARE_API_TOKEN") or ""

    def get(path, params=None):
        shown = re.sub(r"^/accounts/[^/]+", "/accounts/<account>", path)  # 文にアカウント ID を出さない
        out, page, prev = [], 1, None
        while page <= MAX_PAGES:
            q = dict(params or {})
            q.update(page=page, per_page=PER_PAGE)  # ゾーンの一覧は 50 まで（ほかの口もそれに合わせる）
            req = urllib.request.Request(f"{CF_API}{path}?{urllib.parse.urlencode(q)}", method="GET")
            req.add_header("Authorization", f"Bearer {token}")
            req.add_header("User-Agent", "claude-worksheet")
            try:
                with R._OPENER.open(req, timeout=timeout) as r:
                    j = json.loads(r.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                raise CheckError(f"{shown} が {e.code}（トークンの権限が足りないか、無い）") from None
            except (urllib.error.URLError, OSError, ValueError) as e:
                raise CheckError(f"{shown} に届かない・読めない（{type(e).__name__}）") from None
            if not isinstance(j, dict) or not j.get("success") or not isinstance(j.get("result"), list):
                raise CheckError(f"{shown} の返事が成功でない")
            rows = j["result"]
            if rows == prev:
                return out  # ページ送りを無視して毎回全部を返す口（同じ並びがもう 1 度来た）
            out += rows
            info = j.get("result_info") or {}
            total = info.get("total_pages")
            if isinstance(total, bool) or not isinstance(total, int):
                total = None
            if not rows or (total is not None and page >= total) or (total is None and len(rows) < PER_PAGE):
                return out
            prev = rows
            page += 1
        # 黙って途中で止めない（見落としたものの中にぶつかりがあるかもしれない）
        raise CheckError(f"{shown} が {MAX_PAGES} ページを超えた（読み切れない）")
    return get


def owned_path(env):
    return deploy_dir(env) / "owned.json"


def read_owned(env):
    """この deploy が前に作ったものの印 {"worker", "host", "d1_id"}（無ければ {}）。"""
    return W.read_json(owned_path(env)) or {}


def write_owned(env, **kv):
    o = read_owned(env)
    if "account" in kv and o.get("account") != kv["account"]:
        o = {}  # 別のアカウントの印に足し込まない（混ざった印で、人のものを自分のものとみなさないように）
    o.update(kv)
    relay.mkdir_private(deploy_dir(env))
    W.write_json(owned_path(env), o)


def preflight(get, account, host, name, owned):
    """公開の前に、読むだけの呼び出しで、上書き・使い回しうるものを調べる。(ぶつかりの文の並び, 使える D1 の uuid か None)。
    ぶつかり = そのホスト名の DNS の記録・Workers のカスタムドメイン、同じ名前の Worker・D1 のうち、この deploy が
    前に作ったもの（owned）でないもの。wrangler は端末でないと、既存の DNS の記録やカスタムドメインを確認なしに上書きするため。"""
    acc = f"/accounts/{account}"
    conflicts = []
    # ゾーン（ホスト名のいちばん長い親から）
    labels = host.split(".")
    zone = None
    for i in range(0, len(labels) - 1):
        cand = ".".join(labels[i:])
        rows = get("/zones", {"name": cand, "account.id": account})
        hit = [z for z in rows if isinstance(z, dict) and z.get("name") == cand and isinstance(z.get("id"), str)]
        if hit:
            zone = hit[0]
            break
    if zone is None:
        conflicts.append(f"ホスト名 {host} のゾーンが、このアカウントに無い（カスタムドメインを置けない）")
        return conflicts, None
    # 印は、同じアカウントで作ったものにだけ効く（アカウントを替えて打ち直したとき、同じ名前の人の Worker を自分のものとみなさない）
    same_acc = owned.get("account") == account
    mine_worker = same_acc and owned.get("worker") == name
    mine_host = mine_worker and owned.get("host") == host
    # (d) D1
    d1 = [r for r in get(f"{acc}/d1/database", {"name": name}) if isinstance(r, dict) and r.get("name") == name]
    d1_id = None
    for r in d1:
        u = r.get("uuid") or r.get("id")
        if isinstance(u, str) and same_acc and u == owned.get("d1_id"):
            d1_id = u
        else:
            conflicts.append(f"D1 {name} がもうある（uuid {u}）。この deploy が作ったものでない")
    # (c) 同じ名前の Worker
    scripts = [r for r in get(f"{acc}/workers/scripts") if isinstance(r, dict) and r.get("id") == name]
    if scripts and not mine_worker:
        conflicts.append(f"Worker {name} がもうある。この deploy が作ったものでない")
    # (b) そのホスト名の Workers のカスタムドメイン
    domains = [r for r in get(f"{acc}/workers/domains", {"hostname": host}) if isinstance(r, dict) and r.get("hostname") == host]
    ours = [r for r in domains if r.get("service") == name]
    for r in domains:
        if not (mine_host and r.get("service") == name):
            conflicts.append(f"ホスト名 {host} に Workers のカスタムドメインがもうある（Worker {r.get('service')}）。この deploy が作ったものでない")
    # (a) そのホスト名の DNS の記録（前にこの deploy が置いたカスタムドメインのものだけ許す）
    dns = [r for r in get(f"/zones/{zone['id']}/dns_records", {"name": host}) if isinstance(r, dict) and r.get("name") == host]
    if dns and not (mine_host and ours):
        kinds = ", ".join(sorted({str(r.get("type")) for r in dns}))
        conflicts.append(f"ホスト名 {host} に DNS の記録がもうある（{kinds}）。この deploy が作ったものでない")
    return conflicts, d1_id


def deploy(env, host, name="claude-worksheet", dry_run=False, run=subprocess.run, out=None, err=None, api=None):
    """公開する。終了コード（0 = 済んだ、1 = wrangler が失敗した、2 = 引数・設定の誤り・ぶつかり・読むだけの調べの失敗）。
    api は Cloudflare の API の読むだけの呼び出し get(path, params)（試験で差し替える。既定 cf_api）。"""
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
    wr = wr or ["npx", "--yes", f"wrangler@{WRANGLER_VERSION}"]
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
        # 標準入力は渡すもの（秘密のトークン）か空。ぶつかりは 0 の調べで先に断るので、wrangler の確認が既定の答えで
        # 進んでも、人のものを上書きしない
        io = {"input": stdin} if stdin is not None else {"stdin": subprocess.DEVNULL}
        r = run(argv, stdout=subprocess.PIPE if capture else None, text=True, env=renv, cwd=str(d), **io)
        return r.returncode, (r.stdout or "") if capture else ""

    if dry_run:
        out("（--dry-run: 何も書かずに、打つコマンドを出す。認証があれば、読むだけの調べは Cloudflare の API に打つ。手元の設定にも触らない）")
    # 0. ぶつかりを調べる（読むだけ）
    owned = read_owned(env)
    get = api or cf_api(renv)
    d1_id = None
    if missing:
        out(f"[0/7 ぶつかりを調べる] 調べない（Cloudflare の認証が無い: {', '.join(missing)}）")
    else:
        try:
            conflicts, d1_id = preflight(get, renv["CLOUDFLARE_ACCOUNT_ID"], host, name, owned)
        except CheckError as e:
            err(f"claude-worksheet deploy: 読むだけの調べが失敗したので進まない: {e}")
            return 2
        if conflicts:
            err("claude-worksheet deploy: 上書き・使い回しになるものがあるので、何も書かずに止めた"
                "（要らないなら Cloudflare のダッシュボードで消してから打ち直す。--name・--host を変えてもよい）:")
            for c in conflicts:
                err(f"  - {c}")
            return 2
        out(f"[0/7 ぶつかりを調べる] ぶつかり無し{'（D1 は前に作ったものを使う）' if d1_id else ''}")
    if not dry_run:
        relay.mkdir_private(d)
    # 1. D1
    if d1_id:
        out(f"[1/7 D1] 前に作ったものを使う: {name}")
    else:
        rc, _ = call("1/7 D1 を作る", wr + ["d1", "create", name])
        if rc != 0:
            err("claude-worksheet deploy: d1 create が失敗した")
            return 1
        if dry_run:
            d1_id = "<d1 の uuid>"
        else:
            try:
                rows = [r for r in get(f"/accounts/{renv['CLOUDFLARE_ACCOUNT_ID']}/d1/database", {"name": name})
                        if isinstance(r, dict) and r.get("name") == name]
            except CheckError as e:
                err(f"claude-worksheet deploy: 作った D1 の uuid を読めない: {e}")
                return 1
            ids = [r.get("uuid") for r in rows if isinstance(r.get("uuid"), str) and UUID_RE.match(r["uuid"])]
            if len(ids) != 1:
                err(f"claude-worksheet deploy: 作った D1（{name}）の uuid が 1 つに決まらない")
                return 1
            d1_id = ids[0]
            write_owned(env, account=renv["CLOUDFLARE_ACCOUNT_ID"], d1_id=d1_id)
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
    # 5. 公開（カスタムドメイン・cron）。作る前に印を残す（途中で落ちても、次の deploy が自分のものと分かるように）
    if not dry_run:
        write_owned(env, account=renv["CLOUDFLARE_ACCOUNT_ID"], worker=name, host=host)
    rc, _ = call("5/7 Worker を公開する", wr + ["deploy"] + cfg)
    if rc != 0:
        err("claude-worksheet deploy: wrangler deploy が失敗した")
        return 1
    # 6. secret
    rc, _ = call("6/7 秘密のトークンを Worker に入れる", wr + ["secret", "put", "API_TOKEN"] + cfg, stdin=token or "")  # 改行を付けない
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
    out("済んだ。試すなら: claude-worksheet put <頁.html> --link --expires 30m（カスタムドメインの証明書が出るまで数分かかることがある）")
    return 0
