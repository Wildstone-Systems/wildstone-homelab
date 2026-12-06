"""Behavior tests for independent repository and age recovery."""

from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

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
        self.assertEqual(call.kwargs["env"], {
            "HOME": "/nonexistent", "LANG": "C", "LC_ALL": "C",
            "PATH": "/usr/local/bin:/usr/bin:/bin", "GIT_NO_REPLACE_OBJECTS": "1",
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "/bin/false",
        })
        self.assertFalse(call.kwargs["shell"])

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
                    {"type": "bind", "source": "/srv/wildstone/apps/example-app/config", "target": "/config", "read_only": False},
                    {"type": "bind", "source": "/srv/example-media", "target": "/media", "read_only": True},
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
            snapshot_repository(repository, output, RacingRunner())
            restored = root / "restored"
            root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
            try:
                RecoveryRunner().clone_bundle(output, root_fd, restored.name)
            finally:
                os.close(root_fd)
            self.assertEqual((restored / "config.txt").read_text(encoding="utf-8"), "committed\n")
            self.assertFalse((restored / "database").exists())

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
