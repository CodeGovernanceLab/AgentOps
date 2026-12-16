import { batchStoreClient } from "./batch_store.js";
import { executeOwnerAction } from "./owner_actions.js";
import { callbackMac } from "./signature.js";
import { clip, constantTimeEqual, resolveLocale, tgApi } from "./telegram_api.js";

const COPY = {
  zh: {
    workflow: "改了 workflow 文件，需在 GitHub 点 Update branch", updateOnGitHub: "在 GitHub 更新分支",
    update: "基线已更新，需同步分支", review: "仓库规则要求审核", manual: "需手动合并", policy: "新增治理策略，需手动合并",
    renew: "提交已变，旧批准已失效", confirm: "5 分钟内确认审核并 squash 合并",
    replace: "5 分钟内确认移除旧标签并重新批准", deploy: "⚠️ 可能触发部署",
    u: "🔄 更新分支", m: "✅ 审核并合并", r: "✅ 重新批准", x: "取消", A: "✅ 确认", diff: "查看差异",
    error: "⚠️ 无法确认 GitHub 结果，已停止", stale: "卡片已失效或已处理",
  },
  en: {
    workflow: "Changes workflow files. Use Update branch on GitHub.", updateOnGitHub: "Update on GitHub",
    update: "Base outdated. Update branch.", review: "Repository rules require review", manual: "Manual merge needed",
    policy: "New governance policy. Manual merge needed.", renew: "Head changed. Previous approval expired.",
    confirm: "Confirm review and squash merge within 5 min",
    replace: "Confirm removing and reapplying approval within 5 min", deploy: "⚠️ May deploy",
    u: "🔄 Update branch", m: "✅ Review & merge", r: "✅ Renew approval", x: "Cancel", A: "✅ Confirm", diff: "View diff",
    error: "⚠️ GitHub result unavailable", stale: "Card expired or already handled",
  },
};

function text(card, t, result) {
  const ref = card.repo + "#" + card.pr + " · " + card.head.slice(0, 8);
  const title = clip(String(card.title || "").replace(/\s+/g, " ").trim(), 65);
  let action = card.changesWorkflow ? t.workflow : t[card.kind];
  if (card.stage === "confirm") action = card.kind === "renew" ? t.replace : t.confirm;
  const risk = card.deploy ? t.deploy : "";
  return [ref, title, risk, result || action].filter(Boolean).join("\n");
}

async function signed(secret, op, { id, ver }) {
  const prefix = `p1:${op}:${id}:${ver.toString(36)}`;
  return prefix + ":" + await callbackMac(secret, prefix);
}

async function verify(secret, token) {
  const parts = /^p1:([uaAx]):([a-f0-9]{20}):([a-z0-9]{1,6}):[a-f0-9]{16}$/.exec(token);
  if (!parts) return null;
  const args = { op: parts[1], id: parts[2], ver: parseInt(parts[3], 36) };
  return constantTimeEqual(token, await signed(secret, args.op, args)) ? args : null;
}

function githubUpdateButton(card, t) {
  return { text: t.updateOnGitHub, url: `https://github.com/${card.repo}/pull/${card.pr}` };
}

async function keyboard(card, t, secret) {
  const btn = async (op, label = op) => ({ text: t[label], callback_data: await signed(secret, op, card) });
  if (card.stage === "confirm") return { inline_keyboard: [[await btn("A"), await btn("x")]] };
  const link = githubUpdateButton(card, t);
  const diff = { text: t.diff, url: link.url + "/files" };
  if (card.changesWorkflow) return { inline_keyboard: [[link, diff]] };
  const action = card.kind === "update" ? await btn("u") : await btn("a", card.kind === "renew" ? "r" : "m");
  return { inline_keyboard: [[action, diff]] };
}

export async function reserveDelivery(env, item) {
  const store = batchStoreClient(env);
  if (!store) return null;
  const now = Math.floor(Date.now() / 1000);
  const args = { op: "reserve", item, now, chat: String(env.TELEGRAM_CHAT_ID) };
  const { record } = await store.call("owner", args);
  if (!record) return null;
  const finish = (op, messageId) => store.call("owner", { op, messageId, id: record.id, ver: record.ver });
  return { record, finish };
}

export function reserveDecision(env, meta) {
  return reserveDelivery(env, { kind: "decision", repo: meta.repo, pr: meta.pr, head: meta.head_sha, deploy: meta.deploy });
}

export async function sendReserved(deliveries, send) {
  let sent;
  try {
    sent = await send();
  } catch (err) {
    if (err?.rejected) await Promise.all(deliveries.map(d => d.finish("release")));
    throw err;
  }
  // Daily batches track their message id in the batch store.
  const id = sent?.result?.message_id;
  await Promise.all(deliveries.map(d => d.finish("sent", id)));
  return id;
}

export async function publishOwnerCard(env, item, fetchImpl) {
  const delivery = await reserveDelivery(env, item);
  if (!delivery) return false;
  const { record } = delivery;
  const t = COPY[resolveLocale(env.TELEGRAM_LOCALE)];
  await sendReserved([delivery], async () => tgApi(fetchImpl, env.TELEGRAM_BOT_TOKEN, "sendMessage", {
    chat_id: record.chat, text: text(record, t), disable_web_page_preview: true,
    reply_markup: await keyboard(record, t, env.TELEGRAM_WEBHOOK_SECRET.trim()),
  }));
  return true;
}

async function applyCallback(ctx, record, t, store) {
  const { secret, answer, edit, locale, env, fetchImpl } = ctx;
  if (record.stage !== "used") {
    await edit(text(record, t), await keyboard(record, t, secret));
    if (record.stage === "confirm") return answer(ctx.t.toastStep2);
    return answer(record.expired ? ctx.t.errExpired : ctx.t.toastCancelled);
  }
  const result = await executeOwnerAction(env, record, fetchImpl, locale === "zh").catch(() => ({ text: t.error }));
  if (!result.ok) {
    await store.call("owner", { op: "release", id: record.id, ver: record.ver, reviewed: result.reviewed });
  }
  const buttons = result.updateOnGitHub ? [[githubUpdateButton(record, t)]] : [];
  await edit(text(record, t, result.text), { inline_keyboard: buttons });
  await answer(result.text);
}

export async function handleOwnerCallback(ctx) {
  const { cb, env, owners, nowSec, chatId, answer, secret } = ctx;
  const args = await verify(secret, cb.data);
  const store = batchStoreClient(env);
  const t = COPY[ctx.locale];
  const messageId = cb.message.message_id;
  const res = args && await store?.call("owner", { ...args, now: nowSec, chat: chatId, messageId });
  if (!res?.ok) await answer(args ? t.stale : ctx.t.errBadToken, true);
  else if (!owners.includes(res.record.repo.split("/")[0].toLowerCase())) {
    await answer(ctx.t.errUnauthorized, true);
    return new Response("forbidden\n", { status: 403 });
  } else await applyCallback(ctx, res.record, t, store);
  return new Response("ok\n");
}
