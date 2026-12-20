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
