"""Real Git/Compose; synthetic trusted runtime, never a household daemon."""
import hashlib
import importlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
HOST = 'host_' + '1' * 32
SERVICE = 'svc_' + '2' * 32


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()


class InstallOperationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='install-operation-')
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        (self.repo / 'projects').mkdir()
        self.git('init', '-q', '-b', 'main')
        self.git('config', 'user.name', 'Installation fixture')
        self.git('config', 'user.email', 'fixture@example.invalid')
        (self.repo / 'README').write_text('baseline\n')
        self.git('add', 'README')
        self.git('commit', '-qm', 'baseline')
        self.transactions = self.root / 'transactions'
        self.transactions.mkdir(mode=0o700)
        self.catalog_root = self.root / 'catalog'
        shutil.copytree(ROOT / 'catalog/bundled', self.catalog_root)
        source = self.catalog_root / 'projects/audiobookshelf'
        # Disposable reviewed catalog: real ABS source/model; ordinary local
        # archive directories instead of household mountpoints/ownership.
        metadata = json.loads((source / 'project.metadata.json').read_bytes())
        for binding in metadata['installation']['bindings']:
            binding.update(uid=os.getuid(), gid=os.getgid(), mountpoint_required=False)
        (source / 'project.metadata.json').write_bytes(canonical(metadata) + b'\n')
        from catalog.schema import inventory_project_files
        from catalog.publication import canonical_project_digest
        digest = canonical_project_digest((i.path, i.executable, i.content)
                                         for i in inventory_project_files(source))
        catalog_path = self.catalog_root / 'catalog-v1.json'
        catalog = json.loads(catalog_path.read_bytes())
        catalog['projects'][0]['catalog_project_digest'] = digest
        catalog_path.write_bytes(canonical(catalog) + b'\n')
        self.hosts = self.root / 'hosts.json'
        self.hosts.write_bytes(canonical({'schema_version': 1, 'hosts': {HOST: ['audiobookshelf']}}))
        self.paths = self.root / 'selected'
        self.paths.mkdir()
        bindings = []
        for b in metadata['installation']['bindings']:
            path = self.paths / b['id']
            if b['kind'] == 'external':
                path.mkdir(mode=0o750)
            bindings.append({'id': b['id'], 'path': str(path)})
        self.request = dict(schema_version=1, request_id='12345678-1234-4123-8123-123456789012',
            catalog=dict(id='audiobookshelf', version='3', digest=digest),
            project_name='audiobookshelf', service_id=SERVICE, designated_host=HOST,
            bindings=bindings, options=dict(application_origin='https://audiobooks.wildstone.home.arpa',
                timezone='America/Chicago', homarr_origin='https://home.wildstone.home.arpa', homarr_board='family'))
        self.runtime_state = self.root / 'runtime.json'
        self.runtime_state.write_bytes(canonical({'containers': [], 'network': 'a' * 64}))
        self.runtime_log = self.root / 'runtime-calls.jsonl'
        docker = self.root / 'synthetic-docker'
        docker.write_text(f'''#!{sys.executable}
import json, sys
args = sys.argv[5:]
with open({str(self.runtime_log)!r}, 'a') as stream: stream.write(json.dumps(args)+'\\n')
s = json.load(open({str(self.runtime_state)!r}))
if args[0] == 'version': print(json.dumps({{'Server': {{'Version': '29.0.0', 'ApiVersion': '1.52'}}}}))
elif args[0] == 'info': print(json.dumps({{'OSType': 'linux'}}))
elif args[:2] == ['container','ls']:
    for c in s['containers']: print(json.dumps(c))
elif args[:2] == ['network','ls']:
    if s['network']: print(json.dumps({{'ID': s['network'], 'Name': 'wildstone-routing'}}))
else: sys.exit(9)
''')
        docker.chmod(0o700)
        compose = subprocess.check_output(['sh', '-c', 'command -v docker-compose || true'], text=True).strip()
        if not compose:
            compose = '/usr/libexec/docker/cli-plugins/docker-compose'
        self.config_values = dict(repository_root=str(self.repo), catalog_path=str(catalog_path),
            catalog_source_root=str(self.catalog_root), known_hosts_path=str(self.hosts),
            observing_host=HOST, transaction_root=str(self.transactions), scratch_root=str(self.root),
            docker_endpoint='unix:///run/synthetic-never-contacted.sock', docker_executable=str(docker),
            compose_executable=compose, arcane_origin='https://arcane.wildstone.home.arpa')

    def git(self, *args):
        return subprocess.check_output(['git', *args], cwd=self.repo, text=True).strip()

    def module(self):
        try:
            return importlib.import_module('catalog.install_operation')
        except ModuleNotFoundError:
            self.fail('shared executable installation operation is missing')

    def config(self):
        return self.module().BackendConfig(**self.config_values)

    def raw(self):
        return canonical(self.request)

    def approval(self, plan, **changes):
        value = dict(schema_version=1, stage='publish', request_id=self.request['request_id'],
                     request_digest=plan['request_digest'], plan_digest=plan['digest'])
        value.update(changes)
        return canonical(value)

    def cli(self, command, approval=None):
        config_path, request_path = self.root / 'backend.json', self.root / 'request.json'
        config_path.write_bytes(canonical(self.config_values))
        request_path.write_bytes(self.raw())
        config_path.chmod(0o600)
        request_path.chmod(0o600)
        arguments = [sys.executable, '-B', '-m', 'catalog', command,
                     '--backend-config', str(config_path), '--request', str(request_path)]
        if approval is not None:
            approval_path = self.root / 'approval.json'
            approval_path.write_bytes(approval)
            approval_path.chmod(0o600)
            arguments.extend(['--approval', str(approval_path)])
        result = subprocess.run(arguments, cwd=ROOT, capture_output=True, text=True, timeout=90)
        self.assertTrue(result.stdout.strip(), result.stderr)
        return result.returncode, json.loads(result.stdout)

    def test_install_commands_have_help_and_no_execution_without_approval(self):
        for command in ['install-plan', 'install-execute', 'install-status']:
            result = subprocess.run([sys.executable, '-B', '-m', 'catalog', command, '--help'],
                                    cwd=ROOT, capture_output=True, text=True)
            self.assertEqual(0, result.returncode, result.stdout + result.stderr)
            self.assertIn('--backend-config', result.stdout)
        code, result = self.cli('install-execute')
        self.assertEqual(2, code)
        self.assertEqual('refused', result['result'])
        self.assertFalse((self.repo / 'projects/audiobookshelf').exists())
        self.assertFalse(self.runtime_log.exists())

    def test_cli_plan_execute_status_and_deployment_refusal(self):
        code, plan = self.cli('install-plan')
        self.assertEqual(0, code, plan)
        self.assertEqual('planned', plan['result'])
        code, result = self.cli('install-execute', self.approval(plan))
        self.assertEqual(0, code, result)
        self.assertEqual('published', result['result'])
        self.assertEqual((0, result), self.cli('install-status'))
        code, refused = self.cli('install-execute', self.approval(plan, stage='deploy'))
        self.assertEqual(2, code)
        self.assertEqual('refused', refused['result'])
        self.assertEqual(result['commit'], self.git('rev-parse', 'HEAD'))

    def assert_unchanged(self, head):
        self.assertEqual(head, self.git('rev-parse', 'HEAD'))
        self.assertFalse((self.repo / 'projects/audiobookshelf').exists())
        self.assertEqual([], list(self.transactions.iterdir()))
        self.assertEqual(2, len(list(self.paths.iterdir())))

    def test_closed_requests_allowed_bindings_route_and_durable_env_refuse_without_mutation(self):
        import copy
        module = self.module()
        original = copy.deepcopy(self.request)
        head = self.git('rev-parse', 'HEAD')
        variants = []
        for key, value in [('credentials', '/private/token'), ('docker_endpoint', 'unix:///run/x')]:
            request = copy.deepcopy(original)
            request[key] = value
            variants.append(request)
        for field, value in [('arbitrary', 'x'), ('application_origin', 'https://wrong.example'),
                             ('homarr_board', 'two words'), ('homarr_board', 'x${TOKEN}')]:
            request = copy.deepcopy(original)
            request['options'][field] = value
            variants.append(request)
        for binding_change in ['unknown', 'missing', 'symlink']:
            request = copy.deepcopy(original)
            if binding_change == 'unknown': request['bindings'][0]['id'] = 'unknown'
            elif binding_change == 'missing': request['bindings'].pop()
            else:
                alias = self.paths / 'alias'
                alias.symlink_to(self.paths / 'audiobook-archive', target_is_directory=True)
                request['bindings'][0]['path'] = str(alias)
            variants.append(request)
        for request in variants:
            with self.subTest(request=request):
                self.assertEqual('refused', module.plan(canonical(request), self.config())['result'])
                self.assertEqual(head, self.git('rev-parse', 'HEAD'))
                self.assertFalse((self.repo / 'projects/audiobookshelf').exists())
                self.assertEqual([], list(self.transactions.iterdir()))

    def test_stale_git_storage_network_catalog_options_and_approvals_refuse(self):
        import copy
        module = self.module()
        plan = module.plan(self.raw(), self.config())
        self.assertEqual('planned', plan['result'], plan)
        approval = self.approval(plan)
        head = self.git('rev-parse', 'HEAD')
        for overrides in [{'stage': 'deploy'}, {'request_id': 'other'}, {'plan_digest': '0' * 64},
                          {'request_digest': '0' * 64}, {'extra': True}]:
            self.assertEqual('refused', module.execute(self.raw(), self.approval(plan, **overrides), self.config())['result'])
            self.assert_unchanged(head)
        original = copy.deepcopy(self.request)
        self.request['options']['timezone'] = 'Europe/London'
        self.assertEqual('refused', module.execute(self.raw(), approval, self.config())['result'])
        self.request = original
        self.assert_unchanged(head)
        archive = self.paths / 'audiobook-archive'
        archive.chmod(0o700)
        self.assertEqual('refused', module.execute(self.raw(), approval, self.config())['result'])
        archive.chmod(0o750)
        self.assert_unchanged(head)
        state = json.loads(self.runtime_state.read_bytes())
        state['network'] = 'b' * 64
        self.runtime_state.write_bytes(canonical(state))
        self.assertEqual('refused', module.execute(self.raw(), approval, self.config())['result'])
        state['network'] = None
        self.runtime_state.write_bytes(canonical(state))
        self.assertEqual('refused', module.plan(self.raw(), self.config())['result'])
        state['network'] = 'a' * 64
        state['containers'] = [{'Labels': 'com.docker.compose.project=audiobookshelf',
                                'Names': 'stopped-target', 'State': 'exited'}]
        self.runtime_state.write_bytes(canonical(state))
        self.assertEqual('refused', module.execute(self.raw(), approval, self.config())['result'])
        state['containers'] = []
        self.runtime_state.write_bytes(canonical(state))
        self.assert_unchanged(head)
        catalog_file = Path(self.config_values['catalog_path'])
        catalog_bytes = catalog_file.read_bytes()
        document = json.loads(catalog_bytes)
        document['projects'][0]['catalog_project_version'] = '4'
        catalog_file.write_bytes(canonical(document))
        self.assertEqual('refused', module.execute(self.raw(), approval, self.config())['result'])
        catalog_file.write_bytes(catalog_bytes)
        self.assert_unchanged(head)
        self.git('commit', '--allow-empty', '-qm', 'new parent')
        new_head = self.git('rev-parse', 'HEAD')
        self.assertEqual('refused', module.execute(self.raw(), approval, self.config())['result'])
        self.assert_unchanged(new_head)

    def test_unrelated_sibling_and_fleet_churn_do_not_invalidate_digest(self):
        module = self.module()
        plan = module.plan(self.raw(), self.config())
        (self.root / 'unrelated-sibling').mkdir()
        state = json.loads(self.runtime_state.read_bytes())
        state['containers'] = [{'Labels': 'com.docker.compose.project=other', 'Names': 'other-app', 'State': 'restarting'}]
        self.runtime_state.write_bytes(canonical(state))
        self.assertEqual(plan, module.plan(self.raw(), self.config()))
        self.assertEqual('published', module.execute(self.raw(), self.approval(plan), self.config())['result'])

    def test_writer_lock_is_shared_with_standalone_publisher_and_pending_is_preserved(self):
        from catalog import publication
        module = self.module()
        config = self.config()
        with module._authority(config):
            self.assertEqual('refused', module.plan(self.raw(), config)['result'])
            with self.assertRaises(OSError):
                publication._TransactionRoot.open(self.transactions)
        foreign = self.transactions / 'publication-pending'
        foreign.mkdir()
        (foreign / 'journal.json').write_text('preserve evidence')
        before = (foreign / 'journal.json').read_bytes()
        self.assertEqual('recovery_required', module.plan(self.raw(), config)['result'])
        self.assertEqual('recovery_required', module.status(self.raw(), config)['result'])
        self.assertEqual(before, (foreign / 'journal.json').read_bytes())

    def test_ambiguous_publication_preserves_journal_and_never_replays(self):
        from unittest.mock import patch
        from catalog import publication
        module = self.module()
        plan = module.plan(self.raw(), self.config())
        real = publication.Publication
        def interfere(phase, candidate):
            if phase == 'after_commit_before_readback':
                self.git('commit', '--allow-empty', '-qm', 'foreign child')
        with patch.object(publication, 'Publication', lambda: real(_fault_injector=interfere)):
            result = module.execute(self.raw(), self.approval(plan), self.config())
        self.assertEqual('recovery_required', result['result'], result)
        head = self.git('rev-parse', 'HEAD')
        journals = list(self.transactions.glob('*/journal.json'))
        self.assertEqual(1, len(journals))
        evidence = journals[0].read_bytes()
        self.assertEqual('recovery_required', module.status(self.raw(), self.config())['result'])
        self.assertEqual('recovery_required', module.execute(self.raw(), self.approval(plan), self.config())['result'])
        self.assertEqual(head, self.git('rev-parse', 'HEAD'))
        self.assertEqual(evidence, journals[0].read_bytes())
        self.assertEqual(2, len(list(self.paths.iterdir())))

    def test_independent_future_entry_uses_same_public_seam(self):
        from catalog.publication import canonical_project_digest
        from catalog.schema import inventory_project_files
        name = 'future-clock'
        source = self.catalog_root / 'projects' / name
        source.mkdir()
        image = 'alpine@sha256:' + '1' * 64  # synthetic immutable pin; never pulled
        compose = f'''name: {name}
services:
  clock:
    image: {image}
    environment:
      TZ: "${{TZ:-America/Chicago}}"
    expose:
      - "8080"
    volumes:
      - type: bind
        source: "${{STATE_PATH:?required}}"
        target: /state
        bind:
          create_host_path: false
'''
        (source / 'compose.yaml').write_text(compose)
        (source / 'compose.fixture.env').write_text('TZ=America/Chicago\nSTATE_PATH=/srv/wildstone/apps/future-clock/state\n')
        model = json.loads(subprocess.check_output(['docker', 'compose', '--env-file',
            str(source / 'compose.fixture.env'), '-f', str(source / 'compose.yaml'),
            'config', '--format', 'json']))
        model['services']['clock']['volumes'][0]['bind'] = {'create_host_path': False}
        (source / 'compose.rendered.json').write_bytes(canonical(model) + b'\n')
        metadata = dict(schema_version=3, service_id='$SERVICE_ID', project_name=name,
            designated_host='$DESIGNATED_HOST', desired_configuration_sha256='$DESIRED_CONFIGURATION_SHA256',
            catalog=dict(id=name, version='1', digest='$CATALOG_PROJECT_DIGEST'),
            routes=[dict(hostname='clock.example.invalid', target_service='clock', target_port=8080,
                         visibility='household', homarr=dict(label='Clock', visibility='household'))],
            required_mounts=[], persistent_storage=[dict(id='state', kind='bind', role='application-state',
                source='/srv/wildstone/apps/future-clock/state', target='/state', create_host_path=False,
                continuity='backup-restore')],
            installation=dict(bindings=[dict(id='state', target='/state', kind='application-owned',
                read_only=False, create_policy='create-leaf', uid=os.getuid(), gid=os.getgid(), mode='0750',
                mountpoint_required=False, expected_mount_source=None, allowed_filesystems=[], minimum_free_bytes=None)]),
            secret_references=[], health_checks=[dict(service='clock', kind='compose-health')],
            recovery=dict(prerequisites=['configuration', 'secret-custody', 'application-data'],
                          restore_order=['state'], single_writer=True),
            backup=dict(consistency='stop', encryption='required', retention='operator-policy'),
            evidence=dict(service_id='$SERVICE_ID', configuration_commit='0' * 40, latest_restore_evidence=None))
        (source / 'project.metadata.json').write_bytes(canonical(metadata) + b'\n')
        digest = canonical_project_digest((i.path, i.executable, i.content) for i in inventory_project_files(source))
        catalog_file = Path(self.config_values['catalog_path'])
        catalog = json.loads(catalog_file.read_bytes())
        catalog['projects'].append(dict(catalog_project_id=name, catalog_project_version='1',
            catalog_project_digest=digest, template_root='projects/' + name, metadata_template='project.metadata.json'))
        catalog_file.write_bytes(canonical(catalog))
        self.hosts.write_bytes(canonical({'schema_version': 1, 'hosts': {HOST: ['audiobookshelf', name]}}))
        self.request.update(catalog=dict(id=name, version='1', digest=digest), project_name=name,
                            bindings=[dict(id='state', path=str(self.paths / 'future-state'))])
        self.request['options']['application_origin'] = 'https://clock.example.invalid'
        module = self.module()
        plan = module.plan(self.raw(), self.config())
        self.assertEqual('planned', plan['result'], plan)
        result = module.execute(self.raw(), self.approval(plan), self.config())
        self.assertEqual('published', result['result'], result)
        self.assertEqual(result, module.status(self.raw(), self.config()))
        self.assertFalse((self.paths / 'future-state').exists())
        self.assertNotIn('audiobookshelf', (ROOT / 'catalog/install_operation.py').read_text().lower())

    def test_borrowed_lock_remains_held_through_publisher_cleanup_and_lost_response(self):
        from unittest.mock import patch
        from catalog import publication
        module = self.module()
        plan = module.plan(self.raw(), self.config())
        real = publication.Publication
        events = []
        def lost_response():
            events.append('committed')
            with self.assertRaises(OSError):
                publication._TransactionRoot.open(self.transactions)
            raise OSError('synthetic lost response')
        with patch.object(publication, 'Publication', lambda: real(after_commit_hook=lost_response)):
            result = module.execute(self.raw(), self.approval(plan), self.config())
        self.assertEqual(['committed'], events)
        self.assertEqual('published', result['result'], result)
        self.assertEqual(result, module.status(self.raw(), self.config()))
        with module._authority(self.config()):
            pass

    def test_plan_preserves_git_index_bytes_even_without_cached_tree_and_when_dirty(self):
        # Ordinary Git tooling can leave a valid clean index without cache-tree.
        # write-tree would populate it during a nominally read-only plan.
        entry = self.git('ls-files', '--stage') + '\n'
        subprocess.run(['git', 'update-index', '--index-info'], cwd=self.repo,
                       input=entry, text=True, check=True)
        index = self.repo / '.git/index'
        before = index.read_bytes()
        metadata = index.stat()
        self.assertIn(b'\x00-1 0\n', before)
        module = self.module()
        result = module.plan(self.raw(), self.config())
        self.assertEqual('planned', result['result'], result)
        self.assertEqual(before, index.read_bytes())
        self.assertEqual(metadata.st_mtime_ns, index.stat().st_mtime_ns)
        (self.repo / 'README').write_text('staged change\n')
        self.git('add', 'README')
        before = index.read_bytes()
        result = module.plan(self.raw(), self.config())
        self.assertEqual('refused', result['result'])
        self.assertEqual(before, index.read_bytes())
        self.assertEqual([], list(self.transactions.iterdir()))

    def test_unsupported_runtime_report_refuses_instead_of_crashing(self):
        module = self.module()
        head = self.git('rev-parse', 'HEAD')
        state = json.loads(self.runtime_state.read_bytes())
        state['containers'] = [{'Labels': '', 'Names': 7}]
        self.runtime_state.write_bytes(canonical(state))
        self.assertEqual('refused', module.plan(self.raw(), self.config())['result'])
        self.assert_unchanged(head)
        state['containers'] = []
        state['network'] = 7
        self.runtime_state.write_bytes(canonical(state))
        self.assertEqual('refused', module.plan(self.raw(), self.config())['result'])
        self.assert_unchanged(head)

    def test_approval_binds_repository_and_canonical_destination(self):
        from dataclasses import replace
        module = self.module()
        other = self.root / 'other-repository'
        shutil.copytree(self.repo, other)
        config = self.config()
        other_config = replace(config, repository_root=str(other))

        def snapshot(repository):
            return [(str(p.relative_to(repository)), p.stat().st_mode & 0o7777,
                     p.read_bytes() if p.is_file() else None)
                    for p in sorted(repository.rglob('*'))]

        before = snapshot(self.repo), snapshot(other)
        first = module.plan(self.raw(), config)
        second = module.plan(self.raw(), other_config)
        self.assertEqual('planned', first['result'], first)
        self.assertEqual('planned', second['result'], second)
        self.assertEqual(first['git']['parent'], second['git']['parent'])
        approval = self.approval(first)
        refused = module.execute(self.raw(), approval, other_config)
        self.assertEqual('refused', refused['result'], refused)
        self.assertEqual(before, (snapshot(self.repo), snapshot(other)))
        self.assertEqual([], list(self.transactions.iterdir()))
        self.assertEqual(2, len(list(self.paths.iterdir())))
        self.assertNotEqual(first['digest'], second['digest'])
        for reviewed, repository in [(first, self.repo), (second, other)]:
            self.assertEqual(str(repository), reviewed['publication']['repository_root'])
            self.assertEqual(str(repository / 'projects'), reviewed['publication']['namespace'])
            self.assertEqual(str(repository / 'projects/audiobookshelf'), reviewed['publication']['destination'])
        result = module.execute(self.raw(), approval, config)
        self.assertEqual('published', result['result'], result)
        self.assertEqual(result, module.status(self.raw(), config))
        self.assertEqual(before[1], snapshot(other))

    def test_publication_compose_guard_failure_is_closed_recovery_not_traceback(self):
        from unittest.mock import patch
        from catalog import publication
        module = self.module()
        plan = module.plan(self.raw(), self.config())
        self.assertEqual('planned', plan['result'], plan)
        real = publication.Publication
        def fail(name, candidate):
            if name == 'after_preparation_baseline':
                raise publication.compose_bind_guard.GuardError('refused')
        with patch.object(publication, 'Publication', lambda: real(_fault_injector=fail)):
            result = module.execute(self.raw(), self.approval(plan), self.config())
        self.assertEqual('recovery_required', result['result'], result)
        self.assertEqual('unknown', result['state'])
        self.assertIsNone(result['commit'])
        self.assertFalse((self.repo/'projects/audiobookshelf').exists())
        self.assertEqual(2,len(list(self.paths.iterdir())))

    def test_publication_preparation_does_not_expire_final_runtime_readback(self):
        from contextlib import contextmanager
        from unittest.mock import patch
        from catalog import publication
        module = self.module()
        plan = module.plan(self.raw(), self.config())
        self.assertEqual('planned', plan['result'], plan)
        sessions = []
        original_runtime = module._runtime
        original_prepare = publication.Publication.prepare
        @contextmanager
        def runtime(config):
            with original_runtime(config) as session:
                sessions.append(session)
                yield session
        def prepare(publisher, *args, **kwargs):
            candidate = original_prepare(publisher, *args, **kwargs)
            # Real Git/full-model preparation can outlive the independent
            # read-only runtime session. No wall-clock sleep or fake publish.
            sessions[0]._budget.deadline = 0
            return candidate
        with patch.object(module, '_runtime', runtime), patch.object(publication.Publication, 'prepare', prepare):
            result = module.execute(self.raw(), self.approval(plan), self.config())
        self.assertEqual('published', result['result'], result)
        self.assertGreaterEqual(len(sessions), 2)
        self.assertEqual(result, module.status(self.raw(), self.config()))

    def test_selected_abs_plan_explicit_approval_publication_and_status(self):
        module = self.module()
        before = self.git('rev-parse', 'HEAD')
        plan = module.plan(self.raw(), self.config())
        self.assertEqual('planned', plan['result'])
        self.assertEqual('publish', plan['stage'])
        self.assertEqual(before, plan['git']['parent'])
        self.assertEqual(plan, module.plan(self.raw(), self.config()))
        payload = {k: v for k, v in plan.items() if k != 'digest'}
        self.assertEqual(hashlib.sha256(canonical(payload)).hexdigest(), plan['digest'])
        self.assertFalse((self.repo / 'projects/audiobookshelf').exists())
        self.assertEqual([], list(self.transactions.iterdir()))
        self.assertEqual(2, len(list(self.paths.iterdir())))
        result = module.execute(self.raw(), self.approval(plan), self.config())
        self.assertEqual('published', result['result'], result)
        self.assertEqual('managed', result['state'])
        self.assertEqual(before, self.git('rev-parse', result['commit'] + '^'))
        self.assertEqual(result, module.status(self.raw(), self.config()))
        published = self.repo / 'projects/audiobookshelf'
        metadata = json.loads((published / 'project.metadata.json').read_bytes())
        self.assertEqual(str(self.paths / 'config'), metadata['persistent_storage'][0]['source'])
        self.assertEqual(2, len(list(self.paths.iterdir())))
        self.assertEqual([], list(self.transactions.iterdir()))
        calls = [json.loads(x) for x in self.runtime_log.read_text().splitlines()]
        self.assertTrue(all(c[0] in {'version', 'info', 'container', 'network'} for c in calls))
        self.assertTrue(all(c[1] == 'ls' for c in calls if c[0] in {'container', 'network'}))
