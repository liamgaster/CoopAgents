"""SQLite persistence: tasks/builds, the agent room, votes and event history."""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import closing
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
  id TEXT PRIMARY KEY,
  type TEXT NOT NULL DEFAULT 'task',
  name TEXT NOT NULL DEFAULT '',
  prompt TEXT NOT NULL,
  status TEXT NOT NULL,
  phase TEXT NOT NULL DEFAULT 'queued',
  created_at TEXT,
  updated_at TEXT,
  rounds INTEGER NOT NULL DEFAULT 2,
  strategy TEXT NOT NULL DEFAULT 'split',
  agents TEXT,
  result TEXT,
  error TEXT,
  callback_url TEXT,
  consensus TEXT,
  target TEXT NOT NULL DEFAULT '',
  payload TEXT,
  delivery TEXT,
  deliver INTEGER NOT NULL DEFAULT 0,
  approval TEXT,
  workspace TEXT,
  project TEXT,
  limits TEXT,
  checkpoint TEXT,
  git INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS messages (
  task_id TEXT NOT NULL,
  seq INTEGER NOT NULL,
  ts TEXT,
  author TEXT,
  kind TEXT,
  text TEXT,
  proposal_id TEXT,
  PRIMARY KEY (task_id, seq)
);
CREATE TABLE IF NOT EXISTS votes (
  task_id TEXT NOT NULL,
  proposal_id TEXT NOT NULL,
  author TEXT NOT NULL,
  decision TEXT NOT NULL,
  comment TEXT,
  ts TEXT,
  PRIMARY KEY (task_id, proposal_id, author)
);
CREATE TABLE IF NOT EXISTS events (
  topic TEXT NOT NULL,
  seq INTEGER NOT NULL,
  ts TEXT,
  kind TEXT,
  agent TEXT,
  text TEXT,
  data TEXT,
  PRIMARY KEY (topic, seq)
);
"""


def _json(value):
    return None if value is None else json.dumps(value)


def _load(raw, default):
    if raw is None:
        return default
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return default


class Store:
    def __init__(self, path: Path | str):
        self.path = str(path)
        self._lock = threading.Lock()
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        with self._lock, closing(self._connect()) as conn, conn:
            conn.executescript(SCHEMA)
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(tasks)")}
            for name, ddl in (("approval", "TEXT"), ("workspace", "TEXT"),
                              ("project", "TEXT"), ("limits", "TEXT"),
                              ("checkpoint", "TEXT"),
                              ("git", "INTEGER NOT NULL DEFAULT 0"),
                              ("strategy", "TEXT NOT NULL DEFAULT 'split'")):
                if name not in columns:
                    conn.execute(f"ALTER TABLE tasks ADD COLUMN {name} {ddl}")

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=15.0)
        conn.row_factory = sqlite3.Row
        return conn

    # ------------------------------------------------------------- tasks
    def create_task(
        self,
        *,
        id: str,
        prompt: str,
        status: str = "queued",
        phase: str = "queued",
        created_at: str = "",
        updated_at: str = "",
        rounds: int = 2,
        strategy: str = "split",
        agents: list[str] | None = None,
        callback_url: str = "",
        task_type: str = "task",
        name: str = "",
        target: str = "",
        payload: dict | None = None,
        deliver: bool = False,
        approval_mode: str = "ask",
        project: str = "",
        limits: dict | None = None,
        checkpoint: dict | None = None,
        git: bool = False,
    ) -> None:
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute(
                "INSERT INTO tasks (id, type, name, prompt, status, phase, created_at,"
                " updated_at, rounds, strategy, agents, callback_url, target, payload,"
                " deliver, approval, project, limits, checkpoint, git)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    id, task_type, name, prompt, status, phase, created_at, updated_at,
                    rounds, strategy, _json(list(agents or [])), callback_url, target,
                    _json(payload or {}), 1 if deliver else 0,
                    _json({"mode": approval_mode, "status": "not_requested"}),
                    project, _json(limits or {}), _json(checkpoint or {}),
                    1 if git else 0,
                ),
            )

    def update_task(self, task_id: str, **fields) -> None:
        allowed = {
            "status", "phase", "updated_at", "result", "error", "consensus",
            "rounds", "strategy", "agents", "callback_url", "target", "payload",
            "delivery",
            "deliver", "name", "approval", "workspace", "project", "limits",
            "checkpoint", "git",
        }
        sets, values = [], []
        for key, value in fields.items():
            if key not in allowed:
                continue
            if key in ("result", "consensus", "payload", "delivery", "agents",
                       "approval", "limits", "checkpoint"):
                value = _json(value)
            elif key in ("deliver", "git"):
                value = 1 if value else 0
            sets.append(f"{key} = ?")
            values.append(value)
        if not sets:
            return
        values.append(task_id)
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute(f"UPDATE tasks SET {', '.join(sets)} WHERE id = ?", values)

    def _task_row(self, row) -> dict:
        if row is None:
            return None
        data = dict(row)
        data["agents"] = _load(data.get("agents"), [])
        data["result"] = _load(data.get("result"), None)
        data["consensus"] = _load(data.get("consensus"), None)
        data["payload"] = _load(data.get("payload"), {})
        data["delivery"] = _load(data.get("delivery"), None)
        data["approval"] = _load(
            data.get("approval"), {"mode": "ask", "status": "not_requested"}
        )
        data["strategy"] = data.get("strategy") or "split"
        data["workspace"] = data.get("workspace") or ""
        data["project"] = data.get("project") or ""
        data["limits"] = _load(data.get("limits"), {})
        data["checkpoint"] = _load(data.get("checkpoint"), None)
        data["deliver"] = bool(data.get("deliver"))
        data["git"] = bool(data.get("git"))
        data["type"] = data.get("type") or "task"
        return data

    def get_task(self, task_id: str) -> dict | None:
        with self._lock, closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return self._task_row(row)

    def list_tasks(self, limit: int = 50, task_type: str | None = None) -> list[dict]:
        with self._lock, closing(self._connect()) as conn:
            if task_type:
                rows = conn.execute(
                    "SELECT * FROM tasks WHERE type = ? ORDER BY created_at DESC LIMIT ?",
                    (task_type, int(limit)),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM tasks ORDER BY created_at DESC LIMIT ?", (int(limit),)
                ).fetchall()
        return [self._task_row(r) for r in rows]

    # ---------------------------------------------------------- messages
    def add_message(
        self,
        task_id: str,
        *,
        author: str,
        kind: str,
        text: str,
        proposal_id: str | None = None,
        ts: str = "",
    ) -> dict:
        with self._lock, closing(self._connect()) as conn, conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) FROM messages WHERE task_id = ?", (task_id,)
            ).fetchone()
            seq = int(row[0]) + 1
            conn.execute(
                "INSERT INTO messages (task_id, seq, ts, author, kind, text, proposal_id)"
                " VALUES (?,?,?,?,?,?,?)",
                (task_id, seq, ts, author, kind, text, proposal_id),
            )
        return {
            "seq": seq, "ts": ts, "author": author, "kind": kind,
            "text": text, "proposal_id": proposal_id,
        }

    def messages(self, task_id: str, since: int = 0, limit: int = 200) -> list[dict]:
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM messages WHERE task_id = ? AND seq > ? ORDER BY seq LIMIT ?",
                (task_id, int(since), int(limit)),
            ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------- votes
    def add_vote(
        self,
        task_id: str,
        *,
        proposal_id: str,
        author: str,
        decision: str,
        comment: str = "",
        ts: str = "",
    ) -> dict:
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute(
                "INSERT INTO votes (task_id, proposal_id, author, decision, comment, ts)"
                " VALUES (?,?,?,?,?,?)"
                " ON CONFLICT(task_id, proposal_id, author) DO UPDATE SET"
                " decision = excluded.decision, comment = excluded.comment, ts = excluded.ts",
                (task_id, proposal_id, author, decision, comment, ts),
            )
        return {
            "task_id": task_id, "proposal_id": proposal_id, "author": author,
            "decision": decision, "comment": comment, "ts": ts,
        }

    def votes(self, task_id: str, proposal_id: str | None = None) -> list[dict]:
        with self._lock, closing(self._connect()) as conn:
            if proposal_id:
                rows = conn.execute(
                    "SELECT * FROM votes WHERE task_id = ? AND proposal_id = ? ORDER BY ts",
                    (task_id, proposal_id),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM votes WHERE task_id = ? ORDER BY ts", (task_id,)
                ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------ events
    def add_event(self, topic: str, event: dict) -> int:
        with self._lock, closing(self._connect()) as conn, conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) FROM events WHERE topic = ?", (topic,)
            ).fetchone()
            seq = int(row[0]) + 1
            conn.execute(
                "INSERT INTO events (topic, seq, ts, kind, agent, text, data)"
                " VALUES (?,?,?,?,?,?,?)",
                (
                    topic, seq, event.get("ts"), event.get("kind"),
                    event.get("agent"), event.get("text"),
                    _json({k: v for k, v in event.items()
                           if k not in ("seq", "ts", "kind", "agent", "text")}),
                ),
            )
        return seq

    def events(self, topic: str, since: int = 0, limit: int = 500) -> list[dict]:
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM events WHERE topic = ? AND seq > ? ORDER BY seq LIMIT ?",
                (topic, int(since), int(limit)),
            ).fetchall()
        out = []
        for row in rows:
            item = dict(row)
            item["data"] = _load(item.get("data"), {})
            out.append(item)
        return out
