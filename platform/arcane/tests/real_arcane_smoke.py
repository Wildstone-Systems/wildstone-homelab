#!/usr/bin/env python3
"""Bounded, isolated real-container qualification for Arcane Manager."""
from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import selectors
import signal
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
from urllib import parse

HERE = Path(__file__).resolve().parent
ARCANE = HERE.parent
REPO = ARCANE.parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from catalog.render import RenderBindings, compose_bind_guard, render_catalog_project
from catalog.schema import CatalogProject

COMPOSE = ARCANE / "compose.yaml"
OWNERSHIP = ARCANE / "ownership.py"
ARCANE_IMAGE = (ARCANE / "image.lock").read_text(encoding="utf-8").strip()
CADDY_IMAGE = "docker.io/library/caddy:2.11.9@sha256:4851e54a46b206517c574821bb5cc67f170d2156041e9fbc4c9193b45e84a75b"
FIXTURE_IMAGE = "docker.io/library/busybox@sha256:66a6306db78bf2dbf3487f293aa8d6990d8e506fdffab9cc43fe422becf886e4"
PLATFORM = "linux/amd64"
OWNER_LABEL = "wildstone.arcane.smoke"
MANAGED_HOST = "catalog-fixture.smoke.invalid"
CUSTOM_HOST = "custom-fixture.smoke.invalid"
MAX_BODY = 1024 * 1024
SAFE_ENV = {
    "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
    "HOME": "/nonexistent",
    "DOCKER_CONFIG": os.environ.get("DOCKER_CONFIG", str(Path.home() / ".docker")),
    "LANG": "C.UTF-8",
    "LC_ALL": "C.UTF-8",
}
SABOTAGE_FLAGS = {
    "--sabotage-divergence": "divergence",
    "--sabotage-custody": "custody",
    "--sabotage-policy": "policy",
    "--sabotage-independence": "independence",
    "--sabotage-persistence": "persistence",
}
EVIDENCE_KEYS = (
    "image", "route", "household_denied", "admin", "managed", "custom",
    "policy", "divergence", "persistence", "independence", "rediscovery", "cleanup",
)
CURRENT_STAGE = "initialization"
CURRENT_ISOLATION = None
CURRENT_ROOT = None


class SmokeError(RuntimeError):
    pass


class Isolation:
    __slots__ = (
        "project", "network", "arcane_container", "caddy_container",
        "managed_container", "custom_container",
    )

    def __init__(self, project: str):
        if not re.fullmatch(r"wildstone-arcane-smoke-[0-9a-f]{16}", project):
            raise SmokeError("invalid isolation name")
        self.project = project
        self.network = project + "-routing"
        self.arcane_container = project + "-arcane"
        self.caddy_container = project + "-caddy"
        self.managed_container = project + "-managed"
        self.custom_container = project + "-local"


    @property
    def containers(self):
        return (
            self.arcane_container, self.caddy_container, self.managed_container,
            self.custom_container,
        )

    @classmethod
    def create(cls):
        return cls("wildstone-arcane-smoke-" + secrets.token_hex(8))


def _process_group_exists(group_id: int) -> bool:
    try:
        os.killpg(group_id, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _terminate_process_group(process, grace=0.5) -> bool:
    """Terminate only the dedicated session/process group created for this child."""
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        return True
    except OSError:
        return False
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        process.poll()
        if not _process_group_exists(process.pid):
            return True
        time.sleep(0.01)
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        return True
    except OSError:
        return False
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        process.poll()
        if not _process_group_exists(process.pid):
            return True
        time.sleep(0.01)
    return False


def _stream_process(argv, *, secret_stdin=None, timeout=120, env=None):
    """Run a child while enforcing capture limits before pipes can fill memory."""
    if not isinstance(argv, (tuple, list)) or not argv or any(
        not isinstance(item, str) or "\0" in item for item in argv
    ) or not isinstance(timeout, (int, float)) or timeout <= 0:
        raise SmokeError("invalid subprocess request")
    if secret_stdin is not None and not isinstance(secret_stdin, bytes):
        raise SmokeError("invalid subprocess request")
    if secret_stdin is not None and len(secret_stdin) > MAX_BODY:
        raise SmokeError("secret input exceeded limit")
    child_env = dict(SAFE_ENV)
    if env:
        child_env.update(env)
    process = None
    selector = selectors.DefaultSelector()
    stdout = bytearray()
    stderr = bytearray()
    input_offset = 0
    failure = None
    try:
        process = subprocess.Popen(
            list(argv), stdin=subprocess.PIPE if secret_stdin is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=child_env, close_fds=True,
            start_new_session=True, bufsize=0,
        )
        for stream, label in ((process.stdout, "stdout"), (process.stderr, "stderr")):
            os.set_blocking(stream.fileno(), False)
            selector.register(stream, selectors.EVENT_READ, label)
        if process.stdin is not None:
            os.set_blocking(process.stdin.fileno(), False)
            selector.register(process.stdin, selectors.EVENT_WRITE, "stdin")
        deadline = time.monotonic() + timeout
        while selector.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                failure = "bounded subprocess timed out"
                break
            for key, _ in selector.select(min(remaining, 0.1)):
                stream, label = key.fileobj, key.data
                if label == "stdin":
                    try:
                        written = os.write(stream.fileno(), secret_stdin[input_offset:input_offset + 65536])
                        input_offset += written
                    except BrokenPipeError:
                        input_offset = len(secret_stdin)
                    if input_offset == len(secret_stdin):
                        selector.unregister(stream)
                        stream.close()
                    continue
                try:
                    chunk = os.read(stream.fileno(), 65536)
                except BlockingIOError:
                    continue
                if not chunk:
                    selector.unregister(stream)
                    stream.close()
                    continue
                target = stdout if label == "stdout" else stderr
                target.extend(chunk)
                if len(target) > MAX_BODY:
                    failure = "subprocess output exceeded limit"
                    break
            if failure:
                break
        if failure is None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                failure = "bounded subprocess timed out"
            else:
                try:
                    process.wait(timeout=remaining)
                except subprocess.TimeoutExpired:
                    failure = "bounded subprocess timed out"
    except OSError:
        failure = "subprocess execution failed"
    finally:
        # start_new_session makes process.pid a private process-group ID. Always
        # retire that group: a successful leader may have orphaned descendants.
        if process is not None and not _terminate_process_group(process):
            failure = failure or "subprocess cleanup failed"
        for key in list(selector.get_map().values()):
            try:
                selector.unregister(key.fileobj)
                key.fileobj.close()
            except (OSError, ValueError, KeyError):
                pass
        selector.close()
        if process is not None:
            try:
                process.wait(timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                failure = failure or "subprocess execution failed"
    if failure:
        raise SmokeError(failure)
    return process.returncode, bytes(stdout)


def run(argv, *, stdin=None, timeout=120, allowed=(0,), capture=True, env=None):
    """Run fixed argv with streaming bounded capture and a replacement environment."""
    code, output = _stream_process(argv, secret_stdin=stdin, timeout=timeout, env=env)
    if code not in allowed:
        raise SmokeError("bounded subprocess failed")
    return output if capture else b""


def run_secret_stdin(argv, secret: bytes, *, timeout=120, allowed=(0,), capture=True, env=None):
    """Run with bounded secret stdin; diagnostics never include child data."""
    code, output = _stream_process(argv, secret_stdin=secret, timeout=timeout, env=env)
    if code not in allowed:
        raise SmokeError("bounded subprocess failed")
    return output if capture else b""


def run_result(argv, *, timeout=120):
    """Return a bounded exit status and stdout for commands with semantic statuses."""
    return _stream_process(argv, timeout=timeout)


def inspect_running_platform(container: str):
    image_id = run(("docker", "inspect", "--format", "{{.Image}}", container), timeout=30).decode().strip()
    raw = run(("docker", "image", "inspect", image_id), timeout=30)
    try:
        rows = json.loads(raw.decode("utf-8", "strict"))
        row = rows[0] if isinstance(rows, list) and len(rows) == 1 else None
        if not isinstance(row, dict) or row.get("Id") != image_id:
            raise ValueError
        platform = row.get("Os") + "/" + row.get("Architecture")
        if platform != PLATFORM:
            raise ValueError
        return image_id, platform
    except Exception:
        raise SmokeError("running Arcane platform proof failed") from None


def write_private(path: Path, payload: bytes | str) -> None:
    data = payload.encode() if isinstance(payload, str) else payload
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
    except OSError:
        raise SmokeError("private file creation failed") from None
    try:
        view = memoryview(data)
        while view:
            written = os.write(descriptor, view)
            view = view[written:]
        os.fsync(descriptor)
    except OSError:
        raise SmokeError("private file write failed") from None
    finally:
        os.close(descriptor)


def validate_isolation_root(root: Path) -> None:
    try:
        if not root.is_absolute() or root == Path("/") or root == Path("/srv/wildstone"):
            raise ValueError
        if root == REPO or REPO in root.parents or root in REPO.parents:
            raise ValueError
        if stat.S_ISLNK(root.lstat().st_mode) or any(root.iterdir()):
            raise ValueError
        resolved = root.resolve(strict=True)
        if resolved != root:
            raise ValueError
        current = Path(root.anchor)
        for component in root.parts[1:]:
            current /= component
            if stat.S_ISLNK(current.lstat().st_mode):
                raise ValueError
        if stat.S_IMODE(root.stat().st_mode) & 0o077:
            raise ValueError
    except (OSError, ValueError):
        raise SmokeError("unsafe isolation root refused") from None


def _fixture_compose(container: str, body: str, project_root: Path, isolation: Isolation,
                     *, project_name="catalog-fixture", response="managed-v1", coupled=False) -> str:
    dependency_definition = f'''\n  routing:
    name: {isolation.network}
    external: true'''
    dependency_health = f"; wget -qO- http://{isolation.arcane_container}:3552/api/health >/dev/null" if coupled else ""
    route_host = MANAGED_HOST if project_name == "catalog-fixture" else CUSTOM_HOST
    state_root = project_root.parent.parent / "application-data" / project_name
    return f'''name: {project_name}
services:
  app:
    image: {FIXTURE_IMAGE}
    container_name: {container}
    command:
      - sh
      - -c
      - test -f /state/sentinel || printf %s {body!r} > /state/sentinel; echo {body!r}; sh -c 'while :; do sleep 3600; done' {body!r} & httpd -f -p 8080 -h /www
    expose:
      - "8080"
    labels:
      {OWNER_LABEL}: {isolation.project}
    volumes:
      - type: bind
        source: {state_root}
        target: /state
        bind:
          create_host_path: false
      - type: bind
        source: {project_root / 'www'}
        target: /www
        read_only: true
        bind:
          create_host_path: false
    networks:
      fixture:
      routing:
        aliases:
          - {route_host}
    healthcheck:
      test:
        - CMD-SHELL
        - 'test "$(wget -qO- http://127.0.0.1:8080/)" = {response}{dependency_health}'
      interval: 2s
      timeout: 2s
      retries: 20
networks:
  fixture:
    name: {container}-network
    labels:
      {OWNER_LABEL}: {isolation.project}{dependency_definition}
'''


def caddy_config(isolation: Isolation) -> str:
    return f'''http://arcane.wildstone.home.arpa {{
  reverse_proxy wildstone-arcane:3552
}}
http://{MANAGED_HOST} {{
  reverse_proxy {MANAGED_HOST}:8080
}}
http://{CUSTOM_HOST} {{
  reverse_proxy {CUSTOM_HOST}:8080
}}
'''


def validate_publication_contract(override: str, managed: str, local: str):
    arcane_section = override.split("  caddy:\n", 1)[0]
    if ("ports:" in arcane_section or "ports:" in managed or "ports:" in local or
            override.count("ports:") != 1 or "127.0.0.1:0:80" not in override):
        raise SmokeError("Caddy-only publication contract failed")
    return True


def _metadata_document(project_name: str, service_id: str, host_id: str,
                       desired_digest: str, project_root: Path, catalog) -> dict:
    return {
        "schema_version": 1,
        "service_id": service_id,
        "project_name": project_name,
        "designated_host": host_id,
        "desired_configuration_sha256": desired_digest,
        "catalog": catalog,
        "routes": [{
            "hostname": project_name + ".smoke.invalid",
            "target_service": "app",
            "target_port": 8080,
            "visibility": "household",
            "homarr": {"label": project_name, "visibility": "household"},
        }],
        "required_mounts": [{
            "source": str(project_root / "www"), "target": "/www",
            "read_only": True, "create_host_path": False,
        }],
        "persistent_storage": [{
            "id": "state", "kind": "bind",
            "source": str(project_root.parent.parent / "application-data" / project_name),
            "target": "/state",
        }],
        "secret_references": [],
        "health_checks": [{"service": "app", "kind": "compose-health"}],
        "recovery": {
            "prerequisites": ["configuration", "secret-custody", "application-data"],
            "restore_order": ["state"], "single_writer": True,
        },
        "backup": {
            "consistency": "stop", "encryption": "required",
            "retention": "operator-policy", "artifacts": ["state"],
        },
        "evidence": {
            "service_id": service_id,
            "configuration_commit": "0" * 40,
            "latest_restore_evidence": None,
        },
    }


def _write_json(path: Path, document: object) -> None:
    path.write_text(json.dumps(document, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")


def _write_rendered_model(project: Path) -> None:
    raw = run(("docker", "compose", "--env-file", str(project / "compose.fixture.env"),
               "-f", str(project / "compose.yaml"), "config", "--format", "json"), timeout=30)
    try:
        model = json.loads(raw.decode("utf-8", "strict"))
    except Exception:
        raise SmokeError("fixture Compose render failed") from None
    try:
        source = (project / "compose.yaml").read_bytes()
        model = compose_bind_guard.preserve_bind_create_host_path(
            compose_bind_guard._validate_compose_source(source), model,
        )
    except Exception:
        raise SmokeError("fixture Compose bind policy failed") from None
    _write_json(project / "compose.rendered.json", model)


def prepare_layout(isolation: Isolation, root: Path, sabotage=None):
    validate_isolation_root(root)
    for path in (
        root / "data", root / "projects", root / "application-data",
        root / "catalog" / "bundled" / "projects", root / "platform" / "arcane",
        root / "secrets", root / "caddy",
    ):
        path.mkdir(parents=True, mode=0o700)

    host_id = "host_0123456789abcdef0123456789abcdef"
    managed_name, custom_name = "catalog-fixture", "custom-fixture"
    managed_service = "svc_0123456789abcdef0123456789abcdef"
    custom_service = "svc_fedcba9876543210fedcba9876543210"
    managed_project = root / "projects" / managed_name
    custom_project = root / "projects" / custom_name
    managed_source = root / "catalog" / "bundled" / "projects" / managed_name
    for project in (managed_source, custom_project):
        project.mkdir(mode=0o700)
        (project / "www").mkdir(mode=0o700)
    (managed_source / "www" / "index.html").write_text("managed-v1\n", encoding="utf-8")
    (custom_project / "www" / "index.html").write_text("custom-v1\n", encoding="utf-8")
    for name in (managed_name, custom_name):
        (root / "application-data" / name).mkdir(mode=0o700)

    managed_compose = _fixture_compose(
        isolation.managed_container, "managed-sentinel", managed_project, isolation,
        coupled=sabotage == "independence",
    )
    (managed_source / "compose.yaml").write_text(managed_compose, encoding="utf-8")
    (managed_source / "compose.fixture.env").write_text("SMOKE_FIXTURE=1\n", encoding="utf-8")
    managed_template = _metadata_document(
        managed_name, "$SERVICE_ID", "$DESIGNATED_HOST", "$DESIRED_CONFIGURATION_SHA256",
        managed_project, {"id": managed_name, "version": "1", "digest": "$CATALOG_PROJECT_DIGEST"},
    )
    managed_template["evidence"]["service_id"] = "$SERVICE_ID"
    _write_json(managed_source / "project.metadata.json", managed_template)
    _write_rendered_model(managed_source)
    catalog_digest = project_digest(managed_source)
    entry = CatalogProject(managed_name, "1", catalog_digest,
                           "projects/" + managed_name, "project.metadata.json")
    _write_json(root / "catalog" / "bundled" / "catalog-v1.json", {
        "schema_version": 1, "catalog_id": "smoke-catalog", "catalog_version": "1",
        "projects": [{
            "catalog_project_id": managed_name,
            "catalog_project_version": "1",
            "catalog_project_digest": catalog_digest,
            "template_root": "projects/" + managed_name,
            "metadata_template": "project.metadata.json",
        }],
    })
    rendered = render_catalog_project(entry, RenderBindings(managed_service, host_id), managed_source)
    managed_project.mkdir(mode=0o700)
    for item in rendered.inventory:
        destination = managed_project / item.path
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(item.content)
        destination.chmod(0o700 if item.executable else 0o600)

    custom_compose = _fixture_compose(
        isolation.custom_container, "custom-sentinel", custom_project, isolation,
        project_name=custom_name, response="custom-v1", coupled=sabotage == "independence",
    )
    (custom_project / "compose.yaml").write_text(custom_compose, encoding="utf-8")
    (custom_project / "compose.fixture.env").write_text("SMOKE_FIXTURE=1\n", encoding="utf-8")
    _write_rendered_model(custom_project)
    custom_digest = project_digest(custom_project)
    _write_json(custom_project / "project.metadata.json", _metadata_document(
        custom_name, custom_service, host_id, custom_digest, custom_project, None,
    ))

    known_hosts = root / "platform" / "arcane" / "known-hosts.json"
    _write_json(known_hosts, {
        "schema_version": 1, "hosts": {host_id: [managed_name, custom_name]},
    })

    encryption = root / "secrets" / "encryption"
    password = root / "secrets" / "admin-password"
    write_private(encryption, secrets.token_urlsafe(48))
    write_private(password, secrets.token_urlsafe(36) + "Aa1!")
    caddyfile = root / "caddy" / "Caddyfile"
    caddyfile.write_text(caddy_config(isolation), encoding="utf-8")
    override = f'''services:
  arcane:
    container_name: {isolation.arcane_container}
    labels:
      {OWNER_LABEL}: {isolation.project}
    networks:
      routing:
        aliases: [wildstone-arcane]
    environment:
      # Explicit known-credential diagnostic override, not the installer handoff.
      ARCANE_DEFAULT_ADMIN_PASSWORD_FILE: /run/secrets/diagnostic_admin_password
      ARCANE_APP_URL: http://arcane.wildstone.home.arpa
      ARCANE_TRUSTED_PROXIES: 0.0.0.0/0
      ARCANE_PROJECTS_DIRECTORY: {root / 'projects'}
      ARCANE_AUTO_UPDATE: {"true" if sabotage == "policy" else "false"}
    volumes: !override
      - type: bind
        source: {password}
        target: /run/secrets/diagnostic_admin_password
        read_only: true
        bind:
          create_host_path: false
      - type: bind
        source: {root / 'data'}
        target: /app/data
        bind:
          create_host_path: false
      - type: bind
        source: /var/run/docker.sock
        target: /var/run/docker.sock
        bind:
          create_host_path: false
      - type: bind
        source: {root / 'projects'}
        target: {root / 'projects'}
        read_only: {"false" if sabotage == "custody" else "true"}
        bind:
          create_host_path: false
  caddy:
    image: {CADDY_IMAGE}
    platform: {PLATFORM}
    container_name: {isolation.caddy_container}
    labels:
      {OWNER_LABEL}: {isolation.project}
    command: ["caddy","run","--config","/etc/caddy/Caddyfile","--adapter","caddyfile"]
    ports: ["127.0.0.1:0:80"]
    volumes:
      - type: bind
        source: {caddyfile}
        target: /etc/caddy/Caddyfile
        read_only: true
        bind:
          create_host_path: false
    networks:
      routing: {{aliases: [arcane.wildstone.home.arpa]}}
networks:
  routing:
    name: {isolation.network}
    external: true
'''
    if sabotage == "persistence":
        persistent = f'''      - type: bind
        source: {root / 'data'}
        target: /app/data
        bind:
          create_host_path: false'''
        ephemeral = '''      - type: tmpfs
        target: /app/data'''
        if override.count(persistent) != 1:
            raise SmokeError("persistence sabotage contract drifted")
        override = override.replace(persistent, ephemeral, 1)
    write_private(root / "override.yaml", override)
    env = {
        "ARCANE_DATA_PATH": str(root / "data"),
        "ARCANE_ENCRYPTION_KEY_FILE": str(encryption),
        "ARCANE_DEFAULT_ADMIN_USERNAME": "arcane-smoke-admin",
        "ARCANE_TRUSTED_PROXIES": "0.0.0.0/0",
        "PUID": str(os.getuid()), "PGID": str(os.getgid()),
        "WILDSTONE_ROUTING_NETWORK": isolation.network,
    }
    write_private(root / "compose.env", "".join(f"{key}={value}\n" for key, value in env.items()))
    run(("git", "init", "-q", str(root)), timeout=30)
    run(("git", "-C", str(root), "add", "projects", "catalog", "platform/arcane/known-hosts.json"), timeout=30)
    run(("git", "-C", str(root), "-c", "user.name=Arcane Smoke", "-c",
         "user.email=arcane-smoke@example.invalid", "commit", "-q", "-m", "fixture"), timeout=30)
    return env


def project_digest(project: Path) -> str:
    entries = []
    for path in sorted(project.rglob("*"), key=lambda value: value.relative_to(project).as_posix().encode()):
        info = path.lstat()
        if stat.S_ISDIR(info.st_mode):
            continue
        if not stat.S_ISREG(info.st_mode):
            raise SmokeError("unsafe fixture project")
        relative = path.relative_to(project).as_posix().encode("utf-8")
        content = path.read_bytes()
        entries.append((relative, bool(info.st_mode & 0o111), content))
    digest = hashlib.sha256()
    for relative, executable, content in entries:
        digest.update(len(relative).to_bytes(4, "big"))
        digest.update(relative)
        digest.update(b"\x01" if executable else b"\x00")
        digest.update(len(content).to_bytes(8, "big"))
        digest.update(hashlib.sha256(content).digest())
    return digest.hexdigest()


def api_request(port: int, method: str, path: str, *, data=None, headers=None, timeout=15):
    """Call only Arcane through the loopback-published Caddy origin."""
    if not isinstance(port, int) or not 1024 < port < 65536:
        raise SmokeError("same-origin API endpoint refused")
    parsed = parse.urlsplit(path)
    if (parsed.scheme or parsed.netloc or not path.startswith("/") or path.startswith("//") or
            parsed.fragment or method not in {"GET", "POST", "PATCH", "DELETE"}):
        raise SmokeError("same-origin API endpoint refused")
    body = None
    request_headers = {"Host": "arcane.wildstone.home.arpa", "Accept": "application/json"}
    request_headers.update(headers or {})
    if data is not None:
        body = data if isinstance(data, bytes) else json.dumps(data, separators=(",", ":")).encode()
        request_headers.setdefault("Content-Type", "application/json")
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        connection.request(method, path, body=body, headers=request_headers)
        response = connection.getresponse()
        raw = response.read(MAX_BODY + 1)
        if len(raw) > MAX_BODY:
            raise SmokeError("API response exceeded limit")
        if 300 <= response.status < 400:
            raise SmokeError("API redirect refused")
        return response.status, dict(response.headers), raw
    except SmokeError:
        raise
    except Exception:
        raise SmokeError("bounded API request failed") from None
    finally:
        try: connection.close()
        except Exception: pass


def _json_object(raw: bytes, label: str):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result: raise ValueError
            result[key] = value
        return result
    try:
        if len(raw) > MAX_BODY: raise ValueError
        value = json.loads(raw.decode("utf-8", "strict"), object_pairs_hook=unique,
                           parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
        if not isinstance(value, dict): raise ValueError
        return value
    except Exception:
        raise SmokeError(label + " response invalid") from None


def login(port: int, username: str, password: str, *, expect_denied=False):
    status, headers, raw = api_request(
        port, "POST", "/api/auth/login", data={"username": username, "password": password}
    )
    cookies = [value for key, value in headers.items() if key.lower() == "set-cookie"]
    document = _json_object(raw, "login") if raw else {}
    if expect_denied:
        sensitive_headers = [
            key for key, value in headers.items()
            if value not in (None, "") and (
                key.lower() in {"authorization", "cookie", "set-cookie"}
                or any(word in key.lower() for word in ("token", "session"))
            )
        ]
        expected_denial = {
            "$schema": "https://arcane.wildstone.home.arpa/api/schemas/ErrorModel.json",
            "title": "Unauthorized",
            "status": 401,
            "detail": "Invalid username or password",
        }
        if status != 401 or sensitive_headers or document != expected_denial:
            raise SmokeError("household credential denial failed")
        return {"denied": True}
    if status != 200:
        raise SmokeError("local administrator login failed")
    data = document.get("data")
    if not isinstance(data, dict):
        raise SmokeError("login response invalid")
    token = data.get("accessToken") or data.get("access_token")
    cookie = "; ".join(item.split(";", 1)[0] for item in cookies)
    if not cookie and not isinstance(token, str):
        raise SmokeError("login session missing")
    headers_out = {"Cookie": cookie} if cookie else {"Authorization": "Bearer " + token}
    return {"denied": False, "headers": headers_out}


def login_ready(port: int, username: str, password: str, *, timeout=120):
    deadline = time.monotonic() + timeout
    while True:
        status, headers, raw = api_request(
            port, "POST", "/api/auth/login", data={"username": username, "password": password}
        )
        cookies = [value for key, value in headers.items() if key.lower() == "set-cookie"]
        document = _json_object(raw, "login") if raw else {}
        if status == 200:
            data = document.get("data")
            token = data.get("accessToken") or data.get("access_token") if isinstance(data, dict) else None
            cookie = "; ".join(item.split(";", 1)[0] for item in cookies)
            if not isinstance(data, dict) or (not cookie and not isinstance(token, str)):
                raise SmokeError("login response invalid")
            return {"denied": False, "headers": {"Cookie": cookie} if cookie else {"Authorization": "Bearer " + token}}
        if status not in {401, 425, 429, 502, 503, 504}:
            raise SmokeError("local administrator login failed")
        huma_error = document.get("status") == status and isinstance(document.get("title"), str)
        arcane_error = set(document) == {"error"} and isinstance(document.get("error"), (str, dict))
        if cookies or not (huma_error or arcane_error):
            raise SmokeError("login readiness response invalid")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise SmokeError("local administrator login readiness deadline exceeded")
        delay = 5 if status == 401 else 10 if status == 429 else 2
        retry_after = next((value for key, value in headers.items() if key.lower() == "retry-after"), None)
        if status == 429 and isinstance(retry_after, str) and retry_after.isdecimal():
            delay = min(30, max(delay, int(retry_after)))
        time.sleep(min(delay, remaining))


def validate_admin_me(document):
    data = document.get("data") if isinstance(document, dict) else None
    permissions = data.get("permissionsByEnv") if isinstance(data, dict) else None
    if data is None or data.get("isGlobalAdmin") is not True or not isinstance(permissions, dict) or not isinstance(permissions.get("global"), list):
        raise SmokeError("global administrator identity proof failed")
    return True


def validate_auth_settings(document):
    rows = document.get("settings") if isinstance(document, dict) else None
    matches = [row for row in rows if isinstance(row, dict) and row.get("key") == "oidcEnabled"] if isinstance(rows, list) else []
    if len(matches) != 1 or matches[0].get("value") not in ("false", False):
        raise SmokeError("OIDC disablement proof failed")
    return True


def pre_login_gate(port: int, isolation: Isolation, root: Path):
    public = read_api(port, "/api/agents/0/settings/public")
    validate_auth_settings(public)
    raw = run(("docker", "inspect", "--format", "{{json .Config.Env}}", isolation.arcane_container), timeout=30)
    try:
        env = json.loads(raw.decode("utf-8", "strict"))
        if not isinstance(env, list) or "ARCANE_OIDC_ENABLED=false" not in env:
            raise ValueError
        if any(isinstance(item, str) and item.startswith("ARCANE_OIDC_") and
               ("ROLE" in item.split("=", 1)[0] or "MAPPING" in item.split("=", 1)[0]) for item in env):
            raise ValueError
    except Exception:
        raise SmokeError("pre-login OIDC contract failed") from None
    denial = login(port, "synthetic-household-owner", secrets.token_urlsafe(24), expect_denied=True)
    return {"denied": denial["denied"], "oidc": False, "role_mapping": False}


def authenticate_with_gate(port: int, isolation: Isolation, root: Path, username: str, password: str):
    global CURRENT_STAGE
    CURRENT_STAGE = "household denial"
    denial = pre_login_gate(port, isolation, root)
    CURRENT_STAGE = "administrator login"
    return login_ready(port, username, password), denial


def docker_ids(filters, kind="container"):
    commands = {
        "container": ("docker", "ps", "-aq"),
        "network": ("docker", "network", "ls", "-q"),
        "volume": ("docker", "volume", "ls", "-q"),
    }
    if kind not in commands:
        raise SmokeError("invalid Docker inventory kind")
    argv = commands[kind]
    for value in filters:
        argv += ("--filter", value)
    return tuple(line for line in run(argv, timeout=30).decode().splitlines() if line)


def _volume_helper(name: str, owner: str, script: str):
    helper = owner + "-volume-id-" + secrets.token_hex(4)
    return ("docker", "run", "--rm", "--name", helper, "--label", OWNER_LABEL + "=" + owner,
            "-i", "-v", name + ":/volume", FIXTURE_IMAGE, "sh", "-c", script)


def _stamp_volume(name: str, owner: str):
    token = secrets.token_bytes(32)
    run_secret_stdin(
        _volume_helper(name, owner, "umask 077; test ! -e /volume/.wildstone-arcane-smoke-instance; cat > /volume/.wildstone-arcane-smoke-instance"),
        token, timeout=60, capture=False,
    )


def _volume_marker_hash(name: str, owner: str):
    code, raw = _stream_process(
        _volume_helper(name, owner, "test -f /volume/.wildstone-arcane-smoke-instance; sha256sum /volume/.wildstone-arcane-smoke-instance"),
        timeout=60,
    )
    if code == 1 and not raw.strip():
        return None
    if code != 0:
        raise SmokeError("Docker volume identity failed")
    digest = raw.decode("ascii", "strict").split(None, 1)[0] if raw else ""
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise SmokeError("Docker volume identity invalid")
    return digest


def resource_snapshot(kind: str, name: str):
    """Return an immutable resource-instance identity and its smoke owner label."""
    formats = {
        "container": '{"identity":{{json .Id}},"labels":{{json .Config.Labels}}}',
        "network": '{"identity":{{json .Id}},"labels":{{json .Labels}}}',
        "volume": '{"created":{{json .CreatedAt}},"mountpoint":{{json .Mountpoint}},"labels":{{json .Labels}}}',
    }
    if kind not in formats or not isinstance(name, str) or not name:
        raise SmokeError("invalid Docker resource identity request")
    code, raw = _stream_process(
        ("docker", kind, "inspect", "--format", formats[kind], name), timeout=30
    )
    if code == 1 and not raw.strip():
        return None
    if code != 0:
        raise SmokeError("Docker resource identity failed")
    document = _json_object(raw, "Docker resource identity")
    labels = document.get("labels")
    owner = labels.get(OWNER_LABEL) if isinstance(labels, dict) else None
    if kind == "volume":
        created, mountpoint = document.get("created"), document.get("mountpoint")
        if not isinstance(created, str) or not created or not isinstance(mountpoint, str) or not mountpoint:
            raise SmokeError("Docker resource identity invalid")
        marker = _volume_marker_hash(name, owner) if isinstance(owner, str) and owner else None
        identity = ("volume-instance:" + marker) if marker else (
            "unowned-volume-metadata:" + hashlib.sha256(
                json.dumps([created, mountpoint], separators=(",", ":")).encode()
            ).hexdigest()
        )
    else:
        identity = document.get("identity")
        if not isinstance(identity, str) or not re.fullmatch(r"[0-9a-f]{64}", identity):
            raise SmokeError("Docker resource identity invalid")
    return identity, owner


class Cleanup:
    def __init__(self, isolation: Isolation, root: Path):
        self.isolation, self.root = isolation, root
        self.owned = {}
        self.retired = set()

    @property
    def names(self):
        return {
            "container": self.isolation.containers,
            "network": (self.isolation.network, self.isolation.managed_container + "-network",
                        self.isolation.custom_container + "-network"),
            "volume": (self.isolation.project + "-managed-state", self.isolation.project + "-custom-state"),
        }

    def record_created(self, kind: str, name: str):
        if kind not in self.names or name not in self.names[kind] or (kind, name) in self.owned:
            raise SmokeError("Docker resource ownership capture refused")
        if kind == "volume":
            _stamp_volume(name, self.isolation.project)
        snapshot = resource_snapshot(kind, name)
        if snapshot is None or snapshot[1] != self.isolation.project:
            raise SmokeError("Docker resource ownership capture failed")
        self.owned[(kind, name)] = snapshot[0]

    def refresh_owned(self, kind: str, name: str):
        if (kind, name) not in self.owned:
            raise SmokeError("Docker resource ownership refresh refused")
        snapshot = resource_snapshot(kind, name)
        if snapshot is None or snapshot[1] != self.isolation.project:
            raise SmokeError("Docker resource ownership refresh failed")
        previous = self.owned[(kind, name)]
        if previous != snapshot[0]:
            self.retired.add(previous)
        self.owned[(kind, name)] = snapshot[0]

    def __enter__(self):
        return self

    def __exit__(self, typ, value, trace):
        failed = False
        unexpected = False
        def attempt(callable_):
            nonlocal failed
            try: callable_()
            except BaseException: failed = True
        owner_filter = "label=" + OWNER_LABEL + "=" + self.isolation.project
        names = self.names
        for kind, values in names.items():
            try:
                for identifier in docker_ids((owner_filter,), kind):
                    snapshot = resource_snapshot(kind, identifier)
                    if snapshot is not None and snapshot[0] not in self.owned.values():
                        if snapshot[0] in self.retired:
                            deadline = time.monotonic() + 15
                            while time.monotonic() < deadline and resource_snapshot(kind, identifier) is not None:
                                time.sleep(0.1)
                            if resource_snapshot(kind, identifier) is not None:
                                unexpected = True
                        else:
                            unexpected = True
            except BaseException:
                failed = True
        # Delete only an invocation-recorded immutable instance that still has
        # this invocation's exact owner label. Unrecorded/mismatched names stay.
        for kind in ("container", "volume", "network"):
            for name in names[kind]:
                try:
                    snapshot = resource_snapshot(kind, name)
                    recorded = self.owned.get((kind, name))
                    if snapshot is None:
                        continue
                    if recorded is None or snapshot != (recorded, self.isolation.project):
                        failed = True
                        continue
                    if kind == "container":
                        run(("docker", "rm", "-f", recorded), timeout=30, allowed=(0, 1), capture=False)
                    elif kind == "network":
                        run(("docker", "network", "rm", recorded), timeout=30, allowed=(0, 1), capture=False)
                    else:
                        run(("docker", "volume", "rm", name), timeout=30, allowed=(0, 1), capture=False)
                except BaseException:
                    failed = True
        attempt(lambda: shutil.rmtree(self.root))
        for kind, values in names.items():
            try:
                for name in values:
                    snapshot = resource_snapshot(kind, name)
                    recorded = self.owned.get((kind, name))
                    if recorded is not None and snapshot == (recorded, self.isolation.project):
                        failed = True
            except BaseException:
                failed = True
        failed = failed or self.root.exists()
        message = "unexpected labeled resource detected" if unexpected else "isolated cleanup verification failed"
        if (failed or unexpected) and typ is None:
            raise SmokeError(message)
        if (failed or unexpected) and value is not None:
            try: value.add_note(message)
            except BaseException: pass
        return False


def create_with_capture(cleanup: Cleanup, resources, operation, *, timeout=10):
    """Capture only new exact-name resources created by one bounded request."""
    resources = tuple(resources)
    if (not resources or len(set(resources)) != len(resources) or
            any(kind not in cleanup.names or name not in cleanup.names[kind] for kind, name in resources)):
        raise SmokeError("Docker creation capture request refused")
    before = {}
    for resource in resources:
        snapshot = resource_snapshot(*resource)
        recorded = cleanup.owned.get(resource)
        if snapshot is not None and snapshot != (recorded, cleanup.isolation.project):
            raise SmokeError("Docker creation name collision refused")
        before[resource] = snapshot
    result = None
    original = None
    try:
        result = operation()
    except BaseException as error:
        original = error
    capture_error = None
    pending = set(resources)
    deadline = time.monotonic() + timeout
    while pending and time.monotonic() < deadline:
        for resource in tuple(pending):
            try:
                snapshot = resource_snapshot(*resource)
                if snapshot is None:
                    continue
                if snapshot[1] != cleanup.isolation.project:
                    raise SmokeError("Docker creation ownership capture failed")
                prior = before[resource]
                if prior is None:
                    if resource in cleanup.owned:
                        cleanup.refresh_owned(*resource)
                    else:
                        cleanup.record_created(*resource)
                elif snapshot != prior:
                    cleanup.refresh_owned(*resource)
                pending.remove(resource)
            except BaseException as error:
                capture_error = error
                pending.remove(resource)
        if pending:
            time.sleep(0.1)
    if original is None and pending:
        capture_error = capture_error or SmokeError("Docker creation identity deadline exceeded")
    if capture_error is not None:
        if original is not None:
            try: original.add_note("Docker creation ownership capture failed")
            except BaseException: pass
        else:
            raise capture_error
    if original is not None:
        raise original
    return result


def compose(isolation: Isolation, root: Path, *arguments, timeout=300, base=COMPOSE):
    return run((
        "docker", "compose", "-p", isolation.project, "--env-file", str(root / "compose.env"),
        "-f", str(base), "-f", str(root / "override.yaml"), *arguments,
    ), timeout=timeout)


def wait_container(name: str, *, healthy=True, timeout=180):
    deadline = time.monotonic() + timeout
    expected = "healthy" if healthy else "running"
    while time.monotonic() < deadline:
        output = run(("docker", "inspect", "--format",
                      "{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}", name),
                     timeout=10, allowed=(0, 1)).decode().strip()
        if output == expected or (not healthy and output == "healthy"):
            return
        if output in {"unhealthy", "exited", "dead"}:
            raise SmokeError("container health failed")
        time.sleep(2)
    raise SmokeError("container health deadline exceeded")


def wait_absent(name: str, *, timeout=60):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not docker_ids(("name=^" + name + "$",)):
            return True
        time.sleep(1)
    raise SmokeError("container removal deadline exceeded")


def caddy_port(isolation: Isolation) -> int:
    raw = run(("docker", "inspect", "--format", "{{json .NetworkSettings.Ports}}",
               isolation.caddy_container), timeout=30)
    document = _json_object(raw, "Caddy port")
    bindings = document.get("80/tcp")
    if not isinstance(bindings, list) or len(bindings) != 1 or not isinstance(bindings[0], dict):
        raise SmokeError("Caddy port mapping invalid")
    binding = bindings[0]
    if binding.get("HostIp") != "127.0.0.1" or not re.fullmatch(r"[1-9][0-9]{3,4}", str(binding.get("HostPort", ""))):
        raise SmokeError("Caddy port mapping invalid")
    port = int(binding["HostPort"])
    if not 1024 < port < 65536:
        raise SmokeError("Caddy port mapping invalid")
    return port


def assert_no_published_ports(container: str):
    raw = run(("docker", "inspect", "--format", "{{json .NetworkSettings.Ports}}", container), timeout=30)
    document = _json_object(raw, "container ports")
    if any(value not in (None, []) for value in document.values()):
        raise SmokeError("non-Caddy published port refused")
    return True


def read_api(port: int, path: str, session=None, *, expected=200):
    status, _, raw = api_request(port, "GET", path, headers=(session or {}).get("headers"))
    if status != expected:
        raise SmokeError("Arcane API proof failed")
    return _json_object(raw, "Arcane API")


def _data(document):
    value = document.get("data")
    return value


def project_by_name(port: int, session, name: str, *, timeout=90):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        document = read_api(port, "/api/agents/0/projects?limit=100", session)
        projects = _data(document)
        if isinstance(projects, list):
            matches = [item for item in projects if isinstance(item, dict) and item.get("name") == name]
            if len(matches) == 1 and isinstance(matches[0].get("id"), str):
                return matches[0]
        time.sleep(2)
    raise SmokeError("Arcane project discovery deadline exceeded")


def project_post(port: int, session, path: str, *, data=None):
    status, _, raw = api_request(port, "POST", path, data={} if data is None else data,
                                 headers=session["headers"], timeout=120)
    if status not in {200, 202}:
        raise SmokeError("Arcane project action failed")
    if len(raw) > MAX_BODY:
        raise SmokeError("Arcane project action response exceeded limit")
    for line in raw.splitlines():
        if not line.strip():
            continue
        frame = _json_object(line, "project action")
        if frame.get("error"):
            raise SmokeError("Arcane project action failed")
    return hashlib.sha256(raw).hexdigest()


def validate_capability_outputs(process_raw, log_raw, networks, volumes, process_sentinel,
                                log_sentinel, network_name, volume_name):
    if process_sentinel.encode() not in process_raw:
        raise SmokeError("Arcane process sentinel missing")
    if log_sentinel.encode() not in log_raw:
        raise SmokeError("Arcane log sentinel missing")
    def named(document, expected):
        data = document.get("data") if isinstance(document, dict) else None
        rows = data.get("items") if isinstance(data, dict) and isinstance(data.get("items"), list) else data
        return isinstance(rows, list) and sum(isinstance(row, dict) and row.get("name") == expected for row in rows) == 1
    if not named(networks, network_name) or not named(volumes, volume_name):
        raise SmokeError("Arcane capability resource identity failed")
    return True


def fixture_body(port: int, host: str) -> bytes:
    if host not in {MANAGED_HOST, CUSTOM_HOST}:
        raise SmokeError("fixture route refused")
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        connection.request("GET", "/", headers={"Host": host, "Accept": "text/plain"})
        response = connection.getresponse(); body = response.read(1025)
        if response.status != 200 or len(body) > 1024:
            raise SmokeError("fixture HTTP response invalid")
        return body
    except SmokeError: raise
    except Exception: raise SmokeError("fixture HTTP request failed") from None
    finally: connection.close()


def assert_fixture_response(port: int, host: str, expected: str):
    if fixture_body(port, host) != expected.encode():
        raise SmokeError("fixture HTTP response mismatch")
    return True


def validate_runtime_rediscovery(*documents):
    if len(documents) != 2: raise SmokeError("Arcane runtime rediscovery failed")
    for document in documents:
        data = document.get("data") if isinstance(document, dict) else None
        services = data.get("runtimeServices") if isinstance(data, dict) else None
        running = [row for row in services or [] if isinstance(row, dict) and isinstance(row.get("status"), str) and row.get("status").lower().startswith("running") and isinstance(row.get("containerId"), str) and row.get("containerId")]
        if not isinstance(services, list) or len(running) != 1:
            raise SmokeError("Arcane runtime rediscovery failed")
    return True


def ownership_status(root: Path):
    code, output = run_result((sys.executable, str(OWNERSHIP), "status", "--repo", str(root),
                               "--catalog", str(root / "catalog" / "bundled" / "catalog-v1.json"),
                               "--known-hosts", str(root / "platform" / "arcane" / "known-hosts.json"),
                               "--host-id", "host_0123456789abcdef0123456789abcdef"), timeout=60)
    report = _json_object(output, "ownership")
    projects = report.get("projects")
    managed = [row for row in projects if isinstance(row, dict) and row.get("name") == "catalog-fixture"] if isinstance(projects, list) else []
    if code != 1 or report.get("result") != "modified" or len(managed) != 1:
        raise SmokeError("managed divergence evidence failed")
    changes = managed[0].get("changes")
    if managed[0].get("state") != "dirty" or changes != [{"path":"projects/catalog-fixture/compose.yaml","status":" M"}]:
        raise SmokeError("managed divergence evidence failed")
    return report


def read_ownership_report(root: Path):
    code, output = run_result((sys.executable, str(OWNERSHIP), "status", "--repo", str(root),
                               "--catalog", str(root / "catalog" / "bundled" / "catalog-v1.json"),
                               "--known-hosts", str(root / "platform" / "arcane" / "known-hosts.json"),
                               "--host-id", "host_0123456789abcdef0123456789abcdef"), timeout=60)
    return code, _json_object(output, "ownership")


def validate_initial_custody(code: int, report):
    failure = "custom project ownership reporter assertion failed"
    projects = report.get("projects") if isinstance(report, dict) else None
    if code != 0 or report.get("result") != "clean" or not isinstance(projects, list) or len(projects) != 2:
        raise SmokeError(failure)
    custom = [row for row in projects if isinstance(row, dict) and row.get("name") == "custom-fixture"]
    managed = [row for row in projects if isinstance(row, dict) and row.get("name") == "catalog-fixture"]
    if len(custom) != 1 or len(managed) != 1:
        raise SmokeError(failure)
    custom_row, managed_row = custom[0], managed[0]
    if not (
        custom_row.get("ownership") == "custom-project"
        and custom_row.get("relative_path") == "projects/custom-fixture"
        and custom_row.get("catalog") is None
        and custom_row.get("designated_host") == "host_0123456789abcdef0123456789abcdef"
        and custom_row.get("state") == "custom"
        and custom_row.get("changes") == []
        and custom_row.get("desired_configuration_sha256") == custom_row.get("observed_sha256")
        and isinstance(custom_row.get("observed_sha256"), str)
        and re.fullmatch(r"[0-9a-f]{64}", custom_row["observed_sha256"])
        and managed_row.get("ownership") == "catalog-project"
        and managed_row.get("relative_path") == "projects/catalog-fixture"
        and managed_row.get("desired_configuration_sha256") == managed_row.get("observed_sha256")
        and isinstance(managed_row.get("catalog"), dict)
        and managed_row.get("designated_host") == "host_0123456789abcdef0123456789abcdef"
        and managed_row.get("state") == "managed"
        and managed_row.get("changes") == []
    ):
        raise SmokeError(failure)
    return custom_row, managed_row


class _SocketBuffer:
    def __init__(self, connection, initial=b""):
        self.connection = connection
        self.buffer = bytearray(initial)

    def exact(self, length: int) -> bytes:
        if not isinstance(length, int) or length < 0 or length > MAX_BODY:
            raise SmokeError("Arcane exec output exceeded limit")
        while len(self.buffer) < length:
            chunk = self.connection.recv(min(65536, length - len(self.buffer)))
            if not chunk:
                raise SmokeError("Arcane exec websocket closed")
            self.buffer.extend(chunk)
            if len(self.buffer) > MAX_BODY:
                raise SmokeError("Arcane exec output exceeded limit")
        result = bytes(self.buffer[:length])
        del self.buffer[:length]
        return result


def _read_http_upgrade(connection, key: str):
    response = bytearray()
    terminator = b"\r\n\r\n"
    while terminator not in response:
        chunk = connection.recv(4096)
        if not chunk:
            raise SmokeError("Arcane exec websocket closed")
        response.extend(chunk)
        marker = response.find(terminator)
        if marker < 0 and len(response) > 16384:
            raise SmokeError("Arcane exec websocket refused")
        if marker > 16384:
            raise SmokeError("Arcane exec websocket refused")
    head, remainder = bytes(response).split(terminator, 1)
    lines = head.split(b"\r\n")
    expected = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest())
    if lines[0] != b"HTTP/1.1 101 Switching Protocols" or not any(
        line.lower() == b"sec-websocket-accept: " + expected.lower() for line in lines[1:]
    ):
        raise SmokeError("Arcane exec websocket refused")
    return _SocketBuffer(connection, remainder)


def _read_ws_frame(reader: _SocketBuffer):
    first = reader.exact(2)
    fin = bool(first[0] & 0x80)
    opcode = first[0] & 0x0F
    if first[0] & 0x70 or first[1] & 0x80:
        raise SmokeError("Arcane exec websocket framing refused")
    length = first[1] & 0x7F
    if length == 126:
        length = int.from_bytes(reader.exact(2), "big")
        if length < 126:
            raise SmokeError("Arcane exec websocket framing refused")
    elif length == 127:
        raw_length = reader.exact(8)
        if raw_length[0] & 0x80:
            raise SmokeError("Arcane exec websocket framing refused")
        length = int.from_bytes(raw_length, "big")
        if length < 65536:
            raise SmokeError("Arcane exec websocket framing refused")
    if length > MAX_BODY or (opcode >= 8 and (not fin or length > 125)):
        raise SmokeError("Arcane exec output exceeded limit")
    return fin, opcode, reader.exact(length)


def _send_ws_frame(connection, opcode: int, payload: bytes):
    mask = secrets.token_bytes(4)
    length = len(payload)
    if length < 126:
        header = bytes([0x80 | opcode, 0x80 | length])
    elif length < 65536:
        header = bytes([0x80 | opcode, 0x80 | 126]) + length.to_bytes(2, "big")
    else:
        raise SmokeError("Arcane exec input exceeded limit")
    masked = bytes(value ^ mask[index % 4] for index, value in enumerate(payload))
    connection.sendall(header + mask + masked)


def arcane_exec_probe(port: int, session, container_id: str):
    if not re.fullmatch(r"[0-9a-f]{64}", container_id):
        raise SmokeError("Arcane exec websocket refused")
    key = base64.b64encode(secrets.token_bytes(16)).decode("ascii")
    path = f"/api/agents/0/ws/containers/{container_id}/terminal?shell=%2Fbin%2Fsh&cols=80&rows=24"
    auth_lines = "".join(f"{name}: {value}\r\n" for name, value in session.get("headers", {}).items())
    request = (
        f"GET {path} HTTP/1.1\r\nHost: arcane.wildstone.home.arpa\r\n"
        "Upgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Version: 13\r\n"
        f"Sec-WebSocket-Key: {key}\r\n{auth_lines}\r\n"
    ).encode("ascii")
    connection = None
    try:
        connection = socket.create_connection(("127.0.0.1", port), timeout=15)
        connection.settimeout(15)
        connection.sendall(request)
        reader = _read_http_upgrade(connection, key)
        _send_ws_frame(connection, 2, b"printf arcane-exec-ok; exit\n")
        output = bytearray()
        fragmented = False
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            fin, opcode, payload = _read_ws_frame(reader)
            if opcode in {1, 2}:
                if fragmented:
                    raise SmokeError("Arcane exec websocket framing refused")
                fragmented = not fin
                output.extend(payload)
            elif opcode == 0:
                if not fragmented:
                    raise SmokeError("Arcane exec websocket framing refused")
                output.extend(payload)
                fragmented = not fin
            elif opcode == 9:
                _send_ws_frame(connection, 10, payload)
                continue
            elif opcode == 10:
                continue
            elif opcode == 8:
                break
            else:
                raise SmokeError("Arcane exec websocket framing refused")
            if len(output) > MAX_BODY:
                raise SmokeError("Arcane exec output exceeded limit")
            if b"arcane-exec-ok" in output:
                _send_ws_frame(connection, 8, b"\x03\xe8")
                return True
        raise SmokeError("Arcane exec sentinel missing")
    except SmokeError:
        raise
    except Exception:
        raise SmokeError("Arcane exec websocket refused") from None
    finally:
        if connection is not None:
            try: connection.close()
            except Exception: pass


def sentinel_hash(container: str):
    raw = run(("docker", "exec", container, "cat", "/state/sentinel"), timeout=30)
    return hashlib.sha256(raw).hexdigest()


def execute(sabotage=None):
    global CURRENT_STAGE, CURRENT_ISOLATION, CURRENT_ROOT
    isolation = Isolation.create()
    root = Path(tempfile.mkdtemp(prefix=isolation.project + "-", dir=os.environ.get("TMPDIR")))
    os.chmod(root, 0o700)
    CURRENT_ISOLATION, CURRENT_ROOT = isolation, root
    evidence = {}
    with Cleanup(isolation, root) as cleanup:
        CURRENT_STAGE = "preparation"
        prepare_layout(isolation, root, sabotage)
        CURRENT_STAGE = "network creation"
        create_with_capture(cleanup, (("network", isolation.network),), lambda: run(
            ("docker", "network", "create", "--label", "wildstone.arcane.smoke=" + isolation.project,
             isolation.network), timeout=30))
        CURRENT_STAGE = "Arcane and Caddy start"
        create_with_capture(cleanup,
                            (("container", isolation.arcane_container),
                             ("container", isolation.caddy_container)),
                            lambda: compose(isolation, root, "up", "-d", "arcane", "caddy"))
        CURRENT_STAGE = "Arcane health"
        wait_container(isolation.arcane_container)
        wait_container(isolation.caddy_container, healthy=False)
        port = caddy_port(isolation)
        mounts = _json_object(run(("docker", "inspect", "--format", "{\"ports\":{{json .NetworkSettings.Ports}},\"image\":{{json .Image}}}", isolation.arcane_container), timeout=30), "Arcane inspect")
        port_map = mounts.get("ports")
        if not isinstance(port_map, dict) or any(value not in (None, []) for value in port_map.values()):
            raise SmokeError("Arcane published port refused")
        mount_rows = _json_object(run(("docker", "inspect", "--format", "{\"mounts\":{{json .Mounts}}}",
                                       isolation.arcane_container), timeout=30), "Arcane mounts").get("mounts")
        project_mounts = [row for row in mount_rows or [] if isinstance(row, dict)
                          and row.get("Source") == str(root / "projects")
                          and row.get("Destination") == str(root / "projects")]
        if len(project_mounts) != 1 or project_mounts[0].get("RW") is not False:
            raise SmokeError("canonical project mount is not read-only")
        image_id, observed_platform = inspect_running_platform(isolation.arcane_container)
        expected_id = run(("docker", "image", "inspect", "--format", "{{.Id}}", ARCANE_IMAGE), timeout=30).decode().strip()
        if image_id != expected_id:
            raise SmokeError("Arcane image digest proof failed")
        evidence["image"] = {"platform": observed_platform, "digest": ARCANE_IMAGE.rsplit("@", 1)[1], "id": image_id,
                             "observed": True}
        CURRENT_STAGE = "Caddy route"
        status, _, _ = api_request(port, "GET", "/api/openapi.json")
        if status != 200:
            raise SmokeError("Caddy-only route failed")
        evidence["route"] = {"caddy_loopback": True, "arcane_ports": 0, "fixture_ports": 0,
                             "fixture_hosts": 2, "single_published_entrypoint": True}
        password = (root / "secrets" / "admin-password").read_text(encoding="utf-8")
        session, denial = authenticate_with_gate(port, isolation, root, "arcane-smoke-admin", password)
        evidence["household_denied"] = {"denied": denial["denied"], "session": False,
                                        "oidc": denial["oidc"], "role_mapping": denial["role_mapping"]}
        me = read_api(port, "/api/auth/me", session)
        validate_admin_me(me)
        auth_settings = read_api(port, "/api/settings/authentication", session)
        validate_auth_settings(auth_settings)
        evidence["admin"] = {"login": True, "is_global_admin": True, "global_permissions": True}
        CURRENT_STAGE = "OpenAPI qualification"
        openapi = read_api(port, "/api/openapi.json")
        paths = openapi.get("paths")
        if not isinstance(paths, dict) or "/agents/{id}/projects" not in paths:
            raise SmokeError("Arcane OpenAPI project surface missing")
        CURRENT_STAGE = "managed project discovery"
        managed = project_by_name(port, session, "catalog-fixture")
        managed_id = managed["id"]
        CURRENT_STAGE = "managed deploy"
        managed_volume = isolation.project + "-managed-state"
        create_with_capture(cleanup, (("volume", managed_volume),), lambda: run(
            ("docker", "volume", "create", "--label", OWNER_LABEL + "=" + isolation.project,
             managed_volume), timeout=30))
        managed_resources = (("container", isolation.managed_container),
                             ("network", isolation.managed_container + "-network"))
        create_with_capture(cleanup, managed_resources, lambda: project_post(
            port, session, f"/api/agents/0/projects/{managed_id}/deploy?action=up"))
        wait_container(isolation.managed_container)
        assert_no_published_ports(isolation.managed_container)
        assert_fixture_response(port, MANAGED_HOST, "managed-v1\n")
        CURRENT_STAGE = "managed down"
        project_post(port, session, f"/api/agents/0/projects/{managed_id}?action=down")
        wait_absent(isolation.managed_container)
        CURRENT_STAGE = "managed up"
        create_with_capture(cleanup, managed_resources, lambda: project_post(
            port, session, f"/api/agents/0/projects/{managed_id}/deploy?action=up"))
        wait_container(isolation.managed_container)
        CURRENT_STAGE = "managed redeploy"
        create_with_capture(cleanup, managed_resources, lambda: project_post(
            port, session, f"/api/agents/0/projects/{managed_id}/deploy?action=redeploy"))
        wait_container(isolation.managed_container)
        assert_no_published_ports(isolation.managed_container)
        assert_fixture_response(port, MANAGED_HOST, "managed-v1\n")
        container_id = run(("docker", "inspect", "--format", "{{.Id}}", isolation.managed_container), timeout=30).decode().strip()
        arcane_exec_probe(port, session, container_id)
        process_status, _, process_raw = api_request(port, "GET", f"/api/agents/0/containers/{container_id}/processes", headers=session["headers"])
        log_status, _, log_raw = api_request(port, "GET", f"/api/agents/0/containers/{container_id}/logs/download", headers=session["headers"])
        networks = read_api(port, "/api/agents/0/networks?limit=100", session)
        volumes = read_api(port, "/api/agents/0/volumes?limit=100", session)
        if process_status != 200 or log_status != 200:
            raise SmokeError("Arcane administrator capability proof failed")
        validate_capability_outputs(process_raw, log_raw, networks, volumes,
                                    "managed-sentinel", "managed-sentinel",
                                    isolation.managed_container + "-network", isolation.project + "-managed-state")
        evidence["managed"] = {
            "discovered": True, "deploy": True, "down_removed": True, "up": True, "redeploy": True,
            "logs": True, "process_probe": True, "exec_probe": True,
            "network_named": True, "volume_named": True, "http_v1": True,
        }
        CURRENT_STAGE = "custom project discovery"
        custom = project_by_name(port, session, "custom-fixture")
        custom_id = custom["id"]
        custom_volume = isolation.project + "-custom-state"
        create_with_capture(cleanup, (("volume", custom_volume),), lambda: run(
            ("docker", "volume", "create", "--label", OWNER_LABEL + "=" + isolation.project,
             custom_volume), timeout=30))
        custom_resources = (("container", isolation.custom_container),
                            ("network", isolation.custom_container + "-network"))
        create_with_capture(cleanup, custom_resources, lambda: project_post(
            port, session, f"/api/agents/0/projects/{custom_id}/deploy?action=up"))
        wait_container(isolation.custom_container)
        assert_no_published_ports(isolation.custom_container)
        assert_fixture_response(port, CUSTOM_HOST, "custom-v1\n")
        CURRENT_STAGE = "unified custody ownership"
        custom_ownership, managed_ownership = validate_initial_custody(*read_ownership_report(root))
        if not (root / "projects" / "custom-fixture" / "compose.yaml").is_file():
            raise SmokeError("canonical custom project missing")
        git_status = run(("git", "-C", str(root), "status", "--porcelain", "--", "projects"), timeout=30)
        if git_status:
            raise SmokeError("canonical project Git changed before divergence")
        evidence["custom"] = {"discovered": True, "deployed": True, "http": True,
                              "ownership": custom_ownership["ownership"], "state": custom_ownership["state"]}
        evidence["managed"]["custody_state"] = managed_ownership["state"]
        CURRENT_STAGE = "update and Git Sync policy"
        repositories = _data(read_api(port, "/api/gitops/repositories?limit=100", session))
        syncs = _data(read_api(port, "/api/agents/0/gitops/syncs?limit=100", session))
        settings = read_api(port, "/api/agents/0/settings", session)
        setting_rows = settings.get("settings")
        auto_rows = [row for row in setting_rows if isinstance(row, dict) and row.get("key") == "autoUpdate"] if isinstance(setting_rows, list) else []
        auto_ok = (len(auto_rows) == 1 and auto_rows[0].get("value") == "false" and
                   auto_rows[0].get("source") == "env" and auto_rows[0].get("locked") is True)
        if repositories != [] or syncs != [] or not auto_ok:
            raise SmokeError("update and Git Sync policy failed")
        evidence["policy"] = {"auto_update": False, "git_repositories": 0, "git_syncs": 0}
        CURRENT_STAGE = "managed divergence"
        managed_path = root / "projects" / "catalog-fixture" / "compose.yaml"
        git_head_before = run(("git", "-C", str(root), "rev-parse", "HEAD"), timeout=30)
        git_index_before = run(("git", "-C", str(root), "write-tree"), timeout=30)
        if run(("git", "-C", str(root), "status", "--porcelain", "--", "projects"), timeout=30):
            raise SmokeError("managed Git precondition failed")
        original_managed = managed_path.read_bytes()
        edited_managed = original_managed.replace(b"interval: 2s", b"interval: 3s", 1)
        if edited_managed == original_managed:
            raise SmokeError("managed edit fixture drifted")
        managed_path.write_bytes(edited_managed)
        expected_worktree = b" M projects/catalog-fixture/compose.yaml\n"
        if (run(("git", "-C", str(root), "rev-parse", "HEAD"), timeout=30) != git_head_before or
                run(("git", "-C", str(root), "write-tree"), timeout=30) != git_index_before or
                run(("git", "-C", str(root), "status", "--porcelain", "--", "projects"), timeout=30) != expected_worktree):
            raise SmokeError("managed Git divergence proof failed")
        report = {"result": "clean", "projects": []} if sabotage == "divergence" else ownership_status(root)
        managed_records = [record for record in report.get("projects", [])
                           if isinstance(record, dict) and record.get("name") == "catalog-fixture"]
        if report.get("result") != "modified" or len(managed_records) != 1 or managed_records[0].get("state") != "dirty":
            raise SmokeError("managed divergence evidence failed")
        changes = managed_records[0].get("changes")
        if not isinstance(changes, list) or not changes or any(set(change) != {"path", "status"} for change in changes):
            raise SmokeError("managed divergence evidence failed")
        edited_hash = hashlib.sha256(edited_managed).hexdigest()
        evidence["divergence"] = {"result": "modified", "state": "dirty", "changes": len(changes),
                                  "compose_sha256": edited_hash, "content_redacted": True}
        CURRENT_STAGE = "Arcane recreation persistence"
        db_files = [path for path in (root / "data").rglob("*") if path.is_file() and path.suffix in {".db", ".sqlite", ".sqlite3"}]
        if not db_files:
            raise SmokeError("Arcane data persistence evidence missing")
        db_identity = sorted((path.relative_to(root / "data").as_posix(), path.stat().st_ino) for path in db_files)
        create_with_capture(cleanup, (("container", isolation.arcane_container),), lambda: compose(
            isolation, root, "up", "-d", "--force-recreate", "arcane"))
        wait_container(isolation.arcane_container)
        if managed_path.read_bytes() != edited_managed:
            raise SmokeError("managed edit was silently reset")
        if ownership_status(root).get("result") != "modified":
            raise SmokeError("managed divergence lost after recreation")
        if (run(("git", "-C", str(root), "rev-parse", "HEAD"), timeout=30) != git_head_before or
                run(("git", "-C", str(root), "write-tree"), timeout=30) != git_index_before or
                run(("git", "-C", str(root), "status", "--porcelain", "--", "projects"), timeout=30) != expected_worktree):
            raise SmokeError("managed Git changed across recreation")
        session = login_ready(port, "arcane-smoke-admin", password)
        if (_data(read_api(port, "/api/gitops/repositories?limit=100", session)) != [] or
                _data(read_api(port, "/api/agents/0/gitops/syncs?limit=100", session)) != []):
            raise SmokeError("Git Sync policy changed across recreation")
        after_db = sorted((path.relative_to(root / "data").as_posix(), path.stat().st_ino) for path in db_files if path.exists())
        if db_identity != after_db:
            raise SmokeError("Arcane data persistence evidence failed")
        project_by_name(port, session, "catalog-fixture")
        project_by_name(port, session, "custom-fixture")
        evidence["persistence"] = {"login": True, "data_mount": True, "db_identity_stable": True,
                                   "managed_edit_retained": True}
        CURRENT_STAGE = "manager-stop independence"
        managed_sentinel = sentinel_hash(isolation.managed_container)
        custom_sentinel = sentinel_hash(isolation.custom_container)
        run(("docker", "stop", "--time", "10", isolation.arcane_container), timeout=30, capture=False)
        time.sleep(5)
        wait_container(isolation.managed_container)
        wait_container(isolation.custom_container)
        assert_fixture_response(port, MANAGED_HOST, "managed-v1\n")
        assert_fixture_response(port, CUSTOM_HOST, "custom-v1\n")
        direct = ("docker", "compose", "-f", str(managed_path))
        run(direct + ("ps",), timeout=30)
        create_with_capture(cleanup, (("container", isolation.managed_container),),
                            lambda: run(direct + ("restart", "app"), timeout=60))
        wait_container(isolation.managed_container)
        assert_no_published_ports(isolation.managed_container)
        assert_fixture_response(port, MANAGED_HOST, "managed-v1\n")
        if sentinel_hash(isolation.managed_container) != managed_sentinel or sentinel_hash(isolation.custom_container) != custom_sentinel:
            raise SmokeError("fixture state persistence failed")
        evidence["independence"] = {"manager_stopped": True, "apps_healthy": 2, "apps_reachable": 2,
                                    "direct_compose": True, "volume_sentinels": True}
        CURRENT_STAGE = "Arcane rediscovery"
        run(("docker", "start", isolation.arcane_container), timeout=30, capture=False)
        wait_container(isolation.arcane_container)
        session = login_ready(port, "arcane-smoke-admin", password)
        rediscovered = [project_by_name(port, session, name)["id"] for name in ("catalog-fixture", "custom-fixture")]
        runtime_documents = [read_api(port, f"/api/agents/0/projects/{project_id}/runtime", session)
                             for project_id in rediscovered]
        validate_runtime_rediscovery(*runtime_documents)
        if len(set(rediscovered)) != 2 or managed_path.read_bytes() != edited_managed:
            raise SmokeError("Arcane rediscovery failed")
        evidence["rediscovery"] = {"projects": 2, "running_services": 2, "api_runtime": True,
                                   "definitions_unchanged": True}
    evidence["cleanup"] = {"verified": True, "project": isolation.project,
                           "containers": len(isolation.containers), "networks": 3, "volumes": 2,
                           "ownership_label": True,
                           "temp_root_absent": True}
    return evidence


def main(argv=None):
    global CURRENT_STAGE
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) > 1 or (argv and argv[0] not in SABOTAGE_FLAGS):
        print(json.dumps({"status": "error", "message": "invalid command line"}, separators=(",", ":")))
        return 2
    sabotage = SABOTAGE_FLAGS.get(argv[0]) if argv else None
    try:
        evidence = execute(sabotage)
    except SmokeError as error:
        print(json.dumps({"status":"error", "stage":CURRENT_STAGE, "message":str(error)}, sort_keys=True, separators=(",", ":")))
        return 1
    except BaseException:
        print(json.dumps({"status":"error", "stage":CURRENT_STAGE, "message":"Arcane smoke failed"}, sort_keys=True, separators=(",", ":")))
        return 1
    print(json.dumps({"status":"ok", "evidence":evidence}, sort_keys=True, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
