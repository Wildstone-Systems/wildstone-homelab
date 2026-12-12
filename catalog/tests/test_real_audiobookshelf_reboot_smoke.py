"""Boundaries for the disposable Audiobookshelf reboot qualification."""
from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import re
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
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            command = smoke.qemu_command(root / "overlay.qcow2", root / "seed.iso", 24567)
        joined = " ".join(command)
        self.assertIn("accel=tcg", joined)
        self.assertIn("hostfwd=tcp:127.0.0.1:24567-:22", joined)
        self.assertNotRegex(joined, r"\b(?:bridge|tap|virtfs|9p|smb)\b")
        self.assertNotIn("/dev/kvm", joined)
        self.assertIn("snapshot=off", joined)
        with mock.patch.object(smoke.shutil, "which", return_value="/qualified/tool"), mock.patch.object(
            smoke.Path, "exists", return_value=True
        ):
            smoke.require_prerequisites()

    def test_cache_download_rejects_wrong_digest_and_partial_file(self):
        smoke = load_driver()
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(
            smoke.urllib.request, "urlopen", return_value=mock.MagicMock(
                __enter__=lambda value: value,
                __exit__=lambda *_args: None,
                read=mock.Mock(side_effect=[b"wrong", b""]),
            )
        ):
            cache = Path(directory)
            with self.assertRaisesRegex(smoke.RebootError, "image checksum refused"):
                smoke.acquire_image(cache, "https://example.invalid/image", "0" * 64)
            self.assertEqual(list(cache.iterdir()), [])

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
