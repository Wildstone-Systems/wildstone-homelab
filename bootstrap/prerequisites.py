"""Release-owned Ubuntu prerequisite acquisition; no CLI or runtime provisioning.

Planning acquires signed metadata only in a private scratch directory. Execution
requires the exact plan digest and rechecks the package diff before installing.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict, dataclass
import hashlib
import io
import json
import os
from pathlib import Path
import re
import tarfile
import tempfile
import urllib.request

from bootstrap import host_packages as hp
from bootstrap import preflight as pf

Error = hp.PackageError
_DATA = Path(__file__).parent
_DOCKER = json.loads((_DATA / 'docker-noble-amd64-qualification.json').read_text())
DOCKER_PACKAGES = tuple((n, v) for n, v in _DOCKER['packages'] if n in hp.REQUIRED_PACKAGES)
TOOLS = {
    'sops': {'version': '3.13.3',
             'url': 'https://github.com/getsops/sops/releases/download/v3.13.3/sops-v3.13.3.linux.amd64',
             'sha256': 'e5bec3346a873ae91d871550f3e698c1aad962aff462a080e40f25fde17fef6b', 'member': None},
    'age': {'version': '1.4.0',
            'url': 'https://github.com/FiloSottile/age/releases/download/v1.4.0/age-v1.4.0-linux-amd64.tar.gz',
            'sha256': '63d2f666efd5456eff86c956449ecb322f2b6eb6c5a5af4714ebb318650867cd', 'member': 'age/age'},
    'age-keygen': {'version': '1.4.0',
                   'url': 'https://github.com/FiloSottile/age/releases/download/v1.4.0/age-v1.4.0-linux-amd64.tar.gz',
                   'sha256': '63d2f666efd5456eff86c956449ecb322f2b6eb6c5a5af4714ebb318650867cd', 'member': 'age/age-keygen'},
}


@dataclass(frozen=True)
class Plan:
    root: str
    runtime: str
    inventory: tuple[tuple[str, str, str], ...]
    sources: tuple[tuple[str, str], ...]
    packages: tuple[tuple[str, str], ...]
    requests: tuple[str, ...]
    missing_tools: tuple[str, ...]
    tools: tuple[tuple[str, str], ...]
    tool_profile: str
    blocked_changes: tuple[str, ...]

    @property
    def operation_id(self):
        return hashlib.sha256(json.dumps(asdict(self), sort_keys=True).encode()).hexdigest()


@dataclass(frozen=True)
class Result:
    status: str
    inspection: hp.Inspection | None
    packages: tuple[tuple[str, str], ...] = ()
    detail: str = ''


def default_policy():
    """Fixed supported software profile, provisional space budget, no NAS required."""
    return pf.PreflightPolicy.from_mapping(json.loads(
        (_DATA / 'ubuntu-24.04-amd64-policy.json').read_text()))


def _sources(root):
    directory = hp._target(root, '/etc/apt/sources.list.d')
    paths = ['/etc/apt/sources.list'] if hp._target(root, '/etc/apt/sources.list').exists() else []
    if directory.exists():
        paths += ['/etc/apt/sources.list.d/' + p.name for p in directory.iterdir()
                  if p.suffix in {'.list', '.sources'}]
    return tuple(sorted((p, hashlib.sha256(pf._load_policy_text(hp._target(root, p)).encode()).hexdigest())
                        for p in paths if p != hp.SOURCE_PATH))


def _docker_policy(root):
    return hp.PackagePolicy(qualification='release-reviewed Docker pins; current source inventory',
                            key=(_DATA / 'docker-signing-key.asc').read_text(),
                            key_sha256=_DOCKER['key_sha256'], packages=DOCKER_PACKAGES,
                            engine_version=_DOCKER['engine_version'], compose_version=_DOCKER['compose_version'],
                            apt_sources=_sources(root))


def _tools(runner, root):
    values = []
    for name in ('git', *TOOLS):
        local = hp._target(root, '/usr/local/bin/' + name)
        executable = '/usr/local/bin/' + name if local.exists() else name
        flags = ('--disable-version-check', '--version') if name == 'sops' else ('--version',)
        try:
            result = runner.run((executable, *flags))
        except FileNotFoundError:
            # Do not overwrite an unexecutable or PATH-shadowed local target.
            if hp._target(root, '/usr/local/bin/' + name).exists():
                raise Error('existing tool is unusable; replacement refused') from None
            values.append((name, 'absent'))
            continue
        except Exception:
            raise Error('tool observation unavailable') from None
        expected = (r'git version 2\.[0-9]+\.[0-9]+(?:[^\n]*)' if name == 'git' else
                    (r'sops ' + re.escape(TOOLS[name]['version']) + r'(?:[ \t][^\n]*)?' if name == 'sops' else
                     'v' + re.escape(TOOLS[name]['version'])))
        if result.returncode != 0 or not re.fullmatch(expected, result.stdout.strip()):
            raise Error('existing tool version unknown or unsupported; replacement refused')
        values.append((name, result.stdout.strip()))
    return tuple(values)


def _apt(runner, argv, config):
    # Injected runners are confined fixture adapters; production always uses APT_CONFIG.
    try:
        return (hp.PackageCommandRunner().run(argv, apt_config=config) if runner is None else runner.run(argv))
    except Exception:
        raise Error('package command failed; no automatic retry') from None


@contextmanager
def _apt_workspace(root, add_docker):
    """Do not read host apt.conf hooks or write host apt lists/cache during planning."""
    with tempfile.TemporaryDirectory(prefix='wildstone-apt-') as directory:
        scratch = Path(directory)
        for name in ('sources', 'lists/partial', 'archives/partial', 'log', 'empty'):
            (scratch / name).mkdir(parents=True, exist_ok=True)
        for path, _digest in _sources(root):
            target = scratch / 'sources' / Path(path).name
            if target.exists():
                raise Error('duplicate apt source basename')
            target.write_text(pf._load_policy_text(hp._target(root, path)))
        if add_docker:
            policy = _docker_policy(root)
            (scratch / 'docker.asc').write_text(policy.key)
            (scratch / 'sources/wildstone-docker.sources').write_text(
                hp.SOURCE.replace(hp.KEY_PATH, str(scratch / 'docker.asc')))
        config = scratch / 'apt.conf'
        config.write_text('\n'.join([
            'Dir::Etc::main "-";', f'Dir::Etc::parts "{scratch}/empty";',
            'Dir::Etc::sourcelist "-";', f'Dir::Etc::sourceparts "{scratch}/sources";',
            f'Dir::State::lists "{scratch}/lists";',
            f'Dir::State::status "{hp._target(root, "/var/lib/dpkg/status")}";',
            f'Dir::Cache::archives "{scratch}/archives";',
            'Dir::Cache::pkgcache "";', 'Dir::Cache::srcpkgcache "";',
            f'Dir::Log "{scratch}/log";',
            'APT::Get::AllowUnauthenticated "false";',
            'Acquire::AllowInsecureRepositories "false";',
            'Acquire::AllowDowngradeToInsecureRepositories "false";',
            # Private scratch is deliberately inaccessible to the _apt account.
            'APT::Sandbox::User "root";',
        ]) + '\n')
        yield config


def _command(requests):
    return ('apt-get', '--yes', '--no-remove', '--no-upgrade', '--no-install-recommends',
            'install', *requests)


def _simulate(runner, config, requests):
    update = _apt(runner, ('apt-get', '-o', 'APT::Update::Error-Mode=any', 'update'), config)
    if update.returncode:
        raise Error('signed package metadata acquisition failed')
    # Show upgrades/removals in evidence instead of letting safety flags hide
    # the solver's proposed diff. Only simulation omits these flags.
    result = _apt(runner, ('apt-get', '--simulate', '--no-install-recommends',
                           'install', *requests), config)
    changes, blocked = {}, []
    for line in result.stdout.splitlines():
        if line.startswith(('Remv ', 'Purg ')):
            blocked.append(line)
        elif line.startswith('Inst '):
            match = re.fullmatch(r'Inst ([a-z0-9][a-z0-9+.:\-]*)(?: \[([^\]]+)\])? \(([^ ]+) [^\n]+\)(?: \[[^\]\n]*\])?', line)
            if match is None or match[1] in changes:
                raise Error('unrecognized package simulation')
            changes[match[1]] = match[3]
            if match[2]:
                blocked.append(line)
    if result.returncode:
        raise Error('package simulation failed; no install attempted')
    return tuple(sorted(changes.items())), tuple(blocked)


def prepare(preflight_policy, *, root='/', command_runner=None, architecture=None):
    """Inspect + acquire private signed metadata + exact diff; never install anything.

    This is an online preparation operation, not the CLI's offline preview. A
    blocked diff is evidence for human review, NOT permission to upgrade/remove.
    """
    if str(Path(root).absolute()) != '/' and command_runner is None:
        raise Error('alternate root requires controlled fixture runner')
    runner = pf.BoundedCommandRunner() if command_runner is None else command_runner
    observed = hp.inspect(preflight_policy, root=root, command_runner=runner, architecture=architecture)
    if observed.state not in {'absent', 'existing'}:
        raise Error('unknown or partial runtime; automatic repair refused')
    sources = _sources(root)
    requests = []
    if observed.state == 'absent':
        hp.propose(observed, _docker_policy(root), root=root)
        requests += [f'{n}={v}' for n, v in DOCKER_PACKAGES]
    tools = _tools(runner, root)
    if dict(tools)['git'] == 'absent':
        if any(n == 'git' for n, _s, _v in observed.packages):
            raise Error('existing Git is unusable; replacement refused')
        requests.append('git')
    changes, blocked = (), ()
    if requests:
        with _apt_workspace(root, observed.state == 'absent') as config:
            changes, blocked = _simulate(command_runner, config, tuple(requests))
        installed = {n: v for n, status, v in observed.packages if status == 'ii '}
        blocked += tuple(f'{n}: {installed[n]} -> {v}' for n, v in changes if n in installed)
        expected = dict(DOCKER_PACKAGES) if observed.state == 'absent' else {}
        if any(dict(changes).get(n) != v for n, v in expected.items()):
            raise Error('reviewed Docker pins not present in simulation')
        if dict(tools)['git'] == 'absent' and 'git' not in dict(changes):
            raise Error('Git not present in simulation')
    if _sources(root) != sources:
        raise Error('source inventory changed during planning')
    return Plan(str(Path(root).absolute()), observed.state, observed.packages, sources,
                changes, tuple(requests), tuple(n for n in TOOLS if dict(tools)[n] == 'absent'), tools,
                hashlib.sha256(json.dumps(TOOLS, sort_keys=True).encode()).hexdigest(), blocked)


def _download(url):
    with urllib.request.urlopen(url, timeout=60) as stream:
        data = stream.read(80 * 1024 * 1024 + 1)
    if len(data) > 80 * 1024 * 1024:
        raise Error('tool artifact exceeds bound')
    return data


def _tool_payloads(names, downloader):
    artifacts, payloads = {}, {}
    for name in names:
        spec = TOOLS[name]
        if spec['url'] not in artifacts:
            artifacts[spec['url']] = downloader(spec['url'])
        data = artifacts[spec['url']]
        if hashlib.sha256(data).hexdigest() != spec['sha256']:
            raise Error('tool artifact checksum failed')
        if spec['member']:
            with tarfile.open(fileobj=io.BytesIO(data), mode='r:gz') as archive:
                matches = [m for m in archive.getmembers() if m.name == spec['member']]
                if len(matches) != 1 or not matches[0].isfile() or matches[0].size > 80 * 1024 * 1024:
                    raise Error('invalid tool archive member')
                data = archive.extractfile(matches[0]).read()
        payloads[name] = data
    return payloads


def _publish_tools(payloads, root):
    for name, data in payloads.items():
        target = hp._target(root, '/usr/local/bin/' + name)
        target.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
        # Publish a fully written executable without replacing an existing file.
        fd, path = tempfile.mkstemp(prefix='.wildstone-', dir=target.parent)
        try:
            with os.fdopen(fd, 'wb') as stream:
                stream.write(data)
                os.fchmod(stream.fileno(), 0o755)
                stream.flush()
                os.fsync(stream.fileno())
            os.link(path, target)
            directory = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            os.unlink(path)


def execute(plan, preflight_policy, *, approval, root='/', command_runner=None,
            architecture=None, downloader=None):
    """Execute once, then exact readback; uncertainty requires a fresh plan."""
    if approval != plan.operation_id:
        raise Error('explicit operation approval required')
    if str(Path(root).absolute()) != plan.root:
        raise Error('operation root differs')
    if plan.blocked_changes:
        raise Error('OS package changes/removals require policy revision; installation refused')
    fresh = prepare(preflight_policy, root=root, command_runner=command_runner, architecture=architecture)
    if fresh != plan:
        raise Error('operation changed; review fresh plan')
    runner = pf.BoundedCommandRunner() if command_runner is None else command_runner
    # Verify every artifact before package/tool publication; hash failure has no
    # installed effects. Network/cache scratch is not an installed prerequisite.
    try:
        payloads = _tool_payloads(plan.missing_tools, _download if downloader is None else downloader)
    except Exception:
        raise Error('tool artifact acquisition or checksum failed; no install attempted') from None
    try:
        if plan.requests:
            with _apt_workspace(root, plan.runtime == 'absent') as config:
                changes, blocked = _simulate(command_runner, config, plan.requests)
                if changes != plan.packages or blocked:
                    raise Error('package diff changed; review fresh plan')
                if plan.runtime == 'absent':
                    policy = _docker_policy(root)
                    for logical, content in ((hp.KEY_PATH, policy.key), (hp.SOURCE_PATH, hp.SOURCE)):
                        target = hp._target(root, logical)
                        target.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
                        if not target.exists():
                            with target.open('x', encoding='ascii') as stream:
                                stream.write(content)
                            target.chmod(0o644)
                # Explicit complete simulated closure, not an unpinned install.
                install = _command(tuple(f'{n}={v}' for n, v in plan.packages))
                if _apt(command_runner, install, config).returncode:
                    raise Error('package installation failed')
        _publish_tools(payloads, root)
        observed = hp.inspect(preflight_policy, root=root, command_runner=runner, architecture=architecture)
        tools = _tools(runner, root)
        installed = {n: v for n, status, v in observed.packages if status == 'ii '}
        exact = all(installed.get(n) == v for n, v in plan.packages)
        if plan.runtime == 'absent':
            exact = exact and observed.preflight.facts.docker_engine_version == _DOCKER['engine_version']
            exact = exact and observed.preflight.facts.compose_version == _DOCKER['compose_version']
        ready = (exact and observed.state == 'existing' and observed.preflight.result != 'refuse'
                 and all(v != 'absent' for n, v in tools))
        return Result('ready' if ready else 'refuse', observed,
                      tuple(sorted((n, installed[n]) for n, _v in plan.packages if n in installed)))
    except (Exception, KeyboardInterrupt):
        try:
            observed = hp.inspect(preflight_policy, root=root, command_runner=runner, architecture=architecture)
        except (Exception, KeyboardInterrupt):
            observed = None
        return Result('uncertain', observed, detail='No automatic rollback/retry; inspect and prepare again')
