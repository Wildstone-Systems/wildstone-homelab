"""Read-only endpoint authority and native HTTP parser, entirely fake IO."""
import contextlib
import copy
import io
import json
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from catalog import application_adapters as adapters


class PrivateAccessTests(unittest.TestCase):
    def setUp(self):
        self.identifier, self.network = 'c' * 64, 'a' * 64
        self.address = '172.30.0.5'
        self.record = {'Id': self.identifier, 'Config': {'Image': 'reviewed-pin', 'Labels': {
            'com.docker.compose.project': 'audiobookshelf', 'com.docker.compose.service': 'audiobookshelf'}},
            'State': {'Status': 'running', 'Health': {'Status': 'healthy'}},
            'Mounts': [{'Type': 'bind', 'Source': '/fixture/config', 'Destination': '/config', 'RW': True}],
            'HostConfig': {'PortBindings': {}}, 'NetworkSettings': {'Ports': {'80/tcp': None},
                'Networks': {'wildstone-routing': {'NetworkID': self.network, 'IPAddress': self.address}}}}
        self.bridge = {'Id': self.network, 'Name': 'wildstone-routing', 'Driver': 'bridge',
            'IPAM': {'Config': [{'Subnet': '172.30.0.0/24'}]},
            'Containers': {self.identifier: {'IPv4Address': self.address + '/24'}}}
        self.adapter = adapters.Adapter.__new__(adapters.Adapter)
        self.adapter._identifier = 'audiobookshelf'
        self.adapter._request = SimpleNamespace(schema_version=2, project_name='audiobookshelf')
        self.adapter._model = {'services': {'audiobookshelf': {'image': 'reviewed-pin', 'expose': ['80'],
            'networks': {'wildstone-routing': {}}, 'volumes': [
                {'source': '/fixture/config', 'target': '/config', 'type': 'bind'}]}}}
        self.transport = Mock()
        self.transport.read.side_effect = lambda operation, operands: json.dumps(
            [self.record if operation == 'container_inspect' else self.bridge]).encode()
        self.adapter._transport = self.transport
        self.runtime = {'target_containers': [{'id': self.identifier, 'service': 'audiobookshelf'}],
                        'networks': {'wildstone-routing': self.network}}
        self.probe = patch.object(adapters, '_probe_abs_status').start()
        self.addCleanup(patch.stopall)
        self.no_socket = patch('socket.create_connection', side_effect=AssertionError('network forbidden')).start()

    def access(self):
        return self.adapter.private_access(self.runtime)

    def test_exact_endpoint_is_only_observed_via_existing_read_transport(self):
        access = self.access()
        self.assertEqual('available', access['status'])
        self.assertIn('authorized SSH login', access['instructions'])
        self.assertIn('foreground', access['instructions'])
        self.assertIn('host-key', access['instructions'])
        self.assertIn('software path passed isolated qualification', access['instructions'])
        self.assertIn('actual client SSH connection remains unverified', access['instructions'])
        self.assertIn('per-client observations', access['instructions'])
        self.assertIn('Planned HTTPS remains unverified', access['instructions'])
        self.assertIn('authorized forwarding', access['instructions'])
        self.assertIn('do not change server policy', access['instructions'])
        self.assertNotIn('remains unqualified', access['instructions'])
        self.assertEqual('verified', access['native_status'])
        self.assertEqual('unverified', access['ssh_forward_status'])
        self.assertIs(False, access['operator_handoff_usable'])
        self.assertEqual([(('container_inspect', (self.identifier,)), {}),
                          (('network_inspect', (self.network,)), {})], self.transport.read.call_args_list)
        self.probe.assert_called_once_with(self.address)
        self.no_socket.assert_not_called()

    def test_missing_or_conflicting_authority_refuses_before_probe(self):
        changes = [
            ('Id', 'd' * 64), ('Config.Image', 'foreign'),
            ('Config.Labels.com.docker.compose.project', 'foreign'),
            ('Config.Labels.com.docker.compose.service', 'foreign'),
            ('State.Status', 'exited'), ('State.Health.Status', 'unhealthy'),
            ('Mounts', []), ('Mounts', self.record['Mounts'] * 2),
            ('Mounts', [dict(self.record['Mounts'][0], RW=1)]),
            ('Mounts', [dict(self.record['Mounts'][0], Source='/foreign')]),
            ('HostConfig.PortBindings', {'80/tcp': [{'HostIp': '0.0.0.0', 'HostPort': '80'}]}),
            ('NetworkSettings.Ports', {'80/tcp': [{'HostIp': '127.0.0.1', 'HostPort': '80'}]}),
            ('NetworkSettings.Networks', {}),
            ('NetworkSettings.Networks.wildstone-routing.NetworkID', 'b' * 64),
        ]
        # Labels contain dots, so paths for those cases are explicit tuples.
        changes[2] = (('Config', 'Labels', 'com.docker.compose.project'), 'foreign')
        changes[3] = (('Config', 'Labels', 'com.docker.compose.service'), 'foreign')
        for address in ('', 'https://user.example', '127.0.0.1', '0.0.0.0', '169.254.1.1',
                        '8.8.8.8', '::1', '172.30.0.0', '172.30.0.255', '172.31.0.5'):
            changes.append(('NetworkSettings.Networks.wildstone-routing.IPAddress', address))
        original = copy.deepcopy(self.record)
        for path, value in changes:
            with self.subTest(path=path, value=value):
                self.record = copy.deepcopy(original)
                parts = path.split('.') if isinstance(path, str) else path
                target = self.record
                for part in parts[:-1]: target = target[part]
                target[parts[-1]] = value
                result = self.access()
                self.assertEqual('unavailable', result['status'])
                self.assertNotIn('host_endpoint', result)
                self.assertNotIn('tunnel_command', result)
        self.probe.assert_not_called()

    def test_network_conflicts_or_probe_failure_are_redacted_unavailable(self):
        original = copy.deepcopy(self.bridge)
        for key, value in [('Id', 'b' * 64), ('Name', 'foreign'), ('Driver', 'overlay'),
                           ('IPAM', {'Config': []}), ('Containers', {})]:
            self.bridge = dict(original, **{key: value})
            self.assertEqual('unavailable', self.access()['status'])
        self.probe.assert_not_called()
        self.bridge = original
        self.probe.side_effect = RuntimeError('REPLACED-private-detail')
        result = self.access()
        self.assertEqual('unavailable', result['status'])
        self.assertNotIn('REPLACED-private-detail', json.dumps(result))
        self.assertFalse(result['operator_handoff_usable'])


class NativeStatusProbeTests(unittest.TestCase):
    def run_probe_script(self, raw, status=200):
        response = Mock(status=status)
        response.read.return_value = raw
        connection = Mock()
        connection.getresponse.return_value = response
        with patch('http.client.HTTPConnection', return_value=connection) as factory, \
                patch('sys.argv', ['probe', '172.30.0.5']), \
                patch('socket.create_connection', side_effect=AssertionError('network forbidden')), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            try:
                exec(compile(adapters._ABS_STATUS_PROBE, '<native-status-probe>', 'exec'), {})
            finally:
                connection.close.assert_called_once()
        factory.assert_called_once_with('172.30.0.5', 80, timeout=2)
        connection.request.assert_called_once_with('GET', '/status', headers={
            'Accept': 'application/json', 'Connection': 'close'})
        response.read.assert_called_once_with(4097)
        return output.getvalue()

    def test_native_probe_accepts_initialized_or_uninitialized_without_accounts_or_raw_output(self):
        for initialized in (False, True):
            raw = json.dumps({'app': 'audiobookshelf', 'serverVersion': '2.38.0',
                              'isInit': initialized, 'private': 'REPLACED-private-detail'}).encode()
            self.assertEqual('ok\n', self.run_probe_script(raw))

    def test_native_probe_rejects_redirects_errors_oversize_and_wrong_application(self):
        valid = {'app': 'audiobookshelf', 'serverVersion': '2.38.0', 'isInit': False}
        cases = [(json.dumps(valid).encode(), status) for status in (201, 302, 401, 500)]
        cases += [(raw, 200) for raw in (b'', b'bad', b'[]', b' ' * 4097,
            json.dumps(dict(valid, app='foreign')).encode(),
            json.dumps(dict(valid, serverVersion='different')).encode(),
            json.dumps(dict(valid, isInit=0)).encode())]
        for raw, status in cases:
            with self.subTest(status=status, size=len(raw)), self.assertRaises((ValueError, TypeError)):
                self.run_probe_script(raw, status)

    def test_supervisor_is_bounded_and_receives_only_fixed_code_and_observed_ipv4(self):
        with patch.object(adapters.publication, '_run_bounded_process', return_value=b'ok\n') as run:
            adapters._probe_abs_status('172.30.0.5')
        command, fds, environment, budget = run.call_args.args
        self.assertEqual(('-I', '-B', '-c', adapters._ABS_STATUS_PROBE, '172.30.0.5'), command[1:])
        self.assertEqual((), fds)
        self.assertEqual({'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8'}, environment)
        self.assertEqual(5, budget.limits.elapsed_seconds)
        self.assertEqual(5, budget.limits.subprocess_seconds)
        self.assertEqual(8192, budget.limits.subprocess_output_bytes)
        self.assertEqual({'account_git': False, 'require_empty_stderr': True}, run.call_args.kwargs)
        with patch.object(adapters.publication, '_run_bounded_process', return_value=b'private'):
            with self.assertRaises(adapters.ValidationError):
                adapters._probe_abs_status('172.30.0.5')
