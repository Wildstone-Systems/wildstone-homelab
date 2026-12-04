from __future__ import annotations

import unittest
from pathlib import Path

SCRIPT = Path(__file__).with_name("real_homarr_smoke.py")


class RealSmokeHarnessContract(unittest.TestCase):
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
            "X-Forwarded-Proto",
            "X-Forwarded-Host",
            "client_secret_basic",
            "code_challenge_method=S256",
            "ThreadingHTTPServer",
            "token_observation",
            "auth_observation",
            "network\", \"inspect",
            "force-recreate",
            "persistence",
            "homarr-down",
            "docker rm -f",
            "docker network rm",
            "cleanup",
        ):
            self.assertIn(phrase, source)
        for forbidden in ("docker system prune", "docker container prune", "docker network prune", "--filter label="):
            self.assertNotIn(forbidden, source)


if __name__ == "__main__":
    unittest.main()
