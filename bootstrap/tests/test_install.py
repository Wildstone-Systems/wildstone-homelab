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
