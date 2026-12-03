"""Driver contract tests for the isolated real identity smoke."""

from __future__ import annotations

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
             mock.patch.object(smoke.time, "monotonic", side_effect=[0, 181]):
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
             mock.patch.object(smoke.time, "monotonic", side_effect=[0, 181]):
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
        self.assertEqual(evidence["temp"], str(temp))

    def test_loopback_ports_are_dynamic_and_unprivileged(self) -> None:
        ports = {smoke.allocate_loopback_port() for _ in range(8)}
        self.assertGreater(len(ports), 1)
        self.assertTrue(all(1024 < port < 65536 for port in ports))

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
        self.assertEqual(report["cleanup_targets"]["temp"], str(temp))
        self.assertNotIn(secret, output.getvalue())

    def test_invalid_cli_is_stable_and_does_not_echo_input(self) -> None:
        hostile = "--password=do-not-echo"
        with mock.patch("sys.stdout", new_callable=__import__("io").StringIO) as output:
            self.assertEqual(smoke.main([hostile]), 2)
        self.assertNotIn(hostile, output.getvalue())


if __name__ == "__main__":
    unittest.main()
