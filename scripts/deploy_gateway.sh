#!/usr/bin/env bash
# One-shot host-side deploy for the BotArmy gateway.
#
# Runs ON THE MAC (needs the Docker engine + launchd that live on the host —
# it cannot run from a CI sandbox or inside the container). Chains the five
# steps you'd otherwise type by hand:
#
#   1. git pull           — fast-forward the repo to the latest main
#   2. protected files    — record the approved fingerprints of the protected
#                           (Tier-3) files, so the gateway can tell at start-up
#                           whether one was changed. Taken from the merged
#                           commit, not from this folder. If that is not
#                           possible the deploy goes on, but the modification
#                           engine stays off. See docs/DEPLOY_AUTOMATION.md
#   3. docker compose up -d --build gateway
#                         — rebuild + restart the gateway container so code
#                           changes (e.g. app/main.py) take effect
#   4. watchdog reload    — restart the launchd watchdog so changes to
#                           scripts/gateway_watchdog.py take effect
#   5. verify             — print watchdog status + tail the log
#
# Steps 1, 3 and 4 each abort the run on failure (set -e); the verify step is
# best-effort. Use --no-pull to deploy the working tree as-is (e.g. a local
# hotfix you haven't pushed), or --skip-watchdog to rebuild the gateway only.
#
# Usage:
#   ./scripts/deploy_gateway.sh                 # pull + rebuild + watchdog + verify
#   ./scripts/deploy_gateway.sh --no-pull       # skip git pull
#   ./scripts/deploy_gateway.sh --skip-watchdog # rebuild gateway only
#   ./scripts/deploy_gateway.sh --no-pull --approve-unmerged
#                                               # deploy protected files that are
#                                               # not merged yet; asks you to type
#                                               # a phrase (operator only)
#
# Env overrides:
#   GATEWAY_SERVICE   compose service name (default: gateway)
#   COMPOSE_FILE      passed through to docker compose if set
#   DEPLOY_LOCK_TIMEOUT_SECONDS
#                     how long to wait for another deploy of this folder to
#                     finish before giving up (default: 900)

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
GATEWAY_SERVICE="${GATEWAY_SERVICE:-gateway}"
WATCHDOG="$REPO_ROOT/scripts/install_gateway_watchdog.sh"
WATCHDOG_LOG="$REPO_ROOT/workspace/healing/.gateway_watchdog.log"
TIER3_BASELINE="$REPO_ROOT/app/.tier3_baseline.json"

do_pull=1
do_watchdog=1
approve_unmerged=0
for arg in "$@"; do
  case "$arg" in
    --no-pull)       do_pull=0 ;;
    --skip-watchdog) do_watchdog=0 ;;
    --approve-unmerged) approve_unmerged=1 ;;
    -h|--help)
      sed -n '2,40p' "$0" | sed 's/^# \{0,1\}//'
      exit 0 ;;
    *)
      echo "deploy_gateway: unknown argument '$arg' (try --help)" >&2
      exit 2 ;;
  esac
done

# Refuse to run where there is no Docker engine (e.g. a CI sandbox or inside
# the gateway container itself) — the whole point is the host docker build.
if ! docker info >/dev/null 2>&1; then
  echo "✗ Docker engine not reachable. Run this on the Mac host, not in a" >&2
  echo "  container/CI sandbox (the gateway image is built by host Docker)." >&2
  exit 1
fi

cd "$REPO_ROOT"

# One deploy at a time in this folder. The poller, the webhook and a manual run
# do not know of each other, and a second one would change the code or delete
# the baseline while the first is still building. The lock is on the folder
# itself through file descriptor 9, so it ends with this script (and a build it
# left behind), however that ends.
exec 9<"$REPO_ROOT"
python3 - "${DEPLOY_LOCK_TIMEOUT_SECONDS:-900}" <<'PY'
import fcntl
import sys
import time

deadline = time.monotonic() + float(sys.argv[1])
waiting = False
while True:
    try:
        fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)
        break
    except BlockingIOError:
        if time.monotonic() >= deadline:
            sys.exit("✗ another deploy of this folder is still running. Try again later.")
        if not waiting:
            print("▶ another deploy of this folder is running; waiting for it", flush=True)
            waiting = True
        time.sleep(1)
PY

if [ "$do_pull" -eq 1 ]; then
  echo "▶ git pull"
  git pull --ff-only
else
  echo "▶ skipping git pull (--no-pull) — deploying working tree as-is"
fi

echo "▶ recording the approved fingerprints of the protected files"
# The baseline only belongs in the image. Remove it afterwards, whatever
# happens, so a later build by another route cannot pick up an outdated one.
rm -f "$TIER3_BASELINE"
trap 'rm -f "$TIER3_BASELINE"' EXIT
if [ "$approve_unmerged" -eq 1 ]; then
  python3 "$REPO_ROOT/scripts/tier3_baseline.py" --approve-unmerged
elif ! python3 "$REPO_ROOT/scripts/tier3_baseline.py"; then
  echo "⚠ deploying without a baseline: the gateway will run, but its" >&2
  echo "  modification engine stays off until a deploy records one." >&2
fi

echo "▶ rebuilding + restarting compose service '$GATEWAY_SERVICE'"
docker compose up -d --build "$GATEWAY_SERVICE"

if [ "$do_watchdog" -eq 1 ]; then
  echo "▶ reloading host watchdog (picks up scripts/gateway_watchdog.py changes)"
  "$WATCHDOG" restart
else
  echo "▶ skipping watchdog reload (--skip-watchdog)"
fi

echo "▶ verify"
if [ "$do_watchdog" -eq 1 ]; then
  "$WATCHDOG" status || true
fi
echo "── recent gateway logs ──────────────────────────────────────────────"
docker compose logs --tail 30 "$GATEWAY_SERVICE" || true
if [ -f "$WATCHDOG_LOG" ]; then
  echo "── recent watchdog log ──────────────────────────────────────────────"
  tail -n 15 "$WATCHDOG_LOG" || true
fi

echo "✓ deploy complete. Watch /health come up cleanly with:"
echo "    tail -f \"$WATCHDOG_LOG\""
