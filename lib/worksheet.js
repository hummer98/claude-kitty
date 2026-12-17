/* claude-worksheet の頁の側（GET /worksheet.js で配る。依存なし・1 ファイル）。仕様は docs/worksheet.md の「頁の側」。
 *
 *   worksheet.send(value)  value（JSON にできる値）を返答として送る。Promise（成功で {ok: true}、失敗で reject）。
 *                          頁の隅に「送りました」「送れませんでした（理由）」を 3 秒出す。何度でも送れる（上書きしない）。
 *   worksheet.comments()   コメントのモード: 頁の文字を選ぶ →「コメント」→ 書く → 右下の一覧にたまる →「まとめて送る」で
 *                          全部を 1 つの返答 {comments: [{where, quote, comment}, …]} として送る。
 *   worksheet.info         {id, title, via}（via は local・link・login）。title は info.json で埋める（worksheet.ready を待つ）。
 *
 * 頁の CSS に左右されないよう、自分の部品は Shadow DOM の中に置く（外側の要素も、頁が使わない独自の名前）。
 * 送れるのは value だけで、どのワークシート・だれから・どの通し方かは常駐（と置き場）が決める。
 */
(function () {
  "use strict";
  if (window.worksheet && window.worksheet.__claudeWorksheet) return;

  var QUOTE_MAX = 200;
  var m = location.pathname.match(/^\/(w|l)\/([A-Za-z0-9_-]{22})\//);
  var base = m ? "/" + m[1] + "/" + m[2] + "/" : null;
  var local = location.hostname === "127.0.0.1" || location.hostname === "localhost";
  var info = { id: m ? m[2] : null, title: document.title || "", via: local ? "local" : (m && m[1] === "l" ? "login" : "link") };

  var ready = !base ? Promise.resolve(info) : fetch(base + "info.json", { cache: "no-store", credentials: "same-origin" })
    .then(function (r) { return r.ok ? r.json() : null; })
    .then(function (j) {
      if (j && typeof j.title === "string") info.title = j.title;
      if (j && (j.via === "local" || j.via === "link" || j.via === "login")) info.via = j.via;
      return info;
    })
    .catch(function () { return info; });

  // ---- 自分の部品（Shadow DOM） ----------------------------------------------------
  var host = null, root = null;
  var CSS = [
    ":host{all:initial}",
    "*{box-sizing:border-box;font:13px/1.5 system-ui,-apple-system,'Segoe UI',sans-serif;color:#222}",
    ".toast{position:fixed;left:16px;bottom:16px;max-width:60vw;padding:8px 12px;border-radius:6px;background:#333;color:#fff;",
    "  box-shadow:0 2px 8px rgba(0,0,0,.25);opacity:0;transition:opacity .2s;pointer-events:none;z-index:2}",
    ".toast.show{opacity:1}.toast.err{background:#8a2a2a}",
    ".pick{position:fixed;display:none;padding:3px 10px;border:1px solid #888;border-radius:4px;background:#fffbe6;cursor:pointer;z-index:3}",
    ".pick:hover{background:#fff3c4}",
    ".edit{position:fixed;display:none;width:320px;padding:10px;border:1px solid #999;border-radius:6px;background:#fff;",
    "  box-shadow:0 4px 16px rgba(0,0,0,.2);z-index:4}",
    ".edit .q{max-height:5em;overflow:auto;margin-bottom:6px;padding:4px 6px;border-left:3px solid #e0b000;background:#fafafa;color:#555;white-space:pre-wrap}",
    ".edit .w{margin-bottom:4px;color:#777;font-size:12px}",
    "textarea{width:100%;height:5em;padding:4px;border:1px solid #bbb;border-radius:4px;resize:vertical;background:#fff}",
    ".row{display:flex;gap:6px;justify-content:flex-end;margin-top:6px}",
    "button{padding:3px 10px;border:1px solid #999;border-radius:4px;background:#f4f4f4;cursor:pointer}",
    "button:hover{background:#e8e8e8}button[disabled]{opacity:.5;cursor:default}",
    "button.main{background:#2d5fa8;border-color:#2d5fa8;color:#fff}button.main:hover{background:#244e8c}",
    ".list{position:fixed;right:16px;bottom:16px;width:300px;max-height:50vh;display:none;flex-direction:column;",
    "  border:1px solid #aaa;border-radius:6px;background:#fff;box-shadow:0 2px 10px rgba(0,0,0,.2);z-index:1}",
    ".list .h{padding:6px 10px;border-bottom:1px solid #ddd;font-weight:600}",
    ".list .items{overflow:auto;padding:4px 10px}",
    ".list .hint{color:#777;padding:6px 0}",
    ".it{position:relative;padding:6px 18px 6px 0;border-bottom:1px solid #eee}.it:last-child{border-bottom:0}",
    ".it .q{color:#666;font-size:12px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}",
    ".it .c{white-space:pre-wrap;word-break:break-word}",
    ".it .x{position:absolute;right:0;top:4px;padding:0 4px;border:0;background:none;color:#999}",
    ".list .f{padding:6px 10px;border-top:1px solid #ddd;text-align:right}"
  ].join("\n");

  function el(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text != null) e.textContent = text;
    return e;
  }

  function ensureRoot() {
    if (root) return root;
    host = document.createElement("claude-worksheet-ui");
    host.setAttribute("style", "all:initial !important;position:fixed !important;left:0 !important;top:0 !important;" +
      "width:0 !important;height:0 !important;z-index:2147483647 !important;display:block !important");
    root = host.attachShadow({ mode: "open" });
    var st = el("style");
    st.textContent = CSS;
    root.appendChild(st);
    (document.body || document.documentElement).appendChild(host);
    return root;
  }

  // ---- 知らせ ------------------------------------------------------------------
  var toastEl = null, toastTimer = null;
  function toast(text, err) {
    ensureRoot();
    if (!toastEl) { toastEl = el("div", "toast"); root.appendChild(toastEl); }
    toastEl.textContent = text;
    toastEl.className = "toast show" + (err ? " err" : "");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(function () { toastEl.className = "toast" + (err ? " err" : ""); }, 3000);
  }

  // ---- 送る --------------------------------------------------------------------
  function send(value) {
    var fail = function (msg) {
      toast("送れませんでした（" + msg + "）", true);
      return Promise.reject(new Error(msg));
    };
    if (!base) return fail("ワークシートの頁ではない");
    if (value === undefined) return fail("送る値が無い");
    var body;
    try { body = JSON.stringify({ value: value }); } catch (e) { return fail("JSON にできない値"); }
    return fetch(base + "reply", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: body,
      credentials: "same-origin", cache: "no-store"
    }).then(function (r) {
      return r.json().catch(function () { return null; }).then(function (j) {
        if (r.ok && j && j.ok) { toast("送りました"); return { ok: true }; }
        throw new Error((j && j.error) || ("HTTP " + r.status));
      });
    }).catch(function (e) {
      toast("送れませんでした（" + (e && e.message ? e.message : e) + "）", true);
      throw e;
    });
  }

  // ---- コメントのモード ------------------------------------------------------------
  var items = [], pending = null, on = false, sending = false, pickBtn, editBox, editQuote, editWhere, editText, listBox, listItems, listHead, sendBtn;

  function oneLine(s) { return String(s || "").replace(/\s+/g, " ").trim(); }

  // 文字（コードポイント）の単位で切る。UTF-16 のまま切ると絵文字の途中で切れ、常駐が読めない値になる
  function cut(s, n) { var a = Array.from(s); return a.length > n ? a.slice(0, n).join("") : s; }

  // 選んだ所より前にある見出し（h1〜h6）を、上の階層から「 > 」でつなぐ
  function whereOf(range) {
    var hs = document.querySelectorAll("h1,h2,h3,h4,h5,h6"), stack = [], start = range.startContainer;
    for (var i = 0; i < hs.length; i++) {
      var h = hs[i];
      if (host && host.contains(h)) continue;
      var pos = h.compareDocumentPosition(start);
      if (!(pos & Node.DOCUMENT_POSITION_FOLLOWING) && !(pos & Node.DOCUMENT_POSITION_CONTAINED_BY)) break;
      var lv = +h.tagName.charAt(1), t = oneLine(h.textContent);
      while (stack.length && stack[stack.length - 1].lv >= lv) stack.pop();
      if (t) stack.push({ lv: lv, t: t });
    }
    return cut(stack.map(function (x) { return x.t; }).join(" > "), 300);
  }

  function place(box, x, y, w, h) {
    var vw = window.innerWidth, vh = window.innerHeight;
    box.style.left = Math.max(4, Math.min(x, vw - w - 4)) + "px";
    box.style.top = Math.max(4, Math.min(y, vh - h - 4)) + "px";
  }

  function onSelect() {
    if (!on || (editBox && editBox.style.display === "block")) return;
    var sel = window.getSelection();
    if (!sel || sel.isCollapsed || !sel.rangeCount) { pickBtn.style.display = "none"; return; }
    var text = oneLine(sel.toString());
    var range = sel.getRangeAt(0);
    if (!text || (host && host.contains(range.commonAncestorContainer))) { pickBtn.style.display = "none"; return; }
    pending = { where: whereOf(range), quote: cut(text, QUOTE_MAX) };
    var r = range.getBoundingClientRect();
    pickBtn.style.display = "block";
    place(pickBtn, r.right - 40, r.bottom + 6, 80, 28);
  }

  function openEditor() {
    if (!pending) return;
    editWhere.textContent = pending.where ? pending.where : "";
    editWhere.style.display = pending.where ? "block" : "none";
    editQuote.textContent = pending.quote;
    editText.value = "";
    var b = pickBtn.getBoundingClientRect();
    pickBtn.style.display = "none";
    editBox.style.display = "block";
    place(editBox, b.left - 120, b.bottom + 4, 320, 200);
    editText.focus();
  }

  function closeEditor() { editBox.style.display = "none"; pending = null; }

  function addComment() {
    var c = editText.value.trim();
    if (!c || !pending) { editText.focus(); return; }
    items.push({ where: pending.where, quote: pending.quote, comment: c });
    closeEditor();
    var sel = window.getSelection();
    if (sel) sel.removeAllRanges();
    render();
  }

  function render() {
    listHead.textContent = "コメント " + items.length + " 件";
    listItems.textContent = "";
    if (!items.length) listItems.appendChild(el("div", "hint", "頁の文字を選ぶと、コメントを付けられます"));
    items.forEach(function (it, i) {
      var row = el("div", "it");
      row.appendChild(el("div", "q", (it.where ? it.where + "：" : "") + "「" + it.quote + "」"));
      row.appendChild(el("div", "c", it.comment));
      var x = el("button", "x", "×");
      x.title = "消す";
      x.addEventListener("click", function () { items.splice(i, 1); render(); });
      row.appendChild(x);
      listItems.appendChild(row);
    });
    sendBtn.disabled = sending || !items.length;  // 送っている間に押し直して、同じコメントを二重に送らない
  }

  function sendAll() {
    if (!items.length || sending) return;
    var batch = items.slice();
    sending = true;
    render();
    send({ comments: batch }).then(function () {
      sending = false;
      items = items.filter(function (it) { return batch.indexOf(it) < 0; });
      render();
    }, function () { sending = false; render(); });
  }

  function setupComments() {
    ensureRoot();
    pickBtn = el("button", "pick", "コメント");
    // 押したときに選んだ範囲が外れないよう、mousedown の既定の動き（選択の解除）を止める
    pickBtn.addEventListener("mousedown", function (e) { e.preventDefault(); });
    pickBtn.addEventListener("click", openEditor);
    root.appendChild(pickBtn);

    editBox = el("div", "edit");
    editWhere = el("div", "w");
    editQuote = el("div", "q");
    editText = el("textarea");
    editText.placeholder = "コメント（Ctrl+Enter で追加）";
    editText.addEventListener("keydown", function (e) {
      if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) { e.preventDefault(); addComment(); }
      if (e.key === "Escape") closeEditor();
    });
    var row = el("div", "row"), cancel = el("button", null, "やめる"), add = el("button", "main", "追加");
    cancel.addEventListener("click", closeEditor);
    add.addEventListener("click", addComment);
    row.appendChild(cancel);
    row.appendChild(add);
    [editWhere, editQuote, editText, row].forEach(function (x) { editBox.appendChild(x); });
    root.appendChild(editBox);

    listBox = el("div", "list");
    listHead = el("div", "h");
    listItems = el("div", "items");
    var foot = el("div", "f");
    sendBtn = el("button", "main", "まとめて送る");
    sendBtn.addEventListener("click", sendAll);
    foot.appendChild(sendBtn);
    [listHead, listItems, foot].forEach(function (x) { listBox.appendChild(x); });
    listBox.style.display = "flex";
    root.appendChild(listBox);

    document.addEventListener("mouseup", function () { setTimeout(onSelect, 0); });
    document.addEventListener("keyup", function (e) { if (e.shiftKey || e.key === "Shift") setTimeout(onSelect, 0); });
    document.addEventListener("selectionchange", function () {
      var s = window.getSelection();
      if (pickBtn && (!s || s.isCollapsed)) pickBtn.style.display = "none";
    });
    render();
  }

  function comments() {
    if (on) return;
    on = true;
    if (document.body) setupComments();
    else document.addEventListener("DOMContentLoaded", setupComments);
  }

  window.worksheet = { send: send, comments: comments, info: info, ready: ready, __claudeWorksheet: true };
})();
