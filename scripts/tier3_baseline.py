#!/usr/bin/env python3
"""Record the approved fingerprints of the protected (Tier-3) files.

IMMUTABLE: this script is infrastructure. No agent may change it.

Runs ON THE HOST, just before the gateway image is built.
``scripts/deploy_gateway.sh`` calls it on every deploy; for an image built any
other way (for example for the cloud), run it by hand first.

It writes ``app/.tier3_baseline.json``: the SHA-256 of every file listed in
``TIER3_FILES`` (``app/safety_guardian.py``). The Dockerfile's ``COPY app/ app/``
carries that file into the image, where it belongs to root and the gateway can
read it but not change it. At start-up ``SafetyGuardian`` compares the files in
the image with it.

Where the fingerprints come from is the whole point:

* They are taken from the GIT COMMIT, never from the working folder, and only
  if that commit is already part of ``origin/main``. A protected file edited in
  the working folder therefore still shows up as changed after the deploy, and
  running this script can never approve such an edit.
* ``--approve-unmerged`` is the one exception: it approves the working folder
  as it is, for an operator who has to deploy a protected change before it is
  merged. It needs an interactive terminal and a typed phrase, so the deploy
  poller, the webhook and CI cannot use it.

If the script cannot vouch for the code, it writes nothing and removes any older
baseline. The gateway then starts normally with the modification engine off.

Exit codes: 0 baseline written, 1 no baseline written, 2 wrong usage.

Standard library only, and Python 3.9 compatible: launchd runs the deploy with
the system Python.
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
GUARDIAN_FILE = "app/safety_guardian.py"
BASELINE_FILE = "app/.tier3_baseline.json"
APPROVED_REF = "refs/remotes/origin/main"
APPROVAL_PHRASE = "APPROVE PROTECTED CHANGES"
BASELINE_VERSION = 1


class BaselineError(Exception):
    """The protected files cannot be vouched for, so no baseline is written."""


def _git(repo: Path, *args: str, stdin: bytes = b"") -> bytes:
    """Run a git command in ``repo`` and return its output."""
    try:
        result = subprocess.run(
            ["git", "-C", str(repo), *args],
            input=stdin, capture_output=True, timeout=60, check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise BaselineError(f"git could not run: {exc}") from exc
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", "replace").strip()
        raise BaselineError(f"git {args[0]} failed: {detail or 'no details'}")
    return result.stdout


def parse_protected_files(source: str) -> list[str]:
    """Read ``TIER3_FILES`` from the source of ``app/safety_guardian.py``.

    The source is parsed, not imported, so nothing in ``app/`` runs here.
    """
    for node in ast.parse(source).body:
        targets = node.targets if isinstance(node, ast.Assign) else (
            [node.target] if isinstance(node, ast.AnnAssign) else [])
        if any(isinstance(t, ast.Name) and t.id == "TIER3_FILES" for t in targets):
            files = ast.literal_eval(node.value)
            if not files or not all(isinstance(f, str) for f in files):
                break
            return sorted(set(files))
    raise BaselineError(f"no usable TIER3_FILES list in {GUARDIAN_FILE}")


def committed_files(repo: Path, commit: str, paths: list[str]) -> dict[str, bytes]:
    """Return the content of each path in ``commit``; absent paths are left out."""
    request = "".join(f"{commit}:{path}\n" for path in paths).encode()
    output = _git(repo, "cat-file", "--batch", stdin=request)
    contents: dict[str, bytes] = {}
    position = 0
    for path in paths:
        end = output.index(b"\n", position)
        header = output[position:end]
        position = end + 1
        if header.endswith(b" missing"):
            continue
        size = int(header.rsplit(b" ", 1)[1])
        contents[path] = output[position:position + size]
        position += size + 1  # git ends each object with a newline
    return contents


def _sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _working_files(repo: Path, paths: list[str]) -> dict[str, bytes]:
    """Return the content of each path in the working folder, if it exists."""
    return {p: (repo / p).read_bytes() for p in paths if (repo / p).is_file()}


def _require_all(paths: list[str], contents: dict[str, bytes], where: str) -> None:
    missing = [p for p in paths if p not in contents]
    if missing:
        raise BaselineError(
            f"listed in TIER3_FILES but not in {where}: {', '.join(missing)}")


def _confirm_on_terminal(changed: list[str]) -> None:
    """Ask the operator to approve ``changed``; raise unless they type the phrase."""
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise BaselineError(
            "--approve-unmerged needs an operator at an interactive terminal")
    print("These protected files differ from the version merged into main:")
    for path in changed:
        print(f"    {path}")
    print("Approving them tells the gateway to trust them as they are now.")
    try:
        answer = input(f"Type '{APPROVAL_PHRASE}' to approve: ")
    except EOFError:
        answer = ""
    if answer.strip() != APPROVAL_PHRASE:
        raise BaselineError("not approved: the phrase did not match")


def build_baseline(repo: Path, approve_unmerged: bool = False) -> dict:
    """Return the baseline for the code about to be built from ``repo``.

    Raises:
        BaselineError: the code is not approved, or that cannot be established.
    """
    head = _git(repo, "rev-parse", "--verify", "HEAD^{commit}").decode().strip()
    approved = _git(repo, "merge-base", head, APPROVED_REF).decode().strip()

    if not approve_unmerged:
        if approved != head:
            raise BaselineError(
                f"commit {head[:12]} is not merged into main. Merge it first, "
                "or approve it yourself with --approve-unmerged")
        guardian = committed_files(repo, head, [GUARDIAN_FILE]).get(GUARDIAN_FILE, b"")
        paths = parse_protected_files(guardian.decode())
        contents = committed_files(repo, head, paths)
        _require_all(paths, contents, f"commit {head[:12]}")
        working = _working_files(repo, paths)
        edited = [p for p in paths if working.get(p) != contents[p]]
        if edited:
            print("⚠ Protected files in this folder differ from the merged version. "
                  "The gateway will report them as changed and keep the "
                  "modification engine off:", file=sys.stderr)
            for path in edited:
                print(f"    {path}", file=sys.stderr)
        source = "merged"
    else:
        paths = parse_protected_files((repo / GUARDIAN_FILE).read_text(encoding="utf-8"))
        contents = _working_files(repo, paths)
        _require_all(paths, contents, "the working folder")
        # Also show files the edited list no longer protects.
        old_guardian = committed_files(repo, approved, [GUARDIAN_FILE]).get(GUARDIAN_FILE, b"")
        old_paths = parse_protected_files(old_guardian.decode())
        merged = committed_files(repo, approved, sorted({*paths, *old_paths}))
        changed = [p for p in paths if merged.get(p) != contents[p]]
        changed += [f"{p} (no longer protected)" for p in old_paths if p not in contents]
        if changed:
            _confirm_on_terminal(changed)
        source = "operator" if changed else "merged"

    # No timestamp: the same code must give the same file, or every deploy
    # would throw away Docker's build cache.
    return {
        "version": BASELINE_VERSION,
        "commit": head,
        "source": source,
        "files": {path: _sha256(contents[path]) for path in paths},
    }


def write_baseline(repo: Path, baseline: dict) -> Path:
    """Write ``baseline`` in one step, readable by the gateway's own user."""
    target = repo / BASELINE_FILE
    temporary = target.with_name(target.name + ".tmp")
    temporary.write_text(json.dumps(baseline, indent=2, sort_keys=True) + "\n",
                         encoding="utf-8")
    temporary.chmod(0o644)
    os.replace(temporary, target)
    return target


def main(argv: list[str] | None = None, repo: Path = REPO_ROOT) -> int:
    """Command-line entry point. Returns the process exit code."""
    parser = argparse.ArgumentParser(
        description="Record the approved fingerprints of the protected files.")
    parser.add_argument(
        "--approve-unmerged", action="store_true",
        help="approve protected files that are not merged into main yet "
             "(asks for a typed phrase; interactive terminal only)")
    args = parser.parse_args(argv)

    # An older baseline must never outlive a failed run.
    (repo / BASELINE_FILE).unlink(missing_ok=True)
    try:
        baseline = build_baseline(repo, approve_unmerged=args.approve_unmerged)
        write_baseline(repo, baseline)
    except (BaselineError, OSError, SyntaxError, ValueError) as exc:
        print(f"✗ No baseline written: {exc}", file=sys.stderr)
        return 1
    print(f"✓ {len(baseline['files'])} protected files recorded from "
          f"{baseline['commit'][:12]} ({baseline['source']})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
