// State of the stop switch for automatic merging, kept in the Durable Object.
// Stages: running, paused, confirm (still paused, waiting for the second tap to go on).

const KEY = "merge_switch";
const CONFIRM_MS = 300_000;

const NEXT = {
  r: { from: ["paused"], stage: "confirm" },
  R: { from: ["confirm"], stage: "running" },
  x: { from: ["confirm"], stage: "paused" },
};

function step(current, a) {
  // Stopping works from any stage and from an old message too.
  if (a.op === "p") return { stage: "paused" };
  const next = NEXT[a.op];
  if (!next || a.ver !== current.ver || !next.from.includes(current.stage)) return null;
  return { stage: next.stage, confirm_until: a.op === "r" ? a.nowMs + CONFIRM_MS : 0 };
}

export async function switchTransition(storage, a) {
  const saved = await storage.get(KEY) || { stage: "running", ver: 1 };
  const late = saved.stage === "confirm" && a.nowMs > saved.confirm_until;
  const current = late ? { ...saved, stage: "paused", ver: saved.ver + 1 } : saved;
  if (late) await storage.put(KEY, current);
  if (a.op === "read") return current;
  if (a.op === "sent") {
    const next = { ...current, message_id: a.messageId };
    await storage.put(KEY, next);
    return next;
  }
  const change = step(current, a);
  if (!change) return { ...current, accepted: false };
  const next = { ...current, ...change, ver: current.ver + 1 };
  await storage.put(KEY, next);
  return { ...next, accepted: true, resumed: a.op === "R" };
}
