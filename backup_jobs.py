"""Recoverable post-commit archiving for runner-owned monthly/weekly snapshots."""

import json
import logging
import time
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from zipfile import ZipFile

from archive_nppes_backups import (KINDS, export_zip, freeze_pair, inventory,
                                  publish, sha256, verify_cms, verify_zip, write_json)
from cleanup_nppes_backups import (build_plan, check_artifacts, delete_transaction,
                                   object_identity)
from inventory_nppes_backups import PATTERN
from promote_nppes import release_name
from teams_notifications import notify

LOG = logging.getLogger("nppes.monthly")


class BackupArchiveError(ValueError):
    """Import recovery must finish archiving before another release can start."""


def enabled(args):
    return getattr(args, "backup_mode", None) == "tables" and bool(getattr(args, "backup_share", None))


def storage_root(args, *, probe=False):
    root = Path(args.backup_share).resolve(strict=True)
    if not str(root).startswith("\\\\") or not root.is_dir():
        raise ValueError("Automatic cleanup requires an existing UNC backup share")
    if probe:
        # Only this uniquely named probe is removed; original archives are never deleted.
        with NamedTemporaryFile(dir=root, prefix=".nppes-access-", suffix=".tmp") as output:
            output.write(b"NPPES backup storage check")
            output.flush()
            output.seek(0)
            if output.read() != b"NPPES backup storage check":
                raise ValueError("Backup destination read/write check failed")
    return root


def prepare_job(args, cursor, snapshots, archive, url, label, incoming_count, import_timing=None):
    """Called inside promotion before commit; a journal failure rolls back the import."""
    incoming = release_name(url)
    if archive.name != incoming:
        raise ValueError("Original archive name differs from the imported release")
    tables, stamps = {}, set()
    for qualified in snapshots:
        name = qualified.rsplit(".", 1)[-1].strip("[]")
        match = PATTERN.fullmatch(name)
        if not match or match[2] != label or match[1] in tables:
            raise ValueError("Invalid or duplicate runner snapshot identity")
        tables[match[1]] = name
        stamps.add(match[3])
    if set(tables) != set(KINDS) or len(stamps) != 1 or label == "2026-11":
        raise ValueError("A complete non-legacy snapshot pair is required for automation")
    stamp = stamps.pop()
    root = storage_root(args)
    directory = args.work_dir / "backup-jobs" / (incoming.removesuffix(".zip") + "_" + stamp)
    directory.mkdir(parents=True, exist_ok=False)
    job = {"version": 1, "phase": "prepared", "created_utc": datetime.now(UTC).isoformat(),
           "incoming_release": incoming, "source_url": url, "incoming_count": incoming_count,
           "archive": str(archive.resolve(strict=True)), "cms_sha256": sha256(archive),
           "destination": str(root), "prior_release_label": label, "snapshot_utc": stamp,
           "tables": tables, "import_timing": dict(import_timing or {}), "timings": [],
           "object_identities": {name: object_identity(cursor, name) for name in tables.values()}}
    write_json(directory / "job.json", job)
    LOG.info("Durable backup job prepared before SQL commit: %s", incoming)
    return directory / "job.json"


def reconcile(settings, job):
    import pyodbc
    with closing(pyodbc.connect(settings, timeout=10, autocommit=True)) as connection:
        connection.timeout = 30
        with closing(connection.cursor()) as cursor:
            history = cursor.execute("SELECT RecordCount,SourceURL FROM dedup.NPPES_Import_History WHERE ReleaseName=?",
                                     job["incoming_release"]).fetchall()
            present = {kind: cursor.execute("SELECT OBJECT_ID(?)", "dedup." + name).fetchone()[0]
                       for kind, name in job["tables"].items()}
            if not history:
                if any(present.values()):
                    raise ValueError("Snapshots exist without their committed import history")
                return "rolled_back", None, []
            if len(history) != 1 or history[0][0] != job["incoming_count"] or history[0][1] != job["source_url"]:
                raise ValueError("Backup job does not match committed import history")
            if bool(present[KINDS[0]]) != bool(present[KINDS[1]]):
                raise ValueError("Only one member of the runner snapshot pair is present")
            pairs = inventory(cursor)
            legacy = [pair for pair in pairs if pair["prior_release_label"] == "2026-11"]
            if not any(present.values()):
                if job["phase"] != "cleanup_pending":
                    raise ValueError("Snapshots disappeared before a verified cleanup was recorded")
                return "already_deleted", None, legacy
            matches = [pair for pair in pairs if pair["snapshot_utc"] == job["snapshot_utc"]
                       and pair["prior_release_label"] == job["prior_release_label"]]
            if (len(matches) != 1 or matches[0]["association"] != "candidate_from_history_and_label"
                    or matches[0]["incoming_release_candidate"] != job["incoming_release"]
                    or {kind: matches[0]["tables"][kind]["name"] for kind in KINDS} != job["tables"]):
                raise ValueError("Runner snapshot pair lacks an unambiguous history association")
            for name, expected in job["object_identities"].items():
                if object_identity(cursor, name) != expected:
                    raise ValueError("A runner snapshot object was replaced")
            return "committed", matches[0], legacy


def save_phase(path, job, phase):
    job["phase"] = phase
    write_json(path, job)


def timed_step(path, job, name, operation):
    record = {"step": name, "started_utc": datetime.now(UTC).isoformat(), "passed": False}
    job.setdefault("timings", []).append(record)
    write_json(path, job)
    started = time.perf_counter()
    try:
        result = operation()
        record["passed"] = True
        return result
    finally:
        record.update(seconds=round(time.perf_counter() - started, 3), finished_utc=datetime.now(UTC).isoformat())
        write_json(path, job)
        LOG.info("Backup step %s took %.1f minutes (passed=%s)", name, record["seconds"] / 60, record["passed"])


def record_import_timing(path, timing):
    job = json.loads(path.read_text(encoding="utf-8"))
    job["import_timing"] = dict(timing)
    write_json(path, job)


def complete_job(args, path, job):
    completed = datetime.now(UTC)
    started = job.get("import_timing", {}).get("started_utc", job.get("created_utc"))
    if started:
        job["elapsed_seconds_including_recovery_waits"] = round((completed - datetime.fromisoformat(started)).total_seconds(), 3)
    notify(args.work_dir, "committed:" + job["incoming_release"], "Success",
           f"Release {job['incoming_release']} committed {job['incoming_count']:,} provider records. "
           "The database backup and original CMS ZIP are verified on shared storage; temporary backup tables were removed.")
    job["completed_utc"] = completed.isoformat()
    save_phase(path, job, "complete")
    LOG.info("Backup archived, verified, and cleaned: %s", job["incoming_release"])


def load_published(job, root):
    folder = root / (job["incoming_release"].removesuffix(".zip") + "_" + job["snapshot_utc"])
    stored = json.loads((folder / "verification.json").read_text(encoding="utf-8"))
    if any(stored[key] != job[key] for key in ("incoming_release", "snapshot_utc", "prior_release_label", "tables")):
        raise ValueError("Published receipt does not match this runner-owned job")
    if stored["destination_sha256"].get(job["incoming_release"]) != job["cms_sha256"]:
        raise ValueError("Published original CMS file differs from the pre-commit source fingerprint")
    return stored | {"folder": str(folder)}


def verify_removed(settings, job, held_before):
    import pyodbc
    with closing(pyodbc.connect(settings, timeout=10, autocommit=True)) as connection:
        connection.timeout = 30
        with closing(connection.cursor()) as cursor:
            for name in job["tables"].values():
                if cursor.execute("SELECT OBJECT_ID(?)", "dedup." + name).fetchone()[0] is not None:
                    raise ValueError("Runner-owned snapshot still exists after cleanup")
            for name, expected in held_before.items():
                if object_identity(cursor, name) != expected:
                    raise ValueError("A protected legacy object changed")


def run_job(args, settings, path):
    import pyodbc
    job = json.loads(path.read_text(encoding="utf-8"))
    root = storage_root(args)
    if Path(job["destination"]).resolve(strict=True) != root:
        raise ValueError("Pending job points to a different backup destination")
    state, pair, legacy = reconcile(settings, job)
    if state == "rolled_back":
        save_phase(path, job, "rolled_back")
        LOG.info("Discarded uncommitted backup job after SQL rollback: %s", job["incoming_release"])
        return
    folder = root / (job["incoming_release"].removesuffix(".zip") + "_" + job["snapshot_utc"])
    if folder.exists():
        receipt = load_published(job, root)
    else:
        if state == "already_deleted":
            raise ValueError("Cleanup recovery requires the verified shared folder")
        archive = Path(job["archive"])
        cms = timed_step(path, job, "cms_integrity", lambda: verify_cms(archive))
        if cms["sha256"] != job["cms_sha256"]:
            raise ValueError("Original CMS archive changed after the import committed")
        save_phase(path, job, "archiving")
        with TemporaryDirectory(prefix="export-", dir=path.parent) as temporary:
            local_zip = Path(temporary) / "prior-database-backup.zip"
            with closing(pyodbc.connect(settings, timeout=10, autocommit=False)) as connection:
                connection.timeout = 300
                try:
                    with closing(connection.cursor()) as cursor:
                        counts = freeze_pair(cursor, pair)
                        for name, expected in job["object_identities"].items():
                            if object_identity(cursor, name) != expected:
                                raise ValueError("Snapshot identity changed before export")
                        manifest = timed_step(path, job, "export", lambda: export_zip(cursor, pair, counts, cms, local_zip))
                        checks = timed_step(path, job, "field_comparison", lambda: verify_zip(cursor, local_zip, manifest, Path(temporary) / "compare.sqlite3"))
                finally:
                    connection.rollback()
            receipt = timed_step(path, job, "shared_transfer", lambda: publish(local_zip, archive, cms, root, folder.name, manifest, checks))
    # Construct an exact one-pair cleanup plan; no wildcard discovery authorizes deletion.
    if pair is None:
        with ZipFile(folder / "prior-database-backup.zip") as archive:
            manifest = json.loads(archive.read("manifest.json"))
        pair = {"snapshot_utc": job["snapshot_utc"], "prior_release_label": job["prior_release_label"],
                "association": "candidate_from_history_and_label", "incoming_release_candidate": job["incoming_release"],
                "incoming_imported_utc": manifest["incoming_imported_utc"],
                "tables": {kind: {"name": job["tables"][kind]} for kind in KINDS}}
    report = {"complete": True, "selected_pairs": [pair], "published": [receipt], "excluded_pairs": legacy}
    entries, held = build_plan(report, 1, require_legacy_pair=False)
    entry = entries[0]
    entry["manifest"] = timed_step(path, job, "shared_checksum_recheck", lambda: check_artifacts(entry, root))
    entry["expected_identities"] = job["object_identities"]
    write_json(path.parent / "export-report.json", report)
    save_phase(path, job, "cleanup_pending")
    held_before = {}
    if state != "already_deleted":
        with closing(pyodbc.connect(settings, timeout=10, autocommit=False)) as connection:
            connection.timeout = 300
            _, held_before = timed_step(path, job, "table_cleanup", lambda: delete_transaction(connection, entries, held, True))
    verify_removed(settings, job, held_before)
    write_json(folder / "database-cleanup.json", {
        "deleted_utc": datetime.now(UTC).isoformat(), "tables": job["tables"],
        "database_commit_confirmed": True, "fresh_connection_verified_absent": True,
        "runner_job": path.parent.name})
    complete_job(args, path, job)


def check_no_unmanaged(settings):
    import pyodbc
    with closing(pyodbc.connect(settings, timeout=10, autocommit=True)) as connection:
        connection.timeout = 30
        with closing(connection.cursor()) as cursor:
            names = cursor.execute("""SELECT t.name FROM sys.tables t JOIN sys.schemas s ON s.schema_id=t.schema_id
                WHERE s.name='dedup' AND (t.name LIKE 'NPPES[_]Reference[_]Backup[_]%'
                     OR t.name LIKE 'NPPES[_]Provider[_]Details[_]Backup[_]%')""").fetchall()
            if names:
                LOG.error("Found %d unmanaged backup tables; review them before another import.", len(names))
                raise ValueError("An unmanaged backup requires review before further imports")


def drain_backup_jobs(args, settings):
    paths = sorted((args.work_dir / "backup-jobs").glob("*/job.json"))
    try:
        pending = [path for path in paths if json.loads(path.read_text(encoding="utf-8"))["phase"] not in ("complete", "rolled_back")]
        if not enabled(args):
            if pending:
                raise ValueError("Pending backups require table mode and the configured backup share")
            return
        storage_root(args, probe=True)
        for path in pending:
            LOG.info("Completing pending backup before another import: %s", path.parent.name)
            run_job(args, settings, path)
        check_no_unmanaged(settings)
    except Exception as error:
        LOG.error("Backup archive/cleanup pending (%s); further imports blocked", type(error).__name__)
        raise BackupArchiveError("Backup archive/cleanup must finish before another import. "
                                 "A release may already be committed; do not reload it. "
                                 "Restore share access and rerun the task to finish its saved backup job.") from None
