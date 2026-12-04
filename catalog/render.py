"""Deterministic, offline rendering for bundled catalog projects."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import stat
import sys
import unicodedata
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Callable, Iterable, Mapping

from catalog.schema import CatalogProject, ValidationError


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


def _read_source_inventory(source_root: Path, entry: CatalogProject) -> tuple[RenderedFile, ...]:
    direct = source_root / entry.metadata_template
    nested = source_root.joinpath(*entry.template_root.split("/"), entry.metadata_template)
    direct_exists = direct.exists(follow_symlinks=False)
    nested_exists = nested.exists(follow_symlinks=False)
    if direct_exists == nested_exists:
        raise ValidationError("catalog template root is unavailable or ambiguous")
    project_root = source_root if direct_exists else nested.parent
    try:
        root_stat = project_root.stat(follow_symlinks=False)
    except OSError as exc:
        raise ValidationError("catalog template root is unavailable") from exc
    if not stat.S_ISDIR(root_stat.st_mode) or project_root.is_symlink():
        raise ValidationError("catalog template root must be a real directory")

    files: list[RenderedFile] = []
    try:
        paths = sorted(project_root.rglob("*"), key=lambda path: path.relative_to(project_root).as_posix())
        for path in paths:
            relative = _canonical_relative_path(path.relative_to(project_root).as_posix())
            info = path.stat(follow_symlinks=False)
            if stat.S_ISDIR(info.st_mode):
                if path.is_symlink():
                    raise ValidationError("catalog template contains an unsafe object")
                continue
            if not stat.S_ISREG(info.st_mode) or path.is_symlink() or info.st_nlink != 1:
                raise ValidationError("catalog template contains an unsafe object")
            files.append(RenderedFile(relative, bool(info.st_mode & 0o111), _lf_bytes(path.read_bytes())))
    except OSError as exc:
        raise ValidationError("catalog template is unavailable") from exc
    return tuple(files)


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

    catalog_digest = _digest(source)
    if catalog_digest != entry.catalog_project_digest:
        raise ValidationError("catalog project digest mismatch")
    definitions = tuple(item for item in source if item.path != metadata_path)
    desired_digest = _digest(definitions)
    metadata = RenderedFile(
        metadata_path,
        templates[0].executable,
        _render_metadata(templates[0].content, entry, bindings, catalog_digest, desired_digest),
    )
    inventory = tuple(sorted((*definitions, metadata), key=lambda item: item.path))
    return RenderedProject(inventory, catalog_digest, desired_digest)
