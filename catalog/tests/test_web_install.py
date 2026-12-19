"""Controller tests: synthetic delegates; real public plan uses isolated fixtures."""
import importlib
import json
import unittest
from unittest.mock import patch

from catalog import install_operation
from catalog.installation import InstallRequestV1
from catalog.tests.test_installation import valid_document


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()


class ControllerTests(unittest.TestCase):
    def setUp(self):
        self.request = valid_document()
        self.request.update(schema_version=2)
        self.request['catalog']['id'] = 'audiobookshelf'
        self.request['options'] = {k: self.request['options'][k]
                                   for k in ('application_origin', 'timezone')}
        self.config = install_operation.BackendConfig(
            repository_root='/unused/repo', catalog_path='/unused/catalog.json',
            catalog_source_root='/unused/source', known_hosts_path='/unused/hosts.json',
            observing_host=self.request['designated_host'], transaction_root='/unused/transactions',
            scratch_root='/unused/scratch', docker_endpoint='unix:///unused/docker.sock',
            docker_executable='/unused/docker', compose_executable='/unused/compose',
            arcane_origin='https://arcane.example.invalid', install_state_root='/unused/state')

    def controller(self):
        try:
            module = importlib.import_module('catalog.web_install')
        except ModuleNotFoundError:
            self.fail('bounded installation controller is missing')
        return module.InstallController(self.config)

    def test_plan_delegates_canonical_request_and_preserves_exact_artifact(self):
        controller = self.controller()
        artifact = {'result': 'planned', 'digest': 'a' * 64, 'full': {'files': ['unchanged']}}
        request = InstallRequestV1.from_json(canonical(self.request))
        with patch.object(install_operation, 'plan', return_value=artifact) as plan:
            self.assertIs(artifact, controller.plan(json.dumps(self.request, indent=2), stage='deploy'))
        plan.assert_called_once_with(request.canonical_json, self.config, stage='deploy')

    def test_invalid_browser_request_and_stage_refuse_before_backend(self):
        import copy
        controller = self.controller()
        variants = [dict(self.request, schema_version=1),
                    dict(self.request, docker_executable='/browser/tool'),
                    dict(self.request, designated_host='host_' + 'f' * 32)]
        for candidate in ('immich', 'jellyfin', 'seerr', 'home-assistant', 'navidrome'):
            value = copy.deepcopy(self.request)
            value['catalog']['id'] = value['project_name'] = candidate
            variants.append(value)
        for key in ('homarr_origin', 'credential_provider', 'backend_config'):
            value = copy.deepcopy(self.request)
            value['options'][key] = 'browser-value'
            variants.append(value)
        invalid = [canonical(value) for value in variants] + [
            b'{"schema_version":2,"schema_version":2}', b'[]', b'{' ,
            b' ' * 16385, {'request': self.request}, '\ud800']
        with patch.object(install_operation, 'plan') as plan:
            for raw in invalid:
                with self.subTest(raw=str(raw)[:100]):
                    self.assertEqual('refused', controller.plan(raw)['result'])
            for stage in ('all', 'publish-and-deploy', None, [], {}):
                with self.subTest(stage=stage):
                    self.assertEqual('refused', controller.plan(canonical(self.request), stage=stage)['result'])
        plan.assert_not_called()

    def test_byte_limits_reject_otherwise_valid_json_before_delegation(self):
        controller = self.controller()
        raw = canonical(self.request)
        approval = canonical(self.approval())
        with patch.object(install_operation, 'plan') as plan, patch.object(install_operation, 'execute') as execute:
            self.assertEqual('refused', controller.plan(raw + b' ' * (16385 - len(raw)))['result'])
            self.assertEqual('refused', controller.execute(raw, approval + b' ' * (2049 - len(approval)))['result'])
        plan.assert_not_called()
        execute.assert_not_called()

    def approval(self, **changes):
        request = InstallRequestV1.from_json(canonical(self.request))
        value = dict(schema_version=1, stage='publish', request_id=request.request_id,
                     request_digest=request.request_sha256, plan_digest='a' * 64)
        value.update(changes)
        return value

    def test_execute_submits_only_explicit_approval_once_without_planning_or_followup(self):
        controller = self.controller()
        request = InstallRequestV1.from_json(canonical(self.request))
        for stage, result in (('publish', 'published'), ('deploy', 'recovery_required')):
            artifact = {'result': result, 'state': 'unknown'}
            approval = self.approval(stage=stage)
            with self.subTest(stage=stage), patch.object(install_operation, 'execute', return_value=artifact) as execute, \
                    patch.object(install_operation, 'plan') as plan, patch.object(install_operation, 'status') as status:
                self.assertIs(artifact, controller.execute(canonical(self.request), json.dumps(approval, indent=2)))
                execute.assert_called_once_with(request.canonical_json, canonical(approval), self.config)
                plan.assert_not_called()
                status.assert_not_called()

    def test_closed_bounded_approval_and_invalid_request_never_execute(self):
        controller = self.controller()
        invalid = [canonical(self.approval(**change)) for change in (
            {'stage': 'all'}, {'stage': []}, {'schema_version': True},
            {'request_id': 'different'}, {'request_digest': 'b' * 64},
            {'plan_digest': 'not-a-digest'}, {'plan_digest': []},
            {'backend_config': {}}, {'approved': True})]
        invalid += [b'{}', b'[]', b' ' * 2049, None,
                    canonical(self.approval())[:-1] + b',"stage":"publish"}']
        with patch.object(install_operation, 'execute') as execute:
            for approval in invalid:
                with self.subTest(approval=approval):
                    self.assertEqual('refused', controller.execute(canonical(self.request), approval)['result'])
            self.assertEqual('refused', controller.execute(b'{}', canonical(self.approval()))['result'])
        execute.assert_not_called()

    def test_status_delegates_from_fresh_controller_without_local_operation_state(self):
        request = InstallRequestV1.from_json(canonical(self.request))
        artifact = {'result': 'recovery_required', 'install_phase': 'compose'}
        with patch.object(install_operation, 'status', return_value=artifact) as status, \
                patch.object(install_operation, 'execute') as execute:
            self.assertIs(artifact, self.controller().status(canonical(self.request)))
            self.assertEqual('refused', self.controller().status(b'{}')['result'])
        status.assert_called_once_with(request.canonical_json, self.config)
        execute.assert_not_called()


class PublicBackendFixtureTests(unittest.TestCase):
    # Disposable Git/catalog + synthetic Docker. Real Compose rendering only;
    # no daemon mutation, network server or Homarr fixture.
    from catalog.tests.test_install_operation import InstallOperationTests as _fixture
    setUp = _fixture.setUp
    git = _fixture.git
    module = _fixture.module
    config = _fixture.config
    raw = _fixture.raw
    approval = _fixture.approval

    def test_public_basic_plan_exact_digest_publish_only_fresh_status(self):
        import hashlib
        from catalog.web_install import InstallController
        self.request['schema_version'] = 2
        self.request['options'] = {k: self.request['options'][k]
                                   for k in ('application_origin', 'timezone')}
        state = self.root / 'install-state'
        state.mkdir(mode=0o700)
        self.config_values['install_state_root'] = str(state)
        from dataclasses import replace
        def forbidden_credentials():
            self.fail('basic controller path attempted credential access')
        config = replace(self.config(), credential_provider=forbidden_credentials,
                         homarr_key_file=str(self.root / 'absent-private-key'))
        controller = InstallController(config)
        plan = controller.plan(self.raw())
        self.assertEqual('planned', plan['result'], plan)
        self.assertEqual('basic', plan['installation_mode'])
        self.assertEqual(plan, install_operation.plan(self.raw(), self.config()))
        unsigned = {k: v for k, v in plan.items() if k != 'digest'}
        self.assertEqual(hashlib.sha256(canonical(unsigned)).hexdigest(), plan['digest'])
        self.assertNotIn('homarr', canonical(plan).decode().lower())
        self.assertEqual('refused', controller.execute(self.raw(), self.approval(plan, plan_digest='0' * 64))['result'])
        self.assertFalse((self.repo / 'projects/audiobookshelf').exists())
        published = controller.execute(self.raw(), self.approval(plan))
        self.assertEqual('published', published['result'], published)
        self.assertEqual(published, InstallController(self.config()).status(self.raw()))
        head = self.git('rev-parse', 'HEAD')
        self.assertEqual('refused', controller.execute(self.raw(), self.approval(plan))['result'])
        self.assertEqual(head, self.git('rev-parse', 'HEAD'))
        self.assertEqual([], list(state.iterdir()))
        self.assertEqual(2, len(list(self.paths.iterdir())))
        calls = [json.loads(line) for line in self.runtime_log.read_text().splitlines()]
        self.assertTrue(calls)
        self.assertTrue(all(args[0] in ('version', 'info', 'container', 'network') for args in calls))
