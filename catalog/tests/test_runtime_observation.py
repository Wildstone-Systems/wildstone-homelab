"""Synthetic trusted executables through production transport; never live Docker."""
import importlib
import json
from pathlib import Path

import unittest
from catalog.tests import test_runtime_transport as transport_tests
from catalog.tests.test_installation_bindings import CATALOG_ROOT, PROJECT_ROOT, HOST_ID, SERVICE_ID, entry
from catalog.tests.test_installation import valid_document
from catalog.installation import InstallRequestV1


class RuntimeObservationTests(unittest.TestCase):
    # Reuse trusted executable fixtures, never replace the production runner.
    setUp = transport_tests.RuntimeTransportTests.setUp
    module = transport_tests.RuntimeTransportTests.module
    fixture = transport_tests.RuntimeTransportTests.fixture
    backend = transport_tests.RuntimeTransportTests.backend
    calls = transport_tests.RuntimeTransportTests.calls
    compose_model_fixture = transport_tests.RuntimeTransportTests.compose_model_fixture
    def observer(self):
        try:
            return importlib.import_module('catalog.runtime_observation')
        except ModuleNotFoundError:
            self.fail('production runtime observation is missing')

    def request(self):
        doc = valid_document()
        selected = entry()
        doc['catalog'] = dict(id=selected.catalog_project_id,
            version=selected.catalog_project_version, digest=selected.catalog_project_digest)
        metadata = json.loads((PROJECT_ROOT / 'project.metadata.json').read_text())
        policy = metadata['installation']['bindings']
        sources = {v['target']: v['source'] for v in metadata['persistent_storage'] + metadata['required_mounts']}
        doc['bindings'] = [dict(id=p['id'], path=sources[p['target']]) for p in policy]
        return InstallRequestV1.from_json(json.dumps(doc))

    def reports(self):
        model = json.loads((PROJECT_ROOT / 'compose.rendered.json').read_text())
        image = model['services']['audiobookshelf']['image']
        return dict(version={'Server': {'Version': '28.5.1', 'ApiVersion': '1.51', 'MinAPIVersion': '1.24', 'Os': 'linux', 'Arch': 'amd64'}},
            info={'ID': 'synthetic-daemon', 'OSType': 'linux', 'Architecture': 'x86_64', 'Name': 'synthetic-host'},
            container_list=[], container_inspect=[],
            network_list=[{'ID': 'b'*64, 'Name': 'wildstone-routing', 'Driver': 'bridge', 'Scope': 'local'}],
            network_inspect=[{'Id': 'b'*64, 'Name': 'wildstone-routing', 'Driver': 'bridge', 'Scope': 'local', 'Internal': False, 'Ingress': False, 'EnableIPv6': False, 'Labels': {}, 'Options': {}, 'IPAM': {'Driver':'default','Options':None,'Config':[]}, 'Containers': {}}],
            image_inspect=[{'Id':'sha256:'+'c'*64, 'RepoDigests':[image], 'Os':'linux','Architecture':'amd64'}])

    def install_reports(self, reports, after=''):
        self.compose_model_fixture((PROJECT_ROOT / 'compose.rendered.json').read_text())
        self.reports_path = self.root / 'reports.json'
        self.reports_path.write_text(json.dumps(reports))
        self.fixture(self.docker, f"reports = json.load(open({str(self.reports_path)!r}))\nargs = sys.argv[5:]\n"
            "key = 'version' if args[0] == 'version' else 'info' if args[0] == 'info' else args[0] + ('_list' if args[1] == 'ls' else '_inspect')\n"
            "value = reports[key]\n"
            "if key.endswith('_list'):\n    for item in value: print(json.dumps(item))\n"
            "else: print(json.dumps(value))\n" + after)

    def observe(self, **kwargs):
        mod = self.observer()
        return mod.inspect(self.request(), catalog_root=str(CATALOG_ROOT), backend=self.backend(),
            local_host=mod.LocalHost(HOST_ID, 'synthetic-daemon', 'synthetic-host', 'linux/amd64'), **kwargs)

    def target(self, reports):
        service = json.loads((PROJECT_ROOT / 'compose.rendered.json').read_text())['services']['audiobookshelf']
        labels = {'com.docker.compose.project':'audiobookshelf', 'com.docker.compose.service':'audiobookshelf',
            'com.docker.compose.oneoff':'False', 'com.docker.compose.container-number':'1',
            'com.wildstone.service-id':SERVICE_ID, 'com.wildstone.designated-host':HOST_ID}
        # These two labels are not declared by the checked-in model. Identity
        # authority is Compose project/service plus exact reviewed config.
        labels.pop('com.wildstone.service-id'); labels.pop('com.wildstone.designated-host')
        mounts = [dict(Type='bind',Source=v['source'],Destination=v['target'],RW=not v.get('read_only',False),Mode='ro' if v.get('read_only') else 'rw',Propagation='rprivate') for v in service['volumes']]
        host_mounts = [dict(Type='bind',Source=v['source'],Target=v['target'],ReadOnly=v.get('read_only',False),BindOptions={'CreateMountpoint':False}) for v in service['volumes']]
        config = dict(Image=service['image'],Labels=labels,Env=['TZ=America/Chicago'], User=service['user'],
            Hostname='d'*12,Domainname='',AttachStdin=False,AttachStdout=True,AttachStderr=True,
            Tty=False,OpenStdin=False,StdinOnce=False,NetworkDisabled=False,ArgsEscaped=False,
            ExposedPorts={'80/tcp':{}},Volumes=None,WorkingDir='',StopSignal='',
            Entrypoint=None,Cmd=None,Healthcheck={'Test':service['healthcheck']['test'], 'Interval':30000000000,'Timeout':5000000000,'StartPeriod':30000000000,'Retries':5})
        host = dict(Mounts=host_mounts,Binds=None,PortBindings={},ReadonlyRootfs=True,CapDrop=['ALL'],CapAdd=None,
            Privileged=False,SecurityOpt=['no-new-privileges:true'],NetworkMode='wildstone-routing',
            Tmpfs={'/tmp':'size=64m,mode=1777'},RestartPolicy={'Name':'unless-stopped','MaximumRetryCount':0},
            Memory=1073741824,NanoCpus=1000000000,PidsLimit=512)
        container = dict(Id='d'*64,Name='/audiobookshelf-audiobookshelf-1',Image='sha256:'+'c'*64,
            Config=config,HostConfig=host,Mounts=mounts,
            State=dict(Status='running',Running=True,Paused=False,Restarting=False,Dead=False,ExitCode=0,Health={'Status':'healthy','FailingStreak':0,'Log':[]}),
            NetworkSettings={'Networks':{'wildstone-routing':{'NetworkID':'b'*64,'EndpointID':'e'*64,
                'Aliases':['audiobookshelf-audiobookshelf-1','audiobookshelf'],
                'DNSNames':['audiobookshelf-audiobookshelf-1','audiobookshelf','d'*12],
                'IPAddress':'','Gateway':'','IPv6Gateway':'','GlobalIPv6Address':'','MacAddress':'',
                'IPPrefixLen':0,'GlobalIPv6PrefixLen':0,'IPAMConfig':None,'Links':None,'DriverOpts':None}},'Ports':{'80/tcp':None}})
        reports['container_list'] = [dict(ID='d'*64,Names='audiobookshelf-audiobookshelf-1',State='running',Labels=','.join(k+'='+v for k,v in labels.items()))]
        reports['container_inspect'] = [container]
        reports['network_inspect'][0]['Containers'] = {'d'*64:dict(Name='audiobookshelf-audiobookshelf-1',EndpointID='e'*64,MacAddress='',IPv4Address='',IPv6Address='')}
        reports['image_inspect'][0]['Config'] = dict(Env=[],User='',Entrypoint=None,Cmd=None)
        return container

    def test_review_every_hostconfig_field_has_matching_semantics(self):
        from copy import deepcopy
        mod = self.observer()
        reports = self.reports()
        container = self.target(reports)
        model = json.loads((PROJECT_ROOT / 'compose.rendered.json').read_text())
        service,image = model['services']['audiobookshelf'],reports['image_inspect'][0]
        alternatives = {
            'Annotations':{'foreign':'value'},'ConsoleSize':[1,1],
            'LogConfig':{'Type':'local','Config':{}},'MemorySwappiness':1,'Init':True,
            'Devices':[{'PathOnHost':'/dev/x','PathInContainer':'/dev/x','CgroupPermissions':'rwm'}],
            'DeviceRequests':[{'Driver':'foreign','Count':1,'DeviceIDs':[],'Capabilities':[['gpu']],'Options':{}}],
            'Ulimits':[{'Name':'nofile','Hard':128,'Soft':64}],
            'BlkioWeightDevice':[{'Path':'/dev/x','Weight':1}],
            **{key:[{'Path':'/dev/x','Rate':1}] for key in ('BlkioDeviceReadBps','BlkioDeviceWriteBps','BlkioDeviceReadIOps','BlkioDeviceWriteIOps')},
            'Mounts':[dict(container['HostConfig']['Mounts'][0],Source='/foreign')],
            'Binds':['/x:/y'],'PortBindings':{'80/tcp':[{'HostIp':'127.0.0.1','HostPort':'18080'}]},
            'ReadonlyRootfs':False,'CapDrop':[],'CapAdd':['ALL'],'Privileged':True,'SecurityOpt':['foreign'],
            'NetworkMode':'foreign','Tmpfs':{'/tmp':'size=1m'},
            'RestartPolicy':{'Name':'unless-stopped','MaximumRetryCount':7},
            'Memory':1,'NanoCpus':1,'PidsLimit':1,'MemorySwap':1,
        }
        required,executed = set(mod._HOST_SHAPES),set()
        for field in required:
            changed = deepcopy(container)
            if field in alternatives:
                value = alternatives[field]
            else:
                default = mod._HOST_DEFAULTS[field]
                if type(default) is bool: value = not default
                elif type(default) is int: value = default+1
                elif type(default) is str: value = 'foreign'
                elif type(default) is list: value = [] if default else ['foreign']
                else: value = ['foreign']
            changed['HostConfig'][field] = value
            mod._configuration(changed['Config'],changed['HostConfig'])
            with self.subTest(field=field):
                self.assertFalse(mod._matches(changed,service,image,model['networks']))
            executed.add(field)
        self.assertEqual(required,executed)

    def test_review_every_config_field_has_matching_semantics(self):
        from copy import deepcopy
        mod = self.observer()
        reports = self.reports()
        container = self.target(reports)
        service = json.loads((PROJECT_ROOT / 'compose.rendered.json').read_text())['services']['audiobookshelf']
        image = reports['image_inspect'][0]
        self.assertTrue(mod._effective_config_matches(container,service,image))
        alternatives = {
            'Image':'foreign','Labels':dict(container['Config']['Labels'],foreign='label'),
            'ExposedPorts':{'81/tcp':{}},'Volumes':{'/foreign':{}},'Env':['TZ=UTC'],
            'StopTimeout':3,'Healthcheck':dict(container['Config']['Healthcheck'],Retries=1),
        }
        required,executed = set(mod._CONFIG_SHAPES),set()
        for field in required:
            changed = deepcopy(container)
            if field in alternatives:
                value = alternatives[field]
            elif mod._CONFIG_SHAPES[field] == 'bool':
                value = not changed['Config'].get(field,False)
            elif mod._CONFIG_SHAPES[field] == 'string':
                value = '02:00:00:00:00:01' if field == 'MacAddress' else 'foreign'
            else:
                value = ['foreign']
            changed['Config'][field] = value
            mod._configuration(changed['Config'],changed['HostConfig'])
            with self.subTest(field=field):
                self.assertFalse(mod._effective_config_matches(changed,service,image))
            executed.add(field)
        self.assertEqual(required,executed)

    def test_review_shape_dispatch_reaches_real_inventory_parsers(self):
        from copy import deepcopy
        mod = self.observer()
        reports = self.reports()
        container = self.target(reports)
        dispatch = (
            ('Config',mod._CONFIG_SHAPES,lambda c:mod._configuration(c['Config'],c['HostConfig'])),
            ('HostConfig',mod._HOST_SHAPES,lambda c:mod._configuration(c['Config'],c['HostConfig'])),
            ('State',mod._STATE_SHAPES,lambda c:mod._state(c['State'])),
        )
        for scope,shapes,parse in dispatch:
            for field,spec in shapes.items():
                unwrapped = spec
                while type(unwrapped) is tuple and unwrapped[0] == 'nullable':
                    unwrapped = unwrapped[1]
                changed = deepcopy(container)
                changed[scope][field] = [] if unwrapped == 'bool' else False
                with self.subTest(scope=scope,field=field),self.assertRaises(ValueError):
                    parse(changed)
        for field,spec in mod._MOUNT_SHAPES.items():
            mount = dict(container['Mounts'][0])
            mount[field] = [] if spec == 'bool' else False
            with self.subTest(scope='Mounts',field=field),self.assertRaises(ValueError):
                mod._mounts([mount])
        for field,spec in mod._HOST_MOUNT_SHAPES.items():
            mount = dict(container['HostConfig']['Mounts'][0])
            mount[field] = [] if spec == 'bool' else False
            with self.subTest(scope='HostMounts',field=field),self.assertRaises(ValueError):
                mod._host_mounts([mount])

    def test_review_evidence_matrix_has_no_silent_operational_fields(self):
        from copy import deepcopy
        mod = self.observer()
        reports = self.reports()
        container = self.target(reports)
        baseline = mod._fingerprint(mod._container_evidence(container))
        required,executed = set(),set()
        for scope,fields in (('Config',mod._CONFIG_SHAPES),('HostConfig',mod._HOST_SHAPES),
                ('Container',mod._CONTAINER_SHAPES),('Mounts',mod._MOUNT_SHAPES)):
            for field in fields:
                case = scope+'.'+field
                required.add(case)
                changed = deepcopy(container)
                target = changed if scope == 'Container' else changed['Mounts'][0] if scope == 'Mounts' else changed[scope]
                target[field] = '__evidence_change__'
                with self.subTest(case=case):
                    self.assertNotEqual(baseline,mod._fingerprint(mod._container_evidence(changed)))
                executed.add(case)
        for field in mod._STATE_SHAPES:
            if field in ('Error','Health'):
                continue  # Explicit diagnostic/probe-history exclusions tested separately.
            case = 'State.'+field
            required.add(case)
            changed = deepcopy(container)
            changed['State'][field] = '__evidence_change__'
            with self.subTest(case=case):
                self.assertNotEqual(baseline,mod._fingerprint(mod._container_evidence(changed)))
            executed.add(case)
        for field in mod._ATTACHMENT_SHAPES:
            case = 'Attachment.'+field
            required.add(case)
            changed = deepcopy(container)
            changed['NetworkSettings']['Networks']['wildstone-routing'][field] = '__evidence_change__'
            with self.subTest(case=case):
                actual = mod._fingerprint(mod._container_evidence(changed))
                if field in mod._ASSIGNED:
                    self.assertEqual(baseline,actual)
                else:
                    self.assertNotEqual(baseline,actual)
            executed.add(case)
        self.assertEqual(required,executed)
        # Stable versus volatile NetworkSettings fields are an explicit partition.
        stable = {'Networks','Ports','SandboxID','SandboxKey'}
        self.assertTrue(stable <= mod._SETTINGS_SHAPES.keys())
        for field in mod._SETTINGS_SHAPES.keys()-stable:
            changed = deepcopy(container)
            changed['NetworkSettings'][field] = '__volatile_change__'
            with self.subTest(volatile=field):
                self.assertEqual(baseline,mod._fingerprint(mod._container_evidence(changed)))

    def test_review_stable_attachment_mutation_and_assigned_address_limit(self):
        reports = self.reports()
        self.target(reports)
        after = ("if key == 'container_inspect':\n"
            "    reports['container_inspect'][0]['NetworkSettings']['Networks']['wildstone-routing']['IPAddress'] = '192.0.2.7'\n"
            "    reports['network_inspect'][0]['Containers']['d'*64]['IPv4Address'] = '192.0.2.7/24'\n"
            f"    json.dump(reports,open({str(self.root / 'reports.json')!r},'w'))")
        self.install_reports(reports,after)
        self.assertEqual('healthy',self.observe().outcome)  # Assigned addresses are explicitly not configuration authority.
        reports = self.reports()
        self.target(reports)
        after = ("if key == 'container_inspect':\n"
            "    reports['container_inspect'][0]['NetworkSettings']['Networks']['wildstone-routing']['GwPriority'] = 1\n"
            f"    json.dump(reports,open({str(self.root / 'reports.json')!r},'w'))")
        self.install_reports(reports,after)
        self.assertEqual('refused',self.observe().outcome)

    def test_review_engine_capability_ranges_not_fixture_conjunction(self):
        supported = (('26.0.0','1.45','1.24'),('26.1.4+vendor.1','1.45','1.30'),
            ('27.5.1','1.47','1.24'),('28.0.0','1.48','1.24'),('28.5.1','1.51','1.40'),
            ('29.0.0','1.52','1.44'))
        for version,api,minimum in supported:
            reports = self.reports()
            self.target(reports)
            reports['version']['Server'].update(Version=version,ApiVersion=api,MinAPIVersion=minimum)
            reports['info']['ServerVersion'] = version
            self.install_reports(reports)
            with self.subTest(version=version,api=api):
                self.assertEqual('healthy',self.observe().outcome)

    def test_review_inconsistent_or_insufficient_capabilities_refuse(self):
        cases = {
            'engine-below-bootstrap':lambda r:r['version']['Server'].update(Version='25.0.5',ApiVersion='1.45'),
            'api-below-alias-contract':lambda r:r['version']['Server'].update(Version='26.0.0',ApiVersion='1.44'),
            'impossible-minimum':lambda r:r['version']['Server'].update(ApiVersion='1.48',MinAPIVersion='1.51'),
            'impossible-engine-family-api':lambda r:r['version']['Server'].update(Version='26.0.0',ApiVersion='1.51'),
            'prerelease':lambda r:r['version']['Server'].update(Version='26.0.0-rc.1',ApiVersion='1.45'),
            'info-server-inconsistent':lambda r:r['info'].update(ServerVersion='26.0.0'),
            'client-too-old':lambda r:r['version'].update(Client={'ApiVersion':'1.44'}),
            'client-below-server-min':lambda r:(r['version'].update(Client={'ApiVersion':'1.45'}),r['version']['Server'].update(MinAPIVersion='1.48')),
        }
        for case,mutate in cases.items():
            reports = self.reports()
            self.target(reports)
            mutate(reports)
            self.install_reports(reports)
            with self.subTest(case=case):
                self.assertEqual('refused',self.observe().outcome)

    def test_review_full_configuration_matching_and_lifecycle(self):
        cases = {
            'oom-running':lambda c:c['State'].update(OOMKilled=True),
            'running-exit':lambda c:c['State'].update(ExitCode=7),
            'running-zero-pid':lambda c:c['State'].update(Pid=0),
            'running-finished':lambda c:c['State'].update(FinishedAt='2026-12-16T01:00:00Z'),
            'restart-retries':lambda c:c['HostConfig']['RestartPolicy'].update(MaximumRetryCount=7),
            'exposed-extra':lambda c:c['Config'].update(ExposedPorts={'81/tcp':{}}),
            'hostname':lambda c:c['Config'].update(Hostname='foreign'),
            'attach-stdin':lambda c:c['Config'].update(AttachStdin=True),
            'attach-stdout':lambda c:c['Config'].update(AttachStdout=False),
            'args-escaped':lambda c:c['Config'].update(ArgsEscaped=True),
            'path':lambda c:c.update(Path='/foreign'),
            'args':lambda c:c.update(Args=['foreign']),
            'apparmor':lambda c:c.update(AppArmorProfile='unconfined'),
            'mount-label':lambda c:c.update(MountLabel='foreign'),
            'process-label':lambda c:c.update(ProcessLabel='foreign'),
            'mount-mode':lambda c:c['Mounts'][0].update(Mode='z'),
        }
        for case,mutate in cases.items():
            reports = self.reports()
            container = self.target(reports)
            mutate(container)
            self.install_reports(reports)
            with self.subTest(case=case):
                self.assertIn(self.observe().outcome,('conflict','refused'))

    def test_review_operational_evidence_includes_stable_excludes_volatile(self):
        from copy import deepcopy
        mod = self.observer()
        reports = self.reports()
        container = self.target(reports)
        self.assertTrue(hasattr(mod,'_container_evidence'),'missing complete operational evidence projection')
        original = mod._fingerprint(mod._container_evidence(container))
        stable_mutations = {
            'created':lambda c:c.update(Created='2026-12-16T00:00:00Z'),
            'path':lambda c:c.update(Path='foreign'),
            'apparmor':lambda c:c.update(AppArmorProfile='foreign'),
            'health-streak':lambda c:c['State']['Health'].update(FailingStreak=9),
            'links':lambda c:c['NetworkSettings']['Networks']['wildstone-routing'].update(Links=['foreign:alias']),
            'driver-options':lambda c:c['NetworkSettings']['Networks']['wildstone-routing'].update(DriverOpts={'x':'y'}),
            'ipam':lambda c:c['NetworkSettings']['Networks']['wildstone-routing'].update(IPAMConfig={'IPv4Address':'192.0.2.7'}),
            'sandbox':lambda c:c['NetworkSettings'].update(SandboxKey='/var/run/docker/netns/new'),
            'mount-mode':lambda c:c['Mounts'][0].update(Mode='z'),
        }
        for case,mutate in stable_mutations.items():
            changed = deepcopy(container)
            mutate(changed)
            with self.subTest(case=case):
                self.assertNotEqual(original,mod._fingerprint(mod._container_evidence(changed)))
        changed = deepcopy(container)
        changed['NetworkSettings']['Networks']['wildstone-routing'].update(IPAddress='192.0.2.9',MacAddress='02:00:00:00:00:01')
        changed['State']['Health']['Log'] = [{'Start':'2026-12-16T00:00:00Z','End':'2026-12-16T00:00:01Z','ExitCode':0,'Output':'never retain this diagnostic'}]
        self.assertEqual(original,mod._fingerprint(mod._container_evidence(changed)))
        self.assertNotIn('never retain',str(mod._container_evidence(changed)))

    def test_review_operational_shape_tables_are_complete_and_executable(self):
        mod = self.observer()
        expected = {
            '_CONFIG_SHAPES':'Image Labels Hostname Domainname User AttachStdin AttachStdout AttachStderr ExposedPorts Tty OpenStdin StdinOnce Env Cmd Healthcheck ArgsEscaped Volumes WorkingDir Entrypoint NetworkDisabled MacAddress OnBuild StopSignal StopTimeout Shell',
            '_STATE_SHAPES':'Status Running Paused Restarting Dead ExitCode Pid OOMKilled Error StartedAt FinishedAt Health',
            '_CONTAINER_SHAPES':'Id Name Image Platform Path Args RestartCount AppArmorProfile MountLabel ProcessLabel Created',
            '_MOUNT_SHAPES':'Type Source Destination Mode RW Propagation Name Driver SubPath',
            '_HOST_MOUNT_SHAPES':'Type Source Target ReadOnly Consistency BindOptions VolumeOptions TmpfsOptions ImageOptions',
            '_ATTACHMENT_SHAPES':'NetworkID EndpointID IPAMConfig Links Aliases MacAddress Gateway IPAddress IPPrefixLen IPv6Gateway GlobalIPv6Address GlobalIPv6PrefixLen DriverOpts DNSNames GwPriority',
            '_SETTINGS_SHAPES':'Networks Ports Bridge SandboxID SandboxKey HairpinMode LinkLocalIPv6Address LinkLocalIPv6PrefixLen SecondaryIPAddresses SecondaryIPv6Addresses EndpointID Gateway GlobalIPv6Address GlobalIPv6PrefixLen IPAddress IPPrefixLen IPv6Gateway MacAddress',
        }
        for scope,names in expected.items():
            with self.subTest(scope=scope):
                self.assertTrue(hasattr(mod,scope),'missing whole-scope shape matrix '+scope)
                shapes = getattr(mod,scope)
                self.assertEqual(set(names.split()),set(shapes))
        self.assertTrue(hasattr(mod,'_HOST_SHAPES'),'missing complete HostConfig matrix')
        self.assertEqual(set(mod._HOST_DEFAULTS)|mod._HOST_CHECKED,set(mod._HOST_SHAPES))
        executed = set()
        required = set()
        def walk(scope, shapes):
            for field,spec in shapes.items():
                case = scope+'.'+field
                required.add(case)
                unwrapped = spec
                while type(unwrapped) is tuple and unwrapped[0] == 'nullable':
                    unwrapped = unwrapped[1]
                bad = [] if unwrapped == 'bool' else False
                with self.subTest(case=case),self.assertRaises(ValueError):
                    mod._field_shapes({field:bad},shapes)
                executed.add(case)
                current = spec
                while type(current) is tuple:
                    kind,current = current
                    if kind == 'record':
                        walk(case,current)
                        break
        for scope in (*expected,'_HOST_SHAPES','_NETWORK_SHAPES'):
            walk(scope,getattr(mod,scope))
        self.assertEqual(required,executed)
        self.assertGreater(len(executed),200)

    def test_review_config_and_unrelated_inventory_shape_reproductions(self):
        for unrelated in (False,True):
            for field in ('ExposedPorts','IPAddress'):
                reports = self.reports()
                container = self.target(reports)
                if unrelated:
                    container['Config']['Labels'] = {}
                    container['Name'] = '/unrelated-app'
                    reports['container_list'][0].update(Names='unrelated-app',Labels='')
                    reports['network_inspect'][0]['Containers']['d'*64]['Name'] = 'unrelated-app'
                if field == 'ExposedPorts':
                    container['Config'][field] = False
                else:
                    container['NetworkSettings']['Networks']['wildstone-routing'][field] = []
                self.install_reports(reports)
                with self.subTest(unrelated=unrelated,field=field):
                    self.assertEqual('refused',self.observe().outcome)

    def test_review_network_operational_matrix(self):
        cases = {
            'foreign-alias':('Aliases',['audiobookshelf-audiobookshelf-1','audiobookshelf','foreign']),
            'missing-generated-alias':('Aliases',['audiobookshelf']),
            'links':('Links',['foreign:alias']),
            'driver-options':('DriverOpts',{'foreign':'option'}),
            'static-ipam':('IPAMConfig',{'IPv4Address':'192.0.2.9'}),
            'gateway-priority':('GwPriority',7),
            'foreign-dns':('DNSNames',['audiobookshelf-audiobookshelf-1','audiobookshelf','d'*12,'foreign']),
            'invalid-address-shape':('IPAddress',[]),
            'invalid-prefix':('IPPrefixLen',True),
        }
        for case,(key,value) in cases.items():
            reports = self.reports()
            container = self.target(reports)
            container['NetworkSettings']['Networks']['wildstone-routing'][key] = value
            self.install_reports(reports)
            with self.subTest(case=case):
                self.assertIn(self.observe().outcome,('conflict','refused'))

    def test_review_changed_links_cannot_revalidate_healthy(self):
        mod = self.observer()
        reports = self.reports()
        self.target(reports)
        self.install_reports(reports)
        snapshot = self.observe()
        self.assertEqual('healthy',snapshot.outcome)
        reports['container_inspect'][0]['NetworkSettings']['Networks']['wildstone-routing']['Links'] = ['foreign:alias']
        self.reports_path.write_text(json.dumps(reports))
        current = mod.revalidate(snapshot,self.request(),catalog_root=str(CATALOG_ROOT),backend=self.backend(),
            local_host=mod.LocalHost(HOST_ID,'synthetic-daemon','synthetic-host','linux/amd64'))
        self.assertEqual(('refused','stale'),(current.outcome,current.reason))

    def test_exact_healthy_abs_through_production_transport(self):
        reports = self.reports()
        self.target(reports)
        self.install_reports(reports)
        result = self.observe()
        self.assertEqual('healthy', result.outcome)
        self.assertEqual('observed', result.reason)
        self.assertTrue(any(c['argv'][4:7] == ['container','inspect','--'] for c in self.calls()))

    def test_changed_nonmatching_configuration_is_stale_not_stable_conflict(self):
        reports = self.reports()
        target = self.target(reports)
        target['HostConfig']['Memory'] = 512
        after = ("if key == 'container_inspect':\n"
            "    reports['container_inspect'][0]['HostConfig']['Memory'] = 1024\n"
            f"    json.dump(reports, open({str(self.root / 'reports.json')!r},'w'))")
        self.install_reports(reports, after)
        self.assertEqual('refused', self.observe().outcome)

    def test_contradictory_network_membership_refuses(self):
        reports = self.reports()
        self.target(reports)
        reports['network_inspect'][0]['Containers']['d'*64]['EndpointID'] = 'f'*64
        self.install_reports(reports)
        self.assertEqual('refused', self.observe().outcome)

    def test_whole_report_malformed_and_contradictory_objects_refuse(self):
        from copy import deepcopy
        mutations = {
            'network-name-id':lambda r:r['network_inspect'][0].update(Name='foreign-network'),
            'network-unlisted-container':lambda r:r['network_inspect'][0]['Containers'].update({'f'*64:dict(r['network_inspect'][0]['Containers']['d'*64],Name='foreign')}),
            'network-label-shape':lambda r:r['network_inspect'][0].update(Labels=[]),
            'network-ipam-shape':lambda r:r['network_inspect'][0].update(IPAM=[]),
            'image-config-shape':lambda r:r['image_inspect'][0].update(Config=[]),
            'image-duplicate-id':lambda r:r['image_inspect'].append(deepcopy(r['image_inspect'][0])),
            'image-digest-duplicate':lambda r:r['image_inspect'][0]['RepoDigests'].append(r['image_inspect'][0]['RepoDigests'][0]),
            'container-trailing-malformed':lambda r:r['container_inspect'].append({'Id':'f'*64}),
            'listing-invalid-unrelated':lambda r:r['container_list'].append({'ID':'bad','Names':'foreign','State':'running','Labels':''}),
            'container-platform':lambda r:r['container_inspect'][0].update(Platform='windows'),
            'state-contradiction':lambda r:r['container_inspect'][0]['State'].update(Running=False),
            'state-health-shape':lambda r:r['container_inspect'][0]['State']['Health'].update(Log=[{'Output':'private'}]),
            'state-pid-type':lambda r:r['container_inspect'][0]['State'].update(Pid='private'),
            'port-integer':lambda r:r['container_inspect'][0]['HostConfig'].update(PortBindings={'80/tcp':[{'HostIp':'','HostPort':80}]}),
            'port-leading-zero':lambda r:r['container_inspect'][0]['HostConfig'].update(PortBindings={'80/tcp':[{'HostIp':'','HostPort':'080'}]}),
            'alias-shape':lambda r:r['container_inspect'][0]['NetworkSettings']['Networks']['wildstone-routing'].update(Aliases='app'),
            'mount-bool':lambda r:r['container_inspect'][0]['Mounts'][0].update(RW=1),
        }
        for name, mutate in mutations.items():
            reports = self.reports()
            self.target(reports)
            mutate(reports)
            self.install_reports(reports)
            with self.subTest(case=name):
                self.assertEqual('refused', self.observe().outcome)

    def test_attachment_identity_changes_across_passes_refuse(self):
        reports = self.reports()
        self.target(reports)
        after = ("if key == 'container_inspect':\n"
            "    reports['container_inspect'][0]['NetworkSettings']['Networks']['wildstone-routing']['EndpointID'] = 'f'*64\n"
            f"    json.dump(reports, open({str(self.root / 'reports.json')!r},'w'))")
        self.install_reports(reports, after)
        self.assertEqual('refused', self.observe().outcome)

    def test_runtime_change_during_final_source_render_is_stale(self):
        self.install_reports(self.reports())
        model = (PROJECT_ROOT / 'compose.rendered.json').read_text()
        counter = self.root / 'compose-count'
        self.fixture(self.compose,
            "if sys.argv[1:] == ['version', '--short']:\n    print('2.40.3')\nelse:\n"
            f"    p = {str(counter)!r}\n"
            "    count = int(open(p).read()) if os.path.exists(p) else 0\n"
            "    open(p,'w').write(str(count+1))\n"
            "    if count == 1:\n"
            f"        reports = json.load(open({str(self.reports_path)!r}))\n"
            "        reports['info']['ID'] = 'replacement-daemon'\n"
            f"        json.dump(reports, open({str(self.reports_path)!r},'w'))\n"
            f"    print({model!r})")
        self.assertEqual('refused', self.observe().outcome)

    def test_unrelated_malformed_host_mount_is_not_hidden_by_selection(self):
        reports = self.reports()
        target = self.target(reports)
        target['Config']['Labels']['com.docker.compose.project'] = 'other'
        target['Name'] = '/other-app-1'
        row = reports['container_list'][0]
        row['Names'] = 'other-app-1'
        row['Labels'] = ','.join(k+'='+v for k,v in target['Config']['Labels'].items())
        target['HostConfig']['Mounts'][0]['BindOptions']['CreateMountpoint'] = 'false'
        self.install_reports(reports)
        self.assertEqual('refused', self.observe().outcome)

    def test_nonreviewed_host_config_cannot_be_healthy(self):
        reports = self.reports()
        target = self.target(reports)
        target['HostConfig']['Devices'] = [{'PathOnHost':'/dev/unsafe','PathInContainer':'/dev/unsafe','CgroupPermissions':'rwm'}]
        self.install_reports(reports)
        self.assertEqual('conflict', self.observe().outcome)

    def test_declared_published_port_must_match_target(self):
        reports = self.reports()
        target = self.target(reports)
        target['HostConfig']['PortBindings'] = {'80/tcp':[{'HostIp':'0.0.0.0','HostPort':'18080'}]}
        target['NetworkSettings']['Ports'] = target['HostConfig']['PortBindings']
        self.install_reports(reports)
        self.assertEqual('conflict', self.observe().outcome)

    def test_falsey_wrong_shapes_and_unreviewed_network_fields_refuse(self):
        mutations = {
            'env':lambda r:r['container_inspect'][0]['Config'].update(Env={}),
            'aliases':lambda r:r['container_inspect'][0]['NetworkSettings']['Networks']['wildstone-routing'].update(Aliases={}),
            'ipam':lambda r:r['network_inspect'][0]['IPAM'].update(Config={}),
            'network-extension':lambda r:r['container_inspect'][0]['NetworkSettings'].update(PrivateExtension={}),
            'attachment-extension':lambda r:r['container_inspect'][0]['NetworkSettings']['Networks']['wildstone-routing'].update(PrivateExtension={}),
        }
        for case,mutate in mutations.items():
            reports = self.reports()
            self.target(reports)
            mutate(reports)
            self.install_reports(reports)
            with self.subTest(case=case):
                self.assertEqual('refused',self.observe().outcome)

    def test_immutable_image_configuration_change_between_reads_refuses(self):
        reports = self.reports()
        reports['image_inspect'][0]['Config'] = {'WorkingDir':'/old'}
        after = ("if key == 'image_inspect':\n"
            "    reports['image_inspect'][0]['Config']['WorkingDir'] = '/new'\n"
            f"    json.dump(reports, open({str(self.root / 'reports.json')!r},'w'))")
        self.install_reports(reports,after)
        self.assertEqual('refused',self.observe().outcome)

    def test_unknown_additive_fields_are_not_silently_accepted(self):
        for report in ('version','info','image_inspect','network_inspect'):
            reports = self.reports()
            self.target(reports)
            value = reports[report]
            (value[0] if type(value) is list else value)['UnreviewedPrivateExtension'] = {'data':'private'}
            self.install_reports(reports)
            with self.subTest(report=report):
                self.assertEqual('refused',self.observe().outcome)

    def test_effective_image_config_is_authority_not_only_image_id(self):
        reports = self.reports()
        target = self.target(reports)
        target['Config']['WorkingDir'] = '/foreign'
        self.install_reports(reports)
        self.assertEqual('conflict',self.observe().outcome)

    def test_lifecycle_and_foreign_mixed_duplicates_never_healthy(self):
        from copy import deepcopy
        cases = ('stopped','unhealthy','starting','paused','restarting','created','dead','foreign','mixed','duplicate')
        for case in cases:
            reports = self.reports()
            target = self.target(reports)
            expected = 'conflict'
            state = target['State']
            if case == 'stopped':
                state.update(Status='exited',Running=False)
                reports['container_list'][0]['State'] = 'exited'
                expected = 'unhealthy'
            elif case == 'unhealthy':
                state['Health'].update(Status='unhealthy',FailingStreak=2)
                expected = 'unhealthy'
            elif case == 'starting':
                state['Health']['Status'] = 'starting'
            elif case in ('paused','restarting','created','dead'):
                state.update(Status=case,Running=case in ('paused','restarting'),Paused=case=='paused',Restarting=case=='restarting',Dead=case=='dead')
                reports['container_list'][0]['State'] = case
            elif case == 'foreign':
                target['Config']['Labels']['com.docker.compose.project'] = 'foreign'
            elif case == 'mixed':
                target['Config']['Labels']['com.docker.compose.service'] = 'foreign'
            elif case == 'duplicate':
                duplicate = deepcopy(target)
                duplicate.update(Id='f'*64, Name='/audiobookshelf-audiobookshelf-2')
                reports['container_inspect'].append(duplicate)
                reports['container_list'].append(dict(reports['container_list'][0],ID='f'*64,Names=duplicate['Name'][1:]))
                reports['network_inspect'][0]['Containers']['f'*64] = dict(reports['network_inspect'][0]['Containers']['d'*64],Name=duplicate['Name'][1:])
            reports['container_list'][0]['Labels'] = ','.join(k+'='+v for k,v in target['Config']['Labels'].items())
            self.install_reports(reports)
            with self.subTest(case=case):
                self.assertEqual(expected,self.observe().outcome)

    def test_exact_config_field_drift_never_healthy(self):
        mutations = {
            'bind-source':lambda t:t['Mounts'][0].update(Source='/wrong'),
            'bind-target':lambda t:t['Mounts'][0].update(Destination='/wrong'),
            'bind-access':lambda t:t['Mounts'][-1].update(RW=True),
            'bind-create':lambda t:t['HostConfig']['Mounts'][0]['BindOptions'].update(CreateMountpoint=True),
            'image-id':lambda t:t.update(Image='sha256:'+'f'*64),
            'image-reference':lambda t:t['Config'].update(Image='foreign:latest'),
            'user':lambda t:t['Config'].update(User='0:0'),
            'environment':lambda t:t['Config'].update(Env=['TZ=UTC']),
            'command':lambda t:t['Config'].update(Cmd=['foreign']),
            'root-access':lambda t:t['HostConfig'].update(ReadonlyRootfs=False),
            'capabilities':lambda t:t['HostConfig'].update(CapAdd=['ALL']),
            'privileged':lambda t:t['HostConfig'].update(Privileged=True),
            'health-config':lambda t:t['Config']['Healthcheck'].update(Retries=1),
            'missing-network':lambda t:t['NetworkSettings'].update(Networks={}),
            'extra-network':lambda t:t['NetworkSettings']['Networks'].update(foreign={'NetworkID':'f'*64,'EndpointID':'','Aliases':[]}),
        }
        for case, mutate in mutations.items():
            reports = self.reports()
            target = self.target(reports)
            mutate(target)
            if case == 'missing-network':
                # Keep reports coherent: configuration drift is conflict;
                # contradictory membership reports are a separate refusal test.
                reports['network_inspect'][0]['Containers'] = {}
            self.install_reports(reports)
            with self.subTest(case=case):
                self.assertEqual('conflict',self.observe().outcome)

    def test_missing_or_unsupported_prerequisites_are_closed_refusals(self):
        mutations = {
            'daemon-version':lambda r:r['version']['Server'].update(Version='25.0.0'),
            'api':lambda r:r['version']['Server'].update(ApiVersion='1.44'),
            'platform':lambda r:r['version']['Server'].update(Arch='arm64'),
            'host':lambda r:r['info'].update(ID='foreign'),
            'network-absent':lambda r:r.update(network_list=[]),
            'network-conflict':lambda r:r['network_inspect'][0].update(Driver='overlay'),
            'network-duplicate':lambda r:r['network_list'].append(dict(r['network_list'][0],ID='f'*64)),
            'image-absent':lambda r:r.update(image_inspect=[]),
            'image-digest':lambda r:r['image_inspect'][0].update(RepoDigests=['foreign@sha256:'+'f'*64]),
            'image-platform':lambda r:r['image_inspect'][0].update(Architecture='arm64'),
        }
        for case, mutate in mutations.items():
            reports = self.reports()
            mutate(reports)
            self.install_reports(reports)
            with self.subTest(case=case):
                self.assertEqual('refused',self.observe().outcome)
        self.fixture(self.docker,"sys.stderr.write('private daemon unavailable');sys.exit(1)")
        self.assertEqual('refused',self.observe().outcome)
        self.compose_model_fixture(version='2.39.0')
        self.assertEqual('refused',self.observe().outcome)

    def test_revalidate_is_opaque_exact_and_detects_state_changes(self):
        import copy
        mod = self.observer()
        reports = self.reports()
        target = self.target(reports)
        self.install_reports(reports)
        snapshot = self.observe()
        arguments = dict(catalog_root=str(CATALOG_ROOT),backend=self.backend(),local_host=mod.LocalHost(HOST_ID,'synthetic-daemon','synthetic-host','linux/amd64'))
        self.assertEqual('healthy',mod.revalidate(snapshot,self.request(),**arguments).outcome)
        target['State']['Health'].update(Status='unhealthy',FailingStreak=1)
        self.reports_path.write_text(json.dumps(reports))
        stale = mod.revalidate(snapshot,self.request(),**arguments)
        self.assertEqual(('refused','stale'),(stale.outcome,stale.reason))
        with self.assertRaises(Exception): copy.copy(snapshot)
        with self.assertRaises(Exception): mod.RuntimeSnapshot()
        with self.assertRaises(Exception): snapshot.outcome = 'healthy'
        with self.assertRaises(Exception): mod.revalidate(object.__new__(mod.RuntimeSnapshot),self.request(),**arguments)
        self.assertEqual('<RuntimeSnapshot>',repr(snapshot))

    def test_raw_report_bounds_duplicate_keys_depth_and_redaction(self):
        self.install_reports(self.reports())
        for raw in ('{"Server":{},"Server":{}}','['*100+'0'+']'*100,'not-json','x'*1048577):
            self.fixture(self.docker,f"sys.stdout.write({raw!r})")
            with self.subTest(case=raw[:20]):
                snapshot = self.observe()
                self.assertEqual('refused',snapshot.outcome)
                self.assertNotIn(raw[:20],repr(snapshot))

    def future(self):
        """Synthetic future catalog derived from checked-in reviewed source.

        Not a deployable catalog entry: no new image/application qualification.
        It goes through production inventory/digest/full-model validation.
        """
        import shutil
        from catalog.render import canonical_project_digest
        root = self.root / 'future-catalog'
        project = root / 'projects/future-reader'
        shutil.copytree(PROJECT_ROOT,project)
        for path in project.iterdir():
            path.write_bytes(path.read_bytes().replace(b'audiobookshelf',b'future-reader'))
        model = json.loads((project / 'compose.rendered.json').read_text())
        model['services']['future-reader']['ports'] = [{'host_ip':'127.0.0.1','mode':'ingress','protocol':'tcp','published':'18080','target':80}]
        (project / 'compose.rendered.json').write_text(json.dumps(model,sort_keys=True,separators=(',',':'))+'\n')
        source = (project / 'compose.yaml').read_text().replace('    expose:', '    ports:\n      - target: 80\n        published: "18080"\n        host_ip: 127.0.0.1\n        protocol: tcp\n        mode: ingress\n    expose:')
        (project / 'compose.yaml').write_text(source)
        digest = canonical_project_digest((p.name,bool(p.stat().st_mode & 0o111),p.read_bytes()) for p in sorted(project.iterdir()))
        catalog = json.loads((CATALOG_ROOT / 'catalog-v1.json').read_text())
        selected = catalog['projects'][0]
        selected.update(catalog_project_id='future-reader',catalog_project_digest=digest,template_root='projects/future-reader')
        (root / 'catalog-v1.json').write_text(json.dumps(catalog))
        document = self.request().as_dict()
        document['project_name'] = 'future-reader'
        document['catalog'].update(id='future-reader',digest=digest)
        for binding in document['bindings']:
            binding['path'] = binding['path'].replace('audiobookshelf','future-reader')
        reports = self.reports()
        self.target(reports)
        reports = json.loads(json.dumps(reports).replace('audiobookshelf','future-reader'))
        ports = {'80/tcp':[{'HostIp':'127.0.0.1','HostPort':'18080'}]}
        reports['container_inspect'][0]['HostConfig']['PortBindings'] = ports
        reports['container_inspect'][0]['NetworkSettings']['Ports'] = ports
        self.install_reports(reports)
        self.compose_model_fixture(json.dumps(model))
        return root, InstallRequestV1.from_json(json.dumps(document)), reports

    def test_future_reviewed_fixture_and_foreign_published_port_conflicts(self):
        from copy import deepcopy
        mod = self.observer()
        root,request,reports = self.future()
        arguments = dict(catalog_root=str(root),backend=self.backend(),local_host=mod.LocalHost(HOST_ID,'synthetic-daemon','synthetic-host','linux/amd64'))
        self.assertEqual('healthy',mod.inspect(request,**arguments).outcome)
        foreign = deepcopy(reports['container_inspect'][0])
        foreign.update(Id='f'*64,Name='/foreign-app-1')
        foreign['Config']['Labels'] = {}
        reports['container_inspect'] = [foreign]
        reports['container_list'] = [dict(ID='f'*64,Names='foreign-app-1',State='running',Labels='')]
        endpoints = reports['network_inspect'][0]['Containers']
        endpoint = endpoints.pop('d'*64)
        endpoint['Name'] = 'foreign-app-1'
        endpoints['f'*64] = endpoint
        for ip,expected in (('127.0.0.1','conflict'),('0.0.0.0','conflict'),('::','conflict'),('127.0.0.2','absent')):
            for location in (foreign['HostConfig']['PortBindings'],foreign['NetworkSettings']['Ports']):
                location['80/tcp'][0]['HostIp'] = ip
            self.reports_path.write_text(json.dumps(reports))
            with self.subTest(ip=ip):
                self.assertEqual(expected,mod.inspect(request,**arguments).outcome)

    def test_changed_foreign_port_conflict_identity_is_stale(self):
        mod = self.observer()
        root,request,reports = self.future()
        foreign = reports['container_inspect'][0]
        foreign['Name'] = '/foreign-app-1'
        foreign['Config']['Labels'] = {}
        row = reports['container_list'][0]
        row.update(Names='foreign-app-1',Labels='')
        reports['network_inspect'][0]['Containers']['d'*64]['Name'] = 'foreign-app-1'
        after = ("if key == 'container_inspect':\n"
            "    reports['container_inspect'][0]['Id'] = 'f'*64\n"
            "    reports['container_list'][0]['ID'] = 'f'*64\n"
            "    entries = reports['network_inspect'][0]['Containers']\n"
            "    if 'd'*64 in entries: entries['f'*64] = entries.pop('d'*64)\n"
            f"    json.dump(reports, open({str(self.root / 'reports.json')!r},'w'))")
        self.install_reports(reports,after)
        self.compose_model_fixture((root / 'projects/future-reader/compose.rendered.json').read_text())
        result = mod.inspect(request,catalog_root=str(root),backend=self.backend(),local_host=mod.LocalHost(HOST_ID,'synthetic-daemon','synthetic-host','linux/amd64'))
        self.assertEqual('refused',result.outcome)

    def test_unsupported_reviewed_platform_refuses_even_when_target_absent(self):
        from catalog.render import canonical_project_digest
        mod = self.observer()
        root,request,reports = self.future()
        project = root / 'projects/future-reader'
        model = json.loads((project / 'compose.rendered.json').read_text())
        model['services']['future-reader']['platform'] = 'linux/arm64'
        (project / 'compose.rendered.json').write_text(json.dumps(model,sort_keys=True,separators=(',',':'))+'\n')
        path = project / 'compose.yaml'
        path.write_text(path.read_text().replace('linux/amd64','linux/arm64'))
        digest = canonical_project_digest((p.name,bool(p.stat().st_mode & 0o111),p.read_bytes()) for p in sorted(project.iterdir()))
        path = root / 'catalog-v1.json'
        catalog = json.loads(path.read_text())
        catalog['projects'][0]['catalog_project_digest'] = digest
        path.write_text(json.dumps(catalog))
        document = request.as_dict()
        document['catalog']['digest'] = digest
        request = InstallRequestV1.from_json(json.dumps(document))
        reports.update(container_list=[],container_inspect=[])
        reports['network_inspect'][0]['Containers'] = {}
        self.install_reports(reports)
        self.compose_model_fixture(json.dumps(model))
        result = mod.inspect(request,catalog_root=str(root),backend=self.backend(),local_host=mod.LocalHost(HOST_ID,'synthetic-daemon','synthetic-host','linux/amd64'))
        self.assertEqual('refused',result.outcome)

    def test_real_compose_config_and_version_with_synthetic_daemon_reports(self):
        from dataclasses import replace
        executable = '/usr/libexec/docker/cli-plugins/docker-compose'
        if not Path(executable).is_file():
            self.skipTest('install standalone Compose 2.40.3 to run real config qualification')
        reports = self.reports()
        self.target(reports)
        self.install_reports(reports)
        mod = self.observer()
        backend = replace(self.backend(),compose_executable=executable,endpoint='unix:///nonexistent-wildstone-391.sock')
        result = mod.inspect(self.request(),catalog_root=str(CATALOG_ROOT),backend=backend,
            local_host=mod.LocalHost(HOST_ID,'synthetic-daemon','synthetic-host','linux/amd64'))
        self.assertEqual('healthy',result.outcome)
        # Docker remains the explicitly trusted synthetic executable. This test
        # qualifies installed Compose config/version only, not a live daemon.
        self.assertTrue(all(c['argv'][3]=='unix:///nonexistent-wildstone-391.sock' for c in self.calls()))

    def test_source_authority_is_revalidated_during_runtime_reads(self):
        mod = self.observer()
        root,request,reports = self.future()
        path = root / 'projects/future-reader/compose.fixture.env'
        before = path.read_bytes()
        after = ("if key == 'info':\n"
            f"    path = {str(path)!r}\n"
            "    original = open(path,'rb').read()\n"
            "    open(path,'wb').write(original+b'\\n')\n"
            "    open(path,'wb').write(original)\n")
        self.install_reports(reports,after)
        model = (root / 'projects/future-reader/compose.rendered.json').read_text()
        self.compose_model_fixture(model)
        result = mod.inspect(request,catalog_root=str(root),backend=self.backend(),
            local_host=mod.LocalHost(HOST_ID,'synthetic-daemon','synthetic-host','linux/amd64'))
        self.assertEqual('refused',result.outcome)
        self.assertEqual(before,path.read_bytes())

    def test_runtime_source_image_and_network_changes_on_revalidation_refuse(self):
        mod = self.observer()
        root,request,reports = self.future()
        arguments = dict(catalog_root=str(root),backend=self.backend(),local_host=mod.LocalHost(HOST_ID,'synthetic-daemon','synthetic-host','linux/amd64'))
        snapshot = mod.inspect(request,**arguments)
        self.assertEqual('healthy',snapshot.outcome)
        image = reports['image_inspect'][0]
        image['Id'] = 'sha256:'+'f'*64
        self.reports_path.write_text(json.dumps(reports))
        self.assertEqual('refused',mod.revalidate(snapshot,request,**arguments).outcome)
        image['Id'] = 'sha256:'+'c'*64
        reports['network_inspect'][0]['Options'] = {'com.docker.network.bridge.name':'other'}
        self.reports_path.write_text(json.dumps(reports))
        self.assertEqual('refused',mod.revalidate(snapshot,request,**arguments).outcome)
        reports['network_inspect'][0]['Options'] = {}
        self.reports_path.write_text(json.dumps(reports))
        path = root / 'projects/future-reader/compose.fixture.env'
        original = path.read_bytes()
        path.write_bytes(original+b'\n')
        path.write_bytes(original)
        self.assertEqual('refused',mod.revalidate(snapshot,request,**arguments).outcome)

    def test_hostile_exact_types_never_execute_hooks_or_subprocesses(self):
        mod = self.observer()
        class Hostile:
            def __iter__(self): raise AssertionError('iteration executed')
            def __fspath__(self): raise AssertionError('fspath executed')
            def __str__(self): raise AssertionError('str executed')
            def __eq__(self,other): raise AssertionError('comparison executed')
        class Text(str):
            def __len__(self): raise AssertionError('len executed')
        arguments = dict(catalog_root=str(CATALOG_ROOT),backend=self.backend(),local_host=mod.LocalHost(HOST_ID,'synthetic-daemon','synthetic-host','linux/amd64'))
        request = self.request()
        for field in ('request','catalog_root','backend','local_host','operation_limits'):
            for value in (Hostile(),Text('foreign')):
                given = dict(arguments)
                if field == 'request':
                    target = value
                else:
                    target = request
                    given[field] = value
                with self.subTest(field=field,kind=type(value)):
                    self.assertEqual('refused',mod.inspect(target,**given).outcome)
        self.assertFalse(self.log.exists())

    def test_cumulative_budget_and_eof_cleanup(self):
        from dataclasses import replace
        import os
        mod = self.observer()
        self.install_reports(self.reports())
        before = len(list(Path('/proc/self/fd').iterdir()))
        for ceiling in (0,1,2,5,20):
            self.log.unlink(missing_ok=True)
            result = self.observe(operation_limits=replace(self.module().DEFAULT_LIMITS,subprocesses=ceiling))
            self.assertEqual('refused',result.outcome)
            self.assertLessEqual(len(self.calls()) if self.log.exists() else 0,ceiling)
        self.fixture(self.docker,"os.close(1);os.close(2);time.sleep(20)")
        result = self.observe(operation_limits=replace(self.module().DEFAULT_LIMITS,subprocess_seconds=0.5))
        self.assertEqual('refused',result.outcome)
        self.assertEqual(before,len(list(Path('/proc/self/fd').iterdir())))
        self.assertFalse(any(p.name.startswith('wildstone-runtime-') for p in self.root.iterdir()))

    def test_interruption_closes_authority_and_transport_descriptors(self):
        import signal
        self.install_reports(self.reports())
        self.fixture(self.docker,'time.sleep(20)')
        before = len(list(Path('/proc/self/fd').iterdir()))
        previous = signal.getsignal(signal.SIGALRM)
        def interrupt(*args): raise KeyboardInterrupt
        signal.signal(signal.SIGALRM,interrupt)
        signal.setitimer(signal.ITIMER_REAL,1.5)
        try:
            with self.assertRaises(KeyboardInterrupt): self.observe()
        finally:
            signal.setitimer(signal.ITIMER_REAL,0)
            signal.signal(signal.SIGALRM,previous)
        self.assertEqual(before,len(list(Path('/proc/self/fd').iterdir())))
        self.assertFalse(any(p.name.startswith('wildstone-runtime-') for p in self.root.iterdir()))

    def test_absent_is_read_only_bounded_and_redacted(self):
        self.install_reports(self.reports())
        snapshot = self.observe()
        self.assertEqual('absent', snapshot.outcome)
        self.assertEqual('observed', snapshot.reason)
        self.assertNotIn('synthetic-daemon', repr(snapshot))
        calls = self.calls()
        self.assertTrue(any('config' in c['argv'] for c in calls))
        self.assertTrue(any('--all' in c['argv'] for c in calls))
        self.assertFalse(any(set(c['argv']) & {'pull','up','run','create','start','stop','rm','prune'} for c in calls))
        self.assertFalse(any(p.name.startswith('wildstone-runtime-') for p in self.root.iterdir()))
