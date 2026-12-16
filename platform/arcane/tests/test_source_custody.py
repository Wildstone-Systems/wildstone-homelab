from __future__ import annotations

import importlib.util
import json
import os
import stat
import subprocess
import sys
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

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
        spec = importlib.util.spec_from_file_location("source_custody_tested", HELPER)
        assert spec is not None and spec.loader is not None
        self.module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = self.module
        spec.loader.exec_module(self.module)

    def tearDown(self) -> None:
        self.module._TEST_FAULT_INJECTOR = None
        self.fixture.tearDown()

    def _args(self, **overrides: Path | str):
        values: dict[str, Path | str] = {
            "source": self.live_source,
            "arcane_root": self.arcane_root,
            "custody_root": self.custody_root,
            "transaction_root": self.transaction_root,
            "session_id": self.session_id,
        }
        values.update({key.replace("-", "_"): value for key, value in overrides.items()})
        return self.module._Arguments(**{key: str(value) for key, value in values.items()})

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

    def test_closed_help_describes_exact_relocation_inputs_without_path_access(self) -> None:
        result = subprocess.run(
            [sys.executable, str(HELPER), "--help"], cwd=ROOT,
            text=True, capture_output=True, env={"HOME": "/must-not-be-read"},
        )
        self.assertEqual(0, result.returncode)
        self.assertEqual(
            "usage: source_custody.py relocate --source PATH --arcane-root PATH --custody-root PATH --transaction-root PATH --session-id HEX32\n",
            result.stdout,
        )
        self.assertEqual("", result.stderr)
        self.assertLessEqual(len(result.stdout.encode()), 192)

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

    def test_nested_root_descriptor_overlap_is_refused_without_move(self) -> None:
        nested = self.custody_root / "transaction"
        nested.mkdir(mode=0o700)
        result = subprocess.run(
            self._command(**{"transaction-root": nested}), cwd=ROOT, capture_output=True,
        )
        self.assertEqual(2, result.returncode)
        self.assertTrue(self.live_source.is_dir())
        self.assertEqual([], list(nested.iterdir()))

    def test_case_colliding_custody_session_is_refused_without_move(self) -> None:
        (self.custody_root / ("CUSTODY-" + self.session_id)).mkdir(mode=0o700)
        result = subprocess.run(self._command(), cwd=ROOT, capture_output=True)
        self.assertEqual(2, result.returncode)
        self.assertEqual(b'{"result":"relocation-refused"}\n', result.stdout)
        self.assertTrue(self.live_source.is_dir())

    def _assert_symlink_refused(self, option: str, path: Path) -> None:
        result = subprocess.run(
            self._command(**{option: path}), cwd=ROOT, capture_output=True,
        )
        self.assertEqual(2, result.returncode)
        self.assertEqual(b'{"result":"relocation-refused"}\n', result.stdout)
        self.assertTrue(self.live_source.is_dir())
        self.assertEqual([], list(self.custody_root.iterdir()))

    def test_source_intermediate_symlink_is_refused_before_move(self) -> None:
        alias = self.fixture.root / "arcane-alias"
        alias.symlink_to(self.arcane_root, target_is_directory=True)
        self._assert_symlink_refused("source", alias / "projects" / "custom-app")

    def test_custody_intermediate_symlink_is_refused_before_move(self) -> None:
        alias = self.fixture.root / "custody-alias"
        alias.symlink_to(self.custody_root, target_is_directory=True)
        self._assert_symlink_refused("custody-root", alias)

    def test_transaction_intermediate_symlink_is_refused_before_move(self) -> None:
        alias = self.fixture.root / "transaction-alias"
        alias.symlink_to(self.transaction_root, target_is_directory=True)
        self._assert_symlink_refused("transaction-root", alias)

    def test_bounded_enumeration_consumes_only_limit_plus_one(self) -> None:
        consumed = 0

        class Synthetic:
            def __iter__(self):
                return self

            def __next__(self):
                nonlocal consumed
                if consumed >= 10_000:
                    raise StopIteration
                consumed += 1
                return mock.Mock(name=f"entry-{consumed}")

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        budget = self.module.SourceCustodyBudget.for_tests(entries=4)
        with mock.patch.object(self.module.os, "scandir", return_value=Synthetic()):
            with self.assertRaises(self.module.CustodyError):
                self.module._scan_bounded(99, budget, local_limit=3)
        self.assertEqual(4, consumed)

    def test_namespace_budget_exact_boundary_and_first_over(self) -> None:
        budget = self.module.SourceCustodyBudget.for_tests(entries=3)
        for _ in range(3):
            budget.charge_entry()
        self.assertEqual(3, budget.entries)
        with self.assertRaises(self.module.CustodyError):
            budget.charge_entry()

    def test_file_byte_object_depth_and_deadline_budgets_are_exact(self) -> None:
        limits = self.module.SourceCustodyLimits(
            elapsed_seconds=60.0, entries=2, files=1, bytes=3, objects=1, depth=1,
        )
        budget = self.module.SourceCustodyBudget(limits)
        budget.charge_file(3)
        budget.charge_object(1)
        self.assertEqual((1, 3, 1), (budget.files, budget.bytes, budget.objects))
        with self.assertRaises(self.module.CustodyError):
            budget.charge_file(1)
        with self.assertRaises(self.module.CustodyError):
            self.module.SourceCustodyBudget(limits).charge_object(2)
        started = 100.0
        exact_boundary = self.module.SourceCustodyBudget(limits, started=started)
        with mock.patch.object(self.module.time, "monotonic", return_value=160.0):
            exact_boundary.check()
        first_over = self.module.SourceCustodyBudget(limits, started=started)
        with mock.patch.object(self.module.time, "monotonic", return_value=160.000001):
            with self.assertRaises(self.module.CustodyError):
                first_over.check()

    def _fd_count(self) -> int:
        return len(list(Path("/proc/self/fd").iterdir()))

    def test_source_final_replacement_at_open_boundary_is_refused(self) -> None:
        retained = self.live_parent / "custom-app-retained"
        marker = self.live_source / "foreign"

        def fault(event: str, _name: str | None) -> None:
            if event == "before_source_open" and not retained.exists():
                self.live_source.rename(retained)
                self.live_source.mkdir()
                marker.write_text("foreign", encoding="utf-8")

        self.module._TEST_FAULT_INJECTOR = fault
        with self.assertRaises(self.module.CustodyError):
            self.module.relocate(self._args())
        self.assertEqual("foreign", marker.read_text(encoding="utf-8"))
        self.assertTrue((retained / "compose.yaml").is_file())
        self.assertEqual([], list(self.custody_root.iterdir()))

    def test_component_replacement_during_walk_is_refused_without_fd_leak(self) -> None:
        before_fds = self._fd_count()
        retained = self.arcane_root / "projects-retained"
        foreign = self.arcane_root / "projects" / "foreign"
        fired = False

        def fault(event: str, name: str | None) -> None:
            nonlocal fired
            if event == "after_component_open" and name == "projects" and not fired:
                fired = True
                self.live_parent.rename(retained)
                self.live_parent.mkdir()
                foreign.write_text("foreign", encoding="utf-8")

        self.module._TEST_FAULT_INJECTOR = fault
        with self.assertRaises(self.module.CustodyError):
            self.module.relocate(self._args())
        self.assertEqual("foreign", foreign.read_text(encoding="utf-8"))
        self.assertTrue((retained / "custom-app").is_dir())
        self.assertEqual(before_fds, self._fd_count())

    def test_root_replacement_before_rename_preserves_source_and_foreign_root(self) -> None:
        retained = self.transaction_root.with_name("transaction-retained")
        marker = self.transaction_root / "foreign"

        def fault(event: str, _name: str | None) -> None:
            if event == "before_pre_rename_revalidation" and not retained.exists():
                self.transaction_root.rename(retained)
                self.transaction_root.mkdir(mode=0o700)
                marker.write_text("foreign", encoding="utf-8")

        self.module._TEST_FAULT_INJECTOR = fault
        with self.assertRaises(self.module.CustodyError):
            self.module.relocate(self._args())
        self.assertTrue(self.live_source.is_dir())
        self.assertEqual("foreign", marker.read_text(encoding="utf-8"))
        self.assertEqual([], list(self.custody_root.iterdir()))

    def test_root_replacement_after_relocation_preserves_custody_evidence(self) -> None:
        retained = self.custody_root.with_name("custody-retained")
        marker = self.custody_root / "foreign"

        def fault(event: str, _name: str | None) -> None:
            if event == "before_final_revalidation" and not retained.exists():
                self.custody_root.rename(retained)
                self.custody_root.mkdir(mode=0o700)
                marker.write_text("foreign", encoding="utf-8")

        self.module._TEST_FAULT_INJECTOR = fault
        with self.assertRaises(self.module.CustodyError):
            self.module.relocate(self._args())
        relocated = retained / ("custody-" + self.session_id) / "source"
        self.assertFalse(self.live_source.exists())
        self.assertTrue(relocated.is_dir())
        self.assertEqual("foreign", marker.read_text(encoding="utf-8"))

    def test_entry_replacement_at_open_boundary_leaves_foreign_untouched(self) -> None:
        target = self.live_source / "compose.yaml"
        retained = self.live_source / "compose.retained"
        foreign = b"foreign: true\n"
        fired = False

        def fault(event: str, name: str | None) -> None:
            nonlocal fired
            if event == "before_entry_open" and name == "compose.yaml" and not fired:
                fired = True
                target.rename(retained)
                target.write_bytes(foreign)

        self.module._TEST_FAULT_INJECTOR = fault
        with self.assertRaises(self.module.CustodyError):
            self.module.relocate(self._args())
        self.assertEqual(foreign, target.read_bytes())
        self.assertTrue(retained.is_file())
        self.assertEqual([], list(self.custody_root.iterdir()))

    def test_directory_replacement_at_open_boundary_leaves_foreign_untouched(self) -> None:
        target = self.live_source / "nested"
        target.mkdir()
        (target / "definition.yaml").write_text("services: {}\n", encoding="utf-8")
        retained = self.live_source / "nested-retained"
        foreign = target / "foreign"
        fired = False

        def fault(event: str, name: str | None) -> None:
            nonlocal fired
            if event == "before_entry_open" and name == "nested" and not fired:
                fired = True
                target.rename(retained)
                target.mkdir()
                foreign.write_text("foreign", encoding="utf-8")

        self.module._TEST_FAULT_INJECTOR = fault
        with self.assertRaises(self.module.CustodyError):
            self.module.relocate(self._args())
        self.assertEqual("foreign", foreign.read_text(encoding="utf-8"))
        self.assertTrue((retained / "definition.yaml").is_file())
        self.assertTrue(self.live_source.is_dir())

    def test_same_inode_mutation_before_rename_is_refused(self) -> None:
        target = self.live_source / "compose.yaml"
        original = target.read_bytes()

        def fault(event: str, _name: str | None) -> None:
            if event == "before_pre_rename_revalidation":
                target.write_bytes(b"X" * len(original))

        self.module._TEST_FAULT_INJECTOR = fault
        with self.assertRaises(self.module.CustodyError):
            self.module.relocate(self._args())
        self.assertTrue(self.live_source.is_dir())
        self.assertEqual(b"X" * len(original), target.read_bytes())

    def test_namespace_insertion_and_removal_before_rename_are_refused(self) -> None:
        for action in ("insert", "remove"):
            with self.subTest(action=action):
                target = self.live_source / "injected"
                removed = self.live_parent / "removed-metadata"

                def fault(event: str, _name: str | None, action: str = action) -> None:
                    if event != "before_pre_rename_revalidation":
                        return
                    if action == "insert":
                        target.write_text("foreign", encoding="utf-8")
                    elif not removed.exists():
                        (self.live_source / "project.metadata.json").rename(removed)

                self.module._TEST_FAULT_INJECTOR = fault
                with self.assertRaises(self.module.CustodyError):
                    self.module.relocate(self._args())
                self.assertTrue(self.live_source.is_dir())
                self.module._TEST_FAULT_INJECTOR = None
                if action == "insert":
                    target.unlink()
                else:
                    removed.rename(self.live_source / "project.metadata.json")

    def test_hardlink_and_special_file_are_refused_before_rename(self) -> None:
        for kind in ("hardlink", "fifo"):
            with self.subTest(kind=kind):
                hostile = self.live_source / "hostile"
                if kind == "hardlink":
                    os.link(self.live_source / "compose.yaml", hostile)
                else:
                    os.mkfifo(hostile)
                result = subprocess.run(self._command(), cwd=ROOT, capture_output=True)
                self.assertEqual(2, result.returncode)
                self.assertTrue(self.live_source.is_dir())
                self.assertEqual([], list(self.custody_root.iterdir()))
                hostile.unlink()

    def test_post_relocation_session_insertion_is_refused_and_preserved(self) -> None:
        session = self.custody_root / ("custody-" + self.session_id)
        foreign = session / "foreign"

        def fault(event: str, _name: str | None) -> None:
            if event == "before_final_revalidation":
                foreign.write_text("foreign", encoding="utf-8")

        self.module._TEST_FAULT_INJECTOR = fault
        with self.assertRaises(self.module.CustodyError):
            self.module.relocate(self._args())
        self.assertFalse(self.live_source.exists())
        self.assertEqual("foreign", foreign.read_text(encoding="utf-8"))
        self.assertTrue((session / "source").is_dir())

    def test_final_reverse_revalidation_detects_same_inode_mutation(self) -> None:
        target = self.live_source / "compose.yaml"
        original = target.read_bytes()

        relocated = self.custody_root / ("custody-" + self.session_id) / "source"
        relocated_target = relocated / "compose.yaml"

        def fault(event: str, _name: str | None) -> None:
            if event == "before_final_revalidation":
                fd = os.open(relocated_target, os.O_RDONLY)
                try:
                    os.fchmod(fd, 0o600)
                finally:
                    os.close(fd)
                relocated_target.write_bytes(b"Z" * len(original))
                relocated_target.chmod(0o400)

        self.module._TEST_FAULT_INJECTOR = fault
        with self.assertRaises(self.module.CustodyError):
            self.module.relocate(self._args())
        self.assertFalse(self.live_source.exists())
        self.assertTrue(relocated.is_dir())
        self.assertEqual(b"Z" * len(original), (relocated / "compose.yaml").read_bytes())

    def test_cli_parse_refusals_are_fixed_and_redacted(self) -> None:
        marker = "SECRET_PATH_TOKEN_7f93"
        cases = (
            [],
            ["relocate"],
            ["relocate", "--unknown-" + marker, marker],
            ["relocate", "--source", "--custody-root"],
            ["relocate", "--source", marker, "--source", marker + "-2"],
            ["relocate", "--", marker],
            ["relocate", marker],
            ["relocate", "--source", "bad\udcff" + marker],
        )
        for arguments in cases:
            with self.subTest(arguments=repr(arguments)):
                result = subprocess.run(
                    ["python3", str(HELPER), *arguments], cwd=ROOT,
                    capture_output=True,
                )
                self.assertEqual(2, result.returncode)
                self.assertEqual(b'{"result":"relocation-refused"}\n', result.stdout)
                self.assertEqual(b"", result.stderr)
                self.assertNotIn(marker.encode(), result.stdout + result.stderr)

    def test_all_invisible_format_and_private_unicode_components_are_refused(self) -> None:
        forbidden = (
            "\u200b", "\u200d", "\u2060", "\u2066", "\ufe0f", "\U000e0100",
            "\ue000", "\ufdd0", "\ud800",
        )
        for character in forbidden:
            with self.subTest(codepoint=hex(ord(character))):
                with self.assertRaises(self.module.CustodyError):
                    self.module._canonical_component("bad" + character + "name")
                value = str(self.live_parent) + "/bad" + character + "name"
                with self.assertRaises(self.module.CustodyError):
                    self.module.relocate(self._args(source=value))
                with self.assertRaises(self.module.CustodyError):
                    self.module.relocate(self._args(custody_root=value))
                with self.assertRaises(self.module.CustodyError):
                    self.module.relocate(self._args(session_id="1" * 31 + character))
                self.assertTrue(self.live_source.is_dir())

    def test_noncanonical_absolute_paths_are_refused_without_move(self) -> None:
        values = (
            str(self.live_source) + "/",
            str(self.live_parent) + "/./custom-app",
            str(self.live_parent) + "//custom-app",
            str(self.live_parent) + "/custom\\app",
            str(self.live_parent) + "/cafe\u0301",
            str(self.live_parent) + "/bad\x1fname",
            "relative/custom-app",
        )
        for value in values:
            with self.subTest(value=value):
                result = subprocess.run(
                    self._command(source=value), cwd=ROOT, capture_output=True,
                )
                self.assertEqual(2, result.returncode)
                self.assertTrue(self.live_source.is_dir())

    def test_execution_boundary_requires_exact_arguments_before_any_behavior(self) -> None:
        calls = []

        class HostileArguments(self.module._Arguments):
            def __getattribute__(self, name):
                calls.append(("arguments", name))
                raise AssertionError("hostile arguments behavior executed")

        class HostileObject:
            @property
            def source(self):
                calls.append(("object", "source"))
                raise AssertionError("hostile property executed")

            def __str__(self):
                calls.append(("object", "str"))
                raise AssertionError("hostile formatting executed")

        valid = self._args()
        hostile = HostileArguments(*(
            object.__getattribute__(valid, name)
            for name in ("source", "arcane_root", "custody_root", "transaction_root", "session_id")
        ))
        for value in (hostile, HostileObject(), vars(valid)):
            with self.subTest(kind=type(value).__name__), self.assertRaisesRegex(
                self.module.CustodyError, "^$"
            ):
                self.module.relocate(value)
        self.assertEqual([], calls)
        self.assertTrue(self.live_source.is_dir())


if __name__ == "__main__":
    unittest.main()
