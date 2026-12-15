"""Independent source comparison rules and read-only verifier safeguards."""

import unittest
import sqlite3
from collections import Counter
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock

from inspect_nppes import DETAIL_FIELDS, REFERENCE_FIELDS
from verify_nppes_import import backup_tables, cache_backups, cached_records, compare_batch, expected_details, fetch_records, revalidate_cache, verify


def provider(**changes):
    row = dict.fromkeys(DETAIL_FIELDS)
    row.update(NPI="1234567890", EntityType=1, FirstName="Original")
    row.update(changes)
    return row


class VerificationTests(unittest.TestCase):
    def test_deactivation_preserves_all_fields_except_date_and_reason(self):
        old = provider(**{name: "00012" for name in DETAIL_FIELDS if name.startswith("OtherProviderIdentifier")})
        old["DeactivationReason"] = "old reason"
        source = provider(FirstName=None, EntityType=None, DeactivationDate=date(2026, 12, 1))
        expected = expected_details(source, old)
        for name in DETAIL_FIELDS:
            self.assertEqual(expected[name], source[name] if name == "DeactivationDate" else old[name])
        self.assertEqual(old["DeactivationDate"], None)

    def test_source_reason_wins_and_new_deactivated_row_uses_source(self):
        source = provider(DeactivationDate=date(2026, 12, 1), DeactivationReason="new reason")
        self.assertEqual(expected_details(source, provider())["DeactivationReason"], "new reason")
        self.assertEqual(expected_details(source, None), source)

    def test_reactivation_and_active_blanks_match_source(self):
        old = provider(DeactivationDate=date(2026, 11, 1))
        source = provider(FirstName=None, DeactivationDate=date(2026, 11, 1), ReactivationDate=date(2026, 12, 1))
        self.assertEqual(expected_details(source, old), source)
        counts, differences = Counter(), Counter()
        npi = source["NPI"]
        reference = {name: source[name] for name in REFERENCE_FIELDS}
        compare_batch([source], {npi: source}, {npi: old}, {npi: reference}, {npi: reference}, counts, differences)
        self.assertEqual(counts["reactivated"], 1)
        self.assertFalse(differences)

    def test_detects_case_spaces_leading_zeroes_and_missing_rows(self):
        source = provider(OtherProviderIdentifier_50="00012", FirstName="David ")
        actual = provider(OtherProviderIdentifier_50="12", FirstName="david")
        counts, differences = Counter(), Counter()
        compare_batch([source], {source["NPI"]: actual}, {}, {}, {}, counts, differences)
        self.assertEqual(differences["details.OtherProviderIdentifier_50"], 1)
        self.assertEqual(differences["details.FirstName"], 1)
        self.assertEqual(differences["missing_reference"], 1)

    def test_backup_identifier_validation(self):
        tables = backup_tables("NPPES_Data_Dissemination_113026_120626_Weekly_V2_20261214T133017574652Z")
        self.assertTrue(tables[0].startswith("[dedup].[NPPES_Reference_Backup_"))
        for invalid in ("x]; DROP TABLE x;--", "missing_timestamp", ""):
            with self.assertRaises(ValueError):
                backup_tables(invalid)

    def test_compressed_local_cache_preserves_exact_values_and_dates(self):
        row = provider(FirstName="Case Sensitive ", OtherProviderIdentifier_50="00012",
                       DeactivationDate=date(2026, 12, 1))
        cursor = MagicMock()
        cursor.fetchmany.side_effect = [[tuple(row.values())], [],
                                       [(row["NPI"], row["EntityType"], row["DeactivationDate"])], []]
        cache = sqlite3.connect(":memory:")
        try:
            cache_backups(cursor, cache, "[details]", "[reference]")
            actual, reference = cached_records(cache, [row["NPI"]])
            self.assertEqual(actual[row["NPI"]], row)
            self.assertEqual(reference[row["NPI"]]["DeactivationDate"], date(2026, 12, 1))
            for call in cursor.execute.call_args_list:
                self.assertTrue(call.args[0].startswith("SELECT"))
        finally:
            cache.close()

    def test_lookup_keeps_npi_parameters_in_the_indexed_char_type(self):
        cursor = MagicMock()
        cursor.execute.return_value.fetchall.return_value = [("0123456789",)]
        result = fetch_records(cursor, "[final]", {"NPI": "NPI"}, ["0123456789"])
        self.assertEqual(result["0123456789"]["NPI"], "0123456789")
        sql, npi = cursor.execute.call_args.args
        self.assertIn("NPI IN (CAST(? AS char(10)))", sql)
        self.assertEqual(npi, "0123456789")

    def test_recovery_cache_requires_value_equality_not_just_counts(self):
        row = provider(FirstName="Original ", DeactivationDate=date(2026, 12, 1))
        cursor = MagicMock()
        records = [[tuple(row.values())], [], [(row["NPI"], 1, row["DeactivationDate"])], []]
        cursor.fetchmany.side_effect = records
        cache = sqlite3.connect(":memory:")
        try:
            cache_backups(cursor, cache, "[details]", "[reference]")
            cursor.fetchmany.side_effect = records
            revalidate_cache(cursor, cache, "[details]", "[reference]")
            changed = dict(row, FirstName="Changed")
            cursor.fetchmany.side_effect = [[tuple(changed.values())]]
            with self.assertRaisesRegex(ValueError, "differ from the preserved cache"):
                revalidate_cache(cursor, cache, "[details]", "[reference]")
        finally:
            cache.close()

    def test_unavailable_snapshot_stops_without_mutations(self):
        connection = MagicMock()
        cursor = connection.cursor.return_value
        cursor.execute.return_value.fetchone.return_value = (0,)
        with self.assertRaisesRegex(ValueError, "Snapshot isolation"):
            verify(connection, Path("monthly.zip"), "label_20261214T133017574652Z")
        self.assertEqual(cursor.execute.call_count, 1)
        self.assertTrue(cursor.execute.call_args.args[0].startswith("SELECT"))
        connection.commit.assert_not_called()
        connection.rollback.assert_called_once()
