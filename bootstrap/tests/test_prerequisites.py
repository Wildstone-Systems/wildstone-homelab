"""Prerequisite orchestration: controlled process boundary, never host apt/Docker."""
import hashlib
import subprocess
import unittest
from unittest import mock

from bootstrap import prerequisites as pr
from bootstrap.tests.test_host_packages import FixtureRunner
from bootstrap.tests import test_host_packages as hp_tests


class ReleaseRunner(FixtureRunner):
    def __init__(self):
        super().__init__()
        self.tools = {}
        self.install_packages = dict(pr.DOCKER_PACKAGES)
        self.install_packages['git'] = '1:2.43.0-1ubuntu7.3'

    def run(self, argv):
        argv = tuple(argv)
        if argv[0] in ('git', 'sops', 'age', 'age-keygen') or argv[0].startswith('/usr/local/bin/'):
            self.calls.append(argv)
            name = argv[0].rsplit('/', 1)[-1]
            if name not in self.tools:
                raise FileNotFoundError()
            return subprocess.CompletedProcess(argv, 0, self.tools[name], '')
        result = super().run(argv)
        if argv[0] == 'docker' and self.runtime:
            result.stdout = ('{"version":"v2.40.3"}' if 'compose' in argv else
                             '{"Client":{"Version":"29.1.3"},"Server":{"Version":"29.1.3"}}')
        if argv[0] == 'apt-get' and 'install' in argv and '--simulate' not in argv:
            self.tools['git'] = 'git version 2.43.0'
        return result


class PrerequisitesTests(unittest.TestCase):
    def setUp(self):
        fixture = hp_tests.HostPackagesTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.root = fixture.root
        self.policy = fixture.preflight_policy
        self.runner = ReleaseRunner()

    def prepare(self):
        return pr.prepare(self.policy, root=self.root, command_runner=self.runner,
                          architecture='x86_64')

    def test_missing_prerequisites_plan_calls_real_command_adapter_and_exact_readback(self):
        plan = self.prepare()
        self.assertEqual(dict(self.runner.install_packages), dict(plan.packages))
        self.assertEqual(('sops', 'age', 'age-keygen'), plan.missing_tools)
        self.assertTrue(any('--simulate' in c for c in self.runner.calls))
        simulation = next(c for c in self.runner.calls if '--simulate' in c)
        self.assertNotIn('--no-upgrade', simulation)
        self.assertNotIn('--no-remove', simulation)
        self.assertFalse(any('install' in c and '--simulate' not in c for c in self.runner.calls))
        self.assertFalse((self.root / 'etc/apt').exists())
        payload = b'fixture executable'
        specs = {n: {'version': v['version'], 'sha256': hashlib.sha256(payload).hexdigest(),
                     'url': 'https://example.invalid/' + n, 'member': None}
                 for n, v in pr.TOOLS.items()}
        def download(url):
            return payload
        def installed():
            self.runner.tools.update({'sops': 'sops 3.13.3', 'age': 'v1.4.0', 'age-keygen': 'v1.4.0'})
        # The process boundary is fake; file publication, hashing and orchestration are real.
        with mock.patch.dict(pr.TOOLS, specs, clear=True):
            plan = self.prepare()
            original = pr._publish_tools
            def publish(*args, **kwargs):
                original(*args, **kwargs)
                installed()
            with mock.patch.object(pr, '_publish_tools', side_effect=publish):
                result = pr.execute(plan, self.policy, approval=plan.operation_id,
                                    root=self.root, command_runner=self.runner,
                                    architecture='x86_64', downloader=download)
        self.assertEqual('ready', result.status)
        self.assertEqual('existing', result.inspection.state)
        self.assertEqual('29.1.3', result.inspection.preflight.facts.docker_engine_version)
        for name in specs:
            self.assertEqual(payload, (self.root / 'usr/local/bin' / name).read_bytes())
            flags = ('--disable-version-check', '--version') if name == 'sops' else ('--version',)
            self.assertIn(('/usr/local/bin/' + name, *flags), self.runner.calls)
        installs = [c for c in self.runner.calls if c[0] == 'apt-get' and 'install' in c and '--simulate' not in c]
        self.assertEqual(1, len(installs))
        self.assertIn('--no-upgrade', installs[0])
        self.assertIn('--no-remove', installs[0])
        self.assertEqual(tuple(sorted(self.runner.install_packages.items())), result.packages)

    def all_installed(self):
        self.runner.runtime = True
        self.runner.packages = dict(self.runner.install_packages)
        self.runner.tools = {'git': 'git version 2.43.0', 'sops': 'sops 3.13.3',
                             'age': 'v1.4.0', 'age-keygen': 'v1.4.0'}

    def execute(self, plan, **kwargs):
        return pr.execute(plan, self.policy, approval=plan.operation_id, root=self.root,
                          command_runner=self.runner, architecture='x86_64', **kwargs)

    def test_existing_tools_are_preserved_with_zero_apt_or_file_writes(self):
        self.all_installed()
        plan = self.prepare()
        before = sorted(str(p) for p in self.root.rglob('*'))
        result = self.execute(plan)
        self.assertEqual('ready', result.status)
        self.assertEqual(before, sorted(str(p) for p in self.root.rglob('*')))
        self.assertFalse(any(c[0] == 'apt-get' for c in self.runner.calls))

    def test_decline_has_zero_effects_including_no_metadata_acquisition(self):
        plan = self.prepare()
        before = sorted(str(p) for p in self.root.rglob('*'))
        self.runner.calls.clear()
        with self.assertRaisesRegex(pr.Error, 'approval'):
            pr.execute(plan, self.policy, approval=None, root=self.root,
                       command_runner=self.runner, architecture='x86_64')
        self.assertEqual([], self.runner.calls)
        self.assertEqual(before, sorted(str(p) for p in self.root.rglob('*')))

    def test_signature_failure_has_no_installed_effects(self):
        self.runner.overrides[('apt-get', '-o', 'APT::Update::Error-Mode=any', 'update')] = subprocess.CompletedProcess(
            (), 100, '', 'REPLACED-signature-failure')
        with self.assertRaisesRegex(pr.Error, 'signed package metadata'):
            self.prepare()
        self.assertFalse((self.root / 'etc/apt').exists())
        self.assertFalse(any('install' in c for c in self.runner.calls))

    def test_hash_failure_precedes_every_installed_effect(self):
        plan = self.prepare()
        with self.assertRaisesRegex(pr.Error, 'checksum'):
            self.execute(plan, downloader=lambda url: b'bad artifact')
        self.assertFalse((self.root / 'etc/apt').exists())
        self.assertFalse((self.root / 'usr/local/bin').exists())
        self.assertFalse(any('install' in c and '--simulate' not in c for c in self.runner.calls))

    def test_partial_package_failure_retains_state_and_retry_requires_reinspection(self):
        self.runner.tools = {'sops': 'sops 3.13.3', 'age': 'v1.4.0', 'age-keygen': 'v1.4.0'}
        plan = self.prepare()
        def partial():
            self.runner.runtime = False
            self.runner.packages = {'containerd.io': dict(pr.DOCKER_PACKAGES)['containerd.io']}
            raise OSError('REPLACED-private')
        self.runner.after_install = partial
        result = self.execute(plan)
        self.assertEqual('uncertain', result.status)
        self.assertEqual('refuse', result.inspection.state)
        self.assertNotIn('REPLACED-private', repr(result))
        self.runner.calls.clear()
        with self.assertRaisesRegex(pr.Error, 'partial runtime'):
            self.execute(plan)
        self.assertFalse(any(c[0] == 'apt-get' for c in self.runner.calls))

    def test_existing_runtime_git_absence_installs_git_without_touching_docker(self):
        self.all_installed()
        del self.runner.tools['git']
        del self.runner.packages['git']
        self.runner.install_packages = {'git': '1:2.43.0-1ubuntu7.3'}
        plan = self.prepare()
        self.assertEqual(('git',), plan.requests)
        result = self.execute(plan)
        self.assertEqual('ready', result.status)
        self.assertFalse((self.root / pr.hp.SOURCE_PATH.lstrip('/')).exists())

    def test_unknown_existing_tool_and_version_prefix_collision_are_not_replaced(self):
        self.all_installed()
        for value in ('sops 3.13.30', 'sops 3.12.0', 'unknown'):
            self.runner.tools['sops'] = value
            with self.subTest(value=value), self.assertRaisesRegex(pr.Error, 'replacement refused'):
                self.prepare()

    def test_no_upgrade_policy_discloses_actual_simulated_old_new_diff(self):
        self.runner.packages = {'libexample': '1.0'}
        original = self.runner.run
        def changed(argv):
            result = original(argv)
            if '--simulate' in argv:
                result.stdout += 'Inst libexample [1.0] (2.0 Ubuntu:noble [amd64])\n'
            return result
        with mock.patch.object(self.runner, 'run', side_effect=changed):
            plan = self.prepare()
        self.assertIn('libexample: 1.0 -> 2.0', plan.blocked_changes)
        with self.assertRaisesRegex(pr.Error, 'policy revision'):
            self.execute(plan)
        self.assertFalse((self.root / 'etc/apt').exists())

    def test_real_apt_empty_dependency_annotation_is_parsed_without_weakening_changes(self):
        original = self.runner.run
        def annotated(argv):
            result = original(argv)
            if '--simulate' in argv:
                result.stdout = result.stdout.replace(' [amd64])', ' [amd64]) []')
            return result
        with mock.patch.object(self.runner, 'run', side_effect=annotated):
            plan = self.prepare()
        self.assertEqual(self.runner.install_packages, dict(plan.packages))

    def test_post_readback_mismatch_never_reports_ready(self):
        self.runner.tools = {'sops': 'sops 3.13.3', 'age': 'v1.4.0', 'age-keygen': 'v1.4.0'}
        plan = self.prepare()
        self.runner.after_install = lambda: self.runner.packages.update({'docker-ce': '5:29.1.4-1'})
        self.assertEqual('refuse', self.execute(plan).status)

    def test_removal_diff_is_visible_but_not_executable(self):
        original = self.runner.run
        def removal(argv):
            result = original(argv)
            if '--simulate' in argv:
                result.stdout += 'Remv example-runtime [1.0]\n'
            return result
        with mock.patch.object(self.runner, 'run', side_effect=removal):
            plan = self.prepare()
        self.assertEqual(('Remv example-runtime [1.0]',), plan.blocked_changes)
        with self.assertRaisesRegex(pr.Error, 'policy revision'):
            self.execute(plan)

    def test_source_inventory_is_current_evidence_and_change_invalidates_approval(self):
        source = self.root / 'etc/apt/sources.list.d/ubuntu.sources'
        source.parent.mkdir(parents=True)
        source.write_text('REPLACED-reviewed-local-source')
        plan = self.prepare()
        self.assertEqual(hashlib.sha256(source.read_bytes()).hexdigest(), dict(plan.sources)[
            '/etc/apt/sources.list.d/ubuntu.sources'])
        source.write_text('REPLACED-changed-local-source')
        with self.assertRaisesRegex(pr.Error, 'operation changed'):
            self.execute(plan)
        self.assertFalse((self.root / pr.hp.KEY_PATH.lstrip('/')).exists())

    def test_partial_tools_can_resume_only_through_fresh_plan(self):
        self.all_installed()
        self.runner.tools = {'git': 'git version 2.43.0'}
        payload = b'fixture executable'
        specs = {n: {'version': v['version'], 'sha256': hashlib.sha256(payload).hexdigest(),
                     'url': 'https://example.invalid/' + n, 'member': None}
                 for n, v in pr.TOOLS.items()}
        original = pr._publish_tools
        with mock.patch.dict(pr.TOOLS, specs, clear=True):
            plan = self.prepare()
            def partial(payloads, root):
                original({'sops': payloads['sops']}, root)
                self.runner.tools['sops'] = 'sops 3.13.3'
                raise OSError('REPLACED-interruption')
            with mock.patch.object(pr, '_publish_tools', side_effect=partial):
                self.assertEqual('uncertain', self.execute(plan, downloader=lambda url: payload).status)
            with self.assertRaisesRegex(pr.Error, 'operation changed'):
                self.execute(plan, downloader=lambda url: payload)
            fresh = self.prepare()
            self.assertEqual(('age', 'age-keygen'), fresh.missing_tools)
            def finish(payloads, root):
                original(payloads, root)
                self.runner.tools.update({'age': 'v1.4.0', 'age-keygen': 'v1.4.0'})
            with mock.patch.object(pr, '_publish_tools', side_effect=finish):
                self.assertEqual('ready', self.execute(fresh, downloader=lambda url: payload).status)

    def test_private_apt_config_is_used_by_actual_process_adapter(self):
        with pr._apt_workspace(self.root, True) as config:
            text = config.read_text()
            self.assertIn('Dir::Etc::main "-";', text)
            self.assertIn('Dir::Etc::parts "' + str(config.parent / 'empty') + '";', text)
            self.assertIn('Acquire::AllowInsecureRepositories "false";', text)
            self.assertIn(str(config.parent / 'lists'), text)
            self.assertIn(str(self.root / 'var/lib/dpkg/status'), text)
            with mock.patch('bootstrap.host_packages.subprocess.run', return_value=
                            subprocess.CompletedProcess((), 0, '', '')) as run:
                pr._apt(None, ('apt-get', '--simulate', 'install', 'git'), config)
            self.assertEqual(str(config), run.call_args.kwargs['env']['APT_CONFIG'])
            self.assertEqual(300, run.call_args.kwargs['timeout'])

    def test_preparation_command_failure_is_redacted_without_installed_effects(self):
        self.runner.overrides[('apt-get', '-o', 'APT::Update::Error-Mode=any', 'update')] = OSError('REPLACED-private')
        with self.assertRaises(pr.Error) as raised:
            self.prepare()
        self.assertNotIn('REPLACED-private', str(raised.exception))
        self.assertFalse((self.root / 'etc/apt').exists())

    def test_default_is_production_profile_not_fixture_and_resources_are_provisional(self):
        policy = pr.default_policy()
        self.assertEqual('29.1.3', policy.minimum_engine_version)
        self.assertEqual('2.40.3', policy.minimum_compose_version)
        self.assertEqual('/srv/wildstone', policy.local_path.path)
        self.assertEqual((), policy.required_mounts)
