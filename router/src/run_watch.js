// Once a day, report scheduled workflows that did not start or never finish.
//
// A failed run alerts through its webhook. A run that never started, or that waits for an
// offline runner, sends no webhook, so the router has to look. It needs no runner itself.
//
// The private Owner overrides list the workflows per repository:
//
//   "run_watch": {"scan.yml": {"max_open_hours": 6, "max_age_days": {"monthly": 35, "": 9}}}
//
// `max_age_days` maps a part of the run title to the longest allowed time since the last
// planned start; "" matches every run. The first check starts the clock.
import { batchStoreClient } from "./batch_store.js";
import { evaluateCronSignal } from "./cron_signal.js";
import { gh, installationTokenForRepo } from "./github.js";
import { readOwnerOverrides } from "./owner_overrides.js";
import { displayLine, resolveLocale } from "./telegram.js";
import { asScheduled, formatAutolandCheck } from "./workflow_alerts.js";

const HOUR = 3_600_000;
const DAY = 24 * HOUR;
const CHECK_HOUR_UTC = 9;
const REMIND_AFTER_DAYS = 7;
const NOT_RUN = new Set(["cancelled", "skipped"]);
const WORKFLOW_RE = /^[\w.-]+\.ya?ml$/;

const isLimit = (value) => Number.isInteger(value) && value > 0;
const isObject = (value) => Boolean(value) && typeof value === "object" && !Array.isArray(value);

export function isRunWatchTime(nowMs) {
  const now = new Date(nowMs);
  return now.getUTCHours() === CHECK_HOUR_UTC && now.getUTCMinutes() < 30;
}

function validRule(file, rule) {
  if (!WORKFLOW_RE.test(file) || !isObject(rule)) return false;
  const { max_open_hours: open, max_age_days: ages, ...other } = rule;
  return !Object.keys(other).length && isLimit(open)
    && isObject(ages) && Object.keys(ages).length > 0 && Object.values(ages).every(isLimit);
}

// One finding per limit, healthy or not, so that a recovery can be reported too.
// `seen(title, startedMs)` returns the newest start known for that title.
export async function evaluateRuns(runs, rule, nowMs, seen) {
  const planned = runs.map(asScheduled).filter((run) => run.event === "schedule" && !NOT_RUN.has(run.conclusion))
    .map((run) => ({ run, at: Date.parse(run.created_at) }))
    .sort((a, b) => b.at - a.at);
  const stuck = planned.find(({ run, at }) => run.status !== "completed" && nowMs - at > rule.max_open_hours * HOUR);
  const findings = [{ kind: "open", title: "", limit: rule.max_open_hours, bad: Boolean(stuck), ...stuck }];
  for (const [title, limit] of Object.entries(rule.max_age_days)) {
    const last = planned.find(({ run }) => String(run.display_title || run.name || "").includes(title));
    const at = await seen(title, last?.at);
    findings.push({ kind: "age", title, limit, bad: nowMs - at > limit * DAY, at });
  }
  return findings;
}

function problemLines({ kind, limit, at }, nowMs, zh) {
  if (kind === "open") {
    const hours = Math.floor((nowMs - at) / HOUR);
    return zh
      ? [`状态：已启动 ${hours} 小时仍未完成（上限 ${limit} 小时）`, "下一步：检查运行机器是否在线，或任务是否卡住"]
      : [`Status: Not finished after ${hours} h (limit ${limit} h)`, "Next step: Check whether the runner is online or the job is stuck"];
  }
  const days = Math.floor((nowMs - at) / DAY);
  const since = new Date(at).toISOString().slice(0, 10);
  return zh
    ? [`状态：已 ${days} 天没有按计划启动（上限 ${limit} 天）`, `上次启动或开始监控：${since}`, "下一步：检查 workflow 是否启用、定时是否有效"]
    : [`Status: No planned start for ${days} days (limit ${limit})`, `Last start or start of the watch: ${since}`,
      "Next step: Check that the workflow and its schedule are enabled"];
}

export function formatRunWatch(repo, file, finding, nowMs, localeRaw) {
  const zh = resolveLocale(localeRaw || "zh") === "zh";
  const name = repo.split("/").pop();
  const heading = finding.bad
    ? (zh ? `⏰ 定时任务异常 · ${name}` : `⏰ Scheduled job problem · ${name}`)
    : (zh ? `✅ 定时任务恢复 · ${name}` : `✅ Scheduled job recovered · ${name}`);
  return [
    heading,
    displayLine(finding.title ? `${file} · ${finding.title}` : file, 80), "",
    ...(finding.bad ? problemLines(finding, nowMs, zh) : [zh ? "状态：恢复正常" : "Status: Back to normal"]),
    (finding.bad && finding.kind === "open" && finding.run.html_url) || `https://github.com/${repo}/actions/workflows/${file}`,
  ].join("\n");
}

async function readRules(env, fetchImpl) {
  return Object.entries(await readOwnerOverrides(env, fetchImpl)).flatMap(([name, policy]) => (
    Object.entries(policy?.run_watch || {}).map(([workflow, rule]) => ({ repo: name, file: workflow, rule }))
  ));
}

const ownerOf = (repo) => repo.split("/")[0].toLowerCase();

// A free Worker may make 50 outside calls per wake-up, and the hourly pass needs some of them.
// So there is one token per owner instead of one per workflow; if a repository in it cannot be
// reached, each one is asked for alone, so that it does not hide the others.
function tokensPerOwner(env, entries, fetchImpl) {
  const tokens = new Map();
  const tokenOf = async (repo, names) => (
    await installationTokenForRepo(env, repo, { actions: "read" }, fetchImpl, names)
  ).token;
  return async (repo) => {
    const owner = ownerOf(repo);
    if (!tokens.has(owner)) {
      const names = entries.filter((entry) => ownerOf(entry.repo) === owner).map((entry) => entry.repo.split("/")[1]);
      tokens.set(owner, await tokenOf(repo, names).catch(() => ""));
    }
    return tokens.get(owner) || tokenOf(repo);
  };
}

async function readRuns({ repo, file }, token, filters, fetchImpl) {
  const pages = await Promise.all(filters.map((filter) => (
    gh(fetchImpl, "GET", `/repos/${repo}/actions/workflows/${file}/runs?${filter}per_page=100`, token)
  )));
  return pages.flatMap((page) => page.workflow_runs);
}

// One call is enough while all is well. Before a report, look again without the runs of other
// events, which could hide an older planned start.
async function findingsFor(env, entry, token, nowMs, fetchImpl) {
  const seen = (title, startedMs) => newestStart(env, entry, title, startedMs, nowMs);
  const evaluate = async (filters) => evaluateRuns(await readRuns(entry, token, filters, fetchImpl), entry.rule, nowMs, seen);
  const findings = await evaluate([""]);
  return findings.some(({ bad }) => bad) ? evaluate(["event=schedule&", "event=workflow_dispatch&"]) : findings;
}

async function newestStart(env, { repo, file }, title, startedMs, nowMs) {
  const store = batchStoreClient(env);
  if (!store) throw new Error("run watch needs APPROVAL_BATCH_STORE");
  return (await store.call("run_seen", { key: `${repo}/${file}:${title}`, startedMs, nowMs })).at;
}

async function report(env, { repo, file }, finding, nowMs, send) {
  const key = `run-watch:${repo}/${file}:${finding.kind}:${finding.title}`;
  const signal = await evaluateCronSignal(env, key, finding.bad, nowMs, 1);
  // Checks are a day apart, so the count is in days: say it at once, then once a week.
  const due = finding.bad ? signal.consecutiveFailures % REMIND_AFTER_DAYS === 1 : signal.action === "recover";
  if (!due) return;
  try {
    await send(env, formatRunWatch(repo, file, finding, nowMs, env.TELEGRAM_LOCALE));
  } catch (err) {
    // Undo the unsent change, so that tomorrow's check reports it again.
    await evaluateCronSignal(env, key, !finding.bad, nowMs, 1);
    throw err;
  }
}

export async function checkRunWatch(env, nowMs, send, fetchImpl = fetch) {
  const owners = String(env.ALLOWED_OWNERS || "").toLowerCase().split(/[\s,]+/).filter(Boolean);
  let firstError;
  const entries = await readRules(env, fetchImpl);
  const tokenFor = tokensPerOwner(env, entries, fetchImpl);
  for (const entry of entries) {
    try {
      if (!owners.includes(ownerOf(entry.repo)) || !validRule(entry.file, entry.rule)) throw new Error("invalid run_watch entry");
      for (const finding of await findingsFor(env, entry, await tokenFor(entry.repo), nowMs, fetchImpl)) {
        await report(env, entry, finding, nowMs, send);
      }
    } catch (err) {
      firstError ||= err;
    }
  }
  if (firstError) throw firstError;
}

export async function scheduledRunWatch(env, nowMs, send) {
  if (!isRunWatchTime(nowMs)) return;
  let error;
  try {
    await checkRunWatch(env, nowMs, send);
  } catch (err) {
    console.error("run watch failed:", String(err));
    error = err;
  }
  const signal = await evaluateCronSignal(env, "cron-run-watch", Boolean(error), nowMs, 1);
  if (signal.action === "suppress") return;
  await send(env, formatAutolandCheck(env, "RunWatch", error && signal.consecutiveFailures, error))
    .catch((err) => console.error("run watch telegram alert failed:", String(err)));
}
