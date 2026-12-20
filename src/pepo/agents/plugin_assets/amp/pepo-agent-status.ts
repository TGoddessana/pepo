import { readFileSync, statSync } from 'fs'
import type { PluginAPI } from '@ampcode/plugin'
// Managed by pepo. Do not edit; changes may be overwritten.
// Ported from stablyai/orca @ 19f0a42 (src/main/amp/agent-status-plugin-source.ts), MIT License, Copyright (c) Stably AI.
// Changed for pepo: names, and the hook transport (a Unix socket instead of loopback HTTP).
// See THIRD_PARTY_NOTICES.md in the pepo repository.

// pepo transport: orca's plugins POST to a loopback HTTP listener. pepo's daemon listens on a
// Unix socket, so the one request a plugin makes becomes a hook.ingest call there (the call
// `pepo hook` makes, pepo/cli/hook.py). When no daemon is up the event waits in the hook spool,
// which the next daemon applies in order.
async function pepoHookFetch(url: any, init: any): Promise<any> {
  const answer = (ok: any) => ({ ok, status: ok ? 200 : 503, headers: { get: () => null } });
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
    const hello: any = { client: "hook" };
    if (process.env.PEPO_CALLER) {
      hello.caller = process.env.PEPO_CALLER;
      hello.token = process.env.PEPO_CALLER_TOKEN;
    }
    const params: any = { source, event };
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
    return await new Promise((resolve: any) => {
      let buffer = "";
      let settled = false;
      const sock = net.createConnection(socketPath);
      const finish = (ok: any) => {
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
      sock.on("data", (chunk: any) => {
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


// Managed by pepo. Do not edit; changes may be overwritten.
type HookCoords = { port?: string; token?: string; env?: string; version?: string }

let warnedBadEndpoint = false
let cachedEndpointKey = ''
let cachedEndpointValues: HookCoords | null = null

function readEndpointFile(): HookCoords | null {
  const endpointPath = process.env.PEPO_AGENT_HOOK_ENDPOINT
  if (!endpointPath) return null
  try {
    const stat = statSync(endpointPath)
    const cacheKey = `${stat.mtimeMs}:${stat.size}:${stat.ino}`
    if (cacheKey === cachedEndpointKey && cachedEndpointValues) {
      return cachedEndpointValues
    }
    const contents = readFileSync(endpointPath, 'utf8')
    const out: HookCoords = {}
    for (const line of contents.split(/\r?\n/)) {
      const match = line.match(/^(?:set\s+)?([A-Z0-9_]+)=(.*)$/)
      if (!match) continue
      const value = match[2].replace(/\r$/, "")
      if (match[1] === 'PEPO_AGENT_HOOK_PORT') out.port = value
      if (match[1] === 'PEPO_AGENT_HOOK_TOKEN') out.token = value
      if (match[1] === 'PEPO_AGENT_HOOK_ENV') out.env = value
      if (match[1] === 'PEPO_AGENT_HOOK_VERSION') out.version = value
    }
    cachedEndpointKey = cacheKey
    cachedEndpointValues = out
    return out
  } catch (error) {
    cachedEndpointKey = ''
    cachedEndpointValues = null
    if ((error as { code?: unknown })?.code !== "ENOENT" && !warnedBadEndpoint) {
      warnedBadEndpoint = true
      console.warn('[pepo-hook] failed to parse Amp endpoint file:', (error as Error).message)
    }
    return null
  }
}

function resolveHookCoords(): any {
  // pepo: the daemon's socket never moves while a terminal lives, so there is no endpoint file to
  // re-read. Outside a pepo terminal there is nothing to report to.
  const inside = Boolean(process.env.PEPO_TERMINAL_ID || process.env.PEPO_AGENT_SESSION_ID);
  return { port: inside ? "pepo" : "", token: inside ? "pepo" : "", env: "", version: "1", openCodeTui: "1" };
}

function previewValue(value: unknown, maxLength = 4000): string | undefined {
  if (typeof value === "string") return value.slice(0, maxLength)
  if (value === null || value === undefined) return undefined
  try {
    return JSON.stringify(value).slice(0, maxLength)
  } catch {
    return String(value).slice(0, maxLength)
  }
}

function jsonSafe(value: unknown, depth = 0): unknown {
  if (value === null || value === undefined) return value
  if (typeof value === "string" || typeof value === "number" || typeof value === "boolean") {
    return value
  }
  if (typeof value === "bigint" || typeof value === "symbol" || typeof value === "function") {
    return String(value)
  }
  if (depth >= 4) return previewValue(value)
  if (Array.isArray(value)) return value.slice(0, 20).map((item) => jsonSafe(item, depth + 1))
  if (typeof value === "object") {
    const out: Record<string, unknown> = {}
    for (const [key, child] of Object.entries(value).slice(0, 20)) {
      out[key] = jsonSafe(child, depth + 1)
    }
    return out
  }
  return String(value)
}

async function post(hookEventName: string, payload: Record<string, unknown>): Promise<void> {
  const coords = resolveHookCoords()
  const paneKey = process.env.PEPO_TERMINAL_ID
  if (!coords.port || !coords.token || !paneKey) return
  const controller = new AbortController()
  const timeout = setTimeout(() => controller.abort(), 1000)
  try {
    await pepoHookFetch(`http://127.0.0.1:${coords.port}/hook/amp`, {
      method: "POST",
      signal: controller.signal,
      headers: {
        "Content-Type": "application/json",
        "X-pepo-Agent-Hook-Token": coords.token
      },
      body: JSON.stringify({
        paneKey,
        launchToken: process.env.PEPO_AGENT_SESSION_ID || "",
        tabId: process.env.PEPO_TAB_ID || "",
        worktreeId: process.env.PEPO_WORKTREE_ID || "",
        env: coords.env,
        version: coords.version,
        hook_event_name: hookEventName,
        payload: { hook_event_name: hookEventName, ...payload }
      })
    })
  } catch {
    // Status reporting must never affect the Amp run.
  } finally {
    clearTimeout(timeout)
  }
}

const MAX_PENDING_POSTS = 50
type QueuedPost = { hookEventName: string; payload: Record<string, unknown> }
let postQueue: QueuedPost[] = []
let postDraining = false

async function drainPostQueue(): Promise<void> {
  if (postDraining) return
  postDraining = true
  try {
    while (postQueue.length > 0) {
      const next = postQueue.shift()
      if (!next) continue
      await post(next.hookEventName, next.payload)
    }
  } finally {
    postDraining = false
    if (postQueue.length > 0) {
      void drainPostQueue()
    }
  }
}
function enqueuePost(hookEventName: string, payload: Record<string, unknown>): void {
  // Bound queued payloads while a disconnected pepo makes each POST time out.
  if (postQueue.length >= MAX_PENDING_POSTS) {
    postQueue.shift()
  }
  postQueue.push({ hookEventName, payload })
  void drainPostQueue()
}

export default function (amp: PluginAPI) {
  amp.on('session.start', (event) => {
    enqueuePost("session.start", { threadId: event.thread.id })
  })

  amp.on('agent.start', (event) => {
    enqueuePost("agent.start", {
      threadId: event.thread.id,
      id: event.id,
      message: event.message
    })
  })

  amp.on('tool.call', (event) => {
    enqueuePost("tool.call", {
      threadId: event.thread.id,
      toolUseId: event.toolUseID,
      tool: event.tool,
      input: jsonSafe(event.input)
    })
    return { action: "allow" }
  })

  amp.on('tool.result', (event) => {
    enqueuePost("tool.result", {
      threadId: event.thread.id,
      toolUseId: event.toolUseID,
      tool: event.tool,
      input: jsonSafe(event.input),
      status: event.status,
      error: event.error,
      output: previewValue(event.output)
    })
  })

  amp.on('agent.end', (event) => {
    enqueuePost("agent.end", {
      threadId: event.thread.id,
      id: event.id,
      message: event.message,
      status: event.status
    })
  })
}
