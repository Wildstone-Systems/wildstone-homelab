"""Bounded host-side catalog publication commands."""

from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import os
import stat
import sys
import tempfile
import threading
import time
import weakref
from pathlib import Path

from catalog.publication import (
    ActionIntent, CatalogResetSource, CustodyAction, GitResetSource,
    PrivateDiffEvidence, Publication, PublicationRecoveryRequired,
    PublicationRequest, RecoveryRequest, ResetRequest,
)
from catalog.schema import CatalogReference, MAX_PROJECT_FILE_BYTES

# ``platform`` is also a repository directory, so load the approved reporter
# through publication's descriptor-neutral module loader rather than importing a
# second classifier.
from catalog import publication as publication_module


_ERROR = "catalog command refused"
_SOURCE_RECOVERY_ERROR = "catalog source preparation recovery required"
_COMMON = {"--repo", "--catalog", "--known-hosts", "--host"}
_PREPARE_SOURCE = {
    "--repo", "--source", "--allowlist", "--metadata-contract", "--project",
    "--service-id", "--host",
}
_PREPARE = _COMMON | {
    "--project", "--private-root", "--source", "--allowlist",
    "--service-id", "--catalog-source-root", "--action",
}
_ADOPT = {"--adopt-source", "--diff-evidence", "--diff-sha256"}
_RECOVER = _COMMON | {"--project", "--private-root"}
_CATALOG_TUPLE = {"--catalog-id", "--catalog-version", "--catalog-digest"}
_RESET_BASE = _COMMON | {
    "--project", "--private-root", "--service-id", "--catalog-source-root",
    "--private-diff-root",
}
_RESET_REVIEW = {"--diff-evidence", "--diff-sha256"}
_RESET_GIT = {"--reset-commit"}
_HELP = {
    None: "usage: python3 -m catalog <prepare-source|prepare|publish|reset-prepare|reset|recover|status> [exact options]",
    "prepare-source": "usage: python3 -m catalog prepare-source --repo PATH --source PATH --allowlist PATH --metadata-contract PATH --project NAME --service-id ID --host ID",
    "prepare": "usage: python3 -m catalog prepare --repo PATH --catalog PATH --known-hosts PATH --host ID --project NAME --private-root PATH --source PATH --allowlist PATH --service-id ID --catalog-source-root PATH; action: [--action publish] | --action adopt --adopt-source LABEL --diff-evidence PATH --diff-sha256 SHA256; optional catalog: --catalog-id ID --catalog-version VERSION --catalog-digest SHA256",
    "publish": "usage: python3 -m catalog publish --repo PATH --catalog PATH --known-hosts PATH --host ID --project NAME --private-root PATH --source PATH --allowlist PATH --service-id ID --catalog-source-root PATH; action: [--action publish] | --action adopt --adopt-source LABEL --diff-evidence PATH --diff-sha256 SHA256; optional catalog: --catalog-id ID --catalog-version VERSION --catalog-digest SHA256",
    "reset-prepare": "usage: python3 -m catalog reset-prepare --repo PATH --catalog PATH --known-hosts PATH --host ID --project NAME --private-root PATH --service-id ID --catalog-source-root PATH --private-diff-root PATH; source: --reset-commit OID | --catalog-id ID --catalog-version VERSION --catalog-digest SHA256",
    "reset": "usage: python3 -m catalog reset --repo PATH --catalog PATH --known-hosts PATH --host ID --project NAME --private-root PATH --service-id ID --catalog-source-root PATH --private-diff-root PATH; source: --reset-commit OID | --catalog-id ID --catalog-version VERSION --catalog-digest SHA256; review: --diff-evidence PATH --diff-sha256 SHA256",
    "recover": "usage: python3 -m catalog recover --repo PATH --catalog PATH --known-hosts PATH --host ID --project NAME --private-root PATH",
    "status": "usage: python3 -m catalog status --repo PATH --catalog PATH --known-hosts PATH --host ID",
}


def _parse(arguments: list[str], allowed: set[str]) -> dict[str, str]:
    if len(arguments) != 2 * len(allowed):
        raise ValueError
    values: dict[str, str] = {}
    for index in range(0, len(arguments), 2):
        option = arguments[index]
        value = arguments[index + 1]
        if (
            type(option) is not str
            or type(value) is not str
            or option not in allowed
            or option in values
            or not value
            or value.startswith("-")
            or "\x00" in value
        ):
            raise ValueError
        values[option] = value
    if set(values) != allowed:
        raise ValueError
    return values


def _json(value: object) -> None:
    print(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False))


def _known_hosts(path: Path) -> dict[str, tuple[str, ...]]:
    raw = publication_module.ownership._read_bounded_file(
        path, publication_module.ownership.MAX_MANIFEST_BYTES, "invalid known-host registry",
    )
    return publication_module.ownership._known_hosts(raw)


SOURCE_PREPARATION_FAULT_BOUNDARIES = tuple(
    f"{artifact}_{boundary}"
    for artifact in ("rendered", "metadata", "allowlist")
    for boundary in ("temp_write", "temp_fsync", "install", "dir_fsync")
)


class SourcePreparationRecoveryRequired(RuntimeError):
    """Source evidence was retained because safe cleanup/durability is ambiguous."""


_OPEN_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0)
_OPEN_REGULAR = os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0)


def _open_absolute_directory(path: Path) -> int:
    absolute = Path(os.path.abspath(path))
    if not absolute.is_absolute():
        raise ValueError
    descriptor = os.open("/", _OPEN_DIRECTORY)
    try:
        for component in absolute.parts[1:]:
            if component in {"", ".", ".."}:
                raise ValueError
            child = os.open(component, _OPEN_DIRECTORY, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def _bounded_entry_names(directory_fd: int, maximum: int) -> tuple[str, ...]:
    names: list[str] = []
    with os.scandir(directory_fd) as entries:
        for entry in entries:
            if len(names) >= maximum:
                raise ValueError
            if type(entry.name) is not str or not entry.name:
                raise ValueError
            names.append(entry.name)
    return tuple(names)


def _chain_stable_identity(info: os.stat_result) -> tuple[int, ...]:
    return (
        info.st_dev, info.st_ino, stat.S_IFMT(info.st_mode),
        stat.S_IMODE(info.st_mode), info.st_uid, info.st_nlink,
    )


class _DirectoryChainGuard:
    """Retain and revalidate every no-follow directory component."""

    def __init__(self, path: Path, *, stable_only: bool = False) -> None:
        self.path = path
        self.descriptors: list[int] = []
        self.names = list(path.parts[1:])
        self.closed = False
        self.stable_only = stable_only
        try:
            current = os.open("/", _OPEN_DIRECTORY)
            self.descriptors.append(current)
            for name in self.names:
                current = os.open(name, _OPEN_DIRECTORY, dir_fd=current)
                self.descriptors.append(current)
            self.stable = [
                _chain_stable_identity(os.fstat(descriptor))
                for descriptor in self.descriptors
            ]
            self.full = [_identity(os.fstat(descriptor)) for descriptor in self.descriptors]
            self.identity_start = len(self.descriptors) - 1
            self.full_start = (
                len(self.descriptors) if stable_only else self.identity_start
            )
            self.revalidate()
        except BaseException:
            self.close()
            raise

    @property
    def descriptor(self) -> int:
        if self.closed:
            raise SourcePreparationRecoveryRequired
        return self.descriptors[-1]

    def _stable_matches(self, index: int, observed: tuple[int, ...]) -> bool:
        expected = self.stable[index]
        if index < self.identity_start:
            return observed[:-1] == expected[:-1]
        return observed == expected

    def revalidate(self, *, allow_full_identity: tuple[int, ...] | None = None) -> None:
        if self.closed:
            raise SourcePreparationRecoveryRequired
        try:
            for index, descriptor in enumerate(self.descriptors):
                retained = os.fstat(descriptor)
                if not self._stable_matches(index, _chain_stable_identity(retained)):
                    raise SourcePreparationRecoveryRequired
                if (
                    index >= self.full_start
                    and self.stable[index] != allow_full_identity
                    and _identity(retained) != self.full[index]
                ):
                    raise SourcePreparationRecoveryRequired
                if index:
                    visible = os.stat(
                        self.names[index - 1], dir_fd=self.descriptors[index - 1],
                        follow_symlinks=False,
                    )
                    if not self._stable_matches(index, _chain_stable_identity(visible)):
                        raise SourcePreparationRecoveryRequired
                    if (
                        index >= self.full_start
                        and self.stable[index] != allow_full_identity
                        and _identity(visible) != self.full[index]
                    ):
                        raise SourcePreparationRecoveryRequired
        except SourcePreparationRecoveryRequired:
            raise
        except BaseException as error:
            raise SourcePreparationRecoveryRequired from error

    def refresh_after_owned_namespace_change(self, identity: tuple[int, ...]) -> None:
        self.revalidate(allow_full_identity=identity)
        matched = False
        for index, stable in enumerate(self.stable):
            if stable != identity:
                continue
            matched = True
            retained = os.fstat(self.descriptors[index])
            if index:
                visible = os.stat(
                    self.names[index - 1], dir_fd=self.descriptors[index - 1],
                    follow_symlinks=False,
                )
                if _identity(retained) != _identity(visible):
                    raise SourcePreparationRecoveryRequired
            self.full[index] = _identity(retained)
        if not matched:
            self.revalidate()

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        for descriptor in reversed(self.descriptors):
            try:
                os.close(descriptor)
            except OSError:
                pass


class _AncestryGuards:
    def __init__(self, guards: tuple[_DirectoryChainGuard, ...]) -> None:
        unique: list[_DirectoryChainGuard] = []
        for guard in guards:
            if guard not in unique:
                unique.append(guard)
        self.guards = tuple(unique)
        common = Path(os.path.commonpath([str(guard.path) for guard in self.guards]))
        common_index = len(common.parts) - 1
        for guard in self.guards:
            if common_index >= len(guard.descriptors):
                raise SourcePreparationRecoveryRequired
            guard.full_start = common_index
            guard.revalidate()

    def revalidate(self) -> None:
        for guard in self.guards:
            guard.revalidate()

    def refresh_after_owned_namespace_change(
        self, directory_guard: _DirectoryChainGuard,
    ) -> None:
        identity = directory_guard.stable[-1]
        for guard in self.guards:
            guard.refresh_after_owned_namespace_change(identity)
        self.revalidate()

    def refresh_path_after_owned_namespace_change(self, path: Path) -> None:
        canonical = Path(os.path.abspath(path))
        identity = None
        for guard in self.guards:
            current = Path("/")
            for index, name in enumerate(guard.names, start=1):
                current /= name
                if current == canonical:
                    identity = guard.stable[index]
                    break
            if identity is not None:
                break
        if identity is None:
            self.revalidate()
            return
        for guard in self.guards:
            guard.refresh_after_owned_namespace_change(identity)
        self.revalidate()

    def fault(self, injector, phase: str, context: object) -> None:
        self.revalidate()
        if injector is not None:
            injector(phase, context)
        self.revalidate()


_SOURCE_LOCK_TIMEOUT_SECONDS = 5.0
_SOURCE_LOCK_RETRY_SECONDS = 0.01
_SOURCE_THREAD_LOCKS_GUARD = threading.Lock()
_SOURCE_THREAD_LOCKS: weakref.WeakValueDictionary[
    tuple[int, int], threading.Lock,
] = weakref.WeakValueDictionary()


def _source_thread_lock(guard: _DirectoryChainGuard) -> threading.Lock:
    key = (guard.stable[-1][0], guard.stable[-1][1])
    with _SOURCE_THREAD_LOCKS_GUARD:
        return _SOURCE_THREAD_LOCKS.setdefault(key, threading.Lock())


def _acquire_source_authority_lock(
    guard: _DirectoryChainGuard,
) -> threading.Lock:
    deadline = time.monotonic() + _SOURCE_LOCK_TIMEOUT_SECONDS
    thread_lock = _source_thread_lock(guard)
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise SourcePreparationRecoveryRequired
        if thread_lock.acquire(timeout=min(_SOURCE_LOCK_RETRY_SECONDS, remaining)):
            break
    try:
        while True:
            guard.revalidate()
            try:
                fcntl.flock(guard.descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                guard.revalidate()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise SourcePreparationRecoveryRequired
                time.sleep(min(_SOURCE_LOCK_RETRY_SECONDS, remaining))
                continue
            except OSError as error:
                raise SourcePreparationRecoveryRequired from error
            try:
                guard.revalidate()
            except BaseException:
                try:
                    fcntl.flock(guard.descriptor, fcntl.LOCK_UN)
                except OSError:
                    pass
                raise
            return thread_lock
    except BaseException:
        thread_lock.release()
        raise


def _release_source_authority_lock(
    guard: _DirectoryChainGuard, thread_lock: threading.Lock,
) -> None:
    try:
        guard.revalidate()
        try:
            fcntl.flock(guard.descriptor, fcntl.LOCK_UN)
        except OSError as error:
            raise SourcePreparationRecoveryRequired from error
    finally:
        thread_lock.release()


def _write_all(descriptor: int, content: bytes) -> None:
    view = memoryview(content)
    offset = 0
    while offset < len(view):
        written = os.write(descriptor, view[offset:])
        if written <= 0:
            raise OSError("short source-preparation write")
        offset += written


def _fsync_file(descriptor: int) -> None:
    os.fsync(descriptor)


def _fsync_directory(descriptor: int) -> None:
    os.fsync(descriptor)


def _identity(info: os.stat_result) -> tuple[int, ...]:
    return (
        info.st_dev, info.st_ino, info.st_mode, info.st_nlink,
        info.st_uid, info.st_size, info.st_mtime_ns, info.st_ctime_ns,
    )


def _read_exact_descriptor(descriptor: int, maximum: int) -> bytes:
    info_before = os.fstat(descriptor)
    if info_before.st_size > maximum:
        raise ValueError
    os.lseek(descriptor, 0, os.SEEK_SET)
    chunks: list[bytes] = []
    remaining = maximum + 1
    while remaining:
        chunk = os.read(descriptor, min(65536, remaining))
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    content = b"".join(chunks)
    if len(content) > maximum or _identity(os.fstat(descriptor)) != _identity(info_before):
        raise SourcePreparationRecoveryRequired
    return content


def _read_bounded_regular_path(path: Path, maximum: int) -> bytes:
    parent_fd = _open_absolute_directory(path.parent)
    descriptor = -1
    try:
        descriptor = os.open(path.name, _OPEN_REGULAR, dir_fd=parent_fd)
        info = os.fstat(descriptor)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o600
        ):
            raise ValueError
        retained = _identity(info)
        content = _read_exact_descriptor(descriptor, maximum)
        named = os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False)
        if _identity(named) != retained or _identity(os.fstat(descriptor)) != retained:
            raise SourcePreparationRecoveryRequired
        return content
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        os.close(parent_fd)


def _verify_regular_descriptor(descriptor: int, expected: bytes) -> tuple[int, ...]:
    info = os.fstat(descriptor)
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or stat.S_IMODE(info.st_mode) != 0o600
        or info.st_uid != os.geteuid()
        or info.st_size != len(expected)
        or _read_exact_descriptor(descriptor, len(expected)) != expected
    ):
        raise ValueError
    return _identity(os.fstat(descriptor))


def _open_verified_final(directory_fd: int, name: str, expected: bytes) -> bool:
    try:
        descriptor = os.open(name, _OPEN_REGULAR, dir_fd=directory_fd)
    except FileNotFoundError:
        return False
    except OSError as error:
        if error.errno in {errno.ELOOP, errno.ENXIO}:
            raise ValueError from error
        raise
    try:
        _verify_regular_descriptor(descriptor, expected)
        observed = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        if _identity(observed) != _identity(os.fstat(descriptor)):
            raise SourcePreparationRecoveryRequired
        return True
    finally:
        os.close(descriptor)


def _cleanup_owned_temp(
    directory_fd: int, name: str, descriptor: int,
    retained_identity: tuple[int, ...], *, exact: bytes | None,
    ancestry: _AncestryGuards, directory_guard: _DirectoryChainGuard,
) -> None:
    ancestry.revalidate()
    try:
        current = os.fstat(descriptor)
        named = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        if (
            _identity(current) != retained_identity
            or _identity(named) != retained_identity
            or (exact is not None and _read_exact_descriptor(descriptor, len(exact)) != exact)
        ):
            raise SourcePreparationRecoveryRequired
        os.unlink(name, dir_fd=directory_fd)
        ancestry.refresh_after_owned_namespace_change(directory_guard)
        ancestry.revalidate()
        try:
            ancestry.revalidate()
            _fsync_directory(directory_fd)
            ancestry.revalidate()
        except BaseException as error:
            raise SourcePreparationRecoveryRequired from error
    except FileNotFoundError:
        raise SourcePreparationRecoveryRequired


def _artifact_temp_name(final_name: str, content: bytes, label: str) -> str:
    digest = hashlib.sha256(content).hexdigest()
    if label == "allowlist":
        return f".{final_name}.{digest[:24]}.tmp"
    return f".wildstone-prepare-source.{final_name}.{digest[:24]}.tmp"


def _install_source_artifact(
    directory_fd: int, final_name: str, content: bytes, label: str,
    ancestry: _AncestryGuards, directory_guard: _DirectoryChainGuard,
    fault_injector=None,
) -> None:
    ancestry.revalidate()
    if len(content) > MAX_PROJECT_FILE_BYTES:
        raise ValueError
    temp_name = _artifact_temp_name(final_name, content, label)

    if _open_verified_final(directory_fd, final_name, content):
        try:
            temporary = os.open(temp_name, _OPEN_REGULAR, dir_fd=directory_fd)
        except FileNotFoundError:
            temporary = -1
        if temporary >= 0:
            try:
                temporary_identity = _verify_regular_descriptor(temporary, content)
                _cleanup_owned_temp(
                    directory_fd, temp_name, temporary, temporary_identity, exact=content,
                    ancestry=ancestry, directory_guard=directory_guard,
                )
            finally:
                os.close(temporary)
        try:
            ancestry.revalidate()
            _fsync_directory(directory_fd)
            ancestry.revalidate()
        except BaseException as error:
            raise SourcePreparationRecoveryRequired from error
        ancestry.fault(
            fault_injector, f"{label}_dir_fsync", {"directory_fd": directory_fd},
        )
        return

    created = False
    exposed = False
    descriptor = -1
    retained_identity = None
    try:
        try:
            ancestry.revalidate()
            descriptor = os.open(
                temp_name,
                os.O_RDWR | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                0o600, dir_fd=directory_fd,
            )
            created = True
            retained_identity = _identity(os.fstat(descriptor))
            named_created = os.stat(temp_name, dir_fd=directory_fd, follow_symlinks=False)
            if _identity(named_created) != retained_identity:
                raise SourcePreparationRecoveryRequired
            ancestry.refresh_after_owned_namespace_change(directory_guard)
            ancestry.revalidate()
            _write_all(descriptor, content)
            ancestry.revalidate()
            retained_identity = _identity(os.fstat(descriptor))
            exposed = fault_injector is not None
            ancestry.fault(fault_injector, f"{label}_temp_write", {
                "directory_fd": directory_fd, "descriptor": descriptor,
                "temp_name": temp_name,
            })
            ancestry.revalidate()
            _fsync_file(descriptor)
            ancestry.revalidate()
            retained_identity = _identity(os.fstat(descriptor))
            exposed = fault_injector is not None
            ancestry.fault(fault_injector, f"{label}_temp_fsync", {
                "directory_fd": directory_fd, "descriptor": descriptor,
                "temp_name": temp_name,
            })
        except FileExistsError:
            ancestry.revalidate()
            descriptor = os.open(temp_name, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), dir_fd=directory_fd)
            retained_identity = _verify_regular_descriptor(descriptor, content)
            ancestry.revalidate()
            _fsync_file(descriptor)
            ancestry.revalidate()
            if _verify_regular_descriptor(descriptor, content) != retained_identity:
                raise SourcePreparationRecoveryRequired
        if retained_identity is None:
            raise SourcePreparationRecoveryRequired
        if _verify_regular_descriptor(descriptor, content) != retained_identity:
            raise SourcePreparationRecoveryRequired
        named = os.stat(temp_name, dir_fd=directory_fd, follow_symlinks=False)
        if _identity(named) != retained_identity:
            raise SourcePreparationRecoveryRequired
        os.close(descriptor)
        descriptor = -1
        try:
            ancestry.revalidate()
            publication_module._renameat2(
                directory_fd, temp_name, directory_fd, final_name,
                publication_module._RENAME_NOREPLACE,
            )
            ancestry.refresh_after_owned_namespace_change(directory_guard)
            ancestry.revalidate()
        except OSError as error:
            if error.errno not in {errno.EEXIST, errno.ENOENT}:
                raise
            if not _open_verified_final(directory_fd, final_name, content):
                raise SourcePreparationRecoveryRequired
            try:
                descriptor = os.open(temp_name, _OPEN_REGULAR, dir_fd=directory_fd)
            except FileNotFoundError:
                descriptor = -1
            if descriptor >= 0:
                retained_identity = _verify_regular_descriptor(descriptor, content)
                _cleanup_owned_temp(
                    directory_fd, temp_name, descriptor, retained_identity, exact=content,
                    ancestry=ancestry, directory_guard=directory_guard,
                )
                os.close(descriptor)
                descriptor = -1
        if not _open_verified_final(directory_fd, final_name, content):
            raise SourcePreparationRecoveryRequired
        ancestry.fault(
            fault_injector, f"{label}_install", {"directory_fd": directory_fd},
        )
        try:
            ancestry.revalidate()
            _fsync_directory(directory_fd)
            ancestry.revalidate()
        except BaseException as error:
            raise SourcePreparationRecoveryRequired from error
        ancestry.fault(
            fault_injector, f"{label}_dir_fsync", {"directory_fd": directory_fd},
        )
    except Exception:
        if descriptor >= 0 and retained_identity is not None and created:
            try:
                _cleanup_owned_temp(
                    directory_fd, temp_name, descriptor, retained_identity,
                    exact=content if exposed else None,
                    ancestry=ancestry, directory_guard=directory_guard,
                )
            except BaseException as cleanup_error:
                raise SourcePreparationRecoveryRequired from cleanup_error
        raise
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def _prepare_source(values: dict[str, str], *, _fault_injector=None) -> int:
    source = Path(values["--source"])
    repository = Path(values["--repo"])
    allowlist = Path(values["--allowlist"])
    contract_path = Path(values["--metadata-contract"])
    project = values["--project"]
    service_id = values["--service-id"]
    host = values["--host"]
    raw_paths = (
        values["--source"], values["--repo"], values["--allowlist"],
        values["--metadata-contract"],
    )
    if (
        not all(path.is_absolute() for path in (source, repository, allowlist, contract_path))
        or any(value != os.path.abspath(value) or value.startswith("//") for value in raw_paths)
    ):
        raise ValueError
    lock_guard = _DirectoryChainGuard(source, stable_only=True)
    locked = False
    thread_lock = None
    source_guard = None
    allowlist_guard = None
    try:
        thread_lock = _acquire_source_authority_lock(lock_guard)
        locked = True
        source_guard = _DirectoryChainGuard(source)
        if source_guard.stable[-1] != lock_guard.stable[-1]:
            raise SourcePreparationRecoveryRequired
        allowlist_guard = (
            source_guard
            if allowlist.parent == source
            else _DirectoryChainGuard(allowlist.parent)
        )
        ancestry = _AncestryGuards((source_guard, allowlist_guard))
        source_fd = source_guard.descriptor
        allowlist_parent_fd = allowlist_guard.descriptor
        ancestry.revalidate()
        entries = set(_bounded_entry_names(source_fd, 16))
        allowed_entries = {
            "compose.yaml", "compose.rendered.json", "project.metadata.json",
        }
        if allowlist.parent == source:
            allowed_entries.add(allowlist.name)
        allowed_temp_prefixes = (
            ".wildstone-prepare-source.compose.rendered.json.",
            ".wildstone-prepare-source.project.metadata.json.",
            f".{allowlist.name}.",
        )
        if any(
            entry not in allowed_entries
            and not any(entry.startswith(prefix) and entry.endswith(".tmp") for prefix in allowed_temp_prefixes)
            for entry in entries
        ):
            raise ValueError
        compose_fd = os.open("compose.yaml", _OPEN_REGULAR, dir_fd=source_fd)
        try:
            compose_info = os.fstat(compose_fd)
            if (
                not stat.S_ISREG(compose_info.st_mode)
                or compose_info.st_nlink != 1
                or compose_info.st_uid != os.geteuid()
            ):
                raise ValueError
            compose_identity = _identity(compose_info)
            compose = _read_exact_descriptor(compose_fd, MAX_PROJECT_FILE_BYTES)
        finally:
            os.close(compose_fd)
        budget = publication_module.OperationBudget.start(publication_module.OperationLimits())
        rendered = publication_module._canonical_compose_model(
            source, repository / "projects" / project, operation_budget=budget,
        )
        compose_fd = os.open("compose.yaml", _OPEN_REGULAR, dir_fd=source_fd)
        try:
            if (
                _identity(os.fstat(compose_fd)) != compose_identity
                or _read_exact_descriptor(compose_fd, MAX_PROJECT_FILE_BYTES) != compose
            ):
                raise SourcePreparationRecoveryRequired
        finally:
            os.close(compose_fd)
        desired = publication_module.canonical_project_digest((
            ("compose.rendered.json", False, rendered),
            ("compose.yaml", False, compose),
        ))
        raw_contract = _read_bounded_regular_path(
            contract_path, MAX_PROJECT_FILE_BYTES,
        )
        contract = publication_module.load_bounded_json(raw_contract)
        if type(contract) is not dict:
            raise ValueError
        evidence = contract.get("evidence")
        if (
            contract.get("project_name") != project
            or contract.get("service_id") != service_id
            or contract.get("designated_host") != host
            or contract.get("desired_configuration_sha256") != "$DESIRED_CONFIGURATION_SHA256"
            or contract.get("catalog") is not None
            or type(evidence) is not dict
            or evidence.get("service_id") != service_id
        ):
            raise ValueError
        contract["desired_configuration_sha256"] = desired
        metadata = (
            json.dumps(contract, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            + "\n"
        ).encode("utf-8")
        with tempfile.TemporaryDirectory(prefix="wildstone-custom-source-") as temporary:
            validation_root = Path(temporary) / "projects" / project
            validation_root.mkdir(parents=True, mode=0o700)
            (validation_root / "compose.yaml").write_bytes(compose)
            (validation_root / "compose.rendered.json").write_bytes(rendered)
            (validation_root / "project.metadata.json").write_bytes(metadata)
            parsed = publication_module.ProjectMetadata.from_json(
                metadata, validation_root, {host: (project,)}, operation_budget=budget,
            )
        ancestry.refresh_path_after_owned_namespace_change(Path(tempfile.gettempdir()))
        if (
            parsed.project_name != project or parsed.service_id != service_id
            or parsed.designated_host != host or parsed.catalog is not None
            or parsed.desired_configuration_sha256 != desired
        ):
            raise ValueError
        allowlist_raw = b"compose.rendered.json\ncompose.yaml\nproject.metadata.json\n"
        expected_source_entries = {
            "compose.yaml", "compose.rendered.json", "project.metadata.json",
            _artifact_temp_name("compose.rendered.json", rendered, "rendered"),
            _artifact_temp_name("project.metadata.json", metadata, "metadata"),
        }
        if allowlist.parent == source:
            expected_source_entries.update({
                allowlist.name,
                _artifact_temp_name(allowlist.name, allowlist_raw, "allowlist"),
            })
        if not set(_bounded_entry_names(source_fd, 16)).issubset(expected_source_entries):
            raise ValueError
        expected_allowlist_temp = _artifact_temp_name(
            allowlist.name, allowlist_raw, "allowlist",
        )
        if any(
            entry.startswith(f".{allowlist.name}.") and entry.endswith(".tmp")
            and entry != expected_allowlist_temp
            for entry in _bounded_entry_names(allowlist_parent_fd, 4096)
        ):
            raise ValueError
        ancestry.revalidate()
        _install_source_artifact(
            source_fd, "compose.rendered.json", rendered, "rendered",
            ancestry, source_guard, _fault_injector,
        )
        ancestry.revalidate()
        _install_source_artifact(
            source_fd, "project.metadata.json", metadata, "metadata",
            ancestry, source_guard, _fault_injector,
        )
        ancestry.revalidate()
        _install_source_artifact(
            allowlist_parent_fd, allowlist.name, allowlist_raw, "allowlist",
            ancestry, allowlist_guard, _fault_injector,
        )
        ancestry.revalidate()
    finally:
        if allowlist_guard is not None and allowlist_guard is not source_guard:
            allowlist_guard.close()
        if source_guard is not None:
            source_guard.close()
        try:
            if locked and thread_lock is not None:
                _release_source_authority_lock(lock_guard, thread_lock)
        finally:
            lock_guard.close()
    _json({
        "desired_configuration_sha256": desired,
        "files": ["compose.rendered.json", "compose.yaml", "project.metadata.json"],
        "project": project,
        "result": "source-prepared",
    })
    return 0


def _request(values: dict[str, str]) -> PublicationRequest:
    present_catalog = _CATALOG_TUPLE & set(values)
    if present_catalog and present_catalog != _CATALOG_TUPLE:
        raise ValueError
    reference = None if not present_catalog else CatalogReference(
        values["--catalog-id"], values["--catalog-version"], values["--catalog-digest"],
    )
    action = CustodyAction(values["--action"])
    source = "working-tree" if action is CustodyAction.PUBLISH else values["--adopt-source"]
    evidence = None
    if action is CustodyAction.ADOPT:
        path = Path(values["--diff-evidence"])
        info = path.stat(follow_symlinks=False)
        evidence = PrivateDiffEvidence(
            path, values["--diff-sha256"], publication_module._object_identity(info),
        )
    intent = ActionIntent(
        action, values["--project"], values["--service-id"], values["--host"],
        source, evidence,
    )
    return PublicationRequest(
        source_directory=Path(values["--source"]),
        project_name=values["--project"],
        service_id=values["--service-id"],
        known_hosts=_known_hosts(Path(values["--known-hosts"])),
        observing_host=values["--host"],
        catalog_ref=reference,
        catalog_path=Path(values["--catalog"]),
        catalog_source_root=Path(values["--catalog-source-root"]),
        allowlist=Path(values["--allowlist"]),
        repository_root=Path(values["--repo"]),
        transaction_root=Path(values["--private-root"]),
        action_intent=intent,
    )


def _reset_request(values: dict[str, str]) -> tuple[ActionIntent, ResetRequest]:
    if "--reset-commit" in values:
        if _CATALOG_TUPLE & set(values):
            raise ValueError
        source = GitResetSource(values["--reset-commit"])
        source_name = "git:" + values["--reset-commit"]
    else:
        if (_CATALOG_TUPLE & set(values)) != _CATALOG_TUPLE:
            raise ValueError
        reference = CatalogReference(
            values["--catalog-id"], values["--catalog-version"],
            values["--catalog-digest"],
        )
        source = CatalogResetSource(reference)
        source_name = "catalog:" + ":".join((
            reference.id, reference.version, reference.digest,
        ))
    intent = ActionIntent(
        CustodyAction.RESET, values["--project"], values["--service-id"],
        values["--host"], source_name,
    )
    return intent, ResetRequest(
        project_name=values["--project"], service_id=values["--service-id"],
        observing_host=values["--host"],
        known_hosts=_known_hosts(Path(values["--known-hosts"])),
        source=source, catalog_path=Path(values["--catalog"]),
        catalog_source_root=Path(values["--catalog-source-root"]),
        repository_root=Path(values["--repo"]),
        transaction_root=Path(values["--private-root"]),
        private_diff_root=Path(values["--private-diff-root"]),
        # The approved API derives mandatory and application-data roots from
        # both old and reset inventories; the CLI cannot weaken that set.
        prohibited_roots=(),
    )


def _reviewed_reset_evidence(values: dict[str, str], generated: PrivateDiffEvidence) -> None:
    path = Path(values["--diff-evidence"])
    root = Path(values["--private-diff-root"])
    expected = values["--diff-sha256"]
    if (
        not path.is_absolute() or not root.is_absolute() or path.parent != root
        or len(expected) != 64 or any(value not in "0123456789abcdef" for value in expected)
    ):
        raise ValueError
    descriptor = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
    try:
        info = os.fstat(descriptor)
        if (
            not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or stat.S_IMODE(info.st_mode) != 0o600 or info.st_uid != os.geteuid()
            or info.st_size < 1 or info.st_size > 1024 * 1024
        ):
            raise ValueError
        raw = b""
        while len(raw) < info.st_size:
            chunk = os.read(descriptor, info.st_size - len(raw))
            if not chunk:
                raise ValueError
            raw += chunk
        if publication_module._object_identity(os.fstat(descriptor)) != publication_module._object_identity(info):
            raise ValueError
    finally:
        os.close(descriptor)
    generated_raw = generated.path.read_bytes()
    if (
        hashlib.sha256(raw).hexdigest() != expected
        or generated.sha256 != expected or generated_raw != raw
    ):
        raise ValueError


def _recover(values: dict[str, str]) -> int:
    catalog = Path(values["--catalog"])
    result = Publication().recover(RecoveryRequest(
        repository_root=Path(values["--repo"]),
        catalog_path=catalog,
        catalog_source_root=catalog.parent,
        known_hosts_path=Path(values["--known-hosts"]),
        observing_host=values["--host"],
        project_name=values["--project"],
        transaction_root=Path(values["--private-root"]),
    ))
    _json({"project": result.project_name, "result": result.outcome})
    return 2 if result.outcome == "manual-recovery-required" else 0


def main(argv: list[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments and arguments[0] in {'install-plan', 'install-execute', 'install-status'}:
        if arguments[1:] == ['--help']:
            approval = ' --approval APPROVAL_JSON' if arguments[0] == 'install-execute' else ''
            print('python3 -m catalog ' + arguments[0] +
                  ' --backend-config TRUSTED_BACKEND_JSON --request REQUEST_JSON' + approval +
                  '\ninstall-plan accepts --stage publish|deploy (default publish). See catalog/INSTALLATION.md.')
            return 0
        from catalog import install_operation
        try:
            allowed = {'--backend-config', '--request'}
            if arguments[0] == 'install-execute':
                allowed.add('--approval')
            if arguments[0] == 'install-plan' and '--stage' in arguments[1::2]:
                allowed.add('--stage')
            values = _parse(arguments[1:], allowed)
            config = install_operation.BackendConfig(**publication_module._closed_json(
                _read_bounded_regular_path(Path(values['--backend-config']), 1024 * 1024)))
            request = _read_bounded_regular_path(Path(values['--request']), 1024 * 1024)
            if arguments[0] == 'install-execute':
                approval = _read_bounded_regular_path(Path(values['--approval']), 1024 * 1024)
                result = install_operation.execute(request, approval, config)
            else:
                if arguments[0] == 'install-plan':
                    result = install_operation.plan(request, config, stage=values.get('--stage', 'publish'))
                else:
                    result = install_operation.status(request, config)
        except (ValueError, TypeError, OSError, publication_module.PublicationError):
            result = {'result': 'refused', 'state': 'unchanged', 'commit': None,
                      'reason': 'installation input refused'}
        _json(result)
        return 0 if result['result'] in {'planned', 'published', 'complete'} else 2
    if arguments == ["--help"]:
        print(_HELP[None])
        return 0
    if len(arguments) == 2 and arguments[1] == "--help" and arguments[0] in _HELP:
        print(_HELP[arguments[0]])
        return 0
    if not arguments or arguments[0] not in {"prepare-source", "prepare", "publish", "reset-prepare", "reset", "recover", "status"}:
        print(_ERROR, file=sys.stderr)
        return 2
    command, remaining = arguments[0], arguments[1:]
    plan = None
    try:
        if command == "prepare-source":
            return _prepare_source(_parse(remaining, _PREPARE_SOURCE))
        if command == "status":
            values = _parse(remaining, _COMMON)
            return publication_module.ownership.main([
                "status", "--repo", values["--repo"],
                "--catalog", values["--catalog"],
                "--known-hosts", values["--known-hosts"],
                "--host-id", values["--host"],
            ])
        if command == "recover":
            return _recover(_parse(remaining, _RECOVER))
        if command in {"reset-prepare", "reset"}:
            option_names = set(remaining[::2])
            source_options = (
                _RESET_GIT if "--reset-commit" in option_names else _CATALOG_TUPLE
            )
            allowed = _RESET_BASE | source_options | (
                _RESET_REVIEW if command == "reset" else set()
            )
            values = _parse(remaining, allowed)
            intent, request = _reset_request(values)
            publication = Publication()
            plan = publication.prepare_reset(intent, request)
            if command == "reset-prepare":
                evidence = plan.diff_evidence
                if evidence is None:
                    raise ValueError
                output = {
                    "diff_evidence": str(evidence.path),
                    "diff_sha256": evidence.sha256,
                    "project": plan.publication.project_name,
                    "result": "reset-prepared",
                }
                cleanup_plan = plan
                plan = None
                cleanup_plan.cleanup()
                _json(output)
                return 0
            if plan.diff_evidence is None:
                raise ValueError
            _reviewed_reset_evidence(values, plan.diff_evidence)
            result = publication.publish_action(plan)
            plan = None
            _json({
                "commit": result.commit, "parent": result.parent_commit,
                "project": result.project_name, "result": "reset",
                "state": result.state,
            })
            return 0
        if "--action" not in remaining[::2]:
            remaining.extend(("--action", "publish"))
        option_names = set(remaining[::2])
        action_value = remaining[remaining.index("--action") + 1]
        if action_value not in {"publish", "adopt"}:
            raise ValueError
        adopt_options = _ADOPT if action_value == "adopt" else set()
        values = _parse(
            remaining,
            _PREPARE | adopt_options
            | (_CATALOG_TUPLE if option_names & _CATALOG_TUPLE else set()),
        )
        publication = Publication()
        request = _request(values)
        if request.action_intent.action is CustodyAction.ADOPT:
            plan = publication.prepare_action(request.action_intent, request)
            publication_plan = plan.publication
        else:
            plan = publication.prepare(request)
            publication_plan = plan
        if command == "prepare":
            evidence = {
                "desired_configuration_sha256": publication_plan.desired_configuration_sha256,
                "project": publication_plan.project_name,
                "result": "prepared",
            }
            cleanup_plan = plan
            plan = None
            cleanup_plan.cleanup()
            _json(evidence)
            return 0
        result = (
            publication.publish_action(plan)
            if request.action_intent.action is CustodyAction.ADOPT
            else publication.publish(plan)
        )
        plan = None
        _json({
            "commit": result.commit,
            "parent": result.parent_commit,
            "project": result.project_name,
            "result": "published",
            "state": result.state,
        })
        return 0
    except BaseException as error:
        if plan is not None and not isinstance(error, PublicationRecoveryRequired):
            try:
                plan.cleanup()
            except BaseException:
                pass
        print(
            _SOURCE_RECOVERY_ERROR
            if isinstance(error, SourcePreparationRecoveryRequired)
            else _ERROR,
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
