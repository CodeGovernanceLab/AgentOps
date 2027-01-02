// Telegram batch approval card: ONE card for two or more READY pull requests, RED or YELLOW.
//
// READY = decision card already sent only after green CI (#118), every required check green except the
// approval gate, no hold, and the Owner has not approved the current head. Nothing here widens approval:
// the batch only stores references (repo, pr, full head sha, org); on confirm EACH item is re-read from
// GitHub and validated just before its own `owner-approved` write (same helper as the single card), so
// stale data can never be approved. State lives in the batch store (see batch_store.js).

import { MAX_BATCH_ITEMS, batchStoreClient } from "./batch_store.js";
import { coordinatorReadToken } from "./github.js";
import {
  addOwnerApprovedLabel,
  clip,
  displayLine,
  constantTimeEqual,
  ghPat,
  parseDecisionMeta,
  resolveLocale,
  resolveOwnerPat,
  tgApi,
} from "./telegram.js";
import { closedText, withStatus } from "./pr_state.js";
import { expiredAsCancel, restoredText } from "./expired_confirm.js";

const enc = new TextEncoder();
const INITIAL_TTL_SEC = 72 * 3600;
const CONFIRM_TTL_SEC = 5 * 60;
const CALLBACK_MAX_BYTES = 64;
const HOLD_LABEL = "do-not-merge/hold";
const OWNER_LABEL = "owner-approved";
// A tap that ended with one of these is settled. Everything else gets a new card.
const FINAL_REASONS = new Set(["org_not_allowed", "no_pat", "closed", "head_changed", "hold", "already_approved", "resolved", "deploy"]);
const PASSING_CONCLUSIONS = new Set(["success", "neutral", "skipped"]);
const APPROVAL_GATE_NAMES = new Set([
  "risk-gate",
  "clearing-label",
  "evaluate pr governance",
  "record the head a clearing label was added to",
  "pr risk gate",
  "owner-approval",
  "owner approval",
]);
const APPROVAL_WAIT_RE = /\b(?:needs|requires|waiting for|awaiting|missing)\s+`?owner-approved`?\b|\bneeds\s+owner(?:\s+approval)?\b/i;

const COPY = {
  en: {
    title: (n) => `Batch approval · ${n} PR${n === 1 ? "" : "s"}`,
    btnAll: (n) => `✅ Approve all ${n}`,
    btnSkip: (ref) => `Skip ${ref}`,
    btnConfirm: (n) => `✅ Confirm approve ${n}`,
    btnCancel: "Cancel",
    confirmEffect: (n) => `Next step: Confirm all ${n} within 5 min`,
    skippedMark: "Skipped",
    releases: " · goes live after the merge",
    resultHeader: (n, total) => `${n ? "✅" : "⚠️"} Batch result · ${n} of ${total} approved`,
    resultStatus: n => n ? "Status: Approved PRs merge after checks pass" : "Status: No PRs approved",
    approved: (ref, sha) => `· ${ref} Approved · ${sha}`,
    batchApproved: "✅ Approved in batch, awaiting checks",
    skipped: (ref, why) => `· ${ref} Skipped: ${why}`,
    reasons: {
      deploy: "merging releases it, which this card did not say",
      closed: "PR is no longer open",
      head_changed: "head changed since this card",
      resolved: "no longer awaiting review",
      hold: "on hold",
      ci_not_green: "CI is not green",
      already_approved: "already owner-approved",
      org_not_allowed: "organization not allowed",
      no_pat: "no approval PAT for this organization",
      api_error: "GitHub API error",
      write_failed: "approval write failed",
      pat_no_access: "the approval token does not cover this repository; add it in the token's settings, tapping again does not help",
    },
    allSkipped: "All items were skipped; nothing approved.",
    toastStep2: "Review the list and click Confirm within 5 minutes.",
    toastCancelled: "Cancelled.",
    toastDone: "Done.",
    complete: "✅ Batch complete, no action needed",
    toastSkipped: "Removed from this batch.",
    errExpired: "Button expired. Wait for the next card.",
    errBadToken: "Invalid or tampered callback signature.",
    errUsed: "This batch was already used; nothing was done.",
    errNotFound: "Batch not found; nothing was done.",
    errStale: "The batch changed; the card was refreshed. Review and tap again.",
  },
  zh: {
    title: (n) => `批量审批 · ${n} 个 PR 待批`,
    btnAll: (n) => `✅ 全部批准 ${n} 个`,
    btnSkip: (ref) => `跳过 ${ref}`,
    btnConfirm: (n) => `✅ 确认批准 ${n} 个`,
    btnCancel: "取消",
    confirmEffect: (n) => `下一步：5 分钟内确认批准这 ${n} 项`,
    skippedMark: "已跳过",
    releases: " · 合并后会上线",
    resultHeader: (n, total) => `${n ? "✅" : "⚠️"} 批量审批 · 已批准 ${n}/${total} 项`,
    resultStatus: n => n ? "状态：已批准项待检查通过后自动合并" : "状态：本次未批准任何 PR",
    approved: (ref, sha) => `· ${ref} 已批准 · ${sha}`,
    batchApproved: "✅ 已在批量中批准，等待检查",
    skipped: (ref, why) => `· ${ref} 已跳过：${why}`,
    reasons: {
      deploy: "合并后会上线，但卡片上没有写明",
      closed: "PR 已关闭",
      head_changed: "已有新提交",
      resolved: "已无需审批",
      hold: "已暂缓",
      ci_not_green: "检查未全部通过",
      already_approved: "已经批准",
      org_not_allowed: "组织不在允许范围",
      no_pat: "未配置审批令牌",
      api_error: "GitHub API 出错",
      write_failed: "写入审批失败",
      pat_no_access: "审批令牌没有包含这个仓库，要先在令牌设置里加上，重复点没有用",
    },
    allSkipped: "全部条目都被跳过，没有批准任何 PR。",
    toastStep2: "请核对清单，5 分钟内点击确认生效。",
    toastCancelled: "已取消。",
    toastDone: "已完成。",
    complete: "✅ 本批已处理，无需操作",
    toastSkipped: "已从本批移除。",
    errExpired: "按钮已过期，请等待下一张卡片。",
    errBadToken: "回调签名无效，已拒绝。",
    errUsed: "这一批已经处理过，未做任何操作。",
    errNotFound: "找不到这一批，未做任何操作。",
    errStale: "这一批已变化，卡片已刷新，请核对后重新点击。",
  },
};

function hex(buf) {
  return [...new Uint8Array(buf)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

function shortSha(sha) {
  return String(sha || "").slice(0, 7);
}

function orgOf(repo) {
  return String(repo || "").split("/")[0].toLowerCase();
}

// ---- signed callback: b1:<op>:<batchId>:<ver36>:<exp36>:<mac16> (<= 45 bytes, limit is 64) ----
export async function signBatchCallback(secret, op, id, ver, expSec) {
  const key = await crypto.subtle.importKey("raw", enc.encode(secret), { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  const msg = `b1|${op}|${id}|${Number(ver)}|${Number(expSec)}`;
  const mac = hex(await crypto.subtle.sign("HMAC", key, enc.encode(msg))).slice(0, 16);
  const token = `b1:${op}:${id}:${Number(ver).toString(36)}:${Number(expSec).toString(36)}:${mac}`;
  if (enc.encode(token).length > CALLBACK_MAX_BYTES) throw new Error("batch callback_data exceeds 64 bytes");
  return token;
}

export async function verifyBatchCallback(secret, token, nowSec = Math.floor(Date.now() / 1000)) {
  const parts = String(token || "").split(":");
  if (parts[0] !== "b1" || parts.length !== 6) return { ok: false, error: "bad_token" };
  const [, op, id, ver36, exp36, mac] = parts;
  if (!/^(?:a|A|x|s[0-9])$/.test(op) || !/^[0-9a-f]{12}$/.test(id) || !/^[0-9a-z]{1,6}$/.test(ver36)
    || !/^[0-9a-z]+$/.test(exp36) || !/^[0-9a-f]{16}$/.test(mac)) {
    return { ok: false, error: "bad_token" };
  }
  const ver = parseInt(ver36, 36);
  const expSec = parseInt(exp36, 36);
  if (!Number.isSafeInteger(ver) || !Number.isSafeInteger(expSec)) return { ok: false, error: "bad_token" };
  const expected = await signBatchCallback(secret, op, id, ver, expSec);
  if (!constantTimeEqual(token, expected)) return { ok: false, error: "bad_token" };
  if (nowSec > expSec) return { ok: false, error: "expired", op, id, ver, expSec };
  return { ok: true, op, id, ver, expSec };
}

function newBatchId() {
  const b = new Uint8Array(6);
  crypto.getRandomValues(b);
  return [...b].map((x) => x.toString(16).padStart(2, "0")).join("");
}

// ---- live READY validation (used when forming a batch and again right before each approval write) ----
function isApprovalGateName(name) {
  const low = String(name || "").trim().toLowerCase();
  return Boolean(low) && (APPROVAL_GATE_NAMES.has(low) || low.includes("risk-gate") || low.includes("owner-approv") || low.includes("owner_approv"));
}

export function evaluateLiveCi(runsData, statusData, required = []) {
  if (!runsData || !Array.isArray(runsData.check_runs) || !statusData || !Array.isArray(statusData.statuses)) return false;
  if (Number(runsData.total_count) > runsData.check_runs.length) return false; // fail closed on truncated lists
  if (Number(statusData.total_count) > statusData.statuses.length) return false;
  const latest = new Map();
  for (const r of runsData.check_runs) {
    const name = String(r?.name || "");
    const prev = latest.get(name);
    if (!prev || Number(r.id) >= Number(prev.id)) latest.set(name, r);
  }
  let evidence = 0;
  for (const r of latest.values()) {
    const text = `${r.output?.title || ""} ${r.output?.summary || ""}`;
    if (isApprovalGateName(r.name) || APPROVAL_WAIT_RE.test(text)) continue;
    evidence += 1;
    if (r.status !== "completed" || !PASSING_CONCLUSIONS.has(String(r.conclusion || ""))) return false;
  }
  for (const s of statusData.statuses) {
    if (isApprovalGateName(s?.context) || APPROVAL_WAIT_RE.test(String(s?.description || ""))) continue;
    evidence += 1;
    if (s.state !== "success") return false;
  }
  const contexts = new Set([...latest.keys(), ...statusData.statuses.map(s => s.context)]);
  return evidence > 0 && required.every(name => contexts.has(name));
}

// Newest agentops-decision marker for this head (deploy flag). null = unreadable (fail closed).
async function latestDecisionMarker(read, item) {
  let found = { deploy: false };
  for (let page = 1; page <= 10; page++) {
    const res = await read(`/repos/${item.repo}/issues/${item.pr}/comments?per_page=100&page=${page}`, "batch_comments");
    if (!res.ok || !Array.isArray(res.data)) return null;
    for (const c of res.data) {
      const meta = parseDecisionMeta(c?.body);
      if (meta && meta.pr === item.pr && meta.repo === item.repo && meta.head_sha === String(item.head).toLowerCase()) found = { deploy: meta.deploy };
    }
    if (res.data.length < 100) return found;
  }
  return null;
}

// Returns {ok:true} or {ok:false, reason} with reason one of COPY.reasons keys. The reason "deploy" means:
// ready, but merging releases it and the item does not say so.
export async function validateReadyPr(fetchImpl, pat, item, locale = "en", env = null) {
  let readToken;
  const fallbackToken = () => (readToken ||= coordinatorReadToken(env, item.repo, fetchImpl));
  const read = async (path, op) => {
    let res = await ghPat(fetchImpl, "GET", path, pat, undefined, op);
    if (!res.ok && (res.status === 403 || res.status === 404)) {
      const token = await fallbackToken();
      if (token) res = await ghPat(fetchImpl, "GET", path, token, undefined, op + "_read");
    }
    return res;
  };
  const live = await read(`/repos/${item.repo}/pulls/${item.pr}`, "batch_pr_get");
  if (!live.ok || !live.data) return { ok: false, reason: "api_error" };
  if (live.data.state !== "open" || live.data.merged || live.data.merged_at) {
    return { ok: false, reason: "closed", status: closedText(live.data, locale) };
  }
  if (live.data.draft) return { ok: false, reason: "hold" };
  if (String(live.data.head?.sha || "").toLowerCase() !== String(item.head).toLowerCase()) return { ok: false, reason: "head_changed" };
  const labels = (live.data.labels || []).map((l) => String(l?.name || "").toLowerCase());
  if (item.daily && !labels.includes("needs-human")) return { ok: false, reason: "resolved" };
  if (labels.includes(HOLD_LABEL)) return { ok: false, reason: "hold" };
  if (labels.includes(OWNER_LABEL) && !item.stale) return { ok: false, reason: "already_approved" };
  const deploy = labels.some((l) => /deploy/.test(l));
  const marker = await latestDecisionMarker(read, item);
  if (marker === null) return { ok: false, reason: "api_error" };

  const runs = await read(`/repos/${item.repo}/commits/${item.head}/check-runs?per_page=100`, "batch_check_runs");
  const status = await read(`/repos/${item.repo}/commits/${item.head}/status?per_page=100`, "batch_commit_status");
  if (!runs.ok || !status.ok) return { ok: false, reason: "api_error" };
  if (!evaluateLiveCi(runs.data, status.data, item.required)) return { ok: false, reason: "ci_not_green" };
  if ((deploy || marker.deploy) && !item.deploy) return { ok: false, reason: "deploy" };
  return { ok: true };
}

// ---- card rendering ----
export function batchItem(card, nowSec) {
  const { repo, pr, head_sha: head } = card.meta;
  return {
    key: repo + "#" + pr, repo, pr, head, org: orgOf(repo),
    heading: card.heading, summary: clip(card.summary || card.text.split("\n")[0], 110),
    risk: clip(card.risk || "", 90), daily: !!card.daily, quiet: !!card.silent, deploy: !!card.meta.deploy, tier: card.tier, required: card.required || [],
    ts: nowSec, exp: nowSec + INITIAL_TTL_SEC,
  };
}

function activeItems(batch) {
  return batch.items.map((it, index) => ({ it, index })).filter((x) => !x.it.skipped);
}

export function renderBatchText(batch, localeRaw, extra = []) {
  const t = COPY[resolveLocale(localeRaw)];
  const act = activeItems(batch);
  const zh = resolveLocale(localeRaw) === "zh";
  if (!act.length) return t.complete;
  if (batch.used) return extra.length ? extra.join("\n") : t.complete;
  const yellow = batch.items.every(it => it.tier === "YELLOW");
  const title = batch.expired ? (zh ? "⚠️ 批量审批已过期" : "⚠️ Batch expired")
    : (yellow ? "🟡 " : "🔴 ") + t.title(act.length);
  const lines = [title, ""];
  const risks = new Set(act.map(({ it }) => displayLine(it.risk)).filter(Boolean));
  const confirming = extra.length > 0;
  const worst = zh ? "最坏情况：" : "Worst case: ";
  for (const it of batch.items.slice(0, MAX_BATCH_ITEMS)) {
    const badge = !yellow && it.tier === "YELLOW" ? "🟡 " : "";
    const ref = "· " + it.repo.split("/").pop() + " #" + it.pr + " " + badge;
    if (it.skipped) lines.push(ref + (it.status || t.skippedMark));
    else {
      const risk = risks.size > 1 && it.risk ? " · " + worst + displayLine(it.risk) : "";
      lines.push(ref + displayLine(it.summary, 48) + (it.deploy ? t.releases : "") + risk + (confirming ? " · " + shortSha(it.head) : ""));
    }
  }
  const more = batch.items.length - MAX_BATCH_ITEMS;
  if (more > 0) lines.push(zh ? "另 " + more + " 个" : "+" + more + " more");
  if (risks.size <= 1) lines.push(worst + ([...risks][0] || (zh ? "未经审查的变更可能合入" : "Unreviewed changes could merge")));
  if (batch.expired) lines.push(zh ? "状态：无需操作" : "Status: No action needed");
  else if (confirming) lines.push(...extra);
  else lines.push(zh ? "下一步：核对差异，跳过暂缓项后批准其余项" : "Next step: Review each diff, skip any on hold and approve the rest");
  return lines.join("\n");
}

export async function buildBatchKeyboard(batch, secret, localeRaw, nowSec) {
  const t = COPY[resolveLocale(localeRaw)];
  if (batch.used || batch.expired) return { inline_keyboard: [] };
  const exp = nowSec + INITIAL_TTL_SEC;
  const rows = [];
  for (const { it, index } of activeItems(batch)) {
    rows.push([{ text: "PR #" + it.pr, url: "https://github.com/" + it.repo + "/pull/" + it.pr },
      { text: clip(t.btnSkip(`${it.repo.split("/").pop()} #${it.pr}`), 60), callback_data: await signBatchCallback(secret, `s${index}`, batch.id, batch.ver, exp) }]);
  }
  const n = activeItems(batch).length;
  if (n > 0) rows.push([{ text: t.btnAll(n), callback_data: await signBatchCallback(secret, "a", batch.id, batch.ver, exp) }]);
  return { inline_keyboard: rows };
}

// Callbacks and webhooks share the same serialized transition. The callback
// edits its own message separately, even when tracking is unavailable.
export async function updatePrCards(env, change, locale, fetchImpl, nowSec = Math.floor(Date.now() / 1000), sourceId) {
  const store = batchStoreClient(env);
  if (!store) return;
  const { cards, batches } = await store.call("pr_change", { ...change, nowSec });
  const chat = String(env.TELEGRAM_CHAT_ID || "").trim();
  const seen = new Set([String(sourceId)]);
  const edit = async (msg, text, reply_markup = { inline_keyboard: [] }) => {
    if (!chat || String(msg.chat_id) !== chat || seen.has(String(msg.message_id))) return;
    seen.add(String(msg.message_id));
    await tgApi(fetchImpl, env.TELEGRAM_BOT_TOKEN, "editMessageText", {
      chat_id: chat, message_id: msg.message_id, text, reply_markup, disable_web_page_preview: true,
    }).catch(() => console.warn("PR card edit failed"));
  };
  const approved = change.action === "labeled" && change.label === OWNER_LABEL && !change.batchApproved;
  for (const card of cards) {
    await edit(card, withStatus(card.text, change.status, approved ? change.head || card.head : undefined));
  }
  for (const b of batches) {
    const kb = !b.used && !b.expired && env.TELEGRAM_WEBHOOK_SECRET
      ? await buildBatchKeyboard(b, env.TELEGRAM_WEBHOOK_SECRET, locale, nowSec) : undefined;
    await edit(b, renderBatchText(b, locale), kb);
  }
}

// ---- forming / updating the batch when a READY card arrives ----
// Returns {handled:true} when the batch card was sent/updated, or when the card waits for others
// (`held`, see collect.js): the caller must NOT send the single card then. Otherwise {handled:false, afterSend(messageId)} so the single card can be remembered for later batching.
export async function maybeBatchCard(env, card, opts = {}) {
  const fetchImpl = opts.fetchImpl || fetch;
  const nowSec = opts.nowSec ?? Math.floor(Date.now() / 1000);
  const store = batchStoreClient(env);
  const secret = String(env.TELEGRAM_WEBHOOK_SECRET || "").trim();
  const meta = card?.meta;
  const none = { handled: false };
  if (!store || !secret || !meta || !card.isPr || !card.canApprove || !["RED", "YELLOW"].includes(card.tier)) return none;
  const org = orgOf(meta.repo);
  const owners = String(env.ALLOWED_OWNERS || "").split(/[\s,]+/).filter(Boolean).map((o) => o.toLowerCase());
  if (!owners.includes(org)) return none;
  const pat = resolveOwnerPat(env, meta.repo);
  if (!pat) return none;
  const locale = resolveLocale(opts.locale || env.TELEGRAM_LOCALE);
  const first = await validateReadyPr(fetchImpl, pat, { repo: meta.repo, pr: meta.pr, head: meta.head_sha, deploy: meta.deploy }, locale, env);
  if (first.reason === "closed") return { handled: false, closed: true };
  if (!first.ok && first.reason !== "deploy") return { ...none, reason: first.reason }; // not READY: single card
  const item = { ...batchItem(card, nowSec), deploy: !!meta.deploy || !first.ok };
  const added = await store.call("pool_add", { item, nowSec });
  if (!added.ok || added.skipped) return none;
  const afterSend = async (messageId) => {
    if (messageId) await store.call("pool_set_msg", { key: item.key, head: item.head, messageId, chatId: String(env.TELEGRAM_CHAT_ID || "") });
  };

  const own = added.items.find((it) => it.key === item.key) || item; // with the time of its first card
  const ready = [own];
  const stale = [];
  for (const other of added.items) {
    if (other.key === item.key) continue;
    const otherPat = resolveOwnerPat(env, other.repo);
    if (!owners.includes(other.org) || !otherPat) continue;
    const v = await validateReadyPr(fetchImpl, otherPat, other, locale, env);
    if (v.ok) ready.push(other);
    else if (v.reason === "deploy") ready.push({ ...other, deploy: true });
    else if (v.reason !== "api_error") stale.push(other.key);
  }
  if (stale.length) await store.call("pool_remove", { keys: stale });
  ready.sort((a, b) => (a.ts || 0) - (b.ts || 0) || String(a.key).localeCompare(String(b.key)));

  const token = String(env.TELEGRAM_BOT_TOKEN || "").trim();
  const chatId = String(env.TELEGRAM_CHAT_ID || "").trim();
  if (!token || !chatId) return { handled: false, afterSend };

  let active = (await store.call("batch_active", { nowSec })).batch;
  // A full batch stays as it is, and the next pull requests form another one.
  if (active?.items.length >= MAX_BATCH_ITEMS && !active.items.some((it) => it.key === item.key)) active = null;
  const others = ready.filter((it) => it.key !== item.key && (!it.batch || it.batch === active?.id));
  // With a card already on the Owner's screen, this one joins it at once. Otherwise it waits for others.
  const waitMs = opts.collected ? 0 : Math.max(0, Number(env.CARD_COLLECT_MINUTES) || 0) * 60_000;
  if (waitMs && !active && !others.some((it) => it.single_msg)) {
    const held = await store.call("pool_hold", { key: item.key, head: item.head, card: { ...card, live: undefined }, nowMs: nowSec * 1000, waitMs });
    if (held.ok) return { handled: true, held: true };
  }
  if (!active && !others.length) return { handled: false, afterSend };
  const members = [own, ...others].slice(0, MAX_BATCH_ITEMS).sort((a, b) => ready.indexOf(a) - ready.indexOf(b));

  let batch;
  if (active) {
    const up = await store.call("batch_upsert", { id: active.id, items: members, nowSec });
    if (!up.ok) return { handled: false, afterSend };
    batch = up.batch;
    if (!batch.items.some((it) => it.key === item.key)) return { handled: false, afterSend }; // the batch is full
    if (!up.changed && batch.message_id) return { handled: true, batch };
  } else {
    const created = await store.call("batch_create", {
      batch: { id: newBatchId(), items: members, exp: nowSec + INITIAL_TTL_SEC },
      nowSec,
    });
    if (!created.ok) return { handled: false, afterSend };
    batch = created.batch;
  }

  await publishBatch(env, store, batch, locale, nowSec, fetchImpl);
  await store.call("pool_release", { keys: batch.items.map((it) => it.key), batch: batch.id });
  // Remove single-card buttons only once the replacement has been delivered.
  for (const it of batch.items) {
    const old = added.items.find((x) => x.key === it.key);
    if (old?.single_msg && String(old.single_chat) === chatId) {
      try {
        await tgApi(fetchImpl, token, "editMessageReplyMarkup", {
          chat_id: chatId, message_id: old.single_msg, reply_markup: { inline_keyboard: [] },
        });
      } catch { console.warn("PR card edit failed"); }
    }
  }
  return { handled: true, batch };
}

export async function dailyBatch(env, store, items, locale, nowSec, fetchImpl) {
  const created = await store.call("batch_create", {
    batch: { id: newBatchId(), items, daily: true, exp: nowSec + INITIAL_TTL_SEC }, nowSec,
  });
  if (!created.ok) throw new Error("batch create failed");
  await publishBatch(env, store, created.batch, locale, nowSec, fetchImpl);
}

async function publishBatch(env, store, batch, locale, nowSec, fetchImpl) {
  const { TELEGRAM_BOT_TOKEN: token, TELEGRAM_WEBHOOK_SECRET: secret, TELEGRAM_CHAT_ID: chatId } = env;
  const text = renderBatchText(batch, locale);
  const markup = await buildBatchKeyboard(batch, secret, locale, nowSec);
  const quiet = activeItems(batch).every(({ it }) => it.quiet);
  const current = chatId && batch.message_id && String(batch.chat_id) === String(chatId);
  // An edit makes no sound, so an urgent pull request joining a silent batch gets a new message.
  const alert = current && batch.quiet && !quiet;
  let edited = false;
  if (current && !alert) {
    try {
      await tgApi(fetchImpl, token, "editMessageText", {
        chat_id: chatId, message_id: batch.message_id, text, disable_web_page_preview: true, reply_markup: markup,
      });
      edited = true;
    } catch { console.warn("Batch refresh failed"); }
  }
  if (!edited && !batch.used && activeItems(batch).length) {
    const sent = await tgApi(fetchImpl, token, "sendMessage", { chat_id: chatId, text, disable_web_page_preview: true, disable_notification: quiet, reply_markup: markup });
    const saved = await store.call("batch_set_msg", { id: batch.id, chatId, messageId: sent.result.message_id, quiet });
    if (alert) {
      await tgApi(fetchImpl, token, "editMessageText", {
        chat_id: chatId, message_id: batch.message_id, reply_markup: { inline_keyboard: [] },
        text: resolveLocale(locale) === "zh" ? "🔄 已并入新的批量审批，请查看最新卡片" : "🔄 Moved to a new batch. Check the latest card.",
      }).catch(() => console.warn("Batch refresh failed"));
    }
    // An approval can arrive while Telegram is returning the initial receipt.
    const latest = saved.batch;
    if (latest && latest.ver !== batch.ver) {
      await tgApi(fetchImpl, token, "editMessageText", {
        chat_id: chatId, message_id: sent.result.message_id, text: renderBatchText(latest, locale),
        reply_markup: await buildBatchKeyboard(latest, secret, locale, nowSec), disable_web_page_preview: true,
      }).catch(() => console.warn("Batch refresh failed"));
    }
  }
}

async function showBatchConfirmation(batch, locale, secret, nowSec, edit) {
  const n = activeItems(batch).length;
  if (!n) return false;
  const t = COPY[locale];
  const { id, ver } = batch;
  const confirmExp = nowSec + CONFIRM_TTL_SEC;
  await edit(renderBatchText(batch, locale, [t.confirmEffect(n)]), {
    inline_keyboard: [[
      { text: t.btnConfirm(n), callback_data: await signBatchCallback(secret, "A", id, ver, confirmExp) },
      { text: t.btnCancel, callback_data: await signBatchCallback(secret, "x", id, ver, confirmExp) },
    ]],
  });
  return true;
}

// One item of a confirmed batch: re-read the PR, validate it and only then write. The batch store runs this
// for each item as its own request, because one request allows too few outside calls for a full batch.
export async function approveBatchItem(env, item, { locale, nowSec, sourceId, fetchImpl }) {
  const owners = String(env.ALLOWED_OWNERS || "").split(/[\s,]+/).filter(Boolean).map((o) => o.toLowerCase());
  if (!owners.includes(orgOf(item.repo))) return { reason: "org_not_allowed" };
  const pat = resolveOwnerPat(env, item.repo);
  if (!pat) return { reason: "no_pat" };
  const v = await validateReadyPr(fetchImpl, pat, item, locale, env);
  if (!v.ok) return { reason: v.reason, status: v.status };
  const res = await addOwnerApprovedLabel(fetchImpl, pat, item.repo, item.pr);
  // Reading falls back to the Coordinator, writing cannot: a new repository missing in the token shows only here.
  if (!res.ok) return { reason: [403, 404].includes(res.status) ? "pat_no_access" : "write_failed" };
  const change = { key: item.key, head: item.head, action: "labeled", label: OWNER_LABEL,
    batchApproved: true, status: COPY[locale].batchApproved };
  await updatePrCards(env, change, locale, fetchImpl, nowSec, sourceId)
    .catch(() => console.warn("Batch approval card sync failed"));
  return { approved: true };
}

// ---- callbacks ----
export async function handleBatchCallback({ cb, env, fetchImpl, nowSec, secret, locale, owners, answer, edit }) {
  const t = COPY[locale];
  const ok = () => new Response("ok\n", { status: 200 });
  const token = await verifyBatchCallback(secret, cb.data, nowSec);
  const verified = expiredAsCancel(token, nowSec) || token;
  if (!verified.ok) {
    await answer(verified.error === "expired" ? t.errExpired : t.errBadToken, true);
    return ok();
  }
  const store = batchStoreClient(env);
  if (!store) {
    await answer(t.errNotFound, true);
    return ok();
  }
  const { op, id, ver } = verified;
  const refuse = async (res) => {
    if (res.error === "used") await answer(t.errUsed, true);
    else if (res.error === "expired") await answer(t.errExpired, true);
    else if (res.error === "stale_ver" && res.batch) {
      await edit(renderBatchText(res.batch, locale), await buildBatchKeyboard(res.batch, secret, locale, nowSec));
      await answer(t.errStale, true);
    } else await answer(t.errNotFound, true);
    return ok();
  };

  if (op === "x") {
    const got = await store.call("batch_get", { id, nowSec });
    if (!got.ok) return refuse(got);
    await edit(renderBatchText(got.batch, locale), await buildBatchKeyboard(got.batch, secret, locale, nowSec));
    await answer(verified.restored ? restoredText(locale) : t.toastCancelled, Boolean(verified.restored));
    return ok();
  }

  if (/^s[0-9]$/.test(op)) {
    const res = await store.call("batch_skip", { id, index: Number(op.slice(1)), ver, nowSec });
    if (!res.ok) return refuse(res);
    await edit(renderBatchText(res.batch, locale), await buildBatchKeyboard(res.batch, secret, locale, nowSec));
    await answer(t.toastSkipped);
    return ok();
  }

  if (op === "a") {
    const got = await store.call("batch_get", { id, nowSec });
    if (!got.ok) return refuse(got);
    if (got.batch.ver !== ver) return refuse({ ok: false, error: "stale_ver", batch: got.batch });
    if (!await showBatchConfirmation(got.batch, locale, secret, nowSec, edit)) return refuse({ ok: false, error: "not_found" });
    await answer(t.toastStep2);
    return ok();
  }
  if (op === "A") {
    // Atomic one-shot claim: a replay or a concurrent double confirm gets used/stale and writes nothing.
    const claim = await store.call("batch_claim", { id, ver, nowSec });
    if (!claim.ok) return refuse(claim);
    const lines = [];
    const retry = [];
    let approved = 0;
    const results = await Promise.all(claim.items.map((item) => store.call("approve_item", {
      id, key: item.key, locale, nowSec, sourceId: cb.message.message_id,
    }).catch(() => ({ reason: "api_error" }))));
    for (const [i, item] of claim.items.entries()) {
      const res = results[i];
      const ref = `${item.repo.split("/").pop()} #${item.pr}`;
      if (res.approved) {
        approved += 1;
        lines.push(t.approved(ref, shortSha(item.head)));
        continue;
      }
      lines.push(t.skipped(ref, res.status || t.reasons[res.reason] || t.reasons.api_error));
      if (!FINAL_REASONS.has(res.reason)) retry.push(item);
    }
    await store.call("pool_remove", { keys: claim.items.map(i => i.key), heads: claim.items.map(i => i.head) });
    lines.push(t.resultStatus(approved));
    const base = renderBatchText(claim.batch, locale, [t.resultHeader(approved, claim.items.length), "", ...lines]);
    await edit(base, { inline_keyboard: [] }).catch(() => console.warn("Batch result edit failed"));
    // GitHub was not reachable, or a check was not green at this moment: nobody else sends their card again.
    if (retry.length) {
      await dailyBatch(env, store, retry, locale, nowSec, fetchImpl).catch(() => console.warn("Batch retry card not sent"));
    }
    await answer(approved ? t.toastDone : t.allSkipped, !approved);
  }
  return ok();
}
