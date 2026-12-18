"""Offline-only contracts: no guest, system apt, Docker or network operations."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from bootstrap import host_packages as hp
from bootstrap.tests import host_packages_guest as guest


class SnapshotTests(unittest.TestCase):
    def test_foundation_source_alignment_is_explicit_and_keeps_adapter_guards(self):
        with tempfile.TemporaryDirectory(dir=os.environ['TMPDIR']) as directory:
            root = Path(directory)
            base = Path(guest.__file__).resolve().parents[1]
            original = json.loads((base / 'docker-noble-amd64-qualification.json').read_text())
            original['apt_sources'] = []
            key = (base / 'docker-signing-key.asc').read_text()
            (root / 'etc/apt/sources.list.d').mkdir(parents=True)
            release = b'REPLACED signed release'
            runner = mock.Mock()
            runner.run.return_value = subprocess.CompletedProcess([], 0,
                '[GNUPG:] VALIDSIG F6ECB3762474EDA9D21B7022871920D1991BC93C rest\n', '')
            with mock.patch.object(guest, 'snapshot_release', return_value=release), \
                    mock.patch.object(guest, 'SNAPSHOT_RELEASE_SHA256', hashlib.sha256(release).hexdigest()):
                data = guest.align_git_snapshot(root, root / 'evidence', original, key, runner)
            policy = hp.PackagePolicy(key=key, **data)
            self.assertEqual(dict(policy.packages)['perl'], '5.38.2-3.2ubuntu0.7')
            self.assertEqual(dict(policy.packages)['git'], '1:2.43.0-1ubuntu7.5')
            self.assertNotIn('perl-base', dict(policy.packages))
            hp._check_sources(root, policy)
            source = (root / guest.SNAPSHOT_SOURCE_PATH.lstrip('/')).read_text()
            self.assertIn('Signed-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg F6ECB3762474EDA9D21B7022871920D1991BC93C', source)
            self.assertNotIn('Trusted:', source)
            self.assertNotIn('Check-Valid-Until:', source)
            preferences = (root / guest.SNAPSHOT_PREFERENCES_PATH.lstrip('/')).read_text()
            self.assertIn('Pin-Priority: -1', preferences)
            self.assertIn('Package: perl libperl5.38t64 perl-modules-5.38', preferences)
            self.assertEqual(runner.run.call_args.args[0][0], 'gpgv')
            self.assertEqual(dict(policy.apt_sources)[guest.SNAPSHOT_SOURCE_PATH],
                guest.SNAPSHOT_POLICY['source_file_sha256'])
            self.assertEqual(hashlib.sha256(preferences.encode()).hexdigest(),
                guest.SNAPSHOT_POLICY['preferences_file_sha256'])

    def test_smoke_bundles_snapshot_policy_and_defaults_to_no_snapshot(self):
        import inspect
        from bootstrap.tests import real_host_packages_smoke as smoke
        self.assertFalse(inspect.signature(smoke.execute).parameters['git_snapshot_discovery'].default)
        self.assertIn('git-noble-amd64-snapshot-qualification.json', smoke.GUEST_INPUTS)

    def test_snapshot_discovery_never_authorizes_unqualified_full_guest_closure(self):
        data = {'apt_sources': [], 'packages': [['git', '1:2.43.0-1ubuntu7.5']]}
        exact = subprocess.CompletedProcess([], 0,
            'Inst git (1:2.43.0-1ubuntu7.5 Ubuntu:24.04/noble-updates [amd64])\n', '')
        closure, ready = guest.review_discovery(exact, [], data, snapshot=True)
        self.assertEqual(closure, data['packages'])
        self.assertFalse(ready)
        self.assertFalse(guest.SNAPSHOT_POLICY['closure_qualified'])
        with mock.patch.dict(guest.SNAPSHOT_POLICY, {'closure_qualified': True}):
            self.assertFalse(guest.review_discovery(exact, [], data, snapshot=True)[1])
        for output in (
            'Inst perl-base [5.38.2-3.2ubuntu0.7] (5.38.2-3.2ubuntu0.8 Ubuntu [amd64])',
            'Remv perl-base [5.38.2-3.2ubuntu0.7]',
            exact.stdout + exact.stdout,
        ):
            result = subprocess.CompletedProcess([], 0, output, '')
            self.assertFalse(guest.review_discovery(result, [], data, snapshot=False)[1])
        self.assertTrue(guest.review_discovery(exact, [], data, snapshot=False)[1])

    def test_snapshot_main_exports_real_status_and_stops_before_adapter(self):
        import contextlib
        import io
        import sys
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory(dir=os.environ['TMPDIR']) as directory:
            root = Path(directory)
            work = root / 'work'
            (root / 'sources').mkdir()
            (root / 'status').write_text('REPLACED complete dpkg status bytes\n')
            actual_path = Path
            def redirected(value):
                return {
                    '/sys/class/dmi/id/sys_vendor': root / 'vendor',
                    '/var/lib/wildstone-prerequisite-qualification': work,
                    '/var/lib/dpkg/status': root / 'status',
                    '/etc/apt/sources.list.d': root / 'sources',
                    '/etc/apt/sources.list': root / 'absent.list',
                }.get(str(value), actual_path(value))
            (root / 'vendor').write_text('QEMU\n')
            data = json.loads((Path(guest.__file__).resolve().parents[1] /
                              'docker-noble-amd64-qualification.json').read_text())
            runner = mock.Mock()
            runner.run.side_effect = [subprocess.CompletedProcess([], 0, '', ''),
                                      subprocess.CompletedProcess([], 0, '', '')]
            output = io.StringIO()
            with mock.patch.object(guest, 'Path', side_effect=redirected), \
                    mock.patch.object(sys, 'argv', ['guest', '--approved-isolated-guest', '--git-snapshot-discovery']), \
                    mock.patch.object(guest.os, 'geteuid', return_value=0), \
                    mock.patch.object(guest, 'asdict', return_value={}), \
                    mock.patch.object(hp, 'inspect', return_value=SimpleNamespace(state='absent', preflight=None)), \
                    mock.patch.object(hp, 'PackageCommandRunner', return_value=runner), \
                    mock.patch.object(guest, 'align_git_snapshot', return_value=data) as alignment, \
                    mock.patch.object(hp, 'execute', side_effect=AssertionError('must not install')), \
                    contextlib.redirect_stdout(output):
                guest.main()
            self.assertEqual((work / 'initial-dpkg-status').read_bytes(), (root / 'status').read_bytes())
            self.assertEqual(json.loads(output.getvalue())['status'], 'policy-review-required')
            self.assertTrue(json.loads(output.getvalue())['snapshot_discovery_only'])
            alignment.assert_called_once()
            self.assertIn('--simulate', runner.run.call_args.args[0])

    def test_bad_release_or_signature_writes_no_apt_input(self):
        for valid_hash, returncode in ((False, 0), (True, 1), (True, 0)):
            with self.subTest(valid_hash=valid_hash, returncode=returncode), tempfile.TemporaryDirectory(dir=os.environ['TMPDIR']) as directory:
                root = Path(directory)
                base = Path(guest.__file__).resolve().parents[1]
                original = json.loads((base / 'docker-noble-amd64-qualification.json').read_text())
                original['apt_sources'] = []
                (root / 'etc/apt/sources.list.d').mkdir(parents=True)
                runner = mock.Mock()
                runner.run.return_value = subprocess.CompletedProcess([], returncode, '', 'REPLACED invalid signature')
                with mock.patch.object(guest, 'snapshot_release', return_value=b'REPLACED'), \
                        mock.patch.object(guest, 'SNAPSHOT_RELEASE_SHA256', hashlib.sha256(b'REPLACED').hexdigest() if valid_hash else '0' * 64):
                    with self.assertRaisesRegex(ValueError, 'snapshot'):
                        guest.align_git_snapshot(root, root / 'evidence', original,
                            (base / 'docker-signing-key.asc').read_text(), runner)
                self.assertFalse((root / guest.SNAPSHOT_SOURCE_PATH.lstrip('/')).exists())
                self.assertFalse((root / guest.SNAPSHOT_PREFERENCES_PATH.lstrip('/')).exists())


if __name__ == '__main__':
    unittest.main()
