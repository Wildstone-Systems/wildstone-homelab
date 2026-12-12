import json
import os
import subprocess
import tempfile
import unittest
import urllib.request
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

from catalog.render import RenderBindings, render_catalog_project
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


def load_contract():
    return json.loads((PROJECT_ROOT / "compose.contract.json").read_text(encoding="utf-8"))


def load_catalog():
    return BundledCatalog.from_json(CATALOG_PATH.read_bytes(), CATALOG_ROOT)


def render_project():
    catalog = load_catalog()
    entry = next(project for project in catalog.projects if project.catalog_project_id == "audiobookshelf")
    return entry, render_catalog_project(entry, RenderBindings(SERVICE_ID, HOST_ID), PROJECT_ROOT)


class AudiobookshelfCatalogTests(unittest.TestCase):
    def test_bundled_catalog_v2_contains_the_complete_project_inventory(self):
        self.assertTrue(PROJECT_ROOT.is_dir(), "Audiobookshelf bundled project is missing")
        expected = {
            "README.md",
            "compose.contract.json",
            "compose.fixture.env",
            "compose.rendered.json",
            "compose.yaml",
            "project.metadata.json",
        }
        self.assertEqual({path.name for path in PROJECT_ROOT.iterdir() if path.is_file()}, expected)
        catalog = load_catalog()
        self.assertEqual(catalog.catalog_version, "2")
        self.assertEqual(len(catalog.projects), 1)
        self.assertEqual(catalog.projects[0].catalog_project_id, "audiobookshelf")
        self.assertEqual(catalog.projects[0].catalog_project_version, "1")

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
        self.assertEqual(service["expose"], ["80"])
        self.assertNotIn("ports", service)
        self.assertEqual(service["networks"]["wildstone-routing"]["aliases"], ["audiobookshelf"])
        self.assertEqual(model["networks"]["wildstone-routing"], {"external": True, "ipam": {}, "name": "wildstone-routing"})
        self.assertEqual(service["healthcheck"]["test"], ["CMD-SHELL", "wget -q --spider http://127.0.0.1/healthcheck || exit 1"])

    def test_four_binds_are_fail_closed_and_media_is_read_only(self):
        _, rendered = render_project()
        model = json.loads(rendered.file_bytes("compose.rendered.json"))
        volumes = model["services"]["audiobookshelf"]["volumes"]
        expected = [
            ("/srv/wildstone/apps/audiobookshelf/config", "/config", False),
            ("/srv/wildstone/apps/audiobookshelf/metadata", "/metadata", False),
            ("/srv/wildstone/media/audiobooks", "/audiobooks", True),
            ("/srv/wildstone/media/podcasts", "/podcasts", True),
        ]
        self.assertEqual(
            [(mount["source"], mount["target"], mount.get("read_only", False)) for mount in volumes],
            expected,
        )
        source = (PROJECT_ROOT / "compose.yaml").read_text(encoding="utf-8")
        self.assertEqual(source.count("create_host_path: false"), 4)
        self.assertEqual(validate_model("audiobookshelf", model, load_contract()), [])

        for target in ("/audiobooks", "/podcasts"):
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
                    with self.assertRaisesRegex(ValidationError, "required mounts must exactly cover"):
                        ProjectMetadata.from_json(
                            rendered.file_bytes("project.metadata.json"),
                            project,
                            {HOST_ID: ("audiobookshelf",)},
                        )

    def test_metadata_route_homarr_backup_and_recovery_are_exact(self):
        entry, rendered = render_project()
        metadata = json.loads(rendered.file_bytes("project.metadata.json"))
        self.assertEqual(metadata["service_id"], SERVICE_ID)
        self.assertEqual(metadata["designated_host"], HOST_ID)
        self.assertEqual(metadata["desired_configuration_sha256"], rendered.desired_configuration_sha256)
        self.assertEqual(metadata["catalog"], {"id": "audiobookshelf", "version": "1", "digest": entry.catalog_project_digest})
        self.assertEqual(metadata["routes"], [{
            "hostname": "audiobooks.wildstone.home.arpa",
            "target_service": "audiobookshelf",
            "target_port": 80,
            "visibility": "household",
            "homarr": {"label": "Audiobooks", "visibility": "household"},
        }])
        self.assertEqual(metadata["persistent_storage"], [
            {"id": "config", "kind": "bind", "source": "/srv/wildstone/apps/audiobookshelf/config", "target": "/config"},
            {"id": "metadata", "kind": "bind", "source": "/srv/wildstone/apps/audiobookshelf/metadata", "target": "/metadata"},
        ])
        self.assertEqual(metadata["required_mounts"], [
            {"source": "/srv/wildstone/media/audiobooks", "target": "/audiobooks", "read_only": True, "create_host_path": False},
            {"source": "/srv/wildstone/media/podcasts", "target": "/podcasts", "read_only": True, "create_host_path": False},
        ])
        self.assertEqual(metadata["secret_references"], [])
        self.assertEqual(metadata["health_checks"], [{"service": "audiobookshelf", "kind": "compose-health"}])
        self.assertEqual(metadata["backup"], {"consistency": "stop", "encryption": "required", "retention": "operator-policy", "artifacts": ["config", "metadata"]})
        self.assertEqual(metadata["recovery"], {"prerequisites": ["configuration", "secret-custody", "application-data"], "restore_order": ["config", "metadata"], "single_writer": True})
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

    def test_hardening_is_declared_pending_real_image_qualification(self):
        _, rendered = render_project()
        service = json.loads(rendered.file_bytes("compose.rendered.json"))["services"]["audiobookshelf"]
        self.assertEqual(service["security_opt"], ["no-new-privileges:true"])
        self.assertEqual(service["cap_drop"], ["ALL"])
        self.assertTrue(service["read_only"])
        self.assertEqual(service["tmpfs"], ["/tmp:size=64m,mode=1777"])
        self.assertEqual(service["user"], "1000:1000")
        self.assertNotIn("mem_limit", service)
        self.assertNotIn("cpus", service)
        self.assertEqual(service["pids_limit"], 512)
        readme = (PROJECT_ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("pending real-image qualification", readme)
        self.assertIn("Real-container smoke is the acceptance gate", readme)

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
            catalog_provenance=CatalogProvenance("audiobookshelf", "1", entry.catalog_project_digest),
            catalog_resolves=True,
            metadata_digest=digest,
            head_digest=digest,
            catalog_desired_digest=digest,
        ))
        self.assertEqual(state, StateResult.MANAGED)
        self.assertNotIn("http://", (PROJECT_ROOT / "compose.fixture.env").read_text(encoding="utf-8"))
        self.assertEqual(metadata["catalog"]["digest"], rendered.catalog_project_digest)

    def test_readme_preserves_manual_homarr_and_external_podcast_boundaries(self):
        readme = (PROJECT_ROOT / "README.md").read_text(encoding="utf-8")
        required = (
            "v2.38.0",
            "1430c9fc642d586ff91c8d4cbed20aab2c47e473",
            "podcast downloading is intentionally unsupported",
            "conflict-preserving manual Homarr onboarding",
            "Do not edit Homarr's database",
            "No Homarr import or reconciler",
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


if __name__ == "__main__":
    unittest.main()
