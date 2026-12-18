"""Opt-in actual release-archive acceptance in ONE owned disposable Ubuntu guest."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import resource
import secrets
import socket
import stat
import subprocess
import time

from catalog.tests import real_audiobookshelf_reboot_smoke as vm
from bootstrap.tests.installer_guest import MAX_ARCHIVE

IMAGE_URL = 'https://cloud-images.ubuntu.com/releases/noble/release-20261213/ubuntu-24.04-server-cloudimg-amd64.img'
IMAGE_SHA256 = 'ce8aacfc51dca2628edf87901336f21d0443bb9961d8523e727f33d76c2c77e2'
DISK_BYTES = 24 * 1024**3
TOTAL_SECONDS = 7200


def resource_limits():
    limits = vm.qemu_resource_limits()
    limits[resource.RLIMIT_CPU] = (6800, 6800)
    # The catalog's 6 GiB VA bound covers its 2 GiB guest, not this 3 GiB
    # guest plus TCG/virtio I/O allocation under real image extraction.
    limits[resource.RLIMIT_AS] = (8 * 1024**3, 8 * 1024**3)
    limits[resource.RLIMIT_FSIZE] = (DISK_BYTES, DISK_BYTES)
    return limits


def apply_limits():
    for which, value in resource_limits().items():
        resource.setrlimit(which, value)


def check_kvm():
    """Prove kernel API and empty-VM permission without launching QEMU/guest code."""
    import fcntl
    try:
        fd = os.open('/dev/kvm', os.O_RDWR | os.O_CLOEXEC)
        try:
            if fcntl.ioctl(fd, 0xAE00, 0) != 12:  # KVM_GET_API_VERSION
                raise ValueError('required KVM unavailable or unusable')
            guest_fd = fcntl.ioctl(fd, 0xAE01, 0)  # KVM_CREATE_VM (no memory/vCPUs)
            os.close(guest_fd)
        finally:
            os.close(fd)
    except OSError:
        raise ValueError('required KVM unavailable or unusable') from None


def qemu_command(disk_fd, seed_fd, port, *, accelerator='tcg'):
    if accelerator not in ('tcg', 'kvm'):
        raise ValueError('unsupported accelerator')
    command = list(vm.qemu_command(disk_fd, seed_fd, port))
    if accelerator == 'kvm':
        command[command.index('-machine') + 1] = 'accel=kvm,usb=off'
        command[command.index('-cpu') + 1] = 'host'
    command[command.index('-name') + 1] = 'wildstone-installer-acceptance'
    command[command.index('-m') + 1] = '3072'
    # No serial transcript: an installer or tty failure must not export inputs.
    return tuple(command)


def cloud_config(public_key):
    return vm.cloud_config(public_key).split('package_update:')[0] + (
        'package_update: false\npackage_upgrade: false\n')


def public_bytes(path, maximum):
    path = path.absolute()
    if path != path.resolve() or any(p.is_symlink() for p in (path, *path.parents)):
        raise ValueError('linked input refused')
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > maximum:
            raise ValueError('input shape refused')
        raw = stream.read(maximum + 1)
        if len(raw) > maximum:
            raise ValueError('input bound exceeded')
        return raw


def read_archive(archive, checksum):
    raw = public_bytes(archive, MAX_ARCHIVE)
    expected = public_bytes(checksum, 4096).decode('ascii')
    digest = hashlib.sha256(raw).hexdigest()
    if expected != digest + '  ' + archive.name + '\n':
        raise ValueError('exact archive checksum/filename mismatch')
    return raw, digest


def read_release_archive(archive, checksum, *, tag, expected_commit):
    """Read local alpha bytes against the boot consumer's manifest contract.

    Only the trusted harness contract is imported; no extracted code is loaded.
    Private, temporary extraction lets the boot verifier check the same bytes
    that its real guest consumer will read, without inventing another schema.
    """
    import tempfile
    from bootstrap import boot_install
    from bootstrap.tests.installer_guest import extract_release

    if (not isinstance(tag, str) or len(tag) > 76
            or not re.fullmatch(r'foundation-v[0-9]+\.[0-9]+\.[0-9]+-alpha\.[0-9]+', tag)
            or not isinstance(expected_commit, str)
            or not re.fullmatch(r'[0-9a-f]{40}', expected_commit)):
        raise ValueError('explicit foundation alpha tag and full lowercase commit required')
    stem = 'wildstone-foundation-' + tag.removeprefix('foundation-v')
    if archive.name != stem + '.tar.gz' or checksum.name != archive.name + '.sha256':
        raise ValueError('exact foundation alpha asset filenames required')
    raw, digest = read_archive(archive, checksum)
    with tempfile.TemporaryDirectory(prefix='foundation-identity-') as temporary:
        source = extract_release(raw, digest, Path(temporary) / 'extracted')
        if source.name != stem:
            raise ValueError('foundation alpha archive root mismatch')
        actual = {str(p.relative_to(source)) for p in source.rglob('*') if p.is_file()}
        if actual != boot_install.PAYLOAD | {'MANIFEST.json', 'SHA256SUMS'}:
            raise ValueError('foundation alpha exact member inventory required')
        _, manifest_digest, content = boot_install._bundle(source)
        manifest = json.loads(content['MANIFEST.json'])
        identity = {key: manifest.get(key) for key in (
            'schema_version', 'product', 'version', 'tag', 'source_commit', 'scope')}
        if (identity['schema_version'] != 2 or identity['tag'] != tag
                or identity['source_commit'] != expected_commit):
            raise ValueError('foundation alpha release identity mismatch')
        identity['manifest_sha256'] = manifest_digest
    return raw, digest, identity


def prepare_disk(lease, image, budget):
    """Same retained-FD conversion seam; installer-only 24 GiB thin disk bound."""
    image.validate_visible()
    source = vm._qemu_image_info(image.fd, budget)
    if (source.get('format') != 'qcow2' or type(source.get('virtual-size')) is not int
            or not 0 < source['virtual-size'] <= DISK_BYTES):
        raise ValueError('root image format/size refused')
    fd = lease.create_file('vm.qcow2')
    try:
        lease.validate_file('vm.qcow2', fd)
        vm.run(('qemu-img', 'create', '-q', '-f', 'qcow2', f'/proc/self/fd/{fd}', str(DISK_BYTES)),
               timeout=30, budget=budget, pass_fds=(fd,), preexec_fn=apply_limits)
        image.validate_visible()
        vm.run(('qemu-img', 'convert', '-n', '-f', 'qcow2', '-O', 'qcow2',
                f'/proc/self/fd/{image.fd}', f'/proc/self/fd/{fd}'), timeout=300,
               budget=budget, pass_fds=(image.fd, fd), preexec_fn=apply_limits)
        image.validate_visible()
        lease.validate_file('vm.qcow2', fd)
        observed = vm._qemu_image_info(fd, budget)
        if (observed.get('format') != 'qcow2' or observed.get('virtual-size') != DISK_BYTES
                or not 0 < os.fstat(fd).st_size <= vm.MAX_IMAGE_BYTES):
            raise ValueError('prepared disk bounds refused')
        return fd
    except BaseException:
        os.close(fd)
        raise


def execute(output, *, archive=None, checksum=None, baseline_only=False, failure_hook=None, require_kvm=False,
            tag=None, expected_commit=None, expected_archive_sha256=None):
    """No target argument exists: only a new loopback-only QEMU can be touched."""
    if os.environ.get('WILDSTONE_INSTALLER_VM') != '1':
        raise ValueError('set WILDSTONE_INSTALLER_VM=1 for the isolated guest operation')
    if baseline_only != (archive is None and checksum is None):
        raise ValueError('supply exact archive+checksum, or baseline-only')
    identity = None
    release_mode = tag is not None or expected_commit is not None or expected_archive_sha256 is not None
    if expected_archive_sha256 is not None and (
            not isinstance(expected_archive_sha256, str)
            or not re.fullmatch(r'[a-f0-9]{64}', expected_archive_sha256)):
        raise ValueError('full lowercase candidate archive SHA-256 required')
    if release_mode:
        if baseline_only or archive is None or checksum is None:
            raise ValueError('foundation alpha requires local archive and checksum')
        raw, digest, identity = read_release_archive(archive, checksum, tag=tag, expected_commit=expected_commit)
        if expected_archive_sha256 is not None and digest != expected_archive_sha256:
            raise ValueError('candidate archive SHA-256 mismatch')
        if not require_kvm:
            raise ValueError('alpha acceptance requires --require-kvm')
    budget = vm.OperationBudget(total_seconds=TOTAL_SECONDS, cleanup_seconds=45)
    started = time.monotonic()
    if require_kvm:
        check_kvm()
    accelerator = 'kvm' if require_kvm else 'tcg'
    if not release_mode:
        raw, digest = (None, None) if baseline_only else read_archive(archive, checksum)
    # Snapshot the driver too: a concurrent worker cannot change an active attempt.
    driver = public_bytes(Path(__file__).with_name('installer_guest.py'), MAX_ARCHIVE)
    scratch = Path(os.environ['TMPDIR']).resolve()
    output = output.absolute()
    if output != output.resolve() or not output.is_relative_to(scratch) or output == scratch:
        raise ValueError('new private output beneath scratch required')
    if os.statvfs(scratch).f_bavail * os.statvfs(scratch).f_frsize < 28 * 1024**3:
        raise ValueError('28 GiB host scratch headroom required')
    output.mkdir(mode=0o700)
    report = {'status': 'FAIL', 'stage': 'image', 'image_url': IMAGE_URL,
              'image_sha256': IMAGE_SHA256, 'archive_sha256': digest,
              'driver_sha256': hashlib.sha256(driver).hexdigest(),
              'accelerator': accelerator, 'memory_mib': 3072, 'vcpus': 1,
              'virtual_address_bytes': resource_limits()[resource.RLIMIT_AS][0],
              'disk_bytes': DISK_BYTES, 'budget_seconds': TOTAL_SECONDS,
              'cleanup_verified': False, 'reboot_verified': False, 'workarounds': []}
    if identity is not None:
        report['release_identity'] = identity
        report['expected_archive_sha256'] = expected_archive_sha256
    image = lease = seed = disk = process = log = None
    port = None
    try:
        image = vm.acquire_image(scratch / 'installer-image-cache', url=IMAGE_URL,
                                 digest=IMAGE_SHA256, budget=budget)
        root = output / 'runtime'
        root.mkdir(mode=0o700)
        lease = vm.RootLease.open(root)
        key = root / 'id_ed25519'
        with lease.track_creations('id_ed25519', 'id_ed25519.pub'):
            vm.run(('ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', str(key)), timeout=30, budget=budget)
        public = ' '.join(key.with_suffix('.pub').read_text().split()[:2])
        os.mkdir('seed', 0o700, dir_fd=lease.root_fd)
        lease.remember_dir('seed')
        seed = vm.RootLease.open(root / 'seed')
        with seed.track_creations('user-data', 'meta-data'):
            (root / 'seed/user-data').write_text(cloud_config(public))
            (root / 'seed/meta-data').write_text('instance-id: installer-' + secrets.token_hex(12) +
                                                '\nlocal-hostname: installer-acceptance\n')
        disk = prepare_disk(lease, image, budget)
        port = vm.reserve_port()
        with lease.track_creations('known_hosts'):
            (root / 'known_hosts').write_text('')
            (root / 'known_hosts').chmod(0o600)
        log = (output / 'qemu-process.log').open('xb')
        process = subprocess.Popen(qemu_command(disk, seed.root_fd, port, accelerator=accelerator), stdin=subprocess.DEVNULL,
            stdout=log, stderr=log, env=vm.SAFE_ENV, close_fds=True, start_new_session=True,
            pass_fds=(disk, seed.root_fd), preexec_fn=apply_limits)
        report.update(stage='boot', qemu_pid=process.pid, ssh_port=port,
            qemu_starttime=Path(f'/proc/{process.pid}/stat').read_text().split()[21])
        (output / 'progress.json').write_text(json.dumps(report))
        vm.pin_guest_host_key(root, process, port, timeout=900, budget=budget)
        vm.wait_ssh(key, port, timeout=900, process=process, budget=budget)
        vm.run((*vm.ssh_base(key, port), 'cloud-init status --wait'), timeout=300, budget=budget)
        driver_copy = output / 'installer_guest.py'
        driver_copy.write_bytes(driver)
        vm.scp(driver_copy, '/home/wildstone/installer_guest.py', key, port, budget)
        if raw is not None:
            artifact = output / 'release.tar.gz'
            artifact.write_bytes(raw)
            vm.scp(artifact, '/home/wildstone/release.tar.gz', key, port, budget)
        def guest(mode, timeout=300):
            command = ('sudo python3 -I -B /home/wildstone/installer_guest.py --mode ' + mode +
                       ('' if digest is None else ' --sha256 ' + digest))
            observed = json.loads(vm.run((*vm.ssh_base(key, port), command), timeout=timeout, budget=budget))
            (output / ('guest-' + mode + '.json')).write_text(json.dumps(observed, indent=2) + '\n')
            return observed
        report['stage'] = 'baseline'
        (output / 'progress.json').write_text(json.dumps(report))
        report['baseline'] = guest('baseline')
        if baseline_only:
            report['status'] = 'BASELINE-ONLY-NOT-ACCEPTANCE'
        else:
            if report['baseline']['status'] != 'clean':
                raise ValueError('guest baseline not clean')
            report['stage'] = 'extracted-cli'
            (output / 'progress.json').write_text(json.dumps(report))
            setup = guest('setup', timeout=4800)
            report['setup'] = setup
            if setup['status'] != 'ready-for-readback':
                # Diagnose while the exact failed guest still exists. A task-owned
                # bounded hook may inspect/prove a candidate fix before finally cleanup.
                try:
                    report['foundation_diagnostic'] = guest('diagnose-foundation', timeout=300)
                except Exception:
                    report['foundation_diagnostic'] = {'status': 'diagnostic-failed-private-details-withheld'}
                report['stage'] = 'failed-cli-diagnostic-held'
                (output / 'progress.json').write_text(json.dumps(report))
                if failure_hook is not None:
                    failure_hook(key=key, port=port, process=process, budget=budget, guest=guest)
                raise ValueError('CLI failed; no manual installer bypass permitted')
            report['stage'] = 'application-readback'
            (output / 'progress.json').write_text(json.dumps(report))
            before = guest('readback', timeout=360)
            report['before'] = before
            if before['status'] != 'verified':
                raise ValueError('actual application readback failed')
            report['stage'] = 'one-reboot'
            (output / 'progress.json').write_text(json.dumps(report))
            vm.run((*vm.ssh_base(key, port), 'sudo systemctl reboot'), timeout=30,
                   allowed=(0, 255), budget=budget)
            budget.sleep(15)
            vm.wait_ssh(key, port, timeout=900, process=process, budget=budget)
            # Settle only OS/service state. Never repeat app authentication/write flows.
            vm.run((*vm.ssh_base(key, port), 'sudo python3 -I -B /home/wildstone/installer_guest.py --mode settle'),
                   timeout=240, budget=budget)
            after = guest('readback', timeout=360)
            report['after'] = after
            vm.validate_boot_transition(before['boot_id'], after['boot_id'])
            report['reboot_verified'] = (after['status'] == 'verified' and
                before['machine_id'] == after['machine_id'] and
                before['generation'] != after['generation'] and
                before['durable_digest'] == after['durable_digest'] and after['boot_gate_active'] and
                after['boot_order_verified'] and before['image_ids'] == after['image_ids'] and
                before['account_setup_pending'] and after['account_setup_pending'])
            if not report['reboot_verified']:
                raise ValueError('reboot proof failed')
            report['status'] = 'PASS'
    except Exception:
        # Transport exceptions may contain output. Never publish arbitrary text.
        report['failure'] = 'bounded operation failed at recorded stage; no workaround applied'
        if (failure_hook is not None and report['stage'] in ('application-readback', 'one-reboot')
                and process is not None and process.poll() is None):
            (output / 'progress.json').write_text(json.dumps(report))
            try:
                report['foundation_diagnostic'] = guest('diagnose-foundation', timeout=300)
            except Exception:
                report['foundation_diagnostic'] = {'status': 'diagnostic-failed-private-details-withheld'}
            failure_hook(key=key, port=port, process=process, budget=budget, guest=guest)
    finally:
        cleanup_errors = []
        def cleanup(name, callback):
            try:
                callback()
            except Exception:
                cleanup_errors.append(name)
        if process is not None:
            cleanup('stop-owned-qemu', lambda: vm.stop_qemu(process, budget))
            report['qemu_returncode'] = process.poll()
        if log is not None:
            log.close()
        # Do not delete an active guest's open disks or key material.
        retired = process is None or process.poll() is not None
        if retired:
            if disk is not None:
                cleanup('disk-fd', lambda: os.close(disk))
            if seed is not None:
                cleanup('seed', lambda: seed.remove({'user-data', 'meta-data'}, keep_root=True))
            if lease is not None:
                cleanup('runtime', lambda: lease.remove({'id_ed25519', 'id_ed25519.pub', 'known_hosts', 'seed', 'vm.qcow2'}))
        if image is not None:
            cleanup('image-fd', image.close)
        released = port is None
        if retired and port is not None:
            with socket.socket() as probe:
                try:
                    probe.bind(('127.0.0.1', port))
                    released = True
                except OSError:
                    released = False
        report['cleanup_errors'] = cleanup_errors
        report['cleanup_verified'] = retired and released and not (output / 'runtime').exists() and not cleanup_errors
        if not report['cleanup_verified']:
            report['status'] = 'FAIL'
        report['elapsed_seconds'] = round(time.monotonic() - started, 2)
        (output / 'report.json').write_text(json.dumps(report, indent=2) + '\n')
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--archive', type=Path)
    parser.add_argument('--checksum', type=Path)
    parser.add_argument('--tag', help='explicit foundation alpha tag; requires --expected-commit')
    parser.add_argument('--expected-commit', help='expected full lowercase source commit SHA')
    parser.add_argument('--expected-archive-sha256', help='accepted candidate digest for local published-asset comparison')
    parser.add_argument('--baseline-only', action='store_true')
    parser.add_argument('--require-kvm', action='store_true',
                        help='require usable /dev/kvm and KVM host CPU; never fall back to TCG')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    result = execute(args.output, archive=args.archive, checksum=args.checksum,
                     baseline_only=args.baseline_only, require_kvm=args.require_kvm,
                     tag=args.tag, expected_commit=args.expected_commit,
                     expected_archive_sha256=args.expected_archive_sha256)
    print(json.dumps(result, indent=2))
    return 0 if result['status'] in {'PASS', 'BASELINE-ONLY-NOT-ACCEPTANCE'} else 1


if __name__ == '__main__':
    raise SystemExit(main())
