#!/usr/bin/env python3
"""Strict read-only Arcane stack ownership and divergence reporting."""

from __future__ import annotations

import hashlib
import json
import os
import re
import resource
import stat
import subprocess
import sys
import tempfile
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Iterable

SCHEMA_VERSION = 1
MAX_MANIFEST_BYTES = 65_536
MAX_PROJECTS = 256
MAX_PATH_BYTES = 512
MAX_DEPTH = 32
MAX_GIT_OUTPUT = 4 * 1024 * 1024
GIT_TIMEOUT_SECONDS = 10
GIT_TOTAL_SECONDS = 30
MAX_COMMITTED_BLOBS = 10_000
MAX_COMMITTED_BYTES = 64 * 1024 * 1024
MAX_INDEX_ENTRIES = 100_000
MAX_FS_FILES = 50_000
MAX_FS_ENTRIES = 100_000
MAX_FS_BYTES = 256 * 1024 * 1024
FS_TOTAL_SECONDS = 30
TOP_LEVEL_KEYS = {"schema_version", "managed_root", "arcane_local_root", "projects"}
PROJECT_KEYS = {"name", "relative_path", "designated_host", "baseline_sha256"}
DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
HOST_RE = re.compile(r"^(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)(?:\.(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?))*$")


class OwnershipError(Exception):
    """A stable, redacted ownership validation failure."""


class GitError(OwnershipError):
    """A bounded Git operation failed."""


@dataclass
class GitBudget:
    deadline: float
    blob_count: int = 0
    blob_bytes: int = 0
    index_entries: int = 0

    def remaining(self) -> float:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise GitError("git work budget exceeded")
        return remaining

    def add_blob(self, size: int) -> None:
        self.blob_count += 1
        self.blob_bytes += size
        if (
            self.blob_count > MAX_COMMITTED_BLOBS
            or self.blob_bytes > MAX_COMMITTED_BYTES
        ):
            raise GitError("git work budget exceeded")
        self.remaining()

    def add_index_entry(self) -> None:
        self.index_entries += 1
        if self.index_entries > MAX_INDEX_ENTRIES:
            raise GitError("git work budget exceeded")
        self.remaining()


@dataclass
class FsBudget:
    deadline: float
    file_count: int = 0
    entry_count: int = 0
    file_bytes: int = 0

    def remaining(self) -> float:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise OwnershipError("filesystem work budget exceeded")
        return remaining

    def add_entry(self) -> None:
        self.entry_count += 1
        if self.entry_count > MAX_FS_ENTRIES:
            raise OwnershipError("filesystem work budget exceeded")
        self.remaining()

    def add_file(self) -> None:
        self.file_count += 1
        if self.file_count > MAX_FS_FILES:
            raise OwnershipError("filesystem work budget exceeded")
        self.remaining()

    def add_bytes(self, size: int) -> None:
        self.file_bytes += size
        if self.file_bytes > MAX_FS_BYTES:
            raise OwnershipError("filesystem work budget exceeded")
        self.remaining()


@dataclass(frozen=True)
class IndexEntry:
    mode: str
    object_id: str


@dataclass(frozen=True)
class ManagedProject:
    name: str
    relative_path: PurePosixPath
    designated_host: str
    baseline_sha256: str


@dataclass(frozen=True)
class OwnershipManifest:
    schema_version: int
    managed_root: PurePosixPath
    arcane_local_root: Path
    projects: tuple[ManagedProject, ...]

    @classmethod
    def from_json(cls, raw: bytes, repository_root: Path) -> "OwnershipManifest":
        try:
            if len(raw) > MAX_MANIFEST_BYTES:
                raise ValueError
            data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)
            if not isinstance(data, dict) or set(data) != TOP_LEVEL_KEYS:
                raise ValueError
            if type(data["schema_version"]) is not int or data["schema_version"] != SCHEMA_VERSION:
                raise ValueError
            if data["managed_root"] != "projects/managed":
                raise ValueError
            managed_root = _relative_path(data["managed_root"], allow_depth=2)
            local_text = data["arcane_local_root"]
            if (
                not isinstance(local_text, str)
                or not local_text.startswith("/")
                or len(local_text.encode("utf-8")) > 4096
                or unicodedata.normalize("NFC", local_text) != local_text
            ):
                raise ValueError
            if "\\" in local_text or "\0" in local_text or "//" in local_text:
                raise ValueError
            local_root = Path(local_text)
            if (
                local_root.as_posix() != local_text
                or len(local_root.parts) > MAX_DEPTH
                or any(part in (".", "..") for part in local_root.parts)
                or any(any(ord(char) < 32 or ord(char) == 127 for char in part) for part in local_root.parts)
            ):
                raise ValueError
            projects_data = data["projects"]
            if not isinstance(projects_data, list) or not (1 <= len(projects_data) <= MAX_PROJECTS):
                raise ValueError

            projects: list[ManagedProject] = []
            names: set[str] = set()
            folded_paths: set[str] = set()
            for item in projects_data:
                if not isinstance(item, dict) or set(item) != PROJECT_KEYS:
                    raise ValueError
                name = _canonical_text(item["name"], 128)
                host = _canonical_text(item["designated_host"], 253)
                if not HOST_RE.fullmatch(host):
                    raise ValueError
                relative = _relative_path(item["relative_path"])
                digest = item["baseline_sha256"]
                if not isinstance(digest, str) or not DIGEST_RE.fullmatch(digest):
                    raise ValueError
                if name.casefold() in names or relative.as_posix().casefold() in folded_paths:
                    raise ValueError
                names.add(name.casefold())
                folded_paths.add(relative.as_posix().casefold())
                projects.append(ManagedProject(name, relative, host, digest))

            paths = sorted(
                (tuple(part.casefold() for part in project.relative_path.parts) for project in projects),
                key=lambda value: (len(value), value),
            )
            for index, first in enumerate(paths):
                for second in paths[index + 1 :]:
                    if second[: len(first)] == first:
                        raise ValueError

            repo = Path(repository_root).absolute()
            managed_absolute = repo.joinpath(*managed_root.parts)
            _reject_symlink_components(repo)
            _reject_symlink_components(managed_absolute)
            _reject_symlink_components(local_root)
            for project in projects:
                _reject_symlink_components(managed_absolute.joinpath(*project.relative_path.parts))
            managed_resolved = managed_absolute.resolve(strict=False)
            local_resolved = local_root.resolve(strict=False)
            if _overlaps(managed_resolved, local_resolved):
                raise ValueError

            return cls(SCHEMA_VERSION, managed_root, local_root, tuple(projects))
        except OwnershipError:
            raise
        except (KeyError, OSError, TypeError, ValueError, UnicodeDecodeError, json.JSONDecodeError) as error:
            raise OwnershipError("invalid ownership manifest") from error


def canonical_project_digest(files: Iterable[tuple[str, bool, bytes]]) -> str:
    """Hash a locale-independent canonical regular-file inventory."""
    entries: list[tuple[bytes, bool, bytes]] = []
    seen: set[str] = set()
    for path_text, executable, content in files:
        path = _relative_path(path_text)
        folded = path.as_posix().casefold()
        if folded in seen or not isinstance(executable, bool) or not isinstance(content, bytes):
            raise OwnershipError("unsafe project inventory")
        seen.add(folded)
        entries.append((path.as_posix().encode("utf-8"), executable, content))
    digest = hashlib.sha256()
    for path_bytes, executable, content in sorted(entries):
        digest.update(len(path_bytes).to_bytes(4, "big"))
        digest.update(path_bytes)
        digest.update(b"\x01" if executable else b"\x00")
        digest.update(len(content).to_bytes(8, "big"))
        digest.update(hashlib.sha256(content).digest())
    return digest.hexdigest()


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    result: dict = {}
    for key, value in pairs:
        if key in result:
            raise ValueError
        result[key] = value
    return result


def _canonical_text(value: object, maximum: int) -> str:
    if not isinstance(value, str) or not value or len(value.encode("utf-8")) > maximum:
        raise ValueError
    if unicodedata.normalize("NFC", value) != value or any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError
    return value


def _relative_path(value: object, allow_depth: int = MAX_DEPTH) -> PurePosixPath:
    if not isinstance(value, str) or not value or len(value.encode("utf-8")) > MAX_PATH_BYTES:
        raise ValueError
    if value.startswith("/") or value.endswith("/") or "//" in value or "\\" in value or "\0" in value:
        raise ValueError
    if unicodedata.normalize("NFC", value) != value:
        raise ValueError
    raw_parts = value.split("/")
    if len(raw_parts) > allow_depth or any(part in ("", ".", "..") for part in raw_parts):
        raise ValueError
    if any(any(ord(char) < 32 or ord(char) == 127 for char in part) for part in raw_parts):
        raise ValueError
    path = PurePosixPath(value)
    if path.as_posix() != value:
        raise ValueError
    return path


def _open_directory_at(start_fd: int, parts: Iterable[str], message: str) -> int:
    current = os.dup(start_fd)
    try:
        for part in parts:
            next_fd = os.open(
                part,
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                dir_fd=current,
            )
            os.close(current)
            current = next_fd
        return current
    except OSError as error:
        os.close(current)
        raise OwnershipError(message) from error


def _open_absolute_directory(path: Path, message: str) -> int:
    if not path.is_absolute():
        raise OwnershipError(message)
    root_fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        return _open_directory_at(root_fd, path.parts[1:], message)
    finally:
        os.close(root_fd)


def _read_manifest_at(repo_fd: int, relative_path: PurePosixPath) -> bytes:
    parent_fd = _open_directory_at(
        repo_fd, relative_path.parts[:-1], "invalid ownership manifest"
    )
    descriptor: int | None = None
    try:
        descriptor = os.open(
            relative_path.name,
            os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW,
            dir_fd=parent_fd,
        )
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_MANIFEST_BYTES:
            raise OwnershipError("invalid ownership manifest")
        chunks: list[bytes] = []
        remaining = MAX_MANIFEST_BYTES + 1
        while remaining:
            chunk = os.read(descriptor, min(65_536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b"".join(chunks)
        if len(raw) > MAX_MANIFEST_BYTES:
            raise OwnershipError("invalid ownership manifest")
        return raw
    except OSError as error:
        raise OwnershipError("invalid ownership manifest") from error
    finally:
        if descriptor is not None:
            os.close(descriptor)
        os.close(parent_fd)


def _reject_symlink_components(path: Path) -> None:
    current = Path(path.anchor) if path.is_absolute() else Path()
    for part in path.parts[1:] if path.is_absolute() else path.parts:
        current = current / part
        try:
            if stat.S_ISLNK(current.lstat().st_mode):
                raise OwnershipError("invalid ownership manifest")
        except FileNotFoundError:
            continue


def _overlaps(first: Path, second: Path) -> bool:
    try:
        first.relative_to(second)
        return True
    except ValueError:
        pass
    try:
        second.relative_to(first)
        return True
    except ValueError:
        return False


def _git(
    repo: Path, arguments: list[str], budget: GitBudget
) -> bytes:
    command = [
        "git", "--no-optional-locks", "--literal-pathspecs",
        "-c", "core.quotepath=false", "-c", "core.autocrlf=false",
        "-c", "core.filemode=true", "-c", "core.fsmonitor=false",
        *arguments,
    ]
    environment = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(repo / ".ownership-no-home"),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_OPTIONAL_LOCKS": "0",
    }
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        def limit_output() -> None:
            resource.setrlimit(
                resource.RLIMIT_FSIZE,
                (MAX_GIT_OUTPUT + 1, MAX_GIT_OUTPUT + 1),
            )

        timeout = min(GIT_TIMEOUT_SECONDS, budget.remaining())
        try:
            result = subprocess.run(
                command, cwd=repo, env=environment, stdin=subprocess.DEVNULL,
                stdout=stdout, stderr=stderr, check=False,
                timeout=timeout,
                preexec_fn=limit_output,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise GitError("git operation failed") from error
        stdout_size = stdout.tell()
        stderr_size = stderr.tell()
        if stdout_size > MAX_GIT_OUTPUT or stderr_size > MAX_GIT_OUTPUT:
            raise GitError("git output exceeded limit")
        stdout.seek(0)
        output = stdout.read()
        if result.returncode:
            raise GitError("git operation failed")
        budget.remaining()
        return output


def _validate_repository(repo: Path, budget: GitBudget) -> None:
    try:
        metadata = (repo / ".git").lstat()
    except OSError as error:
        raise OwnershipError("unsafe repository") from error
    if not stat.S_ISDIR(metadata.st_mode):
        raise OwnershipError("unsafe repository")
    try:
        top_level = _git(
            repo, ["rev-parse", "--show-toplevel"], budget
        ).decode("utf-8").strip()
    except UnicodeDecodeError as error:
        raise OwnershipError("unsafe repository") from error
    if top_level != repo.as_posix():
        raise OwnershipError("unsafe repository")


def _head_inventory(
    repo: Path, project_path: PurePosixPath, budget: GitBudget
) -> list[tuple[str, bool, bytes]]:
    prefix = project_path.as_posix()
    raw = _git(
        repo, ["ls-tree", "-rz", "--full-tree", "HEAD", "--", prefix], budget
    )
    inventory: list[tuple[str, bool, bytes]] = []
    seen: set[str] = set()
    for record in raw.split(b"\0"):
        if not record:
            continue
        try:
            metadata, encoded_path = record.split(b"\t", 1)
            mode, object_type, object_id = metadata.split(b" ", 2)
            full_path = encoded_path.decode("utf-8")
        except (UnicodeDecodeError, ValueError) as error:
            raise GitError("invalid git tree output") from error
        if object_type != b"blob" or mode not in {b"100644", b"100755"}:
            raise OwnershipError("unsupported managed project object")
        expected_prefix = prefix + "/"
        if not full_path.startswith(expected_prefix):
            raise GitError("invalid git tree output")
        relative = full_path[len(expected_prefix) :]
        try:
            _relative_path(relative)
        except (UnicodeError, ValueError) as error:
            raise OwnershipError("unsafe project inventory") from error
        if relative.casefold() in seen:
            raise OwnershipError("unsafe project inventory")
        seen.add(relative.casefold())
        try:
            size_raw = _git(
                repo, ["cat-file", "-s", object_id.decode("ascii")], budget
            )
            blob_size = int(size_raw.strip())
        except (UnicodeError, ValueError) as error:
            raise GitError("invalid git object size") from error
        budget.add_blob(blob_size)
        content = _git(
            repo, ["cat-file", "blob", object_id.decode("ascii")], budget
        )
        if len(content) != blob_size:
            raise GitError("invalid git blob output")
        inventory.append((relative, mode == b"100755", content))
    if not inventory:
        raise OwnershipError("managed project has no committed regular files")
    return inventory


def _worktree_inventory_fd(
    root_fd: int, budget: FsBudget
) -> list[tuple[str, bool, bytes]]:
    inventory: list[tuple[str, bool, bytes]] = []
    total_bytes = 0

    def scan(directory_fd: int, relative_dir: PurePosixPath, depth: int) -> None:
        nonlocal total_bytes
        budget.remaining()
        if depth > MAX_DEPTH:
            raise OwnershipError("managed project traversal limit exceeded")
        try:
            entries = []
            with os.scandir(directory_fd) as iterator:
                for entry in iterator:
                    budget.add_entry()
                    entries.append(entry)
            entries.sort(key=lambda entry: os.fsencode(entry.name))
        except OSError as error:
            raise OwnershipError("unsafe managed project") from error
        for entry in entries:
            budget.remaining()
            try:
                name = os.fsdecode(os.fsencode(entry.name))
                name.encode("utf-8")
            except (UnicodeDecodeError, UnicodeEncodeError) as error:
                raise OwnershipError("unsafe managed project filename") from error
            relative = relative_dir / name
            try:
                _relative_path(relative.as_posix())
            except (UnicodeError, ValueError) as error:
                raise OwnershipError("unsafe managed project filename") from error
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError as error:
                raise OwnershipError("unsafe managed project") from error
            if stat.S_ISDIR(info.st_mode):
                try:
                    child_fd = os.open(
                        name,
                        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                        dir_fd=directory_fd,
                    )
                except OSError as error:
                    raise OwnershipError("unsafe managed project") from error
                try:
                    scan(child_fd, relative, depth + 1)
                finally:
                    os.close(child_fd)
            elif stat.S_ISREG(info.st_mode):
                if len(inventory) >= 10_000 or info.st_size > 16 * 1024 * 1024:
                    raise OwnershipError("managed project inventory limit exceeded")
                budget.add_file()
                try:
                    descriptor = os.open(
                        name,
                        os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW,
                        dir_fd=directory_fd,
                    )
                except OSError as error:
                    raise OwnershipError("unsafe managed project") from error
                try:
                    opened = os.fstat(descriptor)
                    if not stat.S_ISREG(opened.st_mode):
                        raise OwnershipError("unsafe managed project")
                    chunks: list[bytes] = []
                    while True:
                        budget.remaining()
                        chunk = os.read(descriptor, 65_536)
                        if not chunk:
                            break
                        budget.add_bytes(len(chunk))
                        chunks.append(chunk)
                        total_bytes += len(chunk)
                        if total_bytes > 64 * 1024 * 1024:
                            raise OwnershipError("managed project inventory limit exceeded")
                finally:
                    os.close(descriptor)
                inventory.append(
                    (relative.as_posix(), bool(opened.st_mode & stat.S_IXUSR), b"".join(chunks))
                )
            else:
                raise OwnershipError("unsafe managed project object")

    scan(root_fd, PurePosixPath(), 0)
    return inventory


def _index_evidence(
    repo: Path, project_path: PurePosixPath, budget: GitBudget
) -> tuple[bytes, dict[str, IndexEntry]]:
    prefix = project_path.as_posix() + "/"
    raw = _git(
        repo,
        ["ls-files", "--stage", "-z", "--", project_path.as_posix()],
        budget,
    )
    entries: dict[str, IndexEntry] = {}
    folded_paths: set[str] = set()
    for record in raw.split(b"\0"):
        if not record:
            continue
        budget.add_index_entry()
        try:
            metadata, encoded_path = record.split(b"\t", 1)
            mode_raw, object_id_raw, stage_raw = metadata.split(b" ", 2)
            full_path = encoded_path.decode("utf-8")
            mode = mode_raw.decode("ascii")
            object_id = object_id_raw.decode("ascii")
            stage = int(stage_raw)
        except (UnicodeDecodeError, ValueError) as error:
            raise GitError("invalid git index output") from error
        if (
            stage != 0
            or mode not in {"100644", "100755"}
            or not full_path.startswith(prefix)
        ):
            raise OwnershipError("unsupported managed project index")
        relative = full_path[len(prefix) :]
        try:
            _relative_path(relative)
        except (UnicodeError, ValueError) as error:
            raise OwnershipError("unsafe project index") from error
        folded = relative.casefold()
        if folded in folded_paths:
            raise OwnershipError("unsafe project index")
        folded_paths.add(folded)
        entries[relative] = IndexEntry(mode, object_id)
    return raw, entries


def _manifest_index_evidence(
    repo: Path, manifest_path: str, budget: GitBudget
) -> tuple[bytes, IndexEntry]:
    raw = _git(
        repo, ["ls-files", "--stage", "-z", "--", manifest_path], budget
    )
    records = [record for record in raw.split(b"\0") if record]
    if len(records) != 1:
        raise OwnershipError("ownership manifest differs from HEAD")
    budget.add_index_entry()
    try:
        metadata, encoded_path = records[0].split(b"\t", 1)
        mode_raw, object_id_raw, stage_raw = metadata.split(b" ", 2)
        indexed_path = encoded_path.decode("utf-8")
        mode = mode_raw.decode("ascii")
        object_id = object_id_raw.decode("ascii")
        stage = int(stage_raw)
    except (UnicodeDecodeError, ValueError) as error:
        raise GitError("invalid git index output") from error
    if (
        indexed_path != manifest_path
        or stage != 0
        or mode not in {"100644", "100755"}
    ):
        raise OwnershipError("ownership manifest differs from HEAD")
    return raw, IndexEntry(mode, object_id)


def _head_manifest_entry(
    repo: Path, manifest_path: str, budget: GitBudget
) -> IndexEntry:
    raw = _git(
        repo, ["ls-tree", "--full-tree", "-z", "HEAD", "--", manifest_path], budget
    )
    records = [record for record in raw.split(b"\0") if record]
    if len(records) != 1:
        raise OwnershipError("ownership manifest differs from HEAD")
    budget.remaining()
    try:
        metadata, encoded_path = records[0].split(b"\t", 1)
        mode_raw, kind_raw, object_id_raw = metadata.split(b" ", 2)
        tree_path = encoded_path.decode("utf-8")
        mode = mode_raw.decode("ascii")
        kind = kind_raw.decode("ascii")
        object_id = object_id_raw.decode("ascii")
    except (UnicodeDecodeError, ValueError) as error:
        raise GitError("invalid git tree output") from error
    if tree_path != manifest_path or kind != "blob" or mode not in {"100644", "100755"}:
        raise OwnershipError("ownership manifest differs from HEAD")
    return IndexEntry(mode, object_id)


def _ignored_paths(
    repo: Path, project_path: PurePosixPath, budget: GitBudget
) -> set[str]:
    prefix = project_path.as_posix() + "/"
    raw = _git(
        repo,
        [
            "ls-files", "--others", "--ignored", "--exclude-standard", "-z",
            "--", project_path.as_posix(),
        ],
        budget,
    )
    ignored: set[str] = set()
    for encoded_path in raw.split(b"\0"):
        if not encoded_path:
            continue
        budget.remaining()
        try:
            full_path = encoded_path.decode("utf-8")
        except UnicodeDecodeError as error:
            raise OwnershipError("unsafe managed project filename") from error
        if not full_path.startswith(prefix):
            raise GitError("invalid git ignored output")
        relative = full_path[len(prefix) :]
        _relative_path(relative)
        ignored.add(relative)
    return ignored


def _blob_object_id(content: bytes, object_id_length: int) -> str:
    algorithm = "sha1" if object_id_length == 40 else "sha256" if object_id_length == 64 else ""
    if not algorithm:
        raise GitError("unsupported git object format")
    digest = hashlib.new(algorithm)
    digest.update(f"blob {len(content)}\0".encode("ascii"))
    digest.update(content)
    return digest.hexdigest()


def _derive_changes(
    project_path: PurePosixPath,
    committed: list[tuple[str, bool, bytes]],
    index: dict[str, IndexEntry],
    worktree: list[tuple[str, bool, bytes]],
    ignored: set[str],
    budget: GitBudget,
) -> list[dict[str, str]]:
    prefix = project_path.as_posix() + "/"
    budget.remaining()
    object_length = len(next(iter(index.values())).object_id) if index else 40
    head: dict[str, IndexEntry] = {}
    for path, executable, content in committed:
        budget.remaining()
        head[path] = IndexEntry(
            "100755" if executable else "100644",
            _blob_object_id(content, object_length),
        )
    work: dict[str, IndexEntry] = {}
    for path, executable, content in worktree:
        budget.remaining()
        work[path] = IndexEntry(
            "100755" if executable else "100644",
            _blob_object_id(content, object_length),
        )
    changes: list[dict[str, str]] = []

    removed = {path: value for path, value in head.items() if path not in index}
    added = {path: value for path, value in index.items() if path not in head}
    destinations_by_entry: dict[IndexEntry, list[str]] = {}
    for destination in sorted(added, reverse=True):
        budget.remaining()
        destinations_by_entry.setdefault(added[destination], []).append(destination)
    renamed_sources: set[str] = set()
    renamed_destinations: set[str] = set()
    for source in sorted(removed):
        budget.remaining()
        matches = destinations_by_entry.get(removed[source])
        if matches:
            destination = matches.pop()
            renamed_sources.add(source)
            renamed_destinations.add(destination)
            changes.append({"path": prefix + source, "status": "R-source"})
            changes.append({"path": prefix + destination, "status": "R-destination"})
            work_destination = work.get(destination)
            if work_destination is None:
                changes.append({"path": prefix + destination, "status": " D"})
            elif work_destination != index[destination]:
                changes.append({"path": prefix + destination, "status": " M"})

    for path in sorted(set(head) | set(index) | set(work)):
        budget.remaining()
        if path in renamed_sources:
            if path in work:
                changes.append({
                    "path": prefix + path,
                    "status": "!!" if path in ignored else "??",
                })
            continue
        if path in renamed_destinations:
            continue
        head_entry = head.get(path)
        index_entry = index.get(path)
        work_entry = work.get(path)
        if index_entry is None and work_entry is not None and head_entry is None:
            changes.append({
                "path": prefix + path,
                "status": "!!" if path in ignored else "??",
            })
            continue
        staged = ""
        if head_entry is None and index_entry is not None:
            staged = "A"
        elif head_entry is not None and index_entry is None:
            staged = "D"
        elif head_entry != index_entry:
            staged = "M"
        unstaged = ""
        if index_entry is not None and work_entry is None:
            unstaged = "D"
        elif index_entry is not None and work_entry != index_entry:
            unstaged = "M"
        if staged or unstaged:
            changes.append({
                "path": prefix + path,
                "status": (staged or " ") + (unstaged or " "),
            })
        if index_entry is None and work_entry is not None and head_entry is not None:
            changes.append({
                "path": prefix + path,
                "status": "!!" if path in ignored else "??",
            })
    return sorted(
        changes, key=lambda item: (item["path"].encode("utf-8"), item["status"])
    )


def build_report(repo: Path, manifest_path: Path, arcane_local_root: Path) -> tuple[dict, int]:
    git_budget = GitBudget(time.monotonic() + GIT_TOTAL_SECONDS)
    fs_budget = FsBudget(time.monotonic() + FS_TOTAL_SECONDS)
    repo = Path(repo).absolute()
    manifest_path = Path(manifest_path).absolute()
    local_root = Path(arcane_local_root).absolute()
    repo_fd: int | None = None
    managed_fd: int | None = None
    try:
        repo_fd = _open_absolute_directory(repo, "unsafe repository")
        _reject_symlink_components(repo)
        _validate_repository(repo, git_budget)
        _git(repo, ["rev-parse", "--verify", "HEAD^{commit}"], git_budget)
        try:
            manifest_relative = manifest_path.relative_to(repo).as_posix()
        except ValueError as error:
            raise OwnershipError("invalid ownership manifest location") from error
        _relative_path(manifest_relative)
        committed_raw = _git(
            repo, ["show", f"HEAD:{manifest_relative}"], git_budget
        )
        head_manifest_entry = _head_manifest_entry(
            repo, manifest_relative, git_budget
        )
        manifest_index_raw, manifest_index_entry = _manifest_index_evidence(
            repo, manifest_relative, git_budget
        )
        raw = _read_manifest_at(repo_fd, PurePosixPath(manifest_relative))
        manifest_index_raw_after, _ = _manifest_index_evidence(
            repo, manifest_relative, git_budget
        )
        if (
            raw != committed_raw
            or manifest_index_entry != head_manifest_entry
            or manifest_index_raw_after != manifest_index_raw
        ):
            raise OwnershipError("ownership manifest differs from HEAD")
        manifest = OwnershipManifest.from_json(raw, repo)
        if local_root != manifest.arcane_local_root:
            raise OwnershipError("Arcane-local root does not match manifest")

        records: list[dict] = []
        any_modified = False
        invalid_baseline = False
        invalid_project = False
        managed_fd = _open_directory_at(
            repo_fd, manifest.managed_root.parts, "unsafe managed root"
        )
        managed_root_identity = os.fstat(managed_fd)
        managed_project_identities: set[tuple[int, int]] = set()
        managed_project_expected: dict[str, tuple[int, int]] = {}
        managed_ownership_identifiers = {
            identifier.casefold()
            for project in manifest.projects
            for identifier in (project.name, project.relative_path.as_posix())
        }
        for project in manifest.projects:
            project_repo_path = manifest.managed_root / project.relative_path
            changes: list[dict[str, str]] = []
            observed_digest: str | None = None
            project_fd: int | None = None
            try:
                committed = _head_inventory(repo, project_repo_path, git_budget)
                committed_digest = canonical_project_digest(committed)
                index_raw, index_entries = _index_evidence(
                    repo, project_repo_path, git_budget
                )
                project_fd = _open_directory_at(
                    managed_fd, project.relative_path.parts, "unsafe managed project"
                )
                project_info = os.fstat(project_fd)
                project_identity = (project_info.st_dev, project_info.st_ino)
                managed_project_identities.add(project_identity)
                managed_project_expected[project.relative_path.as_posix()] = project_identity
                worktree = _worktree_inventory_fd(project_fd, fs_budget)
                observed_digest = canonical_project_digest(worktree)
                index_raw_after, _ = _index_evidence(
                    repo, project_repo_path, git_budget
                )
                if index_raw_after != index_raw:
                    raise OwnershipError("managed project index changed during scan")
                ignored = _ignored_paths(repo, project_repo_path, git_budget)
                changes = _derive_changes(
                    project_repo_path,
                    committed,
                    index_entries,
                    worktree,
                    ignored,
                    git_budget,
                )
                publication_fd: int | None = None
                try:
                    publication_fd = _open_directory_at(
                        managed_fd,
                        project.relative_path.parts,
                        "unsafe managed project",
                    )
                    publication_info = os.fstat(publication_fd)
                    if (publication_info.st_dev, publication_info.st_ino) != (
                        project_info.st_dev,
                        project_info.st_ino,
                    ):
                        raise OwnershipError("managed project namespace changed")
                finally:
                    if publication_fd is not None:
                        os.close(publication_fd)
                if committed_digest != project.baseline_sha256:
                    state = "invalid-baseline"
                    invalid_baseline = True
                elif changes or observed_digest != committed_digest:
                    state = "modified"
                    any_modified = True
                    if not changes and observed_digest != committed_digest:
                        raise OwnershipError("managed project differs without Git evidence")
                else:
                    state = "clean"
            except OwnershipError:
                state = "invalid"
                observed_digest = None
                invalid_project = True
            finally:
                if project_fd is not None:
                    os.close(project_fd)
            records.append({
                "baseline_sha256": project.baseline_sha256,
                "changes": changes,
                "designated_host": project.designated_host,
                "name": project.name,
                "observed_sha256": observed_digest,
                "ownership": "wildstone-managed",
                "relative_path": project.relative_path.as_posix(),
                "state": state,
            })

        local_project_expected: dict[str, tuple[int, int]] = {}
        local_fd = _open_absolute_directory(local_root, "unsafe Arcane-local root")
        try:
            local_info = os.fstat(local_fd)
            local_identity = (local_info.st_dev, local_info.st_ino)
            if local_identity == (
                managed_root_identity.st_dev,
                managed_root_identity.st_ino,
            ) or local_identity in managed_project_identities:
                raise OwnershipError("ambiguous project ownership")
            local_children = []
            with os.scandir(local_fd) as iterator:
                for child in iterator:
                    fs_budget.add_entry()
                    if len(local_children) >= MAX_PROJECTS:
                        raise OwnershipError("Arcane-local project limit exceeded")
                    local_children.append(child)
            local_children.sort(key=lambda entry: os.fsencode(entry.name))
            for child in local_children:
                encoded_name = os.fsencode(child.name)
                name = "invalid-local-" + hashlib.sha256(encoded_name).hexdigest()[:12]
                child_fd: int | None = None
                try:
                    name = _canonical_text(child.name, MAX_PATH_BYTES)
                    if name.casefold() in managed_ownership_identifiers:
                        raise OwnershipError("ambiguous project ownership")
                    child_fd = os.open(
                        name,
                        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                        dir_fd=local_fd,
                    )
                    child_info = os.fstat(child_fd)
                    if (child_info.st_dev, child_info.st_ino) in managed_project_identities:
                        raise OwnershipError("ambiguous project ownership")
                    local_project_expected[name] = (
                        child_info.st_dev,
                        child_info.st_ino,
                    )
                    inventory = _worktree_inventory_fd(child_fd, fs_budget)
                    observed = canonical_project_digest(inventory)
                    state = "clean"
                except (OSError, OwnershipError, UnicodeError, ValueError):
                    observed = None
                    state = "invalid"
                    invalid_project = True
                finally:
                    if child_fd is not None:
                        os.close(child_fd)
                records.append({
                    "baseline_sha256": None,
                    "changes": [],
                    "designated_host": None,
                    "name": name,
                    "observed_sha256": observed,
                    "ownership": "arcane-local",
                    "relative_path": name,
                    "state": state,
                })
        finally:
            os.close(local_fd)

        def invalidate_managed_record(relative_path: str | None = None) -> None:
            nonlocal invalid_project
            invalid_project = True
            for record in records:
                if record["ownership"] != "wildstone-managed":
                    continue
                if relative_path is not None and record["relative_path"] != relative_path:
                    continue
                record["changes"] = []
                record["observed_sha256"] = None
                record["state"] = "invalid"

        publication_root_fd: int | None = None
        try:
            publication_root_fd = _open_directory_at(
                repo_fd, manifest.managed_root.parts, "unsafe managed root"
            )
            publication_root_info = os.fstat(publication_root_fd)
            if (publication_root_info.st_dev, publication_root_info.st_ino) != (
                managed_root_identity.st_dev,
                managed_root_identity.st_ino,
            ):
                raise OwnershipError("managed root namespace changed")
        except (OSError, OwnershipError):
            invalidate_managed_record()
        else:
            for project in manifest.projects:
                relative_path = project.relative_path.as_posix()
                expected_identity = managed_project_expected.get(relative_path)
                if expected_identity is None:
                    continue
                publication_project_fd: int | None = None
                try:
                    publication_project_fd = _open_directory_at(
                        publication_root_fd,
                        project.relative_path.parts,
                        "unsafe managed project",
                    )
                    publication_project_info = os.fstat(publication_project_fd)
                    if (
                        publication_project_info.st_dev,
                        publication_project_info.st_ino,
                    ) != expected_identity:
                        raise OwnershipError("managed project namespace changed")
                except (OSError, OwnershipError):
                    invalidate_managed_record(relative_path)
                finally:
                    if publication_project_fd is not None:
                        os.close(publication_project_fd)
        finally:
            if publication_root_fd is not None:
                os.close(publication_root_fd)

        def invalidate_local_record(name: str | None = None) -> None:
            nonlocal invalid_project
            invalid_project = True
            for record in records:
                if record["ownership"] != "arcane-local":
                    continue
                if name is not None and record["name"] != name:
                    continue
                record["changes"] = []
                record["observed_sha256"] = None
                record["state"] = "invalid"

        publication_local_fd: int | None = None
        try:
            publication_local_fd = _open_absolute_directory(
                local_root, "unsafe Arcane-local root"
            )
            publication_local_info = os.fstat(publication_local_fd)
            if (publication_local_info.st_dev, publication_local_info.st_ino) != local_identity:
                raise OwnershipError("Arcane-local root namespace changed")
        except (OSError, OwnershipError):
            invalidate_local_record()
        else:
            for name, expected_identity in local_project_expected.items():
                publication_child_fd: int | None = None
                try:
                    publication_child_fd = _open_directory_at(
                        publication_local_fd,
                        (name,),
                        "unsafe Arcane-local project",
                    )
                    publication_child_info = os.fstat(publication_child_fd)
                    if (
                        publication_child_info.st_dev,
                        publication_child_info.st_ino,
                    ) != expected_identity:
                        raise OwnershipError("Arcane-local project namespace changed")
                except (OSError, OwnershipError):
                    invalidate_local_record(name)
                finally:
                    if publication_child_fd is not None:
                        os.close(publication_child_fd)
        finally:
            if publication_local_fd is not None:
                os.close(publication_local_fd)

        records.sort(key=lambda item: (item["ownership"], item["relative_path"].encode("utf-8")))
        if invalid_baseline or invalid_project:
            return {"projects": records, "result": "invalid", "schema_version": SCHEMA_VERSION}, 2
        if any_modified:
            return {"projects": records, "result": "modified", "schema_version": SCHEMA_VERSION}, 1
        return {"projects": records, "result": "clean", "schema_version": SCHEMA_VERSION}, 0
    except (OSError, OwnershipError) as error:
        raise OwnershipError(str(error) if isinstance(error, OwnershipError) else "ownership status failed") from error
    finally:
        if repo_fd is not None:
            os.close(repo_fd)
        if managed_fd is not None:
            os.close(managed_fd)


def main(argv: list[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if len(arguments) != 7 or arguments[0] != "status":
        print("invalid ownership command", file=sys.stderr)
        return 2
    values: dict[str, str] = {}
    remaining = arguments[1:]
    for index in range(0, len(remaining), 2):
        option = remaining[index]
        if option not in {"--repo", "--manifest", "--arcane-local-root"} or option in values:
            print("invalid ownership command", file=sys.stderr)
            return 2
        values[option] = remaining[index + 1]
    if set(values) != {"--repo", "--manifest", "--arcane-local-root"}:
        print("invalid ownership command", file=sys.stderr)
        return 2
    try:
        report, exit_code = build_report(
            Path(values["--repo"]),
            Path(values["--manifest"]),
            Path(values["--arcane-local-root"]),
        )
    except OwnershipError:
        report = {"projects": [], "result": "invalid", "schema_version": SCHEMA_VERSION}
        exit_code = 2
    if exit_code == 2:
        print("ownership status invalid", file=sys.stderr)
    print(json.dumps(report, sort_keys=True, separators=(",", ":"), ensure_ascii=False))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
