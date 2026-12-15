import test from "node:test";
import assert from "node:assert/strict";
import { mkdtemp, mkdir, readFile, readdir, rm } from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { HttpError, Outbox, stableKey, unwrapBridgeEnvelope } from "../index.ts";

const cases = JSON.parse(await readFile(new URL("../../../tests/fixtures/pi_bridge_envelopes.json", import.meta.url), "utf8"));
const wrapped = cases.find(item => item.name === "complete envelope");
const pure = cases.find(item => item.name === "pure empty envelope");
const nested = cases.find(item => item.name === "literal nested envelope");
for (const item of cases) test("bridge grammar: " + item.name, () => {
  assert.deepEqual(unwrapBridgeEnvelope(item.input), { text: item.expected, recognized: item.recognized });
});

async function rig(client, run) {
  const root = await mkdtemp(path.join(os.tmpdir(), "aidumei-pi-envelope-"));
  const cwd = path.join(root, "workspace");
  await mkdir(cwd);
  const outbox = new Outbox({ spoolDir: path.join(root, "outbox"), scopeKey: "envelope",
    hooksOff: false, allowedRoots: [cwd], allowUnscoped: false, idleDistillMs: 0, infer: false }, client);
  try { await outbox.init(); await run(outbox, cwd); }
  finally { await outbox.close(); await rm(root, { recursive: true, force: true }); }
}
function payload(cwd, content) {
  return { sessionId: "pi-envelope", rawSessionId: "envelope", turn: 0, endSeq: "a",
    userEntryId: "u", assistantEntryId: "a", cwd,
    messages: [{ role: "user", content }] };
}
const skippedDistill = async () => ({ status: "skipped", reason: "too_short" });

test("new Pi turn unwraps exactly once before becoming durable", async () => {
  const calls = [];
  await rig({ add: async (...args) => { calls.push(args); return { status: "ok", action: "direct" }; }, distill: skippedDistill },
    async (outbox, cwd) => {
      await outbox.enqueueTurn(payload(cwd, nested.input));
      await outbox.flush();
      assert.equal(calls.length, 1);
      assert.equal(calls[0][0][0].content, nested.expected);
      assert.equal(calls[0][1].pi_envelope_policy, "aiduCAT-v1");
      assert.ok(!JSON.stringify(calls[0][1]).includes("bridge_context"));
    });
});

test("old durable job retains original wire digest through a lost ACK retry", async () => {
  const calls = [];
  await rig({ add: async (...args) => {
    calls.push(args);
    if (calls.length === 1) throw new HttpError(500);
    return { status: "ok", action: "direct", idempotency_replayed: true };
  }, distill: skippedDistill }, async (outbox, cwd) => {
    const job = { ...payload(cwd, wrapped.input), key: "old-wire" };
    await outbox.saveJob("turn", job);
    await outbox.flush();
    assert.equal((await outbox.list("turn")).length, 1);
    outbox.retryAt = 0;
    outbox.kick();
    await outbox.flush();
    assert.equal(calls.length, 2);
    assert.equal(calls[0][0][0].content, wrapped.input);
    assert.equal(calls[0][1].pi_envelope_policy, undefined);
    assert.equal(stableKey(...calls[0]), stableKey(...calls[1]));
    assert.equal((await outbox.list("turn")).length, 0);
  });
});

test("signed summary preserves original bytes and seal for server verification", async () => {
  const calls = [];
  await rig({ add: async (...args) => { calls.push(args); return { status: "ok", action: "direct" }; }, distill: skippedDistill },
    async (outbox, cwd) => {
      await outbox.saveJob("summary", { ...payload(cwd, ""), key: "sealed",
        result: { summary: wrapped.input, metadata: { distill_seal: "synthetic-signature" } } });
      await outbox.flush();
      assert.equal(calls.length, 1);
      assert.equal(calls[0][0], wrapped.input);
      assert.equal(calls[0][1].distill_seal, "synthetic-signature");
    });
});

test("definitive 422 falls back to user-only partial write with an honest receipt", async () => {
  const calls = [];
  await rig({ add: async (...args) => { calls.push(args);
      if (calls.length === 1) throw new HttpError(422, { detail: { status: "rejected", reason: "oversized_raw_copy" } });
      return { status: "ok", action: "direct" }; }, distill: skippedDistill },
    async (outbox, cwd) => {
      const job = payload(cwd, "user words");
      job.messages = [{ role: "user", content: "user words" }, { role: "assistant", content: "giant output" }];
      const turnKey = stableKey("turn", "envelope", job.rawSessionId, job.userEntryId, job.assistantEntryId);
      await outbox.enqueueTurn(job);
      await outbox.flush();
      assert.equal(calls.length, 2);
      assert.equal(calls[0][0].length, 2);
      assert.equal(calls[1][0].length, 1);
      assert.equal(calls[1][0][0].role, "user");
      assert.equal(calls[1][1].pi_partial_write, "assistant_omitted");
      assert.equal(calls[1][1].pi_omitted_status, "422");
      assert.equal(calls[1][2], `pi-ingest-partial-${turnKey}`);
      assert.equal((await outbox.list("turn")).length, 0);
      const receipt = JSON.parse(await readFile(outbox.receiptFile(turnKey), "utf8"));
      assert.equal(receipt.writeOutcome, "stored");
      assert.equal(receipt.stored, true);
      assert.equal(receipt.partial, true);
      assert.equal(receipt.omitted, "assistant");
      assert.equal(receipt.serverStatus, 422);
      assert.equal((await readdir(outbox.options.spoolDir)).filter(n => n.endsWith(".held")).length, 0);
    });
});

test("partial rejection keeps terminal hold with evidence", async () => {
  const calls = [];
  await rig({ add: async (...args) => { calls.push(args); throw new HttpError(422, { detail: { status: "rejected" } }); }, distill: skippedDistill },
    async (outbox, cwd) => {
      const job = payload(cwd, "user words");
      job.messages = [{ role: "user", content: "user words" }, { role: "assistant", content: "giant output" }];
      await outbox.enqueueTurn(job);
      await outbox.flush();
      assert.equal(calls.length, 2);
      assert.equal((await outbox.list("turn")).length, 0);
      assert.equal((await readdir(outbox.options.spoolDir)).filter(n => n.endsWith(".held")).length, 1);
    });
});

test("transient 5xx on the partial leg keeps retrying instead of holding", async () => {
  const calls = [];
  await rig({ add: async (...args) => { calls.push(args);
      if (calls.length === 1) throw new HttpError(422);
      throw new HttpError(500); }, distill: skippedDistill },
    async (outbox, cwd) => {
      const job = payload(cwd, "user words");
      job.messages = [{ role: "user", content: "user words" }, { role: "assistant", content: "giant output" }];
      await outbox.enqueueTurn(job);
      await outbox.flush();
      assert.equal(calls.length, 2);
      assert.equal((await outbox.list("turn")).length, 1);
      assert.equal((await readdir(outbox.options.spoolDir)).filter(n => n.endsWith(".held")).length, 0);
    });
});

test("user-only rejection never partial-retries and keeps terminal hold", async () => {
  let calls = 0;
  await rig({ add: async () => { calls++; throw new HttpError(422, { detail: { status: "rejected", reason: "secret_only" } }); }, distill: skippedDistill },
    async (outbox, cwd) => {
      const job = payload(cwd, "only user words");
      await outbox.enqueueTurn(job);
      await outbox.flush();
      assert.equal(calls, 1);
      assert.equal((await outbox.list("turn")).length, 0);
      assert.equal((await readdir(outbox.options.spoolDir)).filter(n => n.endsWith(".held")).length, 1);
    });
});

function fullTurn(cwd) {
  const job = payload(cwd, "user words");
  job.messages.push({ role: "assistant", content: "assistant words" });
  return job;
}

for (const outcome of ["unknown", "gated", "partial", "deferred", "local_only"]) {
  test("400 fallback respects the " + outcome + " write receipt", async () => {
    let calls = 0;
    await rig({ add: async () => {
      if (++calls === 1) throw new HttpError(400);
      return outcome === "unknown" ? { status: "ok" } : { status: "ok", write_outcome: outcome };
    }, distill: skippedDistill }, async (outbox, cwd) => {
      const job = fullTurn(cwd);
      const key = stableKey("turn", "envelope", job.rawSessionId, job.userEntryId, job.assistantEntryId);
      await outbox.enqueueTurn(job);
      await outbox.flush();
      assert.equal(calls, 2);
      const held = ["unknown", "gated", "partial"].includes(outcome);
      const file = held ? path.join(outbox.receiptDir, `held-turn-${key}.json.json`) : outbox.receiptFile(key);
      const receipt = JSON.parse(await readFile(file, "utf8"));
      assert.equal(receipt.writeOutcome, outcome);
      assert.notEqual(receipt.stored, true);
      if (held) await assert.rejects(readFile(outbox.receiptFile(key)), { code: "ENOENT" });
      else assert.equal(receipt.omitted, "assistant");
    });
  });
}

for (const [status, pending] of [[400, true], [422, true], [401], [403], [409], [429], [500]]) {
  test("no user-only fallback for " + status + (pending ? " pending" : ""), async () => {
    let calls = 0;
    await rig({ add: async () => {
      calls++;
      throw new HttpError(status, { detail: { status: pending ? "pending" : "rejected" } });
    }, distill: skippedDistill }, async (outbox, cwd) => {
      await outbox.enqueueTurn(fullTurn(cwd));
      await outbox.flush();
      assert.equal(calls, 1);
    });
  });
}

test("losing ownership after rejection prevents the partial request", async () => {
  let calls = 0;
  const client = { distill: skippedDistill };
  await rig(client, async (outbox, cwd) => {
    client.add = async () => {
      calls++;
      outbox.ownsLock = false;
      throw new HttpError(422);
    };
    const job = { ...fullTurn(cwd), key: "lost-lease" };
    await assert.rejects(outbox.processTurn(outbox.jobFile("turn", job.key), job, JSON.stringify(job)),
      /outbox_not_owner/);
    assert.equal(calls, 1);
  });
});

test("new empty turn has an explicit non-storage receipt", async () => {
  let calls = 0;
  await rig({ add: async () => { calls++; return { status: "ok" }; }, distill: skippedDistill },
    async (outbox, cwd) => {
      const job = payload(cwd, pure.input);
      const key = stableKey("turn", "envelope", job.rawSessionId, job.userEntryId, job.assistantEntryId);
      await outbox.enqueueTurn(job);
      await outbox.flush();
      assert.equal(calls, 0);
      assert.equal((await outbox.list("turn")).length, 0);
      const receipt = JSON.parse(await readFile(outbox.receiptFile(key), "utf8"));
      assert.equal(receipt.stored, false);
      assert.equal(receipt.skippedReason, "pi_bridge_envelope_only");
      assert.equal((await readdir(outbox.options.spoolDir)).filter(name => name.endsWith(".held")).length, 0);
    });
});

for (const kind of ["turn", "summary"]) {
  function oldJob(cwd) {
    return { ...payload(cwd, pure.input), key: "old-empty-" + kind,
      ...(kind === "summary" ? { result: { summary: pure.input, metadata: { distill_seal: "old-seal" } } } : {}) };
  }
  test("old pure " + kind + " reaches server replay unchanged", async () => {
    const calls = [];
    await rig({ add: async (...args) => { calls.push(args); return { status: "ok", action: "direct", idempotency_replayed: true }; }, distill: skippedDistill },
      async (outbox, cwd) => {
        const job = oldJob(cwd);
        await outbox.saveJob(kind, job);
        await outbox.flush();
        assert.equal(calls.length, 1);
        assert.equal(kind === "turn" ? calls[0][0][0].content : calls[0][0], pure.input);
        if (kind === "summary") assert.equal(calls[0][1].distill_seal, "old-seal");
        assert.equal((await outbox.list(kind)).length, 0);
        const receipt = JSON.parse(await readFile(outbox.receiptFile(job.key), "utf8"));
        assert.equal(receipt.skippedReason, undefined);
        assert.equal(receipt.stored, undefined);
      });
  });
  test("uncommitted pure " + kind + " uses terminal 422 held semantics", async () => {
    let calls = 0;
    await rig({ add: async () => { calls++; throw new HttpError(422); }, distill: skippedDistill },
      async (outbox, cwd) => {
        const job = oldJob(cwd);
        await outbox.saveJob(kind, job);
        await outbox.flush();
        outbox.kick();
        await outbox.flush();
        assert.equal(calls, 1);
        assert.equal((await outbox.list(kind)).length, 0);
        assert.equal((await readdir(outbox.options.spoolDir)).filter(name => name.endsWith(".held")).length, 1);
        assert.ok(!(await readdir(outbox.receiptDir)).includes(job.key + ".json"));
      });
  });
}
