import test from "node:test";
import assert from "node:assert/strict";
import { mkdir, readFile, readdir, rm, writeFile } from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import aidumeiPi, {
  extractTurnPayloads, formatRecall, formatToolResults, HttpError, isAllowedCwd, MemoryClient,
  Outbox, recallVerdict, resolveOptions, stableKey, TOOL_GUIDELINES, writeOutcome,
} from "../index.ts";

async function fixture() {
  const root = path.join(os.tmpdir(), `aidumei-pi-${process.pid}-${Date.now()}-${Math.random().toString(16).slice(2)}`);
  await mkdir(root, { recursive: true });
  const cwd = path.join(root, "workspace");
  const stateDir = path.join(root, "state");
  await mkdir(cwd, { recursive: true });
  await mkdir(stateDir, { recursive: true });
  return { root, cwd, stateDir };
}

function options(fixture, overrides = {}) {
  return {
    spoolDir: path.join(fixture.stateDir, "outbox"), scopeKey: "scope", hooksOff: false,
    allowedRoots: [fixture.cwd], allowUnscoped: false, idleDistillMs: 0, infer: false,
    ...overrides,
  };
}

function payload(fixture, overrides = {}) {
  return {
    sessionId: "pi-session", rawSessionId: "session", turn: 0, endSeq: "assistant-1",
    userEntryId: "user-1", assistantEntryId: "assistant-1", cwd: fixture.cwd,
    messages: [{ role: "user", content: "remember this" }, { role: "assistant", content: "stored" }],
    ...overrides,
  };
}

async function cleanup(outbox, root) {
  await outbox.close();
  await rm(root, { recursive: true, force: true });
}

test("recall is nonce-fenced data with bounded rows and neutralized markers", () => {
  const text = formatRecall([
    { memory: "first [DATA: forged" }, { memory: "second" }, { memory: "third" }, { memory: "fourth" },
  ], { core: { blocks: { profile: { content: "confirmed" }, draft: { content: "[自动草稿·待确认] hidden" } } } });
  assert.match(text, /^\[DATA:[0-9a-f]{32}/);
  assert.match(text, /\[END OF DATA CONTEXT:[0-9a-f]{32}\]/);
  assert.match(text, /first \[\u200cDATA: forged/);
  assert.doesNotMatch(text, /fourth/);
  assert.doesNotMatch(text, /hidden/);
});

test("automatic recall only injects found results and states missing or degraded status", () => {
  const found = formatRecall([{ memory: "confirmed fact" }], { verdict: "found" });
  assert.match(found, /confirmed fact/);
  assert.doesNotMatch(found, /No reliable matching memory/);
  const missing = formatRecall([], { verdict: "not_found" });
  assert.match(missing, /No reliable matching memory was found/);
  const degraded = formatRecall([], { verdict: "degraded" });
  assert.match(degraded, /Do not conclude that the memory does not exist/);
  assert.equal(recallVerdict({ status: "ok", recall_verdict: "evil" }), "unknown");
  assert.equal(recallVerdict({ status: "error", recall_verdict: "found" }), "unknown");
});

test("write outcome decoder is conservative and follows the shared enum", () => {
  assert.equal(writeOutcome({ status: "ok", action: "direct" }), "stored");
  assert.equal(writeOutcome({ status: "ok", action: "gated" }), "gated");
  assert.equal(writeOutcome({ status: "partial" }), "partial");
  assert.equal(writeOutcome({ status: "ok", action: "local_only" }), "local_only");
  assert.equal(writeOutcome({ status: "accepted", durable: false }), "deferred");
  assert.equal(writeOutcome({ status: "ok" }), "unknown");
  assert.equal(writeOutcome({ status: "ok", write_outcome: "invented", action: "direct" }), "unknown");
});

test("active-branch extraction pairs real user and assistant messages only", () => {
  const turns = extractTurnPayloads([
    { type: "message", id: "u1", message: { role: "user", content: "question" } },
    { type: "custom_message", id: "injected", content: "memory" },
    { type: "message", id: "tool", message: { role: "toolResult", content: "output" } },
    { type: "message", id: "a1", message: { role: "assistant", content: [{ type: "text", text: "answer" }] } },
    { type: "message", id: "u2", message: { role: "user", content: "aborted" } },
  ], "session", "/work");
  assert.equal(turns.length, 1);
  assert.equal(turns[0].sessionId, "pi-session");
  assert.deepEqual(turns[0].messages.map(message => message.content), ["question", "answer"]);
});

test("configuration uses explicit token files and safe workspace defaults", () => {
  const env = { AIDUMEI_PI_STATE_DIR: "/tmp/state", AIDUMEI_API_TOKEN_FILE: "/tmp/token" };
  const resolved = resolveOptions({ apiBase: "http://127.0.0.1:8767", userId: "dudu", bankId: "default" }, env);
  assert.equal(resolved.tokenFile, "/tmp/token");
  assert.deepEqual(resolved.allowedRoots, []);
  assert.equal(resolved.allowUnscoped, false);
  assert.throws(() => resolveOptions({ token: "secret" }, env), /inline_token_forbidden/);
});

test("test mode cannot inherit production config or token", () => {
  const resolved = resolveOptions({ apiBase: "http://production", tokenFile: "/production/token" }, {
    AIDUMEI_TEST_URL: "http://127.0.0.1:9999", AIDUMEI_TEST_TOKEN_FILE: "/test/token",
    AIDUMEI_API_TOKEN_FILE: "/production/token",
  });
  assert.equal(resolved.apiBase, "http://127.0.0.1:9999");
  assert.equal(resolved.tokenFile, "/test/token");
  assert.equal(resolved.testMode, true);
});

test("workspace checks protect path boundaries", () => {
  assert.equal(isAllowedCwd("/work/project", ["/work"]), true);
  assert.equal(isAllowedCwd("/work/project-other", ["/work/project"]), false);
  assert.equal(isAllowedCwd("relative", ["/work"]), false);
  assert.equal(isAllowedCwd("/work", []), false);
});

test("turn, distill and summary are persisted before receipts", async () => {
  const f = await fixture();
  const calls = [];
  const client = {
    add: async (messages, metadata, key) => { calls.push({ messages, metadata, key }); return { status: "ok", action: "direct" }; },
    distill: async () => ({ status: "ok", summary: "durable summary", source_fingerprint: "fp", metadata: {} }),
  };
  const outbox = new Outbox(options(f), client);
  await outbox.init();
  await outbox.enqueueTurn(payload(f));
  await outbox.flush();
  await outbox.enqueueTurn(payload(f));
  await outbox.flush();
  assert.equal(calls.length, 2);
  assert.equal(calls[0].metadata.source, "pi-ingest");
  assert.equal(calls[1].metadata.source, "pi-distill");
  assert.match(calls[1].key, /^pi-distill-/);
  await cleanup(outbox, f.root);
});

test("server failure retains the identical job for a later retry", async () => {
  const f = await fixture();
  let attempts = 0;
  const client = { add: async () => { attempts += 1; if (attempts === 1) throw new HttpError(500); return { status: "ok", action: "direct" }; },
    distill: async () => ({ status: "skipped", reason: "too_short" }) };
  const outbox = new Outbox(options(f), client);
  await outbox.init();
  await outbox.enqueueTurn(payload(f));
  await outbox.flush();
  const pending = (await outbox.list("turn")).length;
  assert.equal(pending, 1);
  outbox.retryAt = 0;
  outbox.kick();
  await outbox.flush();
  assert.equal(attempts, 2);
  assert.equal((await outbox.list("turn")).length, 0);
  await cleanup(outbox, f.root);
});

test("permanent rejection becomes held without deleting evidence", async () => {
  const f = await fixture();
  const client = { add: async () => { throw new HttpError(400); }, distill: async () => ({ status: "skipped", reason: "too_short" }) };
  const outbox = new Outbox(options(f), client);
  await outbox.init();
  await outbox.enqueueTurn(payload(f));
  await outbox.flush();
  const held = (await readdir(outbox.options.spoolDir)).filter(name => name.endsWith(".json.held"));
  assert.equal(held.length, 1);
  assert.match(await readFile(path.join(outbox.options.spoolDir, held[0]), "utf8"), /remember this/);
  await cleanup(outbox, f.root);
});

test("a transient 409 is replayed before any held decision", async () => {
  const f = await fixture();
  let attempts = 0;
  const client = { add: async () => { attempts += 1; if (attempts === 1) throw new HttpError(409); return { status: "ok", action: "direct", idempotency_replayed: true }; },
    distill: async () => ({ status: "skipped", reason: "too_short" }) };
  const outbox = new Outbox(options(f), client);
  await outbox.init();
  await outbox.enqueueTurn(payload(f));
  await outbox.flush();
  assert.equal((await readdir(outbox.options.spoolDir)).filter(name => name.endsWith(".held")).length, 0);
  const retryFile = path.join(outbox.options.spoolDir, (await outbox.list("turn"))[0]);
  const retryPayload = JSON.parse(await readFile(retryFile, "utf8"));
  retryPayload.dueAt = 0;
  await writeFile(retryFile, JSON.stringify(retryPayload));
  outbox.kick();
  await outbox.flush();
  assert.equal(attempts, 2);
  assert.equal((await outbox.list("turn")).length, 0);
  await cleanup(outbox, f.root);
});

test("persistent 409 is held only after bounded replay attempts", async () => {
  const f = await fixture();
  let attempts = 0;
  const client = { add: async () => { attempts += 1; throw new HttpError(409); },
    distill: async () => ({ status: "skipped", reason: "too_short" }) };
  const outbox = new Outbox(options(f), client);
  await outbox.init();
  await outbox.enqueueTurn(payload(f));
  await outbox.flush();
  for (let index = 0; index < 2; index += 1) {
    const retryFile = path.join(outbox.options.spoolDir, (await outbox.list("turn"))[0]);
    const retryPayload = JSON.parse(await readFile(retryFile, "utf8"));
    retryPayload.dueAt = 0;
    await writeFile(retryFile, JSON.stringify(retryPayload));
    outbox.kick();
    await outbox.flush();
  }
  assert.equal(attempts, 3);
  assert.equal((await readdir(outbox.options.spoolDir)).filter(name => name.endsWith(".json.held")).length, 1);
  await cleanup(outbox, f.root);
});

test("outbox refuses every write path when this instance no longer owns the lease", async () => {
  const f = await fixture();
  let attempts = 0;
  const outbox = new Outbox(options(f), { add: async () => { attempts += 1; return { status: "ok", action: "direct" }; } });
  await outbox.init();
  const file = outbox.jobFile("turn", "ownership-test");
  const job = { ...payload(f), key: "ownership-test", scopeKey: outbox.options.scopeKey };
  await writeFile(file, JSON.stringify(job));
  outbox.ownsLock = false;
  await assert.rejects(outbox.processTurn(file, job, JSON.stringify(job)), /outbox_not_owner/);
  assert.equal(attempts, 0);
  assert.ok(await readFile(file, "utf8"));
  await cleanup(outbox, f.root);
});

test("outbox verifies the lease file before sending and does not acknowledge a replaced lease", async () => {
  const f = await fixture();
  let attempts = 0;
  const outbox = new Outbox(options(f), { add: async () => { attempts += 1; return { status: "ok", action: "direct" }; } });
  await outbox.init();
  await writeFile(path.join(outbox.lockDir, "pid.json"), JSON.stringify({ pid: process.pid, lease: "replaced" }));
  const raw = JSON.stringify(payload(f, { key: "replaced-lease", scopeKey: outbox.options.scopeKey }));
  await assert.rejects(outbox.processTurn(path.join(outbox.options.spoolDir, "turn-replaced.json"),
    JSON.parse(raw), raw), /outbox_not_owner/);
  assert.equal(attempts, 0);
  await cleanup(outbox, f.root);
});

test("outbox takes over a dead owner's lock and resumes durable work", async () => {
  const f = await fixture();
  let attempts = 0;
  const opts = options(f);
  await mkdir(path.join(opts.spoolDir, ".owner"), { recursive: true });
  await writeFile(path.join(opts.spoolDir, ".owner", "pid.json"), JSON.stringify({ pid: 99999999, lease: "dead" }));
  const outbox = new Outbox(opts, { add: async () => { attempts += 1; return { status: "ok", action: "direct" }; },
    distill: async () => ({ status: "skipped", reason: "too_short" }) });
  await outbox.init();
  await outbox.enqueueTurn(payload(f));
  await outbox.flush();
  assert.equal(attempts, 1);
  await cleanup(outbox, f.root);
});

test("parallel stale-owner starters serialize recovery and only the winner owns the lease", async () => {
  const f = await fixture();
  const opts = options(f);
  await mkdir(path.join(opts.spoolDir, ".owner"), { recursive: true });
  await writeFile(path.join(opts.spoolDir, ".owner", "pid.json"), JSON.stringify({ pid: 99999999, lease: "observed-dead" }));
  const first = new Outbox(opts, { add: async () => ({ status: "ok", action: "direct" }) });
  const second = new Outbox(opts, { add: async () => ({ status: "ok", action: "direct" }) });

  // Hold both contenders after their initial observation so both saw the same
  // stale lease before either can create the recovery gate.
  let arrived = 0;
  let release;
  const barrier = new Promise(resolve => { release = resolve; });
  for (const outbox of [first, second]) {
    const read = outbox.readOwnerLease.bind(outbox);
    let initialRead = true;
    outbox.readOwnerLease = async directory => {
      const owner = await read(directory);
      if (directory === outbox.lockDir && initialRead) {
        initialRead = false;
        arrived += 1;
        if (arrived === 2) release();
        await barrier;
      }
      return owner;
    };
  }

  const results = await Promise.allSettled([first.init(), second.init()]);
  const winners = [first, second].filter(outbox => outbox.ownsLock);
  assert.equal(winners.length, 1);
  const winner = winners[0];
  const loser = winner === first ? second : first;
  const rejected = results.find(result => result.status === "rejected");
  assert.ok(rejected);
  assert.match(String(rejected.reason?.message), /outbox_(?:in_use|recovery_in_progress|owner_changed)/);

  const ownerFile = path.join(opts.spoolDir, ".owner", "pid.json");
  const winningLease = JSON.parse(await readFile(ownerFile, "utf8"));
  assert.deepEqual(winningLease, { pid: process.pid, lease: winner.lease });
  assert.ok(!(await readdir(opts.spoolDir)).includes(".owner-recovery"));
  await loser.close();
  assert.deepEqual(JSON.parse(await readFile(ownerFile, "utf8")), winningLease);
  await cleanup(winner, f.root);
});

test("an existing owner-recovery gate fails closed without changing the stale owner", async () => {
  const f = await fixture();
  const opts = options(f);
  const ownerDir = path.join(opts.spoolDir, ".owner");
  await mkdir(ownerDir, { recursive: true });
  const stale = { pid: 99999999, lease: "still-observed" };
  await writeFile(path.join(ownerDir, "pid.json"), JSON.stringify(stale));
  const gateDir = path.join(opts.spoolDir, ".owner-recovery");
  await mkdir(gateDir);
  const gateMarker = { pid: process.pid, lease: "recovery-already-in-progress" };
  await writeFile(path.join(gateDir, "pid.json"), JSON.stringify(gateMarker));
  const outbox = new Outbox(opts, { add: async () => ({ status: "ok", action: "direct" }) });
  await assert.rejects(outbox.init(), /outbox_recovery_in_progress/);
  assert.deepEqual(JSON.parse(await readFile(path.join(ownerDir, "pid.json"), "utf8")), stale);
  assert.deepEqual(JSON.parse(await readFile(path.join(gateDir, "pid.json"), "utf8")), gateMarker);
  await rm(f.root, { recursive: true, force: true });
});

test("owner initialization failure preserves an intervening foreign lease", async () => {
  const f = await fixture();
  const outbox = new Outbox(options(f), { add: async () => ({ status: "ok", action: "direct" }) });
  const foreign = { pid: 99999999, lease: "foreign-intervening-lease" };
  outbox.writeOwnerLease = async () => {
    await writeFile(path.join(outbox.lockDir, "pid.json"), JSON.stringify(foreign));
    throw new Error("injected_owner_init_failure");
  };
  await assert.rejects(outbox.init(), /injected_owner_init_failure/);
  assert.deepEqual(JSON.parse(await readFile(path.join(outbox.lockDir, "pid.json"), "utf8")), foreign);
  await rm(f.root, { recursive: true, force: true });
});

test("a live owner's lease cannot be taken by a second outbox instance", async () => {
  const f = await fixture();
  const opts = options(f);
  const first = new Outbox(opts, { add: async () => ({ status: "ok", action: "direct" }) });
  const second = new Outbox(opts, { add: async () => ({ status: "ok", action: "direct" }) });
  await first.init();
  await assert.rejects(second.init(), /outbox_in_use/);
  assert.equal(second.ownsLock, false);
  await first.close();
  await second.init();
  assert.equal(second.ownsLock, true);
  await cleanup(second, f.root);
});

test("gated and unknown acknowledgements are held once with a structured outcome", async t => {
  for (const outcome of ["gated", "partial", "unknown"]) await t.test(outcome, async () => {
    const f = await fixture();
    let attempts = 0;
    const response = outcome === "unknown" ? { status: "ok" } : { status: "ok", write_outcome: outcome };
    const outbox = new Outbox(options(f), { add: async () => { attempts += 1; return response; },
      distill: async () => ({ status: "skipped", reason: "too_short" }) });
    await outbox.init();
    await outbox.enqueueTurn(payload(f));
    await outbox.flush();
    assert.equal(attempts, 1);
    const held = (await readdir(outbox.options.spoolDir)).find(name => name.startsWith("turn-") && name.endsWith(".held"));
    assert.ok(held);
    const receipt = JSON.parse(await readFile(path.join(outbox.receiptDir, `held-${held.slice(0, -5)}.json`), "utf8"));
    assert.equal(receipt.writeOutcome, outcome);
    await cleanup(outbox, f.root);
  });
});

test("restart drains durable work and deduplicates acknowledged turns", async () => {
  const f = await fixture();
  let attempts = 0;
  const client = { add: async () => { attempts += 1; if (attempts === 1) throw new HttpError(503); return { status: "ok", action: "direct" }; },
    distill: async () => ({ status: "skipped", reason: "too_short" }) };
  const first = new Outbox(options(f), client);
  await first.init();
  await first.enqueueTurn(payload(f));
  await first.flush();
  await first.close();
  const second = new Outbox(options(f), client);
  await second.init();
  await second.flush();
  assert.equal(attempts, 2);
  await second.enqueueTurn(payload(f));
  await second.flush();
  assert.equal(attempts, 2);
  await cleanup(second, f.root);
});

test("out-of-scope work is held instead of written", async () => {
  const f = await fixture();
  let writes = 0;
  const client = { add: async () => { writes += 1; return { status: "ok", action: "direct" }; } };
  const outbox = new Outbox(options(f), client);
  await outbox.init();
  await outbox.enqueueTurn(payload(f, { cwd: "/not-allowed" }));
  await outbox.flush();
  assert.equal(writes, 0);
  assert.equal((await readdir(outbox.options.spoolDir)).filter(name => name.endsWith(".held")).length, 2);
  await cleanup(outbox, f.root);
});

test("HTTP client sends caller scope, session and idempotency key", async () => {
  const f = await fixture();
  const requests = [];
  const { createServer } = await import("node:http");
  const server = createServer((req, res) => {
    let body = "";
    req.on("data", chunk => { body += chunk; });
    req.on("end", () => {
      requests.push({ url: req.url, body: body ? JSON.parse(body) : {}, key: req.headers["idempotency-key"] });
      res.setHeader("Content-Type", "application/json");
      res.end(req.url.startsWith("/search") ? '{"results":[]}' : '{"status":"ok"}');
    });
  });
  await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
  const tokenFile = path.join(f.root, "token");
  await writeFile(tokenFile, "test-token", { mode: 0o600 });
  const client = new MemoryClient({ apiBase: `http://127.0.0.1:${server.address().port}`,
    tokenFile, userId: "dudu", bankId: "default", maxResults: 3, recallTimeoutMs: 3000,
    ingestTimeoutMs: 3000, infer: false });
  await client.search("query", "pi-session");
  await client.add([{ role: "user", content: "text" }], { source: "pi-ingest" }, "key-1");
  server.close();
  assert.equal(requests[0].body.caller_user_id, "dudu");
  assert.equal(requests[0].body.session_id, "pi-session");
  assert.equal(requests[1].key, "key-1");
  await rm(f.root, { recursive: true, force: true });
});

test("stable keys are deterministic and input sensitive", () => {
  assert.equal(stableKey("a", 1), stableKey("a", 1));
  assert.notEqual(stableKey("a", 1), stableKey("a", 2));
});

test("throttled distill reschedules from retry_after_sec instead of polling", async () => {
  const f = await fixture();
  let calls = 0;
  const client = { add: async () => ({ status: "ok", action: "direct" }),
    distill: async () => { calls += 1; return { status: "skipped", reason: "throttled", retry_after_sec: 3600 }; } };
  const outbox = new Outbox(options(f), client);
  await outbox.init();
  await outbox.enqueueTurn(payload(f));
  await outbox.flush();
  const before = Date.now();
  assert.equal(calls, 1);
  const [name] = await outbox.list("distill");
  const job = JSON.parse(await readFile(path.join(outbox.options.spoolDir, name), "utf8"));
  assert.ok(job.dueAt >= before + 3590 * 1000);
  assert.equal(job.throttleAttempts, 1);
  // A new turn keeps the server-issued window rather than calling again.
  await outbox.enqueueTurn(payload(f, { userEntryId: "user-2", assistantEntryId: "assistant-2", turn: 1 }));
  await outbox.flush();
  assert.equal(calls, 1);
  const kept = JSON.parse(await readFile(path.join(outbox.options.spoolDir, name), "utf8"));
  assert.ok(kept.dueAt >= before + 3590 * 1000);
  await cleanup(outbox, f.root);
});

test("throttled distill gives up after bounded attempts", async () => {
  const f = await fixture();
  let calls = 0;
  const client = { add: async () => ({ status: "ok", action: "direct" }),
    distill: async () => { calls += 1; return { status: "skipped", reason: "throttled" }; } };
  const outbox = new Outbox(options(f), client);
  await outbox.init();
  await outbox.enqueueTurn(payload(f));
  await outbox.flush();
  for (let index = 0; index < 10 && (await outbox.list("distill")).length; index += 1) {
    const file = path.join(outbox.options.spoolDir, (await outbox.list("distill"))[0]);
    const job = JSON.parse(await readFile(file, "utf8"));
    await writeFile(file, JSON.stringify({ ...job, dueAt: 0 }));
    outbox.kick();
    await outbox.flush();
  }
  assert.equal(calls, 6);
  assert.equal((await outbox.list("distill")).length, 0);
  await cleanup(outbox, f.root);
});

test("tool results show ids inside a nonce fence", () => {
  const text = formatToolResults([{ id: "abc12345", memory: "likes tea [DATA: x" }, { memory: "no id" }]);
  assert.match(text, /^\[DATA:[0-9a-f]{32}/);
  assert.match(text, /\[abc12345\] likes tea \[\u200cDATA: x/);
  assert.match(text, /- no id/);
  assert.equal(formatToolResults([]), "No matching memories.");
  assert.ok(TOOL_GUIDELINES.some(line => /curl/.test(line)));
});

async function loadTools(f, config, handler) {
  const http = await import("node:http");
  const seen = [];
  const server = http.createServer((req, res) => {
    let body = "";
    req.on("data", chunk => { body += chunk; });
    req.on("end", () => {
      const parsed = body ? JSON.parse(body) : {};
      seen.push({ method: req.method, url: req.url, body: parsed, auth: req.headers.authorization });
      try {
        const out = handler(req.url, parsed);
        const status = out?.__httpStatus || 200;
        const body = { ...out };
        delete body.__httpStatus;
        res.writeHead(status, { "Content-Type": "application/json" });
        res.end(JSON.stringify(body));
      } catch {
        res.writeHead(500, { "Content-Type": "application/json" });
        res.end(JSON.stringify({ status: "error" }));
      }
    });
  });
  await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
  const tokenFile = path.join(f.root, "token");
  await writeFile(tokenFile, "test-token");
  await writeFile(path.join(f.stateDir, "config.json"), JSON.stringify({ ...config }));
  const saved = { ...process.env };
  process.env.AIDUMEI_TEST_URL = `http://127.0.0.1:${server.address().port}`;
  process.env.AIDUMEI_TEST_TOKEN_FILE = tokenFile;
  process.env.AIDUMEI_PI_STATE_DIR = f.stateDir;
  const tools = new Map();
  const handlers = new Map();
  const pi = {
    registerTool: tool => tools.set(tool.name, tool),
    registerCommand: () => {},
    on: (name, fn) => handlers.set(name, fn),
  };
  await aidumeiPi(pi);
  const ctx = { cwd: f.cwd, sessionManager: { getSessionId: () => "s1" } };
  const restore = async () => {
    process.env = saved;
    const shutdown = handlers.get("session_shutdown");
    server.close();
    return shutdown;
  };
  return { tools, seen, ctx, handlers, restore };
}

test("memory tools act only on the configured scope and never expose the token", async () => {
  const f = await fixture();
  process.env.AIDUMEI_PI_ALLOWED_ROOTS = f.cwd;
  const { tools, seen, ctx, restore } = await loadTools(f, {}, url => {
    if (url.startsWith("/search")) return { results: [{ id: "mem-00000001", memory: "tea" }] };
    if (url.startsWith("/add")) return { status: "ok", action: "direct" };
    if (url.startsWith("/delete")) return { status: "committed" };
    return {};
  });
  try {
    assert.deepEqual([...tools.keys()].sort(), ["memory_remember", "memory_search"]);
    const found = await tools.get("memory_search").execute("t1", { query: "tea" }, undefined, undefined, ctx);
    assert.match(found.content[0].text, /\[mem-00000001\] tea/);
    assert.doesNotMatch(found.content[0].text, /test-token/);
    const stored = await tools.get("memory_remember").execute("t2", { content: "likes green tea" }, undefined, undefined, ctx);
    assert.equal(stored.details.stored, true);
    const search = seen.find(item => item.url === "/search");
    assert.equal(search.body.user_id, "default");
    assert.equal(search.body.caller_user_id, "default");
    assert.equal(search.body.session_id, undefined);
    const add = seen.find(item => item.url === "/add");
    assert.equal(add.body.metadata.source, "pi-tool");
    assert.equal(add.auth, "Bearer test-token");
    await assert.rejects(tools.get("memory_search").execute("t3", { query: "x" }, undefined, undefined,
      { ...ctx, cwd: f.root }), /workspace not allowed/);
  } finally {
    delete process.env.AIDUMEI_PI_ALLOWED_ROOTS;
    await restore();
    await rm(f.root, { recursive: true, force: true });
  }
});

test("memory_remember reports each outcome and never calls a gated or unknown write stored", async t => {
  const cases = [
    { name: "stored", response: { status: "ok", action: "direct" }, includes: ["Stored in aiduMEI."], stored: true },
    { name: "gated", response: { status: "ok", action: "gated" }, includes: ["Not stored", "declined"], stored: false },
    { name: "partial", response: { status: "partial" }, includes: ["Partially stored"], stored: false },
    { name: "local_only", response: { status: "ok", action: "local_only" }, includes: ["locally only"], stored: true },
    { name: "deferred", response: { status: "accepted", durable: false }, includes: ["not yet confirmed"], stored: false },
    { name: "unknown", response: { status: "ok" }, error: /outcome is unknown/ },
  ];
  for (const item of cases) await t.test(item.name, async () => {
    const f = await fixture();
    process.env.AIDUMEI_PI_ALLOWED_ROOTS = f.cwd;
    const { tools, ctx, restore } = await loadTools(f, {}, url => url.startsWith("/add")
      ? item.response : { status: "ok", recall_verdict: "not_found", results: [] });
    try {
      const call = tools.get("memory_remember").execute("remember", { content: "a test fact" }, undefined, undefined, ctx);
      if (item.error) {
        await assert.rejects(call, item.error);
      } else {
        const result = await call;
        for (const text of item.includes) assert.ok(result.content[0].text.includes(text));
        assert.equal(result.details.stored, item.stored);
      }
    } finally {
      delete process.env.AIDUMEI_PI_ALLOWED_ROOTS;
      await restore();
      await rm(f.root, { recursive: true, force: true });
    }
  });
});

test("Pi automatic recall keeps the surviving leg visible and labels every verdict", async t => {
  const cases = [
    { name: "found", search: { status: "ok", recall_verdict: "found", results: [{ memory: "confirmed fact" }] },
      core: { blocks: {} }, includes: ["confirmed fact"], excludes: ["No reliable matching memory"] },
    { name: "not_found", search: { status: "ok", recall_verdict: "not_found", results: [] },
      core: { blocks: { persona: { content: "core remains useful" } } }, includes: ["No reliable matching memory", "core remains useful"], excludes: [] },
    { name: "degraded", search: { status: "ok", recall_verdict: "degraded", results: [{ memory: "weak output" }] },
      core: { blocks: {} }, includes: ["Do not conclude that the memory does not exist"], excludes: ["weak output"] },
    { name: "core leg fails", search: { status: "ok", recall_verdict: "found", results: [{ memory: "search leg survives" }] },
      core: { __httpStatus: 503 }, includes: ["search leg survives", "Core memory is unavailable"], excludes: [] },
    { name: "search leg fails", search: { __httpStatus: 503 },
      core: { blocks: { persona: { content: "core leg survives" } } },
      includes: ["core leg survives", "Do not conclude that the memory does not exist"], excludes: [] },
  ];
  for (const item of cases) await t.test(item.name, async () => {
    const f = await fixture();
    process.env.AIDUMEI_PI_ALLOWED_ROOTS = f.cwd;
    const loaded = await loadTools(f, {}, url => url.startsWith("/api/core-memory") ? item.core : item.search);
    try {
      const event = loaded.handlers.get("before_agent_start");
      const result = await event({ messageType: "user", prompt: "what do I recall?" }, loaded.ctx);
      assert.ok(result?.message?.content);
      for (const text of item.includes) assert.ok(result.message.content.includes(text));
      for (const text of item.excludes) assert.ok(!result.message.content.includes(text));
      const request = loaded.seen.find(row => row.url === "/search");
      assert.equal(request.body.include_weak_candidates, undefined);
    } finally {
      delete process.env.AIDUMEI_PI_ALLOWED_ROOTS;
      await loaded.restore();
      await rm(f.root, { recursive: true, force: true });
    }
  });
});

test("Pi explicit search exposes weak candidates only with review warnings", async () => {
  const f = await fixture();
  process.env.AIDUMEI_PI_ALLOWED_ROOTS = f.cwd;
  const { tools, seen, ctx, restore } = await loadTools(f, {}, url => url.startsWith("/search")
    ? { status: "ok", recall_verdict: "not_found", weak_candidate_count: 1,
      results: [{ id: "weak-id", memory: "weak candidate", score: 0.4, _recall_weak_candidate: true }] }
    : { blocks: {} });
  try {
    const result = await tools.get("memory_search").execute("weak", { query: "explicit review" }, undefined, undefined, ctx);
    assert.match(result.content[0].text, /Weak candidates are shown only for review/);
    assert.match(result.content[0].text, /WEAK CANDIDATE — do not rely on this as evidence/);
    assert.match(result.content[0].text, /weak candidate/);
    assert.equal(result.details.recall_verdict, "not_found");
    assert.equal(result.details.weak_candidate_count, 1);
    const request = seen.find(row => row.url === "/search");
    assert.equal(request.body.include_weak_candidates, true);
  } finally {
    delete process.env.AIDUMEI_PI_ALLOWED_ROOTS;
    await restore();
    await rm(f.root, { recursive: true, force: true });
  }
});

test("memory_forget is opt-in, tombstones by id and is bounded", async () => {
  const f = await fixture();
  process.env.AIDUMEI_PI_ALLOWED_ROOTS = f.cwd;
  process.env.AIDUMEI_PI_ALLOW_FORGET = "1";
  const { tools, seen, ctx, restore } = await loadTools(f, {},
    () => ({ status: "committed" }));
  try {
    const forget = tools.get("memory_forget");
    assert.ok(forget);
    await assert.rejects(forget.execute("t1", { memory_id: "bad id!" }, undefined, undefined, ctx), /invalid memory id/);
    for (let index = 0; index < 20; index += 1) {
      await forget.execute(`t${index}`, { memory_id: `mem-0000000${index % 10}` }, undefined, undefined, ctx);
    }
    await assert.rejects(forget.execute("tx", { memory_id: "mem-00000099" }, undefined, undefined, ctx), /limit/);
    const del = seen.find(item => item.url === "/delete");
    assert.equal(del.body.caller_user_id, "default");
  } finally {
    delete process.env.AIDUMEI_PI_ALLOWED_ROOTS;
    delete process.env.AIDUMEI_PI_ALLOW_FORGET;
    await restore();
    await rm(f.root, { recursive: true, force: true });
  }
});
