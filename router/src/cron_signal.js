// Consecutive-failure counting for the router's own cron jobs.
//
// Successive cron runs may use different Worker isolates, so the counters live in the
// Durable Object. Module memory is only the fallback when no store is bound or it fails.
import { batchStoreClient } from "./batch_store.js";
import { stepSignal } from "./signal_step.js";

const memory = new Map();

export function resetRuntimeAlertState() {
  memory.clear();
}

export async function evaluateCronSignal(env, key, failed, nowMs = Date.now(), threshold = 2) {
  try {
    const store = batchStoreClient(env);
    if (store) return await store.call("signal", { key, failed, nowMs, threshold });
  } catch (err) {
    console.error("cron signal store failed:", String(err));
  }
  const { state, result } = stepSignal(memory.get(key), failed, nowMs, threshold);
  memory.set(key, state);
  return result;
}
