"""Driver contract tests for the isolated real identity smoke."""

from __future__ import annotations

import base64
import importlib.util
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest
from unittest import mock
import json


DRIVER = Path(__file__).with_name("real_identity_smoke.py")
spec = importlib.util.spec_from_file_location("real_identity_smoke", DRIVER)
smoke = importlib.util.module_from_spec(spec)
assert spec.loader is not None
spec.loader.exec_module(smoke)


class DigestTerminalExitTests(unittest.TestCase):
    def exercise_child(self, *, eof=False, hang=False, exit_code=0, transcript=None,
                       prompt=True, echo_secret=False):
        """Own a Python PTY child; Docker create/remove are recording fakes only.

        The child closes its terminal while still alive, then waits on a pipe.
        Only wait() releases it, making EOF-before-exit deterministic.
        """
        import errno
        import sys
        isolation = smoke.Isolation("wildstone-identity-smoke-0123456789abcdef")
        secret = "REPLACED-" + os.urandom(12).hex()
        digest = b"$argon2id$v=19$m=8,t=1,p=1$fixture$fixture"
        payload = digest if transcript is None else transcript
        gate_read, gate_write = os.pipe()
        real_popen, real_read = subprocess.Popen, os.read
        clock = [0.0]
        children, waits, calls, terminal_errors = [], [], [], []
        script = '''import os, sys, termios
attrs = termios.tcgetattr(0)
attrs[3] &= ~termios.ECHO
termios.tcsetattr(0, termios.TCSANOW, attrs)
if sys.argv[4] == "True":
    os.write(1, b"Password: ")
    password = sys.stdin.readline()
    if sys.argv[5] == "True": os.write(1, password.encode())
os.write(1, bytes.fromhex(sys.argv[2]) + b"\\n")
for fd in (0, 1, 2): os.close(fd)
os.read(int(sys.argv[1]), 1)
os._exit(int(sys.argv[3]))
'''

        def spawn(argv, **kwargs):
            self.assertEqual(argv, ["docker", "start", "-ai", isolation.digest_container])
            self.assertNotIn(secret, repr((argv, kwargs["env"])))
            child = real_popen([sys.executable, "-I", "-c", script, str(gate_read),
                                payload.hex(), str(exit_code), str(prompt), str(echo_secret)],
                               pass_fds=(gate_read,), **kwargs)
            children.append(child)
            original_wait = child.wait

            def wait(timeout=None):
                waits.append(timeout)
                if not hang and child.poll() is None:
                    os.write(gate_write, b"x")
                return original_wait(timeout=timeout)

            child.wait = wait
            return child

        def read(fd, size):
            try:
                return real_read(fd, size)
            except OSError as error:
                if error.errno != errno.EIO:
                    raise
                self.assertIsNone(children[0].poll())
                terminal_errors.append(error.errno)
                clock[0] = 179.9
                if eof:
                    return b""
                raise

        try:
            with mock.patch.object(smoke, "run", side_effect=lambda argv, **kw: calls.append(tuple(argv)) or b""), \
                 mock.patch.object(smoke.subprocess, "Popen", side_effect=spawn), \
                 mock.patch.object(smoke.os, "read", side_effect=read), \
                 mock.patch.object(smoke.time, "monotonic", side_effect=lambda: clock[0]):
                if hang:
                    with self.assertRaisesRegex(smoke.SmokeError, "^client digest generation timed out$") as caught:
                        smoke.generate_client_digest(secret, isolation)
                    self.assertNotIn(secret, str(caught.exception))
                    self.assertLess(children[0].returncode, 0)
                elif exit_code or transcript is not None or not prompt or echo_secret:
                    with self.assertRaisesRegex(smoke.SmokeError, "^client digest generation failed$"):
                        smoke.generate_client_digest(secret, isolation)
                else:
                    self.assertEqual(smoke.generate_client_digest(secret, isolation), digest + b"\n")
            self.assertEqual(terminal_errors, [errno.EIO])
            self.assertAlmostEqual(waits[0], 0.1)
            self.assertIsNotNone(children[0].poll())
            self.assertEqual(calls[-1], ("docker", "rm", "-f", isolation.digest_container))
        finally:
            for child in children:
                if child.poll() is None:
                    child.kill()
                child.wait(timeout=5)
            os.close(gate_read)
            os.close(gate_write)

    def test_non_eio_terminal_read_error_is_redacted_failure_not_eof(self):
        import errno
        isolation = smoke.Isolation("wildstone-identity-smoke-0123456789abcdef")
        process = mock.Mock(returncode=None)
        process.poll.return_value = None
        calls = []
        with mock.patch.object(smoke, "run", side_effect=lambda argv, **kw: calls.append(tuple(argv)) or b""), \
             mock.patch.object(smoke.subprocess, "Popen", return_value=process), \
             mock.patch.object(smoke.select, "select", return_value=([1], [], [])), \
             mock.patch.object(smoke.os, "read", side_effect=OSError(errno.EBADF, "REPLACED-private-detail")):
            with self.assertRaisesRegex(smoke.SmokeError, "^client digest terminal read failed$"):
                smoke.generate_client_digest("REPLACED-private-input", isolation)
        process.kill.assert_called_once()
        process.wait.assert_called_once_with(timeout=5)
        self.assertEqual(calls[-1], ("docker", "rm", "-f", isolation.digest_container))

    def test_eio_before_successful_exit_waits_only_remaining_deadline(self):
        self.exercise_child()

    def test_eof_before_successful_exit_waits_only_remaining_deadline(self):
        self.exercise_child(eof=True)

    def test_terminal_close_without_exit_expires_kills_reaps_and_removes_helper(self):
        self.exercise_child(hang=True)

    def test_terminal_close_then_nonzero_exit_is_failure_not_timeout(self):
        self.exercise_child(exit_code=7)

    def test_terminal_close_then_success_without_digest_is_failure(self):
        self.exercise_child(transcript=b"no digest")

    def test_terminal_close_then_success_without_password_prompt_is_failure(self):
        self.exercise_child(prompt=False)

    def test_terminal_close_then_success_with_password_in_output_is_failure(self):
        self.exercise_child(echo_secret=True)


class IsolationTests(unittest.TestCase):
    def test_identity_names_are_randomized_and_conservative(self) -> None:
        first = smoke.Isolation.create()
        second = smoke.Isolation.create()
        self.assertNotEqual(first.project, second.project)
        self.assertRegex(first.project, r"^wildstone-identity-smoke-[0-9a-f]{16}$")
        self.assertEqual(first.network, first.project + "-routing")
        self.assertEqual(first.identity_network, first.project + "_identity")
        self.assertEqual(first.lldap_container, first.project + "-lldap")
        self.assertEqual(first.authelia_container, first.project + "-authelia")
        self.assertEqual(first.caddy_container, first.project + "-caddy")
        self.assertEqual(first.browser_container, first.project + "-browser")
        self.assertEqual(first.digest_container, first.project + "-digest")
        self.assertEqual(first.cleanup_container, first.project + "-cleanup")

    def test_digest_timeout_removes_exact_named_helper_and_redacts_secret(self) -> None:
        isolation = smoke.Isolation("wildstone-identity-smoke-0123456789abcdef")
        secret = "digest-secret-must-not-leak"
        process = mock.Mock(returncode=None)
        process.poll.return_value = None
        calls = []

        def fake_run(argv, **kwargs):
            calls.append(tuple(argv))
            return b""

        with mock.patch.object(smoke, "run", side_effect=fake_run), \
             mock.patch.object(smoke.subprocess, "Popen", return_value=process) as popen, \
             mock.patch.object(smoke.time, "monotonic", side_effect=[0, 181, 181]):
            with self.assertRaisesRegex(smoke.SmokeError, "^client digest generation timed out$") as caught:
                smoke.generate_client_digest(secret, isolation)

        self.assertNotIn(secret, str(caught.exception))
        self.assertIn(("docker", "rm", "-f", isolation.digest_container), calls)
        create = calls[0]
        self.assertEqual(create[:4], ("docker", "create", "--name", isolation.digest_container))
        self.assertNotIn(secret, create)
        self.assertEqual(tuple(popen.call_args.args[0]), ("docker", "start", "-ai", isolation.digest_container))
        self.assertNotIn(secret, popen.call_args.args[0])
        self.assertFalse(any(call[:3] in {("docker", "container", "prune"), ("docker", "rm", "-f")} and call[-1] != isolation.digest_container for call in calls))

    def test_digest_failure_removes_exact_named_helper(self) -> None:
        isolation = smoke.Isolation("wildstone-identity-smoke-fedcba9876543210")
        process = mock.Mock(returncode=1)
        process.poll.return_value = 1
        calls = []
        with mock.patch.object(smoke, "run", side_effect=lambda argv, **kwargs: calls.append(tuple(argv)) or b""), \
             mock.patch.object(smoke.subprocess, "Popen", return_value=process), \
             mock.patch.object(smoke.select, "select", return_value=([], [], [])), \
             mock.patch.object(smoke.time, "monotonic", side_effect=[0, 1]):
            with self.assertRaisesRegex(smoke.SmokeError, "^client digest generation failed$"):
                smoke.generate_client_digest("opaque", isolation)
        self.assertEqual(calls[-1], ("docker", "rm", "-f", isolation.digest_container))

    def test_forced_digest_failure_uses_exact_named_pinned_helper(self) -> None:
        isolation = smoke.Isolation("wildstone-identity-smoke-5555555555555555")
        process = mock.Mock(returncode=1)
        process.poll.return_value = 1
        calls = []
        with mock.patch.object(smoke, "run", side_effect=lambda argv, **kwargs: calls.append(tuple(argv)) or b""), \
             mock.patch.object(smoke.subprocess, "Popen", return_value=process), \
             mock.patch.object(smoke.select, "select", return_value=([], [], [])), \
             mock.patch.object(smoke.time, "monotonic", side_effect=[0, 1]):
            with self.assertRaisesRegex(smoke.SmokeError, "^client digest generation failed$"):
                smoke.generate_client_digest("opaque", isolation, force_failure=True)
        self.assertIn("/bin/false", calls[0])
        self.assertEqual(calls[-1], ("docker", "rm", "-f", isolation.digest_container))

    def test_digest_timeout_preserves_redacted_primary_when_exact_remove_fails(self) -> None:
        isolation = smoke.Isolation("wildstone-identity-smoke-4444444444444444")
        process = mock.Mock(returncode=None)
        process.poll.return_value = None

        def fake_run(argv, **kwargs):
            if tuple(argv) == ("docker", "rm", "-f", isolation.digest_container):
                raise smoke.SmokeError("bounded subprocess failed")
            return b""

        with mock.patch.object(smoke, "run", side_effect=fake_run), \
             mock.patch.object(smoke.subprocess, "Popen", return_value=process), \
             mock.patch.object(smoke.time, "monotonic", side_effect=[0, 181, 181]):
            with self.assertRaisesRegex(smoke.SmokeError, "^client digest generation timed out$"):
                smoke.generate_client_digest("still-secret", isolation)

    def test_named_chown_helper_failure_removes_exact_name_and_is_redacted(self) -> None:
        isolation = smoke.Isolation("wildstone-identity-smoke-1111111111111111")
        calls = []

        def fake_run(argv, **kwargs):
            calls.append(tuple(argv))
            if tuple(argv[:3]) == ("docker", "start", "-a"):
                raise smoke.SmokeError("bounded subprocess failed")
            return b""

        with mock.patch.object(smoke, "run", side_effect=fake_run):
            with self.assertRaisesRegex(smoke.SmokeError, "^helper container failed$"):
                smoke.run_helper_container(
                    isolation.cleanup_container,
                    ("--user", "0:0", "--entrypoint", "/bin/chown", smoke.CADDY_IMAGE,
                     "-R", "1000:1000", "/state"),
                )
        self.assertEqual(calls[-1], ("docker", "rm", "-f", isolation.cleanup_container))
        self.assertEqual(calls[0][:4], ("docker", "create", "--name", isolation.cleanup_container))
        self.assertFalse(any("prune" in call for call in calls))

    def test_helper_primary_exception_preserves_cleanup_failure_note_on_redacted_error(self) -> None:
        isolation = smoke.Isolation("wildstone-identity-smoke-aaaaaaaaaaaaaaaa")
        calls = []

        def fake_run(argv, **kwargs):
            calls.append(tuple(argv))
            if tuple(argv[:3]) == ("docker", "start", "-a"):
                raise ValueError("primary-sensitive-detail")
            if tuple(argv) == ("docker", "rm", "-f", isolation.cleanup_container):
                raise smoke.SmokeError("cleanup-sensitive-detail")
            return b""

        with mock.patch.object(smoke, "run", side_effect=fake_run):
            with self.assertRaisesRegex(smoke.SmokeError, "^helper container failed$") as caught:
                smoke.run_helper_container(isolation.cleanup_container, (smoke.CADDY_IMAGE,))

        self.assertEqual(
            getattr(caught.exception, "__notes__", []),
            ["isolated helper cleanup also failed"],
        )
        self.assertNotIn("primary-sensitive-detail", str(caught.exception))
        self.assertNotIn("cleanup-sensitive-detail", str(caught.exception))
        self.assertEqual(calls[-1], ("docker", "rm", "-f", isolation.cleanup_container))

    def test_prepare_failure_cleanup_targets_all_exact_helper_names_and_preserves_primary_error(self) -> None:
        isolation = smoke.Isolation("wildstone-identity-smoke-2222222222222222")
        calls = []
        with tempfile.TemporaryDirectory() as parent:
            root = Path(parent) / "state"
            root.mkdir()

            def fake_run(argv, **kwargs):
                calls.append(tuple(argv))
                if tuple(argv[:3]) == ("docker", "start", "-a"):
                    raise smoke.SmokeError("bounded subprocess failed")
                return b""

            with mock.patch.object(smoke, "run", side_effect=fake_run), \
                 mock.patch.object(smoke, "docker_ids", return_value=()):
                with self.assertRaisesRegex(smoke.SmokeError, "^primary preparation failed$"):
                    with smoke.Cleanup(isolation, root):
                        raise smoke.SmokeError("primary preparation failed")
        removed = {call[-1] for call in calls if call[:3] == ("docker", "rm", "-f")}
        self.assertTrue({isolation.digest_container, isolation.cleanup_container} <= removed)
        self.assertFalse(any("prune" in call for call in calls))

    def test_caddy_smoke_routes_through_production_alias(self) -> None:
        isolation = smoke.Isolation("wildstone-identity-smoke-3333333333333333")
        with tempfile.TemporaryDirectory() as directory, \
             mock.patch.object(smoke, "run", return_value=b""), \
             mock.patch.object(smoke.time, "sleep"):
            root = Path(directory)
            for name in ("caddy-data", "caddy-config"):
                (root / name).mkdir()
            smoke.start_caddy(isolation, root)
            caddyfile = (root / "Caddyfile").read_text()
        self.assertIn("reverse_proxy wildstone-auth:9091", caddyfile)
        self.assertNotIn("reverse_proxy authelia:9091", caddyfile)

    def test_id_token_identity_requires_nonempty_string_subject(self) -> None:
        valid = {"sub": "opaque-subject", "preferred_username": "smokeowner",
                 "email": "smokeowner@wildstone.invalid", "groups": ["wildstone_owners"]}
        for subject in (None, "", 7, []):
            claims = dict(valid, sub=subject)
            with self.subTest(subject=subject):
                with self.assertRaisesRegex(smoke.SmokeError, "^ID token identity claims refused$"):
                    smoke.validate_id_token_identity(claims)
        smoke.validate_id_token_identity(valid)

    def test_public_json_requires_http_200_before_parsing(self) -> None:
        for endpoint in ("discovery", "token", "JWKS", "userinfo"):
            with self.subTest(endpoint=endpoint), \
                 mock.patch.object(smoke.json, "loads", side_effect=AssertionError("must not parse")) as loads:
                with self.assertRaisesRegex(smoke.SmokeError, f"^public {endpoint} request failed$"):
                    smoke.parse_public_json(503, b'{"plausible":true}', endpoint)
                loads.assert_not_called()

    def test_discovery_rejects_hostile_endpoint_metadata(self) -> None:
        issuer = "https://auth.wildstone.home.arpa"
        valid = {
            "issuer": issuer,
            "authorization_endpoint": issuer + "/alternate/authorize",
            "token_endpoint": issuer + "/alternate/token",
            "jwks_uri": issuer + "/alternate/jwks",
            "userinfo_endpoint": issuer + "/alternate/userinfo",
            "code_challenge_methods_supported": ["S256"],
        }
        expected = tuple(valid[name] for name in (
            "authorization_endpoint", "token_endpoint", "jwks_uri", "userinfo_endpoint"
        ))
        self.assertEqual(
            smoke.parse_discovery_response(200, json.dumps(valid).encode(), issuer),
            expected,
        )
        hostile_values = (
            ("authorization_endpoint", None),
            ("token_endpoint", "http://auth.wildstone.home.arpa/token"),
            ("jwks_uri", "https://other.wildstone.home.arpa/jwks"),
            ("userinfo_endpoint", "https://auth.wildstone.home.arpa:443/userinfo"),
            ("authorization_endpoint", "https://user@auth.wildstone.home.arpa/authorize"),
            ("token_endpoint", "https://auth.wildstone.home.arpa/token?route=wrong"),
            ("jwks_uri", "https://auth.wildstone.home.arpa/jwks#fragment"),
            ("userinfo_endpoint", "https://auth.wildstone.home.arpa"),
        )
        for field, value in hostile_values:
            document = dict(valid, **{field: value})
            with self.subTest(field=field, value=value):
                with self.assertRaisesRegex(smoke.SmokeError, "^discovery validation failed$"):
                    smoke.parse_discovery_response(200, json.dumps(document).encode(), issuer)
        for field in ("authorization_endpoint", "token_endpoint", "jwks_uri", "userinfo_endpoint"):
            document = dict(valid)
            del document[field]
            with self.subTest(missing=field):
                with self.assertRaisesRegex(smoke.SmokeError, "^discovery validation failed$"):
                    smoke.parse_discovery_response(200, json.dumps(document).encode(), issuer)
        for document in (
            dict(valid, issuer="https://other.wildstone.home.arpa"),
            dict(valid, code_challenge_methods_supported=["plain"]),
        ):
            with self.assertRaisesRegex(smoke.SmokeError, "^discovery validation failed$"):
                smoke.parse_discovery_response(200, json.dumps(document).encode(), issuer)
        for duplicate_value in ('"https://auth.wildstone.home.arpa/wrong"', "null"):
            duplicate = json.dumps(valid)[:-1] + ',"token_endpoint":' + duplicate_value + "}"
            with self.assertRaisesRegex(smoke.SmokeError, "^discovery validation failed$"):
                smoke.parse_discovery_response(200, duplicate.encode(), issuer)

    def test_oidc_flow_uses_every_discovered_alternate_endpoint(self) -> None:
        issuer = "https://auth.wildstone.home.arpa"
        endpoints = {
            "authorization_endpoint": issuer + "/alternate/authorize",
            "token_endpoint": issuer + "/alternate/token",
            "jwks_uri": issuer + "/alternate/jwks",
            "userinfo_endpoint": issuer + "/alternate/userinfo",
        }
        discovery = dict(
            endpoints,
            issuer=issuer,
            code_challenge_methods_supported=["S256"],
        )
        requests = []

        def fake_request(url, **kwargs):
            requests.append((url, kwargs))
            if url.endswith("/.well-known/openid-configuration"):
                return 200, {}, json.dumps(discovery).encode()
            if url == endpoints["token_endpoint"]:
                return 200, {}, b'{"id_token":"id","access_token":"access"}'
            if url == endpoints["jwks_uri"]:
                return 200, {}, b'{"keys":[{"kid":"key","n":"n","e":"e"}]}'
            if url == endpoints["userinfo_endpoint"]:
                return 200, {}, b'{"sub":"subject","preferred_username":"smokeowner","email":"smokeowner@wildstone.invalid","groups":["wildstone_owners"]}'
            self.fail("request used an undiscovered endpoint")

        isolation = smoke.Isolation("wildstone-identity-smoke-8888888888888888")
        with mock.patch.object(smoke, "run", return_value=b"172.20.0.2\n"), \
             mock.patch.object(smoke, "json_request", side_effect=fake_request), \
             mock.patch.object(smoke, "browser_authorize", return_value=("code", "verifier", "nonce")) as browser, \
             mock.patch.object(smoke, "verify_id_token", return_value={"sub": "subject"}), \
             mock.patch.object(smoke, "validate_userinfo"):
            smoke.oidc_flow(isolation, {"client": "opaque"})

        browser.assert_called_once_with(
            isolation,
            {"client": "opaque"},
            endpoints["authorization_endpoint"],
            "https://wildstone.home.arpa/api/auth/callback/oidc",
        )
        self.assertEqual(
            [url for url, _ in requests[1:]],
            [endpoints["token_endpoint"], endpoints["jwks_uri"], endpoints["userinfo_endpoint"]],
        )

    def test_conflict_proof_rejects_a_client_that_creates_an_extra_user_then_raises(self) -> None:
        class SabotageClient:
            def __init__(self):
                self.users = [smoke.first_owner.DirectoryUser("admin", "admin@wildstone.invalid")]
                self.groups = [smoke.first_owner.DirectoryGroup("wildstone_owners", ())]

            def list_users(self):
                return list(self.users)

            def list_groups(self):
                return list(self.groups)

        client = SabotageClient()

        def mutate_then_conflict():
            client.users.append(smoke.first_owner.DirectoryUser("other", "other@wildstone.invalid"))
            raise smoke.first_owner.OwnerConflictError("redacted conflict")

        with self.assertRaisesRegex(smoke.SmokeError, "^Owner conflict mutated directory inventory$"):
            smoke.prove_conflict_no_mutation(client, mutate_then_conflict)

    def test_fresh_empty_authelia_storage_cannot_pass_content_probe(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(smoke.SmokeError, "^Authelia storage content proof failed$"):
                smoke._run_storage_content_probe((), directory, initialize=False)

    def test_userinfo_requires_exact_identity_groups_and_matching_subject(self) -> None:
        claims = {"sub": "subject-1", "preferred_username": "smokeowner",
                  "email": "smokeowner@wildstone.invalid", "groups": ["wildstone_owners"]}
        smoke.validate_userinfo(dict(claims), claims)
        sabotage = (
            dict(claims, sub=""),
            dict(claims, sub="subject-2"),
            dict(claims, preferred_username="other"),
            dict(claims, email="other@wildstone.invalid"),
            dict(claims, groups=[]),
            dict(claims, groups=["wildstone_owners", "admin"]),
        )
        for user in sabotage:
            with self.subTest(user=user):
                with self.assertRaises(smoke.SmokeError):
                    smoke.validate_userinfo(user, claims)

    def test_cleanup_evidence_names_every_exact_isolation_target(self) -> None:
        isolation = smoke.Isolation("wildstone-identity-smoke-7777777777777777")
        temp = Path("/safe/tmp") / isolation.project
        evidence = smoke.cleanup_target_evidence(isolation, temp)
        self.assertEqual(evidence["project"], isolation.project)
        self.assertEqual(evidence["containers"], [
            isolation.digest_container, isolation.cleanup_container,
            isolation.browser_container, isolation.caddy_container,
            isolation.authelia_container, isolation.lldap_container,
        ])
        self.assertEqual(evidence["networks"], [isolation.network, isolation.identity_network])
        self.assertIn("isolation", evidence)
        self.assertEqual(evidence["isolation"], temp.name)
        self.assertNotIn(str(temp.parent), json.dumps(evidence))

    def test_smoke_overrides_production_loopback_port_with_docker_assignment(self) -> None:
        compose = (DRIVER.parents[1] / "compose.yaml").read_text()
        fixture = (DRIVER.parents[1] / "compose.fixture.env").read_text()
        self.assertIn('published: "${LLDAP_LOOPBACK_HTTP_PORT:-17170}"', compose)
        self.assertIn("host_ip: 127.0.0.1", compose)
        self.assertIn("LLDAP_LOOPBACK_HTTP_PORT=17170", fixture)
        source = DRIVER.read_text()
        self.assertIn('"LLDAP_LOOPBACK_HTTP_PORT": "0"', source)

    def test_images_are_immutable_and_browser_is_qualified_amd64(self) -> None:
        for image in (smoke.LLDAP_IMAGE, smoke.AUTHELIA_IMAGE, smoke.CADDY_IMAGE, smoke.BROWSER_IMAGE):
            self.assertRegex(image, r"@sha256:[0-9a-f]{64}$")
        self.assertEqual(smoke.BROWSER_PLATFORM, "linux/amd64")
        self.assertEqual(smoke.BROWSER_IMAGE.rsplit("@", 1)[1], "sha256:0141009c46764bf8fd4a5235d3a948904285080003feda0d8d13baa9a9b94299")

    def test_private_writer_uses_mode_0600(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "secret"
            smoke.write_private(path, "opaque")
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_subprocess_timeout_is_redacted_and_env_is_minimal(self) -> None:
        secret = "credential-must-not-leak"
        with mock.patch.object(smoke.subprocess, "run", side_effect=subprocess.TimeoutExpired(["fixed"], 1)) as called:
            with self.assertRaisesRegex(smoke.SmokeError, "^bounded subprocess timed out$") as caught:
                smoke.run(("fixed",), stdin=secret.encode(), timeout=1)
        self.assertNotIn(secret, str(caught.exception))
        environment = called.call_args.kwargs["env"]
        self.assertNotIn("AWS_SECRET_ACCESS_KEY", environment)
        self.assertEqual(set(environment), {"PATH", "HOME", "DOCKER_CONFIG"})

    def test_http_refuses_global_and_redirects_by_default(self) -> None:
        with self.assertRaisesRegex(smoke.SmokeError, "non-local HTTP endpoint refused"):
            smoke.json_request("https://8.8.8.8/")
        self.assertLessEqual(smoke.MAX_BODY, 1024 * 1024)

    def test_digest_sabotage_reports_exact_cleanup_targets_without_secrets(self) -> None:
        isolation = smoke.Isolation("wildstone-identity-smoke-6666666666666666")
        temp = Path("/safe/tmp") / (isolation.project + "-probe")
        secret = "must-not-appear"

        def fail_execute(_sabotage):
            smoke.CURRENT_ISOLATION = isolation
            smoke.CURRENT_TEMP = temp
            raise smoke.SmokeError("client digest generation failed")

        with mock.patch.object(smoke, "execute", side_effect=fail_execute), \
             mock.patch("sys.stdout", new_callable=__import__("io").StringIO) as output:
            self.assertEqual(smoke.main(["--sabotage-digest"]), 1)
        report = json.loads(output.getvalue())
        self.assertEqual(report["cleanup_targets"]["digest"], isolation.digest_container)
        self.assertEqual(report["cleanup_targets"]["cleanup"], isolation.cleanup_container)
        self.assertIn("isolation", report["cleanup_targets"])
        self.assertEqual(report["cleanup_targets"]["isolation"], temp.name)
        self.assertNotIn(str(temp.parent), output.getvalue())
        self.assertNotIn(secret, output.getvalue())

    def test_invalid_cli_is_stable_and_does_not_echo_input(self) -> None:
        hostile = "--password=do-not-echo"
        with mock.patch("sys.stdout", new_callable=__import__("io").StringIO) as output:
            self.assertEqual(smoke.main([hostile]), 2)
        self.assertNotIn(hostile, output.getvalue())


class Task6HardeningTests(unittest.TestCase):
    def test_strict_base64url_rejects_noncanonical_and_bounds_output(self) -> None:
        self.assertEqual(smoke.strict_base64url_decode("AQ", "probe", max_bytes=1), b"\x01")
        for hostile in ("", "AQ=", "AQ==", "+A", "/A", "A Q", "A", "AB"):
            with self.subTest(hostile=hostile):
                with self.assertRaisesRegex(smoke.SmokeError, "^probe validation failed$"):
                    smoke.strict_base64url_decode(hostile, "probe", max_bytes=1)
        with self.assertRaisesRegex(smoke.SmokeError, "^probe validation failed$"):
            smoke.strict_base64url_decode("AQI", "probe", max_bytes=1)

    def test_strict_json_object_rejects_duplicates_types_and_invalid_utf8(self) -> None:
        self.assertEqual(smoke.parse_strict_json_object(b'{"a":1}', "token"), {"a": 1})
        for hostile in (b'{"a":1,"a":2}', b'[]', b'null', b'{', b'\xff'):
            with self.subTest(hostile=hostile):
                with self.assertRaisesRegex(smoke.SmokeError, "^public token response invalid$"):
                    smoke.parse_strict_json_object(hostile, "token")

    def test_verify_id_token_malformed_remote_values_are_stable_smoke_errors(self) -> None:
        def segment(value):
            return base64.urlsafe_b64encode(json.dumps(value, separators=(",", ":")).encode()).rstrip(b"=").decode()
        valid_header = {"alg": "RS256", "kid": "key"}
        now = int(smoke.time.time())
        valid_claims = {"iss": "https://auth.wildstone.home.arpa", "sub": "subject",
                        "preferred_username": "smokeowner", "email": "smokeowner@wildstone.invalid",
                        "aud": "homarr", "nonce": "nonce", "iat": now, "exp": now + 300,
                        "groups": ["wildstone_owners"]}
        cases = (
            ({"kid": "key"}, valid_claims, {"keys": []}),
            ({"alg": "RS256", "kid": ""}, valid_claims, {"keys": []}),

            (valid_header, valid_claims, {"keys": "wrong"}),
            (valid_header, valid_claims, {"keys": [{"kid":"key","kty":"EC","use":"sig","alg":"RS256","n":"AQ","e":"Aw"}]}),
            (valid_header, valid_claims, {"keys": [{"kid":"key","kty":"RSA","use":"enc","alg":"RS256","n":"AQ","e":"Aw"}]}),
            (valid_header, valid_claims, {"keys": [{"kid":"key","kty":"RSA","use":"sig","alg":"RS512","n":"AQ","e":"Aw"}]}),
            (valid_header, dict(valid_claims, iat=True), {"keys": []}),
            (valid_header, dict(valid_claims, exp=True), {"keys": []}),
            (valid_header, dict(valid_claims, groups="wildstone_owners"), {"keys": []}),
            (valid_header, dict(valid_claims, groups=["wildstone_owners", "wildstone_owners"]), {"keys": []}),
        )
        for header, claims, jwks in cases:
            token = f"{segment(header)}.{segment(claims)}.AQ"
            with self.subTest(header=header, claims=claims, jwks=jwks):
                with self.assertRaises(smoke.SmokeError):
                    smoke.verify_id_token(token, jwks, valid_claims["iss"], "nonce")

        duplicate_header = base64.urlsafe_b64encode(b'{"alg":"RS256","alg":"RS256","kid":"key"}').rstrip(b"=").decode()
        token = f"{duplicate_header}.{segment(valid_claims)}.AQ"
        with self.assertRaisesRegex(smoke.SmokeError, "^ID token validation failed$"):
            smoke.verify_id_token(token, {"keys": []}, valid_claims["iss"], "nonce")

    def test_verify_id_token_rejects_unsupported_and_malformed_crit_headers(self) -> None:
        def segment(value):
            return base64.urlsafe_b64encode(
                json.dumps(value, separators=(",", ":")).encode()
            ).rstrip(b"=").decode()

        now = int(smoke.time.time())
        claims = segment({
            "iss": "https://auth.wildstone.home.arpa", "sub": "subject",
            "preferred_username": "smokeowner", "email": "smokeowner@wildstone.invalid",
            "aud": "homarr", "nonce": "nonce", "iat": now, "exp": now + 300,
            "groups": ["wildstone_owners"],
        })
        for crit in (["b64"], ["unknown"], "b64", {"b64": True}, [1], None):
            header = segment({"alg": "RS256", "kid": "key", "crit": crit})
            with self.subTest(crit=crit):
                with self.assertRaisesRegex(smoke.SmokeError, "^ID token algorithm refused$"):
                    smoke.verify_id_token(
                        f"{header}.{claims}.AQ",
                        {"keys": []},
                        "https://auth.wildstone.home.arpa",
                        "nonce",
                    )

    def test_jwk_validation_rejects_weak_or_noncanonical_parameters(self) -> None:
        modulus = (1 << 2047) | 1
        canonical_n = base64.urlsafe_b64encode(modulus.to_bytes(256, "big")).rstrip(b"=").decode()
        key = {"kid":"key", "kty":"RSA", "use":"sig", "alg":"RS256",
               "n":canonical_n, "e":"AQAB"}
        self.assertEqual(smoke.validate_rsa_jwk(key, "key")[:2], (modulus, 65537))
        even_modulus = 1 << 2047
        even_n = base64.urlsafe_b64encode(even_modulus.to_bytes(256, "big")).rstrip(b"=").decode()
        sabotage = (
            dict(key, n="AA" + canonical_n),
            dict(key, n="AQ"),
            dict(key, n=even_n),
            dict(key, e="Ag"),
            dict(key, e="AQ"),
            dict(key, e="AQ="),
        )
        for candidate in sabotage:
            with self.subTest(candidate=candidate):
                with self.assertRaisesRegex(smoke.SmokeError, "^ID token key refused$"):
                    smoke.validate_rsa_jwk(candidate, "key")

    def test_signature_requires_canonical_exact_modulus_width_and_nonzero_value(self) -> None:
        now = int(smoke.time.time())
        def encoded_json(value):
            return base64.urlsafe_b64encode(json.dumps(value, separators=(",", ":")).encode()).rstrip(b"=").decode()
        modulus = (1 << 2047) | 1
        key = {"kid":"key", "kty":"RSA", "use":"sig", "alg":"RS256",
               "n":base64.urlsafe_b64encode(modulus.to_bytes(256, "big")).rstrip(b"=").decode(),
               "e":"AQAB"}
        header = encoded_json({"alg":"RS256", "kid":"key"})
        claims = encoded_json({"iss":"https://auth.wildstone.home.arpa", "sub":"subject",
                               "preferred_username":"smokeowner", "email":"smokeowner@wildstone.invalid",
                               "aud":"homarr", "nonce":"nonce", "iat":now, "exp":now + 300,
                               "groups":["wildstone_owners"]})
        signatures = (
            base64.urlsafe_b64encode(b"\x00" * 257).rstrip(b"=").decode(),
            base64.urlsafe_b64encode(b"\x00" * 256).rstrip(b"=").decode(),
            base64.urlsafe_b64encode(b"\x01").rstrip(b"=").decode() + "=",
        )
        for signature in signatures:
            with self.subTest(signature_length=len(signature)):
                with self.assertRaisesRegex(smoke.SmokeError, "^ID token signature refused$"):
                    smoke.verify_id_token(f"{header}.{claims}.{signature}", {"keys":[key]},
                                          "https://auth.wildstone.home.arpa", "nonce")

    def test_callback_parser_rejects_errors_fragments_duplicates_and_extra_keys(self) -> None:
        self.assertEqual(smoke.validate_callback("https://wildstone.home/cb?code=c&state=s", "https://wildstone.home/cb", "s"), "c")
        hostile = (
            "https://wildstone.home/cb?error=denied&state=s",
            "https://wildstone.home/cb?code=c&state=s#fragment",
            "https://wildstone.home/cb?code=c&code=d&state=s",
            "https://wildstone.home/cb?code=c&state=s&state=t",
            "https://wildstone.home/cb?code=c&state=s&extra=x",
            "https://wildstone.home/cb?code=c&state=s&iss=https%3A%2F%2Fevil.invalid",
            "https://wildstone.home/cb?code=%ZZ&state=s",
            "https://wildstone.home/cb?code=&state=s",
        )
        for callback in hostile:
            with self.subTest(callback=callback):
                with self.assertRaisesRegex(smoke.SmokeError, "^authorization callback validation failed$"):
                    smoke.validate_callback(callback, "https://wildstone.home/cb", "s")

    def test_lldap_port_parser_requires_one_literal_loopback_unprivileged_binding(self) -> None:
        valid = {"17170/tcp": [{"HostIp": "127.0.0.1", "HostPort": "49152"}]}
        self.assertEqual(smoke.parse_lldap_port_mapping(json.dumps(valid).encode()), 49152)
        hostile = ({}, {"17170/tcp": None}, {"17170/tcp": []},
                   {"17170/tcp": [{"HostIp":"0.0.0.0","HostPort":"49152"}]},
                   {"17170/tcp": [{"HostIp":"127.0.0.1","HostPort":"80"}]},
                   {"17170/tcp": [{"HostIp":"127.0.0.1","HostPort":"abc"}]},
                   {"17170/tcp": [{"HostIp":"127.0.0.1","HostPort":"49152"}, {"HostIp":"127.0.0.1","HostPort":"49153"}]})
        for mapping in hostile:
            with self.subTest(mapping=mapping):
                with self.assertRaisesRegex(smoke.SmokeError, "^LLDAP loopback mapping validation failed$"):
                    smoke.parse_lldap_port_mapping(json.dumps(mapping).encode())

    def test_inventory_evidence_is_digest_only_and_detects_same_count_replacement(self) -> None:
        before = (("admin", "admin@example.invalid"),), (("owners", ("admin",)),)
        changed = (("other", "other@example.invalid"),), (("owners", ("other",)),)
        evidence = smoke.directory_inventory_evidence(before)
        self.assertEqual(set(evidence), {"sha256", "user_count", "group_count", "membership_count"})
        self.assertNotIn("admin", json.dumps(evidence))
        with self.assertRaisesRegex(smoke.SmokeError, "^directory recreation persistence failed$"):
            smoke.require_same_directory_inventory(before, changed)

    def test_cleanup_attempts_every_stage_on_baseexception_and_annotates_primary(self) -> None:
        isolation = smoke.Isolation("wildstone-identity-smoke-9999999999999999")
        primary = KeyboardInterrupt("primary")
        calls = []
        with tempfile.TemporaryDirectory() as parent:
            root = Path(parent) / "state"; root.mkdir()
            (root / "override.yaml").write_text("services: {}")
            def fail_everything(argv, **kwargs):
                calls.append(tuple(argv))
                raise SystemExit("cleanup detail must not leak")
            with mock.patch.object(smoke, "run", side_effect=fail_everything), \
                 mock.patch.object(smoke, "normalize_state_ownership", side_effect=KeyboardInterrupt("cleanup detail")), \
                 mock.patch.object(smoke.shutil, "rmtree", side_effect=SystemExit("cleanup detail")):
                try:
                    with smoke.Cleanup(isolation, root):
                        raise primary
                except BaseException as caught:
                    self.assertIs(caught, primary)
                    self.assertIn("isolated cleanup also failed", caught.__notes__)
                else:
                    self.fail("primary was swallowed")
        removed = {call[-1] for call in calls if call[:3] == ("docker", "rm", "-f")}
        self.assertTrue({isolation.lldap_container, isolation.authelia_container,
                         isolation.caddy_container, isolation.browser_container,
                         isolation.digest_container, isolation.cleanup_container} <= removed)

    def test_json_request_restores_resolver_even_under_baseexception(self) -> None:
        original = smoke.socket.getaddrinfo
        with mock.patch.object(smoke.socket, "create_connection", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                smoke.json_request("https://auth.wildstone.home.arpa/path", connect_ip="127.0.0.1")
        self.assertIs(smoke.socket.getaddrinfo, original)

    def test_replaced_scratch_path_is_never_bound_to_privileged_chown(self) -> None:
        isolation = smoke.Isolation("wildstone-identity-smoke-aaaaaaaaaaaaaaaa")
        calls = []
        with tempfile.TemporaryDirectory() as parent:
            trusted = Path(parent) / "trusted"; trusted.mkdir()
            replacement = Path(parent) / "replacement"; replacement.mkdir()
            trusted.rmdir(); trusted.symlink_to(replacement, target_is_directory=True)
            with mock.patch.object(smoke, "run", side_effect=lambda argv, **kwargs: calls.append(tuple(argv)) or b""):
                smoke.normalize_state_ownership(isolation, trusted)
        self.assertTrue(calls)
        self.assertFalse(any(str(trusted) in argument or str(replacement) in argument
                             for call in calls for argument in call))
        self.assertEqual({call[-1] for call in calls}, {"/data", "/var/lib/authelia", "/config"})

if __name__ == "__main__":
    unittest.main()
