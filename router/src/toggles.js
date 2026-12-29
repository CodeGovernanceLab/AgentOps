import { displayLine } from "./telegram_api.js";

// One durable alarm shared by all successful, noted Builder ops requests.
const WINDOW = 600_000;

export function toggleReceipt(p, env) {
  const c = p.comment;
  const bot = (s) => String(s || "").toLowerCase().replace(/\[bot\]$/, "");
  if (p.action !== "created" || !c?.id || p.issue?.pull_request || !p.issue?.number) return null;
  if (c.user?.type !== "Bot" || bot(c.user.login) !== bot(env.COORDINATOR_LOGIN || "cgl-agent-coordinator")) return null;
  const author = p.issue.user;
  if (author?.type !== "Bot" || !String(env.BUILDER_LOGIN || "").split(/[\s,]+/).some(x => bot(x) === bot(author.login))) return null;
  const match = String(c.body || "").match(/^Autoland:\n[\s\S]*\n<!-- agentops-ops (\{.*\}) -->$/);
  if (!match) return null;
  let data;
  try { data = JSON.parse(match[1]); } catch { return null; }
  if (!data?.note?.trim() || !Array.isArray(data.toggles)) return null;
  const actions = data.toggles.filter(([op, wf]) =>
    ["enable", "disable"].includes(op) && /^[\w.-]+\.ya?ml$/.test(wf));
  if (!actions.length) return null;
  return { id: c.id, ref: p.repository.full_name + "#" + p.issue.number, actions, note: data.note };
}

export function toggleSummary(receipts, zh) {
  const actions = receipts.flatMap(r => r.actions);
  const disabled = actions.filter(([op]) => op === "disable").length;
  const enabled = actions.length - disabled;
  const lines = [zh ? "🧹 工作流开关已更新" : "🧹 Workflow settings updated", ""];
  if (disabled) lines.push(zh ? `已停用：${disabled} 个` : `Disabled: ${disabled}`);
  if (enabled) lines.push(zh ? `已启用：${enabled} 个` : `Enabled: ${enabled}`);
  const sharedNote = receipts.every(r => r.note === receipts[0].note);
  const note = r => displayLine(r.note.replace(/⚠️?/gu, ""), 60);
  for (const r of receipts.slice(0, 8)) {
    const ref = r.ref.split("/").pop().replace("#", " #");
    lines.push("· " + ref + (sharedNote ? "" : " " + note(r)));
  }
  if (receipts.length > 8) lines.push(zh ? `另 ${receipts.length - 8} 个` : `+${receipts.length - 8} more`);
  if (sharedNote && receipts.length) lines.push((zh ? "原因：" : "Reason: ") + note(receipts[0]));
  return lines.join("\n");
}

// Everything in this object shares one alarm, so a later time never replaces an earlier one.
export async function armBy(storage, at) {
  const alarm = await storage.getAlarm();
  if (!alarm || alarm > at) await storage.setAlarm(at);
}

export async function queueToggle(storage, receipt, now) {
  const end = (Math.floor(now / WINDOW) + 1) * WINDOW;
  const key = "ops:" + end;
  const pending = await storage.get(key) || {};
  pending[receipt.id] = receipt;
  await storage.put(key, pending);
  await armBy(storage, end);
  return { ok: true };
}

export async function flushToggles(storage, now, send) {
  const windows = await storage.list({ prefix: "ops:" });
  for (const [key, entries] of windows) {
    const end = Number(key.slice(4));
    if (end > now) {
      await armBy(storage, end);
      break;
    }
    await send(Object.values(entries));
    await storage.delete(key);
  }
}
