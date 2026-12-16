"""Closed backup-evidence contract and commit linkage tests."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from recovery.backup_evidence import _validate_document, validate_backup_evidence


ROOT = Path(__file__).resolve().parents[2]
SERVICE_ID = "svc_0123456789abcdef0123456789abcdef"
HOST_ID = "host_0123456789abcdef0123456789abcdef"
PINNED_IMAGE = "docker.io/library/busybox@sha256:" + "d" * 64


def canonical_json(document: object) -> bytes:
    return (json.dumps(document, ensure_ascii=False, separators=(",", ":"), sort_keys=True) + "\n").encode("utf-8")


class BackupEvidenceTests(unittest.TestCase):
    def _repository(self, root: Path) -> tuple[Path, Path, dict[str, object]]:
        repository = root / "source"
        subprocess.run(("git", "init", "--quiet", str(repository)), check=True)
        subprocess.run(("git", "-C", str(repository), "config", "user.name", "Test"), check=True)
        subprocess.run(("git", "-C", str(repository), "config", "user.email", "test.invalid@example.invalid"), check=True)
        project = repository / "projects" / "example-app"
        project.mkdir(parents=True)
        (project / "compose.yaml").write_text("services:\n  app:\n    image: pinned\n", encoding="utf-8")
        model = {"services": {"app": {"image": PINNED_IMAGE, "expose": ["8080"], "volumes": [
            {"type": "bind", "source": "/srv/wildstone/apps/example-app/config", "target": "/config", "read_only": False, "bind": {"create_host_path": False}},
            {"type": "bind", "source": "/srv/example-media", "target": "/media", "read_only": True, "bind": {"create_host_path": False}},
        ]}}}
        (project / "compose.rendered.json").write_bytes(canonical_json(model))
        metadata = json.loads((ROOT / "catalog/fixtures/valid/project-managed.json").read_text(encoding="utf-8"))
        metadata["catalog"] = None
        metadata_bytes = canonical_json(metadata)
        (project / "project.metadata.json").write_bytes(metadata_bytes)
        subprocess.run(("git", "-C", str(repository), "add", "."), check=True)
        subprocess.run(("git", "-C", str(repository), "commit", "--quiet", "-m", "configuration"), check=True)
        commit = subprocess.run(("git", "-C", str(repository), "rev-parse", "HEAD"), check=True, capture_output=True, text=True).stdout.strip()
        evidence = {
            "schema_version": 1,
            "service_id": SERVICE_ID,
            "configuration_commit": commit,
            "observed_at": "2026-12-04T12:34:56Z",
            "backup_artifact_id": "backup-20261204-123456-a1b2c3",
            "restore_result": "verified",
            "metadata_sha256": hashlib.sha256(metadata_bytes).hexdigest(),
        }
        evidence_path = repository / "recovery" / "evidence" / f"{SERVICE_ID}.json"
        evidence_path.parent.mkdir(parents=True)
        evidence_path.write_bytes(canonical_json(evidence))
        os.chmod(evidence_path, 0o600)
        return repository, evidence_path, evidence

    def _write_evidence(self, path: Path, document: dict[str, object], *, raw: bytes | None = None) -> None:
        path.write_bytes(canonical_json(document) if raw is None else raw)
        os.chmod(path, 0o600)

    def test_evidence_links_exact_service_metadata_and_commit(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repository, evidence_path, expected = self._repository(Path(directory))

            evidence = validate_backup_evidence(repository, evidence_path)

            self.assertEqual(evidence.service_id, SERVICE_ID)
            self.assertEqual(evidence.configuration_commit, expected["configuration_commit"])
            self.assertEqual(evidence.metadata_sha256, expected["metadata_sha256"])
            self.assertEqual(evidence.restore_result, "verified")
    def test_rejects_unknown_commit_wrong_service_and_metadata_digest(self) -> None:
        mutations = (
            ("configuration_commit", "f" * 40),
            ("service_id", "svc_" + "b" * 32),
            ("metadata_sha256", "b" * 64),
        )
        for field, value in mutations:
            with self.subTest(field=field), tempfile.TemporaryDirectory() as directory:
                repository, evidence_path, evidence = self._repository(Path(directory))
                evidence[field] = value
                self._write_evidence(evidence_path, evidence)
                with self.assertRaisesRegex(ValueError, "^backup evidence validation refused$") as raised:
                    validate_backup_evidence(repository, evidence_path)
                self.assertNotIn(value, str(raised.exception))

    def test_rejects_malformed_timestamps_versions_results_and_types(self) -> None:
        mutations = (
            ("observed_at", "2026-02-29T12:34:56Z"),
            ("observed_at", "2026-12-04T12:34:56.1Z"),
            ("observed_at", "2026-12-04T12:34:56+00:00"),
            ("schema_version", True),
            ("schema_version", 2),
            ("restore_result", "success"),
            ("restore_result", ["verified"]),
        )
        for field, value in mutations:
            with self.subTest(field=field, value=value), tempfile.TemporaryDirectory() as directory:
                repository, evidence_path, evidence = self._repository(Path(directory))
                evidence[field] = value
                self._write_evidence(evidence_path, evidence)
                with self.assertRaisesRegex(ValueError, "^backup evidence validation refused$"):
                    validate_backup_evidence(repository, evidence_path)

    def test_rejects_unknown_duplicate_and_noncanonical_json(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repository, evidence_path, evidence = self._repository(Path(directory))
            evidence["payload_path"] = "/private/backup"
            self._write_evidence(evidence_path, evidence)
            with self.assertRaisesRegex(ValueError, "^backup evidence validation refused$"):
                validate_backup_evidence(repository, evidence_path)
        with tempfile.TemporaryDirectory() as directory:
            repository, evidence_path, evidence = self._repository(Path(directory))
            raw = canonical_json(evidence)
            duplicate = raw[:-2] + b',"restore_result":"failed"}\n'
            self._write_evidence(evidence_path, evidence, raw=duplicate)
            with self.assertRaisesRegex(ValueError, "^backup evidence validation refused$"):
                validate_backup_evidence(repository, evidence_path)
        with tempfile.TemporaryDirectory() as directory:
            repository, evidence_path, evidence = self._repository(Path(directory))
            pretty = (json.dumps(evidence, indent=2, sort_keys=True) + "\n").encode()
            self._write_evidence(evidence_path, evidence, raw=pretty)
            with self.assertRaisesRegex(ValueError, "^backup evidence validation refused$"):
                validate_backup_evidence(repository, evidence_path)

    def test_rejects_path_url_payload_and_credential_shaped_artifact_ids(self) -> None:
        values = (
            "/var/backups/item", "https://backup.invalid/item", "file:backup", "..",
            "database-dump", "secret-token", "raw-payload", "backup/content", "a" * 129,
            "cafe\u0301",
        )
        for value in values:
            with self.subTest(value=value), tempfile.TemporaryDirectory() as directory:
                repository, evidence_path, evidence = self._repository(Path(directory))
                evidence["backup_artifact_id"] = value
                self._write_evidence(evidence_path, evidence)
                with self.assertRaisesRegex(ValueError, "^backup evidence validation refused$") as raised:
                    validate_backup_evidence(repository, evidence_path)
                self.assertNotIn(value, str(raised.exception))

    def test_rejects_oversize_symlink_hardlink_fifo_and_unsafe_mode(self) -> None:
        kinds = ("oversize", "symlink", "hardlink", "fifo", "mode")
        for kind in kinds:
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as directory:
                repository, evidence_path, evidence = self._repository(Path(directory))
                if kind == "oversize":
                    self._write_evidence(evidence_path, evidence, raw=b"{" + b" " * (16 * 1024) + b"}\n")
                elif kind == "symlink":
                    target = evidence_path.with_name("target.json")
                    self._write_evidence(target, evidence)
                    evidence_path.unlink()
                    evidence_path.symlink_to(target.name)
                elif kind == "hardlink":
                    os.link(evidence_path, evidence_path.with_name("other.json"))
                elif kind == "fifo":
                    evidence_path.unlink()
                    os.mkfifo(evidence_path, 0o600)
                else:
                    os.chmod(evidence_path, 0o644)
                with self.assertRaisesRegex(ValueError, "^backup evidence validation refused$"):
                    validate_backup_evidence(repository, evidence_path)

    def test_rejects_evidence_namespace_case_collision_and_unsafe_name(self) -> None:
        for sibling_name in (f"{SERVICE_ID.upper()}.JSON", "../impossible"):
            if sibling_name.startswith(".."):
                sibling_name = "runtime.sock"
            with self.subTest(sibling_name=sibling_name), tempfile.TemporaryDirectory() as directory:
                repository, evidence_path, evidence = self._repository(Path(directory))
                sibling = evidence_path.parent / sibling_name
                self._write_evidence(sibling, evidence)
                with self.assertRaisesRegex(ValueError, "^backup evidence validation refused$"):
                    validate_backup_evidence(repository, evidence_path)

    def test_rejects_evidence_mutation_during_commit_validation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repository, evidence_path, evidence = self._repository(Path(directory))
            original = __import__("recovery.backup_evidence", fromlist=["_validate_committed_metadata"])._validate_committed_metadata

            def mutate_after_validation(*args, **kwargs):
                original(*args, **kwargs)
                evidence["restore_result"] = "failed"
                self._write_evidence(evidence_path, evidence)

            with mock.patch("recovery.backup_evidence._validate_committed_metadata", side_effect=mutate_after_validation):
                with self.assertRaisesRegex(ValueError, "^backup evidence validation refused$"):
                    validate_backup_evidence(repository, evidence_path)

    def test_rejects_custom_path_and_mapping_objects_before_behavior(self) -> None:
        class CustomPath(type(Path())):
            pass

        with tempfile.TemporaryDirectory() as directory:
            repository, evidence_path, _evidence = self._repository(Path(directory))
            with self.assertRaisesRegex(ValueError, "^backup evidence validation refused$"):
                validate_backup_evidence(CustomPath(repository), evidence_path)

    def test_rejects_abbreviated_ref_revspec_and_noncanonical_commit_tokens(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repository, evidence_path, evidence = self._repository(Path(directory))
            commit = str(evidence["configuration_commit"])
            values = (commit[:12], "HEAD", "HEAD^", commit.upper(), commit + "^{commit}")
            for value in values:
                with self.subTest(value=value):
                    evidence["configuration_commit"] = value
                    self._write_evidence(evidence_path, evidence)
                    with self.assertRaisesRegex(ValueError, "^backup evidence validation refused$"):
                        validate_backup_evidence(repository, evidence_path)

    def test_git_replace_cannot_substitute_configuration_commit(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repository, evidence_path, evidence = self._repository(Path(directory))
            commit_a = str(evidence["configuration_commit"])
            metadata_path = repository / "projects/example-app/project.metadata.json"
            metadata_a = metadata_path.read_bytes()
            metadata_b_document = json.loads(metadata_a)
            metadata_b_document["desired_configuration_sha256"] = "b" * 64
            metadata_b = canonical_json(metadata_b_document)
            metadata_path.write_bytes(metadata_b)
            subprocess.run(("git", "-C", str(repository), "add", "."), check=True)
            subprocess.run(("git", "-C", str(repository), "commit", "--quiet", "-m", "replacement"), check=True)
            commit_b = subprocess.run(
                ("git", "-C", str(repository), "rev-parse", "HEAD"), check=True,
                capture_output=True, text=True,
            ).stdout.strip()
            subprocess.run(("git", "-C", str(repository), "replace", commit_a, commit_b), check=True)

            evidence["configuration_commit"] = commit_a
            evidence["metadata_sha256"] = hashlib.sha256(metadata_b).hexdigest()
            self._write_evidence(evidence_path, evidence)
            with self.assertRaisesRegex(ValueError, "^backup evidence validation refused$"):
                validate_backup_evidence(repository, evidence_path)

            evidence["metadata_sha256"] = hashlib.sha256(metadata_a).hexdigest()
            self._write_evidence(evidence_path, evidence)
            validated = validate_backup_evidence(repository, evidence_path)
            self.assertEqual(validated.configuration_commit, commit_a)

    def test_rejects_git_grafts_shallow_and_alternates(self) -> None:
        for relative in ("info/grafts", "shallow", "objects/info/alternates"):
            with self.subTest(relative=relative), tempfile.TemporaryDirectory() as directory:
                repository, evidence_path, _evidence = self._repository(Path(directory))
                control = repository / ".git" / relative
                control.parent.mkdir(parents=True, exist_ok=True)
                control.write_text("ambient-object-indirection\n", encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "^backup evidence validation refused$"):
                    validate_backup_evidence(repository, evidence_path)

    def test_rejects_compound_encoded_and_unicode_artifact_semantics(self) -> None:
        values = (
            "databasedump", "database-dump", "logarchive", "volumeStore",
            "socketcopy", "privatekeyexport", "projectedplaintext", "runtimestate",
            "applicationdata", "credentialstore", "secretexport", "tokendump",
            "payloadcopy", "rawcontent", "backup%2fitem", "backup%252fitem",
            "backup item", "backup\u00a0item", "pay\u200bload", "\uff50ayloadcopy",
            "postgresql:fixture", "user@host", "backup\\item",
        )
        for value in values:
            with self.subTest(value=value), tempfile.TemporaryDirectory() as directory:
                repository, evidence_path, evidence = self._repository(Path(directory))
                evidence["backup_artifact_id"] = value
                self._write_evidence(evidence_path, evidence)
                with self.assertRaisesRegex(ValueError, "^backup evidence validation refused$") as raised:
                    validate_backup_evidence(repository, evidence_path)
                self.assertNotIn(value, str(raised.exception))

    def test_rejects_data_bearing_compounds_without_rejecting_opaque_ids(self) -> None:
        rejected = (
            "backupdata", "backup-data", "rawdata", "raw_data", "applicationdata",
            "runtime-data", "runtimedata", "datadump", "data-export", "datacopy",
            "data.store", "BackupData", "backup\u2010data", "\uff42ackupdata",
        )
        for value in rejected:
            with self.subTest(value=value), tempfile.TemporaryDirectory() as directory:
                repository, evidence_path, evidence = self._repository(Path(directory))
                evidence["backup_artifact_id"] = value
                self._write_evidence(evidence_path, evidence)
                with self.assertRaisesRegex(ValueError, "^backup evidence validation refused$"):
                    validate_backup_evidence(repository, evidence_path)

        accepted = ("metadata-checkpoint-a1b2", "candidate-20261204-a1b2", "updated-at-20261204-a1b2")
        for value in accepted:
            with self.subTest(value=value), tempfile.TemporaryDirectory() as directory:
                repository, evidence_path, evidence = self._repository(Path(directory))
                evidence["backup_artifact_id"] = value
                self._write_evidence(evidence_path, evidence)
                self.assertEqual(validate_backup_evidence(repository, evidence_path).backup_artifact_id, value)

    def test_closed_artifact_semantics_reject_embedded_roots_and_context_actions(self) -> None:
        evidence = {
            "schema_version": 1,
            "service_id": SERVICE_ID,
            "configuration_commit": "a" * 40,
            "observed_at": "2026-12-04T12:34:56Z",
            "backup_artifact_id": "backup-20261204-a1b2c3",
            "restore_result": "not-tested",
            "metadata_sha256": "b" * 64,
        }
        root_parts = {
            "payload": ("payload",), "archive": ("archive",),
            "database": ("database",), "privatekey": ("private", "key"),
            "projectedplaintext": ("projected", "plaintext"),
            "applicationdata": ("application", "data"),
            "runtimestate": ("runtime", "state"), "credential": ("credential",),
            "secret": ("secret",), "token": ("token",), "volume": ("volume",),
            "socket": ("socket",), "rawdata": ("raw", "data"),
            "backupdata": ("backup", "data"),
        }
        values: set[str] = set()
        for root, parts in root_parts.items():
            values.update((
                root, f"opaque{root}", f"{root}opaque", f"opaque{root}opaque",
                root.upper(), f"opaque-{root}", f"{root}_opaque",
                "-".join(parts), "_".join(parts),
            ))
        contexts = ("backup", "data", "payload", "private", "secret", "token", "database", "volume", "socket")
        actions = ("content", "bytes", "image", "dump", "export", "copy", "store")
        for context in contexts:
            for action in actions:
                values.update((
                    f"{context}{action}", f"{action}{context}",
                    f"opaque{context}{action}opaque", f"opaque{action}{context}opaque",
                    f"{context}-{action}", f"{action}_{context}",
                ))
        values.update(("OpaquePayload", "backup\u2010image", "\uff42ackupdata"))

        for value in sorted(values):
            with self.subTest(value=value):
                evidence["backup_artifact_id"] = value
                with self.assertRaisesRegex(ValueError, "^backup evidence validation refused$") as raised:
                    _validate_document(canonical_json(evidence))
                self.assertNotIn(value, str(raised.exception))

        accepted = (
            "backup-20261204-a1b2c3", "backup-a1b2c3d4", "metadata-checkpoint-a1b2",
            "candidate-20261204-a1b2", "content-a1b2c3", "bytes-a1b2c3",
            "image-a1b2c3", "dump-a1b2c3", "export-a1b2c3", "copy-a1b2c3",
            "store-a1b2c3",
        )
        for value in accepted:
            with self.subTest(value=value):
                evidence["backup_artifact_id"] = value
                self.assertEqual(_validate_document(canonical_json(evidence)).backup_artifact_id, value)

    def test_evidence_cannot_compensate_for_incomplete_committed_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repository, evidence_path, evidence = self._repository(Path(directory))
            metadata_path = repository / "projects/example-app/project.metadata.json"
            metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
            del metadata["backup"]["retention"]
            metadata_bytes = canonical_json(metadata)
            metadata_path.write_bytes(metadata_bytes)
            subprocess.run(("git", "-C", str(repository), "add", "."), check=True)
            subprocess.run(("git", "-C", str(repository), "commit", "--quiet", "-m", "incomplete"), check=True)
            commit = subprocess.run(
                ("git", "-C", str(repository), "rev-parse", "HEAD"), check=True,
                capture_output=True, text=True,
            ).stdout.strip()
            evidence["configuration_commit"] = commit
            evidence["metadata_sha256"] = hashlib.sha256(metadata_bytes).hexdigest()
            self._write_evidence(evidence_path, evidence)

            with self.assertRaisesRegex(ValueError, "^backup evidence validation refused$"):
                validate_backup_evidence(repository, evidence_path)

    def test_rejects_repository_path_replacement_during_validation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository, evidence_path, _expected = self._repository(root)
            moved = root / "moved-source"
            original = __import__("recovery.backup_evidence", fromlist=["_validate_committed_metadata"])._validate_committed_metadata

            def replace_after_validation(*args, **kwargs):
                original(*args, **kwargs)
                repository.rename(moved)
                repository.mkdir()

            with mock.patch("recovery.backup_evidence._validate_committed_metadata", side_effect=replace_after_validation):
                with self.assertRaisesRegex(ValueError, "^backup evidence validation refused$"):
                    validate_backup_evidence(repository, evidence_path)
    def test_rejects_relative_repository_and_evidence_paths(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repository, evidence_path, _expected = self._repository(Path(directory))
            relative_repository = Path(os.path.relpath(repository, Path.cwd()))
            relative_evidence = Path(os.path.relpath(evidence_path, Path.cwd()))
            with self.assertRaisesRegex(ValueError, "^backup evidence validation refused$"):
                validate_backup_evidence(relative_repository, relative_evidence)


if __name__ == "__main__":
    unittest.main()
