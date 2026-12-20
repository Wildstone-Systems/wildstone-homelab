"""Offline harness contracts; never starts QEMU or contacts Docker."""
import hashlib
import importlib.util
import io
import os
from pathlib import Path
import tarfile
import tempfile
import unittest


def guest_module():
    path = Path(__file__).with_name('installer_guest.py')
    spec = importlib.util.spec_from_file_location('installer_guest', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ArchiveTests(unittest.TestCase):
    def test_guest_archive_body_read_is_bounded_before_extraction(self):
        from unittest.mock import patch, Mock
        module = guest_module()
        stream = Mock()
        stream.__enter__ = Mock(return_value=stream)
        stream.__exit__ = Mock(return_value=False)
        stream.read.return_value = b'x' * (module.MAX_ARCHIVE + 1)
        path = Mock()
        path.open.return_value = stream
        with patch.object(module, 'Path', return_value=path), \
                patch.object(module, 'extract_release') as extract, \
                patch.object(module, 'write_private', side_effect=AssertionError('unbounded input reached state write')):
            with self.assertRaises(ValueError):
                module.setup('0' * 64)
        stream.read.assert_called_once_with(module.MAX_ARCHIVE + 1)
        path.read_bytes.assert_not_called()
        extract.assert_not_called()

    def test_verified_bytes_only_and_unsafe_members_refused(self):
        module = guest_module()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ('release/bootstrap/install.py', '../escape', '/absolute', 'release/link'):
                buffer = io.BytesIO()
                with tarfile.open(fileobj=buffer, mode='w:gz') as archive:
                    member = tarfile.TarInfo(name)
                    if name.endswith('/link'):
                        member.type = tarfile.SYMTYPE
                        member.linkname = '/etc/passwd'
                    else:
                        member.size = 1
                    archive.addfile(member, io.BytesIO(b'x'))
                raw = buffer.getvalue()
                target = root / ('out' + str(len(list(root.iterdir()))))
                if name == 'release/bootstrap/install.py':
                    result = module.extract_release(raw, hashlib.sha256(raw).hexdigest(), target)
                    self.assertEqual((result / 'bootstrap/install.py').read_bytes(), b'x')
                else:
                    with self.assertRaises(ValueError):
                        module.extract_release(raw, hashlib.sha256(raw).hexdigest(), target)
                    self.assertFalse(target.exists())
            with self.assertRaises(ValueError):
                module.extract_release(raw, '0' * 64, root / 'mismatch')
            self.assertFalse((root / 'mismatch').exists())


class TerminalTests(unittest.TestCase):
    def test_private_controlling_tty_with_nonzero_size_and_no_secret_capture(self):
        import secrets
        import sys
        module = guest_module()
        secret = secrets.token_urlsafe(24)
        script = ('import os,termios,fcntl,struct; '
                  't=open("/dev/tty","r"); '
                  'assert struct.unpack("HHHH",fcntl.ioctl(t,termios.TIOCGWINSZ,b"\\0"*8))[:2]==(40,160); '
                  'a=termios.tcgetattr(t); a[3]&=~termios.ECHO; termios.tcsetattr(t,termios.TCSANOW,a); '
                  'print("Owner password: ",end="",flush=True); '
                  'assert len(t.readline().strip())>20; print("private-proof")')
        driver = module.ApprovalDriver(secret, readback=True)
        result = module.private_terminal([sys.executable, '-c', script], driver, timeout=5)
        self.assertEqual(result['returncode'], 0)
        self.assertIn('owner-password', result['events'])
        self.assertNotIn(secret, repr(result))
        self.assertTrue(result['markers']['private-proof'])

    def test_private_terminal_exports_only_closed_failure_diagnostics(self):
        import sys
        module = guest_module()
        script = ('print("Arcane incomplete at: trusted HTTPS local-auth handoff. inspect privately");'
                  'print("REPLACED-private-error-detail")')
        result = module.private_terminal([sys.executable, '-c', script],
                                        module.ApprovalDriver('REPLACED-private-input', readback=True), timeout=5)
        self.assertEqual(result['diagnostics'], ['Arcane incomplete at: trusted HTTPS local-auth handoff.'])
        self.assertNotIn('REPLACED-private-error-detail', repr(result))

    def test_private_terminal_deadline_kills_and_reaps_owned_child(self):
        import sys
        module = guest_module()
        with tempfile.TemporaryDirectory() as tmp:
            pid_file = Path(tmp) / 'child-pid'
            script = ('import os,time;from pathlib import Path;'
                      'Path(' + repr(str(pid_file)) + ').write_text(str(os.getpid()));time.sleep(30)')
            with self.assertRaisesRegex(ValueError, 'deadline'):
                module.private_terminal([sys.executable, '-c', script],
                                        module.ApprovalDriver('REPLACED-private', readback=True), timeout=1)
            child = int(pid_file.read_text())
            with self.assertRaises(ProcessLookupError):
                os.kill(child, 0)
            with self.assertRaises(ChildProcessError):
                os.waitpid(child, os.WNOHANG)

    def test_friendly_setup_prompts_are_exact_one_shot_not_generic_yes(self):
        import sys
        module = guest_module()
        driver = module.ApprovalDriver()
        prompts = ('Install these prerequisites with root authority (yes/no)? ',
                   'Install this foundation (yes/no)? ')
        for prompt in prompts:
            self.assertEqual(driver.answer(prompt), 'yes')
            with self.assertRaises(ValueError):
                driver.answer(prompt)
        with self.assertRaises(ValueError):
            driver.answer('Install something else (yes/no)? ')
        result = module.private_terminal([sys.executable, '-c',
            'import time; print("Install Caddy on the private LAN: 192.168.50.10", flush=True); time.sleep(0.1); '
            'assert input(' + repr(prompts[0]) + ') == "yes"; '
            'print(); assert input(' + repr(prompts[1]) + ') == "yes"'],
            module.ApprovalDriver(), timeout=5)
        self.assertEqual(result['returncode'], 0)
        self.assertEqual(result['events'], ['prerequisites', 'deployment'])

    def test_approval_is_exact_one_shot_and_unknown_prompt_fails_closed(self):
        module = guest_module()
        driver = module.ApprovalDriver('REPLACED-runtime-only')
        operation = hashlib.sha256(b'operation').hexdigest()
        self.assertEqual(driver.answer('Type the exact prerequisite operation ID ' + operation + ' to approve: '), operation)
        with self.assertRaises(ValueError):
            driver.answer('Type the exact prerequisite operation ID ' + operation + ' to approve: ')
        self.assertEqual(len(driver.approvals), 1)
        self.assertEqual(driver.answer('Type the exact image operation ID ' + operation + ' to approve: '), operation)
        self.assertEqual(driver.approvals[-1]['event'], 'images')
        with self.assertRaises(ValueError):
            driver.answer('Type erase-disk to approve: ')
        self.assertNotIn('REPLACED-runtime-only', repr(driver.events))


class AcceleratorTests(unittest.TestCase):
    def test_kvm_probe_refuses_missing_denied_wrong_api_and_create_refusal(self):
        from unittest.mock import patch
        from bootstrap.tests import real_installer_smoke as harness
        for failure in (FileNotFoundError(), PermissionError()):
            with self.subTest(failure=type(failure).__name__), \
                    patch.object(harness.os, 'open', side_effect=failure), \
                    patch.object(harness.os, 'close') as close:
                with self.assertRaisesRegex(ValueError, 'required KVM unavailable or unusable'):
                    harness.check_kvm()
                close.assert_not_called()
        for replies in ([11], [12, PermissionError()]):
            with self.subTest(replies=replies), \
                    patch.object(harness.os, 'open', return_value=40) as opened, \
                    patch('fcntl.ioctl', side_effect=replies) as ioctl, \
                    patch.object(harness.os, 'close') as close:
                with self.assertRaisesRegex(ValueError, 'required KVM unavailable or unusable'):
                    harness.check_kvm()
                opened.assert_called_once_with('/dev/kvm', os.O_RDWR | os.O_CLOEXEC)
                close.assert_called_once_with(40)
                self.assertEqual(ioctl.call_args_list[0].args, (40, 0xAE00, 0))

    def test_kvm_probe_proves_vm_creation_then_closes_both_descriptors(self):
        from unittest.mock import patch, call
        from bootstrap.tests import real_installer_smoke as harness
        with patch.object(harness.os, 'open', return_value=40), \
                patch('fcntl.ioctl', side_effect=[12, 41]) as ioctl, \
                patch.object(harness.os, 'close') as close:
            harness.check_kvm()
        self.assertEqual(ioctl.call_args_list, [call(40, 0xAE00, 0), call(40, 0xAE01, 0)])
        self.assertEqual(close.call_args_list, [call(41), call(40)])

    def test_required_kvm_refuses_before_archive_output_image_or_qemu_effects(self):
        from unittest.mock import patch
        from bootstrap.tests import real_installer_smoke as harness
        for open_error, replies in ((FileNotFoundError(), []), (PermissionError(), []),
                                    (None, [11]), (None, [12, PermissionError()])):
            with self.subTest(open_error=open_error, replies=replies), tempfile.TemporaryDirectory() as tmp:
                output = Path(tmp) / 'must-not-exist'
                with patch.dict(os.environ, TMPDIR=tmp, WILDSTONE_INSTALLER_VM='1'), \
                        patch.object(harness.os, 'open', side_effect=open_error, return_value=40), \
                        patch('fcntl.ioctl', side_effect=replies), \
                        patch.object(harness.os, 'close'), \
                        patch.object(harness, 'read_archive') as archive, \
                        patch.object(harness.vm, 'acquire_image') as acquire, \
                        patch.object(harness, 'prepare_disk') as disk, \
                        patch.object(harness.subprocess, 'Popen') as launch:
                    with self.assertRaisesRegex(ValueError, 'required KVM unavailable or unusable'):
                        harness.execute(output, archive=Path('unused'), checksum=Path('unused'), require_kvm=True)
                    for effect in (archive, acquire, disk, launch):
                        effect.assert_not_called()
                self.assertFalse(output.exists())

    def test_selected_accelerator_report_matches_only_launch_and_default_never_probes_kvm(self):
        from contextlib import ExitStack
        from unittest.mock import Mock, patch
        from bootstrap.tests import real_installer_smoke as harness
        import json
        for accelerator, launch_refused in (('tcg', False), ('kvm', False), ('kvm', True)):
            with self.subTest(accelerator=accelerator, launch_refused=launch_refused), \
                    tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
                root = Path(tmp)
                stack.enter_context(patch.dict(os.environ, TMPDIR=tmp, WILDSTONE_INSTALLER_VM='1'))
                probe = stack.enter_context(patch.object(harness, 'check_kvm'))
                stack.enter_context(patch.object(harness.os, 'statvfs', return_value=Mock(f_bavail=32, f_frsize=1024**3)))
                stack.enter_context(patch.object(harness.vm, 'acquire_image', return_value=Mock()))
                stack.enter_context(patch.object(harness, 'prepare_disk', side_effect=lambda lease,*args: lease.create_file('vm.qcow2')))
                def run(argv, **kwargs):
                    if argv[0] == 'ssh-keygen':
                        key = Path(argv[-1])
                        key.write_text('UNIT-ONLY-FAKE-SSH-KEY')
                        key.with_suffix('.pub').write_text('ssh-ed25519 ' + 'A'*32)
                    return json.dumps({'status': 'clean'}).encode()
                stack.enter_context(patch.object(harness.vm, 'run', side_effect=run))
                for name in ('pin_guest_host_key', 'wait_ssh', 'scp', 'stop_qemu'):
                    stack.enter_context(patch.object(harness.vm, name))
                process = Mock(pid=os.getpid())
                process.poll.return_value = 0
                launch = stack.enter_context(patch.object(harness.subprocess, 'Popen', return_value=process,
                    side_effect=OSError('REPLACED-private-kvm-start-error') if launch_refused else None))
                output = root / 'owned'
                report = harness.execute(output, baseline_only=True, require_kvm=(accelerator == 'kvm'))
                self.assertEqual(report['accelerator'], accelerator)
                self.assertEqual(json.loads((output / 'report.json').read_text())['accelerator'], accelerator)
                self.assertTrue(report['cleanup_verified'])
                self.assertEqual(report['status'], 'FAIL' if launch_refused else 'BASELINE-ONLY-NOT-ACCEPTANCE')
                self.assertEqual(launch.call_count, 1)
                command = launch.call_args.args[0]
                self.assertEqual(command[command.index('-machine') + 1], 'accel=' + accelerator + ',usb=off')
                self.assertEqual(command[command.index('-cpu') + 1], 'host' if accelerator == 'kvm' else 'max')
                self.assertEqual(probe.call_count, int(accelerator == 'kvm'))
                self.assertNotIn('REPLACED-private-kvm-start-error', repr(report))

    def test_cli_required_kvm_is_explicit_and_default_remains_tcg(self):
        from unittest.mock import patch
        from bootstrap.tests import real_installer_smoke as harness
        for flags, required in (([], False), (['--require-kvm'], True)):
            with self.subTest(required=required), \
                    patch('sys.argv', ['real_installer_smoke', '--baseline-only', '--output', 'unused', *flags]), \
                    patch.object(harness, 'execute', return_value={'status': 'BASELINE-ONLY-NOT-ACCEPTANCE'}) as execute, \
                    patch('sys.stdout', new_callable=io.StringIO):
                self.assertEqual(harness.main(), 0)
                self.assertEqual(execute.call_args.kwargs['require_kvm'], required)

    def test_required_kvm_command_has_host_cpu_and_no_fallback(self):
        from bootstrap.tests import real_installer_smoke as harness
        command = harness.qemu_command(10, 11, 22000, accelerator='kvm')
        self.assertEqual(command[command.index('-machine') + 1], 'accel=kvm,usb=off')
        self.assertEqual(command[command.index('-cpu') + 1], 'host')
        self.assertNotIn('tcg', ' '.join(command))
        self.assertEqual(command[command.index('-m') + 1], '3072')
        self.assertEqual(command[command.index('-smp') + 1], '1')


class HostBoundsTests(unittest.TestCase):
    def test_owned_resource_bounds_and_cloud_init_contains_no_installer_packages(self):
        import resource
        from bootstrap.tests import real_installer_smoke as harness
        from catalog.tests import real_audiobookshelf_reboot_smoke as vm
        before = vm.qemu_resource_limits()
        limits = harness.resource_limits()
        self.assertEqual(limits[resource.RLIMIT_FSIZE], (24 * 1024**3,) * 2)
        self.assertEqual(limits[resource.RLIMIT_CORE], (0, 0))
        self.assertEqual(limits[resource.RLIMIT_AS], (8 * 1024**3,) * 2)
        self.assertEqual(vm.qemu_resource_limits(), before)
        config = harness.cloud_config('ssh-ed25519 ' + 'A' * 32)
        self.assertNotIn('packages:', config)
        self.assertNotIn('runcmd:', config)
        self.assertIn('package_update: false', config)
        command = harness.qemu_command(10, 11, 22000)
        self.assertEqual(command[command.index('-m') + 1], '3072')
        self.assertEqual(command[command.index('-smp') + 1], '1')
        self.assertIn('hostfwd=tcp:127.0.0.1:22000-:22', ' '.join(command))

    def test_root_image_over_bound_or_wrong_format_never_creates_disk(self):
        from unittest.mock import Mock, patch
        from bootstrap.tests import real_installer_smoke as harness
        image, lease, budget = Mock(), Mock(), Mock()
        for metadata in ({'format': 'raw', 'virtual-size': 1024},
                         {'format': 'qcow2', 'virtual-size': harness.DISK_BYTES + 1},
                         {'format': 'qcow2', 'virtual-size': True}):
            with patch.object(harness.vm, '_qemu_image_info', return_value=metadata):
                with self.assertRaises(ValueError):
                    harness.prepare_disk(lease, image, budget)
            lease.create_file.assert_not_called()

    def test_linked_archive_inputs_are_refused(self):
        from bootstrap.tests import real_installer_smoke as harness
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            public = root / 'public'
            public.write_bytes(b'archive')
            linked = root / 'linked'
            linked.symlink_to(public)
            with self.assertRaises(ValueError):
                harness.public_bytes(linked, 1024)
            duplicate = root / 'duplicate'
            os.link(public, duplicate)
            with self.assertRaises(ValueError):
                harness.public_bytes(public, 1024)

    def test_archive_checksum_input_must_match_exact_original_filename(self):
        from bootstrap.tests import real_installer_smoke as harness
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / 'release.tar.gz'
            archive.write_bytes(b'public-artifact')
            digest = hashlib.sha256(archive.read_bytes()).hexdigest()
            checksum = root / 'release.sha256'
            checksum.write_text(digest + '  ' + archive.name + '\n')
            self.assertEqual(harness.read_archive(archive, checksum), (b'public-artifact', digest))
            checksum.write_text(digest + '  other.tar.gz\n')
            with self.assertRaises(ValueError):
                harness.read_archive(archive, checksum)
            checksum.write_text('0' * 64 + '  ' + archive.name + '\n')
            with self.assertRaises(ValueError):
                harness.read_archive(archive, checksum)


class ProofContractTests(unittest.TestCase):
    def test_homarr_diagnostic_times_exact_canonical_health_process(self):
        from unittest import mock
        module = guest_module()
        from bootstrap import foundation
        runtime = mock.Mock()
        runtime.compose.return_value = ('a' * 64).encode()
        entry = {'State': {'Running': True, 'Status': 'running', 'Health': {'Status': 'unhealthy', 'Log': []}},
                 'RestartCount': 0, 'Image': 'REPLACED-image', 'Config': {'Healthcheck': {'Timeout': 5000000000}}}
        runtime.run.return_value = __import__('json').dumps([entry]).encode()
        values = [{'endpoint': name, 'status': 200, 'healthy': True, 'http_elapsed_ms': 1} for name in ('live', 'ready')]
        def command(argv, **kwargs):
            return __import__('json').dumps(values).encode() if argv[:2] == ['docker', 'exec'] else b'REPLACED-private-log'
        with mock.patch.object(module, 'load_release', return_value=(Path(foundation.SOURCE), mock.Mock(Runtime=mock.Mock(return_value=runtime)), mock.Mock())), \
                mock.patch.object(module, 'SERVICES', {'homarr': 'homarr'}), \
                mock.patch.object(module, 'command', side_effect=command), mock.patch.object(module, 'trusted_health_diagnostic', return_value=[]):
            result = module.diagnose_foundation()['services']['homarr']
        self.assertTrue(result['canonical_health_process']['ok'])
        self.assertIn('elapsed_seconds', result['canonical_health_process'])
        self.assertNotIn('REPLACED-private-log', repr(result))
        self.assertTrue(any(call.args[0][:5] == ('docker', 'exec', 'a' * 64, 'node', '-e') for call in runtime.run.call_args_list))

    def test_homarr_diagnostic_discards_health_output_and_log_secrets(self):
        module = guest_module()
        marker = 'REPLACED-private-session-cipher'
        rows = [{'Start': '2026-01-01T00:00:00Z', 'End': '2026-01-01T00:00:05Z',
                 'ExitCode': -1, 'Output': 'Health check exceeded timeout: ' + marker}]
        result = module.health_evidence(rows)
        self.assertEqual(result, [{'exit_code': -1, 'elapsed_seconds': 5.0, 'timeout': True}])
        self.assertNotIn(marker, repr(result))
        logs = module.log_evidence(('permission denied ' + marker).encode())
        self.assertEqual(logs['permission denied'], 1)
        self.assertNotIn(marker, repr(logs))

    def test_arcane_reveal_is_explicitly_skipped_by_acceptance_driver(self):
        module = guest_module()
        driver = module.ApprovalDriver('REPLACED-private-owner')
        prompt = 'Type reveal to display the native initial Arcane credential here, or skip: '
        self.assertEqual(driver.answer(prompt), 'skip')
        self.assertEqual(driver.events, ['arcane-handoff'])
        self.assertNotIn('reveal', repr(driver.approvals))

    def test_proof_requires_each_real_health_and_authentication_readback(self):
        module = guest_module()
        proof = {'services': {name: True for name in ('lldap', 'caddy', 'authelia', 'arcane', 'homarr')},
                 'arcane_handoff': True, 'homarr_handoff': True, 'account_setup_pending': True, 'lldap_operator_access': True,
                 'boot_installed': True, 'dns': True, 'client_ca': True}
        module.validate_proof(proof)
        for name in proof['services']:
            broken = dict(proof, services=dict(proof['services'], **{name: False}))
            with self.assertRaises(ValueError):
                module.validate_proof(broken)
        for name in ('arcane_handoff', 'homarr_handoff', 'account_setup_pending', 'lldap_operator_access', 'boot_installed', 'dns', 'client_ca'):
            with self.assertRaises(ValueError):
                module.validate_proof(dict(proof, **{name: False}))


class CleanupTests(unittest.TestCase):
    def test_early_failure_redacts_exception_and_cleans_only_owned_runtime(self):
        from unittest.mock import patch
        from bootstrap.tests import real_installer_smoke as harness
        with tempfile.TemporaryDirectory() as tmp:
            scratch = Path(tmp)
            unrelated = scratch / 'unrelated'
            unrelated.write_text('preserve')
            with patch.dict(os.environ, TMPDIR=tmp, WILDSTONE_INSTALLER_VM='1'):
                with patch.object(harness.vm, 'acquire_image', side_effect=RuntimeError('REPLACED-secret-error')):
                    report = harness.execute(scratch / 'own', baseline_only=True)
            self.assertEqual(report['status'], 'FAIL')
            self.assertTrue(report['cleanup_verified'])
            self.assertEqual(unrelated.read_text(), 'preserve')
            self.assertNotIn('REPLACED-secret-error', repr(report))

    def test_late_readback_failure_is_preserved_before_owned_cleanup(self):
        from unittest.mock import Mock, patch
        from bootstrap.tests import real_installer_smoke as harness
        import json
        events=[]
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            artifact=root/'unit-only-mocked.tar.gz'
            artifact.write_bytes(b'unit-only-mocked-archive-not-real-acceptance')
            checksum=root/'unit-only-mocked.sha256'
            checksum.write_text(hashlib.sha256(artifact.read_bytes()).hexdigest()+'  '+artifact.name+'\n')
            process=Mock(pid=os.getpid())
            retired=[False]
            process.poll.side_effect=lambda:0 if retired[0] else None
            def stop(*args):
                events.append('cleanup')
                retired[0]=True
            def run(argv,**kwargs):
                if argv[0]=='ssh-keygen':
                    key=Path(argv[-1]);key.write_text('UNIT-ONLY-FAKE-SSH-KEY')
                    key.with_suffix('.pub').write_text('ssh-ed25519 '+'A'*32)
                command=argv[-1]
                if '--mode baseline' in command:return json.dumps({'status':'clean'}).encode()
                if '--mode setup' in command:return json.dumps({'status':'ready-for-readback'}).encode()
                if '--mode readback' in command:return json.dumps({'status':'FAIL','stage':'unit-fixture'}).encode()
                return b''
            with patch.dict(os.environ,TMPDIR=tmp,WILDSTONE_INSTALLER_VM='1'), \
                    patch.object(harness.vm,'acquire_image',return_value=Mock()), \
                    patch.object(harness,'prepare_disk',side_effect=lambda lease,*args:lease.create_file('vm.qcow2')), \
                    patch.object(harness.vm,'run',side_effect=run), \
                    patch.object(harness.vm,'pin_guest_host_key'),patch.object(harness.vm,'wait_ssh'), \
                    patch.object(harness.vm,'scp'),patch.object(harness.vm,'stop_qemu',side_effect=stop), \
                    patch.object(harness.subprocess,'Popen',return_value=process):
                report=harness.execute(root/'owned',archive=artifact,checksum=checksum,
                                       failure_hook=lambda **state:events.append('preserved'))
            self.assertEqual(events,['preserved','cleanup'])
            self.assertEqual(report['status'],'FAIL')
            self.assertTrue(report['cleanup_verified'])

    def test_existing_or_outside_scratch_output_is_refused_before_image_acquisition(self):
        from unittest.mock import patch
        from bootstrap.tests import real_installer_smoke as harness
        with tempfile.TemporaryDirectory() as tmp:
            scratch = Path(tmp)
            existing = scratch / 'existing'
            existing.mkdir()
            with patch.dict(os.environ, TMPDIR=tmp, WILDSTONE_INSTALLER_VM='1'):
                with patch.object(harness.vm, 'acquire_image') as acquire:
                    for target in (existing, scratch.parent / 'not-owned'):
                        with self.assertRaises((ValueError, FileExistsError)):
                            harness.execute(target, baseline_only=True)
                    acquire.assert_not_called()


class DiagnosticTests(unittest.TestCase):
    def test_missing_image_diagnostic_preserves_only_public_reference_error(self):
        module = guest_module()
        reference = 'example.invalid/service:v1@sha256:' + 'a' * 64
        message = 'Error response from daemon: No such image: ' + reference + '\n'
        self.assertEqual(module.public_image_error(message.encode(), reference), message.strip())
        self.assertEqual(module.public_image_error(b'Error response from daemon: REPLACED-private', reference), 'withheld')
        normalized = 'Error response from daemon: No such image: example.invalid/service@sha256:' + 'a' * 64
        self.assertEqual(module.public_image_error(normalized.encode(), reference), normalized)


class PrerequisiteDiagnosticTests(unittest.TestCase):
    def test_failure_categories_never_export_arbitrary_exception_text(self):
        module = guest_module()
        self.assertEqual(module.prerequisite_error_code(RuntimeError('operation changed; review fresh plan')),
                         'operation changed; review fresh plan')
        self.assertEqual(module.prerequisite_error_code(RuntimeError('REPLACED-private-detail')), 'RuntimeError')


class ArcaneDiagnosticTests(unittest.TestCase):
    def test_http_evidence_contains_status_and_authority_not_session_secrets(self):
        module = guest_module()
        token = 'REPLACED-private-token'
        raw = __import__('json').dumps({'success': True, 'data': {
            'success': True, 'status': 'authenticated', 'token': token,
            'password': 'REPLACED-private-password'}}).encode()
        result = module.arcane_response_evidence('/api/auth/login', raw)
        self.assertEqual(result, {'success': True, 'data_success': True,
                                 'auth_status': 'authenticated', 'token_present': True})
        self.assertNotIn(token, repr(result))
        self.assertNotIn('REPLACED-private-password', repr(result))
        result = module.arcane_response_evidence('/api/auth/me', b'{"data":{"username":"wildstone-operator","isGlobalAdmin":true,"permissionsByEnv":{"global":[]}}}')
        self.assertTrue(result['global_admin'])
        self.assertTrue(result['global_permissions_list'])


class ArcaneLoginBudgetRegressionTests(unittest.TestCase):
    def test_bcrypt_login_read_budget_does_not_relax_connect_tls_or_other_reads(self):
        from unittest import mock
        from bootstrap import foundation as f
        import json
        with tempfile.TemporaryDirectory() as tmp:
            settings=f.Settings(Path(tmp),'10.0.2.15','172.29.240.0/24',1000,1000)
            budgets=[]
            wrapped=mock.Mock()
            wrapped.budget=10
            def settimeout(value):
                wrapped.budget=value
                budgets.append(value)
            wrapped.settimeout.side_effect=settimeout
            responses=[{'settings':[{'key':'oidcEnabled','value':False}]},
                       {'success':True,'data':{'success':True,'status':'authenticated'}},
                       {'data':{'username':'wildstone-operator','isGlobalAdmin':True,'permissionsByEnv':{'global':[]}}}]
            connections=[]
            def connection(*args,**kwargs):
                self.assertEqual(kwargs['timeout'],10)
                index=len(connections)
                item=mock.Mock()
                def getresponse():
                    if index==1 and wrapped.budget<30:
                        raise TimeoutError('simulated slow password verification')
                    response=mock.Mock(status=200)
                    response.read.return_value=json.dumps(responses[index]).encode()
                    response.getheaders.return_value=[('Set-Cookie','__Host-token=REPLACED-session; Secure; HttpOnly; Path=/')] if index==1 else []
                    return response
                item.getresponse.side_effect=getresponse
                connections.append(item)
                return item
            with mock.patch.object(f.ssl,'create_default_context') as context, \
                    mock.patch.object(f.socket,'create_connection') as connect, \
                    mock.patch.object(f.http.client,'HTTPSConnection',side_effect=connection):
                context.return_value.wrap_socket.return_value=wrapped
                try:
                    result=f.Runtime().probe_arcane(settings, password='REPLACED-private-test-password')
                except f.FoundationError:
                    result={'admin_verified':False}
            self.assertEqual(result,{'admin_verified':True})
            self.assertEqual(budgets,[10,30,10])
            self.assertEqual([call.kwargs['timeout'] for call in connect.call_args_list],[10,10,10])
            self.assertEqual(len(connections),3)


class ArcaneHealthBudgetRegressionTests(unittest.TestCase):
    def test_outer_deadline_allows_cli_startup_but_http_health_stays_two_seconds(self):
        compose = (Path(__file__).resolve().parents[2] / 'platform/arcane/compose.yaml').read_text()
        health = compose.split('    healthcheck:\n', 1)[1].split('    environment:\n', 1)[0]
        self.assertIn('["CMD", "./arcane", "health", "--timeout", "2s"]', health)
        self.assertIn('      timeout: 15s\n', health)
        self.assertIn('      interval: 10s\n', health)
        self.assertIn('      retries: 5\n', health)
        self.assertIn('      start_period: 15s\n', health)


class ActualImageRefusalRegressionTests(unittest.TestCase):
    def test_docker_observed_missing_error_omits_docker_io_but_argv_stays_exact(self):
        from bootstrap import foundation_images
        from subprocess import CompletedProcess
        reference = ('docker.io/authelia/authelia:4.39.28@sha256:'
                     'a9931f4443882fcc43bc368bffd40b51ff1867045d46c8dc2e87fb2b03a32178')
        calls = []
        class Runtime:
            def run(self, argv, *, timeout):
                calls.append(argv)
                return CompletedProcess(argv, 1, b'[]\n', (
                    'Error response from daemon: No such image: ' + reference.removeprefix('docker.io/') + '\n').encode())
        self.assertIs(foundation_images._present(Runtime(), reference), False)
        self.assertEqual(calls, [('docker', 'image', 'inspect', reference)])

    def test_unrelated_missing_image_or_permission_error_is_never_absence(self):
        from bootstrap import foundation_images
        from subprocess import CompletedProcess
        reference = 'docker.io/example/service:v1@sha256:' + 'a' * 64
        class Runtime:
            def __init__(self, message):
                self.message = message
            def run(self, argv, *, timeout):
                return CompletedProcess(argv, 1, b'[]\n', self.message)
        for message in (b'permission denied', b'Cannot connect to the Docker daemon',
                        ('Error response from daemon: No such image: other/service:v1@sha256:' + 'a' * 64).encode()):
            with self.assertRaises(foundation_images.Error):
                foundation_images._present(Runtime(message), reference)


if __name__ == '__main__':
    unittest.main()
