"""Local, application-key-owned sessions and durable non-streaming turns."""
import hashlib
import json
import os
import sqlite3
import stat
import time
import uuid
from contextlib import contextmanager
from pathlib import Path


class SessionQuotaError(Exception):
    pass


class SessionTurnError(Exception):
    def __init__(self, code, status=409):
        super().__init__(code)
        self.code = code
        self.status = status


class SessionStore:
    def __init__(self, path, *, ttl_seconds=30 * 86400, max_per_key=100, max_turns=100,
                 max_per_project=1000, max_message_chars=16384, max_db_mib=0):
        self.path = path
        self.ttl_seconds = ttl_seconds
        self.max_per_key = max_per_key
        self.max_turns = max_turns
        self.max_per_project = max_per_project
        self.max_message_chars = max_message_chars
        self.max_db_mib = max_db_mib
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
                version = 1
            if version == 1:
                db.execute("""CREATE TABLE session_turns (
                    seq INTEGER PRIMARY KEY,
                    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
                    retry_key TEXT NOT NULL, digest TEXT NOT NULL,
                    state TEXT NOT NULL CHECK(state IN ('pending', 'committed', 'failed')),
                    created REAL NOT NULL, input TEXT, output TEXT,
                    UNIQUE(session_id, retry_key))""")
                db.execute("""CREATE UNIQUE INDEX session_one_pending ON session_turns(session_id)
                    WHERE state = 'pending'""")
                version = 2
            if version == 2:
                db.execute("ALTER TABLE session_turns ADD COLUMN input_messages TEXT")
                version = 3
            if version == 3:
                db.execute("ALTER TABLE session_turns ADD COLUMN checkpoint TEXT")
                db.execute("PRAGMA user_version=4")
            elif version != 4:
                raise sqlite3.DatabaseError("Unsupported session database version")
            db.execute("SELECT id, owner, title, metadata, created, updated, expires FROM sessions LIMIT 0")
            db.execute("""SELECT seq, session_id, retry_key, digest, state, created, input,
                          input_messages, output, checkpoint FROM session_turns LIMIT 0""")

    @contextmanager
    def _connect(self):
        # Only the constructor creates the private file. A missing mount or
        # removed database during operation must surface as a storage failure.
        uri = Path(self.path).absolute().as_uri() + "?mode=rw"
        db = sqlite3.connect(uri, uri=True, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            if self.max_db_mib:
                page_size = db.execute("PRAGMA page_size").fetchone()[0]
                pages = self.max_db_mib * 1024 * 1024 // page_size
                db.execute(f"PRAGMA max_page_count={pages}")
            db.execute("PRAGMA secure_delete=ON")
            db.execute("PRAGMA foreign_keys=ON")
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

    def _check_project_quota(self, db, owner, project, now, exclude_id):
        if not project:
            return
        count = db.execute(
            """SELECT count(*) FROM sessions WHERE owner = ? AND expires > ? AND id != ?
               AND json_extract(metadata, '$.project') = ?""", (owner, now, exclude_id, project)
        ).fetchone()[0]
        if count >= self.max_per_project:
            raise SessionQuotaError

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
            self._check_project_quota(db, owner, metadata.get("project"), now, session_id)
            row = db.execute(
                """INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?, ?) RETURNING *""",
                (session_id, owner, title, json.dumps(metadata), now, now, now + self.ttl_seconds),
            ).fetchone()
        return self._serialize(row)

    def list(self, key, after, limit, search=""):
        with self._connect() as db:
            rows = db.execute(
                """SELECT * FROM sessions WHERE owner = ? AND expires > ? AND id > ?
                   AND (? = '' OR instr(lower(title), lower(?)) OR instr(id, lower(?))
                        OR instr(lower(json_extract(metadata, '$.project')), lower(?)))
                   ORDER BY id LIMIT ?""",
                (self._owner(key), time.time(), after, search, search, search, search, limit + 1),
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

    def overview(self, key, session_id):
        with self._connect() as db:
            db.execute("BEGIN")
            self._require_session(db, key, session_id, time.time())
            counts = db.execute(
                """SELECT count(*) AS turns, sum(json_extract(output,'$.usage.total_tokens')) AS tokens,
                          count(json_extract(output,'$.usage.total_tokens')) AS turns_with_token_counts,
                          sum(json_extract(output,'$.estimated_cost_usd')) AS estimated_cost_usd,
                          count(json_extract(output,'$.estimated_cost_usd')) AS turns_with_cost,
                          count(checkpoint) AS checkpoints,
                          sum(json_extract(checkpoint,'$.usage.total_tokens')) AS checkpoint_tokens,
                          sum(json_extract(checkpoint,'$.cost_usd')) AS checkpoint_cost_usd,
                          count(json_extract(checkpoint,'$.cost_usd')) AS checkpoints_with_cost
                   FROM session_turns WHERE session_id=?""", (session_id,)
            ).fetchone()
            latest = db.execute(
                """SELECT state FROM session_turns WHERE session_id=? ORDER BY seq DESC LIMIT 1""", (session_id,)
            ).fetchone()
            last_output = db.execute(
                """SELECT json_extract(output,'$.provider') AS provider, json_extract(output,'$.model') AS model,
                          json_extract(output,'$.context_usage') AS context_usage FROM session_turns
                   WHERE session_id=? AND state='committed' ORDER BY seq DESC LIMIT 1""", (session_id,)
            ).fetchone()
        usage = dict(counts)
        usage.update(owner_id=self._owner(key)[:10], state=latest[0] if latest else "empty")
        if last_output:
            usage.update(provider=last_output["provider"], model=last_output["model"],
                         context_usage=json.loads(last_output["context_usage"] or "null"))
        return usage

    def activity_counts(self):
        with self._connect() as db:
            return tuple(db.execute(
                """SELECT count(CASE WHEN state='committed' THEN 1 END) -
                          count(DISTINCT CASE WHEN state='committed' THEN session_id END),
                          count(CASE WHEN json_extract(output, '$.omitted_turns') > 0 THEN 1 END),
                          count(checkpoint)
                   FROM session_turns JOIN sessions ON id=session_id WHERE expires>?""",
                (time.time(),),
            ).fetchone())

    def metrics(self):
        """Count active sessions and their turns in one read snapshot."""
        now = time.time()
        with self._connect() as db:
            db.execute("BEGIN")
            active = db.execute("SELECT count(*) FROM sessions WHERE expires > ?", (now,)).fetchone()[0]
            states = dict.fromkeys(("pending", "committed", "failed"), 0)
            states.update(db.execute(
                """SELECT state, count(*) FROM session_turns JOIN sessions ON session_id = id
                   WHERE expires > ? GROUP BY state""", (now,),
            ))
            pages = db.execute("PRAGMA page_count").fetchone()[0]
            page_size = db.execute("PRAGMA page_size").fetchone()[0]
        return active, states, pages * page_size

    def update(self, key, session_id, changes):
        now = time.time()
        metadata = json.dumps(changes["metadata"]) if "metadata" in changes else None
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if metadata is not None:
                owner = self._owner(key)
                previous = db.execute("SELECT metadata FROM sessions WHERE owner=? AND id=? AND expires>?",
                                      (owner, session_id, now)).fetchone()
                if previous is None:
                    return None
                project = changes["metadata"].get("project")
                if project != json.loads(previous[0]).get("project"):
                    self._check_project_quota(db, owner, project, now, session_id)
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

    def _require_session(self, db, key, session_id, now):
        row = db.execute(
            "SELECT id FROM sessions WHERE owner = ? AND id = ? AND expires > ?",
            (self._owner(key), session_id, now),
        ).fetchone()
        if row is None:
            raise SessionTurnError("session_not_found", 404)

    def begin_turn(self, key, session_id, retry_key, body, reasoning):
        """Serialize admissions without holding a database lock during inference."""
        now = time.time()
        encoded = json.dumps(body, sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(json.dumps([encoded, reasoning]).encode()).hexdigest()
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._require_session(db, key, session_id, now)
            previous = db.execute(
                "SELECT digest, state, output FROM session_turns WHERE session_id = ? AND retry_key = ?",
                (session_id, retry_key),
            ).fetchone()
            if previous:
                if previous["digest"] != digest:
                    raise SessionTurnError("idempotency_key_conflict")
                if previous["state"] == "committed":
                    return None, json.loads(previous["output"])
                raise SessionTurnError("turn_" + previous["state"])
            if (len(body.get("content", "")) > self.max_message_chars or any(
                    len(result["content"]) > self.max_message_chars for result in body.get("tool_results", []))):
                raise SessionTurnError("session_message_too_large", 413)
            if db.execute(
                "SELECT 1 FROM session_turns WHERE session_id = ? AND state = 'pending'", (session_id,)
            ).fetchone():
                raise SessionTurnError("turn_pending")
            count = db.execute("SELECT count(*) FROM session_turns WHERE session_id = ?", (session_id,)).fetchone()[0]
            if count >= self.max_turns:
                raise SessionTurnError("session_turn_limit", 429)
            history = []
            for row in db.execute(
                """SELECT input, input_messages, output FROM session_turns WHERE session_id = ? AND state = 'committed'
                   ORDER BY seq""", (session_id,)
            ):
                inputs = (json.loads(row["input_messages"]) if row["input_messages"] is not None
                          else [{"role": "user", "content": row["input"]}])
                output = json.loads(row["output"])
                assistant = {"role": "assistant", "content": output["content"]}
                if output.get("tool_calls"):
                    assistant["tool_calls"] = output["tool_calls"]
                history.extend(inputs)
                history.append(assistant)
            pending_calls = history[-1].get("tool_calls", []) if history else []
            expected_ids = [call["id"] for call in pending_calls]
            provided = {result["tool_call_id"]: result for result in body.get("tool_results", [])}
            if set(expected_ids) != provided.keys():
                raise SessionTurnError("tool_results_required" if expected_ids else "unexpected_tool_results")
            if pending_calls:
                defined = {tool["function"]["name"] for tool in body.get("tools", [])}
                if any(call["function"]["name"] not in defined for call in pending_calls):
                    raise SessionTurnError("tool_definitions_required", 400)
                next_messages = [provided[call_id] for call_id in expected_ids]
            else:
                next_messages = [{"role": "user", "content": body["content"]}]
            seq = db.execute(
                """INSERT INTO session_turns(session_id, retry_key, digest, state, created)
                   VALUES (?, ?, ?, 'pending', ?) RETURNING seq""",
                (session_id, retry_key, digest, now),
            ).fetchone()[0]
        return seq, (history, next_messages)

    def latest_checkpoint(self, key, session_id):
        with self._connect() as db:
            db.execute("BEGIN")
            self._require_session(db, key, session_id, time.time())
            row = db.execute("""SELECT checkpoint FROM session_turns WHERE session_id = ?
                                AND checkpoint IS NOT NULL ORDER BY seq DESC LIMIT 1""", (session_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def save_checkpoint(self, key, session_id, seq, checkpoint):
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._require_session(db, key, session_id, time.time())
            changed = db.execute("""UPDATE session_turns SET checkpoint = ? WHERE session_id = ?
                                    AND seq = ? AND state = 'pending' AND checkpoint IS NULL""",
                                 (json.dumps(checkpoint), session_id, seq))
            if changed.rowcount != 1:
                raise SessionTurnError("turn_no_longer_pending")

    def finish_turn(self, key, session_id, seq, *, inputs=None, output=None):
        now = time.time()
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._require_session(db, key, session_id, now)
            result = db.execute(
                """UPDATE session_turns SET state = ?, input_messages = ?, output = ?
                   WHERE session_id = ? AND seq = ? AND state = 'pending'""",
                ("committed" if output is not None else "failed",
                 json.dumps(inputs) if inputs is not None else None,
                 json.dumps(output) if output is not None else None, session_id, seq),
            )
            if result.rowcount != 1:
                raise SessionTurnError("turn_no_longer_pending")
            db.execute("UPDATE sessions SET updated = ? WHERE id = ?", (now, session_id))

    def turns(self, key, session_id, after, limit):
        with self._connect() as db:
            db.execute("BEGIN")
            self._require_session(db, key, session_id, time.time())
            rows = db.execute(
                """SELECT seq, state, created, input, input_messages, output, checkpoint FROM session_turns
                   WHERE session_id = ? AND seq > ? ORDER BY seq LIMIT ?""",
                (session_id, after, limit + 1),
            ).fetchall()
        data = []
        for row in rows[:limit]:
            item = {"id": row["seq"], "state": row["state"], "created": row["created"]}
            if row["checkpoint"] is not None:
                item["checkpoint"] = json.loads(row["checkpoint"])
            if row["state"] == "committed":
                if row["input_messages"] is None:
                    item["input"] = row["input"]
                else:
                    inputs = json.loads(row["input_messages"])
                    if len(inputs) == 1 and inputs[0]["role"] == "user":
                        item["input"] = inputs[0]["content"]
                    else:
                        item["tool_results"] = inputs
                item["output"] = json.loads(row["output"])
            data.append(item)
        return {"data": data, "next_cursor": data[-1]["id"] if len(rows) > limit else None}
