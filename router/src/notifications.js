import { batchStoreClient, MAX_BATCH_ITEMS } from "./batch_store.js";
import { batchItem, dailyBatch, updatePrCards, validateReadyPr } from "./batch.js";
import { buildInitialKeyboard, decisionCard, normalizeBotLogin, normalizeTier, parseDecisionMeta, resolveLocale, resolveOwnerPat, tgApi } from "./telegram.js";
import { verifySignature } from "./signature.js";
import { prChange } from "./pr_state.js";
import { inspectOwnerPr, ownerApi } from "./owner_evidence.js";
import { publishOwnerCard, reserveDecision, reserveDelivery, sendReserved } from "./owner_cards.js";
import { toggleReceipt, toggleSummary } from "./toggles.js";

const DEFAULT_COORDINATOR_LOGIN = "cgl-agent-coordinator[bot]";

function commentField(body, label) {
  const esc = label.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  return (String(body || "").match(new RegExp(`^- \\*\\*${esc}\\*\\*:\\s*(.+)$`, "m"))?.[1] || "").trim();
}

export function buildDigestQueueNotice(p, coordinatorLogin = DEFAULT_COORDINATOR_LOGIN, localeRaw = "en") {
  const c = p?.comment;
  const issue = p?.issue;
  if (p?.action !== "created" || !c || !issue?.pull_request || issue.state === "closed") return null;
  if (issue.labels?.some(l => l.name === "owner-approved")) return null;
  const expected = normalizeBotLogin(coordinatorLogin || DEFAULT_COORDINATOR_LOGIN);
  if (normalizeBotLogin(c.user?.login) !== expected || c.user?.type !== "Bot") return null;
  const body = String(c.body || "");
  const head = body.match(/^@\S+ needs a human: (.+?)\.?\s*$/m);
  if (!head || /^(no progress|waiting on CI)\b/i.test(head[1])) return null;
  const repo = p.repository?.full_name || "";
  const meta = parseDecisionMeta(body);
  if (!meta || meta.repo !== repo || meta.pr !== issue.number || meta.urgency !== "daily_digest") return null;
  const rawTier = commentField(body, "Notification tier");
  const tier = rawTier ? normalizeTier(rawTier.split(/\s+/)[0]) : normalizeTier(meta.tier || "RED");
  if (tier !== "RED" || meta.ci_passed === false) return null;
  const ciChecks = commentField(body, "CI checks");
  if (ciChecks && (/\b[1-9]\d*\s*failed\b/i.test(ciChecks) || /\b(?:pending|waiting)\b/i.test(ciChecks))) return null;
  const locale = resolveLocale(localeRaw);
  const text = locale === "zh"
    ? `📋 ${repo}#${issue.number} 已加入每日汇总`
    : `📋 ${repo}#${issue.number} queued for the daily digest`;
  return { repo, pr: issue.number, head_sha: meta.head_sha, text };
}

export async function deliverDigestQueueNotice(payload, env, locale, fetchImpl = fetch) {
  if (!allowed(env, payload?.repository?.full_name) || !env.TELEGRAM_BOT_TOKEN || !env.TELEGRAM_CHAT_ID) return false;
  const notice = buildDigestQueueNotice(payload, env.COORDINATOR_LOGIN || undefined, locale);
  if (!notice) return false;
  const item = { kind: "digest_queued", repo: notice.repo, pr: notice.pr, head: notice.head_sha };
  const hasStore = Boolean(env.APPROVAL_BATCH_STORE);
  const delivery = hasStore ? await reserveDelivery(env, item, fetchImpl) : null;
  if (hasStore && !delivery) return false;
  const send = () => tgApi(fetchImpl, env.TELEGRAM_BOT_TOKEN, "sendMessage", {
    chat_id: env.TELEGRAM_CHAT_ID,
    text: notice.text,
    disable_web_page_preview: true,
    disable_notification: true,
  });
  try {
    if (delivery) await sendReserved([delivery], send);
    else await send();
    return true;
  } catch {
    console.warn("digest queue notice delivery failed");
    return false;
  }
}

function allowed(env, repo) {
  return /^[\w.-]+\/[\w.-]+$/.test(repo) &&
    String(env.ALLOWED_OWNERS || "").toLowerCase().split(/[\s,]+/).includes(repo.split("/")[0].toLowerCase());
}

export async function remember(env, card, id) {
  const store = batchStoreClient(env);
  if (!store || !id || !card?.isPr) return;
  const key = card.repo + "#" + card.pr;
  await store.call("remember", { key, card: {
    key, head: card.meta?.head_sha, text: card.text, chat_id: env.TELEGRAM_CHAT_ID, message_id: id,
  } });
}

export async function updateNotifications(event, payload, env, fetchImpl = fetch) {
  if (!allowed(env, payload.repository?.full_name) || !env.TELEGRAM_BOT_TOKEN || !env.TELEGRAM_CHAT_ID) return;
  const locale = resolveLocale(env.TELEGRAM_LOCALE);
  if (event === "issue_comment") {
    const receipt = toggleReceipt(payload, env);
    if (!receipt) return;
    const store = batchStoreClient(env);
    if (store) {
      try { return await store.call("ops", { receipt }); }
      catch { console.warn("toggle queue unavailable"); }
    }
    return tgApi(fetchImpl, env.TELEGRAM_BOT_TOKEN, "sendMessage", {
      chat_id: env.TELEGRAM_CHAT_ID, text: toggleSummary([receipt], locale === "zh"),
    });
  }
  const change = event === "pull_request" && prChange(payload, locale);
  if (change) return updatePrCards(env, change, locale, fetchImpl);
}

async function inspectDaily(env, item, locale, fetchImpl) {
  const { repo, number: pr, head_sha, tier, title, reason, required, stale } = item;
  if (!allowed(env, repo) || !Number.isSafeInteger(pr) || pr < 1 || !/^[0-9a-f]{40}$/.test(head_sha)
    || !["RED", "YELLOW"].includes(tier) || !Array.isArray(required)) return null;
  const pat = resolveOwnerPat(env, repo);
  if (!pat) return null;
  const live = await validateReadyPr(fetchImpl, pat, { repo, pr, head: head_sha, required, stale, daily: true }, locale, env);
  if (live.reason === "api_error") return null;
  if (!live.ok && live.reason !== "deploy") return { skip: true };
  if (stale) return dailyRenewal(env, item, fetchImpl);
  const deploy = item.deploy || live.reason === "deploy";
  const card = decisionCard({
    meta: { repo, pr, head_sha, deploy }, tier, repo, pr, title, reason, locale,
    url: "https://github.com/" + repo + "/pull/" + pr, canApprove: true, isPr: true, interactive: true,
  });
  const delivery = await reserveDecision(env, card.meta, card.heading, fetchImpl);
  if (!delivery) return { skip: true };
  return { card: { ...card, required, daily: true }, single: deploy, delivery };
}

async function dailyRenewal(env, item, fetchImpl) {
  const { repo, number: pr, head_sha: head } = item;
  const api = ownerApi(env, repo, fetchImpl);
  const live = await inspectOwnerPr(env, api, { repo, pr, head });
  if (live?.kind !== "renew") return null;
  await publishOwnerCard(env, live, fetchImpl);
  return { skip: true };
}

// Same bot and chat as the scheduled digest. This endpoint only sends cards.
// Approvals still require a signed, two-step callback from the configured Owner.
export async function daily(request, env, fetchImpl = fetch) {
  const raw = await request.text();
  if (!await verifySignature(env.TELEGRAM_BOT_TOKEN, "agentops-daily\n" + raw, request.headers.get("x-agentops-digest"))) {
    return new Response(null, { status: 401 });
  }
  const { items, ts, chat } = JSON.parse(raw);
  const now = Math.floor(Date.now() / 1000);
  if (!Number.isSafeInteger(ts) || Math.abs(ts - now) > 300 || !chat || chat !== env.TELEGRAM_CHAT_ID
    || !Array.isArray(items) || items.length > MAX_BATCH_ITEMS) return new Response(null, { status: 400 });
  const store = batchStoreClient(env);
  const handled = [];
  if (!store || !env.TELEGRAM_OWNER_USER_ID || !env.TELEGRAM_WEBHOOK_SECRET) return Response.json({ handled });
  return sendDaily(env, store, items, now, fetchImpl);
}

async function sendDaily(env, store, items, now, fetchImpl) {
  const chat = env.TELEGRAM_CHAT_ID;
  const handled = [];
  const locale = resolveLocale(env.TELEGRAM_LOCALE);
  const { skipped } = await store.call("daily_skips", { items });
  const batch = [], singles = [];
  for (const [index, item] of items.entries()) {
    if (skipped.includes(index)) { handled.push(index); continue; }
    const entry = await inspectDaily(env, item, locale, fetchImpl).catch(() => null);
    if (!entry) continue;
    if (entry.skip) handled.push(index);
    else (entry.single ? singles : batch).push({ index, ...entry });
  }
  if (batch.length >= 2) {
    try {
      await sendReserved(batch.map(e => e.delivery), () =>
        dailyBatch(env, store, batch.map(e => batchItem(e.card, now)), locale, now, fetchImpl));
      handled.push(...batch.map(e => e.index));
    } catch { console.warn("Daily batch delivery incomplete"); }
  } else singles.push(...batch);
  for (const { index, card, delivery } of singles) {
    try {
      const id = await sendReserved([delivery], async () => tgApi(fetchImpl, env.TELEGRAM_BOT_TOKEN, "sendMessage", {
        chat_id: chat, text: card.text, disable_web_page_preview: true,
        reply_markup: card.canApprove ? await buildInitialKeyboard(card, env.TELEGRAM_WEBHOOK_SECRET, now) : undefined,
      }));
      handled.push(index);
      await remember(env, card, id);
    } catch { console.warn("Daily card delivery incomplete"); }
  }
  return Response.json({ handled });
}
