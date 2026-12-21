"""Fake-only safety tests: never contact Docker or provision a runtime."""
import importlib
import unittest
from unittest.mock import patch


class GuardTests(unittest.TestCase):
    def test_missing_opt_in_refuses_before_runtime_or_files(self):
        try:
            harness = importlib.import_module('catalog.tests.real_web_install_qualification')
        except ModuleNotFoundError:
            self.fail('hosted browser qualification guard is not implemented')
        with patch('subprocess.Popen', side_effect=AssertionError('runtime forbidden')):
            with self.assertRaisesRegex(harness.QualificationError, 'opt-in'):
                harness.require_hosted_runner(False, {})

    def test_only_hosted_ubuntu24_root_with_mount_capability_is_admitted(self):
        from catalog.tests import real_web_install_qualification as h
        env = dict(GITHUB_ACTIONS='true', RUNNER_ENVIRONMENT='github-hosted',
                   RUNNER_OS='Linux', ImageOS='ubuntu24', RUNNER_TEMP='/owned/scratch')
        for key in env:
            with self.subTest(key=key), self.assertRaises(h.QualificationError):
                h.require_hosted_runner(True, {k: v for k, v in env.items() if k != key},
                                        uid=0, capabilities=1 << 21)
        for uid, caps in ((1000, 1 << 21), (0, 0)):
            with self.assertRaises(h.QualificationError):
                h.require_hosted_runner(True, env, uid=uid, capabilities=caps)
        for key in ('DOCKER_HOST', 'DOCKER_CONTEXT', 'DOCKER_CONFIG', 'DOCKER_TLS_VERIFY', 'DOCKER_CERT_PATH'):
            with self.subTest(key=key), self.assertRaises(h.QualificationError):
                h.require_hosted_runner(True, dict(env, **{key: ''}), uid=0, capabilities=1 << 21)
        h.require_hosted_runner(True, env, uid=0, capabilities=1 << 21)


class EvidenceTests(unittest.TestCase):
    def test_runtime_rejects_each_wrong_mount_image_and_health(self):
        from catalog.tests import real_web_install_qualification as h
        import copy
        rules = [{'id': 'state', 'target': '/config', 'read_only': False},
                 {'id': 'archive', 'target': '/archive', 'read_only': True}]
        bindings = [{'id': 'state', 'path': '/owned/state'}, {'id': 'archive', 'path': '/owned/archive'}]
        app = {'Id': 'a' * 64, 'Config': {'Image': 'pinned', 'Labels': {
            'com.docker.compose.project': 'audiobookshelf',
            'com.docker.compose.service': 'audiobookshelf',
            'com.docker.compose.project.config_files': '/owned/compose.yaml'}},
            'State': {'Status': 'running', 'Health': {'Status': 'healthy'}, 'StartedAt': 'start'},
            'HostConfig': {'PortBindings': {}, 'NetworkMode': 'wildstone-routing'},
            'NetworkSettings': {'Ports': {'80/tcp': None}},
            'Mounts': [{'Type': 'bind', 'Source': b['path'], 'Destination': r['target'], 'RW': not r['read_only']}
                       for b, r in zip(bindings, rules)]}
        self.assertEqual(('a' * 64, 'start'), h.verify_runtime(app, 'pinned', rules, bindings, '/owned/compose.yaml'))
        for change in ('image', 'health', 'source', 'rw', 'extra', 'owner', 'ports', 'bindings', 'host-network'):
            bad = copy.deepcopy(app)
            if change == 'image': bad['Config']['Image'] = 'other'
            if change == 'health': bad['State']['Health']['Status'] = 'unhealthy'
            if change == 'source': bad['Mounts'][0]['Source'] = '/foreign'
            if change == 'rw': bad['Mounts'][1]['RW'] = True
            if change == 'extra': bad['Mounts'].append(copy.deepcopy(bad['Mounts'][0]))
            if change == 'owner': bad['Config']['Labels']['com.docker.compose.project.config_files'] = '/foreign'
            if change == 'ports': bad['NetworkSettings']['Ports']['80/tcp'] = [{'HostIp': '0.0.0.0', 'HostPort': '80'}]
            if change == 'bindings': bad['HostConfig']['PortBindings'] = {'80/tcp': [{'HostPort': '80'}]}
            if change == 'host-network': bad['HostConfig']['NetworkMode'] = 'host'
            with self.subTest(change=change), self.assertRaises(h.QualificationError):
                h.verify_runtime(bad, 'pinned', rules, bindings, '/owned/compose.yaml')

    def test_chromium_must_match_pinned_playwright_browser(self):
        from catalog.tests import real_web_install_qualification as h
        self.assertEqual('161.0.8219.4', h.verify_browser_version('161.0.8219.4'))
        with self.assertRaises(h.QualificationError): h.verify_browser_version('unreviewed')

    def test_first_run_requires_exact_false_not_welcome_or_falsy(self):
        from catalog.tests import real_web_install_qualification as h
        for value in (True, 0, None, 'false'):
            with self.subTest(value=value), self.assertRaises(h.QualificationError):
                h.verify_first_run({'app': 'audiobookshelf', 'serverVersion': '2.38.0', 'isInit': value})
        self.assertEqual({'server_version': '2.38.0', 'is_init': False},
                         h.verify_first_run({'app': 'audiobookshelf', 'serverVersion': '2.38.0', 'isInit': False}))

    def test_cleanup_preserves_foreign_container_and_replaced_mount(self):
        from catalog.tests import real_web_install_qualification as h
        commands = []
        foreign = {'Id': 'f' * 64, 'Config': {'Labels': {'com.docker.compose.project.config_files': '/foreign'}}}
        def docker(*args):
            commands.append(args)
            if args[0] == 'ps': return 'f' * 64
            if args[0] == 'inspect':
                import json
                return json.dumps([foreign])
            self.fail('foreign resource mutation')
        with self.assertRaises(h.QualificationError):
            h.cleanup_containers(docker, '/owned/compose.yaml')
        self.assertFalse(any(args[0] == 'rm' for args in commands))
        with self.assertRaises(h.QualificationError):
            h.verify_mount({'target': '/owned', 'source': 'tmpfs', 'fstype': 'tmpfs', 'id': 3},
                           {'target': '/owned', 'source': 'tmpfs', 'fstype': 'tmpfs', 'id': 4})


class SSHNativePolicyTests(unittest.TestCase):
    def account(self, **changes):
        import types
        return types.SimpleNamespace(**dict(dict(pw_name='fixture', pw_uid=1000, pw_gid=1000), **changes))

    def test_root_selected_account_refuses_before_fixture_or_password_reads(self):
        from catalog.tests import real_web_install_qualification as h
        import argparse
        import types
        from pathlib import Path
        original = Path.read_text
        def read(path, *args, **kwargs):
            if str(path) == '/etc/os-release': return 'ID=ubuntu\nVERSION_ID="24.04"\n'
            return original(path, *args, **kwargs)
        with patch.object(h, 'require_hosted_runner'), patch.object(h, 'ssh_preflight'), \
             patch.object(Path, 'read_text', read), \
             patch.object(Path, 'open', side_effect=AssertionError('password reads forbidden')) as opened, \
             patch.object(h.pwd, 'getpwnam', return_value=self.account(pw_uid=0)), \
             patch.object(h.os, 'uname', return_value=types.SimpleNamespace(machine='x86_64')), \
             patch.object(h.tempfile, 'mkdtemp', side_effect=AssertionError('scratch forbidden')) as scratch, \
             patch.object(h, 'load_transport', side_effect=AssertionError('runtime transport forbidden')) as transport:
            with self.assertRaisesRegex(h.QualificationError, '^unprivileged browser account required$'):
                h.execute(argparse.Namespace(allow_hosted_runtime=True, browser_user='fixture'))
        scratch.assert_not_called(); transport.assert_not_called(); opened.assert_not_called()

    def test_owned_authentication_probe_uses_only_fixture_forward_then_closes_client(self):
        from catalog.tests import real_web_install_qualification as h
        from pathlib import Path
        import types
        fixture = h.SSHFixture(Path('/owned'), self.account(), None, None, '127.0.0.1')
        fixture.fault_port = 23456
        process = types.SimpleNamespace(pid=123)
        with patch.object(h.subprocess, 'Popen', return_value=process) as launch, \
             patch.object(h, 'wait_ssh_listener') as wait, patch.object(fixture, 'stop_client') as stop:
            fixture.check_authentication()
        argv = launch.call_args.args[0]
        self.assertEqual('/usr/bin/setpriv', argv[0]); self.assertIn('--reuid=1000', argv)
        self.assertIn('127.0.0.1:18765:127.0.0.1:23456', argv)
        self.assertIn(str(fixture.config), argv)
        wait.assert_called_once_with(process, 18765); stop.assert_called_once()
        with patch.object(h.subprocess, 'Popen', return_value=process), \
             patch.object(h, 'wait_ssh_listener', side_effect=h.QualificationError('private diagnostic')), \
             patch.object(fixture, 'stop_client'), self.assertRaisesRegex(h.QualificationError,
                 '^SSH prerequisite gap: owned fixture authentication unverified$'):
            fixture.client = None; fixture.check_authentication()

    def test_native_authentication_denial_precedes_app_without_custom_password_reads(self):
        from catalog.tests import real_web_install_qualification as h
        from pathlib import Path
        import argparse
        import contextlib
        import io
        import json
        import os
        import tempfile
        import types
        commands, events = [], []
        original = Path.read_text
        def read(path, *args, **kwargs):
            if str(path) == '/etc/os-release': return 'ID=ubuntu\nVERSION_ID="24.04"\n'
            return original(path, *args, **kwargs)
        def run(argv, **kwargs):
            commands.append(argv)
            return types.SimpleNamespace(stdout='2.40.3' if argv[0] == '/fixture/compose' else '6.0.3 1.66.1', stderr='', returncode=0)
        def refuse(): raise h.QualificationError('SSH prerequisite gap: owned fixture authentication unverified')
        fixture = types.SimpleNamespace(start=lambda: events.append('start'), check_authentication=refuse,
                                        close=lambda: events.append('close'))
        original_open = Path.open
        def open_(path, *args, **kwargs):
            if str(path) in ('/etc/shadow', '/etc/gshadow'):
                raise AssertionError('custom password reads forbidden')
            return original_open(path, *args, **kwargs)
        with tempfile.TemporaryDirectory() as temp, \
             patch.object(h, 'require_hosted_runner'), patch.object(h, 'ssh_preflight'), \
             patch.object(Path, 'open', open_), \
             patch.object(Path, 'read_text', read), patch.object(h.pwd, 'getpwnam', return_value=self.account()), \
             patch.object(h.os, 'uname', return_value=types.SimpleNamespace(machine='x86_64')), \
             patch.object(h.os, 'chown'), patch.object(h.os, 'access', return_value=True), \
             patch.object(h, 'SSHFixture', return_value=fixture), patch.dict(os.environ, {'RUNNER_TEMP': temp}), \
             patch.object(h, 'load_transport', return_value=types.SimpleNamespace(run_capture=run)), \
             contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(1, h.execute(argparse.Namespace(allow_hosted_runtime=True, browser_user='fixture',
                python='/fixture/python', compose='/fixture/compose', browser_cache='/fixture/cache')))
            self.assertFalse(list(Path(temp).iterdir()))
        report = json.loads(output.getvalue())
        self.assertEqual('failed', report['result'])
        self.assertEqual('SSH prerequisite gap: owned fixture authentication unverified', report['failure_category'])
        self.assertEqual('passed', report['cleanup']['result'])
        self.assertEqual(['start', 'close'], events)
        self.assertEqual(2, len(commands))
        self.assertTrue(all(argv[0] in ('/fixture/compose', '/fixture/python') for argv in commands))


class SSHHandoffTests(unittest.TestCase):
    def access(self):
        return dict(status='available', host_endpoint=dict(address='172.30.0.5', port=80, network='wildstone-routing'),
                    native_status='verified', ssh_forward_status='unverified', operator_handoff_usable=False,
                    local_url='http://127.0.0.1:18765',
                    tunnel_command='ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:18765:172.30.0.5:80 SSH_USER@SSH_HOST')

    def test_consumes_exact_fresh_command_only_substituting_fixture_login(self):
        from catalog.tests import real_web_install_qualification as h
        from pathlib import Path
        access = self.access()
        argv = h.handoff_ssh_argv(access, '172.30.0.5', Path('/owned/private/config'))
        self.assertEqual(['/usr/bin/ssh', '-F', '/owned/private/config', '-N', '-o',
                          'ExitOnForwardFailure=yes', '-L', '127.0.0.1:18765:172.30.0.5:80',
                          'fixture-host'], argv)
        import copy
        for field, value in [('tunnel_command', access['tunnel_command'] + ' -o StrictHostKeyChecking=no'),
                             ('local_url', 'http://0.0.0.0:18765'), ('status', 'unavailable'),
                             ('operator_handoff_usable', True), ('host_endpoint', dict(address='172.30.0.6', port=80, network='wildstone-routing'))]:
            bad = copy.deepcopy(access); bad[field] = value
            with self.subTest(field=field), self.assertRaises(h.QualificationError):
                h.handoff_ssh_argv(bad, '172.30.0.5', Path('/owned/private/config'))


    def test_fixture_preflight_names_missing_executable_without_installing(self):
        from catalog.tests import real_web_install_qualification as h
        from pathlib import Path
        with patch.object(h.os, 'access', side_effect=lambda p, mode: p != '/usr/sbin/sshd'), \
             patch('subprocess.Popen', side_effect=AssertionError('no subprocess')):
            with self.assertRaisesRegex(h.QualificationError, 'prerequisite gap: /usr/sbin/sshd'):
                h.ssh_preflight()

    def test_listener_readiness_waits_without_reaping_and_rejects_early_exit(self):
        from catalog.tests import real_web_install_qualification as h
        import types
        process = types.SimpleNamespace(pid=123)
        with patch.object(h.os, 'waitid', return_value=None) as wait, \
             patch.object(h, 'tcp_listeners', return_value=[('tcp', '0100007F', '77')]), \
             patch.object(h, 'verify_owned_listener') as verify:
            h.wait_ssh_listener(process, 18765)
        verify.assert_called_once_with(123, 18765)
        self.assertTrue(wait.call_args.args[2] & h.os.WNOWAIT)
        with patch.object(h.os, 'waitid', return_value=object()), \
             patch.object(h, 'tcp_listeners') as listeners, self.assertRaises(h.QualificationError):
            h.wait_ssh_listener(process, 18765)
        listeners.assert_not_called()

    def test_fixture_preflight_refuses_missing_privsep_directory(self):
        from catalog.tests import real_web_install_qualification as h
        from pathlib import Path
        with patch.object(h.os, 'access', return_value=True), patch.object(Path, 'is_dir', return_value=False), \
             patch('subprocess.Popen', side_effect=AssertionError('no host action')):
            with self.assertRaisesRegex(h.QualificationError, '/run/sshd required; not created'):
                h.ssh_preflight()

    def test_fixture_generates_trusted_keys_closed_config_and_owned_processes(self):
        from catalog.tests import real_web_install_qualification as h
        import tempfile
        import types
        from pathlib import Path
        commands, processes = [], []
        class Process:
            pid = 43210
            def poll(self): return 0
        def run(argv, category, **kwargs):
            commands.append((argv, category))
            if category == 'ssh-keygen':
                key = Path(argv[argv.index('-f') + 1]); key.write_text('generated fixture only')
                key.with_suffix('.pub').write_text('ssh-ed25519 REPLACED-generated-public-key fixture\n')
            return types.SimpleNamespace(returncode=0, stdout='', stderr='')
        def popen(argv, **kwargs):
            processes.append((argv, kwargs)); return Process()
        account = types.SimpleNamespace(pw_uid=1000, pw_gid=1000, pw_name='fixture')
        fake_socket = types.SimpleNamespace(bind=lambda address: None, getsockname=lambda: ('127.0.0.1', 23456),
                                            close=lambda: None)
        with tempfile.TemporaryDirectory() as temp, patch.object(h.os, 'chown'), \
             patch.object(h.socket, 'socket', return_value=fake_socket), \
             patch.object(h.subprocess, 'Popen', side_effect=popen), \
             patch.object(h, 'verify_owned_listener'), patch.object(h, 'wait_ssh_listener'):
            fixture = h.SSHFixture(Path(temp), account, run, types.SimpleNamespace(), '172.30.0.5')
            fixture.start()
            config = fixture.config.read_text()
            self.assertIn('StrictHostKeyChecking yes', config)
            self.assertIn('GlobalKnownHostsFile /dev/null', config)
            self.assertIn('IdentityAgent none', config)
            self.assertIn('ProxyCommand none', config)
            self.assertIn('fixture-key ssh-ed25519 REPLACED-generated-public-key', fixture.known_hosts.read_text())
            listener_config = fixture.daemon_config.read_text()
            self.assertIn('ListenAddress 127.0.0.1', listener_config)
            self.assertIn('UsePAM yes', listener_config)
            self.assertNotIn('UsePAM no', listener_config)
            self.assertIn('AuthenticationMethods publickey', listener_config)
            self.assertIn('PasswordAuthentication no', listener_config)
            self.assertIn('KbdInteractiveAuthentication no', listener_config)
            self.assertIn('PermitRootLogin no', listener_config)
            self.assertIn('AllowTcpForwarding local', listener_config)
            self.assertIn('PermitOpen 172.30.0.5:80 127.0.0.1:', listener_config)
            self.assertEqual(2, sum(category == 'ssh-keygen' for _, category in commands))
            self.assertEqual(['/usr/sbin/sshd', '-D', '-e', '-f', str(fixture.daemon_config)], processes[0][0])
            self.assertTrue(processes[0][1]['start_new_session'])
            self.assertEqual(0o600, fixture.config.stat().st_mode & 0o777)
            self.assertNotIn('StrictHostKeyChecking=no', str(commands))
            fixture.fault_target.close()


class SSHObservationTests(unittest.TestCase):
    def test_listener_must_be_only_loopback_and_owned_socket(self):
        from catalog.tests import real_web_install_qualification as h
        from pathlib import Path
        import types
        with patch.object(h, 'tcp_listeners', return_value=[('tcp', '0100007F', '77')]), \
             patch.object(Path, 'iterdir', return_value=[types.SimpleNamespace(readlink=lambda: Path('socket:[77]'))]):
            h.verify_owned_listener(123, 18765)
        for rows in ([('tcp', '00000000', '77')], [('tcp6', '0'*32, '77')],
                     [('tcp', '0100007F', '78')], []):
            with patch.object(h, 'tcp_listeners', return_value=rows), \
                 patch.object(Path, 'iterdir', return_value=[types.SimpleNamespace(readlink=lambda: Path('socket:[77]'))]), \
                 self.assertRaises(h.QualificationError):
                h.verify_owned_listener(123, 18765)

    def test_proc_tcp_parser_filters_port_and_listening_state(self):
        from catalog.tests import real_web_install_qualification as h
        from pathlib import Path
        text = ('header\n0: 0100007F:494D 00000000:0000 0A 0 0 0 1000 0 77\n'
                '1: 00000000:494D 00000000:0000 01 0 0 0 1000 0 78\n'
                '2: 00000000:0016 00000000:0000 0A 0 0 0 1000 0 79\n')
        with patch.object(Path, 'read_text', side_effect=lambda *a, **kw: text):
            self.assertEqual([('tcp', '0100007F', '77'), ('tcp6', '0100007F', '77')], h.tcp_listeners(18765))

    def test_client_faults_use_unprivileged_command_and_require_bind_diagnostic(self):
        from catalog.tests import real_web_install_qualification as h
        from pathlib import Path
        import types
        commands = []
        def run(argv, category, **kwargs):
            commands.append(argv)
            return types.SimpleNamespace(returncode=255, stderr='bind: Address already in use')
        account = types.SimpleNamespace(pw_uid=1000, pw_gid=1000, pw_name='fixture')
        fixture = h.SSHFixture(Path('/owned'), account, run, types.SimpleNamespace(), '172.30.0.5')
        fake_socket = types.SimpleNamespace(bind=lambda address: None, close=lambda: None)
        with patch.object(h.socket, 'socket', return_value=fake_socket):
            fixture.check_occupied(SSHHandoffTests().access())
        self.assertEqual('/usr/bin/setpriv', commands[0][0])
        self.assertIn('--reuid=1000', commands[0])
        self.assertIn('127.0.0.1:18765:172.30.0.5:80', commands[0])
        fixture.run = lambda *a, **kw: types.SimpleNamespace(returncode=255, stderr='Permission denied')
        with patch.object(h.socket, 'socket', return_value=fake_socket), self.assertRaises(h.QualificationError):
            fixture.check_occupied(SSHHandoffTests().access())


    def test_forward_cleanup_retires_exact_client_and_listener_and_closes_target(self):
        from catalog.tests import real_web_install_qualification as h
        from pathlib import Path
        import types
        events = []
        process = types.SimpleNamespace(pid=123, poll=lambda: 0)
        transport = types.SimpleNamespace(_retire_process_group=lambda proc, pid, deadline: events.append(('retire', pid)))
        fixture = h.SSHFixture(Path('/owned'), types.SimpleNamespace(pw_uid=1000, pw_gid=1000), None, transport, '172.30.0.5')
        fixture.listener = process; fixture.client = types.SimpleNamespace(pid=124, poll=lambda: 0)
        fixture.port = 23456
        fixture.fault_target = types.SimpleNamespace(close=lambda: events.append(('target',)))
        with patch.object(h, 'tcp_listeners', return_value=[]), \
             patch.object(h, 'retire_ssh_descendants', side_effect=lambda pid: events.append(('descendants', pid))):
            fixture.close()
        self.assertEqual([('retire', 124), ('descendants', 123), ('retire', 123), ('target',)], events)
        self.assertIsNone(fixture.client); self.assertIsNone(fixture.listener)

    def test_forward_uses_documented_command_and_unreachable_channel_is_not_success(self):
        from catalog.tests import real_web_install_qualification as h
        from pathlib import Path
        import types
        process = types.SimpleNamespace(pid=123)
        account = types.SimpleNamespace(pw_uid=1000, pw_gid=1000)
        fixture = h.SSHFixture(Path('/owned'), account, None, None, '172.30.0.5')
        access = SSHHandoffTests().access()
        with patch.object(h.subprocess, 'Popen', return_value=process) as popen, \
             patch.object(h, 'wait_ssh_listener') as wait, patch.object(h, 'verify_owned_listener'):
            fixture.forward(access)
        self.assertIn('127.0.0.1:18765:172.30.0.5:80', popen.call_args.args[0])
        wait.assert_called_once_with(process, 18765)
        fixture.fault_port = 23456
        client = types.SimpleNamespace(request=lambda *a: None, getresponse=lambda: (_ for _ in ()).throw(ConnectionResetError()), close=lambda: None)
        with patch.object(fixture, 'stop_client'), patch.object(fixture, 'forward') as forward, \
             patch.object(h.http.client, 'HTTPConnection', return_value=client):
            self.assertEqual('connection-failed-as-expected', fixture.check_unreachable(access))
        self.assertEqual('127.0.0.1:18765:127.0.0.1:23456', forward.call_args.kwargs['fault_forward'])
        client.getresponse = lambda: types.SimpleNamespace(status=200)
        with patch.object(fixture, 'stop_client'), patch.object(fixture, 'forward'), \
             patch.object(h.http.client, 'HTTPConnection', return_value=client), self.assertRaises(h.QualificationError):
            fixture.check_unreachable(access)

    def test_pinned_native_bootstrap_base_path_is_readonly_not_blanket_blocked(self):
        from catalog.tests import real_web_install_qualification as h
        base = 'http://127.0.0.1:18765'
        # Upstream 1430c9f client/nuxt.config.js + pages/login.vue:
        # default router/axios base /audiobookshelf, anonymous GET /status.
        for path in ('/audiobookshelf/', '/audiobookshelf/login', '/audiobookshelf/status',
                     '/audiobookshelf/_nuxt/bootstrap.js', '/audiobookshelf/icon.svg'):
            with self.subTest(path=path):
                self.assertTrue(h.native_request_allowed('GET', base + path, base))
        for method, path in [('POST', '/audiobookshelf/init'), ('POST', '/audiobookshelf/login'),
                             ('POST', '/audiobookshelf/api/authorize'), ('GET', '/audiobookshelf/api/users'),
                             ('GET', '/audiobookshelf/logout')]:
            with self.subTest(method=method, path=path):
                self.assertFalse(h.native_request_allowed(method, base + path, base))

    def test_native_browser_boundary_refuses_writes_api_and_other_origins(self):
        from catalog.tests import real_web_install_qualification as h
        base = 'http://127.0.0.1:18765'
        for method, url in [('POST', base + '/init'), ('GET', base + '/api/users'),
                            ('GET', 'http://other.invalid/'), ('GET', base + '/logout')]:
            self.assertFalse(h.native_request_allowed(method, url, base))
        for path in ('/', '/login', '/init', '/status', '/_nuxt/app.js'):
            self.assertTrue(h.native_request_allowed('GET', base + path, base))


    def test_descendant_failure_still_retires_listener_and_preserves_failed_cleanup(self):
        from catalog.tests import real_web_install_qualification as h
        from pathlib import Path
        import types
        events = []
        fixture = h.SSHFixture(Path('/owned'), types.SimpleNamespace(), None,
            types.SimpleNamespace(_retire_process_group=lambda process, pid, deadline: events.append('listener-retired')), '172.30.0.5')
        fixture.listener = types.SimpleNamespace(pid=123, poll=lambda: 0)
        fixture.port = 23456
        fixture.fault_target = types.SimpleNamespace(close=lambda: events.append('target-closed'))
        with patch.object(h, 'retire_ssh_descendants', side_effect=h.QualificationError('ownership differs')), \
             patch.object(h, 'tcp_listeners', return_value=[]), self.assertRaises(h.QualificationError):
            fixture.close()
        self.assertEqual(['listener-retired', 'target-closed'], events)

    def test_descendant_cleanup_uses_pidfds_and_never_signals_a_foreign_pid(self):
        from catalog.tests import real_web_install_qualification as h
        from pathlib import Path
        events = []
        def read(path, **kwargs):
            name = str(path)
            if name.endswith('/children'): return '124' if '/123/' in name else ''
            if name.endswith('/status'): return 'PPid:\t123\n'
            self.fail('unexpected proc read')
        with patch.object(Path, 'read_text', read), patch.object(h.time, 'sleep'), \
             patch.object(h.os, 'pidfd_open', side_effect=lambda pid: events.append(('open', pid)) or 7), \
             patch.object(h.os, 'close', side_effect=lambda fd: events.append(('close', fd))), \
             patch('signal.pidfd_send_signal', side_effect=lambda fd, sig: events.append(('signal', fd))), \
             patch('select.poll', return_value=__import__('types').SimpleNamespace(register=lambda *a: None, poll=lambda timeout: [(7, 1)])):
            h.retire_ssh_descendants(123, grace=0)
        self.assertEqual([('open', 124), ('signal', 7), ('close', 7)], events)
        with patch.object(Path, 'read_text', lambda path, **kw: '124' if str(path).endswith('/children') else 'PPid:\t999\n'), \
             patch.object(h.os, 'pidfd_open', return_value=7), patch.object(h.os, 'close'), \
             patch('signal.pidfd_send_signal') as signal_, self.assertRaises(h.QualificationError):
            h.retire_ssh_descendants(123, grace=0)
        signal_.assert_not_called()


class SSHQualificationFlowTests(unittest.TestCase):
    def test_only_observed_native_browser_marks_fixture_path_usable(self):
        from catalog.tests import real_web_install_qualification as h
        import types
        events = []
        fixture = types.SimpleNamespace(config=__import__('pathlib').Path('/owned/config'),
            start=lambda: events.append('start'), check_occupied=lambda access: events.append('occupied'),
            check_unreachable=lambda access: events.append('unreachable') or 'connection-failed-as-expected',
            forward=lambda access: events.append('forward'))
        access = SSHHandoffTests().access()
        observed = {'first_run': {'server_version': '2.38.0', 'is_init': False}}
        def browser(step, spec):
            events.append('browser'); self.assertEqual('native', step)
            self.assertEqual(access['local_url'], spec['native_url'])
            return observed
        report = {'operator_handoff_usable': False, 'planned_https_url': 'unverified'}
        h.qualify_private_access(access, '172.30.0.5', fixture, browser, {}, report)
        self.assertEqual(['start', 'occupied', 'unreachable', 'forward', 'browser'], events)
        self.assertTrue(report['private_access']['fixture_handoff_usable'])
        self.assertFalse(report['operator_handoff_usable'])
        self.assertEqual('unverified', report['private_access']['future_operator_connection'])
        self.assertNotIn('172.30.0.5', str(report))
        report = {}
        def failed(*args): raise h.QualificationError('browser failed')
        with self.assertRaises(h.QualificationError):
            h.qualify_private_access(access, '172.30.0.5', fixture, failed, {}, report)
        self.assertNotIn('private_access', report)


    def test_fresh_shared_status_supplies_handoff_and_never_replays_install(self):
        from catalog.tests import real_web_install_qualification as h
        access = SSHHandoffTests().access()
        complete = {'result': 'complete', 'handoff': {'private_access': access}}
        calls = []
        def cli(action): calls.append(action); return complete
        app = {'NetworkSettings': {'Networks': {'wildstone-routing': {'IPAddress': '172.30.0.5'}}}}
        self.assertEqual((access, '172.30.0.5'), h.fresh_private_access(cli, complete, app))
        self.assertEqual(['install-status'], calls)
        with self.assertRaises(h.QualificationError):
            h.fresh_private_access(lambda action: dict(complete, result='recovery_required'), complete, app)


class OwnedRecreationTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch('subprocess.Popen', side_effect=AssertionError('real process forbidden')))
        self.enterContext(patch('socket.socket', side_effect=AssertionError('real socket forbidden')))

    def scenario(self, *, reused_ip=False, drift=None, boundary=3, same_id=False,
                 bad_status=False, duplicate_up=False, native_init=False, wrong_phase=False,
                 snapshot_observer=None):
        from catalog.tests import real_web_install_qualification as h
        from pathlib import Path
        import copy
        import types
        events = []; report = {'private_access': {}}; count = 0
        base = ['/owned/compose-wrapper', '--env-file', '/owned/env', '--project-directory',
                '/owned/project', '--project-name', 'audiobookshelf', '-f', '/owned/project/compose.yaml']
        ledger = [base[1:] + ['up', '-d', '--wait', '--wait-timeout', '180']]
        before = {'identity': ('a'*64, 'before'), 'address': '172.30.0.5',
                  'preserved': {key: key for key in ('git', 'project', 'env', 'receipts', 'sentinel',
                                 'roots', 'archives', 'image', 'binds', 'network')}}
        before['preserved'].update(name='/audiobookshelf-audiobookshelf-1', config={
            'Image': 'pin', 'Labels': {'com.docker.compose.container-number': '1'}})
        state = copy.deepcopy(before)
        def snapshot():
            nonlocal count
            count += 1; events.append('snapshot')
            value = (snapshot_observer(state, ledger) if snapshot_observer else
                     copy.deepcopy(dict(state, ups=ledger)))
            if drift and count == boundary: value['preserved'][drift] = 'changed'
            return value
        def run(argv):
            events.append('recreate'); ledger.append(argv[1:])
            state['identity'] = ('a'*64 if same_id else 'b'*64, 'after')
            state['preserved']['config']['Labels']['com.docker.compose.replace'] = 'audiobookshelf-1'
            state['address'] = '172.30.0.5' if reused_ip else '172.30.0.9'
        def forward(access):
            self.assertEqual(fixture.address, access['host_endpoint']['address'])
            events.append(('new-forward', access['host_endpoint']['address']))
        fixture = types.SimpleNamespace(config=Path('/owned/ssh-config'), address='172.30.0.5',
            stop_client=lambda: events.append('close-old-forward'),
            close=lambda: events.append('close-old-sshd'), forward=forward)
        def new_fixture(address):
            fixture.address = address
            fixture.start = lambda: events.append('start-fresh-sshd')
            return fixture
        def cli(action, approval=None):
            events.append(action)
            access = SSHHandoffTests().access()
            ip = state['address']; access['host_endpoint']['address'] = ip
            access['tunnel_command'] = access['tunnel_command'].replace('172.30.0.5', ip)
            if action == 'install-execute' and duplicate_up: ledger.append(['up'])
            return {'result': 'refused' if bad_status else 'complete', 'schema_version': 2,
                    'install_phase': 'complete' if wrong_phase else 'basic_ready',
                    'installation_mode': 'basic', 'handoff': {'url_status': 'unverified',
                    'manual_setup': 'pending', 'private_access': access}}
        def browser(step, spec):
            events.append('native-browser')
            self.assertEqual('native', step)
            return {'first_run': {'server_version': '2.38.0', 'is_init': native_init}}
        def execute():
            h.qualify_owned_recreation(True, snapshot, run, base, fixture, cli,
                                       {'stage': 'deploy'}, browser, {}, report, new_fixture)
        return execute, events, report, ledger

    def test_recreation_closes_old_forward_and_rediscovery_accepts_changed_or_reused_ip(self):
        for reused_ip in (False, True):
            execute, events, report, ledger = self.scenario(reused_ip=reused_ip)
            execute()
            self.assertEqual(['snapshot', 'close-old-forward', 'snapshot', 'recreate', 'snapshot',
                              'install-status', 'close-old-sshd', 'start-fresh-sshd',
                              ('new-forward', '172.30.0.5' if reused_ip else '172.30.0.9'),
                              'native-browser', 'install-execute', 'snapshot'], events)
            self.assertEqual(['up', '-d', '--force-recreate', '--no-deps', '--no-build', '--pull', 'never',
                              '--wait', '--wait-timeout', '180', 'audiobookshelf'], ledger[1][-11:])
            evidence = report['owned_recreation']
            self.assertTrue(evidence['container_id_changed'])
            self.assertEqual('reused' if reused_ip else 'changed', evidence['endpoint_address'])
            self.assertEqual(2, evidence['compose_up_count'])
            self.assertEqual('verified-in-owned-fixture', report['endpoint_rediscovery_after_recreation'])
            self.assertNotIn('172.30.', str(report))
            self.assertNotIn('a'*64, str(report))

    def observed_docker_scenario(self, root, *, mutate=None, reused_ip=False):
        """Real snapshot code over Docker observations and owned local files only."""
        from catalog.tests import real_web_install_qualification as h
        import copy
        import json
        from pathlib import Path
        project = root / 'repo/projects/audiobookshelf'; project.mkdir(parents=True)
        compose = project / 'compose.yaml'; compose.write_bytes(b'reviewed compose')
        (root / 'install-state').mkdir()
        (root / 'install-state/receipt.json').write_bytes(b'durable receipt')
        rules = json.loads((h.ROOT / 'catalog/bundled/projects/audiobookshelf/project.metadata.json').read_bytes())['installation']['bindings']
        bindings = [{'id': rule['id'], 'path': str(root / rule['id'])} for rule in rules]
        for binding in bindings: Path(binding['path']).mkdir()
        (root / 'config/.wildstone-audiobookshelf.env').write_bytes(b'env')
        sentinel = root / 'metadata/sentinel'; sentinel.write_bytes(b'continuity')
        archives = [{'target': b['path'], 'source': 'owned-fixture', 'fstype': 'tmpfs', 'id': index}
                    for index, (b, r) in enumerate(zip(bindings, rules)) if r['kind'] == 'external']
        initial = {'Id': 'a'*64, 'Name': '/audiobookshelf-audiobookshelf-1', 'Image': 'sha256:' + 'f'*64,
            'Config': {'Image': 'pin', 'Hostname': 'a'*12, 'Env': ['TZ=UTC'], 'User': '1000:1000',
                'Labels': {'com.docker.compose.project.config_files': str(compose),
                    'com.docker.compose.project': 'audiobookshelf', 'com.docker.compose.service': 'audiobookshelf',
                    'com.docker.compose.container-number': '1', 'com.docker.compose.version': '2.40.3',
                    'com.docker.compose.config-hash': 'c'*64, 'org.example.fixture': 'unchanged'}},
            'State': {'Status': 'running', 'Health': {'Status': 'healthy'}, 'StartedAt': 'before'},
            'HostConfig': {'PortBindings': {}, 'NetworkMode': 'wildstone-routing'},
            'NetworkSettings': {'Ports': {}, 'Networks': {'wildstone-routing': {
                'NetworkID': 'network', 'IPAddress': '172.30.0.5'}}},
            'Mounts': [{'Type': 'bind', 'Source': b['path'], 'Destination': r['target'],
                        'Mode': 'ro' if r['read_only'] else 'rw', 'RW': not r['read_only'],
                        'Propagation': 'rprivate'} for b, r in zip(bindings, rules)]}
        observations = []
        def observe(state, ledger):
            app = copy.deepcopy(initial)
            app['Id'], app['State']['StartedAt'] = state['identity']
            app['Config']['Hostname'] = app['Id'][:12]
            app['NetworkSettings']['Networks']['wildstone-routing']['IPAddress'] = state['address']
            recreated = len(ledger) > 1
            if recreated:
                # v2.40.3 convergence.go recreateContainer adds ContainerReplaceLabel.
                app['Config']['Labels']['com.docker.compose.replace'] = 'audiobookshelf-1'
            if mutate: mutate(app, recreated)
            observations.append(copy.deepcopy(app))
            def docker(*args):
                if args == ('ps', '-aq', '--filter', 'label=com.docker.compose.project=audiobookshelf'):
                    return app['Id']
                self.assertEqual(('inspect', app['Id']), args)
                return json.dumps([app])
            return h.snapshot_owned_recreation(docker, lambda *args: 'clean-git-fact',
                lambda p: copy.deepcopy(next(m for m in archives if m['target'] == str(p))),
                rules, bindings, archives, 'pin', str(compose), root, sentinel, lambda: copy.deepcopy(ledger))
        return (*self.scenario(snapshot_observer=observe, reused_ip=reused_ip), observations)

    def test_actual_snapshot_mount_permutations_preserve_pre_action_and_post_action_authority(self):
        from pathlib import Path
        import tempfile
        for boundary in ('pre-action', 'post-action', 'duplicate', 'every-read'):
            with self.subTest(boundary=boundary), tempfile.TemporaryDirectory() as temporary:
                reads = 0
                def mutate(app, recreated):
                    nonlocal reads
                    reads += 1
                    if reads == {'pre-action': 2, 'post-action': 3, 'duplicate': 4}.get(boundary) or boundary == 'every-read':
                        shift = reads % len(app['Mounts'])
                        app['Mounts'] = app['Mounts'][shift:] + app['Mounts'][:shift]
                execute, events, report, ledger, observations = self.observed_docker_scenario(
                    Path(temporary), mutate=mutate)
                execute()
                self.assertEqual(4, len(observations))
                self.assertTrue(all(len(app['Mounts']) == 6 for app in observations))
                self.assertEqual(2, len(ledger))
                self.assertEqual('verified-in-owned-fixture', report['endpoint_rediscovery_after_recreation'])

    def test_actual_snapshot_rejects_mount_inventory_and_every_mount_value_change(self):
        from catalog.tests import real_web_install_qualification as h
        from pathlib import Path
        import copy
        import tempfile
        changes = {
            'duplicate-extra': lambda mounts: mounts.append(copy.deepcopy(mounts[0])),
            'duplicate-replaces-missing': lambda mounts: mounts.__setitem__(1, copy.deepcopy(mounts[0])),
            'missing': lambda mounts: mounts.pop(),
            **{field: (lambda mounts, field=field, value=value: mounts[0].__setitem__(field, value))
               for field, value in {'Type': 'volume', 'Source': '/REPLACED-foreign',
                   'Destination': '/REPLACED-foreign', 'RW': True, 'Mode': 'REPLACED-mode',
                   'Propagation': 'rshared', 'Name': 'REPLACED-name', 'Driver': 'REPLACED-driver',
                   'Unexpected': {'REPLACED-private-key': 'REPLACED-private-value'}}.items()},
            'removed-field': lambda mounts: mounts[0].pop('Propagation'),
            'noncanonical-destination': lambda mounts: mounts[0].__setitem__('Destination', '/config/.'),
            'nonboolean-rw': lambda mounts: mounts[0].__setitem__('RW', 1),
        }
        for boundary in (2, 3, 4):
            for name, change in changes.items():
                with self.subTest(boundary=boundary, change=name), tempfile.TemporaryDirectory() as temporary:
                    reads = 0
                    def mutate(app, recreated):
                        nonlocal reads
                        reads += 1
                        app['Mounts'].reverse()  # Never let ordering hide a real change.
                        if reads == boundary: change(app['Mounts'])
                    execute, events, report, ledger, _ = self.observed_docker_scenario(Path(temporary), mutate=mutate)
                    with self.assertRaises(h.QualificationError): execute()
                    self.assertEqual(boundary != 2, 'recreate' in events)
                    if boundary != 4: self.assertNotIn('install-status', events)
                    self.assertNotIn('owned_recreation', report)

    def test_pinned_compose_label_addition_passes_actual_snapshot_through_fresh_ssh_and_duplicate(self):
        from pathlib import Path
        import tempfile
        for reused_ip in (False, True):
            with self.subTest(reused_ip=reused_ip), tempfile.TemporaryDirectory() as temporary:
                execute, events, report, ledger, observations = self.observed_docker_scenario(
                    Path(temporary), reused_ip=reused_ip)
                execute()
                before, after = observations[0], observations[2]
                self.assertNotEqual(before['Id'], after['Id'])
                self.assertNotEqual(before['Config']['Hostname'], after['Config']['Hostname'])
                self.assertNotEqual(before['State']['StartedAt'], after['State']['StartedAt'])
                self.assertEqual(dict(before['Config']['Labels'], **{
                    'com.docker.compose.replace': 'audiobookshelf-1'}), after['Config']['Labels'])
                self.assertEqual(['snapshot', 'close-old-forward', 'snapshot', 'recreate', 'snapshot',
                    'install-status', 'close-old-sshd', 'start-fresh-sshd',
                    ('new-forward', '172.30.0.5' if reused_ip else '172.30.0.9'),
                    'native-browser', 'install-execute', 'snapshot'], events)
                self.assertEqual(2, len(ledger))
                self.assertEqual('complete', report['owned_recreation']['fresh_shared_cli_status'])
                self.assertEqual('verified-in-owned-fixture', report['owned_recreation']['ssh_forward_status'])

    def test_actual_snapshot_refuses_every_other_label_or_config_transition_before_status(self):
        from catalog.tests import real_web_install_qualification as h
        from pathlib import Path
        import tempfile
        replacement = 'com.docker.compose.replace'
        changes = {
            'missing-replacement': lambda app: app['Config']['Labels'].pop(replacement),
            **{'wrong-replacement-' + str(index):
               (lambda app, value=value: app['Config']['Labels'].__setitem__(replacement, value))
               for index, value in enumerate(('', 'foreign-1', '/audiobookshelf-1',
                   'audiobookshelf-audiobookshelf-1', 'a'*64, 'audiobookshelf-2', None))},
            'compose-label-changed': lambda app: app['Config']['Labels'].__setitem__('com.docker.compose.version', 'other'),
            'hash-changed': lambda app: app['Config']['Labels'].__setitem__('com.docker.compose.config-hash', 'other'),
            'compose-label-added': lambda app: app['Config']['Labels'].__setitem__('com.docker.compose.unexpected', 'new'),
            'compose-label-removed': lambda app: app['Config']['Labels'].pop('com.docker.compose.container-number'),
            'user-label-changed': lambda app: app['Config']['Labels'].__setitem__('org.example.fixture', 'changed'),
            'user-label-added': lambda app: app['Config']['Labels'].__setitem__('org.example.unexpected', 'new'),
            'user-label-removed': lambda app: app['Config']['Labels'].pop('org.example.fixture'),
            'env-changed': lambda app: app['Config'].__setitem__('Env', ['TZ=other']),
            'user-changed': lambda app: app['Config'].__setitem__('User', '0:0'),
            'config-added': lambda app: app['Config'].__setitem__('Unexpected', True),
            'config-removed': lambda app: app['Config'].pop('Env'),
            'name-changed': lambda app: app.__setitem__('Name', '/foreign'),
        }
        for name, change in changes.items():
            with self.subTest(change=name), tempfile.TemporaryDirectory() as temporary:
                def mutate(app, recreated):
                    if recreated: change(app)
                execute, events, report, ledger, _ = self.observed_docker_scenario(Path(temporary), mutate=mutate)
                with self.assertRaisesRegex(h.QualificationError, '^owned recreation preservation differs$'):
                    execute()
                self.assertIn('recreate', events)
                self.assertNotIn('install-status', events)
                self.assertNotIn('install-execute', events)
                self.assertNotIn('owned_recreation', report)
                self.assertEqual(2, len(ledger))

    def test_initial_replacement_label_or_noncanonical_name_refuses_before_recreation(self):
        from catalog.tests import real_web_install_qualification as h
        from pathlib import Path
        import tempfile
        changes = {
            'already-replaced': lambda app: app['Config']['Labels'].__setitem__('com.docker.compose.replace', 'audiobookshelf-1'),
            'foreign-replacement': lambda app: app['Config']['Labels'].__setitem__('com.docker.compose.replace', 'foreign-1'),
            'wrong-name': lambda app: app.__setitem__('Name', '/foreign'),
            'wrong-index': lambda app: app['Config']['Labels'].__setitem__('com.docker.compose.container-number', '2'),
        }
        for name, change in changes.items():
            with self.subTest(change=name), tempfile.TemporaryDirectory() as temporary:
                execute, events, report, ledger, _ = self.observed_docker_scenario(
                    Path(temporary), mutate=lambda app, recreated: change(app))
                with self.assertRaisesRegex(h.QualificationError, 'initial container name or replacement label differs'):
                    execute()
                self.assertEqual(['snapshot'], events)
                self.assertEqual(1, len(ledger))
                self.assertNotIn('owned_recreation', report)

    def test_snapshot_difference_diagnostics_use_only_fixed_field_names_at_each_boundary(self):
        from catalog.tests import real_web_install_qualification as h
        from pathlib import Path
        import json
        import tempfile
        boundaries = {2: ('pre-recreation', 'owned recreation frozen authority changed'),
                      3: ('post-recreation', 'owned recreation preservation differs'),
                      4: ('post-duplicate', 'recreated duplicate changed runtime or durable evidence')}
        changes = {
            'preserved.binds': lambda app: app['Mounts'][0].__setitem__('Mode', 'REPLACED-private-mode'),
            'preserved.config': lambda app: app['Config'].__setitem__('REPLACED-private-key', 'REPLACED-private-value'),
            'preserved.host_config': lambda app: app['HostConfig'].__setitem__('REPLACED-private-key', 'REPLACED-private-value'),
            'preserved.image': lambda app: app.__setitem__('Image', 'REPLACED-private-digest'),
            'preserved.network': lambda app: app['NetworkSettings']['Networks']['wildstone-routing'].__setitem__('NetworkID', 'REPLACED-private-id'),
        }
        for boundary, (label, category) in boundaries.items():
            for field, change in changes.items():
                with self.subTest(boundary=boundary, field=field), tempfile.TemporaryDirectory() as temporary:
                    reads = 0
                    def mutate(app, recreated):
                        nonlocal reads
                        reads += 1
                        if reads == boundary: change(app)
                    execute, events, report, ledger, _ = self.observed_docker_scenario(Path(temporary), mutate=mutate)
                    with self.assertRaisesRegex(h.QualificationError, '^' + category + '$'): execute()
                    self.assertEqual({'boundary': label, 'category': category, 'changed_fields': [field]},
                                     report['owned_recreation_failure'])
                    self.assertNotIn('REPLACED', json.dumps(report))
                    self.assertNotIn(temporary, json.dumps(report))

    def test_pre_action_drift_refuses_without_recreation(self):
        from catalog.tests import real_web_install_qualification as h
        for field in ('git', 'project', 'env', 'receipts', 'sentinel', 'roots', 'archives',
                      'config', 'image', 'binds', 'network'):
            execute, events, report, ledger = self.scenario(drift=field, boundary=2)
            with self.subTest(field=field), self.assertRaises(h.QualificationError): execute()
            self.assertNotIn('recreate', events)
            self.assertNotIn('owned_recreation', report)
            self.assertEqual(1, len(ledger))

    def test_post_action_preservation_changed_id_and_native_evidence_fail_closed(self):
        from catalog.tests import real_web_install_qualification as h
        cases = [dict(drift=field) for field in ('git', 'project', 'env', 'receipts', 'sentinel',
                 'roots', 'archives', 'config', 'image', 'binds', 'network')]
        cases += [dict(same_id=True), dict(bad_status=True), dict(duplicate_up=True), dict(native_init=True),
                  dict(native_init=0), dict(native_init=None), dict(wrong_phase=True)]
        for kwargs in cases:
            execute, events, report, ledger = self.scenario(**kwargs)
            with self.subTest(kwargs=kwargs), self.assertRaises(h.QualificationError): execute()
            self.assertNotIn('owned_recreation', report)
            self.assertNotIn('endpoint_rediscovery_after_recreation', report)

    def test_snapshot_freezes_real_fixture_files_roots_git_and_runtime_without_app_db_reads(self):
        from catalog.tests import real_web_install_qualification as h
        from pathlib import Path
        import json
        import tempfile
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = root / 'repo/projects/audiobookshelf'; project.mkdir(parents=True)
            compose = project / 'compose.yaml'; compose.write_bytes(b'reviewed compose')
            state = root / 'install-state'; state.mkdir()
            (state / 'receipt.json').write_bytes(b'durable receipt')
            for name in ('config', 'metadata'):
                (root / name).mkdir()
            env = root / 'config/.wildstone-audiobookshelf.env'; env.write_bytes(b'env')
            sentinel = root / 'metadata/sentinel'; sentinel.write_bytes(b'continuity')
            database = root / 'metadata/not-a-qualified-database'; database.write_bytes(b'app data')
            bindings = [{'id': name, 'path': str(root / name)} for name in ('config', 'metadata')]
            rules = [{'id': name, 'target': '/' + name, 'read_only': False} for name in ('config', 'metadata')]
            app = {'Id': 'a'*64, 'Name': '/audiobookshelf-audiobookshelf-1', 'Image': 'sha256:' + 'f'*64,
                   'Config': {'Image': 'pin', 'Hostname': 'a'*12, 'Env': ['TZ=UTC'], 'Labels': {
                     'com.docker.compose.project.config_files': str(compose),
                     'com.docker.compose.project': 'audiobookshelf', 'com.docker.compose.service': 'audiobookshelf'}},
                   'State': {'Status': 'running', 'Health': {'Status': 'healthy'}, 'StartedAt': 'start'},
                   'HostConfig': {'PortBindings': {}, 'NetworkMode': 'wildstone-routing'},
                   'NetworkSettings': {'Ports': {}, 'Networks': {'wildstone-routing': {'NetworkID': 'network', 'IPAddress': '172.30.0.5'}}},
                   'Mounts': [{'Type': 'bind', 'Source': b['path'], 'Destination': r['target'], 'RW': True}
                              for b, r in zip(bindings, rules)]}
            git_calls = []
            def git(*args): git_calls.append(args); return 'clean-git-fact'
            def docker(*args):
                if args[0] == 'ps': return app['Id']
                self.assertEqual(('inspect', app['Id']), args)
                return json.dumps([app])
            def snapshot():
                return h.snapshot_owned_recreation(docker, git, lambda p: self.fail('unexpected archive'),
                    rules, bindings, [], 'pin', str(compose), root, sentinel, lambda: [['up']])
            original = snapshot()
            self.assertIn(('rev-parse', 'HEAD'), git_calls)
            self.assertIn(('ls-files', '--stage'), git_calls)
            # App-owned contents can change normally; no database is read or copied.
            database.write_bytes(b'normal running app changes')
            self.assertEqual(original, snapshot())
            for path in (compose, env, state / 'receipt.json', sentinel):
                value = path.read_bytes(); path.write_bytes(value + b'changed')
                self.assertNotEqual(original['preserved'], snapshot()['preserved'])
                path.write_bytes(value)
                original = snapshot()
            app['Config']['Hostname'] = 'b'*12
            self.assertEqual(original['preserved'], snapshot()['preserved'])
            app['Image'] = 'sha256:' + 'e'*64
            self.assertNotEqual(original['preserved'], snapshot()['preserved'])
            app['Image'] = 'sha256:' + 'f'*64
            (state / 'unexpected.json').write_bytes(b'extra receipt')
            self.assertNotEqual(original['preserved'], snapshot()['preserved'])
            sentinel.unlink(); sentinel.symlink_to(database)
            with self.assertRaises(h.QualificationError): snapshot()

    def test_separate_opt_in_refuses_before_observation_or_effect(self):
        from catalog.tests import real_web_install_qualification as h
        from unittest.mock import Mock
        forbidden = Mock(side_effect=AssertionError('no effects'))
        for value in (False, None, 1, 'true'):
            with self.subTest(value=value), self.assertRaisesRegex(h.QualificationError, 'separate.*opt-in'):
                h.qualify_owned_recreation(value, forbidden, forbidden, forbidden, forbidden,
                                           forbidden, forbidden, forbidden, forbidden, forbidden, forbidden)
        forbidden.assert_not_called()


class WorkflowContractTests(unittest.TestCase):
    def test_exact_plan_review_rejects_rounding_wrong_stage_and_digest(self):
        from catalog.tests import real_web_install_qualification as h
        import hashlib
        import json
        plan = dict(result='planned', stage='publish', schema_version=2,
                    installation_mode='basic', fact=9876543210123456789)
        plan['digest'] = hashlib.sha256(h.canonical(plan)).hexdigest()
        h.verify_review(json.dumps(plan), plan, 'publish')
        for bad in (dict(plan, fact=9876543210123456000), dict(plan, stage='deploy'), dict(plan, digest='0'*64)):
            with self.assertRaises(h.QualificationError): h.verify_review(json.dumps(bad), plan, 'publish')
        with self.assertRaises(h.QualificationError): h.verify_review(json.dumps(plan), plan, 'deploy')

    def test_status_failure_is_not_retried_or_erased(self):
        from catalog.tests import real_web_install_qualification as h
        base = dict(result='complete', schema_version=2, installation_mode='basic',
                    handoff=dict(url_status='unverified', manual_setup='pending'))
        h.verify_continuity(base, base, base, ('id', 'time'), ('id', 'time'), [1], [1], {'file': b'a'}, {'file': b'a'})
        for fresh, after, ups, files in [(dict(base, result='recovery_required'), ('id', 'time'), [1], {'file': b'a'}),
                                       (base, ('id', 'later'), [1], {'file': b'a'}),
                                       (base, ('id', 'time'), [1, 2], {'file': b'a'}),
                                       (base, ('id', 'time'), [1], {'file': b'b'})]:
            with self.assertRaises(h.QualificationError):
                h.verify_continuity(base, fresh, base, ('id', 'time'), after, [1], ups, {'file': b'a'}, files)

    def test_recreation_is_only_a_late_optional_owned_fixture_stage(self):
        from catalog.tests import real_web_install_qualification as h
        import inspect
        source = inspect.getsource(h.execute)
        self.assertIn("if args.verify_owned_recreation:", source)
        stage = source.split('if args.verify_owned_recreation:', 1)[1].split("report['result'] = 'passed'", 1)[0]
        self.assertIn('qualify_owned_recreation(args.verify_owned_recreation', stage)
        self.assertIn('snapshot_owned_recreation(', stage)
        self.assertIn("'owned-recreation', timeout=210", stage)
        self.assertIn("'DOCKER_HOST=unix:///var/run/docker.sock'", stage)
        self.assertIn("'DOCKER_CONFIG=' + str(root / 'docker-config')", stage)
        self.assertIn("value['identity'] == after", stage)
        self.assertLess(source.index("report['native_after_duplicate']"), source.index('if args.verify_owned_recreation:'))
        self.assertNotIn('unlink(', stage)
        self.assertNotIn('rmtree(', stage)

    def test_recreation_cli_is_separate_default_false_and_cannot_bypass_host_guard(self):
        from catalog.tests import real_web_install_qualification as h
        import contextlib
        import io
        with patch.object(h, 'require_hosted_runner'), patch.object(h, 'execute', return_value=0) as execute:
            self.assertEqual(0, h.main([]))
            self.assertIs(execute.call_args.args[0].verify_owned_recreation, False)
            self.assertEqual(0, h.main(['--verify-owned-recreation', '--allow-hosted-runtime']))
            self.assertIs(execute.call_args.args[0].verify_owned_recreation, True)
        with patch.dict('os.environ', {}, clear=True), patch('subprocess.Popen', side_effect=AssertionError('runtime forbidden')):
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(2, h.main(['--verify-owned-recreation']))
            self.assertIn('opt-in', output.getvalue())
            with contextlib.redirect_stdout(io.StringIO()) as output:
                with self.assertRaises(SystemExit): h.main(['--help'])
            self.assertIn('--verify-owned-recreation', output.getvalue())
            self.assertIn('separate', output.getvalue())

    def test_execute_cannot_bypass_runtime_guard(self):
        from catalog.tests import real_web_install_qualification as h
        import argparse
        with patch.dict('os.environ', {}, clear=True), patch('subprocess.Popen', side_effect=AssertionError('runtime forbidden')):
            with self.assertRaisesRegex(h.QualificationError, 'opt-in'):
                h.execute(argparse.Namespace(allow_hosted_runtime=False))

    def test_browser_wheel_lock_is_printable_without_runtime(self):
        from catalog.tests import real_web_install_qualification as h
        import contextlib
        import io
        with patch('subprocess.Popen', side_effect=AssertionError('runtime forbidden')), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(0, h.main(['--print-browser-requirements']))
        text = out.getvalue()
        self.assertIn('playwright==1.66.1', text)
        self.assertIn('greenlet==3.3.0', text)
        self.assertEqual(5, text.count('--hash=sha256:'))

    def test_entrypoint_help_and_no_opt_in_never_launch_children(self):
        from catalog.tests import real_web_install_qualification as h
        import contextlib
        import io
        with patch('subprocess.Popen', side_effect=AssertionError('runtime forbidden')):
            with contextlib.redirect_stdout(io.StringIO()) as out:
                with self.assertRaises(SystemExit) as exit_: h.main(['--help'])
            self.assertEqual(0, exit_.exception.code)
            self.assertIn('--allow-hosted-runtime', out.getvalue())
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(2, h.main([]))
            self.assertEqual('refused', __import__('json').loads(out.getvalue())['result'])


class ExecutionFaultTests(unittest.TestCase):
    def test_lost_mount_readback_preserves_private_root_and_never_claims_cleanup(self):
        from catalog.tests import real_web_install_qualification as h
        import argparse
        import contextlib
        import io
        import os
        import stat
        import tempfile
        import types
        from pathlib import Path
        original_stat, original_read = Path.stat, Path.read_text
        calls = []
        def stat_(path, *args, **kwargs):
            if str(path) == '/var/run/docker.sock':
                return types.SimpleNamespace(st_dev=42, st_ino=43, st_mode=stat.S_IFSOCK)
            return original_stat(path, *args, **kwargs)
        def read_(path, *args, **kwargs):
            if str(path) == '/etc/os-release': return 'ID=ubuntu\nVERSION_ID="24.04"\n'
            return original_read(path, *args, **kwargs)
        def capture(argv, **kwargs):
            calls.append(argv)
            text, code = '', 0
            if argv[0] == '/reviewed/compose': text = '2.40.3'
            elif '-c' in argv: text = '6.0.3 1.66.1'
            elif argv[0] == '/usr/bin/findmnt': code = 1
            elif argv[0] not in ('/usr/bin/docker', '/usr/bin/mount'):
                self.fail('unexpected fake command')
            return types.SimpleNamespace(stdout=text, stderr='', returncode=code)
        with tempfile.TemporaryDirectory() as temp:
            args = argparse.Namespace(allow_hosted_runtime=True, browser_user='fixture',
                python='/reviewed/python', compose='/reviewed/compose', browser_cache='/reviewed/cache')
            with patch.object(h, 'require_hosted_runner'), patch.object(h, 'ssh_preflight'), \
                 patch.object(h, 'SSHFixture', return_value=types.SimpleNamespace(
                     start=lambda: None, check_authentication=lambda: None, close=lambda: None)), patch.object(Path, 'stat', stat_), \
                 patch.object(Path, 'read_text', read_), patch.object(h.os, 'uname', return_value=types.SimpleNamespace(machine='x86_64')), \
                 patch.object(h.pwd, 'getpwnam', return_value=types.SimpleNamespace(pw_uid=1000, pw_gid=1000)), \
                 patch.object(h.os, 'chown'), patch.object(h.os, 'access', return_value=True), \
                 patch.dict(os.environ, {'RUNNER_TEMP': temp}), \
                 patch.object(h, 'load_transport', return_value=types.SimpleNamespace(run_capture=capture)), \
                 patch('subprocess.Popen', side_effect=AssertionError('real process forbidden')), \
                 contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(1, h.execute(args))
            report = __import__('json').loads(output.getvalue())
            self.assertEqual('failed', report['cleanup']['result'])
            self.assertTrue(list(Path(temp).glob('catalog-web-*')), 'uncertain mounted tree must be preserved')
            self.assertFalse(any(argv[0] == '/usr/bin/umount' for argv in calls))
            self.assertNotIn(temp, output.getvalue())


class BrowserDriverTests(unittest.TestCase):
    def test_browser_child_outer_failure_is_class_only_and_not_opaque(self):
        from catalog.tests import real_web_install_qualification as h
        import contextlib
        import io
        import json
        with patch.object(h, 'browser_step', side_effect=TypeError('REPLACED-private-path-message')), \
             contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(1, h.main(['--browser-step', 'publish', '--spec', '/owned/spec.json']))
        self.assertEqual({'result': 'browser_failed', 'boundary': 'driver', 'failure_type': 'TypeError'},
                         json.loads(output.getvalue()))
        self.assertNotIn('REPLACED', output.getvalue())

    def test_initialization_failures_return_fixed_stage_and_class_without_messages(self):
        from catalog.tests import real_web_install_qualification as h
        import contextlib
        import json
        import os
        import tempfile
        import types
        from pathlib import Path
        secret = 'REPLACED-private-url-path-key-message'
        for fault in ('import', 'launch', 'version', 'context'):
            def fail(*args, **kwargs): raise TypeError(secret)
            def new_context(*, storage_state=None, service_workers=None, viewport=None):
                if fault == 'context': fail()
                self.fail('unexpected later context')
            browser = types.SimpleNamespace(version='161.0.8219.4', new_context=new_context, close=lambda: None)
            def launch(*, headless, chromium_sandbox):
                if fault == 'launch': fail()
                return browser
            @contextlib.contextmanager
            def playwright(): yield types.SimpleNamespace(chromium=types.SimpleNamespace(launch=launch))
            fake = types.ModuleType('playwright.sync_api'); fake.sync_playwright = playwright
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as temp:
                spec = Path(temp) / 'spec.json'; spec.write_text('{"bindings":[]}')
                with patch.dict('sys.modules', {'playwright.sync_api': None if fault == 'import' else fake}), \
                     patch.object(h.os, 'geteuid', return_value=1000), patch.dict(os.environ, {'CATALOG_OWNED_BROWSER': '1'}), \
                     patch.object(h, 'verify_browser_version', side_effect=fail if fault == 'version' else lambda value: value):
                    observed = h.browser_step('publish', spec)
                self.assertEqual({'result': 'browser_failed', 'boundary': fault,
                                  'failure_type': 'ModuleNotFoundError' if fault == 'import' else 'TypeError'}, observed)
                self.assertNotIn(secret, json.dumps(observed))

    def test_native_status_precedes_dom_and_failures_keep_redacted_transport_evidence(self):
        from catalog.tests import real_web_install_qualification as h
        import contextlib
        import json
        import os
        import tempfile
        import types
        from pathlib import Path
        for fault, boundary in [('connect', 'native-http-status'), ('http', 'native-http-status'),
                                ('status', 'native-http-status'), ('navigation', 'native-navigation'),
                                ('form', 'native-form-wait'), ('post-init', 'native-status-after-form'), (None, None)]:
            events, handlers = [], {}
            def fail(): raise TimeoutError('REPLACED-private-url-body-key')
            def wait_for(*, state):
                events.append('form')
                if fault == 'form': fail()
            element = types.SimpleNamespace(wait_for=wait_for, count=lambda: 2); element.first = element
            def goto(url, *, wait_until):
                events.append('goto')
                if fault == 'navigation': fail()
                if fault == 'form':
                    for _ in range(300):
                        handlers['requestfailed'](types.SimpleNamespace(resource_type='script'))
                        handlers['response'](types.SimpleNamespace(status=503))
            page = types.SimpleNamespace(set_default_timeout=lambda value: None,
                on=lambda event, handler: handlers.update({event: handler}), goto=goto,
                locator=lambda selector: element, title=lambda: 'Audiobookshelf')
            def get(url, *, timeout, max_redirects):
                events.append('get')
                self.assertEqual('http://127.0.0.1:18765/status', url)
                self.assertLessEqual(timeout, 30000); self.assertEqual(0, max_redirects)
                if fault == 'connect': fail()
                return types.SimpleNamespace(status=503 if fault == 'http' else 200, json=lambda: {
                    'app': 'audiobookshelf', 'serverVersion': 'REPLACED-private-body' if fault == 'status' else '2.38.0',
                    'isInit': fault == 'post-init' and events.count('get') > 1})
            context = types.SimpleNamespace(new_page=lambda *, background=None: page,
                route=lambda pattern, handler: None, route_web_socket=lambda pattern, handler: None,
                request=types.SimpleNamespace(get=get))
            def new_context(*, storage_state=None, service_workers=None, viewport=None): return context
            browser = types.SimpleNamespace(version='161.0.8219.4', new_context=new_context, close=lambda: None)
            @contextlib.contextmanager
            def playwright(): yield types.SimpleNamespace(chromium=types.SimpleNamespace(launch=lambda *, headless, chromium_sandbox: browser))
            fake = types.ModuleType('playwright.sync_api'); fake.sync_playwright = playwright
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as temp:
                spec = Path(temp) / 'spec.json'; spec.write_text('{"native_url":"http://127.0.0.1:18765"}')
                with patch.dict('sys.modules', {'playwright.sync_api': fake}), patch.object(h.os, 'geteuid', return_value=1000), \
                     patch.dict(os.environ, {'CATALOG_OWNED_BROWSER': '1'}):
                    observed = h.browser_step('native', spec)
                self.assertEqual('get', events[0], 'transport must be probed before any DOM wait')
                self.assertNotIn('REPLACED', json.dumps(observed))
                if boundary:
                    self.assertEqual(boundary, observed['boundary'])
                    if fault in ('connect', 'http', 'status'): self.assertNotIn('goto', events)
                    if fault == 'connect': self.assertNotIn('native_http', observed)
                    if fault in ('http', 'status'):
                        self.assertEqual({'status': 503 if fault == 'http' else 200}, observed['native_http'])
                    if fault == 'post-init': self.assertNotIn('first_run', observed)
                    if fault in ('navigation', 'form'):
                        self.assertEqual({'status': 200, 'first_run': {'server_version': '2.38.0', 'is_init': False}}, observed['native_http'])
                    if fault == 'form':
                        self.assertEqual(255, observed['native_requests']['failed_script'])
                        self.assertEqual(255, observed['native_requests']['http_error'])
                else:
                    self.assertEqual(['get', 'goto', 'form', 'get'], events)
                    self.assertFalse(observed['first_run']['is_init'])

    def test_native_browser_installs_readonly_routes_before_visiting_documented_url(self):
        from catalog.tests import real_web_install_qualification as h
        import contextlib
        import json
        import os
        import tempfile
        import types
        from pathlib import Path
        events = []
        element = types.SimpleNamespace(wait_for=lambda **kw: None, count=lambda: 1)
        element.first = element
        page = types.SimpleNamespace(set_default_timeout=lambda value: None, on=lambda *args: None,
            goto=lambda url, **kw: events.append(('goto', url)), locator=lambda selector: element,
            title=lambda: 'Audiobookshelf')
        response = types.SimpleNamespace(status=200, json=lambda: {'app': 'audiobookshelf', 'serverVersion': '2.38.0', 'isInit': False})
        context_options = []
        context = types.SimpleNamespace(new_page=lambda *, background=None: page,
            route=lambda pattern, handler: events.append(('route', handler)),
            route_web_socket=lambda pattern, handler: events.append(('websocket', handler)),
            request=types.SimpleNamespace(get=lambda url, *, timeout, max_redirects: events.append(('get', url)) or response))
        def new_context(*, storage_state=None, service_workers=None, viewport=None):
            context_options.append(viewport)
            return context
        browser = types.SimpleNamespace(version='161.0.8219.4', new_context=new_context, close=lambda: None)
        @contextlib.contextmanager
        def playwright(): yield types.SimpleNamespace(chromium=types.SimpleNamespace(launch=lambda *, headless, chromium_sandbox: browser))
        fake = types.ModuleType('playwright.sync_api'); fake.sync_playwright = playwright
        with tempfile.TemporaryDirectory() as temp:
            spec = Path(temp) / 'spec.json'; spec.write_text(json.dumps({'native_url': 'http://127.0.0.1:18765'}))
            with patch.dict('sys.modules', {'playwright.sync_api': fake}), patch.object(h.os, 'geteuid', return_value=1000), \
                 patch.dict(os.environ, {'CATALOG_OWNED_BROWSER': '1'}):
                observed = h.browser_step('native', spec)
        self.assertEqual([{'width': 1360, 'height': 980}], context_options)
        self.assertEqual(['route', 'websocket', 'get', 'goto', 'get'], [event[0] for event in events])
        self.assertEqual('http://127.0.0.1:18765', events[3][1])
        self.assertFalse(observed['first_run']['is_init'])
        handler = events[0][1]
        for method, path, expected in [('GET', '/', 'continue'), ('POST', '/init', 'abort'), ('GET', '/api/users', 'abort')]:
            actions = []
            route = types.SimpleNamespace(request=types.SimpleNamespace(method=method, url='http://127.0.0.1:18765' + path),
                continue_=lambda: actions.append('continue'), abort=lambda: actions.append('abort'))
            handler(route)
            self.assertEqual([expected], actions)

    def test_async_catalog_then_two_independent_exact_review_clicks(self):
        from catalog.tests import real_web_install_qualification as h
        import contextlib
        import hashlib
        import json
        import os
        import tempfile
        import types
        from pathlib import Path
        import itertools
        for stage, fault in itertools.product(('publish', 'deploy'), (None, 'navigation', 'plan', 'approval', 'api')):
            events = []
            def fail(): raise RuntimeError('REPLACED-private-diagnostic')
            plan = dict(schema_version=2, installation_mode='basic', result='planned', stage=stage,
                        filesystem_ns=9876543210123456789)
            plan['digest'] = hashlib.sha256(h.canonical(plan)).hexdigest()
            expected = 'published' if stage == 'publish' else 'complete'
            result = {'result': expected}
            class Element:
                def __init__(self, name): self.name = name
                @property
                def first(self): return self
                def wait_for(self, **kwargs): events.append('catalog-ready')
                def count(self): return 6 if 'catalog-ready' in events else 0
                def fill(self, value): events.append('fill')
                def is_disabled(self): return 'confirmed' not in events
                def check(self):
                    if fault == 'approval': fail()
                    events.append('confirmed')
                def inner_text(self): return json.dumps(plan if self.name == '#plan-json' else result)
                def click(self):
                    if fault == 'plan' and self.name.startswith('Review '): fail()
                    if self.name.startswith('Approve '):
                        self_test.assertIn('confirmed', events)
                        self_test.assertIn('reviewed', events)
                    events.append(self.name)
            class Page:
                def set_default_timeout(self, value): pass
                def on(self, *args): pass
                def goto(self, url):
                    if fault == 'navigation': fail()
                    events.append('navigation')
                def locator(self, selector): return Element(selector)
                def get_by_role(self, role, *, name, **kwargs): return Element(name)
                def get_by_label(self, name, **kwargs): return Element(name)
                def wait_for_function(self, *args, **kwargs): events.append('reviewed')
                @contextlib.contextmanager
                def expect_response(self, url, **kwargs):
                    if fault == 'api' and url.endswith('/execute'): fail()
                    value = {'result': 'published'} if url.endswith('/status') else result if url.endswith('/execute') else plan
                    yield types.SimpleNamespace(value=types.SimpleNamespace(json=lambda: value,
                        request=types.SimpleNamespace(post_data_json={'approval': {'stage': stage}} if url.endswith('/execute') else {'request_id': 'stable'})))
            self_test = self
            context_options = []
            context = types.SimpleNamespace(new_page=lambda *, background=None: Page(), storage_state=lambda *, path: None)
            def new_context(*, storage_state=None, service_workers=None, viewport=None):
                context_options.append(viewport)
                return context
            browser = types.SimpleNamespace(version='161.0.8219.4', new_context=new_context, close=lambda: events.append('closed'))
            @contextlib.contextmanager
            def playwright():
                yield types.SimpleNamespace(chromium=types.SimpleNamespace(launch=lambda *, headless, chromium_sandbox: browser))
            fake = types.ModuleType('playwright.sync_api'); fake.sync_playwright = playwright
            with tempfile.TemporaryDirectory() as temp:
                spec = Path(temp) / 'spec.json'; spec.write_text('{"bindings":[]}')
                with patch.dict('sys.modules', {'playwright.sync_api': fake}), patch.object(h.os, 'geteuid', return_value=1000), \
                     patch.dict(os.environ, {'CATALOG_OWNED_BROWSER': '1'}):
                    observed = h.browser_step(stage, spec)
            self.assertEqual([{'width': 1360, 'height': 980}], context_options)
            if fault is not None:
                self.assertEqual({'result': 'browser_failed', 'boundary': fault, 'failure_type': 'RuntimeError'}, observed)
                self.assertNotIn('REPLACED-private-diagnostic', json.dumps(observed))
                self.assertEqual('closed', events[-1])
                continue
            self.assertEqual(expected, observed['result']['result'])
            self.assertIn('Approve ' + ('publication' if stage == 'publish' else 'deployment') + ' only', events)
            self.assertEqual('closed', events[-1])


if __name__ == '__main__':
    unittest.main()
