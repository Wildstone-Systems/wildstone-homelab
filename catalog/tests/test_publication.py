from __future__ import annotations

import json
import os
import stat
import subprocess
import shutil
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path

import catalog.publication as publication_module
from catalog.publication import (
    Publication, PublicationError, PublicationRecoveryRequired, PublicationRequest,
)
from catalog.schema import (
    CatalogReference, OperationBudget, OperationLimits, ValidationError,
)
from catalog.render import canonical_project_digest


SERVICE_ID = "svc_0123456789abcdef0123456789abcdef"
HOST_ID = "host_0123456789abcdef0123456789abcdef"
IMAGE = "docker.io/library/busybox@sha256:" + "1" * 64


class PublicationPrepareTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.repo = self.root / "repo"
        self.source = self.root / "source"
        self.transactions = self.root / "transactions"
        self.application_data = self.root / "application-data"
        self.repo.mkdir()
        (self.repo / "projects").mkdir()
        self.source.mkdir()
        self.transactions.mkdir(mode=0o700)
        self.application_data.mkdir()
        (self.application_data / "sentinel").write_text("unchanged\n", encoding="utf-8")
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=self.repo, check=True)
        subprocess.run(["git", "config", "user.name", "Catalog test"], cwd=self.repo, check=True)
        subprocess.run(["git", "config", "user.email", "catalog@example.invalid"], cwd=self.repo, check=True)
        (self.repo / "README").write_text("baseline\n", encoding="utf-8")
        subprocess.run(["git", "add", "README"], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "baseline"], cwd=self.repo, check=True)
        self._write_valid_source()

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def _git(self, *arguments: str) -> str:
        return subprocess.run(
            ["git", *arguments], cwd=self.repo, check=True, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        ).stdout

    def _write_valid_source(self, *, relative_bind: bool = False) -> None:
        source = "./state" if relative_bind else str(self.application_data)
        compose = (
            "name: custom-app\n"
            "services:\n"
            "  app:\n"
            f"    image: {IMAGE}\n"
            "    command:\n"
            "      - sleep\n"
            "      - infinity\n"
            "    expose:\n"
            "      - '8080'\n"
            "    volumes:\n"
            "      - type: bind\n"
            f"        source: {source}\n"
            "        target: /config\n"
        )
        (self.source / "compose.yaml").write_text(compose, encoding="utf-8")
        rendered = subprocess.run(
            ["docker", "compose", "--project-directory", str(self.source),
             "-f", str(self.source / "compose.yaml"), "config", "--format", "json"],
            check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        ).stdout
        model = json.loads(rendered)
        canonical_model = (json.dumps(model, sort_keys=True, separators=(",", ":")) + "\n").encode()
        (self.source / "compose.rendered.json").write_bytes(canonical_model)
        definitions = (
            ("compose.rendered.json", False, canonical_model),
            ("compose.yaml", False, compose.encode()),
        )
        desired = canonical_project_digest(definitions)
        metadata = {
            "schema_version": 1,
            "service_id": SERVICE_ID,
            "project_name": "custom-app",
            "designated_host": HOST_ID,
            "desired_configuration_sha256": desired,
            "catalog": None,
            "routes": [{
                "hostname": "custom-app.wildstone.home.arpa", "target_service": "app",
                "target_port": 8080, "visibility": "household",
                "homarr": {"label": "Custom app", "visibility": "household"},
            }],
            "required_mounts": [],
            "persistent_storage": [{
                "id": "config", "kind": "bind", "source": str(self.application_data),
                "target": "/config",
            }],
            "secret_references": [],
            "health_checks": [{"service": "app", "kind": "compose-health"}],
            "recovery": {
                "prerequisites": ["configuration", "secret-custody", "application-data"],
                "restore_order": ["config"], "single_writer": True,
            },
            "backup": {
                "consistency": "stop", "encryption": "required",
                "retention": "operator-policy", "artifacts": ["config"],
            },
            "evidence": {
                "service_id": SERVICE_ID,
                "configuration_commit": "0" * 40,
                "latest_restore_evidence": None,
            },
        }
        (self.source / "project.metadata.json").write_text(
            json.dumps(metadata, sort_keys=True, separators=(",", ":")) + "\n",
            encoding="utf-8",
        )
        self.allowlist = self.root / "allowlist"
        self.allowlist.write_text(
            "compose.rendered.json\ncompose.yaml\nproject.metadata.json\n", encoding="utf-8"
        )
        for path in self.source.iterdir():
            path.chmod(0o640)
        self.allowlist.chmod(0o600)

    def _request(self, **changes: object) -> PublicationRequest:
        values = {
            "source_directory": self.source,
            "project_name": "custom-app",
            "service_id": SERVICE_ID,
            "known_hosts": {HOST_ID: ("custom-app",)},
            "observing_host": HOST_ID,
            "catalog_ref": None,
            "catalog_path": Path(__file__).resolve().parents[1] / "bundled" / "catalog-v1.json",
            "catalog_source_root": Path(__file__).resolve().parents[2],
            "allowlist": self.allowlist,
            "repository_root": self.repo,
            "transaction_root": self.transactions,
        }
        values.update(changes)
        return PublicationRequest(**values)

    def _set_source_catalog(self, reference: CatalogReference) -> None:
        path = self.source / "project.metadata.json"
        document = json.loads(path.read_text(encoding="utf-8"))
        document["catalog"] = {
            "id": reference.id, "version": reference.version, "digest": reference.digest,
        }
        path.write_text(
            json.dumps(document, sort_keys=True, separators=(",", ":")) + "\n",
            encoding="utf-8",
        )
        path.chmod(0o640)

    def _set_wrong_desired_digest(self) -> None:
        path = self.source / "project.metadata.json"
        document = json.loads(path.read_text(encoding="utf-8"))
        document["desired_configuration_sha256"] = "f" * 64
        path.write_text(
            json.dumps(document, sort_keys=True, separators=(",", ":")) + "\n",
            encoding="utf-8",
        )
        path.chmod(0o640)

    def test_prepare_requires_exact_catalog_authority_for_custom(self) -> None:
        plan = Publication().prepare(self._request())
        self.assertIsNone(plan.catalog_project_digest)
        plan.cleanup()

    def test_prepare_refuses_catalog_entry_with_unverified_artifact_digest(self) -> None:
        reference = CatalogReference("custom-app", "1", "f" * 64)
        self._set_source_catalog(reference)
        catalog_root = self.root / "catalog-source"
        template = catalog_root / "projects" / "custom-app"
        template.mkdir(parents=True)
        for source in self.source.iterdir():
            shutil.copyfile(source, template / source.name)
            (template / source.name).chmod(0o640)
        catalog_path = catalog_root / "catalog.json"
        catalog_path.write_text(json.dumps({
            "schema_version": 1,
            "catalog_id": "generic-fixture",
            "catalog_version": "1",
            "projects": [{
                "catalog_project_id": "custom-app",
                "catalog_project_version": "1",
                "catalog_project_digest": reference.digest,
                "template_root": "projects/custom-app",
                "metadata_template": "project.metadata.json",
            }],
        }), encoding="utf-8")
        catalog_path.chmod(0o600)
        self._assert_refused(
            catalog_ref=reference,
            catalog_path=catalog_path,
            catalog_source_root=catalog_root,
        )

    def test_prepare_refuses_unknown_catalog_version_or_digest(self) -> None:
        for reference in (
            CatalogReference("custom-app", "2", "a" * 64),
            CatalogReference("custom-app", "1", "b" * 64),
        ):
            with self.subTest(reference=reference):
                self._set_source_catalog(reference)
                self._assert_refused(catalog_ref=reference)

    def _assert_refused(self, publication: Publication | None = None, **changes: object) -> None:
        with self.assertRaisesRegex(Exception, r"^publication preparation refused$"):
            (publication or Publication()).prepare(self._request(**changes))
        self.assertFalse((self.repo / "projects" / "custom-app").exists())
        self.assertEqual("", self._git("status", "--porcelain=v1", "--untracked-files=all"))

    def test_prepare_custom_project_is_read_only(self) -> None:
        head_before = self._git("rev-parse", "HEAD")
        index_before = self._git("write-tree")
        status_before = self._git("status", "--porcelain=v1", "--untracked-files=all")
        source_before = {path.name: path.read_bytes() for path in self.source.iterdir()}
        data_before = (self.application_data / "sentinel").read_bytes()

        plan = Publication().prepare(self._request())

        self.assertEqual("custom-app", plan.project_name)
        self.assertEqual(SERVICE_ID, plan.service_id)
        self.assertIsNone(plan.catalog_project_digest)
        self.assertEqual(
            canonical_project_digest(
                (item.path, item.executable, item.content)
                for item in plan.inventory if item.path != "project.metadata.json"
            ),
            plan.desired_configuration_sha256,
        )
        self.assertEqual(self.repo / "projects" / "custom-app", plan.destination)
        self.assertTrue(plan.candidate.is_relative_to(self.transactions))
        self.assertEqual(0o500, stat.S_IMODE(plan.candidate.stat().st_mode))
        self.assertEqual(0o500, stat.S_IMODE(plan.candidate.parent.stat().st_mode))
        self.assertEqual(0o500, stat.S_IMODE(plan.candidate.parent.parent.stat().st_mode))
        self.assertTrue(all(not (item.mode & 0o222) for item in plan.inventory))
        self.assertFalse(plan.destination.exists())
        self.assertEqual(head_before, self._git("rev-parse", "HEAD"))
        self.assertEqual(index_before, self._git("write-tree"))
        self.assertEqual(status_before, self._git("status", "--porcelain=v1", "--untracked-files=all"))
        self.assertEqual(source_before, {path.name: path.read_bytes() for path in self.source.iterdir()})
        self.assertEqual(data_before, (self.application_data / "sentinel").read_bytes())
        plan.cleanup()

    def test_prepare_refuses_component_replacement_race(self) -> None:
        nested = self.source / "definitions"
        nested.mkdir()
        (nested / "extra.yaml").write_text("enabled: true\n", encoding="utf-8")
        (nested / "extra.yaml").chmod(0o640)
        self.allowlist.write_text(
            self.allowlist.read_text(encoding="utf-8") + "definitions/extra.yaml\n",
            encoding="utf-8",
        )
        swapped = False

        def replace(components: tuple[str, ...]) -> None:
            nonlocal swapped
            if components == ("definitions",) and not swapped:
                swapped = True
                nested.rename(self.source / "held")
                nested.mkdir()
                (nested / "extra.yaml").write_text("changed: true\n", encoding="utf-8")

        self._assert_refused(Publication(copy_component_hook=replace))
        self.assertTrue(swapped)

    def test_prepare_refuses_file_replacement_race(self) -> None:
        compose = self.source / "compose.yaml"
        swapped = False

        def replace(parts: tuple[str, ...]) -> None:
            nonlocal swapped
            if parts == ("compose.yaml",) and not swapped:
                swapped = True
                compose.rename(self.source / "held-compose.yaml")
                compose.write_text("services: {}\n", encoding="utf-8")
                compose.chmod(0o640)

        self._assert_refused(Publication(copy_file_hook=replace))
        self.assertTrue(swapped)

    def test_prepare_refuses_source_root_replacement_during_copy(self) -> None:
        original = self.source
        held = self.root / "held-source"
        swapped = False

        def replace(parts: tuple[str, ...]) -> None:
            nonlocal swapped
            if parts == ("compose.yaml",) and not swapped:
                swapped = True
                original.rename(held)
                original.mkdir()
                (original / "compose.yaml").write_text("services: {}\n", encoding="utf-8")
                (original / "compose.yaml").chmod(0o640)

        self._assert_refused(Publication(copy_file_hook=replace))
        self.assertTrue(swapped)

    def test_prepare_refuses_source_mutate_and_restore_during_preflight(self) -> None:
        def mutate_and_restore(source: Path) -> None:
            compose = source / "compose.yaml"
            original = compose.read_bytes()
            compose.write_bytes(b"services: {}\n")
            compose.write_bytes(original)
            compose.chmod(0o640)

        self._assert_refused(Publication(after_preflight_hook=mutate_and_restore))

    def test_prepare_refuses_private_root_replaced_by_public_root_before_session(self) -> None:
        original = self.transactions
        held = self.root / "held-transactions"
        replacement = self.root / "replacement-transactions"

        def replace() -> None:
            replacement.mkdir(mode=0o755)
            original.rename(held)
            replacement.rename(original)

        self._assert_refused(Publication(before_session_hook=replace))
        self.assertEqual([], list(original.iterdir()))
        self.assertEqual([], list(held.iterdir()))
        self.assertEqual(0o755, stat.S_IMODE(original.stat().st_mode))

    def test_prepare_refuses_same_mode_private_root_replacement_and_preserves_foreign(self) -> None:
        held = self.root / "held-transactions"
        sentinel = self.transactions / "foreign-sentinel"

        def replace() -> None:
            self.transactions.rename(held)
            self.transactions.mkdir(mode=0o700)
            sentinel.write_text("preserve\n", encoding="utf-8")

        self._assert_refused(Publication(before_session_hook=replace))
        self.assertEqual("preserve\n", sentinel.read_text(encoding="utf-8"))
        self.assertEqual([], list(held.iterdir()))

    def test_prepare_refuses_private_root_renamed_away_before_session(self) -> None:
        held = self.root / "held-transactions"

        def rename_away() -> None:
            self.transactions.rename(held)

        self._assert_refused(Publication(before_session_hook=rename_away))
        self.assertFalse(self.transactions.exists())
        self.assertEqual([], list(held.iterdir()))

    def test_repeated_private_root_replacements_leak_no_sessions_or_descriptors(self) -> None:
        before = len(list(Path("/proc/self/fd").iterdir()))
        for index in range(5):
            held = self.root / f"held-transactions-{index}"

            def replace(held: Path = held) -> None:
                self.transactions.rename(held)
                self.transactions.mkdir(mode=0o700)

            self._assert_refused(Publication(before_session_hook=replace))
            self.assertEqual([], list(self.transactions.iterdir()))
            self.assertEqual([], list(held.iterdir()))
            self.transactions.rmdir()
            held.rename(self.transactions)
        after = len(list(Path("/proc/self/fd").iterdir()))
        self.assertLessEqual(after, before + 1)

    def test_private_root_replacement_after_session_cleans_owned_only(self) -> None:
        held = self.root / "held-transactions"
        sentinel = self.transactions / "foreign-sentinel"

        def replace(_session: Path) -> None:
            self.transactions.rename(held)
            self.transactions.mkdir(mode=0o700)
            sentinel.write_text("preserve\n", encoding="utf-8")

        with self.assertRaisesRegex(
            PublicationRecoveryRequired,
            r"^publication preparation recovery required$",
        ):
            Publication(after_session_hook=replace).prepare(self._request())
        self.assertEqual("preserve\n", sentinel.read_text(encoding="utf-8"))
        self.assertEqual([], list(held.iterdir()))

    def test_late_private_root_replacement_never_writes_foreign_candidate(self) -> None:
        held = self.root / "held-transactions"
        foreign_files: list[Path] = []

        def replace(_source: Path) -> None:
            session_name = next(self.transactions.iterdir()).name
            self.transactions.rename(held)
            self.transactions.mkdir(mode=0o700)
            foreign_session = self.transactions / session_name
            foreign_candidate = foreign_session / "projects" / "custom-app"
            foreign_candidate.mkdir(parents=True, mode=0o700)
            baseline = foreign_session / "storage.json"
            baseline.write_text("foreign baseline\n", encoding="utf-8")
            sentinel = foreign_session / "foreign-sentinel"
            sentinel.write_text("preserve\n", encoding="utf-8")
            foreign_files.extend((baseline, sentinel))

        with self.assertRaisesRegex(
            PublicationRecoveryRequired, r"^publication preparation recovery required$"
        ):
            Publication(after_preflight_hook=replace).prepare(self._request())
        foreign_session = foreign_files[0].parent
        self.assertEqual(
            {"foreign-sentinel", "projects", "storage.json"},
            {path.name for path in foreign_session.iterdir()},
        )
        self.assertEqual([], list((foreign_session / "projects" / "custom-app").iterdir()))
        self.assertEqual("preserve\n", foreign_files[1].read_text(encoding="utf-8"))
        self.assertEqual([], list(held.iterdir()))

    def test_late_root_replacement_at_each_candidate_phase_is_descriptor_bound(self) -> None:
        phases = (
            "after_preflight_hook",
            "after_copy_hook",
            "before_verify_hook",
            "before_chmod_hook",
        )
        for phase in phases:
            with self.subTest(phase=phase):
                held = self.root / f"held-{phase}"
                foreign: dict[str, Path] = {}

                def replace(_path: Path) -> None:
                    session_name = next(self.transactions.iterdir()).name
                    self.transactions.rename(held)
                    self.transactions.mkdir(mode=0o700)
                    session = self.transactions / session_name
                    candidate = session / "projects" / "custom-app"
                    candidate.mkdir(parents=True, mode=0o700)
                    baseline = session / "storage.json"
                    baseline.write_text("foreign baseline\n", encoding="utf-8")
                    sentinel = session / "foreign-sentinel"
                    sentinel.write_text("preserve\n", encoding="utf-8")
                    foreign.update(session=session, candidate=candidate, baseline=baseline)

                with self.assertRaisesRegex(
                    PublicationRecoveryRequired,
                    r"^publication preparation recovery required$",
                ):
                    Publication(**{phase: replace}).prepare(self._request())
                session = foreign["session"]
                self.assertEqual(
                    {"foreign-sentinel", "projects", "storage.json"},
                    {path.name for path in session.iterdir()},
                )
                self.assertEqual([], list(foreign["candidate"].iterdir()))
                self.assertEqual(
                    "foreign baseline\n",
                    foreign["baseline"].read_text(encoding="utf-8"),
                )
                self.assertEqual(0o700, stat.S_IMODE(foreign["candidate"].stat().st_mode))
                self.assertEqual([], list(held.iterdir()))
                shutil.rmtree(self.transactions)
                held.rename(self.transactions)

    def test_repeated_late_replacements_leak_no_descriptors_or_sessions(self) -> None:
        before = len(list(Path("/proc/self/fd").iterdir()))
        for index in range(6):
            held = self.root / f"held-late-{index}"

            def replace(_candidate: Path) -> None:
                session_name = next(self.transactions.iterdir()).name
                self.transactions.rename(held)
                self.transactions.mkdir(mode=0o700)
                foreign = self.transactions / session_name
                (foreign / "projects" / "custom-app").mkdir(parents=True, mode=0o700)
                (foreign / "storage.json").write_text("foreign\n", encoding="utf-8")
                (foreign / "sentinel").write_text("preserve\n", encoding="utf-8")

            with self.assertRaises(PublicationRecoveryRequired):
                Publication(after_copy_hook=replace).prepare(self._request())
            self.assertEqual([], list(held.iterdir()))
            shutil.rmtree(self.transactions)
            held.rename(self.transactions)
        after = len(list(Path("/proc/self/fd").iterdir()))
        self.assertLessEqual(after, before + 1)
        self.assertEqual([], list(self.transactions.iterdir()))

    def test_prepare_refuses_persistent_candidate_change_after_final_verify(self) -> None:
        def mutate(candidate: Path) -> None:
            compose = candidate / "compose.yaml"
            compose.write_text("services: {}\n", encoding="utf-8")
            compose.chmod(0o600)

        self._assert_refused(Publication(after_verify_hook=mutate))

    def test_prepare_refuses_mutate_and_restore_after_final_verify(self) -> None:
        def mutate_and_restore(candidate: Path) -> None:
            compose = candidate / "compose.yaml"
            original = compose.read_bytes()
            compose.write_bytes(b"services: {}\n")
            compose.write_bytes(original)
            compose.chmod(0o600)

        self._assert_refused(Publication(after_verify_hook=mutate_and_restore))

    def test_prepare_refuses_candidate_root_replacement_after_final_verify(self) -> None:
        def replace(candidate: Path) -> None:
            candidate.rename(candidate.parent / "held-candidate")
            candidate.mkdir(mode=0o700)

        self._assert_refused(Publication(after_verify_hook=replace))
        self.assertEqual([], list(self.transactions.iterdir()))

    def test_prepare_refuses_secret_runtime_and_projected_content_redacted(self) -> None:
        forbidden = self.source / "notes.txt"
        forbidden.write_text("API_TOKEN=literal-value\n", encoding="utf-8")
        forbidden.chmod(0o640)
        self.allowlist.write_text(
            self.allowlist.read_text(encoding="utf-8") + "notes.txt\n", encoding="utf-8"
        )
        self.allowlist.chmod(0o600)
        self._assert_refused()
        self.assertEqual([], list(self.transactions.iterdir()))

    def test_repeated_prepare_failures_leave_no_sessions_or_descriptors(self) -> None:
        self._set_wrong_desired_digest()
        before = len(list(Path("/proc/self/fd").iterdir()))
        for _ in range(5):
            self._assert_refused()
        after = len(list(Path("/proc/self/fd").iterdir()))
        self.assertEqual([], list(self.transactions.iterdir()))
        self.assertLessEqual(after, before + 1)

    def test_failure_cleanup_replacement_preserves_foreign_sentinel(self) -> None:
        self._set_wrong_desired_digest()
        held: list[Path] = []
        foreign: list[Path] = []

        def replace(session: Path) -> None:
            owned = self.transactions / "held-failed-session"
            session.rename(owned)
            session.mkdir(mode=0o700)
            sentinel = session / "foreign-sentinel"
            sentinel.write_text("preserve\n", encoding="utf-8")
            held.append(owned)
            foreign.append(sentinel)

        with self.assertRaisesRegex(
            PublicationRecoveryRequired, r"^publication preparation recovery required$"
        ):
            Publication(cleanup_hook=replace).prepare(self._request())
        self.assertEqual("preserve\n", foreign[0].read_text(encoding="utf-8"))
        self.assertTrue(held[0].exists())

    def test_successful_plan_cleanup_removes_only_owned_session(self) -> None:
        plan = Publication().prepare(self._request())
        session = plan.candidate.parent.parent
        plan.cleanup()
        self.assertFalse(session.exists())
        self.assertEqual([], list(self.transactions.iterdir()))

    def test_plan_cleanup_reports_replaced_root_after_removing_owned_session(self) -> None:
        plan = Publication().prepare(self._request())
        session_name = plan.candidate.parent.parent.name
        held_root = self.root / "held-transaction-root"
        self.transactions.rename(held_root)
        self.transactions.mkdir(mode=0o700)
        foreign_session = self.transactions / session_name
        foreign_session.mkdir(mode=0o700)
        sentinel = foreign_session / "foreign-sentinel"
        sentinel.write_text("preserve\n", encoding="utf-8")

        with self.assertRaisesRegex(
            PublicationRecoveryRequired,
            r"^publication preparation recovery required$",
        ):
            plan.cleanup()

        self.assertEqual("preserve\n", sentinel.read_text(encoding="utf-8"))
        self.assertEqual([], list(held_root.iterdir()))

    def test_plan_cleanup_detects_root_replacement_after_owned_removal(self) -> None:
        held_root = self.root / "held-after-cleanup-root"
        sentinel = self.transactions / "foreign-sentinel"

        def replace_root() -> None:
            self.transactions.rename(held_root)
            self.transactions.mkdir(mode=0o700)
            sentinel.write_text("preserve\n", encoding="utf-8")

        plan = Publication(cleanup_after_remove_hook=replace_root).prepare(self._request())
        with self.assertRaisesRegex(
            PublicationRecoveryRequired,
            r"^publication preparation recovery required$",
        ):
            plan.cleanup()

        self.assertEqual("preserve\n", sentinel.read_text(encoding="utf-8"))
        self.assertEqual([], list(held_root.iterdir()))

    def test_plan_cleanup_reports_transaction_root_renamed_away(self) -> None:
        plan = Publication().prepare(self._request())
        held_root = self.root / "held-renamed-transaction-root"
        self.transactions.rename(held_root)

        with self.assertRaisesRegex(
            PublicationRecoveryRequired,
            r"^publication preparation recovery required$",
        ):
            plan.cleanup()

        self.assertFalse(self.transactions.exists())
        self.assertEqual([], list(held_root.iterdir()))

    def test_plan_cleanup_is_one_shot_and_second_call_requires_recovery(self) -> None:
        before = len(list(Path("/proc/self/fd").iterdir()))
        plan = Publication().prepare(self._request())
        plan.cleanup()
        with self.assertRaisesRegex(
            PublicationRecoveryRequired,
            r"^publication preparation recovery required$",
        ):
            plan.cleanup()
        after = len(list(Path("/proc/self/fd").iterdir()))
        self.assertLessEqual(after, before + 1)
        self.assertEqual([], list(self.transactions.iterdir()))

    def test_repeated_plan_cleanup_root_replacements_leak_nothing_owned(self) -> None:
        before = len(list(Path("/proc/self/fd").iterdir()))
        for index in range(5):
            plan = Publication().prepare(self._request())
            session_name = plan.candidate.parent.parent.name
            held_root = self.root / f"held-cleanup-root-{index}"
            self.transactions.rename(held_root)
            self.transactions.mkdir(mode=0o700)
            foreign_session = self.transactions / session_name
            foreign_session.mkdir(mode=0o700)
            sentinel = foreign_session / "foreign-sentinel"
            sentinel.write_text("preserve\n", encoding="utf-8")

            with self.assertRaises(PublicationRecoveryRequired):
                plan.cleanup()
            self.assertEqual("preserve\n", sentinel.read_text(encoding="utf-8"))
            self.assertEqual([], list(held_root.iterdir()))
            shutil.rmtree(self.transactions)
            held_root.rename(self.transactions)

        after = len(list(Path("/proc/self/fd").iterdir()))
        self.assertLessEqual(after, before + 1)
        self.assertEqual([], list(self.transactions.iterdir()))

    def test_baseexception_at_every_prepare_phase_unwinds_owned_session(self) -> None:
        phases = (
            ("after_session_hook", lambda _path: (_ for _ in ()).throw(KeyboardInterrupt())),
            ("copy_file_hook", lambda _parts: (_ for _ in ()).throw(SystemExit(17))),
            ("after_copy_hook", lambda _path: (_ for _ in ()).throw(KeyboardInterrupt())),
            ("after_render_hook", lambda _path: (_ for _ in ()).throw(SystemExit(20))),
            ("before_verify_hook", lambda _path: (_ for _ in ()).throw(SystemExit(18))),
            ("after_verify_hook", lambda _path: (_ for _ in ()).throw(KeyboardInterrupt())),
            ("before_chmod_hook", lambda _path: (_ for _ in ()).throw(SystemExit(19))),
            ("before_return_hook", lambda _path: (_ for _ in ()).throw(KeyboardInterrupt())),
        )
        for name, hook in phases:
            with self.subTest(phase=name):
                before = len(list(Path("/proc/self/fd").iterdir()))
                with self.assertRaises((KeyboardInterrupt, SystemExit)):
                    Publication(**{name: hook}).prepare(self._request())
                after = len(list(Path("/proc/self/fd").iterdir()))
                self.assertEqual(before, after)
                self.assertEqual([], list(self.transactions.iterdir()))

    def test_cleanup_baseexception_before_during_and_after_removal_recovers(self) -> None:
        class CleanupAbort(BaseException):
            pass

        for hook_name in (
            "cleanup_hook", "cleanup_removal_hook", "cleanup_after_remove_hook",
        ):
            with self.subTest(phase=hook_name):
                raised = False

                def abort(*_args: object) -> None:
                    nonlocal raised
                    if not raised:
                        raised = True
                        raise CleanupAbort()

                before = len(list(Path("/proc/self/fd").iterdir()))
                plan = Publication(**{hook_name: abort}).prepare(self._request())
                with self.assertRaisesRegex(
                    PublicationRecoveryRequired,
                    r"^publication preparation recovery required$",
                ) as captured:
                    plan.cleanup()
                self.assertIsInstance(captured.exception.__cause__, CleanupAbort)
                after = len(list(Path("/proc/self/fd").iterdir()))
                self.assertEqual(before, after)
                self.assertEqual([], list(self.transactions.iterdir()))

    def test_cleanup_baseexception_with_replacement_preserves_foreign_and_quarantines_owned(self) -> None:
        held: list[Path] = []
        foreign: list[Path] = []

        def replace_and_abort(session: Path) -> None:
            owned = self.transactions / "held-cleanup-abort"
            session.rename(owned)
            session.mkdir(mode=0o700)
            sentinel = session / "foreign-sentinel"
            sentinel.write_text("preserve\n", encoding="utf-8")
            held.append(owned)
            foreign.append(sentinel)
            raise KeyboardInterrupt()

        plan = Publication(cleanup_hook=replace_and_abort).prepare(self._request())
        with self.assertRaisesRegex(
            PublicationRecoveryRequired,
            r"^publication preparation recovery required$",
        ) as captured:
            plan.cleanup()
        self.assertIsInstance(captured.exception.__cause__, KeyboardInterrupt)
        self.assertEqual("preserve\n", foreign[0].read_text(encoding="utf-8"))
        self.assertEqual(0, stat.S_IMODE(held[0].stat().st_mode) & 0o222)
        self.assertTrue(all(
            stat.S_IMODE(path.stat().st_mode) & 0o222 == 0
            for path in held[0].rglob("*")
        ))

    def test_shared_subprocess_budget_boundary_and_first_over_cleanup(self) -> None:
        boundary = replace(publication_module.PUBLICATION_OPERATION_LIMITS, subprocesses=4)
        plan = Publication(operation_limits=boundary).prepare(self._request())
        plan.cleanup()
        over = replace(publication_module.PUBLICATION_OPERATION_LIMITS, subprocesses=3)
        with self.assertRaisesRegex(PublicationError, r"^publication preparation refused$"):
            Publication(operation_limits=over).prepare(self._request())
        self.assertEqual([], list(self.transactions.iterdir()))

    def test_shared_deadline_exhaustion_after_session_cleans_owned_namespace(self) -> None:
        offset = 0.0

        def clock() -> float:
            return time.monotonic() + offset

        def exhaust(_session: Path) -> None:
            nonlocal offset
            offset = publication_module.PUBLICATION_OPERATION_LIMITS.elapsed_seconds + 1

        with self.assertRaisesRegex(PublicationError, r"^publication preparation refused$"):
            Publication(clock=clock, after_session_hook=exhaust).prepare(self._request())
        self.assertEqual([], list(self.transactions.iterdir()))

    def test_existing_project_inventory_uses_one_cumulative_byte_budget(self) -> None:
        projects = self.repo / "projects"
        payloads: list[bytes] = []
        for index in range(4):
            project = projects / f"existing-{index}"
            project.mkdir()
            payload = json.dumps({"service_id": f"svc_{index + 1:032x}"}).encode()
            (project / "project.metadata.json").write_bytes(payload)
            (project / "project.metadata.json").chmod(0o640)
            payloads.append(payload)
        charged_bytes = 2 * sum(map(len, payloads))
        limits = OperationLimits(filesystem_bytes=charged_bytes)
        publication_module._bounded_existing_projects(
            projects, "custom-app", SERVICE_ID, {HOST_ID: ["custom-app"]},
            OperationBudget.start(limits),
        )
        with self.assertRaisesRegex(PublicationError, r"^publication preparation refused$"):
            publication_module._bounded_existing_projects(
                projects, "custom-app", SERVICE_ID, {HOST_ID: ["custom-app"]},
                OperationBudget.start(replace(limits, filesystem_bytes=charged_bytes - 1)),
            )

    def test_shared_budget_keeps_entry_and_validation_counters_independent(self) -> None:
        validation = OperationBudget.start(OperationLimits(
            filesystem_entries=0, validation_objects=1,
        ))
        validation.charge_validation_object()
        self.assertEqual(0, validation.filesystem_entries)
        entries = OperationBudget.start(OperationLimits(
            filesystem_entries=1, validation_objects=0,
        ))
        entries.charge_filesystem_entry()
        self.assertEqual(0, entries.validation_objects)

    def test_shared_budget_bounds_cumulative_subprocess_time(self) -> None:
        now = 0.0

        def clock() -> float:
            return now

        budget = OperationBudget.start(
            OperationLimits(elapsed_seconds=10, subprocess_seconds=1), clock=clock,
        )
        self.assertEqual(1.0, budget.start_subprocess(30.0))
        now = 1.0
        budget.finish_subprocess()
        self.assertEqual(1.0, budget.subprocess_seconds)
        with self.assertRaisesRegex(ValidationError, r"^publication work budget exhausted$"):
            budget.start_subprocess(30.0)

    def test_plan_cleanup_refuses_replaced_session_and_preserves_foreign_sentinel(self) -> None:
        plan = Publication().prepare(self._request())
        session = plan.candidate.parent.parent
        held = self.transactions / "held-owned-session"
        session.rename(held)
        session.mkdir(mode=0o700)
        sentinel = session / "foreign-sentinel"
        sentinel.write_text("preserve\n", encoding="utf-8")
        with self.assertRaisesRegex(
            PublicationRecoveryRequired, r"^publication preparation recovery required$"
        ):
            plan.cleanup()
        self.assertEqual("preserve\n", sentinel.read_text(encoding="utf-8"))
        self.assertTrue(held.exists())

    def test_prepare_refuses_forbidden_allowlist_categories_and_traversal(self) -> None:
        cases = (
            ".git/config\n", ".env\n", "private-token.txt\n", "data/file.yaml\n",
            "../compose.yaml\n", "Config/file.yaml\nconfig/file.yaml\n",
            "e\u0301.yaml\n",
        )
        base = "compose.rendered.json\ncompose.yaml\nproject.metadata.json\n"
        for addition in cases:
            with self.subTest(addition=repr(addition)):
                self.allowlist.write_text(base + addition, encoding="utf-8")
                self.allowlist.chmod(0o600)
                self._assert_refused()

    def test_prepare_refuses_symlink_hardlink_fifo_socket_and_unsafe_mode(self) -> None:
        original = self.source / "compose.yaml"
        for kind in ("symlink", "hardlink", "fifo", "socket", "executable", "world-writable"):
            with self.subTest(kind=kind):
                saved = original.read_bytes() if original.is_file() else b""
                try:
                    original.unlink()
                except FileNotFoundError:
                    pass
                if kind == "symlink":
                    outside = self.root / "outside"
                    outside.write_bytes(saved)
                    original.symlink_to(outside)
                elif kind == "hardlink":
                    outside = self.root / "outside-hardlink"
                    outside.write_bytes(saved)
                    os.link(outside, original)
                elif kind == "fifo":
                    os.mkfifo(original)
                elif kind == "socket":
                    import socket
                    sock = socket.socket(socket.AF_UNIX)
                    sock.bind(str(original))
                else:
                    original.write_bytes(saved)
                    original.chmod(0o755 if kind == "executable" else 0o646)
                try:
                    self._assert_refused()
                finally:
                    if kind == "socket":
                        sock.close()
                    try:
                        original.unlink()
                    except FileNotFoundError:
                        pass
                    original.write_bytes(saved)
                    original.chmod(0o640)
                    for cleanup in (self.root / "outside", self.root / "outside-hardlink"):
                        try:
                            cleanup.unlink()
                        except FileNotFoundError:
                            pass

    def test_prepare_refuses_oversize_count_total_and_depth_bounds(self) -> None:
        import catalog.schema as schema
        import catalog.publication as publication
        cases = ("oversize", "count", "total", "depth")
        base = "compose.rendered.json\ncompose.yaml\nproject.metadata.json\n"
        for kind in cases:
            with self.subTest(kind=kind):
                additions: list[str] = []
                if kind == "oversize":
                    name = "large.txt"
                    (self.source / name).write_bytes(b"x" * (publication.safe_copy.MAX_FILE_BYTES + 1))
                    additions.append(name)
                elif kind == "count":
                    for index in range(publication.safe_copy.MAX_FILES):
                        name = f"f{index}.txt"
                        (self.source / name).write_bytes(b"x")
                        additions.append(name)
                elif kind == "total":
                    for index in range(9):
                        name = f"large{index}.txt"
                        (self.source / name).write_bytes(b"x" * publication.safe_copy.MAX_FILE_BYTES)
                        additions.append(name)
                else:
                    name = "/".join(["nested"] * (schema.MAX_PROJECT_DEPTH + 1)) + "/file.txt"
                    path = self.source.joinpath(*name.split("/"))
                    path.parent.mkdir(parents=True)
                    path.write_bytes(b"x")
                    additions.append(name)
                for name in additions:
                    self.source.joinpath(*name.split("/")).chmod(0o640)
                self.allowlist.write_text(base + "".join(name + "\n" for name in additions), encoding="utf-8")
                self.allowlist.chmod(0o600)
                self._assert_refused()
                for name in additions:
                    path = self.source.joinpath(*name.split("/"))
                    if path.exists():
                        path.unlink()
                for directory in sorted(
                    (path for path in self.source.rglob("*") if path.is_dir()),
                    key=lambda path: len(path.parts), reverse=True,
                ):
                    directory.rmdir()

    def test_prepare_refuses_source_destination_or_transaction_overlap(self) -> None:
        private = self.source / "private"
        private.mkdir(mode=0o700)
        self._assert_refused(transaction_root=private)
        self._assert_refused(source_directory=self.repo)

    def test_prepare_refuses_unknown_or_unassigned_observing_host(self) -> None:
        self._assert_refused(known_hosts={HOST_ID: ()})
        self._assert_refused(observing_host="host_ffffffffffffffffffffffffffffffff")

    def test_prepare_refuses_storage_relocation_before_mutation(self) -> None:
        self._write_valid_source(relative_bind=True)
        head = self._git("rev-parse", "HEAD")
        self._assert_refused()
        self.assertEqual(head, self._git("rev-parse", "HEAD"))
        self.assertFalse((self.repo / "projects" / "custom-app").exists())

    def test_prepare_refuses_hostile_compose_secondary_inputs(self) -> None:
        compose = self.source / "compose.yaml"
        compose.write_text(
            "include: external.yaml\nservices:\n  app:\n    image: " + IMAGE + "\n",
            encoding="utf-8",
        )
        compose.chmod(0o640)
        self._assert_refused()

    def test_prepare_refuses_existing_different_service_and_case_collision(self) -> None:
        existing = self.repo / "projects" / "custom-app"
        existing.mkdir()
        (existing / "project.metadata.json").write_text(
            '{"service_id":"svc_ffffffffffffffffffffffffffffffff"}\n', encoding="utf-8"
        )
        with self.assertRaisesRegex(Exception, r"^publication preparation refused$"):
            Publication().prepare(self._request())
        self.assertEqual(
            '{"service_id":"svc_ffffffffffffffffffffffffffffffff"}\n',
            (existing / "project.metadata.json").read_text(encoding="utf-8"),
        )
        (existing / "project.metadata.json").unlink()
        existing.rmdir()
        (self.repo / "projects" / "Custom-App").mkdir()
        self._assert_refused()


if __name__ == "__main__":
    unittest.main()
