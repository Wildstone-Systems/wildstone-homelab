#!/usr/bin/env python3
from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest

from catalog.schema import OperationBudget, OperationLimits, ValidationError

ROOT = Path(__file__).resolve().parents[3]
HELPER = ROOT / "platform" / "arcane" / "safe_copy.py"


def load_helper():
    spec = importlib.util.spec_from_file_location("arcane_safe_copy", HELPER)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class SafeCopyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.source = self.root / "source"
        self.destination = self.root / "destination"
        self.source.mkdir(); self.destination.mkdir()
        self.allowlist = self.root / "allowlist"

    def tearDown(self) -> None:
        self.temp.cleanup()

    def run_cli(self):
        return subprocess.run(
            ["python3", str(HELPER), "--source", str(self.source), "--destination", str(self.destination), "--allowlist", str(self.allowlist)],
            text=True, capture_output=True,
        )

    def test_safe_nested_copy_is_exact_private_and_durable(self) -> None:
        nested = self.source / "config"; nested.mkdir()
        payload = b"services:\n  app:\n    image: example.invalid/app@sha256:" + b"1" * 64 + b"\n"
        (self.source / "compose.yaml").write_bytes(payload)
        (nested / "settings.yaml").write_bytes(b"enabled: true\n")
        os.chmod(self.source / "compose.yaml", 0o640)
        os.chmod(nested / "settings.yaml", 0o644)
        self.allowlist.write_text("compose.yaml\nconfig/settings.yaml\n")
        result = self.run_cli()
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual("", result.stdout); self.assertEqual("", result.stderr)
        self.assertEqual(payload, (self.destination / "compose.yaml").read_bytes())
        self.assertEqual(b"enabled: true\n", (self.destination / "config/settings.yaml").read_bytes())
        self.assertEqual(0o600, stat.S_IMODE((self.destination / "compose.yaml").stat().st_mode))
        self.assertEqual([], list(self.destination.rglob(".arcane-copy-*")))

    def test_intermediate_source_and_destination_symlinks_are_refused_without_path_echo(self) -> None:
        outside = self.root / "outside"; outside.mkdir(); (outside / "compose.yaml").write_text("attacker\n")
        (self.source / "nested").symlink_to(outside, target_is_directory=True)
        self.allowlist.write_text("nested/compose.yaml\n")
        result = self.run_cli()
        self.assertNotEqual(0, result.returncode); self.assertEqual("safe copy refused\n", result.stderr)
        self.assertNotIn(str(outside), result.stderr); self.assertFalse((self.destination / "nested").exists())
        (self.source / "nested").unlink(); (self.source / "nested").mkdir(); (self.source / "nested/compose.yaml").write_text("safe\n")
        destination_outside = self.root / "destination-outside"; destination_outside.mkdir()
        (self.destination / "nested").symlink_to(destination_outside, target_is_directory=True)
        result = self.run_cli()
        self.assertNotEqual(0, result.returncode); self.assertEqual("safe copy refused\n", result.stderr)
        self.assertFalse((destination_outside / "compose.yaml").exists())

    def test_allowlist_rejects_escape_duplicates_case_collisions_overlap_and_controls(self) -> None:
        cases = (
            "../compose.yaml\n",
            "/compose.yaml\n",
            "compose.yaml\ncompose.yaml\n",
            "Config/file.yaml\nconfig/file.yaml\n",
            "config\nconfig/file.yaml\n",
            "bad\x01name\n",
            "a//b\n",
        )
        for content in cases:
            with self.subTest(content=repr(content)):
                self.allowlist.write_text(content)
                result = self.run_cli()
                self.assertNotEqual(0, result.returncode)
                self.assertEqual("safe copy refused\n", result.stderr)

    def test_special_hardlinked_executable_and_oversize_sources_are_refused(self) -> None:
        helper = load_helper()
        path = self.source / "compose.yaml"
        path.write_text("safe\n"); self.allowlist.write_text("compose.yaml\n")
        os.link(path, self.source / "alias.yaml")
        self.assertNotEqual(0, self.run_cli().returncode)
        (self.source / "alias.yaml").unlink(); os.chmod(path, 0o755)
        self.assertNotEqual(0, self.run_cli().returncode)
        os.chmod(path, 0o600); path.write_bytes(b"x" * (helper.MAX_FILE_BYTES + 1))
        self.assertNotEqual(0, self.run_cli().returncode)
        path.unlink(); os.mkfifo(path)
        self.assertNotEqual(0, self.run_cli().returncode)

    def test_component_swap_race_is_detected_before_copy(self) -> None:
        helper = load_helper()
        nested = self.source / "nested"; nested.mkdir(); (nested / "compose.yaml").write_text("reviewed\n")
        self.allowlist.write_text("nested/compose.yaml\n")
        swapped = False
        def hook(components):
            nonlocal swapped
            if components == ("nested",) and not swapped:
                swapped = True
                nested.rename(self.source / "held")
                nested.mkdir(); (nested / "compose.yaml").write_text("attacker\n")
        with self.assertRaises(helper.SafeCopyError):
            helper.copy_allowlisted(self.source, self.destination, self.allowlist, component_hook=hook)
        self.assertTrue(swapped)
        self.assertFalse((self.destination / "nested/compose.yaml").exists())

    def test_shared_budget_charges_each_traversed_filesystem_entry(self) -> None:
        helper = load_helper()
        nested = self.source / "nested"
        nested.mkdir()
        (nested / "compose.yaml").write_text("safe\n")
        (nested / "compose.yaml").chmod(0o640)
        self.allowlist.write_text("nested/compose.yaml\n")
        budget = OperationBudget.start(OperationLimits(filesystem_entries=3))
        with self.assertRaisesRegex(
            ValidationError, r"^publication work budget exhausted$",
        ):
            helper.copy_allowlisted(
                self.source, self.destination, self.allowlist,
                operation_budget=budget,
            )
        self.assertFalse((self.destination / "nested/compose.yaml").exists())


if __name__ == "__main__":
    unittest.main()
