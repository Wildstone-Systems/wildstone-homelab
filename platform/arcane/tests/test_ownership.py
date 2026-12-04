from __future__ import annotations

import importlib.util
import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

PROJECT = Path(__file__).resolve().parents[1]
MODULE_PATH = PROJECT / "ownership.py"
FIXTURE = PROJECT / "ownership.fixture.json"

spec = importlib.util.spec_from_file_location("arcane_ownership", MODULE_PATH)
assert spec is not None and spec.loader is not None
ownership = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = ownership
spec.loader.exec_module(ownership)


def fixture_data() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


class OwnershipManifestTests(unittest.TestCase):
    def parse(self, data: object, repo: Path | None = None):
        if repo is None:
            repo = Path(tempfile.mkdtemp())
        return ownership.OwnershipManifest.from_json(
            json.dumps(data).encode("utf-8"), repo
        )

    def test_accepts_valid_schema_v1_fixture(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            manifest = ownership.OwnershipManifest.from_json(
                FIXTURE.read_bytes(), Path(directory)
            )

        self.assertEqual(1, manifest.schema_version)
        self.assertEqual("projects/managed", manifest.managed_root.as_posix())
        self.assertEqual(1, len(manifest.projects))
        self.assertEqual("managed-fixture", manifest.projects[0].name)

    def test_requires_exact_schema_keys(self) -> None:
        data = fixture_data()
        data["unexpected"] = "must fail closed"
        with self.assertRaisesRegex(ownership.OwnershipError, "invalid ownership manifest"):
            self.parse(data)

        data = fixture_data()
        data["projects"][0]["unexpected"] = True
        with self.assertRaisesRegex(ownership.OwnershipError, "invalid ownership manifest"):
            self.parse(data)

        data = fixture_data()
        del data["managed_root"]
        with self.assertRaisesRegex(ownership.OwnershipError, "invalid ownership manifest"):
            self.parse(data)

    def test_rejects_managed_path_escape_and_noncanonical_forms(self) -> None:
        invalid = [
            "", ".", "..", "../escape", "/absolute", "a//b", "a/./b",
            "a/../b", "a\\b", "nul\u0000path", "trailing/", "/",
        ]
        for path in invalid:
            with self.subTest(path=repr(path)):
                data = fixture_data()
                data["projects"][0]["relative_path"] = path
                with self.assertRaises(ownership.OwnershipError):
                    self.parse(data)

    def test_fixture_digest_uses_canonical_inventory_helper(self) -> None:
        expected = ownership.canonical_project_digest(
            [("compose.yaml", False, b"services: {}\n")]
        )
        self.assertEqual(
            fixture_data()["projects"][0]["baseline_sha256"], expected
        )

    def test_rejects_duplicate_overlapping_and_case_colliding_entries(self) -> None:
        for second in [
            {"name": "managed-fixture", "relative_path": "other"},
            {"name": "other", "relative_path": "MANAGED-FIXTURE"},
            {"name": "other", "relative_path": "managed-fixture/nested"},
            {"name": "other", "relative_path": "MANAGED-FIXTURE/nested"},
        ]:
            with self.subTest(second=second):
                data = fixture_data()
                item = dict(data["projects"][0])
                item.update(second)
                data["projects"].append(item)
                with self.assertRaises(ownership.OwnershipError):
                    self.parse(data)

    def test_rejects_invalid_digest_names_hosts_and_bounds_without_echo(self) -> None:
        mutations = [
            ("baseline_sha256", "A" * 64),
            ("baseline_sha256", "0" * 63),
            ("name", "e\u0301"),
            ("name", "bad\nname"),
            ("designated_host", "UPPER.example.invalid"),
            ("relative_path", "/secret-value-that-must-not-echo"),
        ]
        for key, value in mutations:
            with self.subTest(key=key, value=repr(value)):
                data = fixture_data()
                data["projects"][0][key] = value
                with self.assertRaises(ownership.OwnershipError) as caught:
                    self.parse(data)
                self.assertEqual("invalid ownership manifest", str(caught.exception))
        with self.assertRaises(ownership.OwnershipError):
            ownership.OwnershipManifest.from_json(b"{" + b"x" * 70_000, Path("/"))

        data = fixture_data()
        data["projects"] = data["projects"] * (ownership.MAX_PROJECTS + 1)
        with self.assertRaises(ownership.OwnershipError):
            self.parse(data)

        data = fixture_data()
        data["projects"][0]["relative_path"] = "/".join(["a"] * (ownership.MAX_DEPTH + 1))
        with self.assertRaises(ownership.OwnershipError):
            self.parse(data)

        duplicate_json = b'{"schema_version":1,"schema_version":1}'
        with self.assertRaises(ownership.OwnershipError):
            ownership.OwnershipManifest.from_json(duplicate_json, Path("/"))

    def test_rejects_overlapping_roots_and_symlinked_components(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory) / "repo"
            managed = repo / "projects" / "managed"
            managed.mkdir(parents=True)
            data = fixture_data()
            data["arcane_local_root"] = str(managed / "local")
            with self.assertRaises(ownership.OwnershipError):
                self.parse(data, repo)

            data["arcane_local_root"] = str(managed / "managed-fixture")
            with self.assertRaises(ownership.OwnershipError):
                self.parse(data, repo)

            outside = Path(directory) / "outside"
            outside.mkdir()
            (managed / "managed-fixture").symlink_to(outside, target_is_directory=True)
            data["arcane_local_root"] = str(Path(directory) / "local")
            with self.assertRaises(ownership.OwnershipError):
                self.parse(data, repo)

    def test_rejects_same_project_declared_under_managed_and_local_roots(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory) / "repo"
            project = repo / "projects" / "managed" / "managed-fixture"
            project.mkdir(parents=True)
            data = fixture_data()
            data["arcane_local_root"] = str(project)

            with self.assertRaisesRegex(
                ownership.OwnershipError, "invalid ownership manifest"
            ):
                self.parse(data, repo)


class OwnershipReporterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        base = Path(self.temporary.name)
        self.repo = base / "repo"
        self.local = base / "arcane-local"
        self.project = self.repo / "projects" / "managed" / "demo"
        self.manifest_path = self.repo / "platform" / "arcane" / "ownership.json"
        self.project.mkdir(parents=True)
        self.local.mkdir()
        self.manifest_path.parent.mkdir(parents=True)
        (self.project / "compose.yaml").write_text("services: {}\n", encoding="utf-8")
        self.git("init", "-q")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "user.name", "Arcane Test")
        baseline = ownership.canonical_project_digest(
            [("compose.yaml", False, b"services: {}\n")]
        )
        self.manifest = {
            "schema_version": 1,
            "managed_root": "projects/managed",
            "arcane_local_root": str(self.local),
            "projects": [{
                "name": "demo",
                "relative_path": "demo",
                "designated_host": "primary.example.invalid",
                "baseline_sha256": baseline,
            }],
        }
        self.write_manifest()
        self.git("add", ".")
        self.git("commit", "-qm", "fixture")

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def git(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *arguments], cwd=self.repo, check=True,
            capture_output=True, text=True, timeout=5,
        )

    def write_manifest(self) -> None:
        self.manifest_path.write_text(
            json.dumps(self.manifest, sort_keys=True) + "\n", encoding="utf-8"
        )

    def status(self):
        return ownership.build_report(self.repo, self.manifest_path, self.local)

    def assert_cli_managed_path_invalid(self, forbidden: bytes) -> None:
        command = [
            sys.executable, str(MODULE_PATH), "status", "--repo", str(self.repo),
            "--manifest", str(self.manifest_path),
            "--arcane-local-root", str(self.local),
        ]
        result = subprocess.run(
            command, check=False, capture_output=True, timeout=5
        )
        self.assertEqual(2, result.returncode)
        self.assertNotIn(b"Traceback", result.stderr)
        self.assertNotIn(forbidden, result.stdout + result.stderr)
        self.assertEqual(b"ownership status invalid\n", result.stderr)
        report = json.loads(result.stdout.decode("utf-8"))
        self.assertEqual("invalid", report["result"])
        self.assertEqual(1, len(report["projects"]))
        self.assertEqual("demo", report["projects"][0]["name"])
        self.assertEqual("invalid", report["projects"][0]["state"])
        self.assertIsNone(report["projects"][0]["observed_sha256"])

    def test_overlong_managed_worktree_path_fails_closed_in_cli(self) -> None:
        part = "worktree-" + "w" * 171
        directory = self.project / part / part / part
        directory.mkdir(parents=True)
        (directory / "file").write_bytes(b"x")

        self.assert_cli_managed_path_invalid(b"w" * 100)

    def test_control_character_managed_index_path_fails_closed_in_cli(self) -> None:
        name = "index-\n-private"
        (self.project / name).write_bytes(b"x")
        self.git("add", f"projects/managed/demo/{name}")

        self.assert_cli_managed_path_invalid(name.encode("utf-8"))

    def test_control_character_committed_path_fails_closed_in_cli(self) -> None:
        name = "committed-\n-private"
        (self.project / name).write_bytes(b"x")
        self.git("add", f"projects/managed/demo/{name}")
        self.git("commit", "-qm", "unsafe committed path fixture")

        self.assert_cli_managed_path_invalid(name.encode("utf-8"))

    def test_manifest_reader_rejects_symlink_without_following(self) -> None:
        real = self.manifest_path.with_name("real.json")
        self.manifest_path.rename(real)
        self.manifest_path.symlink_to(real.name)
        repo_fd = os.open(self.repo, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, repo_fd)

        with self.assertRaisesRegex(ownership.OwnershipError, "invalid ownership manifest"):
            ownership._read_manifest_at(
                repo_fd, ownership.PurePosixPath("platform/arcane/ownership.json")
            )

    def test_status_opens_manifest_exactly_once_with_nofollow(self) -> None:
        calls: list[int] = []
        real_open = os.open

        def recording_open(path, flags, *args, **kwargs):
            if path == "ownership.json":
                calls.append(flags)
            return real_open(path, flags, *args, **kwargs)

        with mock.patch.object(ownership.os, "open", side_effect=recording_open):
            self.assertEqual(0, self.status()[1])

        self.assertEqual(1, len(calls))
        self.assertTrue(calls[0] & os.O_NOFOLLOW)
        self.assertTrue(calls[0] & os.O_NONBLOCK)

    def test_manifest_replacement_at_open_boundary_fails_closed(self) -> None:
        real = self.manifest_path.with_name("real.json")
        real_open = os.open
        swapped = False

        def swapping_open(path, flags, *args, **kwargs):
            nonlocal swapped
            if path == "ownership.json" and not swapped:
                swapped = True
                self.manifest_path.rename(real)
                self.manifest_path.symlink_to(real.name)
            return real_open(path, flags, *args, **kwargs)

        with mock.patch.object(ownership.os, "open", side_effect=swapping_open):
            with self.assertRaisesRegex(ownership.OwnershipError, "invalid ownership manifest"):
                self.status()

        self.assertTrue(swapped)

    def test_manifest_reader_rejects_fifo_socket_and_oversize_without_blocking(self) -> None:
        repo_fd = os.open(self.repo, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, repo_fd)
        relative = ownership.PurePosixPath("platform/arcane/ownership.json")

        self.manifest_path.unlink()
        os.mkfifo(self.manifest_path)
        with self.assertRaisesRegex(ownership.OwnershipError, "invalid ownership manifest"):
            ownership._read_manifest_at(repo_fd, relative)
        self.manifest_path.unlink()

        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(listener.close)
        listener.bind(str(self.manifest_path))
        with self.assertRaisesRegex(ownership.OwnershipError, "invalid ownership manifest"):
            ownership._read_manifest_at(repo_fd, relative)
        self.manifest_path.unlink()

        with self.manifest_path.open("wb") as handle:
            handle.truncate(ownership.MAX_MANIFEST_BYTES + 1)
        with self.assertRaisesRegex(ownership.OwnershipError, "invalid ownership manifest"):
            ownership._read_manifest_at(repo_fd, relative)

    def test_manifest_reader_rejects_device_when_creation_is_permitted(self) -> None:
        self.manifest_path.unlink()
        try:
            os.mknod(self.manifest_path, stat.S_IFCHR | 0o600, os.makedev(1, 3))
        except PermissionError:
            self.skipTest("device creation requires CAP_MKNOD")
        repo_fd = os.open(self.repo, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, repo_fd)
        with self.assertRaisesRegex(ownership.OwnershipError, "invalid ownership manifest"):
            ownership._read_manifest_at(
                repo_fd, ownership.PurePosixPath("platform/arcane/ownership.json")
            )

    def test_clean_committed_project_is_wildstone_managed(self) -> None:
        report, exit_code = self.status()

        self.assertEqual(0, exit_code)
        self.assertEqual("clean", report["result"])
        self.assertEqual("wildstone-managed", report["projects"][0]["ownership"])
        self.assertEqual("clean", report["projects"][0]["state"])
        self.assertEqual([], report["projects"][0]["changes"])

    def test_uncommitted_managed_edit_is_modified(self) -> None:
        secret = "ARCANE_PASSWORD=do-not-emit"
        (self.project / "compose.yaml").write_text(secret + "\n", encoding="utf-8")

        report, exit_code = self.status()

        self.assertEqual(1, exit_code)
        self.assertEqual("modified", report["result"])
        project = report["projects"][0]
        self.assertEqual("modified", project["state"])
        self.assertEqual(
            [{"path": "projects/managed/demo/compose.yaml", "status": " M"}],
            project["changes"],
        )
        self.assertNotIn(secret, json.dumps(report, sort_keys=True))

    def test_untracked_file_is_modified_even_when_ignored(self) -> None:
        (self.project / ".gitignore").write_text("*.env\n", encoding="utf-8")
        self.git("add", str(self.project / ".gitignore"))
        self.git("commit", "-qm", "ignore fixture")
        # Keep the baseline aligned with HEAD for this fixture commit.
        committed = [
            (".gitignore", False, b"*.env\n"),
            ("compose.yaml", False, b"services: {}\n"),
        ]
        self.manifest["projects"][0]["baseline_sha256"] = ownership.canonical_project_digest(committed)
        self.write_manifest()
        self.git("add", str(self.manifest_path))
        self.git("commit", "-qm", "update baseline")
        (self.project / "private.env").write_text("TOKEN=do-not-emit\n", encoding="utf-8")

        report, exit_code = self.status()

        self.assertEqual(1, exit_code)
        self.assertEqual("modified", report["projects"][0]["state"])
        self.assertIn(
            {"path": "projects/managed/demo/private.env", "status": "!!"},
            report["projects"][0]["changes"],
        )
        self.assertNotIn("TOKEN=do-not-emit", json.dumps(report))

    def test_staged_edit_has_exact_path_status_evidence(self) -> None:
        (self.project / "compose.yaml").write_text("staged\n", encoding="utf-8")
        self.git("add", "projects/managed/demo/compose.yaml")
        report, exit_code = self.status()
        self.assertEqual(1, exit_code)
        self.assertEqual(
            [{"path": "projects/managed/demo/compose.yaml", "status": "M "}],
            report["projects"][0]["changes"],
        )

    def test_deletion_has_exact_path_status_evidence(self) -> None:
        (self.project / "compose.yaml").unlink()
        report, exit_code = self.status()
        self.assertEqual(1, exit_code)
        self.assertEqual(
            [{"path": "projects/managed/demo/compose.yaml", "status": " D"}],
            report["projects"][0]["changes"],
        )

    def test_rename_has_exact_source_and_destination_evidence(self) -> None:
        self.git("mv", "projects/managed/demo/compose.yaml", "projects/managed/demo/stack.yaml")
        report, exit_code = self.status()
        self.assertEqual(1, exit_code)
        self.assertEqual(
            [
                {"path": "projects/managed/demo/compose.yaml", "status": "R-source"},
                {"path": "projects/managed/demo/stack.yaml", "status": "R-destination"},
            ],
            report["projects"][0]["changes"],
        )

    def test_staged_rename_with_deleted_destination_has_exact_evidence(self) -> None:
        self.git(
            "mv",
            "projects/managed/demo/compose.yaml",
            "projects/managed/demo/stack.yaml",
        )
        (self.project / "stack.yaml").unlink()

        report, exit_code = self.status()

        self.assertEqual(1, exit_code)
        self.assertEqual(
            [
                {"path": "projects/managed/demo/compose.yaml", "status": "R-source"},
                {"path": "projects/managed/demo/stack.yaml", "status": " D"},
                {"path": "projects/managed/demo/stack.yaml", "status": "R-destination"},
            ],
            report["projects"][0]["changes"],
        )

    def test_staged_rename_with_recreated_source_reports_untracked_source(self) -> None:
        self.git(
            "mv",
            "projects/managed/demo/compose.yaml",
            "projects/managed/demo/stack.yaml",
        )
        (self.project / "compose.yaml").write_text(
            "source replacement\n", encoding="utf-8"
        )

        report, exit_code = self.status()

        self.assertEqual(1, exit_code)
        self.assertEqual(
            [
                {"path": "projects/managed/demo/compose.yaml", "status": "??"},
                {"path": "projects/managed/demo/compose.yaml", "status": "R-source"},
                {"path": "projects/managed/demo/stack.yaml", "status": "R-destination"},
            ],
            report["projects"][0]["changes"],
        )

    def test_executable_mode_change_has_exact_path_status_evidence(self) -> None:
        os.chmod(self.project / "compose.yaml", 0o755)
        report, exit_code = self.status()
        self.assertEqual(1, exit_code)
        self.assertEqual(
            [{"path": "projects/managed/demo/compose.yaml", "status": " M"}],
            report["projects"][0]["changes"],
        )

    def test_mode_change_ignores_repository_core_filemode_false(self) -> None:
        self.git("config", "core.filemode", "false")
        os.chmod(self.project / "compose.yaml", 0o755)

        report, exit_code = self.status()

        self.assertEqual(1, exit_code)
        self.assertEqual("modified", report["projects"][0]["state"])
        self.assertEqual(
            [{"path": "projects/managed/demo/compose.yaml", "status": " M"}],
            report["projects"][0]["changes"],
        )

    def test_repository_fsmonitor_helper_is_never_executed(self) -> None:
        helper = self.repo.parent / "fsmonitor-helper"
        marker = self.repo.parent / "fsmonitor-ran"
        helper.write_text(
            "#!/bin/sh\n: > " + str(marker) + "\nprintf '\\n'\n",
            encoding="utf-8",
        )
        helper.chmod(0o700)
        self.git("config", "core.fsmonitor", str(helper))
        (self.project / "compose.yaml").write_text("modified\n", encoding="utf-8")

        report, exit_code = self.status()

        self.assertEqual(1, exit_code)
        self.assertEqual("modified", report["projects"][0]["state"])
        self.assertEqual(
            [{"path": "projects/managed/demo/compose.yaml", "status": " M"}],
            report["projects"][0]["changes"],
        )
        self.assertFalse(marker.exists())

    def test_repository_clean_filter_is_never_executed(self) -> None:
        attributes = b"compose.yaml filter=tripwire\n"
        (self.project / ".gitattributes").write_bytes(attributes)
        self.manifest["projects"][0]["baseline_sha256"] = (
            ownership.canonical_project_digest([
                (".gitattributes", False, attributes),
                ("compose.yaml", False, b"services: {}\n"),
            ])
        )
        self.write_manifest()
        self.git("add", ".")
        self.git("commit", "-qm", "filter fixture")

        helper = self.repo.parent / "clean-filter-helper"
        marker = self.repo.parent / "clean-filter-ran"
        helper.write_text(
            "#!/bin/sh\n: > " + str(marker) + "\ncat\n",
            encoding="utf-8",
        )
        helper.chmod(0o700)
        self.git("config", "filter.tripwire.clean", str(helper))
        self.git("config", "filter.tripwire.required", "true")
        (self.project / "compose.yaml").write_text("services: []\n", encoding="utf-8")

        report, exit_code = self.status()

        self.assertEqual(1, exit_code)
        self.assertEqual("modified", report["projects"][0]["state"])
        self.assertIn(
            {"path": "projects/managed/demo/compose.yaml", "status": " M"},
            report["projects"][0]["changes"],
        )
        self.assertFalse(marker.exists())

    def test_index_change_during_scan_never_returns_clean(self) -> None:
        real_index_evidence = ownership._index_evidence
        observations = 0

        def mutate_after_first_observation(repo, project_path, budget):
            nonlocal observations
            evidence = real_index_evidence(repo, project_path, budget)
            observations += 1
            if observations == 1:
                self.git(
                    "update-index", "--chmod=+x",
                    "projects/managed/demo/compose.yaml",
                )
            return evidence

        with mock.patch.object(
            ownership, "_index_evidence", side_effect=mutate_after_first_observation
        ):
            report, exit_code = self.status()

        self.assertEqual(2, observations)
        self.assertEqual(2, exit_code)
        self.assertEqual("invalid", report["result"])
        self.assertEqual("invalid", report["projects"][0]["state"])
        self.assertIsNone(report["projects"][0]["observed_sha256"])

    def test_enabled_untracked_cache_does_not_mutate_index(self) -> None:
        self.git("update-index", "--untracked-cache")
        index = self.repo / ".git" / "index"
        before_bytes = index.read_bytes()
        before_mtime = index.stat().st_mtime_ns
        (self.project / "untracked.yaml").write_text("services: {}\n", encoding="utf-8")

        report, exit_code = self.status()

        self.assertEqual(1, exit_code)
        self.assertEqual("modified", report["result"])
        self.assertEqual(before_bytes, index.read_bytes())
        self.assertEqual(before_mtime, index.stat().st_mtime_ns)
        self.assertFalse((self.repo / ".git" / "index.lock").exists())

    def test_restored_exact_bytes_return_to_clean(self) -> None:
        path = self.project / "compose.yaml"
        path.write_text("changed\n", encoding="utf-8")
        self.assertEqual(1, self.status()[1])
        path.write_bytes(b"services: {}\n")
        report, exit_code = self.status()
        self.assertEqual(0, exit_code)
        self.assertEqual("clean", report["result"])

    def test_committed_change_without_baseline_update_is_invalid(self) -> None:
        (self.project / "compose.yaml").write_text("changed and committed\n", encoding="utf-8")
        self.git("add", "projects/managed/demo/compose.yaml")
        self.git("commit", "-qm", "change without baseline")

        report, exit_code = self.status()

        self.assertEqual(2, exit_code)
        self.assertEqual("invalid", report["result"])
        self.assertEqual("invalid-baseline", report["projects"][0]["state"])

    def test_uncommitted_manifest_edit_is_invalid_input(self) -> None:
        self.manifest["projects"][0]["baseline_sha256"] = "0" * 64
        self.write_manifest()
        with self.assertRaisesRegex(ownership.OwnershipError, "differs from HEAD"):
            self.status()

    def test_staged_manifest_edit_with_head_worktree_is_invalid(self) -> None:
        self.manifest["projects"][0]["baseline_sha256"] = "0" * 64
        self.write_manifest()
        self.git("add", "platform/arcane/ownership.json")
        head_manifest = self.git(
            "show", "HEAD:platform/arcane/ownership.json"
        ).stdout.encode("utf-8")
        self.manifest_path.write_bytes(head_manifest)
        status = self.git("status", "--short", "platform/arcane/ownership.json").stdout
        self.assertTrue(status.startswith("MM "), status)

        command = [
            sys.executable, str(MODULE_PATH), "status", "--repo", str(self.repo),
            "--manifest", str(self.manifest_path),
            "--arcane-local-root", str(self.local),
        ]
        result = subprocess.run(
            command, check=False, capture_output=True, text=True, timeout=5
        )

        self.assertEqual(2, result.returncode)
        self.assertEqual(
            {"projects": [], "result": "invalid", "schema_version": 1},
            json.loads(result.stdout),
        )
        self.assertEqual("ownership status invalid\n", result.stderr)

    def test_arcane_local_project_is_reported_separately(self) -> None:
        local_project = self.local / "experiment"
        local_project.mkdir()
        (local_project / "compose.yaml").write_text("services: {}\n", encoding="utf-8")

        report, exit_code = self.status()

        self.assertEqual(0, exit_code)
        local = next(item for item in report["projects"] if item["ownership"] == "arcane-local")
        self.assertEqual("experiment", local["name"])
        self.assertIsNone(local["baseline_sha256"])
        self.assertEqual([], local["changes"])

    def test_arcane_local_name_collision_with_managed_project_is_invalid(self) -> None:
        local_project = self.local / "demo"
        local_project.mkdir()
        (local_project / "compose.yaml").write_text("services: {}\n", encoding="utf-8")

        first, first_exit = self.status()
        second, second_exit = self.status()

        self.assertEqual(2, first_exit)
        self.assertEqual(2, second_exit)
        self.assertEqual(first, second)
        self.assertEqual(2, len(first["projects"]))
        managed = next(
            item for item in first["projects"]
            if item["ownership"] == "wildstone-managed"
        )
        local = next(
            item for item in first["projects"]
            if item["ownership"] == "arcane-local"
        )
        self.assertEqual("demo", managed["name"])
        self.assertEqual("clean", managed["state"])
        self.assertEqual("demo", local["name"])
        self.assertEqual("invalid", local["state"])
        self.assertIsNone(local["observed_sha256"])
        self.assertEqual([], local["changes"])

    def test_arcane_local_casefold_collision_with_managed_name_is_invalid(self) -> None:
        local_project = self.local / "Demo"
        local_project.mkdir()
        (local_project / "compose.yaml").write_text("services: {}\n", encoding="utf-8")

        report, exit_code = self.status()

        self.assertEqual(2, exit_code)
        local = next(item for item in report["projects"] if item["ownership"] == "arcane-local")
        self.assertEqual("Demo", local["name"])
        self.assertEqual("invalid", local["state"])
        self.assertIsNone(local["observed_sha256"])

    def test_arcane_local_collision_with_managed_relative_path_is_invalid(self) -> None:
        self.manifest["projects"][0]["name"] = "managed-demo"
        self.write_manifest()
        self.git("add", "platform/arcane/ownership.json")
        self.git("commit", "-qm", "distinct managed name fixture")
        local_project = self.local / "demo"
        local_project.mkdir()
        (local_project / "compose.yaml").write_text("services: {}\n", encoding="utf-8")

        report, exit_code = self.status()

        self.assertEqual(2, exit_code)
        managed = next(
            item for item in report["projects"]
            if item["ownership"] == "wildstone-managed"
        )
        local = next(
            item for item in report["projects"] if item["ownership"] == "arcane-local"
        )
        self.assertEqual("managed-demo", managed["name"])
        self.assertEqual("clean", managed["state"])
        self.assertEqual("invalid", local["state"])
        self.assertIsNone(local["observed_sha256"])

    def test_invalid_utf8_arcane_local_name_emits_redacted_invalid_record(self) -> None:
        invalid_name = b"invalid-\xff-name"
        os.mkdir(os.path.join(os.fsencode(self.local), invalid_name))
        command = [
            sys.executable, str(MODULE_PATH), "status", "--repo", str(self.repo),
            "--manifest", str(self.manifest_path),
            "--arcane-local-root", str(self.local),
        ]

        result = subprocess.run(
            command, check=False, capture_output=True, timeout=5
        )

        self.assertEqual(2, result.returncode)
        self.assertNotIn(invalid_name, result.stdout + result.stderr)
        self.assertNotIn(b"Traceback", result.stderr)
        self.assertEqual(b"ownership status invalid\n", result.stderr)
        report = json.loads(result.stdout.decode("utf-8"))
        self.assertEqual("invalid", report["result"])
        local = next(item for item in report["projects"] if item["ownership"] == "arcane-local")
        self.assertRegex(local["name"], r"^invalid-local-[0-9a-f]{12}$")
        self.assertEqual(local["name"], local["relative_path"])
        self.assertEqual("invalid", local["state"])
        self.assertIsNone(local["observed_sha256"])

    def test_control_character_arcane_local_name_emits_redacted_invalid_record(self) -> None:
        control_name = b"control-\n-name"
        os.mkdir(os.path.join(os.fsencode(self.local), control_name))
        command = [
            sys.executable, str(MODULE_PATH), "status", "--repo", str(self.repo),
            "--manifest", str(self.manifest_path),
            "--arcane-local-root", str(self.local),
        ]

        result = subprocess.run(
            command, check=False, capture_output=True, timeout=5
        )

        self.assertEqual(2, result.returncode)
        self.assertNotIn(control_name, result.stdout + result.stderr)
        self.assertNotIn(b"Traceback", result.stderr)
        self.assertEqual(b"ownership status invalid\n", result.stderr)
        report = json.loads(result.stdout.decode("utf-8"))
        local = next(item for item in report["projects"] if item["ownership"] == "arcane-local")
        self.assertRegex(local["name"], r"^invalid-local-[0-9a-f]{12}$")
        self.assertEqual(local["name"], local["relative_path"])
        self.assertEqual("invalid", local["state"])
        self.assertIsNone(local["observed_sha256"])

    def test_unsafe_arcane_local_project_emits_full_invalid_record(self) -> None:
        (self.local / "experiment").symlink_to(self.project, target_is_directory=True)

        report, exit_code = self.status()

        self.assertEqual(2, exit_code)
        local = next(item for item in report["projects"] if item["ownership"] == "arcane-local")
        self.assertEqual(
            {
                "baseline_sha256", "changes", "designated_host", "name",
                "observed_sha256", "ownership", "relative_path", "state",
            },
            set(local),
        )
        self.assertEqual("experiment", local["name"])
        self.assertEqual("invalid", local["state"])
        self.assertIsNone(local["observed_sha256"])

    def test_arcane_local_component_replacement_at_open_boundary_fails_closed(self) -> None:
        experiment = self.local / "experiment"
        experiment.mkdir()
        (experiment / "compose.yaml").write_text("services: {}\n", encoding="utf-8")
        backup = self.local / "experiment-backup"
        real_open = os.open
        swapped = False

        def swapping_open(path, flags, *args, **kwargs):
            nonlocal swapped
            if path == "experiment" and flags & os.O_DIRECTORY and not swapped:
                swapped = True
                experiment.rename(backup)
                experiment.symlink_to(self.project, target_is_directory=True)
            return real_open(path, flags, *args, **kwargs)

        with mock.patch.object(ownership.os, "open", side_effect=swapping_open):
            report, exit_code = self.status()

        self.assertTrue(swapped)
        self.assertEqual(2, exit_code)
        local = next(item for item in report["projects"] if item["name"] == "experiment")
        self.assertEqual("invalid", local["state"])
        self.assertIsNone(local["observed_sha256"])

    def test_arcane_local_recreation_after_scan_fails_closed_without_fd_leak(self) -> None:
        experiment = self.local / "experiment"
        experiment.mkdir()
        (experiment / "compose.yaml").write_text("services: {}\n", encoding="utf-8")
        original_identity = experiment.stat()
        backup = self.local / "experiment-final-backup"
        replacement = self.repo.parent / "local-final-replacement"
        replacement.mkdir()
        (replacement / "compose.yaml").write_text(
            "LOCAL_RECREATION_SECRET=never-read\n", encoding="utf-8"
        )
        fd_directory = Path("/proc/self/fd")
        baseline_fds = len(list(fd_directory.iterdir())) if fd_directory.is_dir() else None
        real_inventory = ownership._worktree_inventory_fd
        swapped = False

        def swap_after_local_scan(root_fd, budget):
            nonlocal swapped
            inventory = real_inventory(root_fd, budget)
            info = os.fstat(root_fd)
            if (
                not swapped
                and (info.st_dev, info.st_ino)
                == (original_identity.st_dev, original_identity.st_ino)
            ):
                swapped = True
                experiment.rename(backup)
                replacement.rename(experiment)
            return inventory

        with mock.patch.object(
            ownership, "_worktree_inventory_fd", side_effect=swap_after_local_scan
        ):
            report, exit_code = self.status()

        self.assertTrue(swapped)
        self.assertEqual(2, exit_code)
        local = next(item for item in report["projects"] if item["name"] == "experiment")
        self.assertEqual("invalid", local["state"])
        self.assertIsNone(local["observed_sha256"])
        self.assertNotIn("LOCAL_RECREATION_SECRET", json.dumps(report))
        if baseline_fds is not None:
            self.assertEqual(baseline_fds, len(list(fd_directory.iterdir())))

    def test_symlink_fifo_socket_and_submodule_projects_fail_closed(self) -> None:
        unsafe = self.project / "unsafe"

        unsafe.symlink_to("compose.yaml")
        report, exit_code = self.status()
        self.assertEqual(2, exit_code)
        self.assertEqual("invalid", report["projects"][0]["state"])
        unsafe.unlink()

        os.mkfifo(unsafe)
        report, exit_code = self.status()
        self.assertEqual(2, exit_code)
        self.assertEqual("invalid", report["projects"][0]["state"])
        unsafe.unlink()

        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(str(unsafe))
        try:
            report, exit_code = self.status()
        finally:
            listener.close()
        self.assertEqual(2, exit_code)
        self.assertEqual("invalid", report["projects"][0]["state"])
        unsafe.unlink()

        head = self.git("rev-parse", "HEAD").stdout.strip()
        self.git("update-index", "--add", "--cacheinfo", f"160000,{head},projects/managed/demo/submodule")
        self.git("commit", "-qm", "unsupported submodule")
        report, exit_code = self.status()
        self.assertEqual(2, exit_code)
        self.assertEqual("invalid", report["projects"][0]["state"])
        self.assertIsNone(report["projects"][0]["observed_sha256"])

    def test_managed_device_fails_closed_when_creation_is_permitted(self) -> None:
        unsafe = self.project / "device"
        try:
            os.mknod(unsafe, stat.S_IFCHR | 0o600, os.makedev(1, 3))
        except PermissionError:
            self.skipTest("device creation requires CAP_MKNOD")
        report, exit_code = self.status()
        self.assertEqual(2, exit_code)
        self.assertEqual("invalid", report["projects"][0]["state"])
        self.assertIsNone(report["projects"][0]["observed_sha256"])

    def test_unsafe_managed_project_emits_full_invalid_record(self) -> None:
        (self.project / "unsafe").symlink_to("compose.yaml")

        report, exit_code = self.status()

        self.assertEqual(2, exit_code)
        self.assertEqual("invalid", report["result"])
        self.assertEqual(1, len(report["projects"]))
        project = report["projects"][0]
        self.assertEqual(
            {
                "baseline_sha256", "changes", "designated_host", "name",
                "observed_sha256", "ownership", "relative_path", "state",
            },
            set(project),
        )
        self.assertEqual("invalid", project["state"])
        self.assertIsNone(project["observed_sha256"])
        self.assertEqual("wildstone-managed", project["ownership"])

    def test_one_invalid_project_does_not_erase_other_project_records(self) -> None:
        healthy = self.repo / "projects" / "managed" / "healthy"
        healthy.mkdir()
        (healthy / "compose.yaml").write_text("services: {}\n", encoding="utf-8")
        self.manifest["projects"].append({
            "name": "healthy",
            "relative_path": "healthy",
            "designated_host": "secondary.example.invalid",
            "baseline_sha256": ownership.canonical_project_digest(
                [("compose.yaml", False, b"services: {}\n")]
            ),
        })
        self.write_manifest()
        self.git("add", ".")
        self.git("commit", "-qm", "second managed project")
        (self.project / "unsafe").symlink_to("compose.yaml")

        report, exit_code = self.status()

        self.assertEqual(2, exit_code)
        states = {item["name"]: item["state"] for item in report["projects"]}
        self.assertEqual({"demo": "invalid", "healthy": "clean"}, states)

    def test_project_component_replacement_at_open_boundary_fails_closed(self) -> None:
        outside = self.repo.parent / "outside-project"
        outside.mkdir()
        (outside / "secret.env").write_text("RACE_SECRET=never-read\n", encoding="utf-8")
        backup = self.project.with_name("demo-backup")
        real_open = os.open
        swapped = False

        def swapping_open(path, flags, *args, **kwargs):
            nonlocal swapped
            if path == "demo" and flags & os.O_DIRECTORY and not swapped:
                swapped = True
                self.project.rename(backup)
                self.project.symlink_to(outside, target_is_directory=True)
            return real_open(path, flags, *args, **kwargs)

        with mock.patch.object(ownership.os, "open", side_effect=swapping_open):
            report, exit_code = self.status()

        self.assertTrue(swapped)
        self.assertEqual(2, exit_code)
        self.assertEqual("invalid", report["projects"][0]["state"])
        self.assertIsNone(report["projects"][0]["observed_sha256"])
        self.assertNotIn("RACE_SECRET", json.dumps(report))

    def test_retained_project_descriptor_defeats_scandir_path_replacement(self) -> None:
        project_fd = os.open(self.project, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        self.addCleanup(os.close, project_fd)
        outside = self.repo.parent / "outside-scan"
        outside.mkdir()
        (outside / "secret.env").write_text("SCAN_SECRET=never-read\n", encoding="utf-8")
        backup = self.project.with_name("demo-scan-backup")
        real_scandir = os.scandir
        swapped = False

        def swapping_scandir(path):
            nonlocal swapped
            if path == project_fd and not swapped:
                swapped = True
                self.project.rename(backup)
                self.project.symlink_to(outside, target_is_directory=True)
            return real_scandir(path)

        with mock.patch.object(ownership.os, "scandir", side_effect=swapping_scandir):
            inventory = ownership._worktree_inventory_fd(
                project_fd, ownership.FsBudget(time.monotonic() + 5)
            )

        self.assertTrue(swapped)
        self.assertEqual([("compose.yaml", False, b"services: {}\n")], inventory)
        self.assertNotIn(b"SCAN_SECRET", b"".join(item[2] for item in inventory))

    def test_project_replacement_after_final_git_read_fails_closed_without_fd_leak(self) -> None:
        backup = self.project.with_name("demo-publication-backup")
        replacement = self.project.with_name("demo-malicious-replacement")
        replacement.mkdir()
        (replacement / "compose.yaml").write_text(
            "PUBLICATION_RACE_SECRET=never-read\n", encoding="utf-8"
        )
        fd_directory = Path("/proc/self/fd")
        baseline_fds = len(list(fd_directory.iterdir())) if fd_directory.is_dir() else None
        real_ignored_paths = ownership._ignored_paths
        swapped = False

        def swap_after_final_git_read(repo, project_path, budget):
            nonlocal swapped
            result = real_ignored_paths(repo, project_path, budget)
            if not swapped:
                swapped = True
                self.project.rename(backup)
                replacement.rename(self.project)
            return result

        with mock.patch.object(
            ownership, "_ignored_paths", side_effect=swap_after_final_git_read
        ):
            report, exit_code = self.status()

        self.assertTrue(swapped)
        self.assertEqual(2, exit_code)
        self.assertEqual("invalid", report["result"])
        self.assertEqual("invalid", report["projects"][0]["state"])
        self.assertIsNone(report["projects"][0]["observed_sha256"])
        self.assertNotIn("PUBLICATION_RACE_SECRET", json.dumps(report))
        if baseline_fds is not None:
            self.assertEqual(baseline_fds, len(list(fd_directory.iterdir())))

    def test_project_replacement_at_final_publication_boundary_fails_closed(self) -> None:
        backup = self.project.with_name("demo-final-backup")
        replacement = self.project.with_name("demo-final-malicious")
        replacement.mkdir()
        (replacement / "compose.yaml").write_text(
            "FINAL_PROJECT_SECRET=never-read\n", encoding="utf-8"
        )
        real_open_absolute = ownership._open_absolute_directory
        swapped = False

        def swap_before_local_scan(path, message):
            nonlocal swapped
            if Path(path) == self.local and not swapped:
                swapped = True
                self.project.rename(backup)
                replacement.rename(self.project)
            return real_open_absolute(path, message)

        with mock.patch.object(
            ownership, "_open_absolute_directory", side_effect=swap_before_local_scan
        ):
            report, exit_code = self.status()

        self.assertTrue(swapped)
        self.assertEqual(2, exit_code)
        self.assertEqual("invalid", report["projects"][0]["state"])
        self.assertIsNone(report["projects"][0]["observed_sha256"])
        self.assertNotIn("FINAL_PROJECT_SECRET", json.dumps(report))

    def test_managed_root_replacement_at_final_publication_boundary_fails_closed(self) -> None:
        managed_root = self.repo / "projects" / "managed"
        backup = self.repo / "projects" / "managed-final-backup"
        replacement = self.repo / "projects" / "managed-final-malicious"
        (replacement / "demo").mkdir(parents=True)
        (replacement / "demo" / "compose.yaml").write_text(
            "FINAL_ROOT_SECRET=never-read\n", encoding="utf-8"
        )
        real_open_absolute = ownership._open_absolute_directory
        swapped = False

        def swap_before_local_scan(path, message):
            nonlocal swapped
            if Path(path) == self.local and not swapped:
                swapped = True
                managed_root.rename(backup)
                replacement.rename(managed_root)
            return real_open_absolute(path, message)

        with mock.patch.object(
            ownership, "_open_absolute_directory", side_effect=swap_before_local_scan
        ):
            report, exit_code = self.status()

        self.assertTrue(swapped)
        self.assertEqual(2, exit_code)
        self.assertEqual("invalid", report["projects"][0]["state"])
        self.assertIsNone(report["projects"][0]["observed_sha256"])
        self.assertNotIn("FINAL_ROOT_SECRET", json.dumps(report))

    def test_file_replacement_at_nofollow_open_boundary_fails_closed(self) -> None:
        outside = self.repo.parent / "outside-file"
        outside.write_text("FILE_RACE_SECRET=never-read\n", encoding="utf-8")
        source = self.project / "compose.yaml"
        backup = self.project / "compose.backup"
        real_open = os.open
        swapped = False

        def swapping_open(path, flags, *args, **kwargs):
            nonlocal swapped
            if path == "compose.yaml" and not flags & os.O_DIRECTORY and not swapped:
                swapped = True
                source.rename(backup)
                source.symlink_to(outside)
            return real_open(path, flags, *args, **kwargs)

        with mock.patch.object(ownership.os, "open", side_effect=swapping_open):
            report, exit_code = self.status()

        self.assertTrue(swapped)
        self.assertEqual(2, exit_code)
        self.assertEqual("invalid", report["projects"][0]["state"])
        self.assertIsNone(report["projects"][0]["observed_sha256"])
        self.assertNotIn("FILE_RACE_SECRET", json.dumps(report))

    def test_repeated_clean_and_invalid_scans_do_not_leak_descriptors(self) -> None:
        fd_directory = Path("/proc/self/fd")
        if not fd_directory.is_dir():
            self.skipTest("descriptor accounting requires /proc/self/fd")
        baseline = len(list(fd_directory.iterdir()))

        for _ in range(10):
            self.assertEqual(0, self.status()[1])
        unsafe = self.project / "unsafe"
        unsafe.symlink_to("compose.yaml")
        for _ in range(10):
            self.assertEqual(2, self.status()[1])

        self.assertEqual(baseline, len(list(fd_directory.iterdir())))

    def test_symlinked_git_metadata_fails_closed(self) -> None:
        metadata = self.repo / "git-metadata"
        (self.repo / ".git").rename(metadata)
        (self.repo / ".git").symlink_to(metadata, target_is_directory=True)
        with self.assertRaisesRegex(ownership.OwnershipError, "unsafe repository"):
            self.status()

    def test_invalid_utf8_filename_and_non_repository_fail_closed(self) -> None:
        encoded_root = os.fsencode(self.project)
        descriptor = os.open(encoded_root + b"/bad-\xff", os.O_WRONLY | os.O_CREAT, 0o600)
        os.close(descriptor)
        report, exit_code = self.status()
        self.assertEqual(2, exit_code)
        self.assertEqual("invalid", report["projects"][0]["state"])
        self.assertIsNone(report["projects"][0]["observed_sha256"])
        os.unlink(encoded_root + b"/bad-\xff")

        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(ownership.OwnershipError):
                ownership.build_report(Path(directory), self.manifest_path, self.local)

    def test_cli_is_deterministic_compact_and_rejects_mutation_commands(self) -> None:
        command = [
            sys.executable, str(MODULE_PATH), "status", "--repo", str(self.repo),
            "--manifest", str(self.manifest_path),
            "--arcane-local-root", str(self.local),
        ]
        first = subprocess.run(command, capture_output=True, text=True, timeout=10)
        second = subprocess.run(command, capture_output=True, text=True, timeout=10)
        self.assertEqual(0, first.returncode)
        self.assertEqual(first.stdout, second.stdout)
        self.assertEqual("", first.stderr)
        self.assertEqual(1, first.stdout.count("\n"))
        self.assertNotIn(" ", first.stdout)
        self.assertEqual(json.loads(first.stdout), self.status()[0])

        forbidden = subprocess.run(
            [sys.executable, str(MODULE_PATH), "reset"],
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(2, forbidden.returncode)
        self.assertEqual("", forbidden.stdout)
        self.assertNotIn("usage:", forbidden.stderr.lower())

    def test_cli_exit_codes_are_exact_and_invalid_diagnostics_are_redacted(self) -> None:
        base = [
            sys.executable, str(MODULE_PATH), "status", "--repo", str(self.repo),
            "--manifest", str(self.manifest_path),
            "--arcane-local-root", str(self.local),
        ]
        (self.project / "compose.yaml").write_text("modified secret bytes\n", encoding="utf-8")
        modified = subprocess.run(base, capture_output=True, text=True, timeout=10)
        self.assertEqual(1, modified.returncode)
        self.assertEqual("modified", json.loads(modified.stdout)["result"])
        self.assertNotIn("modified secret bytes", modified.stdout + modified.stderr)

        self.manifest_path.write_text("private malformed manifest", encoding="utf-8")
        invalid = subprocess.run(base, capture_output=True, text=True, timeout=10)
        self.assertEqual(2, invalid.returncode)
        self.assertEqual("invalid", json.loads(invalid.stdout)["result"])
        self.assertEqual("ownership status invalid\n", invalid.stderr)
        self.assertNotIn("private malformed manifest", invalid.stdout + invalid.stderr)

    def test_cli_project_failure_keeps_record_and_redacted_diagnostic(self) -> None:
        (self.project / "unsafe").symlink_to("compose.yaml")
        command = [
            sys.executable, str(MODULE_PATH), "status", "--repo", str(self.repo),
            "--manifest", str(self.manifest_path),
            "--arcane-local-root", str(self.local),
        ]

        result = subprocess.run(command, capture_output=True, text=True, timeout=10)

        self.assertEqual(2, result.returncode)
        report = json.loads(result.stdout)
        self.assertEqual("invalid", report["result"])
        self.assertEqual("invalid", report["projects"][0]["state"])
        self.assertIsNone(report["projects"][0]["observed_sha256"])
        self.assertEqual("ownership status invalid\n", result.stderr)

    def test_real_git_timeout_and_output_bounds_fail_closed(self) -> None:
        original_timeout = ownership.GIT_TIMEOUT_SECONDS
        original_output = ownership.MAX_GIT_OUTPUT
        try:
            ownership.GIT_TIMEOUT_SECONDS = 0.000001
            with self.assertRaisesRegex(ownership.OwnershipError, "git operation failed"):
                self.status()
            ownership.GIT_TIMEOUT_SECONDS = original_timeout
            ownership.MAX_GIT_OUTPUT = 1
            with self.assertRaisesRegex(ownership.OwnershipError, "output exceeded limit"):
                self.status()
        finally:
            ownership.GIT_TIMEOUT_SECONDS = original_timeout
            ownership.MAX_GIT_OUTPUT = original_output

    def test_committed_blob_count_budget_marks_project_invalid(self) -> None:
        original = ownership.MAX_COMMITTED_BLOBS
        try:
            ownership.MAX_COMMITTED_BLOBS = 0
            report, exit_code = self.status()
        finally:
            ownership.MAX_COMMITTED_BLOBS = original

        self.assertEqual(2, exit_code)
        self.assertEqual("invalid", report["projects"][0]["state"])
        self.assertIsNone(report["projects"][0]["observed_sha256"])

    def test_committed_blob_byte_budget_marks_project_invalid(self) -> None:
        original = ownership.MAX_COMMITTED_BYTES
        try:
            ownership.MAX_COMMITTED_BYTES = 1
            report, exit_code = self.status()
        finally:
            ownership.MAX_COMMITTED_BYTES = original

        self.assertEqual(2, exit_code)
        self.assertEqual("invalid", report["projects"][0]["state"])
        self.assertIsNone(report["projects"][0]["observed_sha256"])

    def test_filesystem_file_budget_is_shared_across_managed_projects(self) -> None:
        healthy = self.repo / "projects" / "managed" / "healthy"
        healthy.mkdir()
        (healthy / "compose.yaml").write_text("services: {}\n", encoding="utf-8")
        self.manifest["projects"].append({
            "name": "healthy",
            "relative_path": "healthy",
            "designated_host": "secondary.example.invalid",
            "baseline_sha256": ownership.canonical_project_digest(
                [("compose.yaml", False, b"services: {}\n")]
            ),
        })
        self.write_manifest()
        self.git("add", ".")
        self.git("commit", "-qm", "filesystem budget fixture")
        original = ownership.MAX_FS_FILES
        try:
            ownership.MAX_FS_FILES = 1
            report, exit_code = self.status()
        finally:
            ownership.MAX_FS_FILES = original

        self.assertEqual(2, exit_code)
        states = {item["name"]: item["state"] for item in report["projects"]}
        self.assertEqual({"demo": "clean", "healthy": "invalid"}, states)

    def test_filesystem_byte_budget_is_shared_across_managed_projects(self) -> None:
        healthy = self.repo / "projects" / "managed" / "healthy"
        healthy.mkdir()
        (healthy / "compose.yaml").write_text("services: {}\n", encoding="utf-8")
        self.manifest["projects"].append({
            "name": "healthy",
            "relative_path": "healthy",
            "designated_host": "secondary.example.invalid",
            "baseline_sha256": ownership.canonical_project_digest(
                [("compose.yaml", False, b"services: {}\n")]
            ),
        })
        self.write_manifest()
        self.git("add", ".")
        self.git("commit", "-qm", "filesystem byte fixture")
        original = ownership.MAX_FS_BYTES
        try:
            ownership.MAX_FS_BYTES = len(b"services: {}\n")
            report, exit_code = self.status()
        finally:
            ownership.MAX_FS_BYTES = original

        self.assertEqual(2, exit_code)
        states = {item["name"]: item["state"] for item in report["projects"]}
        self.assertEqual({"demo": "clean", "healthy": "invalid"}, states)

    def test_filesystem_budget_is_shared_with_arcane_local_projects(self) -> None:
        experiment = self.local / "experiment"
        experiment.mkdir()
        (experiment / "compose.yaml").write_text("services: {}\n", encoding="utf-8")
        original = ownership.MAX_FS_FILES
        try:
            ownership.MAX_FS_FILES = 1
            report, exit_code = self.status()
        finally:
            ownership.MAX_FS_FILES = original

        self.assertEqual(2, exit_code)
        states = {item["name"]: item["state"] for item in report["projects"]}
        self.assertEqual({"demo": "clean", "experiment": "invalid"}, states)

    def test_filesystem_deadline_retains_all_project_records(self) -> None:
        healthy = self.repo / "projects" / "managed" / "healthy"
        healthy.mkdir()
        (healthy / "compose.yaml").write_text("services: {}\n", encoding="utf-8")
        self.manifest["projects"].append({
            "name": "healthy",
            "relative_path": "healthy",
            "designated_host": "secondary.example.invalid",
            "baseline_sha256": ownership.canonical_project_digest(
                [("compose.yaml", False, b"services: {}\n")]
            ),
        })
        self.write_manifest()
        self.git("add", ".")
        self.git("commit", "-qm", "filesystem deadline fixture")
        original = ownership.FS_TOTAL_SECONDS
        try:
            ownership.FS_TOTAL_SECONDS = 0
            report, exit_code = self.status()
        finally:
            ownership.FS_TOTAL_SECONDS = original

        self.assertEqual(2, exit_code)
        states = {item["name"]: item["state"] for item in report["projects"]}
        self.assertEqual({"demo": "invalid", "healthy": "invalid"}, states)

    def test_arcane_local_root_enumeration_stops_at_project_bound(self) -> None:
        for name in ("one", "two", "three"):
            (self.local / name).mkdir()
        real_scandir = ownership.os.scandir
        with real_scandir(self.local) as iterator:
            entries = list(iterator)
        local_identity = self.local.stat()

        class BoundedIterator:
            def __init__(self):
                self.index = 0

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def __iter__(self):
                return self

            def __next__(self):
                self.index += 1
                if self.index > 2:
                    raise AssertionError("Arcane-local scan exceeded bound")
                return entries[self.index - 1]

        def bounded_scandir(path):
            if isinstance(path, int):
                info = ownership.os.fstat(path)
                if (info.st_dev, info.st_ino) == (
                    local_identity.st_dev, local_identity.st_ino
                ):
                    return BoundedIterator()
            return real_scandir(path)

        original = ownership.MAX_PROJECTS
        try:
            ownership.MAX_PROJECTS = 1
            with mock.patch.object(ownership.os, "scandir", side_effect=bounded_scandir):
                with self.assertRaisesRegex(
                    ownership.OwnershipError, "Arcane-local project limit exceeded"
                ):
                    self.status()
        finally:
            ownership.MAX_PROJECTS = original

    def test_preflight_consumes_aggregate_git_deadline(self) -> None:
        original = ownership.GIT_TOTAL_SECONDS
        try:
            ownership.GIT_TOTAL_SECONDS = 0
            with self.assertRaisesRegex(
                ownership.OwnershipError, "git work budget exceeded"
            ):
                self.status()
        finally:
            ownership.GIT_TOTAL_SECONDS = original

    def test_index_entry_budget_is_shared_and_fails_closed(self) -> None:
        for index in range(20):
            path = self.project / f"f{index:02d}"
            path.write_bytes(b"x")
        self.git("add", "projects/managed/demo")
        original = ownership.MAX_INDEX_ENTRIES
        try:
            ownership.MAX_INDEX_ENTRIES = 8
            report, exit_code = self.status()
        finally:
            ownership.MAX_INDEX_ENTRIES = original

        self.assertEqual(2, exit_code)
        self.assertEqual("invalid", report["result"])
        self.assertEqual("invalid", report["projects"][0]["state"])
        self.assertIsNone(report["projects"][0]["observed_sha256"])

    def test_change_derivation_checks_shared_deadline_repeatedly(self) -> None:
        class ExpiringBudget:
            calls = 0

            def remaining(self):
                self.calls += 1
                if self.calls > 5:
                    raise ownership.GitError("git work budget exceeded")
                return 1.0

        worktree = [
            (f"f{index:02d}", False, b"x") for index in range(20)
        ]
        budget = ExpiringBudget()
        with self.assertRaisesRegex(
            ownership.GitError, "git work budget exceeded"
        ):
            ownership._derive_changes(
                ownership.PurePosixPath("projects/managed/demo"),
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
            object_id = ownership._blob_object_id(content, 40)
            index_entries[destination] = ownership.IndexEntry("100644", object_id)
            worktree.append((destination, False, content))

        comparisons = 0
        real_eq = ownership.IndexEntry.__eq__

        def counting_eq(left, right):
            nonlocal comparisons
            comparisons += 1
            return real_eq(left, right)

        with mock.patch.object(ownership.IndexEntry, "__eq__", counting_eq):
            changes = ownership._derive_changes(
                ownership.PurePosixPath("projects/managed/demo"),
                committed,
                index_entries,
                worktree,
                set(),
                ownership.GitBudget(time.monotonic() + 5),
            )

        self.assertEqual(count * 2, len(changes))
        self.assertLessEqual(comparisons, count * 4)

    def test_index_read_consumes_the_same_aggregate_git_deadline(self) -> None:
        real_git = ownership._git
        budgets = []
        saw_index_read = False

        def expire_at_index_read(repo, arguments, budget=None):
            nonlocal saw_index_read
            budgets.append(budget)
            if (
                arguments[0] == "ls-files"
                and "--stage" in arguments
                and arguments[-1] == "projects/managed/demo"
            ):
                saw_index_read = True
                if budget is not None:
                    budget.deadline = 0
            return real_git(repo, arguments, budget)

        with mock.patch.object(ownership, "_git", side_effect=expire_at_index_read):
            report, exit_code = self.status()

        self.assertTrue(saw_index_read)
        self.assertTrue(budgets)
        self.assertTrue(all(item is budgets[0] for item in budgets))
        self.assertIsNotNone(budgets[0])
        self.assertEqual(2, exit_code)
        self.assertEqual("invalid", report["projects"][0]["state"])
        self.assertIsNone(report["projects"][0]["observed_sha256"])


if __name__ == "__main__":
    unittest.main()
