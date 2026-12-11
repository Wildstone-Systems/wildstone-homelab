import unittest

from catalog.publication import CustodyAction
from catalog.state import CatalogProvenance, StateInput, StateResult, classify_state


DIGEST_A = "a" * 64
DIGEST_B = "b" * 64
PROVENANCE = CatalogProvenance("example-app", "1", "c" * 64)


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
    def test_five_distinct_valid_state_table_rows(self):
        rows = (
            (
                "new candidate without valid HEAD",
                valid_input(
                    head_present=False,
                    head_valid=False,
                    candidate_differs=True,
                    catalog_provenance=None,
                    catalog_resolves=False,
                    metadata_digest=None,
                    head_digest=None,
                    catalog_desired_digest=None,
                ),
                StateResult.PENDING,
            ),
            (
                "valid HEAD with candidate differences",
                valid_input(candidate_differs=True),
                StateResult.DIRTY,
            ),
            ("exact bundled catalog match", valid_input(), StateResult.MANAGED),
            (
                "local customization preserving provenance",
                valid_input(catalog_desired_digest=DIGEST_B),
                StateResult.MODIFIED,
            ),
            (
                "clean local project",
                valid_input(catalog_provenance=None, catalog_resolves=False, catalog_desired_digest=None),
                StateResult.CUSTOM,
            ),
        )
        for name, evidence, expected in rows:
            with self.subTest(name=name):
                self.assertIs(classify_state(evidence), expected)

    def test_pending_accepts_only_coherent_validated_candidate_provenance(self):
        pending = {
            "head_present": False,
            "head_valid": False,
            "candidate_differs": True,
            "metadata_digest": None,
            "head_digest": None,
        }
        valid_cases = (
            {
                **pending,
                "catalog_provenance": PROVENANCE,
                "catalog_resolves": True,
                "catalog_desired_digest": DIGEST_A,
            },
            {
                **pending,
                "catalog_provenance": None,
                "catalog_resolves": False,
                "catalog_desired_digest": None,
            },
        )
        for changes in valid_cases:
            with self.subTest(valid=changes):
                self.assertIs(classify_state(valid_input(**changes)), StateResult.PENDING)

        invalid_cases = (
            {
                **pending,
                "catalog_provenance": (),
                "catalog_resolves": True,
                "catalog_desired_digest": DIGEST_A,
            },
            {
                **pending,
                "catalog_provenance": CatalogProvenance("example-app", "1", "C" * 64),
                "catalog_resolves": True,
                "catalog_desired_digest": DIGEST_A,
            },
            {
                **pending,
                "catalog_provenance": PROVENANCE,
                "catalog_resolves": True,
                "catalog_desired_digest": "a",
            },
        )
        for changes in invalid_cases:
            with self.subTest(invalid=changes):
                self.assertIs(classify_state(valid_input(**changes)), StateResult.INVALID)

    def test_invalid_precedes_pending_and_dirty(self):
        for changes in (
            {
                "input_valid": False,
                "head_present": False,
                "head_valid": False,
                "candidate_differs": True,
                "catalog_provenance": None,
                "catalog_resolves": False,
                "metadata_digest": None,
                "head_digest": None,
                "catalog_desired_digest": None,
            },
            {"input_valid": False, "candidate_differs": True},
            {"head_valid": False, "candidate_differs": True},
        ):
            with self.subTest(changes=changes):
                self.assertIs(classify_state(valid_input(**changes)), StateResult.INVALID)

    def test_invalid_digest_or_catalog_evidence_is_not_a_durable_state(self):
        cases = (
            {"metadata_digest": DIGEST_B},
            {"catalog_resolves": False},
            {"catalog_provenance": None, "catalog_resolves": True, "catalog_desired_digest": None},
            {"catalog_desired_digest": None},
        )
        for changes in cases:
            with self.subTest(changes=changes):
                self.assertIs(classify_state(valid_input(**changes)), StateResult.INVALID)

    def test_public_boundary_rejects_hostile_outer_nested_and_scalar_subclasses_without_invocation(self):
        calls = {"outer": 0, "nested": 0, "string": 0}

        class HostileInput(StateInput):
            def __getattribute__(self, name):
                if name not in {"__class__"}:
                    calls["outer"] += 1
                    raise AssertionError("hostile outer getter invoked")
                return super().__getattribute__(name)

        class HostileProvenance(CatalogProvenance):
            def __getattribute__(self, name):
                if name not in {"__class__"}:
                    calls["nested"] += 1
                    raise AssertionError("hostile nested getter invoked")
                return super().__getattribute__(name)

        class HostileString(str):
            def __eq__(self, other):
                calls["string"] += 1
                raise AssertionError("hostile string equality invoked")

            def __str__(self):
                calls["string"] += 1
                raise AssertionError("hostile string conversion invoked")

            __hash__ = str.__hash__

        hostile_outer = HostileInput(**valid_input().__dict__)
        self.assertIs(classify_state(hostile_outer), StateResult.INVALID)
        self.assertEqual(0, calls["outer"])

        hostile_nested = valid_input(catalog_provenance=HostileProvenance(
            "example-app", "1", "c" * 64,
        ))
        self.assertIs(classify_state(hostile_nested), StateResult.INVALID)
        self.assertEqual(0, calls["nested"])

        for field in ("metadata_digest", "head_digest", "catalog_desired_digest"):
            with self.subTest(field=field):
                self.assertIs(
                    classify_state(valid_input(**{field: HostileString(DIGEST_A)})),
                    StateResult.INVALID,
                )
        self.assertEqual(0, calls["string"])

    def test_malformed_scalar_types_fail_closed(self):
        calls = {"bool": 0}

        class BoolLike(int):
            def __bool__(self):
                calls["bool"] += 1
                raise AssertionError("hostile boolean conversion invoked")

            def __eq__(self, other):
                calls["bool"] += 1
                raise AssertionError("hostile boolean equality invoked")

            __hash__ = int.__hash__

        class StringSubclass(str):
            pass

        cases = (
            {"head_present": "yes"},
            {"head_present": BoolLike(1)},
            {"head_valid": 1},
            {"candidate_differs": 0},
            {"catalog_resolves": "true"},
            {"input_valid": 1},
            {"metadata_digest": "a"},
            {"metadata_digest": StringSubclass(DIGEST_A)},
            {"head_digest": "a"},
            {"catalog_desired_digest": "a"},
            {"catalog_provenance": ()},
            {"catalog_provenance": CatalogProvenance("Example", "1", "c" * 64)},
            {"catalog_provenance": CatalogProvenance("example-app", "01", "c" * 64)},
            {"catalog_provenance": CatalogProvenance("example-app", "1", "C" * 64)},
        )
        for changes in cases:
            with self.subTest(changes=changes):
                self.assertIs(classify_state(valid_input(**changes)), StateResult.INVALID)
        self.assertEqual(0, calls["bool"])

    def test_contradictory_head_and_catalog_combinations_fail_closed(self):
        cases = (
            {"head_present": False, "head_valid": True},
            {"head_present": False, "head_valid": False, "candidate_differs": False},
            {
                "head_present": False,
                "head_valid": False,
                "candidate_differs": True,
                "metadata_digest": None,
                "head_digest": None,
                "catalog_resolves": False,
            },
            {"catalog_provenance": None, "catalog_resolves": True, "catalog_desired_digest": None},
            {"catalog_provenance": None, "catalog_resolves": False},
        )
        for changes in cases:
            with self.subTest(changes=changes):
                self.assertIs(classify_state(valid_input(**changes)), StateResult.INVALID)

    def test_classifier_returns_only_closed_state_members(self):
        result = classify_state(valid_input())
        self.assertIsInstance(result, StateResult)
        self.assertEqual(
            {member.value for member in StateResult},
            {"invalid", "pending", "dirty", "managed", "modified", "custom"},
        )

    def test_input_records_are_frozen(self):
        evidence = valid_input()
        with self.assertRaises((AttributeError, TypeError)):
            evidence.head_present = False
        with self.assertRaises((AttributeError, TypeError)):
            PROVENANCE.project_id = "changed"

    def test_custody_actions_are_closed_ephemeral_intent_not_states(self):
        self.assertEqual(
            {member.value for member in CustodyAction},
            {"publish", "adopt", "reset"},
        )
        self.assertTrue(
            {member.value for member in CustodyAction}.isdisjoint(
                member.value for member in StateResult
            )
        )


if __name__ == "__main__":
    unittest.main()
