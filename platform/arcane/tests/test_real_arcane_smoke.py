"""Safety and acceptance contracts for the real Arcane smoke driver."""
from __future__ import annotations

import base64
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

DRIVER = Path(__file__).with_name("real_arcane_smoke.py")


def load_driver():
    spec = importlib.util.spec_from_file_location("real_arcane_smoke", DRIVER)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class DriverBoundaryTests(unittest.TestCase):
    def test_driver_uses_only_unified_catalog_custody_terms(self) -> None:
        source = DRIVER.read_text(encoding="utf-8").lower()
        obsolete = (
            "--manifest",
            "--arcane-local-root",
            "arcane-local",
            "wildstone-managed",
            "projects/managed",
        )
        for token in obsolete:
            with self.subTest(token=token):
                self.assertNotIn(token, source)

        self.assertNotIn("ARCANE_PROJECTS_DIRECTORIES", source)
        self.assertNotIn("root / \"local\"", source)

    def test_driver_exists_and_randomizes_every_resource(self) -> None:
        smoke = load_driver()
        first, second = smoke.Isolation.create(), smoke.Isolation.create()
        self.assertNotEqual(first.project, second.project)
        self.assertRegex(first.project, r"^wildstone-arcane-smoke-[0-9a-f]{16}$")
        self.assertEqual(first.network, first.project + "-routing")
        self.assertEqual(first.arcane_container, first.project + "-arcane")
        self.assertEqual(first.caddy_container, first.project + "-caddy")
        self.assertEqual(first.managed_container, first.project + "-managed")
        self.assertEqual(first.custom_container, first.project + "-local")

    def test_images_are_exactly_pinned_and_amd64(self) -> None:
        smoke = load_driver()
        self.assertEqual(smoke.ARCANE_IMAGE, (DRIVER.parent.parent / "image.lock").read_text(encoding="utf-8").strip())
        for image in (smoke.ARCANE_IMAGE, smoke.CADDY_IMAGE, smoke.FIXTURE_IMAGE):
            self.assertRegex(image, r"@sha256:[0-9a-f]{64}$")
        self.assertEqual(smoke.PLATFORM, "linux/amd64")

    def test_private_writer_creates_mode_0600_exclusively(self) -> None:
        smoke = load_driver()
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "secret"
            smoke.write_private(target, b"opaque")
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
            with self.assertRaises(smoke.SmokeError):
                smoke.write_private(target, b"replacement")

    def test_subprocess_streaming_bounds_timeout_and_secret_redaction(self) -> None:
        smoke = load_driver()
        secret = b"must-not-leak"
        fds_before = len(os.listdir("/proc/self/fd"))
        real_popen = subprocess.Popen
        children = []
        def tracked_popen(*args, **kwargs):
            child = real_popen(*args, **kwargs); children.append(child); return child
        with mock.patch.object(smoke.subprocess, "Popen", side_effect=tracked_popen):
            with mock.patch.object(smoke, "MAX_BODY", 4096):
                for descriptor in (1, 2):
                    with self.subTest(descriptor=descriptor), self.assertRaisesRegex(smoke.SmokeError, "^subprocess output exceeded limit$"):
                        smoke.run((os.fsdecode(sys.executable), "-c", f"import os; os.write({descriptor},b'x'*8192)"), timeout=5)
            with self.assertRaisesRegex(smoke.SmokeError, "^bounded subprocess timed out$"):
                smoke.run((os.fsdecode(sys.executable), "-c", "import time; time.sleep(30)"), timeout=0.1)
            with self.assertRaises(smoke.SmokeError) as caught:
                smoke.run_secret_stdin(
                    (os.fsdecode(sys.executable), "-c", "import sys; d=sys.stdin.buffer.read(); sys.stderr.buffer.write(d); raise SystemExit(7)"),
                    secret, timeout=5,
                )
        self.assertNotIn(secret.decode(), str(caught.exception))
        self.assertTrue(children)
        self.assertTrue(all(child.poll() is not None for child in children))
        self.assertTrue(all(child.stdout.closed and child.stderr.closed for child in children))
        self.assertLessEqual(len(os.listdir("/proc/self/fd")), fds_before + 1)

    def test_subprocess_streaming_preserves_allowed_exit_and_minimal_env(self) -> None:
        smoke = load_driver()
        code, output = smoke.run_result(
            (os.fsdecode(sys.executable), "-c", "import os,sys; print(','.join(sorted(os.environ))); sys.exit(3)"),
            timeout=5,
        )
        self.assertEqual(code, 3)
        self.assertEqual(set(output.decode().strip().split(',')), {"PATH", "HOME", "DOCKER_CONFIG", "LANG", "LC_ALL"})
        self.assertEqual(smoke.run((os.fsdecode(sys.executable), "-c", "raise SystemExit(3)"), allowed=(3,)), b"")

    def test_successful_child_cannot_leave_process_group_descendant(self) -> None:
        smoke = load_driver()
        fds_before = len(os.listdir("/proc/self/fd"))
        program = (
            "import os,time\n"
            "pid=os.fork()\n"
            "if pid:\n print(pid,flush=True); raise SystemExit(0)\n"
            "os.close(0); os.close(1); os.close(2); time.sleep(30)\n"
        )
        descendant = None
        try:
            output = smoke.run((os.fsdecode(sys.executable), "-c", program), timeout=5)
            descendant = int(output.strip())
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                try:
                    os.kill(descendant, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.02)
            else:
                self.fail("successful child left a background descendant")
            self.assertEqual(output, f"{descendant}\n".encode())
        finally:
            if descendant is not None:
                try: os.kill(descendant, 9)
                except ProcessLookupError: pass
        self.assertLessEqual(len(os.listdir("/proc/self/fd")), fds_before + 1)

    def test_websocket_upgrade_eof_fails_without_spin(self) -> None:
        smoke = load_driver()
        connection = mock.Mock()
        connection.recv.return_value = b""
        sample_nonce = "dGhlIHNhbXBsZSBu" + "b25jZQ=="
        with self.assertRaisesRegex(smoke.SmokeError, "^Arcane exec websocket closed$"):
            smoke._read_http_upgrade(connection, sample_nonce)
        self.assertEqual(connection.recv.call_count, 1)

    def test_websocket_upgrade_preserves_coalesced_frame_and_fragmentation(self) -> None:
        smoke = load_driver()
        key = "dGhlIHNhbXBsZSBu" + "b25jZQ=="
        accept = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest())
        fragments = b"\x02\x06arcane" + b"\x80\x08-exec-ok"
        connection = mock.Mock()
        connection.recv.side_effect = [
            b"HTTP/1.1 101 Switching Protocols\r\nSec-WebSocket-Accept: " + accept + b"\r\n\r\n" + fragments,
        ]
        reader = smoke._read_http_upgrade(connection, key)
        first = smoke._read_ws_frame(reader)
        second = smoke._read_ws_frame(reader)
        self.assertEqual(first, (False, 2, b"arcane"))
        self.assertEqual(second, (True, 0, b"-exec-ok"))
        self.assertEqual(connection.recv.call_count, 1)

    def test_root_validation_rejects_production_checkout_symlink_and_nonempty(self) -> None:
        smoke = load_driver()
        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory)
            fresh = parent / "fresh"
            fresh.mkdir(mode=0o700)
            smoke.validate_isolation_root(fresh)
            for path in (Path("/"), Path("/srv/wildstone"), smoke.REPO):
                with self.subTest(path=path), self.assertRaises(smoke.SmokeError):
                    smoke.validate_isolation_root(path)
            nonempty = parent / "nonempty"; nonempty.mkdir(); (nonempty / "x").write_text("x")
            with self.assertRaises(smoke.SmokeError):
                smoke.validate_isolation_root(nonempty)
            link = parent / "link"; link.symlink_to(fresh, target_is_directory=True)
            with self.assertRaises(smoke.SmokeError):
                smoke.validate_isolation_root(link)

    def test_override_is_production_shaped_and_only_caddy_is_published(self) -> None:
        smoke = load_driver()
        isolation = smoke.Isolation("wildstone-arcane-smoke-0123456789abcdef")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            smoke.prepare_layout(isolation, root)
            override = (root / "override.yaml").read_text()
        self.assertIn("127.0.0.1:0:80", override)
        arcane_section = override.split("  caddy:\n", 1)[0]
        self.assertNotIn("\n    ports:", arcane_section)
        self.assertIn(str(isolation.arcane_container), override)
        self.assertIn(str(isolation.caddy_container), override)

    def test_catalog_fixture_render_preserves_fail_closed_bind_policy(self) -> None:
        smoke = load_driver()
        from catalog.render import ValidationError, _validate_normalized_compose

        isolation = smoke.Isolation("wildstone-arcane-smoke-0123456789abcdef")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            smoke.prepare_layout(isolation, root)
            rendered_path = (
                root / "catalog" / "bundled" / "projects" /
                "catalog-fixture" / "compose.rendered.json"
            )
            model = json.loads(rendered_path.read_text(encoding="utf-8"))

        volumes = model["services"]["app"]["volumes"]
        self.assertEqual({"/state", "/www"}, {item["target"] for item in volumes})
        for volume in volumes:
            with self.subTest(target=volume["target"]):
                self.assertEqual({"create_host_path": False}, volume.get("bind"))
                for value in (None, True):
                    sabotaged = json.loads(json.dumps(model))
                    candidate = next(
                        item for item in sabotaged["services"]["app"]["volumes"]
                        if item["target"] == volume["target"]
                    )
                    if value is None:
                        candidate.pop("bind", None)
                    else:
                        candidate["bind"] = {"create_host_path": value}
                    with self.assertRaisesRegex(
                        ValidationError,
                        "^catalog bind must use exact source and target, long bind syntax, and bind.create_host_path false$",
                    ):
                        _validate_normalized_compose(
                            json.dumps(sabotaged, sort_keys=True, separators=(",", ":")).encode()
                        )

    def test_cleanup_attempts_exact_resources_after_baseexception(self) -> None:
        smoke = load_driver()
        isolation = smoke.Isolation("wildstone-arcane-smoke-fedcba9876543210")
        calls = []
        name = isolation.arcane_container; identity = "a" * 64
        current = {("container", name): (identity, isolation.project)}
        def snapshot(kind, resource_name): return current.get((kind, resource_name))
        def command(argv, **kwargs):
            calls.append(tuple(argv))
            if tuple(argv) == ("docker", "rm", "-f", identity): current.clear()
            return b""
        with tempfile.TemporaryDirectory() as parent:
            root = Path(parent) / "isolation"; root.mkdir()
            primary = KeyboardInterrupt("primary")
            with mock.patch.object(smoke, "run", side_effect=command), \
                 mock.patch.object(smoke, "docker_ids", return_value=()), \
                 mock.patch.object(smoke, "resource_snapshot", side_effect=snapshot):
                try:
                    with smoke.Cleanup(isolation, root) as cleanup:
                        cleanup.record_created("container", name)
                        raise primary
                except BaseException as caught:
                    self.assertIs(caught, primary)
                else:
                    self.fail("BaseException was swallowed")
        self.assertIn(("docker", "rm", "-f", identity), calls)
        self.assertFalse(any("prune" in call for call in calls))

    def test_cli_accepts_only_named_sabotage_modes_without_echo(self) -> None:
        smoke = load_driver()
        hostile = "--root=/srv/wildstone/secret"
        with mock.patch("sys.stdout", new_callable=io.StringIO) as output:
            self.assertEqual(smoke.main([hostile]), 2)
        self.assertNotIn(hostile, output.getvalue())
        self.assertEqual(set(smoke.SABOTAGE_FLAGS), {
            "--sabotage-divergence", "--sabotage-custody", "--sabotage-policy",
            "--sabotage-independence", "--sabotage-persistence",
        })

    def test_success_evidence_schema_is_compact_and_secret_free(self) -> None:
        smoke = load_driver()
        required = {
            "image", "route", "household_denied", "admin", "managed", "custom",
            "policy", "divergence", "persistence", "independence", "rediscovery", "cleanup",
        }
        self.assertEqual(set(smoke.EVIDENCE_KEYS), required)
        self.assertLessEqual(smoke.MAX_BODY, 1024 * 1024)

    def test_api_request_is_same_origin_bounded_and_refuses_redirects(self) -> None:
        smoke = load_driver()
        with self.assertRaisesRegex(smoke.SmokeError, "same-origin API endpoint refused"):
            smoke.api_request(12345, "GET", "https://example.invalid/api/auth/me")
        response = mock.Mock(status=302, headers={"Location": "http://evil.invalid/"})
        response.read.return_value = b""
        connection = mock.Mock()
        connection.getresponse.return_value = response
        with mock.patch.object(smoke.http.client, "HTTPConnection", return_value=connection):
            with self.assertRaisesRegex(smoke.SmokeError, "API redirect refused"):
                smoke.api_request(12345, "GET", "/api/auth/me")
        request = connection.request.call_args
        self.assertEqual(request.args[:2], ("GET", "/api/auth/me"))
        self.assertEqual(request.kwargs["headers"]["Host"], "arcane.wildstone.home.arpa")

    def test_login_contract_uses_public_openapi_endpoint_and_no_argv_secret(self) -> None:
        smoke = load_driver()
        calls = []
        def fake(port, method, path, **kwargs):
            calls.append((port, method, path, kwargs))
            if path == "/api/auth/login":
                return 401, {}, b'{"$schema":"https://arcane.wildstone.home.arpa/api/schemas/ErrorModel.json","title":"Unauthorized","status":401,"detail":"Invalid username or password"}'
            raise AssertionError(path)
        with mock.patch.object(smoke, "api_request", side_effect=fake):
            result = smoke.login(12345, "household-owner", "opaque-secret", expect_denied=True)
        self.assertTrue(result["denied"])
        self.assertEqual(calls[0][1:3], ("POST", "/api/auth/login"))
        self.assertNotIn("opaque-secret", repr(calls[0][0:3]))

    def test_exec_probe_refuses_failed_websocket_upgrade_without_leaking_session(self) -> None:
        smoke = load_driver()
        connection = mock.Mock()
        connection.recv.side_effect = [b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n"]
        with mock.patch.object(smoke.socket, "create_connection", return_value=connection):
            with self.assertRaisesRegex(smoke.SmokeError, "^Arcane exec websocket refused$") as caught:
                smoke.arcane_exec_probe(12345, {"headers": {"Cookie": "opaque-session"}}, "a" * 64)
        self.assertNotIn("opaque-session", str(caught.exception))

    def test_every_generated_resource_has_exact_randomized_owner_label(self) -> None:
        smoke = load_driver(); isolation = smoke.Isolation("wildstone-arcane-smoke-0123456789abcdef")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); smoke.prepare_layout(isolation, root)
            generated = (
                (root / "override.yaml").read_text()
                + (root / "projects/catalog-fixture/compose.yaml").read_text()
                + (root / "projects/custom-fixture/compose.yaml").read_text()
            )
        self.assertGreaterEqual(generated.count(smoke.OWNER_LABEL + ": " + isolation.project), 6)
        calls = []
        with mock.patch.object(smoke, "run", return_value=b""), mock.patch.object(
                smoke, "docker_ids", side_effect=lambda filters, kind="container": calls.append((filters, kind)) or ()):
            with tempfile.TemporaryDirectory() as parent:
                root = Path(parent) / "root"; root.mkdir(); smoke.Cleanup(isolation, root).__exit__(None, None, None)
        expected = "label=" + smoke.OWNER_LABEL + "=" + isolation.project
        self.assertTrue(any(expected in filters for filters, _ in calls))
        self.assertEqual({kind for filters, kind in calls if expected in filters}, {"container", "network", "volume"})

    def test_running_platform_is_parsed_from_docker_inspect(self) -> None:
        smoke = load_driver()
        payload = b'[{"Id":"sha256:abc","Os":"linux","Architecture":"amd64","RepoDigests":["x@sha256:abc"]}]'
        with mock.patch.object(smoke, "run", side_effect=[b"sha256:abc", payload]) as called:
            self.assertEqual(smoke.inspect_running_platform("arcane"), ("sha256:abc", "linux/amd64"))
        self.assertEqual(called.call_args.args[0][:3], ("docker", "image", "inspect"))

    def test_auth_semantics_reject_session_body_and_require_global_admin(self) -> None:
        smoke = load_driver()
        with mock.patch.object(smoke, "api_request", return_value=(401, {}, b'{"data":{"accessToken":"bad"}}')):
            with self.assertRaisesRegex(smoke.SmokeError, "household credential denial failed"):
                smoke.login(12345, "household", "secret", expect_denied=True)
        self.assertTrue(smoke.validate_admin_me({"data":{"isGlobalAdmin":True,"permissionsByEnv":{"global":["settings.read"]}}}))
        with self.assertRaises(smoke.SmokeError): smoke.validate_admin_me({"data":{"username":"admin"}})
        self.assertTrue(smoke.validate_auth_settings({"settings":[{"key":"oidcEnabled","value":"false"}]}))

    def test_household_denial_requires_exact_invalid_credentials_401(self) -> None:
        smoke = load_driver()
        exact = (401, {}, b'{"$schema":"https://arcane.wildstone.home.arpa/api/schemas/ErrorModel.json","title":"Unauthorized","status":401,"detail":"Invalid username or password"}')
        with mock.patch.object(smoke, "api_request", return_value=exact):
            self.assertEqual(smoke.login(12345, "household", "secret", expect_denied=True), {"denied": True})
        rejected = [
            (400, {}, exact[2]), (403, {}, exact[2]),
            (429, {"Retry-After":"10"}, b'{"error":"rate limited"}'),
            (500, {}, b'{"error":"Authentication failed"}'),
            (302, {"Location":"/login"}, b''),
            (401, {}, b'{"error":"invalid credentials"}'),
            (401, {}, b'{"status":401,"title":"Unauthorized","detail":"wrong"}'),
            (401, {}, b'not-json'),
            (401, {"Set-Cookie":"session=bad"}, exact[2]),
            (401, {"Authorization":"Bearer bad"}, exact[2]),
            (401, {"X-Session-Token":"bad"}, exact[2]),
            (401, {}, b'{"error":"Invalid username or password","token":"bad"}'),
        ]
        for response in rejected:
            with self.subTest(response=response), mock.patch.object(smoke, "api_request", return_value=response):
                with self.assertRaises(smoke.SmokeError):
                    smoke.login(12345, "household", "secret", expect_denied=True)

    def test_managed_semantics_require_absence_and_exact_api_sentinels(self) -> None:
        smoke = load_driver()
        self.assertTrue(smoke.validate_capability_outputs(
            b'{"Processes":[{"CMD":"managed-sentinel"}]}', b'managed-log-sentinel',
            {"data":[{"name":"exact-network"}]}, {"data":[{"name":"exact-volume"}]},
            "managed-sentinel", "managed-log-sentinel", "exact-network", "exact-volume"))
        with self.assertRaises(smoke.SmokeError):
            smoke.validate_capability_outputs(b'{}', b'', {"data":[]}, {"data":[]}, "p", "l", "n", "v")

    def test_fixture_http_parser_requires_exact_deterministic_body(self) -> None:
        smoke = load_driver()
        response = b"HTTP/1.1 200 OK\r\nContent-Length: 10\r\n\r\ncustom-v2\n"
        with mock.patch.object(smoke, "fixture_body", return_value=b"custom-v2\n"):
            smoke.assert_fixture_response(12345, smoke.CUSTOM_HOST, "custom-v2\n")
        with mock.patch.object(smoke, "fixture_body", return_value=b"custom-v2\n"):
            with self.assertRaises(smoke.SmokeError): smoke.assert_fixture_response(12345, smoke.CUSTOM_HOST, "custom-v1\n")

    def test_ownership_requires_exact_exit_path_and_status(self) -> None:
        smoke = load_driver()
        report = {"result":"modified","projects":[{"name":"catalog-fixture","state":"dirty","changes":[{"path":"projects/catalog-fixture/compose.yaml","status":" M"}]}]}
        with mock.patch.object(smoke, "run_result", return_value=(1, json.dumps(report).encode())):
            self.assertEqual(smoke.ownership_status(Path("/safe"))["result"], "modified")
        with mock.patch.object(smoke, "run_result", return_value=(0, json.dumps(report).encode())):
            with self.assertRaises(smoke.SmokeError): smoke.ownership_status(Path("/safe"))

    def test_initial_custody_requires_managed_and_custom_records(self) -> None:
        smoke = load_driver()
        host = "host_0123456789abcdef0123456789abcdef"
        managed = {"catalog":{"id":"catalog-fixture","version":"1","digest":"c" * 64},
                   "changes":[],"designated_host":host,"desired_configuration_sha256":"a" * 64,
                   "name":"catalog-fixture","observed_sha256":"a" * 64,"ownership":"catalog-project",
                   "relative_path":"projects/catalog-fixture","state":"managed"}
        custom = {"catalog":None,"changes":[],"designated_host":host,
                  "desired_configuration_sha256":"b" * 64,"name":"custom-fixture",
                  "observed_sha256":"b" * 64,"ownership":"custom-project",
                  "relative_path":"projects/custom-fixture","state":"custom"}
        report = {"projects":[custom, managed],"result":"clean","schema_version":1}
        self.assertEqual(smoke.validate_initial_custody(0, report), (custom, managed))
        for mutation in (
            lambda rows: rows.pop(0),
            lambda rows: rows[0].update(ownership="catalog-project"),
            lambda rows: rows[0].update(relative_path="projects/other"),
            lambda rows: rows[0].update(desired_configuration_sha256="c" * 64),
            lambda rows: rows[0].update(state="dirty", changes=[{"path":"x","status":" M"}]),
            lambda rows: rows[1].update(state="modified"),
        ):
            broken = json.loads(json.dumps(report)); mutation(broken["projects"])
            with self.assertRaisesRegex(smoke.SmokeError, "custom project ownership reporter assertion failed"):
                smoke.validate_initial_custody(0, broken)

    def test_rediscovery_requires_two_running_runtime_services(self) -> None:
        smoke = load_driver()
        details = {"data":{"runtimeServices":[{"name":"app","containerId":"a","status":"running"}]}}
        self.assertTrue(smoke.validate_runtime_rediscovery(details, details))
        with self.assertRaises(smoke.SmokeError): smoke.validate_runtime_rediscovery(details, {"data":{"runtimeServices":[]}})

    def test_independence_sabotage_introduces_dependency_without_stopping_app(self) -> None:
        smoke = load_driver(); isolation = smoke.Isolation("wildstone-arcane-smoke-0123456789abcdef")
        project = Path("/tmp/smoke/projects/catalog-fixture")
        normal = smoke._fixture_compose(isolation.managed_container, "sentinel", project, isolation)
        coupled = smoke._fixture_compose(isolation.managed_container, "sentinel", project, isolation, coupled=True)
        self.assertNotIn(isolation.arcane_container, normal)
        self.assertIn(isolation.arcane_container, coupled)
        source = DRIVER.read_text()
        self.assertNotIn('if sabotage == "independence":\n            run(("docker", "stop"', source)

    def test_only_caddy_publishes_and_fixture_routes_use_caddy_hosts(self) -> None:
        smoke = load_driver(); isolation = smoke.Isolation("wildstone-arcane-smoke-0123456789abcdef")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); smoke.prepare_layout(isolation, root)
            managed = (root / "projects/catalog-fixture/compose.yaml").read_text()
            custom = (root / "projects/custom-fixture/compose.yaml").read_text()
            override = (root / "override.yaml").read_text()
            smoke.run(("docker", "compose", "-f", str(root / "projects/catalog-fixture/compose.yaml"), "config"), timeout=30)
            smoke.run(("docker", "compose", "-f", str(root / "projects/custom-fixture/compose.yaml"), "config"), timeout=30)
            smoke.run(("docker", "compose", "--env-file", str(root / "compose.env"), "-f", str(smoke.COMPOSE),
                       "-f", str(root / "override.yaml"), "config"), timeout=30)
        smoke.validate_publication_contract(override, managed, custom)
        self.assertNotIn("ports:", managed)
        self.assertNotIn("ports:", custom)
        self.assertEqual(override.count("ports:"), 1)
        self.assertIn(smoke.MANAGED_HOST, (root / "caddy" / "Caddyfile").read_text() if root.exists() else smoke.caddy_config(isolation))
        connection = mock.Mock(); response = mock.Mock(status=200); response.read.return_value = b"managed-v1\n"
        connection.getresponse.return_value = response
        with mock.patch.object(smoke.http.client, "HTTPConnection", return_value=connection):
            self.assertEqual(smoke.fixture_body(12345, smoke.MANAGED_HOST), b"managed-v1\n")
        self.assertEqual(connection.request.call_args.kwargs["headers"]["Host"], smoke.MANAGED_HOST)

    def test_cleanup_reports_unexpected_same_label_without_deleting_it(self) -> None:
        smoke = load_driver(); isolation = smoke.Isolation("wildstone-arcane-smoke-fedcba9876543210")
        unexpected = "unexpected-owned-id"; calls = []
        def ids(filters, kind="container"):
            if filters == ("label=" + smoke.OWNER_LABEL + "=" + isolation.project,):
                return (unexpected,) if kind == "container" else ()
            return ()
        def snapshot(kind, name):
            return (unexpected, isolation.project) if (kind, name) == ("container", unexpected) else None
        with tempfile.TemporaryDirectory() as parent:
            root = Path(parent) / "root"; root.mkdir()
            with mock.patch.object(smoke, "docker_ids", side_effect=ids), mock.patch.object(
                    smoke, "run", side_effect=lambda argv, **kwargs: calls.append(tuple(argv)) or b""), mock.patch.object(
                    smoke, "resource_snapshot", side_effect=snapshot):
                with self.assertRaisesRegex(smoke.SmokeError, "unexpected labeled resource"):
                    smoke.Cleanup(isolation, root).__exit__(None, None, None)
        self.assertFalse(any(unexpected in call for call in calls))

    def test_cleanup_allows_bounded_force_recreate_retirement(self) -> None:
        smoke = load_driver(); isolation = smoke.Isolation("wildstone-arcane-smoke-fedcba9876543210")
        retired = "retired-recorded-id"; inventories = iter([(retired,), ()])
        def ids(filters, kind="container"):
            if kind == "container" and filters == ("label=" + smoke.OWNER_LABEL + "=" + isolation.project,):
                return next(inventories, ())
            return ()
        snapshots = iter([(retired, isolation.project), None, None])
        def snapshot(kind, name):
            return next(snapshots, None) if (kind, name) == ("container", retired) else None
        with tempfile.TemporaryDirectory() as parent:
            root = Path(parent) / "root"; root.mkdir()
            with mock.patch.object(smoke, "docker_ids", side_effect=ids), \
                 mock.patch.object(smoke, "resource_snapshot", side_effect=snapshot), \
                 mock.patch.object(smoke.time, "sleep"):
                cleanup = smoke.Cleanup(isolation, root)
                cleanup.retired.add(retired)
                cleanup.__exit__(None, None, None)

    def test_cleanup_refuses_unrecorded_same_name_resources_for_every_kind(self) -> None:
        smoke = load_driver(); isolation = smoke.Isolation("wildstone-arcane-smoke-fedcba9876543210")
        names = {
            "container": isolation.arcane_container,
            "network": isolation.network,
            "volume": isolation.project + "-managed-state",
        }
        for collision_kind, collision_name in names.items():
            calls = []
            def snapshot(kind, name):
                if (kind, name) == (collision_kind, collision_name):
                    return ("foreign-immutable-id", "foreign-owner")
                return None
            with self.subTest(kind=collision_kind), tempfile.TemporaryDirectory() as parent:
                root = Path(parent) / "root"; root.mkdir()
                with mock.patch.object(smoke, "resource_snapshot", side_effect=snapshot), \
                     mock.patch.object(smoke, "docker_ids", return_value=()), \
                     mock.patch.object(smoke, "run", side_effect=lambda argv, **kwargs: calls.append(tuple(argv)) or b""):
                    with self.assertRaisesRegex(smoke.SmokeError, "isolated cleanup verification failed"):
                        smoke.Cleanup(isolation, root).__exit__(None, None, None)
            self.assertFalse(any(collision_name in call for call in calls))

    def test_failed_create_requests_capture_partial_owned_resources(self) -> None:
        smoke = load_driver(); isolation = smoke.Isolation("wildstone-arcane-smoke-fedcba9876543210")
        owner = isolation.project
        scenarios = [
            [("container", isolation.arcane_container)],
            [("container", isolation.managed_container),
             ("network", isolation.managed_container + "-network"),
             ("volume", owner + "-managed-state")],
        ]
        for resources in scenarios:
            current = {}; calls = []
            def snapshot(kind, name): return current.get((kind, name))
            def operation():
                for index, resource in enumerate(resources):
                    current[resource] = (f"created-{index}", owner)
                raise smoke.SmokeError("creation request failed")
            def command(argv, **kwargs):
                calls.append(tuple(argv))
                target = argv[-1]
                for resource, value in list(current.items()):
                    if target in {resource[1], value[0]}: current.pop(resource)
                return b""
            with self.subTest(resources=resources), tempfile.TemporaryDirectory() as parent:
                root = Path(parent) / "root"; root.mkdir()
                cleanup = smoke.Cleanup(isolation, root)
                with mock.patch.object(smoke, "resource_snapshot", side_effect=snapshot), \
                     mock.patch.object(smoke, "docker_ids", return_value=()), \
                     mock.patch.object(smoke, "run", side_effect=command), \
                     mock.patch.object(smoke, "_stamp_volume"):
                    with self.assertRaisesRegex(smoke.SmokeError, "creation request failed"):
                        smoke.create_with_capture(cleanup, resources, operation, timeout=0.1)
                    self.assertEqual(set(cleanup.owned), set(resources))
                    cleanup.__exit__(None, None, None)
            self.assertTrue(calls)

    def test_real_failed_create_captures_and_removes_all_resource_kinds(self) -> None:
        smoke = load_driver(); isolation = smoke.Isolation.create(); owner = isolation.project
        resources = [("container", isolation.managed_container),
                     ("network", isolation.managed_container + "-network"),
                     ("volume", owner + "-managed-state")]
        with tempfile.TemporaryDirectory() as parent:
            root = Path(parent) / "root"; root.mkdir(mode=0o700)
            cleanup = smoke.Cleanup(isolation, root)
            def partial_api_deploy():
                smoke.run(("docker", "create", "--name", resources[0][1], "--label", smoke.OWNER_LABEL + "=" + owner,
                           smoke.FIXTURE_IMAGE, "sh", "-c", "exit 1"), timeout=60)
                smoke.run(("docker", "network", "create", "--label", smoke.OWNER_LABEL + "=" + owner,
                           resources[1][1]), timeout=30)
                smoke.run(("docker", "volume", "create", "--label", smoke.OWNER_LABEL + "=" + owner,
                           resources[2][1]), timeout=30)
            try:
                with self.assertRaisesRegex(smoke.SmokeError, "fixture health failed"):
                    try:
                        smoke.create_with_capture(cleanup, resources, partial_api_deploy, timeout=2)
                        self.assertEqual(set(cleanup.owned), set(resources))
                        raise smoke.SmokeError("fixture health failed")
                    except smoke.SmokeError as error:
                        cleanup.__exit__(type(error), error, error.__traceback__)
                        raise
                self.assertTrue(all(smoke.resource_snapshot(*resource) is None for resource in resources))
            finally:
                for kind, name in resources:
                    if smoke.resource_snapshot(kind, name) is not None:
                        command = ("docker", "rm", "-f", name) if kind == "container" else ("docker", kind, "rm", name)
                        smoke.run(command, timeout=30, allowed=(0, 1), capture=False)

    def test_cleanup_refreshes_owned_recreation_identity_before_removal(self) -> None:
        smoke = load_driver(); isolation = smoke.Isolation("wildstone-arcane-smoke-fedcba9876543210")
        name = isolation.arcane_container
        owner = isolation.project
        current = {("container", name): ("first-id", owner)}
        calls = []
        def snapshot(kind, resource_name):
            return current.get((kind, resource_name))
        def command(argv, **kwargs):
            calls.append(tuple(argv))
            if tuple(argv[:3]) == ("docker", "rm", "-f") and argv[-1] == "second-id":
                current.pop(("container", name), None)
            return b""
        with tempfile.TemporaryDirectory() as parent:
            root = Path(parent) / "root"; root.mkdir()
            cleanup = smoke.Cleanup(isolation, root)
            with mock.patch.object(smoke, "resource_snapshot", side_effect=snapshot), \
                 mock.patch.object(smoke, "docker_ids", return_value=()), \
                 mock.patch.object(smoke, "run", side_effect=command):
                cleanup.record_created("container", name)
                current[("container", name)] = ("second-id", owner)
                cleanup.refresh_owned("container", name)
                cleanup.__exit__(None, None, None)
        self.assertIn(("docker", "rm", "-f", "second-id"), calls)
        self.assertFalse(any("first-id" in call for call in calls))

    def test_resource_snapshot_treats_only_empty_exit_one_as_absent(self) -> None:
        smoke = load_driver()
        with mock.patch.object(smoke, "_stream_process", return_value=(1, b"\n")):
            self.assertIsNone(smoke.resource_snapshot("container", "missing"))
        with mock.patch.object(smoke, "_stream_process", return_value=(1, b"unexpected")):
            with self.assertRaisesRegex(smoke.SmokeError, "Docker resource identity failed"):
                smoke.resource_snapshot("container", "failed")

    def test_volume_identity_uses_per_instance_marker_not_reusable_metadata(self) -> None:
        smoke = load_driver()
        metadata = b'{"created":"same-second","mountpoint":"/same/path","labels":{"wildstone.arcane.smoke":"owner"}}\n'
        with mock.patch.object(smoke, "_stream_process", return_value=(0, metadata)), \
             mock.patch.object(smoke, "_volume_marker_hash", side_effect=["a" * 64, "b" * 64]):
            first = smoke.resource_snapshot("volume", "same-name")
            second = smoke.resource_snapshot("volume", "same-name")
        self.assertNotEqual(first[0], second[0])

    def test_cleanup_real_same_label_probe_is_reported_and_left_untouched(self) -> None:
        smoke = load_driver(); isolation = smoke.Isolation.create()
        probe = isolation.project + "-unexpected-probe"
        smoke.run(("docker", "network", "create", "--label", smoke.OWNER_LABEL + "=" + isolation.project, probe), timeout=30)
        try:
            with tempfile.TemporaryDirectory() as parent:
                root = Path(parent) / "root"; root.mkdir(mode=0o700)
                with self.assertRaisesRegex(smoke.SmokeError, "unexpected labeled resource"):
                    smoke.Cleanup(isolation, root).__exit__(None, None, None)
            self.assertTrue(smoke.docker_ids(("name=^" + probe + "$",), "network"))
        finally:
            smoke.run(("docker", "network", "rm", probe), timeout=30, allowed=(0, 1))

    def test_cleanup_real_same_name_foreign_resources_are_left_untouched(self) -> None:
        smoke = load_driver()
        cases = ("container", "network", "volume")
        for kind in cases:
            isolation = smoke.Isolation.create()
            name = {"container": isolation.arcane_container, "network": isolation.network,
                    "volume": isolation.project + "-managed-state"}[kind]
            if kind == "container":
                create = ("docker", "run", "-d", "--name", name, smoke.FIXTURE_IMAGE, "sleep", "60")
                remove = ("docker", "rm", "-f", name)
            else:
                create = ("docker", kind, "create", name)
                remove = ("docker", kind, "rm", name)
            smoke.run(create, timeout=60)
            before = smoke.resource_snapshot(kind, name)
            try:
                with self.subTest(kind=kind), tempfile.TemporaryDirectory() as parent:
                    root = Path(parent) / "root"; root.mkdir(mode=0o700)
                    with self.assertRaisesRegex(smoke.SmokeError, "isolated cleanup verification failed"):
                        smoke.Cleanup(isolation, root).__exit__(None, None, None)
                    self.assertEqual(smoke.resource_snapshot(kind, name), before)
            finally:
                smoke.run(remove, timeout=30, allowed=(0, 1), capture=False)

    def test_login_readiness_retries_only_structural_not_ready_responses(self) -> None:
        smoke = load_driver()
        delayed = [(429, {}, b'{"error":"rate limited"}'),
                   (503, {}, b'{"status":503,"title":"Service Unavailable"}'),
                   (200, {}, b'{"data":{"accessToken":"opaque"}}')]
        with mock.patch.object(smoke, "api_request", side_effect=delayed) as called, mock.patch.object(smoke.time, "sleep"):
            self.assertIn("headers", smoke.login_ready(12345, "admin", "secret", timeout=5))
        self.assertEqual(called.call_count, 3)
        with mock.patch.object(smoke, "api_request", return_value=(403, {}, b'{"status":403,"title":"Forbidden"}')) as called:
            with self.assertRaisesRegex(smoke.SmokeError, "local administrator login failed"):
                smoke.login_ready(12345, "admin", "wrong", timeout=5)
        self.assertEqual(called.call_count, 1)

    def test_caddy_uses_exact_production_arcane_alias(self) -> None:
        smoke = load_driver(); isolation = smoke.Isolation("wildstone-arcane-smoke-0123456789abcdef")
        config = smoke.caddy_config(isolation)
        self.assertIn("reverse_proxy wildstone-arcane:3552", config)
        self.assertNotIn(isolation.arcane_container + ":3552", config)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); smoke.prepare_layout(isolation, root)
            rendered = smoke.run(("docker", "compose", "--env-file", str(root / "compose.env"), "-f", str(smoke.COMPOSE),
                                  "-f", str(root / "override.yaml"), "config"), timeout=30).decode()
        self.assertIn("wildstone-arcane", rendered)

    def test_household_gate_precedes_admin_authentication(self) -> None:
        smoke = load_driver(); order = []
        with mock.patch.object(smoke, "pre_login_gate", side_effect=lambda *a: order.append("household") or {"denied":True}), \
             mock.patch.object(smoke, "login_ready", side_effect=lambda *a, **k: order.append("admin") or {"headers":{}}):
            smoke.authenticate_with_gate(12345, mock.Mock(), Path("/safe"), "admin", "secret")
        self.assertEqual(order, ["household", "admin"])


if __name__ == "__main__":
    unittest.main()
