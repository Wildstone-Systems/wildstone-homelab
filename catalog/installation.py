"""Strict parsing and canonicalization for catalog installation requests."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import stat
import threading
import time
import unicodedata
import weakref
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
_MAX_TZ_AUTHORITY_WORK = 4 * _MAX_TZ_TAB_BYTES + _MAX_TZ_TAB_LINES + 256
_TIMEZONE_AUTHORITY_SECONDS = 1.0
_TIMEZONE_NAME = re.compile(r"[A-Za-z_+-]+(?:/[A-Za-z0-9_+-]+)+")
_INVALID_REQUEST = "invalid install request"
_CONSTRUCTION_TOKEN = object()
_OPEN_DIRECTORY = (
    os.O_RDONLY
    | getattr(os, "O_CLOEXEC", 0)
    | getattr(os, "O_DIRECTORY", 0)
    | getattr(os, "O_NOFOLLOW", 0)
)
_OPEN_REGULAR = (
    os.O_RDONLY
    | getattr(os, "O_CLOEXEC", 0)
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_NONBLOCK", 0)
)
_clock = time.monotonic
_timezone_cache_lock = threading.Lock()
_timezone_cache: frozenset[str] | None = None
_dto_state_lock = threading.RLock()
_catalog_states: weakref.WeakKeyDictionary[Any, tuple[str, str, str]] = (
    weakref.WeakKeyDictionary()
)
_binding_states: weakref.WeakKeyDictionary[Any, tuple[str, str]] = (
    weakref.WeakKeyDictionary()
)
_options_states: weakref.WeakKeyDictionary[Any, tuple[str, ...]] = (
    weakref.WeakKeyDictionary()
)
_request_states: weakref.WeakKeyDictionary[Any, tuple[Any, ...]] = (
    weakref.WeakKeyDictionary()
)


class _AuthorityMissing(Exception):
    """A TZPATH candidate does not contain the authority files."""


class _AuthorityBudget:
    __slots__ = ("deadline", "work")

    def __init__(self) -> None:
        self.deadline = _clock() + _TIMEZONE_AUTHORITY_SECONDS
        self.work = 0

    def charge(self, amount: int = 1) -> None:
        self.work += amount
        if self.work > _MAX_TZ_AUTHORITY_WORK or _clock() >= self.deadline:
            raise ValidationError(_INVALID_REQUEST)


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
        or "%" in host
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


def _directory_identity(metadata: os.stat_result) -> tuple[int, int, int, int]:
    return (
        metadata.st_dev,
        metadata.st_ino,
        stat.S_IFMT(metadata.st_mode),
        metadata.st_ctime_ns,
    )


def _file_identity(metadata: os.stat_result) -> tuple[int, int, int, int, int, int]:
    return (
        metadata.st_dev,
        metadata.st_ino,
        stat.S_IFMT(metadata.st_mode),
        metadata.st_size,
        metadata.st_mtime_ns,
        metadata.st_ctime_ns,
    )


def _canonical_root(root: Any) -> str:
    if type(root) is not str:
        raise ValidationError(_INVALID_REQUEST)
    components = [] if root == "/" else root[1:].split("/")
    if (
        not os.path.isabs(root)
        or len(root) > MAX_PATH_CHARS
        or root.startswith("//")
        or unicodedata.normalize("NFC", root) != root
        or root != os.path.normpath(root)
        or any(component in {"", ".", ".."} for component in components)
    ):
        raise ValidationError(_INVALID_REQUEST)
    return root


def _open_root_chain(
    root: str, budget: _AuthorityBudget
) -> tuple[int, list[tuple[int, str, int, tuple[int, int, int, int]]], list[int]]:
    descriptors: list[int] = []
    links: list[tuple[int, str, int, tuple[int, int, int, int]]] = []
    try:
        budget.charge()
        current = os.open("/", _OPEN_DIRECTORY)
        descriptors.append(current)
        root_metadata = os.fstat(current)
        budget.charge()
        if not stat.S_ISDIR(root_metadata.st_mode):
            raise ValidationError(_INVALID_REQUEST)
        components = () if root == "/" else root[1:].split("/")
        for component in components:
            try:
                budget.charge()
                child = os.open(component, _OPEN_DIRECTORY, dir_fd=current)
            except FileNotFoundError as exc:
                raise _AuthorityMissing from exc
            descriptors.append(child)
            metadata = os.fstat(child)
            budget.charge()
            if not stat.S_ISDIR(metadata.st_mode):
                raise ValidationError(_INVALID_REQUEST)
            links.append((current, component, child, _directory_identity(metadata)))
            current = child
        return current, links, descriptors
    except BaseException:
        for descriptor in reversed(descriptors):
            try:
                os.close(descriptor)
            except OSError:
                pass
        raise


def _open_authority_file(
    root_descriptor: int, filename: str, budget: _AuthorityBudget
) -> tuple[int, tuple[int, int, int, int, int, int]]:
    try:
        budget.charge()
        descriptor = os.open(filename, _OPEN_REGULAR, dir_fd=root_descriptor)
    except FileNotFoundError as exc:
        raise _AuthorityMissing from exc
    try:
        metadata = os.fstat(descriptor)
        budget.charge()
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_size <= 0
            or metadata.st_size > _MAX_TZ_TAB_BYTES
        ):
            raise ValidationError(_INVALID_REQUEST)
        return descriptor, _file_identity(metadata)
    except BaseException:
        try:
            os.close(descriptor)
        except OSError:
            pass
        raise


def _read_authority_file(
    descriptor: int,
    expected: tuple[int, int, int, int, int, int],
    budget: _AuthorityBudget,
) -> bytes:
    chunks: list[bytes] = []
    remaining = _MAX_TZ_TAB_BYTES + 1
    while remaining:
        budget.charge()
        chunk = os.read(descriptor, min(64 * 1024, remaining))
        if type(chunk) is not bytes:
            raise ValidationError(_INVALID_REQUEST)
        if not chunk:
            break
        budget.charge(len(chunk))
        chunks.append(chunk)
        remaining -= len(chunk)
    content = b"".join(chunks)
    metadata = os.fstat(descriptor)
    budget.charge()
    if (
        len(content) > _MAX_TZ_TAB_BYTES
        or len(content) != expected[3]
        or _file_identity(metadata) != expected
    ):
        raise ValidationError(_INVALID_REQUEST)
    return content


def _revalidate_authority_snapshot(
    links: list[tuple[int, str, int, tuple[int, int, int, int]]],
    root_descriptor: int,
    files: list[tuple[str, int, tuple[int, int, int, int, int, int]]],
    budget: _AuthorityBudget,
) -> None:
    for parent, component, child, expected in links:
        child_metadata = os.fstat(child)
        entry_metadata = os.stat(component, dir_fd=parent, follow_symlinks=False)
        budget.charge(2)
        if (
            _directory_identity(child_metadata) != expected
            or _directory_identity(entry_metadata) != expected
            or not stat.S_ISDIR(entry_metadata.st_mode)
        ):
            raise ValidationError(_INVALID_REQUEST)
    for filename, descriptor, expected in files:
        descriptor_metadata = os.fstat(descriptor)
        entry_metadata = os.stat(filename, dir_fd=root_descriptor, follow_symlinks=False)
        budget.charge(2)
        if (
            _file_identity(descriptor_metadata) != expected
            or _file_identity(entry_metadata) != expected
            or not stat.S_ISREG(entry_metadata.st_mode)
        ):
            raise ValidationError(_INVALID_REQUEST)


def _read_authority_root(root: str, budget: _AuthorityBudget) -> tuple[bytes, ...]:
    root_descriptor, links, descriptors = _open_root_chain(root, budget)
    files: list[tuple[str, int, tuple[int, int, int, int, int, int]]] = []
    try:
        for filename in ("zone1970.tab", "zone.tab"):
            try:
                descriptor, identity = _open_authority_file(
                    root_descriptor, filename, budget
                )
            except _AuthorityMissing:
                continue
            files.append((filename, descriptor, identity))
        if not files:
            raise _AuthorityMissing
        contents = tuple(
            _read_authority_file(descriptor, identity, budget)
            for _, descriptor, identity in files
        )
        _revalidate_authority_snapshot(links, root_descriptor, files, budget)
        return contents
    finally:
        for _, descriptor, _ in reversed(files):
            try:
                os.close(descriptor)
            except OSError:
                pass
        for descriptor in reversed(descriptors):
            try:
                os.close(descriptor)
            except OSError:
                pass


def _load_canonical_timezones() -> frozenset[str]:
    roots = TZPATH
    if type(roots) is not tuple or not 1 <= len(roots) <= _MAX_TZPATH_ROOTS:
        raise ValidationError(_INVALID_REQUEST)
    budget = _AuthorityBudget()
    authority: tuple[bytes, ...] | None = None
    for candidate in roots:
        root = _canonical_root(candidate)
        try:
            authority = _read_authority_root(root, budget)
        except _AuthorityMissing:
            continue
        break
    if authority is None:
        raise ValidationError(_INVALID_REQUEST)

    names = {"UTC"}
    line_count = 0
    for content in authority:
        text = content.decode("utf-8", "strict")
        for line in text.splitlines():
            budget.charge(len(line) + 1)
            line_count += 1
            if line_count > _MAX_TZ_TAB_LINES:
                raise ValidationError(_INVALID_REQUEST)
            if not line or line.startswith("#"):
                continue
            fields = line.split("\t")
            if len(fields) < 3 or _TIMEZONE_NAME.fullmatch(fields[2]) is None:
                raise ValidationError(_INVALID_REQUEST)
            names.add(fields[2])
            if len(names) > _MAX_CANONICAL_TIMEZONES:
                raise ValidationError(_INVALID_REQUEST)
    return frozenset(names)


def _canonical_timezones() -> frozenset[str]:
    global _timezone_cache
    with _timezone_cache_lock:
        if _timezone_cache is None:
            _timezone_cache = _load_canonical_timezones()
        return _timezone_cache


def _refresh_timezone_authority_for_tests() -> None:
    """Clear the one-entry authority cache; intended only for isolated tests."""
    global _timezone_cache
    with _timezone_cache_lock:
        _timezone_cache = None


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
        or any(not 32 <= ord(character) <= 126 for character in value)
        or unicodedata.normalize("NFC", value) != value
        or any(unicodedata.category(character).startswith("C") for character in value)
        or any(component in {"", ".", ".."} for component in value.split("/")[1:])
    ):
        raise ValidationError("invalid binding path")
    return value


class _OpaqueRecord:
    __slots__ = ()
    __hash__ = object.__hash__
    __eq__ = object.__eq__

    def __reduce__(self):
        raise TypeError("serialization is not supported")

    def __reduce_ex__(self, protocol):
        raise TypeError("serialization is not supported")

    def __copy__(self):
        raise TypeError("copy is not supported")

    def __deepcopy__(self, memo):
        raise TypeError("copy is not supported")


class CatalogSelection(_OpaqueRecord):
    __slots__ = ("__weakref__",)

    def __new__(cls, *args: Any, **kwargs: Any):
        if (
            cls is not CatalogSelection
            or kwargs
            or len(args) != 2
            or args[0] is not _CONSTRUCTION_TOKEN
        ):
            raise ValidationError(_INVALID_REQUEST)
        state = _validate_catalog_state(args[1])
        instance = object.__new__(cls)
        with _dto_state_lock:
            _catalog_states[instance] = state
        return instance

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        pass

    id = property(lambda self: _validated_catalog_snapshot(self)[0])
    version = property(lambda self: _validated_catalog_snapshot(self)[1])
    digest = property(lambda self: _validated_catalog_snapshot(self)[2])


class BindingSelection(_OpaqueRecord):
    __slots__ = ("__weakref__",)

    def __new__(cls, *args: Any, **kwargs: Any):
        if (
            cls is not BindingSelection
            or kwargs
            or len(args) != 2
            or args[0] is not _CONSTRUCTION_TOKEN
        ):
            raise ValidationError(_INVALID_REQUEST)
        state = _validate_binding_state(args[1])
        instance = object.__new__(cls)
        with _dto_state_lock:
            _binding_states[instance] = state
        return instance

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        pass

    id = property(lambda self: _validated_binding_snapshot(self)[0])
    path = property(lambda self: _validated_binding_snapshot(self)[1])


class ReviewedOptions(_OpaqueRecord):
    __slots__ = ("__weakref__",)

    def __new__(cls, *args: Any, **kwargs: Any):
        if (
            cls is not ReviewedOptions
            or kwargs
            or len(args) != 2
            or args[0] is not _CONSTRUCTION_TOKEN
        ):
            raise ValidationError(_INVALID_REQUEST)
        state = _validate_options_state(args[1])
        instance = object.__new__(cls)
        with _dto_state_lock:
            _options_states[instance] = state
        return instance

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        pass

    application_origin = property(lambda self: _validated_options_snapshot(self)[0])
    timezone = property(lambda self: _validated_options_snapshot(self)[1])
    homarr_origin = property(lambda self: _validated_options_snapshot(self)[2])
    homarr_board = property(lambda self: _validated_options_snapshot(self)[3])


def _validate_catalog_state(value: Any) -> tuple[str, str, str]:
    try:
        if type(value) is not tuple or len(value) != 3:
            raise ValidationError(_INVALID_REQUEST)
        if (
            validate_project_name(value[0]) != value[0]
            or _matching_text(value[1], _VERSION, "catalog.version") != value[1]
            or _matching_text(value[2], _DIGEST, "catalog.digest") != value[2]
        ):
            raise ValidationError(_INVALID_REQUEST)
        return value
    except Exception:
        raise ValidationError(_INVALID_REQUEST) from None


def _validate_binding_state(value: Any) -> tuple[str, str]:
    try:
        if type(value) is not tuple or len(value) != 2:
            raise ValidationError(_INVALID_REQUEST)
        if (
            validate_project_name(value[0]) != value[0]
            or _canonical_absolute_path(value[1]) != value[1]
        ):
            raise ValidationError(_INVALID_REQUEST)
        return value
    except Exception:
        raise ValidationError(_INVALID_REQUEST) from None


def _validate_options_state(value: Any) -> tuple[str, ...]:
    try:
        if type(value) is not tuple or len(value) not in (2, 4):
            raise ValidationError(_INVALID_REQUEST)
        if (
            _origin(
                value[0],
                "options.application_origin",
                allow_loopback_http=False,
            )
            != value[0]
            or _timezone(value[1]) != value[1]
            or (len(value) == 4 and (_origin(
                value[2],
                "options.homarr_origin",
                allow_loopback_http=True,
            )
            != value[2]
            or _text(value[3], "options.homarr_board") != value[3]))
        ):
            raise ValidationError(_INVALID_REQUEST)
        return value
    except Exception:
        raise ValidationError(_INVALID_REQUEST) from None


def _registered_state(states, value: Any, expected_type: type) -> tuple[Any, ...]:
    if type(value) is not expected_type:
        raise ValidationError(_INVALID_REQUEST)
    try:
        with _dto_state_lock:
            return states[value]
    except Exception:
        raise ValidationError(_INVALID_REQUEST) from None


def _validated_catalog_snapshot(value: Any) -> tuple[str, str, str]:
    return _registered_state(_catalog_states, value, CatalogSelection)


def _validated_binding_snapshot(value: Any) -> tuple[str, str]:
    return _registered_state(_binding_states, value, BindingSelection)


def _validated_options_snapshot(value: Any) -> tuple[str, ...]:
    return _registered_state(_options_states, value, ReviewedOptions)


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


def _request_dict(values: tuple[Any, ...]) -> dict[str, Any]:
    catalog = values[2]
    bindings = values[6]
    options = values[7]
    return {
        "schema_version": values[0],
        "request_id": values[1],
        "catalog": {
            "id": catalog.id,
            "version": catalog.version,
            "digest": catalog.digest,
        },
        "project_name": values[3],
        "service_id": values[4],
        "designated_host": values[5],
        "bindings": [
            {"id": binding.id, "path": binding.path} for binding in bindings
        ],
        "options": {
            "application_origin": options.application_origin,
            "timezone": options.timezone,
            **({"homarr_origin": options.homarr_origin,
                "homarr_board": options.homarr_board} if values[0] == 1 else {}),
        },
    }


def _parse_request(raw: str | bytes) -> "InstallRequestV1":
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
    if type(document["schema_version"]) is not int or document["schema_version"] not in (1, 2):
        raise ValidationError("unsupported schema_version")
    catalog_value = _closed_object(
        document["catalog"], {"id", "version", "digest"}, "catalog"
    )
    catalog = CatalogSelection(
        _CONSTRUCTION_TOKEN,
        (
            validate_project_name(catalog_value["id"]),
            _matching_text(catalog_value["version"], _VERSION, "catalog.version"),
            _matching_text(catalog_value["digest"], _DIGEST, "catalog.digest"),
        ),
    )
    bindings_value = document["bindings"]
    if (
        type(bindings_value) is not list
        or not 1 <= len(bindings_value) <= MAX_COLLECTION_ITEMS
    ):
        raise ValidationError("invalid bindings")
    bindings: list[BindingSelection] = []
    for value in bindings_value:
        value = _closed_object(value, {"id", "path"}, "binding")
        bindings.append(
            BindingSelection(
                _CONSTRUCTION_TOKEN,
                (
                    validate_project_name(value["id"]),
                    _canonical_absolute_path(value["path"]),
                ),
            )
        )
    if not _bindings_are_unique_and_disjoint(bindings):
        raise ValidationError("duplicate or overlapping bindings")
    options_value = _closed_object(
        document["options"],
        ({"application_origin", "timezone", "homarr_origin", "homarr_board"}
         if document["schema_version"] == 1 else {"application_origin", "timezone"}),
        "options",
    )
    options = ReviewedOptions(
        _CONSTRUCTION_TOKEN,
        (
            _origin(
                options_value["application_origin"],
                "options.application_origin",
                allow_loopback_http=False,
            ),
            _timezone(options_value["timezone"]),
            *((_origin(
                options_value["homarr_origin"],
                "options.homarr_origin",
                allow_loopback_http=True,
            ),
            _text(options_value["homarr_board"], "options.homarr_board"))
              if document["schema_version"] == 1 else ()),
        ),
    )
    values = (
        document["schema_version"],
        _matching_text(document["request_id"], _REQUEST_ID, "request_id"),
        catalog,
        validate_project_name(document["project_name"]),
        validate_service_id(document["service_id"]),
        validate_host_id(document["designated_host"]),
        tuple(sorted(bindings, key=lambda item: item.id)),
        options,
    )
    canonical = json.dumps(
        _request_dict(values), ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    digest = hashlib.sha256(canonical).hexdigest()
    return InstallRequestV1(_CONSTRUCTION_TOKEN, values + (canonical, digest))


def _validate_request_state(value: Any) -> tuple[Any, ...]:
    try:
        if type(value) is not tuple or len(value) != 10:
            raise ValidationError(_INVALID_REQUEST)
        if type(value[0]) is not int or value[0] not in (1, 2):
            raise ValidationError(_INVALID_REQUEST)
        _matching_text(value[1], _REQUEST_ID, "request_id")
        _validated_catalog_snapshot(value[2])
        validate_project_name(value[3])
        validate_service_id(value[4])
        validate_host_id(value[5])
        bindings = value[6]
        if (
            type(bindings) is not tuple
            or not 1 <= len(bindings) <= MAX_COLLECTION_ITEMS
        ):
            raise ValidationError(_INVALID_REQUEST)
        for binding in bindings:
            _validated_binding_snapshot(binding)
        if tuple(sorted(bindings, key=lambda item: item.id)) != bindings:
            raise ValidationError(_INVALID_REQUEST)
        if not _bindings_are_unique_and_disjoint(list(bindings)):
            raise ValidationError(_INVALID_REQUEST)
        options = _validated_options_snapshot(value[7])
        if len(options) != (4 if value[0] == 1 else 2):
            raise ValidationError(_INVALID_REQUEST)
        if type(value[8]) is not bytes or type(value[9]) is not str:
            raise ValidationError(_INVALID_REQUEST)
        canonical = json.dumps(
            _request_dict(value[:8]),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        if canonical != value[8] or hashlib.sha256(canonical).hexdigest() != value[9]:
            raise ValidationError(_INVALID_REQUEST)
        return value
    except Exception:
        raise ValidationError(_INVALID_REQUEST) from None


def _validated_request_snapshot(value: Any) -> tuple[Any, ...]:
    return _registered_state(_request_states, value, InstallRequestV1)


class InstallRequestV1(_OpaqueRecord):
    """Compatibility-named parser for closed legacy v1 and basic v2 requests.

    Version 1 canonical bytes/digests remain unchanged. Version 2 has exactly
    two application options and cannot represent dashboard integration inputs.
    """
    __slots__ = ("__weakref__",)

    def __new__(cls, *args: Any, **kwargs: Any):
        if (
            cls is not InstallRequestV1
            or kwargs
            or len(args) != 2
            or args[0] is not _CONSTRUCTION_TOKEN
        ):
            raise ValidationError(_INVALID_REQUEST)
        state = _validate_request_state(args[1])
        instance = object.__new__(cls)
        with _dto_state_lock:
            _request_states[instance] = state
        return instance

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        pass

    schema_version = property(lambda self: _validated_request_snapshot(self)[0])
    request_id = property(lambda self: _validated_request_snapshot(self)[1])
    catalog = property(lambda self: _validated_request_snapshot(self)[2])
    project_name = property(lambda self: _validated_request_snapshot(self)[3])
    service_id = property(lambda self: _validated_request_snapshot(self)[4])
    designated_host = property(lambda self: _validated_request_snapshot(self)[5])
    bindings = property(lambda self: _validated_request_snapshot(self)[6])
    options = property(lambda self: _validated_request_snapshot(self)[7])
    canonical_json = property(lambda self: _validated_request_snapshot(self)[8])
    request_sha256 = property(lambda self: _validated_request_snapshot(self)[9])

    @classmethod
    def from_json(cls, raw: str | bytes) -> "InstallRequestV1":
        if type(raw) not in (str, bytes):
            raise ValidationError(_INVALID_REQUEST)
        try:
            return _parse_request(raw)
        except (
            ValidationError,
            ValueError,
            TypeError,
            OSError,
            UnicodeError,
            OverflowError,
            RecursionError,
        ):
            raise ValidationError(_INVALID_REQUEST) from None

    def as_dict(self) -> dict[str, Any]:
        return _request_dict(_validated_request_snapshot(self))
