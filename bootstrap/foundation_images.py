"""Approved acquisition of only the five canonical foundation images.

Trusted local administrator/toolchain boundary; no container or image removal.
Compose bytes are the only image authority, not a second serialized catalog.
"""
import hashlib
import json
from pathlib import Path
import re
import subprocess

PROJECTS = ('identity', 'caddy', 'arcane', 'homarr')
PLATFORM = 'linux/amd64'


class Error(RuntimeError):
    def __init__(self, message, *, acquired=(), attempted=()):
        super().__init__(message)
        self.acquired = tuple(acquired)
        self.attempted = tuple(attempted)


class Runtime:
    def run(self, argv, *, timeout):
        try:
            return subprocess.run(tuple(argv), stdout=subprocess.PIPE if argv[1] != 'pull'
                                  else subprocess.DEVNULL, stderr=subprocess.PIPE,
                                  env={'PATH': '/usr/sbin:/usr/bin:/sbin:/bin', 'LANG': 'C', 'LC_ALL': 'C'},
                                  timeout=timeout, check=False, close_fds=True)
        except (OSError, subprocess.TimeoutExpired):
            raise Error('image command unavailable or timed out') from None


def _sources(source):
    sources, references = {}, set()
    for project in PROJECTS:
        name = 'platform/' + project + '/compose.yaml'
        content = (Path(source) / name).read_bytes()
        sources[name] = hashlib.sha256(content).hexdigest()
        # Canonical fixed files deliberately use literal four-space image scalars.
        lines = [line for line in content.decode('utf-8').splitlines()
                 if re.match(r'^\s*image\s*:', line)]
        if not lines:
            raise Error('foundation image authority missing')
        for line in lines:
            match = re.fullmatch(r'    image: ([a-z0-9][a-z0-9./_-]*:[A-Za-z0-9_.-]+@sha256:[0-9a-f]{64})', line)
            if not match:
                raise Error('foundation image reference must be literal and digest pinned')
            references.add(match[1])
    if len(references) != 5:
        raise Error('expected exactly five foundation images')
    return sources, sorted(references)


def _present(runtime, reference):
    result = runtime.run(('docker', 'image', 'inspect', reference), timeout=30)
    if result.returncode:
        # Do not mistake daemon, permission or transport failure for missing data.
        # Docker's daemon canonicalizes the default registry in missing-image
        # errors (observed with Engine 29.1.3). Match only aliases of this exact
        # pinned reference; keep the original token unchanged in every argv.
        aliases = {reference, reference.removeprefix('docker.io/')}
        if reference.startswith('docker.io/library/'):
            aliases.add(reference.removeprefix('docker.io/library/'))
        expected = {'Error response from daemon: No such image: ' + alias for alias in aliases}
        if result.returncode == 1 and result.stderr.decode('utf-8', errors='replace').strip() in expected:
            return False
        raise Error('local image inspection failed')
    try:
        value = json.loads(result.stdout)
        if len(value) != 1:
            raise ValueError
        image = value[0]
        repository, digest = reference.split('@')
        repository = repository.rsplit(':', 1)[0]
        # Docker omits docker.io in RepoDigests; never change the source/argv token.
        aliases = {repository + '@' + digest, repository.removeprefix('docker.io/') + '@' + digest}
        if repository.startswith('docker.io/library/'):
            aliases.add(repository.removeprefix('docker.io/library/') + '@' + digest)
        if (image['Os'] != 'linux' or image['Architecture'] != 'amd64'
                or not re.fullmatch(r'sha256:[0-9a-f]{64}', image['Id'])
                or not aliases.intersection(image['RepoDigests'])):
            raise ValueError
    except (ValueError, TypeError, KeyError):
        raise Error('local image digest/platform readback failed') from None
    return True


def plan(source, *, runtime=None):
    runtime = runtime or Runtime()
    sources, references = _sources(source)
    present = [ref for ref in references if _present(runtime, ref)]
    proposed = {'sources': sources, 'images': references, 'platform': PLATFORM,
                'present': present, 'missing': [ref for ref in references if ref not in present],
                'effects': 'Registry network downloads only for missing images; Docker disk cache grows '
                           '(size unknown; shared layers may be reused). No containers start, existing images '
                           'are preserved, no prune/reset or mutable-tag fallback. Failed pulls may leave layers.'}
    proposed['commands'] = [['docker', 'pull', '--platform', PLATFORM, ref] for ref in proposed['missing']]
    proposed['approval'] = hashlib.sha256(json.dumps(proposed, sort_keys=True).encode()).hexdigest()
    return proposed


def acquire(source, proposed, *, approval, runtime=None):
    runtime = runtime or Runtime()
    acquired, attempted = [], []
    try:
        current = plan(source, runtime=runtime)
        if approval != current['approval'] or proposed != current:
            raise Error('image approval/source/local availability changed; inspect a new plan')
        for reference in proposed['missing']:
            # Revalidate source and availability before every effect, allowing only
            # the images this invocation has already acquired to change state.
            current = plan(source, runtime=runtime)
            expected_missing = [ref for ref in proposed['missing'] if ref not in acquired]
            if (current['sources'] != proposed['sources'] or current['images'] != proposed['images']
                    or current['missing'] != expected_missing):
                raise Error('image source/local availability changed; inspect a new plan')
            attempted.append(reference)
            result = runtime.run(('docker', 'pull', '--platform', PLATFORM, reference), timeout=900)
            present = _present(runtime, reference)
            if present:
                acquired.append(reference)
            if result.returncode or not present:
                raise Error('image pull failed or readback missing')
        current = plan(source, runtime=runtime)
        if current['sources'] != proposed['sources'] or current['missing']:
            raise Error('final image source/availability readback failed')
        return {'status': 'verified', 'acquired': acquired, 'images': current['images']}
    except (Exception, KeyboardInterrupt):
        raise Error('image acquisition incomplete; preserve cached images/layers and inspect before retry',
                    acquired=acquired, attempted=attempted) from None
