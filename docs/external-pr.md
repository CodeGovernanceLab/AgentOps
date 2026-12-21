# External contributor pull requests

Pull requests whose author is outside `AGENTOPS_AUTHORS` (such as community or
fork contributors) follow an isolated human-in-the-loop path:

- **No automatic merge or edits**: `Autoland` and `Builder autofix` skip
  external PRs so untrusted code is never auto-merged, labelled
  `agent-approved`, or checked out into a fix runner.
- **Immediate Owner visibility**: on `pull_request` `opened` /
  `ready_for_review`, `agentops-router` sends an informational Telegram notice
  (without approval buttons) showing the repository, author, fork status, and
  PR link.
- **Read-only AI pre-review**: `agentops-router` dispatches the
  `External PR read-only review` workflow (`bin/agentops-external-review`),
  which fetches diff metadata via the GitHub API without checking out PR code,
  calls the central AI gateway with prompt-injection boundaries, and posts at
  most one advisory comment per head (capped at 3 heads per PR).
