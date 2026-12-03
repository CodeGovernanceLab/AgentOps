# Coding agents

Every coding agent uses the Builder identity. Agents are told apart by the
commit author, the branch prefix, and the `## AI assistance` section.

| Agent | Typical role | Branch prefix | Reads rules from |
| --- | --- | --- | --- |
| Claude Code | coordinator or workstation | `agent/claude/` | `CLAUDE.md` (imports `AGENTS.md`) |
| dsh | executor | `agent/dsh/` | `AGENTS.md` (to be verified per release) |
| Codex | executor | `agent/codex/` | `AGENTS.md` |
| Cursor | workstation | `agent/cursor/` | `AGENTS.md` |
| Antigravity | workstation | `agent/antigravity/` | `GEMINI.md` (imports `AGENTS.md`; to be verified) |

## Workstation agents (Cursor, Antigravity, Claude on a workstation)

1. `bootstrap.sh workstation` sets git to use Builder tokens only under
   `AGENTOPS_AGENT_DIR` (an `includeIf` block), so the owner's own clones keep
   the owner's login.
2. Open agent work only from clones inside that directory.
3. Set the commit author for the agent, for example inside the clone:

   ```sh
   git config user.name "cursor-agent"
   git config user.email "364589971+cgl-agent-builder[bot]@users.noreply.github.com"
   ```

4. For `gh`, use `agentops gh builder ...` instead of the owner's `gh` login.

On a shared workstation this separation is best effort: the owner's login is
still on the machine. A separate OS user for agents makes it strict.

## Executors (dsh, Codex)

Executors stay credential-free on GitHub. The coordinator sends the task,
receives a patch, and pushes it with the Builder identity.
