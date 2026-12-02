"""Behavior tests for independent repository and age recovery."""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from recovery.secret_custody import RecoveryRunner, export_custody, restore, snapshot_repository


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

    def recipient_for_identity(self, identity: bytes) -> str:
        if identity.decode("utf-8") != self.deployment_identity:
            raise ValueError("wrong deployment identity")
        return self.deployment_recipient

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
        completed = subprocess.CompletedProcess(args=(), returncode=1, stdout=b"", stderr=secret.encode())
        with mock.patch("recovery.secret_custody.subprocess.run", return_value=completed) as run:
            with self.assertRaisesRegex(RuntimeError, "custody encryption failed") as caught:
                RecoveryRunner().encrypt_custody(b"plaintext", "age1fakerecovery")

        self.assertNotIn(secret, str(caught.exception))
        call = run.call_args
        self.assertEqual(call.args[0], ("age", "--encrypt", "--recipient", "age1fakerecovery"))
        self.assertEqual(call.kwargs["input"], b"plaintext")
        self.assertEqual(call.kwargs["env"], {"HOME": "/nonexistent", "LANG": "C", "LC_ALL": "C", "PATH": "/usr/local/bin:/usr/bin:/bin"})
        self.assertFalse(call.kwargs["shell"])

    def _repository(self, root: Path, *, with_secrets: bool = False) -> Path:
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
        subprocess.run(("git", "-C", str(repository), "add", "."), check=True)
        subprocess.run(("git", "-C", str(repository), "commit", "--quiet", "-m", "fixture"), check=True)
        return repository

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

                with self.assertRaises(ValueError):
                    restore(root / "unused.bundle", custody_export, recovery_identity, root / "restored", runner)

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
