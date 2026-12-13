import json
import os
import socket
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path

from catalog.schema import (
    BundledCatalog,
    ProjectMetadata,
    ValidationError,
    validate_canonical_project_path,
    validate_host_id,
    validate_project_name,
    validate_service_id,
)


ROOT = Path(__file__).resolve().parents[2]
VALID = ROOT / "catalog/fixtures/valid"
INVALID = ROOT / "catalog/fixtures/invalid"
HOST = "host_0123456789abcdef0123456789abcdef"
PINNED_IMAGE = "docker.io/library/busybox@sha256:" + "d" * 64


def fixture_text(name):
    return (VALID / name).read_text(encoding="utf-8")


def v2_document():
    document = json.loads(fixture_text("project-managed.json"))
    document["schema_version"] = 2
    document["persistent_storage"] = [
        {
            "id": "config", "kind": "bind", "role": "application-state",
            "source": "/srv/wildstone/apps/example-app/config", "target": "/config",
            "create_host_path": False, "continuity": "backup-restore",
        }
    ]
    document["backup"].pop("artifacts")
    return document


def write_project(root, metadata_text=None, model=None, project_name="example-app", port=8080):
    project = root / f"projects/{project_name}"
    project.mkdir(parents=True)
    (project / "compose.yaml").write_text("services:\n  app:\n    image: pinned\n", encoding="utf-8")
    if metadata_text is not None:
        (project / "project.metadata.json").write_text(metadata_text, encoding="utf-8")
    rendered = model or {
        "services": {
            "app": {
                "image": PINNED_IMAGE,
                "expose": [str(port)],
                "volumes": [
                    {"type": "bind", "source": f"/srv/wildstone/apps/{project_name}/config", "target": "/config", "read_only": False, "bind": {"create_host_path": False}},
                    {"type": "bind", "source": "/srv/example-media" if project_name == "example-app" else "/srv/local-media", "target": "/media", "read_only": True, "bind": {"create_host_path": False}},
                ],
            }
        }
    }
    (project / "compose.rendered.json").write_text(json.dumps(rendered), encoding="utf-8")
    return project


class PublicIdentifierValidatorTests(unittest.TestCase):
    def test_accepts_exact_boundary_identifiers_and_canonical_path(self):
        project = "a" + "b" * 62 + "c"
        service = "svc_" + "a" * 32
        host = "host_" + "f" * 32
        self.assertEqual(project, validate_project_name(project))
        self.assertEqual(service, validate_service_id(service))
        self.assertEqual(host, validate_host_id(host))
        self.assertEqual(
            f"projects/{project}",
            validate_canonical_project_path(f"projects/{project}", project),
        )

    def test_rejects_noncanonical_or_malformed_identifiers(self):
        invalid_projects = (
            "../escape", "a/b", ".", "..", "Upper", " white", "white ",
            "two words", "a\u202eb", "a\u200bb", "a" * 65, "-start", "end-",
        )
        invalid_services = (
            "svc_" + "a" * 31, "svc_" + "a" * 33,
            "svc_" + "A" * 32, "svc-" + "a" * 32, " svc_" + "a" * 32,
        )
        invalid_hosts = (
            "host_" + "a" * 31, "host_" + "a" * 33,
            "host_" + "A" * 32, "host-" + "a" * 32, "host_" + "a" * 31 + " ",
        )
        invalid_paths = (
            "../projects/app", "projects/../app", "projects/app/", "projects//app",
            "./projects/app", "projects/App", "projects/app/child", "projects/%61pp",
        )
        for value in invalid_projects:
            with self.subTest(kind="project", value=value), self.assertRaises(ValidationError):
                validate_project_name(value)
        for value in invalid_services:
            with self.subTest(kind="service", value=value), self.assertRaises(ValidationError):
                validate_service_id(value)
        for value in invalid_hosts:
            with self.subTest(kind="host", value=value), self.assertRaises(ValidationError):
                validate_host_id(value)
        for value in invalid_paths:
            with self.subTest(kind="path", value=value), self.assertRaises(ValidationError):
                validate_canonical_project_path(value, "app")

    def test_case_normalization_and_confusable_variants_cannot_form_duplicate_ids(self):
        candidates = (
            "sample-app", "SAMPLE-APP", "sample-App", "sample-app\u200b",
            "sample-a\u0301pp", "sample-\u0430pp",
        )
        accepted = []
        for candidate in candidates:
            try:
                accepted.append(validate_project_name(candidate))
            except ValidationError:
                pass
        self.assertEqual(["sample-app"], accepted)

    def test_rejects_hostile_string_subclasses_without_invocation(self):
        calls = {"equal": 0, "format": 0}

        class HostileString(str):
            def __eq__(self, other):
                calls["equal"] += 1
                raise AssertionError("hostile equality invoked")

            def __str__(self):
                calls["format"] += 1
                raise AssertionError("hostile formatting invoked")

            __hash__ = str.__hash__

        values = (
            (validate_project_name, (HostileString("app"),)),
            (validate_service_id, (HostileString("svc_" + "a" * 32),)),
            (validate_host_id, (HostileString("host_" + "a" * 32),)),
            (validate_canonical_project_path, (HostileString("projects/app"), "app")),
            (validate_canonical_project_path, ("projects/app", HostileString("app"))),
        )
        for validator, arguments in values:
            with self.assertRaises(ValidationError):
                validator(*arguments)
        self.assertEqual({"equal": 0, "format": 0}, calls)


class SchemaPositiveTests(unittest.TestCase):
    def test_accepts_exact_v1_fixtures(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = write_project(root)
            catalog = BundledCatalog.from_json(fixture_text("catalog-minimal.json"), root)
            metadata = ProjectMetadata.from_json(
                fixture_text("project-managed.json"),
                project,
                {HOST: {"example-app"}},
            )

        self.assertEqual(catalog.schema_version, 1)
        self.assertEqual(catalog.projects[0].catalog_project_id, "example-app")
        self.assertEqual(metadata.project_name, "example-app")
        self.assertEqual(metadata.routes[0].target_port, 8080)
        with self.assertRaises((AttributeError, TypeError)):
            metadata.project_name = "changed"

    def test_accepts_v2_storage_and_derives_backup_membership_from_continuity(self):
        document = v2_document()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = write_project(root)
            metadata = ProjectMetadata.from_json(
                json.dumps(document), project, {HOST: {"example-app"}},
            )
        self.assertEqual(metadata.schema_version, 2)
        self.assertEqual(metadata.persistent_storage[0].role, "application-state")
        self.assertEqual(metadata.persistent_storage[0].continuity, "backup-restore")
        self.assertFalse(metadata.persistent_storage[0].create_host_path)
        self.assertEqual(metadata.backup.artifacts, ("config",))

    def test_v1_fixture_bytes_and_behavior_remain_unchanged(self):
        raw = fixture_text("project-managed.json")
        self.assertEqual(json.loads(raw)["schema_version"], 1)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = write_project(root)
            metadata = ProjectMetadata.from_json(raw, project, {HOST: {"example-app"}})
        self.assertEqual(metadata.schema_version, 1)
        self.assertEqual(metadata.backup.artifacts, ("config",))
        self.assertIsNone(metadata.persistent_storage[0].role)

    def test_accepts_custom_fixture_with_null_provenance(self):
        host = "host_fedcba9876543210fedcba9876543210"
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = write_project(root, project_name="local-app", port=8081)
            metadata = ProjectMetadata.from_json(
                fixture_text("project-custom.json"),
                project,
                {host: {"local-app"}},
            )
        self.assertIsNone(metadata.catalog)

    def test_accepts_empty_or_external_environment_references(self):
        environments = (
            {"PASSWORD": ""},
            {"PASSWORD": "${PASSWORD}"},
            ["PASSWORD"],
            ["PASSWORD=$PASSWORD"],
        )
        for environment in environments:
            with tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                project = write_project(root)
                model_path = project / "compose.rendered.json"
                model = json.loads(model_path.read_text(encoding="utf-8"))
                model["services"]["app"]["environment"] = environment
                model_path.write_text(json.dumps(model), encoding="utf-8")
                metadata = ProjectMetadata.from_json(
                    fixture_text("project-managed.json"), project, {HOST: {"example-app"}}
                )
                self.assertEqual(metadata.project_name, "example-app")

    def test_accepts_external_secret_references_with_sibling_environment_entries_in_any_order(self):
        environments = (
            {"FEATURE_FLAG": "enabled", "PASSWORD": "${PASSWORD}", "OPTIONAL": None},
            {"OPTIONAL": None, "PASSWORD": "${PASSWORD}", "FEATURE_FLAG": "enabled"},
            ["FEATURE_FLAG=enabled", "PASSWORD=${PASSWORD}", "OPTIONAL"],
            ["OPTIONAL", "PASSWORD=${PASSWORD}", "FEATURE_FLAG=enabled"],
        )
        for environment in environments:
            with tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                project = write_project(root)
                model_path = project / "compose.rendered.json"
                model = json.loads(model_path.read_text(encoding="utf-8"))
                model["services"]["app"]["environment"] = environment
                model_path.write_text(json.dumps(model), encoding="utf-8")
                metadata = ProjectMetadata.from_json(
                    fixture_text("project-managed.json"), project, {HOST: {"example-app"}}
                )
                self.assertEqual(metadata.project_name, "example-app")

    def test_source_compose_secret_references_are_order_independent(self):
        environments = (
            "      FEATURE_FLAG: enabled\n      PASSWORD: ${PASSWORD}\n      OPTIONAL:\n",
            "      OPTIONAL:\n      PASSWORD: ${PASSWORD}\n      FEATURE_FLAG: enabled\n",
            "      PASSWORD:\n      FEATURE_FLAG: enabled\n      OPTIONAL:\n",
            "      - FEATURE_FLAG=enabled\n      - PASSWORD=${PASSWORD}\n      - OPTIONAL\n",
            "      - OPTIONAL\n      - PASSWORD=$PASSWORD\n      - FEATURE_FLAG=enabled\n",
            "      - OPTIONAL\n      - PASSWORD=\n      - FEATURE_FLAG=enabled\n",
        )
        for environment in environments:
            with tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                project = write_project(root)
                (project / "compose.yaml").write_text(
                    "services:\n  app:\n    image: pinned\n    environment:\n" + environment,
                    encoding="utf-8",
                )
                metadata = ProjectMetadata.from_json(
                    fixture_text("project-managed.json"), project, {HOST: {"example-app"}}
                )
                self.assertEqual(metadata.project_name, "example-app")

    def test_source_compose_quoted_assignments_and_comments_accept_external_references(self):
        environments = (
            "      FEATURE_FLAG: enabled\n      PASSWORD: ${PASSWORD} # inherited\n      OPTIONAL:\n",
            "      OPTIONAL:\n      PASSWORD: \"${PASSWORD}\" # inherited\n      FEATURE_FLAG: enabled\n",
            "      \"PASSWORD\": $PASSWORD # inherited\n      FEATURE_FLAG: enabled\n",
            "      'DB_PASS': '${DB_PASS}' # inherited\n      OPTIONAL:\n",
            "      - \"ACCESS_KEY=${ACCESS_KEY}\" # inherited\n      - FEATURE_FLAG=enabled\n",
            "      - 'PWD=$PWD' # inherited\n      - OPTIONAL\n",
            "      \"PASSWORD\": \"\" # unset\n      FEATURE_FLAG: enabled\n",
        )
        for environment in environments:
            with tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                project = write_project(root)
                (project / "compose.yaml").write_text(
                    "services:\n  app:\n    image: pinned\n    environment:\n" + environment,
                    encoding="utf-8",
                )
                metadata = ProjectMetadata.from_json(
                    fixture_text("project-managed.json"), project, {HOST: {"example-app"}}
                )
                self.assertEqual(metadata.project_name, "example-app")

    def test_source_compose_block_style_allows_quoted_flow_characters_and_comments(self):
        source = """services:
  app:
    image: pinned
    environment:
      PASSWORD: ${PASSWORD}
      FEATURE_FLAG: enabled
      OPTIONAL:
    labels:
      note: "ordinary {braces} [brackets]"
      alternate: 'ordinary [brackets] {braces}'
      # ignored flow examples: {PASSWORD: literal} [PWD=literal]
"""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = write_project(root)
            (project / "compose.yaml").write_text(source, encoding="utf-8")
            metadata = ProjectMetadata.from_json(
                fixture_text("project-managed.json"), project, {HOST: {"example-app"}}
            )
            self.assertEqual(metadata.project_name, "example-app")

    def test_all_inventoried_yaml_definitions_allow_block_style_and_quoted_delimiters(self):
        definitions = {
            "compose.override.yaml": "services:\n  app:\n    environment:\n      PASSWORD: ${PASSWORD}\n",
            "compose.override.yml": "services:\n  app:\n    labels:\n      note: \"ordinary {braces} [brackets] !tag &anchor *alias <<:\"\n",
            "reviewed/config.yaml": "credentials:\n  DB_PASS: ${DB_PASS}\n",
            "reviewed/config.yml": "note: 'ordinary [brackets] {braces} !tag &anchor *alias <<: ? explicit : value'\n# ignored: ? PASSWORD\n# : projected-value\n# ignored: &anchor *alias !tag <<: {PWD: literal}\n",
        }
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = write_project(root)
            for relative, content in definitions.items():
                definition = project / relative
                definition.parent.mkdir(parents=True, exist_ok=True)
                definition.write_text(content, encoding="utf-8")
            metadata = ProjectMetadata.from_json(
                fixture_text("project-managed.json"), project, {HOST: {"example-app"}}
            )
            self.assertEqual(metadata.project_name, "example-app")

    def test_generic_json_secret_scanning_is_structural_and_order_independent(self):
        documents = (
            {"FEATURE_FLAG": "enabled", "PASSWORD": "${PASSWORD}", "OPTIONAL": None},
            {"OPTIONAL": None, "PASSWORD": "${PASSWORD}", "FEATURE_FLAG": "enabled"},
        )
        for document in documents:
            with tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                project = write_project(root)
                (project / "settings.json").write_text(json.dumps(document), encoding="utf-8")
                metadata = ProjectMetadata.from_json(
                    fixture_text("project-managed.json"), project, {HOST: {"example-app"}}
                )
                self.assertEqual(metadata.project_name, "example-app")

    def test_secret_environment_name_classifier_accepts_noncredential_suffixes(self):
        environments = (
            {"TOKEN_EXPIRY": "3600"},
            {"PASSWORD_MIN_LENGTH": "12"},
            {"SECRET_ROTATION_INTERVAL": "86400"},
            {"API_KEY_HEADER": "X-Api-Key"},
            {"DB_PASS_FILE": "/run/secrets/db-pass"},
            ["ACCESS_KEY_FILE=/run/secrets/access-key"],
            {"PASSWORD_FILE": "/dev/null"},
            {"PASSWORD_FILE": None},
            ["PASSWORD_FILE="],
            {"ACCESS_KEY_FILE": "${ACCESS_KEY_FILE}"},
            ["DB_PASS_FILE=$DB_PASS_FILE"],
            ["AWS_SECRET_ACCESS_KEY_FILE"],
        )
        for environment in environments:
            with tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                project = write_project(root)
                model_path = project / "compose.rendered.json"
                model = json.loads(model_path.read_text(encoding="utf-8"))
                model["services"]["app"]["environment"] = environment
                model_path.write_text(json.dumps(model), encoding="utf-8")
                metadata = ProjectMetadata.from_json(
                    fixture_text("project-managed.json"), project, {HOST: {"example-app"}}
                )
                self.assertEqual(metadata.project_name, "example-app")


class SchemaNegativeTests(unittest.TestCase):
    def test_unknown_metadata_version_fails_before_interpretation(self):
        with tempfile.TemporaryDirectory() as temporary:
            project = write_project(Path(temporary))
            for version in (0, 3, True, "2"):
                with self.subTest(version=version), self.assertRaisesRegex(
                    ValidationError, "^unsupported schema_version$",
                ):
                    ProjectMetadata.from_json(
                        json.dumps({"schema_version": version, "hostile": "uninterpreted"}),
                        project,
                        {HOST: {"example-app"}},
                    )

    def test_v2_storage_roles_continuity_and_restore_permutation_are_closed(self):
        base = v2_document()
        mutations = []
        for field, value in (
            ("role", "external-media"),
            ("continuity", "ignore"),
            ("create_host_path", True),
        ):
            changed = deepcopy(base)
            changed["persistent_storage"][0][field] = value
            mutations.append(changed)
        changed = deepcopy(base)
        changed["persistent_storage"][0]["continuity"] = "require-existing"
        mutations.append(changed)
        for restore in ([], ["config", "config"], ["unknown"]):
            changed = deepcopy(base)
            changed["recovery"]["restore_order"] = restore
            mutations.append(changed)
        changed = deepcopy(base)
        changed["backup"]["artifacts"] = ["config"]
        mutations.append(changed)

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = write_project(root)
            for document in mutations:
                with self.subTest(document=document), self.assertRaises(ValidationError):
                    ProjectMetadata.from_json(
                        json.dumps(document), project, {HOST: {"example-app"}},
                    )

    def test_v2_rejects_unclassified_extra_read_write_or_read_only_bind(self):
        base = v2_document()
        extras = (
            {"type": "bind", "source": "/srv/extra", "target": "/extra", "read_only": False, "bind": {"create_host_path": False}},
            {"type": "bind", "source": "/srv/archive", "target": "/archive", "read_only": True, "bind": {"create_host_path": False}},
        )
        for extra in extras:
            with self.subTest(extra=extra), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                project = write_project(root)
                model_path = project / "compose.rendered.json"
                model = json.loads(model_path.read_text(encoding="utf-8"))
                model["services"]["app"]["volumes"].append(extra)
                model_path.write_text(json.dumps(model), encoding="utf-8")
                with self.assertRaisesRegex(ValidationError, "catalog bind must use exact"):
                    ProjectMetadata.from_json(
                        json.dumps(base), project, {HOST: {"example-app"}},
                    )
    def test_catalog_source_root_requires_exact_canonical_absolute_spelling(self):
        raw = json.dumps(
            {"schema_version": 1, "catalog_id": "wildstone-bundled", "catalog_version": "1", "projects": []}
        )
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            traversal = root.parent / root.name / ".." / root.name
            for source_root in (Path("."), traversal):
                with self.subTest(source_root=source_root), self.assertRaisesRegex(
                    ValidationError, "catalog source_root must use canonical absolute"
                ):
                    BundledCatalog.from_json(raw, source_root)

    def test_rejects_unknown_duplicate_or_unsupported_fields_and_versions(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for name in ("unknown-project-field.json", "duplicate-catalog-field.json"):
                with self.subTest(name=name), self.assertRaises(ValidationError):
                    BundledCatalog.from_json((INVALID / name).read_text(encoding="utf-8"), root)
            for version in (True, 2, "1"):
                document = json.loads(fixture_text("catalog-minimal.json"))
                document["schema_version"] = version
                with self.subTest(version=version), self.assertRaises(ValidationError):
                    BundledCatalog.from_json(json.dumps(document), root)

    def test_rejects_malformed_duplicate_case_colliding_nested_or_overlapping_ids_and_paths(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            write_project(root)
            raw = (INVALID / "overlapping-template-paths.json").read_text(encoding="utf-8")
            with self.assertRaises(ValidationError):
                BundledCatalog.from_json(raw, root)

            base = json.loads(fixture_text("catalog-minimal.json"))
            mutations = []
            for project_id in ("Example", "a/b", "-bad"):
                value = deepcopy(base)
                value["projects"][0]["catalog_project_id"] = project_id
                mutations.append(value)
            for path in ("/projects/example-app", "projects//example-app", "projects/../example-app", "projects/example-app"):
                value = deepcopy(base)
                value["projects"][0]["template_root"] = path
                mutations.append(value)
            duplicate = deepcopy(base)
            duplicate["projects"].append(deepcopy(duplicate["projects"][0]))
            mutations.append(duplicate)
            collision = deepcopy(base)
            collision["projects"].append(dict(collision["projects"][0], catalog_project_id="other-app", template_root="projects/EXAMPLE-app"))
            mutations.append(collision)
            for value in mutations:
                with self.subTest(value=value), self.assertRaises(ValidationError):
                    BundledCatalog.from_json(json.dumps(value), root)
    def test_rejects_duplicate_identities_routes_storage_secrets_or_compose_targets(self):
        base = json.loads(fixture_text("project-managed.json"))
        mutations = []
        for field, entry in (
            ("routes", deepcopy(base["routes"][0])),
            ("persistent_storage", deepcopy(base["persistent_storage"][0])),
            ("secret_references", deepcopy(base["secret_references"][0])),
            ("health_checks", deepcopy(base["health_checks"][0])),
        ):
            value = deepcopy(base)
            value[field].append(entry)
            mutations.append(value)
        value = deepcopy(base)
        value["persistent_storage"].append(dict(value["persistent_storage"][0], id="other", source="/srv/other"))
        mutations.append(value)
        value = deepcopy(base)
        value["secret_references"].append(dict(value["secret_references"][0], name="other"))
        mutations.append(value)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = write_project(root)
            for document in mutations:
                with self.subTest(document=document), self.assertRaises(ValidationError):
                    ProjectMetadata.from_json(json.dumps(document), project, {HOST: {"example-app"}})
            sibling = root / "projects/other-app"
            sibling.mkdir()
            sibling_metadata = deepcopy(base)
            sibling_metadata["project_name"] = "other-app"
            (sibling / "project.metadata.json").write_text(json.dumps(sibling_metadata), encoding="utf-8")
            with self.assertRaises(ValidationError):
                ProjectMetadata.from_json(fixture_text("project-managed.json"), project, {HOST: {"example-app"}})
    def test_rejects_unassigned_or_unknown_host(self):
        raw = (INVALID / "unassigned-host.json").read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = write_project(root)
            for registry in ({HOST: {"example-app"}}, {}, {"host_" + "b" * 32: {"other-app"}}, None):
                with self.subTest(registry=registry), self.assertRaises(ValidationError):
                    ProjectMetadata.from_json(raw, project, registry)
            document = json.loads(fixture_text("project-managed.json"))
            document["designated_host"] = "example-host"
            with self.assertRaises(ValidationError):
                ProjectMetadata.from_json(json.dumps(document), project, {HOST: {"example-app"}})
            del document["designated_host"]
            with self.assertRaises(ValidationError):
                ProjectMetadata.from_json(json.dumps(document), project, {HOST: {"example-app"}})
    def test_rejects_mutable_or_non_digest_images_in_rendered_compose_model(self):
        raw = (INVALID / "mutable-image.json").read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for image in ("busybox:latest", "busybox@sha256:" + "D" * 64, "busybox@sha256:short"):
                model = {"services": {"app": {"image": image, "expose": ["8080"], "volumes": [
                    {"type": "bind", "source": "/srv/wildstone/apps/example-app/config", "target": "/config", "read_only": False},
                    {"type": "bind", "source": "/srv/example-media", "target": "/media", "read_only": True},
                ]}}}
                project = write_project(root, model=model)
                with self.subTest(image=image), self.assertRaises(ValidationError):
                    ProjectMetadata.from_json(raw, project, {HOST: {"example-app"}})
                for child in project.iterdir():
                    child.unlink()
                project.rmdir()
    def test_rejects_incomplete_or_extra_storage_backup_and_recovery_references(self):
        base = json.loads(fixture_text("project-managed.json"))
        documents = [json.loads((INVALID / "incomplete-backup.json").read_text(encoding="utf-8"))]
        for field in ("artifacts",):
            value = deepcopy(base)
            value["backup"][field] = ["config", "extra"]
            documents.append(value)
        value = deepcopy(base)
        value["recovery"]["restore_order"] = []
        documents.append(value)
        value = deepcopy(base)
        value["recovery"]["restore_order"] = ["config", "extra"]
        documents.append(value)
        for prerequisites in ([], ["configuration", "configuration", "application-data"]):
            value = deepcopy(base)
            value["recovery"]["prerequisites"] = prerequisites
            documents.append(value)
        value = deepcopy(base)
        value["persistent_storage"] = []
        documents.append(value)
        value = deepcopy(base)
        value["persistent_storage"][0]["source"] = "/srv/wildstone/apps/example-app/other"
        documents.append(value)
        value = deepcopy(base)
        value["required_mounts"][0]["source"] = "/srv/other-media"
        documents.append(value)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = write_project(root)
            for document in documents:
                with self.subTest(document=document), self.assertRaises(ValidationError):
                    ProjectMetadata.from_json(json.dumps(document), project, {HOST: {"example-app"}})
    def test_backup_contract_is_complete_and_closed(self):
        base = json.loads(fixture_text("project-managed.json"))
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = write_project(root)
            metadata = ProjectMetadata.from_json(json.dumps(base), project, {HOST: {"example-app"}})
            self.assertEqual(metadata.backup.consistency, "stop")
            self.assertEqual(metadata.backup.encryption, "required")
            self.assertEqual(metadata.backup.retention, "operator-policy")
            self.assertEqual(metadata.backup.artifacts, ("config",))
            self.assertEqual(metadata.recovery.restore_order, ("config",))
            self.assertEqual(
                metadata.recovery.prerequisites,
                ("configuration", "secret-custody", "application-data"),
            )

        documents = []
        for section, fields in (
            ("backup", ("consistency", "encryption", "retention", "artifacts")),
            ("recovery", ("prerequisites", "restore_order", "single_writer")),
        ):
            for field in fields:
                value = deepcopy(base)
                del value[section][field]
                documents.append(value)
            value = deepcopy(base)
            value[section]["payload_path"] = "/private/backup"
            documents.append(value)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = write_project(root)
            for document in documents:
                with self.subTest(document=document), self.assertRaises(ValidationError):
                    ProjectMetadata.from_json(json.dumps(document), project, {HOST: {"example-app"}})

    def test_rejects_unsafe_secret_paths_and_projected_or_runtime_content(self):
        base = json.loads(fixture_text("project-managed.json"))
        documents = [json.loads((INVALID / "unsafe-secret-path.json").read_text(encoding="utf-8"))]
        for path in (
            "/run/wildstone/secrets/current",
            "/run/wildstone/secrets/current/example-app",
            "/run/wildstone/secrets/current/example-app-sibling/example-token",
            "/run/wildstone/secrets/current/example-app/../other/example-token",
        ):
            value = deepcopy(base)
            value["secret_references"][0]["runtime_path"] = path
            documents.append(value)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = write_project(root)
            for document in documents:
                with self.subTest(document=document), self.assertRaises(ValidationError):
                    ProjectMetadata.from_json(json.dumps(document), project, {HOST: {"example-app"}})

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = write_project(root)
            (project / "private-key.pem").write_text("placeholder\n", encoding="utf-8")
            with self.assertRaises(ValidationError):
                BundledCatalog.from_json(fixture_text("catalog-minimal.json"), root)

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            model = {"services": {"app": {
                "image": PINNED_IMAGE,
                "expose": ["8080"],
                "environment": {"SECRET_PATH": "/run/wildstone/secrets/current/example-app/example-token"},
                "volumes": [
                    {"type": "bind", "source": "/srv/wildstone/apps/example-app/config", "target": "/config", "read_only": False},
                    {"type": "bind", "source": "/srv/example-media", "target": "/media", "read_only": True},
                ],
            }}}
            project = write_project(root, model=model)
            with self.assertRaises(ValidationError):
                ProjectMetadata.from_json(fixture_text("project-managed.json"), project, {HOST: {"example-app"}})

        bad_files = (
            (".env", "SAFE=value\n"),
            (".env.example", "SAFE=value\n"),
            ("api-token.txt", "placeholder\n"),
            ("notes.txt", "password = projected-value\n"),
            (".git/config", "safe\n"),
            ("data/state.txt", "safe\n"),
            ("logs/app.log", "safe\n"),
            ("database/app.db", "safe\n"),
        )
        for relative, content in bad_files:
            with tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                project = write_project(root)
                path = project / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content, encoding="utf-8")
                with self.subTest(relative=relative), self.assertRaises(ValidationError):
                    ProjectMetadata.from_json(fixture_text("project-managed.json"), project, {HOST: {"example-app"}})
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = write_project(root)
            socket_path = project / "runtime.sock"
            listener = socket.socket(socket.AF_UNIX)
            try:
                listener.bind(os.fspath(socket_path))
                with self.assertRaises(ValidationError):
                    ProjectMetadata.from_json(fixture_text("project-managed.json"), project, {HOST: {"example-app"}})
            finally:
                listener.close()
    def test_rejects_embedded_secret_runtime_paths_in_rendered_scalars(self):
        runtime_path = "/run/wildstone/secrets/current/example-app/example-token"
        cases = (
            {"command": f"start --secret-file={runtime_path}"},
            {"command": ["start", f"--secret-file={runtime_path}"]},
            {"environment": [f"TOKEN_FILE={runtime_path}"]},
            {"labels": {f"runtime-path={runtime_path}": "present"}},
        )
        for changes in cases:
            with tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                project = write_project(root)
                model_path = project / "compose.rendered.json"
                model = json.loads(model_path.read_text(encoding="utf-8"))
                model["services"]["app"].update(changes)
                model_path.write_text(json.dumps(model), encoding="utf-8")
                with self.subTest(shape=tuple(changes)), self.assertRaises(ValidationError) as raised:
                    ProjectMetadata.from_json(fixture_text("project-managed.json"), project, {HOST: {"example-app"}})
                self.assertEqual(str(raised.exception), "secret runtime paths must not enter rendered files")
                self.assertNotIn(runtime_path, str(raised.exception))

    def test_rejects_plaintext_or_unsafe_secret_file_environment_values(self):
        credential_file_names = (
            "PASSWORD_FILE",
            "ACCESS_KEY_FILE",
            "DB_PASS_FILE",
            "AWS_SECRET_ACCESS_KEY_FILE",
        )
        cases = []
        for name in credential_file_names:
            cases.extend(({name: "literal"}, [f"{name}=literal"]))
        cases.extend((
            {"PASSWORD_FILE": "relative/password"},
            ["PASSWORD_FILE=/tmp/password"],
            {"PASSWORD_FILE": "/run/secrets/../password"},
            ["PASSWORD_FILE=/run/secrets//password"],
            {"PASSWORD_FILE": "/run/secrets/password\u0001"},
            ["PASSWORD_FILE=postgresql://fixture-user:literal@database.invalid/app"],
            {"PASSWORD_FILE": "host=database.invalid password=literal"},
        ))
        for environment in cases:
            value = next(iter(environment.values())) if isinstance(environment, dict) else environment[0].partition("=")[2]
            with tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                project = write_project(root)
                model_path = project / "compose.rendered.json"
                model = json.loads(model_path.read_text(encoding="utf-8"))
                model["services"]["app"]["environment"] = environment
                model_path.write_text(json.dumps(model), encoding="utf-8")
                with self.subTest(environment=environment):
                    with self.assertRaises(ValidationError) as raised:
                        ProjectMetadata.from_json(
                            fixture_text("project-managed.json"), project, {HOST: {"example-app"}}
                        )
                    self.assertIn(
                        str(raised.exception),
                        {"invalid rendered secret file reference", "projected plaintext is forbidden"},
                    )
                    self.assertNotIn(value, str(raised.exception))

    def test_rejects_secret_environment_name_boundaries_and_suffixes(self):
        names = (
            "ACCESS_KEY",
            "DB_PASS",
            "APP_PASSWORD",
            "SERVICE_PASSWD",
            "SESSION_TOKEN",
            "APP_SECRET",
            "CLIENT_API_KEY",
            "SIGNING_PRIVATE_KEY",
            "SERVICE_CREDENTIAL",
            "SERVICE_CREDENTIALS",
            "SECRET_KEY_BASE",
            "AWS_SECRET_ACCESS_KEY",
        )
        for name in names:
            for environment in ({name: "literal-value"}, [f"{name}=literal-value"]):
                with tempfile.TemporaryDirectory() as temporary:
                    root = Path(temporary)
                    project = write_project(root)
                    model_path = project / "compose.rendered.json"
                    model = json.loads(model_path.read_text(encoding="utf-8"))
                    model["services"]["app"]["environment"] = environment
                    model_path.write_text(json.dumps(model), encoding="utf-8")
                    with self.subTest(name=name, kind=type(environment).__name__), self.assertRaises(ValidationError) as raised:
                        ProjectMetadata.from_json(
                            fixture_text("project-managed.json"), project, {HOST: {"example-app"}}
                        )
                    self.assertIn("projected plaintext", str(raised.exception))
                    self.assertNotIn("literal-value", str(raised.exception))

    def test_rejects_source_compose_credentials_in_any_order(self):
        environments = []
        for name in ("PASSWORD", "DB_PASS", "ACCESS_KEY", "PWD"):
            environments.extend((
                f"      FEATURE_FLAG: enabled\n      {name}: projected-value\n      OPTIONAL:\n",
                f"      OPTIONAL:\n      {name}: projected-value\n      FEATURE_FLAG: enabled\n",
                f"      - FEATURE_FLAG=enabled\n      - {name}=projected-value\n      - OPTIONAL\n",
                f"      - OPTIONAL\n      - {name}=projected-value\n      - FEATURE_FLAG=enabled\n",
            ))
        environments.extend((
            "      FEATURE_FLAG: enabled\n      DATABASE_URL: redis://fixture-user:***@cache.invalid/0\n",
            "      OPTIONAL:\n      DATABASE_DSN: host=db.invalid password=projected-value\n",
            "      PROJECTION: /run/wildstone/secrets/current/example-app/password\n",
        ))
        for environment in environments:
            with tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                project = write_project(root)
                (project / "compose.yaml").write_text(
                    "services:\n  app:\n    image: pinned\n    environment:\n" + environment,
                    encoding="utf-8",
                )
                with self.assertRaises(ValidationError) as raised:
                    ProjectMetadata.from_json(
                        fixture_text("project-managed.json"), project, {HOST: {"example-app"}}
                    )
                message = str(raised.exception)
                self.assertEqual(message, "projected plaintext is forbidden")
                self.assertNotIn("projected-value", message)
                self.assertNotIn("fixture-user", message)

    def test_rejects_source_compose_flow_style_collections(self):
        sources = (
            "services:\n  app:\n    image: pinned\n    environment: {PASSWORD: projected-value, FEATURE_FLAG: enabled}\n",
            'services:\n  app:\n    image: pinned\n    environment: ["ACCESS_KEY=projected-value", "FEATURE_FLAG=enabled"]\n',
            "services:\n  app:\n    image: pinned\n    labels: {connection: redis://fixture-user:***@cache.invalid/0}\n",
        )
        for source in sources:
            with tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                project = write_project(root)
                (project / "compose.yaml").write_text(source, encoding="utf-8")
                with self.assertRaises(ValidationError) as raised:
                    ProjectMetadata.from_json(
                        fixture_text("project-managed.json"), project, {HOST: {"example-app"}}
                    )
                message = str(raised.exception)
                self.assertEqual(message, "flow-style YAML collections are forbidden")
                self.assertNotIn("projected-value", message)
                self.assertNotIn("fixture-user", message)

    def test_rejects_yaml_explicit_key_and_value_constructs(self):
        sources = (
            "services:\n  app:\n    environment:\n      ? PASSWORD\n      : projected-value\n",
            "services:\n  app:\n    environment:\n      : projected-value\n",
        )
        for source in sources:
            with self.subTest(source=source), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                project = write_project(root)
                (project / "compose.override.yaml").write_text(source, encoding="utf-8")
                with self.assertRaisesRegex(ValidationError, "explicit-key YAML syntax") as raised:
                    ProjectMetadata.from_json(
                        fixture_text("project-managed.json"), project, {HOST: {"example-app"}}
                    )
                self.assertNotIn("projected-value", str(raised.exception))

    def test_rejects_unsupported_yaml_escape_alias_anchor_tag_and_merge_syntax(self):
        definitions = {
            "escaped-name.yaml": 'environment:\n  "PASS\\u0057ORD": literal\n',
            "escaped-runtime.yml": 'runtime_path: "cu\\x72rent"\n',
            "anchor.yaml": "defaults: &defaults value\n",
            "alias.yml": "value: *defaults\n",
            "tag.yaml": "value: !secret literal\n",
            "merge.yml": "value:\n  <<: defaults\n",
        }
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for relative, content in definitions.items():
                with self.subTest(relative=relative):
                    project = write_project(root / relative.replace("/", "-"))
                    definition = project / relative
                    definition.write_text(content, encoding="utf-8")
                    with self.assertRaisesRegex(ValidationError, "unsupported YAML syntax"):
                        ProjectMetadata.from_json(
                            fixture_text("project-managed.json"), project, {HOST: {"example-app"}}
                        )

    def test_rejects_flow_collections_in_all_inventoried_yaml_definitions(self):
        definitions = (
            ("compose.override.yaml", "services:\n  app:\n    environment: {PASSWORD: projected-value}\n"),
            ("compose.override.yml", 'services:\n  app:\n    environment: ["ACCESS_KEY=projected-value"]\n'),
            ("reviewed/config.yaml", "credentials: {PWD: projected-value}\n"),
            ("reviewed/config.yml", 'credentials: ["DB_PASS=projected-value"]\n'),
        )
        for relative, content in definitions:
            with tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                project = write_project(root)
                definition = project / relative
                definition.parent.mkdir(parents=True, exist_ok=True)
                definition.write_text(content, encoding="utf-8")
                with self.assertRaises(ValidationError) as raised:
                    ProjectMetadata.from_json(
                        fixture_text("project-managed.json"), project, {HOST: {"example-app"}}
                    )
                message = str(raised.exception)
                self.assertEqual(message, "flow-style YAML collections are forbidden")
                self.assertNotIn("projected-value", message)

    def test_rejects_source_compose_quoted_literals_and_malformed_credentials(self):
        environments = (
            '      "PASSWORD": projected-value\n',
            "      'DB_PASS': 'projected#fragment'\n",
            '      - "ACCESS_KEY=projected-value"\n',
            "      - 'PWD=projected#fragment'\n",
            '      "PASSWORD": "projected-value" # local literal\n',
            '      "PASSWORD: projected-value\n',
            "      'DB_PASS: projected-value\n",
            '      - "ACCESS_KEY=projected-value\n',
            "      - 'PWD=projected-value\n",
            '      PASSWORD: "projected-value\n',
            "      DB_PASS: 'projected-value\n",
        )
        for index, environment in enumerate(environments):
            with self.subTest(index=index), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                project = write_project(root)
                (project / "compose.yaml").write_text(
                    "services:\n  app:\n    image: pinned\n    environment:\n" + environment,
                    encoding="utf-8",
                )
                with self.assertRaises(ValidationError) as raised:
                    ProjectMetadata.from_json(
                        fixture_text("project-managed.json"), project, {HOST: {"example-app"}}
                    )
                message = str(raised.exception)
                self.assertEqual(message, "projected plaintext is forbidden")
                self.assertNotIn("projected-value", message)
                self.assertNotIn("projected#fragment", message)

    def test_rejects_structured_rendered_credential_scalars_outside_environment(self):
        values = (
            "redis://fixture-user:***@cache.invalid/0",
            "host=db.invalid password=projected-value",
        )
        for value in values:
            with tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                project = write_project(root)
                model_path = project / "compose.rendered.json"
                model = json.loads(model_path.read_text(encoding="utf-8"))
                model["services"]["app"]["labels"] = {"connection": value}
                model_path.write_text(json.dumps(model), encoding="utf-8")
                with self.assertRaises(ValidationError) as raised:
                    ProjectMetadata.from_json(
                        fixture_text("project-managed.json"), project, {HOST: {"example-app"}}
                    )
                message = str(raised.exception)
                self.assertIn("projected plaintext", message)
                self.assertNotIn("projected-value", message)
                self.assertNotIn("fixture-user", message)

    def test_rejects_structured_generic_json_credentials_in_any_order(self):
        documents = (
            {"FEATURE_FLAG": "enabled", "PASSWORD": "projected-value", "OPTIONAL": None},
            {"OPTIONAL": None, "DB_PASS": "projected-value", "FEATURE_FLAG": "enabled"},
            {"FEATURE_FLAG": "enabled", "ACCESS_KEY": "projected-value", "OPTIONAL": None},
            {"OPTIONAL": None, "PWD": "projected-value", "FEATURE_FLAG": "enabled"},
            {"CONNECTION": "redis://fixture-user:***@cache.invalid/0", "OPTIONAL": None},
            {"OPTIONAL": None, "CONNECTION": "host=db.invalid password=projected-value"},
        )
        for document in documents:
            with tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                project = write_project(root)
                (project / "settings.json").write_text(json.dumps(document), encoding="utf-8")
                with self.assertRaises(ValidationError) as raised:
                    ProjectMetadata.from_json(
                        fixture_text("project-managed.json"), project, {HOST: {"example-app"}}
                    )
                message = str(raised.exception)
                self.assertIn("projected plaintext", message)
                self.assertNotIn("projected-value", message)
                self.assertNotIn("fixture-user", message)

    def test_rejects_multi_entry_literal_secret_environments_in_any_order(self):
        for name in ("PASSWORD", "DB_PASS", "ACCESS_KEY", "PWD"):
            environments = (
                {"FEATURE_FLAG": "enabled", name: "projected-value", "OPTIONAL": None},
                {"OPTIONAL": None, name: "projected-value", "FEATURE_FLAG": "enabled"},
                ["FEATURE_FLAG=enabled", f"{name}=projected-value", "OPTIONAL"],
                ["OPTIONAL", f"{name}=projected-value", "FEATURE_FLAG=enabled"],
            )
            for environment in environments:
                with tempfile.TemporaryDirectory() as temporary:
                    root = Path(temporary)
                    project = write_project(root)
                    model_path = project / "compose.rendered.json"
                    model = json.loads(model_path.read_text(encoding="utf-8"))
                    model["services"]["app"]["environment"] = environment
                    model_path.write_text(json.dumps(model), encoding="utf-8")
                    with self.subTest(name=name, kind=type(environment).__name__):
                        with self.assertRaises(ValidationError) as raised:
                            ProjectMetadata.from_json(
                                fixture_text("project-managed.json"), project, {HOST: {"example-app"}}
                            )
                        self.assertIn("projected plaintext", str(raised.exception))
                        self.assertNotIn("projected-value", str(raised.exception))

    def test_rejects_rendered_plaintext_environment_and_credential_urls(self):
        environments = (
            {"PASSWORD": "projected-value"},
            ["PASSWORD=projected-value"],
            {"DATABASE_URL": "postgresql://fixture-user:projected-value@database.invalid/app"},
            ["DATABASE_URL=postgresql://fixture-user:projected-value@database.invalid/app"],
            {"DATABASE_DSN": "host=database.invalid password=projected-value"},
            ["DATABASE_DSN=host=database.invalid password=projected-value"],
        )
        for environment in environments:
            with tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                project = write_project(root)
                model_path = project / "compose.rendered.json"
                model = json.loads(model_path.read_text(encoding="utf-8"))
                model["services"]["app"]["environment"] = environment
                model_path.write_text(json.dumps(model), encoding="utf-8")
                with self.subTest(kind=type(environment).__name__), self.assertRaises(ValidationError) as raised:
                    ProjectMetadata.from_json(fixture_text("project-managed.json"), project, {HOST: {"example-app"}})
                self.assertIn("projected plaintext", str(raised.exception))
                self.assertNotIn("projected-value", str(raised.exception))
                self.assertNotIn("fixture-user", str(raised.exception))

    def test_rejects_case_colliding_metadata_and_rendered_mounts(self):
        document = json.loads(fixture_text("project-managed.json"))
        document["required_mounts"] = [
            {"source": "/srv/media", "target": "/media", "read_only": True, "create_host_path": False},
            {"source": "/srv/Media", "target": "/MEDIA", "read_only": True, "create_host_path": False},
        ]
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = write_project(root)
            model_path = project / "compose.rendered.json"
            model = json.loads(model_path.read_text(encoding="utf-8"))
            model["services"]["app"]["volumes"] = [
                {"type": "bind", "source": "/srv/wildstone/apps/example-app/config", "target": "/config", "read_only": False},
                {"type": "bind", "source": "/srv/media", "target": "/media", "read_only": True},
                {"type": "bind", "source": "/srv/Media", "target": "/MEDIA", "read_only": True},
            ]
            model_path.write_text(json.dumps(model), encoding="utf-8")
            with self.assertRaisesRegex(ValidationError, "case-colliding or overlapping mount"):
                ProjectMetadata.from_json(json.dumps(document), project, {HOST: {"example-app"}})

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = write_project(root)
            model_path = project / "compose.rendered.json"
            model = json.loads(model_path.read_text(encoding="utf-8"))
            model["services"]["app"]["volumes"].append(
                {"type": "bind", "source": "/srv/Example-Media", "target": "/MEDIA", "read_only": True, "bind": {"create_host_path": False}}
            )
            model_path.write_text(json.dumps(model), encoding="utf-8")
            with self.assertRaisesRegex(ValidationError, "catalog bind must use exact source and target"):
                ProjectMetadata.from_json(fixture_text("project-managed.json"), project, {HOST: {"example-app"}})

    def test_rejects_symlinked_project_root(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            real_parent = root / "outside"
            real_project = write_project(real_parent)
            projects = root / "projects"
            projects.mkdir()
            project = projects / "example-app"
            project.symlink_to(real_project, target_is_directory=True)
            with self.assertRaisesRegex(ValidationError, "project root must not contain symlinks"):
                ProjectMetadata.from_json(fixture_text("project-managed.json"), project, {HOST: {"example-app"}})

    def test_every_committed_invalid_fixture_is_rejected(self):
        expected = {
            "conflicting-route.json", "duplicate-catalog-field.json", "duplicate-route-hostname.json",
            "incomplete-backup.json", "incomplete-provenance.json", "mutable-image.json",
            "overlapping-template-paths.json", "unassigned-host.json", "unknown-project-field.json",
            "unsafe-path.json", "unsafe-secret-path.json",
        }
        self.assertEqual({path.name for path in INVALID.glob("*.json")}, expected)
        catalog_fixtures = {
            "duplicate-catalog-field.json", "overlapping-template-paths.json", "unknown-project-field.json"
        }
        for name in sorted(expected):
            with tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                project = write_project(root)
                raw = (INVALID / name).read_text(encoding="utf-8")
                if name == "mutable-image.json":
                    model_path = project / "compose.rendered.json"
                    model = json.loads(model_path.read_text(encoding="utf-8"))
                    model["services"]["app"]["image"] = "busybox:latest"
                    model_path.write_text(json.dumps(model), encoding="utf-8")
                with self.subTest(name=name), self.assertRaises(ValidationError):
                    if name in catalog_fixtures:
                        BundledCatalog.from_json(raw, root)
                    else:
                        ProjectMetadata.from_json(raw, project, {HOST: {"example-app"}})

    def test_rejects_conflicting_routes_invalid_targets_and_ownership_claims(self):
        base = json.loads(fixture_text("project-managed.json"))
        documents = [json.loads((INVALID / "conflicting-route.json").read_text(encoding="utf-8"))]
        for field, value in (
            ("hostname", "UPPER.example"),
            ("hostname", "bad..example"),
            ("target_port", 0),
            ("target_port", True),
            ("target_service", "missing"),
        ):
            document = deepcopy(base)
            document["routes"][0][field] = value
            documents.append(document)
        claim = deepcopy(base)
        claim["routes"][0]["platform_owner"] = "catalog"
        documents.append(claim)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = write_project(root)
            for document in documents:
                with self.subTest(document=document), self.assertRaises(ValidationError):
                    ProjectMetadata.from_json(json.dumps(document), project, {HOST: {"example-app"}})
            sibling = root / "projects/other-app"
            sibling.mkdir()
            other = deepcopy(base)
            other["project_name"] = "other-app"
            other["service_id"] = "svc_" + "b" * 32
            other["evidence"]["service_id"] = other["service_id"]
            (sibling / "project.metadata.json").write_text(json.dumps(other), encoding="utf-8")
            with self.assertRaises(ValidationError):
                ProjectMetadata.from_json(fixture_text("project-managed.json"), project, {HOST: {"example-app"}})
    def test_rejects_unsafe_paths_controls_non_nfc_and_sibling_prefix_tricks(self):
        base = json.loads(fixture_text("project-managed.json"))
        documents = [json.loads((INVALID / "unsafe-path.json").read_text(encoding="utf-8"))]
        for path in ("relative/path", "/srv//media", "/srv/media/../secret", "/srv/cafe\u0301", "/srv/media\u0001"):
            document = deepcopy(base)
            document["required_mounts"][0]["source"] = path
            documents.append(document)
        overlap = deepcopy(base)
        overlap["required_mounts"][0]["source"] = "/srv/wildstone/apps/example-app"
        documents.append(overlap)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = write_project(root)
            for document in documents:
                with self.subTest(document=document), self.assertRaises(ValidationError):
                    ProjectMetadata.from_json(json.dumps(document), project, {HOST: {"example-app"}})
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = root / "projects/example-app-sibling"
            project.mkdir(parents=True)
            (project / "compose.yaml").write_text("services: {}\n", encoding="utf-8")
            model = {"services": {"app": {"image": PINNED_IMAGE, "expose": ["8080"], "volumes": [
                {"target": "/config", "read_only": False}, {"target": "/media", "read_only": True}
            ]}}}
            (project / "compose.rendered.json").write_text(json.dumps(model), encoding="utf-8")
            with self.assertRaises(ValidationError):
                ProjectMetadata.from_json(fixture_text("project-managed.json"), project, {HOST: {"example-app"}})
    def test_rejects_incomplete_provenance_and_digest_errors(self):
        base = json.loads(fixture_text("project-managed.json"))
        documents = [json.loads((INVALID / "incomplete-provenance.json").read_text(encoding="utf-8"))]
        for path, value in (
            (("desired_configuration_sha256",), "A" * 64),
            (("catalog", "digest"), "short"),
            (("catalog", "id"), "other-app"),
            (("evidence", "configuration_commit"), "f" * 39),
            (("evidence", "service_id"), "svc_" + "b" * 32),
        ):
            document = deepcopy(base)
            target = document
            for key in path[:-1]:
                target = target[key]
            target[path[-1]] = value
            documents.append(document)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = write_project(root)
            for document in documents:
                with self.subTest(document=document), self.assertRaises(ValidationError):
                    ProjectMetadata.from_json(json.dumps(document), project, {HOST: {"example-app"}})


if __name__ == "__main__":
    unittest.main()
