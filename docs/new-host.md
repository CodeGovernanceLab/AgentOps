# Bringing up a new host

Nothing is migrated from the old host. Every credential is issued fresh and the
old host's credentials are revoked.

## 1. Bootstrap

```sh
git clone https://github.com/CodeGovernanceLab/AgentOps ~/AgentOps
~/AgentOps/bootstrap.sh <role> [<role> ...]
```

The first run creates `~/.config/agentops/config` from `config.example`
(mode 600). Fill in the placeholders.

## 2. Credentials the owner issues

| Host / Role | Credential | How |
| --- | --- | --- |
| Owner's Mac (`workstation` + Owner) | Personal Owner `gh` login + `AgentOpsBroker` | Keep full personal `gh` login for Owner operations; agent clones under `AGENTOPS_AGENT_DIR` push as Builder via `AgentOpsBroker` (no Builder PEM on the host) |
| VPS / remote host (`workstation`) | `AgentOpsBroker` Unix socket proxy or revocable device token | Keep the host completely credential-free on GitHub (no personal `gh` login, no Builder PEM); issue a per-device Broker entry and install `agentops-builder` |
| any | the coding agent's own login | log in on the host |

The Coordinator role does not run on development hosts: its private key lives
only in the `coordinator` environment of GitHub Actions ([docs/router.md](router.md)).
Direct Builder PEM files on workstations and the legacy `executor` role are retired.

Issue one Broker device entry per host so a lost host is revoked alone. Never send
tokens or keys through chat or commit them.

## 3. Verify

```sh
~/AgentOps/bootstrap.sh workstation   # runs agentops doctor at the end
```

## Retiring a host

1. Revoke that host's `AgentOpsBroker` device entry.
2. Log the host out of its model providers and coding agents.
3. Remove the host from the inventory in the private records repository.
