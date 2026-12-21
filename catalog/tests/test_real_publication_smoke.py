"""Boundary and lifecycle tests for the isolated publication smoke."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import tempfile
import threading
import time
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
            with mock.patch.object(smoke, "_mount_identity", side_effect=(1, 2)):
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

    def test_overlapping_network_denial_restores_only_after_last_context(self) -> None:
        from catalog.tests import real_publication_smoke as smoke

        original = smoke.socket.socket
        entered = threading.Barrier(3)
        release = threading.Event()
        failures: list[BaseException] = []

        def worker() -> None:
            try:
                with smoke.denied_network():
                    entered.wait(timeout=2)
                    release.wait(timeout=2)
                    self.assertIs(smoke.socket.socket, smoke._deny_network)
            except BaseException as exc:
                failures.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for thread in threads:
            thread.start()
        entered.wait(timeout=2)
        self.assertIs(smoke.socket.socket, smoke._deny_network)
        release.set()
        for thread in threads:
            thread.join(timeout=2)
        self.assertEqual(failures, [])
        self.assertIs(smoke.socket.socket, original)

    def test_subprocess_grammar_refuses_network_and_unknown_executables(self) -> None:
        from catalog.tests import real_publication_smoke as smoke

        rejected = (
            ("/usr/bin/git", "clone", "https://invalid.example/repo"),
            ("/usr/bin/git", "fetch", "origin"),
            ("/usr/bin/git", "config", "core.sshCommand", "/bin/false"),
            ("/usr/bin/python3", "-c", "import socket;socket.create_connection(('127.0.0.1',9))"),
            ("/bin/sh", "-c", "true"),
        )
        for command in rejected:
            with self.subTest(command=command), self.assertRaisesRegex(
                smoke.SmokeError, "^publication qualification refused$"
            ):
                smoke._validate_local_command(command)
        with smoke.guarded_subprocesses():
            with self.assertRaisesRegex(smoke.SmokeError, "^publication qualification refused$"):
                smoke.subprocess.Popen(rejected[2])

    def test_production_git_signature_isolation_literals_are_accepted(self) -> None:
        from catalog import publication
        from catalog.tests import real_publication_smoke as smoke

        with mock.patch.object(publication, "_run_git_process", return_value=b"") as run:
            publication._git_command(123, ("rev-parse", "HEAD"), mock.Mock())
        command = run.call_args.args[0]
        required = {
            "log.showSignature=false", "gpg.program=/bin/false",
            "gpg.openpgp.program=/bin/false", "gpg.ssh.program=/bin/false",
            "gpg.x509.program=/bin/false",
        }
        emitted = {command[index + 1] for index, value in enumerate(command[:-1]) if value == "-c"}
        self.assertTrue(required.issubset(emitted))
        self.assertEqual(smoke._validate_local_command(command, mock.Mock()), tuple(command))

    def test_signature_isolation_rejects_altered_values_keys_and_programs(self) -> None:
        from catalog import publication
        from catalog.tests import real_publication_smoke as smoke

        with mock.patch.object(publication, "_run_git_process", return_value=b"") as run:
            publication._git_command(123, ("rev-parse", "HEAD"), mock.Mock())
        command = run.call_args.args[0]
        replacements = [("log.showSignature=false", "log.showSignature=true"),
                        ("log.showSignature=false", "log.showSignaturex=false"),
                        ("log.showSignature=false", "unknown.option=false")]
        for key in ("gpg.program", "gpg.openpgp.program", "gpg.ssh.program", "gpg.x509.program"):
            for replacement in (
                key + "=/bin/true", key + "=/usr/bin/gpg", key + "=/bin/false --extra",
                key + "x=/bin/false", key.upper() + "=/bin/false",
            ):
                replacements.append((key + "=/bin/false", replacement))
        with smoke.guarded_subprocesses(authority=mock.Mock()), mock.patch.object(
            smoke, "_ORIGINAL_POPEN",
        ) as spawn:
            for original, replacement in replacements:
                with self.subTest(replacement=replacement):
                    altered = [replacement if value == original else value for value in command]
                    with self.assertRaisesRegex(smoke.SmokeError, "^publication qualification refused$"):
                        smoke.subprocess.Popen(altered)
            spawn.assert_not_called()

    def test_git_alias_and_docker_foreign_inputs_refuse_before_spawn(self) -> None:
        from catalog.tests import real_publication_smoke as smoke

        temporary, root = self._fresh_root()
        marker = root.parent / (root.name + "-alias-marker")
        authority = smoke._OwnedRoot.capture(root)
        try:
            compose = root / "compose.yaml"
            compose.write_text("services: {}\n", encoding="utf-8")
            rejected = (
                ("/usr/bin/git", "-c", f"alias.status=!touch {marker}", "status"),
                ("/usr/bin/git", "-c", "core.sshCommand=/bin/true", "status"),
                ("/usr/bin/git", "-c", "credential.helper=!true", "status"),
                ("/usr/bin/git", "-c", "filter.clean.clean=!true", "status"),
                ("/usr/bin/git", "-c", "include.path=/etc/passwd", "status"),
                ("/usr/bin/git", "-c", "url.file:///tmp/.insteadOf=https://", "status"),
                ("/usr/bin/git", "--exec-path=/tmp", "status"),
                ("/usr/bin/docker", "compose", "--project-directory", "/etc",
                 "-f", "/etc/passwd", "config", "--format", "json"),
                ("/usr/bin/docker", "compose", "--env-file", str(compose),
                 "--project-directory", str(root), "-f", str(compose),
                 "config", "--format", "json"),
            )
            with smoke.guarded_subprocesses(authority=authority):
                for command in rejected:
                    with self.subTest(command=command), mock.patch.object(
                        smoke, "_ORIGINAL_POPEN",
                    ) as spawn:
                        with self.assertRaisesRegex(
                            smoke.SmokeError, "^publication qualification refused$"
                        ):
                            smoke.subprocess.Popen(command)
                        spawn.assert_not_called()
            self.assertFalse(marker.exists())
        finally:
            authority.close()
            temporary.cleanup()
            marker.unlink(missing_ok=True)

    def test_inventory_streams_and_stops_after_limit_plus_one(self) -> None:
        from catalog.tests import real_publication_smoke as smoke

        class Entries:
            def __init__(self, endless: bool) -> None:
                self.consumed = 0
                self.endless = endless

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def __iter__(self):
                return self

            def __next__(self):
                if not self.endless and self.consumed >= 5000:
                    raise StopIteration
                self.consumed += 1
                return type("Entry", (), {"name": f"entry-{self.consumed}"})()

        for endless in (False, True):
            entries = Entries(endless)
            with self.subTest(endless=endless), mock.patch.object(
                smoke, "_MAX_ENTRIES", 4,
            ), mock.patch.object(
                smoke.os, "scandir", return_value=entries,
            ), mock.patch.object(
                smoke.os, "stat", return_value=type("Stat", (), {"st_mode": 0o100600, "st_size": 0})(),
            ), self.assertRaisesRegex(
                smoke.SmokeError, "^publication qualification refused$"
            ):
                smoke._inventory_fd(123)
            self.assertEqual(entries.consumed, 5)

    def test_nested_operation_usage_is_cumulative_and_first_over_refuses(self) -> None:
        from catalog.tests import real_publication_smoke as smoke

        cases = (
            ("_MAX_ENTRIES", 3, lambda operation: [operation.charge_filesystem_entry() for _ in range(2)]),
            ("_MAX_BYTES", 3, lambda operation: operation.charge_filesystem_bytes(2)),
            ("_MAX_OUTPUT", 3, lambda operation: operation.charge_subprocess_output(2)),
        )
        for limit_name, limit, charge in cases:
            with self.subTest(limit=limit_name), mock.patch.object(smoke, limit_name, limit):
                budget = smoke._Budget()
                first = budget.new_operation_budget()
                charge(first)
                budget.absorb_operation(first)
                second = budget.new_operation_budget()
                with self.assertRaisesRegex(
                    (smoke.SmokeError, smoke.ValidationError), "^(?:publication qualification refused|publication work budget exhausted)$"
                ):
                    charge(second)
                    budget.absorb_operation(second)

    def test_same_receipt_race_charges_once(self) -> None:
        from catalog.tests import real_publication_smoke as smoke

        budget = smoke._Budget()
        token = object()
        usage = smoke.OperationUsage(1, 0, 0, 0, 0, 0, 0, 0, 0.0)
        barrier = threading.Barrier(32)
        outcomes: list[str] = []
        outcome_lock = threading.Lock()

        def worker() -> None:
            barrier.wait()
            try:
                budget.absorb_usage(token, usage)
                outcome = "success"
            except smoke.SmokeError:
                outcome = "duplicate"
            with outcome_lock:
                outcomes.append(outcome)

        threads = [threading.Thread(target=worker) for _ in range(32)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(outcomes.count("success"), 1)
        self.assertEqual(outcomes.count("duplicate"), 31)
        self.assertEqual(budget.production.filesystem_entries, 1)

    def test_failed_receipt_is_not_burned_and_ephemeral_tokens_do_not_alias(self) -> None:
        from catalog.tests import real_publication_smoke as smoke

        budget = smoke._Budget()
        token = object()
        invalid = smoke.OperationUsage(-1, 0, 0, 0, 0, 0, 0, 0, 0.0)
        valid = smoke.OperationUsage(1, 0, 0, 0, 0, 0, 0, 0, 0.0)
        with self.assertRaisesRegex(smoke.SmokeError, "^publication qualification refused$"):
            budget.absorb_usage(token, invalid)
        budget.absorb_usage(token, valid)
        for _ in range(512):
            budget.absorb_usage(object(), valid)
        self.assertEqual(budget.production.filesystem_entries, 513)

    def test_retained_root_cleanup_does_not_delete_foreign_replacement(self) -> None:
        from catalog.tests import real_publication_smoke as smoke

        temporary, root = self._fresh_root()
        retained = smoke._OwnedRoot.capture(root)
        moved = root.with_name(root.name + "-moved")
        try:
            (root / "owned").write_text("owned\n", encoding="utf-8")
            root.rename(moved)
            root.mkdir()
            sentinel = root / "foreign"
            sentinel.write_text("foreign\n", encoding="utf-8")
            retained.cleanup()
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "foreign\n")
            self.assertFalse(moved.exists())
        finally:
            retained.close()
            temporary.cleanup()
            if moved.exists():
                smoke._test_remove_tree(moved)

    def test_cleanup_failure_is_fixed_and_chains_original_baseexception(self) -> None:
        from catalog.tests import real_publication_smoke as smoke

        temporary, root = self._fresh_root()
        original = KeyboardInterrupt("original")
        try:
            with mock.patch.object(smoke, "_cleanup_entry", side_effect=OSError("injected")):
                with self.assertRaisesRegex(
                    smoke.SmokeCleanupRequired, "^publication qualification cleanup required$"
                ) as raised:
                    smoke.run(root, _qualification_hook=mock.Mock(side_effect=original))
            self.assertIs(raised.exception.__cause__, original)
            self.assertTrue(root.exists())
        finally:
            temporary.cleanup()

    def test_path_rmtree_failure_cannot_affect_descriptor_cleanup(self) -> None:
        from catalog.tests import real_publication_smoke as smoke

        temporary, root = self._fresh_root()
        try:
            with mock.patch.object(smoke.shutil, "rmtree", side_effect=OSError("injected")):
                result = smoke.run(
                    root,
                    _qualification_hook=lambda candidate, _budget:
                        (candidate / "owned").write_text("owned\n", encoding="utf-8"),
                )
            self.assertGreater(result, 0)
            self.assertFalse(root.exists())
        finally:
            temporary.cleanup()

    def test_cleanup_unlink_and_fsync_failures_are_recovery_required(self) -> None:
        from catalog.tests import real_publication_smoke as smoke

        for target in ("unlink", "fsync"):
            temporary, root = self._fresh_root()
            try:
                original = getattr(os, target)

                def fail(*_args, **_kwargs):
                    raise OSError("injected")

                with mock.patch.object(os, target, side_effect=fail):
                    with self.assertRaisesRegex(
                        smoke.SmokeCleanupRequired,
                        "^publication qualification cleanup required$",
                    ):
                        smoke.run(
                            root,
                            _qualification_hook=lambda candidate, _budget:
                                (candidate / "owned").write_text("owned\n", encoding="utf-8"),
                        )
                self.assertTrue(root.exists())
                self.assertEqual((root / "owned").exists(), target == "unlink")
                self.assertIsNotNone(original)
            finally:
                temporary.cleanup()

    def test_parent_fsync_failure_reports_cleanup_required_after_exact_removal(self) -> None:
        from catalog.tests import real_publication_smoke as smoke

        temporary, root = self._fresh_root()
        try:
            with mock.patch.object(os, "fsync", side_effect=(None, OSError("injected"))):
                with self.assertRaisesRegex(
                    smoke.SmokeCleanupRequired,
                    "^publication qualification cleanup required$",
                ):
                    smoke.run(
                        root,
                        _qualification_hook=lambda candidate, _budget:
                            (candidate / "owned").write_text("owned\n", encoding="utf-8"),
                    )
            self.assertFalse(root.exists())
        finally:
            temporary.cleanup()

    def test_stream_runner_retires_descendants_on_every_exit(self) -> None:
        from catalog.tests import real_publication_smoke as smoke

        temporary, root = self._fresh_root()
        script = (
            "import os,signal,subprocess,sys,time;"
            "p=subprocess.Popen([sys.executable,'-c',"
            "'import signal,time;signal.signal(signal.SIGTERM,signal.SIG_IGN);time.sleep(30)'],"
            "stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,close_fds=True);"
            "open(sys.argv[2],'w').write(str(p.pid));"
            "m=sys.argv[1];"
            "sys.stdout.write('x'*5000000) if m in ('overflow','baseexception') else None;"
            "time.sleep(30) if m=='timeout' else None;"
            "sys.exit(3 if m=='failure' else 0)"
        )
        try:
            fd_before = len(list(Path("/proc/self/fd").iterdir()))
            for mode in ("success", "failure", "timeout", "overflow", "baseexception"):
                pid_file = root / (mode + ".pid")
                budget = smoke._Budget()
                if mode == "timeout":
                    budget.deadline = time.monotonic() + 0.1
                if mode == "overflow":
                    budget.output = smoke._MAX_OUTPUT - 1
                command = (os.sys.executable, "-c", script, mode, str(pid_file))
                if mode == "success":
                    smoke._stream_process(budget, root, command)
                elif mode == "baseexception":
                    with mock.patch.object(budget, "charge_output", side_effect=KeyboardInterrupt):
                        with self.assertRaises(KeyboardInterrupt):
                            smoke._stream_process(budget, root, command)
                else:
                    with self.assertRaises(smoke.SmokeError):
                        smoke._stream_process(budget, root, command)
                child_pid = int(pid_file.read_text(encoding="ascii"))
                stat_path = Path("/proc") / str(child_pid) / "stat"
                if stat_path.exists():
                    state = stat_path.read_text(encoding="ascii").split(") ", 1)[1][0]
                    self.assertEqual(state, "Z")
                self.assertEqual(smoke._owned_processes(), ())
            self.assertEqual(len(list(Path("/proc/self/fd").iterdir())), fd_before)
        finally:
            temporary.cleanup()

    def test_worker_failure_stage_is_closed_and_public_error_stays_redacted(self) -> None:
        from catalog.tests import real_publication_smoke as smoke

        expected = {
            b"!1": "worker refused at bootstrap",
            b"!2": "worker refused at retained-root",
            b"!3": "worker refused at isolation",
            b"!4": "worker refused at preflight",
            b"!5": "worker refused at qualification",
            b"!6": "worker refused at final-validation",
            b"!7": "worker refused at result-write",
        }
        for payload, diagnostic in expected.items():
            with self.subTest(payload=payload):
                error = smoke._worker_refusal(payload)
                self.assertEqual(str(error), "publication qualification refused")
                self.assertIsNotNone(error.__cause__)
                self.assertEqual(str(error.__cause__), diagnostic)

        attacker = b"!5:/var/tmp/secret attacker material"
        error = smoke._worker_refusal(attacker)
        self.assertEqual(str(error), "publication qualification refused")
        self.assertEqual(str(error.__cause__), "worker refused")
        self.assertNotIn("secret", repr(error.__cause__))
        self.assertNotIn("attacker", repr(error.__cause__))

    def test_worker_diagnostic_is_bounded_allowlisted_and_secret_free(self) -> None:
        import errno
        from catalog.tests import real_publication_smoke as smoke

        secret = "/private/attacker-material"
        outer = smoke.ValidationError(secret)
        outer.__cause__ = FileNotFoundError(errno.ENOENT, secret, secret)
        payload = smoke._worker_failure_payload(5, "catalog-render", outer)
        self.assertEqual(payload, b"!5|catalog-render|FileNotFoundError|ENOENT")
        error = smoke._worker_refusal(payload)
        self.assertEqual(str(error), "publication qualification refused")
        self.assertEqual(str(error.__cause__),
                         "worker refused at qualification [catalog-render; FileNotFoundError; ENOENT]")
        self.assertNotIn(secret, repr(error.__cause__))
        cases = (
            (PermissionError(errno.EACCES, secret), b"PermissionError|EACCES"),
            (OSError(errno.ENOSPC, secret), b"OSError|ENOSPC"),
            (OSError(987654, secret), b"OSError|none"),
            (smoke.subprocess.CalledProcessError(1, [secret], output=secret, stderr=secret),
             b"CalledProcessError|none"),
        )
        for failure, suffix in cases:
            with self.subTest(category=type(failure).__name__):
                encoded = smoke._worker_failure_payload(5, "catalog-render", failure)
                self.assertEqual(encoded, b"!5|catalog-render|" + suffix)
                self.assertLessEqual(len(encoded), 160)
                self.assertNotIn(secret, str(smoke._worker_refusal(encoded).__cause__))

        class AttackerError(Exception):
            def __str__(self):
                raise AssertionError("exception text must never be inspected")

        self.assertEqual(smoke._worker_failure_payload(5, secret, AttackerError()),
                         b"!5|unknown|Exception|none")
        for malformed in (
            b"!5|catalog-render|FileNotFoundError|ENOENT|extra",
            b"!5|/private/attacker-material|FileNotFoundError|ENOENT",
            b"!5|catalog-render|AttackerError|ENOENT",
            b"!5|catalog-render|OSError|999999",
            b"!8|catalog-render|OSError|ENOENT",
            b"!5|" + b"x" * 1000,
        ):
            with self.subTest(payload=malformed):
                self.assertEqual(str(smoke._worker_refusal(malformed).__cause__), "worker refused")

        cyclic = RuntimeError(secret)
        cyclic.__cause__ = cyclic
        self.assertEqual(smoke._worker_failure_payload(5, "setup", cyclic),
                         b"!5|setup|RuntimeError|none")

    def test_fake_worker_transmits_diagnostic_without_exec_or_namespace(self) -> None:
        from contextlib import nullcontext
        from catalog.tests import real_publication_smoke as smoke

        limits = {
            "deadline": smoke._DEADLINE_SECONDS, "max_bytes": smoke._MAX_BYTES,
            "max_commands": smoke._MAX_COMMANDS, "max_entries": smoke._MAX_ENTRIES,
            "max_output": smoke._MAX_OUTPUT, "max_reads": smoke._MAX_READS,
            "rlimit_as": smoke._RLIMIT_AS, "rlimit_cpu": smoke._RLIMIT_CPU,
            "rlimit_fsize": smoke._RLIMIT_FSIZE, "rlimit_nofile": smoke._RLIMIT_NOFILE,
            "rlimit_nproc": smoke._RLIMIT_NPROC,
        }
        state = {"chain": [[10, "fixture", 11, [1, 2, 3]]], "limits": limits,
                 "pipe": 12, "root": "/unused-fixture", "root_fd": 11,
                 "root_identity": [1, 2, 3]}
        owned = mock.MagicMock()
        failure = smoke.ValidationError("/private/attacker-material")
        failure.__cause__ = ModuleNotFoundError("private dependency detail")

        def refuse(_root, _budget, stage):
            stage("catalog-render")
            raise failure

        with mock.patch.dict(os.environ, {smoke._WORKER_ENV: json.dumps(state)}), \
                mock.patch.object(smoke, "Path", return_value=mock.MagicMock()), \
                mock.patch.object(smoke, "_OwnedRoot", return_value=owned), \
                mock.patch.object(smoke, "_apply_worker_limits"), \
                mock.patch.object(smoke, "_enable_network_namespace", return_value=False), \
                mock.patch.object(smoke.tempfile, "tempdir"), \
                mock.patch.object(smoke, "_Budget"), \
                mock.patch.object(smoke, "denied_network", side_effect=nullcontext), \
                mock.patch.object(smoke, "guarded_subprocesses", return_value=nullcontext()), \
                mock.patch.object(smoke, "deterministic_environment", side_effect=nullcontext), \
                mock.patch.object(smoke, "_qualification", side_effect=refuse), \
                mock.patch.object(smoke.os, "write") as write, \
                mock.patch.object(smoke.os, "_exit") as exit_worker:
            smoke._worker_main()
        write.assert_called_once_with(12, b"!5|catalog-render|ModuleNotFoundError|none")
        exit_worker.assert_called_once_with(70)
        self.assertEqual(owned.revalidate.call_count, 1)

    def test_qualification_labels_render_before_calling_fake_renderer(self) -> None:
        from catalog.tests import real_publication_smoke as smoke

        with tempfile.TemporaryDirectory() as directory:
            stages = []
            with mock.patch.object(smoke, "_catalog_fixture", side_effect=LookupError("fixture")):
                with self.assertRaises(LookupError):
                    smoke._qualification(
                        Path(directory), mock.Mock(), lambda name, _revalidate: stages.append(name),
                    )
            self.assertEqual(stages, ["setup", "catalog-render"])

    def test_managed_phase_refusals_identify_only_fixed_state_only_boundaries(self) -> None:
        from types import SimpleNamespace
        from catalog.tests import real_publication_smoke as smoke

        cases = (
            ("inventory", "managed-inventory"), ("request", "managed-request"),
            ("publish", "managed-publish"), ("result-state", "managed-result-state"),
            ("classifier-call", "managed-classifier"),
            ("classifier-result", "managed-classifier-result"),
            ("success", "modified-source"),
        )
        class ManagedComplete(BaseException):
            pass

        for failure, expected in cases:
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                entry = SimpleNamespace(catalog_project_id="render-project",
                    catalog_project_version="1", catalog_project_digest="1" * 64)
                stages = []
                def stage(name, revalidate=False):
                    stages.append((name, revalidate))
                    if name == "modified-source":
                        raise ManagedComplete
                def action(name, result):
                    if failure == name:
                        raise LookupError("/private/attacker-material")
                    return result
                with mock.patch.object(smoke, "_catalog_fixture", return_value=(
                            root / "catalog", root / "catalog.json", entry, mock.Mock())), \
                        mock.patch.object(smoke, "_git", return_value=""), \
                        mock.patch.object(smoke, "_write_inventory",
                            side_effect=lambda *_: action("inventory", root / "allowlist")), \
                        mock.patch.object(smoke, "_request",
                            side_effect=lambda *_: action("request", object())), \
                        mock.patch.object(smoke, "_publish_request", side_effect=lambda *_:
                            action("publish", SimpleNamespace(state=
                                "custom" if failure == "result-state" else "managed"))), \
                        mock.patch.object(smoke, "_states", side_effect=lambda *_:
                            action("classifier-call", {"render-project":
                                "modified" if failure == "classifier-result" else "managed"})) as classify, \
                        mock.patch.object(smoke.subprocess, "Popen", side_effect=AssertionError("no spawn")):
                    with self.assertRaises((LookupError, smoke.SmokeError, ManagedComplete)):
                        smoke._qualification(root, mock.Mock(), stage)
                self.assertEqual(stages[-1][0], expected)
                self.assertEqual(classify.call_count,
                                 int(failure in {"classifier-call", "classifier-result", "success"}))
                self.assertEqual(sum(revalidate for _, revalidate in stages),
                                 4 if failure == "success" else 3)
                if failure != "success":
                    self.assertFalse(stages[-1][1])
                    payload = smoke._worker_failure_payload(5, expected, smoke.SmokeError())
                    self.assertEqual(payload, f"!5|{expected}|SmokeError|none".encode("ascii"))

    def test_boundary_markers_preserve_twelve_checkpoint_revalidations(self) -> None:
        import ast
        import copy
        from catalog.tests import real_publication_smoke as smoke

        tree = ast.parse(Path(smoke.__file__).read_text(encoding="utf-8"))
        qualification = copy.deepcopy(next(node for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name == "_qualification"))
        # Execute only the actual marker/checkpoint definitions and calls, never
        # qualification filesystem, Git, Docker or namespace operations.
        qualification.body = [node for node in qualification.body if
            (isinstance(node, ast.FunctionDef) and node.name in {"checkpoint", "boundary"}) or (
                isinstance(node, ast.Expr) and isinstance(node.value, ast.Call)
                and isinstance(node.value.func, ast.Name)
                and node.value.func.id in {"checkpoint", "boundary"})]
        worker = next(node for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name == "_worker_main")
        callback = copy.deepcopy(next(node for node in ast.walk(worker)
            if isinstance(node, ast.FunctionDef) and node.name == "qualification_stage"))
        factory = ast.parse(
            "def factory(owned):\n    boundary = 'unknown'\n    return qualification_stage\n"
        ).body[0]
        factory.body.insert(1, callback)
        module = ast.fix_missing_locations(ast.Module(body=[qualification, factory], type_ignores=[]))
        namespace = {"Path": Path, "_Budget": object}
        exec(compile(module, "<marker-only-regression>", "exec"), namespace)
        owned = mock.Mock()
        actual_stage = namespace["factory"](owned)
        observed = []

        def record(*args):
            observed.append(args)
            actual_stage(*args)

        namespace["_qualification"](object(), mock.Mock(), record)
        self.assertEqual(owned.revalidate.call_count, 12)
        self.assertEqual(sum(bool(args[1]) for args in observed), 12)
        self.assertEqual([args[0] for args in observed if not args[1]], [
            "catalog-render", "managed-inventory", "managed-request", "managed-publish",
            "managed-result-state", "managed-classifier", "managed-classifier-result",
            "custom-render", "conflict-refusal", "backup-evidence", "bundle-restore",
        ])

    def test_supervisor_enforces_first_over_wall_process_fs_and_output(self) -> None:
        from catalog.tests import real_publication_smoke as smoke

        cases = (
            ("_SUPERVISOR_SECONDS", 0.001),
            ("_MAX_COMMANDS", 0),
            ("_RLIMIT_FSIZE", 1),
            ("_MAX_OUTPUT", 1),
        )
        for name, value in cases:
            temporary, root = self._fresh_root()
            try:
                with mock.patch.object(smoke, name, value):
                    with self.assertRaisesRegex(smoke.SmokeError, "^publication qualification refused$"):
                        smoke.run(root)
                self.assertFalse(root.exists())
                self.assertEqual(smoke._owned_processes(), ())
            finally:
                temporary.cleanup()

    def test_supervised_worker_exec_isolates_parent_monkeypatch_state(self) -> None:
        from catalog.tests import real_publication_smoke as smoke

        temporary, root = self._fresh_root()
        original_read = smoke.os.read
        try:
            with mock.patch.object(smoke.subprocess, "Popen", side_effect=AssertionError("parent state")):
                record = smoke.run(root)
            self.assertEqual(record["result"], "pass")
            self.assertIs(smoke.os.read, original_read)
            self.assertFalse(root.exists())
        finally:
            temporary.cleanup()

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
                    {"bundle", "cleanup", "commits", "digests", "limits", "result", "schema_version", "skipped_capabilities", "states"},
                )
                self.assertEqual(record["result"], "pass")
                self.assertEqual(record["cleanup"], {"paths": 0, "processes": 0, "repositories": 0, "worktrees": 0})
                self.assertEqual(record["states"], ["managed", "modified", "custom", "dirty", "pending"])
                self.assertEqual(record["commits"], {"lost_response": 1, "published": 3})
                self.assertEqual(record["bundle"], {"mode": "0600", "restored": True, "separation": True})
                self.assertRegex(str(record["digests"]), r"^[^/]*$")
            finally:
                temporary.cleanup()
        self.assertEqual(records[0], records[1])

    def test_baseexception_cleanup_removes_owned_tree_and_processes(self) -> None:
        from catalog.tests import real_publication_smoke as smoke

        temporary, root = self._fresh_root()
        try:
            with self.assertRaises(KeyboardInterrupt):
                smoke.run(root, _qualification_hook=mock.Mock(side_effect=KeyboardInterrupt))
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
