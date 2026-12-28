# Roles and authority

Authority belongs to roles, not to machines or agent products. A host may play
several roles; its local config lists them.

## Identities

| Identity | Kind | Who uses it | Can | Cannot |
| --- | --- | --- | --- | --- |
| Builder App | GitHub App, 1-hour tokens | supervised workstation coding agents via `AgentOpsBroker` (Claude Code, Codex, Antigravity, ...) | push branches, open and update pull requests, comment | merge to the default branch, dispatch workflows, change settings or secrets |
| Autofix App (`agentops-autofix`) | GitHub App, 1-hour tokens | hosted `Builder autofix` workflow (`builder` environment) only | push fix commits to existing PR branches, open one weekly repair PR per repository on `chore/weekly-cleanup-*`, read PRs, post/delete claim comments, react to review findings, open `needs-human` issues (`Contents: write`, `Issues: write`, `Pull requests: write`) | modify `.github/workflows/`, merge to default branch, dispatch workflows, change settings or secrets; never treated as supervised push proof on funds-path code |
| Coordinator App | GitHub App, 1-hour tokens | the coordinator only | everything Builder can, plus add `agent-approved` and merge when checks are green | dispatch workflows, change settings, secrets, environments, or branch rules |
| Owner | personal account | the owner | `owner-approved`, settings, secrets, IAM, deploys, money and trading switches | — |

Both Apps have `actions: read` only, so neither can start a deployment workflow.
The CI App (`actions: write`, held only by the `Autoland` workflow) starts, disables
or enables workflows that a repository's policy lists for agents
([design.md](design.md#ops-workflows-agents-can-request)); no host holds it.
Merge gates verify who added `agent-approved` (Coordinator) and
`owner-approved` (owner), so the labels cannot be forged by another identity.

## What agents may do without asking

- Commit, push branches, open pull requests, address review findings, and
  update branches with new commits (never rebase and force-push a reviewed branch).
- Coordinator: merge once every required check is green and the repository's
  merge path is satisfied, then continue the follow-on wiring.

## Automatic merging

The Coordinator role does not run on any development host. The `Autoland`
workflow in this repository holds the Coordinator and CI App keys in the
`coordinator` environment (main branch only) and runs `bin/agentops-autoland`
immediately per pull request when the webhook router dispatches PR, review
receipt, CI, or ops-issue events, plus a router Cron Trigger fallback
(`7,37 * * * *`: `autoland-health` every 30 minutes and `autoland-reconcile` +
watchdog hourly at `:07` UTC). Each run evaluates once and
exits: it merges green Builder pull requests, labels `agent:needs-fix` for CI or
merge blockers (never for advisory AI review findings), reruns infrastructure
flakes, updates branches behind the base, or escalates with `needs-human`.
Rules come from each repository's policy; see [design.md](design.md) and
[router.md](router.md).

## What stays with the owner

- Deploys and anything where a merge triggers a deploy (`merge_deploys`; check
  the repository's docs and the default branch's non-Actions checks before
  merging).
- Secrets, IAM, environments, organization settings, branch rules, and trust-root
  `owner_approval_paths`.
- Money and trading controls: live switches, limits, approval/frozen files
  (`v2_policy_v1.json`), risk tier, and any funds-path
  deny-list change that lacks positive GitHub push-activity proof from the
  Builder App or Owner (ordinary supervised business/funds-path PRs outside
  trust-root `owner_approval_paths` merge via `agent-approved` after CI passes).
- Any change that loosens a safety or governance rule, changes to `AgentOps`
  itself, or uncertain classifications.
- The `owner-approved` label; protected-branch bypass; `--admin` merges.

When one of these is needed, stop that action, say exactly what is needed and
why, and continue with the rest of the work.

## Where work is recorded

- Code and decisions: pull requests in each repository.
- Task briefs, reports, handoffs, host inventory: the private records repository.
  Anything with real hostnames, accounts, or infrastructure IDs goes there, not here.
- Agents' private memory is a cache, not the source of truth: durable rules
  belong in this repository or in the organization `.github` repositories.

## Host credential boundaries and central AI gateway

- **Owner's Mac**: keeps the full personal Owner `gh` login for Owner operations, while Builder App private keys stay exclusively in `AgentOpsBroker` (never on development hosts).
- **VPS / remote development hosts (`dev` account)**: stay completely credential-free on GitHub and cloud admin APIs (no personal `gh` login, no Builder App private key, no cloud admin tokens); supervised coding agents (`Claude Code`, `Codex`, `Antigravity`, ...) connect through the `AgentOpsBroker` local Unix socket proxy to request short-lived, single-repository tokens.
- **Gated Owner box (optional remote Owner-approval box)**: when Owner-level cloud provisioning (for example `gcloud`), Owner `gh` actions, or authenticated browser audits are needed away from the Mac, a remote host may maintain a separate, locked-by-default Linux account isolated from the daily development account:
  - **Locked by default**: zero processes run while locked; the development account cannot read its home directory, secrets, or local browser/viewer sockets, and host firewall rules block it from the tailnet and browser debugging interfaces.
  - **Explicit Owner unlock only**: unlocked solely by the Owner tapping an approval card on a dedicated Telegram bot (separate from the webhook router), with automatic lock on task completion or timeout.
  - **Agent-agnostic, single-agent model**: no separate coding agent runs inside the box; once unlocked, any coding agent under the development account runs commands or browser automation there through the root-owned gate runner. The development account cannot read the box's credentials while it is locked. While it is unlocked, commands run with the box's full rights and could read them, so the agent does only what the card names and never prints or copies a credential out.
  - **Live browser takeover**: interactive sign-in or verification uses a tailnet-only web/VNC viewer so the Owner can complete login from a phone browser and immediately hand the session back.
  - **Hard limits unchanged**: broker, banking, primary email, and password-manager logins remain prohibited inside the box, and it never bypasses `PrGovernance`, `owner-approved`, or funds-path controls.
- Downstream workflow AI calls route through the central AI gateway (`CodeGovernanceLab/AiTaskService`, OIDC `refs/heads/main`) by scenario rather than storing vendor API keys in individual repositories.
- Legacy remote executor tooling (`dsh` / `agentops-executor`) and direct-PEM host setups are retired.
