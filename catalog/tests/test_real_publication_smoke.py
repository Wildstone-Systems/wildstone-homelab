"""Boundary and lifecycle tests for the isolated publication smoke."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock


class RealPublicationSmokeTests(unittest.TestCase):
    def _fresh_root(self) -> tuple[tempfile.TemporaryDirectory[str], Path]:
        temporary = tempfile.TemporaryDirectory(prefix="wildstone-smoke-test-", dir="/var/tmp")
        return temporary, Path(temporary.name)

    def test_driver_rejects_hostile_and_unsafe_roots_before_behavior(self) -> None:
        from catalog.tests import real_publication_smoke as smoke

        class HostilePath:
            def __fspath__(self) -> str:
                raise AssertionError("hostile path behavior executed")

        rejected: tuple[object, ...] = (
            HostilePath(),
            str(Path("/var/tmp/not-a-path-object")),
            Path("relative"),
            smoke.CHECKOUT,
            smoke.CHECKOUT.parent,
            Path.home(),
            Path("/"),
        )
        for root in rejected:
            with self.subTest(root=type(root).__name__), self.assertRaisesRegex(
                smoke.SmokeError, "^publication qualification refused$"
            ):
                smoke.run(root)  # type: ignore[arg-type]

        temporary, root = self._fresh_root()
        try:
            (root / "occupied").write_text("x", encoding="utf-8")
            with self.assertRaisesRegex(smoke.SmokeError, "^publication qualification refused$"):
                smoke.run(root)
        finally:
            temporary.cleanup()

    def test_alias_and_mount_surprises_are_rejected(self) -> None:
        from catalog.tests import real_publication_smoke as smoke

        temporary, root = self._fresh_root()
        alias = root.parent / (root.name + "-alias")
        alias.symlink_to(root, target_is_directory=True)
        try:
            with self.assertRaisesRegex(smoke.SmokeError, "^publication qualification refused$"):
                smoke.run(alias)
        finally:
            alias.unlink()
            temporary.cleanup()

        temporary, root = self._fresh_root()
        try:
            with mock.patch.object(os.path, "ismount", return_value=True):
                with self.assertRaisesRegex(smoke.SmokeError, "^publication qualification refused$"):
                    smoke.run(root)
        finally:
            temporary.cleanup()

    def test_network_is_denied_without_attempting_external_access(self) -> None:
        from catalog.tests import real_publication_smoke as smoke

        with self.assertRaisesRegex(smoke.SmokeError, "^network disabled$"):
            smoke._deny_network()
        with smoke.denied_network():
            import socket
            import urllib.request

            with self.assertRaisesRegex(smoke.SmokeError, "^network disabled$"):
                socket.socket()
            with self.assertRaisesRegex(smoke.SmokeError, "^network disabled$"):
                urllib.request.urlopen("https://invalid.example")

    def test_real_lifecycle_is_deterministic_secret_free_and_cleans_exactly(self) -> None:
        from catalog.tests import real_publication_smoke as smoke

        records: list[dict[str, object]] = []
        for _ in range(2):
            temporary, root = self._fresh_root()
            root_name = root.name
            try:
                record = smoke.run(root)
                records.append(record)
                self.assertFalse(root.exists())
                serialized = smoke.encode_success(record)
                self.assertEqual(serialized, json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n")
                self.assertNotIn(root_name, serialized)
                self.assertEqual(
                    set(record),
                    {"bundle", "cleanup", "commits", "digests", "result", "schema_version", "skipped_capabilities", "states"},
                )
                self.assertEqual(record["result"], "pass")
                self.assertEqual(record["cleanup"], {"paths": 0, "processes": 0, "repositories": 0, "worktrees": 0})
                self.assertEqual(record["states"], ["managed", "modified", "custom", "dirty", "pending"])
                self.assertEqual(record["commits"], {"lost_response": 1, "published": 3})
                self.assertEqual(record["bundle"], {"mode": "0600", "restored": True, "separation": True})
                self.assertRegex(str(record["digests"]), r"^[^/]*$")
            finally:
                temporary.cleanup()
        normalized = []
        for record in records:
            copy = dict(record)
            copy["digests"] = {key: "<digest>" for key in copy["digests"]}  # type: ignore[index]
            normalized.append(copy)
        self.assertEqual(normalized[0], normalized[1])

    def test_baseexception_cleanup_removes_owned_tree_and_processes(self) -> None:
        from catalog.tests import real_publication_smoke as smoke

        temporary, root = self._fresh_root()
        try:
            with mock.patch.object(smoke, "_qualification", side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    smoke.run(root)
            self.assertFalse(root.exists())
            self.assertEqual(smoke._owned_processes(), ())
        finally:
            temporary.cleanup()

    def test_cli_emits_exactly_one_json_record_and_newline(self) -> None:
        from catalog.tests import real_publication_smoke as smoke

        stream = io.StringIO()
        with mock.patch("sys.stdout", stream):
            self.assertEqual(smoke.main([]), 0)
        raw = stream.getvalue()
        self.assertEqual(raw.count("\n"), 1)
        self.assertEqual(json.loads(raw)["result"], "pass")


if __name__ == "__main__":
    unittest.main()
