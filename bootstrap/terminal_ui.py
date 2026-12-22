"""Small standard-library presenter; operations stay on the caller's thread.

Only public, approved display values belong here. Never intercept tool output or
credentials. A stage must end before any human/private controlling-TTY prompt.
"""
from contextlib import contextmanager
import os
import shutil
import sys
import textwrap
import threading
import time


IDENTITY_STAGE = 'Waiting for identity services and HTTPS verification'
ARCANE_STAGE = 'Starting Arcane and verifying its private HTTPS handoff'
HOMARR_STAGE = 'Starting Homarr and verifying availability (not onboarding)'
PREPARE_STAGE = 'Preparing configuration, custody and verified secret projection'
BOOT_STAGE = 'Installing and verifying the offline boot gate (no restart)'


def _safe(value):
    # Strip ESC, C0/C1, carriage returns and bidi/format controls, including OSC.
    return ''.join(character if character.isprintable() else ' ' for character in str(value))


class Terminal:
    def __init__(self, stream=None, *, width=None, env=None, interval=10, clock=time.monotonic):
        self.stream = sys.stdout if stream is None else stream
        env = os.environ if env is None else env
        self.width = max(12, min(96, width if width is not None else shutil.get_terminal_size((80, 24)).columns))
        self.color = (self.stream.isatty() and env.get('TERM', 'dumb') != 'dumb'
                      and 'NO_COLOR' not in env)
        self.interval, self.clock = interval, clock
        self.lock = threading.Lock()
        self.failed_stage = None

    def text(self, value=''):
        with self.lock:
            for paragraph in str(value).split('\n'):
                lines = textwrap.wrap(_safe(paragraph), self.width, replace_whitespace=True) or ['']
                self.stream.write('\n'.join(lines) + '\n')
            self.stream.flush()

    @contextmanager
    def reporting(self):
        """Best-effort output only; never wrap approvals or executing operations."""
        try:
            yield
        except (OSError, ValueError):
            # A closed/broken display must not replace a private operation error
            # or override the already-determined result/cancellation status.
            pass

    def report(self, value=''):
        with self.reporting():
            self.text(value)

    def command(self, value):
        """Keep a reviewed nonsecret command copyable; let the terminal soft-wrap."""
        with self.lock:
            self.stream.write(_safe(value) + '\n')
            self.stream.flush()

    def section(self, title):
        lines = textwrap.wrap(_safe(title), self.width) or ['']
        with self.lock:
            self.stream.write('\n')
            for line in lines:
                self.stream.write(('\x1b[1;36m' + line + '\x1b[0m' if self.color else line) + '\n')
            self.stream.write('-' * self.width + '\n')
            self.stream.flush()

    def welcome(self, *, preview=False):
        self.text()
        box_width = min(self.width, 36)
        rule = '+' + '-' * (box_width - 2) + '+'
        self.text(rule)
        # Style only a release-owned word; displayed values cannot inject ANSI.
        with self.lock:
            for title in ('WILDSTONE', 'FOUNDATION'):
                line = '|' + title.center(box_width - 2) + '|'
                if self.color:
                    line = line.replace(title, '\x1b[1;36m' + title + '\x1b[0m')
                self.stream.write(line + '\n')
            self.stream.flush()
        self.text(rule)
        self.text('Your private homelab, one foundation at a time.')
        self.text('UI preview — no installation' if preview else 'Guided foundation setup')
        self.text()

    def summary(self, items):
        previous_wrapped = False
        with self.lock:
            for index, item in enumerate(items):
                lines = textwrap.wrap('- ' + _safe(item), self.width,
                                      subsequent_indent='  ', break_on_hyphens=False)
                wrapped = len(lines) > 1
                if index and (wrapped or previous_wrapped):
                    self.stream.write('\n')
                self.stream.write('\n'.join(lines) + '\n')
                previous_wrapped = wrapped
            self.stream.flush()

    @contextmanager
    def stage(self, name):
        stage = _Stage(self, name)
        self.section('Working: ' + name)
        stage.thread.start()
        try:
            yield stage
        except BaseException:
            self.failed_stage = name
            stage.stop()
            self.report('Stopped: ' + name + '; completion not verified.')
            raise
        else:
            stage.stop()
            self.text('Done: ' + name)

    def preview(self):
        """Renderer demonstration only: no host adapters, input, probes or writes."""
        self.welcome(preview=True)
        self.text('SIMULATED sample, not host status. No host inspection, downloads, files, credentials or approval. This command records no approval and cannot install anything.')
        self.deployment_summary('192.168.50.10 (example)', '10.71.0.0/24 (example)',
                                10001, 10001, 5)
        self.text('SIMULATED consent prompt: Install this foundation (yes/no)? [not read]')
        self.section('SIMULATED activity — elapsed time, never guessed percentages')
        # One short, explicitly simulated wait exercises the same real lifecycle.
        previous = self.interval
        self.interval = 1
        try:
            with self.stage('SIMULATED: ' + IDENTITY_STAGE):
                threading.Event().wait(1.05)
        finally:
            self.interval = previous
        self.section('SIMULATED completion sample — no services were installed or verified')
        self.success(['SIMULATED sample: five services/private HTTPS verified',
                      'SIMULATED sample: boot gate installed/enabled offline, not cold-boot qualified'],
                     ingress='192.168.50.10')
        self.text('End of UI preview — no installation; all example status above is SIMULATED.')

    def deployment_summary(self, ingress, subnet, uid, gid, missing, *, existing=False,
                           origins=None, dns_records=None):
        origins = origins or {'homarr': 'https://wildstone.home.arpa',
                              'arcane': 'https://arcane.wildstone.home.arpa'}
        if isinstance(dns_records, str):
            dns_records = dns_records.splitlines()
        dns_records = dns_records or [
            'host-record=arcane.wildstone.home.arpa,' + ingress.split()[0],
            'host-record=auth.wildstone.home.arpa,' + ingress.split()[0],
            'host-record=wildstone.home.arpa,' + ingress.split()[0],
        ]
        self.section('Review your foundation')
        self.text('Verify and continue existing preparation without regenerating keys, projecting secrets or replacing its receipt.' if existing else 'Install your private-LAN foundation. Review the changes below, then choose yes or no.')

        self.section('Your server')
        self.text('LAN: ' + ingress)
        self.text('Routing: ' + subnet)
        self.text('Storage: /srv/wildstone')
        self.text('Services: Caddy, LLDAP, Authelia, Arcane, Homarr')

        self.section('Approved changes')
        self.summary([
            'Data and custody: /srv/wildstone configuration/application data; /var/lib/wildstone age custody; /run/wildstone private secret projection.',
            'Application directories: ' + str(uid) + ':' + str(gid) + ' (release-owned, not your login). Root authority creates/verifies local Git, encrypted technical credentials, a private installation receipt and the transient pinned Authelia digest helper.',
            'Downloads: ' + str(missing) + ' missing digest-pinned linux/amd64 images; registry cache growth has unknown size. Startup order: LLDAP -> Caddy -> Authelia -> Arcane -> Homarr.',
            'Private access: Caddy alone publishes LAN TCP 80/443 at the confirmed RFC1918 ingress. HTTP is a credential-free launchpad. Homarr ' + origins['homarr'] + ' and Arcane ' + origins['arcane'] + ' use canonical Host/SNI on 443. Client DNS and verified CA trust are prerequisites for application access; OIDC is not. LLDAP administration stays private. Arcane has host-root-equivalent Docker socket access and a separate local administrator.',
            'Boot: copy the verified release and enable the required secret gate before future Docker startup. A failed gate blocks Docker; SSH recovery stays independent. No reboot or Docker restart now.'])

        self.section('Safety and remaining setup')
        self.summary([
            'Existing conflicts are never repaired or adopted. No personal accounts, dashboard claim, public exposure, upgrades, removal, reset or automatic retry.',
            'Required DNS records (generated from the route manifest): ' + '; '.join(dns_records),
            'Still separate: client DNS, verified client CA trust, manual native account setup, optional remote access, off-host backups and cold-boot qualification.'])
        self.text()

    def failure(self, stage, verified):
        with self.reporting():
            self.section('Setup stopped — ' + stage)
            self.text('Verified this run: ' + ('; '.join(verified) if verified else 'none') + '.')
            self.text('Preserve existing state. No automatic rollback, reset or retry. Inspect the last stage and bootstrap/OPERATOR.md before a fresh approved plan.')

    def success(self, verified, *, ingress=None, origins=None, dns_records=None):
        with self.reporting():
            self.section('BASIC-DEPLOYMENT-READY')
            self.text('Basic deployment complete; account setup PENDING.')
            self.summary(verified)
            self.handoff(ingress, origins=origins, dns_records=dns_records)

    def handoff(self, ingress, *, origins=None, dns_records=None):
        origins = origins or {'homarr': 'https://wildstone.home.arpa',
                              'arcane': 'https://arcane.wildstone.home.arpa'}
        if isinstance(dns_records, str):
            dns_records = dns_records.splitlines()
        dns_records = dns_records or ([
            'host-record=arcane.wildstone.home.arpa,' + ingress,
            'host-record=auth.wildstone.home.arpa,' + ingress,
            'host-record=wildstone.home.arpa,' + ingress,
        ] if ingress is not None else [])
        self.section('Open your private homelab')
        if ingress is not None:
            self.command('http://' + ingress + '/')
            self.text('Homarr — native setup / local login')
            self.command(origins['homarr'] + '/')
            self.text('Arcane — independent server administrator')
            self.command(origins['arcane'] + '/')
        self.text('Read-only LAN landing page. No DNS records or client CA trust are needed for this page; application access is separate.')
        self.section('Next, on your clients')
        self.summary(['Deployment health: verified. Client DNS: pending. Client CA trust: pending. Personal setup: pending. Remote access: not configured.',
                      'DNS and client trust are separate pending work. Required records: ' + '; '.join(dns_records),
                      'Account and application setup remain separate. No dashboard/ACL setup was performed; the landing page is not an administration console.',
                      'Before signing in, configure name resolution and import only the independently verified CA offered on the launchpad. Compare its certificate SHA-256 fingerprint with the installer terminal; HTTP cannot authenticate the download. Do not bypass certificate warnings. Remote access is a separate approved operation. See bootstrap/OPERATOR.md.'])
        self.section('Keep recovery independent')
        self.text('Cold boot remains unqualified. Recovery: incomplete until independent age escrow, off-host backup and a tested restore. SSH/direct Compose remain recovery paths. Read bootstrap/OPERATOR.md and bootstrap/BOOT.md; stop Arcane and verify it stopped before custody/reset/restore.')


class _Stage:
    def __init__(self, ui, name):
        self.ui, self.name = ui, name
        self.started = ui.clock()
        self.finished = threading.Event()
        self.thread = threading.Thread(target=self._heartbeat, name='wildstone-heartbeat', daemon=True)

    def _heartbeat(self):
        while not self.finished.wait(self.ui.interval):
            elapsed = max(0, int(self.ui.clock() - self.started))
            try:
                self.ui.text(self.name + ' — ' + str(elapsed) + 's elapsed; still working.')
            except (OSError, ValueError):
                # A lost output stream must not replay or cancel the operation.
                return

    def stop(self):
        self.finished.set()
        self.thread.join()
