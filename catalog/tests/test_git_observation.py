"""Real isolated Git evidence, never publication preparation."""
import dataclasses
import hashlib
import json
import os
import shutil
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from catalog import git_observation as observation
from catalog.tests import test_publication_git as git_tests
from catalog.tests.test_publication import HOST_ID, SERVICE_ID


class GitObservationTests(unittest.TestCase):
    def setUp(self):
        self.helper = git_tests.PublicationGitTests()
        self.helper.setUp()
        self.addCleanup(self.helper.tearDown)
        self.fixture = self.helper.fixture
        self.request = self.helper._managed_request()
        self.hosts = self.fixture.root / 'hosts.json'
        self.hosts.write_text(json.dumps({'schema_version': 1, 'hosts': {HOST_ID: ['render-project']}}))
        self.kwargs = dict(repository_root=str(self.fixture.repo),
            catalog_path=str(self.request.catalog_path), catalog_source_root=str(self.request.catalog_source_root),
            known_hosts_path=str(self.hosts), transaction_root=str(self.fixture.transactions),
            project_name='render-project', service_id=SERVICE_ID, observing_host=HOST_ID)

    def observe(self, **changes):
        return observation.observe_project(**dict(self.kwargs, **changes))

    def install(self):
        destination = self.fixture.repo / 'projects/render-project'
        shutil.copytree(self.fixture.source, destination)
        self.fixture._git('add', 'projects')
        self.fixture._git('commit', '-qm', 'project')
        return destination

    def repository_snapshot(self):
        return {str(p.relative_to(self.fixture.repo)): (p.stat().st_mode, p.read_bytes())
                for p in self.fixture.repo.rglob('*') if p.is_file()}

    def index_metadata_snapshot(self):
        git_dir = self.fixture.repo / '.git'
        files = (git_dir / 'index', *sorted(git_dir.glob('sharedindex.*')))
        result = {}
        for path in files:
            content = path.read_bytes()
            info = path.stat(follow_symlinks=False)
            result[path.name] = (content, info.st_mode, info.st_mtime_ns, info.st_ctime_ns)
        return result

    def test_split_index_refuses_before_consumers_and_preserves_index_metadata(self):
        self.install()
        self.fixture._git('update-index', '--split-index')
        shared = tuple((self.fixture.repo / '.git').glob('sharedindex.*'))
        self.assertTrue(shared)
        original = observation.custody._run_git_process
        for configured in ('true', 'false'):
            with self.subTest(core_split_index=configured):
                self.fixture._git('config', 'core.splitIndex', configured)
                for path in shared:
                    os.utime(path, ns=(1, 1))
                before = self.index_metadata_snapshot()
                consumers = []
                def record(command, *args, **kwargs):
                    if 'ls-files' in command:
                        consumers.append('ls-files')
                    return original(command, *args, **kwargs)
                refused = False
                with mock.patch.object(observation.custody, '_run_git_process', side_effect=record):
                    try:
                        self.observe()
                    except observation.ObservationError:
                        refused = True
                with self.subTest(check='metadata'):
                    self.assertTrue(before == self.index_metadata_snapshot(), 'index metadata changed')
                with self.subTest(check='refusal'):
                    self.assertTrue(refused, 'actual split index must refuse even when config says false')
                with self.subTest(check='consumers'):
                    self.assertEqual(consumers, [], 'an index consumer ran before split-index refusal')

    def prepare_split_index_race(self):
        self.install()
        index = self.fixture.repo / '.git/index'
        ordinary = index.read_bytes()
        self.fixture._git('update-index', '--split-index')
        split = index.read_bytes()
        # Fixture setup only: restore the exact saved ordinary bytes; the
        # production observer never repairs/converts an index or invokes a writer.
        index.write_bytes(ordinary)
        for path in (self.fixture.repo / '.git').glob('sharedindex.*'):
            os.utime(path, ns=(1, 1))
        return index, split

    def test_final_index_read_replacement_refuses_at_the_same_observation_boundary(self):
        index, split = self.prepare_split_index_race()
        replacement = self.fixture.root / 'replacement-index'
        replacement.write_bytes(split)
        replacement.chmod(0o600)
        original = observation._read_file
        reads = 0
        swapped = False
        after_swap = None
        def replace_after_read(root_fd, path, budget):
            nonlocal reads, swapped, after_swap
            result = original(root_fd, path, budget)
            if path == 'index':
                reads += 1
                if reads == 4:
                    os.replace(replacement, index)
                    swapped = True
                    after_swap = self.index_metadata_snapshot()
            return result
        with mock.patch.object(observation, '_read_file', side_effect=replace_after_read):
            with self.assertRaises(observation.ObservationError):
                self.observe()
        self.assertTrue(swapped, 'the final content-read boundary was not exercised')
        self.assertTrue(after_swap == self.index_metadata_snapshot(), 'observer changed the swapped split index')

    def test_ordinary_index_with_unreferenced_shared_files_and_link_path_is_read_only(self):
        self.install()
        (self.fixture.repo / 'link').write_bytes(b'not an index extension\n')
        self.fixture._git('add', 'link'); self.fixture._git('commit', '-qm', 'ordinary link path')
        index = self.fixture.repo / '.git/index'
        ordinary = index.read_bytes()
        self.fixture._git('update-index', '--split-index')
        index.write_bytes(ordinary)
        self.fixture._git('config', 'core.splitIndex', 'true')
        for path in (self.fixture.repo / '.git').glob('sharedindex.*'):
            os.utime(path, ns=(1, 1))
        before = self.index_metadata_snapshot()
        self.assertIn(b'link', ordinary)
        result = self.observe()
        self.assertEqual(result.state, 'managed')
        self.assertTrue(result.index_clean and result.worktree_clean)
        self.assertTrue(before == self.index_metadata_snapshot())

    def test_real_v3_and_sha256_ordinary_indexes_remain_supported(self):
        self.install()
        self.fixture._git('update-index', '--skip-worktree', 'README')
        self.assertEqual(int.from_bytes((self.fixture.repo / '.git/index').read_bytes()[4:8], 'big'), 3)
        before = self.index_metadata_snapshot()
        self.assertEqual(self.observe().state, 'managed')
        self.assertTrue(before == self.index_metadata_snapshot())
        # A separate real object-format initialization, never synthetic positive evidence.
        shutil.rmtree(self.fixture.repo / '.git')
        self.fixture._git('init', '-q', '--object-format=sha256', '-b', 'main')
        self.fixture._git('config', 'user.name', 'Qualification')
        self.fixture._git('config', 'user.email', 'fixture@example.invalid')
        self.fixture._git('add', 'README', 'projects'); self.fixture._git('commit', '-qm', 'sha256 project')
        before = self.index_metadata_snapshot()
        result = self.observe()
        self.assertEqual(result.state, 'managed')
        self.assertEqual(len(result.head), 64)
        self.assertTrue(before == self.index_metadata_snapshot())

    def test_swapped_split_index_at_git_launch_never_reaches_the_child(self):
        index, split = self.prepare_split_index_race()
        ordinary = index.read_bytes()
        original = subprocess.Popen
        for change in ('replace', 'rewrite', 'rewrite-restore'):
            with self.subTest(change=change):
                index.write_bytes(ordinary)
                triggered = False
                after_change = None
                def swap_at_launch(command, **kwargs):
                    nonlocal triggered, after_change
                    if 'ls-files' in command and not triggered:
                        if change == 'replace':
                            candidate = self.fixture.root / 'split-replacement'
                            candidate.write_bytes(split); candidate.chmod(0o600)
                            os.replace(candidate, index)
                        else:
                            index.write_bytes(split)
                            if change == 'rewrite-restore':
                                index.write_bytes(ordinary)
                        triggered = True
                        after_change = self.index_metadata_snapshot()
                        sealed = kwargs['env']['GIT_INDEX_FILE']
                        descriptor = int(sealed.rsplit('/', 1)[1])
                        self.assertIn(descriptor, kwargs['pass_fds'])
                        self.assertEqual(os.pread(descriptor, len(ordinary) + 1, 0), ordinary)
                        self.assertEqual(observation.fcntl.fcntl(descriptor, observation._F_GET_SEALS)
                            & observation._INDEX_SEALS, observation._INDEX_SEALS)
                    return original(command, **kwargs)
                with mock.patch.object(observation.custody.subprocess, 'Popen', side_effect=swap_at_launch):
                    with self.assertRaises(observation.ObservationError):
                        self.observe()
                self.assertTrue(triggered, 'actual child-launch race was not exercised')
                self.assertTrue(after_change == self.index_metadata_snapshot(), 'Git touched the swapped/shared index')

    def test_observer_arcane_transport_rechecks_index_before_its_consumers(self):
        index, split = self.prepare_split_index_race()
        original_report = observation.ownership.build_report
        original_process = observation.custody._run_git_process
        in_report = False
        observed = None
        consumers = []
        def enter_arcane(*args, **kwargs):
            nonlocal in_report, observed
            index.write_bytes(split)
            in_report = True
            observed = self.index_metadata_snapshot()
            return original_report(*args, **kwargs)
        def record(command, *args, **kwargs):
            if in_report and 'ls-files' in command:
                consumers.append('ls-files')
            return original_process(command, *args, **kwargs)
        with mock.patch.object(observation.ownership, 'build_report', side_effect=enter_arcane), \
                mock.patch.object(observation.custody, '_run_git_process', side_effect=record):
            with self.assertRaises(observation.ObservationError):
                self.observe()
        self.assertTrue(in_report)
        self.assertEqual(consumers, [])
        self.assertTrue(observed == self.index_metadata_snapshot())

    def test_malformed_unsupported_and_oversized_indexes_refuse_before_git_without_leaks(self):
        self.install()
        path = self.fixture.repo / '.git/index'
        ordinary = path.read_bytes()
        def checksummed(body):
            return body + hashlib.sha1(body).digest()
        header = b'DIRC' + (2).to_bytes(4, 'big') + bytes(4)
        cases = {
            'signature': checksummed(b'FAIL' + ordinary[4:-20]),
            'version': checksummed(b'DIRC' + (4).to_bytes(4, 'big') + ordinary[8:-20]),
            'entry-count': checksummed(b'DIRC' + (2).to_bytes(4, 'big') + (4097).to_bytes(4, 'big')),
            'truncated-entry': checksummed(b'DIRC' + (2).to_bytes(4, 'big') + (1).to_bytes(4, 'big')),
            'entry-mode': checksummed(ordinary[:36] + (0o120000).to_bytes(4, 'big') + ordinary[40:-20]),
            'entry-length': checksummed(ordinary[:72] + bytes(2) + ordinary[74:-20]),
            'extension-header': checksummed(header + b'TREE\0'),
            'extension-length': checksummed(header + b'TREE' + (999).to_bytes(4, 'big') + b'\0'),
            'cache-tree': checksummed(header + b'TREE' + (1).to_bytes(4, 'big') + b'\0'),
            'unknown-optional': checksummed(header + b'ABCD' + bytes(4)),
            'mandatory-link': checksummed(header + b'link' + bytes(4)),
            'checksum': ordinary[:-1] + bytes([ordinary[-1] ^ 1]),
            'oversized': None,
        }
        descriptors = len(os.listdir('/proc/self/fd'))
        for case, content in cases.items():
            with self.subTest(case=case):
                for _ in range(2):
                    if content is None:
                        with path.open('wb') as output:
                            output.truncate(observation.MAX_PROJECT_FILE_BYTES + 1)
                    else:
                        path.write_bytes(content)
                    before = self.index_metadata_snapshot()
                    with mock.patch.object(observation.custody, '_run_git_process') as git:
                        with self.assertRaises(observation.ObservationError):
                            self.observe()
                    git.assert_not_called()
                    self.assertTrue(before == self.index_metadata_snapshot())
        self.assertEqual(descriptors, len(os.listdir('/proc/self/fd')))

    def test_index_checksum_object_format_must_match_head_before_index_consumers(self):
        self.install()
        header = b'DIRC' + (2).to_bytes(4, 'big') + bytes(4)
        (self.fixture.repo / '.git/index').write_bytes(header + hashlib.sha256(header).digest())
        original = observation.custody._run_git_process
        consumers = []
        def record(command, *args, **kwargs):
            if 'ls-files' in command:
                consumers.append('ls-files')
            return original(command, *args, **kwargs)
        before = self.index_metadata_snapshot()
        with mock.patch.object(observation.custody, '_run_git_process', side_effect=record):
            with self.assertRaises(observation.ObservationError):
                self.observe()
        self.assertEqual(consumers, [])
        self.assertTrue(before == self.index_metadata_snapshot())

    def test_index_copy_byte_budget_refuses_before_memfd_allocation(self):
        size = (self.fixture.repo / '.git/index').stat().st_size
        limits = dataclasses.replace(observation._LIMITS, filesystem_bytes=size)
        original = observation.os.memfd_create
        with mock.patch.object(observation.os, 'memfd_create', wraps=original) as allocate, \
                mock.patch.object(observation.custody, '_run_git_process') as git:
            with self.assertRaises(observation.ObservationError):
                self.observe(operation_limits=limits)
        allocate.assert_not_called()
        git.assert_not_called()

    def test_index_capture_and_sealing_failures_close_all_descriptors(self):
        self.install()
        before = self.index_metadata_snapshot()
        descriptors = len(os.listdir('/proc/self/fd'))
        original = observation.fcntl.fcntl
        def refuse_seal(fd, command, *args):
            if command == observation._F_ADD_SEALS:
                raise OSError('injected seal failure')
            return original(fd, command, *args)
        for failure in ('memfd', 'seals'):
            for _ in range(3):
                with self.subTest(failure=failure), \
                        mock.patch.object(observation.custody, '_run_git_process') as git:
                    patcher = (mock.patch.object(observation.os, 'memfd_create', side_effect=OSError('injected'))
                        if failure == 'memfd' else mock.patch.object(observation.fcntl, 'fcntl', side_effect=refuse_seal))
                    with patcher, self.assertRaises(observation.ObservationError):
                        self.observe()
                    git.assert_not_called()
        self.assertEqual(descriptors, len(os.listdir('/proc/self/fd')))
        self.assertTrue(before == self.index_metadata_snapshot())

    def test_clean_absent_is_distinct_and_read_only(self):
        before = self.repository_snapshot()
        result = self.observe()
        self.assertEqual(result.state, 'absent')
        self.assertTrue(result.index_clean)
        self.assertTrue(result.worktree_clean)
        self.assertEqual(result.head, self.fixture._git('rev-parse', 'HEAD').strip())
        self.assertEqual(result.parents, ())
        self.assertEqual(result.files, ())
        repo_info = self.fixture.repo.stat()
        self.assertEqual(result.repository_identity, (repo_info.st_dev, repo_info.st_ino, 0o040000))
        self.assertIsNone(result.project_identity)
        self.assertEqual(result.index_file_sha256, hashlib.sha256((self.fixture.repo / '.git/index').read_bytes()).hexdigest())
        self.assertEqual(before, self.repository_snapshot())
        with self.assertRaises((AttributeError, dataclasses.FrozenInstanceError)):
            result.state = 'managed'
        self.assertNotIn('content', repr(result))

    def test_exact_committed_project_bytes_modes_commit(self):
        destination = self.install()
        executable = destination / 'run.sh'
        executable.write_bytes(b'#!/bin/false\n')
        executable.chmod(0o755)
        # Update desired digest as real metadata requires exact bytes and modes.
        metadata_path = destination / 'project.metadata.json'
        metadata = json.loads(metadata_path.read_bytes())
        metadata['desired_configuration_sha256'] = observation.ownership.canonical_project_digest(
            (str(p.relative_to(destination)), bool(p.stat().st_mode & 0o111), p.read_bytes())
            for p in destination.rglob('*') if p.is_file() and p != metadata_path)
        metadata_path.write_text(json.dumps(metadata))
        self.fixture._git('add', 'projects'); self.fixture._git('commit', '-qm', 'executable')
        before = self.repository_snapshot()
        result = self.observe()
        self.assertEqual(result.state, 'modified')
        self.assertEqual(result.project_commit, self.fixture._git('rev-parse', 'HEAD').strip())
        self.assertEqual(result.parents, (self.fixture._git('rev-parse', 'HEAD^').strip(),))
        for item in result.files:
            data = (destination / item.path).read_bytes()
            self.assertEqual(item.sha256, hashlib.sha256(data).hexdigest())
            self.assertEqual(item.size, len(data))
            self.assertEqual(item.mode, '100755' if item.path == 'run.sh' else '100644')
            self.assertEqual(item.blob, self.fixture._git('rev-parse', f'HEAD:projects/render-project/{item.path}').strip())
        self.assertEqual(result.catalog, (self.request.catalog_ref.id, self.request.catalog_ref.version, self.request.catalog_ref.digest))
        self.assertEqual(before, self.repository_snapshot())

    def test_clean_managed(self):
        self.install()
        project_commit = self.fixture._git('rev-parse', 'HEAD').strip()
        (self.fixture.repo / 'README').write_bytes(b'unrelated later change\n')
        self.fixture._git('add', 'README'); self.fixture._git('commit', '-qm', 'unrelated')
        result = self.observe()
        self.assertEqual(result.state, 'managed')
        self.assertEqual(result.project_commit, project_commit)
        self.assertNotEqual(result.head, project_commit)
        self.assertTrue(result.index_clean and result.worktree_clean)

    def test_dirty_index_worktree_and_untracked_project(self):
        destination = self.install()
        target = destination / 'compose.yaml'
        target.write_bytes(target.read_bytes() + b'\n# edit\n')
        result = self.observe()
        self.assertEqual(result.state, 'dirty')
        self.assertTrue(result.index_clean)
        self.assertFalse(result.worktree_clean)
        self.fixture._git('add', 'projects')
        result = self.observe()
        self.assertEqual(result.state, 'dirty')
        self.assertFalse(result.index_clean)
        self.assertTrue(result.worktree_clean)
        (destination / 'extra.txt').write_bytes(b'extra\n')
        self.assertEqual(self.observe().state, 'dirty')

    def test_pending_project_and_private_evidence(self):
        shutil.copytree(self.fixture.source, self.fixture.repo / 'projects/render-project')
        self.assertEqual(self.observe().state, 'pending')
        session = self.fixture.transactions / 'pending'
        session.mkdir()
        (session / 'journal.json').write_bytes(b'malformed intent must not be retired')
        before = (session / 'journal.json').read_bytes()
        self.assertTrue(self.observe().publication_pending)
        self.assertEqual(before, (session / 'journal.json').read_bytes())

    def test_wrong_host_invalid_metadata_and_symlinks_refuse(self):
        destination = self.install()
        wrong_host = 'host_' + 'b' * 32
        self.hosts.write_text(json.dumps({'schema_version': 1,
            'hosts': {HOST_ID: ['render-project'], wrong_host: ['unrelated']}}))
        with self.assertRaisesRegex(observation.ObservationError, '^Git observation refused$'):
            self.observe(observing_host=wrong_host)
        original = destination / 'compose.yaml'
        data = original.read_bytes()
        original.unlink(); original.symlink_to(self.fixture.source / 'compose.yaml')
        with self.assertRaises(observation.ObservationError):
            self.observe()
        original.unlink(); original.write_bytes(data)
        metadata = destination / 'project.metadata.json'
        metadata.write_bytes(b'{}')
        # HEAD is classifier authority; an uncommitted metadata edit is dirty.
        self.assertEqual(self.observe().state, 'dirty')
        self.fixture._git('add', 'projects'); self.fixture._git('commit', '-qm', 'invalid metadata')
        with self.assertRaises(observation.ObservationError):
            self.observe()
        link = self.fixture.root / 'repo-link'; link.symlink_to(self.fixture.repo, target_is_directory=True)
        with self.assertRaises(observation.ObservationError):
            self.observe(repository_root=str(link))

    def test_complete_classifier_report_validated_before_selecting_target(self):
        self.install()
        real = observation.ownership.build_report
        def malformed(*args, **kwargs):
            report, code = real(*args, **kwargs)
            unrelated = dict(report['projects'][0], name='unrelated', relative_path='projects/unrelated',
                service_id='svc_' + 'b' * 32, catalog={'id': 'safe', 'version': '1', 'digest': 'not-a-digest'})
            report['projects'].append(unrelated)
            return report, code
        with mock.patch.object(observation.ownership, 'build_report', side_effect=malformed):
            with self.assertRaises(observation.ObservationError):
                self.observe()

    def test_classifier_dirty_record_cannot_hide_incoherent_or_foreign_changes(self):
        self.install()
        real = observation.ownership.build_report
        for changes in ([], [{'path': 'projects/foreign/compose.yaml', 'status': ' M'}]):
            def malformed(*args, **kwargs):
                report, _ = real(*args, **kwargs)
                report['result'] = 'modified'
                report['projects'][0].update(state='dirty', changes=changes)
                return report, 1
            with mock.patch.object(observation.ownership, 'build_report', side_effect=malformed):
                with self.assertRaises(observation.ObservationError):
                    self.observe()

    def test_repo_project_and_git_races_refuse_without_cleanup(self):
        destination = self.install()
        real = observation.ownership.build_report
        for kind in ('project', 'head', 'index', 'repository'):
            with self.subTest(kind=kind):
                def race(*args, **kwargs):
                    result = real(*args, **kwargs)
                    if kind == 'project':
                        destination.rename(destination.with_name('displaced'))
                        shutil.copytree(self.fixture.source, destination)
                    elif kind == 'head':
                        self.fixture._git('commit', '--allow-empty', '-qm', 'race')
                    elif kind == 'index':
                        (self.fixture.repo / 'README').write_bytes(b'race')
                        self.fixture._git('add', 'README')
                    else:
                        old = self.fixture.repo.with_name('displaced-repo')
                        self.fixture.repo.rename(old)
                        shutil.copytree(old, self.fixture.repo)
                    return result
                with mock.patch.object(observation.ownership, 'build_report', side_effect=race):
                    with self.assertRaises(observation.ObservationError):
                        self.observe()
                if kind == 'project':
                    shutil.rmtree(destination)
                    destination.with_name('displaced').rename(destination)
                if kind == 'index':
                    self.fixture._git('reset', '--hard', 'HEAD')
                if kind == 'repository':
                    self.assertTrue((self.fixture.repo.with_name('displaced-repo') / 'README').exists())

    def test_hostile_runtime_input_does_not_execute(self):
        executed = []
        class Hostile:
            def __fspath__(self):
                executed.append('fspath')
                raise AssertionError('must not execute')
            def __str__(self):
                executed.append('str')
                raise AssertionError('must not execute')
        for field in self.kwargs:
            with self.subTest(field=field), self.assertRaises(observation.ObservationError):
                self.observe(**{field: Hostile()})
        self.assertEqual(executed, [])
        sentinel = self.fixture.root / 'shell-executed'
        with self.assertRaises(observation.ObservationError):
            self.observe(project_name='$(touch ' + str(sentinel) + ')')
        self.assertFalse(sentinel.exists())

    def test_hostile_git_environment_config_and_attributes_do_not_execute(self):
        self.install()
        sentinel = self.fixture.root / 'executed'
        script = self.fixture.root / 'hostile'
        script.write_text('#!/bin/sh\ntouch ' + str(sentinel) + '\ncat\n')
        script.chmod(0o755)
        self.fixture._git('config', 'filter.evil.clean', str(script))
        self.fixture._git('config', 'core.fsmonitor', str(script))
        (self.fixture.repo / '.gitattributes').write_text('README filter=evil\n')
        with mock.patch.dict(os.environ, {'GIT_DIR': '/not-a-repository', 'GIT_CONFIG_COUNT': '1',
                'GIT_CONFIG_KEY_0': 'core.fsmonitor', 'GIT_CONFIG_VALUE_0': str(script), 'PATH': str(self.fixture.root)}):
            result = self.observe()
        self.assertFalse(result.worktree_clean)
        self.assertFalse(sentinel.exists())

    def test_signed_history_never_invokes_configured_verifiers_in_shared_transports(self):
        import sys
        import time
        from catalog.schema import OperationBudget
        self.install()
        key = self.fixture.root / 'qualification-key'
        subprocess.run(['/usr/bin/ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', str(key)],
            check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10)
        self.fixture._git('-c', 'gpg.format=ssh', '-c', 'gpg.ssh.program=/usr/bin/ssh-keygen',
            '-c', f'user.signingKey={key}', 'commit', '--amend', '--no-edit', '-q', '-S')
        head = self.fixture._git('rev-parse', 'HEAD').strip()
        self.assertIn('gpgsig -----BEGIN SSH SIGNATURE-----', self.fixture._git('cat-file', 'commit', head))
        allowed = self.fixture.root / 'allowed-signers'
        allowed.write_text('fixture@example.invalid ' + key.with_suffix('.pub').read_text())
        called = self.fixture.root / 'verifier-invocations'
        recorder = self.fixture.root / 'record-verifier'
        # Trusted qualification-only recorder: no dispatch of argv, no verifier,
        # network, shell or external effects; a fixed private marker is its only effect.
        recorder.write_text('#!' + sys.executable + '\n'
            + 'with open(' + repr(str(called)) + ', "a") as output: output.write("called\\n")\n'
            + 'raise SystemExit(1)\n')
        recorder.chmod(0o700)
        for option, value in (('log.showSignature', 'true'), ('gpg.format', 'ssh'),
                ('gpg.ssh.allowedSignersFile', str(allowed)), ('gpg.program', str(recorder)),
                ('gpg.openpgp.program', str(recorder)), ('gpg.ssh.program', str(recorder)),
                ('gpg.x509.program', str(recorder))):
            self.fixture._git('config', option, value)
        descriptor = os.open(self.fixture.repo, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        self.addCleanup(os.close, descriptor)
        for transport in ('observer', 'publication', 'arcane'):
            with self.subTest(transport=transport):
                called.unlink(missing_ok=True)
                before = self.repository_snapshot()
                if transport == 'observer':
                    try:
                        result = self.observe()
                    except observation.ObservationError:
                        result = None
                    self.assertFalse(called.exists(), 'configured verifier was invoked')
                    self.assertIsNotNone(result, 'signed history observation must succeed')
                    self.assertEqual((result.state, result.head, result.project_commit), ('managed', head, head))
                else:
                    for arguments in (('show', '-s', '--format=%H', head),
                            ('log', '-1', '--format=%H', head, '--', 'projects/render-project')):
                        if transport == 'publication':
                            output = observation.custody._git_command(descriptor, arguments,
                                OperationBudget.start(observation._LIMITS))
                        else:
                            output = observation.ownership._git(
                                observation.ownership.GitRepository(self.fixture.repo, descriptor), list(arguments),
                                observation.ownership.GitBudget(time.monotonic() + 10))
                        self.assertFalse(called.exists(), 'configured verifier was invoked')
                        self.assertEqual(output, (head + '\n').encode())
                self.assertEqual(before, self.repository_snapshot())

    def test_malformed_git_output_redacted(self):
        real = observation.custody._run_git_process
        for raw in (b'private-value', b'f' * 40 + b'\nextra\n', b'--help\n', b'\xff\n'):
            with self.subTest(raw=raw):
                def corrupt(command, *args, **kwargs):
                    result = real(command, *args, **kwargs)
                    return raw if 'HEAD^{commit}' in command else result
                with mock.patch.object(observation.custody, '_run_git_process', side_effect=corrupt):
                    with self.assertRaisesRegex(observation.ObservationError, '^Git observation refused$') as caught:
                        self.observe()
                    self.assertIsNone(caught.exception.__cause__)

    def test_mutable_budgets_are_refused_without_subprocesses(self):
        from catalog.schema import OperationBudget
        limits = dataclasses.replace(observation._LIMITS, git_calls=1)
        for forged in (False, True):
            with self.subTest(forged=forged):
                budget = OperationBudget.start(limits)
                if forged:
                    budget.git_calls = -100
                with mock.patch.object(observation.custody, '_run_git_process',
                        wraps=observation.custody._run_git_process) as git:
                    with self.assertRaisesRegex(TypeError, "unexpected keyword argument 'operation_budget'"):
                        self.observe(operation_budget=budget)
                    with self.assertRaises(observation.ObservationError):
                        self.observe(operation_limits=budget)
                self.assertEqual(git.call_count, 0, 'caller-owned mutable budget reached Git')

    def test_custom_deadline_is_refused_without_callbacks_or_subprocesses(self):
        import time
        from catalog.schema import OperationBudget
        callbacks = []
        class Deadline:
            def __float__(self):
                callbacks.append('float')
                return time.monotonic()
        budget = OperationBudget.start(observation._LIMITS)
        budget.deadline = Deadline()
        with mock.patch.object(observation.custody, '_run_git_process') as git:
            with self.assertRaisesRegex(TypeError, "unexpected keyword argument 'operation_budget'"):
                self.observe(operation_budget=budget)
            with self.assertRaises(observation.ObservationError):
                self.observe(operation_limits=budget)
        self.assertEqual(callbacks, [])
        git.assert_not_called()

    def test_reduced_limits_expire_before_excess_subprocess_and_do_not_alias_caller(self):
        limits = dataclasses.replace(observation._LIMITS, git_calls=1)
        original = observation.custody._run_git_process
        def mutate_caller_limits(*args, **kwargs):
            object.__setattr__(limits, 'git_calls', 100)
            return original(*args, **kwargs)
        baseline = len(os.listdir('/proc/self/fd'))
        with mock.patch.object(observation.custody, '_run_git_process', side_effect=mutate_caller_limits) as git:
            with self.assertRaisesRegex(observation.ObservationError, '^Git observation refused$'):
                self.observe(operation_limits=limits)
        self.assertEqual(git.call_count, 1)
        self.assertEqual(baseline, len(os.listdir('/proc/self/fd')))

    def test_reduced_limits_reject_nonprimitive_or_inconsistent_values_before_behavior(self):
        callbacks = []
        class Numeric:
            def __float__(self):
                callbacks.append('float')
                return 1.0
            def __lt__(self, other):
                callbacks.append('compare')
                return True
        for field, value in (('git_calls', -1), ('git_calls', True), ('git_calls', 1.0),
                ('git_calls', 1025), ('elapsed_seconds', Numeric()),
                ('elapsed_seconds', float('nan')), ('elapsed_seconds', float('inf')),
                ('elapsed_seconds', 91), ('subprocess_seconds', 0)):
            with self.subTest(field=field, value_type=type(value).__name__):
                limits = dataclasses.replace(observation._LIMITS, **{field: value})
                with mock.patch.object(observation.custody, '_run_git_process') as git:
                    with self.assertRaisesRegex(observation.ObservationError, '^Git observation refused$'):
                        self.observe(operation_limits=limits)
                git.assert_not_called()
        self.assertEqual(callbacks, [])

    def test_aggregate_bounds_and_descriptor_cleanup(self):
        from catalog.schema import OperationLimits
        baseline = len(os.listdir('/proc/self/fd'))
        for limits in (OperationLimits(git_calls=1, git_output_bytes=4096),
                OperationLimits(git_calls=100, git_output_bytes=1),
                OperationLimits(filesystem_entries=1),
                OperationLimits(elapsed_seconds=0.00001)):
            for _ in range(2):
                with self.assertRaises(observation.ObservationError):
                    self.observe(operation_limits=limits)
        self.assertEqual(baseline, len(os.listdir('/proc/self/fd')))

    def test_final_git_phase_same_inode_project_rewrite_is_refused(self):
        destination = self.install()
        real = observation.custody._run_git_process
        calls = 0
        target = destination / 'compose.yaml'
        def race(command, *args, **kwargs):
            nonlocal calls
            output = real(command, *args, **kwargs)
            if command[-3:] == ['ls-files', '--others', '-z']:
                calls += 1
                if calls == 2:
                    content = target.read_bytes()
                    target.write_bytes(content.replace(b'name:', b'nAme:', 1))
                    target.write_bytes(content)
            return output
        with mock.patch.object(observation.custody, '_run_git_process', side_effect=race):
            with self.assertRaises(observation.ObservationError):
                self.observe()

    def test_malformed_tree_object_id_never_becomes_git_argument(self):
        self.install()
        real = observation.custody._run_git_process
        sent = []
        def corrupt(command, *args, **kwargs):
            sent.append(command)
            result = real(command, *args, **kwargs)
            if 'ls-tree' in command and '-rz' in command and '--' in command:
                record, *rest = result.split(b'\0')
                header, path = record.split(b'\t', 1)
                mode, kind, oid = header.split(b' ')
                return b' '.join((mode, kind, b'--filters')) + b'\t' + path + b'\0' + b'\0'.join(rest)
            return result
        with mock.patch.object(observation.custody, '_run_git_process', side_effect=corrupt):
            with self.assertRaises(observation.ObservationError):
                self.observe()
        self.assertFalse(any('--filters' in command for command in sent))

    def test_path_resolution_is_charged_to_whole_observation_deadline(self):
        import time
        real = observation.custody._canonical_path
        calls = 0
        def slow_path(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                time.sleep(0.1)
            return real(*args, **kwargs)
        limits = dataclasses.replace(observation._LIMITS, elapsed_seconds=0.05)
        with mock.patch.object(observation, '_LIMITS', limits), \
                mock.patch.object(observation.custody, '_canonical_path', side_effect=slow_path), \
                mock.patch.object(observation.custody, '_run_git_process', wraps=observation.custody._run_git_process) as git:
            with self.assertRaises(observation.ObservationError):
                self.observe()
        self.assertEqual(git.call_count, 0)

    def test_oversized_path_refuses_before_filesystem_or_path_resolution(self):
        with mock.patch.object(observation.custody, '_canonical_path', side_effect=AssertionError('must not resolve')) as resolve:
            with self.assertRaises(observation.ObservationError):
                self.observe(repository_root='/' + 'a' * 4096)
        resolve.assert_not_called()

    def test_missing_promisor_blob_never_lazy_fetches_or_writes_objects(self):
        self.install()
        remote = self.fixture.root / 'origin.git'
        subprocess.run(['/usr/bin/git', 'clone', '--bare', '--quiet', str(self.fixture.repo), str(remote)], check=True)
        self.fixture._git('config', 'remote.origin.url', str(remote))
        self.fixture._git('config', 'remote.origin.promisor', 'true')
        self.fixture._git('config', 'remote.origin.partialclonefilter', 'blob:none')
        self.fixture._git('config', 'extensions.partialClone', 'origin')
        self.fixture._git('config', 'protocol.file.allow', 'always')
        blob = self.fixture._git('rev-parse', 'HEAD:projects/render-project/compose.yaml').strip()
        (self.fixture.repo / '.git/objects' / blob[:2] / blob[2:]).unlink()
        before = self.repository_snapshot()
        with self.assertRaises(observation.ObservationError):
            self.observe()
        self.assertEqual(before, self.repository_snapshot())

    def test_caller_limits_cannot_enlarge_observer_limits(self):
        limits = dataclasses.replace(observation._LIMITS, elapsed_seconds=1000)
        with self.assertRaises(observation.ObservationError):
            self.observe(operation_limits=limits)

    def test_shallow_history_cannot_hide_exact_parent(self):
        self.install()
        (self.fixture.repo / '.git/shallow').write_text(self.fixture._git('rev-parse', 'HEAD'))
        with self.assertRaises(observation.ObservationError):
            self.observe()

    def test_directory_chain_never_opens_blocking_special_final_component(self):
        original = os.open
        def checked_open(path, flags, *args, **kwargs):
            if path == '.git' and kwargs.get('dir_fd') is not None:
                self.assertTrue(flags & os.O_DIRECTORY)
            return original(path, flags, *args, **kwargs)
        with mock.patch.object(observation.custody.os, 'open', side_effect=checked_open):
            self.observe()

    def test_zero_repository_writes_and_only_closed_read_commands(self):
        self.install()
        before = self.repository_snapshot()
        original = observation.custody._run_git_process
        inheritable = os.open(self.fixture.root / 'foreign-fd', os.O_CREAT | os.O_RDWR, 0o600)
        self.addCleanup(os.close, inheritable)
        os.set_inheritable(inheritable, True)
        def checked(command, pass_fds, environment, budget, **kwargs):
            self.assertNotIn(inheritable, pass_fds)
            self.assertEqual(environment['GIT_OPTIONAL_LOCKS'], '0')
            self.assertEqual(environment['PATH'], '/usr/bin:/bin')
            self.assertNotIn('GIT_DIR', environment)
            self.assertTrue(all('/proc/self/fd/' in command[index] for index in (4, 5)))
            self.assertFalse(set(command) & {'write-tree', 'status', 'diff-files', 'add', 'commit', 'update-index'})
            return original(command, pass_fds, environment, budget, **kwargs)
        with mock.patch.object(observation.custody.Publication, 'prepare', side_effect=AssertionError('write boundary')), \
                mock.patch.object(observation.custody, '_run_git_process', side_effect=checked):
            self.assertEqual(self.observe().state, 'managed')
        self.assertEqual(before, self.repository_snapshot())

    def test_git_timeout_output_bounds_and_process_group_cleanup(self):
        import sys
        import time
        from catalog.schema import OperationLimits
        original = subprocess.Popen
        script = self.fixture.root / 'fault.py'
        pid_file = self.fixture.root / 'child.pid'
        baseline = len(os.listdir('/proc/self/fd'))
        for action in ('timeout', 'overflow', 'descendant'):
            with self.subTest(action=action):
                script.write_text('import os,sys,time,subprocess\n'
                    + ('print("sensitive-error", file=sys.stderr, flush=True); time.sleep(30)\n' if action == 'timeout' else
                       'sys.stdout.write("sensitive-output" * 10000); sys.stdout.flush()\n' if action == 'overflow' else
                       'child=subprocess.Popen([sys.executable,"-c","import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n'
                       + 'open(' + repr(str(pid_file)) + ',"w").write(str(child.pid))\n'
                       + 'print("malformed-head", flush=True)\n'))
                def executable_fixture(command, **kwargs):
                    return original([sys.executable, str(script)], **kwargs)
                limits = OperationLimits(elapsed_seconds=1, git_calls=100, git_output_bytes=1024,
                    subprocesses=100, subprocess_output_bytes=1024, subprocess_seconds=0.3)
                start = time.monotonic()
                with mock.patch.object(observation.custody.subprocess, 'Popen', side_effect=executable_fixture):
                    with self.assertRaisesRegex(observation.ObservationError, '^Git observation refused$'):
                        self.observe(operation_limits=limits)
                self.assertLess(time.monotonic() - start, 3)
                if action == 'descendant':
                    child = int(pid_file.read_text())
                    status = Path(f'/proc/{child}/status')
                    if status.exists():
                        self.assertIn('Z (zombie)', status.read_text())
        self.assertEqual(baseline, len(os.listdir('/proc/self/fd')))
