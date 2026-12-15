"""Behavior tests for independent repository and age recovery."""

from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from catalog.schema import OperationBudget, OperationLimits
from recovery import secret_custody as secret_custody_module
from recovery.backup_evidence import validate_backup_evidence
from recovery.secret_custody import RecoveryRunner, export_custody, restore, snapshot_repository


ROOT = Path(__file__).resolve().parents[2]


def fake_identity(label: str) -> str:
    return "-".join(("fake", "identity", label))


class FakeCryptoRunner:
    def __init__(self) -> None:
        self.encrypted_plaintext: bytes | None = None
        self.encrypted_recipient: str | None = None
        self.decrypted_documents: list[Path] = []
        self.clone_count = 0
        self.deployment_identity = fake_identity("deployment") + "\n"
        self.deployment_recipient = "age1fakedeploymentrecipient"

    def encrypt_custody(self, plaintext: bytes, recipient: str) -> bytes:
        self.encrypted_plaintext = plaintext
        self.encrypted_recipient = recipient
        return b"fake-encrypted:" + base64.b64encode(plaintext)

    def decrypt_custody(self, ciphertext: bytes, recovery_identity: Path) -> bytes:
        if recovery_identity.read_text(encoding="utf-8") != fake_identity("recovery") + "\n":
            raise ValueError("wrong recovery identity")
        return base64.b64decode(ciphertext.removeprefix(b"fake-encrypted:"), validate=True)

    def decrypt_custody_descriptor(self, ciphertext: bytes, recovery_identity_fd: int) -> bytes:
        return self.decrypt_custody(ciphertext, Path(f"/proc/self/fd/{recovery_identity_fd}"))

    def recipient_for_identity(self, identity: bytes) -> str:
        if identity.decode("utf-8") != self.deployment_identity:
            raise ValueError("wrong deployment identity")
        return self.deployment_recipient

    def clone_bundle_descriptor(self, snapshot_fd: int, destination_parent: int, name: str) -> None:
        self.clone_count += 1
        destination = f"/proc/self/fd/{destination_parent}/{name}"
        subprocess.run(
            ("git", "clone", "--quiet", f"/proc/self/fd/{snapshot_fd}", destination),
            check=True,
            pass_fds=(snapshot_fd, destination_parent),
        )

    def clone_bundle(self, snapshot: Path, destination_parent: int, name: str) -> None:
        self.clone_count += 1
        destination = f"/proc/self/fd/{destination_parent}/{name}"
        subprocess.run(
            ("git", "clone", "--quiet", str(snapshot), destination),
            check=True,
            pass_fds=(destination_parent,),
        )

    def decrypt_sops(self, ciphertext: bytes, identity_path: Path) -> bytes:
        if identity_path.read_text(encoding="utf-8") != self.deployment_identity:
            raise ValueError("wrong restored identity")
        self.decrypted_documents.append(identity_path)
        return b"{}"


class RecoveryTests(unittest.TestCase):
    def test_runner_uses_fixed_age_operation_minimal_environment_and_redacts_failure(self) -> None:
        secret = fake_identity("diagnostic")
        with mock.patch(
            "recovery.secret_custody._run_git_process",
            side_effect=RuntimeError(secret),
        ) as run:
            with self.assertRaisesRegex(RuntimeError, "custody encryption failed") as caught:
                RecoveryRunner().encrypt_custody(b"plaintext", "age1fakerecovery")

        self.assertNotIn(secret, str(caught.exception))
        call = run.call_args
        self.assertEqual(call.args[0], ("age", "--encrypt", "--recipient", "age1fakerecovery"))
        self.assertEqual(call.args[1], ())
        self.assertEqual(call.args[2], {
            "HOME": "/nonexistent", "LANG": "C", "LC_ALL": "C",
            "PATH": "/usr/local/bin:/usr/bin:/bin", "GIT_NO_REPLACE_OBJECTS": "1",
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "/bin/false",
        })
        self.assertEqual(call.kwargs["input_bytes"], b"plaintext")

    def test_runner_streams_combined_output_under_shared_budget(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            flood = root / "flood.py"
            flood.write_text("import os\nos.write(2, b'x' * (2 * 1024 * 1024))\n", encoding="utf-8")
            runner = RecoveryRunner(timeout_seconds=2.0, max_output=1)
            limits = OperationLimits(
                elapsed_seconds=2.0, filesystem_entries=1, filesystem_files=1,
                filesystem_bytes=1, validation_objects=1, git_calls=2,
                git_output_bytes=2, subprocesses=1, subprocess_output_bytes=1,
                subprocess_seconds=2.0,
            )
            budget = OperationBudget.start(limits)

            with self.assertRaisesRegex(RuntimeError, "^flood failed$"):
                runner._run("flood", (sys.executable, str(flood)), budget=budget)
            self.assertGreater(budget.subprocess_output_bytes, 0)

    def test_runner_resolves_default_read_at_call_time(self) -> None:
        self.assertIsNone(RecoveryRunner._run.__kwdefaults__["read_chunk"])
        runner = RecoveryRunner(timeout_seconds=2.0, max_output=1024)
        original = secret_custody_module.os.read
        calls = []

        def runtime_read(fd: int, size: int) -> bytes:
            calls.append((fd, size))
            return original(fd, size)

        with mock.patch.object(secret_custody_module.os, "read", runtime_read):
            output = runner._run(
                "runtime read", (sys.executable, "-c", "print('runtime', end='')"),
            )
        self.assertEqual(output, b"runtime")
        self.assertGreater(len(calls), 0)

    def test_runner_retires_fast_leader_descendants_on_success_and_baseexception(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            helper = root / "leader.py"
            helper.write_text(
                """import os, signal, subprocess, sys, time
if sys.argv[1] == 'child':
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    open(sys.argv[2], 'w').write(str(os.getpid()))
    time.sleep(30)
else:
    subprocess.Popen([sys.executable, __file__, 'child', sys.argv[2]],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, close_fds=True)
    while not os.path.exists(sys.argv[2]): time.sleep(0.001)
    os.write(1, b'ok')
""",
                encoding="utf-8",
            )
            for interrupt in (False, True):
                with self.subTest(interrupt=interrupt):
                    pidfile = root / f"child-{interrupt}.pid"
                    runner = RecoveryRunner(timeout_seconds=2.0, max_output=1024)
                    if interrupt:
                        class Fatal(BaseException):
                            pass

                        def read_chunk(fd, size):
                            chunk = os.read(fd, size)
                            if chunk:
                                raise Fatal()
                            return chunk

                        with self.assertRaises(Fatal):
                            runner._run(
                                "leader", (sys.executable, str(helper), "leader", str(pidfile)),
                                read_chunk=read_chunk,
                            )
                    else:
                        self.assertEqual(
                            b"ok", runner._run("leader", (sys.executable, str(helper), "leader", str(pidfile))),
                        )
                    child_pid = int(pidfile.read_text(encoding="utf-8"))
                    for _ in range(100):
                        if not Path(f"/proc/{child_pid}").exists():
                            break
                        time.sleep(0.01)
                    self.assertFalse(Path(f"/proc/{child_pid}").exists())

    def test_runner_enforces_cumulative_subprocess_count_and_deadline(self) -> None:
        runner = RecoveryRunner(timeout_seconds=2.0, max_output=1024)
        budget = OperationBudget.start(OperationLimits(
            elapsed_seconds=2.0, filesystem_entries=1, filesystem_files=1,
            filesystem_bytes=1, validation_objects=1, git_calls=2,
            git_output_bytes=2048, subprocesses=1, subprocess_output_bytes=2048,
            subprocess_seconds=2.0,
        ))
        self.assertEqual(b"ok", runner._run("first", (sys.executable, "-c", "print('ok', end='')"), budget=budget))
        with self.assertRaisesRegex(RuntimeError, "^second failed$"):
            runner._run("second", (sys.executable, "-c", "print('unexpected')"), budget=budget)

    def test_runner_enforces_cumulative_subprocess_time_before_second_command_finishes(self) -> None:
        runner = RecoveryRunner(timeout_seconds=1.0, max_output=1024)
        budget = OperationBudget.start(OperationLimits(
            elapsed_seconds=1.0, filesystem_entries=1, filesystem_files=1,
            filesystem_bytes=1, validation_objects=1, git_calls=3,
            git_output_bytes=2048, subprocesses=2, subprocess_output_bytes=2048,
            subprocess_seconds=0.35,
        ))
        runner._run("first", (sys.executable, "-c", "import time; time.sleep(0.09)"), budget=budget)
        with self.assertRaisesRegex(RuntimeError, "^second failed$"):
            runner._run("second", (sys.executable, "-c", "import time; time.sleep(30)"), budget=budget)

    def _repository(
        self, root: Path, *, with_secrets: bool = False, with_project_evidence: bool = False,
    ) -> Path:
        repository = root / "source"
        subprocess.run(("git", "init", "--quiet", str(repository)), check=True)
        subprocess.run(("git", "-C", str(repository), "config", "user.name", "Test"), check=True)
        subprocess.run(("git", "-C", str(repository), "config", "user.email", "test.invalid@example.invalid"), check=True)
        (repository / "config.txt").write_text("committed\n", encoding="utf-8")
        if with_secrets:
            recipient = "age1fakedeploymentrecipient"
            (repository / ".sops.yaml").write_text(
                "creation_rules:\n  - path_regex: .*[.]sops[.]json$\n    age: " + recipient + "\n",
                encoding="utf-8",
            )
            secrets = repository / "config"
            secrets.mkdir()
            (secrets / "service.sops.json").write_text(json.dumps({
                "data": "fake-ciphertext",
                "sops": {"age": [{"recipient": recipient}]},
            }), encoding="utf-8")
        metadata_bytes = b""
        if with_project_evidence:
            project = repository / "projects" / "example-app"
            project.mkdir(parents=True)
            (project / "compose.yaml").write_text("services:\n  app:\n    image: pinned\n", encoding="utf-8")
            model = {"services": {"app": {
                "image": "docker.io/library/busybox@sha256:" + "d" * 64,
                "expose": ["8080"],
                "volumes": [
                    {"type": "bind", "source": "/srv/wildstone/apps/example-app/config", "target": "/config", "read_only": False, "bind": {"create_host_path": False}},
                    {"type": "bind", "source": "/srv/example-media", "target": "/media", "read_only": True, "bind": {"create_host_path": False}},
                ],
            }}}
            (project / "compose.rendered.json").write_text(
                json.dumps(model, separators=(",", ":"), sort_keys=True) + "\n", encoding="utf-8",
            )
            metadata = json.loads((ROOT / "catalog/fixtures/valid/project-managed.json").read_text(encoding="utf-8"))
            metadata["catalog"] = None
            metadata_bytes = (json.dumps(metadata, separators=(",", ":"), sort_keys=True) + "\n").encode()
            (project / "project.metadata.json").write_bytes(metadata_bytes)
        subprocess.run(("git", "-C", str(repository), "add", "."), check=True)
        subprocess.run(("git", "-C", str(repository), "commit", "--quiet", "-m", "fixture"), check=True)
        if with_project_evidence:
            commit = subprocess.run(
                ("git", "-C", str(repository), "rev-parse", "HEAD"), check=True,
                capture_output=True, text=True,
            ).stdout.strip()
            service_id = "svc_0123456789abcdef0123456789abcdef"
            evidence = {
                "schema_version": 1,
                "service_id": service_id,
                "configuration_commit": commit,
                "observed_at": "2026-12-04T12:34:56Z",
                "backup_artifact_id": "backup-20261204-123456-a1b2c3",
                "restore_result": "verified",
                "metadata_sha256": hashlib.sha256(metadata_bytes).hexdigest(),
            }
            evidence_path = repository / "recovery" / "evidence" / f"{service_id}.json"
            evidence_path.parent.mkdir(parents=True)
            evidence_path.write_text(
                json.dumps(evidence, separators=(",", ":"), sort_keys=True) + "\n", encoding="utf-8",
            )
            os.chmod(evidence_path, 0o600)
            subprocess.run(("git", "-C", str(repository), "add", "."), check=True)
            subprocess.run(("git", "-C", str(repository), "commit", "--quiet", "-m", "evidence"), check=True)
        return repository

    def test_snapshot_binds_verified_inode_across_post_head_mutation_and_replacement(self) -> None:
        for attack in ("overwrite", "mutate-restore", "replace"):
            with self.subTest(attack=attack), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                repository = self._repository(root)
                output = root / "configuration.bundle"
                previous = b"preserve-existing-output"
                output.write_bytes(previous)
                os.chmod(output, 0o600)
                original = secret_custody_module._bundle_file_heads

                def attack_after_heads(bundle_fd, oid_length, budget):
                    heads = original(bundle_fd, oid_length, budget)
                    retained_path = Path(os.readlink(f"/proc/self/fd/{bundle_fd}"))
                    if attack == "replace":
                        attacker = root / "attacker"
                        attacker.write_bytes(b"invalid replacement bytes")
                        os.replace(attacker, retained_path)
                    else:
                        descriptor = os.open(retained_path, os.O_RDWR)
                        try:
                            before = os.pread(descriptor, 4096, 0)
                            os.pwrite(descriptor, b"invalid bytes", 0)
                            if attack == "mutate-restore":
                                os.pwrite(descriptor, before, 0)
                                os.ftruncate(descriptor, len(before))
                        finally:
                            os.close(descriptor)
                    return heads

                with mock.patch.object(
                    secret_custody_module, "_bundle_file_heads", side_effect=attack_after_heads,
                ), self.assertRaisesRegex(ValueError, "^repository bundle separation refused$"):
                    snapshot_repository(repository, output, RecoveryRunner())

                self.assertEqual(previous, output.read_bytes())
                self.assertEqual(list(root.glob(".snapshot-*")), [])

    def test_snapshot_classifies_post_rename_exception_and_restores_prior_output(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository = self._repository(root)
            output = root / "configuration.bundle"
            previous = b"preserve-existing-output"
            output.write_bytes(previous)
            os.chmod(output, 0o600)
            original_replace = secret_custody_module.os.replace
            raised = False

            def replace_then_raise(source, destination, *args, **kwargs):
                nonlocal raised
                result = original_replace(source, destination, *args, **kwargs)
                if destination == output.name and not str(source).startswith(".snapshot-backup-") and not raised:
                    raised = True
                    raise OSError("injected post-rename interruption")
                return result

            with mock.patch.object(secret_custody_module.os, "replace", side_effect=replace_then_raise), self.assertRaisesRegex(
                ValueError, "^repository bundle separation refused$",
            ):
                snapshot_repository(repository, output, RecoveryRunner())
            self.assertEqual(output.read_bytes(), previous)
            self.assertEqual(list(root.glob(".snapshot-*")), [])

    def test_snapshot_restores_prior_output_when_post_rename_directory_fsync_fails(self) -> None:
        for prior in (False, True):
            with self.subTest(prior=prior), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                repository = self._repository(root)
                output = root / "configuration.bundle"
                previous = b"preserve-existing-output"
                if prior:
                    output.write_bytes(previous)
                    os.chmod(output, 0o600)
                original_replace = secret_custody_module.os.replace
                original_fsync = secret_custody_module.os.fsync
                published = False
                failed = False

                def replace(source, destination, *args, **kwargs):
                    nonlocal published
                    result = original_replace(source, destination, *args, **kwargs)
                    if destination == output.name:
                        published = True
                    return result

                def fsync(descriptor):
                    nonlocal failed
                    if published and not failed:
                        failed = True
                        raise OSError("injected directory fsync failure")
                    return original_fsync(descriptor)

                with mock.patch.object(secret_custody_module.os, "replace", side_effect=replace), mock.patch.object(
                    secret_custody_module.os, "fsync", side_effect=fsync,
                ), self.assertRaises(ValueError):
                    snapshot_repository(repository, output, RecoveryRunner())

                if prior:
                    self.assertEqual(previous, output.read_bytes())
                else:
                    self.assertFalse(output.exists())
                self.assertEqual(list(root.glob(".snapshot-*")), [])

    def test_snapshot_preserves_both_artifacts_when_rollback_durability_is_ambiguous(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository = self._repository(root)
            output = root / "configuration.bundle"
            previous = b"preserve-existing-output"
            output.write_bytes(previous)
            os.chmod(output, 0o600)
            original_replace = secret_custody_module.os.replace
            original_fsync = secret_custody_module.os.fsync
            published = False
            rollback = False
            commit_failed = False

            def replace(source, destination, *args, **kwargs):
                nonlocal published, rollback
                result = original_replace(source, destination, *args, **kwargs)
                if destination == output.name:
                    if str(source).startswith(".snapshot-backup-"):
                        rollback = True
                    else:
                        published = True
                return result

            def fsync(descriptor):
                nonlocal commit_failed
                if published and not commit_failed:
                    commit_failed = True
                    raise OSError("injected commit fsync failure")
                if rollback:
                    raise OSError("injected rollback fsync failure")
                return original_fsync(descriptor)

            with mock.patch.object(secret_custody_module.os, "replace", side_effect=replace), mock.patch.object(
                secret_custody_module.os, "fsync", side_effect=fsync,
            ), self.assertRaisesRegex(ValueError, "^repository bundle recovery required$"):
                snapshot_repository(repository, output, RecoveryRunner())

            self.assertEqual(previous, output.read_bytes())
            candidates = list(root.glob(".snapshot-recovery-candidate-*"))
            self.assertEqual(len(candidates), 1)
            subprocess.run(
                ("git", "bundle", "verify", str(candidates[0])),
                check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )

    def test_path_api_rejects_nonexact_noncanonical_and_hostile_values_before_behavior(self) -> None:
        class HostilePath:
            called = False

            def __fspath__(self):
                self.called = True
                raise AssertionError("hostile path behavior executed")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository = self._repository(root)
            output = root / "configuration.bundle"
            hostile = HostilePath()
            invalid = (
                (hostile, output),
                (repository, hostile),
                (str(repository), output),
                (repository, str(output)),
                (Path("relative"), output),
                (repository, root / "alias" / ".." / "configuration.bundle"),
                (repository, root / "bad name.bundle"),
            )
            for repo_value, output_value in invalid:
                with self.subTest(repo=type(repo_value).__name__, output=type(output_value).__name__):
                    with self.assertRaises(ValueError):
                        snapshot_repository(repo_value, output_value, RecoveryRunner())
            self.assertFalse(hostile.called)
            self.assertFalse(output.exists())

    def test_export_and_restore_reject_all_nonexact_paths_before_behavior(self) -> None:
        class HostilePath:
            called = False

            def __fspath__(self):
                self.called = True
                raise AssertionError("hostile path behavior executed")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            identity = root / "identity.key"
            identity.write_text("fixture\n", encoding="utf-8")
            hostile = HostilePath()
            runner = FakeCryptoRunner()
            runner.encrypt_custody = mock.Mock(side_effect=AssertionError("must not encrypt"))
            for identity_value, output_value in (
                (hostile, root / "custody.age"),
                (identity, hostile),
                (str(identity), root / "custody.age"),
                (identity, str(root / "custody.age")),
            ):
                with self.subTest(api="export", value=type(identity_value).__name__):
                    with self.assertRaises(ValueError):
                        export_custody(identity_value, "age1fakerecovery", output_value, runner)
            runner.encrypt_custody.assert_not_called()

            valid = [root / "snapshot.bundle", root / "custody.age", root / "recovery.key", root / "restored"]
            runner.decrypt_custody = mock.Mock(side_effect=AssertionError("must not decrypt"))
            for index in range(4):
                arguments = valid.copy()
                arguments[index] = hostile
                with self.subTest(api="restore", index=index):
                    with self.assertRaises(ValueError):
                        restore(*arguments, runner)
            runner.decrypt_custody.assert_not_called()
            self.assertFalse(hostile.called)

    def test_snapshot_ignores_unrelated_shared_ancestor_namespace_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            runner_root = Path(directory)
            repository = self._repository(runner_root)
            exports = runner_root / "exports"
            exports.mkdir()
            output = exports / "configuration.bundle"
            unrelated = runner_root / "unrelated-runner-work"
            original = secret_custody_module._bundle_file_heads

            def mutate_unrelated_sibling(bundle_fd, oid_length, budget):
                heads = original(bundle_fd, oid_length, budget)
                unrelated.mkdir()
                unrelated.rmdir()
                return heads

            with mock.patch.object(
                secret_custody_module, "_bundle_file_heads", side_effect=mutate_unrelated_sibling,
            ):
                snapshot_repository(repository, output, RecoveryRunner())

            self.assertTrue(output.is_file())

    def test_repository_and_output_exact_tracking_start_at_owned_common_prefix_boundaries(self) -> None:
        cases = (
            (Path("/runner/root/team/repository"), Path("/runner/root/exports"), 3, 3),
            (Path("/runner/root/repository"), Path("/runner/root"), 3, 2),
            (Path("/runner/root"), Path("/runner/root"), 2, 2),
            (Path("/runner/root/repository"), Path("/runner/root/repository/exports"), 3, 4),
        )
        for repository, output_parent, repository_expected, output_expected in cases:
            with self.subTest(repository=repository, output_parent=output_parent):
                self.assertEqual(
                    secret_custody_module._exact_ancestry_from(repository, output_parent),
                    repository_expected,
                )
                self.assertEqual(
                    secret_custody_module._exact_ancestry_from(output_parent, repository),
                    output_expected,
                )

    def test_snapshot_rejects_repository_output_overlap_before_filesystem_behavior(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository = self._repository(root)
            for output in (
                repository,
                root,
                repository / "configuration.bundle",
                repository / "nested" / "configuration.bundle",
            ):
                with self.subTest(output=output), mock.patch.object(
                    secret_custody_module._RetainedDirectoryChain,
                    "open",
                    side_effect=AssertionError("filesystem behavior must not run"),
                ) as open_chain:
                    with self.assertRaisesRegex(ValueError, "^repository bundle separation refused$"):
                        snapshot_repository(repository, output, RecoveryRunner())
                    open_chain.assert_not_called()

    def test_snapshot_refuses_output_first_and_middle_component_move_restore(self) -> None:
        for component in ("first", "middle"):
            with self.subTest(component=component), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                repository = self._repository(root)
                exports = root / "exports"
                nested = exports / "nested"
                output_parent = nested / "publication"
                output_parent.mkdir(parents=True)
                output = output_parent / "configuration.bundle"
                target = exports if component == "first" else nested
                parked = root / f"parked-{component}"
                original = secret_custody_module._bundle_file_heads

                def race(bundle_fd, oid_length, budget):
                    heads = original(bundle_fd, oid_length, budget)
                    target.rename(parked)
                    parked.rename(target)
                    return heads

                with mock.patch.object(
                    secret_custody_module, "_bundle_file_heads", side_effect=race,
                ), self.assertRaisesRegex(ValueError, "^repository bundle separation refused$"):
                    snapshot_repository(repository, output, RecoveryRunner())
                self.assertFalse(output.exists())

    def test_snapshot_refuses_output_only_ancestor_namespace_mutate_restore(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository = self._repository(root)
            exports = root / "exports"
            output_parent = exports / "nested" / "publication"
            output_parent.mkdir(parents=True)
            output = output_parent / "configuration.bundle"
            transient = exports / "transient-sibling"
            original = secret_custody_module._bundle_file_heads

            def race(bundle_fd, oid_length, budget):
                heads = original(bundle_fd, oid_length, budget)
                transient.mkdir()
                transient.rmdir()
                return heads

            with mock.patch.object(
                secret_custody_module, "_bundle_file_heads", side_effect=race,
            ), self.assertRaisesRegex(ValueError, "^repository bundle separation refused$"):
                snapshot_repository(repository, output, RecoveryRunner())
            self.assertFalse(output.exists())

    def test_snapshot_refuses_output_only_ancestor_symlink_and_replacement_restore(self) -> None:
        for attack in ("symlink", "replacement"):
            with self.subTest(attack=attack), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                repository = self._repository(root)
                exports = root / "exports"
                nested = exports / "nested"
                output_parent = nested / "publication"
                output_parent.mkdir(parents=True)
                output = output_parent / "configuration.bundle"
                parked = exports / "parked-nested"
                original = secret_custody_module._bundle_file_heads

                def race(bundle_fd, oid_length, budget):
                    heads = original(bundle_fd, oid_length, budget)
                    nested.rename(parked)
                    if attack == "symlink":
                        nested.symlink_to(parked.name, target_is_directory=True)
                        nested.unlink()
                    else:
                        nested.mkdir()
                        nested.rmdir()
                    parked.rename(nested)
                    return heads

                with mock.patch.object(
                    secret_custody_module, "_bundle_file_heads", side_effect=race,
                ), self.assertRaisesRegex(ValueError, "^repository bundle separation refused$"):
                    snapshot_repository(repository, output, RecoveryRunner())
                self.assertFalse(output.exists())

    def test_snapshot_refuses_concurrent_sibling_create_remove_under_output_only_ancestor(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository = self._repository(root)
            exports = root / "exports"
            nested = exports / "nested"
            output_parent = nested / "publication"
            output_parent.mkdir(parents=True)
            output = output_parent / "configuration.bundle"
            sibling = nested / "concurrent-sibling"
            original = secret_custody_module._bundle_file_heads

            def race(bundle_fd, oid_length, budget):
                heads = original(bundle_fd, oid_length, budget)
                sibling.mkdir()
                sibling.rmdir()
                return heads

            with mock.patch.object(
                secret_custody_module, "_bundle_file_heads", side_effect=race,
            ), self.assertRaisesRegex(ValueError, "^repository bundle separation refused$"):
                snapshot_repository(repository, output, RecoveryRunner())
            self.assertFalse(output.exists())

    def test_snapshot_verifies_bundle_pack_bytes_not_only_heads(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository = self._repository(root)

            class CorruptPackRunner(RecoveryRunner):
                def create_bundle_descriptors(self, repository_fd, git_fd, output_parent_fd, output_name):
                    super().create_bundle_descriptors(repository_fd, git_fd, output_parent_fd, output_name)
                    descriptor = os.open(output_name, os.O_RDWR, dir_fd=output_parent_fd)
                    try:
                        size = os.fstat(descriptor).st_size
                        tail = os.pread(descriptor, 1, size - 1)
                        os.pwrite(descriptor, bytes([tail[0] ^ 0x01]), size - 1)
                    finally:
                        os.close(descriptor)

            output = root / "configuration.bundle"
            with self.assertRaisesRegex(ValueError, "^repository bundle separation refused$"):
                snapshot_repository(repository, output, CorruptPackRunner())
            self.assertFalse(output.exists())

    def test_snapshot_creates_bundle_from_clean_committed_repository(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository = self._repository(root)
            output = root / "exports" / "configuration.bundle"

            snapshot_repository(repository, output, RecoveryRunner())

            self.assertTrue(output.is_file())
            subprocess.run(("git", "bundle", "verify", str(output)), check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            clone = root / "clone"
            subprocess.run(("git", "clone", "--quiet", str(output), str(clone)), check=True)
            self.assertEqual((clone / "config.txt").read_text(encoding="utf-8"), "committed\n")
            self.assertEqual(os.stat(output).st_mode & 0o777, 0o600)

    def test_snapshot_restores_project_metadata_without_application_data(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository = self._repository(root, with_secrets=True, with_project_evidence=True)
            service_id = "svc_0123456789abcdef0123456789abcdef"
            evidence_path = repository / "recovery" / "evidence" / f"{service_id}.json"
            validate_backup_evidence(repository, evidence_path)
            application_data = root / "application-data"
            application_data.mkdir()
            (application_data / "database.db").write_text("private application state\n", encoding="utf-8")
            snapshot = root / "configuration.bundle"
            snapshot_repository(repository, snapshot, RecoveryRunner())
            deployment_identity = root / "deployment.key"
            deployment_identity.write_text(fake_identity("deployment") + "\n", encoding="utf-8")
            custody_export = root / "identity.age"
            runner = FakeCryptoRunner()
            export_custody(deployment_identity, "age1fakerecovery", custody_export, runner)
            recovery_identity = root / "recovery.key"
            recovery_identity.write_text(fake_identity("recovery") + "\n", encoding="utf-8")
            destination = root / "restored"

            restore(snapshot, custody_export, recovery_identity, destination, runner)

            restored = destination / "repository"
            restored_evidence = restored / "recovery" / "evidence" / f"{service_id}.json"
            validated = validate_backup_evidence(restored, restored_evidence)
            self.assertEqual(validated.service_id, service_id)
            self.assertTrue((restored / "projects/example-app/project.metadata.json").is_file())
            self.assertTrue((restored / "config/service.sops.json").is_file())
            forbidden = (
                restored / "application-data", restored / "database", restored / "logs",
                restored / "volumes", restored / "sockets", restored / "backup-payload",
                restored / "run/wildstone/secrets/current",
            )
            self.assertTrue(all(not path.exists() for path in forbidden))
            self.assertEqual((application_data / "database.db").read_text(encoding="utf-8"), "private application state\n")
            self.assertEqual(os.stat(snapshot).st_mode & 0o777, 0o600)

    def test_snapshot_refuses_dirty_or_untracked_repository(self) -> None:
        for change in ("dirty", "untracked"):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                repository = self._repository(root)
                if change == "dirty":
                    (repository / "config.txt").write_text("changed\n", encoding="utf-8")
                else:
                    (repository / "not-committed.txt").write_text("new\n", encoding="utf-8")
                output = root / "configuration.bundle"

                with self.assertRaisesRegex(ValueError, "clean"):
                    snapshot_repository(repository, output, RecoveryRunner())

                self.assertFalse(output.exists())

    def test_snapshot_refuses_dirty_staged_or_untracked_evidence_and_ciphertext(self) -> None:
        for target in ("evidence", "ciphertext"):
            for state in ("dirty", "staged", "untracked"):
                with self.subTest(target=target, state=state), tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    repository = self._repository(root, with_secrets=True, with_project_evidence=True)
                    if target == "evidence":
                        tracked = repository / "recovery/evidence/svc_0123456789abcdef0123456789abcdef.json"
                        untracked = tracked.with_name("svc_abcdefabcdefabcdefabcdefabcdefab.json")
                    else:
                        tracked = repository / "config/service.sops.json"
                        untracked = repository / "config/other.sops.json"
                    if state == "untracked":
                        untracked.write_text("not committed\n", encoding="utf-8")
                    else:
                        tracked.write_text("changed\n", encoding="utf-8")
                        if state == "staged":
                            subprocess.run(("git", "-C", str(repository), "add", os.fspath(tracked.relative_to(repository))), check=True)
                    output = root / "configuration.bundle"

                    with self.assertRaisesRegex(ValueError, "clean"):
                        snapshot_repository(repository, output, RecoveryRunner())

                    self.assertFalse(output.exists())

    def test_snapshot_refuses_forbidden_paths_in_clean_committed_head_without_touching_output(self) -> None:
        forbidden_paths = (
            "application-data/state.bin",
            "backup-payload/archive.bin",
            "databases/app.db",
            "reviewed/app.sqlite-wal",
            "reviewed/app.db-shm",
            "reviewed/app.log.1",
            "state/app.sqlite",
            "logs/app.log",
            "volumes/state.bin",
            "sockets/app.sock",
            "run/wildstone/secrets/current/example-token",
            "private-key.pem",
            "runtime/state.bin",
            "container-data/config.json",
            "LOGS/ordinary.txt",
            "\uff44atabase/archive.bin",
        )
        for relative in forbidden_paths:
            with self.subTest(relative=relative), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                repository = self._repository(root)
                path = repository / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("ordinary fixture bytes\n", encoding="utf-8")
                subprocess.run(("git", "-C", str(repository), "add", "."), check=True)
                subprocess.run(("git", "-C", str(repository), "commit", "--quiet", "-m", "forbidden"), check=True)
                output = root / "configuration.bundle"
                output.write_bytes(b"preserve-existing-output")
                os.chmod(output, 0o600)

                with self.assertRaisesRegex(ValueError, "bundle separation"):
                    snapshot_repository(repository, output, RecoveryRunner())

                self.assertEqual(output.read_bytes(), b"preserve-existing-output")
                self.assertEqual(list(output.parent.glob(".snapshot-*")), [])

    def test_snapshot_refuses_forbidden_deleted_history_and_non_head_refs(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository = self._repository(root)
            forbidden = repository / "database/app.db"
            forbidden.parent.mkdir()
            forbidden.write_text("historical payload\n", encoding="utf-8")
            subprocess.run(("git", "-C", str(repository), "add", "."), check=True)
            subprocess.run(("git", "-C", str(repository), "commit", "--quiet", "-m", "historical forbidden"), check=True)
            forbidden.unlink()
            forbidden.parent.rmdir()
            subprocess.run(("git", "-C", str(repository), "add", "-A"), check=True)
            subprocess.run(("git", "-C", str(repository), "commit", "--quiet", "-m", "delete forbidden"), check=True)
            with self.assertRaisesRegex(ValueError, "bundle separation"):
                snapshot_repository(repository, root / "history.bundle", RecoveryRunner())

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository = self._repository(root)
            primary = subprocess.run(
                ("git", "-C", str(repository), "branch", "--show-current"), check=True,
                capture_output=True, text=True,
            ).stdout.strip()
            subprocess.run(("git", "-C", str(repository), "checkout", "--quiet", "-b", "retained"), check=True)
            forbidden = repository / "logs/retained.log"
            forbidden.parent.mkdir()
            forbidden.write_text("branch payload\n", encoding="utf-8")
            subprocess.run(("git", "-C", str(repository), "add", "."), check=True)
            subprocess.run(("git", "-C", str(repository), "commit", "--quiet", "-m", "retained forbidden"), check=True)
            subprocess.run(("git", "-C", str(repository), "checkout", "--quiet", primary), check=True)
            with self.assertRaisesRegex(ValueError, "bundle separation"):
                snapshot_repository(repository, root / "refs.bundle", RecoveryRunner())

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository = self._repository(root)
            payload = repository / "untracked-name.bin"
            payload.write_bytes(b"directly tagged raw payload")
            blob = subprocess.run(
                ("git", "-C", str(repository), "hash-object", "-w", str(payload)), check=True,
                capture_output=True, text=True,
            ).stdout.strip()
            payload.unlink()
            subprocess.run(("git", "-C", str(repository), "tag", "raw-object", blob), check=True)
            with self.assertRaisesRegex(ValueError, "bundle separation"):
                snapshot_repository(repository, root / "blob-ref.bundle", RecoveryRunner())

    def test_snapshot_refuses_evidence_with_invalid_exact_commit_linkage(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository = self._repository(root, with_project_evidence=True)
            evidence_path = next((repository / "recovery/evidence").glob("*.json"))
            evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
            evidence["metadata_sha256"] = "f" * 64
            evidence_path.write_text(
                json.dumps(evidence, separators=(",", ":"), sort_keys=True) + "\n",
                encoding="utf-8",
            )
            os.chmod(evidence_path, 0o600)
            subprocess.run(("git", "-C", str(repository), "add", "."), check=True)
            subprocess.run(("git", "-C", str(repository), "commit", "--quiet", "-m", "bad linkage"), check=True)

            with self.assertRaisesRegex(ValueError, "^repository bundle separation refused$"):
                snapshot_repository(repository, root / "invalid-evidence.bundle", RecoveryRunner())

    def test_snapshot_pins_repository_across_mutate_and_restore_race(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository = self._repository(root)
            malicious = root / "malicious"
            subprocess.run(("git", "init", "--quiet", str(malicious)), check=True)
            subprocess.run(("git", "-C", str(malicious), "config", "user.name", "Test"), check=True)
            subprocess.run(("git", "-C", str(malicious), "config", "user.email", "test.invalid@example.invalid"), check=True)
            payload = malicious / "database/app.db"
            payload.parent.mkdir()
            payload.write_bytes(b"forbidden application bytes")
            subprocess.run(("git", "-C", str(malicious), "add", "."), check=True)
            subprocess.run(("git", "-C", str(malicious), "commit", "--quiet", "-m", "malicious"), check=True)
            parked = root / "parked"

            class RacingRunner(RecoveryRunner):
                def create_bundle_descriptors(
                    self, repository_fd: int, git_fd: int, output_parent_fd: int, output_name: str,
                ) -> None:
                    repository.rename(parked)
                    malicious.rename(repository)
                    try:
                        super().create_bundle_descriptors(
                            repository_fd, git_fd, output_parent_fd, output_name,
                        )
                    finally:
                        repository.rename(malicious)
                        parked.rename(repository)

            output = root / "snapshot.bundle"
            with self.assertRaisesRegex(ValueError, "^repository bundle separation refused$"):
                snapshot_repository(repository, output, RacingRunner())
            self.assertFalse(output.exists())

    def test_snapshot_refuses_ref_mutate_and_restore_during_bundle_creation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository = self._repository(root)
            commit_a = subprocess.run(
                ("git", "-C", str(repository), "rev-parse", "HEAD"), check=True,
                capture_output=True, text=True,
            ).stdout.strip()
            branch = subprocess.run(
                ("git", "-C", str(repository), "branch", "--show-current"), check=True,
                capture_output=True, text=True,
            ).stdout.strip()
            payload = repository / "database/app.db"
            payload.parent.mkdir()
            payload.write_bytes(b"forbidden race payload")
            subprocess.run(("git", "-C", str(repository), "add", "."), check=True)
            subprocess.run(("git", "-C", str(repository), "commit", "--quiet", "-m", "race payload"), check=True)
            commit_b = subprocess.run(
                ("git", "-C", str(repository), "rev-parse", "HEAD"), check=True,
                capture_output=True, text=True,
            ).stdout.strip()
            subprocess.run(("git", "-C", str(repository), "reset", "--hard", "--quiet", commit_a), check=True)

            class RefRacingRunner(RecoveryRunner):
                def create_bundle_descriptors(
                    self, repository_fd: int, git_fd: int, output_parent_fd: int, output_name: str,
                ) -> None:
                    ref = f"refs/heads/{branch}"
                    subprocess.run(("git", "-C", str(repository), "update-ref", ref, commit_b, commit_a), check=True)
                    try:
                        super().create_bundle_descriptors(
                            repository_fd, git_fd, output_parent_fd, output_name,
                        )
                    finally:
                        subprocess.run(("git", "-C", str(repository), "update-ref", ref, commit_a, commit_b), check=True)

            output = root / "configuration.bundle"
            output.write_bytes(b"preserve-existing-output")
            with self.assertRaisesRegex(ValueError, "^repository bundle separation refused$"):
                snapshot_repository(repository, output, RefRacingRunner())
            self.assertEqual(output.read_bytes(), b"preserve-existing-output")
            self.assertEqual(list(root.glob(".snapshot-*")), [])

    def test_snapshot_scan_ignores_replace_refs_and_rejects_git_object_indirection(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository = self._repository(root)
            forbidden = repository / "database/app.db"
            forbidden.parent.mkdir()
            forbidden.write_text("literal forbidden object\n", encoding="utf-8")
            subprocess.run(("git", "-C", str(repository), "add", "."), check=True)
            subprocess.run(("git", "-C", str(repository), "commit", "--quiet", "-m", "literal A"), check=True)
            commit_a = subprocess.run(
                ("git", "-C", str(repository), "rev-parse", "HEAD"), check=True,
                capture_output=True, text=True,
            ).stdout.strip()
            subprocess.run(("git", "-C", str(repository), "branch", "retained-a", commit_a), check=True)
            forbidden.unlink()
            forbidden.parent.rmdir()
            subprocess.run(("git", "-C", str(repository), "add", "-A"), check=True)
            subprocess.run(("git", "-C", str(repository), "commit", "--quiet", "-m", "clean B"), check=True)
            commit_b = subprocess.run(
                ("git", "-C", str(repository), "rev-parse", "HEAD"), check=True,
                capture_output=True, text=True,
            ).stdout.strip()
            subprocess.run(("git", "-C", str(repository), "replace", commit_a, commit_b), check=True)

            with self.assertRaisesRegex(ValueError, "bundle separation"):
                snapshot_repository(repository, root / "replace.bundle", RecoveryRunner())

        for relative in ("info/grafts", "info/attributes", "shallow", "objects/info/alternates"):
            with self.subTest(relative=relative), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                repository = self._repository(root)
                control = repository / ".git" / relative
                control.parent.mkdir(parents=True, exist_ok=True)
                control.write_text("ambient-object-indirection\n", encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "bundle separation"):
                    snapshot_repository(repository, root / "indirection.bundle", RecoveryRunner())

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository = self._repository(root)
            marker = root / "filter-executed"
            (repository / ".gitattributes").write_text("*.txt filter=hostile\n", encoding="utf-8")
            subprocess.run(
                ("git", "-C", str(repository), "config", "filter.hostile.clean", f"touch {marker}"),
                check=True,
            )
            subprocess.run(("git", "-C", str(repository), "add", ".gitattributes"), check=True)
            subprocess.run(("git", "-C", str(repository), "commit", "--quiet", "-m", "hostile filter"), check=True)
            marker.unlink(missing_ok=True)
            with self.assertRaisesRegex(ValueError, "bundle separation"):
                snapshot_repository(repository, root / "filter.bundle", RecoveryRunner())
            self.assertFalse(marker.exists())

    def test_snapshot_refuses_compound_payload_components_and_filename_stems_current_and_historical(self) -> None:
        forbidden_paths = (
            "applicationData/config.yaml",
            "runtimeState/config.yaml",
            "backupPayload/config.yaml",
            "projectedPlaintext/config.yaml",
            "containerData/config.yaml",
            "privateKey/config.yaml",
            "reviewed/application.data.yaml",
            "reviewed/ApplicationData.yaml",
            "reviewed/runtimeState.json",
            "reviewed/backup_payload.yaml",
            "reviewed/projected-plaintext.txt",
            "reviewed/containerData.json",
            "reviewed/databaseConfig.yaml",
            "reviewed/logArchive.yaml",
            "reviewed/volumeStore.yaml",
            "reviewed/socketCopy.yaml",
            "reviewed/privateKeyExport.yaml",
            "reviewed/\uff43ontainer-data.yaml",
        )
        for relative in forbidden_paths:
            with self.subTest(scope="current", relative=relative), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                repository = self._repository(root)
                path = repository / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(
                    "{}\n" if path.suffix.casefold() == ".json" else "ordinary fixture bytes\n",
                    encoding="utf-8",
                )
                subprocess.run(("git", "-C", str(repository), "add", "."), check=True)
                subprocess.run(("git", "-C", str(repository), "commit", "--quiet", "-m", "compound path"), check=True)
                output = root / "configuration.bundle"
                output.write_bytes(b"preserve-existing-output")
                with self.assertRaisesRegex(ValueError, "^repository bundle separation refused$"):
                    snapshot_repository(repository, output, RecoveryRunner())
                self.assertEqual(output.read_bytes(), b"preserve-existing-output")
                self.assertEqual(list(root.glob(".snapshot-*")), [])

            with self.subTest(scope="historical", relative=relative), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                repository = self._repository(root)
                path = repository / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(
                    "{}\n" if path.suffix.casefold() == ".json" else "historical fixture bytes\n",
                    encoding="utf-8",
                )
                subprocess.run(("git", "-C", str(repository), "add", "."), check=True)
                subprocess.run(
                    ("git", "-C", str(repository), "commit", "--quiet", "-m", "historical compound"),
                    check=True,
                )
                path.unlink()
                path.parent.rmdir()
                subprocess.run(("git", "-C", str(repository), "add", "-A"), check=True)
                subprocess.run(("git", "-C", str(repository), "commit", "--quiet", "-m", "remove compound"), check=True)
                output = root / "historical.bundle"
                with self.assertRaisesRegex(ValueError, "^repository bundle separation refused$"):
                    snapshot_repository(repository, output, RecoveryRunner())
                self.assertFalse(output.exists())
                self.assertEqual(list(root.glob(".snapshot-*")), [])

    def test_snapshot_refuses_forbidden_plaintext_content_in_safe_path(self) -> None:
        contents = (
            "PASSWORD: literal-value\n",
            "-----BEGIN PRIVATE KEY-----\nfixture\n",
            "source: /run/wildstone/secrets/current/example/token\n",
            "dsn: postgresql://fixture-user:literal@database.invalid/app\n",
        )
        for content in contents:
            with self.subTest(content=content.splitlines()[0]), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                repository = self._repository(root)
                config = repository / "reviewed/config.yaml"
                config.parent.mkdir()
                config.write_text(content, encoding="utf-8")
                subprocess.run(("git", "-C", str(repository), "add", "."), check=True)
                subprocess.run(("git", "-C", str(repository), "commit", "--quiet", "-m", "unsafe content"), check=True)
                with self.assertRaisesRegex(ValueError, "bundle separation"):
                    snapshot_repository(repository, root / "content.bundle", RecoveryRunner())

    def test_snapshot_allows_structurally_similar_configuration_names(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository = self._repository(root)
            path = repository / "catalog/dialogue.yaml"
            path.parent.mkdir()
            path.write_text("feature: enabled\n", encoding="utf-8")
            reviewed = repository / "reviewed"
            reviewed.mkdir()
            (reviewed / "metadata.yaml").write_text("kind: configuration\n", encoding="utf-8")
            (reviewed / "candidate-data.yaml").write_text("kind: configuration\n", encoding="utf-8")
            docs = repository / "docs"
            docs.mkdir()
            (docs / "application-data-recovery.md").write_text("identifier-only boundary\n", encoding="utf-8")
            (docs / "database-log-volume-socket.md").write_text("prose only\n", encoding="utf-8")
            subprocess.run(("git", "-C", str(repository), "add", "."), check=True)
            subprocess.run(("git", "-C", str(repository), "commit", "--quiet", "-m", "safe similar"), check=True)
            subprocess.run(("git", "-C", str(repository), "tag", "-a", "-m", "reviewed", "v1"), check=True)
            output = root / "valid.bundle"

            snapshot_repository(repository, output, RecoveryRunner())

            self.assertTrue(output.is_file())

    def test_export_encrypts_bounded_identity_json_without_plaintext_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            identity = root / "deployment.key"
            identity_value = fake_identity("deployment")
            identity.write_text(identity_value + "\n", encoding="utf-8")
            output = root / "exports" / "identity.age"
            runner = FakeCryptoRunner()
            recovery_recipient = "age1fakerecoveryrecipient"

            export_custody(identity, recovery_recipient, output, runner)

            self.assertEqual(runner.encrypted_recipient, recovery_recipient)
            self.assertEqual(
                json.loads(runner.encrypted_plaintext),
                {"schema_version": 1, "identity": identity_value + "\n"},
            )
            self.assertNotIn(identity_value.encode(), output.read_bytes())
            self.assertEqual(os.stat(output).st_mode & 0o777, 0o600)
            self.assertEqual([path.name for path in root.rglob("*") if path.is_file()], ["deployment.key", "identity.age"])

    def test_export_refuses_output_parent_ancestor_symlink_without_touching_target(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            identity = root / "deployment.key"
            identity.write_text(fake_identity("deployment") + "\n", encoding="utf-8")
            outside = root / "outside"
            outside.mkdir()
            marker = outside / "marker"
            marker.write_text("unchanged", encoding="utf-8")
            linked = root / "linked"
            linked.symlink_to(outside, target_is_directory=True)
            runner = FakeCryptoRunner()

            with self.assertRaises(ValueError):
                export_custody(
                    identity,
                    "age1fakerecoveryrecipient",
                    linked / "exports" / "identity.age",
                    runner,
                )

            self.assertIsNone(runner.encrypted_plaintext)
            self.assertEqual(marker.read_text(encoding="utf-8"), "unchanged")
            self.assertEqual(sorted(path.name for path in outside.iterdir()), ["marker"])

    def test_export_refuses_invalid_recovery_recipient_before_encryption(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            identity = root / "deployment.key"
            identity.write_text(fake_identity("deployment") + "\n", encoding="utf-8")
            runner = FakeCryptoRunner()

            with self.assertRaisesRegex(ValueError, "recipient"):
                export_custody(identity, "age1fake\noption", root / "identity.age", runner)

            self.assertIsNone(runner.encrypted_plaintext)
            self.assertFalse((root / "identity.age").exists())

    def test_restore_clones_snapshot_and_restores_verified_identity_securely(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository = self._repository(root, with_secrets=True)
            snapshot = root / "configuration.bundle"
            snapshot_repository(repository, snapshot, RecoveryRunner())
            deployment_identity = root / "deployment.key"
            deployment_identity.write_text(fake_identity("deployment") + "\n", encoding="utf-8")
            custody_export = root / "identity.age"
            runner = FakeCryptoRunner()
            export_custody(deployment_identity, "age1fakerecovery", custody_export, runner)
            recovery_identity = root / "recovery.key"
            recovery_identity.write_text(fake_identity("recovery") + "\n", encoding="utf-8")
            destination = root / "restored"

            restore(snapshot, custody_export, recovery_identity, destination, runner)

            restored_repository = destination / "repository"
            restored_identity = destination / "custody" / "age.key"
            self.assertEqual((restored_repository / "config.txt").read_text(encoding="utf-8"), "committed\n")
            self.assertEqual(restored_identity.read_text(encoding="utf-8"), fake_identity("deployment") + "\n")
            self.assertEqual(os.stat(destination / "custody").st_mode & 0o777, 0o700)
            self.assertEqual(os.stat(restored_identity).st_mode & 0o777, 0o600)
            self.assertEqual(len(runner.decrypted_documents), 1)
            self.assertEqual(runner.decrypted_documents[0].name, "age.key")

    def test_restore_refuses_snapshot_same_inode_mutate_and_restore_before_clone(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository = self._repository(root, with_secrets=True)
            snapshot = root / "configuration.bundle"
            snapshot_repository(repository, snapshot, RecoveryRunner())
            deployment_identity = root / "deployment.key"
            deployment_identity.write_text(fake_identity("deployment") + "\n", encoding="utf-8")
            runner = FakeCryptoRunner()
            custody_export = root / "identity.age"
            export_custody(deployment_identity, "age1fakerecovery", custody_export, runner)
            recovery_identity = root / "recovery.key"
            recovery_identity.write_text(fake_identity("recovery") + "\n", encoding="utf-8")
            original_decrypt = runner.decrypt_custody

            def mutate_restore(ciphertext, identity_path):
                content = snapshot.read_bytes()
                snapshot.write_bytes(b"invalid bundle bytes")
                snapshot.write_bytes(content)
                os.chmod(snapshot, 0o600)
                return original_decrypt(ciphertext, identity_path)

            runner.decrypt_custody = mutate_restore
            with self.assertRaises(ValueError):
                restore(snapshot, custody_export, recovery_identity, root / "restored", runner)
            self.assertEqual(runner.clone_count, 0)
            self.assertFalse((root / "restored").exists())

    def test_restore_refuses_malformed_derived_recipient_before_cloning(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository = self._repository(root)
            snapshot = root / "configuration.bundle"
            snapshot_repository(repository, snapshot, RecoveryRunner())
            deployment_identity = root / "deployment.key"
            deployment_identity.write_text(fake_identity("deployment") + "\n", encoding="utf-8")
            custody_export = root / "identity.age"
            runner = FakeCryptoRunner()
            export_custody(deployment_identity, "age1fakerecovery", custody_export, runner)
            recovery_identity = root / "recovery.key"
            recovery_identity.write_text(fake_identity("recovery") + "\n", encoding="utf-8")
            runner.deployment_recipient = "not-an-age-recipient"
            destination = root / "restored"

            with self.assertRaisesRegex(ValueError, "recipient"):
                restore(snapshot, custody_export, recovery_identity, destination, runner)

            self.assertEqual(runner.clone_count, 0)
            self.assertFalse(destination.exists())

    def test_restore_rejects_non_exact_escrow_schema_before_cloning(self) -> None:
        invalid_documents = (
            {"schema_version": 1, "identity": fake_identity("deployment"), "extra": False},
            {"schema_version": 2, "identity": fake_identity("deployment")},
            {"schema_version": 1, "identity": 1},
        )
        for document in invalid_documents:
            with self.subTest(document=document), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                custody_export = root / "identity.age"
                custody_export.write_bytes(b"fake-encrypted:" + base64.b64encode(json.dumps(document).encode()))
                recovery_identity = root / "recovery.key"
                recovery_identity.write_text(fake_identity("recovery") + "\n", encoding="utf-8")
                runner = FakeCryptoRunner()

                snapshot = root / "unused.bundle"
                snapshot.write_bytes(b"placeholder bundle bytes")
                os.chmod(snapshot, 0o600)
                with self.assertRaises(ValueError):
                    restore(snapshot, custody_export, recovery_identity, root / "restored", runner)

                self.assertEqual(runner.clone_count, 0)
                self.assertFalse((root / "restored").exists())

    def test_restore_verification_failure_leaves_no_partial_destination(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository = self._repository(root, with_secrets=True)
            snapshot = root / "configuration.bundle"
            snapshot_repository(repository, snapshot, RecoveryRunner())
            deployment_identity = root / "deployment.key"
            deployment_identity.write_text(fake_identity("deployment") + "\n", encoding="utf-8")
            custody_export = root / "identity.age"
            runner = FakeCryptoRunner()
            export_custody(deployment_identity, "age1fakerecovery", custody_export, runner)
            recovery_identity = root / "recovery.key"
            recovery_identity.write_text(fake_identity("recovery") + "\n", encoding="utf-8")
            destination = root / "restored"
            destination.mkdir()
            runner.decrypt_sops = mock.Mock(side_effect=RuntimeError("fake secret diagnostic"))

            with self.assertRaisesRegex(RuntimeError, "fake secret diagnostic"):
                restore(snapshot, custody_export, recovery_identity, destination, runner)

            self.assertTrue(destination.is_dir())
            self.assertEqual(list(destination.iterdir()), [])
            self.assertEqual(list(root.glob(".restore-*")), [])

    def test_restore_refuses_non_empty_destination_without_decrypting(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            destination = root / "restored"
            destination.mkdir()
            (destination / "keep").write_text("preserve\n", encoding="utf-8")
            runner = FakeCryptoRunner()
            runner.decrypt_custody = mock.Mock(side_effect=AssertionError("must not decrypt"))

            with self.assertRaisesRegex(ValueError, "empty"):
                restore(root / "snapshot", root / "escrow", root / "recovery.key", destination, runner)

            self.assertEqual((destination / "keep").read_text(encoding="utf-8"), "preserve\n")
            runner.decrypt_custody.assert_not_called()

    def test_restore_refuses_destination_ancestor_symlink_without_touching_target(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            outside = root / "outside"
            outside.mkdir()
            marker = outside / "marker"
            marker.write_text("unchanged", encoding="utf-8")
            linked = root / "linked"
            linked.symlink_to(outside, target_is_directory=True)
            destination = linked / "restored"
            escrow = root / "escrow"
            escrow.write_bytes(b"encrypted")
            runner = FakeCryptoRunner()
            runner.decrypt_custody = mock.Mock(side_effect=AssertionError("must not decrypt"))

            with self.assertRaises(ValueError):
                restore(root / "snapshot", escrow, root / "recovery.key", destination, runner)

            self.assertEqual(marker.read_text(encoding="utf-8"), "unchanged")
            self.assertEqual(sorted(path.name for path in outside.iterdir()), ["marker"])
            runner.decrypt_custody.assert_not_called()

    def test_restore_refuses_symlink_destination_without_decrypting(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            actual = root / "actual"
            actual.mkdir()
            destination = root / "restored"
            destination.symlink_to(actual, target_is_directory=True)
            runner = FakeCryptoRunner()
            runner.decrypt_custody = mock.Mock(side_effect=AssertionError("must not decrypt"))

            with self.assertRaisesRegex(ValueError, "empty"):
                restore(root / "snapshot", root / "escrow", root / "recovery.key", destination, runner)

            self.assertTrue(destination.is_symlink())
            runner.decrypt_custody.assert_not_called()


if __name__ == "__main__":
    unittest.main()
