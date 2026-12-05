from __future__ import annotations

import json
import os
import stat
import subprocess
import unittest
from dataclasses import replace
from pathlib import Path

from catalog.publication import Publication
from catalog.tests import test_publication as publication_tests

ROOT = Path(__file__).resolve().parents[3]
HELPER = ROOT / "platform" / "arcane" / "source_custody.py"


class SourceCustodyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fixture = publication_tests.PublicationPrepareTests(
            "test_prepare_custom_project_is_read_only"
        )
        self.fixture.setUp()
        self.arcane_root = self.fixture.root / "arcane"
        self.live_parent = self.arcane_root / "projects"
        self.live_parent.mkdir(parents=True)
        self.live_source = self.live_parent / "custom-app"
        self.fixture.source.rename(self.live_source)
        self.custody_root = self.fixture.root / "source-custody"
        self.transaction_root = self.fixture.root / "publication-transactions"
        self.custody_root.mkdir(mode=0o700)
        self.transaction_root.mkdir(mode=0o700)
        self.session_id = "1" * 32

    def tearDown(self) -> None:
        self.fixture.tearDown()

    def _command(self, **overrides: Path | str) -> list[str]:
        values: dict[str, Path | str] = {
            "source": self.live_source,
            "arcane-root": self.arcane_root,
            "custody-root": self.custody_root,
            "transaction-root": self.transaction_root,
            "session-id": self.session_id,
        }
        values.update(overrides)
        command = ["python3", str(HELPER), "relocate"]
        for key, value in values.items():
            command.extend(("--" + key, str(value)))
        return command

    def test_relocate_then_publish_keeps_source_custody_separate(self) -> None:
        before = self.live_source.stat(follow_symlinks=False)
        result = subprocess.run(self._command(), cwd=ROOT, capture_output=True)
        self.assertEqual(0, result.returncode, result.stderr.decode())
        self.assertEqual(
            {"result": "relocated", "session": "custody-" + self.session_id},
            json.loads(result.stdout),
        )
        relocated = self.custody_root / ("custody-" + self.session_id) / "source"
        after = relocated.stat(follow_symlinks=False)
        self.assertFalse(self.live_source.exists())
        self.assertEqual((before.st_dev, before.st_ino, stat.S_IFMT(before.st_mode)),
                         (after.st_dev, after.st_ino, stat.S_IFMT(after.st_mode)))
        self.assertEqual(0o500, stat.S_IMODE(after.st_mode))
        self.assertEqual(
            0o700,
            stat.S_IMODE(relocated.parent.stat(follow_symlinks=False).st_mode),
        )
        for root, directories, files in os.walk(relocated):
            for name in directories + files:
                self.assertEqual(
                    0,
                    stat.S_IMODE((Path(root) / name).stat(follow_symlinks=False).st_mode)
                    & 0o222,
                )
        self.assertEqual([], list(self.transaction_root.iterdir()))
        self.assertFalse(relocated.resolve().is_relative_to(self.arcane_root.resolve()))
        self.assertFalse(relocated.resolve().is_relative_to(self.transaction_root.resolve()))

        request = replace(
            self.fixture._request(),
            source_directory=relocated,
            transaction_root=self.transaction_root,
        )
        plan = Publication().prepare(request)
        published = Publication().publish(plan)
        self.assertEqual("custom", published.state)
        self.assertTrue(relocated.is_dir())
        self.assertEqual((after.st_dev, after.st_ino),
                         (relocated.stat().st_dev, relocated.stat().st_ino))
        self.assertEqual([], list(self.transaction_root.iterdir()))
        self.assertEqual("", self.fixture._git("status", "--porcelain=v1", "--ignored"))

    def test_combined_custody_and_transaction_root_is_refused_without_move(self) -> None:
        before = self.live_source.stat(follow_symlinks=False)
        result = subprocess.run(
            self._command(**{"transaction-root": self.custody_root}),
            cwd=ROOT, capture_output=True,
        )
        self.assertEqual(2, result.returncode)
        self.assertEqual(b'{"result":"relocation-refused"}\n', result.stdout)
        self.assertEqual((before.st_dev, before.st_ino),
                         (self.live_source.stat().st_dev, self.live_source.stat().st_ino))
        self.assertEqual([], list(self.custody_root.iterdir()))

    def test_case_colliding_custody_session_is_refused_without_move(self) -> None:
        (self.custody_root / ("CUSTODY-" + self.session_id)).mkdir(mode=0o700)
        result = subprocess.run(self._command(), cwd=ROOT, capture_output=True)
        self.assertEqual(2, result.returncode)
        self.assertEqual(b'{"result":"relocation-refused"}\n', result.stdout)
        self.assertTrue(self.live_source.is_dir())


if __name__ == "__main__":
    unittest.main()
