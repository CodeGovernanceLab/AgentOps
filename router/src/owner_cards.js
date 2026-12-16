import { batchStoreClient } from "./batch_store.js";
import { executeOwnerAction } from "./owner_actions.js";
import { callbackMac } from "./signature.js";
import { prHeading, withStatus } from "./pr_state.js";
import { constantTimeEqual, resolveLocale, tgApi } from "./telegram_api.js";

const COPY = {
  zh: {
    workflow: "原因：工作流文件可能有改动\n下一步：在 GitHub 点 Update branch", updateOnGitHub: "在 GitHub 更新分支",
    update: "原因：基线已更新\n下一步：同步分支后重新检查", review: "原因：仓库规则要求审核\n下一步：审核并合并",
    manual: "下一步：手动审核并合并", policy: "原因：新增治理策略\n下一步：手动审核并合并",
    renew: "原因：提交已变，旧批准已失效\n下一步：核对差异后重新批准", confirm: "下一步：5 分钟内确认审核并压缩合并",
    replace: "下一步：5 分钟内确认移除旧标签并重新批准", deploy: "风险：合并可能触发部署",
    u: "🔄 更新分支", m: "✅ 审核并合并", r: "✅ 重新批准", x: "取消", A: "✅ 确认", diff: "查看差异",
    error: "⚠️ 无法确认 GitHub 结果，已停止", stale: "卡片已失效或已处理",
  },
  en: {
    workflow: "Reason: Workflow files may have changed\nNext step: Use Update branch on GitHub", updateOnGitHub: "Update on GitHub",
    update: "Reason: Base branch changed\nNext step: Update the branch to rerun checks",
    review: "Reason: Review required by repository rules\nNext step: Review and merge",
    manual: "Next step: Review and merge manually", policy: "Reason: New governance policy\nNext step: Review and merge manually",
    renew: "Reason: New commits invalidated approval\nNext step: Check the diff and renew approval",
    confirm: "Next step: Confirm review and squash merge within 5 min",
    replace: "Next step: Confirm removing and reapplying approval within 5 min", deploy: "Risk: Merging may trigger deployment",
    u: "🔄 Update branch", m: "✅ Review & merge", r: "✅ Renew approval", x: "Cancel", A: "✅ Confirm", diff: "View diff",
    error: "⚠️ GitHub result unavailable", stale: "Card expired or already handled",
  },
};

function text(card, t, result) {
  let action = card.changesWorkflow ? t.workflow : t[card.kind];
  if (card.stage === "confirm") action = card.kind === "renew" ? t.replace : t.confirm;
  const risk = card.deploy && !result ? t.deploy + "\n" : "";
  const approved = result?.ok && card.kind !== "update";
  const version = approved || card.stage === "confirm" ? " · " + card.head.slice(0, 7) : "";
  return prHeading(card) + "\n\n" + risk + (result?.text || action) + version;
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

export async function reserveDelivery(env, item, fetchImpl = fetch) {
  const store = batchStoreClient(env);
  if (!store) return null;
  const now = Math.floor(Date.now() / 1000);
  const args = { op: "reserve", item, now, chat: String(env.TELEGRAM_CHAT_ID) };
  const { record, replaced } = await store.call("owner", args);
  if (!record) return null;
  if (replaced && env.TELEGRAM_CHAT_ID && String(replaced.chat_id) === args.chat) {
    const status = resolveLocale(env.TELEGRAM_LOCALE) === "zh" ? "🔄 状态已变，请查看最新卡片" : "🔄 Status changed. Check the latest card.";
    await tgApi(fetchImpl, env.TELEGRAM_BOT_TOKEN, "editMessageText", {
      chat_id: args.chat, message_id: replaced.message_id, text: withStatus(replaced.text, status),
      disable_web_page_preview: true, reply_markup: { inline_keyboard: [] },
    }).catch(() => console.warn("Replaced Owner card edit failed"));
  }
  const finish = (op, messageId) => store.call("owner", { op, messageId, id: record.id, ver: record.ver });
  return { record, finish };
}

export function reserveDecision(env, meta, heading, fetchImpl) {
  return reserveDelivery(env, {
    kind: "decision", repo: meta.repo, pr: meta.pr, head: meta.head_sha, deploy: meta.deploy, heading,
  }, fetchImpl);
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
  const delivery = await reserveDelivery(env, item, fetchImpl);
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
  await edit(text(record, t, result), { inline_keyboard: buttons }).catch(() => console.warn("Owner card edit failed"));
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
