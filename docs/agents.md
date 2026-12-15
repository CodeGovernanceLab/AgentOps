# Coding agents

Every coding agent uses the Builder identity. Agents are told apart by the
commit author (`<tool>-agent`) and the `## AI assistance` section. Branches use
the standard type prefixes (`feat/`, `fix/`, `docs/`, `chore/`, `refactor/`,
`test/`, `ci/`), which some repositories enforce with branch-name rules.

| Agent | Typical role | Commit author | Reads rules from |
| --- | --- | --- | --- |
| Claude Code | workstation | `claude-agent` | `CLAUDE.md` (imports `AGENTS.md`) |
| dsh | executor | `dsh-agent` | `AGENTS.md` (to be verified per release) |
| Codex | executor | `codex-agent` | `AGENTS.md` |
| Antigravity | workstation | `antigravity-agent` | `GEMINI.md` (imports `AGENTS.md`) |

(Cursor is retired and no longer part of the workstation agent roster.)

Agent products' own GitHub integrations (for example a tool's cloud agent App)
are not part of this model: they cannot merge to protected default branches,
so use them only through the Builder identity.

## Workstation agents (Antigravity, Claude Code on a workstation)

1. `bootstrap.sh workstation` sets git to use Builder tokens only under
   `AGENTOPS_AGENT_DIR` (an `includeIf` block), so the owner's own clones keep
   the owner's login.
2. Open agent work only from clones inside that directory.
3. Set the commit author for the agent, for example inside the clone:

   ```sh
   git config user.name "antigravity-agent"
   git config user.email "<builder-bot-id>+<builder-app>[bot]@users.noreply.github.com"
   ```

4. For GitHub operations, prefer the Broker helper (`agentops-builder push` and
   scoped broker tokens, which keep the Builder PEM off development hosts) or
   `agentops gh builder ...` instead of the owner's `gh` login.

On a shared workstation this separation is best effort: the owner's login is
still on the machine. A separate OS user for agents makes it strict.

## Executors (dsh, Codex)

Executors stay credential-free on GitHub. The coordinator sends the task,
receives a patch, and pushes it with the Builder identity.
