"""Pipe verified organization channel run metadata to the local cost reconciler.

Run inside the organization Runtime with --profiles-root pointing at profiles.
Only the six accounting fields below may leave this process. Never redirect the
stream to a terminal, a log or a file.
"""

import argparse
import hashlib
import json
import math
import os
import re
import stat
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

_ID = re.compile(r"[A-Za-z0-9_-]{1,256}")
_AGENT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,255}")
_RUN = re.compile(r"run_[0-9a-f]{32}")
_MAX_BYTES = 16 * 1024 * 1024


@contextmanager
def directory(parent: int | None, *parts: str) -> Iterator[int]:
    """Open each directory relative to a pinned parent without following links."""
    handles = []
    try:
        for part in parts:
            if part in ("", ".", ".."):
                raise ValueError
            parent = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            handles.append(parent)
        yield handles[-1]
    finally:
        for handle in reversed(handles):
            os.close(handle)


def read_json(parent: int, filename: str) -> dict:
    fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > _MAX_BYTES:
            raise ValueError
        data = stream.read(_MAX_BYTES + 1)
        if len(data) > _MAX_BYTES:
            raise ValueError
        record = json.loads(data)
        if not isinstance(record, dict):
            raise ValueError
        return record


def evidence(binding: dict, run: dict, agent: str, session: str, run_id: str) -> dict | None:
    org = binding.get("organization_id")
    platform = binding.get("channel_platform")
    if (
        not isinstance(org, str)
        or not _ID.fullmatch(org)
        or not isinstance(platform, str)
        or not platform
    ):
        return None
    expected = {
        "agent_id": agent,
        "conversation_id": session,
        "actor_user_id": f"organization:{org}",
        "actor_tenant_id": f"organization-{org}",
        "channel_platform": platform,
    }
    if any(binding.get(k) != v or run.get(k) != v for k, v in expected.items()):
        return None
    context = run.get("ownership_context")
    if (
        not isinstance(context, dict)
        or not binding.get("id")
        or binding.get("legacy_backfill") is not False
        or binding.get("state") != "active"
        or binding.get("owner_kind") != "organization"
        or binding.get("payer_kind") != "organization"
        or binding.get("sponsor_grant_id")
        or run.get("id") != run_id
        or run.get("mode") != "background"
        or run.get("status") not in ("completed", "failed", "timed_out", "cancelled")
    ):
        return None
    for field in (
        "id",
        "organization_id",
        "state",
        "owner_kind",
        "payer_kind",
        "schema_version",
        "membership_revision_at_create",
        "policy_revision_at_create",
        "sponsor_grant_id",
        "payer_organization_id",
        "revocation_version",
    ):
        if context.get(field) != binding.get(field):
            return None
    if binding.get("payer_organization_id") not in (None, "", org):
        return None
    created, started, ended = (run.get(key) for key in ("created_at", "started_at", "ended_at"))
    if not all(
        type(value) in (float, int) and math.isfinite(value) for value in (created, started, ended)
    ):
        return None
    bound = datetime.fromisoformat(binding["created_at"])
    if (
        bound.tzinfo is None
        or not 0 < bound.timestamp() <= created <= started <= ended <= time.time()
    ):
        return None
    return {
        "organization_id": org,
        "agent_id": agent,
        "conversation_id": session,
        "run_id": run_id,
        "started_at": started,
        "ended_at": ended,
    }


_INVALID = (OSError, KeyError, TypeError, ValueError, OverflowError, RecursionError)


def session_records(runs: int, bindings: int, agent: str, session: str) -> Iterator[dict]:
    digest = hashlib.sha256(session.encode()).hexdigest()
    binding = read_json(bindings, digest + ".json")
    if not binding.get("channel_platform") or binding.get("payer_kind") != "organization":
        return
    with directory(runs, session) as folder:
        for filename in os.listdir(folder):
            run_id = filename.removesuffix(".json")
            if run_id == filename or not _RUN.fullmatch(run_id):
                continue
            try:
                run = read_json(folder, filename)
                row = evidence(binding, run, agent, session, run_id)
            except _INVALID:
                continue
            if row:
                yield row


def records(root: int) -> Iterator[dict]:
    for agent in os.listdir(root):
        if not _AGENT_ID.fullmatch(agent) or ".." in agent:
            continue
        try:
            with (
                directory(root, agent) as profile,
                directory(profile, "conversation-runs") as runs,
                directory(profile, ".xnobrain", "conversation-contexts") as bindings,
            ):
                for session in os.listdir(runs):
                    if not _ID.fullmatch(session):
                        continue
                    try:
                        yield from session_records(runs, bindings, agent, session)
                    except _INVALID:
                        continue
        except OSError:
            continue


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profiles-root", type=Path, required=True)
    root = parser.parse_args().profiles_root
    if not stat.S_ISFIFO(os.fstat(sys.stdout.fileno()).st_mode):
        return 2
    if not root.is_absolute() or len(root.parts) < 2 or ".." in root.parts:
        return 2
    try:
        with directory(None, *root.parts) as folder:
            for row in records(folder):
                print(json.dumps(row, allow_nan=False))
        sys.stdout.flush()
    except _INVALID:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
