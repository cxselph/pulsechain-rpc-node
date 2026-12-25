// Refresh the status block in place: every 15 s, every 3 s while an action runs.
(function () {
  // The main page's status block and the Block proposals page; other pages' #status has no data-src.
  const box = document.getElementById("status");
  if (!box || !box.dataset.src) return;
  let timer = null;
  function schedule() {
    clearTimeout(timer);
    const busy = box.querySelector("[data-busy='1']");
    timer = setTimeout(tick, busy ? 3000 : 15000);
  }
  async function tick() {
    if (!document.hidden) {
      try {
        const r = await fetch(box.dataset.src, { credentials: "same-origin", cache: "no-store" });
        if (r.status === 401) { location.reload(); return; }
        if (r.ok) box.innerHTML = await r.text();
      } catch (e) { /* offline for a moment; try again */ }
    }
    schedule();
  }
  document.addEventListener("visibilitychange", () => { if (!document.hidden) tick(); });
  schedule();
})();

// Circled "i" tips: a tap opens or closes one (iPhone Safari doesn't focus a span on tap), a tap
// elsewhere or Escape closes it. Delegated, and the open one is remembered across the 15 s refresh.
(function () {
  let openTip = null;  // data-tip of the open one
  function sync() {
    document.querySelectorAll(".info").forEach((el) => el.classList.toggle("open", el.dataset.tip === openTip));
  }
  document.addEventListener("click", (ev) => {
    const tip = ev.target.closest(".info");
    openTip = tip && tip.dataset.tip !== openTip ? tip.dataset.tip : null;
    sync();
  });
  document.addEventListener("keydown", (ev) => { if (ev.key === "Escape" && openTip) { openTip = null; sync(); } });
  const box = document.getElementById("status");
  if (box) new MutationObserver(() => { if (openTip) sync(); }).observe(box, { childList: true });
})();

// Fold-out sections inside the status block: keep the opened ones open across the 15 s refresh.
(function () {
  const box = document.getElementById("status");
  if (!box) return;
  const open = new Set();  // ids of the open ones
  box.addEventListener("toggle", (ev) => {  // toggle doesn't bubble, so listen while capturing
    if (!ev.target.matches("details[id]")) return;
    if (ev.target.open) open.add(ev.target.id); else open.delete(ev.target.id);
  }, true);
  new MutationObserver(() => {
    open.forEach((id) => { const el = document.getElementById(id); if (el) el.open = true; });
  }).observe(box, { childList: true });
})();

// Confirm screens that take the validator down: is one of our blocks due soon? Asked every 2 s.
// A failed check replaces the old answer, so "Good time now" never lingers.
(function () {
  const line = document.getElementById("timing");
  if (!line) return;
  const title = line.querySelector("strong"), text = line.querySelector("span");
  const put = (el, value) => { if (el.textContent !== value) el.textContent = value; };
  function show(d) {
    line.className = "timing " + d.state;
    put(title, d.title); put(text, d.text);
  }
  const failed = { state: "unknown", title: "Can't tell if a block is due.", text: "The control page isn't answering." };
  let timer = null, busy = false;
  async function tick() {
    clearTimeout(timer);
    if (busy) return;
    busy = true;
    if (!document.hidden) {
      try {
        const r = await fetch(line.dataset.src, { credentials: "same-origin", cache: "no-store", signal: AbortSignal.timeout(8000) });
        if (r.status === 401) { location.href = "/login"; return; }
        show(r.ok ? await r.json() : failed);
      } catch (e) { show(failed); }
    }
    busy = false;
    timer = setTimeout(tick, 2000);
  }
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) show({ state: "unknown", title: "Checking for a block due soon…", text: "" }); else tick();
  });
  tick();
})();

// Validator card and Block proposals page: the same answer in a few words, right of the headline. Asked every 5 s and
// counted down in between; put back after each refresh of the status block.
(function () {
  const box = document.getElementById("status");
  if (!box) return;
  const LABEL = { good: ["good", "Good time now"], wait: ["warn", "Better to wait"], due: ["bad", "Block due"], unknown: ["hint", "Can't tell"] };
  let last = null, busy = false, asked = 0;  // last: { state, end } (end: when the countdown is over)
  function draw() {
    const line = document.getElementById("card-timing");
    if (!line) return;
    const [cls, label] = last ? LABEL[last.state] || LABEL.unknown : ["hint", ""];
    let rest = "";
    if (last && last.end !== null) {
      const s = Math.max(0, Math.round((last.end - Date.now()) / 1000));
      const left = Math.floor(s / 60) + ":" + String(s % 60).padStart(2, "0");
      rest = last.state === "due" ? (s ? ` · ${left} to block` : " · now") : ` · next epoch ${left}`;
    }
    const title = line.querySelector("strong"), text = line.querySelector("span");
    if (title.className !== cls) title.className = cls;
    if (title.textContent !== label) title.textContent = label;
    if (text.textContent !== rest) text.textContent = rest;
  }
  async function ask() {
    const line = document.getElementById("card-timing");
    if (!line || busy) return;
    busy = true; asked = Date.now();
    try {
      const r = await fetch(line.dataset.src, { credentials: "same-origin", cache: "no-store", signal: AbortSignal.timeout(8000) });
      if (r.status === 401) { location.href = "/login"; return; }
      const d = r.ok ? await r.json() : { state: "unknown", seconds: null };
      last = { state: d.state, end: d.seconds === null ? null : Date.now() + d.seconds * 1000 };
    } catch (e) { last = { state: "unknown", end: null }; }
    busy = false;
    draw();
  }
  function tick() {
    if (document.hidden) return;
    draw();
    const over = last && last.end !== null && last.end <= Date.now();
    if (over || Date.now() - asked >= 5000) ask();
  }
  // Coming back to the tab: never show the answer from before.
  document.addEventListener("visibilitychange", () => { last = null; draw(); if (!document.hidden) ask(); });
  new MutationObserver(draw).observe(box, { childList: true });
  setInterval(tick, 1000);
  ask();
})();

// Wallet card: copy buttons, and "Add to MetaMask" when a wallet is injected.
(function () {
  document.addEventListener("click", async (ev) => {
    const btn = ev.target.closest("button.copy");
    if (!btn) return;
    try {
      await navigator.clipboard.writeText(btn.dataset.copy);
      const old = btn.textContent; btn.textContent = "Copied"; setTimeout(() => { btn.textContent = old; }, 1200);
    } catch (e) { btn.textContent = "Select and copy"; }
  });
  const add = document.getElementById("add-wallet");
  const msg = document.getElementById("wallet-msg");
  if (!add || !window.ethereum) return;
  add.hidden = false;
  add.addEventListener("click", async () => {
    const d = add.dataset;
    try {
      await window.ethereum.request({ method: "wallet_addEthereumChain", params: [{
        chainId: d.chainId, chainName: d.name, rpcUrls: [d.rpc],
        nativeCurrency: { name: d.symbol, symbol: d.symbol, decimals: Number(d.decimals) },
        blockExplorerUrls: [d.explorer],
      }] });
      msg.textContent = "Done. Check the network in your wallet.";
    } catch (e) {
      msg.textContent = (e && e.message) ? e.message : "The wallet didn't add it. Enter the settings above by hand.";
    }
  });
})();

// Console page: follow the node's logs (read-only) and keep sync status on top.
(function () {
  const root = document.getElementById("console");
  if (!root) return;
  const out = document.getElementById("console-out");
  const filter = document.getElementById("console-filter");
  const pauseBtn = document.getElementById("console-pause");
  const stateEl = document.getElementById("console-state");
  const syncEl = document.getElementById("console-sync");
  const wrapBox = document.getElementById("console-wrap");
  const fullBtn = document.getElementById("console-full");
  const box = document.getElementById("console-box");
  const SYNC = /sync|import|snap|heal|forkchoice|download|checkpoint|backfill|head|peer|pivot|chain/i;
  // Validator tab: the lines about its duties (attestations, block proposals, activation).
  const DUTY = /attest|propos|block|deposit|activat|duties|doppelganger|slash|exit|balance/i;
  const filterLabel = document.getElementById("console-filter-label");
  const MAX = 500;
  let tab = localStorage.getItem("console-tab") || root.dataset.tabs.split(",")[0];
  let seq = 0, paused = false, lines = [];
  try { filter.checked = localStorage.getItem("console-filter") === "1"; } catch (e) {}
  try { wrapBox.checked = localStorage.getItem("console-wrap") !== "0"; } catch (e) {}
  out.classList.toggle("nowrap", !wrapBox.checked);

  function level(line) {
    if (/\b(ERROR|CRIT|FATAL)\b|level=(error|fatal)/i.test(line)) return "err";
    if (/\bWARN\b|level=warn/i.test(line)) return "warn";
    return "";
  }
  function render() {
    const atBottom = out.scrollHeight - out.scrollTop - out.clientHeight < 40;
    const frag = document.createDocumentFragment();
    for (const l of lines) {
      if (filter.checked && !(tab === "validator" ? DUTY : SYNC).test(l)) continue;
      const div = document.createElement("div");
      div.textContent = l;               // never innerHTML: log text is untrusted
      const lv = level(l); if (lv) div.className = lv;
      frag.appendChild(div);
    }
    out.replaceChildren(frag);
    if (atBottom) out.scrollTop = out.scrollHeight;
  }
  async function poll() {
    if (!paused && !document.hidden) {
      try {
        const r = await fetch(`/console/${tab}.json?after=${seq}`, { credentials: "same-origin", cache: "no-store" });
        if (r.status === 401) { location.href = "/login"; return; }
        const d = await r.json();
        if (d.missing) {
          stateEl.textContent = "Log helper not running (re-run ./control/install.sh on the node).";
        } else {
          if (d.reset) lines = [];
          if (d.lines.length) { lines = lines.concat(d.lines).slice(-MAX); render(); }
          seq = d.seq;
          stateEl.textContent = d.age > 30 ? `no new lines for ${d.age}s` : "live";
        }
      } catch (e) { stateEl.textContent = "reconnecting…"; }
    }
    setTimeout(poll, 3000);
  }
  async function pollSync() {
    try {
      const r = await fetch("/api/status", { credentials: "same-origin", cache: "no-store" });
      if (r.ok) {
        const s = await r.json(), el = s.el || {}, cl = s.cl || {};
        const n = (x) => (x == null ? "—" : Number(x).toLocaleString());
        let t;
        if (!el.up) t = "go-pulse not answering";
        else if (el.phase === "state") {
          t = `Final step: healing state · ${n(el.healed)} trie nodes fixed`;
          if (s.heal_per_min != null) t += ` (${n(Math.round(s.heal_per_min))}/min)`;
        } else if (el.phase === "starting") {
          t = "Starting sync: waiting for the chain head";
        } else if (el.syncing) {
          t = `Downloading blocks: ${n(el.current)} of ${n(el.highest)} (${(el.percent || 0).toFixed(1)}%)`;
          if (s.eta_hours != null) t += ` · ETA ~${s.eta_hours < 1 ? "<1" : Math.round(s.eta_hours)} h`;
        } else t = `Synced at block ${n(el.current)}`;
        t += ` · ${n(el.peers)} go-pulse / ${n(cl.peers)} Prysm peers`;
        syncEl.textContent = t;
        syncEl.className = "console-sync " + (!el.up ? "bad" : el.syncing ? "" : "good");
      }
    } catch (e) { /* try again */ }
    setTimeout(pollSync, 10000);
  }
  function select(name) {
    tab = name; seq = 0; lines = []; out.replaceChildren();
    if (filterLabel) filterLabel.textContent = name === "validator" ? "duty lines only" : "sync lines only";
    try { localStorage.setItem("console-tab", name); } catch (e) {}
    for (const b of root.querySelectorAll(".tab")) b.classList.toggle("active", b.dataset.tab === name);
  }
  root.addEventListener("click", (ev) => { const b = ev.target.closest(".tab"); if (b) { select(b.dataset.tab); poll(); } });
  filter.addEventListener("change", () => { try { localStorage.setItem("console-filter", filter.checked ? "1" : "0"); } catch (e) {} render(); });
  wrapBox.addEventListener("change", () => {
    try { localStorage.setItem("console-wrap", wrapBox.checked ? "1" : "0"); } catch (e) {}
    out.classList.toggle("nowrap", !wrapBox.checked);
  });
  // Full screen where the browser allows it for a page element (not iPhone Safari).
  if (box.requestFullscreen && document.fullscreenEnabled) {
    fullBtn.hidden = false;
    fullBtn.addEventListener("click", () => {
      if (document.fullscreenElement) document.exitFullscreen(); else box.requestFullscreen().catch(() => {});
    });
    document.addEventListener("fullscreenchange", () => {
      fullBtn.textContent = document.fullscreenElement ? "Exit full screen" : "Full screen";
      out.scrollTop = out.scrollHeight;
    });
  }
  pauseBtn.addEventListener("click", () => { paused = !paused; pauseBtn.textContent = paused ? "Resume" : "Pause"; stateEl.textContent = paused ? "paused" : ""; });
  select(tab); poll(); pollSync();
})();
