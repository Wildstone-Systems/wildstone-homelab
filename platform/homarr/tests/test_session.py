"""Fake-only HTTPS protocol fixtures: no sockets, services or subprocesses."""
import importlib.util
import io
import json
from email.message import Message
from pathlib import Path
import ssl
import tempfile
import unittest
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[1] / "session.py"


def load():
    spec = importlib.util.spec_from_file_location("homarr_private_session", SOURCE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Response:
    def __init__(self, status=200, body="{}", headers=()):
        self.status = status
        self.headers = Message()
        for name, value in headers:
            self.headers.add_header(name, value)
        self.stream = io.BytesIO(body.encode())
        self.closed = False

    def close(self):
        self.closed = True

    def read(self, size):
        return self.stream.read(size)

    def info(self):
        return self.headers


class Wire:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []
        self.closed = 0

    def connection(self, host, *, context, ingress, timeout):
        self.case.assertEqual(ingress, "192.168.56.10")
        self.case.assertTrue(context.check_hostname)
        self.case.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        wire = self

        class Connection:
            def request(self, method, path, body=None, headers=None):
                wire.calls.append((host, method, path, body, headers))

            def getresponse(self):
                response = wire.responses.pop(0)
                if isinstance(response, Exception):
                    raise response
                return response

            def close(self):
                wire.closed += 1

        return Connection()


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("socket.create_connection", side_effect=AssertionError("Real network forbidden in fake-only suite")))

    def session(self, responses):
        self.module = load()
        self.wire = Wire(responses)
        self.wire.case = self
        self.enterContext(patch.object(self.module, "_Connection", self.wire.connection))
        self.enterContext(patch.object(self.module, "_trusted_context", return_value=ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)))
        return self.module.Session("public-root.crt", "192.168.56.10", "fixtureowner", password_callback=lambda: "REPLACED-runtime-password")

    def test_new_navigation_statuses_keep_origin_and_redirect_bounds(self):
        for code in (307, 308):
            for location in ("https://outside.invalid/", "http://wildstone.home.arpa/",
                             "https://arcane.wildstone.home.arpa/", "/loop"):
                session = self.session([Response(code, headers=[("Location", location)]) for _ in range(12)])
                with self.subTest(code=code, location=location), self.assertRaises(self.module.SessionError):
                    session._navigate(self.module.HOME + "/")
                self.assertLessEqual(len(self.wire.calls), 12)
                self.assertTrue(all(c[0] == "wildstone.home.arpa" and c[1] == "GET" and c[3] is None for c in self.wire.calls))

    def test_preference_exception_does_not_allow_insecure_auth_or_other_origins(self):
        for name in ("homarr.session-token", "__Host-homarr.csrf-token", "homarr.locale-extra"):
            session = self.session([Response(headers=[("Set-Cookie", name + "=REPLACED-cookie; Path=/")])])
            with self.subTest(name=name), self.assertRaises(self.module.SessionError):
                session.fetch("/")
        session = self.session([Response(headers=[("Set-Cookie", "homarr.locale=en; Path=/")])])
        with self.assertRaises(self.module.SessionError):
            session._request(self.module.AUTH + "/")

    def test_navigation_accepts_bounded_trusted_get_307_and_308(self):
        session = self.session([Response(307, headers=[("Location", "/init")]),
                                Response(308, headers=[("Location", "/init/setup")]), Response()])
        self.assertEqual(session._navigate(self.module.HOME + "/"), self.module.HOME + "/init/setup")
        self.assertTrue(all(c[1] == "GET" and c[3] is None for c in self.wire.calls))

    def test_known_insecure_preferences_are_discarded_not_sent(self):
        session = self.session([Response(headers=[
            ("Set-Cookie", "homarr.color-scheme=dark; Path=/"),
            ("Set-Cookie", "homarr.locale=en; Path=/"),
            ("Set-Cookie", "homarr.session-token=REPLACED-session; Secure; Path=/"),
        ]), Response()])
        session.fetch("/")
        session.fetch("/api/auth/session")
        cookie = self.wire.calls[-1][4]["Cookie"]
        self.assertNotIn("homarr.locale", cookie)
        self.assertNotIn("homarr.color-scheme", cookie)
        self.assertIn("homarr.session-token", cookie)

    def test_fetch_preserves_claim_cookie_and_exact_onboarding_shape(self):
        session = self.session([
            Response(headers=[("Set-Cookie", "homarr-onboarding-claim=REPLACED-claim; Secure; HttpOnly; Path=/")]),
            Response(body='{"result":true}'),
        ])
        self.assertEqual(session.fetch("/api/onboarding/claim", method="POST", value={}), {"status": 200, "body": "{}"})
        self.assertEqual(session.fetch("/api/trpc/onboard.initial"), {"status": 200, "body": '{"result":true}'})
        self.assertEqual(self.wire.calls[0][3], b"{}")
        self.assertIn("homarr-onboarding-claim=REPLACED-claim", self.wire.calls[1][4]["Cookie"])
        self.assertEqual(self.wire.closed, 2)

    def test_fetch_refuses_redirects_and_redacts_transport_failures(self):
        for response in [Response(302, headers=[("Location", "https://outside.invalid/?REPLACED-secret")]),
                         Response(307, headers=[("Location", "/api/again")]),
                         OSError("REPLACED-secret"), Response(body="x" * (2 * 1024 * 1024 + 1))]:
            with self.subTest(response=type(response).__name__):
                session = self.session([response])
                with self.assertRaises(self.module.SessionError) as error:
                    session.fetch("/api/onboarding/claim", method="POST", value={})
                self.assertNotIn("REPLACED-secret", str(error.exception))
                self.assertEqual(len(self.wire.calls), 1)
                self.assertEqual(self.wire.closed, 1)

    def test_fetch_rejects_untrusted_input_before_connect(self):
        session = self.session([])
        for path in ["https://outside.invalid/", "//outside.invalid/", "/\\outside", "/api/\r\nCookie:x", "/api/x#fragment", "/api/%0aevil"]:
            with self.subTest(path=path), self.assertRaises(self.module.SessionError):
                session.fetch(path)
        for method, value in [("DELETE", None), ("GET", {}), ("POST", "x" * (2 * 1024 * 1024 + 1))]:
            with self.assertRaises(self.module.SessionError):
                session.fetch("/api/x", method=method, value=value)
        self.assertEqual(self.wire.calls, [])

    def test_configuration_refuses_non_rfc1918_ingress_and_redacts_ca_errors(self):
        session = self.session([])
        for ingress in ["127.0.0.1", "169.254.1.2", "8.8.8.8", "::1", "host.invalid", "100.64.0.1"]:
            with self.subTest(ingress=ingress), self.assertRaises(self.module.SessionError):
                self.module.Session("public-root.crt", ingress, "fixtureowner")
        with patch.object(self.module, "_trusted_context", side_effect=OSError("REPLACED-secret")):
            with self.assertRaises(self.module.SessionError) as error:
                self.module.Session("public-root.crt", "192.168.56.10", "fixtureowner")
        self.assertNotIn("REPLACED-secret", str(error.exception))

    def oidc_responses(self):
        home = "https://wildstone.home.arpa"
        auth = "https://auth.wildstone.home.arpa"
        flow = "00000000-0000-4000-8000-000000000001"
        authorize = auth + "/api/oidc/authorization?client_id=homarr&response_type=code&scope=openid+profile+email+groups&redirect_uri=" + home + "/api/auth/callback/oidc&code_challenge=REPLACED-challenge&code_challenge_method=S256"
        consent = auth + "/consent/openid/decision?flow=openid_connect&flow_id=" + flow
        def redirect(url):
            return Response(303, headers=[("Location", url)])
        def service(data):
            return Response(body=json.dumps({"status": "OK", "data": data}))
        return [
            Response(headers=[("Set-Cookie", "homarr-onboarding-claim=REPLACED-claim; Secure; Path=/")]),
            Response(body='{"csrfToken":"REPLACED-csrf"}', headers=[("Set-Cookie", "__Host-homarr.csrf-token=REPLACED-csrf-cookie; Secure; Path=/")]),
            Response(body=json.dumps({"url": authorize}), headers=[("Set-Cookie", "__Secure-homarr.pkce.cooldown=REPLACED-pkce; Secure; Path=/")]),
            redirect(auth + "/?flow=openid_connect&flow_id=" + flow),
            Response(body="<html>Authelia login SPA</html>", headers=[("Set-Cookie", "authelia_session=REPLACED-anonymous; Domain=wildstone.home.arpa; Secure; Path=/")]),
            service({"redirect": authorize + "&consent_id=" + flow}),
            redirect(consent),
            Response(body="<html>Authelia consent SPA</html>"),
            service({"client_id": "homarr", "scopes": ["openid", "profile", "email", "groups"], "audience": [], "resource": None,
                     "claims": ["email", "email_verified", "preferred_username", "name", "groups"], "essential_claims": ["sub"], "require_login": False}),
            service({"redirect_uri": authorize + "&consent_id=" + flow}),
            redirect(home + "/api/auth/callback/oidc?code=REPLACED-code&state=REPLACED-state"),
            Response(302, headers=[("Location", home + "/"), ("Set-Cookie", "homarr.session-token=REPLACED-session; Secure; Path=/")]),
            Response(body="<html>Homarr</html>"),
            Response(body='{"user":{"id":"fixture-user","name":"fixtureowner"}}'),
            Response(body='{"result":true}'),
        ]

    def test_owner_oidc_uses_same_claim_csrf_pkce_and_session_cookies(self):
        session = self.session(self.oidc_responses())
        session.fetch("/api/onboarding/claim", method="POST", value={})
        self.assertIsNone(session.authenticate())
        session.fetch("/api/trpc/onboard.initial")
        calls = self.wire.calls
        self.assertIn(b"csrfToken=REPLACED-csrf", calls[2][3])
        self.assertIn("__Host-homarr.csrf-token", calls[2][4]["Cookie"])
        login = json.loads(calls[5][3])
        self.assertEqual(login["username"], "fixtureowner")
        self.assertEqual(login["password"], "REPLACED-runtime-password")
        self.assertEqual(login["flowID"], "00000000-0000-4000-8000-000000000001")
        self.assertFalse(login["keepMeLoggedIn"])
        grant = json.loads(calls[9][3])
        self.assertTrue(grant["consent"])
        self.assertFalse(grant["pre_configure"])
        self.assertEqual(grant["client_id"], "homarr")
        self.assertIn("homarr-onboarding-claim=REPLACED-claim", calls[11][4]["Cookie"])
        self.assertIn("__Secure-homarr.pkce.cooldown", calls[11][4]["Cookie"])
        self.assertIn("homarr.session-token=REPLACED-session", calls[-1][4]["Cookie"])
        self.assertNotIn("authelia_session", calls[-1][4]["Cookie"])
        self.assertIn("authelia_session", calls[8][4]["Cookie"])
        self.assertFalse(any("token" in c[2] and "/api/auth/" not in c[2] for c in calls))
        self.assertIsNone(session._password_callback)

    def test_consent_refuses_broader_or_changed_grants_before_post(self):
        for change in [{"client_id": "outside"}, {"scopes": ["openid", "offline_access"]},
                       {"audience": ["outside"]}, {"resource": ["https://outside.invalid"]},
                       {"claims": ["outside"]}, {"require_login": True}]:
            responses = self.oidc_responses()
            data = json.loads(responses[8].stream.getvalue())["data"]
            data.update(change)
            responses[8] = Response(body=json.dumps({"status": "OK", "data": data}))
            session = self.session(responses)
            session.fetch("/api/onboarding/claim", method="POST")
            with self.subTest(change=change), self.assertRaises(self.module.SessionError):
                session.authenticate()
            self.assertFalse(any(c[1] == "POST" and c[2] == "/api/oidc/consent" for c in self.wire.calls))

    def test_https_connect_pins_ingress_but_validates_canonical_sni(self):
        module = load()
        context = unittest.mock.Mock()
        raw = unittest.mock.Mock()
        with patch.object(module.socket, "create_connection", return_value=raw) as connect:
            connection = module._Connection("auth.wildstone.home.arpa", context=context, ingress="192.168.56.10", timeout=15)
            connection.connect()
        connect.assert_called_once_with(("192.168.56.10", 443), 15)
        context.wrap_socket.assert_called_once_with(raw, server_hostname="auth.wildstone.home.arpa")

    def test_cookie_bounds_refuse_insecure_or_oversized_state(self):
        for cookies in [[("Set-Cookie", "unsafe=REPLACED-cookie; Path=/")],
                        [("Set-Cookie", "big=" + "x" * 8193 + "; Secure; Path=/")],
                        [("Set-Cookie", "c%d=x; Secure; Path=/" % i) for i in range(65)]]:
            session = self.session([Response(headers=cookies)])
            with self.subTest(count=len(cookies)), self.assertRaises(self.module.SessionError):
                session.fetch("/api/onboarding/claim", method="POST")
            self.assertTrue(all(len(list(jar)) == 0 for jar in session._jars.values()))

    def test_default_private_tty_source_and_single_use_authentication(self):
        session = self.session(self.oidc_responses())
        session._password_callback = None
        with patch.object(self.module, "_prompt_password", create=True, return_value="REPLACED-private-tty") as prompt:
            session.fetch("/api/onboarding/claim", method="POST")
            session.authenticate()
        prompt.assert_called_once_with()
        self.assertEqual(json.loads(self.wire.calls[5][3])["password"], "REPLACED-private-tty")
        count = len(self.wire.calls)
        with self.assertRaises(self.module.SessionError):
            session.authenticate()
        self.assertEqual(len(self.wire.calls), count)

    def test_auth_failure_redacts_and_discards_private_state(self):
        for index, response in [(1, Response(body='{"csrfToken":""}')),
                                (5, Response(401, "REPLACED-password")),
                                (5, Response(body='{"status":"OK"}')),
                                (8, Response(body='{"status":"KO","message":"REPLACED-password"}')),
                                (13, Response(body='{"user":null}'))]:
            responses = self.oidc_responses()
            responses[index] = response
            session = self.session(responses)
            session.fetch("/api/onboarding/claim", method="POST")
            with self.subTest(index=index), self.assertRaises(self.module.SessionError) as error:
                session.authenticate()
            self.assertNotIn("REPLACED", str(error.exception))
            self.assertIsNone(session._password_callback)
            self.assertTrue(all(len(list(jar)) == 0 for jar in session._jars.values()))

    def test_wire_enforces_absolute_deadline_during_header_and_body_reads(self):
        module = load()
        raw = unittest.mock.Mock()
        raw.makefile.return_value = io.BytesIO(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}")
        with patch.object(module.time, "monotonic", return_value=10):
            timed = module._TimedSocket(raw, deadline=20)
            stream = timed.makefile("rb")
            self.assertEqual(stream.read(1), b"H")
        self.assertEqual(raw.settimeout.call_args.args, (10,))
        with patch.object(module.time, "monotonic", return_value=21):
            with self.assertRaises(TimeoutError):
                # More than BufferedReader's prefetch forces the next raw read.
                stream.read(65536)
        stream.close()

    def test_close_discards_cookies_and_prevents_later_effects(self):
        session = self.session([Response(headers=[("Set-Cookie", "a=REPLACED-value; Secure; Path=/")])])
        with session:
            session.fetch("/api/onboarding/claim", method="POST")
        self.assertTrue(all(len(list(jar)) == 0 for jar in session._jars.values()))
        for action in [lambda: session.fetch("/api/auth/session"), session.authenticate]:
            with self.assertRaises(self.module.SessionError):
                action()
        self.assertEqual(len(self.wire.calls), 1)

    def test_signin_target_must_be_pinned_authelia_authorization_before_navigation(self):
        for url in ["https://outside.invalid/", "https://wildstone.home.arpa/", "https://arcane.wildstone.home.arpa/",
                    "https://auth.wildstone.home.arpa/api/other"]:
            responses = self.oidc_responses()
            responses[2] = Response(body=json.dumps({"url": url}))
            session = self.session(responses)
            source = unittest.mock.Mock(return_value="REPLACED-password")
            session._password_callback = source
            session.fetch("/api/onboarding/claim", method="POST")
            with self.subTest(url=url), self.assertRaises(self.module.SessionError):
                session.authenticate()
            source.assert_not_called()
            self.assertEqual(len(self.wire.calls), 3)

    def test_tty_prompt_never_uses_seekable_update_mode_or_echo_fallback(self):
        module = load()
        tty = unittest.mock.MagicMock()
        tty.__enter__.return_value = tty
        tty.isatty.return_value = True
        def terminal_open(path, mode, **kwargs):
            if "+" in mode:
                raise io.UnsupportedOperation("terminal is not seekable")
            return tty
        with patch("builtins.open", side_effect=terminal_open), patch.object(module.getpass, "getpass", return_value="REPLACED-tty"):
            self.assertEqual(module._prompt_password(), "REPLACED-tty")
        def fallback(*args, **kwargs):
            import warnings
            warnings.warn("echo fallback", module.getpass.GetPassWarning)
            self.fail("must not read echoed stdin")
        with patch("builtins.open", return_value=tty), patch.object(module.getpass, "getpass", side_effect=fallback):
            with self.assertRaises(module.getpass.GetPassWarning):
                module._prompt_password()

    def test_response_stream_is_closed_even_on_bound_refusal(self):
        response = Response(body="x" * (2 * 1024 * 1024 + 1))
        session = self.session([response])
        with self.assertRaises(self.module.SessionError):
            session.fetch("/api/auth/session")
        self.assertTrue(response.closed)

    def test_real_http_parser_over_fake_tls_socket_preserves_host_and_cookie(self):
        module = load()
        raw = unittest.mock.Mock()
        raw.makefile.return_value = io.BytesIO(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\nSet-Cookie: test=REPLACED-cookie; Secure; Path=/\r\n\r\n{}")
        context = unittest.mock.Mock()
        context.wrap_socket.return_value = raw
        with patch.object(module.socket, "create_connection", return_value=raw), patch.object(module, "_trusted_context", return_value=context):
            session = module.Session("public-root.crt", "192.168.56.10", "fixtureowner")
            self.assertEqual(session.fetch("/api/auth/session"), {"status": 200, "body": "{}"})
        self.assertIn(b"Host: wildstone.home.arpa\r\n", raw.sendall.call_args_list[0].args[0])
        context.wrap_socket.assert_called_once_with(raw, server_hostname="wildstone.home.arpa")
        self.assertEqual(len(list(session._jars[module.HOME])), 1)

    def test_redirect_trust_and_loop_refusal_never_replays_credentials(self):
        for location in ["https://outside.invalid/?REPLACED-state", "http://auth.wildstone.home.arpa/",
                         "https://auth.wildstone.home.arpa:443/", "https://user@auth.wildstone.home.arpa/",
                         "https://arcane.wildstone.home.arpa/", "https://auth.wildstone.home.arpa/"]:
            responses = self.oidc_responses()
            responses[3:] = [Response(303, headers=[("Location", location)]) for _ in range(13)]
            session = self.session(responses)
            source = unittest.mock.Mock(return_value="REPLACED-password")
            session._password_callback = source
            session.fetch("/api/onboarding/claim", method="POST")
            with self.subTest(location=location), self.assertRaises(self.module.SessionError):
                session.authenticate()
            source.assert_not_called()
            self.assertTrue(all(c[3] is None for c in self.wire.calls[3:]))
            self.assertTrue(all(c[0] in {"wildstone.home.arpa", "auth.wildstone.home.arpa"} for c in self.wire.calls))
            self.assertLessEqual(len(self.wire.calls), 15)

    def test_tls_trust_does_not_enable_environment_keylogging(self):
        module = load()
        context = unittest.mock.Mock()
        with patch.object(module.ssl, "create_default_context") as defaults, patch.object(module.ssl, "SSLContext", return_value=context) as constructor:
            module.Session("public-root.crt", "192.168.56.10", "fixtureowner")
        defaults.assert_not_called()
        constructor.assert_called_once_with(ssl.PROTOCOL_TLS_CLIENT)
        context.load_verify_locations.assert_called_once_with(cafile="public-root.crt")

    def test_invalid_password_callback_value_is_not_posted(self):
        for value in [None, "", {}, "x" * 4097]:
            session = self.session(self.oidc_responses())
            session._password_callback = lambda: value
            session.fetch("/api/onboarding/claim", method="POST")
            with self.subTest(kind=type(value).__name__), self.assertRaises(self.module.SessionError):
                session.authenticate()
            self.assertFalse(any(c[2] == "/api/firstfactor" for c in self.wire.calls))

    def test_completed_receipt_never_calls_session_or_password_source(self):
        spec = importlib.util.spec_from_file_location("onboarding_receipt_contract", SOURCE.with_name("onboarding.py"))
        onboarding = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(onboarding)
        session = self.session([])
        source = unittest.mock.Mock(side_effect=AssertionError("must not prompt"))
        session._password_callback = source
        with tempfile.TemporaryDirectory() as directory:
            receipt = Path(directory) / "receipt.json"
            receipt.write_text(json.dumps({"state": "complete", "digest": "0" * 64}))
            receipt.chmod(0o600)
            before = receipt.read_bytes()
            with self.assertRaises(onboarding.RecoveryRequired):
                onboarding.Onboarding(session.fetch, receipt, "fixtureowner").apply(
                    approved=True, installed_routes=onboarding.ROUTES, authenticate=session.authenticate)
            self.assertEqual(receipt.read_bytes(), before)
        self.assertEqual(self.wire.calls, [])
        source.assert_not_called()


if __name__ == "__main__":
    unittest.main()
