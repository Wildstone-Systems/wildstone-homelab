"""Isolated foundation tests; never call the host Docker daemon."""
import importlib.util
import os
from pathlib import Path
import tempfile
import unittest


class FoundationTests(unittest.TestCase):
    def test_digest_helper_sets_private_terminal_dimensions_before_docker_start(self):
        from bootstrap import foundation as f
        from unittest import mock
        import secrets
        import termios

        def inspect_terminal(argv, **kwargs):
            self.assertEqual(argv[:3], ['docker', 'start', '-ai'])
            self.assertEqual(termios.tcgetwinsize(kwargs['stdin']), (24, 120))
            self.assertFalse(termios.tcgetattr(kwargs['stdin'])[3] & termios.ECHO)
            raise OSError('stop before Docker execution')

        with mock.patch.object(f.Runtime, 'run', return_value=b'') as run, \
                mock.patch.object(f.subprocess, 'Popen', side_effect=inspect_terminal):
            with self.assertRaisesRegex(f.FoundationError, 'private client digest failed'):
                f.Runtime().client_digest(secrets.token_urlsafe(48))
        self.assertEqual(run.call_args.args[0][:3], ('docker', 'rm', '-f'))

    def test_complete_secret_document_has_matched_homarr_digest(self):
        from bootstrap import foundation as f
        import hashlib
        class Crypto:
            def signing_key(self):
                return 'REPLACED-runtime-signing-key'
            def client_digest(self, value):
                return hashlib.sha256(value.encode()).hexdigest()
        self.assertTrue(hasattr(f, 'generate_document'), 'complete secret generation missing')
        document = f.generate_document(Crypto())
        expected = {
            'lldap-jwt-secret', 'lldap-key-seed', 'lldap-bind-password',
            'authelia-session-secret', 'authelia-storage-encryption-key',
            'authelia-reset-password-jwt-secret', 'authelia-oidc-hmac-secret',
            'authelia-oidc-jwks.pem', 'homarr-oidc-client-secret-digest',
            'homarr-oidc-client-secret', 'homarr-auth-secret', 'homarr-encryption-key',
        }
        files = {entry['path']: entry['content'] for entry in document['files']}
        self.assertEqual(document['schema_version'], 1)
        self.assertEqual(set(files), {'identity/' + name for name in expected} | {
            'arcane/encryption-key'})
        self.assertEqual(len(document['files']), 13)
        self.assertEqual(files['identity/homarr-oidc-client-secret-digest'], hashlib.sha256(
            files['identity/homarr-oidc-client-secret'].encode()).hexdigest())
        self.assertEqual(len(files['identity/homarr-encryption-key']), 64)
        self.assertNotEqual(document, f.generate_document(Crypto()))

    def test_fresh_preparation_copies_canonical_projects_and_projects_once(self):
        from bootstrap import foundation as f
        from bootstrap.tests.test_secret_custody import FakeRunner
        class Crypto:
            def signing_key(self): return 'REPLACED-runtime-signing-key'
            def client_digest(self, value): return 'REPLACED-runtime-digest'
            def check_dependencies(self): pass
        self.assertTrue(hasattr(f, 'plan'), 'approved preparation missing')
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            settings = f.Settings(root, '192.168.50.10', '172.28.0.0/24', os.getuid(), os.getgid())
            approval = f.plan(settings)['approval']
            report = f.prepare(settings, approval=approval, crypto=Crypto(), custody=FakeRunner())
            self.assertEqual(report['status'], 'configured')
            self.assertFalse(report['reboot_qualified'])
            repo = root / 'srv/wildstone/config'
            source = Path(__file__).resolve().parents[2]
            for project in ('identity', 'caddy', 'homarr', 'arcane'):
                self.assertEqual((repo / 'projects' / project / 'compose.yaml').read_bytes(),
                                 (source / 'platform' / project / 'compose.yaml').read_bytes())
                self.assertEqual((repo / 'projects' / project).stat().st_mode & 0o777, 0o750)
                for name in ('compose.yaml', '.env'):
                    self.assertEqual((repo / 'projects' / project / name).stat().st_mode & 0o777, 0o640)
                    self.assertEqual((repo / 'projects' / project / name).stat().st_gid, settings.gid)
            current = root / 'run/wildstone/secrets/current'
            self.assertTrue(current.is_symlink())
            files = [p for p in current.rglob('*') if p.is_file()]
            self.assertEqual(len(files), 13)
            for path in files:
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                self.assertEqual(path.stat().st_uid, os.getuid())
            self.assertEqual(len(list(current.parent.joinpath('generations').iterdir())), 1)
            caddy = (repo / 'platform/caddy/Caddyfile').read_text()
            self.assertIn('auth.wildstone.home.arpa', caddy)
            self.assertNotIn('17170', caddy)
            self.assertNotIn('jellyfin', caddy)
            self.assertEqual(set(p.name for p in (repo / 'secrets').iterdir()), {'foundation.sops.json'})
            # The test custody encryptor is deliberately simulated, not SOPS evidence.
            for path in repo.rglob('*'):
                if path.is_file() and path.name != 'foundation.sops.json' and '.git' not in path.parts:
                    for secret in files:
                        self.assertNotIn(secret.read_bytes(), path.read_bytes())

    def test_same_boot_rerun_verifies_without_regeneration_or_projection(self):
        from bootstrap import foundation as f
        from bootstrap.tests.test_secret_custody import FakeRunner
        from unittest import mock
        crypto = mock.Mock()
        crypto.signing_key.return_value = 'REPLACED-runtime-signing-key'
        crypto.client_digest.return_value = 'REPLACED-runtime-digest'
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            settings = f.Settings(root, '192.168.50.10', '172.28.0.0/24', os.getuid(), os.getgid())
            approval = f.plan(settings)['approval']
            custody = FakeRunner()
            f.prepare(settings, approval=approval, crypto=crypto, custody=custody)
            before = {str(p): (p.read_bytes(), p.stat().st_mtime_ns)
                      for p in root.rglob('*') if p.is_file()}
            crypto.reset_mock()
            report = f.prepare(settings, approval=approval, crypto=crypto, custody=custody)
            self.assertEqual(report['status'], 'verified-existing')
            self.assertEqual(custody.generate_count, 1)
            crypto.signing_key.assert_not_called()
            crypto.client_digest.assert_not_called()
            self.assertEqual(before, {str(p): (p.read_bytes(), p.stat().st_mtime_ns)
                                     for p in root.rglob('*') if p.is_file()})

    def test_restrictive_umask_preparation_verifies_and_reruns_without_changes(self):
        from bootstrap import foundation as f
        from bootstrap.tests.test_secret_custody import FakeRunner
        from unittest import mock
        crypto = mock.Mock()
        crypto.signing_key.return_value = 'REPLACED-runtime-signing-key'
        crypto.client_digest.return_value = 'REPLACED-runtime-digest'
        with tempfile.TemporaryDirectory() as directory:
            settings = f.Settings(Path(directory), '192.168.50.10', '172.28.0.0/24', os.getuid(), os.getgid())
            custody = FakeRunner()
            approval = f.plan(settings)['approval']
            previous_umask = os.umask(0o077)
            try:
                report = f.prepare(settings, approval=approval, crypto=crypto, custody=custody)
                self.assertEqual(report['status'], 'configured')
                for path in f._configuration(settings):
                    expected = 0o644 if path.name == 'Caddyfile' else (
                        0o640 if path.is_relative_to(f._layout(settings).repo / 'projects') else 0o600)
                    self.assertEqual(path.stat().st_mode & 0o777, expected)
                f.verify(settings, custody=custody)
                before = {str(p): (p.read_bytes(), p.stat().st_mode, p.stat().st_mtime_ns)
                          for p in settings.root.rglob('*') if p.is_file()}
                generation = os.readlink(f._layout(settings).runtime / 'current')
                crypto.reset_mock()
                report = f.prepare(settings, approval=approval, crypto=crypto, custody=custody)
                self.assertEqual(report['status'], 'verified-existing')
                crypto.check_dependencies.assert_not_called()
                crypto.signing_key.assert_not_called()
                crypto.client_digest.assert_not_called()
                self.assertEqual(custody.generate_count, 1)
                self.assertEqual(os.readlink(f._layout(settings).runtime / 'current'), generation)
                self.assertEqual(before, {
                    str(p): (p.read_bytes(), p.stat().st_mode, p.stat().st_mtime_ns)
                    for p in settings.root.rglob('*') if p.is_file()})
                existing = f._layout(settings).repo / 'projects/identity/compose.yaml'
                existing.chmod(0o600)
                with self.assertRaises(f.FoundationError):
                    f.prepare(settings, approval=approval, crypto=crypto, custody=custody)
                self.assertEqual(existing.stat().st_mode & 0o777, 0o600)
                self.assertEqual(existing.read_bytes(), before[str(existing)][0])
            finally:
                os.umask(previous_umask)

    def test_missing_reviewed_tools_refuses_before_writes(self):
        from bootstrap import foundation as f
        from unittest import mock
        self.assertTrue(hasattr(f, 'Runtime'), 'real runtime adapter missing')
        with tempfile.TemporaryDirectory() as directory:
            settings = f.Settings(Path(directory), '192.168.50.10', '172.28.0.0/24', os.getuid(), os.getgid())
            with mock.patch('bootstrap.foundation.shutil.which', return_value=None):
                with self.assertRaisesRegex(f.FoundationError, 'reviewed.*sops'):
                    f.prepare(settings, approval=f.plan(settings)['approval'])
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_real_signing_key_stays_in_memory(self):
        from bootstrap import foundation as f
        import subprocess
        self.assertTrue(hasattr(f.Runtime, 'signing_key'), 'signing key generation missing')
        key = f.Runtime().signing_key().encode()
        result = subprocess.run(('openssl', 'pkey', '-check', '-noout'), input=key,
                                capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0)
        self.assertIn(b'PRIVATE KEY', key)

    def test_digest_helper_feeds_hidden_terminal_and_removes_owned_helper(self):
        from bootstrap import foundation as f
        from unittest import mock
        import secrets
        import subprocess
        import sys
        self.assertTrue(hasattr(f.Runtime, 'client_digest'), 'private digest generation missing')
        secret = secrets.token_urlsafe(48)
        # Real PTY behavior; simulate only the image/tool, not Docker qualification.
        script = "import termios,sys; a=termios.tcgetattr(0); a[3]&=~termios.ECHO; termios.tcsetattr(0,termios.TCSANOW,a); print('Password:',flush=True); input(); print('$argon2id$v=19$m=65536,t=3,p=4$REPLACED$REPLACED',flush=True)"
        popen = subprocess.Popen
        def child(argv, **kwargs):
            self.assertEqual(argv[:3], ['docker', 'start', '-ai'])
            self.assertNotIn(secret, repr(argv) + repr(kwargs.get('env')))
            return popen([sys.executable, '-c', script], **kwargs)
        runtime = f.Runtime()
        with mock.patch.object(runtime, 'run', return_value=b'') as run, mock.patch(
                'bootstrap.foundation.subprocess.Popen', side_effect=child):
            digest = runtime.client_digest(secret)
        self.assertTrue(digest.startswith('$argon2id$'))
        create, remove = run.call_args_list
        self.assertEqual(create.args[0][:2], ('docker', 'create'))
        self.assertEqual(create.args[0][create.args[0].index('--pull') + 1], 'never')
        name = create.args[0][create.args[0].index('--name') + 1]
        self.assertEqual(remove.args[0], ('docker', 'rm', '-f', name))
        self.assertNotIn(secret, repr(run.call_args_list))

    def test_interrupted_startup_resumes_without_touching_secrets(self):
        from bootstrap import foundation as f
        from bootstrap.tests.test_secret_custody import FakeRunner
        from unittest import mock
        self.assertTrue(hasattr(f, 'start'), 'actual startup adapter missing')
        with tempfile.TemporaryDirectory() as directory:
            settings = f.Settings(Path(directory), '192.168.50.10', '172.28.0.0/24', os.getuid(), os.getgid())
            crypto = mock.Mock()
            crypto.signing_key.return_value = 'REPLACED-runtime-signing-key'
            crypto.client_digest.return_value = 'REPLACED-runtime-digest'
            custody = FakeRunner()
            approval = f.plan(settings)['approval']
            f.prepare(settings, approval=approval, crypto=crypto, custody=custody)
            generation = os.readlink(f._layout(settings).runtime / 'current')
            runtime = mock.Mock()
            runtime.start_service.side_effect = [None, f.FoundationError('REPLACED-private-error')]
            with self.assertRaisesRegex(f.FoundationError, 'incomplete at caddy') as caught:
                f.start(settings, approval=approval, runtime=runtime, custody=custody)
            self.assertNotIn('REPLACED-private-error', str(caught.exception))
            self.assertEqual(runtime.start_service.call_args_list, [
                mock.call(settings, 'identity', 'lldap'), mock.call(settings, 'caddy', 'caddy')])
            runtime.reset_mock()
            runtime.start_service.side_effect = None
            runtime.export_root.return_value = b'REPLACED-public-root'
            runtime.probe_issuer.return_value = {'issuer': 'https://auth.wildstone.home.arpa', 'jwks_verified': True}
            result = f.start(settings, approval=approval, runtime=runtime, custody=custody)
            self.assertEqual(result['status'], 'identity-routing-started')
            self.assertEqual(runtime.start_service.call_args_list, [
                mock.call(settings, 'identity', 'lldap'), mock.call(settings, 'caddy', 'caddy'),
                mock.call(settings, 'identity', 'authelia')])
            self.assertEqual(result['configured_only'], ['arcane', 'homarr'])
            self.assertFalse(result['reboot_qualified'])
            self.assertEqual(os.readlink(f._layout(settings).runtime / 'current'), generation)

    def test_network_is_explicit_owned_and_read_back_after_creation(self):
        from bootstrap import foundation as f
        from unittest import mock
        import json
        self.assertTrue(hasattr(f.Runtime, 'ensure_network'), 'network startup missing')
        settings = f.Settings(Path('/'), '192.168.50.10', '172.28.0.0/24', 1000, 1000)
        network = {'Name': 'wildstone-routing', 'Driver': 'bridge', 'Internal': False,
                   'Labels': {'wildstone.foundation': '1'},
                   'IPAM': {'Config': [{'Subnet': settings.routing_subnet}]}}
        runtime = f.Runtime()
        with mock.patch.object(runtime, 'run', side_effect=[b'', b'REPLACED-network-id',
                               json.dumps([network]).encode()]) as run:
            runtime.ensure_network(settings)
        commands = [call.args[0] for call in run.call_args_list]
        self.assertEqual(commands[1], ('docker', 'network', 'create', '--driver', 'bridge',
                         '--subnet', settings.routing_subnet, '--label', 'wildstone.foundation=1', 'wildstone-routing'))
        self.assertEqual(commands[-1], ('docker', 'network', 'inspect', 'wildstone-routing'))
        network['Labels'] = {}
        with mock.patch.object(runtime, 'run', side_effect=[b'REPLACED-network-id',
                               json.dumps([network]).encode()]) as run:
            with self.assertRaises(f.FoundationError):
                runtime.ensure_network(settings)
        self.assertFalse(any('create' in call.args[0] for call in run.call_args_list))

    def test_compose_start_uses_canonical_file_and_requires_health_readback(self):
        from bootstrap import foundation as f
        from unittest import mock
        import json
        self.assertTrue(hasattr(f.Runtime, 'start_service'), 'Compose execution missing')
        runtime = f.Runtime()
        settings = f.Settings(Path('/'), '192.168.50.10', '172.28.0.0/24', 1000, 1000)
        state = {'State': {'Running': True, 'Health': {'Status': 'healthy'}}}
        for healthy in (True, False):
            state['State']['Health']['Status'] = 'healthy' if healthy else 'unhealthy'
            with mock.patch.object(runtime, 'run', side_effect=[b'', b'REPLACED-id', json.dumps([state]).encode()]) as run:
                if healthy:
                    runtime.start_service(settings, 'identity', 'lldap')
                else:
                    with self.assertRaises(f.FoundationError):
                        runtime.start_service(settings, 'identity', 'lldap')
            command = run.call_args_list[0].args[0]
            self.assertEqual(command, ('docker', 'compose', '--project-directory',
                '/srv/wildstone/config/projects/identity', '--env-file',
                '/srv/wildstone/config/projects/identity/.env', '-f',
                '/srv/wildstone/config/projects/identity/compose.yaml', 'up', '-d',
                '--no-recreate', '--wait', '--wait-timeout', '180', '--no-deps', '--pull', 'never', 'lldap'))
            self.assertEqual(run.call_args_list[-1].args[0], ('docker', 'inspect', 'REPLACED-id'))

    def test_existing_container_configuration_conflict_is_never_recreated(self):
        from bootstrap import foundation as f
        from unittest import mock
        import json
        self.assertTrue(hasattr(f.Runtime, 'check_projects'), 'existing container guard missing')
        runtime = f.Runtime()
        settings = f.Settings(Path('/'), '192.168.50.10', '172.28.0.0/24', 1000, 1000)
        state = {'Config': {'Labels': {'com.docker.compose.project': 'wildstone-identity',
                 'com.docker.compose.service': 'lldap', 'com.docker.compose.config-hash': 'REPLACED-hash'}}}
        with mock.patch.object(runtime, 'compose', side_effect=[b'lldap REPLACED-hash\n', b'REPLACED-id', b'caddy REPLACED-caddy-hash\n', b'']) as compose, mock.patch.object(
                runtime, 'run', return_value=json.dumps([state]).encode()):
            runtime.check_projects(settings)
        self.assertFalse(any('up' in call.args for call in compose.call_args_list))
        state['Config']['Labels']['com.docker.compose.config-hash'] = 'REPLACED-changed-hash'
        with mock.patch.object(runtime, 'compose', side_effect=[b'lldap REPLACED-hash\n', b'REPLACED-id']) as compose, mock.patch.object(
                runtime, 'run', return_value=json.dumps([state]).encode()):
            with self.assertRaises(f.FoundationError):
                runtime.check_projects(settings)
        self.assertFalse(any('up' in call.args for call in compose.call_args_list))

    def test_public_root_export_is_certificate_only_and_conflict_preserving(self):
        from bootstrap import foundation as f
        from unittest import mock
        import subprocess
        self.assertTrue(hasattr(f.Runtime, 'export_root'), 'public CA export missing')
        runtime = f.Runtime()
        key = runtime.signing_key().encode()
        cert = subprocess.run(('openssl', 'req', '-new', '-x509', '-key', '/dev/stdin',
                               '-subj', '/CN=wildstone-fixture', '-days', '1'), input=key,
                              capture_output=True, check=True, timeout=10).stdout
        with tempfile.TemporaryDirectory() as directory:
            settings = f.Settings(Path(directory), '192.168.50.10', '172.28.0.0/24', os.getuid(), os.getgid())
            target = f._layout(settings).repo / 'platform/caddy/wildstone-local-root.crt'
            target.parent.mkdir(parents=True)
            previous_umask = os.umask(0o077)
            try:
                with mock.patch.object(runtime, 'compose', return_value=cert) as compose:
                    runtime.export_root(settings)
                    self.assertEqual(target.read_bytes(), cert)
                    self.assertEqual(target.stat().st_mode & 0o777, 0o644)
                    before = target.stat().st_mtime_ns
                    runtime.export_root(settings)
                    self.assertEqual(before, target.stat().st_mtime_ns)
                    self.assertEqual(compose.call_args.args, (settings, 'caddy', 'exec', '-T', 'caddy',
                                     'cat', '/data/caddy/pki/authorities/local/root.crt'))
                    target.chmod(0o600)
                    with self.assertRaisesRegex(f.FoundationError, 'public root conflict'):
                        runtime.export_root(settings)
                    self.assertEqual(target.stat().st_mode & 0o777, 0o600)
                    self.assertEqual(target.read_bytes(), cert)
                    self.assertEqual(before, target.stat().st_mtime_ns)
            finally:
                os.umask(previous_umask)
            for bad in (key, cert + key, b'REPLACED-not-a-certificate'):
                with mock.patch.object(runtime, 'compose', return_value=bad):
                    with self.assertRaises(f.FoundationError):
                        runtime.export_root(settings)
                self.assertEqual(target.read_bytes(), cert)
            target.write_bytes(b'REPLACED-user-certificate')
            with mock.patch.object(runtime, 'compose', return_value=cert):
                with self.assertRaises(f.FoundationError): runtime.export_root(settings)
            self.assertEqual(target.read_bytes(), b'REPLACED-user-certificate')

    def test_issuer_probe_requires_trusted_hostname_tls_and_same_origin_jwks(self):
        from bootstrap import foundation as f
        from unittest import mock
        import http.server
        import json
        import socket
        import ssl
        import subprocess
        import threading
        self.assertTrue(hasattr(f.Runtime, 'probe_issuer'), 'trusted discovery/JWKS missing')
        issuer = 'https://auth.wildstone.home.arpa'
        discovery = {'issuer': issuer, 'jwks_uri': issuer + '/jwks'}
        requests = []
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                requests.append(self.path)
                value = discovery if self.path.endswith('openid-configuration') else {
                    'keys': [{'kty': 'RSA', 'use': 'sig', 'alg': 'RS256', 'kid': 'fixture',
                              'n': 'REPLACED-runtime-modulus', 'e': 'AQAB'}]}
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(value).encode())
            def log_message(self, *args): pass
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            settings = f.Settings(root, '192.168.50.10', '172.28.0.0/24', os.getuid(), os.getgid())
            key = root / 'key.pem'
            key.write_text(f.Runtime().signing_key())
            key.chmod(0o600)
            cert = subprocess.run(('openssl', 'req', '-new', '-x509', '-key', str(key),
                '-subj', '/CN=auth.wildstone.home.arpa', '-addext',
                'subjectAltName=DNS:auth.wildstone.home.arpa', '-days', '1'),
                capture_output=True, check=True, timeout=10).stdout
            trust = f._layout(settings).repo / 'platform/caddy/wildstone-local-root.crt'
            trust.parent.mkdir(parents=True)
            trust.write_bytes(cert)
            server = http.server.HTTPServer(('127.0.0.1', 0), Handler)
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(trust, key)
            server.socket = context.wrap_socket(server.socket, server_side=True)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            connect = socket.create_connection
            def local(address, **kwargs):
                self.assertEqual(address, (settings.ingress, 443))
                return connect(server.server_address, **kwargs)
            try:
                with mock.patch('bootstrap.foundation.socket.create_connection', side_effect=local):
                    result = f.Runtime().probe_issuer(settings)
                    self.assertTrue(result['jwks_verified'])
                    self.assertEqual(requests, ['/.well-known/openid-configuration', '/jwks'])
                    discovery['jwks_uri'] = 'https://other.invalid/jwks'
                    with self.assertRaises(f.FoundationError): f.Runtime().probe_issuer(settings)
                    self.assertNotIn('https://other.invalid/jwks', requests)
                    # A different valid CA is not a trusted issuer.
                    other_key = f.Runtime().signing_key().encode()
                    other = subprocess.run(('openssl', 'req', '-new', '-x509', '-key', '/dev/stdin',
                        '-subj', '/CN=untrusted-fixture', '-days', '1'), input=other_key,
                        capture_output=True, check=True, timeout=10).stdout
                    trust.write_bytes(other)
                    with self.assertRaises(f.FoundationError): f.Runtime().probe_issuer(settings)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)

    def test_existing_durable_state_is_refused_before_any_foundation_write(self):
        from bootstrap import foundation as f
        from unittest import mock
        from bootstrap.tests.test_secret_custody import FakeRunner
        with tempfile.TemporaryDirectory() as directory:
            settings = f.Settings(Path(directory), '192.168.50.10', '172.28.0.0/24', os.getuid(), os.getgid())
            state = settings.root / 'srv/wildstone/platform/caddy/data'
            state.mkdir(parents=True)
            sentinel = state / 'operator-data'
            sentinel.write_text('REPLACED-existing-data')
            before = sorted(str(path) for path in settings.root.rglob('*'))
            crypto = mock.Mock()
            crypto.signing_key.return_value = 'REPLACED-runtime-signing-key'
            crypto.client_digest.return_value = 'REPLACED-runtime-digest'
            with self.assertRaises(f.FoundationError):
                f.prepare(settings, approval=f.plan(settings)['approval'], crypto=crypto, custody=FakeRunner())
            self.assertEqual(before, sorted(str(path) for path in settings.root.rglob('*')))
            crypto.assert_not_called()
            crypto.check_dependencies.assert_not_called()
            self.assertEqual(sentinel.read_text(), 'REPLACED-existing-data')

    def test_first_owner_seam_delegates_existing_private_cli_without_password_surface(self):
        from bootstrap import foundation as f
        from unittest import mock
        import inspect
        self.assertTrue(hasattr(f, 'first_owner'), 'first Owner CLI seam missing')
        settings = f.Settings(Path('/'), '192.168.50.10', '172.28.0.0/24', 1000, 1000)
        self.assertNotIn('password', inspect.signature(f.first_owner).parameters)
        with mock.patch.object(f, 'verify'), mock.patch.object(f.Runtime, 'owner_opener', return_value=None), mock.patch.object(f, '_module') as load:
            load.return_value.main.return_value = 0
            result = f.first_owner(settings, approval=f.plan(settings)['approval'],
                                   username='fixture-owner', email='owner@example.invalid',
                                   display_name='Fixture Owner')
        self.assertEqual(result, 0)
        load.return_value.main.assert_called_once_with([
            '--username', 'fixture-owner', '--email', 'owner@example.invalid',
            '--display-name', 'Fixture Owner'], _client_opener=None)
        with mock.patch.object(f, 'verify') as verify:
            with self.assertRaises(f.FoundationError):
                f.first_owner(settings, approval=None, username='fixture-owner',
                              email='owner@example.invalid', display_name='Fixture Owner')
            verify.assert_not_called()

    def test_rerun_checks_state_ownership_and_runtime_directory_permissions(self):
        from bootstrap import foundation as f
        from unittest import mock
        from bootstrap.tests.test_secret_custody import FakeRunner
        with tempfile.TemporaryDirectory() as directory:
            settings = f.Settings(Path(directory), '192.168.50.10', '172.28.0.0/24', os.getuid(), os.getgid())
            crypto = mock.Mock()
            crypto.signing_key.return_value = 'REPLACED-runtime-signing-key'
            crypto.client_digest.return_value = 'REPLACED-runtime-digest'
            custody = FakeRunner()
            approval = f.plan(settings)['approval']
            f.prepare(settings, approval=approval, crypto=crypto, custody=custody)
            runtime = f._layout(settings).runtime
            for path in (runtime, runtime / os.readlink(runtime / 'current'),
                         settings.root / 'srv/wildstone/platform/caddy/data',
                         f._layout(settings).repo / 'projects/arcane'):
                with self.subTest(path=path.name):
                    previous = path.stat().st_mode & 0o777
                    path.chmod(0o777)
                    with self.assertRaises(f.FoundationError):
                        f.prepare(settings, approval=approval, crypto=crypto, custody=custody)
                    self.assertEqual(path.stat().st_mode & 0o777, 0o777)
                    path.chmod(previous)

    def test_guest_qualification_requires_isolation_opt_in_before_actions(self):
        self.assertIsNotNone(importlib.util.find_spec('bootstrap.tests.foundation_guest'),
                             'disposable guest smoke missing')
        from bootstrap.tests import foundation_guest
        from unittest import mock
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(
                foundation_guest, 'qualify', side_effect=AssertionError('unexpected mutation')):
            with self.assertRaisesRegex(RuntimeError, 'isolated guest'):
                foundation_guest.main([])

    def test_vm_driver_requires_reviewed_tool_hashes_and_private_scratch_output(self):
        self.assertIsNotNone(importlib.util.find_spec('bootstrap.tests.real_foundation_smoke'),
                             'foundation VM driver missing')
        from bootstrap.tests import real_foundation_smoke as smoke
        from unittest import mock
        environment = dict(os.environ)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            with self.assertRaisesRegex(ValueError, 'reviewed tool'):
                smoke.validate_tools(root)
            for name in smoke.TOOL_HASHES:
                (root / name).write_bytes(b'REPLACED-invalid-tool')
            before = {path.name: path.read_bytes() for path in root.iterdir()}
            with mock.patch.object(smoke.vm, 'acquire_image') as image, \
                    mock.patch.object(smoke.vm, 'prepare_vm_disk') as disk, \
                    mock.patch.object(smoke.vm, 'run') as run, \
                    mock.patch.object(smoke.subprocess, 'Popen') as process, \
                    mock.patch.object(Path, 'mkdir') as mkdir:
                # The standalone smoke still requires explicit scratch approval.
                with mock.patch.dict(os.environ):
                    os.environ.pop('TMPDIR', None)
                    with self.assertRaisesRegex(KeyError, 'TMPDIR'):
                        smoke.execute(root / 'foundation', root)
                    self.assertNotIn('TMPDIR', os.environ)
                self.assertEqual(dict(os.environ), environment)
                # Only this unit fixture supplies the guarded smoke's scratch.
                with mock.patch.dict(os.environ, {'TMPDIR': str(root)}):
                    with self.assertRaisesRegex(ValueError, 'scratch'):
                        smoke.execute(Path('/outside-approved-scratch/foundation'), root)
                    with self.assertRaisesRegex(ValueError, 'reviewed tool'):
                        smoke.execute(root / 'foundation', root)
                self.assertEqual(dict(os.environ), environment)
                for effect in (image, disk, run, process, mkdir):
                    effect.assert_not_called()
            self.assertEqual(before, {path.name: path.read_bytes() for path in root.iterdir()})
        self.assertEqual(dict(os.environ), environment)

    def test_production_preparation_requires_root_before_docker_or_writes(self):
        from bootstrap import foundation as f
        from unittest import mock
        settings = f.Settings(Path('/'), '192.168.50.10', '172.28.0.0/24', 1000, 1000)
        approval = f.plan(settings)['approval']
        with mock.patch('bootstrap.foundation.os.geteuid', return_value=1000), mock.patch.object(
                f, '_safe_components', side_effect=AssertionError('must refuse before effects')):
            with self.assertRaisesRegex(f.FoundationError, 'root'):
                f.prepare(settings, approval=approval)

    def test_plan_discloses_all_effects_and_is_bound_to_inputs_without_mutation(self):
        from bootstrap import foundation as f
        from dataclasses import replace
        with tempfile.TemporaryDirectory() as directory:
            settings = f.Settings(Path(directory), '192.168.50.10', '172.28.0.0/24', os.getuid(), os.getgid())
            planned = f.plan(settings)
            self.assertIn('secret_paths', planned, 'approval omits complete secret generation')
            self.assertEqual(set(planned['secret_paths']), f.SECRET_PATHS)
            self.assertEqual(planned['ownership'], {'uid': settings.uid, 'gid': settings.gid})
            self.assertIn('authelia', planned['temporary_helper'])
            self.assertEqual(len(planned['images']), 5)
            self.assertTrue(all('@sha256:' in image for image in planned['images']))
            self.assertNotEqual(planned['approval'], f.plan(replace(settings, ingress='192.168.50.11'))['approval'])
            self.assertEqual(list(Path(directory).iterdir()), [])

    @unittest.skipUnless(os.environ.get('WILDSTONE_FOUNDATION_VM') == '1',
        'Run WILDSTONE_FOUNDATION_VM=1 WILDSTONE_FOUNDATION_OUTPUT=$TMPDIR/new-foundation '
        'WILDSTONE_FOUNDATION_TOOLS=$TMPDIR/foundation-reviewed-tools python3 -B -m unittest '
        'bootstrap.tests.test_foundation.FoundationTests.test_real_disposable_guest')
    def test_real_disposable_guest(self):
        from bootstrap.tests import real_foundation_smoke as smoke
        report = smoke.execute(Path(os.environ['WILDSTONE_FOUNDATION_OUTPUT']),
                               Path(os.environ['WILDSTONE_FOUNDATION_TOOLS']))
        self.assertTrue(report['cleanup_verified'])
        self.assertEqual(report['status'], 'identity-routing-qualified', report)
        self.assertFalse(report['reboot_qualified'])
        self.assertTrue(report['guest']['interruption_preserved'])
        self.assertTrue(report['guest']['conflict_preserved'])
        self.assertTrue(report['guest']['owner']['password_authenticated'])

    def test_all_prepared_env_files_render_with_real_compose_without_daemon(self):
        from bootstrap import foundation as f
        from unittest import mock
        from bootstrap.tests.test_secret_custody import FakeRunner
        with tempfile.TemporaryDirectory() as directory:
            settings = f.Settings(Path(directory), '192.168.50.10', '172.28.0.0/24', os.getuid(), os.getgid())
            crypto = mock.Mock()
            crypto.signing_key.return_value = 'REPLACED-runtime-signing-key'
            crypto.client_digest.return_value = 'REPLACED-runtime-digest'
            f.prepare(settings, approval=f.plan(settings)['approval'], crypto=crypto, custody=FakeRunner())
            for project, services in {'identity': {'lldap', 'authelia'},
                    'caddy': {'ingress-preflight', 'caddy'}, 'homarr': {'homarr'}, 'arcane': {'arcane'}}.items():
                with self.subTest(project=project):
                    # Config/hash are CLI-only rendering, never start/use host containers.
                    output = f.Runtime().compose(settings, project, 'config', '--hash', '*')
                    actual = dict(line.split() for line in output.decode().splitlines())
                    self.assertEqual(set(actual), services)
                    self.assertTrue(all(len(digest) == 64 for digest in actual.values()))

    def test_same_boot_configuration_and_secret_conflicts_preserve_bytes(self):
        from bootstrap import foundation as f
        from unittest import mock
        from bootstrap.tests.test_secret_custody import FakeRunner
        with tempfile.TemporaryDirectory() as directory:
            settings = f.Settings(Path(directory), '192.168.50.10', '172.28.0.0/24', os.getuid(), os.getgid())
            crypto = mock.Mock()
            crypto.signing_key.return_value = 'REPLACED-runtime-signing-key'
            crypto.client_digest.return_value = 'REPLACED-runtime-digest'
            custody = FakeRunner()
            approval = f.plan(settings)['approval']
            f.prepare(settings, approval=approval, crypto=crypto, custody=custody)
            layout = f._layout(settings)
            paths = list(f._configuration(settings)) + [layout.runtime / 'current/identity/lldap-key-seed']
            for path in paths:
                original = path.read_bytes()
                with self.subTest(path=path.name):
                    try:
                        path.write_bytes(original + b'REPLACED-operator-edit')
                        changed = path.read_bytes()
                        with self.assertRaises(f.FoundationError):
                            f.prepare(settings, approval=approval, crypto=crypto, custody=custody)
                        self.assertTrue(changed == path.read_bytes(), 'conflict was overwritten')
                    finally:
                        path.write_bytes(original)
            current = layout.runtime / 'current'
            target = os.readlink(current)
            current.unlink()
            with self.assertRaises(f.FoundationError):
                f.prepare(settings, approval=approval, crypto=crypto, custody=custody)
            self.assertFalse(current.exists())
            os.symlink(target, current)
            extra = layout.repo / 'projects/arcane/compose.override.yaml'
            extra.write_text('REPLACED-operator-override')
            with self.assertRaises(f.FoundationError):
                f.prepare(settings, approval=approval, crypto=crypto, custody=custody)
            self.assertEqual(extra.read_text(), 'REPLACED-operator-override')
            self.assertEqual(custody.generate_count, 1)

    def test_invalid_or_stale_inputs_never_reach_mutation(self):
        from bootstrap import foundation as f
        from dataclasses import replace
        from unittest import mock
        with tempfile.TemporaryDirectory() as directory:
            settings = f.Settings(Path(directory), '192.168.50.10', '172.28.0.0/24', os.getuid(), os.getgid())
            approval = f.plan(settings)['approval']
            for bad in (replace(settings, ingress='0.0.0.0'), replace(settings, ingress='127.0.0.1'),
                        replace(settings, ingress='203.0.113.1'), replace(settings, routing_subnet='0.0.0.0/0'),
                        replace(settings, routing_subnet='192.168.50.0/24'), replace(settings, uid=True),
                        replace(settings, routing_subnet='172.28.0.1/24')):
                with self.subTest(settings=bad), mock.patch.object(f.Runtime, 'run', side_effect=AssertionError('unexpected process')):
                    with self.assertRaises(ValueError if bad.ingress in {'0.0.0.0','127.0.0.1','203.0.113.1'} or bad.routing_subnet == '172.28.0.1/24' else f.FoundationError):
                        f.plan(bad)
            with self.assertRaisesRegex(f.FoundationError, 'approval'):
                f.prepare(replace(settings, ingress='192.168.50.11'), approval=approval)
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_subprocess_error_discards_diagnostics_and_ambient_credentials(self):
        from bootstrap import foundation as f
        from unittest import mock
        import subprocess
        import secrets
        sentinel = secrets.token_urlsafe(48)
        result = subprocess.CompletedProcess((), 1, sentinel.encode(), sentinel.encode())
        with mock.patch.dict(os.environ, {'REPLACED_SECRET': sentinel, 'DOCKER_HOST': 'REPLACED-remote'}), mock.patch(
                'bootstrap.foundation.subprocess.run', return_value=result) as run:
            with self.assertRaises(f.FoundationError) as caught:
                f.Runtime().run(('docker', 'info'))
        self.assertNotIn(sentinel, str(caught.exception))
        self.assertNotIn(sentinel, repr(run.call_args.kwargs['env']))
        self.assertNotIn('DOCKER_HOST', run.call_args.kwargs['env'])

    def test_approval_precedes_every_write(self):
        self.assertIsNotNone(importlib.util.find_spec('bootstrap.foundation'),
                             'foundation preparation is not implemented')
        from bootstrap import foundation as f
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            settings = f.Settings(root, '192.168.50.10', '172.28.0.0/24', 1000, 1000)
            with self.assertRaisesRegex(f.FoundationError, 'approval'):
                f.prepare(settings, approval=None)
            self.assertEqual(list(root.iterdir()), [])


if __name__ == '__main__':
    unittest.main()
