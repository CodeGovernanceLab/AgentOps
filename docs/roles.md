# Roles and authority

Authority belongs to roles, not to machines or agent products. A host may play
several roles; its local config lists them.

## Identities

| Identity | Kind | Who uses it | Can | Cannot |
| --- | --- | --- | --- | --- |
| Builder App | GitHub App, 1-hour tokens | every coding agent (Claude, dsh, Codex, Cursor, Antigravity, ...) | push branches, open and update pull requests, comment | merge to the default branch, dispatch workflows, change settings or secrets |
| Coordinator App | GitHub App, 1-hour tokens | the coordinator only | everything Builder can, plus add `agent-approved` and merge when checks are green | dispatch workflows, change settings, secrets, environments, or branch rules |
| Owner | personal account | the owner | `owner-approved`, settings, secrets, IAM, deploys, money and trading switches | — |

Both Apps have `actions: read` only, so neither can start a deployment workflow.
Merge gates verify who added `agent-approved` (Coordinator) and
`owner-approved` (owner), so the labels cannot be forged by another identity.

## What agents may do without asking

- Commit, push branches, open pull requests, address review findings, and
  update branches with new commits (never rebase and force-push a reviewed branch).
- Coordinator: merge once every required check is green and the repository's
  merge path is satisfied, then continue the follow-on wiring.

## Automatic merging

The Coordinator role does not run on any development host. The `Autoland`
workflow in this repository holds the Coordinator key in the `coordinator`
environment (main branch only) and runs `bin/agentops-autoland`:

- per pull request, when the webhook router dispatches an event (checks
  finished, review status changed, label added); and
- as an hourly reconcile pass, for missed events.

Setup and event flow: [router.md](router.md).

Each run evaluates once and exits. It merges pull requests authored by the
Builder App once every check has finished without failure and the repository's
gate agrees (the trusted `governance/merge_gate.py` where present, otherwise
`agentops-pr land`). Repositories where a merge deploys are excluded in the
workflow and stay with the owner.

## What stays with the owner

- Deploys and anything where a merge triggers a deploy (check the repository's
  docs and the default branch's non-Actions checks before merging).
- Secrets, IAM, environments, organization settings, branch rules.
- Live or paper trading, position sizing, stop-loss switches, any money movement.
- The `owner-approved` label; protected-branch bypass; `--admin` merges.

When one of these is needed, stop that action, say exactly what is needed and
why, and continue with the rest of the work.

## Where work is recorded

- Code and decisions: pull requests in each repository.
- Task briefs, reports, handoffs, host inventory: the private records repository.
  Anything with real hostnames, accounts, or infrastructure IDs goes there, not here.
- Agents' private memory is a cache, not the source of truth: durable rules
  belong in this repository or in the organization `.github` repositories.

## Executors

Executors hold no GitHub or cloud credentials. `agentops-executor run` stages
the worktree, sends the task through the gate, and applies the returned diff;
the coordinator then pushes and opens the pull request with the Builder identity, naming the executor in the commit
author and in `## AI assistance`.
