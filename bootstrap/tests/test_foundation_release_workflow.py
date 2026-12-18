"""Offline workflow script fixtures; never invoke a VM or a release API."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import textwrap
import re

WORKFLOW = Path(__file__).resolve().parents[2] / '.github/workflows/e2e.yml'


def step(name):
    """Extract this workflow's bounded step syntax without CI dependencies.

    A separate optional PyYAML check validates the entire document. This helper
    deliberately handles only the scalar/literal-map subset used by these steps.
    """
    block = WORKFLOW.read_text().split('      - name: ' + name + '\n', 1)[1]
    block = block.split('\n      - ', 1)[0]
    result = {}
    lines = block.splitlines()
    for index, line in enumerate(lines):
        match = re.fullmatch(r'        ([a-z-]+):(?: (.*))?', line)
        if not match:
            continue
        key, value = match.groups()
        if value == '|':
            body = []
            for following in lines[index + 1:]:
                if following and not following.startswith('          '):
                    break
                body.append(following)
            result[key] = textwrap.dedent('\n'.join(body)).rstrip() + '\n'
        elif value is not None:
            result[key] = value
        else:
            mapping = {}
            for subindex in range(index + 1, len(lines)):
                following = lines[subindex]
                if following and not following.startswith('          '):
                    break
                sub = re.fullmatch(r'          ([A-Za-z0-9_-]+): (.*)', following)
                if sub:
                    subkey, subvalue = sub.groups()
                    if subvalue == '|':
                        body = []
                        for literal in lines[subindex + 1:]:
                            if literal and not literal.startswith('            '):
                                break
                            body.append(literal)
                        subvalue = textwrap.dedent('\n'.join(body)).rstrip() + '\n'
                    mapping[subkey] = subvalue
            result[key] = mapping
    return result


class FoundationWorkflowTests(unittest.TestCase):
    def test_absent_and_malformed_reports_never_export_private_state(self):
        import json
        script = step('Export sanitized verdict')['run']
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'acceptance').mkdir()
            env = dict(os.environ, TMPDIR=str(root))
            result = subprocess.run(['bash', '-c', script], env=env, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads((root / 'evidence/report.json').read_text()),
                             {'status': 'NO-REPORT', 'stage': 'not-reported'})
            for raw in ('REPLACED-private-content', '["REPLACED-private-content"]',
                        '{"status": ["REPLACED-private-content"]}'):
                (root / 'acceptance/report.json').write_text(raw)
                result = subprocess.run(['bash', '-c', script], env=env, capture_output=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn(b'Traceback', result.stderr)
                self.assertNotIn(b'REPLACED-private-content', result.stdout + result.stderr)

    def test_read_only_tokens_and_exclusive_build_branch_guards(self):
        text = WORKFLOW.read_text()
        installer = text.split('  installer-acceptance:\n', 1)[1]
        self.assertIn('persist-credentials: false', installer)
        self.assertEqual(installer.count('GH_TOKEN:'), 1)
        for forbidden in ('contents: write', 'gh release create', 'gh release upload',
                          'gh auth ', '--clobber', 'secrets.', 'self-hosted'):
            self.assertNotIn(forbidden, installer)
        self.assertEqual(step('Build development archive')['if'], "${{ inputs.foundation_tag == '' }}")
        self.assertEqual(step('Build exact tagged foundation candidate')['if'],
                         "${{ inputs.foundation_tag != '' && !inputs.published_mode }}")
        for job in ('smoke-local', 'engine-local', 'installer-acceptance'):
            block = text.split('  ' + job + ':\n', 1)[1].split('    steps:', 1)[0]
            self.assertIn('needs: validate-inputs', block)

    def test_operator_docs_distinguish_dev_alpha_and_required_verification(self):
        root = WORKFLOW.parents[2]
        operator = (root / 'bootstrap/OPERATOR.md').read_text()
        for token in ('foundation-v0.1.0-alpha.1', 'gh release download',
                      'sha256sum --check', 'tar -xzf', 'python3 -B -m bootstrap.install --plan',
                      'sudo python3 -B -m bootstrap.install --setup', 'published acceptance',
                      'development', 'account setup PENDING'):
            self.assertIn(token, operator)
        boot = (root / 'bootstrap/BOOT.md').read_text()
        self.assertIn('python3 -I -B', boot)
        vm = (root / 'bootstrap/tests/INSTALLER-VM.md').read_text()
        for token in ('accepted_candidate_sha256', 'latest=false', 'foundation-candidate-',
                      'published_mode', 'same bytes', 'not release acceptance'):
            self.assertIn(token, vm)

    def test_closed_report_export_compares_identity_and_digest_and_gates_public_assets(self):
        import hashlib
        import json
        export = step('Export sanitized verdict')
        self.assertEqual(export['id'], 'verdict')
        upload = step('Retain accepted public candidate')
        self.assertIn('success()', upload['if'])
        self.assertIn('steps.verdict.outputs.candidate_accepted', upload['if'])
        self.assertIn('!inputs.published_mode', upload['if'])
        self.assertEqual(upload['with']['path'].splitlines(), [
            '${{ env.INSTALLER_ARCHIVE }}', '${{ env.INSTALLER_ARCHIVE }}.sha256',
            '${{ env.TMPDIR }}/evidence/report.json', '${{ env.TMPDIR }}/evidence/provenance.json'])
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'acceptance').mkdir()
            archive = root / 'wildstone-foundation-0.1.0-alpha.1.tar.gz'
            archive.write_bytes(b'fixture')
            digest = hashlib.sha256(archive.read_bytes()).hexdigest()
            Path(str(archive) + '.sha256').write_text(digest + '  ' + archive.name + '\n')
            identity = dict(schema_version=2, product='wildstone-foundation', version='0.1.0-alpha.1',
                            tag='foundation-v0.1.0-alpha.1', source_commit='b' * 40, scope='basic-native-setup')
            base = dict(status='PASS', stage='one-reboot', accelerator='kvm', archive_sha256=digest,
                        image_sha256='c' * 64, driver_sha256='d' * 64, cleanup_verified=True,
                        reboot_verified=True, release_identity=identity, expected_archive_sha256=None,
                        unknown='REPLACED-private-value', before={'secret': 'REPLACED-private-value'})
            for changed, published, accepted, valid, retained in [
                    ({}, 'false', '', True, True),
                    ({'status': 'FAIL', 'reboot_verified': False}, 'false', '', True, False),
                    ({'cleanup_verified': False}, 'false', '', False, False),
                    ({'release_identity': identity | {'source_commit': 'e' * 40}}, 'false', '', False, False),
                    ({'archive_sha256': 'f' * 64}, 'false', '', False, False),
                    ({'expected_archive_sha256': digest}, 'true', digest, True, False),
                    ({'expected_archive_sha256': 'a' * 64}, 'true', digest, False, False),
                    ({'stage': 'REPLACED-private-value'}, 'false', '', False, False)]:
                (root / 'acceptance/report.json').write_text(json.dumps(base | changed))
                output = root / 'output'
                output.write_text('')
                env = dict(os.environ, TMPDIR=str(root), INSTALLER_ARCHIVE=str(archive),
                           FOUNDATION_TAG=identity['tag'], GITHUB_SHA=identity['source_commit'],
                           PUBLISHED_MODE=published, ACCEPTED_CANDIDATE_SHA256=accepted,
                           GITHUB_OUTPUT=str(output), GITHUB_REPOSITORY='example/repository',
                           GITHUB_RUN_ID='12', GITHUB_RUN_ATTEMPT='1')
                result = subprocess.run(['bash', '-c', export['run']], env=env, capture_output=True)
                self.assertEqual(result.returncode == 0, valid, result.stderr)
                self.assertEqual('candidate_accepted=true' in output.read_text(), retained)
                self.assertNotIn(b'REPLACED-private-value', result.stdout + result.stderr)
                if valid:
                    safe = (root / 'evidence/report.json').read_text()
                    self.assertNotIn('REPLACED-private-value', safe)
                    self.assertEqual(json.loads(safe)['release_identity'], identity)
                    provenance = json.loads((root / 'evidence/provenance.json').read_text())
                    self.assertEqual(provenance['archive_sha256'], digest)
                    self.assertEqual(provenance['accepted_candidate_sha256'], accepted or None)
                    self.assertEqual(provenance['sidecar_sha256'], hashlib.sha256(Path(str(archive) + '.sha256').read_bytes()).hexdigest())

    def test_harness_arguments_preserve_development_and_pin_both_alpha_modes(self):
        script = step('Accept extracted installer including boot gate and reboot')['run']
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'source').mkdir()
            (root / 'evidence').mkdir()
            archive = root / 'fixture.tar.gz'
            archive.write_bytes(b'fixture')
            binary = root / 'bin'
            binary.mkdir()
            runner = binary / 'python3'
            runner.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$TMPDIR/argv"\n')
            runner.chmod(0o755)
            for tag, published, digest in [('', 'false', ''),
                    ('foundation-v0.1.0-alpha.1', 'false', ''),
                    ('foundation-v0.1.0-alpha.1', 'true', 'a' * 64)]:
                env = dict(os.environ, TMPDIR=str(root), FOUNDATION_TAG=tag,
                           PUBLISHED_MODE=published, ACCEPTED_CANDIDATE_SHA256=digest,
                           GITHUB_SHA='b' * 40, INSTALLER_ARCHIVE=str(archive),
                           PATH=str(binary) + os.pathsep + os.environ['PATH'])
                result = subprocess.run(['bash', '-c', script], env=env, capture_output=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                argv = (root / 'argv').read_text().splitlines()
                self.assertIn('--require-kvm', argv)
                self.assertNotIn('--baseline-only', argv)
                self.assertEqual('--tag' in argv, bool(tag))
                self.assertEqual('--expected-archive-sha256' in argv, published == 'true')
                if tag:
                    self.assertEqual(argv[argv.index('--tag') + 1], tag)
                    self.assertEqual(argv[argv.index('--expected-commit') + 1], 'b' * 40)
                if digest:
                    self.assertEqual(argv[argv.index('--expected-archive-sha256') + 1], digest)

    def test_published_download_exact_names_and_release_selection_without_rebuild(self):
        download = step('Download exact published foundation assets')
        self.assertEqual(download['if'], '${{ inputs.published_mode }}')
        self.assertEqual(download['env']['GH_TOKEN'], '${{ github.token }}')
        script = download['run']
        self.assertNotIn('build_release', script)
        self.assertIn('gh release view "$FOUNDATION_TAG"', script)
        self.assertIn('gh release download "$FOUNDATION_TAG"', script)
        self.assertIn('--pattern "$filename" --pattern "$filename.sha256"', script)
        self.assertNotIn('--clobber', script)
        import json
        import shutil
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            binary = root / 'bin'
            binary.mkdir()
            gh = binary / 'gh'
            gh.write_text('#!/usr/bin/env python3\nimport json, os, pathlib, sys\n'
                          'with open(os.environ["CALLS"], "a") as f: f.write(json.dumps(sys.argv[1:])+"\\n")\n'
                          'if sys.argv[1:3] == ["release", "view"]: print(os.environ["RELEASE_JSON"])\n'
                          'elif sys.argv[1] == "api": print(os.environ["LATEST_TAG"])\n'
                          'elif sys.argv[1:3] == ["release", "download"]:\n'
                          ' d=pathlib.Path(sys.argv[sys.argv.index("--dir")+1]); d.mkdir(exist_ok=True)\n'
                          ' for i, x in enumerate(sys.argv):\n'
                          '  if x == "--pattern": (d/sys.argv[i+1]).write_bytes(b"fixture")\n'
                          'else: sys.exit(90)\n')
            gh.chmod(0o755)
            scratch = root / 'scratch'
            scratch.mkdir()
            (scratch / 'evidence').mkdir()
            filename = 'wildstone-foundation-0.1.0-alpha.1.tar.gz'
            release = {'tagName': 'foundation-v0.1.0-alpha.1', 'isPrerelease': True,
                       'isDraft': False, 'assets': [{'name': filename}, {'name': filename + '.sha256'}]}
            for changed, latest, valid in [({}, 'v0.1.13-alpha', True),
                    ({'tagName': 'foundation-v0.1.0-alpha.2'}, 'v0.1.13-alpha', False),
                    ({'isPrerelease': False}, 'v0.1.13-alpha', False),
                    ({'isDraft': True}, 'v0.1.13-alpha', False),
                    ({'assets': []}, 'v0.1.13-alpha', False),
                    ({}, 'foundation-v0.1.0-alpha.1', False)]:
                shutil.rmtree(scratch / 'download', ignore_errors=True)
                calls = root / 'calls'
                calls.write_text('')
                env = dict(os.environ, PATH=str(binary) + os.pathsep + os.environ['PATH'],
                           CALLS=str(calls), TMPDIR=str(scratch), FOUNDATION_TAG=release['tagName'],
                           GITHUB_REPOSITORY='example/repository', GITHUB_ENV=str(root / 'env'),
                           LATEST_TAG=latest, RELEASE_JSON=json.dumps(release | changed))
                result = subprocess.run(['bash', '-c', script], env=env, capture_output=True)
                self.assertEqual(result.returncode == 0, valid, result.stderr)
                recorded = [json.loads(line) for line in calls.read_text().splitlines()]
                self.assertEqual(any(c[:2] == ['release', 'download'] for c in recorded), valid)
                if valid:
                    self.assertEqual({p.name for p in (scratch / 'download').iterdir()}, {filename, filename + '.sha256'})

    def test_candidate_build_uses_isolated_merged_main_and_explicit_builder(self):
        candidate = step('Build exact tagged foundation candidate')
        self.assertIn("inputs.foundation_tag != '' && !inputs.published_mode", candidate['if'])
        script = candidate['run']
        self.assertIn('--mode foundation-alpha', script)
        self.assertIn('--tag "$FOUNDATION_TAG" --expected-commit "$GITHUB_SHA"', script)
        self.assertIn('refs/remotes/origin/main', script)
        self.assertIn('refs/heads/main', script)
        self.assertNotIn('git tag ', script)
        from bootstrap.build_release import PAYLOAD
        import shutil
        import tarfile
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / 'repository'
            repo.mkdir()
            for name in set(PAYLOAD) | {'bootstrap/build_release.py'}:
                target = repo / name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(WORKFLOW.parents[2] / name, target)
            def git(*args):
                return subprocess.check_output(['git', *args], cwd=repo, stderr=subprocess.DEVNULL).decode().strip()
            git('init', '-b', 'main')
            git('add', '.')
            git('-c', 'user.name=Wildstone Development', '-c', 'user.email=development@example.invalid', 'commit', '-m', 'fixture')
            commit = git('rev-parse', 'HEAD')
            tag = 'foundation-v0.1.0-alpha.1'
            git('tag', tag)
            git('checkout', '-b', 'future')
            git('-c', 'user.name=Wildstone Development', '-c', 'user.email=development@example.invalid',
                'commit', '--allow-empty', '-m', 'later main')
            git('update-ref', 'refs/remotes/origin/main', git('rev-parse', 'HEAD'))
            git('checkout', '--detach', commit)
            git('branch', '-D', 'main', 'future')
            scratch = root / 'scratch'
            scratch.mkdir(mode=0o700)
            output = root / 'env'
            env = dict(os.environ, TMPDIR=str(scratch), FOUNDATION_TAG=tag, GITHUB_SHA=commit, GITHUB_ENV=str(output))
            result = subprocess.run(['bash', '-c', script], cwd=repo, env=env, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            archive = Path(output.read_text().strip().split('=', 1)[1])
            self.assertEqual(archive.name, 'wildstone-foundation-0.1.0-alpha.1.tar.gz')
            with tarfile.open(archive) as bundle:
                import json
                manifest = json.load(bundle.extractfile('wildstone-foundation-0.1.0-alpha.1/MANIFEST.json'))
            self.assertEqual(manifest['source_commit'], commit)
            self.assertEqual(manifest['tag'], tag)
            self.assertEqual(git('rev-parse', 'HEAD'), commit)
            self.assertNotEqual(subprocess.run(['git', 'show-ref', '--verify', 'refs/heads/main'], cwd=repo, capture_output=True).returncode, 0)

    def test_alpha_source_anchor_uses_peeled_tag_and_current_merged_main(self):
        script = step('Anchor exact merged foundation tag')['run']
        self.assertIn('--unshallow', script)
        self.assertIn('refs/heads/main:refs/remotes/origin/main', script)
        self.assertIn('refs/tags/$FOUNDATION_TAG^{commit}', script)
        self.assertIn('merge-base --is-ancestor', script)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            upstream, local = root / 'upstream', root / 'local'
            def git(*args, cwd=upstream):
                return subprocess.check_output(['git', *args], cwd=cwd, stderr=subprocess.DEVNULL).decode().strip()
            upstream.mkdir()
            git('init', '-b', 'main')
            git('-c', 'user.name=Wildstone Development', '-c', 'user.email=development@example.invalid',
                'commit', '--allow-empty', '-m', 'fixture')
            commit = git('rev-parse', 'HEAD')
            tag = 'foundation-v0.1.0-alpha.1'
            git('-c', 'user.name=Wildstone Development', '-c', 'user.email=development@example.invalid',
                'tag', '-a', tag, '-m', 'fixture')
            git('clone', '--depth', '1', '--no-local', str(upstream), str(local), cwd=root)
            self.assertEqual(git('rev-parse', '--is-shallow-repository', cwd=local), 'true')
            env = dict(os.environ, FOUNDATION_TAG=tag, GITHUB_SHA=commit)
            result = subprocess.run(['bash', '-c', script], cwd=local, env=env, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(git('rev-parse', '--is-shallow-repository', cwd=local), 'false')
            self.assertEqual(git('rev-parse', 'HEAD', cwd=local), commit)
            env['GITHUB_SHA'] = '0' * 40
            self.assertNotEqual(subprocess.run(['bash', '-c', script], cwd=local, env=env, capture_output=True).returncode, 0)
            git('checkout', '--orphan', 'unmerged')
            git('-c', 'user.name=Wildstone Development', '-c', 'user.email=development@example.invalid',
                'commit', '--allow-empty', '-m', 'unmerged')
            git('tag', 'foundation-v0.1.0-alpha.2')
            env.update(FOUNDATION_TAG='foundation-v0.1.0-alpha.2', GITHUB_SHA=git('rev-parse', 'HEAD'))
            git('fetch', 'origin', 'unmerged', cwd=local)
            git('checkout', '--detach', 'FETCH_HEAD', cwd=local)
            self.assertNotEqual(subprocess.run(['bash', '-c', script], cwd=local, env=env, capture_output=True).returncode, 0)

    def test_manual_input_validation_is_closed_and_shell_safe(self):
        text = WORKFLOW.read_text()
        self.assertIn("foundation_tag:\n        description:", text)
        self.assertRegex(text, r"foundation_tag:[\s\S]*?default: ''")
        self.assertRegex(text, r'published_mode:[\s\S]*?default: false')
        self.assertRegex(text, r"accepted_candidate_sha256:[\s\S]*?default: ''")
        validation = step('Validate manual release inputs')
        self.assertIn('INSTALLER_ONLY', validation['env'])
        with tempfile.TemporaryDirectory() as directory:
            for tag, published, digest, installer, valid in [
                ('', 'false', '', 'false', True),
                ('foundation-v0.1.0-alpha.1', 'false', '', 'true', True),
                ('foundation-v0.1.0-alpha.1', 'true', 'a' * 64, 'true', True),
                ('foundation-v0.1.0-alpha.1', 'false', '', 'false', False),
                ('foundation-v0.1.0-alpha.1', 'true', '', 'true', False),
                ('', 'true', 'a' * 64, 'true', False),
                ('foundation-v1.2.3-alpha.4\necho bad', 'false', '', 'true', False),
                ('$(touch unwanted)', 'false', '', 'true', False),
                ('foundation-v1.2.3-alpha.x', 'false', '', 'true', False),
                ('', 'false', 'a' * 64, 'true', False),
            ]:
                env = dict(os.environ, FOUNDATION_TAG=tag, PUBLISHED_MODE=published,
                           ACCEPTED_CANDIDATE_SHA256=digest, INSTALLER_ONLY=installer)
                result = subprocess.run(['bash', '-c', validation['run']], env=env,
                                        cwd=directory, capture_output=True)
                self.assertEqual(result.returncode == 0, valid, (tag, result.stderr))
            self.assertFalse((Path(directory) / 'unwanted').exists())
        self.assertNotRegex(text, r'run: \|\n(?:          .*\n)*          .*\$\{\{ inputs\.')

    def test_all_embedded_shell_parses(self):
        text = WORKFLOW.read_text()
        for body in text.split('        run: |\n')[1:]:
            lines = []
            for line in body.splitlines():
                if line and not line.startswith('          '):
                    break
                lines.append(line)
            script = textwrap.dedent('\n'.join(lines))
            self.assertNotIn('${{', script)
            result = subprocess.run(['bash', '-n'], input=script, text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_yaml_document_matches_dependency_free_script_extraction(self):
        try:
            import yaml
        except ImportError:
            self.skipTest('Optional full YAML parse: install PyYAML==6.0.3; shell fixtures still execute')
        document = yaml.safe_load(WORKFLOW.read_text())
        self.assertEqual(document['permissions'], {'contents': 'read'})
        self.assertEqual(set(document.get('on', document.get(True))), {'workflow_dispatch'})
        for job in document['jobs'].values():
            for item in job['steps']:
                if 'name' in item:
                    for key in ('run', 'if', 'id'):
                        if key in item:
                            self.assertEqual(step(item['name'])[key], item[key], item['name'])


if __name__ == '__main__':
    unittest.main()
