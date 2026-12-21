// External contributor PR visibility and read-only pre-review routing.
// External PRs are never auto-merged by Autoland and never edited by Builder autofix.

import { reserveDelivery, sendReserved } from "./owner_cards.js";
import { clip, resolveLocale, tgApi } from "./telegram_api.js";

const DEFAULT_COORDINATOR_LOGIN = "cgl-agent-coordinator[bot]";
const NOTICE_ACTIONS = new Set(["opened", "ready_for_review"]);
const REVIEW_ACTIONS = new Set(["opened", "ready_for_review", "synchronize"]);

function normalizeBotLogin(login) {
  const s = String(login || "").trim().toLowerCase();
  if (!s) return "";
  return s.endsWith("[bot]") ? s : `${s}[bot]`;
}

function allowedOwner(repo, allowedOwners) {
  const owners = String(allowedOwners || "").toLowerCase().split(/[\s,]+/).filter(Boolean);
  return typeof repo === "string" && repo.includes("/") && owners.includes(repo.split("/")[0].toLowerCase());
}

export function isExternalPr(pr, builderLogin, coordinatorLogin = DEFAULT_COORDINATOR_LOGIN) {
  if (!pr || pr.draft || (pr.state && pr.state !== "open") || pr.number == null) return false;
  const login = String(pr.user?.login || "").trim();
  if (!login) return false;
  const authors = String(builderLogin || "").split(/[\s,]+/).filter(Boolean);
  if (authors.includes(login)) return false;
  const coord = normalizeBotLogin(coordinatorLogin || DEFAULT_COORDINATOR_LOGIN);
  if (coord && normalizeBotLogin(login) === coord) return false;
  return true;
}

export function buildExternalPrNotice(
  payload,
  builderLogin,
  allowedOwners = "",
  localeRaw = "en",
  coordinatorLogin = DEFAULT_COORDINATOR_LOGIN,
) {
  if (!NOTICE_ACTIONS.has(payload?.action)) return null;
  const repo = payload?.repository?.full_name || "";
  if (!allowedOwner(repo, allowedOwners)) return null;
  const pr = payload?.pull_request;
  if (!isExternalPr(pr, builderLogin, coordinatorLogin)) return null;
  const head = String(pr.head?.sha || "");
  if (!/^[0-9a-f]{40}$/.test(head)) return null;
  const author = String(pr.user?.login || "unknown");
  const isFork = Boolean(pr.head?.repo?.full_name && pr.head.repo.full_name.toLowerCase() !== repo.toLowerCase());
  const title = clip(String(pr.title || "(untitled)"), 90);
  const url = pr.html_url || `https://github.com/${repo}/pull/${pr.number}`;
  const locale = resolveLocale(localeRaw);
  const text = locale === "zh"
    ? [
        `👤 外部 PR · ${repo}#${pr.number}`,
        title,
        `作者：${author}${isFork ? "（跨仓 Fork）" : ""}`,
        "说明：Autoland 与 Autofix 已自动跳过；请人工审核差异并决定是否批准 CI 运行。",
        url,
      ].join("\n")
    : [
        `👤 External PR · ${repo}#${pr.number}`,
        title,
        `Author: ${author}${isFork ? " (cross-repo fork)" : ""}`,
        "Note: Autoland and Autofix skipped this PR. Review manually and approve CI if safe.",
        url,
      ].join("\n");
  return { repo, pr: pr.number, head_sha: head, author, isFork, url, text };
}

export async function deliverExternalPrNotice(payload, env, locale, fetchImpl = fetch) {
  if (!env.TELEGRAM_BOT_TOKEN || !env.TELEGRAM_CHAT_ID) return false;
  const notice = buildExternalPrNotice(
    payload,
    env.BUILDER_LOGIN,
    env.ALLOWED_OWNERS || "",
    locale,
    env.COORDINATOR_LOGIN || undefined,
  );
  if (!notice) return false;
  const hasStore = Boolean(env.APPROVAL_BATCH_STORE);
  const delivery = hasStore
    ? await reserveDelivery(env, { kind: "external_pr", repo: notice.repo, pr: notice.pr, head: notice.head_sha }, fetchImpl)
    : null;
  if (hasStore && !delivery) return false;
  const send = () => tgApi(fetchImpl, env.TELEGRAM_BOT_TOKEN, "sendMessage", {
    chat_id: env.TELEGRAM_CHAT_ID,
    text: notice.text,
    disable_web_page_preview: true,
  });
  try {
    if (delivery) await sendReserved([delivery], send);
    else await send();
    return true;
  } catch {
    console.warn("external PR notice delivery failed");
    return false;
  }
}

export function externalPrReviewTargets(
  event,
  payload,
  builderLogin,
  allowedOwners = "",
  coordinatorLogin = DEFAULT_COORDINATOR_LOGIN,
) {
  if (event !== "pull_request" || !REVIEW_ACTIONS.has(payload?.action)) return [];
  const repo = payload?.repository?.full_name || "";
  if (!allowedOwner(repo, allowedOwners)) return [];
  const pr = payload?.pull_request;
  if (!isExternalPr(pr, builderLogin, coordinatorLogin)) return [];
  const head = String(pr.head?.sha || "");
  if (!/^[0-9a-f]{40}$/.test(head)) return [];
  return [{ repo, pr: String(pr.number), head_sha: head }];
}
