# AI-agent governance design

Status: accepted (owner, 2026-12-04). Implementation follows this document; later changes update it.

## Goals

- Coding agents do the work end to end, including fixing their own failures.
- People handle only major decisions and pull requests that agents cannot move
  forward. Routine failures never wait for a person.
- No development host is special. Merging, reviewing and escalation run in
  hosted services; any host can be replaced.
- Every repository declares its own rules; the machinery is shared.

## Prior art

| Concern | Mature pattern | Adopted as |
| --- | --- | --- |
| Who fixes a failing PR | Copilot coding agent: the agent that owns the PR iterates on review comments and failing checks on the same branch | the author agent owns its PR until merge |
| Endless patch loops | OpenHands stuck detector: stop on repetition, lack of progress, or bounded retries | progress fingerprints + `stuck.max_fix_rounds` (default 5) |
| Per-repository merge rules | Prow/Tide, Mergify, Kodiak: declarative per-repo config, one bot enforces, blocking labels | `autoland` block in each repository's policy |

## Roles

| Role | Runs on | Identity | Does |
| --- | --- | --- | --- |
| Developer | Owner's Mac or credential-free VPS (interactive agents via `AgentOpsBroker`) | Builder App | writes code, opens PRs, fixes its own PRs |
| Autofix | `Builder autofix` workflow (GitHub Actions) | Autofix App (`agentops-autofix`) | unattended fixes for `agent:needs-fix` PRs outside funds-path deny-list |
| Reviewer | GitHub reviewer App (e.g. Codex) | reviewer App | advisory PR review comments (optional receipt-based bots listed in `AGENTOPS_REVIEWER_LOGINS`) |
| Coordinator | `Autoland` workflow + webhook router | Coordinator App | evaluates PRs, labels state, merges green PRs, escalates |
| CI rerunner | `Autoland` workflow | CI App (`actions: write` only) | reruns failed jobs classified as infrastructure flakes, starts due timers and allowlisted workflows |
| Owner | personal account (full `gh` login on the Owner's Mac) | personal login | major decisions only (see Escalation) |

## Pull request lifecycle

Labels carry the state; the Coordinator sets them after every evaluation.

```
opened ──> checks + review ──> green ──────────────────────────> merged
               │
               ├─ infra flake ──> CI rerun ──> (re-evaluate)
               ├─ behind base ──> Autoland updates branch (except unapproved funds-path) ──> (re-evaluate)
               ├─ merge conflict ──> agent:needs-fix ──> author pushes ──> (re-evaluate)
               ├─ failing check / blocking finding ──> agent:needs-fix ──> author pushes ──> (re-evaluate)
               ├─ no progress (stuck) ──> needs-human
               └─ owner path / merge deploys / major ──> needs-human
```

- `agent:needs-fix`: the Coordinator comments what blocks (check names, log
  excerpt, blocking findings) and labels the PR. The author agent fixes on the
  same branch with new commits.
- `needs-human` lists stalled fixes in the run summary of the daily digest, not on Telegram:
  they ask nothing of the Owner. For Owner decisions, Autoland assigns the PR to the Owner and posts a
  Decision Card comment tagged `[RED]` or `[YELLOW]`. `agentops-router` forwards
  that comment as a Telegram decision card (and also alerts Telegram on critical
  non-PR workflow failures and watchdog alarms). Urgent `RED` cards make a sound;
  other `RED` and all `YELLOW` cards arrive at once without one, with the same buttons,
  and the daily digest repeats those still open. `GREEN` PRs never send a card
  and appear only in the weekly report.
- `do-not-merge/hold`: set by a person; the Coordinator never merges a held PR.
- [Limits on unattended merging](#limits-on-unattended-merging) can hold a PR that is ready.
- Autoland acts for the authors in `AGENTOPS_AUTHORS` (default: the Builder
  App). Adding a user account covers pull requests agents opened under it before
  the Builder identity existed; that account keeps drafts or `do-not-merge/hold`
  for anything it does not want merged automatically.

Closed branch cleanup is off by default. To opt in, explicitly set
`autoland.closed_branch_grace_days` to a positive integer in policy.
Cleanup requires readable, nonempty organization Autoland settings,
repository policy and sibling `autoland.json`, plus any configured overrides.

Run `bin/agentops-autoland --sweep-closed-branches` in a separate daily job
with its own timeout and concurrency group. Reconcile never runs cleanup.
Each run searches up to two owners with at most four searches and considers
two candidates total, checking at most one PR per repository.
Set `AGENTOPS_DRY_RUN=1` to preview without writing.

Only configured authors' unmerged PRs closed for that many whole days
qualify. The head must be unchanged, unprotected and in the same repository.
Default, `main`, `master`, `release/*`, `hotfix/*` and dependency bot branches
stay. An open or recently active PR on the head or `keep-branch` blocks removal.

An existing `agentops:branch-removed` label or removal comment marker blocks
another attempt. The Coordinator confirms the label before deleting at the
recorded SHA. An unconfirmed deletion leaves the label in place. After
confirmation, the Coordinator rechecks the PR and other PRs on that head
before commenting.

Any conflict or failed check triggers an attempt to recreate the ref at that
SHA. The Coordinator removes the label only after confirming the restored ref
and SHA. Otherwise the label stays on the PR and excludes it from future
cleanup.

GitHub cannot update PRs and refs atomically. A reopen can race the last
check, and a job timeout stops cleanup immediately, even during recovery.
If the branch is missing, use **Restore branch** on the PR page.

## Limits on unattended merging

Two limits (`gates/merge_limits.py`) hold a ready PR back, also one the Owner approved. A hold is
noted once in the state comment, asks nobody, and ends by itself.

- **Red default branch.** Autoland reads the newest result of each required check on the last five
  commits of the default branch. While one is a failure, a PR merges only when it contains the newest
  commit, so a repair can get in. Cancelled and running checks do not count, and neither do checks
  that are not required. A repository without required checks has no such brake.
- **New versions.** A Dependabot PR waits until each proposed version is `dependabot_min_age_days`
  (default 3) old, counted from the first proposal. Versions from the organizations in
  `AGENTOPS_OWNERS` do not wait. Security updates cannot be told apart, so they wait as well, unless
  the Owner approves the PR. A lower value counts as a loosened rule.

The hourly sweep also looks for the merge that broke a default branch. It runs the failed jobs once
more. When they fail again, and an earlier commit passed, it opens GitHub's own revert of that merge.
Only merges by the Coordinator are reverted, each at most once, and a revert is never reverted. The
revert is an ordinary PR with the same checks and tiers. If GitHub refuses it (a conflict, or workflow
files), the Owner gets one message.

## Ownership and leases

- The PR body names the owner agent: `Agent: <tool>@<host>`.
- At session start every agent runs `agentops tasks`, which lists PRs labelled
  `agent:needs-fix` that it owns, and claims one with
  `agentops tasks claim <owner/repo> <pr>` (a claim comment with a lease expiry).
- If the owner agent does not claim within the repository's `lease_hours`, the
  PR becomes claimable by any developer agent on any host. No host or agent
  product is designated as a fallback; `agentops tasks` shows claimable work to
  whichever agent runs next.
- If nobody claims it before `stuck.max_hours`, it becomes `needs-human`, like
  any other PR that stops making progress.

## Progress and round limits

After each evaluation the Coordinator records a fingerprint in a hidden state
comment on the PR: failing check names with a normalized first error line, plus
the identifiers of blocking review findings.

- Different or shrinking fingerprints mean progress: keep `agent:needs-fix`.
- The same fingerprint `stuck.same_fingerprint` times in a row, an A-B-A
  oscillation, or a growing number of blocking findings means stuck:
  `needs-human`.
- `stuck.max_fix_rounds` (default 5): a head that is still blocked after that
  many fix pushes becomes `needs-human`. Set `0` to turn the cap off.
- `stuck.max_hours` is a coarse safety budget per PR, not a work limit.

Against over-engineering:

- In required mode, only findings at or above the blocking threshold enter
  the fix loop. The threshold mirrors the PrGovernance
  gate: the repository's `blocking_severity_by_tier` entry or
  `blocking_severity`, at most `P1` on R0/R1 when the policy has no per-tier
  field. An `owner-approved` label bound to the head accepts the milder
  findings of receipts posted before the label, never of later ones.
- Re-review of a fix judges the lines the fix changed; untouched code does not
  gain new requirements in the same PR.

## Per-repository policy

Each repository declares Autoland settings either in an `autoland` block of its
governance policy (`.github/governance/policy.json` for public repositories,
`governance/policy.json` for private ones) or in a sibling
`.github/governance/autoland.json` (`governance/autoland.json` for private
repositories), which is already covered by the `.github/governance/` owner path.
Organization `.github` repositories hold defaults in `.github/governance/autoland.json`
(or `governance/autoland.json`); a repository overrides only what differs.

```json
"autoland": {
  "enabled": true,
  "merge_deploys": false,
  "ai_review_wait_minutes": 30,
  "blocking_severity": "P2",
  "owner_paths": [],
  "lease_hours": 12,
  "stuck": { "same_fingerprint": 3, "oscillation": true, "max_hours": 72, "max_fix_rounds": 5 }
}
```

`merge_deploys: true` (for example a reviewer Worker built on merge) turns every
merge into `needs-human` until the owner adds `owner-approved`. `owner_paths`
lists paths whose changes always need the owner.

Precedence: built-in defaults < organization `.github/governance/autoland.json`
< repository policy < the owner-reviewed private overrides file
(`AGENTOPS_POLICY_OVERRIDES_REPO` secret + `AGENTOPS_POLICY_OVERRIDES_PATH`,
default `autoland/policy-overrides.json`, fail-closed when configured) <
the optional emergency `AGENTOPS_POLICY_OVERRIDES` secret of this repository's
`coordinator` environment (JSON keyed by `owner/repo`), which takes effect
immediately without a pull request. Both repo pointer and emergency JSON stay
secrets so public run logs show `***` instead of private repository names.

Owner overrides add to the workflow lists (`ops_dispatch`, `ops_toggle`,
`agent_dispatch`) and the protection lists (`owner_paths`, `red_paths`,
`funds_paths`, `unattended_funds_deny_paths`, `required_checks`) of the lower
layers (`gates/policy_layers.py`). An empty list clears one on purpose. Every other
value replaces the lower one. List a workflow in the repository itself, and use an
override only for what must stay private.

## Verification workflows agents can run

Agents cannot start workflows themselves (both Apps have `actions: read`), so
deploy workflows stay out of their reach. Verification workflows that need a manual
start (screenshots, visual checks, long suites) are listed per repository in
`autoland.agent_dispatch`. An agent adds the label `agentops:run/<file>.yml` to
its PR; Autoland removes the label and, if the file is listed, starts the
default-branch version of that workflow with the CI App and input `pr`, so a PR
cannot change what runs. Listed workflows must accept `pr` and check out that
pull request themselves, and because they run pull request code they must use a
read-only `GITHUB_TOKEN` and no secrets. Results
come back as checks and artifacts, which the Builder App can read.

Verification must not need real accounts or personal data: workflows render
with synthetic or demo data, so their artifacts are safe even in public
repositories. Production checks that need real credentials stay with the owner.

## Ops workflows agents can request

Routine operations that need no judgement (starting a read-only audit, pausing or
resuming a research schedule) go through the same CI App, so no development host
holds a key that can start workflows. An agent opens an issue in the target
repository with one or more labels:

| Label | Effect | Allowed when the file is listed in |
| --- | --- | --- |
| `agentops:run/<file>.yml` | start the default-branch workflow with no inputs | `autoland.ops_dispatch` |
| `agentops:disable/<file>.yml` | disable the workflow | `autoland.ops_toggle` |
| `agentops:enable/<file>.yml` | enable the workflow | `autoland.ops_toggle` |

GitHub limits label names to 50 characters. For a longer file name, use the bare label
`agentops:run`, `agentops:disable` or `agentops:enable` and list the files in the issue
body, one `agentops-workflow: <file>.yml` line each. The same allowlists apply.

The router dispatches `issues` webhook events immediately (with the hourly
reconcile pass as fallback) for open Builder-authored ops issues. Autoland
removes each label, acts once, comments the result, and closes the issue when
every action succeeded. For Builder requests, include a note such as
`Note: per Owner decision` in the issue body. Successful toggles with a note
share one informational Telegram message per ten-minute window. Other ops
disables alert immediately. The daily job also reports a paused `Builder autofix`
(for example, quota used up) on its first day and then every Monday. It checks
workflows still disabled by GitHub inactivity or manually disabled without a
matching Coordinator ops receipt in the previous reporting day ending at 01:00 UTC.
In Broker mode, development hosts request ops issues through the server-side
`relay-ops` channel (`agentops-builder ops run|enable|disable`) without holding
`issues: write` locally. A failed action is not retried; the agent asks again.
The allowlists are read from the default branch's policy (an owner path), the
private `AGENTOPS_POLICY_OVERRIDES_REPO` file, or the emergency
`AGENTOPS_POLICY_OVERRIDES` secret. Unlike `agent_dispatch`, listed workflows run reviewed
default-branch code and may use secrets, so list only workflows that are read-only
or safe to repeat. Never list a workflow that deploys or writes secrets, IAM or
trading state. Give the environment such a workflow uses a main-only branch policy,
so only the reviewed definition can reach its credentials.

## Dependency updates

With `dependabot[bot]` in `AGENTOPS_AUTHORS`:

- Update types in `autoland.dependabot_auto` (default `patch` and `minor`, by
  semver from the verified Dependabot commit message; `0.x` minor bumps count as
  major) merge once every check is green, without AI review.
- Major, grouped or unparsable updates are ordinary work (`dependabot_major:
  review`, the default). The usual AI review policy applies. Failing
  checks go to `agent:needs-fix`, so any developer agent adapts the code to the
  new version on the same branch; no progress escalates as usual. A repository
  that wants the owner to decide majors sets `dependabot_major: owner`.
- All of them first wait `dependabot_min_age_days`
  (see [Limits on unattended merging](#limits-on-unattended-merging)).

## Escalation and three-tier Owner notifications

Autoland classifies every pull request from **governance-native signals only**
(changed paths, complete diff patches, base vs. head policy/CODEOWNERS/workflow
files, repository policy, verified Dependabot metadata, and `risk-gate`). Local
coordinator reviews or prose claims in PR bodies/comments are never used as
signals. When classification is uncertain (truncated file list, incomplete diff,
unreadable policy, or unknown keys), Autoland **defaults to `RED`**.

| Tier | Scope | Handling | Notification |
| --- | --- | --- | --- |
| **RED** | In funds-path repositories money/trading (live switches, limits, approval files, frozen items `v2_policy_v1.json`, risk tier, deploy files, login code); in every repository any funds-path deny-list change from `docs/ai-maintenance.md` that lacks positive GitHub push-activity proof from the Builder App or Owner, or triggers any unattended signal), a release on merge that nothing undoes (`merge_deploys` without `auto_rollback`), new access (credential files, cloud permissions, a workflow that gains access or loses a guard), stored-data deletion (`DROP`/`TRUNCATE`/unconditioned `DELETE`), any change that loosens a safety or governance rule, changes to the Coordinator repository itself, or uncertain classification | Always the Owner (`owner-approved`); an independent AI pre-audit writes the plain-language brief while the decision stays human | Urgent RED: immediate Owner Decision Card with sound (2+ READY PRs share one card, releases included); non-urgent RED: silent card + daily digest reminder |
| **YELLOW** | Governance changes that strictly tighten rules or only touch docs (without weakening mandatory rules), and workflow changes that gain no access, lose no guard and check no less (`gates/workflow_effect.py`), including verified pins of trusted actions (`CodeGovernanceLab/PrGovernance`, `actions/*`, `github/*`, or default-branch configured `trusted_actions`) | Merges like GREEN once the required checks and `risk-gate` pass. AI reviews are advice and never a condition (unless the repository sets `ai_review: required`) | No card; listed separately in the weekly merge report |
| **GREEN** | Ordinary code, ordinary docs, verified patch/minor dependency updates, and Coordinator-supervised business PRs (including IB/QPK funds-path code with positive GitHub push-activity proof from the Builder App or Owner and no unattended signal, which merge via `agent-approved` after CI passes; AI review remains advisory by default) | Existing Autoland auto-merge once CI and policy checks pass | No card; listed in the weekly merge report (`bin/agentops-weekly-report`, `.github/workflows/weekly-report.yml`) |

Hardened funds-path supervision proof (`verify_supervised_push_proof` and
`detect_unattended_agent` in `gates/notification_tier.py`):
- `Builder autofix` runs under its own dedicated `agentops-autofix` GitHub App
  (`AUTOFIX_APP_PRIVATE_KEY` in the `builder` environment), while the Builder
  App key stays exclusively inside `AgentOpsBroker` (supervised workstation
  sessions).
- A PR touching the funds-path deny-list can be `GREEN` **only** when GitHub's
  native `/repos/{owner}/{repo}/activity` push data positively proves that the
  push actor of the current `head_sha` is the Builder App (`AGENTOPS_BUILDER_LOGIN`)
  or the Owner (`AGENTOPS_OWNER_LOGIN`), and no later commit on the PR was
  pushed by the autofix App (`AGENTOPS_AUTOFIX_LOGIN`) or `qsl-ai-fixer[bot]`.
- Missing, unreadable, incomplete (truncated/looped pagination), or ambiguous
  `/activity` data fails closed to `RED`. PR text, labels, and branch names are
  never treated as supervision proof.
- When a funds-path PR without an Owner approval is behind its base branch, Autoland skips automatic
  Coordinator `update-branch` (which would create a Coordinator-pushed head) and
  posts a note asking the Builder (workstation via Broker) or Owner to update
  the branch so supervised push proof is preserved. With an Owner approval, Autoland
  updates the branch itself, but only when the approval carries over the same diff.
- Existing unattended signals remain active as additional `RED` triggers:
  unattended author bot (`agentops-autofix[bot]`, `qsl-ai-fixer[bot]`), branch
  prefix (`ai-fix/`, `autofix/`, `builder-autofix/`, `chore/weekly-cleanup-`),
  PR label (`ai-fix`, `builder-autofix`, `unattended-ai`, `batch-hygiene`), or
  Builder/Autofix-bot-authored `<!-- agentops-claim {"agent":"actions-autofix@github",...} -->`
  comment.

Changes are judged by their effect (`gates/owner_scope.py`, `gates/workflow_effect.py`), with the
same rules in every repository, new ones included. The Owner decides what moves real money, gives new
access, deletes data, loosens a rule, or goes live without a way back. What does none of that merges
once its checks pass, and the weekly fix run and the monthly audit look at it afterwards. What the
rules cannot tell stays `RED`. While GitHub has not listed all changed files, or when nothing changes
any more, Autoland waits instead of asking (`gates/pr_files.py`); after `stuck.max_hours` it asks.

- Words like `limit`, `approval` or `login` count only in funds-path repositories. Elsewhere they are
  ordinary code. Key files, `.env` files, permission files and new cloud grants count everywhere.
- A workflow change needs the Owner when the workflow
  - gains a secret, a write permission, an environment, an own runner, code of a new third party, or,
    while it holds access, a trigger that starts unreviewed code (a workflow that already held a secret
    or an environment may exchange one own runner for another);
  - loses its permission limit, its environment, or a condition on who or which branch may start it;
  - checks pull requests less than before, or is a deleted check;
  - deploys in a funds-path repository, or is named there after orders or money.
- Any other workflow edit merges, also when the workflow already holds access. That access can be used
  by a change of the scripts it calls just as well, so a card for the workflow file alone adds little.
- A change of the central settings that only registers timers or watches is routine. Timers of a deploy
  or money workflow on the funds path, and removing a watch, need the Owner.

`auto_pins`, `auto_workflows` (both on by default), `red_paths`, `owner_paths`, and a file named by
itself in `owner_approval_paths` make one repository stricter. A whole folder of workflows or
governance files in `owner_approval_paths` does not: it says what kind of file it is, and the rules
for that kind decide. Two settings state facts, and adding them needs the Owner:
- `deploy_paths: ["cloudflare"]`: what `merge_deploys` publishes. Changes elsewhere do not go live
  and are judged like any other. Without it every merge counts as a deploy.
- `auto_rollback: true`: a release that fails its checks after the merge returns to the version before
  it, without a person. Such a repository needs no card for going live.

When GitHub leaves a large diff out of its file list, Autoland compares the two versions itself
(`gates/full_patch.py`); what it cannot compare stays uncertain.

A change that drops tables or columns, or empties a table, is always `RED`.

Post-merge assurance: the **monthly multi-model audit** (`bin/agentops-monthly-audit`,
`.github/workflows/monthly-audit.yml`) samples auto-approved merges to find one that
should have been RED. It runs in `AgentOps` (keeping cross-org
`COORDINATOR_PRIVATE_KEY` isolated and private-repo diffs redacted), repeats the
tier classification and asks the central AI gateway (`cgl-ai-gateway`) via GitHub
Actions OIDC for two independent flagship opinions under the
`union_of_blockers_no_majority_override` contract: verbatim quote-verified
consensus/blocker grouping, `summary_markdown` without raw model prose, and
secret/private-repo redaction rules.

Note on strict repositories: if a repository's `risk-gate` policy strictly
demands `owner-approved` (without `or agent-approved`) on a `YELLOW` path,
Autoland still respects `risk-gate` and escalates with the `[YELLOW]` tier shown
on the card. PrGovernance accepts the Coordinator's `agent-approved` for workflows and
governance files from the release that judges them by effect; before that they still escalate.

| Agents handle | Owner handles |
| --- | --- |
| failing tests, lint, types, formatting (GREEN) and stalled fixes | Owner approval when required checks pass |
| infrastructure flakes (rerun) | all RED PRs (money/trading, releases without rollback, new access, deleted data, rule loosening, uncertain) |
| conflicts, branch behind base | any PR whose `risk-gate` asks for `owner-approved` |
| ordinary code, docs, patch/minor dependency updates (GREEN) | Coordinator repository changes, `owner_paths` |
| rule-tightening/docs governance updates, workflow and timer changes without new access (YELLOW) | monthly multi-model audit flags for missed RED merges |

## Trust boundaries

- Only the Coordinator App can update default branches (repository rules);
  Builder pushes branches only.
- The Coordinator never executes unreviewed code from the repository it
  evaluates. Private repositories may omit a vendored `governance/merge_gate.py`
  and use the pinned canonical `CodeGovernanceLab/PrGovernance` copy declared in
  `gates/allowlist.json` (`canonical_gate`); any vendored copy runs only if its
  sha256 is in `gates/allowlist.json`, otherwise the PR is escalated.
- Owner and account identifiers come from repository variables, not committed
  files.
- Review gating uses head-bound receipts; GitHub conversation resolution is not
  required, so agents never resolve review threads to pass a gate.
- Review evidence is the reviewer receipt comment from a listed reviewer bot
  (`AGENTOPS_REVIEWER_LOGINS`; empty means nothing counts). Commit statuses such
  as `ai-review` are not evidence for Autoland, because any workflow can post
  them as `github-actions[bot]`.
- Review trigger & resilience model: `agentops-router` sends `repository_dispatch`
  and evaluates immediately on PR, review receipt (`issue_comment`), and CI
  (`check_suite` / `status`) webhooks; the router Cron Trigger (`7,37 * * * *`)
  drives `autoland-health` every 30 minutes (`:07`/`:37`) and `autoland-reconcile`
  fallback + watchdog hourly (`:07` UTC), while
  `.github/workflows/autoland-health.yml` keeps a 6-hour schedule fallback
  (`17 */6 * * *`).
- GitHub starts scheduled runs hours late and drops many. For workflows where that
  matters, the Owner overrides hold `timers`: a workflow file with `every_minutes`
  (30 to 1440) or a UTC `cron` line, and optional `inputs`. The health check starts it
  with the CI identity, up to 30 minutes after the planned time, when its newest run on
  the default branch is older than that (`gates/timers.py`). Make sure that a manual run
  with these inputs behaves like a scheduled one. `disabled_manually` workflows are skipped;
  `disabled_inactivity` is reported as a timer problem (`autoland-health`). Where a late
  GitHub `schedule` run does harm, remove it: the entry under `timers` is enough for
  the router to alert on failures with zero `event=schedule` history
  (`router/src/workflow_alerts.js`).
- At its monthly limit the central AI gateway refuses a caller until the next month. The job
  `ai-allowance.yml` sends one message at 80 % and one at 95 % (`gates/ai_allowance.py`) and
  never changes a limit. It knows only the gateway's address and signs in with GitHub OIDC,
  so gateway, router and this job may each run in an account of their own.
- A run that never starts, or waits for an offline runner, sends no webhook. For workflows
  under `run_watch` in Owner overrides, the router checks once daily (09:07 UTC) without a
  runner (`max_open_hours`, `max_age_days`), alerting, reminding weekly, and reporting
  recovery (`router/src/run_watch.js`).
- The weekly report names pull request checks that take over 5 minutes in at least half of
  their runs, and repositories whose jobs waited over 10 minutes for a machine
  (`gates/check_speed.py`). It says nothing while both limits are kept, and blocks nothing.
- With `BILLING_WIF_PROVIDER`, `BILLING_SERVICE_ACCOUNT` (variables) and `BILLING_TABLE`
  (secret, the BigQuery billing export) the weekly report also says when Google Cloud costs
  over 30 % and over USD 5 more than in the same days of the month before
  (`gates/cloud_cost.py`). Without them it is silent.
- When GitHub returns `mergeable_state=unknown`, Autoland retries with backoff
  `(5s, 10s, 15s)` (`DEFAULT_MERGEABLE_RETRY_DELAYS`, configurable via
  `AGENTOPS_MERGEABLE_RETRY_DELAYS`) before waiting so transient GitHub
  recomputations do not stall merges.
- A change that matches no workflow path filter gets no CI check at all. When no
  check is required and none reported for 10 minutes, Autoland goes on if the
  Owner approved this head, and otherwise asks with a Decision Card
  (`gates/ci_wait.py`). It never merges on silence alone, because silence can also
  mean broken CI. A missing required check or a running check still waits.
- Telegram fallbacks: when the central AI gateway (`AI_GATEWAY_URL` /
  `AI_GATEWAY_TOKEN`) is unset or fails, Owner Decision Cards fall back cleanly to the PR
  author note; when interactive Telegram secrets are unset, cards retain plain-text
  next-step instructions; when `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` are unset or
  Telegram returns an error, delivery fails open without blocking Autoland state updates.
- `owner_approval_paths` in repository policies cover trust roots only; business
  and funds-path PRs outside those paths clear via `agent-approved` after CI
  passes (subject to the positive supervision proof above).
- Top-level `ai_review` defaults to `advisory` (`block-severe` and `required`
  also supported). In `advisory`/`block-severe` modes, the first evaluation of
  each head starts a 30-minute wait (`ai_review_wait_minutes`) that a receipt
  ends early. `owner-approved` does not shorten it: an approval recorded before
  the review finishes cannot have considered its findings. `advisory` never
  blocks; `block-severe` allows missing receipts after the window but blocks on
  severe unresolved findings.
- External contributor PRs (outside `AGENTOPS_AUTHORS`) are skipped by Autoland
  and `Builder autofix`; see [external-pr.md](external-pr.md).
- Set `ai_review_wait_minutes` in organization Autoland defaults, the private
  policy-overrides repository (`AGENTOPS_POLICY_OVERRIDES_REPO`), or emergency
  Owner overrides (`0` skips the wait). The repository `autoland` block also
  accepts this setting where the repository policy schema permits it.
- With no reviewer bot listed in `AGENTOPS_REVIEWER_LOGINS`, no receipt can
  arrive, so the advisory wait is skipped.
- With `"ai_review": "required"`, the advisory timer has no effect. Missing
  receipts still escalate after `stuck.max_hours`, and unresolved findings
  with unknown severity still block. Only Owner overrides can waive that wait.
- Changes to governance files (`.github/governance/`, `governance/policy.json`,
  `governance/merge_gate.py`, `CODEOWNERS`) are evaluated against base vs. head
  content: any loosening or uncertain edit is `RED` (always Owner); provably
  tightening-only or docs-only edits are `YELLOW` (merged once the hard
  gates pass). Dropping a `CODEOWNERS` rule for one path that exists
  neither on the target branch nor in the pull request loosens nothing.
- State comments (`<!-- agentops-state ... -->`) count **only** from the Coordinator bot account;
  forged copies from any other user or bot are ignored. Claims are posted by the
  Builder or Autofix bot to coordinate cooperating agents and are not a security
  boundary.
- Pull requests that change this repository (the Coordinator itself) always go
  to the owner.
- The `coordinator` and `router-production` environments must allow deployments
  from `main` only; otherwise a branch could run a modified workflow with the keys.
- Only PRs that target the default branch are merged. GitHub API errors leave
  the PR undecided; they never read as "no checks".

## Owner steps (once)

Create the CI App; store the Coordinator, router and CI keys plus the Cloudflare
token as environment secrets; set the account variables (`AGENTOPS_OWNERS`,
`AGENTOPS_OWNER_LOGIN`, `AGENTOPS_BUILDER_LOGIN`, `AGENTOPS_AUTHORS`,
`AGENTOPS_COORDINATOR_LOGIN`, and optionally `AGENTOPS_REVIEWER_LOGINS` when
using receipt-based review gating); enable the Coordinator webhook and events;
approve the router deployment; configure the `builder` environment if using
hosted `Builder autofix`; remove the conversation-resolution requirement from
repository rules; install any advisory review App (such as Codex) on target
accounts.
