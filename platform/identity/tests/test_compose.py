from __future__ import annotations

import json
import subprocess
import unittest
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
                "/data/lldap_config.toml",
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
        self.assertEqual(set().union(*(set(value.values()) for value in expected.values())), set(model["secrets"]))
        for service_name, variables in expected.items():
            with self.subTest(service=service_name):
                service = model["services"][service_name]
                sources = {item["source"] for item in service["secrets"]}
                self.assertEqual(set(variables.values()), sources)
                for variable, secret_name in variables.items():
                    self.assertEqual(
                        f"/run/secrets/{secret_name}", service["environment"][variable]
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
                "user": "1000:1000",
                "entrypoint": ["tini", "--", "/app/lldap"],
                "command": ["run", "--config-file", "/data/lldap_config.toml"],
            },
            "authelia": {
                "user": "1000:1000",
                "entrypoint": ["/app/authelia"],
                "command": ["--config", "/config/configuration.yml"],
            },
        }

        for service_name, contract in expected.items():
            with self.subTest(service=service_name):
                service = model["services"][service_name]
                entrypoint = service.get("entrypoint") or []
                command = [
                    "docker",
                    "run",
                    "--rm",
                    "--network",
                    "none",
                    "--platform",
                    service["platform"],
                    "--user",
                    service.get("user", contract["user"]),
                ]
                if service.get("read_only"):
                    command.append("--read-only")
                for capability in service.get("cap_drop", []):
                    command.extend(["--cap-drop", capability])
                for option in service.get("security_opt", []):
                    command.extend(["--security-opt", option])
                for tmpfs in service.get("tmpfs", []):
                    command.extend(["--tmpfs", tmpfs])
                if entrypoint:
                    command.extend(["--entrypoint", entrypoint[0]])
                command.append(service["image"])
                command.extend(entrypoint[1:])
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
                self.assertTrue(all(int(value) > 0 for value in service["user"].split(":")))
                self.assertEqual(contract["entrypoint"], entrypoint)
                self.assertEqual(contract["command"], service["command"])

        fixture = dict(
            line.split("=", 1)
            for line in FIXTURE.read_text(encoding="utf-8").splitlines()
            if line and not line.startswith("#")
        )
        self.assertEqual(
            {
                "LLDAP_UID": "1000",
                "LLDAP_GID": "1000",
                "AUTHELIA_UID": "1000",
                "AUTHELIA_GID": "1000",
            },
            {
                key: fixture.get(key)
                for key in (
                    "LLDAP_UID",
                    "LLDAP_GID",
                    "AUTHELIA_UID",
                    "AUTHELIA_GID",
                )
            },
        )

    def test_repository_contract_declares_state_secrets_and_loopback_port(self) -> None:
        self.assertTrue(CONTRACT.is_file())
        contract = json.loads(CONTRACT.read_text(encoding="utf-8"))

        self.assertEqual(
            [
                {"service": "lldap", "target": "/data"},
                {"service": "authelia", "target": "/var/lib/authelia"},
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
            },
            {(item["service"], item["name"]) for item in contract["secrets"]},
        )


if __name__ == "__main__":
    unittest.main()
