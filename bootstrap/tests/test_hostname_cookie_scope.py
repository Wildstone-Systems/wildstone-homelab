"""Fake-only cookie policy checks; the owned TLS/browser fixture is opt-in."""
import importlib
from pathlib import Path
import unittest
from unittest import mock


class HostnameCookieScopeTests(unittest.TestCase):
    def setUp(self):
        self.fixture = importlib.import_module('bootstrap.tests.real_hostname_cookie_scope')

    def test_browser_fixture_maps_canonical_hosts_to_owned_loopback(self):
        self.assertEqual(self.fixture.HOST_MAP, {
            'arcane.wildstone.home.arpa': '127.0.0.1',
            'wildstone.home.arpa': '127.0.0.1',
        })

    def test_fixture_exports_only_closed_facts_and_requires_normal_ca_verification(self):
        source = Path(self.fixture.__file__).read_text()
        self.assertIn('--authorize-owned-browser-fixture', source)
        self.assertIn("version('playwright') != '1.66.1'", source)
        self.assertIn('sync_playwright', source)
        self.assertIn('playwright.chromium.launch', source)
        self.assertIn('--host-resolver-rules=', source)
        self.assertIn("('certutil', '-A'", source)
        self.assertIn("'Set-Cookie'", source)
        self.assertIn('page.goto(', source)
        self.assertIn('wrong_backend_cookie_absent', source)
        self.assertNotIn('http.cookiejar', source)
        self.assertNotIn("headers['Cookie']", source)
        self.assertNotIn("headers={'Cookie'", source)
        self.assertNotIn('CERT_NONE', source)
        self.assertNotIn('check_hostname = False', source)
        self.assertNotIn('ignore-certificate-errors', source)
        self.assertNotIn('Cookie":', source)
        self.assertEqual(set(self.fixture.EVIDENCE_FIELDS), {
            'schema_version', 'same_host_port_leak_demonstrated',
            'distinct_host_isolation_demonstrated', 'same_ip_mapping_used',
            'wrong_backend_cookie_absent', 'ca_verification',
            'cookie_names', 'cookie_attributes',
        })

    def test_cookie_metadata_closes_samesite_without_values(self):
        cookies = [
            {'name': '__Host-token', 'domain': 'arcane.wildstone.home.arpa',
             'path': '/', 'secure': True, 'httpOnly': True, 'sameSite': 'Lax',
             'value': 'REPLACED-must-not-be-exported'},
            {'name': '__Host-token.1', 'domain': 'arcane.wildstone.home.arpa',
             'path': '/', 'secure': True, 'httpOnly': True, 'sameSite': 'Lax',
             'value': 'REPLACED-must-not-be-exported'},
            {'name': '__Secure-refresh', 'domain': 'arcane.wildstone.home.arpa',
             'path': '/api/auth', 'secure': True, 'httpOnly': True, 'sameSite': 'Strict',
             'value': 'REPLACED-must-not-be-exported'},
        ]
        closed = self.fixture._closed_cookie_metadata(cookies)
        self.assertEqual(closed, {
            ('__Host-token', 'arcane.wildstone.home.arpa', '/', True, True, 'Lax'),
            ('__Host-token.1', 'arcane.wildstone.home.arpa', '/', True, True, 'Lax'),
            ('__Secure-refresh', 'arcane.wildstone.home.arpa', '/api/auth', True, True, 'Strict'),
        })
        self.assertNotIn('REPLACED-must-not-be-exported', repr(closed))
        self.assertEqual(self.fixture.COOKIE_ATTRIBUTES, (
            'Secure', 'HttpOnly', 'host-only', 'Path=/', 'Path=/api/auth',
            'SameSite=Lax:access/chunks', 'SameSite=Strict:refresh'))

    def test_partial_listener_setup_cleans_each_registered_resource(self):
        events = []

        class Thread:
            def join(self, timeout): events.append(('join', timeout))
            def is_alive(self): return False

        class Server:
            def shutdown(self): events.append('shutdown')
            def server_close(self): events.append('close')

        calls = 0
        def factory(_cert, _key):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise RuntimeError('REPLACED-later-listener-failure')
            return Server(), Thread()

        with self.assertRaisesRegex(RuntimeError, 'later-listener-failure'):
            with self.fixture._owned_servers(Path('cert'), Path('key'), factory=factory):
                self.fail('setup failure must not enter fixture body')
        self.assertEqual(events, ['shutdown', 'close', ('join', 5)])

    def test_listener_shutdown_fails_closed_if_thread_does_not_stop(self):
        events = []

        class Thread:
            def join(self, timeout): events.append(('join', timeout))
            def is_alive(self): return True

        class Server:
            def shutdown(self): events.append('shutdown')
            def server_close(self): events.append('close')

        with self.assertRaisesRegex(RuntimeError, '^owned cookie fixture listener did not stop$'):
            self.fixture._stop_server(Server(), Thread())
        self.assertEqual(events, ['shutdown', 'close', ('join', 5)])

    def test_server_construction_closes_listener_when_tls_setup_fails(self):
        server = mock.Mock()
        context = mock.Mock()
        context.load_cert_chain.side_effect = RuntimeError('REPLACED-tls-setup')
        with mock.patch.object(self.fixture.http.server, 'ThreadingHTTPServer', return_value=server), \
                mock.patch.object(self.fixture.ssl, 'SSLContext', return_value=context):
            with self.assertRaisesRegex(RuntimeError, 'tls-setup'):
                self.fixture._server(Path('cert'), Path('key'))
        server.server_close.assert_called_once_with()


if __name__ == '__main__':
    unittest.main()
