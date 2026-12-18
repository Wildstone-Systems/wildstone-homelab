"""Bounded, explicitly approved Docker prerequisite acquisition.

No production version defaults and no CLI integration. See bootstrap/README.md.
"""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from bootstrap import preflight as pf


@dataclass(frozen=True)
class Inspection:
    state: str
    preflight: pf.PreflightReport
    packages: tuple[tuple[str, str, str], ...]


class PackageError(ValueError):
    """A redacted refusal; never includes command output or policy contents."""


@dataclass(frozen=True)
class PackagePolicy:
    """Explicit operator-qualified source/key, package closure and runtime pins."""

    qualification: str
    key: str
    key_sha256: str
    packages: tuple[tuple[str, str], ...]
    engine_version: str
    compose_version: str
    apt_sources: tuple[tuple[str, str], ...]

    def __post_init__(self):
        try:
            if not isinstance(self.qualification, str) or not self.qualification.strip():
                raise ValueError()
            if (not isinstance(self.key, str) or len(self.key) > 65536 or
                    not self.key.startswith("-----BEGIN PGP PUBLIC KEY BLOCK-----\n") or
                    not self.key.endswith("-----END PGP PUBLIC KEY BLOCK-----\n") or
                    hashlib.sha256(self.key.encode("ascii")).hexdigest() != self.key_sha256):
                raise ValueError()
            for version in (self.engine_version, self.compose_version):
                if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
                    raise ValueError()
            for field in ("packages", "apt_sources"):
                entries = tuple(tuple(entry) for entry in getattr(self, field))
                if any(len(entry) != 2 for entry in entries) or len(dict(entries)) != len(entries):
                    raise ValueError()
                object.__setattr__(self, field, tuple(sorted(entries)))
            if not REQUIRED_PACKAGES <= dict(self.packages).keys():
                raise ValueError()
            for name, version in self.packages:
                if (not re.fullmatch(r"[a-z0-9][a-z0-9+.-]+", name) or
                        not re.fullmatch(r"[0-9][A-Za-z0-9.+:~\-]*", version)):
                    raise ValueError()
            for path, digest in self.apt_sources:
                if (path == SOURCE_PATH or not _source_name(path) or
                        not re.fullmatch(r"[0-9a-f]{64}", digest)):
                    raise ValueError()
        except (TypeError, ValueError, UnicodeError):
            raise PackageError("invalid explicit package/source/version policy") from None


REQUIRED_PACKAGES = frozenset({"docker-ce", "docker-ce-cli", "containerd.io",
                               "docker-buildx-plugin", "docker-compose-plugin"})
SOURCE_PATH = "/etc/apt/sources.list.d/wildstone-docker.sources"
KEY_PATH = "/etc/apt/keyrings/wildstone-docker.asc"
SOURCE = ("Types: deb\nURIs: https://download.docker.com/linux/ubuntu\n"
          "Suites: noble\nComponents: stable\nArchitectures: amd64\n"
          f"Signed-By: {KEY_PATH}\n")


@dataclass(frozen=True)
class Plan:
    policy: PackagePolicy
    inspection: Inspection
    root: str
    commands: tuple[tuple[str, ...], ...]
    file_writes: tuple[tuple[str, str], ...]

    @property
    def operation_id(self):
        return hashlib.sha256(json.dumps(asdict(self), sort_keys=True).encode()).hexdigest()


def _source_name(path):
    return path == "/etc/apt/sources.list" or bool(re.fullmatch(
        r"/etc/apt/sources.list.d/[A-Za-z0-9_.-]+\.(?:list|sources)", path))


def _target(root, logical):
    target = Path(root).absolute()
    if target.is_symlink() or not target.is_dir():
        raise PackageError("unsafe filesystem root")
    for part in Path(logical).parts[1:]:
        target = target / part
        if target.is_symlink():
            raise PackageError("unsafe source/runtime path")
    return target


def _check_sources(root, policy):
    try:
        directory = _target(root, "/etc/apt/sources.list.d")
        paths = ["/etc/apt/sources.list"] if _target(root, "/etc/apt/sources.list").exists() else []
        if directory.exists():
            paths += ["/etc/apt/sources.list.d/" + entry.name for entry in directory.iterdir()
                      if entry.suffix in {".list", ".sources"}]
        actual = {}
        for path in paths:
            content = pf._load_policy_text(_target(root, path))
            if path == SOURCE_PATH:
                if content != SOURCE:
                    raise PackageError("conflicting Docker source")
            else:
                if "download.docker.com" in content:
                    raise PackageError("conflicting Docker source")
                actual[path] = hashlib.sha256(content.encode()).hexdigest()
        if actual != dict(policy.apt_sources):
            raise PackageError("reviewed apt source snapshot differs")
        key = _target(root, KEY_PATH)
        if key.exists() and pf._load_policy_text(key) != policy.key:
            raise PackageError("conflicting Docker source key")
    except (OSError, UnicodeError, ValueError):
        raise PackageError("invalid or conflicting apt source policy") from None


def propose(observation, policy, *, root="/"):
    """Describe the one clean-host operation without files or network writes."""

    facts = observation.preflight.facts
    if (facts.os_id, facts.os_version_id, facts.architecture) != ("ubuntu", "24.04", "x86_64"):
        raise PackageError("unsupported platform")
    if observation.state != "absent":
        raise PackageError("existing, conflicting or ambiguous runtime; acquisition refused")
    pins = dict(policy.packages)
    if any(name in pins and (status != "ii " or version != pins[name])
           for name, status, version in observation.packages):
        raise PackageError("existing package would change; acquisition refused")
    _check_sources(root, policy)
    command = ("apt-get", "--yes", "--no-remove", "--no-upgrade", "--no-install-recommends",
               "install", *(f"{name}={version}" for name, version in policy.packages))
    return Plan(policy, observation, str(Path(root).absolute()),
                (("apt-get", "-o", "APT::Update::Error-Mode=any", "update"), command),
                ((KEY_PATH, policy.key), (SOURCE_PATH, SOURCE)))


class PackageCommandRunner:
    """Run apt with closed stdin, fixed environment and a five-minute timeout."""

    def run(self, argv, *, apt_config=None):
        environment = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "HOME": "/nonexistent",
                       "LC_ALL": "C", "LANG": "C", "DEBIAN_FRONTEND": "noninteractive",
                       "NEEDRESTART_MODE": "l"}
        if apt_config is not None:
            environment["APT_CONFIG"] = str(apt_config)
        return subprocess.run(tuple(argv), stdin=subprocess.DEVNULL, capture_output=True,
                              text=True, timeout=300, check=False, shell=False,
                              env=environment)


@dataclass(frozen=True)
class AcquisitionResult:
    status: str
    inspection: Inspection | None


def execute(plan, preflight_policy, *, approval, root="/", command_runner=None, architecture=None):
    """Reinspect and acquire only the exact approved operation; never retry."""

    if approval != plan.operation_id:
        raise PackageError("explicit operation approval required")
    if str(Path(root).absolute()) != plan.root:
        raise PackageError("operation root differs")
    if plan.root != "/" and command_runner is None:
        raise PackageError("alternate root requires controlled fixture runner")
    runner = pf.BoundedCommandRunner() if command_runner is None else command_runner
    package_runner = PackageCommandRunner() if command_runner is None else command_runner
    fresh = inspect(preflight_policy, root=root, command_runner=runner, architecture=architecture)
    rebuilt = propose(fresh, plan.policy, root=root)
    # Free space and other volatile preflight facts are read back, not used as
    # package-operation identity. Platform/runtime/source validation still runs.
    if (fresh.packages != plan.inspection.packages or
            replace(rebuilt, inspection=plan.inspection) != plan):
        raise PackageError("host observation or operation changed; review again")
    try:
        for logical, content in plan.file_writes:
            target = _target(root, logical)
            target.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
            if not target.exists():
                with target.open("x", encoding="ascii") as stream:
                    stream.write(content)
                target.chmod(0o644)
        if package_runner.run(plan.commands[0]).returncode != 0:
            raise PackageError("package index update failed")
        simulated = package_runner.run(("apt-get", "--simulate", *plan.commands[1][1:]))
        expected = {name: version for name, version in plan.policy.packages
                    if not any(n == name and status == "ii " for n, status, _v in fresh.packages)}
        proposed = {}
        for line in simulated.stdout.splitlines():
            if line.startswith(("Remv ", "Purg ")):
                raise PackageError("package removals refused")
            if line.startswith("Inst "):
                match = re.fullmatch(r"Inst ([a-z0-9][a-z0-9+.-]+) \(([^ ]+) [^\n]+\)", line)
                if match is None or match[1] in proposed:
                    raise PackageError("unreviewed package change")
                proposed[match[1]] = match[2]
        if simulated.returncode != 0 or proposed != expected:
            raise PackageError("package dependency closure differs from approval")
        if package_runner.run(plan.commands[1]).returncode != 0:
            raise PackageError("package installation failed")
    except (Exception, KeyboardInterrupt):
        try:
            observed = inspect(preflight_policy, root=root, command_runner=runner, architecture=architecture)
        except (Exception, KeyboardInterrupt):
            observed = None
        return AcquisitionResult("uncertain", observed)
    try:
        observed = inspect(preflight_policy, root=root, command_runner=runner, architecture=architecture)
    except (Exception, KeyboardInterrupt):
        return AcquisitionResult("uncertain", None)
    installed = {name: version for name, status, version in observed.packages if status == "ii "}
    exact = all(installed.get(name) == version for name, version in plan.policy.packages)
    exact = exact and observed.preflight.facts.docker_engine_version == plan.policy.engine_version
    exact = exact and observed.preflight.facts.compose_version == plan.policy.compose_version
    ready = exact and observed.state == "existing" and observed.preflight.result != "refuse"
    return AcquisitionResult("ready" if ready else "refuse", observed)


def inspect(preflight_policy, *, root="/", command_runner=None, architecture=None):
    """Supplement existing preflight with bounded package/runtime-presence facts."""

    runner = pf.BoundedCommandRunner() if command_runner is None else command_runner
    try:
        report = pf.run_preflight(preflight_policy, root=root, command_runner=runner,
                                  architecture=architecture)
        query = pf._probe(runner, ("dpkg-query", "-W", "-f=${Package}\t${db:Status-Abbrev}\t${Version}\\n"))
    except (Exception, KeyboardInterrupt):
        raise PackageError("inspection unavailable") from None
    if query.outcome != "ok":
        return Inspection("refuse", report, ())
    rows = tuple(tuple(line.split("\t")) for line in query.stdout.splitlines())
    if (any(len(row) != 3 for row in rows) or
            len({row[0] for row in rows}) != len(rows)):
        return Inspection("refuse", report, ())
    if any(not re.fullmatch(r"[a-z0-9][a-z0-9+.:\-]*", name) or status not in {"ii ", "rc "}
           or not version for name, status, version in rows):
        return Inspection("refuse", report, rows)
    supported = (report.facts.os_id, report.facts.os_version_id, report.facts.architecture) == (
        "ubuntu", "24.04", "x86_64")
    if not supported:
        return Inspection("refuse", report, rows)
    if all(report.finding(check).status == "pass" for check in
           ("docker.engine", "docker.daemon", "docker.compose")):
        return Inspection("existing", report, rows)
    missing = all("command is unavailable" in report.finding(check).summary
                  for check in ("docker.engine", "docker.compose"))
    conflicts = REQUIRED_PACKAGES | {"docker.io", "docker-compose", "docker-compose-v2",
                                    "docker-doc", "docker-buildx", "podman-docker", "containerd", "runc",
                                    "docker-ce-rootless-extras", "docker-desktop"}
    if any(name.split(":")[0] in conflicts for name, _status, _version in rows):
        return Inspection("refuse", report, rows)
    try:
        for path in ("/var/lib/docker", "/var/lib/containerd", "/etc/docker", "/var/snap/docker",
                     "/run/docker.sock", "/snap/docker"):
            if _target(root, path).exists():
                return Inspection("refuse", report, rows)
    except (OSError, PackageError):
        return Inspection("refuse", report, rows)
    return Inspection("absent" if missing else "refuse", report, rows)
