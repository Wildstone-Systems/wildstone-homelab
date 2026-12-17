"""Guest half of real qualification; requires an owned VM seed marker.

Run only via real_install_qualification. All Docker mutations are restricted to
that guest's fresh daemon. Homarr onboarding and credentials use supported HTTP
APIs, never SQL, argv, environment or exported plaintext reports.
"""
from __future__ import annotations
import hashlib
import http.cookiejar
import json
import os
from pathlib import Path
import secrets
import shutil
import sys
import tempfile
import time
import types
from urllib.error import HTTPError
from urllib.parse import urlencode, quote
from urllib.request import Request, build_opener, HTTPCookieProcessor

from catalog.tests.real_install_qualification import (ROOT, HOMARR_IMAGE, ABS_IMAGE,
    QualificationError, validate_guest_marker)


def canonical(value):
    return json.dumps(value,sort_keys=True,separators=(',',':')).encode()


def execute(token):
    validate_guest_marker('/run/issue391-owner',token)
    if os.geteuid() != 0: raise QualificationError('guest root required')
    root = Path(tempfile.mkdtemp(prefix=token+'-',dir='/home/wildstone/scratch'))
    root.chmod(0o700)
    path = ROOT/'platform/homarr/tests/real_homarr_smoke.py'
    harness = types.ModuleType('qualification_homarr_transport'); harness.__file__ = str(path)
    sys.modules[harness.__name__] = harness
    exec(compile(path.read_bytes(),str(path),'exec'),harness.__dict__)
    private = root/'docker-config'; private.mkdir(mode=0o700)
    (private/'config.json').write_text('{}\n')
    os.environ['DOCKER_CONFIG'] = str(private)
    docker = ['/usr/bin/docker','--config',str(private),'--host','unix:///var/run/docker.sock']
    commands=[]; sensitive=[]; resources=[]; mounts=[]; stage='setup'
    report={'schema_version':1,'token':token,'root':str(root),'result':'pending',
            'commands':commands,'resources':resources,'external_mounts':mounts,'qualification':'real-isolated-daemon-and-HTTP'}
    def save():
        document=json.dumps(report,indent=2)+'\n'
        if any(value and value in document for value in sensitive): raise QualificationError('sensitive report refused')
        (root/'report.json').write_text(document)
    def run(argv, timeout=120, allowed=(0,)):
        result=harness.run_capture(argv,timeout=timeout,allowed=tuple(range(256)))
        if any(value and value in result.combined for value in sensitive):
            raise QualificationError('credential emitted by process')
        if result.returncode not in allowed:
            markers=[m for m in ('no such host','network is unreachable','context deadline exceeded',
                'not found','TLS handshake timeout','permission denied','connection refused',
                'no space left on device','manifest unknown') if m.lower() in result.combined.lower()]
            report.setdefault('command_failures',[]).append({'argv':argv,'exit':result.returncode,
                'diagnostic_markers':markers,'stdout_sha256':hashlib.sha256(result.stdout.encode()).hexdigest(),
                'stderr_sha256':hashlib.sha256(result.stderr.encode()).hexdigest()})
            if not sensitive:
                # Before fixture credential creation, retain bounded diagnostics
                # for real protocol/model failures rather than inventing a cause.
                report['command_failures'][-1]['precredential_stderr']=result.stderr[-12000:]
            save()
            raise QualificationError('bounded command failed; see redacted command failure evidence')
        return result
    def d(*args,timeout=120): return run(docker+list(args),timeout=timeout).stdout.strip()
    def inspect(identifier): return json.loads(d('inspect',identifier))[0]
    def write_private(path,value): path.write_bytes(value); path.chmod(0o600)
    save()
    homarr_id=None; routing_id=None; owned_apps=[]
    try:
        if d('ps','-aq') or d('network','ls','--filter','name=wildstone-routing','-q'):
            raise QualificationError('guest daemon was not fresh')
        report['runtime']={'docker_server':json.loads(d('version','--format','{{json .Server}}')),
            'compose':run(['/usr/libexec/docker/cli-plugins/docker-compose','version','--short']).stdout.strip()}
        save()
        # Provision the repository's hash-locked renderer dependency, not an
        # unreviewed system YAML parser. The public CLI uses this isolated venv.
        run(['/usr/bin/apt-get','install','-y','--no-install-recommends','git','python3-venv'],timeout=300)
        venv=root/'venv'
        run(['/usr/bin/python3','-m','venv',str(venv)],timeout=120)
        cli_python=str(venv/'bin/python')
        run([cli_python,'-m','pip','install','--disable-pip-version-check','--require-hashes',
             '--only-binary=:all:','--no-deps','-r',str(ROOT/'platform/homarr/ci-requirements.txt')],timeout=180)
        report['runtime']['pyyaml']=run([cli_python,'-c','import yaml; print(yaml.__version__)']).stdout.strip()
        save()
        repo=root/'repo'; repo.mkdir(); (repo/'projects').mkdir()
        def git(*args): return run(['/usr/bin/git','-C',str(repo),*args]).stdout.strip()
        git('init','-q','-b','main'); git('config','user.name','Qualification fixture')
        git('config','user.email','fixture@example.invalid')
        (repo/'README').write_text('isolated #391 qualification\n')
        git('add','README'); git('commit','-qm','fixture baseline')
        parent=git('rev-parse','HEAD')
        for name in ('transactions','install-state','validation'):
            (root/name).mkdir(mode=0o700)
        bindings=[]
        metadata=json.loads((ROOT/'catalog/bundled/projects/audiobookshelf/project.metadata.json').read_bytes())
        for rule in metadata['installation']['bindings']:
            parent_dir=root/('owned-'+rule['id']); parent_dir.mkdir(mode=0o750)
            leaf=parent_dir/'data'
            if rule['kind']=='external':
                leaf.mkdir(mode=0o750)
                run(['/usr/bin/mount','-t','tmpfs','-o','size=1m,uid=1000,gid=1000,mode=0750','none',str(leaf)])
                records=json.loads(run(['/usr/bin/findmnt','--json','--mountpoint',str(leaf),'-o','TARGET,SOURCE,FSTYPE,ID']).stdout)['filesystems']
                if len(records)!=1 or records[0]['target']!=str(leaf): raise QualificationError('external mount not exact')
                mounts.append(records[0])
                (leaf/'public-fixture-sentinel').write_text('no private media\n')
            bindings.append({'id':rule['id'],'path':str(leaf)})
        catalog=json.loads((ROOT/'catalog/bundled/catalog-v1.json').read_bytes())
        entry=next(e for e in catalog['projects'] if e['catalog_project_id']=='audiobookshelf')
        host='host_'+'1'*32
        hosts=root/'hosts.json'; hosts.write_bytes(canonical({'schema_version':1,'hosts':{host:['audiobookshelf']}}))
        request=dict(schema_version=1,request_id='12345678-1234-4123-8123-123456789012',
            catalog=dict(id='audiobookshelf',version=entry['catalog_project_version'],digest=entry['catalog_project_digest']),
            project_name='audiobookshelf',service_id='svc_'+'2'*32,designated_host=host,bindings=bindings,
            options=dict(application_origin='https://audiobooks.wildstone.home.arpa',timezone='America/Chicago',
                         homarr_origin='http://127.0.0.1:17575',homarr_board='qualification'))
        compose_ledger = root/'real-compose-invocations.jsonl'
        compose_wrapper = root/'record-real-compose'
        compose_wrapper.write_text('#!/usr/bin/python3\nimport json,os,sys\n' +
            'with open('+repr(str(compose_ledger))+', "a") as f: f.write(json.dumps(sys.argv[1:])+"\\n")\n' +
            'os.execv("/usr/libexec/docker/cli-plugins/docker-compose", ["/usr/libexec/docker/cli-plugins/docker-compose", *sys.argv[1:]])\n')
        compose_wrapper.chmod(0o700)
        backend=dict(repository_root=str(repo),catalog_path=str(ROOT/'catalog/bundled/catalog-v1.json'),
            catalog_source_root=str(ROOT/'catalog/bundled'),known_hosts_path=str(hosts),observing_host=host,
            transaction_root=str(root/'transactions'),scratch_root=str(root/'validation'),
            install_state_root=str(root/'install-state'),homarr_key_file=str(root/'homarr-api.key'),
            docker_endpoint='unix:///var/run/docker.sock',docker_executable='/usr/bin/docker',
            compose_executable=str(compose_wrapper),arcane_origin='https://arcane.wildstone.home.arpa')
        backend_file=root/'backend.json'; request_file=root/'request.json'
        write_private(backend_file,canonical(backend)); write_private(request_file,canonical(request))
        def cli(action,approval=None,deploy=False,expected=0):
            argv=['/usr/bin/env','TMPDIR='+str(root/'validation'),cli_python,'-B','-m','catalog',action,'--backend-config',str(backend_file),'--request',str(request_file)]
            if deploy: argv += ['--stage','deploy']
            if approval:
                approval_file=root/('approval-'+approval['stage']+'.json'); write_private(approval_file,canonical(approval))
                argv += ['--approval',str(approval_file)]
            result=run(argv,timeout=300,allowed=(0,2))
            parsed=json.loads(result.stdout)
            commands.append({'argv':argv,'exit':result.returncode,'result':parsed}); save()
            if result.returncode!=expected: raise QualificationError('public command exit differed')
            return parsed
        def approval(plan):
            return dict(schema_version=1,stage=plan['stage'],request_id=request['request_id'],
                        request_digest=plan['request_digest'],plan_digest=plan['digest'])
        stage='read-only missing-network refusal'
        refused=cli('install-plan',expected=2)
        if refused['result']!='refused' or d('ps','-aq') or d('network','ls','--filter','name=wildstone-routing','-q'):
            raise QualificationError('failed plan mutated runtime')
        if any(Path(b['path']).exists() for b in bindings[:4]) or git('rev-parse','HEAD')!=parent:
            raise QualificationError('failed plan mutated owned storage or Git')
        stage='owned external routing network'
        routing_id=d('network','create','--label','org.wildstone.qualification='+token,'wildstone-routing')
        resources.append({'kind':'network','id':routing_id,'name':'wildstone-routing','label':token}); save()
        stage='read-only publication plan'
        plan=cli('install-plan')
        if plan['result']!='planned' or d('ps','-aq') or any(Path(b['path']).exists() for b in bindings[:4]):
            raise QualificationError('publication plan had application effects')
        report['publication_plan_digest']=plan['digest']; save()
        stage='approved publication'
        published=cli('install-execute',approval(plan))
        if published['result']!='published' or published['state']!='managed' or git('rev-parse','HEAD')!=published['commit']:
            raise QualificationError('publication evidence differs')
        if git('rev-parse',published['commit']+'^')!=parent or git('status','--porcelain'):
            raise QualificationError('publication commit not exact')
        if d('ps','-aq') or any(Path(b['path']).exists() for b in bindings[:4]):
            raise QualificationError('publication deployed application')
        report['publication']=published; save()
        stage='real Homarr startup'
        # Homarr is supporting fixture infrastructure. ABS remains absent so
        # its exact image pull is exercised only by separately approved deploy.
        d('pull',HOMARR_IMAGE,timeout=420)
        report['images']={HOMARR_IMAGE:json.loads(d('image','inspect',HOMARR_IMAGE))[0]}; save()
        appdata=root/'homarr-appdata'; appdata.mkdir(mode=0o750)
        for name,length in (('auth',48),('encryption',32)):
            value=secrets.token_hex(length); sensitive.append(value); write_private(root/name,(value+'\n').encode())
        homarr_id=d('run','-d','--name',token+'-homarr','--label','org.wildstone.qualification='+token,
            '--network','wildstone-routing','--security-opt','no-new-privileges:true',
            '-p','127.0.0.1:17575:7575','-v',str(appdata)+':/appdata',
            '-v',str(root/'auth')+':/run/secrets/auth:ro','-v',str(root/'encryption')+':/run/secrets/encryption:ro',
            '-e','AUTH_PROVIDERS=credentials','-e','AUTH_TRUST_HOST=true','-e','AUTH_URL=http://127.0.0.1:17575',
            '-e','AUTH_SECRET_FILE=/run/secrets/auth','-e','SECRET_ENCRYPTION_KEY_FILE=/run/secrets/encryption',HOMARR_IMAGE,timeout=120)
        resources.append({'kind':'container','id':homarr_id,'name':token+'-homarr','label':token}); save()
        origin='http://127.0.0.1:17575'
        opener=build_opener(HTTPCookieProcessor(http.cookiejar.CookieJar()))
        def http(path,method='GET',value=None,form=False,key=None):
            data=None if value is None else (urlencode(value).encode() if form else canonical(value))
            headers={'Content-Type':'application/x-www-form-urlencoded' if form else 'application/json'}
            if form: headers['X-Auth-Return-Redirect']='1'
            if key: headers['ApiKey']=key
            try:
                with opener.open(Request(origin+path,data=data,method=method,headers=headers),timeout=30) as response:
                    report.setdefault('http',[]).append({'method':method,'path':path.split('?')[0],'status':response.status})
                    raw=response.read(1024*1024+1)
                    if len(raw)>1024*1024: raise QualificationError('HTTP response overflow')
                    return json.loads(raw) if raw else None
            except HTTPError as error:
                report.setdefault('http',[]).append({'method':method,'path':path.split('?')[0],'status':error.code})
                raise QualificationError('Homarr HTTP '+method+' '+path.split('?')[0]+' status '+str(error.code)) from None
            except Exception:
                raise QualificationError('Homarr HTTP '+method+' '+path.split('?')[0]+' failed') from None
        deadline=time.monotonic()+240
        while True:
            try:
                health=http('/api/health/live')
                if health.get('status')!='healthy': raise QualificationError('Homarr health body differs')
                report['homarr_health']=health
                break
            except QualificationError:
                if time.monotonic()>=deadline: raise
                time.sleep(2)
        def trpc(procedure,value=None):
            return http('/api/trpc/'+procedure,'POST',{'json':value}).get('result',{}).get('data',{}).get('json')
        stage='supported Homarr onboarding and API key'
        http('/api/onboarding/claim','POST')
        trpc('onboard.nextStep')
        password=secrets.token_urlsafe(32); sensitive.append(password)
        trpc('user.initUser',{'username':'fixtureowner','password':password,'confirmPassword':password})
        csrf=http('/api/auth/csrf')['csrfToken']; sensitive.append(csrf)
        http('/api/auth/callback/credentials','POST',{'csrfToken':csrf,'name':'fixtureowner',
            'password':password,'callbackUrl':origin+'/','json':'true'},form=True)
        session=http('/api/auth/session')
        if 'admin' not in session.get('user',{}).get('permissions',[]): raise QualificationError('fixture login lacks admin')
        setup=trpc('onboard.completeSetup',{'server':{'defaultLocale':'en','defaultColorScheme':'dark','themeId':'default','analyticsEnabled':False},
            'board':{'name':'qualification','layoutPreset':'balanced','leftSidebar':False,'rightSidebar':False},
            'selectedIntegrationIds':[],'selectedAppIds':[],'integrations':[],'selectedDockerSourceIds':[],
            'selectedWidgetKinds':[],'apps':[]})
        api_key=trpc('apiKeys.create',{'readOnly':False})['apiKey']; sensitive.append(api_key)
        write_private(root/'homarr-api.key',(api_key+'\n').encode())
        report['homarr_setup']={'board_id':setup['boardId'],'credential':'supported-api/private-file; not exported'}; save()
        stage='fresh deployment plan and separate approval'
        deploy_plan=cli('install-plan',deploy=True)
        if deploy_plan['result']!='planned' or deploy_plan['publication']['commit']!=published['commit']:
            raise QualificationError('fresh deployment plan differs')
        if any(Path(b['path']).exists() for b in bindings[:4]): raise QualificationError('deploy plan created application directories')
        report['deployment_plan_digest']=deploy_plan['digest']; report['arcane']=deploy_plan['arcane']; save()
        stage='approved actual deployment'
        complete=cli('install-execute',approval(deploy_plan))
        if complete['result']!='complete': raise QualificationError('deployment incomplete')
        app_ids=d('ps','-aq','--filter','label=com.docker.compose.project=audiobookshelf').splitlines()
        if len(app_ids)!=1: raise QualificationError('application container not unique')
        app=inspect(app_ids[0]); owned_apps.append(app['Id'])
        report['images'][ABS_IMAGE]=json.loads(d('image','inspect',ABS_IMAGE))[0]
        resources.append({'kind':'application-container','id':app['Id'],'project':'audiobookshelf',
                          'compose':str(repo/'projects/audiobookshelf/compose.yaml')}); save()
        if (app['Config']['Image']!=ABS_IMAGE or app['State']['Health']['Status']!='healthy' or len(app['Mounts'])!=6):
            raise QualificationError('real application health/image/binds differ')
        targets={r['id']:r['target'] for r in metadata['installation']['bindings']}
        observed={(m['Source'],m['Destination'],m['RW']) for m in app['Mounts']}
        expected={(b['path'],targets[b['id']],b['id'] not in ('audiobook-archive','podcast-archive')) for b in bindings}
        if observed!=expected: raise QualificationError('six real binds differ')
        before=(app['Id'],app['State']['StartedAt'])
        def compose_ups():
            return [a for a in (json.loads(line) for line in compose_ledger.read_text().splitlines()) if 'up' in a]
        before_ups = compose_ups()
        if len(before_ups)!=1: raise QualificationError('actual Compose up count differed')
        receipt_path=Path(bindings[0]['path'])/'.wildstone-audiobookshelf-homarr.json'
        receipt=json.loads(receipt_path.read_bytes())
        apps=http('/api/apps',key=api_key)
        items=http('/api/trpc/board.getItems?input='+quote(json.dumps({'json':{'boardId':setup['boardId']}},separators=(',',':')),safe=''),key=api_key)
        report['homarr_readback']={'apps':apps,'board_items':items,'receipt':receipt,
            'item_query':'GET /api/trpc/board.getItems?input=<boardId-superjson>'}; save()
        stage='fresh complete status and duplicate execution'
        fresh=cli('install-status'); duplicate=cli('install-execute',approval(deploy_plan))
        after=inspect(app['Id'])
        if (fresh!=complete or duplicate!=complete or compose_ups()!=before_ups or before!=(after['Id'],after['State']['StartedAt']) or
            apps!=http('/api/apps',key=api_key) or items!=http('/api/trpc/board.getItems?input='+quote(json.dumps({'json':{'boardId':setup['boardId']}},separators=(',',':')),safe=''),key=api_key)):
            raise QualificationError('duplicate execution changed application or Homarr')
        for identifier in (app['Id'],homarr_id):
            # Existing bounded transport scans BOTH container log streams.
            run(docker+['logs','--tail','10000',identifier],timeout=30)
        report.update(compose_up_invocations=before_ups,credential_log_scan='both stdout/stderr clean',
            result='passed',complete=complete,application={'id':app['Id'],'started_at':app['State']['StartedAt'],
            'health':app['State']['Health']['Status'],'mounts':app['Mounts'],'image_id':app['Image']},
            receipts={'homarr_sha256':hashlib.sha256(receipt_path.read_bytes()).hexdigest(),
                      'install':[json.loads(p.read_bytes()) for p in (root/'install-state').iterdir()]})
        save()
    except BaseException as error:
        report.update(result='failed',stage=stage,error_type=type(error).__name__,
                      error=str(error) if isinstance(error,QualificationError) else 'bounded operation failed; private evidence preserved')
        save()
    finally:
        # No selector/prune/down cleanup. Each deletion requires exact immutable
        # ID and matching run label or canonical Compose-file ownership.
        try:
            # Include app IDs after an uncertain deployment response only when
            # canonical published Compose-file labels prove this run's project.
            for identifier in d('ps','-aq','--filter','label=com.docker.compose.project=audiobookshelf').splitlines():
                item=inspect(identifier); labels=item['Config']['Labels']
                if labels.get('com.docker.compose.project.config_files')==str(root/'repo/projects/audiobookshelf/compose.yaml'):
                    if item['Id'] not in owned_apps: owned_apps.append(item['Id'])
                else: raise QualificationError('application cleanup ownership ambiguous')
            for identifier in owned_apps:
                item=inspect(identifier)
                if item['Config']['Labels'].get('com.docker.compose.project.config_files')!=str(root/'repo/projects/audiobookshelf/compose.yaml'):
                    raise QualificationError('application ownership changed')
                d('rm','-f',item['Id'])
            if homarr_id:
                item=inspect(homarr_id)
                if item['Config']['Labels'].get('org.wildstone.qualification')!=token: raise QualificationError('Homarr ownership changed')
                d('rm','-f',item['Id'])
            if routing_id:
                item=json.loads(d('network','inspect',routing_id))[0]
                if item['Id']!=routing_id or item['Labels'].get('org.wildstone.qualification')!=token: raise QualificationError('network ownership changed')
                d('network','rm',routing_id)
                absent=run(docker+['network','inspect',routing_id],allowed=(0,1))
                if absent.returncode!=1: raise QualificationError('network cleanup read-back differs')
            for mount in reversed(mounts):
                now=json.loads(run(['/usr/bin/findmnt','--json','--mountpoint',mount['target'],'-o','TARGET,SOURCE,FSTYPE,ID']).stdout)['filesystems']
                if now!=[mount]: raise QualificationError('mount ownership changed')
                run(['/usr/bin/umount',mount['target']])
                absent=run(['/usr/bin/findmnt','--mountpoint',mount['target']],allowed=(0,1))
                if absent.returncode!=1: raise QualificationError('mount cleanup read-back differs')
            remaining=d('ps','-aq')
            if remaining: raise QualificationError('guest container cleanup incomplete')
            report['cleanup_readback']={'containers':[], 'network_absent_id':routing_id,
                'mount_ids_absent':[m['id'] for m in mounts]}
            report['cleanup']='exact IDs and mount IDs removed; guest has zero containers; private evidence retained'
        except BaseException:
            report['cleanup']='ambiguous or failed; preserve private disk and ownership manifest for review'
            report['result']='failed'
        save()
    print(json.dumps(report,sort_keys=True))
    return 0 if report['result']=='passed' else 1


if __name__=='__main__':
    if len(sys.argv)!=2: raise SystemExit(2)
    # A delivered diagnostic JSON document is transport success. The host
    # checks result == passed and exits nonzero for every failed qualification.
    # Keep failed reports retrievable over the same bounded SSH invocation.
    execute(sys.argv[1])
