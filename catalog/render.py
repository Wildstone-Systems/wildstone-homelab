"""Deterministic, offline rendering for bundled catalog projects."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import sys
import tempfile
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Callable, Iterable, Mapping

from catalog.schema import (
    MAX_PROJECT_FILE_BYTES,
    MAX_PROJECT_FILES,
    MAX_PROJECT_OBJECTS,
    MAX_PROJECT_TOTAL_BYTES,
    VALIDATION_DEADLINE_SECONDS,
    CatalogProject,
    OperationBudget,
    ProjectInventoryFile,
    ValidationError,
    inventory_project_files,
    load_bounded_json,
    validate_project_relative_path,
)


def _load_canonical_project_digest():
    """Load the inherited implementation despite stdlib ``platform``."""
    ownership_path = Path(__file__).resolve().parents[1] / "platform/arcane/ownership.py"
    spec = importlib.util.spec_from_file_location("wildstone_arcane_ownership", ownership_path)
    if spec is None or spec.loader is None:
        raise ImportError("cannot load inherited canonical project digest")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module.canonical_project_digest


canonical_project_digest = _load_canonical_project_digest()


def _load_compose_bind_guard():
    guard_path = Path(__file__).resolve().parents[1] / "platform/arcane/compose_bind_guard.py"
    spec = importlib.util.spec_from_file_location("wildstone_arcane_compose_bind_guard", guard_path)
    if spec is None or spec.loader is None:
        raise ImportError("cannot load inherited Compose renderer")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


compose_bind_guard = _load_compose_bind_guard()


_SERVICE_ID = re.compile(r"svc_[0-9a-f]{32}")
_HOST_ID = re.compile(r"host_[0-9a-f]{32}")
_COMPOSE_SERVICE = re.compile(r"[a-z0-9](?:[a-z0-9._-]{0,62}[a-z0-9])?")
_IMMUTABLE_IMAGE = re.compile(r"[^\s@]+@sha256:[0-9a-f]{64}")
_NORMALIZED_TOP_LEVEL_KEYS = frozenset({"name", "services", "networks", "volumes", "secrets", "configs"})
_NORMALIZED_SERVICE_KEYS = frozenset({
    "annotations", "attach", "blkio_config", "build", "cap_add", "cap_drop", "cpus",
    "cgroup", "cgroup_parent", "command", "configs", "container_name",
    "credential_spec", "depends_on", "deploy", "develop", "device_cgroup_rules",
    "devices", "dns", "dns_opt", "dns_search", "domainname", "entrypoint", "env_file",
    "environment", "expose", "extends", "external_links", "extra_hosts", "group_add",
    "healthcheck", "hostname", "image", "init", "ipc", "isolation", "labels", "links",
    "logging", "mac_address", "mem_limit", "mem_swappiness", "memswap_limit", "network_mode", "networks",
    "oom_kill_disable", "oom_score_adj", "pid", "pids_limit", "platform", "ports",
    "post_start", "pre_stop", "privileged", "profiles", "pull_policy", "read_only", "restart",
    "runtime", "scale", "secrets", "security_opt", "shm_size", "stdin_open", "stop_grace_period",
    "stop_signal", "storage_opt", "sysctls", "tmpfs", "tty", "ulimits", "use_api_socket",
    "user", "userns_mode", "uts", "volumes", "volumes_from", "working_dir",
})
_TEMPLATE_SENTINELS = {
    "service_id": "$SERVICE_ID",
    "designated_host": "$DESIGNATED_HOST",
    "desired_configuration_sha256": "$DESIRED_CONFIGURATION_SHA256",
}


@dataclass(frozen=True)
class RenderBindings:
    service_id: str
    designated_host: str
    binding_sources: tuple[tuple[str, str], ...] = ()
    timezone: str | None = None


@dataclass(frozen=True)
class RenderedFile:
    path: str
    executable: bool
    content: bytes


@dataclass(frozen=True)
class RenderedProject:
    inventory: tuple[RenderedFile, ...]
    catalog_project_digest: str
    desired_configuration_sha256: str

    def file_bytes(self, path: str) -> bytes:
        if type(self) is not RenderedProject or type(path) is not str:
            raise ValidationError("unsafe rendered project path")
        inventory = object.__getattribute__(self, "inventory")
        if type(inventory) is not tuple:
            raise ValidationError("invalid rendered project")
        for item in inventory:
            if type(item) is not RenderedFile:
                raise ValidationError("invalid rendered project")
            item_path = object.__getattribute__(item, "path")
            content = object.__getattribute__(item, "content")
            if type(item_path) is not str or type(content) is not bytes:
                raise ValidationError("invalid rendered project")
            if item_path == path:
                return content
        raise KeyError(path)


SourceLoader = Callable[[Path, CatalogProject], Iterable[RenderedFile]]


def _exact_inventory_snapshot(files: object, message: str) -> tuple[object, ...]:
    if type(files) is tuple:
        length = tuple.__len__(files)
        if length > MAX_PROJECT_FILES:
            raise ValidationError(message)
        return tuple(tuple.__getitem__(files, index) for index in range(length))
    if type(files) is list:
        length = list.__len__(files)
        if length > MAX_PROJECT_FILES:
            raise ValidationError(message)
        return tuple(list.__getitem__(files, index) for index in range(length))
    raise ValidationError(message)


def reviewed_render_bindings(
    service_id: str,
    designated_host: str,
    source_root: str | Path,
    *,
    operation_budget: OperationBudget | None = None,
) -> RenderBindings:
    """Build complete bindings from one reviewed template's checked-in defaults."""

    root = _canonical_root(source_root)
    files = inventory_project_files(root, operation_budget=operation_budget)
    return reviewed_render_bindings_from_inventory(service_id, designated_host, files)


def reviewed_render_bindings_from_inventory(
    service_id: str,
    designated_host: str,
    files: Iterable[object],
) -> RenderBindings:
    """Build complete bindings from an already retained reviewed inventory."""

    files = _exact_inventory_snapshot(files, "invalid catalog source inventory")
    if any(type(item) not in (RenderedFile, ProjectInventoryFile) for item in files):
        raise ValidationError("invalid catalog source inventory")
    metadata_files = [item for item in files if item.path == "project.metadata.json"]
    fixture_files = [item for item in files if item.path == "compose.fixture.env"]
    if len(metadata_files) != 1:
        raise ValidationError("project metadata template is required")
    document = load_bounded_json(metadata_files[0].content)
    if not isinstance(document, dict):
        raise ValidationError("invalid project metadata template")
    if document.get("schema_version") in {1, 2}:
        return RenderBindings(service_id, designated_host)
    if document.get("schema_version") != 3 or len(fixture_files) != 1:
        raise ValidationError("invalid project metadata template")
    installation = document.get("installation")
    policies = installation.get("bindings") if isinstance(installation, dict) else None
    storage = document.get("persistent_storage")
    mounts = document.get("required_mounts")
    if not isinstance(policies, list) or not isinstance(storage, list) or not isinstance(mounts, list):
        raise ValidationError("invalid project metadata template")
    policy_ids = {item.get("id") for item in policies if isinstance(item, dict)}
    selections = []
    for item in (*storage, *mounts):
        if not isinstance(item, dict) or type(item.get("id")) is not str or type(item.get("source")) is not str:
            raise ValidationError("invalid project metadata template")
        selections.append((item["id"], item["source"]))
    if len(policy_ids) != len(policies) or policy_ids != {item[0] for item in selections}:
        raise ValidationError("invalid project metadata template")
    timezone = None
    for line in fixture_files[0].content.decode("utf-8").splitlines():
        key, separator, value = line.partition("=")
        if key == "TZ" and separator and timezone is None:
            timezone = value
    if timezone is None:
        raise ValidationError("Compose fixture environment is invalid")
    return RenderBindings(service_id, designated_host, tuple(selections), timezone)


def candidate_render_bindings_from_inventory(
    service_id: str,
    designated_host: str,
    files: Iterable[object],
) -> RenderBindings:
    """Derive immutable v3 selections from one retained candidate inventory."""

    retained = _exact_inventory_snapshot(files, "invalid candidate project inventory")
    if (
        not retained
        or len(retained) > MAX_PROJECT_FILES
        or any(type(item) not in (RenderedFile, ProjectInventoryFile) for item in retained)
        or type(service_id) is not str
        or _SERVICE_ID.fullmatch(service_id) is None
        or type(designated_host) is not str
        or _HOST_ID.fullmatch(designated_host) is None
    ):
        raise ValidationError("invalid candidate project inventory")
    paths = [object.__getattribute__(item, "path") for item in retained]
    if (
        any(type(path) is not str for path in paths)
        or len(paths) != len(set(paths))
        or len({path.casefold() for path in paths}) != len(paths)
    ):
        raise ValidationError("invalid candidate project inventory")
    metadata_files = [item for item in retained if object.__getattribute__(item, "path") == "project.metadata.json"]
    model_files = [item for item in retained if object.__getattribute__(item, "path") == "compose.rendered.json"]
    fixture_files = [item for item in retained if object.__getattribute__(item, "path") == "compose.fixture.env"]
    if len(metadata_files) != 1 or len(fixture_files) > 1:
        raise ValidationError("invalid candidate project inventory")
    metadata = load_bounded_json(object.__getattribute__(metadata_files[0], "content"))
    if not isinstance(metadata, dict) or type(metadata.get("schema_version")) is not int:
        raise ValidationError("invalid candidate project metadata")
    if metadata["schema_version"] in {1, 2}:
        return RenderBindings(service_id, designated_host)
    if metadata["schema_version"] != 3:
        raise ValidationError("invalid candidate project metadata")
    if len(model_files) != 1:
        raise ValidationError("invalid candidate project inventory")
    if metadata.get("service_id") != service_id or metadata.get("designated_host") != designated_host:
        raise ValidationError("candidate identity does not match render bindings")

    installation = metadata.get("installation")
    policies = installation.get("bindings") if type(installation) is dict and set(installation) == {"bindings"} else None
    storage = metadata.get("persistent_storage")
    mounts = metadata.get("required_mounts")
    policy_keys = {
        "id", "target", "kind", "read_only", "create_policy", "uid", "gid",
        "mode", "mountpoint_required", "expected_mount_source",
        "allowed_filesystems", "minimum_free_bytes",
    }
    if not isinstance(policies, list) or not isinstance(storage, list) or not isinstance(mounts, list):
        raise ValidationError("invalid candidate installation policy")
    policy_targets: dict[str, str] = {}
    for policy in policies:
        if type(policy) is not dict or set(policy) != policy_keys:
            raise ValidationError("invalid candidate installation policy")
        identifier = policy.get("id")
        target = policy.get("target")
        if (
            type(identifier) is not str
            or re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?", identifier) is None
            or type(target) is not str
            or identifier in policy_targets
            or any(identifier.casefold() == value.casefold() for value in policy_targets)
        ):
            raise ValidationError("invalid candidate installation policy")
        policy_targets[identifier] = target

    try:
        from catalog.installation import _canonical_absolute_path, _timezone
    except Exception as exc:
        raise ValidationError("candidate binding authority is unavailable") from exc
    try:
        canonical_policy_targets = {
            identifier: _canonical_absolute_path(target)
            for identifier, target in policy_targets.items()
        }
    except ValidationError:
        raise ValidationError("invalid candidate installation policy") from None
    if canonical_policy_targets != policy_targets:
        raise ValidationError("invalid candidate installation policy")
    selections: dict[str, str] = {}
    metadata_targets: dict[str, str] = {}
    storage_keys = {"id", "kind", "role", "source", "target", "create_host_path", "continuity"}
    mount_keys = {"id", "source", "target", "read_only", "create_host_path"}
    for item, expected_keys in (
        *((item, storage_keys) for item in storage),
        *((item, mount_keys) for item in mounts),
    ):
        if type(item) is not dict or set(item) != expected_keys:
            raise ValidationError("invalid candidate binding metadata")
        identifier = item.get("id")
        source = item.get("source")
        target = item.get("target")
        if (
            type(identifier) is not str
            or identifier in selections
            or type(source) is not str
            or type(target) is not str
        ):
            raise ValidationError("invalid candidate binding metadata")
        try:
            selections[identifier] = _canonical_absolute_path(source)
            metadata_targets[identifier] = _canonical_absolute_path(target)
        except ValidationError:
            raise ValidationError("invalid candidate binding metadata") from None
    if set(selections) != set(policy_targets) or metadata_targets != policy_targets:
        raise ValidationError("candidate binding policy coverage is incomplete")
    folded_sources = [source.casefold() for source in selections.values()]
    if (
        len(folded_sources) != len(set(folded_sources))
        or any(
            left.startswith(right + "/") or right.startswith(left + "/")
            for index, left in enumerate(folded_sources)
            for right in folded_sources[index + 1:]
        )
    ):
        raise ValidationError("candidate binding paths overlap")

    model = load_bounded_json(object.__getattribute__(model_files[0], "content"))
    services = model.get("services") if isinstance(model, dict) else None
    if not isinstance(services, dict) or not services:
        raise ValidationError("invalid candidate normalized Compose model")
    by_target: dict[str, str] = {}
    model_timezones: list[str] = []
    for service in services.values():
        if not isinstance(service, dict):
            raise ValidationError("invalid candidate normalized Compose model")
        volumes = service.get("volumes", [])
        if not isinstance(volumes, list):
            raise ValidationError("invalid candidate normalized Compose model")
        for volume in volumes:
            if not isinstance(volume, dict) or volume.get("type") != "bind":
                continue
            if set(volume) - {"type", "source", "target", "read_only", "bind"}:
                raise ValidationError("invalid candidate normalized Compose model")
            source = volume.get("source")
            target = volume.get("target")
            if type(source) is not str or type(target) is not str or target in by_target:
                raise ValidationError("invalid candidate normalized Compose model")
            try:
                by_target[_canonical_absolute_path(target)] = _canonical_absolute_path(source)
            except ValidationError:
                raise ValidationError("invalid candidate normalized Compose model") from None
        environment = service.get("environment")
        if isinstance(environment, dict) and "TZ" in environment:
            if type(environment["TZ"]) is not str:
                raise ValidationError("invalid candidate reviewed timezone")
            model_timezones.append(environment["TZ"])
    expected_by_target = {
        policy_targets[identifier]: source for identifier, source in selections.items()
    }
    if by_target != expected_by_target or len(model_timezones) != 1:
        raise ValidationError("candidate metadata and normalized model disagree")
    timezone = model_timezones[0]
    try:
        if _timezone(timezone) != timezone:
            raise ValidationError("invalid candidate reviewed timezone")
    except Exception:
        raise ValidationError("invalid candidate reviewed timezone") from None

    if fixture_files:
        fixture = compose_fixture_environment_from_inventory(fixture_files)
        if fixture.get("TZ") != timezone:
            raise ValidationError("candidate fixture and normalized model disagree")
        fixture_values = list(fixture.values())
        if any(fixture_values.count(source) != 1 for source in selections.values()):
            raise ValidationError("candidate fixture and binding metadata disagree")
    return RenderBindings(
        service_id, designated_host, tuple(sorted(selections.items())), timezone,
    )


def compose_fixture_environment_from_inventory(
    files: Iterable[object],
) -> dict[str, str]:
    """Parse one retained Compose fixture environment into exact built-ins."""

    retained = _exact_inventory_snapshot(files, "Compose fixture environment is invalid")
    if (
        len(retained) != 1
        or type(retained[0]) not in (RenderedFile, ProjectInventoryFile)
        or object.__getattribute__(retained[0], "path") != "compose.fixture.env"
    ):
        raise ValidationError("Compose fixture environment is invalid")
    content = object.__getattribute__(retained[0], "content")
    if type(content) is not bytes or len(content) > MAX_PROJECT_FILE_BYTES:
        raise ValidationError("Compose fixture environment is invalid")
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValidationError("Compose fixture environment is invalid") from exc
    runtime_keys = {
        "PATH", "HOME", "DOCKER_CONFIG", "DOCKER_HOST", "DOCKER_CONTEXT",
        "XDG_RUNTIME_DIR", "SSL_CERT_FILE", "SSL_CERT_DIR",
    }
    environment = compose_bind_guard._compose_environment()
    environment.setdefault("PATH", os.defpath)
    for line in text.splitlines():
        key, separator, value = line.partition("=")
        if (
            not separator
            or re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key) is None
            or key in runtime_keys
            or key in environment
            or "\x00" in value
        ):
            raise ValidationError("Compose fixture environment is invalid")
        environment[key] = value
    return environment


def require_reviewed_installation_policy(
    candidate_files: object,
    reviewed_files: object,
) -> None:
    """Require candidate v3 policy bytes to retain reviewed catalog authority."""

    candidate = _exact_inventory_snapshot(
        candidate_files, "invalid candidate project inventory",
    )
    reviewed = _exact_inventory_snapshot(
        reviewed_files, "invalid reviewed project inventory",
    )
    if any(type(item) not in (RenderedFile, ProjectInventoryFile) for item in candidate):
        raise ValidationError("invalid candidate project inventory")
    if any(type(item) not in (RenderedFile, ProjectInventoryFile) for item in reviewed):
        raise ValidationError("invalid reviewed project inventory")

    def metadata_document(
        inventory: tuple[object, ...], message: str,
    ) -> dict[str, object]:
        items = [
            item for item in inventory
            if object.__getattribute__(item, "path") == "project.metadata.json"
        ]
        if len(items) != 1:
            raise ValidationError(message)
        document = load_bounded_json(object.__getattribute__(items[0], "content"))
        if type(document) is not dict:
            raise ValidationError(message)
        return document

    candidate_metadata = metadata_document(
        candidate, "invalid candidate project metadata",
    )
    if candidate_metadata.get("schema_version") in {1, 2}:
        return
    reviewed_metadata = metadata_document(
        reviewed, "invalid reviewed project metadata",
    )
    if (
        candidate_metadata.get("schema_version") != 3
        or reviewed_metadata.get("schema_version") != 3
        or candidate_metadata.get("installation")
        != reviewed_metadata.get("installation")
    ):
        raise ValidationError("candidate installation policy differs from reviewed catalog")


def _canonical_root(value: str | Path) -> Path:
    if type(value) not in (str, type(Path())):
        raise ValidationError("catalog source root must be a canonical absolute path")
    try:
        spelling = os.fspath(value)
    except TypeError as exc:
        raise ValidationError("catalog source root must be a canonical absolute path") from exc
    if not isinstance(spelling, str) or not spelling.startswith("/"):
        raise ValidationError("catalog source root must be a canonical absolute path")
    root = Path(spelling)
    if (
        root.as_posix() != spelling
        or unicodedata.normalize("NFC", spelling) != spelling
        or any(part in {".", ".."} for part in root.parts)
        or any(ord(character) < 32 or ord(character) == 127 for character in spelling)
    ):
        raise ValidationError("catalog source root must be a canonical absolute path")
    return root


def _canonical_relative_path(value: str) -> str:
    try:
        return validate_project_relative_path(value)
    except ValidationError as exc:
        raise ValidationError("unsafe rendered project path")


def _lf_bytes(content: bytes) -> bytes:
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValidationError("catalog definitions must be UTF-8 text") from exc
    if "\0" in text:
        raise ValidationError("catalog definitions must be UTF-8 text")
    return text.replace("\r\n", "\n").replace("\r", "\n").encode("utf-8")


def _read_source_inventory(source_root: Path, _entry: CatalogProject) -> tuple[RenderedFile, ...]:
    return tuple(
        RenderedFile(item.path, item.executable, item.content)
        for item in inventory_project_files(source_root)
    )


def _validated_inventory(
    files: Iterable[RenderedFile], operation_budget: OperationBudget | None = None,
) -> tuple[RenderedFile, ...]:
    result: list[RenderedFile] = []
    seen: set[str] = set()
    directories: set[tuple[str, ...]] = set()
    total_bytes = 0
    deadline = time.monotonic() + VALIDATION_DEADLINE_SECONDS
    try:
        for item in files:
            if operation_budget is not None:
                operation_budget.charge_validation_object()
            elif time.monotonic() > deadline:
                raise ValidationError("catalog source inventory exceeded work budget")
            if len(result) >= MAX_PROJECT_FILES:
                raise ValidationError("catalog source inventory exceeds v1 bounds")
            if type(item) is not RenderedFile:
                raise ValidationError("invalid catalog source inventory")
            item_path = object.__getattribute__(item, "path")
            executable = object.__getattribute__(item, "executable")
            content = object.__getattribute__(item, "content")
            if type(item_path) is not str or type(executable) is not bool or type(content) is not bytes:
                raise ValidationError("invalid catalog source inventory")
            path = _canonical_relative_path(item_path)
            parts = PurePosixPath(path).parts
            directories.update(parts[:depth] for depth in range(1, len(parts)))
            if len(result) + 1 + len(directories) > MAX_PROJECT_OBJECTS:
                raise ValidationError("catalog source inventory exceeds v1 bounds")
            folded = path.casefold()
            if folded in seen:
                raise ValidationError("duplicate catalog source path")
            if len(content) > MAX_PROJECT_FILE_BYTES:
                raise ValidationError("catalog source inventory exceeds v1 bounds")
            total_bytes += len(content)
            if total_bytes > MAX_PROJECT_TOTAL_BYTES:
                raise ValidationError("catalog source inventory exceeds v1 bounds")
            seen.add(folded)
            result.append(RenderedFile(path, executable, _lf_bytes(content)))
    except ValidationError:
        raise
    except Exception as exc:
        raise ValidationError("invalid catalog source inventory") from exc
    return tuple(sorted(result, key=lambda item: item.path))


def _write_private_file(root: Path, item: RenderedFile) -> None:
    destination = root.joinpath(*PurePosixPath(item.path).parts)
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor = os.open(
        destination,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
        0o700 if item.executable else 0o600,
    )
    try:
        with os.fdopen(descriptor, "wb", closefd=True) as stream:
            stream.write(item.content)
            stream.flush()
        descriptor = -1
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def _materialize_validate_and_render(
    source: tuple[RenderedFile, ...], project_name: str,
    private_root: Path | None = None, private_root_fd: int | None = None,
    operation_budget: OperationBudget | None = None,
    runtime_transport: object = None,
) -> tuple[tuple[RenderedFile, ...], bytes]:
    if not isinstance(project_name, str) or _COMPOSE_SERVICE.fullmatch(project_name) is None:
        raise ValidationError("unsafe Compose project name")
    try:
        with tempfile.TemporaryDirectory(
            prefix="wildstone-catalog-render-", dir=private_root,
        ) as temporary:
            private = Path(temporary)
            private.chmod(0o700)
            project = private / project_name
            project.mkdir(mode=0o700)
            for item in source:
                _write_private_file(project, item)
            retained = tuple(
                RenderedFile(item.path, item.executable, item.content)
                for item in inventory_project_files(
                    project, operation_budget=operation_budget,
                )
            )
            if retained != source:
                raise ValidationError("catalog source changed during validation")
            fixture = next(
                (item for item in retained if item.path == "compose.fixture.env"),
                None,
            )
            if fixture is None:
                raise ValidationError("Compose fixture environment is required")
            try:
                fixture_text = fixture.content.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ValidationError("Compose fixture environment is invalid") from exc
            fixture_environment: dict[str, str] = {"PATH": os.defpath}
            for line in fixture_text.splitlines():
                if not line or "=" not in line:
                    raise ValidationError("Compose fixture environment is invalid")
                key, value = line.split("=", 1)
                if (
                    re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key) is None
                    or key in fixture_environment or "\x00" in value
                ):
                    raise ValidationError("Compose fixture environment is invalid")
                fixture_environment[key] = value
            try:
                model = compose_bind_guard.render(
                    project / "compose.yaml",
                    project,
                    project,
                    raw_paths=False,
                    environment=fixture_environment,
                    directory_fds=() if private_root_fd is None else (private_root_fd,),
                    operation_budget=operation_budget,
                    **({"read_transport": runtime_transport} if runtime_transport is not None else {}),
                )
            except compose_bind_guard.GuardError as exc:
                raise ValidationError("bounded local Compose render failed") from exc
            canonical = (
                json.dumps(model, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
                + "\n"
            ).encode("utf-8")
            if runtime_transport is not None:
                final_inventory = tuple(
                    RenderedFile(item.path, item.executable, item.content)
                    for item in inventory_project_files(project, operation_budget=operation_budget)
                )
                if final_inventory != retained:
                    raise ValidationError("catalog source changed during validation")
            return retained, canonical
    except ValidationError:
        raise
    except (MemoryError, OSError, StopIteration) as exc:
        raise ValidationError("bounded local Compose render failed") from exc


def _digest(inventory: Iterable[RenderedFile]) -> str:
    try:
        return canonical_project_digest((item.path, item.executable, item.content) for item in inventory)
    except Exception as exc:
        raise ValidationError("unsafe rendered project inventory") from exc


def _validate_normalized_compose_inner(content: bytes) -> dict[str, str]:
    try:
        model = load_bounded_json(content)
    except ValidationError as exc:
        raise ValidationError("invalid normalized Compose model") from exc
    if (
        not isinstance(model, dict)
        or set(model) - _NORMALIZED_TOP_LEVEL_KEYS
        or not isinstance(model.get("services"), dict)
        or not model["services"]
    ):
        raise ValidationError("invalid normalized Compose model shape")
    services = model["services"]
    images: dict[str, str] = {}
    for name, service in services.items():
        if (
            not isinstance(name, str)
            or _COMPOSE_SERVICE.fullmatch(name) is None
            or not isinstance(service, dict)
            or set(service) - _NORMALIZED_SERVICE_KEYS
        ):
            raise ValidationError("invalid normalized Compose service shape")
        image = service.get("image")
        if not isinstance(image, str) or _IMMUTABLE_IMAGE.fullmatch(image) is None:
            raise ValidationError("Compose image must use an immutable sha256 digest")
        if service.get("privileged") is True:
            raise ValidationError("privileged Compose services are forbidden")
        if (
            ("mem_limit" in service and service["mem_limit"] != "1073741824")
            or ("cpus" in service and (type(service["cpus"]) is not int or service["cpus"] != 1))
        ):
            raise ValidationError("invalid normalized Compose resource limits")
        volumes = service.get("volumes", [])
        if not isinstance(volumes, list):
            raise ValidationError("invalid normalized Compose service shape")
        for volume in volumes:
            if (
                isinstance(volume, dict)
                and volume.get("type") == "bind"
                and volume.get("bind") != {"create_host_path": False}
            ):
                raise ValidationError(
                    "catalog bind must use exact source and target, long bind syntax, "
                    "and bind.create_host_path false"
                )
        images[name] = image
    canonical = (json.dumps(model, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")
    if content != canonical:
        raise ValidationError("normalized Compose model must use canonical JSON")
    return images


def _validate_normalized_compose(content: bytes) -> dict[str, str]:
    try:
        return _validate_normalized_compose_inner(content)
    except ValidationError:
        raise
    except (MemoryError, RecursionError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValidationError("invalid normalized Compose model") from exc


def _strip_source_yaml_comment(line: str) -> str:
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
            return line[:index]
        index += 1
    if quote is not None:
        raise ValidationError("ambiguous source Compose image syntax")
    return line


def _source_compose_images(content: bytes) -> dict[str, str]:
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValidationError("invalid source Compose") from exc
    services_found = False
    in_services = False
    current_service: str | None = None
    images: dict[str, str | None] = {}
    for raw_line in text.splitlines():
        if "\t" in raw_line:
            raise ValidationError("ambiguous source Compose image syntax")
        line = _strip_source_yaml_comment(raw_line).rstrip()
        if not line.strip():
            continue
        indentation = len(line) - len(line.lstrip(" "))
        stripped = line.strip()
        if indentation == 0:
            if stripped == "services:":
                if services_found:
                    raise ValidationError("ambiguous source Compose services")
                services_found = True
                in_services = True
                current_service = None
            elif in_services:
                in_services = False
                current_service = None
            continue
        if not in_services:
            continue
        if indentation == 2:
            if not stripped.endswith(":") or stripped.count(":") != 1:
                raise ValidationError("ambiguous source Compose service syntax")
            service = stripped[:-1]
            if _COMPOSE_SERVICE.fullmatch(service) is None or service in images:
                raise ValidationError("ambiguous source Compose service syntax")
            images[service] = None
            current_service = service
            continue
        if indentation == 4 and current_service is not None and stripped.startswith("image"):
            key, separator, value = stripped.partition(":")
            if key != "image" or not separator or images[current_service] is not None:
                raise ValidationError("ambiguous source Compose image syntax")
            value = value.strip()
            if len(value) >= 2 and value[0] in "'\"" and value[-1] == value[0]:
                value = value[1:-1]
            elif value.startswith(("'", '"')) or value.endswith(("'", '"')):
                raise ValidationError("ambiguous source Compose image syntax")
            if _IMMUTABLE_IMAGE.fullmatch(value) is None:
                raise ValidationError("source Compose image must use an immutable sha256 digest")
            images[current_service] = value
    if not services_found or not images or any(image is None for image in images.values()):
        raise ValidationError("every source Compose service must declare one image")
    return {service: image for service, image in images.items() if image is not None}


def _render_metadata(
    template: bytes,
    entry: CatalogProject,
    bindings: RenderBindings,
    catalog_digest: str,
    desired_digest: str,
) -> bytes:
    try:
        document = json.loads(template.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValidationError("invalid project metadata template") from exc
    if not isinstance(document, dict):
        raise ValidationError("invalid project metadata template")
    catalog = document.get("catalog")
    evidence = document.get("evidence")
    if (
        document.get("service_id") != _TEMPLATE_SENTINELS["service_id"]
        or document.get("designated_host") != _TEMPLATE_SENTINELS["designated_host"]
        or document.get("desired_configuration_sha256") != _TEMPLATE_SENTINELS["desired_configuration_sha256"]
        or not isinstance(catalog, dict)
        or catalog.get("digest") != "$CATALOG_PROJECT_DIGEST"
        or catalog.get("id") != entry.catalog_project_id
        or catalog.get("version") != entry.catalog_project_version
        or not isinstance(evidence, dict)
        or evidence.get("service_id") != _TEMPLATE_SENTINELS["service_id"]
    ):
        raise ValidationError("unsafe project metadata substitution")
    document["service_id"] = bindings.service_id
    document["designated_host"] = bindings.designated_host
    document["desired_configuration_sha256"] = desired_digest
    catalog["digest"] = catalog_digest
    evidence["service_id"] = bindings.service_id
    return (json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")


def _validated_binding_values(
    bindings: RenderBindings, metadata_template: bytes,
) -> tuple[RenderBindings, int]:
    try:
        document = load_bounded_json(metadata_template)
    except ValidationError as exc:
        raise ValidationError("invalid project metadata template") from exc
    if not isinstance(document, dict) or type(document.get("schema_version")) is not int:
        raise ValidationError("invalid project metadata template")
    schema_version = document["schema_version"]
    service_id = object.__getattribute__(bindings, "service_id")
    designated_host = object.__getattribute__(bindings, "designated_host")
    selections = object.__getattribute__(bindings, "binding_sources")
    timezone = object.__getattribute__(bindings, "timezone")
    if (
        type(service_id) is not str
        or type(designated_host) is not str
        or _SERVICE_ID.fullmatch(service_id) is None
        or _HOST_ID.fullmatch(designated_host) is None
        or type(selections) is not tuple
    ):
        raise ValidationError("unsafe render bindings")
    if schema_version in {1, 2}:
        if selections or timezone is not None:
            raise ValidationError("unsafe render bindings")
        return RenderBindings(service_id, designated_host), schema_version
    if schema_version != 3 or type(timezone) is not str:
        raise ValidationError("unsafe render bindings")
    try:
        from catalog.installation import _canonical_absolute_path, _timezone

        if _timezone(timezone) != timezone:
            raise ValidationError("unsafe render bindings")
    except Exception:
        raise ValidationError("unsafe render bindings") from None
    normalized: list[tuple[str, str]] = []
    for selection in selections:
        if type(selection) is not tuple or len(selection) != 2:
            raise ValidationError("unsafe render bindings")
        identifier, path = selection
        if (
            type(identifier) is not str
            or re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?", identifier) is None
            or type(path) is not str
        ):
            raise ValidationError("unsafe render bindings")
        try:
            canonical = _canonical_absolute_path(path)
        except ValidationError:
            raise ValidationError("unsafe render bindings") from None
        if canonical != path:
            raise ValidationError("unsafe render bindings")
        normalized.append((identifier, path))
    ids = [item[0] for item in normalized]
    paths = [item[1] for item in normalized]
    folded = [path.casefold() for path in paths]
    if (
        len(ids) != len(set(ids))
        or len({value.casefold() for value in ids}) != len(ids)
        or len(folded) != len(set(folded))
        or any(
            left.startswith(right + "/") or right.startswith(left + "/")
            for index, left in enumerate(folded)
            for right in folded[index + 1:]
        )
    ):
        raise ValidationError("unsafe render bindings")
    installation = document.get("installation")
    policies = installation.get("bindings") if isinstance(installation, dict) else None
    if not isinstance(policies, list):
        raise ValidationError("invalid project metadata template")
    policy_ids = [item.get("id") for item in policies if isinstance(item, dict)]
    if len(policy_ids) != len(policies) or set(ids) != set(policy_ids):
        raise ValidationError("unsafe render bindings")
    return (
        RenderBindings(service_id, designated_host, tuple(sorted(normalized)), timezone),
        schema_version,
    )


def _render_binding_definitions(
    source: tuple[RenderedFile, ...], metadata_path: str, bindings: RenderBindings,
) -> tuple[RenderedFile, ...]:
    template = next(item for item in source if item.path == metadata_path)
    document = load_bounded_json(template.content)
    if not isinstance(document, dict) or document.get("schema_version") != 3:
        return source
    selected = dict(bindings.binding_sources)
    storage = document.get("persistent_storage")
    mounts = document.get("required_mounts")
    if not isinstance(storage, list) or not isinstance(mounts, list):
        raise ValidationError("invalid project metadata template")
    old_sources: dict[str, str] = {}
    target_sources: dict[str, str] = {}
    for item in (*storage, *mounts):
        if not isinstance(item, dict) or set(("id", "source", "target")) - set(item):
            raise ValidationError("invalid project metadata template")
        identifier = item["id"]
        if identifier not in selected or not isinstance(item["source"], str):
            raise ValidationError("unsafe render bindings")
        old_sources[item["source"]] = selected[identifier]
        target_sources[item["target"]] = selected[identifier]
        item["source"] = selected[identifier]

    result: list[RenderedFile] = []
    fixture_seen: set[str] = set()
    for item in source:
        content = item.content
        if item.path == metadata_path:
            content = (json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n").encode()
        elif item.path == "compose.fixture.env":
            lines = []
            timezone_seen = False
            for line in content.decode("utf-8").splitlines():
                key, separator, value = line.partition("=")
                if not separator:
                    raise ValidationError("Compose fixture environment is invalid")
                if value in old_sources:
                    fixture_seen.add(value)
                    value = old_sources[value]
                if key == "TZ":
                    timezone_seen = True
                    value = bindings.timezone
                lines.append(f"{key}={value}")
            if fixture_seen != set(old_sources) or not timezone_seen:
                raise ValidationError("Compose fixture environment is invalid")
            content = ("\n".join(lines) + "\n").encode()
        elif item.path == "compose.rendered.json":
            model = load_bounded_json(content)
            if not isinstance(model, dict) or not isinstance(model.get("services"), dict):
                raise ValidationError("invalid normalized Compose model")
            observed_targets: set[str] = set()
            timezone_seen = False
            for service in model["services"].values():
                if not isinstance(service, dict):
                    raise ValidationError("invalid normalized Compose model")
                for volume in service.get("volumes", []):
                    if isinstance(volume, dict) and volume.get("target") in target_sources:
                        observed_targets.add(volume["target"])
                        volume["source"] = target_sources[volume["target"]]
                environment = service.get("environment")
                if isinstance(environment, dict) and "TZ" in environment:
                    environment["TZ"] = bindings.timezone
                    timezone_seen = True
            if observed_targets != set(target_sources) or not timezone_seen:
                raise ValidationError("complete Compose model does not match reviewed artifact")
            content = (json.dumps(model, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n").encode()
        result.append(RenderedFile(item.path, item.executable, content))
    return tuple(result)


def render_catalog_project(
    entry: CatalogProject,
    bindings: RenderBindings | Mapping[str, str],
    source_root: str | Path,
    *,
    source_loader: SourceLoader = _read_source_inventory,
    private_root: str | Path | None = None,
    private_root_fd: int | None = None,
    operation_budget: OperationBudget | None = None,
    runtime_transport: object = None,
) -> RenderedProject:
    """Render one reviewed template into a sorted in-memory inventory.

    ``source_loader`` is the only input boundary and is injectable so callers can
    prove rendering from an already-vendored inventory without any network API.
    """

    if runtime_transport is not None:
        from catalog.runtime_transport import RuntimeTransport
        if type(runtime_transport) is not RuntimeTransport or operation_budget is not None:
            raise ValidationError("invalid catalog runtime transport")
        runtime_transport._active()
        # Inventory, validation and every nested subprocess share its privately
        # issued cumulative budget, never a caller-owned mutable budget.
        operation_budget = runtime_transport._budget
    if type(entry) is not CatalogProject:
        raise ValidationError("invalid catalog project entry")
    entry_values = tuple(object.__getattribute__(entry, name) for name in (
        "catalog_project_id", "catalog_project_version", "catalog_project_digest",
        "template_root", "metadata_template",
    ))
    if any(type(value) is not str for value in entry_values):
        raise ValidationError("invalid catalog project entry")
    entry = CatalogProject(*entry_values)
    if (
        re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?", entry.catalog_project_id) is None
        or re.fullmatch(r"[1-9][0-9]{0,9}", entry.catalog_project_version) is None
        or re.fullmatch(r"[0-9a-f]{64}", entry.catalog_project_digest) is None
        or _canonical_relative_path(entry.template_root) != f"projects/{entry.catalog_project_id}"
        or _canonical_relative_path(entry.metadata_template) != "project.metadata.json"
    ):
        raise ValidationError("invalid catalog project entry")
    if type(bindings) is dict:
        if set(bindings) != {"service_id", "designated_host"}:
            raise ValidationError("unsafe render bindings")
        bindings = RenderBindings(bindings["service_id"], bindings["designated_host"])
    if type(bindings) is not RenderBindings:
        raise ValidationError("unsafe render bindings")
    if operation_budget is not None and type(operation_budget) is not OperationBudget:
        raise ValidationError("invalid catalog render budget")
    if private_root_fd is not None and type(private_root_fd) is not int:
        raise ValidationError("invalid catalog private root descriptor")
    root = _canonical_root(source_root)
    private = None if private_root is None else _canonical_root(private_root)
    if runtime_transport is not None and private is None:
        private = Path(runtime_transport._private)
    try:
        if operation_budget is not None:
            operation_budget.check()
        loaded = (
            tuple(
                RenderedFile(item.path, item.executable, item.content)
                for item in inventory_project_files(
                    root, operation_budget=operation_budget,
                )
            )
            if source_loader is _read_source_inventory
            else source_loader(root, entry)
        )
    except ValidationError:
        raise
    except Exception as exc:
        raise ValidationError("invalid catalog source inventory") from exc
    if type(loaded) not in (tuple, list):
        raise ValidationError("invalid catalog source inventory")
    source = _validated_inventory(loaded, operation_budget)
    catalog_digest = _digest(source)
    if catalog_digest != entry.catalog_project_digest:
        raise ValidationError("catalog project digest mismatch")
    metadata_path = entry.metadata_template
    templates = [item for item in source if item.path == metadata_path]
    if len(templates) != 1:
        raise ValidationError("project metadata template is required")
    bindings, _schema_version = _validated_binding_values(bindings, templates[0].content)
    source = _render_binding_definitions(source, metadata_path, bindings)
    source, actual_model = _materialize_validate_and_render(
        source, entry.catalog_project_id, private, private_root_fd,
        operation_budget, runtime_transport,
    )
    templates = [item for item in source if item.path == metadata_path]
    models = [item for item in source if item.path == "compose.rendered.json"]
    if len(models) != 1:
        raise ValidationError("normalized Compose model is required")
    normalized_images = _validate_normalized_compose(models[0].content)
    _validate_normalized_compose(actual_model)
    if actual_model != models[0].content:
        raise ValidationError("complete Compose model does not match reviewed artifact")
    compose_files = [item for item in source if item.path == "compose.yaml"]
    if len(compose_files) != 1:
        raise ValidationError("source Compose definition is required")
    source_images = _source_compose_images(compose_files[0].content)
    if source_images != normalized_images:
        raise ValidationError("source Compose images do not match normalized model")

    definitions = tuple(item for item in source if item.path != metadata_path)
    desired_digest = _digest(definitions)
    metadata = RenderedFile(
        metadata_path,
        templates[0].executable,
        _render_metadata(templates[0].content, entry, bindings, catalog_digest, desired_digest),
    )
    published = tuple(sorted((*definitions, metadata), key=lambda item: item.path))
    if operation_budget is not None:
        operation_budget.check()
    return RenderedProject(published, catalog_digest, desired_digest)
