#!/usr/bin/env python3
"""Real public install qualification inside owned software-QEMU, never host Docker.

No reboot acceptance is added. Reuses the existing disposable VM transport and
reviewed cloud/runtime pins. Evidence and the exact owned private disk are kept
on failure for diagnosis; no household endpoint, mount or secret is forwarded.
"""
from __future__ import annotations
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tarfile
import tempfile

from catalog.tests import real_audiobookshelf_reboot_smoke as vm

ROOT = Path(__file__).resolve().parents[2]
HOMARR_IMAGE = 'ghcr.io/homarr-labs/homarr:v2.15.0@sha256:0ea7b4fcefdb21c4fbaffcb8195f5644fbcd32123cc1558d4dd2ed11f9081883'
ABS_IMAGE = vm.APPLICATION_IMAGE


class QualificationError(RuntimeError):
    pass


def vm_command(disk_fd, seed_fd, port):
    command = list(vm.qemu_command(disk_fd, seed_fd, port))
    command[command.index('-name') + 1] = 'issue391-isolated-install'
    command[command.index('-smp') + 1] = '2'
    command[command.index('-m') + 1] = '3072'
    return tuple(command)


def validate_guest_marker(path, token):
    if not token.startswith('issue391-') or len(token) != len('issue391-') + 32:
        raise QualificationError('guest ownership refused')
    try:
        if Path(path).read_text().strip() == token:
            return
    except OSError:
        pass
    raise QualificationError('guest ownership refused')


def execute():
    base = Path(os.environ['TMPDIR']).resolve(strict=True)
    root = Path(tempfile.mkdtemp(prefix='issue391-real-install-', dir=base)); root.chmod(0o700)
    token = 'issue391-' + secrets.token_hex(16)
    manifest = {'schema_version': 1, 'token': token, 'root': str(root), 'result': 'pending',
                'host_docker_mutations': False, 'resources': [], 'commands': []}
    def save():
        (root / 'ownership.json').write_text(json.dumps(manifest, indent=2) + '\n')
    save()
    budget = vm.OperationBudget(total_seconds=1800, cleanup_seconds=30)
    image = None; lease = None; seed = None; disk = None; process = None
    try:
        vm.require_prerequisites()
        image = vm.acquire_image(vm.cache_base(), budget=budget)
        lease = vm.RootLease.open(root)
        key = root / 'id_ed25519'
        with lease.track_creations('id_ed25519', 'id_ed25519.pub'):
            vm.run(('ssh-keygen','-q','-t','ed25519','-N','','-f',str(key)), timeout=30,budget=budget)
        public = ' '.join(key.with_suffix('.pub').read_text().split()[:2])
        (root / 'seed').mkdir(mode=0o700); lease.remember_dir('seed'); seed = vm.RootLease.open(root / 'seed')
        config = vm.cloud_config(public)
        config += '\nwrite_files:\n  - path: /run/issue391-owner\n    permissions: "0600"\n    content: ' + token + '\n'
        with seed.track_creations('user-data','meta-data'):
            (root / 'seed/user-data').write_text(config)
            (root / 'seed/meta-data').write_text('instance-id: '+token+'\nlocal-hostname: issue391-isolated\n')
        disk = vm.prepare_vm_disk(lease,image,budget); port = vm.reserve_port()
        with lease.track_creations('known_hosts'):
            (root / 'known_hosts').write_text(''); (root / 'known_hosts').chmod(0o600)
        process = subprocess.Popen(vm_command(disk,seed.root_fd,port),stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,env=vm.SAFE_ENV,close_fds=True,
            start_new_session=True,pass_fds=(disk,seed.root_fd),preexec_fn=vm.apply_qemu_resource_limits)
        manifest.update(qemu_pid=process.pid,ssh_port=port,cloud_image_sha256=vm.IMAGE_SHA256,
            resources=[{'kind':'qemu','pid':process.pid}, {'kind':'private-disk','path':str(root/'vm.qcow2'),
                         'dev':(root/'vm.qcow2').stat().st_dev,'inode':(root/'vm.qcow2').stat().st_ino}]); save()
        vm.pin_guest_host_key(root,process,port,timeout=600,budget=budget)
        vm.wait_ssh(key,port,timeout=600,process=process,budget=budget)
        vm.run((*vm.ssh_base(key,port), 'cloud-init status --wait >/dev/null && test -f /var/lib/wildstone-ready && sudo docker info >/dev/null'), timeout=900,budget=budget)
        archive = root / 'source.tar'
        tracked = subprocess.check_output(['git','ls-files','catalog','platform/arcane','platform/homarr'],cwd=ROOT,text=True).splitlines()
        new = ['catalog/tests/real_install_qualification.py','catalog/tests/install_qualification_guest.py']
        with tarfile.open(archive,'w') as output:
            for relative in sorted(set(tracked + new)):
                path = ROOT / relative
                if path.is_file(): output.add(path,arcname=relative,recursive=False)
        vm.scp(archive,'/home/wildstone/source.tar',key,port,budget)
        command = 'mkdir -p /home/wildstone/scratch/source && tar -xf /home/wildstone/source.tar -C /home/wildstone/scratch/source && cd /home/wildstone/scratch/source && sudo PYTHONDONTWRITEBYTECODE=1 python3 -B -m catalog.tests.install_qualification_guest ' + token
        manifest['commands'].append({'action':'guest-public-qualification','command':command}); save()
        result = vm.run((*vm.ssh_base(key,port),command),timeout=900,budget=budget)
        report = json.loads(result)
        (root / 'report.json').write_text(json.dumps(report,indent=2)+'\n')
        if report.get('result') != 'passed': raise QualificationError('guest qualification failed')
        manifest['result'] = 'passed'
    except BaseException as error:
        manifest.update(result='blocked-or-failed',error_type=type(error).__name__,error=str(error)); save()
    finally:
        if process is not None:
            vm.stop_qemu(process,budget); manifest['qemu_exit'] = process.poll()
        if disk is not None: os.close(disk)
        if seed is not None: seed.close_preserve()
        if lease is not None: lease.close_preserve()
        if image is not None: image.close()
        manifest['cleanup'] = 'owned QEMU process group retired; private disk/source/seed retained under ownership manifest for evidence; no host Docker resource created'
        save()
    print(json.dumps(manifest,sort_keys=True))
    return 0 if manifest['result'] == 'passed' else 1


if __name__ == '__main__':
    if sys.argv[1:]: raise SystemExit(2)
    raise SystemExit(execute())
