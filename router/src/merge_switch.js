// The Owner's stop switch for automatic merging in every repository.
//
// The state lives in the Durable Object and only a signed button in the Owner's chat changes it.
// Autoland asks for it right before each merge. One pinned message shows the state: stopping takes
// one tap, going on takes two.

import { batchStoreClient } from "./batch_store.js";
import { dispatchAll } from "./github.js";
import { callbackMac, verifySignature } from "./signature.js";
import { constantTimeEqual, resolveLocale, telegramRequest, tgApi } from "./telegram_api.js";

const PURPOSE = "agentops-merge-switch";

const COPY = {
  zh: {
    running: "🟢 自动合并：运行中\n检查通过的改动会自动合并。发现不对劲，点下面的按钮，所有仓库立刻停止合并。",
    paused: "🔴 自动合并：已全部暂停\n所有仓库都不再合并，你批准过的也一样。检查和修复照常进行。",
    confirm: "🔴 自动合并：已全部暂停\n确认恢复？等待中的改动会接着自动合并。5 分钟内有效。",
    pause: "⏸ 全部暂停", resume: "▶️ 恢复", yes: "✅ 确认恢复", no: "继续暂停",
    toastPaused: "已全部暂停", toastResumed: "已恢复自动合并", toastConfirm: "请再点一次确认", stale: "按钮已过期，请看最新状态",
  },
  en: {
    running: "🟢 Automatic merging: on\nChanges merge once their checks pass. If something looks wrong, tap below to stop merging in all repositories.",
    paused: "🔴 Automatic merging: stopped\nNothing merges in any repository, also not what you approved. Checks and repairs go on.",
    confirm: "🔴 Automatic merging: stopped\nGo on again? Waiting changes will then merge by themselves. Valid for 5 minutes.",
    pause: "⏸ Stop all", resume: "▶️ Go on", yes: "✅ Confirm", no: "Stay stopped",
    toastPaused: "Merging stopped everywhere", toastResumed: "Automatic merging is on again", toastConfirm: "Tap again to confirm", stale: "This button expired, see the current state",
  },
};
// Buttons per stage: [action, label]. p = stop, r = ask to go on, R = go on, x = stay stopped.
const BUTTONS = {
  running: [["p", "pause"]],
  paused: [["r", "resume"]],
  confirm: [["R", "yes"], ["x", "no"]],
};

export async function switchKeyboard(state, locale, secret) {
  const t = COPY[resolveLocale(locale)];
  const row = await Promise.all(BUTTONS[state.stage].map(async ([op, label]) => {
    const data = `s1:${op}:${state.ver.toString(36)}`;
    return { text: t[label], callback_data: `${data}:${await callbackMac(secret, data)}` };
  }));
  return { inline_keyboard: [row] };
}

async function parseTap(secret, token) {
  const parts = /^(s1:([prRx]):([a-z0-9]{1,8})):([a-f0-9]{16})$/.exec(String(token || ""));
  if (!parts || !constantTimeEqual(parts[4], await callbackMac(secret, parts[1]))) return null;
  return { op: parts[2], ver: parseInt(parts[3], 36) };
}

const ready = env => Boolean(env.TELEGRAM_BOT_TOKEN && env.TELEGRAM_CHAT_ID && env.TELEGRAM_OWNER_USER_ID && env.TELEGRAM_WEBHOOK_SECRET);

async function message(env, state) {
  return {
    chat_id: env.TELEGRAM_CHAT_ID, text: COPY[resolveLocale(env.TELEGRAM_LOCALE)][state.stage], disable_web_page_preview: true,
    reply_markup: await switchKeyboard(state, env.TELEGRAM_LOCALE, env.TELEGRAM_WEBHOOK_SECRET),
  };
}

// Signed like the daily cards. It only reads the state.
export async function handleMergeSwitch(request, env, nowMs = Date.now()) {
  const raw = await request.text();
  if (!await verifySignature(env.TELEGRAM_BOT_TOKEN, `${PURPOSE}\n${raw}`, request.headers.get("x-agentops-digest"))) {
    return new Response(null, { status: 401 });
  }
  const { ts, chat } = JSON.parse(raw);
  if (!Number.isSafeInteger(ts) || Math.abs(ts - nowMs / 1000) > 300 || chat !== env.TELEGRAM_CHAT_ID) {
    return new Response(null, { status: 400 });
  }
  const store = batchStoreClient(env);
  if (!store || !ready(env)) return Response.json({ paused: false });
  const state = await store.call("merge_switch", { op: "read", nowMs });
  return Response.json({ paused: state.stage !== "running" });
}

export async function handleSwitchCallback({ cb, env, fetchImpl, nowSec, secret, locale, answer, edit }) {
  const t = COPY[locale];
  const tap = await parseTap(secret, cb.data);
  const store = batchStoreClient(env);
  const state = tap && await store?.call("merge_switch", { ...tap, nowMs: nowSec * 1000 });
  if (!state) {
    await answer(t.stale, true);
    return new Response("ok\n");
  }
  // The state has changed already, so a failed screen update must not look like a failed tap.
  // The next scheduled run corrects the message.
  await edit((await message(env, state)).text, await switchKeyboard(state, locale, secret)).catch(() => undefined);
  if (state.resumed) {
    await dispatchAll(env, [{ source: "merge-switch" }], fetchImpl, "autoland-reconcile")
      .catch(() => console.error("reconcile after resume failed"));
  }
  const toast = { running: t.toastResumed, paused: t.toastPaused, confirm: t.toastConfirm }[state.stage];
  await answer(state.accepted ? toast : t.stale, !state.accepted);
  return new Response("ok\n");
}

// Keep one message with the switch in the chat: correct it, or send and pin a new one when it is gone.
export async function scheduledSwitchCard(env, nowMs, fetchImpl = fetch) {
  const store = batchStoreClient(env);
  if (!store || !ready(env)) return;
  const state = await store.call("merge_switch", { op: "read", nowMs });
  const card = await message(env, state);
  if (state.message_id) {
    const res = await telegramRequest(fetchImpl, env.TELEGRAM_BOT_TOKEN, "editMessageText", { ...card, message_id: state.message_id });
    if (res.ok) return;
    const why = String((await res.json().catch(() => null))?.description || "");
    if (!/not found|can't be edited/i.test(why)) {
      if (!/not modified/i.test(why)) console.warn("merge switch message not updated");
      return;
    }
  }
  const sent = await tgApi(fetchImpl, env.TELEGRAM_BOT_TOKEN, "sendMessage", { ...card, disable_notification: true });
  const messageId = sent.result.message_id;
  await store.call("merge_switch", { op: "sent", messageId, nowMs });
  await tgApi(fetchImpl, env.TELEGRAM_BOT_TOKEN, "pinChatMessage", {
    chat_id: env.TELEGRAM_CHAT_ID, message_id: messageId, disable_notification: true,
  }).catch(() => console.warn("merge switch message not pinned"));
}
