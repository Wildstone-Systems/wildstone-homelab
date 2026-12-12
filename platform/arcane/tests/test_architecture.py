"""Authoritative architecture contract for Arcane."""

from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[3]
ARCHITECTURE = ROOT / "docs" / "architecture" / "README.md"


class ArcaneArchitectureContract(unittest.TestCase):
    def test_arcane_authority_roots_and_recovery_are_authoritative(self) -> None:
        text = ARCHITECTURE.read_text(encoding="utf-8")
        for value in (
            "platform/arcane",
            "/srv/wildstone/platform/arcane/data",
            "/srv/wildstone/config/projects/<project>",
            "catalog/README.md",
            "wildstone-routing",
            "wildstone-arcane",
            "direct rootful Docker socket",
            "host-root equivalent",
            "local authentication is enabled",
            "OIDC is disabled",
            "managed",
            "modified",
            "custom",
            "dirty",
            "pending",
            "ARCANE_AUTO_UPDATE=false",
            "SSH and direct Compose",
            "platform/arcane/README.md",
        ):
            self.assertIn(value, text)
        self.assertRegex(text, r"Caddy (?:is|remains) the only (?:HTTP|web) publisher")
        self.assertRegex(text, r"separate\s+local\s+administrator")
        self.assertRegex(text, r"household Owner[^\n]*(?:does not|never)[^\n]*Arcane")
        self.assertRegex(text, r"(?i)local Git[^\n]*(?:authoritative|authority)")
        self.assertRegex(text, r"no silent or\s+automatic reset")
        self.assertRegex(text, r"no managed Git write-back")
        self.assertRegex(text, r"Arcane (?:stopped|unavailable)")
        self.assertRegex(text, r"no live\s+deployment")

    def test_identity_owner_denial_remains_present(self) -> None:
        text = ARCHITECTURE.read_text(encoding="utf-8")
        self.assertIn("The household Owner controls household OIDC group and application access only", text)
        self.assertIn("it does not grant root, SSH, Docker, Caddy, or Arcane authority", text)


if __name__ == "__main__":
    unittest.main()