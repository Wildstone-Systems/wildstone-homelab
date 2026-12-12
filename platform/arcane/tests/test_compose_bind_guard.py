from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

PROJECT = Path(__file__).resolve().parents[1]
HELPER = PROJECT / "compose_bind_guard.py"
SPEC = importlib.util.spec_from_file_location("arcane_compose_bind_guard", HELPER)
assert SPEC and SPEC.loader
guard = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(guard)


class ComposeBindGuardTests(unittest.TestCase):
    def run_guard(self, *arguments: object, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(HELPER), *(str(item) for item in arguments)],
            cwd=PROJECT.parents[1], capture_output=True, text=True, check=False,
            timeout=20, env=env or {**os.environ, "COMPOSE_PROGRESS": "quiet"},
        )

    def test_yaml_shape_rejects_secondary_inputs_before_compose_execution(self) -> None:
        hostile = {
            "quoted-extends": 'services:\n  app:\n    "extends":\n      file: external.yaml\n      service: base\n',
            "quoted-env-file": "services:\n  app:\n    'env_file': external.env\n",
            "flow-env-file": "services: {app: {image: busybox, env_file: external.env}}\n",
            "flow-include": "{include: external.yaml, services: {app: {image: busybox}}}\n",
            "alias-merge": "defaults: &defaults {env_file: external.env}\nservices: {app: {<<: *defaults, image: busybox}}\n",
            "custom-tag": "services: !unsafe {app: {image: busybox}}\n",
        }
        for name, source_text in hostile.items():
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                source = root / "source"
                source.mkdir()
                compose = source / "compose.yaml"
                compose.write_text(source_text, encoding="utf-8")
                external = source / "external.yaml"
                external.write_text("services: {base: {image: busybox}}\n", encoding="utf-8")
                marker = root / "compose-executed"
                fake = root / "docker"
                fake.write_text(f"#!/bin/sh\n: > {marker}\nexit 0\n", encoding="utf-8")
                fake.chmod(0o755)
                result = self.run_guard(
                    "preflight", "--compose", compose,
                    "--source-project-directory", source,
                    "--destination-project-directory", root / "managed" / "demo",
                    "--baseline", root / "private" / "storage.json",
                    env={**os.environ, "PATH": str(root) + os.pathsep + os.environ["PATH"]},
                )
                self.assertNotEqual(0, result.returncode)
                self.assertEqual("compose bind guard refused\n", result.stderr)
                self.assertFalse(marker.exists())
                self.assertFalse((root / "private" / "storage.json").exists())
                self.assertEqual("services: {base: {image: busybox}}\n", external.read_text(encoding="utf-8"))

    def test_yaml_event_bounds_reject_deep_and_alias_hostile_sources(self) -> None:
        deep = "value"
        for _ in range(guard.MAX_YAML_DEPTH + 2):
            deep = "[" + deep + "]"
        hostile = (
            deep,
            "base: &base {image: busybox}\nservices:\n" + "".join(
                f"  app{i}: *base\n" for i in range(512)
            ),
            "services: {app: {image: busybox}, x: [" + ",".join("v" for _ in range(guard.MAX_YAML_NODES + 1)) + "]}\n",
            "services: {app: {image: '" + "x" * (guard.MAX_YAML_SCALAR_BYTES + 1) + "'}}\n",
        )
        for source in hostile:
            with self.subTest(kind=source[:16]):
                with self.assertRaises(guard.GuardError):
                    guard._validate_compose_source(source.encode("utf-8"))

    def test_yaml_shape_accepts_benign_ordinary_compose(self) -> None:
        source = b"""services:
  app:
    image: busybox:latest
    environment:
      MODE: safe
    volumes:
      - state:/state:ro
volumes:
  state:
    name: stable-state
"""
        model = guard._validate_compose_source(source)
        self.assertEqual("busybox:latest", model["services"]["app"]["image"])
        self.assertIsNotNone(guard.yaml)
        self.assertEqual(guard.PYYAML_VERSION, guard.yaml.__version__)

    @staticmethod
    def write_compose(path: Path, volume_lines: str) -> None:
        path.write_text(
            "services:\n  app:\n    image: busybox:latest\n    volumes:\n" + volume_lines
            + "volumes:\n  named-data: {}\n",
            encoding="utf-8",
        )

    def test_relative_bind_forms_refuse_before_candidate_or_baseline_creation(self) -> None:
        cases = {
            "short-child": "      - ./data:/data:ro\n",
            "short-parent": "      - ../shared:/shared\n",
            "long-relative": (
                "      - type: bind\n        source: ./state\n"
                "        target: /state\n        read_only: true\n"
            ),
        }
        for name, volume in cases.items():
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                source = root / "local" / "demo"
                source.mkdir(parents=True)
                destination = root / "managed" / "demo"
                baseline = root / "private" / "binds.json"
                self.write_compose(source / "compose.yaml", volume)
                before = (source / "compose.yaml").read_bytes()

                result = self.run_guard(
                    "preflight", "--compose", source / "compose.yaml",
                    "--source-project-directory", source,
                    "--destination-project-directory", destination,
                    "--baseline", baseline,
                )

                self.assertNotEqual(0, result.returncode)
                self.assertEqual("compose bind guard refused\n", result.stderr)
                self.assertEqual("", result.stdout)
                self.assertFalse(baseline.exists())
                self.assertFalse(destination.exists())
                self.assertEqual(before, (source / "compose.yaml").read_bytes())

    def test_absolute_bind_and_named_volume_preserve_exact_model(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "local" / "demo"
            destination = root / "managed" / "demo"
            stable = root / "stable-data"
            source.mkdir(parents=True)
            stable.mkdir()
            baseline = root / "private" / "binds.json"
            volume = (
                f"      - type: bind\n        source: {stable}\n"
                "        target: /state\n        read_only: true\n"
                "        bind:\n          create_host_path: false\n"
                "      - named-data:/named\n"
            )
            self.write_compose(source / "compose.yaml", volume)

            preflight = self.run_guard(
                "preflight", "--compose", source / "compose.yaml",
                "--source-project-directory", source,
                "--destination-project-directory", destination,
                "--baseline", baseline,
            )
            self.assertEqual(0, preflight.returncode, preflight.stderr)
            self.assertTrue(baseline.exists())
            self.assertEqual(0o600, baseline.stat().st_mode & 0o777)

            destination.mkdir(parents=True)
            (destination / "compose.yaml").write_bytes((source / "compose.yaml").read_bytes())
            verified = self.run_guard(
                "verify", "--compose", destination / "compose.yaml",
                "--project-directory", destination, "--baseline", baseline,
            )
            self.assertEqual(0, verified.returncode, verified.stderr)
            self.assertEqual("", verified.stdout)

    def test_named_volume_only_is_relocation_safe(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "local" / "demo"
            destination = root / "managed" / "demo"
            baseline = root / "private" / "binds.json"
            source.mkdir(parents=True)
            self.write_compose(source / "compose.yaml", "      - named-data:/named:ro\n")
            result = self.run_guard(
                "preflight", "--compose", source / "compose.yaml",
                "--source-project-directory", source,
                "--destination-project-directory", destination,
                "--baseline", baseline,
            )
            self.assertEqual(0, result.returncode, result.stderr)

    def test_source_only_dotenv_cannot_switch_named_volume(self) -> None:
        cases = {
            "service-mount": (
                "services:\n  app:\n    image: busybox:latest\n    volumes:\n      - ${VOL:-new-data}:/state\n"
                "volumes:\n  old-data: {}\n  new-data: {}\n",
                "VOL=old-data\n",
            ),
            "top-level-name": (
                "services:\n  app:\n    image: busybox:latest\n    volumes:\n      - state:/state\n"
                "volumes:\n  state:\n    name: ${VOL_NAME:-new-state}\n",
                "VOL_NAME=old-state\n",
            ),
        }
        for name, (compose_text, dotenv) in cases.items():
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                source = root / "source"
                candidate = root / "candidate"
                destination = root / "managed" / "demo"
                source.mkdir()
                candidate.mkdir()
                (source / "compose.yaml").write_text(compose_text, encoding="utf-8")
                (source / ".env").write_text(dotenv, encoding="utf-8")
                (candidate / "compose.yaml").write_text(compose_text, encoding="utf-8")
                baseline = root / "private" / "mounts.json"
                preflight = self.run_guard(
                    "preflight", "--compose", source / "compose.yaml",
                    "--source-project-directory", source,
                    "--destination-project-directory", destination,
                    "--baseline", baseline,
                )
                self.assertEqual(0, preflight.returncode, preflight.stderr)
                verified = self.run_guard(
                    "verify", "--compose", candidate / "compose.yaml",
                    "--compose-root", candidate,
                    "--project-directory", destination, "--baseline", baseline,
                )
                self.assertNotEqual(0, verified.returncode)
                self.assertEqual("compose bind guard refused\n", verified.stderr)

    def test_stable_named_volume_and_definition_pass(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source"
            destination = root / "managed" / "demo"
            source.mkdir()
            compose = source / "compose.yaml"
            compose.write_text(
                "services:\n  app:\n    image: busybox:latest\n    volumes:\n      - state:/state:ro\n"
                "volumes:\n  state:\n    name: stable-state\n    external: true\n",
                encoding="utf-8",
            )
            baseline = root / "private" / "mounts.json"
            self.assertEqual(0, self.run_guard(
                "preflight", "--compose", compose,
                "--source-project-directory", source,
                "--destination-project-directory", destination,
                "--baseline", baseline,
            ).returncode)
            destination.mkdir(parents=True)
            (destination / "compose.yaml").write_bytes(compose.read_bytes())
            result = self.run_guard(
                "verify", "--compose", destination / "compose.yaml",
                "--compose-root", destination,
                "--project-directory", destination, "--baseline", baseline,
            )
            self.assertEqual(0, result.returncode, result.stderr)

    def test_input_validation_rejects_oversize_symlink_and_fifo_without_blocking(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = root / "project"
            project.mkdir()
            outside = root / "outside.yaml"
            outside.write_text("services: {}\n", encoding="utf-8")
            cases = []
            oversized = project / "oversized.yaml"
            oversized.write_bytes(b"x" * (guard.MAX_COMPOSE_BYTES + 1))
            cases.append(oversized)
            symlink = project / "symlink.yaml"
            symlink.symlink_to(outside)
            cases.append(symlink)
            fifo = project / "fifo.yaml"
            os.mkfifo(fifo)
            cases.append(fifo)
            for compose in cases:
                with self.subTest(compose=compose.name):
                    started = time.monotonic()
                    with self.assertRaises(guard.GuardError):
                        guard._open_compose_input(compose, project, compose.name)
                    self.assertLess(time.monotonic() - started, 1.0)

    def test_stream_caps_timeout_descendant_cleanup_and_no_fd_leak(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fake = root / "docker"
            pid_file = root / "child.pid"
            fake.write_text(
                "#!/usr/bin/env python3\n"
                "import os,sys,time\n"
                "mode=os.environ['FAKE_MODE']\n"
                "if mode == 'stdout':\n sys.stdout.buffer.write(b'x' * 5242880); sys.stdout.flush()\n"
                "elif mode == 'stderr':\n sys.stderr.buffer.write(b'x' * 1048576); sys.stderr.flush()\n"
                "else:\n"
                " child=os.fork()\n"
                " if child == 0:\n"
                "  open(os.environ['PID_FILE'],'w').write(str(os.getpid()))\n"
                "  time.sleep(60)\n"
                " time.sleep(60)\n",
                encoding="utf-8",
            )
            fake.chmod(0o755)
            old_path = os.environ.get("PATH", "")
            old_mode = os.environ.get("FAKE_MODE")
            old_pid = os.environ.get("PID_FILE")
            old_deadline = guard.COMPOSE_DEADLINE_SECONDS
            guard.COMPOSE_DEADLINE_SECONDS = 0.5
            os.environ["PATH"] = str(root) + os.pathsep + old_path
            os.environ["PID_FILE"] = str(pid_file)
            try:
                before = len(list(Path("/proc/self/fd").iterdir()))
                for mode in ("stdout", "stderr", "timeout"):
                    os.environ["FAKE_MODE"] = mode
                    for _ in range(4):
                        with self.assertRaises(guard.GuardError):
                            guard._run_compose(["docker", "compose", "config"], ())
                after = len(list(Path("/proc/self/fd").iterdir()))
                self.assertLessEqual(after, before + 1)
                child_pid = int(pid_file.read_text(encoding="utf-8"))
                deadline = time.monotonic() + 2
                while Path(f"/proc/{child_pid}").exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertFalse(Path(f"/proc/{child_pid}").exists())
            finally:
                guard.COMPOSE_DEADLINE_SECONDS = old_deadline
                os.environ["PATH"] = old_path
                if old_mode is None: os.environ.pop("FAKE_MODE", None)
                else: os.environ["FAKE_MODE"] = old_mode
                if old_pid is None: os.environ.pop("PID_FILE", None)
                else: os.environ["PID_FILE"] = old_pid

    def test_run_compose_inherits_only_explicit_directory_descriptor(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            retained_root = root / "retained"
            unrelated_root = root / "unrelated"
            retained_root.mkdir()
            unrelated_root.mkdir()
            retained_fd = os.open(retained_root, os.O_RDONLY | os.O_DIRECTORY)
            unrelated_fd = os.open(unrelated_root, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.set_inheritable(unrelated_fd, True)
                program = (
                    "import json,os; "
                    "print(json.dumps({name: os.readlink('/proc/self/fd/'+name) "
                    "for name in os.listdir('/proc/self/fd') if name not in {'0','1','2'} "
                    "and os.path.exists('/proc/self/fd/'+name)}))"
                )
                observed = json.loads(guard._run_compose(
                    [sys.executable, "-c", program], (retained_fd,),
                    environment={"PATH": os.defpath},
                ))
                self.assertEqual(str(retained_root), observed[str(retained_fd)])
                self.assertNotIn(str(unrelated_fd), observed)
                self.assertNotIn(str(unrelated_root), observed.values())
            finally:
                os.close(unrelated_fd)
                os.close(retained_fd)

    def test_run_compose_preserves_original_baseexception_when_budget_finish_fails(self) -> None:
        class FinishFailure(BaseException):
            pass

        class Budget:
            def start_subprocess(self, _local_limit: float) -> float:
                return 1.0

            def finish_subprocess(self) -> None:
                raise FinishFailure

        with mock.patch.object(
            guard, "_run_compose_with_deadline", side_effect=KeyboardInterrupt,
        ), self.assertRaises(KeyboardInterrupt):
            guard._run_compose(["unused"], (), operation_budget=Budget())

    def test_candidate_edit_between_preflight_and_final_render_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "local" / "demo"
            destination = root / "managed" / "demo"
            stable = root / "stable-a"
            changed = root / "stable-b"
            source.mkdir(parents=True)
            stable.mkdir()
            changed.mkdir()
            baseline = root / "private" / "binds.json"
            self.write_compose(source / "compose.yaml", f"      - {stable}:/state:ro\n")
            preflight = self.run_guard(
                "preflight", "--compose", source / "compose.yaml",
                "--source-project-directory", source,
                "--destination-project-directory", destination,
                "--baseline", baseline,
            )
            self.assertEqual(0, preflight.returncode, preflight.stderr)

            destination.mkdir(parents=True)
            candidates = {
                "changed-source-and-access": f"      - {changed}:/state:rw\n",
                "missing-bind": "      - named-data:/named\n",
                "added-bind": f"      - {stable}:/state:ro\n      - {changed}:/extra:ro\n",
            }
            for name, volumes in candidates.items():
                with self.subTest(name=name):
                    self.write_compose(destination / "compose.yaml", volumes)
                    result = self.run_guard(
                        "verify", "--compose", destination / "compose.yaml",
                        "--project-directory", destination, "--baseline", baseline,
                    )
                    self.assertNotEqual(0, result.returncode)
                    self.assertEqual("compose bind guard refused\n", result.stderr)
                    self.assertEqual("", result.stdout)


if __name__ == "__main__":
    unittest.main()
