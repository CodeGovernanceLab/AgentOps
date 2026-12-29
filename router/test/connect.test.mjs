import assert from "node:assert/strict";
import { generateKeyPairSync, verify } from "node:crypto";
import { test } from "node:test";
import { appJwt, connect, routerOrigin } from "../connect.mjs";

const { privateKey, publicKey } = generateKeyPairSync("rsa", { modulusLength: 2048 });
const env = {
  ROUTER_URL: "https://router.example", ROUTER_WEBHOOK_SECRET: "hook-secret",
  ROUTER_COORDINATOR_PRIVATE_KEY: privateKey.export({ type: "pkcs1", format: "pem" }),
  COORDINATOR_APP_ID: "1", TELEGRAM_BOT_TOKEN: "bot-token", TELEGRAM_WEBHOOK_SECRET: "tg-secret",
};

function network({ greeting = "agentops-router\n", updates = ["callback_query", "message"], telegramStatus = 200 } = {}) {
  const calls = [];
  const send = async (url, init) => {
    const body = init.body ? JSON.parse(init.body) : null;
    calls.push({ url, method: init.method || "GET", body });
    if (url === "https://router.example/") return new Response(greeting);
    if (url.endsWith("/app/hook/config")) return Response.json({ url: "https://old.example" });
    if (url.endsWith("/getWebhookInfo")) return Response.json({ result: { allowed_updates: updates } });
    return Response.json({ result: true }, { status: telegramStatus });
  };
  return { calls, send };
}

const appUrls = (calls) => calls.filter((c) => c.method === "PATCH").map((c) => c.body.url);

test("both senders get the new address and keep their secrets", async () => {
  const { calls, send } = network();
  await connect(env, send);
  const app = calls.find((c) => c.method === "PATCH");
  assert.deepEqual(app.body, { url: "https://router.example", content_type: "json", insecure_ssl: "0", secret: "hook-secret" });
  assert.deepEqual(calls.at(-1).body, {
    url: "https://router.example/telegram", secret_token: "tg-secret", allowed_updates: ["callback_query", "message"],
  });
});

test("nothing changes when another service answers", async () => {
  const { calls, send } = network({ greeting: "hello" });
  await assert.rejects(connect(env, send), /another service/);
  assert.equal(calls.length, 1);
});

test("the App goes back to the old address when Telegram refuses", async () => {
  const { calls, send } = network({ telegramStatus: 500 });
  await assert.rejects(connect(env, send), /Telegram getWebhookInfo|Telegram setWebhook/);
  assert.deepEqual(appUrls(calls), ["https://router.example", "https://old.example"]);
});

test("an error never shows the bot token", async () => {
  const send = async (url) => {
    if (url === "https://router.example/") return new Response("agentops-router\n");
    if (url.includes("api.github.com")) return Response.json({ url: "" });
    throw new Error(`failed: ${url}`);
  };
  await assert.rejects(connect(env, send), (error) => !error.message.includes("bot-token"));
});

test("only a bare https address is accepted and every value is required", async () => {
  assert.equal(routerOrigin("https://router.example/"), "https://router.example");
  for (const bad of ["http://router.example", "https://router.example/telegram", "https://u:p@router.example", "router"]) {
    assert.throws(() => routerOrigin(bad), /bare https/);
  }
  await assert.rejects(connect({ ...env, TELEGRAM_WEBHOOK_SECRET: "" }, () => assert.fail("no request expected")), /TELEGRAM_WEBHOOK_SECRET/);
});

test("the App token is signed with the App key", () => {
  const [head, claims, signature] = appJwt("1", env.ROUTER_COORDINATOR_PRIVATE_KEY).split(".");
  assert.ok(verify("RSA-SHA256", Buffer.from(`${head}.${claims}`), publicKey, Buffer.from(signature, "base64url")));
});
