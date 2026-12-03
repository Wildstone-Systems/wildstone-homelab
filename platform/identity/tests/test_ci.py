"""CI contract for unconditional identity qualification."""

from pathlib import Path
import unittest

import yaml


REPO = Path(__file__).resolve().parents[3]
WORKFLOW = REPO / ".github" / "workflows" / "architecture.yml"
UNIT_COMMAND = (
    "python3 -m unittest discover -s platform/identity/tests "
    "-p 'test_*.py' -v"
)
SMOKE_COMMAND = "python3 platform/identity/tests/real_identity_smoke.py"
COMPOSE_VERSION = "v2.40.3"
COMPOSE_SHA256 = "dba9d98e1ba5bfe11d88c99b9bd32fc4a0624a30fafe68eea34d61a3e42fd372"


class IdentityCIContract(unittest.TestCase):
    def test_identity_job_is_unconditional_pinned_and_complete(self) -> None:
        source = WORKFLOW.read_text(encoding="utf-8")
        workflow = yaml.load(source, Loader=yaml.BaseLoader)

        triggers = workflow["on"]
        self.assertEqual(set(triggers), {"push", "pull_request", "workflow_dispatch"})

        def mapping_keys(value: object) -> set[str]:
            if isinstance(value, dict):
                return set(value) | set().union(
                    *(mapping_keys(item) for item in value.values())
                )
            if isinstance(value, list):
                return set().union(*(mapping_keys(item) for item in value))
            return set()

        self.assertFalse({"paths", "paths-ignore"} & mapping_keys(triggers))

        self.assertIn("identity", workflow["jobs"])
        job = workflow["jobs"]["identity"]
        self.assertEqual(job["runs-on"], "ubuntu-latest")
        self.assertGreaterEqual(int(job["timeout-minutes"]), 30)
        self.assertLessEqual(int(job["timeout-minutes"]), 60)
        self.assertEqual(job.get("permissions", workflow.get("permissions")), {"contents": "read"})

        commands = [step.get("run", "") for step in job["steps"]]
        install = next(command for command in commands if "docker-compose-linux-x86_64" in command)
        self.assertIn(f"v={COMPOSE_VERSION}", install)
        self.assertIn(COMPOSE_SHA256, install)
        self.assertIn("sha256sum -c -", install)
        self.assertIn("docker compose version", install)
        self.assertEqual(commands[-2:], [UNIT_COMMAND, SMOKE_COMMAND])


if __name__ == "__main__":
    unittest.main()