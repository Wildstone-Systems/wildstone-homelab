from __future__ import annotations

import fcntl
import os
import unittest
from unittest import mock
import json
import shutil
from dataclasses import replace

from catalog.publication import (
    Publication, PublicationError, PublicationRecoveryRequired,
)
from catalog.render import RenderBindings, canonical_project_digest, render_catalog_project
from catalog.schema import CatalogReference
from catalog.tests.test_render import catalog_entry
from catalog.tests import test_publication as publication_tests


class PublicationGitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fixture = publication_tests.PublicationPrepareTests(
            "test_prepare_custom_project_is_read_only"
        )
        self.fixture.setUp()

    def tearDown(self) -> None:
        self.fixture.tearDown()

    def _managed_request(self):
        entry = catalog_entry()
        catalog_root = self.fixture.root / "generic-catalog"
        template = catalog_root / entry.template_root
        template.mkdir(parents=True)
        fixture_template = publication_tests.Path(__file__).resolve().parents[1] / "fixtures/valid/render-project"
        for source in fixture_template.iterdir():
            shutil.copyfile(source, template / source.name)
            (template / source.name).chmod(0o640)
        compose_path = template / "compose.yaml"
        compose_path.write_text(
            compose_path.read_text().replace(
                "${STATE_PATH:?set by compose.fixture.env}",
                "/srv/wildstone/apps/render-project/config",
            ).replace(
                "${MEDIA_PATH:?set by compose.fixture.env}", "/srv/fixture-media",
            )
        )
        entry = replace(entry, catalog_project_digest=canonical_project_digest(
            (path.name, False, path.read_bytes())
            for path in sorted(template.iterdir()) if path.is_file()
        ))
        catalog_path = catalog_root / "catalog.json"
        catalog_path.write_text(json.dumps({
            "schema_version": 1, "catalog_id": "generic-catalog", "catalog_version": "1",
            "projects": [{
                "catalog_project_id": entry.catalog_project_id,
                "catalog_project_version": entry.catalog_project_version,
                "catalog_project_digest": entry.catalog_project_digest,
                "template_root": entry.template_root,
                "metadata_template": entry.metadata_template,
            }],
        }, sort_keys=True, separators=(",", ":")) + "\n")
        catalog_path.chmod(0o600)
        shutil.rmtree(self.fixture.source)
        self.fixture.source.mkdir()
        rendered = render_catalog_project(
            entry, RenderBindings(publication_tests.SERVICE_ID, publication_tests.HOST_ID), template,
        )
        for item in rendered.inventory:
            path = self.fixture.source / item.path
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(item.content)
            path.chmod(0o640)
        self.fixture.allowlist.write_text("".join(
            item.path + "\n" for item in rendered.inventory
            if item.path != "compose.fixture.env"
        ))
        self.fixture.allowlist.chmod(0o600)
        return self.fixture._request(
            project_name="render-project",
            known_hosts={publication_tests.HOST_ID: ("render-project",)},
            catalog_ref=CatalogReference(entry.catalog_project_id, entry.catalog_project_version, entry.catalog_project_digest),
            catalog_path=catalog_path,
            catalog_source_root=catalog_root,
        )

    def _prepare_existing_update(self):
        destination = self.fixture.repo / "projects" / "custom-app"
        shutil.copytree(self.fixture.source, destination)
        self.fixture._git("add", "--", "projects/custom-app")
        self.fixture._git("commit", "-q", "-m", "existing project")
        old_files = {
            path.relative_to(destination).as_posix(): path.read_bytes()
            for path in destination.rglob("*") if path.is_file()
        }
        settings = self.fixture.source / "settings.json"
        settings.write_text('{"feature":"new"}\n')
        settings.chmod(0o640)
        with self.fixture.allowlist.open("a") as stream:
            stream.write("settings.json\n")
        self.fixture.allowlist.chmod(0o600)
        metadata_path = self.fixture.source / "project.metadata.json"
        metadata = json.loads(metadata_path.read_text())
        definitions = [
            (path.name, False, path.read_bytes())
            for path in sorted(self.fixture.source.iterdir())
            if path.is_file() and path.name != "project.metadata.json"
        ]
        metadata["desired_configuration_sha256"] = canonical_project_digest(definitions)
        metadata_path.write_text(
            json.dumps(metadata, sort_keys=True, separators=(",", ":")) + "\n"
        )
        metadata_path.chmod(0o640)
        plan = Publication().prepare(self.fixture._request())
        return plan, destination, old_files

    def test_custom_publish_commits_only_canonical_project_and_reads_back(self) -> None:
        before = self.fixture._git("rev-parse", "HEAD").strip()
        plan = Publication().prepare(self.fixture._request())

        result = Publication().publish(plan)

        self.assertEqual(result.parent_commit, before)
        self.assertEqual(result.state, "custom")
        self.assertEqual(self.fixture._git("rev-list", "--parents", "-n", "1", "HEAD").split(), [result.commit, before])
        self.assertEqual(
            self.fixture._git("diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD").splitlines(),
            [
                "projects/custom-app/compose.rendered.json",
                "projects/custom-app/compose.yaml",
                "projects/custom-app/project.metadata.json",
            ],
        )
        self.assertEqual(
            self.fixture._git("show", "-s", "--format=%s", "HEAD").strip(),
            "catalog: publish custom-app",
        )
        self.assertEqual(self.fixture._git("status", "--porcelain=v1", "--ignored"), "")
        self.assertEqual(
            self.fixture._git("write-tree").strip(),
            self.fixture._git("show", "-s", "--format=%T", "HEAD").strip(),
        )
        self.assertEqual(list(self.fixture.transactions.iterdir()), [])
        self.assertEqual((self.fixture.application_data / "sentinel").read_text(), "unchanged\n")

    def test_exact_catalog_publication_reads_back_managed(self) -> None:
        result = Publication().publish(Publication().prepare(self._managed_request()))
        self.assertEqual(result.state, "managed")

    def test_existing_managed_customization_reads_back_modified(self) -> None:
        request = self._managed_request()
        self.assertEqual(Publication().publish(Publication().prepare(request)).state, "managed")
        settings = self.fixture.source / "settings.json"
        settings.write_text('{"feature":"reviewed"}\n')
        settings.chmod(0o640)
        metadata_path = self.fixture.source / "project.metadata.json"
        metadata = json.loads(metadata_path.read_text())
        definitions = []
        for path in sorted(self.fixture.source.iterdir()):
            if path.name != "project.metadata.json":
                definitions.append((path.name, False, path.read_bytes()))
        metadata["desired_configuration_sha256"] = canonical_project_digest(definitions)
        metadata_path.write_text(json.dumps(metadata, sort_keys=True, separators=(",", ":")) + "\n")
        metadata_path.chmod(0o640)
        with self.fixture.allowlist.open("a") as stream:
            stream.write("settings.json\n")
        self.fixture.allowlist.chmod(0o600)

        result = Publication().publish(Publication().prepare(request))
        self.assertEqual(result.state, "modified")
        self.assertEqual(self.fixture._git("rev-list", "--count", "HEAD").strip(), "3")

    def test_existing_exact_catalog_noop_refuses_without_commit(self) -> None:
        request = self._managed_request()
        Publication().publish(Publication().prepare(request))
        plan = Publication().prepare(request)
        with self.assertRaisesRegex(PublicationError, r"^publication refused$"):
            Publication().publish(plan)
        self.assertEqual(self.fixture._git("rev-list", "--count", "HEAD").strip(), "2")
        plan.cleanup()

    def test_lost_commit_response_is_classified_by_read_back(self) -> None:
        calls = []

        def lose_response() -> None:
            calls.append("commit-created")
            raise RuntimeError("simulated lost response")

        plan = Publication().prepare(self.fixture._request())
        result = Publication(after_commit_hook=lose_response).publish(plan)

        self.assertEqual(calls, ["commit-created"])
        self.assertEqual(result.state, "custom")
        self.assertEqual(self.fixture._git("rev-list", "--count", "HEAD").strip(), "2")
        self.assertEqual(list(self.fixture.transactions.iterdir()), [])


    def test_real_commit_transport_error_is_classified_by_durable_read_back(self) -> None:
        plan = Publication().prepare(self.fixture._request())
        original = publication_tests.publication_module._git_command

        def lose_response(repository_fd, arguments, budget, **keywords):
            result = original(repository_fd, arguments, budget, **keywords)
            if arguments and arguments[0] == "commit":
                raise OSError("lost commit transport")
            return result

        with mock.patch.object(
            publication_tests.publication_module, "_git_command", side_effect=lose_response,
        ):
            result = Publication().publish(plan)
        self.assertEqual(result.state, "custom")
        self.assertEqual(self.fixture._git("rev-list", "--count", "HEAD").strip(), "2")

    def _assert_preexisting_state_refused(self, mutate) -> None:
        plan = Publication().prepare(self.fixture._request())
        before = self.fixture._git("rev-parse", "HEAD").strip()
        mutate()
        status = self.fixture._git("status", "--porcelain=v1", "--ignored")
        with self.assertRaisesRegex(PublicationError, r"^publication refused$"):
            Publication().publish(plan)
        self.assertEqual(self.fixture._git("rev-parse", "HEAD").strip(), before)
        self.assertEqual(self.fixture._git("status", "--porcelain=v1", "--ignored"), status)
        plan.cleanup()

    def test_refuses_unrelated_staged_state_without_changing_it(self) -> None:
        def mutate() -> None:
            (self.fixture.repo / "staged").write_text("foreign\n")
            self.fixture._git("add", "--", "staged")
        self._assert_preexisting_state_refused(mutate)

    def test_refuses_unrelated_unstaged_state_without_changing_it(self) -> None:
        def mutate() -> None:
            (self.fixture.repo / "README").write_text("foreign\n")
        self._assert_preexisting_state_refused(mutate)

    def test_refuses_unrelated_untracked_state_without_changing_it(self) -> None:
        def mutate() -> None:
            (self.fixture.repo / "untracked").write_text("foreign\n")
        self._assert_preexisting_state_refused(mutate)

    def test_refuses_ignored_runtime_state_without_changing_it(self) -> None:
        (self.fixture.repo / ".gitignore").write_text("runtime/\n")
        self.fixture._git("add", ".gitignore")
        self.fixture._git("commit", "-q", "-m", "ignore runtime")

        def mutate() -> None:
            (self.fixture.repo / "runtime").mkdir()
            (self.fixture.repo / "runtime" / "state").write_text("foreign\n")
        self._assert_preexisting_state_refused(mutate)

    def test_refuses_clean_head_change_after_prepare_before_mutation(self) -> None:
        plan = Publication().prepare(self.fixture._request())
        (self.fixture.repo / "later").write_text("later\n")
        self.fixture._git("add", "--", "later")
        self.fixture._git("commit", "-q", "-m", "later")
        changed = self.fixture._git("rev-parse", "HEAD").strip()

        with self.assertRaisesRegex(PublicationError, r"^publication refused$"):
            Publication().publish(plan)

        self.assertEqual(self.fixture._git("rev-parse", "HEAD").strip(), changed)
        self.assertFalse((self.fixture.repo / "projects" / "custom-app").exists())
        plan.cleanup()

    def test_refuses_detached_head_before_mutation(self) -> None:
        plan = Publication().prepare(self.fixture._request())
        before = self.fixture._git("rev-parse", "HEAD").strip()
        self.fixture._git("checkout", "--detach", "-q", before)
        with self.assertRaisesRegex(PublicationError, r"^publication refused$"):
            Publication().publish(plan)
        self.assertFalse((self.fixture.repo / "projects" / "custom-app").exists())
        plan.cleanup()

    def test_refuses_concurrent_publisher_before_mutation(self) -> None:
        plan = Publication().prepare(self.fixture._request())
        try:
            with self.assertRaisesRegex(
                PublicationError, r"^publication preparation refused$",
            ):
                Publication().prepare(self.fixture._request())
            self.assertFalse((self.fixture.repo / "projects" / "custom-app").exists())
        finally:
            plan.cleanup()

    def test_prepare_refuses_foreign_transaction_lock(self) -> None:
        lock_fd = os.open(self.fixture.transactions, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(PublicationError, r"^publication preparation refused$"):
                Publication().prepare(self.fixture._request())
        finally:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)

    def test_refuses_source_mutation_before_repository_mutation(self) -> None:
        plan = Publication().prepare(self.fixture._request())
        (self.fixture.source / "compose.yaml").write_text("changed\n")
        with self.assertRaisesRegex(PublicationError, r"^publication refused$"):
            Publication().publish(plan)
        self.assertFalse((self.fixture.repo / "projects" / "custom-app").exists())
        plan.cleanup()

    def test_refuses_candidate_mutation_before_repository_mutation(self) -> None:
        plan = Publication().prepare(self.fixture._request())
        plan.candidate.chmod(0o700)
        candidate = plan.candidate / "compose.yaml"
        candidate.chmod(0o600)
        candidate.write_text("changed\n")
        with self.assertRaisesRegex(PublicationError, r"^publication refused$"):
            Publication().publish(plan)
        self.assertFalse((self.fixture.repo / "projects" / "custom-app").exists())
        plan.cleanup()

    def test_refuses_destination_insertion_before_repository_mutation(self) -> None:
        plan = Publication().prepare(self.fixture._request())
        destination = self.fixture.repo / "projects" / "custom-app"
        destination.mkdir()
        (destination / "foreign").write_text("preserve\n")
        with self.assertRaises(PublicationError):
            Publication().publish(plan)
        self.assertEqual((destination / "foreign").read_text(), "preserve\n")
        plan.cleanup()

    def test_final_schema_valid_metadata_mutation_never_reports_success(self) -> None:
        plan = Publication().prepare(self.fixture._request())

        def mutate_destination() -> None:
            metadata = self.fixture.repo / "projects" / "custom-app" / "project.metadata.json"
            document = __import__("json").loads(metadata.read_text())
            document["evidence"]["configuration_commit"] = "f" * 40
            metadata.write_text(__import__("json").dumps(document, sort_keys=True, separators=(",", ":")) + "\n")

        with self.assertRaises(PublicationError):
            Publication(before_commit_hook=mutate_destination).publish(plan)
        self.assertEqual(self.fixture._git("rev-list", "--count", "HEAD").strip(), "1")

    def test_atomic_noreplace_preserves_insertion_at_rename_syscall(self) -> None:
        plan = Publication().prepare(self.fixture._request())
        destination = self.fixture.repo / "projects" / "custom-app"

        def insert_foreign() -> None:
            destination.mkdir()
            (destination / "foreign").write_text("preserve\n")

        with self.assertRaises(PublicationError):
            Publication(before_publish_rename_hook=insert_foreign).publish(plan)
        self.assertEqual((destination / "foreign").read_text(), "preserve\n")
        self.assertEqual(
            [path.name for path in (self.fixture.repo / "projects").iterdir()
             if path.name.startswith(".publication-")],
            [],
        )
        self.assertEqual(self.fixture._git("rev-list", "--count", "HEAD").strip(), "1")

    def test_post_rename_interrupt_preserves_exact_candidate_for_recovery(self) -> None:
        plan = Publication().prepare(self.fixture._request())

        def interrupt() -> None:
            raise RuntimeError("post-rename interruption")

        with self.assertRaises(PublicationError):
            Publication(after_publish_rename_hook=interrupt).publish(plan)
        destination = self.fixture.repo / "projects" / "custom-app"
        self.assertEqual(
            (destination / "project.metadata.json").read_bytes(),
            next(item.content for item in plan.inventory if item.path == "project.metadata.json"),
        )
        self.assertEqual(self.fixture._git("rev-list", "--count", "HEAD").strip(), "1")

    def test_noreplace_lost_response_is_classified_from_exact_destination(self) -> None:
        plan = Publication().prepare(self.fixture._request())
        candidate_identity = plan.candidate.stat().st_ino
        original = publication_tests.publication_module._renameat2

        def lose_response(*arguments):
            original(*arguments)
            raise KeyboardInterrupt()

        with mock.patch.object(
            publication_tests.publication_module, "_renameat2", side_effect=lose_response,
        ), self.assertRaisesRegex(
            PublicationRecoveryRequired,
            r"^publication preparation recovery required$",
        ):
            Publication().publish(plan)
        destination = self.fixture.repo / "projects" / "custom-app"
        self.assertEqual(candidate_identity, destination.stat().st_ino)
        self.assertFalse(plan.candidate.exists())
        self.assertEqual([], [
            path.name for path in (self.fixture.repo / "projects").iterdir()
            if path.name.startswith(".publication-")
        ])
        self.assertEqual(self.fixture._git("rev-list", "--count", "HEAD").strip(), "1")
        plan.cleanup()

    def test_exchange_race_preserves_old_foreign_and_new_without_public_temp(self) -> None:
        plan, destination, old_files = self._prepare_existing_update()
        before_head = self.fixture._git("rev-parse", "HEAD").strip()
        held_original = self.fixture.repo / "projects" / "custom-app-original"

        def replace_with_foreign() -> None:
            destination.rename(held_original)
            destination.mkdir()
            (destination / "foreign-sentinel").write_bytes(b"foreign sentinel\n")

        before_fds = len(os.listdir("/proc/self/fd"))
        with self.assertRaisesRegex(
            PublicationRecoveryRequired,
            r"^publication preparation recovery required$",
        ):
            Publication(before_publish_rename_hook=replace_with_foreign).publish(plan)

        self.assertEqual(
            old_files,
            {path.relative_to(held_original).as_posix(): path.read_bytes()
             for path in held_original.rglob("*") if path.is_file()},
        )
        self.assertEqual(b"foreign sentinel\n", (destination / "foreign-sentinel").read_bytes())
        self.assertTrue(plan.candidate.is_dir())
        self.assertEqual(
            {item.path: item.content for item in plan.inventory},
            {path.relative_to(plan.candidate).as_posix(): path.read_bytes()
             for path in plan.candidate.rglob("*") if path.is_file()},
        )
        self.assertEqual([], [
            path.name for path in (self.fixture.repo / "projects").iterdir()
            if path.name.startswith(".publication-")
        ])
        self.assertEqual(before_head, self.fixture._git("rev-parse", "HEAD").strip())
        self.assertEqual(before_fds, len(os.listdir("/proc/self/fd")))
        plan.cleanup()

    def _assert_exchange_race_interruption(self, phase: str) -> None:
        plan, destination, old_files = self._prepare_existing_update()
        before_head = self.fixture._git("rev-parse", "HEAD").strip()
        candidate_identity = plan.candidate.stat().st_ino
        old_identity = destination.stat().st_ino
        held_original = self.fixture.repo / "projects" / "custom-app-original"
        saw_exact_exchange = False

        def race() -> None:
            destination.rename(held_original)
            destination.mkdir()
            (destination / "foreign-sentinel").write_bytes(b"foreign sentinel\n")
            if phase == "before_exchange":
                raise KeyboardInterrupt()

        def interrupt() -> None:
            raise KeyboardInterrupt()

        def interrupt_after_exchange() -> None:
            nonlocal saw_exact_exchange
            saw_exact_exchange = (
                destination.stat().st_ino == candidate_identity
                and plan.candidate.stat().st_ino == old_identity
            )
            raise KeyboardInterrupt()

        keywords = {}
        if phase == "after_exchange":
            keywords["after_publish_rename_hook"] = interrupt_after_exchange
        else:
            keywords["before_publish_rename_hook"] = race
            if phase == "before_rollback":
                keywords["before_publish_rollback_hook"] = interrupt
            elif phase == "after_rollback":
                keywords["after_publish_rollback_hook"] = interrupt
        with self.assertRaisesRegex(
            PublicationRecoveryRequired,
            r"^publication preparation recovery required$",
        ):
            Publication(**keywords).publish(plan)
        self.assertEqual(before_head, self.fixture._git("rev-parse", "HEAD").strip())
        self.assertEqual([], [
            path.name for path in (self.fixture.repo / "projects").iterdir()
            if path.name.startswith(".publication-")
        ])
        if phase == "after_exchange":
            self.assertTrue(saw_exact_exchange)
            self.assertEqual(candidate_identity, destination.stat().st_ino)
            retained = plan.candidate.parent / "previous-project"
            self.assertEqual(old_identity, retained.stat().st_ino)
        else:
            self.assertEqual(candidate_identity, plan.candidate.stat().st_ino)
            self.assertEqual(b"foreign sentinel\n", (destination / "foreign-sentinel").read_bytes())
            self.assertEqual(old_identity, held_original.stat().st_ino)
            self.assertEqual(
                old_files,
                {path.relative_to(held_original).as_posix(): path.read_bytes()
                 for path in held_original.rglob("*") if path.is_file()},
            )
        plan.cleanup()

    def test_interrupt_before_exchange_is_classified_from_namespace(self) -> None:
        self._assert_exchange_race_interruption("before_exchange")

    def test_interrupt_immediately_after_exchange_is_classified_from_namespace(self) -> None:
        self._assert_exchange_race_interruption("after_exchange")

    def test_interrupt_before_rollback_still_restores_foreign_destination(self) -> None:
        self._assert_exchange_race_interruption("before_rollback")

    def test_interrupt_immediately_after_rollback_preserves_all_three(self) -> None:
        self._assert_exchange_race_interruption("after_rollback")

    def test_exchange_interruptions_preserve_exact_namespace_and_do_not_commit(self) -> None:
        for phase in ("after_publish_rename_hook",):
            with self.subTest(phase=phase):
                plan, destination, old_files = self._prepare_existing_update()
                before_head = self.fixture._git("rev-parse", "HEAD").strip()

                def interrupt() -> None:
                    raise KeyboardInterrupt()

                with self.assertRaisesRegex(
                    PublicationRecoveryRequired,
                    r"^publication preparation recovery required$",
                ):
                    Publication(**{phase: interrupt}).publish(plan)
                self.assertEqual(before_head, self.fixture._git("rev-parse", "HEAD").strip())
                self.assertEqual([], [
                    path.name for path in (self.fixture.repo / "projects").iterdir()
                    if path.name.startswith(".publication-")
                ])
                observed = {
                    path.relative_to(destination).as_posix(): path.read_bytes()
                    for path in destination.rglob("*") if path.is_file()
                }
                new_files = {item.path: item.content for item in plan.inventory}
                self.assertIn(observed, (old_files, new_files))
                session_files = {
                    path.relative_to(plan.candidate.parent.parent).as_posix(): path.read_bytes()
                    for path in plan.candidate.parent.parent.rglob("*") if path.is_file()
                }
                for name, content in (old_files if observed == new_files else new_files).items():
                    self.assertIn(content, session_files.values(), name)
                plan.cleanup()


if __name__ == "__main__":
    unittest.main()
