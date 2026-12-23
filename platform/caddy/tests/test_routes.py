from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROUTES_PATH = Path(__file__).resolve().parents[1] / "routes.py"
SPEC = importlib.util.spec_from_file_location("wildstone_caddy_routes", ROUTES_PATH)
assert SPEC is not None and SPEC.loader is not None
routes_module = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = routes_module
SPEC.loader.exec_module(routes_module)
ManifestError = routes_module.ManifestError
load_manifest = routes_module.load_manifest
render_caddyfile = routes_module.render_caddyfile
validate_ingress_address = routes_module.validate_ingress_address


def valid_manifest() -> dict[str, object]:
    return {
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
        ],
    }


class ManifestTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "routes.json"

    def write(self, document: object) -> None:
        self.path.write_text(json.dumps(document), encoding="utf-8")

    def load(self, document: object | None = None):
        if document is not None:
            self.write(document)
        return load_manifest(self.path)


class ManifestTests(ManifestTestCase):
    def test_valid_lan_manifest_loads_explicit_routes(self) -> None:
        loaded = self.load(valid_manifest())

        self.assertEqual(1, loaded.schema_version)
        self.assertEqual("internal", loaded.certificate_mode)
        self.assertEqual(
            ("wildstone.home.arpa", "books.wildstone.home.arpa"),
            tuple(route.host for route in loaded.routes),
        )

    def test_owned_domain_manifest_uses_the_same_explicit_contract(self) -> None:
        document = valid_manifest()
        document["routes"] = [
            {
                "name": "household",
                "host": "home.example.invalid",
                "upstream": "household-hub:7575",
            },
            {
                "name": "books",
                "host": "books.example.invalid",
                "upstream": "books-app:8080",
            },
        ]

        loaded = self.load(document)

        self.assertEqual("home.example.invalid", loaded.routes[0].host)

    def test_duplicate_json_keys_are_rejected(self) -> None:
        self.path.write_text(
            '{"schema_version":1,"schema_version":1,"certificate_mode":"internal","routes":[]}',
            encoding="utf-8",
        )

        with self.assertRaisesRegex(ManifestError, "duplicate JSON key"):
            self.load()

    def test_unknown_fields_are_rejected(self) -> None:
        document = valid_manifest()
        document["unexpected"] = True

        with self.assertRaisesRegex(ManifestError, "manifest fields"):
            self.load(document)

    def test_boolean_schema_versions_are_rejected(self) -> None:
        for value in (False, True):
            with self.subTest(value=value):
                document = valid_manifest()
                document["schema_version"] = value
                with self.assertRaisesRegex(ManifestError, "schema version"):
                    self.load(document)

    def test_unsupported_schema_and_certificate_mode_are_rejected(self) -> None:
        for field, value, message in (
            ("schema_version", 2, "schema version"),
            ("certificate_mode", "public", "certificate mode"),
        ):
            with self.subTest(field=field):
                document = valid_manifest()
                document[field] = value
                with self.assertRaisesRegex(ManifestError, message):
                    self.load(document)

    def test_empty_routes_are_rejected(self) -> None:
        document = valid_manifest()
        document["routes"] = []

        with self.assertRaisesRegex(ManifestError, "non-empty array"):
            self.load(document)

    def test_route_names_are_unique_slugs(self) -> None:
        for name in ("Household", "house hold", "-household", "household_"):
            with self.subTest(name=name):
                document = valid_manifest()
                document["routes"][0]["name"] = name  # type: ignore[index]
                with self.assertRaisesRegex(ManifestError, "route name"):
                    self.load(document)

        document = valid_manifest()
        document["routes"][1]["name"] = "household"  # type: ignore[index]
        with self.assertRaisesRegex(ManifestError, "duplicate route name"):
            self.load(document)

    def test_hosts_are_canonical_explicit_dns_names(self) -> None:
        invalid = (
            "Wildstone.home.arpa",
            "wildstone.home.arpa.",
            "*.wildstone.home.arpa",
            "https://wildstone.home.arpa",
            "wildstone.home.arpa/path",
            "192.0.2.1",
            "single-label",
            "-bad.home.arpa",
            "bad_.home.arpa",
        )
        for host in invalid:
            with self.subTest(host=host):
                document = valid_manifest()
                document["routes"][0]["host"] = host  # type: ignore[index]
                with self.assertRaisesRegex(ManifestError, "route host"):
                    self.load(document)

    def test_duplicate_hosts_are_rejected(self) -> None:
        document = valid_manifest()
        document["routes"][1]["host"] = "wildstone.home.arpa"  # type: ignore[index]

        with self.assertRaisesRegex(ManifestError, "duplicate route host"):
            self.load(document)

    def test_upstreams_are_docker_aliases_with_explicit_ports(self) -> None:
        invalid = (
            "http://household-hub:7575",
            "household-hub",
            "household-hub:0",
            "household-hub:65536",
            "192.0.2.10:7575",
            "[2001:db8::1]:7575",
            "user@household-hub:7575",
            "household_hub:7575",
            "-household:7575",
        )
        for upstream in invalid:
            with self.subTest(upstream=upstream):
                document = valid_manifest()
                document["routes"][0]["upstream"] = upstream  # type: ignore[index]
                with self.assertRaisesRegex(ManifestError, "route upstream"):
                    self.load(document)


class IngressAddressTests(unittest.TestCase):
    def test_production_accepts_only_rfc1918_ipv4_unicast(self) -> None:
        for address in ("10.23.4.5", "172.16.0.1", "172.31.255.254", "192.168.50.10"):
            with self.subTest(address=address):
                self.assertEqual(address, str(validate_ingress_address(address)))

    def test_production_rejects_non_private_unicast_and_non_ipv4_addresses(self) -> None:
        invalid = (
            "",
            "0.0.0.0",
            "127.0.0.1",
            "169.254.1.1",
            "224.0.0.1",
            "192.0.2.10",
            "198.51.100.10",
            "203.0.113.10",
            "8.8.8.8",
            "::1",
            "fd00::1",
            "not-an-address",
        )
        for address in invalid:
            with self.subTest(address=address):
                with self.assertRaisesRegex(ManifestError, "private IPv4"):
                    validate_ingress_address(address)

    def test_loopback_requires_explicit_test_only_mode(self) -> None:
        with self.assertRaisesRegex(ManifestError, "private IPv4"):
            validate_ingress_address("127.0.0.1")
        self.assertEqual(
            "127.0.0.1",
            str(validate_ingress_address("127.0.0.1", allow_test_loopback=True)),
        )


class NetworkAliasCollisionTests(ManifestTestCase):
    def docker_result(self, payload: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            args=["docker"], returncode=0, stdout=json.dumps(payload), stderr=""
        )

    def test_zero_attached_alias_claims_are_permitted(self) -> None:
        manifest = self.load(valid_manifest())
        with mock.patch.object(
            routes_module.subprocess,
            "run",
            return_value=self.docker_result([{"Containers": {}}]),
        ) as invoked:
            routes_module.check_network_alias_collisions(manifest, "wildstone-routing")

        invoked.assert_called_once()
        self.assertEqual(10, invoked.call_args.kwargs["timeout"])
        self.assertNotIn("exec", invoked.call_args.args[0])

    def test_one_attached_container_per_upstream_alias_is_permitted(self) -> None:
        manifest = self.load(valid_manifest())
        network = [{"Containers": {"id-one": {"Name": "household"}}}]
        containers = [
            {
                "Id": "id-one",
                "Name": "/household",
                "NetworkSettings": {
                    "Networks": {"wildstone-routing": {"Aliases": ["household", "household-hub"]}}
                },
            }
        ]
        with mock.patch.object(
            routes_module.subprocess,
            "run",
            side_effect=[self.docker_result(network), self.docker_result(containers)],
        ):
            routes_module.check_network_alias_collisions(manifest, "wildstone-routing")

    def test_multiple_attached_containers_claiming_an_upstream_alias_are_rejected(self) -> None:
        manifest = self.load(valid_manifest())
        network = [
            {"Containers": {"id-one": {"Name": "first"}, "id-two": {"Name": "second"}}}
        ]
        containers = [
            {
                "Id": container_id,
                "Name": f"/{name}",
                "NetworkSettings": {
                    "Networks": {
                        "wildstone-routing": {"Aliases": [name, "household-hub"]}
                    }
                },
            }
            for container_id, name in (("id-one", "first"), ("id-two", "second"))
        ]
        with mock.patch.object(
            routes_module.subprocess,
            "run",
            side_effect=[self.docker_result(network), self.docker_result(containers)],
        ):
            with self.assertRaisesRegex(ManifestError, "household-hub.*first.*second"):
                routes_module.check_network_alias_collisions(manifest, "wildstone-routing")


class RenderTests(ManifestTestCase):
    def test_opt_in_landing_is_validated_and_deterministic(self) -> None:
        manifest = self.load(valid_manifest())
        rendered = render_caddyfile(manifest, ingress='192.168.50.10')
        self.assertEqual(rendered, render_caddyfile(manifest, ingress='192.168.50.10'))
        self.assertIn('host 192.168.50.10', rendered)
        self.assertIn('path /\n', rendered)
        self.assertIn('method GET HEAD', rendered)
        self.assertIn('respond 404', rendered)
        self.assertEqual(2, rendered.count('tls internal'))
        self.assertNotIn('file_server', rendered)
        for value in ('8.8.8.8', '127.0.0.1', '192.168.1.1"<script>'):
            with self.subTest(value=value), self.assertRaises(ManifestError):
                render_caddyfile(manifest, ingress=value)

    def test_render_is_deterministic_and_default_deny(self) -> None:
        document = valid_manifest()
        first = render_caddyfile(self.load(document))
        document["routes"] = list(reversed(document["routes"]))  # type: ignore[arg-type]
        second = render_caddyfile(self.load(document))

        self.assertEqual(first, second)
        self.assertTrue(first.endswith("\n"))
        self.assertIn("admin 127.0.0.1:2019", first)
        self.assertIn("skip_install_trust", first)
        self.assertIn("strict_sni_host on", first)
        self.assertIn("http://127.0.0.1:8080", first)
        self.assertIn("path /healthz", first)
        self.assertIn("http:// {\n\trespond 404\n}", first)
        self.assertIn("books.wildstone.home.arpa {", first)
        self.assertIn("reverse_proxy books-app:8080", first)
        self.assertIn("wildstone.home.arpa {", first)
        self.assertIn("reverse_proxy household-hub:7575", first)
        self.assertEqual(2, first.count("tls internal"))
        self.assertNotIn("*.wildstone", first)

    def test_render_quotes_no_user_controlled_values(self) -> None:
        rendered = render_caddyfile(self.load(valid_manifest()))

        self.assertNotIn("http://household-hub", rendered)
        self.assertNotIn("https://household-hub", rendered)

    def test_hostname_native_landing_links_manifest_hosts_without_numeric_https_aliases(self) -> None:
        document = valid_manifest()
        document["routes"][0]["name"] = "homarr"
        document["routes"].append({
            "name": "arcane",
            "host": "arcane.wildstone.home.arpa",
            "upstream": "wildstone-arcane:3552",
        })
        manifest = self.load(document)
        rendered = render_caddyfile(
            manifest, ingress="192.168.50.10", native=True)

        self.assertIn('href="https://wildstone.home.arpa/"', rendered)
        self.assertIn('href="https://arcane.wildstone.home.arpa/"', rendered)
        self.assertIn('host-record=wildstone.home.arpa,192.168.50.10', rendered)
        self.assertIn('host-record=arcane.wildstone.home.arpa,192.168.50.10', rendered)
        self.assertNotIn('https://192.168.50.10', rendered)
        self.assertNotIn('8443', rendered)
        self.assertNotIn('default_sni', rendered)
        self.assertIn('strict_sni_host on', rendered)
        self.assertIn('wildstone.home.arpa {\n\ttls internal', rendered)
        self.assertIn('arcane.wildstone.home.arpa {\n\ttls internal', rendered)


class DnsmasqRenderTests(ManifestTestCase):
    def test_dnsmasq_fragment_is_deterministic_exact_and_ipv4_only(self) -> None:
        document = valid_manifest()
        first = routes_module.render_dnsmasq_fragment(
            self.load(document), validate_ingress_address("192.168.50.10")
        )
        document["routes"] = list(reversed(document["routes"]))  # type: ignore[arg-type]
        second = routes_module.render_dnsmasq_fragment(
            self.load(document), validate_ingress_address("192.168.50.10")
        )

        self.assertEqual(first, second)
        self.assertEqual(
            "host-record=books.wildstone.home.arpa,192.168.50.10\n"
            "host-record=wildstone.home.arpa,192.168.50.10\n",
            first,
        )
        self.assertNotIn("address=/", first)
        self.assertNotIn("*", first)

    def test_dnsmasq_fragment_rejects_non_private_ingress(self) -> None:
        with self.assertRaisesRegex(ManifestError, "private IPv4"):
            routes_module.render_dnsmasq_fragment(
                self.load(valid_manifest()), routes_module.ipaddress.ip_address("192.0.2.10")
            )


class CommandTests(ManifestTestCase):
    def run_cli(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(ROUTES_PATH), *arguments],
            capture_output=True,
            text=True,
            check=False,
        )

    def test_check_aliases_uses_selected_network_and_manifest(self) -> None:
        self.write(valid_manifest())
        with mock.patch.object(routes_module, "check_network_alias_collisions") as check:
            result = routes_module.main(
                [
                    "check-aliases",
                    "--routes",
                    str(self.path),
                    "--network",
                    "wildstone-routing",
                ]
            )

        self.assertEqual(0, result)
        checked_manifest, checked_network = check.call_args.args
        self.assertEqual("wildstone-routing", checked_network)
        self.assertEqual("household-hub:7575", checked_manifest.routes[0].upstream)

    def test_validate_bind_rejects_loopback_in_production(self) -> None:
        result = self.run_cli("validate-bind", "--address", "127.0.0.1")

        self.assertEqual(2, result.returncode)
        self.assertIn("private IPv4", result.stderr)

    def test_validate_bind_allows_loopback_only_for_test_fixtures(self) -> None:
        result = self.run_cli(
            "validate-bind", "--address", "127.0.0.1", "--allow-test-loopback"
        )

        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual("", result.stdout)
        self.assertEqual("", result.stderr)

    def test_validate_is_quiet_and_read_only(self) -> None:
        self.write(valid_manifest())
        before = self.path.read_bytes()

        result = self.run_cli("validate", "--routes", str(self.path))

        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual("", result.stdout)
        self.assertEqual("", result.stderr)
        self.assertEqual(before, self.path.read_bytes())

    def test_render_atomically_replaces_output(self) -> None:
        self.write(valid_manifest())
        output = Path(self.directory.name) / "Caddyfile"
        output.write_text("old\n", encoding="utf-8")

        result = self.run_cli("render", "--routes", str(self.path), "--output", str(output))

        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual("", result.stdout)
        self.assertEqual("", result.stderr)
        self.assertEqual(render_caddyfile(load_manifest(self.path)), output.read_text(encoding="utf-8"))
        self.assertEqual([], list(output.parent.glob(".Caddyfile.*")))

    def test_render_dnsmasq_atomically_replaces_output(self) -> None:
        self.write(valid_manifest())
        output = Path(self.directory.name) / "wildstone.conf"
        output.write_text("old\n", encoding="utf-8")

        result = self.run_cli(
            "render-dnsmasq",
            "--routes",
            str(self.path),
            "--address",
            "192.168.50.10",
            "--output",
            str(output),
        )

        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(
            "host-record=books.wildstone.home.arpa,192.168.50.10\n"
            "host-record=wildstone.home.arpa,192.168.50.10\n",
            output.read_text(encoding="utf-8"),
        )
        self.assertEqual([], list(output.parent.glob(".wildstone.conf.*")))

    def test_failed_render_preserves_previous_output(self) -> None:
        self.write({"schema_version": 1, "certificate_mode": "internal", "routes": []})
        output = Path(self.directory.name) / "Caddyfile"
        output.write_text("known-good\n", encoding="utf-8")

        result = self.run_cli("render", "--routes", str(self.path), "--output", str(output))

        self.assertEqual(2, result.returncode)
        self.assertEqual("", result.stdout)
        self.assertEqual("known-good\n", output.read_text(encoding="utf-8"))
        self.assertIn("invalid route manifest", result.stderr)
        self.assertNotIn(str(self.path), result.stderr)

    def test_write_failure_returns_stable_error_without_traceback(self) -> None:
        self.write(valid_manifest())
        output = Path(self.directory.name) / "missing" / "Caddyfile"

        result = self.run_cli("render", "--routes", str(self.path), "--output", str(output))

        self.assertEqual(2, result.returncode)
        self.assertEqual("", result.stdout)
        self.assertEqual("cannot write rendered Caddy configuration\n", result.stderr)
        self.assertNotIn("Traceback", result.stderr)


if __name__ == "__main__":
    unittest.main()
