"""Install only the fixed foundation boot gate from a checksum-verified bundle.

No manager contact, downloads, secret handling, Docker restart or reboot. The
alternate root is exclusively a disposable offline qualification seam.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess

ROOT_UID = 0
ROOT_GID = 0
UNIT = 'wildstone-foundation-secrets.service'
TEMPLATE = 'bootstrap/systemd/' + UNIT + '.in'
# Release-owned public source closure. Never infer files from a checkout walk or
# import the development builder (which is intentionally not shipped).
PAYLOAD = frozenset((
    'LICENSE', 'bootstrap/PACKAGING.md', 'bootstrap/OPERATOR.md', 'bootstrap/__init__.py',
    'bootstrap/install.py', 'bootstrap/preflight.py', 'bootstrap/host_packages.py',
    'bootstrap/foundation.py', 'bootstrap/secret_custody.py',
    'bootstrap/network_discovery.py', 'bootstrap/setup_approval.py',
    'bootstrap/terminal_ui.py',
    'bootstrap/docker-signing-key.asc', 'bootstrap/docker-noble-amd64-qualification.json',
    'platform/caddy/routes.py', 'platform/caddy/compose.yaml',
    'platform/identity/first_owner.py', 'platform/identity/compose.yaml',
    'platform/identity/config/configuration.yml', 'platform/arcane/compose.yaml',
    'platform/homarr/compose.yaml', 'platform/homarr/onboarding.py',
    'platform/homarr/session.py', 'bootstrap/foundation_boot.py', TEMPLATE,
    'bootstrap/BOOT.md', 'bootstrap/boot_install.py', 'bootstrap/prerequisites.py',
    'bootstrap/foundation_images.py',
    'bootstrap/ubuntu-24.04-amd64-policy.json', 'bootstrap/PREREQUISITES.md',
))


class BootInstallError(ValueError):
    """Closed diagnostic, suitable for operator display; never tool output."""


def _path(value):
    path = Path(value)
    if not path.is_absolute() or '..' in path.parts:
        raise BootInstallError('Absolute paths without traversal required.')
    for part in (path, *path.parents):
        if part.is_symlink():
            raise BootInstallError('Symlink path refused; existing state preserved.')
    return path


def _read(path, maximum):
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > maximum:
            raise BootInstallError('Bundle needs bounded single-link regular public files.')
        with path.open('rb') as stream:
            value = stream.read(maximum + 1)
        if len(value) > maximum or len(value) != info.st_size:
            raise BootInstallError('Bundle file changed or exceeded its read bound; reinspection required.')
        return value
    except OSError:
        raise BootInstallError('Incomplete bundle: extract a checksum-verified release; checkout alone is insufficient.') from None


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise BootInstallError('Duplicate bundle metadata refused.')
        result[key] = value
    return result


def _bundle(source):
    source = _path(source)
    raw = _read(source / 'MANIFEST.json', 65536)
    try:
        manifest = json.loads(raw, object_pairs_hook=_unique)
        version = manifest['version']
        files = manifest['files']
        schema = manifest['schema_version']
        pattern = (r'[0-9]+\.[0-9]+\.[0-9]+-alpha\.[0-9]+' if schema == 2
                   else r'[0-9]+\.[0-9]+\.[0-9]+(?:-dev(?:\.[0-9]+)?)?')
        if (type(schema) is not int or schema not in (1, 2) or not isinstance(version, str)
                or len(version) > 64 or not re.fullmatch(pattern, version)
                or not isinstance(files, dict)
                or set(files) != PAYLOAD):
            raise ValueError
        if schema == 2:
            if (set(manifest) != {'schema_version', 'product', 'version', 'tag',
                                  'source_commit', 'scope', 'files'}
                    or manifest['product'] != 'wildstone-foundation'
                    or manifest['tag'] != 'foundation-v' + version
                    or manifest['scope'] != 'basic-native-setup'
                    or not isinstance(manifest['source_commit'], str)
                    or not re.fullmatch(r'[0-9a-f]{40}', manifest['source_commit'])):
                raise ValueError
        elif {'product', 'tag', 'source_commit', 'scope'} & set(manifest):
            # Schema 1 remains the development/legacy consumer, never an alpha identity.
            raise ValueError
        content = {}
        for name, record in sorted(files.items()):
            _path(source / name)
            value = _read(source / name, 1024 * 1024)
            if (set(record) != {'sha256', 'size'} or type(record['size']) is not int
                    or record['size'] != len(value)
                    or record['sha256'] != hashlib.sha256(value).hexdigest()):
                raise ValueError
            content[name] = value
        if sum(map(len, content.values())) > 8 * 1024 * 1024:
            raise ValueError
        content['MANIFEST.json'] = raw
        sums = ''.join(hashlib.sha256(value).hexdigest() + '  ' + name + '\n'
                       for name, value in sorted(content.items())).encode()
        if _read(source / 'SHA256SUMS', 65536) != sums:
            raise ValueError
        content['SHA256SUMS'] = sums
        return version, hashlib.sha256(raw).hexdigest(), content
    except (KeyError, TypeError, ValueError, UnicodeError):
        raise BootInstallError('Bundle manifest/checksums invalid or runtime closure incomplete; obtain a complete verified release.') from None


def plan(source, *, root=Path('/')):
    """Read/check bytes only. Approval binds this bundle and the exact target root."""
    root = _path(root)
    version, digest, content = _bundle(source)
    release = '/opt/wildstone/releases/' + version + '-' + digest
    approval = hashlib.sha256((str(root) + '\n' + digest).encode()).hexdigest()
    return {'operation': 'install-foundation-boot', 'release': release,
            'approval': approval, 'files': sorted(content), 'unit': UNIT,
            'enable': 'docker.service.requires/' + UNIT,
            'status': 'planned-not-installed', 'reboot_qualified': False}


def _trusted(path, root, *, create=False):
    """Inspect every component inside the target root; never repair permissions."""
    relative = path.relative_to(root)
    current = root
    for part in (None, *relative.parts):
        if part is not None:
            current = current / part
        if not os.path.lexists(current) and create:
            current.mkdir(mode=0o755)
            current.chmod(0o755)
            os.chown(current, ROOT_UID, ROOT_GID)
        if not os.path.lexists(current):
            continue
        info = current.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != ROOT_UID
                or info.st_gid != ROOT_GID or info.st_mode & 0o022):
            raise BootInstallError('Trusted root-owned non-writable directory required; conflict preserved.')


def _same_file(path, content):
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or info.st_uid != ROOT_UID or info.st_gid != ROOT_GID
            or stat.S_IMODE(info.st_mode) != 0o644 or info.st_size != len(content)
            or path.read_bytes() != content):
        raise BootInstallError('Installed file collision; existing bytes and permissions preserved.')


def _write(path, content):
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
    with os.fdopen(descriptor, 'wb') as output:
        os.fchmod(output.fileno(), 0o644)
        os.fchown(output.fileno(), ROOT_UID, ROOT_GID)
        output.write(content)
        output.flush()
        os.fsync(output.fileno())


def _release_matches(release, content, root):
    _trusted(release, root)
    if stat.S_IMODE(release.stat().st_mode) != 0o755:
        raise BootInstallError('Release directory mode conflict; existing state preserved.')
    directories = {parent for name in content for parent in Path(name).parents if str(parent) != '.'}
    expected = set(content) | {str(p) for p in directories}
    actual = {str(p.relative_to(release)) for p in release.rglob('*')}
    if actual != expected:
        raise BootInstallError('Incomplete or unexpected release collision; preserve it and inspect before retry.')
    for directory in directories:
        _trusted(release / directory, root)
        if stat.S_IMODE((release / directory).stat().st_mode) != 0o755:
            raise BootInstallError('Release directory mode conflict; existing state preserved.')
    for name, value in content.items():
        _same_file(release / name, value)


def _command(arguments):
    try:
        result = subprocess.run(arguments, stdin=subprocess.DEVNULL, capture_output=True,
                                timeout=60, check=False,
                                env={'PATH': '/usr/sbin:/usr/bin:/sbin:/bin', 'LANG': 'C',
                                     'SYSTEMD_COLORS': '0'})
        if result.returncode != 0:
            raise BootInstallError('Offline unit verification/enable incomplete; preserve installed files and inspect with systemd tools. No restart attempted.')
    except (OSError, subprocess.SubprocessError):
        raise BootInstallError('Offline systemd tools unavailable or interrupted; install incomplete. No restart attempted.') from None


def _dependency(path):
    if not path.is_symlink() or os.readlink(path) != '/etc/systemd/system/' + UNIT:
        raise BootInstallError('Docker required-unit dependency collision; existing state preserved.')


def install(source, *, approval, root=Path('/')):
    """Approved copy, offline graph verification, enable-only and exact readback.

    Partial own writes are retained, not rolled back. Exact completed copies can
    be reused; interrupted/incomplete release collisions require inspection.
    """
    root = _path(root)
    proposed = plan(source, root=root)
    if approval != proposed['approval']:
        raise BootInstallError('Exact boot installation approval required; no changes made.')
    if os.geteuid() != ROOT_UID:
        raise BootInstallError('Root authority required for boot installation; no changes made.')
    _, digest, content = _bundle(source)
    if hashlib.sha256((str(root) + '\n' + digest).encode()).hexdigest() != approval:
        raise BootInstallError('Bundle changed after approval; no changes made. Reinspect the complete bundle.')
    release = root / proposed['release'].lstrip('/')
    units = root / 'etc/systemd/system'
    unit = units / UNIT
    dependency = units / 'docker.service.requires' / UNIT
    rendered = content[TEMPLATE].replace(b'@RELEASE_ROOT@', proposed['release'].encode())
    for path in (release, units, dependency.parent):
        _trusted(path, root)
    for directory in ('etc/systemd/system', 'run/systemd/system', 'usr/lib/systemd/system',
                      'lib/systemd/system'):
        if os.path.lexists(root / directory / (UNIT + '.d')):
            raise BootInstallError('Existing boot gate overrides require manual review; preserved.')
        if directory != 'etc/systemd/system' and os.path.lexists(root / directory / UNIT):
            raise BootInstallError('Existing boot gate unit outside installation target; preserved.')
    if os.path.lexists(unit):
        _same_file(unit, rendered)
    if os.path.lexists(dependency):
        _dependency(dependency)
    if os.path.lexists(release):
        _release_matches(release, content, root)
    else:
        _trusted(release, root, create=True)
        for name, value in sorted(content.items()):
            target = release / name
            _trusted(target.parent, root, create=True)
            _write(target, value)
    _release_matches(release, content, root)
    _trusted(units, root, create=True)
    if not os.path.lexists(unit):
        _write(unit, rendered)
    verify = ['/usr/bin/systemd-analyze', '--root=' + str(root), '--man=no',
              'verify', 'docker.service', UNIT]
    _command(verify)
    _command(['/usr/bin/systemctl', '--root=' + str(root), '--no-reload', 'enable', UNIT])
    _dependency(dependency)
    _same_file(unit, rendered)
    _release_matches(release, content, root)
    _command(verify)
    return {**proposed, 'status': 'boot-gate-installed-enabled-not-cold-boot-qualified'}
