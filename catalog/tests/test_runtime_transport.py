"""Trusted executable fixtures exercise subprocesses, not a live Docker daemon."""
import importlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


class RuntimeTransportTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="runtime-transport-test-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.log = self.root / "calls.jsonl"
        self.docker = self.root / "trusted-docker-fixture"
        self.compose = self.root / "trusted-compose-fixture"
        self.fixture(self.docker)
        self.fixture(self.compose, "print('2.40.3')")

    def module(self):
        try:
            return importlib.import_module("catalog.runtime_transport")
        except ModuleNotFoundError:
            self.fail("production runtime transport is missing")

    def fixture(self, path, body="print('[]')"):
        path.write_text(
            f"#!{sys.executable}\nimport json, os, sys, time, signal\n"
            f"with open({str(self.log)!r}, 'a') as stream:\n"
            "    stream.write(json.dumps({'argv': sys.argv[1:], 'env': dict(os.environ), "
            "'cwd': os.getcwd()}) + '\\n')\n" + body + "\n"
        )
        path.chmod(0o700)

    def backend(self, **updates):
        module = self.module()
        values = dict(endpoint="unix:///run/trusted-docker.sock",
                      docker_executable=str(self.docker),
                      compose_executable=str(self.compose), scratch_root=str(self.root))
        values.update(updates)
        return module.BackendConfig(**values)

    def calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def test_closed_read_uses_backend_endpoint_and_private_config_not_ambient(self):
        module = self.module()
        with patch.dict(os.environ, {"DOCKER_HOST": "ssh://hostile.invalid",
                "DOCKER_CONTEXT": "hostile", "DOCKER_CONFIG": str(self.root / "hostile"),
                "LD_PRELOAD": "/hostile", "COMPOSE_ENV_FILES": "/hostile",
                "PATH": "/hostile", "HOME": "/hostile"}):
            with module.RuntimeTransport(self.backend()) as transport:
                self.assertEqual(b"[]\n", transport.read("container_list"))
                call = self.calls()[0]
                argv = call["argv"]
                self.assertEqual(["--config", argv[1], "--host", "unix:///run/trusted-docker.sock",
                                  "container", "ls", "--all", "--no-trunc", "--format", "{{json .}}"], argv)
                self.assertEqual("/", call["cwd"])
                self.assertEqual("/usr/bin:/bin", call["env"]["PATH"])
                self.assertNotIn("DOCKER_CONTEXT", call["env"])
                self.assertNotIn("LD_PRELOAD", call["env"])
                self.assertNotIn("COMPOSE_ENV_FILES", call["env"])
                config = Path(argv[1])
                self.assertEqual({"auths": {}, "currentContext": ""}, json.loads((config / "config.json").read_text()))
                self.assertEqual(0o700, config.stat().st_mode & 0o777)
                self.assertEqual(0o600, (config / "config.json").stat().st_mode & 0o777)
                self.assertEqual(str(config), call["env"]["DOCKER_CONFIG"])
                self.assertEqual(str(config), call["env"]["HOME"])
            self.assertFalse(config.exists())
        self.assertEqual(sorted([self.docker.name, self.compose.name, self.log.name]), sorted(p.name for p in self.root.iterdir()))


    def test_every_read_operation_has_a_fixed_grammar(self):
        module = self.module()
        identity = "a" * 64
        image = "example.invalid/reviewed@sha256:" + identity
        cases = {
            "version": ((), ["version", "--format", "{{json .}}"]),
            "info": ((), ["info", "--format", "{{json .}}"]),
            "container_list": ((), ["container", "ls", "--all", "--no-trunc", "--format", "{{json .}}"]),
            "container_inspect": ((identity,), ["container", "inspect", "--", identity]),
            "image_inspect": ((image,), ["image", "inspect", "--", image]),
            "network_list": ((), ["network", "ls", "--no-trunc", "--format", "{{json .}}"]),
            "network_inspect": ((identity,), ["network", "inspect", "--", identity]),
            "compose_version": ((), ["version", "--short"]),
        }
        with module.RuntimeTransport(self.backend()) as transport:
            for operation, (operands, expected) in cases.items():
                with self.subTest(operation=operation):
                    transport.read(operation, operands)
                    actual = self.calls()[-1]["argv"]
                    self.assertEqual(expected, actual if operation == "compose_version" else actual[4:])
            self.assertEqual(0, transport._budget.git_calls)
            self.assertEqual(len(cases), transport._budget.subprocesses)

    def test_hostile_command_and_configuration_types_never_execute_behavior(self):
        module = self.module()
        class Hostile:
            def __str__(self): raise AssertionError("str executed")
            def __iter__(self): raise AssertionError("iteration executed")
            def __fspath__(self): raise AssertionError("fspath executed")
            def __eq__(self, other): raise AssertionError("comparison executed")
        class Text(str):
            def startswith(self, *args): raise AssertionError("startswith executed")
        for config in (Hostile(), {}, self.backend(endpoint=Hostile()),
                self.backend(endpoint=Text("unix:///run/a.sock")),
                self.backend(endpoint="ssh://user:secret@host"),
                self.backend(endpoint="tcp://127.0.0.1:2375"),
                self.backend(endpoint="unix:///run/../run/a.sock"),
                self.backend(docker_executable=Hostile()),
                self.backend(docker_executable="relative")):
            with self.subTest(kind=type(config)), self.assertRaises(module.TransportRefusal):
                module.RuntimeTransport(config)
        with module.RuntimeTransport(self.backend()) as transport:
            for operation, operands in ((Hostile(), ()), (Text("info"), ()), ("pull", ()),
                    ("info", Hostile()), ("info", []), ("info", ("--help",)),
                    ("container_inspect", (Hostile(),)), ("container_inspect", ("--all",)),
                    ("container_inspect", ("a" * 64,) * 257),
                    ("container_inspect", ("a" * 64,) * 2),
                    ("image_inspect", ("example:latest",)),
                    ("network_inspect", (Text("a" * 64),))):
                with self.subTest(operation=type(operation)), self.assertRaises(module.TransportRefusal):
                    transport.read(operation, operands)
        self.assertFalse(self.log.exists())

    def test_stderr_is_a_redacted_refusal_even_on_success_and_failure(self):
        module = self.module()
        for exit_code in (0, 1):
            self.fixture(self.docker, f"sys.stderr.write('credential-shaped endpoint private data'); sys.exit({exit_code})")
            with module.RuntimeTransport(self.backend()) as transport:
                with self.assertRaises(module.TransportRefusal) as error:
                    transport.read("info")
                self.assertEqual("runtime transport: command refused", str(error.exception))
                self.assertIsNone(error.exception.__cause__)
                self.assertTrue(error.exception.__suppress_context__)
                self.assertGreater(transport._budget.subprocess_output_bytes, 0)

    def test_limits_are_finite_copied_reduce_only_and_prevent_extra_processes(self):
        module = self.module()
        from dataclasses import replace
        for limits in ({}, object(), replace(module.DEFAULT_LIMITS, subprocesses=True),
                replace(module.DEFAULT_LIMITS, subprocesses=33),
                replace(module.DEFAULT_LIMITS, elapsed_seconds=float("nan")),
                replace(module.DEFAULT_LIMITS, elapsed_seconds=10 ** 10000),
                replace(module.DEFAULT_LIMITS, subprocess_seconds=float("inf")),
                replace(module.DEFAULT_LIMITS, filesystem_bytes=-1)):
            with self.subTest(limits=type(limits)), self.assertRaises(module.TransportRefusal):
                module.RuntimeTransport(self.backend(), operation_limits=limits)
        limits = replace(module.DEFAULT_LIMITS, subprocesses=1)
        with module.RuntimeTransport(self.backend(), operation_limits=limits) as transport:
            object.__setattr__(limits, "subprocesses", 32)
            transport.read("info")
            with self.assertRaises(module.TransportRefusal):
                transport.read("info")
        self.assertEqual(1, len(self.calls()))

    def test_aggregate_output_both_streams_and_calls_are_bounded(self):
        module = self.module()
        from dataclasses import replace
        for body in ("sys.stdout.write('x' * 65)", "sys.stderr.write('x' * 65)",
                "sys.stdout.write('x' * 40); sys.stderr.write('y' * 40)"):
            with self.subTest(body=body):
                self.fixture(self.docker, body)
                limits = replace(module.DEFAULT_LIMITS, subprocess_output_bytes=64)
                with module.RuntimeTransport(self.backend(), operation_limits=limits) as transport:
                    with self.assertRaises(module.TransportRefusal):
                        transport.read("info")
        self.fixture(self.docker, "sys.stdout.write('x' * 40)")
        with module.RuntimeTransport(self.backend(), operation_limits=limits) as transport:
            self.assertEqual(40, len(transport.read("info")))
            with self.assertRaises(module.TransportRefusal):
                transport.read("info")


    def test_zero_output_capacity_refuses_before_any_recorded_launch(self):
        from dataclasses import replace
        module = self.module()
        self.fixture(self.docker, "pass")
        self.fixture(self.compose, "pass")
        limits = replace(module.DEFAULT_LIMITS, subprocess_output_bytes=0)
        with module.RuntimeTransport(self.backend(), operation_limits=limits) as transport:
            for operation in ("info", "compose_version"):
                with self.subTest(operation=operation):
                    with self.assertRaisesRegex(module.TransportRefusal, "^runtime transport: command refused$") as error:
                        transport.read(operation)
                    self.assertTrue(error.exception.__suppress_context__)
                    self.assertIsNone(error.exception.__cause__)
            self.assertEqual(0, transport._budget.subprocesses)
            self.assertEqual(0, transport._budget.subprocess_output_bytes)
        self.assertFalse(self.log.exists())

    def test_exact_output_exhaustion_allows_only_the_first_recorded_launch(self):
        from dataclasses import replace
        module = self.module()
        self.fixture(self.docker, "sys.stdout.write('x')")
        self.fixture(self.compose, "pass")
        limits = replace(module.DEFAULT_LIMITS, subprocess_output_bytes=1)
        with module.RuntimeTransport(self.backend(), operation_limits=limits) as transport:
            self.assertEqual(b"x", transport.read("info"))
            for operation in ("compose_version", "info"):
                with self.subTest(operation=operation):
                    with self.assertRaisesRegex(module.TransportRefusal, "^runtime transport: command refused$"):
                        transport.read(operation)
            self.assertEqual(1, transport._budget.subprocesses)
            self.assertEqual(1, transport._budget.subprocess_output_bytes)
            self.assertIsNone(transport._budget._active_subprocess_started)
        self.assertEqual(1, len(self.calls()))

    def test_output_overflow_cannot_launch_again_even_if_next_command_is_silent(self):
        from dataclasses import replace
        module = self.module()
        for body in ("sys.stdout.write('xx')", "sys.stderr.write('xx')",
                     "sys.stdout.write('x'); sys.stderr.write('x')"):
            with self.subTest(body=body):
                self.log.unlink(missing_ok=True)
                self.fixture(self.docker, body)
                self.fixture(self.compose, "pass")
                limits = replace(module.DEFAULT_LIMITS, subprocess_output_bytes=1)
                with module.RuntimeTransport(self.backend(), operation_limits=limits) as transport:
                    with self.assertRaises(module.TransportRefusal):
                        transport.read("info")
                    self.assertGreater(transport._budget.subprocess_output_bytes, 1)
                    self.fixture(self.docker, "pass")
                    for operation in ("info", "compose_version"):
                        with self.assertRaisesRegex(module.TransportRefusal, "^runtime transport: command refused$") as error:
                            transport.read(operation)
                        self.assertIsNone(error.exception.__cause__)
                        self.assertTrue(error.exception.__suppress_context__)
                    self.assertEqual(1, transport._budget.subprocesses)
                    self.assertIsNone(transport._budget._active_subprocess_started)
                self.assertEqual(1, len(self.calls()))

    def test_remaining_output_capacity_admits_silent_and_output_commands(self):
        from dataclasses import replace
        module = self.module()
        self.fixture(self.docker, "sys.stdout.write('x')")
        self.fixture(self.compose, "pass")
        limits = replace(module.DEFAULT_LIMITS, subprocess_output_bytes=3)
        with module.RuntimeTransport(self.backend(), operation_limits=limits) as transport:
            self.assertEqual(b"x", transport.read("info"))
            self.assertEqual(b"", transport.read("compose_version"))
            self.assertEqual(b"x", transport.read("info"))
            self.assertEqual(3, transport._budget.subprocesses)
            self.assertEqual(2, transport._budget.subprocess_output_bytes)
        self.assertEqual(3, len(self.calls()))

    def test_output_admission_does_not_bypass_count_or_elapsed_time_limits(self):
        import time
        from dataclasses import replace
        module = self.module()
        self.fixture(self.docker, "pass")
        limits = replace(module.DEFAULT_LIMITS, subprocesses=0, subprocess_output_bytes=1)
        with module.RuntimeTransport(self.backend(), operation_limits=limits) as transport:
            with self.assertRaises(module.TransportRefusal):
                transport.read("info")
        self.assertFalse(self.log.exists())
        limits = replace(module.DEFAULT_LIMITS, elapsed_seconds=0.1, subprocess_output_bytes=1)
        with module.RuntimeTransport(self.backend(), operation_limits=limits) as transport:
            time.sleep(0.15)
            with self.assertRaises(module.TransportRefusal):
                transport.read("info")
            self.assertEqual(0, transport._budget.subprocesses)
        self.assertFalse(self.log.exists())

    def render_fixture(self, transport, files=None):
        from catalog.render import RenderBindings, render_catalog_project
        from catalog.tests.test_render import catalog_entry, inventory_digest, FIXTURE_ROOT, SERVICE_ID, HOST_ID
        from dataclasses import replace
        if files is None:
            return render_catalog_project(catalog_entry(), RenderBindings(SERVICE_ID, HOST_ID),
                                          FIXTURE_ROOT, runtime_transport=transport)
        return render_catalog_project(replace(catalog_entry(), catalog_project_digest=inventory_digest(files)),
            RenderBindings(SERVICE_ID, HOST_ID), FIXTURE_ROOT, source_loader=lambda *_: files,
            runtime_transport=transport)

    def compose_model_fixture(self, model=None, version="2.40.3"):
        from catalog.tests.test_render import FIXTURE_ROOT
        if model is None:
            model = (FIXTURE_ROOT / "compose.rendered.json").read_text()
        self.fixture(self.compose, f"print({version!r} if sys.argv[1:] == ['version', '--short'] else {model!r}, end='\\n')")

    def test_existing_full_model_renderer_consumes_transport_and_keeps_provenance(self):
        self.compose_model_fixture()
        with self.module().RuntimeTransport(self.backend()) as transport:
            rendered = self.render_fixture(transport)
            self.assertEqual("render-project", json.loads(rendered.file_bytes("compose.rendered.json"))["name"])
            self.assertEqual(2, transport._budget.subprocesses)
            calls = self.calls()
            self.assertEqual(["version", "--short"], calls[0]["argv"])
            argv = calls[1]["argv"]
            self.assertEqual(["--ansi", "never", "--env-file"], argv[:3])
            self.assertEqual(["config", "--format", "json"], argv[-3:])
            self.assertIn("--project-name", argv)
            self.assertEqual("render-project", argv[argv.index("--project-name") + 1])
            self.assertEqual("unix:///run/trusted-docker.sock", calls[1]["env"]["DOCKER_HOST"])
            self.assertNotIn("DOCKER_CONTEXT", calls[1]["env"])
            self.assertEqual("/srv/fixture-media", calls[1]["env"]["MEDIA_PATH"])
            self.assertEqual(0, transport._budget.git_calls)
        self.assertFalse(Path(argv[argv.index("--project-directory") + 1]).exists())

    def test_recomputed_source_model_pair_cannot_bypass_full_model_equality(self):
        from catalog.tests.test_render import source_inventory
        from catalog.render import RenderedFile
        from catalog.schema import ValidationError
        self.compose_model_fixture()
        files = tuple(RenderedFile(item.path, item.executable,
                item.content.replace(b'"infinity"', b'"contradiction"') if item.path == "compose.rendered.json" else item.content)
            for item in source_inventory())
        with self.module().RuntimeTransport(self.backend()) as transport:
            with self.assertRaisesRegex(ValidationError, "complete Compose model"):
                self.render_fixture(transport, files)

    def test_transport_rejects_unsupported_compose_before_config(self):
        from catalog.schema import ValidationError
        self.compose_model_fixture(version="9.99.0")
        with self.module().RuntimeTransport(self.backend()) as transport:
            with self.assertRaises(ValidationError):
                self.render_fixture(transport)
        self.assertEqual(1, len(self.calls()))

    def test_transport_compose_rejects_duplicate_deep_or_malformed_json(self):
        from catalog.schema import ValidationError
        for raw in ('{"services":{},"services":{}}', '[' * 100 + '0' + ']' * 100, 'not-json'):
            with self.subTest(raw=raw[:30]):
                self.compose_model_fixture(model=raw)
                with self.module().RuntimeTransport(self.backend()) as transport:
                    with self.assertRaises(ValidationError):
                        self.render_fixture(transport)

    def test_source_validation_precedes_any_compose_execution(self):
        from catalog.tests.test_render import source_inventory
        from catalog.render import RenderedFile
        from catalog.schema import ValidationError
        files = tuple(RenderedFile(item.path, item.executable,
                item.content + b'\ninclude: /hostile.yaml\n' if item.path == "compose.yaml" else item.content)
            for item in source_inventory())
        with self.module().RuntimeTransport(self.backend()) as transport:
            with self.assertRaises(ValidationError):
                self.render_fixture(transport, files)
        self.assertFalse(self.log.exists())

    def test_transport_renderer_rejects_injected_transport_and_caller_budget(self):
        from catalog.schema import ValidationError, OperationBudget
        with self.assertRaises(ValidationError):
            self.render_fixture(object())
        from catalog.render import render_catalog_project, RenderBindings
        from catalog.tests.test_render import catalog_entry, FIXTURE_ROOT, SERVICE_ID, HOST_ID
        with self.module().RuntimeTransport(self.backend()) as transport:
            with self.assertRaises(ValidationError):
                render_catalog_project(catalog_entry(), RenderBindings(SERVICE_ID, HOST_ID), FIXTURE_ROOT,
                    runtime_transport=transport, operation_budget=OperationBudget.start(self.module().DEFAULT_LIMITS))
        self.assertFalse(self.log.exists())

    def test_entry_interruption_unwinds_private_config_and_preserves_interruption(self):
        module = self.module()
        with patch("os.fdopen", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                with module.RuntimeTransport(self.backend()):
                    pass
        self.assertEqual(sorted([self.docker.name, self.compose.name]), sorted(p.name for p in self.root.iterdir()))


    def test_deadline_and_early_eof_cannot_escape_supervision(self):
        import time
        from dataclasses import replace
        module = self.module()
        for body in ("time.sleep(20)", "os.close(1); os.close(2); time.sleep(20)"):
            with self.subTest(body=body):
                self.fixture(self.docker, body)
                limits = replace(module.DEFAULT_LIMITS, subprocess_seconds=0.15)
                started = time.monotonic()
                with module.RuntimeTransport(self.backend(), operation_limits=limits) as transport:
                    with self.assertRaises(module.TransportRefusal):
                        transport.read("info")
                    self.assertIsNone(transport._budget._active_subprocess_started)
                self.assertLess(time.monotonic() - started, 2)

    def test_pipe_detached_term_ignoring_descendants_retired_on_success_and_timeout(self):
        import subprocess
        import time
        from dataclasses import replace
        module = self.module()
        child_file = self.root / "descendant.pid"
        sentinel = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(20)"],
                                    start_new_session=True)
        self.addCleanup(lambda: (sentinel.terminate(), sentinel.wait(timeout=2)))
        for success in (True, False):
            child_file.unlink(missing_ok=True)
            body = ("child = os.fork()\nif child == 0:\n"
                    "    signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                    "    os.close(1); os.close(2)\n"
                    f"    open({str(child_file)!r}, 'w').write(str(os.getpid()))\n"
                    "    time.sleep(20)\n    os._exit(0)\n"
                    + ("time.sleep(0.05); print('[]')" if success else "time.sleep(20)"))
            self.fixture(self.docker, body)
            limits = replace(module.DEFAULT_LIMITS, subprocess_seconds=0.3)
            with self.subTest(success=success), module.RuntimeTransport(self.backend(), operation_limits=limits) as transport:
                if success:
                    self.assertEqual(b"[]\n", transport.read("info"))
                else:
                    with self.assertRaises(module.TransportRefusal):
                        transport.read("info")
                pid = int(child_file.read_text())
                for attempt in range(100):
                    try:
                        state = Path(f"/proc/{pid}/stat").read_text().split(") ", 1)[1].split()[0]
                    except FileNotFoundError:
                        break
                    if state == "Z":  # Dead orphan; reaping belongs to host PID 1.
                        break
                    time.sleep(0.01)
                else:
                    self.fail("owned descendant survived group retirement")
                self.assertIsNone(sentinel.poll())

    def test_interrupt_running_child_retires_group_and_closes_descriptors(self):
        import signal
        module = self.module()
        before = len(list(Path("/proc/self/fd").iterdir()))
        self.fixture(self.docker, "time.sleep(20)")
        previous = signal.getsignal(signal.SIGALRM)
        def interrupt(*args):
            raise KeyboardInterrupt
        signal.signal(signal.SIGALRM, interrupt)
        try:
            with module.RuntimeTransport(self.backend()) as transport:
                signal.setitimer(signal.ITIMER_REAL, 0.15)
                try:
                    with self.assertRaises(KeyboardInterrupt):
                        transport.read("info")
                finally:
                    signal.setitimer(signal.ITIMER_REAL, 0)
                self.assertIsNone(transport._budget._active_subprocess_started)
        finally:
            signal.signal(signal.SIGALRM, previous)
        self.assertEqual(before, len(list(Path("/proc/self/fd").iterdir())))
        self.assertFalse(any(p.name.startswith("wildstone-runtime-") for p in self.root.iterdir()))

    def test_repeated_failure_and_entry_interruption_do_not_leak_descriptors(self):
        module = self.module()
        self.fixture(self.docker, "sys.exit(1)")
        before = len(list(Path("/proc/self/fd").iterdir()))
        for _ in range(5):
            with module.RuntimeTransport(self.backend()) as transport:
                with self.assertRaises(module.TransportRefusal):
                    transport.read("info")
            with patch("os.fdopen", side_effect=SystemExit):
                with self.assertRaises(SystemExit):
                    with module.RuntimeTransport(self.backend()):
                        pass
        self.assertEqual(before, len(list(Path("/proc/self/fd").iterdir())))

    def test_fixture_cannot_override_transport_environment_and_budget_is_shared_with_render(self):
        from dataclasses import replace
        from catalog.tests.test_render import source_inventory
        from catalog.render import RenderedFile
        from catalog.schema import ValidationError
        module = self.module()
        self.compose_model_fixture()
        for key in ("DOCKER_CONTEXT", "DOCKER_HOST", "DOCKER_CONFIG", "COMPOSE_ENV_FILES", "LD_PRELOAD", "HOME"):
            files = tuple(RenderedFile(item.path, item.executable,
                    item.content + f"{key}=hostile\n".encode() if item.path == "compose.fixture.env" else item.content)
                for item in source_inventory())
            with self.subTest(key=key), module.RuntimeTransport(self.backend()) as transport:
                with self.assertRaises(ValidationError):
                    self.render_fixture(transport, files)
        self.assertFalse(self.log.exists())
        limits = replace(module.DEFAULT_LIMITS, subprocesses=1)
        with module.RuntimeTransport(self.backend(), operation_limits=limits) as transport:
            with self.assertRaises(ValidationError):
                self.render_fixture(transport)
        self.assertEqual(1, len(self.calls()))
        self.assertEqual(["version", "--short"], self.calls()[0]["argv"])

    def test_single_use_and_unavailable_executable_are_redacted(self):
        module = self.module()
        transport = module.RuntimeTransport(self.backend(docker_executable=str(self.root / "missing")))
        with self.assertRaises(module.TransportRefusal):
            transport.read("info")
        with transport:
            with self.assertRaisesRegex(module.TransportRefusal, "^runtime transport: command refused$"):
                transport.read("info")
        with self.assertRaises(module.TransportRefusal):
            with transport:
                pass
        self.assertFalse(self.log.exists())


    def test_scratch_is_owned_by_transport_and_revalidated_after_config(self):
        from catalog.tests.test_render import FIXTURE_ROOT
        from catalog.schema import ValidationError
        model = (FIXTURE_ROOT / "compose.rendered.json").read_text()
        self.compose_model_fixture()
        with self.module().RuntimeTransport(self.backend()) as transport:
            self.render_fixture(transport)
            directory = Path(self.calls()[-1]["argv"][self.calls()[-1]["argv"].index("--project-directory") + 1])
            self.assertTrue(directory.is_relative_to(Path(transport._private)))
        self.fixture(self.compose,
            "if sys.argv[1:] == ['version', '--short']:\n    print('2.40.3')\nelse:\n"
            "    fd_path = sys.argv[sys.argv.index('-f') + 1]\n"
            "    directory = sys.argv[sys.argv.index('--project-directory') + 1]\n"
            "    with open(directory + '/compose.yaml', 'ab') as out: out.write(b'\\n# concurrent change\\n')\n"
            f"    print({model!r})")
        with self.module().RuntimeTransport(self.backend()) as transport:
            with self.assertRaises(ValidationError):
                self.render_fixture(transport)

    def test_contradictory_bind_creation_evidence_is_not_overwritten(self):
        from catalog.tests.test_render import FIXTURE_ROOT
        from catalog.schema import ValidationError
        model = json.loads((FIXTURE_ROOT / "compose.rendered.json").read_text())
        model["services"]["app"]["volumes"][0]["bind"]["create_host_path"] = True
        self.compose_model_fixture(model=json.dumps(model))
        with self.module().RuntimeTransport(self.backend()) as transport:
            with self.assertRaises(ValidationError):
                self.render_fixture(transport)


    def test_forged_and_subclassed_transport_inputs_fail_closed_without_callbacks(self):
        module = self.module()
        forged = object.__new__(module.BackendConfig)
        with self.assertRaises(module.TransportRefusal):
            module.RuntimeTransport(forged)
        class ForeignTransport(module.RuntimeTransport):
            def _invoke(self, *args, **kwargs):
                raise AssertionError("subclass callback executed")
        transport = ForeignTransport(self.backend())
        with self.assertRaises(module.TransportRefusal):
            transport.read("info")
        self.assertFalse(self.log.exists())


    def test_mutation_and_restoration_of_scratch_source_is_detected(self):
        from catalog.tests.test_render import FIXTURE_ROOT
        from catalog.schema import ValidationError
        model = (FIXTURE_ROOT / "compose.rendered.json").read_text()
        self.fixture(self.compose,
            "if sys.argv[1:] == ['version', '--short']:\n    print('2.40.3')\nelse:\n"
            "    directory = sys.argv[sys.argv.index('--project-directory') + 1]\n"
            "    source = directory + '/compose.yaml'\n"
            "    with open(source, 'rb') as stream: original = stream.read()\n"
            "    with open(source, 'wb') as stream: stream.write(original.replace(b'infinity', b'changed!'))\n"
            "    with open(source, 'wb') as stream: stream.write(original)\n"
            f"    print({model!r})")
        with self.module().RuntimeTransport(self.backend()) as transport:
            with self.assertRaises((ValidationError, RuntimeError)):
                self.render_fixture(transport)


    def test_abs_and_generic_reviewed_models_use_the_same_transport_seam(self):
        from catalog.render import render_catalog_project, reviewed_render_bindings
        from catalog.tests.test_installation_bindings import entry, PROJECT_ROOT, SERVICE_ID, HOST_ID
        model = (PROJECT_ROOT / "compose.rendered.json").read_text()
        self.compose_model_fixture(model=model)
        with self.module().RuntimeTransport(self.backend()) as transport:
            rendered = render_catalog_project(entry(),
                reviewed_render_bindings(SERVICE_ID, HOST_ID, PROJECT_ROOT), PROJECT_ROOT,
                runtime_transport=transport)
            self.assertEqual(6, len(json.loads(rendered.file_bytes("compose.rendered.json"))
                                    ["services"]["audiobookshelf"]["volumes"]))
            self.assertEqual(2, transport._budget.subprocesses)
        self.compose_model_fixture()
        with self.module().RuntimeTransport(self.backend()) as transport:
            self.render_fixture(transport)
            self.assertEqual(2, transport._budget.subprocesses)


    def test_cleanup_failures_are_fixed_redacted_refusals(self):
        module = self.module()
        transport = module.RuntimeTransport(self.backend())
        transport.__enter__()
        cleanup = transport._temporary.cleanup
        try:
            with patch.object(transport._temporary, "cleanup", side_effect=OSError("private connection detail")):
                with self.assertRaisesRegex(module.TransportRefusal, "^runtime transport: cleanup refused$"):
                    transport.__exit__(None, None, None)
        finally:
            cleanup()
        self.assertTrue(transport._closed)


if __name__ == "__main__":
    unittest.main()
