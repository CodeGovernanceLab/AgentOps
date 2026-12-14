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
| Endless patch loops | OpenHands stuck detector: stop on repetition and lack of progress, not on a fixed count | progress fingerprints; no round limit |
| Per-repository merge rules | Prow/Tide, Mergify, Kodiak: declarative per-repo config, one bot enforces, blocking labels | `autoland` block in each repository's policy |

## Roles

| Role | Runs on | Identity | Does |
| --- | --- | --- | --- |
| Developer | any development host (interactive agents) | Builder App | writes code, opens PRs, fixes its own PRs |
| Executor | any host, no GitHub credentials | none | runs a task for a developer and returns a patch |
| Reviewer | GitHub reviewer App (e.g. Codex) | reviewer App | advisory PR review comments (optional receipt-based bots listed in `AGENTOPS_REVIEWER_LOGINS`) |
| Coordinator | `Autoland` workflow + webhook router | Coordinator App | evaluates PRs, labels state, merges green PRs, escalates |
| CI rerunner | `Autoland` workflow | CI App (`actions: write` only) | reruns failed jobs classified as infrastructure flakes |
| Owner | personal account | personal login | major decisions only (see Escalation) |

## Pull request lifecycle

Labels carry the state; the Coordinator sets them after every evaluation.

```
opened ──> checks + review ──> green ──────────────────────────> merged
               │
               ├─ infra flake ──> CI rerun ──> (re-evaluate)
               ├─ behind/conflict ──> agent:needs-fix (update branch)
               ├─ failing check / blocking finding ──> agent:needs-fix ──> author pushes ──> (re-evaluate)
               ├─ no progress (stuck) ──> needs-human
               └─ owner path / merge deploys / major ──> needs-human
```

- `agent:needs-fix`: the Coordinator comments what blocks (check names, log
  excerpt, blocking findings) and labels the PR. The author agent fixes on the
  same branch with new commits.
- `needs-human`: the PR is assigned to the owner and the owner is mentioned in
  a comment, so GitHub notifies them. Nothing else notifies.
- `do-not-merge/hold`: set by a person; the Coordinator never merges a held PR.
- Autoland acts for the authors in `AGENTOPS_AUTHORS` (default: the Builder
  App). Adding a user account covers pull requests agents opened under it before
  the Builder identity existed; that account keeps drafts or `do-not-merge/hold`
  for anything it does not want merged automatically.

## Ownership and leases

- The PR body names the owner agent: `Agent: <tool>@<host>`.
- At session start every agent runs `agentops tasks`, which lists PRs labelled
  `agent:needs-fix` that it owns, and claims one with `agentops claim <pr>`
  (a claim comment with a lease expiry).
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

The reconcile pass picks these issues up (Builder-authored, open), removes each
label, acts once, comments the result, and closes the issue when every action
succeeded. A failed action is not retried; the agent asks again. The lists are read
from the default branch's policy (an owner path) or the owner's
`AGENTOPS_POLICY_OVERRIDES`. Unlike `agent_dispatch`, listed workflows run reviewed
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

## Escalation (what reaches the owner)

| Agents handle | Owner handles |
| --- | --- |
| failing tests, lint, types, formatting | stuck PRs (no progress) |
| review findings at blocking severity | P0 security findings, leaked credentials |
| infrastructure flakes (rerun) | deploys, secrets, IAM, trading, money |
| workflow edits that stay unprivileged (read-only `permissions`, no secrets, environment, OIDC, privileged triggers or self-hosted runners, all `uses:` SHA-pinned), action pins to default-branch or tagged commits | workflow edits touching secrets, environments, OIDC, write permissions, privileged triggers or self-hosted runners; deleted or renamed workflows |
| conflicts, branch behind base | authority grants, governance and policy changes |
| dependency updates | merges in `merge_deploys` repositories, `owner_paths` |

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
- Top-level `ai_review` defaults to `advisory`. The first evaluation of each
  head starts a 30-minute wait, including time spent running checks. On the
  next evaluation after a receipt or the deadline, Autoland follows the
  existing checks, risk gate and approval rules. The Owner Decision Card
  reports the count and highest severity or flags a missing receipt. AI
  feedback alone never triggers a fix request in this mode.
- Set `ai_review_wait_minutes` in organization Autoland defaults or Owner
  overrides (zero skips the wait). The repository `autoland` block also
  accepts this setting where the repository policy schema permits it.
- With no reviewer bot listed in `AGENTOPS_REVIEWER_LOGINS`, no receipt can
  arrive, so the advisory wait is skipped.
- With `"ai_review": "required"`, the advisory timer has no effect. Missing
  receipts still escalate after `stuck.max_hours`, and unresolved findings
  with unknown severity still block. Only Owner overrides can waive that wait.
- Changes to governance files (`.github/governance/`, `governance/policy.json`,
  `governance/merge_gate.py`, `CODEOWNERS`) always go to the owner.
- State comments count only from the Coordinator bot account. Claims are posted
  by the Builder bot and coordinate cooperating agents; they are not a security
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
