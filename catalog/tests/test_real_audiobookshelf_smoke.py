"""Safety and acceptance contracts for the real Audiobookshelf smoke."""
from __future__ import annotations

import importlib.util
import io
import json
import os
from dataclasses import replace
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
    def test_uploaded_fixture_uses_exact_item_directory_and_single_returned_entry(self):
        smoke = load_driver()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "fixture.mp3"
            source.write_bytes(b"fixture")
            directory = root / "audiobooks" / "Wildstone Fixture" / "Qualification Book"
            directory.mkdir(parents=True)
            returned = directory / "endpoint-selected-name.mp3"
            returned.write_bytes(source.read_bytes())
            owned = {returned}
            real_stat = Path.stat

            def production_owner(path, *args, **kwargs):
                info = real_stat(path, *args, **kwargs)
                if path not in owned:
                    return info
                values = list(info)
                values[4:6] = [1000, 1000]
                return os.stat_result(values)

            with mock.patch.object(Path, "stat", autospec=True, side_effect=production_owner):
                uploaded, digest = smoke._verify_uploaded_fixture(
                    root, root / "audiobooks",
                    {"path": "/audiobooks/Wildstone Fixture/Qualification Book"},
                )
                self.assertEqual(uploaded, returned)
                self.assertEqual(digest, smoke.hashlib.sha256(b"fixture").hexdigest())

                foreign = directory / "foreign"
                foreign.write_bytes(b"foreign")
                owned.add(foreign)
                uploaded, _digest = smoke._verify_uploaded_fixture(
                    root, root / "audiobooks",
                    {"path": "/audiobooks/Wildstone Fixture/Qualification Book"},
                )
                self.assertEqual(uploaded, returned)

                duplicate = directory / "duplicate"
                duplicate.write_bytes(source.read_bytes())
                owned.add(duplicate)
                with self.assertRaisesRegex(smoke.SmokeError, "identity refused"):
                    smoke._verify_uploaded_fixture(
                        root, root / "audiobooks",
                        {"path": "/audiobooks/Wildstone Fixture/Qualification Book"},
                    )

    def mount_row(self, path, *, source="tmpfs", fstype="tmpfs", options="rw,nosuid,nodev", mount_id=32):
        return {"filesystems": [{
            "source": source, "fstype": fstype, "options": options,
            "target": str(path), "id": mount_id,
        }]}

    def test_docker_endpoint_rejects_host_context_tls_and_config_before_docker(self):
        smoke = load_driver()
        hostile = ("DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH", "DOCKER_CONFIG")
        for name in hostile:
            with self.subTest(name=name), mock.patch.dict(os.environ, {name: "hostile"}, clear=True), mock.patch.object(
                smoke.subprocess, "Popen"
            ) as popen, tempfile.TemporaryDirectory(dir="/dev/shm") as directory:
                with self.assertRaisesRegex(smoke.SmokeError, "^Docker endpoint refused$"):
                    smoke.DockerEndpoint.open(Path(directory))
                popen.assert_not_called()

    def test_docker_boundary_fixture_never_touches_daemon_or_launches_process(self):
        original_open = os.open

        def owned_open(path, *args, **kwargs):
            if os.fsdecode(path) in ("/var/run/docker.sock", "/run/docker.sock"):
                raise AssertionError("unit fixture attempted real Docker socket open")
            return original_open(path, *args, **kwargs)

        with mock.patch.object(os, "open", side_effect=owned_open), mock.patch.object(
            subprocess, "Popen", side_effect=AssertionError("unit fixture attempted real process launch")
        ) as launch, mock.patch(
            "socket.socket", side_effect=AssertionError("unit fixture attempted socket creation")
        ) as socket_create, mock.patch.object(
            os, "killpg", side_effect=AssertionError("unit fixture attempted process-group signal")
        ) as signal_group:
            self.test_docker_endpoint_uses_private_config_and_exact_local_socket()
        launch.assert_not_called()
        socket_create.assert_not_called()
        signal_group.assert_not_called()

    def test_docker_endpoint_uses_private_config_and_exact_local_socket(self):
        smoke = load_driver()
        events = []

        def completed_pipe(payload):
            read_fd, write_fd = os.pipe()
            with os.fdopen(write_fd, "wb") as writer:
                writer.write(payload)
            return os.fdopen(read_fd, "rb", buffering=0)

        # Exercise the real selector/read/retire path without starting a process.
        # Endpoint.open's socket checks are separate: this routing fixture retains
        # an owned inert file, never a daemon socket or the caller's Docker access.
        with (
            tempfile.NamedTemporaryFile() as inert,
            completed_pipe(b"fixture ps\n") as stdout,
            completed_pipe(b"fixture stderr\n") as stderr,
        ):
            endpoint = smoke.DockerEndpoint(
                Path("/private"), Path(inert.name), inert.fileno(), smoke._fd_identity(inert.fileno()),
            )
            process = mock.Mock(spec=("pid", "stdout", "stderr", "poll", "wait", "returncode"))
            process.pid = 43210  # Never passed to an OS process/group operation.
            process.stdout, process.stderr = stdout, stderr
            process.returncode = 0
            process.poll.return_value = 0
            process.wait.side_effect = lambda **kwargs: events.append("wait") or 0
            original_validate = endpoint.validate

            def validate():
                events.append("validate")
                original_validate()

            def completed_process(*args, **kwargs):
                events.append("popen")
                return process

            with mock.patch.object(smoke, "DOCKER_ENDPOINT", endpoint), mock.patch.object(
                endpoint, "validate", side_effect=validate
            ) as validation, mock.patch.object(
                smoke.subprocess, "Popen", side_effect=completed_process
            ) as popen, mock.patch.object(smoke, "_group_exists", return_value=False) as group_exists:
                result = smoke.run(("docker", "ps"))

            popen.assert_called_once_with(
                ["docker", "--config", "/private", "--host", f"unix:///proc/self/fd/{inert.fileno()}", "ps"],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                env={**smoke.SAFE_ENV, "DOCKER_CONFIG": "/private"}, close_fds=True,
                pass_fds=(inert.fileno(),), start_new_session=True, bufsize=0,
            )
            self.assertNotIn("DOCKER_CONTEXT", popen.call_args.kwargs["env"])
            self.assertEqual(validation.call_count, 2)
            self.assertEqual(events, ["validate", "popen", "wait", "validate"])
            group_exists.assert_called_once_with(process.pid)
            process.wait.assert_called_once_with(timeout=2)
            self.assertEqual(result, smoke.CommandResult(0, b"fixture ps\n", b"fixture stderr\n"))
            self.assertTrue(stdout.closed)
            self.assertTrue(stderr.closed)
            self.assertEqual(smoke._fd_identity(inert.fileno()), endpoint.socket_identity)

    def test_docker_endpoint_refuses_non_socket_and_replacement(self):
        smoke = load_driver()
        with tempfile.TemporaryDirectory(dir="/dev/shm") as directory:
            root = Path(directory)
            fake = root / "docker.sock"
            fake.write_text("not a socket", encoding="utf-8")
            with self.assertRaisesRegex(smoke.SmokeError, "^Docker endpoint refused$"):
                smoke.DockerEndpoint.open(root, socket_path=fake)

            endpoint = object.__new__(smoke.DockerEndpoint)
            endpoint.socket_path = Path("/var/run/docker.sock")
            endpoint.socket_identity = smoke.PathIdentity(1, 2, smoke.stat.S_IFSOCK)
            endpoint.socket_fd = -1
            endpoint.config = root
            with mock.patch.object(smoke, "_path_identity_nofollow", return_value=smoke.PathIdentity(1, 3, smoke.stat.S_IFSOCK)):
                with self.assertRaisesRegex(smoke.SmokeError, "^Docker endpoint changed$"):
                    endpoint.validate()

    def test_docker_ping_uses_retained_socket_descriptor(self):
        smoke = load_driver()
        endpoint = object.__new__(smoke.DockerEndpoint)
        endpoint.socket_fd = 47
        client = mock.MagicMock()
        client.recv.side_effect = [b"HTTP/1.0 200 OK\r\n\r\nOK", b""]
        with mock.patch.object(smoke.socket, "socket", return_value=client):
            endpoint.ping()
        client.connect.assert_called_once_with("/proc/self/fd/47")

    def test_observe_mount_requires_one_exact_unescaped_mountpoint_row(self):
        smoke = load_driver()
        policy = smoke.MediaPolicy(Path("/canonical media"), "tmpfs source", "tmpfs")
        valid = self.mount_row("/canonical media", source="tmpfs source")
        with mock.patch.object(smoke, "run", return_value=smoke.CommandResult(0, json.dumps(valid).encode(), b"")):
            observed = smoke.observe_mount(policy)
        self.assertEqual(observed.target, "/canonical media")
        self.assertEqual(observed.source, "tmpfs source")
        self.assertEqual(observed.mount_id, 32)
        self.assertEqual(observed.options, ("rw", "nosuid", "nodev"))

        refused = (
            self.mount_row("/", source="tmpfs source"),
            {"filesystems": valid["filesystems"] * 2},
            {"filesystems": []},
            {"filesystems": [{**valid["filesystems"][0], "target": "/canonical\\041media"}]},
            {"filesystems": [{**valid["filesystems"][0], "source": "tmpfs\\041source"}]},
            {"filesystems": [{**valid["filesystems"][0], "options": "rw,ro"}]},
            {"filesystems": [{**valid["filesystems"][0], "id": True}]},
        )
        for document in refused:
            with self.subTest(document=document), mock.patch.object(
                smoke, "run", return_value=smoke.CommandResult(0, json.dumps(document).encode(), b"")
            ):
                with self.assertRaisesRegex(smoke.SmokeError, "^media preflight refused$"):
                    smoke.observe_mount(policy)

        escaped = {"filesystems": [{**valid["filesystems"][0], "target": "/canonical\\040media", "source": "tmpfs\\040source"}]}
        with mock.patch.object(smoke, "run", return_value=smoke.CommandResult(0, json.dumps(escaped).encode(), b"")):
            decoded = smoke.observe_mount(policy)
        self.assertEqual((decoded.target, decoded.source), ("/canonical media", "tmpfs source"))

    def test_real_ordinary_directory_is_refused_before_any_docker_resource(self):
        smoke = load_driver()
        docker_calls = []
        original_run = smoke.run
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[2]) as directory:
            policy = smoke.MediaPolicy(Path(directory), "/dev/fixture", "tmpfs")
            def observe_only(argv, **kwargs):
                if argv[0] == "docker":
                    docker_calls.append(tuple(argv))
                    raise AssertionError("Docker must not run")
                return original_run(argv, **kwargs)
            with mock.patch.object(smoke, "run", side_effect=observe_only):
                with self.assertRaisesRegex(smoke.SmokeError, "^media preflight refused$"):
                    smoke.preflight_media(policy)
        self.assertEqual(docker_calls, [])

    def test_media_guard_retains_nofollow_ancestry_and_refuses_replacement(self):
        smoke = load_driver()
        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory) / "parent"
            leaf = parent / "media"
            leaf.mkdir(parents=True)
            policy = smoke.MediaPolicy(leaf, "tmpfs", "tmpfs")
            observation = smoke.MountObservation(str(leaf), "tmpfs", "tmpfs", ("rw",), 41)
            with mock.patch.object(smoke, "observe_mount", return_value=observation):
                guard = smoke.MediaGuard.open(policy)
                try:
                    original = parent / "original"
                    leaf.rename(original)
                    leaf.symlink_to(original, target_is_directory=True)
                    with self.assertRaisesRegex(smoke.SmokeError, "^media transaction changed$"):
                        guard.validate()
                finally:
                    guard.close()

    def test_media_guard_refuses_directory_and_mount_identity_changes(self):
        smoke = load_driver()
        with tempfile.TemporaryDirectory() as directory:
            leaf = Path(directory) / "media"
            leaf.mkdir()
            policy = smoke.MediaPolicy(leaf, "tmpfs", "tmpfs")
            initial = smoke.MountObservation(str(leaf), "tmpfs", "tmpfs", ("rw",), 41)
            changed_mounts = (
                smoke.MountObservation(str(leaf), "other", "tmpfs", ("rw",), 42),
                smoke.MountObservation(str(leaf), "tmpfs", "tmpfs", ("ro",), 41),
                smoke.MountObservation(str(leaf), "tmpfs", "tmpfs", ("rw",), 42),
            )
            for changed in changed_mounts:
                with self.subTest(changed=changed), mock.patch.object(
                    smoke, "observe_mount", side_effect=[initial, initial, changed]
                ):
                    guard = smoke.MediaGuard.open(policy)
                    try:
                        with self.assertRaisesRegex(smoke.SmokeError, "^media transaction changed$"):
                            guard.validate()
                    finally:
                        guard.close()

            with mock.patch.object(smoke, "observe_mount", return_value=initial):
                guard = smoke.MediaGuard.open(policy)
                try:
                    old = leaf.with_name("old")
                    leaf.rename(old)
                    leaf.mkdir()
                    with self.assertRaisesRegex(smoke.SmokeError, "^media transaction changed$"):
                        guard.validate()
                finally:
                    guard.close()

    def test_writable_bulk_mount_requires_uid_gid_and_non_world_writable_mode(self):
        smoke = load_driver()
        with tempfile.TemporaryDirectory() as directory:
            leaf = Path(directory) / "media"
            leaf.mkdir(mode=0o750)
            observation = smoke.MountObservation(str(leaf), "tmpfs", "tmpfs", ("rw",), 61)
            valid = smoke.MediaPolicy(
                leaf, "tmpfs", "tmpfs", read_only=False, expected_host_access="rw",
                expected_uid=os.getuid(), expected_gid=os.getgid(),
            )
            with mock.patch.object(smoke, "observe_mount", return_value=observation):
                guard = smoke.MediaGuard.open(valid)
                guard.close()

            for policy, mode in (
                (replace(valid, expected_uid=os.getuid() + 1), 0o750),
                (replace(valid, expected_gid=os.getgid() + 1), 0o750),
                (valid, 0o757),
            ):
                leaf.chmod(mode)
                with self.subTest(policy=policy, mode=oct(mode)), mock.patch.object(
                    smoke, "observe_mount", return_value=observation,
                ), self.assertRaisesRegex(smoke.SmokeError, "^media preflight refused$"):
                    smoke.MediaGuard.open(policy)

    def test_every_compose_create_boundary_revalidates_before_and_after(self):
        smoke = load_driver()
        isolation = smoke.Isolation("wildstone-abs-smoke-0123456789abcdef")
        cleanup = smoke.Cleanup(isolation)
        boundary = mock.Mock()
        boundary.check.side_effect = smoke.SmokeError("media transaction changed")
        with mock.patch.object(smoke, "resource_identity", return_value=None), mock.patch.object(smoke, "run") as runner:
            with self.assertRaisesRegex(smoke.SmokeError, "^media transaction changed$"):
                smoke.compose_recreate(Path("/fixture"), isolation, cleanup, boundary, "upgrade")
        boundary.check.assert_called_once_with("upgrade", "before")
        self.assertFalse(any(call.args and call.args[0][:2] == ("docker", "compose") for call in runner.call_args_list))

        identity = "a" * 64
        cleanup.remember("container", isolation.container, identity)
        boundary.reset_mock()
        boundary.check.side_effect = smoke.SmokeError("media transaction changed")
        with mock.patch.object(smoke, "resource_identity", return_value=(identity, isolation.token)), mock.patch.object(smoke, "run") as runner:
            with self.assertRaisesRegex(smoke.SmokeError, "^media transaction changed$"):
                smoke.compose_idempotent_up(Path("/fixture"), isolation, cleanup, boundary, "rerun")
        boundary.check.assert_called_once_with("rerun", "before")
        self.assertFalse(any(call.args and call.args[0][:2] == ("docker", "compose") for call in runner.call_args_list))

    def test_each_named_create_boundary_refuses_path_or_mount_change_before_compose(self):
        smoke = load_driver()
        isolation = smoke.Isolation("wildstone-abs-smoke-0123456789abcdef")
        for action in sorted(smoke.CREATE_ACTIONS):
            for mutation in ("replace-directory", "change-mount-options"):
                with self.subTest(action=action, mutation=mutation), tempfile.TemporaryDirectory() as directory:
                    leaf = Path(directory) / "media"
                    leaf.mkdir()
                    policy = smoke.MediaPolicy(leaf, "tmpfs", "tmpfs")
                    initial = smoke.MountObservation(str(leaf), "tmpfs", "tmpfs", ("rw",), 51)
                    changed = smoke.MountObservation(str(leaf), "tmpfs", "tmpfs", ("ro",), 52)
                    observations = [initial, initial, changed] if mutation == "change-mount-options" else None
                    patcher = mock.patch.object(
                        smoke, "observe_mount", side_effect=observations
                    ) if observations is not None else mock.patch.object(smoke, "observe_mount", return_value=initial)
                    with patcher:
                        guard = smoke.MediaGuard.open(policy)
                        try:
                            def mutate(_action, phase):
                                if mutation == "replace-directory" and phase == "before":
                                    leaf.rename(leaf.with_name("old"))
                                    leaf.mkdir()
                            boundary = smoke.CreateBoundary((guard,), hook=mutate)
                            with mock.patch.object(smoke, "resource_identity", return_value=None), mock.patch.object(smoke, "run") as runner:
                                with self.assertRaisesRegex(smoke.SmokeError, "^media transaction changed$"):
                                    smoke.compose_recreate(Path("/fixture"), isolation, smoke.Cleanup(isolation), boundary, action)
                            self.assertFalse(any(
                                call.args and call.args[0][:2] == ("docker", "compose")
                                for call in runner.call_args_list
                            ))
                        finally:
                            guard.close()

    def test_post_create_media_change_is_failure_with_event_proven_cleanup(self):
        smoke = load_driver()
        isolation = smoke.Isolation("wildstone-abs-smoke-0123456789abcdef")
        cleanup = smoke.Cleanup(isolation)
        identity = "f" * 64
        boundary = mock.Mock()
        boundary.check.side_effect = [None, smoke.SmokeError("media transaction changed")]
        with mock.patch.object(smoke, "run", return_value=smoke.CommandResult(0, b"", b"")), mock.patch.object(
            smoke, "resource_identity", return_value=(identity, isolation.token)
        ), mock.patch.object(smoke, "_created_resource_events", return_value=(identity,)):
            with self.assertRaisesRegex(smoke.SmokeError, "^media transaction changed$"):
                smoke.compose_recreate(Path("/fixture"), isolation, cleanup, boundary, "recreate")
        self.assertEqual(
            boundary.check.call_args_list,
            [mock.call("recreate", "before"), mock.call("recreate", "after")],
        )
        self.assertEqual(cleanup.retained, [("container", isolation.container, identity)])

    def test_progress_evidence_accepts_only_finite_builtin_number_near_half(self):
        smoke = load_driver()
        for value in (0.5, 1 / 2):
            self.assertEqual(smoke.validate_progress(value), 0.5)
        hostile = (True, False, "0.5", float("nan"), float("inf"), float("-inf"), -0.1, 1.1, 0.47, 0.53)
        for value in hostile:
            with self.subTest(value=value):
                with self.assertRaisesRegex(smoke.SmokeError, "^persisted progress read-back refused$"):
                    smoke.validate_progress(value)

        class HostileFloat(float):
            pass
        with self.assertRaisesRegex(smoke.SmokeError, "^persisted progress read-back refused$"):
            smoke.validate_progress(HostileFloat(0.5))

    def test_user_evidence_is_observed_or_authentication_only(self):
        smoke = load_driver()
        users = {"users": [{"id": "one"}, {"id": "two"}]}
        with mock.patch.object(smoke, "http_request", return_value=(200, json.dumps(users).encode())):
            self.assertEqual(smoke.observe_user_evidence(1234, "token"), {"users": 2, "authentication_verified": True})
        with mock.patch.object(smoke, "http_request", return_value=(404, b"")):
            self.assertEqual(smoke.observe_user_evidence(1234, "token"), {"authentication_verified": True})
        for hostile in ({"users": "1"}, {"users": [True]}, {"users": [{}, {}]}, []):
            with self.subTest(hostile=hostile), mock.patch.object(
                smoke, "http_request", return_value=(200, json.dumps(hostile).encode())
            ):
                with self.assertRaises(smoke.SmokeError):
                    smoke.observe_user_evidence(1234, "token")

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
        self.assertEqual(first.mount_helper, first.token + "-mount-helper")
        self.assertEqual(first.owner_label, smoke.OWNER_LABEL + "=" + first.token)

    def test_preflight_refuses_missing_and_ordinary_before_docker(self):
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
            with self.assertRaisesRegex(smoke.SmokeError, "^Compose recreate failed$"):
                smoke.compose_recreate(Path("/fixture"), isolation, cleanup, mock.Mock(), "recreate")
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

    def test_successful_recreate_checks_mounts_around_create_and_start(self):
        smoke = load_driver()
        isolation = smoke.Isolation("wildstone-abs-smoke-0123456789abcdef")
        cleanup = smoke.Cleanup(isolation)
        identity = "9" * 64
        boundary = mock.Mock()
        with mock.patch.object(smoke, "run", return_value=smoke.CommandResult(0, b"", b"")), mock.patch.object(
            smoke, "resource_identity", return_value=(identity, isolation.token)
        ):
            smoke.compose_recreate(Path("/fixture"), isolation, cleanup, boundary, "upgrade")
        self.assertEqual(boundary.check.call_args_list, [
            mock.call("upgrade", "before"), mock.call("upgrade", "after"),
            mock.call("upgrade", "before-start"), mock.call("upgrade", "after-start"),
        ])
        self.assertEqual(cleanup.retained, [("container", isolation.container, identity)])

    def test_failed_mount_helper_create_retains_only_event_proven_identity(self):
        smoke = load_driver()
        isolation = smoke.Isolation("wildstone-abs-smoke-0123456789abcdef")
        cleanup = smoke.Cleanup(isolation)
        identity = "8" * 64
        with tempfile.TemporaryDirectory(prefix=isolation.token + "-", dir="/dev/shm") as directory, mock.patch.object(
            smoke, "run", side_effect=smoke.SmokeError("create failed")
        ), mock.patch.object(smoke, "_created_resource_events", return_value=(identity,)), mock.patch.object(
            smoke, "resource_identity", return_value=(identity, isolation.token)
        ):
            with self.assertRaisesRegex(smoke.SmokeError, "^create failed$"):
                smoke.create_media_aliases(Path(directory), isolation, cleanup)
        self.assertEqual(cleanup.retained, [("container", isolation.mount_helper, identity)])

    def test_mount_helper_binds_only_fixture_directories_not_shared_memory_root(self):
        smoke = load_driver()
        isolation = smoke.Isolation("wildstone-abs-smoke-0123456789abcdef")
        cleanup = smoke.Cleanup(isolation)
        identity = "7" * 64
        calls = []
        def command(argv, **_kwargs):
            calls.append(tuple(argv))
            output = (identity + "\n").encode() if argv[:2] == ("docker", "create") else b""
            return smoke.CommandResult(0, output, b"")
        with tempfile.TemporaryDirectory(prefix=isolation.token + "-", dir="/dev/shm") as directory:
            root = Path(directory)
            source_names = ("audiobooks", "podcasts", "audiobook-archive", "podcast-archive")
            for name in source_names:
                (root / name).mkdir()
            opened = tuple(mock.Mock() for _ in source_names)
            for guard, mount_id in zip(opened, (71, 72, 73, 74), strict=True):
                guard.mount.mount_id = mount_id
            expected_guards = opened
            with mock.patch.object(smoke, "run", side_effect=command), mock.patch.object(
                smoke, "resource_identity", return_value=(identity, isolation.token)
            ), mock.patch.object(smoke, "_read_mount_record", side_effect=(71, 72, 73, 74)), mock.patch.object(
                smoke.MediaGuard, "open", side_effect=opened
            ):
                returned = smoke.create_media_aliases(root, isolation, cleanup)
            self.assertEqual(returned, expected_guards)
            binds = [call for call in calls if "wildstone-mount" in call]
            self.assertEqual([call[call.index("wildstone-mount") + 2] for call in binds], [
                *(str(root / name) for name in source_names),
            ])
            self.assertNotIn("/dev/shm", [call[call.index("wildstone-mount") + 2] for call in binds])

    def test_alias_cleanup_refuses_foreign_mount_replacement_without_unmount(self):
        smoke = load_driver()
        isolation = smoke.Isolation("wildstone-abs-smoke-0123456789abcdef")
        cleanup = smoke.Cleanup(isolation)
        identity = "6" * 64
        cleanup.remember("container", isolation.mount_helper, identity)
        with tempfile.TemporaryDirectory(prefix=isolation.token + "-", dir="/dev/shm") as directory:
            root = Path(directory)
            guards = tuple(mock.Mock() for _ in range(4))
            for guard, name in zip(guards, ("audiobooks-mount", "podcasts-mount", "audiobook-archive-mount", "podcast-archive-mount"), strict=True):
                guard.policy.path = root / name
            guards[1].validate.side_effect = smoke.SmokeError("media transaction changed")
            calls = []
            with mock.patch.object(smoke, "resource_identity", return_value=(identity, isolation.token)), mock.patch.object(
                smoke, "run", side_effect=lambda argv, **kwargs: calls.append(tuple(argv)) or smoke.CommandResult(0, b"", b"")
            ):
                with self.assertRaisesRegex(smoke.SmokeError, "^media transaction changed$"):
                    smoke.unmount_media_aliases(root, isolation, cleanup, guards)
            self.assertFalse(any("umount" in call for call in calls))

    def test_lost_bind_response_recovers_exact_guard_before_cleanup(self):
        smoke = load_driver()
        isolation = smoke.Isolation("wildstone-abs-smoke-0123456789abcdef")
        cleanup = smoke.Cleanup(isolation)
        guard = mock.Mock()
        guard.mount.mount_id = 77
        failure = smoke.SmokeError("bounded subprocess timed out")
        with mock.patch.object(smoke, "run", side_effect=failure), mock.patch.object(
            smoke, "_write_mount_intent"
        ), mock.patch.object(smoke, "_stop_mount_exec"
        ) as stop, mock.patch.object(smoke, "_exact_mount_target", return_value=True
        ), mock.patch.object(smoke, "_read_mount_record", return_value=77
        ), mock.patch.object(smoke, "_recover_alias_guard", return_value=guard), mock.patch.object(
            smoke, "_unmount_retained_mount"
        ) as unmount:
            with self.assertRaisesRegex(smoke.SmokeError, "^bounded subprocess timed out$"):
                smoke._mount_media_alias(
                    Path("/dev/shm/source"), Path("/dev/shm/alias"), "tmpfs[/source]", isolation, cleanup,
                    read_only=True,
                )
        guard.close.assert_called_once_with()
        stop.assert_called_once_with(isolation, cleanup)
        unmount.assert_called_once_with(isolation, cleanup, guard)

    def test_pending_intent_never_adopts_or_unmounts_foreign_mount(self):
        smoke = load_driver()
        isolation = smoke.Isolation("wildstone-abs-smoke-0123456789abcdef")
        cleanup = smoke.Cleanup(isolation)
        foreign = mock.Mock()
        failure = smoke.SmokeError("bounded subprocess timed out")
        with mock.patch.object(smoke, "run", side_effect=failure), mock.patch.object(
            smoke, "_write_mount_intent"
        ), mock.patch.object(smoke, "_stop_mount_exec") as stop, mock.patch.object(
            smoke, "_exact_mount_target", return_value=True
        ), mock.patch.object(smoke, "_read_mount_record", return_value=None), mock.patch.object(
            smoke, "_recover_alias_guard", return_value=foreign
        ), mock.patch.object(smoke, "_unmount_retained_mount") as unmount:
            with self.assertRaisesRegex(smoke.SmokeError, "^media alias recovery refused$"):
                smoke._mount_media_alias(
                    Path("/dev/shm/source"), Path("/dev/shm/alias"), "tmpfs[/source]", isolation, cleanup,
                    read_only=True,
                )
        stop.assert_called_once_with(isolation, cleanup)
        foreign.close.assert_called_once_with()
        unmount.assert_not_called()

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



    def test_multipart_upload_is_bounded_and_rejects_unsafe_names(self):
        smoke = load_driver()
        response = mock.Mock(status=200)
        response.read.return_value = b"{}"
        connection = mock.Mock()
        connection.getresponse.return_value = response
        with tempfile.TemporaryDirectory() as directory:
            fixture = Path(directory) / "fixture.mp3"
            fixture.write_bytes(b"audio-fixture")
            with mock.patch.object(smoke.http.client, "HTTPConnection", return_value=connection):
                status, body = smoke.multipart_request(
                    12345, "/api/upload", "opaque-token",
                    fields=(("title", "Qualification Book"), ("library", "lib_123")),
                    file_field="0", filename="fixture.mp3", file_path=fixture,
                )
            self.assertEqual((status, body), (200, b"{}"))
            request = connection.request.call_args
            self.assertEqual(request.args[:2], ("POST", "/api/upload"))
            self.assertIn(b'name="0"; filename="fixture.mp3"', request.kwargs["body"])
            self.assertIn(b"audio-fixture", request.kwargs["body"])
            self.assertEqual(request.kwargs["headers"]["Authorization"], "Bearer opaque-token")
            with self.assertRaisesRegex(smoke.SmokeError, "^multipart request refused$"):
                smoke.multipart_request(
                    12345, "/api/upload", "opaque-token", fields=(), file_field="0",
                    filename="../fixture.mp3", file_path=fixture,
                )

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
