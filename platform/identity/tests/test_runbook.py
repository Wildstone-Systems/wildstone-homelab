"""Executable and negative contracts for the identity operations runbook."""

from __future__ import annotations

import base64
import errno
import fcntl
import io
import json
import os
import pty
import re
import select
import subprocess
import sys
import termios
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[3]
README = ROOT / "platform" / "identity" / "README.md"
ARCHITECTURE = ROOT / "docs" / "architecture" / "README.md"
LEGACY = ROOT / "docs" / "architecture" / "legacy-inventory.md"


def read_runbook() -> str:
    return README.read_text(encoding="utf-8")


def shell_blocks(text: str) -> str:
    blocks = "\n".join(re.findall(r"```(?:bash|sh)\n(.*?)```", text, re.DOTALL))
    return re.sub(r"\\\n\s*", "", blocks)


def contract_failures(text: str) -> set[str]:
    """Return stable failures for high-risk runbook sabotage."""
    failures: set[str] = set()
    commands = shell_blocks(text)
    if "/run/wildstone/secrets/current/identity/lldap-bind-password" not in text:
        failures.add("missing projected bind secret path")
    if re.search(r"(?im)docker compose[^\n]*\bdown\b", commands):
        failures.add("destructive compose command")
    if re.search(
        r"(?im)^\s*(?:export\s+)?[A-Z0-9_]*(?:PASSWORD|SECRET|TOKEN)[A-Z0-9_]*=",
        commands,
    ):
        failures.add("plaintext credential assignment")
    return failures


def backup_contract_failures(script: str) -> set[str]:
    failures: set[str] = set()
    if "set -Eeuo pipefail" not in script:
        failures.add("pipefail disabled")
    if "trap restart_writers EXIT" not in script:
        failures.add("restart trap missing")
    elif script.index("trap restart_writers EXIT") > script.index("stop authelia lldap"):
        failures.add("restart trap installed late")
    if "backup_status=$?" not in script or 'exit "$backup_status"' not in script:
        failures.add("backup failure not preserved")
    if 'mv -- "$temporary_generation" "$final_generation"' not in script:
        failures.add("atomic publish missing")
    if "rm -rf" in script:
        failures.add("broad cleanup")
    return failures


def named_shell_block(text: str, marker: str) -> str:
    match = re.search(
        rf"```bash\n# {re.escape(marker)}\n(.*?)```", text, re.DOTALL
    )
    if match is None:
        raise AssertionError(f"missing shell block: {marker}")
    return match.group(1)


def producer_python(text: str) -> str:
    block = named_shell_block(text, "identity-secret-producer")
    match = re.search(r"seal identity\n(.*?)\nPY\n", block, re.DOTALL)
    if match is None:
        raise AssertionError("missing executable producer Python")
    return match.group(1)


class PrivateTTY(io.StringIO):
    def fileno(self) -> int:
        return 37

    def write(self, value: str) -> int:
        return len(value)

    def flush(self) -> None:
        return None

    def __enter__(self) -> "PrivateTTY":
        return self

    def __exit__(self, *args: object) -> None:
        return None


def execute_producer(pem_input: str) -> tuple[dict[str, object], list[str], list[tuple[object, ...]]]:
    tty_input = PrivateTTY(pem_input)
    tty_output = PrivateTTY()
    prompts: list[str] = []
    tcsetattr_calls: list[tuple[object, ...]] = []

    def fake_getpass(prompt: str, stream: object) -> str:
        if stream is not tty_output:
            raise AssertionError("getpass did not use the private TTY output")
        prompts.append(prompt)
        return f"single-line-{len(prompts)}"

    def fake_open(*args: object, **kwargs: object) -> PrivateTTY:
        if args[0] != "/dev/tty":
            raise AssertionError("producer opened a path other than /dev/tty")
        if kwargs.get("encoding") != "utf-8" or kwargs.get("newline") != "\n":
            raise AssertionError("producer did not set explicit TTY text handling")
        if args[1] == "r":
            return tty_input
        if args[1] == "w":
            return tty_output
        raise AssertionError("producer did not use separate non-seeking TTY handles")

    stdout = io.StringIO()
    stderr = io.StringIO()
    attributes = [0, 0, 0, termios.ECHO | 1, 0, 0, []]
    with (
        mock.patch("builtins.open", fake_open),
        mock.patch("getpass.getpass", fake_getpass),
        mock.patch("termios.tcgetattr", return_value=attributes),
        mock.patch("termios.tcsetattr", side_effect=lambda *args: tcsetattr_calls.append(args)),
        redirect_stdout(stdout),
        redirect_stderr(stderr),
    ):
        exec(compile(producer_python(read_runbook()), "<identity-secret-producer>", "exec"), {})
    return json.loads(stdout.getvalue()), prompts, tcsetattr_calls


def rollback_contract_failures(script: str) -> set[str]:
    failures: set[str] = set()
    normalized = re.sub(r"\\\n\s*", "", script)
    clean = 'test -z "$(git -C /srv/wildstone/config status --porcelain)"'
    if not script.startswith("set -Eeuo pipefail\n"):
        failures.add("rollback is not fail-fast")
    if (
        clean not in script
        or "read -r raw_reviewed_prior_commit" not in script
        or script.index(clean) > script.index("read -r raw_reviewed_prior_commit")
    ):
        failures.add("dirty starting repository accepted")
    selection = "read -r raw_reviewed_prior_commit"
    canonicalize = (
        'reviewed_prior_commit="$(git -C /srv/wildstone/config rev-parse '
        '--verify --end-of-options "${raw_reviewed_prior_commit}^{commit}")"'
    )
    inspect = (
        'git -C /srv/wildstone/config show --stat --oneline '
        '--end-of-options "$reviewed_prior_commit"'
    )
    if selection not in normalized:
        failures.add("raw reviewed commit selection missing")
    if canonicalize not in normalized:
        failures.add("reviewed commit not safely canonicalized")
    if inspect not in normalized:
        failures.add("canonical reviewed commit not safely inspected")
    if (
        selection in normalized
        and canonicalize in normalized
        and inspect in normalized
        and not normalized.index(selection)
        < normalized.index(canonicalize)
        < normalized.index(inspect)
    ):
        failures.add("reviewed commit inspected before canonicalization")
    if 'git -C /srv/wildstone/config cat-file -e --' not in normalized:
        failures.add("required paths checked without option separator")
    if (
        "git -C /srv/wildstone/config restore "
        '--source="$reviewed_prior_commit" --' not in normalized
    ):
        failures.add("restore source or path separator missing")
    if (
        "git -C /srv/wildstone/config diff --quiet --end-of-options"
        not in normalized
        or '"$reviewed_prior_commit" --' not in normalized
    ):
        failures.add("restored content compared to wrong source")
    if "git -C /srv/wildstone/config commit" not in script:
        failures.add("rollback commit missing")
    project = script.find("project identity")
    if project < 0 or script.rfind(clean, 0, project) < script.find("git -C /srv/wildstone/config commit"):
        failures.add("clean rollback commit not asserted")
    return failures


def restore_selector_failures(script: str) -> set[str]:
    failures: set[str] = set()
    if "^[0-9]{8}T[0-9]{6}Z$" not in script:
        failures.add("generation basename not validated")
    if 'test ! -L "$candidate_generation"' not in script:
        failures.add("symlink generation accepted")
    if 'realpath -e -- "$backup_root"' not in script or 'realpath -e -- "$candidate_generation"' not in script:
        failures.add("generation not canonicalized")
    if 'dirname -- "$canonical_generation"' not in script:
        failures.add("generation is not constrained to direct child")
    if "Path(sys.argv[1])" not in script or '"$canonical_generation/identity-state.tar.age"' not in script:
        failures.add("raw generation reused")
    return failures


class RunbookContracts(unittest.TestCase):
    def test_prerequisites_pin_paths_ownership_modes_network_and_private_port(self) -> None:
        text = read_runbook()
        commands = shell_blocks(text)
        for path in (
            "/srv/wildstone/platform/identity/lldap",
            "/srv/wildstone/platform/identity/authelia",
            "/srv/wildstone/config/platform/identity",
            "/run/wildstone/secrets",
        ):
            self.assertRegex(
                commands,
                rf"install -d -o root -g root -m 0700 {re.escape(path)}",
            )
        self.assertIn(
            "install -o root -g root -m 0600 "
            "platform/identity/config/configuration.yml "
            "/srv/wildstone/config/platform/identity/configuration.yml",
            commands,
        )
        self.assertIn(
            "install -o root -g root -m 0600 /dev/null "
            "/srv/wildstone/config/platform/identity/compose.env",
            commands,
        )
        self.assertIn("/run/wildstone-identity-first-owner.lock", text)
        self.assertIn("root:root", text)
        self.assertIn("mode `0600`", text)
        self.assertIn("mode `0700`", text)
        self.assertIn("docker network inspect wildstone-routing", commands)
        self.assertIn("docker network create wildstone-routing", commands)
        self.assertIn("127.0.0.1:17170", text)
        self.assertRegex(text, r"LLDAP[^\n]*(?:no|not)[^\n]*(?:public|Caddy) route")

    def test_secret_custody_uses_stdin_ciphertext_review_and_exact_projection(self) -> None:
        text = read_runbook()
        commands = shell_blocks(text)
        common = (
            "python3 -m bootstrap.secret_custody "
            "--repo /srv/wildstone/config "
            "--identity /var/lib/wildstone/custody/age.key "
            "--runtime /run/wildstone/secrets "
        )
        self.assertIn(common + "seal identity", commands)
        self.assertIn(common + "verify", commands)
        self.assertIn(common + "project identity", commands)
        self.assertIn("git -C /srv/wildstone/config diff --", commands)
        self.assertIn("git -C /srv/wildstone/config add --", commands)
        artifacts = (
            "lldap-bind-password",
            "lldap-jwt-secret",
            "lldap-key-seed",
            "authelia-session-secret",
            "authelia-storage-encryption-key",
            "authelia-reset-password-jwt-secret",
            "authelia-oidc-hmac-secret",
            "authelia-oidc-jwks.pem",
            "homarr-oidc-client-secret-digest",
            "homarr-oidc-client-secret",
            "homarr-auth-secret",
            "homarr-encryption-key",
        )
        self.assertEqual(12, len(artifacts))
        for artifact in artifacts:
            path = f"/run/wildstone/secrets/current/identity/{artifact}"
            self.assertIn(path, text)
        self.assertIn("stat -Lc '%U:%G %a %n'", commands)
        self.assertRegex(text, r"(?is)age identity.{0,160}(?:offline|escrow)")
        self.assertRegex(text, r"(?i)(?:never|do not)[^\n]*print[^\n]*secret")
        self.assertRegex(text, r"(?is)plaintext.{0,200}(?:stdin|standard input)|(?:stdin|standard input).{0,200}plaintext")
        self.assertNotRegex(commands, r"(?m)^\s*(?:export|env)\s+[^\n]*(?:SECRET|PASSWORD|TOKEN)")

    def test_compose_commands_validate_start_inspect_recreate_and_rollback(self) -> None:
        text = read_runbook()
        commands = shell_blocks(text)
        compose = (
            "docker compose "
            "--env-file /srv/wildstone/config/platform/identity/compose.env "
            "-f platform/identity/compose.yaml "
        )
        for suffix in (
            "config",
            "pull",
            "up -d --wait --wait-timeout 180",
            "ps",
            "logs --since 10m --tail 200 authelia lldap",
            "up -d --force-recreate lldap authelia",
        ):
            self.assertIn(compose + suffix, commands)
        for command in (
            "python3 tools/architecture/check_boundaries.py",
            "python3 tools/architecture/check_compose.py",
            "python3 platform/caddy/routes.py validate --routes platform/identity/routes.fixture.json",
            "python3 platform/caddy/routes.py check-aliases --routes platform/identity/routes.fixture.json --network wildstone-routing",
        ):
            self.assertIn(command, commands)
        self.assertIn("read -r raw_reviewed_prior_commit", commands)
        self.assertIn(
            "git -C /srv/wildstone/config restore --source=\"$reviewed_prior_commit\" -- platform/identity/configuration.yml platform/identity/compose.env secrets/identity.sops.json",
            commands,
        )
        self.assertRegex(text, r"(?is)rollback.{0,500}(?:persistent data|data directories).{0,100}(?:preserve|unchanged|retain)")
        self.assertRegex(text, r"(?is)#377.{0,240}(?:no|not|never).{0,100}(?:ad hoc|route edit|reload)")
        self.assertRegex(text, r"(?is)logs.{0,300}(?:credential|secret).{0,120}(?:do not|never|avoid)")

    def test_first_owner_command_and_state_contract_are_exact(self) -> None:
        text = read_runbook()
        commands = shell_blocks(text)
        invocation = (
            "python3 platform/identity/first_owner.py "
            "--base-url http://127.0.0.1:17170 "
            "--bind-secret-file /run/wildstone/secrets/current/identity/lldap-bind-password "
            "--username owner "
            "--email owner@wildstone.invalid "
            "--display-name 'Household Owner'"
        )
        self.assertIn(invocation, commands)
        self.assertGreaterEqual(commands.count(invocation), 2)
        for phrase in (
            "fresh creation",
            "exact idempotent rerun",
            "conflict refusal",
            "pending",
            "manual recovery",
            "/run/wildstone-identity-first-owner.lock",
            "no automatic user deletion",
            "no plaintext resumable password state",
            "TTY",
        ):
            self.assertIn(phrase.lower(), text.lower())
        self.assertNotRegex(commands, r"(?i)--password(?:=|\s)")

    def test_backup_scope_is_encrypted_consistent_and_restore_is_non_destructive(self) -> None:
        text = read_runbook()
        commands = shell_blocks(text)
        for required in (
            "/srv/wildstone/platform/identity/lldap",
            "/srv/wildstone/platform/identity/lldap/users.db",
            "/srv/wildstone/platform/identity/authelia",
            "/srv/wildstone/platform/identity/authelia/db.sqlite3",
            "/srv/wildstone/config",
            "secrets/identity.sops.json",
            "/var/lib/wildstone/custody/age.key",
            "/media/offline/identity-state.tar.age",
            "/media/offline/configuration.bundle",
            "/media/offline/deployment-identity.age",
        ):
            self.assertIn(required, text)
        compose = (
            "docker compose --env-file /srv/wildstone/config/platform/identity/compose.env "
            "-f platform/identity/compose.yaml "
        )
        self.assertIn('"${compose[@]}" stop authelia lldap', commands)
        self.assertIn("tar --create --numeric-owner --acls --xattrs", commands)
        self.assertIn("age --recipients-file /media/offline/recovery-recipient.txt", commands)
        self.assertIn("snapshot_repository(", commands)
        self.assertIn("export_custody(", commands)
        self.assertIn("age --decrypt --identity /media/offline/recovery.key", commands)
        self.assertRegex(text, r"(?is)(?:quiesce|stopp).{0,300}(?:SQLite|database-consistent)")
        self.assertRegex(text, r"(?is)preserve.{0,100}(?:owner|ownership).{0,100}mode")
        self.assertRegex(text, r"(?is)(?:never|do not).{0,100}/run/wildstone/secrets.{0,160}(?:backup|archive)")
        self.assertRegex(text, r"(?is)verify.{0,200}(?:before|prior to).{0,120}(?:restore|promotion)")
        self.assertRegex(text, r"(?is)(?:destructive replacement|fencing).{0,160}user approval")
        normalized = re.sub(r"\s+", " ", text.lower())
        self.assertIn("no restore command that writes over live or in-place state", normalized)

    def test_break_glass_and_authority_are_independent_and_loopback_only(self) -> None:
        text = read_runbook()
        commands = shell_blocks(text)
        compose = (
            "docker compose --env-file /srv/wildstone/config/platform/identity/compose.env "
            "-f platform/identity/compose.yaml "
        )
        for command in (
            "ssh operator@identity-host.home.arpa",
            compose + "ps",
            compose + "stop authelia",
            "ssh -N -L 127.0.0.1:17170:127.0.0.1:17170 operator@identity-host.home.arpa",
            "python3 -m bootstrap.secret_custody --repo /srv/wildstone/config --identity /var/lib/wildstone/custody/age.key --runtime /run/wildstone/secrets project identity",
            compose + "up -d --force-recreate lldap authelia",
        ):
            self.assertIn(command, commands)
        self.assertIn("http://127.0.0.1:17170", text)
        self.assertRegex(text, r"(?is)tunnel.{0,240}(?:only|solely).{0,100}(?:operator|client).{0,60}localhost")
        self.assertRegex(text, r"(?is)(?:stopped|failed) Authelia.{0,240}LLDAP")
        for authority in (
            "root",
            "SSH",
            "Docker",
            "Caddy",
            "Arcane administrator",
            "infrastructure-admin",
            "backup",
            "age-key",
        ):
            self.assertIn(authority.lower(), text.lower())
        self.assertRegex(text, r"(?is)Owner.{0,240}(?:only|solely).{0,100}(?:household OIDC|household group)")
        self.assertRegex(text, r"(?is)Arcane.{0,160}(?:future issue|future client).{0,120}(?:absent|not present)")
        self.assertRegex(text, r"(?is)break-glass.{0,240}SSH.{0,100}host authority.{0,160}(?:not|independent).{0,100}(?:shared sign-in|OIDC)")

    def test_break_glass_enters_remote_root_before_remote_commands(self) -> None:
        script = named_shell_block(read_runbook(), "identity-break-glass-remote")
        ssh = script.index("ssh operator@identity-host.home.arpa")
        root = script.index("sudo -i")
        cd = script.index("cd /srv/wildstone")
        compose = script.index("docker compose")
        self.assertLess(ssh, root)
        self.assertLess(root, cd)
        self.assertLess(cd, compose)
        between = script[ssh:compose]
        self.assertNotRegex(between, r"(?m)^exit\b|^logout\b")
        self.assertNotIn("ssh -N -L", script)
        tunnel = named_shell_block(read_runbook(), "identity-break-glass-client-tunnel")
        self.assertIn("ssh -N -L", tunnel)
        self.assertNotIn("sudo", tunnel)

    def test_negative_command_contract_rejects_destructive_or_leaking_examples(self) -> None:
        text = read_runbook()
        commands = shell_blocks(text)
        forbidden = {
            "compose down": r"(?im)docker compose[^\n]*\bdown\b",
            "volume deletion": r"(?im)\bdown\s+-v\b|\bvolume\s+(?:rm|prune)\b",
            "recursive deletion": r"(?im)\brm\s+-rf\b",
            "prune": r"(?im)\b(?:docker\s+(?:system|container|image|network)|system)\s+prune\b",
            "reset or wipe": r"(?im)^\s*(?:sudo\s+)?(?:reset|wipe)\b",
            "plaintext assignment": r"(?im)^\s*(?:export\s+)?[A-Z0-9_]*(?:PASSWORD|SECRET|TOKEN)[A-Z0-9_]*=",
            "password option": r"(?im)--password(?:=|\s)",
            "live extraction": r"(?im)^\s*(?:sudo\s+)?tar\s+(?:--extract|-x(?:\s|$))[^\n]*/srv/wildstone/platform/identity",
        }
        for label, pattern in forbidden.items():
            with self.subTest(label=label):
                self.assertNotRegex(commands, pattern)
        self.assertRegex(text, r"(?is)(?:no|not).{0,100}(?:Homarr|Arcane).{0,160}(?:required|dependency|depend)")
        self.assertRegex(text, r"(?is)(?:does not|do not|not).{0,120}(?:authorize|deploy).{0,80}live")
        self.assertNotIn(".lan", text)

    def test_architecture_docs_record_identity_boundary_and_legacy_rederivation(self) -> None:
        architecture = ARCHITECTURE.read_text(encoding="utf-8")
        legacy = LEGACY.read_text(encoding="utf-8")
        for value in (
            "platform/identity",
            "/srv/wildstone/platform/identity/lldap",
            "/srv/wildstone/platform/identity/authelia",
            "/run/wildstone/secrets/current/identity",
            "wildstone-auth",
            "127.0.0.1:17170",
            "household Owner",
            "root, SSH, Docker, Caddy, or Arcane",
        ):
            self.assertIn(value, architecture)
        for fixture in ("testing/fixtures/authelia", "testing/fixtures/lldap"):
            row = next(line for line in legacy.splitlines() if f"`{fixture}`" in line)
            self.assertIn("Re-derived", row)
            self.assertIn("historical", row.lower())
            self.assertIn("not a runtime dependency", row)

    def test_root_operator_session_precedes_root_only_operations(self) -> None:
        text = read_runbook()
        commands = shell_blocks(text)
        boundary = commands.index("sudo -i\ncd /srv/wildstone")
        for command in (
            "git -C /srv/wildstone/config",
            "docker compose",
            "python3 -m bootstrap.secret_custody",
        ):
            self.assertGreater(commands.index(command), boundary)
        self.assertIn(
            "all operational git, compose, backup, and recovery commands",
            text.lower(),
        )
        break_glass = commands.index("# identity-break-glass-remote")
        self.assertNotRegex(
            commands[boundary + len("sudo -i\ncd /srv/wildstone"):break_glass],
            r"(?m)^sudo ",
        )

    def test_secret_producer_emits_exact_v1_twelve_file_allowlist(self) -> None:
        text = read_runbook()
        producer = re.search(
            r"```bash\n# identity-secret-producer\n(.*?)```", text, re.DOTALL
        )
        self.assertIsNotNone(producer)
        paths = re.findall(r'^\s+"(identity/[^"]+)",?$', producer.group(1), re.MULTILINE)
        expected = {
            "identity/lldap-bind-password",
            "identity/lldap-jwt-secret",
            "identity/lldap-key-seed",
            "identity/authelia-session-secret",
            "identity/authelia-storage-encryption-key",
            "identity/authelia-reset-password-jwt-secret",
            "identity/authelia-oidc-hmac-secret",
            "identity/authelia-oidc-jwks.pem",
            "identity/homarr-oidc-client-secret-digest",
            "identity/homarr-oidc-client-secret",
            "identity/homarr-auth-secret",
            "identity/homarr-encryption-key",
        }
        self.assertEqual(12, len(paths))
        self.assertEqual(expected, set(paths))
        self.assertIn('{"schema_version": 1, "files": files}', producer.group(1))
        self.assertIn("getpass.getpass", producer.group(1))
        self.assertIn("file=sys.stderr", producer.group(1))
        self.assertIn("| python3 -m bootstrap.secret_custody", shell_blocks(text))

    def test_secret_producer_runs_on_real_nonseekable_controlling_pty(self) -> None:
        source = producer_python(read_runbook())
        single_line_values = [f"pty-single-line-{index}" for index in range(1, 12)]
        key_type = "PRIVATE" + " KEY"
        pem_begin = f"-----BEGIN {key_type}-----"
        pem_end = f"-----END {key_type}-----"
        seed = os.urandom(32)
        pkcs8_der = bytes.fromhex("302e020100300506032b657004220420") + seed
        encoded = base64.b64encode(pkcs8_der).decode("ascii")
        pem = "\n".join((pem_begin, encoded[:32], encoded[32:], pem_end, ""))

        master_fd, slave_fd = pty.openpty()

        def make_controlling_tty() -> None:
            os.setsid()
            fcntl.ioctl(slave_fd, termios.TIOCSCTTY, 0)

        process = subprocess.Popen(
            [sys.executable, "-c", source],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            pass_fds=(slave_fd,),
            preexec_fn=make_controlling_tty,
        )
        os.close(slave_fd)
        transcript = bytearray()
        prompts = [path for path in (
            "identity/lldap-bind-password",
            "identity/lldap-jwt-secret",
            "identity/lldap-key-seed",
            "identity/authelia-session-secret",
            "identity/authelia-storage-encryption-key",
            "identity/authelia-reset-password-jwt-secret",
            "identity/authelia-oidc-hmac-secret",
            "identity/authelia-oidc-jwks.pem",
            "identity/homarr-oidc-client-secret-digest",
            "identity/homarr-oidc-client-secret",
            "identity/homarr-auth-secret",
            "identity/homarr-encryption-key",
        )]
        responses = [
            *(value + "\n" for value in single_line_values[:7]),
            pem,
            *(value + "\n" for value in single_line_values[7:]),
        ]
        deadline = time.monotonic() + 30
        try:
            for prompt, response in zip(prompts, responses, strict=True):
                prompt_text = prompt + (" (paste PEM):" if prompt.endswith("jwks.pem") else ": ")
                prompt_bytes = prompt_text.encode("ascii")
                while prompt_bytes not in transcript:
                    remaining = deadline - time.monotonic()
                    self.assertGreater(remaining, 0, msg=f"producer did not prompt for {prompt}")
                    readable, _, _ = select.select([master_fd], [], [], min(remaining, 0.25))
                    if not readable:
                        self.assertIsNone(process.poll(), msg=f"producer exited before {prompt}")
                        continue
                    try:
                        chunk = os.read(master_fd, 4096)
                    except OSError as error:
                        if error.errno != errno.EIO:
                            raise
                        chunk = b""
                    if not chunk:
                        _, early_stderr = process.communicate(timeout=1)
                        self.fail(
                            f"controlling PTY closed before {prompt}: "
                            f"{early_stderr.decode('utf-8', 'replace')}"
                        )
                    transcript.extend(chunk)
                    self.assertLessEqual(len(transcript), 32 * 1024)
                os.write(master_fd, response.encode("ascii"))
            stdout, stderr = process.communicate(timeout=max(0.1, deadline - time.monotonic()))
            while True:
                readable, _, _ = select.select([master_fd], [], [], 0.1)
                if not readable:
                    break
                try:
                    chunk = os.read(master_fd, 4096)
                except OSError as error:
                    if error.errno != errno.EIO:
                        raise
                    break
                if not chunk:
                    break
                transcript.extend(chunk)
                self.assertLessEqual(len(transcript), 32 * 1024)
        finally:
            os.close(master_fd)
            if process.poll() is None:
                process.kill()
                process.wait(timeout=1)
            for pipe in (process.stdout, process.stderr):
                if pipe is not None and not pipe.closed:
                    pipe.close()

        self.assertEqual(0, process.returncode, msg=stderr.decode("utf-8", "replace"))
        self.assertLessEqual(len(stdout), 32 * 1024)
        self.assertLessEqual(len(stderr), 32 * 1024)
        expected_files = []
        value_index = 0
        for path in prompts:
            if path.endswith("jwks.pem"):
                value = pem
            else:
                value = single_line_values[value_index]
                value_index += 1
            expected_files.append({"path": path, "content": value})
        expected = {"schema_version": 1, "files": expected_files}
        self.assertEqual(expected, json.loads(stdout))
        self.assertEqual(
            json.dumps(expected, separators=(",", ":")).encode("utf-8"),
            stdout,
            msg="stdout must contain only the bounded JSON document",
        )
        diagnostics = bytes(transcript) + stderr
        for secret in (
            *single_line_values,
            pem_begin,
            encoded[:32],
            encoded[32:],
            pem_end,
        ):
            self.assertNotIn(secret.encode("ascii"), diagnostics)

    def test_secret_producer_preserves_multiline_pem_and_restores_echo(self) -> None:
        key_type = "PRIVATE" + " KEY"
        pem_begin = f"-----BEGIN {key_type}-----"
        pem_end = f"-----END {key_type}-----"
        pem = "\n".join(
            (
                pem_begin,
                "QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVo=",
                "YWJjZGVmZ2hpamtsbW5vcHFyc3R1dnd4eXo=",
                pem_end,
                "",
            )
        )
        document, prompts, tcsetattr_calls = execute_producer(pem)
        files = document["files"]
        jwks = next(item for item in files if item["path"].endswith("jwks.pem"))
        self.assertEqual(pem, jwks["content"])
        self.assertEqual(11, len(prompts), msg="only single-line artifacts use getpass")
        self.assertEqual(2, len(tcsetattr_calls))
        self.assertEqual(termios.TCSAFLUSH, tcsetattr_calls[0][1])
        self.assertEqual(termios.TCSAFLUSH, tcsetattr_calls[1][1])
        self.assertEqual(0, tcsetattr_calls[0][2][3] & termios.ECHO)
        self.assertNotEqual(0, tcsetattr_calls[1][2][3] & termios.ECHO)

    def test_secret_producer_rejects_bad_or_unbounded_pem_and_restores_echo(self) -> None:
        source = producer_python(read_runbook())
        self.assertIn("MAX_PEM_BYTES", source)
        self.assertIn("MAX_PEM_LINES", source)
        key_type = "PRIVATE" + " KEY"
        pem_begin = f"-----BEGIN {key_type}-----"
        pem_end = f"-----END {key_type}-----"
        rsa_pem_end = f"-----END RSA {key_type}-----"
        for pem in (
            f"not-a-private-key\n{pem_end}\n",
            f"{pem_begin}\n{pem_end}\n",
            f"{pem_begin}\nnot base64!\n{pem_end}\n",
            f"{pem_begin}\nQUJD\n{rsa_pem_end}\n",
            f"{pem_begin}\n" + ("A" * 129) + f"\n{pem_end}\n",
        ):
            with self.subTest(pem=pem.splitlines()[0]):
                calls: list[tuple[object, ...]] = []
                tty = PrivateTTY(pem)
                attrs = [0, 0, 0, termios.ECHO, 0, 0, []]
                with (
                    mock.patch("builtins.open", return_value=tty),
                    mock.patch("getpass.getpass", return_value="single"),
                    mock.patch("termios.tcgetattr", return_value=attrs),
                    mock.patch("termios.tcsetattr", side_effect=lambda *args: calls.append(args)),
                    redirect_stdout(io.StringIO()),
                    redirect_stderr(io.StringIO()),
                    self.assertRaises((SystemExit, ValueError)),
                ):
                    exec(compile(source, "<identity-secret-producer>", "exec"), {})
                if calls:
                    self.assertNotEqual(0, calls[-1][2][3] & termios.ECHO)

    def test_local_config_commit_and_rollback_are_three_path_atomic(self) -> None:
        commands = shell_blocks(read_runbook())
        paths = (
            "platform/identity/configuration.yml",
            "platform/identity/compose.env",
            "secrets/identity.sops.json",
        )
        self.assertIn("git -C /srv/wildstone/config diff --cached", commands)
        self.assertIn("test -z \"$(git -C /srv/wildstone/config status --porcelain)\"", commands)
        for path in paths:
            self.assertIn(path, commands)
        self.assertIn("git -C /srv/wildstone/config cat-file -e", commands)
        restore = re.search(r"git -C /srv/wildstone/config restore[^\n]*\\\n(?:.*\n){1,4}", read_runbook())
        self.assertIsNotNone(restore)
        for path in paths:
            self.assertIn(path, restore.group(0))

    def test_rollback_is_clean_canonical_committed_and_activates_last(self) -> None:
        script = named_shell_block(read_runbook(), "identity-rollback-script")
        normalized = re.sub(r"\\\n\s*", "", script)
        self.assertEqual(set(), rollback_contract_failures(script))
        canonicalize = normalized.index(
            'reviewed_prior_commit="$(git -C /srv/wildstone/config rev-parse '
            '--verify --end-of-options "${raw_reviewed_prior_commit}^{commit}")"'
        )
        inspect = normalized.index(
            "git -C /srv/wildstone/config show --stat --oneline "
            '--end-of-options "$reviewed_prior_commit"'
        )
        restore = normalized.index("git -C /srv/wildstone/config restore")
        verify = normalized.index("--runtime /run/wildstone/secrets verify")
        render = normalized.index("-f platform/identity/compose.yaml config")
        commit = normalized.index("git -C /srv/wildstone/config commit")
        project = normalized.index("--runtime /run/wildstone/secrets project identity")
        recreate = normalized.index("up -d --force-recreate lldap authelia")
        self.assertLess(canonicalize, inspect)
        self.assertLess(inspect, restore)
        self.assertLess(restore, verify)
        self.assertLess(verify, render)
        self.assertLess(render, commit)
        self.assertLess(commit, project)
        self.assertLess(project, recreate)
        self.assertIn("rollback to reviewed source $reviewed_prior_commit", script)

    def test_rollback_rejects_option_selection_before_git_show_side_effects(self) -> None:
        script = named_shell_block(read_runbook(), "identity-rollback-script")
        with tempfile.TemporaryDirectory() as temporary_directory:
            temporary = Path(temporary_directory)
            git_log = temporary / "git.log"
            proof = temporary / "proof"
            fake_git = temporary / "git"
            fake_git.write_text(
                """#!/bin/sh
printf '%s\\n' "$*" >>"$GIT_LOG"
case "$*" in
  '-C /srv/wildstone/config status --porcelain') exit 0 ;;
  '-C /srv/wildstone/config rev-parse --verify --end-of-options '*^{commit}) exit 1 ;;
  *show*) : >"$PROOF"; exit 97 ;;
  *) exit 98 ;;
esac
""",
                encoding="utf-8",
            )
            fake_git.chmod(0o755)
            environment = os.environ.copy()
            environment.update(
                {
                    "GIT_LOG": str(git_log),
                    "PATH": f"{temporary}{os.pathsep}{environment['PATH']}",
                    "PROOF": str(proof),
                }
            )
            result = subprocess.run(
                ["bash", "-c", script],
                input="--output=/tmp/proof\n",
                text=True,
                capture_output=True,
                env=environment,
                check=False,
            )

            self.assertNotEqual(0, result.returncode)
            self.assertFalse(proof.exists(), msg="git show ran before selection was rejected")
            commands = git_log.read_text(encoding="utf-8").splitlines()
            self.assertEqual(
                [
                    "-C /srv/wildstone/config status --porcelain",
                    "-C /srv/wildstone/config rev-parse --verify --end-of-options "
                    "--output=/tmp/proof^{commit}",
                ],
                commands,
            )

    def test_rollback_sabotage_detects_all_fail_safe_boundaries(self) -> None:
        script = named_shell_block(read_runbook(), "identity-rollback-script")
        clean = 'test -z "$(git -C /srv/wildstone/config status --porcelain)"'
        sabotages = (
            (script.replace("set -Eeuo pipefail\n", "", 1), "rollback is not fail-fast"),
            (script.replace(clean, "true", 1), "dirty starting repository accepted"),
            (
                script.replace("read -r raw_reviewed_prior_commit", "read -r reviewed_prior_commit", 1),
                "raw reviewed commit selection missing",
            ),
            (
                script.replace(" --end-of-options \"${raw_reviewed_prior_commit}^{commit}\"", " \"${raw_reviewed_prior_commit}^{commit}\"", 1),
                "reviewed commit not safely canonicalized",
            ),
            (
                script.replace(" --end-of-options \"$reviewed_prior_commit\"", " \"$reviewed_prior_commit\"", 1),
                "canonical reviewed commit not safely inspected",
            ),
            (
                script.replace("diff --quiet --end-of-options", "diff --quiet", 1),
                "restored content compared to wrong source",
            ),
            (script.replace("git -C /srv/wildstone/config commit", "false #", 1), "rollback commit missing"),
            (script.replace(clean, "true"), "clean rollback commit not asserted"),
        )
        for sabotaged, expected in sabotages:
            with self.subTest(expected=expected):
                self.assertIn(expected, rollback_contract_failures(sabotaged))

    def test_backup_is_trapped_pipefail_and_atomically_published(self) -> None:
        text = read_runbook()
        script = re.search(r"```bash\n# identity-backup-script\n(.*?)```", text, re.DOTALL)
        self.assertIsNotNone(script)
        body = script.group(1)
        for value in (
            "set -Eeuo pipefail",
            "trap restart_writers EXIT",
            "mktemp --directory",
            "identity-state.tar.age",
            "configuration.bundle",
            "deployment-identity.age",
            "mv -- \"$temporary_generation\" \"$final_generation\"",
        ):
            self.assertIn(value, body)
        self.assertLess(body.index("trap restart_writers EXIT"), body.index("stop authelia lldap"))
        self.assertLess(body.index("status --porcelain"), body.index("stop authelia lldap"))
        self.assertLess(body.index("test ! -e \"$final_generation\""), body.index("stop authelia lldap"))
        self.assertNotIn("rm -rf", body)
        self.assertNotIn("/run/wildstone/secrets", body)

    def test_backup_sabotage_detects_pipefail_trap_publish_and_cleanup_regressions(self) -> None:
        text = read_runbook()
        body = re.search(
            r"```bash\n# identity-backup-script\n(.*?)```", text, re.DOTALL
        ).group(1)
        sabotages = (
            (body.replace("set -Eeuo pipefail", "set -Eeu"), "pipefail disabled"),
            (body.replace("trap restart_writers EXIT", "", 1), "restart trap missing"),
            (
                body.replace("backup_status=$?", "backup_status=0", 1),
                "backup failure not preserved",
            ),
            (
                body.replace(
                    'mv -- "$temporary_generation" "$final_generation"', "false"
                ),
                "atomic publish missing",
            ),
            (body + "\nrm -rf -- \"$temporary_generation\"\n", "broad cleanup"),
        )
        self.assertEqual(set(), backup_contract_failures(body))
        for sabotaged, expected in sabotages:
            with self.subTest(expected=expected):
                self.assertIn(expected, backup_contract_failures(sabotaged))

    def test_restore_uses_actual_safe_api_and_staging_only(self) -> None:
        import inspect
        from recovery.secret_custody import RecoveryRunner, restore

        self.assertEqual(
            ["snapshot", "custody_export", "recovery_identity", "destination", "runner"],
            list(inspect.signature(restore).parameters),
        )
        self.assertTrue(inspect.isclass(RecoveryRunner))
        text = read_runbook()
        commands = shell_blocks(text)
        self.assertIn("from recovery.secret_custody import RecoveryRunner, restore", commands)
        self.assertIn("Path(\"/media/offline/", commands)
        self.assertIn("Path(\"/srv/wildstone-recovery/staged-config\")", commands)
        self.assertIn("/srv/wildstone-recovery/staged-state", commands)
        self.assertNotRegex(commands, r"tar[^\n]*(?:--directory|-C) /srv/wildstone/platform/identity[^\n]*(?:--extract|-x)")
        self.assertRegex(text.lower(), r"explicit user\s+approval")

    def test_restore_selector_is_canonical_direct_child_only(self) -> None:
        script = named_shell_block(read_runbook(), "identity-staged-restore-script")
        self.assertEqual(set(), restore_selector_failures(script))
        selection = script.index("read -r reviewed_generation")
        validation = script.index('[[ "$reviewed_generation" =~ ^[0-9]{8}T[0-9]{6}Z$ ]]')
        first_artifact = script.index("configuration.bundle")
        self.assertLess(selection, validation)
        self.assertLess(validation, first_artifact)
        generation_pattern = re.compile(r"^[0-9]{8}T[0-9]{6}Z$")
        self.assertIsNotNone(generation_pattern.fullmatch("20261203T010203Z"))
        for unsafe in ("..", "20261203T010203Z/child", "/20261203T010203Z", ".20261203T010203Z"):
            with self.subTest(unsafe=unsafe):
                self.assertIsNone(generation_pattern.fullmatch(unsafe))

    def test_restore_selector_sabotage_detects_traversal_symlink_and_parent_gaps(self) -> None:
        script = named_shell_block(read_runbook(), "identity-staged-restore-script")
        sabotages = (
            (script.replace("^[0-9]{8}T[0-9]{6}Z$", ".*", 1), "generation basename not validated"),
            (script.replace('test ! -L "$candidate_generation"', "true", 1), "symlink generation accepted"),
            (script.replace('realpath -e -- "$candidate_generation"', 'printf %s "$candidate_generation"', 1), "generation not canonicalized"),
            (script.replace('dirname -- "$canonical_generation"', 'dirname -- "$backup_root"', 1), "generation is not constrained to direct child"),
            (script.replace("Path(sys.argv[1])", 'Path("/media/offline/identity-backups") / sys.argv[1]', 1), "raw generation reused"),
        )
        for sabotaged, expected in sabotages:
            with self.subTest(expected=expected):
                self.assertIn(expected, restore_selector_failures(sabotaged))

    def test_owner_password_is_documented_as_dev_tty_only_without_stdin_fallback(self) -> None:
        text = read_runbook().lower()
        self.assertIn("/dev/tty", text)
        self.assertIn("no stdin fallback", text)

    def test_sabotage_detects_omitted_contract_and_unsafe_commands(self) -> None:
        text = read_runbook()
        required_path = "/run/wildstone/secrets/current/identity/lldap-bind-password"
        omitted = text.replace(required_path, "")
        self.assertIn("missing projected bind secret path", contract_failures(omitted))

        destructive = text + "\n```bash\ndocker compose down -v\n```\n"
        self.assertIn("destructive compose command", contract_failures(destructive))

        leaking = text + "\n```bash\nOWNER_PASSWORD=example\n```\n"
        self.assertIn("plaintext credential assignment", contract_failures(leaking))


if __name__ == "__main__":
    unittest.main()
