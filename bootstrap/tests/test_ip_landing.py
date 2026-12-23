"""IP-first canonical producer and terminal consumer; no host changes."""
import io
from pathlib import Path
import unittest
from bootstrap import foundation, terminal_ui
from bootstrap.tests import real_ip_landing


class LandingTests(unittest.TestCase):
    def settings(self):
        return foundation.Settings(Path('/opt/wildstone-fixture'), '192.168.50.10',
                                   '10.71.0.0/24', 10001, 10001)

    def test_canonical_configuration_contains_exact_ip_landing(self):
        config = foundation._configuration(self.settings())
        page = next(value.decode() for path, value in config.items() if path.name == 'Caddyfile')
        self.assertIn('host 192.168.50.10', page)
        self.assertIn('method GET HEAD', page)
        self.assertIn('path /', page)
        self.assertIn('<!doctype html>', page)
        self.assertIn('http://192.168.50.10/', page)
        self.assertIn('Cache-Control "no-store"', page)
        self.assertIn('respond 404', page)
        self.assertIn('http://127.0.0.1:8080', page)
        for host, upstream in [('auth.wildstone.home.arpa', 'wildstone-auth:9091'),
                               ('wildstone.home.arpa', 'household-hub:7575'),
                               ('arcane.wildstone.home.arpa', 'wildstone-arcane:3552')]:
            self.assertIn(host + ' {\n\ttls internal\n\t@invalid_sni expression {http.request.tls.server_name} != "' + host + '"\n\trespond @invalid_sni 421\n\treverse_proxy ' + upstream, page)
        for forbidden in ('\n\t\t\tbrowse', '<script', '<form', '<input',
                          'https://fonts.', 'docker.sock', 'age.key', 'sops'):
            self.assertNotIn(forbidden, page)

    def test_invalid_or_public_ip_never_renders(self):
        for address in ('8.8.8.8', '127.0.0.1', '169.254.1.1', '::1',
                        '192.168.50.10\nrespond 200', '<script>'):
            with self.subTest(address=address), self.assertRaises(ValueError):
                foundation.routes.render_caddyfile(
                    foundation.routes.Manifest(1, 'internal', ()), ingress=address)

    def test_default_renderer_remains_default_deny_and_hostname_routes_identical(self):
        manifest = foundation.routes.Manifest(1, 'internal', (
            foundation.routes.Route('homarr', 'wildstone.home.arpa', 'household-hub:7575'),))
        old = foundation.routes.render_caddyfile(manifest)
        new = foundation.routes.render_caddyfile(manifest, ingress='192.168.50.10')
        self.assertNotIn('<!doctype html>', old)
        self.assertEqual(old.split('wildstone.home.arpa {')[1],
                         new.split('wildstone.home.arpa {')[1])
        self.assertIn('http:// {\n\trespond 404\n}', old)

    def test_standalone_acceptance_reconstructs_a_real_default_deny_baseline(self):
        manifest = foundation._route_manifest()
        current = foundation.routes.render_caddyfile(
            manifest, ingress='192.168.50.10', native=True)
        baseline = real_ip_landing.default_deny_baseline(current, '192.168.50.10')
        self.assertNotIn('http://192.168.50.10 {', baseline)
        self.assertNotIn('<!doctype html>', baseline)
        self.assertIn('http:// {\n\trespond 404\n}', baseline)
        for route in manifest.routes:
            marker = route.host + ' {'
            self.assertEqual(current.split(marker, 1)[1], baseline.split(marker, 1)[1])

    def test_standalone_browser_expects_the_manifest_launcher_links(self):
        manifest = foundation.routes.Manifest(1, 'internal', (
            foundation.routes.Route('auth', 'auth.fixture.invalid', 'auth:9091'),
            foundation.routes.Route('homarr', 'home.fixture.invalid', 'homarr:7575'),
            foundation.routes.Route('arcane', 'admin.fixture.invalid', 'arcane:3552'),
        ))
        self.assertEqual(
            real_ip_landing.expected_landing_links(manifest),
            {
                'https://home.fixture.invalid/',
                'https://admin.fixture.invalid/',
                '/wildstone-local-root.crt',
            },
        )

    def test_previous_canonical_configuration_refuses_without_rewriting_state(self):
        import os
        import tempfile
        from bootstrap.tests.test_secret_custody import FakeRunner
        class Crypto:
            def signing_key(self): return 'REPLACED-runtime-signing-key'
            def client_digest(self, value): return 'REPLACED-runtime-digest'
            def check_dependencies(self): pass
        with tempfile.TemporaryDirectory() as directory:
            settings = foundation.Settings(Path(directory), '192.168.50.10',
                                           '10.71.0.0/24', os.getuid(), os.getgid())
            foundation.prepare(settings, approval=foundation.plan(settings)['approval'],
                               crypto=Crypto(), custody=FakeRunner())
            page = settings.root / 'srv/wildstone/config/platform/caddy/Caddyfile'
            text = page.read_text()
            start = text.index('http://' + settings.ingress + ' {')
            end = text.index('\n\n', text.index('\n}', start))
            page.write_text(text[:start] + 'http:// {\n\trespond 404\n}' + text[end:])
            def snapshot():
                return {str(p): (p.lstat().st_mode, p.lstat().st_mtime_ns,
                                os.readlink(p) if p.is_symlink() else p.read_bytes())
                        for p in settings.root.rglob('*') if p.is_symlink() or p.is_file()}
            before = snapshot()
            with self.assertRaisesRegex(foundation.FoundationError, 'configuration conflict'):
                foundation.verify(settings, custody=FakeRunner())
            with self.assertRaises(foundation.FoundationError):
                foundation.prepare(settings, approval=foundation.plan(settings)['approval'],
                                   crypto=Crypto(), custody=FakeRunner())
            self.assertEqual(before, snapshot())

    def test_help_defers_dns_and_trust_from_initial_landing(self):
        from contextlib import redirect_stdout
        from bootstrap import install
        output = io.StringIO()
        with redirect_stdout(output), self.assertRaises(SystemExit) as error:
            install.main(['--help'])
        self.assertEqual(error.exception.code, 0)
        self.assertIn('IP landing needs no DNS records or client CA trust', output.getvalue())
        self.assertNotIn('qualified storage/network/DNS/time', output.getvalue())

    def test_success_handoff_keeps_ip_bootstrap_and_requires_named_app_dns(self):
        settings = foundation.Settings(Path('/opt/wildstone-fixture'), '192.168.50.10',
                                       '10.71.0.0/24', 10001, 10001)
        output = io.StringIO()
        ui = terminal_ui.Terminal(output, width=100)
        ui.success(['runtime verified'], ingress='192.168.50.10',
                   **foundation.naming_handoff(settings))
        text = output.getvalue()
        self.assertIn('http://192.168.50.10/', text)
        self.assertIn('https://wildstone.home.arpa/', text)
        self.assertIn('https://arcane.wildstone.home.arpa/', text)
        self.assertIn('verified CA', ' '.join(text.split()))
        self.assertIn('No DNS records or client CA trust', text)
        self.assertIn('Account and application setup remain separate', ' '.join(text.split()))
        self.assertIn('Client DNS: pending', text)
        self.assertNotIn('https://192.168.50.10/', text)
        self.assertNotIn(':8443', text)


if __name__ == '__main__':
    unittest.main()
