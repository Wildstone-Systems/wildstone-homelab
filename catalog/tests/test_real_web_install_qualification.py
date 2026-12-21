"""Fake-only safety tests: never contact Docker or provision a runtime."""
import importlib
import unittest
from unittest.mock import patch


class GuardTests(unittest.TestCase):
    def test_missing_opt_in_refuses_before_runtime_or_files(self):
        try:
            harness = importlib.import_module('catalog.tests.real_web_install_qualification')
        except ModuleNotFoundError:
            self.fail('hosted browser qualification guard is not implemented')
        with patch('subprocess.Popen', side_effect=AssertionError('runtime forbidden')):
            with self.assertRaisesRegex(harness.QualificationError, 'opt-in'):
                harness.require_hosted_runner(False, {})

    def test_only_hosted_ubuntu24_root_with_mount_capability_is_admitted(self):
        from catalog.tests import real_web_install_qualification as h
        env = dict(GITHUB_ACTIONS='true', RUNNER_ENVIRONMENT='github-hosted',
                   RUNNER_OS='Linux', ImageOS='ubuntu24', RUNNER_TEMP='/owned/scratch')
        for key in env:
            with self.subTest(key=key), self.assertRaises(h.QualificationError):
                h.require_hosted_runner(True, {k: v for k, v in env.items() if k != key},
                                        uid=0, capabilities=1 << 21)
        for uid, caps in ((1000, 1 << 21), (0, 0)):
            with self.assertRaises(h.QualificationError):
                h.require_hosted_runner(True, env, uid=uid, capabilities=caps)
        for key in ('DOCKER_HOST', 'DOCKER_CONTEXT', 'DOCKER_CONFIG', 'DOCKER_TLS_VERIFY', 'DOCKER_CERT_PATH'):
            with self.subTest(key=key), self.assertRaises(h.QualificationError):
                h.require_hosted_runner(True, dict(env, **{key: ''}), uid=0, capabilities=1 << 21)
        h.require_hosted_runner(True, env, uid=0, capabilities=1 << 21)


class EvidenceTests(unittest.TestCase):
    def test_runtime_rejects_each_wrong_mount_image_and_health(self):
        from catalog.tests import real_web_install_qualification as h
        import copy
        rules = [{'id': 'state', 'target': '/config', 'read_only': False},
                 {'id': 'archive', 'target': '/archive', 'read_only': True}]
        bindings = [{'id': 'state', 'path': '/owned/state'}, {'id': 'archive', 'path': '/owned/archive'}]
        app = {'Id': 'a' * 64, 'Config': {'Image': 'pinned', 'Labels': {
            'com.docker.compose.project': 'audiobookshelf',
            'com.docker.compose.service': 'audiobookshelf',
            'com.docker.compose.project.config_files': '/owned/compose.yaml'}},
            'State': {'Status': 'running', 'Health': {'Status': 'healthy'}, 'StartedAt': 'start'},
            'Mounts': [{'Type': 'bind', 'Source': b['path'], 'Destination': r['target'], 'RW': not r['read_only']}
                       for b, r in zip(bindings, rules)]}
        self.assertEqual(('a' * 64, 'start'), h.verify_runtime(app, 'pinned', rules, bindings, '/owned/compose.yaml'))
        for change in ('image', 'health', 'source', 'rw', 'extra', 'owner'):
            bad = copy.deepcopy(app)
            if change == 'image': bad['Config']['Image'] = 'other'
            if change == 'health': bad['State']['Health']['Status'] = 'unhealthy'
            if change == 'source': bad['Mounts'][0]['Source'] = '/foreign'
            if change == 'rw': bad['Mounts'][1]['RW'] = True
            if change == 'extra': bad['Mounts'].append(copy.deepcopy(bad['Mounts'][0]))
            if change == 'owner': bad['Config']['Labels']['com.docker.compose.project.config_files'] = '/foreign'
            with self.subTest(change=change), self.assertRaises(h.QualificationError):
                h.verify_runtime(bad, 'pinned', rules, bindings, '/owned/compose.yaml')

    def test_chromium_must_match_pinned_playwright_browser(self):
        from catalog.tests import real_web_install_qualification as h
        self.assertEqual('161.0.8219.4', h.verify_browser_version('161.0.8219.4'))
        with self.assertRaises(h.QualificationError): h.verify_browser_version('unreviewed')

    def test_first_run_requires_exact_false_not_welcome_or_falsy(self):
        from catalog.tests import real_web_install_qualification as h
        for value in (True, 0, None, 'false'):
            with self.subTest(value=value), self.assertRaises(h.QualificationError):
                h.verify_first_run({'app': 'audiobookshelf', 'serverVersion': '2.38.0', 'isInit': value})
        self.assertEqual({'server_version': '2.38.0', 'is_init': False},
                         h.verify_first_run({'app': 'audiobookshelf', 'serverVersion': '2.38.0', 'isInit': False}))

    def test_cleanup_preserves_foreign_container_and_replaced_mount(self):
        from catalog.tests import real_web_install_qualification as h
        commands = []
        foreign = {'Id': 'f' * 64, 'Config': {'Labels': {'com.docker.compose.project.config_files': '/foreign'}}}
        def docker(*args):
            commands.append(args)
            if args[0] == 'ps': return 'f' * 64
            if args[0] == 'inspect':
                import json
                return json.dumps([foreign])
            self.fail('foreign resource mutation')
        with self.assertRaises(h.QualificationError):
            h.cleanup_containers(docker, '/owned/compose.yaml')
        self.assertFalse(any(args[0] == 'rm' for args in commands))
        with self.assertRaises(h.QualificationError):
            h.verify_mount({'target': '/owned', 'source': 'tmpfs', 'fstype': 'tmpfs', 'id': 3},
                           {'target': '/owned', 'source': 'tmpfs', 'fstype': 'tmpfs', 'id': 4})


class RelayTests(unittest.TestCase):
    def test_private_readonly_relay_blocks_init_users_and_writes(self):
        from catalog.tests import real_web_install_qualification as h
        import http.client
        import http.server
        import threading
        seen = []
        class Native(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append(self.path)
                body = b'{"app":"audiobookshelf","serverVersion":"2.38.0","isInit":false}'
                self.send_response(200); self.send_header('Content-Length', str(len(body))); self.end_headers(); self.wfile.write(body)
            def log_message(self, *args): pass
        backend = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Native)
        relay = None
        thread = threading.Thread(target=backend.serve_forever, daemon=True); thread.start()
        try:
            relay = h.make_relay('127.0.0.1', backend.server_port)
            other = threading.Thread(target=relay.serve_forever, daemon=True); other.start()
            for method, path, expected in [('GET', '/status', 200), ('POST', '/init', 405),
                                            ('GET', '/api/users', 403), ('GET', '/init', 403)]:
                client = http.client.HTTPConnection('127.0.0.1', relay.server_port, timeout=2)
                client.request(method, path); response = client.getresponse()
                self.assertEqual(expected, response.status); response.read(); client.close()
            self.assertEqual(['/status'], seen)
            with self.assertRaises(h.QualificationError): h.make_relay('8.8.8.8', 80)
        finally:
            if relay:
                relay.shutdown(); relay.server_close(); other.join()
            backend.shutdown(); backend.server_close(); thread.join()


class WorkflowContractTests(unittest.TestCase):
    def test_exact_plan_review_rejects_rounding_wrong_stage_and_digest(self):
        from catalog.tests import real_web_install_qualification as h
        import hashlib
        import json
        plan = dict(result='planned', stage='publish', schema_version=2,
                    installation_mode='basic', fact=9876543210123456789)
        plan['digest'] = hashlib.sha256(h.canonical(plan)).hexdigest()
        h.verify_review(json.dumps(plan), plan, 'publish')
        for bad in (dict(plan, fact=9876543210123456000), dict(plan, stage='deploy'), dict(plan, digest='0'*64)):
            with self.assertRaises(h.QualificationError): h.verify_review(json.dumps(bad), plan, 'publish')
        with self.assertRaises(h.QualificationError): h.verify_review(json.dumps(plan), plan, 'deploy')

    def test_status_failure_is_not_retried_or_erased(self):
        from catalog.tests import real_web_install_qualification as h
        base = dict(result='complete', schema_version=2, installation_mode='basic',
                    handoff=dict(url_status='unverified', manual_setup='pending'))
        h.verify_continuity(base, base, base, ('id', 'time'), ('id', 'time'), [1], [1], {'file': b'a'}, {'file': b'a'})
        for fresh, after, ups, files in [(dict(base, result='recovery_required'), ('id', 'time'), [1], {'file': b'a'}),
                                       (base, ('id', 'later'), [1], {'file': b'a'}),
                                       (base, ('id', 'time'), [1, 2], {'file': b'a'}),
                                       (base, ('id', 'time'), [1], {'file': b'b'})]:
            with self.assertRaises(h.QualificationError):
                h.verify_continuity(base, fresh, base, ('id', 'time'), after, [1], ups, {'file': b'a'}, files)

    def test_execute_cannot_bypass_runtime_guard(self):
        from catalog.tests import real_web_install_qualification as h
        import argparse
        with patch.dict('os.environ', {}, clear=True), patch('subprocess.Popen', side_effect=AssertionError('runtime forbidden')):
            with self.assertRaisesRegex(h.QualificationError, 'opt-in'):
                h.execute(argparse.Namespace(allow_hosted_runtime=False))

    def test_browser_wheel_lock_is_printable_without_runtime(self):
        from catalog.tests import real_web_install_qualification as h
        import contextlib
        import io
        with patch('subprocess.Popen', side_effect=AssertionError('runtime forbidden')), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(0, h.main(['--print-browser-requirements']))
        text = out.getvalue()
        self.assertIn('playwright==1.66.1', text)
        self.assertIn('greenlet==3.3.0', text)
        self.assertEqual(5, text.count('--hash=sha256:'))

    def test_entrypoint_help_and_no_opt_in_never_launch_children(self):
        from catalog.tests import real_web_install_qualification as h
        import contextlib
        import io
        with patch('subprocess.Popen', side_effect=AssertionError('runtime forbidden')):
            with contextlib.redirect_stdout(io.StringIO()) as out:
                with self.assertRaises(SystemExit) as exit_: h.main(['--help'])
            self.assertEqual(0, exit_.exception.code)
            self.assertIn('--allow-hosted-runtime', out.getvalue())
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(2, h.main([]))
            self.assertEqual('refused', __import__('json').loads(out.getvalue())['result'])


class ExecutionFaultTests(unittest.TestCase):
    def test_lost_mount_readback_preserves_private_root_and_never_claims_cleanup(self):
        from catalog.tests import real_web_install_qualification as h
        import argparse
        import contextlib
        import io
        import os
        import stat
        import tempfile
        import types
        from pathlib import Path
        original_stat, original_read = Path.stat, Path.read_text
        calls = []
        def stat_(path, *args, **kwargs):
            if str(path) == '/var/run/docker.sock':
                return types.SimpleNamespace(st_dev=42, st_ino=43, st_mode=stat.S_IFSOCK)
            return original_stat(path, *args, **kwargs)
        def read_(path, *args, **kwargs):
            if str(path) == '/etc/os-release': return 'ID=ubuntu\nVERSION_ID="24.04"\n'
            return original_read(path, *args, **kwargs)
        def capture(argv, **kwargs):
            calls.append(argv)
            text, code = '', 0
            if argv[0] == '/reviewed/compose': text = '2.40.3'
            elif '-c' in argv: text = '6.0.3 1.66.1'
            elif argv[0] == '/usr/bin/findmnt': code = 1
            elif argv[0] not in ('/usr/bin/docker', '/usr/bin/mount'):
                self.fail('unexpected fake command')
            return types.SimpleNamespace(stdout=text, stderr='', returncode=code)
        with tempfile.TemporaryDirectory() as temp:
            args = argparse.Namespace(allow_hosted_runtime=True, browser_user='fixture',
                python='/reviewed/python', compose='/reviewed/compose', browser_cache='/reviewed/cache')
            with patch.object(h, 'require_hosted_runner'), patch.object(Path, 'stat', stat_), \
                 patch.object(Path, 'read_text', read_), patch.object(h.os, 'uname', return_value=types.SimpleNamespace(machine='x86_64')), \
                 patch.object(h.pwd, 'getpwnam', return_value=types.SimpleNamespace(pw_uid=1000, pw_gid=1000)), \
                 patch.object(h.os, 'chown'), patch.object(h.os, 'access', return_value=True), \
                 patch.dict(os.environ, {'RUNNER_TEMP': temp}), \
                 patch.object(h, 'load_transport', return_value=types.SimpleNamespace(run_capture=capture)), \
                 patch('subprocess.Popen', side_effect=AssertionError('real process forbidden')), \
                 contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(1, h.execute(args))
            report = __import__('json').loads(output.getvalue())
            self.assertEqual('failed', report['cleanup']['result'])
            self.assertTrue(list(Path(temp).glob('catalog-web-*')), 'uncertain mounted tree must be preserved')
            self.assertFalse(any(argv[0] == '/usr/bin/umount' for argv in calls))
            self.assertNotIn(temp, output.getvalue())


class BrowserDriverTests(unittest.TestCase):
    def test_async_catalog_then_two_independent_exact_review_clicks(self):
        from catalog.tests import real_web_install_qualification as h
        import contextlib
        import hashlib
        import json
        import os
        import tempfile
        import types
        from pathlib import Path
        for stage in ('publish', 'deploy'):
            events = []
            plan = dict(schema_version=2, installation_mode='basic', result='planned', stage=stage,
                        filesystem_ns=9876543210123456789)
            plan['digest'] = hashlib.sha256(h.canonical(plan)).hexdigest()
            expected = 'published' if stage == 'publish' else 'complete'
            result = {'result': expected}
            class Element:
                def __init__(self, name): self.name = name
                @property
                def first(self): return self
                def wait_for(self, **kwargs): events.append('catalog-ready')
                def count(self): return 6 if 'catalog-ready' in events else 0
                def fill(self, value): events.append('fill')
                def is_disabled(self): return 'confirmed' not in events
                def check(self): events.append('confirmed')
                def inner_text(self): return json.dumps(plan if self.name == '#plan-json' else result)
                def click(self):
                    if self.name.startswith('Approve '):
                        self_test.assertIn('confirmed', events)
                        self_test.assertIn('reviewed', events)
                    events.append(self.name)
            class Page:
                def set_default_timeout(self, value): pass
                def on(self, *args): pass
                def goto(self, url): events.append('navigation')
                def locator(self, selector): return Element(selector)
                def get_by_role(self, role, *, name, **kwargs): return Element(name)
                def get_by_label(self, name, **kwargs): return Element(name)
                def wait_for_function(self, *args, **kwargs): events.append('reviewed')
                @contextlib.contextmanager
                def expect_response(self, url, **kwargs):
                    value = {'result': 'published'} if url.endswith('/status') else result if url.endswith('/execute') else plan
                    yield types.SimpleNamespace(value=types.SimpleNamespace(json=lambda: value,
                        request=types.SimpleNamespace(post_data_json={'approval': {'stage': stage}} if url.endswith('/execute') else {'request_id': 'stable'})))
            self_test = self
            context = types.SimpleNamespace(new_page=lambda **kwargs: Page(), storage_state=lambda **kwargs: None)
            browser = types.SimpleNamespace(version='161.0.8219.4', new_context=lambda **kwargs: context, close=lambda: events.append('closed'))
            @contextlib.contextmanager
            def playwright():
                yield types.SimpleNamespace(chromium=types.SimpleNamespace(launch=lambda **kwargs: browser))
            fake = types.ModuleType('playwright.sync_api'); fake.sync_playwright = playwright
            with tempfile.TemporaryDirectory() as temp:
                spec = Path(temp) / 'spec.json'; spec.write_text('{"bindings":[]}')
                with patch.dict('sys.modules', {'playwright.sync_api': fake}), patch.object(h.os, 'geteuid', return_value=1000), \
                     patch.dict(os.environ, {'CATALOG_OWNED_BROWSER': '1'}):
                    observed = h.browser_step(stage, spec)
            self.assertEqual(expected, observed['result']['result'])
            self.assertIn('Approve ' + ('publication' if stage == 'publish' else 'deployment') + ' only', events)
            self.assertEqual('closed', events[-1])


if __name__ == '__main__':
    unittest.main()
