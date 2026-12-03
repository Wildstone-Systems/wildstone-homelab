from __future__ import annotations

import importlib.util
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

SMOKE_PATH = Path(__file__).with_name("real_caddy_smoke.py")
SPEC = importlib.util.spec_from_file_location("wildstone_real_caddy_smoke", SMOKE_PATH)
assert SPEC is not None and SPEC.loader is not None
smoke = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = smoke
SPEC.loader.exec_module(smoke)


class SmokeProcessBoundaryTests(unittest.TestCase):
    def result(self, stdout: str = "") -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args=["command"], returncode=0, stdout=stdout, stderr="")

    def test_run_applies_a_bounded_subprocess_timeout(self) -> None:
        with mock.patch.object(smoke.subprocess, "run", return_value=self.result()) as invoked:
            smoke.run(["docker", "version"])

        self.assertEqual(120, invoked.call_args.kwargs["timeout"])

    def test_curl_applies_connect_and_total_timeouts(self) -> None:
        with mock.patch.object(smoke, "run", return_value=self.result()) as invoked:
            smoke.curl("https://example.invalid/")

        command = invoked.call_args.args[0]
        self.assertIn("--connect-timeout", command)
        self.assertIn("--max-time", command)

    def test_docker_assigned_ports_are_discovered_and_must_be_distinct(self) -> None:
        compose = ["docker", "compose"]
        with mock.patch.object(
            smoke,
            "run",
            side_effect=[self.result("127.0.0.1:32771\n"), self.result("127.0.0.1:32772\n")],
        ):
            self.assertEqual((32771, 32772), smoke.discover_published_ports(compose))

        with mock.patch.object(
            smoke,
            "run",
            side_effect=[self.result("127.0.0.1:32771\n"), self.result("127.0.0.1:32771\n")],
        ):
            with self.assertRaisesRegex(smoke.SmokeFailure, "distinct"):
                smoke.discover_published_ports(compose)


if __name__ == "__main__":
    unittest.main()
