#!/usr/bin/env python3
"""Real isolated Homarr startup, persistence, OIDC-surface, and cleanup smoke."""
from __future__ import annotations

import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import signal
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import parse_qs, urlencode, urlparse

IMAGE = "ghcr.io/homarr-labs/homarr:v2.15.0@sha256:0ea7b4fcefdb21c4fbaffcb8195f5644fbcd32123cc1558d4dd2ed11f9081883"
FIXTURE_IMAGE = "docker.io/library/busybox@sha256:66a6306db78bf2dbf3487f293aa8d6990d8e506fdffab9cc43fe422becf886e4"
PLATFORM = "linux/amd64"
MAX_OUTPUT = 1024 * 1024
class SmokeError(RuntimeError):
    pass


def run(argv: list[str], *, timeout: int = 180, allowed: tuple[int, ...] = (0,)) -> str:
    process = subprocess.Popen(
        argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=False, start_new_session=True, close_fds=True,
        env={"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
             "DOCKER_CONFIG": os.environ.get("DOCKER_CONFIG", str(Path.home() / ".docker"))},
    )
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        stdout, stderr = process.communicate(timeout=5)
        raise SmokeError("bounded subprocess timed out") from None
    finally:
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    if len(stdout) > MAX_OUTPUT or len(stderr) > MAX_OUTPUT:
        raise SmokeError("bounded subprocess output exceeded limit")
    if process.returncode not in allowed:
        raise SmokeError("bounded subprocess failed")
    return stdout.decode("utf-8", "replace")


def request(
    port: int, path: str, *, method: str = "GET", headers: dict[str, str] | None = None,
    body: bytes | None = None,
) -> tuple[int, bytes, list[tuple[str, str]]]:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        connection.request(method, path, body=body, headers=headers or {})
        response = connection.getresponse()
        body = response.read(MAX_OUTPUT + 1)
        if len(body) > MAX_OUTPUT:
            raise SmokeError("HTTP body exceeded limit")
        return response.status, body, response.getheaders()
    finally:
        connection.close()


def wait_http(port: int, path: str, timeout: int = 180) -> bytes:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            status, body, _ = request(port, path)
            if status == 200:
                return body
        except (OSError, http.client.HTTPException):
            pass
        time.sleep(1)
    raise SmokeError("real live health did not become ready")


def published_port(container: str) -> int:
    value = run(["docker", "port", container, "7575/tcp"], timeout=15).strip()
    return int(value.rsplit(":", 1)[1])


class OidcHandler(BaseHTTPRequestHandler):
    issuer = ""
    token_observation: dict[str, str] = {}

    def log_message(self, _format: str, *_args: object) -> None:
        return

    def _json(self, status: int, value: object) -> None:
        body = json.dumps(value).encode("ascii")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802 - stdlib handler API
        if self.path == "/.well-known/openid-configuration":
            self._json(200, {
                "issuer": self.issuer,
                "authorization_endpoint": self.issuer + "/authorize",
                "token_endpoint": self.issuer + "/token",
                "userinfo_endpoint": self.issuer + "/userinfo",
                "jwks_uri": self.issuer + "/jwks",
                "response_types_supported": ["code"],
                "subject_types_supported": ["public"],
                "id_token_signing_alg_values_supported": ["RS256"],
                "code_challenge_methods_supported": ["S256"],
                "token_endpoint_auth_methods_supported": ["client_secret_basic"],
            })
        elif self.path == "/jwks":
            self._json(200, {"keys": []})
        else:
            self._json(404, {"error": "not_found"})

    def do_POST(self) -> None:  # noqa: N802 - stdlib handler API
        length = min(int(self.headers.get("Content-Length", "0")), MAX_OUTPUT)
        body = self.rfile.read(length).decode("ascii", "replace")
        if self.path == "/token":
            type(self).token_observation = {
                "authorization": self.headers.get("Authorization", ""),
                "body": body,
            }
            self._json(400, {"error": "invalid_grant"})
        else:
            self._json(404, {"error": "not_found"})


def start_homarr(
    name: str, network: str, root: Path, secret_values: dict[str, str], issuer: str,
    created: list[str],
) -> int:
    argv = [
        "docker", "run", "-d", "--name", name, "--platform", PLATFORM,
        "--network", network, "--network-alias", "household-hub",
        "--add-host", "host.docker.internal:host-gateway",
        "--label", f"wildstone.homarr.smoke={name}",
        "--security-opt", "no-new-privileges:true",
        "--tmpfs", "/tmp:size=32m,mode=1777",
        "-v", f"{root / 'appdata'}:/appdata",
        "-v", f"{root / 'oidc'}:/run/secrets/homarr_oidc_client_secret:ro",
        "-v", f"{root / 'auth'}:/run/secrets/homarr_auth_secret:ro",
        "-v", f"{root / 'encryption'}:/run/secrets/homarr_encryption_key:ro",
        "-e", "AUTH_PROVIDERS=oidc", "-e", f"AUTH_OIDC_ISSUER={issuer}",
        "-e", "AUTH_OIDC_CLIENT_ID=homarr", "-e", "AUTH_OIDC_CLIENT_NAME=Wildstone",
        "-e", "AUTH_OIDC_CLIENT_SECRET_FILE=/run/secrets/homarr_oidc_client_secret",
        "-e", "AUTH_OIDC_SCOPE_OVERWRITE=openid profile email groups",
        "-e", "AUTH_OIDC_GROUPS_ATTRIBUTE=groups",
        "-e", "AUTH_OIDC_NAME_ATTRIBUTE_OVERWRITE=preferred_username",
        "-e", "AUTH_OIDC_FORCE_USERINFO=true",
        "-e", "AUTH_OIDC_TOKEN_ENDPOINT_AUTH_METHOD=client_secret_basic",
        "-e", "AUTH_SECRET_FILE=/run/secrets/homarr_auth_secret",
        "-e", "SECRET_ENCRYPTION_KEY_FILE=/run/secrets/homarr_encryption_key",
        "-e", "AUTH_TRUST_HOST=true", "-e", "AUTH_URL=https://wildstone.home.arpa",
        "-p", "127.0.0.1::7575", IMAGE,
    ]
    run(argv, timeout=300)
    created.append(name)
    port = published_port(name)
    wait_http(port, "/api/health/live")
    logs = run(["docker", "logs", name], timeout=15)
    if any(value in logs for value in secret_values.values()):
        raise SmokeError("secret appeared in container logs")
    return port


def main() -> int:
    isolation = "wildstone-homarr-smoke-" + secrets.token_hex(8)
    network = isolation + "-routing"
    homarr = isolation + "-homarr"
    fixture = isolation + "-independent"
    root = Path(tempfile.mkdtemp(prefix=isolation + "-"))
    values = {"oidc": secrets.token_hex(32), "auth": secrets.token_hex(32), "encryption": secrets.token_hex(32)}
    created: list[str] = []
    evidence: dict[str, object] = {}
    failure = ""
    oidc_server = ThreadingHTTPServer(("0.0.0.0", 0), OidcHandler)
    oidc_port = oidc_server.server_address[1]
    issuer = f"http://host.docker.internal:{oidc_port}"
    OidcHandler.issuer = issuer
    OidcHandler.token_observation = {}
    oidc_thread = threading.Thread(target=oidc_server.serve_forever, daemon=True)
    oidc_thread.start()
    try:
        (root / "appdata").mkdir(mode=0o700)
        root.chmod(0o711)
        for name, value in values.items():
            path = root / name
            path.write_text(value, encoding="ascii")
            path.chmod(0o600)
        run(["docker", "run", "--rm", "-v", f"{root}:/out", FIXTURE_IMAGE, "sh", "-c",
             "chown -R 0:0 /out; chmod 700 /out /out/appdata; chmod 600 /out/oidc /out/auth /out/encryption"])
        run(["docker", "network", "create", "--label", f"wildstone.homarr.smoke={isolation}", network])
        run(["docker", "run", "-d", "--name", fixture, "--network", network,
             "--label", f"wildstone.homarr.smoke={isolation}", "-p", "127.0.0.1::8080",
             FIXTURE_IMAGE, "sh", "-c", "printf independent > /tmp/index.html; exec httpd -f -p 8080 -h /tmp"])
        created.append(fixture)
        port = start_homarr(homarr, network, root, values, issuer, created)
        inspect = json.loads(run(["docker", "inspect", homarr]))[0]
        if inspect["Platform"] != "linux" or inspect["Config"]["Image"] != IMAGE:
            raise SmokeError("pinned image/platform observation failed")
        if inspect["HostConfig"]["PortBindings"]["7575/tcp"][0]["HostIp"] != "127.0.0.1":
            raise SmokeError("smoke publication was not loopback-only")
        forwarded = {"X-Forwarded-Proto": "https", "X-Forwarded-Host": "wildstone.home.arpa", "Host": "wildstone.home.arpa"}
        status, providers, _ = request(port, "/api/auth/providers", headers=forwarded)
        parsed = json.loads(providers)
        oidc = parsed.get("oidc", {})
        if status != 200 or oidc.get("callbackUrl") != "https://wildstone.home.arpa/api/auth/callback/oidc":
            raise SmokeError("production-shaped forwarded OIDC origin failed")
        csrf_status, csrf_body, csrf_headers = request(port, "/api/auth/csrf", headers=forwarded)
        csrf = json.loads(csrf_body).get("csrfToken", "")
        cookies = [value.split(";", 1)[0] for key, value in csrf_headers if key.lower() == "set-cookie"]
        if csrf_status != 200 or not csrf or not cookies:
            raise SmokeError("Auth.js CSRF setup failed")
        signin_body = urlencode({"csrfToken": csrf, "callbackUrl": "https://wildstone.home.arpa/"}).encode("ascii")
        signin_headers = dict(forwarded)
        signin_headers.update({"Content-Type": "application/x-www-form-urlencoded", "Cookie": "; ".join(cookies)})
        signin_status, signin_body_raw, signin_response_headers = request(
            port, "/api/auth/signin/oidc", method="POST", headers=signin_headers, body=signin_body,
        )
        cookies.extend(value.split(";", 1)[0] for key, value in signin_response_headers if key.lower() == "set-cookie")
        location = next((value for key, value in signin_response_headers if key.lower() == "location"), "")
        if not location and signin_body_raw:
            location = json.loads(signin_body_raw).get("url", "")
        auth_observation = parse_qs(urlparse(location).query)
        if signin_status not in (200, 302, 303) or auth_observation.get("code_challenge_method") != ["S256"]:
            raise SmokeError("real Auth.js authorization request did not use PKCE S256")
        if auth_observation.get("response_type") != ["code"] or auth_observation.get("client_id") != ["homarr"]:
            raise SmokeError("real Auth.js authorization request contract failed")
        state = auth_observation.get("state", [""])[0]
        callback_headers = dict(forwarded)
        callback_headers["Cookie"] = "; ".join(cookies)
        request(port, "/api/auth/callback/oidc?" + urlencode({"code": "qualified", "state": state}), headers=callback_headers)
        deadline = time.monotonic() + 10
        while not OidcHandler.token_observation and time.monotonic() < deadline:
            time.sleep(0.1)
        token_observation = OidcHandler.token_observation
        token_body = parse_qs(token_observation.get("body", ""))
        if not token_observation.get("authorization", "").startswith("Basic "):
            raise SmokeError("real token request did not use client_secret_basic")
        if not token_body.get("code_verifier") or token_body.get("grant_type") != ["authorization_code"]:
            raise SmokeError("real token request omitted PKCE verifier or authorization_code grant")
        run(["docker", "exec", homarr, "test", "-s", "/appdata/db/db.sqlite"], timeout=15)
        run(["docker", "exec", homarr, "sh", "-c", "printf persistence > /appdata/wildstone-persistence-sentinel"], timeout=15)
        # force-recreate: exact container replacement, same durable bind.
        run(["docker", "rm", "-f", homarr], timeout=30)  # docker rm -f exact owned name
        created.remove(homarr)
        port = start_homarr(homarr, network, root, values, issuer, created)
        marker = run(["docker", "exec", homarr, "cat", "/appdata/wildstone-persistence-sentinel"], timeout=15)
        run(["docker", "exec", homarr, "test", "-s", "/appdata/db/db.sqlite"], timeout=15)
        if marker != "persistence":
            raise SmokeError("persistence across force-recreate failed")
        run(["docker", "stop", homarr], timeout=30)
        fixture_port = int(run(["docker", "port", fixture, "8080/tcp"], timeout=15).strip().rsplit(":", 1)[1])
        fixture_status, _, _ = request(fixture_port, "/")
        if fixture_status != 200:
            raise SmokeError("homarr-down independent access failed")
        run(["docker", "inspect", fixture], timeout=15)  # direct recovery remains independent
        evidence = {
            "cleanup": "pending", "health": "live", "homarr-down": "independent fixture reachable",
            "oidc": {"callback": "forwarded https origin", "flow": "observed authorization_code",
                     "pkce": "observed code_challenge_method=S256 and code_verifier",
                     "token_auth": "observed client_secret_basic", "logout": "local-session semantics contract"},
            "persistence": "recreated with same appdata", "platform": PLATFORM,
        }
    except (SmokeError, OSError, ValueError, json.JSONDecodeError) as error:
        failure = str(error)
    finally:
        oidc_server.shutdown()
        oidc_server.server_close()
        oidc_thread.join(timeout=5)
        # cleanup removes only exact randomized names; never labels or prune.
        for name in reversed(created):
            try:
                run(["docker", "rm", "-f", name], timeout=30, allowed=(0, 1))  # docker rm -f
            except SmokeError:
                pass
        try:
            run(["docker", "network", "rm", network], timeout=30, allowed=(0, 1))  # docker network rm
        except SmokeError:
            pass
        try:
            run(["docker", "run", "--rm", "-v", f"{root}:/out", FIXTURE_IMAGE,
                 "chown", "-R", f"{os.getuid()}:{os.getgid()}", "/out"], timeout=30, allowed=(0, 1))
        except SmokeError:
            pass
        import shutil
        shutil.rmtree(root, ignore_errors=True)
    remaining = run(["docker", "ps", "-a", "--format", "{{.Names}}"], timeout=15).splitlines()
    network_inspect = run(["docker", "network", "inspect", network], timeout=15, allowed=(0, 1)).strip()
    network_present = network_inspect not in ("", "[]")
    if homarr in remaining or fixture in remaining or root.exists() or network_present:
        print(json.dumps({"result": "failed", "stage": "cleanup"}, sort_keys=True), file=sys.stderr)
        return 1
    if failure:
        print(json.dumps({"result": "failed", "stage": failure}, sort_keys=True), file=sys.stderr)
        return 1
    evidence["cleanup"] = "exact owned resources absent"
    print(json.dumps({"result": "passed", "evidence": evidence}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
