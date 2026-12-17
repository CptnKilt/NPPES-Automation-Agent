"""Delete only the exact backup pairs in a completed, verified export report."""

import argparse
import json
import logging
import os
import re
import sys
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from zipfile import ZipFile

from archive_nppes_backups import KINDS, identifier, schema, sha256, write_json
from test_database import connection_string

LOG = logging.getLogger("nppes.cleanup")
CHECKS = ("zip_crc_and_member_checksums", "every_field_compared_to_locked_sql",
          "unique_npis_and_matching_pair_sets")


def build_plan(report, expected_pairs, *, require_legacy_pair=True):
    selected, published = report.get("selected_pairs", []), report.get("published", [])
    if report.get("complete") is not True or len(selected) != expected_pairs or len(published) != expected_pairs:
        raise ValueError("Expected a completed report for exactly the authorized pair count")
    selected_by_stamp = {pair["snapshot_utc"]: pair for pair in selected}
    if len(selected_by_stamp) != expected_pairs:
        raise ValueError("Duplicate selected snapshot timestamps")
    names, seen, entries = set(), set(), []
    for receipt in published:
        stamp, label = receipt["snapshot_utc"], receipt["prior_release_label"]
        pair = selected_by_stamp.get(stamp)
        if (pair is None or stamp in seen or label == "2026-11"
                or pair["prior_release_label"] != label
                or pair.get("association") != "candidate_from_history_and_label"
                or receipt["incoming_release"] != pair["incoming_release_candidate"]):
            raise ValueError("Unmatched, duplicate, or held initial pair cannot be deleted")
        expected = {kind: f"NPPES_{kind}_Backup_{label}_{stamp}" for kind in KINDS}
        if receipt.get("tables") != expected or any(pair["tables"][kind]["name"] != expected[kind] for kind in KINDS):
            raise ValueError("Receipt and original selected table identities differ")
        for name in expected.values():
            identifier(name)
            if name in names:
                raise ValueError("Duplicate table in cleanup plan")
            names.add(name)
        if any(receipt.get("verification", {}).get(check) is not True for check in CHECKS):
            raise ValueError("Full export verification did not pass")
        counts = receipt["verification"]["row_counts"]
        if set(counts) != set(KINDS) or counts[KINDS[0]] != counts[KINDS[1]] or counts[KINDS[0]] <= 0:
            raise ValueError("Verified pair counts are missing or inconsistent")
        entries.append({"pair": pair, "receipt": receipt})
        seen.add(stamp)
    held = [pair for pair in report.get("excluded_pairs", []) if pair["prior_release_label"] == "2026-11"]
    if (require_legacy_pair and len(held) != 1) or any(set(pair["tables"]) != set(KINDS) for pair in held):
        raise ValueError("Expected the oldest 2026-11 pair to be explicitly excluded")
    held_names = [pair["tables"][kind]["name"] for pair in held for kind in KINDS]
    if names.intersection(held_names):
        raise ValueError("Held pair overlaps cleanup targets")
    return entries, held_names


def check_artifacts(entry, root):
    receipt = entry["receipt"]
    incoming = receipt["incoming_release"]
    if not re.fullmatch(r"NPPES_Data_Dissemination_[A-Za-z0-9_]+_V2\.zip", incoming):
        raise ValueError("Invalid incoming CMS filename")
    expected_folder = root / (incoming.removesuffix(".zip") + "_" + receipt["snapshot_utc"])
    folder = Path(receipt["folder"]).resolve(strict=True)
    if folder != expected_folder.resolve(strict=True) or folder.parent != root:
        raise ValueError("Export folder is outside the approved destination")
    stored = json.loads((folder / "verification.json").read_text(encoding="utf-8"))
    if stored != {key: value for key, value in receipt.items() if key != "folder"}:
        raise ValueError("Shared receipt differs from completed local report")
    expected_files = {"prior-database-backup.zip", incoming}
    if set(stored.get("destination_sha256", {})) != expected_files:
        raise ValueError("Both required artifacts must be verified")
    for filename, expected_hash in stored["destination_sha256"].items():
        path = folder / filename
        if path.resolve(strict=True).parent != folder:
            raise ValueError("Archive artifact resolves outside the verified folder")
        LOG.info("Rechecking shared SHA-256: %s / %s", incoming, filename)
        if sha256(path) != expected_hash:
            raise ValueError("Shared archive checksum changed; cleanup blocked")
    with ZipFile(folder / "prior-database-backup.zip") as archive:
        manifest = json.loads(archive.read("manifest.json"))
    for key in ("incoming_release", "prior_release_label", "snapshot_utc"):
        if manifest[key] != receipt[key]:
            raise ValueError("Archive manifest identifies a different pair")
    if set(manifest["tables"]) != set(KINDS):
        raise ValueError("Archive manifest lacks a historical table")
    for kind in KINDS:
        info = manifest["tables"][kind]
        if info["name"] != receipt["tables"][kind] or info["rows"] != receipt["verification"]["row_counts"][kind]:
            raise ValueError("Archive manifest table/count differs from receipt")
    return manifest


def object_identity(cursor, name):
    row = cursor.execute("SELECT object_id,create_date FROM sys.tables WHERE object_id=OBJECT_ID(?)",
                         "dedup." + name).fetchone()
    if row is None:
        raise ValueError("An expected historical table is missing; stop and review prior cleanup state")
    return {"object_id": row[0], "created_server_time": row[1].isoformat()}


def _delete_transaction(connection, entries, held_names, apply):
    """One transaction: validate every object before issuing any DROP statement."""
    with closing(connection.cursor()) as cursor:
        cursor.execute("SET XACT_ABORT ON")
        cursor.execute("SET LOCK_TIMEOUT 30000")
        held_before = {name: object_identity(cursor, name) for name in held_names}
        validated = []
        for entry in entries:
            receipt, manifest = entry["receipt"], entry["manifest"]
            history = cursor.execute("SELECT ImportedUTC FROM dedup.NPPES_Import_History WHERE ReleaseName=?",
                                     receipt["incoming_release"]).fetchall()
            if len(history) != 1 or history[0][0].isoformat() != entry["pair"]["incoming_imported_utc"]:
                raise ValueError("Verified import history changed")
            for kind in KINDS:
                name = receipt["tables"][kind]
                table = identifier(name)
                current = object_identity(cursor, name)
                expected_identity = entry.get("expected_identities", {}).get(name)
                if expected_identity is not None and current != expected_identity:
                    raise ValueError("Historical backup object was replaced since job creation")
                count = cursor.execute(f"SELECT COUNT_BIG(*) FROM {table} WITH (TABLOCKX,HOLDLOCK)").fetchone()[0]
                if object_identity(cursor, name) != current:
                    raise ValueError("Historical backup identity changed while acquiring locks")
                if count != manifest["tables"][kind]["rows"] or schema(cursor, name) != manifest["tables"][kind]["columns"]:
                    raise ValueError("Historical table schema or exact count changed since export")
                if cursor.execute("SELECT TOP (1) 1 FROM sys.foreign_keys WHERE referenced_object_id=?", current["object_id"]).fetchone():
                    raise ValueError("Historical table has dependent foreign keys; cleanup blocked")
                validated.append({"name": name, **current, "rows": count})
                LOG.info("Validated cleanup target: %s (%s rows)", name, f"{count:,}")
        if not apply:
            connection.rollback()
            return validated, held_before
        for table in validated:
            LOG.info("Dropping verified historical table: %s", table["name"])
            cursor.execute("DROP TABLE " + identifier(table["name"]))
        for name, identity in held_before.items():
            if object_identity(cursor, name) != identity:
                raise ValueError("Held pair identity changed; rolling back")
        connection.commit()
        return validated, held_before


def delete_transaction(connection, entries, held_names, apply):
    try:
        return _delete_transaction(connection, entries, held_names, apply)
    except BaseException:
        connection.rollback()
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sql-server", default=os.environ.get("NPPES_SQL_SERVER"))
    parser.add_argument("--export-report", type=Path, default=Path("reports/backup-archiving-run.json"))
    parser.add_argument("--destination", type=Path, required=True)
    parser.add_argument("--report", type=Path, default=Path("reports/backup-cleanup-run.json"))
    parser.add_argument("--expected-pairs", type=int, default=6)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    if not args.sql_server:
        parser.error("Provide --sql-server or NPPES_SQL_SERVER")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)
    root = args.destination.resolve(strict=True)
    export_report = json.loads(args.export_report.read_text(encoding="utf-8"))
    entries, held_names = build_plan(export_report, args.expected_pairs, require_legacy_pair=False)
    report = {"started_utc": datetime.now(UTC).isoformat(), "complete": False,
              "database_commit_confirmed": False, "held_tables": held_names,
              "authorized_tables": [entry["receipt"]["tables"][kind] for entry in entries for kind in KINDS],
              "verified_archives": [], "deleted_tables": []}
    args.report.parent.mkdir(parents=True, exist_ok=True)
    write_json(args.report, report)
    for entry in entries:
        entry["manifest"] = check_artifacts(entry, root)
        report["verified_archives"].append(entry["receipt"]["folder"])
        write_json(args.report, report)
    import pyodbc
    settings = connection_string(args.sql_server)
    with closing(pyodbc.connect(settings, timeout=10, autocommit=False)) as connection:
        connection.timeout = 300
        try:
            validated, held_before = delete_transaction(connection, entries, held_names, args.apply)
        except BaseException:
            connection.rollback()
            raise
    report["validated_tables"] = validated
    if not args.apply:
        report["preflight_passed"] = True
        write_json(args.report, report)
        return 0
    report.update(database_commit_confirmed=True, deleted_tables=validated)
    write_json(args.report, report)
    with closing(pyodbc.connect(settings, timeout=10, autocommit=True)) as connection:
        connection.timeout = 30
        with closing(connection.cursor()) as cursor:
            for table in validated:
                if cursor.execute("SELECT OBJECT_ID(?)", "dedup." + table["name"]).fetchone()[0] is not None:
                    raise ValueError("Deleted table still visible from fresh connection")
            for name, identity in held_before.items():
                if object_identity(cursor, name) != identity:
                    raise ValueError("Held pair identity does not match after cleanup")
    report.update(finished_utc=datetime.now(UTC).isoformat(), held_identities=held_before)
    write_json(args.report, report)
    for entry in entries:
        marker = {"deleted_utc": report["finished_utc"], "tables": entry["receipt"]["tables"],
                  "database_commit_confirmed": True, "fresh_connection_verified_absent": True}
        write_json(Path(entry["receipt"]["folder"]) / "database-cleanup.json", marker)
    report["complete"] = True
    write_json(args.report, report)
    LOG.info("Cleanup complete: %d verified backup tables removed; oldest pair preserved.", len(validated))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as error:
        LOG.error("Cleanup stopped (%s). Review the cleanup report and SQL object state before retrying.", type(error).__name__)
        raise SystemExit(1)
