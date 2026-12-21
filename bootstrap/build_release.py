"""Build deterministic development snapshots or explicit tagged foundation alphas."""
import argparse
import gzip
import hashlib
import io
import json
from pathlib import Path
import re
import stat
import subprocess
import tarfile
import tempfile


# Explicit runtime closure, not a directory walk. No tests or generated state.
PAYLOAD = (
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
    'platform/homarr/session.py', 'bootstrap/foundation_boot.py',
    'bootstrap/systemd/wildstone-foundation-secrets.service.in', 'bootstrap/BOOT.md',
    'bootstrap/boot_install.py', 'bootstrap/prerequisites.py', 'bootstrap/foundation_images.py',
    'bootstrap/ubuntu-24.04-amd64-policy.json', 'bootstrap/PREREQUISITES.md',
)


def _checked_path(value):
    path = Path(value)
    if '..' in path.parts:
        raise ValueError('parent traversal is not allowed')
    path = path.absolute()
    if any(part.is_symlink() for part in (path, *path.parents)):
        raise ValueError('symlink path is not allowed')
    return path


def _read_public(path):
    path = _checked_path(path)
    try:
        metadata = path.stat()
        if (not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1
                or not metadata.st_mode & 0o004):
            raise ValueError('selected input must be a public-readable single-link regular file')
        payload = path.read_bytes()
    except OSError:
        raise ValueError('selected input is missing or unreadable') from None
    return _public_bytes(payload)


def _public_bytes(payload):
    if (re.search(rb'-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----', payload)
            or b'AGE-' + b'SECRET-KEY-' in payload
            or b'-----BEGIN PGP PRIVATE KEY BLOCK-----' in payload
            or b'PuTTY-User-Key-File-' in payload):
        raise ValueError('private key material in selected input')
    return payload


def build(source, output, version):
    """Return archive path in a new output directory outside the source tree."""
    if not isinstance(version, str) or len(version) > 64 or not re.fullmatch(
            r'[0-9]+\.[0-9]+\.[0-9]+-dev(?:\.[0-9]+)?', version):
        raise ValueError('explicit numeric development version required')
    source, output = _checked_path(source), _checked_path(output)
    if not source.is_dir():
        raise ValueError('source directory is missing')
    if output.is_relative_to(source) or source.is_relative_to(output):
        raise ValueError('output must not overlap source')
    if output.exists() or not output.parent.is_dir():
        raise ValueError('output must be new with an existing parent')
    content = {name: _read_public(source / name) for name in PAYLOAD}
    manifest = {
        'schema_version': 1, 'version': version,
        'status': 'development-only-not-a-qualified-installer',
        'qualification': {
            'full_install': False, 'preflight_default_available': False,
            'docker_policy': 'prerequisite-only-evidence-not-full-installer-qualification',
            'git_acquisition': 'blocked-pending-qualification',
            'five_service_onboarding': False, 'reboot': False,
        },
        'files': {name: {'sha256': hashlib.sha256(value).hexdigest(), 'size': len(value)}
                  for name, value in sorted(content.items())},
    }
    return _write_archive(output, 'wildstone-development-' + version, content, manifest)


def _write_archive(output, stem, content, manifest):
    """Shared normalized writer; callers validate all inputs before effects."""
    content['MANIFEST.json'] = (json.dumps(manifest, indent=2, sort_keys=True) + '\n').encode()
    content['SHA256SUMS'] = ''.join(
        hashlib.sha256(value).hexdigest() + '  ' + name + '\n'
        for name, value in sorted(content.items())).encode()
    buffer = io.BytesIO()
    with gzip.GzipFile(fileobj=buffer, mode='wb', filename='', mtime=0, compresslevel=9) as compressed:
        with tarfile.open(fileobj=compressed, mode='w', format=tarfile.USTAR_FORMAT) as archive:
            for name, value in sorted(content.items()):
                member = tarfile.TarInfo(stem + '/' + name)
                member.size = len(value)
                member.mode = 0o644
                archive.addfile(member, io.BytesIO(value))
    payload = buffer.getvalue()
    output.mkdir(mode=0o700)
    target = output / (stem + '.tar.gz')
    # Exclusive creation even inside our new directory: never truncate surprises.
    with target.open('xb') as stream:
        stream.write(payload)
    with target.with_name(target.name + '.sha256').open('x', encoding='ascii', newline='\n') as stream:
        stream.write(hashlib.sha256(payload).hexdigest() + '  ' + target.name + '\n')
    return target


def _git(source, *arguments, maximum=65536):
    """Bounded reads and deadlines; no shell or mutable checkout payload reads."""
    try:
        with tempfile.TemporaryFile() as output:
            subprocess.run(
                ['git', '--no-replace-objects', '--literal-pathspecs', '-C', str(source), *arguments],
                stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.DEVNULL,
                check=True, timeout=20)
            output.seek(0)
            value = output.read(maximum + 1)
        if len(value) > maximum:
            raise ValueError('tagged Git input exceeds bound')
        return value
    except (OSError, subprocess.SubprocessError):
        raise ValueError('tagged Git source unavailable or invalid') from None


def build_foundation_alpha(source, output, tag, expected_commit):
    """Build public payload bytes from the peeled tag, never the mutable checkout."""
    if (not isinstance(tag, str) or len(tag) > 76
            or not re.fullmatch(r'foundation-v[0-9]+\.[0-9]+\.[0-9]+-alpha\.[0-9]+', tag)
            or not isinstance(expected_commit, str)
            or not re.fullmatch(r'[0-9a-f]{40}', expected_commit)):
        raise ValueError('explicit foundation alpha tag and full lowercase commit required')
    source, output = _checked_path(source), _checked_path(output)
    if not source.is_dir():
        raise ValueError('source directory is missing')
    if output.is_relative_to(source) or source.is_relative_to(output):
        raise ValueError('output must not overlap source')
    if output.exists() or not output.parent.is_dir():
        raise ValueError('output must be new with an existing parent')
    commit = _git(source, 'rev-parse', '--verify', 'refs/tags/' + tag + '^{commit}').decode('ascii').strip()
    if commit != expected_commit:
        raise ValueError('foundation tag does not match expected commit')
    _git(source, 'merge-base', '--is-ancestor', commit, 'refs/heads/main')
    version = tag.removeprefix('foundation-v')
    content = {}
    for name in PAYLOAD:
        entry = _git(source, 'ls-tree', commit, '--', name).decode('ascii').strip()
        fields = entry.split()
        if (len(fields) != 4 or fields[0] not in ('100644', '100755')
                or fields[1] != 'blob' or fields[3] != name
                or not re.fullmatch(r'[0-9a-f]{40}', fields[2])):
            raise ValueError('selected Git input must be a regular public file')
        size = int(_git(source, 'cat-file', '-s', fields[2]))
        if size > 1024 * 1024:
            raise ValueError('selected Git input exceeds file bound')
        value = _public_bytes(_git(source, 'cat-file', 'blob', fields[2], maximum=1024 * 1024))
        if len(value) != size:
            raise ValueError('selected Git input size mismatch')
        content[name] = value
    if sum(map(len, content.values())) > 8 * 1024 * 1024:
        raise ValueError('selected Git input exceeds bundle bound')
    manifest = {
        'schema_version': 2, 'product': 'wildstone-foundation',
        'version': version, 'tag': tag, 'source_commit': commit,
        'scope': 'basic-native-setup',
        'files': {name: {'sha256': hashlib.sha256(value).hexdigest(), 'size': len(value)}
                  for name, value in sorted(content.items())},
    }
    return _write_archive(output, 'wildstone-foundation-' + version, content, manifest)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--mode', choices=('development', 'foundation-alpha'), default='development')
    parser.add_argument('--version', help='explicit development version (development mode only)')
    parser.add_argument('--tag', help='foundation-vMAJOR.MINOR.PATCH-alpha.NUMBER')
    parser.add_argument('--expected-commit', help='expected full lowercase source commit SHA')
    parser.add_argument('--output', required=True, type=Path, help='new directory outside checkout')
    args = parser.parse_args(argv)
    if args.mode == 'development' and (args.version is None or args.tag is not None
                                       or args.expected_commit is not None):
        parser.error('development requires --version and forbids alpha identity arguments')
    if args.mode == 'foundation-alpha' and (args.version is not None or args.tag is None
                                            or args.expected_commit is None):
        parser.error('foundation-alpha requires --tag and --expected-commit; version is derived')
    try:
        source = Path(__file__).resolve().parents[1]
        if args.mode == 'development':
            target = build(source, args.output, args.version)
        else:
            target = build_foundation_alpha(source, args.output, args.tag, args.expected_commit)
    except (ValueError, OSError):
        inputs = ('development version, public inputs' if args.mode == 'development'
                  else 'foundation alpha tag, expected commit, merged main and public Git inputs')
        parser.exit(2, 'build refused: check ' + inputs + ' and new nonoverlapping output; '
                    'no existing files were replaced; retain any partial output for inspection\n')
    print(target)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
