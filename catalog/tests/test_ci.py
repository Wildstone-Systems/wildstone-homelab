"""Structural contract for the unconditional catalog CI job."""

from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github/workflows/architecture.yml"
REQUIRED_JOBS = {
    "bootstrap", "secret-custody", "boundaries", "compose", "identity",
    "arcane", "homarr", "catalog", "audiobookshelf-reboot",
}
CHECKOUT_SHA = "3d3c42e5aac5ba805825da76410c181273ba90b1"
COMPOSE_SHA256 = "dba9d98e1ba5bfe11d88c99b9bd32fc4a0624a30fafe68eea34d61a3e42fd372"
CATALOG_UNIT_COMMAND = (
    'env -u PYTHONPATH HOME="$RUNNER_HOME" TMPDIR="$UNIT_WORKSPACE/tmp" '
    'PATH="$RUNNER_TEMP/catalog-venv/bin:$PATH" PYTHONDONTWRITEBYTECODE=1 '
    '"$RUNNER_TEMP/catalog-venv/bin/python" -B -m unittest '
    'discover -s catalog/tests -p "test_*.py" -v'
)
CATALOG_UNIT_NAMESPACE = (
    'mount --bind "$UNIT_DOCKER_ROOT" /var/lib/docker',
    'mount -t tmpfs -o size=1g,mode=0755 tmpfs "$UNIT_WORKSPACE"',
    'cp -a . "$UNIT_WORKSPACE/repo"',
    'chown -R "$RUNNER_UID:$RUNNER_GID" "$UNIT_WORKSPACE"',
    'cd "$UNIT_WORKSPACE/repo"',
    'setpriv --reuid="$RUNNER_UID" --regid="$RUNNER_GID" --init-groups',
)
REBOOT_BOUNDARY_COMMAND = (
    "python3 -m unittest catalog.tests.test_real_audiobookshelf_reboot_smoke -v"
)
PRIVILEGED_INSTALLER_COMMAND = (
    "sudo -n env -u PYTHONPATH PYTHONDONTWRITEBYTECODE=1 \"$RUNNER_TEMP/catalog-venv/bin/python\" -B "
    "catalog/tests/real_audiobookshelf_installer_smoke.py"
)


def job_blocks(text: str) -> dict[str, str]:
    match = re.search(r"(?m)^jobs:\s*$", text)
    if match is None:
        raise AssertionError("jobs mapping missing")
    body = text[match.end():]
    starts = list(re.finditer(r"(?m)^  ([a-z0-9-]+):\s*$", body))
    result: dict[str, str] = {}
    for index, start in enumerate(starts):
        end = starts[index + 1].start() if index + 1 < len(starts) else len(body)
        result[start.group(1)] = body[start.start():end]
    return result


class CatalogCIContracts(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.text = WORKFLOW.read_text(encoding="utf-8")
        cls.jobs = job_blocks(cls.text)

    def test_existing_job_set_is_preserved_and_catalog_is_unconditional(self) -> None:
        self.assertTrue(REQUIRED_JOBS.issubset(self.jobs), REQUIRED_JOBS - set(self.jobs))
        block = self.jobs["catalog"]
        self.assertIn("runs-on: ubuntu-24.04", block)
        self.assertNotIn("self-hosted", block)
        self.assertNotRegex(block, r"(?m)^\s+if:")
        self.assertNotIn("paths:", self.text)
        self.assertNotIn("secrets:", block)
        self.assertRegex(block, r"permissions:\s*\n\s+contents: read")

    def test_every_action_is_exact_sha_pinned(self) -> None:
        uses = re.findall(r"(?m)^\s*- uses:\s*([^\s#]+)", self.text)
        self.assertTrue(uses)
        for action in uses:
            with self.subTest(action=action):
                self.assertRegex(action, r"^[^@]+@[0-9a-f]{40}$")
        self.assertIn(f"actions/checkout@{CHECKOUT_SHA}", uses)

    def test_worker_safe_home_cannot_discover_a_user_only_compose_plugin(self) -> None:
        docker = Path("/usr/bin/docker")
        if not docker.is_file():
            self.skipTest("Docker CLI is required for the catalog qualification")
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            plugin = home / ".docker/cli-plugins/docker-compose"
            plugin.parent.mkdir(parents=True)
            plugin.write_text(
                "#!/bin/sh\n"
                "if [ \"${1-}\" = docker-cli-plugin-metadata ]; then\n"
                "  printf '%s\\n' '{\"SchemaVersion\":\"0.1.0\",\"Vendor\":\"test\",\"Version\":\"1\",\"ShortDescription\":\"test\"}'\n"
                "else\n"
                "  echo user-only-compose-plugin\n"
                "fi\n",
                encoding="utf-8",
            )
            plugin.chmod(0o755)
            ordinary = subprocess.run(
                (docker, "compose", "version"), env={"HOME": str(home), "PATH": "/usr/bin:/bin"},
                check=False, capture_output=True, text=True,
            )
            safe = subprocess.run(
                (docker, "compose", "version"), env={"HOME": "/nonexistent", "PATH": "/usr/bin:/bin"},
                check=False, capture_output=True, text=True,
            )
            self.assertIn("user-only-compose-plugin", ordinary.stdout)
            self.assertNotIn("user-only-compose-plugin", safe.stdout + safe.stderr)

    def test_catalog_reuses_pinned_compose_and_runs_complete_gates(self) -> None:
        block = self.jobs["catalog"]
        timeout = re.search(r"(?m)^    timeout-minutes: ([0-9]+)$", block)
        self.assertIsNotNone(timeout)
        assert timeout is not None
        self.assertGreaterEqual(int(timeout.group(1)), 90)
        self.assertIn("v=v2.40.3", block)
        self.assertIn(COMPOSE_SHA256, block)
        self.assertIn('download="$RUNNER_TEMP/docker-compose"', block)
        install = 'sudo install -m 0755 "$download" /usr/local/lib/docker/cli-plugins/docker-compose'
        self.assertIn(install, block)
        self.assertLess(block.index(COMPOSE_SHA256), block.index(install))
        self.assertLess(block.index(install), block.index("HOME=/nonexistent docker compose version"))
        self.assertNotIn('binary="$HOME/.docker/cli-plugins/docker-compose"', block)
        requirements = (ROOT / "platform/homarr/ci-requirements.txt").read_text(encoding="utf-8")
        self.assertIn("PyYAML==6.0.3", requirements)
        self.assertRegex(requirements, r"--hash=sha256:[0-9a-f]{64}")
        self.assertIn('python3 -m venv "$RUNNER_TEMP/catalog-venv"', block)
        self.assertIn("--require-hashes --only-binary=:all: --no-deps", block)
        self.assertIn('"$RUNNER_TEMP/catalog-venv/bin/python" -m pip install', block)
        self.assertIn('env -u PYTHONPATH "$RUNNER_TEMP/catalog-venv/bin/python" -I -c', block)
        self.assertNotIn("catalog-python", block)
        self.assertNotRegex(block, r"PYTHONPATH=")
        self.assertIn("sudo apt-get install -y --no-install-recommends ffmpeg", block)
        self.assertIn("ffmpeg -version", block)
        for command in re.findall(r"(?m)^\s*(.*python\"? -m pip install .*)$", block):
            self.assertIn("--require-hashes", command)
        required = (
            CATALOG_UNIT_COMMAND,
            PRIVILEGED_INSTALLER_COMMAND,
            'env -u PYTHONPATH "$RUNNER_TEMP/catalog-venv/bin/python" catalog/tests/real_publication_smoke.py',
            'env -u PYTHONPATH "$RUNNER_TEMP/catalog-venv/bin/python" -m unittest discover -s platform/arcane/tests -p \'test_*.py\' -v',
            'env -u PYTHONPATH "$RUNNER_TEMP/catalog-venv/bin/python" tools/architecture/check_boundaries.py',
            'env -u PYTHONPATH "$RUNNER_TEMP/catalog-venv/bin/python" tools/architecture/check_compose.py',
            "gitleaks_${v}_linux_x64.tar.gz",
            "gitleaks\" dir --redact --no-banner",
        )
        for command in required:
            with self.subTest(command=command):
                self.assertIn(command, block)
        self.assertRegex(block, r"WILDSTONE_CATALOG_EVIDENCE:\s*\$\{\{ runner\.temp \}\}/catalog-evidence")

    def test_every_catalog_test_module_runs_once_unprivileged_before_stateful_smokes(self) -> None:
        block = self.jobs["catalog"]
        modules = sorted(path.name for path in (ROOT / "catalog/tests").glob("test_*.py"))
        self.assertTrue(modules)
        self.assertEqual(block.count(CATALOG_UNIT_COMMAND), 1)
        for contract in CATALOG_UNIT_NAMESPACE:
            self.assertIn(contract, block)
        positions = [block.index(contract) for contract in CATALOG_UNIT_NAMESPACE]
        self.assertEqual(positions, sorted(positions))
        self.assertLess(positions[-1], block.index(CATALOG_UNIT_COMMAND))
        self.assertIn("sudo -n env", block[:block.index(CATALOG_UNIT_COMMAND)])
        self.assertIn("unshare --mount --propagation private --fork", block)
        self.assertNotRegex(block, r"sudo[^\n]*python3[^\n]*unittest[^\n]*catalog\.tests\.")
        unit = block.index(CATALOG_UNIT_COMMAND)
        for command in (
            PRIVILEGED_INSTALLER_COMMAND,
            'env -u PYTHONPATH "$RUNNER_TEMP/catalog-venv/bin/python" catalog/tests/real_audiobookshelf_smoke.py',
            'env -u PYTHONPATH "$RUNNER_TEMP/catalog-venv/bin/python" catalog/tests/real_publication_smoke.py',
        ):
            with self.subTest(command=command):
                self.assertGreater(block.index(command), unit)
        suite = unittest.defaultTestLoader.discover(
            str(ROOT / "catalog/tests"), pattern="test_*.py", top_level_dir=str(ROOT),
        )

        def cases(candidate):
            for item in candidate:
                if isinstance(item, unittest.TestSuite):
                    yield from cases(item)
                else:
                    yield item

        discovered = sorted({case.__class__.__module__.rsplit(".", 1)[-1] + ".py" for case in cases(suite)})
        self.assertEqual(modules, discovered)

    def test_dedicated_reboot_job_runs_vm_boundary_suite_after_installing_qemu(self) -> None:
        block = self.jobs["audiobookshelf-reboot"]
        self.assertIn("name: Audiobookshelf reboot qualification", block)
        self.assertIn("sudo DEBIAN_FRONTEND=noninteractive apt-get install", block)
        self.assertIn("qemu-img --version", block)
        self.assertIn("- name: VM boundary suite", block)
        self.assertIn(REBOOT_BOUNDARY_COMMAND, block)
        self.assertLess(block.index("qemu-img --version"), block.index(REBOOT_BOUNDARY_COMMAND))

    def test_catalog_runs_exhaustive_recovery_as_an_explicit_unskippable_step(self) -> None:
        block = self.jobs["catalog"]
        exact = (
            'env -u PYTHONPATH WILDSTONE_EXHAUSTIVE_RECOVERY_TESTS=1 '
            '"$RUNNER_TEMP/catalog-venv/bin/python" -m unittest catalog.tests.test_publication_recovery -v'
        )
        self.assertIn(exact, block)
        self.assertRegex(
            block,
            r"(?s)- name: Exhaustive publication recovery matrix\n"
            r"\s+timeout-minutes: 40\n"
            r"\s+run: " + re.escape(exact),
        )
        self.assertNotRegex(block, r"(?s)Exhaustive publication recovery matrix.{0,300}continue-on-error")

    def test_production_catalog_has_first_app_and_homarr_stays_platform_only(self) -> None:
        catalog = json.loads((ROOT / "catalog/bundled/catalog-v1.json").read_text(encoding="utf-8"))
        self.assertEqual(catalog["catalog_version"], "3")
        self.assertEqual(
            [project["catalog_project_id"] for project in catalog["projects"]],
            ["audiobookshelf"],
        )
        self.assertNotIn("catalog/", self.jobs["homarr"])


if __name__ == "__main__":
    unittest.main()
