"""Strict parsing and canonicalization for catalog installation requests."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import stat
import unicodedata
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import TZPATH, ZoneInfo, ZoneInfoNotFoundError

from catalog.schema import (
    MAX_COLLECTION_ITEMS,
    MAX_PATH_CHARS,
    MAX_TEXT_CHARS,
    ValidationError,
    load_bounded_json,
    validate_host_id,
    validate_project_name,
    validate_service_id,
)

_VERSION = re.compile(r"[1-9][0-9]{0,9}")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_REQUEST_ID = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"
)
_MAX_TZPATH_ROOTS = 16
_MAX_TZ_TAB_BYTES = 1024 * 1024
_MAX_TZ_TAB_LINES = 4096
_MAX_CANONICAL_TIMEZONES = 1024
_TIMEZONE_NAME = re.compile(r"[A-Za-z_+-]+(?:/[A-Za-z0-9_+-]+)+")


def _closed_object(value: Any, fields: set[str], label: str) -> dict[str, Any]:
    if type(value) is not dict or set(value) != fields:
        raise ValidationError(f"invalid {label} fields")
    return value


def _matching_text(value: Any, pattern: re.Pattern[str], label: str) -> str:
    if type(value) is not str or pattern.fullmatch(value) is None:
        raise ValidationError(f"invalid {label}")
    return value


def _text(value: Any, label: str) -> str:
    if (
        type(value) is not str
        or not value
        or len(value) > MAX_TEXT_CHARS
        or unicodedata.normalize("NFC", value) != value
        or any(unicodedata.category(character).startswith("C") for character in value)
    ):
        raise ValidationError(f"invalid {label}")
    return value


def _origin(value: Any, label: str, *, allow_loopback_http: bool) -> str:
    value = _text(value, label)
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError as exc:
        raise ValidationError(f"invalid {label}") from exc
    host = parsed.hostname
    if (
        host is None
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path
        or parsed.query
        or parsed.fragment
        or not host.isascii()
        or host.endswith(".")
    ):
        raise ValidationError(f"invalid {label}")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
        if re.fullmatch(
            r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)(?:\.(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?))*",
            host,
        ) is None:
            raise ValidationError(f"invalid {label}") from None
    is_loopback = host == "localhost" or (address is not None and address.is_loopback)
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        raise ValidationError(f"invalid {label}")
    if parsed.scheme != "https" and not (
        allow_loopback_http and parsed.scheme == "http" and is_loopback
    ):
        raise ValidationError(f"invalid {label}")
    if port is not None and (
        not 1 <= port <= 65535
        or (parsed.scheme == "https" and port == 443)
        or (parsed.scheme == "http" and port == 80)
    ):
        raise ValidationError(f"invalid {label}")
    canonical_host_value = str(address) if address is not None else host
    canonical_host = (
        f"[{canonical_host_value}]"
        if address is not None and address.version == 6
        else canonical_host_value
    )
    canonical = f"{parsed.scheme}://{canonical_host}"
    if port is not None:
        canonical += f":{port}"
    if value != canonical:
        raise ValidationError(f"invalid {label}")
    return value


def _read_timezone_authority(path: str) -> bytes | None:
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ValidationError("canonical timezone authority is unavailable") from exc
    try:
        before = os.fstat(descriptor)
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_size <= 0
            or before.st_size > _MAX_TZ_TAB_BYTES
        ):
            raise ValidationError("canonical timezone authority is unavailable")
        chunks = []
        remaining = _MAX_TZ_TAB_BYTES + 1
        while remaining:
            chunk = os.read(descriptor, min(64 * 1024, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        content = b"".join(chunks)
        after = os.fstat(descriptor)
        if (
            len(content) > _MAX_TZ_TAB_BYTES
            or len(content) != before.st_size
            or (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
            != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
        ):
            raise ValidationError("canonical timezone authority changed during validation")
        return content
    finally:
        os.close(descriptor)


def _canonical_timezones() -> frozenset[str]:
    roots = TZPATH
    if type(roots) is not tuple or not 1 <= len(roots) <= _MAX_TZPATH_ROOTS:
        raise ValidationError("canonical timezone authority is unavailable")
    authority: list[bytes] = []
    for root in roots:
        if type(root) is not str or not os.path.isabs(root):
            raise ValidationError("canonical timezone authority is unavailable")
        root_authority = []
        for filename in ("zone1970.tab", "zone.tab"):
            content = _read_timezone_authority(os.path.join(root, filename))
            if content is not None:
                root_authority.append(content)
        if root_authority:
            authority = root_authority
            break
    if not authority:
        raise ValidationError("canonical timezone authority is unavailable")

    names = {"UTC"}
    line_count = 0
    try:
        for content in authority:
            for line in content.decode("utf-8", "strict").splitlines():
                line_count += 1
                if line_count > _MAX_TZ_TAB_LINES:
                    raise ValidationError("canonical timezone authority exceeds v1 bounds")
                if not line or line.startswith("#"):
                    continue
                fields = line.split("\t")
                if len(fields) < 3:
                    raise ValidationError("canonical timezone authority is invalid")
                name = fields[2]
                if _TIMEZONE_NAME.fullmatch(name) is None:
                    raise ValidationError("canonical timezone authority is invalid")
                names.add(name)
                if len(names) > _MAX_CANONICAL_TIMEZONES:
                    raise ValidationError("canonical timezone authority exceeds v1 bounds")
    except UnicodeError as exc:
        raise ValidationError("canonical timezone authority is invalid") from exc
    return frozenset(names)


def _timezone(value: Any) -> str:
    value = _text(value, "options.timezone")
    if value not in _canonical_timezones():
        raise ValidationError("invalid options.timezone")
    try:
        ZoneInfo(value)
    except (ValueError, ZoneInfoNotFoundError) as exc:
        raise ValidationError("invalid options.timezone") from exc
    return value


def _canonical_absolute_path(value: Any) -> str:
    if (
        type(value) is not str
        or not value.startswith("/")
        or value == "/"
        or len(value) > MAX_PATH_CHARS
        or value.endswith("/")
        or "//" in value
        or "\\" in value
        or unicodedata.normalize("NFC", value) != value
        or any(unicodedata.category(character).startswith("C") for character in value)
        or any(component in {"", ".", ".."} for component in value.split("/")[1:])
    ):
        raise ValidationError("invalid binding path")
    return value


def _bindings_are_unique_and_disjoint(bindings: list[BindingSelection]) -> bool:
    ids = [binding.id for binding in bindings]
    paths = [binding.path.casefold() for binding in bindings]
    if len(ids) != len(set(ids)) or len(paths) != len(set(paths)):
        return False
    return not any(
        left.startswith(right + "/") or right.startswith(left + "/")
        for index, left in enumerate(paths)
        for right in paths[index + 1 :]
    )


@dataclass(frozen=True)
class CatalogSelection:
    id: str
    version: str
    digest: str


@dataclass(frozen=True)
class BindingSelection:
    id: str
    path: str


@dataclass(frozen=True)
class ReviewedOptions:
    application_origin: str
    timezone: str
    homarr_origin: str
    homarr_board: str


@dataclass(frozen=True)
class InstallRequestV1:
    schema_version: int
    request_id: str
    catalog: CatalogSelection
    project_name: str
    service_id: str
    designated_host: str
    bindings: tuple[BindingSelection, ...]
    options: ReviewedOptions

    @classmethod
    def from_json(cls, raw: str | bytes) -> "InstallRequestV1":
        document = _closed_object(
            load_bounded_json(raw),
            {
                "schema_version",
                "request_id",
                "catalog",
                "project_name",
                "service_id",
                "designated_host",
                "bindings",
                "options",
            },
            "install request",
        )
        if type(document["schema_version"]) is not int or document["schema_version"] != 1:
            raise ValidationError("unsupported schema_version")
        catalog = _closed_object(document["catalog"], {"id", "version", "digest"}, "catalog")
        bindings_value = document["bindings"]
        if type(bindings_value) is not list or not 1 <= len(bindings_value) <= MAX_COLLECTION_ITEMS:
            raise ValidationError("invalid bindings")
        bindings = []
        for value in bindings_value:
            value = _closed_object(value, {"id", "path"}, "binding")
            bindings.append(
                BindingSelection(
                    validate_project_name(value["id"]),
                    _canonical_absolute_path(value["path"]),
                )
            )
        if not _bindings_are_unique_and_disjoint(bindings):
            raise ValidationError("duplicate or overlapping bindings")
        options = _closed_object(
            document["options"],
            {"application_origin", "timezone", "homarr_origin", "homarr_board"},
            "options",
        )
        return cls(
            1,
            _matching_text(document["request_id"], _REQUEST_ID, "request_id"),
            CatalogSelection(
                validate_project_name(catalog["id"]),
                _matching_text(catalog["version"], _VERSION, "catalog.version"),
                _matching_text(catalog["digest"], _DIGEST, "catalog.digest"),
            ),
            validate_project_name(document["project_name"]),
            validate_service_id(document["service_id"]),
            validate_host_id(document["designated_host"]),
            tuple(sorted(bindings, key=lambda item: item.id)),
            ReviewedOptions(
                _origin(
                    options["application_origin"],
                    "options.application_origin",
                    allow_loopback_http=False,
                ),
                _timezone(options["timezone"]),
                _origin(
                    options["homarr_origin"],
                    "options.homarr_origin",
                    allow_loopback_http=True,
                ),
                _text(options["homarr_board"], "options.homarr_board"),
            ),
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "request_id": self.request_id,
            "catalog": {
                "id": self.catalog.id,
                "version": self.catalog.version,
                "digest": self.catalog.digest,
            },
            "project_name": self.project_name,
            "service_id": self.service_id,
            "designated_host": self.designated_host,
            "bindings": [
                {"id": binding.id, "path": binding.path} for binding in self.bindings
            ],
            "options": {
                "application_origin": self.options.application_origin,
                "timezone": self.options.timezone,
                "homarr_origin": self.options.homarr_origin,
                "homarr_board": self.options.homarr_board,
            },
        }

    @property
    def canonical_json(self) -> bytes:
        return json.dumps(
            self.as_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")

    @property
    def request_sha256(self) -> str:
        return hashlib.sha256(self.canonical_json).hexdigest()
