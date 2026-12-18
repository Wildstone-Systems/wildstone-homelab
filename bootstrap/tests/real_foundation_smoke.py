"""Opt-in, owned disposable Ubuntu foundation qualification. Never host Docker.

Uses the existing image/QEMU/SSH/cleanup machinery; no new VM manager. Tool pins
are the already reviewed architecture CI inputs, not a new acquisition policy.
"""
import hashlib
import io
import json
import os
from pathlib import Path
import secrets
import subprocess
import tarfile
import time
from bootstrap.tests import real_host_packages_smoke as prerequisite

vm = prerequisite.vm
TOOL_HASHES = {
    'sops': 'e5bec3346a873ae91d871550f3e698c1aad962aff462a080e40f25fde17fef6b',
    'age.tar.gz': '63d2f666efd5456eff86c956449ecb322f2b6eb6c5a5af4714ebb318650867cd',
}


def validate_tools(path):
    try:
        for name, digest in TOOL_HASHES.items():
            source = path / name
            if source.is_symlink() or hashlib.sha256(source.read_bytes()).hexdigest() != digest:
                raise ValueError
    except (OSError, ValueError):
        raise ValueError('reviewed tool hashes required (architecture CI pins)') from None


def execute(output, tools):
    scratch = Path(os.environ['TMPDIR']).resolve()
    if (output != output.resolve() or not output.is_relative_to(scratch)
            or output.parent != scratch or output.exists()):
        raise ValueError('new private scratch output required')
    validate_tools(tools)
    output.mkdir(mode=0o700)
    budget = vm.OperationBudget(total_seconds=3600)
    started = time.monotonic()
    report = {'status': 'blocked', 'accelerator': 'tcg', 'budget_seconds': 3600,
              'kvm_available': os.access('/dev/kvm', os.R_OK | os.W_OK),
              'reboot_qualified': False, 'cleanup_verified': False}
    image = lease = seed_lease = disk_fd = process = log = None
    stage = 'image'
    try:
        image = vm.acquire_image(scratch / 'host-packages-image-cache', url=prerequisite.IMAGE_URL,
                                 digest=prerequisite.IMAGE_SHA256, budget=budget)
        root = output / 'runtime'
        root.mkdir(mode=0o700)
        lease = vm.RootLease.open(root)
        key = root / 'id_ed25519'
        with lease.track_creations('id_ed25519', 'id_ed25519.pub'):
            vm.run(('ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', str(key)), timeout=30, budget=budget)
        public = ' '.join(key.with_suffix('.pub').read_text().split()[:2])
        os.mkdir('seed', 0o700, dir_fd=lease.root_fd)
        lease.remember_dir('seed')
        seed_lease = vm.RootLease.open(root / 'seed')
        with seed_lease.track_creations('user-data', 'meta-data'):
            (root / 'seed/user-data').write_text(prerequisite.cloud_config(public))
            (root / 'seed/meta-data').write_text('instance-id: foundation-' + secrets.token_hex(12) +
                                                '\nlocal-hostname: foundation-qualification\n')
        disk_fd = vm.prepare_vm_disk(lease, image, budget)
        port = vm.reserve_port()
        with lease.track_creations('known_hosts'):
            (root / 'known_hosts').write_text('')
            (root / 'known_hosts').chmod(0o600)
        argv = list(vm.qemu_command(disk_fd, seed_lease.root_fd, port))
        argv[argv.index('-name') + 1] = 'wildstone-foundation-qualification'
        argv[argv.index('-serial') + 1] = 'stdio'
        log = (output / 'qemu-console.log').open('xb')
        process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
            env=vm.SAFE_ENV, close_fds=True, start_new_session=True,
            pass_fds=(disk_fd, seed_lease.root_fd), preexec_fn=vm.apply_qemu_resource_limits)
        report.update(qemu_pid=process.pid, ssh_port=port,
                      qemu_starttime=Path(f'/proc/{process.pid}/stat').read_text().split()[21])
        (output / 'progress.json').write_text(json.dumps(report))
        stage = 'boot'
        print(stage, flush=True)
        vm.pin_guest_host_key(root, process, port, timeout=900, budget=budget)
        vm.wait_ssh(key, port, timeout=900, process=process, budget=budget)
        report['ssh_ready_seconds'] = round(time.monotonic() - started, 2)
        vm.run((*vm.ssh_base(key, port), 'cloud-init status --wait'), timeout=300, budget=budget, allowed=(0, 2))
        source = Path(__file__).resolve().parents[2]
        archive = output / 'guest-inputs.tar'
        relative_paths = (
            'bootstrap/__init__.py', 'bootstrap/preflight.py', 'bootstrap/host_packages.py',
            'bootstrap/secret_custody.py', 'bootstrap/foundation.py', 'bootstrap/tests/__init__.py',
            'bootstrap/tests/host_packages_guest.py', 'bootstrap/tests/foundation_guest.py',
            'bootstrap/docker-signing-key.asc', 'bootstrap/docker-noble-amd64-qualification.json',
            'bootstrap/git-noble-amd64-snapshot-qualification.json',
            'platform/caddy/routes.py', 'platform/identity/first_owner.py',
            'platform/identity/config/configuration.yml',
            *(f'platform/{project}/compose.yaml' for project in ('identity', 'caddy', 'arcane', 'homarr')),
        )
        with tarfile.open(archive, 'w') as bundle:
            for relative in relative_paths:
                bundle.add(source / relative, arcname=relative)
            bundle.add(tools / 'sops', arcname='tools/sops')
            with tarfile.open(tools / 'age.tar.gz') as age:
                for name in ('age', 'age-keygen'):
                    value = age.extractfile('age/' + name).read()
                    info = tarfile.TarInfo('tools/' + name)
                    info.size = len(value)
                    info.mode = 0o755
                    bundle.addfile(info, io.BytesIO(value))
        (output / 'source-hashes.json').write_text(json.dumps({relative:
            hashlib.sha256((source / relative).read_bytes()).hexdigest() for relative in relative_paths}, indent=2))
        vm.scp(archive, '/home/wildstone/guest-inputs.tar', key, port, budget)
        vm.run((*vm.ssh_base(key, port), 'tar -xf /home/wildstone/guest-inputs.tar -C /home/wildstone'), timeout=60, budget=budget)
        stage = 'approved guest prerequisites/foundation'
        print(stage, report['ssh_ready_seconds'], flush=True)
        raw = vm.run((*vm.ssh_base(key, port),
            'cd /home/wildstone && sudo python3 -B -m bootstrap.tests.foundation_guest --approved-isolated-guest 2>/home/wildstone/foundation.stderr'),
            timeout=2400, budget=budget, allowed=(0, 1, 2))
        (output / 'guest-report.json').write_bytes(raw)
        (output / 'guest.stderr').write_bytes(vm.run((*vm.ssh_base(key, port),
            'cat /home/wildstone/foundation.stderr'), timeout=30, budget=budget))
        guest = json.loads(raw)
        report['guest'] = guest
        report['status'] = guest['status']
    except Exception as error:
        report.update(status='blocked', stage=stage, error=str(error))
    finally:
        if process is not None:
            vm.stop_qemu(process, budget)
            report['qemu_returncode'] = process.returncode
            report['port_released'] = not vm.qemu_owns_port(process, report['ssh_port'])
        if log is not None:
            log.close()
        if disk_fd is not None:
            os.close(disk_fd)
        if seed_lease is not None:
            seed_lease.remove({'user-data', 'meta-data'}, keep_root=True)
        if lease is not None:
            lease.remove({'id_ed25519', 'id_ed25519.pub', 'known_hosts', 'seed', 'vm.qcow2'})
        if image is not None:
            image.close()
        report['cleanup_verified'] = ((process is None or process.poll() is not None)
                                       and not (output / 'runtime').exists())
        report['elapsed_seconds'] = round(time.monotonic() - started, 2)
        (output / 'report.json').write_text(json.dumps(report, indent=2) + '\n')
    return report
