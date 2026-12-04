# Webhook router and Autoland setup

The coordinator role runs in this repository, not on a development host:

```
GitHub (checks done, review status, label) --webhook--> agentops-router (Cloudflare Worker)
    --repository_dispatch "autoland" {repo, ref}--> Autoland workflow --> merge or leave a note
Autoland schedule (hourly) --> reconcile pass for missed events
```

## Owner setup (once)

1. **Keys.** In the Coordinator App settings, generate two private keys: one for
   the Autoland workflow, one for the router. Never send them through chat.
2. **Autoland environment** (`coordinator`, deployment branch `main` only), secret
   `COORDINATOR_PRIVATE_KEY` = the first key.
3. **Router environment** (`router-production`, branch `main`, required reviewer
   = owner), secrets:
   `CLOUDFLARE_API_TOKEN` (Workers Scripts: Edit on the target account),
   `CLOUDFLARE_ACCOUNT_ID`, `ROUTER_WEBHOOK_SECRET` (random, e.g.
   `openssl rand -hex 32`), `ROUTER_COORDINATOR_PRIVATE_KEY` = the second key.
4. **Deploy.** Run the "Deploy webhook router" workflow and approve it. The log
   shows the `workers.dev` URL.
5. **Webhook.** In the Coordinator App settings: Webhook active, URL = the router
   URL, secret = `ROUTER_WEBHOOK_SECRET`; subscribe to *Check suite*, *Pull
   request*, *Pull request review*, *Status*.
6. Remove the Coordinator key from any development host.

## Behaviour

- The router verifies the signature, maps the event to a pull request number or
  head sha, and dispatches. It never merges and holds no merge logic.
- Default-branch check suites without a pull request are ignored, so Autoland's
  own runs do not trigger more runs.
- Autoland runs evaluate once and exit; concurrent events for the same pull
  request queue behind each other.
