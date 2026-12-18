"""Offline alpha identity acceptance; no QEMU, Docker, or published tags."""
import hashlib
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from bootstrap import build_release
from bootstrap.tests import real_installer_smoke as harness

TAG = 'foundation-v0.1.0-alpha.1'
SOURCE = Path(__file__).resolve().parents[2]


class FoundationArchiveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name)
        repo = cls.root / 'source'
        repo.mkdir()
        # Public payload snapshot only. All Git writes are in this disposable repo.
        for name in build_release.PAYLOAD:
            target = repo / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes((SOURCE / name).read_bytes())
        def git(*args):
            return subprocess.check_output(['git', '-C', str(repo), *args], stderr=subprocess.DEVNULL).decode().strip()
        git('init', '-b', 'main')
        git('add', '.')
        git('-c', 'user.name=Wildstone Development', '-c', 'user.email=development@example.invalid', 'commit', '-m', 'Disposable public payload fixture')
        cls.commit = git('rev-parse', 'HEAD')
        git('tag', TAG)
        cls.archive = build_release.build_foundation_alpha(repo, cls.root / 'alpha', TAG, cls.commit)
        cls.checksum = cls.archive.with_name(cls.archive.name + '.sha256')

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_expanded_metadata_refused_before_tar_parsing_or_vm_effects(self):
        import gzip
        import io
        import tarfile
        from bootstrap.tests import installer_guest as guest
        # Fixed release inventory, one header + worst-case block padding per
        # file, plus the writer's final tar record. Generate expansion in chunks.
        cap = guest.MAX_ARCHIVE + (len(build_release.PAYLOAD) + 2) * 1024 + tarfile.RECORDSIZE
        header = tarfile.TarInfo('metadata')
        header.type = tarfile.XHDTYPE
        header.size = cap
        compressed = io.BytesIO()
        with gzip.GzipFile(fileobj=compressed, mode='wb', mtime=0) as stream:
            stream.write(header.tobuf())
            remaining = cap + 1 - tarfile.BLOCKSIZE
            chunk = b'\0' * 65536
            while remaining:
                count = min(remaining, len(chunk))
                stream.write(chunk[:count])
                remaining -= count
        raw = compressed.getvalue()
        self.assertLess(len(raw), guest.MAX_ARCHIVE)
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, WILDSTONE_INSTALLER_VM='1'), \
                patch.object(harness, 'check_kvm') as kvm, \
                patch.object(harness.vm, 'acquire_image') as image, \
                patch.object(harness, 'prepare_disk') as disk, \
                patch.object(harness.subprocess, 'Popen') as process, \
                patch.object(tarfile, '_safe_read', side_effect=AssertionError('metadata parsed before expansion bound')) as metadata:
            archive = Path(tmp) / self.archive.name
            archive.write_bytes(raw)
            checksum = archive.with_name(archive.name + '.sha256')
            checksum.write_text(hashlib.sha256(raw).hexdigest() + '  ' + archive.name + '\n')
            output = Path(tmp) / 'must-not-exist'
            with self.assertRaisesRegex(ValueError, 'expanded tar bound exceeded'):
                harness.execute(output, archive=archive, checksum=checksum, tag=TAG,
                                expected_commit=self.commit, require_kvm=True)
            for effect in (metadata, kvm, image, disk, process):
                effect.assert_not_called()
            self.assertFalse(output.exists())

    def test_overmember_archive_refused_incrementally_before_vm_effects(self):
        import gzip
        import io
        import tarfile
        from bootstrap.tests import installer_guest as guest
        self.assertEqual(guest.MAX_MEMBERS, len(build_release.PAYLOAD) + 2)
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode='w:gz', format=tarfile.USTAR_FORMAT) as stream:
            for index in range(guest.MAX_MEMBERS + 4):
                stream.addfile(tarfile.TarInfo('release/file-' + str(index)))
        raw = buffer.getvalue()
        self.assertLess(len(gzip.decompress(raw)), guest.MAX_EXPANDED_TAR)
        parse = tarfile.TarInfo.fromtarfile
        parsed = []
        def bounded_parse(archive):
            parsed.append(None)
            if len(parsed) > guest.MAX_MEMBERS + 1:
                raise AssertionError('parser continued beyond member limit')
            return parse(archive)
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, WILDSTONE_INSTALLER_VM='1'), \
                patch.object(harness, 'check_kvm') as kvm, \
                patch.object(harness.vm, 'acquire_image') as image, \
                patch.object(harness, 'prepare_disk') as disk, \
                patch.object(harness.subprocess, 'Popen') as process, \
                patch.object(tarfile.TarInfo, 'fromtarfile', side_effect=bounded_parse):
            archive = Path(tmp) / self.archive.name
            archive.write_bytes(raw)
            checksum = archive.with_name(archive.name + '.sha256')
            checksum.write_text(hashlib.sha256(raw).hexdigest() + '  ' + archive.name + '\n')
            output = Path(tmp) / 'must-not-exist'
            with self.assertRaisesRegex(ValueError, 'archive member count exceeded'):
                harness.execute(output, archive=archive, checksum=checksum, tag=TAG,
                                expected_commit=self.commit, require_kvm=True)
            self.assertEqual(len(parsed), guest.MAX_MEMBERS + 1)
            for effect in (kvm, image, disk, process):
                effect.assert_not_called()
            self.assertFalse(output.exists())

    def test_real_development_archive_still_uses_default_readback_and_extraction(self):
        from bootstrap import boot_install
        from bootstrap.tests import installer_guest as guest
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = build_release.build(SOURCE, root / 'development', '0.1.0-dev.1')
            checksum = archive.with_name(archive.name + '.sha256')
            raw, digest = harness.read_archive(archive, checksum)
            source = guest.extract_release(raw, digest, root / 'extracted')
            self.assertEqual(source.name, 'wildstone-development-0.1.0-dev.1')
            version, _, content = boot_install._bundle(source)
            self.assertEqual(version, '0.1.0-dev.1')
            self.assertEqual(set(content), set(build_release.PAYLOAD) | {'MANIFEST.json', 'SHA256SUMS'})

    def test_wrong_source_refuses_before_kvm_output_image_or_process(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, WILDSTONE_INSTALLER_VM='1'), \
                patch.object(harness, 'check_kvm') as kvm, \
                patch.object(harness.vm, 'acquire_image') as image, \
                patch.object(harness, 'prepare_disk') as disk, \
                patch.object(harness.subprocess, 'Popen') as process:
            output = Path(tmp) / 'must-not-exist'
            with self.assertRaisesRegex(ValueError, 'release identity'):
                harness.execute(output, archive=self.archive, checksum=self.checksum,
                                tag=TAG, expected_commit='0' * 40, require_kvm=True)
            for effect in (kvm, image, disk, process):
                effect.assert_not_called()
            self.assertFalse(output.exists())

    def test_candidate_digest_mismatch_refuses_before_vm_effects(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, WILDSTONE_INSTALLER_VM='1'), \
                patch.object(harness, 'check_kvm') as kvm, \
                patch.object(harness.vm, 'acquire_image') as image, \
                patch.object(harness.subprocess, 'Popen') as process:
            output = Path(tmp) / 'must-not-exist'
            with self.assertRaisesRegex(ValueError, 'candidate archive'):
                harness.execute(output, archive=self.archive, checksum=self.checksum,
                                tag=TAG, expected_commit=self.commit,
                                expected_archive_sha256='0' * 64, require_kvm=True)
            for effect in (kvm, image, process):
                effect.assert_not_called()
            self.assertFalse(output.exists())

    def test_cli_forwards_explicit_alpha_identity_without_changing_default(self):
        import io
        digest = hashlib.sha256(self.archive.read_bytes()).hexdigest()
        flags = ['--tag', TAG, '--expected-commit', self.commit, '--expected-archive-sha256', digest]
        with patch('sys.argv', ['smoke', '--archive', str(self.archive), '--checksum', str(self.checksum),
                                '--output', 'unused', *flags]), \
                patch.object(harness, 'execute', return_value={'status': 'PASS'}) as execute, \
                patch('sys.stdout', new_callable=io.StringIO):
            self.assertEqual(harness.main(), 0)
        self.assertEqual(execute.call_args.kwargs['tag'], TAG)
        self.assertEqual(execute.call_args.kwargs['expected_commit'], self.commit)
        self.assertEqual(execute.call_args.kwargs['expected_archive_sha256'], digest)

    def test_alpha_acceptance_requires_explicit_kvm_not_default_tcg(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, WILDSTONE_INSTALLER_VM='1'), \
                patch.object(harness.vm, 'acquire_image') as image, \
                patch.object(harness.vm, 'run', side_effect=AssertionError('no guest process allowed')), \
                patch.object(harness.subprocess, 'Popen', side_effect=AssertionError('no process allowed')):
            output = Path(tmp) / 'must-not-exist'
            with self.assertRaisesRegex(ValueError, 'alpha acceptance requires --require-kvm'):
                harness.execute(output, archive=self.archive, checksum=self.checksum,
                                tag=TAG, expected_commit=self.commit)
            image.assert_not_called()
            self.assertFalse(output.exists())

    def test_valid_candidate_report_carries_only_closed_release_identity(self):
        import json
        from unittest.mock import Mock
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, TMPDIR=tmp, WILDSTONE_INSTALLER_VM='1'), \
                patch.object(harness, 'check_kvm'), \
                patch.object(harness.os, 'statvfs', return_value=Mock(f_bavail=32, f_frsize=1024**3)), \
                patch.object(harness.vm, 'acquire_image', side_effect=ValueError('fixture-stop-before-image')):
            digest = hashlib.sha256(self.archive.read_bytes()).hexdigest()
            output = Path(tmp) / 'report'
            report = harness.execute(output, archive=self.archive, checksum=self.checksum,
                tag=TAG, expected_commit=self.commit, expected_archive_sha256=digest, require_kvm=True)
            self.assertEqual(report['release_identity']['source_commit'], self.commit)
            self.assertEqual(report['release_identity']['tag'], TAG)
            self.assertEqual(report['archive_sha256'], digest)
            self.assertEqual(report['expected_archive_sha256'], digest)
            self.assertEqual(report, json.loads((output / 'report.json').read_text()))
            self.assertEqual(report['status'], 'FAIL')
            self.assertFalse(report['reboot_verified'])
            self.assertTrue(report['cleanup_verified'])
            self.assertNotIn('fixture-stop-before-image', repr(report))

    def test_recomputed_checksums_cannot_override_expected_alpha_identity(self):
        import copy
        import io
        import json
        import tarfile
        with tarfile.open(self.archive, 'r:gz') as archive:
            content = {m.name.split('/', 1)[1]: archive.extractfile(m).read() for m in archive}
        manifest = json.loads(content.pop('MANIFEST.json'))
        content.pop('SHA256SUMS')
        cases = {
            'product': {'product': 'other-product'},
            'schema': {'schema_version': 3},
            'version': {'version': '0.1.0-alpha.2'},
            'tag': {'tag': 'foundation-v0.1.0-alpha.2'},
            'source': {'source_commit': '0' * 40},
            'scope': {'scope': 'fully-qualified'},
            'unknown-status': {'status': 'PASS'},
            'development-masquerade': {'schema_version': 1, 'status': 'development-only-not-a-qualified-installer'},
            'forged-qualification': {'qualification': {'full_install': True, 'reboot': True}},
            'extra-member': {}, 'missing-member': {}, 'wrong-root': {},
            'internal-checksum': {}, 'payload-hash': {}, 'wrong-filename': {},
        }
        for case, changes in cases.items():
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp:
                modified = copy.deepcopy(manifest)
                modified.update(changes)
                payload = dict(content)
                if case == 'extra-member':
                    payload['unexpected.txt'] = b'public-extra'
                if case == 'missing-member':
                    payload.pop('bootstrap/install.py')
                if case == 'payload-hash':
                    payload['bootstrap/install.py'] += b'\n# modified\n'
                stem = 'wrong-root' if case == 'wrong-root' else self.archive.name.removesuffix('.tar.gz')
                path = build_release._write_archive(Path(tmp) / 'artifact', stem, payload, modified)
                if case == 'wrong-root':
                    renamed = path.with_name(self.archive.name)
                    path.rename(renamed)
                    path = renamed
                if case == 'internal-checksum':
                    data = io.BytesIO()
                    with tarfile.open(path, 'r:gz') as old, tarfile.open(fileobj=data, mode='w:gz') as new:
                        for member in old:
                            value = old.extractfile(member).read()
                            if member.name.endswith('/SHA256SUMS'):
                                value = b'x' + value[1:]
                            new.addfile(member, io.BytesIO(value))
                    path.write_bytes(data.getvalue())
                if case == 'wrong-filename':
                    renamed = path.with_name('other.tar.gz')
                    path.rename(renamed)
                    path = renamed
                sidecar = path.with_name(path.name + '.sha256')
                sidecar.write_text(hashlib.sha256(path.read_bytes()).hexdigest() + '  ' + path.name + '\n')
                output = Path(tmp) / 'must-not-exist'
                with patch.dict(os.environ, WILDSTONE_INSTALLER_VM='1'), \
                        patch.object(harness, 'check_kvm') as kvm, \
                        patch.object(harness.vm, 'acquire_image') as image, \
                        patch.object(harness, 'prepare_disk') as disk, \
                        patch.object(harness.subprocess, 'Popen') as process:
                    with self.assertRaises(ValueError):
                        harness.execute(output, archive=path, checksum=sidecar, tag=TAG,
                                        expected_commit=self.commit, require_kvm=True)
                    for effect in (kvm, image, disk, process):
                        effect.assert_not_called()
                self.assertFalse(output.exists())

    def test_alpha_guest_extraction_and_runtime_imports_use_artifact_outside_checkout(self):
        import sys
        from bootstrap.tests.test_real_installer_smoke import guest_module
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw = self.archive.read_bytes()
            state = root / 'state'
            state.mkdir()
            source = guest_module().extract_release(raw, hashlib.sha256(raw).hexdigest(), state / 'extracted')
            self.assertEqual(source.name, 'wildstone-foundation-0.1.0-alpha.1')
            (state / 'source').write_text(str(source))
            script = '''import importlib.util, pathlib, sys
spec = importlib.util.spec_from_file_location('guest', sys.argv[1])
guest = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guest)
guest.STATE = pathlib.Path(sys.argv[2])
source, foundation, settings = guest.load_release()
from bootstrap import boot_install, install
boot_install._bundle(source)
for name, module in tuple(sys.modules.items()):
    if name == 'bootstrap' or name.startswith('bootstrap.'):
        assert pathlib.Path(module.__file__).resolve().is_relative_to(source), name
install.main(['--help'])
'''
            result = subprocess.run([sys.executable, '-I', '-B', '-c', script,
                str(Path(harness.__file__).with_name('installer_guest.py')), str(state)],
                cwd=root, env={'PATH': '', 'PYTHONPATH': str(SOURCE)},
                capture_output=True, timeout=20, check=False)
            self.assertEqual(result.returncode, 0, result.stderr.decode())
            self.assertIn(b'--setup', result.stdout)
            self.assertFalse(list(source.rglob('__pycache__')))

    def test_release_selection_requires_complete_well_formed_identity(self):
        cases = (
            {'tag': TAG}, {'expected_commit': self.commit},
            {'tag': TAG, 'expected_commit': self.commit.upper()},
            {'tag': 'foundation-v0.1.0-dev.1', 'expected_commit': self.commit},
            {'tag': TAG, 'expected_commit': 'short'},
            {'expected_archive_sha256': '0' * 64},
            {'tag': TAG, 'expected_commit': self.commit, 'expected_archive_sha256': 'A' * 64},
        )
        for options in cases:
            with self.subTest(options=options), tempfile.TemporaryDirectory() as tmp, \
                    patch.dict(os.environ, WILDSTONE_INSTALLER_VM='1'), \
                    patch.object(harness, 'check_kvm') as kvm, \
                    patch.object(harness.vm, 'acquire_image') as image, \
                    patch.object(harness.subprocess, 'Popen') as process:
                output = Path(tmp) / 'must-not-exist'
                with self.assertRaises(ValueError):
                    harness.execute(output, archive=self.archive, checksum=self.checksum,
                                    require_kvm=True, **options)
                for effect in (kvm, image, process):
                    effect.assert_not_called()
                self.assertFalse(output.exists())

    def test_alpha_sidecar_requires_exact_name_body_and_actual_archive_digest(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / self.archive.name
            archive.write_bytes(self.archive.read_bytes())
            digest = hashlib.sha256(archive.read_bytes()).hexdigest()
            sidecar = root / self.checksum.name
            for body in (digest + '  other.tar.gz\n', '0' * 64 + '  ' + archive.name + '\n',
                         digest + '  ' + archive.name, digest + '  ' + archive.name + '\nextra\n'):
                with self.subTest(body=body):
                    sidecar.write_text(body)
                    with self.assertRaises(ValueError):
                        harness.read_release_archive(archive, sidecar, tag=TAG, expected_commit=self.commit)
            wrong_name = root / 'other.sha256'
            wrong_name.write_text(digest + '  ' + archive.name + '\n')
            with self.assertRaises(ValueError):
                harness.read_release_archive(archive, wrong_name, tag=TAG, expected_commit=self.commit)

    def test_actual_tagged_builder_archive_identity_readback(self):
        raw, digest, identity = harness.read_release_archive(
            self.archive, self.checksum, tag=TAG, expected_commit=self.commit)
        self.assertEqual(digest, hashlib.sha256(raw).hexdigest())
        self.assertEqual(identity, {
            'schema_version': 2, 'product': 'wildstone-foundation', 'version': '0.1.0-alpha.1',
            'tag': TAG, 'source_commit': self.commit, 'scope': 'basic-native-setup',
            'manifest_sha256': identity['manifest_sha256'],
        })
        self.assertRegex(identity['manifest_sha256'], r'^[a-f0-9]{64}$')
