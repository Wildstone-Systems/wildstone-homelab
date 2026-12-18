"""Fake-only Arcane foundation adapter tests: no Docker, HTTP or package writes.

All process/network boundaries fail closed unless replaced by explicit fakes.
"""
import json
import re
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from bootstrap import foundation as f
from bootstrap.tests.test_secret_custody import FakeRunner


class ArcaneTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.settings = f.Settings(Path(self.temporary.name), '192.168.50.10',
                                   '172.28.0.0/24', os.getuid(), os.getgid())
        self.custody = FakeRunner()
        crypto = mock.Mock()
        crypto.signing_key.return_value = 'REPLACED-runtime-signing-key'
        crypto.client_digest.return_value = 'REPLACED-runtime-digest'
        # Preparation uses local fixture Git custody only; crypto is fake.
        f.prepare(self.settings, approval=f.plan(self.settings)['approval'],
                  crypto=crypto, custody=self.custody)
        self.process = mock.patch.object(f.Runtime, 'run', side_effect=AssertionError('real process forbidden'))
        self.process.start()
        self.addCleanup(self.process.stop)
        self.network = mock.patch.object(f.socket, 'create_connection', side_effect=AssertionError('real HTTP forbidden'))
        self.network.start()
        self.addCleanup(self.network.stop)

    def test_root_secret_custody_requires_arcane_root_not_caddy_identity(self):
        from dataclasses import replace
        settings = replace(self.settings, uid=10001, gid=10002)
        config = f._configuration(settings)
        projects = f._layout(settings).repo / 'projects'
        arcane = config[projects / 'arcane/.env'].decode().splitlines()
        caddy = config[projects / 'caddy/.env'].decode().splitlines()
        self.assertIn('PUID=0', arcane)
        self.assertIn('PGID=0', arcane)
        self.assertIn('CADDY_UID=10001', caddy)
        self.assertIn('CADDY_GID=10002', caddy)
        self.assertEqual(config[projects / 'arcane/compose.yaml'],
                         (f.SOURCE / 'platform/arcane/compose.yaml').read_bytes())
        report = f.plan(settings)
        self.assertEqual(report['arcane_runtime_identity'], {'uid': 0, 'gid': 0})
        self.assertEqual(report['ownership'], {'uid': 10001, 'gid': 10002})

    def test_old_nonroot_arcane_environment_is_refused_without_repair(self):
        project = f._layout(self.settings).repo / 'projects/arcane/.env'
        original = project.read_bytes()
        project.write_bytes(original.replace(b'PUID=0\n', b'PUID=10001\n')
                           .replace(b'PGID=0\n', b'PGID=10001\n'))
        before = self.snapshot()
        with self.assertRaises(f.FoundationError):
            f.verify(self.settings, custody=self.custody)
        self.assertEqual(before, self.snapshot())

    def test_private_tty_reveal_never_writes_captured_stdio(self):
        import contextlib
        import io
        import pty
        import select
        import secrets
        import time
        password = secrets.token_urlsafe(32).encode()
        path = self.settings.root / 'srv/wildstone/platform/arcane/data/initial-admin-password'
        path.write_bytes(password + b'\n')
        path.chmod(0o600)
        child, master = pty.fork()
        if child == 0:
            captured = io.StringIO()
            with contextlib.redirect_stdout(captured), contextlib.redirect_stderr(captured):
                result = f.reveal_arcane_initial_password(self.settings)
            os._exit(0 if result == 'operator-first-sign-in-pending' and not captured.getvalue() else 1)
        output = bytearray()
        deadline = time.monotonic() + 5
        answered = False
        try:
            while time.monotonic() < deadline:
                if not select.select([master], [], [], 0.1)[0]:
                    continue
                try:
                    value = os.read(master, 8192)
                except OSError:
                    break
                if not value:
                    break
                output.extend(value)
                if not answered and b'or skip: ' in output:
                    os.write(master, b'reveal\n')
                    answered = True
            self.assertTrue(answered, 'private reveal prompt absent')
            self.assertTrue(password in output, 'native credential not delivered on private TTY')
            self.assertEqual(os.waitpid(child, 0)[1], 0)
            child = None
        finally:
            os.close(master)
            if child is not None:
                import signal
                os.kill(child, signal.SIGKILL)
                os.waitpid(child, 0)
            output.clear()

    def test_private_tty_refuses_unsafe_native_file_without_revealing_it(self):
        import secrets
        password = secrets.token_urlsafe(32).encode()
        path = self.settings.root / 'srv/wildstone/platform/arcane/data/initial-admin-password'
        path.write_bytes(password + b'\n')
        original_open = os.open
        for kind in ('public-mode', 'symlink', 'hardlink', 'missing'):
            path.chmod(0o600 if kind != 'public-mode' else 0o644)
            alias = path.with_name('native-fixture')
            if kind == 'symlink':
                path.rename(alias)
                path.symlink_to(alias)
            elif kind == 'hardlink':
                os.link(path, alias)
            elif kind == 'missing':
                path.rename(alias)
            try:
                def opened(target, flags):
                    return 999 if target == '/dev/tty' else original_open(target, flags)
                with self.subTest(kind=kind), mock.patch.object(f.os, 'open', side_effect=opened), \
                        mock.patch.object(f.os, 'isatty', return_value=True), \
                        mock.patch.object(f.os, 'tcgetpgrp', return_value=os.getpgrp()), \
                        mock.patch.object(f.os, 'read', side_effect=[bytes([c]) for c in b'reveal\n']), \
                        mock.patch.object(f.os, 'write') as write, mock.patch.object(f.os, 'close'):
                    self.assertEqual(f.reveal_arcane_initial_password(self.settings), 'refuse_secret_display')
                    self.assertFalse(any(password in call.args[1] for call in write.call_args_list))
            finally:
                if kind == 'symlink':
                    path.unlink()
                    alias.rename(path)
                elif kind == 'hardlink':
                    alias.unlink()
                elif kind == 'missing':
                    alias.rename(path)

    def test_private_tty_handoff_refuses_noninteractive_without_reading_secret(self):
        with mock.patch.object(f.os, 'open', side_effect=OSError), mock.patch.object(
                f.Path, 'read_text', side_effect=AssertionError('must not acquire secret')):
            self.assertEqual(f.reveal_arcane_initial_password(self.settings), 'refuse_secret_display')

    def test_native_password_is_application_state_not_boot_projection(self):
        self.assertNotIn('arcane/initial-admin-password', f.SECRET_PATHS)
        compose = (f.SOURCE / 'platform/arcane/compose.yaml').read_text()
        self.assertNotIn('ARCANE_DEFAULT_ADMIN_PASSWORD', compose)
        self.assertIn('ARCANE_DEFAULT_ADMIN_DISABLED: "false"', compose)
        self.assertIn('ARCANE_ENCRYPTION_KEY_FILE:', compose)
        approval = f.arcane_plan(self.settings, custody=self.custody)['approval']
        runtime = mock.Mock(spec=f.Runtime)
        runtime.probe_arcane_handoff.return_value = {'local_auth_enabled': True, 'oidc_disabled': True}
        report = f.start_arcane(self.settings, approval=approval, runtime=runtime, custody=self.custody)
        self.assertIs(report['admin_authenticated'], False)
        self.assertTrue(report['initial_password_file'].endswith('/platform/arcane/data/initial-admin-password'))
        runtime.probe_arcane.assert_not_called()

    def test_public_handoff_requires_exact_local_auth_without_credentials(self):
        public = {'settings': [{'key': 'oidcEnabled', 'value': 'false'},
                               {'key': 'authLocalEnabled', 'value': 'true'}]}
        for value in ('true', True, 'false', False, 1, None):
            public['settings'][1]['value'] = value
            connection = mock.Mock()
            connection.getresponse.return_value.status = 200
            connection.getresponse.return_value.read.return_value = json.dumps(public).encode()
            with self.subTest(value=value), mock.patch.object(f.ssl, 'create_default_context'), \
                    mock.patch.object(f.http.client, 'HTTPSConnection', return_value=connection), \
                    mock.patch.object(f.socket, 'create_connection'):
                if value is True or value == 'true':
                    self.assertEqual(f.Runtime().probe_arcane_handoff(self.settings),
                                     {'local_auth_enabled': True, 'oidc_disabled': True})
                else:
                    with self.assertRaises(f.FoundationError):
                        f.Runtime().probe_arcane_handoff(self.settings)
            self.assertEqual(connection.request.call_count, 1)
            self.assertEqual(connection.request.call_args.args[:2],
                             ('GET', '/api/agents/0/settings/public'))
            self.assertTrue(connection.close.called)

    def test_start_reads_health_then_independent_login_and_rerun_never_resets(self):
        self.assertTrue(hasattr(f.Runtime, 'probe_arcane'), 'Arcane login verification missing')
        runtime = mock.Mock(spec=f.Runtime)
        # The supported login probe returns only public proof, never credentials.
        runtime.probe_arcane_handoff.return_value = {'local_auth_enabled': True, 'oidc_disabled': True}
        approval = f.arcane_plan(self.settings, custody=self.custody)['approval']
        before = self.snapshot()
        for _ in range(2):
            runtime.reset_mock()
            report = f.start_arcane(self.settings, approval=approval,
                                    runtime=runtime, custody=self.custody)
            self.assertEqual(report['status'], 'operator-first-sign-in-pending')
            self.assertFalse(report['reboot_qualified'])
            self.assertEqual(runtime.mock_calls, [
                mock.call.check_projects(self.settings, projects=('arcane',)),
                mock.call.ensure_network(self.settings),
                mock.call.start_service(self.settings, 'arcane', 'arcane'),
                mock.call.check_projects(self.settings, projects=('arcane',)),
                mock.call.probe_arcane_handoff(self.settings)])
        self.assertEqual(before, self.snapshot())
        self.assertEqual(self.custody.generate_count, 1)

    def test_arcane_guard_checks_canonical_hash_image_and_no_published_ports(self):
        import copy
        import inspect
        self.assertIn('projects', inspect.signature(f.Runtime.check_projects).parameters,
                      'Arcane conflict inspection missing')
        runtime = f.Runtime()
        image = re.search(r'^    image: (\S+)$',
            (f.SOURCE / 'platform/arcane/compose.yaml').read_text(), re.M).group(1)
        good = {'Config': {'Image': image, 'Labels': {
            'com.docker.compose.project': 'wildstone-arcane',
            'com.docker.compose.service': 'arcane',
            'com.docker.compose.config-hash': 'REPLACED-hash'}},
            'Image': 'REPLACED-image-id', 'HostConfig': {'PortBindings': {}},
            'NetworkSettings': {'Ports': {'3552/tcp': None}}}
        for conflict in ('none', 'hash', 'image-ref', 'image-id', 'host-port', 'runtime-port'):
            entry = copy.deepcopy(good)
            if conflict == 'hash': entry['Config']['Labels']['com.docker.compose.config-hash'] = 'REPLACED-other'
            if conflict == 'image-ref': entry['Config']['Image'] = 'REPLACED-other'
            if conflict == 'image-id': entry['Image'] = 'REPLACED-other'
            if conflict == 'host-port': entry['HostConfig']['PortBindings'] = {'3552/tcp': [{'HostPort': '3552'}]}
            if conflict == 'runtime-port': entry['NetworkSettings']['Ports']['3552/tcp'] = [{'HostPort': '3552'}]
            with self.subTest(conflict=conflict), mock.patch.object(runtime, 'compose', side_effect=[
                    b'arcane REPLACED-hash\n', b'REPLACED-container']) as compose, mock.patch.object(
                    runtime, 'run', side_effect=[json.dumps([entry]).encode(),
                    json.dumps([{'Id': 'REPLACED-image-id'}]).encode()]):
                if conflict == 'none':
                    runtime.check_projects(self.settings, projects=('arcane',))
                else:
                    with self.assertRaises(f.FoundationError):
                        runtime.check_projects(self.settings, projects=('arcane',))
                self.assertFalse(any('up' in call.args for call in compose.mock_calls))

    def test_arcane_start_uses_only_canonical_service_and_readback_health(self):
        runtime = f.Runtime()
        state = {'State': {'Running': True, 'Health': {'Status': 'healthy'}}}
        with mock.patch.object(runtime, 'run', side_effect=[b'', b'REPLACED-container',
                json.dumps([state]).encode()]) as run:
            runtime.start_service(self.settings, 'arcane', 'arcane')
        command = run.call_args_list[0].args[0]
        self.assertEqual(command[-10:], ('up', '-d', '--no-recreate', '--wait',
            '--wait-timeout', '180', '--no-deps', '--pull', 'never', 'arcane'))
        self.assertEqual(run.call_args_list[-1].args[0], ('docker', 'inspect', 'REPLACED-container'))

    def test_supported_login_uses_private_projection_trusted_origin_and_admin_me(self):
        password = 'REPLACED-private-diagnostic-password'
        public = {'settings': [{'key': 'oidcEnabled', 'value': 'false'}]}
        me = {'data': {'username': 'wildstone-operator', 'isGlobalAdmin': True,
                       'permissionsByEnv': {'global': ['*']}}}
        for session in ('cookie', 'token'):
            login = {'success': True, 'data': {'success': True, 'status': 'authenticated'}}
            if session == 'token': login['data']['token'] = 'REPLACED-runtime-session'
            response_headers = [('Set-Cookie', '__Host-token=REPLACED-runtime-session; Secure; HttpOnly; Path=/')] if session == 'cookie' else []
            connections = []
            def connection(host, port, **kwargs):
                self.assertEqual((host, port), ('arcane.wildstone.home.arpa', 443))
                self.assertEqual(kwargs['timeout'], 10)
                item = mock.Mock()
                item.getresponse.return_value.status = 200
                item.getresponse.return_value.read.return_value = json.dumps((public, login, me)[len(connections)]).encode()
                item.getresponse.return_value.getheaders.return_value = response_headers if len(connections) == 1 else []
                connections.append(item)
                return item
            with mock.patch.object(f.ssl, 'create_default_context') as tls, mock.patch.object(
                    f.http.client, 'HTTPSConnection', side_effect=connection), mock.patch.object(
                    f.socket, 'create_connection') as connect:
                result = f.Runtime().probe_arcane(self.settings, password='REPLACED-private-diagnostic-password')
            self.assertEqual(result, {'admin_verified': True})
            tls.assert_called_once_with(cafile=str(f._layout(self.settings).repo / 'platform/caddy/wildstone-local-root.crt'))
            self.assertEqual(connect.call_count, 3)
            for call in connect.call_args_list:
                self.assertEqual(call.args[0], (self.settings.ingress, 443))
            for call in tls.return_value.wrap_socket.call_args_list:
                self.assertEqual(call.kwargs['server_hostname'], 'arcane.wildstone.home.arpa')
            self.assertEqual(connections[0].request.call_args.args[:2], ('GET', '/api/agents/0/settings/public'))
            call = connections[1].request.call_args
            self.assertEqual(call.args[:2], ('POST', '/api/auth/login'))
            self.assertEqual(json.loads(call.kwargs['body']), {'username': 'wildstone-operator', 'password': password})
            call = connections[2].request.call_args
            self.assertEqual(call.args[:2], ('GET', '/api/auth/me'))
            key = 'Cookie' if session == 'cookie' else 'Authorization'
            self.assertIn('REPLACED-runtime-session', call.kwargs['headers'][key])
            self.assertNotIn(password, repr(result))
            self.assertTrue(all(item.close.called for item in connections))

    def test_absent_container_still_requires_local_pinned_image_before_start(self):
        runtime = f.Runtime()
        with mock.patch.object(runtime, 'compose', side_effect=[b'arcane REPLACED-hash\n', b'']), mock.patch.object(
                runtime, 'run', side_effect=f.FoundationError('REPLACED-image-unavailable')) as run:
            with self.assertRaises(f.FoundationError):
                runtime.check_projects(self.settings, projects=('arcane',))
        self.assertEqual(run.call_count, 1)

    def test_failure_stages_preserve_files_and_redact_uncertain_writes(self):
        approval = f.arcane_plan(self.settings, custody=self.custody)['approval']
        before = self.snapshot()
        for stage in ('check_projects', 'ensure_network', 'start_service', 'probe_arcane_handoff'):
            runtime = mock.Mock(spec=f.Runtime)
            getattr(runtime, stage).side_effect = f.FoundationError('REPLACED-sensitive-diagnostic')
            with self.subTest(stage=stage), self.assertRaises(f.FoundationError) as caught:
                f.start_arcane(self.settings, approval=approval, runtime=runtime, custody=self.custody)
            self.assertIn('existing state preserved', str(caught.exception))
            self.assertNotIn('REPLACED-sensitive-diagnostic', str(caught.exception))
            if stage == 'check_projects':
                runtime.ensure_network.assert_not_called()
                runtime.start_service.assert_not_called()
            if stage in ('check_projects', 'ensure_network', 'start_service'):
                runtime.probe_arcane_handoff.assert_not_called()
            self.assertEqual(before, self.snapshot())
        # A changed existing project is refused without any runtime call or repair.
        project = f._layout(self.settings).repo / 'projects/arcane/compose.yaml'
        project.write_bytes(project.read_bytes() + b'\n# REPLACED-operator-edit\n')
        runtime = mock.Mock(spec=f.Runtime)
        with self.assertRaises(f.FoundationError):
            f.start_arcane(self.settings, approval=approval, runtime=runtime, custody=self.custody)
        self.assertEqual(runtime.mock_calls, [])
        self.assertTrue(project.read_bytes().endswith(b'# REPLACED-operator-edit\n'))

    def test_oidc_numeric_false_is_not_an_independent_auth_proof(self):
        response = mock.Mock(status=200)
        response.read.return_value = json.dumps({'settings': [{'key': 'oidcEnabled', 'value': 0}]}).encode()
        connection = mock.Mock()
        connection.getresponse.return_value = response
        with mock.patch.object(f.ssl, 'create_default_context'), mock.patch.object(
                f.http.client, 'HTTPSConnection', return_value=connection), mock.patch.object(
                f.socket, 'create_connection'), self.assertRaises(f.FoundationError):
            f.Runtime().probe_arcane(self.settings, password='REPLACED-private-diagnostic-password')
        self.assertEqual(connection.request.call_count, 1, 'credential sent without exact OIDC-off proof')

    def test_login_failures_are_bounded_redacted_and_never_reset(self):
        public = {'settings': [{'key': 'oidcEnabled', 'value': 'false'}]}
        login = {'success': True, 'data': {'success': True, 'status': 'authenticated',
                                         'token': 'REPLACED-runtime-session'}}
        me = {'data': {'username': 'wildstone-operator', 'isGlobalAdmin': True,
                       'permissionsByEnv': {'global': ['*']}}}
        scenarios = [
            [(200, {'settings': [{'key': 'oidcEnabled', 'value': True}]})],
            [(200, public), (401, {'detail': 'REPLACED-private-diagnostic'})],
            [(200, public), (302, {})],
            [(200, public), (200, {'success': True, 'data': {'status': 'mfa_required'}})],
            [(200, public), (200, {'success': True, 'data': {'success': True, 'status': 'authenticated'}})],
            [(200, public), (200, login), (403, {})],
            [(200, public), (200, login), (200, {'data': {'username': 'wildstone-operator', 'isGlobalAdmin': False, 'permissionsByEnv': {'global': []}}})],
            [(200, public), (200, login), (200, {'data': {'username': 'fixture-owner', 'isGlobalAdmin': True, 'permissionsByEnv': {'global': ['*']}}})],
            [(200, public), (200, b'{"data":{},"data":{}}')],
            [(200, public), (200, b' ' * 65537)],
        ]
        before = self.snapshot()
        for scenario in scenarios:
            connections = []
            def connection(*args, **kwargs):
                status, body = scenario[len(connections)]
                item = mock.Mock()
                response = item.getresponse.return_value
                response.status = status
                response.read.return_value = body if isinstance(body, bytes) else json.dumps(body).encode()
                response.getheaders.return_value = []
                connections.append(item)
                return item
            with self.subTest(scenario=scenarios.index(scenario)), mock.patch.object(
                    f.ssl, 'create_default_context'), mock.patch.object(f.http.client,
                    'HTTPSConnection', side_effect=connection), mock.patch.object(
                    f.socket, 'create_connection'), self.assertRaises(f.FoundationError) as caught:
                f.Runtime().probe_arcane(self.settings, password='REPLACED-private-diagnostic-password')
            self.assertNotIn('REPLACED-private-diagnostic', str(caught.exception))
            self.assertEqual(len(connections), len(scenario))
            for item in connections:
                self.assertEqual(item.request.call_count, 1)
                self.assertNotIn('password', item.request.call_args.args[1])
                self.assertTrue(item.close.called)
            self.assertEqual(before, self.snapshot())
        with mock.patch.object(f.ssl, 'create_default_context', side_effect=OSError('REPLACED-private-diagnostic')), mock.patch.object(
                f.http.client, 'HTTPSConnection') as connection, self.assertRaises(f.FoundationError):
            f.Runtime().probe_arcane(self.settings, password='REPLACED-private-diagnostic-password')
        connection.assert_not_called()

    def test_unhealthy_or_missing_container_readback_never_succeeds(self):
        for observed in ([], [{'State': {'Running': False, 'Health': {'Status': 'healthy'}}}],
                         [{'State': {'Running': True, 'Health': {'Status': 'unhealthy'}}}]):
            runtime = f.Runtime()
            with mock.patch.object(runtime, 'run', side_effect=[b'', b'REPLACED-container',
                    json.dumps(observed).encode()]), self.assertRaises(f.FoundationError):
                runtime.start_service(self.settings, 'arcane', 'arcane')

    def test_arcane_plan_discloses_canonical_image_and_zero_host_ports_without_runtime(self):
        runtime = mock.Mock()
        with mock.patch.object(f, 'Runtime', return_value=runtime):
            report = f.arcane_plan(self.settings, custody=self.custody)
        self.assertEqual(runtime.mock_calls, [])
        self.assertEqual(report.get('published_ports'), [], 'Arcane host-port boundary absent from plan')
        self.assertTrue(report.get('requires_existing_image'), 'hidden image acquisition must be excluded')
        self.assertIn('@sha256:', report['image'])
        self.assertEqual(report['project_path'], str(f._layout(self.settings).repo / 'projects/arcane'))

    def test_malformed_session_cookie_is_a_redacted_preserving_failure(self):
        documents = [
            {'settings': [{'key': 'oidcEnabled', 'value': 'false'}]},
            {'success': True, 'data': {'success': True, 'status': 'authenticated'}}]
        connections = []
        def connection(*args, **kwargs):
            item = mock.Mock()
            item.getresponse.return_value.status = 200
            item.getresponse.return_value.read.return_value = json.dumps(documents[len(connections)]).encode()
            item.getresponse.return_value.getheaders.return_value = [('Set-Cookie', 'a@b=REPLACED-private-cookie')]
            connections.append(item)
            return item
        with mock.patch.object(f.ssl, 'create_default_context'), mock.patch.object(
                f.http.client, 'HTTPSConnection', side_effect=connection), mock.patch.object(
                f.socket, 'create_connection'), self.assertRaises(f.FoundationError) as caught:
            f.Runtime().probe_arcane(self.settings, password='REPLACED-private-diagnostic-password')
        self.assertNotIn('REPLACED-private-cookie', str(caught.exception))
        self.assertEqual(len(connections), 2)

    def snapshot(self):
        return {str(p): (p.read_bytes(), p.stat().st_mtime_ns, p.stat().st_mode)
                for p in self.settings.root.rglob('*') if p.is_file()}

    def test_missing_and_stale_approval_have_zero_runtime_effects(self):
        self.assertTrue(hasattr(f, 'arcane_plan'), 'prepared-state Arcane approval missing')
        approval = f.arcane_plan(self.settings, custody=self.custody)['approval']
        runtime = mock.Mock()
        before = self.snapshot()
        for value in (None, 'REPLACED-wrong', f.plan(self.settings)['approval']):
            with self.assertRaises(f.FoundationError):
                f.start_arcane(self.settings, approval=value, runtime=runtime, custody=self.custody)
        self.assertEqual(runtime.mock_calls, [])
        self.assertEqual(before, self.snapshot())
        # Even identical projected bytes in another generation require fresh approval.
        import shutil
        layout = f._layout(self.settings)
        current = layout.runtime / 'current'
        target = 'generations/' + 'a' * 24
        shutil.copytree(current.resolve(), layout.runtime / target)
        current.unlink()
        current.symlink_to(target)
        with self.assertRaises(f.FoundationError):
            f.start_arcane(self.settings, approval=approval, runtime=runtime, custody=self.custody)
        self.assertEqual(runtime.mock_calls, [])
