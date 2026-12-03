#!/usr/bin/env python3
"""Run real Caddy routing probes in an isolated Docker network."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
REPO = PROJECT.parents[1]
COMPOSE = PROJECT / "compose.yaml"
ROUTES = PROJECT / "routes.py"
UPSTREAM_IMAGE = "docker.io/library/busybox@sha256:66a6306db78bf2dbf3487f293aa8d6990d8e506fdffab9cc43fe422becf886e4"


class SmokeFailure(RuntimeError):
    pass


def run(
    command: list[str],
    *,
    env: dict[str, str] | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            check=False,
            env=env,
            timeout=120,
        )
    except subprocess.TimeoutExpired as error:
        raise SmokeFailure(f"command timed out ({command[0]})") from error
    if check and result.returncode:
        detail = (result.stderr or result.stdout).strip()
        raise SmokeFailure(f"command failed ({command[0]}): {detail}")
    return result


def discover_published_ports(compose: list[str]) -> tuple[int, int]:
    discovered = []
    for target in (80, 443):
        result = run([*compose, "port", "caddy", str(target)])
        try:
            host, port_text = result.stdout.strip().rsplit(":", 1)
            port = int(port_text)
        except (ValueError, TypeError) as error:
            raise SmokeFailure(f"cannot discover published port for {target}") from error
        if host != "127.0.0.1" or not 1 <= port <= 65535:
            raise SmokeFailure(f"unexpected published port for {target}")
        discovered.append(port)
    if discovered[0] == discovered[1]:
        raise SmokeFailure("HTTP and HTTPS published ports must be distinct")
    return discovered[0], discovered[1]


def wait_healthy(container: str) -> None:
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        result = run(
            ["docker", "inspect", "--format", "{{.State.Health.Status}}", container],
            check=False,
        )
        if result.returncode == 0 and result.stdout.strip() == "healthy":
            return
        if result.returncode == 0 and result.stdout.strip() == "unhealthy":
            logs = run(["docker", "logs", container], check=False)
            raise SmokeFailure(f"Caddy became unhealthy: {logs.stderr or logs.stdout}")
        time.sleep(1)
    raise SmokeFailure("Caddy did not become healthy")


def curl(*arguments: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return run(
        [
            "curl",
            "--noproxy",
            "*",
            "--silent",
            "--show-error",
            "--connect-timeout",
            "5",
            "--max-time",
            "20",
            *arguments,
        ],
        check=check,
    )


def https_probe(host: str, port: int, ca: Path) -> tuple[str, int]:
    result = curl(
        "--cacert",
        str(ca),
        "--resolve",
        f"{host}:{port}:127.0.0.1",
        "--output",
        "-",
        "--write-out",
        "\n%{http_code}",
        f"https://{host}:{port}/",
    )
    body, status = result.stdout.rsplit("\n", 1)
    return body, int(status)


def assert_equal(expected: object, actual: object, message: str) -> None:
    if expected != actual:
        raise SmokeFailure(f"{message}: expected {expected!r}, got {actual!r}")


def main() -> int:
    if shutil.which("docker") is None or shutil.which("curl") is None:
        raise SmokeFailure("docker and curl are required")
    token = uuid.uuid4().hex[:12]
    network = f"wildstone-caddy-smoke-{token}"
    project = f"wildstone-caddy-smoke-{token}"
    caddy_container = f"{project}-caddy-1"
    upstreams = [f"{project}-household", f"{project}-books"]
    with tempfile.TemporaryDirectory(prefix="wildstone-caddy-smoke-") as directory:
        root = Path(directory)
        data = root / "data"
        runtime_config = root / "config"
        data.mkdir(mode=0o700)
        runtime_config.mkdir(mode=0o700)
        routes_path = root / "routes.json"
        caddyfile = root / "Caddyfile"
        environment_file = root / "compose.env"
        original_routes = {
            "schema_version": 1,
            "certificate_mode": "internal",
            "routes": [
                {
                    "name": "household",
                    "host": "wildstone.home.arpa",
                    "upstream": "household-hub:7575",
                },
                {
                    "name": "books",
                    "host": "books.wildstone.home.arpa",
                    "upstream": "books-app:8080",
                },
                {
                    "name": "owned-household",
                    "host": "home.example.invalid",
                    "upstream": "household-hub:7575",
                },
                {
                    "name": "unavailable",
                    "host": "offline.wildstone.home.arpa",
                    "upstream": "offline-app:9090",
                },
            ],
        }
        routes_path.write_text(
            json.dumps(original_routes, sort_keys=True),
            encoding="utf-8",
        )
        run(
            [
                sys.executable,
                str(ROUTES),
                "render",
                "--routes",
                str(routes_path),
                "--output",
                str(caddyfile),
            ]
        )
        environment_file.write_text(
            "\n".join(
                (
                    "WILDSTONE_INGRESS_BIND_ADDRESS=127.0.0.1",
                    "WILDSTONE_TEST_ONLY_ALLOW_LOOPBACK=1",
                    "WILDSTONE_HTTP_PORT=0",
                    "WILDSTONE_HTTPS_PORT=0",
                    f"WILDSTONE_ROUTING_NETWORK={network}",
                    f"CADDY_UID={os.getuid()}",
                    f"CADDY_GID={os.getgid()}",
                    f"CADDY_CONFIG_DIR={root}",
                    f"CADDY_DATA_PATH={data}",
                    f"CADDY_RUNTIME_CONFIG_PATH={runtime_config}",
                    "",
                )
            ),
            encoding="utf-8",
        )
        compose = [
            "docker",
            "compose",
            "--project-name",
            project,
            "--env-file",
            str(environment_file),
            "-f",
            str(COMPOSE),
        ]
        try:
            run(["docker", "network", "create", network])
            for name, alias, port, body in (
                (upstreams[0], "household-hub", 7575, "household-fixture\n"),
                (upstreams[1], "books-app", 8080, "books-fixture\n"),
            ):
                content = root / name
                content.mkdir()
                (content / "index.html").write_text(body, encoding="utf-8")
                run(
                    [
                        "docker",
                        "run",
                        "--detach",
                        "--name",
                        name,
                        "--network",
                        network,
                        "--network-alias",
                        alias,
                        "--mount",
                        f"type=bind,src={content},dst=/www,readonly",
                        UPSTREAM_IMAGE,
                        "httpd",
                        "-f",
                        "-p",
                        str(port),
                        "-h",
                        "/www",
                    ]
                )
            run(
                [
                    sys.executable,
                    str(ROUTES),
                    "validate-bind",
                    "--address",
                    "127.0.0.1",
                    "--allow-test-loopback",
                ]
            )
            run(
                [
                    sys.executable,
                    str(ROUTES),
                    "check-aliases",
                    "--routes",
                    str(routes_path),
                    "--network",
                    network,
                ]
            )
            run([*compose, "up", "--detach"])
            http_port, https_port = discover_published_ports(compose)
            wait_healthy(caddy_container)

            root_ca = data / "caddy" / "pki" / "authorities" / "local" / "root.crt"
            if not root_ca.is_file():
                raise SmokeFailure("Caddy root certificate was not persisted")
            original_ca_hash = hashlib.sha256(root_ca.read_bytes()).hexdigest()

            redirect = curl(
                "--resolve",
                f"wildstone.home.arpa:{http_port}:127.0.0.1",
                "--output",
                "/dev/null",
                "--write-out",
                "%{http_code}",
                f"http://wildstone.home.arpa:{http_port}/",
            )
            assert_equal("308", redirect.stdout, "declared HTTP host must redirect")

            body, status = https_probe("wildstone.home.arpa", https_port, root_ca)
            assert_equal(200, status, "household HTTPS status")
            assert_equal("household-fixture", body.strip(), "household route body")

            body, status = https_probe("books.wildstone.home.arpa", https_port, root_ca)
            assert_equal(200, status, "books HTTPS status")
            assert_equal("books-fixture", body.strip(), "books route isolation")

            body, status = https_probe("home.example.invalid", https_port, root_ca)
            assert_equal(200, status, "owned-domain fixture HTTPS status")
            assert_equal("household-fixture", body.strip(), "owned-domain route body")

            unknown_http = curl(
                "--header",
                "Host: unknown.home.arpa",
                "--output",
                "/dev/null",
                "--write-out",
                "%{http_code}",
                f"http://127.0.0.1:{http_port}/",
            )
            assert_equal("404", unknown_http.stdout, "unknown HTTP host must be denied")

            unknown_tls = curl(
                "--insecure",
                "--resolve",
                f"unknown.home.arpa:{https_port}:127.0.0.1",
                f"https://unknown.home.arpa:{https_port}/",
                check=False,
            )
            if unknown_tls.returncode == 0:
                raise SmokeFailure("unknown HTTPS SNI unexpectedly succeeded")

            mismatch = curl(
                "--cacert",
                str(root_ca),
                "--resolve",
                f"wildstone.home.arpa:{https_port}:127.0.0.1",
                "--header",
                "Host: books.wildstone.home.arpa",
                "--output",
                "/dev/null",
                "--write-out",
                "%{http_code}",
                f"https://wildstone.home.arpa:{https_port}/",
            )
            assert_equal("421", mismatch.stdout, "SNI and Host mismatch must be denied")

            _, unavailable_status = https_probe(
                "offline.wildstone.home.arpa", https_port, root_ca
            )
            assert_equal(502, unavailable_status, "unavailable upstream status")

            untrusted = curl(
                "--resolve",
                f"wildstone.home.arpa:{https_port}:127.0.0.1",
                f"https://wildstone.home.arpa:{https_port}/",
                check=False,
            )
            if untrusted.returncode == 0:
                raise SmokeFailure("HTTPS unexpectedly succeeded without the fixture CA")

            peer_admin = run(
                [
                    "docker",
                    "run",
                    "--rm",
                    "--network",
                    network,
                    UPSTREAM_IMAGE,
                    "wget",
                    "-T",
                    "10",
                    "-qO-",
                    "http://wildstone-caddy:2019/config/",
                ],
                check=False,
            )
            if peer_admin.returncode == 0:
                raise SmokeFailure("Caddy admin endpoint was reachable from a peer container")

            original_caddyfile_inode = caddyfile.stat().st_ino
            changed_routes = json.loads(json.dumps(original_routes))
            changed_routes["routes"][0]["upstream"] = "books-app:8080"
            routes_path.write_text(json.dumps(changed_routes, sort_keys=True), encoding="utf-8")
            changed_caddyfile_inode: int | None = None
            try:
                run(
                    [
                        sys.executable,
                        str(ROUTES),
                        "render",
                        "--routes",
                        str(routes_path),
                        "--output",
                        str(caddyfile),
                    ]
                )
                changed_caddyfile_inode = caddyfile.stat().st_ino
                if changed_caddyfile_inode == original_caddyfile_inode:
                    raise SmokeFailure("changed Caddyfile was not atomically replaced")
                run(
                    [
                        *compose,
                        "exec",
                        "-T",
                        "caddy",
                        "caddy",
                        "validate",
                        "--config",
                        "/etc/caddy/Caddyfile",
                        "--adapter",
                        "caddyfile",
                    ]
                )
                run(
                    [
                        *compose,
                        "exec",
                        "-T",
                        "caddy",
                        "caddy",
                        "reload",
                        "--config",
                        "/etc/caddy/Caddyfile",
                        "--adapter",
                        "caddyfile",
                    ]
                )
                body, status = https_probe("wildstone.home.arpa", https_port, root_ca)
                assert_equal(("books-fixture", 200), (body.strip(), status), "reloaded route")
            finally:
                routes_path.write_text(json.dumps(original_routes, sort_keys=True), encoding="utf-8")
                run(
                    [
                        sys.executable,
                        str(ROUTES),
                        "render",
                        "--routes",
                        str(routes_path),
                        "--output",
                        str(caddyfile),
                    ]
                )
                if changed_caddyfile_inode is not None and caddyfile.stat().st_ino == changed_caddyfile_inode:
                    raise SmokeFailure("restored Caddyfile was not atomically replaced")
                run(
                    [
                        *compose,
                        "exec",
                        "-T",
                        "caddy",
                        "caddy",
                        "validate",
                        "--config",
                        "/etc/caddy/Caddyfile",
                        "--adapter",
                        "caddyfile",
                    ]
                )
                run(
                    [
                        *compose,
                        "exec",
                        "-T",
                        "caddy",
                        "caddy",
                        "reload",
                        "--config",
                        "/etc/caddy/Caddyfile",
                        "--adapter",
                        "caddyfile",
                    ]
                )
            body, status = https_probe("wildstone.home.arpa", https_port, root_ca)
            assert_equal(("household-fixture", 200), (body.strip(), status), "restored route")

            run([*compose, "up", "--detach", "--force-recreate", "caddy"])
            http_port, https_port = discover_published_ports(compose)
            wait_healthy(caddy_container)
            assert_equal(
                original_ca_hash,
                hashlib.sha256(root_ca.read_bytes()).hexdigest(),
                "Caddy CA changed across forced container recreation",
            )
            body, status = https_probe("wildstone.home.arpa", https_port, root_ca)
            assert_equal(("household-fixture", 200), (body.strip(), status), "recreated route")
        finally:
            run([*compose, "down", "--volumes", "--remove-orphans"], check=False)
            run(["docker", "rm", "--force", *upstreams], check=False)
            run(["docker", "network", "rm", network], check=False)
    print("real_caddy_smoke: all probes passed")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SmokeFailure as error:
        print(f"real_caddy_smoke: {error}", file=sys.stderr)
        sys.exit(1)
