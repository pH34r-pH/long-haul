// Mirrors the Android app's Fleet tab. Data comes only from this host's bridge.
const token = document.querySelector('meta[name="console-token"]').content;
const $ = (id) => document.getElementById(id);
const openCards = new Set();

async function api(path, body) {
  const response = await fetch(path, {
    method: body === undefined ? "GET" : "POST",
    headers: { "X-Console-Token": token, ...(body === undefined ? {} : { "Content-Type": "application/json" }) },
    body: body === undefined ? undefined : JSON.stringify(body),
    cache: "no-store",
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.error ?? `HTTP ${response.status}`);
  return data;
}

function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs)) {
    if (value == null) continue;
    if (key === "class") node.className = value;
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else node.setAttribute(key, value);
  }
  for (const child of children.flat()) if (child != null) node.append(child);
  return node;
}

const gib = (mib) => (mib >= 1024 * 1024 ? `${+(mib / 1024 / 1024).toFixed(1)} TiB` : `${+(mib / 1024).toFixed(1)} GiB`);

function amount(resource) {
  const size = resource.memoryMiB ?? resource.storageMiB;
  if (size != null) return gib(size);
  if (resource.computeTops != null) return `${resource.computeTops} TOPS`;
  return null;
}

function counted(items) {
  const names = new Map();
  for (const r of items) {
    const name = [r.model ?? "Unidentified", amount(r) && `(${amount(r)})`].filter(Boolean).join(" ");
    names.set(name, (names.get(name) ?? 0) + 1);
  }
  return [...names].map(([name, count]) => (count > 1 ? `${count}× ${name}` : name)).join(", ");
}

function npuLine(vessel, found) {
  if (found.length) return counted(found) + (found.some((r) => r.basis === "specification") ? " · per chip spec" : "");
  return { none: "None found", failed: "Check failed" }[vessel.npuProbe] ?? "Not checked";
}

function summary(vessel) {
  if (!vessel.resources.length) return ["No hardware reported"];
  const of = (kind) => vessel.resources.filter((r) => r.kind === kind);
  const lines = ["cpu", "gpu"].filter((kind) => of(kind).length).map((kind) => `${kind.toUpperCase()}: ${counted(of(kind))}`);
  lines.push(`NPU: ${npuLine(vessel, of("npu"))}`);
  const memory = of("memory").map(amount).find(Boolean);
  if (memory) lines.push(`RAM: ${memory}`);
  const rating = vessel.rating;
  if (!rating) return [...lines, "AI: Not rated"];
  const rank = rating.ranked > 1 ? `#${rating.rank} of ${rating.ranked} · ` : "";
  lines.push(`GEN: ${rating.generation}`, `AI: ${rank}${rating.compute}`, `LLM: ${rating.llm}`);
  return lines;
}

function reach(vessel) {
  if (vessel.path === "local") return "This host";
  if (vessel.online === true) return vessel.path === "relay" ? "Online · relayed" : "Online · direct";
  if (vessel.online === false) return "Offline";
  return "Unknown";
}

function evidence(vessel) {
  const sessions = vessel.priorSessions ?? [];
  if (!sessions.length) return null;
  const count = (source) => sessions.filter((s) => s.source === source).length;
  const parts = [["browser", "from the browser"], ["app", "from the app"], ["host", "from this host"]]
    .filter(([source]) => count(source)).map(([source, label]) => `${count(source)} ${label}`);
  return el("div", { class: "evidence" }, `Verified sessions: ${parts.join(" · ")}`);
}

function vesselCard(vessel) {
  const open = openCards.has(vessel.id);
  const details = open ? el("div", { class: "resources" },
    vessel.resources.flatMap((r) => [el("span", { class: "kind" }, r.kind.toUpperCase()),
      el("span", {}, [r.model ?? "Unidentified", amount(r), ...(r.details ?? [])].filter(Boolean).join(" · "))]),
    el("span", {}), el("span", { class: "muted small" }, vessel.source === "discovered" ? "Read from the host itself."
      : vessel.source === "enrolled" ? "Reported by the device when it enrolled." : "From a vessel manifest; not a live measurement.")) : null;
  return el("button", { class: "card", type: "button", "aria-expanded": String(open),
    onclick: () => { open ? openCards.delete(vessel.id) : openCards.add(vessel.id); refresh(); } },
    el("div", { class: "row" }, el("span", { class: `dot${vessel.online ? " on" : ""}`, "aria-hidden": "true" }),
      el("span", { class: "name grow" }, vessel.name), el("span", { class: "muted small" }, reach(vessel))),
    summary(vessel).map((line) => el("div", { class: "muted" }, line)), evidence(vessel), details);
}

function peerRow(peer) {
  const status = peer.online ? (peer.path === "relay" ? "online · relayed" : "online · direct") : "offline";
  return el("div", { class: "card row" },
    el("span", { class: `dot${peer.online ? " on" : ""}`, "aria-hidden": "true" }),
    el("div", { class: "grow" }, el("div", { class: "name" }, peer.name),
      el("div", { class: "muted small" }, [peer.os, status, ...peer.tags].join(" · "))),
    peer.inFleet ? el("span", { class: "chip" }, "In fleet")
      : el("button", { class: "action", type: "button", onclick: () => showPlan(peer) }, "Add to fleet"),
    peer.inFleet && peer.sshAlias ? el("button", { class: "action", type: "button", onclick: () => showPlan(peer) }, "Manage") : null);
}

async function showPlan(peer) {
  const panel = $("plan");
  panel.hidden = false;
  panel.replaceChildren(el("div", { class: "name" }, `Add ${peer.name}`), el("p", { class: "muted" }, "Checking your SSH access and working out the plan…"));
  try {
    const plan = await api(`/api/plan?peer=${encodeURIComponent(peer.dnsName)}`);
    const ready = plan.method === "ssh" && plan.blockers.length === 0 && plan.deployEnabled;
    const note = plan.method === "app" ? "Phones join through the app; nothing is installed remotely."
      : plan.method === "local" ? "This device is set up on the device itself."
      : plan.deployEnabled ? "Runs over your own SSH access. Everything is installed under your home folder, and Undo removes it."
      : "Deploy is off. Start the bridge with --allow-deploy to enable it; this is a dry run.";
    const progress = el("ol", { id: "progress" });
    const button = el("button", { class: "action", type: "button", disabled: ready ? null : "",
      onclick: () => runDeploy(plan, peer, button, progress) }, ready ? `${plan.update ? "Update" : "Deploy to"} ${plan.device}` : "Deploy unavailable");
    if (ready) button.removeAttribute("disabled");
    const undo = plan.canUndo ? el("button", { class: "action", type: "button", disabled: plan.deployEnabled ? null : "",
      onclick: () => runDeploy(plan, peer, undo, progress, "undo") }, `Undo: remove from ${plan.device}`) : null;
    if (undo && plan.deployEnabled) undo.removeAttribute("disabled");
    panel.replaceChildren(...[
      el("div", { class: "name" }, `${plan.canUndo ? "Manage" : "Add"} ${plan.device}`),
      plan.blockers.length ? el("ul", {}, plan.blockers.map((blocker) => el("li", { class: "blocker" }, blocker))) : null,
      el("ol", {}, plan.steps.map((step) => el("li", {}, step))),
      el("p", { class: "muted small" }, note), button, undo, progress].filter(Boolean));
    panel.scrollIntoView({ behavior: "smooth", block: "nearest" });
  } catch (error) {
    panel.replaceChildren(el("p", { class: "error" }, error.message));
  }
}

async function runDeploy(plan, peer, button, progress, kind = "deploy") {
  button.disabled = true;
  progress.replaceChildren(el("li", { class: "muted" }, "Starting…"));
  try {
    const { id } = await api("/api/deploy", { peer: peer.dnsName, plan: plan.hash, kind });
    for (;;) {
      const job = await api(`/api/deploy?id=${id}`);
      progress.replaceChildren(...job.steps.map((s) => el("li", { class: s.ok ? "" : "error" }, `${s.ok ? "Done" : "Failed"}: ${s.name}. ${s.detail}`)));
      if (job.state !== "running") {
        progress.append(el("li", { class: job.state === "done" ? "evidence" : "error" },
          job.state === "done" ? (kind === "undo" ? "Removed. The device is no longer in the fleet." : plan.update ? "Updated." : "Added to the fleet.") : "Stopped. Nothing further was changed. You can fix the cause and run it again, or Undo."));
        if (job.state === "failed") button.disabled = false;
        refresh();
        return;
      }
      await new Promise((resolve) => setTimeout(resolve, 1500));
    }
  } catch (error) {
    progress.replaceChildren(el("li", { class: "error" }, error.message));
    button.disabled = false;
  }
}

function renderContribute(state) {
  const box = $("contribute");
  if (!state) {
    box.disabled = true;
    $("contribute-detail").textContent = "Start the bridge with --state or --ledger-blob to record contributions.";
    return;
  }
  box.disabled = false;
  box.checked = state.on;
  $("contribute-detail").textContent = state.error ?? (state.on
    ? `Running a small synthetic job every few seconds. ${state.accepted} accepted so far.`
    : "Runs a small synthetic job (a CPU toy test, not a benchmark) on this host while the switch is on. Each result is checked.");
}

async function refresh() {
  try {
    const state = await api("/api/state");
    const vessels = state.fleet.vessels;
    $("summary").textContent = `${vessels.length} ${vessels.length === 1 ? "vessel" : "vessels"} · updates every 10 s`;
    $("vessels").replaceChildren(...vessels.map(vesselCard));
    $("peers").replaceChildren(...(state.tailnet.length ? state.tailnet.map(peerRow) : [el("p", { class: "muted" }, "No other devices reported by Tailscale.")]));
    renderContribute(state.contribute);
    $("error").hidden = true;
  } catch (error) {
    $("error").textContent = error.message;
    $("error").hidden = false;
  }
}

$("contribute").addEventListener("change", async (event) => {
  event.target.disabled = true;
  try {
    renderContribute(await api("/api/contribute", { on: event.target.checked }));
  } catch (error) {
    $("contribute-detail").textContent = error.message;
    event.target.checked = !event.target.checked;
  } finally {
    event.target.disabled = false;
  }
});

refresh();
setInterval(() => { if (document.visibilityState === "visible") refresh(); }, 10_000);
