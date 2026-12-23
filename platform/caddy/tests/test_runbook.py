from __future__ import annotations

import unittest
from pathlib import Path

README = Path(__file__).resolve().parents[1] / "README.md"


class RunbookContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.text = README.read_text(encoding="utf-8")

    def test_runbook_covers_required_network_and_trust_modes(self) -> None:
        required = (
            "LAN DNS installation",
            "Certificate trust installation",
            "Owned-domain split DNS",
            "Optional Tailscale access",
            "DNS rollback",
            "Certificate trust rollback",
            "Break-glass access",
        )
        for heading in required:
            with self.subTest(heading=heading):
                self.assertIn(heading, self.text)

    def test_runbook_names_ca_backup_and_safe_client_export(self) -> None:
        self.assertIn("/data/caddy/pki/authorities/local/root.crt", self.text)
        self.assertIn("root.key", self.text)
        self.assertIn("sha256sum", self.text)
        self.assertIn("encrypted off-host backup", self.text)

    def test_runbook_has_reproducible_validation_and_break_glass_commands(self) -> None:
        required = (
            "python3 platform/caddy/routes.py validate",
            "python3 platform/caddy/routes.py render",
            "docker compose config",
            "caddy validate",
            "curl --cacert",
            "curl --resolve",
            "docker compose logs caddy",
            "docker compose restart caddy",
        )
        for command in required:
            with self.subTest(command=command):
                self.assertIn(command, self.text)

    def test_runbook_forbids_application_port_publication_and_insecure_tls(self) -> None:
        self.assertIn("must not publish host ports", self.text)
        self.assertIn("Never use `curl -k`", self.text)
        self.assertIn("exact A records", self.text)
        self.assertIn("no wildcard", self.text.lower())

    def test_deployment_flow_validates_bind_and_aliases_before_start_and_reload(self) -> None:
        bind = "-f platform/caddy/compose.yaml run --rm ingress-preflight"
        aliases = "python3 platform/caddy/routes.py check-aliases"
        start = "-f platform/caddy/compose.yaml up -d"
        reload_command = "caddy reload --config /etc/caddy/Caddyfile"

        self.assertIn(bind, self.text)
        self.assertIn(aliases, self.text)
        self.assertLess(self.text.index(bind), self.text.index(start))
        self.assertLess(self.text.index(aliases), self.text.index(start))
        self.assertLess(self.text.rindex(aliases), self.text.index(reload_command))

    def test_deployment_flow_uses_compose_preflight_and_directory_config_mount(self) -> None:
        self.assertIn("ingress-preflight", self.text)
        self.assertIn("WILDSTONE_INGRESS_BIND_ADDRESS", self.text)
        self.assertIn("CADDY_CONFIG_DIR=/srv/wildstone/config/platform/caddy", self.text)
        self.assertNotIn("CADDY_CONFIG_PATH", self.text)
        self.assertIn("read-only directory bind", self.text)
        self.assertIn("actual `WILDSTONE_INGRESS_BIND_ADDRESS`", self.text)

    def test_dnsmasq_install_and_rollback_are_exact_and_tested(self) -> None:
        required = (
            "python3 platform/caddy/routes.py render-dnsmasq",
            "/etc/dnsmasq.d/wildstone.conf",
            "/var/backups/wildstone-dnsmasq/wildstone.conf",
            "sudo dnsmasq --test",
            "sudo systemctl restart dnsmasq",
            "dig @192.168.50.1",
            "sudo rm -f /etc/dnsmasq.d/wildstone.conf",
        )
        for command in required:
            with self.subTest(command=command):
                self.assertIn(command, self.text)
        self.assertEqual(2, self.text.count("sudo systemctl restart dnsmasq"))
        self.assertNotIn("sudo systemctl reload dnsmasq", self.text)

    def test_dns_handoff_is_explicit_about_lan_tailscale_and_current_binding(self) -> None:
        for fact in (
            "DHCP resolver distribution",
            "conditional forwarding",
            "restricted nameserver",
            "MagicDNS does not accept arbitrary application records",
            "RFC 1918 ingress address only",
            "will not make Caddy listen on that Tailscale address",
            "qualified subnet route",
            "LAN/Tailscale DNS views",
            "does not configure",
        ):
            with self.subTest(fact=fact):
                self.assertIn(fact, self.text)


if __name__ == "__main__":
    unittest.main()
