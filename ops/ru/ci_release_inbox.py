#!/usr/bin/python3
"""Restricted SSH command for opaque CI release intake, never an installer."""
import hashlib
import json
import os
import re
import signal
import sys
from pathlib import Path

INBOX = Path("/var/spool/ravuna-ci-releases")
LIMIT = 192 * 1024 * 1024
BLOCK = 1024 * 1024
REQUEST = re.compile(r"stage (bot|site) ([0-9a-f]{40}) ([0-9a-f]{64}) ([1-9][0-9]{0,8})")


def parse(command):
    match = REQUEST.fullmatch(command)
    if not match:
        raise ValueError("unsupported operation")
    role, revision, digest, count = match.groups()
    if int(count) > LIMIT:
        raise ValueError("package too large")
    return role, revision, digest, int(count)


def receive(stream, out, digest, count):
    checksum = hashlib.sha256()
    remaining = count
    while remaining:
        block = stream.read(min(BLOCK, remaining))
        if not block:
            raise ValueError("incomplete package")
        out.write(block)
        checksum.update(block)
        remaining -= len(block)
    if stream.read(1) or checksum.hexdigest() != digest:
        raise ValueError("package size or hash mismatch")


def stage(command, stream, inbox=INBOX):
    import fcntl

    role, revision, digest, count = parse(command)
    if inbox.resolve() != inbox or not inbox.is_dir():
        raise ValueError("inbox not provisioned")
    slot = inbox / role
    with (inbox / ".receive.lock").open("ab") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if slot.exists() or slot.is_symlink():
            raise ValueError("pending package already exists")
        pending = inbox / ".pending"
        pending.mkdir(mode=0o700)
        try:
            with (pending / "release.tar.gz").open("xb") as out:
                receive(stream, out, digest, count)
                out.flush()
                os.fsync(out.fileno())
            receipt = {"role": role, "sha": revision, "sha256": digest, "bytes": count}
            (pending / "receipt.json").write_text(json.dumps(receipt) + "\n", encoding="ascii")
            pending.rename(slot)
        finally:
            if pending.is_dir():
                for name in ("release.tar.gz", "receipt.json"):
                    (pending / name).unlink(missing_ok=True)
                pending.rmdir()
    return receipt


def deadline(_signal, _frame):
    raise TimeoutError("intake deadline exceeded")


def main():
    os.umask(0o077)
    command = os.environ.get("SSH_ORIGINAL_COMMAND", "")
    if command == "probe":
        print("ravuna_release_intake=ready; promotion=operator-only")
        return 0
    signal.signal(signal.SIGALRM, deadline)
    signal.alarm(300)
    try:
        receipt = stage(command, sys.stdin.buffer)
    except (OSError, ValueError):
        print("ravuna_release_intake=rejected", file=sys.stderr)
        return 1
    finally:
        signal.alarm(0)
    print(json.dumps(receipt))
    return 0


if __name__ == "__main__":
    sys.exit(main())
