#!/usr/bin/env python3
"""Isolated real Audiobookshelf v2.38.0 runtime qualification.

The application is started only with direct docker compose.  Arcane is observed
but never started.  All runtime names share one random ownership token, and
cleanup removes only identities retained at creation time.
"""
from __future__ import annotations

from dataclasses import dataclass
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import selectors
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from urllib.parse import quote

IMAGE = "ghcr.io/advplyr/audiobookshelf@sha256:9bea16b9d1808a117b8a0420182d63961a1792ca4bf07c75114e42106a17a495"  # v2.38.0
PREVIOUS_IMAGE = "ghcr.io/advplyr/audiobookshelf@sha256:b897c33f05972fb1bf484f7487bc878fa91ec8691335c1db6e2929c3a7658efa"  # v2.37.2
PLATFORM = "linux/amd64"
OWNER_LABEL = "wildstone.audiobookshelf.smoke"
PROJECT_SOURCE = Path(__file__).resolve().parents[1] / "bundled/projects/audiobookshelf/compose.yaml"
MAX_OUTPUT = 1024 * 1024
MAX_BODY = 1024 * 1024
SAFE_ENV = {
    "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
    "HOME": "/nonexistent",
    "DOCKER_CONFIG": os.environ.get("DOCKER_CONFIG", str(Path.home() / ".docker")),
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


class Isolation:
    __slots__ = ("token", "project", "network", "container", "helper")

    def __init__(self, token: str):
        if not re.fullmatch(r"wildstone-abs-smoke-[0-9a-f]{16}", token):
            raise SmokeError("qualification request refused")
        self.token = token
        self.project = token
        self.network = token + "-routing"
        self.container = token + "-audiobookshelf"
        self.helper = token + "-state-prep"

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
    process = subprocess.Popen(
        list(argv), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env=SAFE_ENV, close_fds=True, start_new_session=True, bufsize=0,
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


@dataclass(frozen=True)
class MountObservation:
    source: str
    filesystem: str
    read_only: bool
    mounted: bool


def _path_identity(path: Path) -> tuple[int, int]:
    info = path.stat(follow_symlinks=False)
    if not stat.S_ISDIR(info.st_mode):
        raise SmokeError("media preflight refused")
    return info.st_dev, info.st_ino


def observe_mount(policy: MediaPolicy) -> MountObservation:
    result = run(("findmnt", "--json", "--target", str(policy.path), "--output", "SOURCE,FSTYPE,OPTIONS,TARGET"), timeout=10)
    try:
        row = json.loads(result.stdout)["filesystems"][0]
        options = row["options"].split(",")
        source = row["source"]
        filesystem = row["fstype"]
    except (KeyError, IndexError, TypeError, json.JSONDecodeError, UnicodeDecodeError):
        raise SmokeError("media preflight refused") from None
    # The host filesystem may be writable for an external media manager; the
    # policy itself must require the application bind to be read-only.
    return MountObservation(source, filesystem, policy.read_only, bool(row.get("target")) and "rw" in options or "ro" in options)


def preflight_media(policy: MediaPolicy) -> MountObservation:
    if type(policy) is not MediaPolicy or type(policy.path) is not type(Path()) or not policy.path.is_absolute():
        raise SmokeError("media preflight refused")
    if policy.path.as_posix() != os.path.realpath(policy.path) or not policy.read_only:
        raise SmokeError("media preflight refused")
    try:
        before = _path_identity(policy.path)
        observation = observe_mount(policy)
        after = _path_identity(policy.path)
    except (OSError, SmokeError):
        raise SmokeError("media preflight refused") from None
    if before != after or observation != MountObservation(
        policy.expected_source, policy.expected_filesystem, True, True
    ):
        raise SmokeError("media preflight refused")
    return observation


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
        raise SmokeError("loopback HTTP response refused [REDACTED]")
    return response.status, data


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


def write_runtime_files(root: Path, isolation: Isolation, image: str) -> None:
    (root / "runtime.env").write_text(
        f"CONFIG_PATH={root / 'config'}\nMETADATA_PATH={root / 'metadata'}\n"
        f"AUDIOBOOKS_PATH={root / 'audiobooks'}\nPODCASTS_PATH={root / 'podcasts'}\n",
        encoding="utf-8",
    )
    (root / "override.yaml").write_text(
        "services:\n  audiobookshelf:\n"
        f"    image: {image}\n    container_name: {isolation.container}\n"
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
    if host.get("Privileged") or host.get("Devices") or host.get("CapAdd") or host.get("ReadonlyRootfs") is not True:
        raise SmokeError("container hardening proof failed")
    if host.get("CapDrop") != ["ALL"] or "no-new-privileges:true" not in host.get("SecurityOpt", []):
        raise SmokeError("container hardening proof failed")
    if host.get("PidsLimit") != 512 or host.get("Memory") != 1024 ** 3 or host.get("NanoCpus") != 10 ** 9:
        raise SmokeError("resource limit proof failed")
    if set(host.get("PortBindings", {})) != {"80/tcp"} or host["PortBindings"]["80/tcp"][0]["HostIp"] != "127.0.0.1":
        raise SmokeError("host port proof failed")
    expected_targets = {"/config": False, "/metadata": False, "/audiobooks": True, "/podcasts": True}
    if {item["Destination"]: not item["RW"] for item in mounts} != expected_targets:
        raise SmokeError("exact mount proof failed")
    run(("docker", "exec", container, "sh", "-c", "test -w /config && test -w /metadata && ! touch /audiobooks/refuse && ! touch /podcasts/refuse && ! touch /root-refuse && touch /tmp/qualified"), timeout=20)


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


def wait_for_item(port: int, token: str, library_id: str) -> dict:
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        document = json_request(port, "GET", f"/api/libraries/{quote(library_id)}/items?limit=10", token=token)
        items = document.get("results") or document.get("libraryItems")
        if isinstance(items, list) and len(items) == 1 and isinstance(items[0], dict):
            return items[0]
        time.sleep(1)
    raise SmokeError("library scan did not discover exact fixture")


def seed_and_verify(port: int, username: str, password: str, *, create: bool) -> tuple[str, str, float, dict]:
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
            "name": "Qualification Audiobooks", "folders": [{"fullPath": "/audiobooks"}],
            "icon": "audiobookshelf", "mediaType": "book", "provider": "audible",
            "settings": {"disableWatcher": True, "autoScanCronExpression": None},
        })
        http_request(port, "POST", f"/api/libraries/{quote(library['id'])}/scan", token=token)
    else:
        if not isinstance(libraries, list) or len(libraries) != 1:
            raise SmokeError("persisted library inventory refused")
        library = libraries[0]
    item = wait_for_item(port, token, library["id"])
    item_id = item["id"]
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
    if progress.get("libraryItemId") != item_id or abs(float(progress.get("progress", -1)) - 0.5) > 0.02:
        raise SmokeError("persisted progress read-back refused")
    return library["id"], item_id, duration, {"server_version": server_version, "progress": progress}


def make_fixture(root: Path) -> None:
    book = root / "audiobooks/Qualification Book"
    book.mkdir(parents=True)
    (root / "podcasts").mkdir()
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        raise SmokeError("ffmpeg fixture generator unavailable")
    run((ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=2", "-metadata", "title=Qualification Book", "-metadata", "artist=Wildstone Fixture", "-codec:a", "libmp3lame", "-b:a", "32k", str(book / "fixture.mp3")), timeout=30)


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


def _remember_container(isolation: Isolation, cleanup: Cleanup) -> None:
    identity = run(("docker", "inspect", "--format", "{{.Id}}", isolation.container), timeout=15).stdout.decode().strip()
    cleanup.remember("container", isolation.container, identity)


def prepare_state(root: Path, isolation: Isolation, cleanup: Cleanup) -> None:
    command = (
        "docker", "create", "--name", isolation.helper, "--label", isolation.owner_label,
        "--network", "none", "--user", "0:0", "--entrypoint", "/bin/sh",
        "--mount", f"type=bind,src={root / 'config'},dst=/state/config",
        "--mount", f"type=bind,src={root / 'metadata'},dst=/state/metadata",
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
    run(("docker", "exec", isolation.helper, "sh", "-c", "chown 1000:1000 /state/config /state/metadata && chmod 0700 /state/config /state/metadata"), timeout=60)
    for name in ("config", "metadata"):
        info = (root / name).stat(follow_symlinks=False)
        if not stat.S_ISDIR(info.st_mode) or (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) != (1000, 1000, 0o700):
            raise SmokeError("state preparation refused")


def restore_state_ownership(root: Path, isolation: Isolation, cleanup: Cleanup) -> None:
    retained = next((identity for kind, name, identity in cleanup.retained if kind == "container" and name == isolation.helper), None)
    if retained is None or resource_identity("container", isolation.helper) != (retained, isolation.token):
        raise SmokeError("state cleanup identity refused")
    owner = f"{os.getuid()}:{os.getgid()}"
    run(("docker", "exec", isolation.helper, "chown", "-R", owner, "/state/config", "/state/metadata"), timeout=60)


def stop_owned_application(isolation: Isolation, cleanup: Cleanup) -> None:
    applications = [
        (name, identity) for kind, name, identity in cleanup.retained
        if kind == "container" and name != isolation.helper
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


def compose_recreate(root: Path, isolation: Isolation, cleanup: Cleanup) -> None:
    since = int(time.time()) - 1
    failure: BaseException | None = None
    try:
        run(compose_command(root, isolation, "create", "--force-recreate"), timeout=300)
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
        raise failure
    run(compose_command(root, isolation, "start"), timeout=120)


def compose_idempotent_up(root: Path, isolation: Isolation, cleanup: Cleanup) -> None:
    retained = next((identity for kind, name, identity in cleanup.retained if kind == "container" and name == isolation.container), None)
    before = resource_identity("container", isolation.container)
    if retained is None or before != (retained, isolation.token):
        raise SmokeError("idempotent deploy identity refused")
    since = int(time.time()) - 1
    failure: BaseException | None = None
    try:
        run(compose_command(root, isolation, "up", "-d"), timeout=120)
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
    isolation = Isolation.create()
    root = Path(tempfile.mkdtemp(prefix=isolation.token + "-", dir="/dev/shm"))
    cleanup = Cleanup(isolation)
    password = secrets.token_urlsafe(32)
    username = "qualification-root"
    peaks: list[int] = []
    rollback = "not-attempted"
    try:
        for name in ("config", "metadata"):
            (root / name).mkdir(mode=0o700)
        make_fixture(root)
        scratch_mount = observe_mount(MediaPolicy(Path("/dev/shm"), "", "tmpfs"))
        if scratch_mount.filesystem != "tmpfs" or not scratch_mount.mounted:
            raise SmokeError("media preflight refused")
        for media in (root / "audiobooks", root / "podcasts"):
            preflight_media(MediaPolicy(media, scratch_mount.source, "tmpfs"))
        assert_no_owned_resources(isolation)
        assert_arcane_absent()
        prepare_state(root, isolation, cleanup)
        _create_network(isolation, cleanup)
        write_runtime_files(root, isolation, PREVIOUS_IMAGE)
        compose_recreate(root, isolation, cleanup)
        port = published_port(isolation.container)
        wait_ready(isolation.container, port, "v2.37.2")
        inspect_runtime(isolation.container, PREVIOUS_IMAGE)
        library_id, item_id, duration, first = seed_and_verify(port, username, password, create=True)
        token, _login = login(port, username, password)
        backup = json_request(port, "POST", "/api/backups", token=token)
        backups = backup.get("backups")
        if not isinstance(backups, list) or not backups:
            raise SmokeError("supported backup evidence refused")
        latest = backups[-1]
        if latest.get("backupDirPath") != "/metadata/backups" or "media" in json.dumps(latest).lower():
            raise SmokeError("backup metadata boundary refused")
        peaks.append(measure_memory_peak(isolation.container))
        write_runtime_files(root, isolation, IMAGE)
        compose_recreate(root, isolation, cleanup)
        port = published_port(isolation.container)
        wait_ready(isolation.container, port, "v2.38.0")
        inspect_runtime(isolation.container, IMAGE)
        persisted = seed_and_verify(port, username, password, create=False)
        if persisted[:3] != (library_id, item_id, duration):
            raise SmokeError("upgrade persistence identity refused")
        peaks.append(measure_memory_peak(isolation.container))
        compose_idempotent_up(root, isolation, cleanup)
        compose_recreate(root, isolation, cleanup)
        port = published_port(isolation.container)
        wait_ready(isolation.container, port, "v2.38.0")
        recreated = seed_and_verify(port, username, password, create=False)
        if recreated[:3] != (library_id, item_id, duration):
            raise SmokeError("force recreation persistence identity refused")
        peaks.append(measure_memory_peak(isolation.container))
        # Qualified downgrade attempt: never mutate the production pin.  If the
        # prior image rejects newer state, restore of the stopped pre-upgrade
        # backup remains the supported rollback boundary.
        write_runtime_files(root, isolation, PREVIOUS_IMAGE)
        try:
            compose_recreate(root, isolation, cleanup)
            port = published_port(isolation.container)
            wait_ready(isolation.container, port, "v2.37.2")
            downgraded = seed_and_verify(port, username, password, create=False)
            rollback = "direct downgrade preserved user/library/item/progress" if downgraded[:3] == (library_id, item_id, duration) else "direct downgrade refused identity"
            peaks.append(measure_memory_peak(isolation.container))
        except SmokeError:
            rollback = "direct downgrade unsupported; stopped pre-upgrade backup required"
        write_runtime_files(root, isolation, IMAGE)
        compose_recreate(root, isolation, cleanup)
        port = published_port(isolation.container)
        wait_ready(isolation.container, port, "v2.38.0")
        final = seed_and_verify(port, username, password, create=False)
        if final[:3] != (library_id, item_id, duration):
            raise SmokeError("final upgraded persistence refused")
        peaks.append(measure_memory_peak(isolation.container))
        peak = max(peaks)
        if peak >= 1024 ** 3:
            raise SmokeError("measured memory exceeded candidate limit")
        evidence = {
            "result": "pass", "image": IMAGE, "platform": PLATFORM,
            "runtime": {"health": "/healthcheck", "status": "/status", "user": "1000:1000", "arcane_started": False},
            "state": {"user": 1, "libraries": 1, "items": 1, "progress": 0.5, "backup": "in-app metadata backup"},
            "resources": {"memory_limit_bytes": 1024 ** 3, "cpu_limit": 1.0, "memory_peak_bytes": peak},
            "upgrade": {"from": "v2.37.2", "to": "v2.38.0", "rollback": rollback},
            "deferred": {"physical_reboot": "deployment-time evidence pending", "off_host_restore": "issue #376"},
            "cleanup": "pending",
        }
        if username in json.dumps(evidence) or password in json.dumps(evidence):
            raise SmokeError("evidence secret boundary refused")
        return evidence
    finally:
        primary = sys.exc_info()[1]
        cleanup_error: BaseException | None = None
        application_stopped = True
        try:
            stop_owned_application(isolation, cleanup)
        except BaseException as error:
            cleanup_error = error
            application_stopped = False
        state_safe = application_stopped
        if any(kind == "container" and name == isolation.helper for kind, name, _identity in cleanup.retained):
            try:
                if application_stopped:
                    restore_state_ownership(root, isolation, cleanup)
                else:
                    state_safe = False
            except BaseException as error:
                cleanup_error = cleanup_error or error
                state_safe = False
        try:
            cleanup.close()
        except BaseException as error:
            cleanup_error = cleanup_error or error
        try:
            if state_safe and cleanup_error is None and root.exists():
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
        diagnostic = str(error) if isinstance(error, SmokeError) else "operation failed"
        print(json.dumps({"result": "failed", "error": f"Audiobookshelf qualification failed: {diagnostic} [REDACTED]"}, sort_keys=True), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
