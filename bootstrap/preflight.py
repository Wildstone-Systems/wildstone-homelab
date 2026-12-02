"""Read-only base host preflight checks.

This module deliberately uses only the Python standard library.  Fact collection
accepts an alternate filesystem root so tests and later qualification tooling do
not need to inspect or mutate the running host.
"""

from __future__ import annotations

import ipaddress
import json
import math
import os
import platform
import re
import shlex
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping


REPORT_SCHEMA_VERSION = 1
_TRUSTED_SYSTEM_PATH = "/usr/sbin:/usr/bin:/sbin:/bin"
_LOCAL_DOCKER = ("docker", "--host", "unix:///var/run/docker.sock")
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

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "PreflightPolicy":
        if not isinstance(value, Mapping):
            raise PolicyError("policy must be an object")
        if set(value) != {
            "schema_version", "host", "docker", "network", "planned_ports"
        }:
            raise PolicyError(
                "policy must contain schema_version, host, docker, network, and planned_ports"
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

        return cls(
            schema_version=1,
            os_id=os_id,
            os_version_id=os_version_id,
            architectures=tuple(architectures),
            minimum_engine_version=docker["minimum_engine_version"],
            minimum_compose_version=docker["minimum_compose_version"],
            dns_probe=network["dns_probe"],
            planned_ports=tuple(ports),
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


def _probe(command_runner: Any, argv: tuple[str, ...]) -> _Probe:
    try:
        result = command_runner.run(argv)
    except FileNotFoundError:
        return _Probe("missing")
    except subprocess.TimeoutExpired:
        return _Probe("timeout")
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
    }
    return f"{subject}: {descriptions[outcome]}"


def _container_id_for_pid(root: Path, pid: int) -> str | None:
    try:
        lines = (root / "proc" / str(pid) / "cgroup").read_text(
            encoding="utf-8"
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


def _listener_port(endpoint: str) -> int:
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
        ipaddress.ip_address(address)
    port = int(raw_port)
    if not 1 <= port <= 65535:
        raise ValueError
    return port


def _collect_service_facts(
    policy: PreflightPolicy, runner: Any, root: Path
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
            docker_data = json.loads(docker.stdout)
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
        except (KeyError, TypeError, json.JSONDecodeError, PolicyError):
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
            compose_version = json.loads(compose.stdout)["version"]
            observed_compose = _parse_version(compose_version, "Compose version")
            values["compose_version"] = compose_version.removeprefix("v")
        except (KeyError, TypeError, json.JSONDecodeError, PolicyError):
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
            interfaces = json.loads(address_probe.stdout)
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
            lines = [line.split() for line in dns.stdout.splitlines() if line.strip()]
            if not lines or any(len(line) < 3 for line in lines):
                raise ValueError
            for line in lines:
                ipaddress.ip_address(line[0])
        except ValueError:
            dns = _Probe("malformed")
    findings.append(Finding(
        "network.dns", "pass" if dns.outcome == "ok" else "refuse",
        f"DNS probe for {policy.dns_probe} succeeded" if dns.outcome == "ok"
        else _command_failure(f"DNS probe for {policy.dns_probe} failed", dns.outcome),
    ))

    time_probe = _probe(
        runner, ("timedatectl", "show", "--property=NTPSynchronized", "--value")
    )
    if time_probe.outcome == "ok" and time_probe.stdout.strip() in {"yes", "no"}:
        values["time_synchronized"] = time_probe.stdout.strip() == "yes"
    elif time_probe.outcome == "ok":
        time_probe = _Probe("malformed")
    if time_probe.outcome != "ok":
        time_status = "refuse"
        time_summary = _command_failure("Time synchronization probe failed", time_probe.outcome)
    elif not values["time_synchronized"]:
        time_status = "refuse"
        time_summary = "System time is not synchronized"
    else:
        time_status = "pass"
        time_summary = "System time is synchronized"
    findings.append(Finding("host.time", time_status, time_summary))

    listeners_probe = _probe(runner, ("ss", "-H", "-lntu", "-p"))
    listeners = []
    if listeners_probe.outcome == "ok":
        try:
            for line in listeners_probe.stdout.splitlines():
                fields = line.split()
                if len(fields) < 5 or fields[0] not in {"tcp", "udp"}:
                    raise ValueError
                port = _listener_port(fields[4])
                if "users:" in line:
                    owner_field = line[line.index("users:") :]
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
                listeners.append(
                    ListenerFact(fields[0], port, tuple(owners), tuple(pids))
                )
        except (ValueError, IndexError):
            listeners_probe = _Probe("malformed")
            listeners = []
    listeners.sort(
        key=lambda item: (item.protocol, item.port, item.owners, item.pids)
    )
    values["listeners"] = tuple(listeners)
    collisions = []
    inspected_projects: dict[str, str | None] = {}
    if listeners_probe.outcome == "ok":
        for planned in policy.planned_ports:
            for listener in listeners:
                if (listener.protocol, listener.port) != (planned.protocol, planned.port):
                    continue
                verified = bool(listener.pids)
                for pid in listener.pids:
                    container_id = _container_id_for_pid(root, pid)
                    if container_id is None:
                        verified = False
                        continue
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
                                labels = json.loads(inspect.stdout)
                                if isinstance(labels, dict):
                                    candidate = labels.get(
                                        "com.docker.compose.project"
                                    )
                                    if isinstance(candidate, str) and candidate:
                                        project = candidate
                            except json.JSONDecodeError:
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


def run_preflight(
    policy: PreflightPolicy,
    *,
    root: str | os.PathLike[str] = "/",
    architecture: str | None = None,
    cpu_count: int | None | object = _UNSET,
    command_runner: Any | None = None,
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
    runner = BoundedCommandRunner() if command_runner is None else command_runner
    service_values, service_findings = _collect_service_facts(policy, runner, root_path)

    facts = HostFacts(
        os_id=os_id,
        os_version_id=os_version_id,
        architecture=observed_architecture,
        cpu_count=observed_cpu_count,
        memory_bytes=memory_bytes,
        **service_values,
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
        [os_finding, architecture_finding, cpu_finding, memory_finding, *service_findings],
    )
