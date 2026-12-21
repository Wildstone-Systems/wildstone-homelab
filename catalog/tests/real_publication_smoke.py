"""Offline qualification of the real catalog publication lifecycle.

The driver owns one caller-supplied empty root, uses production render,
publication, ownership, backup-evidence, and repository-bundle interfaces, and
removes that root on every exit including ``BaseException``.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
import errno
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import resource
import selectors
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from typing import Iterator
import urllib.request

_MODULE_ROOT = Path(__file__).resolve().parents[2]
if str(_MODULE_ROOT) not in sys.path:
    sys.path.insert(0, str(_MODULE_ROOT))

from catalog.publication import (
    PUBLICATION_OPERATION_LIMITS, Publication, PublicationError, PublicationRequest,
)
from catalog.render import RenderBindings, canonical_project_digest, render_catalog_project
from catalog.schema import (
    CatalogProject, CatalogReference, OperationBudget, OperationLimits, OperationUsage,
    ValidationError,
)
from recovery.backup_evidence import validate_backup_evidence
from recovery.secret_custody import RecoveryRunner, snapshot_repository


CHECKOUT = Path(__file__).resolve().parents[2]
_CONCRETE_PATH = type(Path())
_HOST = "host_0123456789abcdef0123456789abcdef"
_SERVICE_MANAGED = "svc_0123456789abcdef0123456789abcdef"
_SERVICE_CUSTOM = "svc_abcdef0123456789abcdef0123456789"
_IMAGE = "docker.io/library/busybox@sha256:" + "1" * 64
_ERROR = "publication qualification refused"
_NETWORK_ERROR = "network disabled"
_MAX_COMMANDS = 2048
_MAX_OUTPUT = 4 * 1024 * 1024
_MAX_READS = 16384
_MAX_OPERATION_RECEIPTS = 2048
_MAX_ENTRIES = 4096
_MAX_BYTES = 64 * 1024 * 1024
_DEADLINE_SECONDS = 90.0
_SUPERVISOR_SECONDS = 150.0
_RLIMIT_AS = 2 * 1024 * 1024 * 1024
_RLIMIT_CPU = 120
_RLIMIT_FSIZE = 64 * 1024 * 1024
_RLIMIT_NOFILE = 128
_RLIMIT_NPROC = 256
_OWNED_GROUPS: set[int] = set()


class SmokeError(RuntimeError):
    """A fixed, redacted qualification refusal."""


class SmokeCleanupRequired(SmokeError):
    """Exact owned cleanup could not be proven complete."""


def _refused(cause: BaseException | None = None) -> SmokeError:
    error = SmokeError(_ERROR)
    if cause is not None:
        error.__cause__ = cause
    return error


def _deny_network(*_args: object, **_kwargs: object) -> None:
    raise SmokeError(_NETWORK_ERROR)


_NETWORK_LOCK = threading.RLock()
_NETWORK_USERS = 0
_NETWORK_ORIGINALS: tuple[object, ...] | None = None


@contextmanager
def denied_network() -> Iterator[None]:
    global _NETWORK_USERS, _NETWORK_ORIGINALS
    with _NETWORK_LOCK:
        if _NETWORK_USERS == 0:
            _NETWORK_ORIGINALS = (
                socket.socket, socket.create_connection, socket.getaddrinfo,
                urllib.request.urlopen, http.client.HTTPConnection, http.client.HTTPSConnection,
            )
            socket.socket = _deny_network  # type: ignore[assignment]
            socket.create_connection = _deny_network  # type: ignore[assignment]
            socket.getaddrinfo = _deny_network  # type: ignore[assignment]
            urllib.request.urlopen = _deny_network  # type: ignore[assignment]
            http.client.HTTPConnection = _deny_network  # type: ignore[assignment,misc]
            http.client.HTTPSConnection = _deny_network  # type: ignore[assignment,misc]
        _NETWORK_USERS += 1
    try:
        yield
    finally:
        with _NETWORK_LOCK:
            _NETWORK_USERS -= 1
            if _NETWORK_USERS == 0:
                assert _NETWORK_ORIGINALS is not None
                (
                    socket.socket, socket.create_connection, socket.getaddrinfo,
                    urllib.request.urlopen, http.client.HTTPConnection, http.client.HTTPSConnection,
                ) = _NETWORK_ORIGINALS  # type: ignore[assignment]
                _NETWORK_ORIGINALS = None


@contextmanager
def deterministic_environment() -> Iterator[None]:
    keys = {
        "GIT_AUTHOR_DATE": "2000-01-01T00:00:00Z",
        "GIT_COMMITTER_DATE": "2000-01-01T00:00:00Z",
        "TZ": "UTC", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8",
    }
    previous = {key: os.environ.get(key) for key in keys}
    os.environ.update(keys)
    try:
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


class _Budget:
    def __init__(self) -> None:
        self.deadline = time.monotonic() + _DEADLINE_SECONDS
        self.commands = 0
        self.output = 0
        self.reads = 0
        self.entries = 0
        self.bytes = 0
        self._operation_receipts: list[object] = []
        self._receipt_lock = threading.Lock()
        self.production = OperationBudget.start(OperationLimits(
            elapsed_seconds=_DEADLINE_SECONDS,
            filesystem_entries=_MAX_ENTRIES,
            filesystem_files=_MAX_ENTRIES,
            filesystem_bytes=_MAX_BYTES,
            validation_objects=1024 * 1024,
            git_calls=_MAX_COMMANDS,
            git_output_bytes=_MAX_OUTPUT,
            subprocesses=_MAX_COMMANDS,
            subprocess_output_bytes=_MAX_OUTPUT,
            subprocess_seconds=_DEADLINE_SECONDS,
        ))

    def check(self) -> None:
        if time.monotonic() >= self.deadline:
            raise _refused()

    def command(self) -> float:
        self.check()
        self.commands += 1
        if self.commands > _MAX_COMMANDS:
            raise _refused()
        return max(0.1, self.deadline - time.monotonic())

    def charge_output(self, size: int) -> None:
        self.reads += 1
        if self.reads > _MAX_READS:
            raise _refused()
        self.output += size
        if self.output > _MAX_OUTPUT:
            raise _refused()

    def scan(self, root: Path) -> None:
        descriptor = os.open(
            root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
        )
        try:
            def visit(current: int) -> None:
                with os.scandir(current) as iterator:
                    for entry in iterator:
                        self.check()
                        self.entries += 1
                        if self.entries > _MAX_ENTRIES:
                            raise _refused()
                        name = entry.name
                        info = os.stat(name, dir_fd=current, follow_symlinks=False)
                        if stat.S_ISREG(info.st_mode):
                            self.bytes += info.st_size
                            if self.bytes > _MAX_BYTES:
                                raise _refused()
                        elif stat.S_ISDIR(info.st_mode):
                            child = os.open(
                                name,
                                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                                dir_fd=current,
                            )
                            try:
                                visit(child)
                            finally:
                                os.close(child)
                        else:
                            raise _refused()

            visit(descriptor)
        finally:
            os.close(descriptor)

    def new_operation_budget(
        self, maximum: OperationLimits | None = None,
    ) -> OperationBudget:
        aggregate = self.production
        try:
            aggregate.check()
            elapsed = min(
                self.deadline - time.monotonic(),
                aggregate.deadline - aggregate.clock(),
            )
            if elapsed <= 0:
                raise ValidationError("publication work budget exhausted")
            remaining = OperationLimits(
                elapsed_seconds=elapsed,
                filesystem_entries=max(0, aggregate.limits.filesystem_entries - aggregate.filesystem_entries),
                filesystem_files=max(0, aggregate.limits.filesystem_files - aggregate.filesystem_files),
                filesystem_bytes=max(0, aggregate.limits.filesystem_bytes - aggregate.filesystem_bytes),
                validation_objects=max(0, aggregate.limits.validation_objects - aggregate.validation_objects),
                git_calls=max(0, aggregate.limits.git_calls - aggregate.git_calls),
                git_output_bytes=max(0, aggregate.limits.git_output_bytes - aggregate.git_output_bytes),
                subprocesses=max(0, aggregate.limits.subprocesses - aggregate.subprocesses),
                subprocess_output_bytes=max(
                    0, aggregate.limits.subprocess_output_bytes - aggregate.subprocess_output_bytes,
                ),
                subprocess_seconds=max(
                    0.000001, aggregate.limits.subprocess_seconds - aggregate.subprocess_seconds,
                ),
            )
            if maximum is None:
                limits = remaining
            else:
                limits = OperationLimits(
                    elapsed_seconds=min(remaining.elapsed_seconds, maximum.elapsed_seconds),
                    filesystem_entries=min(remaining.filesystem_entries, maximum.filesystem_entries),
                    filesystem_files=min(remaining.filesystem_files, maximum.filesystem_files),
                    filesystem_bytes=min(remaining.filesystem_bytes, maximum.filesystem_bytes),
                    validation_objects=min(remaining.validation_objects, maximum.validation_objects),
                    git_calls=min(remaining.git_calls, maximum.git_calls),
                    git_output_bytes=min(remaining.git_output_bytes, maximum.git_output_bytes),
                    subprocesses=min(remaining.subprocesses, maximum.subprocesses),
                    subprocess_output_bytes=min(
                        remaining.subprocess_output_bytes, maximum.subprocess_output_bytes,
                    ),
                    subprocess_seconds=min(remaining.subprocess_seconds, maximum.subprocess_seconds),
                )
            return OperationBudget.start(limits)
        except ValidationError as exc:
            raise _refused(exc)

    def absorb_operation(self, operation: OperationBudget) -> None:
        if type(operation) is not OperationBudget:
            raise _refused()
        with self._receipt_lock:
            if any(receipt is operation for receipt in self._operation_receipts):
                raise _refused()
            if len(self._operation_receipts) >= _MAX_OPERATION_RECEIPTS:
                raise _refused()
            try:
                usage = operation.usage_snapshot()
                self.production.absorb_usage(usage)
            except ValidationError as exc:
                raise _refused(exc)
            self._operation_receipts.append(operation)

    def absorb_usage(self, token: object, usage: object) -> None:
        with self._receipt_lock:
            if any(receipt is token for receipt in self._operation_receipts):
                raise _refused()
            if len(self._operation_receipts) >= _MAX_OPERATION_RECEIPTS:
                raise _refused()
            try:
                self.production.absorb_usage(usage)  # type: ignore[arg-type]
            except ValidationError as exc:
                raise _refused(exc)
            self._operation_receipts.append(token)


def _live_group_members(group: int) -> tuple[int, ...]:
    members: list[int] = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isascii() or not entry.name.isdigit():
            continue
        try:
            raw = (entry / "stat").read_text(encoding="ascii")
            fields = raw[raw.rfind(")") + 2:].split()
            if len(fields) > 2 and int(fields[2]) == group and fields[0] != "Z":
                members.append(int(entry.name))
        except (FileNotFoundError, ProcessLookupError, PermissionError, ValueError):
            continue
    return tuple(sorted(members))


def _retire_group(group: int) -> None:
    try:
        os.killpg(group, signal.SIGTERM)
    except ProcessLookupError:
        pass
    deadline = time.monotonic() + 0.5
    while time.monotonic() < deadline:
        if not _live_group_members(group):
            _OWNED_GROUPS.discard(group)
            return
        time.sleep(0.01)
    try:
        os.killpg(group, signal.SIGKILL)
    except ProcessLookupError:
        pass
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        if not _live_group_members(group):
            _OWNED_GROUPS.discard(group)
            return
        time.sleep(0.01)
    raise SmokeCleanupRequired("publication qualification cleanup required")


def _owned_processes() -> tuple[int, ...]:
    live: list[int] = []
    for group in tuple(_OWNED_GROUPS):
        if not _live_group_members(group):
            _OWNED_GROUPS.discard(group)
        else:
            live.append(group)
    return tuple(sorted(live))


_GIT_LOCAL_COMMANDS = frozenset({
    "add", "bundle", "cat-file", "check-attr", "check-ref-format", "clone", "commit",
    "commit-tree", "config", "diff", "diff-index", "diff-tree", "for-each-ref", "fsck",
    "hash-object", "init", "ls-files", "ls-tree", "merge-base", "mktree", "read-tree",
    "reset", "rev-list", "rev-parse", "show", "show-ref", "status", "symbolic-ref",
    "update-index", "update-ref", "verify-pack", "write-tree",
})
_GIT_NETWORK_COMMANDS = frozenset({"fetch", "pull", "push", "ls-remote", "remote", "submodule"})
_GIT_SAFE_CONFIG = frozenset({
    "core.quotepath=false", "core.autocrlf=false", "core.filemode=true",
    "core.fsmonitor=false", "maintenance.auto=false", "gc.auto=0",
    "gc.autoDetach=false", "core.attributesFile=/dev/null",
    "core.hooksPath=/dev/null", "commit.gpgSign=false", "tag.gpgSign=false",
    "credential.helper=", "credential.interactive=false", "core.askPass=/bin/false",
    "protocol.allow=never", "protocol.file.allow=always", "log.showSignature=false",
    "gpg.program=/bin/false", "gpg.openpgp.program=/bin/false",
    "gpg.ssh.program=/bin/false", "gpg.x509.program=/bin/false",
})
_GIT_FLAG_GLOBALS = frozenset({
    "--no-replace-objects", "--no-optional-locks", "--literal-pathspecs",
})


def _validate_local_command(
    arguments: object, authority: "_OwnedRoot | None" = None,
) -> tuple[str, ...]:
    if type(arguments) not in (tuple, list) or not arguments or any(
        type(item) is not str or not item or "\0" in item for item in arguments
    ):
        raise _refused()
    command = tuple(arguments)
    executable = command[0]
    if any(
        "://" in item or item.startswith(("git@", "ssh://"))
        or re.fullmatch(r"[^/:@]+@[^/:]+:.*", item) is not None
        for item in command[1:]
    ):
        raise _refused()
    if executable in {"git", "/usr/bin/git"}:
        position = 1
        while position < len(command):
            item = command[position]
            if item in _GIT_FLAG_GLOBALS:
                position += 1
                continue
            if item == "-c":
                if position + 1 >= len(command) or command[position + 1] not in _GIT_SAFE_CONFIG:
                    raise _refused()
                position += 2
                continue
            if item == "-C":
                if position + 1 >= len(command) or authority is None:
                    raise _refused()
                authority.authorize_path(command[position + 1], directory=True)
                position += 2
                continue
            if item.startswith(("--git-dir=", "--work-tree=")):
                if authority is None:
                    raise _refused()
                authority.authorize_path(item.split("=", 1)[1], directory=True)
                position += 1
                continue
            if item.startswith("-"):
                raise _refused()
            break
        if position >= len(command):
            raise _refused()
        subcommand = command[position]
        if subcommand in _GIT_NETWORK_COMMANDS or subcommand not in _GIT_LOCAL_COMMANDS:
            raise _refused()
        operands = command[position + 1:]
        if subcommand == "config":
            if operands not in (
                ("user.name", "Qualification"),
                ("user.email", "qualification@example.invalid"),
            ):
                raise _refused()
        for item in operands:
            lowered = item.casefold()
            if (
                item.startswith("--exec-path") or lowered.startswith(("alias.", "include.", "includeif.", "url."))
                or "://" in item or item.startswith(("git@", "ssh://"))
                or re.fullmatch(r"[^/:@]+@[^/:]+:.*", item) is not None
            ):
                raise _refused()
            if item.startswith("/"):
                if authority is None:
                    raise _refused()
                authority.authorize_path(item, allow_missing_leaf=subcommand in {"clone", "bundle"})
        return command
    if executable in {"docker", "/usr/bin/docker"}:
        if len(command) not in (9, 10) or command[1:3] != ("compose", "--project-directory"):
            raise _refused()
        tail = command[6:]
        if (
            command[4] != "-f"
            or tail not in (
                ("config", "--format", "json"),
                ("config", "--no-path-resolution", "--format", "json"),
            )
            or authority is None
        ):
            raise _refused()
        authority.authorize_path(command[3], directory=True, allow_missing_leaf=True)
        authority.authorize_path(command[5], regular=True)
        return command
    raise _refused()


def _safe_child_environment(environment: object) -> dict[str, str]:
    supplied = environment if type(environment) is dict else {}
    allowed = {
        "PATH", "HOME", "LANG", "LC_ALL", "TZ", "DOCKER_CONFIG",
        "GIT_CONFIG_NOSYSTEM", "GIT_CONFIG_GLOBAL", "GIT_NO_REPLACE_OBJECTS",
        "GIT_OPTIONAL_LOCKS", "GIT_ATTR_NOSYSTEM", "GIT_TERMINAL_PROMPT",
        "GIT_ASKPASS", "GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME",
        "GIT_COMMITTER_EMAIL", "GIT_AUTHOR_DATE", "GIT_COMMITTER_DATE",
    }
    result = {
        key: value for key, value in supplied.items()
        if type(key) is str and type(value) is str and key in allowed
    }
    result.update({
        "PATH": "/usr/bin:/bin", "HOME": "/nonexistent", "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8", "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_OPTIONAL_LOCKS": "0", "GIT_ATTR_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "/bin/false",
        "GIT_EDITOR": "/bin/false", "GIT_SEQUENCE_EDITOR": "/bin/false",
        "GIT_SSH": "/bin/false", "GIT_SSH_COMMAND": "/bin/false",
        "GIT_AUTHOR_DATE": "2000-01-01T00:00:00Z",
        "GIT_COMMITTER_DATE": "2000-01-01T00:00:00Z",
    })
    return result


_SPAWN_LOCK = threading.RLock()
_SPAWN_USERS = 0
_ORIGINAL_POPEN = subprocess.Popen
_SPAWN_BUDGET = threading.local()
_SPAWN_AUTHORITY = threading.local()
_ORIGINAL_OS_READ = os.read
_CHARGED_PIPES: dict[int, tuple[int, int, _Budget]] = {}


def _charged_os_read(descriptor: int, size: int) -> bytes:
    data = _ORIGINAL_OS_READ(descriptor, size)
    charged = _CHARGED_PIPES.get(descriptor)
    if charged is not None and data:
        device, inode, budget = charged
        try:
            info = os.fstat(descriptor)
        except OSError:
            _CHARGED_PIPES.pop(descriptor, None)
        else:
            if (info.st_dev, info.st_ino) == (device, inode):
                budget.charge_output(len(data))
            else:
                _CHARGED_PIPES.pop(descriptor, None)
    return data


@contextmanager
def guarded_subprocesses(
    budget: _Budget | None = None, authority: "_OwnedRoot | None" = None,
) -> Iterator[None]:
    global _SPAWN_USERS
    with _SPAWN_LOCK:
        if _SPAWN_USERS == 0:
            def guarded(arguments, *args, **kwargs):
                command = _validate_local_command(
                    arguments, getattr(_SPAWN_AUTHORITY, "value", None),
                )
                active_budget = getattr(_SPAWN_BUDGET, "value", None)
                if active_budget is not None:
                    active_budget.command()
                kwargs["env"] = _safe_child_environment(kwargs.get("env"))
                kwargs["close_fds"] = True
                process = _ORIGINAL_POPEN(command, *args, **kwargs)
                if active_budget is not None:
                    for stream in (process.stdout, process.stderr):
                        if stream is not None:
                            info = os.fstat(stream.fileno())
                            _CHARGED_PIPES[stream.fileno()] = (info.st_dev, info.st_ino, active_budget)
                return process
            subprocess.Popen = guarded  # type: ignore[assignment]
            os.read = _charged_os_read  # type: ignore[assignment]
        _SPAWN_USERS += 1
        previous_budget = getattr(_SPAWN_BUDGET, "value", None)
        previous_authority = getattr(_SPAWN_AUTHORITY, "value", None)
        _SPAWN_BUDGET.value = budget
        _SPAWN_AUTHORITY.value = authority
    try:
        yield
    finally:
        with _SPAWN_LOCK:
            _SPAWN_BUDGET.value = previous_budget
            _SPAWN_AUTHORITY.value = previous_authority
            _SPAWN_USERS -= 1
            if _SPAWN_USERS == 0:
                subprocess.Popen = _ORIGINAL_POPEN  # type: ignore[assignment]
                os.read = _ORIGINAL_OS_READ  # type: ignore[assignment]
                _CHARGED_PIPES.clear()


def _command(budget: _Budget, cwd: Path, arguments: tuple[str, ...]) -> bytes:
    if arguments and arguments[0] in {"git", "/usr/bin/git"} and "protocol.allow=never" not in arguments:
        arguments = (
            arguments[0], "-c", "core.hooksPath=/dev/null",
            "-c", "core.attributesFile=/dev/null", "-c", "credential.helper=",
            "-c", "credential.interactive=false", "-c", "protocol.allow=never",
            "-c", "protocol.file.allow=always",
            *arguments[1:],
        )
    return _stream_process(
        budget, cwd, arguments,
        _safe_child_environment({
            "GIT_AUTHOR_DATE": "2000-01-01T00:00:00Z",
            "GIT_COMMITTER_DATE": "2000-01-01T00:00:00Z",
        }),
        validate=True,
    )


def _stream_process(
    budget: _Budget, cwd: Path, arguments: tuple[str, ...],
    environment: dict[str, str] | None = None, *, validate: bool = False,
) -> bytes:
    if validate:
        arguments = _validate_local_command(
            arguments, getattr(_SPAWN_AUTHORITY, "value", None),
        )
    if getattr(_SPAWN_BUDGET, "value", None) is budget:
        budget.check()
        timeout = max(0.1, budget.deadline - time.monotonic())
    else:
        timeout = budget.command()
    if environment is None:
        environment = _safe_child_environment({})
    process: subprocess.Popen[bytes] | None = None
    group = -1
    selector = selectors.DefaultSelector()
    stdout = bytearray()
    failure: BaseException | None = None
    try:
        process = subprocess.Popen(
            arguments, cwd=cwd, env=environment, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
            close_fds=True, bufsize=0,
        )
        group = process.pid
        _OWNED_GROUPS.add(group)
        assert process.stdout is not None and process.stderr is not None
        for stream in (process.stdout, process.stderr):
            os.set_blocking(stream.fileno(), False)
            selector.register(stream, selectors.EVENT_READ, stream is process.stdout)
        deadline = time.monotonic() + timeout
        while selector.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise _refused()
            events = selector.select(min(remaining, 0.05))
            for key, _mask in events:
                try:
                    chunk = os.read(key.fileobj.fileno(), 65536)
                except BlockingIOError:
                    continue
                if not chunk:
                    selector.unregister(key.fileobj)
                    key.fileobj.close()
                    continue
                if getattr(_SPAWN_BUDGET, "value", None) is not budget:
                    budget.charge_output(len(chunk))
                if key.data:
                    stdout.extend(chunk)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise _refused()
        _retire_group(group)
        process.wait(timeout=remaining)
        if process.returncode != 0:
            raise _refused()
        return bytes(stdout)
    except BaseException as exc:
        failure = exc
        raise
    finally:
        cleanup_error: BaseException | None = None
        if group in _OWNED_GROUPS:
            try:
                _retire_group(group)
            except BaseException as exc:
                cleanup_error = exc
        for key in list(selector.get_map().values()):
            try:
                selector.unregister(key.fileobj)
                key.fileobj.close()
            except (OSError, ValueError, KeyError):
                pass
        selector.close()
        if process is not None:
            try:
                process.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired) as exc:
                cleanup_error = cleanup_error or exc
        if cleanup_error is not None:
            error = SmokeCleanupRequired("publication qualification cleanup required")
            if failure is not None:
                raise error from failure
            raise error from cleanup_error


def _canonical_json(document: object) -> bytes:
    return (json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")


def _validate_root(value: object) -> Path:
    # Perform no caller-controlled path behavior before the exact concrete type
    # and lexical namespace have been accepted.
    if type(value) is not _CONCRETE_PATH:
        raise _refused()
    root = value
    assert isinstance(root, Path)
    if (
        not root.is_absolute() or Path(os.path.abspath(root)) != root
        or root == Path("/") or root.parent == Path("/")
    ):
        raise _refused()
    forbidden = (
        Path.home(), CHECKOUT, Path("/srv/wildstone"),
        Path("/etc"), Path("/usr"), Path("/boot"), Path("/proc"),
        Path("/sys"), Path("/dev"), Path("/run"), Path("/root"),
    )
    for protected in forbidden:
        if root == protected or root.is_relative_to(protected) or protected.is_relative_to(root):
            raise _refused()
    return root


def _mount_identity(descriptor: int) -> int:
    try:
        fields = Path(f"/proc/self/fdinfo/{descriptor}").read_text(encoding="ascii").splitlines()
        values = [line.split(":", 1)[1].strip() for line in fields if line.startswith("mnt_id:")]
        if len(values) != 1:
            raise ValueError
        return int(values[0])
    except (OSError, UnicodeError, ValueError) as exc:
        raise _refused(exc)


def _directory_identity(info: os.stat_result) -> tuple[int, int, int]:
    return (info.st_dev, info.st_ino, info.st_uid)


def _cleanup_entry(parent_fd: int, name: str, counter: list[int] | None = None) -> None:
    if counter is None:
        counter = [0]
    counter[0] += 1
    if counter[0] > _MAX_ENTRIES:
        raise SmokeCleanupRequired("publication qualification cleanup required")
    info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    if stat.S_ISDIR(info.st_mode):
        child_fd = os.open(
            name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
            dir_fd=parent_fd,
        )
        try:
            if _directory_identity(os.fstat(child_fd)) != _directory_identity(info):
                raise SmokeCleanupRequired("publication qualification cleanup required")
            os.fchmod(child_fd, 0o700)
            while True:
                with os.scandir(child_fd) as entries:
                    entry = next(entries, None)
                    if entry is None:
                        break
                    counter[0] += 1
                    if counter[0] > _MAX_ENTRIES:
                        raise SmokeCleanupRequired("publication qualification cleanup required")
                    child_name = entry.name
                # The entry is charged before its name is retained or inspected.
                counter[0] -= 1
                _cleanup_entry(child_fd, child_name, counter)
            os.fsync(child_fd)
        finally:
            os.close(child_fd)
        os.rmdir(name, dir_fd=parent_fd)
    else:
        os.unlink(name, dir_fd=parent_fd)


class _OwnedRoot:
    """Retain the exact ancestry and root inode until cleanup linearizes."""

    def __init__(
        self, root: Path, chain: list[tuple[int, str, int, tuple[int, int, int]]],
        root_fd: int, root_identity: tuple[int, int, int],
    ) -> None:
        self.root = root
        self.chain = chain
        self.parent_fd = chain[-1][2]
        self.root_fd = root_fd
        self.root_identity = root_identity
        self.base_fd = chain[0][0]
        self.base_identity = _directory_identity(os.fstat(self.base_fd))
        self.base_mount = _mount_identity(self.base_fd)
        self.chain_mounts = tuple(_mount_identity(item[2]) for item in chain)
        self.root_mount = _mount_identity(root_fd)
        self.closed = False

    @classmethod
    def capture(cls, value: object) -> "_OwnedRoot":
        root = _validate_root(value)
        chain: list[tuple[int, str, int, tuple[int, int, int]]] = []
        descriptor = os.open("/", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        root_fd = -1
        try:
            for component in root.parent.parts[1:]:
                child = os.open(
                    component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                    dir_fd=descriptor,
                )
                identity = _directory_identity(os.fstat(child))
                named = _directory_identity(os.stat(component, dir_fd=descriptor, follow_symlinks=False))
                if identity != named:
                    os.close(child)
                    raise _refused()
                chain.append((descriptor, component, child, identity))
                descriptor = child
            parent_fd = descriptor
            root_fd = os.open(
                root.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                dir_fd=parent_fd,
            )
            root_info = os.fstat(root_fd)
            root_identity = _directory_identity(root_info)
            if root_identity != _directory_identity(os.stat(root.name, dir_fd=parent_fd, follow_symlinks=False)):
                raise _refused()
            if (
                not stat.S_ISDIR(root_info.st_mode) or root_info.st_uid != os.geteuid()
                or _mount_identity(root_fd) != _mount_identity(parent_fd)
            ):
                raise _refused()
            with os.scandir(root_fd) as entries:
                occupied = next(entries, None) is not None
            if occupied:
                raise _refused()
            return cls(root, chain, root_fd, root_identity)
        except BaseException as exc:
            if root_fd >= 0:
                os.close(root_fd)
            for _parent, _name, child, _identity in reversed(chain):
                os.close(child)
            if chain:
                os.close(chain[0][0])
            else:
                os.close(descriptor)
            if isinstance(exc, (SmokeError, KeyboardInterrupt, SystemExit)):
                raise
            raise _refused(exc)

    def revalidate(self, *, require_name: bool = True) -> None:
        if self.closed:
            raise _refused()
        if (
            _directory_identity(os.fstat(self.base_fd)) != self.base_identity
            or _mount_identity(self.base_fd) != self.base_mount
        ):
            raise _refused()
        for (parent, name, descriptor, identity), mount in zip(self.chain, self.chain_mounts):
            if (
                _directory_identity(os.fstat(descriptor)) != identity
                or _mount_identity(descriptor) != mount
            ):
                raise _refused()
            named_fd = os.open(
                name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                dir_fd=parent,
            )
            try:
                if (
                    _directory_identity(os.fstat(named_fd)) != identity
                    or _mount_identity(named_fd) != mount
                ):
                    raise _refused()
            finally:
                os.close(named_fd)
        if (
            _directory_identity(os.fstat(self.root_fd)) != self.root_identity
            or _mount_identity(self.root_fd) != self.root_mount
        ):
            raise _refused()
        if require_name:
            try:
                named_fd = os.open(
                    self.root.name,
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                    dir_fd=self.parent_fd,
                )
            except OSError as exc:
                raise _refused(exc)
            try:
                if (
                    _directory_identity(os.fstat(named_fd)) != self.root_identity
                    or _mount_identity(named_fd) != self.root_mount
                ):
                    raise _refused()
            finally:
                os.close(named_fd)

    def authorize_path(
        self, value: str, *, directory: bool = False, regular: bool = False,
        allow_missing_leaf: bool = False,
    ) -> None:
        """Descriptor-check one command path against this retained authority."""
        self.revalidate()
        if type(value) is not str or not value or "\0" in value or (directory and regular):
            raise _refused()
        proc_match = re.fullmatch(r"/proc/self/fd/([0-9]+)(?:/(.+))?", value)
        if proc_match is not None:
            base_descriptor = int(proc_match.group(1))
            try:
                target = os.fstat(base_descriptor)
            except OSError as exc:
                raise _refused(exc)
            suffix = proc_match.group(2)
            if not self._contains_identity(
                (target.st_dev, target.st_ino),
                suffix is not None or directory,
                suffix is None and regular,
            ):
                raise _refused()
            if suffix is None:
                if (
                    (directory and not stat.S_ISDIR(target.st_mode))
                    or (regular and not (stat.S_ISREG(target.st_mode) and target.st_nlink == 1))
                ):
                    raise _refused()
                return
            descriptor = os.dup(base_descriptor)
            try:
                parts = Path(suffix).parts
                if any(part in ("", ".", "..") for part in parts):
                    raise _refused()
                info = None
                for index, part in enumerate(parts):
                    final = index == len(parts) - 1
                    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
                    if not final or directory:
                        flags |= os.O_DIRECTORY
                    try:
                        child = os.open(part, flags, dir_fd=descriptor)
                    except FileNotFoundError:
                        if final and allow_missing_leaf:
                            return
                        raise
                    os.close(descriptor)
                    descriptor = child
                    info = os.fstat(descriptor)
                assert info is not None
                if _mount_identity(descriptor) != self.root_mount:
                    raise _refused()
                if directory and not stat.S_ISDIR(info.st_mode):
                    raise _refused()
                if regular and not (stat.S_ISREG(info.st_mode) and info.st_nlink == 1):
                    raise _refused()
                return
            except SmokeError:
                raise
            except OSError as exc:
                raise _refused(exc)
            finally:
                os.close(descriptor)
        path = Path(value)
        if not path.is_absolute() or Path(os.path.abspath(path)) != path:
            raise _refused()
        try:
            relative = path.relative_to(self.root)
        except ValueError as exc:
            raise _refused(exc)
        descriptor = os.dup(self.root_fd)
        try:
            parts = relative.parts
            if not parts:
                info = os.fstat(descriptor)
            else:
                info = None
                for index, part in enumerate(parts):
                    final = index == len(parts) - 1
                    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC
                    if not final or directory:
                        flags |= os.O_DIRECTORY
                    try:
                        child = os.open(part, flags, dir_fd=descriptor)
                    except FileNotFoundError:
                        if final and allow_missing_leaf:
                            return
                        raise
                    os.close(descriptor)
                    descriptor = child
                    info = os.fstat(descriptor)
            assert info is not None
            if _mount_identity(descriptor) != self.root_mount:
                raise _refused()
            if directory and not stat.S_ISDIR(info.st_mode):
                raise _refused()
            if regular and not (stat.S_ISREG(info.st_mode) and info.st_nlink == 1):
                raise _refused()
        except SmokeError:
            raise
        except OSError as exc:
            raise _refused(exc)
        finally:
            os.close(descriptor)

    def _contains_identity(
        self, identity: tuple[int, int], directory: bool, regular: bool,
    ) -> bool:
        observed = 0

        def visit(descriptor: int) -> bool:
            nonlocal observed
            info = os.fstat(descriptor)
            if (info.st_dev, info.st_ino) == identity:
                return (
                    (not directory or stat.S_ISDIR(info.st_mode))
                    and (not regular or (stat.S_ISREG(info.st_mode) and info.st_nlink == 1))
                )
            if not stat.S_ISDIR(info.st_mode):
                return False
            with os.scandir(descriptor) as entries:
                for entry in entries:
                    observed += 1
                    if observed > _MAX_ENTRIES:
                        raise _refused()
                    name = entry.name
                    try:
                        child = os.open(
                            name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC,
                            dir_fd=descriptor,
                        )
                    except OSError as exc:
                        raise _refused(exc)
                    try:
                        if visit(child):
                            return True
                    finally:
                        os.close(child)
            return False

        return visit(self.root_fd)

    def _owned_name(self) -> str:
        matches: list[str] = []
        scanned = 0
        with os.scandir(self.parent_fd) as entries:
            for entry in entries:
                scanned += 1
                if scanned > _MAX_ENTRIES:
                    raise SmokeCleanupRequired("publication qualification cleanup required")
                try:
                    info = entry.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if _directory_identity(info) == self.root_identity:
                    matches.append(entry.name)
                if len(matches) > 1:
                    break
        if len(matches) != 1:
            raise SmokeCleanupRequired("publication qualification cleanup required")
        return matches[0]

    def cleanup(self) -> None:
        try:
            self.revalidate(require_name=False)
            name = self._owned_name()
            _cleanup_entry(self.parent_fd, name)
            os.fsync(self.parent_fd)
            try:
                os.stat(name, dir_fd=self.parent_fd, follow_symlinks=False)
            except FileNotFoundError:
                return
            raise SmokeCleanupRequired("publication qualification cleanup required")
        except SmokeCleanupRequired:
            raise
        except BaseException as exc:
            raise SmokeCleanupRequired("publication qualification cleanup required") from exc

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        os.close(self.root_fd)
        for parent, _name, child, _identity in reversed(self.chain):
            os.close(child)
        if self.chain:
            os.close(self.chain[0][0])
        else:
            os.close(self.parent_fd)


def _test_remove_tree(path: Path) -> None:
    retained = _OwnedRoot.capture(path)
    try:
        retained.cleanup()
    finally:
        retained.close()


def _inventory_fd(descriptor: int) -> tuple[int, int]:
    entries = 0
    total = 0

    def visit(current: int) -> None:
        nonlocal entries, total
        with os.scandir(current) as iterator:
            for entry in iterator:
                entries += 1
                if entries > _MAX_ENTRIES:
                    raise _refused()
                name = entry.name
                info = os.stat(name, dir_fd=current, follow_symlinks=False)
                if stat.S_ISREG(info.st_mode):
                    total += info.st_size
                    if total > _MAX_BYTES:
                        raise _refused()
                elif stat.S_ISDIR(info.st_mode):
                    child = os.open(
                        name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                        dir_fd=current,
                    )
                    try:
                        visit(child)
                    finally:
                        os.close(child)
                else:
                    raise _refused()

    visit(descriptor)
    return entries, total


def _apply_worker_limits() -> None:
    limits = (
        (resource.RLIMIT_AS, _RLIMIT_AS),
        (resource.RLIMIT_CPU, _RLIMIT_CPU),
        (resource.RLIMIT_FSIZE, _RLIMIT_FSIZE),
        (resource.RLIMIT_NOFILE, _RLIMIT_NOFILE),
        (resource.RLIMIT_NPROC, _RLIMIT_NPROC),
    )
    for kind, requested in limits:
        _soft, hard = resource.getrlimit(kind)
        value = requested if hard == resource.RLIM_INFINITY else min(requested, hard)
        if value != requested:
            raise _refused()
        resource.setrlimit(kind, (value, value))


def _enable_network_namespace() -> bool:
    unshare = getattr(os, "unshare", None)
    flag = getattr(os, "CLONE_NEWNET", None)
    if unshare is None or flag is None:
        return False
    try:
        unshare(flag)
    except OSError:
        return False
    return True


def _git(budget: _Budget, repository: Path, *arguments: str) -> str:
    return _command(budget, repository, ("/usr/bin/git", *arguments)).decode("utf-8").strip()


def _write_inventory(root: Path, inventory: object) -> Path:
    root.mkdir(mode=0o700)
    paths: list[str] = []
    for item in inventory:  # type: ignore[union-attr]
        destination = root / item.path
        destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        destination.write_bytes(item.content)
        destination.chmod(0o640)
        paths.append(item.path)
    allowlist = root.parent / ("allowlist-" + os.urandom(8).hex())
    allowlist.write_text("".join(path + "\n" for path in paths if path != "compose.fixture.env"), encoding="utf-8")
    allowlist.chmod(0o600)
    return allowlist


def _catalog_fixture(root: Path, budget: _Budget) -> tuple[Path, Path, CatalogProject, object]:
    catalog_root = root / ("fixture-catalog-" + os.urandom(8).hex())
    template = catalog_root / "projects" / "render-project"
    shutil.copytree(CHECKOUT / "catalog/fixtures/valid/render-project", template)
    for path in template.rglob("*"):
        if path.is_file():
            path.chmod(0o640)
    compose = template / "compose.yaml"
    compose.write_text(
        compose.read_text(encoding="utf-8").replace(
            "${STATE_PATH:?set by compose.fixture.env}", "/srv/wildstone/apps/render-project/config"
        ).replace("${MEDIA_PATH:?set by compose.fixture.env}", "/srv/fixture-media"),
        encoding="utf-8",
    )
    digest = canonical_project_digest(
        (path.relative_to(template).as_posix(), False, path.read_bytes())
        for path in sorted(template.rglob("*")) if path.is_file()
    )
    entry = CatalogProject("render-project", "1", digest, "projects/render-project", "project.metadata.json")
    catalog_path = catalog_root / "catalog-v1.json"
    catalog_path.write_bytes(_canonical_json({
        "schema_version": 1, "catalog_id": "generic-catalog", "catalog_version": "1",
        "projects": [{
            "catalog_project_id": entry.catalog_project_id,
            "catalog_project_version": entry.catalog_project_version,
            "catalog_project_digest": entry.catalog_project_digest,
            "template_root": entry.template_root, "metadata_template": entry.metadata_template,
        }],
    }))
    catalog_path.chmod(0o600)
    rendered = render_catalog_project(
        entry, RenderBindings(_SERVICE_MANAGED, _HOST), template, private_root=root,
        operation_budget=budget.production,
    )
    return catalog_root, catalog_path, entry, rendered


def _request(
    source: Path, allowlist: Path, project: str, service: str, repository: Path,
    transactions: Path, catalog_path: Path, catalog_root: Path,
    reference: CatalogReference | None, assignments: tuple[str, ...],
) -> PublicationRequest:
    return PublicationRequest(
        source, project, service, {_HOST: assignments}, _HOST, reference,
        catalog_path, catalog_root, allowlist, repository, transactions,
    )


def _custom_source(parent: Path, budget: _Budget) -> tuple[Path, Path]:
    source = parent / ("source-custom-" + os.urandom(8).hex())
    source.mkdir(mode=0o700)
    compose = (
        "name: custom-app\nservices:\n  app:\n"
        f"    image: {_IMAGE}\n    command:\n      - sleep\n      - infinity\n"
        "    expose:\n      - '8080'\n    volumes:\n      - type: bind\n"
        "        source: /srv/wildstone/apps/custom-app/config\n        target: /config\n"
        "        bind:\n          create_host_path: false\n"
    )
    compose_bytes = compose.encode("utf-8")
    (source / "compose.yaml").write_bytes(compose_bytes)
    rendered_model = _command(
        budget, source,
        ("/usr/bin/docker", "compose", "--project-directory", str(source),
         "-f", str(source / "compose.yaml"), "config", "--format", "json"),
    )
    model = json.loads(rendered_model)
    model["services"]["app"]["volumes"][0]["bind"] = {"create_host_path": False}
    model_bytes = _canonical_json(model)
    desired = canonical_project_digest((
        ("compose.rendered.json", False, model_bytes), ("compose.yaml", False, compose_bytes),
    ))
    metadata = {
        "schema_version": 1, "service_id": _SERVICE_CUSTOM, "project_name": "custom-app",
        "designated_host": _HOST, "desired_configuration_sha256": desired, "catalog": None,
        "routes": [{"hostname": "custom-app.wildstone.home.arpa", "target_service": "app",
                    "target_port": 8080, "visibility": "household",
                    "homarr": {"label": "Custom app", "visibility": "household"}}],
        "required_mounts": [],
        "persistent_storage": [{"id": "config", "kind": "bind",
                                "source": "/srv/wildstone/apps/custom-app/config", "target": "/config"}],
        "secret_references": [], "health_checks": [{"service": "app", "kind": "compose-health"}],
        "recovery": {"prerequisites": ["configuration", "secret-custody", "application-data"],
                     "restore_order": ["config"], "single_writer": True},
        "backup": {"consistency": "stop", "encryption": "required",
                   "retention": "operator-policy", "artifacts": ["config"]},
        "evidence": {"service_id": _SERVICE_CUSTOM, "configuration_commit": "0" * 40,
                     "latest_restore_evidence": None},
    }
    (source / "compose.yaml").write_bytes(compose_bytes)
    (source / "compose.rendered.json").write_bytes(model_bytes)
    (source / "project.metadata.json").write_bytes(_canonical_json(metadata))
    for path in source.iterdir():
        path.chmod(0o640)
    allowlist = parent / ("allowlist-custom-" + os.urandom(8).hex())
    allowlist.write_text("compose.rendered.json\ncompose.yaml\nproject.metadata.json\n", encoding="utf-8")
    allowlist.chmod(0o600)
    return source, allowlist


def _publication_for(budget: _Budget, **hooks: object) -> Publication:
    operation = budget.new_operation_budget(PUBLICATION_OPERATION_LIMITS)
    return Publication(operation_limits=operation.limits, **hooks)


def _publish_request(
    budget: _Budget, request: PublicationRequest, **hooks: object,
):
    publication = _publication_for(budget, **hooks)
    plan = publication.prepare(request)
    try:
        return publication.publish(plan)
    finally:
        budget.absorb_operation(plan._operation_budget)


def _states(
    repository: Path, catalog_path: Path, known_hosts: Path, budget: _Budget,
) -> dict[str, str]:
    # Use the approved reporter used by the released CLI, not a parallel state model.
    from catalog import publication as publication_module

    report, _code = publication_module.ownership.build_report(
        repository, catalog_path, known_hosts, _HOST, budget.production,
    )
    return {record["name"]: record["state"] for record in report["projects"]}


def _qualification(root: Path, budget: _Budget, stage=None) -> dict[str, object]:
    def boundary(name: str, revalidate: bool = False) -> None:
        if stage is not None:
            stage(name, revalidate)

    def checkpoint(name: str) -> None:
        budget.check()
        budget.scan(root)
        boundary(name, True)

    checkpoint("setup")
    repository = root / ("config-repository-" + os.urandom(8).hex())
    repository.mkdir(mode=0o700)
    (repository / "projects").mkdir(mode=0o700)
    transactions = root / ("transactions-" + os.urandom(8).hex())
    transactions.mkdir(mode=0o700)
    boundary("catalog-render")
    catalog_root, catalog_path, entry, rendered = _catalog_fixture(root, budget)
    known_hosts = root / ("known-hosts-" + os.urandom(8).hex() + ".json")
    assignments = ("render-project", "custom-app", "pending-app")
    known_hosts.write_bytes(_canonical_json({"schema_version": 1, "hosts": {_HOST: list(assignments)}}))
    known_hosts.chmod(0o600)
    checkpoint("git-bootstrap")

    _git(budget, repository, "init", "-q", "-b", "main")
    _git(budget, repository, "config", "user.name", "Qualification")
    _git(budget, repository, "config", "user.email", "qualification@example.invalid")
    (repository / ".sops.yaml").write_text(
        "creation_rules:\n  - path_regex: .*\\.sops\\.json$\n    age: age1genericrecipient\n",
        encoding="utf-8",
    )
    ciphertext = repository / "platform/identity/config.sops.json"
    ciphertext.parent.mkdir(parents=True)
    ciphertext.write_bytes(_canonical_json({
        "document": "ENC[AES256_GCM,data:generic,iv:generic,tag:generic,type:str]",
        "sops": {"age": [{"recipient": "age1genericrecipient", "enc": "generic-ciphertext"}]},
    }))
    custody = repository / "recovery/custody.json"
    custody.parent.mkdir(parents=True)
    custody.write_bytes(_canonical_json({"recipient": "age1genericrecipient", "schema_version": 1}))
    _git(budget, repository, "add", ".sops.yaml", "platform/identity/config.sops.json", "recovery/custody.json")
    _git(budget, repository, "commit", "-q", "-m", "generic configuration authority")
    checkpoint("managed-publication")

    boundary("managed-inventory")
    managed_source = root / ("source-managed-" + os.urandom(8).hex())
    managed_allowlist = _write_inventory(managed_source, rendered.inventory)
    boundary("managed-request")
    reference = CatalogReference(entry.catalog_project_id, entry.catalog_project_version, entry.catalog_project_digest)
    managed_request = _request(
        managed_source, managed_allowlist, "render-project", _SERVICE_MANAGED,
        repository, transactions, catalog_path, catalog_root, reference, assignments,
    )
    boundary("managed-publish")
    managed = _publish_request(budget, managed_request)
    boundary("managed-result-state")
    if managed.state != "managed":
        raise _refused()
    boundary("managed-classifier")
    managed_states = _states(repository, catalog_path, known_hosts, budget)
    boundary("managed-classifier-result")
    if managed_states["render-project"] != "managed":
        raise _refused()
    checkpoint("modified-source")

    modified_source = root / ("source-modified-" + os.urandom(8).hex())
    shutil.copytree(repository / "projects/render-project", modified_source)
    modified_source.chmod(0o700)
    for path in modified_source.rglob("*"):
        if path.is_dir():
            path.chmod(0o700)
        elif path.is_file():
            path.chmod(0o640)
    (modified_source / "local.json").write_bytes(_canonical_json({"feature": "enabled"}))
    metadata_path = modified_source / "project.metadata.json"
    metadata = json.loads(metadata_path.read_bytes())
    definitions = tuple(
        (path.relative_to(modified_source).as_posix(), False, path.read_bytes())
        for path in sorted(modified_source.rglob("*"))
        if path.is_file() and path.name != "project.metadata.json"
    )
    metadata["desired_configuration_sha256"] = canonical_project_digest(definitions)
    metadata_path.write_bytes(_canonical_json(metadata))
    for path in modified_source.rglob("*"):
        if path.is_file():
            path.chmod(0o640)
    modified_allowlist = root / ("allowlist-modified-" + os.urandom(8).hex())
    modified_allowlist.write_text(
        "".join(item[0] + "\n" for item in definitions if item[0] != "compose.fixture.env")
        + "project.metadata.json\n", encoding="utf-8",
    )
    modified_allowlist.chmod(0o600)
    modified_request = replace(managed_request, source_directory=modified_source, allowlist=modified_allowlist)

    # Observe dirty without changing protected HEAD.
    dirty_root = repository / "projects/render-project"
    dirty_root.chmod(0o700)
    dirty_path = dirty_root / "dirty-candidate.json"
    dirty_path.write_bytes(_canonical_json({"candidate": True}))
    if _states(repository, catalog_path, known_hosts, budget)["render-project"] != "dirty":
        raise _refused()
    checkpoint("dirty-observation")
    dirty_path.unlink()
    dirty_root.chmod(0o500)

    # Observe a coherent pending candidate without staging it.
    pending = repository / "projects/pending-app"
    shutil.copytree(modified_source, pending)
    pending.chmod(0o700)
    for path in pending.rglob("*"):
        if path.is_dir():
            path.chmod(0o700)
        elif path.is_file():
            path.chmod(0o640)
    pending_metadata = json.loads((pending / "project.metadata.json").read_bytes())
    pending_metadata["project_name"] = "pending-app"
    pending_metadata["service_id"] = "svc_11111111111111111111111111111111"
    pending_metadata["catalog"] = None
    pending_metadata["routes"][0]["hostname"] = "pending-app.wildstone.home.arpa"
    pending_metadata["evidence"]["service_id"] = pending_metadata["service_id"]
    (pending / "project.metadata.json").write_bytes(_canonical_json(pending_metadata))
    if _states(repository, catalog_path, known_hosts, budget)["pending-app"] != "pending":
        raise _refused()
    checkpoint("pending-cleanup")
    shutil.rmtree(pending)
    checkpoint("conflict-setup")

    # Unrelated staged and untracked state must refuse before publication/index mutation.
    (repository / "unrelated-staged").write_text("generic\n", encoding="utf-8")
    (repository / "unrelated-untracked").write_text("generic\n", encoding="utf-8")
    _git(budget, repository, "add", "unrelated-staged")
    head_before = _git(budget, repository, "rev-parse", "HEAD")
    index_before = _git(budget, repository, "write-tree")
    boundary("custom-render")
    custom_source, custom_allowlist = _custom_source(root, budget)
    custom_request = _request(
        custom_source, custom_allowlist, "custom-app", _SERVICE_CUSTOM,
        repository, transactions, catalog_path, catalog_root, None, assignments,
    )
    boundary("conflict-refusal")
    refusing_publication = _publication_for(budget)
    try:
        refusing_publication.prepare(custom_request)
    except PublicationError:
        usage = refusing_publication.operation_usage
        if usage is None:
            raise _refused()
        budget.absorb_usage(refusing_publication, usage)
    else:
        raise _refused()
    if _git(budget, repository, "rev-parse", "HEAD") != head_before or _git(budget, repository, "write-tree") != index_before:
        raise _refused()
    checkpoint("conflict-cleanup")
    _git(budget, repository, "reset", "-q", "--", "unrelated-staged")
    (repository / "unrelated-staged").unlink()
    (repository / "unrelated-untracked").unlink()
    checkpoint("custom-publication")

    lost = 0
    def lost_response() -> None:
        nonlocal lost
        lost += 1
        raise OSError("response unavailable")

    custom = _publish_request(budget, custom_request, after_commit_hook=lost_response)
    if custom.state != "custom" or lost != 1 or _states(repository, catalog_path, known_hosts, budget)["custom-app"] != "custom":
        raise _refused()
    if int(_git(budget, repository, "rev-list", "--count", f"{custom.parent_commit}..{custom.commit}")) != 1:
        raise _refused()
    checkpoint("modified-publication")

    modified = _publish_request(budget, modified_request)
    final_states = _states(repository, catalog_path, known_hosts, budget)
    if modified.state != "modified" or final_states.get("render-project") != "modified" or final_states.get("custom-app") != "custom":
        raise _refused()

    boundary("backup-evidence")
    # Commit canonical identifier-only restore evidence for the exact custom commit.
    metadata_bytes = (repository / "projects/custom-app/project.metadata.json").read_bytes()
    evidence_document = {
        "schema_version": 1, "service_id": _SERVICE_CUSTOM,
        "configuration_commit": custom.commit, "observed_at": "2026-12-04T12:34:56Z",
        "backup_artifact_id": "backup-20261204-a1b2c3", "restore_result": "verified",
        "metadata_sha256": hashlib.sha256(metadata_bytes).hexdigest(),
    }
    evidence = repository / "recovery/evidence" / f"{_SERVICE_CUSTOM}.json"
    evidence.parent.mkdir(parents=True, exist_ok=True)
    evidence.write_bytes(_canonical_json(evidence_document))
    evidence.chmod(0o600)
    validate_backup_evidence(repository, evidence, operation_budget=budget.production)
    _git(budget, repository, "add", f"recovery/evidence/{_SERVICE_CUSTOM}.json")
    _git(budget, repository, "commit", "-q", "-m", "record generic restore evidence")

    boundary("bundle-restore")
    bundle_stage = root / ("bundle-stage-" + os.urandom(8).hex())
    bundle_stage.mkdir(mode=0o700)
    bundle = bundle_stage / ("configuration-" + os.urandom(8).hex() + ".bundle")
    runner = RecoveryRunner(timeout_seconds=max(5.0, budget.deadline - time.monotonic()), max_output=_MAX_OUTPUT)
    snapshot_repository(repository, bundle, runner, operation_budget=budget.production)
    if stat.S_IMODE(bundle.stat().st_mode) != 0o600:
        raise _refused()
    restored = root / ("restore-stage-" + os.urandom(8).hex())
    _command(budget, root, ("/usr/bin/git", "clone", "-q", str(bundle), str(restored)))
    restored_evidence = restored / "recovery/evidence" / evidence.name
    restored_evidence.chmod(0o600)
    validated = validate_backup_evidence(
        restored, restored_evidence, operation_budget=budget.production,
    )
    checkpoint("restore-validation")
    if validated.configuration_commit != custom.commit:
        raise _refused()
    if not (restored / ".sops.yaml").is_file() or not (restored / "platform/identity/config.sops.json").is_file():
        raise _refused()
    if json.loads((restored / "recovery/custody.json").read_bytes()) != {"recipient": "age1genericrecipient", "schema_version": 1}:
        raise _refused()
    forbidden = re.compile(r"(?:^|/)(?:application-data|appdata|database|logs?|volumes?|runtime|private-key|payloads?|[^/]*[.]sock)(?:/|$)", re.I)
    restored_paths = [path.relative_to(restored).as_posix() for path in restored.rglob("*") if ".git" not in path.parts]
    if any(forbidden.search(path) for path in restored_paths):
        raise _refused()
    forbidden_payload = re.compile(
        rb"(?i)(?:-----BEGIN [A-Z ]*PRIVATE KEY-----|password\s*[:=]|"
        rb"(?:access|refresh|api)[_-]?token\s*[:=]|raw[_-]?payload|runtime[_-]?plaintext)"
    )
    for path in restored.rglob("*"):
        if path.is_file() and ".git" not in path.parts:
            if path.stat(follow_symlinks=False).st_size > _MAX_BYTES:
                raise _refused()
            payload = path.read_bytes()
            if len(payload) > _MAX_BYTES or forbidden_payload.search(payload):
                raise _refused()

    checkpoint("final-scan")
    digests = {
        "bundle": hashlib.sha256(bundle.read_bytes()).hexdigest(),
        "catalog": entry.catalog_project_digest,
        "custom": hashlib.sha256(metadata_bytes).hexdigest(),
    }
    return {
        "bundle": {"mode": "0600", "restored": True, "separation": True},
        "cleanup": {"paths": 0, "processes": 0, "repositories": 0, "worktrees": 0},
        "commits": {"lost_response": lost, "published": 3},
        "digests": digests,
        "limits": {
            "address_space_bytes": _RLIMIT_AS, "commands": _MAX_COMMANDS,
            "cpu_seconds": _RLIMIT_CPU, "entries": _MAX_ENTRIES,
            "file_bytes": _RLIMIT_FSIZE, "files": _RLIMIT_NOFILE,
            "output_bytes": _MAX_OUTPUT, "processes": _RLIMIT_NPROC,
            "reads": _MAX_READS,
            "root_bytes": _MAX_BYTES, "wall_seconds": int(_SUPERVISOR_SECONDS),
        },
        "result": "pass", "schema_version": 1,
        "skipped_capabilities": ["network-namespace"],
        "states": ["managed", "modified", "custom", "dirty", "pending"],
    }


_SUPERVISOR_LOCK = threading.Lock()
_WORKER_ENV = "WILDSTONE_PUBLICATION_WORKER"
_WORKER_STAGES = {
    b"!1": "bootstrap",
    b"!2": "retained-root",
    b"!3": "isolation",
    b"!4": "preflight",
    b"!5": "qualification",
    b"!6": "final-validation",
    b"!7": "result-write",
}


_QUALIFICATION_BOUNDARIES = frozenset({
    "unknown", "setup", "catalog-render", "git-bootstrap", "managed-publication",
    "managed-inventory", "managed-request", "managed-publish", "managed-result-state",
    "managed-classifier", "managed-classifier-result",
    "modified-source", "dirty-observation", "pending-cleanup", "conflict-setup",
    "custom-render", "conflict-refusal", "conflict-cleanup", "custom-publication",
    "modified-publication", "backup-evidence", "bundle-restore", "restore-validation",
    "final-scan",
})
_WORKER_EXCEPTION_TYPES = (
    SmokeError, SmokeCleanupRequired, PublicationError, ValidationError,
    OSError, FileNotFoundError, PermissionError, FileExistsError, NotADirectoryError,
    IsADirectoryError, BlockingIOError, TimeoutError, ImportError, ModuleNotFoundError,
    RuntimeError, ValueError, TypeError, KeyError, MemoryError, AssertionError,
    subprocess.CalledProcessError, subprocess.TimeoutExpired,
)


def _worker_failure_payload(stage: int, boundary: str, error: BaseException) -> bytes:
    # Only fixed names cross the pipe; never exception text, argv or filesystem data.
    category = "Exception"
    os_error = "none"
    for _ in range(4):
        if type(error) in _WORKER_EXCEPTION_TYPES:
            category = type(error).__name__
        if isinstance(error, OSError) and type(error.errno) is int:
            os_error = errno.errorcode.get(error.errno, "none")
        cause = error.__cause__
        if cause is None:
            break
        error = cause
    if boundary not in _QUALIFICATION_BOUNDARIES:
        boundary = "unknown"
    return f"!{stage}|{boundary}|{category}|{os_error}".encode("ascii")


def _worker_refusal(payload: bytes) -> SmokeError:
    stage = _WORKER_STAGES.get(payload)
    diagnostic = "worker refused" if stage is None else f"worker refused at {stage}"
    if stage is None and len(payload) <= 160:
        fields = payload.split(b"|")
        if len(fields) == 4:
            token, boundary, category, os_error = fields
            if (
                token in _WORKER_STAGES
                and boundary in {name.encode("ascii") for name in _QUALIFICATION_BOUNDARIES}
                and category in {kind.__name__.encode("ascii") for kind in _WORKER_EXCEPTION_TYPES} | {b"Exception"}
                and os_error in {name.encode("ascii") for name in errno.errorcode.values()} | {b"none"}
            ):
                diagnostic = (
                    f"worker refused at {_WORKER_STAGES[token]} "
                    f"[{boundary.decode('ascii')}; {category.decode('ascii')}; {os_error.decode('ascii')}]"
                )
    return _refused(RuntimeError(diagnostic))


def _worker_main() -> int:
    global _DEADLINE_SECONDS, _MAX_BYTES, _MAX_COMMANDS, _MAX_ENTRIES, _MAX_OUTPUT
    global _MAX_READS, _RLIMIT_AS, _RLIMIT_CPU, _RLIMIT_FSIZE, _RLIMIT_NOFILE, _RLIMIT_NPROC
    stage = 1
    boundary = "unknown"
    pipe_fd = -1
    try:
        raw = os.environ.pop(_WORKER_ENV)
        if len(raw) > 16384:
            raise _refused()
        state = json.loads(raw)
        if type(state) is not dict or set(state) != {
            "chain", "limits", "pipe", "root", "root_fd", "root_identity",
        }:
            raise _refused()
        root = Path(state["root"])
        if type(state["pipe"]) is not int or type(state["root_fd"]) is not int:
            raise _refused()
        if (
            type(state["root_identity"]) is not list or len(state["root_identity"]) != 3
            or any(type(item) is not int for item in state["root_identity"])
            or type(state["chain"]) is not list
        ):
            raise _refused()
        chain: list[tuple[int, str, int, tuple[int, int, int]]] = []
        for item in state["chain"]:
            if (
                type(item) is not list or len(item) != 4
                or type(item[0]) is not int or type(item[1]) is not str or type(item[2]) is not int
                or type(item[3]) is not list or len(item[3]) != 3
                or any(type(part) is not int for part in item[3])
            ):
                raise _refused()
            chain.append((item[0], item[1], item[2], tuple(item[3])))
        if not chain:
            raise _refused()
        limits = state["limits"]
        expected_limit_keys = {
            "deadline", "max_bytes", "max_commands", "max_entries", "max_output", "max_reads",
            "rlimit_as", "rlimit_cpu", "rlimit_fsize", "rlimit_nofile", "rlimit_nproc",
        }
        if (
            type(limits) is not dict or set(limits) != expected_limit_keys
            or any(type(value) not in (int, float) or value <= 0 for value in limits.values())
        ):
            raise _refused()
        _DEADLINE_SECONDS = float(limits["deadline"])
        _MAX_BYTES = int(limits["max_bytes"])
        _MAX_COMMANDS = int(limits["max_commands"])
        _MAX_ENTRIES = int(limits["max_entries"])
        _MAX_OUTPUT = int(limits["max_output"])
        _MAX_READS = int(limits["max_reads"])
        _RLIMIT_AS = int(limits["rlimit_as"])
        _RLIMIT_CPU = int(limits["rlimit_cpu"])
        _RLIMIT_FSIZE = int(limits["rlimit_fsize"])
        _RLIMIT_NOFILE = int(limits["rlimit_nofile"])
        _RLIMIT_NPROC = int(limits["rlimit_nproc"])
        pipe_fd = state["pipe"]
        stage = 2
        owned = _OwnedRoot(root, chain, state["root_fd"], tuple(state["root_identity"]))
        stage = 3
        _apply_worker_limits()
        namespace_enabled = _enable_network_namespace()
        temp_stage = root / ("runtime-stage-" + os.urandom(8).hex())
        temp_stage.mkdir(mode=0o700)
        tempfile.tempdir = os.fspath(temp_stage)
        budget = _Budget()
        stage = 4
        owned.revalidate()
        stage = 5
        def qualification_stage(name: str, revalidate: bool = False) -> None:
            nonlocal boundary
            boundary = name
            if revalidate:
                owned.revalidate()

        with denied_network(), guarded_subprocesses(budget, owned), deterministic_environment():
            record = _qualification(owned.root, budget, qualification_stage)
        stage = 6
        boundary = "unknown"
        owned.revalidate()
        if namespace_enabled:
            record["skipped_capabilities"] = []
        payload = _canonical_json(record)
        stage = 7
        if len(payload) > _MAX_OUTPUT:
            raise _refused()
        view = memoryview(payload)
        while view:
            try:
                written = os.write(pipe_fd, view)
            except BlockingIOError:
                time.sleep(0.001)
                continue
            view = view[written:]
        os._exit(0)
    except BaseException as exc:
        if pipe_fd >= 0:
            try:
                os.write(pipe_fd, _worker_failure_payload(stage, boundary, exc))
            except OSError:
                pass
        os._exit(70)


def _supervised_qualification(owned: _OwnedRoot) -> dict[str, object]:
    with _SUPERVISOR_LOCK:
        read_fd, write_fd = os.pipe2(os.O_CLOEXEC | os.O_NONBLOCK)
        pid = os.fork()
        if pid == 0:
            try:
                os.close(read_fd)
                os.setsid()
                descriptors = {write_fd, owned.root_fd}
                chain_state: list[list[object]] = []
                for parent, name, child, identity in owned.chain:
                    descriptors.update((parent, child))
                    chain_state.append([parent, name, child, list(identity)])
                for descriptor in descriptors:
                    os.set_inheritable(descriptor, True)
                state = {
                    "chain": chain_state, "pipe": write_fd, "root": str(owned.root),
                    "root_fd": owned.root_fd, "root_identity": list(owned.root_identity),
                    "limits": {
                        "deadline": _DEADLINE_SECONDS, "max_bytes": _MAX_BYTES,
                        "max_commands": _MAX_COMMANDS, "max_entries": _MAX_ENTRIES,
                        "max_output": _MAX_OUTPUT, "max_reads": _MAX_READS,
                        "rlimit_as": _RLIMIT_AS, "rlimit_cpu": _RLIMIT_CPU,
                        "rlimit_fsize": _RLIMIT_FSIZE, "rlimit_nofile": _RLIMIT_NOFILE,
                        "rlimit_nproc": _RLIMIT_NPROC,
                    },
                }
                environment = _safe_child_environment({})
                environment[_WORKER_ENV] = json.dumps(state, sort_keys=True, separators=(",", ":"))
                environment["PYTHONHASHSEED"] = "0"
                os.execve(sys.executable, (sys.executable, str(Path(__file__).resolve()), "--worker"), environment)
            except BaseException:
                try:
                    os.close(write_fd)
                except OSError:
                    pass
                os._exit(70)

        os.close(write_fd)
        _OWNED_GROUPS.add(pid)
        selector = selectors.DefaultSelector()
        selector.register(read_fd, selectors.EVENT_READ)
        payload = bytearray()
        deadline = time.monotonic() + _SUPERVISOR_SECONDS
        eof = False
        failure: BaseException | None = None
        try:
            while not eof:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise _refused()
                events = selector.select(min(remaining, 0.05))
                for _key, _mask in events:
                    try:
                        chunk = os.read(read_fd, 65536)
                    except BlockingIOError:
                        continue
                    if not chunk:
                        eof = True
                        break
                    payload.extend(chunk)
                    if len(payload) > _MAX_OUTPUT:
                        raise _refused()
        except BaseException as exc:
            failure = exc
        finally:
            selector.close()
            os.close(read_fd)
            try:
                _retire_group(pid)
            except BaseException as exc:
                failure = failure or exc
            try:
                _waited, status = os.waitpid(pid, 0)
            except ChildProcessError as exc:
                failure = failure or exc
                status = 1
        if failure is not None:
            raise _refused(failure)
        if not os.WIFEXITED(status) or os.WEXITSTATUS(status) != 0:
            raise _worker_refusal(bytes(payload))
        try:
            record = json.loads(payload)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise _refused(exc)
        if type(record) is not dict:
            raise _refused()
        return record


def run(root: object, *, _qualification_hook=None) -> dict[str, object]:
    owned = _OwnedRoot.capture(root)
    budget = _Budget()
    record: dict[str, object] | None = None
    failure: BaseException | None = None
    cleanup_error: BaseException | None = None
    try:
        owned.revalidate()
        if _inventory_fd(owned.root_fd) != (0, 0):
            raise _refused()
        if _qualification_hook is None:
            record = _supervised_qualification(owned)
        else:
            with denied_network(), guarded_subprocesses(budget, owned), deterministic_environment():
                record = _qualification_hook(owned.root, budget)
        owned.revalidate()
        _inventory_fd(owned.root_fd)
    except BaseException as exc:
        failure = exc
    finally:
        for group in tuple(_OWNED_GROUPS):
            try:
                _retire_group(group)
            except BaseException as exc:
                cleanup_error = cleanup_error or exc
        try:
            owned.cleanup()
        except BaseException as exc:
            cleanup_error = cleanup_error or exc
        finally:
            owned.close()
    if cleanup_error is not None:
        error = SmokeCleanupRequired("publication qualification cleanup required")
        if failure is not None:
            raise error from failure
        raise error from cleanup_error
    if failure is not None:
        raise failure
    assert record is not None
    return record


def _validate_success_record(record: object) -> dict[str, object]:
    if type(record) is not dict or set(record) != {
        "bundle", "cleanup", "commits", "digests", "limits", "result", "schema_version",
        "skipped_capabilities", "states",
    }:
        raise _refused()
    if type(record["schema_version"]) is not int or record["schema_version"] != 1 or record["result"] != "pass":
        raise _refused()
    if record["bundle"] != {"mode": "0600", "restored": True, "separation": True}:
        raise _refused()
    if record["cleanup"] != {"paths": 0, "processes": 0, "repositories": 0, "worktrees": 0}:
        raise _refused()
    commits = record["commits"]
    digests = record["digests"]
    expected_limits = {
        "address_space_bytes": _RLIMIT_AS, "commands": _MAX_COMMANDS,
        "cpu_seconds": _RLIMIT_CPU, "entries": _MAX_ENTRIES,
        "file_bytes": _RLIMIT_FSIZE, "files": _RLIMIT_NOFILE,
        "output_bytes": _MAX_OUTPUT, "processes": _RLIMIT_NPROC,
        "reads": _MAX_READS,
        "root_bytes": _MAX_BYTES, "wall_seconds": int(_SUPERVISOR_SECONDS),
    }
    if (
        type(commits) is not dict or set(commits) != {"lost_response", "published"}
        or any(type(value) is not int or value < 0 for value in commits.values())
        or type(digests) is not dict or set(digests) != {"bundle", "catalog", "custom"}
        or any(type(value) is not str or re.fullmatch(r"[0-9a-f]{64}", value) is None for value in digests.values())
        or record["limits"] != expected_limits
        or record["states"] != ["managed", "modified", "custom", "dirty", "pending"]
        or record["skipped_capabilities"] not in ([], ["network-namespace"])
    ):
        raise _refused()
    raw = json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    if (
        any(character in raw for character in ("/", "\\", "@"))
        or re.search(r"(?i)(?:password|credential|private.key|plaintext|payload|socket|database|token|secret)", raw)
    ):
        raise _refused()
    return record


def encode_success(record: dict[str, object]) -> str:
    validated = _validate_success_record(record)
    return json.dumps(validated, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n"


def main(arguments: list[str] | None = None) -> int:
    if arguments is None:
        import sys
        arguments = sys.argv[1:]
    if arguments == ["--worker"] and _WORKER_ENV in os.environ:
        return _worker_main()
    if arguments:
        return 2
    root = Path(tempfile.mkdtemp(prefix="wildstone-publication-", dir="/var/tmp"))
    try:
        record = run(root)
        evidence_root = os.environ.get("WILDSTONE_CATALOG_EVIDENCE")
        if evidence_root:
            destination = Path(evidence_root)
            destination.mkdir(parents=True, exist_ok=True, mode=0o700)
            output = destination / "publication.json"
            output.write_text(encode_success(record), encoding="utf-8")
            output.chmod(0o600)
        print(encode_success(record), end="")
        return 0
    except (SmokeError, PublicationError, ValueError, OSError):
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
