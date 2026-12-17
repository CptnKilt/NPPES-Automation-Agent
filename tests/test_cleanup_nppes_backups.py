import json
import unittest
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch
from zipfile import ZipFile

from archive_nppes_backups import KINDS, sha256
from cleanup_nppes_backups import CHECKS, build_plan, check_artifacts, delete_transaction


def report_fixture():
    stamp = "20261214T130000000000Z"
    names = {kind: f"NPPES_{kind}_Backup_prior_{stamp}" for kind in KINDS}
    held = {kind: {"name": f"NPPES_{kind}_Backup_2026-11_20261110T161039244574Z"} for kind in KINDS}
    pair = {"snapshot_utc": stamp, "prior_release_label": "prior", "association": "candidate_from_history_and_label",
            "incoming_release_candidate": "NPPES_Data_Dissemination_December_2026_V2.zip",
            "incoming_imported_utc": "2026-12-14T14:00:00", "tables": {kind: {"name": names[kind]} for kind in KINDS}}
    receipt = {"snapshot_utc": stamp, "prior_release_label": "prior", "incoming_release": pair["incoming_release_candidate"],
               "tables": names, "verification": dict.fromkeys(CHECKS, True) | {"row_counts": dict.fromkeys(KINDS, 2)}}
    return {"complete": True, "selected_pairs": [pair], "published": [receipt],
            "excluded_pairs": [{"prior_release_label": "2026-11", "tables": held}]}


class CleanupTests(unittest.TestCase):
    def test_changed_shared_zip_blocks_cleanup(self):
        entries, _ = build_plan(report_fixture(), 1)
        entry = entries[0]
        receipt = entry["receipt"]
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            folder = root / (receipt["incoming_release"].removesuffix(".zip") + "_" + receipt["snapshot_utc"])
            folder.mkdir()
            receipt["folder"] = str(folder)
            original = folder / receipt["incoming_release"]
            original.write_bytes(b"original CMS bytes")
            dbzip = folder / "prior-database-backup.zip"
            manifest = {key: receipt[key] for key in ("incoming_release", "prior_release_label", "snapshot_utc")}
            manifest["tables"] = {kind: {"name": receipt["tables"][kind], "rows": 2} for kind in KINDS}
            with ZipFile(dbzip, "w") as archive:
                archive.writestr("manifest.json", json.dumps(manifest))
            receipt["destination_sha256"] = {dbzip.name: sha256(dbzip), original.name: sha256(original)}
            (folder / "verification.json").write_text(json.dumps({key: value for key, value in receipt.items() if key != "folder"}))
            self.assertEqual(check_artifacts(entry, root), manifest)
            with original.open("ab") as output:
                output.write(b"changed")
            with self.assertRaisesRegex(ValueError, "checksum changed"):
                check_artifacts(entry, root)

    def test_exact_whitelist_and_held_pair(self):
        entries, held = build_plan(report_fixture(), 1)
        self.assertEqual(len(entries), 1)
        self.assertTrue(all("_Backup_2026-11_" in name for name in held))
        with self.assertRaises(ValueError):
            build_plan(report_fixture(), 6)

    def test_failed_verification_cannot_be_cleaned_up(self):
        for key in CHECKS:
            report = report_fixture()
            report["published"][0]["verification"][key] = False
            with self.assertRaises(ValueError):
                build_plan(report, 1)

    def test_oldest_or_final_table_cannot_be_in_targets(self):
        report = report_fixture()
        report["published"][0]["prior_release_label"] = "2026-11"
        with self.assertRaises(ValueError):
            build_plan(report, 1)
        report = report_fixture()
        report["published"][0]["tables"]["Reference"] = "NPPES_Reference"
        with self.assertRaises(ValueError):
            build_plan(report, 1)

    def connection(self, entries, held, count=2, fail_drop=False):
        connection = MagicMock()
        cursor = connection.cursor.return_value
        names = held + list(entries[0]["receipt"]["tables"].values())
        ids = {name: index + 1 for index, name in enumerate(names)}
        def execute(sql, *args):
            if sql.startswith("SELECT object_id"):
                cursor.fetchone.return_value = (ids[args[0].removeprefix("dedup.")], datetime(2026, 12, 1))
            elif sql.startswith("SELECT ImportedUTC"):
                cursor.fetchall.return_value = [(datetime(2026, 12, 14, 14),)]
            elif "COUNT_BIG" in sql:
                cursor.fetchone.return_value = (count,)
            elif "foreign_keys" in sql:
                cursor.fetchone.return_value = None
            elif sql.startswith("DROP TABLE") and fail_drop and "Provider_Details" in sql:
                raise RuntimeError("simulated second-drop failure")
            return cursor
        cursor.execute.side_effect = execute
        return connection, cursor

    def entries(self):
        entries, held = build_plan(report_fixture(), 1)
        entries[0]["manifest"] = {"tables": {kind: {"rows": 2, "columns": []} for kind in KINDS}}
        return entries, held

    def test_schema_count_validation_precedes_all_drops(self):
        entries, held = self.entries()
        connection, cursor = self.connection(entries, held, count=3)
        with patch("cleanup_nppes_backups.schema", return_value=[]):
            with self.assertRaises(ValueError):
                delete_transaction(connection, entries, held, True)
        self.assertFalse(any(call.args[0].startswith("DROP TABLE") for call in cursor.execute.call_args_list))
        connection.rollback.assert_called_once()
        connection.commit.assert_not_called()

    def test_replaced_object_identity_blocks_automatic_deletion(self):
        entries, held = self.entries()
        entries[0]["expected_identities"] = {entries[0]["receipt"]["tables"]["Reference"]:
                                             {"object_id": 999, "created_server_time": "unexpected"}}
        connection, cursor = self.connection(entries, held)
        with patch("cleanup_nppes_backups.schema", return_value=[]):
            with self.assertRaisesRegex(ValueError, "replaced"):
                delete_transaction(connection, entries, held, True)
        self.assertFalse(any(call.args[0].startswith("DROP TABLE") for call in cursor.execute.call_args_list))
        connection.rollback.assert_called_once()
        connection.commit.assert_not_called()

    def test_drop_failure_rolls_back_without_commit(self):
        entries, held = self.entries()
        connection, cursor = self.connection(entries, held, fail_drop=True)
        with patch("cleanup_nppes_backups.schema", return_value=[]):
            with self.assertRaises(RuntimeError):
                delete_transaction(connection, entries, held, True)
        connection.rollback.assert_called_once()
        connection.commit.assert_not_called()

    def test_success_only_drops_whitelisted_tables_and_preserves_oldest(self):
        entries, held = self.entries()
        connection, cursor = self.connection(entries, held)
        with patch("cleanup_nppes_backups.schema", return_value=[]):
            validated, unchanged = delete_transaction(connection, entries, held, True)
        connection.commit.assert_called_once()
        dropped = [call.args[0] for call in cursor.execute.call_args_list if call.args[0].startswith("DROP TABLE")]
        self.assertEqual(len(dropped), 2)
        self.assertTrue(all("_Backup_prior_" in query for query in dropped))
        self.assertEqual(set(unchanged), set(held))

    def test_preview_does_not_drop_or_commit(self):
        entries, held = self.entries()
        connection, cursor = self.connection(entries, held)
        with patch("cleanup_nppes_backups.schema", return_value=[]):
            delete_transaction(connection, entries, held, False)
        self.assertFalse(any(call.args[0].startswith("DROP TABLE") for call in cursor.execute.call_args_list))
        connection.rollback.assert_called_once()
        connection.commit.assert_not_called()
