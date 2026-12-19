"""Opt-in clean Ubuntu prerequisite qualification; never targets host Docker."""
import json
import os
from pathlib import Path
import secrets
import subprocess
import tarfile
import time

from catalog.tests import real_audiobookshelf_reboot_smoke as vm

# Release-owned prerequisite inputs: do not follow unrelated catalog updates.
IMAGE_URL = "https://cloud-images.ubuntu.com/minimal/releases/noble/release-20261203/ubuntu-24.04-minimal-cloudimg-amd64.img"
IMAGE_SHA256 = "104057a8e744fa36b713544e6b8e73dc7af2ecbfd4fc24914b518b708906041d"


GUEST_INPUTS = ("__init__.py", "preflight.py", "host_packages.py", "tests/__init__.py",
                "tests/host_packages_guest.py", "docker-signing-key.asc",
                "docker-noble-amd64-qualification.json",
                "git-noble-amd64-snapshot-qualification.json")


def execute(output, *, git_snapshot_discovery=False):
    """Run only in a new private scratch directory; always retire the owned VM."""
    scratch = Path(os.environ["TMPDIR"]).resolve()
    output = output.absolute()
    if output != output.resolve() or not output.is_relative_to(scratch) or output.is_symlink():
        raise ValueError("qualification output must be beneath scratch")
    output.mkdir(mode=0o700)
    budget = vm.OperationBudget(total_seconds=2400)
    started = time.monotonic()
    report = {"status": "blocked", "image_url": IMAGE_URL,
              "image_sha256": IMAGE_SHA256,
              "kvm_available": os.access("/dev/kvm", os.R_OK | os.W_OK),
              "accelerator": "tcg", "budget_seconds": 2400,
              "cleanup_verified": False, "reboot_verified": False}
    image = None
    lease = None
    seed_lease = None
    disk_fd = None
    process = None
    log = None
    stage = "image acquisition"
    try:
        print(stage, flush=True)
        image = vm.acquire_image(scratch / "host-packages-image-cache", url=IMAGE_URL,
                                 digest=IMAGE_SHA256, budget=budget)
        root = output / "runtime"
        root.mkdir(mode=0o700)
        lease = vm.RootLease.open(root)
        key = root / "id_ed25519"
        with lease.track_creations("id_ed25519", "id_ed25519.pub"):
            vm.run(("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)),
                   timeout=30, budget=budget)
        public = " ".join(key.with_suffix(".pub").read_text().split()[:2])
        os.mkdir("seed", 0o700, dir_fd=lease.root_fd)
        lease.remember_dir("seed")
        seed_lease = vm.RootLease.open(root / "seed")
        with seed_lease.track_creations("user-data", "meta-data"):
            (root / "seed/user-data").write_text(cloud_config(public))
            (root / "seed/meta-data").write_text("instance-id: prerequisite-" + secrets.token_hex(12) +
                                                "\nlocal-hostname: prerequisite-qualification\n")
        disk_fd = vm.prepare_vm_disk(lease, image, budget)
        port = vm.reserve_port()
        with lease.track_creations("known_hosts"):
            (root / "known_hosts").write_text("")
            (root / "known_hosts").chmod(0o600)
        argv = list(vm.qemu_command(disk_fd, seed_lease.root_fd, port))
        argv[argv.index("-name") + 1] = "wildstone-prerequisite-qualification"
        argv[argv.index("-serial") + 1] = "stdio"
        log = (output / "qemu-console.log").open("xb")
        process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                   env=vm.SAFE_ENV, close_fds=True, start_new_session=True,
                                   pass_fds=(disk_fd, seed_lease.root_fd),
                                   preexec_fn=vm.apply_qemu_resource_limits)
        report.update(qemu_pid=process.pid, ssh_port=port,
                      qemu_starttime=Path(f"/proc/{process.pid}/stat").read_text().split()[21])
        stage = "guest boot"
        print(stage, flush=True)
        (output / "progress.json").write_text(json.dumps(report | {"stage": stage}))
        vm.pin_guest_host_key(root, process, port, timeout=900, budget=budget)
        vm.wait_ssh(key, port, timeout=900, process=process, budget=budget)
        report["ssh_ready_seconds"] = round(time.monotonic() - started, 2)
        vm.run((*vm.ssh_base(key, port), "cloud-init status --wait"), timeout=300, budget=budget,
               allowed=(0, 2))
        stage = "guest signed apt discovery and approved adapter"
        print(stage, report["ssh_ready_seconds"], flush=True)
        source = Path(__file__).resolve().parents[1]
        archive = output / "guest-inputs.tar"
        with tarfile.open(archive, "w") as bundle:
            for relative in GUEST_INPUTS:
                bundle.add(source / relative, arcname="bootstrap/" + relative)
        vm.scp(archive, "/home/wildstone/guest-inputs.tar", key, port, budget)
        vm.run((*vm.ssh_base(key, port), "tar -xf /home/wildstone/guest-inputs.tar -C /home/wildstone"),
               timeout=30, budget=budget)
        guest_flag = " --git-snapshot-discovery" if git_snapshot_discovery else ""
        raw = vm.run((*vm.ssh_base(key, port),
                      "cd /home/wildstone && sudo python3 -B -m bootstrap.tests.host_packages_guest --approved-isolated-guest" + guest_flag + " 2>/home/wildstone/guest.stderr"),
                     timeout=1200, budget=budget, allowed=(0, 1, 2))
        (output / "guest.stderr").write_bytes(vm.run((*vm.ssh_base(key, port),
            "cat /home/wildstone/guest.stderr"), timeout=30, budget=budget))
        (output / "guest-report.json").write_bytes(raw)
        for filename in ("discovery-update.log", "discovery-simulate.log", "adapter-commands.jsonl", "runtime.log",
                         "initial-dpkg-status", "snapshot.InRelease", "snapshot-signature.log"):
            raw = vm.run((*vm.ssh_base(key, port),
                          "sudo test ! -f /var/lib/wildstone-prerequisite-qualification/" + filename +
                          " || sudo cat /var/lib/wildstone-prerequisite-qualification/" + filename),
                         timeout=30, budget=budget)
            (output / filename).write_bytes(raw)
        guest = json.loads((output / "guest-report.json").read_bytes())
        report["guest"] = guest
        report["status"] = guest["status"]
        if guest["status"] == "ready":
            stage = "guest reboot"
            print(stage, flush=True)
            before = vm.run((*vm.ssh_base(key, port), "cat /proc/sys/kernel/random/boot_id"),
                            timeout=20, budget=budget).decode().strip()
            vm.run((*vm.ssh_base(key, port), "sudo systemctl reboot"), timeout=30,
                   allowed=(0, 255), budget=budget)
            budget.sleep(10)
            vm.wait_ssh(key, port, timeout=900, process=process, budget=budget)
            after = vm.run((*vm.ssh_base(key, port), "cat /proc/sys/kernel/random/boot_id"),
                           timeout=20, budget=budget).decode().strip()
            vm.validate_boot_transition(before, after)
            # SSH readiness precedes complete boot/runtime availability under TCG.
            # Retain every real strict report; retry read-only observation only,
            # keeping preflight's original five-second per-command bound.
            readiness_deadline = time.monotonic() + 180
            report["post_reboot_attempts"] = []
            while True:
                restored = json.loads(vm.run((*vm.ssh_base(key, port),
                    "cd /home/wildstone && sudo python3 -B -m bootstrap.tests.host_packages_guest --approved-isolated-guest"),
                    timeout=min(120, max(1, readiness_deadline - time.monotonic())), budget=budget))
                report["post_reboot_attempts"].append(restored)
                report["reboot_verified"] = (restored["status"] == "existing" and
                                               restored["preflight"]["result"] != "refuse")
                if report["reboot_verified"] or time.monotonic() >= readiness_deadline:
                    break
                budget.sleep(10)
            report["post_reboot"] = restored
            if not report["reboot_verified"]:
                report["status"] = "reboot-refuse"
    except Exception as error:
        report.update(status="blocked", stage=stage, error=str(error))
    finally:
        if process is not None:
            vm.stop_qemu(process, budget)
            report["qemu_returncode"] = process.returncode
            report["port_released"] = not vm.qemu_owns_port(process, report["ssh_port"])
        if log is not None:
            log.close()
        if disk_fd is not None:
            os.close(disk_fd)
        if seed_lease is not None:
            seed_lease.remove({"user-data", "meta-data"}, keep_root=True)
        if lease is not None:
            lease.remove({"id_ed25519", "id_ed25519.pub", "known_hosts", "seed", "vm.qcow2"})
        if image is not None:
            image.close()
        report["cleanup_verified"] = ((process is None or process.poll() is not None) and
                                       not (output / "runtime").exists())
        report["elapsed_seconds"] = round(time.monotonic() - started, 2)
        (output / "report.json").write_text(json.dumps(report, indent=2) + "\n")
    return report


def cloud_config(public_key):
    return vm.cloud_config(public_key).split("package_update:")[0] + "package_update: false\n"
