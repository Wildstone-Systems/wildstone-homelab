"""Bounded, read-only preparation of one project publication candidate."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import stat
import sys
import tempfile
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

from catalog.render import canonical_project_digest
from catalog.schema import (
    MAX_PROJECT_FILES,
    CatalogReference,
    ProjectMetadata,
    ValidationError,
    inventory_project_files,
    load_bounded_json,
)


_PROJECT = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?")
_SERVICE_ID = re.compile(r"svc_[0-9a-f]{32}")
_HOST_ID = re.compile(r"host_[0-9a-f]{32}")


class PublicationError(RuntimeError):
    """A redacted publication-preparation refusal."""


@dataclass(frozen=True)
class PublicationRequest:
    source_directory: Path
    project_name: str
    service_id: str
    known_hosts: Mapping[str, object]
    observing_host: str
    catalog_ref: CatalogReference | None
    allowlist: Path
    repository_root: Path
    transaction_root: Path


@dataclass(frozen=True)
class PlanFile:
    path: str
    executable: bool
    content: bytes
    mode: int


@dataclass(frozen=True)
class PublicationPlan:
    project_name: str
    service_id: str
    observing_host: str
    destination: Path
    candidate: Path
    storage_baseline: Path
    inventory: tuple[PlanFile, ...]
    catalog_project_digest: str | None
    desired_configuration_sha256: str



def _load_arcane_module(filename: str, module_name: str):
    path = Path(__file__).resolve().parents[1] / "platform" / "arcane" / filename
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise ImportError
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


safe_copy = _load_arcane_module("safe_copy.py", "wildstone_publication_safe_copy")
compose_bind_guard = _load_arcane_module(
    "compose_bind_guard.py", "wildstone_publication_compose_bind_guard"
)


def _canonical_path(value: object, *, directory: bool) -> Path:
    try:
        spelling = os.fspath(value)
    except TypeError as exc:
        raise PublicationError("publication preparation refused") from exc
    if not isinstance(spelling, str) or not spelling.startswith("/"):
        raise PublicationError("publication preparation refused")
    path = Path(spelling)
    if (
        path.as_posix() != spelling
        or unicodedata.normalize("NFC", spelling) != spelling
        or any(part in {".", ".."} for part in path.parts)
        or any(ord(character) < 32 or ord(character) == 127 for character in spelling)
    ):
        raise PublicationError("publication preparation refused")
    try:
        resolved = path.resolve(strict=True)
        metadata = path.stat(follow_symlinks=False)
    except OSError as exc:
        raise PublicationError("publication preparation refused") from exc
    if resolved != path or (directory and not stat.S_ISDIR(metadata.st_mode)):
        raise PublicationError("publication preparation refused")
    if not directory and not stat.S_ISREG(metadata.st_mode):
        raise PublicationError("publication preparation refused")
    return path


def _overlap(left: Path, right: Path) -> bool:
    return left == right or left.is_relative_to(right) or right.is_relative_to(left)


def _validate_private_root(root: Path) -> None:
    info = root.stat(follow_symlinks=False)
    if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o077:
        raise PublicationError("publication preparation refused")


def _validate_request(request: PublicationRequest) -> tuple[Path, Path, Path, Path, Path]:
    if not isinstance(request, PublicationRequest):
        raise PublicationError("publication preparation refused")
    if (
        not isinstance(request.project_name, str)
        or _PROJECT.fullmatch(request.project_name) is None
        or request.project_name == "managed"
        or not isinstance(request.service_id, str)
        or _SERVICE_ID.fullmatch(request.service_id) is None
        or not isinstance(request.observing_host, str)
        or _HOST_ID.fullmatch(request.observing_host) is None
        or not isinstance(request.known_hosts, Mapping)
        or request.observing_host not in request.known_hosts
        or request.project_name not in request.known_hosts[request.observing_host]
        or (request.catalog_ref is not None and not isinstance(request.catalog_ref, CatalogReference))
    ):
        raise PublicationError("publication preparation refused")
    source = _canonical_path(request.source_directory, directory=True)
    allowlist = _canonical_path(request.allowlist, directory=False)
    repository = _canonical_path(request.repository_root, directory=True)
    transaction = _canonical_path(request.transaction_root, directory=True)
    _validate_private_root(transaction)
    projects = repository / "projects"
    try:
        projects_info = projects.stat(follow_symlinks=False)
    except OSError as exc:
        raise PublicationError("publication preparation refused") from exc
    if not stat.S_ISDIR(projects_info.st_mode) or projects.resolve(strict=True) != projects:
        raise PublicationError("publication preparation refused")
    destination = projects / request.project_name
    for left, right in (
        (source, repository), (source, transaction), (transaction, repository),
        (allowlist, source), (allowlist, transaction),
    ):
        if _overlap(left, right):
            raise PublicationError("publication preparation refused")
    return source, allowlist, repository, transaction, destination


def _bounded_existing_projects(
    projects: Path, project_name: str, service_id: str, known_hosts: Mapping[str, object]
) -> None:
    try:
        with os.scandir(projects) as entries:
            names = sorted(entry.name for entry in entries)
    except OSError as exc:
        raise PublicationError("publication preparation refused") from exc
    if len(names) > MAX_PROJECT_FILES or len({name.casefold() for name in names}) != len(names):
        raise PublicationError("publication preparation refused")
    if any(_PROJECT.fullmatch(name) is None or name == "managed" for name in names):
        raise PublicationError("publication preparation refused")
    for name in names:
        existing = projects / name
        if existing.resolve(strict=True) != existing or not existing.is_dir():
            raise PublicationError("publication preparation refused")
        try:
            inventory = inventory_project_files(existing)
            metadata_files = [item for item in inventory if item.path == "project.metadata.json"]
            if len(metadata_files) != 1:
                raise ValidationError("project metadata is missing")
            document = load_bounded_json(metadata_files[0].content)
        except (OSError, ValidationError) as exc:
            raise PublicationError("publication preparation refused") from exc
        if not isinstance(document, dict):
            raise PublicationError("publication preparation refused")
        other_service = document.get("service_id")
        if name == project_name:
            if other_service != service_id:
                raise PublicationError("publication preparation refused")
        elif other_service == service_id:
            raise PublicationError("publication preparation refused")


def _canonical_compose_model(candidate: Path, destination: Path) -> bytes:
    try:
        model = compose_bind_guard.render(
            candidate / "compose.yaml", candidate, destination, raw_paths=False
        )
        return (
            json.dumps(model, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            + "\n"
        ).encode("utf-8")
    except (compose_bind_guard.GuardError, OSError, TypeError, ValueError) as exc:
        raise PublicationError("publication preparation refused") from exc


def _make_read_only(root: Path) -> tuple[PlanFile, ...]:
    files = inventory_project_files(root)
    result: list[PlanFile] = []
    directories: set[Path] = set()
    for item in files:
        path = root.joinpath(*item.path.split("/"))
        path.chmod(0o400)
        result.append(PlanFile(item.path, item.executable, item.content, 0o400))
        parent = path.parent
        while parent != root:
            directories.add(parent)
            parent = parent.parent
    for directory in sorted(directories, key=lambda path: len(path.parts), reverse=True):
        directory.chmod(0o500)
    root.chmod(0o500)
    return tuple(result)


class Publication:
    """Prepare candidates without mutating Git or the canonical destination."""

    def __init__(self, *, copy_component_hook=None, copy_file_hook=None) -> None:
        self._copy_component_hook = copy_component_hook
        self._copy_file_hook = copy_file_hook

    def prepare(self, request: PublicationRequest) -> PublicationPlan:
        try:
            source, allowlist, repository, transaction, destination = _validate_request(request)
            _bounded_existing_projects(
                repository / "projects", request.project_name, request.service_id,
                request.known_hosts,
            )
            session = Path(tempfile.mkdtemp(prefix="publication-", dir=transaction))
            session.chmod(0o700)
            candidate_parent = session / "projects"
            candidate_parent.mkdir(mode=0o700)
            candidate = candidate_parent / request.project_name
            candidate.mkdir(mode=0o700)
            baseline = session / "storage.json"

            compose_bind_guard.preflight(
                source / "compose.yaml", source, destination, baseline
            )
            safe_copy.copy_allowlisted(
                source, candidate, allowlist,
                component_hook=self._copy_component_hook,
                file_hook=self._copy_file_hook,
            )
            compose_bind_guard.verify(
                candidate / "compose.yaml", candidate, destination, baseline
            )
            actual_model = _canonical_compose_model(candidate, destination)
            try:
                reviewed_model = (candidate / "compose.rendered.json").read_bytes()
            except OSError as exc:
                raise PublicationError("publication preparation refused") from exc
            if actual_model != reviewed_model:
                raise PublicationError("publication preparation refused")

            inventory = inventory_project_files(candidate)
            metadata_files = [item for item in inventory if item.path == "project.metadata.json"]
            if len(metadata_files) != 1:
                raise PublicationError("publication preparation refused")
            metadata = ProjectMetadata.from_json(
                metadata_files[0].content, candidate, request.known_hosts
            )
            if (
                metadata.project_name != request.project_name
                or metadata.service_id != request.service_id
                or metadata.designated_host != request.observing_host
                or metadata.catalog != request.catalog_ref
            ):
                raise PublicationError("publication preparation refused")
            definitions = tuple(
                item for item in inventory if item.path != "project.metadata.json"
            )
            desired = canonical_project_digest(
                (item.path, item.executable, item.content) for item in definitions
            )
            if metadata.desired_configuration_sha256 != desired:
                raise PublicationError("publication preparation refused")

            plan_inventory = _make_read_only(candidate)
            baseline.chmod(0o400)
            candidate_parent.chmod(0o500)
            session.chmod(0o500)
            return PublicationPlan(
                request.project_name,
                request.service_id,
                request.observing_host,
                destination,
                candidate,
                baseline,
                plan_inventory,
                None if request.catalog_ref is None else request.catalog_ref.digest,
                desired,
            )
        except PublicationError:
            raise
        except (
            ValidationError, safe_copy.SafeCopyError, compose_bind_guard.GuardError,
            OSError, TypeError, ValueError, UnicodeError,
        ) as exc:
            raise PublicationError("publication preparation refused") from exc
