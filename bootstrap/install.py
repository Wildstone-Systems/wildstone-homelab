"""Read-only scope preview and bounded five-service terminal setup."""

import argparse
import json
import os
from pathlib import Path
import stat
import sys
import tempfile


_ROOT_OWNER = (0, 0)


def _identity_creation_allowed(policy):
    from bootstrap import foundation
    local = Path(policy.local_path.path)
    foundation._safe_components(local)
    if not local.exists():
        return True
    _installation_identity(policy)
    return False


def _installation_identity(policy, *, root=Path('/'), create=False):
    """Installer receipt only: never infer authority to repair existing installation data."""
    from bootstrap import foundation, preflight
    local = root / policy.local_path.path.lstrip('/')
    target = root / policy.installation_identity_path.lstrip('/')
    foundation._safe_components(target)
    metadata = local.lstat()
    if (not stat.S_ISDIR(metadata.st_mode) or
            (metadata.st_uid, metadata.st_gid) != _ROOT_OWNER):
        raise foundation.FoundationError('installation root ownership conflict')
    if not target.exists() and create:
        fd, temporary = tempfile.mkstemp(prefix='.installation-', dir=target.parent)
        try:
            with os.fdopen(fd, 'wb') as stream:
                os.fchmod(stream.fileno(), 0o600)
                if (os.fstat(stream.fileno()).st_uid, os.fstat(stream.fileno()).st_gid) != _ROOT_OWNER:
                    os.fchown(stream.fileno(), *_ROOT_OWNER)
                stream.write((json.dumps({'identity': policy.expected_installation_identity},
                                         separators=(',', ':')) + '\n').encode())
                stream.flush()
                os.fsync(stream.fileno())
            # A complete receipt becomes visible atomically, never replacing even a racing file.
            os.link(temporary, target, follow_symlinks=False)
        finally:
            os.unlink(temporary)
        directory = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    try:
        fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as stream:
            metadata = os.fstat(stream.fileno())
            if (not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1 or
                    stat.S_IMODE(metadata.st_mode) != 0o600 or
                    (metadata.st_uid, metadata.st_gid) != _ROOT_OWNER or metadata.st_size > 1048576):
                raise ValueError
            raw = stream.read(1048577)
            value = preflight._strict_json_loads(raw.decode('utf-8'))
            if len(raw) > 1048576 or value != {'identity': policy.expected_installation_identity}:
                raise ValueError
            return raw
    except (OSError, ValueError, UnicodeError):
        raise foundation.FoundationError('installation receipt missing or conflicting; preserve state') from None


def _onboard_homarr(settings, owner, installed_routes):
    """Approved-only private receipt and one transient Owner HTTPS session."""
    from bootstrap import foundation
    receipt = settings.root / 'var/lib/wildstone/homarr-onboarding/receipt.json'
    foundation._safe_components(receipt.parent)
    try:
        os.mkdir(receipt.parent, 0o700)
    except FileExistsError:
        pass
    else:
        # Creation mode is filtered by umask; enforce only our new directory.
        os.chmod(receipt.parent, 0o700)
    metadata = receipt.parent.lstat()
    if (not stat.S_ISDIR(metadata.st_mode) or stat.S_IMODE(metadata.st_mode) != 0o700
            or metadata.st_uid != os.geteuid()):
        raise foundation.FoundationError('Private onboarding directory required')
    parent_fd = os.open(receipt.parent.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(parent_fd)
    finally:
        os.close(parent_fd)
    onboarding = foundation._module('wildstone_install_homarr_onboarding',
                                   foundation.SOURCE / 'platform/homarr/onboarding.py')
    session = foundation._module('wildstone_install_homarr_session',
                                foundation.SOURCE / 'platform/homarr/session.py')
    ca_file = settings.root / 'srv/wildstone/config/platform/caddy/wildstone-local-root.crt'
    with session.Session(ca_file, settings.ingress, owner) as private:
        return onboarding.Onboarding(private.fetch, receipt, owner).apply(
            approved=True, installed_routes=installed_routes, authenticate=private.authenticate)


def _install_boot(source, root, *, approved=None):
    """Exact disclosed deployment or separate technical boot approval; never restart Docker."""
    from bootstrap import boot_install, terminal_ui
    ui = terminal_ui.Terminal()
    try:
        proposed = boot_install.plan(source, root=root)
    except (boot_install.BootInstallError, OSError):
        print('Boot gate NOT installed/verified: complete release manifest/checksums required. '
              'A development checkout is not an extracted verified bundle. Obtain the complete '
              'checksum-verified bundle with boot_install.py; inspect bootstrap/BOOT.md. '
              'No boot installation changes made; do not claim reboot readiness.')
        return False
    if approved is not None and approved != proposed:
        raise boot_install.BootInstallError('Boot plan changed; fresh human approval required.')
    if approved is None:
        print('Separate optional next-boot installation plan:')
        print(json.dumps(proposed, indent=2, sort_keys=True))
        print('Copy ONLY manifest-verified public release files into the fixed root-owned '
              'version/hash directory, render the fixed root oneshot, verify the unit graph '
              'offline, then enable ONLY wildstone-foundation-secrets.service as a required '
              'Docker dependency. Existing conflicts are preserved, never overwritten. '
              'No download, secret reprojection, manager reload, Docker restart or reboot now. '
              'A future missing/failed custody projection will prevent Docker startup; SSH '
              'remains the independent recovery path. This is not cold-boot qualification.')
    if approved is None and input('Type install-boot to approve ONLY this boot gate installation: ') != 'install-boot':
        print('Boot installation declined; boot gate NOT installed/verified this run.')
        return False
    with ui.stage(terminal_ui.BOOT_STAGE):
        result = boot_install.install(source, approval=proposed['approval'], root=root)
        if result.get('status') != 'boot-gate-installed-enabled-not-cold-boot-qualified':
            raise boot_install.BootInstallError('Boot installation readback missing.')
    ui.text('Boot gate files and required Docker dependency verified offline.')
    ui.text('Offline verification only; cold boot remains unqualified.')
    return True


def _acquire_prerequisites(policy, *, details=False) -> str | None:
    """Online scratch-only inspection; human consent binds the exact internal plan."""
    from dataclasses import asdict
    from bootstrap import prerequisites as acquisition
    from bootstrap.terminal_ui import Terminal
    ui = Terminal()
    import builtins
    print = builtins.print if details else ui.text
    ui.section('Prerequisites — check first, then approve changes')
    ui.text('Inspect Ubuntu 24.04 amd64 and current tools. Missing packages require signed metadata downloads and simulation in private scratch; no install or service change yet.')
    with ui.stage('Inspecting prerequisites and signed package plans'):
        proposed = acquisition.prepare(policy)
    print('Prerequisite plan: ' + str(len(proposed.packages)) + ' new packages; ' +
          str(len(proposed.missing_tools)) + ' pinned tools. Existing supported software is preserved.')
    if details:
        for name, version in proposed.packages:
            print('  Install ' + name + ' ' + version)
    else:
        ui.text('Exact package versions, sources and tool hashes are available with --details.')
    if details:
        print('Exact prerequisite operation (private inventory):')
        print(json.dumps(asdict(proposed), indent=2, sort_keys=True))
    print('Existing supported tools/runtime are preserved, not repinned. '
          'No removals or upgrades: no-upgrade policy cannot be overridden by approval.')
    if proposed.runtime == 'absent':
        from bootstrap import host_packages
        print('New Docker source/key destinations: ' + host_packages.SOURCE_PATH + ', ' + host_packages.KEY_PATH)
        if details:
            print(host_packages.SOURCE)
            print('Bundled Docker signing key SHA-256: ' + acquisition._DOCKER['key_sha256'])
    for name in proposed.missing_tools:
        if details:
            print(json.dumps({'tool': name, 'destination': '/usr/local/bin/' + name,
                              'mode': '0755', **acquisition.TOOLS[name]}, sort_keys=True))
        else:
            ui.text('Install hash-verified tool: /usr/local/bin/' + name + ' (0755).')
    if proposed.blocked_changes:
        print('Refused: simulated upgrades/removals require a separately reviewed policy revision.')
        raise acquisition.Error('OS package changes/removals require policy revision')
    if not proposed.packages and not proposed.requests and not proposed.missing_tools:
        print('Prerequisites already installed: read-only no-op; no acquisition approval or writes.')
        return 'existing'
    print('Approval permits only this exact new package closure, owned Docker source/key '
          'if missing, and hash-verified missing tools. Package maintainer scripts may '
          'start Docker. No curl-to-shell, full upgrade, removal or replacement. '
          'Failure/uncertainty requires inspection and a fresh approved plan; no automatic retry.')
    try:
        consent = input('Install these prerequisites with root authority (yes/no)? ').strip().lower() == 'yes'
    except (EOFError, KeyboardInterrupt):
        consent = False
    if not consent:
        print('Prerequisite acquisition declined; no installed changes made.')
        return None
    with ui.stage('Installing approved prerequisites and verifying readback'):
        result = acquisition.execute(proposed, policy, approval=proposed.operation_id)
        if result.status != 'ready':
            ui.text('Prerequisite acquisition incomplete/uncertain; preserve state and inspect before retrying.')
            raise acquisition.Error('prerequisite post-readback missing')
    print('Prerequisites verified by actual post-acquisition readback; foundation not installed yet.')
    return 'acquired'


def _acquire_images():
    from bootstrap import foundation_images
    source = Path(__file__).resolve().parents[1]
    proposed = foundation_images.plan(source)
    print('Exact foundation image acquisition plan (canonical Compose sources and local availability):')
    print(json.dumps(proposed, indent=2, sort_keys=True))
    if not proposed['missing']:
        print('All five pinned linux/amd64 images verified locally; no image downloads needed.')
        return 'present'
    if input('Type the exact image operation ID ' + proposed['approval'] + ' to approve: ') != proposed['approval']:
        print('Foundation image acquisition declined; no image pulls attempted.')
        return None
    result = foundation_images.acquire(source, proposed, approval=proposed['approval'])
    if result.get('status') != 'verified':
        raise foundation_images.Error('image post-readback missing')
    print('Acquired and verified pinned foundation images: ' + '; '.join(result['acquired']))
    return 'acquired'


def _service_ownership(settings):
    """Unallocated numeric application IDs must not grant a host login/group access."""
    import pwd
    import grp
    from bootstrap import foundation
    for lookup, value in ((pwd.getpwuid, settings.uid), (grp.getgrgid, settings.gid)):
        try:
            lookup(value)
        except KeyError:
            continue
        print('Service identity collision: reviewed application UID/GID already belongs to an OS account/group. '
              'Existing accounts and data are preserved; release policy review required, not an arbitrary numeric choice.')
        raise foundation.FoundationError('service identity collision')


def _verify_installed_routes(settings, manifest, service_results):
    """Close installed routes and service readback against one source snapshot."""
    from bootstrap import foundation
    snapshot = foundation._route_manifest()
    expected = foundation.route_inventory(snapshot)
    if ({route.host for route in manifest.routes} !=
            {route.host for route in expected.values()}):
        raise foundation.FoundationError('Installed route readback missing')
    origins = foundation.service_origins(settings, manifest=snapshot)
    if any(service_results[name].get('route') != origins[name]
           for name in ('homarr', 'arcane')):
        raise foundation.FoundationError('Installed route readback missing')


def _setup(policy_path=None, *, _commission=False, details=False):
    # Imports are deliberately lazy: --plan remains free of inspection/tool calls.
    from bootstrap import foundation, foundation_images, preflight, terminal_ui
    from contextlib import nullcontext
    ui = terminal_ui.Terminal()
    import builtins
    display = builtins.print if _commission or details else ui.text
    print = display
    def report_output(value):
        with ui.reporting():
            display(value)
    stage = (lambda name: nullcontext()) if _commission else ui.stage

    verified = []
    arcane_verified = False
    homarr_available = False
    dashboard_verified = False
    boot_verified = False
    basic_ready = False
    attempted = 'none'
    prerequisites_acquired = False
    images_acquired = False
    deployment = None
    try:
        ui.welcome()
        if not sys.stdin.isatty() or not sys.stdout.isatty():
            print('Setup refused: use an interactive local terminal; passwords use private /dev/tty.')
            return 2
        if os.geteuid() != 0:
            print('Setup refused: local root authority is required; no changes made.')
            return 2
        from bootstrap import prerequisites
        policy = (prerequisites.default_policy() if policy_path is None else
                  preflight.PreflightPolicy.from_mapping(preflight._strict_json_loads(
                      preflight._load_policy_text(policy_path))))
        # Foundation creates a root-owned canonical root, not the Caddy service UID.
        # Refuse incompatible operator policies rather than weakening storage checks.
        if (policy.local_path.path != '/srv/wildstone' or
                (policy.local_path.expected_uid, policy.local_path.expected_gid) != (0, 0)):
            print('Setup refused: foundation requires /srv/wildstone owned root:root. '
                  'Caddy/Arcane directory ownership does not change the installation root policy.')
            raise foundation.FoundationError('foundation requires canonical root-owned storage policy')
        print('Guided foundation setup; full release/cold-boot qualification remains outstanding. '
              'Release profile: Ubuntu 24.04 amd64. Default 10 GiB free-space guard is '
              'provisional headroom, NOT a qualified hardware minimum. CPU/RAM sizing is unqualified.')
        attempted = 'prerequisite acquisition'
        acquisition = (_acquire_prerequisites(policy, details=True) if details else
                       _acquire_prerequisites(policy))
        if not acquisition:
            attempted = 'none'
            return 0
        prerequisites_acquired = acquisition == 'acquired'
        if prerequisites_acquired:
            verified.append('prerequisite acquisition/post-readback')
        attempted = 'none'
        with stage('Checking strict post-acquisition preflight'):
            report = preflight.run_preflight(policy)
        if report.result not in ('pass', 'warn'):
            print('Setup refused: strict post-acquisition preflight did not pass. '
                  'Preserve state; inspect the read-only preflight report and resolve refusals. '
                  'No foundation preparation or startup attempted.')
            return 1
        with stage('Verifying installed tools and installation identity'):
            foundation.Runtime().check_dependencies()
            create_identity = _identity_creation_allowed(policy)
        if _commission:  # Parked technical commissioning seam, not the public setup.
            ingress = input('Private RFC1918 ingress IPv4 address: ')
            subnet = input('Nonoverlapping RFC1918 routing subnet (CIDR): ')
            uid = int(input('Reviewed Caddy/Arcane numeric UID: '))
            gid = int(input('Reviewed Caddy/Arcane numeric GID: '))
            settings = foundation.Settings(Path('/'), ingress, subnet, uid, gid, 'commissioned-oidc')
        else:
            from bootstrap import network_discovery, setup_approval
            with stage('Inspecting private LAN and routing allocations'):
                snapshot = network_discovery.inspect()
            settings = network_discovery.select(snapshot)
            _service_ownership(settings)
            with stage('Verifying the deployment and existing-state plan'):
                deployment = setup_approval.Approval(Path(__file__).resolve().parents[1],
                                                    settings, snapshot, details=details,
                                                    existing=not create_identity,
                                                    receipt=lambda: _installation_identity(policy))
            if not deployment.confirm():
                print('Foundation installation declined; earlier approved prerequisites are preserved.')
                return 3 if prerequisites_acquired else 0
        attempted = 'foundation image acquisition'
        if deployment:
            with stage('Acquiring and verifying approved pinned images'):
                image_result = deployment.acquire_images()
        else:
            image_result = _acquire_images()
        if not image_result:
            return 3 if prerequisites_acquired else 0
        images_acquired = image_result == 'acquired'
        if images_acquired:
            verified.append('foundation image acquisition/digest/platform readback')
        attempted = 'none'
        plan = deployment.preparation if deployment else foundation.plan(settings)
        if deployment:
            with stage('Revalidating approved network and preparation'):
                deployment.before_prepare()
                _service_ownership(settings)
        if not deployment:
            print('Exact foundation preparation plan (paths, images, custody, ownership and gates):')
            print(json.dumps(plan, indent=2, sort_keys=True))
            print('Validated private ingress: ' + settings.ingress)
            fixed_routes = ', '.join('https://' + host
                for host in plan['hostname_inventory'].values())
            print('Fixed routes: ' + fixed_routes + '. Caddy binds ingress TCP 80/443; '
                  'LLDAP administration stays private; a verified SSH tunnel is provided after deployment.\n'
                  'Preparation creates/verifies configuration, Git/SOPS/age custody, durable state '
                  'and one complete secret projection. It may run/remove the already-local pinned Authelia '
                  'private-PTY digest helper. It does NOT start the foundation services.\n'
                  'Existing exact state is verified, never silently overwritten or regenerated.')
            print('Installer receipt after successful preparation verification only: ' +
                  policy.installation_identity_path + ' identity=' + policy.expected_installation_identity +
                  '; root-owned 0600 atomic exclusive publication on a fresh root. '
                  'Existing receipts must match and remain byte-identical; foreign/missing existing '
                  'installation receipts are never repaired. This is installer metadata, not user data.')
        if not deployment and input('Type prepare to approve ONLY this preparation: ') != 'prepare':
            print('Foundation preparation declined; earlier approved prerequisite/image effects are preserved.')
            return 3 if prerequisites_acquired or images_acquired else 0
        attempted = 'preparation'
        preparation_stage = ('Verifying existing configuration, custody and current secret projection'
                             if deployment and deployment.existing else terminal_ui.PREPARE_STAGE)
        with stage(preparation_stage):
            if not deployment or not deployment.existing:
                foundation.prepare(settings, approval=plan['approval'])
            foundation.verify(settings)
            attempted = 'installation receipt'
            _installation_identity(policy, create=create_identity)
            attempted = 'preparation'
        verified.append('preparation/configuration/current secret generation')
        if not deployment:
            print('Preparation verified. Separate startup approval: create/verify wildstone-routing; '
                  'Compose up --no-recreate LLDAP -> Caddy -> Authelia, verify health, '
                  'export public Caddy root, verify trusted issuer discovery/JWKS. '
                  'Arcane/Homarr will NOT be started or onboarded.')
        if deployment:
            with stage('Verifying prepared custody and network before startup'):
                deployment.prepared()
                deployment.before_start()
        if not deployment and input('Type start to approve identity/routing startup: ') != 'start':
            return 3
        attempted = 'identity/routing startup'
        with stage(terminal_ui.IDENTITY_STAGE):
            identity_result = foundation.start(settings, approval=plan['approval'])
            if (not isinstance(identity_result, dict)
                    or identity_result.get('status') != 'identity-routing-started'):
                raise foundation.FoundationError('Identity/routing readback missing')
        verified.append('LLDAP/Caddy/Authelia health and trusted issuer discovery/JWKS')
        if deployment:
            with stage('Verifying post-start network and exported public trust'):
                deployment.identity_started()
        if _commission:  # Optional legacy commissioning seam; not part of --setup.
            username = input('First Owner username (nonsecret): ')
            email = input('First Owner email (nonsecret): ')
            display_name = input('First Owner display name (nonsecret): ')
            print('The existing first-Owner workflow validates identity, preserves conflicts and '
                  'resumes pending accounts. It reads the password ONLY through private /dev/tty '
                  'when needed, authenticates it before household grants, and verifies account state. '
                  'Household Owner does not grant Arcane/root authority.')
            if input('Type create-owner to approve this account operation: ') != 'create-owner':
                return 3
            attempted = 'first Owner'
            if foundation.first_owner(settings, approval=plan['approval'], username=username,
                                      email=email, display_name=display_name) != 0:
                print('First Owner incomplete; preserve state and rerun with the same identity.')
                return 1
            verified.append('first Owner account/authentication or exact already-present account')
        with stage('Verifying the approved Arcane startup plan'):
            arcane = deployment.service('arcane') if deployment else foundation.arcane_plan(settings)
        if details or not deployment:
            print('Exact Arcane startup plan (bound to verified preparation/current secrets):')
            print(json.dumps(arcane, indent=2, sort_keys=True))
            print('Arcane has host-root-equivalent Docker socket access, not containment. '
                  'Its independent administrator is separate from the household Owner; OIDC is disabled. '
                  'Requires the exact pinned image already local; no pull or package acquisition. '
                  'Approval permits startup and native first-admin creation on empty state; no installer login or password reset.')
        if not deployment and input('Type start-arcane to approve ONLY this Arcane operation: ') != 'start-arcane':
            return 3
        attempted = 'Arcane startup'
        with stage(terminal_ui.ARCANE_STAGE):
            result = foundation.start_arcane(settings, approval=arcane['approval'])
            if (not isinstance(result, dict) or result.get('status') != 'operator-first-sign-in-pending'
                    or result.get('route') != foundation.service_origins(settings)['arcane']):
                raise foundation.FoundationError('Arcane readiness readback missing')
        if _commission:
            print('Arcane operator-first-sign-in-pending: sign in as wildstone-operator and change the native generated password in the Web UI. '
                  'In a private operator SSH/TTY only, retrieve /srv/wildstone/platform/arcane/data/initial-admin-password; '
                  'never paste it into logs/chat. Existing accounts retain their current credentials; no reset.')
        arcane_verified = True
        verified.append('Arcane health and trusted HTTPS local-auth handoff')
        with stage('Verifying the approved Homarr startup plan'):
            homarr = deployment.service('homarr') if deployment else foundation.homarr_plan(settings)
        if details or not deployment:
            print('Exact Homarr startup plan (availability only, no login or onboarding):')
            print(json.dumps(homarr, indent=2, sort_keys=True))
        if not deployment and input('Type start-homarr to approve ONLY this Homarr startup: ') != 'start-homarr':
            return 3
        attempted = 'Homarr startup'
        with stage(terminal_ui.HOMARR_STAGE):
            homarr_result = foundation.start_homarr(settings, approval=homarr['approval'])
            if (not isinstance(homarr_result, dict)
                    or homarr_result.get('status') != 'homarr-available-unonboarded'
                    or homarr_result.get('route') != foundation.service_origins(settings)['homarr']
                    or any(homarr_result.get(field) is not False for field in (
                        'dashboard_ready', 'user_authenticated', 'onboarding_verified',
                        'client_dns_verified', 'client_trust_verified', 'reboot_qualified'))):
                raise foundation.FoundationError('Homarr availability readback missing')
        homarr_available = True
        verified.append('Homarr availability (not onboarding)')
        with stage('Verifying canonical private routes and current configuration'):
            # Verify canonical route bytes again, then bind their origins to this run's
            # successful service operations. ROUTES constants alone are not evidence.
            foundation.verify(settings)
            manifest = foundation.routes.load_manifest(
                settings.root / 'srv/wildstone/config/platform/caddy/routes.json')
            _verify_installed_routes(settings, manifest, {
                'homarr': homarr_result, 'arcane': result})
            installed_routes = frozenset('https://' + route.host for route in manifest.routes)
        if _commission:  # Optional legacy commissioning seam; not part of --setup.
            inventory = foundation.route_inventory()
            origins = foundation.service_origins(settings)
            print('Exact fresh Homarr onboarding plan:\n'
                  'Private household board: everyone view; no apps or administrator links.\n'
                  'Private administration board: wildstone_owners view; inherited Owner admin; '
                  'no ordinary-user grant. URL-only links, no integrations or ping checks:\n'
                  'Arcane: ' + origins['arcane'] + ' (independent local login).\n'
                  'Authelia: https://' + inventory['auth'].host + ' (household sign-in).\n'
                  'Claim onboarding, create initial wildstone_owners group, then authenticate '
                  'the exact first Owner via private controlling TTY in one transient session. '
                  'The earlier account password is never stored or reused. '
                  'Verify Owner identity/membership, boards, links and ACLs before completion.\n'
                  'Private evidence OUTSIDE Git: /var/lib/wildstone/homarr-onboarding/receipt.json '
                  '(0600), parent /var/lib/wildstone/homarr-onboarding (0700); prepared only after approval. '
                  'Completed or pending receipts refuse before onboarding HTTP; never delete '
                  'receipts to retry. Ambiguous writes require manual recovery, not replay.')
            if input('Type onboard-homarr to approve ONLY this fresh onboarding: ') != 'onboard-homarr':
                return 3
            attempted = 'Homarr onboarding'
            if _onboard_homarr(settings, username, installed_routes) != 'complete':
                raise foundation.FoundationError('Homarr onboarding readback missing')
            verified.append('Homarr Owner login, dashboard boards/links/private ACL readback')
            dashboard_verified = True
            print('Verified dashboard URL: ' + homarr_result['route'] +
                  ' (server-side Owner/board/ACL readback; client DNS/trust still unverified).')
        attempted = 'boot gate installation'
        if deployment:
            with stage('Revalidating the approved boot integration plan'):
                deployment.check()
            boot_verified = _install_boot(Path(__file__).resolve().parents[1], settings.root, approved=deployment.boot)
        else:
            boot_verified = _install_boot(Path(__file__).resolve().parents[1], settings.root)
        if boot_verified:
            verified.append('boot gate trusted release/unit/required dependency offline readback')
        ui.section('Private credential handoff — optional, never record this terminal')
        handoff = foundation.reveal_arcane_initial_password(settings)
        print('Arcane credential handoff: ' + handoff + '; administrator authentication remains untested.')
        ui.text('Use this private installer console for the initial Arcane credential. If skipped, local-console recovery is documented in bootstrap/OPERATOR.md; SSH is optional, not an application access prerequisite.')
        if not _commission:
            if not boot_verified:
                print('Basic deployment incomplete: boot gate not installed; account setup PENDING.')
                return 3
            attempted = 'basic deployment readback'
            runtime = foundation.Runtime()
            with stage('Verifying five-service deployment and trusted named application origins'):
                runtime.verify_basic(settings)
                fingerprint = foundation.public_ca_fingerprint(settings)
            ui.section('Verify your private HTTPS certificate before signing in')
            ui.command('Public root CA certificate SHA-256: ' + fingerprint)
            ui.text('Compare this fingerprint with the downloaded certificate on your client before importing it. HTTP alone cannot authenticate the CA. Application access also requires the generated DNS records; client DNS/trust, personal setup and optional remote access remain separate from deployment health.')
            basic_ready = True
            return 0
        return 3
    except (EOFError, KeyboardInterrupt):
        print = report_output
        print('Input cancelled; no further operations attempted.')
        return 3 if attempted != 'none' or prerequisites_acquired or images_acquired else 0
    except Exception as error:
        print = report_output
        from bootstrap import network_discovery
        if isinstance(error, network_discovery.Error):
            print(str(error))  # Closed discovery diagnostics; never utility stderr or raw inputs.
        if attempted == 'prerequisite acquisition':
            print('Prerequisite acquisition incomplete/uncertain; installed packages/tools may remain. '
                  'Preserve them and inspect a fresh plan; no automatic rollback or retry.')
        if attempted == 'foundation image acquisition' and isinstance(error, foundation_images.Error):
            if error.acquired:
                verified.append('acquired image digest/platform readback: ' + '; '.join(error.acquired))
            print('Image acquisition incomplete. Already verified images are preserved; attempted pulls '
                  'may leave cached images/layers, including unknown completion. Inspect a new plan '
                  'before retrying; no automatic retry, removal or fallback.')
        # Decode only the approved start API's closed, redacted stage messages.
        # Everything else (including arbitrary tool/exception text) stays private.
        startup_verified = {
            'network': (), 'lldap': (), 'caddy': ('LLDAP health',),
            'authelia': ('LLDAP health', 'Caddy health/public root export'),
            'trusted issuer readback': ('LLDAP health', 'Caddy health/public root export',
                                       'Authelia health'),
        }
        if attempted == 'identity/routing startup' and isinstance(error, foundation.FoundationError):
            for stage, completed in startup_verified.items():
                if str(error) == 'startup incomplete at ' + stage + '; existing state preserved':
                    print('Startup incomplete at: ' + stage)
                    verified.extend(completed)
                    break
        if attempted == 'Homarr startup' and isinstance(error, foundation.FoundationError):
            for stage in ('container conflict inspection', 'network', 'container health', 'trusted availability readback'):
                if str(error) == ('Homarr startup incomplete at ' + stage +
                                  '; existing state preserved; inspect before retry'):
                    print('Homarr incomplete at: ' + stage + '. Existing state preserved.')
                    break
        if attempted == 'Arcane startup' and isinstance(error, foundation.FoundationError):
            for stage in ('container conflict inspection', 'network', 'container health',
                          'trusted HTTPS local-auth handoff'):
                if str(error) == ('Arcane startup incomplete at ' + stage +
                                  '; existing state preserved; inspect before retry'):
                    print('Arcane incomplete at: ' + stage + '. Arcane is unverified; '
                          'inspect the local pinned image/project and independent login via '
                          'platform/arcane/README.md. Do not reset credentials or pull implicitly.')
                    break
        if attempted == 'none' and isinstance(error, foundation.FoundationError):
            for tool in ('sops', 'age-keygen', 'openssl', 'docker', 'git'):
                if str(error) == 'reviewed dependency unavailable: ' + tool:
                    print('Missing installed dependency: ' + tool + '. '
                          'Resolve through reviewed acquisition/qualification before retrying.')
                    break
        if attempted == 'boot gate installation':
            print('Boot gate incomplete/unverified: preserve any copied release, installed unit '
                  'and Docker dependency. Inspect bootstrap/BOOT.md, the bundle manifest/checksums '
                  'and offline unit graph before retrying. No Docker restart or reboot attempted.')
        # Never echo raw inputs, private paths, tool output or exception details.
        print('Setup refused or incomplete at ' + (
            'prerequisite inspection/settings validation' if attempted == 'none'
            else attempted) + '. '
              'Preserve existing state; inspect prerequisites/conflicts before rerunning. '
              'Required installed tools: Docker/Compose, Git, SOPS, age-keygen, OpenSSL. '
              'Review the prerequisite operation and preserved state; no automatic retry/fallback.')
        return 1
    finally:
        # Only result reporting is best-effort; approval/execution output remains
        # fail-closed so a lost display cannot hide effects before consent.
        print = report_output
        if not _commission:
            if basic_ready:
                naming = foundation.naming_handoff(settings)
                ui.success(verified, ingress=settings.ingress,
                           origins=naming['origins'], dns_records=naming['dns_records'])
            else:
                ui.failure(ui.failed_stage or (attempted if attempted != 'none' else 'inspection or approval'), verified)
                ui.report('Boot gate: installed/enabled offline; cold-boot qualification remains outstanding.'
                        if boot_verified else 'Boot gate: NOT installed/verified this run.')
                ui.report('No further operations attempted. Review bootstrap/OPERATOR.md and bootstrap/BOOT.md; preserve all earlier approved effects.')
        else:
            try:
                naming = foundation.naming_handoff(settings)
                inventory = foundation.route_inventory()
            except (UnboundLocalError, AttributeError, TypeError, ValueError,
                    foundation.FoundationError, foundation.routes.ManifestError):
                naming = {'origins': {'arcane': 'the manifest-owned Arcane HTTPS route'}}
                inventory = {}
            print('Verified this run: ' + ('; '.join(verified) if verified else 'none') + '.')
            if attempted != 'none':
                print('Attempted through: ' + attempted + '; failed/unknown work is not verified. '
                      'State is preserved; no automatic rollback or retry.')
            print('Arcane verified: health and trusted HTTPS local-auth handoff; operator first sign-in pending.' if arcane_verified
                  else 'Arcane is unverified; no readiness claim.')
            if dashboard_verified:
                print('Homarr: Owner login, boards/links/private ACL readback verified this run.')
            elif homarr_available:
                print('Homarr: availability verified; account setup PENDING; onboarding/dashboard NOT completed. '
                      'Inspect bootstrap/OPERATOR.md and any private commissioning receipt; do not replay unknown writes.')
            elif attempted == 'Homarr startup':
                print('Homarr: startup attempted; availability unverified; inspect before retry. '
                      'Dashboard NOT completed by this run.')
            else:
                print('Homarr: NOT started or onboarded by this run; dashboard NOT completed.')
            print('Boot gate: installed/enabled offline; cold-boot qualification remains outstanding.'
                  if boot_verified else 'Boot gate: NOT installed/verified this run; '
                  'cold-boot qualification remains outstanding.')
            print(('Basic deployment complete; full commissioning/account setup pending. ' if basic_ready else
                   'Arcane/Homarr scope: full installation incomplete. ') +
                  ('Set LAN DNS for ' + ', '.join(route.host for route in inventory.values())
                   if inventory else 'Set LAN DNS for the manifest-owned route hostnames') +
                  ' to the reviewed ingress. Install ONLY the public CA '
                  '/srv/wildstone/config/platform/caddy/wildstone-local-root.crt on clients; '
                  'never export its private key. Arcane route: ' + naming['origins']['arcane'] + ' '
                  '(independent local login; credential custody/recovery: bootstrap/OPERATOR.md). '
                  'Boot-time secret reprojection/reboot qualification, release archive and full '
                  'five-service qualification remain outstanding. '
                  'Recovery: incomplete until independent age escrow, off-host backup and tested restore. '
                  'Follow bootstrap/OPERATOR.md and bootstrap/BOOT.md; SSH/direct Compose remain independent recovery paths. '
                  'Stop Arcane and verify it stopped before custody/reset/restore; never reset automatically.')


class _PlanParser(argparse.ArgumentParser):
    def error(self, message):
        # Invalid arguments may contain credentials: never repeat them.
        super().error('invalid arguments; use --help (no credentials accepted)')


def main(argv=None):
    parser = _PlanParser(
        prog='python3 -m bootstrap.install',
        description=(
            'Read-only plan-only preview: no host inspection or mutation, or '
            'automatic private-LAN discovery and friendly bounded approvals; application account setup remains manual. '
            'Automatic full commissioning is not implemented by --setup.'
        ),
        allow_abbrev=False,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            'Foundation order: LLDAP -> Caddy -> Authelia -> Arcane -> Homarr\n'
            'Deployment requires Ubuntu Server 24.04 LTS x86-64, Docker Engine,\n'
            'Docker Compose, Git, SOPS and age; qualified storage/network/time.\n'
            'Initial IP landing needs no DNS records or client CA trust. Named HTTPS applications need generated DNS records and verified CA trust.\n'
            'Application HTTPS access can be set up later. None are verified here. Use --plan for details.'
        ),
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--plan', action='store_true',
                      help='inspect foundation scope only; not an executable deployment plan')
    mode.add_argument('--preview', action='store_true',
                      help='safe simulated terminal UI; no host inspection, input or installation')
    mode.add_argument('--setup', action='store_true',
                      help='guided basic five-service deployment; account setup remains manual')
    parser.add_argument('--policy', help='optional reviewed operator preflight policy; --setup defaults to the release-owned Ubuntu profile')
    parser.add_argument('--details', action='store_true', help='show private technical inventory and exact plans; --setup only')
    arguments = parser.parse_args(argv)
    if arguments.setup:
        return _setup(arguments.policy, details=True) if arguments.details else _setup(arguments.policy)
    if arguments.policy is not None or arguments.details:
        parser.error('policy only allowed with setup')
    if arguments.preview:
        from bootstrap.terminal_ui import Terminal
        try:
            Terminal().preview()
        except (OSError, ValueError):
            # No execution takes place in preview; a lost display is not success.
            return 1
        return 0
    print("""Foundation scope preview (plan-only; not an executable deployment plan)
Preflight: NOT RUN. Services are not installed or verified by this command.
No packages, files, secrets, networks, accounts or containers are changed.
No credentials are accepted or generated. No approval to apply is recorded.

Prerequisites (NOT verified):
- Ubuntu Server 24.04 LTS, x86-64; operator with local root authority.
- Python 3 for this CLI; Docker Engine and Docker Compose plugin for deployment.
  Missing Docker is not a passed preflight. --setup can propose release-owned acquisition.
- Git, SOPS and age for local configuration and independently escrowed secret custody.
- Storage ownership, required mounts and installation identity; CPU/RAM sizing unqualified.
  Default 10 GiB free-space guard is provisional headroom, not a qualified minimum;
  /srv/wildstone is the default state root. Never create substitute media directories.
- Confirmed private ingress address, available TCP 80/443 and loopback 127.0.0.1:17170,
  and synchronized time. Initial read-only HTTP landing needs no DNS records/client CA trust.
  Named HTTPS login needs the generated DNS records and verified client CA trust; remote access is separate.
- Reviewed configuration, complete secret projection and external wildstone-routing network.

Read-only host inspection is a separate existing command:
  python3 -m bootstrap.preflight --policy /path/to/qualified-policy.json
Policy thresholds and tool versions require qualification; checked-in fixtures are
not qualification authority. --setup defaults to the release-owned Ubuntu 24.04 amd64
profile; optional --policy supplies reviewed operator configuration. This preview
never runs host probes or bypasses refusal. --setup first inspects runtime/tools,
uses private scratch signed apt metadata/simulation when packages are missing,
shows the new package/tool effects with a friendly yes/no approval; internal
operation IDs still bind acquisition of new packages/hash-pinned tools. Existing supported state is a
read-only no-op. Upgrades/removals and untrusted source changes are refused.
After strict post-acquisition preflight, automatic LAN/subnet discovery and reviewed
service ownership avoid technical settings prompts. A friendly deployment approval
covers pinned images, preparation, five-service startup and required offline boot
integration; unchanged internal stage digests are checked without hash transcription.
Use --setup --details for private technical inventory/operation plans. Preparation
includes a root:root 0600 installation receipt at /srv/wildstone/.installation.json
(identity wildstone-foundation-v1). Only successful approved fresh preparation
verification permits atomic exclusive creation; existing bytes are preserved.

Intended foundation dependency order (not shell commands):
1. LLDAP — platform/identity/compose.yaml; private directory; optional later SSH-tunnel administration.
2. Caddy — platform/caddy/compose.yaml; read-only landing at http://<detected-private-IP>/,
   named application links, exact required DNS records and exact public CA download.
3. Authelia — platform/identity/compose.yaml; healthy LLDAP required; optional later OIDC profile.
   LLDAP and Authelia share one Compose project; this is not a second Compose model.
4. Arcane — platform/arcane/compose.yaml; separate local administrator at the manifest-owned Arcane HTTPS route;
   Docker socket access is host-root-equivalent, not household Owner authority.
5. Homarr — platform/homarr/compose.yaml; routing and verified public CA trust required.
   Native URL: the manifest-owned Homarr HTTPS route; native credentials, not OIDC-only authentication.
   Native setup page; account setup PENDING. No automatic claims, groups, boards or ACL writes.

--setup supports bounded approved prerequisite acquisition, foundation deployment,
private native credential handoffs and mandatory boot installation with read-back.
Personal account enrollment and full application commissioning are not performed.
Exact-archive fresh-VM deployment and cold-boot qualification remain release gates.
Recovery: incomplete until off-host backup and a demonstrated restore exist.
SSH and direct Compose recovery must remain independent of these services.
""")
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
