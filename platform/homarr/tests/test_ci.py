"""CI contract for unconditional Homarr qualification."""
from pathlib import Path
import re
import unittest
import yaml

ROOT = Path(__file__).resolve().parents[3]
WORKFLOW = ROOT / ".github/workflows/architecture.yml"
REQUIREMENTS = ROOT / "platform/homarr/ci-requirements.txt"
UNIT = "python3 -m unittest discover -s platform/homarr/tests -p 'test_*.py' -v"
SMOKE = "python3 platform/homarr/tests/real_homarr_smoke.py"
CHECKOUT = "3d3c42e5aac5ba805825da76410c181273ba90b1"


def keys(value: object) -> set[str]:
    if isinstance(value, dict):
        return set(value) | set().union(*(keys(v) for v in value.values()))
    if isinstance(value, list):
        return set().union(*(keys(v) for v in value))
    return set()


class HomarrCIContract(unittest.TestCase):
    def test_homarr_job_is_unconditional_and_complete(self) -> None:
        source = WORKFLOW.read_text()
        workflow = yaml.load(source, Loader=yaml.BaseLoader)
        self.assertEqual({"push", "pull_request", "workflow_dispatch"}, set(workflow["on"]))
        self.assertFalse({"paths", "paths-ignore"} & keys(workflow["on"]))
        job = workflow["jobs"]["homarr"]
        self.assertEqual("ubuntu-latest", job["runs-on"])
        self.assertEqual({"contents": "read"}, job.get("permissions", workflow["permissions"]))
        self.assertNotIn("if", job)
        self.assertLessEqual(int(job["timeout-minutes"]), 45)
        self.assertFalse({"environment", "secrets"} & keys(job))
        self.assertEqual(f"actions/checkout@{CHECKOUT}", job["steps"][0]["uses"])
        commands = [step.get("run", "") for step in job["steps"]]
        self.assertEqual([UNIT, SMOKE], commands[-2:])
        self.assertIn("v=v2.40.3", "\n".join(commands))
        self.assertIn("dba9d98e1ba5bfe11d88c99b9bd32fc4a0624a30fafe68eea34d61a3e42fd372", "\n".join(commands))

    def test_existing_jobs_remain(self) -> None:
        workflow = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)
        self.assertTrue({"bootstrap", "secret-custody", "boundaries", "compose", "identity", "arcane"} <= set(workflow["jobs"]))

    def test_homarr_yaml_parser_is_binary_hash_locked_for_supported_cpython(self) -> None:
        workflow = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)
        job = workflow["jobs"]["homarr"]
        commands = "\n".join(step.get("run", "") for step in job["steps"])
        self.assertIn("sys.implementation.name == 'cpython'", commands)
        self.assertIn("(3, 11) <= sys.version_info[:2] <= (3, 14)", commands)
        self.assertIn(
            "--require-hashes --only-binary=:all: --no-deps -r platform/homarr/ci-requirements.txt",
            commands,
        )
        self.assertNotIn("pip install --disable-pip-version-check --no-deps 'PyYAML==6.0.3'", commands)
        locked = REQUIREMENTS.read_text()
        self.assertIn("PyYAML==6.0.3", locked)
        hashes = re.findall(r"--hash=sha256:([0-9a-f]{64})(?:\s|$)", locked)
        self.assertEqual(4, len(hashes))
        self.assertTrue(all(len(value) == 64 and set(value) <= set("0123456789abcdef") for value in hashes))


if __name__ == "__main__":
    unittest.main()
