"""Export and independently verify matched historical backups. Never deletes SQL tables."""

import argparse
import base64
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import sys
import zlib
from contextlib import closing
from datetime import UTC, datetime
from decimal import Decimal
from itertools import islice
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4
from zipfile import ZIP_DEFLATED, ZipFile

from download_nppes import is_valid_archive
from inspect_nppes import open_provider_csv
from inventory_nppes_backups import PATTERN, match_pairs
from test_database import connection_string

LOG = logging.getLogger("nppes.archive")
KINDS = ("Reference", "Provider_Details")
BATCH = 1000


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as source:
        while chunk := source.read(4 * 1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def write_json(path, value):
    temporary = path.with_name(path.name + ".part")
    with temporary.open("w", encoding="utf-8") as output:
        json.dump(value, output, indent=2)
        output.flush()
        os.fsync(output.fileno())
    temporary.replace(path)


def json_value(value):
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, bytes):
        return {"$binary_base64": base64.b64encode(value).decode("ascii")}
    raise TypeError("Unsupported export value type")


def encode_row(row):
    return (json.dumps(list(row), ensure_ascii=True, separators=(",", ":"),
                       allow_nan=False, default=json_value) + "\n").encode("utf-8")


def identifier(name):
    # Identifiers must be actual backup names, never arbitrary SQL text or final tables.
    if not PATTERN.fullmatch(name) or len(name) > 128:
        raise ValueError("Invalid historical backup identifier")
    return "[dedup].[" + name.replace("]", "]]") + "]"


def schema(cursor, name):
    rows = cursor.execute("""
        SELECT c.name, ty.name, c.max_length, c.precision, c.scale,
               c.is_nullable, c.collation_name, c.is_identity, c.is_computed
        FROM sys.columns c JOIN sys.types ty ON ty.user_type_id=c.user_type_id
        WHERE c.object_id=OBJECT_ID(?) ORDER BY c.column_id
    """, "dedup." + name).fetchall()
    if not rows:
        raise ValueError("Historical table is missing or not visible")
    names = ("name", "sql_type", "max_length_bytes", "precision", "scale",
             "nullable", "collation", "identity", "computed")
    return [dict(zip(names, row)) for row in rows]


def select_sql(name, columns):
    projections = []
    for column in columns:
        field = "[" + column["name"].replace("]", "]]") + "]"
        # pyodbc's Python datetime conversion truncates datetime2's seventh digit.
        # SQL ISO strings retain the complete source precision and offset.
        if column["sql_type"] in ("date", "time", "datetime", "datetime2", "smalldatetime", "datetimeoffset"):
            field = f"CONVERT(varchar(48), {field}, 127)"
        projections.append(field)
    return "SELECT " + ", ".join(projections) + " FROM " + identifier(name)


def npi_index(columns):
    indices = [i for i, column in enumerate(columns) if column["name"].lower() == "npi"]
    if len(indices) != 1:
        raise ValueError("Expected exactly one historical NPI column")
    return indices[0]


def check_npi(value):
    if not isinstance(value, str) or re.fullmatch(r"[0-9]{10}", value) is None:
        raise ValueError("Invalid NPI in historical export; values omitted")
    return value


def inventory(cursor):
    tables = cursor.execute("""
        SELECT t.name,SUM(p.row_count),SUM(p.reserved_page_count)*8.0/1024
        FROM sys.tables t JOIN sys.schemas s ON s.schema_id=t.schema_id
        JOIN sys.dm_db_partition_stats p ON p.object_id=t.object_id
        WHERE s.name='dedup' AND p.index_id IN (0,1)
          AND (t.name LIKE 'NPPES[_]Reference[_]Backup[_]%'
               OR t.name LIKE 'NPPES[_]Provider[_]Details[_]Backup[_]%')
        GROUP BY t.name
    """).fetchall()
    history = cursor.execute("SELECT ReleaseName,ImportedUTC FROM dedup.NPPES_Import_History ORDER BY ImportedUTC,ReleaseName").fetchall()
    return match_pairs(tables, history)


def select_pairs(pairs, only_suffix=None):
    return [pair for pair in pairs
            if pair["prior_release_label"] != "2026-11"
            and pair["association"] == "candidate_from_history_and_label"
            and (not only_suffix or pair["prior_release_label"] + "_" + pair["snapshot_utc"] == only_suffix)]


def verify_cms(path, cached=None):
    before = path.stat()
    if (cached and cached.get("filename") == path.name and cached.get("bytes") == before.st_size
            and cached.get("crc_verified") is True and cached.get("provider_headers_verified") is True):
        digest = sha256(path)
        after = path.stat()
        if (digest != cached.get("sha256")
                or (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns)):
            raise ValueError("CMS archive differs from the completed integrity check")
        LOG.info("Prior CMS integrity check confirmed by full SHA-256: %s", path.name)
        return dict(cached)
    LOG.info("Checking CMS archive integrity: %s", path.name)
    if not is_valid_archive(path):
        raise ValueError("CMS ZIP integrity or provider-member check failed")
    with open_provider_csv(path):
        pass  # Requires the complete supported provider header without loading rows.
    digest = sha256(path)
    after = path.stat()
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise ValueError("CMS archive changed during verification")
    LOG.info("CMS archive verified: %s", path.name)
    return {"filename": path.name, "bytes": after.st_size, "sha256": digest,
            "crc_verified": True, "provider_headers_verified": True}


def freeze_pair(cursor, pair):
    cursor.execute("SET LOCK_TIMEOUT 30000")
    cursor.execute("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE")
    # Same final-table order as promotion. Shared locks prevent concurrent imports
    # while the export and independent field comparison are in progress.
    for table in ("[dedup].[NPPES_Reference]", "[dedup].[NPPES_Provider_Details]"):
        cursor.execute(f"SELECT TOP (1) NPI FROM {table} WITH (TABLOCK, HOLDLOCK)").fetchall()
    rows = cursor.execute("SELECT ReleaseName,ImportedUTC FROM dedup.NPPES_Import_History WITH (TABLOCK,HOLDLOCK) ORDER BY ImportedUTC,ReleaseName").fetchall()
    timestamp = datetime.strptime(pair["snapshot_utc"], "%Y%m%dT%H%M%S%fZ")
    before = [row for row in rows if row[1] < timestamp]
    after = [row for row in rows if row[1] >= timestamp]
    if (not before or not after or before[-1][0].removesuffix(".zip") != pair["prior_release_label"]
            or after[0][0] != pair["incoming_release_candidate"]
            or sum(row[1] == after[0][1] for row in rows) != 1):
        raise ValueError("Backup association changed or is ambiguous; operator review required")
    counts = {}
    for kind in KINDS:
        table = identifier(pair["tables"][kind]["name"])
        counts[kind] = cursor.execute(f"SELECT COUNT_BIG(*) FROM {table} WITH (TABLOCK,HOLDLOCK)").fetchone()[0]
    if counts[KINDS[0]] != counts[KINDS[1]]:
        raise ValueError("Exact backup-pair counts differ")
    return counts


def export_zip(cursor, pair, counts, cms, path):
    manifest = {"format_version": 1, "created_utc": datetime.now(UTC).isoformat(),
                "prior_release_label": pair["prior_release_label"],
                "snapshot_utc": pair["snapshot_utc"],
                "incoming_release": pair["incoming_release_candidate"],
                "incoming_imported_utc": pair["incoming_imported_utc"], "cms": cms,
                "encoding": "UTF-8 JSON Lines arrays in column order; SQL temporal values are full-precision ISO text; decimals are text; binary values use $binary_base64; NULL is JSON null",
                "tables": {}}
    with ZipFile(path, "x", compression=ZIP_DEFLATED, compresslevel=1, allowZip64=True) as archive:
        for kind in KINDS:
            name = pair["tables"][kind]["name"]
            columns = schema(cursor, name)
            npi_index(columns)
            member = "reference.jsonl" if kind == "Reference" else "provider_details.jsonl"
            digest, count = hashlib.sha256(), 0
            cursor.execute(select_sql(name, columns))
            with archive.open(member, "w", force_zip64=True) as output:
                while rows := cursor.fetchmany(BATCH):
                    data = b"".join(encode_row(row) for row in rows)
                    output.write(data)
                    digest.update(data)
                    count += len(rows)
                    if count % 100_000 < len(rows):
                        LOG.info("Exported %s: %s rows", kind, f"{count:,}")
            if count != counts[kind]:
                raise ValueError("Export count differs from locked database count")
            manifest["tables"][kind] = {"name": name, "columns": columns, "member": member,
                                       "rows": count, "member_sha256": digest.hexdigest()}
        archive.writestr("manifest.json", json.dumps(manifest, indent=2))
    return manifest


def verify_zip(cursor, path, expected_manifest, cache_path):
    """Read ZIP into a disk cache; rescan SQL and compare every exact encoded field."""
    with closing(sqlite3.connect(cache_path)) as cache, cache, ZipFile(path) as archive:
        cache.execute("CREATE TABLE records (kind TEXT, npi TEXT, payload BLOB, PRIMARY KEY(kind,npi)) WITHOUT ROWID")
        cache.execute("CREATE TABLE npis (kind TEXT,npi TEXT,PRIMARY KEY(kind,npi)) WITHOUT ROWID")
        manifest = json.loads(archive.read("manifest.json"))
        if (manifest != expected_manifest or len(archive.namelist()) != 3
                or set(archive.namelist()) != {"manifest.json", "reference.jsonl", "provider_details.jsonl"}):
            raise ValueError("ZIP manifest or members differ from expected export")
        for kind in KINDS:
            info = manifest["tables"][kind]
            index = npi_index(info["columns"])
            digest, count = hashlib.sha256(), 0
            with archive.open(info["member"]) as source:
                while lines := list(islice(source, BATCH)):
                    records, keys = [], []
                    for line in lines:
                        digest.update(line)
                        values = json.loads(line)
                        if not isinstance(values, list) or len(values) != len(info["columns"]):
                            raise ValueError("Malformed exported row")
                        npi = check_npi(values[index])
                        records.append((kind, npi, zlib.compress(line, level=1)))
                        keys.append((kind, npi))
                    cache.executemany("INSERT INTO records VALUES (?,?,?)", records)
                    cache.executemany("INSERT INTO npis VALUES (?,?)", keys)
                    count += len(lines)
                    if count % 100_000 < len(lines):
                        cache.commit()
                        LOG.info("Read back %s ZIP: %s rows", kind, f"{count:,}")
            if count != info["rows"] or digest.hexdigest() != info["member_sha256"]:
                raise ValueError("ZIP count or member checksum mismatch")
            name = info["name"]
            if schema(cursor, name) != info["columns"]:
                raise ValueError("Historical schema changed")
            cursor.execute(select_sql(name, info["columns"]))
            compared = 0
            while rows := cursor.fetchmany(BATCH):
                for row in rows:
                    npi = check_npi(row[index])
                    previous = cache.execute("SELECT payload FROM records WHERE kind=? AND npi=?", (kind, npi)).fetchone()
                    if previous is None or zlib.decompress(previous[0]) != encode_row(row):
                        raise ValueError("Database-to-ZIP field mismatch; provider values omitted")
                    # Consume each key once, including duplicates within a batch.
                    cache.execute("DELETE FROM records WHERE kind=? AND npi=?", (kind, npi))
                compared += len(rows)
                if compared % 100_000 < len(rows):
                    cache.commit()
                    LOG.info("Compared every %s field: %s rows", kind, f"{compared:,}")
            if compared != count or cache.execute("SELECT 1 FROM records WHERE kind=? LIMIT 1", (kind,)).fetchone():
                raise ValueError("Database and ZIP membership/count mismatch")
        different = cache.execute("SELECT npi FROM npis WHERE kind='Reference' EXCEPT SELECT npi FROM npis WHERE kind='Provider_Details' LIMIT 1").fetchone()
        if different:
            raise ValueError("Backup-pair NPI sets differ")
        # Counts are equal and keys are unique, so one-way containment proves equality.
    return {"zip_crc_and_member_checksums": True, "every_field_compared_to_locked_sql": True,
            "unique_npis_and_matching_pair_sets": True,
            "row_counts": {kind: manifest["tables"][kind]["rows"] for kind in KINDS}}


def publish(local_zip, cms_path, cms, destination, folder_name, manifest, verification):
    destination.mkdir(parents=True, exist_ok=True)
    final = destination / folder_name
    if final.exists():
        raise FileExistsError("Destination import folder already exists; refusing to overwrite")
    pending = destination / (".partial-" + uuid4().hex)
    pending.mkdir()
    # A failed partial folder remains unpublished for inspection and safe recovery.
    checksums = {}
    for source, filename, expected in (
        (local_zip, "prior-database-backup.zip", sha256(local_zip)),
        (cms_path, cms_path.name, cms["sha256"]),
    ):
        target = pending / filename
        LOG.info("Copying verified artifact to share: %s", filename)
        shutil.copyfile(source, target)
        if sha256(target) != expected:
            raise ValueError("Shared artifact checksum differs from verified source")
        checksums[filename] = expected
    receipt = {"verified_utc": datetime.now(UTC).isoformat(), "incoming_release": manifest["incoming_release"],
               "prior_release_label": manifest["prior_release_label"], "snapshot_utc": manifest["snapshot_utc"],
               "tables": {kind: manifest["tables"][kind]["name"] for kind in KINDS},
               "verification": verification, "destination_sha256": checksums,
               "database_tables_deleted": False}
    write_json(pending / "verification.json", receipt)
    if json.loads((pending / "verification.json").read_text(encoding="utf-8")) != receipt:
        raise ValueError("Shared verification receipt read-back failed")
    pending.rename(final)
    LOG.info("Published verified backup folder: %s", final)
    return receipt | {"folder": str(final)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sql-server", default=os.environ.get("NPPES_SQL_SERVER"))
    parser.add_argument("--cms-dir", type=Path, required=True)
    parser.add_argument("--destination", type=Path, required=True)
    parser.add_argument("--work-dir", type=Path, default=Path("backups/phase-11"))
    parser.add_argument("--report", type=Path, default=Path("reports/backup-archiving-run.json"))
    parser.add_argument("--only-suffix", help="Optional exact matched backup suffix for a single-pair run")
    parser.add_argument("--verified-cms-report", type=Path,
                        help="Reuse prior CRC/header checks only after rehashing all current archive bytes")
    parser.add_argument("--matched-cms-only", action="store_true",
                        help="Only check CMS archives associated with the selected matched backup pairs")
    parser.add_argument("--apply", action="store_true", help="Export and publish files; SQL remains read-only")
    args = parser.parse_args()
    if not args.sql_server:
        parser.error("Set NPPES_SQL_SERVER or provide --sql-server")
    args.work_dir.mkdir(parents=True, exist_ok=True)
    args.report.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        stream=sys.stdout)
    import pyodbc
    settings = connection_string(args.sql_server)
    with closing(pyodbc.connect(settings, timeout=10, autocommit=True)) as connection:
        connection.timeout = 30
        with closing(connection.cursor()) as cursor:
            pairs = inventory(cursor)
    selected = select_pairs(pairs, args.only_suffix)
    if not selected:
        raise ValueError("No unambiguous matched backup pairs selected")
    report = {"started_utc": datetime.now(UTC).isoformat(), "selected_pairs": selected,
              "excluded_pairs": [pair for pair in pairs if pair not in selected],
              "cms_archives": {}, "published": [], "database_tables_deleted": False, "complete": False}
    prior_cms = (json.loads(args.verified_cms_report.read_text(encoding="utf-8")).get("cms_archives", {})
                 if args.verified_cms_report else {})
    write_json(args.report, report)
    # Verify every supplied CMS ZIP, including November, without exporting its held pair.
    for path in sorted(args.cms_dir.glob("NPPES_Data_Dissemination_*_V2.zip")):
        if args.matched_cms_only and path.name not in {pair["incoming_release_candidate"] for pair in selected}:
            continue
        report["cms_archives"][path.name] = verify_cms(path, prior_cms.get(path.name))
        write_json(args.report, report)
    for pair in selected:
        if pair["incoming_release_candidate"] not in report["cms_archives"]:
            raise FileNotFoundError("Matched original CMS archive is missing; no exports started")
    if not args.apply:
        report["preflight_passed"] = True
        write_json(args.report, report)
        LOG.info("Preflight complete; %d matched pairs selected. No exports or SQL changes.", len(selected))
        return 0
    for pair in selected:
        incoming = pair["incoming_release_candidate"]
        folder_name = incoming.removesuffix(".zip") + "_" + pair["snapshot_utc"]
        if (args.destination / folder_name).exists():
            raise FileExistsError("Matched destination already exists; inspect receipt before another run")
        LOG.info("Starting matched pair: %s", pair["snapshot_utc"])
        with TemporaryDirectory(prefix="export-", dir=args.work_dir) as temporary:
            local_zip = Path(temporary) / "prior-database-backup.zip"
            with closing(pyodbc.connect(settings, timeout=10, autocommit=False)) as connection:
                connection.timeout = 300
                try:
                    with closing(connection.cursor()) as cursor:
                        counts = freeze_pair(cursor, pair)
                        manifest = export_zip(cursor, pair, counts, report["cms_archives"][incoming], local_zip)
                        verification = verify_zip(cursor, local_zip, manifest, Path(temporary) / "comparison.sqlite3")
                finally:
                    connection.rollback()  # Releases only read locks; no SQL DDL/DML is issued.
            receipt = publish(local_zip, args.cms_dir / incoming, report["cms_archives"][incoming],
                              args.destination, folder_name, manifest, verification)
            report["published"].append(receipt)
            write_json(args.report, report)
    report.update(complete=True, finished_utc=datetime.now(UTC).isoformat())
    write_json(args.report, report)
    LOG.info("All %d selected pairs exported, compared, and published. No backup tables deleted.", len(selected))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as error:
        LOG.error("Backup archiving stopped (%s). No backup tables deleted. Inspect progress and partial folders.", type(error).__name__)
        raise SystemExit(1)
