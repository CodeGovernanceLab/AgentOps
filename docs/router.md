# Webhook router and Autoland setup

The coordinator role runs in this repository, not on a development host:

```
GitHub (checks done, review receipt comment, label) --webhook--> agentops-router (Cloudflare Worker)
    --repository_dispatch "autoland" {repo, ref}---------> Autoland workflow --> merge or leave a note
    --repository_dispatch "builder-autofix" {repo, pr}---> Builder autofix workflow (on agent:needs-fix)
    --Telegram alert-------------------------------------> Owner (decision cards & non-PR workflow failures)
agentops-router Cron Trigger (hourly)
    --Autoland watchdog check----------------------------> Telegram alert if stale or failing
    --repository_dispatch "autoland-reconcile"-----------> Autoland workflow --> reconcile pass for missed events
```

## Owner setup (once)

1. **Apps.** Create a CI App with only `Actions: read and write` (plus metadata),
   installed on every account. Generate keys: one Coordinator key for Autoland,
   one Coordinator key for the router, one CI key. Never send them through chat.
2. **Repository variables** (this repository): `AGENTOPS_OWNERS` (space
   separated accounts), `AGENTOPS_OWNER_LOGIN` (who is assigned on
   `needs-human`), `AGENTOPS_COORDINATOR_APP_ID`, `AGENTOPS_CI_APP_ID`,
   `AGENTOPS_BUILDER_LOGIN` (Builder App bot login),
   `AGENTOPS_AUTHORS` (space separated PR authors Autoland acts for;
   default: the Builder bot; add a user login to include PRs that agents opened
   under that account), `AGENTOPS_COORDINATOR_LOGIN` (forwarded to both Autoland
   and the router Worker; works with or without the `[bot]` suffix), and
   optionally `AGENTOPS_REVIEWER_LOGINS` (space separated receipt-posting
   reviewer bot logins; leave empty to skip advisory receipt waits when using
   advisory-only review Apps).
3. **`coordinator` environment** (deployment branch `main` only): secrets
   `COORDINATOR_PRIVATE_KEY`, `CI_PRIVATE_KEY`, and optionally
   `AGENTOPS_POLICY_OVERRIDES` (JSON, for example repositories whose merge deploys),
   `TELEGRAM_BOT_TOKEN`, and `TELEGRAM_CHAT_ID`.
4. **`router-production` environment** (deployment branch `main` only, no required
   reviewer: the router PR was already reviewed):
   secrets `CLOUDFLARE_API_TOKEN` (Workers Scripts: Edit), `CLOUDFLARE_ACCOUNT_ID`,
   `ROUTER_WEBHOOK_SECRET` (random), `ROUTER_COORDINATOR_PRIVATE_KEY`, and
   optionally `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`.
5. **Deploy**: a merge to `main` that touches `router/` deploys automatically; run the
   "Deploy webhook router" workflow by hand for the first deploy or a redeploy. The log
   shows the `workers.dev` URL.
6. **Webhook** on the Coordinator App: active, URL = router, secret =
   `ROUTER_WEBHOOK_SECRET`, events *Check suite*, *Issue comments*,
   *Pull request*, *Pull request review*, *Status*, *Workflow run*.
7. **Repository rules**: do not require conversation resolution (review gating
   uses head-bound receipts).
8. Remove Coordinator keys from development hosts.

## Behaviour

- The router verifies the signature, maps the event to a pull request number or
  head sha, and dispatches. It never merges and holds no merge logic.
- Default-branch check suites without a pull request are ignored, so Autoland's
  own runs do not trigger more runs.
- Autoland runs evaluate once and exit; concurrent events for the same pull
  request queue behind each other.
