"""Disposable Git, real Compose render, labelled synthetic runtime + local Homarr.

Never uses a live Docker daemon. Public CLI subprocesses use the production seams.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest

from catalog.tests import test_install_operation as publication_fixture
from catalog.tests.test_install_operation import canonical, ROOT
from catalog.tests.test_audiobookshelf_installer import HomarrFixture, TEST_API_KEY


class DeploymentTests(unittest.TestCase):
    setUp = publication_fixture.InstallOperationTests.setUp
    git = publication_fixture.InstallOperationTests.git
    module = publication_fixture.InstallOperationTests.module
    config = publication_fixture.InstallOperationTests.config
    raw = publication_fixture.InstallOperationTests.raw
    approval = publication_fixture.InstallOperationTests.approval

    def fixture(self):
        self.homarr = HomarrFixture()
        self.homarr.__enter__()
        self.addCleanup(lambda: self.homarr.__exit__())
        self.request['options'].update(homarr_origin=self.homarr.url, homarr_board='Home')
        state_root = self.root / 'install-state'
        state_root.mkdir(mode=0o700)
        key = self.root / 'server-key'
        key.write_text(TEST_API_KEY + '\n'); key.chmod(0o600)
        self.config_values.update(install_state_root=str(state_root), homarr_key_file=str(key))
        self.compose_log = self.root / 'compose-calls.jsonl'
        real_compose = self.config_values['compose_executable']
        compose = self.root / 'synthetic-compose'
        compose.write_text(f'''#!{sys.executable}
import json, subprocess, sys
from pathlib import Path
args=sys.argv[1:]
with open({str(self.compose_log)!r}, 'a') as f: f.write(json.dumps(args)+'\\n')
state=Path({str(self.runtime_state)!r})
s=json.loads(state.read_text())
if 'up' in args:
    model=json.loads(subprocess.check_output([{real_compose!r}, *args[:args.index('up')], 'config', '--format', 'json']))
    s['model']=model
    s['containers']=[{{'ID':'c'*64,'Names':'audiobookshelf-audiobookshelf-1','Labels':'com.docker.compose.project=audiobookshelf,com.docker.compose.service=audiobookshelf','State':'running'}}]
    state.write_text(json.dumps(s))
    sys.exit(s.get('up_exit', 0))
elif 'ps' in args: print('c'*64 if s['containers'] else '')
else: sys.exit(subprocess.call([{real_compose!r}, *args], pass_fds=tuple(int(a.rsplit('/',1)[1]) for a in args if a.startswith('/proc/self/fd/'))))
''')
        compose.chmod(0o700)
        self.config_values['compose_executable'] = str(compose)
        docker = Path(self.config_values['docker_executable'])
        docker.write_text(f'''#!{sys.executable}
import json, sys
args=sys.argv[5:]
with open({str(self.runtime_log)!r}, 'a') as f: f.write(json.dumps(args)+'\\n')
s=json.load(open({str(self.runtime_state)!r}))
if args[0]=='version': print(json.dumps({{'Server':{{'Version':'29.0.0','ApiVersion':'1.52'}}}}))
elif args[0]=='info': print(json.dumps({{'OSType':'linux'}}))
elif args[:2]==['container','ls']:
    for c in s['containers']: print(json.dumps(c))
elif args[:2]==['network','ls']:
    if s['network']: print(json.dumps({{'ID':s['network'],'Name':'wildstone-routing'}}))
elif args[:2]==['network','inspect']:
    if not s['network']: sys.exit(1)
    print(json.dumps([{{'Id':s['network'],'Name':'wildstone-routing', **s.get('network_access', {{}})}}]))
elif args[0]=='inspect' or args[:2]==['container','inspect']:
    m=s['model']['services']['audiobookshelf']
    print(json.dumps([{{'Id':'c'*64,'Config':{{'Image':m['image'],'Labels':{{'com.docker.compose.project':'audiobookshelf','com.docker.compose.service':'audiobookshelf'}}}},'State':{{'Status':s.get('status','running'),'Health':{{'Status':s.get('health','healthy')}}}},'Mounts':[{{'Type':v['type'],'Source':v['source'],'Destination':v['target'],'RW':not v.get('read_only',False)}} for v in m['volumes']], **s.get('access', {{}})}}]))
else: sys.exit(9)
''')

    def cli(self, command, approval=None, stage=None):
        config_path, request_path = self.root / 'backend.json', self.root / 'request.json'
        config_path.write_bytes(canonical(self.config_values)); config_path.chmod(0o600)
        request_path.write_bytes(self.raw()); request_path.chmod(0o600)
        args = [sys.executable, '-B', '-m', 'catalog', command,
                '--backend-config', str(config_path), '--request', str(request_path)]
        if stage: args.extend(['--stage', stage])
        if approval:
            path = self.root / 'approval.json'; path.write_bytes(approval); path.chmod(0o600)
            args.extend(['--approval', str(path)])
        result = subprocess.run(args, cwd=ROOT, capture_output=True, text=True, timeout=90)
        self.assertTrue(result.stdout.strip(), result.stderr)
        self.assertNotIn(TEST_API_KEY, result.stdout + result.stderr)
        self.assertNotIn(self.config_values.get('homarr_key_file', 'NEVER'), result.stdout + result.stderr)
        return result.returncode, json.loads(result.stdout)

    def publish(self):
        code, plan = self.cli('install-plan')
        self.assertEqual(0, code, plan)
        code, result = self.cli('install-execute', self.approval(plan))
        self.assertEqual(0, code, result)
        self.assertEqual('published', result['result'])
        self.assertEqual([], self.homarr.posts)
        self.assertEqual(2, len(list(self.paths.iterdir())))
        return result

    def private_access_fixture(self, address='172.30.0.5'):
        state = json.loads(self.runtime_state.read_bytes())
        state['access'] = {
            'HostConfig': {'PortBindings': {}},
            'NetworkSettings': {'Ports': {'80/tcp': None}, 'Networks': {
                'wildstone-routing': {'NetworkID': state['network'], 'IPAddress': address}}}}
        state['network_access'] = {'Driver': 'bridge', 'IPAM': {'Config': [{'Subnet': '172.30.0.0/24'}]},
            'Containers': {'c' * 64: {'IPv4Address': address + '/24'}}}
        self.runtime_state.write_bytes(canonical(state))

    def test_v2_private_access_is_fresh_nonsecret_and_separate_from_runtime_readiness(self):
        from unittest.mock import patch
        self.fixture()
        self.request['schema_version'] = 2
        self.request['options'] = {k: self.request['options'][k] for k in ('application_origin', 'timezone')}
        self.config_values.pop('homarr_key_file')
        self.private_access_fixture()
        module, config = self.module(), self.config()
        publish = module.plan(self.raw(), config)
        self.assertEqual('published', module.execute(self.raw(), self.approval(publish), config)['result'])
        deploy = module.plan(self.raw(), config, stage='deploy')
        self.assertNotIn('172.30.0.5', canonical(deploy).decode())
        approval = self.approval(deploy, stage='deploy')
        with patch('catalog.application_adapters._probe_abs_status', create=True, return_value=None) as probe:
            complete = module.execute(self.raw(), approval, config)
            self.assertEqual('complete', complete['result'], complete)
            access = complete['handoff']['private_access']
            self.assertEqual('available', access['status'])
            self.assertEqual({'address': '172.30.0.5', 'port': 80, 'network': 'wildstone-routing'}, access['host_endpoint'])
            self.assertEqual('http://127.0.0.1:18765', access['local_url'])
            self.assertEqual('ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:18765:172.30.0.5:80 SSH_USER@SSH_HOST', access['tunnel_command'])
            self.assertFalse(access['operator_handoff_usable'])
            self.assertEqual('unverified', access['ssh_forward_status'])
            self.assertEqual('unverified', complete['handoff']['url_status'])
            probe.assert_called_once_with('172.30.0.5')
            receipt = next((self.root / 'install-state').glob('*.json'))
            before = receipt.read_bytes()
            receipt_info = receipt.stat()
            self.private_access_fixture('172.30.0.6')
            fresh = module.status(self.raw(), config)
            self.assertEqual('172.30.0.6', fresh['handoff']['private_access']['host_endpoint']['address'])
            self.assertEqual(fresh, module.execute(self.raw(), approval, config))
            probe.side_effect = TimeoutError('REPLACED-private-native-detail')
            unavailable = module.status(self.raw(), config)
            self.assertEqual('complete', unavailable['result'], unavailable)
            self.assertEqual('basic_ready', unavailable['install_phase'])
            self.assertEqual('unavailable', unavailable['handoff']['private_access']['status'])
            self.assertNotIn('host_endpoint', unavailable['handoff']['private_access'])
            self.assertNotIn('REPLACED-private-native-detail', canonical(unavailable).decode())
            self.assertEqual(unavailable, module.execute(self.raw(), approval, config))
            self.assertEqual(before, receipt.read_bytes())
            after = receipt.stat()
            self.assertEqual((receipt_info.st_ino, receipt_info.st_mtime_ns, receipt_info.st_ctime_ns),
                             (after.st_ino, after.st_mtime_ns, after.st_ctime_ns))
            self.assertNotIn(b'172.30.0.', before)
            self.assertEqual(1, sum('up' in json.loads(line) for line in self.compose_log.read_text().splitlines()))
            self.assertEqual([], self.homarr.posts)

    def test_v2_native_probe_failure_on_completion_keeps_verified_basic_ready(self):
        from unittest.mock import patch
        self.fixture()
        self.request['schema_version'] = 2
        self.request['options'] = {k: self.request['options'][k] for k in ('application_origin', 'timezone')}
        self.config_values.pop('homarr_key_file')
        self.private_access_fixture()
        module, config = self.module(), self.config()
        publish = module.plan(self.raw(), config)
        self.assertEqual('published', module.execute(self.raw(), self.approval(publish), config)['result'])
        deploy = module.plan(self.raw(), config, stage='deploy')
        with patch('catalog.application_adapters._probe_abs_status', side_effect=TimeoutError('REPLACED-private')):
            result = module.execute(self.raw(), self.approval(deploy, stage='deploy'), config)
        self.assertEqual('complete', result['result'], result)
        self.assertEqual('basic_ready', result['install_phase'])
        self.assertEqual('unavailable', result['handoff']['private_access']['status'])
        self.assertNotIn('REPLACED-private', canonical(result).decode())
        receipt = json.loads(next((self.root / 'install-state').glob('*.json')).read_bytes())
        self.assertEqual('basic_ready', receipt['phase'])
        self.assertEqual(1, sum('up' in json.loads(line) for line in self.compose_log.read_text().splitlines()))
        self.assertEqual([], self.homarr.posts)

    def test_v2_basic_publication_deployment_fresh_status_and_duplicate_without_hub(self):
        from dataclasses import replace
        from unittest.mock import patch
        from catalog.application_adapters import _module
        self.fixture()
        self.request['schema_version'] = 2
        self.request['options'] = {key: self.request['options'][key]
                                   for key in ('application_origin', 'timezone')}
        # Neither an absent server-side key nor an unusable provider may matter.
        Path(self.config_values.pop('homarr_key_file')).unlink()
        module = self.module()
        adapter = _module('audiobookshelf')
        def forbidden():
            self.fail('basic installation read dashboard credentials')
        config = replace(self.config(), credential_provider=forbidden)
        with patch.object(adapter, '_homarr_request', side_effect=AssertionError('dashboard HTTP forbidden')) as http:
            publish_plan = module.plan(self.raw(), config)
            self.assertEqual('planned', publish_plan['result'], publish_plan)
            self.assertNotIn('homarr', canonical(publish_plan).decode().lower())
            self.assertEqual(2, publish_plan['schema_version'])
            self.assertEqual('basic', publish_plan['installation_mode'])
            published = module.execute(self.raw(), self.approval(publish_plan), config)
            self.assertEqual('published', published['result'], published)
            self.assertEqual('published', module.status(self.raw(), config)['result'])
            plan = module.plan(self.raw(), config, stage='deploy')
            self.assertEqual('planned', plan['result'], plan)
            self.assertNotIn('homarr', canonical(plan).decode().lower())
            self.assertEqual('basic', plan['installation_mode'])
            self.assertEqual([], list((self.root / 'install-state').iterdir()))
            self.assertEqual(2, len(list(self.paths.iterdir())))
            # Publishing approval must never acquire deployment authority.
            self.assertEqual('refused', module.execute(self.raw(), self.approval(publish_plan, stage='deploy'), config)['result'])
            approval = self.approval(plan, stage='deploy')
            result = module.execute(self.raw(), approval, config)
            self.assertEqual('complete', result['result'], result)
            self.assertEqual(2, result['schema_version'])
            self.assertEqual('basic', result['installation_mode'])
            self.assertEqual('pending', result['handoff']['manual_setup'])
            self.assertEqual('unverified', result['handoff']['url_status'])
            # Historical synthetic inspect fixtures omit network IP authority;
            # basic health must never invent a successful access handoff.
            self.assertEqual('unavailable', result['handoff']['private_access']['status'])
            self.assertNotIn('host_endpoint', result['handoff']['private_access'])
            self.assertFalse(result['handoff']['private_access']['operator_handoff_usable'])
            self.assertEqual(self.request['options']['application_origin'], result['handoff']['url'])
            self.assertEqual(4, len(result['handoff']['backup_roots']))
            self.assertEqual(2, len(result['handoff']['external_media']))
            code, fresh = self.cli('install-status')
            self.assertEqual((0, result), (code, fresh))
            def effects():
                calls = [json.loads(line) for line in self.compose_log.read_text().splitlines()]
                return ([args for args in calls if any(action in args for action in
                         ('up', 'down', 'pull', 'create', 'rm', 'start', 'stop', 'restart'))],
                        self.runtime_state.read_bytes())
            before = effects()
            self.assertEqual(result, module.execute(self.raw(), approval, config))
            self.assertEqual(result, module.plan(self.raw(), config, stage='deploy'))
            self.assertEqual((0, result), self.cli('install-execute', approval))
            self.assertEqual((0, result), self.cli('install-plan', stage='deploy'))
            self.assertEqual(before, effects())
            state_bytes = self.runtime_state.read_bytes()
            state = json.loads(state_bytes)
            state['health'] = 'unhealthy'
            self.runtime_state.write_bytes(canonical(state))
            self.assertEqual('recovery_required', module.status(self.raw(), config)['result'])
            self.assertEqual('recovery_required', module.execute(self.raw(), approval, config)['result'])
            self.runtime_state.write_bytes(state_bytes)
            self.assertEqual(result, module.status(self.raw(), config))
            http.assert_not_called()
        self.assertEqual([], self.homarr.posts)
        env = (self.paths / 'config/.wildstone-audiobookshelf.env').read_bytes()
        self.assertNotIn(b'HOMARR', env)
        self.assertIn(b'WILDSTONE_SCHEMA_VERSION=2\n', env)
        receipt = json.loads(next((self.root / 'install-state').glob('*.json')).read_bytes())
        self.assertEqual(2, receipt['schema_version'])
        self.assertEqual('basic_ready', receipt['phase'])
        # A formerly complete v1 receipt cannot be relabeled as basic readiness.
        path = next((self.root / 'install-state').glob('*.json'))
        receipt.update(schema_version=1, phase='complete')
        path.write_bytes(canonical(receipt))
        self.assertEqual('recovery_required', module.status(self.raw(), config)['result'])
        self.assertEqual(before, effects())

    def test_v2_basic_stale_approval_and_interrupted_receipt_never_replay(self):
        self.fixture()
        self.request['schema_version'] = 2
        self.request['options'] = {key: self.request['options'][key]
                                   for key in ('application_origin', 'timezone')}
        self.config_values.pop('homarr_key_file')
        published = self.publish()
        module, config = self.module(), self.config()
        plan = module.plan(self.raw(), config, stage='deploy')
        self.assertEqual('planned', plan['result'], plan)
        approval = self.approval(plan, stage='deploy')
        state_bytes = self.runtime_state.read_bytes()
        state = json.loads(state_bytes)
        state['network'] = 'e' * 64
        self.runtime_state.write_bytes(canonical(state))
        self.assertEqual('refused', module.execute(self.raw(), approval, config)['result'])
        self.assertEqual(2, len(list(self.paths.iterdir())))
        self.assertEqual([], list((self.root / 'install-state').iterdir()))
        self.runtime_state.write_bytes(state_bytes)
        receipt = dict(schema_version=2, phase='configuration', request_digest=plan['request_digest'],
                       publication=plan['publication'], plan_digest=plan['digest'])
        module._write_install_receipt(config, module.InstallRequestV1.from_json(self.raw()), receipt)
        path = next((self.root / 'install-state').glob('*.json'))
        evidence = path.read_bytes()
        for operation in (lambda: module.status(self.raw(), config),
                          lambda: module.execute(self.raw(), approval, config),
                          lambda: module.plan(self.raw(), config, stage='deploy')):
            result = operation()
            self.assertEqual('recovery_required', result['result'], result)
            self.assertEqual(published['commit'], result['commit'])
            self.assertEqual(2, result['schema_version'])
            self.assertEqual('configuration', result['install_phase'])
            self.assertEqual(evidence, path.read_bytes())
            self.assertEqual(2, len(list(self.paths.iterdir())))
        self.assertEqual(state_bytes, self.runtime_state.read_bytes())
        self.assertFalse(any('up' in json.loads(line) for line in self.compose_log.read_text().splitlines()))
        self.assertEqual([], self.homarr.posts)

    def test_v2_basic_refuses_legacy_application_config_without_repair(self):
        from catalog.application_adapters import _module
        self.fixture()
        legacy_options = dict(self.request['options'])
        self.request['schema_version'] = 2
        self.request['options'] = {key: self.request['options'][key]
                                   for key in ('application_origin', 'timezone')}
        self.config_values.pop('homarr_key_file')
        self.publish()
        installer = _module('audiobookshelf')
        project = self.repo / 'projects/audiobookshelf'
        model = json.loads((project / 'compose.rendered.json').read_bytes())
        old = installer.PublishedAdapter(project, {b['id']: b['path'] for b in self.request['bindings']},
            legacy_options, self.request['designated_host'], model, [], '/unused', {}, lambda: TEST_API_KEY)
        config_root = self.paths / 'config'
        config_root.mkdir(mode=0o750)
        config_file = config_root / installer.INSTALL_CONFIG
        content = installer.installer_config_bytes(old.inputs)
        config_file.write_bytes(content)
        config_file.chmod(0o640)
        self.assertEqual('refused', self.module().plan(self.raw(), self.config(), stage='deploy')['result'])
        self.assertEqual(content, config_file.read_bytes())
        self.assertEqual(3, len(list(self.paths.iterdir())))
        self.assertEqual([], list((self.root / 'install-state').iterdir()))
        self.assertEqual([], self.homarr.posts)

    def test_storage_inside_repository_refuses_publication_before_any_effect(self):
        import copy
        self.fixture()
        original = copy.deepcopy(self.request)
        head = self.git('rev-parse', 'HEAD')
        cases = [(binding['id'], self.repo / ('abs-' + binding['id']))
                 for binding in original['bindings']]
        cases += [('config', path) for path in (self.repo, self.repo.parent,
                  self.transactions / 'abs-config', self.catalog_root / 'abs-config',
                  self.root / 'install-state/abs-config')]
        for identifier, target in cases:
            with self.subTest(binding=identifier, target=str(target)):
                self.request = copy.deepcopy(original)
                next(b for b in self.request['bindings'] if b['id'] == identifier)['path'] = str(target)
                code, result = self.cli('install-plan')
                self.assertEqual((2, 'refused'), (code, result['result']))
                self.assertEqual(head, self.git('rev-parse', 'HEAD'))
                self.assertEqual('', self.git('status', '--porcelain'))
                self.assertFalse((self.repo / 'projects/audiobookshelf').exists())
                self.assertEqual([], list(self.transactions.iterdir()))
                self.assert_no_deployment()
                self.assertFalse(self.compose_log.exists())
                self.assertFalse(self.runtime_log.exists())
                if target not in (self.repo, self.repo.parent): self.assertFalse(target.exists())
        self.request = original

    def test_published_adapter_directly_refuses_repository_storage(self):
        from catalog.tests.test_audiobookshelf_installer import load_installer
        self.fixture()
        self.publish()
        installer = load_installer()
        roots = {binding['id']: binding['path'] for binding in self.request['bindings']}
        project = self.repo / 'projects/audiobookshelf'
        model = json.loads((project / 'compose.rendered.json').read_bytes())
        cases = [(identifier, self.repo / ('abs-' + identifier)) for identifier in roots]
        cases += [('config', path) for path in (self.repo, self.repo.parent,
                  installer.PROJECT_ROOT / 'abs-config')]
        for identifier, target in cases:
            with self.subTest(binding=identifier, target=str(target)):
                selected = dict(roots, **{identifier: str(target)})
                with self.assertRaisesRegex(installer.InstallerError, 'outside.*repository'):
                    installer.PublishedAdapter(project, selected, self.request['options'],
                        self.request['designated_host'], model, [], '/unused-compose', {}, lambda: TEST_API_KEY)
        self.assertFalse((self.repo / 'abs-config').exists())
        self.assertEqual('', self.git('status', '--porcelain'))
        self.assertEqual([], self.homarr.posts)

    def test_changed_catalog_location_refuses_deploy_but_preserves_publication(self):
        import shutil
        self.fixture()
        published = self.publish()
        code, plan = self.cli('install-plan', stage='deploy')
        self.assertEqual(0, code, plan)
        approval = self.approval(plan, stage='deploy')
        # Same reviewed catalog bytes, now under the selected config root.
        # A valid historical publication must remain known, but not deploy.
        relocated = self.paths / 'config'
        shutil.copytree(self.catalog_root, relocated); relocated.chmod(0o750)
        self.config_values.update(catalog_source_root=str(relocated),
                                  catalog_path=str(relocated / 'catalog-v1.json'))
        code, result = self.cli('install-plan', stage='deploy')
        self.assertEqual((2, 'refused'), (code, result['result']))
        self.assertEqual(published['commit'], result['commit'])
        self.assertTrue(result['published'])
        code, execution = self.cli('install-execute', approval)
        self.assertEqual((2, 'refused'), (code, execution['result']))
        self.assertEqual(published['commit'], execution['commit'])
        self.assertEqual(published['commit'], self.cli('install-status')[1]['commit'])
        self.assertEqual('', self.git('status', '--porcelain'))
        self.assertEqual([], self.homarr.posts)
        self.assertFalse((self.paths / 'metadata').exists())
        self.assertFalse((relocated / '.wildstone-audiobookshelf.env').exists())
        self.assertEqual([], list((self.root / 'install-state').iterdir()))
        self.assertFalse(any('up' in json.loads(line) for line in self.compose_log.read_text().splitlines()))

    def test_missing_overlapping_install_state_root_preserves_published_status(self):
        self.fixture()
        published = self.publish()
        missing = self.paths / 'config'
        self.assertFalse(missing.exists())
        self.config_values['install_state_root'] = str(missing)
        code, plan = self.cli('install-plan', stage='deploy')
        self.assertEqual((2, 'refused'), (code, plan['result']))
        self.assertEqual(published['commit'], plan['commit'])
        self.assertTrue(plan['published'])
        code, status = self.cli('install-status')
        self.assertEqual(2, code, status)
        self.assertEqual(published['commit'], status['commit'])
        self.assertTrue(status['published'])
        self.assertEqual('managed', status['state'])
        self.assertEqual(published['parent'], status['parent'])
        self.assertEqual(published['project'], status['project'])
        self.assertEqual('recovery_required', status['result'])
        self.assertFalse(missing.exists())
        self.assertEqual(2, len(list(self.paths.iterdir())))
        self.assertEqual([], list(self.transactions.iterdir()))
        self.assertEqual([], list((self.root / 'install-state').iterdir()))
        self.assertEqual([], self.homarr.posts)
        self.assertEqual([], json.loads(self.runtime_state.read_bytes())['containers'])
        self.assertEqual(published['commit'], self.git('rev-parse', 'HEAD'))
        self.assertEqual('', self.git('status', '--porcelain'))
        self.assertFalse(any('up' in json.loads(line) for line in self.compose_log.read_text().splitlines()))

    def test_expected_status_validation_errors_preserve_facts_without_catching_faults(self):
        from unittest.mock import patch
        self.fixture()
        published = self.publish()
        module = self.module()
        expected = (module.ValidationError, module.pub.PublicationError,
                    module.pub.ownership.OwnershipError, OSError, ValueError)
        for error in expected:
            with self.subTest(error=error.__name__):
                with patch.object(module, '_validate_storage_targets', side_effect=error('fixture')):
                    result = module.status(self.raw(), self.config())
                self.assertEqual(published['commit'], result['commit'])
                self.assertTrue(result['published'])
                self.assertEqual('managed', result['state'])
                self.assertEqual('recovery_required', result['result'])
        for error in (KeyboardInterrupt, SystemExit, RuntimeError, AssertionError, TypeError):
            with self.subTest(propagates=error.__name__):
                with patch.object(module, '_validate_storage_targets', side_effect=error('fixture')):
                    with self.assertRaises(error): module.status(self.raw(), self.config())
        self.assert_no_deployment()

    def test_publication_then_separate_deploy_approval_and_fresh_complete_status(self):
        self.fixture()
        published = self.publish()
        code, plan = self.cli('install-plan', stage='deploy')
        self.assertEqual(0, code, plan)
        self.assertEqual('deploy', plan['stage'])
        self.assertEqual(published['commit'], plan['publication']['commit'])
        self.assertEqual([], self.homarr.posts)
        self.assertEqual(2, len(list(self.paths.iterdir())))
        approval = self.approval(plan, stage='deploy')
        code, result = self.cli('install-execute', approval)
        self.assertEqual(0, code, result)
        self.assertEqual('complete', result['result'])
        self.assertEqual(published['commit'], result['commit'])
        self.assertEqual((0, result), self.cli('install-status'))
        posts = list(self.homarr.posts)
        code, duplicate = self.cli('install-execute', approval)
        self.assertEqual('complete', duplicate['result'])
        self.assertEqual(posts, self.homarr.posts)
        calls = [json.loads(s) for s in self.compose_log.read_text().splitlines()]
        up = [c for c in calls if 'up' in c]
        self.assertEqual(1, len(up))
        self.assertIn(str(self.repo / 'projects/audiobookshelf/compose.yaml'), up[0])
        self.assertEqual([], list(self.transactions.iterdir()))
        self.assertEqual('', self.git('status', '--porcelain'))
    def deployment(self):
        self.fixture()
        published = self.publish()
        module = self.module()
        plan = module.plan(self.raw(), self.config(), stage='deploy')
        self.assertEqual('planned', plan['result'], plan)
        return module, published, plan, self.approval(plan, stage='deploy')

    def assert_no_deployment(self):
        self.assertEqual([], self.homarr.posts)
        self.assertEqual([], json.loads(self.runtime_state.read_bytes())['containers'])
        self.assertFalse((self.paths / 'config').exists())
        self.assertEqual([], list((self.root / 'install-state').iterdir()))
        for line in (self.runtime_log.read_text() if self.runtime_log.exists() else '').splitlines():
            self.assertNotIn('create', json.loads(line))

    def test_disjoint_missing_roots_and_accepted_comma_are_used_verbatim(self):
        self.fixture()
        for index, binding in enumerate(self.request['bindings']):
            if binding['id'] in {'config', 'metadata', 'audiobooks', 'podcasts'}:
                parent = self.root / ('disk' + str(index)); parent.mkdir()
                binding['path'] = str(parent / ('abs,' + binding['id']))
        published = self.publish()
        code, plan = self.cli('install-plan', stage='deploy')
        self.assertEqual(0, code, plan)
        code, result = self.cli('install-execute', self.approval(plan, stage='deploy'))
        self.assertEqual(0, code, result)
        self.assertEqual('complete', result['result'])
        roots = {b['id']: Path(b['path']) for b in self.request['bindings']}
        env = (roots['config'] / '.wildstone-audiobookshelf.env').read_text()
        self.assertIn('CONFIG_PATH=' + str(roots['config']) + '\n', env)
        self.assertIn('PODCASTS_PATH=' + str(roots['podcasts']) + '\n', env)
        self.assertEqual((0, result), self.cli('install-status'))
        self.assertFalse((self.root / 'config').exists())

    def test_stale_approvals_and_relevant_facts_refuse_before_storage_writes(self):
        import copy
        module, published, plan, approval = self.deployment()
        config = self.config()
        for fields in [{'stage': 'publish'}, {'request_id': 'other'}, {'request_digest': '0'*64},
                       {'plan_digest': '0'*64}, {'extra': True}]:
            with self.subTest(fields=fields):
                result = module.execute(self.raw(), self.approval(plan, stage='deploy', **fields) if 'stage' not in fields
                    else self.approval(plan, **fields), config)
                self.assertEqual('refused', result['result'], result)
                self.assert_no_deployment()
        old = copy.deepcopy(self.request)
        for field, value in [('timezone', 'Europe/London'), ('homarr_board', 'other'),
                             ('application_origin', 'https://wrong.example')]:
            self.request['options'][field] = value
            self.assertEqual('refused', module.execute(self.raw(), approval, config)['result'])
            self.request = copy.deepcopy(old)
            self.assert_no_deployment()
        state = json.loads(self.runtime_state.read_bytes())
        for network in [None, 'b'*64]:
            state['network'] = network; self.runtime_state.write_bytes(canonical(state))
            self.assertEqual('refused', module.execute(self.raw(), approval, config)['result'])
            self.assert_no_deployment()
        state['network'] = 'a'*64
        for container in [dict(Labels='com.docker.compose.project=audiobookshelf', Names='stopped', State='exited'),
                          dict(Labels='com.docker.compose.project=foreign', Names='audiobookshelf-owned', State='running')]:
            state['containers'] = [container]; self.runtime_state.write_bytes(canonical(state))
            self.assertEqual('refused', module.execute(self.raw(), approval, config)['result'])
            self.assertFalse((self.paths / 'config').exists())
        state['containers'] = []; self.runtime_state.write_bytes(canonical(state))
        archive = self.paths / 'audiobook-archive'
        archive.chmod(0o700)
        self.assertEqual('refused', module.execute(self.raw(), approval, config)['result'])
        archive.chmod(0o750)
        archive.rename(archive.with_suffix('.away'))
        self.assertEqual('refused', module.execute(self.raw(), approval, config)['result'])
        archive.symlink_to(archive.with_suffix('.away'), target_is_directory=True)
        self.assertEqual('refused', module.execute(self.raw(), approval, config)['result'])
        archive.unlink(); archive.with_suffix('.away').rename(archive)
        self.git('commit', '--allow-empty', '-qm', 'new HEAD after review')
        self.assertEqual('refused', module.execute(self.raw(), approval, config)['result'])
        self.assert_no_deployment()
        self.assertEqual(published['commit'], module.status(self.raw(), config)['commit'])

    def test_existing_wrong_config_and_permissions_refuse_without_repair(self):
        module, published, plan, approval = self.deployment()
        config = self.paths / 'config'; config.mkdir(mode=0o750)
        target = config / '.wildstone-audiobookshelf.env'
        target.write_text('FOREIGN=do-not-overwrite\n'); target.chmod(0o640)
        before = target.read_bytes()
        self.assertEqual('refused', module.plan(self.raw(), self.config(), stage='deploy')['result'])
        self.assertEqual('refused', module.execute(self.raw(), approval, self.config())['result'])
        self.assertEqual(before, target.read_bytes())
        target.unlink(); config.chmod(0o700)
        self.assertEqual('refused', module.plan(self.raw(), self.config(), stage='deploy')['result'])
        self.assertEqual(0o700, config.stat().st_mode & 0o777)
        self.assertEqual([], self.homarr.posts)

    def test_completion_requires_live_health_exact_mounts_app_and_selected_board_item(self):
        module, published, plan, approval = self.deployment()
        result = module.execute(self.raw(), approval, self.config())
        self.assertEqual('complete', result['result'], result)
        posts = list(self.homarr.posts)
        saved = json.loads(self.runtime_state.read_bytes())
        for field, value in [('status', 'exited'), ('health', 'unhealthy')]:
            changed = dict(saved, **{field: value}); self.runtime_state.write_bytes(canonical(changed))
            state = module.status(self.raw(), self.config())
            self.assertEqual('recovery_required', state['result'], state)
            self.assertEqual(published['commit'], state['commit'])
        changed = json.loads(canonical(saved)); changed['model']['services']['audiobookshelf']['volumes'][0]['source'] = '/wrong'
        self.runtime_state.write_bytes(canonical(changed))
        self.assertEqual('recovery_required', module.status(self.raw(), self.config())['result'])
        self.runtime_state.write_bytes(canonical(saved))
        for kind in ['item_missing', 'wrong_app', 'wrong_board', 'app_missing', 'board_missing']:
            apps, items, board = list(self.homarr.apps), list(self.homarr.items), self.homarr.board_id
            if kind == 'item_missing': self.homarr.items.clear()
            if kind == 'wrong_app': self.homarr.items[:] = [dict(items[0], options={'appId': 'foreign'})]
            if kind == 'wrong_board': self.homarr.items[:] = [dict(items[0], boardId='foreign')]
            if kind == 'app_missing': self.homarr.apps.clear()
            if kind == 'board_missing': self.homarr.board_id = 'foreign'
            with self.subTest(kind=kind):
                code, state = self.cli('install-status')
                self.assertEqual(2, code, state)
                self.assertEqual('recovery_required', state['result'])
                self.assertEqual(published['commit'], state['commit'])
                self.assertEqual('recovery_required', module.execute(self.raw(), approval, self.config())['result'])
                self.assertEqual(posts, self.homarr.posts)
            self.homarr.apps[:], self.homarr.items[:], self.homarr.board_id = apps, items, board
        self.assertEqual('complete', module.status(self.raw(), self.config())['result'])

    def test_ambiguous_homarr_item_post_preserves_prepared_receipt_and_never_replays(self):
        module, published, plan, approval = self.deployment()
        self.homarr.fail_item = True
        result = module.execute(self.raw(), approval, self.config())
        self.assertEqual('recovery_required', result['result'], result)
        receipt = self.paths / 'config/.wildstone-audiobookshelf-homarr.json'
        before = receipt.read_bytes()
        self.assertEqual('prepared', json.loads(before)['phase'])
        posts = list(self.homarr.posts)
        self.homarr.fail_item = False
        self.assertEqual('recovery_required', self.cli('install-status')[1]['result'])
        self.assertEqual('recovery_required', self.cli('install-execute', approval)[1]['result'])
        self.assertEqual('recovery_required', module.plan(self.raw(), self.config(), stage='deploy')['result'])
        self.assertEqual(before, receipt.read_bytes())
        self.assertEqual(posts, self.homarr.posts)
        self.assertEqual(published['commit'], result['commit'])

    def test_invalid_server_credential_provider_refuses_before_mutation_without_leak(self):
        from dataclasses import replace
        module, published, plan, approval = self.deployment()
        def broken(): raise RuntimeError('private-server-detail:' + TEST_API_KEY)
        config = replace(self.config(), homarr_key_file=None, credential_provider=broken)
        result = module.plan(self.raw(), config, stage='deploy')
        self.assertEqual('refused', result['result'])
        self.assertNotIn(TEST_API_KEY, json.dumps(result))
        self.assert_no_deployment()

    def test_malformed_target_identity_is_honest_recovery_not_backend_exception(self):
        module, published, plan, approval = self.deployment()
        self.assertEqual('complete', module.execute(self.raw(), approval, self.config())['result'])
        state = json.loads(self.runtime_state.read_bytes()); state['containers'][0]['ID'] = []
        self.runtime_state.write_bytes(canonical(state))
        result = module.status(self.raw(), self.config())
        self.assertEqual('recovery_required', result['result'], result)
        self.assertEqual(published['commit'], result['commit'])

    def test_deployment_wait_does_not_consume_fresh_readback_transport_deadline(self):
        from contextlib import contextmanager
        from unittest.mock import patch
        from catalog.application_adapters import Adapter
        module, published, plan, approval = self.deployment()
        sessions = []
        original_runtime, original_deploy = module._runtime, Adapter.deploy
        @contextmanager
        def runtime(config):
            with original_runtime(config) as session:
                sessions.append(session)
                yield session
        def deploy(adapter, checkpoint):
            result = original_deploy(adapter, checkpoint)
            # A real healthy --wait can exceed the 30s read-only session budget.
            # Expire that session without slowing the isolated test down.
            sessions[0]._budget.deadline = 0
            return result
        with patch.object(module, '_runtime', runtime), patch.object(Adapter, 'deploy', deploy):
            result = module.execute(self.raw(), approval, self.config())
        self.assertEqual('complete', result['result'], result)
        self.assertGreaterEqual(len(sessions), 2)
        self.assertEqual('complete', self.cli('install-status')[1]['result'])

    def test_wrong_repository_host_and_bindings_cannot_reuse_deploy_approval(self):
        from dataclasses import replace
        import copy
        import shutil
        module, published, plan, approval = self.deployment()
        clone = self.root / 'same-history-other-repo'; shutil.copytree(self.repo, clone)
        for config in [replace(self.config(), repository_root=str(clone)),
                       replace(self.config(), observing_host='host_' + '9'*32)]:
            self.assertEqual('refused', module.execute(self.raw(), approval, config)['result'])
            self.assert_no_deployment()
        original = copy.deepcopy(self.request)
        self.request['bindings'][0]['path'] = str(self.paths / 'other-leaf')
        self.assertEqual('refused', module.execute(self.raw(), approval, self.config())['result'])
        self.request = original
        self.assert_no_deployment()

    def test_changed_selected_homarr_board_requires_fresh_plan_before_storage_write(self):
        module, published, plan, approval = self.deployment()
        self.homarr.board_id = 'replacement-board'
        result = module.execute(self.raw(), approval, self.config())
        self.assertEqual('refused', result['result'], result)
        self.assert_no_deployment()
        fresh = module.plan(self.raw(), self.config(), stage='deploy')
        self.assertEqual('planned', fresh['result'], fresh)
        self.assertNotEqual(plan['digest'], fresh['digest'])

    def test_lost_compose_response_never_replays_even_when_container_is_healthy(self):
        module, published, plan, approval = self.deployment()
        state = json.loads(self.runtime_state.read_bytes()); state['up_exit'] = 1
        self.runtime_state.write_bytes(canonical(state))
        result = module.execute(self.raw(), approval, self.config())
        self.assertEqual('recovery_required', result['result'], result)
        state = json.loads(self.runtime_state.read_bytes())
        self.assertTrue(state['containers'])
        calls = self.compose_log.read_bytes()
        self.assertEqual('recovery_required', self.cli('install-execute', approval)[1]['result'])
        self.assertEqual('recovery_required', self.cli('install-status')[1]['result'])
        # Status may render but must never issue another up after unknown outcome.
        self.assertEqual(1, sum('up' in json.loads(line) for line in self.compose_log.read_text().splitlines()))
        self.assertEqual([], self.homarr.posts)
        self.assertEqual(published['commit'], result['commit'])

    def test_lost_homarr_app_post_response_does_not_duplicate_or_repair(self):
        module, published, plan, approval = self.deployment()
        self.homarr.lose_app_response = True
        result = module.execute(self.raw(), approval, self.config())
        self.assertEqual('recovery_required', result['result'], result)
        self.assertEqual(1, len(self.homarr.apps))
        self.assertFalse((self.paths / 'config/.wildstone-audiobookshelf-homarr.json').exists())
        posts = list(self.homarr.posts)
        self.homarr.lose_app_response = False
        self.assertEqual('recovery_required', self.cli('install-execute', approval)[1]['result'])
        self.assertEqual('recovery_required', self.cli('install-status')[1]['result'])
        self.assertEqual(posts, self.homarr.posts)
        self.assertEqual(published['commit'], result['commit'])

    def test_compatible_legacy_config_bytes_and_digest_are_retained(self):
        from catalog.tests.test_audiobookshelf_installer import load_installer
        module, published, plan, approval = self.deployment()
        installer = load_installer()
        inputs = {'appRoot': str(self.paths), 'audiobookArchive': str(self.paths / 'audiobook-archive'),
            'podcastArchive': str(self.paths / 'podcast-archive'),
            'url': self.request['options']['application_origin'], 'timezone': 'America/Chicago',
            'hostId': self.request['designated_host'], 'homarrUrl': self.homarr.url, 'board': 'Home'}
        for name in installer.APP_DIRECTORIES: (self.paths / name).mkdir(mode=0o750)
        target = installer.ensure_installer_config(self.paths, inputs)
        before = (target.read_bytes(), target.stat().st_ino, target.stat().st_mtime_ns)
        fresh = module.plan(self.raw(), self.config(), stage='deploy')
        self.assertEqual('planned', fresh['result'], fresh)
        self.assertEqual(before[0].decode(), fresh['application']['config']['content'])
        result = module.execute(self.raw(), self.approval(fresh, stage='deploy'), self.config())
        self.assertEqual('complete', result['result'], result)
        self.assertEqual(before, (target.read_bytes(), target.stat().st_ino, target.stat().st_mtime_ns))
        # Fresh status is read-only: it does not rewrite config or receipts.
        receipt = self.paths / 'config' / installer.HOMARR_RECEIPT
        receipt_before = (receipt.read_bytes(), receipt.stat().st_ino, receipt.stat().st_mtime_ns)
        self.assertEqual('complete', self.cli('install-status')[1]['result'])
        self.assertEqual(receipt_before, (receipt.read_bytes(), receipt.stat().st_ino, receipt.stat().st_mtime_ns))

    def test_malformed_deploy_approval_is_a_closed_backend_refusal(self):
        module, published, plan, approval = self.deployment()
        for stage in [[], {}, 1, None]:
            with self.subTest(stage=stage):
                result = module.execute(self.raw(), self.approval(plan, stage=stage), self.config())
                self.assertEqual('refused', result['result'])
        self.assert_no_deployment()

    def test_prior_partial_config_file_refuses_before_other_roots_are_created(self):
        module, published, plan, approval = self.deployment()
        config = self.paths / 'config'; config.mkdir(mode=0o750)
        partial = config / '.wildstone-audiobookshelf.env.new'
        partial.write_text('preserve interrupted config'); partial.chmod(0o600)
        self.assertEqual('refused', module.plan(self.raw(), self.config(), stage='deploy')['result'])
        self.assertEqual('preserve interrupted config', partial.read_text())
        self.assertFalse((self.paths / 'metadata').exists())

    def test_process_death_at_directory_config_compose_homarr_and_complete_boundaries(self):
        # Each case owns a fresh disposable catalog/repo. Kill the production
        # CLI process after the durable boundary, never emulate successful I/O.
        cases = [('directories', False), ('configuration', False), ('compose', False),
                 ('homarr', False), ('verification', False), ('complete', True)]
        for phase, complete in cases:
            with self.subTest(phase=phase):
                fixture = DeploymentTests()
                fixture.setUp()
                try:
                    module, published, plan, approval = fixture.deployment()
                    # Materialize private CLI input files without invoking execute.
                    fixture.cli('install-status')
                    approval_path = fixture.root / 'approval.json'
                    approval_path.write_bytes(approval); approval_path.chmod(0o600)
                    script = '''import os, sys
from catalog import install_operation as operation
from catalog.__main__ import main
original = operation._write_install_receipt
def checkpoint(config, request, receipt):
    original(config, request, receipt)
    if receipt['phase'] == sys.argv[1]: os._exit(73)
operation._write_install_receipt = checkpoint
main(['install-execute', '--backend-config', sys.argv[2], '--request', sys.argv[3], '--approval', sys.argv[4]])
'''
                    child = subprocess.run([sys.executable, '-B', '-c', script, phase,
                        str(fixture.root / 'backend.json'), str(fixture.root / 'request.json'), str(approval_path)],
                        cwd=ROOT, capture_output=True, text=True, timeout=90)
                    self.assertEqual(73, child.returncode, child.stdout + child.stderr)
                    self.assertNotIn(TEST_API_KEY, child.stdout + child.stderr)
                    before_state = fixture.runtime_state.read_bytes()
                    before_posts = list(fixture.homarr.posts)
                    before_receipt = [p.read_bytes() for p in (fixture.root / 'install-state').iterdir()]
                    code, state = fixture.cli('install-status')
                    self.assertEqual('complete' if complete else 'recovery_required', state['result'], state)
                    self.assertEqual(published['commit'], state['commit'])
                    self.assertTrue(state['published'])
                    self.assertEqual(state, fixture.cli('install-execute', approval)[1])
                    self.assertEqual(before_state, fixture.runtime_state.read_bytes())
                    self.assertEqual(before_posts, fixture.homarr.posts)
                    self.assertEqual(before_receipt, [p.read_bytes() for p in (fixture.root / 'install-state').iterdir()])
                    self.assertEqual([], list(fixture.transactions.iterdir()))
                finally:
                    fixture.doCleanups()

    def test_interrupted_stage_receipt_keeps_published_fact_and_does_not_replay(self):
        module, published, plan, approval = self.deployment()
        root = self.root / 'install-state'
        # A torn initial stage write is ambiguous too, even if no JSON marker
        # reached its final name. No guessing from absence of app containers.
        from catalog.installation import InstallRequestV1
        path = module._receipt_path(self.config(), InstallRequestV1.from_json(self.raw())).with_suffix('.new')
        path.write_bytes(b'{torn'); path.chmod(0o600)
        for command in ['install-status', 'install-execute', 'install-plan']:
            code, state = self.cli(command, approval if command == 'install-execute' else None,
                                   'deploy' if command == 'install-plan' else None)
            self.assertEqual(2, code, state)
            self.assertEqual('recovery_required', state['result'])
            self.assertEqual(published['commit'], state['commit'])
        self.assertEqual(b'{torn', path.read_bytes())
        self.assertFalse((self.paths / 'config').exists())
        self.assertEqual([], self.homarr.posts)

    def test_same_operation_lock_blocks_deployment_and_concurrent_submit(self):
        module, published, plan, approval = self.deployment()
        with module._authority(self.config()):
            self.assertEqual('refused', module.execute(self.raw(), approval, self.config())['result'])
            self.assertEqual(2, self.cli('install-execute', approval)[0])
        self.assert_no_deployment()
        self.assertEqual('complete', module.execute(self.raw(), approval, self.config())['result'])


if __name__ == '__main__':
    unittest.main()
