"""Release-owned LAN and routing policy; read-only discovery, never network repair."""
import ipaddress
import json
import re
import subprocess
import tempfile
from pathlib import Path
from bootstrap.foundation import Settings

# Application-owned directories only. Never chown the login user's home or accounts.
SERVICE_UID = SERVICE_GID = 10001
CANDIDATES = tuple('10.71.' + str(index) + '.0/24' for index in range(16))
PRIVATE = tuple(ipaddress.ip_network(value) for value in ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16'))


class Error(ValueError):
    """Closed operator-safe discovery refusal."""


def _read(argv):
    # File-backed output bounds memory even if a local utility emits too much.
    try:
        with tempfile.TemporaryFile() as output:
            subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=output,
                           stderr=subprocess.DEVNULL, timeout=15, check=True)
            output.seek(0)
            value = output.read(1048577)
        if len(value) > 1048576:
            raise ValueError
        return value
    except (OSError, ValueError, subprocess.SubprocessError):
        raise Error('Network inspection unavailable or exceeded its bound; cannot prove routing safety.') from None


def inspect():
    try:
        addresses = json.loads(_read(['ip', '-j', '-d', 'address', 'show']))
        routes = json.loads(_read(['ip', '-j', '-4', 'route', 'show', 'table', 'all']))
        ids = [json.loads(line) for line in _read(
            ['docker', 'network', 'ls', '--no-trunc', '--format', '{{json .ID}}']).splitlines()]
        if len(ids) > 128 or len(ids) != len(set(ids)) or any(
                not isinstance(value, str) or not re.fullmatch(r'[0-9a-f]{64}', value) for value in ids):
            raise ValueError
        networks = []
        for identity in sorted(ids):
            result = json.loads(_read(['docker', 'network', 'inspect', identity]))
            if not isinstance(result, list) or len(result) != 1 or result[0]['Id'] != identity:
                raise ValueError
            networks.extend(result)
        snapshot = {'addresses': addresses, 'routes': routes, 'networks': networks}
        _facts(snapshot)
        return snapshot
    except (KeyError, TypeError, ValueError, UnicodeError):
        raise Error('Network inspection incomplete or unsupported; cannot prove routing safety.') from None


def _endpoint_devices(snapshot):
    """Canonical foundation bridges and Docker's built-in helper bridge only."""
    devices = set()
    for name in ('bridge', 'wildstone-routing', 'wildstone-identity_identity'):
        matches = [net for net in snapshot['networks'] if net.get('Name') == name]
        if len(matches) != 1:
            continue
        net = matches[0]
        if (net.get('Driver') != 'bridge' or
                not re.fullmatch(r'[0-9a-f]{64}', net.get('Id', ''))):
            continue
        labels = net.get('Labels') or {}
        if name == 'bridge':
            options = net.get('Options') or {}
            if (net.get('Internal') is not False or
                    options.get('com.docker.network.bridge.default_bridge') != 'true' or
                    options.get('com.docker.network.bridge.name') != 'docker0'):
                continue
        elif name == 'wildstone-routing':
            if net.get('Internal') is not False or labels.get('wildstone.foundation') != '1':
                continue
        elif (net.get('Internal') is not True or
                labels.get('com.docker.compose.project') != 'wildstone-identity' or
                labels.get('com.docker.compose.network') != 'identity'):
            continue
        devices.add(net.get('Options', {}).get('com.docker.network.bridge.name', 'br-' + net['Id'][:12]))
    return devices


def _link_local(address):
    # IPv4 ingress/routing approval has no IPv6 link-local authority. Limit this
    # exclusion to actual link-scoped fe80::/10 on proven Docker links; global
    # IPv6, arbitrary interfaces, all IPv4 and every route remain bound.
    return (address.get('family') == 'inet6' and address.get('scope') == 'link' and
            ipaddress.IPv6Address(address['local']).is_link_local)


def _authority_addresses(item, devices):
    docker_link = (item.get('link_type') == 'ether' and (
        item['ifname'] in devices and item.get('master') is None and
        item.get('linkinfo', {}).get('info_kind') == 'bridge' or
        item.get('master') in devices and item.get('linkinfo', {}).get('info_kind') == 'veth'))
    return [address for address in item['addr_info'] if not (docker_link and _link_local(address))]


def _is_endpoint(item, devices):
    # Linux reports Ethernet in link_type; the veth kind requires ip -d.
    # Names, peer indices and flags alone do not establish endpoint identity.
    return (item.get('master') in devices and item.get('link_type') == 'ether' and
            item.get('linkinfo', {}).get('info_kind') == 'veth' and
            not _authority_addresses(item, devices))


def _relevant(snapshot, *, endpoint_devices=None):
    # Lease/cache countdowns and proven addressless endpoints are not routing authority.
    _facts(snapshot)
    devices = _endpoint_devices(snapshot) if endpoint_devices is None else endpoint_devices
    bridges = {item['ifname'] for item in snapshot['addresses'] if item['ifname'] in devices and
               item.get('master') is None and item.get('link_type') == 'ether' and
               item.get('linkinfo', {}).get('info_kind') == 'bridge'}
    addresses = [{'ifname': item['ifname'], 'flags': sorted(set(item['flags']) -
                    ({'LOWER_UP', 'NO-CARRIER'} if item['ifname'] in bridges else set())),
                  **{key: item[key] for key in ('master', 'link_type') if key in item},
                  'link_kind': item.get('linkinfo', {}).get('info_kind'),
                  'addr_info': [{key: value for key, value in address.items()
                    if key in ('family', 'local', 'prefixlen', 'scope', 'flags')}
                    for address in _authority_addresses(item, devices)]} for item in snapshot['addresses']
                 if not _is_endpoint(item, devices)]
    routes = [{key: value for key, value in route.items() if key not in ('expires', 'cache', 'metrics')}
              for route in snapshot['routes']]
    for route in routes:
        if route.get('dev') in bridges:
            route['flags'] = sorted(set(route.get('flags', [])) - {'linkdown'})
    networks = [{key: value for key, value in network.items() if key in
                 ('Id', 'Name', 'Driver', 'Internal', 'IPAM', 'Options', 'Labels')}
                for network in snapshot['networks']]
    return tuple(tuple(sorted(json.dumps(item, sort_keys=True) for item in group))
                 for group in (addresses, routes, networks))


def revalidate(snapshot):
    if _relevant(inspect()) != _relevant(snapshot):
        raise Error('Network facts changed since approval; stop and inspect a fresh plan. No automatic reapproval.')


def _bridge_creation(snapshot, network, device):
    """Validate new bridge self-address/routes before excluding their creation."""
    config = network['IPAM']['Config']
    if len(config) != 1:
        raise ValueError
    prefix = ipaddress.IPv4Network(config[0]['Subnet'])
    gateway = ipaddress.IPv4Address(config[0].get('Gateway', str(prefix.network_address + 1)))
    if gateway not in prefix or gateway in (prefix.network_address, prefix.broadcast_address):
        raise ValueError
    interfaces = [item for item in snapshot['addresses'] if item['ifname'] == device]
    if len(interfaces) != 1:
        raise ValueError
    interface = interfaces[0]
    addresses = _authority_addresses(interface, {device})
    if (interface.get('master') is not None or len(addresses) != 1 or
            interface.get('link_type', 'ether') != 'ether' or
            interface.get('linkinfo', {}).get('info_kind', 'bridge') != 'bridge'):
        raise ValueError
    address = addresses[0]
    if (address['family'] != 'inet' or address['local'] != str(gateway) or
            address['prefixlen'] != prefix.prefixlen or address.get('scope') != 'global'):
        raise ValueError
    for route in snapshot['routes']:
        if route.get('dev') != device:
            continue
        destination = ipaddress.IPv4Network(route['dst'], strict=False)
        kind = route.get('type', 'unicast')
        expected = (kind == 'unicast' and destination == prefix or
                    kind == 'local' and destination == ipaddress.IPv4Network(str(gateway) + '/32') or
                    kind == 'broadcast' and destination.prefixlen == 32 and
                    destination.network_address in (prefix.network_address, prefix.broadcast_address))
        if (not expected or route.get('gateway') is not None or route.get('via') is not None or
                route.get('prefsrc', str(gateway)) != str(gateway) or
                route.get('protocol', 'kernel') != 'kernel' or
                set(route) - {'dst', 'dev', 'type', 'table', 'protocol', 'scope', 'prefsrc', 'flags'} or
                route.get('table', 'main') not in ('main', 'local', 254, 255)):
            raise ValueError


def after_start(snapshot, settings):
    """Advance only across the two reviewed network creations from verified startup."""
    current = inspect()
    before_choices, _ = _facts(snapshot)
    choices, exclusions = _facts(current)
    prefix = ipaddress.IPv4Network(settings.routing_subnet)
    if choices != before_choices or not any(address == settings.ingress for _, address in choices) or any(
            prefix.overlaps(other) for other in exclusions):
        raise Error('Network facts changed during startup; preserve state and inspect a fresh plan.')
    try:
        routing = [net for net in current['networks'] if net.get('Name') == 'wildstone-routing']
        if len(routing) != 1 or routing[0]['IPAM']['Config'][0]['Subnet'] != settings.routing_subnet:
            raise ValueError
        original_ids = {net['Id'] for net in snapshot['networks']}
        added = [net for net in current['networks'] if net['Id'] not in original_ids]
        devices = set()
        for net in added:
            if net['Name'] != 'wildstone-routing' and not (
                    net['Name'] == 'wildstone-identity_identity' and net['Driver'] == 'bridge' and
                    net['Internal'] is True and net['Labels'].get('com.docker.compose.project') == 'wildstone-identity' and
                    net['Labels'].get('com.docker.compose.network') == 'identity'):
                raise ValueError
            device = net.get('Options', {}).get('com.docker.network.bridge.name', 'br-' + net['Id'][:12])
            if device not in _endpoint_devices(current):
                raise ValueError
            _bridge_creation(current, net, device)
            devices.add(device)
        if any(item['ifname'] in devices for item in snapshot['addresses']) or any(
                route.get('dev') in devices for route in snapshot['routes']):
            raise ValueError
        def unchanged(value, *, remove_added=False):
            return {'addresses': [item for item in value['addresses'] if item['ifname'] not in devices],
                    'routes': [route for route in value['routes'] if route.get('dev') not in devices],
                    'networks': [net for net in value['networks'] if not remove_added or net['Id'] in original_ids]}
        endpoint_devices = _endpoint_devices(current)
        if (_relevant(unchanged(snapshot), endpoint_devices=endpoint_devices) !=
                _relevant(unchanged(current, remove_added=True), endpoint_devices=endpoint_devices)):
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise Error('Unexpected network change during startup; preserve state and inspect a fresh plan.') from None
    return current


def _facts(snapshot):
    """Validate before any selection; malformed facts are not empty networks."""
    choices, exclusions, defaults = [], [], set()
    try:
        if set(snapshot) != {'addresses', 'routes', 'networks'} or any(
                not isinstance(value, list) for value in snapshot.values()):
            raise ValueError
        owned = [net for net in snapshot['networks'] if net.get('Name') == 'wildstone-routing']
        own_prefix = own_device = None
        if owned:
            if len(owned) != 1:
                raise ValueError
            net = owned[0]
            config = net['IPAM']['Config']
            if (net['Driver'] != 'bridge' or net['Internal'] is not False or
                    net['Labels'].get('wildstone.foundation') != '1' or len(config) != 1 or
                    config[0]['Subnet'] not in CANDIDATES or not re.fullmatch(r'[0-9a-f]{64}', net['Id'])):
                raise ValueError
            own_prefix = ipaddress.IPv4Network(config[0]['Subnet'])
            own_device = net.get('Options', {}).get('com.docker.network.bridge.name', 'br-' + net['Id'][:12])
        for route in snapshot['routes']:
            destination = route.get('dst')
            if destination == 'default':
                if route.get('type', 'unicast') != 'unicast' or not isinstance(route['dev'], str):
                    raise ValueError
                defaults.add(route['dev'])
            else:
                # Includes local/broadcast, policy tables, VPN and unreachable routes.
                prefix = ipaddress.IPv4Network(destination, strict=False)
                if not (own_prefix and prefix.subnet_of(own_prefix) and route.get('dev') == own_device):
                    exclusions.append(prefix)
        for interface in snapshot['addresses']:
            name = interface['ifname']
            if not isinstance(name, str) or not name or any(not (c.isalnum() or c in '_.:-') for c in name):
                raise ValueError
            for address in interface['addr_info']:
                if address['family'] == 'inet6':
                    ipaddress.IPv6Interface(address['local'] + '/' + str(address['prefixlen']))
                    continue
                if address['family'] != 'inet' or type(address['prefixlen']) is not int:
                    raise ValueError
                value = ipaddress.IPv4Interface(address['local'] + '/' + str(address['prefixlen']))
                if not (value.network == own_prefix and name == own_device):
                    exclusions.append(value.network)
                if (name in defaults and {'UP', 'LOWER_UP'} <= set(interface['flags']) and
                        address.get('scope') == 'global' and
                        any(value.ip in prefix for prefix in PRIVATE)):
                    choices.append((name, str(value.ip)))
        for network in snapshot['networks']:
            allocations = network['IPAM']['Config']
            if allocations is None and network['Driver'] in ('host', 'null'):
                allocations = []
            if not isinstance(allocations, list) or (not allocations and network['Driver'] not in ('host', 'null')):
                raise ValueError
            for allocation in allocations:
                prefix = ipaddress.ip_network(allocation['Subnet'], strict=True)
                if prefix.version == 4 and network.get('Name') != 'wildstone-routing':
                    exclusions.append(prefix)
    except (KeyError, TypeError, ValueError, AttributeError):
        raise Error('Network inspection incomplete or unsupported; cannot prove routing safety. No network changes made.') from None
    return list(dict.fromkeys(choices)), exclusions


def select(snapshot):
    choices, exclusions = _facts(snapshot)
    if not choices:
        raise Error('No active private LAN default-route address could be proven. No network changes made.')
    if len(choices) > 1:
        print('Which private LAN should household devices use?')
        for index, (name, address) in enumerate(choices, 1):
            print(str(index) + '. ' + name + ' — ' + address)
        answer = input('Choose the LAN number (anything else cancels): ')
        if answer not in {str(index) for index in range(1, len(choices) + 1)}:
            raise Error('LAN selection cancelled; no network changes made.')
        choice = choices[int(answer) - 1]
    else:
        choice = choices[0]
    owned = [net for net in snapshot['networks'] if net.get('Name') == 'wildstone-routing']
    candidates = (owned[0]['IPAM']['Config'][0]['Subnet'],) if owned else CANDIDATES
    for candidate in candidates:
        prefix = ipaddress.IPv4Network(candidate)
        if not any(prefix.overlaps(other) for other in exclusions):
            return Settings(Path('/'), choice[1], candidate, SERVICE_UID, SERVICE_GID)
    raise Error('No unused release-owned routing subnet could be proven. Existing routes/networks preserved; review required.')
