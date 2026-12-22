import json
import os
import subprocess
import tempfile
import unittest
import urllib.request
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from catalog.render import (
    RenderBindings,
    RenderedFile,
    canonical_project_digest,
    compose_bind_guard,
    render_catalog_project,
    _validate_normalized_compose,
)
from catalog.schema import BundledCatalog, ProjectMetadata, ValidationError
from catalog.state import CatalogProvenance, StateInput, StateResult, classify_state
from tools.architecture.check_compose import validate_model


ROOT = Path(__file__).resolve().parents[2]
CATALOG_ROOT = ROOT / "catalog/bundled"
CATALOG_PATH = CATALOG_ROOT / "catalog-v1.json"
PROJECT_ROOT = CATALOG_ROOT / "projects/audiobookshelf"
SERVICE_ID = "svc_0123456789abcdef0123456789abcdef"
HOST_ID = "host_0123456789abcdef0123456789abcdef"
IMAGE = "ghcr.io/advplyr/audiobookshelf@sha256:9bea16b9d1808a117b8a0420182d63961a1792ca4bf07c75114e42106a17a495"
RENDER_SOURCES = (
    ("config", "/srv/wildstone/apps/audiobookshelf/config"),
    ("metadata", "/srv/wildstone/apps/audiobookshelf/metadata"),
    ("audiobooks", "/srv/wildstone/apps/audiobookshelf/audiobooks"),
    ("podcasts", "/srv/wildstone/apps/audiobookshelf/podcasts"),
    ("audiobook-archive", "/srv/wildstone/media/audiobooks"),
    ("podcast-archive", "/srv/wildstone/media/podcasts"),
)


def render_bindings():
    return RenderBindings(SERVICE_ID, HOST_ID, RENDER_SOURCES, "America/Chicago")


def load_contract():
    return json.loads((PROJECT_ROOT / "compose.contract.json").read_text(encoding="utf-8"))


def load_catalog():
    return BundledCatalog.from_json(CATALOG_PATH.read_bytes(), CATALOG_ROOT)


def render_project():
    catalog = load_catalog()
    entry = next(project for project in catalog.projects if project.catalog_project_id == "audiobookshelf")
    return entry, render_catalog_project(entry, render_bindings(), PROJECT_ROOT)


def source_inventory():
    return tuple(
        RenderedFile(path.name, False, path.read_bytes())
        for path in sorted(PROJECT_ROOT.iterdir())
        if path.is_file()
    )


def digest_inventory(items):
    return canonical_project_digest((item.path, item.executable, item.content) for item in items)


class AudiobookshelfCatalogTests(unittest.TestCase):
    def test_bundled_catalog_v2_contains_the_complete_project_inventory(self):
        self.assertTrue(PROJECT_ROOT.is_dir(), "Audiobookshelf bundled project is missing")
        expected = {
            "README.md",
            "compose.contract.json",
            "compose.fixture.env",
            "compose.rendered.json",
            "compose.yaml",
            "install.py",
            "project.metadata.json",
        }
        self.assertEqual({path.name for path in PROJECT_ROOT.iterdir() if path.is_file()}, expected)
        catalog = load_catalog()
        self.assertEqual(catalog.catalog_version, "3")
        self.assertEqual(len(catalog.projects), 1)
        self.assertEqual(catalog.projects[0].catalog_project_id, "audiobookshelf")
        self.assertEqual(catalog.projects[0].catalog_project_version, "3")

    def test_authoritative_docs_track_the_exact_nonempty_catalog(self):
        document = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
        self.assertEqual(document["catalog_version"], "3")
        self.assertEqual(
            [project["catalog_project_id"] for project in document["projects"]],
            ["audiobookshelf"],
        )
        docs = (
            ROOT / "catalog/README.md",
            ROOT / "docs/design/compose-first-product-and-installer-contract.md",
        )
        stale = (
            "production catalog empty",
            "empty production catalog",
            "production catalog contains no application",
            "keeps the production catalog empty",
        )
        for path in docs:
            text = " ".join(path.read_text(encoding="utf-8").lower().split())
            with self.subTest(path=path):
                self.assertIn("catalog version 3", text)
                self.assertIn("audiobookshelf", text)
                self.assertIn("homarr remains a platform service", text)
                self.assertIn("supported authenticated homarr openapi rest", text)
                self.assertIn("receipt", text)
                self.assertIn("manual recovery", text)
                self.assertNotIn("conflict-preserving manual onboarding", text)
                self.assertIn("#390", text)
                for phrase in stale:
                    self.assertNotIn(phrase, text)

    def test_pinned_compose_model_is_exact_and_deterministic(self):
        entry, first = render_project()
        _, second = render_project()
        self.assertEqual(first.inventory, second.inventory)
        self.assertEqual(first.catalog_project_digest, entry.catalog_project_digest)
        model = json.loads(first.file_bytes("compose.rendered.json"))
        self.assertEqual(model["name"], "audiobookshelf")
        self.assertEqual(set(model["services"]), {"audiobookshelf"})
        service = model["services"]["audiobookshelf"]
        self.assertEqual(service["image"], IMAGE)
        self.assertEqual(service["platform"], "linux/amd64")
        self.assertEqual(service["restart"], "unless-stopped")
        self.assertEqual(service["environment"], {"TZ": "America/Chicago"})
        self.assertEqual(service["expose"], ["80"])
        self.assertNotIn("ports", service)
        self.assertEqual(service["networks"]["wildstone-routing"]["aliases"], ["audiobookshelf"])
        self.assertEqual(model["networks"]["wildstone-routing"], {"external": True, "ipam": {}, "name": "wildstone-routing"})
        self.assertEqual(service["healthcheck"]["test"], ["CMD-SHELL", "wget -q --spider http://127.0.0.1/healthcheck || exit 1"])

    def test_six_binds_are_fail_closed_with_writable_primary_media_and_read_only_archives(self):
        _, rendered = render_project()
        model = json.loads(rendered.file_bytes("compose.rendered.json"))
        volumes = model["services"]["audiobookshelf"]["volumes"]
        expected = [
            ("/srv/wildstone/apps/audiobookshelf/config", "/config", False),
            ("/srv/wildstone/apps/audiobookshelf/metadata", "/metadata", False),
            ("/srv/wildstone/apps/audiobookshelf/audiobooks", "/audiobooks", False),
            ("/srv/wildstone/apps/audiobookshelf/podcasts", "/podcasts", False),
            ("/srv/wildstone/media/audiobooks", "/archives/audiobooks", True),
            ("/srv/wildstone/media/podcasts", "/archives/podcasts", True),
        ]
        self.assertEqual(
            [(mount["source"], mount["target"], mount.get("read_only", False)) for mount in volumes],
            expected,
        )
        source_model = compose_bind_guard._validate_compose_source(
            (PROJECT_ROOT / "compose.yaml").read_bytes()
        )
        source_volumes = source_model["services"]["audiobookshelf"]["volumes"]
        self.assertEqual(
            {
                mount["target"]: (
                    mount["source"],
                    mount.get("read_only", "false") == "true",
                    mount.get("bind", {}).get("create_host_path"),
                )
                for mount in source_volumes
            },
            {
                "/config": ("${CONFIG_PATH:?set by compose.fixture.env}", False, "false"),
                "/metadata": ("${METADATA_PATH:?set by compose.fixture.env}", False, "false"),
                "/audiobooks": ("${AUDIOBOOKS_PATH:?set by compose.fixture.env}", False, "false"),
                "/podcasts": ("${PODCASTS_PATH:?set by compose.fixture.env}", False, "false"),
                "/archives/audiobooks": ("${AUDIOBOOK_ARCHIVE_PATH:?set by compose.fixture.env}", True, "false"),
                "/archives/podcasts": ("${PODCAST_ARCHIVE_PATH:?set by compose.fixture.env}", True, "false"),
            },
        )
        self.assertTrue(all(
            mount.get("bind", {}).get("create_host_path") is False
            for mount in volumes
        ))
        self.assertEqual(validate_model("audiobookshelf", model, load_contract()), [])

        for target in ("/archives/audiobooks", "/archives/podcasts"):
            with self.subTest(target=target, failure="missing"):
                changed = deepcopy(model)
                changed["services"]["audiobookshelf"]["volumes"] = [
                    mount for mount in volumes if mount["target"] != target
                ]
                self.assertTrue(validate_model("audiobookshelf", changed, load_contract()))
            with self.subTest(target=target, failure="writable"):
                changed = deepcopy(model)
                next(mount for mount in changed["services"]["audiobookshelf"]["volumes"] if mount["target"] == target)["read_only"] = False
                self.assertTrue(validate_model("audiobookshelf", changed, load_contract()))
            with self.subTest(target=target, failure="auto-create"):
                changed = deepcopy(model)
                next(mount for mount in changed["services"]["audiobookshelf"]["volumes"] if mount["target"] == target)["bind"] = {"create_host_path": True}
                self.assertTrue(validate_model("audiobookshelf", changed, load_contract()))
            with self.subTest(target=target, failure="wrong-source"):
                changed = deepcopy(model)
                next(mount for mount in changed["services"]["audiobookshelf"]["volumes"] if mount["target"] == target)["source"] = "/srv/wildstone/media/wrong-library"
                changed_bytes = (json.dumps(changed, sort_keys=True, separators=(",", ":")) + "\n").encode()
                with tempfile.TemporaryDirectory() as temporary:
                    project = Path(temporary) / "projects/audiobookshelf"
                    project.mkdir(parents=True)
                    for item in rendered.inventory:
                        content = changed_bytes if item.path == "compose.rendered.json" else item.content
                        (project / item.path).write_bytes(content)
                    with self.assertRaisesRegex(ValidationError, "catalog bind must use exact source and target"):
                        ProjectMetadata.from_json(
                            rendered.file_bytes("project.metadata.json"),
                            project,
                            {HOST_ID: ("audiobookshelf",)},
                        )

    def test_metadata_schema_refuses_every_noncanonical_bind_shape_with_fixed_error(self):
        _entry, rendered = render_project()
        baseline = json.loads(rendered.file_bytes("compose.rendered.json"))
        mutations = {
            "wrong-bind-type": lambda volumes, mount: mount.update(bind=[]),
            "volume": lambda volumes, mount: mount.update(type="volume"),
            "short-syntax": lambda volumes, mount: volumes.__setitem__(volumes.index(mount), f"{mount['source']}:{mount['target']}"),
            "duplicate": lambda volumes, mount: volumes.append(deepcopy(mount)),
        }
        for name, mutate in mutations.items():
            with self.subTest(name=name), tempfile.TemporaryDirectory() as temporary:
                model = deepcopy(baseline)
                volumes = model["services"]["audiobookshelf"]["volumes"]
                mount = next(item for item in volumes if item["target"] == "/config")
                mutate(volumes, mount)
                changed_bytes = (
                    json.dumps(model, sort_keys=True, separators=(",", ":")) + "\n"
                ).encode()
                project = Path(temporary) / "projects/audiobookshelf"
                project.mkdir(parents=True)
                for item in rendered.inventory:
                    content = changed_bytes if item.path == "compose.rendered.json" else item.content
                    (project / item.path).write_bytes(content)
                with self.assertRaisesRegex(
                    ValidationError, "catalog bind must use exact source and target",
                ):
                    ProjectMetadata.from_json(
                        rendered.file_bytes("project.metadata.json"),
                        project,
                        {HOST_ID: ("audiobookshelf",)},
                    )

    def test_each_bind_semantic_sabotage_is_refused_without_lexical_bypass(self):
        entry, _rendered = render_project()
        inventory = source_inventory()
        compose = next(item for item in inventory if item.path == "compose.yaml")
        model_item = next(item for item in inventory if item.path == "compose.rendered.json")
        targets = ("/config", "/metadata", "/audiobooks", "/podcasts", "/archives/audiobooks", "/archives/podcasts")

        for target in targets:
            marker = f"        target: {target}\n"
            for mutation in ("missing", "true"):
                with self.subTest(layer="source", target=target, mutation=mutation):
                    text = compose.content.decode("utf-8")
                    marker_end = text.index(marker) + len(marker)
                    bind = "        bind:\n          create_host_path: false\n"
                    mount_end = text.find("      - type:", marker_end)
                    if mount_end < 0:
                        mount_end = len(text)
                    start = text.index(bind, marker_end, mount_end)
                    replacement = "" if mutation == "missing" else "        bind:\n          create_host_path: true\n"
                    replacement += "        # create_host_path: false comment padding is not authority\n"
                    changed_compose = text[:start] + replacement + text[start + len(bind):]
                    changed = tuple(
                        RenderedFile(item.path, item.executable, changed_compose.encode())
                        if item.path == "compose.yaml" else item
                        for item in inventory
                    )
                    changed_entry = replace(entry, catalog_project_digest=digest_inventory(changed))
                    with self.assertRaisesRegex(
                        ValidationError,
                        "catalog bind must use exact source and target",
                    ):
                        render_catalog_project(
                            changed_entry,
                            render_bindings(),
                            PROJECT_ROOT,
                            source_loader=lambda _root, _entry, items=changed: items,
                        )

                with self.subTest(layer="normalized", target=target, mutation=mutation):
                    model = json.loads(model_item.content)
                    mount = next(
                        volume
                        for volume in model["services"]["audiobookshelf"]["volumes"]
                        if volume["target"] == target
                    )
                    if mutation == "missing":
                        mount.pop("bind", None)
                    else:
                        mount["bind"] = {"create_host_path": True}
                    violations = validate_model("audiobookshelf", model, load_contract())
                    self.assertEqual(len(violations), 1)
                    self.assertIn(
                        f"contract {'media' if target.startswith('/archives/') else 'persistence'} target {target} requires one exact fail-closed bind",
                        violations[0].reason,
                    )
                    changed_model = (json.dumps(model, sort_keys=True, separators=(",", ":")) + "\n").encode()
                    changed = tuple(
                        RenderedFile(item.path, item.executable, changed_model)
                        if item.path == "compose.rendered.json" else item
                        for item in inventory
                    )
                    changed_entry = replace(entry, catalog_project_digest=digest_inventory(changed))
                    with self.assertRaisesRegex(
                        ValidationError,
                        "catalog bind must use exact source and target",
                    ):
                        render_catalog_project(
                            changed_entry,
                            render_bindings(),
                            PROJECT_ROOT,
                            source_loader=lambda _root, _entry, items=changed: items,
                        )

    def test_metadata_route_homarr_backup_and_recovery_are_exact(self):
        entry, rendered = render_project()
        metadata = json.loads(rendered.file_bytes("project.metadata.json"))
        self.assertEqual(metadata["service_id"], SERVICE_ID)
        self.assertEqual(metadata["designated_host"], HOST_ID)
        self.assertEqual(metadata["desired_configuration_sha256"], rendered.desired_configuration_sha256)
        self.assertEqual(metadata["schema_version"], 3)
        self.assertEqual(metadata["catalog"], {"id": "audiobookshelf", "version": "3", "digest": entry.catalog_project_digest})
        self.assertEqual(metadata["routes"], [{
            "hostname": "audiobooks.wildstone.home.arpa",
            "target_service": "audiobookshelf",
            "target_port": 80,
            "visibility": "household",
            "homarr": {"label": "Audiobooks", "visibility": "household"},
        }])
        self.assertEqual(metadata["persistent_storage"], [
            {"id": "config", "kind": "bind", "role": "application-state", "source": "/srv/wildstone/apps/audiobookshelf/config", "target": "/config", "create_host_path": False, "continuity": "backup-restore"},
            {"id": "metadata", "kind": "bind", "role": "application-state", "source": "/srv/wildstone/apps/audiobookshelf/metadata", "target": "/metadata", "create_host_path": False, "continuity": "backup-restore"},
            {"id": "audiobooks", "kind": "bind", "role": "bulk-media", "source": "/srv/wildstone/apps/audiobookshelf/audiobooks", "target": "/audiobooks", "create_host_path": False, "continuity": "backup-restore"},
            {"id": "podcasts", "kind": "bind", "role": "bulk-media", "source": "/srv/wildstone/apps/audiobookshelf/podcasts", "target": "/podcasts", "create_host_path": False, "continuity": "backup-restore"},
        ])
        self.assertEqual(metadata["required_mounts"], [
            {"id": "audiobook-archive", "source": "/srv/wildstone/media/audiobooks", "target": "/archives/audiobooks", "read_only": True, "create_host_path": False},
            {"id": "podcast-archive", "source": "/srv/wildstone/media/podcasts", "target": "/archives/podcasts", "read_only": True, "create_host_path": False},
        ])
        self.assertEqual(metadata["secret_references"], [])
        self.assertEqual(metadata["health_checks"], [{"service": "audiobookshelf", "kind": "compose-health"}])
        self.assertEqual(metadata["backup"], {"consistency": "stop", "encryption": "required", "retention": "operator-policy"})
        self.assertEqual(metadata["recovery"], {"prerequisites": ["configuration", "secret-custody", "application-data"], "restore_order": ["audiobooks", "podcasts", "config", "metadata"], "single_writer": True})
        self.assertIsNone(metadata["evidence"]["latest_restore_evidence"])

        with tempfile.TemporaryDirectory() as temporary:
            project = Path(temporary) / "projects/audiobookshelf"
            project.mkdir(parents=True)
            for item in rendered.inventory:
                (project / item.path).write_bytes(item.content)
            parsed = ProjectMetadata.from_json(
                rendered.file_bytes("project.metadata.json"), project, {HOST_ID: ("audiobookshelf",)}
            )
        self.assertEqual(parsed.project_name, "audiobookshelf")

    def test_hardening_is_runtime_qualified_with_measured_limits(self):
        _, rendered = render_project()
        service = json.loads(rendered.file_bytes("compose.rendered.json"))["services"]["audiobookshelf"]
        self.assertEqual(service["security_opt"], ["no-new-privileges:true"])
        self.assertEqual(service["cap_drop"], ["ALL"])
        self.assertTrue(service["read_only"])
        self.assertEqual(service["tmpfs"], ["/tmp:size=64m,mode=1777"])
        self.assertEqual(service["user"], "1000:1000")
        self.assertEqual(service["mem_limit"], "1073741824")
        self.assertEqual(service["cpus"], 1)
        self.assertEqual(service["pids_limit"], 512)
        readme = (PROJECT_ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("passed the isolated real-container gate", readme)
        self.assertIn("below 100 MiB", readme)
        self.assertIn("A household-host physical reboot remains deployment-time evidence", readme)

    def test_normalized_resource_limits_accept_only_exact_bounded_shapes(self):
        baseline = json.loads((PROJECT_ROOT / "compose.rendered.json").read_bytes())
        service = baseline["services"]["audiobookshelf"]
        service["mem_limit"] = "1073741824"
        service["cpus"] = 1
        canonical = (json.dumps(baseline, sort_keys=True, separators=(",", ":")) + "\n").encode()
        self.assertEqual(_validate_normalized_compose(canonical)["audiobookshelf"], IMAGE)

        hostile = {
            "memory-over-budget": ("mem_limit", "2g"),
            "memory-numeric": ("mem_limit", 1073741824),
            "memory-command": ("mem_limit", "${LIMIT}"),
            "cpu-over-budget": ("cpus", 2),
            "cpu-string": ("cpus", "1.0"),
            "cpu-boolean": ("cpus", True),
        }
        for name, (field, value) in hostile.items():
            with self.subTest(name=name):
                changed = deepcopy(baseline)
                changed["services"]["audiobookshelf"][field] = value
                changed_bytes = (json.dumps(changed, sort_keys=True, separators=(",", ":")) + "\n").encode()
                with self.assertRaisesRegex(ValidationError, "^invalid normalized Compose resource limits$"):
                    _validate_normalized_compose(changed_bytes)

    def test_render_is_offline_and_provenance_classifies_managed(self):
        denied = AssertionError("network or ambient subprocess access attempted")
        with (
            patch("socket.socket", side_effect=denied),
            patch.object(urllib.request, "urlopen", side_effect=denied),
            patch.object(subprocess, "run", side_effect=denied),
        ):
            entry, rendered = render_project()
        metadata = json.loads(rendered.file_bytes("project.metadata.json"))
        digest = rendered.desired_configuration_sha256
        state = classify_state(StateInput(
            head_present=True,
            head_valid=True,
            candidate_differs=False,
            catalog_provenance=CatalogProvenance("audiobookshelf", "3", entry.catalog_project_digest),
            catalog_resolves=True,
            metadata_digest=digest,
            head_digest=digest,
            catalog_desired_digest=digest,
        ))
        self.assertEqual(state, StateResult.MANAGED)
        self.assertNotIn("http://", (PROJECT_ROOT / "compose.fixture.env").read_text(encoding="utf-8"))
        self.assertEqual(metadata["catalog"]["digest"], rendered.catalog_project_digest)

    def test_readme_preserves_direct_compose_homarr_and_external_podcast_boundaries(self):
        readme = (PROJECT_ROOT / "README.md").read_text(encoding="utf-8")
        required = (
            "v2.38.0",
            "1430c9fc642d586ff91c8d4cbed20aab2c47e473",
            "in-app podcast downloading is supported",
            "in-app backup excludes uploaded audiobooks and downloaded podcasts",
            "all four writable roots",
            "--host-id host_0123456789abcdef0123456789abcdef",
            "config/.wildstone-audiobookshelf.env",
            "config/.wildstone-audiobookshelf-homarr.json",
            "Restoring the `config` root preserves",
            "docker compose --env-file",
            "neither is optional",
            "supported API",
            "never places it in argv, environment, output, or the receipt",
            "manual-recovery message",
            "without any unpublished board-read API",
            "No Homarr database access or full-board PUT is used",
            "board.getItems",
            "exact `boardId` and `itemId`",
            "synthetic-fixture qualification only",
            "v2.15.0",
            "1.1.0",
            "No Caddy reconciler",
            "issue #376",
            "catalog project version, image pin, and project digest",
        )
        for phrase in required:
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, readme)
        all_source = "\n".join(path.read_text(encoding="utf-8") for path in PROJECT_ROOT.iterdir() if path.is_file())
        self.assertNotIn("sqlite3 ", all_source.lower())
        self.assertNotIn("homarr.db", all_source.lower())
        self.assertIn("/api/trpc/board.getItems?input=", all_source)
        self.assertNotIn("/api/trpc/board.save", all_source)
        self.assertNotIn('"PUT"', all_source)


if __name__ == "__main__":
    unittest.main()
