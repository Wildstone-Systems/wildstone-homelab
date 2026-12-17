"""Independent adapter qualification: controlled executable, NOT a real daemon."""
import json
import os
from pathlib import Path
import subprocess
import sys

import unittest
from catalog.tests import test_install_operation as fixture
from catalog.tests.test_install_operation import canonical, ROOT


class IndependentDeploymentFixtureTests(unittest.TestCase):
    setUp = fixture.InstallOperationTests.setUp
    git = fixture.InstallOperationTests.git
    module = fixture.InstallOperationTests.module
    config = fixture.InstallOperationTests.config
    raw = fixture.InstallOperationTests.raw
    approval = fixture.InstallOperationTests.approval


def independent_flow(self):
    # Existing tiny future-entry builder performs real publication with its own
    # one-bind requirement and image; it is unrelated to the ABS adapter.
    fixture.InstallOperationTests.test_independent_future_entry_uses_same_public_seam(self)
    state = self.root / 'independent-runtime.json'
    log = self.root / 'independent-effects.jsonl'
    state.write_text(json.dumps({'running': False}))
    executable = self.root / 'controlled-fixture-runtime'
    executable.write_text(f'''#!{sys.executable}
import json, sys
from pathlib import Path
args=sys.argv[5:]
p=Path({str(state)!r}); s=json.loads(p.read_text())
if args[0]=='version': print(json.dumps({{'Server':{{'Version':'29.1.3','ApiVersion':'1.52'}}}}))
elif args[0]=='info': print(json.dumps({{'OSType':'linux'}}))
elif args[:2]==['container','ls']:
    if s['running']: print(json.dumps({{'ID':'d'*64,'Names':'future-clock-clock-1','Labels':'com.docker.compose.project=future-clock,com.docker.compose.service=clock','State':'running'}}))
elif args[:2]==['network','ls']: pass
elif args[0]=='fixture-start':
    if s['running']: sys.exit(9)
    s['running']=True; s['project']=args[1]; s['state']=args[2]; p.write_text(json.dumps(s))
    with open({str(log)!r},'a') as f: f.write('start\\n')
elif args[0]=='fixture-verify':
    sys.exit(0 if s['running'] and s['project']==args[1] and s['state']==args[2] else 8)
else: sys.exit(7)
''')
    executable.chmod(0o700)
    self.config_values['docker_executable'] = str(executable)
    install_state = self.root / 'independent-install-state'; install_state.mkdir(mode=0o700)
    self.config_values['install_state_root'] = str(install_state)
    # A second fresh repository lets every qualification stage run in a
    # separate public CLI process (the inherited builder only builds fixtures).
    self.repo = self.root / 'independent-repo'; self.repo.mkdir()
    (self.repo / 'projects').mkdir()
    self.git('init', '-q', '-b', 'main')
    self.git('config', 'user.name', 'Independent fixture')
    self.git('config', 'user.email', 'fixture@example.invalid')
    (self.repo / 'README').write_text('independent baseline\n')
    self.git('add', 'README'); self.git('commit', '-qm', 'baseline')
    self.config_values['repository_root'] = str(self.repo)
    # Fixed test-only registry selection in a trusted executable. Production
    # registry remains unchanged; no backend/request plugin selector is added.
    runner = self.root / 'fixture-cli.py'
    runner.write_text("import sys,runpy\n" + f"sys.path.insert(0,{str(ROOT)!r})\n" +
        "from catalog import application_adapters\n" +
        "application_adapters._REGISTRY['future-clock']='tests/fixtures/clock_adapter.py'\n" +
        "runpy.run_module('catalog',run_name='__main__')\n")
    config = self.root / 'backend.json'; config.write_bytes(canonical(self.config_values)); config.chmod(0o600)
    request = self.root / 'request.json'; request.write_bytes(self.raw()); request.chmod(0o600)
    records = []
    def cli(command, approval=None, stage=None):
        args = [sys.executable, '-B', str(runner), command, '--backend-config', str(config), '--request', str(request)]
        if stage: args += ['--stage', stage]
        if approval:
            path = self.root / 'independent-approval.json'; path.write_bytes(approval); path.chmod(0o600)
            args += ['--approval', str(path)]
        result = subprocess.run(args,cwd=ROOT,capture_output=True,text=True,timeout=90)
        self.assertEqual(0,result.returncode,result.stdout+result.stderr)
        value = json.loads(result.stdout)
        records.append({'argv': args, 'exit': result.returncode, 'result': value})
        return value
    publication_plan = cli('install-plan')
    self.assertEqual('planned', publication_plan['result'])
    published = cli('install-execute', self.approval(publication_plan))
    self.assertEqual('published', published['result'])
    self.assertEqual(published, cli('install-status'))
    head = self.git('rev-parse','HEAD')
    plan = cli('install-plan', stage='deploy')
    self.assertEqual('planned',plan['result'],plan)
    self.assertEqual(head,plan['publication']['commit'])
    leaf = self.paths / 'future-state'
    self.assertFalse(leaf.exists()); self.assertFalse(log.exists())
    approval = self.approval(plan,stage='deploy')
    complete = cli('install-execute',approval)
    self.assertEqual('complete',complete['result'],complete)
    self.assertEqual('managed',complete['state'])
    self.assertEqual(head,complete['commit'])
    self.assertEqual(complete,cli('install-status'))
    self.assertEqual(complete,cli('install-execute',approval))
    self.assertEqual('start\n',log.read_text())
    self.assertEqual('independent-clock\n',(leaf/'fixture-state').read_text())
    self.assertEqual('',self.git('status','--porcelain'))
    evidence_path = os.environ.get('ISSUE391_FIXTURE_EVIDENCE')
    if evidence_path:
        Path(evidence_path).write_text(json.dumps({'result': 'passed',
            'qualification': 'controlled executable; synthetic runtime; real Git/Compose renderer/public CLI',
            'commands': records, 'commit': head, 'starts': log.read_text().splitlines(),
            'registry': 'test-only fixed clock adapter; production registry unchanged',
            'cleanup': 'unittest-owned TemporaryDirectory cleanup'}, indent=2) + '\n')


IndependentDeploymentFixtureTests.test_independent_public_deploy_status_duplicate = independent_flow
