# AgentOps

Role-based tooling and rules for coordinating AI coding agents across
repositories. The goal: any host can be replaced and any coding agent can take
over without copying credentials around.

## Roles

| Role | Does | Runs on | Holds |
| --- | --- | --- | --- |
| developer (`workstation`) | coding agents push branches and open pull requests | Owner's Mac or credential-free VPS | `AgentOpsBroker` Unix socket proxy or revocable device token (Builder App key stays in `AgentOpsBroker` only), model logins |
| autofix (`builder` env) | hosted `Builder autofix` fixes `agent:needs-fix` PRs unattended | the `Builder autofix` workflow (GitHub Actions) | dedicated `agentops-autofix` App key (`AUTOFIX_APP_PRIVATE_KEY`, no Builder/Coordinator keys), central AI gateway OIDC token |
| coordinator | evaluates and merges green Builder pull requests | the `Autoland` workflow (GitHub Actions) | Coordinator key in a main-only environment secret |
| reviewer | advisory AI review comments (optional receipt-based bots) | GitHub reviewer App (e.g. Codex) | its own keys |
| owner | approvals, settings, secrets, deploys | personal account (full Owner `gh` login on the Owner's Mac) | personal login |

Development flow: [docs/workflow.md](docs/workflow.md). How projects are deployed: [docs/deployment.md](docs/deployment.md). Design: [docs/design.md](docs/design.md). Details and authority limits: [docs/roles.md](docs/roles.md). Unattended AI maintenance limits: [docs/ai-maintenance.md](docs/ai-maintenance.md).

## Quick start

```sh
git clone https://github.com/CodeGovernanceLab/AgentOps
cd AgentOps
./bootstrap.sh workstation
# fill in ~/.config/agentops/config and configure AgentOpsBroker (no Builder PEM on the host), then:
./bootstrap.sh workstation
```

`bootstrap.sh` ends with `agentops doctor`. Full steps: [docs/new-host.md](docs/new-host.md).
Agent-specific setup: [docs/agents.md](docs/agents.md).

## Usage

```sh
agentops gh builder pr create -R <owner>/<repo> ...
agentops doctor
agentops-pr land <owner>/<repo> 12              # coordinator: merge once green
agentops tasks                                   # PRs waiting for a fix by an agent; `agentops tasks claim <repo> <n>`
```

## Scheduled workflow watchdog

A scheduled-workflow retry/recovery watchdog lives in `watchdog/` and is available as
`bin/agentops-watchdog`. It is migrated from a retired private controller;
see [docs/watchdog.md](docs/watchdog.md).

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) and [SECURITY.md](SECURITY.md).

## License

Licensed under the [MIT License](LICENSE).
