"""Fake-only cookie policy checks; the owned TLS/browser fixture is opt-in."""
import importlib
from pathlib import Path
import unittest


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


if __name__ == '__main__':
    unittest.main()
