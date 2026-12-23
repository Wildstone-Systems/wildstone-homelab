"""Public foundation planning CLI contract (no host inspection)."""

import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest import mock
import contextlib
import io


ROOT = Path(__file__).resolve().parents[2]


class PrerequisiteCliTests(unittest.TestCase):
    """Only injected acquisition and preflight callbacks; no host commands."""

    def test_default_profile_acquisition_requires_exact_approval_before_readback(self):
        from bootstrap import install, prerequisites as p, preflight
        from types import SimpleNamespace
        plan = p.Plan('/', 'absent', (), (('/etc/apt/sources.list', 'REPLACED-hash'),),
                      (('docker-ce', 'REPLACED-version'),), ('docker-ce=REPLACED-version',),
                      ('sops',), (('git', 'git version 2.43.0'),), 'REPLACED-profile', ())
        policy = p.default_policy()
        for answer in ('no', 'acquire', 'yes'):
            events, output = [], io.StringIO()
            with contextlib.redirect_stdout(output), \
                 mock.patch.object(p, 'prepare', side_effect=lambda value: events.append('inspect') or plan), \
                 mock.patch.object(p, 'execute', side_effect=lambda *a, **k: events.append(('execute', k)) or
                                   SimpleNamespace(status='ready')) as execute, \
                 mock.patch('builtins.input', return_value=answer):
                ready = install._acquire_prerequisites(policy, details=True)
            self.assertEqual(bool(ready), answer == 'yes')
            if ready:
                self.assertEqual(events, ['inspect', ('execute', {'approval': plan.operation_id})])
                execute.assert_called_once_with(plan, policy, approval=plan.operation_id)
            else:
                execute.assert_not_called()
            for text in ('docker-ce', 'REPLACED-version', 'REPLACED-hash', '/usr/local/bin/sops',
                         p.TOOLS['sops']['url'], p.TOOLS['sops']['sha256'], 'no-upgrade'):
                self.assertIn(text, output.getvalue())

    def test_setup_without_policy_uses_release_profile_before_strict_preflight(self):
        from bootstrap import install, prerequisites as p, preflight, foundation
        from types import SimpleNamespace
        output = io.StringIO(); output.isatty = lambda: True
        terminal = io.StringIO(); terminal.isatty = lambda: True
        events = []
        policy = p.default_policy()
        with contextlib.redirect_stdout(output), mock.patch('sys.stdin', terminal), \
             mock.patch('os.geteuid', return_value=0), \
             mock.patch.object(p, 'default_policy', return_value=policy) as default, \
             mock.patch.object(install, '_acquire_prerequisites', side_effect=lambda value: events.append('acquire') or True), \
             mock.patch.object(preflight, 'run_preflight', side_effect=lambda value: events.append('strict') or SimpleNamespace(result='pass')), \
             mock.patch.object(foundation.Runtime, 'check_dependencies', side_effect=lambda: events.append('tools')), \
             mock.patch.object(install, '_identity_creation_allowed', return_value=True), \
             mock.patch('bootstrap.network_discovery.inspect', side_effect=EOFError), \
             mock.patch('builtins.input', side_effect=EOFError):
            self.assertEqual(install.main(['--setup']), 0)
        default.assert_called_once()
        self.assertEqual(events, ['acquire', 'strict', 'tools'])


    def test_acquired_prerequisites_are_reported_on_cancellation_without_false_no_changes(self):
        from bootstrap import install, prerequisites as p, preflight, foundation
        from types import SimpleNamespace
        output = io.StringIO(); output.isatty = lambda: True
        terminal = io.StringIO(); terminal.isatty = lambda: True
        with contextlib.redirect_stdout(output), mock.patch('sys.stdin', terminal), \
             mock.patch('os.geteuid', return_value=0), \
             mock.patch.object(install, '_acquire_prerequisites', return_value='acquired'), \
             mock.patch.object(preflight, 'run_preflight', return_value=SimpleNamespace(result='pass')), \
             mock.patch.object(foundation.Runtime, 'check_dependencies'), \
             mock.patch.object(install, '_identity_creation_allowed', return_value=True), \
             mock.patch('bootstrap.network_discovery.inspect', side_effect=EOFError), \
             mock.patch('builtins.input', side_effect=EOFError):
            self.assertEqual(install.main(['--setup']), 3)
        self.assertIn('prerequisite acquisition/post-readback', output.getvalue())
        self.assertNotIn('no changes made', output.getvalue())

    def test_acquisition_faults_and_decline_never_reach_strict_preflight(self):
        from bootstrap import install, prerequisites as p, preflight
        output = io.StringIO(); output.isatty = lambda: True
        terminal = io.StringIO(); terminal.isatty = lambda: True
        for outcome in (False, p.Error('REPLACED-private-diagnostic')):
            with contextlib.redirect_stdout(output), mock.patch('sys.stdin', terminal), \
                 mock.patch('os.geteuid', return_value=0), \
                 mock.patch.object(install, '_acquire_prerequisites', side_effect=outcome if isinstance(outcome, Exception)
                                   else lambda value: outcome), \
                 mock.patch.object(preflight, 'run_preflight') as strict, \
                 mock.patch('builtins.input', side_effect=AssertionError('no foundation prompts')):
                self.assertEqual(install.main(['--setup']), 1 if isinstance(outcome, Exception) else 0)
            strict.assert_not_called()
        self.assertNotIn('REPLACED-private-diagnostic', output.getvalue())

    def test_reviewed_policy_cannot_change_canonical_foundation_root_ownership(self):
        import json
        from bootstrap import install, prerequisites, preflight
        output = io.StringIO(); output.isatty = lambda: True
        terminal = io.StringIO(); terminal.isatty = lambda: True
        policy = json.loads((ROOT / 'bootstrap/ubuntu-24.04-amd64-policy.json').read_text())
        for owner in ({'expected_uid': 1000}, {'expected_gid': 1000}, {'path': '/srv/other'}):
            data = json.loads(json.dumps(policy))
            data['storage']['local_path'].update(owner)
            if 'path' in owner:
                data['installation']['identity_path'] = '/srv/other/.installation.json'
            with contextlib.redirect_stdout(output), mock.patch('sys.stdin', terminal), \
                 mock.patch('os.geteuid', return_value=0), \
                 mock.patch.object(preflight, '_load_policy_text', return_value=json.dumps(data)), \
                 mock.patch.object(install, '_acquire_prerequisites') as acquire, \
                 mock.patch.object(preflight, 'run_preflight') as strict:
                self.assertEqual(install.main(['--setup', '--policy', '/reviewed.json']), 1)
            acquire.assert_not_called(); strict.assert_not_called()
        self.assertIn('root:root', output.getvalue())

    def test_real_prerequisite_api_fake_runner_acquire_decline_noop_and_failure(self):
        from bootstrap import install, prerequisites as p
        from bootstrap.tests.test_prerequisites import PrerequisitesTests
        real_prepare, real_execute = p.prepare, p.execute
        for outcome in ('decline', 'ready', 'noop', 'failed', 'blocked', 'bad-source'):
            with self.subTest(outcome=outcome):
                fixture = PrerequisitesTests(); fixture.setUp()
                self.addCleanup(fixture.doCleanups)
                fixture.runner.tools = {'git': 'git version 2.43.0', 'sops': 'sops 3.13.3',
                                        'age': 'v1.4.0', 'age-keygen': 'v1.4.0'}
                if outcome == 'noop':
                    fixture.all_installed()
                if outcome == 'failed':
                    fixture.runner.after_install = lambda: (_ for _ in ()).throw(OSError('REPLACED-private'))
                if outcome == 'bad-source':
                    fixture.runner.overrides[('apt-get', '-o', 'APT::Update::Error-Mode=any', 'update')] = subprocess.CompletedProcess((), 100, '', '')
                original_run = fixture.runner.run
                def run(argv):
                    result = original_run(argv)
                    if outcome == 'blocked' and '--simulate' in argv:
                        result.stdout += 'Inst libexample [1.0] (2.0 Ubuntu:noble [amd64])\n'
                    return result
                def prepare(policy, **kwargs):
                    return real_prepare(policy, root=fixture.root, command_runner=fixture.runner, architecture='x86_64')
                def execute(plan, policy, *, approval):
                    return real_execute(plan, policy, approval=approval, root=fixture.root,
                                        command_runner=fixture.runner, architecture='x86_64')
                output = io.StringIO()
                with contextlib.redirect_stdout(output), \
                     mock.patch.object(p, 'prepare', side_effect=prepare), \
                     mock.patch.object(p, 'execute', side_effect=execute) as apply, \
                     mock.patch.object(fixture.runner, 'run', side_effect=run), \
                     mock.patch('subprocess.Popen', side_effect=AssertionError('real command forbidden')), \
                     mock.patch('socket.socket', side_effect=AssertionError('network forbidden')), \
                     mock.patch('builtins.input', side_effect=lambda label: 'no' if outcome == 'decline' else
                                'yes') as prompt:
                    if outcome in ('failed', 'blocked', 'bad-source'):
                        with self.assertRaises(p.Error):
                            install._acquire_prerequisites(fixture.policy)
                    else:
                        self.assertEqual(bool(install._acquire_prerequisites(fixture.policy)), outcome != 'decline')
                installed = [c for c in fixture.runner.calls if c[0] == 'apt-get' and
                             'install' in c and '--simulate' not in c]
                self.assertEqual(len(installed), int(outcome in ('ready', 'failed')))
                if outcome in ('noop', 'blocked', 'bad-source'):
                    prompt.assert_not_called(); apply.assert_not_called()
                if outcome == 'noop':
                    self.assertIn('read-only no-op', output.getvalue())
                    self.assertFalse(any(c[0] == 'apt-get' for c in fixture.runner.calls))
                self.assertNotIn('REPLACED-private', output.getvalue())


class InstallationIdentityTests(unittest.TestCase):
    """Disposable receipt files only; owner override is confined to these fixtures."""

    def test_fresh_receipt_atomic_exact_mode_preserved_on_rerun(self):
        import tempfile
        from bootstrap import install, prerequisites
        with tempfile.TemporaryDirectory() as directory, \
             mock.patch.object(install, '_ROOT_OWNER', (os.getuid(), os.getgid())):
            root = Path(directory)
            target = root / 'srv/wildstone/.installation.json'
            target.parent.mkdir(parents=True)
            policy = prerequisites.default_policy()
            for mask in (0o022, 0o077):
                target.unlink(missing_ok=True)
                before_mask = os.umask(mask)
                try:
                    install._installation_identity(policy, root=root, create=True)
                finally:
                    os.umask(before_mask)
                self.assertEqual(target.read_bytes(), b'{"identity":"wildstone-foundation-v1"}\n')
                self.assertEqual(target.stat().st_mode & 0o777, 0o600)
                self.assertEqual(target.stat().st_nlink, 1)
                before = (target.read_bytes(), target.stat().st_ino, target.stat().st_mtime_ns)
                install._installation_identity(policy, root=root, create=False)
                self.assertEqual(before, (target.read_bytes(), target.stat().st_ino, target.stat().st_mtime_ns))
            target.write_bytes(b' { "identity": "wildstone-foundation-v1" }\n')
            before = target.read_bytes()
            install._installation_identity(policy, root=root, create=True)
            self.assertEqual(target.read_bytes(), before)

    def test_only_absent_root_can_authorize_receipt_creation(self):
        import tempfile
        from dataclasses import replace
        from bootstrap import install, prerequisites, foundation
        with tempfile.TemporaryDirectory() as directory, \
             mock.patch.object(install, '_ROOT_OWNER', (os.getuid(), os.getgid())):
            local = Path(directory) / 'installation'
            policy = prerequisites.default_policy()
            policy = replace(policy, local_path=replace(policy.local_path, path=str(local)),
                             installation_identity_path=str(local / '.installation.json'))
            self.assertTrue(install._identity_creation_allowed(policy))
            local.mkdir()
            with self.assertRaises(foundation.FoundationError):
                install._identity_creation_allowed(policy)
            install._installation_identity(policy, create=True)
            self.assertFalse(install._identity_creation_allowed(policy))
            with mock.patch.object(install, '_ROOT_OWNER', (-1, -1)), self.assertRaises(foundation.FoundationError):
                install._installation_identity(policy, create=True)
            target = local / '.installation.json'
            alias = local / 'alias'; os.link(target, alias)
            with self.assertRaises(foundation.FoundationError):
                install._installation_identity(policy, create=True)
            alias.unlink()

    def test_racing_receipt_is_never_overwritten_and_temporary_is_removed(self):
        import tempfile
        from bootstrap import install, prerequisites
        with tempfile.TemporaryDirectory() as directory, \
             mock.patch.object(install, '_ROOT_OWNER', (os.getuid(), os.getgid())):
            root = Path(directory); policy = prerequisites.default_policy()
            target = root / 'srv/wildstone/.installation.json'; target.parent.mkdir(parents=True)
            link = os.link
            def raced(source, destination, **kwargs):
                target.write_bytes(b'REPLACED-foreign-receipt')
                link(source, destination, **kwargs)
            with mock.patch('os.link', side_effect=raced), self.assertRaises(FileExistsError):
                install._installation_identity(policy, root=root, create=True)
            self.assertEqual(target.read_bytes(), b'REPLACED-foreign-receipt')
            self.assertEqual(list(target.parent.iterdir()), [target])

    def test_missing_foreign_linked_wrong_mode_receipts_never_repaired(self):
        import tempfile
        from bootstrap import install, prerequisites, foundation
        with tempfile.TemporaryDirectory() as directory, \
             mock.patch.object(install, '_ROOT_OWNER', (os.getuid(), os.getgid())):
            root = Path(directory); policy = prerequisites.default_policy()
            target = root / 'srv/wildstone/.installation.json'; target.parent.mkdir(parents=True)
            with self.assertRaises(foundation.FoundationError):
                install._installation_identity(policy, root=root, create=False)
            for data, mode in ((b'{"identity":"foreign"}', 0o600),
                               (b'{"identity":"wildstone-foundation-v1"}', 0o644),
                               (b'{"identity":"foreign","identity":"wildstone-foundation-v1"}', 0o600)):
                target.write_bytes(data); target.chmod(mode)
                with self.assertRaises(foundation.FoundationError):
                    install._installation_identity(policy, root=root, create=True)
                self.assertEqual(target.read_bytes(), data)
            target.unlink(); target.symlink_to('missing')
            with self.assertRaises(foundation.FoundationError):
                install._installation_identity(policy, root=root, create=True)
            self.assertTrue(target.is_symlink())


class BootInstallCliTests(unittest.TestCase):
    def test_boot_step_separate_approval_and_honest_status(self):
        from bootstrap import boot_install, install
        for response in ('no', 'install-boot', EOFError(), KeyboardInterrupt()):
            with self.subTest(response=response):
                output = io.StringIO()
                plan = {'approval': 'REPLACED-approval', 'release': '/opt/wildstone/releases/REPLACED'}
                with contextlib.redirect_stdout(output), \
                     mock.patch.object(boot_install, 'plan', return_value=plan), \
                     mock.patch.object(boot_install, 'install', return_value={
                         'status': 'boot-gate-installed-enabled-not-cold-boot-qualified'}) as apply, \
                     mock.patch('builtins.input', side_effect=response if isinstance(response, BaseException)
                                else lambda label: response):
                    if isinstance(response, BaseException):
                        with self.assertRaises(type(response)):
                            install._install_boot(Path('/bundle'), Path('/'))
                    else:
                        self.assertEqual(install._install_boot(Path('/bundle'), Path('/')),
                                         response == 'install-boot')
                if response == 'install-boot':
                    apply.assert_called_once_with(Path('/bundle'), approval=plan['approval'], root=Path('/'))
                    self.assertIn('cold boot remains unqualified', output.getvalue())
                else:
                    apply.assert_not_called()

    def test_missing_bundle_is_actionable_without_approval_or_install(self):
        from bootstrap import boot_install, install
        output = io.StringIO()
        with contextlib.redirect_stdout(output), \
             mock.patch.object(boot_install, 'plan', side_effect=boot_install.BootInstallError('Incomplete bundle')) , \
             mock.patch.object(boot_install, 'install') as apply, \
             mock.patch('builtins.input', side_effect=AssertionError('no approval for missing bundle')):
            self.assertFalse(install._install_boot(Path('/bundle'), Path('/')))
        apply.assert_not_called()
        self.assertIn('manifest', output.getvalue())
        self.assertIn('NOT installed', output.getvalue())


class GuidedSetupTests(unittest.TestCase):
    """Fake callbacks only: never invoke Docker, packages or real preparation."""

    def run_setup(self, answers, *, prepare_error=None, start_error=None, owner_status=0,
                  preflight_status=0, dependencies_error=None, verify_error=None,
                  terminal_available=True, effective_uid=0, arcane_error=None,
                  arcane_result=None, arcane_callbacks=None, homarr_callbacks=None, start_result=None, commission=True,
                  receipt_error=None, images_callback=None, prerequisites_callback=None, output_stream=None):
        from bootstrap import install, foundation, preflight, prerequisites
        from types import SimpleNamespace
        policy_text = (ROOT / 'bootstrap/ubuntu-24.04-amd64-policy.json').read_text()
        events = []
        output = io.StringIO() if output_stream is None else output_stream
        terminal = io.StringIO()
        terminal.isatty = lambda: terminal_available
        output.isatty = lambda: terminal_available
        answers = iter(answers)

        def prompt(label):
            import threading
            self.assertFalse(any(thread.name == 'wildstone-heartbeat' for thread in threading.enumerate()))
            events.append(('prompt', label))
            try:
                return next(answers)
            except StopIteration:
                raise EOFError from None

        def inspect(policy):
            events.append(('preflight', policy))
            return SimpleNamespace(result='pass' if preflight_status == 0 else 'refuse')

        def dependencies():
            events.append(('dependencies',))
            if dependencies_error:
                raise dependencies_error

        def verify(settings):
            events.append(('verify', settings))
            if verify_error:
                raise verify_error

        def receipt(*args, **kwargs):
            events.append(('receipt', kwargs))
            if receipt_error:
                raise receipt_error

        def prepare(settings, *, approval):
            events.append(('prepare', settings, approval))
            if prepare_error:
                raise prepare_error
            return {'status': 'configured'}

        def start(settings, *, approval):
            events.append(('start', settings, approval))
            if start_error:
                raise start_error
            return {'status': 'identity-routing-started'} if start_result is None else start_result

        def owner(settings, **kwargs):
            events.append(('owner', settings, kwargs))
            return owner_status

        def arcane_plan(settings):
            events.append(('arcane_plan', settings))
            report = (arcane_callbacks[0](settings) if arcane_callbacks else {
                'approval': 'REPLACED-prepared-state-approval',
                'startup': ['arcane'], 'requires_existing_image': True,
                'authority': 'separate local administrator; host-root-equivalent',
                'login_effects': 'session creation and login metadata; no password reset',
                'published_ports': [], 'image': 'REPLACED-pinned-image',
                'project_path': '/srv/wildstone/config/projects/arcane',
                'route': foundation.service_origins(settings)['arcane'], 'reboot_qualified': False})
            events.append(('arcane_plan_output', output.getvalue(), report))
            return report

        def start_arcane(settings, *, approval):
            events.append(('start_arcane', settings, approval, output.getvalue()))
            if arcane_callbacks:
                return arcane_callbacks[1](settings, approval=approval)
            if arcane_error:
                raise arcane_error
            return {'status': 'operator-first-sign-in-pending', 'route': foundation.service_origins(settings)['arcane']} if arcane_result is None else arcane_result

        def private_handoff(settings):
            import threading
            self.assertFalse(any(thread.name == 'wildstone-heartbeat'
                                 for thread in threading.enumerate()), 'progress during private input')
            return 'secret_display_skipped'

        with contextlib.ExitStack() as stack:
            if commission:
                original_setup = install._setup
                stack.enter_context(mock.patch.object(install, '_setup', side_effect=lambda policy: original_setup(policy, _commission=True)))
            stack.enter_context(mock.patch.object(foundation, 'reveal_arcane_initial_password', side_effect=private_handoff))
            stack.enter_context(mock.patch.object(foundation, 'reveal_lldap_admin_password', side_effect=private_handoff))
            stack.enter_context(mock.patch.object(foundation.Runtime, 'verify_basic'))
            stack.enter_context(mock.patch.object(foundation, 'public_ca_fingerprint', return_value='a' * 64))
            stack.enter_context(mock.patch.object(foundation.Runtime, 'lldap_handoff', return_value={'tunnel_command': 'REPLACED-verified-tunnel'}))
            stack.enter_context(mock.patch('sys.stdin', terminal))
            stack.enter_context(contextlib.redirect_stdout(output))
            stack.enter_context(contextlib.redirect_stderr(output))
            stack.enter_context(mock.patch('builtins.input', side_effect=prompt))
            stack.enter_context(mock.patch('os.geteuid', return_value=effective_uid))
            stack.enter_context(mock.patch.object(preflight, 'run_preflight', side_effect=inspect))
            stack.enter_context(mock.patch.object(preflight, '_load_policy_text', return_value=policy_text))
            stack.enter_context(mock.patch.object(install, '_acquire_images',
                side_effect=images_callback, return_value='present', create=True))
            stack.enter_context(mock.patch.object(install, '_acquire_prerequisites', side_effect=prerequisites_callback, return_value='existing'))
            stack.enter_context(mock.patch.object(install, '_identity_creation_allowed', return_value=True, create=True))
            stack.enter_context(mock.patch.object(install, '_installation_identity',
                side_effect=receipt))
            stack.enter_context(mock.patch.object(foundation.Runtime, 'check_dependencies',
                                                  side_effect=dependencies))
            stack.enter_context(mock.patch.object(foundation, 'prepare', side_effect=prepare))
            stack.enter_context(mock.patch.object(foundation, 'verify',
                                                  side_effect=verify))
            stack.enter_context(mock.patch.object(foundation, 'start', side_effect=start))
            stack.enter_context(mock.patch.object(foundation, 'first_owner', side_effect=owner))
            stack.enter_context(mock.patch.object(foundation, 'arcane_plan', side_effect=arcane_plan))
            stack.enter_context(mock.patch.object(foundation, 'start_arcane', side_effect=start_arcane))
            if homarr_callbacks:
                for name, callback in homarr_callbacks.items():
                    target = install if name == '_onboard_homarr' else foundation
                    stack.enter_context(mock.patch.object(target, name, side_effect=callback))
            else:
                stack.enter_context(mock.patch.object(foundation, 'homarr_plan',
                    return_value={'approval': 'REPLACED-homarr-approval'}))
            # Any escaped runtime callback is a test failure, not a host operation.
            for target in ('subprocess.Popen', 'os.open', 'os.mkdir', 'os.chown', 'socket.socket'):
                stack.enter_context(mock.patch(target, side_effect=AssertionError(target)))
            stack.enter_context(mock.patch('subprocess.run', side_effect=AssertionError('real subprocess')))
            try:
                status = install.main(['--setup', '--policy', '/qualified-policy.json'])
            except SystemExit as error:
                status = error.code
        return status, output.getvalue(), events

    def test_receipt_only_follows_approved_successful_preparation_readback(self):
        from bootstrap import foundation
        status, output, events = self.run_setup(self.settings_answers + ['prepare'])
        stages = [e[0] for e in events]
        self.assertIn('receipt', stages)
        self.assertEqual(stages[stages.index('receipt') - 1], 'verify')
        self.assertEqual(next(e[1] for e in events if e[0] == 'receipt'), {'create': True})
        self.assertIn('/srv/wildstone/.installation.json', output)
        for options in ({'verify_error': foundation.FoundationError('REPLACED')},
                        {'prepare_error': foundation.FoundationError('REPLACED')}):
            status, output, events = self.run_setup(self.settings_answers + ['prepare'], **options)
            self.assertFalse(any(e[0] == 'receipt' for e in events))
        status, output, events = self.run_setup(self.settings_answers + ['no'])
        self.assertFalse(any(e[0] == 'receipt' for e in events))

    def test_receipt_failure_stops_before_services_and_never_claims_preparation_complete(self):
        status, output, events = self.run_setup(self.settings_answers + ['prepare', 'start'],
            receipt_error=OSError('REPLACED-private'))
        self.assertEqual(status, 1)
        self.assertIn('incomplete at installation receipt', output)
        self.assertNotIn('REPLACED-private', output)
        self.assertIn('Verified this run: none.', output)
        self.assertFalse(any(e[0] in ('start', 'owner') for e in events))

    def test_boot_step_follows_successful_onboarding_and_preserves_honest_status(self):
        from bootstrap import foundation, install
        from types import SimpleNamespace
        hosts = ('auth.wildstone.home.arpa', 'wildstone.home.arpa', 'arcane.wildstone.home.arpa')
        manifest = SimpleNamespace(routes=[SimpleNamespace(host=host) for host in hosts])
        available = {'status': 'homarr-available-unonboarded', 'route': 'https://wildstone.home.arpa',
                     **{field: False for field in ('dashboard_ready', 'user_authenticated',
                     'onboarding_verified', 'client_dns_verified', 'client_trust_verified', 'reboot_qualified')}}
        callbacks = {'homarr_plan': lambda settings: {'approval': 'REPLACED-homarr'},
                     'start_homarr': lambda *a, **kw: available,
                     '_onboard_homarr': lambda *a: 'complete'}
        for outcome in (True, False, KeyboardInterrupt(), RuntimeError('REPLACED-private')):
            with self.subTest(outcome=outcome), \
                 mock.patch.object(foundation.routes, 'load_manifest', return_value=manifest), \
                 mock.patch.object(install, '_install_boot', side_effect=outcome if isinstance(outcome, BaseException)
                                   else lambda *a: outcome) as boot:
                status, output, events = self.run_setup(self.settings_answers + self.owner_answers +
                    ['start-arcane', 'start-homarr', 'onboard-homarr'], homarr_callbacks=callbacks)
            boot.assert_called_once_with(Path(install.__file__).resolve().parents[1], Path('/'))
            self.assertEqual(status, 1 if isinstance(outcome, RuntimeError) else 3)
            self.assertIn('Homarr: Owner login, boards/links/private ACL readback verified', output)
            self.assertIn('Boot gate: installed/enabled offline' if outcome is True else
                          'Boot gate: NOT installed/verified this run', output)
            self.assertIn('cold-boot qualification remains outstanding', output)
            self.assertNotIn('REPLACED-private', output)

    def test_approved_setup_uses_real_api_seams_in_order_with_readback(self):
        from bootstrap import foundation
        status, output, events = self.run_setup([
            '192.168.50.10', '10.71.0.0/24', '1000', '1000',
            'prepare', 'start', 'owner', 'owner@example.invalid', 'Example Owner', 'create-owner',
        ])
        self.assertEqual(status, 3, output)  # bounded success, full install incomplete
        stages = [event[0] for event in events if event[0] != 'prompt']
        self.assertEqual(stages, ['preflight', 'dependencies', 'prepare', 'verify', 'receipt', 'start', 'owner',
                                  'arcane_plan', 'arcane_plan_output'])
        self.assertFalse(any(e[0] == 'start_arcane' for e in events))
        preparation = next(event for event in events if event[0] == 'prepare')
        settings, approval = preparation[1:]
        self.assertEqual(settings.root, Path('/'))
        self.assertEqual(approval, foundation.plan(settings)['approval'])
        self.assertEqual(next(event for event in events if event[0] == 'start')[1:], (settings, approval))
        owner = next(event for event in events if event[0] == 'owner')
        self.assertEqual(owner[2], {'approval': approval, 'username': 'owner',
                                   'email': 'owner@example.invalid', 'display_name': 'Example Owner'})
        for text in ['192.168.50.10', 'foundation.sops.json', 'temporary_helper', 'routing_subnet',
                     'configured_only', 'Arcane/Homarr', 'Recovery: incomplete']:
            self.assertIn(text, output)
        self.assertNotIn('dashboard ready', output)

    owner_answers = ['prepare', 'start', 'owner', 'owner@example.invalid',
                     'Example Owner', 'create-owner']

    def test_arcane_exact_plan_follows_owner_and_separate_approval_precedes_start(self):
        import json
        status, output, events = self.run_setup(self.settings_answers + self.owner_answers + ['start-arcane'])
        self.assertEqual(status, 3, output)
        stages = [e[0] for e in events if e[0] not in ('prompt', 'arcane_plan_output')]
        self.assertEqual(stages, ['preflight', 'dependencies', 'prepare', 'verify', 'receipt',
                                  'start', 'owner', 'arcane_plan', 'start_arcane'])
        planned = next(e for e in events if e[0] == 'arcane_plan_output')
        started = next(e for e in events if e[0] == 'start_arcane')
        self.assertEqual(started[2], planned[2]['approval'])
        self.assertEqual(started[1], next(e for e in events if e[0] == 'owner')[1])
        self.assertIn(json.dumps(planned[2], indent=2, sort_keys=True), started[3])
        position = events.index(started)
        self.assertTrue(events[position - 1][1].startswith('Type start-arcane'))
        for text in ('host-root-equivalent Docker', 'independent administrator',
                     'Arcane health and trusted HTTPS local-auth handoff',
                     'Homarr: NOT started', 'Recovery: incomplete'):
            self.assertIn(text, output)
        self.assertNotIn('dashboard ready', output)
        self.assertNotIn('Arcane is unverified', output)

    def test_arcane_missing_ready_receipt_never_claims_health_or_admin_verified(self):
        for receipt in ({}, {'status': 'configured'}, {'status': 'arcane-started'}):
            with self.subTest(receipt=receipt):
                status, output, events = self.run_setup(
                    self.settings_answers + self.owner_answers + ['start-arcane'], arcane_result=receipt)
                self.assertEqual(status, 1, output)
                self.assertNotIn('; Arcane health and trusted HTTPS local-auth handoff', output)
                self.assertIn('first Owner account/authentication', output)
                self.assertIn('Arcane is unverified', output)

    def test_arcane_failure_reports_only_closed_stage_and_retains_verified_owner(self):
        from bootstrap import foundation
        for stage in ('container conflict inspection', 'network', 'container health',
                      'trusted HTTPS local-auth handoff'):
            status, output, events = self.run_setup(
                self.settings_answers + self.owner_answers + ['start-arcane'],
                arcane_error=foundation.FoundationError('Arcane startup incomplete at ' + stage +
                    '; existing state preserved; inspect before retry'))
            self.assertEqual(status, 1, output)
            self.assertIn('Arcane incomplete at: ' + stage, output)
            self.assertIn('first Owner account/authentication', output)
            self.assertNotIn('; Arcane health and trusted HTTPS local-auth handoff', output)
            self.assertIn('Arcane is unverified', output)
        marker = 'REPLACED-private-password-cookie-diagnostic'
        status, output, events = self.run_setup(
            self.settings_answers + self.owner_answers + ['start-arcane'],
            arcane_error=foundation.FoundationError(marker))
        self.assertEqual(status, 1)
        self.assertNotIn(marker, output)
        self.assertNotIn('Arcane incomplete at:', output)

    def test_arcane_decline_eof_or_nonexact_approval_has_zero_arcane_effects(self):
        for tail in ([], ['no'], ['START-ARCANE'], ['start'], ['']):
            with self.subTest(tail=tail):
                status, output, events = self.run_setup(self.settings_answers + self.owner_answers + tail)
                self.assertEqual(status, 3, output)
                self.assertEqual(sum(e[0] == 'arcane_plan' for e in events), 1)
                self.assertFalse(any(e[0] == 'start_arcane' for e in events))
                self.assertIn('first Owner account/authentication', output)
                self.assertNotIn('; Arcane health and trusted HTTPS local-auth handoff', output)
        # A declined/failed account cannot reach even Arcane's prepared-state inspection.
        for tail, options in (([], {}), (['no'], {}), (['create-owner'], {'owner_status': 1})):
            status, output, events = self.run_setup(
                self.settings_answers + self.owner_answers[:-1] + tail, **options)
            self.assertFalse(any(e[0] in ('arcane_plan', 'start_arcane') for e in events))

    def test_cli_calls_actual_arcane_plan_and_start_with_fake_runtime_only(self):
        import tempfile
        from bootstrap import foundation as f
        from bootstrap.tests.test_secret_custody import FakeRunner
        real_plan, real_start, real_verify = f.arcane_plan, f.start_arcane, f.verify
        real_open, real_geteuid = os.open, os.geteuid
        custody = FakeRunner()
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.object(f.Runtime, 'run', side_effect=AssertionError('real runtime forbidden')), \
                mock.patch('socket.create_connection', side_effect=AssertionError('real HTTP forbidden')):
            settings = f.Settings(Path(directory), '192.168.50.10', '10.71.0.0/24',
                                  os.getuid(), os.getgid(), 'commissioned-oidc')
            crypto = mock.Mock()
            crypto.signing_key.return_value = 'REPLACED-runtime-signing-key'
            crypto.client_digest.return_value = 'REPLACED-runtime-digest'
            # Local disposable files/Git only; no real crypto/container/network operation.
            f.prepare(settings, approval=f.plan(settings)['approval'], crypto=crypto, custody=custody)
            def snapshot():
                return {str(p): (p.read_bytes(), p.stat().st_mtime_ns, p.stat().st_mode)
                        for p in settings.root.rglob('*') if p.is_file()}
            before = snapshot()
            runtime = mock.Mock(spec=f.Runtime)
            runtime.probe_arcane_handoff.return_value = {'local_auth_enabled': True, 'oidc_disabled': True}

            def actual_plan(_settings):
                # Restore only read-only custody access for this disposable fixture.
                with mock.patch.object(f, 'verify', real_verify), mock.patch('os.open', real_open), \
                        mock.patch('os.geteuid', real_geteuid):
                    return real_plan(settings, custody=custody)

            def actual_start(_settings, *, approval):
                with mock.patch.object(f, 'arcane_plan', real_plan), \
                        mock.patch.object(f, 'verify', real_verify), mock.patch('os.open', real_open), \
                        mock.patch('os.geteuid', real_geteuid):
                    return real_start(settings, approval=approval, runtime=runtime, custody=custody)

            # Full receipt requires health *and* independent administrator readback.
            for failure in (None, 'image', 'health', 'login', 'non-admin', 'decline', 'eof'):
                runtime.reset_mock()
                runtime.check_projects.side_effect = (f.FoundationError('REPLACED-private-image')
                                                       if failure == 'image' else None)
                runtime.start_service.side_effect = (f.FoundationError('REPLACED-private-health')
                                                      if failure == 'health' else None)
                runtime.probe_arcane_handoff.side_effect = (f.FoundationError('REPLACED-private-login')
                                                     if failure == 'login' else None)
                runtime.probe_arcane_handoff.return_value = {'local_auth_enabled': failure != 'non-admin', 'oidc_disabled': True}
                tail = [] if failure == 'eof' else ['no' if failure == 'decline' else 'start-arcane']
                status, output, events = self.run_setup(
                    self.settings_answers + self.owner_answers + tail,
                    arcane_callbacks=(actual_plan, actual_start))
                with self.subTest(failure=failure):
                    self.assertEqual(status, 3 if failure in (None, 'decline', 'eof') else 1, output)
                    self.assertEqual(snapshot(), before)
                    self.assertEqual(custody.generate_count, 1)
                    self.assertNotIn('REPLACED-private-', output)
                    self.assertIn('first Owner account/authentication', output)
                    proof = '; Arcane health and trusted HTTPS local-auth handoff'
                    if failure is None:
                        self.assertIn(proof, output)
                        self.assertEqual(runtime.mock_calls, [
                            mock.call.check_projects(settings, projects=('arcane',)),
                            mock.call.ensure_network(settings),
                            mock.call.start_service(settings, 'arcane', 'arcane'),
                            mock.call.check_projects(settings, projects=('arcane',)),
                            mock.call.probe_arcane_handoff(settings)])
                    else:
                        self.assertNotIn(proof, output)
                    if failure in ('decline', 'eof'):
                        self.assertEqual(runtime.mock_calls, [])
                    if failure in ('image', 'health'):
                        runtime.probe_arcane_handoff.assert_not_called()

    def test_basic_setup_never_enrolls_human_accounts_or_claims_dashboard(self):
        from bootstrap import foundation, install
        plan = mock.Mock(return_value={'approval': 'REPLACED-basic'})
        start = mock.Mock(return_value={'status': 'homarr-available-unonboarded',
            'route': 'https://wildstone.home.arpa', 'dashboard_ready': False,
            'user_authenticated': False, 'onboarding_verified': False,
            'client_dns_verified': False, 'client_trust_verified': False, 'reboot_qualified': False})
        manifest = mock.Mock(routes=[mock.Mock(host=host) for host in (
            'wildstone.home.arpa', 'auth.wildstone.home.arpa', 'arcane.wildstone.home.arpa')])
        with mock.patch.object(foundation.routes, 'load_manifest', return_value=manifest), \
                mock.patch.object(install, '_install_boot', return_value=True):
            from bootstrap.tests.test_minimal_install import MinimalTests
            status, output, events = MinimalTests().run_setup(['yes'])
        self.assertEqual(status, 0, 'basic deployment must not require human account inputs')
        self.assertFalse(any(event[0] == 'owner' for event in events))
        self.assertNotIn('First Owner username', output)
        self.assertNotIn('onboard-homarr', output)
        self.assertIn('BASIC-DEPLOYMENT-READY', output)
        self.assertIn('account setup PENDING', output)

    def test_homarr_failure_exports_only_exact_closed_start_stage(self):
        from bootstrap import foundation
        for stage in ('container conflict inspection', 'network', 'container health', 'trusted availability readback'):
            start = mock.Mock(side_effect=foundation.FoundationError(
                'Homarr startup incomplete at ' + stage + '; existing state preserved; inspect before retry'))
            status, output, _ = self.run_setup(self.settings_answers + self.owner_answers +
                ['start-arcane', 'start-homarr'], homarr_callbacks={
                    'homarr_plan': mock.Mock(return_value={'approval': 'REPLACED-plan'}), 'start_homarr': start})
            self.assertEqual(status, 1)
            self.assertIn('Homarr incomplete at: ' + stage + '.', output)

    def test_homarr_exact_plan_and_separate_start_approval(self):
        import json
        planned = {'approval': 'REPLACED-homarr-approval', 'startup': ['homarr'],
                   'effects': 'startup only; no login'}
        plan = mock.Mock(return_value=planned)
        start = mock.Mock(return_value={'status': 'homarr-available-unonboarded',
            'route': 'https://wildstone.home.arpa', 'dashboard_ready': False,
            'user_authenticated': False, 'onboarding_verified': False,
            'client_dns_verified': False, 'client_trust_verified': False, 'reboot_qualified': False})
        for tail in ([], ['no'], ['START-HOMARR'], ['start-homarr']):
            plan.reset_mock()
            start.reset_mock()
            from bootstrap import foundation
            manifest = mock.Mock(routes=[mock.Mock(host=host) for host in (
                'wildstone.home.arpa', 'auth.wildstone.home.arpa', 'arcane.wildstone.home.arpa')])
            with mock.patch.object(foundation.routes, 'load_manifest', return_value=manifest):
                status, output, events = self.run_setup(self.settings_answers + self.owner_answers +
                    ['start-arcane'] + tail, homarr_callbacks={'homarr_plan': plan, 'start_homarr': start})
            self.assertEqual(status, 3, output)
            plan.assert_called_once()
            self.assertIn(json.dumps(planned, indent=2, sort_keys=True), output)
            self.assertEqual(start.call_count, int(tail == ['start-homarr']))
            if start.called:
                self.assertEqual(start.call_args.kwargs, {'approval': planned['approval']})
                self.assertIn('Homarr availability (not onboarding)', output)
            self.assertNotIn('Verified dashboard URL:', output)

    def test_partial_start_failure_reports_exact_bounded_readback(self):
        from bootstrap import foundation
        status, output, events = self.run_setup([
            '192.168.50.10', '10.71.0.0/24', '1000', '1000', 'prepare', 'start',
        ], start_error=foundation.FoundationError(
            'startup incomplete at authelia; existing state preserved'))
        self.assertEqual(status, 1)
        self.assertIn('Startup incomplete at: authelia', output)
        self.assertIn('LLDAP health; Caddy health/public root export', output)
        self.assertNotIn('trusted issuer discovery/JWKS;', output)
        self.assertFalse(any(event[0] == 'owner' for event in events))

    settings_answers = ['192.168.50.10', '10.71.0.0/24', '1000', '1000']

    def test_decline_or_eof_before_preparation_has_zero_mutating_callbacks(self):
        for answers in [[], self.settings_answers, self.settings_answers + ['no'],
                        self.settings_answers + ['PREPARE']]:
            with self.subTest(answers=answers):
                status, output, events = self.run_setup(answers)
                self.assertEqual(status, 0, output)
                self.assertFalse(any(event[0] in ('prepare', 'verify', 'start', 'owner')
                                     for event in events))
                self.assertIn('Verified this run: none.', output)

    def test_each_approval_precedes_its_mutation_and_readback(self):
        status, output, events = self.run_setup(self.settings_answers + [
            'prepare', 'start', 'owner', 'owner@example.invalid', 'Example Owner', 'create-owner'])
        self.assertEqual(status, 3, output)
        for mutation, confirmation in [('prepare', 'Type prepare'), ('start', 'Type start'),
                                       ('owner', 'Type create-owner')]:
            position = next(i for i, event in enumerate(events) if event[0] == mutation)
            self.assertEqual(events[position - 1][0], 'prompt')
            self.assertTrue(events[position - 1][1].startswith(confirmation))
        self.assertEqual([e[0] for e in events if e[0] in ('prepare', 'verify', 'start')],
                         ['prepare', 'verify', 'start'])

    def test_decline_or_eof_after_preparation_preserves_verified_preparation_only(self):
        for tail in [[], ['no']]:
            status, output, events = self.run_setup(self.settings_answers + ['prepare'] + tail)
            self.assertEqual(status, 3, output)
            self.assertEqual([e[0] for e in events if e[0] in ('prepare', 'verify', 'start', 'owner')],
                             ['prepare', 'verify'])
            self.assertIn('Verified this run: preparation/configuration/current secret generation.', output)

    def test_prerequisite_refusal_has_no_prompts_or_mutating_callbacks(self):
        from bootstrap import foundation
        for options in [{'preflight_status': 1}, {'preflight_status': 2},
                        {'dependencies_error': foundation.FoundationError('REPLACED-private-tool-error')},
                        {'terminal_available': False}, {'effective_uid': 1000}]:
            with self.subTest(options=options):
                status, output, events = self.run_setup([], **options)
                self.assertNotEqual(status, 0)
                self.assertFalse(any(e[0] in ('prompt', 'prepare', 'verify', 'start', 'owner')
                                     for e in events))
                self.assertNotIn('REPLACED-private-tool-error', output)

    def test_invalid_settings_are_not_echoed_and_have_no_effects(self):
        marker = 'REPLACED-private-input'
        for answers in [[marker, '10.71.0.0/24', '1000', '1000'],
                        ['192.168.50.10', marker, '1000', '1000'],
                        ['192.168.50.10', '10.71.0.0/24', marker]]:
            status, output, events = self.run_setup(answers)
            self.assertEqual(status, 1, output)
            self.assertNotIn(marker, output)
            self.assertFalse(any(e[0] in ('prepare', 'verify', 'start', 'owner') for e in events))

    def test_conflict_or_failed_preparation_readback_never_starts_services(self):
        from bootstrap import foundation
        for options in [{'prepare_error': foundation.FoundationError('REPLACED-private-conflict')},
                        {'verify_error': foundation.FoundationError('REPLACED-private-readback')}]:
            status, output, events = self.run_setup(self.settings_answers + ['prepare', 'start'], **options)
            self.assertEqual(status, 1, output)
            self.assertIn('Verified this run: none.', output)
            self.assertNotIn('REPLACED-private', output)
            self.assertFalse(any(e[0] in ('start', 'owner') for e in events))

    def test_owner_failure_or_decline_does_not_claim_owner_verified(self):
        for tail, options, expected in [([], {}, 3), (['no'], {}, 3), (['create-owner'], {'owner_status': 1}, 1)]:
            status, output, events = self.run_setup(self.settings_answers + [
                'prepare', 'start', 'owner', 'owner@example.invalid', 'Example Owner'] + tail, **options)
            self.assertEqual(status, expected, output)
            self.assertNotIn('; first Owner account/', output)
            self.assertEqual(sum(e[0] == 'owner' for e in events), int(bool(options)))

    def test_missing_known_tool_names_actionable_refusal_before_any_mutation(self):
        from bootstrap import foundation
        status, output, events = self.run_setup([], dependencies_error=foundation.FoundationError(
            'reviewed dependency unavailable: git'))
        self.assertEqual(status, 1)
        self.assertIn('Missing installed dependency: git', output)
        self.assertIn('reviewed acquisition', output)
        self.assertFalse(any(e[0] in ('prompt', 'prepare', 'start', 'owner') for e in events))

    def test_unrecognized_start_errors_are_never_echoed_or_inferred_verified(self):
        from bootstrap import foundation
        status, output, events = self.run_setup(self.settings_answers + ['prepare', 'start'],
                                                start_error=foundation.FoundationError('REPLACED-private-runtime-error'))
        self.assertEqual(status, 1, output)
        self.assertNotIn('REPLACED-private-runtime-error', output)
        self.assertIn('Verified this run: preparation/configuration/current secret generation.', output)


class InstallCliTests(unittest.TestCase):
    def invoke(self, *arguments):
        return subprocess.run(
            [sys.executable, '-B', '-m', 'bootstrap.install', *arguments],
            cwd=ROOT, env={**os.environ, 'PYTHONDONTWRITEBYTECODE': '1'},
            capture_output=True, text=True, timeout=10,
        )

    def test_plan_describes_basic_manual_account_handoff_not_automatic_commissioning(self):
        result = subprocess.run([sys.executable, '-B', '-m', 'bootstrap.install', '--plan'],
                                cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0)
        self.assertIn('account setup PENDING', result.stdout)
        self.assertNotIn('approvals can perform fresh private boards', result.stdout)

    def test_help_explains_plan_only_boundary(self):
        result = self.invoke('--help')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('--plan', result.stdout)
        self.assertIn('--setup', result.stdout)
        self.assertIn('--policy', result.stdout)
        self.assertIn('plan-only', result.stdout)
        self.assertIn('no host inspection', result.stdout)
        self.assertIn('not implemented', result.stdout)
        self.assertIn('application account setup remains manual', result.stdout)
        self.assertIn('LLDAP -> Caddy -> Authelia -> Arcane -> Homarr', result.stdout)
        for prerequisite in ['Ubuntu Server 24.04', 'Docker Engine', 'Docker Compose', 'SOPS', 'age']:
            self.assertIn(prerequisite, result.stdout)
        self.assertEqual(result.stderr, '')

    def test_plan_lists_dependency_order_and_unverified_prerequisites(self):
        result = self.invoke('--plan')
        self.assertEqual(result.returncode, 0, result.stderr)
        ordered = ['1. LLDAP', '2. Caddy', '3. Authelia', '4. Arcane', '5. Homarr']
        positions = [result.stdout.index(item) for item in ordered]
        self.assertEqual(positions, sorted(positions))
        for text in (
            'plan-only', 'Preflight: NOT RUN', 'Ubuntu Server 24.04', 'x86-64',
            'Docker Engine', 'Docker Compose', 'SOPS', 'age', 'DNS', 'time',
            '80/443', '127.0.0.1:17170', '/srv/wildstone',
            'python3 -m bootstrap.preflight --policy', 'not qualification authority',
            'platform/identity/compose.yaml', 'platform/caddy/compose.yaml',
            'platform/arcane/compose.yaml', 'platform/homarr/compose.yaml',
            'separate local administrator', 'Recovery: incomplete',
            'manifest-owned Homarr HTTPS route', 'manifest-owned Arcane HTTPS route',
            'native credentials', 'not installed',
        ):
            self.assertIn(text, result.stdout)
        self.assertEqual(result.stderr, '')
    def test_invalid_or_missing_inputs_refuse_without_echoing_values(self):
        marker = 'REPLACED-private-input'
        for arguments in [(), ('--apply',), ('--yes',), ('--pl',),
                          ('--setup', '--plan'), ('--set',),
                          ('--plan', '--policy', marker),
                          ('--setup', '--policy', '/qualified-policy.json', '--password', marker),
                          ('--plan', '--owner-password', marker),
                          ('--plan=' + marker,), ('--plan', marker)]:
            with self.subTest(arguments=arguments):
                result = self.invoke(*arguments)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, '')
                self.assertNotIn(marker, result.stderr)
                self.assertNotIn('Traceback', result.stderr)

    def test_plan_and_refusal_do_not_probe_or_mutate_host(self):
        from bootstrap import install
        from bootstrap import preflight
        for arguments in [['--plan'], [], ['--plan', '--apply']]:
            with self.subTest(arguments=arguments), contextlib.ExitStack() as stack:
                guards = [stack.enter_context(mock.patch(target, side_effect=AssertionError(target)))
                          for target in ['builtins.open', 'os.open', 'os.mkdir',
                                         'subprocess.run', 'subprocess.Popen',
                                         'socket.socket']]
                probe = stack.enter_context(mock.patch.object(
                    preflight, 'run_preflight', side_effect=AssertionError('host probe')))
                stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
                stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
                try:
                    result = install.main(arguments)
                except SystemExit as error:
                    result = error.code
                self.assertEqual(result, 0 if arguments == ['--plan'] else 2)
                for guard in [*guards, probe]:
                    guard.assert_not_called()
