"""Fake-only native welcome evidence; no socket, Docker, VM or account operations."""
import copy
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

SPEC = importlib.util.spec_from_file_location('native_readback_guest', Path(__file__).with_name('installer_guest.py'))
guest = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(guest)


def welcome():
    return {'result': {'data': {'json': {'current': 'start', 'previous': None}}}}


class NativeWelcomeTests(unittest.TestCase):
    def setUp(self):
        self.remote = {'onboarding': welcome(), 'accounts': [], 'claim': None, 'boards': []}
        self.before = copy.deepcopy(self.remote)
        self.response = Mock(status=200)
        self.response.read.side_effect = lambda limit: json.dumps(self.remote['onboarding']).encode()[:limit]
        self.connection = Mock()
        self.connection.getresponse.return_value = self.response
        self.transport = SimpleNamespace(_trusted_context=Mock(return_value=object()),
                                         _Connection=Mock(return_value=self.connection))
        self.settings = SimpleNamespace(ingress='10.0.2.15')
        self.no_socket = patch('socket.create_connection', side_effect=AssertionError('live socket forbidden'))
        self.no_socket.start()
        self.addCleanup(self.no_socket.stop)

    def readback(self):
        return guest.homarr_native_welcome(self.settings, self.transport)

    def test_native_welcome_returns_only_closed_pending_evidence(self):
        self.assertEqual(self.readback(), {'native_welcome_pending': True})
        self.connection.request.assert_called_once_with('GET', '/api/trpc/onboard.currentStep',
                                                        headers={'Accept': 'application/json'})
        self.response.read.assert_called_once_with(4097)
        self.connection.close.assert_called_once_with()
        self.response.close.assert_called_once_with()
        self.assertEqual(self.remote, self.before)

    def test_rejects_later_or_ambiguous_response_with_sanitized_failure(self):
        invalid = [None, [], {}, {'error': 'REPLACED-private-response'},
                   {'result': {'data': {'json': {'current': 'start'}}}},
                   dict(welcome(), unexpected=True)]
        for step in ('user', 'group', 'setup', 'finish', 'unknown', None, True):
            document = welcome()
            document['result']['data']['json']['current'] = step
            invalid.append(document)
        for previous in ('start', 'group', False, 0, []):
            document = welcome()
            document['result']['data']['json']['previous'] = previous
            invalid.append(document)
        for layer in ('result', 'data', 'json'):
            document = welcome()
            node = document['result']
            if layer in ('data', 'json'):
                node = node['data']
            if layer == 'json':
                node = node['json']
            node['unexpected'] = 'REPLACED-private-response'
            invalid.append(document)
        for document in invalid:
            with self.subTest(document=document):
                self.remote['onboarding'] = document
                with self.assertRaisesRegex(ValueError, '^Homarr native welcome readback failed$'):
                    self.readback()
        self.assertEqual(self.connection.close.call_count, len(invalid))

    def test_rejects_http_errors_redirects_oversize_and_malformed_bytes(self):
        valid = json.dumps(welcome()).encode()
        cases = [(code, valid) for code in (201, 204, 302, 307, 401, 500)]
        cases += [(200, raw) for raw in (b'', b'REPLACED-private-response', b'\xff',
            valid + b' ' * 4096,
            b'{"result":{"data":{"json":{"current":"finish","current":"start","previous":null}}}}')]
        self.response.read.side_effect = None
        for status, raw in cases:
            with self.subTest(status=status, raw_length=len(raw)):
                self.response.status = status
                self.response.read.return_value = raw
                with self.assertRaisesRegex(ValueError, '^Homarr native welcome readback failed$') as caught:
                    self.readback()
                self.assertTrue(caught.exception.__suppress_context__)
        self.assertEqual(self.connection.close.call_count, len(cases))

    def test_transport_failures_are_sanitized_and_connection_closed(self):
        for action in (self.transport._trusted_context, self.transport._Connection,
                       self.connection.request, self.connection.getresponse, self.response.read):
            with self.subTest(action=action):
                action.side_effect = TimeoutError('REPLACED-private-transport')
                with self.assertRaisesRegex(ValueError, '^Homarr native welcome readback failed$') as caught:
                    self.readback()
                self.assertTrue(caught.exception.__suppress_context__)
                action.side_effect = None
        self.assertEqual(self.connection.close.call_count, 3)


class TrustedWireTests(unittest.TestCase):
    def setUp(self):
        import io
        path = Path(__file__).resolve().parents[2] / 'platform/homarr/session.py'
        spec = importlib.util.spec_from_file_location('native_welcome_transport', path)
        self.transport = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.transport)
        self.wire = Mock()
        payload = json.dumps(welcome()).encode()
        self.wire.makefile.return_value = io.BytesIO(
            b'HTTP/1.1 200 OK\r\nContent-Length: ' + str(len(payload)).encode() + b'\r\n\r\n' + payload)
        self.context = Mock()
        self.context.wrap_socket.return_value = self.wire
        self.settings = SimpleNamespace(ingress='10.0.2.15')

    def test_real_http_parser_uses_only_canonical_trusted_anonymous_get(self):
        with patch.object(self.transport.ssl, 'SSLContext', return_value=self.context) as context_type, \
                patch.object(self.transport.socket, 'create_connection', return_value=self.wire) as connect:
            self.assertEqual(guest.homarr_native_welcome(self.settings, self.transport),
                             {'native_welcome_pending': True})
        context_type.assert_called_once_with(self.transport.ssl.PROTOCOL_TLS_CLIENT)
        self.context.load_verify_locations.assert_called_once_with(
            cafile='/srv/wildstone/config/platform/caddy/wildstone-local-root.crt')
        connect.assert_called_once_with(('10.0.2.15', 443), 10)
        self.context.wrap_socket.assert_called_once_with(
            self.wire, server_hostname='wildstone.home.arpa')
        outgoing = b''.join(args.args[0] for args in self.wire.sendall.call_args_list)
        self.assertIn(b'GET /api/trpc/onboard.currentStep HTTP/1.1\r\n', outgoing)
        self.assertIn(b'Host: wildstone.home.arpa\r\n', outgoing)
        self.assertNotIn(b'Cookie:', outgoing)
        self.assertNotIn(b'Authorization:', outgoing)
        self.assertNotIn(b'POST', outgoing)
        self.wire.close.assert_called()

    def test_reused_transport_enforces_absolute_deadline_before_header_read(self):
        with patch.object(self.transport.ssl, 'SSLContext', return_value=self.context), \
                patch.object(self.transport.socket, 'create_connection', return_value=self.wire), \
                patch.object(self.transport.time, 'monotonic', side_effect=[0, 1, 2, 31]):
            with self.assertRaisesRegex(ValueError, '^Homarr native welcome readback failed$'):
                guest.homarr_native_welcome(self.settings, self.transport)
        self.wire.close.assert_called()


class ProofWelcomeTests(unittest.TestCase):
    def test_proof_derives_pending_flags_and_requires_absent_installer_receipt(self):
        from contextlib import ExitStack
        from unittest.mock import MagicMock
        from bootstrap import boot_install
        settings = SimpleNamespace(ingress='10.0.2.15')
        source = Path('/artifact')
        paths = {}
        def fake_path(name):
            name = str(name)
            if name not in paths:
                value = paths[name] = MagicMock()
                value.exists.return_value = False
                value.is_symlink.return_value = False
                value.is_file.return_value = True
                value.stat.return_value = SimpleNamespace(st_uid=0)
                value.lstat.return_value = SimpleNamespace(st_mode=0o100600, st_uid=0,
                                                           st_nlink=1, st_size=10)
                value.read_bytes.return_value = b'Before=docker.service\nExecStart=/fixture'
                value.read_text.return_value = 'fixture-identity'
                value.rglob.return_value = []
            return paths[name]
        edge = fake_path('/etc/systemd/system/docker.service.requires/wildstone-foundation-secrets.service')
        edge.is_symlink.return_value = True
        edge.resolve.return_value = fake_path('/etc/systemd/system/wildstone-foundation-secrets.service')
        foundation = Mock()
        foundation.Runtime.return_value.probe_arcane_handoff.return_value = {
            'local_auth_enabled': True, 'oidc_disabled': True}
        foundation.Runtime.return_value.lldap_handoff.return_value = {'private_ui_verified': True}
        foundation._module.return_value = object()
        foundation.route_inventory.return_value = {
            'homarr': SimpleNamespace(host='wildstone.home.arpa'),
            'auth': SimpleNamespace(host='auth.wildstone.home.arpa'),
            'arcane': SimpleNamespace(host='arcane.wildstone.home.arpa'),
        }
        for pending, receipt_exists in ((False, False), (True, False), (True, True)):
            with self.subTest(pending=pending, receipt=receipt_exists), ExitStack() as stack:
                fake_path('/var/lib/wildstone/homarr-onboarding/receipt.json').exists.return_value = receipt_exists
                stack.enter_context(patch.object(guest, 'Path', side_effect=fake_path))
                stack.enter_context(patch.object(guest, 'load_release', return_value=(source, foundation, settings)))
                stack.enter_context(patch.object(guest, 'observe_health', return_value=(dict.fromkeys(guest.SERVICES, True), {})))
                stack.enter_context(patch.object(guest, 'command', return_value=b'inactive'))
                stack.enter_context(patch('socket.gethostbyname', return_value=settings.ingress))
                stack.enter_context(patch.object(guest.os, 'readlink', return_value='fixture-generation'))
                stack.enter_context(patch.object(boot_install, 'plan', return_value={'release': '/artifact'}))
                stack.enter_context(patch.object(boot_install, '_bundle', return_value=(None, None, {boot_install.TEMPLATE: b'fixture'})))
                stack.enter_context(patch.object(boot_install, '_release_matches'))
                stack.enter_context(patch.object(boot_install, '_same_file'))
                readback = stack.enter_context(patch.object(guest, 'homarr_native_welcome',
                    return_value={'native_welcome_pending': pending}))
                write = stack.enter_context(patch.object(guest, 'write_private'))
                if not pending or receipt_exists:
                    with self.assertRaises(ValueError):
                        guest.proof(_emit=False)
                    write.assert_not_called()
                else:
                    guest.proof(_emit=False)
                    result = json.loads(write.call_args.args[1])
                    self.assertTrue(result['homarr_handoff'])
                    self.assertTrue(result['account_setup_pending'])
                    self.assertEqual(result['homarr_native_welcome'], {'native_welcome_pending': True})
                    readback.assert_called_once_with(settings, foundation._module.return_value)
                if receipt_exists:
                    readback.assert_not_called()


if __name__ == '__main__':
    unittest.main()
