import json
import math
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from catalog import schema
from catalog.schema import BundledCatalog, ProjectMetadata, ValidationError
from catalog.tests.test_schema import HOST, PINNED_IMAGE, fixture_text, write_project


def write_sized_catalog_project(root: Path, project_id: str, sizes: tuple[int, ...]) -> dict[str, str]:
    project = root / "projects" / project_id
    project.mkdir(parents=True)
    for index, size in enumerate(sizes):
        with (project / f"payload-{index:02d}.bin").open("wb") as handle:
            handle.truncate(size)
    return {
        "catalog_project_id": project_id,
        "catalog_project_version": "1",
        "catalog_project_digest": "a" * 64,
        "template_root": f"projects/{project_id}",
        "metadata_template": "project.metadata.json",
    }


class HostileValidationTests(unittest.TestCase):
    def test_bounded_json_rejects_exponent_overflow_as_redacted_validation(self):
        for raw in (b"1e9999", b"-1e9999"):
            with self.subTest(raw=raw), self.assertRaisesRegex(ValidationError, "^invalid JSON$"):
                schema.load_bounded_json(raw)
        with patch.object(
            schema.json,
            "loads",
            return_value={"nested": [float("inf"), float("-inf"), float("nan")]},
        ):
            with self.assertRaisesRegex(ValidationError, "^invalid JSON$"):
                schema.load_bounded_json(b"{}")

    def test_bounded_json_rejects_numeric_conversion_failures(self):
        for converter, raw in (("int", b"1"), ("float", b"1.0")):
            with self.subTest(converter=converter), patch(
                f"builtins.{converter}", side_effect=ValueError("untrusted detail")
            ), self.assertRaisesRegex(ValidationError, "^invalid JSON$"):
                schema.load_bounded_json(raw)
        with patch.object(schema.json, "loads", side_effect=OverflowError("untrusted detail")):
            with self.assertRaisesRegex(ValidationError, "^invalid JSON$"):
                schema.load_bounded_json(b"1.0")

    def test_bounded_json_rejects_integer_digit_overflow_as_redacted_validation(self):
        with self.assertRaisesRegex(ValidationError, "^invalid JSON$"):
            schema.load_bounded_json(b"9" * 5_000)

    def test_bounded_json_rejects_numbers_above_deterministic_token_limits(self):
        hostile_numbers = (
            b"9" * 129,
            ("0." + ("1" * 127)).encode(),
        )
        for raw in hostile_numbers:
            with self.subTest(size=len(raw)), self.assertRaisesRegex(
                ValidationError, "^invalid JSON$"
            ):
                schema.load_bounded_json(raw)

    def test_bounded_json_accepts_finite_numeric_boundaries(self):
        integer = "9" * 128
        fraction = "0." + ("1" * 126)
        raw = (
            f"[{integer},-{integer},1.7976931348623157e308,-1.7976931348623157e308,"
            f"5e-324,-5e-324,{fraction},-{fraction}]"
        ).encode()

        values = schema.load_bounded_json(raw)

        self.assertEqual(values[:2], [int(integer), -int(integer)])
        self.assertTrue(all(math.isfinite(value) for value in values[2:]))

    def test_rejects_file_swapped_to_symlink_at_open_boundary(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = write_project(root)
            outside = root / "outside.yaml"
            outside.write_text("services: {}\n", encoding="utf-8")
            original_open = os.open
            swapped = False

            def swap_then_open(path, flags, *args, **kwargs):
                nonlocal swapped
                if path == "compose.yaml" and kwargs.get("dir_fd") is not None and not swapped:
                    swapped = True
                    (project / "compose.yaml").unlink()
                    (project / "compose.yaml").symlink_to(outside)
                return original_open(path, flags, *args, **kwargs)

            with patch("catalog.schema.os.open", side_effect=swap_then_open):
                with self.assertRaisesRegex(ValidationError, "unsafe project object"):
                    ProjectMetadata.from_json(
                        fixture_text("project-managed.json"), project, {HOST: {"example-app"}}
                    )
            self.assertTrue(swapped)

    def test_compose_model_is_parsed_from_retained_inventory_bytes(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = write_project(root)
            raw = fixture_text("project-managed.json")
            with patch.object(Path, "read_bytes", side_effect=AssertionError("pathname reopen")):
                parsed = ProjectMetadata.from_json(raw, project, {HOST: {"example-app"}})
            self.assertEqual(parsed.project_name, "example-app")

    def test_rejects_noncanonical_project_root_spellings(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = write_project(root)
            spellings = (
                os.path.relpath(project, Path.cwd()),
                f"{root}/./projects/example-app",
                f"{root}/projects/../projects/example-app",
                str(project).replace("/projects/", "//projects/"),
                f"{project}/",
            )
            for spelling in spellings:
                with self.subTest(spelling=spelling), self.assertRaisesRegex(
                    ValidationError, "canonical absolute"
                ):
                    ProjectMetadata.from_json(
                        fixture_text("project-managed.json"), spelling, {HOST: {"example-app"}}
                    )

    def test_rejects_project_root_identity_change_after_scan(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = write_project(root)
            replacement = root / "replacement"
            replacement.mkdir()
            original = schema._open_real_directory
            calls = 0

            def changed_root(path):
                nonlocal calls
                calls += 1
                return original(replacement if calls == 2 else path)

            with patch("catalog.schema._open_real_directory", side_effect=changed_root):
                with self.assertRaisesRegex(ValidationError, "project root changed"):
                    ProjectMetadata.from_json(
                        fixture_text("project-managed.json"), project, {HOST: {"example-app"}}
                    )

    def test_rejects_same_inode_same_size_file_mutation_after_read(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = write_project(root)
            target = project / "compose.rendered.json"
            original_scan = schema._contains_projected_plaintext
            rewritten = False

            def rewrite_after_read(content, deadline):
                nonlocal rewritten
                result = original_scan(content, deadline)
                if not rewritten:
                    rewritten = True
                    original = target.read_bytes()
                    changed = original.replace(b"8080", b"9999")
                    self.assertEqual(len(changed), len(original))
                    target.write_bytes(changed)
                return result

            with patch("catalog.schema._contains_projected_plaintext", side_effect=rewrite_after_read):
                with self.assertRaisesRegex(ValidationError, "project .* changed"):
                    ProjectMetadata.from_json(
                        fixture_text("project-managed.json"), project, {HOST: {"example-app"}}
                    )
            self.assertTrue(rewritten)

    def test_rejects_file_mutation_during_rendered_model_semantic_load(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = write_project(root)
            target = project / "compose.rendered.json"
            original_load = schema._load
            calls = 0
            rewritten = False

            def rewrite_after_second_load(raw, deadline=None):
                nonlocal calls, rewritten
                result = original_load(raw, deadline)
                calls += 1
                if calls == 2:
                    original = target.read_bytes()
                    changed = original.replace(b"8080", b"9999")
                    self.assertEqual(len(changed), len(original))
                    target.write_bytes(changed)
                    rewritten = True
                return result

            with patch("catalog.schema._load", side_effect=rewrite_after_second_load):
                with self.assertRaisesRegex(ValidationError, "project file changed"):
                    ProjectMetadata.from_json(
                        fixture_text("project-managed.json"), project, {HOST: {"example-app"}}
                    )
            self.assertTrue(rewritten)

    def test_rejects_post_read_namespace_replacement_without_fd_leaks(self):
        fd_root = Path("/proc/self/fd")
        baseline = len(tuple(fd_root.iterdir()))
        for _ in range(12):
            with tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                project = write_project(root)
                outside = root / "outside.json"
                outside.write_text('{"services": {}}', encoding="utf-8")
                original_scan = schema._contains_projected_plaintext
                swapped = False

                def swap_after_read(content, deadline):
                    nonlocal swapped
                    result = original_scan(content, deadline)
                    if not swapped:
                        swapped = True
                        target = project / "compose.rendered.json"
                        target.unlink()
                        target.symlink_to(outside)
                    return result

                with patch("catalog.schema._contains_projected_plaintext", side_effect=swap_after_read):
                    with self.assertRaises(ValidationError):
                        ProjectMetadata.from_json(
                            fixture_text("project-managed.json"), project, {HOST: {"example-app"}}
                        )
                self.assertTrue(swapped)
        self.assertEqual(len(tuple(fd_root.iterdir())), baseline)

    def test_rejects_oversize_file_before_reading_contents(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = write_project(root)
            huge = project / "innocent.txt"
            with huge.open("wb") as handle:
                handle.truncate(32 * 1024 * 1024)
            original_read = os.read
            bytes_requested = 0

            def recording_read(descriptor, size):
                nonlocal bytes_requested
                bytes_requested += size
                return original_read(descriptor, size)

            with patch("catalog.schema.os.read", side_effect=recording_read):
                with self.assertRaisesRegex(ValidationError, "project inventory exceeds v1 bounds"):
                    ProjectMetadata.from_json(
                        fixture_text("project-managed.json"), project, {HOST: {"example-app"}}
                    )
            self.assertLess(bytes_requested, 32 * 1024 * 1024)

    def test_rejects_raw_json_host_count_file_count_and_depth_bounds(self):
        production = json.dumps({
            "schema_version": 1,
            "catalog_id": "wildstone-bundled",
            "catalog_version": "1",
            "projects": [],
        })
        with self.assertRaisesRegex(ValidationError, "JSON input exceeds v1 bounds"):
            BundledCatalog.from_json(production + " " * (schema.MAX_RAW_JSON_BYTES + 1), Path.cwd())

        over_collection = json.dumps({
            "schema_version": 1,
            "catalog_id": "wildstone-bundled",
            "catalog_version": "1",
            "projects": [None] * (schema.MAX_COLLECTION_ITEMS + 1),
        })
        with self.assertRaisesRegex(ValidationError, "JSON document exceeds v1 bounds"):
            BundledCatalog.from_json(over_collection, Path.cwd())

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = write_project(root)
            registry = {HOST: {"example-app"}}
            registry.update({f"host_{index:032x}": {"other-app"} for index in range(schema.MAX_KNOWN_HOSTS + 1)})
            with self.assertRaisesRegex(ValidationError, "known-host registry exceeds v1 bounds"):
                ProjectMetadata.from_json(fixture_text("project-managed.json"), project, registry)

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = write_project(root)
            for index in range(schema.MAX_PROJECT_FILES + 1):
                (project / f"safe-{index}.txt").write_text("safe\n", encoding="utf-8")
            with self.assertRaisesRegex(ValidationError, "project object limit"):
                ProjectMetadata.from_json(fixture_text("project-managed.json"), project, {HOST: {"example-app"}})

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = write_project(root)
            nested = project
            for index in range(schema.MAX_PROJECT_DEPTH + 1):
                nested = nested / f"level-{index}"
                nested.mkdir()
            (nested / "safe.txt").write_text("safe\n", encoding="utf-8")
            with self.assertRaisesRegex(ValidationError, "project inventory exceeds v1 bounds"):
                ProjectMetadata.from_json(fixture_text("project-managed.json"), project, {HOST: {"example-app"}})

        nested: object = "leaf"
        for _ in range(schema.MAX_JSON_DEPTH + 1):
            nested = {"nested": nested}
        deeply_nested = json.dumps({
            "schema_version": 1,
            "catalog_id": "wildstone-bundled",
            "catalog_version": "1",
            "projects": [],
            "unknown": nested,
        })
        with self.assertRaisesRegex(ValidationError, "JSON document exceeds v1 bounds"):
            BundledCatalog.from_json(deeply_nested, Path.cwd())

    def test_accepts_two_individually_valid_129_file_projects(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            projects = []
            for project_id in ("project-one", "project-two"):
                project = root / "projects" / project_id
                project.mkdir(parents=True)
                for index in range(129):
                    (project / f"safe-{index:03d}.txt").write_text("safe\n", encoding="utf-8")
                projects.append({
                    "catalog_project_id": project_id,
                    "catalog_project_version": "1",
                    "catalog_project_digest": "a" * 64,
                    "template_root": f"projects/{project_id}",
                    "metadata_template": "project.metadata.json",
                })
            parsed = BundledCatalog.from_json(json.dumps({
                "schema_version": 1,
                "catalog_id": "wildstone-bundled",
                "catalog_version": "1",
                "projects": projects,
            }), root)
            self.assertEqual(len(parsed.projects), 2)

    def test_accepts_full_declared_operation_byte_boundary_within_deadline(self):
        self.assertEqual(4 * schema.MAX_PROJECT_FILE_BYTES, schema.MAX_PROJECT_TOTAL_BYTES)
        self.assertEqual(4 * schema.MAX_PROJECT_TOTAL_BYTES, schema.MAX_OPERATION_PROJECT_BYTES)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            projects = [
                write_sized_catalog_project(
                    root,
                    f"boundary-{index}",
                    (schema.MAX_PROJECT_FILE_BYTES,) * 4,
                )
                for index in range(4)
            ]
            parsed = BundledCatalog.from_json(json.dumps({
                "schema_version": 1,
                "catalog_id": "wildstone-bundled",
                "catalog_version": "1",
                "projects": projects,
            }), root)
            self.assertEqual(len(parsed.projects), 4)
            self.assertGreaterEqual(schema.VALIDATION_DEADLINE_SECONDS, 15.0)

    def test_rejects_real_inventory_above_operation_byte_boundary(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            projects = [
                write_sized_catalog_project(
                    root,
                    f"boundary-{index}",
                    (schema.MAX_PROJECT_FILE_BYTES,) * 4,
                )
                for index in range(4)
            ]
            projects.append(write_sized_catalog_project(root, "overflow", (1,)))
            with self.assertRaisesRegex(ValidationError, "project inventory exceeds v1 bounds"):
                BundledCatalog.from_json(json.dumps({
                    "schema_version": 1,
                    "catalog_id": "wildstone-bundled",
                    "catalog_version": "1",
                    "projects": projects,
                }), root)

    def test_operation_budget_rejects_aggregate_file_and_byte_overflow(self):
        self.assertEqual(schema.MAX_OPERATION_PROJECT_FILES, 4096)
        self.assertEqual(schema.MAX_OPERATION_PROJECT_BYTES, 64 * 1024 * 1024)
        file_budget = schema._ValidationBudget(float("inf"))
        for _ in range(schema.MAX_OPERATION_PROJECT_FILES):
            file_budget.charge_file(0)
        with self.assertRaisesRegex(ValidationError, "project inventory exceeds v1 bounds"):
            file_budget.charge_file(0)

        byte_budget = schema._ValidationBudget(float("inf"))
        byte_budget.charge_file(schema.MAX_OPERATION_PROJECT_BYTES)
        with self.assertRaisesRegex(ValidationError, "project inventory exceeds v1 bounds"):
            byte_budget.charge_file(1)

    def test_catalog_revalidates_all_template_snapshots_before_return(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            projects = []
            for index, project_id in enumerate(("app-one", "app-two"), start=1):
                template = root / "projects" / project_id
                template.mkdir(parents=True)
                (template / "safe.txt").write_text(f"value-{index}\n", encoding="utf-8")
                projects.append({
                    "catalog_project_id": project_id,
                    "catalog_project_version": "1",
                    "catalog_project_digest": f"{index}" * 64,
                    "template_root": f"projects/{project_id}",
                    "metadata_template": "project.metadata.json",
                })
            document = {
                "schema_version": 1,
                "catalog_id": "wildstone-bundled",
                "catalog_version": "1",
                "projects": projects,
            }
            target = root / "projects/app-one/safe.txt"
            original_inventory = schema._inventory_project
            inventories = 0
            rewritten = False

            def rewrite_first_template_after_second_inventory(path, budget):
                nonlocal inventories, rewritten
                result = original_inventory(path, budget)
                inventories += 1
                if inventories == 2:
                    original = target.read_bytes()
                    changed = original.replace(b"value-1", b"value-9")
                    self.assertEqual(len(changed), len(original))
                    target.write_bytes(changed)
                    rewritten = True
                return result

            with patch("catalog.schema._inventory_project", side_effect=rewrite_first_template_after_second_inventory):
                with self.assertRaisesRegex(ValidationError, "project file changed"):
                    BundledCatalog.from_json(json.dumps(document), root)
            self.assertTrue(rewritten)

    def test_project_object_cap_is_independent_from_regular_file_cap(self):
        with tempfile.TemporaryDirectory() as temporary:
            project = Path(temporary) / "projects/example-app"
            project.mkdir(parents=True)
            for index in range(4):
                (project / f"dir-{index}").mkdir()
            with patch.object(schema, "MAX_PROJECT_OBJECTS", 4):
                budget = schema._ValidationBudget(float("inf"))
                schema._inventory_project(project, budget)
                self.assertEqual(budget.project_files, 0)
                (project / "dir-overflow").mkdir()
                with self.assertRaisesRegex(ValidationError, "project object limit"):
                    schema._inventory_project(project, schema._ValidationBudget(float("inf")))

    def test_injected_snapshot_boundary_accepts_max_siblings_and_rejects_one_more(self):
        max_objects = 8
        max_siblings = 3
        max_work = (
            (1 + max_siblings) * (6 * max_objects + 8)
            + 2 * ((1 + max_siblings) + 2) + 1
        )
        budget_type = schema._ValidationBudget

        def bounded_budget(deadline):
            return budget_type(deadline, max_operation_object_work=max_work)

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = write_project(root)
            for index in range(6):
                (project / f"dir-{index}").mkdir()

            def add_sibling(index):
                project_name = f"sibling-{index}"
                document = json.loads(fixture_text("project-managed.json"))
                service_id = f"svc_{index:032x}"
                document["service_id"] = service_id
                document["project_name"] = project_name
                document["evidence"]["service_id"] = service_id
                document["routes"][0]["hostname"] = f"{project_name}.wildstone.home.arpa"
                sibling = write_project(
                    root,
                    metadata_text=json.dumps(document),
                    project_name=project_name,
                )
                for directory_index in range(5):
                    (sibling / f"dir-{directory_index}").mkdir()

            for index in range(1, max_siblings + 1):
                add_sibling(index)

            with (
                patch.object(schema, "MAX_PROJECT_OBJECTS", max_objects),
                patch.object(schema, "MAX_SIBLING_PROJECTS", max_siblings),
                patch.object(schema, "_ValidationBudget", side_effect=bounded_budget),
            ):
                parsed = ProjectMetadata.from_json(
                    fixture_text("project-managed.json"), project, {HOST: {"example-app"}}
                )
                self.assertEqual(parsed.project_name, "example-app")
                add_sibling(max_siblings + 1)
                with self.assertRaisesRegex(ValidationError, "sibling namespace limit"):
                    ProjectMetadata.from_json(
                        fixture_text("project-managed.json"), project, {HOST: {"example-app"}}
                    )

    def test_snapshot_revalidation_object_work_ceiling_matches_declared_maxima(self):
        expected_inventory_count = 1 + schema.MAX_SIBLING_PROJECTS
        expected_work_per_inventory = 6 * schema.MAX_PROJECT_OBJECTS + 8
        expected_parent_namespace_work = 2 * ((1 + schema.MAX_SIBLING_PROJECTS) + 2) + 1
        self.assertEqual(
            schema.MAX_OPERATION_OBJECT_WORK,
            expected_inventory_count * expected_work_per_inventory + expected_parent_namespace_work,
        )

    def test_accepts_declared_maximum_catalog_projects_and_files(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            projects = []
            for index in range(schema.MAX_COLLECTION_ITEMS):
                project_id = f"app-{index:03d}"
                project = root / "projects" / project_id
                project.mkdir(parents=True)
                (project / "safe.txt").write_text("safe\n", encoding="utf-8")
                projects.append({
                    "catalog_project_id": project_id,
                    "catalog_project_version": "1",
                    "catalog_project_digest": "a" * 64,
                    "template_root": f"projects/{project_id}",
                    "metadata_template": "project.metadata.json",
                })
            document = {
                "schema_version": 1,
                "catalog_id": "wildstone-bundled",
                "catalog_version": "1",
                "projects": projects,
            }
            parsed = BundledCatalog.from_json(json.dumps(document), root)
            self.assertEqual(len(parsed.projects), schema.MAX_COLLECTION_ITEMS)

            overflow = json.loads(json.dumps(document))
            overflow["projects"].append({
                "catalog_project_id": "app-overflow",
                "catalog_project_version": "1",
                "catalog_project_digest": "b" * 64,
                "template_root": "projects/app-overflow",
                "metadata_template": "project.metadata.json",
            })
            with self.assertRaisesRegex(ValidationError, "JSON document exceeds v1 bounds"):
                BundledCatalog.from_json(json.dumps(overflow), root)

    def test_rejects_injected_cumulative_catalog_byte_overflow(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project_roots = []
            for project_id in ("one", "two", "three"):
                project = root / "projects" / project_id
                project.mkdir(parents=True)
                for name in ("payload-a.bin", "payload-b.bin"):
                    with (project / name).open("wb") as handle:
                        handle.truncate(3 * 1024 * 1024)
                project_roots.append(project)
            budget = schema._ValidationBudget(
                float("inf"),
                max_operation_project_bytes=16 * 1024 * 1024,
            )
            schema._inventory_project(project_roots[0], budget)
            schema._inventory_project(project_roots[1], budget)
            with self.assertRaisesRegex(ValidationError, "project inventory exceeds v1 bounds"):
                schema._inventory_project(project_roots[2], budget)

    def test_accepts_valid_sibling_identity_evidence_and_route_shape(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = write_project(root)
            sibling_document = json.loads(fixture_text("project-managed.json"))
            sibling_document["service_id"] = "svc_ffffffffffffffffffffffffffffffff"
            sibling_document["project_name"] = "sibling-app"
            sibling_document["evidence"]["service_id"] = sibling_document["service_id"]
            sibling_document["routes"][0]["hostname"] = "sibling.wildstone.home.arpa"
            write_project(
                root,
                metadata_text=json.dumps(sibling_document),
                project_name="sibling-app",
            )
            parsed = ProjectMetadata.from_json(
                fixture_text("project-managed.json"), project, {HOST: {"example-app"}}
            )
            self.assertEqual(parsed.project_name, "example-app")

    def test_rejects_invalid_sibling_identity_types_evidence_and_directory_binding(self):
        mutations = (
            ("service_id", lambda document: document.__setitem__("service_id", True)),
            ("project_name", lambda document: document.__setitem__("project_name", False)),
            ("evidence", lambda document: document.__setitem__("evidence", True)),
            ("directory-binding", lambda document: document.__setitem__("project_name", "other-app")),
            ("route-shape", lambda document: document["routes"].__setitem__(0, True)),
            ("route-hostname", lambda document: document["routes"][0].__setitem__("hostname", False)),
        )
        for kind, mutate in mutations:
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                project = write_project(root)
                sibling_document = json.loads(fixture_text("project-managed.json"))
                sibling_document["service_id"] = "svc_ffffffffffffffffffffffffffffffff"
                sibling_document["project_name"] = "sibling-app"
                sibling_document["evidence"]["service_id"] = sibling_document["service_id"]
                sibling_document["routes"][0]["hostname"] = "sibling.wildstone.home.arpa"
                mutate(sibling_document)
                write_project(
                    root,
                    metadata_text=json.dumps(sibling_document),
                    project_name="sibling-app",
                )
                with self.assertRaisesRegex(ValidationError, "^invalid sibling metadata$"):
                    ProjectMetadata.from_json(
                        fixture_text("project-managed.json"), project, {HOST: {"example-app"}}
                    )

    def test_rejects_sibling_inserted_during_final_primary_revalidation(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = write_project(root)
            original_revalidate = schema._ProjectInventory.revalidate
            inserted = False

            def insert_duplicate_before_primary_revalidation(inventory, budget):
                nonlocal inserted
                if inventory.root == project and not inserted:
                    write_project(
                        root,
                        metadata_text=fixture_text("project-managed.json"),
                        project_name="late-app",
                    )
                    inserted = True
                return original_revalidate(inventory, budget)

            with patch.object(
                schema._ProjectInventory,
                "revalidate",
                autospec=True,
                side_effect=insert_duplicate_before_primary_revalidation,
            ):
                with self.assertRaisesRegex(ValidationError, "sibling namespace changed"):
                    ProjectMetadata.from_json(
                        fixture_text("project-managed.json"), project, {HOST: {"example-app"}}
                    )
            self.assertTrue(inserted)

    def test_rejects_removed_or_replaced_sibling_directories(self):
        for mutation in ("removed", "replaced"):
            with self.subTest(mutation=mutation), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                project = write_project(root)
                sibling_document = json.loads(fixture_text("project-managed.json"))
                sibling_document["service_id"] = "svc_ffffffffffffffffffffffffffffffff"
                sibling_document["project_name"] = "sibling-app"
                sibling_document["evidence"]["service_id"] = sibling_document["service_id"]
                sibling_document["routes"][0]["hostname"] = "sibling.wildstone.home.arpa"
                sibling = write_project(
                    root,
                    metadata_text=json.dumps(sibling_document),
                    project_name="sibling-app",
                )
                original_revalidate = schema._ProjectInventory.revalidate
                changed = False

                def mutate_before_primary_revalidation(inventory, budget):
                    nonlocal changed
                    if inventory.root == project and not changed:
                        sibling.rename(root / f"{mutation}-sibling")
                        if mutation == "replaced":
                            write_project(
                                root,
                                metadata_text=json.dumps(sibling_document),
                                project_name="sibling-app",
                            )
                        changed = True
                    return original_revalidate(inventory, budget)

                with patch.object(
                    schema._ProjectInventory,
                    "revalidate",
                    autospec=True,
                    side_effect=mutate_before_primary_revalidation,
                ):
                    with self.assertRaisesRegex(ValidationError, "sibling namespace changed"):
                        ProjectMetadata.from_json(
                            fixture_text("project-managed.json"), project, {HOST: {"example-app"}}
                        )
                self.assertTrue(changed)

    def test_rejects_invalid_sibling_namespace_entries_without_fd_leaks(self):
        fd_root = Path("/proc/self/fd")
        baseline = len(tuple(fd_root.iterdir()))
        for kind in ("noncanonical", "symlink", "regular-file"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                project = write_project(root)
                projects = project.parent
                if kind == "noncanonical":
                    (projects / "Bad_Name").mkdir()
                elif kind == "symlink":
                    (projects / "linked-app").symlink_to(project, target_is_directory=True)
                else:
                    (projects / "ordinary-file").write_text("safe\n", encoding="utf-8")
                with self.assertRaisesRegex(ValidationError, "invalid sibling namespace entry"):
                    ProjectMetadata.from_json(
                        fixture_text("project-managed.json"), project, {HOST: {"example-app"}}
                    )
        self.assertEqual(len(tuple(fd_root.iterdir())), baseline)

    def test_rejects_oversized_sibling_namespace_before_semantic_discovery(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = write_project(root)
            for index in range(schema.MAX_SIBLING_PROJECTS + 1):
                (project.parent / f"extra-{index:03d}").mkdir()
            with self.assertRaisesRegex(ValidationError, "sibling namespace limit"):
                ProjectMetadata.from_json(
                    fixture_text("project-managed.json"), project, {HOST: {"example-app"}}
                )

    def test_rejects_mutated_sibling_snapshot_without_fd_leaks(self):
        fd_root = Path("/proc/self/fd")
        baseline = len(tuple(fd_root.iterdir()))
        for _ in range(8):
            with tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                project = write_project(root)
                sibling_document = json.loads(fixture_text("project-managed.json"))
                primary_service_id = sibling_document["service_id"]
                sibling_service_id = "svc_ffffffffffffffffffffffffffffffff"
                sibling_document["service_id"] = sibling_service_id
                sibling_document["project_name"] = "sibling-app"
                sibling_document["evidence"]["service_id"] = sibling_service_id
                sibling_document["routes"][0]["hostname"] = "sibling.wildstone.home.arpa"
                sibling = write_project(
                    root,
                    metadata_text=json.dumps(sibling_document),
                    project_name="sibling-app",
                )
                target = sibling / "project.metadata.json"
                original = target.read_bytes()
                original_load = schema._load
                sibling_loads = 0
                rewritten = False

                def rewrite_after_sibling_semantic_load(raw, deadline=None):
                    nonlocal sibling_loads, rewritten
                    result = original_load(raw, deadline)
                    if raw == original:
                        sibling_loads += 1
                        if sibling_loads == 2:
                            changed = original.replace(
                                sibling_service_id.encode("ascii"), primary_service_id.encode("ascii")
                            )
                            self.assertEqual(len(changed), len(original))
                            target.write_bytes(changed)
                            rewritten = True
                    return result

                with patch("catalog.schema._load", side_effect=rewrite_after_sibling_semantic_load):
                    with self.assertRaisesRegex(ValidationError, "project file changed"):
                        ProjectMetadata.from_json(
                            fixture_text("project-managed.json"), project, {HOST: {"example-app"}}
                        )
                self.assertTrue(rewritten)
        self.assertEqual(len(tuple(fd_root.iterdir())), baseline)

    def test_accepts_cumulative_sibling_inventory_within_operation_budget(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = write_project(root)
            for index, project_name in enumerate(("sibling-one", "sibling-two", "sibling-three"), start=1):
                document = json.loads(fixture_text("project-managed.json"))
                service_id = f"svc_{index:032x}"
                document["service_id"] = service_id
                document["project_name"] = project_name
                document["evidence"]["service_id"] = service_id
                document["routes"][0]["hostname"] = f"{project_name}.wildstone.home.arpa"
                sibling = write_project(
                    root,
                    metadata_text=json.dumps(document),
                    project_name=project_name,
                )
                for name in ("payload-a.bin", "payload-b.bin"):
                    with (sibling / name).open("wb") as handle:
                        handle.truncate(3 * 1024 * 1024)
            parsed = ProjectMetadata.from_json(
                fixture_text("project-managed.json"), project, {HOST: {"example-app"}}
            )
            self.assertEqual(parsed.project_name, "example-app")

    def test_rejects_when_monotonic_validation_budget_is_exhausted(self):
        raw = json.dumps({
            "schema_version": 1,
            "catalog_id": "wildstone-bundled",
            "catalog_version": "1",
            "projects": [],
        })
        with patch(
            "catalog.schema.time.monotonic",
            side_effect=(0.0, schema.VALIDATION_DEADLINE_SECONDS + 1.0),
        ):
            with self.assertRaisesRegex(ValidationError, "work budget"):
                BundledCatalog.from_json(raw, Path.cwd())

    def test_rejects_additional_credential_content_without_leaking(self):
        contents = (
            "DB_PWD=literal-value\n",
            "DB_PASS=literal-value\n",
            "ACCESS_KEY=literal-value\n",
            "CACHE_URL=redis://:literal-value@cache.invalid/0\n",
            "DATABASE_DSN=host=db.invalid password=literal-value\n",
        )
        for content in contents:
            with tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                project = write_project(root)
                (project / "settings.conf").write_text(content, encoding="utf-8")
                with self.subTest(kind=content.split("=", 1)[0]):
                    with self.assertRaises(ValidationError) as raised:
                        ProjectMetadata.from_json(
                            fixture_text("project-managed.json"), project, {HOST: {"example-app"}}
                        )
                    self.assertIn("projected plaintext", str(raised.exception))
                    self.assertNotIn("literal-value", str(raised.exception))

    def test_redacts_duplicate_and_unknown_object_keys(self):
        hostile = "password" + "x" * 2048
        duplicate = '{"schema_version":1,"schema_version":1,"catalog_id":"safe","catalog_version":"1","projects":[]}'
        unknown = json.dumps({
            "schema_version": 1,
            "catalog_id": "safe",
            "catalog_version": "1",
            "projects": [],
            hostile: "literal-value",
        })
        cases = (
            ("duplicate", duplicate.replace("schema_version", hostile)),
            ("unknown", unknown),
        )
        for kind, raw in cases:
            with self.subTest(kind=kind):
                with self.assertRaises(ValidationError) as raised:
                    BundledCatalog.from_json(raw, Path.cwd())
                message = str(raised.exception)
                self.assertNotIn(hostile, message)
                self.assertNotIn("literal-value", message)
                self.assertLessEqual(len(message), 160)

    def test_rejects_duplicate_project_names_within_host_assignment_sequence(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = write_project(root)
            for assignments in (["example-app", "example-app"], ("example-app", "example-app")):
                with self.subTest(sequence_type=type(assignments).__name__):
                    with self.assertRaises(ValidationError) as caught:
                        ProjectMetadata.from_json(
                            fixture_text("project-managed.json"), project, {HOST: assignments}
                        )
                    message = str(caught.exception)
                    self.assertEqual(message, "duplicate host project assignment")
                    self.assertNotIn("example-app", message)

    def test_rejects_non_string_compose_environment_values(self):
        for value in (True, 1, 1.0, [], {}):
            with tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                project = write_project(root)
                model_path = project / "compose.rendered.json"
                model = json.loads(model_path.read_text(encoding="utf-8"))
                model["services"]["app"]["environment"] = {"FEATURE_VALUE": value}
                model_path.write_text(json.dumps(model), encoding="utf-8")
                with self.subTest(value_type=type(value).__name__), self.assertRaisesRegex(
                    ValidationError, "invalid rendered environment"
                ):
                    ProjectMetadata.from_json(
                        fixture_text("project-managed.json"), project, {HOST: {"example-app"}}
                    )

    def test_accepts_canonical_compose_port_host_ip_literals(self):
        for host_ip in ("192.0.2.10", "2001:db8::10"):
            with tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                project = write_project(root)
                model_path = project / "compose.rendered.json"
                model = json.loads(model_path.read_text(encoding="utf-8"))
                service = model["services"]["app"]
                service["expose"] = []
                service["ports"] = [{"target": 8080, "published": "8080", "protocol": "tcp", "host_ip": host_ip}]
                model_path.write_text(json.dumps(model), encoding="utf-8")
                parsed = ProjectMetadata.from_json(
                    fixture_text("project-managed.json"), project, {HOST: {"example-app"}}
                )
                self.assertEqual(parsed.routes[0].target_port, 8080)

    def test_rejects_noncanonical_compose_port_host_ip_literals(self):
        for host_ip in ("localhost", "127.0.0.1\n", "2001:0db8::1", "fe80::1%eth0", True, 1, [], {}):
            with tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                project = write_project(root)
                model_path = project / "compose.rendered.json"
                model = json.loads(model_path.read_text(encoding="utf-8"))
                service = model["services"]["app"]
                service["expose"] = []
                service["ports"] = [{"target": 8080, "host_ip": host_ip}]
                model_path.write_text(json.dumps(model), encoding="utf-8")
                with self.subTest(host_ip=host_ip), self.assertRaisesRegex(
                    ValidationError, "invalid Compose published port"
                ):
                    ProjectMetadata.from_json(
                        fixture_text("project-managed.json"), project, {HOST: {"example-app"}}
                    )

    def test_accepts_normalized_expose_protocol_suffixes(self):
        for protocol in ("tcp", "udp", "sctp"):
            with tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                project = write_project(root)
                model_path = project / "compose.rendered.json"
                model = json.loads(model_path.read_text(encoding="utf-8"))
                model["services"]["app"]["expose"] = [f"8080/{protocol}"]
                model_path.write_text(json.dumps(model), encoding="utf-8")
                parsed = ProjectMetadata.from_json(
                    fixture_text("project-managed.json"), project, {HOST: {"example-app"}}
                )
                self.assertEqual(parsed.routes[0].target_port, 8080)

    def test_rejects_noncanonical_expose_protocol_suffixes(self):
        values = (
            "+8080/tcp",
            "٨٠٨٠/tcp",
            "08080/tcp",
            "8080/TCP",
            "8080/http",
            "8080/",
            "8080/tcp/udp",
            "0/tcp",
            "65536/tcp",
        )
        for value in values:
            with tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                project = write_project(root)
                model_path = project / "compose.rendered.json"
                model = json.loads(model_path.read_text(encoding="utf-8"))
                model["services"]["app"]["expose"] = [value]
                model_path.write_text(json.dumps(model), encoding="utf-8")
                with self.subTest(value=value), self.assertRaisesRegex(
                    ValidationError, "invalid Compose exposed port"
                ):
                    ProjectMetadata.from_json(
                        fixture_text("project-managed.json"), project, {HOST: {"example-app"}}
                    )

    def test_rejects_boolean_compose_port_target(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = write_project(root)
            model_path = project / "compose.rendered.json"
            model = json.loads(model_path.read_text(encoding="utf-8"))
            service = model["services"]["app"]
            service["expose"] = []
            service["ports"] = [{"target": True}]
            model_path.write_text(json.dumps(model), encoding="utf-8")
            document = json.loads(fixture_text("project-managed.json"))
            document["routes"][0]["target_port"] = 1
            with self.assertRaisesRegex(ValidationError, "invalid Compose published port"):
                ProjectMetadata.from_json(json.dumps(document), project, {HOST: {"example-app"}})

    def test_rejects_noncanonical_compose_port_shapes(self):
        mutations = (
            ({"ports": [{"target": 8080.0}], "expose": []}, 8080),
            ({"ports": [{"target": "+8080"}], "expose": []}, 8080),
            ({"ports": [{"target": "٨٠٨٠"}], "expose": []}, 8080),
            ({"ports": [{"target": "08080"}], "expose": []}, 8080),
            ({"ports": [{"target": 8080, "protocol": "TCP"}], "expose": []}, 8080),
            ({"ports": [{"target": 8080, "unexpected": "value"}], "expose": []}, 8080),
            ({"ports": [{"target": 8080, "published": True}], "expose": []}, 8080),
            ({"ports": "8080", "expose": []}, 8080),
            ({"ports": [], "expose": {"8080": {}}}, 8080),
        )
        for service_update, route_port in mutations:
            with tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                project = write_project(root)
                model_path = project / "compose.rendered.json"
                model = json.loads(model_path.read_text(encoding="utf-8"))
                model["services"]["app"].update(service_update)
                model_path.write_text(json.dumps(model), encoding="utf-8")
                document = json.loads(fixture_text("project-managed.json"))
                document["routes"][0]["target_port"] = route_port
                with self.subTest(service_update=service_update), self.assertRaises(ValidationError):
                    ProjectMetadata.from_json(json.dumps(document), project, {HOST: {"example-app"}})

    def test_rejects_normalized_volume_type_confusion(self):
        mutations = (
            {"read_only": 1},
            {"type": "volume"},
            {"type": 1},
            {"unexpected": "value"},
        )
        for mutation in mutations:
            with tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                project = write_project(root)
                model_path = project / "compose.rendered.json"
                model = json.loads(model_path.read_text(encoding="utf-8"))
                model["services"]["app"]["volumes"][1].update(mutation)
                model_path.write_text(json.dumps(model), encoding="utf-8")
                with self.subTest(mutation=tuple(mutation)), self.assertRaisesRegex(
                    ValidationError, "catalog bind must use exact source and target"
                ):
                    ProjectMetadata.from_json(
                        fixture_text("project-managed.json"), project, {HOST: {"example-app"}}
                    )

    def test_rejects_case_colliding_or_noncanonical_compose_services(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = write_project(root)
            model_path = project / "compose.rendered.json"
            model = json.loads(model_path.read_text(encoding="utf-8"))
            model["services"]["APP"] = {
                "image": PINNED_IMAGE,
                "expose": [],
                "volumes": [],
            }
            model_path.write_text(json.dumps(model), encoding="utf-8")
            with self.assertRaisesRegex(ValidationError, "invalid or case-colliding Compose service name"):
                ProjectMetadata.from_json(
                    fixture_text("project-managed.json"), project, {HOST: {"example-app"}}
                )


if __name__ == "__main__":
    unittest.main()
