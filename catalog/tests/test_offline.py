import os
import subprocess
import unittest
import urllib.request
from pathlib import Path
from unittest.mock import patch

from catalog.render import RenderBindings, render_catalog_project
from catalog.tests.test_render import (
    FIXTURE_ROOT,
    HOST_ID,
    SERVICE_ID,
    catalog_entry,
    source_inventory,
)


class OfflineRenderTests(unittest.TestCase):
    def test_default_filesystem_loader_is_offline_and_ambient_independent(self):
        entry = catalog_entry()
        denied = AssertionError("network or subprocess access attempted")
        previous_cwd = Path.cwd()
        previous_umask = os.umask(0o077)
        try:
            with (
                patch("socket.socket", side_effect=denied),
                patch.object(urllib.request, "urlopen", side_effect=denied),
                patch.object(subprocess, "run", side_effect=denied),
                patch.object(subprocess, "Popen", side_effect=denied),
                patch.dict(os.environ, {}, clear=True),
            ):
                os.environ.update({"LC_ALL": "hostile-locale", "TZ": "hostile-zone"})
                os.chdir("/")
                first = render_catalog_project(
                    entry, RenderBindings(SERVICE_ID, HOST_ID), FIXTURE_ROOT
                )
                os.environ.update({"LC_ALL": "other-locale", "TZ": "other-zone"})
                os.umask(0o022)
                os.chdir(FIXTURE_ROOT)
                second = render_catalog_project(
                    entry, RenderBindings(SERVICE_ID, HOST_ID), FIXTURE_ROOT
                )
        finally:
            os.chdir(previous_cwd)
            os.umask(previous_umask)

        self.assertEqual(first, second)

    def test_injected_vendored_inventory_renders_with_network_and_ambient_inputs_denied(self):
        entry = catalog_entry()
        vendored = source_inventory()
        loader_calls = []

        def injected_loader(root, selected):
            loader_calls.append((root, selected))
            return reversed(vendored)

        denied = AssertionError("network or subprocess access attempted")
        previous_cwd = Path.cwd()
        previous_umask = os.umask(0o077)
        try:
            with (
                patch("socket.socket", side_effect=denied),
                patch.object(urllib.request, "urlopen", side_effect=denied),
                patch.object(subprocess, "run", side_effect=denied),
                patch.object(subprocess, "Popen", side_effect=denied),
                patch.dict(os.environ, {"LC_ALL": "hostile-locale", "TZ": "hostile-zone"}, clear=True),
            ):
                os.chdir("/")
                first = render_catalog_project(
                    entry,
                    RenderBindings(SERVICE_ID, HOST_ID),
                    FIXTURE_ROOT,
                    source_loader=injected_loader,
                )
                os.umask(0o022)
                os.chdir(FIXTURE_ROOT)
                second = render_catalog_project(
                    entry,
                    RenderBindings(SERVICE_ID, HOST_ID),
                    FIXTURE_ROOT,
                    source_loader=injected_loader,
                )
        finally:
            os.chdir(previous_cwd)
            os.umask(previous_umask)

        self.assertEqual(first, second)
        self.assertEqual(len(loader_calls), 2)
        self.assertTrue(all(root == FIXTURE_ROOT for root, _entry in loader_calls))
        self.assertTrue(all(selected == entry for _root, selected in loader_calls))


if __name__ == "__main__":
    unittest.main()
