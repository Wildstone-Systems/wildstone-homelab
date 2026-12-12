from __future__ import annotations

import json
import os
import stat
import unittest
from pathlib import Path
from unittest import mock

from catalog.publication import (
    JOURNAL_PHASES,
    PUBLICATION_FAULT_BOUNDARIES,
    PUBLICATION_FAULT_BOUNDARY_NAMES,
    Publication,
    PublicationError,
    PublicationRecoveryRequired,
    RecoveryRequest,
)
from catalog.tests import test_publication as publication_tests
from catalog import publication as publication_module

EXHAUSTIVE_RECOVERY = os.environ.get("WILDSTONE_EXHAUSTIVE_RECOVERY_TESTS") == "1"
EXHAUSTIVE_REASON = "set WILDSTONE_EXHAUSTIVE_RECOVERY_TESTS=1 for the complete 186-case site-aware matrix"

PUBLICATION_SITE = "publication"
RECOVERY_SITE = "recovery"


class ProcessDeath(BaseException):
    pass


FAILURE_CLASSES = (ProcessDeath, KeyboardInterrupt, SystemExit)
SPECIAL_PRIMARY_EVENTS = {
    "before_namespace_exchange", "after_namespace_exchange",
    "before_namespace_rollback", "after_namespace_rollback",
    "before_private_quarantine", "after_private_quarantine",
    "before_host_authority_capture", "after_host_authority_capture",
}
MAIN_PRIMARY_EVENTS = tuple(
    event for event in PUBLICATION_FAULT_BOUNDARIES
    if event not in SPECIAL_PRIMARY_EVENTS
)
EXCHANGE_PRIMARY_EVENTS = ("before_namespace_exchange", "after_namespace_exchange")
ROLLBACK_PRIMARY_EVENTS = ("before_namespace_rollback", "after_namespace_rollback")
QUARANTINE_PRIMARY_EVENTS = ("before_private_quarantine", "after_private_quarantine")
HOST_AUTHORITY_PRIMARY_EVENTS = (
    "before_host_authority_capture", "after_host_authority_capture",
)
HOST_AUTHORITY_OBSERVED_CLASSES = FAILURE_CLASSES
RECOVERY_CLASSIFICATION_EVENTS = (
    "before_classification_start", "after_classification_start",
    "before_classification_result", "after_classification_result",
)
RECOVERY_CLASSIFICATION_OBSERVED_CLASSES = FAILURE_CLASSES
RECOVERY_REENTRY_EVENTS = (
    "before_journal_cleanup_unlink", "after_journal_cleanup_unlink",
    "before_journal_cleanup_dir_fsync", "after_journal_cleanup_dir_fsync",
)


class PublicationRecoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fixture = publication_tests.PublicationPrepareTests(
            "test_prepare_custom_project_is_read_only"
        )
        self.fixture.setUp()
        self.request = self.fixture._request()
        self.known_hosts_path = self.fixture.root / "recovery-known-hosts-input.json"
        self.known_hosts_path.write_text(json.dumps({
            "schema_version": 1,
            "hosts": {
                self.request.observing_host: [self.request.project_name],
            },
        }, sort_keys=True), encoding="utf-8")

    def tearDown(self) -> None:
        self.fixture.tearDown()

    def _recovery_request(self) -> RecoveryRequest:
        return RecoveryRequest(
            repository_root=self.request.repository_root,
            catalog_path=self.request.catalog_path,
            catalog_source_root=self.request.catalog_source_root,
            known_hosts_path=self.known_hosts_path,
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

    def test_journal_parser_requires_exact_canonical_bytes(self) -> None:
        plan = Publication().prepare(self.request)
        document = publication_module._journal_document(plan, "prepared")
        canonical = publication_module._encode_journal(document)
        self.assertEqual(document, publication_module._decode_journal(canonical))
        decoded = canonical.decode("utf-8")
        parsed = json.loads(decoded)
        variants = {
            "pretty-print": (json.dumps(parsed, indent=2, ensure_ascii=False) + "\n").encode(),
            "reversed-key-order": (json.dumps(dict(reversed(list(parsed.items()))), separators=(",", ":"), ensure_ascii=False) + "\n").encode(),
            "space-after-colon": decoded.replace(":", ": ", 1).encode(),
            "unicode-escape": canonical.replace(b"custom-app", b"custom\\u002dapp", 1),
            "bom": b"\xef\xbb\xbf" + canonical,
            "crlf": canonical[:-1] + b"\r\n",
            "trailing-byte": canonical + b" ",
            "trailing-newline": canonical + b"\n",
        }
        for name, raw in variants.items():
            with self.subTest(name=name), self.assertRaises(ValueError):
                publication_module._decode_journal(raw)

    def test_journal_expected_paths_require_canonical_safe_copy_spelling(self) -> None:
        plan = Publication().prepare(self.request)
        document = publication_module._journal_document(plan, "prepared")
        canonical = publication_module._encode_journal(document)
        self.assertEqual(document, publication_module._decode_journal(canonical))
        path_negatives = {
            "empty": "", "absolute": "/compose.yaml",
            "backslash": "dir\\compose.yaml", "dot": "./compose.yaml",
            "dot-component": "dir/./compose.yaml", "parent": "dir/../compose.yaml",
            "empty-component": "dir//compose.yaml", "trailing-slash": "dir/",
            "nul": "dir/na\x00me", "c0-control": "dir/na\x1fme",
            "c1-control": "dir/na\x85me", "del": "dir/na\x7fme",
            "bidi": "dir/na\u202eme", "leading-whitespace": " dir/compose.yaml",
            "component-leading-whitespace": "dir/ compose.yaml",
            "trailing-whitespace": "dir/compose.yaml ",
            "non-nfc": "dir/cafe\u0301", "component-too-long": "a" * 256,
            "path-too-long": "/".join(["a" * 250] * 17),
        }
        for name, path in path_negatives.items():
            changed = json.loads(canonical)
            changed["expected_paths"][0]["path"] = path
            with self.subTest(name=name), self.assertRaises(ValueError):
                publication_module._decode_journal(publication_module._encode_journal(changed))
        field_negatives = {
            "uppercase-hash": {"hash": "A" * 64},
            "short-hash": {"hash": "a" * 63},
            "unreviewed-mode": {"mode": "100600"},
        }
        for name, values in field_negatives.items():
            changed = json.loads(canonical)
            changed["expected_paths"][0].update(values)
            with self.subTest(name=name), self.assertRaises(ValueError):
                publication_module._decode_journal(publication_module._encode_journal(changed))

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

    def _assert_postcommit_recovery_boundary_converges(
        self, event: str, exception: type[BaseException],
    ) -> None:
        fixture = publication_tests.PublicationPrepareTests(
            "test_prepare_custom_project_is_read_only"
        )
        fixture.setUp()
        try:
            request = fixture._request()
            known_hosts_path = fixture.root / "known-hosts-authority.json"
            known_hosts_path.write_text(json.dumps({
                "schema_version": 1,
                "hosts": {request.observing_host: [request.project_name]},
            }, sort_keys=True), encoding="utf-8")
            plan = Publication().prepare(request)

            def stop_publish(phase, _plan) -> None:
                if phase == "before_phase_commit-verified":
                    raise KeyboardInterrupt()

            with self.assertRaises(PublicationRecoveryRequired):
                Publication(_fault_injector=stop_publish).publish(plan)
            # Model process death: release inherited descriptors without mutating evidence.
            plan._source_snapshot.close()
            plan._candidate_snapshot.close()
            if plan._destination_snapshot is not None:
                plan._destination_snapshot.close()
            plan._session._close()
            plan._projects_namespace.close()
            before_fds = len(os.listdir("/proc/self/fd"))
            recovery = RecoveryRequest(
                repository_root=request.repository_root,
                catalog_path=request.catalog_path,
                catalog_source_root=request.catalog_source_root,
                known_hosts_path=known_hosts_path,
                observing_host=request.observing_host,
                project_name=request.project_name,
                transaction_root=request.transaction_root,
            )
            fired = False

            def die(observed, _unused) -> None:
                nonlocal fired
                if observed == event and not fired:
                    fired = True
                    raise exception(event)

            with self.assertRaises(exception):
                Publication(_fault_injector=die).recover(recovery)
            self.assertTrue(fired)
            self.assertEqual(before_fds, len(os.listdir("/proc/self/fd")))
            sessions = list(fixture.transactions.iterdir())
            self.assertEqual(1, len(sessions))
            self.assertTrue((sessions[0] / "journal.json").is_file())
            self.assertEqual([], list(fixture.transactions.rglob(".recovery-*")))

            result = Publication().recover(recovery)
            self.assertEqual("recovered-postcommit", result.outcome)
            self.assertEqual("2", fixture._git("rev-list", "--count", "HEAD").strip())
            self.assertEqual("", fixture._git("status", "--porcelain=v1", "--ignored"))
            self.assertTrue((fixture.repo / "projects" / request.project_name).is_dir())
            self.assertEqual([], list(fixture.transactions.iterdir()))
            self.assertEqual("no-journal", Publication().recover(recovery).outcome)
            self.assertEqual("no-journal", Publication().recover(recovery).outcome)
            self.assertEqual("2", fixture._git("rev-list", "--count", "HEAD").strip())
            self.assertEqual(before_fds, len(os.listdir("/proc/self/fd")))
        finally:
            fixture.tearDown()

    @unittest.skipIf(EXHAUSTIVE_RECOVERY, "covered by exhaustive primary matrix")
    def test_representative_postcommit_authority_and_classification_death_retries_fresh(self) -> None:
        events = (
            *HOST_AUTHORITY_PRIMARY_EVENTS,
            *RECOVERY_CLASSIFICATION_EVENTS,
        )
        for event in events:
            with self.subTest(event=event):
                self._assert_postcommit_recovery_boundary_converges(event, ProcessDeath)

    @unittest.skipUnless(EXHAUSTIVE_RECOVERY, EXHAUSTIVE_REASON)
    def test_host_authority_boundaries_converge_for_all_death_classes(self) -> None:
        for event in HOST_AUTHORITY_PRIMARY_EVENTS:
            for exception in HOST_AUTHORITY_OBSERVED_CLASSES:
                with self.subTest(event=event, exception=exception.__name__):
                    self._assert_postcommit_recovery_boundary_converges(event, exception)

    @unittest.skipUnless(EXHAUSTIVE_RECOVERY, EXHAUSTIVE_REASON)
    def test_recovery_classification_boundaries_converge_for_all_death_classes(self) -> None:
        for event in RECOVERY_CLASSIFICATION_EVENTS:
            for exception in FAILURE_CLASSES:
                with self.subTest(event=event, exception=exception.__name__):
                    self._assert_postcommit_recovery_boundary_converges(event, exception)

    def test_postcommit_classification_uses_retained_known_host_authority(self) -> None:
        plan = Publication().prepare(self.request)

        def stop_publish(phase, _plan) -> None:
            if phase == "before_phase_commit-verified":
                raise KeyboardInterrupt()

        with self.assertRaises(PublicationRecoveryRequired):
            Publication(_fault_injector=stop_publish).publish(plan)
        held = self.known_hosts_path.with_name("known-hosts-held.json")

        def replace_after_capture(phase, _unused) -> None:
            if phase == "before_classification_start" and not held.exists():
                self.known_hosts_path.rename(held)
                self.known_hosts_path.write_text(
                    '{"replacement":"SECRET_AUTHORITY_TOKEN"}\n', encoding="utf-8",
                )

        result = Publication(_fault_injector=replace_after_capture).recover(
            self._recovery_request()
        )
        self.assertEqual("recovered-postcommit", result.outcome)
        self.assertEqual("2", self.fixture._git("rev-list", "--count", "HEAD").strip())
        self.assertIn("SECRET_AUTHORITY_TOKEN", self.known_hosts_path.read_text())
        self.assertEqual([], list(self.fixture.transactions.rglob(".recovery-*")))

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

    @unittest.skipIf(EXHAUSTIVE_RECOVERY, "covered by exhaustive primary matrix")
    def test_representative_boundary_families_converge_in_fresh_instance(self) -> None:
        cases = (
            ("before_phase_prepared_journal_write", SystemExit, "no-journal"),
            ("after_phase_files-published_journal_write", KeyboardInterrupt, "recovered-precommit"),
            ("after_phase_commit-verified_journal_write", ProcessDeath, "recovered-postcommit"),
        )
        for event, exception, expected in cases:
            with self.subTest(event=event, exception=exception.__name__):
                    fixture = publication_tests.PublicationPrepareTests(
                        "test_prepare_custom_project_is_read_only"
                    )
                    fixture.setUp()
                    try:
                        request = fixture._request()
                        plan = Publication().prepare(request)
                        def stop(observed, _plan) -> None:
                            if observed == event:
                                raise exception(91)

                        if expected == "no-journal":
                            with self.assertRaises(exception):
                                Publication(_fault_injector=stop).publish(plan)
                        else:
                            with self.assertRaises(PublicationRecoveryRequired):
                                Publication(_fault_injector=stop).publish(plan)
                        recovered = Publication().recover(RecoveryRequest(
                            repository_root=request.repository_root,
                            catalog_path=request.catalog_path,
                            catalog_source_root=request.catalog_source_root,
                            known_hosts_path=self.known_hosts_path,
                            observing_host=request.observing_host,
                            project_name=request.project_name,
                            transaction_root=request.transaction_root,
                        ))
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

    def test_fault_boundary_table_is_closed_and_complete(self) -> None:
        expected_names = tuple(
            [f"phase_{phase}_journal_write" for phase in JOURNAL_PHASES]
            + [
                "journal_temp_write", "journal_temp_fsync", "journal_rename",
                "journal_dir_fsync", "namespace_noreplace", "namespace_exchange",
                "namespace_rollback", "staging_add", "index_verification",
                "commit_launch", "commit_response", "postcommit_readback",
                "host_authority_capture", "classification_start", "classification_result",
                "journal_cleanup_unlink", "journal_cleanup_dir_fsync",
                "private_cleanup", "private_quarantine",
            ]
        )
        self.assertEqual(expected_names, PUBLICATION_FAULT_BOUNDARY_NAMES)
        self.assertEqual(27, len(PUBLICATION_FAULT_BOUNDARY_NAMES))
        self.assertEqual(
            tuple(
                event for name in expected_names
                for event in ("before_" + name, "after_" + name)
            ),
            PUBLICATION_FAULT_BOUNDARIES,
        )
        self.assertEqual(54, len(PUBLICATION_FAULT_BOUNDARIES))

    def test_site_aware_fault_matrix_case_ids_are_exact(self) -> None:
        required_publication = {
            (PUBLICATION_SITE, event, exception.__name__)
            for event in PUBLICATION_FAULT_BOUNDARIES
            for exception in FAILURE_CLASSES
        }
        observed_publication = [
            (PUBLICATION_SITE, event, exception.__name__)
            for events, exceptions in (
                (MAIN_PRIMARY_EVENTS, FAILURE_CLASSES),
                (EXCHANGE_PRIMARY_EVENTS, FAILURE_CLASSES),
                (ROLLBACK_PRIMARY_EVENTS, FAILURE_CLASSES),
                (QUARANTINE_PRIMARY_EVENTS, FAILURE_CLASSES),
                (HOST_AUTHORITY_PRIMARY_EVENTS, HOST_AUTHORITY_OBSERVED_CLASSES),
            )
            for event in events
            for exception in exceptions
        ]
        required_classification = {
            (RECOVERY_SITE, event, exception.__name__)
            for event in RECOVERY_CLASSIFICATION_EVENTS
            for exception in FAILURE_CLASSES
        }
        observed_classification = [
            (RECOVERY_SITE, event, exception.__name__)
            for event in RECOVERY_CLASSIFICATION_EVENTS
            for exception in RECOVERY_CLASSIFICATION_OBSERVED_CLASSES
        ]
        required_reentry = {
            (RECOVERY_SITE, event, exception.__name__)
            for event in RECOVERY_REENTRY_EVENTS
            for exception in FAILURE_CLASSES
        }
        observed_reentry = [
            (RECOVERY_SITE, event, exception.__name__)
            for event in RECOVERY_REENTRY_EVENTS
            for exception in FAILURE_CLASSES
        ]
        required = required_publication | required_classification | required_reentry
        observed = observed_publication + observed_classification + observed_reentry
        self.assertEqual(162, len(required_publication))
        self.assertEqual(12, len(required_classification))
        self.assertEqual(12, len(required_reentry))
        self.assertEqual(186, len(required))
        self.assertEqual(len(observed), len(set(observed)), "duplicate site-aware case ID")
        self.assertEqual(required, set(observed))

    @unittest.skipUnless(EXHAUSTIVE_RECOVERY, EXHAUSTIVE_REASON)
    def test_every_reachable_boundary_converges_for_all_three_death_classes(self) -> None:
        events = MAIN_PRIMARY_EVENTS
        self.assertEqual(46, len(events))
        for event in events:
            for exception in FAILURE_CLASSES:
                with self.subTest(event=event, exception=exception.__name__):
                    fixture = publication_tests.PublicationPrepareTests(
                        "test_prepare_custom_project_is_read_only"
                    )
                    fixture.setUp()
                    before_fds = len(os.listdir("/proc/self/fd"))
                    plan = None
                    try:
                        request = fixture._request()
                        plan = Publication().prepare(request)
                        fired = False

                        def die(observed, _plan) -> None:
                            nonlocal fired
                            if observed == event and not fired:
                                fired = True
                                raise exception(93)

                        try:
                            Publication(_fault_injector=die).publish(plan)
                        except (PublicationRecoveryRequired, ProcessDeath, KeyboardInterrupt, SystemExit):
                            pass
                        self.assertTrue(fired)
                        recovery_request = RecoveryRequest(
                            repository_root=request.repository_root,
                            catalog_path=request.catalog_path,
                            catalog_source_root=request.catalog_source_root,
                            known_hosts_path=self.known_hosts_path,
                            observing_host=request.observing_host,
                            project_name=request.project_name,
                            transaction_root=request.transaction_root,
                        )
                        first = Publication().recover(recovery_request)
                        commits = fixture._git("rev-list", "--count", "HEAD").strip()
                        self.assertIn(first.outcome, {
                            "no-journal", "recovered-precommit", "recovered-postcommit",
                        })
                        self.assertIn(commits, {"1", "2"})
                        self.assertEqual("", fixture._git("status", "--porcelain=v1", "--ignored"))
                        self.assertEqual(
                            "no-journal", Publication().recover(recovery_request).outcome,
                        )
                        if event in {
                            "after_journal_cleanup_unlink",
                            "before_journal_cleanup_dir_fsync",
                            "after_journal_cleanup_dir_fsync",
                        }:
                            self.assertFalse(any(
                                (session / "projects").exists()
                                for session in fixture.transactions.iterdir()
                            ))
                    finally:
                        if plan is not None and not plan._session.closed:
                            try:
                                plan._session.fault_injector = None
                                plan.cleanup()
                            except PublicationRecoveryRequired:
                                pass
                        self.assertEqual(
                            [], [path.name for path in (fixture.repo / "projects").iterdir()
                                 if path.name.startswith(".publication-")],
                        )
                        self.assertEqual(before_fds, len(os.listdir("/proc/self/fd")))
                        fixture.tearDown()

    @unittest.skipUnless(EXHAUSTIVE_RECOVERY, EXHAUSTIVE_REASON)
    def test_exchange_boundaries_converge_for_all_death_classes(self) -> None:
        from catalog.tests.test_publication_git import PublicationGitTests

        for event in EXCHANGE_PRIMARY_EVENTS:
            for exception in FAILURE_CLASSES:
                with self.subTest(event=event, exception=exception.__name__):
                    fixture = publication_tests.PublicationPrepareTests(
                        "test_prepare_custom_project_is_read_only"
                    )
                    fixture.setUp()
                    before_fds = len(os.listdir("/proc/self/fd"))
                    plan = None
                    try:
                        helper = PublicationGitTests()
                        helper.fixture = fixture
                        plan, destination, old_files = helper._prepare_existing_update()
                        request = fixture._request()
                        fired = False

                        def die(observed, _plan) -> None:
                            nonlocal fired
                            if observed == event and not fired:
                                fired = True
                                raise exception(95)

                        with self.assertRaises(PublicationRecoveryRequired):
                            Publication(_fault_injector=die).publish(plan)
                        self.assertTrue(fired)
                        recovery_request = RecoveryRequest(
                            repository_root=request.repository_root,
                            catalog_path=request.catalog_path,
                            catalog_source_root=request.catalog_source_root,
                            known_hosts_path=self.known_hosts_path,
                            observing_host=request.observing_host,
                            project_name=request.project_name,
                            transaction_root=request.transaction_root,
                        )
                        self.assertEqual(
                            "recovered-precommit", Publication().recover(recovery_request).outcome,
                        )
                        self.assertEqual(
                            old_files,
                            {path.relative_to(destination).as_posix(): path.read_bytes()
                             for path in destination.rglob("*") if path.is_file()},
                        )
                        self.assertEqual("", fixture._git("status", "--porcelain=v1", "--ignored"))
                        self.assertEqual("no-journal", Publication().recover(recovery_request).outcome)
                    finally:
                        if plan is not None and not plan._session.closed:
                            try:
                                plan._session.fault_injector = None
                                plan.cleanup()
                            except PublicationRecoveryRequired:
                                pass
                        self.assertEqual(
                            [], [path.name for path in (fixture.repo / "projects").iterdir()
                                 if path.name.startswith(".publication-")],
                        )
                        self.assertEqual(before_fds, len(os.listdir("/proc/self/fd")))
                        fixture.tearDown()

    @unittest.skipUnless(EXHAUSTIVE_RECOVERY, EXHAUSTIVE_REASON)
    def test_rollback_boundaries_preserve_unknown_state_for_all_death_classes(self) -> None:
        from catalog.tests.test_publication_git import PublicationGitTests

        for event in ROLLBACK_PRIMARY_EVENTS:
            for exception in FAILURE_CLASSES:
                with self.subTest(event=event, exception=exception.__name__):
                    fixture = publication_tests.PublicationPrepareTests(
                        "test_prepare_custom_project_is_read_only"
                    )
                    fixture.setUp()
                    try:
                        helper = PublicationGitTests()
                        helper.fixture = fixture
                        plan, destination, old_files = helper._prepare_existing_update()
                        request = fixture._request()
                        held_original = fixture.repo / "projects" / "custom-app-original"

                        def race() -> None:
                            destination.rename(held_original)
                            destination.mkdir()
                            (destination / "foreign-sentinel").write_bytes(b"foreign sentinel\n")

                        fired = False

                        def die(observed, _plan) -> None:
                            nonlocal fired
                            if observed == event and not fired:
                                fired = True
                                raise exception(96)

                        with self.assertRaises(PublicationRecoveryRequired):
                            Publication(
                                before_publish_rename_hook=race,
                                _fault_injector=die,
                            ).publish(plan)
                        self.assertTrue(fired)
                        recovery_request = RecoveryRequest(
                            repository_root=request.repository_root,
                            catalog_path=request.catalog_path,
                            catalog_source_root=request.catalog_source_root,
                            known_hosts_path=self.known_hosts_path,
                            observing_host=request.observing_host,
                            project_name=request.project_name,
                            transaction_root=request.transaction_root,
                        )
                        result = Publication().recover(recovery_request)
                        self.assertEqual("manual-recovery-required", result.outcome)
                        journal, _document = (
                            next(fixture.transactions.iterdir()) / "journal.json", None
                        )
                        self.assertTrue(journal.exists())
                        self.assertEqual(
                            old_files,
                            {path.relative_to(held_original).as_posix(): path.read_bytes()
                             for path in held_original.rglob("*") if path.is_file()},
                        )
                        self.assertEqual(
                            b"foreign sentinel\n", (destination / "foreign-sentinel").read_bytes(),
                        )
                        self.assertEqual(
                            "manual-recovery-required",
                            Publication().recover(recovery_request).outcome,
                        )
                    finally:
                        fixture.tearDown()

    @unittest.skipUnless(EXHAUSTIVE_RECOVERY, EXHAUSTIVE_REASON)
    def test_recovery_journal_cleanup_boundaries_leave_sealed_evidence(self) -> None:
        for event in RECOVERY_REENTRY_EVENTS:
            for exception in FAILURE_CLASSES:
                with self.subTest(event=event, exception=exception.__name__):
                    fixture = publication_tests.PublicationPrepareTests(
                        "test_prepare_custom_project_is_read_only"
                    )
                    fixture.setUp()
                    try:
                        request = fixture._request()
                        plan = Publication().prepare(request)

                        def stop_publish(observed, _plan) -> None:
                            if observed == "after_phase_files-published":
                                raise KeyboardInterrupt()

                        with self.assertRaises(PublicationRecoveryRequired):
                            Publication(_fault_injector=stop_publish).publish(plan)
                        fired = False

                        def die(observed, _plan) -> None:
                            nonlocal fired
                            if observed == event and not fired:
                                fired = True
                                raise exception(97)

                        recovery_request = RecoveryRequest(
                            repository_root=request.repository_root,
                            catalog_path=request.catalog_path,
                            catalog_source_root=request.catalog_source_root,
                            known_hosts_path=self.known_hosts_path,
                            observing_host=request.observing_host,
                            project_name=request.project_name,
                            transaction_root=request.transaction_root,
                        )
                        with self.assertRaises(exception):
                            Publication(_fault_injector=die).recover(recovery_request)
                        self.assertTrue(fired)
                        outcome = Publication().recover(recovery_request).outcome
                        expected = (
                            "recovered-precommit"
                            if event == "before_journal_cleanup_unlink"
                            else "no-journal"
                        )
                        self.assertEqual(expected, outcome)
                        retained = list(fixture.transactions.iterdir())
                        self.assertEqual(1, len(retained))
                        self.assertEqual(0o500, stat.S_IMODE(retained[0].stat().st_mode))
                        self.assertTrue((retained[0] / "projects" / "quarantine-project").is_dir())
                        self.assertEqual("", fixture._git("status", "--porcelain=v1", "--ignored"))
                    finally:
                        fixture.tearDown()

    def test_second_writer_and_recovery_refuse_while_root_lock_is_held(self) -> None:
        plan = Publication().prepare(self.request)
        with self.assertRaises(PublicationError):
            Publication().prepare(self.request)
        with self.assertRaises(PublicationError):
            Publication().recover(self._recovery_request())
        plan.cleanup()
        replacement = Publication().prepare(self.request)
        replacement.cleanup()

    @unittest.skipUnless(EXHAUSTIVE_RECOVERY, EXHAUSTIVE_REASON)
    def test_private_quarantine_boundaries_converge_for_all_death_classes(self) -> None:
        for event in QUARANTINE_PRIMARY_EVENTS:
            for exception in FAILURE_CLASSES:
                with self.subTest(event=event, exception=exception.__name__):
                    fixture = publication_tests.PublicationPrepareTests(
                        "test_prepare_custom_project_is_read_only"
                    )
                    fixture.setUp()
                    try:
                        request = fixture._request()
                        plan = Publication().prepare(request)

                        def stop_publish(observed, _plan) -> None:
                            if observed == "after_phase_files-published":
                                raise KeyboardInterrupt()

                        with self.assertRaises(PublicationRecoveryRequired):
                            Publication(_fault_injector=stop_publish).publish(plan)
                        fired = False

                        def die(observed, _plan) -> None:
                            nonlocal fired
                            if observed == event and not fired:
                                fired = True
                                raise exception(94)

                        recovery_request = RecoveryRequest(
                            repository_root=request.repository_root,
                            catalog_path=request.catalog_path,
                            catalog_source_root=request.catalog_source_root,
                            known_hosts_path=self.known_hosts_path,
                            observing_host=request.observing_host,
                            project_name=request.project_name,
                            transaction_root=request.transaction_root,
                        )
                        with self.assertRaises(exception):
                            Publication(_fault_injector=die).recover(recovery_request)
                        self.assertTrue(fired)
                        self.assertEqual(
                            "recovered-precommit", Publication().recover(recovery_request).outcome,
                        )
                        self.assertEqual(
                            "no-journal", Publication().recover(recovery_request).outcome,
                        )
                        retained = list(fixture.transactions.iterdir())
                        self.assertEqual(1, len(retained))
                        self.assertEqual(0o500, stat.S_IMODE(retained[0].stat().st_mode))
                        self.assertEqual("", fixture._git("status", "--porcelain=v1", "--ignored"))
                    finally:
                        fixture.tearDown()


if __name__ == "__main__":
    unittest.main()
