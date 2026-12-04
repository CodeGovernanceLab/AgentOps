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
- Run the repository's local checks before pushing; fill in the pull request
  template.
- Never push to the default branch, force-push a reviewed branch, add
  `owner-approved`, or merge. Fix review findings with new commits.
- After opening the pull request, nothing else is needed: Autoland merges it
  when checks and review are green, or leaves a note for a human.

## When a pull request does not merge

Autoland leaves it open when a check fails, a review finding blocks, the
branch conflicts, or the repository is excluded because merging deploys. The
run summary of the `Autoland` workflow says which. The author agent fixes and
pushes again; excluded repositories wait for the owner.
