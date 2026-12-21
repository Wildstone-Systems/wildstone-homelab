"""Hosted browser → production server → real pinned ABS qualification.

Only --allow-hosted-runtime on an ephemeral GitHub ubuntu-24.04 runner may
provision Docker resources/mounts. No packages, VM, QEMU, Homarr, account, library
or ingress configuration is installed. The isolated runner is discarded after
this gate; pulled digest images are intentionally left in that runner's cache.

Requirements prepared by CI, not this program: Compose 2.40.3 at the explicit
--compose path, catalog/ci-requirements.txt, Playwright 1.66.1 / greenlet 3.3.0,
Chromium 161.0.8219.4 (Playwright revision 1260),
root/CAP_SYS_ADMIN, /usr/bin/docker + mount/findmnt/umount/setpriv, existing
/usr/bin/ssh, /usr/bin/ssh-keygen, /usr/sbin/sshd, root-owned non-writable
/run/sshd, and an unprivileged runner account allowed by native Ubuntu SSH/PAM
policy. No host SSH service is started, stopped or reconfigured. --python must be
its accessible qualification venv. Before any application/runtime/mount/network
effects, an independent owned generated-key SSH fixture verifies actual public-key
authentication with UsePAM yes. Native account denials fail closed; the harness
neither reads shadow/password data nor implements lock/expiry/shell policy. No
account, password, PAM file or host SSH configuration is changed. The auth probe
creates only owned fixture files/listeners/processes.
Use PLAYWRIGHT_BROWSERS_PATH through --browser-cache for an explicit shared
browser cache. Automated test clicks authorize ONLY the disposable fixture.

A pass proves the documented private SSH-forward command in this owned fixture
plus browser/backend/runtime/first-run/continuity, NOT a future operator's SSH
connection or planned HTTPS URL. Only the separate --verify-owned-recreation
opt-in additionally recreates this already-owned fixture using canonical direct
Compose (no pull/build/data removal), then verifies changed container identity,
preserved authority and fresh CLI/native SSH access. IP reuse is valid; it does
not prove the old address/command became invalid. No exact-install replay or
receipt erasure is permitted. The
historical unexplained fresh-status intermittence remains a separate uncertainty;
a first failure stops this run and is never retried to manufacture green.
"""
from __future__ import annotations

import argparse
import hashlib
import http.client
import ipaddress
import json
import os
import pwd
import secrets
import select
import signal
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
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
    require(not app['HostConfig']['PortBindings'] and app['HostConfig']['NetworkMode'] != 'host' and
            not any(app['NetworkSettings']['Ports'].values()), 'application publishes host ports')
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


def handoff_ssh_argv(access, address, config):
    """Use the production argv verbatim except the fixture SSH login/config."""
    ip = ipaddress.IPv4Address(address)
    require(ip.is_private and not (ip.is_loopback or ip.is_unspecified or ip.is_link_local),
            'private handoff endpoint refused')
    expected = 'ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:18765:' + str(ip) + ':80 SSH_USER@SSH_HOST'
    require(access.get('status') == 'available' and access.get('native_status') == 'verified' and
            access.get('ssh_forward_status') == 'unverified' and access.get('operator_handoff_usable') is False and
            access.get('host_endpoint') == {'address': str(ip), 'port': 80, 'network': 'wildstone-routing'} and
            access.get('local_url') == 'http://127.0.0.1:18765' and access.get('tunnel_command') == expected,
            'fresh private handoff differs')
    words = access['tunnel_command'].split()
    return ['/usr/bin/ssh', '-F', str(config), *words[1:-1], 'fixture-host']


def ssh_preflight():
    # Never install openssh-server: package scripts can activate a host service.
    for executable in ('/usr/bin/ssh', '/usr/bin/ssh-keygen', '/usr/sbin/sshd'):
        require(os.access(executable, os.X_OK), 'SSH prerequisite gap: ' + executable)
    directory = Path('/run/sshd')
    require(directory.is_dir() and not directory.is_symlink() and directory.stat().st_uid == 0 and
            directory.stat().st_mode & 0o022 == 0,
            'SSH prerequisite gap: existing root-owned non-writable /run/sshd required; not created by harness')


def tcp_listeners(port):
    rows = []
    for family in ('tcp', 'tcp6'):
        for line in Path('/proc/net/' + family).read_text().splitlines()[1:]:
            fields = line.split()
            if fields[3] == '0A' and int(fields[1].split(':')[1], 16) == port:
                rows.append((family, fields[1].split(':')[0], fields[9]))
    return rows


def verify_owned_listener(pid, port):
    rows = tcp_listeners(port)
    sockets = {str(fd.readlink()) for fd in Path('/proc/' + str(pid) + '/fd').iterdir()}
    require(len(rows) == 1 and rows[0][:2] == ('tcp', '0100007F') and
            'socket:[' + rows[0][2] + ']' in sockets, 'SSH listener not exact owned IPv4 loopback')


def wait_ssh_listener(process, port):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        require(os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is None,
                'SSH fixture exited before listening; existing account/key/config prerequisites unmet')
        if tcp_listeners(port):
            verify_owned_listener(process.pid, port)
            return
        time.sleep(0.05)
    raise QualificationError('SSH fixture listener timeout')


def retire_ssh_descendants(parent, grace=2):
    # sshd's post-authentication children can create their own sessions. A PGID
    # alone is insufficient. First let closed clients disconnect normally, then
    # pin only proven descendants with pidfds (no name/port based signaling).
    def children(pid):
        try:
            return [int(v) for v in Path('/proc/' + str(pid) + '/task/' + str(pid) + '/children').read_text().split()]
        except FileNotFoundError:
            return []
    deadline = time.monotonic() + grace
    while children(parent) and time.monotonic() < deadline:
        time.sleep(0.05)
    owned = []
    try:
        def collect(pid):
            for child in children(pid):
                require(len(owned) < 32, 'SSH descendant cleanup bound exceeded')
                try:
                    fd = os.pidfd_open(child)
                except ProcessLookupError:
                    continue
                owned.append(fd)
                try:
                    status = Path('/proc/' + str(child) + '/status').read_text()
                except FileNotFoundError:
                    continue
                require(next(line.split()[1] for line in status.splitlines() if line.startswith('PPid:')) == str(pid),
                        'SSH descendant ownership differs')
                collect(child)
        collect(parent)
        for fd in reversed(owned):
            try:
                signal.pidfd_send_signal(fd, signal.SIGKILL)
            except ProcessLookupError:
                pass
        for fd in owned:
            poller = select.poll(); poller.register(fd, select.POLLIN)
            require(poller.poll(5000), 'SSH descendant cleanup timeout')
    finally:
        for fd in owned: os.close(fd)


class SSHFixture:
    """An independent sshd, never a host service. All material is disposable."""
    def __init__(self, root, account, run, transport, address):
        self.root, self.account, self.run, self.transport = root / 'ssh', account, run, transport
        self.address = address
        self.listener = self.client = None
        self.fault_target = None
        self.config = self.root / 'client.conf'
        self.daemon_config = self.root / 'sshd.conf'
        self.known_hosts = self.root / 'known_hosts'

    def client_argv(self, access):
        return ['/usr/bin/setpriv', '--reuid=' + str(self.account.pw_uid),
                '--regid=' + str(self.account.pw_gid), '--clear-groups', '/usr/bin/env', '-i',
                'HOME=' + str(self.root), 'PATH=/usr/bin:/bin', 'LC_ALL=C',
                *handoff_ssh_argv(access, self.address, self.config)]

    def check_authentication(self):
        """No session/target request: observe post-auth local forwarding only.

        ssh.c calls ssh_session2/ssh_init_forwarding after ssh_login. This
        catches native account policy and actual generated-key authentication
        failures before application effects, without inventing their policies.
        Ubuntu 1:9.6p1-3ubuntu13 debian-config.patch uses UsePAM yes;
        auth.c allowed_user skips platform_locked_account when PAM is enabled,
        but monitor.c still requires PAM account acceptance after public-key
        authentication (auth-pam.c do_pam_account -> pam_acct_mgmt). Password
        and keyboard-interactive authentication remain disabled in our fixture.
        The held, non-listening loopback target is not a product handoff.
        """
        try:
            require(self.client is None, 'SSH authentication client already owned')
            argv = ['/usr/bin/setpriv', '--reuid=' + str(self.account.pw_uid),
                    '--regid=' + str(self.account.pw_gid), '--clear-groups', '/usr/bin/env', '-i',
                    'HOME=' + str(self.root), 'PATH=/usr/bin:/bin', 'LC_ALL=C',
                    '/usr/bin/ssh', '-F', str(self.config), '-N', '-o', 'ExitOnForwardFailure=yes',
                    '-L', '127.0.0.1:18765:127.0.0.1:' + str(self.fault_port), 'fixture-host']
            self.client = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, close_fds=True, start_new_session=True,
                env={'PATH': '/usr/bin:/bin', 'LANG': 'C'})
            wait_ssh_listener(self.client, 18765)
        except (OSError, QualificationError):
            raise QualificationError('SSH prerequisite gap: owned fixture authentication unverified') from None
        finally:
            self.stop_client()

    def check_occupied(self, access):
        occupied = socket.socket()
        try:
            occupied.bind(('127.0.0.1', 18765))
            result = self.run(self.client_argv(access), 'ssh-occupied-port', timeout=15, allowed=(255,))
            require(result.returncode == 255 and 'Address already in use' in result.stderr,
                    'SSH occupied-port refusal not observed')
        finally:
            occupied.close()

    def forward(self, access, *, fault_forward=None):
        require(self.client is None, 'SSH client already owned')
        argv = self.client_argv(access)
        if fault_forward is not None:
            require(fault_forward == '127.0.0.1:18765:127.0.0.1:' + str(self.fault_port),
                    'unreachable fixture target differs')
            argv[argv.index('-L') + 1] = fault_forward
        self.client = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, close_fds=True, start_new_session=True,
            env={'PATH': '/usr/bin:/bin', 'LANG': 'C'})
        wait_ssh_listener(self.client, 18765)
        verify_owned_listener(self.client.pid, 18765)

    def stop_client(self):
        if self.client is not None:
            self.transport._retire_process_group(self.client, self.client.pid, time.monotonic() + 5)
            require(self.client.poll() is not None and not tcp_listeners(18765), 'SSH client cleanup differs')
            self.client = None

    def check_unreachable(self, access):
        # ExitOnForwardFailure covers local binding, NOT target reachability.
        # This deliberately altered fault argv never qualifies the product path.
        self.stop_client()
        self.forward(access, fault_forward='127.0.0.1:18765:127.0.0.1:' + str(self.fault_port))
        client = http.client.HTTPConnection('127.0.0.1', 18765, timeout=3)
        try:
            client.request('GET', '/status')
            client.getresponse()
        except (OSError, http.client.HTTPException):
            return 'connection-failed-as-expected'
        else:
            raise QualificationError('unreachable SSH channel unexpectedly returned HTTP')
        finally:
            client.close()
            self.stop_client()

    def close(self):
        # Try every owned boundary even when one cleanup fails. Retain private
        # files on uncertainty; never signal a host service or search by name.
        errors = []
        for action in ('client', 'listener', 'target'):
            try:
                if action == 'client': self.stop_client()
                elif action == 'listener' and self.listener is not None:
                    try:
                        retire_ssh_descendants(self.listener.pid)
                    finally:
                        self.transport._retire_process_group(self.listener, self.listener.pid, time.monotonic() + 5)
                    require(self.listener.poll() is not None and not tcp_listeners(self.port),
                            'SSH listener cleanup differs')
                    self.listener = None
                elif action == 'target' and self.fault_target is not None:
                    self.fault_target.close(); self.fault_target = None
            except BaseException:
                errors.append(action)
        require(not errors, 'SSH owned cleanup incomplete')

    def write(self, path, text, client=False):
        path.write_text(text); path.chmod(0o600)
        if client: os.chown(path, self.account.pw_uid, self.account.pw_gid)

    def start(self):
        self.root.mkdir(mode=0o700)
        os.chown(self.root, self.account.pw_uid, self.account.pw_gid)
        for name in ('host', 'client'):
            key = self.root / name
            self.run(['/usr/bin/ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', str(key)], 'ssh-keygen', timeout=10)
            key.chmod(0o600)
            if name == 'client': os.chown(key, self.account.pw_uid, self.account.pw_gid)
        self.write(self.known_hosts, 'fixture-key ' + (self.root / 'host.pub').read_text(), client=True)
        self.write(self.root / 'authorized_keys', 'restrict,port-forwarding ' + (self.root / 'client.pub').read_text(), client=True)
        # Held but not listening: an owned deterministic connection-refused target.
        self.fault_target = socket.socket()
        self.fault_target.bind(('127.0.0.1', 0))
        self.fault_port = self.fault_target.getsockname()[1]
        with_socket = socket.socket()
        try:
            with_socket.bind(('127.0.0.1', 0)); self.port = with_socket.getsockname()[1]
        finally:
            with_socket.close()
        q = lambda p: json.dumps(str(p))
        self.write(self.daemon_config, '\n'.join([
            'ListenAddress 127.0.0.1', 'Port ' + str(self.port),
            'HostKey ' + q(self.root / 'host'), 'PidFile ' + q(self.root / 'sshd.pid'),
            'AuthorizedKeysFile ' + q(self.root / 'authorized_keys'),
            'AllowUsers ' + self.account.pw_name, 'AuthenticationMethods publickey',
            'PasswordAuthentication no', 'KbdInteractiveAuthentication no', 'UsePAM yes',
            'PermitRootLogin no', 'StrictModes yes', 'AllowTcpForwarding local',
            'PermitOpen ' + self.address + ':80 127.0.0.1:' + str(self.fault_port),
            'AllowStreamLocalForwarding no', 'GatewayPorts no', 'X11Forwarding no',
            'PermitTunnel no', 'PermitTTY no', 'AllowAgentForwarding no',
            'PermitUserEnvironment no', 'MaxSessions 0', 'LoginGraceTime 10', 'LogLevel ERROR', '']))
        self.write(self.config, '\n'.join([
            'Host fixture-host', '  HostName 127.0.0.1', '  Port ' + str(self.port),
            '  User ' + self.account.pw_name, '  HostKeyAlias fixture-key',
            '  IdentityFile ' + q(self.root / 'client'), '  IdentitiesOnly yes',
            '  IdentityAgent none', '  UserKnownHostsFile ' + q(self.known_hosts),
            '  GlobalKnownHostsFile /dev/null', '  StrictHostKeyChecking yes',
            '  UpdateHostKeys no', '  VerifyHostKeyDNS no', '  BatchMode yes',
            '  PasswordAuthentication no', '  KbdInteractiveAuthentication no',
            '  PreferredAuthentications publickey', '  ProxyCommand none', '  ProxyJump none',
            '  ControlMaster no', '  ControlPath none', '  ConnectionAttempts 1',
            '  ConnectTimeout 5', '  ServerAliveInterval 2', '  ServerAliveCountMax 2',
            '  RequestTTY no', '  LogLevel ERROR', '']), client=True)
        self.run(['/usr/sbin/sshd', '-t', '-f', str(self.daemon_config)], 'ssh-config-check', timeout=10)
        self.listener = subprocess.Popen(['/usr/sbin/sshd', '-D', '-e', '-f', str(self.daemon_config)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            close_fds=True, start_new_session=True, env={'PATH': '/usr/bin:/bin', 'LANG': 'C'})
        wait_ssh_listener(self.listener, self.port)
        verify_owned_listener(self.listener.pid, self.port)


def fresh_private_access(cli, complete, app):
    fresh = cli('install-status')
    require(fresh == complete and fresh.get('result') == 'complete', 'fresh private access status differs; no retry')
    return fresh['handoff']['private_access'], app['NetworkSettings']['Networks']['wildstone-routing']['IPAddress']


def qualify_private_access(access, address, fixture, browser, spec, report):
    handoff_ssh_argv(access, address, fixture.config)
    fixture.start()
    fixture.check_occupied(access)
    unreachable = fixture.check_unreachable(access)
    fixture.forward(access)
    spec['native_url'] = access['local_url']
    observed = browser('native', spec)
    require(observed.get('first_run') == {'server_version': '2.38.0', 'is_init': False},
            'SSH native browser first-run observation differs')
    report['native'] = observed
    report['private_access'] = {
        'ssh_forward_status': 'verified-in-owned-fixture',
        'fixture_handoff_usable': True, 'future_operator_connection': 'unverified',
        'documented_local_url': 'exercised', 'loopback_listener': 'verified-owned',
        'occupied_port': 'refused', 'unreachable_target': unreachable,
        'endpoint_rediscovery_after_recreation': 'not-exercised; separate recreation approval required'}


def snapshot_owned_recreation(docker, git, mount_observation, rules, bindings, mounts,
                             image, compose_file, root, sentinel, ups):
    """Read only fixture authority, never the application's database or accounts."""
    identifiers = docker('ps', '-aq', '--filter', 'label=com.docker.compose.project=audiobookshelf').splitlines()
    require(len(identifiers) == 1, 'owned recreation container not unique')
    app = json.loads(docker('inspect', identifiers[0]))[0]
    identity = verify_runtime(app, image, rules, bindings, compose_file)
    require(app['Id'].startswith(identifiers[0]), 'owned recreation inspected identity differs')
    project = Path(compose_file).parent
    paths = {b['id']: Path(b['path']) for b in bindings}
    roots = {root, root / 'repo', root / 'install-state', project,
             *(Path(b['path']) for b in bindings), *(Path(b['path']).parent for b in bindings)}
    root_facts = {}
    for path in sorted(roots):
        info = path.lstat()
        require(stat.S_ISDIR(info.st_mode), 'owned recreation root is not a directory')
        root_facts[str(path)] = (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_gid)
    project_entries = list(project.rglob('*'))
    receipts = list((root / 'install-state').iterdir())
    require(len(project_entries) <= 100 and 1 <= len(receipts) <= 100, 'owned recreation file inventory bound')
    files = {paths['config'] / '.wildstone-audiobookshelf.env', sentinel, *receipts}
    for path in project_entries:
        require(not path.is_symlink(), 'owned recreation project link refused')
        if path.is_file(): files.add(path)
        else: require(path.is_dir(), 'owned recreation project type refused')
    file_facts = {}
    for path in sorted(files):
        info = path.lstat()
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= 1024 * 1024,
                'owned recreation durable file refused')
        file_facts[str(path)] = (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_gid,
                                info.st_size, info.st_mtime_ns, info.st_ctime_ns, path.read_bytes())
    archives = []
    for mount in mounts:
        observed = mount_observation(Path(mount['target']))
        verify_mount(mount, observed); archives.append(observed)
    networks = app['NetworkSettings']['Networks']
    require(set(networks) == {'wildstone-routing'}, 'owned recreation network differs')
    return {'identity': identity, 'address': networks['wildstone-routing']['IPAddress'], 'ups': ups(),
            'preserved': {'roots': root_facts, 'files': file_facts, 'project_inventory': sorted(map(str, project_entries)),
                'archives': archives, 'git': [git('rev-parse', 'HEAD'), git('ls-files', '--stage'),
                                             git('--no-optional-locks', 'status', '--porcelain')],
                # Docker assigns a new default hostname from the new container ID.
                'name': app['Name'],
                'config': {k: v for k, v in app['Config'].items() if k != 'Hostname'},
                'host_config': app['HostConfig'], 'image': app['Image'],
                # Moby container_unix.go GetMountPoints ranges over a map; inspect
                # order is not authority. verify_runtime above rejects wrong or
                # duplicate/missing binds first. Keep every mount field/value.
                'binds': sorted(app['Mounts'], key=lambda mount: mount['Destination']),
                'network': networks['wildstone-routing']['NetworkID']}}


def qualify_owned_recreation(opt_in, snapshot, run_recreation, compose_base, fixture, cli,
                             approval, browser, spec, report, new_fixture):
    require(opt_in is True, 'separate owned-fixture recreation opt-in required')

    def require_frozen(actual, expected, boundary, category):
        if actual == expected:
            return
        # Fixed categories only: never recurse into paths, labels, mount sources,
        # environment or unknown keys, and never emit either observed value.
        fields = [key for key in ('identity', 'address', 'ups') if actual.get(key) != expected.get(key)]
        fields += ['preserved.' + key for key in (
            'roots', 'files', 'project_inventory', 'archives', 'git', 'name',
            'config', 'host_config', 'image', 'binds', 'network')
            if actual.get('preserved', {}).get(key) != expected.get('preserved', {}).get(key)]
        report['owned_recreation_failure'] = {
            'boundary': boundary, 'category': category, 'changed_fields': fields or ['other']}
        raise QualificationError(category)

    before = snapshot()
    require(before['ups'] == [compose_base[1:] + ['up', '-d', '--wait', '--wait-timeout', '180']],
            'owned recreation initial Compose authority differs')
    # Pinned Compose v2.40.3 pkg/compose/convergence.go recreateContainer:
    # with no custom container_name, ContainerReplaceLabel is service + '-' +
    # replica number, not the container ID or project-prefixed Docker name.
    # pkg/api/labels.go spells this one generated label com.docker.compose.replace.
    # This fixture permits only fresh creation -> one replacement, not adoption
    # of a prior replacement or arbitrary changes to other Compose/user labels.
    replace_label = 'com.docker.compose.replace'
    labels = before['preserved']['config']['Labels']
    name = before['preserved']['name']
    require(name == '/audiobookshelf-audiobookshelf-1' and
            labels.get('com.docker.compose.container-number') == '1' and replace_label not in labels,
            'owned recreation initial container name or replacement label differs')
    expected_preserved = {**before['preserved'], 'config': {
        **before['preserved']['config'], 'Labels': {
            **labels, replace_label: name.removeprefix('/audiobookshelf-')}}}
    fixture.stop_client()  # Retire the old listener before any container action.
    require_frozen(snapshot(), before, 'pre-recreation', 'owned recreation frozen authority changed')
    argv = compose_base + ['up', '-d', '--force-recreate', '--no-deps', '--no-build', '--pull', 'never',
                           '--wait', '--wait-timeout', '180', 'audiobookshelf']
    run_recreation(argv)  # Existing direct Compose, bounded by its 180s health wait + 210s supervisor.
    after = snapshot()  # Snapshot validates canonical image, binds, health and unique ownership.
    require(after['identity'][0] != before['identity'][0], 'owned recreation container ID unchanged')
    require_frozen({'preserved': after['preserved'], 'ups': after['ups']},
                   {'preserved': expected_preserved, 'ups': before['ups'] + [argv[1:]]},
                   'post-recreation', 'owned recreation preservation differs')
    fresh = cli('install-status')  # A new shared CLI process, never the old access result.
    require(fresh.get('result') == 'complete' and fresh.get('schema_version') == 2 and
            fresh.get('installation_mode') == 'basic' and fresh.get('install_phase') == 'basic_ready' and
            fresh.get('handoff', {}).get('url_status') == 'unverified' and
            fresh.get('handoff', {}).get('manual_setup') == 'pending', 'recreated fresh CLI status differs')
    access = fresh['handoff']['private_access']
    handoff_ssh_argv(access, after['address'], fixture.config)
    # PermitOpen is intentionally endpoint-specific: do not broaden the old
    # daemon's policy or reuse its stale command. Reuse the same owned fixture
    # implementation with fresh keys/config pinned to the observed endpoint.
    fixture.close()
    fixture = new_fixture(after['address'])
    fixture.start()
    fixture.forward(access)
    spec['native_url'] = access['local_url']
    native = browser('native', spec)
    require(native.get('first_run') == {'server_version': '2.38.0', 'is_init': False} and
            native['first_run']['is_init'] is False, 'recreated SSH native first-run observation differs')
    duplicate = cli('install-execute', approval)
    require(duplicate == fresh, 'recreated duplicate changed runtime or durable evidence')
    require_frozen(snapshot(), after, 'post-duplicate', 'recreated duplicate changed runtime or durable evidence')
    # No ephemeral IDs, addresses, filesystem paths or native response bodies.
    report['owned_recreation'] = {'container_id_changed': True, 'image_binds_health': 'verified',
        'preserved_authority': 'Git/project/env/receipts/sentinel/root-identities/archive-mounts',
        'endpoint_address': 'reused' if before['address'] == after['address'] else 'changed',
        'fresh_shared_cli_status': 'complete', 'duplicate': 'complete; no additional Compose up',
        'compose_up_count': len(after['ups']), 'native_first_run': native['first_run'],
        'ssh_forward_status': 'verified-in-owned-fixture', 'future_operator_connection': 'unverified'}
    report['endpoint_rediscovery_after_recreation'] = 'verified-in-owned-fixture'
    report['private_access']['endpoint_rediscovery_after_recreation'] = 'verified-in-owned-fixture'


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


def native_request_allowed(method, url, native_url):
    parsed, expected = urlsplit(url), urlsplit(native_url)
    # Pinned 1430c9f client/nuxt.config.js defaults router AND axios base to
    # /audiobookshelf. Server.js serves the same static/status routes at root.
    path = parsed.path
    if path == '/audiobookshelf': path = '/'
    elif path.startswith('/audiobookshelf/'): path = path[len('/audiobookshelf'):]
    return (method == 'GET' and (parsed.scheme, parsed.netloc) == (expected.scheme, expected.netloc)
            and (path in ('/', '/login', '/init', '/status', '/favicon.ico', '/manifest.json',
                          '/icon.svg', '/ios_icon.png', '/icon192.png')
                 or path.startswith(('/_nuxt/', '/static/', '/icons/'))))


def browser_step(step, spec_path):
    """Unprivileged child; only the production HTTP/browser seam is used."""
    substage = 'guard'
    native_http = native_requests = None
    try:
        require(os.geteuid() != 0, 'browser must be unprivileged')
        require(os.environ.get('CATALOG_OWNED_BROWSER') == '1', 'internal browser opt-in required')
        substage = 'import'
        from playwright.sync_api import sync_playwright
        substage = 'specification'
        spec = json.loads(spec_path.read_bytes())
        state = spec_path.parent / 'browser-state.json'
        substage = 'launch'
        with sync_playwright() as playwright:
            # Match the existing opt-in browser tests: unprivileged OS account;
            # no Chromium user-namespace/sandbox prerequisite is added to Ubuntu CI.
            browser = playwright.chromium.launch(headless=True, chromium_sandbox=False)
            try:
                substage = 'version'
                browser_version = verify_browser_version(browser.version)
                substage = 'context'
                context = browser.new_context(storage_state=str(state) if state.exists() and step != 'native' else None,
                                              service_workers='block', viewport={'width': 1360, 'height': 980})
                substage = 'page'
                page = context.new_page()
                page.set_default_timeout(90000)
                errors = []
                page.on('pageerror', lambda error: errors.append(type(error).__name__))
                substage = 'navigation'
                if step == 'native':
                    require(spec['native_url'] == 'http://127.0.0.1:18765', 'documented native URL differs')
                    # A real SSH forward transports bytes, not a filtering HTTP relay.
                    # Keep the qualification browser itself strictly read-only.
                    # These counts retain no URL, error message, body or key;
                    # a blocked/failed request is evidence, not an assumed cause.
                    native_requests = dict(blocked=0, failed_document=0, failed_script=0, failed_other=0, http_error=0)
                    def count(key): native_requests[key] = min(255, native_requests[key] + 1)
                    def route_native(route):
                        if native_request_allowed(route.request.method, route.request.url, spec['native_url']):
                            route.continue_()
                        else:
                            count('blocked'); route.abort()
                    def request_failed(request):
                        kind = request.resource_type if request.resource_type in ('document', 'script') else 'other'
                        count('failed_' + kind)
                    context.route('**/*', route_native)
                    context.route_web_socket('**/*', lambda websocket: websocket.close())
                    page.on('requestfailed', request_failed)
                    page.on('response', lambda response: count('http_error') if response.status >= 400 else None)
                    # Pinned Server.js anonymous GET /status reads init/settings.
                    # Probe the actual SSH forward before waiting for frontend JS.
                    substage = 'native-http-status'
                    response = context.request.get(spec['native_url'] + '/status', timeout=15000, max_redirects=0)
                    native_http = {'status': response.status}
                    require(response.status == 200, 'native browser status HTTP differs')
                    native_http['first_run'] = verify_first_run(response.json())
                    substage = 'native-navigation'
                    page.goto(spec['native_url'], wait_until='domcontentloaded')
                    substage = 'native-form-wait'
                    page.locator('input[type=password]').first.wait_for(state='visible')
                    require('audiobookshelf' in page.title().lower(), 'native browser title differs')
                    # No form submission. Confirm the native state is still uninitialized.
                    substage = 'native-status-after-form'
                    response = context.request.get(spec['native_url'] + '/status', timeout=15000, max_redirects=0)
                    require(response.status == 200, 'native browser status HTTP differs')
                    observed = verify_first_run(response.json())
                    return {'browser_version': browser_version, 'first_run': observed,
                            'password_fields': page.locator('input[type=password]').count(),
                            'native_http': native_http, 'native_requests': dict(native_requests)}
                substage = 'navigation'
                page.goto(URL)
                page.locator('.app-row').first.wait_for(state='visible')
                require(page.locator('.app-row').count() == 6, 'catalog rows differ')
                substage = 'configuration'
                page.get_by_role('button', name='Configure Audiobookshelf', exact=True).click()
                if step == 'publish':
                    for binding in spec['bindings']:
                        page.locator('[name="binding-' + binding['id'] + '"]').fill(binding['path'])
                    page.get_by_label('Timezone', exact=True).fill('America/Chicago')
                else:
                    substage = 'api'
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
                substage = 'plan'
                with page.expect_response(URL + '/api/install/plan/' + stage) as response:
                    page.get_by_role('button', name=button, exact=True).click()
                returned = response.value.json()
                request = response.value.request.post_data_json
                page.wait_for_function('(stage) => {try{return JSON.parse(document.querySelector("#plan-json").textContent).stage === stage}catch{return false}}', arg=stage)
                verify_review(page.locator('#plan-json').inner_text(), returned, stage)
                substage = 'approval'
                require(page.locator('#approve-plan').is_disabled(), 'approval enabled before independent confirmation')
                page.get_by_label('I reviewed this exact plan and approve this stage only.').check()
                substage = 'api'
                with page.expect_response(URL + '/api/install/execute', timeout=360000) as execution:
                    page.get_by_role('button', name='Approve ' + ('publication' if stage == 'publish' else 'deployment') + ' only', exact=True).click()
                result = execution.value.json()
                expected = 'published' if stage == 'publish' else 'complete'
                if result.get('result') != expected:
                    return {'result': 'browser_failed', 'boundary': 'approved-execute', 'backend_result': result.get('result')}
                substage = 'readback'
                page.wait_for_function('(result) => {try{return JSON.parse(document.querySelector("#observed-json").textContent).result === result}catch{return false}}', arg=expected, timeout=90000)
                observed = json.loads(page.locator('#observed-json').inner_text())
                require(observed == result and not errors, 'browser independent status or script errors differ')
                substage = 'state'
                context.storage_state(path=str(state))
                return {'browser_version': browser_version, 'request': request, 'plan': returned, 'result': result,
                        'approval': execution.value.request.post_data_json['approval']}
            finally:
                # Preserve an earlier failure's substage/class if close also fails.
                primary_error = sys.exc_info()[0] is not None
                try:
                    browser.close()
                except BaseException:
                    if not primary_error:
                        substage = 'cleanup'
                        raise
    except BaseException as error:
        # Fixed operation label and bounded class only, never exception text.
        failure = {'result': 'browser_failed', 'boundary': substage,
                   'failure_type': type(error).__name__[:64]}
        if native_http is not None: failure['native_http'] = native_http
        if native_requests is not None: failure['native_requests'] = dict(native_requests)
        return failure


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
    ssh_preflight()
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
              'planned_https_url': 'unverified',
              'endpoint_rediscovery_after_recreation': 'not-exercised; separate approval required',
              'operator_handoff_usable': False,
              'historical_fresh_status_intermittence': 'unresolved; first failure retained; no retry'}
    root = browser_root = None
    server = ssh_fixture = ssh_auth_fixture = None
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
                'boundary': value.get('boundary', 'driver'), 'failure_type': value.get('failure_type', 'none'),
                'category': 'bounded browser operation failed'})
            if step == 'native':
                # Only the child's fixed-shape, redacted transport/counter fields.
                for key in ('native_http', 'native_requests'):
                    if key in value: report['browser_failures'][-1][key] = value[key]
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
        report['stage'] = 'ssh-account-prerequisite'
        auth_root = browser_root / 'account-preflight'
        auth_root.mkdir(mode=0o700); os.chown(auth_root, account.pw_uid, account.pw_gid)
        ssh_auth_fixture = SSHFixture(auth_root, account, run, transport, '127.0.0.1')
        ssh_auth_fixture.start()
        ssh_auth_fixture.check_authentication()
        report['ssh_account_preflight'] = 'owned-fixture-publickey-authentication-observed; native-PAM-account-checks'
        # Keep the independent daemon owned until final cleanup, but its probe
        # client is already stopped. No app endpoint or product-path credit here.
        report['stage'] = 'setup'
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
        access, address = fresh_private_access(cli, deployment['result'], app)
        ssh_fixture = SSHFixture(browser_root, account, run, transport, address)
        qualify_private_access(access, address, ssh_fixture, browser, spec, report)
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
        if args.verify_owned_recreation:
            report['stage'] = 'owned-recreation-rediscovery'
            report['endpoint_rediscovery_after_recreation'] = 'requested; not verified'
            report['private_access']['endpoint_rediscovery_after_recreation'] = 'requested; not verified'
            recreated = False
            def snapshot():
                require((root.stat().st_dev, root.stat().st_ino) == root_identity,
                        'owned recreation private root changed')
                value = snapshot_owned_recreation(docker, git, mount_observation, rules, bindings,
                                                  mounts, image, compose_file, root, sentinel, ups)
                require(recreated or value['identity'] == after, 'owned recreation initial container changed')
                return value
            def recreate(argv):
                nonlocal recreated
                # Reuse the transparent direct-Compose wrapper and canonical project;
                # no pull/build, storage deletion, receipt reset or installer replay.
                run(['/usr/bin/env', '-i', *[k + '=' + v for k, v in child_env.items()],
                     'DOCKER_HOST=unix:///var/run/docker.sock', 'DOCKER_CONFIG=' + str(root / 'docker-config'),
                     *argv], 'owned-recreation', timeout=210)
                recreated = True
            compose_base = [str(wrapper), '--env-file', str(owned['config'] / '.wildstone-audiobookshelf.env'),
                            '--project-directory', str(Path(compose_file).parent), '--project-name', 'audiobookshelf',
                            '-f', compose_file]
            def new_fixture(address):
                nonlocal ssh_fixture
                parent = browser_root / 'recreated'
                parent.mkdir(mode=0o700); os.chown(parent, account.pw_uid, account.pw_gid)
                ssh_fixture = SSHFixture(parent, account, run, transport, address)
                return ssh_fixture
            qualify_owned_recreation(args.verify_owned_recreation, snapshot, recreate, compose_base,
                                     ssh_fixture, cli, deployment['approval'], browser, spec, report, new_fixture)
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
        for action in ('server', 'ssh-fixture', 'ssh-auth-fixture', 'containers', 'network', 'mounts', 'readback'):
            try:
                if action == 'server': stop_server()
                elif action == 'ssh-fixture' and ssh_fixture is not None:
                    ssh_fixture.close()
                elif action == 'ssh-auth-fixture' and ssh_auth_fixture is not None:
                    ssh_auth_fixture.close()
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
    parser.add_argument('--verify-owned-recreation', action='store_true',
                        help='separate test-only opt-in: recreate only this hosted owned fixture, preserving storage/Git/receipts; requires --allow-hosted-runtime')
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
        except BaseException as error:
            print(canonical({'result': 'browser_failed', 'boundary': 'driver',
                             'failure_type': type(error).__name__[:64]}).decode()); return 1
    try:
        require_hosted_runner(args.allow_hosted_runtime, os.environ)
    except QualificationError as error:
        print(canonical({'result': 'refused', 'reason': str(error)}).decode()); return 2
    try:
        return execute(args)
    except BaseException as error:
        refusal = {'result': 'refused', 'stage': 'preflight', 'failure_type': type(error).__name__}
        if isinstance(error, QualificationError): refusal['reason'] = str(error)
        print(canonical(refusal).decode())
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
