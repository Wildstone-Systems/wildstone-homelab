#!/usr/bin/env python3
"""Fail-closed Compose storage relocation guard for Arcane adoption."""

from __future__ import annotations

import argparse
import errno
import json
import os
import selectors
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, NoReturn

try:
    import yaml
except ImportError:  # Redacted fail-closed handling occurs in the validator.
    yaml = None  # type: ignore[assignment]

MAX_COMPOSE_BYTES = 1024 * 1024
MAX_ENV_BYTES = 128 * 1024
MAX_STDOUT_BYTES = 4 * 1024 * 1024
MAX_STDERR_BYTES = 64 * 1024
MAX_BASELINE_BYTES = 1024 * 1024
COMPOSE_DEADLINE_SECONDS = 30.0
PYYAML_VERSION = "6.0.3"
MAX_YAML_NODES = 4096
MAX_YAML_SCALAR_BYTES = 512 * 1024
MAX_YAML_DEPTH = 64
MAX_YAML_ALIASES = 0


if yaml is not None:
    class ShapeLoader(yaml.BaseLoader):
        def construct_mapping(self, node: Any, deep: bool = False) -> dict[str, Any]:
            if not isinstance(node, yaml.MappingNode):
                refuse()
            mapping: dict[str, Any] = {}
            for key_node, value_node in node.value:
                key = self.construct_object(key_node, deep=deep)
                if not isinstance(key, str) or key in mapping:
                    refuse()
                mapping[key] = self.construct_object(value_node, deep=deep)
            return mapping
else:
    ShapeLoader = None  # type: ignore[misc,assignment]


class GuardError(RuntimeError):
    pass


def refuse() -> NoReturn:
    raise GuardError("refused")


def canonical(path: Path) -> str:
    return str(path.resolve(strict=False))


def _validate_compose_source(data: bytes) -> dict[str, Any]:
    if yaml is None or yaml.__version__ != PYYAML_VERSION:
        refuse()
    try:
        source = data.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        refuse()
    nodes = 0
    scalar_bytes = 0
    depth = 0
    aliases = 0
    try:
        for event in yaml.parse(source, Loader=yaml.BaseLoader):
            if isinstance(event, (yaml.events.MappingStartEvent, yaml.events.SequenceStartEvent)):
                nodes += 1
                depth += 1
                if depth > MAX_YAML_DEPTH or event.anchor is not None or event.tag is not None:
                    refuse()
            elif isinstance(event, (yaml.events.MappingEndEvent, yaml.events.SequenceEndEvent)):
                depth -= 1
                if depth < 0:
                    refuse()
            elif isinstance(event, yaml.events.ScalarEvent):
                nodes += 1
                scalar_bytes += len(event.value.encode("utf-8"))
                if event.anchor is not None or event.tag is not None or event.value == "<<":
                    refuse()
            elif isinstance(event, yaml.events.AliasEvent):
                nodes += 1
                aliases += 1
                if aliases > MAX_YAML_ALIASES:
                    refuse()
            if nodes > MAX_YAML_NODES or scalar_bytes > MAX_YAML_SCALAR_BYTES:
                refuse()
        if depth != 0:
            refuse()
        model = yaml.load(source, Loader=ShapeLoader)
    except (yaml.YAMLError, ValueError, RecursionError, MemoryError):
        refuse()
    if not isinstance(model, dict) or any(not isinstance(key, str) for key in model):
        refuse()
    if "include" in model:
        refuse()
    services = model.get("services")
    if not isinstance(services, dict):
        refuse()
    for service_name, service in services.items():
        if not isinstance(service_name, str) or not isinstance(service, dict):
            refuse()
        if "extends" in service or "env_file" in service:
            refuse()
    return model


def preserve_bind_create_host_path(
    source_model: dict[str, Any], rendered_model: dict[str, Any],
) -> dict[str, Any]:
    """Restore explicit bind-creation policy omitted by Compose JSON output."""

    source_services = source_model.get("services")
    rendered_services = rendered_model.get("services")
    if not isinstance(source_services, dict) or not isinstance(rendered_services, dict):
        refuse()
    policies: dict[tuple[str, str], bool] = {}
    for service_name, service in source_services.items():
        if not isinstance(service_name, str) or not isinstance(service, dict):
            refuse()
        volumes = service.get("volumes", [])
        if not isinstance(volumes, list):
            refuse()
        for mount in volumes:
            if not isinstance(mount, dict) or mount.get("type") != "bind":
                continue
            target = mount.get("target")
            if not isinstance(target, str) or not target:
                refuse()
            identity = (service_name, target)
            if identity in policies:
                refuse()
            bind = mount.get("bind")
            if bind is None:
                continue
            if not isinstance(bind, dict):
                refuse()
            value = bind.get("create_host_path")
            if not isinstance(value, str) or value not in {"true", "false"}:
                continue
            policies[identity] = value == "true"

    result = json.loads(json.dumps(rendered_model))
    for service_name, service in result["services"].items():
        if not isinstance(service_name, str) or not isinstance(service, dict):
            refuse()
        volumes = service.get("volumes", [])
        if not isinstance(volumes, list):
            refuse()
        for mount in volumes:
            if not isinstance(mount, dict) or mount.get("type") != "bind":
                continue
            target = mount.get("target")
            if not isinstance(target, str) or not target:
                refuse()
            identity = (service_name, target)
            if identity not in policies:
                continue
            bind = mount.setdefault("bind", {})
            if not isinstance(bind, dict):
                refuse()
            if "create_host_path" in bind and (
                    type(bind["create_host_path"]) is not bool
                    or bind["create_host_path"] != policies[identity]):
                refuse()
            bind["create_host_path"] = policies[identity]
    return result


def _open_validated_file(
    root: Path, name: str, maximum: int, *, inspect_compose: bool,
    operation_budget: Any = None,
) -> int:
    if not name or name in {".", ".."} or "/" in name or "\x00" in name:
        refuse()
    try:
        root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        refuse()
    path_fd = -1
    read_fd = -1
    try:
        path_fd = os.open(name, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=root_fd)
        info = os.fstat(path_fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > maximum:
            refuse()
        if operation_budget is not None:
            operation_budget.charge_file_operation()
            operation_budget.ensure_filesystem_bytes(info.st_size)
        read_fd = os.open(f"/proc/self/fd/{path_fd}", os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
        read_info = os.fstat(read_fd)
        if (read_info.st_dev, read_info.st_ino, stat.S_IFMT(read_info.st_mode)) != (
            info.st_dev, info.st_ino, stat.S_IFMT(info.st_mode),
        ):
            refuse()
        data = b""
        while len(data) <= maximum:
            chunk = os.read(read_fd, min(65536, maximum + 1 - len(data)))
            if not chunk:
                break
            if operation_budget is not None:
                operation_budget.charge_filesystem_bytes(len(chunk))
            data += chunk
        if len(data) > maximum:
            refuse()
        if inspect_compose:
            if operation_budget is not None:
                operation_budget.charge_durable_inspection()
            _validate_compose_source(data)
        os.lseek(read_fd, 0, os.SEEK_SET)
        result = read_fd
        read_fd = -1
        return result
    except OSError:
        refuse()
    finally:
        if read_fd >= 0:
            os.close(read_fd)
        if path_fd >= 0:
            os.close(path_fd)
        os.close(root_fd)


def _open_compose_input(
    path: Path, root: Path, expected_name: str = "compose.yaml",
    operation_budget: Any = None,
) -> int:
    root_absolute = root.absolute()
    if path.absolute() != root_absolute / expected_name:
        refuse()
    return _open_validated_file(
        root_absolute, expected_name, MAX_COMPOSE_BYTES, inspect_compose=True,
        operation_budget=operation_budget,
    )


def _open_environment(
    project_directory: Path, operation_budget: Any = None,
) -> tuple[int | None, str]:
    try:
        return_fd = _open_validated_file(
            project_directory.absolute(), ".env", MAX_ENV_BYTES,
            inspect_compose=False, operation_budget=operation_budget,
        )
        return return_fd, f"/proc/self/fd/{return_fd}"
    except GuardError:
        try:
            root_fd = os.open(project_directory.absolute(), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except OSError as error:
            if error.errno == errno.ENOENT:
                return None, "/dev/null"
            refuse()
        try:
            try:
                os.stat(".env", dir_fd=root_fd, follow_symlinks=False)
            except FileNotFoundError:
                return None, "/dev/null"
            refuse()
        finally:
            os.close(root_fd)


def _compose_environment() -> dict[str, str]:
    allowed = {
        "PATH", "HOME", "DOCKER_CONFIG", "DOCKER_HOST", "DOCKER_CONTEXT",
        "XDG_RUNTIME_DIR", "SSL_CERT_FILE", "SSL_CERT_DIR",
    }
    return {key: value for key, value in os.environ.items() if key in allowed}


def _kill_and_reap(process: subprocess.Popen[bytes]) -> None:
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    try:
        process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        try:
            process.kill()
        except ProcessLookupError:
            pass
        process.wait()


def _run_compose_with_deadline(
    command: list[str], pass_fds: tuple[int, ...], *,
    environment: dict[str, str] | None, operation_budget: Any,
    local_deadline: float,
) -> bytes:
    try:
        process = subprocess.Popen(
            command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
            pass_fds=pass_fds, close_fds=True, start_new_session=True,
            env=os.environ.copy() if environment is None else environment,
        )
    except OSError:
        refuse()
    assert process.stdout is not None and process.stderr is not None
    selector = selectors.DefaultSelector()
    stdout = bytearray()
    stderr = bytearray()
    failed = False
    try:
        for stream, label in ((process.stdout, "stdout"), (process.stderr, "stderr")):
            os.set_blocking(stream.fileno(), False)
            selector.register(stream, selectors.EVENT_READ, label)
        deadline = time.monotonic() + local_deadline
        while selector.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                failed = True
                break
            for key, _ in selector.select(min(0.1, remaining)):
                try:
                    chunk = os.read(key.fileobj.fileno(), 65536)
                except BlockingIOError:
                    continue
                if not chunk:
                    selector.unregister(key.fileobj)
                    continue
                target = stdout if key.data == "stdout" else stderr
                limit = MAX_STDOUT_BYTES if key.data == "stdout" else MAX_STDERR_BYTES
                if operation_budget is not None:
                    operation_budget.charge_subprocess_output(len(chunk))
                if len(target) + len(chunk) > limit:
                    failed = True
                    break
                target.extend(chunk)
            if failed:
                break
        if failed:
            _kill_and_reap(process)
            refuse()
        try:
            return_code = process.wait(timeout=max(0.1, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            _kill_and_reap(process)
            refuse()
        if return_code != 0 or stderr:
            _kill_and_reap(process)
            refuse()
        # A successful parent must not leave a background member of its isolated
        # process group alive after closing the captured streams.
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        return bytes(stdout)
    finally:
        selector.close()
        if process.poll() is None:
            _kill_and_reap(process)
        process.stdout.close()
        process.stderr.close()


def _run_compose(
    command: list[str], pass_fds: tuple[int, ...], *,
    environment: dict[str, str] | None = None, operation_budget: Any = None,
) -> bytes:
    local_deadline = (
        COMPOSE_DEADLINE_SECONDS if operation_budget is None
        else operation_budget.start_subprocess(COMPOSE_DEADLINE_SECONDS)
    )
    try:
        result = _run_compose_with_deadline(
            command, pass_fds, environment=environment,
            operation_budget=operation_budget, local_deadline=local_deadline,
        )
    except BaseException:
        if operation_budget is not None:
            try:
                operation_budget.finish_subprocess()
            except BaseException:
                pass
        raise
    if operation_budget is not None:
        operation_budget.finish_subprocess()
    return result


def _render_open_input(
    compose_fd: int,
    project_directory: Path,
    env_fd: int | None,
    env_path: str,
    *,
    raw_paths: bool,
    environment: dict[str, str] | None = None,
    directory_fds: tuple[int, ...] = (),
    operation_budget: Any = None,
    read_transport: Any = None,
) -> dict[str, Any]:
    command = ["docker", "compose"]
    if env_fd is not None:
        command.extend(("--env-file", env_path))
    command.extend((
        "--project-directory", str(project_directory),
        "-f", f"/proc/self/fd/{compose_fd}", "config",
    ))
    if raw_paths:
        command.append("--no-path-resolution")
    command.extend(("--format", "json"))
    descriptors = (compose_fd, *directory_fds) if env_fd is None else (
        compose_fd, env_fd, *directory_fds,
    )
    if read_transport is None:
        output = _run_compose(
            command,
            descriptors,
            environment=_compose_environment() if environment is None else environment,
            operation_budget=operation_budget,
        )
    else:
        # This optional backend seam changes only process invocation. Retain the
        # existing source opening, YAML validation, normalization and bind policy.
        from catalog.runtime_transport import RuntimeTransport
        if type(read_transport) is not RuntimeTransport or operation_budget is not read_transport._budget:
            refuse()
        output = read_transport._compose_config(compose_fd, project_directory,
            env_fd, environment, raw_paths=raw_paths)
    try:
        model = json.loads(output)
    except (json.JSONDecodeError, UnicodeDecodeError):
        refuse()
    if not isinstance(model, dict) or not isinstance(model.get("services"), dict):
        refuse()
    try:
        source = os.pread(compose_fd, MAX_COMPOSE_BYTES + 1, 0)
    except OSError:
        refuse()
    if len(source) > MAX_COMPOSE_BYTES:
        refuse()
    return preserve_bind_create_host_path(_validate_compose_source(source), model)


def render(
    compose: Path,
    compose_root: Path,
    project_directory: Path,
    *,
    raw_paths: bool,
    environment: dict[str, str] | None = None,
    directory_fds: tuple[int, ...] = (),
    operation_budget: Any = None,
    read_transport: Any = None,
) -> dict[str, Any]:
    compose_fd = _open_compose_input(
        compose, compose_root, operation_budget=operation_budget,
    )
    env_fd: int | None = None
    try:
        env_fd, env_path = _open_environment(project_directory, operation_budget)
        return _render_open_input(
            compose_fd,
            project_directory,
            env_fd,
            env_path,
            raw_paths=raw_paths,
            environment=environment,
            directory_fds=directory_fds,
            operation_budget=operation_budget,
            **({"read_transport": read_transport} if read_transport is not None else {}),
        )
    finally:
        os.close(compose_fd)
        if env_fd is not None:
            os.close(env_fd)


def storage_snapshot(model: dict[str, Any]) -> dict[str, Any]:
    services = model.get("services")
    if not isinstance(services, dict):
        refuse()
    mounts: list[dict[str, Any]] = []
    volume_references: set[str] = set()
    identities: set[tuple[str, str]] = set()
    for service_name, service in services.items():
        if not isinstance(service_name, str) or not isinstance(service, dict):
            refuse()
        service_mounts = service.get("volumes", [])
        if not isinstance(service_mounts, list):
            refuse()
        for mount in service_mounts:
            if not isinstance(mount, dict):
                refuse()
            target = mount.get("target")
            mount_type = mount.get("type")
            if not isinstance(target, str) or not target or not isinstance(mount_type, str):
                refuse()
            identity = (service_name, target)
            if identity in identities:
                refuse()
            identities.add(identity)
            normalized = json.loads(json.dumps(mount, sort_keys=True))
            if mount_type == "bind":
                source = normalized.get("source")
                if not isinstance(source, str) or not source:
                    refuse()
                normalized["source"] = canonical(Path(source))
            elif mount_type == "volume":
                source = normalized.get("source")
                if not isinstance(source, str) or not source:
                    refuse()
                volume_references.add(source)
            mounts.append({"service": service_name, "mount": normalized})
    mounts.sort(key=lambda item: (item["service"], item["mount"]["target"]))
    definitions = model.get("volumes", {})
    if not isinstance(definitions, dict):
        refuse()
    referenced_definitions: dict[str, Any] = {}
    for name in sorted(volume_references):
        definition = definitions.get(name)
        if not isinstance(definition, dict):
            refuse()
        referenced_definitions[name] = json.loads(json.dumps(definition, sort_keys=True))
    return {"mounts": mounts, "volumes": referenced_definitions}


def raw_bind_tokens(model: dict[str, Any]) -> list[tuple[str, str, str, dict[str, Any]]]:
    tokens: list[tuple[str, str, str, dict[str, Any]]] = []
    services = model.get("services")
    if not isinstance(services, dict):
        refuse()
    for service_name, service in services.items():
        if not isinstance(service_name, str) or not isinstance(service, dict):
            refuse()
        volumes = service.get("volumes", [])
        if not isinstance(volumes, list):
            refuse()
        for mount in volumes:
            if not isinstance(mount, dict) or mount.get("type") != "bind":
                continue
            source = mount.get("source")
            target = mount.get("target")
            if not isinstance(source, str) or not source or not isinstance(target, str) or not target:
                refuse()
            access = {key: value for key, value in mount.items() if key != "source"}
            tokens.append((service_name, target, source, access))
    tokens.sort(key=lambda item: (item[0], item[1]))
    if len({(item[0], item[1]) for item in tokens}) != len(tokens):
        refuse()
    return tokens


def _write_baseline(
    path: Path, storage: dict[str, Any], parent_descriptor: int | None = None,
    operation_budget: Any = None,
) -> None:
    payload = (json.dumps({"schema_version": 2, "storage": storage}, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
    if len(payload) > MAX_BASELINE_BYTES:
        refuse()
    if operation_budget is not None:
        operation_budget.charge_file_operation()
        operation_budget.ensure_filesystem_bytes(len(payload))
        operation_budget.charge_namespace_entry()
    if parent_descriptor is None:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    parent_fd = -1
    try:
        parent_fd = (
            os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            if parent_descriptor is None else os.dup(parent_descriptor)
        )
        descriptor = os.open(path.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=parent_fd)
        with os.fdopen(descriptor, "wb", closefd=True) as stream:
            written = stream.write(payload)
            if operation_budget is not None:
                operation_budget.charge_filesystem_bytes(written)
            stream.flush()
            if operation_budget is not None:
                operation_budget.charge_durable_inspection()
            os.fsync(stream.fileno())
        if operation_budget is not None:
            operation_budget.charge_durable_inspection()
        os.fsync(parent_fd)
    except OSError:
        if parent_fd >= 0:
            try:
                os.unlink(path.name, dir_fd=parent_fd)
            except OSError:
                pass
        refuse()
    finally:
        if parent_fd >= 0:
            os.close(parent_fd)


def _read_baseline(
    path: Path, parent_descriptor: int | None = None,
    operation_budget: Any = None,
) -> dict[str, Any]:
    try:
        descriptor = os.open(
            path if parent_descriptor is None else path.name,
            os.O_RDONLY | os.O_NOFOLLOW,
            dir_fd=None if parent_descriptor is None else parent_descriptor,
        )
        with os.fdopen(descriptor, "rb", closefd=True) as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > MAX_BASELINE_BYTES:
                refuse()
            if stat.S_IMODE(info.st_mode) & 0o077:
                refuse()
            if operation_budget is not None:
                operation_budget.charge_file_operation()
                operation_budget.ensure_filesystem_bytes(info.st_size)
            chunks: list[bytes] = []
            remaining = info.st_size
            while remaining:
                chunk = stream.read(min(65_536, remaining))
                if not chunk:
                    refuse()
                if operation_budget is not None:
                    operation_budget.charge_filesystem_bytes(len(chunk))
                chunks.append(chunk)
                remaining -= len(chunk)
            data = b"".join(chunks)
        if len(data) > MAX_BASELINE_BYTES:
            refuse()
        if operation_budget is not None:
            operation_budget.charge_durable_inspection()
        document = json.loads(data)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        refuse()
    if not isinstance(document, dict) or set(document) != {"schema_version", "storage"}:
        refuse()
    if document["schema_version"] != 2 or not isinstance(document["storage"], dict):
        refuse()
    return document["storage"]


def preflight(
    compose: Path, source_directory: Path, destination_directory: Path, baseline: Path,
    *, baseline_directory_fd: int | None = None,
    environment: dict[str, str] | None = None, operation_budget: Any = None,
) -> None:
    compose_fd = _open_compose_input(
        compose, source_directory, operation_budget=operation_budget,
    )
    env_fd: int | None = None
    try:
        env_fd, env_path = _open_environment(source_directory, operation_budget)
        resolved_model = _render_open_input(
            compose_fd, source_directory, env_fd, env_path,
            raw_paths=False, environment=environment, operation_budget=operation_budget,
        )
        raw_model = _render_open_input(
            compose_fd, source_directory, env_fd, env_path,
            raw_paths=True, environment=environment, operation_budget=operation_budget,
        )
    finally:
        os.close(compose_fd)
        if env_fd is not None:
            os.close(env_fd)
    storage = storage_snapshot(resolved_model)
    resolved_binds = [item for item in storage["mounts"] if item["mount"]["type"] == "bind"]
    tokens = raw_bind_tokens(raw_model)
    if len(resolved_binds) != len(tokens):
        refuse()
    for actual, (service, target, source_token, access) in zip(resolved_binds, tokens, strict=True):
        mount = actual["mount"]
        if actual["service"] != service or mount["target"] != target:
            refuse()
        if {key: value for key, value in mount.items() if key != "source"} != access:
            refuse()
        token_path = Path(source_token)
        original = token_path if token_path.is_absolute() else source_directory / token_path
        relocated = token_path if token_path.is_absolute() else destination_directory / token_path
        if canonical(original) != canonical(relocated) or mount["source"] != canonical(original):
            refuse()
    _write_baseline(
        baseline, storage, baseline_directory_fd,
        operation_budget=operation_budget,
    )


def verify(
    compose: Path, compose_root: Path, project_directory: Path, baseline: Path,
    *, directory_fds: tuple[int, ...] = (), baseline_directory_fd: int | None = None,
    environment: dict[str, str] | None = None,
    operation_budget: Any = None,
) -> None:
    expected = _read_baseline(
        baseline, baseline_directory_fd, operation_budget=operation_budget,
    )
    observed = storage_snapshot(render(
        compose, compose_root, project_directory,
        raw_paths=False, environment=environment, directory_fds=directory_fds,
        operation_budget=operation_budget,
    ))
    if observed != expected:
        refuse()


class Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        refuse()


def parser() -> argparse.ArgumentParser:
    result = Parser(add_help=False)
    subparsers = result.add_subparsers(dest="action", required=True, parser_class=Parser)
    first = subparsers.add_parser("preflight", add_help=False)
    first.add_argument("--compose", required=True, type=Path)
    first.add_argument("--source-project-directory", required=True, type=Path)
    first.add_argument("--destination-project-directory", required=True, type=Path)
    first.add_argument("--baseline", required=True, type=Path)
    second = subparsers.add_parser("verify", add_help=False)
    second.add_argument("--compose", required=True, type=Path)
    second.add_argument("--compose-root", type=Path)
    second.add_argument("--project-directory", required=True, type=Path)
    second.add_argument("--baseline", required=True, type=Path)
    return result


def main() -> int:
    try:
        arguments = parser().parse_args()
        if arguments.action == "preflight":
            preflight(arguments.compose, arguments.source_project_directory, arguments.destination_project_directory, arguments.baseline)
        else:
            compose_root = arguments.compose_root or arguments.project_directory
            verify(arguments.compose, compose_root, arguments.project_directory, arguments.baseline)
    except (GuardError, ValueError, TypeError, KeyError, OSError):
        print("compose bind guard refused", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
