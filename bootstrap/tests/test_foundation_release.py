"""Local disposable Git fixtures only; never tag the project repository."""
import hashlib
import json
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest

from bootstrap import build_release


class FoundationReleaseTests(unittest.TestCase):
    tag = 'foundation-v0.1.0-alpha.1'
    version = '0.1.0-alpha.1'

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.source = self.base / 'source'
        self.source.mkdir()
        repo = Path(__file__).resolve().parents[2]
        for name in build_release.PAYLOAD:
            target = self.source / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes((repo / name).read_bytes())
        self.git('init', '-b', 'main')
        self.git('add', '.')
        self.git('commit', '-m', 'Public fixture')
        self.commit = self.git('rev-parse', 'HEAD')
        self.git('tag', '-a', self.tag, '-m', 'Fixture alpha')

    def git(self, *args):
        return subprocess.run(['git', '-c', 'user.name=Fixture',
                               '-c', 'user.email=fixture@example.invalid', *args],
                              cwd=self.source, check=True, capture_output=True,
                              text=True, timeout=20).stdout.strip()

    def build(self, output='out', **kwargs):
        return build_release.build_foundation_alpha(
            self.source, self.base / output, kwargs.get('tag', self.tag),
            kwargs.get('expected_commit', self.commit))

    def test_alpha_archive_is_derived_from_peeled_commit_not_worktree(self):
        original = (self.source / 'LICENSE').read_bytes()
        (self.source / 'LICENSE').write_text('later main commit')
        self.git('commit', '-am', 'Later merged main fixture')
        (self.source / 'LICENSE').write_text('uncommitted public change')
        archive = self.build()
        self.assertEqual(archive.name, 'wildstone-foundation-' + self.version + '.tar.gz')
        with tarfile.open(archive) as stream:
            prefix = 'wildstone-foundation-' + self.version + '/'
            content = {m.name.removeprefix(prefix): stream.extractfile(m).read()
                       for m in stream.getmembers()}
            self.assertEqual(set(content), set(build_release.PAYLOAD) | {'MANIFEST.json', 'SHA256SUMS'})
            self.assertEqual(content['LICENSE'], original)
            manifest = json.loads(content['MANIFEST.json'])
            self.assertEqual(manifest, {
                'schema_version': 2, 'product': 'wildstone-foundation',
                'version': self.version, 'tag': self.tag, 'source_commit': self.commit,
                'scope': 'basic-native-setup',
                'files': {n: {'size': len(content[n]), 'sha256': hashlib.sha256(content[n]).hexdigest()}
                          for n in build_release.PAYLOAD}})
        second = self.build('again')
        self.assertEqual(archive.read_bytes(), second.read_bytes())
        self.assertEqual(archive.with_name(archive.name + '.sha256').read_text(),
                         hashlib.sha256(archive.read_bytes()).hexdigest() + '  ' + archive.name + '\n')
        lightweight = 'foundation-v0.1.0-alpha.9'
        self.git('tag', lightweight, self.commit)
        with tarfile.open(self.build('lightweight', tag=lightweight)) as stream:
            raw = stream.extractfile('wildstone-foundation-0.1.0-alpha.9/MANIFEST.json').read()
            self.assertEqual(json.loads(raw)['source_commit'], self.commit)

    def test_extracted_alpha_boot_plan_runs_without_checkout(self):
        archive = self.build()
        extracted = self.base / 'extracted'
        with tarfile.open(archive) as stream:
            stream.extractall(extracted, filter='data')
        bundle = extracted / ('wildstone-foundation-' + self.version)
        result = subprocess.run([
            '/usr/bin/python3', '-I', '-B', '-c',
            'import sys,json; sys.path.insert(0,"."); from bootstrap import boot_install; '
            'from pathlib import Path; print(json.dumps(boot_install.plan(Path.cwd())))'],
            cwd=bundle, env={'PATH': '', 'PYTHONPATH': '/nonexistent'},
            capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        plan = json.loads(result.stdout)
        self.assertEqual(plan['status'], 'planned-not-installed')
        self.assertEqual(set(plan['files']), set(build_release.PAYLOAD) | {'MANIFEST.json', 'SHA256SUMS'})
        self.assertIn('/' + self.version + '-', plan['release'])
        self.assertEqual(list(bundle.rglob('__pycache__')), [])

    def test_tagged_payload_safeguards_and_output_boundaries(self):
        for index, fault in enumerate(('private', 'symlink', 'oversize', 'missing')):
            with self.subTest(fault=fault):
                path = self.source / 'LICENSE'
                original = path.read_bytes()
                path.unlink()
                if fault == 'private':
                    path.write_bytes(b'-----BEGIN ' + b'PRIVATE KEY-----')
                elif fault == 'symlink':
                    path.symlink_to('bootstrap/install.py')
                elif fault == 'oversize':
                    path.write_bytes(b'x' * (1024 * 1024 + 1))
                self.git('add', '-A')
                self.git('commit', '-m', 'Fault fixture ' + fault)
                sha = self.git('rev-parse', 'HEAD')
                tag = 'foundation-v0.1.0-alpha.' + str(10 + index)
                self.git('tag', tag)
                with self.assertRaises(ValueError):
                    self.build(fault, tag=tag, expected_commit=sha)
                self.assertFalse((self.base / fault).exists())
                if path.is_symlink() or path.exists():
                    path.unlink()
                path.write_bytes(original)
        for target in (self.source / 'out', self.base, self.base / 'absent/out'):
            with self.subTest(target=target):
                with self.assertRaises(ValueError):
                    build_release.build_foundation_alpha(self.source, target, self.tag, self.commit)
        self.assertFalse((self.source / 'out').exists())

    def test_explicit_cli_selects_alpha_and_refuses_mixed_development_inputs(self):
        script = self.source / 'bootstrap/build_release.py'
        script.write_bytes((Path(__file__).resolve().parents[1] / 'build_release.py').read_bytes())
        args = ['/usr/bin/python3', str(script), '--mode', 'foundation-alpha',
                '--tag', self.tag, '--expected-commit', self.commit]
        result = subprocess.run([*args, '--output', str(self.base / 'cli')],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(Path(result.stdout.strip()).name,
                         'wildstone-foundation-' + self.version + '.tar.gz')
        for extra in (['--version', '0.1.0-dev.1'], ['--expected-commit', 'bad']):
            with self.subTest(extra=extra):
                result = subprocess.run([*args, *extra, '--output', str(self.base / 'invalid-cli')],
                                        capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode, 2)
                self.assertNotIn('Traceback', result.stderr)
                self.assertFalse((self.base / 'invalid-cli').exists())

    def test_source_identity_refuses_before_output_effects(self):
        for index, (tag, sha) in enumerate(((self.tag, '0' * 40), (self.tag, self.commit[:12]),
                         (self.tag, self.commit.upper()), (self.tag, None),
                         ('v0.1.0-alpha.1', self.commit),
                         ('foundation-v0.1.0-dev.1', self.commit),
                         ('foundation-v0.1.0-alpha.1\n', self.commit),
                         ('foundation-v0.1.0-alpha.2', self.commit))):
            with self.subTest(tag=tag, sha=sha):
                output = 'invalid-' + str(index)
                with self.assertRaises(ValueError):
                    self.build(output, tag=tag, expected_commit=sha)
                self.assertFalse((self.base / output).exists())
        self.git('branch', '-m', 'not-main')
        with self.assertRaises(ValueError):
            self.build()
        self.assertFalse((self.base / 'out').exists())
        self.git('branch', '-m', 'main')
        self.git('checkout', '-b', 'unmerged')
        (self.source / 'LICENSE').write_text('unmerged')
        self.git('commit', '-am', 'Unmerged fixture')
        other = self.git('rev-parse', 'HEAD')
        self.git('tag', 'foundation-v0.1.0-alpha.2')
        with self.assertRaises(ValueError):
            self.build(tag='foundation-v0.1.0-alpha.2', expected_commit=other)
        self.assertFalse((self.base / 'out').exists())


if __name__ == '__main__':
    unittest.main()
