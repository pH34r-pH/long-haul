import { createGatewayClient } from "./gateway.mjs";
import { forwardVisibilityChanges } from "./page-visibility.mjs";

const joinButton = document.querySelector("#join");
const stopButton = document.querySelector("#stop");
const status = document.querySelector("#status");
const snapshotOutput = document.querySelector("#snapshot");

const contributeButton = document.querySelector("#contribute");
const rememberButton = document.querySelector("#remember");
const contributeStatus = document.querySelector("#contribute-status");
const pairOutput = document.querySelector("#pair-code");

const gateway = createGatewayClient();
let worker = null;
let stopFallback = null;
let pendingJob = null; // { jobId, token } for the one job in flight
let session = null; // { id, secret }: held in memory only, gone when the tab closes

function renderState(state, message) {
  status.dataset.state = state;
  status.textContent = message;
  joinButton.disabled = state === "joining" || state === "active" || state === "paused" || state === "stopping";
  stopButton.disabled = !(state === "joining" || state === "active" || state === "paused");
  contributeButton.disabled = state !== "active" || pendingJob !== null;
  if (state === "stopped" || state === "error") {
    pendingJob = null;
    session = null;
    rememberButton.disabled = true;
    pairOutput.textContent = "";
  }
}

function say(message) {
  contributeStatus.textContent = message;
}

async function contribute() {
  if (!worker || pendingJob) return;
  contributeButton.disabled = true;
  rememberButton.disabled = true;
  pairOutput.textContent = "";
  say("Asking the gateway for a toy job…");
  try {
    const job = await gateway.claim();
    pendingJob = { jobId: job.jobId, token: job.token };
    say("Running the toy job in this tab's worker…");
    worker?.postMessage({ type: "RUN", jobId: job.jobId, input: job.input });
  } catch (error) {
    pendingJob = null;
    say(`Could not start: ${error.message}`);
    contributeButton.disabled = status.dataset.state !== "active";
  }
}

async function finishJob(message) {
  const job = pendingJob;
  if (!job || job.jobId !== message.jobId) return;
  say("Sending the result to be verified…");
  try {
    const accepted = await gateway.complete(job.token, message.result);
    session = { id: accepted.sessionId, secret: accepted.sessionSecret };
    say("Accepted. The gateway recomputed the answer and it matched. This is a synthetic toy job, not a benchmark.");
    rememberButton.disabled = false;
  } catch (error) {
    say(`Not accepted: ${error.message}`);
  } finally {
    pendingJob = null;
    contributeButton.disabled = status.dataset.state !== "active";
  }
}

async function remember() {
  if (!session) return;
  rememberButton.disabled = true;
  try {
    const { code, expiresInSeconds } = await gateway.pairCode(session.id, session.secret);
    pairOutput.textContent = code;
    say(`Enter this code in the Long Haul Android app within ${Math.round(expiresInSeconds / 60)} minutes. It works once.`);
  } catch (error) {
    say(`Could not create a code: ${error.message}`);
    rememberButton.disabled = false;
  }
}

contributeButton.addEventListener("click", contribute);
rememberButton.addEventListener("click", remember);

function disposeWorker(current) {
  if (current === worker && stopFallback !== null) {
    clearTimeout(stopFallback);
    stopFallback = null;
  }
  current.terminate();
  if (worker === current) worker = null;
}

function stopSession(reason = "user", immediate = false) {
  const current = worker;
  if (!current) return;

  renderState("stopping", "Stopping this tab's worker…");
  if (immediate) {
    disposeWorker(current);
    renderState("stopped", "Stopped. No worker is active.");
    return;
  }

  current.postMessage({ type: "STOP", reason });
  stopFallback = setTimeout(() => {
    disposeWorker(current);
    renderState("stopped", "Stopped. No worker is active.");
  }, 500);
}

joinButton.addEventListener("click", () => {
  if (worker) return;
  snapshotOutput.textContent = "Waiting for the browser capability snapshot…";
  renderState("joining", "Joining this tab… capability hints only; no work is being run.");

  try {
    worker = new Worker(new URL("./worker.mjs", import.meta.url), { type: "module" });
  } catch (error) {
    renderState("error", `Could not start a browser worker: ${error.message}`);
    return;
  }

  const current = worker;
  current.addEventListener("message", (event) => {
    if (current !== worker) return;
    const message = event.data;
    if (message?.type === "SNAPSHOT") {
      snapshotOutput.textContent = JSON.stringify(message.snapshot, null, 2);
      const paused = message.lifecycle === "paused";
      renderState(paused ? "paused" : "active", paused
        ? "Paused because this tab is hidden. No work is being run."
        : "Joined for this tab. Capability snapshot only; no work is being run.");
    } else if (message?.type === "LIFECYCLE") {
      const paused = message.lifecycle === "paused";
      renderState(paused ? "paused" : "active", paused
        ? "Paused because this tab is hidden. No work is being run."
        : "Joined for this tab. Capability snapshot only; no work is being run.");
    } else if (message?.type === "RESULT") {
      void finishJob(message);
    } else if (message?.type === "RUN_ERROR") {
      pendingJob = null;
      say(`The worker could not run the job: ${message.message}`);
      renderState("active", "Joined for this tab.");
    } else if (message?.type === "STOPPED") {
      disposeWorker(current);
      renderState("stopped", "Stopped. No worker is active.");
    } else if (message?.type === "ERROR") {
      disposeWorker(current);
      renderState("error", `Capability snapshot failed: ${message.message}`);
    }
  });
  current.addEventListener("error", (event) => {
    event.preventDefault();
    disposeWorker(current);
    renderState("error", "The browser worker failed and was stopped.");
  });

  current.postMessage({ type: "JOIN", visibility: document.visibilityState });
});

stopButton.addEventListener("click", () => stopSession("user"));

forwardVisibilityChanges(document, () => worker);

window.addEventListener("pagehide", () => stopSession("pagehide", true));
