// Chrome DevTools Protocol の最小クライアント（依存なし、Node 22+ の組み込み WebSocket を使う）。
// usage: node cdp.mjs <port> close | shot <file> | goto <url> | url | window | place <windowId> <x> <y> <w> <h> | front [targetId]
//                            | login-probe | activate <targetId> | history <targetId>
// window・place・front は macOS の重ね置き（KWin の代わり。claude-browser）が使う。座標は画面のポイント。
// login-probe・activate・history は claude-browser login（ログイン画面の判定は lib/login.py）が使う。
const [port, cmd, arg, ...rest] = process.argv.slice(2);
const base = `http://127.0.0.1:${port}`;

function rpc(wsUrl, method, params = {}, timeoutMs = 30000) {
  return new Promise((resolve, reject) => {
    const ws = new WebSocket(wsUrl);
    const timer = setTimeout(() => { ws.close(); reject(new Error(`timeout: ${method}`)); }, timeoutMs);
    ws.onopen = () => ws.send(JSON.stringify({ id: 1, method, params }));
    ws.onerror = (e) => { clearTimeout(timer); reject(new Error(`websocket error: ${e.message || e.type}`)); };
    ws.onmessage = (ev) => {
      const msg = JSON.parse(ev.data);
      if (msg.id !== 1) return;
      clearTimeout(timer);
      ws.close();
      msg.error ? reject(new Error(JSON.stringify(msg.error))) : resolve(msg.result);
    };
  });
}

async function activePage() {
  // /json/list は最近使った順に並ぶので、先頭の page がいま前面のタブ
  const list = await (await fetch(`${base}/json/list`)).json();
  const page = list.find((t) => t.type === "page");
  if (!page) throw new Error("no page target");
  return page;
}

// タブで数えるもの（lib/login.py の判定の材料）。入力欄の値（.value）・cookie・保存されたパスワードは読まない:
// 読むのは要素の属性（type・autocomplete・name・id）と、見えているか（大きさ・表示）だけ
const LOGIN_PROBE = `(() => {
  const shown = (el) => {
    if (el.disabled) return false;
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) return false;
    const s = getComputedStyle(el);
    return s.visibility !== "hidden" && s.display !== "none" && Number(s.opacity) > 0.05;
  };
  let pw = 0, pwNew = 0, user = 0, code = 0;
  for (const el of document.querySelectorAll("input")) {
    const type = (el.getAttribute("type") || "text").toLowerCase();
    if (["hidden", "search", "submit", "button", "checkbox", "radio", "image", "reset", "file"].includes(type)) continue;
    if (!shown(el)) continue;
    const ac = (el.getAttribute("autocomplete") || "").toLowerCase();
    const hint = ((el.getAttribute("name") || "") + " " + (el.getAttribute("id") || "")).toLowerCase();
    // パスワードの「表示」（目のアイコン）で type=text になった欄も、名前か autocomplete でパスワード欄と数える
    const pwLike = type === "password" || ac.includes("current-password") || ac.includes("new-password")
      || /pass(word|wd)/.test(hint);
    if (pwLike) { pw++; if (ac.includes("new-password")) pwNew++; continue; }
    if (ac.includes("one-time-code") || /otp|totp|mfa|2fa|one[-_]?time|verification[-_]?code|two[-_]?factor/.test(hint)) { code++; continue; }
    if (type === "email" || /\\b(username|email|webauthn)\\b/.test(ac) || /user|e-?mail|login|identifier/.test(hint)) user++;
  }
  return { pw, pwNew, user, code, visible: document.visibilityState };
})()`;

async function pageTargets() {
  const list = await (await fetch(`${base}/json/list`)).json();
  return list.filter((t) => t.type === "page");
}

try {
  if (cmd === "close") {
    const v = await (await fetch(`${base}/json/version`)).json();
    await rpc(v.webSocketDebuggerUrl, "Browser.close").catch(() => {}); // 閉じると応答前に切れることがある
  } else if (cmd === "shot") {
    const page = await activePage();
    const r = await rpc(page.webSocketDebuggerUrl, "Page.captureScreenshot", { format: "png" });
    const fs = await import("node:fs");
    fs.writeFileSync(arg, Buffer.from(r.data, "base64"));
    console.log(arg);
  } else if (cmd === "goto") {
    const list = await (await fetch(`${base}/json/list`)).json();
    const page = list.find((t) => t.type === "page");
    if (page) {
      const r = await rpc(page.webSocketDebuggerUrl, "Page.navigate", { url: arg });
      if (r.errorText) throw new Error(`navigate: ${r.errorText}`);
    } else {
      // タブを全部閉じられていたら新しく作る
      const v = await (await fetch(`${base}/json/version`)).json();
      await rpc(v.webSocketDebuggerUrl, "Target.createTarget", { url: arg });
    }
  } else if (cmd === "url") {
    console.log((await activePage()).url);
  } else if (cmd === "window") {
    // 前面のタブの窓の ID（Browser.setWindowBounds に渡す）
    const page = await activePage();
    const v = await (await fetch(`${base}/json/version`)).json();
    const r = await rpc(v.webSocketDebuggerUrl, "Browser.getWindowForTarget", { targetId: page.id });
    console.log(String(r.windowId));
  } else if (cmd === "place") {
    const windowId = Number(arg);
    const [left, top, width, height] = rest.map(Number);
    if (!Number.isInteger(windowId) || ![left, top, width, height].every(Number.isFinite)) throw new Error("place: bad args");
    const v = await (await fetch(`${base}/json/version`)).json();
    const ws = v.webSocketDebuggerUrl;
    const cur = await rpc(ws, "Browser.getWindowBounds", { windowId });
    // 最大化・全画面・最小化のままでは大きさを変えられないので、先にふつうの窓に戻す（同じ呼び出しでは混ぜられない）
    if (cur.bounds && cur.bounds.windowState && cur.bounds.windowState !== "normal") {
      await rpc(ws, "Browser.setWindowBounds", { windowId, bounds: { windowState: "normal" } });
    }
    await rpc(ws, "Browser.setWindowBounds", { windowId, bounds: { left, top, width, height } });
    const got = (await rpc(ws, "Browser.getWindowBounds", { windowId })).bounds;
    console.log(JSON.stringify([got.left, got.top, got.width, got.height]));
  } else if (cmd === "login-probe") {
    // 全部のタブ（最近使った順）の [{id, url, probe}]。読めないタブ（固まった・別のツールが止めている）は probe が null
    const out = [];
    for (const t of await pageTargets()) {
      const ws = t.webSocketDebuggerUrl || `ws://127.0.0.1:${port}/devtools/page/${t.id}`;
      let probe = null;
      try {
        const r = await rpc(ws, "Runtime.evaluate", { expression: LOGIN_PROBE, returnByValue: true }, 5000);
        if (r && r.result && r.result.value && typeof r.result.value === "object") probe = r.result.value;
      } catch (e) { /* 読めないタブは probe: null（URL だけで判定する） */ }
      out.push({ id: t.id, url: t.url, probe });
    }
    console.log(JSON.stringify(out));
  } else if (cmd === "history") {
    // そのタブの戻る履歴のホストだけ（ログインの前にいたサイトを知るため。頼む時点で 1 回だけ呼ばれる）。
    // 入力した URL（userTypedURL）のホストも拾う: サーバーの 302 で IdP へ飛んだとき、履歴の url は IdP だけになるため。
    // URL のパスやクエリは返さない
    const t = (await pageTargets()).find((x) => x.id === arg);
    if (!t) throw new Error("no such target");
    const ws = t.webSocketDebuggerUrl || `ws://127.0.0.1:${port}/devtools/page/${t.id}`;
    const h = await rpc(ws, "Page.getNavigationHistory", {}, 5000);
    const hosts = [];
    for (const e of (h && h.entries) || []) {
      for (const u of [e.url, e.userTypedURL]) {
        try { const host = new URL(u).hostname; if (host && !hosts.includes(host)) hosts.push(host); } catch (_) { /* 読めない URL は飛ばす */ }
      }
    }
    console.log(JSON.stringify(hosts));
  } else if (cmd === "activate") {
    // そのタブを、その窓で前面のタブにする（Chrome は窓も前に出そうとする。入力先を戻すのは claude-browser）
    const v = await (await fetch(`${base}/json/version`)).json();
    await rpc(v.webSocketDebuggerUrl, "Target.activateTarget", { targetId: arg });
  } else if (cmd === "front") {
    // targetId があればそのタブ（窓が 2 つ以上あるとき、最近使った別の窓を前に出さないため。無くなっていれば前面のタブ）
    const page = (arg && (await pageTargets()).find((t) => t.id === arg)) || await activePage();
    await rpc(page.webSocketDebuggerUrl, "Page.bringToFront");
  } else {
    throw new Error(`unknown command: ${cmd}`);
  }
} catch (e) {
  console.error(`cdp: ${e.message}`);
  process.exit(1);
}
