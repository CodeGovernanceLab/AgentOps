// Durable Object state machine for one-time trust-root `.github/` push permits.
// Bound strictly to (repo, branch, 40-char head_sha), short TTL, single-use.

const KEY_PREFIX = "permit:";
const DEFAULT_TTL_SEC = 600; // 10 minutes
const CONFIRM_WINDOW_SEC = 300; // 5 minutes
const SHA_RE = /^[0-9a-f]{40}$/;

function keyOf(id) {
  return KEY_PREFIX + id;
}

function validTarget(args) {
  return Boolean(
    args
    && /^[\w.-]+\/[\w.-]+$/.test(String(args.repo || ""))
    && typeof args.branch === "string" && args.branch.length > 0 && args.branch !== "main" && args.branch !== "master"
    && SHA_RE.test(String(args.head_sha || ""))
  );
}

export async function permitTransition(storage, args) {
  const { op, now = Math.floor(Date.now() / 1000) } = args || {};

  if (op === "request") {
    if (!validTarget(args) || !Array.isArray(args.paths) || args.paths.length === 0) {
      return { ok: false, error: "invalid_request" };
    }
    const id = crypto.randomUUID().replaceAll("-", "").slice(0, 20);
    const ttl = Number.isSafeInteger(args.ttl) && args.ttl > 0 && args.ttl <= 900 ? args.ttl : DEFAULT_TTL_SEC;
    const record = {
      id,
      ver: 1,
      stage: "pending",
      repo: args.repo,
      branch: args.branch,
      head_sha: args.head_sha,
      paths: args.paths.slice(0, 20).map(String),
      adds_push_trigger: Boolean(args.adds_push_trigger),
      chat: String(args.chat || ""),
      exp: now + ttl,
      messageId: undefined,
    };
    await storage.put(keyOf(id), record);
    return { ok: true, record };
  }

  const record = args?.id ? await storage.get(keyOf(args.id)) : null;
  if (!record) return { ok: false, error: "not_found" };

  if (op === "sent") {
    if (record.ver !== args.ver || record.stage !== "pending") return { ok: false, error: "stale" };
    const next = { ...record, messageId: args.messageId };
    await storage.put(keyOf(record.id), next);
    return { ok: true, record: next };
  }

  if (op === "consume") {
    if (record.stage !== "approved") return { ok: false, error: record.stage === "used" ? "already_used" : "not_approved" };
    if (now > record.exp) return { ok: false, error: "expired" };
    if (record.repo !== args.repo || record.branch !== args.branch || record.head_sha !== args.head_sha) {
      return { ok: false, error: "binding_mismatch" };
    }
    const used = { ...record, ver: record.ver + 1, stage: "used", used_at: now };
    await storage.put(keyOf(record.id), used);
    return { ok: true, record: used };
  }

  // Telegram callback ops: a (step 1 tap), A (step 2 confirm), x (cancel)
  if (record.ver !== args.ver) return { ok: false, error: "stale" };
  if (record.chat && args.chat && record.chat !== String(args.chat)) return { ok: false, error: "chat_mismatch" };
  if (record.messageId && args.messageId && record.messageId !== args.messageId) return { ok: false, error: "message_mismatch" };
  if (now > record.exp) {
    const expired = { ...record, ver: record.ver + 1, stage: "expired" };
    await storage.put(keyOf(record.id), expired);
    return { ok: false, error: "expired", record: expired };
  }

  const next = { ...record, ver: record.ver + 1 };
  if (op === "a" && record.stage === "pending") {
    const confirm = { ...next, stage: "confirm", until: Math.min(record.exp, now + CONFIRM_WINDOW_SEC) };
    await storage.put(keyOf(record.id), confirm);
    return { ok: true, record: confirm };
  }
  if (op === "x" && (record.stage === "pending" || record.stage === "confirm")) {
    const cancelled = { ...next, stage: "cancelled" };
    await storage.put(keyOf(record.id), cancelled);
    return { ok: true, record: cancelled };
  }
  if (op === "A" && record.stage === "confirm") {
    if (now > record.until) {
      const reset = { ...next, stage: "pending", expired: true };
      await storage.put(keyOf(record.id), reset);
      return { ok: true, record: reset };
    }
    const approved = { ...next, stage: "approved", approved_at: now };
    await storage.put(keyOf(record.id), approved);
    return { ok: true, record: approved };
  }
  return { ok: false, error: "invalid_transition" };
}
