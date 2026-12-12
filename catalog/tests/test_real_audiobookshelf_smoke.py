"""Safety and acceptance contracts for the real Audiobookshelf smoke."""
from __future__ import annotations

import importlib.util
import io
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

DRIVER = Path(__file__).with_name("real_audiobookshelf_smoke.py")


def load_driver():
    spec = importlib.util.spec_from_file_location("real_audiobookshelf_smoke", DRIVER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class DriverBoundaryTests(unittest.TestCase):
    def test_driver_exists_with_exact_pins_and_closed_cli(self):
        smoke = load_driver()
        self.assertRegex(smoke.IMAGE, r"^ghcr\.io/advplyr/audiobookshelf@sha256:[0-9a-f]{64}$")
        self.assertRegex(smoke.PREVIOUS_IMAGE, r"^ghcr\.io/advplyr/audiobookshelf@sha256:[0-9a-f]{64}$")
        self.assertEqual(smoke.PLATFORM, "linux/amd64")
        self.assertEqual(smoke.main(["--unknown"]), 2)

    def test_every_identity_is_randomized_under_one_owned_token(self):
        smoke = load_driver()
        first, second = smoke.Isolation.create(), smoke.Isolation.create()
        self.assertNotEqual(first.token, second.token)
        self.assertRegex(first.token, r"^wildstone-abs-smoke-[0-9a-f]{16}$")
        self.assertEqual(first.project, first.token)
        self.assertEqual(first.network, first.token + "-routing")
        self.assertEqual(first.container, first.token + "-audiobookshelf")
        self.assertEqual(first.helper, first.token + "-state-prep")
        self.assertEqual(first.owner_label, smoke.OWNER_LABEL + "=" + first.token)

    def test_preflight_refuses_missing_ordinary_wrong_rw_and_race_before_docker(self):
        smoke = load_driver()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            media = root / "media"
            media.mkdir()
            policy = smoke.MediaPolicy(media, "/dev/fixture", "tmpfs")
            original_run = smoke.run
            commands = []
            def no_docker(argv, **kwargs):
                commands.append(tuple(argv))
                if argv[0] == "docker":
                    raise AssertionError("Docker must not run")
                return original_run(argv, **kwargs)
            with mock.patch.object(smoke, "run", side_effect=no_docker):
                with self.assertRaisesRegex(smoke.SmokeError, "^media preflight refused$"):
                    smoke.preflight_media(policy)
            self.assertFalse(any(command[0] == "docker" for command in commands))

            missing = smoke.MediaPolicy(root / "missing", "/dev/fixture", "tmpfs")
            with mock.patch.object(smoke, "run", side_effect=no_docker):
                with self.assertRaisesRegex(smoke.SmokeError, "^media preflight refused$"):
                    smoke.preflight_media(missing)

        observations = {
            "wrong-source": smoke.MountObservation("/dev/wrong", "tmpfs", True, True),
            "wrong-filesystem": smoke.MountObservation("/dev/fixture", "ext4", True, True),
            "writable": smoke.MountObservation("/dev/fixture", "tmpfs", False, True),
            "not-mountpoint": smoke.MountObservation("/dev/fixture", "tmpfs", True, False),
        }
        for name, observation in observations.items():
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                path = Path(directory)
                policy = smoke.MediaPolicy(path, "/dev/fixture", "tmpfs")
                with mock.patch.object(smoke, "observe_mount", return_value=observation):
                    with self.assertRaisesRegex(smoke.SmokeError, "^media preflight refused$"):
                        smoke.preflight_media(policy)

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            policy = smoke.MediaPolicy(path, "/dev/fixture", "tmpfs")
            valid = smoke.MountObservation("/dev/fixture", "tmpfs", True, True)
            with mock.patch.object(smoke, "observe_mount", return_value=valid), mock.patch.object(
                smoke, "_path_identity", side_effect=[(1, 2), (1, 3)]
            ):
                with self.assertRaisesRegex(smoke.SmokeError, "^media preflight refused$"):
                    smoke.preflight_media(policy)

    def test_preflight_failure_proves_no_owned_docker_resources(self):
        smoke = load_driver()
        isolation = smoke.Isolation("wildstone-abs-smoke-0123456789abcdef")
        calls = []
        with mock.patch.object(smoke, "owned_resources", side_effect=[(), (), ()]) as inventory:
            smoke.assert_no_owned_resources(isolation)
        self.assertEqual(inventory.call_count, 3)
        with mock.patch.object(smoke, "run", side_effect=lambda argv, **kwargs: calls.append(tuple(argv)) or smoke.CommandResult(0, b"", b"")):
            smoke.assert_arcane_absent()
        self.assertTrue(calls)
        self.assertFalse(any("start" in call or "up" in call for call in calls))

    def test_cleanup_preserves_foreign_same_label_resource(self):
        smoke = load_driver()
        isolation = smoke.Isolation("wildstone-abs-smoke-0123456789abcdef")
        cleanup = smoke.Cleanup(isolation)
        cleanup.remember("container", isolation.container, "a" * 64)
        removed = []
        with mock.patch.object(smoke, "resource_identity", return_value=("b" * 64, isolation.token)), mock.patch.object(
            smoke, "remove_resource", side_effect=lambda kind, identity: removed.append((kind, identity))
        ), mock.patch.object(smoke, "owned_resources", return_value=(("foreign", "b" * 64),)):
            with self.assertRaisesRegex(smoke.SmokeError, "^qualification cleanup refused$"):
                cleanup.close()
        self.assertEqual(removed, [])

    def test_failed_recreate_retains_only_event_proven_replacement(self):
        smoke = load_driver()
        isolation = smoke.Isolation("wildstone-abs-smoke-0123456789abcdef")
        cleanup = smoke.Cleanup(isolation)
        cleanup.remember("container", isolation.container, "a" * 64)
        replacement = "b" * 64
        with mock.patch.object(smoke, "run", side_effect=smoke.SmokeError("create failed")), mock.patch.object(
            smoke, "_created_resource_events", return_value=(replacement,)
        ), mock.patch.object(smoke, "resource_identity", return_value=(replacement, isolation.token)):
            with self.assertRaisesRegex(smoke.SmokeError, "^create failed$"):
                smoke.compose_recreate(Path("/fixture"), isolation, cleanup)
        self.assertEqual(cleanup.retained, [("container", isolation.container, replacement)])

    def test_failed_helper_and_network_create_retain_event_proven_identities(self):
        smoke = load_driver()
        isolation = smoke.Isolation("wildstone-abs-smoke-0123456789abcdef")
        cases = (("container", isolation.helper, smoke.prepare_state), ("network", isolation.network, smoke._create_network))
        for kind, name, operation in cases:
            with self.subTest(kind=kind):
                cleanup = smoke.Cleanup(isolation)
                identity = ("c" if kind == "container" else "d") * 64
                with mock.patch.object(smoke, "run", side_effect=smoke.SmokeError("create failed")), mock.patch.object(
                    smoke, "_created_resource_events", return_value=(identity,)
                ), mock.patch.object(smoke, "resource_identity", return_value=(identity, isolation.token)):
                    with self.assertRaisesRegex(smoke.SmokeError, "^create failed$"):
                        if kind == "container":
                            operation(Path("/fixture"), isolation, cleanup)
                        else:
                            operation(isolation, cleanup)
                self.assertEqual(cleanup.retained, [(kind, name, identity)])

    def test_temporary_compose_name_is_retained_by_exact_event_identity(self):
        smoke = load_driver()
        isolation = smoke.Isolation("wildstone-abs-smoke-0123456789abcdef")
        cleanup = smoke.Cleanup(isolation)
        temporary = "e" * 64
        def identity(_kind, name):
            return (temporary, isolation.token) if name == temporary else None
        with mock.patch.object(smoke, "resource_identity", side_effect=identity):
            smoke._retain_event_containers(isolation, cleanup, (temporary,))
        self.assertEqual(cleanup.retained, [("container", temporary, temporary)])



    def test_streaming_runner_bounds_output_timeout_and_process_group(self):
        smoke = load_driver()
        with mock.patch.object(smoke, "MAX_OUTPUT", 1024):
            with self.assertRaisesRegex(smoke.SmokeError, "^bounded subprocess output exceeded$"):
                smoke.run((sys.executable, "-c", "import os; os.write(1,b'x'*2048)"), timeout=5)
        with self.assertRaisesRegex(smoke.SmokeError, "^bounded subprocess timed out$"):
            smoke.run((sys.executable, "-c", "import time; time.sleep(30)"), timeout=0.1)

    def test_errors_are_redacted_and_secret_output_is_never_returned(self):
        smoke = load_driver()
        secret = "REPLACED-ABS-SECRET"
        with self.assertRaises(smoke.SmokeError) as caught:
            smoke.run((sys.executable, "-c", f"import sys; print('{secret}',file=sys.stderr); raise SystemExit(7)"))
        self.assertNotIn(secret, str(caught.exception))

    def test_source_contains_runtime_acceptance_mechanisms(self):
        source = DRIVER.read_text(encoding="utf-8")
        required = (
            "docker compose", "--force-recreate", "/healthcheck", "/status", "1000:1000",
            "no-new-privileges:true", "cap_drop", "read_only", "/tmp", "pids_limit",
            "Memory", "NanoCpus", "measure_memory_peak", "/audiobooks", "/podcasts", "/config", "/metadata",
            "playback", "progress", "backup", "v2.37.2", "v2.38.0", "Arcane",
            "memory_peak_bytes", "physical_reboot", "off_host_restore",
        )
        for value in required:
            with self.subTest(value=value):
                self.assertIn(value, source)
        for forbidden in ("docker system prune", "docker container prune", "docker network prune", "--filter label="):
            self.assertNotIn(forbidden, source)


if __name__ == "__main__":
    unittest.main()
