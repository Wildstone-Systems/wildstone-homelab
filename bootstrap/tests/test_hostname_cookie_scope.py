"""Fake-only cookie policy checks; the owned TLS/browser fixture is opt-in."""
import http.cookiejar
import importlib
from pathlib import Path
import unittest


class HostnameCookieScopeTests(unittest.TestCase):
    def setUp(self):
        self.fixture = importlib.import_module('bootstrap.tests.real_hostname_cookie_scope')

    def test_same_host_different_ports_selects_access_chunks_and_refresh_path(self):
        jar = self.fixture.synthetic_jar('192.0.2.10')
        self.assertEqual(
            self.fixture.selected_names(jar, 'https://192.0.2.10:443/'),
            ('__Host-token', '__Host-token.1'))
        self.assertEqual(
            self.fixture.selected_names(jar, 'https://192.0.2.10:443/api/auth/refresh'),
            ('__Host-token', '__Host-token.1', '__Secure-refresh'))

    def test_distinct_hosts_isolate_even_when_fixture_maps_both_to_same_ip(self):
        jar = self.fixture.synthetic_jar('arcane.wildstone.home.arpa')
        self.assertEqual(
            self.fixture.selected_names(jar, 'https://arcane.wildstone.home.arpa/'),
            ('__Host-token', '__Host-token.1'))
        self.assertEqual(
            self.fixture.selected_names(jar, 'https://wildstone.home.arpa/api/auth/refresh'), ())
        self.assertEqual(self.fixture.HOST_MAP, {
            'arcane.wildstone.home.arpa': '127.0.0.1',
            'wildstone.home.arpa': '127.0.0.1',
        })

    def test_fixture_exports_only_closed_facts_and_requires_normal_ca_verification(self):
        source = Path(self.fixture.__file__).read_text()
        self.assertIn('--authorize-owned-fixture', source)
        self.assertIn('load_verify_locations', source)
        self.assertIn('server_hostname=host', source)
        self.assertIn('wrong_backend_cookie_absent', source)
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


if __name__ == '__main__':
    unittest.main()
