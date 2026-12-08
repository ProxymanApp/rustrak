#!/usr/bin/env python3
"""Keeps the disk of Proxyman's Rustrak server (sentry.proxyman.com) from filling up.

Rustrak keeps everything in one SQLite file and one directory of debug files.
When the 58 GB disk filled on 2026-12-08, every write failed with "database
or disk is full", so sign-in and crash ingestion both answered 500
`DatabaseError`. PROXYMAN.md, "Disk guard", has the background.

Rustrak deletes events, transactions with their spans, and logs itself, once
Settings -> Storage has retention windows. It never deletes debug files
(dSYMs, their SymCaches, ProGuard mappings, source bundles, source maps),
which grew about 1 GB a day. This script prunes those, the way Rustrak's own
`POST /api/storage/source-maps/gc` removes files, and keeps the server up when
the disk gets tight.

`rustrak-disk-guard.timer` runs `check` every 5 minutes:

1. Nightly, from PRUNE_HOUR UTC (after Rustrak's own 03:00 retention run),
   or at once when the disk passes PRUNE_PCT, it prunes:
   - raw Mach-O copies older than RAW_DAYS. Nothing reads them: events are
     symbolicated with the SymCache built at upload.
   - debug files older than UNUSED_DAYS whose debug ID never symbolicated
     anything (CI and beta builds nobody runs)
   - every debug file older than MAX_DAYS
   - upload chunks no assembly holds, older than CHUNK_DAYS
   - then the files no row points at any more
   - and journald, apt's cache and dangling Docker images.
   The database pages it frees are reused by new rows, and Rustrak's own
   nightly retention run hands the rest back to the disk.
2. At EMERGENCY_PCT, after that, it deletes the oldest debug files, used or
   not, until the disk is back under TARGET_PCT. Files uploaded in the last
   KEEP_DAYS are never touched.
3. At WARN_PCT, and on any emergency or restart, it alerts: always to the
   journal, and to WEBHOOK_URL (Slack-compatible) when one is set.
4. After HEALTH_FAILURES failed /health checks in a row it restarts the
   container, at most once every 30 minutes.

Every setting is an environment variable named like the Config field,
upper-cased (/etc/default/rustrak-disk-guard).

    rustrak-disk-guard check              what the timer runs
    rustrak-disk-guard prune [--dry-run]  the nightly prune, now
    rustrak-disk-guard status             disk, debug files, retention
"""

from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.request
from collections import Counter, defaultdict
from dataclasses import dataclass, fields
from pathlib import Path

GB = 1_000_000_000
MACHO = "macho"
# `SourceMapStore` keys: a SHA-1, stored at `{key[0..2]}/{key[2..]}.map`.
STORE_KEY = re.compile(r"^[0-9a-fA-F]{40}$")
# Rows per write transaction.
BATCH = 200
# Rustrak's writers give up after 5 s of waiting for the write lock
# (`busy_timeout`), and SQLite does not queue them: a writer that sleeps
# between retries loses the lock to one that comes straight back. So after
# each write the guard stays away twice as long as it held the lock. On
# 2026-12-08 a 50 ms pause between chunk deletes of over a second each failed
# six envelopes with "database is locked".
MIN_PAUSE = 0.05
PAUSE_FACTOR = 2.0
RESTART_COOLDOWN = dt.timedelta(minutes=30)


@dataclass
class Config:
    data_dir: Path = Path("/var/lib/docker/volumes/rustrak_rustrak_data/_data")
    container: str = "rustrak"
    health_url: str = "http://127.0.0.1:8080/health"
    state_dir: Path = Path("/var/lib/rustrak-disk-guard")
    webhook_url: str = ""
    raw_days: int = 7
    unused_days: int = 30
    max_days: int = 180
    chunk_days: int = 2
    keep_days: int = 3
    warn_pct: float = 80.0
    prune_pct: float = 85.0
    emergency_pct: float = 90.0
    target_pct: float = 80.0
    prune_hour: int = 4
    health_failures: int = 3

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> Config:
        env = os.environ if env is None else env
        cfg = cls()
        for f in fields(cls):
            raw = env.get(f.name.upper())
            if raw:
                setattr(cfg, f.name, type(getattr(cfg, f.name))(raw))
        return cfg

    @property
    def db(self) -> Path:
        return self.data_dir / "rustrak.db"

    @property
    def store(self) -> Path:
        return self.data_dir / "sourcemaps"


def log(message: str) -> None:
    print(message, flush=True)


def utcnow() -> dt.datetime:
    """Naive UTC, like SQLite's `datetime('now')`."""
    return dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)


def parse_time(value: object) -> dt.datetime | None:
    """`2026-11-03 13:07:23` or RFC 3339; None when it is neither."""
    if not isinstance(value, str):
        return None
    try:
        return dt.datetime.strptime(value[:19].replace("T", " "), "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def sql_time(moment: dt.datetime) -> str:
    return moment.strftime("%Y-%m-%d %H:%M:%S")


def gb(size: int) -> str:
    return f"{size / GB:.2f} GB"


# --- Planning: pure functions over the metadata rows ------------------------


@dataclass(frozen=True)
class Dif:
    """One `source_file_metadata` row: a debug file of one debug ID."""

    id: str
    project_id: int
    debug_id: str
    file_type: str
    file_id: str
    times_used: int
    created: dt.datetime | None


def plan_prune(difs: list[Dif], now: dt.datetime, cfg: Config) -> dict[str, str]:
    """The rows the nightly prune deletes, each with its reason.

    "Used" belongs to the debug ID, not the row: a debug ID whose SymCache
    symbolicated a crash keeps its source bundle too, and a JavaScript source
    map that was used keeps its minified source. A row whose time cannot be
    read is kept.
    """
    used = {(d.project_id, d.debug_id) for d in difs if d.times_used > 0}
    doomed: dict[str, str] = {}
    for d in difs:
        if d.created is None:
            continue
        age = now - d.created
        if age > dt.timedelta(days=cfg.max_days):
            doomed[d.id] = f"older than {cfg.max_days} days"
        elif d.file_type == MACHO and age > dt.timedelta(days=cfg.raw_days):
            doomed[d.id] = f"raw Mach-O older than {cfg.raw_days} days"
        elif age > dt.timedelta(days=cfg.unused_days) and (d.project_id, d.debug_id) not in used:
            doomed[d.id] = f"unused for {cfg.unused_days} days"
    return doomed


def freed_bytes(difs: list[Dif], sizes: dict[str, int], doomed: set[str]) -> int:
    """Bytes of the files no row would reference once `doomed` is gone,
    files no row references today included."""
    kept = {d.file_id for d in difs if d.id not in doomed}
    return sum(size for file_id, size in sizes.items() if file_id not in kept)


def plan_emergency(
    difs: list[Dif],
    sizes: dict[str, int],
    doomed: set[str],
    now: dt.datetime,
    cfg: Config,
    need: int,
) -> list[str]:
    """More rows, oldest first, until their files add up to `need` bytes.

    A file is freed with the last row that references it (one upload of a
    fat Mach-O serves every architecture's debug ID). Rows uploaded in the
    last `keep_days` are never picked, so current builds still symbolicate.
    """
    refs = Counter(d.file_id for d in difs if d.id not in doomed)
    youngest = now - dt.timedelta(days=cfg.keep_days)
    candidates = sorted(
        (d for d in difs if d.id not in doomed and d.created and d.created < youngest),
        key=lambda d: d.created,
    )
    picked: list[str] = []
    freed = 0
    for d in candidates:
        if freed >= need:
            break
        picked.append(d.id)
        refs[d.file_id] -= 1
        if refs[d.file_id] == 0:
            freed += sizes.get(d.file_id, 0)
    return picked


# --- The database -----------------------------------------------------------


def db_unavailable(cfg: Config) -> str | None:
    """Why the database must not be opened now, or None.

    The script runs as root and Rustrak as uid 65532. Opening a WAL database
    whose `-wal` and `-shm` files do not exist would create them owned by
    root, and Rustrak could then not open its own database. They exist while
    Rustrak runs, so without them the database is left alone.
    """
    if not cfg.db.exists():
        return f"{cfg.db} does not exist"
    for suffix in ("-wal", "-shm"):
        if not cfg.db.with_name(cfg.db.name + suffix).exists():
            return f"no {cfg.db.name}{suffix}: Rustrak is not running"
    return None


def give_back_sidecars(cfg: Config) -> None:
    """Hands any `-wal`/`-shm`/`-journal` file root created back to the
    database's owner, in case Rustrak stopped while the script held it."""
    try:
        owner = cfg.db.stat()
    except FileNotFoundError:
        return
    for suffix in ("-wal", "-shm", "-journal"):
        path = cfg.db.with_name(cfg.db.name + suffix)
        try:
            st = path.stat()
            if (st.st_uid, st.st_gid) != (owner.st_uid, owner.st_gid):
                os.chown(path, owner.st_uid, owner.st_gid)
                log(f"gave {path.name} back to uid {owner.st_uid}")
        except FileNotFoundError:
            pass
        except PermissionError:
            log(f"warning: {path.name} is not owned by uid {owner.st_uid} and cannot be changed")


class Db:
    def __init__(self, cfg: Config, write: bool):
        mode = "rw" if write else "ro"
        self.conn = sqlite3.connect(
            f"file:{cfg.db}?mode={mode}", uri=True, timeout=30, isolation_level=None
        )
        # As Rustrak's connections have it, so cascades behave the same.
        self.conn.execute("PRAGMA foreign_keys = ON")

    def close(self) -> None:
        self.conn.close()

    def write(self, sql: str, params: tuple | list = ()) -> list[tuple]:
        """One statement in a transaction of its own, holding the write lock
        from BEGIN (as Rustrak's `db::begin_write` does), then a pause that
        lets Rustrak's waiting writers in (`MIN_PAUSE`)."""
        started = time.monotonic()
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            rows = self.conn.execute(sql, params).fetchall()
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        finally:
            held = time.monotonic() - started
            time.sleep(max(MIN_PAUSE, PAUSE_FACTOR * held))
        return rows

    def difs(self) -> list[Dif]:
        rows = self.conn.execute(
            "SELECT id, project_id, debug_id, file_type, file_id, times_used, created_at "
            "FROM source_file_metadata"
        )
        return [Dif(*row[:6], parse_time(row[6])) for row in rows]

    def file_sizes(self) -> dict[str, int]:
        return dict(self.conn.execute("SELECT id, size FROM source_file"))

    def retention(self) -> dict:
        row = self.conn.execute(
            "SELECT settings FROM scheduled_jobs WHERE key = 'storage_cleanup'"
        ).fetchone()
        try:
            return json.loads(row[0]) if row else {}
        except (TypeError, ValueError):
            return {}

    def delete_difs(self, ids: list[str]) -> None:
        for start in range(0, len(ids), BATCH):
            batch = ids[start : start + BATCH]
            marks = ",".join("?" * len(batch))
            self.write(f"DELETE FROM source_file_metadata WHERE id IN ({marks})", batch)

    def gc_files(self, store: Path) -> tuple[int, int]:
        """Rustrak's `StorageService::gc_source_maps`: each unreferenced row
        is deleted only if it is still unreferenced, and its file only after."""
        orphans = [
            row[0]
            for row in self.conn.execute(
                "SELECT checksum FROM source_file sf WHERE NOT EXISTS "
                "(SELECT 1 FROM source_file_metadata m WHERE m.file_id = sf.id)"
            )
        ]
        files = freed = 0
        for checksum in orphans:
            deleted = self.write(
                "DELETE FROM source_file WHERE checksum = ? AND NOT EXISTS "
                "(SELECT 1 FROM source_file_metadata m WHERE m.file_id = source_file.id) "
                "RETURNING storage_path, size",
                (checksum,),
            )
            if not deleted:
                continue  # an upload took it back
            key, size = deleted[0]
            files += 1
            freed += size
            if not STORE_KEY.match(key or ""):
                log(f"warning: source_file {checksum} has an unexpected storage path {key!r}")
                continue
            try:
                (store / key[:2] / f"{key[2:]}.map").unlink()
            except FileNotFoundError:
                pass
            except OSError as e:
                log(f"warning: could not delete stored file {key}: {e}")
        return files, freed

    def stale_chunks(self, before: dt.datetime) -> list[tuple[str, int]]:
        return list(
            self.conn.execute(
                "SELECT checksum, size FROM chunk c WHERE created_at < ? AND NOT EXISTS "
                "(SELECT 1 FROM assembly_job_chunks h WHERE h.checksum = c.checksum)",
                (sql_time(before),),
            )
        )

    def delete_chunks(self, checksums: list[str]) -> int:
        """One statement each, as `delete_unheld_chunks` does: freeing a 10 MB
        chunk can take over a second on this disk."""
        deleted = 0
        for checksum in checksums:
            deleted += len(
                self.write(
                    "DELETE FROM chunk WHERE checksum = ? AND NOT EXISTS "
                    "(SELECT 1 FROM assembly_job_chunks h WHERE h.checksum = chunk.checksum) "
                    "RETURNING checksum",
                    (checksum,),
                )
            )
        return deleted


# --- Pruning ----------------------------------------------------------------


def prune_debug_files(
    cfg: Config, now: dt.datetime, dry_run: bool, need: int = 0
) -> dict[str, int]:
    """The nightly prune of debug files and chunks; with `need`, the
    emergency's oldest-first deletions on top. Returns what it did."""
    reason = db_unavailable(cfg)
    if reason:
        log(f"debug files: skipped, {reason}")
        return {}
    db = Db(cfg, write=not dry_run)
    try:
        difs = db.difs()
        sizes = db.file_sizes()
        doomed = plan_prune(difs, now, cfg)
        expected = freed_bytes(difs, sizes, set(doomed))
        for why, count in sorted(Counter(doomed.values()).items()):
            log(f"debug files: {count} {why}")
        extra: list[str] = []
        if need > expected:
            extra = plan_emergency(difs, sizes, set(doomed), now, cfg, need - expected)
            log(f"emergency: {len(extra)} more debug files, oldest first, for {gb(need)}")
        ids = list(doomed) + extra
        expected = freed_bytes(difs, sizes, set(ids))
        chunks = db.stale_chunks(now - dt.timedelta(days=cfg.chunk_days))
        chunk_bytes = sum(size for _, size in chunks)
        verb = "would free" if dry_run else "freeing"
        log(
            f"debug files: {verb} {gb(expected)} ({len(ids)} rows); "
            f"stale upload chunks: {len(chunks)}, {gb(chunk_bytes)}"
        )
        if dry_run:
            return {"rows": len(ids), "bytes": expected, "chunks": len(chunks)}

        db.delete_difs(ids)
        files, freed = db.gc_files(cfg.store)
        chunk_count = db.delete_chunks([c for c, _ in chunks])
        log(
            f"debug files: deleted {len(ids)} rows and {files} files ({gb(freed)}); "
            f"{chunk_count} stale upload chunks"
        )
        return {"rows": len(ids), "files": files, "bytes": freed, "chunks": chunk_count}
    finally:
        db.close()
        give_back_sidecars(cfg)


def run(cmd: list[str], timeout: int = 600) -> bool:
    try:
        done = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        log(f"{' '.join(cmd)}: {e}")
        return False
    if done.returncode != 0:
        log(f"{' '.join(cmd)} exited {done.returncode}: {done.stderr.strip()[-300:]}")
    return done.returncode == 0


def housekeeping(dry_run: bool) -> None:
    for cmd in (
        ["journalctl", "--vacuum-size=200M"],
        ["apt-get", "clean"],
        # Dangling layers only: tagged images, the rollback one included, stay.
        ["docker", "image", "prune", "-f"],
    ):
        if dry_run:
            log(f"would run: {' '.join(cmd)}")
        else:
            run(cmd)


# --- Disk, health, alerts ---------------------------------------------------


def disk(cfg: Config) -> tuple[float, int, int]:
    """Percent used, bytes used, bytes total of the disk holding the data."""
    usage = shutil.disk_usage(cfg.data_dir)
    return usage.used * 100 / usage.total, usage.used, usage.total


class State:
    def __init__(self, cfg: Config):
        self.path = cfg.state_dir / "state.json"
        try:
            self.data = json.loads(self.path.read_text())
        except (FileNotFoundError, ValueError):
            self.data = {}

    def save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2))
        tmp.replace(self.path)


def alert(cfg: Config, state: State, key: str, message: str, every: dt.timedelta) -> None:
    """Logs `message`; sends it to the webhook at most once per `every` per key."""
    log(message)
    if not cfg.webhook_url:
        return
    sent = state.data.setdefault("alerts", {})
    last = parse_time(sent.get(key))
    now = utcnow()
    if last and now - last < every:
        return
    body = json.dumps({"text": f"[{socket.gethostname()} rustrak-disk-guard] {message}"})
    request = urllib.request.Request(
        cfg.webhook_url, data=body.encode(), headers={"Content-Type": "application/json"}
    )
    try:
        urllib.request.urlopen(request, timeout=10).close()
        sent[key] = sql_time(now)
    except OSError as e:
        log(f"webhook failed: {e}")


def healthy(cfg: Config) -> bool:
    try:
        with urllib.request.urlopen(cfg.health_url, timeout=10) as response:
            return response.status == 200
    except OSError:
        return False


def watch_health(cfg: Config, state: State, now: dt.datetime) -> None:
    if healthy(cfg):
        if state.data.get("health_failures"):
            log("health: back to ok")
        state.data["health_failures"] = 0
        return
    failures = state.data.get("health_failures", 0) + 1
    state.data["health_failures"] = failures
    log(f"health: {cfg.health_url} failed, {failures} in a row")
    if failures < cfg.health_failures:
        return
    last = parse_time(state.data.get("last_restart"))
    if last and now - last < RESTART_COOLDOWN:
        alert(cfg, state, "unhealthy", "Rustrak is still unhealthy after a restart", dt.timedelta(hours=1))
        return
    restarted = run(["docker", "restart", cfg.container], timeout=180)
    state.data["last_restart"] = sql_time(now)
    state.data["health_failures"] = 0
    alert(
        cfg,
        state,
        "restart",
        f"Rustrak failed /health {failures} times in a row; restart {'done' if restarted else 'FAILED'}",
        dt.timedelta(minutes=0),
    )


def retention_is_off(cfg: Config) -> bool:
    if db_unavailable(cfg):
        return False
    db = Db(cfg, write=False)
    try:
        windows = db.retention().get("defaults") or {}
    finally:
        db.close()
        give_back_sidecars(cfg)
    return not any(windows.get(k) for k in ("events_days", "transactions_days", "logs_days"))


# --- Commands ---------------------------------------------------------------


def cmd_check(cfg: Config) -> None:
    state = State(cfg)
    now = utcnow()
    pct, used, total = disk(cfg)
    today = now.date().isoformat()
    nightly = now.hour >= cfg.prune_hour and state.data.get("last_prune") != today

    if nightly or pct >= cfg.prune_pct:
        log(f"disk {pct:.1f}% used: {'nightly prune' if nightly else 'pruning early'}")
        housekeeping(dry_run=False)
        prune_debug_files(cfg, now, dry_run=False)
        state.data["last_prune"] = today
        pct, used, total = disk(cfg)
        if nightly and retention_is_off(cfg):
            alert(
                cfg,
                state,
                "retention",
                "Rustrak keeps events, traces and logs forever: set retention in Settings -> Storage",
                dt.timedelta(days=1),
            )

    if pct >= cfg.emergency_pct:
        need = int(used - total * cfg.target_pct / 100)
        alert(
            cfg,
            state,
            "emergency",
            f"Disk {pct:.1f}% full: deleting the oldest debug files to get back to {cfg.target_pct:g}%",
            dt.timedelta(hours=1),
        )
        prune_debug_files(cfg, now, dry_run=False, need=need)
        pct, used, total = disk(cfg)
        if pct >= cfg.emergency_pct:
            alert(
                cfg,
                state,
                "critical",
                f"Disk still {pct:.1f}% full after deleting debug files: the database or "
                f"something outside Rustrak is filling it",
                dt.timedelta(hours=1),
            )
    elif pct >= cfg.warn_pct:
        alert(cfg, state, "warn", f"Disk {pct:.1f}% full", dt.timedelta(hours=6))

    watch_health(cfg, state, now)
    state.save()


def cmd_prune(cfg: Config, dry_run: bool) -> None:
    pct, _, _ = disk(cfg)
    log(f"disk {pct:.1f}% used{' (dry run: nothing is deleted)' if dry_run else ''}")
    housekeeping(dry_run)
    prune_debug_files(cfg, utcnow(), dry_run)
    if not dry_run:
        state = State(cfg)
        state.data["last_prune"] = utcnow().date().isoformat()
        state.save()
        log(f"disk {disk(cfg)[0]:.1f}% used")


def cmd_status(cfg: Config) -> None:
    pct, used, total = disk(cfg)
    log(f"disk: {pct:.1f}% used ({gb(used)} of {gb(total)})")
    if cfg.db.exists():
        log(f"database: {gb(cfg.db.stat().st_size)}")
    reason = db_unavailable(cfg)
    if reason:
        log(f"debug files: {reason}")
    else:
        db = Db(cfg, write=False)
        try:
            difs, sizes = db.difs(), db.file_sizes()
            by_type: dict[str, set[str]] = defaultdict(set)
            for d in difs:
                by_type[d.file_type].add(d.file_id)
            log(f"debug files: {gb(sum(sizes.values()))} in {len(sizes)} files")
            for file_type, ids in sorted(by_type.items(), key=lambda kv: -sum(sizes.get(i, 0) for i in kv[1])):
                log(f"  {file_type:<16} {gb(sum(sizes.get(i, 0) for i in ids)):>10}  {len(ids)} files")
            doomed = plan_prune(difs, utcnow(), cfg)
            log(f"next prune would free {gb(freed_bytes(difs, sizes, set(doomed)))}")
            windows = db.retention().get("defaults") or {}
            log(f"Rustrak retention: {json.dumps(windows) if windows else 'off (everything kept forever)'}")
        finally:
            db.close()
            give_back_sidecars(cfg)
    log(f"state: {json.dumps(State(cfg).data)}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check", help="what the timer runs every 5 minutes")
    prune = commands.add_parser("prune", help="the nightly prune, now")
    prune.add_argument("--dry-run", action="store_true", help="report, delete nothing")
    commands.add_parser("status", help="disk, debug files and retention")
    args = parser.parse_args(argv)

    cfg = Config.from_env()
    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    with open(cfg.state_dir / "lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log("another run is in progress")
            return 0
        if args.command == "check":
            cmd_check(cfg)
        elif args.command == "prune":
            cmd_prune(cfg, args.dry_run)
        else:
            cmd_status(cfg)
    return 0


if __name__ == "__main__":
    sys.exit(main())
