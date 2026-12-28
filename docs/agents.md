# Coding agents

Every coding agent uses the Builder identity. Agents are told apart by the
commit author (`<tool>-agent`) and the `## AI assistance` section. Branches use
the standard type prefixes (`feat/`, `fix/`, `docs/`, `chore/`, `refactor/`,
`test/`, `ci/`), which some repositories enforce with branch-name rules.

| Agent | Typical role | Commit author | Reads rules from |
| --- | --- | --- | --- |
| Claude Code | workstation | `claude-agent` | `CLAUDE.md` (imports `AGENTS.md`) |
| Codex | workstation | `codex-agent` | `AGENTS.md` |
| Antigravity | workstation | `antigravity-agent` | `GEMINI.md` (imports `AGENTS.md`) |

(Cursor, `dsh`, and the legacy `executor` role are retired and no longer part of the agent roster.)

Agent products' own GitHub integrations (for example a tool's cloud agent App)
are not part of this model: they cannot merge to protected default branches,
so use them only through the Builder identity.

## Workstation agents (Claude Code, Codex, Antigravity)

1. `bootstrap.sh workstation` sets git to use Builder tokens only under
   `AGENTOPS_AGENT_DIR` (an `includeIf` block), so the Owner's own clones on the
   Owner's Mac keep the Owner's full `gh` login.
2. Open agent work only from clones inside that directory.
3. Set the commit author for the agent, for example inside the clone:

   ```sh
   git config user.name "antigravity-agent"
   git config user.email "<builder-bot-id>+<builder-app>[bot]@users.noreply.github.com"
   ```

4. For GitHub operations, use `AgentOpsBroker` (`agentops-builder push` and
   scoped broker tokens, which keep the Builder PEM off development hosts) or
   `agentops gh builder ...` instead of the Owner's `gh` login.

Host boundary:
- On the **Owner's Mac**, the Owner keeps full personal `gh` login for personal
  and Owner operations, while agent sessions work through Builder via `AgentOpsBroker`.
- On **VPS / remote development hosts**, the host stays completely credential-free
  on GitHub (no personal `gh` login, no Builder PEM) and connects exclusively
  through the `AgentOpsBroker` Unix socket proxy.
