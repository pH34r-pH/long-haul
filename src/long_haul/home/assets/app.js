/* Long Haul Home: the whole interface. Served from this PC only; no remote scripts, fonts or trackers.
 * Plain browser JavaScript on purpose: no build step, nothing to fetch. Every piece of text is set with
 * textContent, so nothing a document or a reply contains can become markup. */
"use strict";
{
  const $ = (id) => document.getElementById(id);
  const csrf = document.querySelector('meta[name="lh-csrf"]').content;
  const MAX_FILE = 50 * 1024 * 1024;
  const MAX_CHARS = 60000;
  const WAKE_COPY = "Waking up your assistant (about 20 seconds the first time).";
  const FALLBACK_ERROR = "Something went wrong. Please try again.";

  const SCREEN_TITLES = { s0: "s0-title", s1: "s1-title", s2: "s2-title", s3: "s3-title", s4: "s4-title",
                          chat: "chat-title", goodbye: "goodbye-title" };
  let current = null;
  let state = null;
  let settings = { kwh_rate: 0.16, currency: "$", theme: "system", idle_minutes: 5, save_chats: false, subscription: 20 };
  let hw = null;          // last /api/hardware answer
  let chosen = null;      // the candidate the person is setting up
  let usingAlt = false;
  let pollTimer = null;
  let pauseBusy = false;
  let pauseMemory = "";
  let pauseProblem = "";

  // ------------------------------------------------------------------ small helpers

  async function api(method, path, body) {
    const init = { method, headers: { "X-LH-CSRF": csrf }, credentials: "same-origin", cache: "no-store" };
    if (body instanceof FormData) {
      init.body = body;
    } else if (body !== undefined) {
      init.headers["Content-Type"] = "application/json";
      init.body = JSON.stringify(body);
    }
    const res = await fetch(path, init);
    let data = {};
    try { data = await res.json(); } catch (_e) { data = {}; }
    return { ok: res.ok, status: res.status, data };
  }

  function announce(text) {
    const live = $("live");
    live.textContent = "";
    window.setTimeout(() => { live.textContent = text; }, 40);
  }

  function fmtBytes(n) {
    if (!n || n <= 0) return "0 bytes";
    if (n < 1024) return `${n} bytes`;
    const units = ["KB", "MB", "GB", "TB"];
    let value = n / 1024, i = 0;
    while (value >= 1024 && i < units.length - 1) { value /= 1024; i += 1; }
    return `${value >= 100 || i === 0 ? Math.round(value) : value.toFixed(1)} ${units[i]}`;
  }

  function fmtDuration(seconds) {
    if (seconds == null || !isFinite(seconds)) return "";
    if (seconds < 60) return "less than a minute";
    const minutes = Math.round(seconds / 60);
    if (minutes < 90) return `about ${minutes} minute${minutes === 1 ? "" : "s"}`;
    const hours = Math.round(minutes / 6) / 10;
    return `about ${hours} hours`;
  }

  const minorUnit = (cur) => (cur === "$" ? "¢" : cur === "£" ? "p" : " cents");
  function money(amount, cur) { return `${cur}${amount.toFixed(2)}`; }
  function centsFine(cents, cur) {   // the calculator: exact enough to check by hand
    if (cents >= 100) return money(cents / 100, cur);
    const digits = cents < 1 ? 3 : (cents < 10 ? 2 : 1);
    return `${cents.toFixed(digits)}${minorUnit(cur)}`;
  }
  function usedPhrase(cents, cur) {  // a reply footer: short and honest
    if (cents < 0.01) return `Used less than 0.01${minorUnit(cur)} of electricity`;
    const amount = cents >= 100 ? money(cents / 100, cur) : `${cents.toFixed(cents < 1 ? 2 : 1)}${minorUnit(cur)}`;
    return `Used about ${amount} of electricity`;
  }

  function sentence(el, text) { el.textContent = text; }

  /* "Under the hood" content is only built when someone opens it, so it never sits in the page text. */
  function hood(details, target, rows) {
    const build = () => {
      target.textContent = "";
      if (typeof rows === "string") { target.textContent = rows; return; }
      for (const [k, v] of rows) {
        const dt = document.createElement("dt"); dt.textContent = k;
        const dd = document.createElement("dd"); dd.textContent = v == null ? "unknown" : String(v);
        target.append(dt, dd);
      }
    };
    target.textContent = "";
    details._build = build;
    if (details.open) build();
  }
  document.addEventListener("toggle", (event) => {
    const el = event.target;
    if (el && el.open && typeof el._build === "function") el._build();
  }, true);

  // ------------------------------------------------------------------ screens

  function show(id, focus = true) {
    for (const name of Object.keys(SCREEN_TITLES)) $(name).hidden = name !== id;
    current = id;
    applyState();
    if (!focus) return;
    if (id === "chat") $("composer-input").focus();
    else $(SCREEN_TITLES[id]).focus({ preventScroll: false });
    window.scrollTo(0, 0);
  }

  // ------------------------------------------------------------------ theme and header

  const THEME_NAMES = { system: "following your PC", light: "light", dark: "dark" };
  function applyTheme(theme) {
    document.documentElement.setAttribute("data-theme", theme);
    $("theme-toggle").setAttribute("aria-label", `Change colors: ${THEME_NAMES[theme]}`);
    $("set-theme").value = theme;
  }

  async function saveSetting(patch) {
    const r = await api("PUT", "/api/settings", patch);
    if (r.ok) {
      settings = r.data.settings;
      if (current === "s2") renderCost();
    }
    return r;
  }

  const BADGE = {
    private: "100% Local · Works Offline",
    setup: "Setting up: downloading your assistant",
    attention: "Check needed",
  };
  function applyBadge(verdict) {
    const v = BADGE[verdict] ? verdict : "private";
    $("trust-badge").dataset.verdict = v;
    sentence($("trust-text"), BADGE[v]);
    $("trust-why").hidden = v !== "attention";
  }

  function pauseSubText() {
    if (!state) return "Active";
    if (state.paused) {
      return ["Paused — your games and apps have your graphics card.", pauseMemory, pauseProblem].filter(Boolean).join(" ");
    }
    const engine = state.engine.state;
    if (engine === "waking") return "Waking up…";
    if (engine === "ready") return "Active";
    return "Resting — wakes up when you ask";
  }

  function applyState() {
    if (!state) return;
    applyBadge(state.trust.verdict);
    $("pause-wrap").hidden = !(state.installed && current !== "goodbye");
    if (!pauseBusy) {
      $("pause-toggle").setAttribute("aria-checked", String(state.paused));
      if (!state.paused) { pauseMemory = ""; pauseProblem = ""; }
      sentence($("pause-sub"), pauseSubText());
    }
    $("paused-note").hidden = !(state.installed && state.paused && current === "chat");
  }

  async function refreshState() {
    try {
      const r = await api("GET", "/api/state");
      if (r.ok) { state = r.data; applyState(); }
    } catch (_e) { /* the next tick tries again */ }
    return state;
  }

  function startPolling() {
    window.clearInterval(pollTimer);
    pollTimer = window.setInterval(() => { if (!document.hidden && current !== "goodbye") refreshState(); }, 2000);
  }

  async function togglePause() {
    const button = $("pause-toggle");
    const turningOn = button.getAttribute("aria-checked") !== "true";
    pauseBusy = true;
    button.disabled = true;
    pauseProblem = "";
    sentence($("pause-sub"), turningOn ? "Freeing your graphics card…" : "Letting your assistant wake up…");
    try {
      const r = await api("POST", turningOn ? "/api/engine/pause" : "/api/engine/resume", {});
      if (turningOn && r.ok) {
        const { vram_before_gb: before, vram_after_gb: after } = r.data;
        pauseMemory = before != null && after != null
          ? `Graphics memory in use: ${Number(before).toFixed(1)} GB → ${Number(after).toFixed(1)} GB.` : "";
        announce("Paused. Your graphics card is free.");
      } else if (turningOn) {
        pauseProblem = r.data.message || "Couldn't free your graphics card.";
        showFixButton();
      } else {
        pauseMemory = "";
        announce("Your assistant can wake up again.");
      }
    } catch (_e) {
      pauseProblem = FALLBACK_ERROR;
    }
    pauseBusy = false;
    button.disabled = false;
    await refreshState();
    sentence($("pause-sub"), pauseSubText());
  }

  function showFixButton() {
    if ($("pause-fix")) return;
    const fix = document.createElement("button");
    fix.type = "button"; fix.id = "pause-fix"; fix.className = "link"; fix.textContent = "Fix it";
    fix.addEventListener("click", async () => {
      fix.remove();
      await api("POST", "/api/engine/fix", {});
      pauseProblem = "";
      await togglePauseRetry();
    });
    $("pause-wrap").append(fix);
  }
  async function togglePauseRetry() {
    $("pause-toggle").setAttribute("aria-checked", "false");
    await togglePause();
  }

  // ------------------------------------------------------------------ S1: your PC

  async function checkPc(recheck) {
    show("s1");
    $("pc-loading").hidden = false;
    $("pc-result").hidden = true;
    let r;
    try {
      r = recheck ? await api("POST", "/api/hardware/recheck", {}) : await api("GET", "/api/hardware");
    } catch (_e) {
      sentence($("pc-loading"), "Couldn't check your PC. Please try again.");
      return;
    }
    if (!r.ok) { sentence($("pc-loading"), "Couldn't check your PC. Please try again."); return; }
    hw = r.data;
    chosen = hw.primary;
    usingAlt = false;
    renderPc();
  }

  function renderPc() {
    $("pc-loading").hidden = true;
    $("pc-result").hidden = false;
    sentence($("pc-headline"), hw.headline);
    const lines = $("pc-lines");
    lines.textContent = "";
    for (const line of hw.lines) {
      const li = document.createElement("li");
      li.className = line.ok ? "ok" : "no";
      const mark = document.createElement("span");
      mark.className = "mark"; mark.setAttribute("aria-hidden", "true"); mark.textContent = line.ok ? "✓" : "–";
      const text = document.createElement("span"); text.textContent = line.text;
      li.append(mark, text);
      lines.append(li);
    }
    const reasons = $("pc-reasons");
    reasons.textContent = "";
    for (const reason of hw.reasons) {
      const li = document.createElement("li"); li.textContent = reason.message; reasons.append(li);
    }
    const primary = hw.primary;
    sentence($("pc-note"), primary && primary.notes && primary.notes.length ? primary.notes[0] : "");
    const ok = hw.tier !== "none";
    $("continue-cost").hidden = !ok;
    $("recheck-pc").hidden = ok;
    $("pc-none").hidden = ok;
    const h = hw.under_the_hood || {};
    hood($("pc-result").querySelector("details.hood"), $("pc-hood"), [
      ["Fit", hw.tier], ["Profile", h.profile || h.placement], ["Cards used", (h.devices || []).join(", ") || "none"],
      ["Driver", h.driver], ["Engine", h.engine_build], ["Context size", h.context_tokens],
      ["Evidence", h.evidence], ["Catalog", h.catalog],
      ["Cards found", hw.gpus.map((g) => `${g.name} (${g.vram_total_mib} MiB)`).join("; ") || "none"],
    ]);
    announce(hw.headline);
    $("s1-title").focus();
  }

  // ------------------------------------------------------------------ S2: cost and privacy

  function wattsFor(candidate) {
    const cost = hw.cost;
    if (cost.basis === "measured" && cost.extra_watts != null) return cost.extra_watts;
    if (candidate && candidate.watts) return Math.round(((candidate.watts[0] + candidate.watts[1]) / 2) * 10) / 10;
    return cost.extra_watts;
  }

  function calc(watts, seconds, rate) {
    if (watts == null) return null;
    const perReply = (watts / 1000) * (seconds / 3600) * rate * 100;
    return { perReply, per100: perReply * 100, month: (watts / 1000) * 30 * rate, nonstop: (watts / 1000) * 720 * rate,
             kwhMonth: (watts / 1000) * 30 };
  }

  function setCost(id, cents, text) {
    const el = $(id);
    el.textContent = text;
    if (cents == null) delete el.dataset.cents; else el.dataset.cents = String(cents);
  }

  function renderCostFigures(c, cur, watts) {
    if (c) {
      setCost("cost-reply", c.perReply, centsFine(c.perReply, cur));
      setCost("cost-100", c.per100, centsFine(c.per100, cur));
      setCost("cost-month", c.month * 100, money(c.month, cur));
      sentence($("cmp-local"), `about ${money(c.month, cur)} a month at 1 hour a day`);
      sentence($("cmp-nonstop"), `Even running nonstop all month, power would be about ${money(c.nonstop, cur)}.`);
    } else {
      for (const id of ["cost-reply", "cost-100", "cost-month"]) setCost(id, null, "unknown");
      sentence($("cmp-local"), watts == null ? "unknown until measured" : "enter a price");
      sentence($("cmp-nonstop"), "");
    }
  }

  function costScope(watts, cost) {
    if (watts == null) {
      return "We couldn't read your graphics card's power use, so there's no estimate yet. It will appear after your first replies.";
    }
    if (cost.basis === "measured") {
      return `Measured on your PC: about ${watts} watts extra while it writes (${cost.scope_note}).`;
    }
    return `Estimated from your graphics card's power rating (about ${watts} watts extra while it writes). `
      + `${cost.scope_note.charAt(0).toUpperCase()}${cost.scope_note.slice(1)}. It becomes a measurement after your first replies.`;
  }

  function renderCost() {
    if (!hw || !hw.cost) return;
    const cost = hw.cost, cur = settings.currency || cost.currency || "$";
    const rate = Number($("rate-input").value);
    const rateOk = isFinite(rate) && rate >= 0 && $("rate-input").value !== "";
    const watts = wattsFor(chosen);
    const c = rateOk ? calc(watts, cost.seconds_per_reply, rate) : null;
    sentence($("rate-currency"), `(${cur})`);
    $("cost-example").hidden = !cost.example;
    renderCostFigures(c, cur, watts);
    sentence($("cmp-plan"), `${money(Number(settings.subscription), cur)} a month`);
    sentence($("cmp-caveat"), cost.caveat);
    sentence($("cost-scope"), costScope(watts, cost));
    hood($("cost-hood").closest("details"), $("cost-hood"), [
      ["Extra power while writing", watts == null ? null : `${watts} W`], ["Source", cost.basis], ["Covers", cost.scope],
      ["Seconds per reply", cost.seconds_per_reply], ["Price per kWh", rateOk ? rate : null],
      ["Energy per month (1 hour a day)", c ? `${c.kwhMonth.toFixed(2)} kWh` : null],
    ]);
    const tour = $("tour-cost");
    if (tour) sentence(tour, c ? `Typical cost: about ${centsFine(c.per100, cur)} of electricity per 100 messages.` : "");
  }

  function renderRecommendation() {
    const card = chosen;
    sentence($("rec-title"), `${usingAlt ? "Smaller option" : "Recommended"}: ${card.model_name} (${card.size_label})`);
    sentence($("rec-blurb"), card.blurb);
    const facts = [card.download_bytes > 0 ? `Download ${fmtBytes(card.download_bytes)}` : "Already on this PC",
                   `Uses ${card.placement_label.charAt(0).toLowerCase()}${card.placement_label.slice(1)}`];
    if (card.tps && ["measured", "stale", "calibrated"].includes(card.evidence_status)) {
      const lo = Math.round(card.tps[0] * 0.75), hi = Math.round(card.tps[1] * 0.75);
      const where = card.evidence_status === "calibrated" ? "measured on your PC" : "measured on a similar PC";
      facts.push(`roughly ${lo === hi ? lo : `${lo}–${hi}`} words a second, ${where}`
        + (card.evidence_status === "stale" ? " (over six months ago)" : ""));
    }
    sentence($("rec-facts"), facts.join(" · "));
    $("rec-experimental").hidden = !card.experimental;
    const alt = hw.alternative;
    $("choose-smaller").hidden = !alt;
    $("choose-smaller").textContent = usingAlt ? "Choose the recommended assistant" : "Choose a smaller assistant";
    const minutes = card.download_bytes / 60e6 / 60;
    sentence($("set-up-size"), card.download_bytes > 0
      ? `(about ${fmtBytes(card.download_bytes)}${minutes >= 1 ? `, around ${Math.round(minutes)} min on fast broadband` : ""})` : "");
    const pending = card.release_pending;
    $("set-up").disabled = pending;
    const refused = $("setup-refused");
    refused.hidden = !pending;
    if (pending) sentence(refused, "This build doesn't include a verified download yet. Nothing will be installed.");
  }

  function openCost() {
    $("rate-input").value = String(settings.kwh_rate);
    renderRecommendation();
    renderCost();
    show("s2");
  }

  let rateTimer = null;
  function onRateInput(source) {
    const value = Number(source.value);
    if (source !== $("rate-input")) $("rate-input").value = source.value;
    renderCost();
    window.clearTimeout(rateTimer);
    if (source.value !== "" && isFinite(value) && value >= 0 && value <= 10) {
      rateTimer = window.setTimeout(() => saveSetting({ kwh_rate: value }), 350);
    }
  }

  // ------------------------------------------------------------------ S3: getting ready

  let setupAbort = null;
  let setupFinished = false;

  const STEP_COPY = [[/^Downloading/, "Downloading your assistant"], [/^Checking/, "Checking the download is complete and safe"]];
  function stepText(raw) {
    for (const [pattern, copy] of STEP_COPY) if (pattern.test(raw)) return copy;
    return raw;
  }

  function resetSetupUi() {
    $("setup-error").hidden = true;
    $("setup-hood").hidden = true;
    $("resume-setup").hidden = true;
    $("cancel-setup").hidden = false;
    $("setup-progress").value = 0;
    sentence($("setup-step"), "Starting…");
    sentence($("setup-detail"), "");
  }

  async function startSetup() {
    $("setup-refused").hidden = true;
    $("set-up").disabled = true;
    let r;
    try {
      r = await api("POST", "/api/setup/start", chosen ? { model_id: chosen.model_id } : {});
    } catch (_e) {
      r = { ok: false, data: { message: FALLBACK_ERROR } };
    }
    $("set-up").disabled = false;
    if (!r.ok) {
      sentence($("setup-refused"), r.data.message || FALLBACK_ERROR);
      $("setup-refused").hidden = false;
      return;
    }
    watchSetup();
  }

  function setupProblem(message, code, canRetry, retryLabel) {
    $("cancel-setup").hidden = true;
    sentence($("setup-error"), message);
    $("setup-error").hidden = false;
    if (code) { $("setup-hood").hidden = false; sentence($("setup-code"), `Code: ${code}`); }
    $("resume-setup").hidden = !canRetry;
    if (canRetry) $("resume-setup").textContent = retryLabel;
    announce(message);
  }

  function showSetupProgress(data) {
    if (!data.bytes_total || data.bytes_total <= 1) {
      $("setup-progress").value = 100;
      return;
    }
    const pct = Math.min(100, Math.floor((data.bytes_done / data.bytes_total) * 100));
    $("setup-progress").value = pct;
    const bits = [`${fmtBytes(data.bytes_done)} of ${fmtBytes(data.bytes_total)}`];
    if (data.speed_bps) bits.push(`${fmtBytes(data.speed_bps)}/s`);
    const left = fmtDuration(data.eta_s);
    if (left && data.eta_s != null) bits.push(`${left} left`);
    sentence($("setup-detail"), bits.join(" · "));
  }

  function showSetupPaused() {
    setupFinished = true;
    sentence($("setup-step"), "Paused. Your progress is saved.");
    $("cancel-setup").hidden = true;
    $("resume-setup").hidden = false;
    $("resume-setup").textContent = "Pick up where we left off";
    announce("The download is paused. Your progress is saved.");
  }

  const SETUP_EVENTS = {
    step: (data) => sentence($("setup-step"), stepText(data.step || "")),
    progress: showSetupProgress,
    retrying: () => sentence($("setup-detail"), "The connection dropped. Trying again…"),
    interrupted: () => sentence($("setup-detail"), "The connection dropped. Trying again…"),
    identity_changed: () => sentence($("setup-detail"), "The connection dropped. Trying again…"),
    done: () => { setupFinished = true; finishSetup(); },
    error: (data) => {
      setupFinished = true;
      setupProblem(data.message || FALLBACK_ERROR, data.code, data.action !== "none",
        data.code === "interrupted" ? "Pick up where we left off" : "Try again");
    },
    cancelled: showSetupPaused,
  };

  function onSetupEvent(kind, data) {
    const handler = Object.hasOwn(SETUP_EVENTS, kind) ? SETUP_EVENTS[kind] : null;
    if (handler) handler(data);
  }

  async function watchSetup(focus = true) {
    setupFinished = false;
    resetSetupUi();
    show("s3", focus);
    if (setupAbort) setupAbort.abort();
    const ctrl = new AbortController();
    setupAbort = ctrl;
    try {
      const res = await fetch("/api/setup/events", { headers: { "X-LH-CSRF": csrf }, credentials: "same-origin",
                                                      cache: "no-store", signal: ctrl.signal });
      if (res.ok) await readSse(res, onSetupEvent);
    } catch (_e) {
      if (ctrl.signal.aborted) return;
    }
    if (setupFinished || ctrl.signal.aborted) return;
    await refreshState();   // the stream ended without an answer: look at what actually happened
    if (state && state.phase === "setting_up") { window.setTimeout(() => { if (current === "s3") watchSetup(); }, 1500); return; }
    if (state && state.installed) finishSetup(); else setupProblem("Setup stopped before it finished.", "stream_ended", true, "Try again");
  }

  async function finishSetup() {
    sentence($("setup-step"), "Getting your assistant ready");
    $("setup-progress").value = 100;
    for (let i = 0; i < 120; i += 1) {
      await refreshState();
      if (state && state.installed) { show("s4"); announce("Your assistant is ready."); return; }
      await new Promise((resolve) => window.setTimeout(resolve, 500));
    }
    setupProblem("Your assistant took too long to get ready.", "not_ready", true, "Try again");
  }

  // ------------------------------------------------------------------ server-sent events

  async function readSse(res, onEvent) {
    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      let end;
      while ((end = buffer.indexOf("\n\n")) >= 0) {
        const block = buffer.slice(0, end);
        buffer = buffer.slice(end + 2);
        let name = "message";
        const data = [];
        for (const line of block.split("\n")) {
          if (line.startsWith(":")) continue;
          if (line.startsWith("event:")) name = line.slice(6).trim();
          else if (line.startsWith("data:")) data.push(line.slice(5).trimStart());
        }
        if (!data.length) continue;
        let parsed;
        try { parsed = JSON.parse(data.join("\n")); } catch (_e) { continue; }
        onEvent(name, parsed);
      }
    }
  }

  /* One chat message, streamed. `on(kind, data)` receives status, note, token, usage, done and error events. */
  async function streamMessage(chatId, text, fileIds, on, signal) {
    const res = await fetch(`/api/chats/${chatId}/messages`, {
      method: "POST", credentials: "same-origin", cache: "no-store", signal,
      headers: { "X-LH-CSRF": csrf, "Content-Type": "application/json" },
      body: JSON.stringify({ text, file_ids: fileIds }),
    });
    if (!res.ok || !(res.headers.get("Content-Type") || "").includes("text/event-stream")) {
      let data = {};
      try { data = await res.json(); } catch (_e) { data = {}; }
      on("error", { code: data.error || "request_failed", message: data.message || FALLBACK_ERROR, action: "retry" });
      return;
    }
    await readSse(res, on);
  }

  // ------------------------------------------------------------------ chat

  const chat = { id: null };
  let attachments = [];
  let streaming = false;
  let lastText = "";
  let chatCtrl = null;
  let errorHandler = null;

  async function ensureChat() {
    if (chat.id) return chat.id;
    const r = await api("POST", "/api/chats", {});
    chat.id = r.data.id;
    $("delete-chat").hidden = false;
    return chat.id;
  }

  function resetChatUi() {
    chat.id = null;
    attachments = [];
    $("messages").textContent = "";
    $("empty").hidden = false;
    $("delete-chat").hidden = true;
    $("starter-footer").hidden = true;
    renderAttachments();
    sentence($("file-note"), "");
    hideError();
    $("composer-input").placeholder = "Type your message";
    $("composer-input").value = "";
  }

  function addMessage(role, text, extra) {
    $("empty").hidden = true;
    const li = document.createElement("li");
    li.className = `msg ${role}`;
    const who = document.createElement("span");
    who.className = "who";
    who.textContent = role === "user" ? "You" : "Your assistant";
    const body = document.createElement("p");
    body.className = "body";
    body.textContent = text;
    li.append(who, body);
    if (extra) {
      const aside = document.createElement("p"); aside.className = "aside"; aside.textContent = extra; li.append(aside);
    }
    $("messages").append(li);
    li.scrollIntoView({ block: "end" });
    return { li, body };
  }

  function showError(e, onAction) {
    sentence($("error-text"), e.message || FALLBACK_ERROR);
    const labels = { wake: "Wake it up", retry: "Try again", fix: "Fix it" };
    const action = e.action in labels ? e.action : "none";
    const button = $("error-action");
    button.parentElement.hidden = action === "none";
    button.textContent = labels[action] || "";
    button.dataset.action = action;
    sentence($("error-code"), `Code: ${e.under_the_hood || e.code || "unknown"}`);
    $("error-box").hidden = false;
    errorHandler = onAction || null;
    announce(e.message || FALLBACK_ERROR);
  }
  function hideError() { $("error-box").hidden = true; errorHandler = null; }

  async function wakeUp() {
    await api("POST", "/api/engine/resume", {});
    pauseMemory = "";
    await refreshState();
    const r = await api("POST", "/api/engine/wake", {});
    if (!r.ok) { showError(r.data); return; }
    const line = $("status-line");
    line.hidden = false;
    sentence(line, WAKE_COPY);
    announce(WAKE_COPY);
    window.setTimeout(() => { if (!streaming) line.hidden = true; }, 6000);
  }

  function setStreaming(on) {
    streaming = on;
    $("send-btn").disabled = on;
    $("stop-btn").hidden = !on;
    $("messages").setAttribute("aria-busy", String(on));
    if (!on) { $("status-line").hidden = true; }
  }

  const STATUS_COPY = {
    waking: WAKE_COPY,
    reading: "Reading your file. It stays on this PC.",
    thinking: "Thinking…",
    writing: "Writing…",
  };

  // One message-and-reply exchange: what the person sent, where the reply is landing, and how far it got.
  function startTurn(input, text) {
    const sentFiles = attachments.slice();
    const mine = addMessage("user", text, sentFiles.length ? `Attached: ${sentFiles.map((f) => f.name).join(", ")}` : "");
    input.value = "";
    const reply = addMessage("assistant", "");
    reply.li.classList.add("writing");
    setStreaming(true);
    chatCtrl = new AbortController();
    return { input, text, fileIds: sentFiles.map((f) => f.id), mine, reply, status: $("status-line"),
             accepted: false, failed: false, replyText: "" };
  }

  function acceptTurn(turn) {
    if (turn.accepted) return;
    turn.accepted = true;
    attachments = [];
    renderAttachments();
    sentence($("file-note"), "");
  }

  function addAside(turn, text) {
    turn.reply.li.append(Object.assign(document.createElement("p"), { className: "aside", textContent: text }));
  }

  // Nothing was sent anywhere: put the message back so the person can retry.
  function restoreUnsent(turn) {
    if (!turn.accepted) {
      turn.mine.li.remove();
      turn.input.value = turn.text;
    }
    if (!turn.replyText) turn.reply.li.remove();
  }

  function addUsageFooter(turn, data) {
    const foot = document.createElement("p");
    foot.className = "foot";
    const secs = data.seconds == null ? "" : `${data.seconds >= 10 ? Math.round(data.seconds) : Number(data.seconds).toFixed(1)} s`;
    const cost = data.cost_cents == null ? "" : usedPhrase(data.cost_cents, settings.currency || "$");
    foot.textContent = [cost, secs].filter(Boolean).join(" · ");
    if (foot.textContent) turn.reply.li.append(foot);
  }

  const REPLY_EVENTS = {
    status(turn, data) {
      acceptTurn(turn);
      turn.status.hidden = false;
      sentence(turn.status, STATUS_COPY[data.phase] || "Working…");
    },
    note(turn, data) {
      acceptTurn(turn);
      if (data.kind === "parts") {
        addAside(turn, `I read ${data.read} of ${data.total} sections of your file and skipped the rest.`);
      } else if (data.kind === "summarized") {
        addAside(turn, "This chat is getting long. I'll summarize the older part. You can start a new chat any time.");
      }
    },
    token(turn, data) {
      acceptTurn(turn);
      if (!turn.replyText) { turn.status.hidden = true; }
      turn.replyText += data.text;
      turn.reply.body.textContent = turn.replyText;
    },
    usage: addUsageFooter,
    done(turn, data) {
      if (data.finish_reason === "cancelled") addAside(turn, "Stopped.");
    },
    error(turn, data) {
      turn.failed = true;
      restoreUnsent(turn);
      showError(data, () => {});
    },
  };

  function onReplyEvent(turn, kind, data) {
    if (Object.hasOwn(REPLY_EVENTS, kind)) REPLY_EVENTS[kind](turn, data);
  }

  function finishTurn(turn) {
    turn.reply.li.classList.remove("writing");
    setStreaming(false);
    chatCtrl = null;
    if (!turn.failed && !turn.replyText && turn.reply.li.isConnected) turn.reply.body.textContent = "(No reply. Try asking again.)";
    turn.input.focus();
    refreshState();
  }

  // False (after telling the person why) when this message cannot be sent right now.
  function canSend(text) {
    if (text.length > MAX_CHARS) {
      showError({ code: "too_large", message: "That's too long for one message. Try a shorter section.", action: "none" });
      return false;
    }
    if (state && state.paused) {
      $("paused-note").hidden = false;
      announce("Paused so your graphics card is free. Wake it up when you're ready.");
      return false;
    }
    return true;
  }

  async function sendMessage() {
    if (streaming) return;
    const input = $("composer-input");
    const text = input.value.trim();
    if (!text || !canSend(text)) return;
    hideError();
    let id;
    try { id = await ensureChat(); } catch (_e) { showError({ message: FALLBACK_ERROR, action: "retry" }); return; }
    lastText = text;
    const turn = startTurn(input, text);
    try {
      await streamMessage(id, text, turn.fileIds, (kind, data) => onReplyEvent(turn, kind, data), chatCtrl.signal);
    } catch (e) {
      if (!(e && e.name === "AbortError")) {
        turn.failed = true;
        restoreUnsent(turn);
        showError({ code: "backend_connection", message: "Lost the connection to your assistant. Try again.", action: "retry" });
      }
    }
    finishTurn(turn);
  }

  async function stopMessage() {
    if (!streaming || !chat.id) return;
    $("stop-btn").disabled = true;
    try { await api("POST", `/api/chats/${chat.id}/stop`, {}); } catch (_e) { /* the timer below ends it */ }
    const ctrl = chatCtrl;
    window.setTimeout(() => { if (ctrl) ctrl.abort(); }, 3000);
    $("stop-btn").disabled = false;
  }

  async function onErrorAction() {
    const action = $("error-action").dataset.action;
    const box = $("error-box");
    if (action === "wake") { hideError(); await wakeUp(); }
    else if (action === "fix") {
      const r = await api("POST", "/api/engine/fix", {});
      if (r.ok) { hideError(); announce("Done. You can try again."); } else showError(r.data);
    } else if (action === "retry") {
      hideError();
      if (!$("composer-input").value) $("composer-input").value = lastText;
      box.hidden = true;
      await sendMessage();
    }
  }

  // -- starters

  const STARTERS = {
    summarize: { prefill: "Summarize the attached document in a few short bullet points.", note: "Drop a PDF, Word or text file here, or use Add a file. It stays on this PC.", focusFile: true },
    email: { placeholder: "Who's it to and what happened?" },
    explain: { prefill: "Explain this document in plain words. For each point, quote the exact line you're basing it on.", note: "Drop the file here, or use Add a file.", footer: true, focusFile: true },
    notes: { placeholder: "Paste your notes here, or add a file.", note: "I'll turn them into a clean list." },
    brainstorm: { placeholder: "What would you like to think through?", note: "Nothing is saved to anyone's server." },
  };
  function useStarter(key) {
    const s = STARTERS[key];
    const input = $("composer-input");
    input.placeholder = s.placeholder || "Type your message";
    input.value = s.prefill || "";
    sentence($("file-note"), s.note || "");
    $("starter-footer").hidden = !s.footer;
    if (s.focusFile) $("file-label").focus(); else input.focus();
  }

  // -- files

  function renderAttachments() {
    const box = $("attachments");
    box.textContent = "";
    for (const file of attachments) {
      const chip = document.createElement("span");
      chip.className = "chip";
      const name = document.createElement("span");
      name.textContent = file.pages ? `${file.name} · ~${file.pages} page${file.pages === 1 ? "" : "s"}` : file.name;
      const fits = document.createElement("span");
      fits.className = "fits";
      fits.dataset.fits = file.fits;
      fits.textContent = file.fits === "whole" ? "Fits: I'll read all of it" : "Long: I'll read it in parts";
      const remove = document.createElement("button");
      remove.type = "button";
      remove.textContent = "Remove";
      remove.setAttribute("aria-label", `Remove ${file.name}`);
      remove.addEventListener("click", async () => {
        await api("DELETE", `/api/files/${file.id}`);
        attachments = attachments.filter((f) => f.id !== file.id);
        renderAttachments();
        announce(`${file.name} was removed.`);
      });
      chip.append(name, fits, remove);
      box.append(chip);
    }
  }

  const EXTENSIONS = ["pdf", "docx", "txt", "md", "csv"];
  async function addFile(file) {
    const note = $("file-note");
    const ext = file.name.includes(".") ? file.name.split(".").pop().toLowerCase() : "";
    if (!EXTENSIONS.includes(ext)) { sentence(note, "I can read PDF, Word, text, Markdown and CSV files."); return; }
    if (file.size > MAX_FILE) { sentence(note, "That file is over 50 MB. Try a smaller one."); return; }
    sentence(note, `Reading ${file.name}. It stays on this PC.`);
    try {
      const id = await ensureChat();
      const form = new FormData();
      form.append("chat_id", id);
      form.append("file", file, file.name);
      const r = await api("POST", "/api/files", form);
      if (!r.ok) { sentence(note, r.data.message || FALLBACK_ERROR); return; }
      const rec = r.data;
      if (!rec.accepted) {
        sentence(note, rec.scanned ? "This looks like a scan. I can't read pictures yet. Try a copy where you can select the text."
          : rec.message);
        return;
      }
      attachments.push(rec);
      renderAttachments();
      sentence(note, rec.message);
      announce(rec.message);
    } catch (_e) {
      sentence(note, FALLBACK_ERROR);
    }
  }
  async function addFiles(list) { for (const file of Array.from(list)) await addFile(file); }

  // ------------------------------------------------------------------ dialogs: proof, offline test

  async function openProof() {
    let t;
    try { t = (await api("GET", "/api/trust")).data; } catch (_e) { return; }
    const verdict = t.verdict;
    sentence($("proof-verdict"),
      verdict === "private" ? "Yes. Your assistant only talks to this PC."
        : verdict === "setup" ? "Your assistant is being downloaded right now. That's the only time Long Haul uses the internet, and it only receives data."
          : "Check needed. Something may be connected to the outside. Close Long Haul and reopen it from its shortcut.");
    sentence($("proof-ext"), String(t.external_connections));
    sentence($("proof-bytes"), fmtBytes(t.bytes_sent_external));
    sentence($("proof-listening"), `Long Haul is listening only on this PC (${t.listening}).`);
    hood($("proof-raw").closest("details"), $("proof-raw"), JSON.stringify(t, null, 2));
    $("proof-dialog").showModal();
  }

  const off = { active: false, timer: null, chatId: null, advanced: false, asking: false };

  function resetOfflineUi() {
    $("off-step1").hidden = false;
    $("off-step2").hidden = true;
    $("off-skip").hidden = false;
    $("off-skip-note").hidden = true;
    $("off-success").hidden = true;
    $("off-back").hidden = true;
    sentence($("off-answer"), "");
    sentence($("off-wait"), "Waiting for the internet to go off…");
    off.advanced = false;
  }

  async function openOffline() {
    resetOfflineUi();
    $("offline-dialog").showModal();
    off.active = true;
    try { await api("POST", "/api/trust/offline-test", { active: true }); } catch (_e) { /* the probe still works */ }
    pollProbe();
  }

  async function pollProbe() {
    window.clearTimeout(off.timer);
    if (!off.active || off.advanced) return;
    try {
      const r = await api("POST", "/api/trust/probe", {});
      if (!off.active || off.advanced) return;
      if (r.ok && r.data.online === false) {
        off.advanced = true;
        $("off-step1").hidden = true;
        $("off-step2").hidden = false;
        announce("The internet is off. Asking your assistant now.");
        askOffline();
        return;
      }
    } catch (_e) { /* try again below */ }
    off.timer = window.setTimeout(pollProbe, 2000);
  }

  async function askOffline() {
    if (off.asking) return;
    const prompt = $("off-prompt").value.trim();
    if (!prompt) return;
    off.asking = true;
    $("off-send").disabled = true;
    $("off-success").hidden = true;
    $("off-back").hidden = true;
    sentence($("off-answer"), "");
    let text = "", ok = false;
    try {
      if (!off.chatId) off.chatId = (await api("POST", "/api/chats", {})).data.id;
      await streamMessage(off.chatId, prompt, [], (kind, data) => {
        if (kind === "status") sentence($("off-answer"), text || STATUS_COPY[data.phase] || "");
        else if (kind === "token") { text += data.text; sentence($("off-answer"), text); }
        else if (kind === "done") ok = true;
        else if (kind === "error") sentence($("off-answer"), data.message || FALLBACK_ERROR);
      });
    } catch (_e) {
      sentence($("off-answer"), FALLBACK_ERROR);
    }
    off.asking = false;
    $("off-send").disabled = false;
    if (ok) {
      $("off-success").hidden = false;
      $("off-back").hidden = false;
      announce("It answered with the internet off. Nothing needed to leave your PC.");
    }
  }

  async function endOfflineTest() {
    off.active = false;
    window.clearTimeout(off.timer);
    try { await api("POST", "/api/trust/offline-test", { active: false }); } catch (_e) { /* ignore */ }
    if (off.chatId) { const id = off.chatId; off.chatId = null; try { await api("DELETE", `/api/chats/${id}`); } catch (_e) { /* ignore */ } }
  }

  // ------------------------------------------------------------------ settings, developer drawer, uninstall

  async function openSettings() {
    try {
      const r = await api("GET", "/api/settings");
      if (r.ok) settings = r.data.settings;
    } catch (_e) { /* use what we have */ }
    $("set-theme").value = settings.theme;
    $("set-rate").value = String(settings.kwh_rate);
    $("set-plan").value = String(settings.subscription);
    $("set-idle").value = String(settings.idle_minutes);
    $("set-save").checked = !!settings.save_chats;
    resetDeleteAll();
    $("settings-dialog").showModal();
  }

  let deleteTimer = null;
  function resetDeleteAll() {
    window.clearTimeout(deleteTimer);
    $("delete-all").textContent = "Delete all conversations";
    $("delete-all").dataset.armed = "0";
  }
  async function deleteAll() {
    const button = $("delete-all");
    if (button.dataset.armed !== "1") {
      button.dataset.armed = "1";
      button.textContent = "Click again to delete everything";
      deleteTimer = window.setTimeout(resetDeleteAll, 5000);
      return;
    }
    resetDeleteAll();
    const list = (await api("GET", "/api/chats")).data.chats || [];
    for (const item of list) await api("DELETE", `/api/chats/${item.id}`);
    resetChatUi();
    announce("All conversations were deleted.");
  }

  function numberField(el, min, max, whole) {
    const v = Number(el.value);
    if (el.value === "" || !isFinite(v) || v < min || v > max || (whole && !Number.isInteger(v))) return null;
    return v;
  }

  let devKey = null;
  let devTimer = null;
  function hideKey() {
    devKey = null;
    window.clearTimeout(devTimer);
    $("dev-reveal").textContent = "Reveal";
    if ($("dev-key").dataset.masked) sentence($("dev-key"), $("dev-key").dataset.masked);
  }
  async function loadDev() {
    const r = await api("GET", "/api/dev");
    if (!r.ok) { sentence($("dev-note"), r.data.message || FALLBACK_ERROR); return; }
    sentence($("dev-url"), r.data.base_url);
    sentence($("dev-models"), r.data.models.join(", "));
    $("dev-key").dataset.masked = r.data.key_masked;
    sentence($("dev-key"), r.data.key_masked);
    sentence($("dev-note"), "This key only allows chatting. It can't change anything else.");
  }
  async function fetchKey() {
    const r = await api("POST", "/api/dev/reveal-key", {});
    return r.ok ? r.data.key : null;
  }
  async function toggleReveal() {
    if (devKey) { hideKey(); return; }
    devKey = await fetchKey();
    if (!devKey) return;
    sentence($("dev-key"), devKey);
    $("dev-reveal").textContent = "Hide";
    devTimer = window.setTimeout(hideKey, 30000);
  }
  async function copyKey() {
    const key = devKey || await fetchKey();
    try {
      await navigator.clipboard.writeText(key);
      sentence($("dev-note"), "Copied. Paste it into your tool.");
    } catch (_e) {
      sentence($("dev-note"), "Couldn't copy automatically. Use Reveal, then select and copy it.");
    }
  }

  async function openUninstall() {
    $("settings-dialog").close();
    let plan;
    try { plan = (await api("GET", "/api/uninstall/plan")).data; } catch (_e) { plan = { items: [] }; }
    const list = $("uninstall-items");
    list.textContent = "";
    let model = null;
    for (const item of plan.items.filter((i) => !i.refused)) {
      const li = document.createElement("li");
      li.textContent = item.size_bytes > 0 ? `${item.label} (${fmtBytes(item.size_bytes)})` : item.label;
      list.append(li);
      if (item.kind === "model") model = item;
    }
    $("rm-model").parentElement.hidden = !model;
    sentence($("rm-model-size"), model && model.size_bytes > 0 ? `(frees ${fmtBytes(model.size_bytes)})` : "");
    $("rm-model").checked = true;
    $("rm-save").checked = false;
    $("uninstall-dialog").dataset.docs = plan.documents_dir || "";
    $("uninstall-dialog").showModal();
  }

  async function confirmUninstall() {
    const body = { delete_model: $("rm-model").checked };
    if ($("rm-save").checked && $("uninstall-dialog").dataset.docs) body.save_chats_to = $("uninstall-dialog").dataset.docs;
    $("rm-confirm").disabled = true;
    const r = await api("POST", "/api/uninstall", body);
    $("rm-confirm").disabled = false;
    if (!r.ok) { announce(r.data.message || FALLBACK_ERROR); return; }
    window.clearInterval(pollTimer);
    $("uninstall-dialog").close();
    $("app-header").hidden = true;
    show("goodbye");
    announce("Long Haul has been removed. Nothing is left running.");
  }

  // ------------------------------------------------------------------ wiring

  function wireNavigation() {
    $("check-pc").addEventListener("click", () => checkPc(false));
    $("recheck-pc").addEventListener("click", () => checkPc(true));
    $("continue-cost").addEventListener("click", openCost);
    $("choose-smaller").addEventListener("click", () => {
      usingAlt = !usingAlt;
      chosen = usingAlt ? hw.alternative : hw.primary;
      renderRecommendation();
      renderCost();
    });
    $("rate-input").addEventListener("input", (e) => onRateInput(e.target));
    $("set-up").addEventListener("click", startSetup);
    $("cancel-setup").addEventListener("click", async () => { try { await api("POST", "/api/setup/cancel", {}); } catch (_e) { /* ignore */ } });
    $("resume-setup").addEventListener("click", startSetup);
    $("tour-btn").addEventListener("click", () => {
      const open = $("tour").hidden;
      $("tour").hidden = !open;
      $("tour-btn").setAttribute("aria-expanded", String(open));
      $("tour-btn").textContent = open ? "Hide the tour" : "Take a quick tour";
    });
    $("start-chatting").addEventListener("click", () => { resetChatUi(); show("chat"); });
    $("try-offline").addEventListener("click", openOffline);
    $("try-offline-2").addEventListener("click", openOffline);

    $("trust-badge").addEventListener("click", openProof);
    $("trust-why").addEventListener("click", openProof);
    $("pause-toggle").addEventListener("click", togglePause);
    $("wake-btn").addEventListener("click", wakeUp);
    $("theme-toggle").addEventListener("click", () => {
      const order = ["system", "light", "dark"];
      const next = order[(order.indexOf(document.documentElement.getAttribute("data-theme")) + 1) % order.length];
      applyTheme(next);
      saveSetting({ theme: next });
    });
  }

  function wireChat() {
    $("composer").addEventListener("submit", (e) => { e.preventDefault(); sendMessage(); });
    $("composer-input").addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); sendMessage(); }
    });
    $("stop-btn").addEventListener("click", stopMessage);
    $("error-action").addEventListener("click", onErrorAction);
    $("new-chat").addEventListener("click", () => { resetChatUi(); $("composer-input").focus(); announce("Started a new chat."); });
    $("delete-chat").addEventListener("click", async () => {
      if (!chat.id) return;
      const id = chat.id;
      await api("DELETE", `/api/chats/${id}`);
      resetChatUi();
      announce("This chat and its files were deleted.");
      $("composer-input").focus();
    });
    for (const button of document.querySelectorAll(".starter")) {
      button.addEventListener("click", () => useStarter(button.dataset.starter));
    }
    $("file-input").addEventListener("change", async (e) => { const files = e.target.files; await addFiles(files); e.target.value = ""; });
    $("file-label").addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") { e.preventDefault(); $("file-input").click(); }
    });
    const zone = $("chat");
    let depth = 0;
    window.addEventListener("dragover", (e) => e.preventDefault());
    window.addEventListener("drop", (e) => e.preventDefault());   // never let a dropped file open in the window
    zone.addEventListener("dragenter", (e) => { e.preventDefault(); depth += 1; zone.classList.add("dropping"); });
    zone.addEventListener("dragleave", () => { depth = Math.max(0, depth - 1); if (!depth) zone.classList.remove("dropping"); });
    zone.addEventListener("drop", async (e) => {
      e.preventDefault();
      depth = 0;
      zone.classList.remove("dropping");
      if (e.dataTransfer && e.dataTransfer.files.length) await addFiles(e.dataTransfer.files);
    });
  }

  function wireOfflineTest() {
    $("off-send").addEventListener("click", askOffline);
    $("off-skip").addEventListener("click", async () => {
      $("off-step1").hidden = true;
      $("off-step2").hidden = true;
      $("off-skip").hidden = true;
      $("off-skip-note").hidden = false;
      await endOfflineTest();
    });
    $("off-close").addEventListener("click", () => $("offline-dialog").close());
    $("offline-dialog").addEventListener("close", endOfflineTest);
  }

  function wireSettings() {
    $("settings-btn").addEventListener("click", openSettings);
    $("settings-close").addEventListener("click", () => { hideKey(); $("settings-dialog").close(); });
    $("settings-dialog").addEventListener("close", hideKey);
    $("set-theme").addEventListener("change", (e) => { applyTheme(e.target.value); saveSetting({ theme: e.target.value }); });
    $("set-rate").addEventListener("change", (e) => {
      const v = numberField(e.target, 0, 10, false);
      if (v == null) { e.target.value = String(settings.kwh_rate); return; }
      saveSetting({ kwh_rate: v });
    });
    $("set-plan").addEventListener("change", (e) => {
      const v = numberField(e.target, 0, 1000, false);
      if (v == null) { e.target.value = String(settings.subscription); return; }
      saveSetting({ subscription: v });
    });
    $("set-idle").addEventListener("change", (e) => {
      const v = numberField(e.target, 1, 120, true);
      if (v == null) { e.target.value = String(settings.idle_minutes); return; }
      saveSetting({ idle_minutes: v });
    });
    $("set-save").addEventListener("change", (e) => saveSetting({ save_chats: e.target.checked }));
    $("delete-all").addEventListener("click", deleteAll);
    $("dev-drawer").addEventListener("toggle", () => { if ($("dev-drawer").open) loadDev(); else hideKey(); });
    $("dev-reveal").addEventListener("click", toggleReveal);
    $("dev-copy").addEventListener("click", copyKey);
    $("dev-connect").addEventListener("click", async () => {
      const r = await api("POST", "/api/dev/connect-t3", {});
      sentence($("dev-note"), r.data.message || FALLBACK_ERROR);
    });
    $("dev-disconnect").addEventListener("click", async () => {
      await api("POST", "/api/dev/disconnect", {});
      hideKey();
      sentence($("dev-url"), "");
      sentence($("dev-models"), "");
      sentence($("dev-key"), "hidden");
      $("dev-key").dataset.masked = "";
      sentence($("dev-note"), "Disconnected. The old key no longer works.");
    });
  }

  function wireUninstall() {
    $("remove-btn").addEventListener("click", openUninstall);
    $("rm-cancel").addEventListener("click", () => $("uninstall-dialog").close());
    $("rm-confirm").addEventListener("click", confirmUninstall);

    document.addEventListener("visibilitychange", () => { if (!document.hidden) refreshState(); });
  }

  function wire() {
    wireNavigation();
    wireChat();
    wireOfflineTest();
    wireSettings();
    wireUninstall();
  }

  // ------------------------------------------------------------------ start

  async function boot() {
    wire();
    try {
      const [s, st] = await Promise.all([api("GET", "/api/settings"), api("GET", "/api/state")]);
      if (s.ok) settings = s.data.settings;
      if (st.ok) state = st.data;
    } catch (_e) { /* the first screen explains what to do */ }
    applyTheme(settings.theme || "system");
    startPolling();
    // Focus stays at the top of the page on load, so the skip link and the header are the first things reached by keyboard.
    if (!state) { show("s0", false); return; }
    if (state.phase === "setting_up") { watchSetup(false); }
    else if (state.installed) { resetChatUi(); show("chat", false); }
    else { show("s0", false); }
  }

  boot();
}
