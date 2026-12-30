import {
  PRODUCTION_NON_SCHEDULE_WORKFLOW_FILES,
  lookupIgnoredWorkflow,
  lookupImmediateScheduleWorkflow,
  lookupTimerManagedWorkflow,
  lookupTradingPathWorkflow,
  normalizeWorkflowFile,
  workflowRegistryKey,
} from "./alert_registries.js";
import { gh, installationTokenForRepo } from "./github.js";
import { readOwnerOverrides } from "./owner_overrides.js";
import { displayLine, formatWorkflowAlert, formatWorkflowRecovery, resolveLocale, workflowFailure } from "./telegram.js";

export const ALERT_WORKFLOW_CONCLUSIONS = new Set(["failure", "timed_out", "startup_failure"]);
const IGNORED_ALERT_WORKFLOW_EVENTS = new Set([
  "pull_request",
  "pull_request_target",
  "pull_request_review",
  "pull_request_review_comment",
  "merge_group",
  "dynamic",
  "dependabot",
  "workflow_call",
  "check_suite",
  "check_run",
]);
// Fallback name filters used ONLY when a synthetic test payload omits `workflow_run.path`.
// Real GitHub `workflow_run` payloads always carry `path` and use the explicit registries in `./alert_registries.js`.
const LEGACY_IGNORED_WORKFLOW_NAMES = new Set([
  "builder autofix",
  "daily digest",
  "weekly merge report",
  "repository hygiene",
  "pr risk gate",
  "pr review signal",
  "governance pin audit",
  "refresh opencode go models",
]);
const LEGACY_IGNORED_NAME_RE = /\b(ci|test(?:s|ing)?|lint|actionlint|docs?(?:[- ]?(?:check|acceptance|lint))?|dependabot|codeql|analy[sz](?:e|is)|hygiene|autofix|daily[- ]digest|weekly[- ]?(?:merge[- ]?)?report|monthly[- ]audit|pr[- ]risk[- ]gate|pr[- ]review|pin[- ]audit|structural[- ]ratchet|secret[- ]scan|live[- ]?read[- ]?only[- ]?(?:ui[- ]?)?(?:verify|audit)|live[- ]ui[- ]audit)\b/i;
const LEGACY_NON_SCHEDULE_DEPLOY_RE = /\b(deploy(?:ment)?|release|rollback|autoland|router)\b/i;

export function utcDayKey(tsRaw, fallbackMs = Date.now()) {
  const ms = typeof tsRaw === "number" ? tsRaw : Date.parse(String(tsRaw || ""));
  const effective = Number.isFinite(ms) ? ms : fallbackMs;
  return new Date(effective).toISOString().slice(0, 10);
}

export function isTradingPathWorkflow(repo = "", workflowPath = "") {
  return Boolean(lookupTradingPathWorkflow(repo, workflowPath));
}

export function isMonitoredRuntimeWorkflow(run, alertWorkflows = "", defaultBranch = "", repo = "") {
  if (!run || typeof run !== "object") return false;
  const event = String(run.event || "");
  if (IGNORED_ALERT_WORKFLOW_EVENTS.has(event)) return false;
  if (defaultBranch && run.head_branch && run.head_branch !== defaultBranch) return false;

  return matchesWorkflow(run, repo, event, alertWorkflows);
}

function matchesWorkflow(run, repo, event, alertWorkflows) {
  const workflowPath = String(run.path || run.workflow_path || "").trim();
  const file = normalizeWorkflowFile(workflowPath);
  const name = String(run.name || "").trim();
  const loweredName = name.toLowerCase();
  if (!file && !loweredName) return false;

  const custom = String(alertWorkflows || "")
    .split(/[\n,]+/)
    .map((s) => s.trim().toLowerCase())
    .filter(Boolean);
  if (custom.length) {
    return (file && custom.includes(file)) || (loweredName && custom.includes(loweredName));
  }

  return monitorByDefault({ repo, event, workflowPath, file, name, loweredName });
}

function monitorByDefault({ repo, event, workflowPath, file, name, loweredName }) {
  // 1) Explicit trading-path registry (always monitored on default branch, threshold = 1).
  if (workflowPath && lookupTradingPathWorkflow(repo, workflowPath)) return true;

  // 2) Explicit IGNORE registry (repo + workflow file, plus standard CI/governance filenames).
  if (workflowPath && lookupIgnoredWorkflow(repo, workflowPath)) return false;

  // 3) Fail-safe rule for default-branch `schedule`: every non-ignored scheduled workflow alerts.
  if (event === "schedule") {
    if (workflowPath) return true;
    if (LEGACY_IGNORED_WORKFLOW_NAMES.has(loweredName) || LEGACY_IGNORED_NAME_RE.test(name)) return false;
    return true;
  }

  // 4) Non-schedule default-branch runs (push / workflow_dispatch / repository_dispatch):
  //    alert only on explicit production deploy/core-runtime workflows.
  if (workflowPath) {
    return PRODUCTION_NON_SCHEDULE_WORKFLOW_FILES.has(file);
  }
  if (LEGACY_IGNORED_WORKFLOW_NAMES.has(loweredName) || LEGACY_IGNORED_NAME_RE.test(name)) return false;
  return LEGACY_NON_SCHEDULE_DEPLOY_RE.test(name);
}

export function shouldAlertWorkflowRun(run, alertWorkflows = "", defaultBranch = "", repo = "") {
  if (!run || !ALERT_WORKFLOW_CONCLUSIONS.has(run.conclusion || "")) return false;
  return isMonitoredRuntimeWorkflow(run, alertWorkflows, defaultBranch, repo);
}

function runKey(r) {
  return r.id != null ? String(r.id) : `${r.updated_at || r.created_at || ""}:${r.conclusion || ""}`;
}

function orderedRuns(runs, currentRun, scheduleOnly = false) {
  // Merge currentRun into history, keep completed non-ignored runs with terminal conclusions, sort newest-first.
  const byId = new Map();
  const addRun = (r) => {
    if (!r || typeof r !== "object") return;
    if (IGNORED_ALERT_WORKFLOW_EVENTS.has(r.event || "")) return;
    if (scheduleOnly && String(r.event || "") !== "schedule") return;
    const c = String(r.conclusion || "");
    if (c !== "success" && !ALERT_WORKFLOW_CONCLUSIONS.has(c)) return;
    const key = runKey(r);
    if (!byId.has(key)) byId.set(key, r);
  };
  addRun(currentRun);
  for (const r of (Array.isArray(runs) ? runs : [])) addRun(r);

  const ordered = [...byId.values()].sort((a, b) => {
    const ta = Date.parse(a.updated_at || a.created_at || "") || 0;
    const tb = Date.parse(b.updated_at || b.created_at || "") || 0;
    if (tb !== ta) return tb - ta;
    return Number(b.id || 0) - Number(a.id || 0);
  });

  return ordered;
}

function isImmediateScheduleWorkflow(run, repo = "", workflowPath = "") {
  return String(run?.event || "") === "schedule" && Boolean(lookupImmediateScheduleWorkflow(repo, workflowPath));
}

function signalPolicy(currentRun, opts) {
  const repo = String(opts.repo || "");
  const workflowPath = String(currentRun.path || currentRun.workflow_path || opts.workflowPath || "");
  const tradingPath = isTradingPathWorkflow(repo, workflowPath);
  const immediateSchedule = !tradingPath && isImmediateScheduleWorkflow(currentRun, repo, workflowPath);
  const threshold = Number.isInteger(opts.threshold) && opts.threshold >= 1
    ? opts.threshold
    : (tradingPath || immediateSchedule ? 1 : 2);
  const scheduleOnly = !tradingPath && currentRun.event === "schedule";
  return { threshold, tradingPath, scheduleOnly };
}

// Use creation times so a late completion does not shorten a weekly gap.
function rareSchedule(runs, current) {
  const start = r => Date.parse(r.created_at || r.updated_at);
  const now = start(current);
  return !runs.some(r => {
    if (r?.event !== "schedule" || runKey(r) === runKey(current)) return false;
    const gap = now - start(r);
    return gap > 0 && gap <= 36 * 60 * 60 * 1000;
  });
}

export function evaluateRuntimeWorkflowSignal(runs, currentRun, opts = {}) {
  if (!currentRun || typeof currentRun !== "object") {
    return { action: "suppress", reason: "missing_run", threshold: 2 };
  }
  const policy = signalPolicy(currentRun, opts);
  const { tradingPath, scheduleOnly } = policy;
  const thresholdFor = run => scheduleOnly && !opts.threshold && rareSchedule(runs || [], run)
    ? 1 : policy.threshold;
  const threshold = thresholdFor(currentRun);
  const curConclusion = String(currentRun.conclusion || "");
  const isFailure = ALERT_WORKFLOW_CONCLUSIONS.has(curConclusion);
  const isSuccess = curConclusion === "success";
  if (!isFailure && !isSuccess) {
    return { action: "suppress", reason: "non_terminal_conclusion", threshold, tradingPath };
  }

  const ordered = orderedRuns(runs, currentRun, scheduleOnly);
  const curKey = runKey(currentRun);
  const curIdx = ordered.findIndex(r => runKey(r) === curKey);
  if (curIdx < 0) return { action: "suppress", reason: "not_found", threshold, tradingPath };

  if (isFailure) return failureSignal(ordered, curIdx, threshold, tradingPath, thresholdFor);
  // Success path: emit ONE recovery notice only if immediately preceded by an alerted failure streak (>= threshold).
  let priorFailures = 0;
  for (let i = curIdx + 1; i < ordered.length; i += 1) {
    if (ALERT_WORKFLOW_CONCLUSIONS.has(ordered[i].conclusion || "")) {
      priorFailures += 1;
    } else {
      break;
    }
  }
  const priorThreshold = priorFailures ? thresholdFor(ordered[curIdx + 1]) : threshold;
  if (priorFailures >= priorThreshold) {
    return { action: "recover", priorFailures, threshold: priorThreshold, tradingPath };
  }
  return { action: "suppress", reason: "healthy", priorFailures, threshold, tradingPath };
}

function failureSignal(ordered, curIdx, threshold, tradingPath, thresholdFor) {
  const currentRun = ordered[curIdx];
  // Count unbroken failure streak ending at currentRun (walking backwards in time = increasing index).
  const streak = [];
  for (let i = curIdx; i < ordered.length; i += 1) {
    if (ALERT_WORKFLOW_CONCLUSIONS.has(ordered[i].conclusion || "")) {
      streak.push(ordered[i]);
    } else {
      break;
    }
  }
  if (streak.length < threshold) {
    return {
      action: "suppress",
      reason: "below_consecutive_threshold",
      consecutiveFailures: streak.length,
      threshold,
      tradingPath,
    };
  }
  // Per-signal per-UTC-day dedupe: check if any older failure in the same streak already crossed threshold today.
  const today = utcDayKey(currentRun.updated_at || currentRun.created_at);
  const oldestFirst = [...streak].reverse();
  for (let pos = 0; pos < oldestFirst.length - 1; pos += 1) {
    const streakCountAtPos = pos + 1;
    if (streakCountAtPos >= thresholdFor(oldestFirst[pos])) {
      const dayAtPos = utcDayKey(oldestFirst[pos].updated_at || oldestFirst[pos].created_at);
      if (dayAtPos === today) {
        return {
          action: "suppress",
          reason: "deduped_today",
          consecutiveFailures: streak.length,
          threshold,
          tradingPath,
        };
      }
    }
  }
  return {
    action: "alert",
    consecutiveFailures: streak.length,
    threshold,
    tradingPath,
  };
}

function monitoredRun(env, p) {
  const repo = p?.repository?.full_name;
  const run = p?.workflow_run;
  if (!repo || !run || p.action !== "completed") return null;
  const owners = String(env.ALLOWED_OWNERS || "").split(/[\s,]+/).filter(Boolean).map((o) => o.toLowerCase());
  if (!owners.includes(repo.split("/")[0].toLowerCase())) return null;
  const defaultBranch = p.repository?.default_branch || "";
  if (!isMonitoredRuntimeWorkflow(run, env.ALERT_WORKFLOWS || "", defaultBranch, repo)) return null;
  return { repo, run, defaultBranch };
}

async function listRuns(env, { repo, run, defaultBranch }, filters, fetchImpl) {
  if (!env.COORDINATOR_APP_ID || !env.COORDINATOR_PRIVATE_KEY || !run.workflow_id) return null;
  try {
    const { owner, name, token } = await installationTokenForRepo(env, repo, { actions: "read" }, fetchImpl);
    const branchQ = defaultBranch ? `&branch=${encodeURIComponent(defaultBranch)}` : "";
    const pages = await Promise.all(filters.map((filter) => gh(
      fetchImpl,
      "GET",
      `/repos/${owner}/${name}/actions/workflows/${run.workflow_id}/runs?per_page=10${branchQ}${filter}`,
      token,
    )));
    return pages.flatMap((data) => (Array.isArray(data?.workflow_runs) ? data.workflow_runs : []));
  } catch (err) {
    console.error("workflow_run history lookup failed:", String(err));
    return null;
  }
}

// GitHub starts scheduled runs hours late, so timers start them as a bot (gates/timers.py).
// For the alert rules such a run is a scheduled run, and a person's manual run is not.
const startedByBot = (run) => run?.event === "workflow_dispatch" && run.actor?.type === "Bot";
export const asScheduled = (run) => (startedByBot(run) ? { ...run, event: "schedule" } : run);

function matchesTimerWorkflowConfig(timerWorkflows, repo, workflowPath) {
  const entries = String(timerWorkflows || "")
    .split(/[\n,]+/)
    .map((s) => s.trim().toLowerCase())
    .filter(Boolean);
  if (!entries.length) return false;
  const file = normalizeWorkflowFile(workflowPath);
  const fullKey = workflowRegistryKey(repo, workflowPath);
  return entries.some((entry) => {
    if (entry.includes(":")) {
      const idx = entry.indexOf(":");
      return workflowRegistryKey(entry.slice(0, idx), entry.slice(idx + 1)) === fullKey;
    }
    return Boolean(file) && normalizeWorkflowFile(entry) === file;
  });
}

function isTimerManagedWorkflow(env, repo, workflowPath) {
  return Boolean(
    lookupTimerManagedWorkflow(repo, workflowPath)
    || lookupImmediateScheduleWorkflow(repo, workflowPath)
    || matchesTimerWorkflowConfig(env?.TIMER_WORKFLOWS, repo, workflowPath)
  );
}

async function withTimerRunAsScheduled(env, p, fetchImpl) {
  if (!startedByBot(p?.workflow_run)) return p;
  const scheduled = { ...p, workflow_run: asScheduled(p.workflow_run) };
  const target = monitoredRun(env, scheduled);
  if (!target) return p;
  const workflowPath = target.run.path || target.run.workflow_path || "";
  if (isTimerManagedWorkflow(env, target.repo, workflowPath)) return scheduled;
  // Agents also start diagnostics through a bot. Those workflows have no schedule and no timer.
  const planned = await listRuns(env, target, ["&event=schedule"], fetchImpl);
  return planned && !planned.length && !(await hasOwnerTimer(env, target.repo, workflowPath, fetchImpl)) ? p : scheduled;
}

// A workflow under `timers` in the private Owner settings is a scheduled job, whether or not
// GitHub also has a schedule for it. Unreadable settings count as "yes": better one alert too many.
async function hasOwnerTimer(env, repo, workflowPath, fetchImpl) {
  try {
    const overrides = await readOwnerOverrides(env, fetchImpl);
    const policy = Object.entries(overrides).find(([name]) => name.toLowerCase() === repo.toLowerCase())?.[1];
    return Object.keys(policy?.timers || {}).some((file) => normalizeWorkflowFile(file) === normalizeWorkflowFile(workflowPath));
  } catch (err) {
    console.error("owner settings lookup failed:", String(err));
    return true;
  }
}

async function workflowHistory(env, target, fetchImpl) {
  const { repo, run } = target;
  if (run.event !== "schedule" || isTradingPathWorkflow(repo, run.path || run.workflow_path)) {
    return listRuns(env, target, [""], fetchImpl);
  }
  const runs = await listRuns(env, target, ["&event=schedule", "&event=workflow_dispatch"], fetchImpl);
  return runs && runs.map(asScheduled);
}

export async function resolveWorkflowRunAlert(
  env,
  p,
  fetchImpl = fetch,
  locale = "en",
) {
  const conclusion = String(p?.workflow_run?.conclusion || "");
  if (conclusion !== "success" && !ALERT_WORKFLOW_CONCLUSIONS.has(conclusion)) return null;
  const target = monitoredRun(env, await withTimerRunAsScheduled(env, p, fetchImpl));
  if (!target) return null;
  const { repo, run } = target;

  const workflowPath = run.path || run.workflow_path || "";
  const tradingPath = isTradingPathWorkflow(repo, workflowPath);

  const runs = await workflowHistory(env, target, fetchImpl);

  if (runs === null) {
    // Without run history (e.g. unconfigured GitHub App creds or transient API outage):
    // Missing history cannot rule out a first or rare scheduled failure.
    if (ALERT_WORKFLOW_CONCLUSIONS.has(conclusion) && (tradingPath || run.event === "schedule")) {
      return formatWorkflowAlert(repo, run, locale, { consecutiveFailures: 1 });
    }
    return null;
  }

  const decision = evaluateRuntimeWorkflowSignal(runs, run, { repo });
  if (decision.action === "alert") return formatWorkflowAlert(repo, run, locale, decision);
  if (decision.action === "recover") return formatWorkflowRecovery(repo, run, locale, decision);
  return null;
}

export function formatWatchdogAlert(repo, locale, info) {
  const zh = resolveLocale(locale || "zh") === "zh";
  const { stale, nowMs, lastSuccessMs, lastSuccessAt, maxStaleMinutes, lookbackMinutes, actionableFailures } = info;
  const name = (repo || "AgentOps").split("/").pop();
  const lines = [zh ? `⚠️ 自动合并异常 · ${name}` : `⚠️ Autoland alert · ${name}`, ""];
  if (stale) {
    const age = Math.floor((nowMs - lastSuccessMs) / 60_000);
    const delay = lastSuccessMs === null ? (zh ? "近期无成功记录" : "No recent success")
      : (zh ? `已 ${age} 分钟无成功运行` : `No success for ${age} min`);
    lines.push(zh ? `状态：${delay}（阈值 ${maxStaleMinutes} 分钟）` : `Status: ${delay} (limit ${maxStaleMinutes} min)`);
    if (lastSuccessAt) lines.push((zh ? "上次成功：" : "Last success: ") + lastSuccessAt);
  }
  const n = actionableFailures.length;
  if (n) {
    lines.push(zh ? `次数：近 ${lookbackMinutes} 分钟异常 ${n} 次` : `Failures in ${lookbackMinutes} min: ${n}`);
    for (const f of actionableFailures.slice(0, 8)) {
      const task = f.title === "autoland-reconcile" ? (zh ? "定时补查" : "Reconciliation") : displayLine(f.title, 44);
      lines.push(`· ${task} ${workflowFailure(f.conclusion, zh)} · ${f.at}`);
    }
    if (n > 8) lines.push(zh ? `另 ${n - 8} 个` : `+${n - 8} more`);
  }
  lines.push(zh ? "下一步：查看自动合并日志" : "Next step: Check Autoland logs");
  const link = actionableFailures.find(f => f.url)?.url;
  if (link) lines.push(link);
  return lines.join("\n");
}

export function formatAutolandCheck(env, kind, failures, error) {
  const zh = resolveLocale(env.TELEGRAM_LOCALE || "zh") === "zh";
  const repo = (env.DISPATCH_REPO || "AgentOps").split("/").pop();
  const subject = zh
    ? { Autoland: "自动合并", Health: "健康检查调度", Watchdog: "运行监控", Reconcile: "定时补查调度", RunWatch: "定时任务检查" }[kind]
    : { Autoland: "Autoland", Health: "Health dispatch", Watchdog: "Watchdog", Reconcile: "Reconciliation", RunWatch: "Scheduled job check" }[kind];
  if (!failures) return zh ? `✅ ${subject}已恢复 · ${repo}` : `✅ ${subject} recovered · ${repo}`;
  const status = String(error).match(/: (\d{3})$/);
  const reason = status ? "GitHub HTTP " + status[1] : displayLine(error, 64);
  return [
    zh ? `❌ ${subject}失败 · ${repo}` : `❌ ${subject} failed · ${repo}`, "",
    zh ? `次数：连续失败 ${failures} 次` : `Consecutive failures: ${failures}`,
    (zh ? "原因：" : "Reason: ") + reason,
    zh ? "下一步：检查自动合并调度日志" : "Next step: Check Autoland scheduler logs",
  ].join("\n");
}
