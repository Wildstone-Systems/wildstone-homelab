from __future__ import annotations

import importlib.util
import os
import re
import signal
import sys
import tempfile
import time
import unittest
from unittest import mock
from pathlib import Path

SCRIPT = Path(__file__).with_name("real_homarr_smoke.py")
SPEC = importlib.util.spec_from_file_location("wildstone_real_homarr_smoke", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
SMOKE = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = SMOKE
SPEC.loader.exec_module(SMOKE)


class BrowserFailureRedactionTests(unittest.TestCase):
    def test_login_initiation_failure_collects_csrf_before_redacted_error(self) -> None:
        csrf = "REPLACED-FAILED-LOGIN-CSRF"
        browser = object.__new__(SMOKE.Browser)
        browser.sensitive_values = set()
        browser.execute = lambda *_args, **_kwargs: {
            "status": 500, "target": "", "body": "REPLACED-LOGIN-BODY", "csrfToken": csrf,
        }
        with self.assertRaises(SMOKE.SmokeError) as raised:
            browser.login()
        self.assertEqual(str(raised.exception), "browser OIDC sign-in initiation failed [REDACTED]")
        self.assertIn(csrf, browser.sensitive_values)
        self.assertNotIn("REPLACED-LOGIN-BODY", str(raised.exception))

    def test_login_timeout_never_exposes_callback_query_credentials(self) -> None:
        code = "REPLACED-CODE"
        state = "REPLACED-STATE"
        callback = f"https://wildstone.home.arpa/api/auth/callback/oidc?code={code}&state={state}"
        browser = object.__new__(SMOKE.Browser)
        browser.execute = lambda *_args, **_kwargs: {"target": callback, "csrfToken": "REPLACED-CSRF"}
        browser.navigate = lambda _url: None
        browser.current_url = lambda: callback
        browser.fetch = lambda *_args, **_kwargs: {"status": 503, "body": "REPLACED-BODY"}
        browser.sensitive_values = set()

        with mock.patch.object(SMOKE.time, "monotonic", side_effect=(0.0, 21.0)):
            with self.assertRaises(SMOKE.SmokeError) as raised:
                browser.login()

        message = str(raised.exception)
        self.assertEqual(message, "browser did not obtain an authenticated Homarr session [REDACTED]")
        self.assertIn("REPLACED-CSRF", browser.sensitive_values)
        for forbidden in (code, state, "REPLACED-CSRF", "REPLACED-BODY", "?", "observations"):
            self.assertNotIn(forbidden, message)

    def test_top_level_failure_context_never_formats_untrusted_exception(self) -> None:
        secret = "REPLACED-PROVIDER-PAYLOAD"
        message = SMOKE.redacted_failure("OIDC exchange", ValueError(secret))
        self.assertEqual(message, "OIDC exchange: operation failed [REDACTED]")
        self.assertNotIn(secret, message)

    def test_top_level_failure_preserves_only_audited_smoke_context(self) -> None:
        message = SMOKE.redacted_failure("OIDC exchange", SMOKE.SmokeError("token exchange failed [REDACTED]"))
        self.assertEqual(message, "OIDC exchange: token exchange failed [REDACTED]")

    def test_logout_collects_csrf_without_exposing_failed_response(self) -> None:
        csrf = "REPLACED-LOGOUT-CSRF"
        browser = object.__new__(SMOKE.Browser)
        browser.sensitive_values = set()
        browser.execute = lambda *_args, **_kwargs: {
            "status": 500, "body": "REPLACED-LOGOUT-BODY", "csrfToken": csrf,
        }
        with self.assertRaises(SMOKE.SmokeError) as raised:
            browser.logout()
        self.assertEqual(str(raised.exception), "Homarr local logout request failed [REDACTED]")
        self.assertIn(csrf, browser.sensitive_values)
        self.assertNotIn("REPLACED-LOGOUT-BODY", str(raised.exception))


class SensitiveValueInventoryTests(unittest.TestCase):
    def test_private_key_inventory_covers_plain_encoded_body_and_json_forms(self) -> None:
        private_key = b"-----BEGIN PRIVATE KEY-----\nREPLACED-PRIVATE-BODY\n-----END PRIVATE KEY-----\n"
        values = SMOKE.private_key_sensitive_values(private_key)
        self.assertIn(private_key.decode("ascii"), values)
        self.assertIn("REPLACED-PRIVATE-BODY", values)
        self.assertIn(SMOKE.b64url(private_key), values)
        self.assertIn("\\n", next(value for value in values if "BEGIN PRIVATE KEY" in value and "\\n" in value))

    def test_oidc_transient_inventory_includes_state_nonce_challenge_and_verifier(self) -> None:
        values: set[str] = set()
        SMOKE.remember_sensitive(values, "REPLACED-STATE", "REPLACED-NONCE", "REPLACED-CHALLENGE", "REPLACED-VERIFIER", "")
        self.assertEqual(values, {
            "REPLACED-STATE", "REPLACED-NONCE", "REPLACED-CHALLENGE", "REPLACED-VERIFIER",
        })


class StreamingSubprocessTests(unittest.TestCase):
    def test_capture_exposes_stderr_without_changing_run_stdout_semantics(self) -> None:
        script = "import os; os.write(1,b'stdout-only'); os.write(2,b'stderr-only')"
        captured = SMOKE.run_capture([sys.executable, "-c", script])
        self.assertEqual(captured.stdout, "stdout-only")
        self.assertEqual(captured.stderr, "stderr-only")
        self.assertEqual(SMOKE.run([sys.executable, "-c", script]), "stdout-only")

    def test_stderr_only_container_marker_is_detected_and_redacted(self) -> None:
        marker = "REPLACED-STDERR-ONLY-SENSITIVE"
        captured = SMOKE.run_capture([
            "docker", "run", "--rm", SMOKE.FIXTURE_IMAGE,
            "sh", "-c", f"printf %s {marker} >&2",
        ])
        self.assertEqual(captured.stdout, "")
        self.assertEqual(captured.stderr, marker)
        with self.assertRaises(SMOKE.SmokeError) as raised:
            SMOKE.assert_sensitive_values_absent(
                {"fixture": captured.combined}, {"fixture-secret": {marker}},
            )
        self.assertEqual(
            str(raised.exception), "generated credential appeared in runtime logs [REDACTED]",
        )
        self.assertNotIn(marker, str(raised.exception))

    def test_bounded_stdin_is_delivered_and_closed(self) -> None:
        output = SMOKE.run([
            sys.executable, "-c", "import sys; data=sys.stdin.buffer.read(); print(len(data))",
        ], input_bytes=b"REPLACED-STANDARD-INPUT")
        self.assertEqual(output, "23\n")

    def test_launch_failure_does_not_echo_sensitive_argv(self) -> None:
        secret = "REPLACED-SECRET-EXECUTABLE"
        with self.assertRaises(SMOKE.SmokeError) as raised:
            SMOKE.run([secret])
        self.assertEqual(str(raised.exception), "bounded subprocess launch failed [REDACTED]")
        self.assertNotIn(secret, str(raised.exception))

    def test_output_overflow_is_stopped_while_streaming_and_redacted(self) -> None:
        marker = "REPLACED-OVERSIZED-OUTPUT"
        started = time.monotonic()
        with mock.patch.object(SMOKE, "MAX_OUTPUT", 4096):
            with self.assertRaises(SMOKE.SmokeError) as raised:
                SMOKE.run([
                    sys.executable,
                    "-c",
                    "import os,time; chunk=b'REPLACED-OVERSIZED-OUTPUT'*512; "
                    "os.write(1,chunk); os.write(2,chunk); time.sleep(30)",
                ], timeout=10)
        elapsed = time.monotonic() - started

        self.assertEqual(str(raised.exception), "bounded subprocess output exceeded limit [REDACTED]")
        self.assertNotIn(marker, str(raised.exception))
        self.assertLess(elapsed, 5)

    def test_timeout_kills_and_reaps_the_process_group_without_output(self) -> None:
        marker = "REPLACED-TIMEOUT-OUTPUT"
        with self.assertRaises(SMOKE.SmokeError) as raised:
            SMOKE.run([
                sys.executable,
                "-c",
                "import os,time; os.write(1,b'REPLACED-TIMEOUT-OUTPUT'); time.sleep(30)",
            ], timeout=0.1)
        self.assertEqual(str(raised.exception), "bounded subprocess timed out [REDACTED]")
        self.assertNotIn(marker, str(raised.exception))

    def test_early_pipe_close_waits_for_successful_child_completion(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "complete"
            script = (
                "import os,pathlib,sys,time; "
                "[os.close(fd) for fd in (0,1,2)]; "
                "time.sleep(.2); pathlib.Path(sys.argv[1]).write_text('complete')"
            )
            output = SMOKE.run([sys.executable, "-c", script, str(marker)], timeout=2)
            self.assertEqual(output, "")
            self.assertEqual(marker.read_text(), "complete")

    def test_early_pipe_close_still_times_out_and_retires_full_group(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            pid_file = Path(directory) / "pids"
            descendant_script = (
                "import os,signal,time; "
                "signal.signal(signal.SIGTERM,signal.SIG_IGN); "
                "[os.close(fd) for fd in (0,1,2)]; time.sleep(30)"
            )
            script = (
                "import os,pathlib,subprocess,sys,time; "
                "child=subprocess.Popen([sys.executable,'-c',sys.argv[2]],"
                "stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL); "
                "pathlib.Path(sys.argv[1]).write_text(f'{os.getpid()}:{child.pid}'); "
                "[os.close(fd) for fd in (0,1,2)]; time.sleep(30)"
            )
            pids: list[int] = []
            try:
                with self.assertRaises(SMOKE.SmokeError) as raised:
                    SMOKE.run([
                        sys.executable, "-c", script, str(pid_file), descendant_script,
                    ], timeout=0.2)
                self.assertEqual(str(raised.exception), "bounded subprocess timed out [REDACTED]")
                pids = [int(value) for value in pid_file.read_text().split(":")]
                self.assertTrue(all(not Path(f"/proc/{pid}").exists() for pid in pids))
            finally:
                if not pids and pid_file.exists():
                    pids = [int(value) for value in pid_file.read_text().split(":")]
                for pid in pids:
                    if Path(f"/proc/{pid}").exists():
                        os.kill(pid, signal.SIGKILL)

    def test_successful_parent_cannot_orphan_pipe_detached_sigterm_ignoring_descendant(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            pid_file = Path(directory) / "descendant.pid"
            descendant_script = (
                "import os,pathlib,signal,sys,time; "
                "signal.signal(signal.SIGTERM,signal.SIG_IGN); "
                "pathlib.Path(sys.argv[1]).write_text(f'{os.getpid()}:{os.getpgrp()}'); "
                "time.sleep(30)"
            )
            parent_script = (
                "import pathlib,subprocess,sys,time; "
                "subprocess.Popen([sys.executable,'-c',sys.argv[2],sys.argv[1]],"
                "stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL); "
                "deadline=time.monotonic()+2; "
                "p=pathlib.Path(sys.argv[1]); "
                "exec('while not p.exists() and time.monotonic() < deadline:\\n time.sleep(.01)')"
            )
            descendant_pid: int | None = None
            signaled_groups: list[int] = []
            original_signal_group = SMOKE._signal_group

            def tracked_signal_group(process_group: int, sig: signal.Signals) -> None:
                signaled_groups.append(process_group)
                original_signal_group(process_group, sig)

            try:
                with mock.patch.object(SMOKE, "_signal_group", side_effect=tracked_signal_group):
                    SMOKE.run([
                        sys.executable, "-c", parent_script, str(pid_file), descendant_script,
                    ], timeout=5)
                descendant_text = pid_file.read_text()
                descendant_pid, process_group = map(int, descendant_text.split(":"))
                self.assertFalse(Path(f"/proc/{descendant_pid}").exists())
                self.assertTrue(signaled_groups)
                self.assertEqual(set(signaled_groups), {process_group})
            finally:
                if descendant_pid is None and pid_file.exists():
                    descendant_pid = int(pid_file.read_text().split(":", 1)[0])
                if descendant_pid is not None and Path(f"/proc/{descendant_pid}").exists():
                    os.kill(descendant_pid, signal.SIGKILL)

    def test_stdin_backpressure_obeys_deadline_and_retires_group(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            pid_file = Path(directory) / "descendant.pid"
            script = (
                "import os,pathlib,signal,subprocess,sys,time; "
                "child=subprocess.Popen([sys.executable,'-c',"
                "'import signal,time; signal.signal(signal.SIGTERM,signal.SIG_IGN); time.sleep(30)'],"
                "stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL); "
                "pathlib.Path(sys.argv[1]).write_text(str(child.pid)); "
                "time.sleep(2)"
            )
            started = time.monotonic()
            descendant_pid: int | None = None
            try:
                with self.assertRaises(SMOKE.SmokeError) as raised:
                    SMOKE.run([
                        sys.executable, "-c", script, str(pid_file),
                    ], input_bytes=b"x" * SMOKE.MAX_OUTPUT, timeout=0.1)
                elapsed = time.monotonic() - started
                self.assertEqual(str(raised.exception), "bounded subprocess timed out [REDACTED]")
                self.assertLess(elapsed, 1.0)
                descendant_pid = int(pid_file.read_text())
                self.assertFalse(Path(f"/proc/{descendant_pid}").exists())
            finally:
                if descendant_pid is None and pid_file.exists():
                    descendant_pid = int(pid_file.read_text())
                if descendant_pid is not None and Path(f"/proc/{descendant_pid}").exists():
                    os.kill(descendant_pid, signal.SIGKILL)

    def test_timeout_retires_descendant_in_the_same_process_group(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            pid_file = Path(directory) / "descendant.pid"
            script = (
                "import pathlib,subprocess,sys,time; "
                "child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(30)']); "
                "pathlib.Path(sys.argv[1]).write_text(str(child.pid)); time.sleep(30)"
            )
            with self.assertRaises(SMOKE.SmokeError):
                SMOKE.run([sys.executable, "-c", script, str(pid_file)], timeout=0.3)
            descendant_pid = int(pid_file.read_text())
            deadline = time.monotonic() + 2
            while Path(f"/proc/{descendant_pid}").exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertFalse(Path(f"/proc/{descendant_pid}").exists())


class RealSmokeHarnessContract(unittest.TestCase):
    def test_oidc_uses_production_https_and_real_caddy_ca_trust(self) -> None:
        source = SCRIPT.read_text()
        for phrase in (
            'issuer = "https://auth.wildstone.home.arpa"',
            '"auth.wildstone.home.arpa"',
            "NODE_EXTRA_CA_CERTS=/run/wildstone/trust/caddy-local-root.crt",
            "LOCAL_CERTIFICATE_PATH=/run/wildstone/trust",
            "UNABLE_TO_GET_ISSUER_CERT_LOCALLY",
            "caddy-local-root.crt",
            "CA rotation",
            "running Homarr OIDC refusal",
            "missing Caddy CA",
        ):
            self.assertIn(phrase, source)
        self.assertNotIn('"acceptInsecureCerts": True', source)
        self.assertNotIn("NODE_TLS_REJECT_UNAUTHORIZED", source)

    def test_ca_rotation_is_proven_by_running_homarr_authjs_lifecycle(self) -> None:
        source = SCRIPT.read_text()
        ordered_markers = (
            'stage = "Homarr CA1 startup"',
            'stage = "CA1 administrator OIDC login"',
            'stage = "rotate Caddy to CA2 with Homarr still running"',
            'stage = "running Homarr CA1 fresh OIDC refusal"',
            'stage = "replace public CA with CA2 without Homarr recreation"',
            'stage = "running Homarr Auth.js reloads replaced CA2"',
            'stage = "force-recreate Homarr with CA2"',
            'stage = "CA2 post-recreation fresh OIDC login"',
        )
        for marker in ordered_markers:
            self.assertIn(marker, source)
        positions = [source.index(marker) for marker in ordered_markers]
        self.assertEqual(positions, sorted(positions))
        lifecycle = source[positions[0]:positions[-1]]
        self.assertNotIn("probe_node_oidc_tls", lifecycle)
        self.assertNotIn("startup_node_probe", lifecycle)
        for phrase in (
            "assert_fresh_oidc_tls_refusal",
            "fresh browser unexpectedly inherited a Homarr session",
            "retired_runtime_logs",
            "running Homarr/Auth.js failed closed while the CA1 file remained mounted",
            "Homarr/Auth.js dynamically reloaded CA2 after in-place public-root replacement",
            "force-recreation still passed with CA2 after dynamic Auth.js reload",
            "dynamic_reload_deadline",
            "dynamically_reloaded_browser.close()",
            "if self.closed:",
            "self.sensitive_values.update(self.cookie_values())",
            "self.closed = True",
            "running Homarr/Auth.js lifecycle, not a pre-start generic Node probe",
        ):
            self.assertIn(phrase, source)

    def test_runtime_auth_fixture_contains_no_committed_credential(self) -> None:
        source = SCRIPT.read_text()
        self.assertNotIn("PUBLIC_BASIC_CREDENTIAL", source)
        self.assertIsNone(re.search(r"basic_auth \{\\n\s+[A-Za-z0-9_-]+ \\$2[aby]\\$", source))
        for phrase in ("runtime_basic_username", "runtime_basic_password", "hash-password", "input_bytes="):
            self.assertIn(phrase, source)

    def test_household_items_are_read_back_from_supported_runtime_interfaces(self) -> None:
        source = SCRIPT.read_text()
        for phrase in ("board.getBoardByName", "app.selectable", "observed_household_items", "expected_household_items"):
            self.assertIn(phrase, source)
        self.assertNotIn('"household_items": 3', source)
        self.assertIn('"household_items": len(observed_household_items)', source)

    def test_generated_credentials_are_scanned_out_of_all_runtime_logs(self) -> None:
        source = SCRIPT.read_text()
        for phrase in (
            "assert_sensitive_values_absent",
            "generated_sensitive_values",
            "run_capture",
            ".combined",
            '"docker", "logs", "--tail"',
            "OidcHandler.generated_sensitive_values",
            "browser.cookie_values",
            "compose_before",
            '"evidence": json.dumps(evidence',
            "credential appeared in runtime logs",
        ):
            self.assertIn(phrase, source)
        self.assertNotIn("failure +=", source)
        self.assertNotIn("raise SmokeError(f", source)
        self.assertNotRegex(source, r"runtime_logs\s*=\s*\{[^}]+:\s*run\(\[\"docker\", \"logs\"")

    def test_harness_is_bounded_isolated_and_exactly_cleaned(self) -> None:
        source = SCRIPT.read_text()
        for phrase in (
            "wildstone-homarr-smoke-",
            "start_new_session=True",
            "timeout=",
            "127.0.0.1",
            "api/health/live",
            "linux/amd64",
            "AUTH_OIDC_CLIENT_SECRET_FILE",
            "SECRET_ENCRYPTION_KEY_FILE",
            "AUTH_SECRET_FILE",
            "api/auth/providers",
            "production-shaped TLS and forwarded origin callback",
            "client_secret_basic",
            "code_challenge_method", "S256", "code_verifier",
            "ThreadingHTTPServer",
            "observations",
            "authenticated protected access",
            "first external administrator",
            "local logout invalidated session",
            "second fresh login",
            "ordinary user denied administration board",
            "admin user rendered Arcane tile",
            "Caddy-routed independent app",
            "Arcane-equivalent authenticated recovery surface",
            "docker compose up",
            "SSH-2.0-Wildstone-isolated-boundary",
            "network\", \"inspect",
            "force-recreate",
            "persistence",
            "Homarr was stopped",
            '"docker", "rm", "-f"',
            '"docker", "network", "rm"',
            "cleanup",
        ):
            self.assertIn(phrase, source)
        for forbidden in ("docker system prune", "docker container prune", "docker network prune", "--filter label="):
            self.assertNotIn(forbidden, source)
        self.assertNotIn("invalid_grant", source)


if __name__ == "__main__":
    unittest.main()
