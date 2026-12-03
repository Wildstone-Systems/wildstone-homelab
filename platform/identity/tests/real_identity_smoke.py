#!/usr/bin/env python3
"""Destructive-only-to-isolation identity/OIDC qualification smoke.

The browser is Selenium standalone Chromium 4.27.0-20250101, qualified for
linux/amd64 by its immutable platform manifest digest below.  This driver uses
only the public W3C WebDriver HTTP protocol and Python's standard library.
"""
from __future__ import annotations

import base64
import contextlib
import fcntl
import hashlib
import hmac
import http.client
import ipaddress
import json
import os
import pty
from pathlib import Path
import re
import secrets
import shutil
import socket
import select
import ssl
import stat
import struct
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
from urllib import error, parse, request

HERE = Path(__file__).resolve().parent
IDENTITY = HERE.parent
REPO = IDENTITY.parents[1]
sys.path.insert(0, str(IDENTITY))
import first_owner  # noqa: E402

LLDAP_IMAGE = "docker.io/lldap/lldap:v0.6.3@sha256:90b849059c42ed8f92b95624ae71e38ca137a994736c68fb25dd167f2bbc9808"
AUTHELIA_IMAGE = "docker.io/authelia/authelia:4.39.28@sha256:a9931f4443882fcc43bc368bffd40b51ff1867045d46c8dc2e87fb2b03a32178"
CADDY_IMAGE = "docker.io/library/caddy:2.11.9@sha256:4851e54a46b206517c574821bb5cc67f170d2156041e9fbc4c9193b45e84a75b"
BROWSER_IMAGE = "docker.io/selenium/standalone-chromium:4.27.0-20250101@sha256:0141009c46764bf8fd4a5235d3a948904285080003feda0d8d13baa9a9b94299"
BROWSER_PLATFORM = "linux/amd64"
MAX_BODY = 1024 * 1024
SAFE_ENV = {"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "HOME": "/nonexistent", "DOCKER_CONFIG": os.environ.get("DOCKER_CONFIG", str(Path.home() / ".docker"))}
CURRENT_STAGE = "initialization"
CURRENT_ISOLATION = None
CURRENT_TEMP = None
STORAGE_PROBE_SCRIPT = r'''set -eu
root=$1
sentinel="$root/.wildstone-persistence-sentinel"
database="$root/db.sqlite3"
if [ "$2" = initialize ]; then
  umask 077
  printf %s 'wildstone-authelia-storage-v1' > "$sentinel"
  chmod 0600 "$sentinel"
fi
test -f "$sentinel"
test "$(stat -c %a "$sentinel")" = 600
test "$(cat "$sentinel")" = 'wildstone-authelia-storage-v1'
test "$(sha256sum "$sentinel" | cut -d ' ' -f 1)" = '19168771d43c11a0fbe013cb6d3dff1d4c84dd8788fe41fa63479450880a3e7e'
test -f "$database"
test -s "$database"
'''


class SmokeError(RuntimeError):
    pass


class Isolation:
    __slots__ = ("project", "network", "identity_network", "lldap_container", "authelia_container", "caddy_container", "browser_container", "digest_container", "cleanup_container")

    def __init__(self, project: str):
        self.project = project
        self.network = project + "-routing"
        self.identity_network = project + "_identity"
        self.lldap_container = project + "-lldap"
        self.authelia_container = project + "-authelia"
        self.caddy_container = project + "-caddy"
        self.browser_container = project + "-browser"
        self.digest_container = project + "-digest"
        self.cleanup_container = project + "-cleanup"

    @classmethod
    def create(cls):
        return cls("wildstone-identity-smoke-" + secrets.token_hex(8))


def allocate_loopback_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def run(argv, *, stdin=None, timeout=120, allowed=(0,), capture=True):
    """Run bounded fixed argv with a minimal non-sensitive environment."""
    if not isinstance(argv, (tuple, list)) or not argv or any(not isinstance(x, str) or "\x00" in x for x in argv):
        raise SmokeError("invalid subprocess request")
    try:
        result = subprocess.run(list(argv), input=stdin, stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
                                stderr=subprocess.PIPE, timeout=timeout, env=SAFE_ENV, close_fds=True)
    except subprocess.TimeoutExpired:
        raise SmokeError("bounded subprocess timed out") from None
    except OSError:
        raise SmokeError("subprocess execution failed") from None
    if result.returncode not in allowed:
        raise SmokeError("bounded subprocess failed")
    return result.stdout


def run_helper_container(name: str, create_args: tuple[str, ...], *, timeout=60) -> None:
    """Create, start, and unconditionally remove one exact-named helper."""
    failed = cleanup_failed = False
    try:
        run(("docker", "create", "--name", name) + create_args, timeout=timeout)
        run(("docker", "start", "-a", name), timeout=timeout, capture=False)
    except SmokeError:
        failed = True
    finally:
        try:
            run(("docker", "rm", "-f", name), timeout=30, allowed=(0, 1), capture=False)
        except SmokeError:
            cleanup_failed = True
    if failed:
        raise SmokeError("helper container failed") from None
    if cleanup_failed:
        raise SmokeError("helper container cleanup failed") from None


def _run_storage_content_probe(prefix: tuple[str, ...], storage_root: str, *, initialize: bool):
    mode = "initialize" if initialize else "verify"
    try:
        run(prefix + ("/bin/sh", "-c", STORAGE_PROBE_SCRIPT, "storage-probe", storage_root, mode),
            timeout=30, capture=False)
    except SmokeError:
        raise SmokeError("Authelia storage content proof failed") from None
    return {
        "sentinel_content_verified": True,
        "sentinel_hash_verified": True,
        "sentinel_mode_0600": True,
        "database_exists": True,
        "database_nonempty": True,
    }


def probe_authelia_storage_content(isolation: Isolation, *, initialize: bool):
    return _run_storage_content_probe(
        ("docker", "exec", isolation.authelia_container),
        "/var/lib/authelia",
        initialize=initialize,
    )


def write_private(path: Path, data: bytes | str) -> None:
    payload = data.encode() if isinstance(data, str) else data
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600)
    try:
        os.write(fd, payload)
    finally:
        os.close(fd)


def generate_client_digest(password: str, isolation: Isolation, *, force_failure=False) -> bytes:
    """Feed the exact-named pinned Authelia helper through a hidden-input terminal."""
    master = slave = -1
    process = None
    output = bytearray()
    entrypoint = "/bin/false" if force_failure else "/app/authelia"
    try:
        run(("docker", "create", "--name", isolation.digest_container,
             "--label", "wildstone.identity.smoke=" + isolation.project, "-i", "-t",
             "--platform", "linux/amd64", "--entrypoint", entrypoint,
             AUTHELIA_IMAGE, "crypto", "hash", "generate", "argon2", "--no-confirm",
             "--profile", "low-memory"), timeout=60)
        master, slave = pty.openpty()
        fcntl.ioctl(slave, __import__("termios").TIOCSWINSZ, struct.pack("HHHH", 24, 120, 0, 0))
        process = subprocess.Popen(
            ["docker", "start", "-ai", isolation.digest_container],
            stdin=slave, stdout=slave, stderr=slave, env=SAFE_ENV, close_fds=True,
        )
        os.close(slave); slave = -1
        deadline = time.monotonic() + 180
        sent = False
        while time.monotonic() < deadline:
            ready, _, _ = select.select([master], [], [], 1)
            if ready:
                try: chunk = os.read(master, 4096)
                except OSError: chunk = b""
                if not chunk: break
                output.extend(chunk)
                if len(output) > 65536: raise SmokeError("client digest output exceeds limit")
                normalized = output.replace(b"\r", b"").replace(b"\n", b"")
                if not sent and b"Password" in normalized:
                    os.write(master, password.encode() + b"\r"); sent = True
            if process.poll() is not None: break
        if process.poll() is None:
            process.kill(); process.wait(timeout=5); raise SmokeError("client digest generation timed out")
        if process.returncode != 0 or not sent: raise SmokeError("client digest generation failed")
        matches = re.findall(rb"\$argon2id\$[^\s\r\n]+", output)
        if len(matches) != 1 or password.encode() in output: raise SmokeError("client digest generation failed")
        return matches[0] + b"\n"
    finally:
        primary_active = sys.exc_info()[0] is not None
        if process is not None and process.poll() is None:
            process.kill()
            try: process.wait(timeout=5)
            except subprocess.TimeoutExpired: pass
        if slave >= 0: os.close(slave)
        if master >= 0: os.close(master)
        try:
            run(("docker", "rm", "-f", isolation.digest_container), timeout=30,
                allowed=(0, 1), capture=False)
        except SmokeError:
            if not primary_active:
                raise SmokeError("client digest cleanup failed") from None


def json_request(url: str, *, method="GET", data=None, headers=None, timeout=10, redirects=False, connect_ip=None):
    parsed = parse.urlsplit(url)
    try:
        address = ipaddress.ip_address(parsed.hostname or "")
    except ValueError:
        if parsed.hostname not in {"auth.wildstone.home.arpa", "wildstone.home.arpa"}:
            raise SmokeError("non-local HTTP endpoint refused") from None
    else:
        if not (address.is_loopback or address.is_private):
            raise SmokeError("non-local HTTP endpoint refused")
    class NoRedirect(request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, hdrs, newurl):
            return super().redirect_request(req, fp, code, msg, hdrs, newurl) if redirects else None
    opener = request.build_opener(request.ProxyHandler({}), NoRedirect(), request.HTTPSHandler(context=ssl._create_unverified_context()))
    body = None if data is None else (data if isinstance(data, bytes) else json.dumps(data, separators=(",", ":")).encode())
    req = request.Request(url, data=body, headers=headers or {}, method=method)
    original_getaddrinfo = socket.getaddrinfo
    if connect_ip is not None:
        try:
            target = ipaddress.ip_address(connect_ip)
        except ValueError:
            raise SmokeError("non-local HTTP endpoint refused") from None
        if target.is_global:
            raise SmokeError("non-local HTTP endpoint refused")
        def isolated_getaddrinfo(host, port, *args, **kwargs):
            if host == parsed.hostname:
                host = connect_ip
            return original_getaddrinfo(host, port, *args, **kwargs)
        socket.getaddrinfo = isolated_getaddrinfo
    try:
        response = opener.open(req, timeout=timeout)
    except error.HTTPError as exc:
        if 300 <= exc.code < 400 and not redirects:
            return exc.code, dict(exc.headers), b""
        raise SmokeError("bounded HTTP request failed") from None
    except Exception:
        raise SmokeError("bounded HTTP request failed") from None
    finally:
        socket.getaddrinfo = original_getaddrinfo
    with response:
        raw = response.read(MAX_BODY + 1)
        if len(raw) > MAX_BODY:
            raise SmokeError("HTTP response exceeds limit")
        return response.status, dict(response.headers), raw


def docker_ids(filters: tuple[str, ...], kind="container") -> tuple[str, ...]:
    argv = ("docker", "ps", "-aq") if kind == "container" else ("docker", "network", "ls", "-q")
    for item in filters:
        argv += ("--filter", item)
    return tuple(x for x in run(argv, timeout=30).decode().splitlines() if x)


def cleanup_target_evidence(isolation: Isolation, temp: Path):
    return {
        "project": isolation.project,
        "containers": [isolation.digest_container, isolation.cleanup_container,
                       isolation.browser_container, isolation.caddy_container,
                       isolation.authelia_container, isolation.lldap_container],
        "networks": [isolation.network, isolation.identity_network],
        "temp": str(temp),
    }


class Cleanup:
    def __init__(self, isolation: Isolation, temp: Path):
        self.i, self.temp = isolation, temp

    def __enter__(self):
        return self

    def __exit__(self, typ, value, trace):
        # Exact names/project label only; never broad pruning or named volume removal.
        failed = False

        def attempt(operation):
            nonlocal failed
            try:
                operation()
            except (SmokeError, OSError):
                failed = True

        names = (self.i.digest_container, self.i.cleanup_container,
                 self.i.browser_container, self.i.caddy_container,
                 self.i.authelia_container, self.i.lldap_container)
        for name in names:
            attempt(lambda name=name: run(("docker", "rm", "-f", name), timeout=30,
                                           allowed=(0, 1), capture=False))
        override = self.temp / "override.yaml"
        if override.exists():
            attempt(lambda: run(("docker", "compose", "-p", self.i.project,
                                 "-f", str(IDENTITY / "compose.yaml"), "-f", str(override),
                                 "down", "--remove-orphans", "--timeout", "10"),
                                timeout=60, allowed=(0, 1), capture=False))
        attempt(lambda: run(("docker", "network", "rm", self.i.network), timeout=30,
                            allowed=(0, 1), capture=False))
        attempt(lambda: run(("docker", "network", "rm", self.i.identity_network), timeout=30,
                            allowed=(0, 1), capture=False))
        if self.temp.exists():
            attempt(lambda: run_helper_container(
                self.i.cleanup_container,
                ("--label", "wildstone.identity.smoke=" + self.i.project,
                 "--user", "0:0", "--entrypoint", "/bin/chown", "-v",
                 f"{self.temp}:/state", CADDY_IMAGE, "-R",
                 f"{os.getuid()}:{os.getgid()}", "/state"),
            ))
        # The helper's own finally removes it; repeat exact removal for interrupted helpers.
        for name in (self.i.digest_container, self.i.cleanup_container):
            attempt(lambda name=name: run(("docker", "rm", "-f", name), timeout=30,
                                           allowed=(0, 1), capture=False))
        shutil.rmtree(self.temp, ignore_errors=True)
        remaining = ()
        for name in names:
            try:
                remaining += docker_ids(("name=^" + name + "$",))
            except SmokeError:
                failed = True
        try:
            remaining += docker_ids(("label=com.docker.compose.project=" + self.i.project,))
            remaining += docker_ids(("label=wildstone.identity.smoke=" + self.i.project,))
            networks = (docker_ids(("name=^" + self.i.network + "$",), "network") +
                        docker_ids(("name=^" + self.i.identity_network + "$",), "network"))
        except SmokeError:
            failed = True
            networks = ()
        failed = failed or bool(remaining or networks or self.temp.exists())
        if failed and typ is None:
            raise SmokeError("isolated cleanup verification failed")
        return False


def prepare(i: Isolation, root: Path, lldap_port: int, sabotage=None):
    for directory in (root / "lldap", root / "authelia", root / "config", root / "secrets", root / "caddy-data", root / "caddy-config"):
        directory.mkdir(mode=0o700)
    values = {
        "lldap_jwt": secrets.token_urlsafe(48), "lldap_seed": secrets.token_urlsafe(32),
        "bind": secrets.token_urlsafe(32), "session": secrets.token_urlsafe(48),
        "storage": secrets.token_urlsafe(32), "reset": secrets.token_urlsafe(48),
        "hmac": secrets.token_urlsafe(48), "client": secrets.token_urlsafe(48),
        "owner": secrets.token_urlsafe(32),
    }
    paths = {}
    for key in ("lldap_jwt", "lldap_seed", "bind", "session", "storage", "reset", "hmac"):
        paths[key] = root / "secrets" / key
        write_private(paths[key], values[key])
    key = root / "secrets" / "oidc.pem"
    run(("openssl", "genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048", "-out", str(key)), timeout=60, capture=False)
    os.chmod(key, 0o600)
    digest = root / "secrets" / "client-digest"
    write_private(digest, generate_client_digest(values["client"], i, force_failure=sabotage == "digest"))
    config = (IDENTITY / "config" / "configuration.yml").read_text()
    if sabotage == "oidc":
        config = config.replace("        claims_policy: homarr\n", "", 1)
    write_private(root / "config" / "configuration.yml", config)
    override = f'''services:
  lldap:
    container_name: {i.lldap_container}
  authelia:
    container_name: {i.authelia_container}
networks:
  identity:
    internal: false
  routing:
    name: {i.network}
'''
    write_private(root / "override.yaml", override)
    env = {
        "LLDAP_LOOPBACK_HTTP_PORT": str(lldap_port), "LLDAP_DATA_PATH": str(root / "lldap"),
        "AUTHELIA_DATA_PATH": str(root / "authelia"), "AUTHELIA_CONFIG_PATH": str(root / "config"),
        "WILDSTONE_ROUTING_NETWORK": i.network, "LLDAP_JWT_SECRET_FILE": str(paths["lldap_jwt"]),
        "LLDAP_KEY_SEED_FILE": str(paths["lldap_seed"]), "LLDAP_BIND_PASSWORD_FILE": str(paths["bind"]),
        "AUTHELIA_SESSION_SECRET_FILE": str(paths["session"]), "AUTHELIA_STORAGE_ENCRYPTION_KEY_FILE": str(paths["storage"]),
        "AUTHELIA_RESET_PASSWORD_JWT_SECRET_FILE": str(paths["reset"]), "AUTHELIA_OIDC_HMAC_SECRET_FILE": str(paths["hmac"]),
        "AUTHELIA_OIDC_JWKS_FILE": str(key), "HOMARR_OIDC_CLIENT_SECRET_DIGEST_FILE": str(digest),
    }
    # Compose bind-backed secrets preserve host ownership. Qualify production's
    # root-owned 0600 custody using the already reviewed pinned Caddy image.
    run_helper_container(
        i.cleanup_container,
        ("--label", "wildstone.identity.smoke=" + i.project,
         "--user", "0:0", "--entrypoint", "/bin/sh", "-v", f"{root}:/state",
         CADDY_IMAGE, "-c",
         "chown -R 0:0 /state/config && chown 0:0 /state/secrets/* /state/lldap /state/authelia /state/caddy-data /state/caddy-config && chmod 0600 /state/secrets/* /state/config/configuration.yml && chmod 0700 /state/config /state/lldap /state/authelia /state/caddy-data /state/caddy-config"),
        timeout=60,
    )
    return values, env


def compose(i, root, env, *args, timeout=180, extra=None, base=None):
    base = IDENTITY / "compose.yaml" if base is None else base
    argv = ("docker", "compose", "-p", i.project, "-f", str(base), "-f", str(root / "override.yaml"))
    if extra is not None:
        argv += ("-f", str(extra))
    envfile = root / "compose.env"
    if not envfile.exists():
        write_private(envfile, "".join(f"{k}={v}\n" for k, v in env.items()))
    return run(argv + ("--env-file", str(envfile)) + tuple(args), timeout=timeout)


def wait_health(name: str, timeout=180):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        out = run(("docker", "inspect", "--format", "{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}", name), timeout=10, allowed=(0, 1)).decode().strip()
        if out == "healthy": return
        if out in {"exited", "dead", "unhealthy"}: raise SmokeError("service failed health check")
        time.sleep(2)
    raise SmokeError("service health deadline exceeded")


def canonical_directory_inventory(client):
    """Return one bounded canonical user/group snapshot for exact comparison."""
    try:
        users, groups = first_owner._read_inventory(client)
        canonical_users = tuple(sorted(
            (user.username.lower(), user.email.lower()) for user in users
            if isinstance(user, first_owner.DirectoryUser)
        ))
        canonical_groups = tuple(sorted(
            (group.name, tuple(sorted(member.lower() for member in group.members)))
            for group in groups if isinstance(group, first_owner.DirectoryGroup)
        ))
    except Exception:
        raise SmokeError("directory inventory proof failed") from None
    if len(canonical_users) != len(users) or len(canonical_groups) != len(groups):
        raise SmokeError("directory inventory proof failed")
    return canonical_users, canonical_groups


def prove_conflict_no_mutation(client, conflict_attempt):
    before = canonical_directory_inventory(client)
    try:
        conflict_attempt()
    except first_owner.OwnerConflictError:
        pass
    else:
        raise SmokeError("Owner conflict was accepted")
    after = canonical_directory_inventory(client)
    if after != before:
        raise SmokeError("Owner conflict mutated directory inventory")
    return {
        "user_count": len(after[0]),
        "users": [{"username": username, "email": email} for username, email in after[0]],
        "group_count": len(after[1]),
    }


def provision_owner(i, root, port, values):
    client = first_owner.LLDAPHTTPClient(f"http://127.0.0.1:{port}")
    client.login_admin("admin", values["bind"])
    owner = first_owner.OwnerRequest("smokeowner", "smokeowner@wildstone.invalid", "Smoke Owner")
    command = first_owner.password_setter_argv(i.lldap_container)
    def isolated_setter(fixed, payload):
        if fixed != first_owner.PASSWORD_SETTER_ARGV:
            raise SmokeError("password setter contract drifted")
        return first_owner.run_password_setter(command, payload)
    try:
        with first_owner._owner_transition_lock_at(root, expected_uid=os.getuid()):
            result = first_owner._provision_first_owner_unlocked(first_owner._validate_request(owner), client, lambda: values["owner"], isolated_setter)
    except first_owner.FirstOwnerError:
        raise SmokeError("first Owner provisioning failed") from None
    if result.status != "created" or not client.authenticate("smokeowner", values["owner"]):
        raise SmokeError("first Owner proof failed")
    # Exact rerun must not call either secret reader or reset runner.
    with first_owner._owner_transition_lock_at(root, expected_uid=os.getuid()):
        result2 = first_owner._provision_first_owner_unlocked(first_owner._validate_request(owner), client, lambda: (_ for _ in ()).throw(AssertionError()), lambda *_: (_ for _ in ()).throw(AssertionError()))
    if result2.status != "already-present" or not client.authenticate("smokeowner", values["owner"]):
        raise SmokeError("Owner rerun proof failed")
    def conflict_attempt():
        with first_owner._owner_transition_lock_at(root, expected_uid=os.getuid()):
            first_owner._provision_first_owner_unlocked(first_owner._validate_request(first_owner.OwnerRequest("other", owner.email, "Other")), client, lambda: "x", lambda *_: None)

    conflict_inventory = prove_conflict_no_mutation(client, conflict_attempt)
    return client, conflict_inventory


def start_caddy(i, root):
    caddyfile = '''{
  auto_https disable_redirects
}
https://auth.wildstone.home.arpa {
  tls internal
  reverse_proxy wildstone-auth:9091
}
https://wildstone.home.arpa {
  tls internal
  respond "callback accepted" 200
}
'''
    write_private(root / "Caddyfile", caddyfile)
    os.chmod(root / "Caddyfile", 0o644)
    run(("docker", "run", "-d", "--name", i.caddy_container, "--network", i.network, "--network-alias", "auth.wildstone.home.arpa", "--network-alias", "wildstone.home.arpa",
         "--user", "0:0", "--read-only", "--security-opt", "no-new-privileges", "--cap-drop", "ALL", "--cap-add", "NET_BIND_SERVICE", "--tmpfs", "/tmp", "-v", f"{root / 'Caddyfile'}:/etc/caddy/Caddyfile:ro",
         "-v", f"{root / 'caddy-data'}:/data", "-v", f"{root / 'caddy-config'}:/config", CADDY_IMAGE), timeout=120)
    time.sleep(3)


def webdriver(i):
    global CURRENT_STAGE
    CURRENT_STAGE = "browser start"
    run(("docker", "run", "-d", "--name", i.browser_container, "--platform", BROWSER_PLATFORM, "--network", i.network,
         "--shm-size", "1g", BROWSER_IMAGE), timeout=300)
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        out = run(("docker", "inspect", "--format", "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}", i.browser_container), timeout=10).decode().strip()
        if out:
            try:
                CURRENT_STAGE = "browser readiness"
                status, _, body = json_request(f"http://{out}:4444/status")
                if status == 200 and json.loads(body)["value"]["ready"]: break
            except Exception: pass
        time.sleep(2)
    else: raise SmokeError("browser readiness deadline exceeded")
    base = f"http://{out}:4444"
    caps = {"capabilities":{"alwaysMatch":{"browserName":"chrome","goog:chromeOptions":{"args":["--headless=new","--ignore-certificate-errors","--no-sandbox","--disable-dev-shm-usage"]}}}}
    CURRENT_STAGE = "browser session"
    _, _, raw = json_request(base + "/session", method="POST", data=caps)
    sid = json.loads(raw)["value"]["sessionId"]
    return base, sid


def wd(base, sid, method, suffix, data=None):
    status, _, raw = json_request(base + "/session/" + sid + suffix, method=method, data=data)
    doc = json.loads(raw)
    if status >= 400 or not isinstance(doc, dict) or "value" not in doc: raise SmokeError("browser protocol failed")
    return doc["value"]


def browser_authorize(i, values, authorization_endpoint, redirect_uri):
    verifier = secrets.token_urlsafe(48); state = secrets.token_urlsafe(24); nonce = secrets.token_urlsafe(24)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    query = parse.urlencode({"client_id":"homarr","redirect_uri":redirect_uri,"response_type":"code","scope":"openid profile email groups","state":state,"nonce":nonce,"code_challenge":challenge,"code_challenge_method":"S256"})
    base, sid = webdriver(i)
    try:
        wd(base, sid, "POST", "/url", {"url": authorization_endpoint + "?" + query})
        deadline = time.monotonic() + 45
        for selector, text in (("#username-textfield", "smokeowner"), ("#password-textfield", values["owner"])):
            while time.monotonic() < deadline:
                try:
                    element = wd(base, sid, "POST", "/element", {"using":"css selector","value":selector})["element-6066-11e4-a52e-4f735466cecf"]
                    wd(base, sid, "POST", f"/element/{element}/value", {"text":text}); break
                except Exception: time.sleep(1)
            else: raise SmokeError("public login UI field unavailable")
        button = wd(base, sid, "POST", "/element", {"using":"css selector","value":"#sign-in-button"})["element-6066-11e4-a52e-4f735466cecf"]
        wd(base, sid, "POST", f"/element/{button}/click", {})
        callback = ""
        consent_clicked = False
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            callback = wd(base, sid, "GET", "/url")
            if callback.startswith(redirect_uri + "?"): break
            if not consent_clicked:
                try:
                    buttons = wd(base, sid, "POST", "/elements", {"using":"css selector","value":"button"})
                    for candidate in buttons:
                        element_id = candidate["element-6066-11e4-a52e-4f735466cecf"]
                        label = wd(base, sid, "GET", f"/element/{element_id}/text").strip().lower()
                        if label in {"accept", "allow", "authorize", "continue"}:
                            wd(base, sid, "POST", f"/element/{element_id}/click", {})
                            consent_clicked = True
                            break
                except Exception:
                    pass
            time.sleep(1)
        else: raise SmokeError("public authorization callback deadline exceeded")
    finally:
        try: wd(base, sid, "DELETE", "")
        except Exception: pass
        run(("docker", "rm", "-f", i.browser_container), timeout=30, allowed=(0, 1), capture=False)
    params = parse.parse_qs(parse.urlsplit(callback).query, strict_parsing=True)
    if params.get("state") != [state] or len(params.get("code", [])) != 1: raise SmokeError("authorization callback validation failed")
    return params["code"][0], verifier, nonce


def decode_segment(value):
    return json.loads(base64.urlsafe_b64decode(value + "=" * (-len(value) % 4)))


def parse_public_json(status: int, raw: bytes, endpoint: str):
    if status != 200:
        raise SmokeError(f"public {endpoint} request failed")
    try:
        document = json.loads(raw)
    except (TypeError, ValueError):
        raise SmokeError(f"public {endpoint} response invalid") from None
    if not isinstance(document, dict):
        raise SmokeError(f"public {endpoint} response invalid")
    return document


def parse_discovery_response(status: int, raw: bytes, expected_issuer: str):
    """Strictly parse and trust-bound the public OIDC discovery document."""
    if status != 200:
        raise SmokeError("public discovery request failed")

    def unique_object(pairs):
        document = {}
        for key, value in pairs:
            if key in document:
                raise ValueError("duplicate JSON member")
            document[key] = value
        return document

    try:
        discovery = json.loads(raw, object_pairs_hook=unique_object)
    except (TypeError, ValueError, UnicodeError):
        raise SmokeError("discovery validation failed") from None
    if (not isinstance(discovery, dict) or discovery.get("issuer") != expected_issuer or
            not isinstance(discovery.get("code_challenge_methods_supported"), list) or
            "S256" not in discovery["code_challenge_methods_supported"]):
        raise SmokeError("discovery validation failed")
    names = ("authorization_endpoint", "token_endpoint", "jwks_uri", "userinfo_endpoint")
    endpoints = []
    for name in names:
        value = discovery.get(name)
        if not isinstance(value, str):
            raise SmokeError("discovery validation failed")
        try:
            endpoint = parse.urlsplit(value)
            port = endpoint.port
        except ValueError:
            raise SmokeError("discovery validation failed") from None
        if (endpoint.geturl() != value or endpoint.scheme != "https" or
                endpoint.netloc != "auth.wildstone.home.arpa" or
                endpoint.hostname != "auth.wildstone.home.arpa" or port is not None or
                endpoint.username is not None or endpoint.password is not None or
                not endpoint.path.startswith("/") or endpoint.path in {"", "/"} or
                endpoint.path.startswith("//") or endpoint.query or endpoint.fragment):
            raise SmokeError("discovery validation failed")
        endpoints.append(value)
    return tuple(endpoints)


def validate_id_token_identity(claims) -> None:
    subject = claims.get("sub")
    if (not isinstance(subject, str) or not subject or
            claims.get("preferred_username") != "smokeowner" or
            claims.get("email") != "smokeowner@wildstone.invalid" or
            claims.get("groups") != ["wildstone_owners"]):
        raise SmokeError("ID token identity claims refused")


def validate_userinfo(user, claims) -> None:
    subject = user.get("sub")
    if (not isinstance(subject, str) or not subject or subject != claims.get("sub") or
            user.get("preferred_username") != "smokeowner" or
            user.get("email") != "smokeowner@wildstone.invalid" or
            user.get("groups") != ["wildstone_owners"]):
        raise SmokeError("userinfo identity refused")


def verify_id_token(token, jwks, expected, nonce):
    parts = token.split(".")
    if len(parts) != 3: raise SmokeError("invalid ID token")
    header, claims = decode_segment(parts[0]), decode_segment(parts[1])
    if set(header) < {"alg", "kid"} or header["alg"] != "RS256": raise SmokeError("ID token algorithm refused")
    keys = [k for k in jwks.get("keys", []) if k.get("kid") == header["kid"] and k.get("kty") == "RSA" and k.get("use") == "sig"]
    if len(keys) != 1: raise SmokeError("ID token key refused")
    key = keys[0]; n = int.from_bytes(base64.urlsafe_b64decode(key["n"] + "=" * (-len(key["n"]) % 4)), "big"); e = int.from_bytes(base64.urlsafe_b64decode(key["e"] + "=" * (-len(key["e"]) % 4)), "big")
    signature = base64.urlsafe_b64decode(parts[2] + "=" * (-len(parts[2]) % 4)); digest = hashlib.sha256((parts[0] + "." + parts[1]).encode()).digest()
    digest_info = bytes.fromhex("3031300d060960864801650304020105000420") + digest
    decoded = pow(int.from_bytes(signature, "big"), e, n).to_bytes((n.bit_length()+7)//8, "big")
    expected_em = b"\x00\x01" + b"\xff" * (len(decoded)-len(digest_info)-3) + b"\x00" + digest_info
    if not hmac.compare_digest(decoded, expected_em): raise SmokeError("ID token signature refused")
    now = int(time.time())
    if claims.get("iss") != expected: raise SmokeError("ID token issuer refused")
    audience = claims.get("aud")
    if not (audience == "homarr" or audience == ["homarr"]): raise SmokeError("ID token audience refused")
    if claims.get("nonce") != nonce: raise SmokeError("ID token nonce refused")
    if not (now-30 <= claims.get("iat",0) <= now+30): raise SmokeError("ID token issued-at refused")
    if not (now < claims.get("exp",0) <= now+3700): raise SmokeError("ID token expiry refused")
    validate_id_token_identity(claims)
    forbidden = {"arcane", "admin", "infrastructure", "docker", "root"}
    if forbidden & {str(x).lower() for x in claims.get("groups", [])} or forbidden & {str(x).lower() for x in claims}: raise SmokeError("authority separation failed")
    return claims


def oidc_flow(i, values):
    global CURRENT_STAGE
    issuer = "https://auth.wildstone.home.arpa"; redirect_uri = "https://wildstone.home.arpa/api/auth/callback/oidc"
    # Public endpoints are reached inside routing isolation via a temporary curl-like Python relay container is unnecessary: map hostname to Caddy's loopback published absence by querying from browser for authorize, and use docker exec stdlib unavailable. Publish Caddy dynamically for host protocol calls.
    caddy_ip = run(("docker", "inspect", "--format", "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}", i.caddy_container), timeout=10).decode().strip()
    host_issuer = issuer
    public_host = {}
    CURRENT_STAGE = "OIDC discovery"
    status, _, raw = json_request(host_issuer + "/.well-known/openid-configuration", headers=public_host, connect_ip=caddy_ip)
    authorization_endpoint, token_endpoint, jwks_uri, userinfo_endpoint = parse_discovery_response(
        status, raw, issuer
    )
    CURRENT_STAGE = "browser authorization"
    code, verifier, nonce = browser_authorize(i, values, authorization_endpoint, redirect_uri)
    auth = base64.b64encode(("homarr:" + values["client"]).encode()).decode()
    form = parse.urlencode({"grant_type":"authorization_code","code":code,"redirect_uri":redirect_uri,"code_verifier":verifier}).encode()
    status, _, raw = json_request(token_endpoint, method="POST", data=form, headers={"Content-Type":"application/x-www-form-urlencoded","Authorization":"Basic "+auth}, connect_ip=caddy_ip)
    tokens = parse_public_json(status, raw, "token")
    if set(("id_token","access_token")) - set(tokens): raise SmokeError("public token exchange failed")
    status, _, jwks_raw = json_request(jwks_uri, headers=public_host, connect_ip=caddy_ip)
    jwks = parse_public_json(status, jwks_raw, "JWKS")
    claims = verify_id_token(tokens["id_token"], jwks, issuer, nonce)
    status, _, user_raw = json_request(userinfo_endpoint, headers={"Authorization":"Bearer "+tokens["access_token"]}, connect_ip=caddy_ip)
    user = parse_public_json(status, user_raw, "userinfo")
    validate_userinfo(user, claims)
    public_identity = tuple(sorted((k.get("kid"), k.get("n"), k.get("e")) for k in jwks.get("keys", [])))
    return public_identity


def image_ids(i):
    result = {}
    for service, expected in (("lldap", LLDAP_IMAGE), ("authelia", AUTHELIA_IMAGE)):
        cid = compose(i, Path(), {}, "ps", "-q", service)  # not used; retained helper guard
        result[service] = expected
    return result


def execute(sabotage=None):
    global CURRENT_STAGE, CURRENT_ISOLATION, CURRENT_TEMP
    i = Isolation.create()
    root = Path(tempfile.mkdtemp(prefix=i.project + "-", dir=os.environ.get("TMPDIR")))
    CURRENT_ISOLATION, CURRENT_TEMP = i, root
    os.chmod(root, 0o700)
    lldap_port = allocate_loopback_port()
    evidence = {"images": {"lldap": LLDAP_IMAGE, "authelia": AUTHELIA_IMAGE, "caddy": CADDY_IMAGE, "browser": BROWSER_IMAGE}, "browser_platform": BROWSER_PLATFORM}
    with Cleanup(i, root):
        CURRENT_STAGE = "preparation"
        values, env = prepare(i, root, lldap_port, sabotage)
        CURRENT_STAGE = "network creation"
        run(("docker", "network", "create", "--label", "wildstone.identity.smoke=" + i.project, i.network), timeout=30)
        CURRENT_STAGE = "identity start"
        compose(i, root, env, "up", "-d", "lldap", timeout=300)
        CURRENT_STAGE = "LLDAP health"
        wait_health(i.lldap_container)
        CURRENT_STAGE = "Authelia start"
        compose(i, root, env, "up", "-d", "authelia", timeout=300)
        CURRENT_STAGE = "initial health"
        wait_health(i.authelia_container)
        evidence["initial_health"] = True
        CURRENT_STAGE = "owner provisioning"
        client, conflict_inventory = provision_owner(i, root, lldap_port, values)
        evidence.update({"owner_created": True, "conflict_refused": True,
                         "conflict_inventory_unchanged": conflict_inventory,
                         "rerun_zero_mutation": True})
        CURRENT_STAGE = "caddy start"
        start_caddy(i, root)
        CURRENT_STAGE = "first OIDC"
        signing = oidc_flow(i, values)
        evidence["first_oidc"] = True
        CURRENT_STAGE = "Authelia storage content before recreation"
        evidence["authelia_storage_before_recreation"] = probe_authelia_storage_content(
            i, initialize=True
        )
        pre_users = len(client.list_users()); pre_groups = len(client.list_groups())
        CURRENT_STAGE = "recreation"
        extra = None
        base = None
        if sabotage == "persistence":
            base = root / "sabotage-compose.yaml"
            production = (IDENTITY / "compose.yaml").read_text(encoding="utf-8")
            storage_bind = '''      - type: bind
        source: ${AUTHELIA_DATA_PATH:-/srv/wildstone/platform/identity/authelia}
        target: /var/lib/authelia
        bind:
          create_host_path: false'''
            storage_tmpfs = '''      - type: tmpfs
        target: /var/lib/authelia
        tmpfs:
          size: 33554432
          mode: 0700'''
            if production.count(storage_bind) != 1:
                raise SmokeError("persistence sabotage contract drifted")
            write_private(base, production.replace(storage_bind, storage_tmpfs, 1))
            run(("docker", "rm", "-f", i.authelia_container), timeout=30, capture=False)
        compose(i, root, env, "up", "-d", "--force-recreate", "lldap", "authelia",
                timeout=300, extra=extra, base=base)
        wait_health(i.lldap_container); wait_health(i.authelia_container)
        CURRENT_STAGE = "Authelia storage content after recreation"
        evidence["authelia_storage_after_recreation"] = probe_authelia_storage_content(
            i, initialize=False
        )
        CURRENT_STAGE = "Authelia persistence mount"
        mounts = json.loads(run(("docker", "inspect", "--format", "{{json .Mounts}}", i.authelia_container), timeout=30))
        persisted = [m for m in mounts if m.get("Destination") == "/var/lib/authelia" and m.get("Source") == str(root / "authelia")]
        if len(persisted) != 1: raise SmokeError("Authelia persistence mount proof failed")
        client2 = first_owner.LLDAPHTTPClient(f"http://127.0.0.1:{lldap_port}"); client2.login_admin("admin", values["bind"])
        if len(client2.list_users()) != pre_users or len(client2.list_groups()) != pre_groups or not client2.authenticate("smokeowner", values["owner"]): raise SmokeError("directory recreation persistence failed")
        CURRENT_STAGE = "second OIDC"
        if oidc_flow(i, values) != signing: raise SmokeError("OIDC signing persistence failed")
        evidence.update({"recreation_persistence": True, "directory_user_count": pre_users, "directory_group_count": pre_groups, "second_oidc": True, "authority_separation": True})
        CURRENT_STAGE = "break glass"
        compose(i, root, env, "stop", "authelia", timeout=60)
        wait_health(i.lldap_container, 30)
        if not client2.authenticate("smokeowner", values["owner"]): raise SmokeError("break-glass authentication failed")
        evidence["break_glass"] = True
    evidence["cleanup_verified"] = True
    evidence["cleanup_targets"] = cleanup_target_evidence(i, root)
    return evidence


def main(argv=None):
    global CURRENT_ISOLATION, CURRENT_TEMP
    CURRENT_ISOLATION = CURRENT_TEMP = None
    argv = sys.argv[1:] if argv is None else argv
    sabotage = None
    if argv:
        if len(argv) != 1 or argv[0] not in {"--sabotage-digest", "--sabotage-oidc", "--sabotage-persistence"}:
            print(json.dumps({"status":"error","message":"invalid command line"}, separators=(",", ":")))
            return 2
        sabotage = argv[0].removeprefix("--sabotage-")
    try:
        evidence = execute(sabotage)
    except SmokeError as exc:
        report = {"status":"error","stage":CURRENT_STAGE,"message":str(exc)}
        if CURRENT_ISOLATION is not None and CURRENT_TEMP is not None:
            report["cleanup_targets"] = {
                "project": CURRENT_ISOLATION.project,
                "digest": CURRENT_ISOLATION.digest_container,
                "cleanup": CURRENT_ISOLATION.cleanup_container,
                "temp": str(CURRENT_TEMP),
            }
        print(json.dumps(report, sort_keys=True, separators=(",", ":")))
        return 1
    print(json.dumps({"status":"ok","evidence":evidence}, sort_keys=True, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
