"""Store sync status and the latest successful assignment snapshot locally."""

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

DATABASE_PATH = Path(__file__).resolve().parent / "data" / "dashboard.sqlite3"

OVERRIDES_SCHEMA = """
    CREATE TABLE IF NOT EXISTS course_overrides (
        assignment_id TEXT PRIMARY KEY,
        course_name TEXT NOT NULL
    )
"""
COMPLETION_SCHEMA = """
    CREATE TABLE IF NOT EXISTS assignment_completion (
        assignment_id TEXT PRIMARY KEY,
        title TEXT NOT NULL,
        completed INTEGER NOT NULL,
        revision INTEGER NOT NULL DEFAULT 1,
        synced_revision INTEGER NOT NULL DEFAULT 0
    )
"""


def _timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def start_run():
    DATABASE_PATH.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(DATABASE_PATH)) as database, database:
        database.execute("""
            CREATE TABLE IF NOT EXISTS sync_runs (
                id INTEGER PRIMARY KEY,
                started_at TEXT NOT NULL,
                finished_at TEXT,
                failed_stage TEXT,
                error_type TEXT,
                counts TEXT
            )
        """)
        database.execute("""
            CREATE TABLE IF NOT EXISTS assignment_snapshot (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                run_id INTEGER NOT NULL,
                assignments TEXT NOT NULL
            )
        """)
        database.execute(OVERRIDES_SCHEMA)
        database.execute(COMPLETION_SCHEMA)
        cursor = database.execute("INSERT INTO sync_runs (started_at) VALUES (?)", (_timestamp(),))
        return cursor.lastrowid


def finish_run(run_id, *, assignments=(), counts=None, failure=None):
    with closing(sqlite3.connect(DATABASE_PATH)) as database, database:
        if failure is not None:
            database.execute("""
                UPDATE sync_runs SET finished_at = ?, failed_stage = ?, error_type = ?
                WHERE id = ?
            """, (_timestamp(), *failure, run_id))
            return

        snapshot = [
            {
                "id": assignment.id,
                "title": assignment.title,
                "due_date": assignment.due_date.isoformat(),
                "course_name": assignment.course_name,
            }
            for assignment in assignments
        ]
        database.execute("""
            UPDATE sync_runs SET finished_at = ?, counts = ? WHERE id = ?
        """, (_timestamp(), json.dumps(counts), run_id))
        database.execute("""
            INSERT INTO assignment_snapshot (id, run_id, assignments) VALUES (1, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                run_id = excluded.run_id, assignments = excluded.assignments
            WHERE excluded.run_id > assignment_snapshot.run_id
        """, (run_id, json.dumps(snapshot)))


def _read_overrides(database):
    exists = database.execute("""
        SELECT 1 FROM sqlite_master WHERE name = 'course_overrides'
    """).fetchone()
    if exists is None:
        return {}
    return dict(database.execute("SELECT assignment_id, course_name FROM course_overrides"))


def _read_completions(database):
    exists = database.execute("""
        SELECT 1 FROM sqlite_master WHERE name = 'assignment_completion'
    """).fetchone()
    if exists is None:
        return {}
    rows = database.execute("""
        SELECT assignment_id, title, completed, revision, synced_revision FROM assignment_completion
    """)
    return {assignment_id: (title, bool(completed), revision, synced_revision)
            for assignment_id, title, completed, revision, synced_revision in rows}


def read_completions():
    if not DATABASE_PATH.is_file():
        return {}
    with closing(sqlite3.connect(DATABASE_PATH.as_uri() + "?mode=ro", uri=True)) as database:
        return _read_completions(database)


def acknowledge_completions(revisions):
    if revisions:
        with closing(sqlite3.connect(DATABASE_PATH)) as database, database:
            database.executemany("""
                UPDATE assignment_completion SET synced_revision = revision
                WHERE assignment_id = ? AND revision = ?
            """, revisions)


def read_course_overrides():
    if not DATABASE_PATH.is_file():
        return {}
    with closing(sqlite3.connect(DATABASE_PATH.as_uri() + "?mode=ro", uri=True)) as database:
        return _read_overrides(database)


def _snapshot_assignment(database, assignment_id):
    snapshot = database.execute("SELECT assignments FROM assignment_snapshot WHERE id = 1").fetchone()
    if snapshot is None:
        return None
    return next((item for item in json.loads(snapshot[0]) if item.get("id") == assignment_id), None)


def save_completion(assignment_id, completed):
    if not DATABASE_PATH.is_file():
        return False
    with closing(sqlite3.connect(DATABASE_PATH)) as database, database:
        database.execute("BEGIN IMMEDIATE")
        assignment = _snapshot_assignment(database, assignment_id)
        if assignment is None:
            return False
        database.execute(COMPLETION_SCHEMA)
        database.execute("""
            INSERT INTO assignment_completion (assignment_id, title, completed) VALUES (?, ?, ?)
            ON CONFLICT(assignment_id) DO UPDATE SET
                title = excluded.title, completed = excluded.completed,
                revision = assignment_completion.revision + 1
            WHERE excluded.completed != assignment_completion.completed
        """, (assignment_id, assignment["title"], completed))
        return True


def save_course_override(assignment_id, course_name):
    if not DATABASE_PATH.is_file():
        return False
    with closing(sqlite3.connect(DATABASE_PATH)) as database, database:
        database.execute("BEGIN IMMEDIATE")
        if _snapshot_assignment(database, assignment_id) is None:
            return False
        database.execute(OVERRIDES_SCHEMA)
        if course_name:
            database.execute("""
                INSERT INTO course_overrides (assignment_id, course_name) VALUES (?, ?)
                ON CONFLICT(assignment_id) DO UPDATE SET course_name = excluded.course_name
            """, (assignment_id, course_name))
        else:
            database.execute("DELETE FROM course_overrides WHERE assignment_id = ?", (assignment_id,))
        return True


def read_dashboard():
    if not DATABASE_PATH.is_file():
        return None, None, []

    with closing(sqlite3.connect(DATABASE_PATH.as_uri() + "?mode=ro", uri=True)) as database:
        database.row_factory = sqlite3.Row
        database.execute("BEGIN")
        tables = database.execute("""
            SELECT name FROM sqlite_master WHERE name = 'sync_runs'
        """).fetchone()
        if tables is None:
            return None, None, []

        latest = database.execute("SELECT * FROM sync_runs ORDER BY id DESC LIMIT 1").fetchone()
        snapshot = database.execute("""
            SELECT sync_runs.finished_at, sync_runs.counts, assignment_snapshot.assignments
            FROM assignment_snapshot JOIN sync_runs ON sync_runs.id = assignment_snapshot.run_id
        """).fetchone()
        if snapshot is None:
            return latest, None, []

        assignments = json.loads(snapshot["assignments"])
        overrides = _read_overrides(database)
        completions = _read_completions(database)
        for assignment in assignments:
            assignment_id = assignment.get("id")
            override = overrides.get(assignment_id)
            if override is not None:
                assignment["course_name"] = override
                assignment["course_override"] = override
            if assignment_id in completions:
                _, completed, revision, synced_revision = completions[assignment_id]
                assignment["completed"] = completed
                assignment["completion_pending"] = revision != synced_revision
        return latest, snapshot, assignments
