"""Hosted browser → production server → real pinned ABS qualification.

Only --allow-hosted-runtime on an ephemeral GitHub ubuntu-24.04 runner may
provision Docker resources/mounts. No packages, VM, QEMU, Homarr, account, library
or ingress configuration is installed. The isolated runner is discarded after
this gate; pulled digest images are intentionally left in that runner's cache.

Requirements prepared by CI, not this program: Compose 2.40.3 at the explicit
--compose path, catalog/ci-requirements.txt, Playwright 1.66.1 / greenlet 3.3.0,
Chromium 161.0.8219.4 (Playwright revision 1260),
root/CAP_SYS_ADMIN, /usr/bin/docker + mount/findmnt/umount/setpriv, and an
unprivileged runner account. --python must be its accessible qualification venv.
Use PLAYWRIGHT_BROWSERS_PATH through --browser-cache for an explicit shared
browser cache. Automated test clicks authorize ONLY the disposable fixture.

A pass proves this test's browser/backend/runtime/first-run/continuity path,
NOT the planned HTTPS URL, product ingress or a usable operator handoff. The
historical unexplained fresh-status intermittence remains a separate uncertainty;
a first failure stops this run and is never retried to manufacture green.
"""
from __future__ import annotations

import argparse
import hashlib
import http.client
import http.server
import ipaddress
import json
import os
import pwd
import secrets
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import types
from urllib.parse import urlsplit
from pathlib import Path


class QualificationError(RuntimeError):
    pass


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()


def verify_review(displayed, returned, stage):
    require(json.loads(displayed) == returned and returned.get('stage') == stage and
            returned.get('result') == 'planned' and returned.get('schema_version') == 2 and
            returned.get('installation_mode') == 'basic', 'exact browser review differs')
    unsigned = {k: v for k, v in returned.items() if k != 'digest'}
    require(hashlib.sha256(canonical(unsigned)).hexdigest() == returned['digest'], 'review digest differs')


def verify_continuity(complete, fresh, duplicate, before, after, ups_before, ups_after, files_before, files_after):
    require(complete.get('result') == 'complete' and complete.get('schema_version') == 2 and
            complete.get('installation_mode') == 'basic' and
            complete['handoff']['url_status'] == 'unverified' and
            complete['handoff']['manual_setup'] == 'pending', 'basic handoff differs')
    require(complete == fresh == duplicate, 'fresh status or duplicate differs; no retry')
    require(before == after and ups_before == ups_after and files_before == files_after,
            'rerun changed runtime or durable evidence')


def require(condition, category):
    if not condition:
        raise QualificationError(category)


def verify_runtime(app, image, rules, bindings, compose_file):
    labels = app['Config']['Labels']
    require(labels.get('com.docker.compose.project.config_files') == compose_file and
            labels.get('com.docker.compose.project') == 'audiobookshelf' and
            labels.get('com.docker.compose.service') == 'audiobookshelf', 'runtime ownership differs')
    require(app['Config']['Image'] == image and app['State']['Status'] == 'running' and
            app['State']['Health']['Status'] == 'healthy', 'runtime image or health differs')
    paths = {b['id']: b['path'] for b in bindings}
    expected = {(paths[r['id']], r['target'], not r['read_only']) for r in rules}
    mounts = app['Mounts']
    require(len(mounts) == len(expected) and all(m['Type'] == 'bind' and type(m['RW']) is bool for m in mounts)
            and {(m['Source'], m['Destination'], m['RW']) for m in mounts} == expected, 'runtime binds differ')
    return app['Id'], app['State']['StartedAt']


def verify_browser_version(version):
    # Playwright v1.66.1 packages/playwright-core/browsers.json: revision 1260.
    require(version == '161.0.8219.4', 'Chromium pin differs')
    return version


def verify_first_run(status):
    # Pinned upstream 1430c9fc642d586ff91c8d4cbed20aab2c47e473
    # server/Server.js GET /status reads Database.hasRootUser + settings only.
    # This observes no root initialization, NOT an enumeration of user accounts.
    require(status.get('app') == 'audiobookshelf' and status.get('serverVersion') == '2.38.0'
            and status.get('isInit') is False, 'native first-run status differs')
    return {'server_version': status['serverVersion'], 'is_init': status['isInit']}


def verify_mount(original, current):
    require(original == current, 'archive mount ownership changed')


def cleanup_containers(docker, compose_file):
    ids = docker('ps', '-aq', '--filter', 'label=com.docker.compose.project=audiobookshelf').splitlines()
    require(len(ids) <= 8, 'cleanup container bound exceeded')
    owned = []
    # Validate every candidate BEFORE any delete. Same project labels aren't ownership.
    for identifier in ids:
        app = json.loads(docker('inspect', identifier))[0]
        require(app['Config']['Labels'].get('com.docker.compose.project.config_files') == compose_file,
                'application cleanup ownership ambiguous')
        owned.append(app['Id'])
    for identifier in owned:
        app = json.loads(docker('inspect', identifier))[0]
        require(app['Id'] == identifier and
                app['Config']['Labels'].get('com.docker.compose.project.config_files') == compose_file,
                'application cleanup ownership changed')
        docker('rm', '-f', identifier)
    require(not docker('ps', '-aq', '--filter', 'label=com.docker.compose.project=audiobookshelf'),
            'application cleanup readback differs')
    return len(owned)


def make_relay(address, port=80):
    """Test-only loopback HTTP view, NOT product ingress, never a write proxy."""
    ip = ipaddress.IPv4Address(address)
    require(ip.is_private and not ip.is_unspecified and not ip.is_link_local, 'relay endpoint refused')
    class Relay(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            path = urlsplit(self.path)
            if path.scheme or path.netloc or path.path in ('/init', '/login') and path.query or path.path.startswith('/api/') or path.path == '/init':
                self.send_error(403); return
            client = http.client.HTTPConnection(address, port, timeout=15)
            try:
                client.request('GET', self.path, headers={'Accept': self.headers.get('Accept', '*/*')})
                response = client.getresponse()
                body = response.read(16 * 1024 * 1024 + 1)
                if len(body) > 16 * 1024 * 1024:
                    self.send_error(502); return
                self.send_response(response.status)
                self.send_header('Content-Type', response.getheader('Content-Type', 'application/octet-stream'))
                self.send_header('Content-Length', str(len(body)))
                self.send_header('Cache-Control', 'no-store')
                self.end_headers(); self.wfile.write(body)
            except (OSError, http.client.HTTPException):
                self.send_error(502)
            finally:
                client.close()
        def do_POST(self): self.send_error(405)
        do_PUT = do_DELETE = do_PATCH = do_POST
        def log_message(self, *args): pass
    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Relay)
    server.daemon_threads = True
    return server


def require_hosted_runner(opt_in, environment, *, uid=None, capabilities=None):
    # Must run before scratch creation, imports of optional tools, or subprocesses.
    if not opt_in:
        raise QualificationError('explicit runtime opt-in required')
    required = {'GITHUB_ACTIONS': 'true', 'RUNNER_ENVIRONMENT': 'github-hosted',
                'RUNNER_OS': 'Linux', 'ImageOS': 'ubuntu24'}
    if any(environment.get(k) != v for k, v in required.items()):
        raise QualificationError('ephemeral GitHub-hosted Ubuntu 24.04 required')
    scratch = environment.get('RUNNER_TEMP', '')
    if not scratch.startswith('/') or str(Path(scratch)) != scratch:
        raise QualificationError('canonical runner scratch required')
    if any(k in environment for k in ('DOCKER_HOST', 'DOCKER_CONTEXT', 'DOCKER_CONFIG',
                                      'DOCKER_TLS_VERIFY', 'DOCKER_CERT_PATH')):
        raise QualificationError('ambient Docker configuration refused')
    if uid is None:
        uid = os.geteuid()
    if capabilities is None:
        capabilities = int(next(line.split()[1] for line in Path('/proc/self/status').read_text().splitlines()
                                if line.startswith('CapEff:')), 16)
    if uid != 0 or not capabilities & (1 << 21):
        raise QualificationError('root and CAP_SYS_ADMIN required for owned archive mounts')


ROOT = Path(__file__).resolve().parents[2]
URL = 'http://127.0.0.1:8765'
# PyPI release JSON, reviewed wheel hashes. Ordinary-GIL CPython 3.11–3.14,
# Linux x86_64 only; these are installed by CI, never by this harness.
BROWSER_REQUIREMENTS = '''playwright==1.66.1 --hash=sha256:e7914239af3b60589b8f6c19ee6fb04a9d65ee094d1be30e7e839f5e71440aa7
greenlet==3.3.0 \\
    --hash=sha256:6cb3a8ec3db4a3b0eb8a3c25436c2d49e3505821802074969db017b87bc6a948 \\
    --hash=sha256:047ab3df20ede6a57c35c14bf5200fcf04039d50f908270d3f9a7a82064f543b \\
    --hash=sha256:087ea5e004437321508a8d6f20efc4cfec5e3c30118e1417ea96ed1d93950527 \\
    --hash=sha256:5773edda4dc00e173820722711d043799d3adb4f01731f40619e07ea2750b955
'''


def private_write(path, value):
    path.write_bytes(canonical(value))
    path.chmod(0o600)


def browser_step(step, spec_path):
    """Unprivileged child; only the production HTTP/browser seam is used."""
    require(os.geteuid() != 0, 'browser must be unprivileged')
    require(os.environ.get('CATALOG_OWNED_BROWSER') == '1', 'internal browser opt-in required')
    from playwright.sync_api import sync_playwright
    spec = json.loads(spec_path.read_bytes())
    state = spec_path.parent / 'browser-state.json'
    with sync_playwright() as playwright:
        # Match the existing opt-in browser tests: unprivileged OS account;
        # no Chromium user-namespace/sandbox prerequisite is added to Ubuntu CI.
        browser = playwright.chromium.launch(headless=True, chromium_sandbox=False)
        try:
            browser_version = verify_browser_version(browser.version)
            context = browser.new_context(storage_state=str(state) if state.exists() else None)
            page = context.new_page(viewport={'width': 1360, 'height': 980})
            page.set_default_timeout(90000)
            errors = []
            page.on('pageerror', lambda error: errors.append(type(error).__name__))
            if step == 'native':
                page.goto(spec['native_url'], wait_until='domcontentloaded')
                page.locator('input[type=password]').first.wait_for(state='visible')
                require('audiobookshelf' in page.title().lower(), 'native browser title differs')
                response = context.request.get(spec['native_url'] + '/status')
                require(response.status == 200, 'native browser status HTTP differs')
                observed = verify_first_run(response.json())
                return {'browser_version': browser_version, 'first_run': observed, 'password_fields': page.locator('input[type=password]').count()}
            page.goto(URL)
            page.locator('.app-row').first.wait_for(state='visible')
            require(page.locator('.app-row').count() == 6, 'catalog rows differ')
            page.get_by_role('button', name='Configure Audiobookshelf', exact=True).click()
            if step == 'publish':
                for binding in spec['bindings']:
                    page.locator('[name="binding-' + binding['id'] + '"]').fill(binding['path'])
                page.get_by_label('Timezone', exact=True).fill('America/Chicago')
            else:
                with page.expect_response(URL + '/api/install/status') as response:
                    page.get_by_role('button', name='Fetch fresh status', exact=True).click()
                observed = response.value.json()
                if observed.get('result') != ('complete' if step == 'status' else 'published'):
                    return {'result': 'browser_failed', 'boundary': 'fresh-status', 'backend_result': observed.get('result')}
                require(not errors, 'browser fresh-status script errors')
                if step == 'status':
                    return {'browser_version': browser_version, 'observed': observed}
            button = 'Review publication plan' if step == 'publish' else 'Review fresh deployment plan'
            stage = 'publish' if step == 'publish' else 'deploy'
            with page.expect_response(URL + '/api/install/plan/' + stage) as response:
                page.get_by_role('button', name=button, exact=True).click()
            returned = response.value.json()
            request = response.value.request.post_data_json
            page.wait_for_function('(stage) => {try{return JSON.parse(document.querySelector("#plan-json").textContent).stage === stage}catch{return false}}', arg=stage)
            verify_review(page.locator('#plan-json').inner_text(), returned, stage)
            require(page.locator('#approve-plan').is_disabled(), 'approval enabled before independent confirmation')
            page.get_by_label('I reviewed this exact plan and approve this stage only.').check()
            with page.expect_response(URL + '/api/install/execute', timeout=360000) as execution:
                page.get_by_role('button', name='Approve ' + ('publication' if stage == 'publish' else 'deployment') + ' only', exact=True).click()
            result = execution.value.json()
            expected = 'published' if stage == 'publish' else 'complete'
            if result.get('result') != expected:
                return {'result': 'browser_failed', 'boundary': 'approved-execute', 'backend_result': result.get('result')}
            page.wait_for_function('(result) => {try{return JSON.parse(document.querySelector("#observed-json").textContent).result === result}catch{return false}}', arg=expected, timeout=90000)
            observed = json.loads(page.locator('#observed-json').inner_text())
            require(observed == result and not errors, 'browser independent status or script errors differ')
            context.storage_state(path=str(state))
            return {'browser_version': browser_version, 'request': request, 'plan': returned, 'result': result,
                    'approval': execution.value.request.post_data_json['approval']}
        finally:
            browser.close()


def load_transport():
    # Existing bounded process-group supervisor, not another transaction engine.
    path = ROOT / 'platform/homarr/tests/real_homarr_smoke.py'
    module = types.ModuleType('web_qualification_transport')
    module.__file__ = str(path)
    sys.modules[module.__name__] = module
    exec(compile(path.read_bytes(), str(path), 'exec'), module.__dict__)
    return module


def execute(args):
    require_hosted_runner(args.allow_hosted_runtime, os.environ)
    require('ID=ubuntu' in Path('/etc/os-release').read_text() and
            'VERSION_ID="24.04"' in Path('/etc/os-release').read_text() and
            os.uname().machine == 'x86_64', 'actual Ubuntu 24.04 amd64 required')
    account = pwd.getpwnam(args.browser_user)
    require(account.pw_uid != 0, 'unprivileged browser account required')
    for executable in (args.python, args.compose, '/usr/bin/docker', '/usr/bin/mount',
                       '/usr/bin/umount', '/usr/bin/findmnt', '/usr/bin/setpriv'):
        require(Path(executable).is_absolute() and os.access(executable, os.X_OK), 'required executable missing')
    require(args.browser_cache and Path(args.browser_cache).is_absolute(), 'explicit shared browser cache required')
    transport = load_transport()
    token = 'catalog-web-' + secrets.token_hex(8)
    report = {'schema_version': 1, 'result': 'failed', 'stage': 'setup', 'commands': [],
              'qualification': 'hosted-real-browser-and-ABS',
              'planned_https_url': 'unverified', 'relay': 'test-only; not product ingress',
              'operator_handoff_usable': False,
              'historical_fresh_status_intermittence': 'unresolved; first failure retained; no retry'}
    root = browser_root = None
    server = relay = relay_thread = None
    network_id = None
    network_attempted = False
    mounts = []
    pending_mounts = []
    endpoint_identity = None
    original_cwd = Path.cwd()
    root_identity = browser_identity = None
    runtime_started = False
    baseline_networks = baseline_volumes = None
    cleanup_errors = []

    def run(argv, category, timeout=120, allowed=(0,)):
        start = time.monotonic()
        event = {'category': category}
        report['commands'].append(event)
        try:
            result = transport.run_capture(argv, timeout=timeout, allowed=tuple(range(256)))
            event.update(exit=result.returncode, stdout_bytes=len(result.stdout.encode()),
                         stderr_bytes=len(result.stderr.encode()))
            require(result.returncode in allowed, 'bounded command failed')
            return result
        finally:
            event['elapsed_ms'] = round((time.monotonic() - start) * 1000)

    def docker(*argv):
        now = Path('/var/run/docker.sock').stat()
        require((now.st_dev, now.st_ino, stat.S_IFMT(now.st_mode)) == endpoint_identity, 'Docker endpoint changed')
        result = run(['/usr/bin/docker', '--config', str(root / 'docker-config'), '--host',
                      'unix:///var/run/docker.sock', *argv], 'docker-' + argv[0]).stdout.strip()
        after = Path('/var/run/docker.sock').stat()
        require((after.st_dev, after.st_ino, stat.S_IFMT(after.st_mode)) == endpoint_identity, 'Docker endpoint changed')
        return result

    def mount_observation(path):
        result = run(['/usr/bin/findmnt', '--json', '--mountpoint', str(path), '-o', 'TARGET,SOURCE,FSTYPE,ID'], 'archive-observe')
        rows = json.loads(result.stdout)['filesystems']
        require(len(rows) == 1 and rows[0]['target'] == str(path) and rows[0]['fstype'] == 'tmpfs', 'archive mount not exact')
        return rows[0]

    def ups():
        path = root / 'compose.jsonl'
        require(not path.exists() or path.stat().st_size <= 1024 * 1024, 'Compose ledger overflow')
        return [a for a in (json.loads(line) for line in path.read_text().splitlines()) if 'up' in a] if path.exists() else []

    def stop_server():
        nonlocal server
        if server is not None:
            transport._retire_process_group(server, server.pid, time.monotonic() + 5)
            require(server.poll() is not None, 'server cleanup failed')
            server = None

    def start_server():
        nonlocal server
        # No pipe buffering/log transcript: HTTP outcomes and fresh CLI diagnostics
        # are retained separately as closed categories, counts and elapsed times.
        with socket.socket() as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            probe.bind(('127.0.0.1', 8765))
        server = subprocess.Popen([args.python, '-B', '-m', 'catalog.web_server', '--port', '8765',
                                   '--backend-config', str(root / 'backend.json')],
                                  stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                  start_new_session=True, close_fds=True,
                                  env={**child_env, 'TMPDIR': str(root / 'validation')})
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            require(not transport._direct_child_exited(server), 'production server exited before readiness')
            client = http.client.HTTPConnection('127.0.0.1', 8765, timeout=1)
            try:
                client.request('GET', '/api/catalog')
                response = client.getresponse()
                if response.status == 200:
                    require(len(response.read(65537)) <= 65536, 'catalog response overflow')
                    return
            except OSError:
                pass
            finally:
                client.close()
            time.sleep(0.05)
        raise QualificationError('production server startup timeout')

    def browser(step, spec):
        path = browser_root / 'spec.json'
        private_write(path, spec); os.chown(path, account.pw_uid, account.pw_gid)
        env = ['HOME=' + str(browser_root), 'TMPDIR=' + str(browser_root), 'PYTHONDONTWRITEBYTECODE=1',
               'CATALOG_OWNED_BROWSER=1', 'PLAYWRIGHT_BROWSERS_PATH=' + args.browser_cache]
        result = run(['/usr/bin/setpriv', '--reuid=' + str(account.pw_uid), '--regid=' + str(account.pw_gid),
                      '--clear-groups', '/usr/bin/env', *env, args.python, '-B', '-m',
                      'catalog.tests.real_web_install_qualification', '--browser-step', step, '--spec', str(path)],
                     'browser-' + step, timeout=480, allowed=(0, 1))
        value = json.loads(result.stdout)
        if result.returncode != 0:
            backend_result = value.get('backend_result')
            if backend_result not in ('refused', 'published', 'complete', 'recovery_required'):
                backend_result = 'unknown'
            report.setdefault('browser_failures', []).append({'step': step, 'backend_result': backend_result,
                'boundary': value.get('boundary', 'browser-operation'), 'category': value.get('category', 'bounded browser operation failed')})
            raise QualificationError('browser failed; no retry')
        return value

    def cli(action, approval=None):
        argv = ['/usr/bin/env', 'HOME=/nonexistent', 'TMPDIR=' + str(root / 'validation'),
                'PYTHONDONTWRITEBYTECODE=1', args.python, '-B', '-m', 'catalog', action,
                '--backend-config', str(root / 'backend.json'), '--request', str(root / 'request.json')]
        if approval:
            private_write(root / 'approval.json', approval)
            argv += ['--approval', str(root / 'approval.json')]
        result = run(argv, 'cli-' + action, timeout=120, allowed=(0, 2))
        value = json.loads(result.stdout)
        report.setdefault('cli_observations', []).append({'action': action, 'result': value.get('result'),
                                                       'phase': value.get('install_phase')})
        return value

    try:
        os.chdir(ROOT)
        # Check pins before any runtime effects; never install dependencies here.
        require(run([args.compose, 'version', '--short'], 'compose-version').stdout.strip().removeprefix('v') == '2.40.3', 'Compose pin differs')
        versions = run([args.python, '-B', '-c', 'import yaml,importlib.metadata as m; print(yaml.__version__,m.version("playwright"))'], 'python-dependencies').stdout.split()
        require(versions == ['6.0.3', '1.66.1'], 'qualification dependency pins differ')
        root = Path(tempfile.mkdtemp(prefix=token + '-', dir=os.environ['RUNNER_TEMP']))
        root.chmod(0o700); root_identity = (root.stat().st_dev, root.stat().st_ino)
        browser_root = Path(tempfile.mkdtemp(prefix=token + '-browser-', dir=os.environ['RUNNER_TEMP']))
        browser_root.chmod(0o700); os.chown(browser_root, account.pw_uid, account.pw_gid)
        browser_identity = (browser_root.stat().st_dev, browser_root.stat().st_ino)
        child_env = {'PATH': '/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin',
                     'HOME': '/nonexistent', 'LANG': 'C.UTF-8', 'PYTHONDONTWRITEBYTECODE': '1'}
        for name in ('docker-config', 'transactions', 'install-state', 'validation'):
            (root / name).mkdir(mode=0o700)
        private_write(root / 'docker-config/config.json', {})
        info = Path('/var/run/docker.sock').stat()
        require(stat.S_ISSOCK(info.st_mode), 'local Docker socket required')
        endpoint_identity = (info.st_dev, info.st_ino, stat.S_IFMT(info.st_mode))
        require(not docker('ps', '-aq'), 'ephemeral daemon must have zero containers')
        require(not docker('network', 'ls', '--filter', 'name=^wildstone-routing$', '-q'), 'routing network already exists')
        baseline_networks = sorted(docker('network', 'ls', '--no-trunc', '-q').splitlines())
        baseline_volumes = sorted(docker('volume', 'ls', '-q').splitlines())
        runtime_started = True
        source = ROOT / 'catalog/bundled'
        rules = json.loads((source / 'projects/audiobookshelf/project.metadata.json').read_bytes())['installation']['bindings']
        model = json.loads((source / 'projects/audiobookshelf/compose.rendered.json').read_bytes())
        image = model['services']['audiobookshelf']['image']
        bindings = []
        for rule in rules:
            parent = root / ('binding-' + rule['id']); parent.mkdir(mode=0o750)
            leaf = parent / 'data'
            if rule['kind'] == 'external':
                leaf.mkdir(mode=0o750)
                # Register exact mount observation even if the create response is lost.
                pending_mounts.append(str(leaf))
                try:
                    run(['/usr/bin/mount', '-t', 'tmpfs', '-o', 'size=1m,uid=1000,gid=1000,mode=0750', token, str(leaf)], 'archive-create')
                finally:
                    observed = mount_observation(leaf)
                    require(observed['source'] == token, 'archive mount source differs')
                    mounts.append(observed)
                    pending_mounts.remove(str(leaf))
            bindings.append({'id': rule['id'], 'path': str(leaf)})
        report['stage'] = 'network'
        network_attempted = True
        try:
            docker('network', 'create', '--label', 'org.wildstone.qualification=' + token, 'wildstone-routing')
        finally:
            networks = json.loads(docker('network', 'inspect', 'wildstone-routing'))
            require(len(networks) == 1 and networks[0]['Labels'].get('org.wildstone.qualification') == token,
                    'routing network ownership differs')
            network_id = networks[0]['Id']
        repo = root / 'repo'; repo.mkdir(); (repo / 'projects').mkdir()
        def git(*argv): return run(['/usr/bin/git', '-C', str(repo), *argv], 'git-' + argv[0]).stdout.strip()
        git('init', '-q', '-b', 'main'); git('config', 'user.name', 'Qualification fixture')
        git('config', 'user.email', 'fixture@example.invalid')
        (repo / 'README').write_text('disposable hosted browser qualification\n')
        git('add', 'README'); git('commit', '-qm', 'fixture baseline')
        parent_commit = git('rev-parse', 'HEAD')
        host = 'host_' + secrets.token_hex(16)
        private_write(root / 'hosts.json', {'schema_version': 1, 'hosts': {host: ['audiobookshelf']}})
        wrapper = root / 'record-real-compose'
        wrapper.write_text('#!' + args.python + '\nimport json,os,sys\nwith open(' + repr(str(root / 'compose.jsonl')) +
                           ',"a") as f: f.write(json.dumps(sys.argv[1:])+"\\n")\nos.execv(' + repr(args.compose) +
                           ',[' + repr(args.compose) + ',*sys.argv[1:]])\n')
        wrapper.chmod(0o700)
        backend = dict(repository_root=str(repo), catalog_path=str(source / 'catalog-v1.json'),
                       catalog_source_root=str(source), known_hosts_path=str(root / 'hosts.json'), observing_host=host,
                       transaction_root=str(root / 'transactions'), scratch_root=str(root / 'validation'),
                       install_state_root=str(root / 'install-state'), docker_endpoint='unix:///var/run/docker.sock',
                       docker_executable='/usr/bin/docker', compose_executable=str(wrapper),
                       arcane_origin='https://arcane.wildstone.home.arpa')
        private_write(root / 'backend.json', backend)
        spec = {'bindings': bindings}
        start_server()
        report['stage'] = 'browser-publication'
        publication = browser('publish', spec)
        request = publication['request']; private_write(root / 'request.json', request)
        require(request['schema_version'] == 2 and request['catalog']['id'] == 'audiobookshelf' and
                request['bindings'] == bindings and set(request['options']) == {'application_origin', 'timezone'}, 'browser canonical basic request differs')
        require(not docker('ps', '-aq') and not ups() and all(not Path(b['path']).exists() for b, r in zip(bindings, rules) if r['kind'] == 'application-owned'),
                'publication had application runtime effects')
        require(git('rev-parse', 'HEAD') == publication['result']['commit'] and
                git('rev-parse', 'HEAD^') == parent_commit and not git('status', '--porcelain'), 'publication Git readback differs')
        report['publication'] = {'result': publication['result']['result'], 'plan_digest': publication['plan']['digest'],
                                 'zero_compose_up_count': len(ups()), 'container_count': len(docker('ps', '-aq').splitlines())}
        report['stage'] = 'browser-deployment'
        deployment = browser('deploy', spec)
        require(deployment['request'] == request and deployment['plan']['digest'] != publication['plan']['digest'], 'fresh deployment identity differs')
        identifiers = docker('ps', '-aq', '--filter', 'label=com.docker.compose.project=audiobookshelf').splitlines()
        require(len(identifiers) == 1, 'real application container not unique')
        app = json.loads(docker('inspect', identifiers[0]))[0]
        compose_file = str(repo / 'projects/audiobookshelf/compose.yaml')
        before = verify_runtime(app, image, rules, bindings, compose_file)
        require(len(ups()) == 1, 'real Compose up count differs')
        for mount in mounts: verify_mount(mount, mount_observation(Path(mount['target'])))
        report['runtime'] = {'health': app['State']['Health']['Status'], 'mount_count': len(app['Mounts']), 'image': app['Config']['Image']}
        report['stage'] = 'native-first-run'
        address = app['NetworkSettings']['Networks']['wildstone-routing']['IPAddress']
        relay = make_relay(address)
        relay_thread = threading.Thread(target=relay.serve_forever, daemon=True); relay_thread.start()
        spec['native_url'] = 'http://127.0.0.1:' + str(relay.server_port)
        report['native'] = browser('native', spec)
        # A deterministic filesystem continuity sentinel, not initialized app data
        # or a backup/restore proof. Never inspect or modify the application's DB.
        owned = {b['id']: Path(b['path']) for b in bindings}
        sentinel = owned['metadata'] / 'qualification-continuity-sentinel'
        sentinel.write_bytes(secrets.token_bytes(32)); os.chown(sentinel, 1000, 1000); sentinel.chmod(0o600)
        durable = [owned['config'] / '.wildstone-audiobookshelf.env', sentinel, *(root / 'install-state').glob('*.json')]
        require(len(durable) >= 3, 'durable install receipt absent')
        files_before = {str(p): p.read_bytes() for p in durable}
        ups_before = ups()
        report['stage'] = 'restart-fresh-status-duplicate'
        stop_server(); start_server()
        report['restarted_browser_status'] = browser('status', spec)['observed']['result']
        fresh = cli('install-status')
        # Never submit a duplicate after a failed fresh status.
        require(fresh == deployment['result'], 'fresh CLI status differs; no retry')
        duplicate = cli('install-execute', deployment['approval'])
        after_app = json.loads(docker('inspect', app['Id']))[0]
        after = verify_runtime(after_app, image, rules, bindings, compose_file)
        files_after = {str(p): p.read_bytes() for p in durable}
        verify_continuity(deployment['result'], fresh, duplicate, before, after, ups_before, ups(), files_before, files_after)
        report['continuity'] = {'same_container_and_started_at': before == after, 'compose_up_count': len(ups()),
                                'durable_files_compared': len(durable), 'sentinel': 'byte-identical'}
        report['native_after_duplicate'] = browser('native', spec)
        report['result'] = 'passed'
        report['stage'] = 'complete'
    except BaseException as error:
        # No raw exception, request, runtime logs, filesystem path or API body is public.
        report['failure_type'] = type(error).__name__
        report['failure_category'] = str(error) if isinstance(error, QualificationError) else 'bounded operation failed'
        report['result'] = 'failed'
        if runtime_started:
            try:
                ids = docker('ps', '-aq', '--filter', 'label=com.docker.compose.project=audiobookshelf').splitlines()
                report['failure_runtime'] = {'container_count': len(ids)}
                if len(ids) == 1:
                    state = json.loads(docker('inspect', ids[0]))[0]['State']
                    report['failure_runtime'].update(status=state.get('Status'), health=state.get('Health', {}).get('Status'),
                                                     exit_code=state.get('ExitCode'), oom=state.get('OOMKilled'))
            except BaseException:
                report['failure_runtime'] = {'observation': 'unavailable'}
    finally:
        # All runtime deletion is exact immutable-ID + provenance readback; no
        # compose down, prune, label-selector deletion or foreign-resource cleanup.
        if pending_mounts:
            cleanup_errors.append('mount-ownership-unknown')
        if network_attempted and network_id is None:
            cleanup_errors.append('network-ownership-unknown')
        for action in ('server', 'relay', 'containers', 'network', 'mounts', 'readback'):
            try:
                if action == 'server': stop_server()
                elif action == 'relay' and relay:
                    relay.shutdown(); relay.server_close(); relay_thread.join(timeout=20)
                    require(not relay_thread.is_alive(), 'relay cleanup failed')
                elif action == 'containers' and runtime_started:
                    report['removed_containers'] = cleanup_containers(docker, str(root / 'repo/projects/audiobookshelf/compose.yaml'))
                elif action == 'network' and network_id:
                    item = json.loads(docker('network', 'inspect', network_id))[0]
                    require(item['Id'] == network_id and item['Labels'].get('org.wildstone.qualification') == token and not item['Containers'], 'network cleanup ownership changed')
                    docker('network', 'rm', network_id)
                    require(network_id not in docker('network', 'ls', '--no-trunc', '-q').splitlines(), 'network cleanup readback differs')
                elif action == 'mounts':
                    for mount in reversed(mounts):
                        verify_mount(mount, mount_observation(Path(mount['target'])))
                        run(['/usr/bin/umount', mount['target']], 'archive-remove')
                        result = run(['/usr/bin/findmnt', '--mountpoint', mount['target']], 'archive-absent', allowed=(0, 1))
                        require(result.returncode == 1, 'mount cleanup readback differs')
                elif action == 'readback' and runtime_started:
                    require(not docker('ps', '-aq') and
                            sorted(docker('network', 'ls', '--no-trunc', '-q').splitlines()) == baseline_networks and
                            sorted(docker('volume', 'ls', '-q').splitlines()) == baseline_volumes,
                            'unexpected remaining runtime resource; preserved, never pruned')
            except BaseException:
                cleanup_errors.append(action)
        # Do not delete even owned files if runtime/mount cleanup is uncertain.
        if not cleanup_errors:
            for tree, identity in ((root, root_identity), (browser_root, browser_identity)):
                if tree:
                    try:
                        require((tree.stat().st_dev, tree.stat().st_ino) == identity, 'private root identity changed')
                        count = 0
                        for _base, dirs, files in os.walk(tree, followlinks=False):
                            count += len(dirs) + len(files)
                            require(count <= 10000, 'private cleanup bound exceeded')
                        shutil.rmtree(tree)
                        require(not tree.exists(), 'private cleanup readback differs')
                    except BaseException:
                        cleanup_errors.append('private-root')
        if cleanup_errors:
            report['result'] = 'failed'
        report['cleanup'] = {'result': 'failed' if cleanup_errors else 'passed', 'failed_boundaries': cleanup_errors}
        os.chdir(original_cwd)
    # Closed report only. No browser state, usernames, selected private paths,
    # credentials, raw native response, Docker logs or ephemeral IDs are emitted.
    print(canonical(report).decode())
    return 0 if report['result'] == 'passed' else 1


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--print-browser-requirements', action='store_true', help='print hash-locked browser Python wheels without runtime effects')
    parser.add_argument('--allow-hosted-runtime', action='store_true', help='authorize ONLY ephemeral hosted runner runtime effects')
    parser.add_argument('--compose', default='/usr/libexec/docker/cli-plugins/docker-compose', help='already installed direct Compose 2.40.3')
    parser.add_argument('--python', default=sys.executable, help='absolute qualification venv interpreter accessible to runner account')
    parser.add_argument('--browser-user', default='runner', help='unprivileged browser account')
    parser.add_argument('--browser-cache', help='absolute Playwright 1.66.1 Chromium cache, readable by browser account')
    parser.add_argument('--browser-step', choices=('publish', 'deploy', 'status', 'native'), help=argparse.SUPPRESS)
    parser.add_argument('--spec', type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.print_browser_requirements:
        print(BROWSER_REQUIREMENTS, end=''); return 0
    if args.browser_step:
        try:
            result = browser_step(args.browser_step, args.spec)
            print(canonical(result).decode()); return 1 if result.get('result') == 'browser_failed' else 0
        except QualificationError as error:
            print(canonical({'result': 'browser_failed', 'category': str(error)}).decode()); return 1
        except BaseException:
            print('{"result":"browser_failed"}'); return 1
    try:
        require_hosted_runner(args.allow_hosted_runtime, os.environ)
    except QualificationError as error:
        print(canonical({'result': 'refused', 'reason': str(error)}).decode()); return 2
    try:
        return execute(args)
    except BaseException as error:
        print(canonical({'result': 'refused', 'stage': 'preflight', 'failure_type': type(error).__name__}).decode())
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
