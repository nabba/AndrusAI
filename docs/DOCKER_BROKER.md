# The Docker filter (docker-broker)

Whoever may start any container controls the host: one start request can ask for
the whole disk, or for all privileges. `docker-proxy` limits only the *addresses*
of the Docker API, not what a request contains. So the gateway and the worker
talk to a filter:

```
gateway, worker → docker-broker → docker-proxy → /var/run/docker.sock
```

`docker-proxy` is alone with the filter on the `docker-api` network, so there is
no way past it. The filter has no Docker socket and no special rights. If it
fails, starting containers fails; nothing opens up.

The files in `app/docker_broker/` are protected (`TIER_IMMUTABLE`): the app refuses
change requests for them, and the host bridge refuses to write them. To change
them, edit the files on the Mac yourself, run the tests below and rebuild
(see "Going live").

## What passes

The filter knows what is allowed and refuses the rest (`403 docker-broker: refused: …`).

- **Start a container** from `botarmy-evolver` or `crewai-sandbox`, with the
  fields the app uses: command, environment, entrypoint, limits, and no network
  or the default one. No folders of the host, devices, privileges, extra
  capabilities or other containers' networks. The filter does not forward the
  caller's text; it writes a new request from the checked fields and always adds
  `no-new-privileges`.
- **Start, wait, logs, stop, look at, remove**: only containers this filter
  created. It keeps that list in memory. A restart of the filter cuts off every
  running job, so when it starts again it removes the containers it had started
  before, and keeps trying until they are gone. It knows them by the label
  `botarmy.docker-broker`, which holds the Compose project name. Containers of
  another installation on the same Docker have another name and stay. Run one
  filter per installation; its fixed container name stops Compose from scaling it.
- **A few facts**: version, total memory, the ids of the running containers and
  their memory limits, and details of the two images.

Pulling or building images, `exec`, volumes, networks and copying files are
refused. The filter hangs up on a caller that sends nothing for 30 seconds, and on
callers beyond 128 at a time, so stalled ones cannot block it. At most 64 can wait
for a job to end, so there is always room to stop a job that hangs. The rules are in `policy.py` (start requests) and `server.py` (the rest).

## Giving code to a sandbox

Sandboxes cannot see a host folder, so `pack_code` in
`app/forge/runtime/python_sandbox.py` puts the code into the start request and
the container writes it to `/dev/shm`, which exists only in memory, and runs it.
The limit is 512 KB.

`app/sandbox_runner.py` and `app/recovery/strategies/sandbox_execute.py` do not go
through the filter. They start the `docker` program, which the gateway image does
not contain, so they work only when the app runs directly on the Mac
(`run_host.py`) with the Mac's own Docker.

## Allowing another image

```
DOCKER_BROKER_IMAGE_ALLOWLIST=botarmy-evolver,crewai-sandbox,my/other-image
```

Put it in `.env` and run `docker compose up -d docker-broker`. The setting replaces
the default list, so name your own `EVOLVER_IMAGE` or `SANDBOX_IMAGE` here too.
Containers from an allowed image can use the network, so list only images you
build yourself.

## Going live

```bash
docker compose up -d --build docker-proxy docker-broker gateway
```

Add `worker` if you use it. `GATEWAY_DOCKER_HOST` and the `docker-broker` profile
in `.env` no longer do anything. Refusals are in `docker compose logs docker-broker`.

Tests, without Docker: `tests/test_docker_broker.py`, `tests/test_sandbox_code_run.py`.

## Still open

- `docker-proxy` runs with `privileged: true` and probably does not need it.
- A flaw in the Linux kernel could still let code out of an allowed container. A
  sandbox such as gVisor would close that.
