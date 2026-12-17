"""Shared terminal/admin publication operation. Deployment is a separate gate.

Trust local backend configuration, tools and catalog. Public inputs are closed
JSON requests and approvals, never executable paths or credential references.
No live objects or locks survive a human review interval.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile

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


def _runtime_evidence(transport, project, model):
    version = load_bounded_json(transport.read('version'))
    info = load_bounded_json(transport.read('info'))
    compose = transport.read('compose_version').decode().strip()
    if (type(version) is not dict or type(version.get('Server')) is not dict or type(info) is not dict
        or not version['Server'].get('ApiVersion') or info.get('OSType') != 'linux'
        or not re.fullmatch(r'2\.40\.3(?:\+[A-Za-z0-9.~_-]{1,128})?', compose)):
        raise ValidationError('installation: runtime prerequisites refused')
    # All states, not just running. List is ordinary trusted daemon output;
    # unrelated containers are deliberately not inspected or digest-bound.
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
            raise ValidationError('installation: target project conflict')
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
    return {'daemon': 'available', 'compose': compose, 'networks': found,
            'target_containers': [], 'images': 'pinned pulls allowed only by later deployment approval'}


def _storage_evidence(policy, bindings):
    evidence = storage.inspect(policy, bindings)
    paths = []
    for binding, path, observation in evidence.paths:
        exists, chain, mount, filesystem, read_only = observation
        # Shared ancestor ctime changes with unrelated siblings. Final target
        # identity/owner/mode and selected mount remain approval-relevant.
        stable_chain = [list(i[:5]) for i in chain]
        paths.append({'id': binding, 'path': path, 'exists': exists, 'chain': stable_chain,
                      'mount': list(mount), 'filesystem': filesystem, 'read_only': read_only})
    return paths


@contextmanager
def _prepared(raw, config, authority):
    plan = None
    try:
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
                document = {'schema_version': 1, 'result': 'planned', 'stage': 'publish',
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
                    'homarr': {'origin': request.options.homarr_origin, 'board': request.options.homarr_board,
                               'intent': 'deferred; no writes in publication'},
                    'arcane': {'origin': config.arcane_origin, 'project': request.project_name,
                               'host': request.designated_host, 'action': 'admin navigation only; no mutation'},
                    'storage': storage_evidence, 'runtime': runtime,
                    'deployment': 'unimplemented; separate fresh approval required'}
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


def plan(request_json: str | bytes, config: BackendConfig) -> dict:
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
            or approval['stage'] != 'publish'):
            raise ValidationError('installation: approval refused')
        with _authority(config) as authority, _prepared(request_json, config, authority) as prepared:
            document, publication, candidate, request, transport, policy, bindings = prepared
            if approval != {'schema_version': 1, 'stage': 'publish', 'request_id': request.request_id,
                            'request_digest': request.request_sha256, 'plan_digest': document['digest']}:
                raise ValidationError('installation: stale approval')
            # Last relevant observation under the same writer authority.
            model = load_bounded_json(next(i.content for i in candidate.inventory if i.path == 'compose.rendered.json'))
            if (_storage_evidence(policy, bindings) != document['storage'] or
                _runtime_evidence(transport, request.project_name, model) != document['runtime']):
                raise ValidationError('installation: changed prerequisites')
            result = publication.publish(candidate)
            return {'result': 'published', 'commit': result.commit, 'parent': result.parent_commit,
                    'state': result.state, 'project': result.project_name}
    except (ValidationError, pub.PublicationError, pub.ownership.OwnershipError, OSError, ValueError) as error:
        return _failure(error)


def status(request_json: str | bytes, config: BackendConfig) -> dict:
    try:
        with _authority(config), _runtime(config) as transport:
            request, hosts, bindings, rendered, metadata = _selection(request_json, config, transport)
            report, code = pub.ownership.build_report(Path(config.repository_root), Path(config.catalog_path),
                Path(config.known_hosts_path), config.observing_host)
            records = [r for r in report['projects'] if r['name'] == request.project_name]
            if len(records) != 1 or records[0]['state'] != 'managed':
                raise ValidationError('installation: target not published')
            destination = Path(config.repository_root) / 'projects' / request.project_name
            inventory = pub.inventory_project_files(destination)
            if [(i.path, i.executable, i.content) for i in inventory] != [
                    (i.path, i.executable, i.content) for i in rendered.inventory]:
                raise ValidationError('installation: published target mismatch')
            fd = os.open(config.repository_root, pub._OPEN_DIRECTORY)
            try:
                budget = pub.OperationBudget.start(pub.PUBLICATION_OPERATION_LIMITS)
                pub._clean_git_baseline(fd, budget)
                commit = pub._git_text(fd, ('log', '-1', '--format=%H', '--',
                                             'projects/' + request.project_name), budget)
                parent = pub._git_text(fd, ('rev-parse', commit + '^'), budget)
            finally:
                os.close(fd)
            return {'result': 'published', 'commit': commit, 'parent': parent,
                    'state': 'managed', 'project': request.project_name}
    except (ValidationError, pub.PublicationError, pub.ownership.OwnershipError, OSError, ValueError) as error:
        return _failure(error)
