# AI maintenance boundaries

Purpose: keep the quant system running unattended by letting AI handle routine maintenance inside fixed boundaries, while every decision about money stays with frozen rules or the Owner.

Adopted by the Owner on 2026-12-14. The Owner does not read code: every escalation reaches the Owner as a plain-language risk card (what changes, worst case, whether money is touched, whether it can be undone).

## Principle
AI maintains the system; it never makes trading decisions. Orders are computed only by the frozen strategy and enforced by the pilot risk layer. AI output is data, never authorization.

## Pipeline
1. **Detect** — heartbeats, runtime guards, daily digest, platform health monitor, credential-expiry calendar, CI failures, Dependabot. Any anomaly opens one issue (deduplicated per signal per day).
2. **Diagnose** — the issue triggers the matching allowlisted read-only diagnostic through `agentops-builder ops run` (e.g. heartbeat failure → `diagnose-account-facts-coverage.yml`); results are posted back to the issue, redacted.
3. **Fix (level 1, unattended)** — the unattended autofix agent (`AgentOps` `builder-autofix`, authenticated to the central AI gateway `cgl-ai-gateway` via GitHub Actions OIDC) may open a PR only inside the allowed scope below. The PR goes through the normal gates; Autoland merges only R0/R1 and clean R2 outside the funds-path deny-list.
4. **Escalate (level 2)** — anything outside the scope, any failed fix, or two consecutive failures of the same signal → `needs-human` plus a plain-language Telegram card: what happened, impact, recommended action, risk. The Owner approves or rejects.

## Scope table
| AI may do unattended | AI may draft; Owner must approve | AI must never do |
|---|---|---|
| Run allowlisted read-only diagnostics; read logs | Any change under the funds-path deny-list (below) | Enable trading switches, enable features, deploy to live |
| Fix docs, tests and non-funds code | Governance files, workflows, branch rules | Change limits, approvals, risk tier, capital |
| Dependency patch/minor updates (existing Dependabot policy) | Deployment configuration and environment variables | Release or reset loss locks, bypass FUSE or the halt |
| Re-run failed workflows; re-enable allowlisted monitors (`ops enable`) | Disabling a monitor (`ops disable`, Owner notified) | Touch secrets, IAM, tokens or broker credentials |
| Open issues and summaries | Strategy, research parameters, admission decisions | Merge its own funds-path changes |

## Funds-path deny-list for unattended agents
Unattended agents (no coordinator session in the loop) must not get an automatic merge for changes touching:
- IB: `src/interactive_brokers_platform/application/` (pilot, pre-submit guard, execution, rebalance), `entrypoints/`, `main.py`, order/settlement routes.
- QPK: `src/quant_platform_kit/common/` (execution state, pilot reservations, cap port), `risk/`, `ibkr/`.
- QRS: runtime control, halt, account facts receivers.
- Frozen items: `v2_policy_v1.json`, `FuseControl/goldens/`, trading switches.
Such PRs are labelled `needs-human` and carry a `[RED]` risk card. Enforcing this boundary uses a separate `agentops-autofix` GitHub App for `builder-autofix` (keeping the Builder App key exclusively in `AgentOpsBroker`) plus positive GitHub `/repos/{owner}/{repo}/activity` push-actor verification: a funds-path PR stays `GREEN` (merging via `agent-approved` after CI, with advisory AI review) **only** when the push actor of `head_sha` is the Builder App or Owner and no later commit was pushed by `agentops-autofix[bot]` or `qsl-ai-fixer[bot]`; missing or ambiguous activity data fails closed to `RED`.

## Budget and models
Level 1 uses the cheap gateway models; the monthly cross-model audit is the only flagship-API use. Each agent run is bounded: one issue, one PR, a fixed token/time budget; no retries beyond one.

## Implementation steps (Batch 1, no trading-code change)
1. Adopt this document (AgentOps docs; Owner approval because it is governance).
2. Add the funds-path deny-list to the unattended autofix agent (`AgentOps` `builder-autofix`): matching PRs → `needs-human` + risk card.
3. Wire detect → issue → allowlisted diagnostic → issue comment.
4. Telegram card one-tap approve/reject (previously planned after Stage A; moved forward).
