# Development workflow

Every host is a development host. No host merges and no host is required for
merging: hosts can be added, replaced or retired without moving merge rights.

```
any development host: coding agent writes code
  -> push a branch and open a pull request as the Builder App
GitHub: CI checks + AI review (per-account reviewer Apps)
  -> webhook (checks done, review status, labels) -> router Worker
  -> Autoland workflow (Coordinator App): merge when green, otherwise note for a human
  -> hourly reconcile pass catches missed events
```

## Who does what

| Actor | Where | Does | Holds |
| --- | --- | --- | --- |
| Interactive agents (Claude Code, Cursor, Antigravity, ...) | any development host | write code, push branches, open and update pull requests | that host's Builder key, model logins |
| Executor agents (dsh, Codex, ...) | an executor host | run a task and return a patch; the dispatching host pushes it | model logins only |
| AI reviewers | reviewer Workers | post review receipts on every pull request (primary provider with a fallback) | their own App keys |
| Coordinator | `Autoland` workflow + router Worker | merge green Builder pull requests through each repository's gate | Coordinator key in encrypted secrets only |
| Owner | personal account | deploys, secrets, IAM, settings, authority grants, merges that deploy | personal login |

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
- Split code logic changes from large data or generated file updates (`>= 500`
  changed lines in `.json`/`.csv`/`.sql`, etc.) into separate pull requests so
  AI review keeps `coverage: complete` and Autoland can merge cleanly. Enforced
  by `bin/agentops-pr-scope` (waivable only via the `allow-mixed-diff` label).
- Never push to the default branch, force-push a reviewed branch, add
  `owner-approved`, or merge. Fix review findings with new commits.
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
- Unattended Builder fix loop (host- and agent-agnostic): any development host
  (VPS, workstation, mini) can run `bin/agentops-fix-worker` on a timer with
  `AGENTOPS_FIX_RUNNER` set to any local coding CLI. It polls `agent:needs-fix`,
  claims one eligible PR via `agentops-claim`, checks out the branch in an isolated
  worktree, feeds the blockers/review findings to the configured runner, and hands
  the new commit back to Autoland. The owner is only notified when Autoland
  escalates to `needs-human`.

## When a pull request does not merge

| Label | Meaning | Who acts |
| --- | --- | --- |
| `agent:needs-fix` | failing check, blocking finding or conflict (listed in the Autoland comment) | the owner agent; any agent after the lease |
| `needs-human` | no progress, or a decision reserved for the owner (deploy, owner paths, P0) | the owner, notified by GitHub |
| `do-not-merge/hold` | a person paused it | the person who set it |

Infrastructure flakes are rerun and branches behind the base are updated
automatically. There is no fixed number of fix rounds; see
[design.md](design.md#progress-instead-of-round-limits).
