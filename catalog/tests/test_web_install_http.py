"""Local HTTP boundary and disposable Git/Compose + SYNTHETIC runtime tests.

No live Docker daemon, household data, or production credentials are used.
"""
import http.client
import json
from pathlib import Path
import threading
import unittest
from unittest.mock import patch

from catalog import web_server
from catalog.tests import test_web_install as controller_fixture


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()


class HTTPTests(unittest.TestCase):
    def setUp(self):
        fixture = controller_fixture.ControllerTests()
        fixture.setUp()
        self.request = fixture.request
        from dataclasses import replace
        config = replace(fixture.config, catalog_path=str(web_server.DEFAULT_CATALOG),
                         catalog_source_root=str(web_server.DEFAULT_CATALOG.parent))
        self.server = web_server.create_server(port=0, backend_config=config)
        self.addCleanup(self.server.server_close)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.thread.join)
        self.addCleanup(self.server.shutdown)

    def post(self, path, body=None, headers=None):
        authority = f'127.0.0.1:{self.server.server_port}'
        h = {'Origin': 'http://' + authority, 'Sec-Fetch-Site': 'same-origin',
             'Content-Type': 'application/json', 'X-Wildstone-Operator': '1'}
        if headers:
            for key, value in headers.items():
                if value is None:
                    h.pop(key, None)
                else:
                    h[key] = value
        connection = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=90)
        connection.request('POST', path, encoded(self.request) if body is None else body, h)
        response = connection.getresponse()
        result = response.status, dict(response.getheaders()), response.read()
        connection.close()
        return result

    def test_configured_transport_delegates_exact_plan_without_approval_or_chaining(self):
        artifact = {'result': 'planned', 'digest': 'a' * 64, 'stage': 'publish'}
        with patch.object(self.server.controller, 'plan', return_value=artifact) as plan, \
                patch.object(self.server.controller, 'execute') as execute:
            code, headers, raw = self.post('/api/install/plan/publish')
        self.assertEqual(200, code)
        self.assertEqual(artifact, json.loads(raw))
        plan.assert_called_once_with(encoded(self.request), stage='publish')
        execute.assert_not_called()
        self.assertNotIn('Access-Control-Allow-Origin', headers)


    def test_configured_catalog_exposes_only_nonsecret_wizard_authority(self):
        data = json.loads(self.server.catalog_bytes)
        app = next(a for a in data['apps'] if a['id'] == 'audiobookshelf')
        self.assertTrue(app['install_enabled'])
        self.assertEqual(64, len(app['catalog_digest']))
        self.assertEqual('https://audiobooks.wildstone.home.arpa', app['application_origin'])
        self.assertEqual(self.request['designated_host'], data['designated_host'])
        self.assertTrue(all(not a['install_enabled'] for a in data['apps'] if a['id'] != 'audiobookshelf'))
        for private in ('/unused/', 'docker_endpoint', 'homarr_key_file', 'repository_root'):
            self.assertNotIn(private, self.server.catalog_bytes.decode())

    def test_cli_loader_uses_private_file_contract(self):
        import tempfile
        from dataclasses import asdict
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'backend.json'
            value = asdict(self.server.controller._config)
            value.pop('credential_provider')
            path.write_bytes(encoded(value))
            path.chmod(0o600)
            config = web_server.load_backend_config(path)
            self.assertEqual(value['observing_host'], config.observing_host)
            path.chmod(0o644)
            with self.assertRaises(ValueError):
                web_server.load_backend_config(path)
            path.chmod(0o600)
            path.write_text('{"observing_host":"a","observing_host":"b"}')
            with self.assertRaises(ValueError):
                web_server.load_backend_config(path)

    def test_cli_launch_uses_private_backend_and_refuses_catalog_override(self):
        import select
        import signal
        import subprocess
        import sys
        import tempfile
        from dataclasses import asdict
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'backend.json'
            value = asdict(self.server.controller._config)
            value.pop('credential_provider')
            path.write_bytes(encoded(value))
            path.chmod(0o600)
            args = [sys.executable, '-B', '-m', 'catalog.web_server', '--port', '0', '--backend-config', str(path)]
            refused = subprocess.run(args + ['--catalog-path', str(web_server.DEFAULT_CATALOG)],
                                     capture_output=True, text=True, timeout=10)
            self.assertEqual(2, refused.returncode)
            process = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                ready, _, _ = select.select([process.stdout], [], [], 10)
                self.assertTrue(ready, 'CLI did not print its startup address')
                line = process.stdout.readline().strip()
                self.assertTrue(line.startswith('Administrator installation catalog: http://127.0.0.1:'), line)
                port = int(line.rsplit(':', 1)[1])
                connection = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
                connection.request('GET', '/api/catalog')
                response = connection.getresponse()
                self.assertEqual(200, response.status)
                data = json.loads(response.read())
                connection.close()
                self.assertTrue(data['backend_configured'])
                self.assertTrue(next(a for a in data['apps'] if a['id'] == 'audiobookshelf')['install_enabled'])
                process.send_signal(signal.SIGINT)
                _, stderr = process.communicate(timeout=5)
                self.assertEqual(0, process.returncode, stderr)
                self.assertEqual('', stderr)
            finally:
                if process.poll() is None:
                    process.terminate()
                    process.communicate(timeout=5)

    def test_mutations_require_exact_host_origin_fetch_site_and_custom_header(self):
        invalid = [
            {'Host': 'outside.invalid'}, {'Host': 'localhost:' + str(self.server.server_port)},
            {'Origin': None}, {'Origin': 'null'}, {'Origin': 'https://outside.invalid'},
            {'Sec-Fetch-Site': 'cross-site'}, {'Sec-Fetch-Site': 'same-site'},
            {'X-Wildstone-Operator': None}, {'X-Wildstone-Operator': '0'},
            {'Content-Type': 'text/plain'}, {'Transfer-Encoding': 'chunked'},
        ]
        with patch.object(self.server.controller, 'plan') as plan:
            for headers in invalid:
                with self.subTest(headers=headers):
                    self.assertIn(self.post('/api/install/plan/publish', headers=headers)[0], (400, 403, 415))
        plan.assert_not_called()

    def test_closed_bounded_transport_and_redacted_errors(self):
        with patch.object(self.server.controller, 'execute') as execute, \
                patch.object(self.server.controller, 'plan') as plan:
            for raw in (b'{}', b'[]', b'{', b'{"request":{},"approval":{},"backend_config":{}}',
                        b'{"request":{},"request":{},"approval":{}}'):
                self.assertEqual(400, self.post('/api/install/execute', raw)[0])
            self.assertEqual(413, self.post('/api/install/plan/publish', b' ' * 16385)[0])
            self.assertEqual(413, self.post('/api/install/execute', b' ' * 20481)[0])
            self.assertEqual(400, self.post('/api/install/plan/publish', b'{}', {'Content-Length': '-1'})[0])
            for path in ('/api/install/plan/all', '/api/install/plan/publish?stage=deploy',
                         '/api/install/execute/../status', '/api/install/backend-config'):
                self.assertIn(self.post(path)[0], (404, 405))
        execute.assert_not_called()
        plan.assert_not_called()
        with patch.object(self.server.controller, 'status', side_effect=RuntimeError('PRIVATE sentinel')):
            code, _, raw = self.post('/api/install/status')
        self.assertEqual(503, code)
        self.assertNotIn(b'PRIVATE', raw)
        self.assertIn(b'unknown', raw)

    def test_unconfigured_backend_never_accepts_operations(self):
        self.server.controller = None
        for route in ('plan/publish', 'plan/deploy', 'execute', 'status'):
            self.assertEqual(503, self.post('/api/install/' + route)[0])

    def test_duplicate_framing_headers_and_truncated_body_never_delegate(self):
        import socket
        authority = f'127.0.0.1:{self.server.server_port}'
        base = [f'Host: {authority}', f'Origin: http://{authority}',
                'Sec-Fetch-Site: same-origin', 'X-Wildstone-Operator: 1',
                'Content-Type: application/json', 'Content-Length: 2']
        variants = [base + [extra] for extra in base]
        variants += [[line for line in base if not line.startswith('Content-Length:')],
                     [line.replace('Content-Length: 2', 'Content-Length: 10') for line in base]]
        with patch.object(self.server.controller, 'plan') as plan:
            for headers in variants:
                with self.subTest(headers=headers):
                    with socket.create_connection(('127.0.0.1', self.server.server_port), timeout=5) as connection:
                        raw = 'POST /api/install/plan/publish HTTP/1.1\r\n' + '\r\n'.join(headers) + '\r\n\r\n{}'
                        connection.sendall(raw.encode())
                        connection.shutdown(socket.SHUT_WR)
                        response = http.client.HTTPResponse(connection)
                        response.begin()
                        self.assertIn(response.status, (400, 403, 415))
                        response.read()
        plan.assert_not_called()

    def test_execute_keeps_exact_explicit_approval_and_status_is_separate(self):
        approval = {'schema_version': 1, 'stage': 'deploy', 'request_id': self.request['request_id'],
                    'request_digest': 'a' * 64, 'plan_digest': 'b' * 64}
        with patch.object(self.server.controller, 'execute', return_value={'result': 'recovery_required'}) as execute, \
                patch.object(self.server.controller, 'status') as status, \
                patch.object(self.server.controller, 'plan') as plan:
            code, _, raw = self.post('/api/install/execute', encoded({'request': self.request, 'approval': approval}))
        self.assertEqual((200, {'result': 'recovery_required'}), (code, json.loads(raw)))
        args = execute.call_args.args
        self.assertEqual(self.request, json.loads(args[0]))
        self.assertEqual(approval, json.loads(args[1]))
        plan.assert_not_called()
        status.assert_not_called()


@unittest.skipUnless(__import__('os').environ.get('CATALOG_BROWSER_TEST') == '1',
                     'Opt in: CATALOG_BROWSER_TEST=1; Playwright + Chromium, no live runtime')
class BrowserSafetyTests(unittest.TestCase):
    setUp = HTTPTests.setUp

    def browser(self, playwright):
        import os
        options = {'headless': True}
        if os.environ.get('CATALOG_CHROMIUM'):
            options['executable_path'] = os.environ['CATALOG_CHROMIUM']
        return playwright.chromium.launch(**options)

    def test_refusal_correction_unknown_transport_and_recovery_stop(self):
        from playwright.sync_api import sync_playwright, expect
        with sync_playwright() as playwright:
            browser = self.browser(playwright)
            page = browser.new_page(viewport={'width': 1100, 'height': 900})
            page.goto(f'http://127.0.0.1:{self.server.server_port}')
            page.get_by_role('button', name='Configure Audiobookshelf', exact=True).click()
            selected = next(a for a in json.loads(self.server.catalog_bytes)['apps'] if a['id'] == 'audiobookshelf')
            for binding in selected['bindings']:
                page.locator(f'[name="binding-{binding["id"]}"]').fill('/fixture/' + binding['id'])
            with patch.object(self.server.controller, 'execute') as execute, \
                    patch.object(self.server.controller, 'plan', return_value={'result': 'refused', 'state': 'unchanged'}):
                page.get_by_role('button', name='Review publication plan', exact=True).click()
                expect(page.locator('#operation-json')).to_contain_text('refused')
                expect(page.locator('#approve-plan')).to_have_count(0)
                expect(page.locator('[name="binding-config"]')).to_be_enabled()
                page.locator('[name="binding-config"]').fill('/fixture/corrected')
                with patch.object(self.server.controller, 'plan', side_effect=RuntimeError('PRIVATE backend failure')):
                    page.get_by_role('button', name='Review publication plan', exact=True).click()
                    expect(page.locator('#install-message')).to_contain_text('Outcome unknown')
                expect(page.get_by_role('button', name='Review publication plan', exact=True)).to_be_disabled()
                expect(page.locator('#observed-json')).to_contain_text('Unknown')
                with patch.object(self.server.controller, 'status', return_value={'result': 'recovery_required', 'state': 'unknown'}):
                    page.get_by_role('button', name='Fetch fresh status', exact=True).click()
                    expect(page.locator('#observed-json')).to_contain_text('recovery_required')
                expect(page.get_by_role('button', name='Review publication plan', exact=True)).to_be_disabled()
                expect(page.get_by_role('button', name='Review fresh deployment plan', exact=True)).to_be_disabled()
                execute.assert_not_called()
            page.get_by_role('button', name='Close application details').click()
            page.get_by_role('tab', name='Installed · Unknown').click()
            expect(page.locator('#results')).to_contain_text('recovery_required')
            expect(page.locator('#results')).to_contain_text('Not a full-host inventory')
            browser.close()

    def test_readonly_candidates_search_and_mobile_layout(self):
        from playwright.sync_api import sync_playwright, expect
        self.server.controller = None
        self.server.catalog_bytes = encoded(web_server.catalog_document())
        with sync_playwright() as playwright:
            browser = self.browser(playwright)
            page = browser.new_page(viewport={'width': 390, 'height': 844})
            page.goto(f'http://127.0.0.1:{self.server.server_port}')
            expect(page.locator('.app-row')).to_have_count(6)
            expect(page.locator('.configure:disabled')).to_have_count(6)
            self.assertTrue(page.evaluate('document.documentElement.scrollWidth <= innerWidth'))
            page.get_by_role('searchbox', name='Search catalog').fill('Navidrome')
            expect(page.locator('.app-row')).to_have_count(1)
            page.get_by_role('button', name='View Navidrome details').click()
            expect(page.get_by_role('dialog')).to_contain_text('Installation unavailable')
            expect(page.locator('#install-form')).to_have_count(0)
            browser.close()


class WorkflowTests(unittest.TestCase):
    from catalog.tests import test_deploy_operation as _deployment
    git = _deployment.DeploymentTests.git
    module = _deployment.DeploymentTests.module
    config = _deployment.DeploymentTests.config
    raw = _deployment.DeploymentTests.raw
    approval = _deployment.DeploymentTests.approval

    def setUp(self):
        self._deployment.DeploymentTests.setUp(self)
        self._deployment.DeploymentTests.fixture(self)
        self.request['schema_version'] = 2
        self.request['options'] = {k: self.request['options'][k] for k in ('application_origin', 'timezone')}
        self.config_values.pop('homarr_key_file')
        self.server = web_server.create_server(port=0, backend_config=self.config())
        self.addCleanup(self.server.server_close)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.thread.join)
        self.addCleanup(self.server.shutdown)

    post = HTTPTests.post

    def operation(self, path, body=None):
        code, _, raw = self.post('/api/install/' + path, body)
        self.assertEqual(200, code, raw)
        return json.loads(raw)

    def test_real_controller_http_basic_workflow_with_synthetic_runtime(self):
        from catalog.web_install import InstallController
        early = self.operation('plan/deploy')
        self.assertEqual('refused', early['result'])
        plan = self.operation('plan/publish')
        self.assertEqual('planned', plan['result'], plan)
        self.assertEqual(InstallController(self.config()).plan(self.raw()), plan)
        self.assertFalse((self.repo / 'projects/audiobookshelf').exists())
        approval = json.loads(self.approval(plan))
        approval['plan_digest'] = '0' * 64
        self.assertEqual('refused', self.operation('execute', encoded({'request': self.request, 'approval': approval}))['result'])
        approval = json.loads(self.approval(plan))
        published = self.operation('execute', encoded({'request': self.request, 'approval': approval}))
        self.assertEqual('published', published['result'], published)
        self.assertEqual(published, self.operation('status'))
        self.assertFalse(any('up' in json.loads(line) for line in self.compose_log.read_text().splitlines()))
        deploy = self.operation('plan/deploy')
        self.assertEqual('planned', deploy['result'], deploy)
        self.assertEqual('deploy', deploy['stage'])
        self.assertNotEqual(plan['digest'], deploy['digest'])
        wrong = dict(approval, stage='deploy')
        self.assertEqual('refused', self.operation('execute', encoded({'request': self.request, 'approval': wrong}))['result'])
        approval = json.loads(self.approval(deploy, stage='deploy'))
        complete = self.operation('execute', encoded({'request': self.request, 'approval': approval}))
        self.assertEqual('complete', complete['result'], complete)
        self.assertEqual('unverified', complete['handoff']['url_status'])
        self.assertEqual('pending', complete['handoff']['manual_setup'])
        self.assertEqual(4, len(complete['handoff']['backup_roots']))
        self.assertEqual(complete, InstallController(self.config()).status(self.raw()))
        self.assertEqual(complete, self.operation('status'))
        self.assertEqual([], self.homarr.posts)

    @unittest.skipUnless(__import__('os').environ.get('CATALOG_BROWSER_TEST') == '1',
                         'Opt in: CATALOG_BROWSER_TEST=1; requires Playwright + Chromium, synthetic runtime only')
    def test_browser_separate_approvals_reload_and_fresh_status(self):
        import os
        from playwright.sync_api import sync_playwright, expect
        with sync_playwright() as playwright:
            options = {'headless': True}
            if os.environ.get('CATALOG_CHROMIUM'):
                options['executable_path'] = os.environ['CATALOG_CHROMIUM']
            browser = playwright.chromium.launch(**options)
            # Playwright's context closes the owned browser even on assertion failure.
            page = browser.new_page(viewport={'width': 1360, 'height': 980})
            errors = []
            page.on('pageerror', lambda error: errors.append(str(error)))
            url = f'http://127.0.0.1:{self.server.server_port}'
            page.goto(url)
            page.get_by_role('button', name='Configure Audiobookshelf', exact=True).click()
            for binding in self.request['bindings']:
                page.locator(f'[name="binding-{binding["id"]}"]').fill(binding['path'])
            page.get_by_label('Timezone', exact=True).fill('America/Chicago')
            with page.expect_response(url + '/api/install/plan/publish', timeout=90000) as response:
                page.get_by_role('button', name='Review publication plan', exact=True).click()
            returned = response.value.json()
            submitted = response.value.request.post_data_json
            self.assertEqual('planned', returned['result'], returned)
            self.request = submitted
            expect(page.locator('#plan-json')).to_contain_text('"stage": "publish"', timeout=90000)
            publication = json.loads(page.locator('#plan-json').inner_text())
            self.assertEqual(returned, publication)
            self.assertFalse((self.repo / 'projects/audiobookshelf').exists())
            expect(page.locator('#approve-plan')).to_be_disabled()
            page.get_by_label('I reviewed this exact plan and approve this stage only.').check()
            page.get_by_role('button', name='Approve publication only', exact=True).click()
            expect(page.locator('#observed-json')).to_contain_text('"result": "published"', timeout=90000)
            self.assertFalse(any('up' in json.loads(line) for line in self.compose_log.read_text().splitlines()))
            page.reload()
            page.get_by_role('button', name='Configure Audiobookshelf', exact=True).click()
            expect(page.get_by_role('button', name='Review publication plan', exact=True)).to_be_disabled()
            page.get_by_role('button', name='Fetch fresh status', exact=True).click()
            expect(page.locator('#observed-json')).to_contain_text('"result": "published"', timeout=90000)
            with page.expect_response(url + '/api/install/plan/deploy', timeout=90000) as response:
                page.get_by_role('button', name='Review fresh deployment plan', exact=True).click()
            expect(page.locator('#plan-json')).to_contain_text('"stage": "deploy"', timeout=90000)
            deploy = json.loads(page.locator('#plan-json').inner_text())
            self.assertEqual(response.value.json(), deploy)
            import hashlib
            for artifact in (publication, deploy):
                unsigned = {k: v for k, v in artifact.items() if k != 'digest'}
                self.assertEqual(artifact['digest'], hashlib.sha256(encoded(unsigned)).hexdigest())
            saved = json.loads(page.evaluate("localStorage.getItem('wildstone-basic-request-v2')"))
            self.assertEqual(submitted, saved)
            self.assertEqual(publication['request']['request_id'], deploy['request']['request_id'])
            self.assertNotEqual(publication['digest'], deploy['digest'])
            expect(page.locator('#approve-plan')).to_be_disabled()
            page.get_by_label('I reviewed this exact plan and approve this stage only.').check()
            page.get_by_role('button', name='Approve deployment only', exact=True).click()
            expect(page.locator('#observed-json')).to_contain_text('"result": "complete"', timeout=90000)
            expect(page.locator('#handoff')).to_contain_text('unverified')
            expect(page.locator('#handoff')).to_contain_text('Native first-run')
            self.assertEqual('complete', fresh_controller_status(self))
            if os.environ.get('CATALOG_SCREENSHOT'):
                page.screenshot(path=os.environ['CATALOG_SCREENSHOT'], full_page=True)
            state = json.loads(self.runtime_state.read_bytes())
            state['health'] = 'unhealthy'
            self.runtime_state.write_bytes(encoded(state))
            page.get_by_role('button', name='Fetch fresh status', exact=True).click()
            expect(page.locator('#observed-json')).to_contain_text('recovery_required', timeout=90000)
            expect(page.get_by_role('button', name='Review fresh deployment plan', exact=True)).to_be_disabled()
            self.assertEqual([], errors)
            self.assertEqual([], self.homarr.posts)
            browser.close()


def fresh_controller_status(fixture):
    from catalog.web_install import InstallController
    return InstallController(fixture.config()).status(fixture.raw())['result']


if __name__ == '__main__':
    unittest.main()
