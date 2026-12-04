#!/usr/bin/env python3
"""Real isolated Homarr OIDC, ACL, routing, recovery, and cleanup smoke."""
from __future__ import annotations

import base64
from dataclasses import dataclass
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import http.client
import json
import os
from pathlib import Path
import secrets
import selectors
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import parse_qs, urlencode, urlparse

IMAGE = "ghcr.io/homarr-labs/homarr:v2.15.0@sha256:0ea7b4fcefdb21c4fbaffcb8195f5644fbcd32123cc1558d4dd2ed11f9081883"
FIXTURE_IMAGE = "docker.io/library/busybox@sha256:66a6306db78bf2dbf3487f293aa8d6990d8e506fdffab9cc43fe422becf886e4"
CADDY_IMAGE = "docker.io/library/caddy:2.11.9@sha256:4851e54a46b206517c574821bb5cc67f170d2156041e9fbc4c9193b45e84a75b"
BROWSER_IMAGE = "docker.io/selenium/standalone-chromium:4.27.0-20250101@sha256:0141009c46764bf8fd4a5235d3a948904285080003feda0d8d13baa9a9b94299"
PLATFORM = "linux/amd64"
PROJECT = Path(__file__).resolve().parents[1]
MAX_OUTPUT = 1024 * 1024
MAX_INPUT = MAX_OUTPUT
PROCESS_GROUP_TERM_GRACE = 0.05
PROCESS_GROUP_REAP_GRACE = 0.5


class SmokeError(RuntimeError):
    pass


@dataclass(frozen=True)
class CommandOutput:
    stdout: str
    stderr: str
    returncode: int

    @property
    def combined(self) -> str:
        return self.stdout + self.stderr


def redacted_failure(stage: str, error: BaseException) -> str:
    if isinstance(error, SmokeError):
        return f"{stage}: {error}"
    return f"{stage}: operation failed [REDACTED]"


def _group_exists(process_group: int) -> bool:
    try:
        os.killpg(process_group, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _signal_group(process_group: int, sig: signal.Signals) -> None:
    try:
        os.killpg(process_group, sig)
    except ProcessLookupError:
        pass


def _direct_child_exited(process: subprocess.Popen[bytes]) -> bool:
    try:
        return os.waitid(
            os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT,
        ) is not None
    except ChildProcessError:
        return process.returncode is not None


def _retire_process_group(
    process: subprocess.Popen[bytes], process_group: int, operation_deadline: float,
) -> None:
    # The unreaped group leader reserves its PID/PGID while signals are sent, which
    # minimizes reuse risk. No signal is sent after the leader is reaped.
    if _group_exists(process_group):
        _signal_group(process_group, signal.SIGTERM)
        grace_deadline = min(
            operation_deadline, time.monotonic() + PROCESS_GROUP_TERM_GRACE,
        )
        while time.monotonic() < grace_deadline:
            time.sleep(min(0.005, grace_deadline - time.monotonic()))
        if _group_exists(process_group):
            _signal_group(process_group, signal.SIGKILL)

    try:
        process.wait(timeout=PROCESS_GROUP_REAP_GRACE)
    except subprocess.TimeoutExpired:
        # SIGKILL was already delivered while the leader still reserved the PGID.
        raise SmokeError("bounded subprocess cleanup failed [REDACTED]") from None

    # Query only after reaping; never signal a possibly reused PGID.
    absent_deadline = time.monotonic() + PROCESS_GROUP_REAP_GRACE
    while _group_exists(process_group) and time.monotonic() < absent_deadline:
        time.sleep(0.005)
    if _group_exists(process_group):
        raise SmokeError("bounded subprocess cleanup failed [REDACTED]")


def run_capture(
    argv: list[str], *, timeout: float = 180, allowed: tuple[int, ...] = (0,), input_bytes: bytes | None = None,
) -> CommandOutput:
    if input_bytes is not None and len(input_bytes) > MAX_INPUT:
        raise SmokeError("bounded subprocess input exceeded limit [REDACTED]")
    deadline = time.monotonic() + timeout
    try:
        process = subprocess.Popen(
            argv, stdin=subprocess.PIPE if input_bytes is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=False, start_new_session=True, close_fds=True,
            env={"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
                 "DOCKER_CONFIG": os.environ.get("DOCKER_CONFIG", str(Path.home() / ".docker"))},
        )
    except OSError:
        raise SmokeError("bounded subprocess launch failed [REDACTED]") from None

    process_group = process.pid
    selector = selectors.DefaultSelector()
    stdout = bytearray()
    stderr = bytearray()
    input_view = memoryview(input_bytes or b"")
    input_offset = 0
    group_term_sent = False
    group_kill_at = deadline

    def close_registered(file_object: object) -> None:
        try:
            selector.unregister(file_object)
        except (KeyError, ValueError):
            pass
        file_object.close()  # type: ignore[attr-defined]

    try:
        assert process.stdout is not None and process.stderr is not None
        os.set_blocking(process.stdout.fileno(), False)
        os.set_blocking(process.stderr.fileno(), False)
        selector.register(process.stdout, selectors.EVENT_READ, stdout)
        selector.register(process.stderr, selectors.EVENT_READ, stderr)

        if process.stdin is not None:
            os.set_blocking(process.stdin.fileno(), False)
            if input_view:
                selector.register(process.stdin, selectors.EVENT_WRITE, "stdin")
            else:
                process.stdin.close()

        while True:
            now = time.monotonic()
            if now >= deadline:
                raise SmokeError("bounded subprocess timed out [REDACTED]")

            if selector.get_map():
                events = selector.select(min(0.05, deadline - now))
            else:
                time.sleep(min(0.01, deadline - now))
                events = ()

            for key, _mask in events:
                if key.data == "stdin":
                    try:
                        written = os.write(
                            key.fd, input_view[input_offset:input_offset + 65536],
                        )
                    except BlockingIOError:
                        continue
                    except BrokenPipeError:
                        close_registered(key.fileobj)
                        continue
                    if written <= 0:
                        continue
                    input_offset += written
                    if input_offset == len(input_view):
                        close_registered(key.fileobj)
                    continue

                remaining = MAX_OUTPUT - len(stdout) - len(stderr)
                try:
                    chunk = os.read(key.fd, min(65536, remaining + 1))
                except BlockingIOError:
                    continue
                if not chunk:
                    close_registered(key.fileobj)
                    continue
                if len(chunk) > remaining:
                    raise SmokeError("bounded subprocess output exceeded limit [REDACTED]")
                key.data.extend(chunk)

            child_exited = _direct_child_exited(process)
            if child_exited:
                if not group_term_sent and _group_exists(process_group):
                    _signal_group(process_group, signal.SIGTERM)
                    group_term_sent = True
                    group_kill_at = min(
                        deadline, time.monotonic() + PROCESS_GROUP_TERM_GRACE,
                    )
                elif group_term_sent and time.monotonic() >= group_kill_at and _group_exists(process_group):
                    _signal_group(process_group, signal.SIGKILL)
                if not selector.get_map():
                    break

    finally:
        selector.close()
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is not None and not stream.closed:
                stream.close()
        _retire_process_group(process, process_group, deadline)

    if process.returncode not in allowed:
        raise SmokeError("bounded subprocess failed [REDACTED]")
    return CommandOutput(
        stdout=bytes(stdout).decode("utf-8", "replace"),
        stderr=bytes(stderr).decode("utf-8", "replace"),
        returncode=process.returncode,
    )


def run(
    argv: list[str], *, timeout: float = 180, allowed: tuple[int, ...] = (0,), input_bytes: bytes | None = None,
) -> str:
    """Run a bounded command while preserving the established stdout-only API."""
    return run_capture(argv, timeout=timeout, allowed=allowed, input_bytes=input_bytes).stdout


def b64url(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def remember_sensitive(target: set[str], *values: str) -> None:
    target.update(value for value in values if value)


def private_key_sensitive_values(private_key: bytes) -> set[str]:
    text = private_key.decode("ascii")
    body_lines = [line for line in text.splitlines() if line and not line.startswith("-----")]
    values = {
        text,
        base64.b64encode(private_key).decode("ascii"),
        b64url(private_key),
        private_key.hex(),
        json.dumps(text)[1:-1],
        "".join(body_lines),
        *body_lines,
    }
    return {value for value in values if value}


def https_request(port: int, host: str, path: str, *, authorization: str | None = None) -> tuple[int, bytes]:
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    raw_socket = socket.create_connection(("127.0.0.1", port), timeout=8)
    tls_socket = context.wrap_socket(raw_socket, server_hostname=host)
    authorization_header = f"Authorization: {authorization}\r\n" if authorization else ""
    request_bytes = (
        f"GET {path} HTTP/1.1\r\nHost: {host}\r\n{authorization_header}Connection: close\r\n\r\n"
    ).encode("ascii")
    try:
        tls_socket.sendall(request_bytes)
        response = http.client.HTTPResponse(tls_socket)
        response.begin()
        body = response.read(MAX_OUTPUT + 1)
        if len(body) > MAX_OUTPUT:
            raise SmokeError("HTTP body exceeded limit")
        return response.status, body
    finally:
        tls_socket.close()


def wait_https(port: int, host: str, path: str, expected: int = 200, timeout: int = 180) -> bytes:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            status, body = https_request(port, host, path)
            if status == expected:
                return body
        except (OSError, ssl.SSLError, http.client.HTTPException):
            pass
        time.sleep(1)
    raise SmokeError("HTTPS route did not become ready [REDACTED]")


def published_port(container: str, container_port: str) -> int:
    value = run(["docker", "port", container, container_port], timeout=15).strip()
    return int(value.rsplit(":", 1)[1])


class OidcHandler(BaseHTTPRequestHandler):
    issuer = ""
    client_secret = ""
    private_key = Path("/nonexistent")
    jwk: dict[str, str] = {}
    selected_user = "admin"
    codes: dict[str, dict[str, str]] = {}
    access_tokens: dict[str, str] = {}
    generated_sensitive_values: set[str] = set()
    observations = {"authorize": 0, "token": 0, "userinfo": 0, "basic": 0, "pkce": 0}
    users = {
        "admin": {
            "sub": "wildstone-admin-subject", "preferred_username": "smokeowner",
            "name": "Smoke Owner", "email": "smokeowner@wildstone.invalid", "email_verified": True,
            "groups": ["wildstone_owners"],
        },
        "ordinary": {
            "sub": "wildstone-household-subject", "preferred_username": "householduser",
            "name": "Household User", "email": "household@wildstone.invalid", "email_verified": True,
            "groups": [],
        },
    }

    def log_message(self, _format: str, *_args: object) -> None:
        return

    def _json(self, status: int, value: object) -> None:
        body = json.dumps(value, separators=(",", ":")).encode("ascii")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _redirect(self, location: str, *, provider_user: str | None = None) -> None:
        self.send_response(302)
        self.send_header("Location", location)
        if provider_user:
            self.send_header("Set-Cookie", f"wildstone_oidc_session={provider_user}; Path=/; HttpOnly; SameSite=Lax")
        self.send_header("Content-Length", "0")
        self.end_headers()

    @classmethod
    def _sign_id_token(cls, user: str, nonce: str) -> str:
        now = int(time.time())
        header = b64url(json.dumps({"alg": "RS256", "kid": cls.jwk["kid"], "typ": "JWT"}, separators=(",", ":")).encode())
        payload_value = dict(cls.users[user], iss=cls.issuer, aud="homarr", iat=now, exp=now + 300)
        if nonce:
            payload_value["nonce"] = nonce
        payload = b64url(json.dumps(payload_value, separators=(",", ":")).encode())
        signing_input = f"{header}.{payload}".encode("ascii")
        process = subprocess.run(
            ["openssl", "dgst", "-sha256", "-sign", str(cls.private_key)], input=signing_input,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=10, check=False,
        )
        if process.returncode != 0 or len(process.stdout) > 512:
            raise SmokeError("OIDC signing failed")
        token = f"{header}.{payload}.{b64url(process.stdout)}"
        cls.generated_sensitive_values.add(token)
        return token

    def do_GET(self) -> None:  # noqa: N802 - stdlib handler API
        parsed = urlparse(self.path)
        if parsed.path == "/.well-known/openid-configuration":
            self._json(200, {
                "issuer": self.issuer,
                "authorization_endpoint": self.issuer + "/authorize",
                "token_endpoint": self.issuer + "/token",
                "userinfo_endpoint": self.issuer + "/userinfo",
                "jwks_uri": self.issuer + "/jwks",
                "response_types_supported": ["code"], "subject_types_supported": ["public"],
                "id_token_signing_alg_values_supported": ["RS256"],
                "code_challenge_methods_supported": ["S256"],
                "token_endpoint_auth_methods_supported": ["client_secret_basic"],
                "scopes_supported": ["openid", "profile", "email", "groups"],
                "claims_supported": ["sub", "preferred_username", "name", "email", "email_verified", "groups"],
            })
            return
        if parsed.path == "/jwks":
            self._json(200, {"keys": [self.jwk]})
            return
        if parsed.path == "/authorize":
            query = parse_qs(parsed.query)
            remember_sensitive(
                type(self).generated_sensitive_values,
                query.get("state", [""])[0],
                query.get("nonce", [""])[0],
                query.get("code_challenge", [""])[0],
            )
            required = {
                "client_id": ["homarr"], "response_type": ["code"], "code_challenge_method": ["S256"],
                "redirect_uri": ["https://wildstone.home.arpa/api/auth/callback/oidc"],
            }
            if any(query.get(key) != value for key, value in required.items()):
                self._json(400, {"error": "invalid_request"})
                return
            cookie = self.headers.get("Cookie", "")
            provider_user = next(
                (part.split("=", 1)[1] for part in cookie.split("; ") if part.startswith("wildstone_oidc_session=")),
                self.selected_user,
            )
            if provider_user not in self.users:
                self._json(400, {"error": "unknown_user"})
                return
            code = secrets.token_urlsafe(24)
            type(self).generated_sensitive_values.add(code)
            self.codes[code] = {
                "challenge": query.get("code_challenge", [""])[0], "nonce": query.get("nonce", [""])[0],
                "redirect_uri": query["redirect_uri"][0], "user": provider_user,
            }
            type(self).observations["authorize"] += 1
            location = query["redirect_uri"][0] + "?" + urlencode({"code": code, "state": query.get("state", [""])[0]})
            self._redirect(location, provider_user=provider_user)
            return
        if parsed.path == "/userinfo":
            authorization = self.headers.get("Authorization", "")
            token = authorization.removeprefix("Bearer ")
            user = self.access_tokens.get(token)
            if not user:
                self._json(401, {"error": "invalid_token"})
                return
            type(self).observations["userinfo"] += 1
            self._json(200, self.users[user])
            return
        self._json(404, {"error": "not_found"})

    def do_POST(self) -> None:  # noqa: N802 - stdlib handler API
        if urlparse(self.path).path != "/token":
            self._json(404, {"error": "not_found"})
            return
        length = min(int(self.headers.get("Content-Length", "0")), MAX_OUTPUT)
        form = parse_qs(self.rfile.read(length).decode("ascii", "replace"))
        expected_basic = "Basic " + base64.b64encode(f"homarr:{self.client_secret}".encode()).decode()
        authorization = self.headers.get("Authorization", "")
        code = form.get("code", [""])[0]
        record = self.codes.pop(code, None)
        verifier = form.get("code_verifier", [""])[0]
        remember_sensitive(type(self).generated_sensitive_values, verifier)
        if not hmac.compare_digest(authorization, expected_basic) or not record:
            self._json(401, {"error": "invalid_client"})
            return
        if form.get("grant_type") != ["authorization_code"] or form.get("redirect_uri") != [record["redirect_uri"]]:
            self._json(400, {"error": "invalid_request"})
            return
        challenge = b64url(hashlib.sha256(verifier.encode("ascii")).digest())
        remember_sensitive(type(self).generated_sensitive_values, challenge, record["challenge"], record["nonce"])
        if not verifier or not hmac.compare_digest(challenge, record["challenge"]):
            self._json(400, {"error": "pkce_failed"})
            return
        access_token = secrets.token_urlsafe(32)
        type(self).generated_sensitive_values.add(access_token)
        self.access_tokens[access_token] = record["user"]
        type(self).observations["token"] += 1
        type(self).observations["basic"] += 1
        type(self).observations["pkce"] += 1
        self._json(200, {
            "access_token": access_token, "token_type": "Bearer", "expires_in": 300,
            "id_token": self._sign_id_token(record["user"], record["nonce"]),
            "scope": "openid profile email groups",
        })


class SshBoundaryServer:
    banner = b"SSH-2.0-Wildstone-isolated-boundary\r\n"

    def __init__(self) -> None:
        self.socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.socket.bind(("127.0.0.1", 0))
        self.socket.listen(4)
        self.socket.settimeout(0.5)
        self.port = self.socket.getsockname()[1]
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self) -> None:
        while not self.stop.is_set():
            try:
                connection, _ = self.socket.accept()
            except TimeoutError:
                continue
            with connection:
                connection.sendall(self.banner)

    def close(self) -> None:
        self.stop.set()
        self.thread.join(timeout=2)
        self.socket.close()


def observe_ssh_boundary(port: int) -> None:
    with socket.create_connection(("127.0.0.1", port), timeout=5) as connection:
        if connection.recv(128) != SshBoundaryServer.banner:
            raise SmokeError("independent host SSH boundary was not reachable")


class Browser:
    def __init__(self, webdriver_port: int) -> None:
        self.port = webdriver_port
        self.closed = False
        response = self._request("POST", "/session", {
            "capabilities": {"alwaysMatch": {"browserName": "chrome",
                                               "pageLoadStrategy": "none",
                                               "goog:chromeOptions": {"args": ["--headless=new", "--no-sandbox"]}}}
        })
        value = response.get("value", {})
        self.session = value.get("sessionId") or response.get("sessionId")
        if not isinstance(self.session, str):
            raise SmokeError("browser session creation failed")
        self.sensitive_values: set[str] = set()

    def _request(self, method: str, path: str, payload: object | None = None) -> dict:
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=60)
        body = None if payload is None else json.dumps(payload).encode()
        try:
            connection.request(method, path, body=body, headers={"Content-Type": "application/json"})
            response = connection.getresponse()
            data = response.read(MAX_OUTPUT + 1)
            if len(data) > MAX_OUTPUT:
                raise SmokeError("WebDriver response exceeded limit")
            parsed = json.loads(data or b"{}")
            response_value = parsed.get("value")
            if response.status >= 400 or (isinstance(response_value, dict) and response_value.get("error")):
                error_kind = response_value.get("error") if isinstance(response_value, dict) else None
                if error_kind == "javascript error":
                    raise SmokeError("WebDriver JavaScript command failed [REDACTED]")
                if error_kind == "script timeout":
                    raise SmokeError("WebDriver asynchronous script timed out [REDACTED]")
                raise SmokeError("WebDriver command failed [REDACTED]")
            return parsed
        finally:
            connection.close()

    def navigate(self, url: str) -> None:
        self._request("POST", f"/session/{self.session}/url", {"url": url})
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            try:
                if self.execute("return document.readyState") in ("interactive", "complete"):
                    return
            except SmokeError:
                pass
            time.sleep(0.2)
        raise SmokeError("browser document did not become interactive")

    def execute(self, script: str, args: list[object] | None = None, *, asynchronous: bool = False) -> object:
        mode = "async" if asynchronous else "sync"
        response = self._request("POST", f"/session/{self.session}/execute/{mode}", {"script": script, "args": args or []})
        return response.get("value")

    def source(self) -> str:
        return str(self._request("GET", f"/session/{self.session}/source").get("value", ""))

    def current_url(self) -> str:
        return str(self._request("GET", f"/session/{self.session}/url").get("value", ""))

    def cookie_values(self) -> list[str]:
        if self.closed:
            return []
        response = self._request("GET", f"/session/{self.session}/cookie")
        cookies = response.get("value", [])
        return [
            cookie["value"]
            for cookie in cookies
            if isinstance(cookie, dict) and "session-token" in str(cookie.get("name", ""))
            and isinstance(cookie.get("value"), str)
        ]

    def close(self) -> None:
        if self.closed:
            return
        try:
            try:
                self.sensitive_values.update(self.cookie_values())
            except (SmokeError, OSError, ValueError, TypeError, json.JSONDecodeError):
                pass
            self._request("DELETE", f"/session/{self.session}")
        except (SmokeError, OSError, ValueError, TypeError, json.JSONDecodeError):
            pass
        finally:
            self.closed = True

    def fetch(self, path: str, *, method: str = "GET", value: object | None = None) -> dict:
        result = self.execute(
            """
            const [path, method, value, done] = arguments;
            const options = {method, headers: {'Content-Type': 'application/json'}};
            if (value !== null) options.body = JSON.stringify(value);
            fetch(path, options).then(async (response) => done({status: response.status, body: await response.text()}))
              .catch(() => done({status: 0, body: ''}));
            """, [path, method, value], asynchronous=True,
        )
        if not isinstance(result, dict):
            raise SmokeError("browser fetch returned invalid result")
        return result

    def trpc(self, procedure: str, value: object | None = None, *, expect: int = 200) -> object:
        result = self.fetch(f"/api/trpc/{procedure}", method="POST", value={"json": value})
        if result.get("status") != expect:
            raise SmokeError("tRPC procedure failed [REDACTED]")
        document = json.loads(str(result.get("body", "{}")))
        return document.get("result", {}).get("data", {}).get("json")

    def trpc_void(self, procedure: str, *, expect: int = 200) -> object:
        result = self.fetch(f"/api/trpc/{procedure}", method="GET")
        if result.get("status") != expect:
            raise SmokeError("tRPC void procedure failed [REDACTED]")
        document = json.loads(str(result.get("body", "{}")))
        return document.get("result", {}).get("data", {}).get("json")

    def login(self) -> dict:
        result = self.execute(
            """
            const done = arguments[0];
            fetch('/api/auth/csrf').then(r => r.json()).then(({csrfToken}) => {
              return fetch('/api/auth/signin/oidc', {method: 'POST', headers: {
                  'Content-Type': 'application/x-www-form-urlencoded', 'X-Auth-Return-Redirect': '1'},
                redirect: 'manual',
                body: new URLSearchParams({csrfToken, callbackUrl: 'https://wildstone.home.arpa/'})})
                .then(async r => ({status: r.status, location: r.headers.get('location'), body: await r.text(), csrfToken}));
            })
              .then(result => { let target = result.location; if (!target) { try { target = JSON.parse(result.body).url; } catch {} }
                done({status: result.status, target, csrfToken: result.csrfToken}); })
              .catch(() => done({status: 0, target: ''}));
            """, asynchronous=True,
        )
        if isinstance(result, dict) and isinstance(result.get("csrfToken"), str) and result["csrfToken"]:
            self.sensitive_values.add(result["csrfToken"])
        if not isinstance(result, dict) or not result.get("target"):
            raise SmokeError("browser OIDC sign-in initiation failed [REDACTED]")
        self.navigate(str(result["target"]))
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if not self.current_url().startswith("https://wildstone.home.arpa"):
                time.sleep(0.2)
                continue
            session = self.fetch("/api/auth/session")
            if session.get("status") == 200:
                document = json.loads(str(session.get("body", "{}")))
                if isinstance(document, dict) and document.get("user"):
                    return document
            time.sleep(0.5)
        raise SmokeError("browser did not obtain an authenticated Homarr session [REDACTED]")

    def logout(self) -> None:
        result = self.execute(
            """
            const done = arguments[0];
            fetch('/api/auth/csrf').then(r => r.json()).then(({csrfToken}) => {
              return fetch('/api/auth/signout', {method: 'POST', headers: {'Content-Type': 'application/x-www-form-urlencoded'},
                body: new URLSearchParams({csrfToken, callbackUrl: 'https://wildstone.home.arpa/auth/login'})})
                .then(async r => ({status: r.status, body: await r.text(), csrfToken}));
            })
              .then(result => done(result))
              .catch(() => done({status: 0, body: ''}));
            """, asynchronous=True,
        )
        if isinstance(result, dict) and isinstance(result.get("csrfToken"), str) and result["csrfToken"]:
            self.sensitive_values.add(result["csrfToken"])
        if not isinstance(result, dict) or result.get("status") not in (200, 302, 303):
            raise SmokeError("Homarr local logout request failed [REDACTED]")


def assert_fresh_oidc_tls_refusal(
    browser: Browser,
    homarr: str,
    observations_before: dict[str, int],
    retired_runtime_logs: dict[str, str],
    log_name: str,
) -> None:
    browser.navigate("https://wildstone.home.arpa/auth/login")
    initial_session = browser.fetch("/api/auth/session")
    initial_document = json.loads(str(initial_session.get("body", "{}")))
    if initial_session.get("status") != 200:
        if "ERR_CERT" in browser.source() or "Privacy error" in browser.source():
            raise SmokeError("CA2 browser did not trust installed public root")
        if initial_session.get("status") == 0:
            raise SmokeError("fresh browser session fetch transport failed")
        raise SmokeError("fresh browser session endpoint returned non-success")
    if initial_document is not None and not isinstance(initial_document, dict):
        raise SmokeError("fresh browser session document was invalid")
    if isinstance(initial_document, dict) and initial_document.get("user"):
        raise SmokeError("fresh browser unexpectedly inherited a Homarr session")
    health = browser.fetch("/api/health/live")
    if health.get("status") != 200:
        raise SmokeError("Homarr was not live before CA rotation login refusal")
    try:
        browser.login()
    except SmokeError as error:
        if str(error) not in (
            "browser OIDC sign-in initiation failed [REDACTED]",
            "browser did not obtain an authenticated Homarr session [REDACTED]",
        ):
            raise SmokeError("fresh OIDC refusal had an unexpected redacted shape") from None
    else:
        raise SmokeError("running Homarr trusted rotated Caddy CA unexpectedly")

    session = browser.fetch("/api/auth/session")
    session_document = json.loads(str(session.get("body", "{}")))
    if session.get("status") != 200:
        raise SmokeError("failed CA rotation login session check was unavailable")
    if session_document is not None and not isinstance(session_document, dict):
        raise SmokeError("failed CA rotation login session document was invalid")
    if isinstance(session_document, dict) and session_document.get("user"):
        raise SmokeError("failed CA rotation login created a Homarr session")
    logs = run_capture(["docker", "logs", "--tail", "10000", homarr], timeout=30).combined
    retired_runtime_logs[log_name] = logs
    if "UNABLE_TO_GET_ISSUER_CERT_LOCALLY" not in logs:
        raise SmokeError("running Homarr OIDC refusal lacked the expected TLS marker")
    current = OidcHandler.observations
    for key in ("token", "userinfo", "basic", "pkce"):
        if current[key] != observations_before[key]:
            raise SmokeError("failed CA rotation login reached a post-authorization provider operation")


def start_container(argv: list[str], name: str, created: list[str], *, timeout: int = 300) -> None:
    run(argv, timeout=timeout)
    created.append(name)


def start_homarr(name: str, network: str, root: Path, issuer: str, ca_path: Path, created: list[str]) -> None:
    if not ca_path.is_file():
        raise SmokeError("missing Caddy CA failed closed")
    start_container([
        "docker", "run", "-d", "--name", name, "--platform", PLATFORM,
        "--network", network, "--network-alias", "household-hub", "--add-host", "host.docker.internal:host-gateway",
        "--label", f"wildstone.homarr.smoke={name}", "--security-opt", "no-new-privileges:true",
        "--tmpfs", "/tmp:size=32m,mode=1777", "-v", f"{root / 'appdata'}:/appdata",
        "-v", f"{root / 'oidc'}:/run/secrets/homarr_oidc_client_secret:ro",
        "-v", f"{root / 'auth'}:/run/secrets/homarr_auth_secret:ro",
        "-v", f"{root / 'encryption'}:/run/secrets/homarr_encryption_key:ro",
        "-v", f"{ca_path}:/run/wildstone/trust/caddy-local-root.crt:ro",
        "-e", "AUTH_PROVIDERS=oidc", "-e", f"AUTH_OIDC_ISSUER={issuer}", "-e", "AUTH_OIDC_CLIENT_ID=homarr",
        "-e", "AUTH_OIDC_CLIENT_NAME=Wildstone", "-e", "AUTH_OIDC_CLIENT_SECRET_FILE=/run/secrets/homarr_oidc_client_secret",
        "-e", "AUTH_OIDC_SCOPE_OVERWRITE=openid profile email groups", "-e", "AUTH_OIDC_GROUPS_ATTRIBUTE=groups",
        "-e", "AUTH_OIDC_NAME_ATTRIBUTE_OVERWRITE=preferred_username", "-e", "AUTH_OIDC_FORCE_USERINFO=true",
        "-e", "AUTH_OIDC_TOKEN_ENDPOINT_AUTH_METHOD=client_secret_basic", "-e", "AUTH_SECRET_FILE=/run/secrets/homarr_auth_secret",
        "-e", "SECRET_ENCRYPTION_KEY_FILE=/run/secrets/homarr_encryption_key", "-e", "AUTH_TRUST_HOST=true",
        "-e", "AUTH_URL=https://wildstone.home.arpa",
        "-e", "NODE_EXTRA_CA_CERTS=/run/wildstone/trust/caddy-local-root.crt",
        "-e", "LOCAL_CERTIFICATE_PATH=/run/wildstone/trust", IMAGE,
    ], name, created)


def start_caddy(name: str, network: str, root: Path, caddyfile: Path, isolation: str, created: list[str]) -> int:
    start_container([
        "docker", "run", "-d", "--name", name, "--platform", PLATFORM, "--network", network,
        "--network-alias", "wildstone.home.arpa", "--network-alias", "auth.wildstone.home.arpa",
        "--network-alias", "app.wildstone.home.arpa", "--network-alias", "arcane.wildstone.home.arpa",
        "--add-host", "host.docker.internal:host-gateway",
        "--label", f"wildstone.homarr.smoke={isolation}", "-p", "127.0.0.1::443",
        "-v", f"{caddyfile}:/etc/caddy/Caddyfile:ro", "-v", f"{root / 'caddy-data'}:/data",
        CADDY_IMAGE,
    ], name, created)
    return published_port(name, "443/tcp")


def probe_node_oidc_tls(network: str, ca_path: Path | None = None) -> CommandOutput:
    argv = ["docker", "run", "--rm", "--platform", PLATFORM, "--network", network]
    if ca_path is not None:
        argv.extend([
            "-v", f"{ca_path}:/run/wildstone/trust/caddy-local-root.crt:ro",
            "-e", "NODE_EXTRA_CA_CERTS=/run/wildstone/trust/caddy-local-root.crt",
        ])
    argv.extend([
        "--entrypoint", "node", IMAGE, "-e",
        "fetch('https://auth.wildstone.home.arpa/.well-known/openid-configuration')"
        ".then(r=>{if(!r.ok)throw new Error('status');return r.json()})"
        ".then(d=>{if(d.issuer!=='https://auth.wildstone.home.arpa')throw new Error('issuer')})"
        ".catch(e=>{console.error(e.cause?.code||e.code||'TLS_PROBE_FAILED');process.exit(1)})",
    ])
    return run_capture(argv, timeout=45, allowed=(0, 1))


def prove_missing_ca_bind_fails_closed(root: Path, network: str, project: str) -> None:
    missing_ca = root / "missing-caddy-local-root.crt"
    env_file = root / "missing-ca.env"
    env_file.write_text(
        f"HOMARR_APPDATA_PATH={root / 'appdata'}\n"
        f"WILDSTONE_ROUTING_NETWORK={network}\n"
        f"HOMARR_OIDC_CLIENT_SECRET_FILE={root / 'oidc'}\n"
        f"HOMARR_AUTH_SECRET_FILE={root / 'auth'}\n"
        f"HOMARR_ENCRYPTION_KEY_FILE={root / 'encryption'}\n"
        f"CADDY_PUBLIC_ROOT_CA_FILE={missing_ca}\n",
        encoding="utf-8",
    )
    result = run_capture([
        "docker", "compose", "-p", project, "--env-file", str(env_file),
        "-f", str(PROJECT / "compose.yaml"), "up", "-d",
    ], timeout=60, allowed=(0, 1))
    run([
        "docker", "compose", "-p", project, "--env-file", str(env_file),
        "-f", str(PROJECT / "compose.yaml"), "down", "--remove-orphans",
    ], timeout=60, allowed=(0, 1))
    if result.returncode == 0 or missing_ca.exists():
        raise SmokeError("missing Caddy CA did not fail closed")


def wait_container_health(name: str, timeout: int = 180) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        state = json.loads(run(["docker", "inspect", name], timeout=15))[0]["State"]
        if state.get("Health", {}).get("Status") == "healthy":
            return
        if not state.get("Running"):
            raise SmokeError("container exited before becoming healthy")
        time.sleep(1)
    raise SmokeError("container did not become healthy")


def create_oidc_key(root: Path) -> tuple[Path, dict[str, str]]:
    key = root / "oidc-signing.pem"
    run(["openssl", "genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048", "-out", str(key)], timeout=30)
    key.chmod(0o600)
    modulus = run(["openssl", "rsa", "-in", str(key), "-noout", "-modulus"], timeout=15).strip().split("=", 1)[1]
    return key, {"kty": "RSA", "use": "sig", "alg": "RS256", "kid": "wildstone-smoke-key",
                 "n": b64url(bytes.fromhex(modulus)), "e": b64url((65537).to_bytes(3, "big"))}


def find_named(values: object, name: str) -> dict:
    if not isinstance(values, list):
        raise SmokeError("expected list response")
    match = next((item for item in values if isinstance(item, dict) and item.get("name") == name), None)
    if not isinstance(match, dict):
        raise SmokeError("required named object absent [REDACTED]")
    return match


def parse_compose_rows(output: str) -> list[dict]:
    stripped = output.strip()
    if not stripped:
        return []
    if stripped.startswith("["):
        value = json.loads(stripped)
        return value if isinstance(value, list) else [value]
    return [json.loads(line) for line in stripped.splitlines()]


def assert_sensitive_values_absent(logs: dict[str, str], sensitive_values: dict[str, set[str]]) -> None:
    for category, values_to_scan in sensitive_values.items():
        for value in values_to_scan:
            leaking_log = next((name for name, log in logs.items() if value and value in log), None)
            if leaking_log is not None:
                raise SmokeError("generated credential appeared in runtime logs [REDACTED]")


def main() -> int:
    isolation = "wildstone-homarr-smoke-" + secrets.token_hex(8)
    network = isolation + "-routing"
    homarr = isolation + "-homarr"
    caddy = isolation + "-caddy"
    browser_name = isolation + "-browser"
    compose_project = isolation + "-recovery"
    missing_ca_project = isolation + "-missing-ca"
    root = Path(tempfile.mkdtemp(prefix=isolation + "-"))
    provider_root = Path(tempfile.mkdtemp(prefix=isolation + "-oidc-"))
    values = {"oidc": secrets.token_hex(32), "auth": secrets.token_hex(32), "encryption": secrets.token_hex(32)}
    runtime_basic_username = "recovery-" + secrets.token_hex(12)
    runtime_basic_password = secrets.token_urlsafe(32)
    runtime_basic_credential = base64.b64encode(
        f"{runtime_basic_username}:{runtime_basic_password}".encode("ascii")
    ).decode("ascii")
    generated_sensitive_values = {
        "service-secret": set(values.values()) | {
            base64.b64encode(f"homarr:{values['oidc']}".encode("ascii")).decode("ascii")
        },
        "recovery-auth": {runtime_basic_username, runtime_basic_password},
        "oidc": set(),
        "oidc-private-key": set(),
        "browser-session": set(),
    }
    created: list[str] = []
    browsers: list[Browser] = []
    retired_runtime_logs: dict[str, str] = {}
    evidence: dict[str, object] = {}
    failure = ""
    stage = "initialization"
    oidc_server: ThreadingHTTPServer | None = None
    oidc_thread: threading.Thread | None = None
    ssh_boundary = SshBoundaryServer()
    compose_file = root / "recovery.compose.yaml"
    try:
        (root / "appdata").mkdir(mode=0o700)
        (root / "caddy-data").mkdir(mode=0o700)
        (root / "independent-app").mkdir(mode=0o755)
        (root / "arcane-equivalent").mkdir(mode=0o755)
        (root / "independent-app/index.html").write_text("Caddy-routed independent app", encoding="ascii")
        (root / "arcane-equivalent/index.html").write_text("Arcane-equivalent authenticated recovery surface", encoding="ascii")
        for name, value in values.items():
            path = root / name
            path.write_text(value, encoding="ascii")
            path.chmod(0o600)
        compose_file.write_text(
            "services:\n"
            "  independent-app:\n"
            f"    image: {FIXTURE_IMAGE}\n"
            "    command: [sh, -c, 'exec httpd -f -p 8080 -h /site']\n"
            f"    volumes: ['{root / 'independent-app'}:/site:ro']\n"
            f"    networks: [{network}]\n"
            "  arcane-equivalent:\n"
            f"    image: {FIXTURE_IMAGE}\n"
            "    command: [sh, -c, 'exec httpd -f -p 8080 -h /site']\n"
            f"    volumes: ['{root / 'arcane-equivalent'}:/site:ro']\n"
            f"    networks: [{network}]\n"
            f"networks:\n  {network}:\n    external: true\n",
            encoding="utf-8",
        )
        stage = "runtime recovery verifier generation"
        basic_verifier = run(
            ["docker", "run", "--rm", "-i", CADDY_IMAGE, "caddy", "hash-password", "--algorithm", "bcrypt"],
            input_bytes=(runtime_basic_password + "\n").encode("ascii"),
        ).strip()
        if not basic_verifier.startswith("$2"):
            raise SmokeError("runtime Caddy verifier generation failed")
        generated_sensitive_values["recovery-auth"].update({runtime_basic_credential, basic_verifier})
        caddyfile = root / "Caddyfile"
        stage = "runtime fixture ownership preparation"
        run(["docker", "run", "--rm", "-v", f"{root}:/out", FIXTURE_IMAGE, "sh", "-c",
             "chown -R 0:0 /out/appdata /out/oidc /out/auth /out/encryption; chmod 700 /out/appdata; chmod 600 /out/oidc /out/auth /out/encryption"])
        stage = "OIDC signing key generation"
        private_key, jwk = create_oidc_key(provider_root)
        generated_sensitive_values["oidc-private-key"].update(private_key_sensitive_values(private_key.read_bytes()))
        oidc_server = ThreadingHTTPServer(("0.0.0.0", 0), OidcHandler)
        issuer = "https://auth.wildstone.home.arpa"
        caddyfile.write_text(
            "wildstone.home.arpa {\n  tls internal\n  reverse_proxy household-hub:7575\n}\n"
            "auth.wildstone.home.arpa {\n  tls internal\n"
            f"  reverse_proxy host.docker.internal:{oidc_server.server_address[1]}\n}}\n"
            "app.wildstone.home.arpa {\n  tls internal\n  reverse_proxy independent-app:8080\n}\n"
            "arcane.wildstone.home.arpa {\n"
            "  tls internal\n"
            f"  basic_auth {{\n    {runtime_basic_username} {basic_verifier}\n  }}\n"
            "  reverse_proxy arcane-equivalent:8080\n"
            "}\n", encoding="ascii",
        )
        root.chmod(0o711)
        OidcHandler.issuer = issuer
        OidcHandler.client_secret = values["oidc"]
        OidcHandler.private_key = private_key
        OidcHandler.jwk = jwk
        OidcHandler.codes = {}
        OidcHandler.access_tokens = {}
        OidcHandler.generated_sensitive_values = set()
        OidcHandler.observations = {"authorize": 0, "token": 0, "userinfo": 0, "basic": 0, "pkce": 0}
        oidc_thread = threading.Thread(target=oidc_server.serve_forever, daemon=True)
        oidc_thread.start()

        stage = "isolated network and service startup"
        run(["docker", "network", "create", "--label", f"wildstone.homarr.smoke={isolation}", network])
        stage = "missing Caddy CA fail-closed proof"
        prove_missing_ca_bind_fails_closed(root, network, missing_ca_project)
        stage = "recovery fixture Compose startup"
        run(["docker", "compose", "-p", compose_project, "-f", str(compose_file), "up", "-d"], timeout=120)  # docker compose up
        stage = "Caddy HTTPS OIDC startup"
        caddy_port = start_caddy(caddy, network, root, caddyfile, isolation, created)
        wait_https(caddy_port, "auth.wildstone.home.arpa", "/.well-known/openid-configuration")
        ca_path = root / "caddy-local-root.crt"
        run(["docker", "cp", f"{caddy}:/data/caddy/pki/authorities/local/root.crt", str(ca_path)], timeout=30)
        ca_path.chmod(0o644)
        if not ca_path.is_file():
            raise SmokeError("Caddy public CA was not published")
        first_ca = ca_path.read_bytes()
        stage = "untrusted Node HTTPS baseline probe"
        untrusted_probe = probe_node_oidc_tls(network)
        if untrusted_probe.returncode == 0 or "UNABLE_TO_GET_ISSUER_CERT_LOCALLY" not in untrusted_probe.stderr:
            raise SmokeError("untrusted Node HTTPS probe did not reproduce the expected CA failure")
        stage = "trusted Node HTTPS baseline probe"
        if probe_node_oidc_tls(network, ca_path).returncode != 0:
            raise SmokeError("Node did not trust Caddy public CA")
        stage = "Homarr CA1 startup"
        start_homarr(homarr, network, root, issuer, ca_path, created)
        stage = "Homarr health readiness"
        wait_container_health(homarr)
        stage = "running Homarr Node CA trust"
        homarr_tls_probe = run_capture([
            "docker", "exec", homarr, "node", "-e",
            "fetch('https://auth.wildstone.home.arpa/.well-known/openid-configuration')"
            ".then(r=>{if(!r.ok)process.exit(2)})"
            ".catch(e=>{console.error(e.cause?.code||e.code||'TLS_PROBE_FAILED');process.exit(1)})",
        ], timeout=30, allowed=(0, 1, 2))
        if homarr_tls_probe.returncode != 0:
            raise SmokeError("running Homarr Node did not trust Caddy public CA")
        stage = "pinned runtime inspection"
        homarr_inspect = json.loads(run(["docker", "inspect", homarr], timeout=15))[0]
        homarr_pid_ca1 = homarr_inspect.get("State", {}).get("Pid")
        if not isinstance(homarr_pid_ca1, int) or homarr_pid_ca1 <= 0:
            raise SmokeError("running Homarr process identity was unavailable")
        image_inspect = json.loads(run(["docker", "image", "inspect", IMAGE], timeout=15))[0]
        if homarr_inspect.get("Config", {}).get("Image") != IMAGE or homarr_inspect.get("Platform") != "linux":
            raise SmokeError("exact pinned Homarr image runtime inspection failed")
        if image_inspect.get("Architecture") != "amd64" or image_inspect.get("Os") != "linux":
            raise SmokeError("pinned Homarr image architecture inspection failed")
        stage = "Caddy route readiness"
        wait_https(caddy_port, "wildstone.home.arpa", "/api/health/live")
        provider_status, provider_body = https_request(caddy_port, "wildstone.home.arpa", "/api/auth/providers")
        provider_document = json.loads(provider_body)
        if provider_status != 200 or provider_document.get("oidc", {}).get("callbackUrl") != "https://wildstone.home.arpa/api/auth/callback/oidc":
            raise SmokeError("production-shaped TLS and forwarded origin callback failed")
        if wait_https(caddy_port, "app.wildstone.home.arpa", "/") != b"Caddy-routed independent app":
            raise SmokeError("independent Caddy route body mismatch")

        stage = "browser container startup"
        start_container([
            "docker", "run", "-d", "--name", browser_name, "--platform", PLATFORM, "--network", network,
            "--add-host", "host.docker.internal:host-gateway", "--label", f"wildstone.homarr.smoke={isolation}",
            "--user", "root", "-v", f"{ca_path}:/usr/local/share/ca-certificates/wildstone-local.crt:ro",
            "-e", "SE_NODE_OVERRIDE_MAX_SESSIONS=true", "-e", "SE_NODE_MAX_SESSIONS=2",
            "--shm-size", "2g", "-p", "127.0.0.1::4444", "--entrypoint", "sh", BROWSER_IMAGE,
            "-c", "update-ca-certificates >/dev/null && "
            "install -d /home/seluser/.pki/nssdb && "
            "if [ ! -f /home/seluser/.pki/nssdb/cert9.db ]; then "
            "certutil -N --empty-password -d sql:/home/seluser/.pki/nssdb; fi && "
            "certutil -A -d sql:/home/seluser/.pki/nssdb -n Wildstone-Smoke-CA -t 'C,,' "
            "-i /usr/local/share/ca-certificates/wildstone-local.crt && exec /opt/bin/entry_point.sh",
        ], browser_name, created)
        webdriver_port = published_port(browser_name, "4444/tcp")
        stage = "browser readiness"
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            try:
                connection = http.client.HTTPConnection("127.0.0.1", webdriver_port, timeout=3)
                connection.request("GET", "/status")
                status = json.loads(connection.getresponse().read(MAX_OUTPUT)).get("value", {}).get("ready")
                connection.close()
                if status:
                    break
            except (OSError, json.JSONDecodeError, http.client.HTTPException):
                pass
            time.sleep(1)
        else:
            raise SmokeError("browser did not become ready")

        stage = "administrator browser session creation"
        admin = Browser(webdriver_port)
        browsers.append(admin)
        stage = "supported onboarding claim"
        admin.navigate("https://wildstone.home.arpa/init")
        claim = admin.fetch("/api/onboarding/claim", method="POST")
        if claim.get("status") != 200:
            if "ERR_CERT" in admin.source() or "Privacy error" in admin.source():
                raise SmokeError("browser did not trust installed Caddy CA")
            raise SmokeError("supported onboarding claim failed")
        admin.trpc("onboard.nextStep")
        admin.trpc("group.createInitialExternalGroup", {"name": "wildstone_owners"})

        stage = "CA1 administrator OIDC login"
        OidcHandler.selected_user = "admin"
        admin_session = admin.login()
        stage = "administrator session secret inventory"
        generated_sensitive_values["browser-session"].update(admin.cookie_values())
        permissions = admin_session.get("user", {}).get("permissions", [])
        if "admin" not in permissions or admin_session.get("user", {}).get("name") != "smokeowner":
            raise SmokeError("first external administrator login did not receive admin authority and claims")

        stage = "supported onboarding completion"
        setup = admin.trpc("onboard.completeSetup", {
            "server": {"defaultLocale": "en", "defaultColorScheme": "dark", "themeId": "default", "analyticsEnabled": False},
            "board": {"name": "household", "layoutPreset": "balanced", "leftSidebar": False, "rightSidebar": False},
            "selectedIntegrationIds": [], "selectedAppIds": [], "integrations": [], "selectedDockerSourceIds": [],
            "selectedWidgetKinds": [],
            "apps": [
                {"sourceId": "wildstone-jellyfin", "name": "Jellyfin", "href": "https://tv.wildstone.home.arpa", "iconUrl": "https://cdn.jsdelivr.net/gh/homarr-labs/dashboard-icons/svg/jellyfin.svg"},
                {"sourceId": "wildstone-photos", "name": "Photos", "href": "https://photos.wildstone.home.arpa", "iconUrl": "https://cdn.jsdelivr.net/gh/homarr-labs/dashboard-icons/svg/immich.svg"},
                {"sourceId": "wildstone-recipes", "name": "Recipes", "href": "https://recipes.wildstone.home.arpa", "iconUrl": "https://cdn.jsdelivr.net/gh/homarr-labs/dashboard-icons/svg/mealie.svg"},
            ],
        })
        if not isinstance(setup, dict) or not isinstance(setup.get("boardId"), str):
            raise SmokeError("supported onboarding did not create the household board")
        household_id = setup["boardId"]
        groups = admin.trpc("group.selectable", {"withPermissions": True})
        everyone = find_named(groups, "everyone")
        owners = find_named(groups, "wildstone_owners")
        if "admin" not in owners.get("permissions", []):
            raise SmokeError("wildstone_owners was not the current-image external administrator group")
        group_inventory = admin.trpc("group.getAll")
        owner_inventory = find_named(group_inventory, "wildstone_owners")
        if not any(member.get("name") == "smokeowner" for member in owner_inventory.get("members", [])):
            raise SmokeError("first external administrator was not synchronized into wildstone_owners")
        stage = "admin board creation"
        admin.trpc("board.saveGroupBoardPermissions", {
            "entityId": household_id, "permissions": [{"principalId": everyone["id"], "permission": "view"}],
        })
        expected_household_items = {
            "Jellyfin": "https://tv.wildstone.home.arpa",
            "Photos": "https://photos.wildstone.home.arpa",
            "Recipes": "https://recipes.wildstone.home.arpa",
        }
        household_board = admin.trpc("board.getBoardByName", {"name": "household"})
        selectable_apps = admin.trpc_void("app.selectable")
        if not isinstance(household_board, dict) or not isinstance(selectable_apps, list):
            raise SmokeError("supported household board read-back returned invalid data")
        board_app_ids = {
            item.get("options", {}).get("appId")
            for item in household_board.get("items", [])
            if isinstance(item, dict) and item.get("kind") == "app" and isinstance(item.get("options"), dict)
        }
        observed_household_items = {
            app["name"]: app["href"]
            for app in selectable_apps
            if isinstance(app, dict) and app.get("id") in board_app_ids
            and app.get("name") in expected_household_items and isinstance(app.get("href"), str)
        }
        if observed_household_items != expected_household_items:
            raise SmokeError("persisted household items did not match the required names and URLs")
        admin.navigate("https://wildstone.home.arpa/boards/household")
        household_source = admin.source()
        if any(name not in household_source or url not in household_source for name, url in expected_household_items.items()):
            raise SmokeError("household board did not render the persisted names and URLs")
        admin_board = admin.trpc("board.createBoard", {"name": "administration", "columnCount": 10, "isPublic": False})
        arcane = admin.trpc("app.create", {
            "name": "Arcane", "description": "Separate local administrator login", "iconUrl": "https://cdn.jsdelivr.net/gh/homarr-labs/dashboard-icons/svg/docker.svg",
            "href": "https://arcane.wildstone.home.arpa", "pingUrl": None,
        })
        admin.trpc("board.addItem", {"boardId": admin_board["boardId"], "kind": "app", "options": {"appId": arcane["appId"]}, "integrationIds": []})
        admin.trpc("board.saveGroupBoardPermissions", {
            "entityId": admin_board["boardId"], "permissions": [{"principalId": owners["id"], "permission": "view"}],
        })
        admin_catalog = admin.trpc("board.catalog")
        if {board.get("name") for board in admin_catalog} != {"household", "administration"}:
            raise SmokeError("administrator board catalog did not contain both supported boards")
        stage = "admin board render"
        admin.navigate("https://wildstone.home.arpa/boards/administration")
        if "Arcane" not in admin.source():
            raise SmokeError("admin user rendered Arcane tile proof failed")
        admin.navigate("https://arcane.wildstone.home.arpa/")
        if "Arcane-equivalent authenticated recovery surface" in admin.source():
            raise SmokeError("Homarr administrator session crossed into the separate Arcane authority")
        admin.navigate("https://wildstone.home.arpa/boards/administration")

        stage = "rotate Caddy to CA2 with Homarr still running"
        retired_runtime_logs["caddy-ca1"] = run_capture(
            ["docker", "logs", "--tail", "10000", caddy], timeout=30,
        ).combined
        run(["docker", "rm", "-f", caddy], timeout=30)
        created.remove(caddy)
        run(["docker", "run", "--rm", "-v", f"{root / 'caddy-data'}:/out", FIXTURE_IMAGE,
             "chown", "-R", f"{os.getuid()}:{os.getgid()}", "/out"], timeout=30)
        shutil.rmtree(root / "caddy-data")
        (root / "caddy-data").mkdir(mode=0o700)
        caddy_port = start_caddy(caddy, network, root, caddyfile, isolation, created)
        wait_https(caddy_port, "auth.wildstone.home.arpa", "/.well-known/openid-configuration")
        wait_https(caddy_port, "wildstone.home.arpa", "/api/health/live")
        ca2_path = root / "caddy-local-root-ca2.crt"
        run(["docker", "cp", f"{caddy}:/data/caddy/pki/authorities/local/root.crt", str(ca2_path)], timeout=30)
        ca2_path.chmod(0o644)
        ca2_bytes = ca2_path.read_bytes()
        if not ca2_bytes or hashlib.sha256(ca2_bytes).digest() == hashlib.sha256(first_ca).digest():
            raise SmokeError("CA rotation did not publish a new public root")
        retired_runtime_logs["browser-ca1"] = run_capture(
            ["docker", "logs", "--tail", "10000", browser_name], timeout=30,
        ).combined
        admin.close()
        run(["docker", "rm", "-f", browser_name], timeout=30)
        created.remove(browser_name)
        start_container([
            "docker", "run", "-d", "--name", browser_name, "--platform", PLATFORM, "--network", network,
            "--add-host", "host.docker.internal:host-gateway", "--label", f"wildstone.homarr.smoke={isolation}",
            "--user", "root", "-v", f"{ca2_path}:/usr/local/share/ca-certificates/wildstone-local.crt:ro",
            "-e", "SE_NODE_OVERRIDE_MAX_SESSIONS=true", "-e", "SE_NODE_MAX_SESSIONS=2",
            "--shm-size", "2g", "-p", "127.0.0.1::4444", "--entrypoint", "sh", BROWSER_IMAGE,
            "-c", "update-ca-certificates >/dev/null && "
            "install -d /home/seluser/.pki/nssdb && "
            "if [ ! -f /home/seluser/.pki/nssdb/cert9.db ]; then "
            "certutil -N --empty-password -d sql:/home/seluser/.pki/nssdb; fi && "
            "certutil -A -d sql:/home/seluser/.pki/nssdb -n Wildstone-Smoke-CA2 -t 'C,,' "
            "-i /usr/local/share/ca-certificates/wildstone-local.crt && exec /opt/bin/entry_point.sh",
        ], browser_name, created)
        webdriver_port = published_port(browser_name, "4444/tcp")
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            try:
                connection = http.client.HTTPConnection("127.0.0.1", webdriver_port, timeout=3)
                connection.request("GET", "/status")
                status = json.loads(connection.getresponse().read(MAX_OUTPUT)).get("value", {}).get("ready")
                connection.close()
                if status:
                    break
            except (OSError, json.JSONDecodeError, http.client.HTTPException):
                pass
            time.sleep(1)
        else:
            raise SmokeError("CA2 browser did not become ready")

        stage = "running Homarr CA1 fresh OIDC refusal"
        OidcHandler.selected_user = "admin"
        observations_before_rotation = dict(OidcHandler.observations)
        stale_file_browser = Browser(webdriver_port)
        browsers.append(stale_file_browser)
        assert_fresh_oidc_tls_refusal(
            stale_file_browser, homarr, observations_before_rotation,
            retired_runtime_logs, "homarr-ca1-after-caddy-ca2",
        )
        stale_file_browser.close()

        stage = "replace public CA with CA2 without Homarr recreation"
        with ca_path.open("r+b") as public_root:
            public_root.seek(0)
            public_root.write(ca2_bytes)
            public_root.truncate()
            public_root.flush()
            os.fsync(public_root.fileno())
        ca_path.chmod(0o644)
        expected_ca2_digest = hashlib.sha256(ca2_bytes).hexdigest()
        mounted_ca_digest = run([
            "docker", "exec", homarr, "sha256sum", "/run/wildstone/trust/caddy-local-root.crt",
        ], timeout=15).split()[0]
        if mounted_ca_digest != expected_ca2_digest:
            raise SmokeError("running Homarr did not observe the replaced public CA file")

        stage = "running Homarr Auth.js reloads replaced CA2"
        homarr_after_file_replace = json.loads(run(["docker", "inspect", homarr], timeout=15))[0]
        if homarr_after_file_replace.get("State", {}).get("Pid") != homarr_pid_ca1:
            raise SmokeError("Homarr process changed during the CA1 to CA2 lifecycle")
        observations_before_dynamic_reload = dict(OidcHandler.observations)
        OidcHandler.selected_user = "admin"
        dynamic_reload_deadline = time.monotonic() + 65
        dynamic_session: dict | None = None
        dynamically_reloaded_browser: Browser | None = None
        while time.monotonic() < dynamic_reload_deadline:
            candidate_browser = Browser(webdriver_port)
            browsers.append(candidate_browser)
            candidate_browser.navigate("https://wildstone.home.arpa/auth/login")
            try:
                candidate_session = candidate_browser.login()
            except SmokeError:
                candidate_browser.close()
                if https_request(caddy_port, "wildstone.home.arpa", "/api/health/live")[0] != 200:
                    raise SmokeError("Homarr became unhealthy during bounded dynamic CA reload") from None
                time.sleep(1)
                continue
            dynamic_session = candidate_session
            dynamically_reloaded_browser = candidate_browser
            break
        if dynamic_session is None or dynamically_reloaded_browser is None:
            raise SmokeError("running Homarr Auth.js did not dynamically trust replaced CA2")
        generated_sensitive_values["browser-session"].update(dynamically_reloaded_browser.cookie_values())
        if "admin" not in dynamic_session.get("user", {}).get("permissions", []):
            raise SmokeError("running Homarr Auth.js did not dynamically trust replaced CA2")
        for observation in ("token", "userinfo", "basic", "pkce"):
            if OidcHandler.observations[observation] <= observations_before_dynamic_reload[observation]:
                raise SmokeError("dynamic CA2 Auth.js login did not complete the OIDC protocol")
        dynamically_reloaded_browser.close()

        stage = "force-recreate Homarr with CA2"
        retired_runtime_logs["homarr-ca1-dynamic-ca2-retired"] = run_capture(
            ["docker", "logs", "--tail", "10000", homarr], timeout=30,
        ).combined
        run(["docker", "rm", "-f", homarr], timeout=30)
        created.remove(homarr)
        start_homarr(homarr, network, root, issuer, ca_path, created)
        wait_container_health(homarr)
        wait_https(caddy_port, "wildstone.home.arpa", "/api/health/live")
        recreated_homarr = json.loads(run(["docker", "inspect", homarr], timeout=15))[0]
        if recreated_homarr.get("State", {}).get("Pid") == homarr_pid_ca1:
            raise SmokeError("Homarr force-recreation did not replace the CA1 process")

        stage = "CA2 post-recreation fresh OIDC login"
        ca2_admin = Browser(webdriver_port)
        browsers.append(ca2_admin)
        ca2_admin.navigate("https://wildstone.home.arpa/auth/login")
        OidcHandler.selected_user = "admin"
        ca2_admin_session = ca2_admin.login()
        generated_sensitive_values["browser-session"].update(ca2_admin.cookie_values())
        if "admin" not in ca2_admin_session.get("user", {}).get("permissions", []):
            raise SmokeError("fresh CA2 OIDC login did not restore administrator authority")
        if {board.get("name") for board in ca2_admin.trpc("board.catalog")} != {"household", "administration"}:
            raise SmokeError("persisted boards were unavailable after CA2 Homarr recreation")
        ca2_admin.navigate("https://wildstone.home.arpa/boards/administration")
        if "Arcane" not in ca2_admin.source():
            raise SmokeError("administrator board did not survive CA2 Homarr recreation")
        admin = ca2_admin

        stage = "ordinary login and ACL"
        ordinary = Browser(webdriver_port)
        browsers.append(ordinary)
        ordinary.navigate("https://wildstone.home.arpa/auth/login")
        OidcHandler.selected_user = "ordinary"
        ordinary_session = ordinary.login()
        generated_sensitive_values["browser-session"].update(ordinary.cookie_values())
        if ordinary_session.get("user", {}).get("name") != "householduser" or "admin" in ordinary_session.get("user", {}).get("permissions", []):
            raise SmokeError("ordinary external user claims or permissions were incorrect")
        ordinary_catalog = ordinary.trpc("board.catalog")
        if [board.get("name") for board in ordinary_catalog] != ["household"]:
            raise SmokeError("ordinary user denied administration board catalog proof failed")
        ordinary.navigate("https://wildstone.home.arpa/boards/administration")
        if "Arcane" in ordinary.source():
            raise SmokeError("ordinary user rendered the administrator Arcane tile")

        stage = "logout and second login"
        admin.navigate("https://wildstone.home.arpa/")
        protected = admin.trpc("group.selectable", {"withPermissions": True})
        if not protected:
            raise SmokeError("authenticated protected access failed")
        admin.logout()
        session_after_logout = admin.fetch("/api/auth/session")
        logged_out_document = json.loads(str(session_after_logout.get("body", "{}")))
        if isinstance(logged_out_document, dict) and logged_out_document.get("user"):
            raise SmokeError("local logout invalidated session proof failed")
        denied = admin.fetch("/api/trpc/group.getAll", method="POST", value={"json": None})
        if denied.get("status") == 200:
            raise SmokeError("protected access remained after local logout")
        OidcHandler.selected_user = "ordinary"  # Existing provider session must keep the admin identity.
        second_session = admin.login()
        generated_sensitive_values["browser-session"].update(admin.cookie_values())
        if "admin" not in second_session.get("user", {}).get("permissions", []):
            raise SmokeError("second fresh login did not restore the administrator Homarr session")

        stage = "persistence recreation"
        run(["docker", "exec", homarr, "sh", "-c", "printf persistence > /appdata/wildstone-persistence-sentinel"], timeout=15)
        retired_runtime_logs["homarr-ca2-before-persistence-recreation"] = run_capture(
            ["docker", "logs", "--tail", "10000", homarr], timeout=30,
        ).combined
        run(["docker", "rm", "-f", homarr], timeout=30)
        created.remove(homarr)
        start_homarr(homarr, network, root, issuer, ca_path, created)
        wait_container_health(homarr)
        marker = run(["docker", "exec", homarr, "cat", "/appdata/wildstone-persistence-sentinel"], timeout=15)
        if marker != "persistence" or not second_session.get("user"):
            raise SmokeError("persistence across force-recreate failed")
        admin.navigate("https://wildstone.home.arpa/boards/administration")
        if "Arcane" not in admin.source():
            raise SmokeError("authenticated board state did not survive recreation")

        observations = OidcHandler.observations
        if min(observations["authorize"], observations["token"], observations["userinfo"], observations["basic"], observations["pkce"]) < 5:
            raise SmokeError("complete OIDC protocol was not observed for all successful browser sessions")

        stage = "Homarr-down recovery"
        run(["docker", "stop", homarr], timeout=30)
        if https_request(caddy_port, "app.wildstone.home.arpa", "/") != (200, b"Caddy-routed independent app"):
            raise SmokeError("Caddy-routed application failed while Homarr was stopped")
        if https_request(caddy_port, "arcane.wildstone.home.arpa", "/")[0] != 401:
            raise SmokeError("Arcane-equivalent recovery surface was not independently authenticated")
        arcane_status, arcane_body = https_request(
            caddy_port, "arcane.wildstone.home.arpa", "/", authorization="Basic " + runtime_basic_credential,
        )
        if arcane_status != 200 or arcane_body != b"Arcane-equivalent authenticated recovery surface":
            raise SmokeError("Arcane-equivalent authenticated recovery surface failed while Homarr was stopped")
        observe_ssh_boundary(ssh_boundary.port)
        compose_before = parse_compose_rows(run(["docker", "compose", "-p", compose_project, "-f", str(compose_file), "ps", "--format", "json"]))
        before_ids = {row["Service"]: row["ID"] for row in compose_before}
        run(["docker", "compose", "-p", compose_project, "-f", str(compose_file), "up", "-d", "--force-recreate"], timeout=120)  # docker compose up
        compose_after = parse_compose_rows(run(["docker", "compose", "-p", compose_project, "-f", str(compose_file), "ps", "--format", "json"]))
        after_ids = {row["Service"]: row["ID"] for row in compose_after}
        if set(before_ids) != {"independent-app", "arcane-equivalent"} or any(before_ids[name] == after_ids.get(name) for name in before_ids):
            raise SmokeError("direct Compose inspection and recreation were not independent of Homarr")
        if https_request(caddy_port, "app.wildstone.home.arpa", "/") != (200, b"Caddy-routed independent app"):
            raise SmokeError("independent application route failed after direct Compose recreation")

        stage = "runtime credential log scan"
        for browser in browsers:
            generated_sensitive_values["browser-session"].update(browser.cookie_values())
            generated_sensitive_values["browser-session"].update(browser.sensitive_values)
        generated_sensitive_values["oidc"].update(OidcHandler.generated_sensitive_values)
        runtime_logs = dict(retired_runtime_logs)
        runtime_logs.update({
            name: run_capture(["docker", "logs", "--tail", "10000", name], timeout=30).combined
            for name in created
        })
        runtime_logs.update({
            f"compose:{row['Service']}": run_capture(
                ["docker", "logs", "--tail", "10000", row["ID"]], timeout=30,
            ).combined
            for row in compose_after
        })
        assert_sensitive_values_absent(runtime_logs, generated_sensitive_values)

        evidence = {
            "cleanup": "pending", "health": "live", "platform": PLATFORM,
            "tls": {"issuer": "exact HTTPS auth.wildstone.home.arpa through Caddy",
                    "trust": "Node, Homarr custom dispatcher, and browser used only exported public CAs",
                    "negative": "running Homarr/Auth.js failed closed while the CA1 file remained mounted",
                    "rotation": "running Homarr/Auth.js lifecycle, not a pre-start generic Node probe; CA1 login passed; CA2 failed with CA1 mounted; Homarr/Auth.js dynamically reloaded CA2 after in-place public-root replacement; force-recreation still passed with CA2 after dynamic Auth.js reload",
                    "missing": "missing public-root bind failed closed"},
            "oidc": {"flow": "five completed browser authorization-code logins across CA1 and CA2", "pkce": "S256 challenge and verifier validated",
                     "token_auth": "client_secret_basic validated", "claims": "first external administrator and ordinary user synchronized",
                     "logout": "local logout invalidated session; provider session remained; second fresh Homarr login completed"},
            "boards": {"onboarding": "supported current-image claim and tRPC read-back/render path",
                       "household_items": len(observed_household_items),
                       "admin": "admin user rendered Arcane tile", "ordinary": "ordinary user denied administration board",
                       "authority": "Homarr administrator session did not authenticate to Arcane-equivalent route"},
            "recovery": {"application": "Caddy-routed independent app", "arcane": "separately authenticated equivalent route",
                         "compose": "inspection and force recreation without Homarr", "ssh": "host-namespace SSH banner boundary survived"},
            "persistence": "database, boards, ACLs, session, and sentinel survived recreation",
        }
        assert_sensitive_values_absent({"evidence": json.dumps(evidence, sort_keys=True)}, generated_sensitive_values)
    except (SmokeError, OSError, ValueError, KeyError, TypeError, json.JSONDecodeError, ssl.SSLError) as error:
        failure = redacted_failure(stage, error)
        if stage in (
            "CA1 administrator OIDC login",
            "CA2 post-recreation fresh OIDC login",
        ) and homarr in created:
            try:
                diagnostic = run_capture(["docker", "logs", "--tail", "1000", homarr], timeout=30).combined
                marker = next((value for value in (
                    "UNABLE_TO_GET_ISSUER_CERT_LOCALLY", "ERR_TLS_CERT_ALTNAME_INVALID", "ENOTFOUND",
                    "ECONNREFUSED", "fetch failed", "OAuthCallbackError",
                ) if value in diagnostic), "unknown")
                if stage.startswith("CA1"):
                    prefix = "CA1 administrator OIDC login"
                elif stage.startswith("running"):
                    prefix = "running Homarr Auth.js reloads replaced CA2"
                else:
                    prefix = "CA2 post-recreation fresh OIDC login"
                failure = f"{prefix}: fixed diagnostic marker {marker} [REDACTED]"
            except SmokeError:
                pass
    finally:
        for browser in reversed(browsers):
            browser.close()
        if oidc_server is not None:
            oidc_server.shutdown()
            oidc_server.server_close()
        if oidc_thread is not None:
            oidc_thread.join(timeout=5)
        ssh_boundary.close()
        try:
            run(["docker", "compose", "-p", compose_project, "-f", str(compose_file), "down", "--remove-orphans"], timeout=120, allowed=(0, 1))
        except SmokeError:
            pass
        for name in reversed(created):
            try:
                run(["docker", "rm", "-f", name], timeout=30, allowed=(0, 1))
            except SmokeError:
                pass
        try:
            run(["docker", "network", "rm", network], timeout=30, allowed=(0, 1))
        except SmokeError:
            pass
        try:
            run(["docker", "run", "--rm", "-v", f"{root}:/out", FIXTURE_IMAGE,
                 "chown", "-R", f"{os.getuid()}:{os.getgid()}", "/out"], timeout=30, allowed=(0, 1))
        except SmokeError:
            pass
        shutil.rmtree(root, ignore_errors=True)
        shutil.rmtree(provider_root, ignore_errors=True)
    remaining_names = run(["docker", "ps", "-a", "--format", "{{.Names}}"], timeout=15).splitlines()
    network_inspect = run(["docker", "network", "inspect", network], timeout=15, allowed=(0, 1)).strip()
    owned_remaining = [name for name in remaining_names if name.startswith(isolation)]
    if owned_remaining or network_inspect not in ("", "[]") or root.exists() or provider_root.exists():
        print(json.dumps({"result": "failed", "stage": "cleanup"}, sort_keys=True), file=sys.stderr)
        return 1
    if failure:
        print(json.dumps({"result": "failed", "stage": failure}, sort_keys=True), file=sys.stderr)
        return 1
    evidence["cleanup"] = "all exact owned containers, Compose resources, network, browsers, and paths absent"
    print(json.dumps({"result": "passed", "evidence": evidence}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
