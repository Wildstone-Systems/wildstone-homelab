from __future__ import annotations

import ipaddress
import json
import re
import subprocess
import unittest
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
COMPOSE = PROJECT / "compose.yaml"
FIXTURE = PROJECT / "compose.fixture.env"
CONTRACT = PROJECT / "compose.contract.json"
IMAGE = (PROJECT / "image.lock").read_text(encoding="utf-8").strip()


def render_compose() -> dict:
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
        env={},
    )
    if result.returncode:
        raise AssertionError(result.stderr or result.stdout)
    return json.loads(result.stdout)


def assert_bind_creation_disabled(
    testcase: unittest.TestCase, compose_source: str, expected: dict[str, str]
) -> None:
    for target, source in expected.items():
        with testcase.subTest(target=target, source=source):
            testcase.assertRegex(
                compose_source,
                "\n".join((
                    r"      - type: bind",
                    rf"        source: {re.escape(source)}",
                    rf"        target: {re.escape(target)}",
                    r"(?:        read_only: true\n)?        bind:",
                    r"          create_host_path: false",
                )),
            )


class ArcaneComposeTests(unittest.TestCase):
    def test_image_is_qualified_and_immutable(self) -> None:
        model = render_compose()

        self.assertEqual("wildstone-arcane", model["name"])
        self.assertEqual({"arcane"}, set(model["services"]))
        self.assertEqual(IMAGE, model["services"]["arcane"]["image"])
        self.assertEqual("linux/amd64", model["services"]["arcane"]["platform"])

    def test_canonical_project_bind_is_read_only_and_preserves_absolute_path(self) -> None:
        model = render_compose()
        mounts = {
            mount["target"]: mount
            for mount in model["services"]["arcane"].get("volumes", [])
        }
        expected = {
            "/app/data": "/tmp/wildstone-arcane-fixture/data",
            "/var/run/docker.sock": "/var/run/docker.sock",
            "/srv/wildstone/config/projects": "/srv/wildstone/config/projects",
        }
        self.assertEqual(set(expected), set(mounts))
        for target, source in expected.items():
            with self.subTest(target=target):
                self.assertEqual("bind", mounts[target]["type"])
                self.assertEqual(source, mounts[target]["source"])
        self.assertFalse(mounts["/app/data"].get("read_only", False))
        self.assertFalse(mounts["/var/run/docker.sock"].get("read_only", False))
        self.assertTrue(mounts["/srv/wildstone/config/projects"].get("read_only", False))

        self.assertNotIn("DOCKER_HOST", model["services"]["arcane"].get("environment", {}))

    def test_every_required_bind_disables_host_path_creation_in_source(self) -> None:
        assert_bind_creation_disabled(
            self,
            COMPOSE.read_text(encoding="utf-8"),
            {
                "/app/data": "${ARCANE_DATA_PATH:-/srv/wildstone/platform/arcane/data}",
                "/var/run/docker.sock": "/var/run/docker.sock",
                "/srv/wildstone/config/projects": "/srv/wildstone/config/projects",
            },
        )

    def test_direct_socket_authority_is_explicitly_host_root_equivalent(self) -> None:
        model = render_compose()

        self.assertEqual(
            {
                "arcane_administration": "host-root-equivalent",
                "direct_docker_socket": "host-root-equivalent",
                "socket_is_containment": False,
                "socket_is_read_only": False,
            },
            model["x-wildstone-authority"],
        )

    def test_single_canonical_project_directory_declares_no_repository_bind(self) -> None:
        environment = render_compose()["services"]["arcane"]["environment"]
        canonical_root = "/srv/wildstone/config/projects"

        self.assertEqual(canonical_root, environment["ARCANE_PROJECTS_DIRECTORY"])
        self.assertNotIn("ARCANE_PROJECTS_DIRECTORIES", environment)
        compose_source = COMPOSE.read_text(encoding="utf-8")
        for obsolete in ("projects/managed", "/srv/wildstone/platform/arcane/projects"):
            self.assertNotIn(obsolete, compose_source)
        for forbidden in (".git", "GIT_", "SSH_", "PRIVATE_KEY", "CREDENTIAL"):
            self.assertNotIn(forbidden, compose_source)

    def test_private_publication_uses_only_external_routing_alias(self) -> None:
        model = render_compose()
        service = model["services"]["arcane"]

        self.assertNotIn("ports", service)
        self.assertNotIn("network_mode", service)
        self.assertFalse(service.get("privileged", False))
        self.assertNotIn("cap_add", service)
        self.assertEqual({"routing"}, set(service["networks"]))
        self.assertEqual(["wildstone-arcane"], service["networks"]["routing"]["aliases"])
        self.assertEqual("wildstone-routing-fixture", model["networks"]["routing"]["name"])
        self.assertTrue(model["networks"]["routing"]["external"])

    def test_trusted_proxy_is_required_and_narrowly_scoped(self) -> None:
        environment = render_compose()["services"]["arcane"]["environment"]
        trusted_proxy = environment["ARCANE_TRUSTED_PROXIES"]
        self.assertRegex(trusted_proxy, r"^[0-9.]+/[0-9]{1,2}$")
        network = ipaddress.ip_network(trusted_proxy, strict=False)

        self.assertIsInstance(network, ipaddress.IPv4Network)
        self.assertGreaterEqual(network.prefixlen, 24)
        self.assertNotEqual(ipaddress.ip_network("0.0.0.0/0"), network)
        self.assertNotIn(
            network,
            {
                ipaddress.ip_network("10.0.0.0/8"),
                ipaddress.ip_network("172.16.0.0/12"),
                ipaddress.ip_network("192.168.0.0/16"),
            },
        )
        self.assertIn(
            "ARCANE_TRUSTED_PROXIES: ${ARCANE_TRUSTED_PROXIES:?set the exact routing subnet or Caddy address in CIDR form}",
            COMPOSE.read_text(encoding="utf-8"),
        )

    def test_lifecycle_and_healthcheck_are_bounded(self) -> None:
        service = render_compose()["services"]["arcane"]

        self.assertEqual("unless-stopped", service["restart"])
        self.assertEqual("15s", service["stop_grace_period"])
        self.assertEqual("host", service["cgroup"])
        self.assertEqual(
            ["CMD", "./arcane", "health", "--timeout", "2s"],
            service["healthcheck"]["test"],
        )
        self.assertEqual("10s", service["healthcheck"]["interval"])
        self.assertEqual("3s", service["healthcheck"]["timeout"])
        self.assertEqual(5, service["healthcheck"]["retries"])
        self.assertEqual("15s", service["healthcheck"]["start_period"])

    def test_credentials_use_only_two_file_backed_compose_secrets(self) -> None:
        model = render_compose()
        service = model["services"]["arcane"]
        expected = {
            "ARCANE_ENCRYPTION_KEY_FILE": "arcane_encryption_key",
            "ARCANE_DEFAULT_ADMIN_PASSWORD_FILE": "arcane_admin_password",
        }

        self.assertEqual(set(expected.values()), set(model["secrets"]))
        self.assertEqual(set(expected.values()), {item["source"] for item in service["secrets"]})
        for variable, secret_name in expected.items():
            self.assertEqual(f"/run/secrets/{secret_name}", service["environment"][variable])
            self.assertEqual("/dev/null", model["secrets"][secret_name]["file"])
        for key in service["environment"]:
            if "PASSWORD" in key or "ENCRYPTION_KEY" in key:
                self.assertTrue(key.endswith("_FILE"))

    def test_local_auth_and_reviewed_upgrade_settings_are_environment_owned(self) -> None:
        environment = render_compose()["services"]["arcane"]["environment"]
        expected = {
            "ARCANE_APP_URL": "https://arcane.wildstone.home.arpa",
            "ARCANE_AUTH_LOCAL_ENABLED": "true",
            "ARCANE_OIDC_ENABLED": "false",
            "ARCANE_AUTO_UPDATE": "false",
            "ARCANE_UPDATE_CHECK_ENABLED": "false",
            "ARCANE_UI_CONFIGURATION_DISABLED": "true",
            "ARCANE_DEFAULT_ADMIN_USERNAME": "wildstone-operator",
            "PUID": "1000",
            "PGID": "1000",
        }
        for key, value in expected.items():
            with self.subTest(variable=key):
                self.assertEqual(value, environment[key])

        forbidden = {
            key
            for key in environment
            if key.startswith("ARCANE_LDAP_")
            or (key.startswith("ARCANE_OIDC_") and key != "ARCANE_OIDC_ENABLED")
            or "ROLE_MAPPING" in key
        }
        self.assertEqual(set(), forbidden)

    def test_repository_contract_declares_state_secrets_and_zero_ports(self) -> None:
        contract = json.loads(CONTRACT.read_text(encoding="utf-8"))

        self.assertEqual(
            [{
                "service": "arcane",
                "source": "/tmp/wildstone-arcane-fixture/data",
                "target": "/app/data",
            }],
            contract["persistence"],
        )
        self.assertEqual(
            {
                ("arcane", "arcane_encryption_key"),
                ("arcane", "arcane_admin_password"),
            },
            {(item["service"], item["name"]) for item in contract["secrets"]},
        )
        self.assertEqual([], contract["media"])
        self.assertEqual([], contract["published_ports"])


if __name__ == "__main__":
    unittest.main()
