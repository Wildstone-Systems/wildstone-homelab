"""Boundaries for the disposable Audiobookshelf reboot qualification."""
from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import re
import shutil
import signal
import sys
import tempfile
import time
import unittest
from unittest import mock

DRIVER = Path(__file__).with_name("real_audiobookshelf_reboot_smoke.py")


def load_driver():
    spec = importlib.util.spec_from_file_location("real_audiobookshelf_reboot_smoke", DRIVER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class RebootDriverBoundaryTests(unittest.TestCase):
    def test_pins_are_closed_and_real_reboot_is_required(self):
        smoke = load_driver()
        self.assertRegex(smoke.IMAGE_URL, r"^https://cloud-images\.ubuntu\.com/.+/release-[0-9]{8}/.+amd64\.img$")
        self.assertRegex(smoke.IMAGE_SHA256, r"^[0-9a-f]{64}$")
        self.assertEqual(smoke.APPLICATION_IMAGE, "ghcr.io/advplyr/audiobookshelf@sha256:9bea16b9d1808a117b8a0420182d63961a1792ca4bf07c75114e42106a17a495")
        self.assertEqual(smoke.main(["--unexpected"]), 2)
        same = "11111111-1111-4111-8111-111111111111"
        with self.assertRaisesRegex(smoke.RebootError, "boot identity did not change"):
            smoke.validate_boot_transition(same, same)

    def test_qemu_is_tcg_user_network_only_without_host_passthrough(self):
        smoke = load_driver()
        command = smoke.qemu_command(47, 48, 24567)
        joined = " ".join(command)
        self.assertIn("accel=tcg", joined)
        self.assertIn("hostfwd=tcp:127.0.0.1:24567-:22", joined)
        self.assertIn('"filename":"/proc/self/fd/47"', joined)
        self.assertIn('"dir":"/proc/self/fd/48"', joined)
        self.assertIn('"label":"cidata"', joined)
        self.assertNotIn("-drive", command)
        self.assertNotRegex(joined, r"\b(?:bridge|tap|virtfs|9p|smb|16G)\b")
        self.assertNotIn("/dev/kvm", joined)
        self.assertIn("-smp 1", joined)
        self.assertIn("-m 2048", joined)
        with mock.patch.object(smoke.shutil, "which", return_value="/qualified/tool"):
            smoke.require_prerequisites()

    def test_hostile_tmpdir_never_enters_qemu_paths(self):
        smoke = load_driver()
        for hostile in ("/tmp/hostile,cache=writeback=on", "/tmp/hostile=on", "/tmp/hostile\noption"):
            with self.subTest(hostile=repr(hostile)), mock.patch.dict(os.environ, {"TMPDIR": hostile}):
                base = smoke.qualification_run_base()
                self.assertNotIn("hostile", str(base))
                self.assertRegex(str(base), r"^/[A-Za-z0-9._/-]+$")
        self.assertNotRegex(" ".join(smoke.qemu_command(7, 8, 23456)), r"hostile|cache=writeback")

    def test_reboot_seed_uses_supported_apis_for_writable_media(self):
        driver = DRIVER.read_text(encoding="utf-8")
        guest = (DRIVER.parent / "audiobookshelf_reboot_guest.py").read_text(encoding="utf-8")
        for endpoint in ("/api/upload", "/api/podcasts/feed", "/download-episodes"):
            self.assertIn(endpoint, guest)
        self.assertIn('"users": 2, "libraries": 2, "items": 2', guest)
        self.assertNotIn("'/var/lib/wildstone/audiobooks/Qualification Book/fixture", driver)
        self.assertIn("SSRF_REQUEST_FILTER_WHITELIST", driver)
        self.assertNotIn("DISABLE_SSRF_REQUEST_FILTER", driver + guest)

    def test_cache_download_rejects_wrong_digest_and_partial_file(self):
        smoke = load_driver()
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(
            smoke.urllib.request, "urlopen", return_value=mock.MagicMock(
                __enter__=lambda value: value,
                __exit__=lambda *_args: None,
                read=mock.Mock(side_effect=[b"wrong", b""]),
            )
        ):
            cache = Path(directory) / "cache"
            with self.assertRaisesRegex(smoke.RebootError, "image checksum refused"):
                smoke.acquire_image(cache, "https://example.invalid/image", "0" * 64)
            self.assertEqual(list(cache.iterdir()), [])

    def test_image_transport_read_is_bounded_without_private_socket_access(self):
        smoke = load_driver()
        source = mock.Mock()
        source.read.side_effect = lambda _size: (time.sleep(1), b"")[1]
        with self.assertRaisesRegex(smoke.RebootError, "image transport timed out"):
            smoke._read_transport_chunk(source, 1024, 0.02)
        source.read = mock.Mock(return_value=b"chunk")
        self.assertEqual(smoke._read_transport_chunk(source, 1024, 1), b"chunk")

    def test_cache_root_and_image_refuse_symlink_hardlink_and_replacement(self):
        smoke = load_driver()
        payload = b"verified-image"
        digest = smoke.hashlib.sha256(payload).hexdigest()
        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory)
            bad_cache = parent / "bad-cache"
            bad_cache.mkdir(mode=0o700)
            bad_digest = "0" * 64
            (bad_cache / (bad_digest + ".img")).write_bytes(b"not-the-digest")
            os.chmod(bad_cache / (bad_digest + ".img"), 0o600)
            before_fds = len(list(Path("/proc/self/fd").iterdir()))
            for _ in range(3):
                with self.assertRaisesRegex(smoke.RebootError, "image checksum refused"):
                    smoke.acquire_image(bad_cache, "https://example.invalid/image", bad_digest)
            self.assertEqual(len(list(Path("/proc/self/fd").iterdir())), before_fds)

            real = parent / "real"
            real.mkdir(mode=0o700)
            symlink = parent / "cache"
            symlink.symlink_to(real, target_is_directory=True)
            with self.assertRaisesRegex(smoke.RebootError, "cache root refused"):
                smoke.acquire_image(symlink, "https://example.invalid/image", digest)
            symlink.unlink()
            cache = parent / "cache"
            cache.mkdir(mode=0o700)
            image_path = cache / f"{digest}.img"
            image_path.write_bytes(payload)
            os.chmod(image_path, 0o600)
            hardlink = cache / "alias"
            os.link(image_path, hardlink)
            with self.assertRaisesRegex(smoke.RebootError, "image checksum refused"):
                smoke.acquire_image(cache, "https://example.invalid/image", digest)
            hardlink.unlink()
            image = smoke.acquire_image(cache, "https://example.invalid/image", digest)
            os.chmod(cache, 0o755)
            with self.assertRaisesRegex(smoke.RebootError, "cache image changed"):
                image.validate_visible()
            os.chmod(cache, 0o700)
            original = cache / "original"
            image_path.rename(original)
            image_path.write_bytes(b"replacement")
            os.chmod(image_path, 0o600)
            os.lseek(image.fd, 0, os.SEEK_SET)
            self.assertEqual(os.read(image.fd, len(payload)), payload)
            with self.assertRaisesRegex(smoke.RebootError, "cache image changed"):
                image.validate_visible()
            image.close()
            image_path.unlink(); original.rename(image_path)
            image = smoke.acquire_image(cache, "https://example.invalid/image", digest)
            moved_cache = parent / "moved-cache"
            cache.rename(moved_cache)
            cache.mkdir(mode=0o700)
            with self.assertRaises(smoke.RebootError):
                image.validate_visible()
            image.close()
            cache.rmdir(); moved_cache.rename(cache)

    def test_operation_deadline_and_qemu_resource_limits_are_aggregate(self):
        smoke = load_driver()
        budget = smoke.OperationBudget(total_seconds=0.05, cleanup_seconds=0.01)
        with self.assertRaisesRegex(smoke.RebootError, "operation deadline exceeded"):
            smoke.run((sys.executable, "-c", "import time; time.sleep(30)"), timeout=30, budget=budget)
        limits = smoke.qemu_resource_limits()
        self.assertEqual(limits[smoke.resource.RLIMIT_CPU], (1750, 1750))
        self.assertEqual(limits[smoke.resource.RLIMIT_AS], (6 * 1024**3, 6 * 1024**3))
        self.assertEqual(limits[smoke.resource.RLIMIT_FSIZE], (8 * 1024**3, 8 * 1024**3))
        self.assertEqual(limits[smoke.resource.RLIMIT_CORE], (0, 0))

    @unittest.skipUnless(shutil.which("qemu-img"), "qemu-img is required")
    def test_private_disk_is_fd_backed_bounded_and_replacement_detected(self):
        smoke = load_driver()
        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory)
            cache = parent / "cache"
            cache.mkdir(mode=0o700)
            source = cache / "source"
            smoke.run(("qemu-img", "create", "-q", "-f", "qcow2", str(source), "64M"), timeout=10)
            payload = source.read_bytes()
            digest = smoke.hashlib.sha256(payload).hexdigest()
            image_path = cache / f"{digest}.img"
            source.rename(image_path)
            os.chmod(image_path, 0o600)
            image = smoke.acquire_image(cache, "https://example.invalid/image", digest)
            root = parent / "run"
            root.mkdir(mode=0o700)
            lease = smoke.RootLease.open(root)
            disk_fd = smoke.prepare_vm_disk(lease, image, smoke.OperationBudget(total_seconds=30, cleanup_seconds=2))
            info = smoke._qemu_image_info(disk_fd, smoke.OperationBudget(total_seconds=10, cleanup_seconds=1))
            self.assertEqual(info["virtual-size"], 8 * 1024**3)
            saved = root / "saved"
            (root / "vm.qcow2").rename(saved)
            (root / "vm.qcow2").write_bytes(b"replacement")
            with self.assertRaisesRegex(smoke.RebootError, "qualification artifact changed"):
                lease.validate_file("vm.qcow2", disk_fd)
            (root / "vm.qcow2").unlink()
            saved.rename(root / "vm.qcow2")
            os.close(disk_fd)
            image.close()
            lease.remove({"vm.qcow2"})

    @unittest.skipUnless(shutil.which("qemu-img"), "qemu-img is required")
    def test_cache_replacement_during_conversion_is_refused_after_fd_copy(self):
        smoke = load_driver()
        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory)
            cache = parent / "cache"
            cache.mkdir(mode=0o700)
            source = cache / "source"
            smoke.run(("qemu-img", "create", "-q", "-f", "qcow2", str(source), "64M"), timeout=10)
            digest = smoke.hashlib.sha256(source.read_bytes()).hexdigest()
            image_path = cache / f"{digest}.img"
            source.rename(image_path); os.chmod(image_path, 0o600)
            image = smoke.acquire_image(cache, "https://example.invalid/image", digest)
            root = parent / "run"; root.mkdir(mode=0o700); lease = smoke.RootLease.open(root)
            original_run = smoke.run
            saved = cache / "saved"
            def sabotaged(argv, **kwargs):
                if len(argv) > 1 and argv[1] == "convert":
                    image_path.rename(saved)
                    image_path.write_bytes(b"replacement"); os.chmod(image_path, 0o600)
                return original_run(argv, **kwargs)
            with mock.patch.object(smoke, "run", side_effect=sabotaged):
                with self.assertRaisesRegex(smoke.RebootError, "cache image changed"):
                    smoke.prepare_vm_disk(lease, image, smoke.OperationBudget(total_seconds=30, cleanup_seconds=2))
            image_path.unlink(); saved.rename(image_path)
            image.close()
            lease.remove({"vm.qcow2"})

    def test_workflow_requires_and_validates_reboot_evidence_without_skip(self):
        workflow = (DRIVER.parents[2] / ".github/workflows/architecture.yml").read_text(encoding="utf-8")
        self.assertIn("Audiobookshelf reboot qualification", workflow)
        self.assertIn("qemu-system-x86_64", workflow)
        self.assertIn("qemu-img", workflow)
        self.assertIn("qemu-ci-packages.txt", workflow)
        self.assertIn("reboot-evidence.json", workflow)
        reboot_job = workflow.split("  audiobookshelf-reboot:\n", 1)[1]
        self.assertIn("snapshot.ubuntu.com/ubuntu/$snapshot/", reboot_job)
        self.assertIn("Components: main universe", reboot_job)
        self.assertIn("Check-Valid-Until: no", reboot_job)
        self.assertNotRegex(reboot_job, r"reboot smoke skipped|virtualization prerequisite absent|exit 0|cloud-localds")
        manifest = DRIVER.with_name("qemu-ci-packages.txt").read_text(encoding="utf-8").splitlines()
        packages = [line for line in manifest if line and not line.startswith("#")]
        self.assertGreaterEqual(len(packages), 130)
        self.assertTrue(all(re.fullmatch(r"[a-z0-9.+-]+=[^ =]+", line) for line in packages))
        self.assertEqual(len(packages), len(set(line.split("=", 1)[0] for line in packages)))
        self.assertTrue({
            "bsdextrautils=2.39.3-9ubuntu6.7",
            "bsdutils=1:2.39.3-9ubuntu6.7",
            "libc-bin=2.39-0ubuntu8.13",
            "libsmartcols1=2.39.3-9ubuntu6.7",
            "libstdc++6=14.2.0-4ubuntu2~24.04.2",
            "mount=2.39.3-9ubuntu6.7",
            "util-linux=2.39.3-9ubuntu6.7",
        }.issubset(packages))
        self.assertIn("unlocked QEMU dependency refused: %s", reboot_job)
        self.assertIn('"${unlocked[@]}"', reboot_job)

    def test_cleanup_targets_only_owned_qemu_group_and_root(self):
        smoke = load_driver()
        process = mock.Mock(pid=4242)
        process.poll.return_value = None
        process.wait.return_value = 0
        with mock.patch.object(smoke.os, "killpg") as killpg:
            smoke.stop_qemu(process)
        self.assertTrue(any(call.args == (4242, smoke.signal.SIGTERM) for call in killpg.call_args_list))
        self.assertFalse(any(call.args[0] != 4242 for call in killpg.call_args_list))

        process.poll.return_value = 0
        with mock.patch.object(smoke.os, "killpg") as killpg:
            smoke.stop_qemu(process)
        self.assertTrue(any(call.args == (4242, smoke.signal.SIGTERM) for call in killpg.call_args_list))

    def test_partial_artifact_is_retained_for_exact_interruption_cleanup(self):
        smoke = load_driver()
        with tempfile.TemporaryDirectory() as parent:
            root = Path(parent) / "owned"
            root.mkdir(mode=0o700)
            lease = smoke.RootLease.open(root)
            with self.assertRaises(KeyboardInterrupt):
                with lease.track_creations("private-key"):
                    (root / "private-key").write_text("transient", encoding="ascii")
                    raise KeyboardInterrupt
            self.assertIn("private-key", lease.children)
            lease.remove({"private-key"})
            self.assertFalse(root.exists())

    def test_temp_root_cleanup_refuses_foreign_entry_or_replacement(self):
        smoke = load_driver()
        with tempfile.TemporaryDirectory() as parent:
            root = Path(parent) / "owned"
            root.mkdir(mode=0o700)
            lease = smoke.RootLease.open(root)
            (root / "foreign").write_text("preserve", encoding="utf-8")
            with self.assertRaisesRegex(smoke.RebootError, "cleanup refused"):
                lease.remove({"overlay.qcow2"})
            self.assertEqual((root / "foreign").read_text(encoding="utf-8"), "preserve")

    def test_runner_bounds_timeout_and_retires_successful_descendant(self):
        smoke = load_driver()
        with self.assertRaisesRegex(smoke.RebootError, "bounded subprocess timed out"):
            smoke.run((sys.executable, "-c", "import time; time.sleep(30)"), timeout=0.05)

        script = (
            "import subprocess,sys; "
            "p=subprocess.Popen([sys.executable,'-c','import signal,time; "
            "signal.signal(signal.SIGTERM,signal.SIG_IGN); time.sleep(30)'],"
            "stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL); print(p.pid)"
        )
        child = int(smoke.run((sys.executable, "-c", script), timeout=5).decode("ascii").strip())
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            try:
                os.kill(child, 0)
            except ProcessLookupError:
                break
            time.sleep(0.02)
        else:
            os.kill(child, signal.SIGKILL)
            self.fail("successful subprocess left a process-group descendant")

    def test_evidence_requires_observed_state_and_distinct_uuid_boot_ids(self):
        smoke = load_driver()
        before = "11111111-1111-4111-8111-111111111111"
        after = "22222222-2222-4222-8222-222222222222"
        self.assertEqual(smoke.validate_boot_transition(before, after), (before, after))
        for invalid in ("", "not-a-uuid", "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa".upper()):
            with self.subTest(invalid=invalid), self.assertRaises(smoke.RebootError):
                smoke.validate_boot_transition(invalid, invalid)


if __name__ == "__main__":
    unittest.main()
