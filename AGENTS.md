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
- `bin/agentops-pr` — coordinator: wait for checks, land a green pull request.
- `bin/agentops-executor` — coordinator: send a task to the executor gate, apply the returned patch.
- `bootstrap.sh` — prepares a host for its roles, then runs the doctor.
- `config.example` — the only place host-specific values are described.
- `docs/` — development workflow, roles and authority, router setup, new-host steps, per-agent setup.
- `tests/run.sh` — offline tests; CI runs them with shellcheck.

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
