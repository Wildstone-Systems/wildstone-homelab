import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from catalog import schema
from catalog.schema import BundledCatalog, ProjectMetadata, ValidationError
from catalog.tests.test_schema import HOST, PINNED_IMAGE, fixture_text, write_project


class HostileValidationTests(unittest.TestCase):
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
            BundledCatalog.from_json(production + " " * (schema.MAX_RAW_JSON_BYTES + 1), Path("."))

        over_collection = json.dumps({
            "schema_version": 1,
            "catalog_id": "wildstone-bundled",
            "catalog_version": "1",
            "projects": [None] * (schema.MAX_COLLECTION_ITEMS + 1),
        })
        with self.assertRaisesRegex(ValidationError, "JSON document exceeds v1 bounds"):
            BundledCatalog.from_json(over_collection, Path("."))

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
            with self.assertRaisesRegex(ValidationError, "project inventory exceeds v1 bounds"):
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
            BundledCatalog.from_json(deeply_nested, Path("."))

    def test_accepts_declared_maximum_catalog_projects_and_files(self):
        self.assertEqual(
            schema.MAX_PROJECT_OBJECT_WORK,
            schema.MAX_COLLECTION_ITEMS * (4 * schema.MAX_PROJECT_FILES + 4),
        )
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

    def test_rejects_cumulative_catalog_inventory_over_operation_budget(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            projects = []
            for project_id in ("one", "two", "three"):
                project = root / "projects" / project_id
                project.mkdir(parents=True)
                for name in ("payload-a.bin", "payload-b.bin"):
                    with (project / name).open("wb") as handle:
                        handle.truncate(3 * 1024 * 1024)
                projects.append({
                    "catalog_project_id": project_id,
                    "catalog_project_version": "1",
                    "catalog_project_digest": "a" * 64,
                    "template_root": f"projects/{project_id}",
                    "metadata_template": "project.metadata.json",
                })
            raw = json.dumps({
                "schema_version": 1,
                "catalog_id": "wildstone-bundled",
                "catalog_version": "1",
                "projects": projects,
            })
            with self.assertRaisesRegex(ValidationError, "project inventory exceeds v1 bounds"):
                BundledCatalog.from_json(raw, root)

    def test_rejects_cumulative_sibling_inventory_over_operation_budget(self):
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
            with self.assertRaises(ValidationError):
                ProjectMetadata.from_json(
                    fixture_text("project-managed.json"), project, {HOST: {"example-app"}}
                )

    def test_rejects_when_monotonic_validation_budget_is_exhausted(self):
        raw = json.dumps({
            "schema_version": 1,
            "catalog_id": "wildstone-bundled",
            "catalog_version": "1",
            "projects": [],
        })
        with patch("catalog.schema.time.monotonic", side_effect=(0.0, 10.0)):
            with self.assertRaisesRegex(ValidationError, "work budget"):
                BundledCatalog.from_json(raw, Path("."))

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
                    BundledCatalog.from_json(raw, Path("."))
                message = str(raised.exception)
                self.assertNotIn(hostile, message)
                self.assertNotIn("literal-value", message)
                self.assertLessEqual(len(message), 160)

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
                    ValidationError, "invalid normalized Compose volume"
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
