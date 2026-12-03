#!/bin/sh
set -e
PROXY_ARGS=""
if [ -n "$SOLVER_PROXY" ]; then
  printf '%s\n' "$SOLVER_PROXY" > /app/proxies.txt
  PROXY_ARGS="--proxy True"
fi
exec xvfb-run -a -s "-screen 0 1280x800x24" python api_solver.py \
  --browser_type chromium --host 0.0.0.0 --port 5000 --thread 1 --debug True $PROXY_ARGS
