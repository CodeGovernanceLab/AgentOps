import test from "node:test";
import assert from "node:assert/strict";
import { handleTelegramWebhook, signCallback } from "../src/index.js";

const OWNERS = "o";

test("a closed PR answers on first tap and confirmation with no GitHub write", async () => {
  const secret = "test";
  const env = { TELEGRAM_BOT_TOKEN: "bot", TELEGRAM_WEBHOOK_SECRET: secret, TELEGRAM_OWNER_USER_ID: "2",
    TELEGRAM_CHAT_ID: "1", OWNER_APPROVAL_PAT: "test", ALLOWED_OWNERS: OWNERS };
  for (const [state, expected] of [
    [{ merged: true }, "✅ Merged, nothing to do"],
    [{ merged_at: "2026-01-02" }, "✅ Merged, nothing to do"],
    [{ state_reason: "not_planned" }, "Closed: not planned"],
    [{}, "Closed: without merging"],
  ]) {
    for (const op of ["a", "A", "h", "c", "C"]) {
      const calls = [];
      const fake = async (url, init) => {
        if (url.startsWith("https://api.github.com")) {
          assert.equal(init.method, "GET");
          return Response.json({ state: "closed", ...state });
        }
        calls.push([url.split("/").pop(), JSON.parse(init.body)]);
        return Response.json({ ok: true });
      };
      const data = await signCallback(secret, op, "o/r", 3, "b".repeat(40), 101);
      const request = new Request("https://router.example/telegram", {
        method: "POST", headers: { "x-telegram-bot-api-secret-token": secret },
        body: JSON.stringify({ callback_query: { id: "abc", from: { id: 2 }, data,
          message: { chat: { id: 1 }, message_id: 42, text: "🔴 [RED] · o/r#3 · Change\nRisk\nAction" } } }),
      });
      await handleTelegramWebhook(request, env, fake, 100);
      assert.equal(calls[0][0], "answerCallbackQuery");
      assert.equal(calls[0][1].text, expected);
      assert.equal(calls[1][1].message_id, 42);
      assert.deepEqual(calls[1][1].reply_markup.inline_keyboard, []);
    }
  }
});
