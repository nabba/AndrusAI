# Signal Resilience (2026-05-17)

Two host-side layers that keep Signal flowing through gateway hangs and
restarts. Both live *outside* the gateway container by design: an in-process
watchdog can't recover a hung event loop, and an in-process queue can't
survive a container restart that strands its in-memory state.

## Symptom this closes

On 2026-05-17 the gateway HTTP path stopped responding for ~9 minutes after
a restart while the asyncio event loop was saturated by the idle scheduler's
boot-time burst (training_collector running sequential Ollama scoring calls,
the resilience-drill ONNX bundled-MiniLM download, sentience probes, etc.).
The signal-forwarder retried every queued message 4 times with 30s timeouts,
then gave up — dropping 3 messages permanently. `signal-cli`'s
`--receive-mode manual` means once the forwarder has read a message it's the
only durable copy until the gateway acks: signal-cli will never redeliver.

The existing in-container `signal_heartbeat` healing monitor, the `watchdog.py`
daemon-thread reaper, and the runbook dispatcher all live inside the gateway
process. None of them can detect or recover a hung event loop — the patient
can't diagnose its own coma. This document describes the two host-side
primitives that close that gap.

## Layer 1 — Forwarder durable outbox

`signal/forwarder.py` was a fire-and-forget HTTP client with a 4-attempt
in-memory retry budget. After 4 attempts (≈47s elapsed with 2/5/15s backoff
+ four 30s timeouts) it logged "Failed to forward after 4 attempts" and moved
on. No persistence.

The new outbox is a local SQLite file at
`~/.crewai-bridge/signal_outbox.sqlite` (override with
`FORWARDER_OUTBOX_DB`). Every payload pulled from signal-cli is INSERT-ed
*before* any POST is attempted. The schema is:

```sql
CREATE TABLE outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,            -- 'message' | 'reaction'
    payload TEXT NOT NULL,         -- JSON
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at REAL NOT NULL,
    created_at REAL NOT NULL,
    last_error TEXT
);
CREATE INDEX idx_outbox_next ON outbox(next_attempt_at);
```

`_drain_outbox()` runs once per poll loop iteration (every ~0.5–1.5s).
Failed POSTs reschedule on a capped exponential backoff (2s → 5s → 15s → 60s
→ 120s → 300s → 600s); successes DELETE the row. The drain is bounded to 25
rows per call so a large backlog doesn't starve the receive path.

WAL mode + `synchronous=NORMAL` keeps writes fast while still durable across
the forwarder's own crashes. The forwarder also drains on startup so an
orphaned outbox from a previous process flushes immediately, not on next
inbound message.

Belt and suspenders: if the SQLite write itself fails (disk full, permissions),
the forwarder falls back to a single direct POST. We degrade to
pre-durability behaviour rather than silently losing data.

## Layer 2 — Host watchdog

`scripts/gateway_watchdog.py` polls `http://127.0.0.1:8765/health` every
20 s. After 6 consecutive failures (~2 min hung), it runs
`docker compose restart gateway` and sends a Signal alert via signal-cli
JSON-RPC directly (bypassing the gateway — by definition the broken thing).

Knobs (`scripts/gateway_watchdog.plist` env block):

| Var | Default | What |
|---|---|---|
| `HEALTH_URL` | `http://127.0.0.1:8765/health` | endpoint to probe |
| `POLL_INTERVAL_SECONDS` | `20` | gap between probes |
| `HEALTH_TIMEOUT_SECONDS` | `5` | per-probe timeout |
| `FAILURE_THRESHOLD` | `6` | consecutive failures before restart |
| `RESTART_COOLDOWN_SECONDS` | `300` | refuse a second restart inside this window |
| `RESTART_GRACE_SECONDS` | `120` | skip probes for this long after a restart |
| `BOOT_GRACE_SECONDS` | `180` | skip probes for this long after the **watchdog itself** starts |

The grace window stops the watchdog from re-firing during the gateway's
own boot. The cooldown stops restart-thrashing if the gateway keeps hanging —
at the bound the operator has to intervene.

**Boot grace (2026-05-31, PROGRAM §81).** `/health` is a liveness probe, but
uvicorn does not serve *any* route until the gateway's lifespan startup phase
completes and yields — so a cold/slow boot legitimately looks "unresponsive"
(connection-refused, HTTP 000) for a stretch. `RESTART_GRACE_SECONDS` only
applied after the watchdog's *own* restart, leaving a watchdog (re)launch
during a gateway boot (host reboot, launchd relaunch, fresh install, or a
Docker `restart: unless-stopped` after OOM) free to kill a perfectly-healthy
boot → cold-boot restart loop. `BOOT_GRACE_SECONDS` now skips probes for 180 s
on watchdog startup. §81 also moved the unbounded network boot steps off the
gateway's lifespan await-chain (`app/main.py:_spawn_bg`) so boot reaches the
serving state in seconds; the boot grace is the host-side safety margin on top.

**Restart-cause diagnostics (2026-05-31).** Before restarting, the watchdog
now runs `docker inspect` and includes the cause in the Signal alert:
`OOMKilled=true` / `exit=137` (the gateway hit its 8 GB `docker-compose.yml`
memory limit — a *separate* lever from the boot fix), docker `RestartCount`
(a Docker-level crash loop), or "running, StartedAt=…" (still booting).
Diagnostics are best-effort and never crash the watchdog.

## Private socket and gate

signal-cli has no login: whoever reaches it can read and write messages as the
bot. The owner's answers to command approvals travel that way, so containers must
not reach it.

```
programs on the Mac ──────────────► ~/.crewai-bridge/signal-cli/socket → signal-cli
containers → 127.0.0.1:7583 (gate) ─┘
```

Only the Mac user can open the socket's folder. The gate (`signal/signal_gate.py`,
run by the forwarder) wants the gateway secret and passes on three things: the
version, and messages and reactions **to the owner**. It refuses reading and
editing messages. Attachments must be files in `workspace/`; the gate reads them
itself and follows no links. It also refuses texts that plainly imitate a command
approval, but a disguised one can get through. An imitation approves nothing: only
an answer with an id from the bridge does.

The forwarder's LaunchAgent needs `GATEWAY_SECRET` (the same as in `.env`) and
`SIGNAL_OWNER_NUMBER`. Refusals are in its log as `[signal-gate] REFUSED …`.
`WORKSPACE_HOST_PATH` in `.env` must be spelled like the forwarder's own folder in
its LaunchAgent, or attachments are refused.

### Moving signal-cli to the socket

The programs use the socket as soon as its folder exists, and the old address
until then. So do these steps in one go:

1. Create the folder: `mkdir -m 700 ~/.crewai-bridge/signal-cli`
2. In signal-cli's LaunchAgent, replace the program and its arguments by the lines
   below. The `rm` removes a socket left behind by a crash, which would stop
   signal-cli from starting.

   ```xml
   <string>/bin/sh</string>
   <string>-c</string>
   <string>S="$HOME/.crewai-bridge/signal-cli/socket"; rm -f "$S"; exec /opt/homebrew/bin/signal-cli -a +NUMBER daemon --socket "$S" --receive-mode manual</string>
   ```
3. Reload that agent and the forwarder's (`launchctl bootout`, then `bootstrap`; a
   plain restart does not read a changed LaunchAgent). Restart the bridge and the
   watchdog.
4. Check the forwarder's log for `[signal-gate] listening on ('127.0.0.1', 7583)`,
   then send the bot a message and wait for the reply.

To go back: restore the old arguments, delete the folder and reload the agents.

## Installation

```bash
cd /Users/andrus/BotArmy/crewai-team

# Forwarder durability: pick up the new code (signal/forwarder.py)
launchctl bootout gui/$(id -u)/com.botarmy.signal-forwarder
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.botarmy.signal-forwarder.plist

# Watchdog: install + start
./scripts/install_gateway_watchdog.sh install
./scripts/install_gateway_watchdog.sh status      # is it loaded?
tail -F workspace/healing/.gateway_watchdog.log   # observe
```

The outbox SQLite is auto-created at first write.

## Deploy (rebuild gateway + reload watchdog)

After pulling code that touches the gateway (`app/`) or the watchdog
(`scripts/gateway_watchdog.py`), redeploy on the **host** with the one-shot:

```bash
./scripts/deploy_gateway.sh            # git pull + docker rebuild + watchdog reload + verify
./scripts/deploy_gateway.sh --no-pull  # deploy the working tree as-is
```

It refuses to run where there is no Docker engine (CI sandbox / inside the
container), since the gateway image is built by host Docker.

### Hands-off: deploy webhook (merge → auto-deploy)

To redeploy automatically on a merge to `main` with no terminal, install the
host-side deploy webhook (`scripts/deploy_webhook.py` + launchd agent):

```bash
./scripts/install_deploy_webhook.sh install     # generates HMAC secret + loads agent, prints setup steps
./scripts/install_deploy_webhook.sh setup-help   # reprint the GitHub + Funnel steps
./scripts/install_deploy_webhook.sh secret        # reprint the HMAC secret to paste into GitHub
```

Then expose the loopback listener and point GitHub at it:

```bash
tailscale funnel --bg 9200      # gives an https://<host>.ts.net URL
# GitHub → repo Settings → Webhooks → Add:
#   Payload URL  = the Funnel URL
#   Content type = application/json
#   Secret       = output of `install_deploy_webhook.sh secret`
#   Events       = "Pull requests" (and/or "Pushes")
```

**Trust model.** Every request must carry a valid `X-Hub-Signature-256` HMAC
over the raw body (keyed by the secret) or it's rejected 401 — that is the
real boundary, independent of bind/Funnel. Only a push to / merged PR into the
deploy branch (default `main`) from the pinned repo (`DEPLOY_REPO`) triggers a
build; everything else is acked and ignored. Single-flight: a second webhook
while a deploy runs returns 409, never a stacked build. The HMAC secret lives
at `~/.crewai-bridge/deploy_webhook_secret` (chmod 600, **outside the repo —
never committed**); rotate it by deleting the file and re-running `install`.
The listener binds `127.0.0.1` by default — expose via Funnel, not `0.0.0.0`.
Logs: `workspace/healing/.deploy_webhook.log`.

## Operator verification

After install, expected log signatures:

```
# /tmp/signal-forwarder.log
[forwarder] Outbox at /Users/andrus/.crewai-bridge/signal_outbox.sqlite
[forwarder] Forwarded message to gateway: 200
```

```
# workspace/healing/.gateway_watchdog.log
[watchdog] Starting — poll http://127.0.0.1:8765/health every 20s (timeout 5s), …
[watchdog] Recovered after N failed probe(s)    # only when gateway self-heals
[watchdog] Threshold breached — gateway hung ~120s; restarting
[watchdog] Restart command returned cleanly
```

Inspect the outbox at any time:

```bash
sqlite3 ~/.crewai-bridge/signal_outbox.sqlite \
  "SELECT id, kind, attempts, datetime(created_at,'unixepoch','localtime') AS created, \
   datetime(next_attempt_at,'unixepoch','localtime') AS next, last_error \
   FROM outbox ORDER BY id;"
```

A healthy steady state is 0 rows. A few rows during a gateway hang are
expected and clear out automatically once the watchdog restart completes.
Rows older than a few hours with double-digit attempt counts indicate the
gateway is chronically refusing to accept inbound — that's an underlying
gateway bug, not an outbox problem.

## What this does NOT fix

- The gateway's startup HTTP starvation itself. This work captures it as a
  separate follow-up — the real fix is staggering `app/idle_scheduler.py`'s
  boot-time burst so the event loop stays responsive while the training
  scorer, ONNX downloads, and sentience probes run. Until that lands, the
  watchdog will keep firing periodic restarts and the gateway can spend a
  significant fraction of wall time in boot rather than steady state.
- Outbound message delivery (gateway → Signal). That path goes through the
  separate `host_bridge/main.py` on port 9100 and has its own concerns.
- Anything that requires the gateway to actually finish executing a request.
  The outbox guarantees DELIVERY of the inbound POST; what Commander does
  with it afterward depends on the gateway being healthy enough to run the
  crew.

## Cross-references

- `signal/forwarder.py` — durable outbox implementation
- `scripts/gateway_watchdog.py` — health probe + auto-restart
- `scripts/gateway_watchdog.plist` — launchd LaunchAgent definition
- `scripts/install_gateway_watchdog.sh` — install/start/stop/status helper
- Parallel host-side LaunchAgents using the same pattern:
  `scripts/db_backup_host.plist`, `scripts/warm_spare_host.plist`,
  `scripts/host_substrate_metrics.plist`, `scripts/browse_host_collector.plist`
- In-container layers that this composes with (but does not replace):
  `app/healing/monitors/signal_heartbeat.py`,
  `app/healing/watchdog.py` (daemon-thread reaper),
  `app/conversation_store.py` inbound queue replay at gateway startup.
