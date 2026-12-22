import test from "node:test";
import assert from "node:assert/strict";
import { BatchStoreCore } from "../src/batch_store.js";
import { evaluateCronSignal, resetRuntimeAlertState } from "../src/cron_signal.js";

const T0 = Date.parse("2026-12-22T01:00:00Z");
const HALF_HOUR = 30 * 60 * 1000;

function storeEnv(broken = false) {
  const data = new Map();
  const core = new BatchStoreCore({ get: async k => data.get(k), put: async (k, v) => { data.set(k, structuredClone(v)); } });
  const fetch = async (_url, init) => {
    if (broken) return new Response("", { status: 500 });
    const { op, args } = JSON.parse(init.body);
    return Response.json(await core.call(op, args));
  };
  return { APPROVAL_BATCH_STORE: { idFromName: n => n, get: () => ({ fetch }) } };
}

async function run(env, outcomes, between = () => {}) {
  const actions = [];
  for (const [i, failed] of outcomes.entries()) {
    actions.push((await evaluateCronSignal(env, "job", failed, T0 + i * HALF_HOUR)).action);
    between();
  }
  return actions;
}

test("failures are counted across Worker isolates, alert once a day and recover once", async () => {
  const got = await run(storeEnv(), [true, true, true, false, false], resetRuntimeAlertState);
  assert.deepEqual(got, ["suppress", "alert", "suppress", "recover", "suppress"]);
});

test("one failure between successes never alerts", async () => {
  assert.deepEqual(await run(storeEnv(), [true, false, true, false]), ["suppress", "suppress", "suppress", "suppress"]);
});

test("without a working store the counters stay in memory", async () => {
  for (const env of [{}, storeEnv(true)]) {
    resetRuntimeAlertState();
    assert.deepEqual(await run(env, [true, true, false]), ["suppress", "alert", "recover"]);
  }
  resetRuntimeAlertState();
});
