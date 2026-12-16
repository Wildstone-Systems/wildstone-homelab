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

_REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
if str(_REPOSITORY_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPOSITORY_ROOT))

from catalog.schema import (
    BundledCatalog,
    CatalogProject,
    ProjectMetadata,
    ValidationError,
    inventory_project_files,
    load_bounded_json,
)
from catalog.state import CatalogProvenance, StateInput, StateResult, classify_state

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
class OwnershipError(Exception):
    """A stable, redacted ownership validation failure."""


class GitError(OwnershipError):
    """A bounded Git operation failed."""


@dataclass
class GitBudget:
    deadline: float
    external: object | None = None
    blob_count: int = 0
    blob_bytes: int = 0
    index_entries: int = 0

    def remaining(self) -> float:
        if self.external is not None:
            self.external.check()
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise GitError("git work budget exceeded")
        return remaining

    def add_blob(self, size: int) -> None:
        if self.external is not None:
            self.external.charge_durable_inspection()
        self.blob_count += 1
        self.blob_bytes += size
        if (
            self.blob_count > MAX_COMMITTED_BLOBS
            or self.blob_bytes > MAX_COMMITTED_BYTES
        ):
            raise GitError("git work budget exceeded")
        self.remaining()

    def add_index_entry(self) -> None:
        if self.external is not None:
            self.external.charge_durable_inspection()
        self.index_entries += 1
        if self.index_entries > MAX_INDEX_ENTRIES:
            raise GitError("git work budget exceeded")
        self.remaining()


@dataclass
class FsBudget:
    deadline: float
    external: object | None = None
    file_count: int = 0
    entry_count: int = 0
    file_bytes: int = 0

    def remaining(self) -> float:
        if self.external is not None:
            self.external.check()
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise OwnershipError("filesystem work budget exceeded")
        return remaining

    def add_entry(self) -> None:
        if self.external is not None:
            self.external.charge_filesystem_entry()
        self.entry_count += 1
        if self.entry_count > MAX_FS_ENTRIES:
            raise OwnershipError("filesystem work budget exceeded")
        self.remaining()

    def add_file(self) -> None:
        if self.external is not None:
            self.external.charge_file_operation()
        self.file_count += 1
        if self.file_count > MAX_FS_FILES:
            raise OwnershipError("filesystem work budget exceeded")
        self.remaining()

    def add_bytes(self, size: int) -> None:
        if self.external is not None:
            self.external.charge_filesystem_bytes(size)
        self.file_bytes += size
        if self.file_bytes > MAX_FS_BYTES:
            raise OwnershipError("filesystem work budget exceeded")
        self.remaining()


@dataclass(frozen=True)
class IndexEntry:
    mode: str
    object_id: str


@dataclass(frozen=True)
class GitRepository:
    path: Path
    fd: int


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


def _repository_identity(info: os.stat_result) -> tuple[int, int, int]:
    return info.st_dev, info.st_ino, stat.S_IFMT(info.st_mode)


def _require_repository_path_unchanged(
    repo: Path, expected: tuple[int, int, int]
) -> None:
    current_fd: int | None = None
    try:
        current_fd = _open_absolute_directory(repo, "unsafe repository")
        current = os.fstat(current_fd)
        if (
            not stat.S_ISDIR(current.st_mode)
            or _repository_identity(current) != expected
        ):
            raise OwnershipError("repository path changed during scan")
    finally:
        if current_fd is not None:
            os.close(current_fd)



def _reject_symlink_components(path: Path) -> None:
    current = Path(path.anchor) if path.is_absolute() else Path()
    for part in path.parts[1:] if path.is_absolute() else path.parts:
        current = current / part
        try:
            if stat.S_ISLNK(current.lstat().st_mode):
                raise OwnershipError("unsafe repository")
        except FileNotFoundError:
            continue



def _git(
    repo: Path | GitRepository,
    arguments: list[str],
    budget: GitBudget,
) -> bytes:
    owned_fd: int | None = None
    repo_path = repo.path if isinstance(repo, GitRepository) else repo
    if isinstance(repo, GitRepository):
        repo_fd = repo.fd
    else:
        owned_fd = _open_absolute_directory(repo_path, "unsafe repository")
        repo_fd = owned_fd
    retained_repo = f"/proc/self/fd/{repo_fd}"
    command = [
        "git", "-C", retained_repo,
        "--no-optional-locks", "--literal-pathspecs",
        "-c", "core.quotepath=false", "-c", "core.autocrlf=false",
        "-c", "core.filemode=true", "-c", "core.fsmonitor=false",
        *arguments,
    ]
    environment = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": retained_repo + "/.ownership-no-home",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_OPTIONAL_LOCKS": "0",
    }
    try:
        with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
            def limit_output() -> None:
                resource.setrlimit(
                    resource.RLIMIT_FSIZE,
                    (MAX_GIT_OUTPUT + 1, MAX_GIT_OUTPUT + 1),
                )

            timeout = min(GIT_TIMEOUT_SECONDS, budget.remaining())
            external_started = False
            try:
                if budget.external is not None:
                    timeout = min(timeout, budget.external.start_subprocess(timeout))
                    external_started = True
                try:
                    result = subprocess.run(
                        command, cwd="/", env=environment, stdin=subprocess.DEVNULL,
                        stdout=stdout, stderr=stderr, check=False,
                        timeout=timeout, preexec_fn=limit_output,
                        pass_fds=(repo_fd,), close_fds=True,
                    )
                finally:
                    if external_started:
                        budget.external.finish_subprocess()
            except (OSError, subprocess.TimeoutExpired) as error:
                raise GitError("git operation failed") from error
            stdout_size = stdout.tell()
            stderr_size = stderr.tell()
            if stdout_size > MAX_GIT_OUTPUT or stderr_size > MAX_GIT_OUTPUT:
                raise GitError("git output exceeded limit")
            if budget.external is not None:
                budget.external.charge_subprocess_output(stdout_size + stderr_size)
                budget.external.charge_git(stdout_size + stderr_size)
            stdout.seek(0)
            output = stdout.read()
            if result.returncode:
                raise GitError("git operation failed")
            budget.remaining()
            return output
    finally:
        if owned_fd is not None:
            os.close(owned_fd)


def _validate_repository(
    repo: Path | GitRepository, budget: GitBudget
) -> None:
    repo_path = repo.path if isinstance(repo, GitRepository) else repo
    try:
        if isinstance(repo, GitRepository):
            metadata = os.stat(".git", dir_fd=repo.fd, follow_symlinks=False)
        else:
            metadata = (repo_path / ".git").lstat()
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
    if not isinstance(repo, GitRepository) and top_level != repo_path.as_posix():
        raise OwnershipError("unsafe repository")


def _head_inventory(
    repo: Path | GitRepository,
    head_oid: str,
    project_path: PurePosixPath,
    budget: GitBudget,
) -> list[tuple[str, bool, bytes]]:
    prefix = project_path.as_posix()
    raw = _git(
        repo, ["ls-tree", "-rz", "--full-tree", head_oid, "--", prefix], budget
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
    """Capture a bounded point-in-time observation without fencing writers."""
    total_bytes = 0

    def file_identity(info: os.stat_result) -> tuple[int, ...]:
        return (
            info.st_dev, info.st_ino, stat.S_IFMT(info.st_mode),
            stat.S_IMODE(info.st_mode), info.st_nlink, info.st_size,
            info.st_mtime_ns, info.st_ctime_ns,
        )

    def directory_identity(info: os.stat_result) -> tuple[int, ...]:
        return (
            info.st_dev, info.st_ino, stat.S_IFMT(info.st_mode),
            stat.S_IMODE(info.st_mode), info.st_nlink,
            info.st_mtime_ns, info.st_ctime_ns,
        )

    def scan(
        directory_fd: int,
        relative_dir: PurePosixPath,
        depth: int,
        inventory: list[tuple[str, bool, bytes]],
        file_evidence: dict[str, tuple[int, ...]],
        directory_evidence: dict[str, tuple[int, ...]],
        *,
        reverse: bool,
    ) -> None:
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
            entries.sort(
                key=lambda entry: os.fsencode(entry.name), reverse=reverse
            )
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
                    opened_directory = os.fstat(child_fd)
                    if (
                        not stat.S_ISDIR(opened_directory.st_mode)
                        or directory_identity(opened_directory) != directory_identity(info)
                    ):
                        raise OwnershipError("unsafe managed project")
                    directory_evidence[relative.as_posix()] = directory_identity(
                        opened_directory
                    )
                    scan(
                        child_fd, relative, depth + 1, inventory,
                        file_evidence, directory_evidence,
                        reverse=reverse,
                    )
                    final_directory = os.fstat(child_fd)
                    current_directory = os.stat(
                        name, dir_fd=directory_fd, follow_symlinks=False
                    )
                    if (
                        directory_identity(final_directory) != directory_identity(opened_directory)
                        or directory_identity(current_directory) != directory_identity(opened_directory)
                    ):
                        raise OwnershipError("unsafe managed project")
                finally:
                    os.close(child_fd)
            elif stat.S_ISREG(info.st_mode):
                if (
                    len(inventory) >= 10_000
                    or info.st_size > 16 * 1024 * 1024
                    or info.st_nlink != 1
                ):
                    raise OwnershipError("managed project inventory limit exceeded")
                budget.add_file()
                if budget.external is not None:
                    budget.external.ensure_filesystem_bytes(info.st_size)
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
                    if (
                        not stat.S_ISREG(opened.st_mode)
                        or opened.st_nlink != 1
                        or file_identity(opened) != file_identity(info)
                    ):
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
                    final = os.fstat(descriptor)
                    current = os.stat(
                        name, dir_fd=directory_fd, follow_symlinks=False
                    )
                    if (
                        file_identity(final) != file_identity(opened)
                        or file_identity(current) != file_identity(opened)
                    ):
                        raise OwnershipError("unsafe managed project")
                finally:
                    os.close(descriptor)
                inventory.append(
                    (relative.as_posix(), bool(opened.st_mode & stat.S_IXUSR), b"".join(chunks))
                )
                file_evidence[relative.as_posix()] = file_identity(opened)
            else:
                raise OwnershipError("unsafe managed project object")

    root_identity = directory_identity(os.fstat(root_fd))
    forward: list[tuple[str, bool, bytes]] = []
    forward_files: dict[str, tuple[int, ...]] = {}
    forward_directories: dict[str, tuple[int, ...]] = {}
    scan(
        root_fd, PurePosixPath(), 0, forward,
        forward_files, forward_directories, reverse=False,
    )
    reverse_inventory: list[tuple[str, bool, bytes]] = []
    reverse_files: dict[str, tuple[int, ...]] = {}
    reverse_directories: dict[str, tuple[int, ...]] = {}
    scan(
        root_fd, PurePosixPath(), 0, reverse_inventory,
        reverse_files, reverse_directories, reverse=True,
    )
    if (
        directory_identity(os.fstat(root_fd)) != root_identity
        or sorted(forward) != sorted(reverse_inventory)
        or forward_files != reverse_files
        or forward_directories != reverse_directories
    ):
        raise OwnershipError("managed project changed during scan")

    swept_files: dict[str, tuple[int, ...]] = {}
    swept_directories: dict[str, tuple[int, ...]] = {}

    def metadata_sweep(
        directory_fd: int, relative_dir: PurePosixPath, depth: int
    ) -> None:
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
                relative = relative_dir / name
                _relative_path(relative.as_posix())
                info = entry.stat(follow_symlinks=False)
            except (OSError, UnicodeError, ValueError) as error:
                raise OwnershipError("unsafe managed project") from error
            path = relative.as_posix()
            if stat.S_ISDIR(info.st_mode):
                child_fd: int | None = None
                try:
                    child_fd = os.open(
                        name,
                        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                        dir_fd=directory_fd,
                    )
                    opened = os.fstat(child_fd)
                    expected = reverse_directories.get(path)
                    if (
                        expected is None
                        or directory_identity(info) != expected
                        or directory_identity(opened) != expected
                    ):
                        raise OwnershipError("managed project changed during scan")
                    swept_directories[path] = directory_identity(opened)
                    metadata_sweep(child_fd, relative, depth + 1)
                    current = os.stat(
                        name, dir_fd=directory_fd, follow_symlinks=False
                    )
                    if (
                        directory_identity(os.fstat(child_fd)) != expected
                        or directory_identity(current) != expected
                    ):
                        raise OwnershipError("managed project changed during scan")
                except OSError as error:
                    raise OwnershipError("unsafe managed project") from error
                finally:
                    if child_fd is not None:
                        os.close(child_fd)
            elif stat.S_ISREG(info.st_mode):
                budget.add_file()
                descriptor: int | None = None
                try:
                    descriptor = os.open(
                        name,
                        os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW,
                        dir_fd=directory_fd,
                    )
                    opened = os.fstat(descriptor)
                    expected = reverse_files.get(path)
                    if (
                        expected is None
                        or file_identity(info) != expected
                        or file_identity(opened) != expected
                    ):
                        raise OwnershipError("managed project changed during scan")
                    swept_files[path] = file_identity(opened)
                except OSError as error:
                    raise OwnershipError("unsafe managed project") from error
                finally:
                    if descriptor is not None:
                        os.close(descriptor)
            else:
                raise OwnershipError("unsafe managed project object")

    metadata_sweep(root_fd, PurePosixPath(), 0)
    if (
        directory_identity(os.fstat(root_fd)) != root_identity
        or swept_files != reverse_files
        or swept_directories != reverse_directories
    ):
        raise OwnershipError("managed project changed during scan")
    return forward


def _index_evidence(
    repo: Path | GitRepository, project_path: PurePosixPath, budget: GitBudget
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


def _require_project_index_unchanged(
    repo: Path | GitRepository,
    project_path: PurePosixPath,
    expected: bytes,
    budget: GitBudget,
) -> None:
    current = _git(
        repo,
        ["ls-files", "--stage", "-z", "--", project_path.as_posix()],
        budget,
    )
    if current != expected:
        raise OwnershipError("project index changed during scan")


def _index_namespace_evidence(
    repo: Path | GitRepository, budget: GitBudget
) -> tuple[bytes, dict[str, dict[str, IndexEntry]]]:
    """Inventory every regular index entry below the canonical namespace."""
    raw = _git(repo, ["ls-files", "--stage", "-z", "--", "projects"], budget)
    projects: dict[str, dict[str, IndexEntry]] = {}
    names_by_fold: dict[str, str] = {}
    paths_by_fold: dict[str, set[str]] = {}
    prefix = "projects/"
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
        if stage != 0 or mode not in {"100644", "100755"} or not full_path.startswith(prefix):
            raise OwnershipError("unsupported project namespace index")
        try:
            relative = _relative_path(full_path[len(prefix) :])
        except (UnicodeError, ValueError) as error:
            raise OwnershipError("unsafe project namespace index") from error
        if len(relative.parts) < 2:
            raise OwnershipError("unsafe project namespace index")
        name = relative.parts[0]
        if re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?", name) is None:
            raise OwnershipError("unsafe project namespace index")
        folded_name = name.casefold()
        prior_name = names_by_fold.setdefault(folded_name, name)
        if prior_name != name:
            raise OwnershipError("ambiguous project namespace index")
        project_relative = PurePosixPath(*relative.parts[1:]).as_posix()
        folded_path = project_relative.casefold()
        folded_paths = paths_by_fold.setdefault(name, set())
        if folded_path in folded_paths:
            raise OwnershipError("unsafe project index")
        folded_paths.add(folded_path)
        projects.setdefault(name, {})[project_relative] = IndexEntry(mode, object_id)
    return raw, projects


def _require_index_namespace_unchanged(
    repo: Path | GitRepository, expected: bytes, budget: GitBudget
) -> None:
    current = _git(repo, ["ls-files", "--stage", "-z", "--", "projects"], budget)
    if current != expected:
        raise OwnershipError("project index changed during scan")


def _index_inventory(
    repo: Path | GitRepository,
    entries: dict[str, IndexEntry],
    budget: GitBudget,
) -> list[tuple[str, bool, bytes]]:
    inventory: list[tuple[str, bool, bytes]] = []
    for relative, entry in sorted(entries.items(), key=lambda item: item[0].encode("utf-8")):
        try:
            size_raw = _git(repo, ["cat-file", "-s", entry.object_id], budget)
            blob_size = int(size_raw.strip())
        except (UnicodeError, ValueError) as error:
            raise GitError("invalid git object size") from error
        budget.add_blob(blob_size)
        content = _git(repo, ["cat-file", "blob", entry.object_id], budget)
        if len(content) != blob_size:
            raise GitError("invalid git blob output")
        inventory.append((relative, entry.mode == "100755", content))
    if not inventory:
        raise OwnershipError("project index has no regular files")
    return inventory


def _ignored_paths(
    repo: Path | GitRepository, project_path: PurePosixPath, budget: GitBudget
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


def _read_bounded_file_snapshot(
    path: Path, maximum: int, message: str, operation_budget: object | None = None,
) -> tuple[bytes, tuple[int, int, int, int, int, int, int]]:
    """Read one regular file once through a no-follow descriptor."""
    path = Path(path).absolute()
    parent_fd = _open_absolute_directory(path.parent, message)
    descriptor: int | None = None
    try:
        descriptor = os.open(
            path.name,
            os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW,
            dir_fd=parent_fd,
        )
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_size > maximum:
            raise OwnershipError(message)
        if operation_budget is not None:
            operation_budget.charge_file_operation()
            operation_budget.ensure_filesystem_bytes(info.st_size)
        chunks: list[bytes] = []
        remaining = maximum + 1
        while remaining:
            chunk = os.read(descriptor, min(65_536, remaining))
            if not chunk:
                break
            if operation_budget is not None:
                operation_budget.charge_filesystem_bytes(len(chunk))
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b"".join(chunks)
        if len(raw) > maximum:
            raise OwnershipError(message)
        after = os.fstat(descriptor)
        identity = (
            info.st_dev, info.st_ino, info.st_mode, info.st_nlink, info.st_size,
            info.st_mtime_ns, info.st_ctime_ns,
        )
        if identity != (
            after.st_dev, after.st_ino, after.st_mode, after.st_nlink, after.st_size,
            after.st_mtime_ns, after.st_ctime_ns,
        ):
            raise OwnershipError(message)
        return raw, identity
    except OSError as error:
        raise OwnershipError(message) from error
    finally:
        if descriptor is not None:
            os.close(descriptor)
        os.close(parent_fd)


def _read_bounded_file(
    path: Path, maximum: int, message: str, operation_budget: object | None = None,
) -> bytes:
    return _read_bounded_file_snapshot(path, maximum, message, operation_budget)[0]


@dataclass(frozen=True)
class CatalogAuthoritySnapshot:
    """Immutable catalog document and descriptor-bound template inventories."""

    document: bytes
    document_identity: tuple[int, int, int, int, int, int, int]
    catalog: BundledCatalog
    sources: tuple[
        tuple[str, str, str, tuple[tuple[str, bool, bytes], ...]], ...
    ]

    @classmethod
    def capture(
        cls, catalog_path: Path, source_root: Path,
        operation_budget: object | None = None,
    ) -> "CatalogAuthoritySnapshot":
        document, identity = _read_bounded_file_snapshot(
            catalog_path, MAX_MANIFEST_BYTES, "invalid bundled catalog",
            operation_budget,
        )
        root_fd: int | None = None
        try:
            root_fd = _open_absolute_directory(
                Path(source_root).absolute(), "invalid bundled catalog",
            )
            anchored_root = Path(f"/proc/self/fd/{root_fd}")
            catalog = BundledCatalog.from_json(
                document, anchored_root, operation_budget=operation_budget,
                source_root_descriptor=root_fd,
            )
            sources = []
            for entry in catalog.projects:
                template_fd: int | None = None
                try:
                    template_fd = _open_directory_at(
                        root_fd, PurePosixPath(entry.template_root).parts,
                        "invalid bundled catalog",
                    )
                    inventory = inventory_project_files(
                        Path(f"/proc/self/fd/{template_fd}"),
                        root_descriptor=template_fd,
                        operation_budget=operation_budget,
                    )
                    sources.append((
                        entry.catalog_project_id,
                        entry.catalog_project_version,
                        entry.catalog_project_digest,
                        tuple(
                            (item.path, item.executable, item.content)
                            for item in inventory
                        ),
                    ))
                finally:
                    if template_fd is not None:
                        os.close(template_fd)
            return cls(document, identity, catalog, tuple(sources))
        except ValidationError as error:
            raise OwnershipError("invalid bundled catalog") from error
        finally:
            if root_fd is not None:
                os.close(root_fd)

    def source_loader(self, _root: Path, entry: CatalogProject):
        from catalog.render import RenderedFile

        key = (
            entry.catalog_project_id,
            entry.catalog_project_version,
            entry.catalog_project_digest,
        )
        matches = [source for *candidate, source in self.sources if tuple(candidate) == key]
        if len(matches) != 1:
            raise ValidationError("catalog source inventory is unavailable")
        return tuple(RenderedFile(path, executable, content) for path, executable, content in matches[0])


def _known_hosts(raw: bytes) -> dict[str, tuple[str, ...]]:
    try:
        value = load_bounded_json(raw)
        if (
            not isinstance(value, dict)
            or set(value) != {"schema_version", "hosts"}
            or type(value["schema_version"]) is not int
            or value["schema_version"] != SCHEMA_VERSION
            or not isinstance(value["hosts"], dict)
            or not value["hosts"]
            or len(value["hosts"]) > MAX_PROJECTS
        ):
            raise ValueError
        result: dict[str, tuple[str, ...]] = {}
        assignments: set[str] = set()
        for host, projects in value["hosts"].items():
            if not isinstance(host, str) or not re.fullmatch(r"host_[0-9a-f]{32}", host):
                raise ValueError
            if not isinstance(projects, list) or len(projects) > MAX_PROJECTS:
                raise ValueError
            normalized: list[str] = []
            local: set[str] = set()
            for project in projects:
                name = _canonical_text(project, 64)
                if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?", name):
                    raise ValueError
                folded = name.casefold()
                if folded in local or folded in assignments:
                    raise ValueError
                local.add(folded)
                assignments.add(folded)
                normalized.append(name)
            result[host] = tuple(normalized)
        return result
    except (ValidationError, TypeError, ValueError) as error:
        raise OwnershipError("invalid known-host registry") from error


@dataclass(frozen=True)
class KnownHostsAuthoritySnapshot:
    """Immutable descriptor-captured known-host registry authority."""

    document: bytes
    document_identity: tuple[int, int, int, int, int, int, int]
    assignments: tuple[tuple[str, tuple[str, ...]], ...]

    @classmethod
    def capture(
        cls, known_hosts_path: Path, operation_budget: object | None = None,
    ) -> "KnownHostsAuthoritySnapshot":
        path = Path(known_hosts_path).absolute()
        parent_fd = _open_absolute_directory(
            path.parent, "invalid known-host registry",
        )
        descriptor: int | None = None
        try:
            observed = os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False)
            descriptor = os.open(
                path.name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW,
                dir_fd=parent_fd,
            )
            before = os.fstat(descriptor)
            identity = (
                before.st_dev, before.st_ino, before.st_mode, before.st_nlink,
                before.st_size, before.st_mtime_ns, before.st_ctime_ns,
            )
            observed_identity = (
                observed.st_dev, observed.st_ino, observed.st_mode, observed.st_nlink,
                observed.st_size, observed.st_mtime_ns, observed.st_ctime_ns,
            )
            if (identity != observed_identity or not stat.S_ISREG(before.st_mode)
                    or before.st_size > MAX_MANIFEST_BYTES):
                raise OwnershipError("invalid known-host registry")
            if operation_budget is not None:
                operation_budget.charge_file_operation()
                operation_budget.ensure_filesystem_bytes(before.st_size)
            chunks: list[bytes] = []
            remaining = MAX_MANIFEST_BYTES + 1
            while remaining:
                if operation_budget is not None:
                    operation_budget.check()
                chunk = os.read(descriptor, min(65_536, remaining))
                if not chunk:
                    break
                if operation_budget is not None:
                    operation_budget.charge_filesystem_bytes(len(chunk))
                chunks.append(chunk)
                remaining -= len(chunk)
            document = b"".join(chunks)
            after = os.fstat(descriptor)
            path_after = os.stat(
                path.name, dir_fd=parent_fd, follow_symlinks=False,
            )
            path_identity = (
                path_after.st_dev, path_after.st_ino, path_after.st_mode,
                path_after.st_nlink, path_after.st_size, path_after.st_mtime_ns,
                path_after.st_ctime_ns,
            )
            after_identity = (
                after.st_dev, after.st_ino, after.st_mode, after.st_nlink,
                after.st_size, after.st_mtime_ns, after.st_ctime_ns,
            )
            if (len(document) > MAX_MANIFEST_BYTES or identity != after_identity
                    or identity != path_identity):
                raise OwnershipError("invalid known-host registry")
            known = _known_hosts(document)
            verify_parent_fd = _open_absolute_directory(
                path.parent, "invalid known-host registry",
            )
            try:
                path_now = os.stat(
                    path.name, dir_fd=verify_parent_fd, follow_symlinks=False,
                )
                current_identity = (
                    path_now.st_dev, path_now.st_ino, path_now.st_mode,
                    path_now.st_nlink, path_now.st_size, path_now.st_mtime_ns,
                    path_now.st_ctime_ns,
                )
                if current_identity != identity:
                    raise OwnershipError("invalid known-host registry")
                if operation_budget is not None:
                    operation_budget.charge_durable_inspection()
            finally:
                os.close(verify_parent_fd)
            return cls(
                document, identity,
                tuple((host, known[host]) for host in sorted(known)),
            )
        except OSError as error:
            raise OwnershipError("invalid known-host registry") from error
        finally:
            if descriptor is not None:
                os.close(descriptor)
            os.close(parent_fd)

    def mapping(self) -> dict[str, tuple[str, ...]]:
        return dict(self.assignments)


def _resolve_head(repo: Path | GitRepository, budget: GitBudget) -> str:
    try:
        head_oid = _git(
            repo, ["rev-parse", "--verify", "HEAD^{commit}"], budget
        ).decode("ascii").strip()
    except UnicodeDecodeError as error:
        raise GitError("invalid HEAD identity") from error
    if re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", head_oid) is None:
        raise GitError("invalid HEAD identity")
    return head_oid


def _require_head_unchanged(
    repo: Path | GitRepository, expected: str, budget: GitBudget
) -> None:
    if _resolve_head(repo, budget) != expected:
        raise OwnershipError("HEAD changed during scan")


def _head_project_names(
    repo: Path | GitRepository, head_oid: str, budget: GitBudget
) -> set[str]:
    root = _git(repo, ["ls-tree", "-z", "--full-tree", head_oid, "--", "projects"], budget)
    root_records = [record for record in root.split(b"\0") if record]
    if not root_records:
        return set()
    if len(root_records) != 1:
        raise GitError("invalid git tree output")
    try:
        root_metadata, root_path = root_records[0].split(b"\t", 1)
        root_mode, root_kind, _root_id = root_metadata.split(b" ", 2)
    except ValueError as error:
        raise GitError("invalid git tree output") from error
    if root_path != b"projects" or root_mode != b"040000" or root_kind != b"tree":
        raise OwnershipError("unsupported project namespace object")
    raw = _git(repo, ["ls-tree", "-z", f"{head_oid}:projects"], budget)
    names: set[str] = set()
    folded: set[str] = set()
    for record in raw.split(b"\0"):
        if not record:
            continue
        try:
            metadata, encoded_name = record.split(b"\t", 1)
            mode, kind, _object_id = metadata.split(b" ", 2)
            name = encoded_name.decode("utf-8")
        except (UnicodeDecodeError, ValueError) as error:
            raise GitError("invalid git tree output") from error
        if mode != b"040000" or kind != b"tree":
            raise OwnershipError("unsupported project namespace object")
        _relative_path(name, allow_depth=1)
        if name.casefold() in folded:
            raise OwnershipError("ambiguous project namespace")
        folded.add(name.casefold())
        names.add(name)
    return names


def _filesystem_project_names(projects_fd: int, budget: FsBudget) -> tuple[set[str], list[str]]:
    names: set[str] = set()
    invalid: list[str] = []
    folded: set[str] = set()
    try:
        with os.scandir(projects_fd) as iterator:
            for entry in iterator:
                budget.add_entry()
                if len(names) + len(invalid) >= MAX_PROJECTS:
                    raise OwnershipError("project namespace limit exceeded")
                encoded = os.fsencode(entry.name)
                redacted = "invalid-project-" + hashlib.sha256(encoded).hexdigest()[:12]
                try:
                    name = _canonical_text(entry.name, 64)
                    _relative_path(name, allow_depth=1)
                    info = entry.stat(follow_symlinks=False)
                    if not stat.S_ISDIR(info.st_mode) or name.casefold() in folded:
                        raise ValueError
                    folded.add(name.casefold())
                    names.add(name)
                except (OSError, UnicodeError, ValueError):
                    invalid.append(redacted)
    except OSError as error:
        raise OwnershipError("unsafe project namespace") from error
    return names, invalid


def _materialize_head_projects(
    inventories: dict[str, list[tuple[str, bool, bytes]]],
    operation_budget: object | None = None,
) -> tempfile.TemporaryDirectory:
    temporary = tempfile.TemporaryDirectory(prefix="wildstone-ownership-head-")
    try:
        root = Path(temporary.name) / "projects"
        if operation_budget is not None:
            operation_budget.charge_namespace_entry()
        root.mkdir(mode=0o700)
        for name, inventory in inventories.items():
            project = root / name
            if operation_budget is not None:
                operation_budget.charge_namespace_entry()
            project.mkdir(mode=0o700)
            for relative, executable, content in inventory:
                destination = project.joinpath(*PurePosixPath(relative).parts)
                destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                if operation_budget is not None:
                    operation_budget.charge_file_operation()
                    operation_budget.ensure_filesystem_bytes(len(content))
                    operation_budget.charge_namespace_entry()
                descriptor = os.open(
                    destination,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                    0o700 if executable else 0o600,
                )
                try:
                    with os.fdopen(descriptor, "wb", closefd=True) as stream:
                        written = stream.write(content)
                        if operation_budget is not None:
                            operation_budget.charge_filesystem_bytes(written)
                    descriptor = -1
                finally:
                    if descriptor >= 0:
                        os.close(descriptor)
        return temporary
    except Exception:
        temporary.cleanup()
        raise


def _record(name: str) -> dict:
    return {
        "catalog": None,
        "changes": [],
        "designated_host": None,
        "desired_configuration_sha256": None,
        "name": name,
        "observed_sha256": None,
        "ownership": None,
        "relative_path": f"projects/{name}",
        "service_id": None,
        "state": "invalid",
    }


def _catalog_output(metadata: ProjectMetadata) -> dict | None:
    if metadata.catalog is None:
        return None
    return {
        "id": metadata.catalog.id,
        "version": metadata.catalog.version,
        "digest": metadata.catalog.digest,
    }


def build_report(
    repo: Path | GitRepository,
    catalog_path: Path,
    known_hosts_path: Path | None,
    host_id: str,
    operation_budget: object | None = None,
    catalog_authority: CatalogAuthoritySnapshot | None = None,
    known_hosts_authority: KnownHostsAuthoritySnapshot | None = None,
) -> tuple[dict, int]:
    """Build a bounded report for the canonical projects namespace."""
    git_window = (
        GIT_TOTAL_SECONDS if operation_budget is None
        else operation_budget.remaining_seconds(GIT_TOTAL_SECONDS)
    )
    fs_window = (
        FS_TOTAL_SECONDS if operation_budget is None
        else operation_budget.remaining_seconds(FS_TOTAL_SECONDS)
    )
    git_budget = GitBudget(time.monotonic() + git_window, operation_budget)
    fs_budget = FsBudget(time.monotonic() + fs_window, operation_budget)
    supplied_repository = repo if isinstance(repo, GitRepository) else None
    repo = supplied_repository.path.absolute() if supplied_repository else Path(repo).absolute()
    catalog_path = Path(catalog_path).absolute()
    if known_hosts_authority is None:
        known_hosts_path = Path(known_hosts_path).absolute()
    elif type(known_hosts_authority) is not KnownHostsAuthoritySnapshot:
        raise OwnershipError("invalid known-host registry")
    repo_fd: int | None = None
    projects_fd: int | None = None
    head_snapshot: tempfile.TemporaryDirectory | None = None
    try:
        repo_fd = supplied_repository.fd if supplied_repository else _open_absolute_directory(repo, "unsafe repository")
        repo_identity = _repository_identity(os.fstat(repo_fd))
        git_repo = supplied_repository or GitRepository(repo, repo_fd)
        if supplied_repository is None:
            _require_repository_path_unchanged(repo, repo_identity)
            _reject_symlink_components(repo)
        _validate_repository(git_repo, git_budget)
        head_oid = _resolve_head(git_repo, git_budget)

        if known_hosts_authority is None:
            known_hosts_authority = KnownHostsAuthoritySnapshot.capture(
                known_hosts_path, operation_budget,
            )
        known = known_hosts_authority.mapping()
        if operation_budget is not None:
            operation_budget.charge_durable_inspection()
        observing_valid = (
            isinstance(host_id, str)
            and re.fullmatch(r"host_[0-9a-f]{32}", host_id) is not None
            and host_id in known
        )
        if not observing_valid:
            raise OwnershipError("observing host is invalid or unenrolled")
        if catalog_authority is None:
            catalog_authority = CatalogAuthoritySnapshot.capture(
                catalog_path, catalog_path.parent, operation_budget,
            )
        elif type(catalog_authority) is not CatalogAuthoritySnapshot:
            raise OwnershipError("invalid bundled catalog")
        catalog = catalog_authority.catalog
        catalog_entries = {
            (item.catalog_project_id, item.catalog_project_version, item.catalog_project_digest): item
            for item in catalog.projects
        }
        _require_head_unchanged(git_repo, head_oid, git_budget)

        projects_fd = _open_directory_at(repo_fd, ("projects",), "unsafe project namespace")
        projects_identity = os.fstat(projects_fd)
        index_namespace_raw, index_projects = _index_namespace_evidence(git_repo, git_budget)
        head_names = _head_project_names(git_repo, head_oid, git_budget)
        _require_head_unchanged(git_repo, head_oid, git_budget)
        _require_index_namespace_unchanged(git_repo, index_namespace_raw, git_budget)
        filesystem_error = False
        try:
            filesystem_names, invalid_names = _filesystem_project_names(projects_fd, fs_budget)
        except OwnershipError:
            filesystem_names, invalid_names = set(), []
            filesystem_error = True
        _require_head_unchanged(git_repo, head_oid, git_budget)
        _require_index_namespace_unchanged(git_repo, index_namespace_raw, git_budget)
        all_names = sorted(
            head_names | filesystem_names | set(index_projects),
            key=lambda item: item.encode("utf-8"),
        )
        if len(all_names) + len(invalid_names) > MAX_PROJECTS:
            raise OwnershipError("project namespace limit exceeded")

        committed_inventories: dict[str, list[tuple[str, bool, bytes]]] = {}
        index_candidate_inventories: dict[str, list[tuple[str, bool, bytes]]] = {}
        inventory_errors: set[str] = set()
        for name in sorted(head_names):
            try:
                committed_inventories[name] = _head_inventory(
                    git_repo, head_oid, PurePosixPath("projects") / name, git_budget
                )
                _require_head_unchanged(git_repo, head_oid, git_budget)
                _require_index_namespace_unchanged(
                    git_repo, index_namespace_raw, git_budget
                )
            except OwnershipError:
                committed_inventories[name] = []
                inventory_errors.add(name)
        for name in sorted(set(index_projects) - head_names - filesystem_names):
            try:
                index_candidate_inventories[name] = _index_inventory(
                    git_repo, index_projects[name], git_budget
                )
                _require_index_namespace_unchanged(
                    git_repo, index_namespace_raw, git_budget
                )
            except OwnershipError:
                index_candidate_inventories[name] = []
                inventory_errors.add(name)
        snapshot_inventories = {
            **committed_inventories, **index_candidate_inventories
        }
        head_snapshot = _materialize_head_projects(
            snapshot_inventories, operation_budget,
        )
        snapshot_projects = Path(head_snapshot.name) / "projects"

        records: list[dict] = []
        identities: dict[str, tuple[int, int]] = {}
        worktree_snapshots: dict[str, list[tuple[str, bool, bytes]]] = {}
        classification_inputs: dict[str, StateInput] = {}
        service_records: dict[str, list[dict]] = {}
        any_changed = False
        any_invalid = bool(invalid_names) or filesystem_error or bool(inventory_errors)

        def invalidate_record(record: dict) -> None:
            classification_inputs.pop(record["relative_path"], None)
            record["changes"] = []
            record["observed_sha256"] = None
            record["state"] = "invalid"

        for name in all_names:
            record = _record(name)
            records.append(record)
            project_path = PurePosixPath("projects") / name
            committed = committed_inventories.get(name)
            project_fd: int | None = None
            try:
                if filesystem_error or name in inventory_errors:
                    raise OwnershipError("project observation unavailable")
                if committed is not None:
                    metadata_items = [item for item in committed if item[0] == "project.metadata.json"]
                    if len(metadata_items) != 1:
                        raise OwnershipError("project metadata is missing")
                    metadata = ProjectMetadata.from_json(
                        metadata_items[0][2], snapshot_projects / name, known,
                        operation_budget=operation_budget,
                    )
                    if metadata.project_name != name:
                        raise OwnershipError("project metadata name mismatch")
                    definitions = [item for item in committed if item[0] != "project.metadata.json"]
                    head_digest = canonical_project_digest(definitions)
                    if metadata.desired_configuration_sha256 != head_digest:
                        raise OwnershipError("project metadata digest mismatch")
                else:
                    if name in filesystem_names:
                        project_fd = _open_directory_at(
                            projects_fd, (name,), "unsafe canonical project"
                        )
                        identities[name] = (
                            os.fstat(project_fd).st_dev, os.fstat(project_fd).st_ino
                        )
                        candidate_inventory = _worktree_inventory_fd(project_fd, fs_budget)
                        worktree_snapshots[name] = candidate_inventory
                        metadata_root = repo / "projects" / name
                    elif name in index_candidate_inventories:
                        candidate_inventory = index_candidate_inventories[name]
                        metadata_root = snapshot_projects / name
                    else:
                        raise OwnershipError("project observation unavailable")
                    _require_index_namespace_unchanged(
                        git_repo, index_namespace_raw, git_budget
                    )
                    metadata_items = [
                        item for item in candidate_inventory if item[0] == "project.metadata.json"
                    ]
                    if len(metadata_items) != 1:
                        raise OwnershipError("project metadata is missing")
                    metadata = ProjectMetadata.from_json(
                        metadata_items[0][2], metadata_root, known,
                        operation_budget=operation_budget,
                    )
                    definitions = [
                        item for item in candidate_inventory if item[0] != "project.metadata.json"
                    ]
                    candidate_digest = canonical_project_digest(definitions)
                    if metadata.desired_configuration_sha256 != candidate_digest:
                        raise OwnershipError("project metadata digest mismatch")
                    head_digest = None

                record.update({
                    "catalog": _catalog_output(metadata),
                    "designated_host": metadata.designated_host,
                    "desired_configuration_sha256": metadata.desired_configuration_sha256,
                    "name": metadata.project_name,
                    "ownership": "catalog-project" if metadata.catalog else "custom-project",
                    "service_id": metadata.service_id,
                })
                service_records.setdefault(metadata.service_id, []).append(record)
                if metadata.designated_host != host_id:
                    raise OwnershipError("observing host is invalid or unassigned")

                provenance = None
                catalog_resolves = False
                catalog_desired = None
                if metadata.catalog is not None:
                    provenance = CatalogProvenance(
                        metadata.catalog.id, metadata.catalog.version, metadata.catalog.digest
                    )
                    entry = catalog_entries.get(
                        (metadata.catalog.id, metadata.catalog.version, metadata.catalog.digest)
                    )
                    if entry is None:
                        raise OwnershipError("unknown catalog provenance")
                    from catalog.render import RenderBindings, render_catalog_project
                    try:
                        render_bindings = RenderBindings(
                            metadata.service_id, metadata.designated_host
                        )
                        if metadata.installation is not None:
                            selections = tuple(
                                (item.id, item.source)
                                for item in (*metadata.persistent_storage, *metadata.required_mounts)
                            )
                            models = [item[2] for item in definitions if item[0] == "compose.rendered.json"]
                            if len(models) != 1:
                                raise ValidationError("normalized Compose model is required")
                            model = load_bounded_json(models[0])
                            timezones = {
                                service.get("environment", {}).get("TZ")
                                for service in model.get("services", {}).values()
                                if isinstance(service, dict)
                                and isinstance(service.get("environment"), dict)
                                and type(service["environment"].get("TZ")) is str
                            }
                            if len(timezones) != 1:
                                raise ValidationError("reviewed timezone is required")
                            render_bindings = RenderBindings(
                                metadata.service_id,
                                metadata.designated_host,
                                selections,
                                timezones.pop(),
                            )
                        rendered = render_catalog_project(
                            entry,
                            render_bindings,
                            Path("/"),
                            source_loader=catalog_authority.source_loader,
                            operation_budget=operation_budget,
                        )
                    except ValidationError as error:
                        raise OwnershipError("catalog provenance cannot be rendered") from error
                    catalog_resolves = True
                    catalog_desired = rendered.desired_configuration_sha256

                if committed is None:
                    _require_head_unchanged(git_repo, head_oid, git_budget)
                    _require_index_namespace_unchanged(
                        git_repo, index_namespace_raw, git_budget
                    )
                    classification_inputs[record["relative_path"]] = StateInput(
                        head_present=False,
                        head_valid=False,
                        candidate_differs=True,
                        catalog_provenance=provenance,
                        catalog_resolves=catalog_resolves,
                        metadata_digest=None,
                        head_digest=None,
                        catalog_desired_digest=catalog_desired,
                    )
                    record["observed_sha256"] = candidate_digest
                    continue

                index_raw, index_entries = _index_evidence(
                    git_repo, project_path, git_budget
                )
                _require_index_namespace_unchanged(
                    git_repo, index_namespace_raw, git_budget
                )
                worktree: list[tuple[str, bool, bytes]] = []
                observed_digest: str | None = None
                if name in filesystem_names:
                    project_fd = _open_directory_at(
                        projects_fd, (name,), "unsafe canonical project"
                    )
                    info = os.fstat(project_fd)
                    identities[name] = (info.st_dev, info.st_ino)
                    worktree = _worktree_inventory_fd(project_fd, fs_budget)
                    worktree_snapshots[name] = worktree
                    observed_digest = canonical_project_digest(
                        item for item in worktree if item[0] != "project.metadata.json"
                    )
                index_raw_after, _ = _index_evidence(
                    git_repo, project_path, git_budget
                )
                if index_raw_after != index_raw:
                    raise OwnershipError("project index changed during scan")
                _require_index_namespace_unchanged(
                    git_repo, index_namespace_raw, git_budget
                )
                ignored = _ignored_paths(git_repo, project_path, git_budget)
                _require_head_unchanged(git_repo, head_oid, git_budget)
                _require_project_index_unchanged(
                    git_repo, project_path, index_raw, git_budget
                )
                _require_index_namespace_unchanged(
                    git_repo, index_namespace_raw, git_budget
                )
                changes = _derive_changes(
                    project_path, committed, index_entries, worktree, ignored, git_budget
                )
                candidate_differs = bool(changes) or observed_digest != head_digest
                _require_head_unchanged(git_repo, head_oid, git_budget)
                _require_project_index_unchanged(
                    git_repo, project_path, index_raw, git_budget
                )
                _require_index_namespace_unchanged(
                    git_repo, index_namespace_raw, git_budget
                )
                classification_inputs[record["relative_path"]] = StateInput(
                    head_present=True,
                    head_valid=True,
                    candidate_differs=candidate_differs,
                    catalog_provenance=provenance,
                    catalog_resolves=catalog_resolves,
                    metadata_digest=metadata.desired_configuration_sha256,
                    head_digest=head_digest,
                    catalog_desired_digest=catalog_desired,
                )
                record["changes"] = changes
                record["observed_sha256"] = observed_digest
            except (OSError, OwnershipError, ValidationError, UnicodeError, ValueError):
                invalidate_record(record)
                any_invalid = True
            finally:
                if project_fd is not None:
                    os.close(project_fd)

        for redacted in invalid_names:
            records.append(_record(redacted))

        for duplicates in service_records.values():
            if len(duplicates) > 1:
                any_invalid = True
                for record in duplicates:
                    invalidate_record(record)

        namespace_fd: int | None = None
        try:
            namespace_fd = _open_directory_at(
                repo_fd, ("projects",), "unsafe project namespace"
            )
            current = os.fstat(namespace_fd)
            if (current.st_dev, current.st_ino) != (
                projects_identity.st_dev, projects_identity.st_ino
            ):
                raise OwnershipError("project namespace changed")
            for name, expected in identities.items():
                verification_fd: int | None = None
                try:
                    verification_fd = _open_directory_at(
                        namespace_fd, (name,), "unsafe canonical project"
                    )
                    info = os.fstat(verification_fd)
                    if (info.st_dev, info.st_ino) != expected:
                        raise OwnershipError("project namespace changed")
                except (OSError, OwnershipError):
                    any_invalid = True
                    for record in records:
                        if record["relative_path"] == f"projects/{name}":
                            invalidate_record(record)
                finally:
                    if verification_fd is not None:
                        os.close(verification_fd)
        except (OSError, OwnershipError):
            any_invalid = True
            for record in records:
                invalidate_record(record)
        finally:
            if namespace_fd is not None:
                os.close(namespace_fd)

        try:
            final_names, final_invalid_names = _filesystem_project_names(
                projects_fd, fs_budget
            )
            if (
                final_names != filesystem_names
                or final_invalid_names != invalid_names
            ):
                raise OwnershipError("project namespace changed")
        except (OSError, OwnershipError):
            any_invalid = True
            for record in records:
                invalidate_record(record)

        for name, expected_snapshot in worktree_snapshots.items():
            verification_fd: int | None = None
            final_fd: int | None = None
            try:
                verification_fd = _open_directory_at(
                    projects_fd, (name,), "unsafe canonical project"
                )
                info = os.fstat(verification_fd)
                if (info.st_dev, info.st_ino) != identities[name]:
                    raise OwnershipError("project namespace changed")
                current_snapshot = _worktree_inventory_fd(
                    verification_fd, fs_budget
                )
                if current_snapshot != expected_snapshot:
                    raise OwnershipError("project worktree changed during scan")
                final_fd = _open_directory_at(
                    projects_fd, (name,), "unsafe canonical project"
                )
                final_info = os.fstat(final_fd)
                if (final_info.st_dev, final_info.st_ino) != identities[name]:
                    raise OwnershipError("project namespace changed")
            except (OSError, OwnershipError):
                any_invalid = True
                for record in records:
                    if record["relative_path"] == f"projects/{name}":
                        invalidate_record(record)
            finally:
                if final_fd is not None:
                    os.close(final_fd)
                if verification_fd is not None:
                    os.close(verification_fd)

        try:
            final_names, final_invalid_names = _filesystem_project_names(
                projects_fd, fs_budget
            )
            if (
                final_names != filesystem_names
                or final_invalid_names != invalid_names
            ):
                raise OwnershipError("project namespace changed")
        except (OSError, OwnershipError):
            any_invalid = True
            for record in records:
                invalidate_record(record)

        final_namespace_fd: int | None = None
        try:
            final_namespace_fd = _open_directory_at(
                repo_fd, ("projects",), "unsafe project namespace"
            )
            final_namespace = os.fstat(final_namespace_fd)
            if (final_namespace.st_dev, final_namespace.st_ino) != (
                projects_identity.st_dev, projects_identity.st_ino
            ):
                raise OwnershipError("project namespace changed")
        except (OSError, OwnershipError):
            any_invalid = True
            for record in records:
                invalidate_record(record)
        finally:
            if final_namespace_fd is not None:
                os.close(final_namespace_fd)

        if supplied_repository is None:
            try:
                _require_repository_path_unchanged(repo, repo_identity)
            except OwnershipError:
                any_invalid = True
                for record in records:
                    invalidate_record(record)

        try:
            _require_head_unchanged(git_repo, head_oid, git_budget)
            _require_index_namespace_unchanged(
                git_repo, index_namespace_raw, git_budget
            )
        except OwnershipError:
            any_invalid = True
            for record in records:
                invalidate_record(record)

        for record in records:
            state_input = classification_inputs.get(record["relative_path"])
            if state_input is None:
                continue
            if operation_budget is not None:
                operation_budget.charge_durable_inspection()
            state = classify_state(state_input)
            record["state"] = state.value
            if state is StateResult.INVALID:
                invalidate_record(record)
                any_invalid = True
            elif state in {
                StateResult.PENDING, StateResult.DIRTY, StateResult.MODIFIED
            }:
                any_changed = True

        if supplied_repository is None:
            try:
                _require_repository_path_unchanged(repo, repo_identity)
            except OwnershipError:
                any_invalid = True
                for record in records:
                    invalidate_record(record)

        records.sort(key=lambda item: item["relative_path"].encode("utf-8"))
        if any_invalid:
            return {"projects": records, "result": "invalid", "schema_version": SCHEMA_VERSION}, 2
        if any_changed:
            return {"projects": records, "result": "modified", "schema_version": SCHEMA_VERSION}, 1
        return {"projects": records, "result": "clean", "schema_version": SCHEMA_VERSION}, 0
    except (OSError, OwnershipError, ValidationError) as error:
        if isinstance(error, OwnershipError):
            raise
        raise OwnershipError("ownership status failed") from error
    finally:
        if head_snapshot is not None:
            head_snapshot.cleanup()
        if projects_fd is not None:
            os.close(projects_fd)
        if repo_fd is not None and supplied_repository is None:
            os.close(repo_fd)


def main(argv: list[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if len(arguments) != 9 or arguments[0] != "status":
        print("invalid ownership command", file=sys.stderr)
        return 2
    values: dict[str, str] = {}
    remaining = arguments[1:]
    allowed = {"--repo", "--catalog", "--known-hosts", "--host-id"}
    for index in range(0, len(remaining), 2):
        option = remaining[index]
        if option not in allowed or option in values:
            print("invalid ownership command", file=sys.stderr)
            return 2
        values[option] = remaining[index + 1]
    if set(values) != allowed:
        print("invalid ownership command", file=sys.stderr)
        return 2
    try:
        report, exit_code = build_report(
            Path(values["--repo"]),
            Path(values["--catalog"]),
            Path(values["--known-hosts"]),
            values["--host-id"],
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
