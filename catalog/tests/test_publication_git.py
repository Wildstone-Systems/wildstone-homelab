from __future__ import annotations

import fcntl
import hashlib
import os
import unittest
from unittest import mock
import json
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path

from catalog.publication import (
    ActionIntent, CatalogResetSource, CustodyAction, GitResetSource, Publication,
    PrivateDiffEvidence, PublicationError, PublicationRecoveryRequired, RecoveryRequest,
    ResetRequest,
)
from catalog import publication as publication_module
from catalog.render import RenderBindings, canonical_project_digest, render_catalog_project
from catalog.schema import CatalogProject, CatalogReference, OperationBudget, OperationLimits
from catalog.tests.test_render import catalog_entry
from catalog.tests import test_publication as publication_tests


class PublicationGitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fixture = publication_tests.PublicationPrepareTests(
            "test_prepare_custom_project_is_read_only"
        )
        self.fixture.setUp()

    def tearDown(self) -> None:
        self.fixture.tearDown()

    def _adoption_evidence(self, request, old_source: str, new_source: str):
        path = self.fixture.root / ("adoption-" + old_source.split(":")[0] + ".json")
        raw = (json.dumps({
            "schema_version": 1, "format": "wildstone-adoption-diff-v1",
            "project": request.project_name, "service_id": request.service_id,
            "host": request.observing_host, "old_source": old_source,
            "new_source": new_source, "changes": ["reviewed provenance transition"],
        }, sort_keys=True, separators=(",", ":")) + "\n").encode()
        path.write_bytes(raw); path.chmod(0o600)
        info = path.stat(follow_symlinks=False)
        identity = (
            info.st_dev, info.st_ino, info.st_mode, info.st_nlink, info.st_size,
            info.st_mtime_ns, info.st_ctime_ns,
        )
        return PrivateDiffEvidence(path, hashlib.sha256(raw).hexdigest(), identity)

    def _recovery_request(self, request) -> RecoveryRequest:
        known_hosts = self.fixture.root / "known-hosts.recovery.json"
        known_hosts.write_text(json.dumps({
            "schema_version": 1,
            "hosts": {key: list(value) for key, value in request.known_hosts.items()},
        }, sort_keys=True) + "\n")
        known_hosts.chmod(0o600)
        return RecoveryRequest(
            repository_root=request.repository_root, catalog_path=request.catalog_path,
            catalog_source_root=request.catalog_source_root, known_hosts_path=known_hosts,
            observing_host=request.observing_host, project_name=request.project_name,
            transaction_root=request.transaction_root,
        )

    def _managed_request(self, service_id=publication_tests.SERVICE_ID):
        entry = catalog_entry()
        catalog_root = self.fixture.root / "generic-catalog"
        template = catalog_root / entry.template_root
        template.mkdir(parents=True)
        fixture_template = publication_tests.Path(__file__).resolve().parents[1] / "fixtures/valid/render-project"
        for source in fixture_template.iterdir():
            shutil.copyfile(source, template / source.name)
            (template / source.name).chmod(0o640)
        compose_path = template / "compose.yaml"
        compose_path.write_text(
            compose_path.read_text().replace(
                "${STATE_PATH:?set by compose.fixture.env}",
                "/srv/wildstone/apps/render-project/config",
            ).replace(
                "${MEDIA_PATH:?set by compose.fixture.env}", "/srv/fixture-media",
            )
        )
        entry = replace(entry, catalog_project_digest=canonical_project_digest(
            (path.name, False, path.read_bytes())
            for path in sorted(template.iterdir()) if path.is_file()
        ))
        catalog_path = catalog_root / "catalog.json"
        catalog_path.write_text(json.dumps({
            "schema_version": 1, "catalog_id": "generic-catalog", "catalog_version": "1",
            "projects": [{
                "catalog_project_id": entry.catalog_project_id,
                "catalog_project_version": entry.catalog_project_version,
                "catalog_project_digest": entry.catalog_project_digest,
                "template_root": entry.template_root,
                "metadata_template": entry.metadata_template,
            }],
        }, sort_keys=True, separators=(",", ":")) + "\n")
        catalog_path.chmod(0o600)
        shutil.rmtree(self.fixture.source)
        self.fixture.source.mkdir()
        rendered = render_catalog_project(
            entry, RenderBindings(service_id, publication_tests.HOST_ID), template,
        )
        for item in rendered.inventory:
            path = self.fixture.source / item.path
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(item.content)
            path.chmod(0o640)
        self.fixture.allowlist.write_text("".join(
            item.path + "\n" for item in rendered.inventory
            if item.path != "compose.fixture.env"
        ))
        self.fixture.allowlist.chmod(0o600)
        return self.fixture._request(
            project_name="render-project",
            service_id=service_id,
            known_hosts={publication_tests.HOST_ID: ("render-project",)},
            catalog_ref=CatalogReference(entry.catalog_project_id, entry.catalog_project_version, entry.catalog_project_digest),
            catalog_path=catalog_path,
            catalog_source_root=catalog_root,
        )

    def _v3_managed_request(self, *, timezone="UTC", strict_external=False):
        bundled_root = Path(__file__).resolve().parents[1] / "bundled"
        catalog_root = self.fixture.root / "v3-catalog"
        if catalog_root.exists():
            shutil.rmtree(catalog_root)
        shutil.copytree(bundled_root, catalog_root)
        catalog = json.loads((catalog_root / "catalog-v1.json").read_text())
        catalog_item = catalog["projects"][0]
        if strict_external:
            template_root = catalog_root / catalog_item["template_root"]
            metadata_path = template_root / catalog_item["metadata_template"]
            metadata = json.loads(metadata_path.read_text())
            policy = next(
                item for item in metadata["installation"]["bindings"]
                if item["id"] == "audiobook-archive"
            )
            policy.update(
                expected_mount_source="/dev/mapper/reviewed-audiobooks",
                allowed_filesystems=["ext4", "xfs"],
                minimum_free_bytes=1073741824,
            )
            metadata_path.write_text(
                json.dumps(metadata, sort_keys=True, separators=(",", ":")) + "\n"
            )
            catalog_item["catalog_project_digest"] = canonical_project_digest(
                (
                    path.relative_to(template_root).as_posix(),
                    bool(path.stat().st_mode & 0o111),
                    path.read_bytes(),
                )
                for path in sorted(template_root.rglob("*")) if path.is_file()
            )
            (catalog_root / "catalog-v1.json").write_text(
                json.dumps(catalog, sort_keys=True, separators=(",", ":")) + "\n"
            )
        entry = CatalogProject(
            catalog_item["catalog_project_id"], catalog_item["catalog_project_version"],
            catalog_item["catalog_project_digest"], catalog_item["template_root"],
            catalog_item["metadata_template"],
        )
        template = catalog_root / entry.template_root
        selections = (
            ("config", "/srv/selected/audiobookshelf/config"),
            ("metadata", "/srv/selected/audiobookshelf/metadata"),
            ("audiobooks", "/srv/selected/audiobookshelf/audiobooks"),
            ("podcasts", "/srv/selected/audiobookshelf/podcasts"),
            ("audiobook-archive", "/mnt/selected/audiobooks"),
            ("podcast-archive", "/mnt/selected/podcasts"),
        )
        rendered = render_catalog_project(
            entry,
            RenderBindings(
                publication_tests.SERVICE_ID, publication_tests.HOST_ID,
                selections, timezone,
            ),
            template,
        )
        shutil.rmtree(self.fixture.source)
        self.fixture.source.mkdir()
        for item in rendered.inventory:
            path = self.fixture.source / item.path
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(item.content)
            path.chmod(0o640)
        self.fixture.allowlist.write_text("".join(
            item.path + "\n" for item in rendered.inventory
            if item.path != "compose.fixture.env"
        ))
        self.fixture.allowlist.chmod(0o600)
        request = self.fixture._request(
            project_name="audiobookshelf",
            known_hosts={publication_tests.HOST_ID: ("audiobookshelf",)},
            catalog_ref=CatalogReference(
                entry.catalog_project_id, entry.catalog_project_version,
                entry.catalog_project_digest,
            ),
            catalog_path=catalog_root / "catalog-v1.json",
            catalog_source_root=catalog_root,
        )
        return request, rendered

    def test_v3_fresh_nondefault_bindings_publish_as_managed(self) -> None:
        request, rendered = self._v3_managed_request()
        publisher = Publication()

        plan = publisher.prepare(request)
        result = publisher.publish(plan)

        self.assertEqual(plan.expected_state, "managed")
        self.assertEqual(result.state, "managed")
        self.assertEqual(plan.desired_configuration_sha256, rendered.desired_configuration_sha256)

    def test_v3_existing_nondefault_bindings_remain_managed(self) -> None:
        request, _rendered = self._v3_managed_request()
        publisher = Publication()
        publisher.publish(publisher.prepare(request))

        plan = publisher.prepare(request)

        self.assertEqual(plan.expected_state, "managed")

    def test_v3_existing_candidate_cannot_weaken_owned_identity_or_mode(self) -> None:
        request, _rendered = self._v3_managed_request()
        publisher = Publication()
        publisher.publish(publisher.prepare(request))
        path = self.fixture.source / "project.metadata.json"
        metadata = json.loads(path.read_text())
        policy = next(
            item for item in metadata["installation"]["bindings"]
            if item["id"] == "config"
        )
        policy.update(uid=0, gid=0, mode="0777")
        path.write_text(json.dumps(metadata, sort_keys=True, separators=(",", ":")) + "\n")
        path.chmod(0o640)

        with self.assertRaises(PublicationError):
            publisher.prepare(request)

    def test_v3_existing_candidate_cannot_weaken_external_mount_evidence(self) -> None:
        request, _rendered = self._v3_managed_request(strict_external=True)
        publisher = Publication()
        publisher.publish(publisher.prepare(request))
        path = self.fixture.source / "project.metadata.json"
        metadata = json.loads(path.read_text())
        policy = next(
            item for item in metadata["installation"]["bindings"]
            if item["id"] == "audiobook-archive"
        )
        policy.update(
            mountpoint_required=False,
            expected_mount_source=None,
            allowed_filesystems=[],
            minimum_free_bytes=None,
        )
        path.write_text(json.dumps(metadata, sort_keys=True, separators=(",", ":")) + "\n")
        path.chmod(0o640)

        with self.assertRaises(PublicationError):
            publisher.prepare(request)

    def test_v3_catalog_reset_preserves_nondefault_bindings(self) -> None:
        request, rendered = self._v3_managed_request()
        publisher = Publication()
        publisher.publish(publisher.prepare(request))
        settings = self.fixture.source / "settings.json"
        settings.write_text('{"feature":"modified"}\n')
        settings.chmod(0o640)
        with self.fixture.allowlist.open("a") as stream:
            stream.write("settings.json\n")
        self.fixture.allowlist.chmod(0o600)
        self._refresh_source_desired(include_catalog_fixture=True)
        self.assertEqual("modified", publisher.publish(publisher.prepare(request)).state)

        private = self.fixture.root / "private-v3-catalog-diffs"
        private.mkdir(mode=0o700)
        reference = request.catalog_ref
        source_text = "catalog:" + ":".join(
            (reference.id, reference.version, reference.digest)
        )
        action = publisher.prepare_reset(ActionIntent(
            CustodyAction.RESET, request.project_name, request.service_id,
            request.observing_host, source_text,
        ), ResetRequest(
            project_name=request.project_name, service_id=request.service_id,
            observing_host=request.observing_host, known_hosts=request.known_hosts,
            source=CatalogResetSource(reference), catalog_path=request.catalog_path,
            catalog_source_root=request.catalog_source_root,
            repository_root=request.repository_root,
            transaction_root=request.transaction_root,
            private_diff_root=private,
            prohibited_roots=(self.fixture.application_data,),
        ))

        result = publisher.publish_action(action)

        self.assertEqual("managed", result.state)
        destination = self.fixture.repo / "projects" / request.project_name
        self.assertEqual(
            json.loads(rendered.file_bytes("project.metadata.json")),
            json.loads((destination / "project.metadata.json").read_bytes()),
        )
        self.assertEqual(
            json.loads(rendered.file_bytes("compose.rendered.json")),
            json.loads((destination / "compose.rendered.json").read_bytes()),
        )

    def test_v3_candidate_metadata_model_and_timezone_disagreement_refuses(self) -> None:
        mutations = ("metadata", "model", "timezone")
        for mutation in mutations:
            with self.subTest(mutation=mutation):
                request, _rendered = self._v3_managed_request()
                if mutation == "metadata":
                    path = self.fixture.source / "project.metadata.json"
                    value = json.loads(path.read_text())
                    value["persistent_storage"][0]["source"] = "/srv/disagrees/config"
                    path.write_text(json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n")
                elif mutation == "model":
                    path = self.fixture.source / "compose.rendered.json"
                    value = json.loads(path.read_text())
                    value["services"]["audiobookshelf"]["volumes"][0]["source"] = "/srv/disagrees/config"
                    path.write_text(json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n")
                else:
                    path = self.fixture.source / "compose.fixture.env"
                    path.write_text(path.read_text().replace("TZ=UTC", "TZ=America/Chicago"))
                path.chmod(0o640)
                with self.assertRaises(PublicationError):
                    Publication().prepare(request)

    def test_v3_incomplete_candidate_inventory_refuses(self) -> None:
        request, _rendered = self._v3_managed_request()
        (self.fixture.source / "compose.rendered.json").unlink()
        with self.assertRaises(PublicationError):
            Publication().prepare(request)

    def _prepare_existing_update(self):
        destination = self.fixture.repo / "projects" / "custom-app"
        shutil.copytree(self.fixture.source, destination)
        self.fixture._git("add", "--", "projects/custom-app")
        self.fixture._git("commit", "-q", "-m", "existing project")
        old_files = {
            path.relative_to(destination).as_posix(): path.read_bytes()
            for path in destination.rglob("*") if path.is_file()
        }
        settings = self.fixture.source / "settings.json"
        settings.write_text('{"feature":"new"}\n')
        settings.chmod(0o640)
        with self.fixture.allowlist.open("a") as stream:
            stream.write("settings.json\n")
        self.fixture.allowlist.chmod(0o600)
        metadata_path = self.fixture.source / "project.metadata.json"
        metadata = json.loads(metadata_path.read_text())
        definitions = [
            (path.name, False, path.read_bytes())
            for path in sorted(self.fixture.source.iterdir())
            if path.is_file() and path.name != "project.metadata.json"
        ]
        metadata["desired_configuration_sha256"] = canonical_project_digest(definitions)
        metadata_path.write_text(
            json.dumps(metadata, sort_keys=True, separators=(",", ":")) + "\n"
        )
        metadata_path.chmod(0o640)
        plan = Publication().prepare(self.fixture._request())
        return plan, destination, old_files

    def _refresh_source_desired(self, *, include_catalog_fixture: bool = False) -> None:
        metadata_path = self.fixture.source / "project.metadata.json"
        metadata = json.loads(metadata_path.read_text())
        included = {
            line for line in self.fixture.allowlist.read_text().splitlines()
            if line and line != "project.metadata.json"
        }
        metadata["desired_configuration_sha256"] = canonical_project_digest(
            (
                path.relative_to(self.fixture.source).as_posix(), False, path.read_bytes()
            )
            for path in sorted(self.fixture.source.rglob("*"))
            if path.is_file() and (
                path.relative_to(self.fixture.source).as_posix() in included
                or include_catalog_fixture
                and path.relative_to(self.fixture.source).as_posix() == "compose.fixture.env"
            )
        )
        metadata_path.write_text(
            json.dumps(metadata, sort_keys=True, separators=(",", ":")) + "\n"
        )
        metadata_path.chmod(0o640)

    def _seed_unrelated_modified_project(self):
        custom_source = self.fixture.root / "saved-custom-source"
        shutil.copytree(self.fixture.source, custom_source)
        custom_allowlist = self.fixture.allowlist.read_bytes()
        request = self._managed_request("svc_11111111111111111111111111111111")
        publisher = Publication()
        self.assertEqual(
            "managed", publisher.publish(publisher.prepare(request)).state,
        )
        settings = self.fixture.source / "settings.json"
        settings.write_text('{"intentional":"local-derivative"}\n', encoding="utf-8")
        settings.chmod(0o640)
        with self.fixture.allowlist.open("a", encoding="utf-8") as stream:
            stream.write("settings.json\n")
        self.fixture.allowlist.chmod(0o600)
        self._refresh_source_desired(include_catalog_fixture=True)
        self.assertEqual(
            "modified", publisher.publish(publisher.prepare(request)).state,
        )
        return request, custom_source, custom_allowlist

    def _second_managed_request(self, catalog_request):
        name = "managed-target"
        service_id = "svc_22222222222222222222222222222222"
        template = catalog_request.catalog_source_root / "projects" / name
        fixture_template = Path(__file__).resolve().parents[1] / "fixtures/valid/render-project"
        shutil.copytree(fixture_template, template)
        for path in template.iterdir():
            if path.is_file():
                path.write_text(
                    path.read_text(encoding="utf-8").replace("render-project", name),
                    encoding="utf-8",
                )
                path.chmod(0o640)
        compose_path = template / "compose.yaml"
        compose_path.write_text(
            compose_path.read_text(encoding="utf-8").replace(
                "${STATE_PATH:?set by compose.fixture.env}",
                f"/srv/wildstone/apps/{name}/config",
            ).replace(
                "${MEDIA_PATH:?set by compose.fixture.env}", "/srv/fixture-media",
            ),
            encoding="utf-8",
        )
        entry = replace(
            catalog_entry(), catalog_project_id=name,
            template_root=f"projects/{name}",
            catalog_project_digest=canonical_project_digest(
                (path.name, False, path.read_bytes())
                for path in sorted(template.iterdir()) if path.is_file()
            ),
        )
        catalog = json.loads(catalog_request.catalog_path.read_text(encoding="utf-8"))
        catalog["projects"].append({
            "catalog_project_id": entry.catalog_project_id,
            "catalog_project_version": entry.catalog_project_version,
            "catalog_project_digest": entry.catalog_project_digest,
            "template_root": entry.template_root,
            "metadata_template": entry.metadata_template,
        })
        catalog_request.catalog_path.write_text(
            json.dumps(catalog, sort_keys=True, separators=(",", ":")) + "\n",
            encoding="utf-8",
        )
        shutil.rmtree(self.fixture.source)
        self.fixture.source.mkdir()
        rendered = render_catalog_project(
            entry, RenderBindings(service_id, publication_tests.HOST_ID), template,
        )
        for item in rendered.inventory:
            path = self.fixture.source / item.path
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(item.content)
            path.chmod(0o640)
        self.fixture.allowlist.write_text("".join(
            item.path + "\n" for item in rendered.inventory
            if item.path != "compose.fixture.env"
        ), encoding="utf-8")
        self.fixture.allowlist.chmod(0o600)
        return self.fixture._request(
            project_name=name, service_id=service_id,
            known_hosts={publication_tests.HOST_ID: ("render-project", name)},
            catalog_ref=CatalogReference(
                entry.catalog_project_id, entry.catalog_project_version,
                entry.catalog_project_digest,
            ),
            catalog_path=catalog_request.catalog_path,
            catalog_source_root=catalog_request.catalog_source_root,
        )

    def test_custom_publish_commits_only_canonical_project_and_reads_back(self) -> None:
        before = self.fixture._git("rev-parse", "HEAD").strip()
        plan = Publication().prepare(self.fixture._request())

        result = Publication().publish(plan)

        self.assertEqual(result.parent_commit, before)
        self.assertEqual(result.state, "custom")
        self.assertEqual(self.fixture._git("rev-list", "--parents", "-n", "1", "HEAD").split(), [result.commit, before])
        self.assertEqual(
            self.fixture._git("diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD").splitlines(),
            [
                "projects/custom-app/compose.rendered.json",
                "projects/custom-app/compose.yaml",
                "projects/custom-app/project.metadata.json",
            ],
        )
        self.assertEqual(
            self.fixture._git("show", "-s", "--format=%s", "HEAD").strip(),
            "catalog: publish custom-app",
        )
        self.assertEqual(self.fixture._git("status", "--porcelain=v1", "--ignored"), "")
        self.assertEqual(
            self.fixture._git("write-tree").strip(),
            self.fixture._git("show", "-s", "--format=%T", "HEAD").strip(),
        )
        self.assertEqual(list(self.fixture.transactions.iterdir()), [])
        self.assertEqual((self.fixture.application_data / "sentinel").read_text(), "unchanged\n")

    def test_custom_publication_ignores_unrelated_valid_modified_warning(self) -> None:
        managed, custom_source, custom_allowlist = self._seed_unrelated_modified_project()
        shutil.rmtree(self.fixture.source)
        shutil.copytree(custom_source, self.fixture.source)
        self.fixture.allowlist.write_bytes(custom_allowlist)
        self.fixture.allowlist.chmod(0o600)
        request = self.fixture._request(
            known_hosts={publication_tests.HOST_ID: ("custom-app", "render-project")},
            catalog_path=managed.catalog_path,
            catalog_source_root=managed.catalog_source_root,
        )

        publisher = Publication()
        result = publisher.publish(publisher.prepare(request))
        self.assertEqual("custom", result.state)
        self.assertEqual([], list(self.fixture.transactions.iterdir()))
        recovery = self._recovery_request(request)
        report, code = publication_module.ownership.build_report(
            self.fixture.repo, request.catalog_path,
            recovery.known_hosts_path, request.observing_host,
        )
        self.assertEqual(("modified", 1), (report["result"], code))
        target = [
            row for row in report["projects"]
            if row["relative_path"] == "projects/custom-app"
        ]
        self.assertEqual(1, len(target))
        self.assertEqual(("custom-app", publication_tests.SERVICE_ID, "custom"), (
            target[0]["name"], target[0]["service_id"], target[0]["state"],
        ))

        settings = self.fixture.source / "settings.json"
        settings.write_text('{"later":"publication"}\n', encoding="utf-8")
        settings.chmod(0o640)
        with self.fixture.allowlist.open("a", encoding="utf-8") as stream:
            stream.write("settings.json\n")
        self.fixture.allowlist.chmod(0o600)
        self._refresh_source_desired()
        later = publisher.publish(publisher.prepare(request))
        self.assertEqual("custom", later.state)
        self.assertEqual([], list(self.fixture.transactions.iterdir()))

    def test_managed_publication_ignores_unrelated_valid_modified_warning(self) -> None:
        unrelated, _custom_source, _custom_allowlist = self._seed_unrelated_modified_project()
        request = self._second_managed_request(unrelated)

        result = Publication().publish(Publication().prepare(request))

        self.assertEqual("managed", result.state)
        self.assertEqual([], list(self.fixture.transactions.iterdir()))
        report, code = publication_module.ownership.build_report(
            self.fixture.repo, request.catalog_path,
            self._recovery_request(request).known_hosts_path, request.observing_host,
        )
        self.assertEqual(("modified", 1), (report["result"], code))
        targets = [
            row for row in report["projects"]
            if row["relative_path"] == "projects/managed-target"
            and row["service_id"] == request.service_id
            and row["name"] == request.project_name
        ]
        self.assertEqual(1, len(targets))
        self.assertEqual("managed", targets[0]["state"])

    def test_lost_response_recovery_with_unrelated_modified_is_idempotent(self) -> None:
        managed, custom_source, custom_allowlist = self._seed_unrelated_modified_project()
        shutil.rmtree(self.fixture.source)
        shutil.copytree(custom_source, self.fixture.source)
        self.fixture.allowlist.write_bytes(custom_allowlist)
        self.fixture.allowlist.chmod(0o600)
        request = self.fixture._request(
            known_hosts={publication_tests.HOST_ID: ("custom-app", "render-project")},
            catalog_path=managed.catalog_path,
            catalog_source_root=managed.catalog_source_root,
        )
        plan = Publication().prepare(request)

        def lose_response(phase, _plan) -> None:
            if phase == "before_phase_commit-verified":
                raise KeyboardInterrupt()

        with self.assertRaises(PublicationRecoveryRequired):
            Publication(_fault_injector=lose_response).publish(plan)
        committed = self.fixture._git("rev-parse", "HEAD").strip()
        count = self.fixture._git("rev-list", "--count", "HEAD").strip()
        recovery = self._recovery_request(request)
        self.assertEqual("recovered-postcommit", Publication().recover(recovery).outcome)
        self.assertEqual("no-journal", Publication().recover(recovery).outcome)
        self.assertEqual(committed, self.fixture._git("rev-parse", "HEAD").strip())
        self.assertEqual(count, self.fixture._git("rev-list", "--count", "HEAD").strip())
        self.assertEqual([], list(self.fixture.transactions.iterdir()))

    def _unsafe_unrelated_report(self, state: str):
        original = publication_module.ownership.build_report

        def unsafe(*args, **kwargs):
            report, exit_code = original(*args, **kwargs)
            report = json.loads(json.dumps(report))
            unrelated = next(row for row in report["projects"] if row["name"] == "render-project")
            unrelated["state"] = state
            report["result"] = "modified"
            return report, 1

        return unsafe

    def _custom_target_with_unrelated_modified(self):
        managed, custom_source, custom_allowlist = self._seed_unrelated_modified_project()
        shutil.rmtree(self.fixture.source)
        shutil.copytree(custom_source, self.fixture.source)
        self.fixture.allowlist.write_bytes(custom_allowlist)
        self.fixture.allowlist.chmod(0o600)
        request = self.fixture._request(
            known_hosts={publication_tests.HOST_ID: ("custom-app", "render-project")},
            catalog_path=managed.catalog_path,
            catalog_source_root=managed.catalog_source_root,
        )
        return request

    def _assert_unsafe_unrelated_publication_retains_journal(self, state: str) -> None:
        request = self._custom_target_with_unrelated_modified()
        plan = Publication().prepare(request)
        with mock.patch.object(
            publication_module.ownership, "build_report",
            side_effect=self._unsafe_unrelated_report(state),
        ), self.assertRaises(PublicationRecoveryRequired):
            Publication().publish(plan)
        self.assertNotEqual([], list(self.fixture.transactions.iterdir()))
        self.assertEqual(
            "recovered-postcommit",
            Publication().recover(self._recovery_request(request)).outcome,
        )

    def _assert_unsafe_unrelated_recovery_retains_journal(self, state: str) -> None:
        request = self._custom_target_with_unrelated_modified()
        plan = Publication().prepare(request)

        def lose_response(phase, _plan) -> None:
            if phase == "before_phase_commit-verified":
                raise KeyboardInterrupt()

        with self.assertRaises(PublicationRecoveryRequired):
            Publication(_fault_injector=lose_response).publish(plan)
        with mock.patch.object(
            publication_module.ownership, "build_report",
            side_effect=self._unsafe_unrelated_report(state),
        ):
            self.assertEqual(
                "manual-recovery-required",
                Publication().recover(self._recovery_request(request)).outcome,
            )
        self.assertNotEqual([], list(self.fixture.transactions.iterdir()))
        self.assertEqual(
            "recovered-postcommit",
            Publication().recover(self._recovery_request(request)).outcome,
        )

    def test_unrelated_dirty_refuses_publication_classification_and_retains_journal(self) -> None:
        self._assert_unsafe_unrelated_publication_retains_journal("dirty")

    def test_unrelated_pending_refuses_publication_classification_and_retains_journal(self) -> None:
        self._assert_unsafe_unrelated_publication_retains_journal("pending")

    def test_unrelated_dirty_refuses_postcommit_recovery_and_retains_journal(self) -> None:
        self._assert_unsafe_unrelated_recovery_retains_journal("dirty")

    def test_unrelated_pending_refuses_postcommit_recovery_and_retains_journal(self) -> None:
        self._assert_unsafe_unrelated_recovery_retains_journal("pending")

    def test_unrelated_lexically_invalid_record_refuses_postcommit_recovery_and_retains_journal(self) -> None:
        request = self._custom_target_with_unrelated_modified()
        plan = Publication().prepare(request)

        def lose_response(phase, _plan) -> None:
            if phase == "before_phase_commit-verified":
                raise KeyboardInterrupt()

        with self.assertRaises(PublicationRecoveryRequired):
            Publication(_fault_injector=lose_response).publish(plan)
        original = publication_module.ownership.build_report

        def invalid_name(*args, **kwargs):
            report, exit_code = original(*args, **kwargs)
            report = json.loads(json.dumps(report))
            unrelated = next(row for row in report["projects"] if row["name"] == "render-project")
            unrelated["name"] = "../escape"
            unrelated["relative_path"] = "projects/../escape"
            return report, exit_code

        with mock.patch.object(
            publication_module.ownership, "build_report", side_effect=invalid_name,
        ):
            self.assertEqual(
                "manual-recovery-required",
                Publication().recover(self._recovery_request(request)).outcome,
            )
        self.assertNotEqual([], list(self.fixture.transactions.iterdir()))
        self.assertEqual(
            "recovered-postcommit",
            Publication().recover(self._recovery_request(request)).outcome,
        )

    def test_unrelated_wrong_host_refuses_postcommit_recovery_and_retains_journal(self) -> None:
        request = self._custom_target_with_unrelated_modified()
        plan = Publication().prepare(request)

        def lose_response(phase, _plan) -> None:
            if phase == "before_phase_commit-verified":
                raise KeyboardInterrupt()

        with self.assertRaises(PublicationRecoveryRequired):
            Publication(_fault_injector=lose_response).publish(plan)
        original = publication_module.ownership.build_report

        def wrong_host(*args, **kwargs):
            report, exit_code = original(*args, **kwargs)
            report = json.loads(json.dumps(report))
            unrelated = next(row for row in report["projects"] if row["name"] == "render-project")
            unrelated["designated_host"] = "host_11111111111111111111111111111111"
            return report, exit_code

        with mock.patch.object(
            publication_module.ownership, "build_report", side_effect=wrong_host,
        ):
            self.assertEqual(
                "manual-recovery-required",
                Publication().recover(self._recovery_request(request)).outcome,
            )
        self.assertNotEqual([], list(self.fixture.transactions.iterdir()))
        self.assertEqual(
            "recovered-postcommit",
            Publication().recover(self._recovery_request(request)).outcome,
        )

    def test_exact_catalog_publication_becomes_managed(self) -> None:
        result = Publication().publish(Publication().prepare(self._managed_request()))
        self.assertEqual(result.state, "managed")

    def test_target_classification_rejects_every_unsafe_or_ambiguous_global_record(self) -> None:
        digest = "a" * 64
        target = {
            "catalog": None, "changes": [],
            "designated_host": publication_tests.HOST_ID,
            "desired_configuration_sha256": digest,
            "name": "custom-app", "observed_sha256": digest,
            "ownership": "custom-project",
            "relative_path": "projects/custom-app",
            "service_id": publication_tests.SERVICE_ID, "state": "custom",
        }
        other = dict(
            target, name="other", relative_path="projects/other",
            service_id="svc_11111111111111111111111111111111", state="modified",
            ownership="catalog-project",
            catalog={"id": "other", "version": "1", "digest": "b" * 64},
        )
        selected = publication_module._validated_target_classification(
            {"schema_version": 1, "result": "modified", "projects": [other, target]}, 1,
            project_name="custom-app", service_id=publication_tests.SERVICE_ID,
            relative_path="projects/custom-app", designated_host=publication_tests.HOST_ID,
            expected_state="custom",
        )
        self.assertEqual("custom", selected)

        class IntSubclass(int):
            pass

        class HostileString(str):
            def __eq__(self, other):
                raise AssertionError("hostile equality invoked")

            __hash__ = str.__hash__

        refused = (
            ({"schema_version": IntSubclass(1), "result": "modified", "projects": [other, target]}, 1),
            ({"schema_version": 1, "result": "modified", "projects": [dict(other, designated_host=HostileString(publication_tests.HOST_ID)), target]}, 1),
            ({"schema_version": True, "result": "modified", "projects": [other, target]}, 1),
            ({"schema_version": 1, "result": "modified", "projects": [dict(other, designated_host="host_11111111111111111111111111111111"), target]}, 1),
            ({"schema_version": 1, "result": "modified", "projects": [dict(other, designated_host=""), target]}, 1),
            ({"schema_version": 1, "result": "invalid", "projects": [target]}, 2),
            ({"schema_version": 1, "result": "modified", "projects": [dict(other, state="dirty"), target]}, 1),
            ({"schema_version": 1, "result": "modified", "projects": [dict(other, state="pending"), target]}, 1),
            ({"schema_version": 1, "result": "modified", "projects": [dict(other, state="unknown"), target]}, 1),
            ({"schema_version": 1, "result": "modified", "projects": [dict(other, extra=True), target]}, 1),
            ({"schema_version": 1, "result": "modified", "projects": [dict(other, changes="none"), target]}, 1),
            ({"schema_version": 1, "result": "modified", "projects": [target, dict(target)]}, 1),
            ({"schema_version": 1, "result": "modified", "projects": [dict(other, name=target["name"]), target]}, 1),
            ({"schema_version": 1, "result": "modified", "projects": [dict(other, relative_path=target["relative_path"]), target]}, 1),
            ({"schema_version": 1, "result": "modified", "projects": [dict(other, service_id=target["service_id"]), target]}, 1),
            ({"schema_version": 1, "result": "clean", "projects": [other, target]}, 0),
            ({"schema_version": 1, "result": "modified", "projects": [dict(other, name="../escape", relative_path="projects/../escape"), target]}, 1),
            ({"schema_version": 1, "result": "modified", "projects": [dict(other, name="other/app", relative_path="projects/other/app"), target]}, 1),
            ({"schema_version": 1, "result": "modified", "projects": [dict(other, name="Other", relative_path="projects/Other"), target]}, 1),
            ({"schema_version": 1, "result": "modified", "projects": [dict(other, name="other\u200b", relative_path="projects/other\u200b"), target]}, 1),
            ({"schema_version": 1, "result": "modified", "projects": [dict(other, service_id="svc_" + "A" * 32), target]}, 1),
            ({"schema_version": 1, "result": "modified", "projects": [dict(other, designated_host="host_" + "A" * 32), target]}, 1),
            ({"schema_version": 1, "result": "modified", "projects": [dict(other, relative_path="projects/./other"), target]}, 1),
            ({"schema_version": 1, "result": "modified", "projects": [dict(other, relative_path="projects/other/"), target]}, 1),
            ({"schema_version": 1, "result": "modified", "projects": [dict(other, name="CUSTOM-APP", relative_path="projects/CUSTOM-APP"), target]}, 1),
            ({"schema_version": 1, "result": "modified", "projects": [dict(target, service_id="svc_33333333333333333333333333333333")]}, 1),
        )
        for report, code in refused:
            with self.subTest(report=report), self.assertRaises(PublicationRecoveryRequired):
                publication_module._validated_target_classification(
                    report, code, project_name="custom-app",
                    service_id=publication_tests.SERVICE_ID,
                    relative_path="projects/custom-app",
                    designated_host=publication_tests.HOST_ID,
                    expected_state="custom",
                )

    def test_target_classification_rejects_semantically_contradictory_records(self) -> None:
        digest = "a" * 64
        catalog = {"id": "custom-app", "version": "1", "digest": "b" * 64}
        base = {
            "catalog": catalog, "changes": [],
            "designated_host": publication_tests.HOST_ID,
            "desired_configuration_sha256": digest,
            "name": "custom-app", "observed_sha256": digest,
            "ownership": "catalog-project",
            "relative_path": "projects/custom-app",
            "service_id": publication_tests.SERVICE_ID, "state": "managed",
        }
        contradictions = (
            {"state": "managed", "ownership": "custom-project", "catalog": None},
            {"state": "managed", "catalog": None},
            {"state": "modified", "ownership": "custom-project", "catalog": None},
            {"state": "custom", "ownership": "catalog-project", "catalog": catalog},
            {"state": "custom", "ownership": "custom-project", "catalog": catalog},
            {"changes": ["compose.yaml"]},
            {"observed_sha256": "c" * 64},
        )
        for changes in contradictions:
            record = dict(base, **changes)
            with self.subTest(changes=changes), self.assertRaises(PublicationRecoveryRequired):
                publication_module._validated_target_classification(
                    {"schema_version": 1, "result": (
                        "modified" if record["state"] == "modified" else "clean"
                    ), "projects": [record]},
                    1 if record["state"] == "modified" else 0,
                    project_name="custom-app", service_id=publication_tests.SERVICE_ID,
                    relative_path="projects/custom-app",
                    designated_host=publication_tests.HOST_ID,
                    expected_state=record["state"] if record["state"] in {
                        "managed", "modified", "custom",
                    } else "managed",
                )

    def test_managed_readback_uses_retained_catalog_after_path_replacement(self) -> None:
        request = self._managed_request()
        plan = Publication().prepare(request)
        held_catalog = request.catalog_path.with_name("catalog.original.json")
        held_templates = request.catalog_source_root.with_name("catalog-original")

        def replace_authority(phase, _plan) -> None:
            if phase != "during_ownership_classification":
                return
            request.catalog_path.rename(held_catalog)
            request.catalog_path.write_text('{"replacement":"secret-evidence"}\n')
            request.catalog_source_root.rename(held_templates)
            request.catalog_source_root.mkdir()

        result = Publication(_fault_injector=replace_authority).publish(plan)

        self.assertEqual(result.state, "managed")
        self.assertEqual(list(self.fixture.transactions.iterdir()), [])

    def test_custom_readback_uses_retained_catalog_after_catalog_replacement(self) -> None:
        request = self.fixture._request()
        external = self.fixture.root / "external-catalog.json"
        shutil.copyfile(request.catalog_path, external)
        external.chmod(0o600)
        request = replace(request, catalog_path=external)
        plan = Publication().prepare(request)

        def replace_catalog(phase, _plan) -> None:
            if phase == "during_ownership_classification":
                external.unlink()
                external.write_text('{"replacement":"secret-evidence"}\n')
                external.chmod(0o600)

        result = Publication(_fault_injector=replace_catalog).publish(plan)

        self.assertEqual(result.state, "custom")

    def test_replaced_repo_classifies_original_authority_before_path_recovery(self) -> None:
        request = self._managed_request()
        in_repo = self.fixture.repo / "catalog-authority"
        shutil.copytree(request.catalog_source_root, in_repo)
        request = replace(
            request,
            catalog_path=in_repo / request.catalog_path.name,
            catalog_source_root=in_repo,
        )
        self.fixture._git("add", "--", "catalog-authority")
        self.fixture._git("commit", "-q", "-m", "catalog authority")
        plan = Publication().prepare(request)
        held_repo = self.fixture.root / "repo-original"
        observed = []
        original_build_report = publication_tests.publication_module.ownership.build_report

        def replace_repo(phase, _plan) -> None:
            if phase != "during_ownership_classification":
                return
            self.fixture.repo.rename(held_repo)
            self.fixture.repo.mkdir()
            replacement_catalog = self.fixture.repo / "catalog-authority"
            replacement_catalog.mkdir()
            (replacement_catalog / request.catalog_path.name).write_text(
                '{"replacement":"secret-evidence"}\n'
            )

        def observe(*arguments, **keywords):
            result = original_build_report(*arguments, **keywords)
            observed.append(result)
            return result

        with mock.patch.object(
            publication_tests.publication_module.ownership,
            "build_report", side_effect=observe,
        ), self.assertRaisesRegex(
            PublicationRecoveryRequired,
            r"^publication preparation recovery required$",
        ):
            Publication(_fault_injector=replace_repo).publish(plan)

        self.assertEqual(len(observed), 1)
        self.assertEqual(observed[0][1], 0)
        self.assertEqual(observed[0][0]["projects"][0]["state"], "managed")

    def test_managed_customization_preserves_provenance_and_becomes_modified(self) -> None:
        request = self._managed_request()
        self.assertEqual(Publication().publish(Publication().prepare(request)).state, "managed")
        settings = self.fixture.source / "settings.json"
        settings.write_text('{"feature":"reviewed"}\n')
        settings.chmod(0o640)
        metadata_path = self.fixture.source / "project.metadata.json"
        metadata = json.loads(metadata_path.read_text())
        definitions = []
        for path in sorted(self.fixture.source.iterdir()):
            if path.name != "project.metadata.json":
                definitions.append((path.name, False, path.read_bytes()))
        metadata["desired_configuration_sha256"] = canonical_project_digest(definitions)
        metadata_path.write_text(json.dumps(metadata, sort_keys=True, separators=(",", ":")) + "\n")
        metadata_path.chmod(0o640)
        with self.fixture.allowlist.open("a") as stream:
            stream.write("settings.json\n")
        self.fixture.allowlist.chmod(0o600)

        intent = ActionIntent(
            CustodyAction.PUBLISH, request.project_name, request.service_id,
            request.observing_host, "working-tree",
        )
        result = Publication().publish_action(Publication().prepare_action(intent, request))
        self.assertEqual(result.state, "modified")
        self.assertEqual(self.fixture._git("rev-list", "--count", "HEAD").strip(), "3")

    def test_existing_exact_catalog_noop_refuses_without_commit(self) -> None:
        request = self._managed_request()
        Publication().publish(Publication().prepare(request))
        plan = Publication().prepare(request)
        with self.assertRaisesRegex(PublicationError, r"^publication refused$"):
            Publication().publish(plan)
        self.assertEqual(self.fixture._git("rev-list", "--count", "HEAD").strip(), "2")
        plan.cleanup()

    def test_catalog_state_is_derived_from_candidate_bytes_across_transitions(self) -> None:
        request = self._managed_request()
        metadata_path = self.fixture.source / "project.metadata.json"
        exact_metadata = metadata_path.read_bytes()

        self.assertEqual(
            "managed", Publication().publish(Publication().prepare(request)).state,
        )
        settings = self.fixture.source / "settings.json"
        settings.write_text('{"feature":"reviewed"}\n')
        settings.chmod(0o640)
        with self.fixture.allowlist.open("a") as stream:
            stream.write("settings.json\n")
        self.fixture.allowlist.chmod(0o600)
        self._refresh_source_desired(include_catalog_fixture=True)
        self.assertEqual(
            "modified", Publication().publish(Publication().prepare(request)).state,
        )

        settings.unlink()
        self.fixture.allowlist.write_text(
            self.fixture.allowlist.read_text().replace("settings.json\n", "")
        )
        self.fixture.allowlist.chmod(0o600)
        metadata_path.write_bytes(exact_metadata)
        metadata_path.chmod(0o640)
        self.assertEqual(
            "managed", Publication().publish(Publication().prepare(request)).state,
        )

        metadata = json.loads(metadata_path.read_text())
        metadata["catalog"] = None
        metadata_path.write_text(
            json.dumps(metadata, sort_keys=True, separators=(",", ":")) + "\n"
        )
        metadata_path.chmod(0o640)
        self._refresh_source_desired()
        custom_request = replace(request, catalog_ref=None)
        catalog_source = "catalog:" + ":".join((
            request.catalog_ref.id, request.catalog_ref.version, request.catalog_ref.digest,
        ))
        with self.assertRaisesRegex(PublicationError, r"^custody action refused$"):
            Publication().prepare(custom_request)
        custom_action = ActionIntent(
            CustodyAction.ADOPT, custom_request.project_name, custom_request.service_id,
            custom_request.observing_host, "custom",
            self._adoption_evidence(custom_request, catalog_source, "custom"),
        )
        self.assertEqual("custom", Publication().publish_action(
            Publication().prepare_action(custom_action, custom_request)
        ).state)
        custom_head = self.fixture._git("rev-parse", "HEAD").strip()
        no_op = Publication().prepare(custom_request)
        with self.assertRaisesRegex(PublicationError, r"^publication refused$"):
            Publication().publish(no_op)
        self.assertEqual(custom_head, self.fixture._git("rev-parse", "HEAD").strip())
        no_op.cleanup()

        metadata_path.write_bytes(exact_metadata)
        metadata_path.chmod(0o640)
        with self.assertRaisesRegex(PublicationError, r"^custody action refused$"):
            Publication().prepare(request)
        managed_action = ActionIntent(
            CustodyAction.ADOPT, request.project_name, request.service_id,
            request.observing_host, catalog_source,
            self._adoption_evidence(request, "custom", catalog_source),
        )
        self.assertEqual("managed", Publication().publish_action(
            Publication().prepare_action(managed_action, request)
        ).state)

    def test_explicit_action_intent_is_required_and_never_persisted(self) -> None:
        request = self._managed_request()
        metadata_path = self.fixture.source / "project.metadata.json"
        exact_metadata = metadata_path.read_bytes()
        metadata = json.loads(exact_metadata)
        metadata["catalog"] = None
        metadata_path.write_text(
            json.dumps(metadata, sort_keys=True, separators=(",", ":")) + "\n"
        )
        metadata_path.chmod(0o640)
        self._refresh_source_desired()
        custom = replace(request, catalog_ref=None)
        Publication().publish(Publication().prepare(custom))
        metadata_path.write_bytes(exact_metadata); metadata_path.chmod(0o640)
        with self.assertRaisesRegex(PublicationError, r"^custody action refused$"):
            Publication().prepare(request)
        intent = ActionIntent(
            CustodyAction.ADOPT, request.project_name, request.service_id,
            request.observing_host,
            "catalog:" + ":".join((request.catalog_ref.id, request.catalog_ref.version,
                                     request.catalog_ref.digest)),
            self._adoption_evidence(request, "custom", "catalog:" + ":".join((
                request.catalog_ref.id, request.catalog_ref.version, request.catalog_ref.digest,
            ))),
        )
        action = Publication().prepare_action(intent, request)
        metadata = json.loads(next(
            item.content for item in action.publication.inventory
            if item.path == "project.metadata.json"
        ))
        self.assertEqual(CustodyAction.ADOPT, action.intent.action)
        self.assertNotIn("action", metadata)
        self.assertEqual(request.catalog_ref.id, metadata["catalog"]["id"])
        self.assertEqual("managed", Publication().publish_action(action).state)

    def test_adoption_evidence_is_revalidated_before_commit(self) -> None:
        request = self._managed_request()
        metadata_path = self.fixture.source / "project.metadata.json"
        exact_metadata = metadata_path.read_bytes()
        metadata = json.loads(exact_metadata); metadata["catalog"] = None
        metadata_path.write_text(
            json.dumps(metadata, sort_keys=True, separators=(",", ":")) + "\n"
        ); metadata_path.chmod(0o640)
        self._refresh_source_desired()
        custom = replace(request, catalog_ref=None)
        Publication().publish(Publication().prepare(custom))
        metadata_path.write_bytes(exact_metadata); metadata_path.chmod(0o640)
        catalog_source = "catalog:" + ":".join((
            request.catalog_ref.id, request.catalog_ref.version, request.catalog_ref.digest,
        ))
        evidence = self._adoption_evidence(request, "custom", catalog_source)
        intent = ActionIntent(
            CustodyAction.ADOPT, request.project_name, request.service_id,
            request.observing_host, catalog_source, evidence,
        )
        baseline_fds = len(os.listdir("/proc/self/fd"))
        action = Publication().prepare_action(intent, request)
        before = self.fixture._git("rev-parse", "HEAD").strip()
        original = evidence.path.read_bytes()
        def mutate_restore() -> None:
            with evidence.path.open("r+b", buffering=0) as stream:
                stream.write(b"X"); os.fsync(stream.fileno())
                stream.seek(0); stream.write(original); stream.truncate(); os.fsync(stream.fileno())
        with self.assertRaises(PublicationRecoveryRequired):
            Publication(before_commit_hook=mutate_restore).publish_action(action)
        self.assertEqual(before, self.fixture._git("rev-parse", "HEAD").strip())
        self.assertEqual(
            "recovered-precommit", Publication().recover(self._recovery_request(request)).outcome,
        )
        with self.assertRaises(PublicationRecoveryRequired):
            action.cleanup()
        self.assertEqual(baseline_fds, len(os.listdir("/proc/self/fd")))

    def _assert_adoption_cleanup_mutation(self, boundary: str) -> None:
        request = self._managed_request()
        metadata_path = self.fixture.source / "project.metadata.json"
        exact_metadata = metadata_path.read_bytes()
        metadata = json.loads(exact_metadata); metadata["catalog"] = None
        metadata_path.write_text(
            json.dumps(metadata, sort_keys=True, separators=(",", ":")) + "\n"
        ); metadata_path.chmod(0o640)
        self._refresh_source_desired()
        custom = replace(request, catalog_ref=None)
        Publication().publish(Publication().prepare(custom))
        metadata_path.write_bytes(exact_metadata); metadata_path.chmod(0o640)
        catalog_source = "catalog:" + ":".join((
            request.catalog_ref.id, request.catalog_ref.version, request.catalog_ref.digest,
        ))
        evidence = self._adoption_evidence(request, "custom", catalog_source)
        intent = ActionIntent(
            CustodyAction.ADOPT, request.project_name, request.service_id,
            request.observing_host, catalog_source, evidence,
        )
        original = evidence.path.read_bytes()
        changed = False
        def mutate() -> None:
            nonlocal changed
            if changed:
                return
            changed = True
            with evidence.path.open("r+b", buffering=0) as stream:
                stream.write(b"X"); os.fsync(stream.fileno())
                stream.seek(0); stream.write(original); stream.truncate(); os.fsync(stream.fileno())
        def mutate_at_boundary(phase, _plan) -> None:
            if phase == boundary:
                mutate()
        publisher = Publication(
            _fault_injector=mutate_at_boundary,
            cleanup_removal_hook=mutate if boundary == "private_removal" else None,
        )
        baseline_fds = len(os.listdir("/proc/self/fd"))
        action = publisher.prepare_action(intent, request)
        before = self.fixture._git("rev-parse", "HEAD").strip()
        before_count = int(self.fixture._git("rev-list", "--count", "HEAD").strip())
        with self.assertRaises(PublicationRecoveryRequired):
            publisher.publish_action(action)
        self.assertTrue(changed)
        head = self.fixture._git("rev-parse", "HEAD").strip()
        self.assertNotEqual(before, head)
        self.assertEqual(before, self.fixture._git("rev-parse", "HEAD^").strip())
        self.assertEqual(before_count + 1, int(
            self.fixture._git("rev-list", "--count", "HEAD").strip()
        ))
        self.assertTrue(evidence.path.exists())
        self.assertTrue(any(request.transaction_root.iterdir()))
        self.assertEqual(
            "recovered-postcommit", Publication().recover(self._recovery_request(request)).outcome,
        )
        self.assertEqual(head, self.fixture._git("rev-parse", "HEAD").strip())
        self.assertEqual(before_count + 1, int(
            self.fixture._git("rev-list", "--count", "HEAD").strip()
        ))
        with self.assertRaises(PublicationRecoveryRequired):
            action.cleanup()
        self.assertEqual(baseline_fds, len(os.listdir("/proc/self/fd")))

    def test_adoption_evidence_cleanup_mutation_requires_recovery(self) -> None:
        self._assert_adoption_cleanup_mutation("before_private_cleanup")

    def test_adoption_evidence_private_removal_mutation_requires_recovery(self) -> None:
        self._assert_adoption_cleanup_mutation("private_removal")

    def test_adoption_evidence_after_private_cleanup_mutation_requires_recovery(self) -> None:
        self._assert_adoption_cleanup_mutation("after_private_cleanup")

    def test_adoption_evidence_before_journal_unlink_mutation_requires_recovery(self) -> None:
        self._assert_adoption_cleanup_mutation("before_journal_cleanup_unlink")

    def test_explicit_custom_adoption_removes_provenance(self) -> None:
        request = self._managed_request()
        publisher = Publication()
        publisher.publish(publisher.prepare(request))
        metadata_path = self.fixture.source / "project.metadata.json"
        metadata = json.loads(metadata_path.read_text())
        metadata["catalog"] = None
        metadata_path.write_text(
            json.dumps(metadata, sort_keys=True, separators=(",", ":")) + "\n"
        )
        metadata_path.chmod(0o640)
        self._refresh_source_desired()
        custom = replace(request, catalog_ref=None)
        with self.assertRaisesRegex(PublicationError, r"^custody action refused$"):
            publisher.prepare(custom)
        intent = ActionIntent(
            CustodyAction.ADOPT, custom.project_name, custom.service_id,
            custom.observing_host, "custom",
            self._adoption_evidence(custom, "catalog:" + ":".join((
                request.catalog_ref.id, request.catalog_ref.version, request.catalog_ref.digest,
            )), "custom"),
        )
        action = publisher.prepare_action(intent, custom)
        self.assertIsNone(json.loads(next(
            item.content for item in action.publication.inventory
            if item.path == "project.metadata.json"
        ))["catalog"])
        self.assertEqual("custom", publisher.publish_action(action).state)

    def test_deliberate_reset_requires_exact_source_private_diff_and_new_commit(self) -> None:
        publisher = Publication()
        request = self.fixture._request()
        publisher.publish(publisher.prepare(request))
        reviewed = self.fixture._git("rev-parse", "HEAD").strip()
        settings = self.fixture.source / "settings.json"
        settings.write_text('{"feature":"later"}\n'); settings.chmod(0o640)
        with self.fixture.allowlist.open("a") as stream:
            stream.write("settings.json\n")
        self.fixture.allowlist.chmod(0o600)
        self._refresh_source_desired()
        publisher.publish(publisher.prepare(request))
        before = self.fixture._git("rev-parse", "HEAD").strip()
        private = self.fixture.root / "private-diffs"; private.mkdir(mode=0o700)
        with self.assertRaises(TypeError):
            ResetRequest(
                project_name="custom-app", service_id=publication_tests.SERVICE_ID,
                observing_host=publication_tests.HOST_ID,
                known_hosts={publication_tests.HOST_ID: ("custom-app",)},
                source=GitResetSource(reviewed), catalog_path=request.catalog_path,
                catalog_source_root=request.catalog_source_root,
                repository_root=self.fixture.repo, transaction_root=self.fixture.transactions,
                private_diff_root=private,
            )
        reset = ResetRequest(
            project_name="custom-app", service_id=publication_tests.SERVICE_ID,
            observing_host=publication_tests.HOST_ID,
            known_hosts={publication_tests.HOST_ID: ("custom-app",)},
            source=GitResetSource(reviewed),
            catalog_path=request.catalog_path,
            catalog_source_root=request.catalog_source_root,
            repository_root=self.fixture.repo,
            transaction_root=self.fixture.transactions,
            private_diff_root=private,
            prohibited_roots=(self.fixture.application_data,),
        )
        intent = ActionIntent(
            CustodyAction.RESET, "custom-app", publication_tests.SERVICE_ID,
            publication_tests.HOST_ID, "git:" + reviewed,
        )
        action = publisher.prepare_reset(intent, reset)
        evidence = action.diff_evidence
        self.assertEqual(0o600, evidence.path.stat().st_mode & 0o777)
        document = json.loads(evidence.path.read_text())
        self.assertEqual(reviewed, document["new_source"]["commit"])
        self.assertEqual(before, document["old_source"]["commit"])
        result = publisher.publish_action(action)
        self.assertEqual(before, result.parent_commit)
        self.assertEqual(
            self.fixture._git("show", "-s", "--format=%T", reviewed).strip(),
            self.fixture._git("show", "-s", "--format=%T", "HEAD").strip(),
        )
        self.assertFalse((self.fixture.repo / "projects/custom-app/settings.json").exists())
        self.assertEqual("unchanged\n", (self.fixture.application_data / "sentinel").read_text())

    def test_reset_rejects_non_exact_git_source_and_altered_diff(self) -> None:
        publisher = Publication()
        request = self.fixture._request()
        publisher.publish(publisher.prepare(request))
        baseline = self.fixture._git("rev-parse", "HEAD").strip()
        settings = self.fixture.source / "settings.json"
        settings.write_text('{"feature":"later"}\n'); settings.chmod(0o640)
        with self.fixture.allowlist.open("a") as stream:
            stream.write("settings.json\n")
        self.fixture.allowlist.chmod(0o600)
        self._refresh_source_desired()
        publisher.publish(publisher.prepare(request))
        head = self.fixture._git("rev-parse", "HEAD").strip()
        private = self.fixture.root / "private-diffs"; private.mkdir(mode=0o700)
        values = dict(
            project_name="custom-app", service_id=publication_tests.SERVICE_ID,
            observing_host=publication_tests.HOST_ID,
            known_hosts={publication_tests.HOST_ID: ("custom-app",)},
            catalog_path=request.catalog_path, catalog_source_root=request.catalog_source_root,
            repository_root=self.fixture.repo, transaction_root=self.fixture.transactions,
            private_diff_root=private, prohibited_roots=(self.fixture.application_data,),
        )
        for source in ("HEAD", "main", head[:12], head + "~1", "refs/heads/main"):
            with self.subTest(source=source), self.assertRaisesRegex(
                PublicationError, r"^custody action refused$",
            ):
                publisher.prepare_reset(ActionIntent(
                    CustodyAction.RESET, "custom-app", publication_tests.SERVICE_ID,
                    publication_tests.HOST_ID, "git:" + source,
                ), ResetRequest(source=GitResetSource(source), **values))
        action = publisher.prepare_reset(ActionIntent(
            CustodyAction.RESET, "custom-app", publication_tests.SERVICE_ID,
            publication_tests.HOST_ID, "git:" + baseline,
        ), ResetRequest(source=GitResetSource(baseline), **values))
        action.diff_evidence.path.write_bytes(action.diff_evidence.path.read_bytes() + b" ")
        with self.assertRaisesRegex(PublicationError, r"^custody action refused$"):
            publisher.publish_action(action)
        self.assertEqual(head, self.fixture._git("rev-parse", "HEAD").strip())
        with self.assertRaises(PublicationRecoveryRequired):
            action.cleanup()

    def test_catalog_reset_uses_exact_retained_tuple_and_returns_managed(self) -> None:
        publisher = Publication()
        request = self._managed_request()
        publisher.publish(publisher.prepare(request))
        settings = self.fixture.source / "settings.json"
        settings.write_text('{"feature":"reviewed"}\n'); settings.chmod(0o640)
        with self.fixture.allowlist.open("a") as stream:
            stream.write("settings.json\n")
        self.fixture.allowlist.chmod(0o600)
        self._refresh_source_desired(include_catalog_fixture=True)
        publisher.publish(publisher.prepare(request))
        before = self.fixture._git("rev-parse", "HEAD").strip()
        private = self.fixture.root / "private-catalog-diffs"; private.mkdir(mode=0o700)
        reference = request.catalog_ref
        source_text = "catalog:" + ":".join((reference.id, reference.version, reference.digest))
        action = publisher.prepare_reset(ActionIntent(
            CustodyAction.RESET, request.project_name, request.service_id,
            request.observing_host, source_text,
        ), ResetRequest(
            project_name=request.project_name, service_id=request.service_id,
            observing_host=request.observing_host, known_hosts=request.known_hosts,
            source=CatalogResetSource(reference), catalog_path=request.catalog_path,
            catalog_source_root=request.catalog_source_root,
            repository_root=request.repository_root, transaction_root=request.transaction_root,
            private_diff_root=private,
            prohibited_roots=(self.fixture.application_data,),
        ))
        self.assertEqual(reference.digest, json.loads(
            action.diff_evidence.path.read_text()
        )["new_source"]["catalog_digest"])
        result = publisher.publish_action(action)
        self.assertEqual(before, result.parent_commit)
        self.assertEqual("managed", result.state)

    def test_reset_derives_actual_application_data_when_caller_omits_or_lies(self) -> None:
        publisher = Publication()
        request = self.fixture._request()
        publisher.publish(publisher.prepare(request))
        reviewed = self.fixture._git("rev-parse", "HEAD").strip()
        settings = self.fixture.source / "settings.json"
        settings.write_text('{"feature":"later"}\n'); settings.chmod(0o640)
        with self.fixture.allowlist.open("a") as stream:
            stream.write("settings.json\n")
        self.fixture.allowlist.chmod(0o600)
        self._refresh_source_desired()
        publisher.publish(publisher.prepare(request))
        intent = ActionIntent(
            CustodyAction.RESET, request.project_name, request.service_id,
            request.observing_host, "git:" + reviewed,
        )
        app_data = self.fixture.application_data
        app_data.chmod(0o700)
        unrelated = self.fixture.root / "unrelated"; unrelated.mkdir(mode=0o700)
        alias = self.fixture.root / "app-data-alias"; alias.symlink_to(app_data, target_is_directory=True)
        common = dict(
            project_name=request.project_name, service_id=request.service_id,
            observing_host=request.observing_host, known_hosts=request.known_hosts,
            source=GitResetSource(reviewed), catalog_path=request.catalog_path,
            catalog_source_root=request.catalog_source_root,
            repository_root=request.repository_root, transaction_root=request.transaction_root,
        )
        for private_root, extras in (
            (app_data, ()), (app_data, (unrelated,)), (alias, (unrelated,)),
        ):
            with self.subTest(private_root=private_root, extras=extras), self.assertRaisesRegex(
                PublicationError, r"^custody action refused$",
            ):
                publisher.prepare_reset(intent, ResetRequest(
                    private_diff_root=private_root, prohibited_roots=extras, **common,
                ))
            self.assertEqual([], list(app_data.glob("custody-diff-*.json")))

    def test_reset_refuses_same_inodes_reparented_under_application_data(self) -> None:
        publisher = Publication()
        request = self.fixture._request()
        publisher.publish(publisher.prepare(request))
        reviewed = self.fixture._git("rev-parse", "HEAD").strip()
        settings = self.fixture.source / "settings.json"
        settings.write_text('{"feature":"later"}\n'); settings.chmod(0o640)
        with self.fixture.allowlist.open("a") as stream:
            stream.write("settings.json\n")
        self.fixture.allowlist.chmod(0o600)
        self._refresh_source_desired()
        publisher.publish(publisher.prepare(request))
        before = self.fixture._git("rev-parse", "HEAD").strip()
        safe_parent = self.fixture.root / "safe-parent"; safe_parent.mkdir(mode=0o700)
        private = safe_parent / "evidence"; private.mkdir(mode=0o700)
        intent = ActionIntent(
            CustodyAction.RESET, request.project_name, request.service_id,
            request.observing_host, "git:" + reviewed,
        )
        baseline_fds = len(os.listdir("/proc/self/fd"))
        action = publisher.prepare_reset(intent, ResetRequest(
            project_name=request.project_name, service_id=request.service_id,
            observing_host=request.observing_host, known_hosts=request.known_hosts,
            source=GitResetSource(reviewed), catalog_path=request.catalog_path,
            catalog_source_root=request.catalog_source_root,
            repository_root=request.repository_root, transaction_root=request.transaction_root,
            private_diff_root=private, prohibited_roots=(),
        ))
        moved = self.fixture.application_data / "moved-safe-parent"
        safe_parent.rename(moved)
        safe_parent.symlink_to(moved, target_is_directory=True)
        with self.assertRaisesRegex(PublicationError, r"^custody action refused$"):
            publisher.publish_action(action)
        self.assertEqual(before, self.fixture._git("rev-parse", "HEAD").strip())
        self.assertEqual("unchanged\n", (self.fixture.application_data / "sentinel").read_text())
        self.assertTrue((moved / "evidence").is_dir())
        with self.assertRaises(PublicationRecoveryRequired):
            action.cleanup()
        self.assertTrue(action._reset_source_root.exists())
        self.assertEqual(baseline_fds, len(os.listdir("/proc/self/fd")))

    def test_reset_ancestry_guard_rejects_parent_root_and_final_open_replacement(self) -> None:
        publisher = Publication()
        request = self.fixture._request()
        publisher.publish(publisher.prepare(request))
        reviewed = self.fixture._git("rev-parse", "HEAD").strip()
        settings = self.fixture.source / "settings.json"
        settings.write_text('{"feature":"later"}\n'); settings.chmod(0o640)
        with self.fixture.allowlist.open("a") as stream:
            stream.write("settings.json\n")
        self.fixture.allowlist.chmod(0o600)
        self._refresh_source_desired(); publisher.publish(publisher.prepare(request))
        safe_parent = self.fixture.root / "guard-parent"; safe_parent.mkdir(mode=0o700)
        private = safe_parent / "evidence"; private.mkdir(mode=0o700)
        forbidden = self.fixture.root / "forbidden"; forbidden.mkdir(mode=0o700)
        marker = forbidden / "foreign"; marker.write_text("preserve\n")
        intent = ActionIntent(
            CustodyAction.RESET, request.project_name, request.service_id,
            request.observing_host, "git:" + reviewed,
        )
        baseline_fds = len(os.listdir("/proc/self/fd"))
        action = publisher.prepare_reset(intent, ResetRequest(
            project_name=request.project_name, service_id=request.service_id,
            observing_host=request.observing_host, known_hosts=request.known_hosts,
            source=GitResetSource(reviewed), catalog_path=request.catalog_path,
            catalog_source_root=request.catalog_source_root,
            repository_root=request.repository_root, transaction_root=request.transaction_root,
            private_diff_root=private, prohibited_roots=(forbidden,),
        ))
        guard = action.publication._reset_guard

        renamed_parent = self.fixture.root / "guard-parent-renamed"
        safe_parent.rename(renamed_parent)
        with self.assertRaisesRegex(PublicationError, r"^custody action refused$"):
            guard.revalidate(action.publication._operation_budget)
        renamed_parent.rename(safe_parent)

        held_forbidden = self.fixture.root / "forbidden-held"
        forbidden.rename(held_forbidden); forbidden.mkdir(mode=0o700)
        with self.assertRaisesRegex(PublicationError, r"^custody action refused$"):
            guard.revalidate(action.publication._operation_budget)
        forbidden.rmdir(); held_forbidden.rename(forbidden)

        reset_root = action._reset_source_root
        held_reset = reset_root.with_name(reset_root.name + "-held")
        reset_root.rename(held_reset)
        with self.assertRaisesRegex(PublicationError, r"^custody action refused$"):
            guard.revalidate(action.publication._operation_budget)
        held_reset.rename(reset_root)

        held_private = safe_parent / "evidence-held"
        real_open = os.open
        replaced = False
        def replace_at_final_open(path, flags, *args, **kwargs):
            nonlocal replaced
            if path == "evidence" and not replaced:
                replaced = True
                private.rename(held_private); private.mkdir(mode=0o700)
                (private / "foreign").write_text("preserve\n")
            return real_open(path, flags, *args, **kwargs)
        with mock.patch("catalog.publication.os.open", side_effect=replace_at_final_open):
            with self.assertRaisesRegex(PublicationError, r"^custody action refused$"):
                guard.revalidate(action.publication._operation_budget)
        self.assertTrue(replaced)
        replacement_private = safe_parent / "evidence-replacement"
        if held_private.exists():
            private.rename(replacement_private); held_private.rename(private)
        else:
            replacement_private = private

        self.assertEqual("preserve\n", marker.read_text())
        action.cleanup()
        self.assertTrue(any(replacement_private.iterdir()))
        self.assertEqual(baseline_fds, len(os.listdir("/proc/self/fd")))

    def test_reset_revalidates_ancestry_immediately_after_before_commit_hook(self) -> None:
        request = self.fixture._request()
        Publication().publish(Publication().prepare(request))
        reviewed = self.fixture._git("rev-parse", "HEAD").strip()
        settings = self.fixture.source / "settings.json"
        settings.write_text('{"feature":"later"}\n'); settings.chmod(0o640)
        with self.fixture.allowlist.open("a") as stream:
            stream.write("settings.json\n")
        self.fixture.allowlist.chmod(0o600)
        self._refresh_source_desired(); Publication().publish(Publication().prepare(request))
        before = self.fixture._git("rev-parse", "HEAD").strip()
        safe_parent = self.fixture.root / "late-parent"; safe_parent.mkdir(mode=0o700)
        private = safe_parent / "evidence"; private.mkdir(mode=0o700)
        intent = ActionIntent(
            CustodyAction.RESET, request.project_name, request.service_id,
            request.observing_host, "git:" + reviewed,
        )
        baseline_fds = len(os.listdir("/proc/self/fd"))
        action = Publication().prepare_reset(intent, ResetRequest(
            project_name=request.project_name, service_id=request.service_id,
            observing_host=request.observing_host, known_hosts=request.known_hosts,
            source=GitResetSource(reviewed), catalog_path=request.catalog_path,
            catalog_source_root=request.catalog_source_root,
            repository_root=request.repository_root, transaction_root=request.transaction_root,
            private_diff_root=private, prohibited_roots=(),
        ))
        moved = self.fixture.application_data / "late-parent"
        def move_ancestry() -> None:
            safe_parent.rename(moved)
            safe_parent.symlink_to(moved, target_is_directory=True)
        with self.assertRaises(PublicationRecoveryRequired):
            Publication(before_commit_hook=move_ancestry).publish_action(action)
        self.assertEqual(before, self.fixture._git("rev-parse", "HEAD").strip())
        self.assertTrue((action.publication._session.path / "journal.json").exists())
        self.assertTrue(action.diff_evidence.path.exists())
        recovered = Publication().recover(self._recovery_request(request))
        self.assertEqual("recovered-precommit", recovered.outcome)
        self.assertEqual(before, self.fixture._git("rev-parse", "HEAD").strip())
        safe_parent.unlink(); moved.rename(safe_parent)
        action.cleanup()
        self.assertEqual(baseline_fds, len(os.listdir("/proc/self/fd")))

    def test_reset_rejects_in_place_diff_mutate_restore_before_commit(self) -> None:
        request = self.fixture._request()
        Publication().publish(Publication().prepare(request))
        reviewed = self.fixture._git("rev-parse", "HEAD").strip()
        settings = self.fixture.source / "settings.json"
        settings.write_text('{"feature":"later"}\n'); settings.chmod(0o640)
        with self.fixture.allowlist.open("a") as stream:
            stream.write("settings.json\n")
        self.fixture.allowlist.chmod(0o600)
        self._refresh_source_desired(); Publication().publish(Publication().prepare(request))
        before = self.fixture._git("rev-parse", "HEAD").strip()
        private = self.fixture.root / "evidence-mutate-restore"; private.mkdir(mode=0o700)
        intent = ActionIntent(
            CustodyAction.RESET, request.project_name, request.service_id,
            request.observing_host, "git:" + reviewed,
        )
        baseline_fds = len(os.listdir("/proc/self/fd"))
        action = Publication().prepare_reset(intent, ResetRequest(
            project_name=request.project_name, service_id=request.service_id,
            observing_host=request.observing_host, known_hosts=request.known_hosts,
            source=GitResetSource(reviewed), catalog_path=request.catalog_path,
            catalog_source_root=request.catalog_source_root,
            repository_root=request.repository_root, transaction_root=request.transaction_root,
            private_diff_root=private, prohibited_roots=(),
        ))
        original = action.diff_evidence.path.read_bytes()
        def mutate_restore() -> None:
            with action.diff_evidence.path.open("r+b", buffering=0) as stream:
                stream.seek(0); stream.write(b"X"); os.fsync(stream.fileno())
                stream.seek(0); stream.write(original); stream.truncate(); os.fsync(stream.fileno())
        with self.assertRaises(PublicationRecoveryRequired):
            Publication(before_commit_hook=mutate_restore).publish_action(action)
        self.assertEqual(before, self.fixture._git("rev-parse", "HEAD").strip())
        self.assertTrue((action.publication._session.path / "journal.json").exists())
        self.assertEqual(
            "recovered-precommit", Publication().recover(self._recovery_request(request)).outcome,
        )
        with self.assertRaises(PublicationRecoveryRequired):
            action.cleanup()
        self.assertEqual(baseline_fds, len(os.listdir("/proc/self/fd")))

    def test_action_dto_boundaries_reject_hostile_shapes_without_invocation(self) -> None:
        request = self.fixture._request()
        intent = ActionIntent(
            CustodyAction.PUBLISH, request.project_name, request.service_id,
            request.observing_host, "working-tree",
        )
        invoked: list[str] = []

        class HostileRequest(type(request)):
            def __getattribute__(self, name):
                invoked.append("request-attribute")
                raise AssertionError("hostile request invoked")

        class HostileIntent(ActionIntent):
            def __getattribute__(self, name):
                invoked.append("intent-attribute")
                raise AssertionError("hostile intent invoked")

        class HostileString(str):
            def _invoked(self, operation):
                invoked.append(operation)
                raise AssertionError("hostile string invoked")
            def __eq__(self, other): return self._invoked("string-equality")
            def __hash__(self): return self._invoked("string-hash")
            def __str__(self): return self._invoked("string-format")

        class HostileReference(CatalogReference):
            def __getattribute__(self, name):
                invoked.append("reference-attribute")
                raise AssertionError("hostile reference invoked")

        class EnumLike:
            def __eq__(self, other):
                invoked.append("enum-equality")
                raise AssertionError("hostile enum invoked")

        hostile_request = HostileRequest(**request.__dict__)
        hostile_intent = HostileIntent(
            intent.action, intent.project_name, intent.service_id,
            intent.observing_host, intent.source,
        )
        hostile_string_intent = ActionIntent(
            intent.action, HostileString(intent.project_name), intent.service_id,
            intent.observing_host, intent.source,
        )
        hostile_enum_intent = ActionIntent(
            EnumLike(), intent.project_name, intent.service_id,
            intent.observing_host, intent.source,
        )
        hostile_evidence_intent = ActionIntent(
            CustodyAction.ADOPT, intent.project_name, intent.service_id,
            intent.observing_host, "custom", PrivateDiffEvidence(
                request.source_directory / "never-opened",
                HostileString("1" * 64), (0, 0, 0, 1, 1, 0, 0),
            ),
        )
        hostile_reference_request = replace(
            request,
            catalog_ref=HostileReference("fixture", "1", "1" * 64),
        )
        hostile_reference_field = replace(
            request,
            catalog_ref=CatalogReference(
                HostileString("fixture"), "1", "1" * 64,
            ),
        )
        baseline_head = self.fixture._git("rev-parse", "HEAD").strip()
        baseline_fds = len(os.listdir("/proc/self/fd"))
        cases = (
            (intent, hostile_request),
            (hostile_intent, request),
            (hostile_string_intent, request),
            (hostile_enum_intent, request),
            (hostile_evidence_intent, request),
            (intent, hostile_reference_request),
            (intent, hostile_reference_field),
        )
        for index, (hostile_action, hostile_publication) in enumerate(cases):
            with self.subTest(index=index), self.assertRaisesRegex(
                PublicationError, "^custody action refused$",
            ):
                Publication().prepare_action(hostile_action, hostile_publication)
            self.assertEqual([], invoked)
            self.assertEqual([], list(request.transaction_root.iterdir()))
            self.assertEqual(baseline_head, self.fixture._git("rev-parse", "HEAD").strip())
            self.assertEqual(baseline_fds, len(os.listdir("/proc/self/fd")))

    def test_publish_action_rejects_hostile_plan_shapes_without_invocation(self) -> None:
        request = self.fixture._request()
        invoked: list[str] = []

        class HostileCustodyPlan(publication_module.CustodyPlan):
            def __getattribute__(self, name):
                invoked.append("custody-attribute")
                raise AssertionError("hostile custody plan invoked")

        class HostilePublicationPlan(publication_module.PublicationPlan):
            def __getattribute__(self, name):
                invoked.append("publication-attribute")
                raise AssertionError("hostile publication plan invoked")

        intent = ActionIntent(
            CustodyAction.PUBLISH, request.project_name, request.service_id,
            request.observing_host, "working-tree",
        )
        hostile_outer = object.__new__(HostileCustodyPlan)
        hostile_publication = object.__new__(HostilePublicationPlan)
        exact_outer = object.__new__(publication_module.CustodyPlan)
        object.__setattr__(exact_outer, "intent", intent)
        object.__setattr__(exact_outer, "publication", hostile_publication)
        object.__setattr__(exact_outer, "diff_evidence", None)
        object.__setattr__(exact_outer, "_reset_source_root", None)
        exact_publication = object.__new__(publication_module.PublicationPlan)
        for name, value in (
            ("project_name", request.project_name), ("service_id", request.service_id),
            ("observing_host", request.observing_host), ("_action_intent", intent),
        ):
            object.__setattr__(exact_publication, name, value)
        hostile_primitive_intent = ActionIntent(
            CustodyAction.PUBLISH, request.project_name, request.service_id,
            str(request.observing_host), "working-tree",
        )
        class HostileString(str):
            def __eq__(self, other):
                invoked.append("string-equality")
                raise AssertionError("hostile string invoked")
        object.__setattr__(hostile_primitive_intent, "observing_host", HostileString(
            request.observing_host,
        ))
        exact_hostile_primitive = object.__new__(publication_module.CustodyPlan)
        for name, value in (
            ("intent", hostile_primitive_intent), ("publication", exact_publication),
            ("diff_evidence", None), ("_reset_source_root", None),
        ):
            object.__setattr__(exact_hostile_primitive, name, value)
        baseline_head = self.fixture._git("rev-parse", "HEAD").strip()
        baseline_fds = len(os.listdir("/proc/self/fd"))
        for hostile in (hostile_outer, exact_outer, exact_hostile_primitive):
            with self.subTest(kind=type(hostile).__name__), self.assertRaisesRegex(
                PublicationError, "^custody action refused$",
            ):
                Publication().publish_action(hostile)
            self.assertEqual([], invoked)
            self.assertEqual([], list(request.transaction_root.iterdir()))
            self.assertEqual(baseline_head, self.fixture._git("rev-parse", "HEAD").strip())
            self.assertEqual(baseline_fds, len(os.listdir("/proc/self/fd")))

    def test_reset_request_rejects_hostile_runtime_shapes_without_invocation(self) -> None:
        request = self.fixture._request()
        private = self.fixture.root / "hostile-reset-private"; private.mkdir(mode=0o700)
        intent = ActionIntent(
            CustodyAction.RESET, request.project_name, request.service_id,
            request.observing_host, "git:" + "0" * 40,
        )
        valid = ResetRequest(
            project_name=request.project_name, service_id=request.service_id,
            observing_host=request.observing_host,
            known_hosts={request.observing_host: (request.project_name,)},
            source=GitResetSource("0" * 40), catalog_path=request.catalog_path,
            catalog_source_root=request.catalog_source_root,
            repository_root=request.repository_root, transaction_root=request.transaction_root,
            private_diff_root=private, prohibited_roots=(),
        )
        invoked = []
        class HostilePath:
            def __fspath__(self):
                invoked.append("fspath"); raise AssertionError("invoked")
        class HostileTuple(tuple):
            def __iter__(self):
                invoked.append("iter"); raise AssertionError("invoked")
        class HostileAssignments(tuple):
            def __contains__(self, item):
                invoked.append("contains"); raise AssertionError("invoked")
        class HostileResetRequest(ResetRequest):
            def __getattribute__(self, name):
                invoked.append("reset-attribute"); raise AssertionError("invoked")
        class HostileGitSource(GitResetSource):
            def __getattribute__(self, name):
                invoked.append("source-attribute"); raise AssertionError("invoked")
        class HostileDigest(str):
            def __eq__(self, other):
                invoked.append("digest-equality"); raise AssertionError("invoked")
        hostile_outer = HostileResetRequest(**valid.__dict__)
        cases = (
            hostile_outer,
            replace(valid, repository_root=HostilePath()),
            replace(valid, prohibited_roots=HostileTuple()),
            replace(valid, known_hosts={request.observing_host: HostileAssignments()}),
            replace(valid, source=HostileGitSource("0" * 40)),
            replace(valid, source=CatalogResetSource(CatalogReference(
                "fixture", "1", HostileDigest("1" * 64),
            ))),
        )
        baseline_fds = len(os.listdir("/proc/self/fd"))
        for index, hostile in enumerate(cases):
            with self.subTest(index=index):
                with self.assertRaisesRegex(PublicationError, "^custody action refused$"):
                    Publication().prepare_reset(intent, hostile)
                self.assertEqual([], invoked)
                self.assertEqual([], list(request.transaction_root.iterdir()))
                self.assertEqual(baseline_fds, len(os.listdir("/proc/self/fd")))

    def test_adoption_diff_schema_version_requires_exact_integer(self) -> None:
        request = self.fixture._request()
        base = {
            "schema_version": 1, "format": "wildstone-adoption-diff-v1",
            "project": request.project_name, "service_id": request.service_id,
            "host": request.observing_host, "old_source": "custom",
            "new_source": "catalog:test:1:" + "1" * 64,
            "changes": ["reviewed provenance transition"],
        }
        for value in (True, 1.0, None, "1"):
            raw = (
                json.dumps({**base, "schema_version": value}, sort_keys=True,
                           separators=(",", ":")) + "\n"
            ).encode()
            with self.subTest(value=value), self.assertRaisesRegex(
                PublicationError, "^custody action refused$",
            ):
                publication_module._validate_adoption_document(
                    raw, project=request.project_name, service=request.service_id,
                    host=request.observing_host, old_source="custom",
                    new_source="catalog:test:1:" + "1" * 64,
                )

    def test_private_diff_parser_requires_closed_canonical_schema(self) -> None:
        root = self.fixture.root / "malformed-private-diffs"; root.mkdir(mode=0o700)
        valid = {
            "schema_version": 1, "format": "wildstone-private-diff-v1",
            "old_source": {"commit": "1" * 40},
            "new_source": {"kind": "git", "commit": "2" * 40},
            "changes": [{
                "path": "compose.yaml", "old_mode": "100644",
                "old_sha256": "3" * 64, "new_mode": "100644",
                "new_sha256": "4" * 64,
            }],
        }
        duplicate_path = {**valid, "changes": valid["changes"] * 2}
        invalid_pair = dict(valid["changes"][0]); invalid_pair["new_mode"] = None
        uppercase_hash = dict(valid["changes"][0]); uppercase_hash["new_sha256"] = "A" * 64
        second = dict(valid["changes"][0]); second["path"] = "A.yaml"
        case_duplicate = dict(valid["changes"][0]); case_duplicate["path"] = "COMPOSE.YAML"
        malformed = (
            {**valid, "schema_version": True},
            {**valid, "schema_version": 1.0},
            {**valid, "schema_version": None},
            {**valid, "schema_version": "1"},
            {**valid, "changes": [1]},
            {**valid, "extra": 1},
            duplicate_path,
            {**valid, "old_source": {"commit": "1" * 40, "extra": 1}},
            {**valid, "new_source": {"kind": "unknown"}},
            {**valid, "changes": [invalid_pair]},
            {**valid, "changes": [uppercase_hash]},
            {**valid, "changes": [valid["changes"][0], second]},
            {**valid, "changes": [valid["changes"][0], case_duplicate]},
            {**valid, "changes": [{**valid["changes"][0], "path": "../compose.yaml"}]},
        )
        raws = [
            (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode()
            for value in malformed
        ]
        raws.extend((
            (json.dumps(valid, indent=2, sort_keys=True) + "\n").encode(),
            b'{"schema_version":1,"schema_version":1,"format":"wildstone-private-diff-v1","old_source":{"commit":"' + b'1' * 40 + b'"},"new_source":{"kind":"git","commit":"' + b'2' * 40 + b'"},"changes":[]}\n',
        ))
        for index, raw in enumerate(raws):
            path = root / f"bad-{index}.json"; path.write_bytes(raw); path.chmod(0o600)
            info = path.stat(follow_symlinks=False)
            evidence = PrivateDiffEvidence(
                path, hashlib.sha256(raw).hexdigest(), publication_module._object_identity(info),
                publication_module._namespace_identity(root.stat()), tuple(sorted(os.listdir(root))),
            )
            with self.subTest(index=index), self.assertRaisesRegex(
                PublicationError, "^custody action refused$",
            ):
                publication_module._verify_private_diff(evidence)

    def test_adoption_evidence_read_has_exact_size_boundary_and_no_fd_leak(self) -> None:
        root = self.fixture.root / "adoption-size-boundary"; root.mkdir()
        exact = root / "exact"; exact.write_bytes(b"x" * publication_module._PRIVATE_DIFF_MAX_BYTES)
        over = root / "over"
        with over.open("wb") as stream:
            stream.truncate(publication_module._PRIVATE_DIFF_MAX_BYTES + 1)
        baseline_fds = len(os.listdir("/proc/self/fd"))
        descriptor = os.open(exact, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            budget = OperationBudget.start(OperationLimits(
                filesystem_files=1,
                filesystem_bytes=publication_module._PRIVATE_DIFF_MAX_BYTES,
            ))
            self.assertEqual(
                publication_module._PRIVATE_DIFF_MAX_BYTES,
                len(publication_module._read_retained_evidence(descriptor, budget)),
            )
        finally:
            os.close(descriptor)
        for _ in range(3):
            descriptor = os.open(over, os.O_RDONLY | os.O_NOFOLLOW)
            try:
                with self.assertRaisesRegex(PublicationError, "^custody action refused$"):
                    publication_module._read_retained_evidence(
                        descriptor, OperationBudget.start(OperationLimits()),
                    )
            finally:
                os.close(descriptor)
        self.assertEqual(baseline_fds, len(os.listdir("/proc/self/fd")))

    def test_adoption_evidence_capture_rejects_short_read_growth_and_replacement(self) -> None:
        request = self.fixture._request()
        baseline_fds = len(os.listdir("/proc/self/fd"))
        original_reader = publication_module._read_retained_evidence

        evidence = self._adoption_evidence(request, "custom", "catalog:test:1:" + "1" * 64)
        original_os_read = publication_module.os.read
        first = True
        def short_read(descriptor, count):
            nonlocal first
            if first:
                first = False
                return b""
            return original_os_read(descriptor, count)
        with mock.patch.object(publication_module.os, "read", short_read):
            with self.assertRaisesRegex(PublicationError, "^custody action refused$"):
                publication_module._RetainedAdoptionEvidence.capture(
                    evidence, project=request.project_name, service=request.service_id,
                    host=request.observing_host, old_source="custom",
                    new_source="catalog:test:1:" + "1" * 64,
                    budget=OperationBudget.start(publication_module.PUBLICATION_OPERATION_LIMITS),
                )
        evidence.path.unlink()

        evidence = self._adoption_evidence(request, "custom", "catalog:test:1:" + "1" * 64)
        def grow(descriptor, budget):
            with evidence.path.open("ab", buffering=0) as stream:
                stream.write(b"x"); os.fsync(stream.fileno())
            return original_reader(descriptor, budget)
        with mock.patch.object(publication_module, "_read_retained_evidence", grow):
            with self.assertRaisesRegex(PublicationError, "^custody action refused$"):
                publication_module._RetainedAdoptionEvidence.capture(
                    evidence, project=request.project_name, service=request.service_id,
                    host=request.observing_host, old_source="custom",
                    new_source="catalog:test:1:" + "1" * 64,
                    budget=OperationBudget.start(publication_module.PUBLICATION_OPERATION_LIMITS),
                )
        evidence.path.unlink()

        evidence = self._adoption_evidence(request, "custom", "catalog:test:1:" + "1" * 64)
        held = evidence.path.with_suffix(".held")
        def replace_path(descriptor, budget):
            evidence.path.rename(held)
            evidence.path.write_bytes(held.read_bytes()); evidence.path.chmod(0o600)
            return original_reader(descriptor, budget)
        with mock.patch.object(publication_module, "_read_retained_evidence", replace_path):
            with self.assertRaisesRegex(PublicationError, "^custody action refused$"):
                publication_module._RetainedAdoptionEvidence.capture(
                    evidence, project=request.project_name, service=request.service_id,
                    host=request.observing_host, old_source="custom",
                    new_source="catalog:test:1:" + "1" * 64,
                    budget=OperationBudget.start(publication_module.PUBLICATION_OPERATION_LIMITS),
                )
        self.assertEqual(baseline_fds, len(os.listdir("/proc/self/fd")))

    def test_reset_diff_mutation_after_commit_preserves_child_and_journal(self) -> None:
        request = self.fixture._request()
        Publication().publish(Publication().prepare(request))
        reviewed = self.fixture._git("rev-parse", "HEAD").strip()
        settings = self.fixture.source / "settings.json"
        settings.write_text('{"feature":"later"}\n'); settings.chmod(0o640)
        with self.fixture.allowlist.open("a") as stream:
            stream.write("settings.json\n")
        self.fixture.allowlist.chmod(0o600)
        self._refresh_source_desired(); Publication().publish(Publication().prepare(request))
        before = self.fixture._git("rev-parse", "HEAD").strip()
        private = self.fixture.root / "postcommit-evidence-mutation"; private.mkdir(mode=0o700)
        intent = ActionIntent(
            CustodyAction.RESET, request.project_name, request.service_id,
            request.observing_host, "git:" + reviewed,
        )
        baseline_fds = len(os.listdir("/proc/self/fd"))
        action = Publication().prepare_reset(intent, ResetRequest(
            project_name=request.project_name, service_id=request.service_id,
            observing_host=request.observing_host, known_hosts=request.known_hosts,
            source=GitResetSource(reviewed), catalog_path=request.catalog_path,
            catalog_source_root=request.catalog_source_root,
            repository_root=request.repository_root, transaction_root=request.transaction_root,
            private_diff_root=private, prohibited_roots=(),
        ))
        changed = False
        def mutate_after_commit(phase, _plan) -> None:
            nonlocal changed
            if phase == "after_commit_response" and not changed:
                changed = True
                with action.diff_evidence.path.open("r+b", buffering=0) as stream:
                    stream.write(b"X"); os.fsync(stream.fileno())
        with self.assertRaises(PublicationRecoveryRequired):
            Publication(_fault_injector=mutate_after_commit).publish_action(action)
        head = self.fixture._git("rev-parse", "HEAD").strip()
        self.assertNotEqual(before, head)
        self.assertEqual(before, self.fixture._git("rev-parse", "HEAD^").strip())
        self.assertTrue((action.publication._session.path / "journal.json").exists())
        self.assertEqual(
            "recovered-postcommit", Publication().recover(self._recovery_request(request)).outcome,
        )
        self.assertEqual(head, self.fixture._git("rev-parse", "HEAD").strip())
        with self.assertRaises(PublicationRecoveryRequired):
            action.cleanup()
        self.assertEqual(baseline_fds, len(os.listdir("/proc/self/fd")))

    def test_reset_revalidates_ancestry_after_commit_response(self) -> None:
        request = self.fixture._request()
        Publication().publish(Publication().prepare(request))
        reviewed = self.fixture._git("rev-parse", "HEAD").strip()
        settings = self.fixture.source / "settings.json"
        settings.write_text('{"feature":"later"}\n'); settings.chmod(0o640)
        with self.fixture.allowlist.open("a") as stream:
            stream.write("settings.json\n")
        self.fixture.allowlist.chmod(0o600)
        self._refresh_source_desired(); Publication().publish(Publication().prepare(request))
        before = self.fixture._git("rev-parse", "HEAD").strip()
        safe_parent = self.fixture.root / "postcommit-parent"; safe_parent.mkdir(mode=0o700)
        private = safe_parent / "evidence"; private.mkdir(mode=0o700)
        intent = ActionIntent(
            CustodyAction.RESET, request.project_name, request.service_id,
            request.observing_host, "git:" + reviewed,
        )
        baseline_fds = len(os.listdir("/proc/self/fd"))
        action = Publication().prepare_reset(intent, ResetRequest(
            project_name=request.project_name, service_id=request.service_id,
            observing_host=request.observing_host, known_hosts=request.known_hosts,
            source=GitResetSource(reviewed), catalog_path=request.catalog_path,
            catalog_source_root=request.catalog_source_root,
            repository_root=request.repository_root, transaction_root=request.transaction_root,
            private_diff_root=private, prohibited_roots=(),
        ))
        moved = self.fixture.application_data / "postcommit-parent"
        changed = False
        def move_after_response(phase, _plan) -> None:
            nonlocal changed
            if phase == "after_commit_response" and not changed:
                changed = True
                safe_parent.rename(moved)
                safe_parent.symlink_to(moved, target_is_directory=True)
        with self.assertRaises(PublicationRecoveryRequired):
            Publication(_fault_injector=move_after_response).publish_action(action)
        head = self.fixture._git("rev-parse", "HEAD").strip()
        self.assertNotEqual(before, head)
        self.assertEqual(before, self.fixture._git("rev-parse", "HEAD^").strip())
        self.assertTrue((action.publication._session.path / "journal.json").exists())
        self.assertTrue(action.diff_evidence.path.exists())
        recovered = Publication().recover(self._recovery_request(request))
        self.assertEqual("recovered-postcommit", recovered.outcome)
        self.assertEqual(head, self.fixture._git("rev-parse", "HEAD").strip())
        with self.assertRaises(PublicationRecoveryRequired):
            action.cleanup()
        self.assertEqual(baseline_fds, len(os.listdir("/proc/self/fd")))

    def test_reset_revalidates_ancestry_at_every_late_fault_boundary(self) -> None:
        request = self.fixture._request()
        Publication().publish(Publication().prepare(request))
        reviewed = self.fixture._git("rev-parse", "HEAD").strip()
        settings = self.fixture.source / "settings.json"
        settings.write_text('{"feature":"later"}\n'); settings.chmod(0o640)
        with self.fixture.allowlist.open("a") as stream:
            stream.write("settings.json\n")
        self.fixture.allowlist.chmod(0o600)
        self._refresh_source_desired(); Publication().publish(Publication().prepare(request))
        cases = (
            ("after_namespace_publication", False, False),
            ("after_index_verification", False, False),
            ("before_commit_launch", False, False),
            ("after_commit_response", True, False),
            ("commit_response", True, True),
            ("after_postcommit_readback", True, False),
            ("before_classification_start", True, False),
            ("after_ownership_classification", True, False),
            ("after_phase_classification-verified", True, False),
        )
        for index, (boundary, postcommit, lose_response) in enumerate(cases):
            with self.subTest(boundary=boundary):
                before = self.fixture._git("rev-parse", "HEAD").strip()
                safe_parent = self.fixture.root / f"late-{index}"
                safe_parent.mkdir(mode=0o700)
                private = safe_parent / "evidence"; private.mkdir(mode=0o700)
                intent = ActionIntent(
                    CustodyAction.RESET, request.project_name, request.service_id,
                    request.observing_host, "git:" + reviewed,
                )
                baseline_fds = len(os.listdir("/proc/self/fd"))
                action = Publication().prepare_reset(intent, ResetRequest(
                    project_name=request.project_name, service_id=request.service_id,
                    observing_host=request.observing_host, known_hosts=request.known_hosts,
                    source=GitResetSource(reviewed), catalog_path=request.catalog_path,
                    catalog_source_root=request.catalog_source_root,
                    repository_root=request.repository_root,
                    transaction_root=request.transaction_root,
                    private_diff_root=private, prohibited_roots=(),
                ))
                moved = self.fixture.application_data / f"late-{index}"
                changed = False
                def move_at_boundary(phase, _plan) -> None:
                    nonlocal changed
                    if phase == boundary and not changed:
                        changed = True
                        safe_parent.rename(moved)
                        safe_parent.symlink_to(moved, target_is_directory=True)
                        if lose_response:
                            raise KeyboardInterrupt()
                with self.assertRaises(PublicationRecoveryRequired):
                    Publication(_fault_injector=move_at_boundary).publish_action(action)
                head = self.fixture._git("rev-parse", "HEAD").strip()
                self.assertEqual(postcommit, head != before)
                if postcommit:
                    self.assertEqual(before, self.fixture._git("rev-parse", "HEAD^").strip())
                self.assertTrue((action.publication._session.path / "journal.json").exists())
                self.assertTrue(action.diff_evidence.path.exists())
                recovered = Publication().recover(self._recovery_request(request))
                self.assertEqual(
                    "recovered-postcommit" if postcommit else "recovered-precommit",
                    recovered.outcome,
                )
                self.assertEqual(head, self.fixture._git("rev-parse", "HEAD").strip())
                safe_parent.unlink(); moved.rename(safe_parent)
                try:
                    action.cleanup()
                except PublicationRecoveryRequired:
                    pass
                self.assertEqual(baseline_fds, len(os.listdir("/proc/self/fd")))
                self.assertEqual(
                    "unchanged\n", (self.fixture.application_data / "sentinel").read_text(),
                )
                if postcommit and index != len(cases) - 1:
                    Publication().publish(Publication().prepare(request))

    def test_reset_private_cleanup_revalidates_ancestry_at_every_boundary(self) -> None:
        request = self.fixture._request()
        Publication().publish(Publication().prepare(request))
        reviewed = self.fixture._git("rev-parse", "HEAD").strip()
        settings = self.fixture.source / "settings.json"
        settings.write_text('{"feature":"cleanup"}\n'); settings.chmod(0o640)
        with self.fixture.allowlist.open("a") as stream:
            stream.write("settings.json\n")
        self.fixture.allowlist.chmod(0o600)
        self._refresh_source_desired(); Publication().publish(Publication().prepare(request))
        boundaries = (
            "before_private_cleanup",
            "after_reset_source_removal_entry",
            "after_reset_source_removal",
            "after_private_cleanup",
        )
        for index, boundary in enumerate(boundaries):
            with self.subTest(boundary=boundary):
                before = self.fixture._git("rev-parse", "HEAD").strip()
                safe_parent = self.fixture.root / f"cleanup-parent-{index}"
                safe_parent.mkdir(mode=0o700)
                private = safe_parent / "evidence"; private.mkdir(mode=0o700)
                foreign = safe_parent / "foreign"; foreign.write_text("preserve\n")
                intent = ActionIntent(
                    CustodyAction.RESET, request.project_name, request.service_id,
                    request.observing_host, "git:" + reviewed,
                )
                baseline_fds = len(os.listdir("/proc/self/fd"))
                action = Publication().prepare_reset(intent, ResetRequest(
                    project_name=request.project_name, service_id=request.service_id,
                    observing_host=request.observing_host, known_hosts=request.known_hosts,
                    source=GitResetSource(reviewed), catalog_path=request.catalog_path,
                    catalog_source_root=request.catalog_source_root,
                    repository_root=request.repository_root,
                    transaction_root=request.transaction_root,
                    private_diff_root=private, prohibited_roots=(),
                ))
                reset_root = action._reset_source_root
                moved = self.fixture.application_data / f"cleanup-parent-{index}"
                changed = False
                def move_at_cleanup(phase, _plan) -> None:
                    nonlocal changed
                    if phase == boundary and not changed:
                        changed = True
                        safe_parent.rename(moved)
                        safe_parent.symlink_to(moved, target_is_directory=True)
                with self.assertRaises(PublicationRecoveryRequired):
                    Publication(_fault_injector=move_at_cleanup).publish_action(action)
                head = self.fixture._git("rev-parse", "HEAD").strip()
                self.assertNotEqual(before, head)
                self.assertEqual(before, self.fixture._git("rev-parse", "HEAD^").strip())
                self.assertTrue((action.publication._session.path / "journal.json").exists())
                self.assertTrue(action.diff_evidence.path.exists())
                self.assertEqual("preserve\n", (moved / "foreign").read_text())
                if boundary == "before_private_cleanup":
                    self.assertTrue(reset_root.exists())
                recovered = Publication().recover(self._recovery_request(request))
                self.assertEqual("recovered-postcommit", recovered.outcome)
                self.assertEqual(head, self.fixture._git("rev-parse", "HEAD").strip())
                self.assertEqual(before, self.fixture._git("rev-parse", "HEAD^").strip())
                safe_parent.unlink(); moved.rename(safe_parent)
                try:
                    action.cleanup()
                except PublicationRecoveryRequired:
                    pass
                self.assertEqual(baseline_fds, len(os.listdir("/proc/self/fd")))
                if index != len(boundaries) - 1:
                    Publication().publish(Publication().prepare(request))

    def test_reset_private_cleanup_preserves_inserted_source_object(self) -> None:
        request = self.fixture._request()
        Publication().publish(Publication().prepare(request))
        reviewed = self.fixture._git("rev-parse", "HEAD").strip()
        settings = self.fixture.source / "settings.json"
        settings.write_text('{"feature":"foreign"}\n'); settings.chmod(0o640)
        with self.fixture.allowlist.open("a") as stream:
            stream.write("settings.json\n")
        self.fixture.allowlist.chmod(0o600)
        self._refresh_source_desired(); Publication().publish(Publication().prepare(request))
        before = self.fixture._git("rev-parse", "HEAD").strip()
        safe_parent = self.fixture.root / "cleanup-foreign-parent"
        safe_parent.mkdir(mode=0o700)
        private = safe_parent / "evidence"; private.mkdir(mode=0o700)
        intent = ActionIntent(
            CustodyAction.RESET, request.project_name, request.service_id,
            request.observing_host, "git:" + reviewed,
        )
        baseline_fds = len(os.listdir("/proc/self/fd"))
        action = Publication().prepare_reset(intent, ResetRequest(
            project_name=request.project_name, service_id=request.service_id,
            observing_host=request.observing_host, known_hosts=request.known_hosts,
            source=GitResetSource(reviewed), catalog_path=request.catalog_path,
            catalog_source_root=request.catalog_source_root,
            repository_root=request.repository_root,
            transaction_root=request.transaction_root,
            private_diff_root=private, prohibited_roots=(),
        ))
        foreign = action._reset_source_root / "foreign"
        inserted = False
        def insert_foreign(phase, _plan) -> None:
            nonlocal inserted
            if phase == "before_private_cleanup" and not inserted:
                inserted = True
                foreign.write_text("preserve\n")
        with self.assertRaises(PublicationRecoveryRequired):
            Publication(_fault_injector=insert_foreign).publish_action(action)
        head = self.fixture._git("rev-parse", "HEAD").strip()
        self.assertNotEqual(before, head)
        self.assertEqual(before, self.fixture._git("rev-parse", "HEAD^").strip())
        self.assertEqual("preserve\n", foreign.read_text())
        self.assertTrue((action.publication._session.path / "journal.json").exists())
        self.assertTrue(action.diff_evidence.path.exists())
        recovered = Publication().recover(self._recovery_request(request))
        self.assertEqual("recovered-postcommit", recovered.outcome)
        with self.assertRaises(PublicationRecoveryRequired):
            action.cleanup()
        self.assertEqual(baseline_fds, len(os.listdir("/proc/self/fd")))

    def test_reset_journal_unlink_is_the_cleanup_linearization_point(self) -> None:
        request = self.fixture._request()
        Publication().publish(Publication().prepare(request))
        reviewed = self.fixture._git("rev-parse", "HEAD").strip()
        settings = self.fixture.source / "settings.json"
        settings.write_text('{"feature":"linearization"}\n'); settings.chmod(0o640)
        with self.fixture.allowlist.open("a") as stream:
            stream.write("settings.json\n")
        self.fixture.allowlist.chmod(0o600)
        self._refresh_source_desired(); Publication().publish(Publication().prepare(request))
        for index, boundary in enumerate((
            "before_journal_cleanup_unlink", "after_journal_cleanup_unlink",
        )):
            with self.subTest(boundary=boundary):
                before = self.fixture._git("rev-parse", "HEAD").strip()
                safe_parent = self.fixture.root / f"linearization-{index}"
                safe_parent.mkdir(mode=0o700)
                private = safe_parent / "evidence"; private.mkdir(mode=0o700)
                foreign = safe_parent / "foreign"; foreign.write_text("preserve\n")
                intent = ActionIntent(
                    CustodyAction.RESET, request.project_name, request.service_id,
                    request.observing_host, "git:" + reviewed,
                )
                baseline_fds = len(os.listdir("/proc/self/fd"))
                action = Publication().prepare_reset(intent, ResetRequest(
                    project_name=request.project_name, service_id=request.service_id,
                    observing_host=request.observing_host, known_hosts=request.known_hosts,
                    source=GitResetSource(reviewed), catalog_path=request.catalog_path,
                    catalog_source_root=request.catalog_source_root,
                    repository_root=request.repository_root,
                    transaction_root=request.transaction_root,
                    private_diff_root=private, prohibited_roots=(),
                ))
                moved = self.fixture.application_data / f"linearization-{index}"
                fired = False
                def move_at_unlink(phase, _plan) -> None:
                    nonlocal fired
                    if phase == boundary and not fired:
                        fired = True
                        safe_parent.rename(moved)
                        safe_parent.symlink_to(moved, target_is_directory=True)
                        if boundary == "after_journal_cleanup_unlink":
                            raise KeyboardInterrupt()
                expected = (
                    PublicationRecoveryRequired
                    if boundary == "before_journal_cleanup_unlink"
                    else KeyboardInterrupt
                )
                with self.assertRaises(expected):
                    Publication(_fault_injector=move_at_unlink).publish_action(action)
                head = self.fixture._git("rev-parse", "HEAD").strip()
                self.assertTrue(fired)
                self.assertNotEqual(before, head)
                self.assertEqual(before, self.fixture._git("rev-parse", "HEAD^").strip())
                self.assertFalse(action.publication._session.path.exists())
                self.assertTrue(action.diff_evidence.path.exists())
                self.assertEqual("preserve\n", (moved / "foreign").read_text())
                self.assertFalse(any(moved.glob("custody-reset-*")))
                if boundary == "before_journal_cleanup_unlink":
                    markers = list(request.transaction_root.glob("publication-*.journal"))
                    self.assertEqual(1, len(markers))
                    recovered = Publication().recover(self._recovery_request(request))
                    self.assertEqual("recovered-postcommit", recovered.outcome)
                else:
                    self.assertEqual([], list(request.transaction_root.iterdir()))
                    recovered = Publication().recover(self._recovery_request(request))
                    self.assertEqual("no-journal", recovered.outcome)
                self.assertEqual(head, self.fixture._git("rev-parse", "HEAD").strip())
                self.assertEqual([], list(request.transaction_root.iterdir()))
                safe_parent.unlink(); moved.rename(safe_parent)
                try:
                    action.cleanup()
                except PublicationRecoveryRequired:
                    pass
                self.assertEqual(baseline_fds, len(os.listdir("/proc/self/fd")))
                if index == 0:
                    Publication().publish(Publication().prepare(request))

        # An ordinary test-hook failure after durable unlink is completed success,
        # never a fabricated recovery-required state.
        Publication().publish(Publication().prepare(request))
        safe_parent = self.fixture.root / "linearization-completed"
        safe_parent.mkdir(mode=0o700)
        private = safe_parent / "evidence"; private.mkdir(mode=0o700)
        intent = ActionIntent(
            CustodyAction.RESET, request.project_name, request.service_id,
            request.observing_host, "git:" + reviewed,
        )
        action = Publication().prepare_reset(intent, ResetRequest(
            project_name=request.project_name, service_id=request.service_id,
            observing_host=request.observing_host, known_hosts=request.known_hosts,
            source=GitResetSource(reviewed), catalog_path=request.catalog_path,
            catalog_source_root=request.catalog_source_root,
            repository_root=request.repository_root,
            transaction_root=request.transaction_root,
            private_diff_root=private, prohibited_roots=(),
        ))
        def fail_after_completion(phase, _plan) -> None:
            if phase == "after_journal_cleanup_unlink":
                raise RuntimeError("test hook after completed transaction")
        result = Publication(_fault_injector=fail_after_completion).publish_action(action)
        self.assertEqual(result.commit, self.fixture._git("rev-parse", "HEAD").strip())
        self.assertEqual([], list(request.transaction_root.iterdir()))
        self.assertEqual(
            "no-journal", Publication().recover(self._recovery_request(request)).outcome,
        )
        with self.assertRaises(PublicationRecoveryRequired):
            action.cleanup()

    def test_delete_add_rename_publishes_under_hostile_git_rename_configuration(self) -> None:
        alpha = self.fixture.source / "alpha.conf"
        alpha.write_bytes(b"same bytes\n")
        alpha.chmod(0o640)
        with self.fixture.allowlist.open("a") as stream:
            stream.write("alpha.conf\n")
        self.fixture.allowlist.chmod(0o600)
        self._refresh_source_desired()
        destination = self.fixture.repo / "projects" / "custom-app"
        shutil.copytree(self.fixture.source, destination)
        self.fixture._git("add", "--", "projects/custom-app")
        self.fixture._git("commit", "-q", "-m", "existing alpha")
        before = self.fixture._git("rev-parse", "HEAD").strip()

        alpha.rename(self.fixture.source / "beta.conf")
        self.fixture.allowlist.write_text(
            self.fixture.allowlist.read_text().replace("alpha.conf\n", "beta.conf\n")
        )
        self.fixture.allowlist.chmod(0o600)
        self._refresh_source_desired()
        self.fixture._git("config", "status.renames", "copies")
        self.fixture._git("config", "diff.renames", "copies")

        result = Publication().publish(Publication().prepare(self.fixture._request()))

        self.assertEqual(before, result.parent_commit)
        self.assertEqual("custom", result.state)
        changed = self.fixture._git(
            "diff-tree", "--no-commit-id", "--name-status", "--no-renames", "-r", "-z",
            before, result.commit,
        ).split("\0")
        self.assertIn("D", changed)
        self.assertIn("projects/custom-app/alpha.conf", changed)
        self.assertIn("A", changed)
        self.assertIn("projects/custom-app/beta.conf", changed)
        self.assertEqual("", self.fixture._git(
            "status", "--porcelain=v1", "--untracked-files=all", "--ignored=matching",
        ))
        self.assertEqual(
            self.fixture._git("write-tree").strip(),
            self.fixture._git("show", "-s", "--format=%T", "HEAD").strip(),
        )

    def test_git_runner_retires_owned_group_on_every_exit_without_harming_sentinel(self) -> None:
        helper = self.fixture.root / "fake-git-helper.py"
        helper.write_text(
            """#!/usr/bin/env python3
import os, signal, subprocess, sys, time
if sys.argv[1] == 'child':
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    open(sys.argv[2], 'w').write(str(os.getpid()))
    time.sleep(30)
    raise SystemExit(0)
mode, pidfile = sys.argv[1:3]
subprocess.Popen([sys.executable, __file__, 'child', pidfile],
                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                 stderr=subprocess.DEVNULL, close_fds=True)
while not os.path.exists(pidfile):
    time.sleep(0.001)
if mode == 'overflow':
    os.write(1, b'x' * (4 * 1024 * 1024 + 1))
elif mode == 'error':
    raise SystemExit(7)
else:
    os.write(1, b'x')
    if mode in {'timeout', 'baseexception'}:
        time.sleep(30)
"""
        )
        helper.chmod(0o700)
        sentinel = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            start_new_session=True,
        )
        baseline_fds = len(os.listdir("/proc/self/fd"))

        class Fatal(BaseException):
            pass

        try:
            for mode in ("success", "timeout", "overflow", "error", "baseexception"):
                with self.subTest(mode=mode):
                    pidfile = self.fixture.root / f"{mode}.pid"
                    limits = replace(
                        publication_tests.publication_module.PUBLICATION_OPERATION_LIMITS,
                        elapsed_seconds=2.0, subprocess_seconds=1.0,
                        subprocesses=1, subprocess_output_bytes=8 * 1024 * 1024,
                        git_calls=1, git_output_bytes=8 * 1024 * 1024,
                    )
                    budget = publication_tests.publication_module.OperationBudget.start(limits)

                    def read_chunk(fd: int, size: int) -> bytes:
                        chunk = os.read(fd, size)
                        if mode == "baseexception" and chunk:
                            raise Fatal()
                        return chunk

                    if mode == "success":
                        self.assertEqual(
                            b"x", publication_tests.publication_module._run_git_process(
                                (sys.executable, str(helper), mode, str(pidfile)), (), {}, budget,
                                read_chunk=read_chunk,
                            ),
                        )
                    elif mode == "baseexception":
                        with self.assertRaises(Fatal):
                            publication_tests.publication_module._run_git_process(
                                (sys.executable, str(helper), mode, str(pidfile)), (), {}, budget,
                                read_chunk=read_chunk,
                            )
                    else:
                        with self.assertRaisesRegex(PublicationError, r"^publication refused$"):
                            publication_tests.publication_module._run_git_process(
                                (sys.executable, str(helper), mode, str(pidfile)), (), {}, budget,
                                read_chunk=read_chunk,
                            )
                    child_pid = int(pidfile.read_text())
                    for _ in range(100):
                        if not Path(f"/proc/{child_pid}").exists():
                            break
                        time.sleep(0.01)
                    self.assertFalse(Path(f"/proc/{child_pid}").exists())
                    self.assertIsNone(sentinel.poll())
                    self.assertLessEqual(len(os.listdir("/proc/self/fd")), baseline_fds + 1)
        finally:
            os.killpg(sentinel.pid, signal.SIGKILL)
            sentinel.wait()

    def test_fast_git_leader_retains_owned_group_until_detached_child_is_gone(self) -> None:
        helper = self.fixture.root / "fast-git-leader.py"
        helper.write_text(
            """#!/usr/bin/env python3
import os, signal, subprocess, sys, time
if sys.argv[1] == 'child':
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    open(sys.argv[2], 'w').write(str(os.getpid()))
    time.sleep(30)
    raise SystemExit(0)
pidfile = sys.argv[1]
subprocess.Popen([sys.executable, __file__, 'child', pidfile],
                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                 stderr=subprocess.DEVNULL, close_fds=True)
while not os.path.exists(pidfile):
    time.sleep(0.001)
os.write(1, b'x')
"""
        )
        helper.chmod(0o700)
        sentinel = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            start_new_session=True,
        )
        baseline_fds = len(os.listdir("/proc/self/fd"))

        class Fatal(BaseException):
            pass

        def exited_leader_getpgid(pid: int) -> int:
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                try:
                    state = Path(f"/proc/{pid}/stat").read_text().split()[2]
                except FileNotFoundError:
                    break
                if state == "Z":
                    break
                time.sleep(0.001)
            raise ProcessLookupError(pid)

        try:
            for mode in ("success", "baseexception", "timeout"):
                with self.subTest(mode=mode):
                    pidfile = self.fixture.root / f"fast-{mode}.pid"
                    limits = replace(
                        publication_tests.publication_module.PUBLICATION_OPERATION_LIMITS,
                        elapsed_seconds=2.0, subprocess_seconds=1.0,
                        subprocesses=1, subprocess_output_bytes=1024,
                        git_calls=1, git_output_bytes=1024,
                    )
                    budget = publication_tests.publication_module.OperationBudget.start(limits)

                    def read_chunk(fd: int, size: int) -> bytes:
                        chunk = os.read(fd, size)
                        if mode == "baseexception" and chunk:
                            raise Fatal()
                        return chunk

                    waitid = publication_tests.publication_module.os.waitid
                    if mode == "timeout":
                        waitid = mock.Mock(return_value=None)
                    with mock.patch.object(
                        publication_tests.publication_module.os,
                        "getpgid",
                        side_effect=exited_leader_getpgid,
                    ), mock.patch.object(
                        publication_tests.publication_module.os, "waitid", waitid,
                    ):
                        if mode == "success":
                            self.assertEqual(
                                b"x", publication_tests.publication_module._run_git_process(
                                    (sys.executable, str(helper), str(pidfile)), (), {}, budget,
                                    read_chunk=read_chunk,
                                ),
                            )
                        elif mode == "baseexception":
                            with self.assertRaises(Fatal):
                                publication_tests.publication_module._run_git_process(
                                    (sys.executable, str(helper), str(pidfile)), (), {}, budget,
                                    read_chunk=read_chunk,
                                )
                        else:
                            with self.assertRaisesRegex(PublicationError, r"^publication refused$"):
                                publication_tests.publication_module._run_git_process(
                                    (sys.executable, str(helper), str(pidfile)), (), {}, budget,
                                    read_chunk=read_chunk,
                                )
                    child_pid = int(pidfile.read_text())
                    for _ in range(100):
                        if not Path(f"/proc/{child_pid}").exists():
                            break
                        time.sleep(0.01)
                    self.assertFalse(Path(f"/proc/{child_pid}").exists())
                    self.assertIsNone(sentinel.poll())
                    self.assertLessEqual(len(os.listdir("/proc/self/fd")), baseline_fds + 1)
        finally:
            os.killpg(sentinel.pid, signal.SIGKILL)
            sentinel.wait()

    def test_git_runner_resolves_default_read_at_call_time(self) -> None:
        self.assertIsNone(
            publication_tests.publication_module._run_git_process.__kwdefaults__["read_chunk"]
        )
        limits = replace(
            publication_tests.publication_module.PUBLICATION_OPERATION_LIMITS,
            elapsed_seconds=2.0, subprocess_seconds=1.0,
            subprocesses=1, subprocess_output_bytes=1024,
            git_calls=1, git_output_bytes=1024,
        )
        budget = publication_tests.publication_module.OperationBudget.start(limits)
        original = publication_tests.publication_module.os.read
        calls = []

        def runtime_read(fd: int, size: int) -> bytes:
            calls.append((fd, size))
            return original(fd, size)

        with mock.patch.object(publication_tests.publication_module.os, "read", runtime_read):
            output = publication_tests.publication_module._run_git_process(
                (sys.executable, "-c", "print('runtime', end='')"), (), {}, budget,
            )
        self.assertEqual(output, b"runtime")
        self.assertGreater(len(calls), 0)

    def test_lost_commit_response_is_classified_by_read_back(self) -> None:
        calls = []

        def lose_response() -> None:
            calls.append("commit-created")
            raise RuntimeError("simulated lost response")

        plan = Publication().prepare(self.fixture._request())
        result = Publication(after_commit_hook=lose_response).publish(plan)

        self.assertEqual(calls, ["commit-created"])
        self.assertEqual(result.state, "custom")
        self.assertEqual(self.fixture._git("rev-list", "--count", "HEAD").strip(), "2")
        self.assertEqual(list(self.fixture.transactions.iterdir()), [])


    def test_real_commit_transport_error_is_classified_by_durable_read_back(self) -> None:
        plan = Publication().prepare(self.fixture._request())
        original = publication_tests.publication_module._git_command

        def lose_response(repository_fd, arguments, budget, **keywords):
            result = original(repository_fd, arguments, budget, **keywords)
            if arguments and arguments[0] == "commit":
                raise OSError("lost commit transport")
            return result

        with mock.patch.object(
            publication_tests.publication_module, "_git_command", side_effect=lose_response,
        ):
            result = Publication().publish(plan)
        self.assertEqual(result.state, "custom")
        self.assertEqual(self.fixture._git("rev-list", "--count", "HEAD").strip(), "2")

    def test_commit_response_system_exit_recognizes_exact_child_without_retry(self) -> None:
        plan = Publication().prepare(self.fixture._request())

        def interrupt(phase, _plan) -> None:
            if phase == "commit_response":
                raise SystemExit(91)

        result = Publication(_fault_injector=interrupt).publish(plan)
        self.assertEqual("custom", result.state)
        self.assertEqual("2", self.fixture._git("rev-list", "--count", "HEAD").strip())

    def test_foreign_child_after_commit_is_preserved_and_requires_recovery(self) -> None:
        plan = Publication().prepare(self.fixture._request())

        def foreign_child(phase, _plan) -> None:
            if phase != "after_commit_before_readback":
                return
            (self.fixture.repo / "foreign-after").write_text("preserve\n")
            self.fixture._git("add", "--", "foreign-after")
            self.fixture._git("commit", "-q", "-m", "foreign child")

        with self.assertRaisesRegex(
            PublicationRecoveryRequired, r"^publication preparation recovery required$",
        ):
            Publication(_fault_injector=foreign_child).publish(plan)
        self.assertEqual("3", self.fixture._git("rev-list", "--count", "HEAD").strip())
        self.assertEqual("preserve\n", (self.fixture.repo / "foreign-after").read_text())
        plan.cleanup()

    def _assert_preexisting_state_refused(self, mutate) -> None:
        plan = Publication().prepare(self.fixture._request())
        before = self.fixture._git("rev-parse", "HEAD").strip()
        mutate()
        status = self.fixture._git("status", "--porcelain=v1", "--ignored")
        with self.assertRaisesRegex(PublicationError, r"^publication refused$"):
            Publication().publish(plan)
        self.assertEqual(self.fixture._git("rev-parse", "HEAD").strip(), before)
        self.assertEqual(self.fixture._git("status", "--porcelain=v1", "--ignored"), status)
        plan.cleanup()

    def test_refuses_unrelated_staged_state_without_changing_it(self) -> None:
        def mutate() -> None:
            (self.fixture.repo / "staged").write_text("foreign\n")
            self.fixture._git("add", "--", "staged")
        self._assert_preexisting_state_refused(mutate)

    def test_refuses_unrelated_unstaged_state_without_changing_it(self) -> None:
        def mutate() -> None:
            (self.fixture.repo / "README").write_text("foreign\n")
        self._assert_preexisting_state_refused(mutate)

    def test_refuses_unrelated_untracked_state_without_changing_it(self) -> None:
        def mutate() -> None:
            (self.fixture.repo / "untracked").write_text("foreign\n")
        self._assert_preexisting_state_refused(mutate)

    def test_refuses_ignored_runtime_state_without_changing_it(self) -> None:
        (self.fixture.repo / ".gitignore").write_text("runtime/\n")
        self.fixture._git("add", ".gitignore")
        self.fixture._git("commit", "-q", "-m", "ignore runtime")

        def mutate() -> None:
            (self.fixture.repo / "runtime").mkdir()
            (self.fixture.repo / "runtime" / "state").write_text("foreign\n")
        self._assert_preexisting_state_refused(mutate)

    def test_refuses_clean_head_change_after_prepare_before_mutation(self) -> None:
        plan = Publication().prepare(self.fixture._request())
        (self.fixture.repo / "later").write_text("later\n")
        self.fixture._git("add", "--", "later")
        self.fixture._git("commit", "-q", "-m", "later")
        changed = self.fixture._git("rev-parse", "HEAD").strip()

        with self.assertRaisesRegex(PublicationError, r"^publication refused$"):
            Publication().publish(plan)

        self.assertEqual(self.fixture._git("rev-parse", "HEAD").strip(), changed)
        self.assertFalse((self.fixture.repo / "projects" / "custom-app").exists())
        plan.cleanup()

    def test_refuses_detached_head_before_mutation(self) -> None:
        plan = Publication().prepare(self.fixture._request())
        before = self.fixture._git("rev-parse", "HEAD").strip()
        self.fixture._git("checkout", "--detach", "-q", before)
        with self.assertRaisesRegex(PublicationError, r"^publication refused$"):
            Publication().publish(plan)
        self.assertFalse((self.fixture.repo / "projects" / "custom-app").exists())
        plan.cleanup()

    def test_prepare_refuses_unborn_detached_and_conflicted_git_states_exactly(self) -> None:
        unborn = self.fixture.root / "unborn"
        (unborn / "projects").mkdir(parents=True)
        self.fixture._git("init", "-q", str(unborn))
        request = replace(self.fixture._request(), repository_root=unborn)
        before_names = tuple(path.relative_to(unborn) for path in unborn.rglob("*"))
        with self.assertRaisesRegex(PublicationError, r"^publication preparation refused$"):
            Publication().prepare(request)
        self.assertEqual(before_names, tuple(path.relative_to(unborn) for path in unborn.rglob("*")))

        before_head = self.fixture._git("rev-parse", "HEAD").strip()
        self.fixture._git("checkout", "--detach", "-q", before_head)
        with self.assertRaisesRegex(PublicationError, r"^publication preparation refused$"):
            Publication().prepare(self.fixture._request())
        self.fixture._git("checkout", "-q", "main")

        conflict = self.fixture.repo / "conflict"
        conflict.write_text("base\n")
        self.fixture._git("add", "conflict")
        self.fixture._git("commit", "-q", "-m", "conflict base")
        def git_bytes(*arguments: str, data: bytes = b"") -> bytes:
            return subprocess.run(
                ("git", "-C", str(self.fixture.repo), *arguments), input=data,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True,
            ).stdout

        blob2 = git_bytes("hash-object", "-w", "--stdin", data=b"ours\n").decode().strip()
        blob3 = git_bytes("hash-object", "-w", "--stdin", data=b"theirs\n").decode().strip()
        git_bytes("update-index", "--index-info", data=(
            f"0 0000000000000000000000000000000000000000\tconflict\n"
            f"100644 {blob2} 2\tconflict\n100644 {blob3} 3\tconflict\n"
        ).encode())
        stages = self.fixture._git("ls-files", "-s", "--", "conflict")
        with self.assertRaisesRegex(PublicationError, r"^publication preparation refused$"):
            Publication().prepare(self.fixture._request())
        self.assertEqual(stages, self.fixture._git("ls-files", "-s", "--", "conflict"))

    def test_git_fault_boundaries_fail_closed_without_losing_foreign_stage(self) -> None:
        for phase in (
            "after_preparation_baseline", "before_namespace_publication",
            "after_namespace_publication", "after_exact_path_staging", "before_commit_launch",
        ):
            with self.subTest(phase=phase):
                plan = Publication().prepare(self.fixture._request())
                head = self.fixture._git("rev-parse", "HEAD").strip()

                def fault(observed, _plan) -> None:
                    if observed != phase:
                        return
                    foreign = self.fixture.repo / "foreign-stage"
                    foreign.write_text(phase + "\n")
                    self.fixture._git("add", "--", "foreign-stage")
                    raise KeyboardInterrupt()

                expected = KeyboardInterrupt if phase in {
                    "after_preparation_baseline", "before_namespace_publication"
                } else PublicationRecoveryRequired
                with self.assertRaises(expected):
                    Publication(_fault_injector=fault).publish(plan)
                self.assertEqual(head, self.fixture._git("rev-parse", "HEAD").strip())
                self.assertIn("foreign-stage", self.fixture._git("diff", "--cached", "--name-only"))
                self.fixture._git("reset", "-q", "HEAD", "--", "foreign-stage")
                (self.fixture.repo / "foreign-stage").unlink()
                plan.cleanup()
                destination = self.fixture.repo / "projects" / "custom-app"
                self.fixture._git("reset", "-q", "HEAD", "--", "projects/custom-app")
                if destination.exists():
                    destination.chmod(0o700)
                    for child in destination.rglob("*"):
                        child.chmod(0o700 if child.is_dir() else 0o600)
                    shutil.rmtree(destination)

    def test_local_hooks_and_attributes_cannot_execute_or_transform_bytes(self) -> None:
        sentinel = self.fixture.root / "hook-or-filter-ran"
        (self.fixture.repo / ".gitattributes").write_text("projects/** filter=hostile\n")
        self.fixture._git("add", ".gitattributes")
        self.fixture._git("commit", "-q", "-m", "attributes")
        self.fixture._git("config", "filter.hostile.clean", f"sh -c 'printf ran >> {sentinel}; cat'")
        hooks = self.fixture.repo / ".git" / "hooks"
        for name in ("pre-commit", "commit-msg", "post-commit"):
            hook = hooks / name
            hook.write_text(f"#!/bin/sh\nprintf ran >> {sentinel}\nexit 99\n")
            hook.chmod(0o755)
        self.assertFalse(sentinel.exists())
        plan = Publication().prepare(self.fixture._request())
        with self.assertRaisesRegex(PublicationError, r"^publication refused$"):
            Publication().publish(plan)
        self.assertFalse(sentinel.exists())
        self.assertFalse((self.fixture.repo / "projects" / "custom-app").exists())
        plan.cleanup()

        (self.fixture.repo / ".gitattributes").write_text("")
        self.fixture._git("add", ".gitattributes")
        self.fixture._git("-c", "core.hooksPath=/dev/null", "commit", "-q", "-m", "safe attrs")
        result = Publication().publish(Publication().prepare(self.fixture._request()))
        self.assertEqual("custom", result.state)
        self.assertFalse(sentinel.exists())

    def test_refuses_concurrent_publisher_before_mutation(self) -> None:
        plan = Publication().prepare(self.fixture._request())
        try:
            with self.assertRaisesRegex(
                PublicationError, r"^publication preparation refused$",
            ):
                Publication().prepare(self.fixture._request())
            self.assertFalse((self.fixture.repo / "projects" / "custom-app").exists())
        finally:
            plan.cleanup()

    def test_prepare_refuses_foreign_transaction_lock(self) -> None:
        lock_fd = os.open(self.fixture.transactions, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(PublicationError, r"^publication preparation refused$"):
                Publication().prepare(self.fixture._request())
        finally:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)

    def test_refuses_source_mutation_before_repository_mutation(self) -> None:
        plan = Publication().prepare(self.fixture._request())
        (self.fixture.source / "compose.yaml").write_text("changed\n")
        with self.assertRaisesRegex(PublicationError, r"^publication refused$"):
            Publication().publish(plan)
        self.assertFalse((self.fixture.repo / "projects" / "custom-app").exists())
        plan.cleanup()

    def test_refuses_candidate_mutation_before_repository_mutation(self) -> None:
        plan = Publication().prepare(self.fixture._request())
        plan.candidate.chmod(0o700)
        candidate = plan.candidate / "compose.yaml"
        candidate.chmod(0o600)
        candidate.write_text("changed\n")
        with self.assertRaisesRegex(PublicationError, r"^publication refused$"):
            Publication().publish(plan)
        self.assertFalse((self.fixture.repo / "projects" / "custom-app").exists())
        plan.cleanup()

    def test_refuses_destination_insertion_before_repository_mutation(self) -> None:
        plan = Publication().prepare(self.fixture._request())
        destination = self.fixture.repo / "projects" / "custom-app"
        destination.mkdir()
        (destination / "foreign").write_text("preserve\n")
        with self.assertRaises(PublicationError):
            Publication().publish(plan)
        self.assertEqual((destination / "foreign").read_text(), "preserve\n")
        plan.cleanup()

    def test_final_schema_valid_metadata_mutation_never_reports_success(self) -> None:
        plan = Publication().prepare(self.fixture._request())

        def mutate_destination() -> None:
            metadata = self.fixture.repo / "projects" / "custom-app" / "project.metadata.json"
            document = __import__("json").loads(metadata.read_text())
            document["evidence"]["configuration_commit"] = "f" * 40
            metadata.write_text(__import__("json").dumps(document, sort_keys=True, separators=(",", ":")) + "\n")

        with self.assertRaises(PublicationError):
            Publication(before_commit_hook=mutate_destination).publish(plan)
        self.assertEqual(self.fixture._git("rev-list", "--count", "HEAD").strip(), "1")

    def test_atomic_noreplace_preserves_insertion_at_rename_syscall(self) -> None:
        plan = Publication().prepare(self.fixture._request())
        destination = self.fixture.repo / "projects" / "custom-app"

        def insert_foreign() -> None:
            destination.mkdir()
            (destination / "foreign").write_text("preserve\n")

        with self.assertRaises(PublicationError):
            Publication(before_publish_rename_hook=insert_foreign).publish(plan)
        self.assertEqual((destination / "foreign").read_text(), "preserve\n")
        self.assertEqual(
            [path.name for path in (self.fixture.repo / "projects").iterdir()
             if path.name.startswith(".publication-")],
            [],
        )
        self.assertEqual(self.fixture._git("rev-list", "--count", "HEAD").strip(), "1")

    def test_post_rename_interrupt_preserves_exact_candidate_for_recovery(self) -> None:
        plan = Publication().prepare(self.fixture._request())

        def interrupt() -> None:
            raise RuntimeError("post-rename interruption")

        with self.assertRaises(PublicationError):
            Publication(after_publish_rename_hook=interrupt).publish(plan)
        destination = self.fixture.repo / "projects" / "custom-app"
        self.assertEqual(
            (destination / "project.metadata.json").read_bytes(),
            next(item.content for item in plan.inventory if item.path == "project.metadata.json"),
        )
        self.assertEqual(self.fixture._git("rev-list", "--count", "HEAD").strip(), "1")

    def test_noreplace_lost_response_is_classified_from_exact_destination(self) -> None:
        plan = Publication().prepare(self.fixture._request())
        candidate_identity = plan.candidate.stat().st_ino
        original = publication_tests.publication_module._renameat2

        def lose_response(*arguments):
            original(*arguments)
            raise KeyboardInterrupt()

        with mock.patch.object(
            publication_tests.publication_module, "_renameat2", side_effect=lose_response,
        ), self.assertRaisesRegex(
            PublicationRecoveryRequired,
            r"^publication preparation recovery required$",
        ):
            Publication().publish(plan)
        destination = self.fixture.repo / "projects" / "custom-app"
        self.assertEqual(candidate_identity, destination.stat().st_ino)
        self.assertFalse(plan.candidate.exists())
        self.assertEqual([], [
            path.name for path in (self.fixture.repo / "projects").iterdir()
            if path.name.startswith(".publication-")
        ])
        self.assertEqual(self.fixture._git("rev-list", "--count", "HEAD").strip(), "1")
        plan.cleanup()

    def test_exchange_race_preserves_old_foreign_and_new_without_public_temp(self) -> None:
        plan, destination, old_files = self._prepare_existing_update()
        before_head = self.fixture._git("rev-parse", "HEAD").strip()
        held_original = self.fixture.repo / "projects" / "custom-app-original"

        def replace_with_foreign() -> None:
            destination.rename(held_original)
            destination.mkdir()
            (destination / "foreign-sentinel").write_bytes(b"foreign sentinel\n")

        before_fds = len(os.listdir("/proc/self/fd"))
        with self.assertRaisesRegex(
            PublicationRecoveryRequired,
            r"^publication preparation recovery required$",
        ):
            Publication(before_publish_rename_hook=replace_with_foreign).publish(plan)

        self.assertEqual(
            old_files,
            {path.relative_to(held_original).as_posix(): path.read_bytes()
             for path in held_original.rglob("*") if path.is_file()},
        )
        self.assertEqual(b"foreign sentinel\n", (destination / "foreign-sentinel").read_bytes())
        self.assertTrue(plan.candidate.is_dir())
        self.assertEqual(
            {item.path: item.content for item in plan.inventory},
            {path.relative_to(plan.candidate).as_posix(): path.read_bytes()
             for path in plan.candidate.rglob("*") if path.is_file()},
        )
        self.assertEqual([], [
            path.name for path in (self.fixture.repo / "projects").iterdir()
            if path.name.startswith(".publication-")
        ])
        self.assertEqual(before_head, self.fixture._git("rev-parse", "HEAD").strip())
        self.assertEqual(before_fds, len(os.listdir("/proc/self/fd")))
        plan.cleanup()

    def _assert_exchange_race_interruption(self, phase: str) -> None:
        plan, destination, old_files = self._prepare_existing_update()
        before_head = self.fixture._git("rev-parse", "HEAD").strip()
        candidate_identity = plan.candidate.stat().st_ino
        old_identity = destination.stat().st_ino
        held_original = self.fixture.repo / "projects" / "custom-app-original"
        saw_exact_exchange = False

        def race() -> None:
            destination.rename(held_original)
            destination.mkdir()
            (destination / "foreign-sentinel").write_bytes(b"foreign sentinel\n")
            if phase == "before_exchange":
                raise KeyboardInterrupt()

        def interrupt() -> None:
            raise KeyboardInterrupt()

        def interrupt_after_exchange() -> None:
            nonlocal saw_exact_exchange
            saw_exact_exchange = (
                destination.stat().st_ino == candidate_identity
                and plan.candidate.stat().st_ino == old_identity
            )
            raise KeyboardInterrupt()

        keywords = {}
        if phase == "after_exchange":
            keywords["after_publish_rename_hook"] = interrupt_after_exchange
        else:
            keywords["before_publish_rename_hook"] = race
            if phase == "before_rollback":
                keywords["before_publish_rollback_hook"] = interrupt
            elif phase == "after_rollback":
                keywords["after_publish_rollback_hook"] = interrupt
        with self.assertRaisesRegex(
            PublicationRecoveryRequired,
            r"^publication preparation recovery required$",
        ):
            Publication(**keywords).publish(plan)
        self.assertEqual(before_head, self.fixture._git("rev-parse", "HEAD").strip())
        self.assertEqual([], [
            path.name for path in (self.fixture.repo / "projects").iterdir()
            if path.name.startswith(".publication-")
        ])
        if phase == "after_exchange":
            self.assertTrue(saw_exact_exchange)
            self.assertEqual(candidate_identity, destination.stat().st_ino)
            retained = plan.candidate.parent / "previous-project"
            self.assertEqual(old_identity, retained.stat().st_ino)
        else:
            self.assertEqual(candidate_identity, plan.candidate.stat().st_ino)
            self.assertEqual(b"foreign sentinel\n", (destination / "foreign-sentinel").read_bytes())
            self.assertEqual(old_identity, held_original.stat().st_ino)
            self.assertEqual(
                old_files,
                {path.relative_to(held_original).as_posix(): path.read_bytes()
                 for path in held_original.rglob("*") if path.is_file()},
            )
        plan.cleanup()

    def test_interrupt_before_exchange_is_classified_from_namespace(self) -> None:
        self._assert_exchange_race_interruption("before_exchange")

    def test_interrupt_immediately_after_exchange_is_classified_from_namespace(self) -> None:
        self._assert_exchange_race_interruption("after_exchange")

    def test_interrupt_before_rollback_still_restores_foreign_destination(self) -> None:
        self._assert_exchange_race_interruption("before_rollback")

    def test_interrupt_immediately_after_rollback_preserves_all_three(self) -> None:
        self._assert_exchange_race_interruption("after_rollback")

    def test_exchange_interruptions_preserve_exact_namespace_and_do_not_commit(self) -> None:
        for phase in ("after_publish_rename_hook",):
            with self.subTest(phase=phase):
                plan, destination, old_files = self._prepare_existing_update()
                before_head = self.fixture._git("rev-parse", "HEAD").strip()

                def interrupt() -> None:
                    raise KeyboardInterrupt()

                with self.assertRaisesRegex(
                    PublicationRecoveryRequired,
                    r"^publication preparation recovery required$",
                ):
                    Publication(**{phase: interrupt}).publish(plan)
                self.assertEqual(before_head, self.fixture._git("rev-parse", "HEAD").strip())
                self.assertEqual([], [
                    path.name for path in (self.fixture.repo / "projects").iterdir()
                    if path.name.startswith(".publication-")
                ])
                observed = {
                    path.relative_to(destination).as_posix(): path.read_bytes()
                    for path in destination.rglob("*") if path.is_file()
                }
                new_files = {item.path: item.content for item in plan.inventory}
                self.assertIn(observed, (old_files, new_files))
                session_files = {
                    path.relative_to(plan.candidate.parent.parent).as_posix(): path.read_bytes()
                    for path in plan.candidate.parent.parent.rglob("*") if path.is_file()
                }
                for name, content in (old_files if observed == new_files else new_files).items():
                    self.assertIn(content, session_files.values(), name)
                plan.cleanup()


if __name__ == "__main__":
    unittest.main()
