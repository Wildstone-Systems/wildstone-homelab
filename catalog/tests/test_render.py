import json
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from catalog.render import (
    RenderBindings,
    RenderedFile,
    canonical_project_digest,
    render_catalog_project,
)
from catalog.schema import CatalogProject, ValidationError
from catalog.state import CatalogProvenance, StateInput, StateResult, classify_state


ROOT = Path(__file__).resolve().parents[2]
FIXTURE_ROOT = ROOT / "catalog/fixtures/valid/render-project"
SERVICE_ID = "svc_0123456789abcdef0123456789abcdef"
HOST_ID = "host_0123456789abcdef0123456789abcdef"


def catalog_entry(source_root=FIXTURE_ROOT):
    return CatalogProject(
        "render-project",
        "1",
        "b90943afb45334d5d1f9b4c890fe41b8a003ac32efa88b43b748f0917ad0f799",
        "projects/render-project",
        "project.metadata.json",
    )


def source_inventory():
    return tuple(
        RenderedFile(path.name, False, path.read_bytes())
        for path in sorted(FIXTURE_ROOT.iterdir())
        if path.is_file()
    )


def inventory_digest(items):
    return canonical_project_digest((item.path, item.executable, item.content) for item in items)


class DeterministicRenderTests(unittest.TestCase):
    def test_identical_inputs_produce_identical_inventory(self):
        entry = catalog_entry()
        forward = RenderBindings(service_id=SERVICE_ID, designated_host=HOST_ID)
        reverse = RenderBindings(**dict(reversed(tuple(vars(forward).items()))))
        previous = Path.cwd()
        with tempfile.TemporaryDirectory() as temporary:
            try:
                os.chdir(temporary)
                first = render_catalog_project(entry, forward, FIXTURE_ROOT)
                os.chdir("/")
                second = render_catalog_project(entry, reverse, FIXTURE_ROOT)
            finally:
                os.chdir(previous)

        self.assertEqual(first.inventory, second.inventory)
        self.assertEqual(tuple(item.path for item in first.inventory), tuple(sorted(item.path for item in first.inventory)))
        self.assertTrue(all(item.content.endswith(b"\n") for item in first.inventory))
        metadata = json.loads(first.file_bytes("project.metadata.json"))
        self.assertEqual(metadata["service_id"], SERVICE_ID)
        self.assertEqual(metadata["designated_host"], HOST_ID)
        self.assertEqual(metadata["desired_configuration_sha256"], first.desired_configuration_sha256)
        self.assertEqual(metadata["catalog"]["digest"], first.catalog_project_digest)
        self.assertEqual(first.catalog_project_digest, entry.catalog_project_digest)

    def test_rejects_catalog_entry_whose_digest_does_not_match_reviewed_artifacts(self):
        entry = replace(catalog_entry(), catalog_project_digest="0" * 64)
        with self.assertRaisesRegex(ValidationError, "catalog project digest mismatch"):
            render_catalog_project(
                entry,
                RenderBindings(service_id=SERVICE_ID, designated_host=HOST_ID),
                FIXTURE_ROOT,
            )

    def test_identity_bindings_change_only_metadata_not_the_two_source_digests(self):
        entry = catalog_entry()
        first = render_catalog_project(entry, RenderBindings(SERVICE_ID, HOST_ID), FIXTURE_ROOT)
        second = render_catalog_project(
            entry,
            RenderBindings("svc_" + "f" * 32, "host_" + "e" * 32),
            FIXTURE_ROOT,
        )

        self.assertEqual(first.catalog_project_digest, second.catalog_project_digest)
        self.assertEqual(first.desired_configuration_sha256, second.desired_configuration_sha256)
        self.assertNotEqual(first.file_bytes("project.metadata.json"), second.file_bytes("project.metadata.json"))

    def test_definition_bytes_and_executable_bits_feed_both_digests(self):
        original = source_inventory()
        compose_index = next(index for index, item in enumerate(original) if item.path == "compose.yaml")
        changed = list(original)
        compose = changed[compose_index]
        changed[compose_index] = RenderedFile(compose.path, True, compose.content + b"# reviewed change\n")
        changed = tuple(changed)
        changed_entry = replace(catalog_entry(), catalog_project_digest=inventory_digest(changed))

        rendered = render_catalog_project(
            changed_entry,
            RenderBindings(SERVICE_ID, HOST_ID),
            FIXTURE_ROOT,
            source_loader=lambda _root, _entry: reversed(changed),
        )
        baseline = render_catalog_project(catalog_entry(), RenderBindings(SERVICE_ID, HOST_ID), FIXTURE_ROOT)

        self.assertNotEqual(rendered.catalog_project_digest, baseline.catalog_project_digest)
        self.assertNotEqual(rendered.desired_configuration_sha256, baseline.desired_configuration_sha256)
        self.assertTrue(next(item for item in rendered.inventory if item.path == "compose.yaml").executable)

    def test_metadata_is_excluded_from_its_own_desired_digest(self):
        original = source_inventory()
        changed = tuple(
            RenderedFile(item.path, item.executable, item.content + b" \n")
            if item.path == "project.metadata.json" else item
            for item in original
        )
        changed_entry = replace(catalog_entry(), catalog_project_digest=inventory_digest(changed))
        rendered = render_catalog_project(
            changed_entry,
            RenderBindings(SERVICE_ID, HOST_ID),
            FIXTURE_ROOT,
            source_loader=lambda _root, _entry: changed,
        )
        baseline = render_catalog_project(catalog_entry(), RenderBindings(SERVICE_ID, HOST_ID), FIXTURE_ROOT)

        self.assertNotEqual(rendered.catalog_project_digest, baseline.catalog_project_digest)
        self.assertEqual(rendered.desired_configuration_sha256, baseline.desired_configuration_sha256)

    def test_committed_local_definition_change_preserves_provenance_and_is_modified(self):
        rendered = render_catalog_project(catalog_entry(), RenderBindings(SERVICE_ID, HOST_ID), FIXTURE_ROOT)
        local_digest = "f" * 64
        evidence = StateInput(
            head_present=True,
            head_valid=True,
            candidate_differs=False,
            catalog_provenance=CatalogProvenance(
                "render-project", "1", rendered.catalog_project_digest
            ),
            catalog_resolves=True,
            metadata_digest=local_digest,
            head_digest=local_digest,
            catalog_desired_digest=rendered.desired_configuration_sha256,
        )
        self.assertIs(classify_state(evidence), StateResult.MODIFIED)

    def test_rejects_unsafe_or_extra_identity_substitutions(self):
        entry = catalog_entry()
        cases = (
            {"service_id": SERVICE_ID + "\n", "designated_host": HOST_ID},
            {"service_id": SERVICE_ID, "designated_host": HOST_ID, "hostname": "evil"},
        )
        for bindings in cases:
            with self.subTest(bindings=bindings), self.assertRaisesRegex(ValidationError, "unsafe render bindings"):
                render_catalog_project(entry, bindings, FIXTURE_ROOT)


if __name__ == "__main__":
    unittest.main()
