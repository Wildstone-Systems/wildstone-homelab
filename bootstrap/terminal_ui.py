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

    def command(self, value):
        """Keep a reviewed nonsecret command copyable; let the terminal soft-wrap."""
        with self.lock:
            self.stream.write(_safe(value) + '\n')
            self.stream.flush()

    def section(self, title):
        self.text()
        title = _safe(title)
        self.text(title)

    def welcome(self, *, preview=False):
        self.text()
        # ANSI is generated only here, never accepted from displayed values.
        if self.color:
            with self.lock:
                self.stream.write('\x1b[1;36mWILDSTONE\x1b[0m\n')
                self.stream.flush()
        else:
            self.text('WILDSTONE')
        self.text('Your private homelab, one foundation at a time.')
        self.text('UI preview — no installation' if preview else 'Guided foundation setup')
        self.text()

    def summary(self, items):
        for item in items:
            self.text('- ' + _safe(item))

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
            self.text('Stopped: ' + name + '; completion not verified.')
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
                      'SIMULATED sample: boot gate installed/enabled offline, not cold-boot qualified'])
        self.text('End of UI preview — no installation; all example status above is SIMULATED.')

    def deployment_summary(self, ingress, subnet, uid, gid, missing, *, existing=False):
        self.section('Review your foundation')
        self.text('Verify and continue existing preparation without regenerating keys, projecting secrets or replacing its receipt.' if existing else 'Install Caddy, LLDAP, Authelia, Arcane and Homarr on your private LAN.')
        self.summary([
            'Detected LAN: ' + ingress + '; private routing: ' + subnet + '.',
            'Storage: /srv/wildstone configuration/application data; /var/lib/wildstone age custody; /run/wildstone private secret projection. Application directories: ' + str(uid) + ':' + str(gid) + ' (release-owned, not your login).',
            'Root authority creates/verifies local Git, encrypted technical credentials, private installation receipt and transient pinned Authelia digest helper. Existing conflicts are never repaired or adopted.',
            'Downloads: ' + str(missing) + ' missing digest-pinned linux/amd64 images; registry cache growth has unknown size. Start LLDAP -> Caddy -> Authelia -> Arcane -> Homarr.',
            'Caddy alone publishes LAN TCP 80/443; LLDAP administration stays private. Arcane has host-root-equivalent Docker socket access and a separate local administrator.',
            'Boot: copy the verified release and enable the required secret gate before future Docker startup. A failed gate blocks Docker; SSH recovery stays independent. No reboot or Docker restart now.',
            'No personal accounts, dashboard claim, public exposure, upgrades, removal, reset or automatic retry. Client DNS/trust, account setup, off-host backups and cold-boot qualification remain separate.'])
        self.text()

    def failure(self, stage, verified):
        self.section('Setup stopped — ' + stage)
        self.text('Verified this run: ' + ('; '.join(verified) if verified else 'none') + '.')
        self.text('Preserve existing state. No automatic rollback, reset or retry. Inspect the last stage and bootstrap/OPERATOR.md before a fresh approved plan.')

    def success(self, verified):
        self.section('BASIC-DEPLOYMENT-READY')
        self.text('Basic deployment complete; account setup PENDING.')
        self.summary(verified)
        self.handoff()

    def handoff(self):
        self.section('Open your private homelab')
        self.summary(['Homarr: https://wildstone.home.arpa — native setup pending',
                      'Household sign-in: https://auth.wildstone.home.arpa',
                      'Arcane: https://arcane.wildstone.home.arpa — independent local administrator'])
        self.section('Next, on your clients')
        self.summary(['Point all three LAN DNS names to the reviewed ingress.',
                      'Trust ONLY /srv/wildstone/config/platform/caddy/wildstone-local-root.crt; never export its private key.',
                      'Use the private LLDAP tunnel to create your personal account/group, then complete Homarr native OIDC onboarding. No dashboard/ACL setup was performed.',
                      'Arcane: sign in as wildstone-operator and change its native generated password. Existing accounts keep their credentials; no reset.'])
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
