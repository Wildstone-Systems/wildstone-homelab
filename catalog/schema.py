"""Strict, dependency-free parsers for versioned catalog contracts."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import math
import os
import re
import stat
import sys
import threading
import time
import unicodedata
from dataclasses import dataclass, field
from itertools import islice
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Mapping


_ID = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?")
_VERSION = re.compile(r"[1-9][0-9]{0,9}")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_SERVICE_ID = re.compile(r"svc_[0-9a-f]{32}")
_HOST_ID = re.compile(r"host_[0-9a-f]{32}")
_GIT_OBJECT = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_DNS = re.compile(r"(?=.{1,253}\Z)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)*[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_SERVICE_NAME = re.compile(r"[a-z0-9](?:[a-z0-9._-]{0,62}[a-z0-9])?")
_ENV_REFERENCE = re.compile(r"(?:\$[A-Za-z_][A-Za-z0-9_]*|\$\{[A-Za-z_][A-Za-z0-9_]*\})")
_CREDENTIAL_URL = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s/@]*:[^\s/@]+@")
_CREDENTIAL_DSN = re.compile(r"(?:^|[;\s])(?:password|passwd|pwd)\s*=\s*[^;\s]+", re.IGNORECASE)
_SOURCE_ASSIGNMENT = re.compile(r"\s*(?:-\s*)?(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*[:=]\s*(.*?)\s*")
_MALFORMED_SOURCE_ASSIGNMENT = re.compile(
    r"\s*(?:-\s*)?['\"]?(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)['\"]?\s*[:=]"
)
_HOST_PROJECTION_ROOT = "/run/wildstone/secrets/current"
# Every inventoried YAML file is rendering-capable source and must stay within
# the v1 block-style safe subset, including overrides and nested definitions.
_YAML_DEFINITION_SUFFIXES = frozenset({".yaml", ".yml"})

# Version-1 hostile-input budgets. These are contract limits, not tuning knobs.
MAX_RAW_JSON_BYTES = 1024 * 1024
MAX_KNOWN_HOSTS = 256
MAX_HOST_ASSIGNMENTS = 1024
MAX_PROJECT_FILES = 256
# Regular files and total namespace objects are independent bounds: directories
# consume object capacity but never regular-file or byte capacity.
MAX_PROJECT_OBJECTS = 256
MAX_SIBLING_PROJECTS = 255
MAX_PROJECT_FILE_BYTES = 4 * 1024 * 1024
MAX_PROJECT_TOTAL_BYTES = 16 * 1024 * 1024
MAX_OPERATION_PROJECT_FILES = 4096
MAX_OPERATION_PROJECT_BYTES = 64 * 1024 * 1024
MAX_PROJECT_DEPTH = 16
MAX_PROJECT_COMPONENT_BYTES = 255
MAX_PROJECT_PATH_BYTES = 4096
MAX_COLLECTION_ITEMS = 256
MAX_JSON_DEPTH = 32
MAX_JSON_INTEGER_DIGITS = 128
MAX_JSON_FLOAT_CHARS = 128
MAX_PATH_CHARS = 1024
MAX_TEXT_CHARS = 128
# Object work is independent from regular-file and byte budgets. For O namespace
# objects, D <= O+1 directories (including the root). Initial inventory costs
# 2 + 2*(O+D) <= 4O+4; final root/namespace/content revalidation costs
# 2 + O+D <= 2O+3; one bounded semantic dispatch costs 1. ProjectMetadata may
# consult one primary plus 255 siblings, so the finite ceiling covers 256 full
# (6O+8)-unit lifecycles. ProjectMetadata also snapshots and revalidates the
# projects/ parent: each pass costs one root open, one enumeration, and one unit
# per primary/sibling entry; final validation also reopens the parent pathname.
# The 30-second deadline remains independently enforced.
_MAX_OBJECT_WORK_PER_INVENTORY = 6 * MAX_PROJECT_OBJECTS + 8
_MAX_SIBLING_NAMESPACE_WORK = 2 * ((1 + MAX_SIBLING_PROJECTS) + 2) + 1
MAX_OPERATION_OBJECT_WORK = (
    (1 + MAX_SIBLING_PROJECTS) * _MAX_OBJECT_WORK_PER_INVENTORY
    + _MAX_SIBLING_NAMESPACE_WORK
)
# A full 64 MiB operation is read and SHA-256 digested twice. Thirty seconds
# preserves a conservative CI/host I/O margin while keeping validation finite.
VALIDATION_DEADLINE_SECONDS = 30.0
_READ_CHUNK_BYTES = 64 * 1024
_USAGE_COUNTER_CEILING = sys.maxsize


@dataclass(frozen=True)
class OperationLimits:
    elapsed_seconds: float = 30.0
    filesystem_entries: int = 65536
    filesystem_files: int = 4096
    filesystem_bytes: int = 64 * 1024 * 1024
    validation_objects: int = MAX_OPERATION_OBJECT_WORK
    git_calls: int = 0
    git_output_bytes: int = 0
    subprocesses: int = 8
    subprocess_output_bytes: int = 16 * 1024 * 1024
    subprocess_seconds: float = 30.0


@dataclass(frozen=True)
class OperationUsage:
    filesystem_entries: int
    filesystem_files: int
    filesystem_bytes: int
    validation_objects: int
    git_calls: int
    git_output_bytes: int
    subprocesses: int
    subprocess_output_bytes: int
    subprocess_seconds: float


@dataclass
class OperationBudget:
    """One aggregate work budget shared by an entire publication operation."""

    limits: OperationLimits
    deadline: float
    clock: Callable[[], float] = time.monotonic
    filesystem_entries: int = 0
    filesystem_files: int = 0
    filesystem_bytes: int = 0
    validation_objects: int = 0
    git_calls: int = 0
    git_output_bytes: int = 0
    subprocesses: int = 0
    subprocess_output_bytes: int = 0
    subprocess_seconds: float = 0.0
    _active_subprocess_started: float | None = None
    _lock: threading.RLock = field(
        default_factory=threading.RLock, repr=False, compare=False,
    )

    @classmethod
    def start(
        cls, limits: OperationLimits, *, clock: Callable[[], float] = time.monotonic,
    ) -> "OperationBudget":
        if (
            not isinstance(limits, OperationLimits)
            or limits.elapsed_seconds <= 0
            or limits.subprocess_seconds <= 0
            or any(value < 0 for value in (
                limits.filesystem_entries, limits.filesystem_files,
                limits.filesystem_bytes, limits.validation_objects,
                limits.git_calls, limits.git_output_bytes, limits.subprocesses,
                limits.subprocess_output_bytes,
            ))
        ):
            raise ValidationError("publication work budget is invalid")
        return cls(limits, clock() + limits.elapsed_seconds, clock)

    def check(self) -> None:
        with self._lock:
            self._check_unlocked(self.clock())

    def _check_unlocked(self, now: float) -> None:
        if now >= self.deadline:
            raise ValidationError("publication work budget exhausted")

    def exhausted(self) -> bool:
        """Report whether further charged work can no longer be guaranteed."""
        with self._lock:
            now = self.clock()
            return (
                now >= self.deadline
                or self.filesystem_entries >= self.limits.filesystem_entries
                or self.filesystem_files >= self.limits.filesystem_files
                or self.filesystem_bytes >= self.limits.filesystem_bytes
                or self.validation_objects >= self.limits.validation_objects
                or self.git_calls >= self.limits.git_calls
                or self.git_output_bytes >= self.limits.git_output_bytes
                or self.subprocesses >= self.limits.subprocesses
                or self.subprocess_output_bytes >= self.limits.subprocess_output_bytes
                or self.subprocess_seconds >= self.limits.subprocess_seconds
            )

    def remaining_seconds(self, local_limit: float) -> float:
        with self._lock:
            now = self.clock()
            self._check_unlocked(now)
            return min(local_limit, self.deadline - now)

    def charge_validation_object(self) -> None:
        with self._lock:
            self._check_unlocked(self.clock())
            self.validation_objects += 1
            if self.validation_objects > self.limits.validation_objects:
                raise ValidationError("publication work budget exhausted")

    def charge_filesystem_entry(self) -> None:
        with self._lock:
            self._check_unlocked(self.clock())
            self.filesystem_entries += 1
            if self.filesystem_entries > self.limits.filesystem_entries:
                raise ValidationError("publication work budget exhausted")

    def charge_namespace_entry(self) -> None:
        """Charge one observed, created, removed, or renamed namespace entry."""
        self.charge_filesystem_entry()

    def charge_file_operation(self) -> None:
        """Charge one file read, creation, metadata change, or durability action."""
        with self._lock:
            self._check_unlocked(self.clock())
            self.filesystem_files += 1
            if self.filesystem_files > self.limits.filesystem_files:
                raise ValidationError("publication work budget exhausted")

    def ensure_filesystem_bytes(self, size: int) -> None:
        """Refuse before an allocation or I/O whose exact size is already known."""
        with self._lock:
            self._check_unlocked(self.clock())
            self._ensure_filesystem_bytes_unlocked(size)

    def _ensure_filesystem_bytes_unlocked(self, size: int) -> None:
        if type(size) is not int or size < 0:
            raise ValidationError("publication work budget exhausted")
        if self.filesystem_bytes + size > self.limits.filesystem_bytes:
            raise ValidationError("publication work budget exhausted")

    def charge_filesystem_bytes(self, size: int) -> None:
        """Charge exact bytes after a successful bounded read or write."""
        with self._lock:
            self._check_unlocked(self.clock())
            self._ensure_filesystem_bytes_unlocked(size)
            self.filesystem_bytes += size

    def charge_durable_inspection(self) -> None:
        """Charge one parse, identity check, fsync, chmod, or state classification."""
        self.charge_validation_object()

    def charge_file_read(self, size: int) -> None:
        with self._lock:
            self.charge_file_operation()
            self.charge_filesystem_bytes(size)

    def charge_git(self, output_bytes: int) -> None:
        with self._lock:
            self._check_unlocked(self.clock())
            self.git_calls += 1
            self.git_output_bytes += output_bytes
            if (
                self.git_calls > self.limits.git_calls
                or self.git_output_bytes > self.limits.git_output_bytes
            ):
                raise ValidationError("publication work budget exhausted")

    def start_subprocess(self, local_limit: float) -> float:
        with self._lock:
            now = self.clock()
            self._check_unlocked(now)
            if self._active_subprocess_started is not None:
                raise ValidationError("publication work budget exhausted")
            remaining_global = min(local_limit, self.deadline - now)
            remaining_subprocess = self.limits.subprocess_seconds - self.subprocess_seconds
            if remaining_subprocess <= 0:
                raise ValidationError("publication work budget exhausted")
            self.subprocesses += 1
            if self.subprocesses > self.limits.subprocesses:
                raise ValidationError("publication work budget exhausted")
            self._active_subprocess_started = now
            return min(remaining_global, remaining_subprocess)

    def finish_subprocess(self) -> None:
        with self._lock:
            now = self.clock()
            started = self._active_subprocess_started
            if started is None:
                raise ValidationError("publication work budget exhausted")
            self._active_subprocess_started = None
            self.subprocess_seconds += max(0.0, now - started)
            if self.subprocess_seconds > self.limits.subprocess_seconds:
                raise ValidationError("publication work budget exhausted")
            self._check_unlocked(now)

    def charge_subprocess_output(self, size: int) -> None:
        with self._lock:
            self._check_unlocked(self.clock())
            self.subprocess_output_bytes += size
            if self.subprocess_output_bytes > self.limits.subprocess_output_bytes:
                raise ValidationError("publication work budget exhausted")

    def usage_snapshot(self) -> OperationUsage:
        """Return immutable actual usage; theoretical limits are never reported."""
        with self._lock:
            self._check_unlocked(self.clock())
            if self._active_subprocess_started is not None:
                raise ValidationError("publication work budget exhausted")
            return OperationUsage(
                self.filesystem_entries, self.filesystem_files, self.filesystem_bytes,
                self.validation_objects, self.git_calls, self.git_output_bytes,
                self.subprocesses, self.subprocess_output_bytes, self.subprocess_seconds,
            )

    def absorb_usage(self, usage: OperationUsage) -> None:
        """Atomically charge one completed nested operation's actual usage."""
        if type(usage) is not OperationUsage:
            raise ValidationError("publication work budget exhausted")
        integer_values = (
            usage.filesystem_entries, usage.filesystem_files, usage.filesystem_bytes,
            usage.validation_objects, usage.git_calls, usage.git_output_bytes,
            usage.subprocesses, usage.subprocess_output_bytes,
        )
        if any(
            type(value) is not int or value < 0 or value > _USAGE_COUNTER_CEILING
            for value in integer_values
        ):
            raise ValidationError("publication work budget exhausted")
        seconds = usage.subprocess_seconds
        if type(seconds) is int:
            valid_seconds = 0 <= seconds <= _USAGE_COUNTER_CEILING
        elif type(seconds) is float:
            valid_seconds = math.isfinite(seconds) and seconds >= 0
        else:
            valid_seconds = False
        if not valid_seconds:
            raise ValidationError("publication work budget exhausted")
        with self._lock:
            self._check_unlocked(self.clock())
            values = (
                self.filesystem_entries + usage.filesystem_entries,
                self.filesystem_files + usage.filesystem_files,
                self.filesystem_bytes + usage.filesystem_bytes,
                self.validation_objects + usage.validation_objects,
                self.git_calls + usage.git_calls,
                self.git_output_bytes + usage.git_output_bytes,
                self.subprocesses + usage.subprocesses,
                self.subprocess_output_bytes + usage.subprocess_output_bytes,
                self.subprocess_seconds + usage.subprocess_seconds,
            )
            ceilings = (
                self.limits.filesystem_entries, self.limits.filesystem_files,
                self.limits.filesystem_bytes, self.limits.validation_objects,
                self.limits.git_calls, self.limits.git_output_bytes,
                self.limits.subprocesses, self.limits.subprocess_output_bytes,
                self.limits.subprocess_seconds,
            )
            if any(value > ceiling for value, ceiling in zip(values, ceilings)):
                raise ValidationError("publication work budget exhausted")
            (
                self.filesystem_entries, self.filesystem_files, self.filesystem_bytes,
                self.validation_objects, self.git_calls, self.git_output_bytes,
                self.subprocesses, self.subprocess_output_bytes, self.subprocess_seconds,
            ) = values


class ValidationError(ValueError):
    """Raised when catalog input is unsafe, ambiguous, or unsupported."""


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValidationError("duplicate JSON object key")
        result[key] = value
    return result


def _parse_json_integer(token: str) -> int:
    if len(token.removeprefix("-")) > MAX_JSON_INTEGER_DIGITS:
        raise ValidationError("invalid JSON")
    try:
        return int(token)
    except (MemoryError, OverflowError, ValueError) as exc:
        raise ValidationError("invalid JSON") from exc


def _parse_json_float(token: str) -> float:
    if len(token.removeprefix("-")) > MAX_JSON_FLOAT_CHARS:
        raise ValidationError("invalid JSON")
    try:
        value = float(token)
    except (MemoryError, OverflowError, ValueError) as exc:
        raise ValidationError("invalid JSON") from exc
    if not math.isfinite(value):
        raise ValidationError("invalid JSON")
    return value


def _check_deadline(deadline: float) -> None:
    if time.monotonic() > deadline:
        raise ValidationError("validation exceeded v1 work budget")


@dataclass
class _ValidationBudget:
    deadline: float
    max_operation_project_files: int = MAX_OPERATION_PROJECT_FILES
    max_operation_project_bytes: int = MAX_OPERATION_PROJECT_BYTES
    max_operation_object_work: int = MAX_OPERATION_OBJECT_WORK
    project_files: int = 0
    project_bytes: int = 0
    object_work: int = 0
    operation: OperationBudget | None = None

    def charge_object(self) -> None:
        _check_deadline(self.deadline)
        if self.operation is not None:
            self.operation.charge_validation_object()
            self.operation.charge_filesystem_entry()
        self.object_work += 1
        if self.object_work > self.max_operation_object_work:
            raise ValidationError("project inventory exceeds v1 bounds")

    def charge_file(self, size: int) -> None:
        _check_deadline(self.deadline)
        if self.operation is not None:
            self.operation.charge_file_read(size)
        self.project_files += 1
        self.project_bytes += size
        if (
            self.project_files > self.max_operation_project_files
            or self.project_bytes > self.max_operation_project_bytes
        ):
            raise ValidationError("project inventory exceeds v1 bounds")

    def charge_repeated_file(self, size: int) -> None:
        """Charge a real repeat read only to the publication-wide budget."""
        _check_deadline(self.deadline)
        if self.operation is not None:
            self.operation.charge_file_read(size)


def _validate_json_shape(value: Any, deadline: float, depth: int = 0) -> None:
    _check_deadline(deadline)
    if depth > MAX_JSON_DEPTH:
        raise ValidationError("JSON document exceeds v1 bounds")
    if isinstance(value, dict):
        if len(value) > MAX_COLLECTION_ITEMS:
            raise ValidationError("JSON document exceeds v1 bounds")
        for item in value.values():
            _validate_json_shape(item, deadline, depth + 1)
    elif isinstance(value, list):
        if len(value) > MAX_COLLECTION_ITEMS:
            raise ValidationError("JSON document exceeds v1 bounds")
        for item in value:
            _validate_json_shape(item, deadline, depth + 1)
    elif isinstance(value, float) and not math.isfinite(value):
        raise ValidationError("invalid JSON")


def _load(raw: str | bytes, deadline: float | None = None) -> Any:
    if not isinstance(raw, (str, bytes)):
        raise ValidationError("JSON input must be text or bytes")
    deadline = time.monotonic() + VALIDATION_DEADLINE_SECONDS if deadline is None else deadline
    try:
        raw_size = len(raw) if isinstance(raw, bytes) else len(raw.encode("utf-8"))
    except UnicodeEncodeError as exc:
        raise ValidationError("invalid JSON") from exc
    if raw_size > MAX_RAW_JSON_BYTES:
        raise ValidationError("JSON input exceeds v1 bounds")
    try:
        value = json.loads(
            raw,
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=lambda _value: (_ for _ in ()).throw(ValidationError("invalid JSON")),
            parse_int=_parse_json_integer,
            parse_float=_parse_json_float,
        )
    except ValidationError:
        raise
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError, OverflowError, ValueError) as exc:
        raise ValidationError("invalid JSON") from exc
    _validate_json_shape(value, deadline)
    return value


def load_bounded_json(raw: str | bytes) -> Any:
    """Load untrusted JSON under catalog v1 byte, shape, and time budgets."""
    try:
        return _load(raw)
    except ValidationError as exc:
        raise ValidationError("invalid JSON") from exc
    except (
        MemoryError,
        RecursionError,
        UnicodeError,
        json.JSONDecodeError,
        OverflowError,
        ValueError,
    ) as exc:
        raise ValidationError("invalid JSON") from exc


def _object(value: Any, keys: set[str], path: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValidationError(f"{path} must be an object")
    if keys - value.keys() or value.keys() - keys:
        raise ValidationError(f"invalid object fields at {path}")
    return value


def _array(value: Any, path: str) -> list[Any]:
    if not isinstance(value, list):
        raise ValidationError(f"{path} must be an array")
    if len(value) > MAX_COLLECTION_ITEMS:
        raise ValidationError(f"{path} exceeds v1 bounds")
    return value


def _validate_public_identifier(
    value: object, pattern: re.Pattern[str], label: str,
) -> str:
    if (
        type(value) is not str
        or not value
        or unicodedata.normalize("NFC", value) != value
        or any(unicodedata.category(character).startswith("C") for character in value)
        or pattern.fullmatch(value) is None
    ):
        raise ValidationError(f"invalid {label}")
    return value


def validate_project_name(value: object) -> str:
    """Return one exact canonical public project identifier."""

    return _validate_public_identifier(value, _ID, "project name")


def validate_service_id(value: object) -> str:
    """Return one exact canonical public service identifier."""

    return _validate_public_identifier(value, _SERVICE_ID, "service id")


def validate_host_id(value: object) -> str:
    """Return one exact canonical public host identifier."""

    return _validate_public_identifier(value, _HOST_ID, "host id")


def validate_canonical_project_path(value: object, project_name: object) -> str:
    """Bind one canonical ``projects/<name>`` path to its validated name."""

    name = validate_project_name(project_name)
    if type(value) is not str:
        raise ValidationError("unsafe canonical project path")
    path = validate_project_relative_path(value)
    if path != "projects/" + name:
        raise ValidationError("unsafe canonical project path")
    return path


def _string(value: Any, pattern: re.Pattern[str] | None, path: str) -> str:
    if pattern is _ID:
        return validate_project_name(value)
    if pattern is _SERVICE_ID:
        return validate_service_id(value)
    if pattern is _HOST_ID:
        return validate_host_id(value)
    if type(value) is not str or not value or (pattern is not None and pattern.fullmatch(value) is None):
        raise ValidationError(f"invalid {path}")
    return value


def _bounded_text(value: Any, path: str, maximum: int = MAX_TEXT_CHARS) -> str:
    value = _string(value, None, path)
    if len(value) > maximum or any(ord(character) < 32 or ord(character) == 127 for character in value):
        raise ValidationError(f"invalid {path}")
    return value


def _integer(value: Any, path: str, minimum: int = 1, maximum: int = 65535) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValidationError(f"invalid {path}")
    return value


def _boolean(value: Any, path: str) -> bool:
    if type(value) is not bool:
        raise ValidationError(f"invalid {path}")
    return value


def _schema_version(value: Any) -> int:
    if type(value) is not int or value != 1:
        raise ValidationError("unsupported schema_version")
    return value


def validate_project_relative_path(value: object) -> str:
    """Return one canonical project-relative path or fail closed.

    Ordinary ASCII spaces are allowed inside a component, but never at a
    component boundary. All other Unicode whitespace and every category-C
    code point are excluded so accepted inventory paths are journal-safe.
    """

    if type(value) is not str or not value or len(value) > MAX_PATH_CHARS:
        raise ValidationError("unsafe project-relative path")
    try:
        encoded = value.encode("utf-8", "strict")
    except UnicodeError as exc:
        raise ValidationError("unsafe project-relative path") from exc
    if (
        len(encoded) > MAX_PROJECT_PATH_BYTES
        or value.startswith("/")
        or value.endswith("/")
        or "//" in value
        or "\\" in value
        or unicodedata.normalize("NFC", value) != value
    ):
        raise ValidationError("unsafe project-relative path")
    components = value.split("/")
    if len(components) > MAX_PROJECT_DEPTH:
        raise ValidationError("unsafe project-relative path")
    for component in components:
        try:
            component_bytes = component.encode("utf-8", "strict")
        except UnicodeError as exc:
            raise ValidationError("unsafe project-relative path") from exc
        if (
            component in {"", ".", ".."}
            or len(component_bytes) > MAX_PROJECT_COMPONENT_BYTES
            or component[0].isspace()
            or component[-1].isspace()
            or any(
                unicodedata.category(character).startswith("C")
                or (character.isspace() and character != " ")
                for character in component
            )
        ):
            raise ValidationError("unsafe project-relative path")
    return value


def _safe_relative_path(value: Any, path: str) -> str:
    try:
        return validate_project_relative_path(value)
    except ValidationError as exc:
        raise ValidationError(f"unsafe {path}") from exc


def _safe_absolute_path(value: Any, path: str) -> str:
    value = _string(value, None, path)
    if (
        len(value) > MAX_PATH_CHARS
        or not value.startswith("/")
        or value == "/"
        or "//" in value
        or "\\" in value
        or unicodedata.normalize("NFC", value) != value
        or any(ord(character) < 32 or ord(character) == 127 for character in value)
        or any(part in {"", ".", ".."} for part in value.split("/")[1:])
    ):
        raise ValidationError(f"unsafe {path}")
    return value


def _safe_v3_absolute_path(value: Any, path: str) -> str:
    value = _safe_absolute_path(value, path)
    if any(not 32 <= ord(character) <= 126 for character in value):
        raise ValidationError(f"unsafe {path}")
    return value


def _contains_forbidden_text(value: Any, forbidden: set[str]) -> bool:
    if isinstance(value, str):
        return any(item in value for item in forbidden)
    if isinstance(value, list):
        return any(_contains_forbidden_text(item, forbidden) for item in value)
    if isinstance(value, dict):
        return any(
            _contains_forbidden_text(key, forbidden) or _contains_forbidden_text(item, forbidden)
            for key, item in value.items()
        )
    return False


def _paths_casefold_overlap(paths: list[str]) -> bool:
    folded = [path.casefold() for path in paths]
    for index, left in enumerate(folded):
        for right in folded[index + 1:]:
            if left == right or left.startswith(right + "/") or right.startswith(left + "/"):
                return True
    return False


def _has_credential_name_suffix(normalized: str) -> bool:
    if normalized in {"SECRET_KEY_BASE", "AWS_SECRET_ACCESS_KEY"}:
        return True
    parts = tuple(normalized.split("_"))
    suffixes = (
        ("PASSWORD",),
        ("PASS",),
        ("PASSWD",),
        ("PWD",),
        ("SECRET",),
        ("TOKEN",),
        ("ACCESS", "TOKEN"),
        ("API", "KEY"),
        ("ACCESS", "KEY"),
        ("PRIVATE", "KEY"),
        ("CREDENTIAL",),
        ("CREDENTIALS",),
    )
    return any(len(parts) >= len(suffix) and parts[-len(suffix):] == suffix for suffix in suffixes)


def _is_credential_environment_name(name: str) -> bool:
    normalized = name.upper()
    return not normalized.endswith("_FILE") and _has_credential_name_suffix(normalized)


def _is_credential_file_environment_name(name: str) -> bool:
    normalized = name.upper()
    return normalized.endswith("_FILE") and _has_credential_name_suffix(normalized[:-5])


def _valid_secret_file_reference(value: str) -> bool:
    if value == "/dev/null":
        return True
    if not value.startswith("/run/secrets/") or value == "/run/secrets/":
        return False
    try:
        _safe_absolute_path(value, "rendered secret file reference")
    except ValidationError:
        return False
    return True


def _credential_entry_violation(name: str, value: str | None) -> str | None:
    text = "" if value is None else value
    if not text or _ENV_REFERENCE.fullmatch(text) is not None:
        return None
    has_credential_value = _CREDENTIAL_URL.search(text) is not None or _CREDENTIAL_DSN.search(text) is not None
    if _is_credential_file_environment_name(name):
        if has_credential_value or not _valid_secret_file_reference(text):
            return "file"
        return None
    if _is_credential_environment_name(name) or has_credential_value:
        return "plaintext"
    return None


def _validate_environment(environment: Any) -> None:
    if environment is None:
        return
    entries: list[tuple[str, Any]] = []
    if isinstance(environment, dict):
        entries = list(environment.items())
    elif isinstance(environment, list):
        for item in environment:
            if not isinstance(item, str):
                raise ValidationError("invalid rendered environment")
            name, separator, value = item.partition("=")
            entries.append((name, value if separator else None))
    else:
        raise ValidationError("invalid rendered environment")

    for name, value in entries:
        if not isinstance(name, str) or not name:
            raise ValidationError("invalid rendered environment")
        if value is not None and not isinstance(value, str):
            raise ValidationError("invalid rendered environment")
        violation = _credential_entry_violation(name, value)
        if violation == "file":
            raise ValidationError("invalid rendered secret file reference")
        if violation == "plaintext":
            raise ValidationError("rendered environment contains projected plaintext")


def _canonical_compose_port(value: Any, category: str) -> int:
    if type(value) is int:
        port = value
    elif isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,4}", value) is not None:
        port = int(value)
    else:
        raise ValidationError(f"invalid Compose {category} port")
    if not 1 <= port <= 65535:
        raise ValidationError(f"invalid Compose {category} port")
    return port


def _canonical_exposed_port(value: Any) -> int:
    if isinstance(value, str):
        match = re.fullmatch(r"([1-9][0-9]{0,4})/(tcp|udp|sctp)", value)
        if match is not None:
            return _canonical_compose_port(match.group(1), "exposed")
    return _canonical_compose_port(value, "exposed")


def _canonical_host_ip(value: Any) -> bool:
    if not isinstance(value, str) or not value or "%" in value:
        return False
    if any(ord(character) < 32 or ord(character) == 127 for character in value):
        return False
    try:
        parsed = ipaddress.ip_address(value)
    except ValueError:
        return False
    return str(parsed) == value


def _validated_compose_ports(service: dict[str, Any]) -> set[int]:
    exposed = service.get("expose", [])
    published = service.get("ports", [])
    if not isinstance(exposed, list):
        raise ValidationError("invalid Compose exposed ports")
    if not isinstance(published, list):
        raise ValidationError("invalid Compose published ports")
    result = {_canonical_exposed_port(value) for value in exposed}
    allowed = {"target", "published", "protocol", "mode", "host_ip", "app_protocol", "name"}
    for entry in published:
        if not isinstance(entry, dict) or "target" not in entry or set(entry) - allowed:
            raise ValidationError("invalid Compose published port")
        result.add(_canonical_compose_port(entry["target"], "published"))
        if "published" in entry:
            _canonical_compose_port(entry["published"], "published")
        if "protocol" in entry and entry["protocol"] not in {"tcp", "udp", "sctp"}:
            raise ValidationError("invalid Compose published port")
        if "mode" in entry and entry["mode"] not in {"host", "ingress"}:
            raise ValidationError("invalid Compose published port")
        if "host_ip" in entry and not _canonical_host_ip(entry["host_ip"]):
            raise ValidationError("invalid Compose published port")
        for field in ("app_protocol", "name"):
            if field in entry and (
                not isinstance(entry[field], str)
                or not entry[field]
                or not entry[field].isascii()
                or any(ord(character) < 32 or ord(character) == 127 for character in entry[field])
            ):
                raise ValidationError("invalid Compose published port")
    return result


def _canonical_absolute_root(value: str | Path, field: str) -> Path:
    message = f"{field} must use canonical absolute POSIX spelling"
    try:
        spelling = os.fspath(value)
    except TypeError as exc:
        raise ValidationError(message) from exc
    if not isinstance(spelling, str):
        raise ValidationError(message)
    try:
        _safe_absolute_path(spelling, field.replace("_", " "))
    except ValidationError as exc:
        raise ValidationError(message) from exc
    return Path(spelling)


def _canonical_project_root(value: str | Path) -> Path:
    return _canonical_absolute_root(value, "project_root")


def _open_real_directory(path: Path) -> int:
    absolute = Path(os.path.abspath(path))
    flags = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open("/", flags)
    try:
        for component in absolute.parts[1:]:
            try:
                child = os.open(component, flags, dir_fd=descriptor)
            except OSError as exc:
                raise ValidationError("project root must not contain symlinks") from exc
            os.close(descriptor)
            descriptor = child
        if not stat.S_ISDIR(os.fstat(descriptor).st_mode):
            raise ValidationError("project root must be a real directory")
        result = descriptor
        descriptor = -1
        return result
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def _strip_yaml_comment(line: str) -> tuple[str, bool]:
    quote: str | None = None
    index = 0
    while index < len(line):
        character = line[index]
        if quote == '"' and character == "\\" and index + 1 < len(line):
            index += 2
            continue
        if quote == "'" and character == "'" and index + 1 < len(line) and line[index + 1] == "'":
            index += 2
            continue
        if character in "'\"":
            if quote is None:
                quote = character
            elif quote == character:
                quote = None
        elif character == "#" and quote is None:
            return line[:index], True
        index += 1
    return line, quote is None


def _find_unquoted_source_delimiter(value: str) -> int | None:
    quote: str | None = None
    index = 0
    while index < len(value):
        character = value[index]
        if quote == '"' and character == "\\" and index + 1 < len(value):
            index += 2
            continue
        if quote == "'" and character == "'" and index + 1 < len(value) and value[index + 1] == "'":
            index += 2
            continue
        if character in "'\"":
            if quote is None:
                quote = character
            elif quote == character:
                quote = None
        elif quote is None and character in ":=":
            return index
        index += 1
    return None


def _unwrap_source_quotes(value: str) -> str:
    value = value.strip()
    if len(value) < 2 or value[0] not in "'\"":
        return value
    quote = value[0]
    index = 1
    while index < len(value):
        character = value[index]
        if quote == '"' and character == "\\" and index + 1 < len(value):
            index += 2
            continue
        if quote == "'" and character == "'" and index + 1 < len(value) and value[index + 1] == "'":
            index += 2
            continue
        if character == quote:
            return value[1:-1] if index == len(value) - 1 else value
        index += 1
    return value


def _parse_source_assignment(line: str) -> tuple[str, str | None, bool] | None:
    uncommented, balanced = _strip_yaml_comment(line)
    value = uncommented.strip()
    if value.startswith("-") and len(value) > 1 and value[1].isspace():
        value = value[1:].lstrip()
    if value.startswith("export "):
        value = value[7:].lstrip()
    value = _unwrap_source_quotes(value)
    delimiter = _find_unquoted_source_delimiter(value)
    if delimiter is None:
        malformed = _MALFORMED_SOURCE_ASSIGNMENT.match(uncommented)
        if not balanced and malformed is not None:
            return malformed.group(1), None, False
        return None
    name = _unwrap_source_quotes(value[:delimiter])
    assigned = _unwrap_source_quotes(value[delimiter + 1:])
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) is None:
        malformed = _MALFORMED_SOURCE_ASSIGNMENT.match(uncommented)
        if not balanced and malformed is not None:
            return malformed.group(1), None, False
        return None
    return name, assigned or None, balanced


def _contains_yaml_explicit_mapping(content: bytes, deadline: float) -> bool:
    text = content.decode("utf-8", errors="ignore")
    for line in text.splitlines():
        _check_deadline(deadline)
        quote: str | None = None
        index = 0
        while index < len(line):
            if index % 4096 == 0:
                _check_deadline(deadline)
            character = line[index]
            if quote == '"' and character == "\\" and index + 1 < len(line):
                index += 2
                continue
            if quote == "'" and character == "'" and index + 1 < len(line) and line[index + 1] == "'":
                index += 2
                continue
            if character in "'\"":
                if quote is None:
                    quote = character
                elif quote == character:
                    quote = None
                index += 1
                continue
            if quote is None and character == "#":
                break
            token_start = index == 0 or line[index - 1].isspace() or line[index - 1] == "-"
            token_end = index + 1 == len(line) or line[index + 1].isspace()
            if quote is None and token_start and token_end and character in "?:":
                return True
            index += 1
    return False


def _contains_unsupported_yaml_syntax(content: bytes, deadline: float) -> bool:
    text = content.decode("utf-8", errors="ignore")
    for line in text.splitlines():
        _check_deadline(deadline)
        quote: str | None = None
        index = 0
        while index < len(line):
            if index % 4096 == 0:
                _check_deadline(deadline)
            character = line[index]
            if quote is not None:
                # The v1 scanner does not interpret YAML escapes. Reject them
                # instead of validating a spelling different from YAML's value.
                if character == "\\":
                    return True
                if quote == "'" and character == "'" and index + 1 < len(line) and line[index + 1] == "'":
                    return True
                if character == quote:
                    quote = None
                index += 1
                continue
            if character == "#":
                break
            if character in "'\"":
                quote = character
                index += 1
                continue
            token_start = index == 0 or line[index - 1].isspace() or line[index - 1] in ":,-?"
            if token_start and character in "&*":
                if index + 1 < len(line) and (line[index + 1].isalnum() or line[index + 1] in "_-"):
                    return True
            if token_start and character == "!":
                if index + 1 < len(line) and not line[index + 1].isspace():
                    return True
            if token_start and line.startswith("<<", index):
                cursor = index + 2
                while cursor < len(line) and line[cursor].isspace():
                    cursor += 1
                if cursor < len(line) and line[cursor] == ":":
                    return True
            index += 1
    return False


def _contains_unquoted_yaml_flow(content: bytes, deadline: float) -> bool:
    if not any(delimiter in content for delimiter in (b"{", b"}", b"[", b"]")):
        return False
    text = content.decode("utf-8", errors="ignore")
    for line in text.splitlines():
        _check_deadline(deadline)
        uncommented, _ = _strip_yaml_comment(line)
        quote: str | None = None
        index = 0
        while index < len(uncommented):
            if index % 4096 == 0:
                _check_deadline(deadline)
            character = uncommented[index]
            if quote == '"' and character == "\\" and index + 1 < len(uncommented):
                index += 2
                continue
            if quote == "'" and character == "'" and index + 1 < len(uncommented) and uncommented[index + 1] == "'":
                index += 2
                continue
            if character in "'\"":
                if quote is None:
                    quote = character
                elif quote == character:
                    quote = None
                index += 1
                continue
            if quote is None and character == "$" and uncommented.startswith("${", index):
                reference = _ENV_REFERENCE.match(uncommented, index)
                if reference is not None and reference.group(0).startswith("${"):
                    index = reference.end()
                    continue
            if quote is None and character in "{}[]":
                return True
            index += 1
    return False


def _contains_projected_plaintext(content: bytes, deadline: float) -> bool:
    _check_deadline(deadline)
    if b"-----BEGIN " in content:
        return True
    has_host_projection = _HOST_PROJECTION_ROOT.encode("ascii") in content
    if not has_host_projection and b":" not in content and b"=" not in content:
        return False
    text = content.decode("utf-8", errors="ignore")
    for line in text.splitlines():
        _check_deadline(deadline)
        uncommented, _ = _strip_yaml_comment(line)
        if _HOST_PROJECTION_ROOT in uncommented:
            return True
        assignment = _parse_source_assignment(line)
        if assignment is not None:
            name, value, balanced = assignment
            if not balanced and (
                _is_credential_environment_name(name) or _is_credential_file_environment_name(name)
            ):
                return True
            violation = _credential_entry_violation(name, value)
            if violation is not None:
                return True
            if _is_credential_environment_name(name) or _is_credential_file_environment_name(name):
                continue
        if _CREDENTIAL_URL.search(uncommented) is not None or _CREDENTIAL_DSN.search(uncommented) is not None:
            return True
    return False


def _contains_structured_plaintext(value: Any, deadline: float) -> bool:
    def entry_contains_plaintext(name: str, item: Any) -> bool:
        if not isinstance(item, (str, type(None))):
            return _is_credential_environment_name(name) or _is_credential_file_environment_name(name)
        return _credential_entry_violation(name, item) is not None

    def scan(item: Any) -> bool:
        _check_deadline(deadline)
        if isinstance(item, str):
            if "-----BEGIN " in item:
                return True
            for line in item.splitlines():
                match = _SOURCE_ASSIGNMENT.fullmatch(line)
                if match is not None:
                    name, assigned = match.groups()
                    assigned = assigned.strip("'\"")
                    if _is_credential_environment_name(name) or _is_credential_file_environment_name(name):
                        if entry_contains_plaintext(name, assigned):
                            return True
                        continue
                if _CREDENTIAL_URL.search(line) is not None or _CREDENTIAL_DSN.search(line) is not None:
                    return True
            return False
        if isinstance(item, list):
            return any(scan(child) for child in item)
        if isinstance(item, dict):
            for name, child in item.items():
                if entry_contains_plaintext(name, child) or scan(name) or scan(child):
                    return True
        return False

    return scan(value)


def _contains_structured_json_plaintext(content: bytes, deadline: float) -> bool:
    return _contains_structured_plaintext(_load(content, deadline), deadline)


def _validate_project_entry_name(relative: str) -> None:
    try:
        validate_project_relative_path(relative)
    except ValidationError as exc:
        if type(relative) is str and len(relative.split("/")) > MAX_PROJECT_DEPTH:
            raise ValidationError("project inventory exceeds v1 bounds") from exc
        raise ValidationError("unsafe project inventory path") from exc
    parts = {part.casefold() for part in Path(relative).parts}
    basename = Path(relative).name.casefold()
    forbidden = {".git", ".env", "data", "database", "databases", "log", "logs", "runtime", "socket", "sockets", "volume", "volumes", "backup", "backups"}
    if parts & forbidden or basename.startswith(".env.") or basename.endswith((".db", ".sqlite", ".sqlite3", ".log", ".sock")):
        raise ValidationError("forbidden project inventory category")
    if re.search(r"(?:^|[-_.])(key|token|password)(?:[-_.]|$)", basename):
        raise ValidationError("forbidden project inventory category")


def _read_regular_file(descriptor: int, expected: os.stat_result, deadline: float) -> bytes:
    if expected.st_size > MAX_PROJECT_FILE_BYTES:
        raise ValidationError("project inventory exceeds v1 bounds")
    chunks: list[bytes] = []
    remaining = expected.st_size
    while remaining:
        _check_deadline(deadline)
        chunk = os.read(descriptor, min(_READ_CHUNK_BYTES, remaining))
        if not chunk:
            raise ValidationError("project object changed during validation")
        chunks.append(chunk)
        remaining -= len(chunk)
    if os.read(descriptor, 1):
        raise ValidationError("project object changed during validation")
    observed = os.fstat(descriptor)
    if (observed.st_dev, observed.st_ino, observed.st_size) != (expected.st_dev, expected.st_ino, expected.st_size):
        raise ValidationError("project object changed during validation")
    return b"".join(chunks)


def _same_project_object(observed: os.stat_result, expected: os.stat_result) -> bool:
    return (
        observed.st_dev,
        observed.st_ino,
        observed.st_mode,
        observed.st_nlink,
        observed.st_size,
    ) == (
        expected.st_dev,
        expected.st_ino,
        expected.st_mode,
        expected.st_nlink,
        expected.st_size,
    )


def _revalidate_project_namespace(
    root_fd: int,
    snapshots: dict[str, os.stat_result],
    digests: dict[str, bytes],
    children: dict[tuple[str, ...], tuple[str, ...]],
    budget: _ValidationBudget,
) -> None:
    flags = os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0)

    def verify(directory_fd: int, prefix: tuple[str, ...]) -> None:
        budget.charge_object()
        expected_names = children.get(prefix, ())
        try:
            with os.scandir(directory_fd) as entries:
                observed_names = tuple(sorted(entry.name for entry in islice(entries, MAX_PROJECT_OBJECTS + 1)))
        except OSError as exc:
            raise ValidationError("project namespace changed during validation") from exc
        if observed_names != expected_names:
            raise ValidationError("project namespace changed during validation")
        for name in expected_names:
            budget.charge_object()
            relative_parts = (*prefix, name)
            relative = "/".join(relative_parts)
            expected = snapshots[relative]
            try:
                child_fd = os.open(name, flags, dir_fd=directory_fd)
            except OSError as exc:
                raise ValidationError("project namespace changed during validation") from exc
            try:
                observed = os.fstat(child_fd)
                if not _same_project_object(observed, expected):
                    raise ValidationError("project namespace changed during validation")
                if stat.S_ISDIR(expected.st_mode):
                    verify(child_fd, relative_parts)
                elif stat.S_ISREG(expected.st_mode):
                    budget.charge_repeated_file(expected.st_size)
                    content = _read_regular_file(child_fd, expected, budget.deadline)
                    if hashlib.sha256(content).digest() != digests[relative]:
                        raise ValidationError("project file changed during validation")
            finally:
                os.close(child_fd)

    verify(root_fd, ())


@dataclass(frozen=True)
class _ProjectInventory:
    files: dict[str, bytes]
    root: Path
    root_identity: os.stat_result
    snapshots: dict[str, os.stat_result]
    digests: dict[str, bytes]
    children: dict[tuple[str, ...], tuple[str, ...]]
    root_descriptor: int | None = None

    def __getitem__(self, relative: str) -> bytes:
        return self.files[relative]

    def revalidate(self, budget: _ValidationBudget) -> None:
        budget.charge_object()
        root_fd = (
            _open_real_directory(self.root)
            if self.root_descriptor is None else os.dup(self.root_descriptor)
        )
        try:
            if not _same_project_object(os.fstat(root_fd), self.root_identity):
                raise ValidationError("project root changed during validation")
            _revalidate_project_namespace(root_fd, self.snapshots, self.digests, self.children, budget)
            if not _same_project_object(os.fstat(root_fd), self.root_identity):
                raise ValidationError("project root changed during validation")
            budget.charge_object()
            reopened_fd = (
                _open_real_directory(self.root)
                if self.root_descriptor is None else os.dup(self.root_descriptor)
            )
            try:
                if not _same_project_object(os.fstat(reopened_fd), self.root_identity):
                    raise ValidationError("project root changed during validation")
            finally:
                os.close(reopened_fd)
        finally:
            os.close(root_fd)


@dataclass(frozen=True)
class ProjectInventoryFile:
    """One retained regular file from a bounded project snapshot."""

    path: str
    executable: bool
    content: bytes


def _inventory_project(
    root: Path, budget: _ValidationBudget, root_descriptor: int | None = None,
) -> _ProjectInventory:
    deadline = budget.deadline
    budget.charge_object()
    root_fd = _open_real_directory(root) if root_descriptor is None else os.dup(root_descriptor)
    root_identity = os.fstat(root_fd)
    inventory: dict[str, bytes] = {}
    snapshots: dict[str, os.stat_result] = {}
    digests: dict[str, bytes] = {}
    children: dict[tuple[str, ...], tuple[str, ...]] = {}
    seen: set[str] = set()
    total_bytes = 0
    object_count = 0
    flags = os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0)

    def scan(directory_fd: int, prefix: tuple[str, ...], depth: int) -> None:
        nonlocal total_bytes, object_count
        budget.charge_object()
        if depth > MAX_PROJECT_DEPTH:
            raise ValidationError("project inventory exceeds v1 bounds")
        try:
            with os.scandir(directory_fd) as entries:
                names = sorted(entry.name for entry in islice(entries, MAX_PROJECT_OBJECTS + 1))
        except OSError as exc:
            raise ValidationError("unreadable project inventory") from exc
        if len(names) > MAX_PROJECT_OBJECTS:
            raise ValidationError("project object limit exceeded")
        children[prefix] = tuple(names)
        for name in names:
            budget.charge_object()
            object_count += 1
            if object_count > MAX_PROJECT_OBJECTS:
                raise ValidationError("project object limit exceeded")
            relative = "/".join((*prefix, name))
            _validate_project_entry_name(relative)
            folded = relative.casefold()
            if folded in seen:
                raise ValidationError("case-colliding project inventory paths")
            seen.add(folded)
            try:
                child_fd = os.open(name, flags, dir_fd=directory_fd)
            except OSError as exc:
                raise ValidationError("unsafe project object") from exc
            try:
                observed = os.fstat(child_fd)
                snapshots[relative] = observed
                if stat.S_ISDIR(observed.st_mode):
                    scan(child_fd, (*prefix, name), depth + 1)
                elif stat.S_ISREG(observed.st_mode) and observed.st_nlink == 1:
                    if len(inventory) >= MAX_PROJECT_FILES:
                        raise ValidationError("project inventory exceeds v1 bounds")
                    if observed.st_size > MAX_PROJECT_FILE_BYTES or total_bytes + observed.st_size > MAX_PROJECT_TOTAL_BYTES:
                        raise ValidationError("project inventory exceeds v1 bounds")
                    budget.charge_file(observed.st_size)
                    content = _read_regular_file(child_fd, observed, deadline)
                    digests[relative] = hashlib.sha256(content).digest()
                    total_bytes += len(content)
                    contains_plaintext = False
                    suffix = Path(relative).suffix.casefold()
                    if suffix in _YAML_DEFINITION_SUFFIXES:
                        if _contains_yaml_explicit_mapping(content, deadline):
                            raise ValidationError("explicit-key YAML syntax is forbidden")
                        if _contains_unsupported_yaml_syntax(content, deadline):
                            raise ValidationError("unsupported YAML syntax is forbidden")
                        if _contains_unquoted_yaml_flow(content, deadline):
                            raise ValidationError("flow-style YAML collections are forbidden")
                    if relative != "compose.rendered.json":
                        if suffix == ".json":
                            contains_plaintext = _contains_structured_json_plaintext(content, deadline)
                        else:
                            contains_plaintext = _contains_projected_plaintext(content, deadline)
                    if contains_plaintext:
                        raise ValidationError("projected plaintext is forbidden")
                    inventory[relative] = content
                else:
                    raise ValidationError("unsafe project object")
            finally:
                os.close(child_fd)

    try:
        scan(root_fd, (), 0)
        _revalidate_project_namespace(root_fd, snapshots, digests, children, budget)
        budget.charge_object()
        reopened_fd = _open_real_directory(root) if root_descriptor is None else os.dup(root_descriptor)
        try:
            reopened = os.fstat(reopened_fd)
            retained = os.fstat(root_fd)
            if not _same_project_object(reopened, root_identity) or not _same_project_object(retained, root_identity):
                raise ValidationError("project root changed during validation")
        finally:
            os.close(reopened_fd)
        return _ProjectInventory(
            inventory, root, root_identity, snapshots, digests, children,
            root_descriptor,
        )
    finally:
        os.close(root_fd)


def inventory_project_files(
    project_root: str | Path, *, root_descriptor: int | None = None,
    operation_budget: OperationBudget | None = None,
) -> tuple[ProjectInventoryFile, ...]:
    """Read and revalidate one exact project root without pathname file reads."""

    root = _canonical_project_root(project_root)
    deadline = (
        operation_budget.deadline if operation_budget is not None
        else time.monotonic() + VALIDATION_DEADLINE_SECONDS
    )
    budget = (
        _ValidationBudget(deadline)
        if operation_budget is None
        else _ValidationBudget(deadline, operation=operation_budget)
    )
    inventory = _inventory_project(root, budget, root_descriptor)
    files = tuple(
        ProjectInventoryFile(
            relative,
            bool(inventory.snapshots[relative].st_mode & 0o111),
            content,
        )
        for relative, content in sorted(inventory.files.items())
    )
    return files


@dataclass(frozen=True)
class _SiblingNamespace:
    root: Path
    root_identity: os.stat_result
    entries: dict[str, os.stat_result]
    primary_name: str
    root_descriptor: int | None = None

    @property
    def sibling_names(self) -> tuple[str, ...]:
        return tuple(name for name in sorted(self.entries) if name != self.primary_name)

    def revalidate(self, budget: _ValidationBudget) -> None:
        budget.charge_object()
        root_fd = (
            _open_real_directory(self.root)
            if self.root_descriptor is None else os.dup(self.root_descriptor)
        )
        try:
            if not _same_project_object(os.fstat(root_fd), self.root_identity):
                raise ValidationError("sibling namespace changed during validation")
            observed = _read_sibling_namespace(root_fd, budget)
            if set(observed) != set(self.entries):
                raise ValidationError("sibling namespace changed during validation")
            for name, expected in self.entries.items():
                if not _same_project_object(observed[name], expected):
                    raise ValidationError("sibling namespace changed during validation")
            budget.charge_object()
            reopened_fd = (
                _open_real_directory(self.root)
                if self.root_descriptor is None else os.dup(self.root_descriptor)
            )
            try:
                if not _same_project_object(os.fstat(reopened_fd), self.root_identity):
                    raise ValidationError("sibling namespace changed during validation")
            finally:
                os.close(reopened_fd)
        finally:
            os.close(root_fd)


def _read_sibling_namespace(root_fd: int, budget: _ValidationBudget) -> dict[str, os.stat_result]:
    budget.charge_object()
    maximum_entries = 1 + MAX_SIBLING_PROJECTS
    try:
        with os.scandir(root_fd) as directory_entries:
            names = sorted(entry.name for entry in islice(directory_entries, maximum_entries + 1))
    except OSError as exc:
        raise ValidationError("invalid sibling namespace") from exc
    if len(names) > maximum_entries:
        raise ValidationError("sibling namespace limit exceeded")
    if len({name.casefold() for name in names}) != len(names):
        raise ValidationError("invalid sibling namespace entry")

    flags = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0)
    entries: dict[str, os.stat_result] = {}
    for name in names:
        budget.charge_object()
        if _ID.fullmatch(name) is None:
            raise ValidationError("invalid sibling namespace entry")
        try:
            child_fd = os.open(name, flags, dir_fd=root_fd)
        except OSError as exc:
            raise ValidationError("invalid sibling namespace entry") from exc
        try:
            observed = os.fstat(child_fd)
            if not stat.S_ISDIR(observed.st_mode):
                raise ValidationError("invalid sibling namespace entry")
            entries[name] = observed
        finally:
            os.close(child_fd)
    return entries


def _snapshot_sibling_namespace(
    root: Path,
    primary_inventory: _ProjectInventory,
    budget: _ValidationBudget,
    parent_descriptor: int | None = None,
) -> _SiblingNamespace:
    budget.charge_object()
    parent = root.parent
    parent_fd = (
        _open_real_directory(parent)
        if parent_descriptor is None else os.dup(parent_descriptor)
    )
    try:
        parent_identity = os.fstat(parent_fd)
        entries = _read_sibling_namespace(parent_fd, budget)
        primary = entries.get(root.name)
        if primary is None or not _same_project_object(primary, primary_inventory.root_identity):
            raise ValidationError("invalid sibling namespace")
        return _SiblingNamespace(
            parent, parent_identity, entries, root.name, parent_descriptor,
        )
    finally:
        os.close(parent_fd)


@dataclass(frozen=True)
class CatalogProject:
    catalog_project_id: str
    catalog_project_version: str
    catalog_project_digest: str
    template_root: str
    metadata_template: str


@dataclass(frozen=True)
class BundledCatalog:
    schema_version: int
    catalog_id: str
    catalog_version: str
    projects: tuple[CatalogProject, ...]

    @classmethod
    def from_json(
        cls, raw: str | bytes, source_root: str | Path,
        *, operation_budget: OperationBudget | None = None,
        source_root_descriptor: int | None = None,
    ) -> "BundledCatalog":
        source = _canonical_absolute_root(source_root, "catalog source_root")
        deadline = (
            operation_budget.deadline if operation_budget is not None
            else time.monotonic() + VALIDATION_DEADLINE_SECONDS
        )
        budget = (
            _ValidationBudget(deadline)
            if operation_budget is None
            else _ValidationBudget(deadline, operation=operation_budget)
        )
        document = _object(_load(raw, deadline), {"schema_version", "catalog_id", "catalog_version", "projects"}, "catalog")
        projects = []
        for index, item in enumerate(_array(document["projects"], "catalog.projects")):
            _check_deadline(deadline)
            value = _object(
                item,
                {"catalog_project_id", "catalog_project_version", "catalog_project_digest", "template_root", "metadata_template"},
                f"catalog.projects[{index}]",
            )
            metadata_template = value["metadata_template"]
            if metadata_template != "project.metadata.json":
                raise ValidationError("invalid metadata_template")
            project_id = _string(value["catalog_project_id"], _ID, "catalog_project_id")
            template_root = _safe_relative_path(value["template_root"], "template_root")
            if template_root != f"projects/{project_id}":
                raise ValidationError("template_root must exactly match catalog_project_id")
            projects.append(
                CatalogProject(
                    project_id,
                    _string(value["catalog_project_version"], _VERSION, "catalog_project_version"),
                    _string(value["catalog_project_digest"], _DIGEST, "catalog_project_digest"),
                    template_root,
                    metadata_template,
                )
            )
        identities = [(item.catalog_project_id.casefold(), item.catalog_project_version) for item in projects]
        paths = [item.template_root.casefold() for item in projects]
        if len(identities) != len(set(identities)) or len(paths) != len(set(paths)):
            raise ValidationError("duplicate or case-colliding catalog project")
        for left_index, left in enumerate(paths):
            for right in paths[left_index + 1:]:
                if left.startswith(right + "/") or right.startswith(left + "/"):
                    raise ValidationError("overlapping template roots")
        template_inventories: list[_ProjectInventory] = []
        template_descriptors: list[int] = []
        try:
            for project in projects:
                _check_deadline(deadline)
                template = source.joinpath(*project.template_root.split("/"))
                template_fd: int | None = None
                try:
                    if source_root_descriptor is not None:
                        template_fd = os.dup(source_root_descriptor)
                        for component in PurePosixPath(project.template_root).parts:
                            child = os.open(
                                component,
                                os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0),
                                dir_fd=template_fd,
                            )
                            os.close(template_fd)
                            template_fd = child
                    template_inventories.append(
                        _inventory_project(template, budget)
                        if template_fd is None
                        else _inventory_project(
                            template, budget, root_descriptor=template_fd,
                        )
                    )
                    if template_fd is not None:
                        template_descriptors.append(template_fd)
                        template_fd = None
                except ValidationError:
                    raise
                except OSError as exc:
                    raise ValidationError("catalog template root is unavailable") from exc
                finally:
                    if template_fd is not None:
                        os.close(template_fd)
            _check_deadline(deadline)
            for template_inventory in template_inventories:
                template_inventory.revalidate(budget)
        finally:
            for template_descriptor in reversed(template_descriptors):
                os.close(template_descriptor)
        return cls(
            _schema_version(document["schema_version"]),
            _string(document["catalog_id"], _ID, "catalog_id"),
            _string(document["catalog_version"], _VERSION, "catalog_version"),
            tuple(projects),
        )


@dataclass(frozen=True)
class CatalogReference:
    id: str
    version: str
    digest: str


@dataclass(frozen=True)
class HomarrLink:
    label: str
    visibility: str


@dataclass(frozen=True)
class Route:
    hostname: str
    target_service: str
    target_port: int
    visibility: str
    homarr: HomarrLink


@dataclass(frozen=True)
class RequiredMount:
    source: str
    target: str
    read_only: bool
    create_host_path: bool
    id: str | None = None


@dataclass(frozen=True)
class PersistentStorage:
    id: str
    kind: str
    source: str
    target: str
    role: str | None = None
    create_host_path: bool | None = None
    continuity: str | None = None


@dataclass(frozen=True)
class InstallationBindingPolicy:
    id: str
    target: str
    kind: str
    read_only: bool
    create_policy: str
    uid: int
    gid: int
    mode: str
    mountpoint_required: bool
    expected_mount_source: str | None
    allowed_filesystems: tuple[str, ...]
    minimum_free_bytes: int | None


@dataclass(frozen=True)
class InstallationPolicy:
    bindings: tuple[InstallationBindingPolicy, ...]


@dataclass(frozen=True)
class SecretReference:
    name: str
    runtime_path: str


@dataclass(frozen=True)
class HealthCheck:
    service: str
    kind: str


@dataclass(frozen=True)
class Recovery:
    prerequisites: tuple[str, ...]
    restore_order: tuple[str, ...]
    single_writer: bool


@dataclass(frozen=True)
class Backup:
    consistency: str
    encryption: str
    retention: str
    artifacts: tuple[str, ...]


@dataclass(frozen=True)
class Evidence:
    service_id: str
    configuration_commit: str
    latest_restore_evidence: str | None


def _validate_sibling_global_fields(
    document: dict[str, Any],
    directory_name: str,
    deadline: float,
) -> tuple[str, str, tuple[str, ...]]:
    service_id = _string(document["service_id"], _SERVICE_ID, "sibling.service_id")
    project_name = _string(document["project_name"], _ID, "sibling.project_name")
    if project_name != directory_name or project_name.casefold() != directory_name.casefold():
        raise ValidationError("invalid sibling directory binding")

    evidence = _object(
        document["evidence"],
        {"service_id", "configuration_commit", "latest_restore_evidence"},
        "sibling.evidence",
    )
    evidence_service_id = _string(evidence["service_id"], _SERVICE_ID, "sibling.evidence.service_id")
    _string(evidence["configuration_commit"], _GIT_OBJECT, "sibling.evidence.configuration_commit")
    latest = evidence["latest_restore_evidence"]
    if latest is not None:
        _bounded_text(latest, "sibling.evidence.latest_restore_evidence", MAX_PATH_CHARS)
    if evidence_service_id != service_id:
        raise ValidationError("invalid sibling evidence binding")

    hostnames: list[str] = []
    for index, item in enumerate(_array(document["routes"], "sibling.routes")):
        _check_deadline(deadline)
        route = _object(
            item,
            {"hostname", "target_service", "target_port", "visibility", "homarr"},
            f"sibling.route[{index}]",
        )
        hostnames.append(_string(route["hostname"], _DNS, "sibling.route.hostname"))
    return service_id, project_name, tuple(hostnames)


@dataclass(frozen=True)
class ProjectMetadata:
    schema_version: int
    service_id: str
    project_name: str
    designated_host: str
    desired_configuration_sha256: str
    catalog: CatalogReference | None
    routes: tuple[Route, ...]
    required_mounts: tuple[RequiredMount, ...]
    persistent_storage: tuple[PersistentStorage, ...]
    secret_references: tuple[SecretReference, ...]
    health_checks: tuple[HealthCheck, ...]
    recovery: Recovery
    backup: Backup
    evidence: Evidence
    installation: InstallationPolicy | None

    @classmethod
    def from_json(
        cls,
        raw: str | bytes,
        project_root: str | Path,
        known_hosts: Mapping[str, object],
        *,
        project_root_descriptor: int | None = None,
        project_parent_descriptor: int | None = None,
        operation_budget: OperationBudget | None = None,
    ) -> "ProjectMetadata":
        deadline = (
            operation_budget.deadline if operation_budget is not None
            else time.monotonic() + VALIDATION_DEADLINE_SECONDS
        )
        budget = (
            _ValidationBudget(deadline)
            if operation_budget is None
            else _ValidationBudget(deadline, operation=operation_budget)
        )
        base_keys = {
            "schema_version", "service_id", "project_name", "designated_host",
            "desired_configuration_sha256", "catalog", "routes", "required_mounts",
            "persistent_storage", "secret_references", "health_checks", "recovery",
            "backup", "evidence",
        }
        loaded = _load(raw, deadline)
        if (
            type(loaded) is not dict
            or type(loaded.get("schema_version")) is not int
            or loaded["schema_version"] not in {1, 2, 3}
        ):
            raise ValidationError("unsupported schema_version")
        schema_version = loaded["schema_version"]
        keys = base_keys | ({"installation"} if schema_version == 3 else set())
        document = _object(loaded, keys, "metadata")
        catalog = document["catalog"]
        reference = None
        if catalog is not None:
            catalog = _object(catalog, {"id", "version", "digest"}, "metadata.catalog")
            reference = CatalogReference(
                _string(catalog["id"], _ID, "catalog.id"),
                _string(catalog["version"], _VERSION, "catalog.version"),
                _string(catalog["digest"], _DIGEST, "catalog.digest"),
            )

        routes = []
        for index, item in enumerate(_array(document["routes"], "metadata.routes")):
            _check_deadline(deadline)
            route = _object(item, {"hostname", "target_service", "target_port", "visibility", "homarr"}, f"route[{index}]")
            homarr = _object(route["homarr"], {"label", "visibility"}, f"route[{index}].homarr")
            visibility = _string(route["visibility"], None, "route.visibility")
            homarr_visibility = _string(homarr["visibility"], None, "homarr.visibility")
            if visibility != "household" or homarr_visibility != "household":
                raise ValidationError("unsupported visibility")
            routes.append(Route(
                _string(route["hostname"], _DNS, "route.hostname"),
                _string(route["target_service"], None, "route.target_service"),
                _integer(route["target_port"], "route.target_port"),
                visibility,
                HomarrLink(_bounded_text(homarr["label"], "homarr.label"), homarr_visibility),
            ))

        metadata_path = (
            _safe_v3_absolute_path if schema_version == 3 else _safe_absolute_path
        )
        mounts = []
        for index, item in enumerate(_array(document["required_mounts"], "metadata.required_mounts")):
            _check_deadline(deadline)
            mount_keys = {"source", "target", "read_only", "create_host_path"}
            if schema_version == 3:
                mount_keys.add("id")
            mount = _object(item, mount_keys, f"required_mount[{index}]")
            create = _boolean(mount["create_host_path"], "create_host_path")
            if create:
                raise ValidationError("create_host_path must be false")
            mounts.append(RequiredMount(
                metadata_path(mount["source"], "mount.source"),
                metadata_path(mount["target"], "mount.target"),
                _boolean(mount["read_only"], "mount.read_only"),
                create,
                _string(mount["id"], _ID, "mount.id") if schema_version == 3 else None,
            ))

        storage = []
        for index, item in enumerate(_array(document["persistent_storage"], "metadata.persistent_storage")):
            _check_deadline(deadline)
            storage_keys = (
                {"id", "kind", "source", "target"}
                if schema_version == 1 else
                {"id", "kind", "role", "source", "target", "create_host_path", "continuity"}
            )
            entry = _object(item, storage_keys, f"persistent_storage[{index}]")
            if entry["kind"] != "bind":
                raise ValidationError("persistent storage kind must be bind")
            role = None
            create_host_path = None
            continuity = None
            if schema_version in {2, 3}:
                role = _string(entry["role"], None, "storage.role")
                continuity = _string(entry["continuity"], None, "storage.continuity")
                create_host_path = _boolean(entry["create_host_path"], "storage.create_host_path")
                if role not in {"application-state", "bulk-media"}:
                    raise ValidationError("unsupported persistent storage role")
                if continuity not in {"backup-restore", "require-existing"}:
                    raise ValidationError("unsupported persistent storage continuity")
                if create_host_path:
                    raise ValidationError("create_host_path must be false")
                if role == "application-state" and continuity != "backup-restore":
                    raise ValidationError("application-state must use backup-restore continuity")
            storage.append(PersistentStorage(
                _string(entry["id"], _ID, "storage.id"),
                "bind",
                metadata_path(entry["source"], "storage.source"),
                metadata_path(entry["target"], "storage.target"),
                role,
                create_host_path,
                continuity,
            ))

        installation = None
        if schema_version == 3:
            installation_value = _object(document["installation"], {"bindings"}, "metadata.installation")
            policies: list[InstallationBindingPolicy] = []
            policy_keys = {
                "id", "target", "kind", "read_only", "create_policy", "uid", "gid",
                "mode", "mountpoint_required", "expected_mount_source",
                "allowed_filesystems", "minimum_free_bytes",
            }
            filesystem_pattern = re.compile(r"[a-z0-9][a-z0-9._-]{0,31}")
            for index, item in enumerate(_array(installation_value["bindings"], "installation.bindings")):
                policy = _object(item, policy_keys, f"installation.binding[{index}]")
                kind = _string(policy["kind"], None, "installation.kind")
                create_policy = _string(policy["create_policy"], None, "installation.create_policy")
                if kind not in {"application-owned", "external"}:
                    raise ValidationError("unsupported installation binding kind")
                if create_policy not in {"create-leaf", "require-existing"}:
                    raise ValidationError("unsupported installation create policy")
                mode = _string(policy["mode"], re.compile(r"0[0-7]{3}"), "installation.mode")
                mountpoint_required = _boolean(
                    policy["mountpoint_required"], "installation.mountpoint_required"
                )
                expected_source = policy["expected_mount_source"]
                if expected_source is not None:
                    expected_source = _safe_v3_absolute_path(
                        expected_source, "installation.expected_mount_source"
                    )
                filesystems = tuple(
                    _string(value, filesystem_pattern, "installation.allowed_filesystem")
                    for value in _array(
                        policy["allowed_filesystems"], "installation.allowed_filesystems"
                    )
                )
                if len(filesystems) != len(set(filesystems)):
                    raise ValidationError("duplicate installation filesystem")
                minimum_free_bytes = policy["minimum_free_bytes"]
                if minimum_free_bytes is not None and (
                    type(minimum_free_bytes) is not int
                    or not 0 <= minimum_free_bytes <= 9223372036854775807
                ):
                    raise ValidationError("invalid installation minimum free bytes")
                if (
                    (kind == "application-owned")
                    != (create_policy == "create-leaf")
                    or (kind == "application-owned" and policy["read_only"] is not False)
                    or (kind == "application-owned" and mountpoint_required)
                    or (kind == "external" and policy["read_only"] is not True)
                    or (not mountpoint_required and (expected_source is not None or filesystems))
                ):
                    raise ValidationError("incoherent installation binding policy")
                policies.append(InstallationBindingPolicy(
                    _string(policy["id"], _ID, "installation.id"),
                    _safe_v3_absolute_path(policy["target"], "installation.target"),
                    kind,
                    _boolean(policy["read_only"], "installation.read_only"),
                    create_policy,
                    _integer(policy["uid"], "installation.uid", 0, 65535),
                    _integer(policy["gid"], "installation.gid", 0, 65535),
                    mode,
                    mountpoint_required,
                    expected_source,
                    filesystems,
                    minimum_free_bytes,
                ))
            installation = InstallationPolicy(tuple(policies))

        secrets = []
        for index, item in enumerate(_array(document["secret_references"], "metadata.secret_references")):
            _check_deadline(deadline)
            secret = _object(item, {"name", "runtime_path"}, f"secret_reference[{index}]")
            secrets.append(SecretReference(
                _string(secret["name"], _ID, "secret.name"),
                _safe_absolute_path(secret["runtime_path"], "secret.runtime_path"),
            ))

        health_checks = []
        for index, item in enumerate(_array(document["health_checks"], "metadata.health_checks")):
            _check_deadline(deadline)
            health = _object(item, {"service", "kind"}, f"health_check[{index}]")
            if health["kind"] != "compose-health":
                raise ValidationError("unsupported health check kind")
            health_checks.append(HealthCheck(_string(health["service"], None, "health.service"), "compose-health"))

        recovery_value = _object(document["recovery"], {"prerequisites", "restore_order", "single_writer"}, "metadata.recovery")
        prerequisites = tuple(_string(item, None, "recovery.prerequisite") for item in _array(recovery_value["prerequisites"], "recovery.prerequisites"))
        expected_prerequisites = ("configuration", "secret-custody", "application-data")
        if prerequisites != expected_prerequisites:
            raise ValidationError("recovery prerequisites must be complete and ordered")
        single_writer = _boolean(recovery_value["single_writer"], "recovery.single_writer")
        if not single_writer:
            raise ValidationError("single_writer must be true")
        recovery = Recovery(
            prerequisites,
            tuple(_string(item, None, "recovery.restore_order") for item in _array(recovery_value["restore_order"], "recovery.restore_order")),
            single_writer,
        )

        backup_keys = (
            {"consistency", "encryption", "retention", "artifacts"}
            if schema_version == 1 else
            {"consistency", "encryption", "retention"}
        )
        backup_value = _object(document["backup"], backup_keys, "metadata.backup")
        consistency = _string(backup_value["consistency"], None, "backup.consistency")
        if consistency not in {"stop", "snapshot", "application-export"}:
            raise ValidationError("invalid backup consistency")
        if backup_value["encryption"] != "required":
            raise ValidationError("backup encryption must be required")
        backup_artifacts = (
            tuple(_string(item, None, "backup.artifact") for item in _array(backup_value["artifacts"], "backup.artifacts"))
            if schema_version == 1 else
            tuple(item.id for item in storage if item.continuity == "backup-restore")
        )
        backup = Backup(
            consistency,
            "required",
            _bounded_text(backup_value["retention"], "backup.retention"),
            backup_artifacts,
        )

        evidence_value = _object(document["evidence"], {"service_id", "configuration_commit", "latest_restore_evidence"}, "metadata.evidence")
        latest = evidence_value["latest_restore_evidence"]
        if latest is not None:
            latest = _bounded_text(latest, "evidence.latest_restore_evidence", MAX_PATH_CHARS)
        evidence = Evidence(
            _string(evidence_value["service_id"], _SERVICE_ID, "evidence.service_id"),
            _string(evidence_value["configuration_commit"], _GIT_OBJECT, "evidence.configuration_commit"),
            latest,
        )
        service_id = _string(document["service_id"], _SERVICE_ID, "service_id")
        project_name = _string(document["project_name"], _ID, "project_name")
        if evidence.service_id != service_id:
            raise ValidationError("evidence service_id must match metadata service_id")
        if reference is not None and reference.id != project_name:
            raise ValidationError("catalog provenance id must match project_name")
        designated_host = _string(document["designated_host"], _HOST_ID, "designated_host")
        if not isinstance(known_hosts, Mapping):
            raise ValidationError("known-host registry is required")
        if len(known_hosts) > MAX_KNOWN_HOSTS:
            raise ValidationError("known-host registry exceeds v1 bounds")
        assignment_count = 0
        for host_id, assignments in known_hosts.items():
            _check_deadline(deadline)
            _string(host_id, _HOST_ID, "known host id")
            if isinstance(assignments, (str, bytes)) or not isinstance(assignments, (set, frozenset, list, tuple)):
                raise ValidationError("invalid host assignments")
            assignment_count += len(assignments)
            if len(assignments) > MAX_COLLECTION_ITEMS or assignment_count > MAX_HOST_ASSIGNMENTS:
                raise ValidationError("known-host registry exceeds v1 bounds")
            seen_assignments: set[str] = set()
            for assignment in assignments:
                normalized_assignment = _string(assignment, _ID, "host project assignment")
                if isinstance(assignments, (list, tuple)):
                    folded_assignment = normalized_assignment.casefold()
                    if folded_assignment in seen_assignments:
                        raise ValidationError("duplicate host project assignment")
                    seen_assignments.add(folded_assignment)
        assignments = known_hosts.get(designated_host)
        if assignments is None or project_name not in assignments:
            raise ValidationError("designated_host is unknown or unassigned")

        root = _canonical_project_root(project_root)
        if root.name != project_name or root.parent.name != "projects":
            raise ValidationError("project root must be exactly projects/<project_name>")
        inventory = _inventory_project(root, budget, project_root_descriptor)
        sibling_namespace = _snapshot_sibling_namespace(
            root, inventory, budget, project_parent_descriptor,
        )
        budget.charge_object()  # bounded primary semantic dispatch
        sibling_inventories: list[_ProjectInventory] = []
        secret_root = f"/run/wildstone/secrets/current/{project_name}"
        for secret in secrets:
            if secret.runtime_path != f"{secret_root}/{secret.name}":
                raise ValidationError("secret path must be the exact project generation path")
        protected_roots = ("/srv/wildstone/config", "/run/wildstone/secrets")
        for mount in mounts:
            if not mount.read_only:
                raise ValidationError("required media mounts must be read-only")
            for protected in protected_roots:
                if mount.source == protected or mount.source.startswith(protected + "/") or protected.startswith(mount.source + "/"):
                    raise ValidationError("required mount overlaps protected roots")
        all_sources = [item.source for item in mounts] + [item.source for item in storage]
        all_targets = [item.target for item in mounts] + [item.target for item in storage]
        for collection, label in ((all_sources, "mount sources"), (all_targets, "mount targets")):
            if _paths_casefold_overlap(collection):
                raise ValidationError(f"case-colliding or overlapping {label}")
        if installation is not None:
            policies = installation.bindings
            policy_ids = [item.id for item in policies]
            policy_targets = [item.target for item in policies]
            metadata_ids = [item.id for item in storage] + [item.id for item in mounts]
            metadata_targets = [item.target for item in storage] + [item.target for item in mounts]
            if (
                len(policy_ids) != len(set(policy_ids))
                or len({value.casefold() for value in policy_ids}) != len(policy_ids)
                or len(policy_targets) != len(set(policy_targets))
                or _paths_casefold_overlap(policy_targets)
                or len(metadata_ids) != len(set(metadata_ids))
                or len({value.casefold() for value in metadata_ids}) != len(metadata_ids)
                or set(policy_ids) != set(metadata_ids)
                or set(policy_targets) != set(metadata_targets)
            ):
                raise ValidationError("installation policy must exactly cover metadata binds")
            storage_by_id = {item.id: item for item in storage}
            mounts_by_id = {item.id: item for item in mounts}
            for policy in policies:
                metadata_bind = storage_by_id.get(policy.id) or mounts_by_id.get(policy.id)
                if metadata_bind is None or metadata_bind.target != policy.target:
                    raise ValidationError("installation policy must exactly cover metadata binds")
                if policy.kind == "application-owned":
                    if policy.id not in storage_by_id or policy.read_only:
                        raise ValidationError("incoherent installation binding policy")
                elif policy.id not in mounts_by_id or not policy.read_only:
                    raise ValidationError("incoherent installation binding policy")
        try:
            rendered_bytes = inventory["compose.rendered.json"]
        except KeyError as exc:
            raise ValidationError("rendered Compose model is required") from exc
        model = _load(rendered_bytes, deadline)
        if not isinstance(model, dict) or not isinstance(model.get("services"), dict) or not model["services"]:
            raise ValidationError("invalid rendered Compose model")
        forbidden_runtime_paths = {secret.runtime_path for secret in secrets}
        if _contains_forbidden_text(model, forbidden_runtime_paths):
            raise ValidationError("secret runtime paths must not enter rendered files")
        if _contains_structured_plaintext(model, deadline):
            raise ValidationError("projected plaintext is forbidden")
        _check_deadline(deadline)
        compose_services = model["services"]
        service_names = list(compose_services)
        if (
            any(not isinstance(name, str) or _SERVICE_NAME.fullmatch(name) is None for name in service_names)
            or len({name.casefold() for name in service_names}) != len(service_names)
        ):
            raise ValidationError("invalid or case-colliding Compose service name")
        validated_ports: dict[str, set[int]] = {}
        for name, service in compose_services.items():
            _check_deadline(deadline)
            if not isinstance(service, dict):
                raise ValidationError("invalid Compose service")
            _validate_environment(service.get("environment"))
            validated_ports[name] = _validated_compose_ports(service)
            image = service.get("image")
            if not isinstance(image, str) or re.fullmatch(r"[^\s@]+@sha256:[0-9a-f]{64}", image) is None:
                raise ValidationError("Compose images must be pinned by lowercase sha256 digest")

        for route in routes:
            _check_deadline(deadline)
            service = compose_services.get(route.target_service)
            if not isinstance(service, dict):
                raise ValidationError("route targets unknown Compose service")
            ports = validated_ports[route.target_service]
            if route.target_port not in ports:
                raise ValidationError("route targets unexposed Compose port")
        if any(check.service not in compose_services for check in health_checks):
            raise ValidationError("health check targets unknown Compose service")

        storage_ids = [item.id for item in storage]
        if schema_version == 1:
            if backup.artifacts != tuple(storage_ids) or recovery.restore_order != tuple(storage_ids):
                raise ValidationError("backup artifacts and recovery order must reference every storage id exactly once")
        else:
            backup_ids = [item.id for item in storage if item.continuity == "backup-restore"]
            restore_order = list(recovery.restore_order)
            if len(restore_order) != len(set(restore_order)) or set(restore_order) != set(backup_ids):
                raise ValidationError("recovery order must be an exact permutation of backup-restore storage ids")
        bind_contract_error = (
            "catalog bind must use exact source and target, long bind syntax, "
            "and bind.create_host_path false"
        )
        stateful_mounts: dict[str, str] = {}
        readonly_mounts: dict[str, str] = {}
        rendered_sources: list[str] = []
        rendered_targets: list[str] = []
        for service in compose_services.values():
            _check_deadline(deadline)
            volumes = service.get("volumes", [])
            if not isinstance(volumes, list):
                raise ValidationError("invalid Compose volumes")
            for volume in volumes:
                _check_deadline(deadline)
                allowed_volume_fields = {"type", "source", "target", "read_only", "bind"}
                if (
                    not isinstance(volume, dict)
                    or not {"type", "source", "target"} <= set(volume)
                    or set(volume) - allowed_volume_fields
                    or volume.get("type") != "bind"
                    or not isinstance(volume.get("source"), str)
                    or not isinstance(volume.get("target"), str)
                    or type(volume.get("read_only", False)) is not bool
                ):
                    raise ValidationError(bind_contract_error)
                if volume.get("bind") != {"create_host_path": False}:
                    raise ValidationError(bind_contract_error)
                source = _safe_absolute_path(volume["source"], "rendered mount source")
                target = _safe_absolute_path(volume["target"], "rendered mount target")
                rendered_sources.append(source)
                rendered_targets.append(target)
                collection = readonly_mounts if volume.get("read_only", False) is True else stateful_mounts
                if target in collection:
                    raise ValidationError(bind_contract_error)
                collection[target] = source
        if _paths_casefold_overlap(rendered_sources) or _paths_casefold_overlap(rendered_targets):
            raise ValidationError(bind_contract_error)
        if {item.target: item.source for item in storage} != stateful_mounts:
            raise ValidationError(bind_contract_error)
        if {item.target: item.source for item in mounts} != readonly_mounts:
            raise ValidationError(bind_contract_error)

        duplicate_sets = (
            ("route hostname", [item.hostname.casefold() for item in routes]),
            ("route target", [(item.target_service, item.target_port) for item in routes]),
            ("storage id", [item.id.casefold() for item in storage]),
            ("storage target", [item.target for item in storage]),
            ("secret name", [item.name.casefold() for item in secrets]),
            ("secret path", [item.runtime_path for item in secrets]),
            ("compose service target", [item.service for item in health_checks]),
        )
        for label, values in duplicate_sets:
            if len(values) != len(set(values)):
                raise ValidationError(f"duplicate {label}")

        for sibling_name in sibling_namespace.sibling_names:
            _check_deadline(deadline)
            try:
                sibling_inventory = _inventory_project(root.parent / sibling_name, budget)
                budget.charge_object()  # bounded sibling semantic dispatch
                sibling_loaded = _load(sibling_inventory["project.metadata.json"], deadline)
                if (
                    type(sibling_loaded) is not dict
                    or type(sibling_loaded.get("schema_version")) is not int
                    or sibling_loaded["schema_version"] not in {1, 2, 3}
                ):
                    raise ValidationError("unsupported schema_version")
                sibling_keys = base_keys | (
                    {"installation"} if sibling_loaded["schema_version"] == 3 else set()
                )
                other = _object(sibling_loaded, sibling_keys, "sibling metadata")
                other_service_id, other_project_name, other_hostnames = _validate_sibling_global_fields(
                    other, sibling_name, deadline
                )
                sibling_inventories.append(sibling_inventory)
            except (OSError, KeyError, ValidationError) as exc:
                raise ValidationError("invalid sibling metadata") from exc
            if other_service_id == service_id or other_project_name == project_name:
                raise ValidationError("duplicate service_id or project_name")
            current_hostnames = {route.hostname.casefold() for route in routes}
            if any(hostname.casefold() in current_hostnames for hostname in other_hostnames):
                raise ValidationError("conflicting route hostname")

        _check_deadline(deadline)
        # Semantic validation may execute attacker-controlled hooks or simply take
        # time. Re-open every bounded inventory consulted for the decision and
        # revalidate each complete snapshot at the last possible point.
        for sibling_inventory in sibling_inventories:
            sibling_inventory.revalidate(budget)
        inventory.revalidate(budget)
        sibling_namespace.revalidate(budget)
        return cls(
            schema_version,
            service_id,
            project_name,
            designated_host,
            _string(document["desired_configuration_sha256"], _DIGEST, "desired_configuration_sha256"),
            reference,
            tuple(routes), tuple(mounts), tuple(storage), tuple(secrets), tuple(health_checks),
            recovery, backup, evidence, installation,
        )
