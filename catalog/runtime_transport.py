"""Backend-only read transport. Not a runtime observer, plan, or public DTO API.

Executable paths and the local Unix endpoint are trusted backend configuration,
never installation-request fields. Raw stdout is private input to future bounded
parsers, not a browser/result payload. No shell, context, caller environment or
arbitrary command callback is accepted. One session has one cumulative budget.
"""
from __future__ import annotations

import json
import math
import os
import re
import tempfile
from dataclasses import dataclass, fields
from pathlib import Path

from catalog import publication
from catalog.schema import (OperationBudget, OperationLimits, ValidationError,
                            load_bounded_json, validate_project_name)

DEFAULT_LIMITS = OperationLimits(subprocesses=32, elapsed_seconds=30,
    subprocess_seconds=30, subprocess_output_bytes=16 * 1024 * 1024)
_ID = re.compile(r"[0-9a-f]{64}\Z")
_IMAGE = re.compile(r"(?:sha256:[0-9a-f]{64}|[a-z0-9][a-z0-9._:/-]{0,239}@sha256:[0-9a-f]{64})\Z")
_READS = {
    "version": ("version", "--format", "{{json .}}"),
    "info": ("info", "--format", "{{json .}}"),
    "container_list": ("container", "ls", "--all", "--no-trunc", "--format", "{{json .}}"),
    "network_list": ("network", "ls", "--no-trunc", "--format", "{{json .}}"),
    "compose_version": ("version", "--short"),
}
_INSPECTS = {"container_inspect": "container", "image_inspect": "image", "network_inspect": "network"}


class TransportRefusal(ValidationError):
    """Fixed redacted diagnostic, never daemon output or connection details."""


@dataclass(frozen=True, slots=True, repr=False)
class BackendConfig:
    """Trusted local backend settings; deliberately absent from request schemas.

    Both executables must be installed, trusted binaries (or explicitly trusted
    test fixtures). Compose is invoked directly, never discovered as a plugin.
    Remote/TLS/SSH/context transports are deliberately unsupported in this slice.
    """
    endpoint: str
    docker_executable: str
    compose_executable: str
    scratch_root: str


def _path(value):
    if (type(value) is not str or not 1 <= len(value) <= 1024
            or re.fullmatch(r"/[A-Za-z0-9_./+-]+", value) is None
            or value != os.path.normpath(value) or value.startswith("//")
            or any(part in {"", ".", ".."} for part in value[1:].split("/"))):
        raise TransportRefusal("runtime transport: invalid configuration")
    return value


def _limits(value):
    source = DEFAULT_LIMITS if value is None else value
    if type(source) is not OperationLimits:
        raise TransportRefusal("runtime transport: invalid limits")
    copied = {}
    for field in fields(OperationLimits):
        item = object.__getattribute__(source, field.name)
        maximum = getattr(DEFAULT_LIMITS, field.name)
        if field.name.endswith("_seconds"):
            valid = type(item) in (int, float) and 0 < item <= maximum and math.isfinite(item)
        else:
            valid = type(item) is int and 0 <= item <= maximum
        if not valid:
            raise TransportRefusal("runtime transport: invalid limits")
        copied[field.name] = item
    return OperationLimits(**copied)


class RuntimeTransport:
    """One single-use backend session; not shareable between concurrent calls."""

    def __init__(self, config: BackendConfig, *, operation_limits=None):
        if type(config) is not BackendConfig:
            raise TransportRefusal("runtime transport: invalid configuration")
        try:
            values = tuple(object.__getattribute__(config, field.name) for field in fields(BackendConfig))
        except AttributeError:
            raise TransportRefusal("runtime transport: invalid configuration") from None
        if any(type(value) is not str for value in values):
            raise TransportRefusal("runtime transport: invalid configuration")
        endpoint, docker, compose, scratch = values
        if not endpoint.startswith("unix://"):
            raise TransportRefusal("runtime transport: invalid configuration")
        _path(endpoint[7:])
        self._config = BackendConfig(endpoint, _path(docker), _path(compose), _path(scratch))
        self._budget = OperationBudget.start(_limits(operation_limits))
        self._temporary = None
        self._closed = False

    def __enter__(self):
        if type(self) is not RuntimeTransport or self._temporary is not None or self._closed:
            raise TransportRefusal("runtime transport: invalid session")
        try:
            self._budget.check()
            self._temporary = tempfile.TemporaryDirectory(
                prefix="wildstone-runtime-", dir=self._config.scratch_root)
            self._private = self._temporary.name
            path = Path(self._private) / "config.json"
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            try:
                stream = os.fdopen(descriptor, "wb")
            except BaseException:
                os.close(descriptor)
                raise
            with stream:
                stream.write(b'{"auths":{},"currentContext":""}\n')
            self._environment = {
                "PATH": "/usr/bin:/bin", "HOME": self._private,
                "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8",
                "DOCKER_CONFIG": self._private, "DOCKER_HOST": self._config.endpoint,
                "COMPOSE_DISABLE_ENV_FILE": "1", "COMPOSE_ANSI": "never",
            }
            return self
        except BaseException as exc:
            self._close()
            if not isinstance(exc, Exception):
                raise
            raise TransportRefusal("runtime transport: session refused") from None

    def _close(self):
        try:
            if self._temporary is not None:
                self._temporary.cleanup()
        except Exception:
            raise TransportRefusal("runtime transport: cleanup refused") from None
        finally:
            self._temporary = None
            self._closed = True

    def __exit__(self, *exception):
        self._close()

    def _active(self):
        if type(self) is not RuntimeTransport or self._temporary is None or self._closed:
            raise TransportRefusal("runtime transport: invalid session")
        self._budget.check()

    def read(self, operation: str, operands: tuple[str, ...] = ()) -> bytes:
        # Exact builtins before hashing, iteration, string methods, or equality.
        if (type(self) is not RuntimeTransport or type(operation) is not str
                or len(operation) > 32 or type(operands) is not tuple or len(operands) > 256):
            raise TransportRefusal("runtime transport: invalid command")
        if any(type(value) is not str or len(value) > 320 for value in operands):
            raise TransportRefusal("runtime transport: invalid command")
        if operation in _READS and not operands:
            arguments = _READS[operation]
        elif operation in _INSPECTS and operands:
            pattern = _IMAGE if operation == "image_inspect" else _ID
            if len(set(operands)) != len(operands) or any(pattern.fullmatch(value) is None for value in operands):
                raise TransportRefusal("runtime transport: invalid command")
            arguments = (_INSPECTS[operation], "inspect", "--", *operands)
        else:
            raise TransportRefusal("runtime transport: invalid command")
        return self._invoke(arguments, compose=operation == "compose_version")

    def _compose_config(self, compose_fd, project_directory, env_fd, interpolation, *, raw_paths):
        """Bridge called only after the inherited source/descriptor validators.

        Interpolation is reviewed fixture data, not a process environment. Never
        permit it to change executable discovery, Docker or Compose control state.
        """
        try:
            if (type(compose_fd) is not int or compose_fd < 3 or env_fd is not None
                    or type(project_directory) is not type(Path())
                    or type(raw_paths) is not bool or raw_paths
                    or type(interpolation) is not dict or len(interpolation) > 256):
                raise TransportRefusal("runtime transport: invalid Compose input")
            directory = _path(str(project_directory))
            name = validate_project_name(project_directory.name)
            environment = dict(self._environment)
            for key, value in interpolation.items():
                if (type(key) is not str or type(value) is not str
                        or len(key) > 128 or len(value) > 4096
                        or re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key) is None or "\0" in value):
                    raise TransportRefusal("runtime transport: invalid Compose input")
                if key == "PATH" and value == os.defpath:
                    continue  # Existing renderer's one fixed base variable.
                if (key in environment or key in {"SHELL", "ENV", "BASH_ENV", "CDPATH"}
                        or key.startswith(("DOCKER_", "COMPOSE_", "XDG_", "LD_", "PYTHON", "SSL_"))):
                    raise TransportRefusal("runtime transport: invalid Compose input")
                environment[key] = value
            snapshot = publication._TreeSnapshot.capture(project_directory,
                operation_budget=self._budget)
            try:
                version = self.read("compose_version")
                if re.fullmatch(rb"2\.40\.3(?:\+[A-Za-z0-9.~_-]{1,128})?\n", version) is None:
                    raise TransportRefusal("runtime transport: unsupported Compose")
                output = self._invoke(("--ansi", "never", "--env-file", "/dev/null",
                    "--project-directory", directory, "--project-name", name,
                    "-f", f"/proc/self/fd/{compose_fd}", "config", "--format", "json"),
                    compose=True, pass_fds=(compose_fd,), environment=environment)
                snapshot.revalidate()
            finally:
                snapshot.close()
            # The shared parser bounds depth, collections, scalar sizes and
            # duplicate keys before the inherited renderer consumes the model.
            model = load_bounded_json(output)
            return (json.dumps(model, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n").encode()
        except (OSError, ValueError, RuntimeError, MemoryError, RecursionError):
            raise TransportRefusal("runtime transport: Compose refused") from None

    def _invoke(self, arguments, *, compose=False, pass_fds=(), environment=None):
        # Internal only: no public arbitrary-argv method or callback. Every caller
        # above (and the validated Compose bridge below) builds fixed arguments.
        try:
            self._active()
            # Require positive combined stdout/stderr capacity before launch,
            # even for a silent command. Overflow cannot reset this budget.
            if self._budget.subprocess_output_bytes >= self._budget.limits.subprocess_output_bytes:
                raise TransportRefusal("runtime transport: command refused")
            executable = self._config.compose_executable if compose else self._config.docker_executable
            command = (executable, *arguments) if compose else (
                executable, "--config", self._private, "--host", self._config.endpoint, *arguments)
            return publication._run_bounded_process(command, pass_fds,
                dict(self._environment if environment is None else environment),
                self._budget, account_git=False, require_empty_stderr=True)
        except (OSError, ValueError, RuntimeError):
            raise TransportRefusal("runtime transport: command refused") from None
