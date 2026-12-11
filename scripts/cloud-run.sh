#!/bin/sh
# One unattended run on the cloud PC.
#
# The tool's own process lock rejects a second runner, so a timer that fires
# while a run is in progress exits instead of stacking sessions on one profile.
set -eu

MODE=checkin
if [ "$#" -gt 0 ]; then MODE="$1"; fi

DATA_DIR="${DAILY_CHECKIN_DATA_DIR:-}"
if [ -z "$DATA_DIR" ]; then DATA_DIR="$HOME/.local/share/daily-checkin"; fi

PYTHON="${DAILY_CHECKIN_PYTHON:-}"
if [ -z "$PYTHON" ]; then PYTHON=python3; fi

# A real display is what makes the Cap proof-of-work reliable; see deploy/README.
DAILY_CHECKIN_BROWSER_HEADLESS="${DAILY_CHECKIN_BROWSER_HEADLESS:-}"
if [ -z "$DAILY_CHECKIN_BROWSER_HEADLESS" ]; then
  if [ -n "${DISPLAY:-}" ]; then
    DAILY_CHECKIN_BROWSER_HEADLESS=0
  else
    DAILY_CHECKIN_BROWSER_HEADLESS=1
  fi
fi
export DAILY_CHECKIN_BROWSER_HEADLESS

run_site() {
  echo "[$(date -Is)] run --site rainyun --execute"
  "$PYTHON" -m daily_checkin --data-dir "$DATA_DIR" run --site rainyun --execute
}

run_renew() {
  echo "[$(date -Is)] renew --execute"
  "$PYTHON" -m daily_checkin --data-dir "$DATA_DIR" renew --execute
}

case "$MODE" in
  checkin) exec "$PYTHON" -m daily_checkin --data-dir "$DATA_DIR" run --site rainyun --execute ;;
  renew) exec "$PYTHON" -m daily_checkin --data-dir "$DATA_DIR" renew --execute ;;
  both)
    run_site || echo "[$(date -Is)] check-in exited non-zero"
    run_renew || echo "[$(date -Is)] renew exited non-zero"
    ;;
  *)
    echo "usage: $0 [checkin|renew|both]" >&2
    exit 2
    ;;
esac
