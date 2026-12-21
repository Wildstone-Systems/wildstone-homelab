"""Real setup/preparation verification with isolated disk and fake external adapters.

Also runnable against an extracted bundle: load this test module by path after
putting ONLY the extraction on sys.path. No Docker, network, package or VM writes.
"""
import base64
import contextlib
import copy
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock
from bootstrap import install, foundation as f, foundation_images, boot_install, network_discovery as n, preflight


class Custody:
    generated = 0
    identity = '-'.join(('AGE', 'SECRET', 'KEY', 'REPLACED'))
    recipient = 'age1replacedrecipient'

    def generate_identity(self):
        self.generated += 1
        return self.identity, self.recipient

    def recipient_for_identity(self, identity):
        assert identity.strip() == self.identity
        return self.recipient

    def encrypt(self, plaintext, recipient):
        return json.dumps({'ciphertext': base64.b64encode(plaintext).decode(),
                           'sops': {'age': [{'recipient': recipient}]}}).encode()

    def decrypt(self, ciphertext, identity_path):
        assert identity_path.read_text().strip() == self.identity
        return base64.b64decode(json.loads(ciphertext)['ciphertext'])


class PreparedContinuationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.settings = f.Settings(self.root, '192.168.50.10', '10.71.0.0/24', os.getuid(), os.getgid())
        self.policy = __import__('bootstrap.prerequisites', fromlist=['default_policy']).default_policy()
        self.custody = Custody()
        self.crypto = mock.Mock()
        self.crypto.signing_key.return_value = 'REPLACED-runtime-signing-key'
        self.crypto.client_digest.return_value = 'REPLACED-runtime-digest'
        self.observed = {'addresses': [
            {'ifname': 'ens3', 'flags': ['UP', 'LOWER_UP'], 'addr_info': [
                {'family': 'inet', 'local': self.settings.ingress, 'prefixlen': 24, 'scope': 'global'}]},
            {'ifname': 'docker0', 'flags': ['UP', 'NO-CARRIER'], 'link_type': 'ether',
             'linkinfo': {'info_kind': 'bridge'}, 'addr_info': [
                {'family': 'inet', 'local': '172.17.0.1', 'prefixlen': 16, 'scope': 'global'}]}],
            'routes': [{'dst': 'default', 'dev': 'ens3'}],
            'networks': [{'Name': 'bridge', 'Id': 'd' * 64, 'Driver': 'bridge', 'Internal': False,
                'Options': {'com.docker.network.bridge.default_bridge': 'true',
                            'com.docker.network.bridge.name': 'docker0'},
                'Labels': {}, 'IPAM': {'Config': [{'Subnet': '172.17.0.0/16'}]}}]}
        self.runtime = mock.Mock()
        self.runtime.probe_arcane_handoff.return_value = {'local_auth_enabled': True, 'oidc_disabled': True}
        self.runtime.probe_homarr.return_value = {'available_verified': True}
        self.runtime.lldap_handoff.return_value = {'tunnel_command': 'REPLACED-private-tunnel'}
        self.runtime.start_service.side_effect = self.start_service
        self.layout = f._layout(self.settings)
        self.receipt = self.root / self.policy.installation_identity_path.lstrip('/')

    def fake_git(self, argv, **kwargs):
        self.assertEqual(argv[:3], ('git', 'init', '--quiet'))
        descriptor, = kwargs['pass_fds']
        os.mkdir('.git', mode=0o700, dir_fd=descriptor)
        return subprocess.CompletedProcess(argv, 0)

    def prepared(self):
        with mock.patch.object(subprocess, 'run', side_effect=self.fake_git):
            f.prepare(self.settings, approval=f.plan(self.settings)['approval'],
                      crypto=self.crypto, custody=self.custody)
        with mock.patch.object(install, '_ROOT_OWNER', (os.getuid(), os.getgid())):
            install._installation_identity(self.policy, root=self.root, create=True)
        self.crypto.reset_mock()

    def snapshot(self):
        return {str(p.relative_to(self.root)): (p.read_bytes(), p.stat().st_mode, p.stat().st_mtime_ns)
                for p in self.root.rglob('*') if p.is_file()}

    def start_service(self, settings, project, service):
        if not any(net['Name'] == 'wildstone-routing' for net in self.observed['networks']):
            for identity, name, subnet, gateway, internal, labels in (
                    ('a', 'wildstone-routing', self.settings.routing_subnet, '10.71.0.1', False,
                     {'wildstone.foundation': '1'}),
                    ('b', 'wildstone-identity_identity', '172.20.0.0/16', '172.20.0.1', True,
                     {'com.docker.compose.project': 'wildstone-identity', 'com.docker.compose.network': 'identity'})):
                device = 'br-' + identity * 12
                self.observed['networks'].append({'Name': name, 'Id': identity * 64, 'Driver': 'bridge',
                    'Internal': internal, 'Options': {}, 'Labels': labels,
                    'IPAM': {'Config': [{'Subnet': subnet, 'Gateway': gateway}]}})
                self.observed['addresses'].append({'ifname': device, 'flags': ['UP', 'LOWER_UP'],
                    'link_type': 'ether', 'linkinfo': {'info_kind': 'bridge'}, 'addr_info': [
                    {'family': 'inet', 'local': gateway, 'prefixlen': int(subnet.split('/')[1]), 'scope': 'global'},
                    self.linklocal()]})
                self.observed['routes'].append({'dst': subnet, 'dev': device, 'protocol': 'kernel',
                    'scope': 'link', 'prefsrc': gateway})
        self.observed['addresses'].append({'ifname': 'ep-' + service, 'master': 'br-' + 'a' * 12,
            'link_type': 'ether', 'linkinfo': {'info_kind': 'veth'}, 'flags': ['UP', 'LOWER_UP'],
            'addr_info': [self.linklocal()]})
        if service == 'caddy':
            trust = self.layout.repo / 'platform/caddy/wildstone-local-root.crt'
            trust.write_text('-----BEGIN CERTIFICATE-----\nUkVQTEFDRUQ=\n-----END CERTIFICATE-----\n')
            trust.chmod(0o644)

    @staticmethod
    def linklocal():
        return {'family': 'inet6', 'local': 'fe80::1234', 'prefixlen': 64, 'scope': 'link'}

    def setup(self, answer='yes', *, existing=True, drift=None):
        output = io.StringIO(); output.isatty = lambda: True
        terminal = io.StringIO(); terminal.isatty = lambda: True
        original_prepare, original_verify = f.prepare, f.verify
        original_arcane, original_homarr = f.arcane_plan, f.homarr_plan
        receipt_fn = install._installation_identity

        def prepare(settings, **kwargs):
            result = original_prepare(settings, crypto=self.crypto, custody=self.custody, **kwargs)
            # Real helper lifecycle: its removed endpoint leaves delayed docker0 IPv6LL.
            self.observed['addresses'][1]['addr_info'].append(self.linklocal())
            return result

        def prompt(label):
            if drift:
                drift()
            if isinstance(answer, BaseException):
                raise answer
            return answer

        with contextlib.ExitStack() as stack:
            stack.enter_context(contextlib.redirect_stdout(output))
            stack.enter_context(mock.patch('sys.stdin', terminal))
            stack.enter_context(mock.patch.object(subprocess, 'run', side_effect=self.fake_git))
            stack.enter_context(mock.patch.object(subprocess, 'Popen', side_effect=AssertionError('no processes')))
            stack.enter_context(mock.patch('socket.socket', side_effect=AssertionError('no network')))
            stack.enter_context(mock.patch.object(install, 'os', SimpleNamespace(**(vars(os) | {'geteuid': lambda: 0}))))
            stack.enter_context(mock.patch.object(install, '_ROOT_OWNER', (os.getuid(), os.getgid())))
            stack.enter_context(mock.patch.object(install, '_acquire_prerequisites', return_value='existing'))
            stack.enter_context(mock.patch.object(preflight, 'run_preflight', return_value=SimpleNamespace(result='pass')))
            stack.enter_context(mock.patch.object(install, '_identity_creation_allowed', return_value=not existing))
            stack.enter_context(mock.patch.object(install, '_installation_identity',
                side_effect=lambda policy, **kw: receipt_fn(policy, root=self.root, **kw)))
            stack.enter_context(mock.patch.object(install, '_service_ownership'))
            stack.enter_context(mock.patch.object(n, 'inspect', side_effect=lambda: copy.deepcopy(self.observed)))
            stack.enter_context(mock.patch.object(n, 'select', return_value=self.settings))
            stack.enter_context(mock.patch.object(foundation_images, 'plan', return_value={'missing': []}))
            stack.enter_context(mock.patch.object(f, 'Runtime', return_value=self.runtime))
            self.prepare_spy = stack.enter_context(mock.patch.object(f, 'prepare', side_effect=prepare))
            stack.enter_context(mock.patch.object(f, 'verify', side_effect=lambda s, **kw: original_verify(s, custody=self.custody)))
            stack.enter_context(mock.patch.object(f, 'arcane_plan', side_effect=lambda s, **kw: original_arcane(s, custody=self.custody)))
            stack.enter_context(mock.patch.object(f, 'homarr_plan', side_effect=lambda s, **kw: original_homarr(s, custody=self.custody)))
            # Checkout has no manifest; extracted runs use the actual bundle verifier.
            if not (f.SOURCE / 'MANIFEST.json').exists():
                stack.enter_context(mock.patch.object(boot_install, 'plan', return_value={'approval': 'REPLACED-boot'}))
            self.boot = stack.enter_context(mock.patch.object(install, '_install_boot', return_value=True))
            stack.enter_context(mock.patch.object(f, 'reveal_arcane_initial_password', return_value='secret_display_skipped'))
            stack.enter_context(mock.patch.object(f, 'reveal_lldap_admin_password', return_value='secret_display_skipped'))
            self.prompt = stack.enter_context(mock.patch('builtins.input', side_effect=prompt))
            status = install.main(['--setup'])
        return status, output.getvalue()

    def test_fresh_setup_real_helper_boundary_and_all_services(self):
        status, output = self.setup(existing=False)
        self.assertEqual(status, 0, output)
        self.assertIn('BASIC-DEPLOYMENT-READY', output)
        self.assertEqual(self.runtime.start_service.call_count, 5)
        self.assertEqual(self.custody.generated, 1)
        self.prepare_spy.assert_called_once()

    def test_existing_setup_preserves_receipt_keys_ciphertext_and_current_generation(self):
        self.prepared()
        before = self.snapshot()
        generation = os.readlink(self.layout.runtime / 'current')
        status, output = self.setup()
        self.assertEqual(status, 0, output)
        self.assertIn('continue', self.prompt.call_args.args[0])
        self.assertIn('BASIC-DEPLOYMENT-READY', output)
        self.prepare_spy.assert_not_called()
        self.crypto.assert_not_called()
        self.crypto.signing_key.assert_not_called()
        self.crypto.client_digest.assert_not_called()
        self.crypto.check_dependencies.assert_not_called()
        self.assertEqual(self.custody.generated, 1)
        self.assertEqual(generation, os.readlink(self.layout.runtime / 'current'))
        after = self.snapshot()
        for path, value in before.items():
            self.assertEqual(after[path], value, path)
        self.assertEqual(set(after) - set(before), {'srv/wildstone/config/platform/caddy/wildstone-local-root.crt'})

    def test_existing_decline_or_cancel_is_no_writes_no_start(self):
        self.prepared()
        before = self.snapshot()
        for answer in ('no', EOFError(), KeyboardInterrupt()):
            with self.subTest(answer=type(answer).__name__):
                self.setup(answer)
                self.assertEqual(before, self.snapshot())
                self.runtime.start_service.assert_not_called()
                self.prepare_spy.assert_not_called()
                self.boot.assert_not_called()

    def test_existing_mismatched_or_foreign_state_is_refused_without_writes(self):
        self.prepared()
        for path in (self.receipt, self.layout.repo / 'projects/identity/.env',
                     self.layout.runtime / 'current/identity/lldap-bind-password'):
            original = path.read_bytes()
            path.write_bytes(b'REPLACED-conflict')
            before = self.snapshot()
            status, output = self.setup()
            self.assertEqual(status, 1, output)
            self.assertEqual(before, self.snapshot())
            self.runtime.start_service.assert_not_called()
            self.prompt.assert_not_called()
            path.write_bytes(original)

    def test_existing_missing_generation_receipt_key_or_conflicting_permissions_refuses(self):
        self.prepared()
        for target in (self.receipt, self.layout.identity, self.layout.runtime / 'current'):
            parked = target.with_name(target.name + '.parked')
            target.rename(parked)
            before = self.snapshot()
            status, output = self.setup()
            self.assertEqual(status, 1, output)
            self.assertEqual(before, self.snapshot())
            self.prompt.assert_not_called()
            self.runtime.start_service.assert_not_called()
            parked.rename(target)
        target = self.layout.repo / 'projects/identity/.env'
        target.chmod(0o600)
        before = self.snapshot()
        status, output = self.setup()
        self.assertEqual(status, 1, output)
        self.assertEqual(before, self.snapshot())
        self.prompt.assert_not_called()
        self.runtime.start_service.assert_not_called()

    def test_existing_network_or_generation_drift_after_consent_never_starts(self):
        self.prepared()
        for kind in ('network', 'generation', 'receipt'):
            target = self.layout.runtime / 'current/identity/lldap-bind-password'
            original, receipt = target.read_bytes(), self.receipt.read_bytes()
            def drift():
                if kind == 'network':
                    self.observed['routes'].append({'dst': '192.0.2.0/24', 'dev': 'docker0'})
                elif kind == 'generation':
                    target.write_bytes(b'REPLACED-drift')
                else:
                    self.receipt.write_bytes(receipt + b'\n')
            with self.subTest(kind=kind):
                status, output = self.setup(drift=drift)
                self.assertEqual(status, 1, output)
                self.runtime.start_service.assert_not_called()
                self.prepare_spy.assert_not_called()
                self.boot.assert_not_called()
            target.write_bytes(original)
            self.receipt.write_bytes(receipt)
            self.observed['routes'] = self.observed['routes'][:1]


if __name__ == '__main__':
    unittest.main()
