from __future__ import annotations

import importlib.util
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
PROJECT = Path(__file__).resolve().parents[1]
MODULE_PATH = PROJECT / "ownership.py"
SOURCE_FIXTURE = ROOT / "catalog/fixtures/valid/render-project"
OWNERSHIP_FIXTURE = PROJECT / "ownership.fixture.json"
SERVICE_ID = "svc_0123456789abcdef0123456789abcdef"
HOST_ID = "host_0123456789abcdef0123456789abcdef"
OTHER_HOST = "host_fedcba9876543210fedcba9876543210"

spec = importlib.util.spec_from_file_location("arcane_ownership", MODULE_PATH)
assert spec is not None and spec.loader is not None
ownership = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = ownership
spec.loader.exec_module(ownership)

from catalog.render import RenderBindings, canonical_project_digest, render_catalog_project
from catalog.schema import (
    CatalogProject, OperationBudget, OperationLimits, ValidationError,
    inventory_project_files,
)


def source_entry() -> CatalogProject:
    inventory = inventory_project_files(SOURCE_FIXTURE)
    return CatalogProject(
        "render-project",
        "1",
        canonical_project_digest(
            (item.path, item.executable, item.content) for item in inventory
        ),
        "projects/render-project",
        "project.metadata.json",
    )


class OwnershipReportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        root = Path(self.temporary.name)
        self.repo = root / "repo"
        self.repo.mkdir()
        self.project = self.repo / "projects/render-project"
        self.project.mkdir(parents=True)
        self.catalog_root = root / "catalog"
        (self.catalog_root / "projects").mkdir(parents=True)
        shutil.copytree(SOURCE_FIXTURE, self.catalog_root / "projects/render-project")
        self.catalog_path = self.catalog_root / "catalog-v1.json"
        self.catalog_path.write_text(json.dumps({
            "schema_version": 1,
            "catalog_id": "fixture-catalog",
            "catalog_version": "1",
            "projects": [{
                "catalog_project_id": source_entry().catalog_project_id,
                "catalog_project_version": source_entry().catalog_project_version,
                "catalog_project_digest": source_entry().catalog_project_digest,
                "template_root": source_entry().template_root,
                "metadata_template": source_entry().metadata_template,
            }],
        }), encoding="utf-8")
        self.known_hosts_path = root / "known-hosts.json"
        self.known_hosts = {
            "schema_version": 1,
            "hosts": {HOST_ID: ["render-project"], OTHER_HOST: []},
        }
        self.write_known_hosts()
        rendered = render_catalog_project(
            source_entry(), RenderBindings(SERVICE_ID, HOST_ID), SOURCE_FIXTURE
        )
        self.rendered = rendered
        for item in rendered.inventory:
            destination = self.project / item.path
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(item.content)
            destination.chmod(0o755 if item.executable else 0o644)
        self.git("init", "-q")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "user.name", "Arcane Test")
        self.git("add", ".")
        self.git("commit", "-qm", "fixture")

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_fixture_entry_digest_is_derived_by_production_canonical_digest(self) -> None:
        inventory = inventory_project_files(SOURCE_FIXTURE)
        expected = canonical_project_digest(
            (item.path, item.executable, item.content) for item in inventory
        )
        self.assertEqual(
            expected, source_entry().catalog_project_digest,
        )
        fixture = json.loads(OWNERSHIP_FIXTURE.read_text(encoding="utf-8"))
        self.assertEqual(
            expected, fixture["expected"]["catalog"]["digest"],
        )

    def git(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *arguments], cwd=self.repo, check=True,
            capture_output=True, text=True, timeout=5,
        )

    def alternate_head_oid(self) -> tuple[str, str]:
        original = self.git("rev-parse", "HEAD").stdout.strip()
        self.git("commit", "--allow-empty", "-qm", "alternate head")
        alternate = self.git("rev-parse", "HEAD").stdout.strip()
        self.git("reset", "--hard", "-q", original)
        return original, alternate

    def write_known_hosts(self) -> None:
        self.known_hosts_path.write_text(
            json.dumps(self.known_hosts, sort_keys=True), encoding="utf-8"
        )

    def status(self, host_id: str = HOST_ID):
        return ownership.build_report(
            self.repo, self.catalog_path, self.known_hosts_path, host_id
        )

    def test_authority_read_budget_refuses_before_read_or_parse(self) -> None:
        size = self.known_hosts_path.stat().st_size
        budget = OperationBudget.start(OperationLimits(filesystem_bytes=size - 1))
        with mock.patch.object(
            ownership, "load_bounded_json",
            side_effect=AssertionError("parse must not run"),
        ), self.assertRaisesRegex(
            ValidationError, r"^publication work budget exhausted$",
        ):
            ownership._known_hosts(ownership._read_bounded_file(
                self.known_hosts_path, ownership.MAX_MANIFEST_BYTES,
                "invalid known-host registry", operation_budget=budget,
            ))
        self.assertEqual(1, budget.filesystem_files)
        self.assertEqual(0, budget.filesystem_bytes)

    def test_retained_catalog_authority_survives_document_and_root_replacement(self) -> None:
        budget = OperationBudget.start(OperationLimits(
            filesystem_entries=10000, filesystem_files=10000,
            filesystem_bytes=16 * 1024 * 1024, validation_objects=100000,
            git_calls=200, git_output_bytes=16 * 1024 * 1024,
            subprocesses=200,
        ))
        authority = ownership.CatalogAuthoritySnapshot.capture(
            self.catalog_path, self.catalog_root, budget,
        )
        charged_after_capture = (
            budget.filesystem_entries, budget.filesystem_files,
            budget.filesystem_bytes, budget.validation_objects,
        )
        held = self.catalog_root.with_name("catalog-held")
        self.catalog_root.rename(held)
        self.catalog_root.mkdir()
        self.catalog_path.write_text('{"replacement":"secret-evidence"}\n')

        report, code = ownership.build_report(
            self.repo, self.catalog_path, self.known_hosts_path, HOST_ID,
            operation_budget=budget, catalog_authority=authority,
        )

        self.assertEqual(code, 0)
        self.assertEqual(report["projects"][0]["state"], "managed")
        self.assertGreaterEqual(
            (budget.filesystem_entries, budget.filesystem_files,
             budget.filesystem_bytes, budget.validation_objects),
            charged_after_capture,
        )

    def test_catalog_authority_capture_closes_every_descriptor(self) -> None:
        before = len(os.listdir("/proc/self/fd"))
        for _ in range(5):
            ownership.CatalogAuthoritySnapshot.capture(
                self.catalog_path, self.catalog_root,
            )
        self.assertEqual(before, len(os.listdir("/proc/self/fd")))

    def test_retained_known_hosts_authority_never_reopens_replaced_path(self) -> None:
        known_authority = ownership.KnownHostsAuthoritySnapshot.capture(
            self.known_hosts_path,
        )
        catalog_authority = ownership.CatalogAuthoritySnapshot.capture(
            self.catalog_path, self.catalog_root,
        )
        original = self.known_hosts_path.read_bytes()
        held = self.known_hosts_path.with_name("known-hosts-held.json")
        self.known_hosts_path.rename(held)
        self.known_hosts_path.write_text(
            '{"replacement":"SECRET_AUTHORITY_TOKEN"}\n', encoding="utf-8",
        )
        with mock.patch.object(
            ownership, "_read_bounded_file_snapshot",
            side_effect=AssertionError("retained authority must not reopen a path"),
        ):
            report, code = ownership.build_report(
                self.repo, self.catalog_path, self.known_hosts_path, HOST_ID,
                catalog_authority=catalog_authority,
                known_hosts_authority=known_authority,
            )
        self.assertEqual(0, code)
        self.assertEqual("managed", report["projects"][0]["state"])
        self.assertEqual(original, known_authority.document)
        self.assertEqual(
            ((HOST_ID, ("render-project",)), (OTHER_HOST, ())),
            known_authority.assignments,
        )

    def test_known_hosts_authority_capture_is_immutable_and_closes_descriptors(self) -> None:
        before = len(os.listdir("/proc/self/fd"))
        for _ in range(5):
            authority = ownership.KnownHostsAuthoritySnapshot.capture(
                self.known_hosts_path,
            )
            self.assertIs(type(authority.assignments), tuple)
            self.assertTrue(authority.document_identity)
        self.assertEqual(before, len(os.listdir("/proc/self/fd")))

    def test_known_hosts_authority_capture_revalidates_supplied_path_identity(self) -> None:
        original_parser = ownership._known_hosts
        raw = self.known_hosts_path.read_bytes()
        held = self.known_hosts_path.with_name("known-hosts-capture-held.json")

        def replace_after_parse(document: bytes):
            parsed = original_parser(document)
            self.known_hosts_path.rename(held)
            self.known_hosts_path.write_bytes(raw)
            return parsed

        with mock.patch.object(
            ownership, "_known_hosts", side_effect=replace_after_parse,
        ):
            with self.assertRaisesRegex(ownership.OwnershipError, "invalid known-host registry"):
                ownership.KnownHostsAuthoritySnapshot.capture(self.known_hosts_path)
        self.assertEqual(raw, held.read_bytes())
        self.assertEqual(raw, self.known_hosts_path.read_bytes())

    def cli(self, host_id: str = HOST_ID):
        return subprocess.run([
            sys.executable, str(MODULE_PATH), "status",
            "--repo", str(self.repo),
            "--catalog", str(self.catalog_path),
            "--known-hosts", str(self.known_hosts_path),
            "--host-id", host_id,
        ], capture_output=True, text=True, timeout=20)

    def set_metadata(self, mutate) -> None:
        path = self.project / "project.metadata.json"
        document = json.loads(path.read_text(encoding="utf-8"))
        mutate(document)
        path.write_text(
            json.dumps(document, sort_keys=True, separators=(",", ":")) + "\n",
            encoding="utf-8",
        )

    def create_custom_project(self, name: str = "new-project") -> Path:
        destination = self.repo / "projects" / name
        destination.mkdir()
        for item in self.rendered.inventory:
            path = destination / item.path
            path.parent.mkdir(parents=True, exist_ok=True)
            content = item.content.replace(b"render-project", name.encode("ascii"))
            path.write_bytes(content)
            path.chmod(0o755 if item.executable else 0o644)
        metadata_path = destination / "project.metadata.json"
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        metadata["project_name"] = name
        metadata["service_id"] = "svc_11111111111111111111111111111111"
        metadata["evidence"]["service_id"] = metadata["service_id"]
        metadata["catalog"] = None
        definitions = [
            (path.relative_to(destination).as_posix(), bool(path.stat().st_mode & stat.S_IXUSR), path.read_bytes())
            for path in destination.rglob("*")
            if path.is_file() and path.name != "project.metadata.json"
        ]
        metadata["desired_configuration_sha256"] = ownership.canonical_project_digest(definitions)
        metadata_path.write_text(
            json.dumps(metadata, sort_keys=True, separators=(",", ":")) + "\n",
            encoding="utf-8",
        )
        self.known_hosts["hosts"][HOST_ID].append(name)
        self.write_known_hosts()
        return destination

    def commit_current_project_as_custom(self, message: str = "custom fixture") -> None:
        definitions = [
            (path.relative_to(self.project).as_posix(), bool(path.stat().st_mode & stat.S_IXUSR), path.read_bytes())
            for path in self.project.rglob("*")
            if path.is_file() and not path.is_symlink() and path.name != "project.metadata.json"
        ]
        desired = ownership.canonical_project_digest(definitions)
        self.set_metadata(lambda document: (
            document.__setitem__("catalog", None),
            document.__setitem__("desired_configuration_sha256", desired),
        ))
        self.git("add", "projects/render-project")
        self.git("commit", "-qm", message)

    def test_unpublished_new_project_is_pending(self) -> None:
        self.create_custom_project()

        report, exit_code = self.status()

        self.assertEqual(1, exit_code)
        pending = next(item for item in report["projects"] if item["name"] == "new-project")
        self.assertEqual("pending", pending["state"])
        self.assertEqual("custom-project", pending["ownership"])

    def test_index_only_new_project_removed_from_worktree_is_pending(self) -> None:
        project = self.create_custom_project("index-only")
        self.git("add", "projects/index-only")
        shutil.rmtree(project)

        report, exit_code = self.status()

        self.assertEqual(1, exit_code)
        pending = next(item for item in report["projects"] if item["name"] == "index-only")
        self.assertEqual("pending", pending["state"])
        self.assertEqual("custom-project", pending["ownership"])
        self.assertEqual([], pending["changes"])

    def test_clean_custom_project_is_custom(self) -> None:
        self.set_metadata(lambda document: document.__setitem__("catalog", None))
        self.git("add", "projects/render-project/project.metadata.json")
        self.git("commit", "-qm", "custom project")

        report, exit_code = self.status()

        self.assertEqual(0, exit_code)
        project = report["projects"][0]
        self.assertEqual("custom-project", project["ownership"])
        self.assertEqual("custom", project["state"])
        self.assertIsNone(project["catalog"])

    def test_catalog_provenance_with_committed_divergence_is_modified(self) -> None:
        contract = self.project / "compose.contract.json"
        contract.write_bytes(contract.read_bytes() + b"\n")
        desired = ownership.canonical_project_digest(
            (path.relative_to(self.project).as_posix(), bool(path.stat().st_mode & stat.S_IXUSR), path.read_bytes())
            for path in self.project.rglob("*")
            if path.is_file() and path.name != "project.metadata.json"
        )
        self.set_metadata(
            lambda document: document.__setitem__("desired_configuration_sha256", desired)
        )
        self.git("add", "projects/render-project")
        self.git("commit", "-qm", "local customization")

        report, exit_code = self.status()

        self.assertEqual(1, exit_code)
        self.assertEqual("modified", report["projects"][0]["state"])
        self.assertEqual([], report["projects"][0]["changes"])

    def test_existing_committed_project_with_worktree_change_is_dirty(self) -> None:
        (self.project / "compose.contract.json").write_text(
            "local secret that must not be emitted\n", encoding="utf-8"
        )

        report, exit_code = self.status()

        self.assertEqual(1, exit_code)
        self.assertEqual("dirty", report["projects"][0]["state"])
        self.assertEqual(
            [{"path": "projects/render-project/compose.contract.json", "status": " M"}],
            report["projects"][0]["changes"],
        )
        self.assertNotIn("local secret", json.dumps(report))

    def test_index_only_change_is_dirty(self) -> None:
        path = self.project / "compose.contract.json"
        path.write_bytes(path.read_bytes() + b"\n")
        self.git("add", "projects/render-project/compose.contract.json")
        self.git("checkout", "--", "projects/render-project/compose.contract.json")
        report, exit_code = self.status()
        self.assertEqual(1, exit_code)
        self.assertEqual("dirty", report["projects"][0]["state"])
        self.assertEqual("M ", report["projects"][0]["changes"][0]["status"])

    def test_metadata_only_change_is_dirty(self) -> None:
        self.set_metadata(
            lambda document: document["backup"].__setitem__("retention", "changed-policy")
        )
        report, exit_code = self.status()
        self.assertEqual(1, exit_code)
        self.assertEqual("dirty", report["projects"][0]["state"])
        self.assertEqual(
            [{"path": "projects/render-project/project.metadata.json", "status": " M"}],
            report["projects"][0]["changes"],
        )

    def test_untracked_and_ignored_files_are_dirty_with_exact_evidence(self) -> None:
        (self.project / ".gitignore").write_text("*.env\n", encoding="utf-8")
        self.git("add", "projects/render-project/.gitignore")
        self.git("commit", "-qm", "ignore rule")
        # The new committed definition needs a matching metadata digest.
        desired = ownership.canonical_project_digest(
            (path.relative_to(self.project).as_posix(), bool(path.stat().st_mode & stat.S_IXUSR), path.read_bytes())
            for path in self.project.rglob("*")
            if path.is_file() and path.name != "project.metadata.json"
        )
        self.set_metadata(lambda document: document.__setitem__("desired_configuration_sha256", desired))
        self.git("add", "projects/render-project/project.metadata.json")
        self.git("commit", "-qm", "digest update")
        (self.project / "private.env").write_text("TOKEN=do-not-emit\n", encoding="utf-8")
        (self.project / "untracked.txt").write_text("untracked secret\n", encoding="utf-8")

        report, exit_code = self.status()

        self.assertEqual(1, exit_code)
        self.assertEqual("dirty", report["projects"][0]["state"])
        self.assertIn(
            {"path": "projects/render-project/private.env", "status": "!!"},
            report["projects"][0]["changes"],
        )
        self.assertIn(
            {"path": "projects/render-project/untracked.txt", "status": "??"},
            report["projects"][0]["changes"],
        )
        self.assertNotIn("do-not-emit", json.dumps(report))

    def test_rename_delete_and_mode_changes_are_dirty(self) -> None:
        self.git("mv", "projects/render-project/compose.contract.json", "projects/render-project/contract.json")
        (self.project / "compose.fixture.env").unlink()
        os.chmod(self.project / "compose.yaml", 0o755)

        report, exit_code = self.status()

        self.assertEqual(1, exit_code)
        self.assertEqual("dirty", report["projects"][0]["state"])
        evidence = report["projects"][0]["changes"]
        self.assertIn({"path": "projects/render-project/compose.contract.json", "status": "R-source"}, evidence)
        self.assertIn({"path": "projects/render-project/contract.json", "status": "R-destination"}, evidence)
        self.assertIn({"path": "projects/render-project/compose.fixture.env", "status": " D"}, evidence)
        self.assertIn({"path": "projects/render-project/compose.yaml", "status": " M"}, evidence)

    def assert_invalid_record(self, report: dict, name: str = "render-project") -> None:
        self.assertEqual("invalid", report["result"])
        record = next(
            item for item in report["projects"]
            if item["relative_path"] == f"projects/{name}"
        )
        self.assertEqual({
            "catalog", "changes", "designated_host", "desired_configuration_sha256",
            "name", "observed_sha256", "ownership", "relative_path", "service_id", "state",
        }, set(record))
        self.assertEqual("invalid", record["state"])
        self.assertIsNone(record["observed_sha256"])
        self.assertEqual([], record["changes"])

    def test_malformed_and_unknown_observing_hosts_fail_closed(self) -> None:
        for host in ("not-a-host", "host_99999999999999999999999999999999"):
            with self.subTest(host=host):
                with self.assertRaisesRegex(ownership.OwnershipError, "observing host"):
                    self.status(host)

    def make_empty_namespace(self) -> None:
        self.git("rm", "-qr", "projects/render-project")
        self.git("commit", "-qm", "empty namespace")
        (self.repo / "projects").mkdir(exist_ok=True)
        self.known_hosts["hosts"][HOST_ID] = []
        self.write_known_hosts()

    def test_malformed_observing_host_fails_with_empty_namespace(self) -> None:
        self.make_empty_namespace()
        result = self.cli("malformed-host")
        self.assertEqual(2, result.returncode)
        self.assertEqual("ownership status invalid\n", result.stderr)
        self.assertEqual("invalid", json.loads(result.stdout)["result"])

    def test_unknown_observing_host_fails_with_empty_namespace(self) -> None:
        self.make_empty_namespace()
        result = self.cli("host_99999999999999999999999999999999")
        self.assertEqual(2, result.returncode)
        self.assertEqual("ownership status invalid\n", result.stderr)
        self.assertEqual("invalid", json.loads(result.stdout)["result"])

    def test_head_mutation_with_empty_namespace_is_invalid(self) -> None:
        self.make_empty_namespace()
        original, alternate = self.alternate_head_oid()
        real_names = ownership._filesystem_project_names
        mutated = False

        def mutate(projects_fd, budget):
            nonlocal mutated
            result = real_names(projects_fd, budget)
            self.git("update-ref", "HEAD", alternate, original)
            mutated = True
            return result

        with mock.patch.object(ownership, "_filesystem_project_names", side_effect=mutate):
            with self.assertRaisesRegex(ownership.OwnershipError, "HEAD changed"):
                self.status()
        self.assertTrue(mutated)

    def test_project_assigned_to_other_host_fails_closed(self) -> None:
        self.known_hosts["hosts"][HOST_ID] = []
        self.known_hosts["hosts"][OTHER_HOST] = ["render-project"]
        self.write_known_hosts()
        self.set_metadata(lambda document: document.__setitem__("designated_host", OTHER_HOST))
        self.git("add", "projects/render-project/project.metadata.json")
        self.git("commit", "-qm", "other host")

        report, exit_code = self.status(HOST_ID)

        self.assertEqual(2, exit_code)
        self.assert_invalid_record(report)

    def test_missing_metadata_is_invalid_not_custom(self) -> None:
        (self.project / "project.metadata.json").unlink()
        self.git("add", "-u")
        self.git("commit", "-qm", "missing metadata")
        report, exit_code = self.status()
        self.assertEqual(2, exit_code)
        self.assert_invalid_record(report)

    def test_metadata_digest_mismatch_is_invalid_not_dirty(self) -> None:
        self.set_metadata(
            lambda document: document.__setitem__("desired_configuration_sha256", "0" * 64)
        )
        self.git("add", "projects/render-project/project.metadata.json")
        self.git("commit", "-qm", "bad digest")
        report, exit_code = self.status()
        self.assertEqual(2, exit_code)
        self.assert_invalid_record(report)

    def test_unknown_catalog_provenance_is_invalid_not_modified(self) -> None:
        self.set_metadata(lambda document: document["catalog"].__setitem__("digest", "0" * 64))
        self.git("add", "projects/render-project/project.metadata.json")
        self.git("commit", "-qm", "unknown provenance")
        report, exit_code = self.status()
        self.assertEqual(2, exit_code)
        self.assert_invalid_record(report)

    def test_duplicate_service_identity_invalidates_both_records(self) -> None:
        second = self.create_custom_project()
        metadata_path = second / "project.metadata.json"
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        metadata["service_id"] = SERVICE_ID
        metadata["evidence"]["service_id"] = SERVICE_ID
        metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
        self.git("add", "projects/new-project")
        self.git("commit", "-qm", "duplicate service")

        report, exit_code = self.status()

        self.assertEqual(2, exit_code)
        self.assertEqual(2, len(report["projects"]))
        self.assertEqual({"invalid"}, {item["state"] for item in report["projects"]})
        self.assertTrue(all(item["observed_sha256"] is None for item in report["projects"]))

    def test_catalog_and_known_hosts_are_opened_once_with_nofollow(self) -> None:
        calls: dict[str, list[int]] = {self.catalog_path.name: [], self.known_hosts_path.name: []}
        real_open = os.open

        def recording_open(path, flags, *args, **kwargs):
            if path in calls:
                calls[path].append(flags)
            return real_open(path, flags, *args, **kwargs)

        with mock.patch.object(ownership.os, "open", side_effect=recording_open):
            self.assertEqual(0, self.status()[1])
        for observed in calls.values():
            self.assertEqual(1, len(observed))
            self.assertTrue(observed[0] & os.O_NOFOLLOW)
            self.assertTrue(observed[0] & os.O_NONBLOCK)

    def test_catalog_replacement_at_open_boundary_fails_closed(self) -> None:
        real = self.catalog_path.with_name("catalog-real.json")
        real_open = os.open
        swapped = False

        def swapping_open(path, flags, *args, **kwargs):
            nonlocal swapped
            if path == self.catalog_path.name and not swapped:
                swapped = True
                self.catalog_path.rename(real)
                self.catalog_path.symlink_to(real.name)
            return real_open(path, flags, *args, **kwargs)

        with mock.patch.object(ownership.os, "open", side_effect=swapping_open):
            with self.assertRaisesRegex(ownership.OwnershipError, "invalid bundled catalog"):
                self.status()
        self.assertTrue(swapped)

    def test_symlink_fifo_socket_and_invalid_utf8_objects_fail_closed_redacted(self) -> None:
        unsafe = self.project / "unsafe"
        unsafe.symlink_to("compose.yaml")
        report, exit_code = self.status()
        self.assertEqual(2, exit_code)
        self.assert_invalid_record(report)
        unsafe.unlink()

        os.mkfifo(unsafe)
        report, exit_code = self.status()
        self.assertEqual(2, exit_code)
        self.assert_invalid_record(report)
        unsafe.unlink()

        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(str(unsafe))
        try:
            report, exit_code = self.status()
        finally:
            listener.close()
        self.assertEqual(2, exit_code)
        self.assert_invalid_record(report)
        unsafe.unlink()

        encoded = os.fsencode(self.project) + b"/private-\xff"
        descriptor = os.open(encoded, os.O_WRONLY | os.O_CREAT, 0o600)
        os.close(descriptor)
        result = self.cli()
        self.assertEqual(2, result.returncode)
        self.assertNotIn("private", result.stdout + result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_project_component_replacement_at_open_boundary_fails_closed(self) -> None:
        outside = self.repo.parent / "outside"
        outside.mkdir()
        (outside / "secret").write_text("RACE_SECRET=never-read", encoding="utf-8")
        backup = self.project.with_name("backup")
        real_open = os.open
        swapped = False

        projects_identity = (self.project.parent.stat().st_dev, self.project.parent.stat().st_ino)

        def swapping_open(path, flags, *args, **kwargs):
            nonlocal swapped
            dir_fd = kwargs.get("dir_fd")
            at_projects = False
            if dir_fd is not None:
                info = os.fstat(dir_fd)
                at_projects = (info.st_dev, info.st_ino) == projects_identity
            if path == "render-project" and flags & os.O_DIRECTORY and at_projects and not swapped:
                swapped = True
                self.project.rename(backup)
                self.project.symlink_to(outside, target_is_directory=True)
            return real_open(path, flags, *args, **kwargs)

        with mock.patch.object(ownership.os, "open", side_effect=swapping_open):
            report, exit_code = self.status()
        self.assertTrue(swapped)
        self.assertEqual(2, exit_code)
        self.assert_invalid_record(report)
        self.assertNotIn("RACE_SECRET", json.dumps(report))

    def test_regular_file_replacement_at_open_boundary_is_invalid(self) -> None:
        target = self.project / "compose.contract.json"
        original = self.repo.parent / "original-contract"
        replacement = self.repo.parent / "replacement-contract"
        replacement.write_bytes(target.read_bytes())
        project_identity = (self.project.stat().st_dev, self.project.stat().st_ino)
        real_open = ownership.os.open
        swapped = False

        def swapping_open(path, flags, *args, **kwargs):
            nonlocal swapped
            dir_fd = kwargs.get("dir_fd")
            at_project = False
            if dir_fd is not None:
                info = os.fstat(dir_fd)
                at_project = (info.st_dev, info.st_ino) == project_identity
            if path == target.name and at_project and not swapped:
                swapped = True
                target.rename(original)
                replacement.rename(target)
            return real_open(path, flags, *args, **kwargs)

        with mock.patch.object(ownership.os, "open", side_effect=swapping_open):
            report, exit_code = self.status()

        self.assertTrue(swapped)
        self.assertEqual(2, exit_code)
        self.assert_invalid_record(report)

    def test_project_replacement_after_scan_fails_closed_without_fd_leak(self) -> None:
        backup = self.project.with_name("scan-backup")
        replacement = self.project.with_name("replacement")
        replacement.mkdir()
        (replacement / "secret").write_text("FINAL_SECRET=never-read", encoding="utf-8")
        baseline = len(list(Path("/proc/self/fd").iterdir()))
        real_ignored = ownership._ignored_paths
        swapped = False

        def swap_after_git(repo, project_path, budget):
            nonlocal swapped
            result = real_ignored(repo, project_path, budget)
            if not swapped:
                swapped = True
                self.project.rename(backup)
                replacement.rename(self.project)
            return result

        with mock.patch.object(ownership, "_ignored_paths", side_effect=swap_after_git):
            report, exit_code = self.status()
        self.assertTrue(swapped)
        self.assertEqual(2, exit_code)
        self.assert_invalid_record(report)
        self.assertNotIn("FINAL_SECRET", json.dumps(report))
        self.assertEqual(baseline, len(list(Path("/proc/self/fd").iterdir())))

    def test_index_change_during_scan_never_returns_protected_state(self) -> None:
        real_index = ownership._index_evidence
        observations = 0

        def mutate(repo, project_path, budget):
            nonlocal observations
            evidence = real_index(repo, project_path, budget)
            observations += 1
            if observations == 1:
                self.git("update-index", "--chmod=+x", "projects/render-project/compose.yaml")
            return evidence

        with mock.patch.object(ownership, "_index_evidence", side_effect=mutate):
            report, exit_code = self.status()
        self.assertGreaterEqual(observations, 1)
        self.assertEqual(2, exit_code)
        self.assert_invalid_record(report)

    def test_index_mutation_during_ignored_scan_invalidates_protected_state(self) -> None:
        real_ignored = ownership._ignored_paths
        mutated = False

        def mutate(repo, project_path, budget):
            nonlocal mutated
            ignored = real_ignored(repo, project_path, budget)
            self.git("update-index", "--chmod=+x", "projects/render-project/compose.yaml")
            mutated = True
            return ignored

        with mock.patch.object(ownership, "_ignored_paths", side_effect=mutate):
            report, exit_code = self.status()

        self.assertTrue(mutated)
        self.assertEqual(2, exit_code)
        self.assert_invalid_record(report)

    def test_head_mutation_during_ignored_scan_invalidates_project(self) -> None:
        original, alternate = self.alternate_head_oid()
        real_ignored = ownership._ignored_paths
        mutated = False

        def mutate(repo, project_path, budget):
            nonlocal mutated
            ignored = real_ignored(repo, project_path, budget)
            if not mutated:
                self.git("update-ref", "HEAD", alternate, original)
                mutated = True
            return ignored

        with mock.patch.object(ownership, "_ignored_paths", side_effect=mutate):
            report, exit_code = self.status()

        self.assertTrue(mutated)
        self.assertEqual(2, exit_code)
        self.assert_invalid_record(report)

    def test_head_mutation_invalidates_every_project(self) -> None:
        second = self.create_custom_project("head-race-second")
        self.git("add", str(second.relative_to(self.repo)))
        self.git("commit", "-qm", "second project")
        original, alternate = self.alternate_head_oid()
        real_ignored = ownership._ignored_paths
        mutated = False

        def mutate(repo, project_path, budget):
            nonlocal mutated
            ignored = real_ignored(repo, project_path, budget)
            if not mutated:
                self.git("update-ref", "HEAD", alternate, original)
                mutated = True
            return ignored

        with mock.patch.object(ownership, "_ignored_paths", side_effect=mutate):
            report, exit_code = self.status()

        self.assertEqual(2, exit_code)
        self.assertEqual(2, len(report["projects"]))
        self.assertEqual({"invalid"}, {record["state"] for record in report["projects"]})

    def test_head_mutation_during_final_worktree_rescan_is_invalid(self) -> None:
        original, alternate = self.alternate_head_oid()
        real_inventory = ownership._worktree_inventory_fd
        calls = 0

        def mutate(root_fd, budget):
            nonlocal calls
            inventory = real_inventory(root_fd, budget)
            calls += 1
            if calls == 2:
                self.git("update-ref", "HEAD", alternate, original)
            return inventory

        with mock.patch.object(ownership, "_worktree_inventory_fd", side_effect=mutate):
            report, exit_code = self.status()

        self.assertEqual(2, calls)
        self.assertEqual(2, exit_code)
        self.assert_invalid_record(report)

    def test_index_mutation_during_final_worktree_rescan_is_invalid(self) -> None:
        real_inventory = ownership._worktree_inventory_fd
        calls = 0

        def mutate(root_fd, budget):
            nonlocal calls
            inventory = real_inventory(root_fd, budget)
            calls += 1
            if calls == 2:
                self.git("update-index", "--chmod=+x", "projects/render-project/compose.yaml")
            return inventory

        with mock.patch.object(ownership, "_worktree_inventory_fd", side_effect=mutate):
            report, exit_code = self.status()

        self.assertEqual(2, calls)
        self.assertEqual(2, exit_code)
        self.assert_invalid_record(report)

    def test_final_scan_detects_earlier_file_mutated_while_reading_later_file(self) -> None:
        earlier = self.project / "compose.contract.json"
        later = self.project / "project.metadata.json"
        earlier_bytes = earlier.read_bytes()
        replacement = bytes(
            (byte ^ 1) if index == 0 else byte
            for index, byte in enumerate(earlier_bytes)
        )
        later_identity = (later.stat().st_dev, later.stat().st_ino)
        real_inventory = ownership._worktree_inventory_fd
        real_read = os.read
        calls = 0
        final_scan = False
        mutated = False

        def inventory(root_fd, budget):
            nonlocal calls, final_scan
            calls += 1
            final_scan = calls == 2
            return real_inventory(root_fd, budget)

        def mutate_earlier(descriptor, size):
            nonlocal mutated
            if final_scan and not mutated:
                info = os.fstat(descriptor)
                if (info.st_dev, info.st_ino) == later_identity:
                    with earlier.open("r+b") as stream:
                        stream.write(replacement)
                        stream.flush()
                        os.fsync(stream.fileno())
                    mutated = True
            return real_read(descriptor, size)

        with mock.patch.object(ownership, "_worktree_inventory_fd", side_effect=inventory), \
             mock.patch.object(ownership.os, "read", side_effect=mutate_earlier):
            report, exit_code = self.status()

        self.assertTrue(mutated)
        self.assertEqual(len(earlier_bytes), earlier.stat().st_size)
        self.assertEqual(2, exit_code)
        self.assert_invalid_record(report)

    def test_final_scan_detects_earlier_file_mutated_and_restored_during_later_read(self) -> None:
        earlier = self.project / "compose.contract.json"
        later = self.project / "project.metadata.json"
        original = earlier.read_bytes()
        replacement = bytes(
            (byte ^ 1) if index == 0 else byte
            for index, byte in enumerate(original)
        )
        later_identity = (later.stat().st_dev, later.stat().st_ino)
        real_inventory = ownership._worktree_inventory_fd
        real_read = os.read
        calls = 0
        final_scan = False
        mutated = False

        def inventory(root_fd, budget):
            nonlocal calls, final_scan
            calls += 1
            final_scan = calls == 2
            return real_inventory(root_fd, budget)

        def mutate_and_restore(descriptor, size):
            nonlocal mutated
            if final_scan and not mutated:
                info = os.fstat(descriptor)
                if (info.st_dev, info.st_ino) == later_identity:
                    with earlier.open("r+b") as stream:
                        stream.write(replacement)
                        stream.seek(0)
                        stream.write(original)
                        stream.flush()
                        os.fsync(stream.fileno())
                    mutated = True
            return real_read(descriptor, size)

        with mock.patch.object(ownership, "_worktree_inventory_fd", side_effect=inventory), \
             mock.patch.object(ownership.os, "read", side_effect=mutate_and_restore):
            report, exit_code = self.status()

        self.assertTrue(mutated)
        self.assertEqual(original, earlier.read_bytes())
        self.assertEqual(2, exit_code)
        self.assert_invalid_record(report)

    def test_final_metadata_sweep_detects_reverse_scan_mutation(self) -> None:
        target = self.project / "project.metadata.json"
        trigger = self.project / "compose.yaml"
        replacement = target.read_bytes() + b"\n"
        target_identity = (target.stat().st_dev, target.stat().st_ino)
        trigger_identity = (trigger.stat().st_dev, trigger.stat().st_ino)
        real_inventory = ownership._worktree_inventory_fd
        real_read = os.read
        calls = 0
        final_scan = False
        target_seen = False
        mutated = False

        def inventory(root_fd, budget):
            nonlocal calls, final_scan, target_seen
            calls += 1
            final_scan = calls == 2
            target_seen = False
            return real_inventory(root_fd, budget)

        def mutate_after_last_observation(descriptor, size):
            nonlocal target_seen, mutated
            if final_scan:
                info = os.fstat(descriptor)
                identity = (info.st_dev, info.st_ino)
                if identity == target_identity:
                    target_seen = True
                elif target_seen and not mutated and identity == trigger_identity:
                    target.write_bytes(replacement)
                    mutated = True
            return real_read(descriptor, size)

        with mock.patch.object(ownership, "_worktree_inventory_fd", side_effect=inventory), \
             mock.patch.object(
                 ownership.os, "read", side_effect=mutate_after_last_observation
             ):
            report, exit_code = self.status()

        self.assertTrue(mutated)
        self.assertEqual(2, exit_code)
        self.assert_invalid_record(report)

    def test_final_metadata_sweep_detects_reverse_scan_mutate_and_restore(self) -> None:
        target = self.project / "project.metadata.json"
        trigger = self.project / "compose.yaml"
        original = target.read_bytes()
        replacement = bytes(
            (byte ^ 1) if index == 0 else byte
            for index, byte in enumerate(original)
        )
        target_identity = (target.stat().st_dev, target.stat().st_ino)
        trigger_identity = (trigger.stat().st_dev, trigger.stat().st_ino)
        real_inventory = ownership._worktree_inventory_fd
        real_read = os.read
        calls = 0
        final_scan = False
        target_seen = False
        mutated = False

        def inventory(root_fd, budget):
            nonlocal calls, final_scan, target_seen
            calls += 1
            final_scan = calls == 2
            target_seen = False
            return real_inventory(root_fd, budget)

        def mutate_and_restore(descriptor, size):
            nonlocal target_seen, mutated
            if final_scan:
                info = os.fstat(descriptor)
                identity = (info.st_dev, info.st_ino)
                if identity == target_identity:
                    target_seen = True
                elif target_seen and not mutated and identity == trigger_identity:
                    with target.open("r+b") as stream:
                        stream.write(replacement)
                        stream.seek(0)
                        stream.write(original)
                        stream.flush()
                        os.fsync(stream.fileno())
                    mutated = True
            return real_read(descriptor, size)

        with mock.patch.object(ownership, "_worktree_inventory_fd", side_effect=inventory), \
             mock.patch.object(ownership.os, "read", side_effect=mutate_and_restore):
            report, exit_code = self.status()

        self.assertTrue(mutated)
        self.assertEqual(original, target.read_bytes())
        self.assertEqual(2, exit_code)
        self.assert_invalid_record(report)

    def test_retained_repository_classifies_original_after_path_replacement(self) -> None:
        repository_fd = os.open(self.repo, os.O_RDONLY | os.O_DIRECTORY)
        retained = ownership.GitRepository(self.repo, repository_fd)
        displaced = self.repo.parent / "retained-original"
        replacement = self.repo.parent / "replacement-repo"
        shutil.copytree(self.repo, replacement)
        (replacement / "projects/render-project/compose.yaml").write_text("replacement\n")
        self.repo.rename(displaced)
        replacement.rename(self.repo)
        try:
            report, exit_code = ownership.build_report(
                retained, self.catalog_path, self.known_hosts_path, HOST_ID,
            )
        finally:
            os.close(repository_fd)

        self.assertEqual(0, exit_code)
        self.assertEqual("managed", report["projects"][0]["state"])

    def test_repository_path_replacement_after_open_is_invalid(self) -> None:
        replacement = self.repo.parent / "replacement-repo"
        displaced = self.repo.parent / "displaced-repo"
        shutil.copytree(self.repo, replacement)
        (replacement / "replacement-only").write_text("second repository\n", encoding="utf-8")
        subprocess.run(
            ["git", "add", "replacement-only"], cwd=replacement, check=True,
            capture_output=True, text=True, timeout=5,
        )
        subprocess.run(
            ["git", "commit", "-qm", "distinct replacement"], cwd=replacement,
            check=True, capture_output=True, text=True, timeout=5,
        )
        original_head = self.git("rev-parse", "HEAD").stdout.strip()
        replacement_head = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=replacement, check=True,
            capture_output=True, text=True, timeout=5,
        ).stdout.strip()
        self.assertNotEqual(original_head, replacement_head)
        self.assertEqual(
            (self.project / "compose.yaml").read_bytes(),
            (replacement / "projects/render-project/compose.yaml").read_bytes(),
        )
        real_validate = ownership._validate_repository
        swapped = False

        def replace_after_validation(repo, budget):
            nonlocal swapped
            real_validate(repo, budget)
            self.repo.rename(displaced)
            replacement.rename(self.repo)
            swapped = True

        with mock.patch.object(
            ownership, "_validate_repository", side_effect=replace_after_validation
        ):
            report, exit_code = self.status()

        self.assertTrue(swapped)
        self.assertEqual(2, exit_code)
        self.assert_invalid_record(report)

    def test_project_namespace_replacement_during_final_rescan_is_invalid(self) -> None:
        real_inventory = ownership._worktree_inventory_fd
        calls = 0

        def replace_namespace(root_fd, budget):
            nonlocal calls
            inventory = real_inventory(root_fd, budget)
            calls += 1
            if calls == 2:
                (self.repo / "projects").rename(self.repo / "projects-old")
                (self.repo / "projects").mkdir()
            return inventory

        with mock.patch.object(
            ownership, "_worktree_inventory_fd", side_effect=replace_namespace
        ):
            report, exit_code = self.status()

        self.assertEqual(2, calls)
        self.assertEqual(2, exit_code)
        self.assert_invalid_record(report)

    def test_project_inserted_during_final_rescan_is_invalid(self) -> None:
        real_inventory = ownership._worktree_inventory_fd
        calls = 0

        def insert_project(root_fd, budget):
            nonlocal calls
            inventory = real_inventory(root_fd, budget)
            calls += 1
            if calls == 2:
                (self.repo / "projects" / "inserted-race").mkdir()
            return inventory

        with mock.patch.object(
            ownership, "_worktree_inventory_fd", side_effect=insert_project
        ):
            report, exit_code = self.status()

        self.assertEqual(2, calls)
        self.assertEqual(2, exit_code)
        self.assert_invalid_record(report)

    def test_same_inode_worktree_mutation_after_scan_is_invalid(self) -> None:
        target = self.project / "compose.contract.json"
        identity = (target.stat().st_dev, target.stat().st_ino)
        original = target.read_bytes()
        replacement = bytes((byte ^ 1) if index == 0 else byte for index, byte in enumerate(original))
        real_ignored = ownership._ignored_paths
        mutated = False

        def mutate(repo, project_path, budget):
            nonlocal mutated
            ignored = real_ignored(repo, project_path, budget)
            with target.open("r+b") as stream:
                stream.write(replacement)
                stream.flush()
                os.fsync(stream.fileno())
            mutated = True
            return ignored

        with mock.patch.object(ownership, "_ignored_paths", side_effect=mutate):
            report, exit_code = self.status()

        self.assertTrue(mutated)
        self.assertEqual(identity, (target.stat().st_dev, target.stat().st_ino))
        self.assertEqual(len(original), target.stat().st_size)
        self.assertEqual(2, exit_code)
        self.assert_invalid_record(report)

    def test_repository_helpers_and_filters_are_never_executed(self) -> None:
        helper = self.repo.parent / "tripwire"
        marker = self.repo.parent / "executed"
        helper.write_text("#!/bin/sh\n: > " + str(marker) + "\ncat\n", encoding="utf-8")
        helper.chmod(0o700)
        self.git("config", "core.fsmonitor", str(helper))
        self.git("config", "filter.tripwire.clean", str(helper))
        self.git("config", "filter.tripwire.required", "true")
        (self.project / ".gitattributes").write_text("compose.yaml filter=tripwire\n", encoding="utf-8")
        report, exit_code = self.status()
        self.assertEqual(1, exit_code)
        self.assertEqual("dirty", report["projects"][0]["state"])
        self.assertFalse(marker.exists())

    def test_shared_git_and_filesystem_budgets_fail_closed(self) -> None:
        original_blobs = ownership.MAX_COMMITTED_BLOBS
        original_files = ownership.MAX_FS_FILES
        try:
            ownership.MAX_COMMITTED_BLOBS = 0
            report, exit_code = self.status()
            self.assertEqual(2, exit_code)
            self.assert_invalid_record(report)
            ownership.MAX_COMMITTED_BLOBS = original_blobs
            ownership.MAX_FS_FILES = 0
            report, exit_code = self.status()
            self.assertEqual(2, exit_code)
            self.assert_invalid_record(report)
        finally:
            ownership.MAX_COMMITTED_BLOBS = original_blobs
            ownership.MAX_FS_FILES = original_files

    def test_repeated_clean_and_invalid_scans_do_not_leak_descriptors(self) -> None:
        fd_root = Path("/proc/self/fd")
        if not fd_root.is_dir():
            self.skipTest("descriptor accounting requires procfs")
        baseline = len(list(fd_root.iterdir()))
        for _ in range(3):
            self.assertEqual(0, self.status()[1])
        (self.project / "unsafe").symlink_to("compose.yaml")
        for _ in range(3):
            self.assertEqual(2, self.status()[1])
        self.assertEqual(baseline, len(list(fd_root.iterdir())))

    def test_cli_is_deterministic_compact_redacted_and_rejects_legacy_options(self) -> None:
        first = self.cli()
        second = self.cli()
        self.assertEqual(0, first.returncode)
        self.assertEqual(first.stdout, second.stdout)
        self.assertEqual("", first.stderr)
        self.assertEqual(1, first.stdout.count("\n"))
        self.assertNotIn(" ", first.stdout)

        legacy = subprocess.run([
            sys.executable, str(MODULE_PATH), "status", "--repo", str(self.repo),
            "--manifest", "private-manifest", "--arcane-local-root", "private-root",
        ], capture_output=True, text=True, timeout=10)
        self.assertEqual(2, legacy.returncode)
        self.assertEqual("", legacy.stdout)
        self.assertEqual("invalid ownership command\n", legacy.stderr)
        self.assertNotIn("private", legacy.stderr)

        self.catalog_path.write_text("CATALOG_SECRET malformed", encoding="utf-8")
        invalid = self.cli()
        self.assertEqual(2, invalid.returncode)
        self.assertEqual("ownership status invalid\n", invalid.stderr)
        self.assertNotIn("CATALOG_SECRET", invalid.stdout + invalid.stderr)

    def test_symlinked_git_metadata_and_non_repository_fail_closed(self) -> None:
        metadata = self.repo / "git-metadata"
        (self.repo / ".git").rename(metadata)
        (self.repo / ".git").symlink_to(metadata, target_is_directory=True)
        with self.assertRaisesRegex(ownership.OwnershipError, "unsafe repository"):
            self.status()

    def test_staged_add_has_exact_path_status_evidence(self) -> None:
        (self.project / "added.txt").write_text("added\n", encoding="utf-8")
        self.git("add", "projects/render-project/added.txt")
        report, code = self.status()
        self.assertEqual(1, code)
        self.assertIn({"path": "projects/render-project/added.txt", "status": "A "}, report["projects"][0]["changes"])

    def test_deletion_has_exact_path_status_evidence(self) -> None:
        (self.project / "compose.contract.json").unlink()
        report, code = self.status()
        self.assertEqual(1, code)
        self.assertIn({"path": "projects/render-project/compose.contract.json", "status": " D"}, report["projects"][0]["changes"])

    def test_rename_has_exact_source_and_destination_evidence(self) -> None:
        self.git("mv", "projects/render-project/compose.contract.json", "projects/render-project/contract.json")
        report, code = self.status()
        self.assertEqual(1, code)
        evidence = report["projects"][0]["changes"]
        self.assertIn({"path": "projects/render-project/compose.contract.json", "status": "R-source"}, evidence)
        self.assertIn({"path": "projects/render-project/contract.json", "status": "R-destination"}, evidence)

    def test_staged_rename_with_deleted_destination_has_exact_evidence(self) -> None:
        self.git("mv", "projects/render-project/compose.contract.json", "projects/render-project/contract.json")
        (self.project / "contract.json").unlink()
        report, code = self.status()
        self.assertEqual(1, code)
        evidence = report["projects"][0]["changes"]
        self.assertIn({"path": "projects/render-project/compose.contract.json", "status": "R-source"}, evidence)
        self.assertIn({"path": "projects/render-project/contract.json", "status": " D"}, evidence)

    def test_staged_rename_with_recreated_source_reports_untracked_source(self) -> None:
        source = self.project / "compose.contract.json"
        original = source.read_bytes()
        self.git("mv", "projects/render-project/compose.contract.json", "projects/render-project/contract.json")
        source.write_bytes(original)
        report, code = self.status()
        self.assertEqual(1, code)
        self.assertIn({"path": "projects/render-project/compose.contract.json", "status": "??"}, report["projects"][0]["changes"])

    def test_executable_mode_change_has_exact_path_status_evidence(self) -> None:
        os.chmod(self.project / "compose.yaml", 0o755)
        report, code = self.status()
        self.assertEqual(1, code)
        self.assertIn({"path": "projects/render-project/compose.yaml", "status": " M"}, report["projects"][0]["changes"])

    def test_mode_change_ignores_repository_core_filemode_false(self) -> None:
        self.git("config", "core.filemode", "false")
        os.chmod(self.project / "compose.yaml", 0o755)
        report, code = self.status()
        self.assertEqual(1, code)
        self.assertIn({"path": "projects/render-project/compose.yaml", "status": " M"}, report["projects"][0]["changes"])

    def test_untracked_file_has_exact_redacted_evidence(self) -> None:
        (self.project / "private.txt").write_text("SECRET-VALUE\n", encoding="utf-8")
        report, code = self.status()
        self.assertEqual(1, code)
        self.assertIn({"path": "projects/render-project/private.txt", "status": "??"}, report["projects"][0]["changes"])
        self.assertNotIn("SECRET-VALUE", json.dumps(report))

    def test_ignored_file_has_exact_redacted_evidence(self) -> None:
        (self.project / ".gitignore").write_text("*.env\n", encoding="utf-8")
        self.commit_current_project_as_custom("ignore policy")
        (self.project / "private.env").write_text("TOKEN=hidden\n", encoding="utf-8")
        report, code = self.status()
        self.assertEqual(1, code)
        self.assertIn({"path": "projects/render-project/private.env", "status": "!!"}, report["projects"][0]["changes"])
        self.assertNotIn("TOKEN=hidden", json.dumps(report))

    def test_repository_fsmonitor_helper_is_never_executed(self) -> None:
        helper = self.repo.parent / "fsmonitor-helper"
        marker = self.repo.parent / "fsmonitor-ran"
        helper.write_text("#!/bin/sh\n: > " + str(marker) + "\n", encoding="utf-8")
        helper.chmod(0o700)
        self.git("config", "core.fsmonitor", str(helper))
        self.assertEqual(0, self.status()[1])
        self.assertFalse(marker.exists())

    def test_repository_clean_filter_is_never_executed(self) -> None:
        helper = self.repo.parent / "filter-helper"
        marker = self.repo.parent / "filter-ran"
        helper.write_text("#!/bin/sh\n: > " + str(marker) + "\ncat\n", encoding="utf-8")
        helper.chmod(0o700)
        self.git("config", "filter.tripwire.clean", str(helper))
        self.git("config", "filter.tripwire.required", "true")
        (self.project / ".gitattributes").write_text("compose.yaml filter=tripwire\n", encoding="utf-8")
        report, code = self.status()
        self.assertEqual(1, code)
        self.assertEqual("dirty", report["projects"][0]["state"])
        self.assertFalse(marker.exists())

    def test_enabled_untracked_cache_does_not_mutate_index(self) -> None:
        self.git("update-index", "--untracked-cache")
        index = self.repo / ".git/index"
        before = index.read_bytes()
        self.assertEqual(0, self.status()[1])
        self.assertEqual(before, index.read_bytes())
        self.assertFalse((self.repo / ".git/index.lock").exists())

    def test_restored_exact_bytes_return_to_managed(self) -> None:
        path = self.project / "compose.yaml"
        original = path.read_bytes()
        path.write_bytes(b"changed\n")
        self.assertEqual(1, self.status()[1])
        path.write_bytes(original)
        report, code = self.status()
        self.assertEqual(0, code)
        self.assertEqual("managed", report["projects"][0]["state"])

    def test_control_character_index_path_fails_closed(self) -> None:
        path = self.project / "bad-\n-name"
        path.write_bytes(b"x")
        self.git("add", str(path.relative_to(self.repo)))
        path.unlink()
        with self.assertRaises(ownership.OwnershipError):
            self.status()

    def test_overlong_index_path_fails_closed(self) -> None:
        part = "x" * 180
        path = self.project / part / part / part
        path.parent.mkdir(parents=True)
        path.write_bytes(b"x")
        self.git("add", str(path.relative_to(self.repo)))
        shutil.rmtree(self.project / part)
        with self.assertRaises(ownership.OwnershipError):
            self.status()

    def test_case_colliding_index_project_names_fail_closed(self) -> None:
        blob = self.git("hash-object", "-w", "--stdin",).stdout.strip()
        if not blob:
            blob = self.git("hash-object", "-w", "projects/render-project/compose.yaml").stdout.strip()
        self.git("update-index", "--add", "--cacheinfo", f"100644,{blob},projects/Render-Project/collision")
        with self.assertRaises(ownership.OwnershipError):
            self.status()

    def test_index_file_directly_under_projects_fails_closed(self) -> None:
        blob = self.git("hash-object", "-w", "projects/render-project/compose.yaml").stdout.strip()
        self.git("update-index", "--add", "--cacheinfo", f"100644,{blob},projects/not-a-directory")
        with self.assertRaises(ownership.OwnershipError):
            self.status()

    def test_control_character_project_name_emits_redacted_invalid_record(self) -> None:
        (self.repo / "projects/control-\n-name").mkdir()
        result = self.cli()
        self.assertEqual(2, result.returncode)
        self.assertNotIn("control", result.stdout + result.stderr)

    def test_invalid_utf8_project_name_emits_redacted_invalid_record(self) -> None:
        os.mkdir(os.fsencode(self.repo / "projects") + b"/private-\xff")
        result = self.cli()
        self.assertEqual(2, result.returncode)
        self.assertNotIn("private", result.stdout + result.stderr)

    def test_symlinked_project_file_is_invalid(self) -> None:
        (self.project / "unsafe-link").symlink_to("compose.yaml")
        report, code = self.status()
        self.assertEqual(2, code)
        self.assert_invalid_record(report)

    def test_fifo_project_file_is_invalid_without_blocking(self) -> None:
        os.mkfifo(self.project / "unsafe-fifo")
        started = time.monotonic()
        report, code = self.status()
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(2, code)
        self.assert_invalid_record(report)

    def test_socket_project_file_is_invalid_without_connecting(self) -> None:
        path = self.project / "unsafe-socket"
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(str(path))
        try:
            report, code = self.status()
        finally:
            listener.close()
        self.assertEqual(2, code)
        self.assert_invalid_record(report)

    def test_hardlinked_project_file_is_invalid(self) -> None:
        os.link(self.project / "compose.yaml", self.project / "hardlink.yaml")
        report, code = self.status()
        self.assertEqual(2, code)
        self.assert_invalid_record(report)

    def test_nested_directory_replacement_at_open_boundary_is_invalid(self) -> None:
        nested = self.project / "nested"
        nested.mkdir()
        (nested / "definition.txt").write_text("same\n", encoding="utf-8")
        replacement = self.repo.parent / "nested-replacement"
        replacement.mkdir()
        (replacement / "definition.txt").write_text("same\n", encoding="utf-8")
        project_identity = (self.project.stat().st_dev, self.project.stat().st_ino)
        real_open = ownership.os.open
        swapped = False
        def swapping_open(path, flags, *args, **kwargs):
            nonlocal swapped
            dir_fd = kwargs.get("dir_fd")
            if path == "nested" and dir_fd is not None and (os.fstat(dir_fd).st_dev, os.fstat(dir_fd).st_ino) == project_identity and not swapped:
                swapped = True
                nested.rename(self.repo.parent / "nested-original")
                replacement.rename(nested)
            return real_open(path, flags, *args, **kwargs)
        with mock.patch.object(ownership.os, "open", side_effect=swapping_open):
            report, code = self.status()
        self.assertTrue(swapped)
        self.assertEqual(2, code)
        self.assert_invalid_record(report)

    def test_file_mutation_during_descriptor_read_is_invalid(self) -> None:
        target = self.project / "compose.contract.json"
        target_identity = (target.stat().st_dev, target.stat().st_ino)
        real_read = ownership.os.read
        mutated = False
        def mutating_read(fd, size):
            nonlocal mutated
            chunk = real_read(fd, size)
            info = os.fstat(fd)
            if not mutated and chunk and (info.st_dev, info.st_ino) == target_identity:
                mutated = True
                target.write_bytes(target.read_bytes() + b"x")
            return chunk
        with mock.patch.object(ownership.os, "read", side_effect=mutating_read):
            report, code = self.status()
        self.assertTrue(mutated)
        self.assertEqual(2, code)
        self.assert_invalid_record(report)

    def test_invalid_project_does_not_erase_other_records(self) -> None:
        second = self.create_custom_project("valid-second")
        self.git("add", "projects/valid-second")
        self.git("commit", "-qm", "second project")
        (self.project / "unsafe").symlink_to("compose.yaml")
        report, code = self.status()
        self.assertEqual(2, code)
        self.assertEqual({"render-project", "valid-second"}, {item["name"] for item in report["projects"]})

    def test_known_hosts_symlink_is_rejected_without_following(self) -> None:
        real = self.known_hosts_path.with_name("known-real.json")
        self.known_hosts_path.rename(real)
        self.known_hosts_path.symlink_to(real.name)
        with self.assertRaisesRegex(ownership.OwnershipError, "invalid known-host registry"):
            self.status()

    def test_known_hosts_replacement_at_open_boundary_fails_closed(self) -> None:
        real = self.known_hosts_path.with_name("known-real.json")
        real_open = ownership.os.open
        swapped = False
        def swapping_open(path, flags, *args, **kwargs):
            nonlocal swapped
            if path == self.known_hosts_path.name and not swapped:
                swapped = True
                self.known_hosts_path.rename(real)
                self.known_hosts_path.symlink_to(real.name)
            return real_open(path, flags, *args, **kwargs)
        with mock.patch.object(ownership.os, "open", side_effect=swapping_open):
            with self.assertRaisesRegex(ownership.OwnershipError, "invalid known-host registry"):
                self.status()
        self.assertTrue(swapped)

    def test_catalog_fifo_is_rejected_without_blocking(self) -> None:
        self.catalog_path.unlink()
        os.mkfifo(self.catalog_path)
        started = time.monotonic()
        with self.assertRaisesRegex(ownership.OwnershipError, "invalid bundled catalog"):
            self.status()
        self.assertLess(time.monotonic() - started, 5)

    def test_oversized_known_hosts_is_rejected(self) -> None:
        self.known_hosts_path.write_bytes(b"x" * (ownership.MAX_MANIFEST_BYTES + 1))
        with self.assertRaisesRegex(ownership.OwnershipError, "invalid known-host registry"):
            self.status()

    def test_status_binds_every_git_call_to_retained_repository(self) -> None:
        real_git = ownership._git
        calls = 0

        def assert_retained(repo, arguments, budget):
            nonlocal calls
            calls += 1
            self.assertIsInstance(repo, ownership.GitRepository)
            return real_git(repo, arguments, budget)

        with mock.patch.object(ownership, "_git", side_effect=assert_retained):
            report, exit_code = self.status()

        self.assertGreater(calls, 10)
        self.assertEqual(0, exit_code)
        self.assertEqual("managed", report["projects"][0]["state"])

    def test_git_subprocess_inherits_only_retained_repository_fd(self) -> None:
        fake_bin = self.repo.parent / "fake-bin"
        fake_bin.mkdir()
        fake_git = fake_bin / "git"
        fake_git.write_text(
            "#!/usr/bin/python3\n"
            "import json, os\n"
            "targets = []\n"
            "for name in os.listdir('/proc/self/fd'):\n"
            "    try:\n"
            "        targets.append(os.readlink('/proc/self/fd/' + name))\n"
            "    except OSError:\n"
            "        pass\n"
            "print(json.dumps(targets))\n",
            encoding="utf-8",
        )
        fake_git.chmod(0o700)
        unrelated = tempfile.TemporaryFile()
        try:
            os.set_inheritable(unrelated.fileno(), True)
            unrelated_target = os.readlink(f"/proc/self/fd/{unrelated.fileno()}")
            with mock.patch.dict(os.environ, {"PATH": str(fake_bin)}):
                output = ownership._git(
                    self.repo, ["status"],
                    ownership.GitBudget(time.monotonic() + 5),
                )
        finally:
            unrelated.close()
        inherited = json.loads(output)
        self.assertTrue(any(target.endswith("/repo") for target in inherited))
        self.assertNotIn(unrelated_target, inherited)

    def test_repeated_git_calls_do_not_leak_repository_descriptors(self) -> None:
        fd_root = Path("/proc/self/fd")
        if not fd_root.is_dir():
            self.skipTest("descriptor accounting requires procfs")
        baseline = len(list(fd_root.iterdir()))
        for _ in range(5):
            ownership._git(
                self.repo, ["rev-parse", "--verify", "HEAD"],
                ownership.GitBudget(time.monotonic() + 5),
            )
        self.assertEqual(baseline, len(list(fd_root.iterdir())))

    def test_git_timeout_fails_closed(self) -> None:
        budget = ownership.GitBudget(time.monotonic() + 5)
        with mock.patch.object(ownership.subprocess, "run", side_effect=subprocess.TimeoutExpired("git", 1)):
            with self.assertRaises(ownership.GitError):
                ownership._git(self.repo, ["status", "--porcelain"], budget)

    def test_git_output_bound_fails_closed(self) -> None:
        (self.repo / "untracked-output").write_text("output\n", encoding="utf-8")
        original = ownership.MAX_GIT_OUTPUT
        ownership.MAX_GIT_OUTPUT = 1
        try:
            with self.assertRaises(ownership.GitError):
                ownership._git(self.repo, ["status", "--porcelain", "--untracked-files=all"], ownership.GitBudget(time.monotonic() + 5))
        finally:
            ownership.MAX_GIT_OUTPUT = original

    def test_committed_blob_count_budget_marks_project_invalid(self) -> None:
        original = ownership.MAX_COMMITTED_BLOBS
        ownership.MAX_COMMITTED_BLOBS = 0
        try:
            report, code = self.status()
        finally:
            ownership.MAX_COMMITTED_BLOBS = original
        self.assertEqual(2, code)
        self.assert_invalid_record(report)

    def test_committed_blob_byte_budget_marks_project_invalid(self) -> None:
        original = ownership.MAX_COMMITTED_BYTES
        ownership.MAX_COMMITTED_BYTES = 1
        try:
            report, code = self.status()
        finally:
            ownership.MAX_COMMITTED_BYTES = original
        self.assertEqual(2, code)
        self.assert_invalid_record(report)

    def test_filesystem_file_budget_marks_project_invalid(self) -> None:
        original = ownership.MAX_FS_FILES
        ownership.MAX_FS_FILES = 0
        try:
            report, code = self.status()
        finally:
            ownership.MAX_FS_FILES = original
        self.assertEqual(2, code)
        self.assert_invalid_record(report)

    def test_filesystem_byte_budget_marks_project_invalid(self) -> None:
        original = ownership.MAX_FS_BYTES
        ownership.MAX_FS_BYTES = 1
        try:
            report, code = self.status()
        finally:
            ownership.MAX_FS_BYTES = original
        self.assertEqual(2, code)
        self.assert_invalid_record(report)

    def test_filesystem_entry_budget_fails_closed(self) -> None:
        original = ownership.MAX_FS_ENTRIES
        ownership.MAX_FS_ENTRIES = 0
        try:
            report, code = self.status()
        finally:
            ownership.MAX_FS_ENTRIES = original
        self.assertEqual(2, code)
        self.assertEqual("invalid", report["result"])

    def test_filesystem_deadline_retains_project_record(self) -> None:
        with mock.patch.object(ownership, "FS_TOTAL_SECONDS", -1):
            report, code = self.status()
        self.assertEqual(2, code)
        self.assert_invalid_record(report)

    def test_preflight_consumes_aggregate_git_deadline(self) -> None:
        budget = ownership.GitBudget(time.monotonic() - 1)
        with self.assertRaises(ownership.GitError):
            ownership._validate_repository(self.repo, budget)

    def test_index_entry_budget_is_shared_and_fails_closed(self) -> None:
        original = ownership.MAX_INDEX_ENTRIES
        ownership.MAX_INDEX_ENTRIES = 1
        try:
            with self.assertRaises(ownership.OwnershipError):
                self.status()
        finally:
            ownership.MAX_INDEX_ENTRIES = original

    def test_change_derivation_checks_shared_deadline(self) -> None:
        budget = ownership.GitBudget(time.monotonic() - 1)
        with self.assertRaises(ownership.GitError):
            ownership._derive_changes(Path("projects/render-project"), [], {}, [], set(), budget)

    def test_change_derivation_checks_shared_deadline_repeatedly(self) -> None:
        class ExpiringBudget:
            calls = 0
            def remaining(self):
                self.calls += 1
                if self.calls > 5:
                    raise ownership.GitError("git work budget exceeded")
                return 1.0
        worktree = [(f"f{index:02d}", False, b"x") for index in range(20)]
        budget = ExpiringBudget()
        with self.assertRaisesRegex(ownership.GitError, "git work budget exceeded"):
            ownership._derive_changes(
                ownership.PurePosixPath("projects/render-project"),
                [], {}, worktree, set(), budget,
            )
        self.assertEqual(6, budget.calls)

    def test_rename_matching_uses_bounded_comparisons(self) -> None:
        count = 32
        committed = [
            (f"s{index:02d}", False, f"content-{index}".encode("ascii"))
            for index in range(count)
        ]
        index_entries = {}
        worktree = []
        for index, (_source, _executable, content) in enumerate(committed):
            destination = f"d{count - index - 1:02d}"
            index_entries[destination] = ownership.IndexEntry(
                "100644", ownership._blob_object_id(content, 40)
            )
            worktree.append((destination, False, content))
        comparisons = 0
        real_eq = ownership.IndexEntry.__eq__
        def counting_eq(left, right):
            nonlocal comparisons
            comparisons += 1
            return real_eq(left, right)
        with mock.patch.object(ownership.IndexEntry, "__eq__", counting_eq):
            changes = ownership._derive_changes(
                ownership.PurePosixPath("projects/render-project"),
                committed, index_entries, worktree, set(),
                ownership.GitBudget(time.monotonic() + 5),
            )
        self.assertEqual(count * 2, len(changes))
        self.assertLessEqual(comparisons, count * 4)

    def test_index_special_mode_fails_closed(self) -> None:
        tree = self.git("write-tree").stdout.strip()
        self.git("update-index", "--add", "--cacheinfo", f"160000,{tree},projects/submodule/project.metadata.json")
        with self.assertRaises(ownership.OwnershipError):
            self.status()

    def test_final_index_race_invalidates_all_records(self) -> None:
        second = self.create_custom_project("race-second")
        self.git("add", "projects/race-second")
        self.git("commit", "-qm", "second")
        real_verify = ownership._open_directory_at
        calls = 0
        def mutate_at_final(start_fd, parts, message):
            nonlocal calls
            result = real_verify(start_fd, parts, message)
            if tuple(parts) == ("projects",):
                calls += 1
                if calls == 2:
                    self.git("update-index", "--chmod=+x", "projects/render-project/compose.yaml")
            return result
        with mock.patch.object(ownership, "_open_directory_at", side_effect=mutate_at_final):
            report, code = self.status()
        self.assertEqual(2, code)
        self.assertEqual({"invalid"}, {item["state"] for item in report["projects"]})

    def test_exact_catalog_match_is_managed(self) -> None:
        report, exit_code = self.status()

        self.assertEqual(0, exit_code)
        self.assertEqual("clean", report["result"])
        self.assertEqual(1, len(report["projects"]))
        project = report["projects"][0]
        self.assertEqual("catalog-project", project["ownership"])
        self.assertEqual("managed", project["state"])
        self.assertEqual({
            "id": "render-project",
            "version": "1",
            "digest": self.rendered.catalog_project_digest,
        }, project["catalog"])
        self.assertEqual(
            self.rendered.desired_configuration_sha256,
            project["desired_configuration_sha256"],
        )
        self.assertNotIn("arcane_local_root", json.dumps(report))
        self.assertNotIn("projects/managed", json.dumps(report))


if __name__ == "__main__":
    unittest.main()
