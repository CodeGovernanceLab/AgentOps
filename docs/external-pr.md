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

There is no AI pre-review of external code. The Owner reads the diff on GitHub.
