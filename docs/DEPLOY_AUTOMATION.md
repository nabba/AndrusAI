# Deploy automation (push-to-main → gateway rebuild)

The gateway image is built on the **host** (`docker compose … --build gateway`),
so any auto-deploy mechanism has to run on the host too — it cannot live in CI or
inside the container. The canonical deploy is `scripts/deploy_gateway.sh`
(`git pull --ff-only` → record protected files → rebuild + restart gateway →
reload watchdog → verify).

## Active mechanism — git-pull poller (2026-06-15)

`scripts/deploy_poller.py`, run as the launchd LaunchAgent
`org.andrus.botarmy.deploy-poller` (`scripts/deploy_poller.plist`,
`StartInterval` 180 s). Each tick:

1. `git fetch origin main`
2. If `origin/main` is a **clean fast-forward** ahead of local `HEAD` →
   run `scripts/deploy_gateway.sh`.
3. Otherwise, do nothing.

Pull-based by design: **no inbound port, no public exposure, no GitHub webhook
configuration.** The host reaches out; nothing reaches in. This matches the
other host LaunchAgents (warm-spare sync, db-backup, browse-collector).

### Safety
- **Single-flight** — `fcntl.flock` on `~/.crewai-bridge/deploy_poller.lock`; a
  deploy that outlasts the 180 s interval is never stacked behind the next tick.
- **Branch-scoped** — acts only when local `HEAD` is on `main`; a checked-out
  feature branch is left alone.
- **Fast-forward-only** — deploys only when local is an ancestor of
  `origin/main`. A diverged or locally-ahead tree is surfaced once and never
  clobbered (`deploy_gateway.sh` uses `git pull --ff-only`).
- **No retry-loop on a failed build** — `deploy_gateway.sh` pulls first, so local
  `HEAD` already advanced; the next tick reads "up to date". The operator is
  Signal-alerted and fixes forward (a new commit) or reruns the deploy by hand.
- Lock + state live in `~/.crewai-bridge/` (outside the repo); log is
  `workspace/healing/.deploy_poller.log`. Routine no-ops are silent (no spam).

### Collection gate (host-side CI substitute)

GitHub Actions is billing-locked on this account, so `.github/workflows/` (both
`tests.yml` and `deploy-smoke`) does not run. The poller therefore carries the
test gate itself: before each deploy it checks out the about-to-deploy SHA into a
**throwaway git worktree** and runs `pytest --collect-only` there (in the gateway
`.venv`). A collection error **withholds the deploy** — the container keeps its
last-good build — and Signal-alerts **once per bad SHA** (subsequent ticks on the
same SHA are silent until a fix commit advances `main`).

- **Fail-OPEN on gate-infra trouble** — a missing `.venv`, `pytest`-not-found, a
  timeout, or any ambiguous non-zero exit lets the deploy proceed (logged). A
  broken *gate* must never wedge every deploy; only a confirmed `pytest`
  "collected … error" summary (rc 2) blocks. See `collection_gate()`.
- Catches exactly the class the conftest collect-guard fixes: import rot,
  broken/renamed modules, cross-file `sys.modules` pollution.
- Disable with `DEPLOY_POLLER_GATE_ENABLED=0`; tune via `DEPLOY_POLLER_GATE_CMD`
  / `_GATE_TIMEOUT` (default 600 s) / `_GATE_STATE`.
- When GHA billing is restored, `tests.yml` becomes the PR-time gate and this
  host gate becomes defense-in-depth — they compose, no conflict.

### Operate
```
./scripts/install_deploy_poller.sh install     # load the LaunchAgent
./scripts/install_deploy_poller.sh run-once     # poll now; prints/records 'uptodate' when in sync
./scripts/install_deploy_poller.sh status        # is it loaded?
./scripts/install_deploy_poller.sh logs          # tail the log
./scripts/install_deploy_poller.sh stop          # back to manual deploys
```

## Protected files: recording what is approved

`TIER3_FILES` in `app/safety_guardian.py` lists the files that must never change
outside a reviewed merge. At start-up the gateway compares each of them with the
fingerprints that were recorded when its image was built:

| Result | Owner is told | Modification engine |
|---|---|---|
| All match | nothing (log line only) | on |
| A file differs, is missing, or the list was edited | 🚨 `Tier 3 integrity violation`, with the file names | off |
| No usable fingerprints in the image | ℹ️ `Protected files not verified` | off |

The gateway itself always starts. The engine repeats the check each time it runs,
so a change made after start-up also stops it.

**An approved deploy needs nothing extra.** `deploy_gateway.sh` runs
`scripts/tier3_baseline.py` just before the build. The script takes the
fingerprints from the commit that is merged into `main`, not from the working
folder, and writes `app/.tier3_baseline.json`. The file goes into the image with the
code, where the gateway can read it but not change it, and the deploy script then
deletes it from the working folder. Never commit it. Only one deploy runs at a time
in a folder: a second one waits up to 15 minutes for the first, then gives up.

**Deploying a protected change that is not merged yet** (an urgent fix):

```
./scripts/deploy_gateway.sh --no-pull --approve-unmerged
```

This lists the protected files that differ from `main` and asks you to type
`APPROVE PROTECTED CHANGES`. It only works in an interactive terminal, so the
poller, the webhook and CI cannot use it. Without the option the deploy still goes
through, but the engine stays off.

**Images built any other way** (cloud builds, `docker compose build`, the `worker`
service) carry no fingerprints unless you record them first. In the repo root:

```
git fetch origin main
python3 scripts/tier3_baseline.py     # then build the image
rm app/.tier3_baseline.json           # so a later build cannot reuse it
```

Do not do this in a folder that `deploy_gateway.sh` is deploying from at that
moment; it would delete the file.

**First deploy after this step was introduced:** the poller still runs the previous
`deploy_gateway.sh`, which does not record anything. Expect one `not verified`
message, then run `./scripts/deploy_gateway.sh --no-pull` once.

**If you get the 🚨 message:** compare the named files with `main`
(`git diff origin/main -- <file>`) and find out who changed them. Deploying again
from a clean `main` puts the approved versions back.

What this does not cover: anyone who can run commands on the Mac as the operator can
also change the scripts or imitate a terminal. The check relies on agents not having
that access.

## Alternative (built, not active) — inbound webhook (#133)

`scripts/deploy_webhook.py` + `scripts/install_deploy_webhook.sh` is a
push-based alternative: a GitHub webhook → HMAC-verified merge-to-main → deploy,
requiring Tailscale Funnel + a GitHub webhook secret. It was shipped in PR #133
but deliberately left **uninstalled** in favour of the poller (no public attack
surface, no out-of-band setup — that setup friction is why it stayed dormant).
Both paths end at the same `deploy_gateway.sh`; **run only one.**
