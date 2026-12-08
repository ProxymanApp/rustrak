"""Tests for rustrak_disk_guard against a copy of Rustrak's SQLite schema.

    python3 -m unittest discover -s proxyman/disk-guard
"""

from __future__ import annotations

import datetime as dt
import hashlib
import io
import sqlite3
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent))
import rustrak_disk_guard as guard  # noqa: E402

NOW = dt.datetime(2026, 12, 8, 4, 0, 0)

# The columns production has (migrations/sqlite), trimmed to what the guard reads.
SCHEMA = """
CREATE TABLE projects (id INTEGER PRIMARY KEY);
CREATE TABLE source_file (
    id TEXT PRIMARY KEY, checksum TEXT UNIQUE NOT NULL, size INTEGER NOT NULL,
    storage_path TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT (datetime('now')));
CREATE TABLE source_file_metadata (
    id TEXT PRIMARY KEY,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    debug_id TEXT NOT NULL, file_type TEXT NOT NULL,
    file_id TEXT NOT NULL REFERENCES source_file(id) ON DELETE CASCADE,
    times_used INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(project_id, debug_id, file_type));
CREATE TABLE chunk (
    checksum TEXT PRIMARY KEY, size INTEGER NOT NULL, data BLOB NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')));
CREATE TABLE assembly_jobs (id INTEGER PRIMARY KEY AUTOINCREMENT);
CREATE TABLE assembly_job_chunks (
    job_id INTEGER NOT NULL REFERENCES assembly_jobs(id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    checksum TEXT NOT NULL REFERENCES chunk(checksum) ON DELETE RESTRICT,
    PRIMARY KEY (job_id, position));
CREATE TABLE scheduled_jobs (
    key VARCHAR(64) PRIMARY KEY, settings TEXT NOT NULL DEFAULT '{}',
    next_run_at TEXT, last_started_at TEXT, last_finished_at TEXT,
    last_status VARCHAR(16), last_result TEXT, last_error TEXT);
INSERT INTO projects (id) VALUES (1), (2);
INSERT INTO scheduled_jobs (key) VALUES ('storage_cleanup');
"""


def ago(days: float) -> str:
    return guard.sql_time(NOW - dt.timedelta(days=days))


class Server:
    """A data directory laid out like Rustrak's volume, with a connection
    held open as Rustrak's would be (it keeps `-wal` and `-shm` in place)."""

    def __init__(self, root: Path):
        self.cfg = guard.Config(data_dir=root, state_dir=root / "state")
        self.cfg.store.mkdir()
        self.rustrak = sqlite3.connect(self.cfg.db, isolation_level=None)
        self.rustrak.execute("PRAGMA auto_vacuum = INCREMENTAL")
        self.rustrak.execute("PRAGMA journal_mode = WAL")
        self.rustrak.executescript(SCHEMA)

    def file(self, name: str, size: int, created: str | None = None) -> str:
        key = hashlib.sha1(name.encode()).hexdigest()
        path = self.cfg.store / key[:2] / f"{key[2:]}.map"
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"x" * size)
        self.rustrak.execute(
            "INSERT INTO source_file (id, checksum, size, storage_path, created_at) VALUES (?, ?, ?, ?, ?)",
            (name, key, size, key, created or ago(0)),
        )
        return name

    def dif(self, id, debug_id, file_type, file_id, created, used=0, project=1):
        self.rustrak.execute(
            "INSERT INTO source_file_metadata VALUES (?, ?, ?, ?, ?, ?, ?)",
            (id, project, debug_id, file_type, file_id, used, created),
        )

    def chunk(self, checksum, created, held=False):
        self.rustrak.execute(
            "INSERT INTO chunk VALUES (?, ?, ?, ?)", (checksum, 1000, b"c" * 1000, created)
        )
        if held:
            job = self.rustrak.execute("INSERT INTO assembly_jobs DEFAULT VALUES").lastrowid
            self.rustrak.execute("INSERT INTO assembly_job_chunks VALUES (?, 0, ?)", (job, checksum))

    def on_disk(self, file_id: str) -> bool:
        key = hashlib.sha1(file_id.encode()).hexdigest()
        return (self.cfg.store / key[:2] / f"{key[2:]}.map").exists()

    def ids(self, table: str, column: str = "id") -> set[str]:
        return {row[0] for row in self.rustrak.execute(f"SELECT {column} FROM {table}")}


class GuardTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.server = Server(Path(self.tmp.name))
        s = self.server
        # One upload of a fat Mach-O serves two architectures (debug IDs A, B).
        s.file("fat", 5000)
        s.dif("macho-A", "A", "macho", "fat", ago(10))
        s.dif("macho-B", "B", "macho", "fat", ago(10))
        s.file("sym-A", 300)
        s.dif("sym-A", "A", "symcache", "sym-A", ago(10), used=3)
        s.file("bundle-A", 200)
        s.dif("bundle-A", "A", "source_bundle", "bundle-A", ago(40))  # A was used: kept
        s.file("sym-B", 300)
        s.dif("sym-B", "B", "symcache", "sym-B", ago(40))  # never used: goes
        s.file("sym-C", 400)
        s.dif("sym-C", "C", "symcache", "sym-C", ago(200), used=5)  # too old: goes
        s.file("sym-D", 100)
        s.dif("sym-D", "D", "symcache", "sym-D", ago(2))  # fresh: kept
        s.file("macho-E", 100)
        s.dif("macho-E", "E", "macho", "macho-E", ago(3))  # raw but fresh: kept
        # The same file under a doomed row and a kept one stays on disk.
        s.file("shared", 700)
        s.dif("shared-old", "F", "symcache", "shared", ago(50), project=1)
        s.dif("shared-new", "F", "symcache", "shared", ago(1), project=2)
        s.dif("bad-time", "G", "symcache", "shared", "not a time", project=1)
        s.file("orphan", 900)  # no row points at it already
        s.chunk("stale", ago(5))
        s.chunk("held", ago(5), held=True)
        s.chunk("fresh", ago(0.1))

    def tearDown(self):
        self.server.rustrak.close()
        self.tmp.cleanup()

    def prune(self, **kwargs) -> dict:
        with redirect_stdout(io.StringIO()):
            return guard.prune_debug_files(self.server.cfg, NOW, **kwargs)

    def test_plan_follows_the_policy(self):
        db = guard.Db(self.server.cfg, write=False)
        try:
            doomed = guard.plan_prune(db.difs(), NOW, self.server.cfg)
        finally:
            db.close()
        self.assertEqual(
            doomed,
            {
                "macho-A": "raw Mach-O older than 7 days",
                "macho-B": "raw Mach-O older than 7 days",
                "sym-B": "unused for 30 days",
                "sym-C": "older than 180 days",
                "shared-old": "unused for 30 days",
            },
        )

    def test_prune_deletes_rows_files_and_stale_chunks(self):
        result = self.prune(dry_run=False)
        s = self.server
        self.assertEqual(
            s.ids("source_file_metadata"),
            {"sym-A", "bundle-A", "sym-D", "macho-E", "shared-new", "bad-time"},
        )
        self.assertEqual(s.ids("source_file"), {"sym-A", "bundle-A", "sym-D", "macho-E", "shared"})
        for gone in ("fat", "sym-B", "sym-C", "orphan"):
            self.assertFalse(s.on_disk(gone), gone)
        for kept in ("sym-A", "bundle-A", "sym-D", "macho-E", "shared"):
            self.assertTrue(s.on_disk(kept), kept)
        self.assertEqual(s.ids("chunk", "checksum"), {"held", "fresh"})
        self.assertEqual(result, {"rows": 5, "files": 4, "bytes": 5000 + 300 + 400 + 900, "chunks": 1})

    def test_dry_run_changes_nothing(self):
        before = (self.server.ids("source_file_metadata"), self.server.ids("source_file"))
        result = self.prune(dry_run=True)
        self.assertEqual(before, (self.server.ids("source_file_metadata"), self.server.ids("source_file")))
        self.assertTrue(self.server.on_disk("fat"))
        self.assertEqual(result, {"rows": 5, "bytes": 5000 + 300 + 400 + 900, "chunks": 1})

    def test_emergency_deletes_oldest_first_but_never_fresh_uploads(self):
        # After the nightly rules, the oldest left are bundle-A (40 days, 200 B)
        # then sym-A (10 days, 300 B). Asking for 6750 B takes bundle-A only.
        self.prune(dry_run=False, need=5000 + 300 + 400 + 900 + 150)
        self.assertNotIn("bundle-A", self.server.ids("source_file_metadata"))
        self.assertIn("sym-A", self.server.ids("source_file_metadata"))
        # Asking for everything still keeps what is younger than keep_days.
        self.prune(dry_run=False, need=10**9)
        self.assertEqual(
            self.server.ids("source_file_metadata"), {"sym-D", "macho-E", "shared-new", "bad-time"}
        )

    def test_used_file_is_re_checked_at_delete_time(self):
        # An upload re-attaching a row to an orphan between the scan and the
        # delete keeps the file, as Rustrak's own GC guarantees.
        db = guard.Db(self.server.cfg, write=True)
        try:
            original = db.write
            def write(sql, params=()):
                if sql.startswith("DELETE FROM source_file WHERE"):
                    self.server.dif("late", "H", "symcache", "orphan", ago(0))
                return original(sql, params)
            db.write = write
            with redirect_stdout(io.StringIO()):
                db.gc_files(self.server.cfg.store)
        finally:
            db.close()
        self.assertTrue(self.server.on_disk("orphan"))

    def test_each_write_is_followed_by_twice_the_time_it_held_the_lock(self):
        db = guard.Db(self.server.cfg, write=True)
        try:
            with mock.patch.object(guard.time, "monotonic", side_effect=[10.0, 11.5]), \
                 mock.patch.object(guard.time, "sleep") as sleep:
                db.write("DELETE FROM chunk WHERE checksum = 'stale'")
            sleep.assert_called_once_with(3.0)
            with mock.patch.object(guard.time, "monotonic", side_effect=[10.0, 10.001]), \
                 mock.patch.object(guard.time, "sleep") as sleep:
                db.write("DELETE FROM chunk WHERE checksum = 'nothing'")
            sleep.assert_called_once_with(guard.MIN_PAUSE)
        finally:
            db.close()

    def test_database_is_left_alone_while_rustrak_is_down(self):
        # Rustrak stopped: its last connection checkpoints and, with the
        # server's SQLite, removes -wal and -shm (some builds keep them).
        self.server.rustrak.close()
        for suffix in ("-wal", "-shm"):
            self.server.cfg.db.with_name("rustrak.db" + suffix).unlink(missing_ok=True)
        self.assertIn("Rustrak is not running", guard.db_unavailable(self.server.cfg))
        with redirect_stdout(io.StringIO()):
            self.assertEqual(guard.prune_debug_files(self.server.cfg, NOW, dry_run=False), {})
        self.assertFalse(self.server.cfg.db.with_name("rustrak.db-wal").exists())
        self.server.rustrak = sqlite3.connect(self.server.cfg.db)  # for tearDown

    def test_retention_off_until_a_window_is_set(self):
        self.assertTrue(guard.retention_is_off(self.server.cfg))
        self.server.rustrak.execute(
            "UPDATE scheduled_jobs SET settings = ? WHERE key = 'storage_cleanup'",
            ('{"defaults":{"events_days":90,"transactions_days":30,"logs_days":30}}',),
        )
        self.assertFalse(guard.retention_is_off(self.server.cfg))

    def test_config_reads_environment(self):
        cfg = guard.Config.from_env({"RAW_DAYS": "3", "WARN_PCT": "75.5", "WEBHOOK_URL": "https://x"})
        self.assertEqual((cfg.raw_days, cfg.warn_pct, cfg.webhook_url), (3, 75.5, "https://x"))
        self.assertEqual(cfg.unused_days, 30)


if __name__ == "__main__":
    unittest.main()
