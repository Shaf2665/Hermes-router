"""Local, application-key-owned session metadata for managed conversations."""
import hashlib
import json
import os
import sqlite3
import stat
import time
import uuid
from contextlib import contextmanager


class SessionQuotaError(Exception):
    pass


class SessionStore:
    def __init__(self, path, *, ttl_seconds=30 * 86400, max_per_key=100):
        self.path = path
        self.ttl_seconds = ttl_seconds
        self.max_per_key = max_per_key
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            info = os.lstat(path)
            if not stat.S_ISREG(info.st_mode) or (os.name == "posix" and info.st_mode & 0o077):
                raise PermissionError("Session database must be a private regular file")
        else:
            os.close(fd)
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                db.execute("""CREATE TABLE sessions (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL,
                    title TEXT NOT NULL, metadata TEXT NOT NULL,
                    created REAL NOT NULL, updated REAL NOT NULL,
                    expires REAL NOT NULL)""")
                db.execute("CREATE INDEX sessions_owner ON sessions(owner, id)")
                db.execute("CREATE INDEX sessions_expiry ON sessions(expires)")
                db.execute("PRAGMA user_version=1")
            elif version != 1:
                raise sqlite3.DatabaseError("Unsupported session database version")
            db.execute("SELECT id, owner, title, metadata, created, updated, expires FROM sessions LIMIT 0")

    @contextmanager
    def _connect(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA secure_delete=ON")
        try:
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def _owner(key):
        return hashlib.sha256(key.encode()).hexdigest()

    @staticmethod
    def _serialize(row):
        if row is None:
            return None
        doc = dict(row)
        doc.pop("owner")
        doc["metadata"] = json.loads(doc["metadata"])
        return doc

    def create(self, key, title, metadata):
        owner = self._owner(key)
        now = time.time()
        session_id = uuid.uuid4().hex
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM sessions WHERE expires <= ?", (now,))
            count = db.execute("SELECT count(*) FROM sessions WHERE owner = ?", (owner,)).fetchone()[0]
            if count >= self.max_per_key:
                raise SessionQuotaError
            row = db.execute(
                """INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?, ?) RETURNING *""",
                (session_id, owner, title, json.dumps(metadata), now, now, now + self.ttl_seconds),
            ).fetchone()
        return self._serialize(row)

    def list(self, key, after, limit):
        with self._connect() as db:
            rows = db.execute(
                """SELECT * FROM sessions WHERE owner = ? AND expires > ? AND id > ?
                   ORDER BY id LIMIT ?""",
                (self._owner(key), time.time(), after, limit + 1),
            ).fetchall()
        items = [self._serialize(row) for row in rows[:limit]]
        return {"data": items, "next_cursor": items[-1]["id"] if len(rows) > limit else None}

    def get(self, key, session_id):
        with self._connect() as db:
            row = db.execute(
                "SELECT * FROM sessions WHERE owner = ? AND id = ? AND expires > ?",
                (self._owner(key), session_id, time.time()),
            ).fetchone()
        return self._serialize(row)

    def update(self, key, session_id, changes):
        now = time.time()
        metadata = json.dumps(changes["metadata"]) if "metadata" in changes else None
        with self._connect() as db:
            row = db.execute(
                """UPDATE sessions SET title = COALESCE(?, title),
                   metadata = COALESCE(?, metadata), updated = ?
                   WHERE owner = ? AND id = ? AND expires > ? RETURNING *""",
                (changes.get("title"), metadata, now, self._owner(key), session_id, now),
            ).fetchone()
        return self._serialize(row)

    def delete(self, key, session_id):
        with self._connect() as db:
            result = db.execute(
                "DELETE FROM sessions WHERE owner = ? AND id = ? AND expires > ?",
                (self._owner(key), session_id, time.time()),
            )
            return result.rowcount == 1
