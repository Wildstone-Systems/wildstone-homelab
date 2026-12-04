from __future__ import annotations

import re
import unittest
from pathlib import Path

SCRIPT = Path(__file__).with_name("real_homarr_smoke.py")


class RealSmokeHarnessContract(unittest.TestCase):
    def test_runtime_auth_fixture_contains_no_committed_credential(self) -> None:
        source = SCRIPT.read_text()
        self.assertNotIn("PUBLIC_BASIC_CREDENTIAL", source)
        self.assertIsNone(re.search(r"basic_auth \{\\n\s+[A-Za-z0-9_-]+ \\$2[aby]\\$", source))
        for phrase in ("runtime_basic_username", "runtime_basic_password", "hash-password", "input_bytes="):
            self.assertIn(phrase, source)

    def test_household_items_are_read_back_from_supported_runtime_interfaces(self) -> None:
        source = SCRIPT.read_text()
        for phrase in ("board.getBoardByName", "app.selectable", "observed_household_items", "expected_household_items"):
            self.assertIn(phrase, source)
        self.assertNotIn('"household_items": 3', source)
        self.assertIn('"household_items": len(observed_household_items)', source)

    def test_generated_credentials_are_scanned_out_of_all_runtime_logs(self) -> None:
        source = SCRIPT.read_text()
        for phrase in (
            "assert_sensitive_values_absent",
            "generated_sensitive_values",
            '"docker", "logs", "--tail"',
            "OidcHandler.generated_sensitive_values",
            "browser.cookie_values",
            "compose_before",
            '"evidence": json.dumps(evidence',
            "credential appeared in runtime logs",
        ):
            self.assertIn(phrase, source)
        self.assertNotIn("failure +=", source)

    def test_harness_is_bounded_isolated_and_exactly_cleaned(self) -> None:
        source = SCRIPT.read_text()
        for phrase in (
            "wildstone-homarr-smoke-",
            "start_new_session=True",
            "timeout=",
            "127.0.0.1",
            "api/health/live",
            "linux/amd64",
            "AUTH_OIDC_CLIENT_SECRET_FILE",
            "SECRET_ENCRYPTION_KEY_FILE",
            "AUTH_SECRET_FILE",
            "api/auth/providers",
            "production-shaped TLS and forwarded origin callback",
            "client_secret_basic",
            "code_challenge_method", "S256", "code_verifier",
            "ThreadingHTTPServer",
            "observations",
            "authenticated protected access",
            "first external administrator",
            "local logout invalidated session",
            "second fresh login",
            "ordinary user denied administration board",
            "admin user rendered Arcane tile",
            "Caddy-routed independent app",
            "Arcane-equivalent authenticated recovery surface",
            "docker compose up",
            "SSH-2.0-Wildstone-isolated-boundary",
            "network\", \"inspect",
            "force-recreate",
            "persistence",
            "Homarr was stopped",
            '"docker", "rm", "-f"',
            '"docker", "network", "rm"',
            "cleanup",
        ):
            self.assertIn(phrase, source)
        for forbidden in ("docker system prune", "docker container prune", "docker network prune", "--filter label="):
            self.assertNotIn(forbidden, source)
        self.assertNotIn("invalid_grant", source)


if __name__ == "__main__":
    unittest.main()
