"""Shared terminal/admin publication and separately approved deployment.

Trust local backend configuration, tools and catalog. Public inputs are closed
JSON requests and approvals, never executable paths or credential references.
No live objects or locks survive a human review interval.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import stat

from catalog.installation import InstallRequestV1
from catalog import publication as pub, storage_preflight as storage
from catalog.render import RenderBindings, render_catalog_project
from catalog.runtime_transport import BackendConfig as RuntimeConfig, RuntimeTransport
from catalog.schema import (BundledCatalog, CatalogReference, ValidationError,
                            _parse_installation_policy, load_bounded_json)


@dataclass(frozen=True)
class BackendConfig:
    repository_root: str
    catalog_path: str
    catalog_source_root: str
    known_hosts_path: str
    observing_host: str
    transaction_root: str
    scratch_root: str
    docker_endpoint: str
    docker_executable: str
    compose_executable: str
    arcane_origin: str
    install_state_root: str | None = None
    homarr_key_file: str | None = field(default=None, repr=False)
    credential_provider: object = field(default=None, repr=False, compare=False)


def _canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()


def _sha(raw):
    return hashlib.sha256(raw).hexdigest()


def _read(path):
    return pub.ownership._read_bounded_file(Path(path), 1024 * 1024, 'installation: authority refused')


@contextmanager
def _authority(config):
    # Same root lock used by standalone publication and recovery. No extra lock
    # file/session/receipt namespace, and no waiting through human approval.
    root = pub._TransactionRoot.open(pub._canonical_path(Path(config.transaction_root), directory=True))
    try:
        root.revalidate()
        with os.scandir(root.descriptor) as entries:
            pending = next(entries, None)
            if pending is not None:
                raise pub.PublicationRecoveryRequired(pending.name)
        yield root
    finally:
        root.close()


def _selection(raw, config, transport):
    request = InstallRequestV1.from_json(raw)
    if request.designated_host != config.observing_host:
        raise ValidationError('installation: designated host mismatch')
    hosts = pub.ownership._known_hosts(_read(config.known_hosts_path))
    if request.project_name not in hosts.get(config.observing_host, ()):
        raise ValidationError('installation: assignment refused')
    catalog = BundledCatalog.from_json(_read(config.catalog_path), config.catalog_source_root)
    entries = [e for e in catalog.projects if (e.catalog_project_id, e.catalog_project_version,
        e.catalog_project_digest) == (request.catalog.id, request.catalog.version, request.catalog.digest)]
    if len(entries) != 1 or request.project_name != request.catalog.id:
        raise ValidationError('installation: catalog selection refused')
    # Durable nonsecret dotenv values: deliberately narrower than canonical
    # browser strings. Refuse unsupported quoting/interpolation, never repair.
    durable = [b.path for b in request.bindings] + list(request.as_dict()['options'].values())
    if any(re.fullmatch(r'[A-Za-z0-9_./:@+,-]+', v) is None for v in durable):
        raise ValidationError('installation: unsupported durable environment')
    bindings = RenderBindings(request.service_id, request.designated_host,
        tuple((b.id, b.path) for b in request.bindings), request.options.timezone)
    rendered = render_catalog_project(entries[0], bindings,
        Path(config.catalog_source_root) / entries[0].template_root, runtime_transport=transport)
    metadata = load_bounded_json(rendered.file_bytes('project.metadata.json'))
    if (len(metadata['routes']) != 1 or
        request.options.application_origin != 'https://' + metadata['routes'][0]['hostname']):
        raise ValidationError('installation: declared route mismatch')
    if metadata['schema_version'] != 3:
        raise ValidationError('installation: reviewed installation policy required')
    return request, hosts, bindings, rendered, metadata


def _runtime(config):
    return RuntimeTransport(RuntimeConfig(config.docker_endpoint, config.docker_executable,
                                        config.compose_executable, config.scratch_root))


def _runtime_evidence(transport, project, model, *, allow_target=False):
    version = load_bounded_json(transport.read('version'))
    info = load_bounded_json(transport.read('info'))
    compose = transport.read('compose_version').decode().strip()
    if (type(version) is not dict or type(version.get('Server')) is not dict or type(info) is not dict
        or not version['Server'].get('ApiVersion') or info.get('OSType') != 'linux'
        or not re.fullmatch(r'2\.40\.3(?:\+[A-Za-z0-9.~_-]{1,128})?', compose)):
        raise ValidationError('installation: runtime prerequisites refused')
    # All states, not just running. List is ordinary trusted daemon output;
    # unrelated containers are deliberately not inspected or digest-bound.
    targets = []
    for line in transport.read('container_list').splitlines():
        row = load_bounded_json(line)
        if (type(row) is not dict or type(row.get('Labels')) is not str
            or type(row.get('Names')) is not str):
            raise ValidationError('installation: container report refused')
        labels = dict(part.split('=', 1) for part in row['Labels'].split(',') if '=' in part)
        names = row.get('Names', '').split(',')
        if labels.get('com.docker.compose.project') == project or any(
                name == project or name.startswith(project + '-') or name.startswith(project + '_')
                for name in names):
            if not allow_target:
                raise ValidationError('installation: target project conflict')
            if (labels.get('com.docker.compose.project') != project or
                labels.get('com.docker.compose.service') not in model['services'] or
                row.get('State') != 'running' or type(row.get('ID')) is not str or
                not re.fullmatch(r'[0-9a-f]{64}', row['ID'])):
                raise ValidationError('installation: target project conflict')
            targets.append({'id': row['ID'], 'service': labels['com.docker.compose.service']})
    required = sorted({n.get('name', key) for key, n in model.get('networks', {}).items()
                       if n.get('external') is True})
    found = {}
    for line in transport.read('network_list').splitlines():
        row = load_bounded_json(line)
        if type(row) is not dict or type(row.get('Name')) is not str:
            raise ValidationError('installation: network report refused')
        if row.get('Name') in required:
            if (row['Name'] in found or type(row.get('ID')) is not str
                or re.fullmatch(r'[0-9a-f]{64}', row['ID']) is None):
                raise ValidationError('installation: network report refused')
            found[row['Name']] = row['ID']
    if sorted(found) != required:
        raise ValidationError('installation: required external network missing')
    if allow_target and (len(targets) != len(model['services']) or
            {t['service'] for t in targets} != set(model['services'])):
        raise ValidationError('installation: target runtime incomplete')
    return {'daemon': 'available', 'compose': compose, 'networks': found,
            'target_containers': sorted(targets, key=lambda t: t['id']),
            'images': 'pinned pulls allowed only by separate deployment approval'}


def _storage_evidence(policy, bindings):
    evidence = storage.inspect(policy, bindings)
    paths = []
    for binding, path, observation in evidence.paths:
        exists, chain, mount, filesystem, read_only = observation
        # Storage already returns the five stable directory identity fields;
        # copy all of them, including GID, into the unchanged public plan shape.
        stable_chain = [list(identity) for identity in chain]
        paths.append({'id': binding, 'path': path, 'exists': exists, 'chain': stable_chain,
                      'mount': list(mount), 'filesystem': filesystem, 'read_only': read_only})
    return paths


def _validate_storage_targets(request, config):
    # Storage must not include or live under deployment/publication authority.
    # Ordinary canonical path separation only; no filesystem attestation engine.
    directories = [config.repository_root, config.transaction_root, config.catalog_source_root]
    if config.install_state_root is not None: directories.append(config.install_state_root)
    protected = [pub._canonical_path(Path(p), directory=True) for p in directories]
    protected += [pub._canonical_path(Path(p), directory=False)
                  for p in (config.catalog_path, config.known_hosts_path)]
    if any(pub._overlap(Path(binding.path), root)
           for binding in request.bindings for root in protected):
        raise ValidationError('installation: storage overlaps protected authority')


@contextmanager
def _prepared(raw, config, authority):
    plan = None
    try:
        _validate_storage_targets(InstallRequestV1.from_json(raw), config)
        with _runtime(config) as transport:
            request, hosts, bindings, rendered, metadata = _selection(raw, config, transport)
            model = load_bounded_json(rendered.file_bytes('compose.rendered.json'))
            runtime = _runtime_evidence(transport, request.project_name, model)
            policy = _parse_installation_policy(metadata['installation'])
            storage_evidence = _storage_evidence(policy, bindings)
            with tempfile.TemporaryDirectory(prefix='install-source-', dir=config.scratch_root) as scratch:
                source = Path(scratch) / request.project_name
                source.mkdir(mode=0o700)
                for item in rendered.inventory:
                    target = source / item.path
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(item.content)
                    target.chmod(0o750 if item.executable else 0o640)
                allowlist = Path(scratch) / 'allowlist'
                allowlist.write_text(''.join(i.path + '\n' for i in rendered.inventory
                                             if i.path != 'compose.fixture.env'))
                publication = pub.Publication()
                plan = publication.prepare(pub.PublicationRequest(source, request.project_name,
                    request.service_id, hosts, request.designated_host,
                    CatalogReference(request.catalog.id, request.catalog.version, request.catalog.digest),
                    Path(config.catalog_path), Path(config.catalog_source_root), allowlist,
                    Path(config.repository_root), Path(config.transaction_root)), _lock_authority=authority)
                # Milestone one only installs absent targets. Existing managed or
                # modified trees require a later explicit update/adoption flow.
                if plan._destination_snapshot is not None:
                    raise ValidationError('installation: existing target refused')
                document = {'schema_version': request.schema_version, 'result': 'planned', 'stage': 'publish',
                    'request': request.as_dict(), 'request_digest': request.request_sha256,
                    'publication': {'repository_root': str(plan._projects_namespace.repository),
                                    'namespace': str(plan.destination.parent),
                                    'destination': str(plan.destination)},
                    'git': {'parent': plan._prepared_head, 'index_tree': plan._prepared_index_tree,
                            'target': 'absent', 'expected_state': plan.expected_state},
                    'files': [{'path': 'projects/' + request.project_name + '/' + i.path,
                               'content': i.content.decode('utf-8'), 'sha256': _sha(i.content),
                               'mode': format(i.mode, '04o')} for i in plan.inventory],
                    'desired_configuration_sha256': plan.desired_configuration_sha256,
                    'images': {key: value['image'] for key, value in model['services'].items()},
                    'route': metadata['routes'][0], 'backup': metadata['backup'],
                    'recovery': metadata['recovery'], 'restore_evidence': metadata['evidence']['latest_restore_evidence'],
                    'arcane': {'origin': config.arcane_origin, 'project': request.project_name,
                               'host': request.designated_host, 'action': 'admin navigation only; no mutation'},
                    'storage': storage_evidence, 'runtime': runtime,
                    'deployment': 'not performed; separate fresh deploy plan and approval required'}
                if request.schema_version == 1:
                    document['homarr'] = {'origin': request.options.homarr_origin, 'board': request.options.homarr_board,
                                          'intent': 'deferred; no writes in publication'}
                else:
                    document['installation_mode'] = 'basic'
                    document['route'] = {k: v for k, v in document['route'].items() if k != 'homarr'}
                    # Preserve historical catalog artifacts in Git, not optional
                    # navigation fields in the basic DTO. Exact catalog file
                    # hashes/modes remain bound by the reviewed approval.
                    for item in document['files']:
                        item.pop('content')
                document['digest'] = _sha(_canonical(document))
                yield document, publication, plan, request, transport, policy, bindings
    except pub.PublicationRecoveryRequired:
        # Preserve durable evidence but release every retained descriptor and
        # the borrowed lock. Keeping a Python plan alive is not recovery.
        if plan is not None:
            plan._source_snapshot.close()
            plan._candidate_snapshot.close()
            if plan._destination_snapshot is not None:
                plan._destination_snapshot.close()
            plan._projects_namespace.close()
            plan._session._close()
        plan = None
        raise
    finally:
        if plan is not None and not plan._session.root.closed:
            plan.cleanup()


def _failure(error):
    if isinstance(error, pub.PublicationRecoveryRequired):
        return {'result': 'recovery_required', 'state': 'unknown', 'commit': None,
                'recovery_handle': error.recovery_handle}
    return {'result': 'refused', 'state': 'unchanged', 'commit': None,
            'reason': 'installation precondition or approval refused'}


def plan(request_json: str | bytes, config: BackendConfig, *, stage="publish") -> dict:
    if stage == "deploy": return _deploy_plan(request_json, config)
    if stage != "publish": return _failure(ValueError())
    try:
        with _authority(config) as authority, _prepared(request_json, config, authority) as prepared:
            return prepared[0]
    except (ValidationError, pub.PublicationError, pub.ownership.OwnershipError, OSError, ValueError) as error:
        return _failure(error)


def execute(request_json: str | bytes, approval_json: str | bytes, config: BackendConfig) -> dict:
    try:
        approval = load_bounded_json(approval_json)
        if (type(approval) is not dict or set(approval) !=
            {'schema_version', 'stage', 'request_id', 'request_digest', 'plan_digest'}
            or type(approval['schema_version']) is not int or approval['schema_version'] != 1
            or type(approval['stage']) is not str or approval['stage'] not in {'publish', 'deploy'}):
            raise ValidationError('installation: approval refused')
        if approval['stage'] == 'deploy': return _deploy_execute(request_json, approval, config)
        with _authority(config) as authority, _prepared(request_json, config, authority) as prepared:
            document, publication, candidate, request, transport, policy, bindings = prepared
            if approval != {'schema_version': 1, 'stage': 'publish', 'request_id': request.request_id,
                            'request_digest': request.request_sha256, 'plan_digest': document['digest']}:
                raise ValidationError('installation: stale approval')
            # Last relevant observation under the same writer authority.
            model = load_bounded_json(next(i.content for i in candidate.inventory if i.path == 'compose.rendered.json'))
            if _storage_evidence(policy, bindings) != document['storage']:
                raise ValidationError('installation: changed prerequisites')
            # Git/full-model preparation can legitimately outlive the original
            # 30-second read session. Revalidate through a fresh bounded reader
            # under the SAME writer authority, as deployment read-back does.
            with _runtime(config) as readback:
                if _runtime_evidence(readback, request.project_name, model) != document['runtime']:
                    raise ValidationError('installation: changed prerequisites')
            result = publication.publish(candidate)
            return _result(request, {'result': 'published', 'commit': result.commit, 'parent': result.parent_commit,
                    'state': result.state, 'project': result.project_name})
    except pub.compose_bind_guard.GuardError:
        # The inherited publisher can surface a bounded Compose refusal after
        # entering execution. Do not expose a traceback or assert unchanged:
        # retain its existing evidence/cleanup policy for manual review.
        return {'result': 'recovery_required', 'state': 'unknown', 'commit': None,
                'reason': 'publication verification refused; manual review required'}
    except (ValidationError, pub.PublicationError, pub.ownership.OwnershipError, OSError, ValueError) as error:
        return _failure(error)


def _published(config, request, rendered):
    report, code = pub.ownership.build_report(Path(config.repository_root), Path(config.catalog_path),
        Path(config.known_hosts_path), config.observing_host)
    records = [r for r in report['projects'] if r['name'] == request.project_name]
    if len(records) != 1 or records[0]['state'] != 'managed':
        raise ValidationError('installation: target not published')
    repository = pub._canonical_path(Path(config.repository_root), directory=True)
    destination = repository / 'projects' / request.project_name
    inventory = pub.inventory_project_files(destination)
    if [(i.path, i.executable, i.content) for i in inventory] != [
            (i.path, i.executable, i.content) for i in rendered.inventory]:
        raise ValidationError('installation: published target mismatch')
    fd = os.open(repository, pub._OPEN_DIRECTORY)
    try:
        budget = pub.OperationBudget.start(pub.PUBLICATION_OPERATION_LIMITS)
        head, index, clean = pub._clean_git_baseline(fd, budget)
        commit = pub._git_text(fd, ('log', '-1', '--format=%H', '--',
                                     'projects/' + request.project_name), budget)
        parent = pub._git_text(fd, ('rev-parse', commit + '^'), budget)
    finally:
        os.close(fd)
    return (_result(request, {'result': 'published', 'commit': commit, 'parent': parent,
             'state': 'managed', 'project': request.project_name}),
            {'repository_root': str(repository), 'destination': str(destination),
             'commit': commit, 'head': head, 'index_tree': index})


def status(request_json: str | bytes, config: BackendConfig) -> dict:
    try:
        with _authority(config), _runtime(config) as transport:
            return _deployment_status_locked(request_json, config, transport)
    except (ValidationError, pub.PublicationError, pub.ownership.OwnershipError, OSError, ValueError) as error:
        return _failure(error)


_INSTALL_PHASES = {'approved', 'directories', 'configuration', 'compose', 'homarr', 'verification', 'complete'}
_BASIC_INSTALL_PHASES = (_INSTALL_PHASES - {'homarr', 'complete'}) | {'basic_ready'}


def _result(request, value, metadata=None, private_access=None):
    if request.schema_version == 2:
        value = dict(value, schema_version=2, installation_mode='basic')
        if value['result'] == 'complete':
            kinds = {b['id']: b['kind'] for b in metadata['installation']['bindings']}
            value['handoff'] = {
                'url': request.options.application_origin, 'url_status': 'unverified',
                'manual_setup': 'pending',
                'instructions': 'Use the current private-access instructions when available; planned HTTPS remains unverified. Accounts and integrations are manual.',
                'private_access': private_access,
                'backup_roots': [b.path for b in request.bindings if kinds[b.id] == 'application-owned'],
                'external_media': [b.path for b in request.bindings if kinds[b.id] == 'external'],
                'recovery': 'incomplete; off-host backup and tested restore are operator work'}
    return value


def _receipt_path(config, request):
    root = pub._canonical_path(Path(config.install_state_root), directory=True)
    info = root.lstat()
    if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise ValidationError('installation: private install state root refused')
    protected = [Path(config.repository_root), Path(config.transaction_root)] + [Path(b.path) for b in request.bindings]
    if any(root == p or root in p.parents or p in root.parents for p in protected):
        raise ValidationError('installation: overlapping install state root refused')
    name = _sha(_canonical([config.repository_root, request.designated_host, request.project_name]))
    return root / (name + '.json')


def _has_install_evidence(config, request):
    if config.install_state_root is None: return False
    path = _receipt_path(config, request)
    return any(p.exists() or p.is_symlink() for p in (path, path.with_suffix('.new')))


def _read_install_receipt(config, request):
    if config.install_state_root is None: return None
    path = _receipt_path(config, request)
    if path.with_suffix('.new').exists() or path.with_suffix('.new').is_symlink():
        raise ValidationError('installation: incomplete receipt write')
    if not path.exists() and not path.is_symlink(): return None
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o600):
        raise ValidationError('installation: receipt refused')
    value = load_bounded_json(_read(path))
    if (type(value) is not dict or set(value) !=
            {'schema_version', 'request_digest', 'publication', 'plan_digest', 'phase'}
            or type(value['schema_version']) is not int or value['schema_version'] != request.schema_version
            or type(value['phase']) is not str or value['phase'] not in
                (_INSTALL_PHASES if request.schema_version == 1 else _BASIC_INSTALL_PHASES)
            or type(value['publication']) is not dict
            or set(value['publication']) != {'repository_root', 'destination', 'commit', 'head', 'index_tree'}
            or any(type(v) is not str for v in value['publication'].values())
            or any(type(value[k]) is not str or re.fullmatch(r'[0-9a-f]{64}', value[k]) is None
                   for k in ('request_digest', 'plan_digest'))):
        raise ValidationError('installation: receipt refused')
    return value


def _write_install_receipt(config, request, receipt):
    # Small durable stage marker, not a second transaction engine. Never holds
    # publisher session names. Preserve interrupted .new files for manual review.
    path = _receipt_path(config, request)
    temporary = path.with_suffix('.new')
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        raw = _canonical(receipt) + b'\n'
        if os.write(fd, raw) != len(raw): raise OSError('receipt write failed')
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(temporary, path)
    fd = os.open(path.parent, pub._OPEN_DIRECTORY)
    try: os.fsync(fd)
    finally: os.close(fd)


def _match_receipt(receipt, request, identity):
    # An unrelated later Git commit does not erase a deployed publication fact.
    # Deployment approvals still bind exact HEAD/index; status binds target commit.
    if (receipt['request_digest'] != request.request_sha256 or
        any(receipt['publication'].get(k) != identity[k] for k in ('repository_root', 'destination', 'commit'))):
        raise ValidationError('installation: receipt intent differs')


def _verify_complete(config, request, rendered, metadata, bindings, transport):
    from catalog.application_adapters import Adapter
    model = load_bounded_json(rendered.file_bytes('compose.rendered.json'))
    _storage_evidence(_parse_installation_policy(metadata['installation']), bindings)
    runtime = _runtime_evidence(transport, request.project_name, model, allow_target=True)
    adapter = Adapter(request.catalog.id, config, request, model, transport)
    adapter.verify()
    return adapter.private_access(runtime) if request.schema_version == 2 else None


def _deployment_document(config, transport, selection, publication):
    from catalog.application_adapters import Adapter
    request, hosts, bindings, rendered, metadata = selection
    published, identity = publication
    _validate_storage_targets(request, config)
    if config.install_state_root is None:
        raise ValidationError('installation: install state root required')
    _receipt_path(config, request)
    receipt = _read_install_receipt(config, request)
    if receipt is not None:
        raise ValidationError('installation: prior deployment requires status or manual recovery')
    model = load_bounded_json(rendered.file_bytes('compose.rendered.json'))
    runtime = _runtime_evidence(transport, request.project_name, model)
    policy = _parse_installation_policy(metadata['installation'])
    paths = _storage_evidence(policy, bindings)
    adapter = Adapter(request.catalog.id, config, request, model, transport)
    effects = adapter.review()
    document = {'schema_version': request.schema_version, 'result': 'planned', 'stage': 'deploy',
        'request': request.as_dict(), 'request_digest': request.request_sha256,
        'publication': identity, 'desired_configuration_sha256': metadata['desired_configuration_sha256'],
        'model_sha256': _sha(rendered.file_bytes('compose.rendered.json')),
        'images': {key: value['image'] for key, value in model['services'].items()},
        'storage': paths, 'directories': [dict(p,
            action='retain' if p['exists'] else 'create-reviewed-leaf',
            uid=rule.uid, gid=rule.gid, mode=rule.mode, kind=rule.kind,
            create_policy=rule.create_policy)
            for p in paths for rule in policy.bindings if rule.id == p['id']],
        'runtime': runtime, 'application': effects, 'route': metadata['routes'][0],
        'backup': metadata['backup'], 'recovery': metadata['recovery'],
        'restore_evidence': metadata['evidence']['latest_restore_evidence'],
        'arcane': {'origin': config.arcane_origin, 'project': request.project_name,
                   'host': request.designated_host, 'action': 'admin navigation only; no mutation'}}
    if request.schema_version == 1:
        document['homarr'] = {'origin': request.options.homarr_origin, 'board': request.options.homarr_board}
    else:
        document['installation_mode'] = 'basic'
        document['route'] = {k: v for k, v in document['route'].items() if k != 'homarr'}
    document['digest'] = _sha(_canonical(document))
    return document, published, request, adapter, policy, bindings, rendered


def _deploy_plan(raw, config):
    published = None
    try:
        with _authority(config), _runtime(config) as transport:
            selection = _selection(raw, config, transport)
            request = selection[0]
            publication = _published(config, request, selection[3])
            published = publication[0]
            if _has_install_evidence(config, request):
                return _deployment_status_locked(raw, config, transport)
            return _deployment_document(config, transport, selection, publication)[0]
    except (ValidationError, pub.PublicationError, pub.ownership.OwnershipError, OSError, ValueError) as error:
        if published is not None: return dict(published, result='refused', published=True)
        return _failure(error)


def _deployment_status_locked(raw, config, transport, approval=None):
    request, hosts, bindings, rendered, metadata = _selection(raw, config, transport)
    published, identity = _published(config, request, rendered)
    try:
        _validate_storage_targets(request, config)
        receipt = _read_install_receipt(config, request)
        if receipt is None: return published
        _match_receipt(receipt, request, identity)
        if approval is not None and (approval['plan_digest'] != receipt['plan_digest'] or
                approval['request_digest'] != request.request_sha256 or approval['request_id'] != request.request_id):
            return dict(published, result='refused', published=True)
        if receipt['phase'] != ('complete' if request.schema_version == 1 else 'basic_ready'):
            return dict(published, result='recovery_required', published=True, install_phase=receipt['phase'])
        access = _verify_complete(config, request, rendered, metadata, bindings, transport)
        return _result(request, dict(published, result='complete', published=True, install_phase=receipt['phase']), metadata, access)
    except (ValidationError, pub.PublicationError, pub.ownership.OwnershipError, OSError, ValueError):
        return dict(published, result='recovery_required', published=True, install_phase='unknown')


def _deploy_execute(raw, approval, config):
    published = None
    started = False
    try:
        with _authority(config), _runtime(config) as transport:
            selection = _selection(raw, config, transport)
            request = selection[0]
            publication = _published(config, request, selection[3])
            published = publication[0]
            if _has_install_evidence(config, request):
                return _deployment_status_locked(raw, config, transport, approval)
            document, published, request, adapter, policy, bindings, rendered = _deployment_document(
                config, transport, selection, publication)
            if approval != {'schema_version': 1, 'stage': 'deploy', 'request_id': request.request_id,
                    'request_digest': request.request_sha256, 'plan_digest': document['digest']}:
                return dict(published, result='refused', published=True)
            # Recheck under the SAME publisher authority immediately before effects.
            if (_storage_evidence(policy, bindings) != document['storage'] or
                _runtime_evidence(transport, request.project_name,
                    load_bounded_json(rendered.file_bytes('compose.rendered.json'))) != document['runtime'] or
                _published(config, request, rendered)[1] != document['publication'] or
                adapter.review() != document['application']):
                return dict(published, result='refused', published=True)
            receipt = {'schema_version': request.schema_version, 'phase': 'approved', 'request_digest': request.request_sha256,
                       'publication': document['publication'], 'plan_digest': document['digest']}
            started = True
            def checkpoint(phase):
                receipt['phase'] = phase
                _write_install_receipt(config, request, receipt)
            checkpoint('approved')
            adapter.deploy(checkpoint)
            _storage_evidence(policy, bindings)
            # The approved --wait may take 180s; its bounded action timeout
            # must not consume a read-only transport's independent 30s budget.
            # Keep writer authority held, but issue fresh bounded read-back.
            with _runtime(config) as readback:
                final_runtime = _runtime_evidence(readback, request.project_name,
                    load_bounded_json(rendered.file_bytes('compose.rendered.json')), allow_target=True)
                # Reuse this final reader/observation, not the pre-deploy session.
                access = adapter.private_access(final_runtime, readback) if request.schema_version == 2 else None
            if final_runtime['networks'] != document['runtime']['networks']:
                raise ValidationError('installation: routing network changed during deployment')
            _published(config, request, rendered)
            checkpoint('complete' if request.schema_version == 1 else 'basic_ready')
            # Exact durable marker read-back; all external app writes were read
            # back by the adapter before marking complete.
            if _read_install_receipt(config, request) != receipt: raise ValueError('receipt read-back differs')
            return _result(request, dict(published, result='complete', published=True, install_phase=receipt['phase']), selection[4], access)
    except BaseException as error:
        if not isinstance(error, Exception): raise
        if published is not None:
            return dict(published, result='recovery_required' if started else 'refused', published=True,
                        install_phase='unknown' if started else 'not_started')
        return _failure(error)
