"""Read-only, point-in-time runtime evidence, NOT installation permission.

Only trusted backend composition supplies catalog/executables/local host facts.
No caller model, renderer callback, endpoint or executable comes from a request.
Snapshots are opaque, process-local and immutable; revalidate observes afresh.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import weakref
from dataclasses import dataclass, fields
from pathlib import Path

from catalog import installation, publication
from catalog.render import RenderBindings, render_catalog_project
from catalog.runtime_transport import BackendConfig, RuntimeTransport, _path
from catalog.schema import BundledCatalog, ValidationError, load_bounded_json, validate_host_id

_ID = re.compile(r'[0-9a-f]{64}\Z')
_IMAGE_ID = re.compile(r'sha256:[0-9a-f]{64}\Z')
_STATES = weakref.WeakKeyDictionary()
_TOKEN = object()
# Process-local equality evidence, not exportable hashes of enumerable secrets.
_EVIDENCE_KEY = os.urandom(32)


def _fingerprint(value):
    return hmac.new(_EVIDENCE_KEY, json.dumps(value, sort_keys=True,
        separators=(',', ':')).encode(), 'sha256').hexdigest()


@dataclass(frozen=True, slots=True, repr=False)
class LocalHost:
    """Backend authority, not request input; daemon ID/name come from enrollment."""
    designated_host: str
    daemon_id: str
    daemon_name: str
    platform: str


class RuntimeSnapshot:
    __slots__ = ('__weakref__',)

    def __new__(cls, token=None, state=None):
        if cls is not RuntimeSnapshot or token is not _TOKEN:
            raise ValidationError('runtime observation refused')
        instance = object.__new__(cls)
        _STATES[instance] = state
        return instance

    def __init__(self, *args):
        pass

    @property
    def outcome(self):
        return _snapshot(self)[0]

    @property
    def reason(self):
        return _snapshot(self)[1]

    def __repr__(self):
        return '<RuntimeSnapshot>'

    def __reduce_ex__(self, protocol):
        raise TypeError('opaque runtime snapshot')


def _snapshot(value):
    if type(value) is not RuntimeSnapshot:
        raise ValidationError('runtime observation refused')
    try:
        return _STATES[value]
    except KeyError:
        raise ValidationError('runtime observation refused') from None


def _refuse():
    raise ValidationError('runtime observation refused')


def _text(value, maximum=1024):
    if type(value) is not str or not 1 <= len(value) <= maximum or any(ord(c) < 32 or ord(c) == 127 for c in value):
        _refuse()
    return value


def _object(value, required, optional=()):
    if type(value) is not dict or not set(required) <= value.keys() or value.keys() - set(required) - set(optional):
        _refuse()
    return value


def _array(value):
    if type(value) is not list or len(value) > 256:
        _refuse()
    return value


def _nullable_array(value):
    return [] if value is None else _array(value)


def _identity(value, image=False):
    if type(value) is not str or (_IMAGE_ID if image else _ID).fullmatch(value) is None:
        _refuse()
    return value


def _json(raw, budget):
    # Whole raw report bounded before splitting/construction. Existing parser
    # rejects duplicates/depth/scalar/count excess. Charge all constructed nodes
    # including deliberately ignored additive fields, never retain raw reports.
    if type(raw) is not bytes or len(raw) > 1024 * 1024:
        _refuse()
    budget.check()
    value = load_bounded_json(raw)
    stack = [value]
    while stack:
        item = stack.pop()
        budget.charge_validation_object()
        if type(item) is dict:
            stack.extend(item.keys())
            stack.extend(item.values())
        elif type(item) is list:
            stack.extend(item)
    budget.check()
    return value


def _lines(raw, budget):
    if len(raw) > 1024 * 1024 or len(raw.splitlines()) > 256:
        _refuse()
    return [_json(line, budget) for line in raw.splitlines()]


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def _host(value, request):
    if type(value) is not LocalHost:
        _refuse()
    copied = tuple(object.__getattribute__(value, f.name) for f in fields(LocalHost))
    for item in copied:
        _text(item, 256)
    validate_host_id(copied[0])
    if copied[0] != request.designated_host or copied[3] != 'linux/amd64':
        _refuse()
    return LocalHost(*copied)


def _path_identity(root):
    # Walk every ancestor no-follow, not only the leaf.
    fd = os.open('/', os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for component in str(root)[1:].split('/'):
            child = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
            os.close(fd)
            fd = child
        info = os.fstat(fd)
        return info.st_dev, info.st_ino, info.st_mode
    finally:
        os.close(fd)


def _render(request, root, transport):
    fd = os.open('catalog-v1.json', os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC,
                 dir_fd=transport._authority.root_fd)
    try:
        metadata = os.fstat(fd)
        if metadata.st_size > 1024 * 1024:
            _refuse()
        transport._budget.charge_file_read(metadata.st_size)
        raw = os.read(fd, 1024 * 1024 + 1)
    finally:
        os.close(fd)
    catalog = BundledCatalog.from_json(raw, root, operation_budget=transport._budget,
        source_root_descriptor=transport._authority.root_fd)
    selection = request.catalog
    entries = [e for e in catalog.projects if (e.catalog_project_id, e.catalog_project_version,
        e.catalog_project_digest) == (selection.id, selection.version, selection.digest)]
    if len(entries) != 1 or entries[0].catalog_project_id != request.project_name:
        _refuse()
    binding = RenderBindings(request.service_id, request.designated_host,
        tuple((b.id, b.path) for b in request.bindings), request.options.timezone)
    rendered = render_catalog_project(entries[0], binding, root / entries[0].template_root,
        runtime_transport=transport)
    model = _json(rendered.file_bytes('compose.rendered.json'), transport._budget)
    transport._authority.revalidate()
    return model, rendered.desired_configuration_sha256


def _api_version(value):
    if type(value) is not str or re.fullmatch(r'1\.[1-9][0-9]{0,2}',value) is None:
        _refuse()
    return int(value.split('.')[1])


def _engine_version(value):
    if type(value) is not str:
        _refuse()
    match = re.fullmatch(r'([0-9]{1,3})\.([0-9]{1,3})\.([0-9]{1,3})(?:\+[A-Za-z0-9._+-]{1,128})?',value)
    if match is None:
        _refuse()
    return tuple(int(part) for part in match.groups())


def _capabilities(transport, host):
    budget = transport._budget
    version = _json(transport.read('version'), budget)
    # Known Docker API version/info extensions are bounded and parsed but
    # excluded from evidence. Only the following capability fields are authority.
    if type(version) is not dict or type(version.get('Server')) is not dict:
        _refuse()
    _object(version, ('Server',), ('Client',))
    server = _object(version['Server'], ('Version','ApiVersion','MinAPIVersion','Os','Arch'),
        ('Platform','Components','KernelVersion','Experimental','BuildTime','GitCommit','GoVersion'))
    if 'Client' in version:
        _object(version['Client'], (), ('Version','ApiVersion','DefaultAPIVersion','GitCommit','GoVersion','Os','Arch','BuildTime','Context','Plugins','Experimental'))
    # Engine >=26 follows bootstrap. API >=1.45 is needed for exact requested
    # Aliases semantics (1.44 included an injected short ID) and includes all
    # inspected fields. See official sources in the field matrix, not fixture
    # version strings. CLI negotiation remains enabled; check its intersection.
    engine = _engine_version(server['Version'])
    maximum = _api_version(server['ApiVersion'])
    minimum = _api_version(server['MinAPIVersion'])
    ceiling = {26:45,27:47,28:51}.get(engine[0])
    if (engine < (26,0,0) or maximum < 45 or minimum > maximum
            or ceiling is not None and maximum > ceiling
            or server['Os'] != 'linux' or server['Arch'] != 'amd64'):
        _refuse()
    client_api = maximum
    if 'Client' in version and 'ApiVersion' in version['Client']:
        client_api = _api_version(version['Client']['ApiVersion'])
    if min(client_api,maximum) < max(45,minimum):
        _refuse()
    info = _json(transport.read('info'), budget)
    _object(info, ('ID','Name','OSType','Architecture'), (
        'Containers','ContainersRunning','ContainersPaused','ContainersStopped','Images','Driver','DriverStatus',
        'Plugins','MemoryLimit','SwapLimit','KernelMemory','KernelMemoryTCP','CpuCfsPeriod','CpuCfsQuota',
        'CPUShares','CPUSet','PidsLimit','IPv4Forwarding','BridgeNfIptables','BridgeNfIp6tables','Debug','NFd',
        'OomKillDisable','NGoroutines','SystemTime','LoggingDriver','CgroupDriver','CgroupVersion','NEventsListener',
        'KernelVersion','OperatingSystem','OSVersion','IndexServerAddress','RegistryConfig','NCPU','MemTotal',
        'GenericResources','DockerRootDir','HttpProxy','HttpsProxy','NoProxy','Labels','ExperimentalBuild',
        'ServerVersion','Runtimes','DefaultRuntime','Swarm','LiveRestoreEnabled','Isolation','InitBinary',
        'ContainerdCommit','RuncCommit','InitCommit','SecurityOptions','ProductLicense','DefaultAddressPools',
        'Warnings','CDISpecDirs','Containerd'))
    if (type(info) is not dict or info.get('ID') != host.daemon_id or info.get('Name') != host.daemon_name
            or info.get('OSType') != 'linux' or info.get('Architecture') not in ('x86_64', 'amd64')):
        _refuse()
    if 'ServerVersion' in info and info['ServerVersion'] != server['Version']:
        _refuse()
    return (host.daemon_id,host.daemon_name,server['Version'],server['ApiVersion'],server['MinAPIVersion'],
        min(client_api,maximum),host.platform)


_SERVICE_OPTIONS = {'image','platform','command','entrypoint','environment','user','volumes','networks','expose','ports',
    'healthcheck','read_only','cap_drop','cap_add','security_opt','tmpfs','restart','mem_limit','cpus','pids_limit','labels'}


def _supported_model(model):
    if set(model) - {'name','networks','services'}:
        _refuse()
    for network in model.get('networks', {}).values():
        if (set(network) - {'external','ipam','name'} or network.get('external') is not True
                or network.get('ipam', {}) != {}):
            _refuse()
    for service in model['services'].values():
        if service.keys() - _SERVICE_OPTIONS or service.get('platform','linux/amd64') != 'linux/amd64':
            _refuse()
        for volume in service.get('volumes', []):
            if volume.get('type') != 'bind' or volume.get('bind') != {'create_host_path':False}:
                _refuse()
        _desired_ports(service)


def _pass(transport, host, model):
    _supported_model(model)
    capability = _capabilities(transport, host)
    budget = transport._budget
    networks = _lines(transport.read('network_list'), budget)
    ids = []
    names = []
    for record in networks:
        _object(record, ('ID', 'Name', 'Driver', 'Scope'), ('CreatedAt','IPv6','Internal','Labels'))
        ids.append(_identity(record['ID']))
        names.append(_text(record['Name']))
        _text(record['Driver']); _text(record['Scope'])
    if len(ids) != len(set(ids)) or len(names) != len(set(names)):
        _refuse()
    required = model.get('networks', {})
    selected = []
    for network in required.values():
        if network.get('external') is not True or type(network.get('name')) is not str:
            _refuse()
        matches = [r for r in networks if r['Name'] == network['name']]
        if len(matches) != 1:
            _refuse()
        selected.append(matches[0]['ID'])
    inspected = _array(_json(transport.read('network_inspect', tuple(selected)), budget)) if selected else []
    if len(inspected) != len(selected):
        _refuse()
    net_evidence = []
    for record in inspected:
        if (type(record) is not dict or record.get('Id') not in selected or record.get('Name') not in names
                or record.get('Driver') != 'bridge' or record.get('Scope') != 'local'
                or record.get('Internal') is not False or record.get('Ingress') is not False):
            _refuse()
        _object(record, ('Id','Name','Driver','Scope','Internal','Ingress','Labels','Options','IPAM','Containers'),
            ('Created','EnableIPv4','EnableIPv6','Attachable','ConfigFrom','ConfigOnly','Peers','Services','Status'))
        row = next((r for r in networks if r['ID'] == record['Id']), None)
        if row is None or any(record[k] != row[k] for k in ('Name','Driver','Scope')):
            _refuse()
        _labels(record['Labels']); _labels(record['Options'])
        for key in ('Internal','Ingress','EnableIPv4','EnableIPv6','Attachable','ConfigOnly'):
            if key in record and type(record[key]) is not bool:
                _refuse()
        ipam = _object(record['IPAM'], ('Driver','Options','Config'))
        _text(ipam['Driver'])
        _labels(ipam['Options'])
        for address in _nullable_array(ipam['Config']):
            _object(address, (), ('Subnet','IPRange','Gateway','AuxiliaryAddresses'))
            for key,value in address.items():
                if key == 'AuxiliaryAddresses':
                    _labels(value)
                else:
                    _text(value)
        _field_shapes(record,_NETWORK_SHAPES)
        if record.get('ConfigOnly',False) or record.get('ConfigFrom',{}).get('Network',''):
            _refuse()
        endpoints = record['Containers']
        if type(endpoints) is not dict or len(endpoints) > 256:
            _refuse()
        for identity, endpoint in endpoints.items():
            _identity(identity)
            _object(endpoint, ('Name','EndpointID','MacAddress','IPv4Address','IPv6Address'))
            _text(endpoint['Name']); _identity(endpoint['EndpointID'])
            for key in ('MacAddress','IPv4Address','IPv6Address'):
                if type(endpoint[key]) is not str:
                    _refuse()
        net_evidence.append((record['Id'], record['Name'], _fingerprint({k:v for k,v in record.items() if k not in ('Containers','Created')})))
    if len({n[0] for n in net_evidence}) != len(selected):
        _refuse()
    references = tuple(sorted({s['image'] for s in model['services'].values()}))
    images = _array(_json(transport.read('image_inspect', references), budget))
    if len(images) != len(references):
        _refuse()
    image_evidence = []
    for image in images:
        _object(image, ('Id','RepoDigests','Os','Architecture'), ('RepoTags','Parent','Comment','Created','DockerVersion',
            'Author','Config','Variant','OsVersion','Size','VirtualSize','GraphDriver','RootFS','Metadata','Descriptor','Manifests'))
        if image.get('Config') is not None:
            if type(image['Config']) is not dict:
                _refuse()
            _configuration(dict(image['Config'], Image='immutable-image', Labels=image['Config'].get('Labels')), {})
        if type(image) is not dict or image.get('Os') != 'linux' or image.get('Architecture') != 'amd64':
            _refuse()
        identity = _identity(image.get('Id'), True)
        digests = _array(image.get('RepoDigests'))
        if not digests or len(digests) != len(set(digests)) or any(type(d) is not str or re.fullmatch(r'[a-z0-9][a-z0-9._:/-]{0,239}@sha256:[0-9a-f]{64}', d) is None for d in digests):
            _refuse()
        image_evidence.append((identity, tuple(sorted(digests)), _fingerprint(image.get('Config'))))
    if any(sum(ref in e[1] for e in image_evidence) != 1 for ref in references):
        _refuse()
    outcome, target_evidence = _containers(transport, model, inspected, images)
    return outcome, (capability, tuple(sorted(net_evidence)), tuple(sorted(image_evidence)), target_evidence)


def _labels(value):
    if value is None:
        return {}
    if type(value) is not dict or len(value) > 256:
        _refuse()
    for key, item in value.items():
        _text(key)
        if type(item) is not str or len(item) > 4096 or '\0' in item:
            _refuse()
    return value


def _port_number(value):
    if type(value) is not str or re.fullmatch(r'[1-9][0-9]{0,4}', value) is None or int(value) > 65535:
        _refuse()
    return int(value)


def _ports(value):
    import ipaddress
    if value is None:
        return ()
    if type(value) is not dict or len(value) > 256:
        _refuse()
    result = []
    for key, bindings in value.items():
        if type(key) is not str or re.fullmatch(r'[1-9][0-9]{0,4}/(?:tcp|udp|sctp)', key) is None:
            _refuse()
        target, protocol = key.split('/')
        _port_number(target)
        if bindings is None:
            continue
        for binding in _array(bindings):
            _object(binding, ('HostIp', 'HostPort'))
            address = binding['HostIp']
            if type(address) is not str:
                _refuse()
            if address:
                ipaddress.ip_address(address)
            result.append((address or '0.0.0.0', _port_number(binding['HostPort']), protocol, int(target)))
    if len(result) != len(set(result)):
        _refuse()
    return tuple(sorted(result))


def _state(value):
    _field_shapes(value,_STATE_SHAPES)
    _object(value, ('Status','Running','Paused','Restarting','Dead','ExitCode'),
        ('Pid','OOMKilled','Error','StartedAt','FinishedAt','Health'))
    status = value['Status']
    if status not in ('created','running','paused','restarting','removing','exited','dead'):
        _refuse()
    for key in ('Running','Paused','Restarting','Dead'):
        if type(value[key]) is not bool:
            _refuse()
    if type(value['ExitCode']) is not int or not 0 <= value['ExitCode'] <= 255:
        _refuse()
    expected = {'created':(False,False,False,False),'running':(True,False,False,False),
        'paused':(True,True,False,False),'restarting':(True,False,True,False),
        'exited':(False,False,False,False),'dead':(False,False,False,True)}
    if status in expected and tuple(value[k] for k in ('Running','Paused','Restarting','Dead')) != expected[status]:
        _refuse()
    for key in ('Pid',):
        if key in value and (type(value[key]) is not int or not 0 <= value[key] <= 2147483647):
            _refuse()
    if 'OOMKilled' in value and type(value['OOMKilled']) is not bool:
        _refuse()
    for key in ('Error','StartedAt','FinishedAt'):
        if key in value and type(value[key]) is not str:
            _refuse()
    regular_running = status in ('running','paused')
    if regular_running and (value.get('OOMKilled',False) or value['ExitCode'] != 0 or value.get('Error','')):
        _refuse()
    if 'Pid' in value:
        if regular_running and value['Pid'] == 0 or not value['Running'] and value['Pid'] != 0:
            _refuse()
    started,finished = value.get('StartedAt'),value.get('FinishedAt')
    if regular_running and (started is not None and started.startswith('0001-')
            or finished is not None and not finished.startswith('0001-')):
        _refuse()
    if started and finished and not started.startswith('0001-') and not finished.startswith('0001-'):
        from datetime import datetime
        if datetime.fromisoformat(finished.replace('Z','+00:00')) < datetime.fromisoformat(started.replace('Z','+00:00')):
            _refuse()
    health = value.get('Health')
    health_status = None
    if health is not None:
        _object(health, ('Status','FailingStreak','Log'))
        health_status = health['Status']
        if health_status not in ('starting','healthy','unhealthy') or type(health['FailingStreak']) is not int or not 0 <= health['FailingStreak'] <= 2147483647:
            _refuse()
        for log in _array(health['Log']):
            _object(log, ('Start','End','ExitCode','Output'))
            _text(log['Start']); _text(log['End'])
            if type(log['ExitCode']) is not int or type(log['Output']) is not str:
                _refuse()
        if health_status == 'healthy' and health['FailingStreak'] != 0:
            _refuse()
    return status, health_status


def _mounts(value):
    records = []
    targets = []
    for mount in _array(value):
        _field_shapes(mount,_MOUNT_SHAPES)
        _object(mount, ('Type','Source','Destination','Mode','RW','Propagation'), ('Name','Driver','SubPath'))
        if mount['Type'] not in ('bind','volume','tmpfs','image') or type(mount['RW']) is not bool:
            _refuse()
        for key in ('Source','Destination'):
            _text(mount[key])
        if type(mount['Mode']) is not str or type(mount['Propagation']) is not str:
            _refuse()
        targets.append(mount['Destination'])
        records.append((mount['Type'],mount['Source'],mount['Destination'],not mount['RW'],mount['Propagation']))
    if len(targets) != len(set(targets)):
        _refuse()
    return tuple(sorted(records))


def _environment(value):
    result = {}
    for entry in _array(value):
        if type(entry) is not str or '=' not in entry:
            _refuse()
        key, item = entry.split('=',1)
        if re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*',key) is None or key in result:
            _refuse()
        result[key] = item
    return result


def _desired_ports(service):
    result = []
    for port in service.get('ports', []):
        if type(port) is not dict or 'published' not in port:
            _refuse()  # Ephemeral host ports cannot be exact reviewed identity.
        published = _port_number(port['published'])
        target = port['target']
        if type(target) is not int or not 1 <= target <= 65535:
            _refuse()
        result.append((port.get('host_ip','0.0.0.0'),published,port.get('protocol','tcp'),target))
    return tuple(sorted(result))


# Deliberate API-1.45+ HostConfig defaults for the reviewed profile. Anything new or nondefault
# is configuration drift, not an ignored security option. These are runtime API
# defaults, not another Compose representation.
_HOST_DEFAULTS = {
    'AutoRemove':False,'VolumeDriver':'','VolumesFrom':None,'ConsoleSize':[0,0],
    'Annotations':None,'LogConfig':{'Type':'json-file','Config':{}},
    'CgroupnsMode':'private','PublishAllPorts':False,'Dns':[],'DnsOptions':[],
    'DnsSearch':[],'ExtraHosts':None,'GroupAdd':None,'IpcMode':'private',
    'Cgroup':'','Links':None,'OomScoreAdj':0,'PidMode':'','UTSMode':'','UsernsMode':'',
    'ShmSize':67108864,'Runtime':'runc','Isolation':'','CpuShares':0,'CpuPeriod':0,
    'CpuQuota':0,'CpuRealtimePeriod':0,'CpuRealtimeRuntime':0,'CpusetCpus':'',
    'CpusetMems':'','BlkioWeight':0,'BlkioWeightDevice':[], 'BlkioDeviceReadBps':[],
    'BlkioDeviceWriteBps':[],'BlkioDeviceReadIOps':[],'BlkioDeviceWriteIOps':[],
    'Devices':[],'DeviceCgroupRules':None,'DeviceRequests':None,'MemoryReservation':0,
    'MemorySwappiness':None,'OomKillDisable':False,'Init':None,'Ulimits':None,
    'CpuCount':0,'CpuPercent':0,'IOMaximumIOps':0,'IOMaximumBandwidth':0,
    'MaskedPaths':['/proc/asound','/proc/acpi','/proc/interrupts','/proc/kcore',
        '/proc/keys','/proc/latency_stats','/proc/timer_list','/proc/timer_stats',
        '/proc/sched_debug','/proc/scsi','/sys/firmware','/sys/devices/virtual/powercap'],
    'ReadonlyPaths':['/proc/bus','/proc/fs','/proc/irq','/proc/sys','/proc/sysrq-trigger'],
}
_HOST_CHECKED = {'Mounts','Binds','PortBindings','ReadonlyRootfs','CapDrop','CapAdd','Privileged',
    'SecurityOpt','NetworkMode','Tmpfs','RestartPolicy','Memory','NanoCpus','PidsLimit','MemorySwap'}


def _same(left, right):
    return json.dumps(left,sort_keys=True,separators=(',',':')) == json.dumps(right,sort_keys=True,separators=(',',':'))


def _host_mounts(value):
    result = []
    targets = set()
    for mount in _array(value):
        _field_shapes(mount,_HOST_MOUNT_SHAPES)
        _object(mount, ('Type','Source','Target'), ('ReadOnly','Consistency','BindOptions','VolumeOptions','TmpfsOptions','ImageOptions'))
        if mount['Type'] not in ('bind','volume','tmpfs','image') or type(mount.get('ReadOnly',False)) is not bool:
            _refuse()
        _text(mount['Source']); _text(mount['Target'])
        if mount['Target'] in targets:
            _refuse()
        targets.add(mount['Target'])
        options = mount.get('BindOptions', {})
        _object(options, (), ('Propagation','NonRecursive','CreateMountpoint','ReadOnlyNonRecursive','ReadOnlyForceRecursive'))
        if any(type(v) is not bool for k,v in options.items() if k != 'Propagation'):
            _refuse()
        if 'Propagation' in options:
            _text(options['Propagation'])
        for key in ('VolumeOptions','TmpfsOptions','ImageOptions'):
            if key in mount and type(mount[key]) is not dict:
                _refuse()
        result.append((mount, options))
    return result


def _configuration(config, host):
    _field_shapes(config,_CONFIG_SHAPES)
    _field_shapes(host,_HOST_SHAPES)
    _object(config, ('Image','Labels'), ('Hostname','Domainname','User','AttachStdin','AttachStdout','AttachStderr',
        'ExposedPorts','Tty','OpenStdin','StdinOnce','Env','Cmd','Healthcheck','ArgsEscaped','Volumes','WorkingDir',
        'Entrypoint','NetworkDisabled','MacAddress','OnBuild','StopSignal','StopTimeout','Shell'))
    _text(config['Image'])
    _labels(config['Labels'])
    for key in ('Hostname','Domainname','User','WorkingDir','MacAddress','StopSignal'):
        if key in config and type(config[key]) is not str:
            _refuse()
    for key in ('AttachStdin','AttachStdout','AttachStderr','Tty','OpenStdin','StdinOnce','ArgsEscaped','NetworkDisabled'):
        if key in config and type(config[key]) is not bool:
            _refuse()
    _environment(_nullable_array(config.get('Env')))
    for key in ('Cmd','Entrypoint','Shell','OnBuild'):
        if config.get(key) is not None:
            for argument in _array(config[key]):
                if type(argument) is not str:
                    _refuse()
    if config.get('Healthcheck') is not None:
        check = _object(config['Healthcheck'], ('Test',), ('Interval','Timeout','StartPeriod','StartInterval','Retries'))
        for argument in _array(check['Test']):
            if type(argument) is not str:
                _refuse()
        for key, item in check.items():
            if key != 'Test' and (type(item) is not int or not 0 <= item <= 9223372036854775807):
                _refuse()
    if type(host) is not dict or host.keys() - _HOST_CHECKED - _HOST_DEFAULTS.keys():
        _refuse()
    _host_mounts(host.get('Mounts', []))
    for key in ('ReadonlyRootfs','Privileged'):
        if key in host and type(host[key]) is not bool:
            _refuse()
    for key in ('Memory','NanoCpus','PidsLimit','MemorySwap'):
        if host.get(key) is not None and (type(host[key]) is not int or not -1 <= host[key] <= 9223372036854775807):
            _refuse()
    for key in ('CapDrop','CapAdd','SecurityOpt','Binds'):
        if host.get(key) is not None:
            for item in _array(host[key]):
                _text(item)
    for key in ('Tmpfs',):
        if host.get(key) is not None:
            if type(host[key]) is not dict:
                _refuse()
            for source, options in host[key].items():
                _text(source); _text(options)
    if 'RestartPolicy' in host:
        policy = _object(host['RestartPolicy'], ('Name','MaximumRetryCount'))
        if policy['Name'] not in ('no','always','unless-stopped','on-failure') or type(policy['MaximumRetryCount']) is not int or not 0 <= policy['MaximumRetryCount'] <= 2147483647:
            _refuse()
    for key, default in _HOST_DEFAULTS.items():
        if key in host and default is not None and type(host[key]) is not type(default):
            _refuse()
    _ports(host.get('PortBindings'))


def _duration(value):
    if type(value) is not str or re.fullmatch(r'[1-9][0-9]{0,5}s',value) is None:
        _refuse()
    return int(value[:-1])*1000000000


def _desired_health(service, base):
    check = service.get('healthcheck')
    if check is None:
        return base.get('Healthcheck')
    if check.keys() - {'test','interval','timeout','start_period','start_interval','retries'}:
        _refuse()
    return {'Test':check['test'],**{runtime:_duration(check[key]) for key,runtime in
        (('interval','Interval'),('timeout','Timeout'),('start_period','StartPeriod'),('start_interval','StartInterval'))
        if key in check},'Retries':check.get('retries',0)}


def _restart_policy(service):
    value = service.get('restart','no')
    match = re.fullmatch(r'on-failure:([1-9][0-9]{0,8})',value)
    if match:
        return {'Name':'on-failure','MaximumRetryCount':int(match[1])}
    if value not in ('no','always','unless-stopped','on-failure'):
        _refuse()
    return {'Name':value,'MaximumRetryCount':0}


def _effective_config_matches(container, service, image):
    config = container['Config']
    base = image.get('Config') or {}
    expected = {key:base.get(key,default) for key,default in (
        ('User',''),('WorkingDir',''),('StopSignal',''),('StopTimeout',None),
        ('Shell',None),('OnBuild',None),('Volumes',None),('ArgsEscaped',False))}
    expected.update(Image=service['image'],Hostname=container['Id'][:12],Domainname='',MacAddress='',
        AttachStdin=False,AttachStdout=True,AttachStderr=True,Tty=False,OpenStdin=False,StdinOnce=False,NetworkDisabled=False)
    if service.get('user'):
        expected['User'] = service['user']
    for key,source in (('Cmd','command'),('Entrypoint','entrypoint')):
        expected[key] = service.get(source) if service.get(source) is not None else base.get(key)
    exposed = dict(base.get('ExposedPorts') or {})
    for port in service.get('expose',[]):
        exposed[port if '/' in port else port+'/tcp'] = {}
    for port in service.get('ports',[]):
        exposed[str(port['target'])+'/'+port.get('protocol','tcp')] = {}
    expected['ExposedPorts'] = exposed or None
    for key,value in expected.items():
        fallback = False if _CONFIG_SHAPES[key] == 'bool' else '' if _CONFIG_SHAPES[key] == 'string' else None
        observed = config.get(key,fallback)
        if key in ('ExposedPorts','Volumes'):
            observed = observed or None
            value = value or None
        if not _same(observed,value):
            return False
    environment = _environment(_nullable_array(base.get('Env')))
    environment.update(service.get('environment',{}))
    if _environment(_nullable_array(config.get('Env'))) != environment:
        return False
    desired_health = _desired_health(service,base)
    actual_health = config.get('Healthcheck')
    if desired_health is None:
        if actual_health not in (None,{}):
            return False
    elif (actual_health is None or actual_health.get('Test') != desired_health['Test']
            or any(actual_health.get(key,0) != desired_health.get(key,0)
                for key in ('Interval','Timeout','StartPeriod','StartInterval','Retries'))):
        return False
    labels = config['Labels']
    reviewed_labels = dict(base.get('Labels') or {})
    reviewed_labels.update(service.get('labels',{}))
    if any(labels.get(key) != value for key,value in reviewed_labels.items()):
        return False
    generated_labels = {'com.docker.compose.'+key for key in ('project','service','oneoff','container-number',
        'config-hash','version','project.working_dir','project.config_files','project.environment_file',
        'depends_on','image','replace','slug')}
    if set(labels) - generated_labels - set(reviewed_labels):
        return False
    if 'com.docker.compose.image' in labels and labels['com.docker.compose.image'] != image['Id']:
        return False
    command = (expected['Entrypoint'] or [])+(expected['Cmd'] or [])
    if 'Path' in container and container['Path'] != (command[0] if command else ''):
        return False
    if 'Args' in container and container['Args'] != command[1:]:
        return False
    if container.get('AppArmorProfile','') not in ('','docker-default'):
        return False
    if container.get('MountLabel','') != '' or container.get('ProcessLabel','') != '':
        return False
    for mount in container['Mounts']:
        if (mount['Mode'] not in ('','rw' if mount['RW'] else 'ro')
                or any(mount.get(key,'') != '' for key in ('Name','Driver','SubPath'))):
            return False
    return True


def _matches(container, service, image, networks):
    config, host = container['Config'], container['HostConfig']
    if host.keys() - _HOST_CHECKED - _HOST_DEFAULTS.keys():
        return False
    if any(not _same(value,_HOST_DEFAULTS[key]) for key,value in host.items() if key in _HOST_DEFAULTS):
        return False
    if 'MemorySwap' in host and not _same(host['MemorySwap'],2*host.get('Memory',0)):
        return False
    # Exact supported model vocabulary: never silently ignore a future Compose
    # option when asserting health. Existing full-model renderer is authority.
    if service.keys() - _SERVICE_OPTIONS:
        _refuse()
    expected_mounts = []
    for volume in service.get('volumes', []):
        if volume.get('type') != 'bind' or volume.get('bind') != {'create_host_path':False}:
            _refuse()
        expected_mounts.append(('bind',volume['source'],volume['target'],volume.get('read_only',False),'rprivate'))
    if _mounts(container['Mounts']) != tuple(sorted(expected_mounts)):
        return False
    if host.get('Binds') not in (None, []) or host.get('VolumesFrom') not in (None, []):
        return False
    actual_mounts = []
    for mount in _array(host.get('Mounts', [])):
        _object(mount, ('Type','Source','Target'), ('ReadOnly','Consistency','BindOptions'))
        options = mount.get('BindOptions', {})
        _object(options, (), ('Propagation','NonRecursive','CreateMountpoint','ReadOnlyNonRecursive','ReadOnlyForceRecursive'))
        if any(type(v) is not bool for k,v in options.items() if k != 'Propagation'):
            _refuse()
        if options.get('CreateMountpoint', False) or any(options.get(k,False) for k in ('NonRecursive','ReadOnlyNonRecursive','ReadOnlyForceRecursive')):
            return False
        if type(mount.get('ReadOnly',False)) is not bool:
            _refuse()
        actual_mounts.append((mount['Type'],mount['Source'],mount['Target'],mount.get('ReadOnly',False),options.get('Propagation','rprivate')))
    if tuple(sorted(actual_mounts)) != tuple(sorted(expected_mounts)):
        return False
    reference = service['image']
    if config['Image'] != reference or container['Image'] != image['Id']:
        return False
    if not _effective_config_matches(container,service,image):
        return False
    for runtime_key, model_key, default in (('ReadonlyRootfs','read_only',False),('CapDrop','cap_drop',[]),
            ('CapAdd','cap_add',[]),('SecurityOpt','security_opt',[])):
        observed = host.get(runtime_key)
        if observed is None and type(default) is list:
            observed = []
        if observed != service.get(model_key, default):
            return False
    if host.get('Privileged') is not False:
        return False
    if host.get('Memory',0) != int(service.get('mem_limit',0)) or host.get('NanoCpus',0) != int(service.get('cpus',0)*1000000000) or host.get('PidsLimit') != service.get('pids_limit'):
        return False
    expected_tmpfs = dict(v.split(':',1) for v in service.get('tmpfs', []))
    if (host.get('Tmpfs') or {}) != expected_tmpfs:
        return False
    if not _same(host.get('RestartPolicy',{'Name':'no','MaximumRetryCount':0}),_restart_policy(service)):
        return False
    actual_networks = container['NetworkSettings']['Networks']
    required_networks = {networks[key]['name'] for key in service.get('networks', {})}
    if set(actual_networks) != required_networks or host.get('NetworkMode') not in required_networks:
        return False
    if not _network_matches(container,service,networks):
        return False
    if _ports(host.get('PortBindings')) != _desired_ports(service):
        return False
    if any(config['Labels'].get(k) != v for k,v in service.get('labels', {}).items()):
        return False
    return True


# Closed operational API grammar; see the pre-implementation field matrix.
# These tables describe Docker read reports, never a second Compose model.
_CONFIG_SHAPES = {
    **{key:'string' for key in ('Image','Hostname','Domainname','User','WorkingDir','MacAddress','StopSignal')},
    **{key:'bool' for key in ('AttachStdin','AttachStdout','AttachStderr','Tty','OpenStdin','StdinOnce','ArgsEscaped','NetworkDisabled')},
    **{key:('nullable',('list','string')) for key in ('Cmd','Entrypoint','Shell','OnBuild')},
    'Labels':('nullable',('map','string')),'Env':('nullable','environment'),
    'ExposedPorts':('nullable','port-set'),'Volumes':('nullable','volume-set'),
    'StopTimeout':('nullable','uint'),'Healthcheck':('nullable',('record',{
        'Test':('list','string'),'Interval':'uint','Timeout':'uint','StartPeriod':'uint','StartInterval':'uint','Retries':'uint'})),
}
_STATE_SHAPES = {
    'Status':'text','Running':'bool','Paused':'bool','Restarting':'bool','Dead':'bool','ExitCode':'uint',
    'Pid':'uint','OOMKilled':'bool','Error':'string','StartedAt':'timestamp','FinishedAt':'timestamp',
    'Health':('nullable',('record',{'Status':'text','FailingStreak':'uint','Log':('list',('record',{
        'Start':'timestamp','End':'timestamp','ExitCode':'int','Output':'string'}))})),
}
_CONTAINER_SHAPES = {'Id':'id','Name':'text','Image':'image-id','Platform':'text','Path':'string',
    'Args':('list','string'),'RestartCount':'uint','AppArmorProfile':'string','MountLabel':'string',
    'ProcessLabel':'string','Created':'timestamp'}
_MOUNT_SHAPES = {**{key:'string' for key in ('Type','Source','Destination','Mode','Propagation','Name','Driver','SubPath')},'RW':'bool'}
_HOST_MOUNT_SHAPES = {
    **{key:'string' for key in ('Type','Source','Target','Consistency')},'ReadOnly':'bool',
    'BindOptions':('record',{'Propagation':'string','NonRecursive':'bool','CreateMountpoint':'bool',
        'ReadOnlyNonRecursive':'bool','ReadOnlyForceRecursive':'bool'}),
    'VolumeOptions':('record',{'NoCopy':'bool','Labels':('nullable',('map','string')),
        'Subpath':'string','DriverConfig':('record',{'Name':'string','Options':('nullable',('map','string'))})}),
    'TmpfsOptions':('record',{'SizeBytes':'uint','Mode':'uint','Options':('list',('list','string'))}),
    'ImageOptions':('record',{'Subpath':'string'}),
}
_HOST_SHAPES = {key:('bool' if type(value) is bool else 'string' if type(value) is str
    else 'int' if type(value) is int else ('list','string'))
    for key,value in _HOST_DEFAULTS.items() if value is not None}
_HOST_SHAPES.update({
    **{key:('nullable',('list','string')) for key in ('VolumesFrom','ExtraHosts','GroupAdd','Links','DeviceCgroupRules','Ulimits','Binds','CapAdd','CapDrop','SecurityOpt')},
    'Annotations':('nullable',('map','string')),'ConsoleSize':'pair',
    'LogConfig':('record',{'Type':'string','Config':('map','string')}),
    'MemorySwappiness':('nullable','swappiness'),'Init':('nullable','bool'),
    'DeviceRequests':('nullable',('list',('record',{'Driver':'string','Count':'int','DeviceIDs':('nullable',('list','string')),
        'Capabilities':('list',('list','string')),'Options':('nullable',('map','string'))}))),
    'Ulimits':('nullable',('list',('record',{'Name':'text','Hard':'int','Soft':'int'}))),
    'Devices':('list',('record',{'PathOnHost':'text','PathInContainer':'text','CgroupPermissions':'text'})),
    'BlkioWeightDevice':('list',('record',{'Path':'text','Weight':'uint'})),
    **{key:('list',('record',{'Path':'text','Rate':'uint'})) for key in ('BlkioDeviceReadBps','BlkioDeviceWriteBps','BlkioDeviceReadIOps','BlkioDeviceWriteIOps')},
    'Mounts':('list',('record',_HOST_MOUNT_SHAPES)),'PortBindings':'ports',
    'ReadonlyRootfs':'bool','Privileged':'bool','NetworkMode':'text','Tmpfs':('nullable',('map','string')),
    'RestartPolicy':('record',{'Name':'text','MaximumRetryCount':'uint'}),
    'Memory':'uint','NanoCpus':'uint','PidsLimit':('nullable','int'),'MemorySwap':'int',
})


_ATTACHMENT_SHAPES = {
    'NetworkID':'id','EndpointID':'id0','IPAMConfig':('nullable',('record',{
        'IPv4Address':'ip4','IPv6Address':'ip6','LinkLocalIPs':('nullable',('list','ip'))})),
    'Links':('nullable',('list','text')),'Aliases':('nullable',('list','text')),
    'DNSNames':('nullable',('unique','text')),'DriverOpts':('nullable',('map','string')),
    'GwPriority':'int','MacAddress':'mac','Gateway':'ip4','IPAddress':'ip4',
    'IPPrefixLen':'prefix4','IPv6Gateway':'ip6','GlobalIPv6Address':'ip6','GlobalIPv6PrefixLen':'prefix6',
}
_ASSIGNED = frozenset(('MacAddress','Gateway','IPAddress','IPPrefixLen','IPv6Gateway','GlobalIPv6Address','GlobalIPv6PrefixLen'))
_SETTINGS_SHAPES = {
    'Networks':('map',('record',_ATTACHMENT_SHAPES)),'Ports':'ports',
    'SandboxID':'id0','SandboxKey':'string','Bridge':'string','HairpinMode':'bool',
    'LinkLocalIPv6Address':'ip6','LinkLocalIPv6PrefixLen':'prefix6',
    'SecondaryIPAddresses':('nullable',('list',('record',{'Addr':'ip4','PrefixLen':'prefix4'}))),
    'SecondaryIPv6Addresses':('nullable',('list',('record',{'Addr':'ip6','PrefixLen':'prefix6'}))),
    'EndpointID':'id0','Gateway':'ip4','GlobalIPv6Address':'ip6','GlobalIPv6PrefixLen':'prefix6',
    'IPAddress':'ip4','IPPrefixLen':'prefix4','IPv6Gateway':'ip6','MacAddress':'mac',
}
_NETWORK_SHAPES = {
    'Id':'id','Name':'text','Driver':'text','Scope':'text','Internal':'bool','Ingress':'bool',
    'EnableIPv4':'bool','EnableIPv6':'bool','Attachable':'bool','ConfigOnly':'bool',
    'Labels':('nullable',('map','string')),'Options':('nullable',('map','string')),
    'IPAM':('record',{'Driver':'text','Options':('nullable',('map','string')),
        'Config':('nullable',('list',('record',{'Subnet':'cidr','IPRange':'cidr','Gateway':'ip',
            'AuxiliaryAddresses':('map','ip')})))}),
    'ConfigFrom':('record',{'Network':'string'}),'Created':'timestamp',
    'Containers':('map',('record',{'Name':'text','EndpointID':'id','MacAddress':'mac',
        'IPv4Address':'cidr4','IPv6Address':'cidr6'})),
    'Peers':'unsupported','Services':'unsupported','Status':'unsupported',
}


def _shape(value, specification):
    import ipaddress
    from datetime import datetime
    if type(specification) is tuple:
        kind, child = specification
        if kind == 'nullable':
            if value is not None:
                _shape(value,child)
        elif kind in ('list','unique'):
            for item in _array(value):
                _shape(item,child)
            if kind == 'unique' and len(value) != len(set(value)):
                _refuse()
        elif kind == 'map':
            if type(value) is not dict or len(value) > 256:
                _refuse()
            for key,item in value.items():
                _text(key)
                _shape(item,child)
        elif kind == 'record':
            _field_shapes(value,child)
        else:
            _refuse()
        return
    if specification in ('string','text','timestamp','mac','ip','ip4','ip6','cidr','cidr4','cidr6','id','id0'):
        if type(value) is not str or len(value) > 4096 or '\0' in value:
            _refuse()
        if specification == 'text':
            _text(value)
        elif specification in ('id','id0'):
            if value or specification == 'id':
                _identity(value)
        elif specification == 'timestamp':
            if re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,9})?(?:Z|[+-][0-9]{2}:[0-9]{2})',value) is None:
                _refuse()
            datetime.fromisoformat(value.replace('Z','+00:00'))
        elif specification == 'mac' and value:
            if re.fullmatch(r'(?:[0-9a-f]{2}:){5}[0-9a-f]{2}',value) is None:
                _refuse()
        elif specification.startswith(('ip','cidr')) and value:
            address = ipaddress.ip_interface(value) if specification.startswith('cidr') else ipaddress.ip_address(value)
            if specification[-1:] in ('4','6') and address.version != int(specification[-1]):
                _refuse()
            if not specification.startswith('cidr') and '/' in value:
                _refuse()
        return
    if specification == 'image-id':
        _identity(value,True)
    elif specification in ('port-set','volume-set'):
        if type(value) is not dict or len(value) > 256:
            _refuse()
        for key,item in value.items():
            if type(item) is not dict or item:
                _refuse()
            if specification == 'port-set':
                _ports({key:None})
            else:
                installation._canonical_absolute_path(key)
    elif specification == 'environment':
        _environment(value)
    elif specification == 'pair':
        if len(_array(value)) != 2:
            _refuse()
        for item in value:
            _shape(item,'uint')
    elif specification == 'swappiness':
        if type(value) is not int or not 0 <= value <= 100:
            _refuse()
    elif specification in ('int','uint','prefix4','prefix6'):
        maximum = 32 if specification == 'prefix4' else 128 if specification == 'prefix6' else 9223372036854775807
        minimum = -9223372036854775808 if specification == 'int' else 0
        if type(value) is not int or not minimum <= value <= maximum:
            _refuse()
    elif specification == 'bool':
        if type(value) is not bool:
            _refuse()
    elif specification == 'ports':
        _ports(value)
    elif specification == 'unsupported':
        if value is not None and value != {} and value != []:
            _refuse()
    else:
        _refuse()


def _field_shapes(value, shapes):
    if type(value) is not dict or len(value) > 256 or value.keys() - shapes.keys():
        _refuse()
    for key,item in value.items():
        _shape(item,shapes[key])


def _attachment_evidence(value):
    # Requested IPAM/links/options/aliases are stable config. The engine's
    # assigned addresses are explicitly volatile; endpoint identity is not.
    return {key:item for key,item in value.items() if key not in _ASSIGNED}


def _settings_evidence(settings):
    return (settings.get('SandboxID'),settings.get('SandboxKey'),settings['Ports'],
        {key:_attachment_evidence(value) for key,value in settings['Networks'].items()})


def _container_evidence(container):
    state = {key:value for key,value in container['State'].items() if key not in ('Health','Error')}
    if container['State'].get('Health') is not None:
        state['Health'] = {key:value for key,value in container['State']['Health'].items() if key != 'Log'}
    return ({key:value for key,value in container.items() if key in _CONTAINER_SHAPES},
        container['Config'],container['HostConfig'],container['Mounts'],state,
        _settings_evidence(container['NetworkSettings']))


def _network_matches(container, service, networks):
    actual = container['NetworkSettings']['Networks']
    project = container['Config']['Labels']['com.docker.compose.project']
    service_name = container['Config']['Labels']['com.docker.compose.service']
    generated = project+'-'+service_name+'-1'
    if container['Name'] != '/'+generated:
        return False
    for key, configuration in service.get('networks', {}).items():
        configuration = configuration or {}
        if configuration.keys() - {'aliases'}:
            _refuse()  # Static addresses, driver options and links not reviewed here.
        attachment = actual[networks[key]['name']]
        aliases = [generated,service_name,*configuration.get('aliases',[])]
        unique_aliases = list(dict.fromkeys(aliases))
        # Docker reports may preserve explicitly requested duplicate aliases.
        # Only these exact generated lists are accepted, never a subset/superset.
        if attachment.get('Aliases') not in (aliases,unique_aliases):
            return False
        expected_dns = list(dict.fromkeys([generated,*aliases,container['Id'][:12],
            container['Config'].get('Hostname',container['Id'][:12])]))
        if 'DNSNames' in attachment and attachment['DNSNames'] != expected_dns:
            return False
        if attachment.get('Links') not in (None,[]) or attachment.get('DriverOpts') not in (None,{}):
            return False
        ipam = attachment.get('IPAMConfig') or {}
        if (ipam.get('IPv4Address','') != '' or ipam.get('IPv6Address','') != ''
                or ipam.get('LinkLocalIPs') not in (None,[]) or attachment.get('GwPriority',0) != 0):
            return False
    return True


def _containers(transport, model, networks, images):
    budget = transport._budget
    listing = _lines(transport.read('container_list'), budget)
    listed = {}
    for row in listing:
        _object(row, ('ID','Names','State','Labels'), ('Command','CreatedAt','Image','LocalVolumes','Mounts','Networks','Ports','RunningFor','Size','Status'))
        for value in row.values():
            if type(value) is not str or len(value) > 4096:
                _refuse()
        identity = _identity(row['ID'])
        if identity in listed:
            _refuse()
        labels = {}
        if row['Labels']:
            for pair in row['Labels'].split(','):
                if '=' not in pair:
                    _refuse()
                key, value = pair.split('=',1)
                if key in labels:
                    _refuse()
                labels[key] = value
        _labels(labels)
        listed[identity] = (row, labels)
    inspected = _array(_json(transport.read('container_inspect',tuple(sorted(listed))),budget)) if listed else []
    if len(inspected) != len(listed):
        _refuse()
    parsed = []
    seen = set()
    names = set()
    network_ids = {n['Name']:n['Id'] for n in networks}
    for container in inspected:
        _object(container, ('Id','Name','Image','Config','HostConfig','State','Mounts','NetworkSettings'),
            ('Created','Path','Args','ResolvConfPath','HostnamePath','HostsPath','LogPath','RestartCount','Driver','Platform','MountLabel','ProcessLabel','AppArmorProfile','ExecIDs','GraphDriver','SizeRw','SizeRootFs','Storage'))
        _field_shapes({key:value for key,value in container.items() if key in _CONTAINER_SHAPES},_CONTAINER_SHAPES)
        if 'Platform' in container and container['Platform'] != 'linux':
            _refuse()
        identity = _identity(container['Id'])
        _identity(container['Image'], True)
        if identity not in listed or identity in seen:
            _refuse()
        seen.add(identity)
        name = _text(container['Name'])
        if name in names or not name.startswith('/'):
            _refuse()
        names.add(name)
        config, host = container['Config'], container['HostConfig']
        if type(config) is not dict or type(host) is not dict or 'Image' not in config or 'Labels' not in config:
            _refuse()
        _configuration(config, host)
        labels = _labels(config['Labels'])
        status, health = _state(container['State'])
        row, listed_labels = listed[identity]
        if row['State'] != status or row['Names'] != name[1:] or listed_labels != labels:
            _refuse()
        mounts = _mounts(container['Mounts'])
        _environment(_nullable_array(config.get('Env')))
        settings = container['NetworkSettings']
        if type(settings) is not dict or type(settings.get('Networks')) is not dict or 'Ports' not in settings:
            _refuse()
        _object(settings, ('Networks','Ports'), ('Bridge','SandboxID','SandboxKey','HairpinMode',
            'LinkLocalIPv6Address','LinkLocalIPv6PrefixLen','SecondaryIPAddresses','SecondaryIPv6Addresses',
            'EndpointID','Gateway','GlobalIPv6Address','GlobalIPv6PrefixLen','IPAddress','IPPrefixLen','IPv6Gateway','MacAddress'))
        _field_shapes(settings,_SETTINGS_SHAPES)
        if len(settings['Networks']) > 256:
            _refuse()
        for net_name, attachment in settings['Networks'].items():
            _text(net_name)
            if type(attachment) is not dict:
                _refuse()
            _object(attachment, ('NetworkID',), ('EndpointID','IPAMConfig','Links','Aliases','MacAddress',
                'DriverOpts','DNSNames','Gateway','IPAddress','IPPrefixLen','IPv6Gateway','GlobalIPv6Address','GlobalIPv6PrefixLen','GwPriority'))
            _identity(attachment.get('NetworkID'))
            if attachment.get('EndpointID') not in ('', None):
                _identity(attachment['EndpointID'])
            if net_name in network_ids and attachment['NetworkID'] != network_ids[net_name]:
                _refuse()
            if net_name in network_ids and status == 'running':
                network = next(n for n in networks if n['Name'] == net_name)
                endpoint = network['Containers'].get(identity)
                if (endpoint is None or endpoint['Name'] != name[1:]
                        or endpoint['EndpointID'] != attachment.get('EndpointID')):
                    _refuse()
            aliases = _nullable_array(attachment.get('Aliases'))
            for alias in _array(aliases):
                _text(alias)
            # Alias multiplicity is checked against exact generated Compose
            # values for targets; unrelated valid API aliases are not guessed.
        ports = _ports(host.get('PortBindings'))
        live_ports = _ports(settings['Ports'])
        if status == 'running' and live_ports != ports:
            _refuse()
        parsed.append((container,labels,status,health,mounts,ports))
    # Reconcile the complete inspected external-network membership with the
    # complete all-state container inventory before selecting any target.
    by_id = {record[0]['Id']:record[0] for record in parsed}
    for network in networks:
        for identity, endpoint in network['Containers'].items():
            container = by_id.get(identity)
            if container is None:
                _refuse()
            attachment = container['NetworkSettings']['Networks'].get(network['Name'])
            if (attachment is None or endpoint['Name'] != container['Name'][1:]
                    or endpoint['EndpointID'] != attachment.get('EndpointID')):
                _refuse()
    # All reports have now been parsed, including unrelated objects. Selection
    # must never hide malformed trailing or foreign inventory entries.
    project = model['name']
    targets = []
    foreign_conflicts = []
    conflict = False
    desired_ports = []
    for service in model['services'].values():
        for port in service.get('ports', []):
            desired_ports.append((port.get('host_ip','0.0.0.0'),int(port['published']),port.get('protocol','tcp'),int(port['target'])))
    for container, labels, status, health, mounts, ports in parsed:
        target = labels.get('com.docker.compose.project') == project
        ambiguous = container['Name'][1:] == project or container['Name'][1:].startswith(project+'-') or container['Name'][1:].startswith(project+'_')
        if not target:
            relevant = ambiguous
            if ambiguous:
                conflict = True
            for ip, published, protocol, _ in ports:
                for wanted_ip, wanted_port, wanted_protocol, _ in desired_ports:
                    if published == wanted_port and protocol == wanted_protocol and (ip == wanted_ip or ip in ('0.0.0.0','::') or wanted_ip in ('0.0.0.0','::')):
                        conflict = True
                        relevant = True
            if relevant:
                foreign_conflicts.append((container['Id'], container['Image'], status, health, ports,
                    _fingerprint(_container_evidence(container))))
            continue
        service_name = labels.get('com.docker.compose.service')
        service = model['services'].get(service_name)
        exact = (service is not None and labels.get('com.docker.compose.oneoff') == 'False'
            and labels.get('com.docker.compose.container-number') == '1')
        if exact:
            image = next(i for i in images if service['image'] in i['RepoDigests'])
            exact = _matches(container, service, image, model.get('networks', {}))
        if not exact or status in ('created','paused','restarting','removing','dead') or health == 'starting':
            conflict = True
        attachments = _fingerprint(_settings_evidence(container['NetworkSettings']))
        # Only target configuration contributes opaque equality evidence. Never
        # retain fleet Config/Env, daemon errors, health logs or raw stdout.
        fingerprint = _fingerprint(_container_evidence(container))
        targets.append((service_name if service_name in model['services'] else None,
            container['Id'],container['Image'],status,health,mounts,ports,exact,attachments,fingerprint))
    service_names = [t[0] for t in targets]
    if targets and (len(service_names) != len(set(service_names)) or set(service_names) != set(model['services'])):
        conflict = True
    evidence = (tuple(sorted(targets,key=lambda t:t[1])), tuple(sorted(foreign_conflicts)))
    if conflict:
        return 'conflict', evidence
    if not targets:
        return 'absent', evidence
    healthy = all(t[3] == 'running' and (t[4] == 'healthy' if 'healthcheck' in model['services'][t[0]] else t[4] is None) for t in targets)
    return ('healthy' if healthy else 'unhealthy'), evidence


def inspect(request, *, catalog_root, backend: BackendConfig, local_host: LocalHost, operation_limits=None):
    """Three fixed inventory passes surround source re-render; no atomicity claim.

    Malformed/unavailable/unsupported prerequisites return refused with a fixed
    reason. Bad API types also return refused without invoking caller behavior.
    """
    try:
        installation._validated_request_snapshot(request)
        root = Path(_path(catalog_root))
        host = _host(local_host, request)
        with RuntimeTransport(backend, operation_limits=operation_limits) as transport:
            authority = None
            try:
                initial_identity = _path_identity(root)
                authority = publication._TreeSnapshot.capture(root, operation_budget=transport._budget)
                transport._authority = authority
                model, desired = _render(request, root, transport)
                first = _pass(transport, host, model)
                authority.revalidate()
                second = _pass(transport, host, model)
                if first != second:
                    _refuse()
                final_model, final_desired = _render(request, root, transport)
                if model != final_model or desired != final_desired:
                    _refuse()
                third = _pass(transport, host, model)
                if third != first:
                    _refuse()
                authority.revalidate()
                authority.revalidate_metadata()
                if _path_identity(root) != initial_identity:
                    _refuse()
                transport._budget.check()
                state = (first[0], 'observed', request.request_sha256, desired, first[1],
                         _digest(sorted((k, v[0], v[1].hex() if v[1] else None) for k,v in authority.records.items())))
            finally:
                if authority is not None:
                    authority.close()
        return RuntimeSnapshot(_TOKEN, state)
    except (ValidationError, OSError, ValueError, TypeError, AttributeError, KeyError,
            OverflowError, RecursionError, MemoryError):
        return RuntimeSnapshot(_TOKEN, ('refused', 'unavailable_or_invalid', None, None, None, None))


def revalidate(snapshot, request, *, catalog_root, backend, local_host, operation_limits=None):
    """Fresh bounded observation; changed or previously refused evidence refuses."""
    previous = _snapshot(snapshot)
    current = inspect(request, catalog_root=catalog_root, backend=backend, local_host=local_host,
        operation_limits=operation_limits)
    if previous[0] == 'refused' or _snapshot(current) != previous:
        return RuntimeSnapshot(_TOKEN, ('refused', 'stale', None, None, None, None))
    return current
