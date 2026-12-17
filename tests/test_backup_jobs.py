import json
import unittest
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from zipfile import ZipFile

import backup_jobs as jobs
from archive_nppes_backups import KINDS, export_zip, sha256
from cleanup_nppes_backups import CHECKS
from test_archive_nppes_backups import Cursor


STAMP = "20270111T110000000000Z"
RELEASE = "NPPES_Data_Dissemination_January_2027_V2.zip"
PRIOR = "NPPES_Data_Dissemination_December_2026_V2"
URL = "https://download.cms.gov/nppes/" + RELEASE
NAMES = {kind: f"NPPES_{kind}_Backup_{PRIOR}_{STAMP}" for kind in KINDS}


def job_fixture(root):
    return {"phase": "prepared", "destination": str(root), "incoming_release": RELEASE,
            "source_url": URL, "incoming_count": 2, "prior_release_label": PRIOR,
            "snapshot_utc": STAMP, "tables": NAMES.copy(), "object_identities": {
                name: {"object_id": index + 10, "created_server_time": "2027-01-11T06:00:00"}
                for index, name in enumerate(NAMES.values())}}


class BackupJobTests(unittest.TestCase):
    def test_snapshot_names_use_database_clock(self):
        from backup_nppes import write_table_backup
        cursor = MagicMock()
        cursor.execute.return_value.fetchone.side_effect = [(datetime(2027, 1, 11, 11),), (2,), (2,), (2,), (2,)]
        snapshots = write_table_backup(cursor, ("[dedup].[NPPES_Reference]", "[dedup].[NPPES_Provider_Details]"), PRIOR)
        self.assertTrue(all(STAMP in name for name in snapshots))
        self.assertEqual(cursor.execute.call_args_list[0].args[0], "SELECT SYSUTCDATETIME()")
    def test_any_unmanaged_backup_blocks_new_imports_without_automatic_deletion(self):
        for name in (NAMES["Reference"], "NPPES_Reference_Backup_2026-11_20261110T161039244574Z"):
            pyodbc = MagicMock()
            cursor = pyodbc.connect.return_value.cursor.return_value
            cursor.execute.return_value.fetchall.return_value = [(name,)]
            with patch.dict("sys.modules", {"pyodbc": pyodbc}):
                with self.assertRaisesRegex(ValueError, "unmanaged"):
                    jobs.check_no_unmanaged("settings")
            self.assertFalse(any("DROP TABLE" in call.args[0] for call in cursor.execute.call_args_list))
    def test_new_job_archives_before_deletion_and_changed_values_block_deletion(self):
        for corrupt in (False, True):
            with self.subTest(corrupt=corrupt), TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                work = root / "work"
                share = root / "share"
                work.mkdir()
                share.mkdir()
                args = SimpleNamespace(work_dir=work)
                original = work / RELEASE
                original.write_bytes(b"original CMS archive bytes")
                job = job_fixture(share)
                job.update(archive=str(original), cms_sha256=sha256(original))
                path = work / "job.json"
                path.write_text(json.dumps(job))
                pair = {"snapshot_utc": STAMP, "prior_release_label": PRIOR,
                        "incoming_release_candidate": RELEASE, "incoming_imported_utc": "2027-01-11T12:00:00",
                        "association": "candidate_from_history_and_label",
                        "tables": {kind: {"name": name} for kind, name in NAMES.items()}}
                cursor = Cursor()
                cursor.tables = {name: rows for name, rows in zip(NAMES.values(), cursor.tables.values())}
                cursor.close = lambda: None
                pyodbc = MagicMock()
                pyodbc.connect.return_value.cursor.return_value = cursor
                cms = {"filename": RELEASE, "bytes": original.stat().st_size, "sha256": sha256(original),
                       "crc_verified": True, "provider_headers_verified": True}
                def export(*args):
                    result = export_zip(*args)
                    if corrupt:
                        cursor.tables[NAMES["Provider_Details"]][0] = ("0123456789", "changed value", None)
                    return result
                def delete(connection, entries, held, apply):
                    self.assertTrue(apply)
                    self.assertEqual(entries[0]["expected_identities"], job["object_identities"])
                    folder = share / (RELEASE.removesuffix(".zip") + "_" + STAMP)
                    self.assertTrue((folder / "verification.json").is_file())
                    receipt = json.loads((folder / "verification.json").read_text())
                    self.assertEqual(sha256(folder / "prior-database-backup.zip"), receipt["destination_sha256"]["prior-database-backup.zip"])
                    return [], {}
                with patch.dict("sys.modules", {"pyodbc": pyodbc}), patch("backup_jobs.storage_root", return_value=share), patch("backup_jobs.reconcile", return_value=("committed", pair, [])), patch("backup_jobs.verify_cms", return_value=cms), patch("backup_jobs.freeze_pair", return_value=dict.fromkeys(KINDS, 2)), patch("backup_jobs.object_identity", side_effect=lambda cur, name: job["object_identities"][name]), patch("backup_jobs.export_zip", side_effect=export), patch("backup_jobs.delete_transaction", side_effect=delete) as drop, patch("backup_jobs.verify_removed"), patch("backup_jobs.notify") as notify:
                    if corrupt:
                        with self.assertRaisesRegex(ValueError, "field mismatch"):
                            jobs.run_job(args, "settings", path)
                        drop.assert_not_called()
                        notify.assert_not_called()
                        self.assertEqual(json.loads(path.read_text())["phase"], "archiving")
                    else:
                        jobs.run_job(args, "settings", path)
                        drop.assert_called_once()
                        self.assertEqual(json.loads(path.read_text())["phase"], "complete")
                        notify.assert_called_once()
                    self.assertEqual(original.read_bytes(), b"original CMS archive bytes")

    def test_main_finishes_pending_backups_before_monthly_skip_or_weekly_dispatch(self):
        from run_monthly_nppes import main
        with TemporaryDirectory() as directory:
            events = []
            with patch("sys.argv", ["runner", "--work-dir", directory, "--sql-server", "test", "--backup-mode", "tables", "--backup-share", "\\\\test\\share", "--include-weekly"]), patch("run_monthly_nppes.finish_backup_jobs", side_effect=lambda *a: events.append("backups")), patch("run_monthly_nppes.run", side_effect=lambda *a: events.append("monthly") or 0), patch("weekly_nppes.run_weekly", side_effect=lambda *a: events.append("weekly") or 0), patch("run_monthly_nppes.flush"), patch("run_monthly_nppes.logging.FileHandler"), patch("run_monthly_nppes.logging.basicConfig"):
                self.assertEqual(main(), 0)
            self.assertEqual(events, ["backups", "monthly", "weekly"])

    def test_readiness_rejects_unconfigured_table_archiving_without_starting_import(self):
        from run_monthly_nppes import main
        with TemporaryDirectory() as directory, patch.dict("os.environ", {"NPPES_BACKUP_SHARE": ""}), patch("sys.argv", ["runner", "--work-dir", directory, "--backup-mode", "tables", "--readiness-only"]), patch("run_monthly_nppes.check_readiness") as readiness, patch("run_monthly_nppes.run") as run, patch("run_monthly_nppes.logging.FileHandler"), patch("run_monthly_nppes.logging.basicConfig"):
            self.assertEqual(main(), 1)
            readiness.assert_not_called()
            run.assert_not_called()

    def test_journal_records_exact_created_snapshots_before_commit(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            args = SimpleNamespace(work_dir=root, backup_share=root, backup_mode="tables")
            archive = root / RELEASE
            archive.write_bytes(b"original CMS bytes")
            cursor = MagicMock()
            with patch("backup_jobs.storage_root", return_value=root), patch("backup_jobs.object_identity", return_value={"object_id": 1}):
                path = jobs.prepare_job(args, cursor, tuple("[dedup].[" + name + "]" for name in NAMES.values()), archive, URL, PRIOR, 2)
            saved = json.loads(path.read_text())
            self.assertEqual(saved["phase"], "prepared")
            self.assertEqual(saved["tables"], NAMES)
            self.assertEqual(saved["cms_sha256"], sha256(archive))
            self.assertEqual(saved["incoming_count"], 2)

    def test_precommit_callback_runs_before_sql_commit_and_failure_rolls_back(self):
        from promote_nppes import promote
        for fail in (False, True):
            with self.subTest(fail=fail), ExitStack() as stack:
                connection = MagicMock()
                connection.cursor.return_value.execute.return_value.fetchone.return_value = None
                for target in ("validate_staging", "validate_provider_columns", "upsert"):
                    stack.enter_context(patch("promote_nppes." + target))
                stack.enter_context(patch("migrate_provider_timestamps.validate_timestamps"))
                snapshots = tuple("[dedup].[" + name + "]" for name in NAMES.values())
                stack.enter_context(patch("promote_nppes.write_table_backup", return_value=snapshots))
                def callback(cursor, actual):
                    self.assertEqual(actual, snapshots)
                    connection.commit.assert_not_called()
                    if fail:
                        raise OSError("simulated journal disk failure")
                if fail:
                    with self.assertRaises(OSError):
                        promote(connection, 2, PRIOR, Path("unused"), URL, "tables", before_commit=callback)
                    connection.rollback.assert_called()
                    connection.commit.assert_not_called()
                else:
                    promote(connection, 2, PRIOR, Path("unused"), URL, "tables", before_commit=callback)
                    connection.commit.assert_called_once()

    def test_process_release_drains_jobs_before_and_after_committed_import(self):
        from run_monthly_nppes import process_release
        with TemporaryDirectory() as directory:
            root = Path(directory)
            args = SimpleNamespace(work_dir=root, backup_share=root, backup_mode="tables")
            events = []
            connection = MagicMock()
            pyodbc = MagicMock()
            pyodbc.connect.return_value = connection
            provider = MagicMock()
            provider.__enter__.return_value = ("member", {}, iter([]))
            def promote(*args, **kwargs):
                kwargs["before_commit"](connection.cursor(), tuple("[dedup].[" + name + "]" for name in NAMES.values()))
                events.append("commit")
            def prepare(*args):
                events.append("prepare")
                return root / "job.json"
            with patch.dict("sys.modules", {"pyodbc": pyodbc}), patch("run_monthly_nppes.finish_backup_jobs", side_effect=lambda *a: events.append("drain")), patch("run_monthly_nppes.open_provider_csv", return_value=provider), patch("run_monthly_nppes.stage_records", side_effect=lambda *a: events.append("stage") or 2), patch("run_monthly_nppes.promote", side_effect=promote), patch("backup_jobs.prepare_job", side_effect=prepare), patch("backup_jobs.record_import_timing", side_effect=lambda *a: events.append("timing")):
                self.assertEqual(process_release(args, "settings", root / RELEASE, URL, PRIOR), 2)
            self.assertEqual(events, ["drain", "stage", "prepare", "commit", "timing", "drain"])

    def test_timing_failure_is_recorded_without_marking_job_complete(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "job.json"
            job = {"phase": "archiving"}
            with self.assertRaises(OSError):
                jobs.timed_step(path, job, "shared_transfer", lambda: (_ for _ in ()).throw(OSError("offline")))
            saved = json.loads(path.read_text())
            self.assertEqual(saved["phase"], "archiving")
            self.assertFalse(saved["timings"][0]["passed"])
            self.assertGreaterEqual(saved["timings"][0]["seconds"], 0)

    def test_failed_backup_job_blocks_new_staging(self):
        from run_monthly_nppes import JobError, process_release
        args = SimpleNamespace(work_dir=Path("unused"), backup_share=Path("share"), backup_mode="tables")
        with patch("run_monthly_nppes.finish_backup_jobs", side_effect=JobError("pending backup")), patch("run_monthly_nppes.stage_records") as stage:
            with self.assertRaises(JobError):
                process_release(args, "settings", Path(RELEASE), URL, PRIOR)
            stage.assert_not_called()

    def test_rolled_back_import_does_not_export_delete_or_notify(self):
        with TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            job = job_fixture(root)
            path = root / "job.json"
            path.write_text(json.dumps(job))
            with patch("backup_jobs.storage_root", return_value=root), patch("backup_jobs.reconcile", return_value=("rolled_back", None, [])), patch("backup_jobs.export_zip") as export, patch("backup_jobs.delete_transaction") as delete, patch("backup_jobs.notify") as notify:
                jobs.run_job(SimpleNamespace(work_dir=root), "settings", path)
                self.assertEqual(json.loads(path.read_text())["phase"], "rolled_back")
                export.assert_not_called()
                delete.assert_not_called()
                notify.assert_not_called()

    def test_restart_after_cleanup_commit_finishes_without_import_or_second_drop(self):
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            job = job_fixture(root)
            job["phase"] = "cleanup_pending"
            folder = root / (RELEASE.removesuffix(".zip") + "_" + STAMP)
            folder.mkdir()
            cms = folder / RELEASE
            cms.write_bytes(b"original archive")
            job["cms_sha256"] = sha256(cms)
            manifest = {key: job[key] for key in ("incoming_release", "prior_release_label", "snapshot_utc")}
            manifest["incoming_imported_utc"] = "2027-01-11T12:00:00"
            manifest["tables"] = {kind: {"name": NAMES[kind], "rows": 2, "columns": []} for kind in KINDS}
            archive = folder / "prior-database-backup.zip"
            with ZipFile(archive, "w") as output:
                output.writestr("manifest.json", json.dumps(manifest))
            receipt = {key: job[key] for key in ("incoming_release", "prior_release_label", "snapshot_utc", "tables")}
            receipt["verification"] = dict.fromkeys(CHECKS, True) | {"row_counts": dict.fromkeys(KINDS, 2)}
            receipt["destination_sha256"] = {cms.name: sha256(cms), archive.name: sha256(archive)}
            (folder / "verification.json").write_text(json.dumps(receipt))
            path = root / "job.json"
            path.write_text(json.dumps(job))
            with patch("backup_jobs.storage_root", return_value=root), patch("backup_jobs.reconcile", return_value=("already_deleted", None, [])), patch("backup_jobs.verify_removed") as verify, patch("backup_jobs.delete_transaction") as delete, patch("backup_jobs.export_zip") as export, patch("backup_jobs.notify") as notify:
                jobs.run_job(SimpleNamespace(work_dir=root), "settings", path)
                delete.assert_not_called()
                export.assert_not_called()
                verify.assert_called_once()
                self.assertEqual(json.loads(path.read_text())["phase"], "complete")
                self.assertTrue((folder / "database-cleanup.json").is_file())
                self.assertEqual(notify.call_args.args[1], "committed:" + RELEASE)

    def test_share_failure_preserves_pending_job_and_blocks_further_imports(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "backup-jobs" / "pending" / "job.json"
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps({"phase": "prepared"}))
            args = SimpleNamespace(work_dir=root, backup_share=root, backup_mode="tables")
            with patch("backup_jobs.storage_root", side_effect=OSError("share offline")), patch("backup_jobs.run_job") as run:
                with self.assertRaises(jobs.BackupArchiveError):
                    jobs.drain_backup_jobs(args, "settings")
                run.assert_not_called()
                self.assertEqual(json.loads(path.read_text())["phase"], "prepared")

    def test_pending_jobs_cannot_be_abandoned_by_switching_backup_mode(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "backup-jobs" / "pending" / "job.json"
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps({"phase": "archiving"}))
            args = SimpleNamespace(work_dir=root, backup_share=None, backup_mode="zip")
            with self.assertRaises(jobs.BackupArchiveError):
                jobs.drain_backup_jobs(args, "settings")

    def test_automatic_deletion_requires_unc_destination(self):
        with TemporaryDirectory() as folder:
            with self.assertRaisesRegex(ValueError, "UNC"):
                jobs.storage_root(SimpleNamespace(backup_share=Path(folder)))

    def test_reconcile_rejects_partial_snapshot_pair(self):
        pyodbc = MagicMock()
        cursor = pyodbc.connect.return_value.cursor.return_value
        cursor.execute.return_value.fetchall.return_value = [(2, URL)]
        cursor.execute.return_value.fetchone.side_effect = [(10,), (None,)]
        with patch.dict("sys.modules", {"pyodbc": pyodbc}):
            with self.assertRaisesRegex(ValueError, "Only one member"):
                jobs.reconcile("settings", job_fixture(Path("share")))
