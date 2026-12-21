"""Three whole-module partitions of the default catalog unittest discovery."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import time
import unittest
from collections import Counter


def describe(suite):
    counts = Counter()
    rows = []
    def visit(node):
        if isinstance(node, unittest.TestSuite):
            for child in node:
                visit(child)
        else:
            identity = node.id()
            rows.append({'id': identity, 'occurrence': counts[identity]})
            counts[identity] += 1
    visit(suite)
    return rows


def group_for(identity):
    module = identity.split('.', 1)[0]
    return 0 if module == 'test_publication_git' else 1 if module == 'test_deploy_operation' else 2


def select(suite, group, completed):
    """Preserve nesting and observe suite visits, NOT executed test IDs.

    Observe iteration after each yielded item: stdlib class-fixture skips use
    continue without _removeTestAtIndex. Stop before yielding an unvisited item
    when shouldStop is set; delegate all fixture/result behavior to unittest.
    """
    class ObservedSuite(unittest.TestSuite):
        active_result = None

        def run(self, result, debug=False):
            self.active_result = result
            try:
                return super().run(result, debug)
            finally:
                self.active_result = None

        def __iter__(self):
            for index, item in enumerate(self._tests):
                result = self.active_result
                if result is not None and result.shouldStop:
                    return
                yield item
                if result is not None and not isinstance(item, unittest.TestSuite):
                    completed.append(self.indices[index])
    position = 0
    indices = []
    def prune(node):
        nonlocal position
        if isinstance(node, unittest.TestSuite):
            if type(node) is not unittest.TestSuite:
                raise ValueError('catalog discovery requires standard TestSuite nodes')
            children, tokens = [], []
            for child in node:
                token = position
                chosen = prune(child)
                if chosen is not None:
                    children.append(chosen)
                    tokens.append(token)
            result = ObservedSuite(children)
            result.indices = tokens
            return result
        token = position
        position += 1
        if group_for(node.id()) != group:
            return None
        indices.append(token)
        return node
    return prune(suite), indices


def discover():
    # Deliberately omit top_level_dir: this matches the original CLI exactly.
    return unittest.TestLoader().discover('catalog/tests', pattern='test_*.py')


def run_partition(suite, group, stream=None):
    manifest = describe(suite)
    visited = []
    selected, indices = select(suite, group, visited)
    result = unittest.TextTestRunner(stream=stream, verbosity=2).run(selected)
    return {
        'group': group, 'manifest': manifest, 'selected_indices': indices,
        'visited_indices': visited, 'successful': result.wasSuccessful(),
        'stopped': result.shouldStop, 'tests_run': result.testsRun,
        'errors': len(result.errors), 'failures': len(result.failures),
        'unexpected_successes': len(result.unexpectedSuccesses),
        'skips': len(result.skipped),
    }


def verify(baseline, reports):
    if len(reports) != 3:
        raise ValueError('catalog unit reports missing')
    union = []
    for group, report in enumerate(reports):
        expected = [i for i, row in enumerate(baseline) if group_for(row['id']) == group]
        if (type(report) is not dict or type(report.get('group')) is not int
                or report['group'] != group or report.get('manifest') != baseline
                or report.get('successful') is not True or report.get('stopped') is not False):
            raise ValueError('catalog unit manifest/result mismatch')
        for row in report['manifest']:
            if (type(row) is not dict or set(row) != {'id', 'occurrence'}
                    or type(row['id']) is not str or type(row['occurrence']) is not int):
                raise ValueError('catalog unit manifest shape mismatch')
        for key in ('selected_indices', 'visited_indices'):
            values = report.get(key)
            if type(values) is not list or any(type(i) is not int for i in values) or values != expected:
                raise ValueError('catalog unit occurrence coverage incomplete')
        if any(type(report.get(key)) is not int or report[key] < 0
               for key in ('tests_run', 'errors', 'failures', 'unexpected_successes', 'skips')):
            raise ValueError('catalog unit result shape mismatch')
        if (report['tests_run'] > len(expected) or report['errors'] or report['failures']
                or report['unexpected_successes']):
            raise ValueError('catalog unit result failed')
        union.extend(report['selected_indices'])
    if sorted(union) != list(range(len(baseline))):
        raise ValueError('catalog unit ordered union incomplete')


def read_report(path, maximum):
    with path.open('rb') as source:
        raw = source.read(maximum + 1)
    if len(raw) > maximum:
        raise ValueError('catalog unit report too large')
    return json.loads(raw)


def coordinate(workspace):
    baseline = describe(discover())
    (workspace / 'baseline.json').write_text(json.dumps(baseline) + '\n')
    roots = [workspace, workspace / 'partition-1', workspace / 'partition-2']
    children, statuses = [], []
    failure = None
    started = time.monotonic()
    # Do not leave another worker's writable venv as a PATH fallback.
    base_path = os.pathsep.join(part for part in os.environ['PATH'].split(os.pathsep)
                               if part != str(workspace / 'venv/bin'))
    try:
        for group, root in enumerate(roots):
            environment = dict(os.environ)
            environment.pop('PYTHONPATH', None)
            environment.update(HOME=str(root / 'home'), TMPDIR=str(root / 'tmp'),
                               UNIT_WORKSPACE=str(root), PYTHONDONTWRITEBYTECODE='1',
                               PATH=str(root / 'venv/bin') + os.pathsep + base_path)
            # Fresh interpreter exec; no preexec_fn, inherited test state or pool.
            children.append(subprocess.Popen([
                str(root / 'venv/bin/python'), '-B', '-m', 'tools.architecture.run_catalog_units',
                '--worker', str(group), '--report', str(root / 'result.json'),
            ], cwd=root / 'repo', env=environment, close_fds=True))
    except BaseException as exc:
        failure = exc
    finally:
        # Never let the first bad status/launch/interrupt abandon another child.
        statuses = [None] * len(children)
        pending = list(enumerate(children))
        while pending:
            group, child = pending.pop(0)
            try:
                statuses[group] = child.wait()
            except BaseException as exc:
                failure = failure or exc
                # Still join the other children, then retry this exact child.
                # The original job deadline remains the outer cancellation bound.
                pending.append((group, child))
    print(f'Catalog unit worker statuses: {statuses}; elapsed={time.monotonic() - started:.3f}s', flush=True)
    if failure is not None:
        raise ValueError('catalog unit worker launch/wait failed') from failure
    if len(statuses) != 3 or any(status != 0 for status in statuses):
        raise ValueError('catalog unit worker exit failed')
    maximum = 4 * len(json.dumps(baseline).encode()) + 65536
    reports = [read_report(root / 'result.json', maximum) for root in roots]
    verify(baseline, reports)
    # The private tmpfs disappears on namespace exit. Retain public case-ID /
    # occurrence evidence in the CI log, without uploading any fixture state.
    print('Catalog unit coverage proof: ' + json.dumps({
        'manifest': baseline,
        'selected_indices': [report['selected_indices'] for report in reports],
        'visited_indices': [report['visited_indices'] for report in reports],
        'results': [{key: report[key] for key in (
            'group', 'tests_run', 'errors', 'failures', 'unexpected_successes',
            'skips', 'stopped', 'successful')} for report in reports],
        'aggregate': {
            'unittest_tests_run': sum(report['tests_run'] for report in reports),
            'logical_leaf_visits': sum(len(report['visited_indices']) for report in reports),
            'skip_events': sum(report['skips'] for report in reports),
        },
        'semantics': {
            'unittest_tests_run': 'unittest testsRun includes per-test skips; not test-body executions',
            'logical_leaf_visits': 'suite leaves visited, including fixture skips; not test-body executions',
            'skip_events': 'unittest skip events; one class/module SkipTest can represent multiple visited leaves',
        },
    }), flush=True)
    print(f'Catalog units: {len(baseline)} occurrences; partitions '
          f'{[len(report["selected_indices"]) for report in reports]}; exact coverage complete', flush=True)


# Operational scratch headroom, NOT a measured peak-resource guarantee.
SCRATCH_RESERVE = 256 * 1024 * 1024


def closure_bytes(root):
    # Charge every object at >= one tmpfs page, without following venv symlinks.
    # Counting hardlinks repeatedly and rounded apparent size is conservative.
    def charge(path):
        info = path.lstat()
        return max(4096, ((info.st_size + 4095) // 4096) * 4096, info.st_blocks * 512)
    def unreadable(error):
        raise error
    total = charge(root)
    for directory, dirs, files in os.walk(root, followlinks=False, onerror=unreadable):
        total += sum(charge(Path(directory) / name) for name in dirs + files)
    return total


def preflight(repo, venv, workspace):
    repo_bytes, venv_bytes = closure_bytes(repo), closure_bytes(venv)
    state = os.statvfs(workspace)
    available = state.f_bavail * state.f_frsize
    required = 3 * (repo_bytes + venv_bytes) + SCRATCH_RESERVE
    print(f'Catalog unit tmpfs admission: repo={repo_bytes} venv={venv_bytes} '
          f'copies=3 reserve={SCRATCH_RESERVE} required={required} available={available}', flush=True)
    if required > available:
        raise ValueError('catalog unit closures/reserve do not fit unchanged 1GiB tmpfs')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--worker', type=int, choices=range(3))
    parser.add_argument('--report', type=Path)
    parser.add_argument('--preflight', nargs=3, type=Path, metavar=('REPO', 'VENV', 'WORKSPACE'))
    arguments = parser.parse_args()
    if arguments.preflight is not None:
        if arguments.worker is not None or arguments.report is not None:
            parser.error('--preflight cannot launch workers')
        preflight(*arguments.preflight)
        return 0
    if arguments.worker is None:
        if arguments.report is not None:
            parser.error('--report requires --worker')
        coordinate(Path(os.environ['UNIT_WORKSPACE']))
        return 0
    if arguments.report is None:
        parser.error('--worker requires --report')
    report = run_partition(discover(), arguments.worker)
    arguments.report.write_text(json.dumps(report) + '\n')
    return int(not report['successful'] or report['stopped']
               or report['visited_indices'] != report['selected_indices'])


if __name__ == '__main__':
    raise SystemExit(main())
