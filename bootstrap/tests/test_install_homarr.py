"""Fake-only CLI Homarr wiring: sockets/processes blocked; private temp receipts."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock
from bootstrap import foundation as f, install
from bootstrap.tests import test_install as cli_fixture

# Test fixtures are loaded by the same file-based seam as platform modules.
fixture = f._module('wildstone_cli_homarr_fixture',
    f.SOURCE / 'platform/homarr/tests/test_onboarding.py')


class OnboardingCliTests(unittest.TestCase):
    def test_actual_onboarding_and_session_fetch_share_private_jar_and_close(self):
        self.assertTrue(hasattr(install, '_onboard_homarr'), 'CLI session/onboarding seam missing')
        real_module = f._module
        sessions = []
        http = fixture.FakeHTTP()
        def module(name, path):
            mod = real_module(name, path)
            if path.name == 'session.py':
                original = mod.Session
                class FixtureSession(original):
                    def __init__(self, ca_file, ingress, owner):
                        with mock.patch.object(mod, '_trusted_context'):
                            super().__init__(ca_file, ingress, owner)
                        sessions.append(self)
                        self.proof = (ca_file, ingress, owner)
                    def _request(self, url, method='GET', body=None, headers=None):
                        response = http(url.removeprefix(mod.HOME), method=method,
                            value=None if body is None else json.loads(body))
                        return response['status'], response['body'], {}
                    def authenticate(self):
                        # Only the session owns private input; initial claim/group must precede it.
                        assert any('group.createInitialExternalGroup' in p for _, p, _ in http.calls)
                        http.login()
                mod.Session = FixtureSession
            return mod
        with tempfile.TemporaryDirectory() as directory:
            settings = f.Settings(Path(directory), '192.168.50.10', '10.71.0.0/24', os.getuid(), os.getgid(), 'commissioned-oidc')
            receipt = settings.root / 'var/lib/wildstone/homarr-onboarding/receipt.json'
            receipt.parent.parent.mkdir(parents=True)
            with mock.patch.object(f, '_module', side_effect=module), \
                    mock.patch('socket.socket', side_effect=AssertionError('socket forbidden')), \
                    mock.patch('subprocess.Popen', side_effect=AssertionError('process forbidden')):
                self.assertEqual(install._onboard_homarr(settings, 'testowner', fixture.ROUTES), 'complete')
                self.assertEqual(receipt.parent.stat().st_mode & 0o777, 0o700)
                self.assertEqual(receipt.stat().st_mode & 0o777, 0o600)
                self.assertEqual(json.loads(receipt.read_text())['state'], 'complete')
                self.assertTrue(sessions[-1]._closed)
                self.assertTrue(all(len(jar) == 0 for jar in sessions[-1]._jars.values()))
                self.assertEqual(sessions[-1].proof[1:], (settings.ingress, 'testowner'))
                http.calls.clear()
                with self.assertRaises(Exception):
                    install._onboard_homarr(settings, 'testowner', fixture.ROUTES)
                self.assertEqual(http.calls, [])
                self.assertTrue(sessions[-1]._closed)

    def test_actual_session_authenticate_and_onboarding_share_cookie_jar(self):
        transport_fixture = f._module('wildstone_cli_session_fixture',
            f.SOURCE / 'platform/homarr/tests/test_session.py')
        auth_responses = transport_fixture.SessionTests().oidc_responses()[1:-1]
        real_module = f._module
        http = fixture.FakeHTTP()
        sessions, calls, prompts = [], [], []
        def module(name, path):
            mod = real_module(name, path)
            if path.name != 'session.py':
                return mod
            original = mod.Session
            class FixtureSession(original):
                def __init__(self, *args):
                    with mock.patch.object(mod, '_trusted_context'):
                        super().__init__(*args)
                    sessions.append(self)
            def password():
                self.assertTrue(any('group.createInitialExternalGroup' in p for _, p, _ in http.calls))
                prompts.append('private-tty')
                return 'REPLACED-private-tty-password'
            class Connection:
                def __init__(self, host, **kwargs):
                    self.host = host
                def request(self, method, path, body=None, headers=None):
                    self.method, self.path, self.body = method, path, body
                    calls.append((self.host, method, path, headers))
                def getresponse(self):
                    auth_path = (self.host == 'auth.wildstone.home.arpa' or self.path == '/' or
                        self.path.startswith(('/api/auth/csrf', '/api/auth/signin/', '/api/auth/callback/')) or
                        (self.path == '/api/auth/session' and auth_responses))
                    if auth_path:
                        response = auth_responses.pop(0)
                        if not auth_responses:
                            http.login()
                        return response
                    result = http(self.path, method=self.method,
                        value=None if self.body is None else json.loads(self.body))
                    headers = [('Set-Cookie', 'homarr-onboarding-claim=REPLACED-claim; Secure; Path=/')] if self.path == '/api/onboarding/claim' else []
                    return transport_fixture.Response(result['status'],
                        result['body'].replace('testowner', 'fixtureowner'), headers)
                def close(self):
                    pass
            mod.Session, mod._Connection, mod._prompt_password = FixtureSession, Connection, password
            return mod
        with tempfile.TemporaryDirectory() as directory:
            settings = f.Settings(Path(directory), '192.168.50.10', '10.71.0.0/24', os.getuid(), os.getgid(), 'commissioned-oidc')
            (settings.root / 'var/lib/wildstone').mkdir(parents=True)
            with mock.patch.object(f, '_module', side_effect=module), \
                    mock.patch('socket.socket', side_effect=AssertionError('socket forbidden')), \
                    mock.patch('subprocess.Popen', side_effect=AssertionError('process forbidden')):
                self.assertEqual(install._onboard_homarr(settings, 'fixtureowner', fixture.ROUTES), 'complete')
            self.assertEqual(prompts, ['private-tty'])
            self.assertEqual(auth_responses, [])
            self.assertTrue(sessions[0]._closed)
            self.assertTrue(all(len(jar) == 0 for jar in sessions[0]._jars.values()))
            writes = [headers for host, method, path, headers in calls if path == '/api/trpc/board.createBoard']
            self.assertEqual(len(writes), 2)  # Fresh household and administration; never adopt the seed.
            for headers in writes:
                self.assertIn('homarr.session-token=REPLACED-session', headers['Cookie'])
                self.assertIn('homarr-onboarding-claim=REPLACED-claim', headers['Cookie'])
            receipt = settings.root / 'var/lib/wildstone/homarr-onboarding/receipt.json'
            self.assertNotIn('REPLACED', receipt.read_text())

    def test_cli_calls_actual_start_plan_and_start_without_live_runtime(self):
        from bootstrap.tests import test_foundation_homarr
        prepared = test_foundation_homarr.HomarrTests()
        prepared.access_profile = 'commissioned-oidc'
        prepared.setUp()
        try:
            helper = cli_fixture.GuidedSetupTests()
            actual_plan, actual_start, actual_verify = f.homarr_plan, f.start_homarr, f.verify
            actual_open, actual_geteuid = os.open, os.geteuid
            runtime = mock.Mock(spec=f.Runtime)
            runtime.probe_homarr.return_value = {'available_verified': True}
            def plan(settings):
                with mock.patch.object(f, 'verify', actual_verify), mock.patch('os.open', actual_open), \
                        mock.patch('os.geteuid', actual_geteuid):
                    return actual_plan(prepared.settings, custody=prepared.custody)
            def start(settings, *, approval):
                with mock.patch.object(f, 'homarr_plan', actual_plan), \
                        mock.patch.object(f, 'verify', actual_verify), mock.patch('os.open', actual_open), \
                        mock.patch('os.geteuid', actual_geteuid):
                    return actual_start(prepared.settings, approval=approval,
                        runtime=runtime, custody=prepared.custody)
            before = prepared.snapshot()
            for fault in ('none', 'image', 'health', 'readback'):
                runtime.reset_mock()
                runtime.check_projects.side_effect = f.FoundationError('REPLACED-private-image') if fault == 'image' else None
                runtime.start_service.side_effect = f.FoundationError('REPLACED-private-health') if fault == 'health' else None
                runtime.probe_homarr.return_value = {} if fault == 'readback' else {'available_verified': True}
                manifest = f.routes.load_manifest(prepared.layout.repo / 'platform/caddy/routes.json')
                with mock.patch.object(f.routes, 'load_manifest', return_value=manifest):
                    status, output, events = helper.run_setup(helper.settings_answers + helper.owner_answers +
                        ['start-arcane', 'start-homarr', 'no'], homarr_callbacks={
                        'homarr_plan': plan, 'start_homarr': start})
                self.assertEqual(status, 3 if fault == 'none' else 1, output)
                self.assertEqual(prepared.snapshot(), before)
                self.assertNotIn('REPLACED-private-', output)
                self.assertEqual('Homarr availability (not onboarding)' in output, fault == 'none')
                self.assertNotIn('Verified dashboard URL:', output)
        finally:
            prepared.doCleanups()

    def test_private_directory_is_durable_before_http_and_modes_survive_umask(self):
        real_module = f._module
        for mask in (0o022, 0o777):
            with tempfile.TemporaryDirectory() as directory:
                settings = f.Settings(Path(directory), '192.168.50.10', '10.71.0.0/24', os.getuid(), os.getgid(), 'commissioned-oidc')
                parent = settings.root / 'var/lib/wildstone'
                parent.mkdir(parents=True)
                synced = []
                real_sync = os.fsync
                def sync(fd):
                    synced.append(os.fstat(fd).st_ino)
                    return real_sync(fd)
                http = fixture.FakeHTTP()
                def fetch(path, **kwargs):
                    return http(path, **kwargs)
                def module(name, path):
                    mod = real_module(name, path)
                    if path.name == 'session.py':
                        private = mock.MagicMock()
                        private.__enter__.return_value = private
                        private.fetch.side_effect = fetch
                        private.authenticate.side_effect = http.login
                        def session(*args):
                            self.assertIn(parent.stat().st_ino, synced, 'Receipt parent not durably linked before HTTP')
                            return private
                        mod.Session = session
                    return mod
                prior = os.umask(mask)
                try:
                    with mock.patch.object(f, '_module', side_effect=module), mock.patch('os.fsync', side_effect=sync), \
                            mock.patch('socket.socket', side_effect=AssertionError('socket forbidden')), \
                            mock.patch('subprocess.Popen', side_effect=AssertionError('process forbidden')):
                        self.assertEqual(install._onboard_homarr(settings, 'testowner', fixture.ROUTES), 'complete')
                finally:
                    os.umask(prior)
                receipt = parent / 'homarr-onboarding/receipt.json'
                self.assertEqual(receipt.parent.stat().st_mode & 0o777, 0o700)
                self.assertEqual(receipt.stat().st_mode & 0o777, 0o600)

    def test_unsafe_existing_receipt_directory_is_not_repaired_or_used(self):
        for fault in ('public', 'symlink', 'file'):
            with tempfile.TemporaryDirectory() as directory:
                settings = f.Settings(Path(directory), '192.168.50.10', '10.71.0.0/24', os.getuid(), os.getgid(), 'commissioned-oidc')
                parent = settings.root / 'var/lib/wildstone'
                parent.mkdir(parents=True)
                evidence = parent / 'homarr-onboarding'
                if fault == 'file':
                    evidence.write_text('preserve')
                elif fault == 'symlink':
                    target = parent / 'preserve'
                    target.mkdir(mode=0o700)
                    evidence.symlink_to(target)
                else:
                    evidence.mkdir(mode=0o755)
                before = evidence.lstat()
                with mock.patch.object(f, '_module', side_effect=AssertionError('must not open session')) as load, \
                        mock.patch('socket.socket', side_effect=AssertionError('socket forbidden')), \
                        mock.patch('subprocess.Popen', side_effect=AssertionError('process forbidden')):
                    with self.assertRaises(Exception):
                        install._onboard_homarr(settings, 'testowner', fixture.ROUTES)
                load.assert_not_called()
                self.assertEqual(evidence.lstat().st_mode, before.st_mode)
                if fault == 'file':
                    self.assertEqual(evidence.read_text(), 'preserve')

    def test_pending_receipt_from_ambiguous_write_never_replays_and_session_closes(self):
        real_module = f._module
        with tempfile.TemporaryDirectory() as directory:
            settings = f.Settings(Path(directory), '192.168.50.10', '10.71.0.0/24', os.getuid(), os.getgid(), 'commissioned-oidc')
            (settings.root / 'var/lib/wildstone').mkdir(parents=True)
            http = fixture.FakeHTTP()
            def fetch(path, **kwargs):
                response = http(path, **kwargs)
                if path == '/api/trpc/board.addItem':
                    raise OSError('REPLACED-private-ambiguous-body')
                return response
            sessions = []
            def module(name, path):
                mod = real_module(name, path)
                if path.name == 'session.py':
                    def session(*args):
                        private = mock.MagicMock()
                        private.__enter__.return_value = private
                        private.fetch.side_effect = fetch
                        private.authenticate.side_effect = http.login
                        sessions.append(private)
                        return private
                    mod.Session = session
                return mod
            with mock.patch.object(f, '_module', side_effect=module), \
                    mock.patch('socket.socket', side_effect=AssertionError('socket forbidden')), \
                    mock.patch('subprocess.Popen', side_effect=AssertionError('process forbidden')):
                for attempt in range(2):
                    with self.assertRaises(Exception) as caught:
                        install._onboard_homarr(settings, 'testowner', fixture.ROUTES)
                    self.assertNotIn('REPLACED-private', str(caught.exception))
                    sessions[-1].__exit__.assert_called_once()
                    receipt = settings.root / 'var/lib/wildstone/homarr-onboarding/receipt.json'
                    self.assertEqual(json.loads(receipt.read_text())['state'], 'pending')
                    if attempt == 1:
                        self.assertEqual(http.calls, [])
                        sessions[-1].authenticate.assert_not_called()
                    http.calls.clear()

    def test_bad_availability_or_routes_never_reaches_onboarding(self):
        helper = cli_fixture.GuidedSetupTests()
        ready = {'status': 'homarr-available-unonboarded', 'route': 'https://wildstone.home.arpa',
                 **{field: False for field in ('dashboard_ready', 'user_authenticated',
                    'onboarding_verified', 'client_dns_verified', 'client_trust_verified', 'reboot_qualified')}}
        for fault in ('status', 'route', 'missing-proof', 'lying-proof', 'exception', 'manifest'):
            response = dict(ready)
            if fault == 'status': response['status'] = 'homarr-ready'
            if fault == 'route': response['route'] = 'https://wrong.invalid'
            if fault == 'missing-proof': del response['onboarding_verified']
            if fault == 'lying-proof': response['dashboard_ready'] = True
            start = mock.Mock(return_value=response, side_effect=(
                RuntimeError('REPLACED-private-health') if fault == 'exception' else None))
            onboard = mock.Mock()
            manifest = mock.Mock(routes=[mock.Mock(host='wrong.invalid')])
            with mock.patch.object(f.routes, 'load_manifest', return_value=manifest):
                status, output, events = helper.run_setup(helper.settings_answers + helper.owner_answers +
                    ['start-arcane', 'start-homarr', 'onboard-homarr'], homarr_callbacks={
                    'homarr_plan': lambda settings: {'approval': 'REPLACED-start'},
                    'start_homarr': start, '_onboard_homarr': onboard})
            self.assertEqual(status, 1, output)
            onboard.assert_not_called()
            self.assertNotIn('Verified dashboard URL:', output)
            self.assertNotIn('REPLACED-private-health', output)
            self.assertIn('Arcane verified:', output)
            self.assertNotIn('Homarr: NOT started', output)
            if fault != 'manifest':
                self.assertIn('Homarr: startup attempted; availability unverified', output)

    def test_malformed_upstream_start_receipts_cannot_attest_installed_routes(self):
        helper = cli_fixture.GuidedSetupTests()
        for options in ({'start_result': {}}, {'start_result': {'status': 'configured'}},
                        {'arcane_result': {'status': 'operator-first-sign-in-pending'}},
                        {'arcane_result': {'status': 'operator-first-sign-in-pending', 'route': 'https://wrong.invalid'}}):
            plan = mock.Mock(return_value={'approval': 'REPLACED-start'})
            status, output, events = helper.run_setup(helper.settings_answers + helper.owner_answers +
                ['start-arcane', 'start-homarr', 'onboard-homarr'],
                homarr_callbacks={'homarr_plan': plan}, **options)
            self.assertEqual(status, 1, output)
            plan.assert_not_called()
            self.assertNotIn('Verified dashboard URL:', output)

    def test_separate_approval_routes_and_only_complete_readback_prints_verified_url(self):
        self.assertTrue(hasattr(install, '_onboard_homarr'), 'CLI session/onboarding seam missing')
        helper = cli_fixture.GuidedSetupTests()
        ready = {'status': 'homarr-available-unonboarded', 'route': 'https://wildstone.home.arpa',
                 **{field: False for field in ('dashboard_ready', 'user_authenticated',
                    'onboarding_verified', 'client_dns_verified', 'client_trust_verified', 'reboot_qualified')}}
        for tail, outcome in (([], 'complete'), (['no'], 'complete'), (['ONBOARD-HOMARR'], 'complete'),
                              (['onboard-homarr'], 'complete'), (['onboard-homarr'], 'refused'),
                              (['onboard-homarr'], RuntimeError('REPLACED-private-cookie'))):
            onboard = mock.Mock(side_effect=outcome if isinstance(outcome, Exception) else None,
                                return_value=outcome)
            manifest = mock.Mock(routes=[mock.Mock(host=origin.removeprefix('https://'))
                                        for origin in fixture.ROUTES])
            with mock.patch.object(f.routes, 'load_manifest', return_value=manifest):
                status, output, events = helper.run_setup(helper.settings_answers + helper.owner_answers +
                    ['start-arcane', 'start-homarr'] + tail, homarr_callbacks={
                    'homarr_plan': lambda settings: {'approval': 'REPLACED-start'},
                    'start_homarr': lambda settings, **kw: ready, '_onboard_homarr': onboard})
            approved = tail == ['onboard-homarr']
            self.assertEqual(onboard.call_count, int(approved), output)
            self.assertEqual(status, 3 if not approved or outcome == 'complete' else 1, output)
            self.assertEqual('Verified dashboard URL:' in output, approved and outcome == 'complete', output)
            if approved and outcome == 'complete':
                self.assertNotIn('dashboard NOT completed', output)
                self.assertNotIn('Homarr: NOT started', output)
            self.assertIn('Boot-time secret reprojection/reboot qualification', output)
            self.assertNotIn('REPLACED-private-cookie', output)
            for text in ('household', 'administration', 'everyone', 'wildstone_owners',
                         '/var/lib/wildstone/homarr-onboarding/receipt.json', '0700', '0600'):
                self.assertIn(text, output)
            if approved:
                self.assertEqual(onboard.call_args.args[1:], ('owner', fixture.ROUTES))
