from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
import uuid
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]


class ComposeContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        command = [
            "docker",
            "compose",
            "--env-file",
            str(PROJECT / "compose.fixture.env"),
            "-f",
            str(PROJECT / "compose.yaml"),
            "config",
            "--format",
            "json",
        ]
        result = subprocess.run(command, capture_output=True, text=True, check=False, env={})
        if result.returncode:
            raise AssertionError(result.stderr or result.stdout)
        cls.model = json.loads(result.stdout)

    def test_private_bind_preflight_is_a_required_start_dependency(self) -> None:
        caddy = self.model["services"]["caddy"]
        preflight = self.model["services"]["ingress-preflight"]

        self.assertEqual(caddy["image"], preflight["image"])
        self.assertEqual("none", preflight["network_mode"])
        self.assertNotIn("ports", preflight)
        self.assertEqual(
            {"condition": "service_completed_successfully", "required": True, "restart": True},
            caddy["depends_on"]["ingress-preflight"],
        )

    def test_fixture_loopback_is_explicitly_test_only(self) -> None:
        fixture = (PROJECT / "compose.fixture.env").read_text(encoding="utf-8")

        self.assertIn("WILDSTONE_TEST_ONLY_ALLOW_LOOPBACK=1\n", fixture)
        self.assertEqual(
            "1",
            self.model["services"]["ingress-preflight"]["environment"][
                "WILDSTONE_TEST_ONLY_ALLOW_LOOPBACK"
            ],
        )

    def test_private_bind_preflight_accepts_only_exact_rfc1918_or_test_loopback(self) -> None:
        base = (PROJECT / "compose.fixture.env").read_text(encoding="utf-8")
        cases = (
            ("10.0.0.1", "0", True),
            ("172.16.0.1", "0", True),
            ("172.31.255.255", "0", True),
            ("192.168.50.10", "0", True),
            ("127.0.0.1", "1", True),
            ("127.0.0.1", "0", False),
            ("0.0.0.0", "0", False),
            ("172.32.0.1", "0", False),
            ("192.168.01.1", "0", False),
            ("203.0.113.10", "0", False),
        )
        with tempfile.TemporaryDirectory() as directory:
            for address, allow_loopback, accepted in cases:
                with self.subTest(address=address, allow_loopback=allow_loopback):
                    env_file = Path(directory) / "compose.env"
                    fixture = base.replace(
                        "WILDSTONE_INGRESS_BIND_ADDRESS=127.0.0.1",
                        f"WILDSTONE_INGRESS_BIND_ADDRESS={address}",
                    )
                    if "WILDSTONE_TEST_ONLY_ALLOW_LOOPBACK=" in fixture:
                        fixture = fixture.replace(
                            "WILDSTONE_TEST_ONLY_ALLOW_LOOPBACK=1",
                            f"WILDSTONE_TEST_ONLY_ALLOW_LOOPBACK={allow_loopback}",
                        )
                    else:
                        fixture += f"\nWILDSTONE_TEST_ONLY_ALLOW_LOOPBACK={allow_loopback}\n"
                    env_file.write_text(fixture, encoding="utf-8")
                    result = subprocess.run(
                        [
                            "docker",
                            "compose",
                            "--project-name",
                            f"wildstone-bind-test-{uuid.uuid4().hex[:12]}",
                            "--env-file",
                            str(env_file),
                            "-f",
                            str(PROJECT / "compose.yaml"),
                            "run",
                            "--rm",
                            "--no-deps",
                            "ingress-preflight",
                        ],
                        capture_output=True,
                        text=True,
                        check=False,
                        env={},
                    )
                    self.assertEqual(accepted, result.returncode == 0, result.stderr or result.stdout)

    def test_only_ingress_http_and_https_are_published(self) -> None:
        service = self.model["services"]["caddy"]
        published = sorted(
            (port["host_ip"], int(port["published"]), int(port["target"]), port["protocol"])
            for port in service["ports"]
        )

        self.assertEqual(
            [
                ("127.0.0.1", 18080, 80, "tcp"),
                ("127.0.0.1", 18443, 443, "tcp"),
            ],
            published,
        )
        self.assertNotIn("network_mode", service)
        self.assertNotIn("privileged", service)

    def test_configuration_directory_is_read_only_and_state_is_persistent(self) -> None:
        service = self.model["services"]["caddy"]
        volumes = {volume["target"]: volume for volume in service["volumes"]}

        self.assertTrue(service["read_only"])
        self.assertNotIn("/etc/caddy/Caddyfile", volumes)
        self.assertTrue(volumes["/etc/caddy"]["read_only"])
        self.assertEqual("bind", volumes["/etc/caddy"]["type"])
        self.assertEqual("/tmp/wildstone-caddy-fixture", volumes["/etc/caddy"]["source"])
        self.assertFalse(volumes["/data"].get("read_only", False))
        self.assertFalse(volumes["/config"].get("read_only", False))
        self.assertEqual("bind", volumes["/data"]["type"])
        self.assertEqual("bind", volumes["/config"]["type"])

    def test_admin_health_and_application_ports_are_not_published(self) -> None:
        service = self.model["services"]["caddy"]
        targets = {int(port["target"]) for port in service["ports"]}

        self.assertNotIn(2019, targets)
        self.assertNotIn(8080, targets)
        self.assertEqual({80, 443}, targets)
        self.assertNotIn("WILDSTONE_ARCANE_HTTPS_PORT", (PROJECT / "compose.fixture.env").read_text())

    def test_foundation_canonical_names_resolve_to_ingress_on_routing(self) -> None:
        # OIDC clients must reach the canonical HTTPS issuer through Caddy,
        # not depend on the host's optional LAN DNS configuration.
        self.assertEqual(
            ["wildstone-caddy", "wildstone.home.arpa", "auth.wildstone.home.arpa",
             "arcane.wildstone.home.arpa"],
            self.model["services"]["caddy"]["networks"]["routing"]["aliases"],
        )

    def test_caddy_uses_the_external_routing_network(self) -> None:
        service = self.model["services"]["caddy"]

        self.assertEqual({"routing"}, set(service["networks"]))
        self.assertTrue(self.model["networks"]["routing"]["external"])
        self.assertEqual("wildstone-routing-fixture", self.model["networks"]["routing"]["name"])


if __name__ == "__main__":
    unittest.main()
