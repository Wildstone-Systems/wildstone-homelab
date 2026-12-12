#!/usr/bin/env python3
"""Render and validate Compose-first projects beneath platform/ and catalog/.

Usage: python3 tools/architecture/check_compose.py [repo-root]
Exit status: 0 clean, 1 violations found, 2 usage error.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

PROJECT_ROOTS = ("platform", "catalog")
COMPOSE_FILE = "compose.yaml"
UNSUPPORTED_COMPOSE_FILES = ("compose.yml", "docker-compose.yaml", "docker-compose.yml")
FIXTURE_ENV = "compose.fixture.env"
CONTRACT_FILE = "compose.contract.json"
IMMUTABLE_IMAGE = re.compile(r"@sha256:[0-9a-f]{64}$")
SECRET_NAME = re.compile(
    r"(?:^|_)(?:password|passwd|token|secret)(?:_?(?:key|value))?$"
    r"|(?:^|_)(?:api_?key|credentials?|private_key)$"
    r"|^aws_secret_access_key$"
    r"|(?:^|_)secret_key_base$",
    re.IGNORECASE,
)
CREDENTIAL_URL_NAME = re.compile(r"(?:^|_)(?:url|uri|dsn)$", re.IGNORECASE)
UNSET_WARNING = re.compile(r'The "([A-Za-z_][A-Za-z0-9_]*)" variable is not set')
REQUIRED_VARIABLE_ERROR = re.compile(
    r"required variable ([A-Za-z_][A-Za-z0-9_]*) is missing"
)
DSN_PASSWORD = re.compile(
    r"(?:^|\s)password\s*=\s*(?:'[^']+'|\"[^\"]+\"|\S+)",
    re.IGNORECASE,
)


def _load_compose_guard():
    path = Path(__file__).resolve().parents[2] / "platform/arcane/compose_bind_guard.py"
    spec = importlib.util.spec_from_file_location("wildstone_check_compose_guard", path)
    if spec is None or spec.loader is None:
        raise ImportError("cannot load Compose source validator")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


compose_guard = _load_compose_guard()


@dataclass(frozen=True)
class Violation:
    path: str
    reason: str

    def __str__(self) -> str:
        return f"{self.path}: {self.reason}"


def discover_projects(repo: Path) -> list[Path]:
    projects: list[Path] = []
    for root_name in PROJECT_ROOTS:
        root = repo / root_name
        if root.is_dir():
            projects.extend(path.parent for path in root.rglob(COMPOSE_FILE))
    return sorted(projects)


def discover_unsupported_compose_files(repo: Path) -> list[Path]:
    files: list[Path] = []
    for root_name in PROJECT_ROOTS:
        root = repo / root_name
        if root.is_dir():
            for filename in UNSUPPORTED_COMPOSE_FILES:
                files.extend(root.rglob(filename))
    return sorted(files)


def render_project(project: Path) -> tuple[dict | None, str | None]:
    docker = shutil.which("docker")
    if docker is None:
        return None, "cannot run docker compose: docker executable not found"
    docker_config = os.environ.get("DOCKER_CONFIG", str(Path.home() / ".docker"))
    command = [
        docker,
        "--config",
        docker_config,
        "compose",
        "--env-file",
        str(project / FIXTURE_ENV),
        "-f",
        str(project / COMPOSE_FILE),
        "config",
        "--format",
        "json",
    ]
    try:
        result = subprocess.run(command, capture_output=True, text=True, check=False, env={})
    except OSError as error:
        return None, f"cannot run docker compose: {error}"
    if result.returncode:
        detail = (result.stderr or result.stdout).strip().replace("\n", "; ")
        required = sorted(set(REQUIRED_VARIABLE_ERROR.findall(detail)))
        if required:
            return None, f"unresolved variable {', '.join(required)} reported by docker compose config"
        return None, f"docker compose config failed: {detail}"
    unset = sorted(set(UNSET_WARNING.findall(result.stderr.replace('\\"', '"'))))
    if unset:
        return None, f"unresolved variable {', '.join(unset)} reported by docker compose config"
    try:
        rendered = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        return None, f"docker compose config returned invalid JSON: {error}"
    try:
        source = compose_guard._validate_compose_source(
            (project / COMPOSE_FILE).read_bytes()
        )
        rendered = compose_guard.preserve_bind_create_host_path(source, rendered)
    except (OSError, compose_guard.GuardError):
        return None, "Compose source bind policy is invalid"
    return rendered, None


def normalized_model(model: dict) -> str:
    return json.dumps(model, sort_keys=True, separators=(",", ":"))


def url_contains_password(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        return urlsplit(value).password is not None
    except ValueError:
        return False


def contains_plaintext_credential(value: object) -> bool:
    return url_contains_password(value) or (
        isinstance(value, str) and DSN_PASSWORD.search(value) is not None
    )


def validate_model(relative: str, model: dict, contract: dict) -> list[Violation]:
    found: list[Violation] = []
    allowed_ports = {
        (entry["service"], entry["target"], entry["protocol"])
        for entry in contract.get("published_ports", [])
    }
    for service_name, service in sorted(model.get("services", {}).items()):
        image = service.get("image", "")
        if not IMMUTABLE_IMAGE.search(image):
            found.append(
                Violation(
                    relative,
                    f"service {service_name!r} image must use an immutable sha256 digest: {image!r}",
                )
            )
        for key, value in sorted(service.get("environment", {}).items()):
            exempt_file = key.upper().endswith("_FILE")
            if value and SECRET_NAME.search(key) and not exempt_file:
                found.append(
                    Violation(
                        relative,
                        f"service {service_name!r} has plaintext secret-like environment {key}",
                    )
                )
            elif (
                value
                and CREDENTIAL_URL_NAME.search(key)
                and not exempt_file
                and contains_plaintext_credential(value)
            ):
                found.append(
                    Violation(
                        relative,
                        f"service {service_name!r} has plaintext credential-bearing URL environment {key}",
                    )
                )
        for port in service.get("ports", []):
            target = port.get("target")
            protocol = port.get("protocol")
            if (service_name, target, protocol) not in allowed_ports:
                found.append(
                    Violation(
                        relative,
                        f"service {service_name!r} has undeclared published port {target}/{protocol}",
                    )
                )
    services = model.get("services", {})
    for section, read_only in (("persistence", False), ("media", True)):
        for requirement in contract.get(section, []):
            service_name = requirement["service"]
            source = requirement["source"]
            target = requirement["target"]
            service = services.get(service_name)
            volumes = service.get("volumes", []) if isinstance(service, dict) else []
            matches = [
                volume for volume in volumes
                if isinstance(volume, dict) and volume.get("target") == target
            ] if isinstance(volumes, list) else []
            valid = (
                len(matches) == 1
                and matches[0].get("type") == "bind"
                and matches[0].get("source") == source
                and matches[0].get("read_only", False) is read_only
                and matches[0].get("bind") == {"create_host_path": False}
            )
            if not valid:
                found.append(Violation(
                    relative,
                    f"service {service_name!r} contract {section} target {target} requires one exact fail-closed bind from {source} with bind.create_host_path=false",
                ))
    declared_secrets = model.get("secrets", {})
    for secret_name, declaration in sorted(declared_secrets.items()):
        if declaration.get("file") != "/dev/null":
            found.append(
                Violation(
                    relative,
                    f"fixture secret {secret_name} must use /dev/null instead of plaintext fixture data",
                )
            )
    for requirement in contract.get("secrets", []):
        service_name = requirement["service"]
        secret_name = requirement["name"]
        references = services.get(service_name, {}).get("secrets", [])
        referenced = any(reference.get("source") == secret_name for reference in references)
        secret_file = declared_secrets.get(secret_name, {}).get("file")
        if not referenced or not secret_file:
            found.append(
                Violation(
                    relative,
                    f"service {service_name!r} must reference required secret {secret_name} backed by a file",
                )
            )
    return found


def plaintext_fixture_keys(project: Path) -> list[str]:
    fixture = project / FIXTURE_ENV
    if not fixture.is_file():
        return []
    found = []
    for line in fixture.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.lstrip().startswith("#") or "=" not in line:
            continue
        key, value = (part.strip() for part in line.split("=", 1))
        if value and SECRET_NAME.search(key) and not key.upper().endswith("_FILE"):
            found.append(key)
    return sorted(found)


def credential_url_fixture_keys(project: Path) -> list[str]:
    fixture = project / FIXTURE_ENV
    if not fixture.is_file():
        return []
    found = []
    for line in fixture.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.lstrip().startswith("#") or "=" not in line:
            continue
        key, value = (part.strip() for part in line.split("=", 1))
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        exempt_file = key.upper().endswith("_FILE")
        if value and CREDENTIAL_URL_NAME.search(key) and not exempt_file and contains_plaintext_credential(value):
            found.append(key)
    return sorted(found)


def load_contract(path: Path) -> tuple[dict | None, str | None]:
    try:
        contract = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        return None, f"invalid {CONTRACT_FILE}: {error}"
    if not isinstance(contract, dict):
        return None, f"invalid {CONTRACT_FILE}: top level must be an object"
    expected_fields = {
        "persistence": {"service", "source", "target"},
        "secrets": {"service", "name"},
        "media": {"service", "source", "target"},
        "published_ports": {"service", "target", "protocol"},
    }
    for section, fields in expected_fields.items():
        entries = contract.get(section)
        if not isinstance(entries, list):
            return None, f"invalid {CONTRACT_FILE}: {section} must be an array"
        for entry in entries:
            valid = isinstance(entry, dict) and set(entry) == fields
            if valid and section == "published_ports":
                valid = (
                    isinstance(entry["service"], str)
                    and bool(entry["service"])
                    and type(entry["target"]) is int
                    and 1 <= entry["target"] <= 65535
                    and isinstance(entry["protocol"], str)
                    and entry["protocol"] in {"tcp", "udp"}
                )
            elif valid:
                valid = all(isinstance(entry[field], str) and entry[field] for field in fields)
            if not valid:
                return None, f"invalid {CONTRACT_FILE} {section} entry: expected {sorted(fields)}"
    unknown = set(contract) - set(expected_fields)
    if unknown:
        return None, f"invalid {CONTRACT_FILE}: unknown fields {sorted(unknown)}"
    return contract, None


def check_repository(repo: Path) -> list[Violation]:
    found = [
        Violation(
            path.relative_to(repo).as_posix(),
            f"unsupported Compose filename {path.name!r}; use {COMPOSE_FILE}",
        )
        for path in discover_unsupported_compose_files(repo)
    ]
    for project in discover_projects(repo):
        relative = project.relative_to(repo).as_posix()
        contract_path = project / CONTRACT_FILE
        if not contract_path.is_file():
            found.append(Violation(relative, f"missing required {CONTRACT_FILE}"))
            continue
        fixture_path = project / FIXTURE_ENV
        if not fixture_path.is_file():
            found.append(Violation(relative, f"missing required {FIXTURE_ENV}"))
            continue
        contract, contract_error = load_contract(contract_path)
        if contract_error:
            found.append(Violation(relative, contract_error))
            continue
        plaintext = plaintext_fixture_keys(project)
        if plaintext:
            found.extend(
                Violation(relative, f"plaintext secret-like fixture value {name}")
                for name in plaintext
            )
            continue
        credential_urls = credential_url_fixture_keys(project)
        if credential_urls:
            found.extend(
                Violation(relative, f"plaintext credential-bearing fixture value {name}")
                for name in credential_urls
            )
            continue
        model, error = render_project(project)
        if error:
            found.append(Violation(relative, error))
        elif model is not None and contract is not None:
            repeated, repeated_error = render_project(project)
            if repeated_error:
                found.append(Violation(relative, repeated_error))
            elif repeated is None or normalized_model(model) != normalized_model(repeated):
                found.append(Violation(relative, "normalized render is not deterministic"))
            else:
                found.extend(validate_model(relative, model, contract))
    return found


def main(argv: list[str]) -> int:
    if len(argv) > 2:
        print(__doc__.strip().splitlines()[-2], file=sys.stderr)
        return 2
    repo = Path(argv[1] if len(argv) == 2 else Path(__file__).resolve().parents[2])
    violations = check_repository(repo)
    for violation in violations:
        print(violation)
    print(
        f"check_compose: {len(violations)} violation(s); "
        f"projects checked: {len(discover_projects(repo))}",
        file=sys.stderr,
    )
    return 1 if violations else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
