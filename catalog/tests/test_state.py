import unittest

from catalog.state import StateInput, classify_state


DIGEST_A = "a" * 64
DIGEST_B = "b" * 64
PROVENANCE = ("example-app", "1", "c" * 64)


def valid_input(**changes):
    values = {
        "head_present": True,
        "head_valid": True,
        "candidate_differs": False,
        "catalog_provenance": PROVENANCE,
        "catalog_resolves": True,
        "metadata_digest": DIGEST_A,
        "head_digest": DIGEST_A,
        "catalog_desired_digest": DIGEST_A,
    }
    values.update(changes)
    return StateInput(**values)


class StateCheckpointTests(unittest.TestCase):
    def test_six_valid_state_table_rows(self):
        rows = (
            (
                "unstaged new candidate",
                valid_input(head_present=False, head_valid=False, candidate_differs=True),
                "pending",
            ),
            (
                "staged or failed publication candidate",
                valid_input(head_present=False, head_valid=False, candidate_differs=True),
                "pending",
            ),
            ("valid HEAD with candidate differences", valid_input(candidate_differs=True), "dirty"),
            ("exact bundled catalog match", valid_input(), "managed"),
            (
                "local customization preserving provenance",
                valid_input(catalog_desired_digest=DIGEST_B),
                "modified",
            ),
            (
                "clean local project",
                valid_input(catalog_provenance=None, catalog_resolves=False, catalog_desired_digest=None),
                "custom",
            ),
        )
        for name, evidence, expected in rows:
            with self.subTest(name=name):
                self.assertEqual(classify_state(evidence), expected)

    def test_invalid_precedes_pending_and_dirty(self):
        for changes in (
            {"input_valid": False, "head_present": False, "head_valid": False, "candidate_differs": True},
            {"input_valid": False, "candidate_differs": True},
            {"head_valid": False, "candidate_differs": True},
        ):
            with self.subTest(changes=changes):
                self.assertEqual(classify_state(valid_input(**changes)), "invalid")

    def test_invalid_digest_or_catalog_evidence_is_not_a_durable_state(self):
        cases = (
            {"metadata_digest": DIGEST_B},
            {"catalog_resolves": False},
            {"catalog_provenance": None, "catalog_resolves": True, "catalog_desired_digest": None},
            {"catalog_desired_digest": None},
        )
        for changes in cases:
            with self.subTest(changes=changes):
                self.assertEqual(classify_state(valid_input(**changes)), "invalid")

    def test_input_record_is_frozen(self):
        evidence = valid_input()
        with self.assertRaises((AttributeError, TypeError)):
            evidence.head_present = False


if __name__ == "__main__":
    unittest.main()
