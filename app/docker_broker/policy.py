"""Which container the gateway may start: the rules of the Docker filter.

IMMUTABLE: this file is in TIER_IMMUTABLE (app/auto_deployer.py).

Works the way an allowlist does. Every field has to be listed below, spelled
exactly like this, with a harmless value. Anything else is refused, so a Docker
option nobody thought of stays closed. Docker itself reads field names without
regard to case and merges repeated ones, so the filter never passes the
caller's text on: it sends the cleaned body that this module returns.
"""
from __future__ import annotations

import json
import os
import re
from collections.abc import Callable
from typing import Any

# botarmy-evolver: self-improvement, research experiments, PDF and map jobs.
# crewai-sandbox:  the run-code tools.
_DEFAULT_IMAGES = ("botarmy-evolver", "crewai-sandbox")

_TAG_AND_DIGEST = re.compile(r"(?::[A-Za-z0-9_][A-Za-z0-9_.-]{0,127})?(?:@sha256:[0-9a-f]{64})?")

_NO_NEW_PRIVILEGES = ["no-new-privileges:true"]

_OWN_LABEL = "botarmy.docker-broker"


class Refused(ValueError):
    """The request is not one the filter allows."""


def own_label() -> tuple[str, str]:
    """Return the label that marks every container this filter starts.

    Callers cannot set it. The value is the name of this installation, because
    another one may use the same Docker.
    """
    return _OWN_LABEL, os.environ["DOCKER_BROKER_OWNER"]


def image_allowlist() -> tuple[str, ...]:
    """Return the images a container may be started from, without tags."""
    configured = os.environ.get("DOCKER_BROKER_IMAGE_ALLOWLIST", "")
    return tuple(name.strip() for name in configured.split(",") if name.strip()) or _DEFAULT_IMAGES


def is_allowed_image(image: object) -> bool:
    """True for an allowed image name, with or without a tag or digest."""
    return isinstance(image, str) and any(
        image.startswith(name) and _TAG_AND_DIGEST.fullmatch(image[len(name):])
        for name in image_allowlist()
    )


def _is_flag(value: object) -> bool:
    return isinstance(value, bool)


def _is_amount(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _is_text_list(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _is_app_label(value: object) -> bool:
    # Other labels could make "docker compose" on the Mac mistake the container
    # for one of its own services.
    return isinstance(value, dict) and set(value) == {"app"} and isinstance(value["app"], str)


_Rules = dict[str, Callable[[Any], bool]]

_CONTAINER_FIELDS: _Rules = {
    "Image": is_allowed_image,
    "Cmd": _is_text_list,
    "Entrypoint": _is_text_list,
    "Env": _is_text_list,
    "Labels": _is_app_label,
    "NetworkDisabled": _is_flag,
    "Tty": _is_flag,
    "OpenStdin": _is_flag,
    "StdinOnce": _is_flag,
    "AttachStdin": _is_flag,
    "AttachStdout": _is_flag,
    "AttachStderr": _is_flag,
}

_HOST_FIELDS: _Rules = {
    "AutoRemove": _is_flag,
    "CapDrop": _is_text_list,
    "Memory": _is_amount,
    "NanoCpus": _is_amount,
    # "default" is Docker's name for "bridge". Any other name would join the
    # container to the databases or to another container.
    "NetworkMode": lambda value: value in ("none", "bridge", "default"),
    "OomScoreAdj": _is_amount,
    "PidsLimit": _is_amount,
    "ReadonlyRootfs": _is_flag,
    "SecurityOpt": lambda value: value == _NO_NEW_PRIVILEGES,
}


def _clean(fields: object, rules: _Rules, where: str) -> dict[str, Any]:
    if not isinstance(fields, dict):
        raise Refused(f"{where} is not an object")
    cleaned = {}
    for name, value in fields.items():
        if value is None:  # the same as leaving it out
            continue
        if name not in rules:
            raise Refused(f"{where} field {name!r} is not allowed")
        if not rules[name](value):
            raise Refused(f"{where} field {name!r} has a value that is not allowed")
        cleaned[name] = value
    return cleaned


def _without_repeats(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise Refused("a field appears twice")
    return fields


def clean_create_body(raw: bytes) -> dict[str, Any]:
    """Return the body to send to Docker for a "create container" request.

    Raises Refused when the request asks for anything that is not allowed.
    """
    try:
        body = json.loads(raw, object_pairs_hook=_without_repeats)
    except Refused:
        raise
    except (ValueError, RecursionError):
        raise Refused("the body is not valid JSON") from None
    if not isinstance(body, dict):
        raise Refused("the body is not an object")
    host = _clean(body.pop("HostConfig", None) or {}, _HOST_FIELDS, "HostConfig")
    container = _clean(body, _CONTAINER_FIELDS, "container")
    if "Image" not in container:
        raise Refused("no image given")
    name, value = own_label()
    return {**container,
            "Labels": {**container.get("Labels", {}), name: value},
            "HostConfig": {**host, "SecurityOpt": _NO_NEW_PRIVILEGES}}
