import json
import shutil
import tempfile
import unittest
from copy import deepcopy
from dataclasses import replace
from pathlib import Path

from jsonschema import Draft202012Validator

from catalog.installation import _timezone
from catalog.render import (
    RenderBindings,
    RenderedFile,
    candidate_render_bindings_from_inventory,
    compose_fixture_environment_from_inventory,
    render_catalog_project,
    reviewed_render_bindings,
    reviewed_render_bindings_from_inventory,
)
from catalog.schema import BundledCatalog, ProjectMetadata, ValidationError


ROOT = Path(__file__).resolve().parents[2]
CATALOG_ROOT = ROOT / "catalog/bundled"
PROJECT_ROOT = CATALOG_ROOT / "projects/audiobookshelf"
SCHEMA_PATH = ROOT / "catalog/schemas/project-metadata-v3.schema.json"
SERVICE_ID = "svc_0123456789abcdef0123456789abcdef"
HOST_ID = "host_0123456789abcdef0123456789abcdef"
SOURCES = (
    ("config", "/srv/custom/audiobookshelf/config"),
    ("metadata", "/srv/custom/audiobookshelf/metadata"),
    ("audiobooks", "/srv/custom/audiobookshelf/audiobooks"),
    ("podcasts", "/srv/custom/audiobookshelf/podcasts"),
    ("audiobook-archive", "/mnt/archive/audiobooks"),
    ("podcast-archive", "/mnt/archive/podcasts"),
)


def entry():
    catalog = BundledCatalog.from_json(
        (CATALOG_ROOT / "catalog-v1.json").read_bytes(), CATALOG_ROOT
    )
    return catalog.projects[0]


def bindings(sources=SOURCES, timezone="UTC"):
    return RenderBindings(SERVICE_ID, HOST_ID, tuple(sources), timezone)


def materialize(rendered):
    temporary = tempfile.TemporaryDirectory()
    project = Path(temporary.name) / "projects/audiobookshelf"
    project.mkdir(parents=True)
    for item in rendered.inventory:
        (project / item.path).write_bytes(item.content)
    return temporary, project


class InstallationBindingSchemaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
        Draft202012Validator.check_schema(cls.schema)
        cls.validator = Draft202012Validator(cls.schema)
        cls.template = json.loads((PROJECT_ROOT / "project.metadata.json").read_text())

    def test_declarative_schema_accepts_reviewed_v3_and_is_closed_and_bounded(self):
        rendered = render_catalog_project(entry(), bindings(), PROJECT_ROOT)
        document = json.loads(rendered.file_bytes("project.metadata.json"))
        self.assertEqual([], list(self.validator.iter_errors(document)))

        mutations = []
        mutations.append(lambda value: value.update(extra=True))
        mutations.append(lambda value: value["installation"].update(extra=True))
        mutations.append(lambda value: value["installation"]["bindings"][0].update(extra=True))
        mutations.append(lambda value: value["installation"]["bindings"][0].update(kind="client-owned"))
        mutations.append(lambda value: value["installation"]["bindings"][0].update(create_policy="require-existing"))
        mutations.append(lambda value: value["installation"]["bindings"][0].update(mode="750"))
        mutations.append(lambda value: value["installation"]["bindings"][0].update(uid=-1))
        mutations.append(lambda value: value["installation"]["bindings"][0].update(gid=65536))
        mutations.append(lambda value: value["installation"]["bindings"][0].update(minimum_free_bytes=9223372036854775808))
        mutations.append(lambda value: value["installation"]["bindings"][0].update(allowed_filesystems=["ext4"] * 257))
        temporary, project = materialize(rendered)
        try:
            for mutate in mutations:
                changed = deepcopy(document)
                mutate(changed)
                with self.subTest(changed=changed["installation"]):
                    self.assertTrue(list(self.validator.iter_errors(changed)))
                    with self.assertRaises(ValidationError):
                        ProjectMetadata.from_json(
                            json.dumps(changed), project, {HOST_ID: {"audiobookshelf"}}
                        )
        finally:
            temporary.cleanup()

    def test_runtime_and_schema_refuse_security_coherence_sabotage(self):
        rendered = render_catalog_project(entry(), bindings(), PROJECT_ROOT)
        baseline = json.loads(rendered.file_bytes("project.metadata.json"))
        mutations = {
            "duplicate-id": lambda value: value["installation"]["bindings"][1].update(id=value["installation"]["bindings"][0]["id"]),
            "duplicate-target": lambda value: value["installation"]["bindings"][1].update(target=value["installation"]["bindings"][0]["target"]),
            "missing-coverage": lambda value: value["installation"]["bindings"].pop(),
            "wrong-target": lambda value: value["installation"]["bindings"][0].update(target="/wrong"),
            "wrong-access": lambda value: value["installation"]["bindings"][0].update(read_only=True),
            "wrong-create": lambda value: value["installation"]["bindings"][0].update(create_policy="require-existing"),
            "mount-evidence-without-mount": lambda value: value["installation"]["bindings"][0].update(allowed_filesystems=["ext4"]),
            "overlap-source": lambda value: value["required_mounts"][0].update(source=value["persistent_storage"][0]["source"] + "/archive"),
            "case-alias": lambda value: value["required_mounts"][0].update(source=value["persistent_storage"][0]["source"].upper()),
        }
        for name, mutate in mutations.items():
            changed = deepcopy(baseline)
            mutate(changed)
            with self.subTest(name=name), tempfile.TemporaryDirectory() as temporary:
                project = Path(temporary) / "projects/audiobookshelf"
                shutil.copytree(PROJECT_ROOT, project)
                (project / "project.metadata.json").write_text(json.dumps(changed))
                with self.assertRaises(ValidationError):
                    ProjectMetadata.from_json(json.dumps(changed), project, {HOST_ID: {"audiobookshelf"}})

    def test_future_binding_fixture_requires_exact_mount_evidence(self):
        rendered = render_catalog_project(entry(), bindings(), PROJECT_ROOT)
        document = json.loads(rendered.file_bytes("project.metadata.json"))
        future = json.loads(
            (ROOT / "catalog/fixtures/valid/future-installation-binding.json").read_text()
        )
        document["installation"]["bindings"] = [
            future if item["id"] == future["id"] else item
            for item in document["installation"]["bindings"]
        ]
        self.assertEqual([], list(self.validator.iter_errors(document)))
        temporary, project = materialize(rendered)
        try:
            parsed = ProjectMetadata.from_json(
                json.dumps(document), project, {HOST_ID: {"audiobookshelf"}}
            )
        finally:
            temporary.cleanup()
        policy = next(item for item in parsed.installation.bindings if item.id == future["id"])
        self.assertEqual(policy.expected_mount_source, "/dev/mapper/reviewed-audiobooks")
        self.assertEqual(policy.allowed_filesystems, ("ext4", "xfs"))

    def test_v3_absolute_paths_are_ascii_and_schema_runtime_equivalent(self):
        rendered = render_catalog_project(entry(), bindings(), PROJECT_ROOT)
        baseline = json.loads(rendered.file_bytes("project.metadata.json"))
        invalid = (
            "/srv/cafe\u0301", "/srv/café", "/srv/control\x01",
            "/srv/back\\slash", "/srv/../escape", "/srv//repeated", "/srv/trailing/",
        )
        fields = {
            "storage-source": lambda value, path: value["persistent_storage"][0].update(source=path),
            "storage-target": lambda value, path: value["persistent_storage"][0].update(target=path),
            "mount-source": lambda value, path: value["required_mounts"][0].update(source=path),
            "mount-target": lambda value, path: value["required_mounts"][0].update(target=path),
            "policy-target": lambda value, path: value["installation"]["bindings"][0].update(target=path),
            "expected-mount-source": lambda value, path: value["installation"]["bindings"][-1].update(expected_mount_source=path),
        }
        temporary, project = materialize(rendered)
        try:
            for field, mutate in fields.items():
                for path in invalid:
                    changed = deepcopy(baseline)
                    mutate(changed, path)
                    with self.subTest(field=field, path=path):
                        self.assertTrue(list(self.validator.iter_errors(changed)))
                        with self.assertRaises(ValidationError):
                            ProjectMetadata.from_json(
                                json.dumps(changed), project,
                                {HOST_ID: {"audiobookshelf"}},
                            )
        finally:
            temporary.cleanup()


class BindingAwareRenderTests(unittest.TestCase):
    def test_v3_binding_selections_refuse_every_noncanonical_ascii_path(self):
        invalid = (
            "/srv/cafe\u0301", "/srv/café", "/srv/control\x01",
            "/srv/back\\slash", "/srv/../escape", "/srv//repeated", "/srv/trailing/",
        )
        for path in invalid:
            selected = tuple(
                (identifier, path if identifier == "config" else source)
                for identifier, source in SOURCES
            )
            with self.subTest(path=path), self.assertRaises(ValidationError):
                render_catalog_project(entry(), bindings(selected), PROJECT_ROOT)

    def test_inventory_binding_helpers_refuse_hostile_containers_without_execution(self):
        rendered = render_catalog_project(entry(), bindings(), PROJECT_ROOT)
        fixture = tuple(
            item for item in rendered.inventory if item.path == "compose.fixture.env"
        )
        calls = []

        class HostileTuple(tuple):
            def __iter__(self):
                calls.append("tuple-iter")
                raise AssertionError("hostile behavior executed")

            def __len__(self):
                calls.append("tuple-len")
                raise AssertionError("hostile behavior executed")

        class HostileList(list):
            def __iter__(self):
                calls.append("list-iter")
                raise AssertionError("hostile behavior executed")

            def __len__(self):
                calls.append("list-len")
                raise AssertionError("hostile behavior executed")

        class HostileIterable:
            def __iter__(self):
                calls.append("custom-iter")
                raise AssertionError("hostile behavior executed")

        for hostile in (
            HostileTuple(rendered.inventory), HostileList(rendered.inventory),
            HostileIterable(),
        ):
            with self.subTest(helper="reviewed", hostile=type(hostile).__name__):
                with self.assertRaises(ValidationError):
                    reviewed_render_bindings_from_inventory(SERVICE_ID, HOST_ID, hostile)
            with self.subTest(helper="fixture", hostile=type(hostile).__name__):
                with self.assertRaises(ValidationError):
                    compose_fixture_environment_from_inventory(hostile)
        self.assertEqual([], calls)

        self.assertEqual(
            reviewed_render_bindings_from_inventory(
                SERVICE_ID, HOST_ID, list(rendered.inventory),
            ).timezone,
            "UTC",
        )
        self.assertEqual(
            compose_fixture_environment_from_inventory(list(fixture))["TZ"], "UTC",
        )

    def test_candidate_inventory_derives_exact_reviewed_selections(self):
        rendered = render_catalog_project(entry(), bindings(), PROJECT_ROOT)

        derived = candidate_render_bindings_from_inventory(
            SERVICE_ID, HOST_ID, rendered.inventory,
        )

        self.assertEqual(dict(derived.binding_sources), dict(SOURCES))
        self.assertEqual(derived.timezone, "UTC")

    def test_candidate_inventory_refuses_hostile_items_without_execution(self):
        rendered = render_catalog_project(entry(), bindings(), PROJECT_ROOT)
        calls = []

        class HostileFile(RenderedFile):
            def __getattribute__(self, name):
                calls.append(name)
                raise AssertionError("hostile behavior executed")

        hostile = HostileFile("project.metadata.json", False, b"{}")
        inventory = (hostile, *rendered.inventory[1:])
        with self.assertRaisesRegex(ValidationError, "invalid candidate project inventory"):
            candidate_render_bindings_from_inventory(SERVICE_ID, HOST_ID, inventory)
        self.assertEqual([], calls)

        class HostileInventory(tuple):
            def __iter__(self):
                calls.append("iter")
                raise AssertionError("hostile behavior executed")

        with self.assertRaisesRegex(ValidationError, "invalid candidate project inventory"):
            candidate_render_bindings_from_inventory(
                SERVICE_ID, HOST_ID, HostileInventory(rendered.inventory),
            )
        self.assertEqual([], calls)

    def test_reviewed_default_consumer_builds_complete_v3_bindings(self):
        reviewed = reviewed_render_bindings(SERVICE_ID, HOST_ID, PROJECT_ROOT)
        self.assertEqual(dict(reviewed.binding_sources), {
            "config": "/srv/wildstone/apps/audiobookshelf/config",
            "metadata": "/srv/wildstone/apps/audiobookshelf/metadata",
            "audiobooks": "/srv/wildstone/apps/audiobookshelf/audiobooks",
            "podcasts": "/srv/wildstone/apps/audiobookshelf/podcasts",
            "audiobook-archive": "/srv/wildstone/media/audiobooks",
            "podcast-archive": "/srv/wildstone/media/podcasts",
        })
        self.assertEqual(reviewed.timezone, "America/Chicago")
        rendered = render_catalog_project(entry(), reviewed, PROJECT_ROOT)
        self.assertEqual(rendered.catalog_project_digest, entry().catalog_project_digest)

    def test_renders_every_authoritative_representation_and_rechecks_real_compose(self):
        rendered = render_catalog_project(entry(), bindings(), PROJECT_ROOT)
        fixture = dict(
            line.split("=", 1)
            for line in rendered.file_bytes("compose.fixture.env").decode().splitlines()
        )
        model = json.loads(rendered.file_bytes("compose.rendered.json"))
        metadata = json.loads(rendered.file_bytes("project.metadata.json"))
        volumes = model["services"]["audiobookshelf"]["volumes"]
        by_target = {item["target"]: item["source"] for item in volumes}
        policy = {item["id"]: item for item in metadata["installation"]["bindings"]}
        selected = dict(SOURCES)

        self.assertEqual(fixture["TZ"], "UTC")
        self.assertEqual(model["services"]["audiobookshelf"]["environment"]["TZ"], "UTC")
        for item in metadata["persistent_storage"]:
            self.assertEqual(item["source"], selected[item["id"]])
            self.assertEqual(by_target[item["target"]], selected[item["id"]])
            self.assertEqual(policy[item["id"]]["target"], item["target"])
        for item in metadata["required_mounts"]:
            self.assertEqual(item["source"], selected[item["id"]])
            self.assertEqual(by_target[item["target"]], selected[item["id"]])
            self.assertEqual(policy[item["id"]]["target"], item["target"])

        for identifier in ("config", "metadata", "audiobooks", "podcasts"):
            self.assertEqual(
                {
                    key: policy[identifier][key]
                    for key in (
                        "kind", "read_only", "create_policy", "uid", "gid", "mode",
                        "mountpoint_required",
                    )
                },
                {
                    "kind": "application-owned", "read_only": False,
                    "create_policy": "create-leaf", "uid": 1000, "gid": 1000,
                    "mode": "0750", "mountpoint_required": False,
                },
            )
        for identifier in ("audiobook-archive", "podcast-archive"):
            self.assertEqual(policy[identifier]["kind"], "external")
            self.assertTrue(policy[identifier]["read_only"])
            self.assertEqual(policy[identifier]["create_policy"], "require-existing")
            self.assertTrue(policy[identifier]["mountpoint_required"])
            self.assertIsNone(policy[identifier]["expected_mount_source"])
            self.assertEqual(policy[identifier]["allowed_filesystems"], [])

        temporary, project = materialize(rendered)
        try:
            parsed = ProjectMetadata.from_json(
                rendered.file_bytes("project.metadata.json"), project, {HOST_ID: {"audiobookshelf"}}
            )
        finally:
            temporary.cleanup()
        self.assertEqual(parsed.schema_version, 3)

    def test_input_order_is_deterministic_and_values_change_inventory_digest(self):
        first = render_catalog_project(entry(), bindings(), PROJECT_ROOT)
        reversed_order = render_catalog_project(entry(), bindings(tuple(reversed(SOURCES))), PROJECT_ROOT)
        changed = render_catalog_project(
            entry(), bindings(tuple((key, path + "-changed") if key == "config" else (key, path) for key, path in SOURCES)), PROJECT_ROOT
        )
        timezone_changed = render_catalog_project(entry(), bindings(timezone="America/Chicago"), PROJECT_ROOT)
        self.assertEqual(first.inventory, reversed_order.inventory)
        self.assertEqual(first.desired_configuration_sha256, reversed_order.desired_configuration_sha256)
        self.assertNotEqual(first.desired_configuration_sha256, changed.desired_configuration_sha256)
        self.assertNotEqual(first.desired_configuration_sha256, timezone_changed.desired_configuration_sha256)

    def test_v3_refuses_incomplete_extra_duplicate_overlap_case_alias_and_unsafe_values(self):
        cases = (
            SOURCES[:-1],
            (*SOURCES, ("extra", "/srv/extra")),
            (*SOURCES, SOURCES[0]),
            (*SOURCES[:-1], ("podcast-archive", SOURCES[0][1] + "/child")),
            (*SOURCES[:-1], ("podcast-archive", SOURCES[0][1].upper())),
            (*SOURCES[:-1], ("podcast-archive", "relative/path")),
            tuple(("Config" if key == "config" else key, path) for key, path in SOURCES),
        )
        for sources in cases:
            with self.subTest(sources=sources), self.assertRaisesRegex(ValidationError, "unsafe render bindings"):
                render_catalog_project(entry(), bindings(sources), PROJECT_ROOT)
        with self.assertRaisesRegex(ValidationError, "unsafe render bindings"):
            render_catalog_project(entry(), bindings(timezone="US/Central"), PROJECT_ROOT)

    def test_v3_refuses_legacy_two_field_and_hostile_binding_subclasses_without_execution(self):
        with self.assertRaisesRegex(ValidationError, "unsafe render bindings"):
            render_catalog_project(entry(), RenderBindings(SERVICE_ID, HOST_ID), PROJECT_ROOT)
        calls = []

        class HostileBindings(RenderBindings):
            def __getattribute__(self, name):
                calls.append(name)
                raise AssertionError("hostile behavior executed")

        hostile = HostileBindings(SERVICE_ID, HOST_ID, SOURCES, "UTC")
        with self.assertRaisesRegex(ValidationError, "unsafe render bindings"):
            render_catalog_project(entry(), hostile, PROJECT_ROOT)
        self.assertEqual([], calls)

    def test_authoritative_timezone_parser_is_reused(self):
        self.assertEqual(_timezone("UTC"), "UTC")


if __name__ == "__main__":
    unittest.main()
