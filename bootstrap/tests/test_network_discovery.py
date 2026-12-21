"""Read-only discovery with injected JSON only; no host/runtime access."""
import copy
import unittest
from unittest import mock
from bootstrap import network_discovery as network


def facts():
    return {
        'addresses': [{'ifname': 'ens3', 'flags': ['UP', 'LOWER_UP'],
                       'addr_info': [{'family': 'inet', 'local': '192.168.50.10',
                                      'prefixlen': 24, 'scope': 'global'}]}],
        'routes': [{'dst': 'default', 'gateway': '192.168.50.1', 'dev': 'ens3'},
                   {'dst': '192.168.50.0/24', 'dev': 'ens3', 'scope': 'link'}],
        'networks': [],
    }


def started_facts():
    """Synthetic Linux ip -j -d address / route and Docker inspect shapes."""
    value = facts()
    for identity, name, subnet, gateway, internal, labels in (
            ('a', 'wildstone-routing', '10.71.0.0/24', '10.71.0.1', False,
             {'wildstone.foundation': '1'}),
            ('b', 'wildstone-identity_identity', '172.20.0.0/16', '172.20.0.1', True,
             {'com.docker.compose.project': 'wildstone-identity', 'com.docker.compose.network': 'identity'})):
        device = 'br-' + identity * 12
        value['networks'].append({'Name': name, 'Id': identity * 64, 'Driver': 'bridge',
            'Internal': internal, 'Options': {}, 'Labels': labels,
            'IPAM': {'Driver': 'default', 'Config': [{'Subnet': subnet, 'Gateway': gateway}]}})
        value['addresses'].append({'ifname': device, 'flags': ['BROADCAST', 'MULTICAST', 'UP', 'LOWER_UP'],
            'link_type': 'ether', 'linkinfo': {'info_kind': 'bridge'}, 'addr_info': [
                {'family': 'inet', 'local': gateway, 'prefixlen': int(subnet.split('/')[1]), 'scope': 'global'}]})
        value['routes'].extend([
            {'dst': subnet, 'dev': device, 'protocol': 'kernel', 'scope': 'link', 'prefsrc': gateway},
            {'type': 'local', 'dst': gateway, 'dev': device, 'table': 'local',
             'protocol': 'kernel', 'scope': 'host', 'prefsrc': gateway}])
    value['addresses'].extend([endpoint('id-endpoint', 'b'), endpoint('rt-endpoint', 'a')])
    return value


def endpoint(name, bridge):
    # ip's link_type is Ethernet, NOT "veth"; kind needs detailed linkinfo.
    index = 100 + sum(name.encode('ascii'))
    return {'ifindex': index, 'ifname': name, 'link_index': index + 1, 'link_netnsid': 0,
            'master': 'br-' + bridge * 12, 'link_type': 'ether',
            'linkinfo': {'info_kind': 'veth'},
            'flags': ['BROADCAST', 'MULTICAST', 'UP', 'LOWER_UP'], 'addr_info': []}


def helper_facts():
    value = facts()
    value['networks'].append({'Name': 'bridge', 'Id': 'd' * 64, 'Driver': 'bridge',
        'Internal': False, 'Labels': {},
        'Options': {'com.docker.network.bridge.default_bridge': 'true',
                    'com.docker.network.bridge.name': 'docker0'},
        'IPAM': {'Config': [{'Subnet': '172.17.0.0/16', 'Gateway': '172.17.0.1'}]}})
    value['addresses'].append({'ifname': 'docker0',
        'flags': ['NO-CARRIER', 'BROADCAST', 'MULTICAST', 'UP'], 'link_type': 'ether',
        'linkinfo': {'info_kind': 'bridge'}, 'addr_info': [
            {'family': 'inet', 'local': '172.17.0.1', 'prefixlen': 16, 'scope': 'global'}]})
    value['routes'].append({'dst': '172.17.0.0/16', 'dev': 'docker0',
        'protocol': 'kernel', 'scope': 'link', 'prefsrc': '172.17.0.1', 'flags': ['linkdown']})
    return value


def link_local():
    return {'family': 'inet6', 'local': 'fe80::1234', 'prefixlen': 64, 'scope': 'link'}


class DiscoveryTests(unittest.TestCase):
    def test_helper_delayed_linklocal_and_bridge_carrier_are_not_routing_drift(self):
        before = helper_facts()
        after = copy.deepcopy(before)
        after['addresses'][1]['addr_info'].append(link_local())
        after['addresses'][1]['flags'] = ['BROADCAST', 'MULTICAST', 'UP', 'LOWER_UP']
        after['routes'][-1].pop('flags')
        with mock.patch.object(network, 'inspect', return_value=after):
            network.revalidate(before)

    def test_realistic_created_bridges_and_endpoints_accept_only_ipv6_linklocal(self):
        before = helper_facts()
        after = started_facts()
        after['networks'].extend(before['networks'])
        after['addresses'].extend(before['addresses'][1:])
        after['routes'].extend(before['routes'][2:])
        for item in after['addresses'][1:]:
            item['addr_info'].append(link_local())
        with mock.patch.object(network, 'inspect', return_value=after):
            network.after_start(before, network.select(before))
        later = copy.deepcopy(after)
        later['addresses'][1]['flags'] = ['BROADCAST', 'MULTICAST', 'UP', 'NO-CARRIER']
        later['addresses'][-1]['addr_info'] = later['addresses'][-1]['addr_info'][:1]
        with mock.patch.object(network, 'inspect', return_value=later):
            network.revalidate(after)

    def test_docker_noise_exemption_does_not_hide_authority_changes(self):
        for change in ('ipv4', 'global6', 'false-link6', 'master', 'admin-down', 'route', 'network-id'):
            before = helper_facts()
            after = copy.deepcopy(before)
            interface = after['addresses'][1]
            if change == 'ipv4':
                interface['addr_info'][0]['local'] = '172.17.0.2'
            elif change in ('global6', 'false-link6'):
                address = link_local()
                address['local'] = '2001:db8::1'
                address['scope'] = 'global' if change == 'global6' else 'link'
                interface['addr_info'].append(address)
            elif change == 'master':
                interface['master'] = 'foreign'
            elif change == 'admin-down':
                interface['flags'].remove('UP')
            elif change == 'route':
                after['routes'].append({'dst': '192.0.2.0/24', 'dev': 'docker0'})
            else:
                after['networks'][0]['Id'] = 'e' * 64
            with self.subTest(change=change), mock.patch.object(network, 'inspect', return_value=after):
                with self.assertRaises(network.Error):
                    network.revalidate(before)

    def test_identity_start_accepts_only_addressless_proven_bridge_endpoints(self):
        observed, created = facts(), started_facts()
        with mock.patch.object(network, 'inspect', return_value=created):
            self.assertEqual(network.after_start(observed, network.select(observed)), created)

    def test_arcane_to_homarr_revalidation_accepts_endpoint_add_remove_recreate(self):
        observed = started_facts()
        changed = copy.deepcopy(observed)
        changed['addresses'] = [item for item in changed['addresses'] if item['ifname'] != 'rt-endpoint']
        changed['addresses'].append(endpoint('veth1234567', 'a'))
        with mock.patch.object(network, 'inspect', return_value=changed):
            network.revalidate(observed)

    def test_canonical_endpoint_churn_also_works_before_start_on_existing_networks(self):
        observed = started_facts()
        changed = copy.deepcopy(observed)
        changed['addresses'].append(endpoint('ep-recreated', 'b'))
        changed['addresses'][1]['linkinfo']['info_data'] = {'hello_timer': 99}
        with mock.patch.object(network, 'inspect', return_value=changed):
            network.revalidate(observed)
            self.assertEqual(network.after_start(observed, network.select(observed)), changed)

    def test_added_bridge_accepts_kernel_local_broadcast_routes_not_route_injection(self):
        created = started_facts()
        created['routes'].extend({'type': 'broadcast', 'dst': destination, 'dev': 'br-' + 'a' * 12,
            'table': 'local', 'protocol': 'kernel', 'scope': 'link', 'prefsrc': '10.71.0.1', 'flags': []}
            for destination in ('10.71.0.0', '10.71.0.255'))
        with mock.patch.object(network, 'inspect', return_value=created):
            network.after_start(facts(), network.select(facts()))
        for changes in ({'gateway': '192.0.2.1'}, {'prefsrc': '10.71.0.99'}, {'table': 100},
                        {'protocol': 'static'}, {'nexthops': []}):
            changed = copy.deepcopy(created)
            changed['routes'][-1].update(changes)
            with self.subTest(changes=changes), mock.patch.object(network, 'inspect', return_value=changed):
                with self.assertRaises(network.Error):
                    network.after_start(facts(), network.select(facts()))

    def test_endpoint_exemption_preserves_real_changes_at_both_boundaries(self):
        identity = started_facts()
        mutations = {
            'unknown-master': lambda s: s['addresses'][-1].update(master='br-foreign'),
            'missing-kind': lambda s: s['addresses'][-1].pop('linkinfo'),
            'wrong-kind': lambda s: s['addresses'][-1].update(linkinfo={'info_kind': 'dummy'}),
            'wrong-link-type': lambda s: s['addresses'][-1].update(link_type='veth'),
            'ipv4-endpoint': lambda s: s['addresses'][-1]['addr_info'].append(
                {'family': 'inet', 'local': '10.71.0.99', 'prefixlen': 24, 'scope': 'global'}),
            'ipv6-endpoint': lambda s: s['addresses'][-1]['addr_info'].append(
                {'family': 'inet6', 'local': '2001:db8::99', 'prefixlen': 64, 'scope': 'global'}),
            'endpoint-route': lambda s: s['routes'].append({'dst': '192.0.2.0/24', 'dev': 'rt-endpoint'}),
            'lan': lambda s: s['addresses'][0]['addr_info'][0].update(local='192.168.50.11'),
            'foreign-interface': lambda s: s['addresses'].append(endpoint('veth-impostor', 'c')),
            'ipam': lambda s: s['networks'][1]['IPAM']['Config'][0].update(Subnet='172.21.0.0/16'),
            'labels': lambda s: s['networks'][1]['Labels'].update({'com.docker.compose.project': 'foreign'}),
            'extra-network': lambda s: s['networks'].append({
                'Name': 'foreign', 'Id': 'c' * 64, 'Driver': 'bridge', 'IPAM': {'Config': [{'Subnet': '172.25.0.0/16'}]}}),
        }
        for name, mutate in mutations.items():
            for boundary in ('identity', 'homarr'):
                changed = copy.deepcopy(identity)
                mutate(changed)
                with self.subTest(change=name, boundary=boundary), mock.patch.object(network, 'inspect', return_value=changed):
                    with self.assertRaises(network.Error):
                        if boundary == 'identity':
                            network.after_start(facts(), network.select(facts()))
                        else:
                            network.revalidate(identity)

    def test_added_bridge_cannot_hide_unexpected_addresses_or_routes(self):
        for kind in ('address', 'route'):
            changed = started_facts()
            if kind == 'address':
                changed['addresses'][1]['addr_info'].append(
                    {'family': 'inet', 'local': '10.71.0.99', 'prefixlen': 24, 'scope': 'global'})
            else:
                changed['routes'].append({'dst': '192.0.2.0/24', 'dev': 'br-' + 'a' * 12})
            with self.subTest(kind=kind), mock.patch.object(network, 'inspect', return_value=changed):
                with self.assertRaises(network.Error):
                    network.after_start(facts(), network.select(facts()))

    def test_unambiguous_lan_and_reviewed_ownership_without_operator_input(self):
        with mock.patch('builtins.input', side_effect=AssertionError('unexpected input')):
            selected = network.select(facts())
        self.assertEqual(selected.ingress, '192.168.50.10')
        self.assertEqual(selected.routing_subnet, '10.71.0.0/24')
        self.assertEqual((selected.uid, selected.gid), (10001, 10001))

    def test_routes_address_prefixes_and_every_docker_allocation_exclude_overlap(self):
        observed = facts()
        observed['routes'].append({'dst': '10.71.0.0/23', 'dev': 'tun0'})
        observed['addresses'].append({'ifname': 'other', 'flags': ['UP'], 'addr_info': [
            {'family': 'inet', 'local': '10.71.2.1', 'prefixlen': 24, 'scope': 'global'}]})
        observed['networks'] = [{'Name': 'other', 'Id': 'a' * 64, 'Driver': 'bridge',
            'IPAM': {'Config': [{'Subnet': '172.18.0.0/16'}, {'Subnet': '10.71.3.0/24'}]}}]
        self.assertEqual(network.select(observed).routing_subnet, '10.71.4.0/24')
        observed['routes'].append({'dst': '10.0.0.0/8', 'dev': 'tun0'})
        with self.assertRaisesRegex(network.Error, 'unused'):
            network.select(observed)

    def test_collection_is_bounded_read_only_and_revalidation_rejects_changes(self):
        import json
        outputs = [json.dumps(facts()['addresses']).encode(), json.dumps(facts()['routes']).encode(),
                   b'']
        with mock.patch.object(network, '_read', side_effect=outputs) as read:
            observed = network.inspect()
        self.assertEqual(observed, facts())
        self.assertEqual(read.call_args_list, [
            mock.call(['ip', '-j', '-d', 'address', 'show']),
            mock.call(['ip', '-j', '-4', 'route', 'show', 'table', 'all']),
            mock.call(['docker', 'network', 'ls', '--no-trunc', '--format', '{{json .ID}}']),
        ])
        with mock.patch.object(network, 'inspect', return_value=observed):
            network.revalidate(observed)
        changed = copy.deepcopy(observed)
        changed['routes'].append({'dst': '10.71.0.0/24', 'dev': 'tun0'})
        with mock.patch.object(network, 'inspect', return_value=changed):
            with self.assertRaisesRegex(network.Error, 'changed'):
                network.revalidate(observed)

    def test_revalidation_ignores_lease_countdown_not_address_or_route_changes(self):
        observed = facts()
        observed['addresses'][0]['addr_info'][0]['valid_life_time'] = 100
        changed = copy.deepcopy(observed)
        changed['addresses'][0]['addr_info'][0]['valid_life_time'] = 99
        with mock.patch.object(network, 'inspect', return_value=changed):
            network.revalidate(observed)

    def test_existing_release_network_is_reused_without_excluding_other_overlap(self):
        observed = facts()
        observed['networks'] = [{'Name': 'wildstone-routing', 'Id': 'a' * 64, 'Driver': 'bridge',
            'IPAM': {'Config': [{'Subnet': '10.71.0.0/24'}]}, 'Options': {},
            'Internal': False, 'Labels': {'wildstone.foundation': '1'}}]
        observed['routes'].append({'dst': '10.71.0.0/24', 'dev': 'br-' + 'a' * 12})
        observed['addresses'].append({'ifname': 'br-' + 'a' * 12, 'flags': ['UP'], 'addr_info': [
            {'family': 'inet', 'local': '10.71.0.1', 'prefixlen': 24, 'scope': 'global'}]})
        self.assertEqual(network.select(observed).routing_subnet, '10.71.0.0/24')
        observed['routes'].append({'dst': '10.71.0.0/23', 'dev': 'tun0'})
        with self.assertRaises(network.Error):
            network.select(observed)

    def test_post_start_network_snapshot_requires_same_ingress_and_owned_subnet(self):
        observed = facts()
        settings = network.select(observed)
        created = started_facts()
        with mock.patch.object(network, 'inspect', return_value=created):
            self.assertEqual(network.after_start(observed, settings), created)
        for key in ('routes', 'networks'):
            broken = copy.deepcopy(created)
            if key == 'routes':
                broken[key].append({'dst': '10.71.0.0/23', 'dev': 'tun0'})
            else:
                broken[key] = []
            with mock.patch.object(network, 'inspect', return_value=broken):
                with self.assertRaises(network.Error):
                    network.after_start(observed, settings)

    def test_real_ambiguity_offers_numbered_lan_choices_not_raw_address_prompt(self):
        observed = facts()
        second = copy.deepcopy(observed['addresses'][0])
        second['ifname'] = 'enp2s0'
        second['addr_info'][0]['local'] = '192.168.60.10'
        observed['addresses'].append(second)
        observed['routes'].append({'dst': 'default', 'dev': 'enp2s0'})
        with mock.patch('builtins.input', return_value='2') as prompt, mock.patch('builtins.print'):
            selected = network.select(observed)
        self.assertEqual(selected.ingress, '192.168.60.10')
        self.assertIn('number', prompt.call_args.args[0])
        for answer in ('', '192.168.50.10', '0', '3'):
            with mock.patch('builtins.input', return_value=answer), mock.patch('builtins.print'):
                with self.assertRaises(network.Error):
                    network.select(observed)

    def test_builtin_host_and_none_networks_have_no_ipam_allocation(self):
        observed = facts()
        observed['networks'] = [
            {'Driver': 'host', 'IPAM': {'Config': None}},
            {'Driver': 'null', 'IPAM': {'Config': []}}]
        self.assertEqual(network.select(observed).routing_subnet, '10.71.0.0/24')

    def test_command_output_bound_timeout_and_inspection_failure_are_closed(self):
        import subprocess
        for payload in (b'[]', b'x' * 1048577):
            def run(argv, **kwargs):
                self.assertEqual(kwargs['timeout'], 15)
                self.assertTrue(kwargs['check'])
                self.assertEqual(kwargs['stdin'], subprocess.DEVNULL)
                kwargs['stdout'].write(payload)
            with mock.patch.object(network.subprocess, 'run', side_effect=run):
                if payload == b'[]':
                    self.assertEqual(network._read(['ip', '-j', '-d', 'address', 'show']), payload)
                else:
                    with self.assertRaises(network.Error):
                        network._read(['ip', '-j', '-d', 'address', 'show'])
        with mock.patch.object(network.subprocess, 'run', side_effect=OSError('REPLACED-private')):
            with self.assertRaises(network.Error) as error:
                network._read(['ip'])
        self.assertNotIn('REPLACED-private', str(error.exception))

    def test_inspection_reads_each_complete_network_and_refuses_untrusted_enumeration(self):
        import json
        identity = 'a' * 64
        allocated = {'Id': identity, 'Driver': 'bridge', 'Name': 'example',
                     'IPAM': {'Config': [{'Subnet': '10.71.0.0/24'}]}}
        output = [json.dumps(facts()['addresses']).encode(), json.dumps(facts()['routes']).encode(),
                  json.dumps(identity).encode(), json.dumps([allocated]).encode()]
        with mock.patch.object(network, '_read', side_effect=output) as read:
            self.assertEqual(network.select(network.inspect()).routing_subnet, '10.71.1.0/24')
        self.assertEqual(read.call_args.args[0], ['docker', 'network', 'inspect', identity])
        for listing in (b'"short"', b'"' + identity.encode() + b'"\n"' + identity.encode() + b'"'):
            with mock.patch.object(network, '_read', side_effect=output[:2] + [listing]) as read:
                with self.assertRaises(network.Error):
                    network.inspect()
            self.assertEqual(read.call_count, 3)

    def test_administratively_up_without_carrier_is_not_an_active_lan(self):
        observed = facts()
        observed['addresses'][0]['flags'] = ['UP']
        with self.assertRaisesRegex(network.Error, 'active private LAN'):
            network.select(observed)

    def test_unknown_incomplete_or_malformed_facts_refuse(self):
        for key, value in [('routes', []), ('addresses', []), ('routes', [{}]),
                           ('networks', [{'Driver': 'bridge', 'IPAM': {'Config': []}}]),
                           ('routes', [{'dst': 'garbage', 'dev': 'ens3'}])]:
            observed = facts()
            observed[key] = value
            with self.subTest(key=key, value=value), self.assertRaises(network.Error):
                network.select(observed)


if __name__ == '__main__':
    unittest.main()
