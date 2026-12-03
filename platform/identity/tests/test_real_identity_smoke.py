"""Driver contract tests for the isolated real identity smoke."""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest
from unittest import mock


DRIVER = Path(__file__).with_name("real_identity_smoke.py")
spec = importlib.util.spec_from_file_location("real_identity_smoke", DRIVER)
smoke = importlib.util.module_from_spec(spec)
assert spec.loader is not None
spec.loader.exec_module(smoke)


class IsolationTests(unittest.TestCase):
    def test_identity_names_are_randomized_and_conservative(self) -> None:
        first = smoke.Isolation.create()
        second = smoke.Isolation.create()
        self.assertNotEqual(first.project, second.project)
        self.assertRegex(first.project, r"^wildstone-identity-smoke-[0-9a-f]{16}$")
        self.assertEqual(first.network, first.project + "-routing")
        self.assertEqual(first.identity_network, first.project + "_identity")
        self.assertEqual(first.lldap_container, first.project + "-lldap")
        self.assertEqual(first.authelia_container, first.project + "-authelia")
        self.assertEqual(first.caddy_container, first.project + "-caddy")
        self.assertEqual(first.browser_container, first.project + "-browser")

    def test_loopback_ports_are_dynamic_and_unprivileged(self) -> None:
        ports = {smoke.allocate_loopback_port() for _ in range(8)}
        self.assertGreater(len(ports), 1)
        self.assertTrue(all(1024 < port < 65536 for port in ports))

    def test_images_are_immutable_and_browser_is_qualified_amd64(self) -> None:
        for image in (smoke.LLDAP_IMAGE, smoke.AUTHELIA_IMAGE, smoke.CADDY_IMAGE, smoke.BROWSER_IMAGE):
            self.assertRegex(image, r"@sha256:[0-9a-f]{64}$")
        self.assertEqual(smoke.BROWSER_PLATFORM, "linux/amd64")
        self.assertEqual(smoke.BROWSER_IMAGE.rsplit("@", 1)[1], "sha256:0141009c46764bf8fd4a5235d3a948904285080003feda0d8d13baa9a9b94299")

    def test_private_writer_uses_mode_0600(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "secret"
            smoke.write_private(path, "opaque")
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_subprocess_timeout_is_redacted_and_env_is_minimal(self) -> None:
        secret = "credential-must-not-leak"
        with mock.patch.object(smoke.subprocess, "run", side_effect=subprocess.TimeoutExpired(["fixed"], 1)) as called:
            with self.assertRaisesRegex(smoke.SmokeError, "^bounded subprocess timed out$") as caught:
                smoke.run(("fixed",), stdin=secret.encode(), timeout=1)
        self.assertNotIn(secret, str(caught.exception))
        environment = called.call_args.kwargs["env"]
        self.assertNotIn("AWS_SECRET_ACCESS_KEY", environment)
        self.assertEqual(set(environment), {"PATH", "HOME", "DOCKER_CONFIG"})

    def test_http_refuses_global_and_redirects_by_default(self) -> None:
        with self.assertRaisesRegex(smoke.SmokeError, "non-local HTTP endpoint refused"):
            smoke.json_request("https://8.8.8.8/")
        self.assertLessEqual(smoke.MAX_BODY, 1024 * 1024)

    def test_invalid_cli_is_stable_and_does_not_echo_input(self) -> None:
        hostile = "--password=do-not-echo"
        with mock.patch("sys.stdout", new_callable=__import__("io").StringIO) as output:
            self.assertEqual(smoke.main([hostile]), 2)
        self.assertNotIn(hostile, output.getvalue())


if __name__ == "__main__":
    unittest.main()
