"""Persist aggregate media and avatar outcomes for the local archive."""

from contextlib import closing, contextmanager
import sqlite3
import time


@contextmanager
def asset_run(db_path, task, platform):
    counts = {"saved": 0, "failed": 0, "skipped": 0}
    with closing(sqlite3.connect(db_path, timeout=30)) as db:
        with db:
            db.execute("""CREATE TABLE IF NOT EXISTS asset_runs (
                id INTEGER PRIMARY KEY, task TEXT, platform TEXT, started REAL,
                finished REAL, status TEXT, saved INTEGER, failed INTEGER, skipped INTEGER)""")
            job = db.execute("INSERT INTO asset_runs(task,platform,started,status) VALUES(?,?,?,'running')",
                             (task, platform or "all", time.time())).lastrowid
        status = "failed"
        try:
            yield counts
            status = "partial" if counts["failed"] else "success"
        finally:
            with db:
                db.execute("UPDATE asset_runs SET finished=?,status=?,saved=?,failed=?,skipped=? WHERE id=?",
                           (time.time(), status, counts["saved"], counts["failed"], counts["skipped"], job))
