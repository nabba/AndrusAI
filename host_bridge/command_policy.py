"""
Which host commands run without asking the owner.

IMMUTABLE: this file is in TIER_IMMUTABLE (app/auto_deployer.py) and sits in
host_bridge/, which agents cannot write to. host_bridge/main.py loads it by
exact path.

A command is "listed" only when the whole argument list matches one of the
patterns below. The program name alone is never enough: "git" or "osascript"
with free arguments can run anything. Everything that is not listed needs the
owner's approval on Signal.

Must stay importable by the Mac's system Python 3.9 (standard library only).
"""
from __future__ import annotations

import re
import shlex
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Pattern, Union

SCRIPTS_DIR = Path(__file__).resolve().parent / "scripts"
REPO_ROOT = Path(__file__).resolve().parent.parent

# Not a real program. Callers send [SCRIPT_COMMAND, <operation>, <values...>]
# and the bridge runs the matching script from SCRIPTS_DIR. Values are passed as
# arguments, never pasted into script text, so they cannot become code.
SCRIPT_COMMAND = "botarmy-script"

# The owner has to be able to read the whole command on a phone.
MAX_SHOWN_CHARS = 1500
MAX_SHOWN_LINES = 40

ArgPattern = Union[str, Pattern[str]]

# Commit and pull request texts can be long; macOS allows about 1 MB in all.
_TEXT = re.compile(r"[^\0]{0,100000}")
_COMMIT = re.compile(r"[0-9a-f]{7,64}")
_AUTO_BRANCH = re.compile(r"auto/(?:change|revert)_[0-9a-f]{12}")
# One plain file path. No leading "-" (option) or ":" (git pathspec magic), and
# no wildcards, so "git add" cannot be widened beyond that file.
_REPO_FILE = re.compile(r"[A-Za-z0-9_.][^\0-\x1f*?\[\]\\:]*")
_DATE_TIME = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}")
_ONE_TO_100 = re.compile(r"[1-9][0-9]?|100")


@dataclass(frozen=True)
class ListedCommand:
    """A command that may run without asking.

    ``argv`` is what the bridge runs. ``in_repo`` means it must run in the
    project folder; otherwise it runs in a fresh empty folder. ``repo_files``
    are project files it stages, and ``reverted_commit`` is a commit whose files
    it changes back. The bridge checks both against the agent's path limits.
    """

    rule: str
    argv: tuple[str, ...]
    in_repo: bool = False
    repo_files: tuple[str, ...] = ()
    reverted_commit: Optional[str] = None


# The steps app/change_requests/apply.py uses to land or undo a change that the
# owner has already approved.
_CHANGE_REQUEST_COMMANDS: tuple[tuple[ArgPattern, ...], ...] = (
    ("git", "fetch", "origin", "main"),
    ("git", "checkout", "main"),
    ("git", "reset", "--hard", "origin/main"),
    ("git", "checkout", "-B", _AUTO_BRANCH),
    ("git", "add", _REPO_FILE),
    ("git", "commit", "-m", _TEXT),
    ("git", "rev-parse", "HEAD"),
    ("git", "revert", "--no-edit", _COMMIT),
    ("git", "push", "-u", "origin", _AUTO_BRANCH),
    ("gh", "pr", "create", "--base", "main", "--head", _AUTO_BRANCH,
     "--title", _TEXT, "--body", _TEXT),
)

# app/healing/monitors/gh_version.py
_GH_VERSION: tuple[ArgPattern, ...] = ("gh", "--version")

# The questions app/system_state/state.py asks before a message is routed. They
# only read, and they may not wait for the owner or for a change being landed.
_REPO_FACTS: tuple[tuple[str, ...], ...] = (
    ("git", "rev-parse", "HEAD"),
    ("git", "log", "-1", "--format=%s"),
    ("git", "log", "-1", "--format=%cI"),
    ("git", "status", "--porcelain"),
    ("git", "log", "--since=24 hours ago", "--name-only", "--pretty=format:"),
)

_CALENDAR = str(SCRIPTS_DIR / "calendar.applescript")
_CALENDAR_EVENTS = str(SCRIPTS_DIR / "calendar_events.swift")
_PHOTOS = str(SCRIPTS_DIR / "photos.applescript")


def _matches(command: list[str], pattern: tuple[ArgPattern, ...]) -> bool:
    """True when every argument matches its pattern and none is left over."""
    if len(command) != len(pattern):
        return False
    return all(
        value == wanted if isinstance(wanted, str) else wanted.fullmatch(value) is not None
        for value, wanted in zip(command, pattern)
    )


def _match_change_requests(command: list[str]) -> Optional[ListedCommand]:
    if _matches(command, _GH_VERSION):
        return ListedCommand("gh-version", tuple(command))
    for pattern in _CHANGE_REQUEST_COMMANDS:
        if not _matches(command, pattern):
            continue
        files: tuple[str, ...] = ()
        if command[:2] == ["git", "add"]:
            # "." or "app/.." would stage far more than one file.
            if any(part in ("", ".", "..") for part in command[2].split("/")):
                return None
            files = (command[2],)
        if command[:2] == ["git", "revert"]:
            # "no-renames": otherwise git may apply the undo to a renamed file,
            # which is not one of the files the bridge checked.
            return ListedCommand(
                "land-change", ("git", "revert", "--no-edit", "-X", "no-renames", command[3]),
                in_repo=True, reverted_commit=command[3])
        return ListedCommand("land-change", tuple(command), in_repo=True, repo_files=files)
    return None


def _match_pim(command: list[str]) -> Optional[ListedCommand]:
    if len(command) < 2 or command[0] != SCRIPT_COMMAND:
        return None
    operation, values = command[1], command[2:]
    argv: Optional[list[str]] = None

    if operation == "calendar-events":
        if _matches(values, (_DATE_TIME, _DATE_TIME)):
            argv = ["swift", _CALENDAR_EVENTS, "list", "--start", values[0], "--end", values[1]]
        elif _matches(values, (_DATE_TIME, _DATE_TIME, _TEXT)):
            argv = ["swift", _CALENDAR_EVENTS, "list", "--start", values[0], "--end", values[1],
                    "--calendar", values[2]]
    elif operation == "calendar-names" and not values:
        argv = ["osascript", _CALENDAR, "names"]
    elif operation == "calendar-list" and _matches(values, (_TEXT, _DATE_TIME, _DATE_TIME)):
        argv = ["osascript", _CALENDAR, "list", *values]
    elif operation == "calendar-create" and _matches(
        values, (_TEXT, _DATE_TIME, _DATE_TIME, _TEXT, _TEXT, _TEXT)
    ):
        argv = ["osascript", _CALENDAR, "create", *values]
    elif operation == "calendar-delete" and len(values) <= 200 and _matches(
        values, (_TEXT, _DATE_TIME, _DATE_TIME) + (_TEXT,) * (len(values) - 3)
    ):
        argv = ["osascript", _CALENDAR, "delete", *values]
    elif operation == "photos-albums" and not values:
        argv = ["osascript", _PHOTOS, "albums"]
    elif operation == "photos-count" and not values:
        argv = ["osascript", _PHOTOS, "count"]
    elif operation == "photos-album-count" and _matches(values, (_TEXT,)):
        argv = ["osascript", _PHOTOS, "album-count", *values]
    elif operation == "photos-recent" and _matches(values, (_ONE_TO_100,)):
        argv = ["osascript", _PHOTOS, "recent", *values]

    return ListedCommand(operation, tuple(argv)) if argv else None


def _match_system_state(command: list[str]) -> Optional[ListedCommand]:
    if tuple(command) not in _REPO_FACTS:
        return None
    # Always about this project, whatever folder was asked for. Without
    # "no-optional-locks" a "git status" could block a change being landed.
    return ListedCommand(
        "repo-facts", ("git", "--no-optional-locks", "-C", str(REPO_ROOT), *command[1:]))


# Agents not named here have no listed commands: every command they send is
# shown to the owner first. That includes "coder" and "self_improver", whose
# only route to the host is free-form text written by a language model.
_MATCHERS = {
    "change_requests": _match_change_requests,
    "pim": _match_pim,
    "system_state": _match_system_state,
}


def match_listed(agent_id: str, command: list[str]) -> Optional[ListedCommand]:
    """Return the listed form of ``command`` for this agent, or None."""
    matcher = _MATCHERS.get(agent_id)
    return matcher(command) if matcher else None


# Refused outright, without troubling the owner. Only a coarse net for obvious
# mistakes; the owner's approval is the real control.
BLOCKED_FRAGMENTS = frozenset({
    "rm -rf /", "mkfs", "dd if=/dev", "shutdown", "reboot",
    ":(){ :|:& };:", "chmod -R 777 /",
})
BLOCKED_PROGRAMS = frozenset({"format"})


def is_blocked(command: list[str]) -> bool:
    """True for commands that are refused even with the owner's approval."""
    if Path(command[0]).name in BLOCKED_PROGRAMS:
        return True
    text = " ".join(command)
    return any(fragment in text for fragment in BLOCKED_FRAGMENTS)


def is_readable(text: str) -> bool:
    """True when the owner can see every character of ``text``.

    Only plain ASCII and accented Latin letters. Other alphabets are left out
    because some of their characters are invisible or reorder nearby text.
    """
    return all(" " <= char <= "~" or "\u00c0" <= char <= "\u017e" for char in text)


def describe(command: list[str]) -> Optional[str]:
    """Render the full command for the approval message.

    Returns None when it cannot be shown faithfully: too long, or containing
    characters that could make it look like something else. Each line
    starts with "| " so text inside the command cannot pose as the bridge's own.
    """
    text = shlex.join(command)
    lines = text.split("\n")
    if len(text) > MAX_SHOWN_CHARS or len(lines) > MAX_SHOWN_LINES:
        return None
    if not is_readable(text.replace("\n", "").replace("\t", "")):
        return None
    return "\n".join(f"| {line}" for line in lines)
