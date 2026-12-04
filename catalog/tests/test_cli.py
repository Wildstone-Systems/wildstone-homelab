from __future__ import annotations

import json
import subprocess
import sys
import unittest
from pathlib import Path

from catalog.tests import test_publication as publication_tests

HOST_ID = publication_tests.HOST_ID
SERVICE_ID = publication_tests.SERVICE_ID


class CatalogCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fixture = publication_tests.PublicationPrepareTests(
            "test_prepare_custom_project_is_read_only"
        )
        self.fixture.setUp()
        self.known_hosts = self.fixture.root / "known-hosts.json"
        self.known_hosts.write_text(
            json.dumps({"schema_version": 1, "hosts": {HOST_ID: ["custom-app"]}}, sort_keys=True) + "\n",
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self.fixture.tearDown()

    def _arguments(self, command: str) -> list[str]:
        return [
            sys.executable, "-m", "catalog", command,
            "--repo", str(self.fixture.repo),
            "--catalog", str(self.fixture._request().catalog_path),
            "--known-hosts", str(self.known_hosts),
            "--host", HOST_ID,
            "--project", "custom-app",
            "--private-root", str(self.fixture.transactions),
            "--source", str(self.fixture.source),
            "--allowlist", str(self.fixture.allowlist),
            "--service-id", SERVICE_ID,
            "--catalog-source-root", str(self.fixture._request().catalog_source_root),
        ]

    def test_publish_prepares_and_commits_in_one_process(self) -> None:
        result = subprocess.run(
            self._arguments("publish"), cwd=Path(__file__).resolve().parents[2],
            text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        document = json.loads(result.stdout)
        self.assertEqual(document["project"], "custom-app")
        self.assertEqual(document["result"], "published")
        self.assertEqual(document["state"], "custom")
        self.assertEqual(result.stdout, json.dumps(document, sort_keys=True, separators=(",", ":")) + "\n")
        self.assertEqual(result.stderr, "")

    def test_rejects_unlisted_mutation_command_with_redacted_error(self) -> None:
        result = subprocess.run(
            [sys.executable, "-m", "catalog", "push"],
            text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr, "catalog command refused\n")

    def test_prepare_reports_closed_plan_without_repository_mutation(self) -> None:
        before = self.fixture._git("rev-parse", "HEAD").strip()
        result = subprocess.run(
            self._arguments("prepare"), cwd=Path(__file__).resolve().parents[2],
            text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        document = json.loads(result.stdout)
        self.assertEqual(document["project"], "custom-app")
        self.assertEqual(document["result"], "prepared")
        self.assertEqual(self.fixture._git("rev-parse", "HEAD").strip(), before)
        self.assertEqual(list(self.fixture.transactions.iterdir()), [])

    def test_status_delegates_to_authoritative_ownership_report(self) -> None:
        result = subprocess.run(
            [sys.executable, "-m", "catalog", "status",
             "--repo", str(self.fixture.repo),
             "--catalog", str(self.fixture._request().catalog_path),
             "--known-hosts", str(self.known_hosts), "--host", HOST_ID],
            cwd=Path(__file__).resolve().parents[2], text=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            result.stdout,
            '{"projects":[],"result":"clean","schema_version":1}\n',
        )
        self.assertEqual(result.stderr, "")

    def test_recover_reports_task7_pending_without_mutation(self) -> None:
        result = subprocess.run(
            [sys.executable, "-m", "catalog", "recover", "--repo", str(self.fixture.repo),
             "--catalog", str(self.fixture._request().catalog_path), "--known-hosts", str(self.known_hosts),
             "--host", HOST_ID, "--project", "custom-app", "--private-root", str(self.fixture.transactions)],
            text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self.assertEqual(result.returncode, 3)
        self.assertEqual(
            result.stdout,
            '{"project":"custom-app","result":"recovery-unsupported-pending-task7"}\n',
        )
        self.assertEqual(result.stderr, "catalog recovery pending\n")


if __name__ == "__main__":
    unittest.main()
