from __future__ import annotations

import json
import stat
import unittest
import unicodedata

import catalog.publication as publication_module
import catalog.schema as schema
from catalog.publication import Publication, PublicationRecoveryRequired, RecoveryRequest
from catalog.render import _canonical_relative_path, canonical_project_digest
from catalog.tests import test_publication as publication_tests


ACCEPTED_PATHS = (
    "compose.yaml",
    "nested/ordinary internal space.txt",
    "café/é.txt",
    "a" * 255,
    "/".join("d" for _ in range(schema.MAX_PROJECT_DEPTH)),
)

REJECTED_PATHS = (
    "", "/absolute", "trailing/", "double//slash", "dot/./name", "parent/../name",
    "back\\slash", "nul\x00name", " cafe/name", "cafe /name", "dir/ name", "dir/name ",
    "dir/\tname", "dir/name\u00a0", "dir/na\u200bme", "dir/na\u202eme",
    "dir/cafe\u0301", "a" * 256,
    "/".join("d" for _ in range(schema.MAX_PROJECT_DEPTH + 1)),
)


class CanonicalProjectPathContractTests(unittest.TestCase):
    def _journal_with_path(self, path: str) -> dict[str, object]:
        return {
            "schema_version": 1,
            "request_id": "1" * 32,
            "project_name": "custom-app",
            "service_id": "svc_" + "1" * 32,
            "pre_head": "1" * 40,
            "pre_index_tree": "2" * 40,
            "expected_candidate_digest": "3" * 64,
            "expected_paths": [{"path": path, "hash": "4" * 64, "mode": "100644"}],
            "expected_state": "custom",
            "phase": "prepared",
            "repository_identity": {"device": 1, "inode": 1},
            "projects_identity": {"device": 1, "inode": 2},
            "session_identity": {"device": 1, "inode": 3},
        }

    def test_schema_render_and_journal_share_one_closed_path_language(self) -> None:
        for path in ACCEPTED_PATHS:
            with self.subTest(accepted=path):
                self.assertEqual(path, schema.validate_project_relative_path(path))
                self.assertEqual(path, _canonical_relative_path(path))
                document = self._journal_with_path(path)
                raw = publication_module._encode_journal(document)
                self.assertEqual(document, publication_module._decode_journal(raw))
        for path in REJECTED_PATHS:
            with self.subTest(rejected=repr(path)):
                with self.assertRaises(schema.ValidationError):
                    schema.validate_project_relative_path(path)
                with self.assertRaises(schema.ValidationError):
                    _canonical_relative_path(path)
                with self.assertRaises(ValueError):
                    publication_module._decode_journal(
                        publication_module._encode_journal(self._journal_with_path(path))
                    )

    def test_generated_unicode_and_boundary_paths_have_cross_layer_parity(self) -> None:
        accepted = tuple(
            f"nested/ordinary space {index:02d}.txt" for index in range(32)
        )
        category_samples = {
            "Cc": "\x85", "Cf": "\u200b", "Cs": "\ud800",
            "Co": "\ue000", "Cn": "\u0378",
        }
        rejected = tuple(
            f"nested/x{character}y.txt" for character in category_samples.values()
        )
        self.assertEqual(set(category_samples), {
            unicodedata.category(character) for character in category_samples.values()
        })
        for path in accepted:
            with self.subTest(accepted=path):
                self.assertEqual(path, schema.validate_project_relative_path(path))
                self.assertEqual(path, _canonical_relative_path(path))
                document = self._journal_with_path(path)
                self.assertEqual(
                    document,
                    publication_module._decode_journal(
                        publication_module._encode_journal(document)
                    ),
                )
        for path in rejected:
            with self.subTest(rejected=repr(path)):
                with self.assertRaises(schema.ValidationError):
                    schema.validate_project_relative_path(path)
                with self.assertRaises(schema.ValidationError):
                    _canonical_relative_path(path)
                with self.assertRaises(ValueError):
                    publication_module._encode_journal(self._journal_with_path(path))

    def test_validator_rejects_str_subclass_without_behavior(self) -> None:
        calls = []

        class HostileString(str):
            def encode(self, *args, **kwargs):
                calls.append("encode")
                raise AssertionError

            def __str__(self):
                calls.append("str")
                raise AssertionError

        with self.assertRaises(schema.ValidationError):
            schema.validate_project_relative_path(HostileString("compose.yaml"))
        self.assertEqual([], calls)

    def test_hostile_files_are_refused_before_transaction_or_repository_mutation(self) -> None:
        for path in (" leading.txt", "trailing.txt ", "zero\u200bwidth.txt", "bidi\u202ename.txt"):
            fixture = publication_tests.PublicationPrepareTests(
                "test_prepare_custom_project_is_read_only"
            )
            fixture.setUp()
            try:
                hostile = fixture.source / path
                hostile.write_text("safe definition\n", encoding="utf-8")
                hostile.chmod(0o640)
                with fixture.allowlist.open("a", encoding="utf-8") as stream:
                    stream.write(path + "\n")
                fixture.allowlist.chmod(0o600)
                before_head = fixture._git("rev-parse", "HEAD")
                with self.subTest(path=repr(path)), self.assertRaisesRegex(
                    Exception, "^publication preparation refused$"
                ):
                    Publication().prepare(fixture._request())
                self.assertEqual([], list(fixture.transactions.iterdir()))
                self.assertEqual(before_head, fixture._git("rev-parse", "HEAD"))
                self.assertFalse((fixture.repo / "projects/custom-app").exists())
            finally:
                fixture.tearDown()

    def test_accepted_edge_paths_round_trip_through_lost_response_recovery(self) -> None:
        fixture = publication_tests.PublicationPrepareTests(
            "test_prepare_custom_project_is_read_only"
        )
        fixture.setUp()
        try:
            edge_paths = ACCEPTED_PATHS[1:4]
            for relative in edge_paths:
                target = fixture.source.joinpath(*relative.split("/"))
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("reviewed edge\n", encoding="utf-8")
                target.chmod(0o640)
            definitions = []
            for target in fixture.source.rglob("*"):
                if target.is_file() and target.name != "project.metadata.json":
                    relative = target.relative_to(fixture.source).as_posix()
                    definitions.append((relative, bool(target.stat().st_mode & stat.S_IXUSR), target.read_bytes()))
            metadata_path = fixture.source / "project.metadata.json"
            metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
            metadata["desired_configuration_sha256"] = canonical_project_digest(definitions)
            metadata_path.write_text(
                json.dumps(metadata, sort_keys=True, separators=(",", ":")) + "\n",
                encoding="utf-8",
            )
            metadata_path.chmod(0o640)
            fixture.allowlist.write_text(
                "\n".join(sorted((*edge_paths, "compose.rendered.json", "compose.yaml", "project.metadata.json"))) + "\n",
                encoding="utf-8",
            )
            fixture.allowlist.chmod(0o600)
            plan = Publication().prepare(fixture._request())

            def lose_response(event, _plan):
                if event == "after_phase_files-published":
                    raise KeyboardInterrupt

            with self.assertRaises(PublicationRecoveryRequired):
                Publication(_fault_injector=lose_response).publish(plan)
            journal = next(fixture.transactions.iterdir()) / "journal.json"
            decoded = publication_module._decode_journal(journal.read_bytes())
            journal_paths = {item["path"] for item in decoded["expected_paths"]}
            self.assertTrue(set(edge_paths).issubset(journal_paths))
            known_hosts = fixture.root / "path-contract-known-hosts.json"
            request = fixture._request()
            known_hosts.write_text(json.dumps({
                "schema_version": 1,
                "hosts": {request.observing_host: [request.project_name]},
            }), encoding="utf-8")
            result = Publication().recover(RecoveryRequest(
                repository_root=fixture.repo,
                catalog_path=request.catalog_path,
                catalog_source_root=request.catalog_source_root,
                known_hosts_path=known_hosts,
                observing_host=request.observing_host,
                project_name=request.project_name,
                transaction_root=fixture.transactions,
            ))
            self.assertEqual("recovered-precommit", result.outcome)
        finally:
            fixture.tearDown()


if __name__ == "__main__":
    unittest.main()
