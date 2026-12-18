"""Host-only contracts for the opt-in prerequisite VM smoke."""
import unittest
import os
from pathlib import Path
import json
import tempfile
import tarfile
import subprocess
import sys
import socket
from unittest import mock
from bootstrap import host_packages as hp
from bootstrap.tests import host_packages_guest as guest
from bootstrap.tests import real_host_packages_smoke as smoke


class SmokeTests(unittest.TestCase):
    def test_guest_does_not_create_foundation_storage_or_fabricate_identity(self):
        original_read = Path.read_text
        created = []

        def read(path, *args, **kwargs):
            if str(path) == "/sys/class/dmi/id/sys_vendor":
                return "QEMU\n"
            return original_read(path, *args, **kwargs)

        with mock.patch.object(sys, "argv", ["guest", "--approved-isolated-guest"]), \
                mock.patch.object(guest.os, "geteuid", return_value=0), \
                mock.patch.object(Path, "read_text", read), \
                mock.patch.object(Path, "mkdir", autospec=True, side_effect=lambda path, **kw: created.append(path)), \
                mock.patch.object(hp, "inspect", side_effect=RuntimeError("inspection reached")):
            with self.assertRaisesRegex(RuntimeError, "inspection reached"):
                guest.main()
        self.assertNotIn(Path("/var/lib/wildstone-prerequisite-qualification/storage"), created)

    def test_qualification_pins_its_image_independently_of_catalog_defaults(self):
        self.assertEqual(smoke.IMAGE_SHA256, "104057a8e744fa36b713544e6b8e73dc7af2ecbfd4fc24914b518b708906041d")
        self.assertIn("release-20261203", smoke.IMAGE_URL)

    def test_runtime_probe_uses_guest_binaries_without_remote_images(self):
        runner = mock.Mock()
        runner.run.return_value = subprocess.CompletedProcess([], 0, "0\n", "")
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as directory:
            self.assertEqual(guest.qualify_runtime(Path(directory), runner), 0)
            with tarfile.open(Path(directory) / "probe-rootfs.tar") as archive:
                self.assertEqual(set(archive.getnames()), {"usr/bin/true", "lib/x86_64-linux-gnu/libc.so.6",
                                                         "lib64/ld-linux-x86-64.so.2"})
            commands = [call.args[0] for call in runner.run.call_args_list]
            self.assertTrue(any("--pull" in command and "never" in command for command in commands))
            self.assertEqual(commands[-1][-1], "down")

    def test_runtime_failure_never_reports_success_and_still_removes_its_project(self):
        for failed_command in range(3):
            with self.subTest(command=failed_command), tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as directory:
                runner = mock.Mock()
                results = [subprocess.CompletedProcess([], 0, "0\n", "") for _ in range(failed_command)]
                results += [subprocess.CompletedProcess([], 1, "", "REPLACED-error"),
                            subprocess.CompletedProcess([], 0, "", "")]
                runner.run.side_effect = results
                with self.assertRaisesRegex(RuntimeError, "runtime lifecycle failed"):
                    guest.qualify_runtime(Path(directory), runner)
                self.assertEqual(runner.run.call_args.args[0][-1], "down")

    def test_release_policy_and_guest_preflight_contract_are_valid(self):
        base = Path(smoke.__file__).resolve().parents[1]
        policy = hp.PackagePolicy(key=(base / "docker-signing-key.asc").read_text(),
                                  **json.loads((base / "docker-noble-amd64-qualification.json").read_text()))
        preflight = guest.preflight_policy(policy, Path("/var/lib/qualification/storage"))
        self.assertEqual(preflight.minimum_engine_version, policy.engine_version)

    def test_output_path_escape_is_rejected_before_any_write(self):
        scratch = os.environ.get("TMPDIR", tempfile.gettempdir())
        with mock.patch.dict(os.environ, {"TMPDIR": scratch}), \
                mock.patch("pathlib.Path.mkdir", side_effect=AssertionError("unexpected mkdir")):
            with self.assertRaisesRegex(ValueError, "beneath scratch"):
                smoke.execute(Path(scratch) / ".." / "escaped-output")

    def test_seed_never_installs_packages_before_adapter_approval(self):
        config = smoke.cloud_config("ssh-ed25519 REPLACED")
        self.assertIn("ssh_pwauth: false", config)
        self.assertIn("package_update: false", config)
        self.assertNotIn("apt-get", config)
        self.assertNotIn("runcmd", config)

    @unittest.skipUnless(os.environ.get("WILDSTONE_PREREQUISITE_VM") == "1",
                         "Run WILDSTONE_PREREQUISITE_VM=1 WILDSTONE_QUALIFICATION_OUTPUT=$TMPDIR/prerequisite-new "
                         "python3 -B -m unittest bootstrap.tests.test_real_host_packages_smoke (new output directory)")
    def test_real_signed_install_and_reboot(self):
        report = smoke.execute(Path(os.environ["WILDSTONE_QUALIFICATION_OUTPUT"]))
        self.assertEqual(report["status"], "ready", json.dumps({
            key: report.get(key) for key in ("status", "stage", "error", "elapsed_seconds")}) +
            "; inspect report.json in WILDSTONE_QUALIFICATION_OUTPUT")
        self.assertTrue(report["cleanup_verified"])
        self.assertFalse(Path(os.environ["WILDSTONE_QUALIFICATION_OUTPUT"], "runtime").exists())
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.bind(("127.0.0.1", report["ssh_port"]))
        self.assertEqual(report["guest"]["runtime_exit_code"], 0)
        self.assertTrue(report["reboot_verified"])


if __name__ == "__main__":
    unittest.main()
