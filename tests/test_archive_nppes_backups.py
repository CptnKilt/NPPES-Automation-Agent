import json
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from archive_nppes_backups import KINDS, export_zip, identifier, publish, select_pairs, sha256, verify_cms, verify_zip


STAMP = "20261214T130000000000Z"


class Cursor:
    def __init__(self):
        self.columns = [("NPI", "char", 10, 0, 0, False, "SQL_Latin1_General_CP1_CI_AS", False, False),
                        ("Value", "nvarchar", 80, 0, 0, True, None, False, False),
                        ("UpdatedUTC", "datetime2", 8, 27, 7, True, None, False, False)]
        self.tables = {f"NPPES_{kind}_Backup_prior_{STAMP}": [
            ("0123456789", "Leading zero / café / spaces  ", "2026-12-14T13:00:00.1234567"),
            ("1234567890", None, None)] for kind in KINDS}
        self.queries = []

    def execute(self, sql, *args):
        self.queries.append(sql)
        if "sys.columns" in sql:
            self.rows = list(self.columns)
        else:
            name = sql.split("FROM [dedup].[", 1)[1].removesuffix("]")
            self.rows = list(self.tables[name])
        self.position = 0
        return self

    def fetchall(self):
        return self.rows

    def fetchmany(self, size):
        result = self.rows[self.position:self.position + size]
        self.position += len(result)
        return result


def fixture(cursor):
    return {"prior_release_label": "prior", "snapshot_utc": STAMP,
            "incoming_release_candidate": "incoming.zip", "incoming_imported_utc": "2026-12-14T14:00:00",
            "tables": {kind: {"name": name} for kind, name in zip(KINDS, cursor.tables)}}


class ArchiveTests(unittest.TestCase):
    def test_oldest_pair_is_excluded_even_if_marked_matched(self):
        oldest = {"prior_release_label": "2026-11", "snapshot_utc": STAMP,
                  "association": "candidate_from_history_and_label"}
        self.assertEqual(select_pairs([oldest]), [])
        self.assertEqual(select_pairs([oldest], "2026-11_" + STAMP), [])

    def test_prior_cms_integrity_checks_require_full_matching_hash(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "original.zip"
            path.write_bytes(b"original")
            cached = {"filename": path.name, "bytes": path.stat().st_size, "sha256": sha256(path),
                      "crc_verified": True, "provider_headers_verified": True}
            self.assertEqual(verify_cms(path, cached), cached)
            path.write_bytes(b"modified")
            with self.assertRaisesRegex(ValueError, "differs"):
                verify_cms(path, cached)

    def test_complete_field_roundtrip_nulls_unicode_and_full_timestamp_precision(self):
        with TemporaryDirectory() as folder:
            cursor = Cursor()
            zip_path = Path(folder) / "export.zip"
            manifest = export_zip(cursor, fixture(cursor), dict.fromkeys(KINDS, 2), {}, zip_path)
            result = verify_zip(cursor, zip_path, manifest, Path(folder) / "cache.sqlite3")
            self.assertTrue(result["every_field_compared_to_locked_sql"])
            self.assertEqual(result["row_counts"], dict.fromkeys(KINDS, 2))
            self.assertIn("CONVERT(varchar(48), [UpdatedUTC], 127)", " ".join(cursor.queries))
            self.assertTrue(all(query.lstrip().startswith("SELECT") for query in cursor.queries))

    def test_same_count_changed_value_is_rejected(self):
        with TemporaryDirectory() as folder:
            cursor = Cursor()
            zip_path = Path(folder) / "export.zip"
            manifest = export_zip(cursor, fixture(cursor), dict.fromkeys(KINDS, 2), {}, zip_path)
            cursor.tables[next(iter(cursor.tables))][0] = ("0123456789", "wrong", "2026-12-14T13:00:00.1234567")
            with self.assertRaisesRegex(ValueError, "field mismatch"):
                verify_zip(cursor, zip_path, manifest, Path(folder) / "cache.sqlite3")

    def test_duplicate_npi_is_rejected(self):
        with TemporaryDirectory() as folder:
            cursor = Cursor()
            for rows in cursor.tables.values():
                rows[1] = rows[0]
            zip_path = Path(folder) / "export.zip"
            manifest = export_zip(cursor, fixture(cursor), dict.fromkeys(KINDS, 2), {}, zip_path)
            with self.assertRaises(sqlite3.IntegrityError):
                verify_zip(cursor, zip_path, manifest, Path(folder) / "cache.sqlite3")

    def test_mismatched_pair_npis_are_rejected(self):
        with TemporaryDirectory() as folder:
            cursor = Cursor()
            cursor.tables[list(cursor.tables)[1]][1] = ("9999999999", None, None)
            zip_path = Path(folder) / "export.zip"
            manifest = export_zip(cursor, fixture(cursor), dict.fromkeys(KINDS, 2), {}, zip_path)
            with self.assertRaisesRegex(ValueError, "NPI sets differ"):
                verify_zip(cursor, zip_path, manifest, Path(folder) / "cache.sqlite3")

    def test_source_and_destination_checksums_and_no_overwrite(self):
        with TemporaryDirectory() as folder:
            base = Path(folder)
            local = base / "database.zip"
            local.write_bytes(b"verified database")
            cms = base / "incoming.zip"
            cms.write_bytes(b"unchanged original")
            manifest = {"incoming_release": cms.name, "prior_release_label": "prior", "snapshot_utc": STAMP,
                        "tables": {kind: {"name": "historical_" + kind} for kind in KINDS}}
            receipt = publish(local, cms, {"sha256": sha256(cms)}, base / "share", "release-folder", manifest, {"passed": True})
            final = Path(receipt["folder"])
            self.assertEqual((final / cms.name).read_bytes(), cms.read_bytes())
            self.assertEqual(receipt["destination_sha256"]["prior-database-backup.zip"], sha256(local))
            self.assertFalse(receipt["database_tables_deleted"])
            self.assertEqual(json.loads((final / "verification.json").read_text())["incoming_release"], cms.name)
            with self.assertRaises(FileExistsError):
                publish(local, cms, {"sha256": sha256(cms)}, base / "share", "release-folder", manifest, {})

    def test_corrupt_destination_never_gets_published(self):
        with TemporaryDirectory() as folder:
            base = Path(folder)
            source = base / "file.zip"
            source.write_bytes(b"good")
            with patch("archive_nppes_backups.shutil.copyfile", side_effect=lambda src, dst: dst.write_bytes(b"bad")):
                with self.assertRaisesRegex(ValueError, "checksum"):
                    publish(source, source, {"sha256": sha256(source)}, base / "share", "release", {}, {})
            self.assertFalse((base / "share" / "release").exists())

    def test_identifiers_cannot_target_final_tables(self):
        for name in ("NPPES_Reference", "NPPES_Provider_Details", "x; DROP TABLE y"):
            with self.assertRaises(ValueError):
                identifier(name)
