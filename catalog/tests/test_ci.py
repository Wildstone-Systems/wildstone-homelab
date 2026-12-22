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
    'env -u PYTHONPATH HOME="$UNIT_WORKSPACE/home" TMPDIR="$UNIT_WORKSPACE/tmp" '
    'PATH="$UNIT_WORKSPACE/venv/bin:$PATH" PYTHONDONTWRITEBYTECODE=1 '
    '"$UNIT_WORKSPACE/venv/bin/python" -B -m tools.architecture.run_catalog_units'
)
CATALOG_UNIT_NAMESPACE = (
    'mount --bind "$UNIT_DOCKER_ROOT" /var/lib/docker',
    'mount -t tmpfs -o size=1g,mode=0700 tmpfs "$UNIT_WORKSPACE"',
    'cp -a . "$UNIT_WORKSPACE/repo"',
    'cp -a "$RUNNER_TEMP/catalog-venv" "$UNIT_WORKSPACE/venv"',
    'chown -hR "$UNIT_UID:$UNIT_GID" "$UNIT_WORKSPACE"',
    'cd "$UNIT_WORKSPACE/repo"',
    'setpriv --reuid="$UNIT_UID" --regid="$UNIT_GID" --clear-groups',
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
        self.assertNotRegex(block, r"(?m)^    if:")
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

    def test_catalog_checks_the_direct_compose_selected_by_install_fixtures(self) -> None:
        block = self.jobs["catalog"]
        fallback = '/usr/libexec/docker/cli-plugins/docker-compose'
        install = f'sudo install -m 0755 "$download" {fallback}'
        selection = 'direct_compose="$(command -v docker-compose || true)"'
        self.assertIn(install, block)
        self.assertIn(selection, block)
        self.assertIn(f'direct_compose={fallback}', block)
        self.assertIn('cmp "$download" "$direct_compose"', block)
        self.assertIn('test "$("$direct_compose" version --short)" = "${v#v}"', block)
        self.assertIn('test "$(HOME=/nonexistent docker compose version --short)" = "${v#v}"', block)
        self.assertLess(block.index(COMPOSE_SHA256), block.index(install))
        self.assertLess(block.index(install), block.index(selection))

    def test_catalog_installs_the_hash_locked_jsonschema_closure(self) -> None:
        block = self.jobs["catalog"]
        self.assertIn('-r catalog/ci-requirements.txt', block)
        requirements = (ROOT / 'catalog/ci-requirements.txt').read_text(encoding='utf-8')
        self.assertIn('-r ../platform/homarr/ci-requirements.txt', requirements)
        stanzas = re.split(r'(?m)^(?=[a-z])', requirements)
        locked = {part.split('==', 1)[0]: part for part in stanzas if '==' in part}
        expected = {'jsonschema', 'attrs', 'jsonschema-specifications',
                    'referencing', 'rpds-py', 'typing-extensions'}
        self.assertEqual(expected, set(locked))
        for dependency, stanza in locked.items():
            with self.subTest(dependency=dependency):
                lines = stanza.strip().splitlines()
                self.assertTrue(lines[0].endswith(' ' + chr(92)))
                self.assertRegex(lines[0][:-2], rf'^{dependency}==[0-9.]+$')
                self.assertEqual(4 if dependency == 'rpds-py' else 1, len(lines) - 1)
                for line in lines[1:]:
                    self.assertRegex(line.removesuffix(' ' + chr(92)),
                                     r'^    --hash=sha256:[0-9a-f]{64}$')
        self.assertIn('import jsonschema', block)
        self.assertIn('pip check', block)

    def test_real_browser_gate_uses_emitted_lock_and_follows_full_unit_suite(self) -> None:
        block = self.jobs['catalog']
        steps = re.split(r'(?m)^      - ', block)[1:]
        unit = next(i for i, step in enumerate(steps) if CATALOG_UNIT_COMMAND in step)
        real = steps[unit + 1]
        self.assertTrue(real.startswith('name: Real browser to Audiobookshelf installation qualification\n'))
        self.assertIn('timeout-minutes: 20', real)
        self.assertIn('sudo -n --preserve-env=GITHUB_ACTIONS,RUNNER_ENVIRONMENT,RUNNER_OS,ImageOS,RUNNER_TEMP', real)
        for arg in (
            '--allow-hosted-runtime', '--compose /usr/libexec/docker/cli-plugins/docker-compose',
            '--python "$RUNNER_TEMP/catalog-venv/bin/python"', '--browser-user "$(id -un)"',
            '--browser-cache "$RUNNER_TEMP/catalog-browser-cache"',
            'catalog/tests/real_web_install_qualification.py',
            'tee "$RUNNER_TEMP/catalog-web-evidence/report.json"',
            'set -euo pipefail',
        ):
            self.assertIn(arg, real)
        self.assertNotIn('env -i', real)
        self.assertNotIn('GITHUB_ACTIONS=true', real)
        self.assertNotIn('continue-on-error', real)
        prepare = next(step for step in steps if '--print-browser-requirements' in step)
        self.assertIn('--require-hashes --only-binary=:all: --no-deps', prepare)
        self.assertIn('-r "$RUNNER_TEMP/catalog-browser-requirements.txt"', prepare)
        self.assertIn('PLAYWRIGHT_BROWSERS_PATH="$RUNNER_TEMP/catalog-browser-cache"', prepare)
        self.assertIn('-m playwright install --with-deps chromium', prepare)
        self.assertIn('chmod -R a+rX "$RUNNER_TEMP/catalog-browser-cache"', prepare)
        self.assertIn('-I -m pip check', prepare)
        self.assertLess(steps.index(prepare), unit)
        self.assertIn(PRIVILEGED_INSTALLER_COMMAND, steps[unit + 2])
        self.assertIn('timeout-minutes: 90', block)

    def test_browser_failure_evidence_is_scanned_before_exact_report_upload(self) -> None:
        block = self.jobs['catalog']
        scan = block.split('- name: Scan generated catalog evidence\n', 1)[1].split('      - ', 1)[0]
        self.assertIn('id: catalog_evidence_scan', scan)
        self.assertIn('if: ${{ always() }}', scan)
        self.assertIn('"$RUNNER_TEMP/catalog-web-evidence"', scan)
        upload = block.split('- name: Retain sanitized browser qualification report\n', 1)[1]
        self.assertIn("if: ${{ always() && steps.catalog_evidence_scan.outcome == 'success' }}", upload)
        self.assertIn('actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9', upload)
        self.assertIn('path: ${{ runner.temp }}/catalog-web-evidence/report.json', upload)
        self.assertIn('retention-days: 7', upload)
        self.assertIn('if-no-files-found: warn', upload)
        self.assertNotIn('**', upload)
        self.assertNotIn('backend.json', upload)
        # Qualification steps remain unconditional; only diagnostics may use always.
        before_scan = block.split('- name: Scan generated catalog evidence\n', 1)[0]
        self.assertNotRegex(before_scan, r'(?m)^\s+if:')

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

    def test_required_ssh_fixture_matches_reviewed_manual_step_before_long_units(self) -> None:
        name = 'name: Prepare disposable SSH privilege-separation directory\n'
        prepared = {}
        for job in ('catalog', 'catalog-development-experiment'):
            block = self.jobs[job]
            self.assertIn('runs-on: ubuntu-24.04\n', block)
            steps = re.split(r'(?m)^      - ', block)[1:]
            matches = [step for step in steps if step.startswith(name)]
            self.assertEqual(len(matches), 1, f'{job}: missing or duplicate SSH fixture preparation')
            prepared[job] = matches[0].split('\n      #', 1)[0].rstrip()
            self.assertNotRegex(prepared[job], r'(?m)^        (if|continue-on-error):')
            if job == 'catalog':
                unit = next(i for i, step in enumerate(steps) if CATALOG_UNIT_COMMAND in step)
                self.assertLess(steps.index(matches[0]), unit)
                self.assertRegex(block, r'(?m)^    timeout-minutes: 90$')
        self.assertEqual(prepared['catalog'], prepared['catalog-development-experiment'])

    def test_worker_prelude_fails_fast_in_the_same_private_unit_closure(self) -> None:
        step = self.jobs['catalog'].split(
            '- name: Isolated unprivileged full catalog unit suite\n', 1)[1].split(
                '      - name:', 1)[0]
        _, unprivileged = step.split("            ' sh '", 1)
        prelude = CATALOG_UNIT_COMMAND.replace(
            '-m tools.architecture.run_catalog_units',
            '-m unittest catalog.tests.test_real_publication_smoke.RealPublicationSmokeTests.'
            'test_supervised_worker_exec_isolates_parent_monkeypatch_state -v',
        )
        self.assertEqual(unprivileged.count(prelude), 1)
        self.assertEqual(unprivileged.count(CATALOG_UNIT_COMMAND), 1)
        self.assertLess(unprivileged.index('test "$(id -G)" = 1000'), unprivileged.index(prelude))
        self.assertIn('\n              ' + prelude + '\n              exec ' + CATALOG_UNIT_COMMAND,
                      unprivileged)
        self.assertNotIn('||', unprivileged)
        self.assertNotIn('continue-on-error', step)
        self.assertEqual(step.count('setpriv --reuid='), 1)
        self.assertIn('--clear-groups sh -ceu "$1"', step)

    def test_catalog_unit_root_is_unique_private_and_outside_runner_ancestors(self) -> None:
        step = self.jobs['catalog'].split(
            '- name: Isolated unprivileged full catalog unit suite\n', 1)[1].split(
                '      - name:', 1)[0]
        self.assertNotIn('unit_workspace="$RUNNER_TEMP/', step)
        allocation = 'unit_workspace="$(mktemp -d /var/tmp/catalog-unit-workspace.XXXXXXXX)"'
        mount = 'mount -t tmpfs -o size=1g,mode=0700 tmpfs "$UNIT_WORKSPACE"'
        self.assertIn(allocation, step)
        self.assertIn(mount, step)
        self.assertNotIn('install -d -m 0755 "$unit_workspace"', step)
        self.assertNotIn('chmod', step)
        self.assertLess(step.index(allocation), step.index('sudo -n env'))
        self.assertLess(step.index(mount), step.index('cp -a .'))
        _, unprivileged = step.split("            ' sh '", 1)
        self.assertNotIn('RUNNER_TEMP', unprivileged)
        self.assertNotIn('UNIT_DOCKER_ROOT', unprivileged)

    def test_catalog_units_copy_verified_venv_before_drop_without_following_symlinks(self) -> None:
        step = self.jobs['catalog'].split(
            '- name: Isolated unprivileged full catalog unit suite\n', 1)[1].split(
                '      - name:', 1)[0]
        setup, unprivileged = step.split("            ' sh '", 1)
        self.assertNotIn('$RUNNER_TEMP/catalog-venv', unprivileged)
        copy = 'cp -a "$RUNNER_TEMP/catalog-venv" "$UNIT_WORKSPACE/venv"'
        owner = 'chown -hR "$UNIT_UID:$UNIT_GID" "$UNIT_WORKSPACE"'
        self.assertIn(copy, setup)
        self.assertIn(owner, setup)
        self.assertLess(setup.index(copy), setup.index(owner))
        self.assertLess(setup.index(owner), setup.index('exec setpriv '))
        self.assertIn('PATH="$UNIT_WORKSPACE/venv/bin:$PATH"', unprivileged)
        self.assertIn('"$UNIT_WORKSPACE/venv/bin/python" -B -m tools.architecture.run_catalog_units', unprivileged)
        self.assertNotIn('chown -R ', setup)
        self.assertNotIn('chmod', step)

    def test_catalog_units_use_reviewed_abs_identity_without_accounts_or_host_home(self) -> None:
        block = self.jobs['catalog']
        step = block.split('- name: Isolated unprivileged full catalog unit suite\n', 1)[1].split(
            '      - name:', 1)[0]
        for required in (
            'UNIT_UID=1000 UNIT_GID=1000',
            'mkdir -m 0700 "$UNIT_WORKSPACE/home" "$UNIT_WORKSPACE/tmp"',
            'chown -hR "$UNIT_UID:$UNIT_GID" "$UNIT_WORKSPACE"',
            'setpriv --reuid="$UNIT_UID" --regid="$UNIT_GID" --clear-groups',
            'actual_uid="$(id -u)"', 'actual_gid="$(id -g)"',
            'printf "Catalog unit identity: uid=%s gid=%s groups=%s\\n"',
            'test "$actual_uid" = 1000', 'test "$actual_gid" = 1000',
            'test "$(id -G)" = 1000',
            'HOME="$UNIT_WORKSPACE/home"',
        ):
            with self.subTest(required=required):
                self.assertIn(required, step)
        for forbidden in ('RUNNER_UID', 'RUNNER_GID', 'RUNNER_HOME', '--init-groups',
                          'useradd', 'usermod', 'groupadd', '/home/', 'sudo -n env -u PYTHONPATH'):
            self.assertNotIn(forbidden, step)
        self.assertLess(step.index('setpriv '), step.index('actual_uid='))
        self.assertLess(step.index('test "$(id -G)" = 1000'), step.index(CATALOG_UNIT_COMMAND))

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
        suite = unittest.TestLoader().discover(
            str(ROOT / "catalog/tests"), pattern="test_*.py",
        )

        def cases(candidate):
            for item in candidate:
                if isinstance(item, unittest.TestSuite):
                    yield from cases(item)
                else:
                    yield item

        discovered = sorted({case.__class__.__module__.rsplit(".", 1)[-1] + ".py" for case in cases(suite)})
        self.assertEqual(modules, discovered)

    def test_three_private_closures_are_admitted_and_prepared_before_drop(self) -> None:
        block = self.jobs['catalog']
        step = block.split('- name: Isolated unprivileged full catalog unit suite\n', 1)[1].split('      - name:', 1)[0]
        def check(candidate):
            preflight = ('--preflight . "$RUNNER_TEMP/catalog-venv" "$UNIT_WORKSPACE"')
            first = 'cp -a . "$UNIT_WORKSPACE/repo"'
            loop = 'for partition in 1 2; do'
            owner = 'chown -hR "$UNIT_UID:$UNIT_GID" "$UNIT_WORKSPACE"'
            drop = 'exec setpriv '
            positions = [candidate.index(token) for token in (preflight, first, loop, owner, drop)]
            self.assertEqual(positions, sorted(positions))
            for token in (
                'mount -t tmpfs -o size=1g,mode=0700 tmpfs "$UNIT_WORKSPACE"',
                'worker="$UNIT_WORKSPACE/partition-$partition"',
                'cp -a "$UNIT_WORKSPACE/repo" "$worker/repo"',
                'cp -a "$UNIT_WORKSPACE/venv" "$worker/venv"',
                'mkdir -m 0700 "$worker/home" "$worker/tmp" "$worker/scratch"',
                'mkdir -m 0700 "$UNIT_WORKSPACE/scratch"',
                '--clear-groups',
            ):
                self.assertIn(token, candidate)
            self.assertEqual(candidate.count('cp -a .'), 1)
            self.assertEqual(candidate.count('cp -a "$RUNNER_TEMP/catalog-venv"'), 1)
            self.assertNotIn('cp -al', candidate)
            self.assertNotIn('continue-on-error', candidate)
            self.assertNotIn('||', candidate)
            self.assertNotIn('&', candidate)
        check(step)
        for old, new in (
            ('--preflight', '--not-preflight'),
            ('for partition in 1 2; do', 'for partition in 1; do'),
            ('size=1g', 'size=3g'),
            ('--clear-groups', '--init-groups'),
            ('cp -a "$UNIT_WORKSPACE/venv"', 'cp -al "$UNIT_WORKSPACE/venv"'),
        ):
            with self.subTest(old=old), self.assertRaises((AssertionError, ValueError)):
                check(step.replace(old, new))

    def test_partitioning_does_not_change_required_jobs_or_downstream_order(self) -> None:
        self.assertEqual(set(self.jobs), REQUIRED_JOBS | {'catalog-development-experiment', 'hostname-native-development'})
        block = self.jobs['catalog']
        self.assertRegex(block, r'(?m)^    timeout-minutes: 90$')
        names = [
            'Isolated unprivileged full catalog unit suite',
            'Real browser to Audiobookshelf installation qualification',
            'Isolated real Audiobookshelf installer qualification',
            'Isolated real Audiobookshelf runtime qualification',
            'Exhaustive publication recovery matrix',
            'Isolated real publication lifecycle', 'Full Arcane suite',
            'Architecture checks', 'Scan generated catalog evidence',
        ]
        positions = [block.index('- name: ' + name + '\n') for name in names]
        self.assertEqual(positions, sorted(positions))
        self.assertNotIn('strategy:', block)
        self.assertNotIn('continue-on-error:', block)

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


class DevelopmentExperimentCIContracts(unittest.TestCase):
    """Static-only contracts; these tests never invoke a runtime or import its tests."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.text = WORKFLOW.read_text(encoding="utf-8")
        cls.jobs = job_blocks(cls.text)

    def test_focused_safety_is_followed_immediately_by_existing_real_harness(self) -> None:
        block = self.jobs['catalog-development-experiment']
        steps = re.split(r'(?m)^      - ', block)[1:]
        catalog_steps = re.split(r'(?m)^      - ', self.jobs['catalog'])[1:]
        for name in ('Install pinned Docker Compose', 'Install hash-locked catalog test dependencies',
                     'Install emitted hash-locked browser dependencies and Chromium',
                     'Install Audiobookshelf fixture generator'):
            expected = next(step for step in catalog_steps if step.startswith('name: ' + name + '\n'))
            self.assertIn(expected.split('\n      #', 1)[0].rstrip(),
                          [step.split('\n      #', 1)[0].rstrip() for step in steps])
        focused = next((i for i, step in enumerate(steps) if
                        '-m unittest catalog.tests.test_real_web_install_qualification -v' in step), None)
        self.assertIsNotNone(focused, 'inspected fake-only harness safety suite missing')
        safety = steps[focused]
        self.assertIn("compile(path.read_bytes(), str(path), 'exec')", safety)
        self.assertIn("('bootstrap', 'platform', 'catalog', 'recovery')", safety)
        self.assertIn('set -euo pipefail', safety)
        self.assertIn('tee "$RUNNER_TEMP/catalog-web-evidence/safety-tests.log"', safety)
        real = steps[focused + 1]
        expected_real = next(step for step in catalog_steps if '--allow-hosted-runtime' in step)
        expected_run = expected_real.split('        run: |\n')[1].rstrip()
        expected_run = expected_run.replace('          set -euo pipefail\n',
            '          set -euo pipefail\n'
            '          recreation_args=()\n'
            '          if [ "$VERIFY_OWNED_RECREATION" = true ]; then\n'
            '            recreation_args+=(--verify-owned-recreation)\n'
            '          fi\n', 1)
        expected_run = expected_run.replace('--browser-cache "$RUNNER_TEMP/catalog-browser-cache"',
            '--browser-cache "$RUNNER_TEMP/catalog-browser-cache" "${recreation_args[@]}"')
        self.assertEqual(expected_run, real.split('        run: |\n')[1].rstrip())
        self.assertIn('timeout-minutes: 20', real)
        self.assertNotIn('discover -s catalog/tests', block)
        before_scan = block.split('      - name: Scan development experiment evidence\n', 1)[0]
        self.assertNotRegex(before_scan, r'(?m)^        if:')
        for forbidden in ('openssh-server', 'systemctl', 'usermod', 'passwd', 'mkdir -p /run/sshd',
                          'GITHUB_ACTIONS=true', 'env -i', 'WILDSTONE_EXHAUSTIVE_RECOVERY_TESTS'):
            self.assertNotIn(forbidden, block)

    def test_owned_recreation_is_a_separate_default_false_manual_input_only(self) -> None:
        self.assertRegex(self.text, r"      verify_owned_recreation:\n"
                         r"        description: [^\n]+\n        type: boolean\n        default: false")
        block = self.jobs['catalog-development-experiment']
        steps = re.split(r'(?m)^      - ', block)[1:]
        real = next(step for step in steps if step.startswith('name: Development browser SSH Audiobookshelf experiment\n'))
        self.assertIn('VERIFY_OWNED_RECREATION: ${{ inputs.verify_owned_recreation }}', real)
        self.assertIn('recreation_args=()', real)
        self.assertIn('if [ "$VERIFY_OWNED_RECREATION" = true ]; then', real)
        self.assertIn('recreation_args+=(--verify-owned-recreation)', real)
        self.assertIn('"${recreation_args[@]}"', real)
        self.assertNotIn('eval ', real)
        for name in REQUIRED_JOBS:
            self.assertNotIn('verify_owned_recreation', self.jobs[name])
            self.assertNotIn('--verify-owned-recreation', self.jobs[name])
            self.assertNotRegex(self.jobs[name], r'(?m)^    (if|needs):')
        self.assertIn('timeout-minutes: 20', real)
        self.assertIn('timeout-minutes: 35', block)

    def test_privsep_fixture_creates_only_absent_directory_and_validates_without_repair(self) -> None:
        block = self.jobs['catalog-development-experiment']
        steps = re.split(r'(?m)^      - ', block)[1:]
        prepare = next((step for step in steps if step.startswith(
            'name: Prepare disposable SSH privilege-separation directory\n')), '')
        self.assertIn('set -euo pipefail', prepare)
        expected = (
            'if [ ! -e /run/sshd ] && [ ! -L /run/sshd ]; then\n'
            '            sudo -n mkdir -m 0755 -- /run/sshd\n'
            '          fi\n'
            '          test ! -L /run/sshd\n'
            '          test -d /run/sshd\n'
            '          test "$(stat -c %u -- /run/sshd)" = 0\n'
            '          mode="$(stat -c %a -- /run/sshd)"\n'
            '          (( (8#$mode & 0022) == 0 ))'
        )
        self.assertEqual(
            prepare.split('        run: |\n', 1)[1].rstrip(),
            '          set -euo pipefail\n          ' + expected,
        )
        self.assertEqual(1, prepare.count('sudo -n mkdir'))
        for forbidden in ('chmod', 'chown', 'install -d', 'mkdir -p', 'rm ', 'systemctl',
                          'service ', 'apt-get', 'passwd', 'usermod', 'sshd -'):
            self.assertNotIn(forbidden, prepare)
        safety = next(i for i, step in enumerate(steps) if step.startswith(
            'name: Source compile and focused harness safety tests\n'))
        self.assertEqual(steps.index(prepare) + 1, safety)
        for name in REQUIRED_JOBS - {'catalog'}:
            self.assertNotIn('Prepare disposable SSH privilege-separation directory', self.jobs[name])

    def test_failed_experiment_retains_only_scan_gated_closed_evidence(self) -> None:
        block = self.jobs['catalog-development-experiment']
        steps = re.split(r'(?m)^      - ', block)[1:]
        scan = next((step for step in steps if step.startswith('name: Scan development experiment evidence\n')), '')
        self.assertIn('id: development_evidence_scan', scan)
        self.assertIn('if: ${{ always() }}', scan)
        self.assertIn('set -euo pipefail', scan)
        self.assertIn('v=8.28.0', scan)
        self.assertIn('a65b5253807a68ac0cafa4414031fd740aeb55f54fb7e55f386acb52e6a840eb', scan)
        self.assertIn('gitleaks" dir --redact --no-banner "$RUNNER_TEMP/catalog-web-evidence"', scan)
        upload = steps[-1]
        self.assertIn("if: ${{ always() && steps.development_evidence_scan.outcome == 'success' }}", upload)
        self.assertIn('actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9', upload)
        self.assertIn('name: catalog-development-experiment-${{ github.run_id }}-${{ github.run_attempt }}', upload)
        self.assertIn('path: |\n            ${{ runner.temp }}/catalog-web-evidence/report.json\n'
                      '            ${{ runner.temp }}/catalog-web-evidence/safety-tests.log', upload)
        self.assertIn('retention-days: 7', upload)
        self.assertIn('if-no-files-found: warn', upload)
        self.assertNotIn('**', upload)
        self.assertNotIn('backend.json', upload)
        self.assertLess(steps.index(scan), len(steps) - 1)

    def test_manual_experiment_is_opt_in_and_independent_of_required_jobs(self) -> None:
        self.assertRegex(self.text, r"workflow_dispatch:\n    inputs:\n      development_experiment:\n"
                         r"        description: [^\n]+\n        type: boolean\n        default: false")
        self.assertIn('pull_request:\n', self.text)
        block = self.jobs.get('catalog-development-experiment', '')
        self.assertIn('name: Development experiment - browser SSH Audiobookshelf', block)
        self.assertIn("if: ${{ github.event_name == 'workflow_dispatch' && inputs.development_experiment }}", block)
        self.assertIn('runs-on: ubuntu-24.04', block)
        self.assertNotRegex(block, r'(?m)^    needs:')
        self.assertNotIn('continue-on-error', block)
        self.assertNotIn('secrets.', block)
        self.assertNotIn('self-hosted', block)
        for job in REQUIRED_JOBS:
            with self.subTest(job=job):
                self.assertNotRegex(self.jobs[job], r'(?m)^    (if|needs):')
        self.assertIn('timeout-minutes: 90', self.jobs['catalog'])

    def test_hostname_native_experiment_labels_replace_active_ip_native_labels(self) -> None:
        reusable = (ROOT / '.github/workflows/ip-service-access.yml').read_text(encoding='utf-8')
        self.assertIn('hostname-native-development', reusable)
        self.assertIn('hostname-native-experiment', reusable)
        self.assertIn('HOSTNAME_NATIVE_SCRATCH', reusable)
        self.assertNotIn('ip-native-development', self.text + reusable)
        self.assertNotIn('ip-native-experiment', self.text + reusable)
        self.assertNotIn('IP_NATIVE_', reusable)


if __name__ == "__main__":
    unittest.main()
