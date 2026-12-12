"""Private, replaceable SQLite projection of native YAML deliveries.

The existing project observer lease serializes writers. The YAML is published
first, so an interrupted insert is discovered on the next inventory. Nothing
here is an acceptance source. Queries do not create or repair files.
"""
from __future__ import annotations

from contextlib import closing
import json
import os
import sqlite3
import stat
import uuid

from .core import HarnessError, canonical, digest
from .execution_ledger import safe_private

INDEX = "events.sqlite3"
LIMIT = 10000
_DDL = ("CREATE TABLE events(name TEXT PRIMARY KEY, stamp TEXT NOT NULL, "
        "generation INTEGER NOT NULL, projection BLOB NOT NULL, checksum TEXT NOT NULL)")
_CACHE_ERRORS = (OSError, sqlite3.Error, ValueError, TypeError, OverflowError, HarnessError)


def _stamp(info):
    return f"{info.st_size}:{info.st_mtime_ns}:{info.st_ctime_ns}"


def inventory(directory):
    """Cheap filesystem metadata, never a proof of source validity."""
    files = {}
    if directory.exists():
        with os.scandir(directory) as entries:
            for entry in entries:
                if not entry.name.endswith(".yaml"):
                    continue
                if len(files) >= LIMIT:
                    raise HarnessError("NATIVE_OBSERVATION_STORE_BOUND")
                files[entry.name] = _stamp(entry.stat(follow_symlinks=False))
    return files


def _safe_path(directory):
    path = safe_private(directory / INDEX)
    if path.exists():
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 64 << 20:
            raise HarnessError("UNSAFE_OBSERVATION_INDEX")
    # Never open an external WAL or roll back a hot journal into the cache.
    for suffix in ("-wal", "-shm", "-journal"):
        if safe_private(path.with_name(path.name + suffix)).exists():
            raise HarnessError("UNSAFE_OBSERVATION_SIDECAR")
    return path


def _open(path, *, write=False, create=False):
    mode = "rw" if write else "ro"
    db = sqlite3.connect(path.as_uri() + "?mode=" + mode, uri=True, timeout=0.1)
    try:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA temp_store=MEMORY")
        db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 16384)
        if write:
            # Cache only. A torn page is recovered from authoritative YAML.
            db.execute("PRAGMA journal_mode=MEMORY")
        else:
            db.execute("PRAGMA query_only=ON")
        if create:
            db.execute(_DDL)
        elif db.execute("SELECT sql FROM sqlite_master WHERE sql IS NOT NULL LIMIT 2").fetchall() != [(_DDL,)]:
            raise ValueError("Unexpected observation index schema")
        return db
    except BaseException:
        db.close()
        raise


def _parameters(project, name, stamp, row):
    body = canonical(row)
    return name, stamp, row["generation"], body, digest([project, name, stamp, row])


def _create(path, rows):
    temp = path.with_name("events-" + uuid.uuid4().hex + ".tmp")
    temp.touch(mode=0o600, exist_ok=False)
    try:
        with closing(_open(temp, write=True, create=True)) as db, db:
            db.executemany("INSERT INTO events VALUES(?,?,?,?,?)", rows)
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def generation(directory, project, read):
    """Recover stale, absent or damaged projection under the writer lease.

    Check the authoritative tip even on a hit. Unreadable records are never
    silently dropped to allocate a lower generation.
    """
    files = inventory(directory)
    if len(files) >= LIMIT:
        raise HarnessError("NATIVE_OBSERVATION_STORE_BOUND")
    entries = cached(directory, project, files=files)
    if entries is not None:
        if not entries:
            return 0
        tip = max(entries, key=lambda row: row["generation"])
        if read(directory / (tip["record_id"] + ".yaml")) == tip:
            return tip["generation"]
    rows = [_parameters(project, name, stamp, read(directory / name)) for name, stamp in files.items()]
    try:
        _create(_safe_path(directory), rows)
    except _CACHE_ERRORS:
        pass  # unsafe cache locations, contention, etc. never prevent the YAML write
    return max((row[2] for row in rows), default=0)


def append(directory, project, target, row):
    try:
        with closing(_open(_safe_path(directory), write=True)) as db, db:
            db.execute("INSERT INTO events VALUES(?,?,?,?,?)",
                       _parameters(project, target.name, _stamp(target.lstat()), row))
        return True
    except _CACHE_ERRORS:
        return False


def cached(directory, project, *, files=None):
    """Return None on any drift. Caller falls back to original receipts."""
    try:
        path = _safe_path(directory)
        if not path.exists():
            return None
        files = dict(files) if files is not None else inventory(directory)
        rows = []
        with closing(_open(path)) as db:
            for name, stamp, number, body, checksum in db.execute("SELECT * FROM events LIMIT ?", (LIMIT + 1,)):
                if not isinstance(name, str) or not isinstance(stamp, str) or files.pop(name, None) != stamp:
                    return None
                row = json.loads(body)
                if (not isinstance(row, dict) or type(number) is not int or row.get("generation") != number
                        or row.get("record_id") + ".yaml" != name
                        or digest([project, name, stamp, row]) != checksum):
                    return None
                rows.append(row)
        return None if files else rows
    except (*_CACHE_ERRORS, RecursionError):
        return None
