# AgentOps

Role-based tooling and rules for coordinating AI coding agents across
repositories. The goal: any host can be replaced and any coding agent can take
over without copying credentials around.

## Roles

| Role | Does | GitHub identity | Holds |
| --- | --- | --- | --- |
| coordinator | integrates work, opens and merges pull requests | Builder and Coordinator Apps | App keys for this host |
| executor | runs coding agents and returns patches | none | model provider logins only |
| workstation | interactive agents next to the owner | Builder App, inside the agent directory | Builder key for this host |
| owner | approvals, settings, secrets, deploys | personal account | personal login |

Design: [docs/design.md](docs/design.md). Details and authority limits: [docs/roles.md](docs/roles.md).

## Quick start

```sh
git clone https://github.com/CodeGovernanceLab/AgentOps
cd AgentOps
./bootstrap.sh coordinator      # or executor / workstation
# fill in ~/.config/agentops/config, place keys, then:
./bootstrap.sh coordinator
```

`bootstrap.sh` ends with `agentops doctor`. Full steps: [docs/new-host.md](docs/new-host.md).
Agent-specific setup: [docs/agents.md](docs/agents.md).

## Usage

```sh
agentops gh builder pr create -R <owner>/<repo> ...
agentops gh coordinator pr merge 12 -R <owner>/<repo> --squash
agentops doctor
agentops-pr land <owner>/<repo> 12              # coordinator: merge once green
agentops-executor run <task-id> [brief.md]       # coordinator: run a task on the executor
```

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) and [SECURITY.md](SECURITY.md).

## License

Licensed under the [MIT License](LICENSE).
