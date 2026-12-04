"""Strict, dependency-free parsers for versioned catalog contracts."""

from __future__ import annotations

import json
import os
import re
import stat
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping


_ID = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?")
_VERSION = re.compile(r"[1-9][0-9]{0,9}")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_SERVICE_ID = re.compile(r"svc_[0-9a-f]{32}")
_HOST_ID = re.compile(r"host_[0-9a-f]{32}")
_GIT_OBJECT = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_DNS = re.compile(r"(?=.{1,253}\Z)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)*[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


class ValidationError(ValueError):
    """Raised when catalog input is unsafe, ambiguous, or unsupported."""


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValidationError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _load(raw: str | bytes) -> Any:
    if not isinstance(raw, (str, bytes)):
        raise ValidationError("JSON input must be text or bytes")
    try:
        return json.loads(raw, object_pairs_hook=_reject_duplicate_keys)
    except ValidationError:
        raise
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValidationError("invalid JSON") from exc


def _object(value: Any, keys: set[str], path: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValidationError(f"{path} must be an object")
    missing = keys - value.keys()
    unknown = value.keys() - keys
    if missing:
        raise ValidationError(f"{path} missing fields: {sorted(missing)}")
    if unknown:
        raise ValidationError(f"{path} unknown fields: {sorted(unknown)}")
    return value


def _array(value: Any, path: str) -> list[Any]:
    if not isinstance(value, list):
        raise ValidationError(f"{path} must be an array")
    return value


def _string(value: Any, pattern: re.Pattern[str] | None, path: str) -> str:
    if not isinstance(value, str) or not value or (pattern is not None and pattern.fullmatch(value) is None):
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


def _safe_relative_path(value: Any, path: str) -> str:
    value = _string(value, None, path)
    if (
        unicodedata.normalize("NFC", value) != value
        or "\\" in value
        or value.startswith("/")
        or "//" in value
        or any(ord(character) < 32 or ord(character) == 127 for character in value)
    ):
        raise ValidationError(f"unsafe {path}")
    parts = value.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise ValidationError(f"unsafe {path}")
    return value


def _safe_absolute_path(value: Any, path: str) -> str:
    value = _string(value, None, path)
    if (
        not value.startswith("/")
        or value == "/"
        or "//" in value
        or "\\" in value
        or unicodedata.normalize("NFC", value) != value
        or any(ord(character) < 32 or ord(character) == 127 for character in value)
        or any(part in {"", ".", ".."} for part in value.split("/")[1:])
    ):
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

    reference = re.compile(r"(?:\$[A-Za-z_][A-Za-z0-9_]*|\$\{[A-Za-z_][A-Za-z0-9_]*\})")
    credential_url = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s/:@]+:[^\s/@]+@")
    credential_dsn = re.compile(r"(?:^|[;\s])(?:password|passwd|pwd)\s*=\s*[^;\s]+", re.IGNORECASE)
    for name, value in entries:
        if not isinstance(name, str) or not name:
            raise ValidationError("invalid rendered environment")
        if value is not None and not isinstance(value, (str, int, float, bool)):
            raise ValidationError("invalid rendered environment")
        text = "" if value is None else str(value)
        is_reference = reference.fullmatch(text) is not None
        has_credential_value = credential_url.search(text) is not None or credential_dsn.search(text) is not None
        if text and not is_reference and _is_credential_file_environment_name(name):
            if has_credential_value or not _valid_secret_file_reference(text):
                raise ValidationError("invalid rendered secret file reference")
            continue
        if text and not is_reference and (
            _is_credential_environment_name(name)
            or has_credential_value
        ):
            raise ValidationError("rendered environment contains projected plaintext")


def _open_real_directory(path: Path) -> None:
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
    finally:
        os.close(descriptor)


def _validate_project_tree(root: Path) -> None:
    _open_real_directory(root)
    if not root.is_dir():
        raise ValidationError("project root must be a directory")
    seen: set[str] = set()
    forbidden_components = {".git", ".env", "data", "database", "databases", "log", "logs", "runtime", "socket", "sockets", "volume", "volumes", "backup", "backups"}
    for directory, directories, files in os.walk(root, followlinks=False):
        current = Path(directory)
        for name in [*directories, *files]:
            path = current / name
            relative = path.relative_to(root).as_posix()
            _safe_relative_path(relative, "project file path")
            folded = relative.casefold()
            if folded in seen:
                raise ValidationError("case-colliding project paths")
            seen.add(folded)
            parts = {part.casefold() for part in Path(relative).parts}
            basename = path.name.casefold()
            if parts & forbidden_components or basename.startswith(".env.") or basename.endswith((".db", ".sqlite", ".sqlite3", ".log", ".sock")):
                raise ValidationError("runtime or data path is forbidden")
            if re.search(r"(?:^|[-_.])(key|token|password)(?:[-_.]|$)", basename):
                raise ValidationError("secret-shaped file name is forbidden")
            try:
                mode = path.lstat().st_mode
            except OSError as exc:
                raise ValidationError("unreadable project object") from exc
            if stat.S_ISLNK(mode) or (not stat.S_ISDIR(mode) and not stat.S_ISREG(mode)):
                raise ValidationError("non-regular project object")
            if stat.S_ISREG(mode):
                try:
                    content = path.read_bytes()
                except OSError as exc:
                    raise ValidationError("unreadable project file") from exc
                if b"-----BEGIN " in content or re.search(rb"(?i)(?:password|token|secret|api[_-]?key)\s*[:=]\s*[^$\s]", content):
                    raise ValidationError("projected plaintext is forbidden")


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
    def from_json(cls, raw: str | bytes, source_root: str | Path) -> "BundledCatalog":
        document = _object(_load(raw), {"schema_version", "catalog_id", "catalog_version", "projects"}, "catalog")
        projects = []
        for index, item in enumerate(_array(document["projects"], "catalog.projects")):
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
        source = Path(source_root)
        for project in projects:
            template = source.joinpath(*project.template_root.split("/"))
            try:
                mode = template.lstat().st_mode
            except OSError as exc:
                raise ValidationError("catalog template root is missing") from exc
            if not stat.S_ISDIR(mode):
                raise ValidationError("catalog template root must be a real directory")
            _validate_project_tree(template)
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


@dataclass(frozen=True)
class PersistentStorage:
    id: str
    kind: str
    source: str
    target: str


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

    @classmethod
    def from_json(
        cls,
        raw: str | bytes,
        project_root: str | Path,
        known_hosts: Mapping[str, object],
    ) -> "ProjectMetadata":
        keys = {
            "schema_version", "service_id", "project_name", "designated_host",
            "desired_configuration_sha256", "catalog", "routes", "required_mounts",
            "persistent_storage", "secret_references", "health_checks", "recovery",
            "backup", "evidence",
        }
        document = _object(_load(raw), keys, "metadata")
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
                HomarrLink(_string(homarr["label"], None, "homarr.label"), homarr_visibility),
            ))

        mounts = []
        for index, item in enumerate(_array(document["required_mounts"], "metadata.required_mounts")):
            mount = _object(item, {"source", "target", "read_only", "create_host_path"}, f"required_mount[{index}]")
            create = _boolean(mount["create_host_path"], "create_host_path")
            if create:
                raise ValidationError("create_host_path must be false")
            mounts.append(RequiredMount(
                _safe_absolute_path(mount["source"], "mount.source"),
                _safe_absolute_path(mount["target"], "mount.target"),
                _boolean(mount["read_only"], "mount.read_only"),
                create,
            ))

        storage = []
        for index, item in enumerate(_array(document["persistent_storage"], "metadata.persistent_storage")):
            entry = _object(item, {"id", "kind", "source", "target"}, f"persistent_storage[{index}]")
            if entry["kind"] != "bind":
                raise ValidationError("persistent storage kind must be bind")
            storage.append(PersistentStorage(
                _string(entry["id"], _ID, "storage.id"),
                "bind",
                _safe_absolute_path(entry["source"], "storage.source"),
                _safe_absolute_path(entry["target"], "storage.target"),
            ))

        secrets = []
        for index, item in enumerate(_array(document["secret_references"], "metadata.secret_references")):
            secret = _object(item, {"name", "runtime_path"}, f"secret_reference[{index}]")
            secrets.append(SecretReference(
                _string(secret["name"], _ID, "secret.name"),
                _safe_absolute_path(secret["runtime_path"], "secret.runtime_path"),
            ))

        health_checks = []
        for index, item in enumerate(_array(document["health_checks"], "metadata.health_checks")):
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

        backup_value = _object(document["backup"], {"consistency", "encryption", "retention", "artifacts"}, "metadata.backup")
        consistency = _string(backup_value["consistency"], None, "backup.consistency")
        if consistency not in {"stop", "snapshot", "application-export"}:
            raise ValidationError("invalid backup consistency")
        if backup_value["encryption"] != "required":
            raise ValidationError("backup encryption must be required")
        backup = Backup(
            consistency,
            "required",
            _string(backup_value["retention"], None, "backup.retention"),
            tuple(_string(item, None, "backup.artifact") for item in _array(backup_value["artifacts"], "backup.artifacts")),
        )

        evidence_value = _object(document["evidence"], {"service_id", "configuration_commit", "latest_restore_evidence"}, "metadata.evidence")
        latest = evidence_value["latest_restore_evidence"]
        if latest is not None:
            latest = _string(latest, None, "evidence.latest_restore_evidence")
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
        for host_id, assignments in known_hosts.items():
            _string(host_id, _HOST_ID, "known host id")
            if isinstance(assignments, (str, bytes)) or not isinstance(assignments, (set, frozenset, list, tuple)):
                raise ValidationError("host assignments must be a bounded sequence")
            for assignment in assignments:
                _string(assignment, _ID, "host project assignment")
        assignments = known_hosts.get(designated_host)
        if assignments is None or project_name not in assignments:
            raise ValidationError("designated_host is unknown or unassigned")

        root = Path(project_root)
        if root.name != project_name or root.parent.name != "projects":
            raise ValidationError("project root must be exactly projects/<project_name>")
        _validate_project_tree(root)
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
        model_path = root / "compose.rendered.json"
        try:
            model = _load(model_path.read_bytes())
        except OSError as exc:
            raise ValidationError("rendered Compose model is required") from exc
        if not isinstance(model, dict) or not isinstance(model.get("services"), dict) or not model["services"]:
            raise ValidationError("invalid rendered Compose model")
        forbidden_runtime_paths = {secret.runtime_path for secret in secrets}
        if _contains_forbidden_text(model, forbidden_runtime_paths):
            raise ValidationError("secret runtime paths must not enter rendered files")
        compose_services = model["services"]
        for name, service in compose_services.items():
            _string(name, None, "Compose service name")
            if not isinstance(service, dict):
                raise ValidationError("invalid Compose service")
            _validate_environment(service.get("environment"))
            image = service.get("image")
            if not isinstance(image, str) or re.fullmatch(r"[^\s@]+@sha256:[0-9a-f]{64}", image) is None:
                raise ValidationError("Compose images must be pinned by lowercase sha256 digest")

        for route in routes:
            service = compose_services.get(route.target_service)
            if not isinstance(service, dict):
                raise ValidationError("route targets unknown Compose service")
            ports: set[int] = set()
            for exposed in service.get("expose", []):
                try:
                    ports.add(int(str(exposed).split("/")[0]))
                except (TypeError, ValueError):
                    raise ValidationError("invalid Compose exposed port") from None
            for published in service.get("ports", []):
                target = published.get("target") if isinstance(published, dict) else str(published).split(":")[-1].split("/")[0]
                try:
                    ports.add(int(target))
                except (TypeError, ValueError):
                    raise ValidationError("invalid Compose published port") from None
            if route.target_port not in ports:
                raise ValidationError("route targets unexposed Compose port")
        if any(check.service not in compose_services for check in health_checks):
            raise ValidationError("health check targets unknown Compose service")

        storage_ids = [item.id for item in storage]
        if backup.artifacts != tuple(storage_ids) or recovery.restore_order != tuple(storage_ids):
            raise ValidationError("backup artifacts and recovery order must reference every storage id exactly once")
        stateful_mounts: dict[str, str] = {}
        readonly_mounts: dict[str, str] = {}
        rendered_sources: list[str] = []
        rendered_targets: list[str] = []
        for service in compose_services.values():
            volumes = service.get("volumes", [])
            if not isinstance(volumes, list):
                raise ValidationError("invalid Compose volumes")
            for volume in volumes:
                if not isinstance(volume, dict) or not isinstance(volume.get("target"), str) or not isinstance(volume.get("source"), str):
                    raise ValidationError("invalid Compose volume")
                source = _safe_absolute_path(volume["source"], "rendered mount source")
                target = _safe_absolute_path(volume["target"], "rendered mount target")
                rendered_sources.append(source)
                rendered_targets.append(target)
                collection = readonly_mounts if volume.get("read_only") is True else stateful_mounts
                if target in collection:
                    raise ValidationError("duplicate Compose mount target")
                collection[target] = source
        if _paths_casefold_overlap(rendered_sources) or _paths_casefold_overlap(rendered_targets):
            raise ValidationError("case-colliding or overlapping rendered mount paths")
        if {item.target: item.source for item in storage} != stateful_mounts:
            raise ValidationError("persistent storage must exactly cover every stateful Compose mount")
        if {item.target: item.source for item in mounts} != readonly_mounts:
            raise ValidationError("required mounts must exactly cover read-only Compose mounts")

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

        root = Path(project_root)
        siblings = root.parent if root.parent != root else None
        if siblings is not None and siblings.is_dir():
            for metadata_path in siblings.glob("*/project.metadata.json"):
                if metadata_path.parent == root:
                    continue
                try:
                    other = _object(_load(metadata_path.read_bytes()), keys, "sibling metadata")
                except (OSError, ValidationError) as exc:
                    raise ValidationError("invalid sibling metadata") from exc
                if other.get("service_id") == service_id or other.get("project_name") == project_name:
                    raise ValidationError("duplicate service_id or project_name")
                other_routes = other.get("routes")
                if not isinstance(other_routes, list):
                    raise ValidationError("invalid sibling routes")
                current_hostnames = {route.hostname.casefold() for route in routes}
                for other_route in other_routes:
                    if not isinstance(other_route, dict) or not isinstance(other_route.get("hostname"), str):
                        raise ValidationError("invalid sibling route")
                    if other_route["hostname"].casefold() in current_hostnames:
                        raise ValidationError("conflicting route hostname")

        return cls(
            _schema_version(document["schema_version"]),
            service_id,
            project_name,
            designated_host,
            _string(document["desired_configuration_sha256"], _DIGEST, "desired_configuration_sha256"),
            reference,
            tuple(routes), tuple(mounts), tuple(storage), tuple(secrets), tuple(health_checks),
            recovery, backup, evidence,
        )
