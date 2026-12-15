from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import unittest
import uuid
from pathlib import Path


PROJECT = Path(__file__).resolve().parents[1]
COMPOSE = PROJECT / "compose.yaml"
FIXTURE = PROJECT / "compose.fixture.env"
CONTRACT = PROJECT / "compose.contract.json"


class IdentityComposeTests(unittest.TestCase):
    @classmethod
    def render_compose(cls) -> dict:
        result = subprocess.run(
            [
                "docker",
                "compose",
                "--env-file",
                str(FIXTURE),
                "-f",
                str(COMPOSE),
                "config",
                "--format",
                "json",
            ],
            cwd=PROJECT,
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode:
            raise AssertionError(result.stderr or result.stdout)
        return json.loads(result.stdout)

    @staticmethod
    def hardened_docker_command(
        service: dict,
        *,
        name: str | None = None,
        detach: bool = False,
        environment: dict[str, str] | None = None,
        mounts: list[tuple[Path, str, bool]] | None = None,
        network: str = "none",
    ) -> list[str]:
        command = ["docker", "run", "--network", network]
        if detach:
            command.append("--detach")
        else:
            command.append("--rm")
        if name is not None:
            command.extend(["--name", name])
        command.extend(["--platform", service["platform"], "--user", service["user"]])
        if service.get("read_only"):
            command.append("--read-only")
        for capability in service.get("cap_drop", []):
            command.extend(["--cap-drop", capability])
        for option in service.get("security_opt", []):
            command.extend(["--security-opt", option])
        for tmpfs in service.get("tmpfs", []):
            command.extend(["--tmpfs", tmpfs])
        for key, value in sorted((environment or {}).items()):
            command.extend(["--env", f"{key}={value}"])
        for source, target, read_only in mounts or []:
            specification = f"type=bind,source={source},target={target}"
            if read_only:
                specification += ",readonly"
            command.extend(["--mount", specification])
        entrypoint = service.get("entrypoint") or []
        if entrypoint:
            command.extend(["--entrypoint", entrypoint[0]])
        command.append(service["image"])
        command.extend(entrypoint[1:])
        return command

    @staticmethod
    @contextlib.contextmanager
    def protected_runtime_fixture(
        *, image: str, container_names: list[str], network_name: str
    ):
        with contextlib.ExitStack() as cleanup:
            temporary = cleanup.enter_context(
                tempfile.TemporaryDirectory(prefix="wildstone-authelia-contract-")
            )
            root = Path(temporary)
            cleanup.callback(
                subprocess.run,
                [
                    "docker",
                    "run",
                    "--rm",
                    "--user",
                    "0:0",
                    "--entrypoint",
                    "/bin/sh",
                    "--mount",
                    f"type=bind,source={root},target=/work",
                    image,
                    "-ec",
                    f"chown -R {os.getuid()}:{os.getgid()} /work",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            cleanup.callback(
                subprocess.run,
                ["docker", "network", "rm", network_name],
                capture_output=True,
                text=True,
                check=False,
            )
            cleanup.callback(
                subprocess.run,
                ["docker", "rm", "--force", *container_names],
                capture_output=True,
                text=True,
                check=False,
            )
            yield root

    def test_images_are_immutable_and_platform_pinned(self) -> None:
        model = self.render_compose()

        self.assertEqual("wildstone-identity", model["name"])
        services = model["services"]
        self.assertEqual({"authelia", "lldap"}, set(services))
        self.assertEqual(
            "docker.io/lldap/lldap:v0.6.3@sha256:90b849059c42ed8f92b95624ae71e38ca137a994736c68fb25dd167f2bbc9808",
            services["lldap"]["image"],
        )
        self.assertEqual("linux/amd64", services["lldap"]["platform"])
        self.assertEqual(
            "docker.io/authelia/authelia:4.39.28@sha256:a9931f4443882fcc43bc368bffd40b51ff1867045d46c8dc2e87fb2b03a32178",
            services["authelia"]["image"],
        )
        self.assertEqual("linux/amd64", services["authelia"]["platform"])

    def test_required_bind_mounts_are_explicit_and_never_auto_created(self) -> None:
        model = self.render_compose()

        mounts = {
            service_name: {
                mount["target"]: mount
                for mount in model["services"][service_name].get("volumes", [])
            }
            for service_name in ("lldap", "authelia")
        }
        expected = {
            "lldap": {"/data": False},
            "authelia": {"/var/lib/authelia": False, "/config": True},
        }
        for service_name, targets in expected.items():
            for target, read_only in targets.items():
                with self.subTest(service=service_name, target=target):
                    self.assertIn(target, mounts[service_name])
                    mount = mounts[service_name][target]
                    self.assertEqual("bind", mount["type"])
                    self.assertEqual(read_only, mount.get("read_only", False))

    def test_required_bind_mounts_explicitly_disable_host_path_creation(self) -> None:
        source = COMPOSE.read_text(encoding="utf-8")

        required_blocks = [
            """      - type: bind
        source: ${LLDAP_DATA_PATH:-/srv/wildstone/platform/identity/lldap}
        target: /data
        bind:
          create_host_path: false
""",
            """      - type: bind
        source: ${AUTHELIA_DATA_PATH:-/srv/wildstone/platform/identity/authelia}
        target: /var/lib/authelia
        bind:
          create_host_path: false
""",
            """      - type: bind
        source: ${AUTHELIA_CONFIG_PATH:-/srv/wildstone/config/platform/identity}
        target: /config
        read_only: true
        bind:
          create_host_path: false
""",
        ]
        for block in required_blocks:
            with self.subTest(target=block.split("target: ", 1)[1].splitlines()[0]):
                self.assertIn(block, source)

    def test_network_and_publication_boundary_is_private_by_default(self) -> None:
        model = self.render_compose()

        self.assertIn("identity", model.get("networks", {}))
        self.assertIn("routing", model.get("networks", {}))
        self.assertTrue(model["networks"]["identity"]["internal"])
        self.assertTrue(model["networks"]["routing"]["external"])
        lldap = model["services"]["lldap"]
        authelia = model["services"]["authelia"]
        self.assertEqual({"identity"}, set(lldap["networks"]))
        self.assertEqual({"identity", "routing"}, set(authelia["networks"]))
        self.assertNotIn("aliases", lldap["networks"]["identity"] or {})
        self.assertEqual(
            ["wildstone-auth"], authelia["networks"]["routing"]["aliases"]
        )
        self.assertEqual(
            [
                {
                    "mode": "ingress",
                    "target": 17170,
                    "published": "17170",
                    "protocol": "tcp",
                    "host_ip": "127.0.0.1",
                }
            ],
            lldap["ports"],
        )
        self.assertNotIn("ports", authelia)

    def test_healthchecks_are_real_and_authelia_waits_for_lldap(self) -> None:
        model = self.render_compose()

        lldap = model["services"]["lldap"]
        authelia = model["services"]["authelia"]
        self.assertIn("healthcheck", lldap)
        self.assertIn("healthcheck", authelia)
        self.assertEqual(
            [
                "CMD",
                "/app/lldap",
                "healthcheck",
                "--config-file",
                "/dev/null",
            ],
            lldap["healthcheck"]["test"],
        )
        self.assertEqual(
            ["CMD", "/app/healthcheck.sh"], authelia["healthcheck"]["test"]
        )
        self.assertEqual("1", authelia["environment"]["X_AUTHELIA_HEALTHCHECK"])
        self.assertEqual(
            {"condition": "service_healthy", "required": True},
            authelia["depends_on"]["lldap"],
        )

    def test_credentials_use_only_file_backed_compose_secrets(self) -> None:
        model = self.render_compose()

        expected = {
            "lldap": {
                "LLDAP_JWT_SECRET_FILE": "lldap_jwt_secret",
                "LLDAP_KEY_SEED_FILE": "lldap_key_seed",
                "LLDAP_LDAP_USER_PASS_FILE": "lldap_bind_password",
            },
            "authelia": {
                "AUTHELIA_AUTHENTICATION_BACKEND_LDAP_PASSWORD_FILE": "lldap_bind_password",
                "AUTHELIA_SESSION_SECRET_FILE": "authelia_session_secret",
                "AUTHELIA_STORAGE_ENCRYPTION_KEY_FILE": "authelia_storage_encryption_key",
                "AUTHELIA_IDENTITY_VALIDATION_RESET_PASSWORD_JWT_SECRET_FILE": "authelia_reset_password_jwt_secret",
                "AUTHELIA_IDENTITY_PROVIDERS_OIDC_HMAC_SECRET_FILE": "authelia_oidc_hmac_secret",
            },
        }
        self.assertIn("secrets", model)
        expected_secret_names = set().union(
            *(set(value.values()) for value in expected.values())
        ) | {"authelia_oidc_jwks", "homarr_oidc_client_secret_digest"}
        self.assertEqual(expected_secret_names, set(model["secrets"]))
        for service_name, variables in expected.items():
            with self.subTest(service=service_name):
                service = model["services"][service_name]
                sources = {item["source"] for item in service["secrets"]}
                self.assertTrue(set(variables.values()) <= sources)
                for variable, secret_name in variables.items():
                    self.assertEqual(
                        f"/run/secrets/{secret_name}", service["environment"][variable]
                    )
        projected = {
            item["source"]: item["target"]
            for item in model["services"]["authelia"]["secrets"]
        }
        self.assertEqual(
            "/run/wildstone/secrets/current/identity/authelia-oidc-jwks.pem",
            projected["authelia_oidc_jwks"],
        )
        self.assertEqual(
            "/run/wildstone/secrets/current/identity/homarr-oidc-client-secret-digest",
            projected["homarr_oidc_client_secret_digest"],
        )
        for declaration in model["secrets"].values():
            self.assertEqual("/dev/null", declaration["file"])

    def test_services_are_hardened_without_host_authority(self) -> None:
        model = self.render_compose()
        allowed_mounts = {
            "lldap": {
                (
                    "bind",
                    "/tmp/wildstone-identity-fixture/lldap",
                    "/data",
                    False,
                )
            },
            "authelia": {
                (
                    "bind",
                    "/tmp/wildstone-identity-fixture/authelia",
                    "/var/lib/authelia",
                    False,
                ),
                (
                    "bind",
                    "/tmp/wildstone-identity-fixture/config",
                    "/config",
                    True,
                ),
            },
        }

        for service_name, service in model["services"].items():
            with self.subTest(service=service_name):
                self.assertTrue(service.get("read_only"))
                self.assertIn("no-new-privileges:true", service.get("security_opt", []))
                self.assertEqual(["ALL"], service.get("cap_drop"))
                self.assertNotIn("cap_add", service)
                self.assertFalse(service.get("privileged", False))
                self.assertNotEqual("host", service.get("network_mode"))
                self.assertEqual(["/tmp:size=16m,mode=1777"], service.get("tmpfs"))
                self.assertEqual(
                    allowed_mounts[service_name],
                    {
                        (
                            mount["type"],
                            mount["source"],
                            mount["target"],
                            mount.get("read_only", False),
                        )
                        for mount in service.get("volumes", [])
                    },
                )
                for key, value in service.get("environment", {}).items():
                    if any(token in key.upper() for token in ("PASSWORD", "SECRET")):
                        self.assertTrue(key.endswith("_FILE"))
                        self.assertTrue(value.startswith("/run/secrets/"))

    def test_direct_entrypoints_execute_under_declared_hardening(self) -> None:
        model = self.render_compose()
        expected = {
            "lldap": {
                "user": "0:0",
                "entrypoint": ["tini", "--", "/app/lldap"],
                "command": ["run", "--config-file", "/dev/null"],
            },
            "authelia": {
                "user": "0:0",
                "entrypoint": ["/app/authelia"],
                "command": ["--config", "/config/configuration.yml"],
            },
        }

        for service_name, contract in expected.items():
            with self.subTest(service=service_name):
                service = model["services"][service_name]
                entrypoint = service.get("entrypoint") or []
                command = self.hardened_docker_command(service)
                command.append("--help")

                result = subprocess.run(
                    command, capture_output=True, text=True, check=False
                )
                self.assertEqual(
                    0,
                    result.returncode,
                    msg=f"{service_name} direct entrypoint failed: {result.stderr}{result.stdout}",
                )
                self.assertEqual(contract["user"], service.get("user"))
                self.assertEqual(contract["entrypoint"], entrypoint)
                self.assertEqual(contract["command"], service["command"])

        fixture = dict(
            line.split("=", 1)
            for line in FIXTURE.read_text(encoding="utf-8").splitlines()
            if line and not line.startswith("#")
        )
        self.assertFalse(
            {
                "LLDAP_UID",
                "LLDAP_GID",
                "AUTHELIA_UID",
                "AUTHELIA_GID",
            }
            & fixture.keys()
        )

    def test_lldap_starts_fresh_with_root_owned_projected_secrets(self) -> None:
        service = self.render_compose()["services"]["lldap"]
        container_name = f"wildstone-lldap-contract-{uuid.uuid4().hex[:12]}"

        with tempfile.TemporaryDirectory(prefix="wildstone-lldap-contract-") as temporary:
            root = Path(temporary)
            data = root / "data"
            secrets = root / "secrets"
            data.mkdir()
            secrets.mkdir()
            secret_paths = {
                "lldap_jwt_secret": secrets / "jwt",
                "lldap_key_seed": secrets / "key-seed",
                "lldap_bind_password": secrets / "bind-password",
            }
            secret_paths["lldap_jwt_secret"].write_bytes(
                os.urandom(32).hex().encode("ascii")
            )
            secret_paths["lldap_key_seed"].write_bytes(
                os.urandom(32).hex().encode("ascii")
            )
            secret_paths["lldap_bind_password"].write_bytes(
                os.urandom(24).hex().encode("ascii")
            )

            prepare = subprocess.run(
                [
                    "docker",
                    "run",
                    "--rm",
                    "--user",
                    "0:0",
                    "--entrypoint",
                    "/bin/sh",
                    "--mount",
                    f"type=bind,source={root},target=/work",
                    service["image"],
                    "-ec",
                    "chown -R 0:0 /work/data /work/secrets; "
                    "chmod 700 /work/data; chmod 755 /work/secrets; "
                    "chmod 600 /work/secrets/*",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(0, prepare.returncode, msg="secret fixture setup failed")
            for path in secret_paths.values():
                metadata = path.stat()
                self.assertEqual(0, metadata.st_uid)
                self.assertEqual(0o600, metadata.st_mode & 0o777)

            mounts = [(data, "/data", False)] + [
                (path, f"/run/secrets/{name}", True)
                for name, path in secret_paths.items()
            ]
            command = self.hardened_docker_command(
                service,
                name=container_name,
                detach=True,
                environment=service["environment"],
                mounts=mounts,
            )
            command.extend(service["command"])

            try:
                started = subprocess.run(
                    command, capture_output=True, text=True, check=False
                )
                self.assertEqual(
                    0,
                    started.returncode,
                    msg="LLDAP container did not start with the rendered command",
                )

                healthy = False
                state = "unknown"
                deadline = time.monotonic() + 30
                health_command = service["healthcheck"]["test"][1:]
                while time.monotonic() < deadline:
                    inspected = subprocess.run(
                        [
                            "docker",
                            "inspect",
                            "--format",
                            "{{.State.Status}}:{{.State.ExitCode}}",
                            container_name,
                        ],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    state = inspected.stdout.strip() or "missing"
                    if not state.startswith("running:"):
                        break
                    health = subprocess.run(
                        ["docker", "exec", container_name, *health_command],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    if health.returncode == 0:
                        healthy = True
                        break
                    time.sleep(0.5)
                self.assertTrue(healthy, msg=f"LLDAP healthcheck failed; state={state}")

                readable = subprocess.run(
                    [
                        "docker",
                        "exec",
                        "--user",
                        service["user"],
                        container_name,
                        "/bin/sh",
                        "-ec",
                        "test -r /run/secrets/lldap_jwt_secret && "
                        "test -r /run/secrets/lldap_key_seed && "
                        "test -r /run/secrets/lldap_bind_password && "
                        "test -f /data/users.db",
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(
                    0,
                    readable.returncode,
                    msg="declared runtime could not read projected secrets or state",
                )
                non_root_read = subprocess.run(
                    [
                        "docker",
                        "exec",
                        "--user",
                        "1000:1000",
                        container_name,
                        "/bin/sh",
                        "-ec",
                        "test -r /run/secrets/lldap_jwt_secret || exit 23",
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(23, non_root_read.returncode)

                self.assertEqual(
                    ["run", "--config-file", "/dev/null"], service["command"]
                )
                self.assertEqual(
                    [
                        "CMD",
                        "/app/lldap",
                        "healthcheck",
                        "--config-file",
                        "/dev/null",
                    ],
                    service["healthcheck"]["test"],
                )
                self.assertEqual(
                    {
                        "LLDAP_DATABASE_URL": "sqlite:///data/users.db?mode=rwc",
                        "LLDAP_LDAP_BASE_DN": "dc=wildstone,dc=invalid",
                        "LLDAP_LDAP_USER_DN": "admin",
                        "LLDAP_LDAP_USER_EMAIL": "admin@wildstone.invalid",
                        "LLDAP_LDAP_HOST": "0.0.0.0",
                        "LLDAP_LDAP_PORT": "3890",
                        "LLDAP_HTTP_HOST": "0.0.0.0",
                        "LLDAP_HTTP_PORT": "17170",
                    },
                    {
                        key: service["environment"][key]
                        for key in (
                            "LLDAP_DATABASE_URL",
                            "LLDAP_LDAP_BASE_DN",
                            "LLDAP_LDAP_USER_DN",
                            "LLDAP_LDAP_USER_EMAIL",
                            "LLDAP_LDAP_HOST",
                            "LLDAP_LDAP_PORT",
                            "LLDAP_HTTP_HOST",
                            "LLDAP_HTTP_PORT",
                        )
                    },
                )
            finally:
                subprocess.run(
                    ["docker", "rm", "--force", container_name],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                subprocess.run(
                    [
                        "docker",
                        "run",
                        "--rm",
                        "--user",
                        "0:0",
                        "--entrypoint",
                        "/bin/sh",
                        "--mount",
                        f"type=bind,source={root},target=/work",
                        service["image"],
                        "-ec",
                        f"chown -R {os.getuid()}:{os.getgid()} /work",
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                )

    def test_runtime_fixture_cleanup_covers_preparation_failure(self) -> None:
        image = self.render_compose()["services"]["authelia"]["image"]
        suffix = uuid.uuid4().hex[:12]
        root: Path | None = None

        with self.assertRaisesRegex(RuntimeError, "injected preparation failure"):
            with self.protected_runtime_fixture(
                image=image,
                container_names=[f"missing-contract-{suffix}"],
                network_name=f"missing-contract-{suffix}",
            ) as root:
                residue = root / "root-owned-residue"
                residue.mkdir()
                marker = residue / "marker"
                marker.write_text("throwaway", encoding="ascii")
                prepared = subprocess.run(
                    [
                        "docker",
                        "run",
                        "--rm",
                        "--user",
                        "0:0",
                        "--entrypoint",
                        "/bin/sh",
                        "--mount",
                        f"type=bind,source={root},target=/work",
                        image,
                        "-ec",
                        "chown -R 0:0 /work/root-owned-residue; "
                        "chmod 700 /work/root-owned-residue; "
                        "chmod 600 /work/root-owned-residue/marker; "
                        "stat -c %u /work/root-owned-residue/marker",
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(0, prepared.returncode)
                self.assertEqual("0", prepared.stdout.strip())
                raise RuntimeError("injected preparation failure")

        self.assertIsNotNone(root)
        self.assertFalse(root.exists(), msg="cleanup left root-owned temporary residue")

    def test_authelia_validates_and_starts_healthy_with_fresh_lldap(self) -> None:
        model = self.render_compose()["services"]
        lldap = model["lldap"]
        authelia = model["authelia"]
        suffix = uuid.uuid4().hex[:12]
        network = f"wildstone-identity-contract-{suffix}"
        lldap_name = f"wildstone-lldap-contract-{suffix}"
        authelia_name = f"wildstone-authelia-contract-{suffix}"

        with self.protected_runtime_fixture(
            image=authelia["image"],
            container_names=[authelia_name, lldap_name],
            network_name=network,
        ) as root:
            lldap_data = root / "lldap"
            authelia_data = root / "authelia"
            config = root / "config"
            secrets = root / "secrets"
            for directory in (lldap_data, authelia_data, config, secrets):
                directory.mkdir()
            shutil.copy2(PROJECT / "config" / "configuration.yml", config / "configuration.yml")

            digest_result = subprocess.run(
                [
                    "docker",
                    "run",
                    "--rm",
                    "--entrypoint",
                    "/app/authelia",
                    authelia["image"],
                    "crypto",
                    "hash",
                    "generate",
                    "pbkdf2",
                    "--random",
                    "--random.length",
                    "48",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            digest_match = re.search(r"^Digest:\s*(\S+)\s*$", digest_result.stdout, re.MULTILINE)
            self.assertEqual(0, digest_result.returncode, msg="throwaway digest generation failed")
            self.assertIsNotNone(digest_match, msg="throwaway digest was not returned")

            secret_paths = {
                "lldap_jwt_secret": secrets / "lldap-jwt",
                "lldap_key_seed": secrets / "lldap-key-seed",
                "lldap_bind_password": secrets / "lldap-bind",
                "authelia_session_secret": secrets / "session",
                "authelia_storage_encryption_key": secrets / "storage",
                "authelia_reset_password_jwt_secret": secrets / "reset",
                "authelia_oidc_hmac_secret": secrets / "hmac",
                "authelia_oidc_jwks": secrets / "jwks.pem",
                "homarr_oidc_client_secret_digest": secrets / "homarr-digest",
            }
            secret_values = {
                name: os.urandom(48).hex()
                for name in secret_paths
                if name not in {"authelia_oidc_jwks", "homarr_oidc_client_secret_digest"}
            }
            for name, value in secret_values.items():
                secret_paths[name].write_text(value, encoding="ascii")
            secret_paths["homarr_oidc_client_secret_digest"].write_text(
                digest_match.group(1), encoding="ascii"
            )
            key_result = subprocess.run(
                [
                    "openssl",
                    "genpkey",
                    "-algorithm",
                    "RSA",
                    "-pkeyopt",
                    "rsa_keygen_bits:2048",
                    "-out",
                    str(secret_paths["authelia_oidc_jwks"]),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(0, key_result.returncode, msg="throwaway signing key generation failed")

            prepare = subprocess.run(
                [
                    "docker",
                    "run",
                    "--rm",
                    "--user",
                    "0:0",
                    "--entrypoint",
                    "/bin/sh",
                    "--mount",
                    f"type=bind,source={root},target=/work",
                    authelia["image"],
                    "-ec",
                    "chown -R 0:0 /work/lldap /work/authelia /work/config /work/secrets; "
                    "chmod 700 /work/lldap /work/authelia; "
                    "chmod 755 /work/config /work/secrets; chmod 600 /work/secrets/*; "
                    "chmod 644 /work/config/configuration.yml",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(0, prepare.returncode, msg="runtime fixture setup failed")
            for path in secret_paths.values():
                metadata = path.stat()
                self.assertEqual(0, metadata.st_uid)
                self.assertEqual(0o600, metadata.st_mode & 0o777)

            lldap_mounts = [(lldap_data, "/data", False)] + [
                (secret_paths[name], f"/run/secrets/{name}", True)
                for name in ("lldap_jwt_secret", "lldap_key_seed", "lldap_bind_password")
            ]
            authelia_mounts = [
                (authelia_data, "/var/lib/authelia", False),
                (config, "/config", True),
            ] + [
                (secret_paths[name], f"/run/secrets/{name}", True)
                for name in (
                    "lldap_bind_password",
                    "authelia_session_secret",
                    "authelia_storage_encryption_key",
                    "authelia_reset_password_jwt_secret",
                    "authelia_oidc_hmac_secret",
                )
            ] + [
                (
                    secret_paths["authelia_oidc_jwks"],
                    "/run/wildstone/secrets/current/identity/authelia-oidc-jwks.pem",
                    True,
                ),
                (
                    secret_paths["homarr_oidc_client_secret_digest"],
                    "/run/wildstone/secrets/current/identity/homarr-oidc-client-secret-digest",
                    True,
                ),
            ]

            try:
                network_result = subprocess.run(
                    ["docker", "network", "create", "--internal", network],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(0, network_result.returncode, msg="isolated network creation failed")

                lldap_command = self.hardened_docker_command(
                    lldap,
                    name=lldap_name,
                    detach=True,
                    environment=lldap["environment"],
                    mounts=lldap_mounts,
                    network=network,
                )
                lldap_command[4:4] = ["--network-alias", "lldap"]
                lldap_command.extend(lldap["command"])
                started = subprocess.run(
                    lldap_command, capture_output=True, text=True, check=False
                )
                self.assertEqual(0, started.returncode, msg="fresh LLDAP did not start")

                lldap_healthy = False
                deadline = time.monotonic() + 30
                while time.monotonic() < deadline:
                    health = subprocess.run(
                        ["docker", "exec", lldap_name, *lldap["healthcheck"]["test"][1:]],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    if health.returncode == 0:
                        lldap_healthy = True
                        break
                    time.sleep(0.5)
                self.assertTrue(lldap_healthy, msg="fresh LLDAP healthcheck failed")

                validate = self.hardened_docker_command(
                    authelia,
                    environment=authelia["environment"],
                    mounts=authelia_mounts,
                    network=network,
                )
                validate.extend(["config", "validate", "--config", "/config/configuration.yml"])
                validated = subprocess.run(
                    validate, capture_output=True, text=True, check=False
                )
                self.assertEqual(
                    0,
                    validated.returncode,
                    msg="Authelia configuration validation failed (details redacted)",
                )

                authelia_command = self.hardened_docker_command(
                    authelia,
                    name=authelia_name,
                    detach=True,
                    environment=authelia["environment"],
                    mounts=authelia_mounts,
                    network=network,
                )
                authelia_command.extend(authelia["command"])
                started = subprocess.run(
                    authelia_command, capture_output=True, text=True, check=False
                )
                self.assertEqual(0, started.returncode, msg="Authelia did not start")

                authelia_healthy = False
                state = "unknown"
                deadline = time.monotonic() + 90
                while time.monotonic() < deadline:
                    inspected = subprocess.run(
                        [
                            "docker",
                            "inspect",
                            "--format",
                            "{{.State.Status}}:{{.State.ExitCode}}",
                            authelia_name,
                        ],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    state = inspected.stdout.strip() or "missing"
                    if not state.startswith("running:"):
                        break
                    health = subprocess.run(
                        ["docker", "exec", authelia_name, *authelia["healthcheck"]["test"][1:]],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    if health.returncode == 0:
                        authelia_healthy = True
                        break
                    time.sleep(1)
                self.assertTrue(
                    authelia_healthy,
                    msg=f"Authelia healthcheck failed; state={state} (details redacted)",
                )
            finally:
                subprocess.run(
                    ["docker", "rm", "--force", authelia_name, lldap_name],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                subprocess.run(
                    ["docker", "network", "rm", network],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                subprocess.run(
                    [
                        "docker",
                        "run",
                        "--rm",
                        "--user",
                        "0:0",
                        "--entrypoint",
                        "/bin/sh",
                        "--mount",
                        f"type=bind,source={root},target=/work",
                        authelia["image"],
                        "-ec",
                        f"chown -R {os.getuid()}:{os.getgid()} /work",
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                )

    def test_repository_contract_declares_state_secrets_and_loopback_port(self) -> None:
        self.assertTrue(CONTRACT.is_file())
        contract = json.loads(CONTRACT.read_text(encoding="utf-8"))

        self.assertEqual(
            [
                {
                    "service": "lldap",
                    "source": "/tmp/wildstone-identity-fixture/lldap",
                    "target": "/data",
                },
                {
                    "service": "authelia",
                    "source": "/tmp/wildstone-identity-fixture/authelia",
                    "target": "/var/lib/authelia",
                },
            ],
            contract["persistence"],
        )
        self.assertEqual([], contract["media"])
        self.assertEqual(
            [{"service": "lldap", "target": 17170, "protocol": "tcp"}],
            contract["published_ports"],
        )
        self.assertEqual(
            {
                ("lldap", "lldap_jwt_secret"),
                ("lldap", "lldap_key_seed"),
                ("lldap", "lldap_bind_password"),
                ("authelia", "lldap_bind_password"),
                ("authelia", "authelia_session_secret"),
                ("authelia", "authelia_storage_encryption_key"),
                ("authelia", "authelia_reset_password_jwt_secret"),
                ("authelia", "authelia_oidc_hmac_secret"),
                ("authelia", "authelia_oidc_jwks"),
                ("authelia", "homarr_oidc_client_secret_digest"),
            },
            {(item["service"], item["name"]) for item in contract["secrets"]},
        )


if __name__ == "__main__":
    unittest.main()
