"""Offline boot installation: disposable filesystem and no live manager calls."""
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest
from unittest import mock

from bootstrap import build_release


class BootInstallTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.source = self.base / 'bundle'
        self.source.mkdir()
        repo = Path(__file__).resolve().parents[2]
        for name in build_release.PAYLOAD:
            target = self.source / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes((repo / name).read_bytes())
        self.manifest()
        self.root = self.base / 'root'
        self.root.mkdir(mode=0o755)

    def manifest(self):
        files = {p.relative_to(self.source).as_posix(): {'size': p.stat().st_size,
                 'sha256': hashlib.sha256(p.read_bytes()).hexdigest()}
                 for p in self.source.rglob('*') if p.is_file() and p.name not in ('MANIFEST.json', 'SHA256SUMS')}
        (self.source / 'MANIFEST.json').write_text(json.dumps({
            'schema_version': 1, 'version': '0.1.0-dev.1', 'files': files}))
        members = sorted([*files, 'MANIFEST.json'])
        (self.source / 'SHA256SUMS').write_text(''.join(
            hashlib.sha256((self.source / name).read_bytes()).hexdigest() + '  ' + name + '\n'
            for name in members))

    def helper(self):
        from bootstrap import boot_install
        self.enterContext(mock.patch.object(boot_install, 'ROOT_UID', os.getuid()))
        self.enterContext(mock.patch.object(boot_install, 'ROOT_GID', os.getgid()))
        return boot_install

    def offline_host(self):
        units = self.root / 'etc/systemd/system'
        units.mkdir(parents=True)
        (units / 'docker.service').write_text(
            '[Unit]\nDescription=Offline Docker fixture\n[Service]\nExecStart=/usr/bin/python3\n')
        for target in ('sysinit.target', 'basic.target', 'shutdown.target', 'local-fs.target'):
            (units / target).write_text('[Unit]\nDescription=Fixture\nDefaultDependencies=no\n')
        executable = self.root / 'usr/bin/python3'
        executable.parent.mkdir(parents=True)
        executable.write_text('#!/bin/false\n')
        executable.chmod(0o755)
        for directory in self.root.rglob('*'):
            if directory.is_dir():
                directory.chmod(0o755)
        return units

    def test_copies_exact_trusted_closure_and_enables_required_gate_offline(self):
        boot = self.helper()
        units = self.offline_host()
        plan = boot.plan(self.source, root=self.root)
        (self.source / '.git').mkdir()
        (self.source / '.git/config').write_text('unlisted; never copy')
        (self.source / 'unlisted-private-state').write_text('REPLACED-private')
        previous = os.umask(0o777)
        with mock.patch.object(boot, '_command', wraps=boot._command) as command:
            try:
                result = boot.install(self.source, approval=plan['approval'], root=self.root)
            finally:
                os.umask(previous)
        commands = [call.args[0] for call in command.call_args_list]
        self.assertEqual([args[0] for args in commands],
                         ['/usr/bin/systemd-analyze', '/usr/bin/systemctl', '/usr/bin/systemd-analyze'])
        self.assertTrue(all('--root=' + str(self.root) in args for args in commands))
        self.assertEqual(commands[1][-3:], ['--no-reload', 'enable', boot.UNIT])
        self.assertEqual(result['status'], 'boot-gate-installed-enabled-not-cold-boot-qualified')
        release = self.root / plan['release'].lstrip('/')
        self.assertEqual({p.relative_to(release).as_posix() for p in release.rglob('*') if p.is_file()},
                         set(plan['files']))
        for path in (release, *release.rglob('*')):
            self.assertEqual(path.stat().st_uid, os.getuid())
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o755 if path.is_dir() else 0o644)
        rendered = (self.source / boot.TEMPLATE).read_text().replace('@RELEASE_ROOT@', plan['release'])
        self.assertEqual((units / boot.UNIT).read_text(), rendered)
        dependency = units / 'docker.service.requires' / boot.UNIT
        self.assertEqual(os.readlink(dependency), '/etc/systemd/system/' + boot.UNIT)
        snapshots = {p: (p.read_bytes(), p.stat().st_mtime_ns)
                     for p in release.rglob('*') if p.is_file()}
        boot.install(self.source, approval=plan['approval'], root=self.root)
        for path, expected in snapshots.items():
            self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), expected)

    def test_closed_alpha_identity_rejects_recomputed_checksum_masquerades(self):
        boot = self.helper()
        data = json.loads((self.source / 'MANIFEST.json').read_bytes())
        data.update(schema_version=2, product='wildstone-foundation', version='0.1.0-alpha.1',
                    tag='foundation-v0.1.0-alpha.1', source_commit='a' * 40,
                    scope='basic-native-setup')

        def publish(manifest):
            (self.source / 'MANIFEST.json').write_text(json.dumps(manifest))
            (self.source / 'SHA256SUMS').write_text(''.join(
                hashlib.sha256((self.source / name).read_bytes()).hexdigest() + '  ' + name + '\n'
                for name in sorted([*data['files'], 'MANIFEST.json'])))

        publish(data)
        boot.plan(self.source, root=self.root)
        faults = [dict(product='wildstone-development'), dict(tag='foundation-v0.1.1-alpha.1'),
                  dict(tag='v0.1.0-alpha.1'), dict(scope='full-commissioning'),
                  dict(source_commit='a' * 12), dict(source_commit='A' * 40),
                  dict(source_commit=None), dict(version='0.1.0-dev.1'),
                  dict(version='0.1.0'), dict(schema_version=3), dict(schema_version=True),
                  dict(schema_version=2.0), dict(qualified=True), dict(qualification={}),
                  dict(schema_version=1), dict(schema_version=1, version='0.1.0-dev.1')]
        for changes in faults:
            with self.subTest(changes=changes):
                publish(dict(data, **changes))
                with self.assertRaises(boot.BootInstallError):
                    boot.plan(self.source, root=self.root)
                self.assertEqual(list(self.root.iterdir()), [])
        for field in ('product', 'tag', 'source_commit', 'scope'):
            with self.subTest(missing=field):
                modified = dict(data)
                del modified[field]
                publish(modified)
                with self.assertRaises(boot.BootInstallError):
                    boot.plan(self.source, root=self.root)

    def test_exact_builder_and_installer_payload_agree(self):
        boot = self.helper()
        self.assertEqual(boot.PAYLOAD, frozenset(build_release.PAYLOAD))
        self.assertIn('bootstrap/boot_install.py', boot.PAYLOAD)
        self.assertIn('bootstrap/prerequisites.py', boot.PAYLOAD)
        self.assertIn('bootstrap/foundation_images.py', boot.PAYLOAD)
        self.assertIn('bootstrap/network_discovery.py', boot.PAYLOAD)
        self.assertIn('bootstrap/setup_approval.py', boot.PAYLOAD)
        self.assertIn('bootstrap/terminal_ui.py', boot.PAYLOAD)
        self.assertIn('bootstrap/ubuntu-24.04-amd64-policy.json', boot.PAYLOAD)

    def test_unit_disables_bytecode_before_any_import(self):
        import shlex
        boot = self.helper()
        self.offline_host()
        proposed = boot.plan(self.source, root=self.root)
        boot.install(self.source, approval=proposed['approval'], root=self.root)
        unit = (self.root / 'etc/systemd/system' / boot.UNIT).read_text()
        command = shlex.split(next(line.split('=', 1)[1] for line in unit.splitlines()
                                  if line.startswith('ExecStart=')))
        self.assertIn('-B', command[1:-1])
        release = self.root / proposed['release'].lstrip('/')
        # Use the exact unit startup flags; do not mask missing -B with Python code.
        code = ('import runpy,sys; runpy.run_path(sys.argv[1],run_name="fixture"); '
                'from bootstrap import boot_install,prerequisites; '
                'assert prerequisites.default_policy(); '
                'assert boot_install.plan(sys.argv[2])')
        result = subprocess.run([command[0], *command[1:-1], '-c', code,
                                 str(release / 'bootstrap/foundation_boot.py'), str(release)],
                                capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(list(release.rglob('__pycache__')), [])
        boot.install(self.source, approval=proposed['approval'], root=self.root)

    def test_actual_builder_manifest_is_accepted_and_isolated_runtime_closure_imports(self):
        import tarfile
        boot = self.helper()
        archive = build_release.build(self.source, self.base / 'built', '0.1.0-dev.1')
        extracted = self.base / 'extracted'
        extracted.mkdir()
        with tarfile.open(archive) as stream:
            stream.extractall(extracted, filter='data')
        bundle = next(extracted.iterdir())
        self.offline_host()
        proposed = boot.plan(bundle, root=self.root)
        boot.install(bundle, approval=proposed['approval'], root=self.root)
        release = self.root / proposed['release'].lstrip('/')
        # Import closure only: never run custody, subprocesses, sockets or Docker.
        script = ('import sys,runpy; sys.dont_write_bytecode=True; '
                  'ns=runpy.run_path(sys.argv[1],run_name="fixture"); '
                  'from bootstrap import foundation,secret_custody,network_discovery,setup_approval; '
                  'from pathlib import Path; root=Path(sys.argv[2]); '
                  'assert all(Path(p).is_relative_to(root) for p in '
                  '[foundation.__file__,secret_custody.__file__,foundation.routes.__file__,network_discovery.__file__,setup_approval.__file__]); '
                  'print("isolated-runtime-closure-ok")')
        result = subprocess.run(['/usr/bin/python3', '-I', '-c', script,
                                 str(release / 'bootstrap/foundation_boot.py'), str(release)],
                                cwd=self.base, env={'PATH': '/nonexistent', 'PYTHONPATH': '/nonexistent'},
                                capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, 'isolated-runtime-closure-ok\n')

    def test_rejects_changed_bundle_between_approval_and_copy(self):
        boot = self.helper()
        proposed = boot.plan(self.source, root=self.root)
        original = boot._bundle
        calls = []
        def changed(source):
            result = original(source)
            calls.append(1)
            if len(calls) == 1:
                (self.source / 'LICENSE').write_text('changed public file')
                self.manifest()
            return result
        with mock.patch.object(boot, '_bundle', side_effect=changed):
            with self.assertRaises(boot.BootInstallError):
                boot.install(self.source, approval=proposed['approval'], root=self.root)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_bounded_reader_refuses_file_growth_after_metadata_check(self):
        from types import SimpleNamespace
        boot = self.helper()
        path = self.source / 'LICENSE'
        info = path.stat()
        shortened = SimpleNamespace(st_mode=info.st_mode, st_nlink=1, st_size=info.st_size - 1)
        with mock.patch.object(Path, 'lstat', return_value=shortened):
            with self.assertRaises(boot.BootInstallError):
                boot._read(path, info.st_size - 1)

    def test_invalid_manifest_and_source_members_fail_before_effects(self):
        boot = self.helper()
        manifest = self.source / 'MANIFEST.json'
        sums = self.source / 'SHA256SUMS'
        valid = manifest.read_bytes(), sums.read_bytes()
        member = self.source / 'bootstrap/foundation_boot.py'
        original = member.read_bytes()
        for fault in ('missing', 'duplicate', 'traversal', 'unexpected', 'missing-runtime',
                      'checksum', 'sums', 'oversize', 'symlink', 'hardlink'):
            with self.subTest(fault=fault):
                data = json.loads(valid[0])
                if fault == 'missing':
                    manifest.unlink()
                elif fault == 'duplicate':
                    manifest.write_text('{"version":"0.1.0-dev.1","version":"0.2.0-dev"}')
                elif fault in ('traversal', 'unexpected', 'missing-runtime'):
                    data['files'].pop('bootstrap/foundation_boot.py')
                    if fault != 'missing-runtime':
                        data['files']['../escape' if fault == 'traversal' else '.git/config'] = {}
                    manifest.write_text(json.dumps(data))
                elif fault == 'checksum':
                    member.write_text('changed')
                elif fault == 'sums':
                    sums.write_text('wrong checksum inventory')
                elif fault == 'oversize':
                    member.write_bytes(b'0' * (1024 * 1024 + 1))
                elif fault == 'symlink':
                    member.unlink()
                    member.symlink_to(self.source / 'LICENSE')
                else:
                    os.link(member, self.base / 'linked')
                try:
                    with self.assertRaises(boot.BootInstallError):
                        boot.plan(self.source, root=self.root)
                    self.assertEqual(list(self.root.iterdir()), [])
                finally:
                    if (self.base / 'linked').exists():
                        (self.base / 'linked').unlink()
                    if member.is_symlink():
                        member.unlink()
                    member.write_bytes(original)
                    manifest.write_bytes(valid[0])
                    sums.write_bytes(valid[1])

    def test_existing_unit_and_dependency_collisions_preserved_before_copy(self):
        boot = self.helper()
        units = self.offline_host()
        plan = boot.plan(self.source, root=self.root)
        for fault in ('unit', 'unit-symlink', 'dependency', 'override', 'override-symlink'):
            with self.subTest(fault=fault):
                target = units / boot.UNIT
                if fault == 'unit':
                    target.write_text('preserve unit')
                elif fault == 'unit-symlink':
                    target.symlink_to('docker.service')
                elif fault == 'dependency':
                    target = units / 'docker.service.requires' / boot.UNIT
                    target.parent.mkdir(mode=0o755)
                    target.symlink_to('/unexpected')
                else:
                    target = units / (boot.UNIT + '.d')
                    if fault == 'override-symlink':
                        target.symlink_to(units, target_is_directory=True)
                    else:
                        target.mkdir(mode=0o755)
                info = target.lstat()
                if stat.S_ISLNK(info.st_mode):
                    contents = os.readlink(target)
                    # Force ordinary readlink/traversal to exercise the atime flake.
                    os.utime(target, ns=(0, info.st_mtime_ns), follow_symlinks=False)
                elif stat.S_ISREG(info.st_mode):
                    contents = target.read_bytes()
                else:
                    contents = sorted(target.iterdir())
                before = target.lstat()
                with self.assertRaises(boot.BootInstallError), mock.patch.object(boot, '_command') as command:
                    boot.install(self.source, approval=plan['approval'], root=self.root)
                command.assert_not_called()
                after = target.lstat()
                # Access time is observational: readlink can update it without a
                # mutation. Preserve identity, type/mode, ownership and ns clocks.
                for field in ('st_dev', 'st_ino', 'st_mode', 'st_nlink', 'st_uid',
                              'st_gid', 'st_size', 'st_mtime_ns', 'st_ctime_ns'):
                    self.assertEqual(getattr(after, field), getattr(before, field), field)
                if stat.S_ISLNK(before.st_mode):
                    self.assertEqual(os.readlink(target), contents)
                elif stat.S_ISREG(before.st_mode):
                    self.assertEqual(target.read_bytes(), contents)
                else:
                    self.assertEqual(sorted(target.iterdir()), contents)
                self.assertFalse((self.root / 'opt').exists())
                target.rmdir() if stat.S_ISDIR(before.st_mode) else target.unlink()

    def test_unsafe_target_paths_refuse_before_effects(self):
        boot = self.helper()
        plan = boot.plan(self.source, root=self.root)
        outside = self.base / 'outside'
        outside.mkdir()
        target = self.root / 'opt'
        for fault in ('symlink', 'writable', 'owner'):
            with self.subTest(fault=fault):
                if fault == 'symlink':
                    target.symlink_to(outside)
                else:
                    target.mkdir(mode=0o777 if fault == 'writable' else 0o755)
                    target.chmod(0o777 if fault == 'writable' else 0o755)
                with mock.patch.object(boot, 'ROOT_GID', os.getgid() + 1 if fault == 'owner' else os.getgid()):
                    with self.assertRaises(boot.BootInstallError):
                        boot.install(self.source, approval=plan['approval'], root=self.root)
                self.assertEqual(list(outside.iterdir()), [])
                target.unlink() if target.is_symlink() else target.rmdir()
        for value in (Path('relative'), self.root / '../escape'):
            with self.assertRaises(boot.BootInstallError):
                boot.plan(self.source, root=value)

    def test_offline_failure_never_enables_and_is_redacted(self):
        boot = self.helper()
        units = self.offline_host()
        plan = boot.plan(self.source, root=self.root)
        # Actual graph cycle: verifier must reject it before enable.
        (units / 'srv-wildstone-config.mount').write_text(
            '[Unit]\nAfter=' + boot.UNIT + '\n[Mount]\nWhat=fixture\n'
            'Where=/srv/wildstone/config\nType=tmpfs\n')
        with self.assertRaises(boot.BootInstallError):
            boot.install(self.source, approval=plan['approval'], root=self.root)
        self.assertFalse((units / 'docker.service.requires' / boot.UNIT).is_symlink())
        self.assertTrue((units / boot.UNIT).is_file())
        with mock.patch.object(boot.subprocess, 'run', side_effect=OSError('REPLACED-private')):
            with self.assertRaises(boot.BootInstallError) as error:
                boot.install(self.source, approval=plan['approval'], root=self.root)
        self.assertNotIn('REPLACED-private', str(error.exception))

    def test_existing_release_conflicts_are_not_repaired(self):
        boot = self.helper()
        self.offline_host()
        plan = boot.plan(self.source, root=self.root)
        boot.install(self.source, approval=plan['approval'], root=self.root)
        release = self.root / plan['release'].lstrip('/')
        release.chmod(0o700)
        with self.assertRaises(boot.BootInstallError):
            boot.install(self.source, approval=plan['approval'], root=self.root)
        self.assertEqual(release.stat().st_mode & 0o777, 0o700)
        release.chmod(0o755)
        member = release / 'bootstrap/foundation_boot.py'
        for fault in ('bytes', 'mode', 'extra', 'missing'):
            with self.subTest(fault=fault):
                original = member.read_bytes()
                if fault == 'bytes':
                    member.write_text('preserve modified helper')
                elif fault == 'mode':
                    member.chmod(0o666)
                elif fault == 'extra':
                    (release / 'unexpected').write_text('preserve')
                else:
                    member.unlink()
                with self.assertRaises(boot.BootInstallError), mock.patch.object(boot, '_command') as command:
                    boot.install(self.source, approval=plan['approval'], root=self.root)
                command.assert_not_called()
                if fault == 'bytes':
                    self.assertEqual(member.read_text(), 'preserve modified helper')
                elif fault == 'mode':
                    self.assertEqual(member.stat().st_mode & 0o777, 0o666)
                elif fault == 'extra':
                    self.assertEqual((release / 'unexpected').read_text(), 'preserve')
                    (release / 'unexpected').unlink()
                else:
                    self.assertFalse(member.exists())
                member.write_bytes(original)
                member.chmod(0o644)

    def test_root_required_and_interrupted_copy_never_enables(self):
        boot = self.helper()
        proposed = boot.plan(self.source, root=self.root)
        with mock.patch.object(boot, 'ROOT_UID', os.geteuid() + 1):
            with self.assertRaisesRegex(boot.BootInstallError, 'Root authority'):
                boot.install(self.source, approval=proposed['approval'], root=self.root)
        self.assertEqual(list(self.root.iterdir()), [])
        write = boot._write
        copies = []
        def interrupt(path, value):
            if copies:
                raise KeyboardInterrupt
            write(path, value)
            copies.append(path)
        with mock.patch.object(boot, '_write', side_effect=interrupt), \
             mock.patch.object(boot, '_command') as command:
            with self.assertRaises(KeyboardInterrupt):
                boot.install(self.source, approval=proposed['approval'], root=self.root)
        command.assert_not_called()
        snapshot = copies[0].read_bytes()
        with self.assertRaises(boot.BootInstallError), mock.patch.object(boot, '_command') as command:
            boot.install(self.source, approval=proposed['approval'], root=self.root)
        command.assert_not_called()
        self.assertEqual(copies[0].read_bytes(), snapshot)
        self.assertFalse((self.root / 'etc/systemd/system').exists())

    def test_enable_success_without_required_symlink_is_not_reported_installed(self):
        boot = self.helper()
        self.offline_host()
        proposed = boot.plan(self.source, root=self.root)
        with mock.patch.object(boot, '_command'):
            with self.assertRaises(boot.BootInstallError):
                boot.install(self.source, approval=proposed['approval'], root=self.root)

    def test_manifest_plan_and_approval_precede_all_effects(self):
        boot = self.helper()
        plan = boot.plan(self.source, root=self.root)
        self.assertRegex(plan['approval'], r'^[0-9a-f]{64}$')
        self.assertEqual(list(self.root.iterdir()), [])
        with self.assertRaises(boot.BootInstallError):
            boot.install(self.source, approval='not-approved', root=self.root)
        self.assertEqual(list(self.root.iterdir()), [])


class AlphaBootInstallTests(BootInstallTests):
    """Run the complete existing safety contract against schema 2 as well."""

    def manifest(self):
        super().manifest()
        path = self.source / 'MANIFEST.json'
        data = json.loads(path.read_bytes())
        data.update(schema_version=2, product='wildstone-foundation', version='0.1.0-alpha.1',
                    tag='foundation-v0.1.0-alpha.1', source_commit='a' * 40,
                    scope='basic-native-setup')
        path.write_text(json.dumps(data))
        (self.source / 'SHA256SUMS').write_text(''.join(
            hashlib.sha256((self.source / name).read_bytes()).hexdigest() + '  ' + name + '\n'
            for name in sorted([*data['files'], 'MANIFEST.json'])))


if __name__ == '__main__':
    unittest.main()
