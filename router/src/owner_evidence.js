import { coordinatorReadToken } from "./github.js";
import { normalizeBotLogin, parseDecisionMeta } from "./telegram.js";
import { ghPat, resolveOwnerPat } from "./telegram_api.js";
import { liveChecks } from "./owner_checks.js";

export const SHA = /^[0-9a-f]{40}$/;
const LABEL = "owner-approved";
const STATE = "<!-- agentops-state ";

export function ownerApi(env, repo, fetchImpl) {
  const pat = resolveOwnerPat(env, repo);
  if (!pat) return null;
  let readToken;
  const call = (method, path, body) =>
    ghPat(fetchImpl, method, "/repos/" + repo + "/" + path, pat, body, "owner_pr");
  const fallbackToken = () => (readToken ||= coordinatorReadToken(env, repo, fetchImpl));
  async function get(path) {
    let res = await call("GET", path);
    if ((!res.ok || !res.data) && (res.status === 403 || res.status === 404)) {
      const token = await fallbackToken();
      if (token) res = await ghPat(fetchImpl, "GET", "/repos/" + repo + "/" + path, token, undefined, "owner_pr_read");
    }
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
  if (c?.user?.type !== "Bot") return false;
  const login = normalizeBotLogin(c.user.login);
  const expected = normalizeBotLogin(env.COORDINATOR_LOGIN);
  if (expected) return login === expected;
  // The App can be renamed. When no login is configured, bind the GitHub
  // attribution and bot login to the same configured Coordinator App.
  const app = c.performed_via_github_app;
  if (env.COORDINATOR_APP_ID && app) {
    return Number.isSafeInteger(app.id) && app.id > 0 && String(app.id) === String(env.COORDINATOR_APP_ID)
      && Boolean(app.slug) && login === normalizeBotLogin(app.slug);
  }
  return login === "cgl-agent-coordinator[bot]";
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
  if (!owner) return null;
  if (last?.invalid) return last.valid && last.id ? { current: false, event: last.id, invalidated: true } : null;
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

function updateCandidate(ci, approved) {
  if (!approved || approved.invalidated) return false;
  return ci.outdated || (ci.staleGate && approved.old && !approved.current);
}

async function behind(api, pr, tip) {
  if (!["blocked", "behind"].includes(pr.mergeable_state)) return false;
  const diff = await api.get("compare/" + tip + "..." + pr.head.sha);
  if (diff.base_commit && diff.base_commit.sha !== tip) return false;
  return Number.isSafeInteger(diff.behind_by) && diff.behind_by > 0;
}

async function changesWorkflow(api, number) {
  const dir = ".github/workflows/";
  try {
    const files = await api.pages("pulls/" + number + "/files");
    return files.some(f => f.filename.startsWith(dir) || f.previous_filename?.startsWith(dir));
  } catch {
    return true;
  }
}

// Autoland may pass the review rule and normally merges by itself right after the approval.
// The Owner is needed only when GitHub refused that merge.
function autolandMerges(item, state) {
  return state._head === item.head && state.merge_refused_head !== item.head;
}

async function manualReason(api, pr, item, ci, state) {
  const blocked = pr.mergeable_state === "blocked" && !autolandMerges(item, state);
  if ((blocked || item.retryReview) && pr.user?.type === "Bot" && ci.review) return "review";
  const reason = state.escalated_head === item.head ? state.escalated : "";
  if (/new governance policy/i.test(reason)) return "manual";
  const files = await api.pages("pulls/" + item.pr + "/files");
  return files.some(f => f.status === "added" && /^(?:\.github\/)?governance\/policy\.json$/.test(f.filename))
    ? "policy" : null;
}

function needsDecision(ev, ci, labels, approved) {
  if (!ci.ready || approved?.current) return false;
  if (approved?.old || approved?.invalidated) return ev.current || !ci.green;
  if (labels.includes(LABEL) || ev.state.escalated_can_approve === false || ev.state.tier === "GREEN") return false;
  return ev.prior && (ev.current || ci.needsOwner || labels.includes("needs-human"));
}

export function mergeAllowed(pr) {
  return ["clean", "unstable", "has_hooks"].includes(pr.mergeable_state);
}

async function actionFor(api, pr, item, ev, ci, labels, approved, reviewed) {
  if (updateCandidate(ci, approved) && await behind(api, pr, ci.tip)) return "update";
  if (!mergeAllowed(pr) && (reviewed || pr.mergeable_state !== "blocked")) return null;
  const decide = needsDecision(ev, ci, labels, approved);
  // A renewal only writes the label. Autoland updates the branch and carries it over the same diff.
  if (decide && approved) return "renew";
  // Every other action but the branch update above needs the live base.
  if (ci.tip !== pr.base.sha) return null;
  if (decide) return "decision";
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
  if (kind === "update") item.changesWorkflow = await changesWorkflow(api, item.pr);
  return {
    ...item, kind, title: pr.title, base: pr.base.sha, ref: pr.base.ref,
    tip: kind === "update" ? ci.tip : undefined,
    deploy: ev.deploy || labels.some(l => l.includes("deploy")), event: approved?.event,
    labels: labels.sort().join("\n"), fingerprint: ci.fingerprint, tier: ev.state.tier === "YELLOW" ? "YELLOW" : "RED",
  };
}
