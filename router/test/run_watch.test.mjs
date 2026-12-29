import test from "node:test";
import assert from "node:assert/strict";
import { generateKeyPairSync } from "node:crypto";
import { BatchStoreCore } from "../src/batch_store.js";
import { resetRuntimeAlertState } from "../src/cron_signal.js";
import worker from "../src/index.js";
import { checkRunWatch, evaluateHost, evaluateRuns, isRunWatchTime } from "../src/run_watch.js";

const key = generateKeyPairSync("rsa", { modulusLength: 2048 }).privateKey.export({ type: "pkcs1", format: "pem" });
let data;
const store = {
  idFromName: (name) => name,
  get: () => ({
    fetch: async (_url, init) => {
      const { op, args } = JSON.parse(init.body);
      const storage = { get: async (k) => data.get(k), put: async (k, v) => { data.set(k, structuredClone(v)); } };
      return Response.json(await new BatchStoreCore(storage).call(op, args));
    },
  }),
};
const env = {
  APPROVAL_BATCH_STORE: store, ALLOWED_OWNERS: "acme", DISPATCH_REPO: "acme/ops", COORDINATOR_APP_ID: "1", COORDINATOR_PRIVATE_KEY: key,
  TELEGRAM_BOT_TOKEN: "b", TELEGRAM_CHAT_ID: "1", TELEGRAM_LOCALE: "zh",
};
const DAY = 86_400_000;
const NOW = Date.parse("2026-12-28T09:07:00Z");
const RULE = { max_open_hours: 6, max_age_days: { monthly: 35, weekly: 9 } };
const run = (daysAgo, title, fields = {}) => ({
  event: "schedule", status: "completed", conclusion: "success", display_title: `${title} scan`,
  created_at: new Date(NOW - daysAgo * DAY).toISOString(), html_url: "https://github.com/acme/app/actions/runs/1", ...fields,
});
const HEALTHY = [run(3, "weekly"), run(20, "monthly")];
const bad = async (runs) => (await evaluateRuns(runs, RULE, NOW, (_title, startedMs) => startedMs ?? 0))
  .filter((f) => f.bad).map((f) => f.title || f.kind);
// The watch began long ago, so that old runs count.
const watched = (days = 60) => {
  for (const title of ["monthly", "weekly"]) data.set(`run-seen:acme/app/scan.yml:${title}`, NOW - days * DAY);
};

function github({ runs = HEALTHY, overrides = { "acme/app": { run_watch: { "scan.yml": RULE } } }, failRepo } = {}) {
  return async (url) => {
    if (url.endsWith("/installation")) return Response.json({ id: 1 });
    if (url.endsWith("/access_tokens")) return Response.json({ token: "t" });
    if (url.includes("/repos/acme/AgentOpsRecords/contents/")) {
      return Response.json({ content: Buffer.from(JSON.stringify(overrides)).toString("base64") });
    }
    if (failRepo && url.includes(failRepo)) return new Response("{}", { status: 502 });
    assert.match(url, /\/actions\/workflows\/scan\.yml\/runs\?event=/);
    return Response.json({ workflow_runs: runs.filter((r) => url.includes(`event=${r.event}&`)) });
  };
}

async function check(options, { now = NOW, send } = {}) {
  const sent = [];
  await checkRunWatch(env, now, send || (async (_env, text) => sent.push(text)), github(options));
  return sent;
}

const reset = () => {
  resetRuntimeAlertState();
  data = new Map();
};
test.beforeEach(reset);
test.after(resetRuntimeAlertState);

test("each run title has its own limit", async () => {
  assert.deepEqual(await bad(HEALTHY), []);
  assert.deepEqual(await bad([run(3, "weekly"), run(36, "monthly")]), ["monthly"]);
  assert.deepEqual(await bad([run(10, "weekly"), run(20, "monthly")]), ["weekly"]);
  assert.deepEqual(await bad([]), ["monthly", "weekly"]);
});

test("a failed run counts as started, a cancelled or manual one does not", async () => {
  assert.deepEqual(await bad([run(3, "weekly"), run(2, "monthly", { conclusion: "failure" })]), []);
  assert.deepEqual(await bad([run(3, "weekly"), run(2, "monthly", { conclusion: "cancelled" })]), ["monthly"]);
  const started = (type) => run(2, "monthly", { event: "workflow_dispatch", actor: { type } });
  assert.deepEqual(await bad([run(3, "weekly"), started("User")]), ["monthly"]);
  assert.deepEqual(await bad([run(3, "weekly"), started("Bot")]), []);
});

test("a run that waits too long is stuck, even behind a newer good one", async () => {
  const queued = (days) => run(days, "weekly", { status: "queued", conclusion: null });
  assert.deepEqual(await bad([queued(0.2), run(20, "monthly")]), []);
  assert.deepEqual(await bad([queued(0.3), run(20, "monthly")]), ["open"]);
  assert.deepEqual(await bad([run(1, "weekly"), queued(8), run(20, "monthly")]), ["open"]);
});

test("a problem is reported at once, then weekly, and its end once", async () => {
  watched();
  const late = [run(-30, "weekly"), run(40, "monthly")];
  const days = [];
  for (let day = 0; day < 9; day += 1) {
    const sent = await check({ runs: late }, { now: NOW + day * DAY });
    if (sent.length) days.push(day);
    if (day === 0) {
      assert.match(sent[0], /定时任务异常 · app\nscan\.yml · monthly\n\n状态：已 40 天没有按计划启动（上限 35 天）/);
    }
  }
  assert.deepEqual(days, [0, 7]);
  const cured = [run(-30, "weekly"), run(-9, "monthly")];
  assert.match((await check({ runs: cured }, { now: NOW + 9 * DAY })).join(), /定时任务恢复 · app/);
  assert.deepEqual(await check({ runs: cured }, { now: NOW + 10 * DAY }), []);
});

test("deleted run records do not look like a missed run", async () => {
  watched();
  assert.deepEqual(await check({ runs: HEALTHY }), []);
  assert.deepEqual(await check({ runs: [run(1, "weekly")] }, { now: NOW + DAY }), []);
  assert.match((await check({ runs: [run(-15, "weekly")] }, { now: NOW + 16 * DAY })).join(), /monthly[\s\S]*已 36 天/);
});

test("a new watch counts from its first check", async () => {
  assert.deepEqual(await check({ runs: [run(300, "monthly")] }), []);
  assert.match((await check({ runs: [] }, { now: NOW + 10 * DAY })).join(), /weekly[\s\S]*已 10 天/);
});

test("an alert or recovery that could not be sent is sent the next day", async () => {
  watched();
  const runs = [run(-1, "weekly"), run(40, "monthly")];
  const down = async () => { throw new Error("Telegram sendMessage: 500"); };
  await assert.rejects(check({ runs }, { send: down }), /Telegram/);
  assert.equal((await check({ runs }, { now: NOW + DAY })).length, 1);
  const cured = { runs: [run(-1, "weekly"), run(-2, "monthly")] };
  await assert.rejects(check(cured, { now: NOW + 2 * DAY, send: down }), /Telegram/);
  assert.match((await check(cured, { now: NOW + 3 * DAY })).join(), /定时任务恢复/);
  assert.deepEqual(await check(cured, { now: NOW + 4 * DAY }), []);
});

test("one bad entry fails the check but does not hide the others", async () => {
  const good = { run_watch: { "scan.yml": RULE } };
  const broken = [
    { "acme/broken": good },
    { "other/app": good },
    { "acme/rule": { run_watch: { "scan.yml": { ...RULE, max_open_hours: 0 } } } },
    { "acme/rule": { run_watch: { "../scan.yml": RULE } } },
    { "acme/rule": { run_watch: { "scan.yml": { ...RULE, max_age_days: {} } } } },
  ];
  for (const first of broken) {
    reset();
    watched();
    const sent = [];
    const options = { runs: [run(3, "weekly")], overrides: { ...first, "acme/app": good }, failRepo: "acme/broken/actions" };
    await assert.rejects(checkRunWatch(env, NOW, async (_env, text) => sent.push(text), github(options)), /502|invalid run_watch/);
    assert.equal(sent.length, 1);
  }
});

const MINUTE = 60_000;
const HOST = { host: "office server", max_idle_minutes: 75 };
const ended = (minutesAgo, fields = {}) => run(0, "probe", { updated_at: new Date(NOW - minutesAgo * MINUTE).toISOString(), ...fields });
const hostCheck = async (runs, now, { rules = { "scan.yml": HOST }, send } = {}) => {
  const sent = [];
  const options = { runs, overrides: { "acme/app": { run_watch: rules } } };
  await checkRunWatch(env, now, send || (async (_env, text) => sent.push(text)), github(options), true);
  return sent;
};

test("only a job that ended recently proves that a machine is online", () => {
  const offline = (runs) => evaluateHost(runs, HOST, NOW).bad;
  const queued = ended(1, { status: "queued", conclusion: null });
  assert.equal(offline([ended(75)]), false);
  assert.equal(offline([ended(74, { conclusion: "failure" }), queued]), false);
  assert.equal(offline([queued, ended(76)]), true);
  assert.equal(offline([ended(1, { conclusion: "cancelled" }), ended(76)]), true);
  assert.equal(offline([]), true);
});

test("an offline machine is reported at once, then daily, and its return each time", async () => {
  const ticks = [];
  for (let tick = 0; tick < 50; tick += 1) {
    const sent = await hostCheck([ended(80)], NOW + tick * 30 * MINUTE);
    if (sent.length) ticks.push(tick);
    if (tick === 0) assert.match(sent[0], /机器可能断线 · office server\n\n状态：已 80 分钟没有完成任务（上限 75 分钟）/);
  }
  assert.deepEqual(ticks, [0, 48]);
  // A second outage on the same day is reported like the first one, and so is its end.
  let now = NOW + 26 * 60 * MINUTE;
  for (const [idle, text] of [[5, /恢复在线/], [90, /可能断线/], [5, /恢复在线/]]) {
    now += 30 * MINUTE;
    const minutesAgo = (NOW - now) / MINUTE + idle;
    assert.match((await hostCheck([ended(minutesAgo)], now)).join(), text);
  }
  assert.match((await hostCheck([], now)).join(), /查不到它完成过的任务/);
});

test("an unsent machine alert is sent with the next check", async () => {
  const down = async () => { throw new Error("Telegram sendMessage: 500"); };
  await assert.rejects(hostCheck([ended(80)], NOW, { send: down }), /Telegram/);
  assert.equal((await hostCheck([ended(80)], NOW + 30 * MINUTE)).length, 1);
});

test("machine rules and daily rules are checked separately, and a bad machine rule fails", async () => {
  const rules = { "scan.yml": HOST };
  assert.deepEqual(await check({ runs: [], overrides: { "acme/app": { run_watch: rules } } }), []);
  assert.deepEqual(await hostCheck([], NOW, { rules: { "scan.yml": RULE } }), []);
  for (const wrong of [{ max_idle_minutes: 75 }, { ...HOST, max_idle_minutes: 0 }, { ...HOST, host: "a\nb" }, { ...HOST, ...RULE }]) {
    await assert.rejects(hostCheck([ended(5)], NOW, { rules: { "scan.yml": wrong } }), /invalid run_watch/);
  }
});

test("the router checks machines twice an hour", async () => {
  const realFetch = globalThis.fetch;
  const texts = [];
  let options;
  globalThis.fetch = async (url, init) => {
    if (url.startsWith("https://api.telegram.org/")) {
      texts.push(JSON.parse(init.body).text);
      return Response.json({ ok: true });
    }
    if (url.endsWith("/dispatches")) return new Response(null, { status: 204 });
    if (url.includes("autoland.yml")) return Response.json({ workflow_runs: [{ conclusion: "success", updated_at: new Date().toISOString() }] });
    return github(options)(url);
  };
  const tick = async (minutes, next) => {
    options = { overrides: { "acme/app": { run_watch: { "scan.yml": HOST } } }, ...next };
    texts.length = 0;
    await worker.scheduled({ cron: "7,37 * * * *", scheduledTime: NOW + minutes * MINUTE }, env);
    return texts.join("\n");
  };
  try {
    assert.match(await tick(90, { runs: [ended(0)] }), /机器可能断线 · office server/);
    assert.match(await tick(120, { runs: [ended(-100)] }), /机器恢复在线/);
    const broken = { failRepo: "acme/app/actions" };
    assert.equal(await tick(150, broken), "");
    assert.match(await tick(180, broken), /机器在线检查失败[\s\S]*GitHub HTTP 502/);
  } finally {
    globalThis.fetch = realFetch;
  }
});

test("the router checks once a day and reports a check that cannot run", async () => {
  const hours = Array.from({ length: 48 }, (_, i) => Date.parse("2026-12-28T00:07:00Z") + i * 30 * 60_000);
  assert.deepEqual(hours.filter(isRunWatchTime), [NOW]);

  watched();
  const realFetch = globalThis.fetch;
  const texts = [];
  let options = { runs: [run(3, "weekly")] };
  let clock = NOW;
  globalThis.fetch = async (url, init) => {
    if (url.startsWith("https://api.telegram.org/")) {
      texts.push(JSON.parse(init.body).text);
      return Response.json({ ok: true });
    }
    if (url.endsWith("/dispatches")) return new Response(null, { status: 204 });
    if (url.includes("autoland.yml")) {
      return Response.json({ workflow_runs: [{ conclusion: "success", updated_at: new Date(clock).toISOString() }] });
    }
    return github(options)(url);
  };
  try {
    const tick = (now) => {
      clock = now;
      return worker.scheduled({ cron: "7,37 * * * *", scheduledTime: now }, env);
    };
    await tick(NOW);
    assert.equal(texts.length, 1);
    assert.match(texts[0], /monthly[\s\S]*已 60 天没有按计划启动/);
    options = { failRepo: "acme/app/actions" };
    await tick(NOW + DAY - 3_600_000);
    assert.equal(texts.length, 1);
    await tick(NOW + DAY);
    assert.match(texts[1], /定时任务检查失败[\s\S]*GitHub HTTP 502/);
    options = {};
    await tick(NOW + 2 * DAY);
    assert.match(texts.slice(2).join("\n"), /定时任务恢复[\s\S]*定时任务检查已恢复/);
  } finally {
    globalThis.fetch = realFetch;
  }
});
