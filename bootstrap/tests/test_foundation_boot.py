"""Boot gate qualification using only disposable files and fake cryptography."""
import configparser
import io
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
import unittest
from unittest import mock

from bootstrap import secret_custody as custody
from bootstrap.foundation import SECRET_PATHS
from bootstrap.tests.test_secret_custody import FakeRunner


class FoundationBootTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        self.layout = custody.Layout(root / 'srv/wildstone/config',
                                     root / 'var/lib/wildstone/custody/age.key',
                                     root / 'run/wildstone/secrets')
        self.runner = FakeRunner()
        custody.initialize_repository(self.layout, self.runner)
        self.document = {'schema_version': 1, 'files': [
            {'path': path, 'content': 'REPLACED-' + str(index)}
            for index, path in enumerate(sorted(SECRET_PATHS))]}
        self.seal()

    def seal(self):
        custody.seal_document(self.layout, self.runner, 'foundation',
                             json.dumps(self.document).encode())

    def test_incomplete_or_unexpected_foundation_document_never_publishes(self):
        from bootstrap import foundation_boot as boot
        for mutation in ('missing', 'extra', 'duplicate', 'bad-schema', 'bad-path'):
            with self.subTest(mutation=mutation):
                document = json.loads(json.dumps(self.document))
                if mutation == 'missing':
                    document['files'].pop()
                elif mutation == 'extra':
                    document['files'].append({'path': 'other/token', 'content': 'REPLACED'})
                elif mutation == 'duplicate':
                    document['files'].append(document['files'][0])
                elif mutation == 'bad-schema':
                    document['schema_version'] = 2
                else:
                    document['files'][0]['path'] = '../outside'
                path = self.layout.repo / 'secrets/foundation.sops.json'
                path.write_bytes(self.runner.encrypt(json.dumps(document).encode(), self.runner.recipient))
                with self.assertRaises((ValueError, RuntimeError)):
                    boot.reproject(self.layout, self.runner)
                self.assertFalse((self.layout.runtime / 'current').exists())
                self.assertFalse((self.layout.runtime / 'generations').exists())

    def test_unexpected_secret_document_is_not_a_foundation_boot_profile(self):
        from bootstrap import foundation_boot as boot
        other = self.layout.repo / 'secrets/other.sops.json'
        other.write_bytes((self.layout.repo / 'secrets/foundation.sops.json').read_bytes())
        with self.assertRaises(ValueError):
            boot.reproject(self.layout, self.runner)
        self.assertFalse(self.layout.runtime.exists())

    def test_same_boot_rerun_preserves_active_generation_and_all_bytes(self):
        from bootstrap import foundation_boot as boot
        boot.reproject(self.layout, self.runner)
        current = self.layout.runtime / 'current'
        target = os.readlink(current)
        snapshots = {p: (p.read_bytes(), p.stat().st_mtime_ns)
                     for p in current.rglob('*') if p.is_file()}
        boot.reproject(self.layout, self.runner)
        self.assertEqual(os.readlink(current), target)
        self.assertEqual(len(list((self.layout.runtime / 'generations').iterdir())), 1)
        for path, snapshot in snapshots.items():
            self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), snapshot)

    def test_projection_has_exact_modes_under_restrictive_callers_umask(self):
        from bootstrap import foundation_boot as boot
        previous = os.umask(0o777)
        try:
            boot.reproject(self.layout, self.runner)
            self.assertEqual(os.umask(0o777), 0o777)
        finally:
            os.umask(previous)
        current = self.layout.runtime / 'current'
        for path in [current.resolve(), *current.rglob('*')]:
            self.assertEqual(stat.S_IMODE(path.stat().st_mode),
                             0o700 if path.is_dir() else 0o600)
        boot.reproject(self.layout, self.runner)

    def test_entrypoint_is_fixed_path_and_redacts_failure_for_operator(self):
        from bootstrap import foundation_boot as boot
        self.assertEqual(boot.LAYOUT, custody.Layout(
            '/srv/wildstone/config', '/var/lib/wildstone/custody/age.key',
            '/run/wildstone/secrets'))
        output, errors = io.StringIO(), io.StringIO()
        with mock.patch.object(boot, 'LAYOUT', self.layout), \
             mock.patch.object(self.runner, 'decrypt', side_effect=RuntimeError('REPLACED-private')):
            status = boot.main(runner=self.runner, stdout=output, stderr=errors)
        self.assertEqual(status, 1)
        self.assertEqual(json.loads(output.getvalue()),
                         {'operation': 'foundation-boot', 'status': 'error', 'files': []})
        self.assertNotIn('REPLACED-private', output.getvalue() + errors.getvalue())
        self.assertIn('Docker', errors.getvalue())
        self.assertIn('SSH', errors.getvalue())
        self.assertFalse(self.layout.runtime.exists())
        output, errors = io.StringIO(), io.StringIO()
        with mock.patch.object(boot, 'LAYOUT', self.layout):
            self.assertEqual(boot.main(runner=self.runner, stdout=output, stderr=errors), 0)
        self.assertEqual(errors.getvalue(), '')
        self.assertEqual(set(json.loads(output.getvalue())['files']), SECRET_PATHS)
        self.assertNotIn('REPLACED-', output.getvalue())

    def test_unit_entry_file_imports_with_isolated_python_outside_checkout(self):
        entry = Path(__file__).resolve().parents[1] / 'foundation_boot.py'
        script = (
            'import runpy,sys; from pathlib import Path; '
            'ns=runpy.run_path(sys.argv[1],run_name="fixture"); '
            'from bootstrap.tests.test_secret_custody import FakeRunner; '
            'from bootstrap.secret_custody import Layout; '
            'ns["main"].__globals__["LAYOUT"]=Layout(*map(Path,sys.argv[2:])); '
            'sys.exit(ns["main"](runner=FakeRunner()))'
        )
        completed = subprocess.run(
            ['/usr/bin/python3', '-I', '-c', script, str(entry),
             str(self.layout.repo), str(self.layout.identity), str(self.layout.runtime)],
            cwd=self.temporary.name, env={'PATH': '/nonexistent', 'PYTHONPATH': '/nonexistent'},
            capture_output=True, text=True, timeout=20)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(set(json.loads(completed.stdout)['files']), SECRET_PATHS)
        self.assertEqual(completed.stderr, '')

    def test_private_custody_permission_conflicts_are_preserved_not_repaired(self):
        from bootstrap import foundation_boot as boot
        protected = [(self.layout.repo / 'secrets', 0o700),
                     (self.layout.repo / 'secrets/foundation.sops.json', 0o600)]
        for path, mode in protected:
            with self.subTest(path=path.name):
                path.chmod(0o755 if path.is_dir() else 0o644)
                try:
                    with self.assertRaises(ValueError):
                        boot.reproject(self.layout, self.runner)
                    self.assertFalse(self.layout.runtime.exists())
                    self.assertEqual(stat.S_IMODE(path.stat().st_mode),
                                     0o755 if path.is_dir() else 0o644)
                finally:
                    path.chmod(mode)

    def test_missing_identity_fails_without_generating_or_creating_runtime(self):
        from bootstrap import foundation_boot as boot
        self.layout.identity.unlink()
        with mock.patch.object(self.runner, 'generate_identity', side_effect=AssertionError), \
             mock.patch.object(self.runner, 'encrypt', side_effect=AssertionError):
            with self.assertRaises(OSError):
                boot.reproject(self.layout, self.runner)
        self.assertFalse(self.layout.identity.exists())
        self.assertFalse(self.layout.runtime.exists())

    def test_corrupt_ciphertext_and_wrong_policy_fail_before_publication(self):
        from bootstrap import foundation_boot as boot
        ciphertext = self.layout.repo / 'secrets/foundation.sops.json'
        original = ciphertext.read_bytes()
        for value in (b'{', b'{}', json.dumps({'sops': {'age': [
                {'recipient': self.runner.recipient}]}, 'ciphertext': '!'}).encode()):
            ciphertext.write_bytes(value)
            with self.assertRaises((ValueError, RuntimeError)):
                boot.reproject(self.layout, self.runner)
            self.assertFalse(self.layout.runtime.exists())
            self.assertEqual(ciphertext.read_bytes(), value)
        ciphertext.write_bytes(original)
        policy = self.layout.repo / '.sops.yaml'
        policy.write_text('REPLACED-invalid-policy')
        with self.assertRaises(ValueError):
            boot.reproject(self.layout, self.runner)
        self.assertFalse(self.layout.runtime.exists())
        self.assertEqual(policy.read_text(), 'REPLACED-invalid-policy')

    def test_projection_failure_cleans_unpublished_generation_and_preserves_custody(self):
        from bootstrap import foundation_boot as boot
        ciphertext = self.layout.repo / 'secrets/foundation.sops.json'
        original = (ciphertext.read_bytes(), self.layout.identity.read_bytes())
        replace = os.replace
        def fail_publication(source, destination, **kwargs):
            if destination == 'current':
                raise OSError('REPLACED-private-diagnostic')
            return replace(source, destination, **kwargs)
        previous = os.umask(0o027)
        try:
            with mock.patch.object(custody.os, 'replace', side_effect=fail_publication):
                with self.assertRaises(OSError):
                    boot.reproject(self.layout, self.runner)
            self.assertEqual(os.umask(0o027), 0o027)
        finally:
            os.umask(previous)
        self.assertFalse(os.path.lexists(self.layout.runtime / 'current'))
        self.assertEqual(list((self.layout.runtime / 'generations').iterdir()), [])
        self.assertEqual((ciphertext.read_bytes(), self.layout.identity.read_bytes()), original)
        boot.reproject(self.layout, self.runner)

    def test_conflicting_active_secret_is_preserved_and_never_replaced(self):
        from bootstrap import foundation_boot as boot
        boot.reproject(self.layout, self.runner)
        current = self.layout.runtime / 'current'
        target = os.readlink(current)
        path = current / sorted(SECRET_PATHS)[0]
        path.write_text('REPLACED-conflict')
        with self.assertRaises(ValueError):
            boot.reproject(self.layout, self.runner)
        self.assertEqual(path.read_text(), 'REPLACED-conflict')
        self.assertEqual(os.readlink(current), target)
        self.assertEqual(len(list((self.layout.runtime / 'generations').iterdir())), 1)

    def test_runtime_symlink_escape_is_refused_without_writing_target(self):
        from bootstrap import foundation_boot as boot
        outside = Path(self.temporary.name) / 'outside'
        outside.mkdir()
        self.layout.runtime.parent.mkdir(parents=True)
        self.layout.runtime.symlink_to(outside, target_is_directory=True)
        with self.assertRaises(ValueError):
            boot.reproject(self.layout, self.runner)
        self.assertEqual(list(outside.iterdir()), [])

    def test_cold_boot_reprojects_exact_complete_generation_without_rekey(self):
        from bootstrap import foundation_boot as boot
        persistent = {p: (p.read_bytes(), p.stat().st_mtime_ns)
                      for p in (self.layout.identity,
                                self.layout.repo / 'secrets/foundation.sops.json',
                                self.layout.repo / '.sops.yaml')}
        with mock.patch.object(self.runner, 'generate_identity', side_effect=AssertionError), \
             mock.patch.object(self.runner, 'encrypt', side_effect=AssertionError):
            report = boot.reproject(self.layout, self.runner)
        self.assertEqual(report.status, 'ok')
        current = self.layout.runtime / 'current'
        self.assertRegex(os.readlink(current), r'^generations/[0-9a-f]{24}$')
        actual = {p.relative_to(current).as_posix(): p.read_text()
                  for p in current.rglob('*') if p.is_file()}
        self.assertEqual(actual, {item['path']: item['content'] for item in self.document['files']})
        self.assertEqual(len(actual), 14)
        for path in [self.layout.runtime, self.layout.runtime / 'generations',
                     current.resolve(), *current.rglob('*')]:
            metadata = path.stat()
            self.assertEqual(stat.S_IMODE(metadata.st_mode), 0o700 if path.is_dir() else 0o600)
            self.assertEqual(metadata.st_uid, os.geteuid())
        for path, snapshot in persistent.items():
            self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), snapshot)
        self.assertEqual(self.runner.generate_count, 1)


class BootUnitTests(unittest.TestCase):
    def test_fixed_unit_installs_a_required_ordered_gate_and_mount_dependencies_offline(self):
        source = Path(__file__).resolve().parents[1]
        template = (source / 'systemd/wildstone-foundation-secrets.service.in').read_text()
        unit = configparser.ConfigParser(interpolation=None)
        unit.read_string(template)
        self.assertEqual(unit['Install']['RequiredBy'].split(), ['docker.service'])
        self.assertEqual(unit['Unit']['Before'].split(), ['docker.service'])
        self.assertEqual(set(unit['Unit']['RequiresMountsFor'].split()),
                         {'/srv/wildstone/config', '/var/lib/wildstone/custody', '@RELEASE_ROOT@',
                          '/run/wildstone/secrets'})
        self.assertEqual(unit['Service']['Type'], 'oneshot')
        self.assertEqual(unit['Service']['RemainAfterExit'], 'yes')
        self.assertEqual(unit['Service']['User'], 'root')
        self.assertEqual(unit['Service']['UMask'], '0077')
        self.assertNotIn('ConditionPathExists', template)
        self.assertNotIn('ExecStartPre', template)
        self.assertNotIn('docker.socket', template)
        self.assertEqual(unit['Service']['ExecStart'],
                         '/usr/bin/python3 -I -B @RELEASE_ROOT@/bootstrap/foundation_boot.py')
        if not shutil.which('systemctl') or not shutil.which('systemd-analyze'):
            self.skipTest('offline systemd tools unavailable; static contract checked only')
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            units = root / 'etc/systemd/system'
            units.mkdir(parents=True)
            name = 'wildstone-foundation-secrets.service'
            (units / name).write_text(template.replace('@RELEASE_ROOT@', '/opt/wildstone/release'))
            (units / 'docker.service').write_text(
                '[Unit]\nDescription=Fixture Docker (never executed)\n'
                '[Service]\nExecStart=/usr/bin/python3\n')
            for target in ('sysinit.target', 'basic.target', 'shutdown.target', 'local-fs.target'):
                (units / target).write_text('[Unit]\nDescription=Fixture target\nDefaultDependencies=no\n')
            executable = root / 'usr/bin/python3'
            executable.parent.mkdir(parents=True)
            executable.write_text('#!/bin/false\n')
            executable.chmod(0o755)
            enabled = subprocess.run(
                ['systemctl', '--root=' + str(root), '--no-reload', 'enable', name],
                capture_output=True, text=True, timeout=20)
            self.assertEqual(enabled.returncode, 0, enabled.stderr)
            required = units / 'docker.service.requires' / name
            self.assertTrue(required.is_symlink())
            self.assertEqual(os.readlink(required), '/etc/systemd/system/' + name)
            self.assertFalse((units / 'multi-user.target.wants' / name).exists())
            verified = subprocess.run(
                ['systemd-analyze', '--root=' + str(root), '--man=no', 'verify',
                 'docker.service', name], capture_output=True, text=True, timeout=20)
            self.assertEqual(verified.returncode, 0, verified.stderr)
            # RequiresMountsFor must really pull in a nested configuration mount:
            # introducing the inverse edge must make systemd reject the cycle.
            mount = units / 'srv-wildstone-config.mount'
            mount.write_text('[Unit]\nAfter=' + name + '\n'
                             '[Mount]\nWhat=fixture\nWhere=/srv/wildstone/config\nType=tmpfs\n')
            cyclic = subprocess.run(
                ['systemd-analyze', '--root=' + str(root), '--man=no', 'verify',
                 'docker.service'], capture_output=True, text=True, timeout=20)
            self.assertNotEqual(cyclic.returncode, 0)
            self.assertIn('cycle', cyclic.stderr.lower())
            mount.unlink()
            # The enabled dependency must be mandatory, not an ignorable Wants.
            (units / name).unlink()
            missing = subprocess.run(
                ['systemd-analyze', '--root=' + str(root), '--man=no', 'verify',
                 'docker.service'], capture_output=True, text=True, timeout=20)
            self.assertNotEqual(missing.returncode, 0)
            self.assertIn(name, missing.stderr)


if __name__ == '__main__':
    unittest.main()
