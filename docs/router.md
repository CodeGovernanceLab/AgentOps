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
    --run watch (private overrides)----------------------> Telegram alert if a listed job did not start or finish (daily, 09:07)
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
   optionally `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, and `TIMER_WORKFLOWS`
   (comma/newline-separated `owner/repo:file.yml` or `file.yml` list for private
   timer-managed workflows without `event=schedule` history).
5. **`builder` environment** (deployment branch `main` only): secret
   `AUTOFIX_APP_PRIVATE_KEY` (private key of the dedicated `agentops-autofix`
   GitHub App, **never** the Builder App key). AI calls use the central AI gateway
   via GitHub Actions OIDC (`AI_GATEWAY_URL`); no upstream vendor LLM API keys are
   stored here.
6. **Deploy**: a merge to `main` that touches `router/` deploys automatically; run the
   "Deploy webhook router" workflow by hand for the first deploy or a redeploy. The log
   shows the `workers.dev` URL.
7. **Webhook** on the Coordinator App: active, URL = router, secret =
   `ROUTER_WEBHOOK_SECRET`, events *Check suite*, *Issues*, *Issue comments*,
   *Pull request*, *Pull request review*, *Status*, *Workflow job*, *Workflow run*.
   To move the router to another address, deploy it there, set the environment secret
   `ROUTER_URL` to the new address and run the deploy workflow with `connect`. It changes the
   App and the Telegram bot together. Then remove the cron trigger of the old Worker, so that
   timers do not start twice. Cards sent by the old Worker stop working. To go back, set
   `ROUTER_URL` to the old address and run `connect` again.
8. **Repository rules**: do not require conversation resolution (review gating
   uses head-bound receipts; AI review defaults to `advisory`).
9. Remove Coordinator keys from development hosts (VPS hosts stay completely
   credential-free on GitHub via `AgentOpsBroker`; the Owner's Mac keeps the
   personal Owner `gh` login only).

## Behaviour

- The router verifies the signature, maps the event to a pull request number or
  head SHA, and dispatches. Only a confirmed Owner review and merge card can
  request a merge directly from the router.
- Default-branch check suites without a pull request are ignored, so Autoland's
  own runs do not trigger more runs.
- Autoland runs evaluate once and exit; concurrent events for the same pull
  request queue behind each other.
- When the Coordinator records a wait for advisory AI review, the router reads
  the deadline from the signed state comment and sets one Durable Object alarm
  per PR in `APPROVAL_BATCH_STORE`. A newer wait replaces the old one. At the
  deadline the router checks the allowlist again and dispatches a targeted
  Autoland evaluation, with up to two retries on dispatch failure. The alarm
  uses the Coordinator App and needs no Telegram configuration or Owner PAT.

## Telegram interactive owner decisions (optional)

By default Telegram notifications use English (`TELEGRAM_LOCALE=en`). Set repository
variable `AGENTOPS_TELEGRAM_LOCALE=zh` for Simplified Chinese.

To enable two-step interactive buttons (`Approve & Merge`, `Hold`, `Close PR`) directly
in Telegram without opening GitHub:

1. **Repository variables**:
   - `AGENTOPS_TELEGRAM_LOCALE`: `en` (default) or `zh`
   - `AGENTOPS_TELEGRAM_OWNER_USER_ID`: numeric Telegram user ID of the owner
   - `AI_GATEWAY_URL`: central AI gateway base URL (used via short-lived OIDC token for pre-audit briefs, autofix, and monthly audit)
2. **`router-production` environment secrets**:
   - `TELEGRAM_WEBHOOK_SECRET`: random secret token sent by Telegram in
     `X-Telegram-Bot-Api-Secret-Token` and used to HMAC-sign inline button payloads
   - `OWNER_APPROVAL_PAT_<ORG>` (or `OWNER_APPROVAL_PATS` JSON map): each governed GitHub org uses
     its own fine-grained personal access token scoped to selected repositories.
     The singular `OWNER_APPROVAL_PAT` is a legacy fallback. Keep ruleset bypass and
     administration privileges disabled.
     - Minimum permissions for **PR approvals** (`Approve & Merge`, `Hold`, `Close PR`):
       `Pull requests: Read and write`, `Issues: Read and write`, `Metadata: Read-only`.
     - Owner cards and batch/daily readiness lookups also read checks, commit statuses,
       repository contents and branch rules. When the Owner PAT only carries the minimum
       PR approval scopes, read-only lookups fall back to a repository-scoped Coordinator
       App installation token (`checks`, `contents`, `issues`, `pull_requests`, `statuses`
       read-only), while every write stays on the Owner PAT. Renewing a stale
       `owner-approved` label only needs `Issues: Read and write` and `Pull requests: Read`.
       Submitting a review uses pull request write access. **Update branch** and the
       [squash merge endpoint](https://docs.github.com/en/rest/pulls/pulls#merge-a-pull-request)
       also require `Contents: Read and write`. We intentionally omit `Workflows`
       write access. For PRs that change `.github/workflows/` or whose file list
       is unavailable, the card links to the PR on GitHub instead of offering
       the automatic update button.
     - Additional minimum permissions for **GitHub Environment deploy approvals**
       (`POST /repos/{owner}/{repo}/actions/runs/{run_id}/pending_deployments`):
       `Actions: Read-only`, `Deployments: Read and write`.
3. **Central AI gateway & zero dispersed LLM keys**:
   - Neither `coordinator` nor `builder` environments store upstream vendor LLM API keys (`AGENTOPS_BRIEF_API_KEY` and `OPENCODE_API_KEY` are retired).
   - `.github/workflows/autoland.yml`, `.github/workflows/monthly-audit.yml`, and `.github/workflows/builder-autofix.yml` all mint short-lived tokens from the central AI gateway (`CodeGovernanceLab/AiTaskService` / `cgl-ai-gateway`) via GitHub Actions OIDC (`id-token: write`, `refs/heads/main`, repository variable `AI_GATEWAY_URL`).
   - With `AI_GATEWAY_URL` and `AI_GATEWAY_TOKEN`, Autoland writes its pre-audit briefs
     through the gateway. No AI review takes part in the merge decision.
   - `.github/workflows/monthly-audit.yml` runs deterministic rule re-audit plus multi-model gateway review under the `union_of_blockers_no_majority_override` contract.
4. **Telegram card tiers**:
   - Every Owner Decision Card carries its tier (`🔴 RED` or `🟡 YELLOW`). Missing or
     unrecognized tiers default to `RED`. `GREEN` cards are never sent (weekly report only).
   - Single PR cards start with the short repository name, PR number and title.
     Decision cards put the change, worst case and action on separate lines. Links
     retain the full repository path. Status edits keep the header and title and
     show the localized status with a short SHA. A PR already known to be merged
     or closed gets no new card.
     The store tracks Telegram message IDs. PR webhooks update single cards and batch
     entries when the head changes or a PR is held, marked approved, merged, closed,
     reopened or converted to draft. The first tap and confirmation both check live state.
   - GitHub Environment approvals use one Telegram message per repository, run and
     environment. The existing `APPROVAL_BATCH_STORE` binding serializes delivery and
     reviews in a separate object per run. Repeated waiting events refresh the message.
     Approval clears the buttons. A completed workflow run sets the final result, and
     failed job events supply the job name. A rerun reuses the message.
     If Telegram loses the acknowledgement for a send, the router keeps the reservation
     for ten minutes to prevent duplicate cards, then a new event sends the card again.
     GitHub sends the waiting event only once. The health check (every 30 minutes) asks
     GitHub to deliver it again, once for every deployment that waits for the Owner and up
     to three times while the router answers with an error (`gates/missed_deployments.py`).
     After seven hours one more event moves a card that still waits to the end of the chat,
     because later messages have buried it. That happens once per deployment attempt.
5. **Batch approval card** (automatic once the Durable Object binding exists):
   - `wrangler.toml` binds the `ApprovalBatchStore` Durable Object as `APPROVAL_BATCH_STORE`
     (SQLite-backed, migration `v1`; created by the next deploy, no secret needed). Without the
     binding the router keeps sending one single card per PR.
   - A PR is READY when it has a RED or escalated YELLOW decision, it is open at the card's
     head, every non-gate check is green, it has no `do-not-merge/hold`, and `owner-approved` is
     not yet on it. A PR whose merge releases something joins too, and its line says so.
   - When two or more READY PRs exist the router sends or updates ONE batch card instead of
     separate cards: per PR `repo#num`, a one-line summary and the short head sha, a per-item
     `Skip` button and `Approve all N`. A single READY PR never gets a batch card.
   - The first READY PR waits `CARD_COLLECT_MINUTES` (`wrangler.toml`, 5) for others, so that the
     pull requests of one matter arrive as one card. Later ones do not extend the wait. While a card
     with buttons is already waiting for the Owner, a new PR joins it at once and the earlier single
     card loses its buttons. The wait ends with an alarm of the store: every PR is read again, what
     is closed, held, approved or changed is dropped, and a delivery that failed is tried again.
     Deployment approvals, renewals and alerts do not wait. `0` turns the wait off.
   - A batch of silent cards arrives without a sound. When an urgent RED PR joins it, the
     router sends the batch as a new message with a sound and retires the old one.
   - Telegram `callback_data` is limited to 64 bytes, so the batch (repo, PR, full 40-char head
     sha, org) is kept in the store and a button carries only `b1:<op>:<batch id>:<version>:<expiry>:<mac>`
     (about 45 bytes, HMAC-signed with `TELEGRAM_WEBHOOK_SECRET`). Adding or skipping an item bumps
     the version, so a confirm from an older view of the batch is rejected and the card refreshed.
   - `Approve all N` is two-step like single approvals (confirm valid 5 minutes, batch valid 72
     hours, same Owner user and chat checks). Confirming claims the batch atomically (`used`
     flag): a replay or a concurrent double confirm gets "already used" and writes nothing.
   - On confirm, the store handles EACH item as its own request, side by side, because one Worker
     request allows too few outside calls for a full batch. An item whose request breaks off gets
     a new card. For each item: re-read the PR, require it open, head sha unchanged, no
     hold, not already approved and CI still green (non-gate checks and statuses only; truncated
     or empty check data fails closed), then add `owner-approved` with the per-org Owner PAT
     through the same helper as the single card. Items that fail any check are skipped and listed
     in the result message with the reason; there is no pre-validated bulk write. Items that GitHub
     did not answer or refused to write, or whose checks were not green at that moment, get a
     new card, so the Owner can try again.
   - `Skip` removes an item from this batch and keeps that head out of future batches.
     When no items remain, the router replaces the card with a short completion
     message and removes its buttons.
   - A release is never approved without its note: the deploy label and the deploy flag of the
     decision comment for the current head are read again at confirm, and an item that the card did
     not mark is skipped. A deploy flag that appears later adds the note and bumps the batch version.
   - A batch holds up to eight PRs. Further ones form the next batch, or get a single card.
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
- A tap on an expired single, batch or deployment confirmation does nothing except
  restore the first step, for up to 72 hours. The late action is dropped, the live state
  is read again where the card needs it, and approval still takes both steps.
- Before acting, the router re-reads the live pull request from GitHub and refuses if
  the PR is no longer open or `head_sha` changed.
- Batch approvals re-read and validate every PR immediately before its own write; a batch can be
  used once and expires after 72 hours.

## Owner actions after a decision

The router checks signed PR, check suite, commit status and Coordinator comment
events, including edits to `agentops-state`. The state fields `_head` and `ai_head`
track evaluation. Neither proves that Telegram delivered a decision. A head change
invalidates the old buttons. When checks finish, a PR that still needs approval
gets a fresh decision even if Autoland posts no new decision comment. Immediate
delivery and the daily digest share a Durable Object reservation per PR and head.
A silent card (non-urgent RED, or YELLOW) has its own reservation, so the digest can
remind the Owner once of a decision that is still open.
A delivered action only suppresses another actionable card while its approval
event, labels and other callback evidence still match. If no Coordinator login
is configured, the router can verify the bot against GitHub's App attribution
using the configured Coordinator App ID and matching bot slug.

- **Update branch** compares the PR head against the current default branch
  tip. It requires Owner evidence and only `base-outdated` failures. When
  the base has advanced and an old approval is stale, the workflow's
  `risk-gate` may also be waiting for renewed approval. A cancelled optional
  governance job can then be evaluated through its workflow status. This
  exception applies only to branch updates. The automatic update button
  rechecks the tip, PR, changed files, checks and Owner evidence and submits
  `expected_head_sha`. If GitHub denies permission, the card links to the PR
  for a manual update. Autoland retains responsibility for same-diff carry.
- **Renew approval** is a separate two-step action for a stale Owner label.
  The confirmation explicitly replaces the previous label event. The router
  rechecks the head and hold between removal and reapplication. A base branch that
  moved on does not matter here: the approval belongs to the head, and Autoland
  updates the branch and carries it over the same diff. If interrupted
  after removal, the PR can remain unapproved. Ordinary and batch approvals
  continue to add the label only.
- **Review & merge** appears for a newly added governance policy or a blocked
  bot PR under an approving review rule, once GitHub refused Autoland's own merge
  of that head (`merge_refused_head` in its state). Confirm within five minutes. The router
  verifies the Owner label against the timeline, trusted clearing status or
  Coordinator carry record and requires green CI including approval gates.
  It submits an approving review pinned to the full head, then rechecks the
  PR, base, approval and checks before requesting squash with the same SHA.
  A refusal ends the action and appears on the card. There is no admin retry.

These actions use the same Telegram secret, Owner user ID, chat and organization
allowlist as decisions. The signed button identifies a versioned record in
`APPROVAL_BATCH_STORE`. The record stores the full head and Telegram message ID.
The first valid tap claims a write once, including concurrent redeliveries.

## Daily delivery

The scheduled digest verifies non-urgent RED and escalated YELLOW decisions against
the live head, CI, policy, branch checks and Owner evidence. Pending CI timeouts and
stalled fixes go in a separate Coordinator message. A stale label gets a separate renewal
card because adding an existing label creates no new event.

Both environments must use the same Telegram bot and chat. The digest discovers the
registered HTTPS `/telegram` webhook through `getWebhookInfo` and sends groups of up to
eight items to `/daily` on that origin. The router checks a purpose-specific HMAC
using the shared bot token, a five-minute timestamp, the chat and allowed owners.
The endpoint can only send cards. Two or more eligible items share the existing
batch approval flow. A single eligible item gets its own card. If interactive delivery
is unavailable, the digest sends linked PR numbers and short titles directly to the chat.

The Coordinator gets one summary grouped by reason, with the oldest PR in each
group and a link to the full list in the Actions run summary when available.
After delivery, one Coordinator state comment stores the set hash and send time.
An unchanged set of PRs and reasons stays quiet for seven days. CI timeouts
still appear only once per head.

Successful Builder ops requests with a note are grouped by the same Durable Object
in fixed ten-minute UTC windows. The router reads the signed Coordinator result
comment and sends one informational message when the window closes. See
[design.md](design.md#ops-workflows-agents-can-request) for unexpected disables.
