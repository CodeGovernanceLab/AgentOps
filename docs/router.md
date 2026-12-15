# Webhook router and Autoland setup

The coordinator role runs in this repository, not on a development host:

```
GitHub (checks done, review receipt comment, label, ops issue) --webhook--> agentops-router (Cloudflare Worker)
    --repository_dispatch "autoland" {repo, ref}---------> Autoland workflow --> merge or leave a note
    --repository_dispatch "builder-autofix" {repo, pr}---> Builder autofix workflow (on agent:needs-fix)
    --Telegram alert-------------------------------------> Owner (decision cards & non-PR workflow failures)
agentops-router Cron Trigger (every 30 minutes)
    --repository_dispatch "autoland-health"--------------> Autoland health check (every 30m at :07/:37)
    --Autoland watchdog check----------------------------> Telegram alert if stale or failing (hourly at :07)
    --repository_dispatch "autoland-reconcile"-----------> Autoland workflow --> reconcile pass for missed events (hourly at :07)
```

## Owner setup (once)

1. **Apps.** Create a CI App with only `Actions: read and write` (plus metadata),
   installed on every account. Generate keys: one Coordinator key for Autoland,
   one Coordinator key for the router, one CI key. Never send them through chat.
2. **Repository variables** (this repository): `AGENTOPS_OWNERS` (space
   separated accounts), `AGENTOPS_OWNER_LOGIN` (who is assigned on
   `needs-human`), `AGENTOPS_COORDINATOR_APP_ID`, `AGENTOPS_CI_APP_ID`,
   `AGENTOPS_BUILDER_LOGIN` (Builder App bot login; Builder App key stays
   exclusively in `AgentOpsBroker`),
   `AGENTOPS_AUTOFIX_APP_ID`, `AGENTOPS_AUTOFIX_LOGIN` (dedicated
   `agentops-autofix[bot]` App used exclusively by hosted `Builder autofix`),
   `AGENTOPS_FIX_RUNNER` (required command for hosted `Builder autofix`, e.g.
   `opencode run`),
   `AGENTOPS_AUTHORS` (space separated PR authors Autoland acts for;
   default: the Builder bot; add a user login to include PRs that agents opened
   under that account), `AGENTOPS_COORDINATOR_LOGIN` (forwarded to both Autoland
   and the router Worker; works with or without the `[bot]` suffix), and
   optionally `AGENTOPS_REVIEWER_LOGINS` (space separated receipt-posting
   reviewer bot logins; leave empty to skip advisory receipt waits when using
   advisory-only review Apps).
3. **`coordinator` environment** (deployment branch `main` only): secrets
   `COORDINATOR_PRIVATE_KEY`, `CI_PRIVATE_KEY`, optionally
   `AGENTOPS_POLICY_OVERRIDES_REPO` (`owner/private-records-repo`, reading
   `AGENTOPS_POLICY_OVERRIDES_PATH`, default `autoland/policy-overrides.json`,
   fail-closed) and emergency `AGENTOPS_POLICY_OVERRIDES` (JSON),
   `TELEGRAM_BOT_TOKEN`, and `TELEGRAM_CHAT_ID`.
4. **`router-production` environment** (deployment branch `main` only, no required
   reviewer: the router PR was already reviewed):
   secrets `CLOUDFLARE_API_TOKEN` (single-account Cloudflare Account API Token,
   `Workers Scripts: Edit`), `CLOUDFLARE_ACCOUNT_ID`,
   `ROUTER_WEBHOOK_SECRET` (random), `ROUTER_COORDINATOR_PRIVATE_KEY`, and
   optionally `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`.
5. **`builder` environment** (deployment branch `main` only): secrets
   `AUTOFIX_APP_PRIVATE_KEY` (private key of the dedicated `agentops-autofix`
   GitHub App, **never** the Builder App key) and `OPENCODE_API_KEY`.
6. **Deploy**: a merge to `main` that touches `router/` deploys automatically; run the
   "Deploy webhook router" workflow by hand for the first deploy or a redeploy. The log
   shows the `workers.dev` URL.
7. **Webhook** on the Coordinator App: active, URL = router, secret =
   `ROUTER_WEBHOOK_SECRET`, events *Check suite*, *Issues*, *Issue comments*,
   *Pull request*, *Pull request review*, *Status*, *Workflow job*, *Workflow run*.
8. **Repository rules**: do not require conversation resolution (review gating
   uses head-bound receipts; AI review defaults to `advisory`).
9. Remove Coordinator keys from development hosts.

## Behaviour

- The router verifies the signature, maps the event to a pull request number or
  head sha, and dispatches. It never merges and holds no merge logic.
- Default-branch check suites without a pull request are ignored, so Autoland's
  own runs do not trigger more runs.
- Autoland runs evaluate once and exit; concurrent events for the same pull
  request queue behind each other.

## Telegram interactive owner decisions (optional)

By default Telegram notifications use English (`TELEGRAM_LOCALE=en`). Set repository
variable `AGENTOPS_TELEGRAM_LOCALE=zh` for Simplified Chinese.

To enable two-step interactive buttons (`Approve & Merge`, `Hold`, `Close PR`) directly
in Telegram without opening GitHub:

1. **Repository variables**:
   - `AGENTOPS_TELEGRAM_LOCALE`: `en` (default) or `zh`
   - `AGENTOPS_TELEGRAM_OWNER_USER_ID`: numeric Telegram user ID of the owner
   - Optional `AGENTOPS_BRIEF_API_URL` and `AGENTOPS_BRIEF_MODEL`:
     existing read-only model endpoint used by Autoland to write the plain-language
     AI pre-audit brief on RED/escalated-YELLOW cards (fail-open; falls back to the PR author
     note when unset), and reused as Vendor B fallback priority 4 for YELLOW reviews when its
     runtime model id resolves to a non-OpenAI vendor
   - Existing OpenCode Go repository variables (`OPENCODE_BASE_URL`,
     `OPENCODE_CROSS_REVIEW_MODEL`, `OPENCODE_REVIEW_MODEL`, rotated by
     `refresh-builder-model.yml`): reused for YELLOW Vendor B priority 1 (`review_cross`)
     and priority 2 (`review_primary`) whenever `OPENCODE_API_KEY` is present in the
     runtime environment and the rotated model id resolves to a distinct vendor at runtime
   - Optional `AGENTOPS_REVIEWER_VENDORS`: explicit `login=vendor` map (or JSON object) for
     GitHub reviewer bots when vendor cannot be inferred from bot login or receipt metadata
   - Optional `AGENTOPS_YELLOW_DAILY_CAP` (default `10`) and
     `AGENTOPS_YELLOW_MONTHLY_BUDGET_USD` (default `5.0`): hard caps on YELLOW Vendor B
     reviews; hitting either cap escalates immediately to a single YELLOW card with no
     queueing or retries
2. **`router-production` environment secrets**:
   - `TELEGRAM_WEBHOOK_SECRET`: random secret token sent by Telegram in
     `X-Telegram-Bot-Api-Secret-Token` and used to HMAC-sign inline button payloads
   - `OWNER_APPROVAL_PAT_<ORG>` (or `OWNER_APPROVAL_PATS` JSON map): each governed GitHub org uses
     its own org-isolated fine-grained personal access token (selected repositories only; no
     `Contents: write`, no `Workflows`, no `Administration`; singular `OWNER_APPROVAL_PAT` is legacy
     fallback only):
     - Minimum permissions for **PR approvals** (`Approve & Merge`, `Hold`, `Close PR`):
       `Pull requests: Read and write`, `Issues: Read and write`, `Metadata: Read-only`.
     - Additional minimum permissions for **GitHub Environment deploy approvals**
       (`POST /repos/{owner}/{repo}/actions/runs/{run_id}/pending_deployments`):
       `Actions: Read-only`, `Deployments: Read and write`.
3. **`coordinator` environment secrets**:
   - `AGENTOPS_BRIEF_API_KEY`: existing API key for the read-only brief/fallback model
   - Cross-environment secrets (`OPENCODE_API_KEY` from `builder`; `OPENAI_API_KEY`,
     `ANTHROPIC_API_KEY`, `GEMINI_API_KEY` from `QuantAIService` `ai-monthly-ops`) are
     **not** copied into `coordinator` automatically. Without them, YELLOW Vendor B uses
     existing `AGENTOPS_BRIEF_*` (priority 4), and `.github/workflows/monthly-audit.yml`
     runs deterministic rule re-audit plus `AGENTOPS_BRIEF_*` under `QuantAIService`'s
     `union_of_blockers_no_majority_override` contract.
4. **Telegram card tiers**:
   - Every Owner Decision Card carries its tier (`🔴 [RED]` or `🟡 [YELLOW]`); missing or
     unrecognized tiers default to `RED`. `GREEN` cards are never sent (weekly report only).
   - PR cards use three lines for the change, the worst case and the requested action.
     The store tracks Telegram message IDs. PR webhooks update single cards and batch
     entries when the head changes or a PR is held, marked approved, merged, closed,
     reopened or converted to draft. The first tap and confirmation both check live state.
5. **Batch approval card** (automatic once the Durable Object binding exists):
   - `wrangler.toml` binds the `ApprovalBatchStore` Durable Object as `APPROVAL_BATCH_STORE`
     (SQLite-backed, migration `v1`; created by the next deploy, no secret needed). Without the
     binding the router keeps sending one single card per RED PR.
   - A PR is READY when it has a RED or daily escalated YELLOW decision, it is open at the card's
     head, every non-gate check is green, it has no `do-not-merge/hold`, and `owner-approved` is
     not yet on it. Deploy-flagged PRs are never batched (they keep the single card and its
     deploy warning).
   - When two or more READY PRs exist the router sends or updates ONE batch card instead of
     separate cards: per PR `repo#num`, a one-line summary and the short head sha, a per-item
     `Skip` button and `Approve all N`. The first READY PR still gets its normal card (nothing
     else is known yet); once a batch forms, that earlier card loses its buttons. A single READY
     PR never gets a batch card.
   - Telegram `callback_data` is limited to 64 bytes, so the batch (repo, PR, full 40-char head
     sha, org) is kept in the store and a button carries only `b1:<op>:<batch id>:<version>:<expiry>:<mac>`
     (about 45 bytes, HMAC-signed with `TELEGRAM_WEBHOOK_SECRET`). Adding or skipping an item bumps
     the version, so a confirm from an older view of the batch is rejected and the card refreshed.
   - `Approve all N` is two-step like single approvals (confirm valid 5 minutes, batch valid 72
     hours, same Owner user and chat checks). Confirming claims the batch atomically (`used`
     flag): a replay or a concurrent double confirm gets "already used" and writes nothing.
   - On confirm, for EACH item in order: re-read the PR, require it open, head sha unchanged, no
     hold, not already approved and CI still green (non-gate checks and statuses only; truncated
     or empty check data fails closed), then add `owner-approved` with the per-org Owner PAT
     through the same helper as the single card. Items that fail any check are skipped and listed
     in the result message with the reason; there is no pre-validated bulk write.
   - `Skip` removes an item from this batch; the same head is not batched again.
   - Deploy-marked PRs never batch: a deploy label, or a deploy-flagged decision comment for the
     current head, is re-checked at confirm (the item is skipped), and a deploy-flagged card for
     an item already pooled or batched removes it from both and bumps the batch version.
   - Autoland resolves required checks independently before merging. Daily batches also
     retain the required contexts supplied by the digest and recheck them at confirmation.
     A new head requires fresh approval unless it passes the verified same-diff base
     update checks in [workflow.md](workflow.md).
6. **Register the Telegram webhook** (once, pointing to `/telegram` on the router URL):
   ```sh
   curl -sS "https://api.telegram.org/bot<TELEGRAM_BOT_TOKEN>/setWebhook" \
     -H "Content-Type: application/json" \
     -d '{"url":"https://<router-host>/telegram","secret_token":"<TELEGRAM_WEBHOOK_SECRET>","allowed_updates":["callback_query"]}'
   ```

Security guarantees:
- `Hold` acts immediately (reversible). `Approve & Merge` and `Close PR` require a
  two-step confirmation bound to the exact 40-char `head_sha` and expire after 5 minutes.
- Before acting, the router re-reads the live pull request from GitHub and refuses if
  the PR is no longer open or `head_sha` changed.
- Batch approvals re-read and validate every PR immediately before its own write; a batch can be
  used once and expires after 72 hours.

## Daily delivery

The scheduled digest verifies non-urgent RED and escalated YELLOW decisions against
the live head, CI, policy, branch checks and Owner evidence. Pending CI timeouts and
stalled fixes go in a separate Coordinator message. A stale label requires the Owner
to renew approval on GitHub because adding an existing label creates no new event.

Both environments must use the same Telegram bot and chat. The digest discovers the
registered HTTPS `/telegram` webhook through `getWebhookInfo` and sends groups of up to
eight items to `/daily` on that origin. The router checks a purpose-specific HMAC
using the shared bot token, a five-minute timestamp, the chat and allowed owners.
The endpoint can only send cards. Two or more eligible items share the existing
batch approval flow. A single eligible item gets its own card. If interactive delivery
is unavailable, the digest sends review links directly to the configured chat.

Successful Builder ops requests with a note are grouped by the same Durable Object
in fixed ten-minute UTC windows. The router reads the signed Coordinator result
comment and sends one informational message when the window closes. See
[design.md](design.md#ops-workflows-agents-can-request) for unexpected disables.
