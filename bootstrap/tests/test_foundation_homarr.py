"""Fake-only Homarr startup coverage; no Docker, VM, apt or live HTTP.

Only fixture-local Git is real. Every process/network runtime boundary is blocked.
"""
import copy
import json
import os
from pathlib import Path
import re
import ssl
import tempfile
import unittest
from unittest import mock

from bootstrap import foundation as f
from bootstrap.tests.test_secret_custody import FakeRunner


class HomarrTests(unittest.TestCase):
    access_profile = 'hostname-native'
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.settings = f.Settings(Path(self.temporary.name), '192.168.50.10',
                                   '172.28.0.0/24', os.getuid(), os.getgid(), self.access_profile)
        self.custody = FakeRunner()
        crypto = mock.Mock()
        crypto.signing_key.return_value = 'REPLACED-runtime-signing-key'
        crypto.client_digest.return_value = 'REPLACED-runtime-digest'
        self.addCleanup(mock.patch.stopall)
        mock.patch.object(f.Runtime, 'run', side_effect=AssertionError('real runtime forbidden')).start()
        mock.patch.object(f.socket, 'create_connection', side_effect=AssertionError('real network forbidden')).start()
        f.prepare(self.settings, approval=f.plan(self.settings)['approval'],
                  crypto=crypto, custody=self.custody)
        self.layout = f._layout(self.settings)
        self.trust = self.layout.repo / 'platform/caddy/wildstone-local-root.crt'
        # Certificate parsing is fake; TLS itself gets an explicit fake per probe test.
        self.trust.write_text('-----BEGIN CERTIFICATE-----\nUkVQTEFDRUQ=\n-----END CERTIFICATE-----\n')
        self.trust.chmod(0o644)
        mock.patch.object(f.ssl, 'PEM_cert_to_DER_cert', return_value=b'REPLACED-DER').start()

    def snapshot(self):
        return {str(p.relative_to(self.settings.root)): (p.read_bytes(), p.stat().st_mode)
                for p in self.settings.root.rglob('*') if p.is_file()}

    def test_approved_start_and_existing_healthy_rerun_only_report_availability(self):
        self.assertTrue(hasattr(f, 'homarr_plan'), 'Homarr approved startup missing')
        planned = f.homarr_plan(self.settings, custody=self.custody)
        self.assertEqual(planned['startup'], ['homarr'])
        self.assertEqual(planned['route'], 'https://wildstone.home.arpa')
        self.assertTrue(planned['requires_existing_image'])
        self.assertIn('@sha256:', planned['image'])
        self.assertEqual(planned['published_ports'], [])
        self.assertEqual(planned['project_path'], str(self.layout.repo / 'projects/homarr'))
        runtime = mock.Mock()
        runtime.probe_homarr.return_value = {'available_verified': True}
        before = self.snapshot()
        for _ in range(2):
            runtime.reset_mock()
            report = f.start_homarr(self.settings, approval=planned['approval'],
                                    runtime=runtime, custody=self.custody)
            self.assertEqual(report['status'], 'homarr-available-unonboarded')
            self.assertEqual(report['route'], 'https://wildstone.home.arpa')
            for field in ('dashboard_ready', 'user_authenticated', 'onboarding_verified',
                          'client_dns_verified', 'client_trust_verified', 'reboot_qualified'):
                self.assertIs(report[field], False)
            self.assertIn('private DNS and client trust', report['gates'])
            self.assertEqual(runtime.mock_calls, [
                mock.call.check_projects(self.settings, projects=('homarr',)),
                mock.call.ensure_network(self.settings),
                mock.call.start_service(self.settings, 'homarr', 'homarr'),
                mock.call.check_projects(self.settings, projects=('homarr',)),
                mock.call.probe_homarr(self.settings)])
        self.assertEqual(before, self.snapshot())
        self.assertEqual(self.custody.generate_count, 1)


    def test_container_guard_requires_pinned_local_image_hash_and_no_host_ports(self):
        runtime = f.Runtime()
        image = re.search(r'^    image: (\S+)$',
            (f.SOURCE / 'platform/homarr/compose.yaml').read_text(), re.M).group(1)
        good = {'Config': {'Image': image, 'Labels': {
            'com.docker.compose.project': 'wildstone-homarr',
            'com.docker.compose.service': 'homarr',
            'com.docker.compose.config-hash': 'REPLACED-hash'}},
            'Image': 'REPLACED-image-id', 'HostConfig': {'PortBindings': {}},
            'NetworkSettings': {'Ports': {'7575/tcp': None}}}
        for conflict in ('none', 'hash', 'image-ref', 'image-id', 'host-port', 'runtime-port', 'duplicate'):
            entry = copy.deepcopy(good)
            if conflict == 'hash': entry['Config']['Labels']['com.docker.compose.config-hash'] = 'REPLACED-other'
            if conflict == 'image-ref': entry['Config']['Image'] = 'REPLACED-other'
            if conflict == 'image-id': entry['Image'] = 'REPLACED-other'
            if conflict == 'host-port': entry['HostConfig']['PortBindings'] = {'7575/tcp': [{'HostPort': '7575'}]}
            if conflict == 'runtime-port': entry['NetworkSettings']['Ports']['7575/tcp'] = [{'HostPort': '7575'}]
            observed = [entry, entry] if conflict == 'duplicate' else [entry]
            with self.subTest(conflict=conflict), mock.patch.object(runtime, 'compose', side_effect=[
                    b'homarr REPLACED-hash\n', b'REPLACED-one REPLACED-two' if conflict == 'duplicate' else b'REPLACED-one']) as compose, mock.patch.object(
                    runtime, 'run', side_effect=[json.dumps(observed).encode(),
                    json.dumps([{'Id': 'REPLACED-image-id'}]).encode()]) as run:
                if conflict == 'none':
                    runtime.check_projects(self.settings, projects=('homarr',))
                    self.assertEqual(run.call_args.args[0], ('docker', 'image', 'inspect', image))
                else:
                    with self.assertRaises(f.FoundationError):
                        runtime.check_projects(self.settings, projects=('homarr',))
                self.assertFalse(any('up' in call.args for call in compose.mock_calls))
        with mock.patch.object(runtime, 'compose', side_effect=[b'homarr REPLACED-hash\n', b'']), mock.patch.object(
                runtime, 'run', side_effect=f.FoundationError('REPLACED-missing-image')):
            with self.assertRaises(f.FoundationError):
                runtime.check_projects(self.settings, projects=('homarr',))


    def test_start_is_bounded_to_homarr_without_pull_recreate_and_reads_actual_health(self):
        runtime = f.Runtime()
        for fault in ('none', 'unhealthy', 'stopped', 'missing-health', 'missing-id', 'multiple-id', 'runtime'):
            state = {'State': {'Running': fault != 'stopped', 'Health': {
                'Status': 'unhealthy' if fault == 'unhealthy' else 'healthy'}}}
            if fault == 'missing-health': del state['State']['Health']
            identifier = b'' if fault == 'missing-id' else b'REPLACED-one REPLACED-two' if fault == 'multiple-id' else b'REPLACED-container'
            with self.subTest(fault=fault), mock.patch.object(runtime, 'run', side_effect=(
                    f.FoundationError('REPLACED-private-error') if fault == 'runtime' else
                    [b'', identifier, json.dumps([state]).encode()])) as run:
                if fault == 'none':
                    runtime.start_service(self.settings, 'homarr', 'homarr')
                    self.assertEqual(run.call_args_list[-1].args[0], ('docker', 'inspect', 'REPLACED-container'))
                else:
                    with self.assertRaises(f.FoundationError):
                        runtime.start_service(self.settings, 'homarr', 'homarr')
                command = run.call_args_list[0].args[0]
                self.assertEqual(command[-10:], ('up', '-d', '--no-recreate', '--wait',
                    '--wait-timeout', '180', '--no-deps', '--pull', 'never', 'homarr'))
                self.assertIn(str(self.layout.repo / 'projects/homarr/.env'), command)
                self.assertIn(str(self.layout.repo / 'projects/homarr/compose.yaml'), command)


    def test_trusted_https_probe_checks_pinned_live_and_ready_without_login(self):
        self.assertTrue(hasattr(f.Runtime, 'probe_homarr'), 'trusted Homarr availability missing')
        connections = []
        bodies = [json.dumps({'status': 'healthy', 'healthChecks': {
            'database': {'status': 'healthy'}, 'redis': {'status': 'healthy'}}}).encode(), b'']
        def connection(host, port, **kwargs):
            self.assertEqual((host, port), ('wildstone.home.arpa', 443))
            self.assertEqual(kwargs['timeout'], 10)
            item = mock.Mock()
            item.getresponse.return_value.status = 200
            item.getresponse.return_value.read.return_value = bodies[len(connections)]
            connections.append(item)
            return item
        with mock.patch.object(f.ssl, 'create_default_context') as tls, mock.patch.object(
                f.http.client, 'HTTPSConnection', side_effect=connection), mock.patch.object(
                f.socket, 'create_connection') as connect:
            result = f.Runtime().probe_homarr(self.settings)
        self.assertEqual(result, {'available_verified': True})
        tls.assert_called_once_with(cafile=str(self.trust))
        self.assertEqual(connect.call_count, 2)
        for call in connect.call_args_list:
            self.assertEqual(call.args[0], (self.settings.ingress, 443))
        for call in tls.return_value.wrap_socket.call_args_list:
            self.assertEqual(call.kwargs['server_hostname'], 'wildstone.home.arpa')
        for item, path in zip(connections, ('/api/health/live', '/api/health/ready')):
            item.request.assert_called_once_with('GET', path, headers={'Accept': 'application/json'})
            item.getresponse.return_value.read.assert_called_once_with(65537)
            item.close.assert_called_once()


    def test_public_ca_conflicts_refuse_without_any_runtime_or_repair(self):
        approval = f.homarr_plan(self.settings, custody=self.custody)['approval']
        original = self.trust.read_bytes()
        for fault in ('missing', 'mode', 'symlink', 'hardlink', 'malformed', 'private-bundle', 'parser'):
            with self.subTest(fault=fault):
                self.trust.unlink()
                self.trust.write_bytes(original)
                self.trust.chmod(0o644)
                extra = self.trust.with_name('fixture-extra')
                if fault == 'missing': self.trust.unlink()
                if fault == 'mode': self.trust.chmod(0o600)
                if fault == 'symlink':
                    self.trust.rename(extra)
                    self.trust.symlink_to(extra)
                if fault == 'hardlink': os.link(self.trust, extra)
                if fault == 'malformed': self.trust.write_bytes(b'REPLACED-not-certificate')
                if fault == 'private-bundle': self.trust.write_bytes(original + b'REPLACED-private-key')
                before = self.snapshot()
                runtime = mock.Mock(spec=f.Runtime)
                with mock.patch.object(f.ssl, 'PEM_cert_to_DER_cert', side_effect=(
                        ValueError('REPLACED-sensitive-parser') if fault == 'parser' else None)):
                    with self.assertRaises(f.FoundationError):
                        f.homarr_plan(self.settings, custody=self.custody)
                    with self.assertRaises(f.FoundationError) as caught:
                        f.start_homarr(self.settings, approval=approval, runtime=runtime, custody=self.custody)
                self.assertNotIn('REPLACED-sensitive-parser', str(caught.exception))
                self.assertEqual(runtime.mock_calls, [])
                self.assertEqual(before, self.snapshot())
                if extra.exists(): extra.unlink()
                self.trust.unlink(missing_ok=True)
                self.trust.write_bytes(original)
                self.trust.chmod(0o644)


    def test_missing_and_stale_approval_have_zero_runtime_effects(self):
        from dataclasses import replace
        import shutil
        approval = f.homarr_plan(self.settings, custody=self.custody)['approval']
        before = self.snapshot()
        runtime = mock.Mock(spec=f.Runtime)
        for token, settings in ((None, self.settings), ('REPLACED-stale', self.settings),
                (approval, replace(self.settings, ingress='192.168.50.11')),
                (f.arcane_plan(self.settings, custody=self.custody)['approval'], self.settings)):
            with self.subTest(token=token), self.assertRaises(f.FoundationError):
                f.start_homarr(settings, approval=token, runtime=runtime, custody=self.custody)
        self.assertEqual(before, self.snapshot())
        # Valid but changed custody/projection/public CA must invalidate old approval.
        for path in (self.layout.repo / 'secrets/foundation.sops.json', self.trust):
            original = path.read_bytes()
            path.write_bytes(original + b'\n' if path.name.endswith('.json') else
                             original.replace(b'UkVQTEFDRUQ=', b'UkVQTEFDRUQx'))
            changed = self.snapshot()
            with self.assertRaises(f.FoundationError):
                f.start_homarr(self.settings, approval=approval, runtime=runtime, custody=self.custody)
            self.assertEqual(changed, self.snapshot())
            path.write_bytes(original)
        current = self.layout.runtime / 'current'
        target = os.readlink(current)
        new_target = 'generations/' + 'a' * 24
        shutil.copytree(self.layout.runtime / target, self.layout.runtime / new_target)
        current.unlink()
        current.symlink_to(new_target)
        with self.assertRaises(f.FoundationError):
            f.start_homarr(self.settings, approval=approval, runtime=runtime, custody=self.custody)
        current.unlink()
        current.symlink_to(target)
        self.assertEqual(runtime.mock_calls, [])

    def test_full_four_project_config_and_thirteen_secret_projection_required(self):
        approval = f.homarr_plan(self.settings, custody=self.custody)['approval']
        runtime = mock.Mock(spec=f.Runtime)
        paths = list(f._configuration(self.settings)) + [
            self.layout.runtime / 'current' / name for name in sorted(f.SECRET_PATHS)]
        self.assertEqual(len(f.SECRET_PATHS), 13)
        for path in paths:
            original = path.read_bytes()
            with self.subTest(path=path.name):
                path.write_bytes(original + b'REPLACED-operator-edit')
                before = self.snapshot()
                with self.assertRaises(f.FoundationError):
                    f.start_homarr(self.settings, approval=approval, runtime=runtime, custody=self.custody)
                self.assertEqual(before, self.snapshot())
                path.write_bytes(original)
        self.assertEqual(runtime.mock_calls, [])
        public = json.dumps(f.homarr_plan(self.settings, custody=self.custody))
        for name in f.SECRET_PATHS:
            self.assertNotIn((self.layout.runtime / 'current' / name).read_text(), public)
        env = (self.layout.repo / 'projects/homarr/.env').read_text()
        self.assertIn('WILDSTONE_ROUTING_NETWORK=wildstone-routing', env)
        self.assertIn('CADDY_PUBLIC_ROOT_CA_FILE=' + str(self.trust), env)
        self.assertIn('HOMARR_AUTH_SECRET_FILE=', env)
        self.assertNotIn('AUTH_SECRET=', env)

    def test_stage_failures_and_missing_proof_preserve_state_and_redact(self):
        approval = f.homarr_plan(self.settings, custody=self.custody)['approval']
        before = self.snapshot()
        for stage in ('check_projects', 'ensure_network', 'start_service', 'probe_homarr', 'proof', 'postcheck'):
            runtime = mock.Mock(spec=f.Runtime)
            runtime.probe_homarr.return_value = {'available_verified': True}
            if stage == 'proof': runtime.probe_homarr.return_value = {}
            elif stage == 'postcheck': runtime.check_projects.side_effect = [None, f.FoundationError('REPLACED-private')]
            else: getattr(runtime, stage).side_effect = f.FoundationError('REPLACED-private')
            with self.subTest(stage=stage), self.assertRaises(f.FoundationError) as caught:
                f.start_homarr(self.settings, approval=approval, runtime=runtime, custody=self.custody)
            self.assertIn('existing state preserved', str(caught.exception))
            self.assertNotIn('REPLACED-private', str(caught.exception))
            if stage == 'check_projects': runtime.ensure_network.assert_not_called()
            if stage in ('check_projects', 'ensure_network'): runtime.start_service.assert_not_called()
            if stage in ('check_projects', 'ensure_network', 'start_service', 'postcheck'):
                runtime.probe_homarr.assert_not_called()
            self.assertEqual(before, self.snapshot())

    def test_https_failures_are_bounded_redacted_and_never_follow_redirects(self):
        good = json.dumps({'status': 'healthy', 'healthChecks': {
            'database': {'status': 'healthy'}, 'redis': {'status': 'healthy'}}}).encode()
        cases = [((302, b'REPLACED-private'),), ((503, b'REPLACED-private'),),
            ((200, b'{}'),), ((200, b'{"status":"healthy","status":"unhealthy"}'),),
            ((200, b' ' * 65537),), ((200, b'null'),), ((200, b'{"status":NaN}'),),
            ((200, good.replace(b'healthy', b'unhealthy')),),
            ((200, good), (503, b'REPLACED-private')),
            ((200, good), (302, b'')), ((200, good), (200, b'REPLACED-not-ready'))]
        for scenario in cases:
            connections = []
            def connection(*args, **kwargs):
                status, body = scenario[len(connections)]
                item = mock.Mock()
                item.getresponse.return_value.status = status
                item.getresponse.return_value.read.return_value = body
                connections.append(item)
                return item
            with self.subTest(scenario=scenario), mock.patch.object(f.ssl, 'create_default_context'), mock.patch.object(
                    f.http.client, 'HTTPSConnection', side_effect=connection), mock.patch.object(
                    f.socket, 'create_connection'), self.assertRaises(f.FoundationError) as caught:
                f.Runtime().probe_homarr(self.settings)
            self.assertNotIn('REPLACED-private', str(caught.exception))
            self.assertEqual(len(connections), len(scenario))
            self.assertTrue(all(item.close.called for item in connections))
        for fault in ('ca', 'tls', 'timeout', 'http'):
            connection = mock.Mock()
            with self.subTest(fault=fault), mock.patch.object(f.ssl, 'create_default_context') as tls, mock.patch.object(
                    f.http.client, 'HTTPSConnection', return_value=connection), mock.patch.object(
                    f.socket, 'create_connection') as connect:
                error = ssl.SSLCertVerificationError('REPLACED-private')
                if fault == 'ca': tls.side_effect = error
                if fault == 'tls': tls.return_value.wrap_socket.side_effect = error
                if fault == 'timeout': connect.side_effect = TimeoutError('REPLACED-private')
                if fault == 'http': connection.getresponse.side_effect = f.http.client.HTTPException('REPLACED-private')
                with self.assertRaises(f.FoundationError) as caught:
                    f.Runtime().probe_homarr(self.settings)
                self.assertNotIn('REPLACED-private', str(caught.exception))
                if fault != 'http': connection.request.assert_not_called()


if __name__ == '__main__':
    unittest.main()
