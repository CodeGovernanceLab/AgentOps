#!/usr/bin/env bash
# Lazily starts Xtigervnc, noVNC, openbox, tint2, xfce4-terminal and Chrome inside ownerbox-desktop.service.
set -euo pipefail
umask 077

LIB=$(dirname "$(readlink -f "$0")")
export LIB
export DISPLAY=:1
export XAUTHORITY="$XDG_RUNTIME_DIR/xauthority"
export BROWSER=${OWNERBOX_BROWSER:-/usr/local/bin/ownerbox-chrome}
export PATH="$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin"
export NODE_PATH="$LIB/node_modules"

address=${OWNERBOX_ADDRESS:-$(tailscale ip -4 2>/dev/null | head -1 || true)}
[ -n "$address" ] || address=localhost

xauth -q -f "$XAUTHORITY" add "$DISPLAY" . "$(mcookie)"
Xtigervnc "$DISPLAY" -auth "$XAUTHORITY" -nolisten tcp \
  -interface "$address" -rfbport 5901 \
  -SecurityTypes VncAuth -PasswordFile "${OWNERBOX_PASSWD:-/var/lib/ownergate/vnc/passwd}" \
  -AlwaysShared -geometry 1280x800 -depth 24 &
server=$!

for _ in $(seq 50); do
  [ -S /tmp/.X11-unix/X1 ] && break
  sleep 0.2
done
[ -S /tmp/.X11-unix/X1 ]

if command -v websockify >/dev/null && [ -d /usr/share/novnc ]; then
  novnc_bind=${OWNERBOX_NOVNC_BIND:-$address}
  web=$XDG_RUNTIME_DIR/web
  mkdir -p "$web"
  ln -sfn /usr/share/novnc/* "$LIB/phone-zoom.js" "$web/"
  rm -f "$web/vnc.html"
  sed 's|</body>|<script type="module" src="phone-zoom.js"></script></body>|' /usr/share/novnc/vnc.html >"$web/vnc.html"
  websockify --web "$web" "$novnc_bind:6080" "$address:5901" >/dev/null 2>&1 &
fi

# shellcheck disable=SC2016
dbus-run-session -- sh -c \
  'tint2 & "$LIB/keep-browser.sh" & xfce4-terminal & exec openbox' &
wait "$server"
