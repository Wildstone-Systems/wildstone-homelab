"""Behavior tests for bootstrap SOPS/age secret custody."""

from __future__ import annotations

import base64
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from bootstrap.secret_custody import (
    Layout,
    SopsRunner,
    initialize_repository,
    main,
    project_document,
    seal_document,
    verify_repository,
)


def test_identity(label: str = "test") -> str:
    return "-".join(("AGE", "SECRET", "KEY", label.upper()))


def test_recipient(label: str = "host") -> str:
    return "".join(("age1", label, "recipient"))


class FakeRunner:
    def __init__(self) -> None:
        self.identity = test_identity()
        self.recipient = test_recipient()
        self.generate_count = 0
        self.decrypt_count = 0

    def generate_identity(self) -> tuple[str, str]:
        self.generate_count += 1
        return self.identity, self.recipient

    def recipient_for_identity(self, identity: str) -> str:
        if identity.strip() != self.identity:
            raise ValueError("wrong identity")
        return self.recipient

    def encrypt(self, plaintext: bytes, recipient: str) -> bytes:
        return json.dumps(
            {
                "ciphertext": base64.b64encode(plaintext).decode("ascii"),
                "sops": {"age": [{"recipient": recipient}]},
            },
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")

    def decrypt(self, ciphertext: bytes, identity_path: Path) -> bytes:
        self.decrypt_count += 1
        if identity_path.read_text(encoding="utf-8").strip() != self.identity:
            raise ValueError("wrong identity")
        envelope = json.loads(ciphertext)
        return base64.b64decode(envelope["ciphertext"], validate=True)


class SecretCustodyTests(unittest.TestCase):
    def _sealed_layout(
        self, root: Path
    ) -> tuple[Layout, FakeRunner]:
        layout = Layout(root / "repo", root / "custody" / "age.key", root / "run")
        runner = FakeRunner()
        initialize_repository(layout, runner)
        plaintext = json.dumps({
            "schema_version": 1,
            "files": [{"path": "app/token", "content": "small"}],
        }).encode()
        seal_document(layout, runner, "foundation", plaintext)
        return layout, runner

    def test_sops_runner_uses_fixed_encrypt_operation_and_redacts_failure(self) -> None:
        recipient = test_recipient()
        completed = __import__("subprocess").CompletedProcess(
            args=(), returncode=1, stdout=b"", stderr=b"tiny-value"
        )
        with mock.patch("bootstrap.secret_custody.subprocess.run", return_value=completed) as run:
            with self.assertRaisesRegex(RuntimeError, "encrypt failed") as caught:
                SopsRunner().encrypt(b'{"small":"tiny-value"}', recipient)

        self.assertNotIn("tiny-value", str(caught.exception))
        call = run.call_args
        self.assertEqual(
            call.args[0],
            (
                "sops", "--encrypt", "--age", recipient,
                "--input-type", "json", "--output-type", "json", "/dev/stdin",
            ),
        )
        self.assertEqual(call.kwargs["env"], {
            "HOME": "/nonexistent", "LANG": "C", "LC_ALL": "C", "PATH": "/usr/local/bin:/usr/bin:/bin"
        })
        self.assertEqual(call.kwargs["input"], b'{"small":"tiny-value"}')

    def test_initialize_generates_secure_identity_and_local_repository(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            layout = Layout(root / "repo", root / "custody" / "age.key", root / "run")

            report = initialize_repository(layout, FakeRunner())

            self.assertEqual(report.status, "ok")
            self.assertTrue((layout.repo / ".git").is_dir())
            self.assertEqual(
                layout.identity.read_text(encoding="utf-8"), test_identity() + "\n"
            )
            self.assertEqual(os.stat(layout.identity.parent).st_mode & 0o777, 0o700)
            self.assertEqual(os.stat(layout.identity).st_mode & 0o777, 0o600)
            self.assertNotIn(test_identity(), json.dumps(report.to_dict()))

    def test_initialize_refuses_identity_ancestor_symlink_without_touching_target(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            outside = root / "outside"
            outside.mkdir()
            marker = outside / "marker"
            marker.write_text("unchanged", encoding="utf-8")
            linked = root / "linked"
            linked.symlink_to(outside, target_is_directory=True)
            layout = Layout(root / "repo", linked / "custody" / "age.key", root / "run")

            with self.assertRaises(ValueError):
                initialize_repository(layout, FakeRunner())

            self.assertEqual(marker.read_text(encoding="utf-8"), "unchanged")
            self.assertEqual(sorted(path.name for path in outside.iterdir()), ["marker"])

    def test_initialize_refuses_repository_ancestor_symlink_without_touching_target(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            outside = root / "outside"
            outside.mkdir()
            marker = outside / "marker"
            marker.write_text("unchanged", encoding="utf-8")
            linked = root / "linked"
            linked.symlink_to(outside, target_is_directory=True)
            layout = Layout(linked / "repo", root / "custody" / "age.key", root / "run")

            with self.assertRaises(ValueError):
                initialize_repository(layout, FakeRunner())

            self.assertEqual(marker.read_text(encoding="utf-8"), "unchanged")
            self.assertEqual(sorted(path.name for path in outside.iterdir()), ["marker"])
            self.assertFalse(layout.identity.exists())

    def test_initialize_refuses_symlinked_secrets_before_creating_identity(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository = root / "repo"
            repository.mkdir()
            outside = root / "outside"
            outside.mkdir()
            marker = outside / "marker"
            marker.write_text("unchanged", encoding="utf-8")
            (repository / "secrets").symlink_to(outside, target_is_directory=True)
            layout = Layout(repository, root / "custody" / "age.key", root / "run")

            with self.assertRaises((OSError, ValueError)):
                initialize_repository(layout, FakeRunner())

            self.assertFalse(layout.identity.exists())
            self.assertEqual(marker.read_text(encoding="utf-8"), "unchanged")
            self.assertEqual(sorted(path.name for path in outside.iterdir()), ["marker"])

    def test_initialize_refuses_identity_inside_repository(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            layout = Layout(root / "repo", root / "repo" / "age.key", root / "run")

            with self.assertRaisesRegex(ValueError, "outside repository"):
                initialize_repository(layout, FakeRunner())

            self.assertFalse(layout.identity.exists())

    def test_initialize_refuses_malformed_recipient_without_writing_policy(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            layout = Layout(root / "repo", root / "key", root / "run")
            runner = FakeRunner()
            runner.recipient = test_recipient() + "\nextra: value"

            with self.assertRaisesRegex(ValueError, "recipient"):
                initialize_repository(layout, runner)

            self.assertFalse((layout.repo / ".sops.yaml").exists())

    def test_initialize_rerun_preserves_existing_identity(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            layout = Layout(root / "repo", root / "custody" / "age.key", root / "run")
            runner = FakeRunner()
            initialize_repository(layout, runner)
            before = layout.identity.stat().st_ino

            report = initialize_repository(layout, runner)

            self.assertEqual(report.status, "ok")
            self.assertEqual(runner.generate_count, 1)
            self.assertEqual(layout.identity.stat().st_ino, before)
            self.assertEqual(
                layout.identity.read_text(encoding="utf-8"), test_identity() + "\n"
            )

    def test_initialize_refuses_a_different_import_over_existing_identity(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            layout = Layout(root / "repo", root / "custody" / "age.key", root / "run")
            runner = FakeRunner()
            initialize_repository(layout, runner, imported_identity=test_identity())

            with self.assertRaisesRegex(ValueError, "different identity"):
                initialize_repository(
                    layout, runner, imported_identity=test_identity("other")
                )

            self.assertEqual(
                layout.identity.read_text(encoding="utf-8"), test_identity() + "\n"
            )

    def test_initialize_refuses_insecure_existing_identity_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            layout = Layout(root / "repo", root / "custody" / "age.key", root / "run")
            runner = FakeRunner()
            initialize_repository(layout, runner)
            os.chmod(layout.identity, 0o644)

            with self.assertRaisesRegex(ValueError, "permissions"):
                initialize_repository(layout, runner)

            self.assertEqual(os.stat(layout.identity).st_mode & 0o777, 0o644)

    def test_initialize_creates_deterministic_sops_rule_without_placeholder_files(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            layout = Layout(root / "repo", root / "custody" / "age.key", root / "run")

            runner = FakeRunner()
            initialize_repository(layout, runner)

            self.assertEqual(
                sorted(path.name for path in layout.repo.iterdir()),
                [".git", ".sops.yaml", "secrets"],
            )
            self.assertEqual(list((layout.repo / "secrets").iterdir()), [])
            self.assertEqual(
                (layout.repo / ".sops.yaml").read_text(encoding="utf-8"),
                "creation_rules:\n  - path_regex: ^secrets/.*[.]sops[.]json$\n"
                f"    age: {runner.recipient}\n",
            )

    def test_seal_writes_only_encrypted_document_for_host_recipient(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            layout = Layout(root / "repo", root / "custody" / "age.key", root / "run")
            runner = FakeRunner()
            initialize_repository(layout, runner)
            plaintext = json.dumps(
                {
                    "schema_version": 1,
                    "files": [{"path": "app/token", "content": "tiny-value"}],
                }
            ).encode("utf-8")

            report = seal_document(layout, runner, "foundation", plaintext)

            sealed = (layout.repo / "secrets" / "foundation.sops.json").read_bytes()
            self.assertNotIn(b"tiny-value", sealed)
            self.assertEqual(report.to_dict(), {
                "files": ["secrets/foundation.sops.json"],
                "operation": "seal",
                "status": "ok",
            })

    def test_seal_refuses_symlinked_secrets_directory_without_touching_target(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            layout = Layout(root / "repo", root / "custody" / "age.key", root / "run")
            runner = FakeRunner()
            initialize_repository(layout, runner)
            (layout.repo / "secrets").rmdir()
            outside = root / "outside"
            outside.mkdir()
            marker = outside / "marker"
            marker.write_text("unchanged", encoding="utf-8")
            (layout.repo / "secrets").symlink_to(outside, target_is_directory=True)
            plaintext = json.dumps({
                "schema_version": 1,
                "files": [{"path": "app/token", "content": "small"}],
            }).encode()

            with self.assertRaises(ValueError):
                seal_document(layout, runner, "foundation", plaintext)

            self.assertEqual(marker.read_text(encoding="utf-8"), "unchanged")
            self.assertEqual(sorted(path.name for path in outside.iterdir()), ["marker"])

    def test_seal_refuses_repository_ancestor_symlink_without_touching_target(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository_root = root / "repository-root"
            layout = Layout(
                repository_root / "repo", root / "custody" / "age.key", root / "run"
            )
            runner = FakeRunner()
            initialize_repository(layout, runner)
            outside = root / "outside"
            repository_root.replace(outside)
            repository_root.symlink_to(outside, target_is_directory=True)
            marker = outside / "marker"
            marker.write_text("unchanged", encoding="utf-8")
            plaintext = json.dumps({
                "schema_version": 1,
                "files": [{"path": "app/token", "content": "small"}],
            }).encode()

            with self.assertRaises(ValueError):
                seal_document(layout, runner, "foundation", plaintext)

            self.assertEqual(marker.read_text(encoding="utf-8"), "unchanged")
            self.assertFalse((outside / "repo" / "secrets" / "foundation.sops.json").exists())

    def test_seal_refuses_unsafe_or_non_exact_file_schema(self) -> None:
        valid_file = {"path": "app/token", "content": "small"}
        invalid_documents = (
            {"schema_version": 1, "files": []},
            {"schema_version": 1, "files": [valid_file], "extra": False},
            {"schema_version": 1, "files": [{**valid_file, "extra": False}]},
            {"schema_version": 1, "files": [{"path": "../token", "content": "small"}]},
            {"schema_version": 1, "files": [{"path": "/token", "content": "small"}]},
            {"schema_version": 1, "files": [valid_file, valid_file]},
            {"schema_version": 1, "files": [{"path": "app/token", "content": 1}]},
            {"schema_version": 1, "files": [{"path": "app/token", "content": ""}]},
        )
        for document in invalid_documents:
            with self.subTest(document=document), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                layout = Layout(root / "repo", root / "key", root / "run")
                runner = FakeRunner()
                initialize_repository(layout, runner)

                with self.assertRaises(ValueError):
                    seal_document(layout, runner, "bad", json.dumps(document).encode())

                self.assertFalse((layout.repo / "secrets" / "bad.sops.json").exists())

    def test_project_creates_secure_generation_and_atomically_selects_it(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            layout = Layout(root / "repo", root / "key", root / "run")
            runner = FakeRunner()
            initialize_repository(layout, runner)
            plaintext = json.dumps({
                "schema_version": 1,
                "files": [
                    {"path": "app/token", "content": "small"},
                    {"path": "app/config", "content": "other"},
                ],
            }).encode()
            seal_document(layout, runner, "foundation", plaintext)

            report = project_document(layout, runner, "foundation")

            current = layout.runtime / "current"
            self.assertTrue(current.is_symlink())
            generation = current.resolve()
            self.assertEqual((generation / "app" / "token").read_text(), "small")
            self.assertEqual(os.stat(generation).st_mode & 0o777, 0o700)
            self.assertEqual(os.stat(generation / "app").st_mode & 0o777, 0o700)
            self.assertEqual(os.stat(generation / "app" / "token").st_mode & 0o777, 0o600)
            self.assertEqual(report.operation, "project")
            self.assertNotIn("small", json.dumps(report.to_dict()))

    def test_project_syncs_generation_and_activation_directories(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            layout = Layout(root / "repo", root / "key", root / "run")
            runner = FakeRunner()
            initialize_repository(layout, runner)
            plaintext = json.dumps({
                "schema_version": 1,
                "files": [{"path": "app/token", "content": "small"}],
            }).encode()
            seal_document(layout, runner, "foundation", plaintext)

            with mock.patch("bootstrap.secret_custody.os.fsync", wraps=os.fsync) as fsync:
                project_document(layout, runner, "foundation")

            self.assertGreaterEqual(fsync.call_count, 4)

    def test_project_checks_host_recipient_before_decryption(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            layout = Layout(root / "repo", root / "key", root / "run")
            runner = FakeRunner()
            initialize_repository(layout, runner)
            plaintext = json.dumps({
                "schema_version": 1,
                "files": [{"path": "app/token", "content": "small"}],
            }).encode()
            seal_document(layout, runner, "foundation", plaintext)
            path = layout.repo / "secrets" / "foundation.sops.json"
            envelope = json.loads(path.read_bytes())
            envelope["sops"]["age"][0]["recipient"] = "age1different"
            path.write_text(json.dumps(envelope), encoding="utf-8")

            with self.assertRaisesRegex(ValueError, "host recipient"):
                project_document(layout, runner, "foundation")

            self.assertEqual(runner.decrypt_count, 0)
            self.assertFalse(layout.runtime.exists())

    def test_project_refuses_unsafe_identity_before_decryption_or_runtime_creation(self) -> None:
        attacks = ("symlink", "non-regular", "unsafe-parent", "wrong-mode", "hardlink")
        for attack in attacks:
            with self.subTest(attack=attack), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                layout, runner = self._sealed_layout(root)
                if attack == "symlink":
                    target = root / "real.key"
                    layout.identity.replace(target)
                    layout.identity.symlink_to(target)
                elif attack == "non-regular":
                    layout.identity.unlink()
                    layout.identity.mkdir()
                elif attack == "unsafe-parent":
                    os.chmod(layout.identity.parent, 0o755)
                elif attack == "wrong-mode":
                    os.chmod(layout.identity, 0o644)
                else:
                    os.link(layout.identity, root / "identity-hardlink")

                with self.assertRaises(ValueError):
                    project_document(layout, runner, "foundation")

                self.assertEqual(runner.decrypt_count, 0)
                self.assertFalse(layout.runtime.exists())

    def test_project_refuses_identity_ancestor_symlink_before_decryption(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            identity_root = root / "identity-root"
            layout = Layout(
                root / "repo", identity_root / "custody" / "age.key", root / "run"
            )
            runner = FakeRunner()
            initialize_repository(layout, runner)
            plaintext = json.dumps({
                "schema_version": 1,
                "files": [{"path": "app/token", "content": "small"}],
            }).encode()
            seal_document(layout, runner, "foundation", plaintext)
            outside = root / "outside"
            identity_root.replace(outside)
            identity_root.symlink_to(outside, target_is_directory=True)
            marker = outside / "marker"
            marker.write_text("unchanged", encoding="utf-8")

            with self.assertRaises(ValueError):
                project_document(layout, runner, "foundation")

            self.assertEqual(runner.decrypt_count, 0)
            self.assertEqual(marker.read_text(encoding="utf-8"), "unchanged")
            self.assertFalse(layout.runtime.exists())

    def test_project_refuses_runtime_inside_repository_before_decryption(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            layout, runner = self._sealed_layout(root)
            unsafe_layout = Layout(
                layout.repo,
                layout.identity,
                layout.repo / "plaintext",
            )

            with self.assertRaisesRegex(ValueError, "outside repository"):
                project_document(unsafe_layout, runner, "foundation")

            self.assertEqual(runner.decrypt_count, 0)
            self.assertFalse(unsafe_layout.runtime.exists())

    def test_project_refuses_runtime_moved_onto_repository_at_open_boundary(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            layout, runner = self._sealed_layout(root)
            original_open_runtime = __import__(
                "bootstrap.secret_custody", fromlist=["_open_or_create_directory"]
            )._open_or_create_directory

            def move_repository_then_open(path: Path, mode: int) -> int:
                layout.repo.replace(layout.runtime)
                return original_open_runtime(path, mode)

            with mock.patch(
                "bootstrap.secret_custody._open_or_create_directory",
                side_effect=move_repository_then_open,
            ):
                with self.assertRaisesRegex(ValueError, "outside repository"):
                    project_document(layout, runner, "foundation")

            self.assertEqual(runner.decrypt_count, 0)
            self.assertFalse((layout.runtime / "generations").exists())

    def test_project_refuses_open_runtime_moved_into_repository_during_decryption(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            layout, runner = self._sealed_layout(root)
            original_decrypt = runner.decrypt
            moved_runtime = layout.repo / "plaintext"

            def move_runtime_then_decrypt(
                ciphertext: bytes,
                identity_path: Path,
            ) -> bytes:
                layout.runtime.replace(moved_runtime)
                return original_decrypt(ciphertext, identity_path)

            runner.decrypt = move_runtime_then_decrypt

            with self.assertRaisesRegex(ValueError, "outside repository"):
                project_document(layout, runner, "foundation")

            self.assertEqual(runner.decrypt_count, 1)
            self.assertFalse((moved_runtime / "generations").exists())

    def test_project_decrypt_failure_closes_boundary_descriptors(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            layout, runner = self._sealed_layout(root)
            runner.decrypt = mock.Mock(side_effect=RuntimeError("decrypt failed"))
            before = len(os.listdir("/proc/self/fd"))

            for _ in range(3):
                with self.assertRaisesRegex(RuntimeError, "decrypt failed"):
                    project_document(layout, runner, "foundation")

            self.assertEqual(len(os.listdir("/proc/self/fd")), before)

    def test_project_refuses_symlinked_runtime_root_without_touching_target(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            layout, runner = self._sealed_layout(root)
            outside = root / "outside"
            outside.mkdir()
            marker = outside / "marker"
            marker.write_text("unchanged", encoding="utf-8")
            layout.runtime.symlink_to(outside, target_is_directory=True)

            with self.assertRaises(ValueError):
                project_document(layout, runner, "foundation")

            self.assertEqual(runner.decrypt_count, 0)
            self.assertEqual(marker.read_text(encoding="utf-8"), "unchanged")
            self.assertEqual(sorted(path.name for path in outside.iterdir()), ["marker"])

    def test_project_refuses_symlinked_runtime_component_without_touching_target(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            layout, runner = self._sealed_layout(root)
            layout.runtime.mkdir(mode=0o700)
            outside = root / "outside"
            outside.mkdir()
            marker = outside / "marker"
            marker.write_text("unchanged", encoding="utf-8")
            (layout.runtime / "generations").symlink_to(outside, target_is_directory=True)

            with self.assertRaises(ValueError):
                project_document(layout, runner, "foundation")

            self.assertEqual(runner.decrypt_count, 0)
            self.assertEqual(marker.read_text(encoding="utf-8"), "unchanged")
            self.assertEqual(sorted(path.name for path in outside.iterdir()), ["marker"])
            self.assertFalse((layout.runtime / "current").exists())

    def test_project_refuses_symlinked_secret_source_before_decryption(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            layout, runner = self._sealed_layout(root)
            source = layout.repo / "secrets" / "foundation.sops.json"
            target = root / "ciphertext"
            source.replace(target)
            source.symlink_to(target)

            with self.assertRaises(ValueError):
                project_document(layout, runner, "foundation")

            self.assertEqual(runner.decrypt_count, 0)
            self.assertFalse(layout.runtime.exists())

    def test_project_refuses_repository_ancestor_symlink_without_reading_outside(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository_root = root / "repository-root"
            layout = Layout(
                repository_root / "repo", root / "custody" / "age.key", root / "run"
            )
            runner = FakeRunner()
            initialize_repository(layout, runner)
            plaintext = json.dumps({
                "schema_version": 1,
                "files": [{"path": "app/token", "content": "small"}],
            }).encode()
            seal_document(layout, runner, "foundation", plaintext)
            outside = root / "outside"
            repository_root.replace(outside)
            repository_root.symlink_to(outside, target_is_directory=True)
            marker = outside / "marker"
            marker.write_text("unchanged", encoding="utf-8")

            with self.assertRaises(ValueError):
                project_document(layout, runner, "foundation")

            self.assertEqual(runner.decrypt_count, 0)
            self.assertEqual(marker.read_text(encoding="utf-8"), "unchanged")
            self.assertFalse(layout.runtime.exists())

    def test_project_switch_failure_preserves_previous_generation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            layout = Layout(root / "repo", root / "key", root / "run")
            runner = FakeRunner()
            initialize_repository(layout, runner)
            first = json.dumps({
                "schema_version": 1,
                "files": [{"path": "app/token", "content": "first"}],
            }).encode()
            seal_document(layout, runner, "foundation", first)
            project_document(layout, runner, "foundation")
            previous = (layout.runtime / "current").resolve()
            before = set((layout.runtime / "generations").iterdir())
            second = json.dumps({
                "schema_version": 1,
                "files": [{"path": "app/token", "content": "second"}],
            }).encode()
            seal_document(layout, runner, "foundation", second)

            with mock.patch("bootstrap.secret_custody.os.replace", side_effect=OSError("stop")):
                with self.assertRaises(OSError):
                    project_document(layout, runner, "foundation")

            self.assertEqual((layout.runtime / "current").resolve(), previous)
            self.assertEqual(set((layout.runtime / "generations").iterdir()), before)
            self.assertEqual(list(layout.runtime.glob(".current-*")), [])
            self.assertEqual((previous / "app" / "token").read_text(), "first")

    def test_project_post_switch_fsync_failure_keeps_active_generation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            layout, runner = self._sealed_layout(root)
            project_document(layout, runner, "foundation")
            before = set((layout.runtime / "generations").iterdir())
            second = json.dumps({
                "schema_version": 1,
                "files": [{"path": "app/token", "content": "second"}],
            }).encode()
            seal_document(layout, runner, "foundation", second)
            runtime_identity = (
                layout.runtime.stat().st_dev,
                layout.runtime.stat().st_ino,
            )
            original_fsync = os.fsync

            def fail_runtime_fsync(descriptor: int) -> None:
                metadata = os.fstat(descriptor)
                if (metadata.st_dev, metadata.st_ino) == runtime_identity:
                    raise OSError("runtime fsync failed")
                original_fsync(descriptor)

            with mock.patch(
                "bootstrap.secret_custody.os.fsync",
                side_effect=fail_runtime_fsync,
            ):
                with self.assertRaisesRegex(OSError, "runtime fsync failed"):
                    project_document(layout, runner, "foundation")

            current = layout.runtime / "current"
            self.assertTrue(current.is_symlink())
            active = current.resolve(strict=True)
            self.assertEqual((active / "app" / "token").read_text(), "second")
            self.assertEqual(
                set((layout.runtime / "generations").iterdir()),
                before | {active},
            )

    def test_project_replace_then_interrupt_keeps_active_generation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            layout, runner = self._sealed_layout(root)
            project_document(layout, runner, "foundation")
            second = json.dumps({
                "schema_version": 1,
                "files": [{"path": "app/token", "content": "second"}],
            }).encode()
            seal_document(layout, runner, "foundation", second)
            original_replace = os.replace

            def replace_then_interrupt(*args: object, **kwargs: object) -> None:
                original_replace(*args, **kwargs)
                raise KeyboardInterrupt("after replace")

            with mock.patch(
                "bootstrap.secret_custody.os.replace",
                side_effect=replace_then_interrupt,
            ):
                with self.assertRaisesRegex(KeyboardInterrupt, "after replace"):
                    project_document(layout, runner, "foundation")

            current = layout.runtime / "current"
            self.assertTrue(current.is_symlink())
            active = current.resolve(strict=True)
            self.assertEqual((active / "app" / "token").read_text(), "second")

    def test_verify_decrypts_and_validates_every_ciphertext(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            layout = Layout(root / "repo", root / "key", root / "run")
            runner = FakeRunner()
            initialize_repository(layout, runner)
            plaintext = json.dumps({
                "schema_version": 1,
                "files": [{"path": "app/token", "content": "small"}],
            }).encode()
            seal_document(layout, runner, "foundation", plaintext)

            report = verify_repository(layout, runner)

            self.assertEqual(runner.decrypt_count, 1)
            self.assertEqual(report.files, ("secrets/foundation.sops.json",))

    def test_verify_refuses_symlinked_secrets_directory_without_reading_target(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            layout, runner = self._sealed_layout(root)
            secrets_directory = layout.repo / "secrets"
            outside = root / "outside"
            secrets_directory.replace(outside)
            secrets_directory.symlink_to(outside, target_is_directory=True)
            marker = outside / "marker"
            marker.write_text("unchanged", encoding="utf-8")

            with self.assertRaises(ValueError):
                verify_repository(layout, runner)

            self.assertEqual(runner.decrypt_count, 0)
            self.assertEqual(marker.read_text(encoding="utf-8"), "unchanged")

    def test_verify_refuses_identity_ancestor_symlink_before_decryption(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            identity_root = root / "identity-root"
            layout = Layout(
                root / "repo", identity_root / "custody" / "age.key", root / "run"
            )
            runner = FakeRunner()
            initialize_repository(layout, runner)
            plaintext = json.dumps({
                "schema_version": 1,
                "files": [{"path": "app/token", "content": "small"}],
            }).encode()
            seal_document(layout, runner, "foundation", plaintext)
            outside = root / "outside"
            identity_root.replace(outside)
            identity_root.symlink_to(outside, target_is_directory=True)
            marker = outside / "marker"
            marker.write_text("unchanged", encoding="utf-8")

            with self.assertRaises(ValueError):
                verify_repository(layout, runner)

            self.assertEqual(runner.decrypt_count, 0)
            self.assertEqual(marker.read_text(encoding="utf-8"), "unchanged")

    def test_verify_refuses_ciphertext_for_a_non_host_recipient(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            layout = Layout(root / "repo", root / "key", root / "run")
            runner = FakeRunner()
            initialize_repository(layout, runner)
            plaintext = json.dumps({
                "schema_version": 1,
                "files": [{"path": "app/token", "content": "small"}],
            }).encode()
            seal_document(layout, runner, "foundation", plaintext)
            path = layout.repo / "secrets" / "foundation.sops.json"
            envelope = json.loads(path.read_bytes())
            envelope["sops"]["age"][0]["recipient"] = "age1different"
            path.write_text(json.dumps(envelope), encoding="utf-8")

            with self.assertRaisesRegex(ValueError, "host recipient"):
                verify_repository(layout, runner)

    def test_cli_seal_reads_stdin_and_emits_one_compact_redacted_report(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            layout = Layout(root / "repo", root / "key", root / "run")
            runner = FakeRunner()
            initialize_repository(layout, runner)
            plaintext = json.dumps({
                "schema_version": 1,
                "files": [{"path": "app/token", "content": "tiny-value"}],
            })
            stdout = io.StringIO()

            status = main(
                [
                    "--repo", str(layout.repo), "--identity", str(layout.identity),
                    "--runtime", str(layout.runtime), "seal", "foundation",
                ],
                runner=runner,
                stdin=io.StringIO(plaintext),
                stdout=stdout,
            )

            self.assertEqual(status, 0)
            self.assertEqual(
                stdout.getvalue(),
                '{"files":["secrets/foundation.sops.json"],"operation":"seal","status":"ok"}\n',
            )
            self.assertNotIn("tiny-value", stdout.getvalue())

    def test_cli_initialize_imports_identity_from_file_without_reporting_it(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            layout = Layout(root / "repo", root / "key", root / "run")
            source = root / "operator-import"
            source.write_text(test_identity() + "\n", encoding="utf-8")
            stdout = io.StringIO()

            status = main(
                [
                    "--repo", str(layout.repo), "--identity", str(layout.identity),
                    "--runtime", str(layout.runtime), "initialize",
                    "--import-identity", str(source),
                ],
                runner=FakeRunner(),
                stdout=stdout,
            )

            self.assertEqual(status, 0)
            self.assertEqual(layout.identity.read_text(encoding="utf-8"), test_identity() + "\n")
            self.assertNotIn(test_identity(), stdout.getvalue())


if __name__ == "__main__":
    unittest.main()
