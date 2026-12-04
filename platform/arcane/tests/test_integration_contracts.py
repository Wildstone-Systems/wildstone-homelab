from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
REPOSITORY = PROJECT.parents[1]
ROUTES = PROJECT / "routes.fixture.json"
COMPOSE = PROJECT / "compose.yaml"
FIXTURE = PROJECT / "compose.fixture.env"
CADDY_ROUTES = REPOSITORY / "platform" / "caddy" / "routes.py"
IDENTITY_CONFIG = REPOSITORY / "platform" / "identity" / "config" / "configuration.yml"
IDENTITY_FIXTURE = REPOSITORY / "platform" / "identity" / "homarr.oidc.fixture.json"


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
        timeout=10,
    )
    if result.returncode:
        raise AssertionError("Arcane Compose render failed (details redacted)")
    return json.loads(result.stdout)


def assert_identity_excludes_arcane_authority(identity_source: str, identity_fixture: dict) -> None:
    inspected = identity_source + json.dumps(identity_fixture, sort_keys=True)
    if re.search(r"\barcane\b", inspected, re.IGNORECASE):
        raise AssertionError("identity contract must not define an Arcane client or role mapping")


class ArcaneIntegrationContractTests(unittest.TestCase):
    def test_status_cli_refuses_duplicate_managed_and_arcane_local_project_names(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "repo"
            managed = repo / "projects" / "managed" / "duplicate"
            local = root / "local"
            local_project = local / "duplicate"
            manifest = repo / "platform" / "arcane" / "ownership.json"
            managed.mkdir(parents=True)
            local_project.mkdir(parents=True)
            manifest.parent.mkdir(parents=True)
            payload = b"services: {}\n"
            (managed / "compose.yaml").write_bytes(payload)
            (local_project / "compose.yaml").write_bytes(payload)
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "arcane-integration@example.invalid"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "Arcane Integration"], check=True)
            digest = subprocess.run(
                [sys.executable, "-c", "import pathlib,sys;sys.path.insert(0,sys.argv[1]);from ownership import canonical_project_digest;print(canonical_project_digest([('compose.yaml',False,b'services: {}\\n')]))", str(PROJECT)],
                check=True, capture_output=True, text=True,
            ).stdout.strip()
            manifest.write_text(json.dumps({
                "schema_version": 1,
                "managed_root": "projects/managed",
                "arcane_local_root": str(local),
                "projects": [{"name": "duplicate", "relative_path": "duplicate", "designated_host": "arcane-host.home.arpa", "baseline_sha256": digest}],
            }))
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-qm", "fixture"], check=True)
            result = subprocess.run(
                [sys.executable, str(PROJECT / "ownership.py"), "status", "--repo", str(repo), "--manifest", str(manifest), "--arcane-local-root", str(local)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(2, result.returncode)
            report = json.loads(result.stdout)
            self.assertEqual("invalid", report["result"])
            duplicates = [item for item in report["projects"] if item["name"].casefold() == "duplicate"]
            self.assertEqual(2, len(duplicates))
            self.assertEqual({"wildstone-managed", "arcane-local"}, {item["ownership"] for item in duplicates})
            self.assertEqual(["invalid"], [item["state"] for item in duplicates if item["ownership"] == "arcane-local"])

    def test_route_fixture_passes_caddy_validation(self) -> None:
        try:
            result = subprocess.run(
                [sys.executable, str(CADDY_ROUTES), "validate", "--routes", str(ROUTES)],
                cwd=REPOSITORY,
                capture_output=True,
                text=True,
                check=False,
                timeout=5,
            )
        except subprocess.TimeoutExpired:
            self.fail("Caddy route validator timed out")
        self.assertEqual(0, result.returncode, "Arcane route validation failed (details redacted)")

    def test_route_targets_exact_arcane_alias_and_port(self) -> None:
        routes = json.loads(ROUTES.read_text(encoding="utf-8"))
        self.assertEqual(
            [
                {
                    "name": "arcane",
                    "host": "arcane.wildstone.home.arpa",
                    "upstream": "wildstone-arcane:3552",
                }
            ],
            routes["routes"],
        )

    def test_route_alias_has_exactly_one_owner_and_no_arcane_host_port(self) -> None:
        model = render_compose()
        owners = []
        for service_name, service in model["services"].items():
            attachment = service.get("networks", {}).get("routing") or {}
            if "wildstone-arcane" in attachment.get("aliases", []):
                owners.append(service_name)
        self.assertEqual(["arcane"], owners)
        self.assertNotIn("ports", model["services"]["arcane"])

        caddy_model = json.loads(
            subprocess.run(
                [
                    "docker",
                    "compose",
                    "--env-file",
                    str(REPOSITORY / "platform" / "caddy" / "compose.fixture.env"),
                    "-f",
                    str(REPOSITORY / "platform" / "caddy" / "compose.yaml"),
                    "config",
                    "--format",
                    "json",
                ],
                cwd=REPOSITORY,
                capture_output=True,
                text=True,
                check=True,
                env={},
                timeout=10,
            ).stdout
        )
        self.assertEqual({80, 443}, {port["target"] for port in caddy_model["services"]["caddy"]["ports"]})

    def test_authentication_is_local_only_and_independent_from_identity(self) -> None:
        environment = render_compose()["services"]["arcane"]["environment"]
        self.assertEqual("true", environment["ARCANE_AUTH_LOCAL_ENABLED"])
        self.assertEqual("false", environment["ARCANE_OIDC_ENABLED"])
        self.assertFalse(
            any(
                key.startswith("ARCANE_LDAP_")
                or (key.startswith("ARCANE_OIDC_") and key != "ARCANE_OIDC_ENABLED")
                or "ROLE_MAPPING" in key
                for key in environment
            )
        )

        identity_source = IDENTITY_CONFIG.read_text(encoding="utf-8")
        identity_fixture = json.loads(IDENTITY_FIXTURE.read_text(encoding="utf-8"))
        assert_identity_excludes_arcane_authority(identity_source, identity_fixture)

        username = environment["ARCANE_DEFAULT_ADMIN_USERNAME"].lower()
        self.assertNotIn(username, {"owner", "admin", "lldap_admin", "wildstone-owner"})
        self.assertEqual("wildstone-operator", username)

    def test_identity_regression_allows_additional_non_arcane_clients(self) -> None:
        identity_source = IDENTITY_CONFIG.read_text(encoding="utf-8")
        expanded_source = identity_source.replace(
            "      - client_id: homarr\n",
            "      - client_id: grafana\n"
            "        client_name: Grafana\n"
            "      - client_id: homarr\n",
            1,
        )

        assert_identity_excludes_arcane_authority(
            expanded_source,
            json.loads(IDENTITY_FIXTURE.read_text(encoding="utf-8")),
        )

    def test_secret_custody_and_git_exclusion_are_explicit(self) -> None:
        model = render_compose()
        service = model["services"]["arcane"]
        environment = service["environment"]
        self.assertEqual(
            "/run/secrets/arcane_encryption_key",
            environment["ARCANE_ENCRYPTION_KEY_FILE"],
        )
        self.assertEqual(
            "/run/secrets/arcane_admin_password",
            environment["ARCANE_DEFAULT_ADMIN_PASSWORD_FILE"],
        )
        source = COMPOSE.read_text(encoding="utf-8")
        self.assertIn("/run/wildstone/secrets/current/arcane/encryption-key", source)
        self.assertIn("/run/wildstone/secrets/current/arcane/initial-admin-password", source)

        fixture = FIXTURE.read_text(encoding="utf-8")
        for line in fixture.splitlines():
            if "_FILE=" in line:
                self.assertTrue(line.endswith("=/dev/null"))
        self.assertNotIn(".git", {mount["source"] for mount in service["volumes"]})
        self.assertFalse(any("GIT" in key or "SYNC" in key for key in environment))


if __name__ == "__main__":
    unittest.main()
