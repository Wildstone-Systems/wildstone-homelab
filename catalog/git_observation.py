"""Bounded read-only Git/custody observation for installation planning.

This is not a plan, lock, publication baseline, or promise of post-return
immutability. The final observation boundary rechecks retained namespaces,
content/metadata, HEAD and index. A later consumer must observe again under its
own writer fencing. Only private disposable Compose validation scratch is written.

The Arcane observer remains the semantic authority (including its pure state
classifier and existing scratch renderer). Its explicit Git transport uses the
publication module's bounded process supervisor, NOT prepare/write-tree/status.
In particular status/diff-files are avoided: Git clean filters can execute code.
"""
from __future__ import annotations

import hashlib
import math
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path

from catalog import publication as custody
from catalog.schema import (
    MAX_PROJECT_FILE_BYTES, MAX_PROJECT_FILES, MAX_PROJECT_TOTAL_BYTES,
    MAX_PROJECT_PATH_BYTES,
    OperationBudget, OperationLimits,
    validate_canonical_project_path, validate_host_id, validate_project_name,
    validate_project_relative_path, validate_service_id,
)

ownership = custody.ownership
_OID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?\Z")
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_LIMITS = OperationLimits(elapsed_seconds=90, git_calls=1024,
    git_output_bytes=32 * 1024 * 1024, subprocesses=1032,
    subprocess_output_bytes=48 * 1024 * 1024, subprocess_seconds=90)
_ENV = {
    'PATH': '/usr/bin:/bin', 'HOME': '/nonexistent', 'LANG': 'C.UTF-8',
    'LC_ALL': 'C.UTF-8', 'GIT_CONFIG_NOSYSTEM': '1',
    'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_OPTIONAL_LOCKS': '0',
    'GIT_ATTR_NOSYSTEM': '1', 'GIT_TERMINAL_PROMPT': '0',
    'GIT_NO_LAZY_FETCH': '1', 'GIT_NO_REPLACE_OBJECTS': '1',
    'GIT_ASKPASS': '/bin/false', 'GIT_EDITOR': '/bin/false',
    'GIT_SEQUENCE_EDITOR': '/bin/false',
}


class ObservationError(RuntimeError):
    """Observation unavailable or ambiguous; never includes input or Git output."""


@dataclass(frozen=True, slots=True)
class ObservedFile:
    path: str
    mode: str
    blob: str
    sha256: str
    size: int


@dataclass(frozen=True, slots=True)
class ProjectObservation:
    head: str
    parents: tuple[str, ...]
    tree: str
    index_sha256: str
    index_clean: bool
    worktree_clean: bool
    state: str
    publication_pending: bool
    project_commit: str | None
    files: tuple[ObservedFile, ...]
    catalog: tuple[str, str, str] | None
    desired_configuration_sha256: str | None
    observed_sha256: str | None
    repository_identity: tuple[int, int, int]
    projects_identity: tuple[int, int, int, int]
    project_identity: tuple[int, int, int, int] | None
    index_file_sha256: str


def _path(value: object, *, directory: bool = True) -> Path:
    if (type(value) is not str or len(value) > MAX_PROJECT_PATH_BYTES
            or len(value.encode('utf-8')) > MAX_PROJECT_PATH_BYTES):
        raise ObservationError('Git observation refused')
    return custody._canonical_path(value, directory=directory)


def _oid(raw: bytes) -> str:
    text = raw.decode('ascii')
    if not text.endswith('\n') or _OID.fullmatch(text[:-1]) is None:
        raise ObservationError('Git observation refused')
    return text[:-1]


def _read_arguments(arguments: tuple[str, ...]) -> None:
    """Closed Git grammar, including every object/path operand."""
    valid = arguments in {
        ('rev-parse', '--verify', 'HEAD^{commit}'), ('rev-parse', '--show-toplevel'),
        ('ls-files', '--stage', '-z'), ('ls-files', '--others', '-z'),
    }
    if len(arguments) == 3 and arguments[:2] in {('cat-file', '-s'), ('cat-file', 'blob')}:
        valid = _OID.fullmatch(arguments[2]) is not None
    if len(arguments) == 4 and arguments[:3] == ('show', '-s', '--format=%T%n%P'):
        valid = _OID.fullmatch(arguments[3]) is not None
    if len(arguments) in {4, 6} and arguments[:3] == ('ls-tree', '-rz', '--full-tree'):
        valid = _OID.fullmatch(arguments[3]) is not None
        if len(arguments) == 6:
            valid &= arguments[4] == '--' and _project_operand(arguments[5])
    if len(arguments) == 6 and arguments[:3] == ('ls-tree', '-z', '--full-tree'):
        valid = _OID.fullmatch(arguments[3]) is not None and arguments[4:] == ('--', 'projects')
    if len(arguments) == 3 and arguments[:2] == ('ls-tree', '-z'):
        valid = re.fullmatch(r'[0-9a-f]{40}(?:[0-9a-f]{24})?:projects', arguments[2]) is not None
    if len(arguments) == 5 and arguments[:4] == ('ls-files', '--stage', '-z', '--'):
        valid = _project_operand(arguments[4])
    if len(arguments) == 7 and arguments[:6] == ('ls-files', '--others', '--ignored', '--exclude-standard', '-z', '--'):
        valid = _project_operand(arguments[6])
    if len(arguments) == 6 and arguments[:3] == ('log', '-1', '--format=%H'):
        valid = _OID.fullmatch(arguments[3]) is not None and arguments[4] == '--' and _project_operand(arguments[5])
    if not valid:
        raise ObservationError('Git observation refused')


def _project_operand(value: str) -> bool:
    if value == 'projects':
        return True
    if not value.startswith('projects/'):
        return False
    validate_project_name(value[len('projects/'):])
    return True


def _checked_output(arguments, raw):
    if arguments[0] == 'ls-tree':
        for record in _records(raw):
            header, path = record.split(b'\t', 1)
            mode, kind, oid = header.decode('ascii').split(' ')
            validate_project_relative_path(path.decode('utf-8'))
            if (_OID.fullmatch(oid) is None or (mode, kind) not in {
                    ('100644', 'blob'), ('100755', 'blob'), ('040000', 'tree')}):
                raise ObservationError('Git observation refused')
    elif arguments[:2] == ('cat-file', '-s'):
        if re.fullmatch(rb'(0|[1-9][0-9]{0,7})\n', raw) is None or int(raw) > MAX_PROJECT_FILE_BYTES:
            raise ObservationError('Git observation refused')
    elif arguments[:2] == ('cat-file', 'blob'):
        algorithm = hashlib.sha1 if len(arguments[2]) == 40 else hashlib.sha256
        if (len(raw) > MAX_PROJECT_FILE_BYTES or algorithm(
                b'blob ' + str(len(raw)).encode('ascii') + b'\0' + raw).hexdigest() != arguments[2]):
            raise ObservationError('Git observation refused')
    return raw


def _records(raw: bytes) -> tuple[bytes, ...]:
    if raw and (not raw.endswith(b'\0') or b'\0\0' in raw):
        raise ObservationError('Git observation refused')
    return tuple(raw[:-1].split(b'\0')) if raw else ()


def _entries(raw: bytes, *, index: bool) -> dict[str, tuple[str, str]]:
    result = {}
    folded = set()
    for record in _records(raw):
        header, encoded = record.split(b'\t', 1)
        mode, second, third = header.decode('ascii').split(' ')
        blob = second if index else third
        if (mode not in {'100644', '100755'} or _OID.fullmatch(blob) is None
                or (third != '0' if index else second != 'blob')):
            raise ObservationError('Git observation refused')
        path = encoded.decode('utf-8')
        validate_project_relative_path(path)
        if path.casefold() in folded:
            raise ObservationError('Git observation refused')
        folded.add(path.casefold())
        result[path] = mode, blob
        if len(result) > 4096:
            raise ObservationError('Git observation refused')
    return result


def _read_file(root_fd: int, path: str, budget: OperationBudget):
    """No-follow every component; bounded same-descriptor read and metadata."""
    validate_project_relative_path(path)
    fd = os.dup(root_fd)
    try:
        parts = path.split('/')
        for position, part in enumerate(parts):
            budget.charge_filesystem_entry()
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
            if position < len(parts) - 1:
                flags |= os.O_DIRECTORY
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > MAX_PROJECT_FILE_BYTES:
            raise ObservationError('Git observation refused')
        budget.charge_file_read(info.st_size)
        content = bytearray()
        while len(content) <= info.st_size:
            budget.check()
            chunk = os.read(fd, min(65536, info.st_size + 1 - len(content)))
            if not chunk:
                break
            content.extend(chunk)
        identity = custody._object_identity(info)
        if len(content) != info.st_size or custody._object_identity(os.fstat(fd)) != identity:
            raise ObservationError('Git observation refused')
        return identity, bytes(content)
    finally:
        os.close(fd)


def _worktree(fd, entries, budget):
    result = {}
    for path, (_mode, blob) in entries.items():
        try:
            identity, content = _read_file(fd, path, budget)
        except FileNotFoundError:
            result[path] = None
            continue
        algorithm = hashlib.sha1 if len(blob) == 40 else hashlib.sha256
        actual = algorithm(b'blob ' + str(len(content)).encode('ascii') + b'\0' + content).hexdigest()
        result[path] = (identity, '100755' if identity[2] & 0o111 else '100644', actual)
    return result


def _report_target(report, code, *, name, service, host):
    """Validate the complete closed report before selecting any target.

    Invalid authority (including wrong-host records) refuses the observation;
    pending and dirty are observations, not publication permission.
    """
    fields = {'catalog', 'changes', 'designated_host', 'desired_configuration_sha256',
        'name', 'observed_sha256', 'ownership', 'relative_path', 'service_id', 'state'}
    if (type(report) is not dict or set(report) != {'schema_version', 'result', 'projects'}
            or type(report['schema_version']) is not int or report['schema_version'] != 1
            or type(code) is not int or type(report['result']) is not str
            or type(report['projects']) is not list or len(report['projects']) > 256):
        raise ObservationError('Git observation refused')
    names, services, paths = set(), set(), set()
    targets = []
    changed = False
    for record in report['projects']:
        if type(record) is not dict or set(record) != fields:
            raise ObservationError('Git observation refused')
        n = validate_project_name(record['name'])
        s = validate_service_id(record['service_id'])
        h = validate_host_id(record['designated_host'])
        p = validate_canonical_project_path(record['relative_path'], n)
        state = record['state']
        if (type(state) is not str or state not in {'managed', 'modified', 'custom', 'dirty', 'pending'}
                or h != host or n in names or s in services or p in paths):
            raise ObservationError('Git observation refused')
        names.add(n); services.add(s); paths.add(p)
        catalog = record['catalog']
        if catalog is not None:
            if (type(catalog) is not dict or set(catalog) != {'id', 'version', 'digest'}
                    or type(catalog['version']) is not str
                    or re.fullmatch(r'[1-9][0-9]{0,9}', catalog['version']) is None
                    or type(catalog['digest']) is not str or _DIGEST.fullmatch(catalog['digest']) is None):
                raise ObservationError('Git observation refused')
            validate_project_name(catalog['id'])
        if (type(record['ownership']) is not str
                or record['ownership'] != ('catalog-project' if catalog else 'custom-project')
                or state in {'managed', 'modified'} and catalog is None
                or state == 'custom' and catalog is not None):
            raise ObservationError('Git observation refused')
        desired, observed = record['desired_configuration_sha256'], record['observed_sha256']
        if (type(desired) is not str or _DIGEST.fullmatch(desired) is None
                or not (observed is None and state == 'dirty') and (
                    type(observed) is not str or _DIGEST.fullmatch(observed) is None)):
            raise ObservationError('Git observation refused')
        changes = record['changes']
        if type(changes) is not list or len(changes) > 4096:
            raise ObservationError('Git observation refused')
        seen = set()
        for change in changes:
            if (type(change) is not dict or set(change) != {'path', 'status'}
                    or type(change['status']) is not str):
                raise ObservationError('Git observation refused')
            validate_project_relative_path(change['path'])
            if not change['path'].startswith(p + '/'):
                raise ObservationError('Git observation refused')
            if change['status'] not in {'A ', 'AM', 'AD', 'D ', ' M', ' D', 'M ', 'MM', 'MD', '??', '!!', 'R-source', 'R-destination'}:
                raise ObservationError('Git observation refused')
            pair = change['path'], change['status']
            if pair in seen:
                raise ObservationError('Git observation refused')
            seen.add(pair)
        if (state != 'dirty' and (changes or desired != observed)
                or state == 'dirty' and not changes and desired == observed):
            raise ObservationError('Git observation refused')
        changed |= state in {'dirty', 'pending', 'modified'}
        if n == name or s == service or p == f'projects/{name}':
            if (n, s, p) != (name, service, f'projects/{name}'):
                raise ObservationError('Git observation refused')
            targets.append(record)
    if (report['result'], code) != (('modified', 1) if changed else ('clean', 0)) or len(targets) > 1:
        raise ObservationError('Git observation refused')
    return targets[0] if targets else None


def _reduced_limits(value: object) -> OperationLimits:
    """Copy only finite primitive ceilings; never accept caller execution state.

    Deadline, clock, counters and lock are issued privately by OperationBudget.
    Even a frozen limits DTO is read once and copied before later consumers run.
    """
    source = _LIMITS if value is None else value
    if type(source) is not OperationLimits:
        raise ObservationError('Git observation refused')
    fields = tuple(OperationLimits.__dataclass_fields__)
    values = tuple(object.__getattribute__(source, field) for field in fields)
    for field, item in zip(fields, values):
        maximum = getattr(_LIMITS, field)
        if field.endswith('_seconds'):
            if (type(item) not in (int, float) or not 0 < item <= maximum
                    or not math.isfinite(item)):
                raise ObservationError('Git observation refused')
        elif type(item) is not int or not 0 <= item <= maximum:
            raise ObservationError('Git observation refused')
    return OperationLimits(**dict(zip(fields, values)))


def observe_project(*, repository_root: str, catalog_path: str, catalog_source_root: str,
        known_hosts_path: str, transaction_root: str, project_name: str,
        service_id: str, observing_host: str,
        operation_limits: OperationLimits | None = None) -> ProjectObservation:
    """Read authoritative evidence, refusing unavailable/invalid/racing authority.

    transaction_root must be the existing private publication root. Any child is
    pending evidence, even a malformed journal or abandoned private session; this
    observer neither interprets recovery intent nor retires it.
    """
    chains = []
    trees = []
    namespace = None
    try:
        budget = OperationBudget.start(_reduced_limits(operation_limits))
        name = validate_project_name(project_name)
        service = validate_service_id(service_id)
        host = validate_host_id(observing_host)
        repo, sources, transactions = map(_path, (repository_root, catalog_source_root, transaction_root))
        catalog = _path(catalog_path, directory=False)
        hosts = _path(known_hosts_path, directory=False)
        for path in (repo, repo / '.git', sources, transactions):
            chain = custody._PathChainSnapshot.capture(path, budget, directory=True)
            chains.append(chain)
            if not stat.S_ISDIR(os.fstat(chain.descriptors[-1]).st_mode):
                raise ObservationError('Git observation refused')
        repo_fd, git_fd = chains[0].descriptors[-1], chains[1].descriptors[-1]
        private_fd = chains[3].descriptors[-1]
        private_info = os.fstat(private_fd)
        if stat.S_IMODE(private_info.st_mode) != 0o700 or private_info.st_uid != os.geteuid():
            raise ObservationError('Git observation refused')

        def git(arguments):
            # All forms are closed read operations; object IDs/paths are parsed
            # before they become operands. No status, diff-files, config or writes.
            _read_arguments(arguments)
            # The supervisor accounts completed Git work. Refuse before launch
            # as well, so an exhausted call ceiling never executes one extra child.
            budget.check()
            if budget.git_calls >= budget.limits.git_calls:
                raise ObservationError('Git observation refused')
            command = ['/usr/bin/git', '--no-optional-locks', '--no-replace-objects', '--literal-pathspecs',
                f'--git-dir=/proc/self/fd/{git_fd}', f'--work-tree=/proc/self/fd/{repo_fd}',
                '-c', 'core.fsmonitor=false', '-c', 'core.hooksPath=/dev/null',
                '-c', 'core.attributesFile=/dev/null', '-c', 'maintenance.auto=false',
                '-c', 'gc.auto=0', '-c', 'core.filemode=true', '-c', 'core.autocrlf=false',
                '-c', 'credential.helper=', '-c', 'protocol.allow=never',
                '-c', 'log.showSignature=false', '-c', 'gpg.program=/bin/false',
                '-c', 'gpg.openpgp.program=/bin/false', '-c', 'gpg.ssh.program=/bin/false',
                '-c', 'gpg.x509.program=/bin/false', *arguments]
            return _checked_output(arguments, custody._run_git_process(
                command, (repo_fd, git_fd), dict(_ENV), budget))

        def baseline():
            # Shallow boundaries and grafts can manufacture parent/history
            # evidence. Replacement refs are disabled at every Git invocation.
            for rewritten_history in ('shallow', 'info/grafts'):
                try:
                    _read_file(git_fd, rewritten_history, budget)
                except FileNotFoundError:
                    pass
                else:
                    raise ObservationError('Git observation refused')
            head = _oid(git(('rev-parse', '--verify', 'HEAD^{commit}')))
            raw = git(('show', '-s', '--format=%T%n%P', head))
            tree_raw, parent_raw, end = raw.split(b'\n')
            tree = _oid(tree_raw + b'\n')
            parents = tuple(_oid(p + b'\n') for p in parent_raw.split(b' ') if p)
            if end or len(parents) > 16 or any(len(p) != len(head) for p in (tree, *parents)):
                raise ObservationError('Git observation refused')
            index = git(('ls-files', '--stage', '-z'))
            entries = _entries(index, index=True)
            committed = _entries(git(('ls-tree', '-rz', '--full-tree', head)), index=False)
            untracked = git(('ls-files', '--others', '-z'))
            for path in _records(untracked):
                validate_project_relative_path(path.decode('utf-8'))
            physical_index = _read_file(git_fd, 'index', budget)
            return head, tree, parents, index, entries, committed, untracked, physical_index

        before = baseline()
        head, tree, parents, index, entries, committed, untracked, _ = before
        worktree = _worktree(repo_fd, entries, budget)
        namespace = custody._ProjectsNamespace.open(repo, budget)
        # Bind the namespace helper's independent open to our retained ancestry.
        if namespace.repository_identity[:3] != chains[0].root_identity:
            raise ObservationError('Git observation refused')
        for child in namespace.children:
            child_fd = namespace.open_child(child)
            try:
                trees.append(custody._TreeSnapshot.capture(repo / 'projects' / child,
                    root_descriptor=child_fd, operation_budget=budget))
            finally:
                os.close(child_fd)
        authority = ownership.CatalogAuthoritySnapshot.capture(catalog, sources, budget)
        known = ownership.KnownHostsAuthoritySnapshot.capture(hosts, budget)
        # Keep every consulted source snapshot across classification/rendering.
        for entry in authority.catalog.projects:
            trees.append(custody._TreeSnapshot.capture(sources / entry.template_root, operation_budget=budget))
        private = _private_entries(private_fd, budget)
        report, code = ownership.build_report(ownership.GitRepository(repo, repo_fd, git),
            catalog, hosts, host, operation_budget=budget,
            catalog_authority=authority, known_hosts_authority=known)
        target = _report_target(report, code, name=name, service=service, host=host)
        files = []
        prefix = f'projects/{name}/'
        for path, (mode, blob) in committed.items():
            if not path.startswith(prefix):
                continue
            content = git(('cat-file', 'blob', blob))
            if len(content) > MAX_PROJECT_FILE_BYTES:
                raise ObservationError('Git observation refused')
            files.append(ObservedFile(path[len(prefix):], mode, blob, hashlib.sha256(content).hexdigest(), len(content)))
        if len(files) > MAX_PROJECT_FILES or sum(f.size for f in files) > MAX_PROJECT_TOTAL_BYTES:
            raise ObservationError('Git observation refused')
        project_commit = _oid(git(('log', '-1', '--format=%H', head, '--', f'projects/{name}'))) if files else None
        if target is None and (files or name in namespace.children):
            raise ObservationError('Git observation refused')
        # Explicit bounded boundary: content forward/reverse, metadata, namespace,
        # authorities, whole-index/worktree, pinned HEAD and caller-visible roots.
        for snapshot in trees:
            snapshot.revalidate()
        for snapshot in reversed(trees):
            snapshot.revalidate()
        for snapshot in trees:
            snapshot.revalidate_metadata()
        namespace.revalidate()
        if (ownership.CatalogAuthoritySnapshot.capture(catalog, sources, budget) != authority
                or ownership.KnownHostsAuthoritySnapshot.capture(hosts, budget) != known
                or _private_entries(private_fd, budget) != private
                or _worktree(repo_fd, entries, budget) != worktree
                or baseline() != before):
            raise ObservationError('Git observation refused')
        # Git and authority reads above are also race opportunities. Close the
        # filesystem boundary after them; ctime catches same-inode restoration.
        for snapshot in reversed(trees):
            snapshot.revalidate_metadata()
        namespace.revalidate()
        for chain in reversed(chains):
            chain.revalidate(budget)
        budget.check()
        reference = target['catalog'] if target else None
        return ProjectObservation(head, parents, tree, hashlib.sha256(index).hexdigest(),
            entries == committed, not untracked and all(value is not None and
                (value[1], value[2]) == entries[path] for path, value in worktree.items()),
            target['state'] if target else 'absent', bool(private), project_commit,
            tuple(sorted(files, key=lambda f: f.path)),
            (reference['id'], reference['version'], reference['digest']) if reference else None,
            target['desired_configuration_sha256'] if target else None,
            target['observed_sha256'] if target else None,
            chains[0].root_identity, namespace.projects_identity,
            namespace.children.get(name), hashlib.sha256(before[-1][1]).hexdigest())
    except (KeyboardInterrupt, SystemExit):
        raise
    except Exception:
        raise ObservationError('Git observation refused') from None
    finally:
        for snapshot in reversed(trees):
            snapshot.close()
        if namespace is not None:
            namespace.close()
        for chain in reversed(chains):
            chain.close()


def _private_entries(fd, budget):
    with os.scandir(fd) as entries:
        names = custody._bounded_entry_names(entries, local_limit=256, operation_budget=budget)
    return tuple((name, custody._object_identity(os.stat(name, dir_fd=fd, follow_symlinks=False))) for name in names)
