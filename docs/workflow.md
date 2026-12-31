# Development workflow

Every host is a development host. No host merges and no host is required for
merging: hosts can be added, replaced or retired without moving merge rights.

```
any development host: coding agent writes code
  -> push a branch and open a pull request as the Builder App
GitHub: CI checks + advisory AI review (e.g. Codex App)
  -> webhook (checks done, review receipt comment, labels, ops issues) -> router Worker
  -> Autoland workflow (Coordinator App): merge when green, otherwise label `agent:needs-fix` or `needs-human`
  -> Builder autofix workflow (`agentops-autofix` App): dispatched asynchronously on `agent:needs-fix` (+ 2h fallback poll)
  -> router Cron Trigger (`7,37 * * * *`): `autoland-health` every 30m, `autoland-reconcile` fallback + watchdog hourly (`:07` UTC)
```

## Who does what

| Actor | Where | Does | Holds |
| --- | --- | --- | --- |
| Interactive agents (Claude Code, Codex, Antigravity, ...) | Owner's Mac or credential-free VPS | write code, push branches, open and update pull requests | `AgentOpsBroker` Unix socket proxy or revocable device token (Builder App key stays in `AgentOpsBroker` only; VPS hosts hold no GitHub credentials), model logins |
| Unattended autofix (`Builder autofix`) | GitHub Actions (`builder` environment) | claim and fix `agent:needs-fix` PRs unattended | dedicated `agentops-autofix` App key (`AUTOFIX_APP_PRIVATE_KEY`), central AI gateway OIDC token (`AI_GATEWAY_URL`; no static LLM API keys) |
| Central AI gateway (`AiTaskService`) | shared Cloudflare Worker | route scenario-based workflow AI calls (`cheap_text`, `vision`, `quality_text`, `review`, `coding_agent`, `flagship_audit`, `flagship_second`) | vendor API keys in gateway production environment only; callers use GitHub Actions OIDC (`refs/heads/main`) |
| AI reviewers | GitHub reviewer App (e.g. Codex) | post advisory PR review comments (optional receipt-based bots if listed in `AGENTOPS_REVIEWER_LOGINS`) | their own App keys |
| Coordinator | `Autoland` workflow + router Worker | merge green Builder pull requests through each repository's gate | Coordinator key in encrypted secrets only |
| Owner | personal account (full `gh` login on the Owner's Mac) | deploys, secrets, IAM, settings, authority grants, merges that deploy | personal login |

## Rules for agents

- Work only through the Builder identity; never use a personal login.
- Branch from the default branch with a type prefix (`feat/`, `fix/`, `docs/`,
  `chore/`, `refactor/`, `test/`, `ci/`); name the agent in the commit author and
  in `## AI assistance`.
- Start every session with `agentops tasks`: fix PRs labelled
  `agent:needs-fix` that are yours (or claimable, after `agentops tasks claim`)
  before new work.
- Put `Agent: <tool>@<host>` on its own line in every PR body; that agent owns
  the PR until it merges.
- Run the repository's local checks before pushing; fill in the pull request
  template.
- Never push to the default branch, force-push a reviewed branch, add
  `owner-approved`, or merge. Fix review findings with new commits.
- An `owner-approved` label is bound to the head it was added on. When the base
  branch moves, a verified two-parent merge from Autoland or `gh pr update-branch`
  can carry approval. For an external update, the commit preceding the Owner
  label must be the merge's first parent. The PR's own normalized diff (`merge-base(base, head)..head`) must be
  byte-identical to the approved head's (`gates/owner_carry.py`). A
  conflict-resolution edit, a new commit, an unfetchable approved head or a
  label from anyone but the Owner voids it; the hold label still blocks. The
  state comment records old head, new head, patch-id and `carried`.
- When another pull request merges first, Autoland updates an approved branch itself if
  the diff provably stays the same: GitHub's merge preview shows it, or the base changed
  none of the pull request's files. This can repeat, up to five base merges in a row; the
  merged head is always compared with the head the Owner approved. Such an update does
  not restart the advisory review window. An approval that cannot carry goes back to the
  Owner. Do not merge the base branch locally from a VPS: that commit is unsigned and
  voids the approval.
- To run a verification workflow that needs a manual start, add the label
  `agentops:run/<file>.yml` to your PR; it runs only if the repository lists it
  in `autoland.agent_dispatch`. Use synthetic data, never real accounts.
- After opening the pull request, nothing else is needed: Autoland merges it
  when checks and review are green. If it labels `agent:needs-fix`, its comment
  lists the blockers; push fixes to the same branch.
- Optional async fix callback: when `AGENTOPS_FIX_CALLBACK_URL` is set in the
  `coordinator` environment, Autoland sends a signed HTTP `POST` (`schema_version: 1`,
  `X-AgentOps-Event: agent:needs-fix`, optional `X-AgentOps-Signature-256` from
  `AGENTOPS_FIX_CALLBACK_SECRET`) with at-least-once delivery per `(head, blocker fingerprint)`
  so any external bot, queue, or Builder runner can wake up asynchronously. Consumers
  should deduplicate on `(head_sha, fingerprint)`. Delivery is fail-open and never
  blocks labeling or state updates.
- Unattended Builder fix loop (host- and agent-agnostic): the hosted
  `Builder autofix` workflow uses its own dedicated `agentops-autofix` GitHub
  App (`AUTOFIX_APP_PRIVATE_KEY` in the `builder` environment, keeping the
  Builder App key exclusive to `AgentOpsBroker`), is dispatched asynchronously
  by the router whenever a Builder PR is labelled `agent:needs-fix` (with a
  2-hour scheduled poll as a safety fallback), and any development host can also
  run `bin/agentops-fix-worker` with `AGENTOPS_FIX_RUNNER` set to any local
  coding CLI. Before claiming anything it probes the gateway's `coding_agent`
  scenario (failing closed when `AI_GATEWAY_URL` is configured without
  `AI_GATEWAY_TOKEN`); while no vendor answers, the run ends without a claim, so an outage
  or an exhausted subscription never spends a PR's attempts and the loop resumes
  by itself. A used-up subscription is a quiet pause (autofix is optional and has
  no paid fallback); any other refusal turns the scheduled poll red. It claims one eligible PR via `agentops-claim`, checks out the
  branch in an isolated worktree, feeds the blockers/review findings to the
  configured runner, and hands the new commit back to Autoland. Because
  `agentops-autofix` is a distinct GitHub App, Autoland's GitHub-native push
  activity check immediately distinguishes unattended autofix commits from
  supervised workstation pushes. The owner is only notified when Autoland
  escalates to `needs-human` (Telegram decision card).
- Weekly review follow-up (`gates/weekly_fix.py`): reviews are advice and never block
  a merge, so the same scheduled worker also collects P0 and P1 findings that the
  configured reviewers left on pull requests merged in the last 90 days. It handles
  one repository per poll, most severe first, and opens at most one repair pull
  request per repository a week. Each finding gets one attempt,
  recorded as an "eyes" reaction on the review comment; a thumbs-down dismisses it.
  Up to five findings go into one pull request of at most 5 files and 200 lines, which
  passes the normal gates. Findings on trading, governance, workflow, dependency or data
  paths, findings on a weekly repair, and failed repairs go into one `needs-human` issue
  per repository for a supervised session. A used-up AI quota leaves everything
  unmarked for a later poll. `--dry-run` lists the open findings. Repositories where
  the autofix App cannot write, such as the governance repositories, are left alone.
- Weekly structure clean-up (`gates/structure_cleanup.py`): when that follow-up has nothing
  to do, the worker removes one block of copied code (10 to 60 equal lines), one in seven
  days over all repositories with `"weekly_cleanup": true` in their `autoland.json`.
  Repositories take turns. Each attempt is noted first in the closed issue "Weekly
  structure clean-up log" of that repository, so no block is tried twice.
  A change that leaves the copy or adds another one is refused. The limits of
  the review follow-up apply, and the pull request passes the normal gates.

## When a pull request does not merge

Cleanup is off unless policy explicitly sets
`autoland.closed_branch_grace_days` to a positive integer. Add `keep-branch`
before closing to keep the head. The `agentops:branch-removed` label records
an attempt and prevents retries even if the comment fails.

If automatic restoration fails or cannot be confirmed, the PR keeps the label
and is excluded from future cleanup. Use **Restore branch** on the PR page to
recover the branch.

| Label | Meaning | Who acts |
| --- | --- | --- |
| `agent:needs-fix` | failing check, merge conflict, or (in opt-in `required` review mode only) blocking finding listed in the Autoland comment | the owner agent; any agent after the lease |
| `needs-human` | no progress, RED-tier change (money/trading controls, funds-path deny-list without supervised push proof, releases without rollback, new access, deleted data, rule loosening, uncertain), or escalated YELLOW change | Coordinator for stalled fixes, Owner for actionable decisions |
| `do-not-merge/hold` | a person paused it | the person who set it |

### Fewer Owner taps

- Two or more READY PRs (RED or escalated YELLOW) share one Telegram batch card with a two-step `Approve all N`; each PR
  is re-validated right before its own approval (see [router.md](router.md)). One such PR keeps the
  single card.
- Docs-only and tests-only PRs drop from RED to YELLOW when they are RED only because of
  repo-level reasons (the coordinator repository itself, or `merge_deploys`); this never raises a
  tier and never applies to uncertain classifications:
  - Protected paths disqualify the whole PR before either branch is considered (old and new
    path of a rename): `AGENTS.md`, `CLAUDE.md`, `GEMINI.md`, `.github/**`, `governance/**`,
    `policy*.json`, `CODEOWNERS`, other governance docs, owner-approval paths and any
    red/owner path list. So `tests/AGENTS.md` stays RED.
  - Documentation means every changed path is `*.md` or `docs/**`.
  - Tests-only means every changed path is a test file (no docs mixed in), the diff is
    additions-only (no deleted line, no deleted or renamed file) and the repository is not
    funds-path (`funds_path_repo`, declared `funds_paths`, or a funds-like repository name). In a
    funds-path repository a test-related file is never downgraded, wherever it lives (`docs/**`
    included). Any deletion keeps the tier.
  - A PR mixing docs and tests keeps its tier.
  - Any other mix of files keeps today's tier.

Infrastructure flakes are rerun and branches behind the base are updated
automatically. When checks fail on a branch that is behind, Autoland first updates it
once, because the base may already hold the cure; only checks that fail again become a
fix request. This skips approved, held, claimed, conflicting and funds-path PRs. A PR still blocked after `stuck.max_fix_rounds` (default 5) fix
rounds goes to the owner; see [design.md](design.md#progress-and-round-limits).
