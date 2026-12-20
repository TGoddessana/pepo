// Managed by pepo. Do not edit; changes may be overwritten.
// Ported from stablyai/orca @ 19f0a42 (src/main/opencode/status-hooks/plugin-source/status-plugin-module-source.ts), MIT License, Copyright (c) Stably AI.
// Changed for pepo: names, and the hook transport (a Unix socket instead of loopback HTTP).
// See THIRD_PARTY_NOTICES.md in the pepo repository.

// pepo transport: orca's plugins POST to a loopback HTTP listener. pepo's daemon listens on a
// Unix socket, so the one request a plugin makes becomes a hook.ingest call there (the call
// `pepo hook` makes, pepo/cli/hook.py). When no daemon is up the event waits in the hook spool,
// which the next daemon applies in order.
async function pepoHookFetch(url, init) {
  const answer = (ok) => ({ ok, status: ok ? 200 : 503, headers: { get: () => null } });
  try {
    const source = String(url).split("/hook/")[1] || "";
    const body = JSON.parse((init && init.body) || "{}");
    const event = Object.assign({}, body.payload || {});
    for (const key of ["opencodeMajor", "opencodeTui", "opencodeSharedServer"]) {
      if (body[key] !== undefined) event[key] = body[key];
    }
    const net = await import("node:net");
    const os = await import("node:os");
    const path = await import("node:path");
    const fs = await import("node:fs");
    const home = process.env.PEPO_HOME || path.join(os.homedir(), ".pepo");
    const socketPath = process.env.PEPO_SOCKET || path.join(home, "run", "pepo.sock");
    const hello = { client: "hook" };
    if (process.env.PEPO_CALLER) {
      hello.caller = process.env.PEPO_CALLER;
      hello.token = process.env.PEPO_CALLER_TOKEN;
    }
    const params = { source, event };
    if (process.env.PEPO_TERMINAL_ID) params.terminal_id = process.env.PEPO_TERMINAL_ID;
    if (process.env.PEPO_AGENT_SESSION_ID) params.agent_session_id = process.env.PEPO_AGENT_SESSION_ID;
    const spool = () => {
      // pepo/cli/hook.py _spool: $PEPO_HOME/run/hook-spool/<time>-<pid>.json, at most 2000 files
      try {
        const dir = path.join(home, "run", "hook-spool");
        fs.mkdirSync(dir, { recursive: true, mode: 0o700 });
        if (fs.readdirSync(dir).length >= 2000) return false;
        const name = String(BigInt(Date.now()) * 1000000n + BigInt(Math.floor(Math.random() * 1000000))).padStart(20, "0") + "-" + process.pid;
        const tmp = path.join(dir, name + ".tmp");
        fs.writeFileSync(tmp, JSON.stringify({ caller: hello.caller, token: hello.token, params }), { mode: 0o600 });
        fs.renameSync(tmp, path.join(dir, name + ".json"));
        return true;
      } catch {
        return false;
      }
    };
    return await new Promise((resolve) => {
      let buffer = "";
      let settled = false;
      const sock = net.createConnection(socketPath);
      const finish = (ok) => {
        if (settled) return;
        settled = true;
        try { sock.destroy(); } catch {}
        resolve(answer(ok));
      };
      if (init && init.signal && typeof init.signal.addEventListener === "function") {
        init.signal.addEventListener("abort", () => finish(false));
      }
      sock.on("connect", () => {
        sock.write(
          JSON.stringify({ jsonrpc: "2.0", id: 1, method: "system.hello", params: hello }) + "\n" +
          JSON.stringify({ jsonrpc: "2.0", id: 2, method: "hook.ingest", params }) + "\n"
        );
      });
      sock.on("data", (chunk) => {
        buffer += String(chunk);
        let index;
        while ((index = buffer.indexOf("\n")) >= 0) {
          const line = buffer.slice(0, index);
          buffer = buffer.slice(index + 1);
          try {
            const message = JSON.parse(line);
            if (message.id === 2) finish(!message.error);
            else if (message.error) finish(false);
          } catch {}
        }
      });
      sock.on("error", (error) => {
        const code = error && error.code;
        finish((code === "ENOENT" || code === "ECONNREFUSED") && spool());
      });
      sock.on("close", () => finish(false));
    });
  } catch {
    return answer(false);
  }
}

// Warn once per plugin process; pepo's own warning guards live in a different process.
let warnedBadEndpoint = false;

// Stat before parsing each post: streaming parts are frequent, endpoint rewrites are rare.
let cachedEndpointKey = "";
let cachedEndpointValues = null;

function readEndpointFile() {
  const path = process.env.PEPO_AGENT_HOOK_ENDPOINT;
  if (!path) return null;
  try {
    const fs = require("fs");
    try {
      const stat = fs.statSync(path);
      // Include inode so atomic rewrites invalidate even with coarse mtime and unchanged size.
      const cacheKey = stat.mtimeMs + ":" + stat.size + ":" + stat.ino;
      if (cacheKey === cachedEndpointKey && cachedEndpointValues) {
        return cachedEndpointValues;
      }
      const contents = fs.readFileSync(path, "utf8");
      const out = {};
      for (const line of contents.split(/\r?\n/)) {
        // Accept Windows set prefixes and CR endings alongside Unix endpoint files.
        const m = line.match(/^(?:set\s+)?([A-Z0-9_]+)=(.*)$/);
        if (m) out[m[1]] = m[2].replace(/\r$/, "");
      }
      cachedEndpointKey = cacheKey;
      cachedEndpointValues = out;
      return out;
    } catch (ioErr) {
      // Invalidate on read/stat failure so transient errors cannot pin stale coordinates.
      cachedEndpointKey = "";
      cachedEndpointValues = null;
      throw ioErr;
    }
  } catch (err) {
    // Warn on malformed/unreadable files; absence is normal before installation.
    if (err && err.code !== "ENOENT" && !warnedBadEndpoint) {
      warnedBadEndpoint = true;
      console.warn("[pepo-hook] failed to parse endpoint file:", err.message);
    }
    return null;
  }
}

function resolveHookCoords() {
  // pepo: the daemon's socket never moves while a terminal lives, so there is no endpoint file to
  // re-read. Outside a pepo terminal there is nothing to report to.
  const inside = Boolean(process.env.PEPO_TERMINAL_ID || process.env.PEPO_AGENT_SESSION_ID);
  return { port: inside ? "pepo" : "", token: inside ? "pepo" : "", env: "", version: "1", openCodeTui: "1" };
}

function hookEndpointKey() {
  const coords = resolveHookCoords();
  return [coords.port || "", coords.token || "", coords.env, coords.version].join("\u0000");
}

function getStatusType(event) {
  return event?.properties?.status?.type ?? event?.status?.type ?? null;
}

const HOOK_POST_TIMEOUT_MS = 2000;
const SESSION_LOOKUP_TIMEOUT_MS = 2000;
const MAX_SESSION_ANCESTRY_DEPTH = 32;
const STATUS_RETRY_BASE_MS = 500;
const STATUS_RETRY_MAX_MS = 30000;
let desiredStatus = "idle";
let desiredHookEventName = "SessionIdle";
let desiredStatusKey = "idle:";
let desiredStatusProperties = {};
let desiredFactoryID = null;
let deliveredStatusKey = "idle:";
let deliveredEndpointKey = "";
let statusDeliveryDirty = false;
let statusRevision = 0;
let statusRetryAttempt = 0;
let statusRetryTimer = null;
let lifecycleQueue = Promise.resolve();
let busyRecoveryQueued = false;
let busyRecoveryUsed = false;
let busyRecoveryEndpointKey = "";
let stateArrivalRevision = 0;
let reportingOpenCodeMajor = 0;
let reportingOpenCodeTui = false;
// Module ownership aggregates concurrent root sessions and directory-scoped factories in one pane.
let nextFactoryID = 0;
const activeFactoryIDs = new Set();
const disposingFactoryIDs = new Set();
const busyRootOwnerBySessionID = new Map();
// Only matching provisional Idle may retire fail-open Busy without SDK ancestry.
const provisionalBusyByKey = new Map();
// Background children outlive root turns; retain Busy until exact child Idle/factory disposal.
const busyChildRootByKey = new Map();
const pendingAttentionByKey = new Map();
const rootSessionById = new Map();
const rootSessionLookupById = new Map();

// Full accumulated replies per delta cause quadratic traffic; cap and coalesce assistant previews.
const MESSAGE_PART_THROTTLE_MS = 250;
const MESSAGE_PART_MAX_CHARS = 4000;
let pendingAssistantPart = null;
let assistantPartFlushTimer = null;
let messagePartPostInFlight = null;
let deliveredMessagePartFactoryID = null;
let lastAssistantPartPostAt = 0;

function isOpenCodeCommandProcess(command) {
  // Compiled binaries put their embedded entry-script path at argv[1].
  const args = process.argv.slice(1);
  if (args.length > 0 && /[\\/]/.test(args[0])) args.shift();
  for (let index = 0; index < args.length; index += 1) {
    if (args[index] === "--") return false;
    if (!args[index].startsWith("-")) return args[index] === command;
    if (args[index] === "--log-level") index += 1;
  }
  return false;
}
function isOpenCodeRunProcess() {
  return isOpenCodeCommandProcess("run");
}

function capMessagePartText(text) {
  return text.length > MESSAGE_PART_MAX_CHARS ? text.slice(0, MESSAGE_PART_MAX_CHARS) : text;
}

async function postMessagePart(properties, factoryID) {
  while (messagePartPostInFlight) await messagePartPostInFlight;
  const delivery = post("MessagePart", properties);
  messagePartPostInFlight = delivery;
  try {
    const delivered = await delivery;
    if (delivered) deliveredMessagePartFactoryID = factoryID;
  } finally {
    if (messagePartPostInFlight === delivery) messagePartPostInFlight = null;
  }
}

async function flushPendingAssistantPart(force = false) {
  if (assistantPartFlushTimer) {
    clearTimeout(assistantPartFlushTimer);
    assistantPartFlushTimer = null;
  }
  // Keep one preview in flight; later status transitions must wait while snapshots coalesce.
  while (messagePartPostInFlight) await messagePartPostInFlight;
  const pending = pendingAssistantPart;
  pendingAssistantPart = null;
  if (!pending) return;
  if (
    !activeFactoryIDs.has(pending.factoryID) ||
    disposingFactoryIDs.has(pending.factoryID)
  ) return;
  if (!force && pending.authorityRevision !== stateArrivalRevision) return;
  lastAssistantPartPostAt = Date.now();
  await postMessagePart({
    role: pending.role,
    text: capMessagePartText(pending.text),
    messageID: pending.messageID,
    sessionID: pending.sessionID,
  }, pending.factoryID);
}

function queueAssistantPart(part) {
  // Each event carries full accumulated text; retain only the latest snapshot.
  pendingAssistantPart = part;
  const sinceLastPost = Date.now() - lastAssistantPartPostAt;
  if (sinceLastPost >= MESSAGE_PART_THROTTLE_MS) {
    void flushPendingAssistantPart();
    return;
  }
  if (!assistantPartFlushTimer) {
    assistantPartFlushTimer = setTimeout(() => {
      void flushPendingAssistantPart();
    }, MESSAGE_PART_THROTTLE_MS - sinceLastPost);
    if (assistantPartFlushTimer.unref) assistantPartFlushTimer.unref();
  }
}

// Part events omit role; cache bounded message.updated roles to distinguish prompts from replies.
const messageRoleById = new Map();
function rememberMessageRole(messageID, role) {
  if (!messageID || !role) return;
  if (messageRoleById.size >= 128) {
    const first = messageRoleById.keys().next().value;
    if (first !== undefined) messageRoleById.delete(first);
  }
  messageRoleById.set(messageID, role);
}

// Resolve ancestry to roll descendant attention up without granting child completion/preview authority.
async function resolveRootSessionID(client, sessionID) {
  if (!sessionID) return null;
  if (rootSessionById.has(sessionID)) return rootSessionById.get(sessionID);
  if (!client?.session?.get && !client?.session?.list) return null;
  if (rootSessionLookupById.has(sessionID)) return rootSessionLookupById.get(sessionID);
  const lookup = lookupRootSessionID(client, sessionID);
  rootSessionLookupById.set(sessionID, lookup);
  try {
    return await lookup;
  } finally {
    if (rootSessionLookupById.get(sessionID) === lookup) {
      rootSessionLookupById.delete(sessionID);
    }
  }
}

async function isChildSession(client, sessionID) {
  const rootSessionID = await resolveRootSessionID(client, sessionID);
  return rootSessionID === null ? null : rootSessionID !== sessionID;
}

function rememberSessionRoot(sessionID, rootSessionID) {
  if (rootSessionById.size >= 128 && !rootSessionById.has(sessionID)) {
    const first = rootSessionById.keys().next().value;
    if (first !== undefined) rootSessionById.delete(first);
  }
  rootSessionById.set(sessionID, rootSessionID);
}

async function lookupRootSessionID(client, sessionID) {
  const controller = new AbortController();
  let timeout;
  const deadline = new Promise((_, reject) => {
    timeout = setTimeout(() => {
      controller.abort();
      reject(new Error("session lookup timed out"));
    }, SESSION_LOOKUP_TIMEOUT_MS);
    if (timeout.unref) timeout.unref();
  });
  try {
    const rootSessionID = await Promise.race([
      walkSessionParents(client, sessionID, controller.signal),
      deadline,
    ]);
    return rootSessionID;
  } catch {
    return null;
  } finally {
    clearTimeout(timeout);
  }
}

async function walkSessionParents(client, sessionID, signal) {
  const lineage = [];
  let currentSessionID = sessionID;
  // Bound total ancestry traversal so deep/malformed chains cannot monopolize lifecycle delivery.
  while (lineage.length < MAX_SESSION_ANCESTRY_DEPTH) {
    const cachedRoot = rootSessionById.get(currentSessionID);
    if (cachedRoot) {
      for (const id of lineage) rememberSessionRoot(id, cachedRoot);
      return cachedRoot;
    }
    if (lineage.includes(currentSessionID)) return null;
    lineage.push(currentSessionID);
    const sessions = await lookupSessionList(client, currentSessionID, signal);
    const list = Array.isArray(sessions?.data) ? sessions.data : [];
    const session = list.find((entry) => entry?.id === currentSessionID);
    if (!session) return null;
    if (!session.parentID) {
      for (const id of lineage) rememberSessionRoot(id, currentSessionID);
      return currentSessionID;
    }
    currentSessionID = session.parentID;
  }
  return null;
}

async function lookupSessionList(client, sessionID, signal) {
  // Point lookup finds unlisted older children; support current two-argument and legacy SDK calls.
  if (client?.session?.get) {
    const calls = client.session.get.length >= 2
      ? [
          [{ sessionID }, { signal }],
          [{ path: { id: sessionID }, signal }],
        ]
      : [[{ path: { id: sessionID }, signal }]];
    for (const args of calls) {
      try {
        const result = await client.session.get(...args);
        if (result?.data?.id === sessionID) return { data: [result.data] };
      } catch {
        if (signal.aborted) throw new Error("session lookup aborted");
        // Try another SDK generation, then list fallback.
      }
    }
  }
  if (!client?.session?.list) return { data: [] };
  if (client.session.list.length >= 2) {
    return client.session.list({}, { signal });
  }
  return client.session.list({ signal });
}

async function post(hookEventName, extraProperties) {
  // Refresh endpoint coordinates per post after pepo restarts; per-PTY identity stays in process.env.
  const coords = resolveHookCoords();
  const paneKey = process.env.PEPO_TERMINAL_ID;
  if (!coords.port || !coords.token || !paneKey) return false;
  const tmuxMatch = /^(.*),[0-9]+,[0-9]+$/.exec(process.env.TMUX || "");
  const tmuxPane = process.env.TMUX_PANE;
  if (reportingOpenCodeTui && coords.openCodeTui !== "1") return false;
  const url = `http://127.0.0.1:${coords.port}/hook/mimo-code`;
  const body = JSON.stringify({
    paneKey,
    ...(tmuxMatch && /^%[0-9]+$/.test(tmuxPane || "") ? { tmux: { socket: tmuxMatch[1], pane: tmuxPane } } : {}),
    launchToken: process.env.PEPO_AGENT_SESSION_ID || "",
    tabId: process.env.PEPO_TAB_ID || "",
    worktreeId: process.env.PEPO_WORKTREE_ID || "",
    env: coords.env,
    version: coords.version,
    ...(reportingOpenCodeMajor ? { opencodeMajor: reportingOpenCodeMajor } : {}),
    ...(reportingOpenCodeTui ? { opencodeTui: 1 } : {}),
    ...(reportingOpenCodeMajor < 2 && isOpenCodeCommandProcess("serve") && coords.openCodeTui === "1" ? { opencodeSharedServer: 1 } : {}),
    payload: { hook_event_name: hookEventName, ...(extraProperties || {}) },
  });
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), HOOK_POST_TIMEOUT_MS);
  if (timeout.unref) timeout.unref();
  try {
    const response = await pepoHookFetch(url, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-pepo-Agent-Hook-Token": coords.token,
      },
      body,
      signal: controller.signal,
    });
    return response.ok;
  } catch {
    // pepo/loopback failures must never fail the agent run.
    return false;
  } finally {
    clearTimeout(timeout);
  }
}

function enqueueLifecycle(task) {
  // OpenCode does not await hook promises; serialize lookups/posts to preserve event order.
  const run = lifecycleQueue.then(async () => {
    try {
      await task();
    } catch {
      // Hook delivery must never reject into OpenCode.
    }
  });
  lifecycleQueue = run;
  return run;
}

function clearStatusRetry() {
  if (statusRetryTimer) clearTimeout(statusRetryTimer);
  statusRetryTimer = null;
}

function scheduleStatusRetry(revision) {
  if (
    statusRetryTimer ||
    revision !== statusRevision ||
    !statusDeliveryDirty ||
    !activeFactoryIDs.has(desiredFactoryID)
  ) return;
  const delay = Math.min(
    STATUS_RETRY_BASE_MS * Math.pow(2, Math.min(statusRetryAttempt, 6)),
    STATUS_RETRY_MAX_MS
  );
  statusRetryAttempt = Math.min(statusRetryAttempt + 1, 7);
  statusRetryTimer = setTimeout(() => {
    statusRetryTimer = null;
    void enqueueLifecycle(async () => {
      if (
        revision !== statusRevision ||
        !statusDeliveryDirty ||
        !activeFactoryIDs.has(desiredFactoryID)
      ) return;
      await publishDesiredStatus(revision);
    });
  }, delay);
  if (statusRetryTimer.unref) statusRetryTimer.unref();
}

async function publishDesiredStatus(revision) {
  if (revision !== statusRevision) return;
  if (!activeFactoryIDs.has(desiredFactoryID)) return;
  const endpointKey = hookEndpointKey();
  if (
    !statusDeliveryDirty &&
    deliveredStatusKey === desiredStatusKey &&
    deliveredEndpointKey === endpointKey &&
    deliveredMessagePartFactoryID === null
  ) return;
  const delivered = await post(desiredHookEventName, desiredStatusProperties);
  if (revision !== statusRevision) return;
  if (!delivered) {
    statusDeliveryDirty = true;
    scheduleStatusRetry(revision);
    return;
  }
  clearStatusRetry();
  statusRetryAttempt = 0;
  deliveredStatusKey = desiredStatusKey;
  deliveredEndpointKey = endpointKey;
  deliveredMessagePartFactoryID = null;
  statusDeliveryDirty = false;
}

async function setDeliveryTarget(
  next,
  nextKey,
  hookEventName,
  extraProperties,
  factoryID
) {
  const endpointChanged = deliveredEndpointKey !== hookEndpointKey();
  if (
    nextKey === desiredStatusKey &&
    nextKey === deliveredStatusKey &&
    desiredFactoryID === factoryID &&
    !statusDeliveryDirty &&
    !endpointChanged &&
    deliveredMessagePartFactoryID === null
  ) return;
  const targetChanged = nextKey !== desiredStatusKey || desiredFactoryID !== factoryID;
  clearStatusRetry();
  if (targetChanged) {
    statusRetryAttempt = 0;
    busyRecoveryUsed = false;
    busyRecoveryEndpointKey = "";
  }
  desiredStatus = next;
  desiredHookEventName = hookEventName;
  desiredStatusKey = nextKey;
  desiredStatusProperties = extraProperties || {};
  desiredFactoryID = factoryID;
  statusDeliveryDirty =
    statusDeliveryDirty ||
    deliveredMessagePartFactoryID !== null ||
    deliveredStatusKey !== nextKey ||
    endpointChanged;
  const revision = ++statusRevision;
  await publishDesiredStatus(revision);
}

async function setStatus(next, extraProperties, factoryID) {
  const nextKey = next + ":" + (extraProperties?.sessionID || "");
  const hookEventName = next === "busy" ? "SessionBusy" : "SessionIdle";
  await setDeliveryTarget(next, nextKey, hookEventName, extraProperties, factoryID);
}

async function setAttention(hookEventName, properties, factoryID, sourceSessionID) {
  const requestID = properties?.id || properties?.sessionID || "";
  const requestKey = attentionKey(factoryID, hookEventName, requestID, sourceSessionID);
  await flushPendingAssistantPart(true);
  await setDeliveryTarget(
    "waiting",
    "waiting:" + requestKey,
    hookEventName,
    properties,
    factoryID
  );
}

function recoverBusyFromDelta(client, sessionID, factoryID) {
  if (busyRecoveryQueued) return lifecycleQueue;
  if (
    busyRecoveryUsed &&
    busyRecoveryEndpointKey === hookEndpointKey()
  ) return lifecycleQueue;
  busyRecoveryQueued = true;
  return enqueueLifecycle(async () => {
    try {
      if (!activeFactoryIDs.has(factoryID)) return;
      if (sessionID && (await isChildSession(client, sessionID)) === true) return;
      if (!activeFactoryIDs.has(factoryID)) return;
      const endpointKey = hookEndpointKey();
      const endpointChanged = deliveredEndpointKey !== endpointKey;
      if (desiredStatus !== "busy" || (!statusDeliveryDirty && !endpointChanged)) return;
      if (busyRecoveryUsed && !endpointChanged) return;
      busyRecoveryUsed = true;
      busyRecoveryEndpointKey = endpointKey;
      clearStatusRetry();
      statusDeliveryDirty = true;
      const revision = ++statusRevision;
      await publishDesiredStatus(revision);
    } finally {
      busyRecoveryQueued = false;
    }
  });
}

function currentAttention() {
  let latestQuestion = null;
  for (const attention of pendingAttentionByKey.values()) {
    if (attention.hookEventName === "PermissionRequest") return attention;
    latestQuestion = attention;
  }
  return latestQuestion;
}

function attentionKey(factoryID, hookEventName, requestID, sourceSessionID) {
  // Session/factory-scoped tuples prevent reused request IDs from hiding another owner's blocker.
  return JSON.stringify([factoryID, hookEventName, requestID, sourceSessionID || ""]);
}

function clearAttentionForSession(sessionID, factoryID) {
  let rootSessionID = null;
  for (const [key, attention] of pendingAttentionByKey) {
    if (attention.sourceSessionID === sessionID && attention.factoryID === factoryID) {
      pendingAttentionByKey.delete(key);
      rootSessionID = attention.properties?.sessionID || sessionID;
    }
  }
  return rootSessionID;
}

// Root turn-end must retire rolled-up child blockers; root Busy alone must not clear them.
function clearAttentionForTurnEnd(sessionID, factoryID) {
  let rootSessionID = null;
  for (const [key, attention] of pendingAttentionByKey) {
    const ownsAttention =
      attention.sourceSessionID === sessionID ||
      attention.properties?.sessionID === sessionID;
    if (ownsAttention && attention.factoryID === factoryID) {
      pendingAttentionByKey.delete(key);
      rootSessionID = attention.properties?.sessionID || sessionID;
    }
  }
  return rootSessionID;
}

function clearQuestionForToolPart(part, sessionID, factoryID) {
  if (
    part?.type !== "tool" ||
    part.tool !== "question" ||
    (part.state?.status !== "completed" && part.state?.status !== "error")
  ) return null;
  let rootSessionID = null;
  for (const [key, attention] of pendingAttentionByKey) {
    const tool = attention.properties?.tool;
    if (
      attention.hookEventName === "AskUserQuestion" &&
      attention.sourceSessionID === sessionID &&
      attention.factoryID === factoryID &&
      tool?.messageID === part.messageID &&
      tool?.callID === part.callID
    ) {
      pendingAttentionByKey.delete(key);
      rootSessionID = attention.properties?.sessionID || sessionID;
    }
  }
  return rootSessionID;
}

function clearAttentionForResolution(event, sessionID, factoryID) {
  const hookEventName =
    event.type === "permission.replied" ? "PermissionRequest" : "AskUserQuestion";
  const requestID = event.properties?.requestID || "";
  const key = attentionKey(factoryID, hookEventName, requestID, sessionID);
  const attention = pendingAttentionByKey.get(key);
  if (!attention || attention.sourceSessionID !== sessionID) return null;
  pendingAttentionByKey.delete(key);
  return attention.properties?.sessionID || sessionID;
}

function provisionalBusyKey(factoryID, sessionID) {
  return JSON.stringify([factoryID, sessionID || ""]);
}

function rememberProvisionalBusy(sessionID, factoryID) {
  const key = provisionalBusyKey(factoryID, sessionID);
  // Live ownership cannot be LRU-evicted; only exact Idle or factory disposal retires it.
  provisionalBusyByKey.delete(key);
  provisionalBusyByKey.set(key, { sessionID, factoryID });
}

function clearProvisionalBusy(sessionID, factoryID) {
  return provisionalBusyByKey.delete(provisionalBusyKey(factoryID, sessionID));
}

function busyChildKey(factoryID, sessionID) {
  return JSON.stringify([factoryID, sessionID || ""]);
}

function rememberBusyChild(sessionID, rootSessionID, factoryID) {
  const key = busyChildKey(factoryID, sessionID);
  // Repeated child Busy does not change pane activity.
  if (busyChildRootByKey.get(key)?.sessionID === rootSessionID) return false;
  busyChildRootByKey.delete(key);
  busyChildRootByKey.set(key, { sessionID: rootSessionID, factoryID });
  return true;
}

function clearBusyChild(sessionID, factoryID) {
  return busyChildRootByKey.delete(busyChildKey(factoryID, sessionID));
}

function clearKnownBusyRoot(sessionID, factoryID) {
  if (busyRootOwnerBySessionID.get(sessionID) !== factoryID) return false;
  busyRootOwnerBySessionID.delete(sessionID);
  return true;
}

function latestBusyOwner() {
  let latest = null;
  // Attribute child work to its root, below directly busy roots that should label the pane.
  for (const busyChild of busyChildRootByKey.values()) {
    latest = busyChild;
  }
  for (const [sessionID, factoryID] of busyRootOwnerBySessionID) {
    latest = { sessionID, factoryID };
  }
  for (const provisional of provisionalBusyByKey.values()) {
    latest = provisional;
  }
  return latest;
}

async function publishAggregateStatus(fallbackFactoryID, preferredSessionID) {
  const attention = currentAttention();
  if (attention) {
    await setAttention(
      attention.hookEventName,
      attention.properties,
      attention.factoryID,
      attention.sourceSessionID
    );
    return;
  }
  const busyOwner = latestBusyOwner();
  if (busyOwner) {
    await setStatus("busy", { sessionID: busyOwner.sessionID }, busyOwner.factoryID);
    return;
  }
  await setStatus("idle", { sessionID: preferredSessionID }, fallbackFactoryID);
}

async function publishOwnershipChange(fallbackFactoryID, preferredSessionID) {
  stateArrivalRevision += 1;
  // Exact retirement remains authoritative without ancestry; drain old previews before replacing status.
  await flushPendingAssistantPart(true);
  await publishAggregateStatus(fallbackFactoryID, preferredSessionID);
}

async function handleLifecycleEvent(client, event, factoryID) {
  const sessionID = event.properties?.sessionID;
  const statusType = getStatusType(event);
  const isResolutionEvent =
    event.type === "permission.replied" ||
    event.type === "question.replied" ||
    event.type === "question.rejected";
  if (isResolutionEvent) {
    // Stored owners let replies clear blockers without waiting for SDK lookup.
    const rootSessionID = clearAttentionForResolution(event, sessionID, factoryID);
    if (rootSessionID) await publishOwnershipChange(factoryID, rootSessionID);
    return;
  }
  const isAttentionEvent =
    event.type === "permission.asked" ||
    event.type === "question.asked";
  // Without a session ID, attention cannot be retired by a matching reply/Idle.
  if (isAttentionEvent && !sessionID) return;
  const canFailOpen =
    statusType === "busy" || statusType === "retry" || isAttentionEvent;
  const rootSessionID = sessionID ? await resolveRootSessionID(client, sessionID) : null;
  const childState = rootSessionID === null ? null : rootSessionID !== sessionID;
  const isIdleEvent = event.type === "session.idle" || statusType === "idle";
  const resolvedProvisionalBusy =
    childState === false || (childState === true && isIdleEvent)
      ? clearProvisionalBusy(sessionID, factoryID)
      : false;
  if (resolvedProvisionalBusy && childState === false) {
    busyRootOwnerBySessionID.delete(sessionID);
    busyRootOwnerBySessionID.set(sessionID, factoryID);
  }
  // Roll child blockers up to the pane while ignoring non-authoritative child lifecycle events.
  if (childState === true && !isAttentionEvent) {
    let attentionRootSessionID = null;
    let childBusyChanged = false;
    if (isIdleEvent) {
      attentionRootSessionID = clearAttentionForSession(sessionID, factoryID);
      childBusyChanged = clearBusyChild(sessionID, factoryID);
    } else if (statusType === "busy" || statusType === "retry") {
      childBusyChanged = rememberBusyChild(sessionID, rootSessionID, factoryID);
    }
    if (resolvedProvisionalBusy || attentionRootSessionID || childBusyChanged) {
      await publishOwnershipChange(factoryID, attentionRootSessionID || rootSessionID);
    }
    return;
  }
  if (childState === null && !canFailOpen) {
    if (isIdleEvent) {
      // Stored ownership permits exact retirement during SDK outages without trusting unknown Idle.
      const attentionRootSessionID = clearAttentionForSession(sessionID, factoryID);
      const clearedProvisionalBusy = clearProvisionalBusy(sessionID, factoryID);
      const clearedKnownBusyRoot = clearKnownBusyRoot(sessionID, factoryID);
      // Retire exact child activity during SDK outages so Busy cannot remain pinned.
      const clearedBusyChild = clearBusyChild(sessionID, factoryID);
      if (
        attentionRootSessionID ||
        clearedProvisionalBusy ||
        clearedKnownBusyRoot ||
        clearedBusyChild
      ) {
        await publishOwnershipChange(factoryID, attentionRootSessionID || sessionID);
      }
    }
    return;
  }
  if (childState === null && (statusType === "busy" || statusType === "retry")) {
    // Keep unresolved Busy ownership provisional until matching Idle/disposal; blockers outrank it.
    clearAttentionForSession(sessionID, factoryID);
    rememberProvisionalBusy(sessionID, factoryID);
    await publishAggregateStatus(factoryID, sessionID);
    return;
  }
  if (event.type === "permission.asked" || event.type === "question.asked") {
    stateArrivalRevision += 1;
    // Queue attention with lifecycle delivery so delayed Busy cannot overwrite newer blockers.
    const hookEventName =
      event.type === "permission.asked" ? "PermissionRequest" : "AskUserQuestion";
    // Display on the root while retaining child ownership for exact cleanup.
    const properties = { ...(event.properties || {}), sessionID: rootSessionID || sessionID };
    const requestID = properties.id || sessionID || "";
    const key = attentionKey(factoryID, hookEventName, requestID, sessionID);
    // Unresolved blockers are live authority; retire explicitly, never by cache eviction.
    pendingAttentionByKey.set(key, {
      hookEventName,
      properties,
      factoryID,
      sourceSessionID: sessionID,
    });
    await publishAggregateStatus(factoryID, rootSessionID || sessionID);
    return;
  }
  if (isIdleEvent) {
    stateArrivalRevision += 1;
    const idleKey = "idle:" + (sessionID || "");
    // Deprecated idle follows canonical idle; preserve failed-post backoff.
    if (
      event.type === "session.idle" &&
      desiredStatusKey === idleKey &&
      statusDeliveryDirty &&
      statusRetryTimer
    ) return;
    // Flush final reply previews before Idle so Done includes the completed text.
    await flushPendingAssistantPart(true);
    clearAttentionForTurnEnd(sessionID, factoryID);
    if (busyRootOwnerBySessionID.get(sessionID) === factoryID) {
      busyRootOwnerBySessionID.delete(sessionID);
    }
    await publishAggregateStatus(factoryID, sessionID);
    return;
  }
  // Recoverable compaction errors can continue; canonical session.status decides completion.
  if (event.type === "session.error") return;
  if (statusType === "busy" || statusType === "retry") {
    clearAttentionForSession(sessionID, factoryID);
    busyRootOwnerBySessionID.delete(sessionID);
    busyRootOwnerBySessionID.set(sessionID, factoryID);
    await publishAggregateStatus(factoryID, sessionID);
  }
}

// OpenCode may call the factory without context; destructuring would crash startup.
export const PepoOpenCodeStatusPlugin = async (_ctx) => {
  if (process.env.PEPO_OPENCODE_AGENT && process.env.PEPO_OPENCODE_AGENT !== 'opencode') return {};
  const client = _ctx?.client;
  const sessionsOutliveDispose = _ctx?.sessionsOutliveDispose === true;
  const factoryID = ++nextFactoryID;
  activeFactoryIDs.add(factoryID);
  let disposed = false;
  return {
  event: async ({ event }) => {
    if (disposed || !event?.type) return;
    const authorityRevision = stateArrivalRevision;
    const statusType = getStatusType(event);

    // Cache roles before awaiting lineage: back-to-back part events otherwise see no role.
    if (event.type === "message.updated") {
      const info = event.properties && event.properties.info;
      rememberMessageRole(info && info.id, info && info.role);
    }

    const sessionID = event.properties?.sessionID;
    const updatedPart = event.properties?.part;
    if (
      event.type === "message.part.updated" &&
      updatedPart?.type === "tool" &&
      updatedPart.tool === "question" &&
      (updatedPart.state?.status === "completed" || updatedPart.state?.status === "error")
    ) {
      await enqueueLifecycle(async () => {
        if (disposed) return;
        // Stored ownership retires child questions even when ancestry lookup is unavailable.
        const rootSessionID = clearQuestionForToolPart(updatedPart, sessionID, factoryID);
        if (!rootSessionID) return;
        await publishOwnershipChange(factoryID, rootSessionID);
      });
      return;
    }

    if (
      event.type === "session.status" ||
      event.type === "session.idle" ||
      event.type === "session.error" ||
      event.type === "permission.asked" ||
      event.type === "question.asked" ||
      event.type === "permission.replied" ||
      event.type === "question.replied" ||
      event.type === "question.rejected"
    ) {
      await enqueueLifecycle(() =>
        disposed ? undefined : handleLifecycleEvent(client, event, factoryID)
      );
      return;
    }

    if (event.type === "message.part.delta") {
      const properties = event.properties || {};
      if (
        properties.field === "text" &&
        typeof properties.delta === "string" &&
        properties.delta.length > 0
      ) {
        await recoverBusyFromDelta(client, sessionID, factoryID);
      }
      return;
    }

    if (sessionID && (await isChildSession(client, sessionID)) !== false) {
      return;
    }
    if (disposed) return;
    if (authorityRevision !== stateArrivalRevision) return;
    if (desiredStatus === "waiting") return;

    if (event.type === "message.updated") {
      return;
    }

    if (event.type === "message.part.updated") {
      // Unknown roles can mislabel user prompts as replies; skip until message.updated seeds the cache.
      const part = event.properties && event.properties.part;
      if (!part || part.type !== "text" || !part.text) return;
      // OpenCode hides synthetic background-task text; it must not replace human/assistant previews.
      if (part.synthetic === true) return;
      const role = messageRoleById.get(part.messageID);
      if (!role) return;
      if (role === "user") {
        // User prompts are single events; post immediately without consuming the assistant throttle slot.
        await postMessagePart(
          { role, text: capMessagePartText(part.text), messageID: part.messageID, sessionID },
          factoryID
        );
        return;
      }
      queueAssistantPart({
        role,
        text: part.text,
        messageID: part.messageID,
        sessionID,
        authorityRevision,
        factoryID,
      });
      return;
    }

  },
  dispose: async () => {
    if (disposed) return;
    disposed = true;
    disposingFactoryIDs.add(factoryID);
    await enqueueLifecycle(async () => {
      // Drain old previews before disposal so late Working updates cannot overwrite its verdict.
      while (messagePartPostInFlight) await messagePartPostInFlight;
      for (const [sessionID, ownerID] of busyRootOwnerBySessionID) {
        if (ownerID === factoryID) busyRootOwnerBySessionID.delete(sessionID);
      }
      for (const [key, provisional] of provisionalBusyByKey) {
        if (provisional.factoryID === factoryID) provisionalBusyByKey.delete(key);
      }
      for (const [key, busyChild] of busyChildRootByKey) {
        if (busyChild.factoryID === factoryID) busyChildRootByKey.delete(key);
      }
      for (const [key, attention] of pendingAttentionByKey) {
        if (attention.factoryID === factoryID) pendingAttentionByKey.delete(key);
      }
      if (pendingAssistantPart?.factoryID === factoryID) {
        if (assistantPartFlushTimer) clearTimeout(assistantPartFlushTimer);
        assistantPartFlushTimer = null;
        pendingAssistantPart = null;
      }
      const ownsDeliveredMessagePart = deliveredMessagePartFactoryID === factoryID;
      // OpenCode 1 teardown cancels all runs; OpenCode 2 hot reloads preserve runs and publish no Idle.
      if (sessionsOutliveDispose) {
        if (desiredFactoryID === factoryID) {
          clearStatusRetry();
          statusRevision += 1;
        }
      } else if (desiredFactoryID === factoryID || ownsDeliveredMessagePart) {
        clearStatusRetry();
        statusRevision += 1;
        // Reassert status after MessagePart may have changed the listener to Working.
        statusDeliveryDirty = ownsDeliveredMessagePart;
        busyRecoveryUsed = false;
        busyRecoveryEndpointKey = "";
        const fallbackFactoryID = Array.from(activeFactoryIDs).find((id) => id !== factoryID);
        if (fallbackFactoryID !== undefined) {
          await publishAggregateStatus(
            fallbackFactoryID,
            desiredStatusProperties?.sessionID
          );
        } else {
          if (!deliveredStatusKey.startsWith("idle:") || ownsDeliveredMessagePart) {
            await setStatus(
              "idle",
              { sessionID: desiredStatusProperties?.sessionID },
              factoryID
            );
          }
          clearStatusRetry();
          desiredStatus = "idle";
          desiredHookEventName = "SessionIdle";
          desiredStatusKey = "idle:";
          desiredStatusProperties = {};
          desiredFactoryID = null;
        }
      }
      activeFactoryIDs.delete(factoryID);
      disposingFactoryIDs.delete(factoryID);
    });
  },
  };
};

export default process.env.PEPO_OPENCODE_PLUGIN_API === "v1" ? PepoOpenCodeStatusPlugin : {
  id: "pepo-opencode-status",
  server: PepoOpenCodeStatusPlugin,
};
