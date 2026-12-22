"""Hostname-native service access contracts; no runtime effects."""
from pathlib import Path
import json
import unittest
from unittest import mock

from bootstrap import foundation, install
from bootstrap.tests import installer_guest


class HostnameAccessTests(unittest.TestCase):
    def settings(self, **kwargs):
        return foundation.Settings(
            Path('/opt/wildstone-fixture'), '192.168.50.10',
            '10.71.0.0/24', 10001, 10001, **kwargs)

    def test_default_keeps_native_auth_on_distinct_hosts(self):
        settings = self.settings()
        self.assertEqual(settings.access_profile, 'hostname-native')
        self.assertEqual(foundation.service_origins(settings), {
            'homarr': 'https://wildstone.home.arpa',
            'arcane': 'https://arcane.wildstone.home.arpa',
        })

    def test_native_credentials_and_explicit_commissioned_oidc_are_independent_of_hosts(self):
        from dataclasses import replace

        def homarr_env(settings):
            config = foundation._configuration(settings)
            return next(value.decode() for path, value in config.items()
                        if str(path).endswith('projects/homarr/.env'))

        native = self.settings()
        native_config = foundation._configuration(native)
        self.assertIn('WILDSTONE_HOMARR_AUTH_PROVIDERS=credentials\n', homarr_env(native))
        arcane_compose = next(value.decode() for path, value in native_config.items()
                              if str(path).endswith('projects/arcane/compose.yaml'))
        self.assertIn('ARCANE_AUTH_LOCAL_ENABLED: "true"', arcane_compose)
        self.assertIn('ARCANE_OIDC_ENABLED: "false"', arcane_compose)
        commissioned = replace(native, access_profile='commissioned-oidc')
        self.assertIn('WILDSTONE_HOMARR_AUTH_PROVIDERS=oidc\n', homarr_env(commissioned))
        self.assertEqual(foundation.service_origins(native),
                         foundation.service_origins(commissioned))
        native_caddy = next(value for path, value in foundation._configuration(native).items()
                            if path.name == 'Caddyfile')
        commissioned_caddy = next(value for path, value in foundation._configuration(commissioned).items()
                                  if path.name == 'Caddyfile')
        self.assertEqual(native_caddy, commissioned_caddy)

    def test_deprecated_and_unknown_profiles_refuse_before_effects(self):
        for profile in ('ip-native', 'unknown', '', None):
            with self.subTest(profile=profile):
                settings = self.settings(access_profile=profile)
                with self.assertRaises(foundation.FoundationError):
                    foundation.plan(settings)

    def test_one_manifest_drives_inventory_origins_dns_and_approval(self):
        from dataclasses import replace

        settings = self.settings()
        plan = foundation.plan(settings)
        self.assertEqual(plan['hostname_inventory'], {
            'auth': 'auth.wildstone.home.arpa',
            'homarr': 'wildstone.home.arpa',
            'arcane': 'arcane.wildstone.home.arpa',
        })
        self.assertEqual(plan['dns_records'],
            'host-record=arcane.wildstone.home.arpa,192.168.50.10\n'
            'host-record=auth.wildstone.home.arpa,192.168.50.10\n'
            'host-record=wildstone.home.arpa,192.168.50.10\n')
        config = foundation._configuration(settings)
        dns = next(value.decode() for path, value in config.items()
                   if path.name == 'dnsmasq.conf')
        self.assertEqual(plan['dns_records'], dns)
        self.assertEqual(plan['service_origins'], foundation.service_origins(settings))
        changed = replace(settings, access_profile='commissioned-oidc')
        self.assertNotEqual(plan['approval'], foundation.plan(changed)['approval'])

    def test_numeric_http_is_bootstrap_only_and_apps_use_named_https(self):
        config = foundation._configuration(self.settings())
        caddy = next(value.decode() for path, value in config.items()
                     if path.name == 'Caddyfile')
        self.assertIn('http://192.168.50.10 {', caddy)
        self.assertIn('path /wildstone-local-root.crt', caddy)
        self.assertIn('href="https://wildstone.home.arpa/"', caddy)
        self.assertIn('href="https://arcane.wildstone.home.arpa/"', caddy)
        self.assertNotIn('https://192.168.50.10', caddy)
        self.assertNotIn('8443', caddy)
        self.assertNotIn('default_sni', caddy)

    def test_ingress_policy_publishes_only_tcp_80_and_443(self):
        import json

        settings = self.settings()
        config = foundation._configuration(settings)
        caddy_env = next(value.decode() for path, value in config.items()
                         if str(path).endswith('projects/caddy/.env'))
        self.assertIn('WILDSTONE_HTTP_PORT=80\n', caddy_env)
        self.assertIn('WILDSTONE_HTTPS_PORT=443\n', caddy_env)
        self.assertNotIn('8443', caddy_env)
        self.assertEqual([80, 443], foundation.plan(settings)['ingress_tcp_ports'])
        policy = json.loads((foundation.SOURCE /
            'bootstrap/ubuntu-24.04-amd64-policy.json').read_text())
        self.assertEqual({80, 443}, {entry['port'] for entry in policy['planned_ports']
            if entry['protocol'] == 'tcp'
            and entry['expected_compose_project'] == 'wildstone-caddy'})

    def test_alternate_manifest_drives_every_hostname_consumer_without_default_leakage(self):
        manifest = foundation.routes.Manifest(1, 'internal', (
            foundation.routes.Route('auth', 'login.fixture.internal', 'wildstone-auth:9091'),
            foundation.routes.Route('homarr', 'home.fixture.internal', 'household-hub:7575'),
            foundation.routes.Route('arcane', 'manager.fixture.internal', 'wildstone-arcane:3552'),
        ))
        old_names = ('auth.wildstone.home.arpa', 'wildstone.home.arpa',
                     'arcane.wildstone.home.arpa')
        settings = self.settings()

        issuer = 'https://login.fixture.internal'
        documents = [
            {'issuer': issuer, 'jwks_uri': issuer + '/jwks'},
            {'keys': [{
                'kty': 'RSA', 'alg': 'RS256', 'use': 'sig', 'kid': 'fixture',
                'n': 'REPLACED-modulus', 'e': 'AQAB'}]},
        ]
        connection_hosts = []
        requests = []

        class Response:
            status = 200
            def __init__(self, document): self.document = document
            def read(self, _limit): return json.dumps(self.document).encode()

        class Connection:
            def __init__(self, host, port, *, context, timeout):
                connection_hosts.append((host, port, context, timeout))
                self.sock = None
            def request(self, method, path, headers):
                requests.append((method, path, headers, connection_hosts[-1][0]))
            def getresponse(self): return Response(documents.pop(0))
            def close(self): pass

        wires = [mock.MagicMock(), mock.MagicMock()]
        context = mock.Mock()
        context.wrap_socket.side_effect = wires

        with mock.patch.object(foundation, '_route_manifest', return_value=manifest), \
                mock.patch.object(foundation.ssl, 'create_default_context', return_value=context), \
                mock.patch.object(foundation.socket, 'create_connection', side_effect=wires), \
                mock.patch.object(foundation.http.client, 'HTTPSConnection', Connection):
            inventory = foundation.route_inventory()
            self.assertEqual(set(inventory), {'auth', 'homarr', 'arcane'})
            config = foundation._configuration(settings)
            naming = foundation.naming_handoff(settings)
            installed = manifest
            install._verify_installed_routes(settings, installed, {
                'homarr': {'route': 'https://home.fixture.internal'},
                'arcane': {'route': 'https://manager.fixture.internal'},
            })
            self.assertEqual(foundation.Runtime().probe_issuer(settings),
                             {'issuer': issuer, 'jwks_verified': True})
            self.assertEqual(installer_guest.route_hosts(foundation), (
                'home.fixture.internal', 'login.fixture.internal',
                'manager.fixture.internal'))
            self.assertEqual(installer_guest.homarr_route_host(foundation),
                             'home.fixture.internal')

        routed_names = {'Caddyfile', 'dnsmasq.conf', 'routes.json'}
        routed_config = [value for path, value in config.items()
                         if path.name in routed_names or
                         str(path).endswith(('projects/homarr/.env', 'projects/arcane/.env'))]
        rendered = b'\n'.join(routed_config).decode('utf-8', 'replace')
        closed = json.dumps({'naming': naming, 'requests': requests}, sort_keys=True,
                            default=lambda _value: 'REPLACED-context')
        self.assertIn('host-record=home.fixture.internal,192.168.50.10', closed)
        self.assertEqual([entry[0] for entry in connection_hosts],
                         ['login.fixture.internal', 'login.fixture.internal'])
        self.assertTrue(all(entry[3] == 'login.fixture.internal' for entry in requests))
        self.assertEqual([call.kwargs['server_hostname'] for call in context.wrap_socket.call_args_list],
                         ['login.fixture.internal', 'login.fixture.internal'])
        for old in old_names:
            self.assertNotIn(old, rendered + closed)


if __name__ == '__main__':
    unittest.main()
