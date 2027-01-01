# VPS Host Tools

Portable, credential-free tooling for remote builder hosts. Host-specific values
(bot tokens, owner IDs, addresses, systemd unit tuning) stay in `/etc/ownergate`
or local configuration, never in Git.

## `ownergate/`

Telegram-approved privilege gate for a dedicated full-credential local account:

- `ownergate.py` + `budget.py` + `cards.py` + `transport.py` — approval daemon with dynamic concurrency budget
  (host memory, cgroup headroom, memory PSI, swap, CPU load), hard safety caps
  (up to 6 active tasks, max 2 browser tasks), FIFO approval queueing, 20-minute
  idle auto-close, and lazy GUI activation.
- `runner.py` — per-task process tracker (`OWNER_REQUEST_ID`) and lazy X11/Chrome
  launcher inside the isolated desktop service.
- `desktop.sh`, `start-gui.sh`, `keep-browser.sh` — runner entrypoint and on-demand
  VNC/noVNC/Chrome startup scripts.
- `owner-request` — CLI client (`ask [--tier auto|cli|browser|heavy]`, `wait`,
  `run`, `done`, `status`).

## `smart-run`

Adaptive host + cgroup + PSI + load concurrency gate for heavy developer commands:

- Scales dynamically between 1 and 3 concurrent slots and adjusts internal thread
  caps (`-j1` to `-j3`) according to live headroom.
- Supports `--cost auto|light|heavy` and cleans up the entire child process group
  on exit, timeout, or signal.
