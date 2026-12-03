from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

import yaml

from yaml_contract import (
    HOMARR_DIGEST_EXPRESSION,
    JWKS_SECRET_EXPRESSION,
    load_strict_authelia_yaml,
)


PROJECT = Path(__file__).resolve().parents[1]
CONFIG = PROJECT / "config" / "configuration.yml"
COMPOSE = PROJECT / "compose.yaml"
CONTRACT = PROJECT / "compose.contract.json"
FIXTURE = PROJECT / "homarr.oidc.fixture.json"
DEAD_JWKS_TEMPLATE = PROJECT / "config" / "oidc-jwks.pem.tmpl"
PLAN = PROJECT.parents[1] / "docs" / "plans" / "2026-12-03-issue-370-identity-foundation.md"


def load_configuration() -> dict:
    return load_strict_authelia_yaml(CONFIG.read_text(encoding="utf-8"))


class IdentityConfigurationTests(unittest.TestCase):
    def test_strict_yaml_rejects_duplicate_clients_keys(self) -> None:
        source = CONFIG.read_text(encoding="utf-8")
        sabotaged = source.replace(
            "    clients:\n",
            "    clients: []\n    clients:\n",
            1,
        )

        with self.assertRaisesRegex(ValueError, "duplicate YAML mapping key: 'clients'"):
            load_strict_authelia_yaml(sabotaged)

    def test_strict_yaml_rejects_hidden_duplicate_contract_fields(self) -> None:
        source = CONFIG.read_text(encoding="utf-8")
        sabotages = {
            "hidden Arcane clients": source.replace(
                "    clients:\n",
                "    clients:\n      - client_id: arcane\n    clients:\n",
                1,
            ),
            "claims policies": source.replace(
                "    claims_policies:\n",
                "    claims_policies: {}\n    claims_policies:\n",
                1,
            ),
            "client field": source.replace(
                "      - client_id: homarr\n",
                "      - client_id: arcane\n        client_id: homarr\n",
                1,
            ),
        }
        for name, sabotaged in sabotages.items():
            with self.subTest(name=name):
                with self.assertRaisesRegex(ValueError, "duplicate YAML mapping key"):
                    load_strict_authelia_yaml(sabotaged)

    def test_strict_yaml_rejects_template_allowlist_drift(self) -> None:
        source = CONFIG.read_text(encoding="utf-8")
        sabotages = {
            "missing": source.replace(HOMARR_DIGEST_EXPRESSION, '"literal"', 1),
            "extra": source + '\nunknown: {{ secret "/unknown" }}\n',
            "altered filter": source.replace("mindent 10", "mindent 8", 1),
        }
        for name, sabotaged in sabotages.items():
            with self.subTest(name=name):
                with self.assertRaisesRegex(ValueError, "template expression allowlist drift"):
                    load_strict_authelia_yaml(sabotaged)

    def test_strict_yaml_binds_allowlisted_templates_to_exact_fields(self) -> None:
        source = CONFIG.read_text(encoding="utf-8")
        swapped = source.replace(JWKS_SECRET_EXPRESSION, "__JWKS__", 1)
        swapped = swapped.replace(HOMARR_DIGEST_EXPRESSION, JWKS_SECRET_EXPRESSION, 1)
        swapped = swapped.replace("__JWKS__", HOMARR_DIGEST_EXPRESSION, 1)
        relocated = source.replace(JWKS_SECRET_EXPRESSION, '"literal-jwks"', 1).replace(
            "theme: auto\n",
            f"theme: {JWKS_SECRET_EXPRESSION}\n",
            1,
        )
        hidden_in_comment = source.replace(
            HOMARR_DIGEST_EXPRESSION,
            f'"literal-digest" # {HOMARR_DIGEST_EXPRESSION}',
            1,
        )

        for name, sabotaged in {
            "swapped": swapped,
            "relocated": relocated,
            "hidden in comment": hidden_in_comment,
        }.items():
            with self.subTest(name=name):
                with self.assertRaisesRegex(ValueError, "template expression location drift"):
                    load_strict_authelia_yaml(sabotaged)

    def test_lldap_base_dn_agrees_with_authelia(self) -> None:
        configuration = load_configuration()
        compose_source = COMPOSE.read_text(encoding="utf-8")
        match = re.search(r"^\s*LLDAP_LDAP_BASE_DN:\s*(\S+)\s*$", compose_source, re.MULTILINE)

        self.assertIsNotNone(match)
        self.assertEqual(
            match.group(1),
            configuration["authentication_backend"]["ldap"]["base_dn"],
        )
        self.assertEqual("dc=wildstone,dc=invalid", match.group(1))

    def test_authelia_uses_the_builtin_machine_admin_bind(self) -> None:
        ldap = load_configuration()["authentication_backend"]["ldap"]

        self.assertEqual("lldap", ldap["implementation"])
        self.assertEqual("ldap://lldap:3890", ldap["address"])
        self.assertEqual(
            "uid=admin,ou=people,dc=wildstone,dc=invalid",
            ldap["user"],
        )
        self.assertNotIn("password", ldap)

    def test_default_access_is_denied_and_state_is_persistent(self) -> None:
        configuration = load_configuration()

        self.assertEqual("deny", configuration["access_control"]["default_policy"])
        self.assertEqual(
            "/var/lib/authelia/db.sqlite3",
            configuration["storage"]["local"]["path"],
        )
        self.assertEqual(
            "/var/lib/authelia/notification.txt",
            configuration["notifier"]["filesystem"]["filename"],
        )

    def test_authentication_portal_sets_the_exact_oidc_issuer(self) -> None:
        configuration = load_configuration()
        cookie = configuration["session"]["cookies"]

        self.assertEqual(1, len(cookie))
        self.assertEqual("wildstone.home.arpa", cookie[0]["domain"])
        self.assertEqual(
            "https://auth.wildstone.home.arpa",
            cookie[0]["authelia_url"],
        )

    def test_homarr_is_the_sole_confidential_code_client(self) -> None:
        oidc = load_configuration()["identity_providers"]["oidc"]
        clients = oidc["clients"]

        self.assertEqual(1, len(clients))
        client = clients[0]
        self.assertEqual("homarr", client["client_id"])
        self.assertFalse(client["public"])
        self.assertEqual("one_factor", client["authorization_policy"])
        self.assertEqual("homarr", client["claims_policy"])
        self.assertEqual(["authorization_code"], client["grant_types"])
        self.assertEqual(["code"], client["response_types"])
        self.assertEqual("client_secret_basic", client["token_endpoint_auth_method"])
        self.assertEqual(
            client["token_endpoint_auth_method"],
            json.loads(FIXTURE.read_text(encoding="utf-8"))["token_endpoint_auth_method"],
        )
        self.assertTrue(client["require_pkce"])
        self.assertEqual("S256", client["pkce_challenge_method"])
        self.assertEqual(
            ["https://wildstone.home.arpa/api/auth/callback/oidc"],
            client["redirect_uris"],
        )
        self.assertEqual(
            ["openid", "profile", "email", "groups"],
            client["scopes"],
        )
        self.assertEqual(
            ["email", "email_verified", "preferred_username", "name", "groups"],
            oidc["claims_policies"]["homarr"]["id_token"],
        )

    def test_oidc_list_secrets_use_the_official_template_secret_filter(self) -> None:
        source = CONFIG.read_text(encoding="utf-8")
        compose = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
        authelia = compose["services"]["authelia"]

        self.assertFalse(DEAD_JWKS_TEMPLATE.exists(), msg="dead JWKS template artifact is tracked")
        self.assertEqual("template", authelia["environment"]["X_AUTHELIA_CONFIG_FILTERS"])
        self.assertIn(
            '{{ secret "/run/wildstone/secrets/current/identity/authelia-oidc-jwks.pem"',
            source,
        )
        self.assertIn(
            '{{ secret "/run/wildstone/secrets/current/identity/homarr-oidc-client-secret-digest" }}',
            source,
        )
        targets = {
            item["source"]: item["target"]
            for item in authelia["secrets"]
            if isinstance(item, dict)
        }
        self.assertEqual(
            "/run/wildstone/secrets/current/identity/authelia-oidc-jwks.pem",
            targets["authelia_oidc_jwks"],
        )
        self.assertEqual(
            "/run/wildstone/secrets/current/identity/homarr-oidc-client-secret-digest",
            targets["homarr_oidc_client_secret_digest"],
        )
        compose_source = COMPOSE.read_text(encoding="utf-8")
        fixture_environment = (PROJECT / "compose.fixture.env").read_text(encoding="utf-8")
        contract = json.loads(CONTRACT.read_text(encoding="utf-8"))
        self.assertNotIn("homarr_oidc_client_secret:\n", compose_source)
        self.assertNotIn("HOMARR_OIDC_CLIENT_SECRET_FILE", compose_source)
        self.assertNotIn("HOMARR_OIDC_CLIENT_SECRET_FILE", fixture_environment)
        self.assertNotIn(
            "homarr_oidc_client_secret",
            {item["name"] for item in contract["secrets"]},
        )
        self.assertEqual(
            "/run/wildstone/secrets/current/identity/homarr-oidc-client-secret",
            json.loads(FIXTURE.read_text(encoding="utf-8"))["client_secret_file"],
        )

    def test_tracked_configuration_contains_no_literal_secret(self) -> None:
        tracked_contract = "\n".join(
            path.read_text(encoding="utf-8")
            for path in (CONFIG, COMPOSE, PROJECT / "compose.fixture.env")
        )

        self.assertNotIn("BEGIN PRIVATE KEY", tracked_contract)
        self.assertNotIn("BEGIN RSA PRIVATE KEY", tracked_contract)
        self.assertNotRegex(tracked_contract, r"\$pbkdf2-[^\s]+\$")
        for line in tracked_contract.splitlines():
            if re.match(r"^\s*(?:password|client_secret):", line):
                self.assertIn("{{ secret ", line)

    def test_homarr_fixture_matches_oidc_and_excludes_arcane_authority(self) -> None:
        fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))

        self.assertEqual(
            {
                "provider": "oidc",
                "issuer": "https://auth.wildstone.home.arpa",
                "client_id": "homarr",
                "token_endpoint_auth_method": "client_secret_basic",
                "client_secret_file": "/run/wildstone/secrets/current/identity/homarr-oidc-client-secret",
                "flow": "authorization_code",
                "response_type": "code",
                "require_pkce": True,
                "pkce_challenge_method": "S256",
                "callback_url": "https://wildstone.home.arpa/api/auth/callback/oidc",
                "scopes": ["openid", "profile", "email", "groups"],
                "claims": {
                    "username": "preferred_username",
                    "email": "email",
                    "groups": "groups",
                },
                "authority_boundary": "household_oidc_only",
            },
            fixture,
        )
        tracked = " ".join(
            path.read_text(encoding="utf-8").lower()
            for path in (CONFIG, FIXTURE)
        )
        self.assertNotIn("arcane", tracked)
        self.assertNotRegex(tracked, r"(?:admin|role)[_-]?claim")
        self.assertNotIn("wildstone_owners", tracked)

    def test_plan_uses_discovery_commands_without_shadowing_stdlib_platform(self) -> None:
        plan = PLAN.read_text(encoding="utf-8")

        self.assertNotIn("python3 -m unittest platform.identity", plan)
        self.assertIn(
            "python3 -m unittest discover -s platform/identity/tests "
            "-p 'test_configuration.py' -v",
            plan,
        )
        self.assertIn(
            "python3 -m unittest discover -s platform/identity/tests "
            "-p 'test_compose.py' -k test_images_are_immutable -v",
            plan,
        )


if __name__ == "__main__":
    unittest.main()
