# AGENTS.md

Rules for AI agents and maintainers working in `CodeGovernanceLab/AgentOps`.
`CLAUDE.md` and `GEMINI.md` contain only `@AGENTS.md`.

## What this repository is

Role-based tooling and rules that let any host or coding agent take over work
across the owner's repositories without migrating credentials. Read
[docs/roles.md](docs/roles.md) before acting in any repository.

## Layout

- `bin/agentops-token` — mints short-lived GitHub App installation tokens; git credential helper.
- `bin/agentops` — `doctor`, `gh` wrapper, `git-setup`.
- `bin/agentops-autoland` — Coordinator evaluator run by the `Autoland` workflow.
- `bin/agentops-weekly-report` — weekly report of GREEN and YELLOW auto-approved merges.
- `bin/agentops-monthly-audit` — monthly multi-model post-merge audit sampling auto-approved merges to flag missed RED items.
- `bin/agentops-tasks` — developer side of the fix loop (`agentops tasks`).
- `bin/agentops-fix-worker` — host- and agent-agnostic Builder worker that claims and fixes `agent:needs-fix` PRs via `AGENTOPS_FIX_RUNNER`.
- `bin/agentops-pr` — manual helpers to wait for checks or land a pull request.
- `bin/agentops-executor` — retired legacy remote-executor helper (kept for compatibility only; do not use for new hosts).
- `gates/` — allowlisted private merge-gate loader, `pr_files.py` (waits for the full file list), `owner_carry.py` (same-diff id for carrying `owner-approved` across a base update), review receipt parser, three-tier notification classifier (`notification_tier.py`), the rules for what needs the Owner (`owner_scope.py`, for workflows `workflow_effect.py`), `merge_limits.py` (brake and revert for a red default branch, waiting time for new versions), `merge_refusal.py` (after GitHub refused a merge), `router_client.py` (signed requests to the router), `autofix_pause.py` (the daily notice when autofix cannot work), workflow timers (`timers.py`), and model vendor resolution / HTTP audit client (`cross_vendor_review.py`, used by `bin/agentops-monthly-audit`; AI reviews are advisory).
- `guards/` — leak and cloud-naming checks for every coding tool: `install.py` puts one copy on the machine and registers it with the tools in `tools.json`; `leak_guard.py --git <hook>` is the same check as a Git hook; `rules/` holds the shared personal rules.
- `vps-tools/` — portable remote-builder host tools (`ownergate/` dynamic Telegram approval gate with FIFO queue and lazy GUI; `smart-run` adaptive host/cgroup/PSI/load concurrency gate).
- `router/` — Cloudflare Worker that turns Coordinator App webhooks into Autoland runs.
- `bootstrap.sh` — prepares a host for its roles, then runs the doctor.
- `config.example` — the only place host-specific values are described.
- `docs/` — development workflow, deployment patterns, roles and authority, router setup, new-host steps, per-agent setup.
- `tests/` — offline tests (`bash tests/run.sh`); CI runs them with shellcheck.

## Local checks

```sh
bash tests/run.sh
```

## Rules for this repository

- Public repository: no real hostnames, IP addresses, ports, account names, key
  paths, project numbers, or personal details. Use `<placeholders>`; real values
  live in the local config or the private records repository.
- Never print a token or read a private key's contents in logs, tests, or chat.
- Scripts stay role-based: no branch on machine names.
- English Conventional Commits, headers at most 72 characters; fill in
  `.github/pull_request_template.md`.
- Never push to `main`, force-push reviewed branches, or use `--admin`; never
  add or remove `owner-approved`.
