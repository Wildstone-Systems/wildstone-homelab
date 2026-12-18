"""Fake-only fixed foundation image acquisition; never contacts Docker."""
import json
from pathlib import Path
import subprocess
import shutil
import tempfile
from unittest import mock
import unittest
from bootstrap import foundation_images as images

SOURCE = Path(__file__).resolve().parents[2]


class Docker:
    def __init__(self):
        self.present = set()
        self.calls = []
        self.bad_platform = False

    def run(self, argv, *, timeout):
        self.calls.append((tuple(argv), timeout))
        ref = argv[-1]
        if argv[1:3] == ('image', 'inspect'):
            if ref not in self.present:
                return subprocess.CompletedProcess(argv, 1, b'', ('Error response from daemon: No such image: ' + ref).encode())
            repository, digest = ref.split('@')
            repository = repository.rsplit(':', 1)[0]
            value = [{'Id': 'sha256:' + 'a' * 64, 'Os': 'linux',
                      'Architecture': 'arm64' if self.bad_platform else 'amd64',
                      'RepoDigests': [repository + '@' + digest]}]
            return subprocess.CompletedProcess(argv, 0, json.dumps(value).encode(), b'')
        if argv[1] == 'pull':
            self.present.add(ref)
            return subprocess.CompletedProcess(argv, 0, b'', b'')
        raise AssertionError(argv)


class ImagesTests(unittest.TestCase):
    def test_missing_plan_is_exact_source_bound_and_read_only(self):
        docker = Docker()
        plan = images.plan(SOURCE, runtime=docker)
        self.assertEqual(len(plan['images']), 5)
        self.assertEqual(plan['missing'], plan['images'])
        self.assertEqual(plan['present'], [])
        self.assertEqual(len(plan['sources']), 4)
        self.assertEqual(plan['platform'], 'linux/amd64')
        self.assertIn('network', plan['effects'])
        self.assertIn('disk', plan['effects'])
        self.assertEqual(plan['commands'], [['docker', 'pull', '--platform', 'linux/amd64', ref]
                                            for ref in plan['missing']])
        self.assertTrue(all(call[0][1:3] == ('image', 'inspect') for call in docker.calls))
        self.assertTrue(all(call[1] == 30 for call in docker.calls))
        self.assertEqual(plan, images.plan(SOURCE, runtime=docker))

    def test_execution_pulls_only_missing_and_checks_each_exact_digest(self):
        docker = Docker()
        original = images.plan(SOURCE, runtime=docker)
        docker.present.update(original['images'][:2])
        proposed = images.plan(SOURCE, runtime=docker)
        self.assertEqual(len(proposed['present']), 2)
        result = images.acquire(SOURCE, proposed, approval=proposed['approval'], runtime=docker)
        self.assertEqual(result['acquired'], proposed['missing'])
        self.assertEqual(result['status'], 'verified')
        pulls = [c for c in docker.calls if c[0][1] == 'pull']
        self.assertEqual(pulls, [(('docker', 'pull', '--platform', 'linux/amd64', ref), 900)
                                 for ref in proposed['missing']])
        docker.calls.clear()
        present = images.plan(SOURCE, runtime=docker)
        self.assertEqual(present['missing'], [])
        images.acquire(SOURCE, present, approval=present['approval'], runtime=docker)
        self.assertFalse(any(c[0][1] == 'pull' for c in docker.calls))

    def test_docker_hub_official_repository_readback_alias_preserves_source_argv(self):
        docker = Docker()
        proposed = images.plan(SOURCE, runtime=docker)
        docker.present.update(proposed['images'])
        original_run = docker.run
        def run(argv, *, timeout):
            result = original_run(argv, timeout=timeout)
            value = json.loads(result.stdout)
            value[0]['RepoDigests'] = [ref.removeprefix('docker.io/').removeprefix('library/')
                                       for ref in value[0]['RepoDigests']]
            result.stdout = json.dumps(value).encode()
            return result
        docker.run = run
        self.assertEqual(images.plan(SOURCE, runtime=docker)['missing'], [])
        self.assertEqual([c[0][-1] for c in docker.calls[-5:]], proposed['images'])

    def test_failed_pull_reports_image_when_readback_proves_it_installed(self):
        docker = Docker()
        proposed = images.plan(SOURCE, runtime=docker)
        original_run = docker.run
        def run(argv, *, timeout):
            result = original_run(argv, timeout=timeout)
            if argv[1] == 'pull':
                result.returncode = 1
            return result
        docker.run = run
        with self.assertRaises(images.Error) as raised:
            images.acquire(SOURCE, proposed, approval=proposed['approval'], runtime=docker)
        self.assertEqual(raised.exception.acquired, (proposed['missing'][0],))
        self.assertEqual(raised.exception.attempted, (proposed['missing'][0],))

    def test_approval_source_drift_and_missing_state_drift_refuse_before_pulls(self):
        for mode in ('approval', 'source', 'state', 'payload'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                source = Path(directory)
                for project in images.PROJECTS:
                    target = source / 'platform' / project
                    target.mkdir(parents=True)
                    shutil.copyfile(SOURCE / 'platform' / project / 'compose.yaml', target / 'compose.yaml')
                docker = Docker()
                proposed = images.plan(source, runtime=docker)
                approval = proposed['approval']
                if mode == 'approval':
                    approval = 'declined'
                elif mode == 'source':
                    path = source / 'platform/caddy/compose.yaml'
                    path.write_bytes(path.read_bytes() + b'\n# drift\n')
                elif mode == 'state':
                    docker.present.add(proposed['missing'][0])
                else:
                    proposed['commands'] = [['docker', 'prune']]
                with self.assertRaises(images.Error):
                    images.acquire(source, proposed, approval=approval, runtime=docker)
                self.assertFalse(any(c[0][1] == 'pull' for c in docker.calls))

    def test_partial_failure_and_wrong_post_pull_platform_preserve_completed_images(self):
        for mode in ('failed', 'missing-readback', 'platform', 'interrupt'):
            docker = Docker()
            proposed = images.plan(SOURCE, runtime=docker)
            original_run = docker.run
            count = 0
            def run(argv, *, timeout):
                nonlocal count
                if argv[1] == 'pull':
                    count += 1
                    if count == 2:
                        if mode == 'interrupt':
                            raise KeyboardInterrupt
                        if mode in ('failed', 'missing-readback'):
                            docker.calls.append((argv, timeout))
                            return subprocess.CompletedProcess(argv, int(mode == 'failed'), b'', b'REPLACED-private')
                        docker.bad_platform = True
                return original_run(argv, timeout=timeout)
            docker.run = run
            with self.subTest(mode=mode), self.assertRaises(images.Error) as raised:
                images.acquire(SOURCE, proposed, approval=proposed['approval'], runtime=docker)
            self.assertEqual(raised.exception.acquired, tuple(proposed['missing'][:1]))
            self.assertEqual(raised.exception.attempted, tuple(proposed['missing'][:2]))
            self.assertIn(proposed['missing'][0], docker.present)
            self.assertEqual(count, 2)
            self.assertNotIn('REPLACED-private', str(raised.exception))

    def test_existing_wrong_platform_digest_or_daemon_failure_is_not_missing(self):
        for mode in ('platform', 'digest', 'daemon'):
            docker = Docker()
            proposed = images.plan(SOURCE, runtime=docker)
            docker.present.update(proposed['images'])
            original_run = docker.run
            def run(argv, *, timeout):
                if mode == 'daemon':
                    return subprocess.CompletedProcess(argv, 1, b'', b'Cannot connect to Docker daemon')
                result = original_run(argv, timeout=timeout)
                value = json.loads(result.stdout)
                if mode == 'platform':
                    value[0]['Architecture'] = 'arm64'
                else:
                    value[0]['RepoDigests'] = ['example.invalid/image@sha256:' + 'b' * 64]
                result.stdout = json.dumps(value).encode()
                return result
            docker.run = run
            with self.subTest(mode=mode), self.assertRaises(images.Error):
                images.plan(SOURCE, runtime=docker)
            self.assertFalse(any(c[0][1] == 'pull' for c in docker.calls))

    def test_source_change_during_pull_stops_before_the_next_pull(self):
        docker = Docker()
        proposed = images.plan(SOURCE, runtime=docker)
        original_run = docker.run
        original_sources = images._sources
        drifted = False
        def run(argv, *, timeout):
            nonlocal drifted
            result = original_run(argv, timeout=timeout)
            if argv[1] == 'pull':
                drifted = True
            return result
        def sources(source):
            hashes, refs = original_sources(source)
            if drifted:
                hashes['platform/caddy/compose.yaml'] = 'REPLACED-drift'
            return hashes, refs
        docker.run = run
        with mock.patch.object(images, '_sources', side_effect=sources), self.assertRaises(images.Error) as raised:
            images.acquire(SOURCE, proposed, approval=proposed['approval'], runtime=docker)
        self.assertEqual(raised.exception.acquired, tuple(proposed['missing'][:1]))
        self.assertEqual(sum(c[0][1] == 'pull' for c in docker.calls), 1)

    def test_runtime_has_bounded_argv_no_shell_and_private_errors(self):
        result = subprocess.CompletedProcess((), 0, b'[]', b'')
        with mock.patch.object(subprocess, 'run', return_value=result) as command:
            images.Runtime().run(('docker', 'image', 'inspect', 'REPLACED-ref'), timeout=30)
        self.assertEqual(command.call_args.args, (('docker', 'image', 'inspect', 'REPLACED-ref'),))
        self.assertEqual(command.call_args.kwargs['timeout'], 30)
        self.assertNotIn('shell', command.call_args.kwargs)
        self.assertEqual(command.call_args.kwargs['env']['LC_ALL'], 'C')
        for error in (OSError('REPLACED-private'), subprocess.TimeoutExpired('REPLACED-private', 30)):
            with mock.patch.object(subprocess, 'run', side_effect=error), self.assertRaises(images.Error) as raised:
                images.Runtime().run(('docker', 'image', 'inspect', 'REPLACED-ref'), timeout=30)
            self.assertNotIn('REPLACED-private', str(raised.exception))

    def test_malformed_source_token_is_not_repaired(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory)
            for project in images.PROJECTS:
                target = source / 'platform' / project
                target.mkdir(parents=True)
                shutil.copyfile(SOURCE / 'platform' / project / 'compose.yaml', target / 'compose.yaml')
            path = source / 'platform/identity/compose.yaml'
            path.write_text(path.read_text().replace('@sha256:', '@sha256:0', 1))
            docker = Docker()
            with self.assertRaises(images.Error):
                images.plan(source, runtime=docker)
            self.assertEqual(docker.calls, [])


if __name__ == '__main__':
    unittest.main()
