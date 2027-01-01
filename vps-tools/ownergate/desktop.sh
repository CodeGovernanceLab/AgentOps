#!/usr/bin/env bash
# Runs inside ownerbox-desktop.service.
# Starts the lightweight command runner immediately; X11 VNC + Chrome are launched lazily
# by start-gui.sh only when a browser task runs or the Owner opens the desktop.
set -euo pipefail
umask 077

LIB=$(dirname "$(readlink -f "$0")")
export LIB
export DISPLAY=:1
export XAUTHORITY="$XDG_RUNTIME_DIR/xauthority"
export BROWSER=${OWNERBOX_BROWSER:-/usr/local/bin/ownerbox-chrome}
export PATH="$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin"
export NODE_PATH="$LIB/node_modules"

exec /usr/bin/python3 -I "$LIB/runner.py"
