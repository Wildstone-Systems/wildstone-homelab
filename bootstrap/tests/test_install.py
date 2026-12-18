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


class GuidedSetupTests(unittest.TestCase):
    """Fake callbacks only: never invoke Docker, packages or real preparation."""

    def run_setup(self, answers, *, prepare_error=None, start_error=None, owner_status=0,
                  preflight_status=0, dependencies_error=None, verify_error=None,
                  terminal_available=True, effective_uid=0):
        from bootstrap import install, foundation, preflight
        events = []
        output = io.StringIO()
        terminal = io.StringIO()
        terminal.isatty = lambda: terminal_available
        output.isatty = lambda: terminal_available
        answers = iter(answers)

        def prompt(label):
            events.append(('prompt', label))
            try:
                return next(answers)
            except StopIteration:
                raise EOFError from None

        def inspect(argv, *, stdout, stderr):
            events.append(('preflight', tuple(argv)))
            stdout.write('{"result":"pass","findings":[]}')
            return preflight_status

        def dependencies():
            events.append(('dependencies',))
            if dependencies_error:
                raise dependencies_error

        def verify(settings):
            events.append(('verify', settings))
            if verify_error:
                raise verify_error

        def prepare(settings, *, approval):
            events.append(('prepare', settings, approval))
            if prepare_error:
                raise prepare_error
            return {'status': 'configured'}

        def start(settings, *, approval):
            events.append(('start', settings, approval))
            if start_error:
                raise start_error
            return {'status': 'identity-routing-started'}

        def owner(settings, **kwargs):
            events.append(('owner', settings, kwargs))
            return owner_status

        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch('sys.stdin', terminal))
            stack.enter_context(contextlib.redirect_stdout(output))
            stack.enter_context(contextlib.redirect_stderr(output))
            stack.enter_context(mock.patch('builtins.input', side_effect=prompt))
            stack.enter_context(mock.patch('os.geteuid', return_value=effective_uid))
            stack.enter_context(mock.patch.object(preflight, 'main', side_effect=inspect))
            stack.enter_context(mock.patch.object(foundation.Runtime, 'check_dependencies',
                                                  side_effect=dependencies))
            stack.enter_context(mock.patch.object(foundation, 'prepare', side_effect=prepare))
            stack.enter_context(mock.patch.object(foundation, 'verify',
                                                  side_effect=verify))
            stack.enter_context(mock.patch.object(foundation, 'start', side_effect=start))
            stack.enter_context(mock.patch.object(foundation, 'first_owner', side_effect=owner))
            # Any escaped runtime callback is a test failure, not a host operation.
            for target in ('subprocess.Popen', 'os.open', 'os.mkdir', 'os.chown', 'socket.socket'):
                stack.enter_context(mock.patch(target, side_effect=AssertionError(target)))
            stack.enter_context(mock.patch('subprocess.run', side_effect=AssertionError('real subprocess')))
            try:
                status = install.main(['--setup', '--policy', '/qualified-policy.json'])
            except SystemExit as error:
                status = error.code
        return status, output.getvalue(), events

    def test_approved_setup_uses_real_api_seams_in_order_with_readback(self):
        from bootstrap import foundation
        status, output, events = self.run_setup([
            '192.168.50.10', '10.71.0.0/24', '1000', '1000',
            'prepare', 'start', 'owner', 'owner@example.invalid', 'Example Owner', 'create-owner',
        ])
        self.assertEqual(status, 3, output)  # bounded success, full install incomplete
        stages = [event[0] for event in events if event[0] != 'prompt']
        self.assertEqual(stages, ['preflight', 'dependencies', 'prepare', 'verify', 'start', 'owner'])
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

    def test_help_explains_plan_only_boundary(self):
        result = self.invoke('--help')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('--plan', result.stdout)
        self.assertIn('--setup', result.stdout)
        self.assertIn('--policy', result.stdout)
        self.assertIn('plan-only', result.stdout)
        self.assertIn('no host inspection', result.stdout)
        self.assertIn('not implemented', result.stdout)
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
            'https://wildstone.home.arpa', 'not installed',
        ):
            self.assertIn(text, result.stdout)
        self.assertEqual(result.stderr, '')
    def test_invalid_or_missing_inputs_refuse_without_echoing_values(self):
        marker = 'REPLACED-private-input'
        for arguments in [(), ('--apply',), ('--yes',), ('--pl',),
                          ('--setup',), ('--setup', '--plan'), ('--set',),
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
