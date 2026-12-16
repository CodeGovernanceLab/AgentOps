import { normalizeBotLogin, parseDecisionMeta } from "./telegram.js";
import { ghPat, resolveOwnerPat } from "./telegram_api.js";
import { liveChecks } from "./owner_checks.js";

export const SHA = /^[0-9a-f]{40}$/;
const LABEL = "owner-approved";
const STATE = "<!-- agentops-state ";

export function ownerApi(env, repo, fetchImpl) {
  const pat = resolveOwnerPat(env, repo);
  if (!pat) return null;
  const call = (method, path, body) =>
    ghPat(fetchImpl, method, "/repos/" + repo + "/" + path, pat, body, "owner_pr");
  async function get(path) {
    const res = await call("GET", path);
    if (!res.ok || !res.data) throw Error("GitHub read failed");
    return res.data;
  }
  async function pages(path) {
    const out = [];
    for (let i = 1; i <= 10; i++) {
      const page = await get(path + "?per_page=100&page=" + i);
      if (!Array.isArray(page)) throw Error("Invalid list");
      out.push(...page);
      if (page.length < 100) return out;
    }
    throw Error("Incomplete list");
  }
  return { call, get, pages };
}

export function trustedComment(env, c) {
  const login = normalizeBotLogin(env.COORDINATOR_LOGIN || "cgl-agent-coordinator");
  return c?.user?.type === "Bot" && normalizeBotLogin(c.user.login) === login;
}

function evidence(env, item, comments) {
  let state = {}, prior = false, current = false, deploy = false;
  for (const c of comments) {
    if (!trustedComment(env, c)) continue;
    const body = String(c.body || "");
    if (body.startsWith(STATE)) {
      state = JSON.parse(body.slice(STATE.length, body.indexOf(" -->")));
      continue;
    }
    const meta = parseDecisionMeta(body);
    if (!meta || meta.repo !== item.repo || meta.pr !== item.pr) continue;
    if (meta.head_sha !== item.head) prior = true;
    else {
      current ||= /Add `owner-approved`/i.test(body);
      deploy ||= meta.deploy;
    }
  }
  prior ||= [state.escalated_head, state.owner_approved_carry?.approved_sha]
    .some(sha => SHA.test(sha) && sha !== item.head);
  current ||= state.escalated_head === item.head && state.escalated_can_approve === true;
  deploy ||= state.card_categories?.includes("production_deploy");
  return { state, prior, current, deploy: Boolean(deploy) };
}

function labelEvidence(events, owner) {
  let last, commit;
  for (const ev of events) {
    if (ev.event === "committed") commit = ev.sha;
    if (["head_ref_force_pushed", "base_ref_changed"].includes(ev.event) && last) last.invalid = true;
    if (!["labeled", "unlabeled"].includes(ev.event) || ev.label?.name !== LABEL) continue;
    const valid = ev.event === "labeled" && ev.actor?.type === "User" && ev.actor.login?.toLowerCase() === owner;
    last = { id: ev.id, valid, head: commit };
  }
  return { last, commit };
}

function cleared(status, pr, last) {
  if (status?.creator?.login !== "github-actions[bot]" || status.state !== "success") return false;
  const desc = status.description || "";
  return desc.startsWith(LABEL + " for PR " + pr + " ") && desc.includes(" on this head")
    && (!last || (last.valid && desc.includes("at event " + last.id + " ")));
}

function approval(env, item, state, ci, events) {
  const owner = String(env.OWNER_LOGIN || env.AGENTOPS_OWNER_LOGIN || "").trim().toLowerCase();
  const { last, commit } = labelEvidence(events, owner);
  if (last?.invalid || !owner) return null;
  if (cleared(ci.clearing, item.pr, last)) return { current: true, event: last?.id || ci.clearing.id };
  if (!last?.valid || !last.id || !SHA.test(last.head) || commit !== item.head) return null;
  const carried = validCarry(state.owner_approval_carried, item, last);
  return { current: last.head === item.head || carried, event: last.id, old: last.head };
}

function validCarry(carry, item, last) {
  return carry?.result === "carried" && carry.new_head === item.head &&
    carry.old_head === last.head && /^[0-9a-f]{64}$/.test(carry.patch_id);
}

function validBase(base) {
  const branch = base?.repo?.default_branch;
  return base?.ref && SHA.test(base.sha) && (!branch || base.ref === branch);
}

export function eligible(pr, item) {
  if (pr.state !== "open" || pr.draft || pr.merged || pr.merged_at || pr.mergeable === false) return false;
  if (!SHA.test(pr.head?.sha) || (item.head && item.head !== pr.head.sha)) return false;
  if (!validBase(pr.base)) return false;
  return Array.isArray(pr.labels) && !pr.labels.some(l => l.name?.toLowerCase() === "do-not-merge/hold");
}

async function behind(api, pr) {
  if (pr.mergeable_state === "behind") return true;
  if (pr.mergeable_state !== "blocked") return false;
  const diff = await api.get("compare/" + pr.base.sha + "..." + pr.head.sha);
  return diff.behind_by > 0;
}

async function manualReason(api, pr, item, ci, state) {
  if ((pr.mergeable_state === "blocked" || item.retryReview) && pr.user?.type === "Bot" && ci.review) return "review";
  const reason = state.escalated_head === item.head ? state.escalated : "";
  if (/new governance policy/i.test(reason)) return "manual";
  const files = await api.pages("pulls/" + item.pr + "/files");
  return files.some(f => f.status === "added" && /^(?:\.github\/)?governance\/policy\.json$/.test(f.filename))
    ? "policy" : null;
}

function needsDecision(ev, ci, labels, approved) {
  if (!ci.ready || approved?.current) return false;
  if (approved?.old) return ev.current || !ci.green;
  if (labels.includes(LABEL) || ev.state.escalated_can_approve === false || ev.state.tier === "GREEN") return false;
  return ev.prior && (ev.current || ci.needsOwner || labels.includes("needs-human"));
}

export function mergeAllowed(pr) {
  return ["clean", "unstable", "has_hooks"].includes(pr.mergeable_state);
}

async function actionFor(api, pr, item, ev, ci, labels, approved, reviewed) {
  if (ci.outdated && approved && await behind(api, pr)) return "update";
  if (!mergeAllowed(pr) && (reviewed || pr.mergeable_state !== "blocked")) return null;
  if (needsDecision(ev, ci, labels, approved)) return approved ? "renew" : "decision";
  if (!ci.green || !approved?.current) return null;
  if (reviewed && item.kind === "review" && ci.review) return "review";
  return manualReason(api, pr, item, ci, ev.state);
}

export async function inspectOwnerPr(env, api, target, reviewed = false) {
  const pr = target.live || await api.get("pulls/" + target.pr);
  if (!eligible(pr, target)) return null;
  const item = { repo: target.repo, pr: target.pr, head: pr.head.sha, retryReview: target.retryReview };
  const labels = pr.labels.map(l => l.name.toLowerCase());
  const issue = "issues/" + item.pr;
  const ev = evidence(env, item, await api.pages(issue + "/comments"));
  ev.prior ||= target.changed && ev.state._head === item.head;
  if (!labels.includes(LABEL) && !ev.prior) return null;
  const ci = await liveChecks(api, pr, ev.state);
  if (!ci) return null;
  const approved = labels.includes(LABEL)
    ? approval(env, item, ev.state, ci, await api.pages(issue + "/timeline")) : null;
  const kind = await actionFor(api, pr, { ...item, kind: target.kind }, ev, ci, labels, approved, reviewed);
  if (!kind) return null;
  return {
    ...item, kind, title: pr.title, base: pr.base.sha, ref: pr.base.ref,
    deploy: ev.deploy || labels.some(l => l.includes("deploy")), event: approved?.event,
    labels: labels.sort().join("\n"), fingerprint: ci.fingerprint, tier: ev.state.tier === "YELLOW" ? "YELLOW" : "RED",
  };
}
