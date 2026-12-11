import json
import os
import shutil
import tempfile
import unittest
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import catalog.schema as catalog_schema

from catalog.render import (
    RenderBindings,
    RenderedFile,
    _validate_normalized_compose,
    canonical_project_digest,
    render_catalog_project,
)
from catalog.schema import CatalogProject, ProjectMetadata, ValidationError
from catalog.state import CatalogProvenance, StateInput, StateResult, classify_state


ROOT = Path(__file__).resolve().parents[2]
FIXTURE_ROOT = ROOT / "catalog/fixtures/valid/render-project"
SERVICE_ID = "svc_0123456789abcdef0123456789abcdef"
HOST_ID = "host_0123456789abcdef0123456789abcdef"


def catalog_entry(source_root=FIXTURE_ROOT):
    return CatalogProject(
        "render-project",
        "1",
        "6e517e1257ec5f93d45de9eb7fedce9a9623e4620422305490b4857347a9273b",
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

    def test_requires_vendored_normalized_compose_model(self):
        without_model = tuple(
            item for item in source_inventory() if item.path != "compose.rendered.json"
        )
        entry = replace(catalog_entry(), catalog_project_digest=inventory_digest(without_model))
        with self.assertRaisesRegex(ValidationError, "normalized Compose model is required"):
            render_catalog_project(
                entry,
                RenderBindings(SERVICE_ID, HOST_ID),
                FIXTURE_ROOT,
                source_loader=lambda _root, _entry: without_model,
            )

    def test_rejects_mutable_source_image_when_catalog_digest_is_recomputed(self):
        changed = tuple(
            RenderedFile(
                item.path,
                item.executable,
                item.content.replace(
                    b"docker.io/library/busybox@sha256:66a6306db78bf2dbf3487f293aa8d6990d8e506fdffab9cc43fe422becf886e4",
                    b"busybox:latest",
                ),
            )
            if item.path == "compose.yaml" else item
            for item in source_inventory()
        )
        entry = replace(catalog_entry(), catalog_project_digest=inventory_digest(changed))

        with self.assertRaisesRegex(ValidationError, "Compose image"):
            render_catalog_project(
                entry,
                RenderBindings(SERVICE_ID, HOST_ID),
                FIXTURE_ROOT,
                source_loader=lambda _root, _entry: changed,
            )

    def test_rejects_pinned_source_image_that_differs_from_normalized_model(self):
        different = b"docker.io/library/busybox@sha256:" + b"a" * 64
        changed = tuple(
            RenderedFile(
                item.path,
                item.executable,
                item.content.replace(
                    b"docker.io/library/busybox@sha256:66a6306db78bf2dbf3487f293aa8d6990d8e506fdffab9cc43fe422becf886e4",
                    different,
                ),
            )
            if item.path == "compose.yaml" else item
            for item in source_inventory()
        )
        entry = replace(catalog_entry(), catalog_project_digest=inventory_digest(changed))
        with self.assertRaisesRegex(ValidationError, "complete Compose model|do not match normalized model"):
            render_catalog_project(
                entry,
                RenderBindings(SERVICE_ID, HOST_ID),
                FIXTURE_ROOT,
                source_loader=lambda _root, _entry: changed,
            )

    def test_accepts_quoted_pinned_source_image_with_comment(self):
        image = b"docker.io/library/busybox@sha256:66a6306db78bf2dbf3487f293aa8d6990d8e506fdffab9cc43fe422becf886e4"
        changed = tuple(
            RenderedFile(
                item.path,
                item.executable,
                item.content.replace(image, b'"' + image + b'" # reviewed image'),
            )
            if item.path == "compose.yaml" else item
            for item in source_inventory()
        )
        entry = replace(catalog_entry(), catalog_project_digest=inventory_digest(changed))
        rendered = render_catalog_project(
            entry,
            RenderBindings(SERVICE_ID, HOST_ID),
            FIXTURE_ROOT,
            source_loader=lambda _root, _entry: changed,
        )
        self.assertIn(b'"' + image + b'" # reviewed image', rendered.file_bytes("compose.yaml"))

    def test_rejects_missing_variable_tagged_or_duplicate_source_images(self):
        pinned_line = (
            b"    image: docker.io/library/busybox@sha256:"
            b"66a6306db78bf2dbf3487f293aa8d6990d8e506fdffab9cc43fe422becf886e4\n"
        )
        replacements = (
            b"    build: .\n",
            b"    image: ${IMAGE}\n",
            b"    image: !reviewed docker.io/library/busybox@sha256:" + b"a" * 64 + b"\n",
            pinned_line + pinned_line,
        )
        for replacement in replacements:
            changed = tuple(
                RenderedFile(
                    item.path,
                    item.executable,
                    item.content.replace(pinned_line, replacement),
                )
                if item.path == "compose.yaml" else item
                for item in source_inventory()
            )
            entry = replace(catalog_entry(), catalog_project_digest=inventory_digest(changed))
            with self.subTest(replacement=replacement), self.assertRaises(ValidationError):
                render_catalog_project(
                    entry,
                    RenderBindings(SERVICE_ID, HOST_ID),
                    FIXTURE_ROOT,
                    source_loader=lambda _root, _entry, files=changed: files,
                )

    def test_rejects_complete_model_drift_with_recomputed_catalog_digest(self):
        changed = tuple(
            RenderedFile(
                item.path,
                item.executable,
                item.content.replace(b"      - infinity\n", b"      - forever\n"),
            )
            if item.path == "compose.yaml" else item
            for item in source_inventory()
        )
        entry = replace(catalog_entry(), catalog_project_digest=inventory_digest(changed))
        with self.assertRaisesRegex(ValidationError, "complete Compose model"):
            render_catalog_project(
                entry,
                RenderBindings(SERVICE_ID, HOST_ID),
                FIXTURE_ROOT,
                source_loader=lambda _root, _entry: changed,
            )

    def test_rejects_privileged_source_drift_with_recomputed_catalog_digest(self):
        image_line = (
            b"    image: docker.io/library/busybox@sha256:"
            b"66a6306db78bf2dbf3487f293aa8d6990d8e506fdffab9cc43fe422becf886e4\n"
        )
        changed = tuple(
            RenderedFile(
                item.path,
                item.executable,
                item.content.replace(image_line, image_line + b"    privileged: true\n"),
            )
            if item.path == "compose.yaml" else item
            for item in source_inventory()
        )
        entry = replace(catalog_entry(), catalog_project_digest=inventory_digest(changed))
        with self.assertRaisesRegex(ValidationError, "privileged|complete Compose model"):
            render_catalog_project(
                entry,
                RenderBindings(SERVICE_ID, HOST_ID),
                FIXTURE_ROOT,
                source_loader=lambda _root, _entry: changed,
            )

    def test_deep_normalized_compose_json_is_a_redacted_validation_error(self):
        hostile = (b"[" * 100_000) + b"0" + (b"]" * 100_000)
        with self.assertRaisesRegex(ValidationError, "^invalid normalized Compose model$"):
            _validate_normalized_compose(hostile)

    def test_bounded_json_loader_rejects_collections_duplicates_memory_and_deadline(self):
        hostile_documents = (
            json.dumps(list(range(catalog_schema.MAX_COLLECTION_ITEMS + 1))).encode(),
            json.dumps(
                {str(index): index for index in range(catalog_schema.MAX_COLLECTION_ITEMS + 1)}
            ).encode(),
            (b"[" * (catalog_schema.MAX_JSON_DEPTH + 1))
            + b"0"
            + (b"]" * (catalog_schema.MAX_JSON_DEPTH + 1)),
            b'{"services":{},"services":{}}',
            b"{",
            b"\xff",
            b" " * (catalog_schema.MAX_RAW_JSON_BYTES + 1),
        )
        for hostile in hostile_documents:
            with self.subTest(size=len(hostile)), self.assertRaisesRegex(
                ValidationError, "^invalid normalized Compose model$"
            ):
                _validate_normalized_compose(hostile)

        with patch.object(catalog_schema.json, "loads", side_effect=MemoryError):
            with self.assertRaisesRegex(ValidationError, "^invalid normalized Compose model$"):
                _validate_normalized_compose(b"{}")
        with patch("catalog.render.json.dumps", side_effect=MemoryError):
            with self.assertRaisesRegex(ValidationError, "^invalid normalized Compose model$"):
                _validate_normalized_compose(
                    (FIXTURE_ROOT / "compose.rendered.json").read_bytes()
                )
        with patch.object(catalog_schema.time, "monotonic", side_effect=(0.0, float("inf"))):
            with self.assertRaisesRegex(ValidationError, "^invalid normalized Compose model$"):
                _validate_normalized_compose(b"{}")

    def test_rejects_mutable_image_even_when_catalog_digest_is_recomputed(self):
        changed = []
        for item in source_inventory():
            if item.path == "compose.rendered.json":
                model = json.loads(item.content)
                model["services"]["app"]["image"] = "busybox:latest"
                item = RenderedFile(
                    item.path,
                    item.executable,
                    (json.dumps(model, sort_keys=True, separators=(",", ":")) + "\n").encode(),
                )
            changed.append(item)
        changed = tuple(changed)
        entry = replace(catalog_entry(), catalog_project_digest=inventory_digest(changed))

        with self.assertRaisesRegex(ValidationError, "immutable sha256 digest"):
            render_catalog_project(
                entry,
                RenderBindings(SERVICE_ID, HOST_ID),
                FIXTURE_ROOT,
                source_loader=lambda _root, _entry: changed,
            )

    def test_rejects_open_or_noncanonical_normalized_compose_shapes(self):
        mutations = (
            lambda model: model.update({"unexpected": {}}),
            lambda model: model["services"]["app"].update({"unexpected": True}),
            lambda model: model["services"]["app"].pop("image"),
        )
        for mutate in mutations:
            changed = []
            for item in source_inventory():
                if item.path == "compose.rendered.json":
                    model = json.loads(item.content)
                    mutate(model)
                    item = RenderedFile(
                        item.path,
                        item.executable,
                        (json.dumps(model, sort_keys=True, separators=(",", ":")) + "\n").encode(),
                    )
                changed.append(item)
            changed = tuple(changed)
            entry = replace(catalog_entry(), catalog_project_digest=inventory_digest(changed))
            with self.subTest(model=json.loads(next(
                item.content for item in changed if item.path == "compose.rendered.json"
            ))), self.assertRaises(ValidationError):
                render_catalog_project(
                    entry,
                    RenderBindings(SERVICE_ID, HOST_ID),
                    FIXTURE_ROOT,
                    source_loader=lambda _root, _entry, files=changed: files,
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
            source_loader=lambda _root, _entry: tuple(reversed(changed)),
        )
        baseline = render_catalog_project(catalog_entry(), RenderBindings(SERVICE_ID, HOST_ID), FIXTURE_ROOT)

        self.assertNotEqual(rendered.catalog_project_digest, baseline.catalog_project_digest)
        self.assertNotEqual(rendered.desired_configuration_sha256, baseline.desired_configuration_sha256)
        self.assertTrue(next(item for item in rendered.inventory if item.path == "compose.yaml").executable)

    def test_only_metadata_is_excluded_from_published_desired_digest(self):
        rendered = render_catalog_project(
            catalog_entry(), RenderBindings(SERVICE_ID, HOST_ID), FIXTURE_ROOT
        )
        published_paths = {item.path for item in rendered.inventory}
        definitions = tuple(
            item for item in source_inventory() if item.path != "project.metadata.json"
        )

        self.assertIn("compose.rendered.json", published_paths)
        self.assertIn("project.metadata.json", published_paths)
        self.assertEqual(rendered.desired_configuration_sha256, inventory_digest(definitions))
        self.assertEqual(rendered.catalog_project_digest, inventory_digest(source_inventory()))

    def test_published_inventory_validates_as_project_metadata(self):
        rendered = render_catalog_project(
            catalog_entry(), RenderBindings(SERVICE_ID, HOST_ID), FIXTURE_ROOT
        )
        with tempfile.TemporaryDirectory() as temporary:
            project = Path(temporary) / "projects/render-project"
            project.mkdir(parents=True)
            for item in rendered.inventory:
                destination = project / item.path
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(item.content)
                destination.chmod(0o755 if item.executable else 0o644)
            metadata = ProjectMetadata.from_json(
                rendered.file_bytes("project.metadata.json"),
                project,
                {HOST_ID: {"render-project"}},
            )
        self.assertEqual(metadata.desired_configuration_sha256, rendered.desired_configuration_sha256)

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

    def test_injected_loader_cannot_bypass_inventory_policy(self):
        baseline = source_inventory()
        oversized = (*baseline, RenderedFile("large.txt", False, b"x" * (4 * 1024 * 1024 + 1)))
        too_many = (*baseline, *(RenderedFile(f"extra-{index}.txt", False, b"safe\n") for index in range(300)))
        unsafe_yaml = (*baseline, RenderedFile("unsafe.yaml", False, b"value: {nested: true}\n"))
        plaintext = (*baseline, RenderedFile("notes.txt", False, b"PASSWORD=literal-value\n"))
        for inventory in (oversized, too_many, unsafe_yaml, plaintext):
            entry = replace(catalog_entry(), catalog_project_digest=inventory_digest(inventory))
            with self.subTest(files=len(inventory)), self.assertRaises(ValidationError):
                render_catalog_project(
                    entry,
                    RenderBindings(SERVICE_ID, HOST_ID),
                    FIXTURE_ROOT,
                    source_loader=lambda _root, _entry, files=inventory: files,
                )

        for unsafe_root in ("/tmp/e\u0301", "/tmp/control\u0001root"):
            with self.subTest(root=unsafe_root), self.assertRaisesRegex(
                ValidationError, "canonical absolute path"
            ):
                render_catalog_project(
                    catalog_entry(),
                    RenderBindings(SERVICE_ID, HOST_ID),
                    unsafe_root,
                    source_loader=lambda _root, _entry: baseline,
                )

    def test_rejects_same_content_inode_swap_after_file_open(self):
        with tempfile.TemporaryDirectory() as temporary:
            project = Path(temporary) / "render-project"
            shutil.copytree(FIXTURE_ROOT, project)
            original_read = catalog_schema._read_regular_file
            swapped = False

            def swap_after_open(descriptor, expected, deadline):
                nonlocal swapped
                target = os.readlink(f"/proc/self/fd/{descriptor}")
                if not swapped and target == os.fspath(project / "compose.yaml"):
                    content = (project / "compose.yaml").read_bytes()
                    replacement = project / "replacement"
                    replacement.write_bytes(content)
                    os.replace(replacement, project / "compose.yaml")
                    swapped = True
                return original_read(descriptor, expected, deadline)

            with patch.object(catalog_schema, "_read_regular_file", side_effect=swap_after_open):
                with self.assertRaisesRegex(ValidationError, "changed during validation"):
                    render_catalog_project(
                        catalog_entry(),
                        RenderBindings(SERVICE_ID, HOST_ID),
                        project,
                    )
            self.assertTrue(swapped)

    def test_rejects_unsafe_or_extra_identity_substitutions(self):
        entry = catalog_entry()
        cases = (
            {"service_id": SERVICE_ID + "\n", "designated_host": HOST_ID},
            {"service_id": SERVICE_ID, "designated_host": HOST_ID, "hostname": "evil"},
            {"service_id": 1, "designated_host": HOST_ID},
            {"service_id": SERVICE_ID, "designated_host": None},
        )
        for bindings in cases:
            with self.subTest(bindings=bindings), self.assertRaisesRegex(ValidationError, "unsafe render bindings"):
                render_catalog_project(entry, bindings, FIXTURE_ROOT)

    def test_public_render_boundary_rejects_hostile_subclasses_before_behavior(self):
        calls = []

        class HostileEntry(CatalogProject):
            def __getattribute__(self, name):
                calls.append(("entry", name))
                raise AssertionError("hostile CatalogProject behavior executed")

        class HostileBindings(RenderBindings):
            def __getattribute__(self, name):
                calls.append(("bindings", name))
                raise AssertionError("hostile RenderBindings behavior executed")

        class HostileDict(dict):
            def __iter__(self):
                calls.append(("dict", "iter"))
                raise AssertionError("hostile dict behavior executed")

            def items(self):
                calls.append(("dict", "items"))
                raise AssertionError("hostile dict behavior executed")

        class HostilePath(type(Path())):
            def __fspath__(self):
                calls.append(("path", "fspath"))
                raise AssertionError("hostile path behavior executed")

        class HostileMapping(Mapping):
            def __iter__(self):
                calls.append(("mapping", "iter"))
                raise AssertionError("hostile mapping behavior executed")

            def __len__(self):
                calls.append(("mapping", "len"))
                raise AssertionError("hostile mapping behavior executed")

            def __getitem__(self, key):
                calls.append(("mapping", "getitem"))
                raise AssertionError("hostile mapping behavior executed")

        cases = (
            (HostileEntry(*vars(catalog_entry()).values()), RenderBindings(SERVICE_ID, HOST_ID), FIXTURE_ROOT),
            (catalog_entry(), HostileBindings(SERVICE_ID, HOST_ID), FIXTURE_ROOT),
            (catalog_entry(), HostileDict(service_id=SERVICE_ID, designated_host=HOST_ID), FIXTURE_ROOT),
            (catalog_entry(), HostileMapping(), FIXTURE_ROOT),
            (catalog_entry(), RenderBindings(SERVICE_ID, HOST_ID), HostilePath(FIXTURE_ROOT)),
        )
        for entry, bindings, root in cases:
            with self.subTest(kind=type(entry).__name__ + type(bindings).__name__ + type(root).__name__):
                with self.assertRaisesRegex(ValidationError, "invalid catalog project entry|unsafe render bindings|canonical absolute path"):
                    render_catalog_project(entry, bindings, root)
        self.assertEqual([], calls)

    def test_injected_inventory_rejects_hostile_outer_and_file_subclasses_without_behavior(self):
        calls = []

        class HostileIterable:
            def __iter__(self):
                calls.append("iter")
                raise AssertionError("hostile iterable executed")

        class HostileFile(RenderedFile):
            def __getattribute__(self, name):
                calls.append("file-" + name)
                raise AssertionError("hostile RenderedFile executed")

        class HostileList(list):
            def __iter__(self):
                calls.append("list-iter")
                raise AssertionError("hostile list executed")

        for loaded in (
            HostileIterable(), HostileList(source_inventory()),
            (HostileFile("compose.yaml", False, b"safe\n"),),
        ):
            with self.subTest(kind=type(loaded).__name__), self.assertRaisesRegex(
                ValidationError, "^invalid catalog source inventory$"
            ):
                render_catalog_project(
                    catalog_entry(), RenderBindings(SERVICE_ID, HOST_ID), FIXTURE_ROOT,
                    source_loader=lambda _root, _entry, value=loaded: value,
                )
        self.assertEqual([], calls)

    def test_rendered_project_file_lookup_rejects_str_subclass_before_equality(self):
        rendered = render_catalog_project(
            catalog_entry(), RenderBindings(SERVICE_ID, HOST_ID), FIXTURE_ROOT
        )
        calls = []

        class HostileString(str):
            def __eq__(self, other):
                calls.append("eq")
                raise AssertionError("hostile equality executed")

            def __str__(self):
                calls.append("str")
                raise AssertionError("hostile string conversion executed")

        with self.assertRaisesRegex(ValidationError, "^unsafe rendered project path$"):
            rendered.file_bytes(HostileString("compose.yaml"))
        self.assertEqual([], calls)


if __name__ == "__main__":
    unittest.main()
