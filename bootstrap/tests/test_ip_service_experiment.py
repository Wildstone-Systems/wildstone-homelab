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

    def test_browser_boundary_allows_only_launchpad_reads_and_https_ip_apps(self):
        from bootstrap.tests import real_ip_service_access as experiment
        ingress = '192.168.50.10'
        for url, method, allowed in [
            ('http://192.168.50.10/', 'GET', True),
            ('http://192.168.50.10/wildstone-local-root.crt', 'GET', True),
            ('http://192.168.50.10/api/auth/login', 'POST', False),
            ('https://192.168.50.10/api/auth/login', 'POST', True),
            ('https://192.168.50.10:8443/api/auth/login', 'POST', True),
            ('https://wildstone.home.arpa/', 'GET', False),
            ('https://8.8.8.8/', 'GET', False),
            ('https://192.168.50.10.evil.invalid/', 'GET', False),
            ('https://192.168.50.10:3552/', 'GET', False),
        ]:
            with self.subTest(url=url):
                self.assertIs(experiment.browser_request_allowed(ingress, method, url), allowed)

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


if __name__ == '__main__':
    unittest.main()
