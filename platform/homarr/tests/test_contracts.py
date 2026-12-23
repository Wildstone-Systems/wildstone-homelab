from __future__ import annotations

import json
import unittest
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
REPO = PROJECT.parents[1]


class HomarrIntegrationContractTests(unittest.TestCase):
    def test_oidc_contract_matches_identity_and_runtime(self) -> None:
        identity = json.loads((REPO / "platform/identity/homarr.oidc.fixture.json").read_text())
        contract = json.loads((PROJECT / "oidc.fixture.json").read_text())
        self.assertEqual(identity, contract)
        compose = (PROJECT / "compose.yaml").read_text()
        expected = {
            "AUTH_PROVIDERS": "${WILDSTONE_HOMARR_AUTH_PROVIDERS:-oidc}",
            "AUTH_URL": "${WILDSTONE_HOMARR_AUTH_URL:-https://wildstone.home.arpa}",
            "AUTH_OIDC_ISSUER": identity["issuer"],
            "AUTH_OIDC_CLIENT_ID": identity["client_id"],
            "AUTH_OIDC_SCOPE_OVERWRITE": " ".join(identity["scopes"]),
            "AUTH_OIDC_GROUPS_ATTRIBUTE": identity["claims"]["groups"],
            "AUTH_OIDC_NAME_ATTRIBUTE_OVERWRITE": identity["claims"]["username"],
            "AUTH_OIDC_TOKEN_ENDPOINT_AUTH_METHOD": identity["token_endpoint_auth_method"],
        }
        for key, value in expected.items():
            self.assertIn(f"{key}: {value}", compose)
        self.assertTrue(identity["require_pkce"])
        self.assertEqual("S256", identity["pkce_challenge_method"])
        self.assertEqual("authorization_code", identity["flow"])
        self.assertEqual("code", identity["response_type"])
        self.assertEqual("https://wildstone.home.arpa/api/auth/callback/oidc", identity["callback_url"])

    def test_admin_arcane_visibility_uses_a_separate_private_board(self) -> None:
        policy = json.loads((PROJECT / "boards.fixture.json").read_text())
        self.assertEqual("wildstone_owners", policy["external_admin_group"])
        household, admin = policy["boards"]
        self.assertEqual("household", household["slug"])
        self.assertNotIn("arcane", json.dumps(household).lower())
        self.assertGreaterEqual(len(household["items"]), 3)
        self.assertEqual({"Jellyfin", "Photos", "Recipes"}, {item["name"] for item in household["items"]})
        self.assertEqual("administration", admin["slug"])
        self.assertFalse(admin["public"])
        self.assertEqual([{"group": "wildstone_owners", "level": "view"}], admin["access"])
        self.assertEqual(
            [{"type": "app", "name": "Arcane", "url": "https://arcane.wildstone.home.arpa"}],
            admin["items"],
        )
        forbidden = ("password", "credential", "token", "session", "api", "docker", "ssh", "root", "header")
        item = json.dumps(admin["items"]).lower()
        for word in forbidden:
            self.assertNotIn(word, item)

    def test_route_contract_is_existing_caddy_alias(self) -> None:
        route = json.loads((PROJECT / "routes.fixture.json").read_text())
        self.assertEqual(
            [{"name": "household", "host": "wildstone.home.arpa", "upstream": "household-hub:7575"}],
            route["routes"],
        )

    def test_runbook_documents_supported_onboarding_and_authority_boundary(self) -> None:
        text = (PROJECT / "README.md").read_text()
        for phrase in (
            "board-level ACLs, not tile-level or section-level ACLs",
            "separate private administrator board",
            "supported onboarding UI",
            "wildstone_owners",
            "Jellyfin", "Photos", "Recipes",
            "real browser sessions",
            "no direct database editing",
            "client_secret_basic",
            "PKCE S256",
            "clears its local Homarr session",
            "separate local Arcane login",
            "does not grant root, SSH, Docker, Caddy, Arcane API, credential, token, or session authority",
            "Homarr unavailable",
            "direct Compose",
            "physical host reboot remains a live-host qualification",
        ):
            self.assertIn(phrase, text)

    def test_architecture_records_homarr_boundary(self) -> None:
        text = (REPO / "docs/architecture/README.md").read_text()
        for phrase in (
            "### Homarr household-hub boundary",
            "household-hub:7575",
            "separate private administrator board",
            "board-level ACLs",
            "Homarr failure does not gate",
        ):
            self.assertIn(phrase, text)

    def test_identity_custody_is_one_complete_generation(self) -> None:
        text = (REPO / "platform/identity/README.md").read_text()
        self.assertIn("exactly these twelve files", text)
        self.assertIn("/run/wildstone/secrets/current/identity/homarr-oidc-client-secret", text)
        self.assertIn("all twelve identity artifacts must be nonempty", text)
        self.assertIn("one complete identity generation", text)
        self.assertIn("must not seal or project a partial Homarr-only identity document", text)
        identity_compose = (REPO / "platform/identity/compose.yaml").read_text()
        self.assertNotIn("homarr-oidc-client-secret\n", identity_compose)

    def test_caddy_public_ca_custody_and_rotation_are_documented(self) -> None:
        homarr = (PROJECT / "README.md").read_text()
        caddy = (REPO / "platform/caddy/README.md").read_text()
        for phrase in (
            "/srv/wildstone/config/platform/caddy/wildstone-local-root.crt",
            "NODE_EXTRA_CA_CERTS",
            "LOCAL_CERTIFICATE_PATH",
            "public certificate only",
            "fails closed",
            "CA rotation",
            "same running Homarr process",
            "dynamically reloads the replaced public certificate",
        ):
            self.assertIn(phrase, homarr)
        self.assertIn("Homarr", caddy)
        self.assertIn("/srv/wildstone/config/platform/caddy/wildstone-local-root.crt", caddy)
        self.assertIn("must never mount `root.key`", caddy)


if __name__ == "__main__":
    unittest.main()
