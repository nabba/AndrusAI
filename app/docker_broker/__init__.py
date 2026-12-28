"""The Docker filter between the gateway and Docker.

    gateway → docker-broker → docker-proxy → /var/run/docker.sock

``docker-proxy`` decides which kinds of Docker calls exist at all, but it cannot
look inside a request. A single "create container" request can hand over the
whole Mac ({"Binds": ["/:/host"], "Privileged": true}). This filter looks inside
and lets through only what the app needs. See ``docs/DOCKER_BROKER.md``.
"""
