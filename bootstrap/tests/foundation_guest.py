"""Disposable QEMU guest only. No host/household execution authority."""
import json
import os
from pathlib import Path
import sys


def _settings():
    import ipaddress
    import subprocess
    from bootstrap import foundation
    addresses = json.loads(subprocess.check_output(('ip', '-j', '-4', 'address'), timeout=10))
    candidates = [item['local'] for interface in addresses for item in interface.get('addr_info', [])
                  if any(ipaddress.ip_address(item['local']) in network
                         for network in foundation.routes.PRIVATE_IPV4_NETWORKS)]
    if len(candidates) != 1:
        raise RuntimeError('guest private ingress is ambiguous')
    return foundation.Settings(Path('/'), candidates[0], '172.28.0.0/24', 1000, 1000, 'commissioned-oidc')


def _owner():
    """Exercise the exact existing TTY CLI seam, never password argv/environment."""
    from bootstrap import foundation
    import fcntl
    import pty
    import secrets
    import select
    import subprocess
    import termios
    import time
    password = secrets.token_urlsafe(32)
    master, slave = pty.openpty()
    def terminal():
        os.setsid()
        fcntl.ioctl(0, termios.TIOCSCTTY, 0)
    process = subprocess.Popen((sys.executable, '-B', '-m', 'bootstrap.tests.foundation_guest',
        '--approved-isolated-guest', '--owner'), stdin=slave, stdout=slave, stderr=slave,
        preexec_fn=terminal, close_fds=True)
    os.close(slave)
    output = bytearray()
    sent = False
    deadline = time.monotonic() + 180
    try:
        while time.monotonic() < deadline:
            ready, _, _ = select.select([master], [], [], 1)
            if ready:
                try: chunk = os.read(master, 4096)
                except OSError: chunk = b''
                if not chunk: break
                output.extend(chunk)
                if len(output) > 65536: raise RuntimeError('owner output limit')
                if b'Owner password:' in output and not sent:
                    os.write(master, password.encode() + b'\n')
                    sent = True
            elif process.poll() is not None:
                break
        process.wait(timeout=5)
        if process.returncode or not sent or password.encode() in output or b'"status":"created"' not in output:
            raise RuntimeError('real first Owner CLI proof failed')
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        os.close(master)
    settings = _settings()
    owner = foundation._module('foundation_guest_owner', foundation.SOURCE / 'platform/identity/first_owner.py')
    client = owner.LLDAPHTTPClient(opener=foundation.Runtime().owner_opener(settings))
    client.login_admin('admin', owner.read_bind_secret(owner.DEFAULT_BIND_SECRET_PATH))
    if not client.authenticate('fixture-owner', password):
        raise RuntimeError('real first Owner password authentication failed')
    users, groups = client.list_users(), client.list_groups()
    state = owner.classify_inventory(owner.OwnerRequest('fixture-owner', 'owner@example.invalid', 'Fixture Owner'), users, groups)
    if state.status != 'already-present': raise RuntimeError('real Owner inventory failed')
    return {'private_tty_cli': True, 'password_authenticated': True, 'owner_inventory': state.status}


def qualify():
    import subprocess
    import shutil
    from bootstrap import foundation
    report = {'status': 'blocked', 'reboot_qualified': False}
    stage = 'prerequisites'
    try:
        package = subprocess.run((sys.executable, '-B', '-m', 'bootstrap.tests.host_packages_guest',
            '--approved-isolated-guest'), capture_output=True, timeout=1200, check=False)
        Path('/home/wildstone/prerequisite-guest-report.json').write_bytes(package.stdout)
        Path('/home/wildstone/prerequisite-guest.stderr').write_bytes(package.stderr)
        prerequisites = json.loads(package.stdout)
        report['prerequisites'] = prerequisites['status']
        if package.returncode or prerequisites['status'] != 'ready':
            raise RuntimeError('prerequisite qualification did not pass')
        stage = 'reviewed tools'
        for name in ('sops', 'age', 'age-keygen'):
            target = Path('/usr/local/bin') / name
            if target.exists(): raise RuntimeError('unexpected tool destination')
            shutil.copyfile(Path('/home/wildstone/tools') / name, target)
            target.chmod(0o755)
        foundation.Runtime().check_dependencies()
        settings = _settings()
        approval = foundation.plan(settings)['approval']
        stage = 'prepare'
        report['preparation'] = foundation.prepare(settings, approval=approval)
        stage = 'interrupted real LLDAP startup'
        class Interrupted(foundation.Runtime):
            def start_service(self, settings, project, service):
                if service == 'caddy': raise foundation.FoundationError('qualification interruption')
                return super().start_service(settings, project, service)
        try:
            foundation.start(settings, approval=approval, runtime=Interrupted())
        except foundation.FoundationError as error:
            if 'incomplete at caddy' not in str(error): raise
        else:
            raise RuntimeError('interruption not observed')
        report['interruption_preserved'] = foundation.prepare(settings, approval=approval)['status'] == 'verified-existing'
        stage = 'real routing and Authelia startup'
        report['startup'] = foundation.start(settings, approval=approval)
        stage = 'private first Owner'
        report['owner'] = _owner()
        stage = 'rerun/conflict'
        report['rerun'] = foundation.prepare(settings, approval=approval)['status']
        path = foundation._layout(settings).repo / 'projects/caddy/.env'
        original = path.read_bytes()
        try:
            path.write_bytes(original + b'# fixture operator edit\n')
            try:
                foundation.prepare(settings, approval=approval)
            except foundation.FoundationError:
                report['conflict_preserved'] = path.read_bytes() == original + b'# fixture operator edit\n'
            else:
                raise RuntimeError('configuration conflict not refused')
        finally:
            path.write_bytes(original)
        foundation.verify(settings)
        report['status'] = 'identity-routing-qualified'
    except Exception as error:
        report.update(stage=stage, error=str(error))
    return report


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if (argv not in (['--approved-isolated-guest'], ['--approved-isolated-guest', '--owner']) or os.geteuid() != 0
            or Path('/sys/class/dmi/id/sys_vendor').read_text().strip() != 'QEMU'):
        raise RuntimeError('explicit isolated guest approval required')
    if '--owner' in argv:
        from bootstrap import foundation
        settings = _settings()
        return foundation.first_owner(settings, approval=foundation.plan(settings)['approval'],
            username='fixture-owner', email='owner@example.invalid', display_name='Fixture Owner')
    print(json.dumps(qualify(), sort_keys=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
