"""First household Owner validation and directory-state classification.

This module deliberately performs no directory mutation. Task 4 extends the
orchestration seam after this module has classified the complete inventory.
"""

from __future__ import annotations

from dataclasses import dataclass
from itertools import islice
import re
from typing import Iterable, Literal, Protocol
import unicodedata


OwnerStatus = Literal["created", "already-present", "resumed"]
OWNER_GROUP = "wildstone_owners"
PENDING_GROUP = "wildstone_bootstrap_pending"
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
    if owners & pending:
        raise OwnerInventoryError("directory inventory is unsafe")
    if any(member != username for member in owners | pending):
        raise OwnerConflictError("first Owner conflicts with directory inventory")
    if matching and username in owners:
        return OwnerResult("already-present", username, email)
    if matching and username in pending:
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
