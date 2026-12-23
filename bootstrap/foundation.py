"""Bounded fixed-LAN foundation operations (not the released installer).

Preparation alone configures Arcane/Homarr. Explicit startup verifies Arcane
administrator login or Homarr availability only (not onboarding or user access).
No boot-time projection is installed; a missing generation requires recovery.
"""
from dataclasses import dataclass
from pathlib import Path
import secrets
import hashlib
import importlib.util
import ipaddress
import json
import os
import stat
import sys
import shutil
import subprocess
import pty
import re
import select
import termios
import time
import ssl
import socket
import http.client
from http.cookies import CookieError, SimpleCookie
from urllib.parse import urlsplit

SAFE_ENV = {'PATH': '/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin',
            'HOME': '/nonexistent', 'LANG': 'C', 'LC_ALL': 'C'}
from bootstrap import secret_custody as custody_api

SOURCE = Path(__file__).resolve().parents[1]


def _module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


routes = _module('wildstone_foundation_routes', SOURCE / 'platform/caddy/routes.py')

IDENTITY_TOKENS = (
    'lldap-jwt-secret', 'lldap-key-seed', 'lldap-bind-password',
    'authelia-session-secret', 'authelia-storage-encryption-key',
    'authelia-reset-password-jwt-secret', 'authelia-oidc-hmac-secret',
    'homarr-oidc-client-secret', 'homarr-auth-secret',
)
SECRET_PATHS = frozenset('identity/' + name for name in IDENTITY_TOKENS) | {
    'identity/authelia-oidc-jwks.pem', 'identity/homarr-oidc-client-secret-digest',
    'identity/homarr-encryption-key', 'arcane/encryption-key',
}


def generate_document(crypto):
    """Generate exactly one complete custody-schema document in memory."""
    files = {'identity/' + name: secrets.token_urlsafe(48) for name in IDENTITY_TOKENS}
    files['identity/homarr-encryption-key'] = secrets.token_hex(32)
    files['arcane/encryption-key'] = secrets.token_hex(32)
    files['identity/authelia-oidc-jwks.pem'] = crypto.signing_key()
    files['identity/homarr-oidc-client-secret-digest'] = crypto.client_digest(
        files['identity/homarr-oidc-client-secret'])
    return {'schema_version': 1, 'files': [
        {'path': path, 'content': content} for path, content in sorted(files.items())]}


class FoundationError(RuntimeError):
    """Redacted foundation refusal; never include subprocess diagnostics."""


class Runtime:
    """Standard tools only; acquisition/pinning needs separate reviewed policy."""

    def run(self, argv, *, stdin=None, timeout=180):
        try:
            result = subprocess.run(tuple(argv), input=stdin, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, env=SAFE_ENV, timeout=timeout,
                                    check=False, close_fds=True)
            if result.returncode or len(result.stdout) > 4 * 1024 * 1024:
                raise FoundationError('foundation subprocess failed')
            return result.stdout
        except (OSError, subprocess.TimeoutExpired):
            raise FoundationError('foundation subprocess unavailable or timed out') from None

    def signing_key(self):
        return self.run(('openssl', 'genpkey', '-algorithm', 'RSA', '-pkeyopt',
                         'rsa_keygen_bits:2048'), timeout=60).decode('ascii')

    def client_digest(self, password):
        """Promoted minimal hidden-PTY Authelia helper; no secret in argv/env."""
        image = re.search(r'  authelia:\n    image: (\S+)',
                          (SOURCE / 'platform/identity/compose.yaml').read_text()).group(1)
        name = 'wildstone-foundation-digest-' + secrets.token_hex(12)
        master = slave = -1
        process = None
        created = False
        output = bytearray()
        try:
            self.run(('docker', 'create', '--pull', 'never', '--name', name, '-i', '-t', '--platform',
                      'linux/amd64', '--entrypoint', '/app/authelia', image,
                      'crypto', 'hash', 'generate', 'argon2', '--no-confirm',
                      '--profile', 'low-memory'), timeout=180)
            created = True
            master, slave = pty.openpty()
            # A fresh PTY has zero dimensions. Docker propagates that size and
            # Authelia wraps the prompt per character, defeating prompt detection.
            termios.tcsetwinsize(slave, (24, 120))
            attributes = termios.tcgetattr(slave)
            attributes[3] &= ~termios.ECHO
            termios.tcsetattr(slave, termios.TCSANOW, attributes)
            process = subprocess.Popen(['docker', 'start', '-ai', name], stdin=slave,
                                       stdout=slave, stderr=slave, env=SAFE_ENV, close_fds=True)
            os.close(slave)
            slave = -1
            deadline = time.monotonic() + 180
            sent = False
            while time.monotonic() < deadline:
                ready, _, _ = select.select([master], [], [], 1)
                if ready:
                    try:
                        chunk = os.read(master, 4096)
                    except OSError:
                        chunk = b''
                    if not chunk:
                        break
                    output.extend(chunk)
                    if len(output) > 65536:
                        raise FoundationError('digest output exceeded limit')
                    if not sent and b'Password' in output:
                        os.write(master, password.encode() + b'\r')
                        sent = True
                elif process.poll() is not None:
                    break
            if process.poll() is None:
                process.wait(timeout=5)
            matches = re.findall(rb'\$argon2id\$[^\s\r\n]+', output)
            if process.returncode or not sent or len(matches) != 1 or password.encode() in output:
                raise FoundationError('private client digest failed')
            return matches[0].decode('ascii')
        except (OSError, subprocess.TimeoutExpired, UnicodeError):
            raise FoundationError('private client digest failed') from None
        finally:
            if process is not None and process.poll() is None:
                process.kill()
                process.wait(timeout=5)
            if slave >= 0:
                os.close(slave)
            if master >= 0:
                os.close(master)
            if created:
                self.run(('docker', 'rm', '-f', name), timeout=30)

    def ensure_network(self, settings):
        present = self.run(('docker', 'network', 'ls', '--filter', 'name=^wildstone-routing$',
                            '--format', '{{.ID}}'))
        if not present.strip():
            self.run(('docker', 'network', 'create', '--driver', 'bridge', '--subnet',
                      settings.routing_subnet, '--label', 'wildstone.foundation=1', 'wildstone-routing'))
        try:
            entries = json.loads(self.run(('docker', 'network', 'inspect', 'wildstone-routing')))
            if len(entries) != 1:
                raise ValueError
            network = entries[0]
            if (network['Name'] != 'wildstone-routing' or network['Driver'] != 'bridge'
                    or network['Internal'] is not False
                    or network['Labels'].get('wildstone.foundation') != '1'
                    or len(network['IPAM']['Config']) != 1
                    or network['IPAM']['Config'][0]['Subnet'] != settings.routing_subnet):
                raise ValueError
        except (ValueError, KeyError, TypeError):
            raise FoundationError('routing network conflict') from None

    def compose(self, settings, project, *arguments):
        if project not in ('identity', 'caddy', 'arcane', 'homarr'):
            raise FoundationError('unknown project')
        path = _layout(settings).repo / 'projects' / project
        return self.run(('docker', 'compose', '--project-directory', str(path),
                         '--env-file', str(path / '.env'), '-f', str(path / 'compose.yaml'),
                         *arguments), timeout=240)

    def start_service(self, settings, project, service):
        bounded = ('--no-deps', '--pull', 'never')
        self.compose(settings, project, 'up', '-d', '--no-recreate', '--wait',
                     '--wait-timeout', '180', *bounded, service)
        self.service_health(settings, project, service)

    def service_health(self, settings, project, service):
        identifier = self.compose(settings, project, 'ps', '-q', service).decode().strip()
        if not identifier or len(identifier.split()) != 1:
            raise FoundationError('service readback missing')
        try:
            observed = json.loads(self.run(('docker', 'inspect', identifier)))
            if (len(observed) != 1 or observed[0]['State']['Running'] is not True
                    or observed[0]['State']['Health']['Status'] != 'healthy'):
                raise ValueError
        except (KeyError, TypeError, ValueError):
            raise FoundationError('service health readback failed') from None

    def verify_basic(self, settings):
        self.check_projects(settings, projects=('identity', 'caddy', 'arcane', 'homarr'))
        for project, service in (('identity', 'lldap'), ('caddy', 'caddy'), ('identity', 'authelia'),
                                 ('arcane', 'arcane'), ('homarr', 'homarr')):
            self.service_health(settings, project, service)
        self.probe_issuer(settings)
        self.probe_arcane_handoff(settings)
        self.probe_homarr(settings)
        if settings.access_profile == 'hostname-native':
            self.probe_launchpad(settings)

    def probe_launchpad(self, settings):
        """Verify served launch links and public certificate, not a browser session."""
        expected = (
            ('/', routes.render_landing_page(
                settings.ingress, manifest=_route_manifest(), native=True).encode()),
            ('/wildstone-local-root.crt', (_layout(settings).repo / 'platform/caddy/wildstone-local-root.crt').read_bytes()),
        )
        try:
            for path, body in expected:
                connection = http.client.HTTPConnection(settings.ingress, 80, timeout=10)
                try:
                    connection.request('GET', path)
                    response = connection.getresponse()
                    if response.status != 200 or response.read(65537) != body:
                        raise ValueError
                finally:
                    connection.close()
            return {'launchpad_verified': True}
        except (OSError, ValueError, http.client.HTTPException):
            raise FoundationError('IP launchpad/public certificate readback failed') from None

    def check_projects(self, settings, *, projects=('identity', 'caddy')):
        for project in projects:
            try:
                hashes = dict(line.split() for line in self.compose(
                    settings, project, 'config', '--hash', '*').decode().splitlines())
                identifiers = self.compose(settings, project, 'ps', '-a', '-q').decode().split()
                observed = json.loads(self.run(('docker', 'inspect', *identifiers))) if identifiers else []
                if len(observed) != len(identifiers):
                    raise ValueError
                if project in ('arcane', 'homarr'):
                    image = re.search(r'^    image: (\S+)$', (
                        SOURCE / 'platform' / project / 'compose.yaml').read_text(), re.M).group(1)
                    local = json.loads(self.run(('docker', 'image', 'inspect', image)))
                    if len(local) != 1 or not isinstance(local[0]['Id'], str) or not local[0]['Id']:
                        raise ValueError
                seen = set()
                for entry in observed:
                    labels = entry['Config']['Labels']
                    service = labels['com.docker.compose.service']
                    if (service in seen or service not in hashes
                            or labels['com.docker.compose.project'] != 'wildstone-' + project
                            or labels['com.docker.compose.config-hash'] != hashes[service]):
                        raise ValueError
                    if project in ('arcane', 'homarr'):
                        if (service != project or entry['Config']['Image'] != image
                                or entry['Image'] != local[0]['Id']
                                or entry['HostConfig']['PortBindings'] not in ({}, None)
                                or any(entry['NetworkSettings']['Ports'].values())):
                            raise ValueError
                    seen.add(service)
            except (ValueError, TypeError, KeyError):
                raise FoundationError('existing Compose container conflict') from None

    def owner_opener(self, settings, *, _endpoint_only=False):
        """Root-only bootstrap transport, never a new administration listener.

        Engine 29 can suppress publication on an internal-only bridge. Keep
        the public client loopback-only; bind this private seam to Docker's
        exact canonical container/network instead of accepting an address.
        """
        from contextlib import contextmanager
        if os.geteuid() != 0 or settings.root != Path('/'):
            raise FoundationError('Owner transport requires canonical host root')
        self.check_projects(settings, projects=('identity',))
        identifier = self.compose(settings, 'identity', 'ps', '-q', 'lldap').decode().strip()
        if not re.fullmatch(r'[0-9a-f]{64}', identifier):
            raise FoundationError('Owner transport container ambiguous')

        def endpoint():
            try:
                if os.geteuid() != 0:
                    raise ValueError
                entries = json.loads(self.run(('docker', 'inspect', identifier)))
                if len(entries) != 1:
                    raise ValueError
                entry = entries[0]
                labels = entry['Config']['Labels']
                networks = entry['NetworkSettings']['Networks']
                bindings = [{'HostIp': '127.0.0.1', 'HostPort': '17170'}]
                if (entry['Id'] != identifier or entry['State']['Running'] is not True
                        or entry['State']['Health']['Status'] != 'healthy'
                        or labels['com.docker.compose.project'] != 'wildstone-identity'
                        or labels['com.docker.compose.service'] != 'lldap'
                        or entry['HostConfig']['PortBindings'] != {'17170/tcp': bindings}
                        or set(networks) != {'wildstone-identity_identity'}):
                    raise ValueError
                attachment = networks['wildstone-identity_identity']
                network_id = attachment['NetworkID']
                if not re.fullmatch(r'[0-9a-f]{64}', network_id):
                    raise ValueError
                records = json.loads(self.run(('docker', 'network', 'inspect', network_id)))
                if len(records) != 1:
                    raise ValueError
                network = records[0]
                address = ipaddress.IPv4Address(attachment['IPAddress'])
                subnet = ipaddress.IPv4Network(network['IPAM']['Config'][0]['Subnet'])
                if (network['Id'] != network_id or network['Name'] != 'wildstone-identity_identity'
                        or network['Driver'] != 'bridge' or network['Internal'] is not True
                        or network['Labels']['com.docker.compose.project'] != 'wildstone-identity'
                        or network['Labels']['com.docker.compose.network'] != 'identity'
                        or len(network['IPAM']['Config']) != 1
                        or not any(address in ipaddress.IPv4Network(cidr) for cidr in
                                   ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16'))
                        or address not in subnet or address in (subnet.network_address, subnet.broadcast_address)
                        or network['Containers'][identifier]['IPv4Address'] != str(address) + '/' + str(subnet.prefixlen)):
                    raise ValueError
                published = entry['NetworkSettings']['Ports'].get('17170/tcp')
                if published not in (None, bindings):
                    raise ValueError
                return str(address), network_id, published is None
            except (ValueError, KeyError, TypeError, IndexError):
                raise FoundationError('Owner transport endpoint conflict') from None

        pinned = endpoint()
        if _endpoint_only:
            return pinned[0]
        if not pinned[2]:
            return None  # Normal loopback transport; no fallback on connection errors.

        @contextmanager
        def open_request(request, *, timeout):
            if (request.full_url not in ('http://127.0.0.1:17170/auth/simple/login',
                                         'http://127.0.0.1:17170/api/graphql')
                    or request.get_method() != 'POST' or timeout != 5):
                raise FoundationError('Owner transport request refused')
            if endpoint() != pinned:
                raise FoundationError('Owner transport endpoint changed')
            # HTTPConnection uses neither proxy environment nor redirect handlers.
            connection = http.client.HTTPConnection(pinned[0], 17170, timeout=5)
            try:
                headers = dict(request.header_items())
                headers['Connection'] = 'close'
                connection.request('POST', urlsplit(request.full_url).path,
                                   body=request.data, headers=headers)
                yield connection.getresponse()
            finally:
                connection.close()
        return open_request

    def lldap_handoff(self, settings):
        """Verify the canonical host-private UI and resolve an operator SSH tunnel."""
        address = self.owner_opener(settings, _endpoint_only=True)
        connection = http.client.HTTPConnection(address, 17170, timeout=5)
        try:
            connection.request('GET', '/')
            if connection.getresponse().status != 200:
                raise FoundationError('LLDAP private UI unavailable')
        except (OSError, http.client.HTTPException):
            raise FoundationError('LLDAP private UI unavailable') from None
        finally:
            connection.close()
        return {'tunnel_command': 'ssh -N -L 127.0.0.1:17170:' + address +
                ':17170 SSH_USER@' + settings.ingress, 'private_ui_verified': True}

    def export_root(self, settings):
        payload = self.compose(settings, 'caddy', 'exec', '-T', 'caddy', 'cat',
                               '/data/caddy/pki/authorities/local/root.crt')
        try:
            text = payload.decode('ascii')
            if not re.fullmatch(r'-----BEGIN CERTIFICATE-----\n[A-Za-z0-9+/=\n]+-----END CERTIFICATE-----\n?', text):
                raise ValueError
            ssl.PEM_cert_to_DER_cert(text)
        except (ValueError, UnicodeError):
            raise FoundationError('public Caddy root is not a single certificate') from None
        target = _layout(settings).repo / 'platform/caddy/wildstone-local-root.crt'
        _safe_components(target)
        if target.exists():
            if target.read_bytes() != payload or stat.S_IMODE(target.stat().st_mode) != 0o644:
                raise FoundationError('public root conflict')
            return target
        temporary = target.with_name('.public-root-' + secrets.token_hex(12))
        try:
            _write_new(temporary, payload, 0o644)
            # Publish complete public bytes without replacing an unexpected file.
            os.link(temporary, target, follow_symlinks=False)
            descriptor = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        finally:
            temporary.unlink(missing_ok=True)
        if target.read_bytes() != payload:
            raise FoundationError('public root readback failed')
        return target

    def probe_issuer(self, settings):
        """Explicit ingress connection, verified hostname/SNI and public-root TLS.

        This proves routing/trust, not that household DNS or client trust is set.
        No redirects, proxies, alternate authorities or insecure TLS fallback.
        """
        host = route_inventory()['auth'].host
        issuer = 'https://' + host
        trust = _layout(settings).repo / 'platform/caddy/wildstone-local-root.crt'
        try:
            context = ssl.create_default_context(cafile=str(trust))

            def unique(pairs):
                value = {}
                for key, item in pairs:
                    if key in value:
                        raise ValueError
                    value[key] = item
                return value

            def get(path):
                connection = http.client.HTTPSConnection(host, 443, context=context, timeout=10)
                try:
                    with socket.create_connection((settings.ingress, 443), timeout=10) as raw:
                        connection.sock = context.wrap_socket(raw, server_hostname=host)
                        connection.request('GET', path, headers={'Accept': 'application/json'})
                        response = connection.getresponse()
                        payload = response.read(1024 * 1024 + 1)
                        if response.status != 200 or len(payload) > 1024 * 1024:
                            raise ValueError
                        return json.loads(payload, object_pairs_hook=unique,
                                          parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
                finally:
                    connection.close()

            discovery = get('/.well-known/openid-configuration')
            if discovery.get('issuer') != issuer:
                raise ValueError
            uri = urlsplit(discovery['jwks_uri'])
            if (uri.scheme != 'https' or uri.netloc != host or not uri.path.startswith('/')
                    or uri.path.startswith('//') or uri.query or uri.fragment):
                raise ValueError
            jwks = get(uri.path)
            keys = jwks['keys']
            if (not isinstance(keys, list) or not 1 <= len(keys) <= 16
                    or not any(key.get('kty') == 'RSA' and key.get('alg') == 'RS256'
                               and key.get('use') == 'sig' and key.get('kid')
                               and key.get('n') and key.get('e') for key in keys)):
                raise ValueError
            return {'issuer': issuer, 'jwks_verified': True}
        except (OSError, ValueError, KeyError, TypeError, AttributeError, http.client.HTTPException):
            raise FoundationError('trusted issuer discovery/JWKS readback failed') from None

    def probe_arcane_handoff(self, settings):
        """Read only pinned public auth settings over the trusted HTTPS route."""
        return self.probe_arcane(settings, _handoff=True)

    def probe_arcane(self, settings, *, password=None, _handoff=False):
        """Supported v3.2.1 login + authenticated /me, never password mutation.

        Source: getarcaneapp/arcane tag v3.2.1 (commit e48ad82dc0ff0531e909bf86006a251b4112b416),
        backend/internal/auth/{module,handler}.go and types/{auth,user}.go.
        The existing real_arcane_smoke uses these same login/me endpoints.
        Login writes session/last-login/activity state; an uncertain response
        is not retried here and never authorizes a reset or database repair.
        """
        origin = urlsplit(service_origins(settings)['arcane'])
        host, port = origin.hostname, origin.port or 443
        try:
            trust = _layout(settings).repo / 'platform/caddy/wildstone-local-root.crt'
            context = ssl.create_default_context(cafile=str(trust))

            def unique(pairs):
                value = {}
                for key, item in pairs:
                    if key in value:
                        raise ValueError
                    value[key] = item
                return value

            def request(method, path, *, body=None, auth=None):
                connection = http.client.HTTPSConnection(host, port, context=context, timeout=10)
                try:
                    with socket.create_connection((settings.ingress, port), timeout=10) as raw:
                        connection.sock = context.wrap_socket(raw, server_hostname=host)
                        # Password verification can be CPU-bound on a supported
                        # small host. Keep connect/TLS and other reads at 10s;
                        # allow only this login response 30s, with no retry.
                        connection.sock.settimeout(30 if method == 'POST' and path == '/api/auth/login' else 10)
                        headers = {'Accept': 'application/json', **(auth or {})}
                        if body is not None:
                            headers['Content-Type'] = 'application/json'
                        connection.request(method, path, body=body, headers=headers)
                        response = connection.getresponse()
                        payload = response.read(65537)
                        if response.status != 200 or len(payload) > 65536:
                            raise ValueError
                        document = json.loads(payload, object_pairs_hook=unique,
                            parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
                        if not isinstance(document, dict):
                            raise ValueError
                        return document, response.getheaders()
                finally:
                    connection.close()

            # Verify the independent auth boundary before sending any credential.
            public, _ = request('GET', '/api/agents/0/settings/public')
            rows = [row for row in public['settings'] if row.get('key') == 'oidcEnabled']
            if len(rows) != 1 or not (rows[0].get('value') is False or rows[0].get('value') == 'false'):
                raise ValueError
            if _handoff:
                local = [row for row in public['settings'] if row.get('key') == 'authLocalEnabled']
                if len(local) != 1 or not (local[0].get('value') is True or local[0].get('value') == 'true'):
                    raise ValueError
                return {'local_auth_enabled': True, 'oidc_disabled': True}
            # Optional diagnostic only: caller supplies a privately acquired credential.
            if not isinstance(password, str) or not password or len(password) > 4096:
                raise ValueError
            document, headers = request('POST', '/api/auth/login', body=json.dumps({
                'username': 'wildstone-operator', 'password': password}).encode())
            data = document['data']
            if (not isinstance(data, dict) or document.get('success') is not True
                    or data.get('success') is not True or data.get('status') != 'authenticated'):
                raise ValueError
            token = data.get('token')
            cookies = SimpleCookie()
            for key, value in headers:
                if key.lower() == 'set-cookie':
                    cookies.load(value)
            # Only access-session cookies, not refresh cookies or arbitrary headers.
            session = '; '.join(name + '=' + morsel.coded_value for name, morsel in cookies.items()
                if re.fullmatch(r'(?:__Host-token|token)(?:\.[1-3])?', name) and morsel.value)
            auth = ({'Cookie': session} if session else
                    {'Authorization': 'Bearer ' + token} if isinstance(token, str) and token else None)
            if auth is None:
                raise ValueError
            me, _ = request('GET', '/api/auth/me', auth=auth)
            user = me['data']
            if (user['username'] != 'wildstone-operator' or user['isGlobalAdmin'] is not True
                    or not isinstance(user['permissionsByEnv']['global'], list)):
                raise ValueError
            return {'admin_verified': True}
        except (OSError, ValueError, KeyError, TypeError, AttributeError, CookieError, http.client.HTTPException):
            raise FoundationError('Arcane administrator login readback failed; inspect before retry') from None

    def probe_homarr(self, settings):
        """Verify ingress/SNI/root trust and pinned health, never session/onboarding.

        homarr-labs/homarr v2.15.0, ae07400d304f5ed2f36763cfbc6b1d3f5565f957:
        apps/nextjs/src/app/api/health/{live,ready}/route.ts. Live checks the
        database heartbeat and Redis; ready returns an empty 200. Neither is
        proof of onboarding, Owner permissions or a user's DNS/client trust.
        """
        host = urlsplit(service_origins(settings)['homarr']).hostname
        trust = _layout(settings).repo / 'platform/caddy/wildstone-local-root.crt'
        try:
            context = ssl.create_default_context(cafile=str(trust))

            def unique(pairs):
                value = {}
                for key, item in pairs:
                    if key in value:
                        raise ValueError
                    value[key] = item
                return value

            def get(path):
                connection = http.client.HTTPSConnection(host, 443, context=context, timeout=10)
                try:
                    with socket.create_connection((settings.ingress, 443), timeout=10) as raw:
                        connection.sock = context.wrap_socket(raw, server_hostname=host)
                        connection.request('GET', path, headers={'Accept': 'application/json'})
                        response = connection.getresponse()
                        payload = response.read(65537)
                        if response.status != 200 or len(payload) > 65536:
                            raise ValueError
                        return payload
                finally:
                    connection.close()

            live = json.loads(get('/api/health/live'), object_pairs_hook=unique,
                parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
            if (live['status'] != 'healthy' or any(live['healthChecks'][name]['status'] != 'healthy'
                    for name in ('database', 'redis'))):
                raise ValueError
            if get('/api/health/ready') != b'':
                raise ValueError
            return {'available_verified': True}
        except (OSError, ValueError, KeyError, TypeError, AttributeError, http.client.HTTPException):
            raise FoundationError('trusted Homarr availability readback failed') from None

    def check_dependencies(self):
        for name in ('sops', 'age-keygen', 'openssl', 'docker', 'git'):
            if shutil.which(name) is None:
                raise FoundationError('reviewed dependency unavailable: ' + name)


@dataclass(frozen=True)
class Settings:
    root: Path
    ingress: str
    routing_subnet: str
    uid: int
    gid: int
    access_profile: str = 'hostname-native'


def _route_manifest():
    """Return the single source-owned foundation hostname inventory."""
    return routes.Manifest(1, 'internal', (
        routes.Route('auth', 'auth.wildstone.home.arpa', 'wildstone-auth:9091'),
        routes.Route('homarr', 'wildstone.home.arpa', 'household-hub:7575'),
        routes.Route('arcane', 'arcane.wildstone.home.arpa', 'wildstone-arcane:3552'),
    ))


def route_inventory(manifest=None):
    """Export one validated manifest snapshot keyed by required route name."""
    snapshot = _route_manifest() if manifest is None else manifest
    inventory = {route.name: route for route in snapshot.routes}
    if len(inventory) != len(snapshot.routes) or set(inventory) != {'auth', 'homarr', 'arcane'}:
        raise FoundationError('foundation route inventory conflict')
    return inventory


def service_origins(settings, *, manifest=None):
    """Source-owned authentication/origin policy, never arbitrary browser input."""
    routes.validate_ingress_address(settings.ingress)
    if settings.access_profile not in ('hostname-native', 'commissioned-oidc'):
        raise FoundationError('unknown foundation access profile')
    inventory = route_inventory(manifest)
    return {name: 'https://' + inventory[name].host for name in ('homarr', 'arcane')}


def naming_handoff(settings):
    """Return terminal/link/DNS naming from one manifest snapshot."""
    manifest = _route_manifest()
    route_inventory(manifest)
    address = routes.validate_ingress_address(settings.ingress)
    return {
        'origins': service_origins(settings, manifest=manifest),
        'dns_records': routes.render_dnsmasq_fragment(manifest, address).splitlines(),
    }


def _layout(settings):
    return custody_api.Layout(settings.root / 'srv/wildstone/config',
                              settings.root / 'var/lib/wildstone/custody/age.key',
                              settings.root / 'run/wildstone/secrets')


def _configuration(settings, *, manifest=None):
    manifest = _route_manifest() if manifest is None else manifest
    route_inventory(manifest)
    address = routes.validate_ingress_address(settings.ingress)
    origins = service_origins(settings, manifest=manifest)
    subnet = ipaddress.IPv4Network(settings.routing_subnet, strict=True)
    if not any(subnet.subnet_of(net) for net in routes.PRIVATE_IPV4_NETWORKS):
        raise FoundationError('routing subnet must be RFC1918')
    if address in subnet:
        raise FoundationError('routing subnet overlaps ingress')
    if any(type(value) is not int or not 0 <= value <= 2147483647
           for value in (settings.uid, settings.gid)):
        raise FoundationError('explicit numeric ownership required')
    root = Path(settings.root)
    if not root.is_absolute() or str(root) != os.path.normpath(root) or any(
            c not in '/abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-' for c in str(root)):
        raise FoundationError('unsafe root')
    layout = _layout(settings)
    config = {layout.repo / 'projects' / project / 'compose.yaml':
              (SOURCE / 'platform' / project / 'compose.yaml').read_bytes()
              for project in ('identity', 'caddy', 'homarr', 'arcane')}
    common = {'WILDSTONE_ROUTING_NETWORK': 'wildstone-routing'}
    secret_vars = {
        'LLDAP_JWT_SECRET_FILE': 'lldap-jwt-secret', 'LLDAP_KEY_SEED_FILE': 'lldap-key-seed',
        'LLDAP_BIND_PASSWORD_FILE': 'lldap-bind-password',
        'AUTHELIA_SESSION_SECRET_FILE': 'authelia-session-secret',
        'AUTHELIA_STORAGE_ENCRYPTION_KEY_FILE': 'authelia-storage-encryption-key',
        'AUTHELIA_RESET_PASSWORD_JWT_SECRET_FILE': 'authelia-reset-password-jwt-secret',
        'AUTHELIA_OIDC_HMAC_SECRET_FILE': 'authelia-oidc-hmac-secret',
        'AUTHELIA_OIDC_JWKS_FILE': 'authelia-oidc-jwks.pem',
        'HOMARR_OIDC_CLIENT_SECRET_DIGEST_FILE': 'homarr-oidc-client-secret-digest',
        'HOMARR_OIDC_CLIENT_SECRET_FILE': 'homarr-oidc-client-secret',
        'HOMARR_AUTH_SECRET_FILE': 'homarr-auth-secret',
        'HOMARR_ENCRYPTION_KEY_FILE': 'homarr-encryption-key',
    }
    state = root / 'srv/wildstone/platform'
    envs = {
        'identity': {'LLDAP_DATA_PATH': state / 'identity/lldap',
                     'AUTHELIA_DATA_PATH': state / 'identity/authelia',
                     'AUTHELIA_CONFIG_PATH': layout.repo / 'platform/identity'},
        'caddy': {'CADDY_UID': settings.uid, 'CADDY_GID': settings.gid,
                  'WILDSTONE_INGRESS_BIND_ADDRESS': address,
                  'WILDSTONE_HTTP_PORT': 80, 'WILDSTONE_HTTPS_PORT': 443,
                  'CADDY_CONFIG_DIR': layout.repo / 'platform/caddy',
                  'CADDY_DATA_PATH': state / 'caddy/data',
                  'CADDY_RUNTIME_CONFIG_PATH': state / 'caddy/config'},
        'homarr': {'HOMARR_APPDATA_PATH': state / 'homarr/appdata',
                   'WILDSTONE_HOMARR_AUTH_PROVIDERS': ('credentials' if settings.access_profile == 'hostname-native' else 'oidc'),
                   'WILDSTONE_HOMARR_AUTH_URL': origins['homarr'],
                   'CADDY_PUBLIC_ROOT_CA_FILE': layout.repo / 'platform/caddy/wildstone-local-root.crt'},
        # Root-owned 0600 Compose file secrets retain their host ownership.
        # Arcane's supported root runtime can read them after identity setup;
        # it already has host-root authority through the direct Docker socket.
        # Caddy's runtime and durable directory ownership remain independent.
        'arcane': {'PUID': 0, 'PGID': 0,
                   'WILDSTONE_ARCANE_APP_URL': origins['arcane'],
                   'ARCANE_TRUSTED_PROXIES': subnet, 'ARCANE_DATA_PATH': state / 'arcane/data',
                   'ARCANE_ENCRYPTION_KEY_FILE': layout.runtime / 'current/arcane/encryption-key'},
    }
    for project in ('identity', 'homarr'):
        for variable, name in secret_vars.items():
            if (project == 'homarr') == (name in {'homarr-oidc-client-secret', 'homarr-auth-secret', 'homarr-encryption-key'}):
                envs[project][variable] = layout.runtime / 'current/identity' / name
    for project, values in envs.items():
        config[layout.repo / 'projects' / project / '.env'] = ''.join(
            f'{key}={value}\n' for key, value in sorted((common | values).items())).encode()
    config[layout.repo / 'platform/identity/configuration.yml'] = (
        SOURCE / 'platform/identity/config/configuration.yml').read_bytes()
    config[layout.repo / 'platform/caddy/Caddyfile'] = routes.render_caddyfile(
        manifest, ingress=str(address), native=True).encode()
    config[layout.repo / 'platform/caddy/dnsmasq.conf'] = routes.render_dnsmasq_fragment(manifest, address).encode()
    config[layout.repo / 'platform/caddy/routes.json'] = json.dumps({
        'schema_version': 1, 'certificate_mode': 'internal',
        'routes': [vars(route) for route in manifest.routes]}, sort_keys=True).encode()
    return config


def plan(settings):
    """Read-only, exact-input/config-byte-bound approval; no tool acquisition."""
    manifest = _route_manifest()
    inventory = route_inventory(manifest)
    config = _configuration(settings, manifest=manifest)
    payload = json.dumps({str(path): hashlib.sha256(value).hexdigest()
                          for path, value in sorted(config.items())}, sort_keys=True).encode()
    # Include network/ownership even when a future canonical Compose stops using one.
    payload += repr(settings).encode()
    payload += hashlib.sha256(Path(__file__).read_bytes()).digest()
    layout = _layout(settings)
    dns_records = routes.render_dnsmasq_fragment(
        manifest, routes.validate_ingress_address(settings.ingress))
    return {'approval': hashlib.sha256(payload).hexdigest(),
            'ownership': {'uid': settings.uid, 'gid': settings.gid},
            'arcane_runtime_identity': {'uid': 0, 'gid': 0},
            'secret_paths': sorted(SECRET_PATHS),
            'custody': {'repo': str(layout.repo), 'identity': str(layout.identity),
                        'runtime': str(layout.runtime), 'document': 'foundation.sops.json'},
            'temporary_helper': 'pinned authelia private-PTY client digest generation',
            'images': sorted({image for path, content in config.items() if path.name == 'compose.yaml'
                              for image in re.findall(r'^    image: (\S+)$', content.decode(), re.M)}),
            'state_paths': [str(settings.root / 'srv/wildstone/platform' / name) for name in (
                'identity/lldap', 'identity/authelia', 'caddy/data', 'caddy/config', 'homarr/appdata', 'arcane/data')],
            'files': [str(path) for path in sorted(config)],
            'routing_subnet': settings.routing_subnet,
            'landing_url': 'http://' + settings.ingress + '/',
            'access_profile': settings.access_profile,
            'hostname_inventory': {name: route.host for name, route in inventory.items()},
            'service_origins': service_origins(settings, manifest=manifest),
            'dns_records': dns_records,
            'ingress_tcp_ports': [80, 443],
            'landing_scope': 'read-only numeric bootstrap; named HTTPS requires private DNS and verified client CA trust',
            'startup': ['lldap', 'caddy', 'authelia'],
            'configured_only': ['arcane', 'homarr'], 'reboot_qualified': False,
            'gates': ['private DNS and client trust', 'independent age escrow/backup',
                      'Homarr/Arcane onboarding', 'boot-time secret reprojection']}


def _safe_components(path):
    current = Path(path.anchor)
    for part in path.parts[1:]:
        current /= part
        if current.is_symlink():
            raise FoundationError('unexpected symlink')
        if current.exists() and current != path and not current.is_dir():
            raise FoundationError('unexpected path component')


def _write_new(path, value, mode=0o600):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    with os.fdopen(fd, 'wb') as stream:
        # Set exact intended permissions on this new file, independent of umask.
        os.fchmod(stream.fileno(), mode)
        stream.write(value)
        stream.flush()
        os.fsync(stream.fileno())


def verify(settings, *, custody=None):
    """Read back exact configuration and same-boot complete secret generation."""
    layout = _layout(settings)
    custody = custody_api.SopsRunner() if custody is None else custody
    try:
        for path, value in _configuration(settings).items():
            _safe_components(path)
            metadata = path.stat()
            is_project = path.is_relative_to(layout.repo / 'projects')
            mode = 0o644 if path.name == 'Caddyfile' else (0o640 if is_project else 0o600)
            if (not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1
                    or metadata.st_size != len(value)
                    or stat.S_IMODE(metadata.st_mode) != mode
                    or (is_project and metadata.st_gid != settings.gid)
                    or metadata.st_uid != os.geteuid() or path.read_bytes() != value):
                raise FoundationError('configuration conflict')
        for directory in [layout.repo / 'projects', *(layout.repo / 'projects' / project
                          for project in ('identity', 'caddy', 'homarr', 'arcane'))]:
            _safe_components(directory)
            metadata = directory.stat()
            if (stat.S_IMODE(metadata.st_mode) != 0o750 or metadata.st_uid != os.geteuid()
                    or metadata.st_gid != settings.gid):
                raise FoundationError('project directory permission conflict')
        for project in ('identity', 'caddy', 'homarr', 'arcane'):
            if {p.name for p in (layout.repo / 'projects' / project).iterdir()} != {'compose.yaml', '.env'}:
                raise FoundationError('unexpected project file')
        if {p.name for p in (layout.repo / 'secrets').iterdir()} != {'foundation.sops.json'}:
            raise FoundationError('unexpected secret document')
        custody_api.verify_repository(layout, custody)
        document = json.loads(custody.decrypt(
            (layout.repo / 'secrets/foundation.sops.json').read_bytes(), layout.identity))
        if {item['path'] for item in document['files']} != SECRET_PATHS or len(document['files']) != len(SECRET_PATHS):
            raise FoundationError('incomplete foundation document')
        current = layout.runtime / 'current'
        target = os.readlink(current)
        if not __import__('re').fullmatch(r'generations/[0-9a-f]{24}', target):
            raise FoundationError('unsafe runtime generation')
        generation = layout.runtime / target
        protected = [layout.runtime, layout.runtime / 'generations', generation,
                     layout.identity.parent, layout.repo / 'secrets']
        state = settings.root / 'srv/wildstone/platform'
        for name in ('identity/lldap', 'identity/authelia', 'caddy/data', 'caddy/config',
                     'homarr/appdata', 'arcane/data'):
            path = state / name
            _safe_components(path)
            metadata = path.stat()
            uid, gid = ((settings.uid, settings.gid) if name.startswith(('caddy/', 'arcane/'))
                        else (os.geteuid(), os.getegid()))
            if (not path.is_dir() or stat.S_IMODE(metadata.st_mode) != 0o700
                    or metadata.st_uid != uid or metadata.st_gid != gid):
                raise FoundationError('durable state ownership/permission conflict')
        for path in protected:
            _safe_components(path)
            metadata = path.stat()
            if (not path.is_dir() or stat.S_IMODE(metadata.st_mode) != 0o700
                    or metadata.st_uid != os.geteuid()):
                raise FoundationError('unsafe custody directory')
        actual = set()
        for path in generation.rglob('*'):
            _safe_components(path)
            if path.is_file():
                actual.add(path.relative_to(generation).as_posix())
            metadata = path.stat()
            mode = 0o600 if path.is_file() else 0o700
            if stat.S_IMODE(metadata.st_mode) != mode or metadata.st_uid != os.geteuid():
                raise FoundationError('unsafe runtime permissions')
        if actual != SECRET_PATHS:
            raise FoundationError('incomplete runtime generation')
        for item in document['files']:
            path = generation / item['path']
            if path.stat().st_nlink != 1 or path.read_text() != item['content']:
                raise FoundationError('runtime secret conflict')
        routes.load_manifest(layout.repo / 'platform/caddy/routes.json')
    except FoundationError:
        raise
    except (OSError, RuntimeError, ValueError, KeyError, TypeError):
        raise FoundationError('foundation verification failed; preserve state for recovery') from None


def start(settings, *, approval, runtime=None, custody=None):
    """Start only identity/routing; never roll back or stop a working service."""
    if approval is None or approval != plan(settings)['approval']:
        raise FoundationError('explicit matching approval required')
    verify(settings, custody=custody)
    runtime = Runtime() if runtime is None else runtime
    stage = 'network'
    try:
        runtime.ensure_network(settings)
        runtime.check_projects(settings)
        for project, service in (('identity', 'lldap'), ('caddy', 'caddy'), ('identity', 'authelia')):
            stage = service
            runtime.start_service(settings, project, service)
            if service == 'caddy':
                runtime.export_root(settings)
        stage = 'trusted issuer readback'
        runtime.probe_issuer(settings)
    except (FoundationError, OSError, ValueError):
        raise FoundationError('startup incomplete at ' + stage + '; existing state preserved') from None
    return {'status': 'identity-routing-started', 'configured_only': ['arcane', 'homarr'],
            'reboot_qualified': False, 'first_owner_required': True,
            'gates': plan(settings)['gates']}


def arcane_plan(settings, *, custody=None):
    """Approve this verified, same-boot preparation, not a generic service start.

    No runtime probes or login writes. Changing the projection or ciphertext
    invalidates approval even when canonical project bytes remain unchanged.
    """
    verify(settings, custody=custody)
    layout = _layout(settings)
    binding = plan(settings)['approval'].encode()
    binding += os.readlink(layout.runtime / 'current').encode()
    binding += (layout.repo / 'secrets/foundation.sops.json').read_bytes()
    binding += repr((layout.identity.stat().st_dev, layout.identity.stat().st_ino)).encode()
    return {'approval': hashlib.sha256(binding).hexdigest(),
            'startup': ['arcane'], 'route': service_origins(settings)['arcane'],
            'image': re.search(r'^    image: (\S+)$', (
                layout.repo / 'projects/arcane/compose.yaml').read_text(), re.M).group(1),
            'project_path': str(layout.repo / 'projects/arcane'),
            'published_ports': [], 'requires_existing_image': True,
            'authority': 'separate local administrator; host-root-equivalent',
            'login_effects': 'none; operator first sign-in/password change in Web UI',
            'reboot_qualified': False}


def start_arcane(settings, *, approval, runtime=None, custody=None):
    """Fail closed without exact prepared-state approval; preserve partial state."""
    if approval is None or approval != arcane_plan(settings, custody=custody)['approval']:
        raise FoundationError('explicit matching Arcane approval required')
    runtime = Runtime() if runtime is None else runtime
    stage = 'container conflict inspection'
    try:
        runtime.check_projects(settings, projects=('arcane',))
        stage = 'network'
        runtime.ensure_network(settings)
        stage = 'container health'
        runtime.start_service(settings, 'arcane', 'arcane')
        runtime.check_projects(settings, projects=('arcane',))
        stage = 'trusted HTTPS local-auth handoff'
        if runtime.probe_arcane_handoff(settings) != {'local_auth_enabled': True, 'oidc_disabled': True}:
            raise FoundationError('public authentication settings proof missing')
    except (FoundationError, OSError, ValueError):
        raise FoundationError('Arcane startup incomplete at ' + stage +
                              '; existing state preserved; inspect before retry') from None
    return {'status': 'operator-first-sign-in-pending', 'route': service_origins(settings)['arcane'],
            'authority': 'separate local administrator; host-root-equivalent',
            'admin_authenticated': False,
            'initial_password_file': str(settings.root / 'srv/wildstone/platform/arcane/data/initial-admin-password'),
            'reboot_qualified': False}


def reveal_lldap_admin_password(settings):
    return reveal_arcane_initial_password(settings, _lldap=True)


def reveal_arcane_initial_password(settings, *, _lldap=False):
    """Offer native credential on the foreground controlling TTY, never stdio.

    Explicit operator opt-in only. A recording terminal is outside our control;
    operators must use a private, nonrecorded SSH/console session. Existing users
    use their current credential: this file is not a password-reset mechanism.
    """
    tty = None
    try:
        tty = os.open('/dev/tty', os.O_RDWR | os.O_NOCTTY)
        if not os.isatty(tty) or os.tcgetpgrp(tty) != os.getpgrp():
            return 'refuse_secret_display'
        service = b'LLDAP admin' if _lldap else b'native initial Arcane'
        os.write(tty, b'\nPrivate nonrecorded terminal only. Existing accounts use their current password.\n'
                 b'Type reveal to display the ' + service + b' credential here, or skip: ')
        answer = bytearray()
        while len(answer) < 32:
            value = os.read(tty, 1)
            if not value or value == b'\n':
                break
            answer.extend(value)
        if answer != b'reveal':
            return 'secret_display_skipped'
        path = (settings.root / 'run/wildstone/secrets/current/identity/lldap-bind-password' if _lldap
                else settings.root / 'srv/wildstone/platform/arcane/data/initial-admin-password')
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or info.st_uid != os.geteuid() or info.st_mode & 0o077
                    or not 0 < info.st_size <= 4096):
                return 'refuse_secret_display'
            password = stream.read(4097).strip()
        if not password or len(password) > 4096 or any(c < 33 or c > 126 for c in password):
            return 'refuse_secret_display'
        heading = (b'LLDAP: use the verified private SSH tunnel\nUsername: admin\n' if _lldap else
                   ('Arcane: ' + service_origins(settings)['arcane'] + '\nUsername: wildstone-operator\n').encode())
        os.write(tty, heading + b'Initial password: ' + password + (
            b'\nTechnical bind credential: preserve it; personal accounts are created separately.\n' if _lldap else
            b'\nChange this password on first sign-in.\n'))
        return 'operator-first-sign-in-pending'
    except (OSError, ValueError):
        return 'refuse_secret_display'
    finally:
        if tty is not None:
            os.close(tty)


def public_ca_fingerprint(settings):
    """Public X.509 SHA-256 identity for independent client trust verification."""
    path = _layout(settings).repo / 'platform/caddy/wildstone-local-root.crt'
    try:
        _safe_components(path)
        info = path.stat()
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o644
                or not 0 < info.st_size <= 65536):
            raise ValueError
        text = path.read_text(encoding='ascii')
        if not re.fullmatch(r'-----BEGIN CERTIFICATE-----\n[A-Za-z0-9+/=\n]+-----END CERTIFICATE-----\n?', text):
            raise ValueError
        return hashlib.sha256(ssl.PEM_cert_to_DER_cert(text)).hexdigest()
    except (OSError, ValueError, UnicodeError):
        raise FoundationError('verified public Caddy root required') from None


def homarr_plan(settings, *, custody=None):
    """Approve only availability of this prepared generation, not onboarding.

    Startup may initialize Homarr's own application state. No onboarding API,
    session/login, database editing or household authority grant is performed.
    """
    verify(settings, custody=custody)
    layout = _layout(settings)
    trust = layout.repo / 'platform/caddy/wildstone-local-root.crt'
    try:
        _safe_components(trust)
        metadata = trust.stat()
        if (not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1
                or stat.S_IMODE(metadata.st_mode) != 0o644
                or metadata.st_uid != os.geteuid() or metadata.st_size > 65536):
            raise ValueError
        certificate = trust.read_bytes()
        text = certificate.decode('ascii')
        if not re.fullmatch(r'-----BEGIN CERTIFICATE-----\n[A-Za-z0-9+/=\n]+-----END CERTIFICATE-----\n?', text):
            raise ValueError
        ssl.PEM_cert_to_DER_cert(text)
    except (OSError, ValueError, UnicodeError):
        raise FoundationError('verified public Caddy root required') from None
    binding = b'homarr-availability\0' + plan(settings)['approval'].encode()
    binding += os.readlink(layout.runtime / 'current').encode()
    binding += (layout.repo / 'secrets/foundation.sops.json').read_bytes()
    binding += repr((layout.identity.stat().st_dev, layout.identity.stat().st_ino)).encode()
    binding += certificate
    return {'approval': hashlib.sha256(binding).hexdigest(),
            'startup': ['homarr'], 'route': service_origins(settings)['homarr'],
            'image': re.search(r'^    image: (\S+)$', (
                layout.repo / 'projects/homarr/compose.yaml').read_text(), re.M).group(1),
            'project_path': str(layout.repo / 'projects/homarr'),
            'published_ports': [], 'requires_existing_image': True,
            'effects': 'Homarr startup/application initialization only; no onboarding or login',
            'gates': (['private DNS and client trust', 'Homarr native onboarding and login'] if settings.access_profile == 'hostname-native' else ['private DNS and client trust', 'Homarr onboarding and Owner OIDC login']),
            'reboot_qualified': False}


def start_homarr(settings, *, approval, runtime=None, custody=None):
    """Start only Homarr and verify availability; never infer dashboard access."""
    if approval is None or approval != homarr_plan(settings, custody=custody)['approval']:
        raise FoundationError('explicit matching Homarr approval required')
    runtime = Runtime() if runtime is None else runtime
    stage = 'container conflict inspection'
    try:
        runtime.check_projects(settings, projects=('homarr',))
        stage = 'network'
        runtime.ensure_network(settings)
        stage = 'container health'
        runtime.start_service(settings, 'homarr', 'homarr')
        runtime.check_projects(settings, projects=('homarr',))
        stage = 'trusted availability readback'
        if runtime.probe_homarr(settings) != {'available_verified': True}:
            raise FoundationError('availability proof missing')
    except (FoundationError, OSError, ValueError):
        raise FoundationError('Homarr startup incomplete at ' + stage +
                              '; existing state preserved; inspect before retry') from None
    # "unonboarded" is this operation's incomplete installer stage, not a
    # database assertion: an existing user's boards are never queried or changed.
    return {'status': 'homarr-available-unonboarded', 'route': service_origins(settings)['homarr'],
            'dashboard_ready': False, 'user_authenticated': False, 'onboarding_verified': False,
            'client_dns_verified': False, 'client_trust_verified': False,
            'gates': (['private DNS and client trust', 'Homarr native onboarding and login'] if settings.access_profile == 'hostname-native' else ['private DNS and client trust', 'Homarr onboarding and Owner OIDC login']),
            'reboot_qualified': False}


def first_owner(settings, *, approval, username, email, display_name, custody=None):
    """Use the existing TTY/private-password and crash-safe account workflow."""
    if approval is None or approval != plan(settings)['approval']:
        raise FoundationError('explicit matching approval required')
    if settings.root != Path('/'):
        raise FoundationError('first Owner CLI requires canonical guest paths')
    verify(settings, custody=custody)
    owner = _module('wildstone_foundation_first_owner', SOURCE / 'platform/identity/first_owner.py')
    return owner.main(['--username', username, '--email', email, '--display-name', display_name],
                      _client_opener=Runtime().owner_opener(settings))


def prepare(settings, *, approval, crypto=None, custody=None):
    if approval is None or approval != plan(settings)['approval']:
        raise FoundationError('explicit matching approval required')
    if settings.root == Path('/') and os.geteuid() != 0:
        raise FoundationError('production preparation requires root')
    config = _configuration(settings)
    layout = _layout(settings)
    for path in (*config, layout.identity, layout.runtime):
        _safe_components(path)
    if layout.repo.exists() or layout.identity.exists() or layout.runtime.exists():
        verify(settings, custody=custody)
        return {'status': 'verified-existing', 'configured_only': ['arcane', 'homarr'],
                'reboot_qualified': False}
    state = settings.root / 'srv/wildstone/platform'
    _safe_components(state)
    if state.exists():
        raise FoundationError('unexpected durable foundation state')
    crypto = Runtime() if crypto is None else crypto
    custody = custody_api.SopsRunner() if custody is None else custody
    crypto.check_dependencies()
    document = generate_document(crypto)
    custody_api.initialize_repository(layout, custody)
    for path, value in config.items():
        is_project = path.is_relative_to(layout.repo / 'projects')
        _write_new(path, value, 0o640 if is_project else 0o600)
        if is_project:
            os.chown(path, os.geteuid(), settings.gid)
            path.parent.chmod(0o750)
            os.chown(path.parent, os.geteuid(), settings.gid)
    projects = layout.repo / 'projects'
    projects.chmod(0o750)
    os.chown(projects, os.geteuid(), settings.gid)
    for name in ('identity/lldap', 'identity/authelia', 'caddy/data', 'caddy/config',
                 'homarr/appdata', 'arcane/data'):
        path = settings.root / 'srv/wildstone/platform' / name
        path.mkdir(mode=0o700, parents=True, exist_ok=False)
        if name.startswith(('caddy/', 'arcane/')):
            os.chown(path, settings.uid, settings.gid)
    caddy_config = layout.repo / 'platform/caddy'
    caddy_config.chmod(0o755)
    (caddy_config / 'Caddyfile').chmod(0o644)
    custody_api.seal_document(layout, custody, 'foundation', json.dumps(document).encode())
    custody_api.verify_repository(layout, custody)
    custody_api.project_document(layout, custody, 'foundation')
    return {'status': 'configured', 'configured_only': ['arcane', 'homarr'],
            'reboot_qualified': False}
