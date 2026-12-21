"""Fake-only owning tests for the three private catalog unit partitions."""
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from tools.architecture import run_catalog_units as runner


class UnitPartitionTests(unittest.TestCase):
    def test_discovery_is_the_unmodified_default_suite_and_import_names(self):
        sentinel = unittest.TestSuite()
        with mock.patch.object(unittest.TestLoader, 'discover', return_value=sentinel) as discover:
            self.assertIs(runner.discover(), sentinel)
        discover.assert_called_once_with('catalog/tests', pattern='test_*.py')

    def test_occurrences_not_unique_ids_partition_the_original_nested_suite(self):
        class Case(unittest.TestCase):
            def runTest(self):
                pass
            def id(self):
                return 'duplicate'
        suite = unittest.TestSuite([unittest.TestSuite([Case(), Case()])])
        manifest = runner.describe(suite)
        self.assertEqual(manifest, [
            {'id': 'duplicate', 'occurrence': 0},
            {'id': 'duplicate', 'occurrence': 1},
        ])
        visited = []
        selected, indices = runner.select(suite, 2, visited)
        self.assertEqual(indices, [0, 1])
        self.assertIsInstance(list(selected)[0], unittest.TestSuite)
        result = unittest.TextTestRunner(stream=io.StringIO(), verbosity=2).run(selected)
        self.assertTrue(result.wasSuccessful())
        self.assertEqual(visited, indices)

    def test_class_fixtures_and_class_skip_are_not_missing_executions(self):
        events = []
        class Case(unittest.TestCase):
            @classmethod
            def setUpClass(cls):
                events.append('setup')
            @classmethod
            def tearDownClass(cls):
                events.append('teardown')
            def test_a(self): events.append('a')
            def test_b(self): events.append('b')
        class Skipped(unittest.TestCase):
            @classmethod
            def setUpClass(cls): raise unittest.SkipTest('class fixture skip')
            def test_a(self): self.fail('must not run')
            def test_b(self): self.fail('must not run')
        suite = unittest.TestSuite([
            unittest.defaultTestLoader.loadTestsFromTestCase(Case),
            unittest.defaultTestLoader.loadTestsFromTestCase(Skipped)])
        report = runner.run_partition(suite, 2, io.StringIO())
        self.assertTrue(report['successful'])
        self.assertFalse(report['stopped'])
        self.assertEqual(report['visited_indices'], [0, 1, 2, 3])
        self.assertEqual(report['tests_run'], 2)
        self.assertEqual(events, ['setup', 'a', 'b', 'teardown'])
        self.assertEqual(report['skips'], 1)
        def fresh():
            return unittest.TestSuite([
                unittest.defaultTestLoader.loadTestsFromTestCase(Case),
                unittest.defaultTestLoader.loadTestsFromTestCase(Skipped)])
        runner.verify(report['manifest'], [
            runner.run_partition(fresh(), 0, io.StringIO()),
            runner.run_partition(fresh(), 1, io.StringIO()), report])

    def test_module_fixtures_and_module_skip_follow_stdlib_behavior(self):
        import sys
        import types
        events = []
        module = types.ModuleType('partition_fixture_module')
        module.setUpModule = lambda: events.append('module-setup')
        module.tearDownModule = lambda: events.append('module-teardown')
        class Case(unittest.TestCase):
            __module__ = module.__name__
            @unittest.expectedFailure
            def test_expected_failure(self): self.fail('expected')
            @unittest.skip('decorator skip')
            def test_skip(self): self.fail('not executed')
        def fresh():
            return unittest.TestSuite([unittest.defaultTestLoader.loadTestsFromTestCase(Case)])
        with mock.patch.dict(sys.modules, {module.__name__: module}):
            report = runner.run_partition(fresh(), 2, io.StringIO())
            self.assertTrue(report['successful'])
            self.assertEqual(report['tests_run'], 2)
            self.assertEqual(report['visited_indices'], [0, 1])
            self.assertEqual(events, ['module-setup', 'module-teardown'])
            def skip_module(): raise unittest.SkipTest('module skip')
            module.setUpModule = skip_module
            report = runner.run_partition(fresh(), 2, io.StringIO())
            self.assertTrue(report['successful'])
            self.assertEqual(report['tests_run'], 0)
            self.assertEqual(report['visited_indices'], [0, 1])
            runner.verify(report['manifest'], [
                runner.run_partition(fresh(), 0, io.StringIO()),
                runner.run_partition(fresh(), 1, io.StringIO()), report])

    def test_loader_errors_failures_and_unexpected_success_are_not_dropped(self):
        class Bad(unittest.TestCase):
            def test_error(self): raise RuntimeError('synthetic')
            def test_failure(self): self.fail('synthetic')
            @unittest.expectedFailure
            def test_unexpected_success(self): pass
        loader = unittest.TestLoader()
        failed_import = loader.loadTestsFromName('no_such_catalog_partition_fixture')
        report = runner.run_partition(unittest.TestSuite([
            unittest.defaultTestLoader.loadTestsFromTestCase(Bad), failed_import]), 2, io.StringIO())
        self.assertFalse(report['successful'])
        self.assertEqual(report['errors'], 2)
        self.assertEqual(report['failures'], 1)
        self.assertEqual(report['unexpected_successes'], 1)
        self.assertEqual(report['visited_indices'], [0, 1, 2, 3])

    def test_early_stop_does_not_claim_unvisited_nested_leaves(self):
        class Stop(unittest.TestCase):
            def run(self, result):
                result.startTest(self)
                result.addSuccess(self)
                result.stop()
                result.stopTest(self)
            def runTest(self): pass
        suite = unittest.TestSuite([unittest.TestSuite([Stop(), Stop()])])
        report = runner.run_partition(suite, 2, io.StringIO())
        self.assertTrue(report['successful'])  # vanilla unittest success alone is insufficient
        self.assertTrue(report['stopped'])
        self.assertEqual(report['visited_indices'], [0])
        self.assertEqual(report['selected_indices'], [0, 1])

    def fake_suite(self):
        class Case(unittest.TestCase):
            def __init__(self, identity):
                super().__init__()
                self.identity = identity
            def id(self): return self.identity
            def runTest(self): pass
        return unittest.TestSuite([unittest.TestSuite([Case(identity)]) for identity in (
            'test_publication_git.Case.test_a', 'test_deploy_operation.Case.test_a',
            'other.Case.test_a', 'other.Case.test_a')])

    def fake_reports(self):
        return [runner.run_partition(self.fake_suite(), group, io.StringIO()) for group in range(3)]

    def test_exact_dynamic_manifests_and_completion_reject_sabotage(self):
        baseline = runner.describe(self.fake_suite())
        reports = self.fake_reports()
        runner.verify(baseline, reports)
        mutations = [
            lambda r: r[0]['manifest'].pop(),
            lambda r: r[1]['manifest'][0].update(id='changed'),
            lambda r: r[2]['selected_indices'].pop(),
            lambda r: r[2]['selected_indices'].append(2),
            lambda r: r[2]['selected_indices'].reverse(),
            lambda r: r[2]['selected_indices'].__setitem__(0, True),
            lambda r: r[2]['visited_indices'].pop(),
            lambda r: r[2].update(stopped=True),
            lambda r: r[2].update(successful=False),
        ]
        for mutate in mutations:
            reports = self.fake_reports()
            mutate(reports)
            with self.subTest(mutate=mutate), self.assertRaises(ValueError):
                runner.verify(baseline, reports)

    def test_parent_waits_all_children_before_reading_reports_even_nonzero(self):
        self.exercise_parent(statuses=[1, 0, 0], fail=True)
        self.exercise_parent(statuses=[0, 0, 0], fail=False)

    def test_parent_reaps_started_children_on_partial_launch_and_wait_error(self):
        self.exercise_parent(statuses=[0, 0, 0], launch_failure=1, fail=True)
        self.exercise_parent(statuses=[0, 0, 0], wait_failure=0, fail=True)

    def test_truncated_or_missing_report_is_not_success(self):
        self.exercise_parent(statuses=[0, 0, 0], malformed=True, fail=True)
        self.exercise_parent(statuses=[0, 0, 0], missing=True, fail=True)

    def test_retained_results_distinguish_class_skip_events_from_leaf_visits(self):
        class Case(unittest.TestCase):
            def test_a(self): pass
            def test_b(self): pass
        class Skipped(Case):
            @classmethod
            def setUpClass(cls): raise unittest.SkipTest('class skip event')
        def fresh():
            return unittest.TestSuite([
                unittest.defaultTestLoader.loadTestsFromTestCase(Case),
                unittest.defaultTestLoader.loadTestsFromTestCase(Skipped)])
        proof = self.exercise_parent([0, 0, 0], fail=False, suite_factory=fresh)
        self.assertEqual(proof['aggregate'], {
            'unittest_tests_run': 2, 'logical_leaf_visits': 4, 'skip_events': 1})
        self.assertEqual(proof['results'][2]['tests_run'], 2)
        self.assertEqual(proof['results'][2]['skips'], 1)
        self.assertIn('per-test skips', proof['semantics']['unittest_tests_run'])
        self.assertIn('multiple', proof['semantics']['skip_events'])
        self.assertIn('not test-body executions', proof['semantics']['logical_leaf_visits'])

    def test_invalid_result_counters_or_early_stop_never_emit_proof(self):
        for change in ({'errors': -1}, {'stopped': True}):
            with self.subTest(change=change):
                self.exercise_parent([0, 0, 0], fail=True,
                    mutate_reports=lambda reports: reports[2].update(change))

    def exercise_parent(self, statuses, fail, launch_failure=None, wait_failure=None,
                        malformed=False, missing=False, suite_factory=None, mutate_reports=None):
        from contextlib import redirect_stdout
        events = []
        factory = suite_factory or self.fake_suite
        with tempfile.TemporaryDirectory() as temporary:
            workspace = Path(temporary)
            roots = [workspace, workspace / 'partition-1', workspace / 'partition-2']
            for root in roots:
                for directory in ('repo', 'venv/bin', 'home', 'tmp', 'scratch'):
                    (root / directory).mkdir(parents=True, exist_ok=True)
            reports = [runner.run_partition(factory(), group, io.StringIO()) for group in range(3)]
            if mutate_reports is not None:
                mutate_reports(reports)
            children = []
            def launch(argv, **options):
                group = len(children)
                events.append(('launch', group))
                if group == launch_failure:
                    raise OSError('synthetic launch failure')
                self.assertEqual(options['cwd'], roots[group] / 'repo')
                self.assertEqual(argv[0], str(roots[group] / 'venv/bin/python'))
                self.assertEqual(argv[1:4], ['-B', '-m', 'tools.architecture.run_catalog_units'])
                self.assertNotIn('PYTHONPATH', options['env'])
                self.assertEqual(options['env']['HOME'], str(roots[group] / 'home'))
                self.assertEqual(options['env']['TMPDIR'], str(roots[group] / 'tmp'))
                self.assertEqual(options['env']['UNIT_WORKSPACE'], str(roots[group]))
                paths = options['env']['PATH'].split(os.pathsep)
                self.assertEqual(paths[0], str(roots[group] / 'venv/bin'))
                if group:
                    self.assertNotIn(str(roots[0] / 'venv/bin'), paths)
                self.assertTrue(options['close_fds'])
                self.assertNotIn('preexec_fn', options)
                report_path = Path(argv[-1])
                if not missing:
                    report_path.write_text('{' if malformed else json.dumps(reports[group]))
                class Child:
                    calls = 0
                    def wait(inner):
                        inner.calls += 1
                        events.append(('wait', group))
                        if group == wait_failure and inner.calls == 1:
                            raise OSError('synthetic wait failure')
                        return statuses[group]
                child = Child()
                children.append(child)
                return child
            real_read = runner.read_report
            def read(*args):
                self.assertEqual({e[1] for e in events if e[0] == 'wait'}, set(range(3)))
                return real_read(*args)
            with mock.patch.object(runner, 'discover', side_effect=factory), \
                 mock.patch.object(runner.subprocess, 'Popen', side_effect=launch), \
                 mock.patch.object(runner, 'read_report', side_effect=read), \
                 mock.patch.dict(os.environ, {'PYTHONPATH': 'must-not-leak',
                                              'PATH': str(workspace / 'venv/bin') + os.pathsep + os.environ['PATH']}):
                if fail:
                    output = io.StringIO()
                    with redirect_stdout(output), self.assertRaises((ValueError, OSError)):
                        runner.coordinate(workspace)
                    self.assertNotIn('Catalog unit coverage proof: ', output.getvalue())
                else:
                    output = io.StringIO()
                    with redirect_stdout(output):
                        runner.coordinate(workspace)
                    proof_line = next((line for line in output.getvalue().splitlines()
                                       if line.startswith('Catalog unit coverage proof: ')), None)
                    self.assertIsNotNone(proof_line)
                    proof = json.loads(proof_line.removeprefix('Catalog unit coverage proof: '))
                    self.assertEqual(proof['manifest'], runner.describe(factory()))
                    self.assertEqual(proof['selected_indices'], [r['selected_indices'] for r in reports])
                    self.assertEqual(proof['visited_indices'], [r['visited_indices'] for r in reports])
                    fields = ('group', 'tests_run', 'errors', 'failures', 'unexpected_successes',
                              'skips', 'stopped', 'successful')
                    self.assertEqual(proof['results'], [{key: r[key] for key in fields} for r in reports])
                    self.assertEqual(proof['aggregate'], {
                        'unittest_tests_run': sum(r['tests_run'] for r in reports),
                        'logical_leaf_visits': sum(len(r['visited_indices']) for r in reports),
                        'skip_events': sum(r['skips'] for r in reports)})
            self.assertTrue(all(child.calls >= 1 for child in children))
            launches = launch_failure + 1 if launch_failure is not None else 3
            self.assertEqual(events[:launches], [('launch', group) for group in range(launches)])
            if wait_failure is not None:
                self.assertEqual(children[wait_failure].calls, 2)
            self.assertEqual([event[1] for event in events if event[0] == 'launch'],
                             list(range(launch_failure + 1 if launch_failure is not None else 3)))
            return None if fail else proof

    def test_preflight_measures_real_closure_without_following_symlinks(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            repo, venv = root / 'repo', root / 'venv'
            repo.mkdir(); venv.mkdir()
            (repo / 'source').write_bytes(b'x' * 8193)
            (venv / 'python').symlink_to('/unavailable-system-python')
            measured = runner.closure_bytes(repo) + runner.closure_bytes(venv)
            self.assertGreaterEqual(measured, 5 * 4096)
            capacity = 3 * measured + runner.SCRATCH_RESERVE
            fake_stat = mock.Mock(f_frsize=4096, f_bavail=(capacity + 4095) // 4096)
            with mock.patch.object(runner.os, 'statvfs', return_value=fake_stat):
                runner.preflight(repo, venv, root)
            fake_stat.f_bavail = (capacity - 1) // 4096
            with mock.patch.object(runner.os, 'statvfs', return_value=fake_stat), \
                 self.assertRaisesRegex(ValueError, '1GiB tmpfs'):
                runner.preflight(repo, venv, root)

    def test_preflight_does_not_silently_ignore_unreadable_directories(self):
        def walk(root, *, followlinks, onerror=None):
            self.assertFalse(followlinks)
            if onerror:
                onerror(PermissionError('synthetic denied directory'))
            return iter(())
        with tempfile.TemporaryDirectory() as temporary, \
             mock.patch.object(runner.os, 'walk', side_effect=walk), \
             self.assertRaises(PermissionError):
            runner.closure_bytes(Path(temporary))

    def test_cli_runs_only_injected_fake_suite_and_writes_full_report(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'result.json'
            for group in range(3):
                with mock.patch('sys.argv', ['run_catalog_units', '--worker', str(group), '--report', str(path)]), \
                     mock.patch.object(runner, 'discover', side_effect=self.fake_suite):
                    self.assertEqual(runner.main(), 0)
                report = json.loads(path.read_text())
                self.assertEqual(report['manifest'], runner.describe(self.fake_suite()))
                self.assertEqual(report['visited_indices'], report['selected_indices'])
            report['stopped'] = True
            with mock.patch('sys.argv', ['run_catalog_units', '--worker', '2', '--report', str(path)]), \
                 mock.patch.object(runner, 'discover', side_effect=self.fake_suite), \
                 mock.patch.object(runner, 'run_partition', return_value=report):
                self.assertEqual(runner.main(), 1)

    def test_preflight_cli_does_not_discover_or_launch_tests(self):
        with mock.patch('sys.argv', ['run_catalog_units', '--preflight', 'repo', 'venv', 'workspace']), \
             mock.patch.object(runner, 'preflight') as preflight, \
             mock.patch.object(runner, 'discover') as discover, \
             mock.patch.object(runner.subprocess, 'Popen') as launch:
            self.assertEqual(runner.main(), 0)
            preflight.assert_called_once_with(Path('repo'), Path('venv'), Path('workspace'))
            discover.assert_not_called()
            launch.assert_not_called()

    def test_report_reader_is_bounded_and_rejects_invalid_json(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'report.json'
            for raw in ('{', 'x' * 101):
                path.write_text(raw)
                with self.assertRaises(ValueError): runner.read_report(path, 100)
