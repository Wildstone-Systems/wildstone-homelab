"""Independent recovery of committed configuration and age custody."""

from __future__ import annotations

import ctypes
import hashlib
from itertools import islice
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import tempfile
import types
import unicodedata
from typing import Any

from catalog.publication import _run_git_process
from catalog.schema import OperationBudget, OperationLimits
from recovery.backup_evidence import (
    BackupEvidence as _BackupEvidence,
    _metadata_service as _backup_metadata_service,
    _validate_committed_metadata as _validate_backup_evidence_linkage,
    _validate_document as _validate_backup_evidence_document,
)


_CONCRETE_PATH = type(Path())
_GIT_ISOLATION = (
    "git", "--no-replace-objects", "--no-optional-locks", "--literal-pathspecs",
    "-c", "core.quotepath=false", "-c", "core.autocrlf=false",
    "-c", "core.filemode=true", "-c", "core.fsmonitor=false",
    "-c", "maintenance.auto=false", "-c", "gc.auto=0", "-c", "gc.autoDetach=false",
    "-c", "core.attributesFile=/dev/null", "-c", "core.hooksPath=/dev/null",
    "-c", "credential.helper=", "-c", "credential.interactive=false",
    "-c", "protocol.allow=never", "-c", "protocol.file.allow=always",
)


class RecoveryRunner:
    """Run the fixed Git and age operations used by recovery."""

    def __init__(
        self,
        *,
        timeout_seconds: float = 30.0,
        max_output: int = 4 * 1024 * 1024,
        age_path: str = "age",
        age_keygen_path: str = "age-keygen",
        sops_path: str = "sops",
    ) -> None:
        if timeout_seconds <= 0 or max_output <= 0:
            raise ValueError("runner limits must be positive")
        self.timeout_seconds = timeout_seconds
        self.max_output = max_output
        self.age_path = age_path
        self.age_keygen_path = age_keygen_path
        self.sops_path = sops_path
        self._active_budget: OperationBudget | None = None

    def _run(
        self,
        operation: str,
        argv: tuple[str, ...],
        input_bytes: bytes | None = None,
        extra_env: dict[str, str] | None = None,
        pass_fds: tuple[int, ...] = (),
        *,
        budget: OperationBudget | None = None,
        read_chunk: Any = None,
    ) -> bytes:
        if read_chunk is None:
            read_chunk = os.read
        if type(read_chunk) not in (types.FunctionType, types.BuiltinFunctionType):
            raise RuntimeError(f"{operation} failed")
        environment = {
            "HOME": "/nonexistent", "LANG": "C", "LC_ALL": "C",
            "PATH": "/usr/local/bin:/usr/bin:/bin", "GIT_NO_REPLACE_OBJECTS": "1",
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "/bin/false",
        }
        if extra_env:
            environment.update(extra_env)
        if budget is None:
            budget = self._active_budget
        if budget is None:
            budget = OperationBudget.start(OperationLimits(
                elapsed_seconds=self.timeout_seconds,
                filesystem_entries=1, filesystem_files=1, filesystem_bytes=1,
                validation_objects=1, git_calls=1, git_output_bytes=self.max_output,
                subprocesses=1, subprocess_output_bytes=self.max_output,
                subprocess_seconds=self.timeout_seconds,
            ))
        try:
            return _run_git_process(
                argv, pass_fds, environment, budget,
                read_chunk=read_chunk, input_bytes=input_bytes,
            )
        except Exception as error:
            raise RuntimeError(f"{operation} failed") from error

    def repository_status_descriptors(self, repository_fd: int, git_fd: int) -> bytes:
        return self._run(
            "repository status",
            _GIT_ISOLATION + (
                f"--git-dir=/proc/self/fd/{git_fd}", f"--work-tree=/proc/self/fd/{repository_fd}",
                "status", "--porcelain=v1", "--untracked-files=all",
            ),
            pass_fds=(repository_fd, git_fd),
        )

    def create_bundle_descriptors(
        self, repository_fd: int, git_fd: int, output_parent_fd: int, output_name: str,
    ) -> None:
        output = f"/proc/self/fd/{output_parent_fd}/{output_name}"
        self._run(
            "repository snapshot",
            _GIT_ISOLATION + (
                f"--git-dir=/proc/self/fd/{git_fd}", f"--work-tree=/proc/self/fd/{repository_fd}",
                "bundle", "create", output, "--all",
            ),
            pass_fds=(repository_fd, git_fd, output_parent_fd),
        )

    def repository_status(self, repository: Path) -> bytes:
        return self._run(
            "repository status",
            _GIT_ISOLATION + ("-C", str(repository), "status", "--porcelain=v1", "--untracked-files=all"),
        )

    def create_bundle(self, repository: Path, output: Path) -> None:
        self._run(
            "repository snapshot",
            _GIT_ISOLATION + ("-C", str(repository), "bundle", "create", str(output), "--all"),
        )

    def encrypt_custody(self, plaintext: bytes, recipient: str) -> bytes:
        return self._run(
            "custody encryption",
            (self.age_path, "--encrypt", "--recipient", recipient),
            plaintext,
        )

    def decrypt_custody_descriptor(self, ciphertext: bytes, recovery_identity_fd: int) -> bytes:
        return self._run(
            "custody decryption",
            (self.age_path, "--decrypt", "--identity", f"/proc/self/fd/{recovery_identity_fd}"),
            ciphertext,
            pass_fds=(recovery_identity_fd,),
        )

    def decrypt_custody(self, ciphertext: bytes, recovery_identity: Path) -> bytes:
        return self._run(
            "custody decryption",
            (self.age_path, "--decrypt", "--identity", str(recovery_identity)),
            ciphertext,
        )

    def recipient_for_identity(self, identity: bytes) -> str:
        output = self._run("recipient derivation", (self.age_keygen_path, "-y"), identity)
        try:
            return output.decode("utf-8").strip()
        except UnicodeDecodeError as error:
            raise RuntimeError("recipient derivation failed") from error

    def clone_bundle_descriptor(self, snapshot_fd: int, destination_parent: int, name: str) -> None:
        destination = f"/proc/self/fd/{destination_parent}/{name}"
        self._run(
            "repository restore",
            _GIT_ISOLATION + ("clone", "--quiet", f"/proc/self/fd/{snapshot_fd}", destination),
            pass_fds=(snapshot_fd, destination_parent),
        )

    def clone_bundle(self, snapshot: Path, destination_parent: int, name: str) -> None:
        destination = f"/proc/self/fd/{destination_parent}/{name}"
        self._run(
            "repository restore",
            _GIT_ISOLATION + ("clone", "--quiet", str(snapshot), destination),
            pass_fds=(destination_parent,),
        )

    def decrypt_sops(self, ciphertext: bytes, identity_path: Path) -> bytes:
        return self._run(
            "ciphertext verification",
            (self.sops_path, "--decrypt", "--input-type", "json", "--output-type", "json", "/dev/stdin"),
            ciphertext,
            {"SOPS_AGE_KEY_FILE": str(identity_path)},
        )


def _canonical_path_input(value: object, error: str) -> Path:
    if type(value) is not _CONCRETE_PATH:
        raise ValueError(error)
    spelling = str(value)
    path = Path(spelling)
    if (
        not path.is_absolute() or path.as_posix() != spelling
        or unicodedata.normalize("NFC", spelling) != spelling
        or any(part in {".", ".."} for part in path.parts)
        or any(unicodedata.category(character)[0] in {"C", "Z"} for character in spelling)
    ):
        raise ValueError(error)
    return Path(spelling)


def _full_identity(metadata: os.stat_result) -> tuple[int, int, int, int, int, int, int, int]:
    return (
        metadata.st_dev, metadata.st_ino, metadata.st_mode, metadata.st_uid,
        metadata.st_nlink, metadata.st_size, metadata.st_mtime_ns, metadata.st_ctime_ns,
    )


class _RetainedDirectoryChain:
    def __init__(self, path: Path, descriptors: list[int]) -> None:
        self.path = path
        self.descriptors = descriptors
        self.identities = tuple(_full_identity(os.fstat(item)) for item in descriptors)

    @property
    def descriptor(self) -> int:
        return self.descriptors[-1]

    @classmethod
    def open(cls, path: Path, *, create: bool, mode: int = 0o700) -> "_RetainedDirectoryChain":
        descriptors = [os.open(
            path.anchor, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
        )]
        try:
            for part in path.parts[1:]:
                if create:
                    try:
                        os.mkdir(part, mode, dir_fd=descriptors[-1])
                    except FileExistsError:
                        pass
                descriptor = os.open(
                    part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                    dir_fd=descriptors[-1],
                )
                descriptors.append(descriptor)
            return cls(path, descriptors)
        except BaseException:
            for descriptor in reversed(descriptors):
                os.close(descriptor)
            raise

    def refresh(self) -> None:
        self.identities = tuple(_full_identity(os.fstat(item)) for item in self.descriptors)

    def revalidate(
        self, *, exact_from: int | None = None, watch_all: bool = False,
        watch_final: bool = False, watch_parent: bool = False,
        volatile_inodes: frozenset[tuple[int, int]] = frozenset(),
    ) -> None:
        final = len(self.descriptors) - 1
        for index, (descriptor, identity) in enumerate(zip(self.descriptors, self.identities)):
            observed = _full_identity(os.fstat(descriptor))
            inode = (observed[0], observed[1])
            if inode in volatile_inodes:
                if observed[:5] != identity[:5]:
                    raise _bundle_refused()
            elif (
                watch_all or (exact_from is not None and index >= exact_from)
                or (watch_final and index == final) or (watch_parent and index == final - 1)
            ):
                if observed != identity:
                    raise _bundle_refused()
            # Unowned shared ancestors can gain unrelated child directories. Their
            # link count is not part of our boundary; inode, mode, and owner are.
            elif observed[:4] != identity[:4]:
                raise _bundle_refused()
            if index:
                visible = os.stat(
                    self.path.parts[index], dir_fd=self.descriptors[index - 1],
                    follow_symlinks=False,
                )
                if _full_identity(visible)[:4] != identity[:4]:
                    raise _bundle_refused()

    def close(self) -> None:
        for descriptor in reversed(self.descriptors):
            os.close(descriptor)
        self.descriptors.clear()


def _open_retained_regular(path: Path) -> tuple[_RetainedDirectoryChain, int]:
    chain = _RetainedDirectoryChain.open(path.parent, create=False)
    try:
        descriptor = os.open(
            path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
            dir_fd=chain.descriptor,
        )
        metadata = os.fstat(descriptor)
        visible = os.stat(path.name, dir_fd=chain.descriptor, follow_symlinks=False)
        if (
            not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1
            or metadata.st_uid != os.geteuid() or _full_identity(metadata) != _full_identity(visible)
        ):
            raise ValueError("recovery input refused")
        return chain, descriptor
    except BaseException:
        chain.close()
        raise


def _read_retained_file(
    descriptor: int, limit: int, budget: OperationBudget,
) -> tuple[bytes, tuple[int, ...], str]:
    before = os.fstat(descriptor)
    if (
        not stat.S_ISREG(before.st_mode) or before.st_nlink != 1
        or before.st_uid != os.geteuid() or before.st_size < 1 or before.st_size > limit
    ):
        raise ValueError("recovery input refused")
    budget.ensure_filesystem_bytes(before.st_size)
    chunks: list[bytes] = []
    digest = hashlib.sha256()
    offset = 0
    while offset < before.st_size:
        budget.check()
        chunk = os.pread(descriptor, min(65536, before.st_size - offset), offset)
        if not chunk:
            raise ValueError("recovery input refused")
        chunks.append(chunk)
        digest.update(chunk)
        offset += len(chunk)
    if os.pread(descriptor, 1, offset) or _full_identity(os.fstat(descriptor)) != _full_identity(before):
        raise ValueError("recovery input refused")
    budget.charge_file_read(offset)
    return b"".join(chunks), _full_identity(before), digest.hexdigest()


def _directory_identity(metadata: os.stat_result) -> tuple[int, int, int, int, int]:
    return metadata.st_dev, metadata.st_ino, metadata.st_mode, metadata.st_uid, metadata.st_nlink


def _open_absolute_directory(path: Path, *, create: bool, mode: int = 0o700) -> int:
    absolute = Path(os.path.abspath(path))
    descriptor = os.open(
        absolute.anchor,
        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
    )
    try:
        for part in absolute.parts[1:]:
            if create:
                try:
                    os.mkdir(part, mode, dir_fd=descriptor)
                except FileExistsError:
                    pass
            try:
                child = os.open(
                    part,
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                    dir_fd=descriptor,
                )
            except OSError as error:
                raise ValueError("path components must be regular directories") from error
            os.close(descriptor)
            descriptor = child
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def _atomic_write_at(parent: int, name: str, content: bytes, prefix: str) -> None:
    temporary = f"{prefix}{secrets.token_hex(12)}"
    descriptor = os.open(
        temporary,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
        0o600,
        dir_fd=parent,
    )
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, name, src_dir_fd=parent, dst_dir_fd=parent)
        os.fsync(parent)
    except BaseException:
        try:
            os.close(descriptor)
        except OSError:
            pass
        try:
            os.unlink(temporary, dir_fd=parent)
        except FileNotFoundError:
            pass
        raise


def _atomic_write(destination: Path, content: bytes) -> None:
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(prefix=".recovery-", dir=destination.parent)
    temporary = Path(temporary_name)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, destination)
    except BaseException:
        try:
            os.close(descriptor)
        except OSError:
            pass
        temporary.unlink(missing_ok=True)
        raise


def _validate_recipient(value: str, label: str) -> str:
    if not isinstance(value, str) or re.fullmatch(r"age1[0-9a-z]{8,4096}", value) is None:
        raise ValueError(f"{label} recipient is invalid")
    return value


def export_custody(identity: Path, recovery_recipient: str, output: Path, runner: RecoveryRunner) -> None:
    identity_path = _canonical_path_input(identity, "custody path refused")
    destination = _canonical_path_input(output, "custody path refused")
    _validate_recipient(recovery_recipient, "recovery")
    if not destination.name:
        raise ValueError("custody output must name a file")
    output_parent = _open_absolute_directory(destination.parent, create=True)
    bound_runner = isinstance(runner, RecoveryRunner)
    if bound_runner:
        if runner._active_budget is not None:
            os.close(output_parent)
            raise ValueError("custody operation refused")
        runner._active_budget = _new_bundle_budget(runner)
    try:
        if identity_path.is_symlink() or not identity_path.is_file():
            raise ValueError("identity must be a regular file")
        with identity_path.open("rb") as stream:
            value = stream.read(64 * 1024 + 1)
        if not value or len(value) > 64 * 1024:
            raise ValueError("identity exceeds size limit")
        try:
            identity_text = value.decode("utf-8")
        except UnicodeDecodeError as error:
            raise ValueError("identity must be UTF-8") from error
        plaintext = json.dumps(
            {"identity": identity_text, "schema_version": 1},
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
        encrypted = runner.encrypt_custody(plaintext, recovery_recipient)
        if not encrypted:
            raise RuntimeError("custody encryption failed")
        _atomic_write_at(output_parent, destination.name, encrypted, ".recovery-")
    finally:
        if bound_runner:
            runner._active_budget = None
        os.close(output_parent)


_BUNDLE_REF_LIMIT = 2048
_BUNDLE_COMMIT_LIMIT = 4096
_BUNDLE_ENTRY_LIMIT = 65536
_BUNDLE_BLOB_LIMIT = 8192
_BUNDLE_BLOB_BYTES = 4 * 1024 * 1024
_BUNDLE_TOTAL_BLOB_BYTES = 256 * 1024 * 1024
_BUNDLE_FORBIDDEN_PATH_COMPOUNDS = frozenset({
    "applicationdata", "applicationdatacopy", "applicationdatadump",
    "applicationdataexport", "applicationdatastore", "appdata",
    "runtime", "runtimedata", "runtimestate", "runtimestore",
    "backupdata", "backuppayload", "projectedplaintext", "containerdata",
    "payload", "payloads", "state",
    "database", "databases", "databaseconfig", "databasecopy", "databasedump",
    "databaseexport", "databasestore",
    "log", "logs", "logarchive", "logcopy", "logdump", "logexport", "logstore",
    "volume", "volumes", "volumecopy", "volumedump", "volumeexport", "volumestore",
    "socket", "sockets", "socketcopy", "socketexport", "socketstore",
    "privatekey", "privatekeycopy", "privatekeyexport", "privatekeystore",
})
_BUNDLE_FORBIDDEN_EXTENSIONS = (
    ".key", ".tar", ".tgz", ".gz", ".zip", ".bak", ".backup", ".dump",
)
_BUNDLE_FORBIDDEN_FILE_SUFFIX = re.compile(
    r"(?:[.]db[0-9]*|[.]sqlite[0-9]*|[.](?:db|sqlite)-(?:wal|shm)|"
    r"[.]log(?:[.][0-9]+)?|[.](?:sock|socket))$",
)
_BUNDLE_CREDENTIAL_KEY = re.compile(
    r"(?:^|_)(?:password|passwd|pwd|secret|token|credential|credentials|"
    r"api_key|access_key|private_key)(?:$|_)", re.IGNORECASE,
)
_BUNDLE_EXTERNAL_REFERENCE = re.compile(r"^(?:[$][{][A-Za-z_][A-Za-z0-9_]*[}]|[$][A-Za-z_][A-Za-z0-9_]*)$")
_BUNDLE_ERROR = "repository bundle separation refused"


def _bundle_refused(cause: BaseException | None = None) -> ValueError:
    error = ValueError(_BUNDLE_ERROR)
    if cause is not None:
        error.__cause__ = cause
    return error


def _bundle_git(
    repository_fd: int, git_fd: int, arguments: tuple[str, ...], budget: OperationBudget,
) -> bytes:
    _reject_git_object_indirection(git_fd)
    command = [
        "/usr/bin/git", "--no-replace-objects",
        f"--git-dir=/proc/self/fd/{git_fd}", f"--work-tree=/proc/self/fd/{repository_fd}",
        "--no-optional-locks", "--literal-pathspecs", "-c", "core.quotepath=false",
        "-c", "core.autocrlf=false", "-c", "core.filemode=true",
        "-c", "core.fsmonitor=false", "-c", "maintenance.auto=false", "-c", "gc.auto=0",
        "-c", "gc.autoDetach=false", "-c", "core.attributesFile=/dev/null",
        "-c", "core.hooksPath=/dev/null", "-c", "credential.helper=",
        "-c", "credential.interactive=false", "-c", "protocol.allow=never", *arguments,
    ]
    environment = {
        "PATH": "/usr/bin:/bin", "HOME": "/nonexistent", "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8", "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_OPTIONAL_LOCKS": "0", "GIT_ATTR_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "/bin/false",
    }
    try:
        return _run_git_process(command, (repository_fd, git_fd), environment, budget)
    except BaseException as exc:
        raise _bundle_refused(exc)


def _git_control_file_exists(parent_fd: int, relative: tuple[str, ...]) -> bool:
    descriptor = os.dup(parent_fd)
    try:
        for component in relative[:-1]:
            try:
                child = os.open(
                    component,
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                    dir_fd=descriptor,
                )
            except FileNotFoundError:
                return False
            os.close(descriptor)
            descriptor = child
        try:
            metadata = os.stat(relative[-1], dir_fd=descriptor, follow_symlinks=False)
        except FileNotFoundError:
            return False
        return metadata.st_size > 0 or not stat.S_ISREG(metadata.st_mode)
    finally:
        os.close(descriptor)


def _reject_git_object_indirection(git_fd: int) -> None:
    for relative in (
        ("info", "grafts"), ("info", "attributes"), ("shallow",),
        ("objects", "info", "alternates"),
    ):
        if _git_control_file_exists(git_fd, relative):
            raise _bundle_refused()


def _parse_ref_snapshot(raw: bytes, oid_length: int) -> tuple[tuple[str, str], ...]:
    refs: list[tuple[str, str]] = []
    for record in raw.split(b"\n"):
        if not record:
            continue
        try:
            oid_raw, name_raw, empty = record.split(b"\0")
            oid = oid_raw.decode("ascii")
            name = name_raw.decode("utf-8")
        except (ValueError, UnicodeDecodeError) as exc:
            raise _bundle_refused(exc)
        if (
            empty != b"" or re.fullmatch(rf"[0-9a-f]{{{oid_length}}}", oid) is None
            or not name.startswith("refs/") or name.startswith("refs/replace/")
            or any(ord(character) < 32 or ord(character) == 127 for character in name)
            or unicodedata.normalize("NFC", name) != name
        ):
            raise _bundle_refused()
        refs.append((name, oid))
        if len(refs) > _BUNDLE_REF_LIMIT:
            raise _bundle_refused()
    if len({name.casefold() for name, _oid in refs}) != len(refs):
        raise _bundle_refused()
    return tuple(sorted(refs))


def _bundle_ref_snapshot(
    repository_fd: int, git_fd: int, budget: OperationBudget,
) -> tuple[str, str, tuple[tuple[str, str], ...]]:
    try:
        object_format = _bundle_git(
            repository_fd, git_fd, ("rev-parse", "--show-object-format"), budget,
        ).decode("ascii").strip()
    except UnicodeDecodeError as exc:
        raise _bundle_refused(exc)
    oid_length = {"sha1": 40, "sha256": 64}.get(object_format)
    if oid_length is None:
        raise _bundle_refused()
    refs = _parse_ref_snapshot(
        _bundle_git(repository_fd, git_fd, ("for-each-ref", "--format=%(objectname)%00%(refname)%00"), budget),
        oid_length,
    )
    for _name, oid in refs:
        kind = _bundle_git(repository_fd, git_fd, ("cat-file", "-t", oid), budget)
        if kind == b"commit\n":
            continue
        if kind != b"tag\n":
            raise _bundle_refused()
        try:
            peeled = _bundle_git(
                repository_fd, git_fd, ("rev-parse", "--verify", f"{oid}^{{commit}}"), budget,
            ).decode("ascii").strip()
        except UnicodeDecodeError as exc:
            raise _bundle_refused(exc)
        if re.fullmatch(rf"[0-9a-f]{{{oid_length}}}", peeled) is None:
            raise _bundle_refused()
    try:
        head = _bundle_git(repository_fd, git_fd, ("rev-parse", "--verify", "HEAD"), budget).decode("ascii").strip()
    except UnicodeDecodeError as exc:
        raise _bundle_refused(exc)
    if (
        re.fullmatch(rf"[0-9a-f]{{{oid_length}}}", head) is None
        or _bundle_git(repository_fd, git_fd, ("cat-file", "-t", head), budget) != b"commit\n"
    ):
        raise _bundle_refused()
    return object_format, head, refs


def _bundle_file_heads(
    bundle_fd: int, oid_length: int, budget: OperationBudget,
) -> tuple[tuple[str, str], ...]:
    command = [
        "/usr/bin/git", "--no-replace-objects", "--no-optional-locks",
        "-c", "core.hooksPath=/dev/null", "-c", "credential.helper=",
        "-c", "credential.interactive=false", "-c", "protocol.allow=never",
        "bundle", "list-heads", f"/proc/self/fd/{bundle_fd}",
    ]
    environment = {
        "PATH": "/usr/bin:/bin", "HOME": "/nonexistent", "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8", "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "/bin/false",
    }
    try:
        raw = _run_git_process(command, (bundle_fd,), environment, budget)
    except BaseException as exc:
        raise _bundle_refused(exc)
    heads: list[tuple[str, str]] = []
    for record in raw.splitlines():
        try:
            oid_raw, name_raw = record.split(b" ", 1)
            oid = oid_raw.decode("ascii")
            name = name_raw.decode("utf-8")
        except (ValueError, UnicodeDecodeError) as exc:
            raise _bundle_refused(exc)
        if (
            re.fullmatch(rf"[0-9a-f]{{{oid_length}}}", oid) is None
            or (name != "HEAD" and not name.startswith("refs/"))
            or any(ord(character) < 32 or ord(character) == 127 for character in name)
        ):
            raise _bundle_refused()
        heads.append((name, oid))
        if len(heads) > _BUNDLE_REF_LIMIT + 1:
            raise _bundle_refused()
    if len({name for name, _oid in heads}) != len(heads):
        raise _bundle_refused()
    return tuple(sorted(heads))


def _verify_bundle_checksum(
    bundle_fd: int, object_format: str, budget: OperationBudget,
) -> None:
    metadata = os.fstat(bundle_fd)
    trailer_size = 20 if object_format == "sha1" else 32
    header_limit = min(metadata.st_size, 1024 * 1024)
    header = os.pread(bundle_fd, header_limit, 0)
    separator = header.find(b"\n\n")
    if separator < 0:
        raise _bundle_refused()
    pack_offset = separator + 2
    pack_size = metadata.st_size - pack_offset
    if pack_size <= trailer_size or os.pread(bundle_fd, 4, pack_offset) != b"PACK":
        raise _bundle_refused()
    digest = hashlib.sha1() if object_format == "sha1" else hashlib.sha256()
    remaining = pack_size - trailer_size
    offset = pack_offset
    while remaining:
        budget.check()
        chunk = os.pread(bundle_fd, min(65536, remaining), offset)
        if not chunk:
            raise _bundle_refused()
        digest.update(chunk)
        offset += len(chunk)
        remaining -= len(chunk)
    trailer = os.pread(bundle_fd, trailer_size, offset)
    if len(trailer) != trailer_size or trailer != digest.digest():
        raise _bundle_refused()
    budget.charge_file_read(pack_size)


def _verify_bundle_file(
    repository_fd: int, git_fd: int, bundle_fd: int, budget: OperationBudget,
) -> None:
    command = [
        "/usr/bin/git", "--no-replace-objects",
        f"--git-dir=/proc/self/fd/{git_fd}", f"--work-tree=/proc/self/fd/{repository_fd}",
        "--no-optional-locks", "-c", "core.hooksPath=/dev/null",
        "-c", "credential.helper=", "-c", "credential.interactive=false",
        "-c", "protocol.allow=never", "bundle", "verify", f"/proc/self/fd/{bundle_fd}",
    ]
    environment = {
        "PATH": "/usr/bin:/bin", "HOME": "/nonexistent", "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8", "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "/bin/false",
    }
    try:
        _run_git_process(
            command, (repository_fd, git_fd, bundle_fd), environment, budget,
        )
    except BaseException as exc:
        raise _bundle_refused(exc)


def _path_compound_forms(component: str) -> frozenset[str]:
    folded = unicodedata.normalize("NFC", component).casefold()
    tokens = tuple(filter(None, re.split(r"[^a-z0-9]+", folded)))
    forms: set[str] = set(tokens)
    for start in range(len(tokens)):
        joined = ""
        for token in tokens[start:]:
            joined += token
            forms.add(joined)
    return frozenset(forms)


def _bundle_path_policy(path: str) -> str:
    if (
        not path or not path.isascii() or path.startswith("/") or "\\" in path or "//" in path
        or unicodedata.normalize("NFC", path) != path
        or any(unicodedata.category(character)[0] in {"C", "Z"} for character in path)
    ):
        raise _bundle_refused()
    components = path.split("/")
    if any(component in {"", ".", ".."} for component in components):
        raise _bundle_refused()
    normalized = [unicodedata.normalize("NFC", component).casefold() for component in components]
    filename = normalized[-1]
    docs_prose = (
        normalized[0] == "docs"
        and filename.endswith((".md", ".rst", ".txt"))
    )
    protected_metadata = filename == "project.metadata.json"
    protected_sops = filename.endswith(".sops.json")
    protected_evidence = (
        len(normalized) == 3
        and normalized[:2] == ["recovery", "evidence"]
        and re.fullmatch(r"svc_[0-9a-f]{32}[.]json", filename) is not None
    )
    compact_components: list[str] = []
    for index, component in enumerate(normalized):
        compact = "".join(
            character for character in component
            if character.isascii() and character.isalnum()
        )
        compact_components.append(compact)
        if docs_prose and index > 0:
            continue
        if (
            index == len(normalized) - 1
            and (protected_metadata or protected_sops or protected_evidence)
        ):
            continue
        if not _path_compound_forms(component).isdisjoint(
            _BUNDLE_FORBIDDEN_PATH_COMPOUNDS,
        ):
            raise _bundle_refused()
    if len(compact_components) >= 4:
        for index in range(len(compact_components) - 3):
            if compact_components[index:index + 4] == ["run", "wildstone", "secrets", "current"]:
                raise _bundle_refused()
    if (
        filename.endswith(_BUNDLE_FORBIDDEN_EXTENSIONS)
        or _BUNDLE_FORBIDDEN_FILE_SUFFIX.search(filename)
    ):
        raise _bundle_refused()
    return "/".join(normalized)


def _duplicate_free_json(raw: bytes) -> Any:
    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise _bundle_refused()
            result[key] = value
        return result

    try:
        return json.loads(
            raw, object_pairs_hook=unique,
            parse_constant=lambda _value: (_ for _ in ()).throw(_bundle_refused()),
        )
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError, MemoryError, ValueError) as exc:
        if str(exc) == _BUNDLE_ERROR:
            raise
        raise _bundle_refused(exc)


def _json_contains_plaintext(value: Any, depth: int = 0) -> bool:
    if depth > 32:
        raise _bundle_refused()
    if isinstance(value, dict):
        for key, item in value.items():
            if type(key) is not str:
                raise _bundle_refused()
            if _BUNDLE_CREDENTIAL_KEY.search(key):
                if (
                    type(item) is str and item
                    and _BUNDLE_EXTERNAL_REFERENCE.fullmatch(item) is None
                    and not item.startswith("ENC[")
                ):
                    return True
            if _json_contains_plaintext(item, depth + 1):
                return True
    elif isinstance(value, list):
        return any(_json_contains_plaintext(item, depth + 1) for item in value)
    elif value is not None and type(value) not in (str, int, float, bool):
        raise _bundle_refused()
    return False


def _bundle_content_policy(path: str, content: bytes) -> Any | None:
    if len(content) > _BUNDLE_BLOB_BYTES:
        raise _bundle_refused()
    lower_path = unicodedata.normalize("NFKC", path).casefold()
    if lower_path.endswith(".sops.json"):
        _ciphertext_recipients(content)
        if _json_contains_plaintext(_duplicate_free_json(content)):
            raise _bundle_refused()
        return
    if lower_path.startswith("recovery/evidence/") and lower_path.endswith(".json"):
        try:
            evidence = _validate_backup_evidence_document(content)
        except ValueError as exc:
            raise _bundle_refused(exc)
        if lower_path != f"recovery/evidence/{evidence.service_id}.json":
            raise _bundle_refused()
        return evidence
    if lower_path.endswith("project.metadata.json"):
        document = _duplicate_free_json(content)
        if type(document) is not dict or _json_contains_plaintext(document):
            raise _bundle_refused()
        return
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _bundle_refused(exc)
    lowered = text.casefold()
    if lower_path.rsplit("/", 1)[-1] == ".gitattributes":
        for line in text.splitlines():
            active = line.split("#", 1)[0]
            if re.search(r"(?:^|\s)[-!]?(?:filter)(?:=|\s|$)", active, re.IGNORECASE):
                raise _bundle_refused()
    if (
        "-----begin private key-----" in lowered
        or "/run/wildstone/secrets/current" in lowered
        or re.search(r"[a-z][a-z0-9+.-]*://[^/\s:@]+:[^@\s]+@", text, re.IGNORECASE)
        or re.search(r"(?:^|\s)password\s*=\s*[^$\s][^\s]*", text, re.IGNORECASE)
    ):
        raise _bundle_refused()
    if lower_path.endswith(".json"):
        if _json_contains_plaintext(_duplicate_free_json(content)):
            raise _bundle_refused()
        return
    for match in re.finditer(
        r"(?im)^\s*[\"']?(password|passwd|pwd|secret|token|credential|api_key|"
        r"access_key|private_key)[\"']?\s*[:=]\s*([^#\r\n]*)",
        text,
    ):
        value = match.group(2).strip().strip("\"'")
        if value and _BUNDLE_EXTERNAL_REFERENCE.fullmatch(value) is None:
            raise _bundle_refused()


def _new_bundle_budget(runner: RecoveryRunner | None = None) -> OperationBudget:
    elapsed = 60.0 if runner is None else runner.timeout_seconds
    output = 768 * 1024 * 1024 if runner is None else runner.max_output
    return OperationBudget.start(OperationLimits(
        elapsed_seconds=elapsed, filesystem_entries=16384, filesystem_files=16384,
        filesystem_bytes=768 * 1024 * 1024, validation_objects=524288,
        git_calls=50000, git_output_bytes=output,
        subprocesses=50000, subprocess_output_bytes=output,
        subprocess_seconds=elapsed,
    ))


def _scan_bundle_repository(
    repository: Path, budget: OperationBudget | None = None, *,
    repository_fd: int | None = None, git_fd: int | None = None,
) -> tuple[str, str, tuple[tuple[str, str], ...]]:
    owned_repository_fd = repository_fd is None
    owned_git_fd = git_fd is None
    if (repository_fd is None) != (git_fd is None):
        raise _bundle_refused()
    if budget is None:
        budget = _new_bundle_budget()
    try:
        if repository_fd is None:
            repository_fd = os.open(repository, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
            git_fd = os.open(".git", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=repository_fd)
        assert git_fd is not None
        _reject_git_object_indirection(git_fd)
        snapshot = _bundle_ref_snapshot(repository_fd, git_fd, budget)
        object_format, _head, _refs = snapshot
        oid_length = 40 if object_format == "sha1" else 64
        raw_commits = _bundle_git(repository_fd, git_fd, ("rev-list", "--all", "HEAD"), budget)
        commits: list[str] = []
        for raw in raw_commits.splitlines():
            try:
                commit = raw.decode("ascii")
            except UnicodeDecodeError as exc:
                raise _bundle_refused(exc)
            if re.fullmatch(rf"[0-9a-f]{{{oid_length}}}", commit) is None:
                raise _bundle_refused()
            if commit not in commits:
                commits.append(commit)
                if len(commits) > _BUNDLE_COMMIT_LIMIT:
                    raise _bundle_refused()
        if not commits:
            raise _bundle_refused()
        reachable_commits = frozenset(commits)
        entry_count = 0
        blob_bytes = 0
        checked_blobs: set[tuple[str, str]] = set()
        for commit in commits:
            kind = _bundle_git(repository_fd, git_fd, ("cat-file", "-t", commit), budget)
            if kind != b"commit\n":
                raise _bundle_refused()
            tree = _bundle_git(repository_fd, git_fd, ("ls-tree", "-rz", "--full-tree", commit), budget)
            normalized_paths: set[str] = set()
            for record in tree.split(b"\0"):
                if not record:
                    continue
                entry_count += 1
                budget.charge_validation_object()
                if entry_count > _BUNDLE_ENTRY_LIMIT:
                    raise _bundle_refused()
                try:
                    header, raw_path = record.split(b"\t", 1)
                    mode_raw, kind_raw, oid_raw = header.split(b" ", 2)
                    mode = mode_raw.decode("ascii")
                    object_kind = kind_raw.decode("ascii")
                    oid = oid_raw.decode("ascii")
                    path = raw_path.decode("utf-8")
                except (ValueError, UnicodeDecodeError) as exc:
                    raise _bundle_refused(exc)
                if (
                    mode not in {"100644", "100755"} or object_kind != "blob"
                    or re.fullmatch(rf"[0-9a-f]{{{oid_length}}}", oid) is None
                ):
                    raise _bundle_refused()
                normalized = _bundle_path_policy(path)
                if normalized in normalized_paths:
                    raise _bundle_refused()
                normalized_paths.add(normalized)
                if normalized.endswith("project.metadata.json"):
                    if path != normalized:
                        raise _bundle_refused()
                    content_class = "metadata"
                elif normalized.startswith("recovery/evidence/"):
                    if path != normalized:
                        raise _bundle_refused()
                    content_class = "evidence"
                elif normalized.endswith(".sops.json"):
                    if path != normalized:
                        raise _bundle_refused()
                    content_class = "sops"
                else:
                    content_class = "definition"
                blob_key = (oid, content_class)
                if blob_key in checked_blobs and content_class != "metadata":
                    continue
                if len(checked_blobs) >= _BUNDLE_BLOB_LIMIT:
                    raise _bundle_refused()
                content = _bundle_git(repository_fd, git_fd, ("cat-file", "blob", oid), budget)
                blob_bytes += len(content)
                if blob_bytes > _BUNDLE_TOTAL_BLOB_BYTES:
                    raise _bundle_refused()
                evidence = _bundle_content_policy(path, content)
                if content_class == "metadata":
                    try:
                        service_id, project_name, _host = _backup_metadata_service(content)
                    except ValueError as exc:
                        raise _bundle_refused(exc)
                    if path != f"projects/{project_name}/project.metadata.json":
                        raise _bundle_refused()
                    metadata_evidence = _BackupEvidence(
                        1, service_id, commit, "2000-01-01T00:00:00Z", "opaque-id",
                        "not-tested", hashlib.sha256(content).hexdigest(),
                    )
                    try:
                        _validate_backup_evidence_linkage(
                            metadata_evidence, git_fd, repository_fd, budget,
                        )
                    except ValueError as exc:
                        raise _bundle_refused(exc)
                if evidence is not None:
                    if evidence.configuration_commit not in reachable_commits:
                        raise _bundle_refused()
                    try:
                        _validate_backup_evidence_linkage(
                            evidence, git_fd, repository_fd, budget,
                        )
                    except ValueError as exc:
                        raise _bundle_refused(exc)
                checked_blobs.add(blob_key)
        if _bundle_ref_snapshot(repository_fd, git_fd, budget) != snapshot:
            raise _bundle_refused()
        return snapshot
    except ValueError as exc:
        if str(exc) == _BUNDLE_ERROR:
            raise
        raise _bundle_refused(exc)
    except BaseException as exc:
        raise _bundle_refused(exc)
    finally:
        if owned_git_fd and git_fd is not None:
            os.close(git_fd)
        if owned_repository_fd and repository_fd is not None:
            os.close(repository_fd)


_BUNDLE_RECOVERY_ERROR = "repository bundle recovery required"
_BUNDLE_MAX_FILE_BYTES = 768 * 1024 * 1024
_AT_FDCWD = -100
_AT_SYMLINK_FOLLOW = 0x400


def _bundle_file_identity(metadata: os.stat_result) -> tuple[int, int, int, int, int, int, int, int]:
    return (
        metadata.st_dev, metadata.st_ino, metadata.st_mode, metadata.st_nlink,
        metadata.st_uid, metadata.st_size, metadata.st_mtime_ns, metadata.st_ctime_ns,
    )


def _snapshot_bundle_fd(descriptor: int, budget: OperationBudget) -> tuple[tuple[int, ...], str]:
    before = os.fstat(descriptor)
    if (
        not stat.S_ISREG(before.st_mode) or before.st_nlink != 1
        or before.st_uid != os.geteuid() or before.st_mode & 0o777 != 0o600
        or before.st_size < 1 or before.st_size > _BUNDLE_MAX_FILE_BYTES
    ):
        raise _bundle_refused()
    budget.ensure_filesystem_bytes(before.st_size)
    digest = hashlib.sha256()
    offset = 0
    while offset < before.st_size:
        budget.check()
        chunk = os.pread(descriptor, min(65536, before.st_size - offset), offset)
        if not chunk:
            raise _bundle_refused()
        digest.update(chunk)
        offset += len(chunk)
    if os.pread(descriptor, 1, offset) or _bundle_file_identity(os.fstat(descriptor)) != _bundle_file_identity(before):
        raise _bundle_refused()
    budget.charge_file_read(offset)
    return _bundle_file_identity(before), digest.hexdigest()


def _link_retained_file(descriptor: int, parent_fd: int, name: str) -> None:
    if not name or "/" in name or "\0" in name:
        raise _bundle_refused()
    libc = ctypes.CDLL(None, use_errno=True)
    function = getattr(libc, "linkat", None)
    if function is None:
        raise _bundle_refused()
    function.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_int]
    function.restype = ctypes.c_int
    source = f"/proc/self/fd/{descriptor}".encode("ascii")
    if function(_AT_FDCWD, source, parent_fd, name.encode("utf-8"), _AT_SYMLINK_FOLLOW) != 0:
        raise _bundle_refused(OSError(ctypes.get_errno(), "retained bundle link failed"))


def _same_inode(left: os.stat_result, right: os.stat_result) -> bool:
    return (left.st_dev, left.st_ino) == (right.st_dev, right.st_ino)


def _unlink_owned(parent_fd: int, name: str | None, descriptor: int) -> bool:
    if name is None:
        return True
    try:
        visible = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return True
    if not _same_inode(visible, os.fstat(descriptor)):
        return False
    os.unlink(name, dir_fd=parent_fd)
    return True


def _restore_previous_bundle(
    parent_fd: int, output_name: str, backup_name: str | None, old_fd: int,
    old_digest: str, budget: OperationBudget,
) -> bool:
    try:
        if backup_name is None:
            visible = os.stat(output_name, dir_fd=parent_fd, follow_symlinks=False)
            if not _same_inode(visible, os.fstat(old_fd)):
                return False
        else:
            os.replace(backup_name, output_name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
        os.fsync(parent_fd)
        restored_fd = os.open(output_name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent_fd)
        try:
            metadata, digest = _snapshot_bundle_fd(restored_fd, budget)
            return _same_inode(os.fstat(old_fd), os.fstat(restored_fd)) and digest == old_digest and metadata[5] > 0
        finally:
            os.close(restored_fd)
    except BaseException:
        return False


def _publish_bundle_fd(
    parent_fd: int, output_name: str, held_name: str, bundle_fd: int,
    expected_identity: tuple[int, ...], expected_digest: str, budget: OperationBudget,
) -> None:
    install_name = f".snapshot-install-{secrets.token_hex(12)}"
    backup_name: str | None = None
    recovery_candidate_name: str | None = None
    old_fd = -1
    old_digest = ""
    published = False
    publication_durable = False
    committed = False
    try:
        identity, digest = _snapshot_bundle_fd(bundle_fd, budget)
        if identity != expected_identity or digest != expected_digest:
            raise _bundle_refused()
        _link_retained_file(bundle_fd, parent_fd, install_name)
        if not _unlink_owned(parent_fd, held_name, bundle_fd):
            raise _bundle_refused()
        identity, digest = _snapshot_bundle_fd(bundle_fd, budget)
        if digest != expected_digest:
            raise _bundle_refused()
        publication_identity = identity
        try:
            old_fd = os.open(output_name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent_fd)
        except FileNotFoundError:
            pass
        else:
            old_metadata = os.fstat(old_fd)
            if (
                not stat.S_ISREG(old_metadata.st_mode) or old_metadata.st_nlink != 1
                or old_metadata.st_uid != os.geteuid() or old_metadata.st_mode & 0o777 != 0o600
            ):
                raise _bundle_refused()
            _old_identity, old_digest = _snapshot_bundle_fd(old_fd, budget)
            backup_name = f".snapshot-backup-{secrets.token_hex(12)}"
            _link_retained_file(old_fd, parent_fd, backup_name)
            os.fsync(parent_fd)
            if not _same_inode(
                os.stat(output_name, dir_fd=parent_fd, follow_symlinks=False), os.fstat(old_fd),
            ):
                raise _bundle_refused()
        os.replace(install_name, output_name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
        published = True
        os.fsync(parent_fd)
        readback_fd = os.open(output_name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent_fd)
        try:
            readback_identity, readback_digest = _snapshot_bundle_fd(readback_fd, budget)
            if (
                not _same_inode(os.fstat(readback_fd), os.fstat(bundle_fd))
                or readback_identity[:6] != publication_identity[:6]
                or readback_digest != expected_digest
            ):
                raise _bundle_refused()
        finally:
            os.close(readback_fd)
        publication_durable = True
        if backup_name is not None:
            os.unlink(backup_name, dir_fd=parent_fd)
            backup_name = None
            os.fsync(parent_fd)
        committed = True
    except BaseException as exc:
        if publication_durable:
            raise ValueError(_BUNDLE_RECOVERY_ERROR) from exc
        try:
            visible = os.stat(output_name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            visible = None
        except OSError as classify_exc:
            raise ValueError(_BUNDLE_RECOVERY_ERROR) from classify_exc
        if visible is not None and _same_inode(visible, os.fstat(bundle_fd)):
            # A rename can have completed even when an injected wrapper raises.
            published = True
        elif backup_name is not None:
            if visible is None or old_fd < 0 or not _same_inode(visible, os.fstat(old_fd)):
                raise ValueError(_BUNDLE_RECOVERY_ERROR) from exc
            try:
                if not _unlink_owned(parent_fd, backup_name, old_fd):
                    raise OSError("prior artifact backup changed")
                os.fsync(parent_fd)
                backup_name = None
            except BaseException as cleanup_exc:
                raise ValueError(_BUNDLE_RECOVERY_ERROR) from cleanup_exc
        if published:
            try:
                recovery_candidate_name = f".snapshot-recovery-candidate-{secrets.token_hex(12)}"
                _link_retained_file(bundle_fd, parent_fd, recovery_candidate_name)
                os.fsync(parent_fd)
            except BaseException as preserve_exc:
                raise ValueError(_BUNDLE_RECOVERY_ERROR) from preserve_exc
            if old_fd >= 0:
                restored = _restore_previous_bundle(
                    parent_fd, output_name, backup_name, old_fd, old_digest, budget,
                )
                if restored:
                    backup_name = None
                else:
                    raise ValueError(_BUNDLE_RECOVERY_ERROR) from exc
            else:
                try:
                    visible = os.stat(output_name, dir_fd=parent_fd, follow_symlinks=False)
                    if not _same_inode(visible, os.fstat(bundle_fd)):
                        raise OSError("published bundle identity changed")
                    os.unlink(output_name, dir_fd=parent_fd)
                    os.fsync(parent_fd)
                except BaseException as cleanup_exc:
                    raise ValueError(_BUNDLE_RECOVERY_ERROR) from cleanup_exc
            try:
                os.unlink(recovery_candidate_name, dir_fd=parent_fd)
                os.fsync(parent_fd)
                recovery_candidate_name = None
            except BaseException as cleanup_exc:
                raise ValueError(_BUNDLE_RECOVERY_ERROR) from cleanup_exc
        if isinstance(exc, ValueError) and str(exc) in {_BUNDLE_ERROR, _BUNDLE_RECOVERY_ERROR}:
            raise
        raise _bundle_refused(exc)
    finally:
        if not committed:
            try:
                _unlink_owned(parent_fd, install_name, bundle_fd)
            except OSError:
                pass
        if backup_name is not None and old_fd >= 0:
            # Preserve the exact prior artifact when durable classification is ambiguous.
            pass
        if old_fd >= 0:
            os.close(old_fd)


def _exact_ancestry_from(path: Path, peer: Path) -> int:
    path_parts = path.parts
    peer_parts = peer.parts
    common_parts = 0
    common_bound = min(len(path_parts), len(peer_parts))
    while common_parts < common_bound:
        if path_parts[common_parts] != peer_parts[common_parts]:
            break
        common_parts += 1
    path_final = len(path_parts) - 1
    first_path_only = common_parts
    # When this path is entirely shared, its final directory is still the
    # protected endpoint (and, for output, the publication namespace).
    return min(max(first_path_only, 1), path_final)


def snapshot_repository(
    repo: Path, output: Path, runner: RecoveryRunner, *,
    operation_budget: OperationBudget | None = None,
) -> None:
    repository = _canonical_path_input(repo, _BUNDLE_ERROR)
    destination = _canonical_path_input(output, _BUNDLE_ERROR)
    if (
        not destination.name
        or destination == repository
        or repository in destination.parents
        or destination in repository.parents
    ):
        raise _bundle_refused()
    repository_fd = git_fd = output_parent_fd = bundle_fd = -1
    repository_chain: _RetainedDirectoryChain | None = None
    output_chain: _RetainedDirectoryChain | None = None
    temporary_name = f".snapshot-create-{secrets.token_hex(12)}"
    held_name = f".snapshot-held-{secrets.token_hex(12)}"
    if operation_budget is not None and type(operation_budget) is not OperationBudget:
        raise _bundle_refused()
    separation_budget = operation_budget or _new_bundle_budget(runner)
    if runner._active_budget is not None:
        raise _bundle_refused()
    runner._active_budget = separation_budget
    try:
        repository_chain = _RetainedDirectoryChain.open(repository, create=False)
        repository_fd = repository_chain.descriptor
        repository_identity = _directory_identity(os.fstat(repository_fd))
        repository_full_identity = _full_identity(os.fstat(repository_fd))
        git_fd = os.open(
            ".git", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
            dir_fd=repository_fd,
        )
        git_identity = _directory_identity(os.fstat(git_fd))
        separation_snapshot = _scan_bundle_repository(
            repository, separation_budget, repository_fd=repository_fd, git_fd=git_fd,
        )
        if runner.repository_status_descriptors(repository_fd, git_fd):
            raise ValueError("repository must be clean, including untracked files")
        output_chain = _RetainedDirectoryChain.open(destination.parent, create=True)
        output_parent_fd = output_chain.descriptor
        repository_chain.refresh()
        temporary_fd = os.open(
            temporary_name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
            dir_fd=output_parent_fd,
        )
        os.close(temporary_fd)
        runner.create_bundle_descriptors(
            repository_fd, git_fd, output_parent_fd, temporary_name,
        )
        bundle_fd = os.open(
            temporary_name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC,
            dir_fd=output_parent_fd,
        )
        metadata = os.fstat(bundle_fd)
        if (
            not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1
            or metadata.st_uid != os.geteuid()
        ):
            raise _bundle_refused()
        os.fchmod(bundle_fd, 0o600)
        os.fsync(bundle_fd)
        os.replace(
            temporary_name, held_name,
            src_dir_fd=output_parent_fd, dst_dir_fd=output_parent_fd,
        )
        if not _same_inode(
            os.stat(held_name, dir_fd=output_parent_fd, follow_symlinks=False),
            os.fstat(bundle_fd),
        ):
            raise _bundle_refused()
        # Establish the ancestry baseline only after all owned pre-verification
        # namespace creation; no path component should change before publication.
        repository_chain.refresh()
        output_chain.refresh()
        bundle_identity, bundle_digest = _snapshot_bundle_fd(bundle_fd, separation_budget)
        object_format, head, refs = separation_snapshot
        oid_length = 40 if object_format == "sha1" else 64
        expected_heads = tuple(sorted((*refs, ("HEAD", head))))
        if _bundle_file_heads(bundle_fd, oid_length, separation_budget) != expected_heads:
            raise _bundle_refused()
        _verify_bundle_checksum(bundle_fd, object_format, separation_budget)
        _verify_bundle_file(repository_fd, git_fd, bundle_fd, separation_budget)
        if runner.repository_status_descriptors(repository_fd, git_fd):
            raise ValueError("repository must be clean, including untracked files")
        if _scan_bundle_repository(
            repository, separation_budget, repository_fd=repository_fd, git_fd=git_fd,
        ) != separation_snapshot:
            raise _bundle_refused()
        try:
            visible_repository_identity = _directory_identity(os.stat(repository, follow_symlinks=False))
            visible_git_identity = _directory_identity(os.stat(".git", dir_fd=repository_fd, follow_symlinks=False))
        except OSError as exc:
            raise _bundle_refused(exc)
        if (
            visible_repository_identity != repository_identity
            or visible_git_identity != git_identity
            or _full_identity(os.fstat(repository_fd)) != repository_full_identity
            or _directory_identity(os.fstat(repository_fd)) != repository_identity
            or _directory_identity(os.fstat(git_fd)) != git_identity
        ):
            raise _bundle_refused()
        repository_exact_from = _exact_ancestry_from(repository, destination.parent)
        output_exact_from = _exact_ancestry_from(destination.parent, repository)
        repository_chain.revalidate(exact_from=repository_exact_from)
        output_chain.revalidate(exact_from=output_exact_from)
        _publish_bundle_fd(
            output_parent_fd, destination.name, held_name, bundle_fd,
            bundle_identity, bundle_digest, separation_budget,
        )
        repository_chain.revalidate()
        output_chain.revalidate()
    except ValueError:
        raise
    except BaseException as exc:
        raise _bundle_refused(exc)
    finally:
        runner._active_budget = None
        if output_parent_fd >= 0:
            if bundle_fd >= 0:
                for name in (temporary_name, held_name):
                    try:
                        if not _unlink_owned(output_parent_fd, name, bundle_fd):
                            os.unlink(name, dir_fd=output_parent_fd)
                    except FileNotFoundError:
                        pass
                    except OSError:
                        pass
            else:
                try:
                    os.unlink(temporary_name, dir_fd=output_parent_fd)
                except FileNotFoundError:
                    pass
        if bundle_fd >= 0:
            os.close(bundle_fd)
        if output_chain is not None:
            output_chain.close()
        elif output_parent_fd >= 0:
            os.close(output_parent_fd)
        if git_fd >= 0:
            os.close(git_fd)
        if repository_chain is not None:
            repository_chain.close()
        elif repository_fd >= 0:
            os.close(repository_fd)


def _parse_escrow(plaintext: bytes) -> bytes:
    if len(plaintext) > 128 * 1024:
        raise ValueError("custody document exceeds size limit")

    def unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
        value: dict[str, object] = {}
        for key, item in pairs:
            if key in value:
                raise ValueError("custody document contains duplicate fields")
            value[key] = item
        return value

    try:
        document = json.loads(plaintext, object_pairs_hook=unique_object)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError("custody document must be UTF-8 JSON") from error
    if not isinstance(document, dict) or set(document) != {"identity", "schema_version"}:
        raise ValueError("custody document schema is invalid")
    if type(document["schema_version"]) is not int or document["schema_version"] != 1:
        raise ValueError("custody document schema version is invalid")
    identity = document["identity"]
    if not isinstance(identity, str) or not identity or len(identity.encode("utf-8")) > 64 * 1024:
        raise ValueError("custody identity is invalid")
    return identity.encode("utf-8")


def _ciphertext_recipients(ciphertext: bytes) -> list[str]:
    if len(ciphertext) > 4 * 1024 * 1024:
        raise ValueError("ciphertext exceeds size limit")
    try:
        document = json.loads(ciphertext)
        entries = document["sops"]["age"]
        recipients = [entry["recipient"] for entry in entries]
    except (UnicodeDecodeError, json.JSONDecodeError, KeyError, TypeError) as error:
        raise ValueError("ciphertext metadata is invalid") from error
    if not recipients or any(not isinstance(item, str) for item in recipients):
        raise ValueError("ciphertext metadata is invalid")
    return recipients


def _secure_restored_evidence(repository: Path) -> None:
    """Restore Git's non-executable mode to the evidence API's private 0600 mode."""

    repository_fd = os.open(repository, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    recovery_fd = evidence_fd = -1
    try:
        try:
            recovery_fd = os.open(
                "recovery", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                dir_fd=repository_fd,
            )
            evidence_fd = os.open(
                "evidence", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                dir_fd=recovery_fd,
            )
        except FileNotFoundError:
            return
        with os.scandir(evidence_fd) as entries:
            names = [entry.name for entry in islice(entries, 4097)]
        if len(names) > 4096:
            raise ValueError("restored evidence namespace is invalid")
        for name in names:
            if re.fullmatch(r"svc_[0-9a-f]{32}[.]json", name) is None:
                raise ValueError("restored evidence namespace is invalid")
            descriptor = os.open(
                name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                dir_fd=evidence_fd,
            )
            try:
                metadata = os.fstat(descriptor)
                if (
                    not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1
                    or metadata.st_uid != os.geteuid()
                ):
                    raise ValueError("restored evidence file is invalid")
                os.fchmod(descriptor, 0o600)
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        os.fsync(evidence_fd)
    finally:
        if evidence_fd >= 0:
            os.close(evidence_fd)
        if recovery_fd >= 0:
            os.close(recovery_fd)
        os.close(repository_fd)


def restore(
    snapshot: Path,
    custody_export: Path,
    recovery_identity: Path,
    destination: Path,
    runner: RecoveryRunner,
) -> None:
    snapshot_path = _canonical_path_input(snapshot, "restore path refused")
    custody_path = _canonical_path_input(custody_export, "restore path refused")
    recovery_identity_path = _canonical_path_input(recovery_identity, "restore path refused")
    target = _canonical_path_input(destination, "restore path refused")
    if not target.name:
        raise ValueError("restore destination must be empty")
    parent_descriptor = _open_absolute_directory(target.parent, create=True)
    bound_runner = isinstance(runner, RecoveryRunner)
    if bound_runner:
        if runner._active_budget is not None:
            os.close(parent_descriptor)
            raise ValueError("restore operation refused")
        runner._active_budget = _new_bundle_budget(runner)
    operation_budget = runner._active_budget if bound_runner else _new_bundle_budget()
    assert operation_budget is not None
    snapshot_chain = custody_chain = recovery_identity_chain = None
    snapshot_fd = custody_fd = recovery_identity_fd = -1
    staging_name: str | None = None
    staging_descriptor: int | None = None
    try:
        try:
            target_metadata = os.stat(
                target.name, dir_fd=parent_descriptor, follow_symlinks=False
            )
        except FileNotFoundError:
            target_exists = False
        else:
            target_exists = True
            if not stat.S_ISDIR(target_metadata.st_mode):
                raise ValueError("restore destination must be empty")
            target_descriptor = os.open(
                target.name,
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                dir_fd=parent_descriptor,
            )
            try:
                if os.listdir(target_descriptor):
                    raise ValueError("restore destination must be empty")
            finally:
                os.close(target_descriptor)

        snapshot_chain, snapshot_fd = _open_retained_regular(snapshot_path)
        custody_chain, custody_fd = _open_retained_regular(custody_path)
        recovery_identity_chain, recovery_identity_fd = _open_retained_regular(recovery_identity_path)
        snapshot_identity, snapshot_digest = _snapshot_bundle_fd(snapshot_fd, operation_budget)
        encrypted, custody_identity, custody_digest = _read_retained_file(
            custody_fd, 4 * 1024 * 1024, operation_budget,
        )
        _recovery_bytes, recovery_identity_snapshot, recovery_identity_digest = _read_retained_file(
            recovery_identity_fd, 64 * 1024, operation_budget,
        )
        identity = _parse_escrow(
            runner.decrypt_custody_descriptor(encrypted, recovery_identity_fd)
        )
        recipient = _validate_recipient(
            runner.recipient_for_identity(identity), "derived"
        )
        current_snapshot_identity, current_snapshot_digest = _snapshot_bundle_fd(
            snapshot_fd, operation_budget,
        )
        current_custody = _read_retained_file(custody_fd, 4 * 1024 * 1024, operation_budget)
        current_recovery = _read_retained_file(recovery_identity_fd, 64 * 1024, operation_budget)
        if (
            current_snapshot_identity != snapshot_identity or current_snapshot_digest != snapshot_digest
            or current_custody[1:] != (custody_identity, custody_digest)
            or current_recovery[1:] != (recovery_identity_snapshot, recovery_identity_digest)
        ):
            raise ValueError("restore input changed")
        snapshot_chain.revalidate(watch_final=True)
        custody_chain.revalidate(watch_final=True)
        recovery_identity_chain.revalidate(watch_final=True)

        staging_name = f".restore-{secrets.token_hex(12)}"
        os.mkdir(staging_name, 0o700, dir_fd=parent_descriptor)
        staging_descriptor = os.open(
            staging_name,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
            dir_fd=parent_descriptor,
        )
        snapshot_chain.refresh()
        custody_chain.refresh()
        recovery_identity_chain.refresh()
        staging = Path(f"/proc/{os.getpid()}/fd/{staging_descriptor}")
        repository = staging / "repository"
        runner.clone_bundle_descriptor(snapshot_fd, staging_descriptor, "repository")
        final_snapshot_identity, final_snapshot_digest = _snapshot_bundle_fd(
            snapshot_fd, operation_budget,
        )
        if final_snapshot_identity != snapshot_identity or final_snapshot_digest != snapshot_digest:
            raise ValueError("restore input changed")
        _secure_restored_evidence(repository)
        custody = staging / "custody"
        custody.mkdir(mode=0o700)
        os.chmod(custody, 0o700)
        restored_identity = custody / "age.key"
        _atomic_write(restored_identity, identity)

        policy = repository / ".sops.yaml"
        if policy.is_symlink() or not policy.is_file():
            raise ValueError("SOPS policy is missing")
        policy_recipients = [
            line.split(":", 1)[1].strip()
            for line in policy.read_text(encoding="utf-8").splitlines()
            if line.strip().startswith("age:")
        ]
        if policy_recipients != [recipient]:
            raise ValueError("SOPS policy does not match restored identity")
        for ciphertext_path in sorted(repository.rglob("*.sops.json")):
            if ciphertext_path.is_symlink() or not ciphertext_path.is_file():
                raise ValueError("ciphertext must be a regular file")
            ciphertext = ciphertext_path.read_bytes()
            if _ciphertext_recipients(ciphertext) != [recipient]:
                raise ValueError("ciphertext recipient does not match restored identity")
            runner.decrypt_sops(ciphertext, restored_identity)

        final_snapshot_identity, final_snapshot_digest = _snapshot_bundle_fd(snapshot_fd, operation_budget)
        final_custody = _read_retained_file(custody_fd, 4 * 1024 * 1024, operation_budget)
        final_recovery = _read_retained_file(recovery_identity_fd, 64 * 1024, operation_budget)
        if (
            final_snapshot_identity != snapshot_identity or final_snapshot_digest != snapshot_digest
            or final_custody[1:] != (custody_identity, custody_digest)
            or final_recovery[1:] != (recovery_identity_snapshot, recovery_identity_digest)
        ):
            raise ValueError("restore input changed")
        snapshot_chain.revalidate(watch_final=True)
        custody_chain.revalidate(watch_final=True)
        recovery_identity_chain.revalidate(watch_final=True)
        if target_exists:
            os.rmdir(target.name, dir_fd=parent_descriptor)
        os.replace(
            staging_name,
            target.name,
            src_dir_fd=parent_descriptor,
            dst_dir_fd=parent_descriptor,
        )
        staging_name = None
    finally:
        for descriptor in (recovery_identity_fd, custody_fd, snapshot_fd):
            if descriptor >= 0:
                os.close(descriptor)
        for chain in (recovery_identity_chain, custody_chain, snapshot_chain):
            if chain is not None:
                chain.close()
        if staging_descriptor is not None:
            os.close(staging_descriptor)
        if staging_name is not None:
            shutil.rmtree(staging_name, ignore_errors=True, dir_fd=parent_descriptor)
        if bound_runner:
            runner._active_budget = None
        os.close(parent_descriptor)
