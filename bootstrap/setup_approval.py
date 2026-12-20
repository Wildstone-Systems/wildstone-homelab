"""Bounded human deployment intent with exact adapter approvals, not a yes shim.

Only newly generated custody/CA evidence from this run's verified preceding stage
may extend the initial intent. It never authorizes commissioning or changed source.
"""
import copy
import json
from bootstrap import boot_install, foundation, foundation_images, network_discovery


class Approval:
    def __init__(self, source, settings, snapshot, *, details=False):
        self.source, self.settings = source, settings
        self.snapshot = copy.deepcopy(snapshot)
        self.preparation = copy.deepcopy(foundation.plan(settings))
        self.images = copy.deepcopy(foundation_images.plan(source))
        self.boot = copy.deepcopy(boot_install.plan(source, root=settings.root))
        self.arcane = self.homarr = None
        self.approved = False
        print('Install Caddy, LLDAP, Authelia, Arcane and Homarr on this private LAN: ' + settings.ingress)
        print('Private routing: ' + settings.routing_subnet + '; application directory ownership: ' +
              str(settings.uid) + ':' + str(settings.gid) + ' (release-owned, not your login identity).')
        print('Storage: /srv/wildstone configuration and application data; /var/lib/wildstone age custody; '
              '/run/wildstone private secret projection. Root authority creates/verifies these files, '
              'local Git and encrypted secrets, a private installation receipt and the transient pinned Authelia digest helper; '
              'existing conflicts are never repaired or adopted.')
        print('Downloads: ' + str(len(self.images['missing'])) + ' missing digest-pinned linux/amd64 images; registry network/cache growth (unknown size). '
              'Prepare technical credentials, then start LLDAP → Caddy → Authelia → Arcane → Homarr. '
              'Caddy alone publishes LAN TCP 80/443; LLDAP administration stays private. '
              'Arcane has host-root-equivalent Docker access and a separate local administrator.')
        print('Boot: install the verified release and enable the required secret gate before future Docker startup. '
              'A failed gate blocks Docker; SSH recovery stays independent. No reboot or Docker restart now. '
              'No personal accounts, dashboard claim, public exposure, upgrades, removal, reset or automatic retry. '
              'Client DNS/trust, account setup, off-host backups and cold-boot qualification remain separate.')
        if details:
            print(json.dumps({'preparation': self.preparation, 'images': self.images, 'boot': self.boot,
                              'network': snapshot}, indent=2, sort_keys=True))

    def confirm(self):
        self.approved = input('Install this foundation (yes/no)? ').strip().lower() == 'yes'
        return self.approved

    def check(self):
        if (not self.approved or foundation.plan(self.settings) != self.preparation or
                boot_install.plan(self.source, root=self.settings.root) != self.boot):
            raise foundation.FoundationError('Deployment plan changed; fresh human approval required')

    def acquire_images(self):
        self.check()
        network_discovery.revalidate(self.snapshot)
        if not self.images['missing']:
            return 'present'
        result = foundation_images.acquire(self.source, self.images, approval=self.images['approval'])
        if result.get('status') != 'verified':
            raise foundation_images.Error('image post-readback missing')
        return 'acquired'

    def before_prepare(self):
        self.check()
        network_discovery.revalidate(self.snapshot)

    def prepared(self):
        self.check()
        # Capture only after prepare + verification + installation receipt succeeded.
        self.arcane = copy.deepcopy(foundation.arcane_plan(self.settings))

    def before_start(self):
        self.check()
        network_discovery.revalidate(self.snapshot)
        self._custody()

    def _custody(self):
        if self.arcane is None or foundation.arcane_plan(self.settings) != self.arcane:
            raise foundation.FoundationError('Prepared generation changed; fresh human approval required')

    def identity_started(self):
        self.check()
        self._custody()
        self.snapshot = copy.deepcopy(network_discovery.after_start(self.snapshot, self.settings))
        # Public CA is generated/exported by the just-verified approved Caddy startup.
        self.homarr = copy.deepcopy(foundation.homarr_plan(self.settings))

    def service(self, name):
        self.check()
        self._custody()
        network_discovery.revalidate(self.snapshot)
        if name == 'arcane':
            return self.arcane
        if name != 'homarr' or self.homarr is None or foundation.homarr_plan(self.settings) != self.homarr:
            raise foundation.FoundationError('Prepared Homarr trust changed; fresh human approval required')
        return self.homarr
