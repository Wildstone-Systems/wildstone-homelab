"""Test-only independent clock adapter for a CONTROLLED executable, not Docker.

Registered only by the test runner; not a household catalog/plugin entry. This
fixture deliberately needs one state root and no Homarr credential. It proves
coordinator reuse, not application, Docker or Homarr health qualification.
"""
from pathlib import Path
import subprocess


class InstallerError(Exception):
    pass


class PublishedAdapter:
    def __init__(self, project_directory, roots, options, host_id, model,
                 docker_base, compose_executable, environment, credential_provider):
        if set(roots) != {'state'} or set(model['services']) != {'clock'}:
            raise InstallerError('independent requirements differ')
        self.project = Path(project_directory)
        self.state = Path(roots['state'])
        self.runtime = list(docker_base)
        self.environment = environment

    def review(self):
        if not (self.project / 'compose.yaml').is_file():
            raise InstallerError('published fixture missing')
        return {'fixture': 'controlled-independent-clock', 'state': str(self.state),
                'credential_required': False, 'effect': 'one controlled process invocation'}

    def _run(self, action):
        subprocess.run(self.runtime + [action, str(self.project), str(self.state)],
                       env=self.environment, stdin=subprocess.DEVNULL,
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       check=True, timeout=10)

    def deploy(self, checkpoint):
        checkpoint('directories')
        self.state.mkdir(mode=0o750)
        checkpoint('configuration')
        (self.state / 'fixture-state').write_text('independent-clock\n')
        checkpoint('compose')
        self._run('fixture-start')
        checkpoint('verification')
        self.verify()

    def verify(self):
        if (self.state / 'fixture-state').read_text() != 'independent-clock\n':
            raise InstallerError('fixture state differs')
        self._run('fixture-verify')
