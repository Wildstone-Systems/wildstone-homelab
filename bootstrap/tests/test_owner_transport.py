"""Host-private bootstrap when internal bridges suppress published ports."""
import copy
import json
import unittest
from pathlib import Path
from unittest import mock
from urllib.request import Request

from bootstrap import foundation as f


class OwnerTransportTests(unittest.TestCase):
    def setUp(self):
        self.settings = f.Settings(Path('/'), '192.168.50.10', '172.28.0.0/24', 1000, 1000)
        self.identifier = 'a' * 64
        self.network_id = 'b' * 64
        self.container = {'Id': self.identifier, 'State': {'Running': True, 'Health': {'Status': 'healthy'}},
            'Config': {'Labels': {'com.docker.compose.project': 'wildstone-identity',
                                  'com.docker.compose.service': 'lldap'}},
            'HostConfig': {'PortBindings': {'17170/tcp': [{'HostIp': '127.0.0.1', 'HostPort': '17170'}]}},
            'NetworkSettings': {'Ports': {'17170/tcp': None}, 'Networks': {
                'wildstone-identity_identity': {'NetworkID': self.network_id, 'IPAddress': '172.28.1.2'}}}}
        self.network = {'Id': self.network_id, 'Name': 'wildstone-identity_identity',
            'Driver': 'bridge', 'Internal': True,
            'Labels': {'com.docker.compose.project': 'wildstone-identity', 'com.docker.compose.network': 'identity'},
            'IPAM': {'Config': [{'Subnet': '172.28.1.0/24'}]},
            'Containers': {self.identifier: {'IPv4Address': '172.28.1.2/24'}}}
        self.runtime = f.Runtime()

    def run_inspect(self, argv, **kwargs):
        if argv == ('docker', 'inspect', self.identifier):
            return json.dumps([self.container]).encode()
        if argv == ('docker', 'network', 'inspect', self.network_id):
            return json.dumps([self.network]).encode()
        raise AssertionError(argv)

    def transport(self):
        with mock.patch.object(f.os, 'geteuid', return_value=0), mock.patch.object(
                self.runtime, 'check_projects'), mock.patch.object(self.runtime, 'compose', return_value=self.identifier.encode()), mock.patch.object(
                self.runtime, 'run', side_effect=self.run_inspect):
            return self.runtime.owner_opener(self.settings)

    def test_basic_readback_never_starts_services_and_refuses_unhealthy(self):
        import tempfile
        from dataclasses import replace
        for profile in ('hostname-native', 'commissioned-oidc'):
            with self.subTest(profile=profile), tempfile.TemporaryDirectory() as directory:
                settings = replace(self.settings, root=Path(directory), access_profile=profile)
                certificate = b'fixture-public-certificate'
                ca = f._layout(settings).repo / 'platform/caddy/wildstone-local-root.crt'
                ca.parent.mkdir(parents=True)
                ca.write_bytes(certificate)
                body = f.routes.render_landing_page(
                    settings.ingress, manifest=f._route_manifest(), native=True).encode()
                with mock.patch.object(self.runtime, 'check_projects') as projects, \
                        mock.patch.object(self.runtime, 'service_health') as health, \
                        mock.patch.object(self.runtime, 'probe_issuer') as issuer, \
                        mock.patch.object(self.runtime, 'probe_arcane_handoff') as arcane, \
                        mock.patch.object(self.runtime, 'probe_homarr') as homarr, \
                        mock.patch.object(self.runtime, 'probe_launchpad', wraps=self.runtime.probe_launchpad) as landing, \
                        mock.patch.object(f.http.client, 'HTTPConnection') as connection, \
                        mock.patch.object(self.runtime, 'start_service', side_effect=AssertionError('readback must not start')) as start, \
                        mock.patch.object(self.runtime, 'run', side_effect=AssertionError('readback must not execute')), \
                        mock.patch.object(f.socket, 'create_connection', side_effect=AssertionError('no real network')):
                    response = connection.return_value.getresponse.return_value
                    response.status = 200
                    response.read.side_effect = [body, certificate]
                    self.runtime.verify_basic(settings)
                    projects.assert_called_once_with(settings, projects=('identity', 'caddy', 'arcane', 'homarr'))
                    self.assertEqual(health.call_args_list, [mock.call(settings, project, service)
                        for project, service in (('identity', 'lldap'), ('caddy', 'caddy'),
                            ('identity', 'authelia'), ('arcane', 'arcane'), ('homarr', 'homarr'))])
                    for probe in (issuer, arcane, homarr):
                        probe.assert_called_once_with(settings)
                    if profile == 'hostname-native':
                        landing.assert_called_once_with(settings)
                        self.assertEqual(connection.call_args_list, [mock.call(settings.ingress, 80, timeout=10)] * 2)
                        self.assertEqual(connection.return_value.request.call_args_list,
                            [mock.call('GET', '/'), mock.call('GET', '/wildstone-local-root.crt')])
                        self.assertEqual(response.read.call_args_list, [mock.call(65537)] * 2)
                        self.assertEqual(connection.return_value.close.call_count, 2)
                    else:
                        landing.assert_not_called()
                        connection.assert_not_called()
                    for probe in (issuer, arcane, homarr, landing, connection):
                        probe.reset_mock()
                    health.side_effect = f.FoundationError('unhealthy')
                    with self.assertRaises(f.FoundationError):
                        self.runtime.verify_basic(settings)
                    for probe in (issuer, arcane, homarr, landing, connection):
                        probe.assert_not_called()
                    start.assert_not_called()
                    if profile == 'hostname-native':
                        health.side_effect = None
                        response.read.side_effect = [body, b'wrong-certificate']
                        with self.assertRaisesRegex(f.FoundationError, 'launchpad/public certificate readback failed'):
                            self.runtime.verify_basic(settings)
                        landing.assert_called_once_with(settings)
                        start.assert_not_called()

    def test_operator_tunnel_uses_verified_reachable_bridge_not_suppressed_loopback(self):
        with mock.patch.object(f.os, 'geteuid', return_value=0), mock.patch.object(
                self.runtime, 'check_projects'), mock.patch.object(self.runtime, 'compose', return_value=self.identifier.encode()), \
                mock.patch.object(self.runtime, 'run', side_effect=self.run_inspect), \
                mock.patch.object(f.http.client, 'HTTPConnection') as connection:
            connection.return_value.getresponse.return_value.status = 200
            result = self.runtime.lldap_handoff(self.settings)
        self.assertEqual(result['tunnel_command'],
            'ssh -N -L 127.0.0.1:17170:172.28.1.2:17170 SSH_USER@192.168.50.10')
        connection.assert_called_once_with('172.28.1.2', 17170, timeout=5)
        self.assertEqual(connection.return_value.request.call_args.args[:2], ('GET', '/'))

    def test_suppressed_publication_uses_exact_inspected_internal_endpoint(self):
        opener = self.transport()
        request = Request('http://127.0.0.1:17170/auth/simple/login', data=b'{}', method='POST')
        with mock.patch.object(f.os, 'geteuid', return_value=0), mock.patch.object(
                self.runtime, 'run', side_effect=self.run_inspect), mock.patch.object(f.http.client, 'HTTPConnection') as connection:
            with opener(request, timeout=5):
                pass
        connection.assert_called_once_with('172.28.1.2', 17170, timeout=5)
        connection.return_value.request.assert_called_once()
        connection.return_value.close.assert_called_once()

    def test_ambiguous_or_foreign_endpoint_refused_before_http(self):
        changes = [lambda: self.container['NetworkSettings']['Networks'].update({'foreign': {}}),
            lambda: self.container['NetworkSettings']['Networks']['wildstone-identity_identity'].update(IPAddress='192.0.2.99'),
            lambda: self.network.update(Internal=False),
            lambda: self.network['Containers'][self.identifier].update(IPv4Address='172.28.1.3/24'),
            lambda: self.container['HostConfig']['PortBindings']['17170/tcp'][0].update(HostIp='0.0.0.0')]
        original_container, original_network = copy.deepcopy(self.container), copy.deepcopy(self.network)
        for change in changes:
            self.container, self.network = copy.deepcopy(original_container), copy.deepcopy(original_network)
            change()
            with self.assertRaises(f.FoundationError):
                self.transport()

    def test_foreign_request_and_changed_container_refused(self):
        opener = self.transport()
        for url in ('http://localhost:17170/auth/simple/login', 'http://127.0.0.1:17170/foreign',
                    'http://192.0.2.1:17170/auth/simple/login'):
            with self.assertRaises(f.FoundationError), opener(Request(url, data=b'{}'), timeout=5):
                pass
        self.container['Id'] = 'c' * 64
        with mock.patch.object(f.os, 'geteuid', return_value=0), mock.patch.object(self.runtime, 'run', side_effect=self.run_inspect):
            with self.assertRaises(f.FoundationError), opener(Request('http://127.0.0.1:17170/api/graphql', data=b'{}'), timeout=5):
                pass

    def test_redirect_is_not_followed_even_with_proxy_environment(self):
        opener = self.transport()
        owner = f._module('owner_transport_test_client', f.SOURCE / 'platform/identity/first_owner.py')
        response = mock.Mock(status=302)
        with mock.patch.object(f.os, 'geteuid', return_value=0), mock.patch.object(
                self.runtime, 'run', side_effect=self.run_inspect), mock.patch.dict(
                f.os.environ, {'HTTP_PROXY': 'http://192.0.2.99:8080'}), mock.patch.object(
                f.http.client, 'HTTPConnection') as connection:
            connection.return_value.getresponse.return_value = response
            client = owner.LLDAPHTTPClient(opener=opener)
            with self.assertRaises(owner.OwnerInventoryError):
                client.login_admin('admin', 'REPLACED-bind-secret')
        connection.assert_called_once_with('172.28.1.2', 17170, timeout=5)
        self.assertEqual(1, connection.return_value.request.call_count)
        response.read.assert_not_called()

    def test_nonroot_refused(self):
        with mock.patch.object(f.os, 'geteuid', return_value=1000):
            with self.assertRaises(f.FoundationError):
                self.runtime.owner_opener(self.settings)
