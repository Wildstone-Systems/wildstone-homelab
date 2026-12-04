import json
from copy import deepcopy
import re
import unittest
from pathlib import Path

from catalog import schema as runtime_schema
from catalog.tests.schema_validation import ValidationError, validate


ROOT = Path(__file__).resolve().parents[2]
CATALOG_SCHEMA_PATH = ROOT / "catalog/schemas/bundled-catalog-v1.schema.json"
METADATA_SCHEMA_PATH = ROOT / "catalog/schemas/project-metadata-v1.schema.json"
PRODUCTION_CATALOG_PATH = ROOT / "catalog/bundled/catalog-v1.json"
VALID_FIXTURES = ROOT / "catalog/fixtures/valid"

CATALOG_KEYS = {"schema_version", "catalog_id", "catalog_version", "projects"}
CATALOG_PROJECT_KEYS = {
    "catalog_project_id",
    "catalog_project_version",
    "catalog_project_digest",
    "template_root",
    "metadata_template",
}
METADATA_KEYS = {
    "schema_version",
    "service_id",
    "project_name",
    "designated_host",
    "desired_configuration_sha256",
    "catalog",
    "routes",
    "required_mounts",
    "persistent_storage",
    "secret_references",
    "health_checks",
    "recovery",
    "backup",
    "evidence",
}
NESTED_KEYS = {
    "catalog": {"id", "version", "digest"},
    "route": {"hostname", "target_service", "target_port", "visibility", "homarr"},
    "homarr": {"label", "visibility"},
    "required_mount": {"source", "target", "read_only", "create_host_path"},
    "persistent_storage": {"id", "kind", "source", "target"},
    "secret_reference": {"name", "runtime_path"},
    "health_check": {"service", "kind"},
    "recovery": {"prerequisites", "restore_order", "single_writer"},
    "backup": {"consistency", "encryption", "retention", "artifacts"},
    "evidence": {"service_id", "configuration_commit", "latest_restore_evidence"},
}
ID_PATTERN = r"^[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?$"
VERSION_PATTERN = r"^[1-9][0-9]{0,9}$"
SERVICE_PATTERN = r"^svc_[0-9a-f]{32}$"
HOST_PATTERN = r"^host_[0-9a-f]{32}$"
DIGEST_PATTERN = r"^[0-9a-f]{64}$"
GIT_OBJECT_PATTERN = r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$"


def load_json(path):
    with path.open(encoding="utf-8") as handle:
        return json.load(handle)


def object_nodes(schema):
    if isinstance(schema, dict):
        if schema.get("type") == "object" or "properties" in schema:
            yield schema
        for value in schema.values():
            yield from object_nodes(value)
    elif isinstance(schema, list):
        for value in schema:
            yield from object_nodes(value)


class ContractCheckpointTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalog_schema = load_json(CATALOG_SCHEMA_PATH)
        cls.metadata_schema = load_json(METADATA_SCHEMA_PATH)
        cls.production_catalog = load_json(PRODUCTION_CATALOG_PATH)
        cls.catalog_fixture = load_json(VALID_FIXTURES / "catalog-minimal.json")
        cls.managed_fixture = load_json(VALID_FIXTURES / "project-managed.json")
        cls.custom_fixture = load_json(VALID_FIXTURES / "project-custom.json")

    def test_bundled_catalog_freezes_exact_v1_shape(self):
        schema = self.catalog_schema
        self.assertEqual(set(schema["properties"]), CATALOG_KEYS)
        self.assertEqual(set(schema["required"]), CATALOG_KEYS)
        self.assertEqual(schema["properties"]["schema_version"], {"const": 1})
        project = schema["properties"]["projects"]["items"]
        self.assertEqual(set(project["properties"]), CATALOG_PROJECT_KEYS)
        self.assertEqual(set(project["required"]), CATALOG_PROJECT_KEYS)
        self.assertEqual(
            project["properties"]["metadata_template"],
            {"const": "project.metadata.json"},
        )

    def test_project_metadata_freezes_exact_v1_shape(self):
        schema = self.metadata_schema
        self.assertEqual(set(schema["properties"]), METADATA_KEYS)
        self.assertEqual(set(schema["required"]), METADATA_KEYS)
        self.assertEqual(schema["properties"]["schema_version"], {"const": 1})
        properties = schema["properties"]
        nodes = {
            "catalog": properties["catalog"]["oneOf"][0],
            "route": properties["routes"]["items"],
            "homarr": properties["routes"]["items"]["properties"]["homarr"],
            "required_mount": properties["required_mounts"]["items"],
            "persistent_storage": properties["persistent_storage"]["items"],
            "secret_reference": properties["secret_references"]["items"],
            "health_check": properties["health_checks"]["items"],
            "recovery": properties["recovery"],
            "backup": properties["backup"],
            "evidence": properties["evidence"],
        }
        for name, expected in NESTED_KEYS.items():
            with self.subTest(name=name):
                self.assertEqual(set(nodes[name]["properties"]), expected)
                self.assertEqual(set(nodes[name]["required"]), expected)

    def test_every_schema_object_is_closed(self):
        for schema in (self.catalog_schema, self.metadata_schema):
            for node in object_nodes(schema):
                self.assertIs(node.get("additionalProperties"), False)

    def test_catalog_provenance_is_nullable_and_all_or_nothing(self):
        catalog = self.metadata_schema["properties"]["catalog"]
        self.assertEqual(len(catalog["oneOf"]), 2)
        provenance, null_case = catalog["oneOf"]
        self.assertEqual(null_case, {"type": "null"})
        self.assertEqual(set(provenance["required"]), {"id", "version", "digest"})
        self.assertFalse(provenance["additionalProperties"])
        self.assertIsNone(self.custom_fixture["catalog"])
        self.assertEqual(set(self.managed_fixture["catalog"]), {"id", "version", "digest"})

    def test_identity_and_version_patterns_are_exact(self):
        catalog = self.catalog_schema["properties"]
        project = catalog["projects"]["items"]["properties"]
        metadata = self.metadata_schema["properties"]
        provenance = metadata["catalog"]["oneOf"][0]["properties"]
        self.assertEqual(catalog["catalog_id"]["pattern"], ID_PATTERN)
        self.assertEqual(catalog["catalog_version"]["pattern"], VERSION_PATTERN)
        self.assertEqual(project["catalog_project_id"]["pattern"], ID_PATTERN)
        self.assertEqual(project["catalog_project_version"]["pattern"], VERSION_PATTERN)
        self.assertEqual(project["catalog_project_digest"]["pattern"], DIGEST_PATTERN)
        self.assertEqual(metadata["project_name"]["pattern"], ID_PATTERN)
        self.assertEqual(metadata["service_id"]["pattern"], SERVICE_PATTERN)
        self.assertEqual(metadata["designated_host"]["pattern"], HOST_PATTERN)
        self.assertEqual(metadata["desired_configuration_sha256"]["pattern"], DIGEST_PATTERN)
        self.assertEqual(provenance["id"]["pattern"], ID_PATTERN)
        self.assertEqual(provenance["version"]["pattern"], VERSION_PATTERN)
        self.assertEqual(provenance["digest"]["pattern"], DIGEST_PATTERN)
        self.assertEqual(
            metadata["evidence"]["properties"]["configuration_commit"]["pattern"],
            GIT_OBJECT_PATTERN,
        )
        for pattern, valid in (
            (ID_PATTERN, "example-app"),
            (VERSION_PATTERN, "1"),
            (SERVICE_PATTERN, "svc_" + "a" * 32),
            (HOST_PATTERN, "host_" + "b" * 32),
        ):
            self.assertIsNotNone(re.fullmatch(pattern, valid))

    def test_production_catalog_is_exactly_empty_v1_document(self):
        self.assertEqual(
            self.production_catalog,
            {
                "schema_version": 1,
                "catalog_id": "wildstone-bundled",
                "catalog_version": "1",
                "projects": [],
            },
        )

    def test_scrubbed_fixtures_preserve_exact_key_sets(self):
        self.assertEqual(set(self.catalog_fixture), CATALOG_KEYS)
        self.assertEqual(set(self.catalog_fixture["projects"][0]), CATALOG_PROJECT_KEYS)
        for fixture in (self.managed_fixture, self.custom_fixture):
            self.assertEqual(set(fixture), METADATA_KEYS)
            self.assertEqual(fixture["schema_version"], 1)
            self.assertEqual(set(fixture["routes"][0]), NESTED_KEYS["route"])
            self.assertEqual(set(fixture["routes"][0]["homarr"]), NESTED_KEYS["homarr"])
            self.assertEqual(set(fixture["required_mounts"][0]), NESTED_KEYS["required_mount"])
            self.assertEqual(set(fixture["persistent_storage"][0]), NESTED_KEYS["persistent_storage"])
            self.assertEqual(set(fixture["secret_references"][0]), NESTED_KEYS["secret_reference"])
            self.assertEqual(set(fixture["health_checks"][0]), NESTED_KEYS["health_check"])
            self.assertEqual(set(fixture["recovery"]), NESTED_KEYS["recovery"])
            self.assertEqual(set(fixture["backup"]), NESTED_KEYS["backup"])
            self.assertEqual(set(fixture["evidence"]), NESTED_KEYS["evidence"])

    def test_every_declared_valid_document_executes_its_schema(self):
        for document, schema in (
            (self.production_catalog, self.catalog_schema),
            (self.catalog_fixture, self.catalog_schema),
            (self.managed_fixture, self.metadata_schema),
            (self.custom_fixture, self.metadata_schema),
        ):
            with self.subTest(document=document.get("project_name", document.get("catalog_id"))):
                validate(document, schema)

    def test_mount_creation_guardrail_is_executable_and_frozen(self):
        constraint = self.metadata_schema["properties"]["required_mounts"]["items"][
            "properties"
        ]["create_host_path"]
        self.assertEqual(constraint, {"const": False})
        invalid = deepcopy(self.managed_fixture)
        invalid["required_mounts"][0]["create_host_path"] = True
        with self.assertRaises(ValidationError):
            validate(invalid, self.metadata_schema)

    def test_backup_encryption_guardrail_is_executable_and_frozen(self):
        constraint = self.metadata_schema["properties"]["backup"]["properties"]["encryption"]
        self.assertEqual(constraint, {"const": "required"})
        invalid = deepcopy(self.managed_fixture)
        invalid["backup"]["encryption"] = "optional"
        with self.assertRaises(ValidationError):
            validate(invalid, self.metadata_schema)

    def test_route_port_upper_bound_is_executable_and_frozen(self):
        constraint = self.metadata_schema["properties"]["routes"]["items"]["properties"][
            "target_port"
        ]
        self.assertEqual(constraint["maximum"], 65535)
        invalid = deepcopy(self.managed_fixture)
        invalid["routes"][0]["target_port"] = 70000
        with self.assertRaises(ValidationError):
            validate(invalid, self.metadata_schema)
    def test_runtime_parser_is_independent_from_test_schema_executor(self):
        self.assertIsNot(runtime_schema.ValidationError, ValidationError)
        catalog = runtime_schema.BundledCatalog.from_json(
            PRODUCTION_CATALOG_PATH.read_text(encoding="utf-8"),
            ROOT / "catalog/bundled",
        )
        self.assertEqual(catalog.projects, ())


if __name__ == "__main__":
    unittest.main()
