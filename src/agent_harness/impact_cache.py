"""Opt-in, per-checkout SQLite index. Never contains source text or paths."""
from __future__ import annotations

from contextlib import contextmanager, closing
import hashlib
import os
from pathlib import Path
import sys
import uuid

from .core import HarnessError, digest
from .file_io import ParentDirectory, canonical_directory, read_regular_file

MAX_BYTES = 16 * 1024 * 1024
SCHEMA = (
    "CREATE TABLE owner (checkout TEXT PRIMARY KEY)",
    "CREATE TABLE facts (id TEXT PRIMARY KEY, payload BLOB, checksum TEXT)",
)
# Only file-local syntax is reusable. Rebuild all cross-file edges per query.
EXTRACTOR = ("impact-facts-v1", tuple(sys.version_info[:3]))


class Index:
    def __init__(self, path, db, raw, owner):
        self.path, self.db, self.raw = path, db, raw
        self.live = set()
        self.dirty = raw is None
        db.execute("PRAGMA trusted_schema = OFF")
        if raw is not None:
            if len(raw) < 512 or not raw.startswith(b"SQLite format 3\0"):
                raise HarnessError("Unrecognized impact cache; refusing to alter it")
            db.deserialize(raw)
            schema = tuple(sql for sql, in db.execute(
                "SELECT sql FROM sqlite_master WHERE sql IS NOT NULL ORDER BY rowid LIMIT 3"))
            if schema != SCHEMA or db.execute("SELECT checkout FROM owner LIMIT 2").fetchall() != [(owner,)]:
                raise HarnessError("Unrecognized impact cache; refusing to alter it")
        else:
            for sql in SCHEMA:
                db.execute(sql)
            db.execute("INSERT INTO owner VALUES (?)", (owner,))
        page_size = db.execute("PRAGMA page_size").fetchone()[0]
        db.execute(f"PRAGMA max_page_count = {MAX_BYTES // page_size}")

    def key(self, name, sha256):
        return digest([EXTRACTOR, name, sha256])

    def get(self, key):
        row = self.db.execute("SELECT payload, checksum FROM facts WHERE id=?", (key,)).fetchone()
        if row and isinstance(row[0], bytes) and len(row[0]) <= 262144:
            if row[1] == hashlib.sha256(key.encode() + row[0]).hexdigest():
                self.live.add(key)
                return row[0]
        return None

    def put(self, key, payload):
        if len(payload) > 262144:
            return
        self.db.execute("INSERT OR REPLACE INTO facts VALUES (?,?,?)",
                        (key, payload, hashlib.sha256(key.encode() + payload).hexdigest()))
        self.live.add(key)
        self.dirty = True

    def prune(self, current):
        expired = {key for key, in self.db.execute("SELECT id FROM facts")} - current
        if expired:
            self.db.executemany("DELETE FROM facts WHERE id=?", ((key,) for key in expired))
            self.dirty = True

    def publish(self, parent):
        self.prune(self.live)
        if not self.dirty:
            return
        self.db.commit()
        data = self.db.serialize()
        if len(data) > MAX_BYTES:
            raise HarnessError("Impact cache exceeds size bound")
        if self.raw != read_regular_file(self.path, max_bytes=MAX_BYTES, missing_ok=True):
            raise HarnessError("Impact cache changed during query")
        staged = ".impact-" + uuid.uuid4().hex
        fd = parent.open(os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0), name=staged)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            parent.replace(staged)
        finally:
            parent.unlink(staged, missing_ok=True)


@contextmanager
def locked_cache(root, cache_dir, *, clear=False):
    """No SQLite path opens, sidecars or journals on untrusted storage."""
    import sqlite3

    directory = canonical_directory(cache_dir)
    if directory.is_relative_to(Path(root).resolve()):
        raise HarnessError("Use a private cache directory outside the checkout")
    owner = digest({"impact_checkout": str(root)})
    path = directory / ("impact-" + owner + ".sqlite3")
    if clear and not directory.exists():
        yield False
        return
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with ParentDirectory(path) as parent:
        lock = path.name + ".lock"
        try:
            fd = parent.open(os.O_CREAT | os.O_EXCL | os.O_WRONLY, name=lock)
        except FileExistsError as exc:
            raise HarnessError("Impact cache is locked") from exc
        try:
            os.close(fd)
            if any(path.with_name(path.name + suffix).exists() for suffix in ("-wal", "-shm", "-journal")):
                raise HarnessError("Unexpected impact cache sidecars")
            raw = read_regular_file(path, max_bytes=MAX_BYTES, missing_ok=True)
            with closing(sqlite3.connect(":memory:")) as db:
                if not hasattr(db, "serialize") or not hasattr(db, "deserialize"):
                    raise HarnessError("SQLite serialization is unavailable")
                db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, MAX_BYTES)
                index = Index(path, db, raw, owner)
                if clear:
                    if raw is not None:
                        if raw != read_regular_file(path, max_bytes=MAX_BYTES):
                            raise HarnessError("Impact cache changed before cleanup")
                        parent.unlink()
                    yield raw is not None
                else:
                    yield index
                    index.publish(parent)
        except sqlite3.Error as error:
            raise HarnessError("Invalid or full impact cache; retry without --cache-dir") from error
        finally:
            parent.unlink(lock)
