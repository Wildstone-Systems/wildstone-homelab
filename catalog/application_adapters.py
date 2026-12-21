"""Backend-only registry of checked-in adapters, never an input-selected import.

A second deployment entry's real qualification belongs to milestone 3. The
orchestrator consumes only review/deploy/verify, with no application names.
"""
from functools import lru_cache
from pathlib import Path
import ipaddress
import sys
import types

from catalog import publication
from catalog.schema import ValidationError, OperationBudget, OperationLimits, load_bounded_json


# Fixed anonymous read from ABS 2.38.0 server/Server.js /status (upstream
# 1430c9fc642d586ff91c8d4cbed20aab2c47e473, as used by existing qualification).
# Run under the existing process supervisor: trickled headers/body cannot extend
# this five-second wall-clock budget. No proxy environment, redirect or user URL.
_ABS_STATUS_PROBE = '''
import http.client, json, sys
connection = http.client.HTTPConnection(sys.argv[1], 80, timeout=2)
try:
    connection.request('GET', '/status', headers={'Accept': 'application/json', 'Connection': 'close'})
    response = connection.getresponse()
    if response.status != 200: raise ValueError()
    raw = response.read(4097)
    if len(raw) > 4096: raise ValueError()
    value = json.loads(raw)
    if (type(value) is not dict or value.get('app') != 'audiobookshelf'
            or type(value.get('isInit')) is not bool or value.get('serverVersion') != '2.38.0'):
        raise ValueError()
finally:
    connection.close()
print('ok')
'''


def _probe_abs_status(address):
    budget = OperationBudget.start(OperationLimits(subprocesses=1, elapsed_seconds=5,
        subprocess_seconds=5, subprocess_output_bytes=8192))
    observed = publication._run_bounded_process(
        (sys.executable, '-I', '-B', '-c', _ABS_STATUS_PROBE, address), (),
        {'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8'}, budget,
        account_git=False, require_empty_stderr=True)
    if observed != b'ok\n':
        raise ValidationError('installation: private access unavailable')

_REGISTRY = {'audiobookshelf': 'bundled/projects/audiobookshelf/install.py'}


@lru_cache(maxsize=8)
def _module(identifier):
    relative = _REGISTRY.get(identifier)
    if relative is None:
        raise ValidationError('installation: application deployment unsupported')
    path = Path(__file__).parent / relative
    module = types.ModuleType('catalog_checked_in_installer')
    module.__file__ = str(path)
    exec(compile(path.read_bytes(), str(path), 'exec'), module.__dict__)
    return module


class Adapter:
    def __init__(self, identifier, config, request, model, transport):
        module = _module(identifier)
        self._error = module.InstallerError
        self._identifier, self._request, self._model, self._transport = identifier, request, model, transport
        basic = request.schema_version == 2
        provider = None if basic else config.credential_provider
        if not basic and provider is None:
            if config.homarr_key_file is None:
                # Credentials are an adapter requirement, not a coordinator
                # prerequisite for every future application. ABS consumes this
                # provider during read-only review and still fails closed.
                def provider():
                    raise ValidationError('installation: credential provider not configured')
            else:
                provider = lambda: module.read_api_key(config.homarr_key_file)
        try:
            self._implementation = module.PublishedAdapter(
                Path(config.repository_root) / 'projects' / request.project_name,
                {b.id: b.path for b in request.bindings}, request.as_dict()['options'],
                request.designated_host, model,
                [config.docker_executable, '--config', transport._private, '--host', config.docker_endpoint],
                config.compose_executable, dict(transport._environment), provider,
                **({'basic': True} if basic else {}))
        except Exception:
            raise ValidationError('installation: application prerequisites refused') from None

    def _call(self, method, *args):
        try:
            return getattr(self._implementation, method)(*args)
        except Exception:
            raise ValidationError('installation: application stage refused') from None

    def review(self): return self._call('review')
    def deploy(self, checkpoint): return self._call('deploy', checkpoint)
    def verify(self): return self._call('verify')

    def private_access(self, runtime, transport=None):
        """Optional current-host observation, never durable deployment authority.

        Called only following successful runtime/config/storage verification.
        Discovery/probe failure does not invalidate that already verified fact.
        """
        unavailable = {'status': 'unavailable', 'operator_handoff_usable': False,
                       'ssh_forward_status': 'unverified',
                       'reason': 'Private endpoint discovery or native status probe unavailable; fetch fresh status. Do not replay installation.'}
        try:
            transport = self._transport if transport is None else transport
            if self._identifier != 'audiobookshelf' or self._request.schema_version != 2:
                return unavailable
            service = self._model['services']['audiobookshelf']
            if (service.get('ports') or service['expose'] != ['80'] or
                    set(service['networks']) != {'wildstone-routing'}):
                return unavailable
            targets = runtime['target_containers']
            if len(targets) != 1 or targets[0]['service'] != 'audiobookshelf':
                return unavailable
            identifier = targets[0]['id']
            network_id = runtime['networks']['wildstone-routing']
            records = load_bounded_json(transport.read('container_inspect', (identifier,)))
            if type(records) is not list or len(records) != 1:
                return unavailable
            record = records[0]
            if (record['Id'] != identifier or record['Config']['Image'] != service['image'] or
                    record['Config']['Labels']['com.docker.compose.project'] != self._request.project_name or
                    record['Config']['Labels']['com.docker.compose.service'] != 'audiobookshelf' or
                    record['State']['Status'] != 'running' or record['State']['Health']['Status'] != 'healthy' or
                    record['HostConfig']['PortBindings'] not in ({}, None)):
                return unavailable
            mounts = record['Mounts']
            expected = {(v['source'], v['target'], not v.get('read_only', False)) for v in service['volumes']}
            if (len(mounts) != len(expected) or
                    any(m['Type'] != 'bind' or type(m['RW']) is not bool for m in mounts) or
                    {(m['Source'], m['Destination'], m['RW']) for m in mounts} != expected):
                return unavailable
            settings = record['NetworkSettings']
            if set(settings['Networks']) != {'wildstone-routing'} or any(
                    value is not None for value in settings['Ports'].values()):
                return unavailable
            attachment = settings['Networks']['wildstone-routing']
            address = ipaddress.IPv4Address(attachment['IPAddress'])
            if (attachment['NetworkID'] != network_id or str(address) != attachment['IPAddress'] or
                    not any(address in ipaddress.IPv4Network(cidr) for cidr in
                            ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16'))):
                return unavailable
            records = load_bounded_json(transport.read('network_inspect', (network_id,)))
            if type(records) is not list or len(records) != 1:
                return unavailable
            network = records[0]
            subnets = [ipaddress.IPv4Network(c['Subnet']) for c in network['IPAM']['Config']
                       if ':' not in c['Subnet']]
            if (network['Id'] != network_id or network['Name'] != 'wildstone-routing' or
                    network['Driver'] != 'bridge' or len(subnets) != 1 or address not in subnets[0] or
                    address in (subnets[0].network_address, subnets[0].broadcast_address) or
                    network['Containers'][identifier]['IPv4Address'] != str(address) + '/' + str(subnets[0].prefixlen)):
                return unavailable
            _probe_abs_status(str(address))
            return {'status': 'available',
                    'host_endpoint': {'address': str(address), 'port': 80, 'network': 'wildstone-routing'},
                    'native_status': 'verified', 'ssh_forward_status': 'unverified',
                    'operator_handoff_usable': False,
                    'local_url': 'http://127.0.0.1:18765',
                    'instructions': 'On your trusted client, replace SSH_USER@SSH_HOST with an authorized SSH login to this Docker host, never a catalog host ID. Verify its host-key fingerprint through a trusted channel; do not disable checking. Keep the tunnel in the foreground while using local_url; Ctrl-C closes it. For a local port conflict choose an unused loopback client port and change 18765 in both command and URL. Fetch fresh status and restart the tunnel after container recreation. The documented loopback SSH-forward software path passed isolated qualification; the host-side native status probe passed, but your actual client SSH connection remains unverified. ssh_forward_status=unverified and operator_handoff_usable=false are per-client observations, not a software qualification failure or a claim that you connected. Require authorized forwarding before connecting; if denied, stop and ask your host operator, do not change server policy or bypass trust checks. Planned HTTPS remains unverified.',
                    'tunnel_command': 'ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:18765:' + str(address) + ':80 SSH_USER@SSH_HOST'}
        except Exception:
            return unavailable
