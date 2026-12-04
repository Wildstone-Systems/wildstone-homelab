from __future__ import annotations

import fcntl
import os
import unittest

from catalog.publication import Publication, PublicationError
from catalog.tests import test_publication as publication_tests


class PublicationGitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fixture = publication_tests.PublicationPrepareTests(
            "test_prepare_custom_project_is_read_only"
        )
        self.fixture.setUp()

    def tearDown(self) -> None:
        self.fixture.tearDown()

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
        lock_fd = os.open(self.fixture.transactions, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(PublicationError, r"^publication refused$"):
                Publication().publish(plan)
            self.assertFalse((self.fixture.repo / "projects" / "custom-app").exists())
        finally:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)
            plan.cleanup()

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


if __name__ == "__main__":
    unittest.main()
