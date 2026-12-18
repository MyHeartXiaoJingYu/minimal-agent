import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4


SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY, user_id TEXT NOT NULL, title TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS turns (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE NOT NULL,
    session_id TEXT NOT NULL REFERENCES sessions(id), status TEXT NOT NULL, expires REAL NOT NULL,
    stop TEXT
);
CREATE INDEX IF NOT EXISTS turn_queue ON turns(session_id, status, seq);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL REFERENCES sessions(id),
    turn_id TEXT NOT NULL REFERENCES turns(id), role TEXT NOT NULL, content TEXT NOT NULL,
    created TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);
CREATE INDEX IF NOT EXISTS message_session ON messages(session_id, id);
CREATE TABLE IF NOT EXISTS profile_facts (
    session_id TEXT NOT NULL REFERENCES sessions(id), key TEXT NOT NULL, value TEXT NOT NULL,
    source_id INTEGER NOT NULL REFERENCES messages(id), PRIMARY KEY(session_id, key)
);
CREATE TABLE IF NOT EXISTS tool_runs (
    id TEXT PRIMARY KEY, turn_id TEXT NOT NULL REFERENCES turns(id),
    write_key TEXT, receipt TEXT NOT NULL, UNIQUE(turn_id, write_key)
);
CREATE TABLE IF NOT EXISTS trace (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, turn_id TEXT NOT NULL REFERENCES turns(id),
    event TEXT NOT NULL, detail TEXT NOT NULL
);
"""


def encode(data):
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


class SessionError(Exception):
    pass


class LeaseError(SessionError):
    pass


class ToolStorageError(Exception):
    pass


class Store:
    def __init__(self, path, lease_seconds=60):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lease_seconds = lease_seconds
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)

    @contextmanager
    def connect(self, write=False):
        db = sqlite3.connect(self.path, timeout=3, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        try:
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db
            if write:
                db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def new_session(self, user, title):
        session = uuid4().hex
        with self.connect(True) as db:
            db.execute("INSERT INTO sessions(id,user_id,title) VALUES(?,?,?)", (session, user, title[:160]))
        return session

    def sessions(self, user):
        with self.connect() as db:
            return [dict(row) for row in db.execute("SELECT id,title FROM sessions WHERE user_id=? ORDER BY rowid", (user,))]

    @staticmethod
    def verify(db, user, session):
        if db.execute("SELECT 1 FROM sessions WHERE id=? AND user_id=?", (session, user)).fetchone() is None:
            raise SessionError("当前用户下查无该会话。")

    def enqueue(self, user, session):
        turn = uuid4().hex
        with self.connect(True) as db:
            self.verify(db, user, session)
            db.execute("INSERT INTO turns(id,session_id,status,expires) VALUES(?,?,'queued',?)",
                       (turn, session, time.time() + self.lease_seconds))
        return turn

    def heartbeat(self, turn):
        now = time.time()
        with self.connect(True) as db:
            db.execute("UPDATE turns SET expires=? WHERE id=? AND status IN ('queued','running') AND expires>?",
                       (now + self.lease_seconds, turn, now))

    def claim(self, session, turn):
        now = time.time()
        with self.connect(True) as db:
            db.execute("UPDATE turns SET status='interrupted',stop='lease_expired' "
                       "WHERE session_id=? AND status IN ('queued','running') AND expires<=?", (session, now))
            row = db.execute("SELECT id,status FROM turns WHERE session_id=? AND status IN ('queued','running') "
                             "ORDER BY seq LIMIT 1", (session,)).fetchone()
            if row is not None and row["id"] == turn and row["status"] == "queued":
                db.execute("UPDATE turns SET status='running',expires=? WHERE id=?",
                           (now + self.lease_seconds, turn))
                return True
            status = db.execute("SELECT status FROM turns WHERE id=?", (turn,)).fetchone()
            if status is None or status[0] != "queued":
                raise LeaseError("轮次等待已中断。")
            return False

    @staticmethod
    def active(db, turn):
        if db.execute("SELECT 1 FROM turns WHERE id=? AND status='running' AND expires>?",
                      (turn, time.time())).fetchone() is None:
            raise LeaseError("轮次执行权已经失效。")

    def interrupt(self, turn):
        with self.connect(True) as db:
            db.execute("UPDATE turns SET status='interrupted',stop='interrupted' "
                       "WHERE id=? AND status IN ('queued','running')", (turn,))

    @staticmethod
    def event(db, turn, kind, detail):
        db.execute("INSERT INTO trace(turn_id,event,detail) VALUES(?,?,?)", (turn, kind, encode(detail)))

    def log(self, turn, kind, detail):
        with self.connect(True) as db:
            self.active(db, turn)
            self.event(db, turn, kind, detail)

    def begin(self, session, turn, text, facts):
        with self.connect(True) as db:
            self.active(db, turn)
            source = db.execute("INSERT INTO messages(session_id,turn_id,role,content) VALUES(?,?,'user',?)",
                                (session, turn, text)).lastrowid
            for key, value in facts:
                db.execute("INSERT INTO profile_facts VALUES(?,?,?,?) ON CONFLICT(session_id,key) "
                           "DO UPDATE SET value=excluded.value,source_id=excluded.source_id",
                           (session, key, value, source))
            return source

    def profile(self, session):
        with self.connect() as db:
            return [dict(row) for row in db.execute("SELECT key,value,source_id FROM profile_facts WHERE session_id=?",
                                                     (session,))]

    def history(self, session, turn=None):
        with self.connect() as db:
            rows = db.execute("SELECT m.id,m.turn_id,m.role,m.content,m.created,t.status FROM messages m "
                              "JOIN turns t ON t.id=m.turn_id WHERE m.session_id=? AND m.turn_id IS NOT ? "
                              "ORDER BY m.id", (session, turn))
            return [dict(row) for row in rows]

    def user_history(self, user, session):
        with self.connect() as db:
            self.verify(db, user, session)
        return self.history(session)

    def turn_receipts(self, session, turn):
        with self.connect() as db:
            rows = db.execute("SELECT r.receipt FROM tool_runs r JOIN turns t ON r.turn_id=t.id "
                              "WHERE t.session_id=? AND r.turn_id=? ORDER BY r.rowid", (session, turn))
            return [json.loads(row[0]) for row in rows]

    def trace(self, user, session, turn=None):
        with self.connect() as db:
            self.verify(db, user, session)
            rows = db.execute("SELECT x.turn_id,x.event,x.detail FROM trace x JOIN turns t ON x.turn_id=t.id "
                              "WHERE t.session_id=? AND (? IS NULL OR t.id=?) ORDER BY x.seq", (session, turn, turn))
            return [dict(turn_id=row[0], event=row[1], detail=json.loads(row[2])) for row in rows]

    def observe_response(self, session, turn, observer):
        if observer is not None:
            with self.connect(True) as db:
                self.active(db, turn)
                observer(db, session, None)

    def reuse_tool(self, session, turn, write_key, observer):
        if write_key is None:
            return None
        with self.connect(True) as db:
            self.active(db, turn)
            saved = db.execute("SELECT receipt FROM tool_runs WHERE turn_id=? AND write_key=?",
                               (turn, write_key)).fetchone()
            if saved is None:
                return None
            receipt = dict(json.loads(saved[0]), reused=True, changed=False)
            if observer is not None:
                observer(db, session, receipt)
            self.event(db, turn, "write_reused", {"receipt_id": receipt["receipt_id"], "tool": receipt["tool"]})
            return receipt

    def save_tool(self, session, turn, receipt, *, write_key, arguments, executed, started, observer,
                  run_local=None):
        try:
            with self.connect(True) as db:
                self.active(db, turn)
                if run_local is not None:
                    db.execute("SAVEPOINT tool_operation")
                    try:
                        receipt.update(run_local(db))
                        if not receipt["ok"]:
                            db.execute("ROLLBACK TO tool_operation")
                    finally:
                        db.execute("RELEASE tool_operation")
                db.execute("INSERT INTO tool_runs VALUES(?,?,?,?)",
                           (receipt["receipt_id"], turn, write_key if receipt["ok"] else None, encode(receipt)))
                db.execute("INSERT INTO messages(session_id,turn_id,role,content) VALUES(?,?,'tool',?)",
                           (session, turn, encode(receipt)))
                if observer is not None:
                    observer(db, session, receipt)
                self.event(db, turn, "tool", {"tool": receipt["tool"], "arguments": arguments,
                                              "receipt_id": receipt["receipt_id"], "ok": receipt["ok"],
                                              "executed": executed, "error": receipt.get("error"),
                                              "duration_ms": round((time.monotonic() - started) * 1000)})
        except sqlite3.Error as error:
            raise ToolStorageError from error
        return receipt

    def finish(self, session, turn, answer, reason, finalize=None):
        with self.connect(True) as db:
            self.active(db, turn)
            if finalize is not None:
                answer = finalize(db, session, answer)
            db.execute("INSERT INTO messages(session_id,turn_id,role,content) VALUES(?,?,'assistant',?)",
                       (session, turn, answer))
            self.event(db, turn, "stop", {"reason": reason})
            db.execute("UPDATE turns SET status='done',stop=? WHERE id=?", (reason, turn))
        return answer
