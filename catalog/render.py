"""Deterministic, offline rendering for bundled catalog projects."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import sys
import unicodedata
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Callable, Iterable, Mapping

from catalog.schema import CatalogProject, ValidationError, inventory_project_files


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


_SERVICE_ID = re.compile(r"svc_[0-9a-f]{32}")
_HOST_ID = re.compile(r"host_[0-9a-f]{32}")
_COMPOSE_SERVICE = re.compile(r"[a-z0-9](?:[a-z0-9._-]{0,62}[a-z0-9])?")
_IMMUTABLE_IMAGE = re.compile(r"[^\s@]+@sha256:[0-9a-f]{64}")
_NORMALIZED_TOP_LEVEL_KEYS = frozenset({"name", "services", "networks", "volumes", "secrets", "configs"})
_NORMALIZED_SERVICE_KEYS = frozenset({
    "annotations", "attach", "blkio_config", "build", "cap_add", "cap_drop",
    "cgroup", "cgroup_parent", "command", "configs", "container_name",
    "credential_spec", "depends_on", "deploy", "develop", "device_cgroup_rules",
    "devices", "dns", "dns_opt", "dns_search", "domainname", "entrypoint", "env_file",
    "environment", "expose", "extends", "external_links", "extra_hosts", "group_add",
    "healthcheck", "hostname", "image", "init", "ipc", "isolation", "labels", "links",
    "logging", "mac_address", "mem_swappiness", "memswap_limit", "network_mode", "networks",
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
        for item in self.inventory:
            if item.path == path:
                return item.content
        raise KeyError(path)


SourceLoader = Callable[[Path, CatalogProject], Iterable[RenderedFile]]


def _canonical_root(value: str | Path) -> Path:
    try:
        spelling = os.fspath(value)
    except TypeError as exc:
        raise ValidationError("catalog source root must be a canonical absolute path") from exc
    if not isinstance(spelling, str) or not spelling.startswith("/"):
        raise ValidationError("catalog source root must be a canonical absolute path")
    root = Path(spelling)
    if root.as_posix() != spelling or any(part in {".", ".."} for part in root.parts):
        raise ValidationError("catalog source root must be a canonical absolute path")
    return root


def _canonical_relative_path(value: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or value.startswith("/")
        or value.endswith("/")
        or "//" in value
        or "\\" in value
        or unicodedata.normalize("NFC", value) != value
    ):
        raise ValidationError("unsafe rendered project path")
    path = PurePosixPath(value)
    if any(part in {"", ".", ".."} for part in path.parts):
        raise ValidationError("unsafe rendered project path")
    return path.as_posix()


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


def _validated_inventory(files: Iterable[RenderedFile]) -> tuple[RenderedFile, ...]:
    result: list[RenderedFile] = []
    seen: set[str] = set()
    for item in files:
        if not isinstance(item, RenderedFile) or type(item.executable) is not bool or not isinstance(item.content, bytes):
            raise ValidationError("invalid catalog source inventory")
        path = _canonical_relative_path(item.path)
        folded = path.casefold()
        if folded in seen:
            raise ValidationError("duplicate catalog source path")
        seen.add(folded)
        result.append(RenderedFile(path, item.executable, _lf_bytes(item.content)))
    return tuple(sorted(result, key=lambda item: item.path))


def _digest(inventory: Iterable[RenderedFile]) -> str:
    try:
        return canonical_project_digest((item.path, item.executable, item.content) for item in inventory)
    except Exception as exc:
        raise ValidationError("unsafe rendered project inventory") from exc


def _unique_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValidationError("duplicate normalized Compose key")
        result[key] = value
    return result


def _validate_normalized_compose(content: bytes) -> dict[str, str]:
    try:
        model = json.loads(content, object_pairs_hook=_unique_json_object)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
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
        images[name] = image
    canonical = (json.dumps(model, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")
    if content != canonical:
        raise ValidationError("normalized Compose model must use canonical JSON")
    return images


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


def render_catalog_project(
    entry: CatalogProject,
    bindings: RenderBindings | Mapping[str, str],
    source_root: str | Path,
    *,
    source_loader: SourceLoader = _read_source_inventory,
) -> RenderedProject:
    """Render one reviewed template into a sorted in-memory inventory.

    ``source_loader`` is the only input boundary and is injectable so callers can
    prove rendering from an already-vendored inventory without any network API.
    """

    if not isinstance(entry, CatalogProject):
        raise ValidationError("invalid catalog project entry")
    if isinstance(bindings, Mapping):
        if set(bindings) != {"service_id", "designated_host"}:
            raise ValidationError("unsafe render bindings")
        bindings = RenderBindings(bindings["service_id"], bindings["designated_host"])
    if (
        not isinstance(bindings, RenderBindings)
        or _SERVICE_ID.fullmatch(bindings.service_id) is None
        or _HOST_ID.fullmatch(bindings.designated_host) is None
    ):
        raise ValidationError("unsafe render bindings")
    root = _canonical_root(source_root)
    source = _validated_inventory(source_loader(root, entry))
    metadata_path = entry.metadata_template
    templates = [item for item in source if item.path == metadata_path]
    if len(templates) != 1:
        raise ValidationError("project metadata template is required")
    models = [item for item in source if item.path == "compose.rendered.json"]
    if len(models) != 1:
        raise ValidationError("normalized Compose model is required")
    normalized_images = _validate_normalized_compose(models[0].content)
    compose_files = [item for item in source if item.path == "compose.yaml"]
    if len(compose_files) != 1:
        raise ValidationError("source Compose definition is required")
    source_images = _source_compose_images(compose_files[0].content)
    if source_images != normalized_images:
        raise ValidationError("source Compose images do not match normalized model")

    catalog_digest = _digest(source)
    if catalog_digest != entry.catalog_project_digest:
        raise ValidationError("catalog project digest mismatch")
    source_only = {metadata_path, "compose.rendered.json"}
    definitions = tuple(item for item in source if item.path not in source_only)
    desired_digest = _digest(definitions)
    metadata = RenderedFile(
        metadata_path,
        templates[0].executable,
        _render_metadata(templates[0].content, entry, bindings, catalog_digest, desired_digest),
    )
    inventory = tuple(sorted((*definitions, metadata), key=lambda item: item.path))
    return RenderedProject(inventory, catalog_digest, desired_digest)
