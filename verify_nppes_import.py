"""Read-only, full-file verification of a committed monthly provider import."""

import argparse
import json
import os
import re
import sqlite3
import sys
import zlib
from collections import Counter
from contextlib import closing
from datetime import date, datetime, timedelta
from itertools import islice
from pathlib import Path
from tempfile import TemporaryDirectory

from inspect_nppes import DATE_COLUMNS, DETAIL_FIELDS, REFERENCE_FIELDS, open_provider_csv
from migrate_provider_columns import validate_provider_columns
from promote_nppes import DETAIL_TARGET, HISTORY_TABLE, REFERENCE_TARGET, release_name
from test_database import connection_string
from weekly_nppes import monthly_through, weekly_range


def deactivated(record):
    end, restart = record["DeactivationDate"], record["ReactivationDate"]
    return end is not None and (restart is None or restart <= end)


def expected_details(source, previous):
    """Independent verification rules; do not call the importer's SQL generator."""
    if previous is None or not deactivated(source):
        return dict(source)
    expected = dict(previous)
    expected["DeactivationDate"] = source["DeactivationDate"]
    expected["DeactivationReason"] = (
        source["DeactivationReason"] if source["DeactivationReason"] is not None
        else previous["DeactivationReason"]
    )
    return expected


def normalize(name, value):
    if name in DATE_COLUMNS and isinstance(value, datetime):
        return value.date()
    return value


def fetch_records(cursor, table, fields, npis):
    columns = ", ".join(f"[{name}]" for name in fields)
    # NPI columns are char(10) under a SQL collation. Unicode ODBC parameters
    # otherwise cause column conversion and a full scan for every batch.
    params = ",".join("CAST(? AS char(10))" for _ in npis)
    rows = cursor.execute(f"SELECT {columns} FROM {table} WHERE NPI IN ({params})", *npis).fetchall()
    result = {}
    for row in rows:
        record = {name: normalize(name, value) for name, value in zip(fields, row)}
        if record["NPI"] in result:
            raise ValueError("Duplicate NPI in a database table.")
        result[record["NPI"]] = record
    return result


def cache_backups(cursor, cache, details_table, reference_table):
    """Scan each unindexed snapshot once; keep compressed data only on local disk."""
    cache.execute("CREATE TABLE details (npi TEXT PRIMARY KEY, payload BLOB) WITHOUT ROWID")
    cache.execute("CREATE TABLE reference (npi TEXT PRIMARY KEY, entity INTEGER, deactivation TEXT) WITHOUT ROWID")
    columns = ", ".join(f"[{name}]" for name in DETAIL_FIELDS)
    cursor.execute(f"SELECT {columns} FROM {details_table}")
    loaded = 0
    while rows := cursor.fetchmany(1000):
        values = []
        for row in rows:
            values.append((row[0], zlib.compress(json.dumps(
                [value.isoformat() if isinstance(value, (date, datetime)) else value for value in row],
                ensure_ascii=True, separators=(",", ":"),
            ).encode("utf-8"))))
        cache.executemany("INSERT INTO details VALUES (?, ?)", values)
        loaded += len(rows)
        if loaded % 100_000 < len(rows):
            print(f"Cached {loaded:,} backup detail rows locally", flush=True)
    cursor.execute(f"SELECT NPI, EntityType, DeactivationDate FROM {reference_table}")
    while rows := cursor.fetchmany(1000):
        cache.executemany("INSERT INTO reference VALUES (?, ?, ?)", (
            (row[0], row[1], row[2].isoformat() if row[2] is not None else None) for row in rows
        ))
    cache.commit()


def cached_records(cache, npis):
    params = ",".join("?" for _ in npis)
    details, reference = {}, {}
    for npi, payload in cache.execute(f"SELECT npi, payload FROM details WHERE npi IN ({params})", npis):
        record = dict(zip(DETAIL_FIELDS, json.loads(zlib.decompress(payload))))
        for name in DATE_COLUMNS:
            if record[name] is not None:
                record[name] = datetime.fromisoformat(record[name]).date()
        details[npi] = record
    for npi, entity, end in cache.execute(f"SELECT * FROM reference WHERE npi IN ({params})", npis):
        reference[npi] = {"NPI": npi, "EntityType": entity,
                          "DeactivationDate": datetime.fromisoformat(end).date() if end else None}
    return details, reference


def revalidate_cache(cursor, cache, details_table, reference_table):
    """After an interruption, compare cached snapshot values with the locked tables."""
    columns = ", ".join(f"[{name}]" for name in DETAIL_FIELDS)
    cursor.execute(f"SELECT {columns} FROM {details_table}")
    checked = 0
    while rows := cursor.fetchmany(500):
        npis = [row[0] for row in rows]
        placeholders = ",".join("?" for _ in npis)
        saved = dict(cache.execute(f"SELECT npi, payload FROM details WHERE npi IN ({placeholders})", npis))
        for row in rows:
            actual = json.dumps(
                [value.isoformat() if isinstance(value, (date, datetime)) else value for value in row],
                ensure_ascii=True, separators=(",", ":"),
            ).encode("utf-8")
            if row[0] not in saved or zlib.decompress(saved[row[0]]) != actual:
                raise ValueError("Backup details differ from the preserved cache; start a fresh verification.")
        checked += len(rows)
        if checked % 100_000 < len(rows):
            print(f"Revalidated {checked:,} cached backup detail rows", flush=True)
    cursor.execute(f"SELECT NPI, EntityType, DeactivationDate FROM {reference_table}")
    checked = 0
    while rows := cursor.fetchmany(500):
        npis = [row[0] for row in rows]
        placeholders = ",".join("?" for _ in npis)
        saved = {row[0]: tuple(row[1:]) for row in cache.execute(
            f"SELECT * FROM reference WHERE npi IN ({placeholders})", npis
        )}
        for row in rows:
            actual = (row[1], row[2].isoformat() if row[2] is not None else None)
            if saved.get(row[0]) != actual:
                raise ValueError("Backup reference differs from the preserved cache; start a fresh verification.")
        checked += len(rows)
        if checked % 1_000_000 < len(rows):
            print(f"Revalidated {checked:,} cached backup reference rows", flush=True)


def compare_batch(records, current, previous, reference, previous_reference, counts, differences):
    for source in records:
        npi = source["NPI"]
        old, actual, ref = previous.get(npi), current.get(npi), reference.get(npi)
        counts["source_records"] += 1
        counts["existing" if old is not None else "new"] += 1
        if deactivated(source):
            counts["existing_deactivated" if old is not None else "new_deactivated"] += 1
            if old is not None and not deactivated(old):
                counts["newly_deactivated"] += 1
        else:
            counts["active"] += 1
            if old is not None and deactivated(old):
                counts["reactivated"] += 1
        if actual is None:
            differences["missing_details"] += 1
        else:
            expected = expected_details(source, old)
            for name in DETAIL_FIELDS:
                if actual[name] != expected[name]:
                    differences["details." + name] += 1
        if ref is None:
            differences["missing_reference"] += 1
        else:
            for name in REFERENCE_FIELDS:
                expected = source[name]
                prior = previous_reference.get(npi)
                if name == "EntityType" and prior is not None and source["DeactivationDate"] is not None:
                    expected = source[name] if source[name] is not None else prior[name]
                if ref[name] != expected:
                    differences["reference." + name] += 1


def backup_tables(suffix):
    # Accept identifiers only in the format generated by the backup writer.
    if not re.fullmatch(r"[A-Za-z0-9_-]+_\d{8}T\d{12}Z", suffix):
        raise ValueError("Invalid backup suffix; use the common label and UTC timestamp from the backup pair.")
    return tuple(f"[dedup].[NPPES_{kind}_Backup_{suffix}]" for kind in ("Reference", "Provider_Details"))


def verify(connection, archive, suffix, batch_size=500, lock_tables=False, backup_cache=None):
    backup_reference, backup_details = backup_tables(suffix)
    report = {"archive": archive.name, "checked_source_fields": len(DETAIL_FIELDS)}
    counts, differences = Counter(), Counter()
    try:
        with closing(connection.cursor()) as cursor:
            # A consistent database image is essential for a multi-hour comparison.
            enabled = cursor.execute(
                "SELECT snapshot_isolation_state FROM sys.databases WHERE name = DB_NAME()"
            ).fetchone()[0]
            if enabled != 1 and not lock_tables:
                raise ValueError("Snapshot isolation is not enabled in Dev. No data was changed. "
                                 "Arrange a maintenance window and use --lock-tables, or ask the DBA "
                                 "for a snapshot-capable verification environment.")
            connection.rollback()  # End the catalog-read transaction before switching isolation.
            if lock_tables:
                cursor.execute("SET LOCK_TIMEOUT 30000; SET TRANSACTION ISOLATION LEVEL SERIALIZABLE")
                for table in (HISTORY_TABLE, REFERENCE_TARGET, DETAIL_TARGET, backup_reference, backup_details):
                    cursor.execute(f"SELECT TOP (1) NPI FROM {table} WITH (TABLOCK, HOLDLOCK)"
                                   if table != HISTORY_TABLE else
                                   f"SELECT TOP (1) ReleaseName FROM {table} WITH (TABLOCK, HOLDLOCK)").fetchall()
                print("Shared table locks acquired; imports are blocked until verification ends.", flush=True)
            else:
                cursor.execute("SET TRANSACTION ISOLATION LEVEL SNAPSHOT")
            report["consistency"] = "shared table locks" if lock_tables else "snapshot isolation"
            rows = cursor.execute(
                f"SELECT ReleaseName, RecordCount, SourceURL, ImportedUTC FROM {HISTORY_TABLE} "
                "ORDER BY ImportedUTC, ReleaseName"
            ).fetchall()
            entries = [row for row in rows if row[0] == archive.name]
            if len(entries) != 1 or release_name(entries[0][2]) != archive.name:
                raise ValueError("Expected exactly one matching committed monthly history entry.")
            committed = entries[0]
            if rows[-1][0] != archive.name:
                raise ValueError("A later release is committed. Verify a matching post-monthly snapshot "
                                 "instead of comparing the monthly source with newer final data.")
            if not archive.name.startswith("NPPES_Data_Dissemination_") or "Weekly" in archive.name:
                raise ValueError("Choose the committed monthly archive.")
            coverage = monthly_through(archive)
            report["coverage_through"] = coverage.isoformat()
            report["weekly_history"] = []
            previous_end = None
            for row in rows:
                dates = weekly_range(row[0])
                if dates is not None:
                    if release_name(row[2]) != row[0] or row[1] < 1:
                        raise ValueError("Invalid weekly history entry.")
                    if dates[1] > coverage:
                        raise ValueError("Monthly coverage predates a committed weekly update.")
                    if previous_end is not None and dates[0] > previous_end + timedelta(days=1):
                        raise ValueError("A gap exists between weekly history entries.")
                    previous_end = max(previous_end or dates[1], dates[1])
                    report["weekly_history"].append({"release": row[0], "rows": row[1]})
                else:
                    previous_end = None  # An intervening monthly baseline can bridge a weekly gap.
            # Ensure the selected pair is the backup taken for this promotion,
            # rather than an older baseline that would yield misleading differences.
            index = rows.index(committed)
            if index < 1 or not suffix.startswith(rows[index - 1][0].removesuffix(".zip") + "_"):
                raise ValueError("Backup label does not match the release immediately preceding the monthly import.")
            stamp = datetime.strptime(suffix.rsplit("_", 1)[1], "%Y%m%dT%H%M%S%fZ")
            if not rows[index - 1][3] <= stamp <= committed[3]:
                raise ValueError("Backup timestamp is outside the promotion interval.")
            for table in (DETAIL_TARGET, backup_details):
                validate_provider_columns(cursor, table)
            print("Checking exact final and backup counts and NPI membership", flush=True)
            report["table_counts"] = {}
            for table in (REFERENCE_TARGET, DETAIL_TARGET, backup_reference, backup_details):
                total, unique = cursor.execute(
                    f"SELECT COUNT_BIG(*), COUNT_BIG(DISTINCT NPI) FROM {table}"
                ).fetchone()
                report["table_counts"][table] = total
                if total != unique:
                    raise ValueError("A final or backup table contains NULL or duplicate NPIs.")
            if report["table_counts"][backup_reference] != report["table_counts"][backup_details]:
                raise ValueError("Backup row counts differ.")
            # Check both final tables contain every pre-import NPI. Extra historical
            # providers absent from the monthly source are intentionally retained.
            for target, backup in ((REFERENCE_TARGET, backup_reference), (DETAIL_TARGET, backup_details)):
                missing = cursor.execute(
                    f"SELECT TOP (1) NPI FROM (SELECT NPI FROM {backup} "
                    f"EXCEPT SELECT NPI FROM {target}) AS missing"
                ).fetchone()
                if missing is not None:
                    raise ValueError("A final table lost an NPI from its backup.")
            with TemporaryDirectory(prefix="nppes-verify-") as folder, closing(
                sqlite3.connect(str(Path(folder) / "seen.sqlite"))
            ) as seen:
                if backup_cache is None:
                    cache_backups(cursor, seen, backup_details, backup_reference)
                    cached = seen
                else:
                    # Counts alone cannot validate a cache after a lock interruption.
                    # Recheck every cached value against the newly locked backup pair.
                    cached = sqlite3.connect(backup_cache.resolve().as_uri() + "?mode=ro", uri=True)
                    try:
                        metadata = dict(cached.execute("SELECT key, value FROM verification_metadata"))
                        actual_counts = {name: cached.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0]
                                         for name in ("details", "reference")}
                        expected_counts = {"details": report["table_counts"][backup_details],
                                           "reference": report["table_counts"][backup_reference]}
                        if (metadata.get("backup_suffix") != suffix
                                or json.loads(metadata.get("counts", "{}")) != expected_counts
                                or actual_counts != expected_counts):
                            raise ValueError("Recovery cache does not match the locked backup pair.")
                        revalidate_cache(cursor, cached, backup_details, backup_reference)
                    except BaseException:
                        cached.close()
                        raise
                    print("Preserved backup cache fully revalidated; starting source comparison", flush=True)
                # This temporary LOCAL index detects duplicate source NPIs without
                # retaining millions of identifiers in RAM or writing to SQL Server.
                seen.execute("CREATE TABLE seen (npi TEXT PRIMARY KEY) WITHOUT ROWID")
                with open_provider_csv(archive) as (_, _, records):
                    while batch := list(islice(records, batch_size)):
                        npis = [record["NPI"] for record in batch]
                        try:
                            seen.executemany("INSERT INTO seen VALUES (?)", ((npi,) for npi in npis))
                        except sqlite3.IntegrityError:
                            raise ValueError("Duplicate NPI in monthly source.") from None
                        current = fetch_records(cursor, DETAIL_TARGET, DETAIL_FIELDS, npis)
                        old, old_ref = cached_records(cached, npis)
                        reference = fetch_records(cursor, REFERENCE_TARGET, REFERENCE_FIELDS, npis)
                        compare_batch(batch, current, old, reference, old_ref, counts, differences)
                        if counts["source_records"] % 100_000 < batch_size:
                            print(f"Verified {counts['source_records']:,} source records", flush=True)
                if counts["source_records"] != committed[1]:
                    differences["history_record_count"] += 1
                if cached is not seen:
                    cached.close()
            # With unique source NPIs, every final row must be either a prior row or
            # a new source NPI. This also detects unexpected extra final NPIs.
            for target, backup in ((REFERENCE_TARGET, backup_reference), (DETAIL_TARGET, backup_details)):
                if report["table_counts"][target] != report["table_counts"][backup] + counts["new"]:
                    differences["final_union_count." + target] += 1
        for category in ("source_records", "existing", "new", "existing_deactivated", "new_deactivated",
                         "newly_deactivated", "active", "reactivated"):
            counts.setdefault(category, 0)
        report.update(counts=dict(counts), differences=dict(differences),
                      passed=not differences,
                      note="Zero live examples in a category do not verify that behavior; retain fixture-test evidence.")
        return report
    finally:
        connection.rollback()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--backup-suffix", required=True)
    parser.add_argument("--sql-server", default=os.environ.get("NPPES_SQL_SERVER"))
    parser.add_argument("--report", type=Path, default=Path("reports/import-verification.json"))
    parser.add_argument("--lock-tables", action="store_true",
                        help="Hold shared locks for a consistent read. Blocks imports; use only in a maintenance window.")
    parser.add_argument("--backup-cache", type=Path,
                        help="Recovery cache of this backup pair; every cached value is revalidated under fresh read locks.")
    args = parser.parse_args()
    if not args.sql_server:
        parser.error("Provide --sql-server or set NPPES_SQL_SERVER.")
    import pyodbc
    try:
        with closing(pyodbc.connect(connection_string(args.sql_server), timeout=10, autocommit=False)) as connection:
            connection.timeout = 300
            report = verify(connection, args.archive, args.backup_suffix, lock_tables=args.lock_tables,
                            backup_cache=args.backup_cache)
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(json.dumps(report, indent=2))
        return 0 if report["passed"] else 1
    except (pyodbc.Error, ValueError, OSError, EOFError) as error:
        # Do not echo database values, credentials, or driver connection details.
        print(f"Verification stopped ({type(error).__name__}). No successful report was produced.", file=sys.stderr)
        if isinstance(error, ValueError):
            print(str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
