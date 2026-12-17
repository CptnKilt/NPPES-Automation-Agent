"""Read-only backup metadata and retained CMS archive inventory; never exports or drops tables."""

import argparse
import json
import os
import re
from contextlib import closing
from datetime import datetime
from pathlib import Path

from test_database import connection_string


PATTERN = re.compile(r"NPPES_(Reference|Provider_Details)_Backup_(.+)_(\d{8}T\d{12}Z)")


def match_pairs(tables, history):
    pairs = {}
    for name, rows, reserved_mb in tables:
        match = PATTERN.fullmatch(name)
        if match is None:
            continue
        kind, label, stamp = match.groups()
        pair = pairs.setdefault((label, stamp), {"prior_release_label": label,
                                "snapshot_utc": stamp, "tables": {}, "issues": []})
        pair["tables"][kind] = {"name": name, "approximate_rows": int(rows),
                               "reserved_mb": float(reserved_mb)}
    ordered = sorted(history, key=lambda row: row[1])
    for (label, stamp), pair in pairs.items():
        snapshot = datetime.strptime(stamp, "%Y%m%dT%H%M%S%fZ")
        after = [row for row in ordered if row[1] >= snapshot]
        before = [row for row in ordered if row[1] < snapshot]
        incoming = after[0] if after else None
        prior = before[-1] if before else None
        pair["incoming_release_candidate"] = incoming[0] if incoming else None
        pair["incoming_imported_utc"] = incoming[1].isoformat() if incoming else None
        if set(pair["tables"]) != {"Reference", "Provider_Details"}:
            pair["issues"].append("Incomplete backup pair")
        elif len({item["approximate_rows"] for item in pair["tables"].values()}) != 1:
            pair["issues"].append("Metadata row estimates differ; exact counts required")
        if incoming is None or prior is None or prior[0].removesuffix(".zip") != label:
            pair["issues"].append("Prior label and import history do not establish a normal promotion; operator review required")
        pair["association"] = "candidate_from_history_and_label" if not pair["issues"] else "operator_review"
    return sorted(pairs.values(), key=lambda pair: pair["snapshot_utc"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sql-server", default=os.environ.get("NPPES_SQL_SERVER"))
    parser.add_argument("--archive-dir", type=Path, action="append",
                        help="Repeat for additional retained CMS archive directories; scans recursively.")
    parser.add_argument("--report", type=Path, default=Path("reports/backup-archive-inventory.json"))
    args = parser.parse_args()
    if not args.sql_server:
        parser.error("Set NPPES_SQL_SERVER or provide --sql-server")
    import pyodbc
    with closing(pyodbc.connect(connection_string(args.sql_server), timeout=10, autocommit=True)) as connection:
        connection.timeout = 30
        with closing(connection.cursor()) as cursor:
            tables = cursor.execute("""
                SELECT t.name, SUM(p.row_count), SUM(p.reserved_page_count)*8.0/1024
                FROM sys.tables t JOIN sys.schemas s ON s.schema_id=t.schema_id
                JOIN sys.dm_db_partition_stats p ON p.object_id=t.object_id
                WHERE s.name='dedup' AND p.index_id IN (0,1)
                AND (t.name LIKE 'NPPES[_]Reference[_]Backup[_]%'
                     OR t.name LIKE 'NPPES[_]Provider[_]Details[_]Backup[_]%')
                GROUP BY t.name
            """).fetchall()
            history = cursor.execute("SELECT ReleaseName, ImportedUTC FROM dedup.NPPES_Import_History ORDER BY ImportedUTC, ReleaseName").fetchall()
    pairs = match_pairs(tables, history)
    files, roots = {}, []
    for root in args.archive_dir or [Path("downloads"), Path("monthly-work/archives")]:
        entry = {"path": str(root.resolve()), "status": "scanned"}
        try:
            if not root.is_dir():
                raise FileNotFoundError()
            for path in root.rglob("*.zip"):
                if path.name.startswith("NPPES_Data_Dissemination_"):
                    files.setdefault(path.name, []).append({"path": str(path.resolve()), "bytes": path.stat().st_size})
        except OSError as error:
            entry["status"] = type(error).__name__
        roots.append(entry)
    for pair in pairs:
        name = pair["incoming_release_candidate"]
        pair["cms_candidates"] = files.get(name, [])
        if not pair["cms_candidates"]:
            pair["issues"].append("Incoming original CMS ZIP not found in successfully scanned locations")
        pair["export_authorized_by_inventory"] = False
    report = {"scan_roots": roots, "archives": files, "backup_pairs": pairs,
              "unparsed_backup_tables": [row[0] for row in tables if not PATTERN.fullmatch(row[0])],
              "note": "Filename/size and metadata inventory only. No CRC, checksum, exact-count, field comparison, export, transfer, or deletion performed. Server archives require a scan on the server."}
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
