import importlib.util
import json
import os
import stat
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[2]
INSTALLER = ROOT / "catalog/bundled/projects/audiobookshelf/install.py"


def load_installer():
    spec = importlib.util.spec_from_file_location("audiobookshelf_installer", INSTALLER)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def inspect_json(app, archives):
    mounts = [
        {"Type": "bind", "Source": str(app / "config"), "Destination": "/config", "RW": True},
        {"Type": "bind", "Source": str(app / "metadata"), "Destination": "/metadata", "RW": True},
        {"Type": "bind", "Source": str(app / "audiobooks"), "Destination": "/audiobooks", "RW": True},
        {"Type": "bind", "Source": str(app / "podcasts"), "Destination": "/podcasts", "RW": True},
        {"Type": "bind", "Source": str(archives[0]), "Destination": "/archives/audiobooks", "RW": False},
        {"Type": "bind", "Source": str(archives[1]), "Destination": "/archives/podcasts", "RW": False},
    ]
    return __import__("json").dumps([{"State": {"Status": "running", "Health": {"Status": "healthy"}}, "Mounts": mounts}])


TEST_API_KEY = "fixture." + "x" * 24


def homarr_cli(key="/private/homarr.key"):
    return ["--homarr-url", "https://homarr.example", "--homarr-board", "Home",
            "--homarr-api-key-file", key]


class HomarrFixture:
    def __init__(self, *, apps=None, items=None, authorized=True):
        self.apps = list(apps or []); self.items = list(items or [])
        self.board_id = "board-1"
        self.authorized = authorized; self.posts = []

    def __enter__(self):
        fixture = self
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args): pass
            def _send(self, status, value):
                raw = json.dumps(value).encode(); self.send_response(status)
                self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(raw)))
                self.end_headers(); self.wfile.write(raw)
            def _authorized(self):
                if fixture.authorized and self.headers.get("ApiKey") == TEST_API_KEY: return True
                self._send(401, {"error": "unauthorized"}); return False
            def do_GET(self):
                if not self._authorized(): return
                if self.path == "/api/boards": return self._send(200, [{"id": fixture.board_id, "name": "Home"}])
                if self.path == "/api/apps": return self._send(200, fixture.apps)
                if self.path.startswith("/api/trpc/board.getBoardByName?"):
                    return self._send(200, {"result": {"data": {"json": {"items": fixture.items}}}})
                self._send(404, {})
            def do_POST(self):
                if not self._authorized(): return
                length = int(self.headers.get("Content-Length", "0")); value = json.loads(self.rfile.read(length))
                fixture.posts.append((self.path, value))
                if self.path == "/api/apps":
                    app = dict(value); app["id"] = "app-1"; fixture.apps.append(app); return self._send(201, app)
                if self.path == "/api/boards/items":
                    item = {"id": "item-1", "kind": "app", "options": value["options"]}; fixture.items.append(item)
                    return self._send(201, item)
                self._send(404, {})
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever); self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        return self

    def __exit__(self, *_args):
        self.server.shutdown(); self.server.server_close(); self.thread.join()


class AudiobookshelfInstallerTests(unittest.TestCase):
    def test_fresh_install_creates_only_four_owned_directories_and_runs_compose(self):
        installer = load_installer()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            app = root / "app"; app.mkdir()
            books_archive = root / "book-archive"; books_archive.mkdir()
            podcasts_archive = root / "podcast-archive"; podcasts_archive.mkdir()
            calls = []

            def run(argv, **kwargs):
                calls.append(tuple(argv))
                if argv[-3:] == ["ps", "-q", "audiobookshelf"]:
                    return installer.Result(0, "container-id\n", "")
                if argv[:2] == ["docker", "inspect"]:
                    return installer.Result(0, inspect_json(app, [books_archive, podcasts_archive]), "")
                return installer.Result(0, "", "")

            ownership = []
            with mock.patch.object(installer.os, "geteuid", return_value=0), \
                 mock.patch.object(installer.os, "chown", side_effect=lambda path, uid, gid: ownership.append((Path(path), uid, gid))), \
                 mock.patch.object(installer, "configure_homarr", return_value={}), \
                 mock.patch.object(installer, "run_checked", side_effect=run):
                result = installer.main([
                    "--app-root", str(app),
                    "--audiobook-archive", str(books_archive),
                    "--podcast-archive", str(podcasts_archive),
                    "--url", "https://audiobooks.example.test", *homarr_cli(),
                ])

            self.assertEqual(result, 0)
            created = [app / name for name in ("config", "metadata", "audiobooks", "podcasts")]
            self.assertTrue(all(path.is_dir() for path in created))
            self.assertTrue(all(stat.S_IMODE(path.stat().st_mode) == 0o750 for path in created))
            self.assertEqual(ownership, [(path, 1000, 1000) for path in created])
            self.assertEqual(calls[2][0:4], ("docker", "compose", "-f", str(installer.COMPOSE_FILE)))
            self.assertIn("config", calls[2])

    def test_rerun_preserves_existing_data_and_does_not_change_directory_metadata(self):
        installer = load_installer()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary); app = root / "app"; app.mkdir()
            archives = [root / "book-archive", root / "podcast-archive"]
            for path in archives: path.mkdir()
            for name in installer.APP_DIRECTORIES:
                path = app / name; path.mkdir(mode=0o750)
                (path / "sentinel").write_text(name, encoding="utf-8")
            args = installer.parse_args([
                "--app-root", str(app), "--audiobook-archive", str(archives[0]),
                "--podcast-archive", str(archives[1]), "--url", "https://audiobooks.example.test", *homarr_cli(),
            ])
            result = installer.Result(0, "", "")
            def run(argv, **kwargs):
                if argv[-3:] == ["ps", "-q", "audiobookshelf"]:
                    return installer.Result(0, "same-container\n", "")
                if argv[:2] == ["docker", "inspect"]:
                    return installer.Result(0, inspect_json(app, archives), "")
                return result
            with mock.patch.object(installer, "run_checked", side_effect=run), \
                 mock.patch.object(installer, "configure_homarr", return_value={}), \
                 mock.patch.object(installer.os, "chown") as chown, \
                 mock.patch.object(installer.os, "chmod") as chmod:
                installer.install(args)
                installer.install(args)
            chown.assert_not_called(); chmod.assert_not_called()
            self.assertEqual(
                [(app / name / "sentinel").read_text(encoding="utf-8") for name in installer.APP_DIRECTORIES],
                list(installer.APP_DIRECTORIES),
            )

    def test_existing_wrong_mode_owner_and_symlink_are_refused_without_mutation(self):
        installer = load_installer()
        with tempfile.TemporaryDirectory() as temporary:
            app = Path(temporary) / "app"; app.mkdir()
            for name in installer.APP_DIRECTORIES:
                (app / name).mkdir(mode=0o750)
            sentinel = app / "config/sentinel"; sentinel.write_text("keep", encoding="utf-8")
            (app / "config").chmod(0o700)
            with self.assertRaisesRegex(installer.InstallerError, "wrong owner or mode"):
                installer.prepare_directories(app)
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "keep")
            (app / "config").chmod(0o750)
            (app / "podcasts").rmdir(); (app / "podcasts").symlink_to(app / "config", target_is_directory=True)
            with self.assertRaisesRegex(installer.InstallerError, "must not be symlinks"):
                installer.prepare_directories(app)

            original = Path.stat
            def wrong_owner(path, *args, **kwargs):
                info = original(path, *args, **kwargs)
                if path == app / "metadata":
                    values = list(info); values[4] = 123; values[5] = 456
                    return os.stat_result(values)
                return info
            with mock.patch.object(Path, "stat", autospec=True, side_effect=wrong_owner):
                with self.assertRaisesRegex(installer.InstallerError, "wrong owner or mode"):
                    installer.prepare_directories(app)

    def test_missing_archive_overlap_and_repository_paths_are_refused(self):
        installer = load_installer()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary); app = root / "app"; app.mkdir()
            archive = root / "archive"; archive.mkdir()
            base = ["--app-root", str(app), "--audiobook-archive", str(archive),
                    "--podcast-archive", str(root / "missing"), "--url", "https://a.example", *homarr_cli()]
            with self.assertRaisesRegex(installer.InstallerError, "podcast archive must already exist"):
                installer.validate_paths(installer.parse_args(base))
            nested = app / "archive"; nested.mkdir()
            overlap = base.copy(); overlap[5] = str(nested)
            with self.assertRaisesRegex(installer.InstallerError, "must not overlap"):
                installer.validate_paths(installer.parse_args(overlap))
            repository = base.copy(); repository[1] = str(installer.PROJECT_ROOT)
            other_archive = root / "other-archive"; other_archive.mkdir()
            repository[5] = str(other_archive)
            with self.assertRaisesRegex(installer.InstallerError, "outside the project repository"):
                installer.validate_paths(installer.parse_args(repository))

    def test_cli_is_closed_and_timeout_is_bounded(self):
        installer = load_installer()
        with self.assertRaises(SystemExit):
            installer.parse_args(["--project-name", "foreign"])
        with self.assertRaises(SystemExit):
            installer.parse_args([
                "--app-root", "/srv/app", "--audiobook-archive", "/srv/a",
                "--podcast-archive", "/srv/p", "--url", "https://a.example", *homarr_cli(), "--wait-timeout", "901",
            ])
        with self.assertRaises(SystemExit):
            installer.parse_args([
                "--app-root", "/srv/app", "--audiobook-archive", "/srv/a",
                "--podcast-archive", "/srv/p", "--url", "http://a.example", *homarr_cli(),
            ])

    def test_subprocess_order_is_config_then_network_then_up_then_health(self):
        installer = load_installer()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary); app = root / "app"; app.mkdir()
            archives = [root / "a", root / "p"]
            for path in archives: path.mkdir()
            args = installer.parse_args([
                "--app-root", str(app), "--audiobook-archive", str(archives[0]),
                "--podcast-archive", str(archives[1]), "--url", "https://a.example", *homarr_cli(),
            ])
            calls = []
            def run(argv, **kwargs):
                calls.append(tuple(argv))
                if argv[-3:] == ["ps", "-q", "audiobookshelf"]:
                    return installer.Result(0, "cid\n", "")
                if argv[:2] == ["docker", "inspect"]:
                    return installer.Result(0, inspect_json(app, archives), "")
                return installer.Result(1 if argv[1:3] == ["network", "inspect"] else 0, "", "")
            with mock.patch.object(installer.os, "geteuid", return_value=0), \
                 mock.patch.object(installer.os, "chown"), \
                 mock.patch.object(installer, "configure_homarr", return_value={}), \
                 mock.patch.object(installer, "run_checked", side_effect=run):
                installer.install(args)
            stages = ["config" if "config" in call else "network" if call[1:3] in (("network", "inspect"), ("network", "create"))
                      else "up" if "up" in call else "health" if "ps" in call or call[:2] == ("docker", "inspect") else "prerequisite"
                      for call in calls]
            self.assertLess(stages.index("config"), stages.index("network"))
            self.assertLess(max(i for i, stage in enumerate(stages) if stage == "network"), stages.index("up"))
            self.assertLess(stages.index("up"), stages.index("health"))

    def test_health_refuses_changed_active_mounts(self):
        installer = load_installer()
        expected = {"/" + name: (str(Path("/srv/app") / name), True) for name in installer.APP_DIRECTORIES}
        mounts = [
            {"Type": "bind", "Source": source, "Destination": destination, "RW": writable}
            for destination, (source, writable) in expected.items()
        ]
        mounts[0]["Source"] = "/srv/foreign"
        def run(argv, **kwargs):
            if "ps" in argv: return installer.Result(0, "cid\n", "")
            return installer.Result(0, __import__("json").dumps([{
                "State": {"Status": "running", "Health": {"Status": "healthy"}}, "Mounts": mounts,
            }]), "")
        with mock.patch.object(installer, "run_checked", side_effect=run):
            with self.assertRaisesRegex(installer.InstallerError, "storage does not match"):
                installer.verify_health({}, expected)

    def test_homarr_create_and_rerun_are_idempotent_with_private_receipt(self):
        installer = load_installer()
        with tempfile.TemporaryDirectory() as temporary, HomarrFixture() as homarr:
            root = Path(temporary); key = root / "homarr.key"
            key.write_text(TEST_API_KEY + "\n", encoding="utf-8"); key.chmod(0o600)
            inputs = {"url": "https://audiobooks.example", "homarr_url": homarr.url, "board": "Home"}
            with mock.patch.object(installer.os, "chown"):
                first = installer.configure_homarr(root, homarr.url, "Home", key, inputs)
                receipt = root / installer.HOMARR_RECEIPT
                receipt_identity = (receipt.stat().st_dev, receipt.stat().st_ino, receipt.stat().st_mtime_ns)
                second = installer.configure_homarr(root, homarr.url, "Home", key, inputs)
            self.assertEqual(receipt_identity, (receipt.stat().st_dev, receipt.stat().st_ino, receipt.stat().st_mtime_ns))
            self.assertEqual(first, second)
            self.assertEqual([path for path, _value in homarr.posts], ["/api/apps", "/api/boards/items"])
            homarr.board_id = "board-replaced"
            with self.assertRaisesRegex(installer.InstallerError, "receipt no longer matches"):
                installer.configure_homarr(root, homarr.url, "Home", key, inputs)
            homarr.board_id = "board-1"
            saved_apps = list(homarr.apps)
            homarr.apps.clear()
            with self.assertRaisesRegex(installer.InstallerError, "receipt app is missing"):
                installer.configure_homarr(root, homarr.url, "Home", key, inputs)
            self.assertEqual([path for path, _value in homarr.posts], ["/api/apps", "/api/boards/items"])
            homarr.apps[:] = saved_apps
            saved_items = list(homarr.items)
            homarr.items.clear()
            with self.assertRaisesRegex(installer.InstallerError, "receipt item is missing"):
                installer.configure_homarr(root, homarr.url, "Home", key, inputs)
            self.assertEqual([path for path, _value in homarr.posts], ["/api/apps", "/api/boards/items"])
            homarr.items[:] = saved_items
            with self.assertRaisesRegex(installer.InstallerError, "receipt does not match installer inputs"):
                installer.configure_homarr(root, homarr.url, "Home", key, dict(inputs, timezone="UTC"))
            receipt = root / installer.HOMARR_RECEIPT
            self.assertEqual(stat.S_IMODE(receipt.stat().st_mode), 0o640)
            self.assertNotIn(TEST_API_KEY, receipt.read_text(encoding="utf-8"))

    def test_changed_receipt_inputs_refuse_before_any_docker_command(self):
        installer = load_installer()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary); app = root / "app"; app.mkdir()
            books = root / "books"; books.mkdir(); podcasts = root / "podcasts"; podcasts.mkdir()
            inputs = {
                "appRoot": str(app), "audiobookArchive": str(books),
                "podcastArchive": str(podcasts), "url": "https://audiobooks.example",
                "timezone": "America/Chicago", "homarrUrl": "https://homarr.example",
                "board": "Home",
            }
            installer._write_receipt(app, {
                "schemaVersion": 1, "homarrUrl": "https://homarr.example",
                "boardId": "board-1", "appId": "app-1", "itemId": "item-1",
                "installerInputSha256": installer._receipt_input_digest(inputs),
            })
            args = mock.Mock(app_root=str(app), audiobook_archive=str(books),
                             podcast_archive=str(podcasts), url="https://audiobooks.example",
                             timezone="UTC", homarr_url="https://homarr.example",
                             homarr_board="Home", homarr_api_key_file="/unused", wait_timeout=180)
            with mock.patch.object(installer, "run_checked") as run:
                with self.assertRaisesRegex(installer.InstallerError, "receipt does not match installer inputs"):
                    installer.install(args)
            run.assert_not_called()

    def test_homarr_partial_retry_reuses_exact_app_and_existing_tile_without_receipt(self):
        installer = load_installer()
        app = {"id": "app-1", **installer.homarr_app_document("https://audiobooks.example")}
        item = {"id": "item-existing", "kind": "app", "options": {"appId": "app-1"}}
        with tempfile.TemporaryDirectory() as temporary, HomarrFixture(apps=[app], items=[item]) as homarr:
            root = Path(temporary); key = root / "homarr.key"
            key.write_text(TEST_API_KEY + "\n"); key.chmod(0o600)
            with mock.patch.object(installer.os, "chown"):
                receipt = installer.configure_homarr(
                    root, homarr.url, "Home", key,
                    {"url": "https://audiobooks.example", "homarr_url": homarr.url, "board": "Home"},
                )
            self.assertEqual(receipt["itemId"], "item-existing")
            self.assertEqual(homarr.posts, [])

    def test_homarr_ambiguity_mismatch_and_auth_failure_are_bounded(self):
        installer = load_installer(); expected = installer.homarr_app_document("https://audiobooks.example")
        cases = [
            ([{"id": "a", **expected}, {"id": "b", **expected}], True, "ambiguous"),
            ([{"id": "a", **expected, "href": "https://wrong.example"}], True, "does not match"),
            ([], False, "request failed"),
        ]
        for apps, authorized, message in cases:
            with self.subTest(message=message), tempfile.TemporaryDirectory() as temporary, HomarrFixture(apps=apps, authorized=authorized) as homarr:
                root = Path(temporary); key = root / "homarr.key"
                key.write_text(TEST_API_KEY + "\n"); key.chmod(0o600)
                with self.assertRaisesRegex(installer.InstallerError, message):
                    installer.configure_homarr(root, homarr.url, "Home", key, {
                        "url": "https://audiobooks.example", "homarr_url": homarr.url, "board": "Home",
                    })

    def test_homarr_key_file_and_non_loopback_http_are_refused(self):
        installer = load_installer()
        with tempfile.TemporaryDirectory() as temporary:
            key = Path(temporary) / "key"; key.write_text(TEST_API_KEY + "\n"); key.chmod(0o644)
            with self.assertRaisesRegex(installer.InstallerError, "API key file"):
                installer.read_api_key(key)
            key.chmod(0o600)
            with self.assertRaisesRegex(installer.InstallerError, "HTTPS"):
                installer.validate_homarr_url("http://homarr.example")

    def test_subprocess_output_and_failure_diagnostics_are_bounded(self):
        installer = load_installer()
        completed = mock.Mock(returncode=1, stdout="x" * (installer.MAX_OUTPUT + 1), stderr="private")
        with mock.patch.object(installer.subprocess, "run", return_value=completed):
            with self.assertRaisesRegex(installer.InstallerError, "too much output"):
                installer.run_checked(["docker", "version"])
        completed = mock.Mock(returncode=1, stdout="", stderr="private-path")
        with mock.patch.object(installer.subprocess, "run", return_value=completed):
            with self.assertRaisesRegex(installer.InstallerError, "^required command failed$") as caught:
                installer.run_checked(["docker", "version"])
        self.assertNotIn("private-path", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
