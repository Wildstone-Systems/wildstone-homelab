"""Offline canonical IP access contracts; never opens a runtime socket."""
from pathlib import Path
import unittest
from bootstrap import foundation


class IPServiceTests(unittest.TestCase):
    def settings(self, **kwargs):
        return foundation.Settings(Path('/opt/wildstone-fixture'), '192.168.50.10',
                                   '10.71.0.0/24', 10001, 10001, **kwargs)

    def test_hostname_native_profile_binds_supported_auth_and_exact_origins(self):
        settings = self.settings()
        config = foundation._configuration(settings)
        def content(suffix):
            return next(value.decode() for path, value in config.items() if str(path).endswith(suffix))
        self.assertIn('WILDSTONE_HOMARR_AUTH_PROVIDERS=credentials\n', content('projects/homarr/.env'))
        self.assertIn('WILDSTONE_HOMARR_AUTH_URL=https://wildstone.home.arpa\n', content('projects/homarr/.env'))
        self.assertIn('WILDSTONE_ARCANE_APP_URL=https://arcane.wildstone.home.arpa\n', content('projects/arcane/.env'))
        self.assertIn('AUTH_PROVIDERS: ${WILDSTONE_HOMARR_AUTH_PROVIDERS:-oidc}', content('projects/homarr/compose.yaml'))
        self.assertIn('ARCANE_APP_URL: ${WILDSTONE_ARCANE_APP_URL:-https://arcane.wildstone.home.arpa}', content('projects/arcane/compose.yaml'))
        self.assertEqual(foundation.service_origins(settings), {
            'homarr': 'https://wildstone.home.arpa',
            'arcane': 'https://arcane.wildstone.home.arpa'})

    def test_launch_links_are_canonical_https_native_routes_and_port_is_approved(self):
        settings = self.settings()
        config = foundation._configuration(settings)
        caddy = next(value.decode() for path, value in config.items() if path.name == 'Caddyfile')
        for service, origin in foundation.service_origins(settings).items():
            self.assertIn('href="' + origin + '/"', caddy)
            upstream = 'household-hub:7575' if service == 'homarr' else 'wildstone-arcane:3552'
            host = origin.removeprefix('https://')
            self.assertIn(host + ' {\n\ttls internal\n\t@invalid_sni expression {http.request.tls.server_name} != "' + host + '"\n\trespond @invalid_sni 421\n\treverse_proxy ' + upstream, caddy)
        self.assertNotIn('target: 8443', next(v.decode() for p, v in config.items() if str(p).endswith('caddy/compose.yaml')))
        plan = foundation.plan(settings)
        self.assertEqual(plan['service_origins'], foundation.service_origins(settings))
        self.assertEqual(plan['ingress_tcp_ports'], [80, 443])
        self.assertIn('private DNS', plan['landing_scope'])

    def test_public_certificate_is_only_exact_allowlisted_download(self):
        config = foundation._configuration(self.settings())
        page = next(v.decode() for p, v in config.items() if p.name == 'Caddyfile')
        self.assertIn('@public_ca {\n\t\thost 192.168.50.10\n\t\tpath /wildstone-local-root.crt\n\t\tmethod GET HEAD', page)
        self.assertIn('file_server {\n\t\t\troot /etc/caddy\n\t\t}', page)
        self.assertNotIn('\n\t\t\tbrowse', page)
        self.assertNotIn('root /data', page)
        self.assertNotIn('private.key', page)

    def test_native_handoff_uses_named_tls_over_ingress_port_443(self):
        import json
        from unittest import mock
        settings = self.settings()
        public = {'settings': [{'key': 'oidcEnabled', 'value': 'false'},
                               {'key': 'authLocalEnabled', 'value': 'true'}]}
        with mock.patch.object(foundation.ssl, 'create_default_context') as tls, \
                mock.patch.object(foundation.socket, 'create_connection') as connect, \
                mock.patch.object(foundation.http.client, 'HTTPSConnection') as connection:
            response = connection.return_value.getresponse.return_value
            response.status = 200
            response.read.return_value = json.dumps(public).encode()
            self.assertEqual(foundation.Runtime().probe_arcane_handoff(settings),
                             {'local_auth_enabled': True, 'oidc_disabled': True})
        self.assertEqual(connection.call_args.args, ('arcane.wildstone.home.arpa', 443))
        self.assertEqual(connect.call_args.args[0], ('192.168.50.10', 443))
        self.assertEqual(tls.return_value.wrap_socket.call_args.kwargs['server_hostname'], 'arcane.wildstone.home.arpa')

    def test_homarr_native_probe_uses_named_origin(self):
        import json
        from unittest import mock
        bodies = [json.dumps({'status': 'healthy', 'healthChecks': {
            'database': {'status': 'healthy'}, 'redis': {'status': 'healthy'}}}).encode(), b'']
        with mock.patch.object(foundation.ssl, 'create_default_context') as tls, \
                mock.patch.object(foundation.socket, 'create_connection'), \
                mock.patch.object(foundation.http.client, 'HTTPSConnection') as connection:
            response = connection.return_value.getresponse.return_value
            response.status = 200
            response.read.side_effect = bodies
            self.assertEqual(foundation.Runtime().probe_homarr(self.settings()), {'available_verified': True})
        self.assertEqual(connection.call_args.args, ('wildstone.home.arpa', 443))
        self.assertEqual(tls.return_value.wrap_socket.call_args.kwargs['server_hostname'], 'wildstone.home.arpa')

    def test_certificate_fingerprint_uses_der_not_pem_and_refuses_links(self):
        import tempfile
        import hashlib
        import os
        from unittest import mock
        from dataclasses import replace
        with tempfile.TemporaryDirectory() as directory:
            settings = replace(self.settings(), root=Path(directory))
            path = foundation._layout(settings).repo / 'platform/caddy/wildstone-local-root.crt'
            path.parent.mkdir(parents=True)
            path.write_text('-----BEGIN CERTIFICATE-----\nUkVQTEFDRUQ=\n-----END CERTIFICATE-----\n')
            path.chmod(0o644)
            with mock.patch.object(foundation.ssl, 'PEM_cert_to_DER_cert', return_value=b'fixture-DER'):
                self.assertEqual(foundation.public_ca_fingerprint(settings), hashlib.sha256(b'fixture-DER').hexdigest())
                path.rename(path.with_suffix('.backup'))
                path.symlink_to(path.with_suffix('.backup'))
                with self.assertRaises(foundation.FoundationError):
                    foundation.public_ca_fingerprint(settings)

    def test_launchpad_readback_compares_public_certificate_and_exact_links(self):
        from unittest import mock
        import tempfile
        from dataclasses import replace
        with tempfile.TemporaryDirectory() as directory:
            settings = replace(self.settings(), root=Path(directory))
            ca = foundation._layout(settings).repo / 'platform/caddy/wildstone-local-root.crt'
            ca.parent.mkdir(parents=True)
            ca.write_bytes(b'fixture-public-certificate')
            with mock.patch.object(foundation.http.client, 'HTTPConnection') as connection:
                response = connection.return_value.getresponse.return_value
                response.status = 200
                body = foundation.routes.render_landing_page(
                    settings.ingress, manifest=foundation._route_manifest(), native=True).encode()
                response.read.side_effect = [body, ca.read_bytes()]
                self.assertEqual(foundation.Runtime().probe_launchpad(settings), {'launchpad_verified': True})
                response.read.side_effect = [body, b'wrong-certificate']
                with self.assertRaises(foundation.FoundationError):
                    foundation.Runtime().probe_launchpad(settings)

    def test_declared_ports_match_preflight_and_canonical_environment(self):
        import json
        config = foundation._configuration(self.settings())
        env = next(v.decode() for p, v in config.items() if str(p).endswith('caddy/.env'))
        for key, port in [('HTTP', 80), ('HTTPS', 443)]:
            self.assertIn(f'WILDSTONE_{key}_PORT={port}\n', env)
        self.assertNotIn('8443', env)
        policy = json.loads((foundation.SOURCE / 'bootstrap/ubuntu-24.04-amd64-policy.json').read_text())
        self.assertEqual({80, 443}, {p['port'] for p in policy['planned_ports']
                         if p['protocol'] == 'tcp' and p['expected_compose_project'] == 'wildstone-caddy'})
        contract = json.loads((foundation.SOURCE / 'platform/caddy/compose.contract.json').read_text())
        self.assertEqual({80, 443}, {p['target'] for p in contract['published_ports']})

    def test_profiles_are_source_owned_and_commissioned_oidc_is_explicit(self):
        from dataclasses import replace
        native = self.settings()
        commissioned = replace(native, access_profile='commissioned-oidc')
        config = foundation._configuration(commissioned)
        env = next(v.decode() for p, v in config.items() if str(p).endswith('homarr/.env'))
        self.assertIn('WILDSTONE_HOMARR_AUTH_PROVIDERS=oidc\n', env)
        self.assertIn('WILDSTONE_HOMARR_AUTH_URL=https://wildstone.home.arpa\n', env)
        self.assertNotEqual(foundation.plan(native)['approval'], foundation.plan(commissioned)['approval'])
        for value in ('ip-native', 'credentials,oidc', 'none', 'http://8.8.8.8', '', None):
            with self.subTest(value=value), self.assertRaises(foundation.FoundationError):
                foundation.plan(replace(native, access_profile=value))

    def test_numeric_origin_is_http_only_and_named_sites_keep_strict_sni(self):
        config = foundation._configuration(self.settings())
        text = next(v.decode() for p, v in config.items() if p.name == 'Caddyfile')
        self.assertIn('http://192.168.50.10 {', text)
        self.assertIn('http:// {\n\trespond 404\n}', text)
        self.assertNotIn('default_sni', text)
        self.assertNotIn('strict_sni_host insecure_off', text)
        self.assertNotIn('https://192.168.50.10', text)
        self.assertNotIn('8443', text)
        self.assertIn('expression {http.request.tls.server_name} != "auth.wildstone.home.arpa"', text)
        self.assertIn('respond @invalid_sni 421', text)
        legacy = foundation.routes.render_caddyfile(foundation.routes.Manifest(1, 'internal', ()))
        self.assertIn('strict_sni_host on', legacy)
        self.assertNotIn('default_sni', legacy)


if __name__ == '__main__':
    unittest.main()
