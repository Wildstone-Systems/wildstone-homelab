from __future__ import annotations

import json
import os
import stat
import unittest
from pathlib import Path
from unittest import mock

from catalog.publication import (
    JOURNAL_PHASES,
    Publication,
    PublicationError,
    PublicationRecoveryRequired,
    RecoveryRequest,
)
from catalog.tests import test_publication as publication_tests


class PublicationRecoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fixture = publication_tests.PublicationPrepareTests(
            "test_prepare_custom_project_is_read_only"
        )
        self.fixture.setUp()
        self.request = self.fixture._request()

    def tearDown(self) -> None:
        self.fixture.tearDown()

    def _recovery_request(self) -> RecoveryRequest:
        return RecoveryRequest(
            repository_root=self.request.repository_root,
            catalog_path=self.request.catalog_path,
            catalog_source_root=self.request.catalog_source_root,
            known_hosts=self.request.known_hosts,
            observing_host=self.request.observing_host,
            project_name=self.request.project_name,
            transaction_root=self.request.transaction_root,
        )

    def _journal(self) -> tuple[Path, dict[str, object]]:
        sessions = list(self.fixture.transactions.iterdir())
        self.assertEqual(1, len(sessions))
        journal = sessions[0] / "journal.json"
        return journal, json.loads(journal.read_text(encoding="utf-8"))

    def test_journal_is_closed_private_and_secret_free(self) -> None:
        plan = Publication().prepare(self.request)

        def stop(phase, _plan) -> None:
            if phase == "after_phase_prepared":
                raise KeyboardInterrupt()

        with self.assertRaises(PublicationRecoveryRequired):
            Publication(_fault_injector=stop).publish(plan)

        journal, document = self._journal()
        self.assertEqual(
            {
                "schema_version", "request_id", "project_name", "service_id",
                "pre_head", "pre_index_tree", "expected_candidate_digest",
                "expected_paths", "expected_state", "phase", "repository_identity",
                "projects_identity", "session_identity",
            },
            set(document),
        )
        self.assertEqual(1, document["schema_version"])
        self.assertEqual("prepared", document["phase"])
        self.assertEqual(0o600, stat.S_IMODE(journal.stat(follow_symlinks=False).st_mode))
        raw = journal.read_bytes()
        self.assertEqual(
            json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode() + b"\n",
            raw,
        )
        for item in document["expected_paths"]:
            self.assertEqual({"path", "hash", "mode"}, set(item))
        for forbidden in (b"services:", b"secret", b"credential", b"/run/wildstone", b".git"):
            self.assertNotIn(forbidden, raw.lower())

    def test_journal_parser_rejects_unknown_duplicate_and_noncanonical_bytes(self) -> None:
        plan = Publication().prepare(self.request)

        def stop(phase, _plan) -> None:
            if phase == "after_phase_prepared":
                raise KeyboardInterrupt()

        with self.assertRaises(PublicationRecoveryRequired):
            Publication(_fault_injector=stop).publish(plan)
        journal, document = self._journal()
        session = journal.parent
        session.chmod(0o700)
        valid = journal.read_bytes()
        cases = {
            "unknown": dict(document, attacker_diagnostic="forbidden"),
            "unsupported": dict(document, schema_version=2),
        }
        for name, changed in cases.items():
            with self.subTest(name=name):
                journal.write_bytes(
                    json.dumps(changed, sort_keys=True, separators=(",", ":")).encode() + b"\n"
                )
                journal.chmod(0o600)
                with self.assertRaisesRegex(
                    PublicationError, r"^publication recovery refused$",
                ):
                    Publication().recover(self._recovery_request())
                self.assertTrue(journal.exists())
        duplicate = valid.replace(b'{"expected_candidate_digest"', b'{"phase":"prepared","expected_candidate_digest"')
        journal.write_bytes(duplicate)
        journal.chmod(0o600)
        with self.assertRaisesRegex(PublicationError, r"^publication recovery refused$"):
            Publication().recover(self._recovery_request())
        self.assertTrue(journal.exists())

    def test_precommit_recovery_restores_exact_clean_state_and_is_idempotent(self) -> None:
        before = self.fixture._git("rev-parse", "HEAD").strip()
        plan = Publication().prepare(self.request)

        def stop(phase, _plan) -> None:
            if phase == "after_phase_files-published":
                raise SystemExit(91)

        with self.assertRaises(PublicationRecoveryRequired):
            Publication(_fault_injector=stop).publish(plan)
        self.assertTrue((self.fixture.repo / "projects" / "custom-app").exists())

        recovered = Publication().recover(self._recovery_request())
        self.assertEqual("recovered-precommit", recovered.outcome)
        self.assertEqual(before, self.fixture._git("rev-parse", "HEAD").strip())
        self.assertEqual("", self.fixture._git("status", "--porcelain=v1", "--ignored"))
        self.assertFalse((self.fixture.repo / "projects" / "custom-app").exists())
        retained = list(self.fixture.transactions.iterdir())
        self.assertEqual(1, len(retained))
        self.assertFalse((retained[0] / "journal.json").exists())
        self.assertTrue((retained[0] / "projects" / "quarantine-project").is_dir())
        self.assertEqual(0o500, stat.S_IMODE(retained[0].stat().st_mode))

        absent = Publication().recover(self._recovery_request())
        self.assertEqual("no-journal", absent.outcome)

    def test_commit_landed_before_phase_write_finishes_without_duplicate_commit(self) -> None:
        plan = Publication().prepare(self.request)

        def stop(phase, _plan) -> None:
            if phase == "before_phase_commit-verified":
                raise KeyboardInterrupt()

        with self.assertRaises(PublicationRecoveryRequired):
            Publication(_fault_injector=stop).publish(plan)
        self.assertEqual("2", self.fixture._git("rev-list", "--count", "HEAD").strip())

        recovered = Publication().recover(self._recovery_request())
        self.assertEqual("recovered-postcommit", recovered.outcome)
        self.assertEqual("2", self.fixture._git("rev-list", "--count", "HEAD").strip())
        self.assertTrue((self.fixture.repo / "projects" / "custom-app").is_dir())
        self.assertEqual([], list(self.fixture.transactions.iterdir()))

    def test_unexpected_head_requires_manual_recovery_and_preserves_everything(self) -> None:
        plan = Publication().prepare(self.request)

        def stop(phase, _plan) -> None:
            if phase == "after_phase_files-published":
                raise KeyboardInterrupt()

        with self.assertRaises(PublicationRecoveryRequired):
            Publication(_fault_injector=stop).publish(plan)
        (self.fixture.repo / "foreign").write_text("preserve\n")
        self.fixture._git("add", "--", "foreign")
        self.fixture._git("commit", "-q", "-m", "foreign")
        journal, before = self._journal()

        result = Publication().recover(self._recovery_request())
        self.assertEqual("manual-recovery-required", result.outcome)
        self.assertTrue(journal.exists())
        self.assertEqual(before, json.loads(journal.read_text()))
        self.assertEqual("preserve\n", (self.fixture.repo / "foreign").read_text())
        self.assertTrue((self.fixture.repo / "projects" / "custom-app").exists())

    def test_recovery_process_death_after_namespace_moves_converges_on_retry(self) -> None:
        plan = Publication().prepare(self.request)

        def stop_publication(phase, _plan) -> None:
            if phase == "after_phase_files-published":
                raise KeyboardInterrupt()

        with self.assertRaises(PublicationRecoveryRequired):
            Publication(_fault_injector=stop_publication).publish(plan)

        def die_during_recovery(phase, _unused) -> None:
            if phase == "recovery_after_candidate_quarantine":
                raise SystemExit(92)

        with self.assertRaises(SystemExit):
            Publication(_fault_injector=die_during_recovery).recover(
                self._recovery_request()
            )
        self.assertEqual(
            "recovered-precommit", Publication().recover(self._recovery_request()).outcome,
        )
        self.assertEqual("1", self.fixture._git("rev-list", "--count", "HEAD").strip())
        self.assertEqual("", self.fixture._git("status", "--porcelain=v1", "--ignored"))

    def test_existing_project_precommit_recovery_restores_old_bytes(self) -> None:
        from catalog.tests.test_publication_git import PublicationGitTests
        helper = PublicationGitTests()
        helper.fixture = self.fixture
        plan, destination, old_files = helper._prepare_existing_update()

        def stop(phase, _plan) -> None:
            if phase == "after_phase_files-published":
                raise KeyboardInterrupt()

        with self.assertRaises(PublicationRecoveryRequired):
            Publication(_fault_injector=stop).publish(plan)
        result = Publication().recover(self._recovery_request())
        self.assertEqual("recovered-precommit", result.outcome)
        self.assertEqual(
            old_files,
            {
                path.relative_to(destination).as_posix(): path.read_bytes()
                for path in destination.rglob("*") if path.is_file()
            },
        )
        self.assertEqual("", self.fixture._git("status", "--porcelain=v1", "--ignored"))

    def test_fault_matrix_before_and_after_every_phase_converges_in_fresh_instance(self) -> None:
        postcommit = {"commit-verified", "classification-verified"}
        for phase_index, phase in enumerate(JOURNAL_PHASES):
            for boundary in ("before", "after"):
                with self.subTest(phase=phase, boundary=boundary):
                    fixture = publication_tests.PublicationPrepareTests(
                        "test_prepare_custom_project_is_read_only"
                    )
                    fixture.setUp()
                    try:
                        request = fixture._request()
                        plan = Publication().prepare(request)
                        exception = KeyboardInterrupt if phase_index % 2 else SystemExit

                        def stop(observed, _plan) -> None:
                            if observed == f"{boundary}_phase_{phase}":
                                raise exception(91)

                        with self.assertRaises(PublicationRecoveryRequired):
                            Publication(_fault_injector=stop).publish(plan)
                        recovered = Publication().recover(RecoveryRequest(
                            repository_root=request.repository_root,
                            catalog_path=request.catalog_path,
                            catalog_source_root=request.catalog_source_root,
                            known_hosts=request.known_hosts,
                            observing_host=request.observing_host,
                            project_name=request.project_name,
                            transaction_root=request.transaction_root,
                        ))
                        expected = (
                            "recovered-postcommit"
                            if phase in postcommit
                            else "recovered-precommit"
                        )
                        self.assertEqual(expected, recovered.outcome)
                        self.assertEqual(
                            "2" if expected == "recovered-postcommit" else "1",
                            fixture._git("rev-list", "--count", "HEAD").strip(),
                        )
                        self.assertEqual(
                            "", fixture._git("status", "--porcelain=v1", "--ignored"),
                        )
                    finally:
                        fixture.tearDown()

    def test_journal_atomic_replace_lost_response_is_recovered_from_landed_file(self) -> None:
        plan = Publication().prepare(self.request)
        from catalog.tests import test_publication as publication_module_fixture
        original = publication_module_fixture.publication_module.os.replace
        lost = False

        def replace_then_interrupt(*arguments, **keywords):
            nonlocal lost
            original(*arguments, **keywords)
            if not lost and arguments[1] == "journal.json":
                lost = True
                raise KeyboardInterrupt()

        with mock.patch.object(
            publication_module_fixture.publication_module.os,
            "replace", side_effect=replace_then_interrupt,
        ), self.assertRaises(PublicationRecoveryRequired):
            Publication().publish(plan)
        self.assertTrue(lost)
        self.assertEqual(
            "recovered-precommit",
            Publication().recover(self._recovery_request()).outcome,
        )

    def test_all_phase_names_are_exact(self) -> None:
        self.assertEqual(
            (
                "prepared", "candidate-verified", "publication-started",
                "files-published", "index-verified", "commit-attempted",
                "commit-verified", "classification-verified",
            ),
            JOURNAL_PHASES,
        )


if __name__ == "__main__":
    unittest.main()
