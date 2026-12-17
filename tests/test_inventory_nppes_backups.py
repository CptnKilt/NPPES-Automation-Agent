import unittest
from datetime import datetime

from inventory_nppes_backups import match_pairs


class InventoryTests(unittest.TestCase):
    def pair(self, label="prior", stamp="20261214T130000000000Z"):
        return [(f"NPPES_{kind}_Backup_{label}_{stamp}", 10, 1)
                for kind in ("Reference", "Provider_Details")]

    def test_matches_incoming_not_prior_archive(self):
        history = [("prior.zip", datetime(2026, 12, 1)),
                   ("incoming.zip", datetime(2026, 12, 14, 14))]
        pair = match_pairs(self.pair(), history)[0]
        self.assertEqual(pair["incoming_release_candidate"], "incoming.zip")
        self.assertEqual(pair["association"], "candidate_from_history_and_label")

    def test_generic_initial_label_requires_review(self):
        pair = match_pairs(self.pair("2026-11"), [("incoming.zip", datetime(2026, 12, 14, 14))])[0]
        self.assertEqual(pair["association"], "operator_review")

    def test_incomplete_pair_and_wrong_prior_are_not_normal_matches(self):
        pair = match_pairs(self.pair()[:1], [("different.zip", datetime(2026, 12, 1)),
                                           ("incoming.zip", datetime(2026, 12, 14, 14))])[0]
        self.assertEqual(pair["association"], "operator_review")
        self.assertEqual(len(pair["issues"]), 2)
