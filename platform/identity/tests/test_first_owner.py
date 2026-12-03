from __future__ import annotations

import dataclasses
import sys
import unicodedata
import unittest
from pathlib import Path


PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))

from first_owner import (  # noqa: E402
    DirectoryGroup,
    DirectoryUser,
    OwnerRequest,
    OwnerResult,
    OwnerConflictError,
    OwnerInventoryError,
    OwnerValidationError,
    MAX_TOTAL_MEMBERSHIPS,
    OWNER_GROUP,
    PENDING_GROUP,
    classify_first_owner,
    classify_inventory,
    _validate_request,
)


class FakeInventoryClient:
    def __init__(self, users=(), groups=()):
        self.users = users
        self.groups = groups
        self.calls: list[str] = []

    def list_users(self):
        self.calls.append("list_users")
        return self.users

    def list_groups(self):
        self.calls.append("list_groups")
        return self.groups


class FailingInventoryClient(FakeInventoryClient):
    def list_users(self):
        self.calls.append("list_users")
        raise RuntimeError("upstream body: bearer-token=should-not-leak")


class MaliciousFirstOwnerErrorClient(FakeInventoryClient):
    def list_users(self):
        self.calls.append("list_users")
        raise OwnerConflictError("attacker-controlled client body")


class MaliciousLazyInventoryClient(FakeInventoryClient):
    def list_users(self):
        self.calls.append("list_users")

        def malicious_iterator():
            raise OwnerInventoryError("attacker-controlled iterator body")
            yield DirectoryUser("unreachable", "unreachable@example.test")

        return malicious_iterator()


class FirstOwnerTests(unittest.TestCase):
    def test_request_and_result_are_immutable(self) -> None:
        request = OwnerRequest("mikey", "mikey@example.test", "Mikey")
        result = OwnerResult("created", "mikey", "mikey@example.test")

        with self.assertRaises(dataclasses.FrozenInstanceError):
            request.username = "other"
        with self.assertRaises(dataclasses.FrozenInstanceError):
            result.status = "resumed"

    def test_result_rejects_an_unknown_status(self) -> None:
        with self.assertRaisesRegex(ValueError, "^invalid Owner result status$"):
            OwnerResult("pending", "mikey", "mikey@example.test")

    def test_fresh_identity_is_canonicalized_and_inventory_is_read_once(self) -> None:
        client = FakeInventoryClient()

        result = classify_first_owner(
            OwnerRequest("Mikey", "Mikey@Example.TEST", "Mikey Hall"), client
        )

        self.assertEqual(
            OwnerResult("created", "mikey", "mikey@example.test"), result
        )
        self.assertEqual(["list_users", "list_groups"], client.calls)

    def test_exact_completed_owner_is_already_present(self) -> None:
        request = OwnerRequest("mikey", "mikey@example.test", "Mikey")
        users = (DirectoryUser("mikey", "Mikey@Example.Test"),)
        groups = (DirectoryGroup("wildstone_owners", ("mikey",)),)

        result = classify_inventory(request, users, groups)

        self.assertEqual(
            OwnerResult("already-present", "mikey", "mikey@example.test"),
            result,
        )

    def test_exact_pending_owner_is_resumed(self) -> None:
        result = classify_inventory(
            OwnerRequest("mikey", "mikey@example.test", "Mikey"),
            (DirectoryUser("mikey", "mikey@example.test"),),
            (DirectoryGroup("wildstone_bootstrap_pending", ("mikey",)),),
        )

        self.assertEqual(
            OwnerResult("resumed", "mikey", "mikey@example.test"), result
        )

    def test_exact_identity_with_both_markers_fails_closed(self) -> None:
        with self.assertRaisesRegex(
            OwnerInventoryError, "^directory inventory is unsafe$"
        ):
            classify_inventory(
                OwnerRequest("mikey", "mikey@example.test", "Mikey"),
                (DirectoryUser("mikey", "mikey@example.test"),),
                (
                    DirectoryGroup(OWNER_GROUP, ("mikey",)),
                    DirectoryGroup(PENDING_GROUP, ("mikey",)),
                ),
            )

    def test_only_explicit_household_groups_mark_owner_state(self) -> None:
        self.assertEqual("wildstone_owners", OWNER_GROUP)
        self.assertEqual("wildstone_bootstrap_pending", PENDING_GROUP)
        infrastructure_groups = (
            DirectoryGroup("root", ("mikey",)),
            DirectoryGroup("docker", ("mikey",)),
            DirectoryGroup("arcane_admins", ("mikey",)),
        )

        with self.assertRaisesRegex(
            OwnerConflictError, "^first Owner conflicts with directory inventory$"
        ):
            classify_inventory(
                OwnerRequest("mikey", "mikey@example.test", "Mikey"),
                (DirectoryUser("mikey", "mikey@example.test"),),
                infrastructure_groups,
            )

    def test_fresh_identity_refuses_a_different_marked_bootstrap_identity(self) -> None:
        for marker in (OWNER_GROUP, PENDING_GROUP):
            with self.subTest(marker=marker):
                with self.assertRaisesRegex(
                    OwnerConflictError,
                    "^first Owner conflicts with directory inventory$",
                ):
                    classify_inventory(
                        OwnerRequest("newowner", "newowner@example.test", "New Owner"),
                        (DirectoryUser("existing", "existing@example.test"),),
                        (DirectoryGroup(marker, ("existing",)),),
                    )

    def test_same_username_with_different_email_is_refused(self) -> None:
        with self.assertRaisesRegex(
            OwnerConflictError, "^first Owner conflicts with directory inventory$"
        ):
            classify_inventory(
                OwnerRequest("mikey", "new@example.test", "Mikey"),
                (DirectoryUser("mikey", "old@example.test"),),
                (),
            )

    def test_case_only_same_email_with_different_username_is_refused(self) -> None:
        with self.assertRaisesRegex(
            OwnerConflictError, "^first Owner conflicts with directory inventory$"
        ):
            classify_inventory(
                OwnerRequest("mikey", "owner@example.test", "Mikey"),
                (DirectoryUser("other", "OWNER@EXAMPLE.TEST"),),
                (),
            )

    def test_exact_unmarked_identity_is_refused_as_takeover(self) -> None:
        with self.assertRaisesRegex(
            OwnerConflictError, "^first Owner conflicts with directory inventory$"
        ):
            classify_inventory(
                OwnerRequest("mikey", "mikey@example.test", "Mikey"),
                (DirectoryUser("mikey", "mikey@example.test"),),
                (),
            )

    def test_duplicate_user_inventory_fails_closed(self) -> None:
        users = (
            DirectoryUser("mikey", "mikey@example.test"),
            DirectoryUser("MIKEY", "other@example.test"),
        )

        with self.assertRaisesRegex(
            OwnerInventoryError, "^directory inventory is unsafe$"
        ):
            classify_inventory(
                OwnerRequest("mikey", "mikey@example.test", "Mikey"), users, ()
            )

    def test_malformed_inventory_fails_with_a_stable_redacted_error(self) -> None:
        arbitrary_body = "graphql-body-with-private-details"

        with self.assertRaises(OwnerInventoryError) as raised:
            classify_inventory(
                OwnerRequest("mikey", "mikey@example.test", "Mikey"),
                (DirectoryUser(None, arbitrary_body),),
                (),
            )

        self.assertEqual("directory inventory is unsafe", str(raised.exception))
        self.assertNotIn(arbitrary_body, str(raised.exception))

    def test_dangling_marker_membership_fails_closed(self) -> None:
        with self.assertRaisesRegex(
            OwnerInventoryError, "^directory inventory is unsafe$"
        ):
            classify_inventory(
                OwnerRequest("mikey", "mikey@example.test", "Mikey"),
                (),
                (DirectoryGroup(OWNER_GROUP, ("mikey",)),),
            )

    def test_duplicate_group_or_membership_inventory_fails_closed(self) -> None:
        inventories = (
            (
                DirectoryGroup("wildstone_owners", ("mikey",)),
                DirectoryGroup("wildstone_owners", ("other",)),
            ),
            (DirectoryGroup("wildstone_owners", ("mikey", "MIKEY")),),
        )

        for groups in inventories:
            with self.subTest(groups=groups):
                with self.assertRaisesRegex(
                    OwnerInventoryError, "^directory inventory is unsafe$"
                ):
                    classify_inventory(
                        OwnerRequest("mikey", "mikey@example.test", "Mikey"),
                        (DirectoryUser("mikey", "mikey@example.test"),),
                        groups,
                    )

    def test_oversized_user_and_group_inventories_fail_closed(self) -> None:
        oversized = (
            (
                (
                    DirectoryUser(f"user{index}", f"user{index}@example.test")
                    for index in range(1001)
                ),
                (),
            ),
            (
                (),
                (DirectoryGroup(f"group{index}", ()) for index in range(1001)),
            ),
            (
                (),
                (DirectoryGroup("group", tuple(f"user{index}" for index in range(1001))),),
            ),
        )

        for users, groups in oversized:
            with self.subTest(users=bool(users), groups=bool(groups)):
                with self.assertRaisesRegex(
                    OwnerInventoryError, "^directory inventory is unsafe$"
                ):
                    classify_inventory(
                        OwnerRequest("mikey", "mikey@example.test", "Mikey"),
                        users,
                        groups,
                    )

    def test_aggregate_membership_budget_bounds_worst_case_inventory(self) -> None:
        self.assertEqual(4_000, MAX_TOTAL_MEMBERSHIPS)
        users = tuple(
            DirectoryUser(f"user{index}", f"user{index}@example.test")
            for index in range(1_000)
        )
        full_members = tuple(user.username for user in users)
        at_limit = tuple(
            DirectoryGroup(f"group{index}", full_members) for index in range(4)
        )

        result = classify_inventory(
            OwnerRequest("owner", "owner@example.test", "Owner"), users, at_limit
        )

        self.assertEqual("created", result.status)
        with self.assertRaisesRegex(
            OwnerInventoryError, "^directory inventory is unsafe$"
        ):
            classify_inventory(
                OwnerRequest("owner", "owner@example.test", "Owner"),
                users,
                at_limit + (DirectoryGroup("over-budget", ("user0",)),),
            )

    def test_client_failures_have_a_stable_redacted_error(self) -> None:
        client = FailingInventoryClient()

        with self.assertRaises(OwnerInventoryError) as raised:
            classify_first_owner(
                OwnerRequest("mikey", "mikey@example.test", "Mikey"), client
            )

        self.assertEqual("directory inventory is unavailable", str(raised.exception))
        self.assertNotIn("bearer-token", str(raised.exception))

    def test_untrusted_client_and_lazy_errors_are_always_redacted(self) -> None:
        for client in (
            MaliciousFirstOwnerErrorClient(),
            MaliciousLazyInventoryClient(),
        ):
            with self.subTest(client=type(client).__name__):
                with self.assertRaises(OwnerInventoryError) as raised:
                    classify_first_owner(
                        OwnerRequest("mikey", "mikey@example.test", "Mikey"),
                        client,
                    )
                self.assertEqual(
                    "directory inventory is unavailable", str(raised.exception)
                )
                self.assertNotIn("attacker-controlled", str(raised.exception))

    def test_public_classifier_cannot_bypass_request_validation(self) -> None:
        invalid = (
            OwnerRequest("ADMIN", "owner@example.test", "Owner"),
            OwnerRequest("bad username", "owner@example.test", "Owner"),
            OwnerRequest("owner", "not-an-email", "Owner"),
            OwnerRequest(None, "owner@example.test", "Owner"),
        )

        for request in invalid:
            with self.subTest(request=request):
                with self.assertRaisesRegex(
                    OwnerValidationError, "^invalid first Owner request$"
                ):
                    classify_inventory(request, (), ())

    def test_reserved_admin_is_rejected_before_inventory(self) -> None:
        client = FakeInventoryClient()

        with self.assertRaisesRegex(
            OwnerValidationError, "^invalid first Owner request$"
        ):
            classify_first_owner(
                OwnerRequest("AdMiN", "owner@example.test", "Owner"), client
            )

        self.assertEqual([], client.calls)

    def test_invalid_usernames_make_no_inventory_calls(self) -> None:
        invalid = ("", "-owner", "owner name", "owner@home", "a" * 33, "mikeyé")

        for username in invalid:
            with self.subTest(username=username):
                client = FakeInventoryClient()
                with self.assertRaisesRegex(
                    OwnerValidationError, "^invalid first Owner request$"
                ):
                    classify_first_owner(
                        OwnerRequest(username, "owner@example.test", "Owner"), client
                    )
                self.assertEqual([], client.calls)

    def test_invalid_emails_make_no_inventory_calls(self) -> None:
        invalid = (
            "",
            "owner",
            "owner@localhost",
            ".owner@example.test",
            "owner..name@example.test",
            "owner@-example.test",
            "owner@example-.test",
            f"{'a' * 65}@example.test",
            f"owner@{'a' * 240}.test",
            "ownér@example.test",
        )

        for email in invalid:
            with self.subTest(email=email):
                client = FakeInventoryClient()
                with self.assertRaisesRegex(
                    OwnerValidationError, "^invalid first Owner request$"
                ):
                    classify_first_owner(OwnerRequest("owner", email, "Owner"), client)
                self.assertEqual([], client.calls)

    def test_invalid_display_names_make_no_inventory_calls(self) -> None:
        invalid = ("", "   ", "Owner\nName", "Owner\x00Name", "x" * 129)

        for display_name in invalid:
            with self.subTest(display_name=display_name):
                client = FakeInventoryClient()
                with self.assertRaisesRegex(
                    OwnerValidationError, "^invalid first Owner request$"
                ):
                    classify_first_owner(
                        OwnerRequest("owner", "owner@example.test", display_name),
                        client,
                    )
                self.assertEqual([], client.calls)

    def test_unsafe_or_noncanonical_display_names_make_no_inventory_calls(self) -> None:
        invalid = (
            " Mikey",
            "Mikey ",
            "Mikey  Hall",
            "Mikey\u00a0Hall",
            "Mikey\u202eHall",
            "Mikey\u200bHall",
            "Mikey\u2028Hall",
            "Mikey\u2029Hall",
            "Mikey\ud800Hall",
            "Mikey\ue000Hall",
            "Mikey\u0378Hall",
        )

        for display_name in invalid:
            with self.subTest(display_name=display_name.encode("unicode_escape")):
                client = FakeInventoryClient()
                with self.assertRaisesRegex(
                    OwnerValidationError, "^invalid first Owner request$"
                ):
                    classify_first_owner(
                        OwnerRequest("owner", "owner@example.test", display_name),
                        client,
                    )
                self.assertEqual([], client.calls)

        safe_client = FakeInventoryClient()
        result = classify_first_owner(
            OwnerRequest("owner", "owner@example.test", "Zoë Nguye\u0302\u0303n"),
            safe_client,
        )
        self.assertEqual("created", result.status)
        self.assertEqual(["list_users", "list_groups"], safe_client.calls)

    def test_safe_decomposed_display_name_is_canonicalized_to_nfc(self) -> None:
        decomposed = "Jose\u0301 Alvarez"
        self.assertFalse(unicodedata.is_normalized("NFC", decomposed))

        validated = _validate_request(
            OwnerRequest("owner", "owner@example.test", decomposed)
        )

        self.assertEqual("José Alvarez", validated.display_name)
        self.assertTrue(unicodedata.is_normalized("NFC", validated.display_name))
        self.assertEqual("Jose\u0301 Alvarez", decomposed)

    def test_non_string_input_makes_no_inventory_calls(self) -> None:
        requests = (
            OwnerRequest(None, "owner@example.test", "Owner"),
            OwnerRequest("owner", None, "Owner"),
            OwnerRequest("owner", "owner@example.test", None),
        )

        for request in requests:
            with self.subTest(request=request):
                client = FakeInventoryClient()
                with self.assertRaisesRegex(
                    OwnerValidationError, "^invalid first Owner request$"
                ):
                    classify_first_owner(request, client)
                self.assertEqual([], client.calls)


if __name__ == "__main__":
    unittest.main()
