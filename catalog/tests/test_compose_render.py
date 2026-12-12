import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from catalog.render import RenderBindings, compose_bind_guard, render_catalog_project
from catalog.tests.test_render import FIXTURE_ROOT, HOST_ID, SERVICE_ID, catalog_entry


class ComposeQualificationTests(unittest.TestCase):
    def test_local_pinned_compose_matches_vendored_model_twice(self):
        docker = shutil.which("docker")
        self.assertIsNotNone(docker)
        version = subprocess.run(
            [docker, "compose", "version", "--short"],
            capture_output=True,
            text=True,
            check=True,
            env={},
            timeout=10,
        ).stdout.strip()
        normalized_version = version.split("+", 1)[0]
        self.assertEqual("2.40.3", normalized_version)

        rendered = render_catalog_project(
            catalog_entry(), RenderBindings(SERVICE_ID, HOST_ID), FIXTURE_ROOT
        )
        expected = (FIXTURE_ROOT / "compose.rendered.json").read_bytes()
        with tempfile.TemporaryDirectory() as temporary:
            private = Path(temporary)
            private.chmod(0o700)
            project = private / "render-project"
            project.mkdir(mode=0o700)
            for item in rendered.inventory:
                path = project / item.path
                path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                path.write_bytes(item.content)
                path.chmod(0o755 if item.executable else 0o644)

            command = [
                docker,
                "compose",
                "--project-name",
                "render-project",
                "--env-file",
                os.fspath(project / "compose.fixture.env"),
                "-f",
                os.fspath(project / "compose.yaml"),
                "config",
                "--format",
                "json",
            ]
            outputs = []
            for _ in range(2):
                result = subprocess.run(
                    command,
                    cwd=project,
                    capture_output=True,
                    text=True,
                    check=True,
                    env={},
                    timeout=30,
                )
                model = json.loads(result.stdout)
                source_model = compose_bind_guard._validate_compose_source(
                    (project / "compose.yaml").read_bytes()
                )
                model = compose_bind_guard.preserve_bind_create_host_path(
                    source_model, model
                )
                outputs.append(
                    (json.dumps(model, sort_keys=True, separators=(",", ":")) + "\n").encode()
                )

        self.assertEqual(outputs[0], outputs[1])
        self.assertEqual(outputs[0], expected)


if __name__ == "__main__":
    unittest.main()
