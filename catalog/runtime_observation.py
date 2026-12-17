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


def _capabilities(transport, host):
    budget = transport._budget
    version = _json(transport.read('version'), budget)
    # Docker 28's documented version/info extensions are bounded and parsed but
    # excluded from evidence. Only the following capability fields are authority.
    if type(version) is not dict or type(version.get('Server')) is not dict:
        _refuse()
    _object(version, ('Server',), ('Client',))
    server = _object(version['Server'], ('Version','ApiVersion','MinAPIVersion','Os','Arch'),
        ('Platform','Components','KernelVersion','Experimental','BuildTime','GitCommit','GoVersion'))
    if 'Client' in version:
        _object(version['Client'], (), ('Version','ApiVersion','DefaultAPIVersion','GitCommit','GoVersion','Os','Arch','BuildTime','Context','Plugins','Experimental'))
    if (type(server.get('Version')) is not str or re.fullmatch(r'28\.[0-9]{1,2}\.[0-9]{1,2}', server['Version']) is None
            or server.get('ApiVersion') != '1.51' or server.get('MinAPIVersion') != '1.24'
            or server.get('Os') != 'linux' or server.get('Arch') != 'amd64'):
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
    return (host.daemon_id, host.daemon_name, server['Version'], server['ApiVersion'], host.platform)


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
        net_evidence.append((record['Id'], record['Name'], _fingerprint({k:v for k,v in record.items() if k != 'Containers'})))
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


# Deliberate Docker-28 additive HostConfig defaults. Anything new or nondefault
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
    base = image.get('Config', {})
    for key, default in (('WorkingDir',''),('StopSignal',''),('StopTimeout',None),('Shell',None),
            ('OnBuild',None),('Volumes',None)):
        if not _same(config.get(key,default),base.get(key,default)):
            return False
    if any(config.get(key,False) is not False for key in ('Tty','OpenStdin','StdinOnce','NetworkDisabled')):
        return False
    if config.get('Domainname','') != '' or config.get('MacAddress','') != '':
        return False
    desired_env = _environment(_nullable_array(base.get('Env')))
    desired_env.update(service.get('environment', {}))
    if _environment(_nullable_array(config.get('Env'))) != desired_env:
        return False
    for runtime_key, model_key, default in (('User','user',''),('Entrypoint','entrypoint',None),('Cmd','command',None)):
        desired = service.get(model_key)
        if desired is None:
            desired = base.get(runtime_key, default)
        if config.get(runtime_key,default) != desired:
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
    if host.get('RestartPolicy',{}).get('Name','no') != service.get('restart','no'):
        return False
    desired_health = service.get('healthcheck')
    healthcheck = config.get('Healthcheck')
    if desired_health is not None:
        def duration(text):
            if type(text) is not str or re.fullmatch(r'[1-9][0-9]{0,5}s',text) is None:
                _refuse()
            return int(text[:-1])*1000000000
        expected_health = {'Test':desired_health['test'],'Interval':duration(desired_health['interval']),
            'Timeout':duration(desired_health['timeout']),'StartPeriod':duration(desired_health['start_period']), 'Retries':desired_health['retries']}
        if healthcheck != expected_health:
            return False
    elif healthcheck not in (None, {}):
        return False
    actual_networks = container['NetworkSettings']['Networks']
    required_networks = {networks[key]['name'] for key in service.get('networks', {})}
    if set(actual_networks) != required_networks or host.get('NetworkMode') not in required_networks:
        return False
    for key, attachment in service.get('networks', {}).items():
        aliases = set((attachment or {}).get('aliases', []))
        if not aliases <= set(actual_networks[networks[key]['name']].get('Aliases') or []):
            return False
    if _ports(host.get('PortBindings')) != _desired_ports(service):
        return False
    if any(config['Labels'].get(k) != v for k,v in service.get('labels', {}).items()):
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
            if len(aliases) != len(set(aliases)):
                _refuse()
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
                    _fingerprint((container['Config'],container['HostConfig']))))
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
        attachments = tuple(sorted((name, value['NetworkID'], value.get('EndpointID'),
            tuple(sorted(value.get('Aliases') or []))) for name,value in container['NetworkSettings']['Networks'].items()))
        # Only target configuration contributes opaque equality evidence. Never
        # retain fleet Config/Env, daemon errors, health logs or raw stdout.
        stable_state = {k:v for k,v in container['State'].items() if k not in ('Health','Error')}
        stable_state['Health'] = health
        fingerprint = _fingerprint((container['Config'],container['HostConfig'],stable_state,
            container.get('RestartCount'),attachments))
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
