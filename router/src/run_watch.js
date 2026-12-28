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
  // Checks are a day apart, so the count is in days: say it at once, then once a week.
  const due = finding.bad ? signal.consecutiveFailures % REMIND_AFTER_DAYS === 1 : signal.action === "recover";
  if (!due) return;
  try {
    await send(env, formatRunWatch(repo, file, finding, nowMs, env.TELEGRAM_LOCALE));
  } catch (err) {
    // Forget an unsent problem, so that tomorrow's check reports it as new.
    if (finding.bad) await evaluateCronSignal(env, key, false, nowMs, 1);
    throw err;
  }
}

export async function checkRunWatch(env, nowMs, send, fetchImpl = fetch) {
  const owners = String(env.ALLOWED_OWNERS || "").toLowerCase().split(/[\s,]+/).filter(Boolean);
  let firstError;
  for (const entry of await readRules(env, fetchImpl)) {
    try {
      const { repo, file, rule } = entry;
      if (!owners.includes(repo.split("/")[0].toLowerCase()) || !validRule(file, rule)) throw new Error("invalid run_watch entry");
      const runs = await plannedRuns(env, repo, file, fetchImpl);
      const seen = (title, startedMs) => newestStart(env, entry, title, startedMs, nowMs);
      for (const finding of await evaluateRuns(runs, rule, nowMs, seen)) {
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
