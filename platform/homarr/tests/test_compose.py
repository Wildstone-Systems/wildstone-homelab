from __future__ import annotations

import json
import subprocess
import unittest
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
IMAGE = "ghcr.io/homarr-labs/homarr:v2.15.0@sha256:0ea7b4fcefdb21c4fbaffcb8195f5644fbcd32123cc1558d4dd2ed11f9081883"


def render() -> dict:
    result = subprocess.run(
        ["docker", "compose", "--env-file", str(PROJECT / "compose.fixture.env"),
         "-f", str(PROJECT / "compose.yaml"), "config", "--format", "json"],
        check=True, capture_output=True, text=True, env={}, timeout=30,
    )
    return json.loads(result.stdout)


class HomarrComposeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.model = render()
        cls.service = cls.model["services"]["homarr"]

    def test_image_is_exactly_pinned_for_linux_amd64(self) -> None:
        self.assertEqual(IMAGE, self.service["image"])
        self.assertEqual("linux/amd64", self.service["platform"])

    def test_appdata_is_fail_closed_persistence(self) -> None:
        mount = next(v for v in self.service["volumes"] if v["target"] == "/appdata")
        self.assertEqual("bind", mount["type"])
        self.assertEqual("/tmp/wildstone-homarr-fixture/appdata", mount["source"])
        source = (PROJECT / "compose.yaml").read_text(encoding="utf-8")
        self.assertRegex(source, r"(?s)target: /appdata.{0,120}create_host_path: false")
        contract = json.loads((PROJECT / "compose.contract.json").read_text())
        self.assertEqual(
            [{
                "service": "homarr",
                "source": "/tmp/wildstone-homarr-fixture/appdata",
                "target": "/appdata",
            }],
            contract["persistence"],
        )

    def test_routing_is_caddy_only(self) -> None:
        self.assertNotIn("ports", self.service)
        self.assertEqual(["household-hub"], self.service["networks"]["routing"]["aliases"])
        self.assertEqual("wildstone-routing-fixture", self.model["networks"]["routing"]["name"])
        self.assertTrue(self.model["networks"]["routing"]["external"])
        self.assertEqual(["7575"], sorted(self.service["expose"]))

    def test_hardening_health_and_no_host_authority(self) -> None:
        self.assertEqual("unless-stopped", self.service["restart"])
        self.assertNotIn("privileged", self.service)
        self.assertNotIn("cap_add", self.service)
        self.assertIn("no-new-privileges:true", self.service["security_opt"])
        self.assertEqual(
            ["CMD", "node", "-e", "fetch('http://127.0.0.1:7575/api/health/live', { method: 'HEAD', signal: AbortSignal.timeout(4000) }).then((response) => { process.exitCode = Number(!response.ok); }).catch(() => { process.exitCode = 1; })"],
            self.service["healthcheck"]["test"],
        )
        text = (PROJECT / "compose.yaml").read_text()
        for forbidden in ("docker.sock", "privileged:", "network_mode: host", "arcane"):
            self.assertNotIn(forbidden, text.lower())

    def test_secrets_use_native_file_interface(self) -> None:
        expected = {
            "homarr_oidc_client_secret": "AUTH_OIDC_CLIENT_SECRET_FILE",
            "homarr_auth_secret": "AUTH_SECRET_FILE",
            "homarr_encryption_key": "SECRET_ENCRYPTION_KEY_FILE",
        }
        self.assertEqual(set(expected), set(self.model["secrets"]))
        refs = {ref["source"] for ref in self.service["secrets"]}
        self.assertEqual(set(expected), refs)
        for name, variable in expected.items():
            self.assertEqual("/dev/null", self.model["secrets"][name]["file"])
            self.assertEqual(f"/run/secrets/{name}", self.service["environment"][variable])
        rendered = json.dumps(self.model, sort_keys=True)
        self.assertNotIn("AUTH_OIDC_CLIENT_SECRET\"", rendered)
        self.assertNotIn("SECRET_ENCRYPTION_KEY\"", rendered)
        self.assertNotIn("AUTH_SECRET\"", rendered)

    def test_oidc_uses_only_caddy_public_root_ca_for_tls_trust(self) -> None:
        trust_path = "/run/wildstone/trust/caddy-local-root.crt"
        self.assertEqual(trust_path, self.service["environment"]["NODE_EXTRA_CA_CERTS"])
        self.assertEqual("/run/wildstone/trust", self.service["environment"]["LOCAL_CERTIFICATE_PATH"])
        self.assertNotIn("NODE_TLS_REJECT_UNAUTHORIZED", self.service["environment"])
        mount = next(volume for volume in self.service["volumes"] if volume["target"] == trust_path)
        self.assertEqual("bind", mount["type"])
        self.assertEqual("/tmp/wildstone-homarr-fixture/caddy-local-root.crt", mount["source"])
        self.assertTrue(mount["read_only"])
        source = (PROJECT / "compose.yaml").read_text(encoding="utf-8")
        self.assertRegex(
            source,
            r"(?s)source: \$\{CADDY_PUBLIC_ROOT_CA_FILE:.+?target: /run/wildstone/trust/caddy-local-root\.crt.+?read_only: true.+?create_host_path: false",
        )
        self.assertNotIn("root.key", source)


if __name__ == "__main__":
    unittest.main()
