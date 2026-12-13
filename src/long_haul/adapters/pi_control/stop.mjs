// E2.1 deterministic stop rule for structured Pi tool sessions (production port).
//
// Pure decision code: no filesystem, shell, network or model access. Transcript content and tool arguments are
// data. The hardcoded E2 fixtures and verifier image are replaced by a trusted protocol binding supplied by the host
// controller (never by the worker or repository).
//
// The rule fires only after two consecutive assistant turns that each contain exactly one complete public check with
// distinct tool-call ids and the same task, session, protocol, checker kit, verifier image and changed candidate
// digest, every required check passing in the expected order. Any intervening read, edit, mixed batch, failure,
// missing receipt or stale revision resets the streak.
//
// Default mode is "shadow": the trigger is observed and recorded but never terminates. In "enabled" mode the
// trigger requests termination on the second eligible tool result; the host must then drain pending operations,
// check cancellation and the deadline, resnapshot, rerun verification and require clean settlement (see settle()).
// Stopping authorizes submission only. It is never acceptance evidence.
import {createHash} from "node:crypto";

export const STOP_RULE_VERSION = 1;
const SHA = /^[a-f0-9]{64}$/;
const IMAGE = /^sha256:[a-f0-9]{64}$/;
const MODES = new Set(["shadow", "enabled"]);
const sha = x => typeof x === "string" && SHA.test(x);
const plain = x => x !== null && typeof x === "object" && !Array.isArray(x);

// Validate and freeze a trusted protocol binding:
//   {image: "sha256:<64>", suites: {task: [check, ...]}, mode?: "shadow"|"enabled", arm?: "structured",
//    protocols?: [sha], kits?: {task: sha}}
function validSuite(checks) {
  return Array.isArray(checks) && checks.length > 0 && !checks.some(c => typeof c !== "string" || !c) &&
    new Set(checks).size === checks.length;
}

function suiteTable(suites) {
  if (!plain(suites) || !Object.keys(suites).length) throw new TypeError("suites must name at least one task");
  const table = new Map();
  for (const [task, checks] of Object.entries(suites)) {
    if (!validSuite(checks)) throw new TypeError("suite " + task + " needs unique check names");
    table.set(task, Object.freeze([...checks]));
  }
  return table;
}

export function createProtocol(spec) {
  if (!plain(spec)) throw new TypeError("protocol binding must be an object");
  const {image, suites, mode = "shadow", arm = "structured", protocols = [], kits = {}} = spec;
  if (typeof image !== "string" || !IMAGE.test(image)) throw new TypeError("verifier image must be sha256:<64 hex>");
  if (!MODES.has(mode)) throw new TypeError("mode must be shadow or enabled");
  if (typeof arm !== "string" || !arm) throw new TypeError("arm must be a non-empty string");
  const table = suiteTable(suites);
  if (!Array.isArray(protocols) || !protocols.every(sha)) throw new TypeError("protocols must be sha256 hex digests");
  if (!plain(kits) || !Object.values(kits).every(sha)) throw new TypeError("kits must map tasks to sha256 hex digests");
  return Object.freeze({
    version: STOP_RULE_VERSION, image, mode, arm, suites: table,
    protocols: Object.freeze(new Set(protocols)), kits: Object.freeze(new Map(Object.entries(kits))),
  });
}

export function protocolDigest(protocol) {
  const canonical = JSON.stringify({
    version: protocol.version, image: protocol.image, mode: protocol.mode, arm: protocol.arm,
    suites: [...protocol.suites.entries()].sort(([a], [b]) => a < b ? -1 : a > b ? 1 : 0),
    protocols: [...protocol.protocols].sort(),
    kits: [...protocol.kits.entries()].sort(([a], [b]) => a < b ? -1 : a > b ? 1 : 0),
  });
  return createHash("sha256").update(canonical).digest("hex");
}

const taskOf = b => b?.task ?? b?.fixture;

function boundTask(protocol, b) {
  const task = taskOf(b);
  if (typeof task !== "string" || !protocol.suites.has(task) || !sha(b.kit) || !sha(b.protocol)) return null;
  if (protocol.protocols.size && !protocol.protocols.has(b.protocol)) return null;
  if (protocol.kits.has(task) && protocol.kits.get(task) !== b.kit) return null;
  return task;
}

function receiptBoundTo(protocol, b, r, digest, task) {
  return sha(digest) && r?.digest === digest && r.mode === "public" && r.task === task &&
    r.kit_digest === b.kit && r.image === protocol.image;
}

function receiptChecksConsistent(r) {
  return typeof r.passed === "boolean" && Array.isArray(r.checks) && r.checks.length > 0 &&
    r.checks.every(x => typeof x?.passed === "boolean") && r.passed === r.checks.every(x => x.passed);
}

export function validPublicReceipt(protocol, b, r, digest) {
  const task = boundTask(protocol, b);
  if (!task) return false;
  const expected = protocol.suites.get(task);
  if (!receiptBoundTo(protocol, b, r, digest, task) || !receiptChecksConsistent(r)) return false;
  // Failed verifications can short-circuit before all public checks have run.
  return !r.passed || (r.feedback === "" && expected.length === r.checks.length &&
    expected.every((name, i) => name === r.checks[i].check));
}

// The identity of one complete, passing public check on a changed candidate, or null.
function boundToolTurn(protocol, b, session, message) {
  return Boolean(b?.trial) && b.arm === protocol.arm && Boolean(session) && sha(b.initial) &&
    Boolean(boundTask(protocol, b)) && message?.role === "assistant" && message.stopReason === "toolUse" &&
    Array.isArray(message.content);
}

function matchesPublicCall(c, log) {
  return c.name === "bash" && Boolean(c.id) && c.id === log?.id && c.arguments?.check === "public" &&
    Object.keys(c.arguments).length === 1 && log.name === "bash" && log.check === "public";
}

function cleanPublicRun(b, log) {
  return log.exit === 0 && !log.error && !log.denied && !log.malformed && log.changed === false &&
    log.before === log.after && log.after !== b.initial && Boolean(log.receipt?.passed);
}

export function publicKey(protocol, b, session, message, log) {
  if (!boundToolTurn(protocol, b, session, message)) return null;
  const calls = message.content.filter(x => x?.type === "toolCall");
  if (calls.length !== 1) return null;
  const [c] = calls;
  if (!matchesPublicCall(c, log) || !cleanPublicRun(b, log) ||
      !validPublicReceipt(protocol, b, log.receipt, log.after)) return null;
  return JSON.stringify([b.trial, session, b.protocol, taskOf(b), b.kit, log.receipt.image, log.after]);
}

// One observation per assistant turn. A turn with no qualifying call, including a read, a mixed tool batch or a
// failed check, breaks the streak. A reused tool-call id never counts twice.
export function createStopRule(protocol, b, session) {
  let previous = null, streak = 0, fired = 0;
  const consumed = new Set();
  return function observe(message, log) {
    const key = consumed.has(log?.id) ? null : publicKey(protocol, b, session, message, log);
    if (log?.id) consumed.add(log.id);
    streak = key === null ? 0 : key === previous ? streak + 1 : 1;
    previous = key;
    const triggered = streak === 2;
    if (triggered) fired += 1;
    return Object.freeze({
      eligible: key !== null, streak, triggered, mode: protocol.mode,
      terminate: triggered && protocol.mode === "enabled",
      digest: triggered ? log.after : null, id: triggered ? log.id : null, trigger_count: fired,
    });
  };
}

// Third identical failure on one revision stalls the session. Timings, tracebacks and remaining seconds are kept
// out of the failure identity. Any change to the candidate clears the history.
export function createStallGuard(limit = 3) {
  if (!Number.isSafeInteger(limit) || limit < 2) throw new TypeError("stall limit must be an integer >= 2");
  const failures = new Map();
  return function record(log, args) {
    if (log?.changed) failures.clear();
    const failed = log?.error || log?.malformed || log?.denied || (log?.receipt && !log.receipt.passed) ||
      (log?.exit !== undefined && log.exit !== 0);
    if (!failed) return Object.freeze({count: 0, warn: false, stall: false});
    const failure = log.receipt ? log.receipt.checks.filter(x => !x.passed).map(x => x.check) : (log.exit ?? log.error);
    const key = createHash("sha256").update(JSON.stringify([log.name, args ?? null, log.after, failure])).digest("hex");
    const count = (failures.get(key) ?? 0) + 1;
    failures.set(key, count);
    return Object.freeze({count, warn: count === limit - 1, stall: count >= limit});
  };
}

// Enabled-mode settlement after a trigger. Every condition must hold; otherwise the stop is refused and the host
// keeps (or cancels) the session through its ordinary path. Shadow mode never settles through this function.
export function settle(protocol, b, trigger, state) {
  const refuse = reason => Object.freeze({ok: false, reason});
  if (protocol.mode !== "enabled") return refuse("stop rule is in shadow mode");
  if (!trigger?.triggered || !sha(trigger.digest)) return refuse("no eligible trigger");
  if (!plain(state)) return refuse("missing settlement state");
  if (state.pendingDrained !== true) return refuse("pending operations were not drained");
  if (state.cancelled !== false) return refuse("session cancelled or aborted");
  if (!(typeof state.remainingMs === "number" && state.remainingMs > 0)) return refuse("deadline expired");
  if (state.queued !== false) return refuse("queued activity after trigger");
  if (state.resnapshot !== trigger.digest) return refuse("candidate changed after trigger");
  const r = state.recheck;
  if (!validPublicReceipt(protocol, b, r, state.resnapshot) || r.passed !== true)
    return refuse("controller recheck disagrees with trigger");
  return Object.freeze({ok: true, reason: "settled", digest: trigger.digest});
}
