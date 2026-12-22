"""Public status under real owned filesystem activity; synthetic runtime only."""
import json
import subprocess
import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from catalog import storage_preflight as storage
from catalog.tests import test_web_install_http as fixture
from catalog.web_install import InstallController


class StorageStatusChurnTests(unittest.TestCase):
    _deployment = fixture.WorkflowTests._deployment
    setUp = fixture.WorkflowTests.setUp
    git = fixture.WorkflowTests.git
    module = fixture.WorkflowTests.module
    config = fixture.WorkflowTests.config
    raw = fixture.WorkflowTests.raw
    approval = fixture.WorkflowTests.approval
    post = fixture.WorkflowTests.post
    operation = fixture.WorkflowTests.operation

    def snapshot(self):
        paths = [self.repo / '.git/index', self.runtime_state,
                 *list((self.root / 'install-state').glob('*.json')),
                 *[p for p in (self.paths / 'config').rglob('*') if p.is_file()]]
        result = {}
        for path in paths:
            info = path.stat()
            result[str(path)] = (info.st_dev, info.st_ino, info.st_mode, info.st_uid,
                                 info.st_gid, info.st_size, info.st_mtime_ns,
                                 info.st_ctime_ns, path.read_bytes())
        return result

    def test_fresh_api_cli_and_duplicate_tolerate_namespace_activity_without_effects(self):
        from catalog.install_operation import _canonical, _sha
        publish = self.operation('plan/publish')
        self.assertEqual('planned', publish['result'], publish)
        value = self.operation('execute', fixture.encoded({
            'request': self.request, 'approval': json.loads(self.approval(publish))}))
        self.assertEqual('published', value['result'], value)
        deploy = self.operation('plan/deploy')
        self.assertEqual('planned', deploy['result'], deploy)
        # Preserve exactly the old published five-field identity/digest shape,
        # including GID. Private evidence is ephemeral, not a receipt migration.
        legacy_plan = dict(deploy)
        legacy_storage = []
        for entry in deploy['storage']:
            selected = Path(entry['path'])
            paths = [*reversed(selected.parents)]
            if entry['exists']:
                paths.append(selected)
            expected = []
            for path in paths:
                info = path.stat()
                expected.append([info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_gid])
            self.assertEqual(expected, entry['chain'])
            legacy_storage.append(dict(entry, chain=expected))
        legacy_plan['storage'] = legacy_storage
        legacy_plan.pop('digest')
        self.assertEqual(deploy['digest'], _sha(_canonical(legacy_plan)))
        approval = json.loads(self.approval(deploy, stage='deploy'))
        complete = self.operation('execute', fixture.encoded({'request': self.request, 'approval': approval}))
        self.assertEqual('complete', complete['result'], complete)
        self.assertEqual('basic_ready', complete['install_phase'])
        before = self.snapshot()
        for name, raw in [('backend.json', _canonical(self.config_values)), ('request.json', self.raw())]:
            path = self.root / name
            path.write_bytes(raw)
            path.chmod(0o600)
        for parent in (self.paths, self.paths / 'metadata'):
            with self.subTest(parent=parent.name):
                marker = parent / 'ordinary-app-file'
                calls = []
                def create(name):
                    if name == 'captured' and not calls:
                        marker.write_bytes(b'ordinary application data')
                        calls.append(name)
                # Deterministic real namespace change inside the actual reader.
                try:
                    with patch.object(storage, '_phase', side_effect=create):
                        self.assertEqual(complete, InstallController(self.config()).status(self.raw()))
                    self.assertEqual(['captured'], calls)
                finally:
                    marker.unlink(missing_ok=True)
                # Fresh CLI process cannot inherit the phase hook: ordinary
                # concurrent create/unlink activity exercises its production path.
                stop, started = threading.Event(), threading.Event()
                iterations, errors = [], []
                def worker():
                    try:
                        while not stop.is_set():
                            marker.write_bytes(b'ordinary application data')
                            marker.unlink()
                            iterations.append(1)
                            started.set()
                            stop.wait(0.001)
                    except Exception as error:
                        errors.append(type(error).__name__)
                        started.set()
                thread = threading.Thread(target=worker)
                thread.start()
                try:
                    self.assertTrue(started.wait(5))
                    result = subprocess.run([
                        sys.executable, '-B', '-m', 'catalog', 'install-status',
                        '--backend-config', str(self.root / 'backend.json'),
                        '--request', str(self.root / 'request.json')],
                        cwd=Path(__file__).resolve().parents[2], capture_output=True, text=True, timeout=60)
                    self.assertEqual(0, result.returncode, result.stdout)
                    self.assertEqual(complete, json.loads(result.stdout))
                    duplicate = self.operation('execute', fixture.encoded({
                        'request': self.request, 'approval': approval}))
                    self.assertEqual(complete, duplicate)
                finally:
                    stop.set()
                    thread.join()
                    marker.unlink(missing_ok=True)
                self.assertFalse(errors, errors)
                self.assertGreater(len(iterations), 1)
                self.assertEqual(before, self.snapshot())
        self.assertEqual(before, self.snapshot())
        self.assertEqual(1, sum('up' in json.loads(line) for line in self.compose_log.read_text().splitlines()))
        self.assertEqual([], self.homarr.posts)


if __name__ == '__main__':
    unittest.main()
