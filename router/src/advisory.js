import { dispatchAll } from "./github.js";
import { SHA, trustedComment } from "./owner_evidence.js";

// Match the state and the first summary line emitted together by save_state.
// ai_wait_noted alone persists after the wait ends.
const WAIT = /^<!-- agentops-state (\{[^\n]*\}) -->\n\*\*Autoland:\*\* waiting: advisory AI review window \(\d+m max; until (\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ)\)(?:\n|$)/;
const DAY = 86_400_000;

function allowed(env, repo) {
  if (!/^[\w.-]+\/[\w.-]+$/.test(repo)) return false;
  const owner = repo.split("/")[0].toLowerCase();
  return String(env.ALLOWED_OWNERS || "").toLowerCase().split(/[\s,]+/).includes(owner);
}

export function advisoryWait(env, { action, repository, issue, comment }) {
  const repo = repository?.full_name;
  if (!["created", "edited"].includes(action) || !issue?.pull_request || issue.state !== "open") return null;
  if (!Number.isSafeInteger(issue.number) || issue.number < 1 || !allowed(env, repo)) return null;
  if (!trustedComment(env, comment)) return null;
  const wait = parseWait(comment.body, Date.now());
  return wait && { repo, ref: String(issue.number), ...wait };
}

function parseWait(body, now) {
  const match = WAIT.exec(body);
  if (!match) return null;
  let state;
  try { state = JSON.parse(match[1]); } catch { return null; }
  const head = state._head;
  if (!SHA.test(head) || state.ai_head !== head || state.ai_wait_noted !== head) return null;
  const since = Date.parse(state.ai_since), deadline = Date.parse(match[2]);
  if (!(deadline > since && deadline <= since + 30 * DAY) || since > now + 60_000) return null;
  if (deadline < now - DAY) return null;
  return { head, since, deadline };
}

// Each PR has its own instance of the existing namespace. One record doubles
// as a receipt, so replayed edits cannot restart a completed or exhausted wait.
export async function queueAdvisory(storage, wait) {
  const old = await storage.get("advisory");
  const extended = old && old.head === wait.head && old.since === wait.since && wait.deadline > old.deadline;
  if (old && old.since >= wait.since && !extended) return { queued: false };
  await Promise.all([
    storage.put("advisory", { ...wait, attempts: 0 }),
    storage.setAlarm(Math.max(Date.now(), wait.deadline)),
  ]);
  return { queued: true };
}

export async function wakeAdvisory(storage, env, wait, now) {
  if (wait.done || wait.attempts >= 3 || now > wait.deadline + DAY || !allowed(env, wait.repo)) return;
  if (now < wait.deadline) return storage.setAlarm(wait.deadline);
  const next = { ...wait, attempts: wait.attempts + 1 };
  await storage.put("advisory", next);
  try {
    // Same targeted workflow as a signed PR event. Autoland evaluates the
    // current PR and all gates again using its own Coordinator identity.
    await dispatchAll(env, [{ repo: wait.repo, ref: wait.ref }]);
  } catch {
    console.warn("Advisory re-evaluation dispatch failed");
    if (next.attempts < 3) await storage.setAlarm(now + next.attempts * 60_000);
    return;
  }
  await storage.put("advisory", { ...next, done: true });
}
