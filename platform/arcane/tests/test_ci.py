"""CI contract for unconditional Arcane qualification."""

from pathlib import Path
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[3]
WORKFLOW = ROOT / ".github" / "workflows" / "architecture.yml"
UNIT_COMMAND = "python3 -m unittest discover -s platform/arcane/tests -p 'test_*.py' -v"
SMOKE_COMMAND = "python3 platform/arcane/tests/real_arcane_smoke.py"
COMPOSE_VERSION = "v2.40.3"
COMPOSE_SHA256 = "dba9d98e1ba5bfe11d88c99b9bd32fc4a0624a30fafe68eea34d61a3e42fd372"
CHECKOUT_SHA = "3d3c42e5aac5ba805825da76410c181273ba90b1"
PYYAML_VERSION = "6.0.3"


def all_keys(value: object) -> set[str]:
    if isinstance(value, dict):
        return set(value) | set().union(*(all_keys(item) for item in value.values()))
    if isinstance(value, list):
        return set().union(*(all_keys(item) for item in value))
    return set()


class ArcaneCIContract(unittest.TestCase):
    def test_arcane_job_is_unconditional_pinned_isolated_and_complete(self) -> None:
        source = WORKFLOW.read_text(encoding="utf-8")
        workflow = yaml.load(source, Loader=yaml.BaseLoader)
        triggers = workflow["on"]
        self.assertEqual(set(triggers), {"push", "pull_request", "workflow_dispatch"})
        self.assertFalse({"paths", "paths-ignore"} & all_keys(triggers))

        job = workflow["jobs"]["arcane"]
        self.assertEqual("ubuntu-latest", job["runs-on"])
        self.assertEqual({"contents": "read"}, job.get("permissions", workflow.get("permissions")))
        self.assertNotIn("if", job)
        timeout = int(job["timeout-minutes"])
        self.assertGreaterEqual(timeout, 15)
        self.assertLessEqual(timeout, 45)
        self.assertFalse({"environment", "secrets"} & all_keys(job))

        commands = [step.get("run", "") for step in job["steps"]]
        checkout = job["steps"][0]
        self.assertEqual(f"actions/checkout@{CHECKOUT_SHA}", checkout["uses"])
        self.assertRegex(source, rf"actions/checkout@{CHECKOUT_SHA}\s+# v7\.0\.1")
        for step in job["steps"]:
            uses = step.get("uses", "")
            if uses.startswith("actions/checkout@"):
                self.assertRegex(uses, r"^actions/checkout@[0-9a-f]{40}$")
                self.assertNotRegex(uses, r"@v\d")
        install = next(command for command in commands if "docker-compose-linux-x86_64" in command)
        self.assertIn(f"v={COMPOSE_VERSION}", install)
        self.assertIn(COMPOSE_SHA256, install)
        self.assertIn("sha256sum -c -", install)
        self.assertIn("docker compose version", install)
        dependency = next(command for command in commands if "PyYAML==" in command)
        self.assertIn(f"PyYAML=={PYYAML_VERSION}", dependency)
        self.assertIn("--no-deps", dependency)
        self.assertIn(f"yaml.__version__ == '{PYYAML_VERSION}'", dependency)
        self.assertEqual([UNIT_COMMAND, SMOKE_COMMAND], commands[-2:])

        job_source = yaml.dump(job)
        for forbidden in (
            "self-hosted",
            "/srv/wildstone",
            "ssh ",
            "git push",
            "upload-artifact",
            "ARCANE_DEFAULT_ADMIN_PASSWORD",
            "ARCANE_ENCRYPTION_KEY",
        ):
            self.assertNotIn(forbidden, job_source)

    def test_existing_architecture_jobs_remain_present(self) -> None:
        workflow = yaml.load(WORKFLOW.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
        self.assertTrue(
            {"bootstrap", "secret-custody", "boundaries", "compose", "identity"}
            <= set(workflow["jobs"])
        )


if __name__ == "__main__":
    unittest.main()
