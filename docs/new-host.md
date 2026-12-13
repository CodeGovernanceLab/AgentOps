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

| Role | Credential | How |
| --- | --- | --- |
| workstation (Broker mode, recommended) | Broker device token or local proxy socket | Issue a per-device token in the Broker policy; install `agentops-builder` (no Builder PEM on the host) |
| workstation (direct PEM fallback) | Builder key | App settings -> Private keys -> Generate; copy to `~/.config/agent-apps/` (mode 600) |
| executor | model provider logins | log in on the host; no GitHub credential |
| any | the coding agent's own login | log in on the host |

The Coordinator role does not run on development hosts: its private key lives
only in the `coordinator` environment of GitHub Actions ([docs/router.md](router.md)).

Generate one key per host so a lost host is revoked alone. Never send keys
through chat or commit them.

## 3. Verify

```sh
~/AgentOps/bootstrap.sh <role> [<role> ...]   # runs agentops doctor at the end
```

## Retiring a host

1. Revoke that host's Broker device entry (or delete its private keys in each App's settings).
2. Log the host out of its model providers and coding agents.
3. Remove the host from the inventory in the private records repository.
