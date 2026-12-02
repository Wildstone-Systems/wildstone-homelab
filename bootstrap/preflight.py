"""Read-only base host preflight checks.

This module deliberately uses only the Python standard library.  Fact collection
accepts an alternate filesystem root so tests and later qualification tooling do
not need to inspect or mutate the running host.
"""

from __future__ import annotations

import os
import platform
import re
import shlex
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping


REPORT_SCHEMA_VERSION = 1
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
class HostFacts:
    """Immutable base facts observed from a host."""

    os_id: str | None
    os_version_id: str | None
    architecture: str
    cpu_count: int | None
    memory_bytes: int | None

    def to_dict(self) -> dict[str, str | int | None]:
        return {
            "architecture": self.architecture,
            "cpu_count": self.cpu_count,
            "memory_bytes": self.memory_bytes,
            "os_id": self.os_id,
            "os_version_id": self.os_version_id,
        }


@dataclass(frozen=True)
class PreflightPolicy:
    """Validated policy for the supported base host profile."""

    schema_version: int
    os_id: str
    os_version_id: str
    architectures: tuple[str, ...]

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

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "PreflightPolicy":
        if not isinstance(value, Mapping):
            raise PolicyError("policy must be an object")
        if set(value) != {"schema_version", "host"}:
            raise PolicyError("policy must contain only schema_version and host")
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

        return cls(
            schema_version=1,
            os_id=os_id,
            os_version_id=os_version_id,
            architectures=tuple(architectures),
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


def _parse_os_release(path: Path) -> tuple[str, str]:
    values: dict[str, str] = {}
    text = path.read_text(encoding="utf-8")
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


def _read_memory_bytes(path: Path) -> int | None:
    try:
        lines = path.read_text(encoding="ascii").splitlines()
    except (OSError, UnicodeError):
        return None
    for line in lines:
        match = re.fullmatch(r"MemTotal:\s+([0-9]+)\s+kB", line)
        if match:
            kibibytes = int(match.group(1))
            return kibibytes * 1024 if kibibytes > 0 else None
    return None


def run_preflight(
    policy: PreflightPolicy,
    *,
    root: str | os.PathLike[str] = "/",
    architecture: str | None = None,
    cpu_count: int | None | object = _UNSET,
) -> PreflightReport:
    """Collect and evaluate read-only base host facts.

    ``architecture`` and ``cpu_count`` are injectable observations for tests;
    when omitted they are read through the standard library.
    """

    root_path = Path(root)
    os_error = False
    try:
        os_id, os_version_id = _parse_os_release(root_path / "etc" / "os-release")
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
    memory_bytes = _read_memory_bytes(root_path / "proc" / "meminfo")

    facts = HostFacts(
        os_id=os_id,
        os_version_id=os_version_id,
        architecture=observed_architecture,
        cpu_count=observed_cpu_count,
        memory_bytes=memory_bytes,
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
        facts, [os_finding, architecture_finding, cpu_finding, memory_finding]
    )
