#!/usr/bin/env python3
"""Isolated real Audiobookshelf v2.38.0 runtime qualification.

The application is started only with direct docker compose.  Arcane is observed
but never started.  All runtime names share one random ownership token, and
cleanup removes only identities retained at creation time.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import http.client
import http.server
import json
import math
import os
from pathlib import Path
import re
import secrets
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
from urllib.parse import quote

IMAGE = "ghcr.io/advplyr/audiobookshelf@sha256:9bea16b9d1808a117b8a0420182d63961a1792ca4bf07c75114e42106a17a495"  # v2.38.0
PREVIOUS_IMAGE = "ghcr.io/advplyr/audiobookshelf@sha256:b897c33f05972fb1bf484f7487bc878fa91ec8691335c1db6e2929c3a7658efa"  # v2.37.2
PLATFORM = "linux/amd64"
OWNER_LABEL = "wildstone.audiobookshelf.smoke"
PROJECT_SOURCE = Path(__file__).resolve().parents[1] / "bundled/projects/audiobookshelf/compose.yaml"
CREATE_ACTIONS = frozenset({"initial-create", "upgrade", "rerun", "recreate", "downgrade", "final-upgrade"})
MAX_OUTPUT = 1024 * 1024
MAX_BODY = 1024 * 1024
SAFE_ENV = {
    "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
    "HOME": "/nonexistent",
    "LANG": "C.UTF-8",
    "LC_ALL": "C.UTF-8",
}


class SmokeError(RuntimeError):
    pass


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: bytes
    stderr: bytes


DOCKER_ENDPOINT = None
_DOCKER_ENV_KEYS = frozenset({"DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH", "DOCKER_CONFIG"})


def _path_identity_nofollow(path: Path) -> PathIdentity:
    info = path.stat(follow_symlinks=False)
    return PathIdentity(info.st_dev, info.st_ino, stat.S_IFMT(info.st_mode))


class DockerEndpoint:
    def __init__(self, config: Path, socket_path: Path, socket_fd: int, socket_identity: PathIdentity):
        self.config = config
        self.socket_path = socket_path
        self.socket_fd = socket_fd
        self.socket_identity = socket_identity

    @classmethod
    def open(cls, root: Path, *, socket_path: Path = Path("/var/run/docker.sock")) -> "DockerEndpoint":
        if any(name in os.environ for name in _DOCKER_ENV_KEYS):
            raise SmokeError("Docker endpoint refused")
        config = root / "docker-config"
        descriptor = -1
        try:
            config.mkdir(mode=0o700)
            if stat.S_IMODE(config.stat(follow_symlinks=False).st_mode) != 0o700:
                raise OSError
            config_file = config / "config.json"
            file_fd = os.open(config_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
            try:
                if os.write(file_fd, b"{}\n") != 3:
                    raise OSError
                os.fsync(file_fd)
            finally:
                os.close(file_fd)
            descriptor = os.open(socket_path, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC)
            identity = _path_identity_nofollow(socket_path)
            if identity.file_type != stat.S_IFSOCK or _fd_identity(descriptor) != identity:
                raise OSError
            endpoint = cls(config, socket_path, descriptor, identity)
            endpoint.validate()
            endpoint.ping()
            endpoint.validate()
            return endpoint
        except (OSError, SmokeError):
            if descriptor >= 0:
                os.close(descriptor)
            raise SmokeError("Docker endpoint refused") from None

    def environment(self) -> dict[str, str]:
        return {**SAFE_ENV, "DOCKER_CONFIG": str(self.config)}

    def command(self, argv: tuple[str, ...] | list[str]) -> tuple[str, ...]:
        return ("docker", "--config", str(self.config), "--host", f"unix:///proc/self/fd/{self.socket_fd}", *tuple(argv[1:]))

    def validate(self) -> None:
        try:
            if self.socket_fd < 0 or _fd_identity(self.socket_fd) != self.socket_identity:
                raise OSError
            if _path_identity_nofollow(self.socket_path) != self.socket_identity:
                raise OSError
        except OSError:
            raise SmokeError("Docker endpoint changed") from None

    def ping(self) -> None:
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        client.settimeout(5)
        try:
            client.connect(f"/proc/self/fd/{self.socket_fd}")
            client.sendall(b"GET /_ping HTTP/1.0\r\nHost: docker\r\n\r\n")
            response = bytearray()
            while len(response) <= 4096:
                chunk = client.recv(4096 - len(response))
                if not chunk:
                    break
                response.extend(chunk)
            if b" 200 OK\r\n" not in response[:128] or not response.endswith(b"OK"):
                raise OSError
        except OSError:
            raise SmokeError("Docker endpoint refused") from None
        finally:
            client.close()

    def close(self) -> None:
        if self.socket_fd >= 0:
            os.close(self.socket_fd)
            self.socket_fd = -1


class Isolation:
    __slots__ = ("token", "project", "network", "container", "helper", "mount_helper")

    def __init__(self, token: str):
        if not re.fullmatch(r"wildstone-abs-smoke-[0-9a-f]{16}", token):
            raise SmokeError("qualification request refused")
        self.token = token
        self.project = token
        self.network = token + "-routing"
        self.container = token + "-audiobookshelf"
        self.helper = token + "-state-prep"
        self.mount_helper = token + "-mount-helper"

    @property
    def owner_label(self) -> str:
        return OWNER_LABEL + "=" + self.token

    @classmethod
    def create(cls) -> "Isolation":
        return cls("wildstone-abs-smoke-" + secrets.token_hex(8))


def _group_exists(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _retire(process: subprocess.Popen[bytes]) -> None:
    if _group_exists(process.pid):
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        deadline = time.monotonic() + 0.2
        while _group_exists(process.pid) and time.monotonic() < deadline:
            time.sleep(0.01)
        if _group_exists(process.pid):
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    try:
        process.wait(timeout=2)
    except subprocess.TimeoutExpired as exc:
        raise SmokeError("bounded subprocess cleanup failed") from exc


def run(argv: tuple[str, ...] | list[str], *, timeout: float = 120, allowed: tuple[int, ...] = (0,)) -> CommandResult:
    if type(argv) not in (tuple, list) or not argv or any(type(value) is not str or "\0" in value for value in argv):
        raise SmokeError("subprocess request refused")
    if type(timeout) not in (int, float) or timeout <= 0:
        raise SmokeError("subprocess request refused")
    docker_endpoint = None
    command = tuple(argv)
    environment = SAFE_ENV
    if argv[0] == "docker":
        docker_endpoint = DOCKER_ENDPOINT
        if not isinstance(docker_endpoint, DockerEndpoint) and not hasattr(docker_endpoint, "command"):
            raise SmokeError("Docker endpoint refused")
        docker_endpoint.validate()
        command = docker_endpoint.command(argv)
        environment = docker_endpoint.environment()
    process = subprocess.Popen(
        list(command), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env=environment, close_fds=True, pass_fds=(() if docker_endpoint is None else (docker_endpoint.socket_fd,)),
        start_new_session=True, bufsize=0,
    )
    selector = selectors.DefaultSelector()
    output = {"stdout": bytearray(), "stderr": bytearray()}
    deadline = time.monotonic() + timeout
    failure: str | None = None
    try:
        assert process.stdout is not None and process.stderr is not None
        for stream, name in ((process.stdout, "stdout"), (process.stderr, "stderr")):
            os.set_blocking(stream.fileno(), False)
            selector.register(stream, selectors.EVENT_READ, name)
        while selector.get_map() or process.poll() is None:
            if time.monotonic() >= deadline:
                failure = "bounded subprocess timed out"
                break
            for key, _mask in selector.select(0.05):
                try:
                    chunk = os.read(key.fd, 65536)
                except BlockingIOError:
                    continue
                if not chunk:
                    selector.unregister(key.fileobj)
                    key.fileobj.close()
                    continue
                if sum(map(len, output.values())) + len(chunk) > MAX_OUTPUT:
                    failure = "bounded subprocess output exceeded"
                    break
                output[key.data].extend(chunk)
            if failure:
                break
        if failure is None and process.poll() is None:
            process.wait(timeout=max(0.01, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        failure = "bounded subprocess timed out"
    finally:
        selector.close()
        for stream in (process.stdout, process.stderr):
            if stream is not None and not stream.closed:
                stream.close()
        _retire(process)
        if docker_endpoint is not None:
            docker_endpoint.validate()
    if failure:
        raise SmokeError(failure)
    result = CommandResult(process.returncode, bytes(output["stdout"]), bytes(output["stderr"]))
    if result.returncode not in allowed:
        if tuple(argv[:2]) == ("docker", "compose"):
            category = "docker-compose"
        elif argv[0] == "docker" and len(argv) > 1 and argv[1] in {"exec", "image", "inspect", "network", "port", "ps", "stats", "volume"}:
            category = "docker-" + argv[1]
        elif Path(argv[0]).name == "ffmpeg":
            category = "fixture-generator"
        elif argv[0] == "findmnt":
            category = "mount-observation"
        else:
            category = "subprocess"
        raise SmokeError(f"bounded {category} failed [REDACTED]")
    return result


@dataclass(frozen=True)
class MediaPolicy:
    path: Path
    expected_source: str
    expected_filesystem: str
    read_only: bool = True
    expected_host_access: str = "rw"
    expected_uid: int | None = None
    expected_gid: int | None = None


@dataclass(frozen=True)
class MountObservation:
    target: str
    source: str
    filesystem: str
    options: tuple[str, ...]
    mount_id: int

    @property
    def host_access(self) -> str:
        return "ro" if "ro" in self.options else "rw"


@dataclass(frozen=True)
class PathIdentity:
    device: int
    inode: int
    file_type: int


def _strict_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    value: dict[str, object] = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate key")
        value[key] = item
    return value


_FINDMNT_ESCAPE = re.compile(r"\\(040|011|012|134)")


def _decode_findmnt(value: str) -> str:
    decoded = _FINDMNT_ESCAPE.sub(lambda match: {"040": " ", "011": "\t", "012": "\n", "134": "\\"}[match.group(1)], value)
    if "\\" in decoded or "\0" in decoded or any(ord(character) < 32 for character in decoded):
        raise ValueError("unsafe findmnt value")
    return decoded


def observe_mount(policy: MediaPolicy) -> MountObservation:
    result = run(("findmnt", "--json", "--target", str(policy.path), "--output", "SOURCE,FSTYPE,OPTIONS,TARGET,ID"), timeout=10)
    try:
        document = json.loads(result.stdout, object_pairs_hook=_strict_object)
        if type(document) is not dict or set(document) != {"filesystems"}:
            raise ValueError
        rows = document["filesystems"]
        if type(rows) is not list or len(rows) != 1 or type(rows[0]) is not dict:
            raise ValueError
        row = rows[0]
        if set(row) != {"source", "fstype", "options", "target", "id"}:
            raise ValueError
        if any(type(row[key]) is not str or not row[key] for key in ("source", "fstype", "options", "target")):
            raise ValueError
        if type(row["id"]) is not int or row["id"] <= 0:
            raise ValueError
        target = _decode_findmnt(row["target"])
        source = _decode_findmnt(row["source"])
        filesystem = row["fstype"]
        options = tuple(row["options"].split(","))
        if (
            target != str(policy.path)
            or source != policy.expected_source
            or filesystem != policy.expected_filesystem
            or not options
            or len(options) != len(set(options))
            or any(not option or option != option.strip() or any(character.isspace() for character in option) for option in options)
            or (("ro" in options) + ("rw" in options)) != 1
            or ("ro" if "ro" in options else "rw") != policy.expected_host_access
        ):
            raise ValueError
    except (KeyError, IndexError, TypeError, ValueError, json.JSONDecodeError, UnicodeDecodeError):
        raise SmokeError("media preflight refused") from None
    return MountObservation(target, source, filesystem, options, row["id"])


def _fd_identity(fd: int) -> PathIdentity:
    info = os.fstat(fd)
    return PathIdentity(info.st_dev, info.st_ino, stat.S_IFMT(info.st_mode))


def _open_ancestry(path: Path) -> tuple[tuple[int, ...], tuple[PathIdentity, ...]]:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    if hasattr(os, "O_PATH"):
        flags |= os.O_PATH
    descriptors: list[int] = []
    try:
        current = os.open("/", flags)
        descriptors.append(current)
        for component in path.parts[1:]:
            if component in ("", ".", ".."):
                raise OSError("unsafe path component")
            current = os.open(component, flags, dir_fd=current)
            descriptors.append(current)
        identities = tuple(_fd_identity(fd) for fd in descriptors)
        if any(identity.file_type != stat.S_IFDIR for identity in identities):
            raise OSError("non-directory path")
        return tuple(descriptors), identities
    except BaseException:
        for descriptor in reversed(descriptors):
            os.close(descriptor)
        raise


class MediaGuard:
    def __init__(self, policy: MediaPolicy, descriptors: tuple[int, ...], identities: tuple[PathIdentity, ...], mount: MountObservation):
        self.policy = policy
        self.descriptors = descriptors
        self.identities = identities
        self.mount = mount
        self.closed = False

    @classmethod
    def open(cls, policy: MediaPolicy) -> "MediaGuard":
        if (
            type(policy) is not MediaPolicy
            or type(policy.path) is not type(Path())
            or not policy.path.is_absolute()
            or type(policy.expected_source) is not str
            or not policy.expected_source
            or type(policy.expected_filesystem) is not str
            or not policy.expected_filesystem
            or type(policy.read_only) is not bool
            or policy.expected_host_access not in {"ro", "rw"}
            or (policy.expected_uid is not None and (type(policy.expected_uid) is not int or policy.expected_uid < 0))
            or (policy.expected_gid is not None and (type(policy.expected_gid) is not int or policy.expected_gid < 0))
            or ((policy.expected_uid is None) != (policy.expected_gid is None))
            or (policy.read_only is False and policy.expected_host_access != "rw")
            or policy.path.as_posix() != os.path.realpath(policy.path)
        ):
            raise SmokeError("media preflight refused")
        descriptors: tuple[int, ...] = ()
        try:
            descriptors, identities = _open_ancestry(policy.path)
            leaf = os.fstat(descriptors[-1])
            if policy.expected_uid is not None and (
                leaf.st_uid != policy.expected_uid
                or leaf.st_gid != policy.expected_gid
                or stat.S_IMODE(leaf.st_mode) & stat.S_IWOTH
            ):
                raise SmokeError("media preflight refused")
            mount = observe_mount(policy)
            guard = cls(policy, descriptors, identities, mount)
            guard.validate(initial=True)
            return guard
        except (OSError, SmokeError):
            for descriptor in reversed(descriptors):
                os.close(descriptor)
            raise SmokeError("media preflight refused") from None

    def validate(self, *, initial: bool = False) -> None:
        fresh: tuple[int, ...] = ()
        try:
            if self.closed or tuple(_fd_identity(fd) for fd in self.descriptors) != self.identities:
                raise SmokeError("media transaction changed")
            leaf = os.fstat(self.descriptors[-1])
            if self.policy.expected_uid is not None and (
                leaf.st_uid != self.policy.expected_uid
                or leaf.st_gid != self.policy.expected_gid
                or stat.S_IMODE(leaf.st_mode) & stat.S_IWOTH
            ):
                raise SmokeError("media transaction changed")
            fresh, identities = _open_ancestry(self.policy.path)
            if identities != self.identities or observe_mount(self.policy) != self.mount:
                raise SmokeError("media transaction changed")
        except (OSError, SmokeError):
            if initial:
                raise SmokeError("media preflight refused") from None
            raise SmokeError("media transaction changed") from None
        finally:
            for descriptor in reversed(fresh):
                os.close(descriptor)

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        for descriptor in reversed(self.descriptors):
            os.close(descriptor)


class CreateBoundary:
    def __init__(self, guards: tuple[MediaGuard, ...], hook=None):
        if not guards:
            raise SmokeError("media preflight refused")
        self.guards = guards
        self.hook = hook

    def check(self, action: str, phase: str) -> None:
        if phase not in {"before", "after", "before-start", "after-start"} or action not in CREATE_ACTIONS:
            raise SmokeError("media transaction changed")
        if self.hook is not None:
            self.hook(action, phase)
        for guard in self.guards:
            guard.validate()


def preflight_media(policy: MediaPolicy) -> MountObservation:
    guard: MediaGuard | None = None
    try:
        guard = MediaGuard.open(policy)
        return guard.mount
    finally:
        if guard is not None:
            guard.close()


def owned_resources(isolation: Isolation, kind: str) -> tuple[tuple[str, str], ...]:
    if kind == "container":
        result = run(("docker", "ps", "-aq", "--filter", "label=" + isolation.owner_label), timeout=15)
        ids = result.stdout.decode("ascii", "strict").split()
        rows = []
        for identity in ids:
            name = run(("docker", "inspect", "--format", "{{.Name}}", identity), timeout=15).stdout.decode().strip().lstrip("/")
            rows.append((name, identity))
        return tuple(rows)
    if kind == "network":
        result = run(("docker", "network", "ls", "-q", "--filter", "label=" + isolation.owner_label), timeout=15)
        ids = result.stdout.decode("ascii", "strict").split()
        return tuple((run(("docker", "network", "inspect", "--format", "{{.Name}}", value), timeout=15).stdout.decode().strip(), value) for value in ids)
    if kind == "volume":
        result = run(("docker", "volume", "ls", "-q", "--filter", "label=" + isolation.owner_label), timeout=15)
        names = result.stdout.decode("utf-8", "strict").split()
        return tuple((name, name) for name in names)
    raise SmokeError("resource inventory refused")


def assert_no_owned_resources(isolation: Isolation) -> None:
    if any(owned_resources(isolation, kind) for kind in ("container", "network", "volume")):
        raise SmokeError("preflight resource proof refused")


def assert_arcane_absent() -> None:
    result = run(("docker", "ps", "--format", "{{.Names}} {{.Image}}"), timeout=15)
    if any("arcane" in row.lower() for row in result.stdout.decode("utf-8", "strict").splitlines()):
        raise SmokeError("Arcane must be unavailable during qualification")


def resource_identity(kind: str, name: str) -> tuple[str, str] | None:
    command = ("docker", "inspect", name) if kind == "container" else ("docker", kind, "inspect", name)
    result = run(command, timeout=15, allowed=(0, 1))
    if result.returncode:
        return None
    record = json.loads(result.stdout)[0]
    identity = record.get("Id", name)
    labels = record.get("Config", {}).get("Labels", {}) if kind == "container" else record.get("Labels", {})
    return identity, labels.get(OWNER_LABEL, "")


def remove_resource(kind: str, identity: str) -> None:
    command = ("docker", "rm", "-f", identity) if kind == "container" else ("docker", kind, "rm", identity)
    run(command, timeout=60, allowed=(0, 1))


class Cleanup:
    def __init__(self, isolation: Isolation):
        self.isolation = isolation
        self.retained: list[tuple[str, str, str]] = []

    def remember(self, kind: str, name: str, identity: str) -> None:
        self.retained.append((kind, name, identity))

    def close(self) -> None:
        ambiguous = False
        for kind, name, identity in reversed(self.retained):
            current = resource_identity(kind, name)
            if current is None:
                continue
            if current != (identity, self.isolation.token):
                ambiguous = True
                continue
            remove_resource(kind, identity)
        for kind in ("container", "network", "volume"):
            if owned_resources(self.isolation, kind):
                ambiguous = True
        if ambiguous:
            raise SmokeError("qualification cleanup refused")


def http_request(port: int, method: str, path: str, *, token: str | None = None, payload: object | None = None, allowed: tuple[int, ...] = (200,)) -> tuple[int, bytes]:
    if not path.startswith("/") or "//" in path or len(path) > 1024:
        raise SmokeError("HTTP request refused")
    body = None if payload is None else json.dumps(payload, separators=(",", ":")).encode("utf-8")
    if body is not None and len(body) > MAX_BODY:
        raise SmokeError("HTTP request refused")
    headers = {"Host": "audiobookshelf.smoke.invalid", "Connection": "close"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = "Bearer " + token
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    try:
        connection.request(method, path, body=body, headers=headers)
        response = connection.getresponse()
        data = response.read(MAX_BODY + 1)
    except (OSError, http.client.HTTPException):
        raise SmokeError("loopback HTTP request failed [REDACTED]") from None
    finally:
        connection.close()
    if len(data) > MAX_BODY or response.status not in allowed:
        category = next((name for prefix, name in (
            ("/healthcheck", "health"), ("/status", "status"), ("/init", "init"),
            ("/login", "login"), ("/api/libraries", "libraries"), ("/api/items", "items"),
            ("/api/me/progress", "progress"), ("/api/podcasts", "podcasts"),
            ("/api/backups", "backup"),
        ) if path.startswith(prefix)), "unknown")
        raise SmokeError(f"loopback HTTP response refused at {category} status {response.status} [REDACTED]")
    return response.status, data


def multipart_request(
    port: int, path: str, token: str, *, fields: tuple[tuple[str, str], ...],
    file_field: str, filename: str, file_path: Path, allowed: tuple[int, ...] = (200,),
) -> tuple[int, bytes]:
    if (
        type(port) is not int or not 1 <= port <= 65535
        or type(path) is not str or not path.startswith("/") or "//" in path or len(path) > 1024
        or type(token) is not str or not token
        or type(fields) is not tuple
        or type(file_field) is not str or re.fullmatch(r"[0-9]{1,3}", file_field) is None
        or type(filename) is not str or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", filename) is None
        or type(file_path) is not type(Path())
    ):
        raise SmokeError("multipart request refused")
    parts: list[bytes] = []
    boundary = "wildstone-" + secrets.token_hex(16)
    for field in fields:
        if (
            type(field) is not tuple or len(field) != 2
            or type(field[0]) is not str or re.fullmatch(r"[a-z][a-zA-Z0-9]{0,31}", field[0]) is None
            or type(field[1]) is not str or len(field[1].encode("utf-8")) > 4096
            or any(ord(character) < 32 for character in field[1])
        ):
            raise SmokeError("multipart request refused")
        parts.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{field[0]}\"\r\n\r\n{field[1]}\r\n".encode("utf-8")
        )
    descriptor = -1
    try:
        descriptor = os.open(file_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size <= 0 or info.st_size > MAX_BODY // 2:
            raise SmokeError("multipart request refused")
        data = os.read(descriptor, info.st_size + 1)
        if len(data) != info.st_size:
            raise SmokeError("multipart request refused")
    except OSError:
        raise SmokeError("multipart request refused") from None
    finally:
        if descriptor >= 0:
            os.close(descriptor)
    parts.append(
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"{file_field}\"; filename=\"{filename}\"\r\nContent-Type: audio/mpeg\r\n\r\n".encode("ascii")
        + data + b"\r\n" + f"--{boundary}--\r\n".encode("ascii")
    )
    body = b"".join(parts)
    if len(body) > MAX_BODY:
        raise SmokeError("multipart request refused")
    headers = {
        "Host": "audiobookshelf.smoke.invalid", "Connection": "close",
        "Authorization": "Bearer " + token,
        "Content-Type": "multipart/form-data; boundary=" + boundary,
    }
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    try:
        connection.request("POST", path, body=body, headers=headers)
        response = connection.getresponse()
        response_body = response.read(MAX_BODY + 1)
    except (OSError, http.client.HTTPException):
        raise SmokeError("loopback multipart request failed [REDACTED]") from None
    finally:
        connection.close()
    if len(response_body) > MAX_BODY or response.status not in allowed:
        raise SmokeError(f"loopback multipart response refused status {response.status} [REDACTED]")
    return response.status, response_body


def json_request(*args, **kwargs) -> dict:
    _status, body = http_request(*args, **kwargs)
    try:
        value = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        path = str(args[2]) if len(args) > 2 else str(kwargs.get("path", ""))
        category = next((name for prefix, name in (
            ("/status", "status"), ("/login", "login"), ("/api/libraries", "libraries"),
            ("/api/items", "playback"), ("/api/me/progress", "progress"),
            ("/api/backups", "backup"),
        ) if path.startswith(prefix)), "unknown")
        raise SmokeError(f"loopback JSON response refused at {category}") from None
    if not isinstance(value, dict):
        raise SmokeError("loopback JSON response refused")
    return value


def compose_command(root: Path, isolation: Isolation, *arguments: str) -> tuple[str, ...]:
    return ("docker", "compose", "-p", isolation.project, "--env-file", str(root / "runtime.env"), "-f", str(PROJECT_SOURCE), "-f", str(root / "override.yaml"), *arguments)


def write_runtime_files(
    root: Path, isolation: Isolation, image: str, media_guards: tuple[MediaGuard, ...], fixture_gateway: str,
) -> None:
    if len(media_guards) != 4:
        raise SmokeError("exact mount proof failed")
    audiobook_guard, podcast_guard, audiobook_archive_guard, podcast_archive_guard = media_guards
    (root / "runtime.env").write_text(
        f"CONFIG_PATH={root / 'config'}\nMETADATA_PATH={root / 'metadata'}\n"
        f"AUDIOBOOKS_PATH={audiobook_guard.policy.path}\nPODCASTS_PATH={podcast_guard.policy.path}\n"
        f"AUDIOBOOK_ARCHIVE_PATH={audiobook_archive_guard.policy.path}\n"
        f"PODCAST_ARCHIVE_PATH={podcast_archive_guard.policy.path}\n",
        encoding="utf-8",
    )
    (root / "override.yaml").write_text(
        "services:\n  audiobookshelf:\n"
        f"    image: {image}\n    container_name: {isolation.container}\n"
        f"    environment:\n      SSRF_REQUEST_FILTER_WHITELIST: {fixture_gateway}\n"
        f"    labels:\n      {OWNER_LABEL}: {isolation.token}\n"
        "    ports:\n      - target: 80\n        published: \"0\"\n        host_ip: 127.0.0.1\n        protocol: tcp\n"
        f"networks:\n  wildstone-routing:\n    name: {isolation.network}\n",
        encoding="utf-8",
    )


def published_port(container: str) -> int:
    value = run(("docker", "port", container, "80/tcp"), timeout=15).stdout.decode().strip()
    if not re.fullmatch(r"127\.0\.0\.1:[0-9]{1,5}", value):
        raise SmokeError("published port refused")
    return int(value.rsplit(":", 1)[1])


def wait_ready(container: str, port: int, expected_version: str) -> dict:
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        inspect = json.loads(run(("docker", "inspect", container), timeout=15).stdout)[0]
        if not inspect["State"]["Running"]:
            raise SmokeError("application exited before readiness")
        try:
            http_request(port, "GET", "/healthcheck")
            status = json_request(port, "GET", "/status")
            if status.get("isInit") in (True, False) and status.get("serverVersion") == expected_version.removeprefix("v"):
                return {"status": status, "inspect": inspect, "declared_version": expected_version}
        except SmokeError:
            pass
        time.sleep(1)
    raise SmokeError("application readiness timed out")


def inspect_runtime(container: str, expected_image: str) -> None:
    # Source Compose candidates asserted here: cap_drop ALL and pids_limit 512.
    record = json.loads(run(("docker", "inspect", container), timeout=15).stdout)[0]
    image_record = json.loads(run(("docker", "image", "inspect", record["Image"]), timeout=15).stdout)[0]
    host = record["HostConfig"]
    mounts = record["Mounts"]
    if record["Config"]["Image"] != expected_image or image_record["Os"] != "linux" or image_record["Architecture"] != "amd64":
        raise SmokeError("pinned image runtime proof failed")
    environment = record["Config"].get("Env", [])
    whitelist = [entry for entry in environment if entry.startswith("SSRF_REQUEST_FILTER_WHITELIST=")]
    if len(whitelist) != 1 or not re.fullmatch(r"SSRF_REQUEST_FILTER_WHITELIST=(?:[0-9]{1,3}\.){3}[0-9]{1,3}", whitelist[0]) or any(
        entry.startswith("DISABLE_SSRF_REQUEST_FILTER=") for entry in environment
    ):
        raise SmokeError("podcast SSRF boundary proof failed")
    if host.get("Privileged") or host.get("Devices") or host.get("CapAdd") or host.get("ReadonlyRootfs") is not True:
        raise SmokeError("container hardening proof failed")
    if host.get("CapDrop") != ["ALL"] or "no-new-privileges:true" not in host.get("SecurityOpt", []):
        raise SmokeError("container hardening proof failed")
    if host.get("PidsLimit") != 512 or host.get("Memory") != 1024 ** 3 or host.get("NanoCpus") != 10 ** 9:
        raise SmokeError("resource limit proof failed")
    if set(host.get("PortBindings", {})) != {"80/tcp"} or host["PortBindings"]["80/tcp"][0]["HostIp"] != "127.0.0.1":
        raise SmokeError("host port proof failed")
    expected_targets = {
        "/config": False, "/metadata": False, "/audiobooks": False, "/podcasts": False,
        "/archives/audiobooks": True, "/archives/podcasts": True,
    }
    if {item["Destination"]: not item["RW"] for item in mounts} != expected_targets:
        raise SmokeError("exact mount proof failed")
    run(("docker", "exec", container, "sh", "-c", "test -w /config && test -w /metadata && touch /audiobooks/.qualified-write && rm /audiobooks/.qualified-write && touch /podcasts/.qualified-write && rm /podcasts/.qualified-write && ! touch /archives/audiobooks/refuse && ! rm /archives/audiobooks/archive-sentinel && ! touch /archives/podcasts/refuse && ! rm /archives/podcasts/archive-sentinel && ! touch /root-refuse && touch /tmp/qualified"), timeout=20)


def measure_memory_peak(container: str) -> int:
    command = (
        "if test -r /sys/fs/cgroup/memory.peak; then cat /sys/fs/cgroup/memory.peak; "
        "elif test -r /sys/fs/cgroup/memory/memory.max_usage_in_bytes; then "
        "cat /sys/fs/cgroup/memory/memory.max_usage_in_bytes; else exit 1; fi"
    )
    raw = run(("docker", "exec", container, "sh", "-c", command), timeout=15).stdout.decode("ascii", "strict").strip()
    if not re.fullmatch(r"[1-9][0-9]{0,19}", raw):
        raise SmokeError("memory peak measurement refused")
    return int(raw)


def login(port: int, username: str, password: str) -> tuple[str, dict]:
    document = json_request(port, "POST", "/login", payload={"username": username, "password": password})
    user = document.get("user")
    if not isinstance(user, dict) or not isinstance(user.get("token"), str):
        raise SmokeError("supported login failed [REDACTED]")
    return user["token"], document


def validate_progress(value: object) -> float:
    if type(value) not in (int, float):
        raise SmokeError("persisted progress read-back refused")
    numeric = float(value)
    if not math.isfinite(numeric) or not 0.0 <= numeric <= 1.0 or not math.isclose(numeric, 0.5, rel_tol=0.0, abs_tol=0.02):
        raise SmokeError("persisted progress read-back refused")
    return numeric


def observe_user_evidence(port: int, token: str) -> dict[str, object]:
    status, body = http_request(port, "GET", "/api/users", token=token, allowed=(200, 404))
    if status == 404:
        return {"authentication_verified": True}
    try:
        document = json.loads(body, object_pairs_hook=_strict_object)
        if type(document) is not dict or set(document) != {"users"}:
            raise ValueError
        users = document["users"]
        if type(users) is not list or len(users) != 2 or any(type(user) is not dict or type(user.get("id")) is not str or not user["id"] for user in users):
            raise ValueError
    except (KeyError, TypeError, ValueError, json.JSONDecodeError, UnicodeDecodeError):
        raise SmokeError("supported user inventory refused") from None
    return {"users": len(users), "authentication_verified": True}


def wait_for_item(port: int, token: str, library_id: str) -> dict:
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        document = json_request(port, "GET", f"/api/libraries/{quote(library_id)}/items?limit=10", token=token)
        items = document.get("results") or document.get("libraryItems")
        if isinstance(items, list) and len(items) == 1 and isinstance(items[0], dict):
            return items[0]
        time.sleep(1)
    raise SmokeError("library scan did not discover exact fixture")


def _verify_uploaded_fixture(
    root: Path, audiobook_root: Path, item: dict, *, container: str | None = None,
) -> tuple[Path, str]:
    item_path = item.get("path")
    if type(item_path) is not str or not item_path.startswith("/audiobooks/") or ".." in Path(item_path).parts:
        raise SmokeError("uploaded fixture path envelope refused")
    relative = Path(item_path).relative_to("/audiobooks")
    if relative.parts != ("Wildstone Fixture", "Qualification Book"):
        raise SmokeError("uploaded fixture path components refused")
    directory = audiobook_root / relative
    source = root / "fixture.mp3"
    source_bytes = source.read_bytes()
    source_hash = hashlib.sha256(source_bytes).hexdigest()
    if container is not None:
        script = """
const fs=require('fs'),path=require('path'),crypto=require('crypto');
const dir=process.argv[1], expectedSize=Number(process.argv[2]);
const names=fs.readdirSync(dir); let regular=0,owned=0,sized=0,matches=0;
for(const name of names){
  const target=path.join(dir,name); let fd;
  try { fd=fs.openSync(target,fs.constants.O_RDONLY|fs.constants.O_NOFOLLOW); }
  catch(e) { continue; }
  try {
    const s=fs.fstatSync(fd); if(!s.isFile()||s.nlink!==1) continue; regular++;
    if(s.uid!==1000||s.gid!==1000||(s.mode&2)!==0) continue; owned++;
    if(s.size!==expectedSize) continue; sized++;
    const data=Buffer.alloc(expectedSize); let offset=0,n;
    while(offset<expectedSize&&(n=fs.readSync(fd,data,offset,expectedSize-offset,offset))>0) offset+=n;
    if(offset===expectedSize&&crypto.createHash('sha256').update(data).digest('hex')===process.argv[3]) matches++;
  } finally { fs.closeSync(fd); }
}
process.stdout.write(JSON.stringify({entries:names.length,regular,owned,sized,matches}));
"""
        result = run((
            "docker", "exec", container, "node", "-e", script,
            f"/audiobooks/{relative.as_posix()}", str(len(source_bytes)), source_hash,
        ), timeout=30)
        try:
            observed = json.loads(result.stdout)
            counts = tuple(observed[key] for key in ("entries", "regular", "owned", "sized", "matches"))
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            raise SmokeError("uploaded fixture container inspection refused") from None
        entries, regular, owned, sized, matches = counts
        if any(type(value) is not int or value < 0 for value in counts):
            raise SmokeError("uploaded fixture container inspection refused")
        if not 1 <= entries <= 16 or regular != entries or owned != entries or matches != 1:
            raise SmokeError(
                "uploaded fixture identity refused: "
                f"entries={entries} regular={regular} owned={owned} sized={sized} matches={matches}"
            )
        return Path(relative.name), source_hash
    try:
        directory_info = directory.stat(follow_symlinks=False)
        entries = list(directory.iterdir())
    except OSError:
        raise SmokeError("uploaded fixture path directory unavailable") from None
    if not stat.S_ISDIR(directory_info.st_mode) or not 1 <= len(entries) <= 16:
        raise SmokeError(f"uploaded fixture path entry count refused: {len(entries)}")
    matches = []
    regular = owned = sized = 0
    try:
        for candidate in entries:
            candidate_info = candidate.stat(follow_symlinks=False)
            if not stat.S_ISREG(candidate_info.st_mode) or candidate_info.st_nlink != 1:
                continue
            regular += 1
            if (
                (candidate_info.st_uid, candidate_info.st_gid) != (1000, 1000)
                or stat.S_IMODE(candidate_info.st_mode) & 0o002
            ):
                continue
            owned += 1
            if candidate_info.st_size == len(source_bytes):
                sized += 1
                candidate_hash = hashlib.sha256(candidate.read_bytes()).hexdigest()
                if candidate_hash == source_hash:
                    matches.append((candidate, candidate_info, candidate_hash))
    except OSError:
        raise SmokeError("uploaded fixture path entry changed") from None
    if regular != len(entries) or owned != len(entries) or len(matches) != 1:
        raise SmokeError(
            "uploaded fixture identity refused: "
            f"entries={len(entries)} regular={regular} owned={owned} sized={sized} matches={len(matches)}"
        )
    uploaded, info, uploaded_hash = matches[0]
    if (
        not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
        or (info.st_uid, info.st_gid) != (1000, 1000)
        or stat.S_IMODE(info.st_mode) & 0o002
        or uploaded_hash != source_hash
    ):
        raise SmokeError("uploaded fixture integrity refused")
    return uploaded, uploaded_hash


def seed_and_verify(
    port: int, username: str, password: str, *, create: bool, library_folder: str,
    root: Path, audiobook_root: Path, container: str | None = None,
    uploader_username: str | None = None, uploader_password: str | None = None,
) -> tuple[str, str, float, dict]:
    status = json_request(port, "GET", "/status")
    if create:
        if status.get("isInit") is not False:
            raise SmokeError("fresh server initialization state refused")
        http_request(port, "POST", "/init", payload={"newRoot": {"username": username, "password": password}})
    token, login_document = login(port, username, password)
    server_version = login_document.get("serverSettings", {}).get("version")
    libraries = json_request(port, "GET", "/api/libraries", token=token).get("libraries")
    if create:
        if libraries != []:
            raise SmokeError("fresh library inventory refused")
        library = json_request(port, "POST", "/api/libraries", token=token, payload={
            "name": "Qualification Audiobooks", "folders": [{"fullPath": library_folder}],
            "icon": "audiobookshelf", "mediaType": "book", "provider": "audible",
            "settings": {"disableWatcher": True, "autoScanCronExpression": None},
        })
        folders = library.get("folders")
        if type(folders) is not list or len(folders) != 1 or type(folders[0].get("id")) is not str:
            raise SmokeError("supported upload folder refused")
        if not uploader_username or not uploader_password:
            raise SmokeError("supported uploader credentials refused")
        uploader = json_request(port, "POST", "/api/users", token=token, payload={
            "username": uploader_username, "password": uploader_password, "type": "user",
            "isActive": True, "isLocked": False,
            "permissions": {
                "download": True, "update": False, "delete": False, "upload": True,
                "accessAllLibraries": True, "accessAllTags": True, "accessExplicitContent": True,
            },
            "librariesAccessible": [], "itemTagsAccessible": [],
        })
        uploader_record = uploader.get("user") if type(uploader.get("user")) is dict else uploader
        permissions = uploader_record.get("permissions")
        if type(permissions) is not dict or permissions.get("upload") is not True or permissions.get("delete") is not False:
            raise SmokeError("supported uploader permissions refused")
        uploader_token = uploader_record.get("token")
        if (
            type(uploader_token) is not str or not 20 <= len(uploader_token) <= 4096 or any(ord(character) < 33 for character in uploader_token)
            or uploader_record.get("username") != uploader_username or uploader_record.get("type") != "user"
            or uploader_record.get("isActive") is not True
        ):
            raise SmokeError("supported uploader token refused")
        multipart_request(
            port, "/api/upload", uploader_token,
            fields=(("title", "Qualification Book"), ("author", "Wildstone Fixture"),
                    ("library", library["id"]), ("folder", folders[0]["id"])),
            file_field="0", filename="fixture.mp3", file_path=root / "fixture.mp3",
        )
        http_request(port, "POST", f"/api/libraries/{quote(library['id'])}/scan", token=token)
    else:
        if not isinstance(libraries, list) or len(libraries) != 2:
            raise SmokeError("persisted library inventory refused")
        books = [candidate for candidate in libraries if isinstance(candidate, dict) and candidate.get("mediaType") == "book"]
        if len(books) != 1:
            raise SmokeError("persisted library inventory refused")
        library = books[0]
    item = wait_for_item(port, token, library["id"])
    item_id = item["id"]
    uploaded_path, uploaded_hash = _verify_uploaded_fixture(
        root, audiobook_root, item, container=container,
    )
    if create:
        http_request(port, "DELETE", f"/api/items/{quote(item_id)}", token=uploader_token, allowed=(403,))
        preserved_path, preserved_hash = _verify_uploaded_fixture(
            root, audiobook_root, item, container=container,
        )
        if preserved_path != uploaded_path or preserved_hash != uploaded_hash:
            raise SmokeError("delete permission file boundary refused")
    duration = float(item.get("media", {}).get("duration") or item.get("duration") or 2.0)
    if create:
        playback = json_request(port, "POST", f"/api/items/{quote(item_id)}/play", token=token, payload={
            "deviceInfo": {"clientName": "Wildstone qualification", "clientVersion": "1"},
            "supportedMimeTypes": ["audio/mpeg", "audio/mp4"],
        })
        tracks = playback.get("audioTracks")
        if not isinstance(tracks, list) or not tracks or not isinstance(tracks[0].get("contentUrl"), str):
            raise SmokeError("supported playback session refused")
        http_request(port, "GET", tracks[0]["contentUrl"], token=token, allowed=(200, 206))
        http_request(port, "PATCH", f"/api/me/progress/{quote(item_id)}", token=token, payload={
            "duration": duration, "progress": 0.5, "currentTime": duration / 2, "isFinished": False,
        })
    progress = json_request(port, "GET", f"/api/me/progress/{quote(item_id)}", token=token)
    if progress.get("libraryItemId") != item_id:
        raise SmokeError("persisted progress read-back refused")
    observed_progress = validate_progress(progress.get("progress"))
    user_evidence = observe_user_evidence(port, token)
    return library["id"], item_id, duration, {
        "server_version": server_version, "progress": observed_progress, "user_evidence": user_evidence,
        "uploaded_sha256": uploaded_hash, "delete_permission": "refused; documented API does not hard-delete files",
    }


def _verify_podcast_file(
    root: Path, podcast: dict, expected_hash: str | None, *, container: str | None = None,
) -> str:
    episodes = podcast.get("media", {}).get("episodes")
    if type(episodes) is not list or len(episodes) != 1 or type(episodes[0]) is not dict:
        raise SmokeError("podcast episode inventory refused")
    audio_file = episodes[0].get("audioFile")
    path = audio_file.get("metadata", {}).get("path") if type(audio_file) is dict else None
    if type(path) is not str or not path.startswith("/podcasts/Qualification Podcast/") or ".." in Path(path).parts:
        raise SmokeError("podcast episode location refused")
    if container is not None:
        script = """
const fs=require('fs'),crypto=require('crypto'),target=process.argv[1];
let fd;
try {
  fd=fs.openSync(target,fs.constants.O_RDONLY|fs.constants.O_NOFOLLOW);
  const s=fs.fstatSync(fd);
  if(!s.isFile()||s.nlink!==1||s.uid!==1000||s.gid!==1000||(s.mode&2)!==0||s.size>1048576) process.exit(3);
  const data=fs.readFileSync(fd);
  process.stdout.write(crypto.createHash('sha256').update(data).digest('hex'));
} finally { if(fd!==undefined) fs.closeSync(fd); }
"""
        observed_hash = run(("docker", "exec", container, "node", "-e", script, path), timeout=30).stdout.decode("ascii").strip()
        if len(observed_hash) != 64 or any(character not in "0123456789abcdef" for character in observed_hash):
            raise SmokeError("podcast episode integrity refused")
        if expected_hash is not None and observed_hash != expected_hash:
            raise SmokeError("podcast episode integrity refused type=True owner=True mode=True hash=False")
        return observed_hash
    hosted = root / "podcasts" / Path(path).relative_to("/podcasts")
    try:
        info = hosted.stat(follow_symlinks=False)
        observed_hash = hashlib.sha256(hosted.read_bytes()).hexdigest()
    except OSError:
        raise SmokeError("podcast episode location refused") from None
    valid_type = stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    valid_owner = (info.st_uid, info.st_gid) == (1000, 1000)
    valid_mode = not (stat.S_IMODE(info.st_mode) & 0o002)
    valid_hash = expected_hash is None or observed_hash == expected_hash
    if not (valid_type and valid_owner and valid_mode and valid_hash):
        raise SmokeError(f"podcast episode integrity refused type={valid_type} owner={valid_owner} mode={valid_mode} hash={valid_hash}")
    return observed_hash


def seed_podcast(
    port: int, token: str, root: Path, feed_url: str, *, container: str | None = None,
) -> tuple[str, str, str, str]:
    library = json_request(port, "POST", "/api/libraries", token=token, payload={
        "name": "Qualification Podcasts", "folders": [{"fullPath": "/podcasts"}],
        "icon": "podcast", "mediaType": "podcast", "provider": "itunes",
        "settings": {"disableWatcher": True, "autoScanCronExpression": None},
    })
    folders = library.get("folders")
    if type(folders) is not list or len(folders) != 1 or type(folders[0].get("id")) is not str:
        raise SmokeError("supported podcast folder refused")
    feed = json_request(port, "POST", "/api/podcasts/feed", token=token, payload={"rssFeed": feed_url})
    parsed = feed.get("podcast")
    if type(parsed) is not dict or type(parsed.get("episodes")) is not list or len(parsed["episodes"]) != 1:
        raise SmokeError("supported podcast feed refused")
    episode = parsed["episodes"][0]
    if type(episode) is not dict or episode.get("enclosure", {}).get("url") != feed_url.replace("/feed.xml", "/episode.mp3"):
        raise SmokeError("supported podcast feed refused")
    podcast = json_request(port, "POST", "/api/podcasts", token=token, payload={
        "libraryId": library["id"], "folderId": folders[0]["id"],
        "path": "/podcasts/Qualification Podcast",
        "media": {"metadata": {
            "title": "Qualification Podcast", "author": "Wildstone Fixture",
            "description": "Deterministic fixture", "feedUrl": feed_url, "explicit": False,
        }},
    })
    podcast_id = podcast.get("id")
    if type(podcast_id) is not str or podcast.get("path") != "/podcasts/Qualification Podcast":
        raise SmokeError("supported podcast creation refused")
    http_request(port, "POST", f"/api/podcasts/{quote(podcast_id)}/download-episodes", token=token, payload=[episode])
    source_hash = hashlib.sha256((root / "fixture.mp3").read_bytes()).hexdigest()
    deadline = time.monotonic() + 90
    last_error = "podcast episode unavailable"
    while time.monotonic() < deadline:
        current = json_request(port, "GET", f"/api/items/{quote(podcast_id)}?expanded=1", token=token)
        try:
            observed_hash = _verify_podcast_file(root, current, None, container=container)
            return library["id"], podcast_id, observed_hash, source_hash
        except SmokeError as error:
            last_error = str(error)
            time.sleep(1)
    downloads = json_request(port, "GET", f"/api/podcasts/{quote(podcast_id)}/downloads", token=token).get("downloads")
    failed = any(entry.get("failed") is True for entry in downloads if isinstance(entry, dict)) if isinstance(downloads, list) else True
    raise SmokeError(f"podcast episode download timed out ({last_error}; queue_failed={failed})")


def verify_podcast(
    port: int, token: str, root: Path, expected: tuple[str, str, str, str],
    *, container: str | None = None,
) -> None:
    library_id, podcast_id, expected_hash, _source_hash = expected
    libraries = json_request(port, "GET", "/api/libraries", token=token).get("libraries")
    podcasts = [candidate for candidate in libraries if isinstance(candidate, dict) and candidate.get("mediaType") == "podcast"] if isinstance(libraries, list) else []
    if len(podcasts) != 1 or podcasts[0].get("id") != library_id:
        raise SmokeError("persisted podcast library refused")
    current = json_request(port, "GET", f"/api/items/{quote(podcast_id)}?expanded=1", token=token)
    if _verify_podcast_file(root, current, expected_hash, container=container) != expected_hash:
        raise SmokeError("persisted podcast episode refused")


def make_fixture(root: Path) -> None:
    for name in ("audiobooks", "podcasts", "audiobook-archive", "podcast-archive"):
        (root / name).mkdir(mode=0o750)
    for name in ("audiobook-archive", "podcast-archive"):
        (root / name / "archive-sentinel").write_bytes(b"read-only archive fixture\n")
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        raise SmokeError("ffmpeg fixture generator unavailable")
    run((ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=2", "-metadata", "title=Qualification Book", "-metadata", "artist=Wildstone Fixture", "-codec:a", "libmp3lame", "-id3v2_version", "3", "-b:a", "32k", str(root / "fixture.mp3")), timeout=30)


def _create_network(isolation: Isolation, cleanup: Cleanup) -> None:
    since = int(time.time()) - 1
    failure: BaseException | None = None
    result: CommandResult | None = None
    try:
        result = run(("docker", "network", "create", "--label", isolation.owner_label, isolation.network), timeout=30)
    except BaseException as error:
        failure = error
    current = resource_identity("network", isolation.network)
    returned = result.stdout.decode("ascii", "strict").strip() if result is not None else None
    events = _created_resource_events(isolation, "network", isolation.network, since) if failure is not None else ()
    identity = returned if returned is not None else (
        current[0] if current is not None and current[1] == isolation.token and current[0] in events else None
    )
    if identity is not None and current == (identity, isolation.token):
        cleanup.remember("network", isolation.network, identity)
    elif failure is None:
        raise SmokeError("network creation identity refused")
    if failure is not None:
        raise failure


class PodcastFixtureServer:
    def __init__(self, address: str, audio: bytes):
        if type(address) is not str or re.fullmatch(r"(?:[0-9]{1,3}\.){3}[0-9]{1,3}", address) is None:
            raise SmokeError("podcast fixture address refused")
        self.address = address
        self.audio = audio
        fixture = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/episode.mp3":
                    body, content_type = fixture.audio, "audio/mpeg"
                elif self.path == "/feed.xml":
                    episode = f"http://{fixture.address}:{fixture.port}/episode.mp3"
                    body = (
                        '<?xml version="1.0" encoding="UTF-8"?>'
                        '<rss version="2.0"><channel><title>Qualification Podcast</title>'
                        '<description>Wildstone qualification feed</description><link>https://example.invalid/</link>'
                        '<item><guid>qualification-episode-1</guid><title>Qualification Episode</title>'
                        '<description>Deterministic fixture</description><pubDate>Mon, 01 Jan 2024 00:00:00 GMT</pubDate>'
                        f'<enclosure url="{episode}" length="{len(fixture.audio)}" type="audio/mpeg" />'
                        '</item></channel></rss>'
                    ).encode("utf-8")
                    content_type = "application/rss+xml"
                else:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, _format, *_args):
                return

        try:
            self.server = http.server.ThreadingHTTPServer((address, 0), Handler)
        except OSError:
            raise SmokeError("podcast fixture bind refused") from None
        self.server.daemon_threads = True
        self.port = self.server.server_port
        self.thread = threading.Thread(target=self.server.serve_forever, name="wildstone-podcast-fixture", daemon=True)

    def start(self) -> None:
        self.thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        if self.thread.is_alive():
            raise SmokeError("podcast fixture cleanup refused")


def network_gateway(isolation: Isolation) -> str:
    raw = run(("docker", "network", "inspect", "--format", "{{(index .IPAM.Config 0).Gateway}}", isolation.network), timeout=15).stdout.decode("ascii", "strict").strip()
    try:
        socket.inet_aton(raw)
    except OSError:
        raise SmokeError("podcast fixture gateway refused") from None
    return raw


def _remember_container(isolation: Isolation, cleanup: Cleanup) -> None:
    identity = run(("docker", "inspect", "--format", "{{.Id}}", isolation.container), timeout=15).stdout.decode().strip()
    cleanup.remember("container", isolation.container, identity)


def prepare_state(root: Path, isolation: Isolation, cleanup: Cleanup) -> None:
    command = (
        "docker", "create", "--name", isolation.helper, "--label", isolation.owner_label,
        "--network", "none", "--user", "0:0", "--entrypoint", "/bin/sh",
        "--mount", f"type=bind,src={root / 'config'},dst=/state/config",
        "--mount", f"type=bind,src={root / 'metadata'},dst=/state/metadata",
        "--mount", f"type=bind,src={root / 'audiobooks'},dst=/state/audiobooks",
        "--mount", f"type=bind,src={root / 'podcasts'},dst=/state/podcasts",
        "--mount", f"type=bind,src={root / 'audiobook-archive'},dst=/state/audiobook-archive",
        "--mount", f"type=bind,src={root / 'podcast-archive'},dst=/state/podcast-archive",
        IMAGE, "-c", "while :; do sleep 3600; done",
    )
    since = int(time.time()) - 1
    failure: BaseException | None = None
    result: CommandResult | None = None
    try:
        result = run(command, timeout=60)
    except BaseException as error:
        failure = error
    current = resource_identity("container", isolation.helper)
    returned = result.stdout.decode("ascii", "strict").strip() if result is not None else None
    events = _created_resource_events(isolation, "container", isolation.helper, since) if failure is not None else ()
    identity = returned if returned is not None else (
        current[0] if current is not None and current[1] == isolation.token and current[0] in events else None
    )
    if identity is not None and re.fullmatch(r"[0-9a-f]{64}", identity) and current == (identity, isolation.token):
        cleanup.remember("container", isolation.helper, identity)
    elif failure is None:
        raise SmokeError("state preparation identity refused")
    if failure is not None:
        raise failure
    run(("docker", "start", isolation.helper), timeout=60)
    run(("docker", "exec", isolation.helper, "sh", "-c", "chown 1000:1000 /state/config /state/metadata /state/audiobooks /state/podcasts /state/audiobook-archive /state/podcast-archive && chmod 0700 /state/config /state/metadata && chmod 0750 /state/audiobooks /state/podcasts /state/audiobook-archive /state/podcast-archive"), timeout=60)
    for name in ("config", "metadata", "audiobooks", "podcasts", "audiobook-archive", "podcast-archive"):
        info = (root / name).stat(follow_symlinks=False)
        expected_mode = 0o700 if name in {"config", "metadata"} else 0o750
        if not stat.S_ISDIR(info.st_mode) or (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) != (1000, 1000, expected_mode):
            raise SmokeError("state preparation refused")


def _validate_smoke_root(root: Path, isolation: Isolation) -> None:
    if (
        type(root) is not type(Path())
        or root.parent != Path("/dev/shm")
        or not root.name.startswith(isolation.token + "-")
        or root.as_posix() != os.path.realpath(root)
    ):
        raise SmokeError("media alias refused")


def _mount_record_path(alias: Path) -> Path:
    return alias.with_name(alias.name + ".mount-id")


def _mount_intent(alias: Path, isolation: Isolation) -> bytes:
    return f"pending {isolation.token} {alias.name}\n".encode("ascii")


def _write_mount_intent(alias: Path, isolation: Isolation) -> None:
    record = _mount_record_path(alias)
    descriptor = os.open(record, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        value = _mount_intent(alias, isolation)
        if os.write(descriptor, value) != len(value):
            raise SmokeError("media alias ownership record refused")
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _record_is_pending(alias: Path, isolation: Isolation) -> bool:
    return _read_mount_record_bytes(alias) == _mount_intent(alias, isolation)


def _read_mount_record_bytes(alias: Path) -> bytes | None:
    record = _mount_record_path(alias)
    try:
        descriptor = os.open(record, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        return None
    try:
        info = os.fstat(descriptor)
        value = os.read(descriptor, 64)
        if not stat.S_ISREG(info.st_mode) or info.st_size != len(value) or len(value) >= 64:
            raise SmokeError("media alias ownership record refused")
        return value
    finally:
        os.close(descriptor)


def _read_mount_record(alias: Path) -> int | None:
    value = _read_mount_record_bytes(alias)
    if value is None:
        return None
    try:
        if re.fullmatch(rb"pending wildstone-abs-smoke-[0-9a-f]{16} [a-z-]+\n", value):
            return None
        if not re.fullmatch(rb"[1-9][0-9]*\n", value):
            raise SmokeError("media alias ownership record refused")
        mount_id = int(value)
        if mount_id <= 0:
            raise SmokeError("media alias ownership record refused")
        return mount_id
    except (TypeError, ValueError) as error:
        raise SmokeError("media alias ownership record refused") from error


def _unmount_retained_mount(isolation: Isolation, cleanup: Cleanup, guard: MediaGuard) -> None:
    retained = next((identity for kind, name, identity in cleanup.retained if kind == "container" and name == isolation.mount_helper), None)
    if retained is None or resource_identity("container", isolation.mount_helper) != (retained, isolation.token):
        raise SmokeError("media alias cleanup identity refused")

    recorded_id = _read_mount_record(guard.policy.path)
    if recorded_id is None or recorded_id != guard.mount.mount_id:
        raise SmokeError("media alias cleanup identity refused")
    observation = run((
        "findmnt", "--json", "--target", str(guard.policy.path), "--output", "TARGET,ID",
    ), timeout=10)
    try:
        document = json.loads(observation.stdout, object_pairs_hook=_strict_object)
        rows = document["filesystems"]
        if (
            type(rows) is not list or len(rows) != 1 or type(rows[0]) is not dict
            or set(rows[0]) != {"target", "id"}
            or rows[0]["target"] != str(guard.policy.path)
            or type(rows[0]["id"]) is not int or rows[0]["id"] != guard.mount.mount_id
        ):
            raise ValueError
    except (KeyError, TypeError, ValueError, json.JSONDecodeError, UnicodeDecodeError):
        raise SmokeError("media alias cleanup identity refused") from None
    # There is no atomic Linux unmount-by-ID API. Revalidation is immediately
    # adjacent to the exact-path umount; this does not claim to eliminate a
    # privileged host actor racing those two operations.
    unmount_error: BaseException | None = None
    try:
        run((
            "docker", "exec", isolation.mount_helper, "nsenter", "-t", "1", "-m", "-r/proc/1/root", "--",
            "umount", str(guard.policy.path),
        ), timeout=30)
    except BaseException as error:
        unmount_error = error
    if unmount_error is not None:
        # Destroy the exact helper that accepted the uncertain exec before any
        # absence decision or retry. Its differently named replacement cannot
        # run the old request against a later foreign mount.
        _stop_mount_exec(isolation, cleanup)
        if _exact_mount_target(guard.policy.path):
            current = observe_mount(guard.policy)
            if current.mount_id != recorded_id:
                raise SmokeError("media alias cleanup identity refused") from unmount_error
            # The owned mount is still present. Do not issue another uncertain
            # umount; preserve it and fail closed rather than risk a late retry.
            raise SmokeError("media alias cleanup refused") from unmount_error
        # If the exact target disappeared, the first umount succeeded and only
        # its bounded client response was lost.
    record = _mount_record_path(guard.policy.path)
    info = record.stat(follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode):
        raise SmokeError("media alias cleanup identity refused")
    record.unlink()


def _exact_mount_target(path: Path) -> bool:
    result = run(("findmnt", "--json", "--target", str(path), "--output", "TARGET"), timeout=10)
    try:
        document = json.loads(result.stdout, object_pairs_hook=_strict_object)
        rows = document["filesystems"]
        if (
            type(document) is not dict or set(document) != {"filesystems"}
            or type(rows) is not list or len(rows) != 1 or type(rows[0]) is not dict
            or set(rows[0]) != {"target"} or type(rows[0]["target"]) is not str or not rows[0]["target"]
        ):
            raise ValueError
        observed_target = _decode_findmnt(rows[0]["target"])
        covering = Path(observed_target)
        if not covering.is_absolute() or observed_target != os.path.realpath(covering):
            raise ValueError
        try:
            path.relative_to(covering)
        except ValueError:
            raise ValueError("unrelated mount target") from None
        return covering == path
    except (KeyError, TypeError, ValueError, json.JSONDecodeError, UnicodeDecodeError):
        raise SmokeError("media alias recovery refused") from None


def _recover_alias_guard(alias: Path, expected_source: str) -> MediaGuard | None:
    for access in ("ro", "rw"):
        try:
            return MediaGuard.open(MediaPolicy(alias, expected_source, "tmpfs", expected_host_access=access))
        except SmokeError:
            pass
    return None


def _stop_mount_exec(isolation: Isolation, cleanup: Cleanup) -> None:
    old_name = isolation.mount_helper
    retained = next((identity for kind, name, identity in cleanup.retained if kind == "container" and name == old_name), None)
    if retained is None or resource_identity("container", old_name) != (retained, isolation.token):
        raise SmokeError("media alias helper identity refused")
    # Removing the exact helper identity is the only proof that an accepted but
    # not-yet-started docker exec can never mount later. A differently named
    # replacement is created only after the old ID and name are both absent.
    remove_resource("container", retained)
    if resource_identity("container", retained) is not None or resource_identity("container", old_name) is not None:
        raise SmokeError("media alias helper stop refused")
    cleanup.retained = [entry for entry in cleanup.retained if not (entry[0] == "container" and entry[1] == old_name)]
    replacement_name = isolation.token + "-mount-recovery"
    isolation.mount_helper = replacement_name
    since = int(time.time()) - 1
    result: CommandResult | None = None
    failure: BaseException | None = None
    command = (
        "docker", "create", "--name", replacement_name, "--label", isolation.owner_label,
        "--network", "none", "--privileged", "--pid", "host", "--entrypoint", "sleep", IMAGE, "infinity",
    )
    try:
        result = run(command, timeout=60)
    except BaseException as error:
        failure = error
    current = resource_identity("container", replacement_name)
    returned = result.stdout.decode("ascii", "strict").strip() if result is not None else None
    events = _created_resource_events(isolation, "container", replacement_name, since) if failure is not None else ()
    identity = returned if returned is not None else (
        current[0] if current is not None and current[1] == isolation.token and current[0] in events else None
    )
    if identity is None or not re.fullmatch(r"[0-9a-f]{64}", identity) or current != (identity, isolation.token):
        raise SmokeError("media alias recovery helper refused") from failure
    cleanup.remember("container", replacement_name, identity)
    run(("docker", "start", replacement_name), timeout=60)
    running = run(("docker", "inspect", "--format", "{{.State.Running}}", identity), timeout=15).stdout.decode("ascii", "strict").strip()
    if running != "true" or resource_identity("container", replacement_name) != (identity, isolation.token):
        raise SmokeError("media alias recovery helper refused")


def _mount_media_alias(
    source: Path, alias: Path, expected_source: str, isolation: Isolation, cleanup: Cleanup,
    *, read_only: bool,
) -> MediaGuard:
    failure: BaseException | None = None
    record = _mount_record_path(alias)
    if record.exists() or record.is_symlink():
        raise SmokeError("media alias ownership record refused")
    _write_mount_intent(alias, isolation)
    intent = _mount_intent(alias, isolation).decode("ascii").rstrip("\n")
    mount_script = (
        'test "$(cat "$3")" = "$4"; test -z "$(findmnt -rn -o ID --mountpoint "$2" || true)"; '
        'mount --bind "$1" "$2"; id="$(findmnt -rn -o ID --mountpoint "$2")"; '
        'case "$id" in ""|*[!0-9]*) exit 70;; esac; '
        'next="$3.next"; test ! -e "$next"; (umask 022; set -C; printf "%s\\n" "$id" > "$next"); '
        'mv -T "$next" "$3"'
        + ('; mount -o remount,bind,ro "$2"' if read_only else '')
    )
    wrapper = (
        'file=/run/wildstone-mount.pid; test ! -e "$file"; printf "%s\\n" "$$" > "$file"; '
        'trap \'rm -f "$file"\' EXIT; nsenter -t 1 -m -r/proc/1/root -- '
        'sh -ceu "$1" wildstone-inner "$2" "$3" "$4" "$5"'
    )
    try:
        run((
            "docker", "exec", isolation.mount_helper, "setsid", "sh", "-ceu", wrapper,
            "wildstone-mount", mount_script, str(source), str(alias), str(record), intent,
        ), timeout=30)
    except BaseException as error:
        failure = error
        try:
            _stop_mount_exec(isolation, cleanup)
        except BaseException as stop_error:
            raise SmokeError("media alias recovery refused") from stop_error
    recorded_id = _read_mount_record(alias)
    if failure is None:
        try:
            guard = MediaGuard.open(MediaPolicy(
                alias, expected_source, "tmpfs", read_only=read_only,
                expected_host_access="ro" if read_only else "rw",
                expected_uid=None if read_only else 1000,
                expected_gid=None if read_only else 1000,
            ))
            if recorded_id is None or guard.mount.mount_id != recorded_id:
                guard.close()
                raise SmokeError("media alias ownership record refused")
            return guard
        except BaseException as error:
            failure = error
    if not _exact_mount_target(alias):
        if recorded_id is not None or _record_is_pending(alias, isolation):
            record.unlink()
        raise failure
    recovered = _recover_alias_guard(alias, expected_source)
    if recovered is None or recorded_id is None or recovered.mount.mount_id != recorded_id:
        if recovered is not None:
            recovered.close()
        raise SmokeError("media alias recovery refused") from failure
    recovered.close()
    try:
        _unmount_retained_mount(isolation, cleanup, recovered)
    except BaseException as cleanup_error:
        raise SmokeError("media alias cleanup refused") from failure
    raise failure


def create_media_aliases(root: Path, isolation: Isolation, cleanup: Cleanup) -> tuple[MediaGuard, ...]:
    _validate_smoke_root(root, isolation)
    aliases = (
        root / "audiobooks-mount", root / "podcasts-mount",
        root / "audiobook-archive-mount", root / "podcast-archive-mount",
    )
    sources = (
        root / "audiobooks", root / "podcasts",
        root / "audiobook-archive", root / "podcast-archive",
    )
    access = (False, False, True, True)
    for alias in aliases:
        alias.mkdir(mode=0o700)
    command = (
        "docker", "create", "--name", isolation.mount_helper, "--label", isolation.owner_label,
        "--network", "none", "--privileged", "--pid", "host", "--entrypoint", "sleep",
        IMAGE, "infinity",
    )
    since = int(time.time()) - 1
    failure: BaseException | None = None
    result: CommandResult | None = None
    try:
        result = run(command, timeout=60)
    except BaseException as error:
        failure = error
    current = resource_identity("container", isolation.mount_helper)
    returned = result.stdout.decode("ascii", "strict").strip() if result is not None else None
    events = _created_resource_events(isolation, "container", isolation.mount_helper, since) if failure is not None else ()
    identity = returned if returned is not None else (
        current[0] if current is not None and current[1] == isolation.token and current[0] in events else None
    )
    if identity is not None and re.fullmatch(r"[0-9a-f]{64}", identity) and current == (identity, isolation.token):
        cleanup.remember("container", isolation.mount_helper, identity)
    elif failure is None:
        raise SmokeError("media alias helper identity refused")
    if failure is not None:
        raise failure
    run(("docker", "start", isolation.mount_helper), timeout=60)
    completed: list[MediaGuard] = []
    try:
        for source, alias, read_only in zip(sources, aliases, access, strict=True):
            expected_source = f"tmpfs[/{root.name}/{source.name}]"
            completed.append(_mount_media_alias(
                source, alias, expected_source, isolation, cleanup, read_only=read_only,
            ))
    except BaseException as primary:
        cleanup_error: BaseException | None = None
        for guard in reversed(completed):
            try:
                guard.close()
                _unmount_retained_mount(isolation, cleanup, guard)
            except BaseException as error:
                cleanup_error = cleanup_error or error
        if cleanup_error is not None:
            raise SmokeError("media alias cleanup refused") from primary
        raise
    return tuple(completed)


def unmount_media_aliases(root: Path, isolation: Isolation, cleanup: Cleanup, guards: tuple[MediaGuard, ...]) -> None:
    _validate_smoke_root(root, isolation)
    expected_paths = (
        root / "audiobooks-mount", root / "podcasts-mount",
        root / "audiobook-archive-mount", root / "podcast-archive-mount",
    )
    if tuple(guard.policy.path for guard in guards) != expected_paths:
        raise SmokeError("media alias cleanup identity refused")
    # Validate every alias before unmounting any. A foreign replacement causes
    # refusal; teardown never proceeds without its exact retained mount ID.
    for guard in guards:
        guard.validate()
    for guard in guards:
        guard.close()
    for guard in reversed(guards):
        _unmount_retained_mount(isolation, cleanup, guard)
    for alias in expected_paths:
        covering = run(("findmnt", "--json", "--target", str(alias), "--output", "TARGET"), timeout=10)
        rows = json.loads(covering.stdout, object_pairs_hook=_strict_object)["filesystems"]
        if type(rows) is not list or len(rows) != 1 or type(rows[0]) is not dict or rows[0].get("target") == str(alias):
            raise SmokeError("media alias cleanup refused")


def _media_aliases_absent(root: Path) -> bool:
    aliases = (
        root / "audiobooks-mount", root / "podcasts-mount",
        root / "audiobook-archive-mount", root / "podcast-archive-mount",
    )
    return all(_read_mount_record(alias) is None and not _exact_mount_target(alias) for alias in aliases)


def restore_state_ownership(root: Path, isolation: Isolation, cleanup: Cleanup) -> None:
    retained = next((identity for kind, name, identity in cleanup.retained if kind == "container" and name == isolation.helper), None)
    if retained is None or resource_identity("container", isolation.helper) != (retained, isolation.token):
        raise SmokeError("state cleanup identity refused")
    owner = f"{os.getuid()}:{os.getgid()}"
    run(("docker", "exec", isolation.helper, "chown", "-R", owner, "/state/config", "/state/metadata", "/state/audiobooks", "/state/podcasts", "/state/audiobook-archive", "/state/podcast-archive"), timeout=60)


def stop_owned_application(isolation: Isolation, cleanup: Cleanup) -> None:
    applications = [
        (name, identity) for kind, name, identity in cleanup.retained
        if kind == "container" and name not in {isolation.helper, isolation.mount_helper}
    ]
    for name, retained in applications:
        current = resource_identity("container", name)
        if current is None:
            continue
        if current != (retained, isolation.token):
            raise SmokeError("application stop identity refused")
        try:
            run(("docker", "stop", "--time", "10", retained), timeout=30)
            running = run(("docker", "inspect", "--format", "{{.State.Running}}", retained), timeout=15).stdout.decode("ascii", "strict").strip()
        except SmokeError:
            running = "unknown"
        if running != "false":
            if resource_identity("container", name) != (retained, isolation.token):
                raise SmokeError("application stop identity refused")
            remove_resource("container", retained)
            if resource_identity("container", retained) is not None:
                raise SmokeError("application stop refused")


def _created_resource_events(isolation: Isolation, kind: str, name: str, since: int, *, exact_name: bool = True) -> tuple[str, ...]:
    if kind not in {"container", "network"}:
        raise SmokeError("resource event request refused")
    command = [
        "docker", "events", "--since", str(since), "--until", str(int(time.time()) + 1),
        "--filter", "type=" + kind, "--filter", "event=create",
    ]
    if exact_name:
        command.extend(("--filter", kind + "=" + name))
    command.extend((
        "--filter", "label=" + isolation.owner_label,
        "--format", "{{.Actor.ID}} {{.Actor.Attributes.name}}",
    ))
    result = run(tuple(command), timeout=10)
    identities = []
    for row in result.stdout.decode("ascii", "strict").splitlines():
        fields = row.split()
        if len(fields) == 2 and re.fullmatch(r"[0-9a-f]{64}", fields[0]) and (not exact_name or fields[1] == name):
            identities.append(fields[0])
    return tuple(identities)


def _retain_event_containers(isolation: Isolation, cleanup: Cleanup, identities: tuple[str, ...]) -> None:
    current = resource_identity("container", isolation.container)
    for identity in identities:
        if resource_identity("container", identity) != (identity, isolation.token):
            continue
        if current == (identity, isolation.token):
            cleanup.retained = [
                entry for entry in cleanup.retained
                if entry[0] != "container" or entry[1] != isolation.container
            ]
            name = isolation.container
        else:
            name = identity
        if ("container", name, identity) not in cleanup.retained:
            cleanup.remember("container", name, identity)


def compose_recreate(root: Path, isolation: Isolation, cleanup: Cleanup, boundary: CreateBoundary, action: str) -> None:
    since = int(time.time()) - 1
    failure: BaseException | None = None
    try:
        boundary.check(action, "before")
        run(compose_command(root, isolation, "create", "--force-recreate"), timeout=300)
        boundary.check(action, "after")
    except BaseException as error:
        failure = error
    current = resource_identity("container", isolation.container)
    if failure is None:
        if current is None or current[1] != isolation.token:
            raise SmokeError("Compose creation identity refused")
        replacement = current[0]
    else:
        events = _created_resource_events(isolation, "container", isolation.container, since, exact_name=False)
        _retain_event_containers(isolation, cleanup, events)
        replacement = current[0] if current is not None and current[1] == isolation.token and current[0] in events else None
    if replacement is not None:
        cleanup.retained = [
            entry for entry in cleanup.retained
            if entry[0] != "container" or entry[1] != isolation.container
        ]
        cleanup.remember("container", isolation.container, replacement)
    if failure is not None:
        if isinstance(failure, SmokeError) and str(failure) == "media transaction changed":
            raise failure
        raise SmokeError(f"Compose {action} failed") from failure
    boundary.check(action, "before-start")
    run(compose_command(root, isolation, "start"), timeout=120)
    boundary.check(action, "after-start")


def compose_idempotent_up(root: Path, isolation: Isolation, cleanup: Cleanup, boundary: CreateBoundary, action: str) -> None:
    retained = next((identity for kind, name, identity in cleanup.retained if kind == "container" and name == isolation.container), None)
    before = resource_identity("container", isolation.container)
    if retained is None or before != (retained, isolation.token):
        raise SmokeError("idempotent deploy identity refused")
    since = int(time.time()) - 1
    failure: BaseException | None = None
    try:
        boundary.check(action, "before")
        run(compose_command(root, isolation, "up", "-d"), timeout=120)
        boundary.check(action, "after")
    except BaseException as error:
        failure = error
    after = resource_identity("container", isolation.container)
    failure_events: tuple[str, ...] = ()
    if failure is not None:
        failure_events = _created_resource_events(isolation, "container", isolation.container, since, exact_name=False)
        _retain_event_containers(isolation, cleanup, failure_events)
    if after != before and after is not None and after[1] == isolation.token:
        events = failure_events if failure is not None else (after[0],)
        _retain_event_containers(isolation, cleanup, events)
        if after[0] in events:
            cleanup.retained = [
                entry for entry in cleanup.retained
                if entry[0] != "container" or entry[1] != isolation.container
            ]
            cleanup.remember("container", isolation.container, after[0])
    if failure is not None:
        raise failure
    if after != before:
        raise SmokeError("repeated deploy was not idempotent")


def execute() -> dict:
    global DOCKER_ENDPOINT
    isolation = Isolation.create()
    root = Path(tempfile.mkdtemp(prefix=isolation.token + "-", dir="/dev/shm"))
    cleanup = Cleanup(isolation)
    endpoint: DockerEndpoint | None = None
    password = secrets.token_urlsafe(32)
    username = "qualification-root"
    uploader_password = secrets.token_urlsafe(32)
    uploader_username = "qualification-uploader"
    peaks: list[int] = []
    rollback = "not-attempted"
    guards: list[MediaGuard] = []
    fixture_server: PodcastFixtureServer | None = None
    alias_guards: list[MediaGuard] = []
    aliases_created = False
    try:
        endpoint = DockerEndpoint.open(root)
        DOCKER_ENDPOINT = endpoint
        context = run(("docker", "context", "inspect", "default", "--format", "{{.Endpoints.docker.Host}}"), timeout=15)
        if context.stdout.decode("ascii", "strict").strip() != f"unix:///proc/self/fd/{endpoint.socket_fd}":
            raise SmokeError("Docker endpoint refused")
        for name in ("config", "metadata"):
            (root / name).mkdir(mode=0o700)
        make_fixture(root)
        # Exact built-in mountpoint preflight occurs before the privileged,
        # ownership-labelled helper exists. The helper may only bind this
        # mount onto the four randomized qualification aliases.
        source_guard = MediaGuard.open(MediaPolicy(Path("/dev/shm"), "tmpfs", "tmpfs"))
        guards.append(source_guard)
        assert_no_owned_resources(isolation)
        assert_arcane_absent()
        aliases_created = True
        prepare_state(root, isolation, cleanup)
        media_guards = create_media_aliases(root, isolation, cleanup)
        alias_guards.extend(media_guards)
        guards.extend(alias_guards)
        boundary = CreateBoundary(tuple(guards))
        library_folder = "/audiobooks"
        _create_network(isolation, cleanup)
        fixture_gateway = network_gateway(isolation)
        fixture_server = PodcastFixtureServer(fixture_gateway, (root / "fixture.mp3").read_bytes())
        fixture_server.start()
        write_runtime_files(root, isolation, PREVIOUS_IMAGE, media_guards, fixture_gateway)
        compose_recreate(root, isolation, cleanup, boundary, "initial-create")
        port = published_port(isolation.container)
        wait_ready(isolation.container, port, "v2.37.2")
        inspect_runtime(isolation.container, PREVIOUS_IMAGE)
        library_id, item_id, duration, first = seed_and_verify(
            port, username, password, create=True, library_folder=library_folder,
            root=root, audiobook_root=media_guards[0].policy.path,
            container=isolation.container,
            uploader_username=uploader_username, uploader_password=uploader_password,
        )
        token, _login = login(port, username, password)
        podcast_state = seed_podcast(
            port, token, root, f"http://{fixture_gateway}:{fixture_server.port}/feed.xml",
            container=isolation.container,
        )
        backup = json_request(port, "POST", "/api/backups", token=token)
        backups = backup.get("backups")
        if not isinstance(backups, list) or not backups:
            raise SmokeError("supported backup evidence refused")
        latest = backups[-1]
        if latest.get("backupDirPath") != "/metadata/backups" or "media" in json.dumps(latest).lower():
            raise SmokeError("backup metadata boundary refused")
        peaks.append(measure_memory_peak(isolation.container))
        write_runtime_files(root, isolation, IMAGE, media_guards, fixture_gateway)
        compose_recreate(root, isolation, cleanup, boundary, "upgrade")
        port = published_port(isolation.container)
        wait_ready(isolation.container, port, "v2.38.0")
        inspect_runtime(isolation.container, IMAGE)
        persisted = seed_and_verify(
            port, username, password, create=False, library_folder=library_folder,
            root=root, audiobook_root=media_guards[0].policy.path,
            container=isolation.container,
        )
        verify_podcast(port, login(port, username, password)[0], root, podcast_state, container=isolation.container)
        if persisted[:3] != (library_id, item_id, duration):
            raise SmokeError("upgrade persistence identity refused")
        peaks.append(measure_memory_peak(isolation.container))
        compose_idempotent_up(root, isolation, cleanup, boundary, "rerun")
        compose_recreate(root, isolation, cleanup, boundary, "recreate")
        port = published_port(isolation.container)
        wait_ready(isolation.container, port, "v2.38.0")
        recreated = seed_and_verify(
            port, username, password, create=False, library_folder=library_folder,
            root=root, audiobook_root=media_guards[0].policy.path,
            container=isolation.container,
        )
        verify_podcast(port, login(port, username, password)[0], root, podcast_state, container=isolation.container)
        if recreated[:3] != (library_id, item_id, duration):
            raise SmokeError("force recreation persistence identity refused")
        peaks.append(measure_memory_peak(isolation.container))
        # Qualified downgrade attempt: never mutate the production pin. If the
        # prior image rejects newer state, restore of the stopped pre-upgrade
        # backup remains the supported rollback boundary.
        write_runtime_files(root, isolation, PREVIOUS_IMAGE, media_guards, fixture_gateway)
        try:
            compose_recreate(root, isolation, cleanup, boundary, "downgrade")
            port = published_port(isolation.container)
            wait_ready(isolation.container, port, "v2.37.2")
            downgraded = seed_and_verify(
                port, username, password, create=False, library_folder=library_folder,
                root=root, audiobook_root=media_guards[0].policy.path,
                container=isolation.container,
            )
            verify_podcast(port, login(port, username, password)[0], root, podcast_state, container=isolation.container)
            rollback = "direct downgrade preserved user/library/item/progress" if downgraded[:3] == (library_id, item_id, duration) else "direct downgrade refused identity"
            peaks.append(measure_memory_peak(isolation.container))
        except SmokeError as error:
            if str(error) == "media transaction changed":
                raise
            rollback = "direct downgrade unsupported; stopped pre-upgrade backup required"
        write_runtime_files(root, isolation, IMAGE, media_guards, fixture_gateway)
        compose_recreate(root, isolation, cleanup, boundary, "final-upgrade")
        port = published_port(isolation.container)
        wait_ready(isolation.container, port, "v2.38.0")
        final = seed_and_verify(
            port, username, password, create=False, library_folder=library_folder,
            root=root, audiobook_root=media_guards[0].policy.path,
            container=isolation.container,
        )
        verify_podcast(port, login(port, username, password)[0], root, podcast_state, container=isolation.container)
        if final[:3] != (library_id, item_id, duration):
            raise SmokeError("final upgraded persistence refused")
        peaks.append(measure_memory_peak(isolation.container))
        peak = max(peaks)
        if peak >= 1024 ** 3:
            raise SmokeError("measured memory exceeded candidate limit")
        evidence = {
            "result": "pass", "image": IMAGE, "platform": PLATFORM,
            "runtime": {"health": "/healthcheck", "status": "/status", "user": "1000:1000", "arcane_started": False},
            "state": {
                **final[3]["user_evidence"], "libraries": 2, "items": 2,
                "progress": final[3]["progress"], "backup": {
                    "in_app": "partial config/metadata only; media excluded",
                    "catalog_inventory": ["audiobooks", "podcasts", "config", "metadata"],
                    "consistency": "stop",
                },
                "uploaded_sha256": final[3]["uploaded_sha256"], "podcast_download_sha256": podcast_state[2],
                "podcast_source_sha256": podcast_state[3],
                "podcast_source_hash_match": podcast_state[2] == podcast_state[3],
                "podcast_hash_boundary": "supported API download did not preserve source-byte identity; persisted downloaded-file SHA-256 verified",
                "delete_permission": final[3]["delete_permission"],
            },
            "resources": {"memory_limit_bytes": 1024 ** 3, "cpu_limit": 1.0, "memory_peak_bytes": peak},
            "upgrade": {"from": "v2.37.2", "to": "v2.38.0", "rollback": rollback},
            "deferred": {"physical_reboot": "deployment-time evidence pending", "off_host_restore": "issue #376"},
            "cleanup": "pending",
        }
        if any(secret in json.dumps(evidence) for secret in (username, password, uploader_username, uploader_password)):
            raise SmokeError("evidence secret boundary refused")
        return evidence
    finally:
        primary = sys.exc_info()[1]
        cleanup_error: BaseException | None = None
        if fixture_server is not None:
            try:
                fixture_server.close()
            except BaseException as error:
                cleanup_error = error
        application_stopped = True
        try:
            stop_owned_application(isolation, cleanup)
        except BaseException as error:
            cleanup_error = error
            application_stopped = False
        state_safe = application_stopped
        guards_closed = application_stopped
        if application_stopped:
            for guard in reversed([guard for guard in guards if guard not in alias_guards]):
                try:
                    guard.close()
                except BaseException as error:
                    cleanup_error = cleanup_error or error
                    guards_closed = False
        alias_safe = not aliases_created
        if aliases_created and len(alias_guards) == 4 and application_stopped and guards_closed:
            try:
                unmount_media_aliases(root, isolation, cleanup, tuple(alias_guards))
                alias_safe = True
            except BaseException as error:
                cleanup_error = cleanup_error or error
                state_safe = False
        elif aliases_created:
            try:
                alias_safe = len(alias_guards) == 0 and _media_aliases_absent(root)
            except BaseException as error:
                cleanup_error = cleanup_error or error
                alias_safe = False
            if not alias_safe:
                state_safe = False
        for guard in reversed(alias_guards):
            try:
                guard.close()
            except BaseException as error:
                cleanup_error = cleanup_error or error
                state_safe = False
        if any(kind == "container" and name == isolation.helper for kind, name, _identity in cleanup.retained):
            try:
                if application_stopped:
                    restore_state_ownership(root, isolation, cleanup)
                else:
                    state_safe = False
            except BaseException as error:
                cleanup_error = cleanup_error or error
                state_safe = False
        if alias_safe and endpoint is not None:
            try:
                cleanup.close()
            except BaseException as error:
                cleanup_error = cleanup_error or error
        try:
            if endpoint is not None:
                endpoint.validate()
                endpoint.close()
                DOCKER_ENDPOINT = None
            if state_safe and alias_safe and cleanup_error is None and root.exists():
                shutil.rmtree(root)
        except BaseException as error:
            cleanup_error = cleanup_error or error
        if cleanup_error is not None:
            if primary is not None:
                raise SmokeError("qualification cleanup refused") from primary
            raise cleanup_error


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args:
        return 2
    try:
        evidence = execute()
        evidence["cleanup"] = "exact owned container/network/temp root absent; foreign resources preserved"
        print(json.dumps(evidence, sort_keys=True, separators=(",", ":")))
        return 0
    except BaseException as error:
        if isinstance(error, (KeyboardInterrupt, SystemExit)):
            raise
        diagnostic = str(error) if isinstance(error, SmokeError) else f"operation failed ({type(error).__name__})"
        print(json.dumps({"result": "failed", "error": f"Audiobookshelf qualification failed: {diagnostic} [REDACTED]"}, sort_keys=True), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
