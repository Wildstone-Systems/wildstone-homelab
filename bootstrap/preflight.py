"""Read-only base host preflight checks.

This module deliberately uses only the Python standard library.  Fact collection
accepts an alternate filesystem root so tests and later qualification tooling do
not need to inspect or mutate the running host.
"""

from __future__ import annotations

import argparse
import errno
import ipaddress
import json
import math
import os
import platform
import re
import shlex
import stat as stat_module
import subprocess
import sys
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping, TextIO


REPORT_SCHEMA_VERSION = 1
POLICY_MAX_BYTES = 1_048_576
_TRUSTED_SYSTEM_PATH = "/usr/sbin:/usr/bin:/sbin:/bin"
_LOCAL_DOCKER = ("docker", "--host", "unix:///var/run/docker.sock")
_MAX_DOCKER_PORT_CANDIDATES = 64
_VALID_STATUSES = frozenset({"pass", "warn", "refuse"})
_OS_RELEASE_KEY = re.compile(r"^[A-Z][A-Z0-9_]*$")
_UNSET = object()


class PolicyError(ValueError):
    """Raised when preflight policy cannot be validated."""


@dataclass(frozen=True)
class Finding:
    """One stable, machine-readable preflight check result."""

    check_id: str
    status: str
    summary: str

    def __post_init__(self) -> None:
        if not self.check_id:
            raise ValueError("finding check_id must not be empty")
        if self.status not in _VALID_STATUSES:
            raise ValueError(f"invalid finding status: {self.status!r}")
        if not self.summary:
            raise ValueError("finding summary must not be empty")

    def to_dict(self) -> dict[str, str]:
        return {
            "check_id": self.check_id,
            "status": self.status,
            "summary": self.summary,
        }


@dataclass(frozen=True)
class ListenerFact:
    """One immutable listening socket observation."""

    protocol: str
    port: int
    owners: tuple[str, ...]
    pids: tuple[int, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "protocol": self.protocol,
            "port": self.port,
            "owners": list(self.owners),
            "pids": list(self.pids),
        }


@dataclass(frozen=True)
class StorageFact:
    path: str
    probe_path: str | None
    exists: bool
    free_bytes: int | None
    uid: int | None = None
    gid: int | None = None
    source: str | None = None
    filesystem: str | None = None
    access_mode: str | None = None
    mounted: bool | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "probe_path": self.probe_path,
            "exists": self.exists,
            "free_bytes": self.free_bytes,
            "uid": self.uid,
            "gid": self.gid,
            "source": self.source,
            "filesystem": self.filesystem,
            "access_mode": self.access_mode,
            "mounted": self.mounted,
        }


@dataclass(frozen=True)
class HostFacts:
    """Immutable base facts observed from a host."""

    os_id: str | None
    os_version_id: str | None
    architecture: str
    cpu_count: int | None
    memory_bytes: int | None
    docker_engine_version: str | None = None
    compose_version: str | None = None
    lan_addresses: tuple[str, ...] = ()
    dns_probe: str | None = None
    time_synchronized: bool | None = None
    listeners: tuple[ListenerFact, ...] = ()
    storage_paths: tuple[StorageFact, ...] = ()
    installation_identity: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "architecture": self.architecture,
            "cpu_count": self.cpu_count,
            "memory_bytes": self.memory_bytes,
            "os_id": self.os_id,
            "os_version_id": self.os_version_id,
            "docker_engine_version": self.docker_engine_version,
            "compose_version": self.compose_version,
            "lan_addresses": list(self.lan_addresses),
            "dns_probe": self.dns_probe,
            "time_synchronized": self.time_synchronized,
            "listeners": [listener.to_dict() for listener in self.listeners],
            "storage_paths": [fact.to_dict() for fact in self.storage_paths],
            "installation_identity": self.installation_identity,
        }


@dataclass(frozen=True)
class PlannedPort:
    protocol: str
    port: int
    expected_compose_project: str

    def __post_init__(self) -> None:
        if self.protocol not in {"tcp", "udp"}:
            raise PolicyError("planned port protocol must be tcp or udp")
        if type(self.port) is not int or not 1 <= self.port <= 65535:
            raise PolicyError("planned port number must be between 1 and 65535")
        if (
            not isinstance(self.expected_compose_project, str)
            or not self.expected_compose_project
        ):
            raise PolicyError(
                "planned port expected_compose_project must be a non-empty string"
            )


def _absolute_path(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.startswith("/") or value == "/":
        raise PolicyError(f"{field} must be an absolute non-root path")
    if any(unicodedata.category(character) in {"Cc", "Cf"} for character in value):
        raise PolicyError(f"{field} must not contain Unicode control or format characters")
    if "//" in value or value.endswith("/") or any(
        part in {".", ".."} for part in value.split("/")
    ):
        raise PolicyError(f"{field} must be a normalized absolute path")
    return value


def _nonnegative_integer(value: Any, field: str) -> int:
    if type(value) is not int or value < 0:
        raise PolicyError(f"{field} must be a non-negative integer")
    return value


@dataclass(frozen=True)
class StoragePathPolicy:
    path: str
    minimum_free_bytes: int
    expected_uid: int
    expected_gid: int
    expected_source: str | None = None
    filesystems: tuple[str, ...] = ()
    access_mode: str = "rw"

    def __post_init__(self) -> None:
        object.__setattr__(self, "path", _absolute_path(self.path, "storage path"))
        _nonnegative_integer(self.minimum_free_bytes, "storage minimum_free_bytes")
        _nonnegative_integer(self.expected_uid, "storage expected_uid")
        _nonnegative_integer(self.expected_gid, "storage expected_gid")
        if self.expected_source is not None and (
            not isinstance(self.expected_source, str) or not self.expected_source
        ):
            raise PolicyError("storage expected_source must be a non-empty string")
        raw_filesystems = self.filesystems
        if isinstance(raw_filesystems, (str, bytes)):
            raise PolicyError("storage filesystems must be a non-string iterable")
        try:
            filesystems = tuple(raw_filesystems)
        except TypeError as error:
            raise PolicyError("storage filesystems must be a non-string iterable") from error
        if filesystems and (
            not isinstance(self.expected_source, str) or not self.expected_source
        ):
            raise PolicyError("storage expected_source must be a non-empty string")
        if self.expected_source is not None and not filesystems:
            raise PolicyError("storage filesystems must be a non-empty allowlist")
        if any(not isinstance(item, str) or not item for item in filesystems):
            raise PolicyError("storage filesystems must contain non-empty strings")
        if len(filesystems) != len(set(filesystems)):
            raise PolicyError("storage filesystems must not contain duplicates")
        object.__setattr__(self, "filesystems", filesystems)
        if self.access_mode not in {"ro", "rw"}:
            raise PolicyError("storage access_mode must be ro or rw")


@dataclass(frozen=True)
class PreflightPolicy:
    """Validated policy for the supported base host profile."""

    schema_version: int
    os_id: str
    os_version_id: str
    architectures: tuple[str, ...]
    minimum_engine_version: str
    minimum_compose_version: str
    dns_probe: str
    planned_ports: tuple[PlannedPort, ...]
    root_minimum_free_bytes: int | object = _UNSET
    local_path: StoragePathPolicy | object = _UNSET
    required_mounts: tuple[StoragePathPolicy, ...] | object = _UNSET
    installation_identity_path: str | object = _UNSET
    expected_installation_identity: str | object = _UNSET

    def __post_init__(self) -> None:
        if type(self.schema_version) is not int or self.schema_version != 1:
            raise PolicyError("policy schema_version must be 1")
        if not isinstance(self.os_id, str) or not self.os_id:
            raise PolicyError("policy host.os_id must be a non-empty string")
        if not isinstance(self.os_version_id, str) or not self.os_version_id:
            raise PolicyError("policy host.os_version_id must be a non-empty string")
        if not isinstance(self.architectures, (list, tuple)):
            raise PolicyError("policy host.architectures must be a sequence")
        architectures = tuple(self.architectures)
        if not architectures or any(
            not isinstance(item, str) or not item for item in architectures
        ):
            raise PolicyError(
                "policy host.architectures must be a non-empty string array"
            )
        if len(set(architectures)) != len(architectures):
            raise PolicyError("policy host.architectures must not contain duplicates")
        object.__setattr__(self, "architectures", architectures)
        _parse_version(self.minimum_engine_version, "policy docker.minimum_engine_version")
        _parse_version(self.minimum_compose_version, "policy docker.minimum_compose_version")
        if not isinstance(self.dns_probe, str) or not self.dns_probe:
            raise PolicyError("policy network.dns_probe must be a non-empty string")
        ports = tuple(self.planned_ports)
        if any(not isinstance(item, PlannedPort) for item in ports):
            raise PolicyError("policy planned_ports must contain planned ports")
        keys = [(item.protocol, item.port) for item in ports]
        if len(keys) != len(set(keys)):
            raise PolicyError("policy planned_ports must not contain duplicate protocol/port pairs")
        object.__setattr__(self, "planned_ports", ports)
        if self.root_minimum_free_bytes is _UNSET:
            raise PolicyError("policy storage.root_minimum_free_bytes is required")
        _nonnegative_integer(
            self.root_minimum_free_bytes, "policy storage.root_minimum_free_bytes"
        )
        if not isinstance(self.local_path, StoragePathPolicy):
            raise PolicyError("policy storage.local_path must be a storage path")
        if self.required_mounts is _UNSET:
            raise PolicyError("policy storage.required_mounts is required")
        if not isinstance(self.required_mounts, (list, tuple)):
            raise PolicyError("policy storage.required_mounts must be a sequence")
        mounts = tuple(self.required_mounts)
        if any(not isinstance(item, StoragePathPolicy) for item in mounts):
            raise PolicyError("policy storage.required_mounts must contain storage paths")
        for mount in mounts:
            if not isinstance(mount.expected_source, str) or not mount.expected_source:
                raise PolicyError(
                    "policy storage required mount expected_source must be a non-empty string"
                )
            if not mount.filesystems:
                raise PolicyError(
                    "policy storage required mount filesystems must be a non-empty allowlist"
                )
        paths = [item.path for item in mounts]
        if len(paths) != len(set(paths)):
            raise PolicyError("policy storage paths must not contain duplicates")
        object.__setattr__(self, "required_mounts", mounts)
        if not isinstance(self.installation_identity_path, str):
            raise PolicyError("policy installation.identity_path is required")
        identity_path = _absolute_path(
            self.installation_identity_path, "policy installation.identity_path"
        )
        if not identity_path.startswith(self.local_path.path + "/"):
            raise PolicyError(
                "policy installation.identity_path must be within storage.local_path"
            )
        if (
            not isinstance(self.expected_installation_identity, str)
            or not self.expected_installation_identity
        ):
            raise PolicyError("policy installation.expected_identity must be a non-empty string")

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "PreflightPolicy":
        if not isinstance(value, Mapping):
            raise PolicyError("policy must be an object")
        if set(value) != {
            "schema_version", "host", "docker", "network", "planned_ports",
            "storage", "installation",
        }:
            raise PolicyError(
                "policy must contain schema_version, host, docker, network, planned_ports, storage, and installation"
            )
        if type(value["schema_version"]) is not int or value["schema_version"] != 1:
            raise PolicyError("policy schema_version must be 1")

        host = value["host"]
        if not isinstance(host, Mapping):
            raise PolicyError("policy host must be an object")
        expected_keys = {"os_id", "os_version_id", "architectures"}
        if set(host) != expected_keys:
            raise PolicyError(
                "policy host must contain os_id, os_version_id, and architectures"
            )

        os_id = host["os_id"]
        os_version_id = host["os_version_id"]
        architectures = host["architectures"]
        if not isinstance(os_id, str) or not os_id:
            raise PolicyError("policy host.os_id must be a non-empty string")
        if not isinstance(os_version_id, str) or not os_version_id:
            raise PolicyError("policy host.os_version_id must be a non-empty string")
        if (
            not isinstance(architectures, list)
            or not architectures
            or any(not isinstance(item, str) or not item for item in architectures)
        ):
            raise PolicyError(
                "policy host.architectures must be a non-empty string array"
            )
        if len(set(architectures)) != len(architectures):
            raise PolicyError("policy host.architectures must not contain duplicates")

        docker = value["docker"]
        if not isinstance(docker, Mapping) or set(docker) != {
            "minimum_engine_version", "minimum_compose_version"
        }:
            raise PolicyError("policy docker must contain explicit minimum versions")
        network = value["network"]
        if not isinstance(network, Mapping) or set(network) != {"dns_probe"}:
            raise PolicyError("policy network must contain dns_probe")
        raw_ports = value["planned_ports"]
        if not isinstance(raw_ports, list):
            raise PolicyError("policy planned_ports must be an array")
        ports = []
        for raw_port in raw_ports:
            if not isinstance(raw_port, Mapping) or set(raw_port) != {
                "protocol", "port", "expected_compose_project"
            }:
                raise PolicyError(
                    "each planned port must contain protocol, port, and expected_compose_project"
                )
            ports.append(
                PlannedPort(
                    raw_port["protocol"],
                    raw_port["port"],
                    raw_port["expected_compose_project"],
                )
            )

        storage = value["storage"]
        if not isinstance(storage, Mapping) or set(storage) != {
            "root_minimum_free_bytes", "local_path", "required_mounts"
        }:
            raise PolicyError(
                "policy storage must contain root_minimum_free_bytes, local_path, and required_mounts"
            )

        def parse_storage_path(raw: Any, field: str, *, mount: bool) -> StoragePathPolicy:
            required = {"path", "minimum_free_bytes", "expected_uid", "expected_gid"}
            if mount:
                required |= {"expected_source", "filesystems", "access_mode"}
            if not isinstance(raw, Mapping) or set(raw) != required:
                raise PolicyError(f"{field} must contain explicit storage policy fields")
            filesystems = raw.get("filesystems", [])
            if not isinstance(filesystems, list):
                raise PolicyError(f"{field}.filesystems must be an array")
            if mount and (
                not isinstance(raw["expected_source"], str)
                or not raw["expected_source"]
            ):
                raise PolicyError(f"{field}.expected_source must be a non-empty string")
            return StoragePathPolicy(
                raw["path"], raw["minimum_free_bytes"], raw["expected_uid"],
                raw["expected_gid"], raw.get("expected_source"),
                tuple(filesystems), raw.get("access_mode", "rw"),
            )

        local_path = parse_storage_path(
            storage["local_path"], "policy storage.local_path", mount=False
        )
        raw_mounts = storage["required_mounts"]
        if not isinstance(raw_mounts, list):
            raise PolicyError("policy storage.required_mounts must be an array")
        required_mounts = tuple(
            parse_storage_path(item, "policy storage.required_mounts item", mount=True)
            for item in raw_mounts
        )
        installation = value["installation"]
        if not isinstance(installation, Mapping) or set(installation) != {
            "identity_path", "expected_identity"
        }:
            raise PolicyError(
                "policy installation must contain identity_path and expected_identity"
            )

        return cls(
            schema_version=1,
            os_id=os_id,
            os_version_id=os_version_id,
            architectures=tuple(architectures),
            minimum_engine_version=docker["minimum_engine_version"],
            minimum_compose_version=docker["minimum_compose_version"],
            dns_probe=network["dns_probe"],
            planned_ports=tuple(ports),
            root_minimum_free_bytes=_nonnegative_integer(
                storage["root_minimum_free_bytes"],
                "policy storage.root_minimum_free_bytes",
            ),
            local_path=local_path,
            required_mounts=required_mounts,
            installation_identity_path=_absolute_path(
                installation["identity_path"], "policy installation.identity_path"
            ),
            expected_installation_identity=installation["expected_identity"],
        )


@dataclass(frozen=True)
class PreflightReport:
    """A deterministic aggregate of host facts and findings."""

    schema_version: int
    result: str
    facts: HostFacts
    findings: tuple[Finding, ...]

    def finding(self, check_id: str) -> Finding:
        for finding in self.findings:
            if finding.check_id == check_id:
                return finding
        raise KeyError(check_id)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "result": self.result,
            "facts": self.facts.to_dict(),
            "findings": [finding.to_dict() for finding in self.findings],
        }


def aggregate_report(
    facts: HostFacts, findings: Iterable[Finding]
) -> PreflightReport:
    """Sort findings by stable ID and derive one deterministic result."""

    ordered = tuple(sorted(findings, key=lambda finding: finding.check_id))
    check_ids = [finding.check_id for finding in ordered]
    if len(check_ids) != len(set(check_ids)):
        raise ValueError("duplicate finding check_id")

    statuses = {finding.status for finding in ordered}
    if "refuse" in statuses:
        result = "refuse"
    elif "warn" in statuses:
        result = "warn"
    else:
        result = "pass"
    return PreflightReport(REPORT_SCHEMA_VERSION, result, facts, ordered)


def _read_root_text(
    root_fd: int,
    logical_path: str,
    *,
    encoding: str,
    maximum_bytes: int = 1_048_576,
) -> str:
    snapshot, fd, error = _descriptor_path(
        root_fd, logical_path, final_directory=False, keep_final_fd=True
    )
    if error is not None or snapshot is None or not snapshot.exists or fd is None:
        raise OSError("root-relative file is unavailable")
    try:
        data = _read_fd(fd, maximum_bytes)
    finally:
        os.close(fd)
    if not _path_unchanged(root_fd, snapshot):
        raise OSError("root-relative file changed during read")
    if encoding == "ascii":
        data.encode("ascii")
    return data


def _os_release_entry_state(
    root_fd: int,
) -> tuple[str, _PathSnapshot, tuple[int, int, int, int, int, int] | None, str | None]:
    """Inspect /etc/os-release without following its final component."""

    etc_snapshot, etc_fd, error = _descriptor_path(
        root_fd, "/etc", final_directory=True, keep_final_fd=True
    )
    if error is not None or etc_snapshot is None or not etc_snapshot.exists or etc_fd is None:
        raise OSError("/etc is unavailable")
    try:
        try:
            before = os.stat("os-release", dir_fd=etc_fd, follow_symlinks=False)
        except FileNotFoundError:
            state = ("missing", etc_snapshot, None, None)
        else:
            if stat_module.S_ISREG(before.st_mode):
                state = ("regular", etc_snapshot, _fingerprint(before), None)
            elif stat_module.S_ISLNK(before.st_mode):
                target = os.readlink("os-release", dir_fd=etc_fd)
                after = os.stat("os-release", dir_fd=etc_fd, follow_symlinks=False)
                if _fingerprint(after) != _fingerprint(before):
                    raise OSError("/etc/os-release changed during readlink")
                state = ("symlink", etc_snapshot, _fingerprint(after), target)
            else:
                raise OSError("/etc/os-release has the wrong type")
    finally:
        os.close(etc_fd)
    if not _path_unchanged(root_fd, etc_snapshot):
        raise OSError("/etc changed while os-release was inspected")
    return state


def _read_os_release_text(root_fd: int) -> str:
    state = _os_release_entry_state(root_fd)
    kind, _etc_snapshot, _fingerprint_value, target = state
    if kind == "regular":
        return _read_root_text(root_fd, "/etc/os-release", encoding="utf-8")
    if kind == "symlink" and target != "../usr/lib/os-release":
        raise OSError("unexpected /etc/os-release symlink target")
    if kind not in {"missing", "symlink"}:
        raise OSError("unsupported /etc/os-release state")

    text = _read_root_text(root_fd, "/usr/lib/os-release", encoding="utf-8")
    if _os_release_entry_state(root_fd) != state:
        raise OSError("/etc/os-release changed during canonical read")
    return text


def _parse_os_release(root_fd: int) -> tuple[str, str]:
    values: dict[str, str] = {}
    text = _read_os_release_text(root_fd)
    for line_number, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise ValueError(f"malformed os-release line {line_number}")
        key, raw_value = line.split("=", 1)
        if not _OS_RELEASE_KEY.fullmatch(key) or key in values:
            raise ValueError(f"malformed os-release line {line_number}")
        if not raw_value:
            raise ValueError(f"malformed os-release line {line_number}")
        if raw_value[0] in {'"', "'"}:
            quote = raw_value[0]
            escaped = False
            closing_quote = None
            for index, character in enumerate(raw_value[1:], start=1):
                if quote == '"' and character == "\\" and not escaped:
                    escaped = True
                    continue
                if character == quote and not escaped:
                    closing_quote = index
                    break
                escaped = False
            if closing_quote != len(raw_value) - 1:
                raise ValueError(f"malformed os-release line {line_number}")
        elif '"' in raw_value or "'" in raw_value:
            raise ValueError(f"malformed os-release line {line_number}")
        try:
            lexer = shlex.shlex(raw_value, posix=True)
            lexer.whitespace_split = True
            lexer.commenters = ""
            parsed = list(lexer)
        except ValueError as error:
            raise ValueError(f"malformed os-release line {line_number}") from error
        if len(parsed) != 1:
            raise ValueError(f"malformed os-release line {line_number}")
        values[key] = parsed[0]

    os_id = values.get("ID")
    version_id = values.get("VERSION_ID")
    if not os_id or not version_id:
        raise ValueError("os-release must contain ID and VERSION_ID")
    return os_id, version_id


def _read_memory_bytes(root_fd: int) -> int | None:
    try:
        lines = _read_root_text(
            root_fd, "/proc/meminfo", encoding="ascii"
        ).splitlines()
    except (OSError, UnicodeError):
        return None
    for line in lines:
        match = re.fullmatch(r"MemTotal:\s+([0-9]+)\s+kB", line)
        if match:
            kibibytes = int(match.group(1))
            return kibibytes * 1024 if kibibytes > 0 else None
    return None


_VERSION = re.compile(
    r"^v?([0-9]+)\.([0-9]+)\.([0-9]+)"
    r"(?:\+[0-9A-Za-z]+(?:[._+:~-][0-9A-Za-z]+)*)?$"
)


def _parse_version(value: Any, field: str) -> tuple[int, int, int]:
    if not isinstance(value, str):
        raise PolicyError(f"{field} must be a semantic version string")
    match = _VERSION.fullmatch(value)
    if not match:
        raise PolicyError(f"{field} must be a semantic version string")
    return tuple(int(part) for part in match.groups())


class BoundedCommandRunner:
    """Run a read-only argument array with a fixed timeout and C locale."""

    def __init__(self, timeout_seconds: float = 5.0) -> None:
        if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float)):
            raise ValueError("timeout_seconds must be a finite positive number")
        if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be a finite positive number")
        self.timeout_seconds = float(timeout_seconds)

    def run(self, argv: Iterable[str]) -> subprocess.CompletedProcess[str]:
        command = tuple(argv)
        if not command or any(not isinstance(item, str) or not item for item in command):
            raise ValueError("command must be a non-empty string array")
        environment = {
            "PATH": _TRUSTED_SYSTEM_PATH,
            "LC_ALL": "C",
            "LANG": "C",
            "HOME": "/nonexistent",
            "DOCKER_CONFIG": "/nonexistent/.docker",
        }
        return subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=self.timeout_seconds,
            check=False,
            env=environment,
            shell=False,
        )


@dataclass(frozen=True)
class _Probe:
    outcome: str
    stdout: str = ""


class _DuplicateJsonKey(ValueError):
    pass


def _strict_json_loads(value: str) -> Any:
    def reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, item in pairs:
            if key in result:
                raise _DuplicateJsonKey(f"duplicate JSON key: {key}")
            result[key] = item
        return result

    def reject_non_finite(constant: str) -> Any:
        raise ValueError(f"non-finite JSON number: {constant}")

    return json.loads(
        value,
        object_pairs_hook=reject_duplicates,
        parse_constant=reject_non_finite,
    )


def _load_policy_text(path: str | os.PathLike[str]) -> str:
    """Read one bounded, no-follow regular policy file as strict UTF-8."""

    flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open(path, flags)
    try:
        metadata = os.fstat(fd)
        if not stat_module.S_ISREG(metadata.st_mode):
            raise ValueError("policy is not a regular file")
        if metadata.st_size > POLICY_MAX_BYTES:
            raise ValueError("policy exceeds size limit")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, min(65_536, POLICY_MAX_BYTES + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total > POLICY_MAX_BYTES:
                raise ValueError("policy exceeds size limit")
        return b"".join(chunks).decode("utf-8")
    finally:
        os.close(fd)


def _probe(command_runner: Any, argv: tuple[str, ...]) -> _Probe:
    try:
        result = command_runner.run(argv)
    except FileNotFoundError:
        return _Probe("missing")
    except subprocess.TimeoutExpired:
        return _Probe("timeout")
    except UnicodeError:
        return _Probe("malformed")
    except OSError:
        return _Probe("error")
    if result.returncode != 0:
        return _Probe("nonzero")
    if not isinstance(result.stdout, str):
        return _Probe("malformed")
    return _Probe("ok", result.stdout)


def _command_failure(subject: str, outcome: str) -> str:
    descriptions = {
        "missing": "command is unavailable",
        "timeout": "command timed out",
        "nonzero": "command exited nonzero",
        "error": "command could not be executed",
        "malformed": "command returned malformed output",
        "duplicate": "command returned duplicate JSON object keys",
    }
    return f"{subject}: {descriptions[outcome]}"


def _container_id_for_pid(root_fd: int, pid: int) -> str | None:
    try:
        lines = _read_root_text(
            root_fd, f"/proc/{pid}/cgroup", encoding="utf-8"
        ).splitlines()
    except (OSError, UnicodeError):
        return None
    container_ids = set()
    for line in lines:
        fields = line.split(":", 2)
        if len(fields) != 3:
            return None
        path = fields[2]
        match = re.search(
            r"(?:^|/)(?:docker/|docker-)([0-9a-f]{64})(?:\.scope)?(?:$|/)",
            path,
        )
        if match:
            container_ids.add(match.group(1))
    if len(container_ids) != 1:
        return None
    return next(iter(container_ids))


def _pid_is_in_docker_service(root_fd: int, pid: int) -> bool:
    try:
        lines = _read_root_text(
            root_fd, f"/proc/{pid}/cgroup", encoding="utf-8"
        ).splitlines()
    except (OSError, UnicodeError):
        return False
    return lines == ["0::/system.slice/docker.service"]


def _listener_endpoint(endpoint: str) -> tuple[str, int]:
    if endpoint.startswith("["):
        closing = endpoint.find("]")
        if closing < 0:
            raise ValueError
        address = endpoint[1:closing]
        suffix = endpoint[closing + 1 :]
        if suffix.startswith(":"):
            raw_port = suffix[1:]
        elif suffix.startswith("%"):
            scope, separator, raw_port = suffix[1:].rpartition(":")
            if not separator:
                raise ValueError
            address = f"{address}%{scope}"
        else:
            raise ValueError
    else:
        address, separator, raw_port = endpoint.rpartition(":")
        if not separator or ":" in address:
            raise ValueError
    base_address, scope_separator, scope = address.rpartition("%")
    if scope_separator:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,14}", scope):
            raise ValueError
        address = base_address
    if address != "*":
        address = str(ipaddress.ip_address(address))
        if scope_separator:
            address = f"{address}%{scope}"
    if not re.fullmatch(r"[0-9]+", raw_port):
        raise ValueError
    port = int(raw_port)
    if not 1 <= port <= 65535:
        raise ValueError
    return address, port


def _published_listener_container(
    runner: Any, protocol: str, address: str, port: int
) -> str | None:
    candidates = _probe(
        runner,
        (
            *_LOCAL_DOCKER,
            "container",
            "ls",
            "--no-trunc",
            "--filter",
            f"publish={port}/{protocol}",
            "--format",
            "{{json .ID}}",
        ),
    )
    if candidates.outcome != "ok":
        return None
    container_ids: list[str] = []
    try:
        for line in candidates.stdout.splitlines():
            container_id = _strict_json_loads(line)
            if not isinstance(container_id, str) or not re.fullmatch(
                r"[0-9a-f]{64}", container_id
            ):
                raise ValueError
            container_ids.append(container_id)
        if (
            len(container_ids) > _MAX_DOCKER_PORT_CANDIDATES
            or len(container_ids) != len(set(container_ids))
        ):
            raise ValueError
    except (ValueError, json.JSONDecodeError):
        return None

    matching: list[str] = []
    for container_id in sorted(container_ids):
        ports_probe = _probe(
            runner,
            (
                *_LOCAL_DOCKER,
                "inspect",
                "--format",
                "{{json .NetworkSettings.Ports}}",
                container_id,
            ),
        )
        if ports_probe.outcome != "ok":
            return None
        try:
            ports = _strict_json_loads(ports_probe.stdout)
            if not isinstance(ports, Mapping):
                raise ValueError
            matched = False
            for container_endpoint, bindings in ports.items():
                endpoint_match = (
                    re.fullmatch(r"([0-9]+)/(tcp|udp)", container_endpoint)
                    if isinstance(container_endpoint, str)
                    else None
                )
                if endpoint_match is None:
                    raise ValueError
                container_port = int(endpoint_match.group(1))
                if not 1 <= container_port <= 65535:
                    raise ValueError
                endpoint_protocol = endpoint_match.group(2)
                if bindings is None:
                    continue
                if not isinstance(bindings, list):
                    raise ValueError
                for binding in bindings:
                    if not isinstance(binding, Mapping) or set(binding) != {
                        "HostIp", "HostPort"
                    }:
                        raise ValueError
                    host_ip = binding["HostIp"]
                    host_port = binding["HostPort"]
                    if not isinstance(host_ip, str) or not isinstance(host_port, str):
                        raise ValueError
                    parsed_ip_value = ipaddress.ip_address(host_ip)
                    parsed_ip = str(parsed_ip_value)
                    if not re.fullmatch(r"[0-9]+", host_port):
                        raise ValueError
                    parsed_port = int(host_port)
                    if not 1 <= parsed_port <= 65535:
                        raise ValueError
                    if (
                        endpoint_protocol == protocol
                        and (
                            parsed_ip == address
                            or (address == "*" and parsed_ip_value.is_unspecified)
                        )
                        and parsed_port == port
                    ):
                        matched = True
            if matched:
                matching.append(container_id)
        except (_DuplicateJsonKey, TypeError, ValueError, json.JSONDecodeError):
            return None
    if len(matching) != 1:
        return None
    return matching[0]


def _collect_service_facts(
    policy: PreflightPolicy, runner: Any, root_fd: int
) -> tuple[dict[str, Any], list[Finding]]:
    findings: list[Finding] = []
    values: dict[str, Any] = {
        "docker_engine_version": None,
        "compose_version": None,
        "lan_addresses": (),
        "dns_probe": policy.dns_probe,
        "time_synchronized": None,
        "listeners": (),
    }

    docker = _probe(runner, (*_LOCAL_DOCKER, "version", "--format", "{{json .}}"))
    if docker.outcome == "ok":
        try:
            docker_data = _strict_json_loads(docker.stdout)
            client_version = docker_data["Client"]["Version"]
            engine_version = docker_data["Server"]["Version"]
            if (
                not isinstance(client_version, str)
                or not client_version
                or not isinstance(engine_version, str)
                or not engine_version
            ):
                raise KeyError("Client.Version")
            values["docker_engine_version"] = engine_version
            observed = _parse_version(engine_version, "Docker Engine version")
        except (KeyError, TypeError, ValueError, json.JSONDecodeError, PolicyError):
            docker = _Probe("malformed")
    if docker.outcome != "ok":
        summary = _command_failure("Docker Engine probe failed", docker.outcome)
        findings.extend([
            Finding("docker.engine", "refuse", summary),
            Finding(
                "docker.daemon",
                "refuse",
                _command_failure("Docker daemon health probe failed", docker.outcome),
            ),
        ])
    else:
        minimum = _parse_version(policy.minimum_engine_version, "minimum Engine version")
        findings.append(Finding(
            "docker.engine", "pass" if observed >= minimum else "refuse",
            f"Docker Engine {engine_version} detected; minimum is {policy.minimum_engine_version}",
        ))
        findings.append(Finding("docker.daemon", "pass", "Docker daemon responded successfully"))

    compose = _probe(
        runner, (*_LOCAL_DOCKER, "compose", "version", "--format", "json")
    )
    if compose.outcome == "ok":
        try:
            compose_version = _strict_json_loads(compose.stdout)["version"]
            observed_compose = _parse_version(compose_version, "Compose version")
            values["compose_version"] = compose_version.removeprefix("v")
        except (KeyError, TypeError, ValueError, json.JSONDecodeError, PolicyError):
            compose = _Probe("malformed")
    if compose.outcome != "ok":
        findings.append(Finding(
            "docker.compose", "refuse",
            _command_failure("Docker Compose plugin probe failed", compose.outcome),
        ))
    else:
        minimum = _parse_version(policy.minimum_compose_version, "minimum Compose version")
        findings.append(Finding(
            "docker.compose", "pass" if observed_compose >= minimum else "refuse",
            f"Docker Compose {values['compose_version']} detected; minimum is {policy.minimum_compose_version}",
        ))

    address_probe = _probe(runner, ("ip", "-json", "address", "show", "up"))
    addresses: list[str] = []
    if address_probe.outcome == "ok":
        try:
            interfaces = _strict_json_loads(address_probe.stdout)
            if not isinstance(interfaces, list):
                raise TypeError
            for interface in interfaces:
                if interface.get("ifname") == "lo":
                    continue
                for address in interface.get("addr_info", []):
                    if address.get("scope") != "global":
                        continue
                    parsed = ipaddress.ip_address(address["local"])
                    if not (
                        parsed.is_loopback
                        or parsed.is_link_local
                        or parsed.is_multicast
                        or parsed.is_unspecified
                    ):
                        addresses.append(str(parsed))
        except (AttributeError, KeyError, TypeError, ValueError, json.JSONDecodeError):
            address_probe = _Probe("malformed")
    values["lan_addresses"] = tuple(sorted(set(addresses)))
    if address_probe.outcome != "ok":
        lan_summary = _command_failure("LAN address probe failed", address_probe.outcome)
        lan_status = "refuse"
    elif not addresses:
        lan_summary = "No usable non-loopback LAN address detected"
        lan_status = "refuse"
    else:
        lan_summary = f"Usable LAN addresses detected: {', '.join(values['lan_addresses'])}"
        lan_status = "pass"
    findings.append(Finding("network.lan", lan_status, lan_summary))

    dns = _probe(runner, ("getent", "ahosts", policy.dns_probe))
    if dns.outcome == "ok":
        try:
            raw_lines = dns.stdout.splitlines()
            if not raw_lines or any(not line.strip() for line in raw_lines):
                raise ValueError
            for raw_line in raw_lines:
                fields = raw_line.split()
                if len(fields) not in {2, 3}:
                    raise ValueError
                fields[0].encode("ascii")
                ipaddress.ip_address(fields[0])
                if fields[1] not in {"STREAM", "DGRAM", "RAW"}:
                    raise ValueError
                if len(fields) == 3 and not fields[2]:
                    raise ValueError
        except (UnicodeError, ValueError):
            dns = _Probe("malformed")
    findings.append(Finding(
        "network.dns", "pass" if dns.outcome == "ok" else "refuse",
        f"DNS probe for {policy.dns_probe} succeeded" if dns.outcome == "ok"
        else _command_failure(f"DNS probe for {policy.dns_probe} failed", dns.outcome),
    ))

    try:
        marker_snapshot, marker_fd, marker_error = _descriptor_path(
            root_fd,
            "/run/systemd/timesync/synchronized",
            final_directory=False,
            keep_final_fd=True,
        )
    except OSError:
        marker_snapshot, marker_fd, marker_error = None, None, "traversal failed"
    synchronized = False
    if (
        marker_error is None
        and marker_snapshot is not None
        and marker_snapshot.exists
        and marker_fd is not None
    ):
        try:
            os.read(marker_fd, 1)
            synchronized = _path_unchanged(root_fd, marker_snapshot)
        except OSError:
            synchronized = False
        finally:
            os.close(marker_fd)
    values["time_synchronized"] = synchronized
    if synchronized:
        time_status = "pass"
        time_summary = "System time is synchronized"
    else:
        time_status = "refuse"
        time_summary = "System time is not synchronized; synchronization marker is absent or unsafe"
    findings.append(Finding("host.time", time_status, time_summary))

    listeners_probe = _probe(runner, ("ss", "-H", "-lntu", "-p"))
    listener_observations: list[tuple[ListenerFact, str]] = []
    if listeners_probe.outcome == "ok":
        try:
            for line in listeners_probe.stdout.splitlines():
                fields = line.split()
                if len(fields) < 5 or fields[0] not in {"tcp", "udp"}:
                    raise ValueError
                address, port = _listener_endpoint(fields[4])
                if "users:" in line:
                    owner_field = line[line.index("users:") :].strip(" \t\r\n\v\f")
                    if not re.fullmatch(
                        r'users:\(\("[^\"]+",pid=[0-9]+,fd=[0-9]+\)'
                        r'(?:,\("[^\"]+",pid=[0-9]+,fd=[0-9]+\))*\)',
                        owner_field,
                    ):
                        raise ValueError
                    processes = re.findall(
                        r'\("([^\"]+)",pid=([0-9]+),fd=[0-9]+\)', owner_field
                    )
                    owners = sorted({name for name, _pid in processes})
                    pids = sorted({int(pid) for _name, pid in processes})
                else:
                    owners = []
                    pids = []
                listener_observations.append((
                    ListenerFact(fields[0], port, tuple(owners), tuple(pids)),
                    address,
                ))
        except (ValueError, IndexError):
            listeners_probe = _Probe("malformed")
            listener_observations = []
    listener_observations.sort(
        key=lambda item: (
            item[0].protocol,
            item[0].port,
            item[0].owners,
            item[0].pids,
            item[1],
        )
    )
    listeners = [observation[0] for observation in listener_observations]
    values["listeners"] = tuple(listeners)
    collisions = []
    inspected_projects: dict[str, str | None] = {}
    if listeners_probe.outcome == "ok":
        for planned in policy.planned_ports:
            for listener, address in listener_observations:
                if (listener.protocol, listener.port) != (planned.protocol, planned.port):
                    continue
                container_ids: list[str] = []
                verified = len(listener.pids) == 1
                if len(listener.pids) != 1:
                    collisions.append(f"{planned.protocol}/{planned.port}")
                    continue
                for pid in listener.pids:
                    container_id = _container_id_for_pid(root_fd, pid)
                    if container_id is None:
                        verified = False
                        continue
                    container_ids.append(container_id)
                if (
                    not verified
                    and len(listener.pids) == 1
                    and _pid_is_in_docker_service(root_fd, listener.pids[0])
                ):
                    container_id = _published_listener_container(
                        runner, listener.protocol, address, listener.port
                    )
                    if container_id is not None:
                        container_ids = [container_id]
                        verified = True
                for container_id in container_ids:
                    if container_id not in inspected_projects:
                        inspect = _probe(
                            runner,
                            (
                                *_LOCAL_DOCKER,
                                "inspect",
                                "--format",
                                "{{json .Config.Labels}}",
                                container_id,
                            ),
                        )
                        project = None
                        if inspect.outcome == "ok":
                            try:
                                labels = _strict_json_loads(inspect.stdout)
                                if isinstance(labels, dict):
                                    candidate = labels.get(
                                        "com.docker.compose.project"
                                    )
                                    if isinstance(candidate, str) and candidate:
                                        project = candidate
                            except (ValueError, json.JSONDecodeError):
                                pass
                        inspected_projects[container_id] = project
                    if (
                        inspected_projects[container_id]
                        != planned.expected_compose_project
                    ):
                        verified = False
                if not verified:
                    collisions.append(f"{planned.protocol}/{planned.port}")
    if listeners_probe.outcome != "ok":
        ports_status = "refuse"
        ports_summary = _command_failure("Listener probe failed", listeners_probe.outcome)
    elif collisions:
        ports_status = "refuse"
        ports_summary = f"Foreign listeners occupy planned ports: {', '.join(sorted(collisions))}"
    else:
        ports_status = "pass"
        ports_summary = "Planned ports are free or owned by this installation"
    findings.append(Finding("network.ports", ports_status, ports_summary))
    return values, findings


@dataclass(frozen=True)
class _PathSnapshot:
    logical_path: str
    exists: bool
    probe_path: str
    fingerprints: tuple[tuple[int, int, int, int, int, int], ...]
    metadata: os.stat_result = field(compare=False)
    final_directory: bool


def _fingerprint(metadata: os.stat_result) -> tuple[int, int, int, int, int, int]:
    return (
        metadata.st_dev,
        metadata.st_ino,
        stat_module.S_IFMT(metadata.st_mode),
        metadata.st_uid,
        metadata.st_gid,
        metadata.st_ctime_ns,
    )


def _descriptor_path(
    root_fd: int,
    logical_path: str,
    *,
    final_directory: bool,
    keep_final_fd: bool = False,
) -> tuple[_PathSnapshot | None, int | None, str | None]:
    """Traverse beneath root by descriptors without following any symlink."""

    directory_flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_DIRECTORY
    file_flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        current_fd = os.dup(root_fd)
    except OSError:
        return None, None, "injected root descriptor is unavailable"
    fingerprints: list[tuple[int, int, int, int, int, int]] = []
    logical_current = "/"
    try:
        current_metadata = os.fstat(current_fd)
        fingerprints.append(_fingerprint(current_metadata))
        components = Path(logical_path).parts[1:]
        for index, component in enumerate(components):
            is_final = index == len(components) - 1
            flags = directory_flags if not is_final or final_directory else file_flags
            try:
                next_fd = os.open(component, flags, dir_fd=current_fd)
            except FileNotFoundError:
                snapshot = _PathSnapshot(
                    logical_path,
                    False,
                    logical_current,
                    tuple(fingerprints),
                    current_metadata,
                    final_directory,
                )
                return snapshot, None, None
            except OSError as error:
                if error.errno in {errno.ELOOP, errno.ENOTDIR}:
                    try:
                        metadata = os.stat(component, dir_fd=current_fd, follow_symlinks=False)
                    except OSError:
                        return None, None, "path changed while it was being validated"
                    if stat_module.S_ISLNK(metadata.st_mode):
                        return None, None, f"symlink component refused: {component}"
                    return None, None, "path component has the wrong type"
                return None, None, "path metadata could not be read safely"
            os.close(current_fd)
            current_fd = next_fd
            current_metadata = os.fstat(current_fd)
            expected_type = stat_module.S_ISDIR if not is_final or final_directory else stat_module.S_ISREG
            if not expected_type(current_metadata.st_mode):
                return None, None, "path component has the wrong type"
            fingerprints.append(_fingerprint(current_metadata))
            logical_current = "/" + "/".join(components[: index + 1])
        snapshot = _PathSnapshot(
            logical_path,
            True,
            logical_path,
            tuple(fingerprints),
            current_metadata,
            final_directory,
        )
        if keep_final_fd:
            retained_fd = current_fd
            current_fd = -1
            return snapshot, retained_fd, None
        return snapshot, None, None
    finally:
        if current_fd >= 0:
            os.close(current_fd)


def _path_unchanged(root_fd: int, expected: _PathSnapshot) -> bool:
    observed, _fd, error = _descriptor_path(
        root_fd,
        expected.logical_path,
        final_directory=expected.final_directory,
    )
    return error is None and observed == expected


def _parse_df(probe: _Probe) -> int | None:
    if probe.outcome != "ok":
        return None
    lines = probe.stdout.splitlines()
    if len(lines) != 2 or lines[0].strip() != "Avail" or not re.fullmatch(r"[0-9]+", lines[1].strip()):
        return None
    return int(lines[1].strip())


def _probe_with_path_revalidation(
    runner: Any,
    argv: tuple[str, ...],
    root_fd: int,
    expected: _PathSnapshot,
) -> tuple[_Probe, bool]:
    """Run a pathname tool only while the descriptor identity stays stable.

    df and findmnt cannot consume our already-open descriptors.  Re-open every
    component without following links immediately before and after each command
    so a pathname swap cannot make their output authorize a different object.
    """

    before, _fd, error = _descriptor_path(
        root_fd,
        expected.logical_path,
        final_directory=expected.final_directory,
    )
    if error is not None or before != expected:
        return _Probe("error"), True
    result = _probe(runner, argv)
    return result, not _path_unchanged(root_fd, before)


def _read_fd(fd: int, maximum_bytes: int = 1_048_576) -> str:
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = os.read(fd, min(65_536, maximum_bytes + 1 - total))
        if not chunk:
            return b"".join(chunks).decode("utf-8")
        chunks.append(chunk)
        total += len(chunk)
        if total > maximum_bytes:
            raise ValueError("file exceeds read limit")


def _read_identity_descriptor(fd: int, logical_path: str) -> str:
    """Private post-validation seam; never reopens ``logical_path``."""

    del logical_path
    return _read_fd(fd)


def _storage_checks(
    policy: PreflightPolicy,
    runner: Any,
    root_fd: int,
) -> tuple[tuple[StorageFact, ...], str | None, list[Finding]]:
    findings: list[Finding] = []
    facts: list[StorageFact] = []

    root_snapshot, _root_fd, root_path_error = _descriptor_path(
        root_fd, "/", final_directory=True
    )
    root_race = False
    if root_snapshot is None:
        root_probe = _Probe("error")
    else:
        root_probe, root_race = _probe_with_path_revalidation(
            runner,
            ("df", "-B1", "--output=avail", "--", "/"),
            root_fd,
            root_snapshot,
        )
    root_free = _parse_df(root_probe)
    facts.append(StorageFact("/", "/", root_snapshot is not None, root_free))
    if root_path_error is not None:
        findings.append(Finding("storage.root", "refuse", f"Root path validation failed: {root_path_error}"))
    elif root_race:
        findings.append(Finding("storage.root", "refuse", "Root path changed during free-space probe; possible race refused"))
    elif root_probe.outcome != "ok":
        findings.append(Finding("storage.root", "refuse", _command_failure("Root free-space probe failed", root_probe.outcome)))
    elif root_free is None:
        findings.append(Finding("storage.root", "refuse", "Root free-space probe failed: command returned malformed output"))
    elif root_free < policy.root_minimum_free_bytes:
        findings.append(Finding("storage.root", "refuse", f"Root has {root_free} free bytes; minimum is {policy.root_minimum_free_bytes}"))
    else:
        findings.append(Finding("storage.root", "pass", f"Root has {root_free} free bytes; minimum is {policy.root_minimum_free_bytes}"))

    local = policy.local_path
    local_snapshot, _local_fd, path_error = _descriptor_path(
        root_fd, local.path, final_directory=True
    )
    exists = local_snapshot.exists if local_snapshot is not None else False
    ancestor = local_snapshot.probe_path if local_snapshot is not None else "/"
    free: int | None = None
    uid = local_snapshot.metadata.st_uid if local_snapshot is not None and exists else None
    gid = local_snapshot.metadata.st_gid if local_snapshot is not None and exists else None
    if path_error is None and local_snapshot is not None:
        df_probe, raced = _probe_with_path_revalidation(
            runner,
            ("df", "-B1", "--output=avail", "--", ancestor),
            root_fd,
            local_snapshot,
        )
        free = _parse_df(df_probe)
        if raced:
            path_error = f"local path changed during free-space probe; possible race refused"
        elif df_probe.outcome != "ok":
            path_error = _command_failure(f"Free-space probe for {local.path} failed", df_probe.outcome)
        elif free is None:
            path_error = f"Free-space probe for {local.path} failed: command returned malformed output"
    facts.append(StorageFact(local.path, ancestor, exists, free, uid, gid))
    if path_error is not None:
        local_status, local_summary = "refuse", f"Local storage {local.path}: {path_error}"
    elif free is not None and free < local.minimum_free_bytes:
        local_status, local_summary = "refuse", f"Local storage has {free} free bytes; minimum is {local.minimum_free_bytes}"
    elif exists and (uid, gid) != (local.expected_uid, local.expected_gid):
        local_status, local_summary = "refuse", f"Local storage ownership is {uid}:{gid}; expected {local.expected_uid}:{local.expected_gid}"
    elif exists:
        local_status, local_summary = "pass", f"Local storage {local.path} is ready with {free} free bytes"
    else:
        local_status, local_summary = "pass", f"Local storage {local.path} is planned absent; checked nearest existing ancestor {ancestor}"
    findings.append(Finding("storage.local", local_status, local_summary))

    for mount in policy.required_mounts:
        mount_snapshot, _mount_fd, mount_error = _descriptor_path(
            root_fd, mount.path, final_directory=True
        )
        mount_exists = mount_snapshot.exists if mount_snapshot is not None else False
        mount_ancestor = mount_snapshot.probe_path if mount_snapshot is not None else "/"
        free = None
        uid = mount_snapshot.metadata.st_uid if mount_snapshot is not None and mount_exists else None
        gid = mount_snapshot.metadata.st_gid if mount_snapshot is not None and mount_exists else None
        source = filesystem = access_mode = None
        mounted = False
        if mount_error is None and not mount_exists:
            mount_error = f"required mount target is absent; nearest existing ancestor is {mount_ancestor}"
        if mount_error is None and mount_snapshot is not None:
            findmnt, raced = _probe_with_path_revalidation(
                runner,
                ("findmnt", "--json", "--target", mount.path, "--output", "TARGET,SOURCE,FSTYPE,OPTIONS"),
                root_fd,
                mount_snapshot,
            )
            if raced:
                mount_error = f"mount target changed during mount probe; possible race refused"
            if mount_error is None and findmnt.outcome == "ok":
                try:
                    data = _strict_json_loads(findmnt.stdout)
                    if not isinstance(data, Mapping) or set(data) != {"filesystems"}:
                        raise ValueError
                    entries = data["filesystems"]
                    if not isinstance(entries, list) or len(entries) != 1:
                        raise ValueError
                    entry = entries[0]
                    if not isinstance(entry, Mapping) or set(entry) != {"target", "source", "fstype", "options"}:
                        raise ValueError
                    if any(not isinstance(entry[key], str) or not entry[key] for key in entry):
                        raise ValueError
                    source, filesystem = entry["source"], entry["fstype"]
                    options = entry["options"].split(",")
                    if (
                        any(
                            not option
                            or option != option.strip()
                            or option.startswith(("ro=", "rw="))
                            or any(
                                character.isspace()
                                or unicodedata.category(character).startswith("C")
                                for character in option
                            )
                            for option in options
                        )
                        or len(options) != len(set(options))
                        or (("ro" in options) + ("rw" in options)) != 1
                    ):
                        raise ValueError
                    access_mode = "ro" if "ro" in options else "rw"
                    if entry["target"] != mount.path:
                        mount_error = f"required mount is covered by {entry['target']}, not mounted at the exact target"
                    else:
                        mounted = True
                except _DuplicateJsonKey:
                    findmnt = _Probe("duplicate")
                except (KeyError, TypeError, ValueError, json.JSONDecodeError):
                    findmnt = _Probe("malformed")
            if mount_error is None and findmnt.outcome != "ok":
                mount_error = _command_failure(f"Mount probe for {mount.path} failed", findmnt.outcome)
        if mount_error is None and mount_snapshot is not None:
            df_probe, raced = _probe_with_path_revalidation(
                runner,
                ("df", "-B1", "--output=avail", "--", mount.path),
                root_fd,
                mount_snapshot,
            )
            free = _parse_df(df_probe)
            if raced:
                mount_error = f"mount target changed during free-space probe; possible race refused"
            elif df_probe.outcome != "ok":
                mount_error = _command_failure(f"Free-space probe for {mount.path} failed", df_probe.outcome)
            elif free is None:
                mount_error = f"Free-space probe for {mount.path} failed: command returned malformed output"
        facts.append(StorageFact(mount.path, mount.path if mount_exists else mount_ancestor, mount_exists, free, uid, gid, source, filesystem, access_mode, mounted))
        if mount_error is not None:
            status, summary = "refuse", f"Required mount {mount.path}: {mount_error}"
        elif source != mount.expected_source:
            status, summary = "refuse", f"Required mount {mount.path} source is {source}; expected {mount.expected_source}"
        elif filesystem not in mount.filesystems:
            status, summary = "refuse", f"Required mount {mount.path} filesystem is {filesystem}; allowed: {', '.join(mount.filesystems)}"
        elif access_mode != mount.access_mode:
            status, summary = "refuse", f"Required mount {mount.path} access mode is {access_mode}; expected {mount.access_mode}"
        elif (uid, gid) != (mount.expected_uid, mount.expected_gid):
            status, summary = "refuse", f"Required mount {mount.path} ownership is {uid}:{gid}; expected {mount.expected_uid}:{mount.expected_gid}"
        elif free is not None and free < mount.minimum_free_bytes:
            status, summary = "refuse", f"Required mount {mount.path} has {free} free bytes; minimum is {mount.minimum_free_bytes}"
        else:
            status, summary = "pass", f"Required mount {mount.path} exactly matches source, filesystem, access, ownership, and free-space policy"
        findings.append(Finding(f"storage.mount.{mount.path}", status, summary))

    identity: str | None = None
    identity_path = policy.installation_identity_path
    if path_error is not None:
        identity_finding = Finding(
            "installation.identity",
            "refuse",
            f"Installation identity is ambiguous because local storage is unsafe: {path_error}",
        )
    elif not exists:
        identity_finding = Finding("installation.identity", "pass", "Installation identity is planned absent on clean install")
    elif identity_path is None:
        identity_finding = Finding("installation.identity", "refuse", "Installation identity policy is missing")
    else:
        identity_snapshot, identity_fd, identity_error = _descriptor_path(
            root_fd,
            identity_path,
            final_directory=False,
            keep_final_fd=True,
        )
        if identity_error is not None:
            identity_finding = Finding("installation.identity", "refuse", f"Installation identity is ambiguous: {identity_error}")
        elif identity_snapshot is None or not identity_snapshot.exists or identity_fd is None:
            identity_finding = Finding("installation.identity", "refuse", "Existing local storage has no installation identity")
        else:
            try:
                identity_text = _read_identity_descriptor(identity_fd, identity_path)
            except Exception:
                identity_text = None
            finally:
                os.close(identity_fd)
            if not _path_unchanged(root_fd, identity_snapshot):
                identity_finding = Finding(
                    "installation.identity",
                    "refuse",
                    "Installation identity path changed during descriptor read; possible race refused",
                )
            elif identity_text is None:
                identity_finding = Finding("installation.identity", "refuse", "Installation identity could not be read safely")
            else:
                try:
                    raw = _strict_json_loads(identity_text)
                    if not isinstance(raw, Mapping) or set(raw) != {"identity"} or not isinstance(raw["identity"], str) or not raw["identity"]:
                        raise ValueError
                    identity = raw["identity"]
                except _DuplicateJsonKey:
                    identity_finding = Finding("installation.identity", "refuse", "Installation identity contains a duplicate JSON key")
                except (ValueError, json.JSONDecodeError):
                    identity_finding = Finding("installation.identity", "refuse", "Installation identity is malformed or ambiguous")
                else:
                    if identity == policy.expected_installation_identity:
                        identity_finding = Finding("installation.identity", "pass", f"Existing installation identity {identity} matches policy")
                    else:
                        identity_finding = Finding("installation.identity", "refuse", f"Foreign installation identity {identity} conflicts with policy")
    findings.append(identity_finding)
    return tuple(facts), identity, findings


def _run_preflight_fd(
    policy: PreflightPolicy,
    *,
    root_fd: int,
    architecture: str | None = None,
    cpu_count: int | None | object = _UNSET,
    command_runner: Any | None = None,
) -> PreflightReport:
    """Collect and evaluate read-only base host facts.

    ``architecture`` and ``cpu_count`` are injectable observations for tests;
    when omitted they are read through the standard library.
    """

    os_error = False
    try:
        os_id, os_version_id = _parse_os_release(root_fd)
    except (OSError, UnicodeError, ValueError):
        os_id = None
        os_version_id = None
        os_error = True

    observed_architecture = platform.machine() if architecture is None else architecture
    observed_cpu_count = os.cpu_count() if cpu_count is _UNSET else cpu_count
    if (
        observed_cpu_count is not None
        and (
            not isinstance(observed_cpu_count, int)
            or isinstance(observed_cpu_count, bool)
            or observed_cpu_count <= 0
        )
    ):
        observed_cpu_count = None
    memory_bytes = _read_memory_bytes(root_fd)
    runner = BoundedCommandRunner() if command_runner is None else command_runner
    service_values, service_findings = _collect_service_facts(policy, runner, root_fd)
    storage_facts, installation_identity, storage_findings = _storage_checks(
        policy, runner, root_fd
    )

    facts = HostFacts(
        os_id=os_id,
        os_version_id=os_version_id,
        architecture=observed_architecture,
        cpu_count=observed_cpu_count,
        memory_bytes=memory_bytes,
        **service_values,
        storage_paths=storage_facts,
        installation_identity=installation_identity,
    )

    required_os = f"{policy.os_id} {policy.os_version_id}"
    if os_error:
        os_finding = Finding(
            "host.os",
            "refuse",
            f"Operating system identity is missing or malformed; {required_os} is required",
        )
    elif os_id == policy.os_id and os_version_id == policy.os_version_id:
        os_finding = Finding("host.os", "pass", f"{required_os} detected")
    else:
        os_finding = Finding(
            "host.os",
            "refuse",
            f"Unsupported operating system; {required_os} is required",
        )

    if observed_architecture in policy.architectures:
        architecture_finding = Finding(
            "host.architecture", "pass", f"Architecture {observed_architecture} detected"
        )
    else:
        supported = ", ".join(policy.architectures)
        architecture_finding = Finding(
            "host.architecture",
            "refuse",
            f"Unsupported architecture {observed_architecture or '(empty)'}; expected {supported}",
        )

    cpu_finding = Finding(
        "host.cpu",
        "pass" if observed_cpu_count is not None else "warn",
        (
            f"CPU count detected: {observed_cpu_count}"
            if observed_cpu_count is not None
            else "CPU count could not be determined"
        ),
    )
    memory_finding = Finding(
        "host.memory",
        "pass" if memory_bytes is not None else "warn",
        (
            f"Memory detected: {memory_bytes} bytes"
            if memory_bytes is not None
            else "Memory size could not be determined"
        ),
    )

    return aggregate_report(
        facts,
        [os_finding, architecture_finding, cpu_finding, memory_finding,
         *service_findings, *storage_findings],
    )


class RootTrustError(RuntimeError):
    """Raised when one opened root cannot remain a trustworthy anchor."""


def _root_identity(metadata: os.stat_result) -> tuple[int, int, int]:
    return (
        metadata.st_dev,
        metadata.st_ino,
        stat_module.S_IFMT(metadata.st_mode),
    )


@dataclass
class _RootHandle:
    path: Path
    fd: int
    identity: tuple[int, int, int]

    def verify_unchanged(self) -> None:
        descriptor = os.fstat(self.fd)
        pathname = os.stat(self.path, follow_symlinks=False)
        if (
            not stat_module.S_ISDIR(descriptor.st_mode)
            or not stat_module.S_ISDIR(pathname.st_mode)
            or _root_identity(descriptor) != self.identity
            or _root_identity(pathname) != self.identity
        ):
            raise RootTrustError("root identity changed")

    def close(self) -> None:
        os.close(self.fd)


def _open_root_handle(value: str | os.PathLike[str]) -> _RootHandle:
    """Open one no-follow directory descriptor for the complete preflight."""

    root = Path(value).absolute()
    flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_DIRECTORY
    root_fd = os.open(root, flags)
    try:
        metadata = os.fstat(root_fd)
        if not stat_module.S_ISDIR(metadata.st_mode):
            raise RootTrustError("root is not a directory")
        probe_fd = os.open(".", flags, dir_fd=root_fd)
        os.close(probe_fd)
        return _RootHandle(root, root_fd, _root_identity(metadata))
    except Exception:
        os.close(root_fd)
        raise


def run_preflight(
    policy: PreflightPolicy,
    *,
    root: str | os.PathLike[str] = "/",
    architecture: str | None = None,
    cpu_count: int | None | object = _UNSET,
    command_runner: Any | None = None,
) -> PreflightReport:
    """Open one root descriptor, collect facts beneath it, and verify identity."""

    handle = _open_root_handle(root)
    try:
        report = _run_preflight_fd(
            policy,
            root_fd=handle.fd,
            architecture=architecture,
            cpu_count=cpu_count,
            command_runner=command_runner,
        )
        handle.verify_unchanged()
        return report
    finally:
        handle.close()


def _quarantine_failed_process_stdout(stream: TextIO) -> None:
    """Move the process stdout to devnull after its real stream fails."""

    if stream is not sys.stdout:
        return
    try:
        if stream.fileno() != 1:
            return
    except (AttributeError, OSError, ValueError):
        return
    try:
        devnull_fd = os.open(os.devnull, os.O_WRONLY | os.O_CLOEXEC)
        try:
            os.dup2(devnull_fd, 1)
        finally:
            os.close(devnull_fd)
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    except Exception:
        # The original write error remains the CLI result.  Never close an
        # injected or caller-owned stream while attempting shutdown hygiene.
        pass


def _quarantine_failed_process_stderr(stream: TextIO) -> None:
    """Move the process stderr to devnull after its real stream fails."""

    if stream is not sys.stderr:
        return
    try:
        if stream.fileno() != 2:
            return
    except (AttributeError, OSError, ValueError):
        return
    try:
        devnull_fd = os.open(os.devnull, os.O_WRONLY | os.O_CLOEXEC)
        try:
            os.dup2(devnull_fd, 2)
        finally:
            os.close(devnull_fd)
        sys.stderr = open(os.devnull, "w", encoding="utf-8")
    except Exception:
        pass


def _diagnostic(stderr: TextIO, message: str) -> None:
    """Write and flush one bounded diagnostic without changing CLI outcome."""

    try:
        stderr.write(message + "\n")
        stderr.flush()
    except Exception:
        _quarantine_failed_process_stderr(stderr)


class _CliArgumentError(ValueError):
    pass


class _CliArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        del message
        raise _CliArgumentError("invalid arguments")


def main(
    argv: list[str] | None = None,
    *,
    stdout: TextIO = sys.stdout,
    stderr: TextIO = sys.stderr,
) -> int:
    """Run the preflight CLI and write one compact report to stdout."""

    parser = _CliArgumentParser(prog="python3 -m bootstrap.preflight")
    parser.add_argument("--policy", required=True)
    parser.add_argument("--root", default="/")
    try:
        arguments = parser.parse_args(argv)
    except _CliArgumentError:
        _diagnostic(stderr, "preflight: invalid arguments")
        return 2
    try:
        policy_data = _strict_json_loads(_load_policy_text(arguments.policy))
        policy = PreflightPolicy.from_mapping(policy_data)
    except (OSError, UnicodeError, ValueError):
        _diagnostic(stderr, "preflight: invalid policy")
        return 2
    try:
        report = run_preflight(policy, root=arguments.root)
    except (OSError, RootTrustError, ValueError):
        _diagnostic(stderr, "preflight: invalid root")
        return 2
    except Exception:
        _diagnostic(stderr, "preflight: unable to produce a trustworthy report")
        return 2
    try:
        if report.result not in _VALID_STATUSES:
            raise ValueError("invalid report result")
        encoded_report = json.dumps(
            report.to_dict(),
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    except Exception:
        _diagnostic(stderr, "preflight: unable to produce a trustworthy report")
        return 2
    try:
        stdout.write(encoded_report + "\n")
        stdout.flush()
    except Exception:
        _quarantine_failed_process_stdout(stdout)
        _diagnostic(stderr, "preflight: unable to write report")
        return 2
    return 1 if report.result == "refuse" else 0


if __name__ == "__main__":
    raise SystemExit(main())
