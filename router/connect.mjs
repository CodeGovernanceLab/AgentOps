// Points the Coordinator App webhook and the Telegram bot at the router in ROUTER_URL.
// Used when the Worker moves to another address. Prints no address and no secret.
import { createSign } from "node:crypto";
import { pathToFileURL } from "node:url";

const REQUIRED = ["ROUTER_URL", "ROUTER_WEBHOOK_SECRET", "ROUTER_COORDINATOR_PRIVATE_KEY",
  "COORDINATOR_APP_ID", "TELEGRAM_BOT_TOKEN", "TELEGRAM_WEBHOOK_SECRET"];

export function routerOrigin(value) {
  const url = URL.canParse(value) ? new URL(value) : null;
  if (url?.protocol !== "https:" || url.href !== `${url.origin}/`) throw new Error("ROUTER_URL must be a bare https address");
  return url.origin;
}

export function appJwt(appId, key, now = Date.now()) {
  const part = (value) => Buffer.from(JSON.stringify(value)).toString("base64url");
  const iat = Math.floor(now / 1000) - 30;
  const body = `${part({ alg: "RS256", typ: "JWT" })}.${part({ iat, exp: iat + 300, iss: appId })}`;
  return `${body}.${createSign("RSA-SHA256").update(body).sign(key, "base64url")}`;
}

async function call(send, name, url, init = {}) {
  let res;
  try {
    res = await send(url, { ...init, redirect: "error", signal: AbortSignal.timeout(20000) });
  } catch {
    // The Telegram address holds the bot token, so the original error is not shown.
    throw new Error(`${name}: no answer`);
  }
  if (!res.ok) throw new Error(`${name}: HTTP ${res.status}`);
  return res;
}

export async function connect(env, send = fetch) {
  const missing = REQUIRED.filter((name) => !env[name]);
  if (missing.length) throw new Error(`not set: ${missing.join(", ")}`);
  const origin = routerOrigin(env.ROUTER_URL);
  const alive = await call(send, "router", `${origin}/`);
  if ((await alive.text()).trim() !== "agentops-router") throw new Error("router: another service answers there");

  const github = (init) => call(send, "GitHub App webhook", "https://api.github.com/app/hook/config", {
    ...init,
    headers: {
      Authorization: `Bearer ${appJwt(env.COORDINATOR_APP_ID, env.ROUTER_COORDINATOR_PRIVATE_KEY)}`,
      Accept: "application/vnd.github+json", "Content-Type": "application/json", "User-Agent": "agentops-router-connect",
    },
  });
  const setApp = (url) => github({
    method: "PATCH",
    body: JSON.stringify({ url, content_type: "json", insecure_ssl: "0", secret: env.ROUTER_WEBHOOK_SECRET }),
  });
  const telegram = async (method, payload = {}) => {
    const res = await call(send, `Telegram ${method}`, `https://api.telegram.org/bot${env.TELEGRAM_BOT_TOKEN}/${method}`, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload),
    });
    return (await res.json()).result;
  };

  const before = (await (await github()).json()).url;
  const { allowed_updates: updates } = await telegram("getWebhookInfo");
  await setApp(origin);
  try {
    await telegram("setWebhook", {
      url: `${origin}/telegram`, secret_token: env.TELEGRAM_WEBHOOK_SECRET,
      allowed_updates: updates?.length ? updates : ["callback_query"],
    });
  } catch (error) {
    // Both senders must use the same router: its cards and their buttons share one store.
    if (before) await setApp(before);
    throw error;
  }
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  try {
    await connect(process.env);
    console.log("The GitHub App and the Telegram bot now use this router.");
  } catch (error) {
    console.error(error.message);
    process.exitCode = 1;
  }
}
