"""Development packaging only: no host probes, Docker, VM or package operations."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import tarfile
import subprocess
import sys
import textwrap
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
BUILDER = ROOT / 'bootstrap/build_release.py'
PAYLOAD = {
    'LICENSE', 'bootstrap/PACKAGING.md', 'bootstrap/OPERATOR.md', 'bootstrap/__init__.py',
    'bootstrap/install.py', 'bootstrap/preflight.py', 'bootstrap/host_packages.py',
    'bootstrap/foundation.py', 'bootstrap/secret_custody.py',
    'bootstrap/network_discovery.py', 'bootstrap/setup_approval.py',
    'bootstrap/terminal_ui.py',
    'bootstrap/docker-signing-key.asc', 'bootstrap/docker-noble-amd64-qualification.json',
    'platform/caddy/routes.py', 'platform/caddy/compose.yaml',
    'platform/identity/first_owner.py', 'platform/identity/compose.yaml',
    'platform/identity/config/configuration.yml', 'platform/arcane/compose.yaml',
    'platform/homarr/compose.yaml', 'platform/homarr/onboarding.py',
    'platform/homarr/session.py', 'bootstrap/foundation_boot.py',
    'bootstrap/systemd/wildstone-foundation-secrets.service.in', 'bootstrap/BOOT.md',
    'bootstrap/boot_install.py', 'bootstrap/prerequisites.py', 'bootstrap/foundation_images.py',
    'bootstrap/ubuntu-24.04-amd64-policy.json', 'bootstrap/PREREQUISITES.md',
}


class BuildReleaseTests(unittest.TestCase):
    def builder(self):
        self.assertTrue(BUILDER.is_file(), 'development archive builder missing')
        spec = importlib.util.spec_from_file_location('development_builder', BUILDER)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_exact_manifest_checksums_and_byte_determinism(self):
        builder = self.builder()
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            first = builder.build(ROOT, base / 'first', '0.0.0-dev.1')
            second = builder.build(ROOT, base / 'second', '0.0.0-dev.1')
            self.assertEqual(first.read_bytes(), second.read_bytes())
            digest = hashlib.sha256(first.read_bytes()).hexdigest()
            self.assertEqual(first.with_name(first.name + '.sha256').read_text(),
                             digest + '  ' + first.name + '\n')
            with tarfile.open(first, 'r:gz') as archive:
                members = archive.getmembers()
                prefix = 'wildstone-development-0.0.0-dev.1/'
                self.assertEqual([m.name for m in members], sorted(m.name for m in members))
                content = {m.name.removeprefix(prefix): archive.extractfile(m).read() for m in members}
                self.assertEqual(set(content), PAYLOAD | {'MANIFEST.json', 'SHA256SUMS'})
                for member in members:
                    self.assertTrue(member.isfile())
                    self.assertEqual((member.uid, member.gid, member.mtime, member.mode), (0, 0, 0, 0o644))
                    self.assertEqual((member.uname, member.gname), ('', ''))
                manifest = json.loads(content['MANIFEST.json'])
                self.assertEqual(manifest['schema_version'], 1)
                self.assertEqual(manifest['version'], '0.0.0-dev.1')
                self.assertEqual(manifest['status'], 'development-only-not-a-qualified-installer')
                self.assertFalse(manifest['qualification']['full_install'])
                self.assertFalse(manifest['qualification']['preflight_default_available'])
                self.assertEqual(set(manifest['files']), PAYLOAD)
                for name in PAYLOAD:
                    self.assertEqual(content[name], (ROOT / name).read_bytes())
                    self.assertEqual(manifest['files'][name], {
                        'sha256': hashlib.sha256(content[name]).hexdigest(), 'size': len(content[name])})
                checksums = ''.join(hashlib.sha256(content[name]).hexdigest() + '  ' + name + '\n'
                                    for name in sorted(PAYLOAD | {'MANIFEST.json'}))
                self.assertEqual(content['SHA256SUMS'].decode(), checksums)

    def test_extracted_operator_handoff_references_shipped_basic_walkthrough(self):
        builder = self.builder()
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            artifact = builder.build(ROOT, base / 'build', '0.0.0-dev.1')
            with tarfile.open(artifact, 'r:gz') as archive:
                archive.extractall(base / 'extracted', filter='data')
            extracted = base / 'extracted/wildstone-development-0.0.0-dev.1'
            code = textwrap.dedent('''
                import sys
                sys.path.insert(0, '.')
                import ast, contextlib, io, re
                from pathlib import Path
                from types import SimpleNamespace
                from unittest import mock
                from bootstrap import install, foundation, preflight
                output = io.StringIO(); output.isatty = lambda: True
                terminal = io.StringIO(); terminal.isatty = lambda: True
                with contextlib.redirect_stdout(output), mock.patch('sys.stdin', terminal), \\
                     mock.patch('os.geteuid', return_value=0), \\
                     mock.patch.object(install, '_acquire_prerequisites', return_value=True), \\
                     mock.patch.object(preflight, 'run_preflight', return_value=SimpleNamespace(result='pass')), \\
                     mock.patch.object(foundation.Runtime, 'check_dependencies'), \\
                     mock.patch.object(install, '_identity_creation_allowed', return_value=True), \\
                     mock.patch('bootstrap.network_discovery.inspect', side_effect=EOFError), \\
                     mock.patch('builtins.input', side_effect=EOFError):
                    assert install.main(['--setup']) == 0
                # Include every final-summary branch, not just cancellation.
                source = Path('bootstrap/install.py').read_text()
                tree = ast.parse(source)
                setup = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == '_setup')
                final_text = output.getvalue()
                for node in ast.walk(setup):
                    if isinstance(node, ast.Try):
                        for statement in node.finalbody:
                            final_text += ' '.join(value.value for value in ast.walk(statement)
                                                  if isinstance(value, ast.Constant) and isinstance(value.value, str))
                references = set(re.findall(r'(?:bootstrap|platform|recovery)/[A-Za-z0-9_./-]+\\.md', final_text))
                assert references, output.getvalue()
                assert all(Path(name).is_file() for name in references), ('missing handoff docs', references)
                assert 'bootstrap/OPERATOR.md' in references, references
                operator = Path('bootstrap/OPERATOR.md').read_text()
                for text in ('--help', '--plan', '--setup', 'account setup PENDING',
                             '--details', '**yes**', 'numbered LAN', '10001:10001',
                             'SSH_USER', 'container', '127.0.0.1:17170', 'wildstone_owners',
                             'native', 'consent', '/dev/tty', 'wildstone-local-root.crt',
                             'off-host', 'rerun', 'refus'):
                    assert text in operator, ('missing operator contract', text)
                assert 'create-owner' not in operator and 'onboard-homarr' not in operator
                for target in re.findall(r'\\[[^]]+\\]\\(([^)]+)\\)', operator):
                    assert (Path('bootstrap') / target.split('#')[0]).is_file(), target
                boot = Path('bootstrap/BOOT.md').read_text()
                assert 'only after successful fresh' not in boot
                assert 'boot installation is required for basic completion' in boot
                print('extracted-operator-handoff: all referenced docs present; basic native-account walkthrough')
            ''')
            result = subprocess.run([sys.executable, '-I', '-B', '-c', code], cwd=extracted,
                                    env={'PATH': '', 'PYTHONPATH': str(ROOT), 'LANG': 'C'},
                                    capture_output=True, text=True, timeout=20)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('extracted-operator-handoff:', result.stdout)
        readme = (ROOT / 'bootstrap/README.md').read_text()
        self.assertIn('[operator runbook](OPERATOR.md)', readme)
        self.assertIn('Boot-gate installation is required for basic', readme)
        self.assertIn('Parked commissioning utilities (not the public `--setup` workflow)', readme)
        self.assertNotIn('boot installation is optional', readme)
        self.assertNotIn('only after successful onboarding', readme)
        self.assertNotIn('`create-owner`', readme)
        self.assertNotIn('`onboard-homarr`', readme)

    def test_output_overlap_existing_paths_and_invalid_versions_are_refused(self):
        builder = self.builder()
        import shutil
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            source = base / 'source'
            for name in PAYLOAD:
                target = source / name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(ROOT / name, target)
            sentinel = base / 'existing'
            sentinel.write_bytes(b'REPLACED-existing-output')
            existing_dir = base / 'existing-dir'
            existing_dir.mkdir()
            alias = base / 'alias'
            alias.symlink_to(base, target_is_directory=True)
            for output in (source, source / 'output', base, sentinel, existing_dir,
                           alias / 'output', base / 'missing-parent/output'):
                with self.subTest(output=output):
                    with self.assertRaises(ValueError):
                        builder.build(source, output, '0.0.0-dev.1')
            for version in ('', '1.0.0', '../escape', '0.0.0-dev/escape', '0.0.0-dev\n'):
                with self.subTest(version=version):
                    with self.assertRaises(ValueError):
                        builder.build(source, base / 'new', version)
                    self.assertFalse((base / 'new').exists())
            self.assertEqual(sentinel.read_bytes(), b'REPLACED-existing-output')
            self.assertFalse((source / 'output').exists())
            self.assertFalse((base / 'output').exists())


    def test_selected_symlinks_private_material_and_nonregular_files_are_refused(self):
        builder = self.builder()
        import shutil
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            for case in ('symlink', 'directory-symlink', 'hardlink', 'private-mode',
                         'private-key', 'age-identity', 'missing', 'directory', 'fifo'):
                with self.subTest(case=case):
                    source = base / case
                    for name in PAYLOAD:
                        target = source / name
                        target.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copyfile(ROOT / name, target)
                        target.chmod(0o644)
                    selected = source / 'bootstrap/docker-signing-key.asc'
                    if case == 'symlink':
                        selected.unlink()
                        selected.symlink_to(ROOT / 'bootstrap/docker-signing-key.asc')
                    elif case == 'directory-symlink':
                        original = source / 'platform/identity/config'
                        original.rename(source / 'moved-config')
                        original.symlink_to(source / 'moved-config', target_is_directory=True)
                    elif case == 'hardlink':
                        os.link(selected, source / 'unselected-link')
                    elif case == 'private-mode':
                        selected.chmod(0o600)
                    elif case == 'private-key':
                        selected.write_bytes(b'-----BEGIN ' + b'PRIVATE KEY-----\nREPLACED\n')
                    elif case == 'age-identity':
                        selected.write_bytes(b'AGE-' + b'SECRET-KEY-' + b'REPLACED\n')
                    elif case == 'missing':
                        selected.unlink()
                    elif case == 'fifo':
                        selected.unlink()
                        os.mkfifo(selected)
                    else:
                        selected.unlink()
                        selected.mkdir()
                    output = base / (case + '-output')
                    with self.assertRaises(ValueError):
                        builder.build(source, output, '0.0.0-dev.1')
                    self.assertFalse(output.exists())


    def test_extracted_cli_and_fake_foundation_resource_closure_without_checkout(self):
        builder = self.builder()
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            artifact = builder.build(ROOT, base / 'build', '0.0.0-dev.1')
            isolated = base / 'isolated'
            isolated.mkdir()
            with tarfile.open(artifact, 'r:gz') as archive:
                # All members are checked by the exact-manifest test; data filter
                # also makes this fixture extraction fail closed on unsafe paths.
                archive.extractall(isolated, filter='data')
            extracted = isolated / 'wildstone-development-0.0.0-dev.1'
            self.assertFalse(extracted.is_relative_to(ROOT))
            environment = {'PATH': '', 'HOME': str(base / 'unused-home'),
                           'PYTHONPATH': str(ROOT), 'LANG': 'C'}
            for flag in ('--help', '--plan', '--preview'):
                code = ("import runpy,sys; sys.path.insert(0,'.'); "
                        "sys.argv=['bootstrap.install'," + repr(flag) + "]; "
                        "runpy.run_module('bootstrap.install',run_name='__main__')")
                result = subprocess.run([sys.executable, '-I', '-B', '-c', code],
                                        cwd=extracted, env=environment, capture_output=True,
                                        text=True, timeout=20)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn('foundation', result.stdout.lower())
                self.assertEqual(result.stderr, '')
            code = textwrap.dedent('''
                import sys
                sys.path.insert(0, '.')
                import base64, hashlib, json, os, re, socket, subprocess
                from pathlib import Path
                from unittest import mock
                from bootstrap import install, foundation as f, preflight, host_packages, secret_custody
                here = Path.cwd()
                for module in (install, f, preflight, host_packages, secret_custody, f.routes):
                    assert Path(module.__file__).is_relative_to(here), module.__file__
                from bootstrap import foundation_boot as boot, boot_install, prerequisites, foundation_images
                assert boot_install.PAYLOAD == frozenset(__import__("json").loads((here / "MANIFEST.json").read_text())["files"])
                assert boot_install.plan(here)["status"] == "planned-not-installed"
                assert prerequisites.default_policy()
                # stdlib platform is a module, not our namespace package.
                import platform
                assert not hasattr(platform, '__path__')
                owner = f._module('archive_owner', here / 'platform/identity/first_owner.py')
                onboarding = f._module('archive_onboarding', here / 'platform/homarr/onboarding.py')
                session = f._module('archive_session', here / 'platform/homarr/session.py')
                for module in (boot, boot_install, prerequisites, foundation_images, owner, onboarding, session):
                    assert Path(module.__file__).is_relative_to(here), module.__file__
                assert callable(owner.main) and callable(boot.main)
                unit = (here / 'bootstrap/systemd/wildstone-foundation-secrets.service.in').read_text()
                assert 'RequiredBy=docker.service' in unit and 'Before=docker.service' in unit
                assert '@RELEASE_ROOT@/bootstrap/foundation_boot.py' in unit
                assert (here / 'bootstrap/BOOT.md').is_file()
                policy = host_packages.PackagePolicy(
                    key=(here / 'bootstrap/docker-signing-key.asc').read_text(),
                    **json.loads((here / 'bootstrap/docker-noble-amd64-qualification.json').read_text()))
                assert policy.engine_version and policy.packages
                class Crypto:
                    def check_dependencies(self): pass
                    def signing_key(self): return 'REPLACED-fake-signing-key'
                    def client_digest(self, value): return hashlib.sha256(value.encode()).hexdigest()
                class Custody:
                    generated = 0
                    identity = '-'.join(('AGE', 'SECRET', 'KEY', 'REPLACED'))
                    recipient = 'age1replacedrecipient'
                    def generate_identity(self):
                        self.generated += 1
                        return self.identity, self.recipient
                    def recipient_for_identity(self, identity):
                        assert identity.strip() == self.identity
                        return self.recipient
                    def encrypt(self, plaintext, recipient):
                        return json.dumps({'ciphertext': base64.b64encode(plaintext).decode(),
                                           'sops': {'age': [{'recipient': recipient}]}}).encode()
                    def decrypt(self, ciphertext, identity_path):
                        assert identity_path.read_text().strip() == self.identity
                        return base64.b64decode(json.loads(ciphertext)['ciphertext'])
                root = here.parent / 'fake-host'
                settings = f.Settings(root, '192.168.50.10', '10.71.0.0/24', os.getuid(), os.getgid())
                plan = f.plan(settings)
                assert len(plan['images']) == 5
                assert all(re.fullmatch(r'[^\\s]+@sha256:[0-9a-f]{64}', image) for image in plan['images'])
                custody = Custody()
                calls = []
                def fake_git(argv, **kwargs):
                    assert argv[:3] == ('git', 'init', '--quiet'), argv
                    descriptor, = kwargs['pass_fds']
                    assert argv[3] == '/proc/self/fd/' + str(descriptor)
                    os.mkdir('.git', mode=0o700, dir_fd=descriptor)
                    calls.append('fake-git-init')
                    return subprocess.CompletedProcess(argv, 0)
                with mock.patch.object(subprocess, 'run', side_effect=fake_git), \\
                     mock.patch.object(subprocess, 'Popen', side_effect=AssertionError('no processes')), \\
                     mock.patch.object(socket, 'socket', side_effect=AssertionError('no network')):
                    class Images:
                        def run(self, argv, *, timeout):
                            assert argv[:3] == ('docker', 'image', 'inspect') and timeout == 30
                            repository, digest = argv[-1].split('@')
                            repository = repository.rsplit(':', 1)[0]
                            return subprocess.CompletedProcess(argv, 0, json.dumps([{
                                'Id': 'sha256:' + 'a' * 64, 'Os': 'linux', 'Architecture': 'amd64',
                                'RepoDigests': [repository + '@' + digest]}]).encode(), b'')
                    image_plan = foundation_images.plan(here, runtime=Images())
                    assert len(image_plan['images']) == 5 and image_plan['missing'] == []
                    assert foundation_images.acquire(here, image_plan,
                        approval=image_plan['approval'], runtime=Images())['status'] == 'verified'
                    report = f.prepare(settings, approval=plan['approval'], crypto=Crypto(), custody=custody)
                    assert report['status'] == 'configured'
                    f.verify(settings, custody=custody)
                    repeated = f.prepare(settings, approval=plan['approval'], crypto=Crypto(), custody=custody)
                    assert repeated['status'] == 'verified-existing'
                    layout = f._layout(settings)
                    # Fake-only cold runtime loss; no running service exists.
                    import shutil
                    shutil.rmtree(layout.runtime)
                    assert boot.reproject(layout, custody).status == 'ok'
                    generation = os.readlink(layout.runtime / 'current')
                    assert boot.reproject(layout, custody).status == 'ok'
                    assert os.readlink(layout.runtime / 'current') == generation
                    f.verify(settings, custody=custody)
                    runtime = mock.Mock()
                    runtime.probe_arcane_handoff.return_value = {'local_auth_enabled': True, 'oidc_disabled': True}
                    runtime.probe_homarr.return_value = {'available_verified': True}
                    assert f.start(settings, approval=plan['approval'], runtime=runtime,
                                   custody=custody)['status'] == 'identity-routing-started'
                    approved = f.arcane_plan(settings, custody=custody)['approval']
                    assert f.start_arcane(settings, approval=approved, runtime=runtime,
                                          custody=custody)['status'] == 'operator-first-sign-in-pending'
                    # Deliberately fake PEM envelope for fixture-only plan parsing.
                    trust = layout.repo / 'platform/caddy/wildstone-local-root.crt'
                    trust.write_text('-----BEGIN CERTIFICATE-----\\nUkVQTEFDRUQ=\\n-----END CERTIFICATE-----\\n')
                    trust.chmod(0o644)
                    approved = f.homarr_plan(settings, custody=custody)['approval']
                    result = f.start_homarr(settings, approval=approved, runtime=runtime, custody=custody)
                    assert result['status'] == 'homarr-available-unonboarded'
                    assert result['dashboard_ready'] is False
                    assert runtime.start_service.call_args_list == [
                        mock.call(settings, 'identity', 'lldap'), mock.call(settings, 'caddy', 'caddy'),
                        mock.call(settings, 'identity', 'authelia'), mock.call(settings, 'arcane', 'arcane'),
                        mock.call(settings, 'homarr', 'homarr')]
                    # Normal public UX from the extracted closure; actual source-bound
                    # preparation/start adapters, injected runtime/crypto/custody only.
                    import contextlib, io
                    from types import SimpleNamespace
                    from bootstrap import network_discovery, setup_approval
                    assert all(Path(m.__file__).is_relative_to(here) for m in (network_discovery, setup_approval))
                    observed = {'addresses': [{'ifname': 'ens3', 'flags': ['UP', 'LOWER_UP'], 'addr_info': [
                        {'family': 'inet', 'local': settings.ingress, 'prefixlen': 24, 'scope': 'global'}]}],
                        'routes': [{'dst': 'default', 'dev': 'ens3'}], 'networks': []}
                    def add_endpoint(s, project, service):
                        if not observed['networks']:
                            for identity, name, subnet, gateway, internal, labels in (
                                ('a', 'wildstone-routing', settings.routing_subnet, '10.71.0.1', False,
                                 {'wildstone.foundation': '1'}),
                                ('b', 'wildstone-identity_identity', '172.20.0.0/16', '172.20.0.1', True,
                                 {'com.docker.compose.project': 'wildstone-identity', 'com.docker.compose.network': 'identity'})):
                                device = 'br-' + identity * 12
                                observed['networks'].append({'Name': name, 'Id': identity * 64, 'Driver': 'bridge',
                                    'Internal': internal, 'Options': {}, 'Labels': labels,
                                    'IPAM': {'Config': [{'Subnet': subnet, 'Gateway': gateway}]}})
                                observed['addresses'].append({'ifname': device, 'flags': ['UP', 'LOWER_UP'],
                                    'link_type': 'ether', 'linkinfo': {'info_kind': 'bridge'}, 'addr_info': [
                                    {'family': 'inet', 'local': gateway, 'prefixlen': int(subnet.split('/')[1]), 'scope': 'global'}]})
                                observed['routes'].append({'dst': subnet, 'dev': device, 'protocol': 'kernel',
                                    'scope': 'link', 'prefsrc': gateway})
                        bridges = ('b', 'a') if service == 'authelia' else ('b',) if service == 'lldap' else ('a',)
                        for bridge in bridges:
                            observed['addresses'].append({'ifname': 'ep-' + service + bridge,
                                'master': 'br-' + bridge * 12, 'link_type': 'ether',
                                'linkinfo': {'info_kind': 'veth'}, 'flags': ['UP', 'LOWER_UP'], 'addr_info': []})
                    original_prepare, original_verify = f.prepare, f.verify
                    original_arcane, original_homarr = f.arcane_plan, f.homarr_plan
                    original_receipt = install._installation_identity
                    settings = f.Settings(here.parent / 'cli-host', settings.ingress,
                                          settings.routing_subnet, os.getuid(), os.getgid())
                    def export_root(s):
                        target = s.root / 'srv/wildstone/config/platform/caddy/wildstone-local-root.crt'
                        if not target.exists():
                            target.write_bytes(trust.read_bytes())
                            target.chmod(0o644)
                    runtime.export_root.side_effect = export_root
                    def snapshot():
                        return {p.relative_to(settings.root).as_posix(): (
                            p.read_bytes() if p.is_file() else os.readlink(p) if p.is_symlink() else None,
                            p.lstat().st_mode, p.lstat().st_ino, p.lstat().st_mtime_ns)
                            for p in settings.root.rglob('*')}
                    output = io.StringIO(); output.isatty = lambda: True
                    terminal = io.StringIO(); terminal.isatty = lambda: True
                    runtime.lldap_handoff.return_value = {'tunnel_command': 'REPLACED-private-tunnel'}
                    runtime.reset_mock()
                    runtime.start_service.side_effect = add_endpoint
                    with contextlib.ExitStack() as approved_run:
                        approved_run.enter_context(contextlib.redirect_stdout(output))
                        approved_run.enter_context(mock.patch('sys.stdin', terminal))
                        approved_run.enter_context(mock.patch.object(install, 'os', SimpleNamespace(**{**vars(os), 'geteuid': lambda: 0})))
                        approved_run.enter_context(mock.patch.object(install, '_ROOT_OWNER', (os.getuid(), os.getgid())))
                        approved_run.enter_context(mock.patch.object(install, '_acquire_prerequisites', return_value='existing'))
                        approved_run.enter_context(mock.patch.object(preflight, 'run_preflight', return_value=SimpleNamespace(result='pass')))
                        approved_run.enter_context(mock.patch.object(install, '_identity_creation_allowed', side_effect=[True, False]))
                        approved_run.enter_context(mock.patch.object(install, '_installation_identity',
                            side_effect=lambda policy, **kw: original_receipt(policy, root=settings.root, **kw)))
                        approved_run.enter_context(mock.patch.object(install, '_service_ownership'))
                        approved_run.enter_context(mock.patch.object(network_discovery, 'inspect', side_effect=lambda: json.loads(json.dumps(observed))))
                        approved_run.enter_context(mock.patch.object(network_discovery, 'select', return_value=settings))
                        approved_run.enter_context(mock.patch.object(foundation_images, 'Runtime', return_value=Images()))
                        approved_run.enter_context(mock.patch.object(f, 'Runtime', return_value=runtime))
                        prepare_call = approved_run.enter_context(mock.patch.object(f, 'prepare', side_effect=lambda s, **kw: original_prepare(s, approval=kw['approval'], crypto=Crypto(), custody=custody)))
                        approved_run.enter_context(mock.patch.object(f, 'verify', side_effect=lambda s, **kw: original_verify(s, custody=custody)))
                        approved_run.enter_context(mock.patch.object(f, 'arcane_plan', side_effect=lambda s, **kw: original_arcane(s, custody=custody)))
                        approved_run.enter_context(mock.patch.object(f, 'homarr_plan', side_effect=lambda s, **kw: original_homarr(s, custody=custody)))
                        boot_installation = approved_run.enter_context(mock.patch.object(install, '_install_boot', return_value=True))
                        approved_run.enter_context(mock.patch.object(f, 'reveal_arcane_initial_password', return_value='secret_display_skipped'))
                        approved_run.enter_context(mock.patch.object(f, 'reveal_lldap_admin_password', return_value='secret_display_skipped'))
                        consent = approved_run.enter_context(mock.patch('builtins.input', return_value='yes'))
                        assert install.main(['--setup']) == 0, output.getvalue()
                        assert prepare_call.call_count == 1
                        before_continuation = snapshot()
                        # Idempotent runtime fixture: repeat startup adds no new endpoint.
                        runtime.start_service.side_effect = None
                        assert install.main(['--setup']) == 0, output.getvalue()
                        assert snapshot() == before_continuation, 'prepared continuation changed durable bytes/metadata'
                        assert 'Working: Verifying existing configuration, custody and current secret projection' in ' '.join(output.getvalue().split())
                        assert prepare_call.call_count == 1, 'continuation replayed preparation'
                    assert consent.call_count == 2 and 'yes/no' in consent.call_args.args[0]
                    assert 'BASIC-DEPLOYMENT-READY' in output.getvalue()
                    assert boot_installation.call_args.kwargs['approved']['approval'] == boot_install.plan(
                        here, root=settings.root)['approval']
                    assert runtime.start_service.call_count == 10
                    # Exercise actual fetch serialization with private TLS creation
                    # replaced; no TLS handshake, password prompt or login occurs.
                    with mock.patch.object(session, '_trusted_context', return_value=object()), \\
                         mock.patch.object(session.Session, '_request', return_value=(200, '{}', {})) as request:
                        with session.Session(trust, settings.ingress, 'testowner') as transport:
                            assert transport.fetch('/api/auth/session') == {'status': 200, 'body': '{}'}
                            request.assert_called_once_with(session.HOME + '/api/auth/session', 'GET', None,
                                                            {'Content-Type': 'application/json'})
                    assert transport._closed
                    receipt_dir = here.parent / 'fake-receipts'
                    receipt_dir.mkdir(mode=0o700)
                    stage_calls = []
                    def fetch(path, *, method='GET', value=None):
                        stage_calls.append((method, path))
                        if path == '/api/onboarding/claim':
                            data = {'status': 'issued'}
                        else:
                            data = {'result': {'data': {'json': {'current':
                                'start' if len(stage_calls) == 1 else 'group'}}}}
                        return {'status': 200, 'body': json.dumps(data)}
                    def authenticate():
                        stage_calls.append(('callback', 'authenticate'))
                        raise RuntimeError('REPLACED-private-callback-detail')
                    adapter = onboarding.Onboarding(fetch, receipt_dir / 'receipt.json', 'testowner')
                    assert adapter.apply() == 'refused' and stage_calls == []
                    try:
                        adapter.apply(approved=True, installed_routes=onboarding.ROUTES, authenticate=authenticate)
                        raise AssertionError('fake callback must interrupt onboarding')
                    except onboarding.RecoveryRequired as error:
                        assert 'REPLACED-private-callback-detail' not in str(error)
                    assert stage_calls == [('GET', '/api/trpc/onboard.currentStep'),
                        ('POST', '/api/onboarding/claim'), ('POST', '/api/trpc/onboard.nextStep'),
                        ('GET', '/api/trpc/onboard.currentStep'),
                        ('POST', '/api/trpc/group.createInitialExternalGroup'), ('callback', 'authenticate')]
                    assert json.loads(adapter.receipt.read_text()) == {'state': 'pending'}
                assert calls == ['fake-git-init', 'fake-git-init'] and custody.generated == 2
                repo = root / 'srv/wildstone/config'
                for project in ('identity', 'caddy', 'homarr', 'arcane'):
                    assert (repo / 'projects' / project / 'compose.yaml').read_bytes() == (
                        here / 'platform' / project / 'compose.yaml').read_bytes()
                assert (repo / 'platform/identity/configuration.yml').read_bytes() == (
                    here / 'platform/identity/config/configuration.yml').read_bytes()
                current = root / 'run/wildstone/secrets/current'
                paths = {p.relative_to(current).as_posix() for p in current.rglob('*') if p.is_file()}
                assert paths == f.SECRET_PATHS and len(paths) == 13
                files = {p.relative_to(current).as_posix(): p.read_text()
                         for p in current.rglob('*') if p.is_file()}
                assert files['identity/homarr-oidc-client-secret-digest'] == hashlib.sha256(
                    files['identity/homarr-oidc-client-secret'].encode()).hexdigest()
                print('extracted-fake-closure: five pinned images, four projects, thirteen secrets, verified rerun; no real installation')
            ''')
            result = subprocess.run([sys.executable, '-I', '-B', '-c', code],
                                    cwd=extracted, env=environment, capture_output=True,
                                    text=True, timeout=20)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('extracted-fake-closure:', result.stdout)
            self.assertEqual(result.stderr, '')
            self.assertFalse((base / 'unused-home').exists())
            self.assertEqual({p.relative_to(extracted).as_posix() for p in extracted.rglob('*') if p.is_file()},
                             PAYLOAD | {'MANIFEST.json', 'SHA256SUMS'})


    def test_unexpected_generated_files_are_never_overwritten(self):
        from unittest import mock
        builder = self.builder()
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            mkdir = Path.mkdir
            for suffix in ('.tar.gz', '.tar.gz.sha256'):
                output = base / ('archive' if suffix == '.tar.gz' else 'checksum')
                unexpected = output / ('wildstone-development-0.0.0-dev.1' + suffix)
                def inject(path, *args, **kwargs):
                    mkdir(path, *args, **kwargs)
                    if path == output:
                        unexpected.write_bytes(b'REPLACED-unexpected-file')
                with mock.patch.object(Path, 'mkdir', inject):
                    with self.assertRaises(FileExistsError):
                        builder.build(ROOT, output, '0.0.0-dev.1')
                self.assertEqual(unexpected.read_bytes(), b'REPLACED-unexpected-file')


    def test_builder_cli_reports_paths_and_refuses_invalid_build_without_traceback(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'new'
            command = [sys.executable, '-B', '-m', 'bootstrap.build_release', '--version',
                       '0.0.0-dev.1', '--output', str(output)]
            result = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, timeout=20)
            self.assertEqual(result.returncode, 0, result.stderr)
            artifact = Path(result.stdout.strip())
            self.assertEqual(artifact.parent, output)
            self.assertTrue(artifact.is_file())
            before = artifact.read_bytes()
            explicit_output = Path(directory) / 'explicit-development'
            explicit = subprocess.run([*command[:-1], str(explicit_output), '--mode', 'development'],
                                      cwd=ROOT, capture_output=True, text=True, timeout=20)
            self.assertEqual(explicit.returncode, 0, explicit.stderr)
            self.assertEqual(Path(explicit.stdout.strip()).read_bytes(), before)
            refused = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, timeout=20)
            self.assertEqual(refused.returncode, 2)
            self.assertIn('build refused', refused.stderr)
            self.assertNotIn('Traceback', refused.stderr)
            self.assertEqual(refused.stdout, '')
            self.assertEqual(artifact.read_bytes(), before)


    def test_unselected_private_noise_and_source_metadata_do_not_change_archive(self):
        import shutil
        builder = self.builder()
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            source = base / 'source'
            for name in PAYLOAD:
                target = source / name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(ROOT / name, target)
                target.chmod(0o755)
                os.utime(target, (1, 1))
            for name in ('.git/config', '.env', 'bootstrap/fixtures/private-policy.json',
                         'bootstrap/tests/private.py', 'bootstrap/__pycache__/cache.pyc',
                         'home/operator/age.key', 'run/wildstone/secrets/current/token'):
                target = source / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(b'REPLACED-unselected-private-value')
                target.chmod(0o600)
            (source / 'unselected-link').symlink_to(base / 'not-present')
            first = builder.build(ROOT, base / 'first', '0.0.0-dev.1')
            second = builder.build(source, base / 'second', '0.0.0-dev.1')
            self.assertEqual(first.read_bytes(), second.read_bytes())


if __name__ == '__main__':
    unittest.main()
