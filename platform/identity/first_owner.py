"""Crash-safe first household Owner provisioning for LLDAP.

The pure classifier rejects every ambiguous inventory, including simultaneous
pending and Owner markers.  Only :func:`provision_first_owner` recognizes that
exact dual-marker state as the deterministic crash window after Owner was
verified but before pending removal; it re-proves password authentication and
exact Owner membership before removing pending.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from itertools import islice
import argparse
import errno
import fcntl
import hashlib
import ipaddress
import json
import os
import re
import stat
import subprocess
import sys
import termios
from typing import Callable, Iterable, Literal, Protocol
import unicodedata
from urllib import request as urllib_request
from urllib.parse import urlsplit


OwnerStatus = Literal["created", "already-present", "resumed"]
OWNER_GROUP = "wildstone_owners"
PENDING_GROUP = "wildstone_bootstrap_pending"
RESERVATION_PREFIX = "wildstone_bootstrap_reservation_"
MAX_INVENTORY_ITEMS = 1_000
# Household bootstrap should never approach this many group memberships. The
# aggregate cap prevents a valid-width user/group cross product from becoming
# computationally expensive even when every individual list is bounded.
MAX_TOTAL_MEMBERSHIPS = 4_000


class FirstOwnerError(Exception):
    """Base for deliberately redacted first-Owner failures."""


class OwnerValidationError(FirstOwnerError):
    """The requested identity is not safe to use."""


class OwnerConflictError(FirstOwnerError):
    """The requested identity conflicts with existing directory state."""


class OwnerInventoryError(FirstOwnerError):
    """The directory inventory cannot be classified safely."""


class OwnerProvisioningError(FirstOwnerError):
    """A redacted provisioning transition failed."""


class CLIUsageError(Exception):
    """Command-line input was invalid; details are intentionally discarded."""


class RedactedArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise CLIUsageError from None


PASSWORD_MAX_BYTES = 1024
BIND_SECRET_MAX_BYTES = 4096
HTTP_RESPONSE_MAX_BYTES = 262144
DEFAULT_BASE_URL = "http://127.0.0.1:17170"
DEFAULT_BIND_SECRET_PATH = "/run/wildstone/secrets/current/identity/lldap-bind-password"
BIND_SECRET_APPROVED_ROOT = "/run/wildstone/secrets/current/identity"
BIND_SECRET_BASENAME = "lldap-bind-password"
# Fixed directly below the trusted root-owned /run anchor; the CLI has no override.
OWNER_LOCK_RUNTIME_DIR = "/run"
OWNER_LOCK_FILENAME = "wildstone-identity-first-owner.lock"
# v0.6.3 deliberately exits non-zero after completing a forced one-shot reset.
# Normalize that terminal status in-container; the API login below is the
# authoritative success check. Earlier shell/setup failures still exit non-zero.
PASSWORD_SETTER_ARGV = (
    "docker", "exec", "-i", "wildstone-identity-lldap-1",
    "/bin/sh", "-c",
    'umask 077; password_file=$(mktemp /tmp/wildstone-owner-password.XXXXXX) || exit 1; trap \'rm -f "$password_file"\' EXIT; trap \'rm -f "$password_file"; exit 1\' HUP INT TERM; IFS= read -r username || exit 1; [ "${#username}" -le 32 ] || exit 1; cat > "$password_file" || exit 1; LLDAP_LDAP_USER_DN="$username" LLDAP_LDAP_USER_PASS_FILE="$password_file" LLDAP_FORCE_LDAP_USER_PASS_RESET=true /usr/bin/timeout -s TERM -k 2 10 /app/lldap run --config-file /dev/null >/dev/null 2>&1; setter_status=$?; case "$setter_status" in 137|143) exit 1 ;; *) exit 0 ;; esac',
)


def password_setter_argv(container_name: str) -> tuple[str, ...]:
    """Return the fixed reset command for one validated container identifier."""
    if not isinstance(container_name, str) or re.fullmatch(
        r"[a-z0-9][a-z0-9_.-]{0,127}", container_name, re.ASCII
    ) is None:
        raise OwnerValidationError("invalid LLDAP container identifier")
    return PASSWORD_SETTER_ARGV[:3] + (container_name,) + PASSWORD_SETTER_ARGV[4:]


@dataclass(frozen=True)
class OwnerRequest:
    username: str
    email: str
    display_name: str


@dataclass(frozen=True)
class _ValidatedOwnerRequest:
    username: str
    email: str
    display_name: str


@dataclass(frozen=True)
class OwnerResult:
    status: OwnerStatus
    username: str
    email: str

    def __post_init__(self) -> None:
        if self.status not in {"created", "already-present", "resumed"}:
            raise ValueError("invalid Owner result status")


@dataclass(frozen=True)
class DirectoryUser:
    username: str
    email: str


@dataclass(frozen=True)
class DirectoryGroup:
    name: str
    members: tuple[str, ...]


class LLDAPInventoryClient(Protocol):
    def list_users(self) -> Iterable[DirectoryUser]: ...

    def list_groups(self) -> Iterable[DirectoryGroup]: ...


def _valid_email(email: str) -> bool:
    if len(email) > 254 or email.count("@") != 1:
        return False
    local, domain = email.split("@")
    if len(local) > 64 or not re.fullmatch(
        r"[a-z0-9_%+-]+(?:\.[a-z0-9_%+-]+)*", local, re.ASCII
    ):
        return False
    labels = domain.split(".")
    return len(labels) >= 2 and all(
        len(label) <= 63
        and re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", label, re.ASCII)
        for label in labels
    )


def _valid_display_name(display_name: str) -> bool:
    if (
        not display_name
        or len(display_name) > 128
        or display_name != display_name.strip()
        or "  " in display_name
    ):
        return False
    for character in display_name:
        category = unicodedata.category(character)
        if category.startswith("C") or category in {"Zl", "Zp"}:
            return False
        if character.isspace() and character != " ":
            return False
    return True


def _validate_request(request: OwnerRequest) -> _ValidatedOwnerRequest:
    if not isinstance(request, OwnerRequest) or not all(
        isinstance(value, str)
        for value in (request.username, request.email, request.display_name)
    ):
        raise OwnerValidationError("invalid first Owner request")
    username = request.username.lower()
    email = request.email.lower()
    if (
        username == "admin"
        or re.fullmatch(r"[a-z][a-z0-9._-]{0,31}", username, re.ASCII) is None
        or not _valid_email(email)
        or not _valid_display_name(request.display_name)
    ):
        raise OwnerValidationError("invalid first Owner request")
    return _ValidatedOwnerRequest(
        username,
        email,
        unicodedata.normalize("NFC", request.display_name),
    )


def _bounded(items: Iterable[object]) -> tuple[object, ...]:
    return tuple(islice(items, MAX_INVENTORY_ITEMS + 1))


def classify_inventory(
    request: OwnerRequest,
    users: Iterable[DirectoryUser],
    groups: Iterable[DirectoryGroup],
) -> OwnerResult:
    """Validate and classify a complete inventory without mutation."""
    canonical = _validate_request(request)
    try:
        materialized_users = _bounded(users)
        materialized_groups = _bounded(groups)
    except Exception:
        raise OwnerInventoryError("directory inventory is unavailable") from None
    return _classify_inventory(canonical, materialized_users, materialized_groups)


def _classify_inventory(
    request: _ValidatedOwnerRequest,
    users: tuple[DirectoryUser, ...],
    groups: tuple[DirectoryGroup, ...],
) -> OwnerResult:
    """Classify a validated request against materialized inventory."""
    username = request.username
    email = request.email
    if len(users) > MAX_INVENTORY_ITEMS or len(groups) > MAX_INVENTORY_ITEMS:
        raise OwnerInventoryError("directory inventory is unsafe")
    valid_inventory = all(
        isinstance(user, DirectoryUser)
        and isinstance(user.username, str)
        and isinstance(user.email, str)
        and re.fullmatch(
            r"[a-z][a-z0-9._-]{0,31}", user.username.lower(), re.ASCII
        )
        is not None
        and _valid_email(user.email.lower())
        for user in users
    ) and all(
        isinstance(group, DirectoryGroup)
        and isinstance(group.name, str)
        and 0 < len(group.name) <= 128
        and isinstance(group.members, tuple)
        for group in groups
    )
    if not valid_inventory:
        raise OwnerInventoryError("directory inventory is unsafe")
    if (
        any(len(group.members) > MAX_INVENTORY_ITEMS for group in groups)
        or sum(len(group.members) for group in groups) > MAX_TOTAL_MEMBERSHIPS
    ):
        raise OwnerInventoryError("directory inventory is unsafe")
    if not all(
        isinstance(member, str)
        and re.fullmatch(r"[a-z][a-z0-9._-]{0,31}", member.lower(), re.ASCII)
        is not None
        for group in groups
        for member in group.members
    ):
        raise OwnerInventoryError("directory inventory is unsafe")
    usernames = [user.username.lower() for user in users]
    username_set = set(usernames)
    emails = [user.email.lower() for user in users]
    if any(
        member.lower() not in username_set
        for group in groups
        for member in group.members
    ):
        raise OwnerInventoryError("directory inventory is unsafe")
    group_names = [group.name for group in groups]
    duplicate_members = any(
        len(group.members) != len({member.lower() for member in group.members})
        for group in groups
    )
    if (
        len(usernames) != len(set(usernames))
        or len(emails) != len(set(emails))
        or len(group_names) != len(set(group_names))
        or duplicate_members
    ):
        raise OwnerInventoryError("directory inventory is unsafe")
    matching = [
        user
        for user in users
        if user.username.lower() == username and user.email.lower() == email
    ]
    if any(
        (user.username.lower() == username and user.email.lower() != email)
        or (user.email.lower() == email and user.username.lower() != username)
        for user in users
    ):
        raise OwnerConflictError("first Owner conflicts with directory inventory")
    owners = {
        member.lower()
        for group in groups
        if group.name == OWNER_GROUP
        for member in group.members
    }
    pending = {
        member.lower()
        for group in groups
        if group.name == PENDING_GROUP
        for member in group.members
    }
    reservation_names = {
        group.name for group in groups if group.name.startswith(RESERVATION_PREFIX)
    }
    if any(
        group.members
        or re.fullmatch(
            re.escape(RESERVATION_PREFIX) + r"[0-9a-f]{64}", group.name, re.ASCII
        )
        is None
        for group in groups
        if group.name.startswith(RESERVATION_PREFIX)
    ):
        raise OwnerInventoryError("directory inventory is unsafe")
    expected_reservation = _reservation_group(request)
    if reservation_names - {expected_reservation}:
        raise OwnerConflictError("first Owner conflicts with directory inventory")
    if owners & pending:
        raise OwnerInventoryError("directory inventory is unsafe")
    if any(member != username for member in owners | pending):
        raise OwnerConflictError("first Owner conflicts with directory inventory")
    if matching and username in owners:
        return OwnerResult("already-present", username, email)
    if matching and username in pending:
        return OwnerResult("resumed", username, email)
    if matching and expected_reservation in reservation_names:
        return OwnerResult("resumed", username, email)
    if matching:
        raise OwnerConflictError("first Owner conflicts with directory inventory")
    return OwnerResult("created", username, email)


def classify_first_owner(
    request: OwnerRequest, client: LLDAPInventoryClient
) -> OwnerResult:
    """Validate a request, inventory LLDAP, and classify without mutation."""
    canonical = _validate_request(request)
    try:
        raw_users = client.list_users()
        raw_groups = client.list_groups()
        users = _bounded(raw_users)
        groups = _bounded(raw_groups)
    except Exception:
        raise OwnerInventoryError("directory inventory is unavailable") from None
    return _classify_inventory(canonical, users, groups)


def _read_inventory(client: LLDAPInventoryClient) -> tuple[tuple[DirectoryUser, ...], tuple[DirectoryGroup, ...]]:
    try:
        users = _bounded(client.list_users())
        groups = _bounded(client.list_groups())
    except Exception:
        raise OwnerInventoryError("directory inventory is unavailable") from None
    return users, groups


def _validated_password(reader: Callable[[], str]) -> str:
    try:
        password = reader()
    except Exception:
        raise OwnerProvisioningError("Owner password is unavailable") from None
    if not isinstance(password, str):
        raise OwnerProvisioningError("Owner password is invalid")
    try:
        encoded = password.encode("utf-8", "strict")
    except UnicodeError:
        raise OwnerProvisioningError("Owner password is invalid") from None
    if (
        not encoded
        or len(encoded) > PASSWORD_MAX_BYTES
        or any(ord(character) < 32 or ord(character) == 127 for character in password)
    ):
        raise OwnerProvisioningError("Owner password is invalid")
    return password


def _group_members(groups: Iterable[DirectoryGroup], name: str) -> set[str]:
    return {
        member.lower()
        for group in groups
        if group.name == name
        for member in group.members
    }


def _reservation_group(request: _ValidatedOwnerRequest) -> str:
    identity = f"{request.username}\0{request.email}".encode("utf-8")
    return RESERVATION_PREFIX + hashlib.sha256(identity).hexdigest()


def _exact_transition_inventory(
    request: _ValidatedOwnerRequest,
    users: tuple[DirectoryUser, ...],
    groups: tuple[DirectoryGroup, ...],
) -> bool:
    """Validate the sole allowed dual-marker transition in full."""
    if (
        _group_members(groups, OWNER_GROUP) != {request.username}
        or _group_members(groups, PENDING_GROUP) != {request.username}
    ):
        return False
    reduced = tuple(
        DirectoryGroup(
            group.name,
            tuple(
                member
                for member in group.members
                if not (
                    group.name == OWNER_GROUP
                    and member.lower() == request.username
                )
            ),
        )
        for group in groups
    )
    try:
        return _classify_inventory(request, users, reduced).status == "resumed"
    except FirstOwnerError:
        return False


@contextmanager
def _owner_transition_lock_at(runtime_dir, *, expected_uid: int):
    """Hold a safe nonblocking host lock for one complete transition."""
    directory_descriptor = -1
    lock_descriptor = -1
    locked = False
    try:
        if not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_DIRECTORY"):
            raise OwnerProvisioningError("Owner transition lock is unsafe")
        directory_descriptor = os.open(
            os.fspath(runtime_dir),
            os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_DIRECTORY,
        )
        directory_metadata = os.fstat(directory_descriptor)
        if (
            not stat.S_ISDIR(directory_metadata.st_mode)
            or directory_metadata.st_uid != expected_uid
            or stat.S_IMODE(directory_metadata.st_mode) & 0o022
        ):
            raise OwnerProvisioningError("Owner transition lock is unsafe")
        lock_descriptor = os.open(
            OWNER_LOCK_FILENAME,
            os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NONBLOCK | os.O_NOFOLLOW,
            0o600,
            dir_fd=directory_descriptor,
        )
        lock_metadata = os.fstat(lock_descriptor)
        if (
            not stat.S_ISREG(lock_metadata.st_mode)
            or stat.S_IMODE(lock_metadata.st_mode) != 0o600
            or lock_metadata.st_uid != expected_uid
            or lock_metadata.st_nlink != 1
        ):
            raise OwnerProvisioningError("Owner transition lock is unsafe")
        try:
            fcntl.flock(lock_descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in {errno.EACCES, errno.EAGAIN}:
                raise OwnerProvisioningError(
                    "Owner provisioning is already in progress"
                ) from None
            raise OwnerProvisioningError("Owner transition lock is unsafe") from None
        locked = True
        verification_descriptor = -1
        try:
            verification_descriptor = os.open(
                OWNER_LOCK_FILENAME,
                os.O_RDWR | os.O_CLOEXEC | os.O_NONBLOCK | os.O_NOFOLLOW,
                dir_fd=directory_descriptor,
            )
            locked_metadata = os.fstat(lock_descriptor)
            named_metadata = os.fstat(verification_descriptor)
            if (
                (named_metadata.st_dev, named_metadata.st_ino)
                != (locked_metadata.st_dev, locked_metadata.st_ino)
                or not stat.S_ISREG(named_metadata.st_mode)
                or stat.S_IMODE(named_metadata.st_mode) != 0o600
                or named_metadata.st_uid != expected_uid
                or named_metadata.st_nlink != 1
            ):
                raise OwnerProvisioningError("Owner transition lock is unsafe")
        finally:
            if verification_descriptor >= 0:
                os.close(verification_descriptor)
        yield
    except OwnerProvisioningError:
        raise
    except (OSError, ValueError):
        raise OwnerProvisioningError("Owner transition lock is unsafe") from None
    finally:
        if locked:
            try:
                fcntl.flock(lock_descriptor, fcntl.LOCK_UN)
            except OSError:
                pass
        if lock_descriptor >= 0:
            os.close(lock_descriptor)
        if directory_descriptor >= 0:
            os.close(directory_descriptor)


def _owner_transition_lock():
    return _owner_transition_lock_at(OWNER_LOCK_RUNTIME_DIR, expected_uid=0)


def _add_and_verify_pending(
    request: _ValidatedOwnerRequest, client
) -> tuple[OwnerResult, bool]:
    """Add pending and reconcile one possibly lost mutation response."""
    response_lost = False
    try:
        client.add_user_to_group(request.username, PENDING_GROUP)
    except Exception:
        response_lost = True
    try:
        users, groups = _read_inventory(client)
        state = _classify_inventory(request, users, groups)
    except FirstOwnerError:
        raise OwnerProvisioningError(
            "manual recovery required for incomplete bootstrap user"
        ) from None
    if (
        state.status != "resumed"
        or _group_members(groups, PENDING_GROUP) != {request.username}
    ):
        raise OwnerProvisioningError(
            "manual recovery required for incomplete bootstrap user"
        )
    return state, response_lost


def _provision_first_owner_unlocked(
    request: _ValidatedOwnerRequest,
    client,
    password_reader: Callable[[], str],
    command_runner: Callable[[tuple[str, ...], bytes], object],
) -> OwnerResult:
    """Provision or resume the first Owner using explicit crash markers."""
    canonical = request
    users, groups = _read_inventory(client)
    owners = _group_members(groups, OWNER_GROUP)
    pending = _group_members(groups, PENDING_GROUP)
    dual = canonical.username in owners and canonical.username in pending
    if dual:
        # The classifier intentionally rejects this state. Only this orchestrator
        # may reconcile the narrow crash window after Owner add/verification.
        reduced = tuple(
            DirectoryGroup(group.name, tuple(m for m in group.members if not (
                group.name == OWNER_GROUP and m.lower() == canonical.username
            )))
            for group in groups
        )
        state = _classify_inventory(canonical, users, reduced)
    else:
        state = _classify_inventory(canonical, users, groups)
    if state.status == "already-present":
        return state
    resumed_transition = state.status == "resumed" or dual

    try:
        if state.status == "created":
            existing_names = {group.name for group in groups}
            if OWNER_GROUP not in existing_names:
                client.create_group(OWNER_GROUP)
            if PENDING_GROUP not in existing_names:
                client.create_group(PENDING_GROUP)
            reservation = _reservation_group(canonical)
            if reservation not in existing_names:
                client.create_group(reservation)
            reserved_users, reserved_groups = _read_inventory(client)
            reserved_state = _classify_inventory(
                canonical, reserved_users, reserved_groups
            )
            reservation_names = {
                group.name
                for group in reserved_groups
                if group.name.startswith(RESERVATION_PREFIX)
            }
            if (
                reserved_state.status != "created"
                or reservation_names != {reservation}
                or _group_members(reserved_groups, OWNER_GROUP)
                or _group_members(reserved_groups, PENDING_GROUP)
            ):
                raise OwnerProvisioningError(
                    "Owner reservation verification failed"
                )
            pending_verified = False
            try:
                client.create_user(canonical)
            except Exception:
                # One bounded reconciliation handles a committed create response.
                raced_users, raced_groups = _read_inventory(client)
                raced = _classify_inventory(canonical, raced_users, raced_groups)
                if raced.status != "resumed":
                    raise OwnerProvisioningError("Owner creation failed") from None
                state = raced
                resumed_transition = True
                pending_verified = (
                    _group_members(raced_groups, PENDING_GROUP)
                    == {canonical.username}
                )
            if not pending_verified:
                state, response_lost = _add_and_verify_pending(canonical, client)
                resumed_transition = resumed_transition or response_lost
        elif state.status == "resumed" and canonical.username not in pending:
            state, _ = _add_and_verify_pending(canonical, client)

        password = _validated_password(password_reader)
        if not dual:
            stdin = (canonical.username + "\n" + password).encode("utf-8")
            outcome = command_runner(PASSWORD_SETTER_ARGV, stdin)
            if getattr(outcome, "returncode", 0) != 0:
                raise OwnerProvisioningError("Owner password update failed")
        if not client.authenticate(canonical.username, password):
            raise OwnerProvisioningError("Owner authentication failed")
        if not dual:
            client.add_user_to_group(canonical.username, OWNER_GROUP)
        try:
            verify_users, verify_groups = _read_inventory(client)
        except FirstOwnerError:
            raise OwnerProvisioningError("Owner transition verification failed") from None
        if not _exact_transition_inventory(canonical, verify_users, verify_groups):
            raise OwnerProvisioningError("Owner transition verification failed")
        client.remove_user_from_group(canonical.username, PENDING_GROUP)
        try:
            final_users, final_groups = _read_inventory(client)
            final = _classify_inventory(canonical, final_users, final_groups)
            if final.status != "already-present":
                raise OwnerProvisioningError("Owner final verification failed")
        except FirstOwnerError:
            try:
                recovery_users, recovery_groups = _read_inventory(client)
                recovery = _classify_inventory(
                    canonical, recovery_users, recovery_groups
                )
                reservation_names = {
                    group.name
                    for group in recovery_groups
                    if group.name.startswith(RESERVATION_PREFIX)
                }
                if (
                    recovery.status != "already-present"
                    or _group_members(recovery_groups, OWNER_GROUP)
                    != {canonical.username}
                    or _group_members(recovery_groups, PENDING_GROUP)
                    or reservation_names != {_reservation_group(canonical)}
                ):
                    raise OwnerProvisioningError(
                        "manual recovery required after final verification failure"
                    )
            except FirstOwnerError:
                raise OwnerProvisioningError(
                    "manual recovery required after final verification failure"
                ) from None
            try:
                client.add_user_to_group(canonical.username, PENDING_GROUP)
            except Exception:
                raise OwnerProvisioningError(
                    "manual recovery required after final verification failure"
                ) from None
            raise OwnerProvisioningError(
                "Owner final verification failed; pending restored"
            ) from None
    except FirstOwnerError:
        raise
    except Exception:
        raise OwnerProvisioningError("Owner provisioning failed") from None
    return OwnerResult("resumed" if resumed_transition else "created", canonical.username, canonical.email)


def provision_first_owner(
    request: OwnerRequest,
    client,
    password_reader: Callable[[], str],
    command_runner: Callable[[tuple[str, ...], bytes], object],
) -> OwnerResult:
    """Serialize and provision or resume the first household Owner."""
    canonical = _validate_request(request)
    with _owner_transition_lock():
        return _provision_first_owner_unlocked(
            canonical, client, password_reader, command_runner
        )


def read_bind_secret(
    path: str | os.PathLike[str],
    *,
    expected_uid: int = 0,
    _approved_root: str | os.PathLike[str] = BIND_SECRET_APPROVED_ROOT,
) -> str:
    """Read one root-owned regular secret through one no-follow descriptor."""
    raw_path = os.fspath(path)
    approved_root = os.fspath(_approved_root)
    if (
        not isinstance(raw_path, str)
        or not isinstance(approved_root, str)
        or not os.path.isabs(approved_root)
        or os.path.normpath(approved_root) != approved_root
        or raw_path != f"{approved_root}/{BIND_SECRET_BASENAME}"
    ):
        raise OwnerProvisioningError("bind secret file is unsafe")
    flags = os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC
    if not hasattr(os, "O_NOFOLLOW"):
        raise OwnerProvisioningError("bind secret file is unsafe")
    flags |= os.O_NOFOLLOW
    descriptor = -1
    try:
        descriptor = os.open(os.fspath(path), flags)
        metadata = os.fstat(descriptor)
        if (
            not stat.S_ISREG(metadata.st_mode)
            or stat.S_IMODE(metadata.st_mode) != 0o600
            or metadata.st_uid != expected_uid
            or metadata.st_nlink != 1
            or metadata.st_size < 1
            or metadata.st_size > BIND_SECRET_MAX_BYTES
        ):
            raise OwnerProvisioningError("bind secret file is unsafe")
        payload = os.read(descriptor, BIND_SECRET_MAX_BYTES + 1)
        if len(payload) != metadata.st_size or len(payload) > BIND_SECRET_MAX_BYTES:
            raise OwnerProvisioningError("bind secret file is unsafe")
        try:
            value = payload.decode("utf-8", "strict")
        except UnicodeDecodeError:
            raise OwnerProvisioningError("bind secret file is unsafe") from None
        if value.endswith("\n"):
            value = value[:-1]
        if not value or any(ord(character) < 32 or ord(character) == 127 for character in value):
            raise OwnerProvisioningError("bind secret file is unsafe")
        return value
    except OwnerProvisioningError:
        raise
    except (OSError, ValueError):
        raise OwnerProvisioningError("bind secret file is unsafe") from None
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def run_password_setter(argv: tuple[str, ...], payload: bytes) -> None:
    """Run only the reviewed password reset shape; discard all child output."""
    try:
        username_bytes, separator, password_bytes = payload.partition(b"\n")
        username = username_bytes.decode("ascii", "strict")
        password = password_bytes.decode("utf-8", "strict")
        if (
            tuple(argv) != password_setter_argv(tuple(argv)[3] if len(tuple(argv)) > 3 else "")
            or separator != b"\n"
            or len(payload) > 32 + 1 + PASSWORD_MAX_BYTES
            or re.fullmatch(r"[a-z][a-z0-9._-]{0,31}", username, re.ASCII) is None
        ):
            raise ValueError
        _validated_password(lambda: password)
    except Exception:
        raise OwnerProvisioningError("Owner password update failed") from None
    try:
        process = subprocess.Popen(
            list(argv),
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env={"PATH": "/usr/bin:/bin"},
            close_fds=True,
        )
        process.communicate(input=payload, timeout=15)
        if process.returncode != 0:
            raise OwnerProvisioningError("Owner password update failed")
    except subprocess.TimeoutExpired:
        try:
            process.kill()
        except Exception:
            pass
        try:
            process.communicate(timeout=5)
        except Exception:
            pass
        raise OwnerProvisioningError("Owner password update failed") from None
    except OwnerProvisioningError:
        raise
    except Exception:
        raise OwnerProvisioningError("Owner password update failed") from None


class _NoRedirect(urllib_request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _safe_opener():
    return urllib_request.build_opener(urllib_request.ProxyHandler({}), _NoRedirect()).open


class LLDAPHTTPClient:
    """Bounded, fail-closed LLDAP HTTP/GraphQL adapter."""

    def __init__(self, base_url: str = DEFAULT_BASE_URL, *, opener=None, token: str | None = None):
        try:
            parsed = urlsplit(base_url)
            address = ipaddress.ip_address(parsed.hostname or "")
            port = parsed.port
        except (TypeError, ValueError):
            raise OwnerValidationError("invalid LLDAP endpoint") from None
        if (
            parsed.scheme != "http"
            or not address.is_loopback
            or "%" in (parsed.hostname or "")
            or parsed.username is not None
            or parsed.password is not None
            or port is None
            or port == 0
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
        ):
            raise OwnerValidationError("invalid LLDAP endpoint")
        self._base_url = base_url.rstrip("/")
        self._open = opener or _safe_opener()
        self._token = token
        self._group_ids: dict[str, int] = {}

    def _json(self, path: str, payload: dict, *, auth: bool = True) -> dict:
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if auth:
            if not isinstance(self._token, str) or not self._token:
                raise OwnerInventoryError("LLDAP request failed")
            headers["Authorization"] = "Bearer " + self._token
        req = urllib_request.Request(
            self._base_url + path,
            data=json.dumps(payload, separators=(",", ":")).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with self._open(req, timeout=5) as response:
                if getattr(response, "status", 200) != 200:
                    raise ValueError
                raw = response.read(HTTP_RESPONSE_MAX_BYTES + 1)
            if len(raw) > HTTP_RESPONSE_MAX_BYTES:
                raise ValueError
            document = json.loads(raw.decode("utf-8", "strict"))
            if not isinstance(document, dict):
                raise ValueError
            return document
        except Exception:
            raise OwnerInventoryError("LLDAP request failed") from None

    def login_admin(self, username: str, password: str) -> None:
        document = self._json("/auth/simple/login", {"username": username, "password": password}, auth=False)
        token = document.get("token")
        if not isinstance(token, str) or not token or len(token) > 16384:
            raise OwnerInventoryError("LLDAP request failed")
        self._token = token

    def _graphql(self, query: str, variables: dict | None = None) -> dict:
        document = self._json("/api/graphql", {"query": query, "variables": variables or {}})
        if "errors" in document or set(document) != {"data"} or not isinstance(document["data"], dict):
            raise OwnerInventoryError("LLDAP request failed")
        return document["data"]

    def list_users(self) -> tuple[DirectoryUser, ...]:
        data = self._graphql("query InventoryUsers { users { id email } }")
        users = data.get("users")
        if set(data) != {"users"} or not isinstance(users, list) or len(users) > MAX_INVENTORY_ITEMS:
            raise OwnerInventoryError("LLDAP request failed")
        try:
            if not all(isinstance(item, dict) and set(item) == {"id", "email"} for item in users):
                raise ValueError
            return tuple(DirectoryUser(item["id"], item["email"]) for item in users)
        except Exception:
            raise OwnerInventoryError("LLDAP request failed") from None

    def list_groups(self) -> tuple[DirectoryGroup, ...]:
        data = self._graphql("query InventoryGroups { groups { id displayName users { id } } }")
        groups = data.get("groups")
        if set(data) != {"groups"} or not isinstance(groups, list) or len(groups) > MAX_INVENTORY_ITEMS:
            raise OwnerInventoryError("LLDAP request failed")
        result = []
        group_ids: dict[str, int] = {}
        try:
            for item in groups:
                if not isinstance(item, dict) or set(item) != {"id", "displayName", "users"} or not isinstance(item["id"], int) or not isinstance(item["users"], list):
                    raise ValueError
                members = tuple(member["id"] for member in item["users"] if isinstance(member, dict) and set(member) == {"id"})
                if len(members) != len(item["users"]):
                    raise ValueError
                group_ids[item["displayName"]] = item["id"]
                result.append(DirectoryGroup(item["displayName"], members))
            self._group_ids = group_ids
            return tuple(result)
        except Exception:
            raise OwnerInventoryError("LLDAP request failed") from None

    def create_group(self, name: str) -> None:
        data = self._graphql("mutation CreateGroup($name:String!){ createGroup(name:$name){ id } }", {"name": name})
        created = data.get("createGroup")
        if not isinstance(created, dict) or not isinstance(created.get("id"), int):
            raise OwnerProvisioningError("Owner provisioning failed")
        self._group_ids[name] = created["id"]

    def create_user(self, owner: _ValidatedOwnerRequest) -> None:
        data = self._graphql("mutation CreateUser($user:CreateUserInput!){ createUser(user:$user){ id } }", {"user": {"id": owner.username, "email": owner.email, "displayName": owner.display_name}})
        created = data.get("createUser")
        if not isinstance(created, dict) or created.get("id") != owner.username:
            raise OwnerProvisioningError("Owner creation failed")

    def _membership(self, operation: str, username: str, group: str) -> None:
        group_id = self._group_ids.get(group)
        if not isinstance(group_id, int):
            self.list_groups()
            group_id = self._group_ids.get(group)
        if not isinstance(group_id, int):
            raise OwnerProvisioningError("Owner provisioning failed")
        field = "addUserToGroup" if operation == "add" else "removeUserFromGroup"
        data = self._graphql(f"mutation Membership($user:String!,$group:Int!){{ {field}(userId:$user,groupId:$group){{ ok }} }}", {"user": username, "group": group_id})
        result = data.get(field)
        if not isinstance(result, dict) or result.get("ok") is not True:
            raise OwnerProvisioningError("Owner provisioning failed")

    def add_user_to_group(self, username: str, group: str) -> None:
        self._membership("add", username, group)

    def remove_user_from_group(self, username: str, group: str) -> None:
        self._membership("remove", username, group)

    def authenticate(self, username: str, password: str) -> bool:
        try:
            document = self._json("/auth/simple/login", {"username": username, "password": password}, auth=False)
            return isinstance(document.get("token"), str) and bool(document["token"])
        except OwnerInventoryError:
            return False


def build_parser() -> argparse.ArgumentParser:
    parser = RedactedArgumentParser(description="Provision the first household Owner")
    parser.add_argument("--username", required=True)
    parser.add_argument("--email", required=True)
    parser.add_argument("--display-name", required=True)
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL)
    parser.add_argument("--bind-secret-file", default=DEFAULT_BIND_SECRET_PATH)
    return parser


def _decode_password_line(payload: bytes) -> str:
    if payload.endswith(b"\n"):
        payload = payload[:-1]
    if payload.endswith(b"\r"):
        payload = payload[:-1]
    try:
        return payload.decode("utf-8", "strict")
    except UnicodeDecodeError:
        raise OwnerProvisioningError("Owner password is invalid") from None


def _tty_password_reader() -> str:
    descriptor = -1
    previous = None
    try:
        descriptor = os.open("/dev/tty", os.O_RDWR | os.O_CLOEXEC | os.O_NOCTTY)
        previous = termios.tcgetattr(descriptor)
        hidden = previous.copy()
        hidden[3] &= ~termios.ECHO
        termios.tcsetattr(descriptor, termios.TCSANOW, hidden)
        os.write(descriptor, b"Owner password: ")
        payload = bytearray()
        while len(payload) <= PASSWORD_MAX_BYTES:
            character = os.read(descriptor, 1)
            if not character or character == b"\n":
                break
            payload.extend(character)
        os.write(descriptor, b"\n")
        return _decode_password_line(bytes(payload))
    except OSError:
        raise OwnerProvisioningError("Owner password TTY is unavailable") from None
    finally:
        if descriptor >= 0:
            if previous is not None:
                termios.tcsetattr(descriptor, termios.TCSANOW, previous)
            os.close(descriptor)


def main(argv: list[str] | None = None, *, _client_opener=None) -> int:
    try:
        arguments = build_parser().parse_args(argv)
    except CLIUsageError:
        print("invalid command line", file=sys.stderr)
        return 2
    try:
        request = OwnerRequest(arguments.username, arguments.email, arguments.display_name)
        _validate_request(request)
        client = LLDAPHTTPClient(arguments.base_url, opener=_client_opener)
        bind_cache: list[str] = []

        def bind_reader() -> str:
            if not bind_cache:
                bind_cache.append(read_bind_secret(arguments.bind_secret_file))
                client.login_admin("admin", bind_cache[0])
            return bind_cache[0]

        # Login is needed for initial inventory. The Owner password remains
        # unread until the orchestrator proves the inventory is not complete.
        bind_reader()
        result = provision_first_owner(
            request, client, _tty_password_reader, run_password_setter
        )
    except FirstOwnerError as exc:
        print(json.dumps({"status": "error", "message": str(exc)}, separators=(",", ":")))
        return 1
    print(json.dumps({"status": result.status, "username": result.username, "email": result.email}, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
