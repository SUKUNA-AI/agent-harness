"""Opt-in disposable content store. No traversal of run stores or databases.

Only the producer of rebuildable bytes calls store(). Every mutator takes
the same exclusive lock. A crashed writer leaves a lock for manual inspection.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import re
import stat
import time

from .core import HarnessError, canonical
from .file_io import ParentDirectory, read_regular_file

MAX_AGE = 30 * 86400
MAX_BYTES = 512 * 1024 * 1024
MAX_ENTRIES = 16384
MAX_ITEM = 64 * 1024 * 1024
_NAME = re.compile(r"([a-f0-9]{64})\.(cache|temp)\Z")
_LOCK = "owner.lock"
_OWNER = "harness-owner.json"


def _root(state_dir):
    return Path(os.path.abspath(state_dir)) / "cache" / "harness-v1"


@contextmanager
def _exclusive(parent):
    fd = parent.open(os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    info = None
    try:
        info = os.fstat(fd)
        yield
    finally:
        os.close(fd)
        if info and os.path.samestat(info, parent.path.lstat()):
            parent.unlink()


def _verify_owner(parent, *, create=False):
    root = parent.path.parent
    expected = canonical({"owner": "agent-harness", "purpose": "disposable-v1",
                          "directory": parent.physical_identity()})
    marker = root / _OWNER
    if create and not marker.exists():
        # Never adopt entries left by another producer.
        with os.scandir(root) as entries:
            if any(row.name != _LOCK for row in entries):
                raise HarnessError("Unregistered cache namespace")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        with os.fdopen(parent.open(flags, name=_OWNER), "wb") as stream:
            stream.write(expected)
            stream.flush()
            os.fsync(stream.fileno())
        parent.sync()
    if (read_regular_file(marker, max_bytes=1024, missing_ok=True) != expected
            or marker.lstat().st_nlink != 1):
        raise HarnessError("Unrecognized cache owner")


def _owned(path):
    match = _NAME.fullmatch(path.name)
    if not match:
        return None
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or getattr(info, "st_file_attributes", 0) & 0x400 or info.st_size > MAX_ITEM):
        return None
    data = read_regular_file(path, max_bytes=MAX_ITEM)
    if hashlib.sha256(data).hexdigest() != match[1]:
        return None
    return (info.st_mtime_ns, info.st_size, info.st_dev, info.st_ino)


def store(state_dir, data, *, kind="cache"):
    """Register disposable bytes by publishing directly into the owned namespace."""
    if type(data) is not bytes or len(data) > MAX_ITEM or kind not in {"cache", "temp"}:
        raise HarnessError("Expected disposable cache/temp bytes within the item limit")
    root = _root(state_dir)
    target = root / (hashlib.sha256(data).hexdigest() + "." + kind)
    with ParentDirectory(root / _LOCK, create=True) as parent, _exclusive(parent):
        _verify_owner(parent, create=True)
        try:
            fd = parent.open(os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), name=target.name)
        except FileExistsError:
            if _owned(target) is None:
                raise HarnessError("Cache identity conflict")
            # Reuse never extends the original retention clock.
        else:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            parent.sync()
        parent.check()
    return target


def _scan(parent, report, *, apply):
    root = parent.path.parent
    rows = []
    with os.scandir(root) as entries:
        for index, entry in enumerate(entries):
            if index >= MAX_ENTRIES:
                raise HarnessError("Cache inventory exceeds limit")
            if entry.name == _OWNER or (entry.name == _LOCK and apply):
                continue
            if entry.name.endswith((".lock", ".guard")):
                report["status"] = "busy"
                return
            path = root / entry.name
            stamp = _owned(path)
            if stamp is None:
                report["ignored"] += 1
                continue
            if "by_kind" in report:
                totals = report["by_kind"][path.suffix[1:]]
                totals["count"] += 1
                totals["bytes"] += stamp[1]
            rows.append((stamp, path))
            report["owned_bytes"] += stamp[1]
    parent.check()
    remaining = report["owned_bytes"]
    cutoff = time.time_ns() - MAX_AGE * 10**9
    for stamp, path in sorted(rows):
        if stamp[0] > cutoff and remaining <= MAX_BYTES:
            break
        remaining -= stamp[1]
        report["eligible"] += 1
        report["eligible_bytes"] += stamp[1]
        if apply:
            _verify_owner(parent)
            if _owned(path) != stamp:
                raise HarnessError("Cache entry changed before removal")
            parent.unlink(path.name)
            report["removed"] += 1
            report["removed_bytes"] += stamp[1]


def clean(state_dir, *, apply=False, details=False):
    """Report by default. Purge expired entries, then oldest first down to cap."""
    if type(apply) is not bool:
        raise HarnessError("Explicit cache removal flag required")
    report = dict(schema_version=1, view="clean", status="ok", dry_run=not apply,
                  max_bytes=MAX_BYTES, max_age_days=MAX_AGE // 86400, owned_bytes=0,
                  eligible=0, eligible_bytes=0, removed=0, removed_bytes=0, ignored=0)
    if details:
        report["by_kind"] = {name: {"count": 0, "bytes": 0} for name in ("temp", "cache")}
    root = _root(state_dir)
    try:
        parent = ParentDirectory(root / _LOCK)
    except FileNotFoundError:
        return report
    with parent:
        _verify_owner(parent)
        if apply:
            try:
                with _exclusive(parent):
                    _scan(parent, report, apply=True)
            except FileExistsError:
                report["status"] = "busy"
        else:
            _scan(parent, report, apply=False)
    return report


def auto_clean(state_dir):
    """Best effort. GC failures must never trigger changes to task evidence."""
    try:
        return clean(state_dir, apply=True)
    except (OSError, ValueError, HarnessError):
        return {"schema_version": 1, "view": "clean", "status": "unavailable"}
