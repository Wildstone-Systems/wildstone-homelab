"""Private disposable-guest release acceptance driver (standard library only).

No captured terminal or HTTP bytes leave this process. Reports contain only
closed event names, booleans and public source digests. Never import a checkout.
"""
import gzip
import hashlib
import io
from pathlib import Path, PurePosixPath
import tarfile

import errno
import fcntl
import json
import os
import pty
import re
import select
import signal
import stat
import struct
import termios
import time

MAX_ARCHIVE = 16 * 1024 * 1024
# Reviewed closure: 30 payload files plus MANIFEST.json and SHA256SUMS.
MAX_MEMBERS = 33
# Retain the existing file-body budget, allowing one 512-byte header and up
# to 511 padding bytes per member, plus a final padded tar record.
MAX_EXPANDED_TAR = MAX_ARCHIVE + MAX_MEMBERS * 1024 + tarfile.RECORDSIZE
SAFE_ENV = {'PATH': '/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin',
            'HOME': '/root', 'LANG': 'C.UTF-8', 'LC_ALL': 'C.UTF-8'}
MARKERS = ('private-proof', 'ACCEPTANCE-READBACK-PASS',
           'BASIC-DEPLOYMENT-READY',
           'Boot gate files and required Docker dependency verified offline; cold boot remains unqualified.')
CLI_DIAGNOSTICS = tuple('Arcane incomplete at: ' + stage + '.' for stage in (
    'container conflict inspection', 'network', 'container health', 'trusted HTTPS local-auth handoff')) + tuple(
    'Homarr incomplete at: ' + stage + '.' for stage in (
        'container conflict inspection', 'network', 'container health', 'trusted availability readback')) + tuple(
    'Startup incomplete at: ' + stage for stage in (
        'network', 'lldap', 'caddy', 'authelia', 'trusted issuer readback')) + tuple(
    'Setup refused or incomplete at ' + stage + '.' for stage in (
        'prerequisite inspection/settings validation', 'prerequisite acquisition',
        'foundation image acquisition', 'preparation', 'installation receipt',
        'identity/routing startup', 'first Owner', 'Arcane startup', 'Homarr startup',
        'Homarr onboarding', 'boot gate installation'))


class ApprovalDriver:
    """Only reviewed prompts; never an interactive yes-to-all or secret transcript."""
    def __init__(self, password=None, *, readback=False):
        self.password = password
        self.readback = readback
        self.events = []
        self.approvals = []

    def answer(self, prompt):
        if self.password is None and prompt.startswith(('First Owner ', 'Owner password:', 'Type create-owner', 'Type onboard-homarr')):
            raise ValueError('human account enrollment is outside basic deployment')
        if prompt in ('Owner password: ', 'First Owner password: '):
            if self.password is None:
                raise ValueError('human account input is outside basic deployment')
            event = 'owner-password' if prompt == 'Owner password: ' else 'homarr-password'
            answer = self.password
        elif self.readback:
            raise ValueError('unexpected readback prompt')
        else:
            match = re.fullmatch(r'Type the exact (prerequisite|image) operation ID ([a-f0-9]{64}) to approve: ', prompt)
            if match:
                event, answer = ('prerequisites' if match[1] == 'prerequisite' else 'images'), match[2]
            else:
                fixed = {
                    'Install these prerequisites with root authority (yes/no)? ': ('prerequisites', 'yes'),
                    'Install this foundation (yes/no)? ': ('deployment', 'yes'),
                    'Private RFC1918 ingress IPv4 address: ': ('ingress', '10.0.2.15'),
                    'Nonoverlapping RFC1918 routing subnet (CIDR): ': ('subnet', '172.29.240.0/24'),
                    'Reviewed Caddy/Arcane numeric UID: ': ('uid', '1000'),
                    'Reviewed Caddy/Arcane numeric GID: ': ('gid', '1000'),
                    'First Owner username (nonsecret): ': ('username', 'acceptance-owner'),
                    'First Owner email (nonsecret): ': ('email', 'owner@example.invalid'),
                    'First Owner display name (nonsecret): ': ('display', 'Acceptance Owner'),
                    'Type reveal to display the native initial Arcane credential here, or skip: ': ('arcane-handoff', 'skip'),
                    'Type reveal to display the LLDAP admin credential here, or skip: ': ('lldap-handoff', 'skip'),
                }
                for token, purpose in (
                    ('prepare', 'ONLY this preparation'),
                    ('start', 'identity/routing startup'),
                    ('create-owner', 'this account operation'),
                    ('start-arcane', 'ONLY this Arcane operation'),
                    ('start-homarr', 'ONLY this Homarr startup'),
                    ('onboard-homarr', 'ONLY this fresh onboarding'),
                    ('install-boot', 'ONLY this boot gate installation'),
                ):
                    fixed['Type ' + token + ' to approve ' + purpose + ': '] = (token, token)
                if prompt not in fixed:
                    raise ValueError('unreviewed prompt')
                event, answer = fixed[prompt]
        if event in self.events:
            raise ValueError('repeated prompt refused')
        self.events.append(event)
        if prompt.startswith(('Type ', 'Install ')):
            self.approvals.append({'event': event, 'approval': answer})
        return answer


def private_terminal(argv, driver, *, timeout):
    """Controlling private PTY with bounded memory/time and kill/reap on every exit."""
    child, master = pty.fork()
    if child == 0:
        try:
            fcntl.ioctl(0, termios.TIOCSWINSZ, struct.pack('HHHH', 40, 160, 0, 0))
            attrs = termios.tcgetattr(0)
            attrs[3] &= ~termios.ECHO
            termios.tcsetattr(0, termios.TCSANOW, attrs)
            os.execvpe(argv[0], argv, SAFE_ENV)
        finally:
            os._exit(127)
    output = bytearray()
    pending = ''
    status = None
    deadline = time.monotonic() + timeout
    try:
        while True:
            if time.monotonic() >= deadline:
                raise ValueError('private terminal deadline exceeded')
            if select.select([master], [], [], min(0.2, deadline - time.monotonic()))[0]:
                try:
                    chunk = os.read(master, 65536)
                except OSError as error:
                    if error.errno != errno.EIO:
                        raise
                    chunk = b''
                if chunk:
                    output.extend(chunk)
                    if len(output) > 2 * 1024 * 1024:
                        raise ValueError('private terminal output bound exceeded')
                    pending += chunk.decode('utf-8', 'replace').replace('\r', '')
                    # Prompts have no newline. Consume each once; preserve split reads.
                    matches = list(re.finditer(r'(?:^|\n)([^\n]*[?:] )', pending))
                    if matches:
                        match = matches[-1]
                        prompt = match[1]
                        if (prompt.startswith(('Type ', 'Private RFC1918 ', 'Nonoverlapping ',
                                               'Reviewed ', 'First Owner ', 'Owner password:')) or
                                (prompt.startswith('Install ') and prompt.endswith('? '))):
                            answer = driver.answer(prompt)
                            if 'password' in prompt and termios.tcgetattr(master)[3] & termios.ECHO:
                                raise ValueError('private terminal echo refused')
                            os.write(master, answer.encode() + b'\n')
                            pending = pending[match.end():]
                else:
                    if status is None:
                        _, status = os.waitpid(child, 0)
                    break
            if status is None:
                waited, observed = os.waitpid(child, os.WNOHANG)
                if waited:
                    status = observed
        if driver.password is not None and driver.password.encode() in output:
            raise ValueError('credential echo detected; transcript discarded')
        return {'returncode': os.waitstatus_to_exitcode(status), 'events': driver.events,
                'diagnostics': [known for known in CLI_DIAGNOSTICS if known.encode() in output],
                'approvals': driver.approvals,
                'markers': {marker: marker.encode() in output for marker in MARKERS}}
    finally:
        os.close(master)
        if status is None:
            try:
                os.killpg(child, signal.SIGKILL)
            except ProcessLookupError:
                pass
            os.waitpid(child, 0)
        output.clear()


def extract_release(raw, digest, target):
    """Authenticate the immutable archive before inspecting or writing its members."""
    if len(raw) > MAX_ARCHIVE or hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError('archive checksum mismatch')
    # Bound the entire expanded stream before tarfile can interpret extended
    # metadata (which it consumes before returning a member to our checks).
    with gzip.GzipFile(fileobj=io.BytesIO(raw), mode='rb') as compressed:
        expanded = compressed.read(MAX_EXPANDED_TAR + 1)
    if len(expanded) > MAX_EXPANDED_TAR:
        raise ValueError('expanded tar bound exceeded')
    with tarfile.open(fileobj=io.BytesIO(expanded), mode='r:') as archive:
        members = []
        seen = set()
        for member in archive:
            if len(members) >= MAX_MEMBERS:
                raise ValueError('archive member count exceeded')
            members.append(member)
            path = PurePosixPath(member.name)
            if (not member.isfile() or path.is_absolute() or '..' in path.parts
                    or len(path.parts) < 2 or member.name in seen
                    or str(path) != member.name or member.size > MAX_ARCHIVE):
                raise ValueError('unsafe archive member')
            seen.add(member.name)
        roots = {PurePosixPath(m.name).parts[0] for m in members}
        if len(roots) != 1 or sum(m.size for m in members) > MAX_ARCHIVE:
            raise ValueError('archive shape refused')
        target.mkdir(mode=0o700)
        for member in members:
            path = target / member.name
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open('xb') as stream:
                stream.write(archive.extractfile(member).read())
            path.chmod(0o644)
        return target / roots.pop()


STATE = Path('/var/lib/wildstone-installer-acceptance')
SERVICES = {'lldap': 'identity', 'authelia': 'identity', 'caddy': 'caddy',
            'arcane': 'arcane', 'homarr': 'homarr'}


def route_hosts(foundation):
    inventory = foundation.route_inventory()
    return tuple(inventory[name].host for name in ('homarr', 'auth', 'arcane'))


def homarr_route_host(foundation):
    return foundation.route_inventory()['homarr'].host


def validate_proof(proof):
    if (set(proof['services']) != set(SERVICES) or
            any(value is not True for value in proof['services'].values()) or
            any(proof.get(key) is not True for key in (
                'arcane_handoff', 'homarr_handoff', 'account_setup_pending', 'lldap_operator_access', 'boot_installed', 'dns', 'client_ca'))):
        raise ValueError('incomplete actual proof')


def command(argv, *, timeout=60, allowed=(0,), merge_stderr=False):
    import subprocess
    result = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT if merge_stderr else subprocess.PIPE, timeout=timeout, env=SAFE_ENV, check=False)
    if result.returncode not in allowed or len(result.stdout) > 4 * 1024 * 1024:
        raise ValueError('guest command refused')
    return result.stdout


def write_private(path, raw):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'wb') as stream:
        os.fchmod(stream.fileno(), 0o600)
        stream.write(raw)


def baseline():
    import shutil
    import platform
    status = Path('/var/lib/dpkg/status').read_bytes()
    os_release = dict(line.split('=', 1) for line in Path('/etc/os-release').read_text().splitlines() if '=' in line)
    available = {name: shutil.which(name) is not None for name in ('git', 'docker', 'sops', 'age', 'age-keygen')}
    clean = (os_release.get('ID') == 'ubuntu' and os_release.get('VERSION_ID') == '"24.04"'
             and platform.machine() == 'x86_64' and not available['docker']
             and not Path('/srv/wildstone').exists() and not STATE.exists())
    # Save the ACTUAL full inventory, never reconstruct package status for apt.
    if clean:
        STATE.mkdir(mode=0o700)
        STATE.chmod(0o700)
        write_private(STATE / 'initial-dpkg-status', status)
    return {'status': 'clean' if clean else 'refused', 'tools_present': available,
            'dpkg_status_sha256': hashlib.sha256(status).hexdigest(),
            'free_bytes': shutil.disk_usage('/').free,
            'os_version': os_release.get('VERSION_ID'), 'architecture': platform.machine()}


def load_release():
    import sys
    source = Path((STATE / 'source').read_text())
    if not source.is_relative_to(STATE / 'extracted') or not source.is_dir():
        raise ValueError('source boundary refused')
    sys.path.insert(0, str(source))
    from bootstrap import foundation
    if Path(foundation.__file__).resolve() != source / 'bootstrap/foundation.py':
        raise ValueError('nonartifact runtime refused')
    from bootstrap import network_discovery
    settings = foundation.Settings(Path('/'), '10.0.2.15', network_discovery.CANDIDATES[0],
                                   network_discovery.SERVICE_UID, network_discovery.SERVICE_GID)
    return source, foundation, settings


def prerequisite_error_code(error):
    known = ('operation changed; review fresh plan', 'signed package metadata acquisition failed',
             'tool artifact acquisition or checksum failed; no install attempted',
             'package simulation failed; no install attempted', 'unrecognized package simulation',
             'package command failed; no automatic retry', 'OS package changes/removals require policy revision; installation refused')
    return str(error) if str(error) in known else type(error).__name__


def invoke_cli():
    """Observe only closed prerequisites outcomes around the actual extracted CLI."""
    load_release()
    from bootstrap import prerequisites, install
    trace = []
    download, execute, apt = prerequisites._download, prerequisites.execute, prerequisites._apt
    def observed_download(url):
        row = {'tool': next((n for n, spec in prerequisites.TOOLS.items() if spec['url'] == url), 'other')}
        trace.append(row)
        try:
            data = download(url)
            row['artifact_bytes'] = len(data)
            return data
        except Exception as error:
            row['error_class'] = type(error).__name__
            row['http_code'] = getattr(error, 'code', None)
            raise
    def observed_apt(runner, argv, config):
        row = {'apt_operation': 'simulate' if '--simulate' in argv else 'update' if 'update' in argv else 'install'}
        trace.append(row)
        try:
            result = apt(runner, argv, config)
            row['returncode'] = result.returncode
            if result.returncode:
                text = (result.stdout + '\n' + result.stderr).lower()
                row['error_codes'] = [code for code in ('could not resolve', 'failed to fetch',
                    'no_pubkey', 'connection failed', 'timed out', 'not signed',
                    'unmet dependencies', 'could not get lock') if code in text]
            return result
        except Exception as error:
            row['error_code'] = prerequisite_error_code(error)
            raise
    def observed_execute(*args, **kwargs):
        try:
            result = execute(*args, **kwargs)
            trace.append({'execute_status': result.status})
            return result
        except Exception as error:
            trace.append({'execute_error': prerequisite_error_code(error)})
            raise
    prerequisites._download, prerequisites.execute, prerequisites._apt = observed_download, observed_execute, observed_apt
    try:
        return install.main(['--setup'])
    finally:
        path = STATE / 'primary-prerequisite-trace.json'
        if path.exists():
            path.unlink()
        write_private(path, json.dumps(trace).encode())


def setup(digest):
    import secrets
    import sys
    with Path('/home/wildstone/release.tar.gz').open('rb') as stream:
        raw = stream.read(MAX_ARCHIVE + 1)
    if len(raw) > MAX_ARCHIVE:
        raise ValueError('archive body bound exceeded')
    source = extract_release(raw, digest, STATE / 'extracted')
    write_private(STATE / 'source', str(source).encode())
    sys.path.insert(0, str(source))
    from bootstrap import foundation
    # Operator prerequisite only: isolated guest DNS, not a replacement installer stage.
    with Path('/etc/hosts').open('a') as stream:
        stream.write('\n10.0.2.15 ' + ' '.join(route_hosts(foundation)) + '\n')
    driver = ApprovalDriver()  # No fixture human account or unused password.
    try:
        result = private_terminal([sys.executable, '-I', '-B', __file__, '--mode', 'cli'], driver, timeout=4700)
    except Exception:
        # Preserve only exact approval events, never exception or terminal text.
        return {'status': 'FAIL', 'stage': 'cli-private-tty', 'events': driver.events,
                'approvals': driver.approvals, 'workarounds': []}
    required = {'prerequisites', 'deployment', 'arcane-handoff', 'lldap-handoff'}
    ready = (result['returncode'] in (0, 3) and required <= set(result['events']) and
             result['markers'][MARKERS[2]] and result['markers'][MARKERS[3]])
    trace_path = STATE / 'primary-prerequisite-trace.json'
    result['prerequisite_trace'] = json.loads(trace_path.read_text()) if trace_path.exists() else []
    report = dict(result, status='ready-for-readback' if ready else 'FAIL',
                  operator_prerequisites=['isolated-guest-hosts', 'explicit-public-ca-client-context'],
                  workarounds=[])
    if not ready and 'gid' in result['events'] and 'images' not in result['events']:
        report['failure_diagnostic'] = diagnose_image_plan(source)
    return report


def public_image_error(raw, reference):
    repository, digest = reference.split('@')
    untagged = repository.rsplit(':', 1)[0]
    aliases = {reference, untagged + '@' + digest}
    aliases |= {value.removeprefix('docker.io/') for value in tuple(aliases)}
    aliases |= {value.removeprefix('docker.io/library/') for value in tuple(aliases)}
    text = raw.decode('utf-8', 'replace').strip()
    for prefix in ('Error response from daemon: No such image: ', 'Error: No such image: '):
        if text.startswith(prefix) and text[len(prefix):] in aliases:
            return text
    return 'withheld'


def diagnose_image_plan(source):
    """Explicit read-only failure diagnosis, never a replacement pull/install step."""
    import sys
    sys.path.insert(0, str(source))
    from bootstrap import foundation_images
    observations = []

    class Recording(foundation_images.Runtime):
        def run(self, argv, *, timeout):
            if tuple(argv[:3]) != ('docker', 'image', 'inspect') or len(argv) != 4:
                raise ValueError('diagnostic mutation refused')
            result = super().run(argv, timeout=timeout)
            observations.append({'reference': argv[3], 'returncode': result.returncode,
                                 'missing_image_error': public_image_error(result.stderr, argv[3])})
            return result
    try:
        foundation_images.plan(source, runtime=Recording())
        status = 'inspection-now-succeeded-original-cli-still-FAIL'
    except Exception:
        status = 'image-plan-refused'
    return {'status': status, 'read_only_diagnostic': True, 'observations': observations}


def observe_health(foundation, settings):
    runtime = foundation.Runtime()
    health, images = {}, {}
    for service, project in SERVICES.items():
        identifier = runtime.compose(settings, project, 'ps', '-q', service).decode().strip()
        if not re.fullmatch('[a-f0-9]{64}', identifier):
            raise ValueError('missing service identity')
        observed = json.loads(runtime.run(('docker', 'inspect', identifier)))
        if len(observed) != 1:
            raise ValueError('ambiguous service')
        entry = observed[0]
        health[service] = (entry['State']['Running'] is True and
            entry['State']['Health']['Status'] == 'healthy' and
            entry['Config']['Labels']['com.docker.compose.service'] == service and
            entry['Config']['Labels']['com.docker.compose.project'] == 'wildstone-' + project)
        images[service] = entry['Image']
    return health, images


def arcane_response_evidence(path, raw):
    """Closed HTTP observations only; never copy response/session/credential bytes."""
    try:
        document = json.loads(raw)
        data = document.get('data') or {}
        if path == '/api/auth/login':
            status = data.get('status')
            return {'success': document.get('success') is True,
                    'data_success': data.get('success') is True,
                    'auth_status': status if status in ('authenticated', 'password_change_required', 'mfa_required') else 'other',
                    'token_present': isinstance(data.get('token'), str) and bool(data['token'])}
        if path == '/api/auth/me':
            return {'expected_username': data.get('username') == 'wildstone-operator',
                    'global_admin': data.get('isGlobalAdmin') is True,
                    'global_permissions_list': isinstance((data.get('permissionsByEnv') or {}).get('global'), list)}
        if path == '/api/agents/0/settings/public':
            values = [row.get('value') for row in document.get('settings', []) if row.get('key') == 'oidcEnabled']
            return {'oidc_disabled': len(values) == 1 and values[0] in (False, 'false')}
    except Exception:
        pass
    return {'unrecognized_response': True}


def health_evidence(rows):
    from datetime import datetime
    result = []
    for row in rows[-8:]:
        elapsed = (datetime.fromisoformat(row['End'].replace('Z', '+00:00')) -
                   datetime.fromisoformat(row['Start'].replace('Z', '+00:00'))).total_seconds()
        result.append({'exit_code': int(row['ExitCode']), 'elapsed_seconds': round(elapsed, 3),
                       'timeout': 'exceeded timeout' in row.get('Output', '').lower()})
    return result


def log_evidence(raw):
    text = raw.decode('utf-8', 'replace').lower()
    return {code: text.count(code) for code in ('permission denied', 'timeout', 'timed out',
        'database is locked', 'no such file', 'econnrefused', 'enotfound',
        'certificate', 'migration', 'ready', 'error', 'panic', 'fatal')}


# Executed only in the owned container. Export closed health fields, never bodies.
HOMARR_HTTP_DIAGNOSTIC = r"""
(async () => {
 const results = [];
 for (const name of ['live', 'ready']) {
  const start = performance.now();
  try {
   const response = await fetch('http://127.0.0.1:7575/api/health/' + name,
      {signal: AbortSignal.timeout(4000)});
   const reader = response.body?.getReader(); let raw = ''; let bytes = 0;
   if (reader) { while (true) { const chunk = await reader.read(); if (chunk.done) break;
      bytes += chunk.value.length; if (bytes > 65536) throw Error('body_bound');
      raw += new TextDecoder().decode(chunk.value); } }
   let healthy = false;
   if (name === 'ready') healthy = response.status === 200 && raw === '';
   else { try { const body = JSON.parse(raw); healthy = response.status === 200 &&
     body.status === 'healthy' && body.healthChecks?.database?.status === 'healthy' &&
     body.healthChecks?.redis?.status === 'healthy'; } catch {} }
   results.push({endpoint: name, status: response.status, healthy,
                 http_elapsed_ms: Math.round(performance.now() - start)});
  } catch { results.push({endpoint: name, status: null, healthy: false,
                          http_elapsed_ms: Math.round(performance.now() - start)}); }
 }
 console.log(JSON.stringify(results));
})();
"""


def trusted_health_diagnostic(settings, foundation):
    import http.client
    import socket
    import ssl
    result = []
    for endpoint in ('live', 'ready'):
        started = time.monotonic()
        row = {'endpoint': endpoint, 'stage': 'trust-context', 'healthy': False}
        connection = None
        try:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.load_verify_locations('/srv/wildstone/config/platform/caddy/wildstone-local-root.crt')
            row['stage'] = 'tcp'
            raw = socket.create_connection((settings.ingress, 443), timeout=10)
            try:
                row['stage'] = 'tls'
                host = homarr_route_host(foundation)
                wrapped = context.wrap_socket(raw, server_hostname=host)
                connection = http.client.HTTPSConnection(host, context=context, timeout=10)
                connection.sock = wrapped
                row['trusted_tls'] = bool(wrapped.getpeercert())
                row['stage'] = 'http'
                connection.request('GET', '/api/health/' + endpoint, headers={'Accept': 'application/json'})
                response = connection.getresponse()
                row['status'] = response.status
                payload = response.read(65537)
                row['stage'] = 'body-health'
                if response.status == 200 and len(payload) <= 65536:
                    if endpoint == 'ready':
                        row['healthy'] = payload == b''
                    else:
                        body = json.loads(payload)
                        row['healthy'] = (body['status'] == 'healthy' and all(
                            body['healthChecks'][name]['status'] == 'healthy' for name in ('database', 'redis')))
            finally:
                raw.close()
        except Exception as error:
            row['error_category'] = ('tls-verification' if isinstance(error, ssl.SSLCertVerificationError)
                else 'timeout' if isinstance(error, TimeoutError) else 'connection' if isinstance(error, OSError)
                else 'invalid-health-response')
        finally:
            if connection is not None:
                connection.close()
            row['elapsed_seconds'] = round(time.monotonic() - started, 3)
            result.append(row)
    return result


def diagnose_foundation():
    """Bounded read-only evidence before owned cleanup; no auth/restart/reset."""
    source, foundation, settings = load_release()
    runtime = foundation.Runtime()
    result = {'status': 'diagnostic-only-original-cli-remains-FAIL', 'services': {}}
    for service, project in SERVICES.items():
        row = result['services'][service] = {}
        try:
            identifier = runtime.compose(settings, project, 'ps', '-a', '-q', service).decode().strip()
            if not re.fullmatch('[0-9a-f]{64}', identifier):
                row['state'] = 'absent'
                continue
            entry = json.loads(runtime.run(('docker', 'inspect', identifier)))[0]
            row.update(running=entry['State']['Running'], restart_count=entry['RestartCount'],
                       state=entry['State']['Status'], image_id=entry['Image'])
            health = entry['State'].get('Health', {})
            row['health_status'] = health.get('Status', 'missing')
            row['health_history'] = health_evidence(health.get('Log', []))
            row['health_timeout_ns'] = entry['Config'].get('Healthcheck', {}).get('Timeout')
            row['log_categories'] = log_evidence(command(['docker', 'logs', '--tail', '150', identifier], merge_stderr=True))
            if service == 'homarr' and row['running']:
                start = time.monotonic()
                try:
                    values = json.loads(command(['docker', 'exec', identifier, 'node', '-e',
                                                 HOMARR_HTTP_DIAGNOSTIC], timeout=45))
                    if (not isinstance(values, list) or len(values) != 2 or any(
                            set(value) != {'endpoint', 'status', 'healthy', 'http_elapsed_ms'} or
                            value['endpoint'] not in ('live', 'ready') or type(value['healthy']) is not bool or
                            value['status'] is not None and (type(value['status']) is not int or not 100 <= value['status'] <= 599)
                            or type(value['http_elapsed_ms']) is not int for value in values)):
                        raise ValueError
                    row['direct_http'] = values
                except Exception:
                    row['direct_http_error'] = 'bounded-exec-or-invalid-response'
                row['direct_process_elapsed_seconds'] = round(time.monotonic() - start, 3)
                # Time the exact reviewed canonical health CMD with diagnostic outer
                # headroom, preserving its inner HTTP timeout/body semantics.
                probe = json.loads(re.search(r'^      test: (\[.*\])$',
                    (source / 'platform/homarr/compose.yaml').read_text(), re.M).group(1))
                if probe[:3] != ['CMD', 'node', '-e'] or len(probe) != 4:
                    raise ValueError('unexpected canonical health command')
                start = time.monotonic()
                row['canonical_health_process'] = {'ok': False}
                try:
                    runtime.run(('docker', 'exec', identifier, *probe[1:]), timeout=45)
                    row['canonical_health_process']['ok'] = True
                except Exception:
                    pass
                row['canonical_health_process']['elapsed_seconds'] = round(time.monotonic() - start, 3)
        except Exception:
            row['diagnostic_error'] = 'bounded-state-inspection-failed'
    result['trusted_https'] = trusted_health_diagnostic(settings, foundation)
    return result


def diagnose_arcane():
    """Read-only state plus a public local-auth handoff probe.

    No restart, configuration repair, password change, onboarding or reset.
    All HTTP bytes pass unchanged to the production adapter in private memory.
    """
    source, foundation, settings = load_release()
    runtime = foundation.Runtime()
    result = {'status': 'diagnostic-only-original-cli-remains-FAIL', 'http': [], 'checks': {}}
    checks = result['checks']
    def check(name, action):
        started = time.monotonic()
        try:
            value = action()
            checks[name] = {'ok': True, 'elapsed_seconds': round(time.monotonic() - started, 3)}
            return value
        except Exception as error:
            checks[name] = {'ok': False, 'error_class': type(error).__name__,
                            'elapsed_seconds': round(time.monotonic() - started, 3)}
            return None
    env_path = Path('/srv/wildstone/config/projects/arcane/.env')
    env = dict(line.split('=', 1) for line in env_path.read_text().splitlines() if '=' in line)
    result['compose_env_sha256'] = hashlib.sha256(env_path.read_bytes()).hexdigest()
    result['compose_identity'] = {key: env.get(key) for key in ('PUID', 'PGID', 'ARCANE_TRUSTED_PROXIES')}
    check('foundation_verify', lambda: foundation.verify(settings))
    check('arcane_project_config_image_mounts', lambda: runtime.check_projects(settings, projects=('arcane',)))
    identifier = runtime.compose(settings, 'arcane', 'ps', '-a', '-q', 'arcane').decode().strip()
    if not re.fullmatch('[0-9a-f]{64}', identifier):
        result['container_missing'] = True
        return result
    entry = json.loads(runtime.run(('docker', 'inspect', identifier)))[0]
    state = entry['State']
    result['container'] = {'id': identifier, 'image_id': entry['Image'],
        'configured_user': entry['Config'].get('User'), 'running': state['Running'],
        'exit_code': state['ExitCode'], 'restart_count': entry['RestartCount'],
        'started_at': state['StartedAt'], 'health': state.get('Health', {}).get('Status'),
        'health_exit_codes': [row['ExitCode'] for row in state.get('Health', {}).get('Log', [])]}
    actual_env = dict(value.split('=', 1) for value in entry['Config']['Env'] if '=' in value)
    result['container_identity'] = {key: actual_env.get(key) for key in ('PUID', 'PGID')}
    result['mounts'] = [{'source': row['Source'], 'destination': row['Destination'], 'rw': row['RW']}
                        for row in entry['Mounts']]
    result['secret_metadata'] = []
    for name in ('encryption-key',):
        info = Path('/run/wildstone/secrets/current/arcane/' + name).stat()
        result['secret_metadata'].append({'name': name, 'uid': info.st_uid, 'gid': info.st_gid,
                                         'mode': oct(info.st_mode & 0o777), 'bytes': info.st_size})
    raw_logs = command(['docker', 'logs', '--tail', '150', identifier], allowed=(0,))
    # Docker log text is never exported: report only closed error categories.
    text = raw_logs.decode('utf-8', 'replace').lower()
    result['log_codes'] = {code: text.count(code) for code in (
        'permission denied', 'timeout', 'database is locked', 'no such file',
        'invalid password', 'failed to read', 'failed to load', 'panic', 'error')}
    result['log_bytes'] = len(raw_logs)
    original_connection = foundation.http.client.HTTPSConnection
    class ObservedConnection(original_connection):
        def request(self, method, path, **kwargs):
            self.observed = {'method': method, 'path': path, 'started': time.monotonic()}
            result['http'].append(self.observed)
            try:
                self.observed['tls_version'] = self.sock.version()
                self.observed['trusted_peer_certificate'] = bool(self.sock.getpeercert())
                return super().request(method, path, **kwargs)
            except Exception as error:
                self.observed['error_class'] = type(error).__name__
                raise
        def getresponse(self):
            try:
                response = super().getresponse()
                self.observed['status'] = response.status
                observed = self.observed
                original_read = response.read
                def read(*args, **kwargs):
                    try:
                        raw = original_read(*args, **kwargs)
                        observed['response'] = arcane_response_evidence(observed['path'], raw)
                        return raw
                    except Exception as error:
                        observed['error_class'] = type(error).__name__
                        raise
                    finally:
                        observed['elapsed_seconds'] = round(time.monotonic() - observed['started'], 3)
                response.read = read
                return response
            except Exception as error:
                self.observed['error_class'] = type(error).__name__
                self.observed['elapsed_seconds'] = round(time.monotonic() - self.observed['started'], 3)
                raise
    foundation.http.client.HTTPSConnection = ObservedConnection
    try:
        value = check('public_handoff_probe', lambda: runtime.probe_arcane_handoff(settings))
        result['handoff_verified'] = value == {'local_auth_enabled': True, 'oidc_disabled': True}
    finally:
        foundation.http.client.HTTPSConnection = original_connection
        for row in result['http']:
            row.pop('started', None)
    return result


def homarr_native_welcome(settings, transport, foundation=None):
    """Observe native welcome only, never claim or authenticate an instance.

    Homarr v2.15.0 / ae07400d304f5ed2f36763cfbc6b1d3f5565f957:
    onboard-router.ts currentStep -> onboard-queries.ts getOnboardingOrFallbackAsync
    only selects onboarding; publicProcedure has no claim/repair middleware.
    This does NOT prove no active claim or no personal users (including LLDAP):
    currentStep does not inspect either, and normalizes unknown stored steps.
    Reuse the artifact's trusted transport: canonical Host/SNI, explicit ingress,
    public CA only, 30s absolute wire deadline and bounded underlying reads.
    """
    try:
        def unique_object(pairs):
            value = dict(pairs)
            if len(value) != len(pairs):
                raise ValueError()
            return value

        if foundation is None:
            from bootstrap import foundation
        connection = transport._Connection(homarr_route_host(foundation),
            context=transport._trusted_context('/srv/wildstone/config/platform/caddy/wildstone-local-root.crt'),
            ingress=settings.ingress, timeout=10)
        response = None
        try:
            connection.request('GET', '/api/trpc/onboard.currentStep',
                               headers={'Accept': 'application/json'})
            response = connection.getresponse()
            raw = response.read(4097)
            expected = {'result': {'data': {'json': {'current': 'start', 'previous': None}}}}
            if (response.status != 200 or len(raw) > 4096 or
                    json.loads(raw, object_pairs_hook=unique_object) != expected):
                raise ValueError()
            return {'native_welcome_pending': True}
        finally:
            try:
                if response is not None:
                    response.close()
            finally:
                connection.close()
    except Exception:
        raise ValueError('Homarr native welcome readback failed') from None


PROOF_STEPS = []


def proof(*, _emit=True):
    import socket
    source, foundation, settings = load_release()
    PROOF_STEPS.append('artifact-import')
    foundation.verify(settings)
    PROOF_STEPS.append('foundation-config-secrets')
    runtime = foundation.Runtime()
    health, images = observe_health(foundation, settings)
    PROOF_STEPS.append('five-service-health')
    runtime.probe_issuer(settings)
    PROOF_STEPS.append('trusted-issuer')
    arcane = runtime.probe_arcane_handoff(settings)
    initial = Path('/srv/wildstone/platform/arcane/data/initial-admin-password').lstat()
    if (not stat.S_ISREG(initial.st_mode) or initial.st_uid != 0
            or initial.st_mode & 0o777 != 0o600 or initial.st_nlink != 1
            or not 0 < initial.st_size <= 4096):
        raise ValueError('native initial credential is not private')
    PROOF_STEPS.append('arcane-local-auth-handoff')
    runtime.probe_homarr(settings)
    PROOF_STEPS.append('homarr-live-ready')
    lldap = runtime.lldap_handoff(settings)
    PROOF_STEPS.append('lldap-private-operator-access')
    if Path('/var/lib/wildstone/homarr-onboarding/receipt.json').exists():
        raise ValueError('basic installer unexpectedly commissioned Homarr')
    transport = foundation._module('wildstone_acceptance_homarr_transport',
                                   source / 'platform/homarr/session.py')
    homarr_welcome = homarr_native_welcome(settings, transport)
    PROOF_STEPS.append('homarr-native-welcome-pending')
    unit = Path('/etc/systemd/system/wildstone-foundation-secrets.service')
    edge = Path('/etc/systemd/system/docker.service.requires/wildstone-foundation-secrets.service')
    if unit.is_symlink() or not unit.is_file() or unit.stat().st_uid != 0 or not edge.is_symlink():
        raise ValueError('boot unit dependency missing')
    if edge.resolve() != unit:
        raise ValueError('wrong boot dependency')
    unit_bytes = unit.read_bytes()
    if b'Before=docker.service' not in unit_bytes or b'ExecStart=' not in unit_bytes:
        raise ValueError('boot graph missing')
    from bootstrap import boot_install
    proposed = boot_install.plan(source)
    _, _, content = boot_install._bundle(source)
    boot_install._release_matches(Path(proposed['release']), content, Path('/'))
    boot_install._same_file(unit, content[boot_install.TEMPLATE].replace(
        b'@RELEASE_ROOT@', proposed['release'].encode()))
    active = command(['systemctl', 'is-active', 'wildstone-foundation-secrets.service'], allowed=(0, 3, 4)).strip() == b'active'
    boot_order = False
    if active:
        requires = command(['systemctl', 'show', 'docker.service', '-p', 'Requires', '--value']).decode().split()
        after = command(['systemctl', 'show', 'docker.service', '-p', 'After', '--value']).decode().split()
        gate_end = int(command(['systemctl', 'show', boot_install.UNIT, '-p', 'ExecMainExitTimestampMonotonic', '--value']))
        docker_start = int(command(['systemctl', 'show', 'docker.service', '-p', 'ExecMainStartTimestampMonotonic', '--value']))
        boot_order = boot_install.UNIT in requires and boot_install.UNIT in after and 0 < gate_end <= docker_start
    durable = hashlib.sha256()
    paths = [Path('/var/lib/wildstone/custody/age.key')]
    paths += sorted(p for p in Path('/srv/wildstone/config').rglob('*') if p.is_file() and '.git' not in p.parts)
    for path in paths:
        durable.update(str(path).encode() + b'\0' + path.read_bytes() + b'\0')
    result = {'status': 'verified', 'services': health, 'image_ids': images,
              'arcane_handoff': arcane == {'local_auth_enabled': True, 'oidc_disabled': True},
              'homarr_native_welcome': homarr_welcome,
              'homarr_handoff': homarr_welcome['native_welcome_pending'],
              # Pending native Homarr welcome, NOT an inventory of directory users.
              'account_setup_pending': homarr_welcome['native_welcome_pending'],
              'lldap_operator_access': lldap['private_ui_verified'], 'boot_installed': True, 'boot_gate_active': active,
              'boot_order_verified': boot_order,
              'dns': all(socket.gethostbyname(host) == settings.ingress
                         for host in route_hosts(foundation)),
              'client_ca': True, 'durable_digest': durable.hexdigest(),
              'generation': os.readlink('/run/wildstone/secrets/current'),
              'boot_id': Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
              'machine_id': Path('/etc/machine-id').read_text().strip()}
    validate_proof(result)
    # Evidence private in guest too; no remote response/session/credential persisted.
    target = STATE / 'proof.json'
    if target.exists():
        target.unlink()
    write_private(target, json.dumps(result).encode())
    if _emit:
        print('ACCEPTANCE-READBACK-PASS', flush=True)


def readback():
    proof(_emit=False)
    return json.loads((STATE / 'proof.json').read_text())


def settle():
    _, foundation, settings = load_release()
    deadline = time.monotonic() + 210
    while time.monotonic() < deadline:
        try:
            health, _ = observe_health(foundation, settings)
            if all(health.values()) and command(['systemctl', 'is-active', 'wildstone-foundation-secrets.service']).strip() == b'active':
                return {'status': 'settled'}
        except Exception:
            pass
        time.sleep(5)
    raise ValueError('service settling deadline')


def main():
    import argparse
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument('--mode', choices=('baseline', 'setup', 'readback', 'proof', 'settle', 'diagnose-arcane', 'diagnose-foundation', 'cli'), required=True)
    parser.add_argument('--sha256')
    args = parser.parse_args()
    if os.geteuid() != 0:
        raise SystemExit(2)
    try:
        if args.mode == 'cli':
            return invoke_cli()
        if args.mode == 'baseline':
            result = baseline()
        elif args.mode == 'setup':
            if not re.fullmatch('[a-f0-9]{64}', args.sha256 or ''):
                raise ValueError('archive digest required')
            result = setup(args.sha256)
        elif args.mode == 'diagnose-foundation':
            result = diagnose_foundation()
        elif args.mode == 'diagnose-arcane':
            result = diagnose_arcane()
        elif args.mode == 'readback':
            result = readback()
        elif args.mode == 'settle':
            result = settle()
        else:
            proof()
            return 0
    except Exception:
        result = {'status': 'FAIL', 'stage': args.mode, 'failure': 'private evidence withheld; no workaround applied'}
        if args.mode == 'readback':
            result['proof_steps'] = PROOF_STEPS
        if args.mode == 'proof':
            failure = STATE / 'proof-failure.json'
            if failure.exists():
                failure.unlink()
            write_private(failure, json.dumps(PROOF_STEPS).encode())
            return 1
    print(json.dumps(result), flush=True)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
