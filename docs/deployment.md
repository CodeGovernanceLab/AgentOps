# Deployment patterns

Every repository uses one of these patterns. A new project picks the first one that fits;
anything else needs a reason in its pull request. The repository's own workflow is the
source for the details, and its `AGENTS.md` names the pattern in one line.

| Pattern | Use it for | How a merge arrives |
| --- | --- | --- |
| 1. Cloud service | sites, APIs, Workers, containers | a deploy workflow, preferably from `CloudDeployKit`, with a check and a way back |
| 2. Job | work on a timer or on demand that ends by itself | nothing to deploy: each run checks out the default branch |
| 3. Resident program | a program that must stay on one machine, because of its sign-ins or private files | a deploy job on that machine's runner |

Prefer 1 over 2 and 2 over 3. A clone that somebody updates by hand is not a pattern.

## Rules for every pattern

- Runtime credentials and private data never go to a development host.
- Timed work starts from `timers` in the Owner overrides, and `run_watch` reports a run that
  did not start or finish ([design.md](design.md)).
- AI calls go through the central gateway. Its scenario decides vendor and model.
- A failure reaches the Owner once, and so does the recovery. Runs that repeat a known
  failure stay silent.

## Rules for a resident program

- **Runner:** it belongs to one repository, has a label of its own and accepts jobs from the
  default branch only, enforced on the machine (`ACTIONS_RUNNER_HOOK_JOB_STARTED`), not just
  in the workflow.
- **Update:** wait for running work, switch to the merged commit, check the program, return to
  the former version when that fails, and say so when returning fails too. Refuse a clone with
  local changes.
- **Settings:** fixed settings and long-lived secrets come from the repository's environment,
  and a deployment removes a setting that was retired. Only state that changes by itself,
  such as a renewed session, lives on the machine alone.
- **Status:** a daily read-only job prints version, last good run, sign-in state and free disk
  space, never settings or content. It fails when a person has to look. An offline machine
  leaves the job waiting, which `run_watch` reports.
- **Sign-ins:** when one expires, the program stops, keeps its data and sends one message.
  Renewing it is the only regular step that needs a person.
- **Rebuild:** the private records repository has one page per machine: programs, runners, where
  the settings come from, and the sign-ins to renew.

Do not add a server, a container platform or a shared deploy component for this until a third
resident program exists.
