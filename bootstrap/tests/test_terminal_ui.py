"""Presentation only: disposable streams and an actual heartbeat thread."""
import io
import threading
import unittest
from unittest import mock

from bootstrap import terminal_ui


class PresenterTests(unittest.TestCase):
    def test_welcome_spacing_wrapping_and_control_sanitizing(self):
        for width in (80, 36, 18):
            output = io.StringIO()
            ui = terminal_ui.Terminal(output, width=width)
            ui.welcome()
            ui.section('Detected settings')
            ui.summary(['LAN: 192.168.50.10\x1b[31m\runsafe', 'Storage: ' + 'data ' * 30])
            text = output.getvalue()
            self.assertIn('WILDSTONE', text)
            self.assertIn('\n\n', text)
            self.assertNotIn('\x1b', text)
            self.assertNotIn('\r', text)
            self.assertTrue(all(len(line) <= width for line in text.splitlines()), text)

    def test_grouped_deployment_review_has_rules_spacing_and_hanging_bullets(self):
        from bootstrap import foundation
        settings = foundation.Settings(foundation.Path('/opt/wildstone-fixture'),
                                       '192.168.50.10', '10.71.0.0/24', 10001, 10001)
        naming = foundation.naming_handoff(settings)
        for width in (80, 40):
            output = io.StringIO()
            ui = terminal_ui.Terminal(output, width=width)
            ui.welcome()
            ui.deployment_summary('192.168.50.10', '10.71.0.0/24', 10001, 10001, 5,
                                  **naming)
            text = output.getvalue()
            lines = text.splitlines()
            self.assertTrue(lines[1].startswith('+') and lines[1].endswith('+'), text)
            self.assertIn('|', next(line for line in lines if 'WILDSTONE' in line))
            titles = ('Your server', 'Approved changes', 'Safety and remaining setup')
            positions = [lines.index(title) for title in titles]
            self.assertEqual(positions, sorted(positions))
            for position in positions:
                self.assertEqual(lines[position - 1], '')
                self.assertEqual(lines[position + 1], '-' * width)
            for fact in ('LAN: 192.168.50.10', 'Routing: 10.71.0.0/24', 'Storage: /srv/wildstone'):
                self.assertIn(fact, text)
            # Every wrapped bullet continuation hangs by exactly two spaces;
            # multiline items are separated from the next item by a blank line.
            start = positions[1] + 2
            end = positions[2]
            bullets = '\n'.join(lines[start:end]).strip().split('\n\n')
            self.assertGreaterEqual(len(bullets), 4)
            wrapped = 0
            for bullet in bullets:
                parts = bullet.splitlines()
                self.assertTrue(parts[0].startswith('- '), bullet)
                if len(parts) > 1:
                    wrapped += 1
                    self.assertTrue(all(line.startswith('  ') and not line.startswith('   ')
                                        for line in parts[1:]), bullet)
            self.assertGreater(wrapped, 0)
            self.assertTrue(all(len(line) <= width for line in lines), text)
            flat = ' '.join(text.split())
            for disclosure in ('/var/lib/wildstone', '/run/wildstone', '10001:10001',
                               'encrypted technical credentials', 'private installation receipt',
                               'Authelia digest helper', 'digest-pinned linux/amd64',
                               'host-root-equivalent Docker', 'failed gate blocks Docker',
                               'No reboot or Docker restart', 'never repaired or adopted',
                               'No personal accounts', 'verified client CA trust', 'cold-boot'):
                self.assertIn(disclosure, flat)

    def test_preview_is_offline_no_inspection_no_writes_and_exclusive(self):
        from bootstrap import install, preflight, foundation, prerequisites
        output = io.StringIO()
        with mock.patch('builtins.open', side_effect=AssertionError('file IO')), \
             mock.patch('os.open', side_effect=AssertionError('file IO')), \
             mock.patch('os.geteuid', side_effect=AssertionError('root inspection')), \
             mock.patch('subprocess.run', side_effect=AssertionError('process')), \
             mock.patch('subprocess.Popen', side_effect=AssertionError('process')), \
             mock.patch('socket.socket', side_effect=AssertionError('network')), \
             mock.patch.object(preflight, 'run_preflight', side_effect=AssertionError('preflight')), \
             mock.patch.object(prerequisites, 'default_policy', side_effect=AssertionError('policy')), \
             mock.patch.object(foundation, 'Runtime', side_effect=AssertionError('runtime')), \
             mock.patch('builtins.input', side_effect=AssertionError('consent')), \
             mock.patch('sys.stdout', output):
            self.assertEqual(install.main(['--preview']), 0)
        text = output.getvalue()
        self.assertIn('UI preview — no installation', text)
        self.assertIn('SIMULATED', text)
        self.assertIn('no approval', text)
        self.assertIn('http://192.168.50.10/', text)
        self.assertIn('DNS and client trust are separate pending work', ' '.join(text.split()))
        self.assertIn('https://wildstone.home.arpa', text)
        self.assertIn('https://arcane.wildstone.home.arpa', text)
        self.assertIn('host-record=wildstone.home.arpa,192.168.50.10', text)
        self.assertIn('Next, on your clients', text)
        for args in (['--preview', '--setup'], ['--preview', '--plan'],
                     ['--preview', '--policy', 'PRIVATE'], ['--preview', '--details']):
            with mock.patch('sys.stderr', io.StringIO()), self.assertRaises(SystemExit) as error:
                install.main(args)
            self.assertEqual(error.exception.code, 2)

    def test_manifest_inventory_drives_preview_review_and_handoff_without_default_name_leaks(self):
        from bootstrap import foundation
        manifest = foundation.routes.Manifest(1, 'internal', (
            foundation.routes.Route('auth', 'login.fixture.test', 'wildstone-auth:9091'),
            foundation.routes.Route('homarr', 'home.fixture.test', 'household-hub:7575'),
            foundation.routes.Route('arcane', 'containers.fixture.test', 'wildstone-arcane:3552'),
        ))
        settings = foundation.Settings(foundation.Path('/opt/wildstone-fixture'),
                                       '192.168.50.10', '10.71.0.0/24', 10001, 10001)
        with mock.patch.object(foundation, '_route_manifest', return_value=manifest):
            naming = foundation.naming_handoff(settings)
            outputs = []
            preview = io.StringIO()
            with mock.patch('sys.stdout', preview):
                terminal_ui.Terminal(interval=10).preview()
            outputs.append(preview.getvalue())
            review = io.StringIO()
            terminal_ui.Terminal(review).deployment_summary(
                settings.ingress, settings.routing_subnet, settings.uid, settings.gid, 0,
                origins=naming['origins'], dns_records=naming['dns_records'])
            outputs.append(review.getvalue())
            handoff = io.StringIO()
            terminal_ui.Terminal(handoff).success(
                ['fixture deployment'], ingress=settings.ingress,
                origins=naming['origins'], dns_records=naming['dns_records'])
            outputs.append(handoff.getvalue())
        for output in outputs:
            self.assertIn('https://home.fixture.test', output)
            self.assertIn('https://containers.fixture.test', output)
            self.assertIn('host-record=login.fixture.test,192.168.50.10', output)
            self.assertNotIn('wildstone.home.arpa', output)

    def test_named_terminal_renderers_require_manifest_derived_inventory(self):
        ui = terminal_ui.Terminal(io.StringIO())
        with self.assertRaises(TypeError):
            ui.deployment_summary('192.168.50.10', '10.71.0.0/24', 10001, 10001, 0)
        with self.assertRaises(TypeError):
            ui.handoff('192.168.50.10')

    def test_command_preserves_copyable_line_without_accepting_terminal_controls(self):
        output = io.StringIO(); ui = terminal_ui.Terminal(output, width=24)
        command = 'ssh -N -L 17170:127.0.0.1:17170 SSH_USER@192.168.50.10'
        ui.command(command + '\x1b\r')
        self.assertIn(command, output.getvalue())
        self.assertNotIn('\x1b', output.getvalue())
        self.assertNotIn('\r', output.getvalue())

    def test_actual_cli_preview_in_narrow_pty_and_plain_pipe(self):
        import errno
        import fcntl
        import os
        import pty
        import select
        import struct
        import subprocess
        import sys
        import termios
        from pathlib import Path
        command = [sys.executable, '-B', '-m', 'bootstrap.install', '--preview']
        environment = {**os.environ, 'TERM': 'xterm', 'NO_COLOR': '', 'COLUMNS': '40'}
        root = Path(__file__).resolve().parents[2]
        plain = subprocess.run(command, cwd=root, env=environment, capture_output=True,
                               text=True, timeout=10, check=True)
        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack('HHHH', 30, 40, 0, 0))
        process = None
        try:
            process = subprocess.Popen(command, cwd=root, env=environment, stdin=subprocess.DEVNULL,
                                       stdout=slave, stderr=slave)
            os.close(slave); slave = None
            chunks = []
            while select.select([master], [], [], 5)[0]:
                try:
                    chunk = os.read(master, 65536)
                except OSError as error:
                    if error.errno == errno.EIO:
                        break
                    raise
                if not chunk:
                    break
                chunks.append(chunk)
            self.assertEqual(process.wait(timeout=5), 0)
            tty = b''.join(chunks).decode().replace('\r\n', '\n')
            for text in (tty, plain.stdout):
                self.assertIn('WILDSTONE', text)
                self.assertIn('SIMULATED', text)
                self.assertIn('1s elapsed; still working', ' '.join(text.split()))
                self.assertNotIn('\x1b', text)
                self.assertTrue(all(len(line) <= 40 for line in text.splitlines()))
            self.assertEqual(tty, plain.stdout)
        finally:
            if slave is not None:
                os.close(slave)
            os.close(master)
            if process is not None and process.poll() is None:
                process.kill(); process.wait()

    def test_color_only_on_capable_tty(self):
        for tty, env, expected in ((False, {'TERM': 'xterm'}, False),
                                   (True, {'TERM': 'dumb'}, False),
                                   (True, {'TERM': 'xterm', 'NO_COLOR': ''}, False),
                                   (True, {'TERM': 'xterm'}, True)):
            output = io.StringIO(); output.isatty = lambda: tty
            ui = terminal_ui.Terminal(output, env=env)
            ui.welcome()
            self.assertEqual('\x1b[' in output.getvalue(), expected)

    def test_real_thread_heartbeat_is_elapsed_not_percent_and_joined(self):
        output = io.StringIO()
        beat = threading.Event()
        class Observed(io.StringIO):
            def write(self, value):
                result = super().write(value)
                if 'still working' in value:
                    beat.set()
                return result
        output = Observed()
        clock = mock.Mock(return_value=123)
        ui = terminal_ui.Terminal(output, interval=0.01, clock=clock)
        with ui.stage('Waiting for verified services') as stage:
            clock.return_value = 135
            self.assertIn('Waiting for verified services', output.getvalue())
            self.assertNotIn('Done', output.getvalue())
            self.assertTrue(beat.wait(1))
            self.assertTrue(stage.thread.is_alive())
        self.assertFalse(stage.thread.is_alive())
        self.assertIn('12s elapsed; still working', output.getvalue())
        self.assertIn('Done:', output.getvalue())
        self.assertNotIn('%', output.getvalue())

    def test_reporting_loss_preserves_stage_exception_and_joins_heartbeat(self):
        for stream_error in (BrokenPipeError, ValueError):
            for original in (RuntimeError('REPLACED-private'), KeyboardInterrupt('REPLACED-private'),
                             EOFError('REPLACED-private')):
                class Lost(io.StringIO):
                    def write(self, value):
                        if 'Stopped:' in value:
                            raise stream_error('REPLACED-output')
                        return super().write(value)
                ui = terminal_ui.Terminal(Lost(), interval=0.01)
                try:
                    with ui.stage('Actual bounded operation') as stage:
                        raise original
                except BaseException as caught:
                    self.assertIs(caught, original)
                else:
                    self.fail('execution error swallowed')
                self.assertFalse(stage.thread.is_alive())

    def test_preview_output_loss_is_nonzero_without_escaping_traceback(self):
        from bootstrap import install
        for error in (BrokenPipeError, ValueError):
            class Lost(io.StringIO):
                def write(self, value):
                    raise error('REPLACED-private-output-error')
            with mock.patch('sys.stdout', Lost()), mock.patch('sys.stderr', io.StringIO()) as errors:
                self.assertEqual(install.main(['--preview']), 1)
                self.assertEqual(errors.getvalue(), '')

    def test_failure_interrupt_eof_join_and_preserve_exception_without_private_details(self):
        for error in (RuntimeError('PRIVATE'), KeyboardInterrupt('PRIVATE'), EOFError('PRIVATE')):
            output = io.StringIO(); ui = terminal_ui.Terminal(output, interval=0.01)
            with self.assertRaises(type(error)):
                with ui.stage('Preparing verified state') as stage:
                    raise error
            self.assertFalse(stage.thread.is_alive())
            self.assertEqual(ui.failed_stage, 'Preparing verified state')
            self.assertIn('Stopped:', output.getvalue())
            self.assertNotIn('PRIVATE', output.getvalue())
            self.assertNotIn('Done:', output.getvalue())

    def test_success_failure_handoff_does_not_infer_readiness(self):
        output = io.StringIO(); ui = terminal_ui.Terminal(output)
        ui.failure('Identity startup', ['configuration verified'])
        self.assertIn('Identity startup', output.getvalue())
        self.assertIn('configuration verified', output.getvalue())
        self.assertIn('Preserve', output.getvalue())
        self.assertNotIn('BASIC-DEPLOYMENT-READY', output.getvalue())
        ui.success(['five services verified'])
        self.assertIn('account setup PENDING', output.getvalue())
        self.assertIn('restore', output.getvalue())

    def test_handoff_separates_deployment_dns_trust_setup_and_remote_gates(self):
        from bootstrap import foundation
        settings = foundation.Settings(foundation.Path('/opt/wildstone-fixture'),
                                       '192.168.50.10', '10.71.0.0/24', 10001, 10001)
        naming = foundation.naming_handoff(settings)
        output = io.StringIO(); ui = terminal_ui.Terminal(output)
        ui.success(['five-service deployment health verified'], ingress='192.168.50.10', **naming)
        text = ' '.join(output.getvalue().split())
        for fact in ('Deployment health: verified', 'Client DNS: pending',
                     'Client CA trust: pending', 'Personal setup: pending',
                     'Remote access: not configured'):
            self.assertIn(fact, text)
        self.assertNotIn('https://192.168.50.10/', text)
        self.assertNotIn(':8443', text)


if __name__ == '__main__':
    unittest.main()
