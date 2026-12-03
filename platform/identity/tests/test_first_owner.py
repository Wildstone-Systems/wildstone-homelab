from __future__ import annotations

import dataclasses
import contextlib
import hashlib
import inspect
import io
import json
import os
import subprocess
import sys
import tempfile
import termios
import unicodedata
import unittest
from unittest import mock
from pathlib import Path


PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))

import first_owner as first_owner_module  # noqa: E402
from first_owner import (  # noqa: E402
    DirectoryGroup,
    DirectoryUser,
    OwnerRequest,
    OwnerResult,
    OwnerConflictError,
    OwnerInventoryError,
    OwnerProvisioningError,
    OwnerValidationError,
    MAX_TOTAL_MEMBERSHIPS,
    PASSWORD_SETTER_ARGV,
    password_setter_argv,
    LLDAPHTTPClient,
    build_parser,
    main,
    read_bind_secret,
    run_password_setter,
    OWNER_GROUP,
    PENDING_GROUP,
    classify_first_owner,
    classify_inventory,
    provision_first_owner,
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
        request = OwnerRequest("testowner", "owner@example.test", "Testowner")
        result = OwnerResult("created", "testowner", "owner@example.test")

        with self.assertRaises(dataclasses.FrozenInstanceError):
            request.username = "other"
        with self.assertRaises(dataclasses.FrozenInstanceError):
            result.status = "resumed"

    def test_result_rejects_an_unknown_status(self) -> None:
        with self.assertRaisesRegex(ValueError, "^invalid Owner result status$"):
            OwnerResult("pending", "testowner", "owner@example.test")

    def test_fresh_identity_is_canonicalized_and_inventory_is_read_once(self) -> None:
        client = FakeInventoryClient()

        result = classify_first_owner(
            OwnerRequest("Testowner", "OWNER@Example.TEST", "Test Owner"), client
        )

        self.assertEqual(
            OwnerResult("created", "testowner", "owner@example.test"), result
        )
        self.assertEqual(["list_users", "list_groups"], client.calls)

    def test_exact_completed_owner_is_already_present(self) -> None:
        request = OwnerRequest("testowner", "owner@example.test", "Testowner")
        users = (DirectoryUser("testowner", "OWNER@Example.Test"),)
        groups = (DirectoryGroup("wildstone_owners", ("testowner",)),)

        result = classify_inventory(request, users, groups)

        self.assertEqual(
            OwnerResult("already-present", "testowner", "owner@example.test"),
            result,
        )

    def test_exact_pending_owner_is_resumed(self) -> None:
        result = classify_inventory(
            OwnerRequest("testowner", "owner@example.test", "Testowner"),
            (DirectoryUser("testowner", "owner@example.test"),),
            (DirectoryGroup("wildstone_bootstrap_pending", ("testowner",)),),
        )

        self.assertEqual(
            OwnerResult("resumed", "testowner", "owner@example.test"), result
        )

    def test_exact_identity_with_both_markers_fails_closed(self) -> None:
        with self.assertRaisesRegex(
            OwnerInventoryError, "^directory inventory is unsafe$"
        ):
            classify_inventory(
                OwnerRequest("testowner", "owner@example.test", "Testowner"),
                (DirectoryUser("testowner", "owner@example.test"),),
                (
                    DirectoryGroup(OWNER_GROUP, ("testowner",)),
                    DirectoryGroup(PENDING_GROUP, ("testowner",)),
                ),
            )

    def test_only_explicit_household_groups_mark_owner_state(self) -> None:
        self.assertEqual("wildstone_owners", OWNER_GROUP)
        self.assertEqual("wildstone_bootstrap_pending", PENDING_GROUP)
        infrastructure_groups = (
            DirectoryGroup("root", ("testowner",)),
            DirectoryGroup("docker", ("testowner",)),
            DirectoryGroup("arcane_admins", ("testowner",)),
        )

        with self.assertRaisesRegex(
            OwnerConflictError, "^first Owner conflicts with directory inventory$"
        ):
            classify_inventory(
                OwnerRequest("testowner", "owner@example.test", "Testowner"),
                (DirectoryUser("testowner", "owner@example.test"),),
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
                OwnerRequest("testowner", "new@example.test", "Testowner"),
                (DirectoryUser("testowner", "old@example.test"),),
                (),
            )

    def test_case_only_same_email_with_different_username_is_refused(self) -> None:
        with self.assertRaisesRegex(
            OwnerConflictError, "^first Owner conflicts with directory inventory$"
        ):
            classify_inventory(
                OwnerRequest("testowner", "owner@example.test", "Testowner"),
                (DirectoryUser("other", "OWNER@EXAMPLE.TEST"),),
                (),
            )

    def test_exact_unmarked_identity_is_refused_as_takeover(self) -> None:
        with self.assertRaisesRegex(
            OwnerConflictError, "^first Owner conflicts with directory inventory$"
        ):
            classify_inventory(
                OwnerRequest("testowner", "owner@example.test", "Testowner"),
                (DirectoryUser("testowner", "owner@example.test"),),
                (),
            )

    def test_duplicate_user_inventory_fails_closed(self) -> None:
        users = (
            DirectoryUser("testowner", "owner@example.test"),
            DirectoryUser("TESTOWNER", "other@example.test"),
        )

        with self.assertRaisesRegex(
            OwnerInventoryError, "^directory inventory is unsafe$"
        ):
            classify_inventory(
                OwnerRequest("testowner", "owner@example.test", "Testowner"), users, ()
            )

    def test_malformed_inventory_fails_with_a_stable_redacted_error(self) -> None:
        arbitrary_body = "graphql-body-with-private-details"

        with self.assertRaises(OwnerInventoryError) as raised:
            classify_inventory(
                OwnerRequest("testowner", "owner@example.test", "Testowner"),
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
                OwnerRequest("testowner", "owner@example.test", "Testowner"),
                (),
                (DirectoryGroup(OWNER_GROUP, ("testowner",)),),
            )

    def test_duplicate_group_or_membership_inventory_fails_closed(self) -> None:
        inventories = (
            (
                DirectoryGroup("wildstone_owners", ("testowner",)),
                DirectoryGroup("wildstone_owners", ("other",)),
            ),
            (DirectoryGroup("wildstone_owners", ("testowner", "TESTOWNER")),),
        )

        for groups in inventories:
            with self.subTest(groups=groups):
                with self.assertRaisesRegex(
                    OwnerInventoryError, "^directory inventory is unsafe$"
                ):
                    classify_inventory(
                        OwnerRequest("testowner", "owner@example.test", "Testowner"),
                        (DirectoryUser("testowner", "owner@example.test"),),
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
                        OwnerRequest("testowner", "owner@example.test", "Testowner"),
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
                OwnerRequest("testowner", "owner@example.test", "Testowner"), client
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
                        OwnerRequest("testowner", "owner@example.test", "Testowner"),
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
        invalid = ("", "-owner", "owner name", "owner@home", "a" * 33, "testowneré")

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
            " Testowner",
            "Testowner ",
            "Testowner  Hall",
            "Testowner\u00a0Hall",
            "Testowner\u202eHall",
            "Testowner\u200bHall",
            "Testowner\u2028Hall",
            "Testowner\u2029Hall",
            "Testowner\ud800Hall",
            "Testowner\ue000Hall",
            "Testowner\u0378Hall",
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


class ProvisioningClient(FakeInventoryClient):
    def __init__(self, users=(), groups=()):
        super().__init__(list(users), list(groups))

    def create_group(self, name):
        self.calls.append(f"create_group:{name}")
        self.groups.append(DirectoryGroup(name, ()))

    def create_user(self, request):
        self.calls.append(f"create_user:{request.username}")
        self.users.append(DirectoryUser(request.username, request.email))

    def add_user_to_group(self, username, group):
        self.calls.append(f"add:{group}")
        self.groups = [
            DirectoryGroup(item.name, item.members + (username,)) if item.name == group else item
            for item in self.groups
        ]

    def remove_user_from_group(self, username, group):
        self.calls.append(f"remove:{group}")
        self.groups = [
            DirectoryGroup(item.name, tuple(m for m in item.members if m != username)) if item.name == group else item
            for item in self.groups
        ]

    def delete_user(self, username):
        self.calls.append(f"delete_user:{username}")
        self.users = [item for item in self.users if item.username != username]

    def authenticate(self, username, password):
        self.calls.append(f"authenticate:{username}")
        return True


class FailingProvisioningClient(ProvisioningClient):
    def __init__(self, *args, fail_at=None, auth=True, **kwargs):
        super().__init__(*args, **kwargs)
        self.fail_at = fail_at
        self.auth_result = auth

    def _fail(self, name):
        if self.fail_at == name:
            raise RuntimeError("hostile bearer password response")

    def create_group(self, name):
        self._fail(f"create_group:{name}")
        return super().create_group(name)

    def create_user(self, request):
        self._fail("create_user")
        return super().create_user(request)

    def add_user_to_group(self, username, group):
        self._fail(f"add:{group}")
        return super().add_user_to_group(username, group)

    def remove_user_from_group(self, username, group):
        self._fail(f"remove:{group}")
        return super().remove_user_from_group(username, group)

    def delete_user(self, username):
        self._fail("delete_user")
        return super().delete_user(username)

    def authenticate(self, username, password):
        self.calls.append(f"authenticate:{username}")
        self._fail("authenticate")
        return self.auth_result


class FirstOwnerProvisioningTests(unittest.TestCase):
    def test_password_setter_allows_one_valid_isolated_container_name(self) -> None:
        argv = password_setter_argv("wildstone-identity-smoke-0123456789abcdef-lldap")
        self.assertEqual(argv[:3], ("docker", "exec", "-i"))
        self.assertEqual(argv[3], "wildstone-identity-smoke-0123456789abcdef-lldap")
        self.assertEqual(argv[4:], PASSWORD_SETTER_ARGV[4:])
        for invalid in ("", "-bad", "bad/name", "bad name", "a" * 129):
            with self.subTest(invalid=invalid):
                with self.assertRaises(OwnerValidationError):
                    password_setter_argv(invalid)

    def setUp(self) -> None:
        patcher = mock.patch(
            "first_owner._owner_transition_lock",
            return_value=contextlib.nullcontext(),
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_invalid_direct_request_has_no_lock_or_external_side_effects(self) -> None:
        client = mock.Mock()
        password_reader = mock.Mock()
        command_runner = mock.Mock()
        with mock.patch("first_owner._owner_transition_lock") as transition_lock:
            with self.assertRaisesRegex(
                OwnerValidationError, "^invalid first Owner request$"
            ):
                provision_first_owner(
                    OwnerRequest("bad username", "owner@example.test", "Owner"),
                    client,
                    password_reader,
                    command_runner,
                )

        transition_lock.assert_not_called()
        client.assert_not_called()
        self.assertEqual([], client.mock_calls)
        password_reader.assert_not_called()
        command_runner.assert_not_called()

    def test_reservation_is_created_before_user(self) -> None:
        client = ProvisioningClient()
        digest = hashlib.sha256(b"testowner\0owner@example.test").hexdigest()
        reservation = f"wildstone_bootstrap_reservation_{digest}"

        provision_first_owner(
            OwnerRequest("testowner", "owner@example.test", "Testowner"), client,
            lambda: "pw", lambda argv, data: None,
        )

        self.assertLess(
            client.calls.index(f"create_group:{reservation}"),
            client.calls.index("create_user:testowner"),
        )

    def test_reservation_is_reinventoried_before_user_creation(self) -> None:
        client = ProvisioningClient()
        digest = hashlib.sha256(b"testowner\0owner@example.test").hexdigest()
        reservation = f"wildstone_bootstrap_reservation_{digest}"

        provision_first_owner(
            OwnerRequest("testowner", "owner@example.test", "Testowner"), client,
            lambda: "pw", lambda argv, data: None,
        )

        reservation_index = client.calls.index(f"create_group:{reservation}")
        self.assertEqual(
            ["list_users", "list_groups"],
            client.calls[reservation_index + 1:reservation_index + 3],
        )
        self.assertLess(
            reservation_index + 2, client.calls.index("create_user:testowner")
        )

    def test_process_death_after_create_resumes_reserved_identity(self) -> None:
        digest = hashlib.sha256(b"testowner\0owner@example.test").hexdigest()
        reservation = f"wildstone_bootstrap_reservation_{digest}"
        client = ProvisioningClient(
            (DirectoryUser("testowner", "owner@example.test"),),
            (
                DirectoryGroup(OWNER_GROUP, ()),
                DirectoryGroup(PENDING_GROUP, ()),
                DirectoryGroup(reservation, ()),
            ),
        )

        result = provision_first_owner(
            OwnerRequest("testowner", "owner@example.test", "Testowner"), client,
            lambda: "pw", lambda argv, data: None,
        )

        self.assertEqual("resumed", result.status)
        self.assertNotIn("create_user:testowner", client.calls)
        self.assertIn(f"add:{PENDING_GROUP}", client.calls)
        self.assertNotIn("delete_user:testowner", client.calls)

    def test_foreign_or_multiple_reservations_refuse_before_mutation(self) -> None:
        expected = "wildstone_bootstrap_reservation_" + hashlib.sha256(
            b"testowner\0owner@example.test"
        ).hexdigest()
        foreign = "wildstone_bootstrap_reservation_" + hashlib.sha256(
            b"other\0other@example.test"
        ).hexdigest()
        for reservations in ((foreign,), (expected, foreign)):
            with self.subTest(count=len(reservations)):
                client = ProvisioningClient(
                    (), tuple(DirectoryGroup(name, ()) for name in reservations)
                )
                with self.assertRaises(OwnerConflictError):
                    provision_first_owner(
                        OwnerRequest("testowner", "owner@example.test", "Testowner"), client,
                        lambda: self.fail("password read"),
                        lambda argv, data: self.fail("setter ran"),
                    )
                self.assertEqual(["list_users", "list_groups"], client.calls)

    def test_reserved_rerun_pending_failure_never_deletes_preexisting_user(self) -> None:
        reservation = "wildstone_bootstrap_reservation_" + hashlib.sha256(
            b"testowner\0owner@example.test"
        ).hexdigest()
        client = FailingProvisioningClient(
            (DirectoryUser("testowner", "owner@example.test"),),
            (
                DirectoryGroup(OWNER_GROUP, ()),
                DirectoryGroup(PENDING_GROUP, ()),
                DirectoryGroup(reservation, ()),
            ),
            fail_at=f"add:{PENDING_GROUP}",
        )

        with self.assertRaisesRegex(
            OwnerProvisioningError,
            "^manual recovery required for incomplete bootstrap user$",
        ):
            provision_first_owner(
                OwnerRequest("testowner", "owner@example.test", "Testowner"), client,
                lambda: self.fail("password read"),
                lambda argv, data: self.fail("setter ran"),
            )

        self.assertEqual(
            [DirectoryUser("testowner", "owner@example.test")], client.users
        )
        self.assertNotIn("delete_user:testowner", client.calls)

    def test_fresh_creation_finishes_with_exact_owner_state(self) -> None:
        client = ProvisioningClient()
        password_reads = []
        commands = []

        result = provision_first_owner(
            OwnerRequest("Testowner", "OWNER@Example.TEST", "Test Owner"),
            client,
            lambda: password_reads.append(True) or "human-password",
            lambda argv, data: commands.append((argv, data)),
        )

        self.assertEqual(OwnerResult("created", "testowner", "owner@example.test"), result)
        self.assertEqual(1, len(password_reads))
        self.assertEqual(1, len(commands))
        self.assertEqual(
            [
                "list_users", "list_groups",
                f"create_group:{OWNER_GROUP}", f"create_group:{PENDING_GROUP}",
                "create_group:wildstone_bootstrap_reservation_"
                + hashlib.sha256(b"testowner\0owner@example.test").hexdigest(),
                "list_users", "list_groups",
                "create_user:testowner", f"add:{PENDING_GROUP}",
                "list_users", "list_groups",
                "authenticate:testowner", f"add:{OWNER_GROUP}",
                "list_users", "list_groups", f"remove:{PENDING_GROUP}",
                "list_users", "list_groups",
            ],
            client.calls,
        )

    def test_password_reset_payload_contains_only_username_and_human_password(self) -> None:
        client = ProvisioningClient()
        commands = []

        provision_first_owner(
            OwnerRequest("testowner", "owner@example.test", "Testowner"), client,
            lambda: "human-password",
            lambda argv, data: commands.append((argv, data)),
        )

        self.assertEqual(
            [(PASSWORD_SETTER_ARGV, b"testowner\nhuman-password")], commands
        )

    def test_completed_rerun_is_zero_mutation_and_never_reads_password(self) -> None:
        client = ProvisioningClient(
            (DirectoryUser("testowner", "owner@example.test"),),
            (DirectoryGroup(OWNER_GROUP, ("testowner",)), DirectoryGroup(PENDING_GROUP, ())),
        )
        result = provision_first_owner(
            OwnerRequest("testowner", "owner@example.test", "Testowner"), client,
            lambda: self.fail("password was read"),
            lambda argv, data: self.fail("command ran"),
        )
        self.assertEqual("already-present", result.status)
        self.assertEqual(["list_users", "list_groups"], client.calls)

    def test_pending_identity_resumes_without_duplicate_user(self) -> None:
        client = ProvisioningClient(
            (DirectoryUser("testowner", "owner@example.test"),),
            (DirectoryGroup(OWNER_GROUP, ()), DirectoryGroup(PENDING_GROUP, ("testowner",))),
        )
        result = provision_first_owner(
            OwnerRequest("testowner", "owner@example.test", "Testowner"), client,
            lambda: "pw", lambda argv, data: None,
        )
        self.assertEqual("resumed", result.status)
        self.assertNotIn("create_user:testowner", client.calls)

    def test_dual_marker_crash_state_authenticates_then_removes_pending(self) -> None:
        client = ProvisioningClient(
            (DirectoryUser("testowner", "owner@example.test"),),
            (DirectoryGroup(OWNER_GROUP, ("testowner",)), DirectoryGroup(PENDING_GROUP, ("testowner",))),
        )
        result = provision_first_owner(
            OwnerRequest("testowner", "owner@example.test", "Testowner"), client,
            lambda: "pw", lambda argv, data: self.fail("password reset repeated"),
        )
        self.assertEqual("resumed", result.status)
        self.assertLess(client.calls.index("authenticate:testowner"), client.calls.index(f"remove:{PENDING_GROUP}"))

    def test_conflicts_refuse_before_any_mutation_or_password_read(self) -> None:
        conflicts = (
            (DirectoryUser("testowner", "old@example.test"),),
            (DirectoryUser("other", "owner@example.test"),),
            (DirectoryUser("testowner", "owner@example.test"),),
        )
        for users in conflicts:
            with self.subTest(users=users):
                client = ProvisioningClient(users, ())
                with self.assertRaises(OwnerConflictError):
                    provision_first_owner(
                        OwnerRequest("testowner", "owner@example.test", "Testowner"), client,
                        lambda: self.fail("password read"), lambda a, d: self.fail("command"),
                    )
                self.assertEqual(["list_users", "list_groups"], client.calls)

    def test_group_failure_happens_before_user_creation(self) -> None:
        client = FailingProvisioningClient(fail_at=f"create_group:{PENDING_GROUP}")
        with self.assertRaises(OwnerProvisioningError):
            provision_first_owner(OwnerRequest("testowner", "owner@example.test", "Testowner"), client, lambda: "pw", lambda a, d: None)
        self.assertNotIn("create_user:testowner", client.calls)
        self.assertEqual([], client.users)

    def test_create_failure_never_reports_success(self) -> None:
        client = FailingProvisioningClient(fail_at="create_user")
        with self.assertRaisesRegex(OwnerProvisioningError, "^Owner creation failed$"):
            provision_first_owner(OwnerRequest("testowner", "owner@example.test", "Testowner"), client, lambda: "pw", lambda a, d: None)
        self.assertEqual([], client.users)

    def test_create_lost_response_adds_pending_before_password_and_owner(self) -> None:
        class LostCreateResponseClient(ProvisioningClient):
            def create_user(self, owner):
                super().create_user(owner)
                raise RuntimeError("transport failed after commit")

        client = LostCreateResponseClient()
        transition_calls = []

        result = provision_first_owner(
            OwnerRequest("testowner", "owner@example.test", "Testowner"), client,
            lambda: "pw",
            lambda argv, data: transition_calls.append(tuple(client.calls)),
        )

        self.assertEqual("resumed", result.status)
        self.assertEqual(1, client.calls.count(f"add:{PENDING_GROUP}"))
        self.assertIn(f"add:{PENDING_GROUP}", transition_calls[0])
        self.assertLess(
            client.calls.index(f"add:{PENDING_GROUP}"),
            client.calls.index(f"add:{OWNER_GROUP}"),
        )

    def test_create_and_pending_lost_responses_resume_exact_pending_state(self) -> None:
        class DoubleLostResponseClient(ProvisioningClient):
            def create_user(self, owner):
                super().create_user(owner)
                raise RuntimeError("create response lost")

            def add_user_to_group(self, username, group):
                super().add_user_to_group(username, group)
                if group == PENDING_GROUP and self.calls.count(f"add:{group}") == 1:
                    raise RuntimeError("pending response lost")

        client = DoubleLostResponseClient()

        result = provision_first_owner(
            OwnerRequest("testowner", "owner@example.test", "Testowner"), client,
            lambda: "pw", lambda argv, data: None,
        )

        self.assertEqual("resumed", result.status)
        self.assertNotIn("delete_user:testowner", client.calls)

    def test_pending_add_lost_response_resumes_committed_marker(self) -> None:
        class LostResponseClient(ProvisioningClient):
            def add_user_to_group(self, username, group):
                super().add_user_to_group(username, group)
                if group == PENDING_GROUP and self.calls.count(f"add:{group}") == 1:
                    raise RuntimeError("transport failed after commit")

        client = LostResponseClient()

        result = provision_first_owner(
            OwnerRequest("testowner", "owner@example.test", "Testowner"), client,
            lambda: "pw", lambda argv, data: None,
        )

        self.assertEqual("resumed", result.status)
        self.assertEqual(
            [DirectoryUser("testowner", "owner@example.test")], client.users
        )
        self.assertNotIn("delete_user:testowner", client.calls)
        self.assertIn("testowner", next(g.members for g in client.groups if g.name == OWNER_GROUP))
        self.assertNotIn(
            "testowner", next(g.members for g in client.groups if g.name == PENDING_GROUP)
        )

    def test_pending_add_reinventory_failure_requires_manual_recovery_without_delete(self) -> None:
        class ReinventoryFailureClient(FailingProvisioningClient):
            def __init__(self):
                super().__init__(fail_at=f"add:{PENDING_GROUP}")
                self.user_reads = 0

            def list_users(self):
                self.user_reads += 1
                if self.user_reads == 3:
                    raise RuntimeError("inventory transport failure")
                return super().list_users()

        client = ReinventoryFailureClient()

        with self.assertRaisesRegex(
            OwnerProvisioningError,
            "^manual recovery required for incomplete bootstrap user$",
        ):
            provision_first_owner(
                OwnerRequest("testowner", "owner@example.test", "Testowner"), client,
                lambda: self.fail("password read"),
                lambda argv, data: self.fail("setter ran"),
            )

        self.assertEqual([DirectoryUser("testowner", "owner@example.test")], client.users)
        self.assertNotIn("delete_user:testowner", client.calls)

    def test_pending_add_ambiguous_reinventory_never_deletes_marked_user(self) -> None:
        class UnexpectedOwnerCommitClient(ProvisioningClient):
            def add_user_to_group(self, username, group):
                if group == PENDING_GROUP:
                    super().add_user_to_group(username, OWNER_GROUP)
                    raise RuntimeError("unexpected server-side mutation")
                return super().add_user_to_group(username, group)

        client = UnexpectedOwnerCommitClient()

        with self.assertRaisesRegex(
            OwnerProvisioningError,
            "^manual recovery required for incomplete bootstrap user$",
        ):
            provision_first_owner(
                OwnerRequest("testowner", "owner@example.test", "Testowner"), client,
                lambda: self.fail("password read"),
                lambda argv, data: self.fail("setter ran"),
            )

        self.assertEqual([DirectoryUser("testowner", "owner@example.test")], client.users)
        self.assertNotIn("delete_user:testowner", client.calls)
        self.assertIn("testowner", next(g.members for g in client.groups if g.name == OWNER_GROUP))

    def test_pending_add_replacement_race_never_deletes_user(self) -> None:
        class ReplacementRaceClient(ProvisioningClient):
            def add_user_to_group(self, username, group):
                if group == PENDING_GROUP:
                    self.calls.append(f"add:{group}")
                    self.users = [DirectoryUser(username, "replacement@example.test")]
                    raise RuntimeError("response lost after replacement")
                return super().add_user_to_group(username, group)

        client = ReplacementRaceClient()
        with self.assertRaisesRegex(
            OwnerProvisioningError,
            "^manual recovery required for incomplete bootstrap user$",
        ):
            provision_first_owner(
                OwnerRequest("testowner", "owner@example.test", "Testowner"), client,
                lambda: self.fail("password read"), lambda a, d: self.fail("setter ran"),
            )
        self.assertNotIn("delete_user:testowner", client.calls)

    def test_pending_add_failure_preserves_user_and_reservation_for_safe_rerun(self) -> None:
        client = FailingProvisioningClient(fail_at=f"add:{PENDING_GROUP}")
        with self.assertRaisesRegex(
            OwnerProvisioningError,
            "^manual recovery required for incomplete bootstrap user$",
        ):
            provision_first_owner(
                OwnerRequest("testowner", "owner@example.test", "Testowner"), client,
                lambda: self.fail("password read"), lambda a, d: self.fail("setter ran"),
            )
        self.assertEqual(
            [DirectoryUser("testowner", "owner@example.test")], client.users
        )
        self.assertNotIn("delete_user:testowner", client.calls)

    def test_pending_failure_never_invokes_available_delete_hook(self) -> None:
        class DeleteTrapClient(FailingProvisioningClient):
            def delete_user(self, username):
                self.calls.append(f"delete_user:{username}")
                raise RuntimeError("hostile response")

        client = DeleteTrapClient(fail_at=f"add:{PENDING_GROUP}")
        with self.assertRaisesRegex(
            OwnerProvisioningError,
            "^manual recovery required for incomplete bootstrap user$",
        ):
            provision_first_owner(
                OwnerRequest("testowner", "owner@example.test", "Testowner"), client,
                lambda: self.fail("password read"), lambda a, d: self.fail("setter ran"),
            )
        self.assertEqual([DirectoryUser("testowner", "owner@example.test")], client.users)
        self.assertNotIn("delete_user:testowner", client.calls)
        self.assertNotIn("authenticate:testowner", client.calls)

    def test_password_and_auth_failures_leave_pending_and_never_add_owner(self) -> None:
        for stage in ("password", "authenticate"):
            with self.subTest(stage=stage):
                client = FailingProvisioningClient()
                runner = (lambda a, d: (_ for _ in ()).throw(RuntimeError("password secret"))) if stage == "password" else (lambda a, d: None)
                if stage == "authenticate":
                    client.auth_result = False
                with self.assertRaises(OwnerProvisioningError) as raised:
                    provision_first_owner(OwnerRequest("testowner", "owner@example.test", "Testowner"), client, lambda: "pw", runner)
                self.assertNotIn("password secret", str(raised.exception))
                self.assertNotIn(f"add:{OWNER_GROUP}", client.calls)
                self.assertIn("testowner", next(g.members for g in client.groups if g.name == PENDING_GROUP))

    def test_owner_add_failure_remains_pending(self) -> None:
        client = FailingProvisioningClient(fail_at=f"add:{OWNER_GROUP}")
        with self.assertRaises(OwnerProvisioningError):
            provision_first_owner(OwnerRequest("testowner", "owner@example.test", "Testowner"), client, lambda: "pw", lambda a, d: None)
        self.assertIn("testowner", next(g.members for g in client.groups if g.name == PENDING_GROUP))
        self.assertNotIn(f"remove:{PENDING_GROUP}", client.calls)

    def test_remove_failure_leaves_dual_marker_resumable(self) -> None:
        client = FailingProvisioningClient(fail_at=f"remove:{PENDING_GROUP}")
        with self.assertRaises(OwnerProvisioningError):
            provision_first_owner(OwnerRequest("testowner", "owner@example.test", "Testowner"), client, lambda: "pw", lambda a, d: None)
        self.assertIn("testowner", next(g.members for g in client.groups if g.name == PENDING_GROUP))
        self.assertIn("testowner", next(g.members for g in client.groups if g.name == OWNER_GROUP))

    def test_pre_remove_race_validates_exact_identity_and_both_markers(self) -> None:
        class PreRemoveRaceClient(ProvisioningClient):
            def __init__(self):
                super().__init__()
                self.user_reads = 0
            def list_users(self):
                self.user_reads += 1
                if self.user_reads == 4:
                    self.users = [DirectoryUser("testowner", "raced@example.test")]
                return super().list_users()

        client = PreRemoveRaceClient()
        with self.assertRaisesRegex(
            OwnerProvisioningError, "^Owner transition verification failed$"
        ):
            provision_first_owner(
                OwnerRequest("testowner", "owner@example.test", "Testowner"), client,
                lambda: "pw", lambda a, d: None,
            )
        self.assertNotIn(f"remove:{PENDING_GROUP}", client.calls)

    def test_final_identity_change_requires_manual_recovery_without_mutation(self) -> None:
        class FinalRaceClient(ProvisioningClient):
            def __init__(self):
                super().__init__()
                self.user_reads = 0
            def list_users(self):
                self.user_reads += 1
                if self.user_reads >= 5:
                    self.users = [DirectoryUser("testowner", "raced@example.test")]
                return super().list_users()

        client = FinalRaceClient()
        with self.assertRaisesRegex(
            OwnerProvisioningError,
            "^manual recovery required after final verification failure$",
        ):
            provision_first_owner(
                OwnerRequest("testowner", "owner@example.test", "Testowner"), client,
                lambda: "pw", lambda a, d: None,
            )
        self.assertEqual(1, client.calls.count(f"add:{PENDING_GROUP}"))
        self.assertNotIn(
            "testowner", next(g.members for g in client.groups if g.name == PENDING_GROUP)
        )

    def test_final_exact_owner_state_restores_pending_safely(self) -> None:
        class TransientFinalMismatchClient(ProvisioningClient):
            def __init__(self):
                super().__init__()
                self.group_reads = 0

            def list_groups(self):
                self.group_reads += 1
                if self.group_reads == 5:
                    return tuple(
                        DirectoryGroup(group.name, ())
                        if group.name == OWNER_GROUP else group
                        for group in self.groups
                    )
                return super().list_groups()

        client = TransientFinalMismatchClient()
        with self.assertRaisesRegex(
            OwnerProvisioningError,
            "^Owner final verification failed; pending restored$",
        ):
            provision_first_owner(
                OwnerRequest("testowner", "owner@example.test", "Testowner"), client,
                lambda: "pw", lambda a, d: None,
            )
        self.assertEqual(2, client.calls.count(f"add:{PENDING_GROUP}"))
        self.assertIn(
            "testowner", next(g.members for g in client.groups if g.name == PENDING_GROUP)
        )

    def test_busy_lock_refuses_identical_and_different_requests_before_inventory(self) -> None:
        @contextlib.contextmanager
        def busy_lock():
            raise OwnerProvisioningError("Owner provisioning is already in progress")
            yield

        requests = (
            OwnerRequest("testowner", "owner@example.test", "Testowner"),
            OwnerRequest("other", "other@example.test", "Other"),
        )
        for request in requests:
            with self.subTest(username=request.username), mock.patch(
                "first_owner._owner_transition_lock", side_effect=busy_lock
            ):
                client = ProvisioningClient()
                with self.assertRaisesRegex(
                    OwnerProvisioningError,
                    "^Owner provisioning is already in progress$",
                ):
                    provision_first_owner(
                        request, client, lambda: self.fail("password read"),
                        lambda a, d: self.fail("setter ran"),
                    )
                self.assertEqual([], client.calls)

    def test_duplicate_create_race_gets_one_bounded_reconciliation(self) -> None:
        class RaceClient(ProvisioningClient):
            def create_user(self, owner):
                super().create_user(owner)
                super().add_user_to_group(owner.username, PENDING_GROUP)
                raise RuntimeError("duplicate")
        client = RaceClient()
        result = provision_first_owner(OwnerRequest("testowner", "owner@example.test", "Testowner"), client, lambda: "pw", lambda a, d: None)
        self.assertEqual("resumed", result.status)
        self.assertEqual(1, sum(call == "create_user:testowner" for call in client.calls))
        self.assertEqual(4, sum(call in {"list_users", "list_groups"} for call in client.calls[:9]))


class FirstOwnerSecretBoundaryTests(unittest.TestCase):
    def setUp(self) -> None:
        patcher = mock.patch(
            "first_owner._owner_transition_lock",
            return_value=contextlib.nullcontext(),
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_direct_anchor_lock_survives_old_directory_replacement_pattern(self) -> None:
        self.assertEqual("/run", first_owner_module.OWNER_LOCK_RUNTIME_DIR)
        self.assertEqual(
            "wildstone-identity-first-owner.lock",
            first_owner_module.OWNER_LOCK_FILENAME,
        )
        with tempfile.TemporaryDirectory() as raw:
            anchor = Path(raw)
            anchor.chmod(0o755)
            old_runtime = anchor / "wildstone" / "identity"
            old_runtime.mkdir(parents=True)

            with first_owner_module._owner_transition_lock_at(
                anchor, expected_uid=os.getuid()
            ):
                (anchor / "wildstone").rename(anchor / "wildstone-replaced")
                old_runtime.mkdir(parents=True)
                script = (
                    "import os, sys; sys.path.insert(0, sys.argv[1]); "
                    "import first_owner; "
                    "ctx=first_owner._owner_transition_lock_at(sys.argv[2], expected_uid=os.getuid()); "
                    "ctx.__enter__()"
                )
                outcome = subprocess.run(
                    [sys.executable, "-c", script, str(PROJECT), str(anchor)],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    timeout=5,
                    check=False,
                )

                self.assertTrue(
                    (anchor / "wildstone-identity-first-owner.lock").is_file()
                )
                self.assertFalse((old_runtime / "first-owner.lock").exists())
                self.assertNotEqual(0, outcome.returncode)
                self.assertIn(
                    b"Owner provisioning is already in progress", outcome.stderr
                )

    def test_lock_name_replacement_at_acquire_boundary_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            anchor = Path(raw)
            anchor.chmod(0o755)
            lock_path = anchor / first_owner_module.OWNER_LOCK_FILENAME
            real_flock = first_owner_module.fcntl.flock
            replaced = False

            def replace_after_lock(descriptor, operation):
                nonlocal replaced
                result = real_flock(descriptor, operation)
                if operation & first_owner_module.fcntl.LOCK_EX and not replaced:
                    replaced = True
                    lock_path.unlink()
                    lock_path.write_bytes(b"replacement")
                    lock_path.chmod(0o600)
                return result

            with mock.patch(
                "first_owner.fcntl.flock", side_effect=replace_after_lock
            ), self.assertRaisesRegex(
                OwnerProvisioningError, "^Owner transition lock is unsafe$"
            ):
                with first_owner_module._owner_transition_lock_at(
                    anchor, expected_uid=os.getuid()
                ):
                    self.fail("replacement boundary was accepted")

    def test_transition_lock_creates_restrictive_single_link_regular_file(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            runtime = Path(raw)
            runtime.chmod(0o755)
            with first_owner_module._owner_transition_lock_at(
                runtime, expected_uid=os.getuid()
            ):
                metadata = (runtime / first_owner_module.OWNER_LOCK_FILENAME).stat()
                self.assertEqual(0o600, metadata.st_mode & 0o777)
                self.assertEqual(os.getuid(), metadata.st_uid)
                self.assertEqual(1, metadata.st_nlink)
                self.assertTrue(
                    (runtime / first_owner_module.OWNER_LOCK_FILENAME).is_file()
                )

    def test_transition_lock_rejects_unsafe_anchor_and_lock_objects(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            safe_anchor = root / "safe"
            safe_anchor.mkdir(mode=0o755)
            unsafe_anchor = root / "unsafe"
            unsafe_anchor.mkdir(mode=0o777)
            unsafe_anchor.chmod(0o777)
            anchor_link = root / "anchor-link"
            anchor_link.symlink_to(safe_anchor, target_is_directory=True)
            anchor_file = root / "anchor-file"
            anchor_file.write_text("not a directory")

            for anchor, expected_uid in (
                (unsafe_anchor, os.getuid()),
                (anchor_link, os.getuid()),
                (anchor_file, os.getuid()),
                (safe_anchor, os.getuid() + 1),
            ):
                with self.subTest(anchor=anchor.name), self.assertRaisesRegex(
                    OwnerProvisioningError, "^Owner transition lock is unsafe$"
                ):
                    with first_owner_module._owner_transition_lock_at(
                        anchor, expected_uid=expected_uid
                    ):
                        self.fail("unsafe anchor accepted")

            lock_path = safe_anchor / first_owner_module.OWNER_LOCK_FILENAME
            target = root / "target"
            target.write_bytes(b"")
            target.chmod(0o600)
            lock_path.symlink_to(target)
            with self.assertRaisesRegex(
                OwnerProvisioningError, "^Owner transition lock is unsafe$"
            ):
                with first_owner_module._owner_transition_lock_at(
                    safe_anchor, expected_uid=os.getuid()
                ):
                    self.fail("symlink lock accepted")
            lock_path.unlink()

            os.mkfifo(lock_path, 0o600)
            with self.assertRaisesRegex(
                OwnerProvisioningError, "^Owner transition lock is unsafe$"
            ):
                with first_owner_module._owner_transition_lock_at(
                    safe_anchor, expected_uid=os.getuid()
                ):
                    self.fail("nonregular lock accepted")
            lock_path.unlink()

            lock_path.write_bytes(b"")
            lock_path.chmod(0o640)
            with self.assertRaisesRegex(
                OwnerProvisioningError, "^Owner transition lock is unsafe$"
            ):
                with first_owner_module._owner_transition_lock_at(
                    safe_anchor, expected_uid=os.getuid()
                ):
                    self.fail("wrong-mode lock accepted")
            lock_path.unlink()

            lock_path.write_bytes(b"")
            lock_path.chmod(0o600)
            hardlink = root / "hardlink"
            os.link(lock_path, hardlink)
            with self.assertRaisesRegex(
                OwnerProvisioningError, "^Owner transition lock is unsafe$"
            ):
                with first_owner_module._owner_transition_lock_at(
                    safe_anchor, expected_uid=os.getuid()
                ):
                    self.fail("hardlinked lock accepted")

    def test_transition_lock_rejects_wrong_lock_owner(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            anchor = Path(raw)
            anchor.chmod(0o755)
            real_fstat = os.fstat
            calls = 0

            def wrong_lock_owner(descriptor):
                nonlocal calls
                calls += 1
                metadata = real_fstat(descriptor)
                if calls == 2:
                    values = list(metadata)
                    values[4] = os.getuid() + 1
                    return os.stat_result(values)
                return metadata

            with mock.patch("first_owner.os.fstat", side_effect=wrong_lock_owner), \
                    self.assertRaisesRegex(
                        OwnerProvisioningError,
                        "^Owner transition lock is unsafe$",
                    ):
                with first_owner_module._owner_transition_lock_at(
                    anchor, expected_uid=os.getuid()
                ):
                    self.fail("wrong-owner lock accepted")

    def test_transition_lock_closes_descriptors_on_success_and_failure(self) -> None:
        if not Path("/proc/self/fd").is_dir():
            self.skipTest("descriptor accounting requires procfs")
        with tempfile.TemporaryDirectory() as raw:
            anchor = Path(raw)
            anchor.chmod(0o755)
            baseline = len(tuple(Path("/proc/self/fd").iterdir()))
            for _ in range(20):
                with first_owner_module._owner_transition_lock_at(
                    anchor, expected_uid=os.getuid()
                ):
                    pass
            self.assertEqual(
                baseline, len(tuple(Path("/proc/self/fd").iterdir()))
            )

            lock_path = anchor / first_owner_module.OWNER_LOCK_FILENAME
            lock_path.chmod(0o640)
            for _ in range(20):
                with self.assertRaises(OwnerProvisioningError):
                    with first_owner_module._owner_transition_lock_at(
                        anchor, expected_uid=os.getuid()
                    ):
                        self.fail("unsafe lock accepted")
            self.assertEqual(
                baseline, len(tuple(Path("/proc/self/fd").iterdir()))
            )

    def test_real_second_process_waits_until_password_transition_releases(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            anchor = Path(raw)
            anchor.chmod(0o755)
            client = ProvisioningClient()
            attempts = []
            script = (
                "import os, sys; sys.path.insert(0, sys.argv[1]); "
                "import first_owner; "
                "ctx=first_owner._owner_transition_lock_at(sys.argv[2], expected_uid=os.getuid()); "
                "ctx.__enter__()"
            )

            @contextlib.contextmanager
            def injected_lock():
                with first_owner_module._owner_transition_lock_at(
                    anchor, expected_uid=os.getuid()
                ):
                    yield

            def paused_password_runner(argv, payload):
                self.assertIn(f"add:{PENDING_GROUP}", client.calls)
                attempts.append(subprocess.run(
                    [sys.executable, "-c", script, str(PROJECT), str(anchor)],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    timeout=5,
                    check=False,
                ))

            with mock.patch("first_owner._owner_transition_lock", new=injected_lock):
                provision_first_owner(
                    OwnerRequest("testowner", "owner@example.test", "Testowner"),
                    client,
                    lambda: "pw",
                    paused_password_runner,
                )

            after_release = subprocess.run(
                [sys.executable, "-c", script, str(PROJECT), str(anchor)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=5,
                check=False,
            )
            self.assertEqual(1, len(attempts))
            self.assertNotEqual(0, attempts[0].returncode)
            self.assertIn(
                b"Owner provisioning is already in progress", attempts[0].stderr
            )
            self.assertEqual(0, after_release.returncode, after_release.stderr)

    def test_transition_lock_rejects_concurrent_process_with_stable_error(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            runtime = Path(raw)
            runtime.chmod(0o755)
            with first_owner_module._owner_transition_lock_at(
                runtime, expected_uid=os.getuid()
            ):
                script = (
                    "import os, sys; sys.path.insert(0, sys.argv[1]); "
                    "import first_owner; "
                    "ctx=first_owner._owner_transition_lock_at(sys.argv[2], expected_uid=os.getuid()); "
                    "ctx.__enter__()"
                )
                outcome = subprocess.run(
                    [sys.executable, "-c", script, str(PROJECT), str(runtime)],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    timeout=5,
                    check=False,
                )

        self.assertNotEqual(0, outcome.returncode)
        self.assertIn(b"Owner provisioning is already in progress", outcome.stderr)
        self.assertNotIn(str(runtime).encode(), outcome.stderr)

    def test_bind_secret_rejects_relative_path_before_open(self) -> None:
        with mock.patch(
            "first_owner.os.open", side_effect=AssertionError("path was opened")
        ) as open_file, self.assertRaisesRegex(
            OwnerProvisioningError, "^bind secret file is unsafe$"
        ):
            read_bind_secret("identity/lldap-bind-password")

        open_file.assert_not_called()

    def test_bind_secret_rejects_noncanonical_paths_before_open(self) -> None:
        hostile_paths = (
            "identity/lldap-bind-password",
            "/run/wildstone/secrets/current/identity/./lldap-bind-password",
            "/run/wildstone/secrets/current/identity/../identity/lldap-bind-password",
            "/run/wildstone//secrets/current/identity/lldap-bind-password",
            "/run/wildstone/secrets/current/identity-sibling/lldap-bind-password",
            "/run/wildstone/secrets/current/identity/lldap-bind-password-copy",
            "/run/wildstone/secrets/current/lldap-bind-password",
            "/tmp/lldap-bind-password",
        )
        for path in hostile_paths:
            with self.subTest(path=path), mock.patch(
                "first_owner.os.open", side_effect=AssertionError("path was opened")
            ) as open_file, self.assertRaisesRegex(
                OwnerProvisioningError, "^bind secret file is unsafe$"
            ):
                read_bind_secret(path)
            open_file.assert_not_called()

    def test_argparse_preserves_bind_secret_path_spelling(self) -> None:
        raw_path = "/run/wildstone//secrets/current/identity/lldap-bind-password"
        arguments = build_parser().parse_args(
            [
                "--username", "testowner",
                "--email", "owner@example.test",
                "--display-name", "Test Owner",
                "--bind-secret-file", raw_path,
            ]
        )

        self.assertEqual(raw_path, arguments.bind_secret_file)

    def test_bind_secret_rejects_symlink_wrong_mode_hardlink_size_and_decode(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            cases = []

            def secret_path(case: str) -> Path:
                approved_root = root / case
                approved_root.mkdir()
                path = approved_root / "lldap-bind-password"
                cases.append((approved_root, path))
                return path

            target = root / "symlink-target"
            target.write_bytes(b"bind-secret")
            target.chmod(0o600)
            secret_path("symlink").symlink_to(target)
            os.mkfifo(secret_path("fifo"), 0o600)
            wrong_mode = secret_path("mode")
            wrong_mode.write_bytes(b"bind-secret")
            wrong_mode.chmod(0o640)
            hard = secret_path("hardlink")
            hard.write_bytes(b"bind-secret")
            hard.chmod(0o600)
            os.link(hard, root / "second-hardlink")
            large = secret_path("large")
            large.write_bytes(b"x" * 4097)
            large.chmod(0o600)
            bad_utf8 = secret_path("utf8")
            bad_utf8.write_bytes(b"\xff")
            bad_utf8.chmod(0o600)

            for approved_root, path in cases:
                with self.subTest(case=approved_root.name), self.assertRaisesRegex(
                    OwnerProvisioningError, "^bind secret file is unsafe$"
                ):
                    read_bind_secret(
                        str(path),
                        expected_uid=os.getuid(),
                        _approved_root=str(approved_root),
                    )

    def test_bind_secret_reads_one_safe_descriptor_and_accepts_one_final_newline(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            approved_root = Path(raw)
            path = approved_root / "lldap-bind-password"
            path.write_bytes(b"bind-secret\n")
            path.chmod(0o600)
            self.assertEqual(
                "bind-secret",
                read_bind_secret(
                    str(path),
                    expected_uid=os.getuid(),
                    _approved_root=str(approved_root),
                ),
            )

    def test_password_validation_rejects_empty_oversize_and_controls_before_command(self) -> None:
        for password in ("", "x" * 1025, "line\nbreak", "tab\tvalue", "nul\0value"):
            with self.subTest(length=len(password)):
                client = ProvisioningClient(
                    (DirectoryUser("testowner", "owner@example.test"),),
                    (DirectoryGroup(OWNER_GROUP, ()), DirectoryGroup(PENDING_GROUP, ("testowner",))),
                )
                commands = []
                with self.assertRaisesRegex(OwnerProvisioningError, "^Owner password is invalid$"):
                    provision_first_owner(
                        OwnerRequest("testowner", "owner@example.test", "Testowner"), client,
                        lambda password=password: password,
                        lambda argv, data: commands.append((argv, data)),
                    )
                self.assertEqual([], commands)
                self.assertNotIn(f"add:{OWNER_GROUP}", client.calls)

    def test_password_setter_bounds_child_inside_container_before_host_timeout(self) -> None:
        with mock.patch("first_owner.subprocess.Popen") as popen:
            process = popen.return_value
            process.communicate.return_value = (b"", b"")
            process.returncode = 0

            run_password_setter(PASSWORD_SETTER_ARGV, b"testowner\nhuman-password")

        inner_shell = PASSWORD_SETTER_ARGV[-1]
        timeout_command = (
            "/usr/bin/timeout -s TERM -k 2 10 "
            "/app/lldap run --config-file /dev/null"
        )
        self.assertIn(timeout_command, inner_shell)
        self.assertIn("setter_status=$?", inner_shell)
        self.assertIn('case "$setter_status" in 137|143) exit 1', inner_shell)
        self.assertLess(inner_shell.index("trap"), inner_shell.index("cat >"))
        self.assertLess(inner_shell.index("cat >"), inner_shell.index(timeout_command))
        self.assertLess(inner_shell.index(timeout_command), inner_shell.index("setter_status=$?"))
        self.assertEqual(15, process.communicate.call_args.kwargs["timeout"])

    def test_password_setter_uses_force_reset_file_contract(self) -> None:
        with mock.patch("first_owner.subprocess.Popen") as popen:
            process = popen.return_value
            process.communicate.return_value = (
                b"hostile password bearer", b"secret error"
            )
            process.returncode = 0
            run_password_setter(
                PASSWORD_SETTER_ARGV, b"testowner\nhuman-password"
            )

        argv = tuple(popen.call_args.args[0])
        rendered = " ".join(argv)
        inner_shell = argv[-1]
        self.assertEqual(PASSWORD_SETTER_ARGV, argv)
        self.assertIn("/app/lldap run --config-file /dev/null", inner_shell)
        self.assertIn("LLDAP_FORCE_LDAP_USER_PASS_RESET=true", inner_shell)
        self.assertIn("LLDAP_LDAP_USER_DN=", inner_shell)
        self.assertIn("LLDAP_LDAP_USER_PASS_FILE=", inner_shell)
        self.assertIn("mktemp /tmp/", inner_shell)
        self.assertIn("umask 077", inner_shell)
        self.assertIn("trap", inner_shell)
        self.assertIn("rm -f", inner_shell)
        self.assertIn("cat >", inner_shell)
        self.assertIn(
            '>/dev/null 2>&1; setter_status=$?; case "$setter_status" in '
            '137|143) exit 1 ;; *) exit 0 ;; esac',
            inner_shell,
        )
        for forbidden in (
            "/app/lldap_set_password", "--password", "--admin-password",
            "bind-secret", "human-password", "/data/", "/run/secrets/",
        ):
            self.assertNotIn(forbidden, rendered)
        self.assertEqual(
            b"testowner\nhuman-password", process.communicate.call_args.kwargs["input"]
        )
        self.assertEqual(
            {"PATH": "/usr/bin:/bin"}, popen.call_args.kwargs["env"]
        )
        self.assertEqual(subprocess.DEVNULL, popen.call_args.kwargs["stdout"])
        self.assertEqual(subprocess.DEVNULL, popen.call_args.kwargs["stderr"])

    def test_password_setter_hostile_failures_are_redacted(self) -> None:
        hostile = "hostile bearer password response"
        failures = (RuntimeError(hostile), None)
        for failure in failures:
            with self.subTest(kind=type(failure).__name__), mock.patch(
                "first_owner.subprocess.Popen"
            ) as popen:
                process = popen.return_value
                if failure is None:
                    process.communicate.return_value = (
                        hostile.encode(), hostile.encode()
                    )
                    process.returncode = 7
                else:
                    process.communicate.side_effect = failure
                with self.assertRaisesRegex(
                    OwnerProvisioningError, "^Owner password update failed$"
                ) as raised:
                    run_password_setter(
                        PASSWORD_SETTER_ARGV, b"testowner\nhuman-password"
                    )
                self.assertNotIn(hostile, str(raised.exception))

    def test_password_setter_cleanup_failures_are_always_redacted(self) -> None:
        cleanup_failures = (subprocess.TimeoutExpired("secret-command", 5), RuntimeError("kill secret"))
        for cleanup_failure in cleanup_failures:
            with self.subTest(kind=type(cleanup_failure).__name__), mock.patch(
                "first_owner.subprocess.Popen"
            ) as popen:
                process = popen.return_value
                process.communicate.side_effect = [
                    subprocess.TimeoutExpired("secret-command", 15),
                    cleanup_failure,
                ]
                if isinstance(cleanup_failure, RuntimeError):
                    process.kill.side_effect = cleanup_failure
                with self.assertRaisesRegex(
                    OwnerProvisioningError, "^Owner password update failed$"
                ) as raised:
                    run_password_setter(
                        PASSWORD_SETTER_ARGV, b"testowner\nhuman-password"
                    )
                self.assertNotIn("secret", str(raised.exception))

    def test_password_setter_rejects_noncontract_payload_before_docker(self) -> None:
        payloads = (
            b"testowner\nbind-secret\nhuman-password",
            b"bad username\nhuman-password",
            b"testowner\n",
            b"testowner\nline\nbreak",
            b"testowner\n" + b"x" * 1025,
        )
        for payload in payloads:
            with self.subTest(size=len(payload)), mock.patch(
                "first_owner.subprocess.Popen"
            ) as popen, self.assertRaisesRegex(
                OwnerProvisioningError, "^Owner password update failed$"
            ):
                run_password_setter(PASSWORD_SETTER_ARGV, payload)
            popen.assert_not_called()

    def test_tty_password_reader_fails_closed_without_consuming_stdin(self) -> None:
        stdin = mock.Mock()
        stdin.buffer.readline.side_effect = AssertionError("stdin secret consumption")
        with mock.patch("first_owner.os.open", side_effect=OSError("no tty")), \
                mock.patch.object(first_owner_module.sys, "stdin", stdin), \
                self.assertRaisesRegex(
                    OwnerProvisioningError, "^Owner password TTY is unavailable$"
                ):
            first_owner_module._tty_password_reader()
        stdin.buffer.readline.assert_not_called()

    def test_tty_password_reader_restores_echo_on_base_exception(self) -> None:
        original = [1, 2, 3, termios.ECHO | 0x100, 5, 6, [7]]
        calls = []
        with mock.patch("first_owner.os.open", return_value=41), \
                mock.patch("first_owner.termios.tcgetattr", return_value=original), \
                mock.patch(
                    "first_owner.termios.tcsetattr",
                    side_effect=lambda descriptor, when, settings: calls.append(
                        (descriptor, when, settings.copy())
                    ),
                ), mock.patch("first_owner.os.write"), \
                mock.patch("first_owner.os.read", side_effect=KeyboardInterrupt), \
                mock.patch("first_owner.os.close") as close, \
                self.assertRaises(KeyboardInterrupt):
            first_owner_module._tty_password_reader()
        self.assertEqual(2, len(calls))
        self.assertEqual(0, calls[0][2][3] & termios.ECHO)
        self.assertEqual(original, calls[1][2])
        close.assert_called_once_with(41)

    def test_cli_parse_errors_are_fixed_redacted_and_quiet(self) -> None:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            status = main([
                "--username", "testowner", "--email", "m@example.test",
                "--display-name", "Testowner", "--password", "TOPSECRET",
            ])
        combined = stdout.getvalue() + stderr.getvalue()
        self.assertEqual(2, status)
        self.assertEqual("", stdout.getvalue())
        self.assertEqual("invalid command line\n", stderr.getvalue())
        self.assertNotIn("TOPSECRET", combined)
        self.assertNotIn("--password", combined)

    def test_cli_has_no_password_argument_env_or_resume_state(self) -> None:
        parser = build_parser()
        with self.assertRaises(Exception):
            parser.parse_args(["--username", "testowner", "--email", "m@example.test", "--display-name", "M", "--password", "secret"])
        action_names = {option for action in parser._actions for option in action.option_strings}
        self.assertNotIn("--password", action_names)
        self.assertNotIn("--resume", action_names)
        source = inspect.getsource(first_owner_module)
        self.assertNotIn("os.environ", source)
        self.assertNotIn("getenv(", source)


class FakeResponse:
    def __init__(self, body, status=200):
        self.body = body
        self.status = status
    def __enter__(self): return self
    def __exit__(self, *args): return False
    def read(self, size=-1): return self.body if size < 0 else self.body[:size]


class FirstOwnerHTTPClientTests(unittest.TestCase):
    def test_endpoint_rejects_nonliteral_or_malformed_loopback_urls(self) -> None:
        hostile = (
            "http://localhost:17170",
            "http://192.168.1.10:17170",
            "http://user@127.0.0.1:17170",
            "http://127.0.0.1",
            "http://127.0.0.1:0",
            "http://127.0.0.1:99999",
            "http://127.0.0.1:notaport",
            "http://[::1%25lo]:17170",
            "http://127.0.0.1:17170?query=yes",
            "http://127.0.0.1:17170/#fragment",
        )
        for endpoint in hostile:
            with self.subTest(endpoint=endpoint), self.assertRaisesRegex(
                OwnerValidationError, "^invalid LLDAP endpoint$"
            ):
                LLDAPHTTPClient(endpoint, opener=lambda *args: self.fail("network call"))

    def test_endpoint_accepts_literal_ipv4_and_ipv6_loopback(self) -> None:
        for endpoint in ("http://127.42.0.1:17170", "http://[::1]:17170"):
            with self.subTest(endpoint=endpoint):
                LLDAPHTTPClient(endpoint)

    def test_list_groups_rebuilds_group_id_cache(self) -> None:
        responses = iter((
            {"data": {"groups": [{"id": 1, "displayName": "old", "users": []}]}},
            {"data": {"groups": [{"id": 2, "displayName": "new", "users": []}]}},
        ))
        client = LLDAPHTTPClient(
            opener=lambda request, timeout: FakeResponse(
                json.dumps(next(responses)).encode()
            ),
            token="x",
        )

        client.list_groups()
        client.list_groups()

        self.assertEqual({"new": 2}, client._group_ids)

    def test_list_groups_rejects_extra_response_keys(self) -> None:
        bodies = (
            {"data": {"groups": [], "extra": []}},
            {"data": {"groups": [
                {"id": 1, "displayName": "owners", "users": [], "extra": True}
            ]}},
        )
        for body in bodies:
            with self.subTest(body=body):
                client = LLDAPHTTPClient(
                    opener=lambda request, timeout, body=body: FakeResponse(
                        json.dumps(body).encode()
                    ),
                    token="x",
                )
                with self.assertRaisesRegex(
                    OwnerInventoryError, "^LLDAP request failed$"
                ):
                    client.list_groups()

    def test_graphql_http_200_errors_fail_closed_without_body_text(self) -> None:
        hostile = "bearer-secret attacker-body"
        client = LLDAPHTTPClient(opener=lambda request, timeout: FakeResponse(
            json.dumps({"errors": [{"message": hostile}]}).encode()
        ), token="x")
        with self.assertRaises(OwnerInventoryError) as raised:
            client.list_users()
        self.assertEqual("LLDAP request failed", str(raised.exception))
        self.assertNotIn(hostile, str(raised.exception))

    def test_hostile_oversized_or_malformed_response_is_redacted(self) -> None:
        bodies = (b"x" * 262145, b"not-json bearer-secret", json.dumps({"data": {"users": "wrong"}}).encode())
        for body in bodies:
            with self.subTest(size=len(body)):
                client = LLDAPHTTPClient(opener=lambda request, timeout, body=body: FakeResponse(body), token="token")
                with self.assertRaises(OwnerInventoryError) as raised:
                    client.list_users()
                self.assertEqual("LLDAP request failed", str(raised.exception))
                self.assertNotIn("bearer-secret", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
