"""Minimal setup tracer: only fake adapters, all process/socket writes forbidden."""
import contextlib
import copy
import io
import unittest
from unittest import mock
from bootstrap import install, foundation, foundation_images, boot_install, network_discovery
from bootstrap.tests import test_install as cli_fixture
from bootstrap.tests.test_network_discovery import facts


class MinimalTests(unittest.TestCase):
    def test_branded_stages_surround_verified_calls_and_stop_before_prompts(self):
        import threading
        from bootstrap import terminal_ui
        real_stage = terminal_ui.Terminal.stage
        active = []
        @contextlib.contextmanager
        def stage(ui, name):
            active.append(name)
            try:
                with real_stage(ui, name):
                    yield
            finally:
                active.pop()
        def check_prompt(label):
            self.assertFalse(active, (label, active))
            self.assertFalse(any(t.name == 'wildstone-heartbeat' for t in threading.enumerate()))
            return 'yes'
        with mock.patch.object(terminal_ui.Terminal, 'stage', stage), \
             mock.patch('bootstrap.setup_approval.Approval.confirm', autospec=True,
                        side_effect=lambda approval: setattr(approval, 'approved', check_prompt('consent') == 'yes') or True):
            status, output, events = self.run_setup(['yes'])
        self.assertEqual(status, 0, output)
        self.assertIn('WILDSTONE', output)
        for name in (terminal_ui.IDENTITY_STAGE, terminal_ui.ARCANE_STAGE,
                     terminal_ui.HOMARR_STAGE, terminal_ui.PREPARE_STAGE):
            self.assertIn('Working: ' + name, ' '.join(output.split()))
        started = next(e for e in events if e[0] == 'start_arcane')
        self.assertIn('Working: ' + terminal_ui.ARCANE_STAGE, ' '.join(started[3].split()))
        self.assertNotIn('Done: ' + terminal_ui.ARCANE_STAGE, ' '.join(started[3].split()))
        self.assertFalse(any(t.name == 'wildstone-heartbeat' for t in threading.enumerate()))
        self.assertIn('Next, on your clients', output)
        self.assertIn('http://192.168.50.10/', output)
        self.assertNotIn('Point all three LAN DNS', output)
        self.assertIn('Account and application setup remain separate', ' '.join(output.split()))

    def test_failed_readback_has_no_done_or_ready_and_no_private_error(self):
        from bootstrap import terminal_ui
        marker = 'REPLACED-private-value'
        status, output, events = self.run_setup(['yes'], arcane_error=foundation.FoundationError(marker))
        self.assertEqual(status, 1)
        flat = ' '.join(output.split())
        self.assertIn('Stopped: ' + terminal_ui.ARCANE_STAGE, flat)
        self.assertNotIn('Done: ' + terminal_ui.ARCANE_STAGE, flat)
        self.assertNotIn('BASIC-DEPLOYMENT-READY', output)
        self.assertNotIn(marker, output)
        self.assertIn('preparation/configuration/current secret generation', flat)
        self.assertIn('Preserve existing state', flat)
        self.boot.assert_not_called()

    def test_setup_output_loss_preserves_failure_cancel_and_final_result(self):
        import threading
        for stream_error in (BrokenPipeError, ValueError):
            for where in ('write', 'flush'):
                for outcome, trigger, expected in (
                        ('failure', 'Stopped:', 1),
                        ('failure', 'Setup refused or incomplete', 1),
                        ('failure', 'Verified this run:', 1),
                        ('interrupt', 'Stopped:', 3),
                        ('interrupt', 'Input cancelled', 3),
                        ('eof', 'Input cancelled', 3),
                        ('interrupt', 'Setup stopped', 3),
                        ('success', 'BASIC-DEPLOYMENT-READY', 0)):
                    with self.subTest(error=stream_error, where=where, outcome=outcome, trigger=trigger):
                        class Lost(io.StringIO):
                            broken = False
                            def write(self, value):
                                if trigger in value:
                                    self.broken = True
                                if self.broken and where == 'write':
                                    raise stream_error('REPLACED-private-output-error')
                                return super().write(value)
                            def flush(self):
                                if self.broken:
                                    raise stream_error('REPLACED-private-output-error')
                                return super().flush()
                        output = Lost()
                        errors = {'failure': foundation.FoundationError('REPLACED-private-operation-error'),
                                  'interrupt': KeyboardInterrupt('REPLACED-private-operation-error'),
                                  'eof': EOFError('REPLACED-private-operation-error'), 'success': None}
                        status, text, events = self.run_setup(['yes'], arcane_error=errors[outcome],
                                                               output_stream=output)
                        self.assertEqual(status, expected)
                        self.assertTrue(output.broken, 'fixture did not reach selected loss boundary')
                        self.assertFalse(any(t.name == 'wildstone-heartbeat' for t in threading.enumerate()))
                        self.assertEqual(sum(e[0] == 'start_arcane' for e in events), 1)
                        if outcome != 'success':
                            self.assertNotIn('BASIC-DEPLOYMENT-READY', text)
                            self.boot.assert_not_called()
                        self.assertNotIn('REPLACED-private', text)
                        self.assertNotIn('Traceback', text)

    def test_lost_approval_display_refuses_before_consent_or_mutation(self):
        class Lost(io.StringIO):
            def write(self, value):
                if 'Your server' in value:
                    raise BrokenPipeError('REPLACED-output')
                return super().write(value)
        status, output, events = self.run_setup(['yes'], output_stream=Lost())
        self.assertEqual(status, 1)
        self.assertFalse(any(e[0] in ('prompt', 'prepare', 'start', 'start_arcane') for e in events))
        self.boot.assert_not_called()

    def test_lost_welcome_refuses_without_escaping_output_error(self):
        class Lost(io.StringIO):
            def write(self, value):
                raise ValueError('REPLACED-private-output-error')
        status, output, events = self.run_setup(['yes'], output_stream=Lost())
        self.assertEqual(status, 1)
        self.assertEqual(events, [])
        self.boot.assert_not_called()

    def test_unverified_boot_has_no_completed_stage(self):
        from bootstrap import terminal_ui
        status, output, events = self.run_setup(['yes'], boot_result=False)
        self.assertEqual(status, 3)
        self.assertNotIn('Done: ' + terminal_ui.BOOT_STAGE, ' '.join(output.split()))
        self.assertNotIn('BASIC-DEPLOYMENT-READY', output)

    def test_existing_preparation_is_verified_before_consent_and_not_recaptured(self):
        from bootstrap import setup_approval
        settings = network_discovery.select(facts())
        generation = {'approval': 'REPLACED-existing-generation'}
        with mock.patch.object(foundation, 'plan', return_value={'approval': 'REPLACED-plan'}), \
             mock.patch.object(foundation_images, 'plan', return_value={'missing': []}), \
             mock.patch.object(boot_install, 'plan', return_value={'approval': 'REPLACED-boot'}), \
             mock.patch.object(foundation, 'arcane_plan', return_value=generation) as verify, \
             mock.patch.object(network_discovery, 'inspect', return_value=facts()), \
             mock.patch('builtins.input', return_value='yes') as prompt, \
             contextlib.redirect_stdout(io.StringIO()):
            receipt = mock.Mock(return_value=b'REPLACED-receipt')
            approval = setup_approval.Approval(foundation.SOURCE, settings, facts(),
                                              existing=True, receipt=receipt)
            verify.assert_called_once()
            approval.confirm()
            self.assertIn('continue', prompt.call_args.args[0])
            approval.before_prepare()
            approval.prepared()
            approval.before_start()
            generation['approval'] = 'REPLACED-changed'
            with self.assertRaises(foundation.FoundationError):
                approval.prepared()

    def test_existing_receipt_drift_refuses_before_next_stage(self):
        from bootstrap import setup_approval
        settings = network_discovery.select(facts())
        with mock.patch.object(foundation, 'plan', return_value={'approval': 'REPLACED-plan'}), \
             mock.patch.object(foundation_images, 'plan', return_value={'missing': []}), \
             mock.patch.object(boot_install, 'plan', return_value={'approval': 'REPLACED-boot'}), \
             mock.patch.object(foundation, 'arcane_plan', return_value={'approval': 'REPLACED-generation'}), \
             mock.patch('builtins.input', return_value='yes'), contextlib.redirect_stdout(io.StringIO()):
            receipt = mock.Mock(return_value=b'REPLACED-receipt')
            approval = setup_approval.Approval(foundation.SOURCE, settings, facts(), existing=True, receipt=receipt)
            approval.confirm()
            receipt.return_value += b'\n'
            with self.assertRaises(foundation.FoundationError):
                approval.acquire_images()

    def test_helper_preparation_to_before_start_with_real_network_guards(self):
        from bootstrap.tests.test_network_discovery import helper_facts, started_facts, link_local
        before = helper_facts()
        prepared = copy.deepcopy(before)
        prepared['addresses'][1]['addr_info'].append(link_local())
        started = started_facts()
        started['networks'].extend(prepared['networks'])
        started['addresses'].extend(prepared['addresses'][1:])
        started['routes'].extend(prepared['routes'][2:])
        for item in started['addresses'][1:3]:
            item['addr_info'].append(link_local())
        status, output, events = self.run_setup(['yes'], real_network_checks=True,
            network_values=[before] * 3 + [prepared, started, started, started])
        self.assertEqual(status, 0, output)
        self.assertIn('BASIC-DEPLOYMENT-READY', output)
        self.assertTrue(any(event[0] == 'start' for event in events))

    def run_setup(self, answers, *, network_values=None, real_network_checks=False, missing=False, pull_error=None, boot_result=True, **kwargs):
        available = {'status': 'homarr-available-unonboarded', 'route': 'https://wildstone.home.arpa',
                     **{field: False for field in ('dashboard_ready', 'user_authenticated',
                        'onboarding_verified', 'client_dns_verified', 'client_trust_verified', 'reboot_qualified')}}
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(network_discovery, 'inspect', return_value=facts(), side_effect=network_values))
            if not real_network_checks:
                stack.enter_context(mock.patch.object(network_discovery, 'after_start', side_effect=lambda snapshot, settings: snapshot))
            stack.enter_context(mock.patch.object(boot_install, 'plan', return_value={'approval': 'REPLACED-boot'}))
            stack.enter_context(mock.patch.object(foundation_images, 'plan', return_value={
                'approval': 'REPLACED-images', 'missing': ['REPLACED-image'] if missing else [], 'images': ['REPLACED-image']}))
            self.pull = stack.enter_context(mock.patch.object(foundation_images, 'acquire', side_effect=pull_error, return_value={'status': 'verified'}))
            stack.enter_context(mock.patch.object(install, '_service_ownership'))
            self.boot = stack.enter_context(mock.patch.object(install, '_install_boot', return_value=boot_result))
            stack.enter_context(mock.patch.object(foundation.routes, 'load_manifest', return_value=mock.Mock(
                routes=[mock.Mock(host=host) for host in ('wildstone.home.arpa',
                    'auth.wildstone.home.arpa', 'arcane.wildstone.home.arpa')])))
            return cli_fixture.GuidedSetupTests().run_setup(answers, commission=False,
                homarr_callbacks={'homarr_plan': lambda s: {'approval': 'REPLACED-homarr'},
                                  'start_homarr': lambda *a, **kw: available}, **kwargs)

    def test_setup_crosses_identity_and_arcane_endpoint_churn_with_real_network_guards(self):
        from bootstrap.tests.test_network_discovery import started_facts, endpoint
        identity = started_facts()
        arcane = copy.deepcopy(identity)
        arcane['addresses'].append(endpoint('veth-arcane', 'a'))
        status, output, events = self.run_setup(['yes'], real_network_checks=True,
            network_values=[facts()] * 4 + [identity, identity, arcane])
        self.assertEqual(status, 0, output)
        self.assertIn('BASIC-DEPLOYMENT-READY', output)
        self.assertTrue(any(event[0] == 'start_arcane' for event in events))
        self.boot.assert_called_once()

    def test_real_network_drift_blocks_identity_or_homarr_continuation(self):
        from bootstrap.tests.test_network_discovery import started_facts
        identity = started_facts()
        for boundary in (4, 6):
            observations = [facts()] * 4 + [identity, identity, copy.deepcopy(identity)]
            observations[boundary] = copy.deepcopy(observations[boundary])
            observations[boundary]['routes'].append({'dst': '192.0.2.0/24', 'dev': 'rt-endpoint'})
            with self.subTest(boundary=boundary):
                status, output, events = self.run_setup(['yes'], real_network_checks=True,
                    network_values=observations)
                self.assertEqual(status, 1, output)
                self.assertNotIn('BASIC-DEPLOYMENT-READY', output)
                self.assertEqual(any(event[0] == 'start_arcane' for event in events), boundary == 6)
                self.boot.assert_not_called()

    def test_prerequisite_approval_is_friendly_and_inventory_is_details_only(self):
        from bootstrap import prerequisites as p
        from types import SimpleNamespace
        proposed = p.Plan('/', 'absent', (), (), (('docker-ce', 'REPLACED-version'),),
                          ('docker-ce=REPLACED-version',), (), (), 'REPLACED-profile', ())
        output = io.StringIO()
        with mock.patch.object(p, 'prepare', return_value=proposed), \
             mock.patch.object(p, 'execute', return_value=SimpleNamespace(status='ready')) as execute, \
             mock.patch('builtins.input', return_value='yes') as prompt, contextlib.redirect_stdout(output):
            self.assertEqual(install._acquire_prerequisites(p.default_policy()), 'acquired')
        execute.assert_called_once_with(proposed, p.default_policy(), approval=proposed.operation_id)
        self.assertNotIn(proposed.operation_id, prompt.call_args.args[0])
        self.assertIn('yes/no', prompt.call_args.args[0])
        self.assertNotIn('REPLACED-profile', output.getvalue())
        self.assertNotIn('REPLACED-version', output.getvalue())
        self.assertIn('--details', output.getvalue())

    def test_boot_continuation_uses_approved_plan_without_another_prompt(self):
        plan = {'approval': 'REPLACED-boot'}
        with mock.patch.object(boot_install, 'plan', return_value=plan), \
             mock.patch.object(boot_install, 'install', return_value={
                 'status': 'boot-gate-installed-enabled-not-cold-boot-qualified'}) as apply, \
             mock.patch('builtins.input', side_effect=AssertionError('extra prompt')), \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertTrue(install._install_boot(foundation.SOURCE, foundation.Path('/'), approved=plan))
        self.assertEqual(apply.call_args.kwargs['approval'], plan['approval'])

    def test_changed_plan_cannot_inherit_consent_even_if_adapter_reuses_mapping(self):
        from bootstrap import setup_approval
        settings = network_discovery.select(facts())
        preparation = {'approval': 'REPLACED-original'}
        with mock.patch.object(foundation, 'plan', return_value=preparation), \
             mock.patch.object(foundation_images, 'plan', return_value={'missing': []}), \
             mock.patch.object(boot_install, 'plan', return_value={'approval': 'REPLACED-boot'}), \
             mock.patch('builtins.input', return_value='yes'), contextlib.redirect_stdout(io.StringIO()):
            approval = setup_approval.Approval(foundation.SOURCE, settings, facts())
            self.assertTrue(approval.confirm())
            preparation['approval'] = 'REPLACED-changed'
            with self.assertRaises(foundation.FoundationError):
                approval.check()

    def test_fresh_host_has_two_friendly_approvals_and_acquired_host_only_one(self):
        from bootstrap import prerequisites as p
        from types import SimpleNamespace
        proposed = p.Plan('/', 'absent', (), (), (('docker-ce', 'REPLACED-version'),),
                          ('docker-ce=REPLACED-version',), (), (), 'REPLACED-profile', ())
        real_acquire = install._acquire_prerequisites
        with mock.patch.object(p, 'prepare', return_value=proposed), \
             mock.patch.object(p, 'execute', return_value=SimpleNamespace(status='ready')) as execute:
            status, output, events = self.run_setup(['yes', 'yes'], missing=True,
                                                   prerequisites_callback=real_acquire)
        self.assertEqual(status, 0, output)
        self.assertEqual(sum(e[0] == 'prompt' for e in events), 2)
        self.assertEqual(execute.call_args.kwargs['approval'], proposed.operation_id)
        self.assertEqual(self.pull.call_args.kwargs['approval'], 'REPLACED-images')
        self.assertIn('prerequisite acquisition/post-readback', output)
        # User's preserved VM has already acquired packages/tools: no reacquisition.
        status, output, events = self.run_setup(['yes'])
        self.assertEqual(status, 0, output)
        self.assertEqual(sum(e[0] == 'prompt' for e in events), 1)

    def test_missing_prerequisite_prompt_eof_is_zero_installed_effects(self):
        from bootstrap import prerequisites as p
        proposed = p.Plan('/', 'absent', (), (), (('docker-ce', 'REPLACED-version'),),
                          ('docker-ce=REPLACED-version',), (), (), 'REPLACED-profile', ())
        real_acquire = install._acquire_prerequisites
        with mock.patch.object(p, 'prepare', return_value=proposed), mock.patch.object(p, 'execute') as execute:
            status, output, events = self.run_setup([], prerequisites_callback=real_acquire)
        self.assertEqual(status, 0, output)
        execute.assert_not_called()
        self.assertFalse(any(e[0] in ('prepare', 'start') for e in events))

    def test_decline_and_cancellation_never_pull_prepare_or_boot(self):
        for answers in ([], ['no'], [''], ['prepare']):
            with self.subTest(answers=answers):
                status, output, events = self.run_setup(answers, missing=True)
                self.assertEqual(status, 0, output)
                self.pull.assert_not_called()
                self.boot.assert_not_called()
                self.assertFalse(any(event[0] in ('prepare', 'start', 'start_arcane') for event in events))
        status, output, events = self.run_setup(['no'], prerequisites_callback=lambda policy: 'acquired')
        self.assertEqual(status, 3)
        self.assertIn('prerequisite acquisition/post-readback', output)
        self.assertNotIn('no changes made', output)

    def test_root_terminal_preflight_and_discovery_refusals_have_no_mutations(self):
        for options in ({'effective_uid': 1000}, {'terminal_available': False},
                        {'preflight_status': 1}, {'network_values': [network_discovery.Error('No active private LAN default-route address could be proven.')]}):
            with self.subTest(options=options):
                status, output, events = self.run_setup(['yes'], **options)
                self.assertNotEqual(status, 0)
                self.assertFalse(any(event[0] == 'prompt' for event in events))
                self.assertFalse(any(event[0] in ('prepare', 'start') for event in events))
                self.pull.assert_not_called()

    def test_stale_network_before_download_preparation_or_start_stops_continuation(self):
        changed = facts()
        changed['routes'].append({'dst': '10.71.0.0/24', 'dev': 'tun0'})
        for boundary in range(1, 4):
            with self.subTest(boundary=boundary):
                status, output, events = self.run_setup(['yes'], missing=True,
                    network_values=[facts()] * boundary + [changed])
                self.assertEqual(status, 1, output)
                self.assertEqual(sum(e[0] == 'prompt' for e in events), 1)
                self.assertFalse(any(e[0] == 'start' for e in events))
                self.assertEqual(any(e[0] == 'prepare' for e in events), boundary == 3)
                self.assertIn('Network facts changed', output)

    def test_partial_image_acquisition_reports_verified_work_without_preparation(self):
        error = foundation_images.Error('REPLACED-private', acquired=('REPLACED-image',), attempted=('REPLACED-image',))
        status, output, events = self.run_setup(['yes'], missing=True, pull_error=error)
        self.assertEqual(status, 1)
        self.assertIn('acquired image digest/platform readback: REPLACED-image', output)
        self.assertNotIn('REPLACED-private', output)
        self.assertFalse(any(event[0] == 'prepare' for event in events))
        self.assertIn('cached images/layers', output)

    def test_prepared_custody_and_generated_ca_drift_never_receive_fresh_tokens(self):
        from bootstrap import setup_approval
        settings = network_discovery.select(facts())
        for field in ('custody', 'trust', 'bundle'):
            arcane = {'approval': 'REPLACED-generation'}
            homarr = {'approval': 'REPLACED-trust'}
            boot = {'approval': 'REPLACED-boot'}
            with mock.patch.object(foundation, 'plan', return_value={'approval': 'REPLACED-plan'}), \
                 mock.patch.object(foundation_images, 'plan', return_value={'missing': []}), \
                 mock.patch.object(boot_install, 'plan', return_value=boot), \
                 mock.patch.object(foundation, 'arcane_plan', return_value=arcane), \
                 mock.patch.object(foundation, 'homarr_plan', return_value=homarr), \
                 mock.patch.object(network_discovery, 'after_start', return_value=facts()), \
                 mock.patch.object(network_discovery, 'inspect', return_value=facts()), \
                 mock.patch('builtins.input', return_value='yes'), contextlib.redirect_stdout(io.StringIO()):
                approval = setup_approval.Approval(foundation.SOURCE, settings, facts())
                approval.confirm()
                approval.prepared()
                approval.identity_started()
                {'custody': arcane, 'trust': homarr, 'bundle': boot}[field]['approval'] = 'REPLACED-drift'
                with self.assertRaises(foundation.FoundationError):
                    approval.service('homarr')

    def test_later_services_revalidate_post_start_network_before_adapter_approval(self):
        from bootstrap import setup_approval
        settings = network_discovery.select(facts())
        with mock.patch.object(foundation, 'plan', return_value={'approval': 'REPLACED-plan'}), \
             mock.patch.object(foundation_images, 'plan', return_value={'missing': []}), \
             mock.patch.object(boot_install, 'plan', return_value={'approval': 'REPLACED-boot'}), \
             mock.patch.object(foundation, 'arcane_plan', return_value={'approval': 'REPLACED-generation'}), \
             mock.patch.object(foundation, 'homarr_plan', return_value={'approval': 'REPLACED-trust'}), \
             mock.patch.object(network_discovery, 'after_start', return_value=facts()), \
             mock.patch.object(network_discovery, 'revalidate', side_effect=network_discovery.Error('changed')), \
             mock.patch('builtins.input', return_value='yes'), contextlib.redirect_stdout(io.StringIO()):
            approval = setup_approval.Approval(foundation.SOURCE, settings, facts())
            approval.confirm()
            approval.prepared()
            approval.identity_started()
            for name in ('arcane', 'homarr'):
                with self.assertRaises(network_discovery.Error):
                    approval.service(name)

    def test_reviewed_numeric_service_identity_cannot_grant_existing_os_accounts_access(self):
        import pwd, grp
        for user_collision, group_collision in ((False, False), (True, False), (False, True)):
            with contextlib.redirect_stdout(io.StringIO()), mock.patch.object(pwd, 'getpwuid', side_effect=None if user_collision else KeyError,
                                   return_value=object()), \
                 mock.patch.object(grp, 'getgrgid', side_effect=None if group_collision else KeyError,
                                   return_value=object()):
                if user_collision or group_collision:
                    with self.assertRaisesRegex(foundation.FoundationError, 'identity collision'):
                        install._service_ownership(network_discovery.select(facts()))
                else:
                    install._service_ownership(network_discovery.select(facts()))

    def test_one_friendly_deployment_approval_without_numeric_or_hash_prompts(self):
        status, output, events = self.run_setup(['yes'])
        self.assertEqual(status, 0, output)
        prompts = [event[1] for event in events if event[0] == 'prompt']
        self.assertEqual(len(prompts), 1, prompts)
        self.assertIn('yes/no', prompts[0])
        self.assertIn('BASIC-DEPLOYMENT-READY', output)
        settings = next(event[1] for event in events if event[0] == 'prepare')
        self.assertEqual((settings.ingress, settings.routing_subnet, settings.uid, settings.gid),
                         ('192.168.50.10', '10.71.0.0/24', 10001, 10001))
        self.assertFalse(any(event[0] == 'owner' for event in events))
        for text in ('Caddy', 'LLDAP', 'Authelia', 'Arcane', 'Homarr', '/srv/wildstone',
                     'root', 'Docker', 'boot', '10001'):
            self.assertIn(text, output)


if __name__ == '__main__':
    unittest.main()
