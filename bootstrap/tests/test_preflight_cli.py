import io
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import bootstrap.preflight as preflight
from bootstrap.preflight import Finding, HostFacts, aggregate_report


VALID_POLICY = {
    "schema_version": 1,
    "host": {
        "os_id": "ubuntu",
        "os_version_id": "24.04",
        "architectures": ["x86_64"],
    },
    "docker": {
        "minimum_engine_version": "26.0.0",
        "minimum_compose_version": "2.27.0",
    },
    "network": {"dns_probe": "example.invalid"},
    "planned_ports": [],
    "storage": {
        "root_minimum_free_bytes": 1,
        "local_path": {
            "path": "/srv/example",
            "minimum_free_bytes": 1,
            "expected_uid": 1000,
            "expected_gid": 1000,
        },
        "required_mounts": [],
    },
    "installation": {
        "identity_path": "/srv/example/.installation.json",
        "expected_identity": "validation-example",
    },
}


class FailingTextIO(io.StringIO):
    def __init__(self, operation):
        super().__init__()
        self.operation = operation

    def write(self, value):
        if self.operation == "write":
            raise OSError("sensitive diagnostic write failure")
        return super().write(value)

    def flush(self):
        if self.operation == "flush":
            raise OSError("sensitive diagnostic flush failure")
        return super().flush()


class CliTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary_directory.cleanup)
        self.root = Path(self.temporary_directory.name)
        self.policy_path = self.root / "policy.json"
        self.policy_path.write_text(json.dumps(VALID_POLICY), encoding="utf-8")

    def report(self, result):
        facts = HostFacts("ubuntu", "24.04", "x86_64", 4, 1024)
        findings = [Finding("example", result, f"example {result}")]
        return aggregate_report(facts, findings)

    def invoke(self, argv):
        stdout = io.StringIO()
        stderr = io.StringIO()
        exit_code = preflight.main(argv, stdout=stdout, stderr=stderr)
        return exit_code, stdout.getvalue(), stderr.getvalue()

    def test_report_stdout_is_compact_deterministic_json(self):
        report = self.report("pass")
        with mock.patch.object(preflight, "_run_preflight_fd", return_value=report) as run:
            first = self.invoke(["--policy", str(self.policy_path), "--root", str(self.root)])
            second = self.invoke(["--policy", str(self.policy_path), "--root", str(self.root)])

        expected = json.dumps(
            report.to_dict(), sort_keys=True, separators=(",", ":"), allow_nan=False
        ) + "\n"
        self.assertEqual((0, expected, ""), first)
        self.assertEqual(first, second)
        self.assertIsInstance(run.call_args.kwargs["root_fd"], int)

    def test_pass_and_warn_exit_zero_while_refuse_exits_one(self):
        for result, expected_exit in (("pass", 0), ("warn", 0), ("refuse", 1)):
            with self.subTest(result=result), mock.patch.object(
                preflight, "_run_preflight_fd", return_value=self.report(result)
            ):
                exit_code, stdout, stderr = self.invoke(
                    ["--policy", str(self.policy_path)]
                )
            self.assertEqual(expected_exit, exit_code)
            self.assertEqual(result, json.loads(stdout)["result"])
            self.assertEqual("", stderr)

    def test_invalid_policy_json_and_schema_exit_two_without_stdout(self):
        unknown = {**VALID_POLICY, "secret_typo": "do-not-print-this"}
        invalid_documents = {
            "malformed": "{not json",
            "duplicate key": '{"schema_version":1,"schema_version":1}',
            "non-finite": '{"schema_version":NaN}',
            "unknown field": json.dumps(unknown),
        }
        for case, document in invalid_documents.items():
            with self.subTest(case=case):
                self.policy_path.write_text(document, encoding="utf-8")
                exit_code, stdout, stderr = self.invoke(
                    ["--policy", str(self.policy_path)]
                )
                self.assertEqual(2, exit_code)
                self.assertEqual("", stdout)
                self.assertEqual("preflight: invalid policy\n", stderr)
                self.assertNotIn("do-not-print-this", stderr)

    def test_policy_symlink_and_oversized_regular_file_are_rejected(self):
        target = self.root / "policy-target.json"
        target.write_text(json.dumps(VALID_POLICY), encoding="utf-8")
        symlink = self.root / "policy-link.json"
        symlink.symlink_to(target)
        oversized = self.root / "oversized-policy.json"
        oversized.write_text(
            json.dumps(VALID_POLICY) + " " * 1_048_576,
            encoding="utf-8",
        )
        for case, path in (("symlink", symlink), ("oversized", oversized)):
            with self.subTest(case=case), mock.patch.object(
                preflight, "_run_preflight_fd", return_value=self.report("pass")
            ) as run:
                exit_code, stdout, stderr = self.invoke(
                    ["--policy", str(path), "--root", str(self.root)]
                )
            self.assertEqual(2, exit_code)
            self.assertEqual("", stdout)
            self.assertEqual("preflight: invalid policy\n", stderr)
            run.assert_not_called()

    def test_nonregular_and_invalid_utf8_policy_inputs_are_bounded_rejections(self):
        fifo = self.root / "policy.fifo"
        fifo.parent.mkdir(exist_ok=True)
        fifo.unlink(missing_ok=True)
        fifo_path = str(fifo)
        os.mkfifo(fifo_path)
        socket_path = self.root / "policy.sock"
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(listener.close)
        listener.bind(str(socket_path))
        invalid_utf8 = self.root / "invalid-utf8.json"
        invalid_utf8.write_bytes(b"\xff")
        cases = [("fifo", fifo), ("socket", socket_path), ("invalid UTF-8", invalid_utf8)]
        if Path("/dev/null").exists():
            cases.append(("device", Path("/dev/null")))
        for case, path in cases:
            with self.subTest(case=case), mock.patch.object(
                preflight, "_run_preflight_fd"
            ) as run:
                exit_code, stdout, stderr = self.invoke(
                    ["--policy", str(path), "--root", str(self.root)]
                )
            self.assertEqual((2, "", "preflight: invalid policy\n"), (exit_code, stdout, stderr))
            run.assert_not_called()

    def test_fifo_policy_subprocess_returns_without_waiting_for_writer(self):
        fifo = self.root / "subprocess-policy.fifo"
        os.mkfifo(fifo)
        result = subprocess.run(
            [sys.executable, "-m", "bootstrap.preflight", "--policy", str(fifo)],
            cwd=Path(__file__).resolve().parents[2],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        self.assertEqual(2, result.returncode)
        self.assertEqual("", result.stdout)
        self.assertEqual("preflight: invalid policy\n", result.stderr)

    def test_policy_growth_past_limit_is_rejected(self):
        metadata = mock.Mock(st_mode=stat.S_IFREG, st_size=1)
        with mock.patch.object(preflight.os, "open", return_value=123), mock.patch.object(
            preflight.os, "fstat", return_value=metadata
        ), mock.patch.object(
            preflight.os,
            "read",
            side_effect=[b"x" * preflight.POLICY_MAX_BYTES, b"x"],
        ), mock.patch.object(preflight.os, "close"):
            with self.assertRaisesRegex(ValueError, "size limit"):
                preflight._load_policy_text("policy.json")

    def test_invalid_alternate_roots_exit_two_before_any_probe(self):
        regular_file = self.root / "not-a-directory"
        regular_file.write_text("not a root", encoding="utf-8")
        symlink = self.root / "root-link"
        symlink.symlink_to(self.root, target_is_directory=True)
        cases = {
            "missing": self.root / "missing",
            "regular file": regular_file,
            "symlink": symlink,
        }
        for case, alternate_root in cases.items():
            with self.subTest(case=case), mock.patch.object(
                preflight, "_run_preflight_fd"
            ) as run:
                exit_code, stdout, stderr = self.invoke(
                    [
                        "--policy",
                        str(self.policy_path),
                        "--root",
                        str(alternate_root),
                    ]
                )
            self.assertEqual(2, exit_code)
            self.assertEqual("", stdout)
            self.assertEqual("preflight: invalid root\n", stderr)
            run.assert_not_called()

    def test_inaccessible_alternate_root_exits_two_before_any_probe(self):
        with mock.patch.object(
            preflight,
            "_open_root_handle",
            side_effect=PermissionError("private path"),
        ), mock.patch.object(preflight, "_run_preflight_fd") as run:
            exit_code, stdout, stderr = self.invoke(
                ["--policy", str(self.policy_path), "--root", str(self.root)]
            )
        self.assertEqual(2, exit_code)
        self.assertEqual("", stdout)
        self.assertEqual("preflight: invalid root\n", stderr)
        self.assertNotIn("private path", stderr)
        run.assert_not_called()

    def test_root_path_swap_after_open_exits_two_without_report(self):
        moved = self.root.with_name(self.root.name + "-opened")
        (self.root / "marker").write_text("opened-root", encoding="utf-8")
        observed = []

        def swap_root(*_args, **_kwargs):
            self.root.rename(moved)
            self.root.mkdir()
            (self.root / "marker").write_text("replacement-root", encoding="utf-8")
            observed.append(
                preflight._read_root_text(
                    _kwargs["root_fd"], "/marker", encoding="utf-8"
                )
            )
            return self.report("pass")

        try:
            with mock.patch.object(
                preflight, "_run_preflight_fd", side_effect=swap_root
            ):
                exit_code, stdout, stderr = self.invoke(
                    ["--policy", str(self.policy_path), "--root", str(self.root)]
                )
            self.assertEqual(2, exit_code)
            self.assertEqual("", stdout)
            self.assertEqual("preflight: invalid root\n", stderr)
            self.assertEqual(["opened-root"], observed)
        finally:
            shutil.rmtree(moved, ignore_errors=True)

    def test_missing_policy_uses_injected_stderr_and_returns_two(self):
        exit_code, stdout, stderr = self.invoke([])
        self.assertEqual(2, exit_code)
        self.assertEqual("", stdout)
        self.assertEqual("preflight: invalid arguments\n", stderr)

        result = subprocess.run(
            [sys.executable, "-m", "bootstrap.preflight"],
            cwd=Path(__file__).resolve().parents[2],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(2, result.returncode)
        self.assertEqual("", result.stdout)
        self.assertEqual("preflight: invalid arguments\n", result.stderr)

    def test_unexpected_internal_error_exits_two_without_partial_report_or_secret(self):
        with mock.patch.object(
            preflight,
            "_run_preflight_fd",
            side_effect=RuntimeError("sensitive internal value"),
        ):
            exit_code, stdout, stderr = self.invoke(
                ["--policy", str(self.policy_path)]
            )
        self.assertEqual(2, exit_code)
        self.assertEqual("", stdout)
        self.assertEqual("preflight: unable to produce a trustworthy report\n", stderr)
        self.assertNotIn("sensitive internal value", stderr)

    def test_diagnostic_write_and_flush_failures_preserve_exit_two(self):
        invalid_policy = self.root / "invalid.json"
        invalid_policy.write_text("{", encoding="utf-8")
        cases = (
            ("invalid policy", ["--policy", str(invalid_policy)], None),
            (
                "invalid root",
                ["--policy", str(self.policy_path), "--root", str(self.root / "missing")],
                None,
            ),
            (
                "internal error",
                ["--policy", str(self.policy_path), "--root", str(self.root)],
                RuntimeError("sensitive internal value"),
            ),
        )
        for case, argv, internal_error in cases:
            for operation in ("write", "flush"):
                with self.subTest(case=case, operation=operation):
                    stderr = FailingTextIO(operation)
                    patcher = mock.patch.object(
                        preflight,
                        "_run_preflight_fd",
                        side_effect=internal_error,
                    ) if internal_error is not None else mock.patch.object(
                        preflight, "_run_preflight_fd", return_value=self.report("pass")
                    )
                    with patcher:
                        exit_code = preflight.main(
                            argv, stdout=io.StringIO(), stderr=stderr
                        )
                    self.assertEqual(2, exit_code)
                    self.assertFalse(stderr.closed)

    @unittest.skipUnless(Path("/dev/full").exists(), "/dev/full is unavailable")
    def test_real_stderr_failure_preserves_exit_two_without_shutdown_traceback(self):
        with Path("/dev/full").open("w", encoding="utf-8") as full:
            result = subprocess.run(
                [sys.executable, "-m", "bootstrap.preflight", "--policy", "/dev/null"],
                cwd=Path(__file__).resolve().parents[2],
                stdout=subprocess.PIPE,
                stderr=full,
                text=True,
                check=False,
            )
        self.assertEqual(2, result.returncode)
        self.assertEqual("", result.stdout)

    def test_stdout_write_and_flush_failures_exit_two_without_exception_detail(self):
        class FailingWriter(io.StringIO):
            def __init__(self, operation):
                super().__init__()
                self.operation = operation

            def write(self, value):
                if self.operation == "write":
                    raise OSError("sensitive write failure")
                return super().write(value)

            def flush(self):
                if self.operation == "flush":
                    raise OSError("sensitive flush failure")
                return super().flush()

        for operation in ("write", "flush"):
            with self.subTest(operation=operation), mock.patch.object(
                preflight, "_run_preflight_fd", return_value=self.report("pass")
            ):
                stdout = FailingWriter(operation)
                stderr = io.StringIO()
                exit_code = preflight.main(
                    ["--policy", str(self.policy_path), "--root", str(self.root)],
                    stdout=stdout,
                    stderr=stderr,
                )
            self.assertEqual(2, exit_code)
            self.assertEqual(
                "preflight: unable to write report\n", stderr.getvalue()
            )
            self.assertNotIn("sensitive", stderr.getvalue())
            self.assertFalse(stdout.closed)

        caller_stdout = FailingWriter("write")
        caller_stderr = io.StringIO()
        with mock.patch.object(
            preflight.sys, "stdout", caller_stdout
        ), mock.patch.object(
            preflight, "_run_preflight_fd", return_value=self.report("pass")
        ):
            exit_code = preflight.main(
                ["--policy", str(self.policy_path), "--root", str(self.root)],
                stdout=caller_stdout,
                stderr=caller_stderr,
            )
            self.assertIs(caller_stdout, preflight.sys.stdout)
        self.assertEqual(2, exit_code)
        self.assertFalse(caller_stdout.closed)

    @unittest.skipUnless(Path("/dev/full").exists(), "/dev/full is unavailable")
    def test_real_stdout_failure_does_not_reflush_at_interpreter_shutdown(self):
        script = f"""
from unittest import mock
import bootstrap.preflight as preflight
from bootstrap.preflight import Finding, HostFacts, aggregate_report
facts = HostFacts("ubuntu", "24.04", "x86_64", 4, 1024)
report = aggregate_report(facts, [Finding("example", "pass", "example pass")])
with mock.patch.object(preflight, "_run_preflight_fd", return_value=report):
    raise SystemExit(preflight.main([
        "--policy", {str(self.policy_path)!r}, "--root", {str(self.root)!r}
    ]))
"""
        with Path("/dev/full").open("w", encoding="utf-8") as full:
            result = subprocess.run(
                [sys.executable, "-c", script],
                cwd=Path(__file__).resolve().parents[2],
                stdout=full,
                stderr=subprocess.PIPE,
                text=True,
                check=False,
            )
        self.assertEqual(2, result.returncode)
        self.assertEqual("preflight: unable to write report\n", result.stderr)


if __name__ == "__main__":
    unittest.main()
