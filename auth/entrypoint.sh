#!/usr/bin/env bash
set -euo pipefail

MODE="${1:-refresh}"
shift || true

if [ "$MODE" = "login" ]; then
  export DISPLAY=:99
  rm -f /tmp/.X99-lock /tmp/.X11-unix/X99
  Xvfb :99 -screen 0 1280x800x24 -ac +extension GLX +render -noreset >/tmp/xvfb.log 2>&1 &
  XVFB_PID=$!
  sleep 1
  openbox >/tmp/openbox.log 2>&1 &
  x11vnc -display :99 -forever -shared -nopw -localhost -rfbport 5900 >/tmp/x11vnc.log 2>&1 &
  websockify --web=/usr/share/novnc 0.0.0.0:6080 localhost:5900 >/tmp/novnc.log 2>&1 &
  sleep 1
  exec python3 /app/auth_manager.py login "$@"
else
  exec python3 /app/auth_manager.py "$MODE" "$@"
fi
