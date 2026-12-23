#!/bin/sh
set -e
PROXY_ARGS=""
if [ -n "$SOLVER_PROXY" ]; then
  printf '%s\n' "$SOLVER_PROXY" > /app/proxies.txt
  PROXY_ARGS="--proxy True"
fi
rm -f /tmp/.X99-lock
Xvfb :99 -screen 0 1280x800x24 -nolisten tcp &
export DISPLAY=:99
for i in 1 2 3 4 5 6 7 8 9 10; do
  [ -S /tmp/.X11-unix/X99 ] && break
  sleep 1
done
exec python api_solver.py \
  --browser_type "${BROWSER_TYPE:-chromium}" --host 0.0.0.0 --port 5000 --thread 1 --debug True $PROXY_ARGS
