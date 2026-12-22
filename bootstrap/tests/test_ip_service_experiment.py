"""Fake-only safety checks; hosted experiment is NEVER run by test discovery."""
import unittest
from unittest import mock


class ExperimentTests(unittest.TestCase):
    def test_local_or_unconfirmed_execution_refuses_before_any_process(self):
        from bootstrap.tests import real_ip_service_access as experiment
        with mock.patch('subprocess.Popen', side_effect=AssertionError('no process')), \
                mock.patch('socket.socket', side_effect=AssertionError('no socket')):
            for env, confirmed in [({}, True), ({'GITHUB_ACTIONS': 'true', 'RUNNER_ENVIRONMENT': 'self-hosted'}, True),
                    ({'GITHUB_ACTIONS': 'true', 'RUNNER_ENVIRONMENT': 'github-hosted'}, False)]:
                with self.subTest(env=env), self.assertRaises(ValueError):
                    experiment.authorize_hosted_fixture(env, confirmed)

    def test_browser_boundary_allows_only_launchpad_reads_and_named_https_apps(self):
        from bootstrap.tests import real_ip_service_access as experiment
        ingress = '192.168.50.10'
        origins = {'homarr': 'https://wildstone.home.arpa',
                   'arcane': 'https://arcane.wildstone.home.arpa'}
        for url, method, allowed in [
            ('http://192.168.50.10/', 'GET', True),
            ('http://192.168.50.10/wildstone-local-root.crt', 'GET', True),
            ('http://192.168.50.10/api/auth/login', 'POST', False),
            ('https://192.168.50.10/api/auth/login', 'POST', False),
            ('https://192.168.50.10:8443/api/auth/login', 'POST', False),
            ('https://wildstone.home.arpa/', 'GET', True),
            ('https://arcane.wildstone.home.arpa/api/auth/login', 'POST', True),
            ('https://8.8.8.8/', 'GET', False),
            ('https://192.168.50.10.evil.invalid/', 'GET', False),
            ('https://192.168.50.10:3552/', 'GET', False),
        ]:
            with self.subTest(url=url):
                self.assertIs(experiment.browser_request_allowed(ingress, origins, method, url), allowed)

    def test_hosted_compose_pin_is_system_wide_and_verified_by_actual_runtime(self):
        from pathlib import Path
        text = (Path(__file__).resolve().parents[2] / '.github/workflows/ip-service-access.yml').read_text()
        start = text.find('      - name: Install and verify reviewed system Docker Compose\n')
        self.assertGreaterEqual(start, 0, 'hosted runtime Compose pin missing')
        end = text.index('      - name:', start + 10)
        step = text[start:end]
        self.assertLess(start, text.index('      - name: Prepare bounded browser dependencies'))
        for required in (
            'v=v2.40.3',
            'dba9d98e1ba5bfe11d88c99b9bd32fc4a0624a30fafe68eea34d61a3e42fd372',
            'sha256sum -c -',
            'sudo install -m 0755 "$download" /usr/local/lib/docker/cli-plugins/docker-compose',
            'sudo install -m 0755 "$download" /usr/libexec/docker/cli-plugins/docker-compose',
            'cmp "$download" /usr/local/lib/docker/cli-plugins/docker-compose',
            'cmp "$download" /usr/libexec/docker/cli-plugins/docker-compose',
            'test "$(env -u DOCKER_CONFIG HOME=/nonexistent docker compose version --short)" = "${v#v}"',
            "foundation.Runtime().run(('docker', 'compose', 'version', '--short'))",
        ):
            self.assertIn(required, step)
        self.assertNotIn('$HOME/.docker', step)
        # Exercise the actual production command/environment seam without Docker.
        import subprocess
        from bootstrap import foundation
        with mock.patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess(
                ('docker', 'compose', 'version', '--short'), 0, b'2.40.3\n', b'')) as run:
            self.assertEqual(foundation.Runtime().run(('docker', 'compose', 'version', '--short')), b'2.40.3\n')
        self.assertEqual(run.call_args.args[0], ('docker', 'compose', 'version', '--short'))
        self.assertEqual(run.call_args.kwargs['env'], foundation.SAFE_ENV)
        self.assertEqual(run.call_args.kwargs['env']['HOME'], '/nonexistent')
        self.assertNotIn('DOCKER_CONFIG', run.call_args.kwargs['env'])

    def test_experiment_is_opt_in_and_uses_extracted_production_imports(self):
        from pathlib import Path
        root = Path(__file__).resolve().parents[2]
        workflow = root / '.github/workflows/ip-service-access.yml'
        self.assertTrue(workflow.exists(), 'isolated real-app experiment job missing')
        text = workflow.read_text()
        for required in ('workflow_dispatch:', 'confirm_disposable_runner:', 'expected_source_commit:',
                         'runs-on: ubuntu-24.04', 'git archive', 'bootstrap.build_release',
                         'real_ip_service_access.py', 'persist-credentials: false', '--require-hashes',
                         'report.json'):
            self.assertIn(required, text)
        self.assertNotIn('self-hosted', text)
        self.assertIn('workflow_call:', text)
        dispatch = (root / '.github/workflows/architecture.yml').read_text()
        self.assertIn('ip_service_access_experiment:', dispatch)
        self.assertIn('uses: ./.github/workflows/ip-service-access.yml', dispatch)
        from bootstrap.tests import real_ip_service_access as experiment
        with mock.patch.dict('os.environ', {}, clear=True), \
                mock.patch('subprocess.Popen', side_effect=AssertionError('no process')), \
                mock.patch('socket.socket', side_effect=AssertionError('no socket')):
            self.assertEqual(experiment.main(['--confirm-disposable-runner', '--root', '/refused',
                                            '--report', '/refused.json']), 2)


class HomarrWelcomeObserverTests(unittest.TestCase):
    def test_only_source_known_same_origin_post_endpoints_are_classified(self):
        from bootstrap.tests import real_ip_service_access as experiment
        host = 'wildstone.home.arpa'
        for path, kind in (('/api/onboarding/claim', 'bootstrapclaim'),
                           ('/api/trpc/onboard.nextStep?batch=1', 'onboard-nextstep'),
                           ('/api/trpc/onboard.nextStep,other.mutation?batch=1', 'onboard-nextstep'),
                           ('/init', 'revalidate-init')):
            self.assertEqual(experiment.homarr_transition_endpoint(host, 'POST', 'https://' + host + path), kind)
        for method, url in (('GET', 'https://' + host + '/init'),
                            ('POST', 'http://' + host + '/api/onboarding/claim'),
                            ('POST', 'https://' + host + '.invalid/api/onboarding/claim'),
                            ('POST', 'https://' + host + '/api/trpc/onboard.nextStepOther'),
                            ('POST', 'https://' + host + '/auth/login'), ('POST', 'x' * 4097)):
            self.assertIsNone(experiment.homarr_transition_endpoint(host, method, url))

    def test_passive_observer_preserves_actions_failure_and_closed_facts(self):
        import json
        from types import SimpleNamespace
        from bootstrap.tests import real_ip_service_access as experiment
        sentinel = 'REPLACED-private-url-body-cookie'
        class Page:
            def on(self, event, callback):
                self.callback = callback
            def remove_listener(self, event, callback):
                self.assert_detached = callback is self.callback
            def evaluate(self, script):
                self.ui_reads += 1
                return {'welcome_visible': True, 'known_alert_visible': True, 'start_button_disabled': False}
        class Response:
            request = SimpleNamespace(method='POST')
            url = 'https://192.168.50.10/api/onboarding/claim?ignored=' + sentinel
            status = 423
            @property
            def headers(self):
                raise AssertionError('headers must not be read')
            def body(self):
                raise AssertionError('body must not be read')
        page = Page()
        page.ui_reads = 0
        output = {}
        with experiment.observe_homarr_welcome(page, '192.168.50.10', output) as facts:
            page.callback(Response())
        self.assertEqual(output, {})
        self.assertEqual(page.ui_reads, 0)
        self.assertTrue(page.assert_detached)
        self.assertEqual(facts['responses'], [{'endpoint_kind': 'bootstrapclaim', 'status': 423}])
        failure = TimeoutError(sentinel)
        with self.assertRaises(TimeoutError) as observed:
            with experiment.observe_homarr_welcome(page, '192.168.50.10', output):
                for _ in range(10):
                    page.callback(Response())
                raise failure
        self.assertIs(observed.exception, failure)
        self.assertEqual(len(output['responses']), 8)
        self.assertTrue(output['responses_truncated'])
        self.assertTrue(output['ui_captured'])
        self.assertFalse(output['observer_error'])
        self.assertEqual(page.ui_reads, 1)
        self.assertNotIn(sentinel, json.dumps(output))
        # Observer/snapshot failures never replace the original transition error.
        page.evaluate = mock.Mock(side_effect=RuntimeError(sentinel))
        with self.assertRaises(TimeoutError) as observed:
            with experiment.observe_homarr_welcome(page, '192.168.50.10', output):
                bad = SimpleNamespace(request=SimpleNamespace(method='POST'), url=Response.url, status=True)
                page.callback(bad)
                raise failure
        self.assertIs(observed.exception, failure)
        self.assertTrue(output['observer_error'])
        self.assertFalse(output['ui_captured'])
        self.assertNotIn(sentinel, json.dumps(output))


class ArcaneTransportTests(unittest.TestCase):
    def test_me_readback_uses_one_relative_authenticated_browser_fetch(self):
        from bootstrap.tests import real_ip_service_access as experiment
        payload = {'status': 200, 'document': {'data': {'username': 'fixture-operator'}}}
        class Page:
            calls = []
            @property
            def request(self):
                raise AssertionError('Node APIRequestContext must not be selected')
            def evaluate(self, script):
                self.calls.append(script)
                return payload
        page = Page()
        self.assertIs(experiment.browser_arcane_me(page), payload)
        self.assertEqual(len(page.calls), 1)
        script = page.calls[0]
        self.assertEqual(script.count('fetch('), 1)
        for required in ("fetch('/api/auth/me'", "method: 'GET'", "credentials: 'same-origin'",
                         "redirect: 'error'", 'AbortSignal.timeout(30000)', 'response.status', 'response.json()'):
            self.assertIn(required, script)
        for forbidden in ('https://', 'ignoreHTTPS', 'rejectUnauthorized', 'Authorization', 'Cookie:'):
            self.assertNotIn(forbidden, script)


class DiagnosticTests(unittest.TestCase):
    def test_browser_markers_do_not_change_requests_assertions_or_deadlines(self):
        import ast
        import hashlib
        from pathlib import Path
        from bootstrap.tests import real_ip_service_access as experiment
        source = Path(experiment.__file__).read_text()
        node = next(n for n in ast.parse(source).body if isinstance(n, ast.FunctionDef)
                    and n.name == 'exercise_browser')
        body = ast.get_source_segment(source, node)
        labels = [n.args[0].value for n in ast.walk(node) if isinstance(n, ast.Call)
                  and isinstance(n.func, ast.Name) and n.func.id == 'browser_step']
        self.assertEqual(set(labels), {
            'homarr-open-link', 'homarr-welcome', 'homarr-origin', 'homarr-get-started',
            'homarr-admin-form', 'homarr-admin-username', 'homarr-admin-password',
            'homarr-admin-confirm', 'homarr-admin-submit', 'homarr-defaults',
            'homarr-review', 'homarr-build', 'homarr-finish', 'homarr-open-board', 'homarr-board',
            'arcane-launchpad', 'arcane-open-link', 'arcane-username', 'arcane-initial-password',
            'arcane-password', 'arcane-submit', 'arcane-dashboard', 'arcane-password-dialog',
            'arcane-current-password', 'arcane-new-password', 'arcane-confirm-password',
            'arcane-change-submit', 'arcane-change-dismissed', 'arcane-me', 'arcane-me-status',
            'arcane-me-identity', 'arcane-me-change-complete', 'arcane-session', 'arcane-reload',
            'arcane-final-navigation', 'arcane-boundary',
        })
        # Exact feac browser body after removing state-only markers and reversing
        # ONLY the owned-TLS-reproduced Node->Chromium public GET substitution.
        # No other browser operation, assertion, request or deadline may change.
        # Strip only the exact passive wrapper; keep its original click/wait.
        wrapped = ("            with observe_homarr_welcome(page, urlsplit(home).netloc, transition_diagnostics):\n"
                   "                browser_step('homarr-get-started')\n"
                   "                page.get_by_role('button', name='Get started').click()\n"
                   "                browser_step('homarr-admin-form')\n"
                   "                page.get_by_role('heading', name='Create your administrator').wait_for()")
        self.assertEqual(body.count(wrapped), 1)
        body = body.replace(wrapped, '\n'.join(line[4:] for line in wrapped.splitlines()[1:]))
        original = '\n'.join(line for line in body.splitlines()
                             if not line.lstrip().startswith('browser_step('))
        original = original.replace(', browser_step=lambda value: None', '').replace(', transition_diagnostics=None', '')
        qualified_change = ("response = browser_arcane_me(page)\n"
                            "            assert response['status'] == 200\n"
                            "            me = response['document']['data']")
        self.assertEqual(original.count(qualified_change), 1)
        original = original.replace(qualified_change,
            "response = context.request.get(arcane + '/api/auth/me')\n"
            "            assert response.status == 200\n"
            "            me = response.json()['data']")
        self.assertEqual(hashlib.sha256(original.encode()).hexdigest(),
                         'a8e8ec224a42b4ae856b5e87592e6ecb2b7534407156fff434445d3c16c24d2f')

    def test_main_failure_keeps_cleanup_and_exports_last_state_only(self):
        import json
        import os
        from pathlib import Path
        import tempfile
        from bootstrap import foundation, network_discovery
        from bootstrap.tests import real_ip_service_access as experiment
        sentinel = 'REPLACED-private-password-cookie-url'
        runtime = mock.Mock(spec=foundation.Runtime)
        digest = 'sha256:' + '0' * 64
        def command(argv, **kwargs):
            if argv[1:3] == ('image', 'inspect'):
                return json.dumps([{'RepoDigests': ['fixture-image@' + digest]}]).encode()
            return b''
        runtime.run.side_effect = command
        source = mock.MagicMock()
        source.__truediv__.return_value = source
        source.read_text.return_value = '    image: fixture-image@' + digest
        transition = {'responses': [{'endpoint_kind': 'bootstrapclaim', 'status': 423}],
                      'responses_truncated': False, 'observer_error': False, 'ui_captured': True,
                      'ui': {'welcome_visible': True, 'known_alert_visible': True, 'start_button_disabled': False}}
        def fail_browser(f, settings, rt, root, progress, browser_step, transition_diagnostics):
            progress('homarr-native-owner')
            browser_step('homarr-admin-form')
            transition_diagnostics.update(transition)
            raise TimeoutError(sentinel)
        settings = foundation.Settings(Path('/'), '192.168.50.10', '10.71.0.0/24', 0, 0)
        with tempfile.TemporaryDirectory() as directory:
            report = Path(directory) / 'report.json'
            with mock.patch.dict(os.environ, {'GITHUB_ACTIONS': 'true', 'RUNNER_ENVIRONMENT': 'github-hosted'}), \
                    mock.patch.object(os, 'geteuid', return_value=0), \
                    mock.patch.object(Path, 'exists', return_value=False), \
                    mock.patch.object(Path, 'mkdir'), \
                    mock.patch.object(foundation, 'Runtime', return_value=runtime), \
                    mock.patch.object(foundation, 'SOURCE', source), \
                    mock.patch.object(foundation, 'SECRET_PATHS', ()), \
                    mock.patch.object(foundation, '_configuration', return_value={}), \
                    mock.patch.object(foundation, 'plan', return_value={'state_paths': []}), \
                    mock.patch.object(network_discovery, 'inspect', return_value={}), \
                    mock.patch.object(network_discovery, 'select', return_value=settings), \
                    mock.patch.object(experiment, 'exercise_browser', side_effect=fail_browser), \
                    mock.patch('socket.socket'), \
                    mock.patch('subprocess.Popen', side_effect=AssertionError('real process forbidden')):
                self.assertEqual(experiment.main(['--confirm-disposable-runner', '--root',
                    str(Path(directory) / 'fixture'), '--report', str(report)]), 1)
            result = json.loads(report.read_text())
            self.assertEqual(result['stage'], 'homarr-native-owner')
            self.assertEqual(result['browser_step'], 'homarr-admin-form')
            self.assertEqual(result['homarr_transition'], transition)
            self.assertEqual(result['exception_kind'], 'timeout')
            self.assertEqual(result['transport_error'], 'not-classified')
            self.assertTrue(result['cleanup_verified'])
            self.assertFalse(result['owner_client_verified'])
            self.assertFalse(result['required_ci'])
            self.assertNotIn(sentinel, report.read_text())
            self.assertEqual(runtime.compose.call_args_list, [
                mock.call(mock.ANY, p, 'down', '--timeout', '20') for p in ('arcane', 'homarr', 'caddy')])

    def test_workflow_validator_accepts_legacy_and_closed_diagnostics_and_refuses_secrets(self):
        import contextlib
        import io
        import json
        import os
        from pathlib import Path
        import tempfile
        import textwrap
        root = Path(__file__).resolve().parents[2]
        workflow = (root / '.github/workflows/ip-service-access.yml').read_text()
        block = workflow.split('      - name: Validate sanitized report only\n', 1)[1]
        code = textwrap.dedent(block.split("<<'PY'\n", 1)[1].split('\n          PY', 1)[0])
        legacy = {'status': 'FAIL', 'stage': 'homarr-native-owner',
                  'scope': 'development-real-app-experiment', 'cleanup_verified': True,
                  'owner_client_verified': False, 'required_ci': False}
        closed = dict(legacy, browser_step='homarr-admin-submit', exception_kind='timeout',
                      transport_error='not-classified')
        with tempfile.TemporaryDirectory() as directory:
            evidence = Path(directory) / 'evidence'
            evidence.mkdir()
            outputs = []
            def validate(value):
                (evidence / 'report.json').write_text(json.dumps(value))
                output = io.StringIO()
                outputs.append(output)
                with mock.patch.dict(os.environ, {'HOSTNAME_NATIVE_SCRATCH': directory}), \
                        contextlib.redirect_stdout(output):
                    exec(compile(code, '<closed-workflow-validator>', 'exec'), {})
                return output.getvalue()
            self.assertEqual(json.loads(validate(legacy)), legacy)
            self.assertEqual(json.loads(validate(closed)), closed)
            arcane = dict(closed, stage='arcane-native-login', browser_step='arcane-me')
            self.assertEqual(json.loads(validate(arcane)), arcane)
            self.assertEqual(json.loads(validate(dict(arcane, browser_step='not-started'))),
                             dict(arcane, browser_step='not-started'))
            for mismatch in (dict(arcane, stage='homarr-native-owner'),
                             dict(arcane, stage='homarr-native-login')):
                with self.assertRaises(AssertionError):
                    validate(mismatch)
            welcome_facts = {'responses': [{'endpoint_kind': 'bootstrapclaim', 'status': 200}],
                             'responses_truncated': False, 'observer_error': False, 'ui_captured': True,
                             'ui': {'welcome_visible': True, 'known_alert_visible': False, 'start_button_disabled': True}}
            welcome = dict(closed, browser_step='homarr-admin-form', homarr_transition=welcome_facts)
            self.assertEqual(json.loads(validate(welcome)), welcome)
            for bad_facts in (dict(welcome_facts, secret='REPLACED-secret-url-password-cookie'),
                              dict(welcome_facts, responses=[{'endpoint_kind': 'unknown-secret', 'status': 200}]),
                              dict(welcome_facts, responses=[{'endpoint_kind': 'bootstrapclaim', 'status': True}]),
                              dict(welcome_facts, responses=[{'endpoint_kind': 'bootstrapclaim', 'status': 600}]),
                              dict(welcome_facts, responses=welcome_facts['responses'] * 9),
                              dict(welcome_facts, ui={'welcome_visible': 'secret'}),
                              dict(welcome_facts, ui_captured=False),
                              dict(welcome_facts, responses_truncated=True)):
                with self.assertRaises(AssertionError):
                    validate(dict(welcome, homarr_transition=bad_facts))
            for wrong in (dict(welcome, status='PASS'), dict(welcome, browser_step='homarr-admin-submit'),
                          dict(welcome, stage='arcane-native-login')):
                with self.assertRaises(AssertionError):
                    validate(wrong)
            sentinel = 'REPLACED-secret-url-password-cookie'
            for key in ('browser_step', 'exception_kind', 'transport_error'):
                for bad in (sentinel, sentinel * 1000, None, [], True):
                    with self.subTest(key=key, bad_type=type(bad).__name__), self.assertRaises(AssertionError):
                        validate(dict(closed, **{key: bad}))
            for value in (dict(legacy, browser_step='homarr-review'),
                          dict(closed, unexpected=sentinel),
                          dict(closed, stage='arcane-native-login')):
                with self.assertRaises(AssertionError):
                    validate(value)
            self.assertTrue(all(sentinel not in output.getvalue() for output in outputs))

    def test_exception_diagnostics_export_only_closed_categories(self):
        import json
        from bootstrap.tests import real_ip_service_access as experiment
        sentinel = 'REPLACED-private-password-url-cookie-locator'
        error = RuntimeError(sentinel + ' net::ERR_CERT_AUTHORITY_INVALID ' + sentinel)
        self.assertEqual(experiment.failure_details(error), {
            'exception_kind': 'other', 'transport_error': 'certificate-authority'})
        self.assertNotIn(sentinel, json.dumps(experiment.failure_details(error)))
        for error, kind in [(AssertionError(sentinel), 'assertion'),
                            (TimeoutError(sentinel), 'timeout'),
                            (ValueError(sentinel), 'value-error'),
                            (OSError(sentinel), 'os-error')]:
            self.assertEqual(experiment.failure_details(error), {
                'exception_kind': kind, 'transport_error': 'not-classified'})
        for name, kind in (('Error', 'playwright-error'), ('TimeoutError', 'timeout'),
                           ('TargetClosedError', 'target-closed')):
            error_type = type(name, (Exception,), {'__module__': 'playwright._impl._errors'})
            self.assertEqual(experiment.failure_details(error_type(sentinel)), {
                'exception_kind': kind, 'transport_error': 'not-classified'})
        class Hostile:
            def __str__(self):
                raise AssertionError('must not stringify foreign payloads')
        secret_type = type(sentinel, (Exception,), {})
        self.assertEqual(experiment.failure_details(secret_type(Hostile())), {
            'exception_kind': 'other', 'transport_error': 'not-classified'})

    def test_cause_cycles_and_message_work_are_bounded(self):
        from bootstrap.tests import real_ip_service_access as experiment
        first, second = ValueError('private'), RuntimeError('net::ERR_CONNECTION_REFUSED')
        first.__cause__, second.__cause__ = second, first
        self.assertEqual(experiment.failure_details(first), {
            'exception_kind': 'value-error', 'transport_error': 'connection-refused'})
        chain = [RuntimeError('private') for _ in range(5)]
        for left, right in zip(chain, chain[1:]):
            left.__cause__ = right
        chain[-1].__cause__ = RuntimeError('net::ERR_CERT_AUTHORITY_INVALID')
        self.assertEqual(experiment.failure_details(chain[0])['transport_error'], 'not-classified')
        self.assertEqual(experiment.failure_details(RuntimeError(
            'x' * 4096 + ' net::ERR_CERT_AUTHORITY_INVALID'))['transport_error'], 'not-classified')
        self.assertEqual(experiment.failure_details(RuntimeError(
            'ERR_CERT_AUTHORITY_INVALID_SECRET'))['transport_error'], 'not-classified')


if __name__ == '__main__':
    unittest.main()
