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
//
// A workflow that runs often on an own machine also shows that the machine is online. Such a
// rule names the machine and is checked with every router cron, twice an hour:
//
//   "run_watch": {"probe.yml": {"host": "office server", "max_idle_minutes": 75}}
import { batchStoreClient } from "./batch_store.js";
import { evaluateCronSignal } from "./cron_signal.js";
import { gh, installationTokenForRepo } from "./github.js";
import { displayLine, resolveLocale } from "./telegram.js";
import { asScheduled, formatAutolandCheck } from "./workflow_alerts.js";

const MINUTE = 60_000;
const HOUR = 60 * MINUTE;
const DAY = 24 * HOUR;
const CHECK_HOUR_UTC = 9;
// Checks between two reminders: daily checks remind weekly, half-hourly checks daily.
const REMIND_AFTER = { open: 7, age: 7, idle: 48 };
const NOT_RUN = new Set(["cancelled", "skipped"]);
const RAN = new Set(["success", "failure"]);
const HOST_RE = /^[\w .-]{1,40}$/;
const WORKFLOW_RE = /^[\w.-]+\.ya?ml$/;

const isLimit = (value) => Number.isInteger(value) && value > 0;
const isObject = (value) => Boolean(value) && typeof value === "object" && !Array.isArray(value);

export function isRunWatchTime(nowMs) {
  const now = new Date(nowMs);
  return now.getUTCHours() === CHECK_HOUR_UTC && now.getUTCMinutes() < 30;
}

const isHostRule = (rule) => isObject(rule) && "max_idle_minutes" in rule;

function validRule(file, rule) {
  if (!WORKFLOW_RE.test(file) || !isObject(rule)) return false;
  if (isHostRule(rule)) {
    return Object.keys(rule).length === 2 && HOST_RE.test(rule.host) && isLimit(rule.max_idle_minutes);
  }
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

// A finished job proves that the machine was online, whatever its result was.
export function evaluateHost(runs, rule, nowMs) {
  const finished = runs.filter((run) => run.status === "completed" && RAN.has(run.conclusion));
  const at = Math.max(...finished.map((run) => Date.parse(run.updated_at)));
  const bad = !(nowMs - at <= rule.max_idle_minutes * MINUTE);
  return { kind: "idle", title: "", limit: rule.max_idle_minutes, bad, at, host: rule.host };
}

function hostText(finding, nowMs, zh) {
  const { host, limit, at, bad } = finding;
  if (!bad) {
    return zh ? [`✅ 机器恢复在线 · ${host}`, "", "状态：又能完成任务了"]
      : [`✅ Machine is back online · ${host}`, "", "Status: It finishes jobs again"];
  }
  const minutes = Math.floor((nowMs - at) / MINUTE);
  if (!Number.isFinite(minutes)) {
    return zh ? [`🔌 机器可能断线 · ${host}`, "", "状态：查不到它完成过的任务", "下一步：检查这台机器的电源和网络"]
      : [`🔌 Machine may be offline · ${host}`, "", "Status: No finished job found", "Next step: Check its power and network"];
  }
  return zh
    ? [`🔌 机器可能断线 · ${host}`, "", `状态：已 ${minutes} 分钟没有完成任务（上限 ${limit} 分钟）`,
      "影响：这台机器上的任务都在等待", "下一步：检查这台机器的电源和网络"]
    : [`🔌 Machine may be offline · ${host}`, "", `Status: No job finished for ${minutes} min (limit ${limit} min)`,
      "Effect: All jobs of this machine are waiting", "Next step: Check its power and network"];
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
  if (finding.kind === "idle") {
    return [...hostText(finding, nowMs, zh), `https://github.com/${repo}/actions/workflows/${file}`].join("\n");
  }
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
  const owner = String(env.DISPATCH_REPO || "").split("/")[0];
  const repo = env.POLICY_OVERRIDES_REPO || `${owner}/AgentOpsRecords`;
  const { token } = await installationTokenForRepo(env, repo, { contents: "read" }, fetchImpl);
  const file = await gh(fetchImpl, "GET", `/repos/${repo}/contents/autoland/policy-overrides.json`, token);
  const bytes = Uint8Array.from(atob(file.content.replace(/\s/g, "")), (c) => c.charCodeAt(0));
  const overrides = JSON.parse(new TextDecoder().decode(bytes));
  return Object.entries(overrides).flatMap(([name, policy]) => (
    Object.entries(policy?.run_watch || {}).map(([workflow, rule]) => ({ repo: name, file: workflow, rule }))
  ));
}

async function plannedRuns(env, repo, file, fetchImpl) {
  const { token } = await installationTokenForRepo(env, repo, { actions: "read" }, fetchImpl);
  const pages = await Promise.all(["schedule", "workflow_dispatch"].map((event) => (
    gh(fetchImpl, "GET", `/repos/${repo}/actions/workflows/${file}/runs?event=${event}&per_page=100`, token)
  )));
  return pages.flatMap((page) => page.workflow_runs);
}

async function newestStart(env, { repo, file }, title, startedMs, nowMs) {
  const store = batchStoreClient(env);
  if (!store) throw new Error("run watch needs APPROVAL_BATCH_STORE");
  return (await store.call("run_seen", { key: `${repo}/${file}:${title}`, startedMs, nowMs })).at;
}

async function report(env, { repo, file }, finding, nowMs, send) {
  const key = `run-watch:${repo}/${file}:${finding.kind}:${finding.title}`;
  const signal = await evaluateCronSignal(env, key, finding.bad, nowMs, 1);
  const due = finding.bad ? signal.consecutiveFailures % REMIND_AFTER[finding.kind] === 1 : signal.priorFailures > 0;
  if (!due) return;
  try {
    await send(env, formatRunWatch(repo, file, finding, nowMs, env.TELEGRAM_LOCALE));
  } catch (err) {
    // Undo the unsent change, so that the next check reports it again.
    await evaluateCronSignal(env, key, !finding.bad, nowMs, 1);
    throw err;
  }
}

async function findings(env, entry, nowMs, fetchImpl) {
  const { repo, file, rule } = entry;
  const runs = await plannedRuns(env, repo, file, fetchImpl);
  if (isHostRule(rule)) return [evaluateHost(runs, rule, nowMs)];
  return evaluateRuns(runs, rule, nowMs, (title, startedMs) => newestStart(env, entry, title, startedMs, nowMs));
}

// `hosts` selects the rules of machines, which are checked more often than the others.
export async function checkRunWatch(env, nowMs, send, fetchImpl = fetch, hosts = false) {
  const owners = String(env.ALLOWED_OWNERS || "").toLowerCase().split(/[\s,]+/).filter(Boolean);
  let firstError;
  for (const entry of (await readRules(env, fetchImpl)).filter(({ rule }) => isHostRule(rule) === hosts)) {
    try {
      const { repo, file, rule } = entry;
      if (!owners.includes(repo.split("/")[0].toLowerCase()) || !validRule(file, rule)) throw new Error("invalid run_watch entry");
      for (const finding of await findings(env, entry, nowMs, fetchImpl)) {
        await report(env, entry, finding, nowMs, send);
      }
    } catch (err) {
      firstError ||= err;
    }
  }
  if (firstError) throw firstError;
}

async function watchAndReport(env, nowMs, send, { hosts, key, name, threshold }) {
  let error;
  try {
    await checkRunWatch(env, nowMs, send, fetch, hosts);
  } catch (err) {
    console.error(`${key} failed:`, String(err));
    error = err;
  }
  const signal = await evaluateCronSignal(env, key, Boolean(error), nowMs, threshold);
  if (signal.action === "suppress") return;
  await send(env, formatAutolandCheck(env, name, error && signal.consecutiveFailures, error))
    .catch((err) => console.error(`${key} telegram alert failed:`, String(err)));
}

export async function scheduledHostWatch(env, nowMs, send) {
  // One failed look at GitHub in half an hour is normal, two in a row are not.
  await watchAndReport(env, nowMs, send, { hosts: true, key: "cron-host-watch", name: "HostWatch", threshold: 2 });
}

export async function scheduledRunWatch(env, nowMs, send) {
  if (!isRunWatchTime(nowMs)) return;
  await watchAndReport(env, nowMs, send, { hosts: false, key: "cron-run-watch", name: "RunWatch", threshold: 1 });
}
