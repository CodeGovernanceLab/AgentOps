// Fake GitHub, Telegram and batch store for the tests of the batch card.
import test from "node:test";
import { buildDecisionCardPayload, handleTelegramWebhook } from "../src/index.js";
import { ApprovalBatchStore } from "../src/batch_store.js";
import { maybeBatchCard } from "../src/batch.js";

export const SECRET = "wh-secret";
export const NOW = 1_800_000_000;
export const sha = (c) => c.repeat(40);

export const baseEnv = (extra = {}) => ({
  ALLOWED_OWNERS: "acme",
  TELEGRAM_BOT_TOKEN: "tg-token",
  TELEGRAM_CHAT_ID: "1001",
  TELEGRAM_OWNER_USER_ID: "2002",
  TELEGRAM_WEBHOOK_SECRET: SECRET,
  TELEGRAM_LOCALE: "en",
  OWNER_APPROVAL_PAT_ACME: "acme-pat",
  ...extra,
});

// Durable-Object-shaped namespace backed by a Map; every storage call yields so concurrent ops interleave.
export function makeStoreNs(world, env) {
  const m = new Map();
  const tick = () => new Promise((r) => setImmediate(r));
  const storage = {
    async get(k) { await tick(); return m.has(k) ? structuredClone(m.get(k)) : undefined; },
    async put(k, v) { await tick(); m.set(k, structuredClone(v)); },
    async delete(k) { await tick(); m.delete(k); },
    async list({ prefix }) {
      await tick();
      return new Map([...m].filter(([k]) => k.startsWith(prefix)).map(([k, v]) => [k, structuredClone(v)]));
    },
  };
  const store = new ApprovalBatchStore({ storage }, env, world.fetchImpl);
  return {
    raw: m,
    idFromName: (n) => n,
    get: () => ({
      fetch: (url, init) => store.fetch(new Request(url, init)),
    }),
  };
}

export function storeEnv(world, extra = {}) {
  const env = baseEnv(extra);
  if (!("APPROVAL_BATCH_STORE" in extra)) env.APPROVAL_BATCH_STORE = makeStoreNs(world, env);
  return env;
}

// Fake GitHub + Telegram.
export function makeWorld() {
  const prs = new Map();
  const writes = [];
  const tg = [];
  let msgSeq = 100;
  const addPr = (repo, n, over = {}) => prs.set(`${repo}#${n}`, {
    state: "open", head: sha("a"), labels: [], ci: "green", ...over,
  });
  const json = (body, status = 200) => new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
  const fetchImpl = async (url, init = {}) => {
    const method = (init.method || "GET").toUpperCase();
    const u = String(url);
    if (u.startsWith("https://api.telegram.org/")) {
      const m = u.split("/").pop();
      const body = JSON.parse(init.body);
      tg.push([m, body]);
      return json({ ok: true, result: { message_id: m === "sendMessage" ? ++msgSeq : undefined } });
    }
    const path = u.replace("https://api.github.com", "");
    let r;
    if ((r = path.match(/^\/repos\/([^/]+\/[^/]+)\/pulls\/(\d+)$/))) {
      const p = prs.get(`${r[1]}#${r[2]}`);
      if (!p) return json({ message: "nf" }, 404);
      p.reads = (p.reads || 0) + 1;
      return json({ state: p.state, merged: p.reads === p.mergeOnRead, head: { sha: p.head }, labels: p.labels.map((name) => ({ name })) });
    }
    if ((r = path.match(/^\/repos\/([^/]+\/[^/]+)\/issues\/(\d+)\/comments/))) {
      const p = prs.get(`${r[1]}#${r[2]}`);
      return json((p?.comments || []).map((body) => ({ body })));
    }
    if ((r = path.match(/^\/repos\/([^/]+\/[^/]+)\/commits\/([0-9a-f]{40})\/check-runs/))) {
      const p = [...prs.entries()].find(([k, v]) => k.startsWith(r[1] + "#") && v.head === r[2])?.[1];
      const conclusion = !p || p.ci === "green" ? "success" : "failure";
      return json({
        total_count: 2,
        check_runs: [
          { id: 1, name: "tests", status: "completed", conclusion },
          { id: 2, name: "risk-gate", status: "completed", conclusion: "action_required", output: { title: "needs owner-approved", summary: "" } },
        ],
      });
    }
    if (path.match(/^\/repos\/[^/]+\/[^/]+\/commits\/[0-9a-f]{40}\/status/)) {
      return json({ total_count: 1, statuses: [{ context: "risk-gate", state: "pending", description: "R2: needs owner-approved" }] });
    }
    if ((r = path.match(/^\/repos\/([^/]+\/[^/]+)\/issues\/(\d+)\/labels$/)) && method === "POST") {
      const p = prs.get(`${r[1]}#${r[2]}`);
      if (p.refuse) return json({ message: "refused" }, 403);
      const labels = JSON.parse(init.body).labels;
      writes.push({ repo: r[1], pr: Number(r[2]), labels, auth: init.headers.authorization });
      p.labels.push(...labels);
      return json([]);
    }
    return json({ message: `unmocked ${method} ${path}` }, 404);
  };
  return { prs, writes, tg, fetchImpl, addPr };
}

export function cardFor(repo, n, head, extra = {}) {
  const body = [
    `@boss needs a human: touches production deploy workflow for PR ${n}.`,
    "",
    "**Owner Decision Card**",
    "- **Notification tier**: RED",
    `- **Independent diff brief**: change ${n} does a thing; risk ${n} is bounded; ok`,
    "- **Diff scope**: 1 file(s) (+1/-1)",
    "- **CI checks**: 4 passed, 0 failed",
    "- **Action / rollback**: Add `owner-approved` to approve; Autoland then merges. Rollback via single `git revert`.",
    "",
    `<!-- agentops-decision {"ci_passed":true,"deploy":${extra.deploy ? "true" : "false"},"head_sha":"${head}","pr":${n},"repo":"${repo}","tier":"RED","urgency":"immediate"} -->`,
  ].join("\n");
  return buildDecisionCardPayload({
    action: "created",
    repository: { full_name: repo, default_branch: "main" },
    issue: { number: n, title: `PR ${n}`, pull_request: {}, html_url: `https://github.com/${repo}/pull/${n}` },
    comment: { user: { login: "agentops-coordinator[bot]", type: "Bot" }, body },
  }, "agentops-coordinator", "en", true);
}

export async function setupTwo({ extraEnv = {} } = {}) {
  const world = makeWorld();
  world.addPr("acme/app", 1, { head: sha("a") });
  world.addPr("acme/app", 2, { head: sha("b") });
  const env = storeEnv(world, extraEnv);
  const o1 = await maybeBatchCard(env, cardFor("acme/app", 1, sha("a")), { fetchImpl: world.fetchImpl, nowSec: NOW, locale: "en" });
  await o1.afterSend?.(55);
  const o2 = await maybeBatchCard(env, cardFor("acme/app", 2, sha("b")), { fetchImpl: world.fetchImpl, nowSec: NOW + 1, locale: "en" });
  return { world, env, o1, o2 };
}

export const batchMessage = (world) => world.tg.filter(([m]) => m === "sendMessage").at(-1)[1];
export const buttons = (markup) => markup.inline_keyboard.flat().filter((b) => b.callback_data);
export const findBtn = (markup, re) => buttons(markup).find((b) => re.test(b.text));

export function tapReq(env, data, { nowSec = NOW + 5, from = 2002, chat = 1001, text = "batch" } = {}) {
  const req = new Request("https://router.example/telegram", {
    method: "POST",
    headers: { "x-telegram-bot-api-secret-token": SECRET, "content-type": "application/json" },
    body: JSON.stringify({ callback_query: { id: "cbq", from: { id: from }, message: { message_id: 101, chat: { id: chat }, text }, data } }),
  });
  return { req, nowSec };
}
export async function tap(env, world, data, opts = {}) {
  const { req, nowSec } = tapReq(env, data, opts);
  const before = world.tg.length;
  const res = await handleTelegramWebhook(req, env, world.fetchImpl, nowSec);
  return { res, calls: world.tg.slice(before) };
}
export const lastEdit = (calls) => calls.filter(([m]) => m === "editMessageText").at(-1)?.[1];
export const lastAnswer = (calls) => calls.filter(([m]) => m === "answerCallbackQuery").at(-1)?.[1];
