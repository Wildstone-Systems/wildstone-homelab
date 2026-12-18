"""Fixed foundation cold-boot projection; no installation or Docker operations."""
import os
import json
from pathlib import Path
import re
import stat
import sys

# The unit runs this trusted release file with Python isolated mode, not cwd/PYTHONPATH.
if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bootstrap import secret_custody as custody
from bootstrap.foundation import SECRET_PATHS


LAYOUT = custody.Layout('/srv/wildstone/config',
                        '/var/lib/wildstone/custody/age.key',
                        '/run/wildstone/secrets')


class _FoundationReader:
    """Apply the fixed artifact contract at every custody decryption boundary."""

    def __init__(self, runner):
        self.runner = runner
        self.document = None

    def recipient_for_identity(self, identity):
        return self.runner.recipient_for_identity(identity)

    def decrypt(self, ciphertext, identity_path):
        plaintext = self.runner.decrypt(ciphertext, identity_path)
        document = custody._parse_document(plaintext)
        if {item['path'] for item in document['files']} != SECRET_PATHS:
            raise ValueError('incomplete foundation document')
        self.document = document
        return plaintext


def _private_directory(path):
    descriptor = custody._open_absolute_directory(path, create=False)
    try:
        metadata = os.fstat(descriptor)
        if stat.S_IMODE(metadata.st_mode) != 0o700 or metadata.st_uid != os.geteuid():
            raise ValueError('private directory ownership or permission conflict')
    finally:
        os.close(descriptor)


def _existing_generation(layout, document):
    if not os.path.lexists(layout.runtime):
        return False
    _private_directory(layout.runtime)
    if os.path.lexists(layout.runtime / 'generations'):
        _private_directory(layout.runtime / 'generations')
    current = layout.runtime / 'current'
    if not os.path.lexists(current):
        return False
    target = os.readlink(current)
    if not re.fullmatch(r'generations/[0-9a-f]{24}', target):
        raise ValueError('unsafe runtime generation')
    generation = layout.runtime / target
    _private_directory(generation)
    expected = {item['path']: item['content'].encode('utf-8') for item in document['files']}
    actual = set()
    for path in generation.rglob('*'):
        metadata = path.lstat()
        if stat.S_ISDIR(metadata.st_mode):
            _private_directory(path)
        else:
            name = path.relative_to(generation).as_posix()
            if (not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1
                    or metadata.st_uid != os.geteuid()
                    or stat.S_IMODE(metadata.st_mode) != 0o600
                    or name not in expected or metadata.st_size != len(expected[name])
                    or path.read_bytes() != expected[name]):
                raise ValueError('runtime secret conflict')
            actual.add(name)
    if actual != set(expected):
        raise ValueError('incomplete runtime generation')
    return True


def reproject(layout, runner):
    """Restore runtime files from existing custody, never create durable secrets."""
    _private_directory(layout.repo / 'secrets')
    _private_directory(layout.identity.parent)
    for path in (layout.identity, layout.repo / 'secrets/foundation.sops.json'):
        metadata = path.lstat()
        if (not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1
                or stat.S_IMODE(metadata.st_mode) != 0o600
                or metadata.st_uid != os.geteuid()):
            raise ValueError('custody file ownership or permission conflict')
    if {path.name for path in (layout.repo / 'secrets').iterdir()} != {'foundation.sops.json'}:
        raise ValueError('unexpected foundation secret documents')
    reader = _FoundationReader(runner)
    custody.verify_repository(layout, reader)
    if _existing_generation(layout, reader.document):
        return custody.OperationReport('project', 'ok', tuple(sorted(SECRET_PATHS)))
    previous_umask = os.umask(0o077)
    try:
        return custody.project_document(layout, reader, 'foundation')
    finally:
        os.umask(previous_umask)


def main(*, runner=None, stdout=None, stderr=None):
    output = sys.stdout if stdout is None else stdout
    errors = sys.stderr if stderr is None else stderr
    try:
        report = reproject(LAYOUT, custody.SopsRunner() if runner is None else runner)
        status = 0
    except (OSError, RuntimeError, ValueError, UnicodeError):
        report = custody.OperationReport('foundation-boot', 'error')
        errors.write('Foundation boot projection failed; Docker must remain stopped. '
                     'Use SSH to inspect mounts and custody; see bootstrap/BOOT.md.\n')
        status = 1
    output.write(json.dumps(report.to_dict(), sort_keys=True, separators=(',', ':')) + '\n')
    return status


if __name__ == '__main__':
    raise SystemExit(main())
