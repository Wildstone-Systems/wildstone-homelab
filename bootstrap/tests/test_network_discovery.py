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


class DiscoveryTests(unittest.TestCase):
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
            mock.call(['ip', '-j', 'address', 'show']),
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
        created = copy.deepcopy(observed)
        created['networks'] = [{'Name': 'wildstone-routing', 'Id': 'a' * 64, 'Driver': 'bridge',
            'IPAM': {'Config': [{'Subnet': settings.routing_subnet}]}, 'Options': {},
            'Internal': False, 'Labels': {'wildstone.foundation': '1'}}]
        created['networks'].append({'Name': 'wildstone-identity_identity', 'Id': 'b' * 64,
            'Driver': 'bridge', 'Internal': True, 'Options': {},
            'Labels': {'com.docker.compose.project': 'wildstone-identity', 'com.docker.compose.network': 'identity'},
            'IPAM': {'Config': [{'Subnet': '172.20.0.0/16'}]}})
        for identity, address, prefix in (('a', '10.71.0.1', 24), ('b', '172.20.0.1', 16)):
            device = 'br-' + identity * 12
            created['addresses'].append({'ifname': device, 'flags': ['UP'], 'addr_info': [
                {'family': 'inet', 'local': address, 'prefixlen': prefix, 'scope': 'global'}]})
            created['routes'].append({'dst': address + '/' + str(prefix), 'dev': device})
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
                    self.assertEqual(network._read(['ip', '-j', 'address', 'show']), payload)
                else:
                    with self.assertRaises(network.Error):
                        network._read(['ip', '-j', 'address', 'show'])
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
